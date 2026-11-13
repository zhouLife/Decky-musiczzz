"""Decky RPC facade for local media discovery with multi-provider Chinese & international fallback."""

import asyncio
import re
import time
from difflib import SequenceMatcher
from pathlib import Path

import decky

try:
    from log import log as _log
except Exception:  # pragma: no cover - 日志模块缺失时不影响功能
    def _log(*args):
        pass

from local_library import (
    _meta_cache_load,
    _meta_cache_store,
    scan_local_library,
    online_netease_web,
    online_qq_web,
    online_kugou_search,
    online_itunes_cover,
    online_musicbrainz_cover,
    online_lrclib_lyrics,
)

# 在线补全的硬性总时限（秒）：到点必须返回已有结果，
# 避免个别源/进程无响应时把整个扫描（乃至插件）拖死。
ENRICH_DEADLINE = 150

# 扫描响应里 data URI 封面的总量上限：回传体积过大曾导致前端假死，
# 超限时从最大的封面开始丢弃（在线封面是 URL，不受此限）。
DATA_COVER_BUDGET = 8 * 1024 * 1024

# 单曲补全上限（秒）：一首歌的所有源（含 provider 阶段）加起来
# 最多花这么久，超时就跳过这首，下次扫描再补。
PER_TRACK_TIMEOUT = 45

# 单曲内 provider 阶段的熔断（秒）：provider 进程无响应时
# 不许它吃掉整首歌的预算，Web 直连源才是保底。
PROVIDER_PHASE_TIMEOUT = 15


def _enforce_cover_budget(tracks: list[dict]) -> None:
    embedded = [t for t in tracks if str(t.get("cover") or "").startswith("data:")]
    total = sum(len(t["cover"]) for t in embedded)
    for track in sorted(embedded, key=lambda t: len(t["cover"]), reverse=True):
        if total <= DATA_COVER_BUDGET:
            break
        total -= len(track["cover"])
        track["cover"] = ""


def _key(value: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", value.casefold())


def _match_song(track: dict, candidates: list) -> dict | None:
    title = _key(track.get("name", ""))
    artist = _key(track.get("singer", ""))
    if not title:
        return None
    best, best_score = None, 0.0
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        candidate_title = _key(candidate.get("name", ""))
        if not candidate_title:
            continue
        title_score = SequenceMatcher(None, title, candidate_title).ratio()
        if title in candidate_title or candidate_title in title:
            title_score = max(title_score, 0.90)
        candidate_artist = _key(candidate.get("singer", ""))
        if artist and candidate_artist:
            artist_score = SequenceMatcher(None, artist, candidate_artist).ratio()
            if artist in candidate_artist or candidate_artist in artist:
                artist_score = max(artist_score, 0.90)
        else:
            artist_score = 0.65
        score = title_score * 0.75 + artist_score * 0.25
        if score > best_score:
            best, best_score = candidate, score
    return best if best_score >= 0.72 else None


async def _ensure_provider_alive(bridge) -> bool:
    """扫描路径对 provider 只做无阻塞的存活检查（0.1.9 起）。

    旧实现会在每次扫描时抢 provider_lock、尝试拉起进程、并向 ncm/qq
    重复注入凭证——这些都与正常播放/浏览共用同一把锁和同一条通道，
    provider 一旦无响应，扫描就可能把整个插件一起拖住（0.1.5/0.1.8
    实测：点获取歌词后所有页面无限加载、后端日志却无任何异常）。
    现在扫描不再拉起进程、不抢锁、不注入凭证（凭证引导归音源选择
    时的 bootstrap 管）：provider 已经连着就顺手用，没连着就直接
    走 Web 直连源，效果等价且绝不互相拖累。
    """
    provider = getattr(bridge, "provider", None)
    if provider is None:
        return False
    try:
        return bool(provider.connected.is_set())
    except Exception:
        return False


async def _provider_search_and_enrich(bridge, track: dict, mode: str, provider_state: dict, stage=None) -> dict:
    """中英文歌曲统一按以下优先级匹配：
    1. 国内三大音源：网易云音乐 (ncm) -> QQ音乐 (qq) -> 酷狗音乐 (kugou)
    2. 国外接口自动兜底：Apple iTunes Search -> LRCLIB -> MusicBrainz / Cover Art Archive
    """
    name = track.get("name", "").strip()
    singer = track.get("singer", "").strip()
    album = track.get("album", "").strip()
    duration = int(track.get("duration") or 0)
    if not name:
        return track

    need_cover = (mode == "covers" and not track.get("cover"))
    need_lyrics = (mode == "lyrics" and not (track.get("lyrics") or {}).get("lines"))
    need_duration = (duration <= 0)

    if not (need_cover or need_lyrics or need_duration):
        return track

    updated = dict(track)
    query = f"{name} {singer}".strip()

    # ---------- 第一阶段：内置 Rust Provider 进程 (优先 网易云 ncm -> QQ音乐 qq) ----------
    # 独立熔断（PROVIDER_PHASE_TIMEOUT）：provider 无响应时快速放弃这一阶段，
    # 后面的 Web 直连源照常补齐，不让单个进程的状态决定整首歌的死活。
    if provider_state.get("ready"):
        async def _provider_phase():
            nonlocal need_cover, need_lyrics, need_duration
            for prov in ("ncm", "qq"):
                if stage:
                    stage(prov)
                if not (need_cover or need_lyrics or need_duration):
                    break
                try:
                    search = await bridge.provider.request(
                        "search_songs",
                        {"keyword": query, "limit": 8, "offset": 0},
                        provider=prov,
                    )
                    songs = search.data.get("songs", []) if search.ok else []
                    candidate = _match_song(updated, songs)
                    if candidate:
                        if need_duration and isinstance(candidate.get("duration"), (int, float)) and candidate["duration"] > 0:
                            updated["duration"] = int(candidate["duration"])
                            need_duration = False
                        if need_cover and candidate.get("cover"):
                            updated["cover"] = candidate["cover"]
                            need_cover = False
                        if need_lyrics and candidate.get("mid"):
                            lrc_resp = await bridge.provider.request(
                                "lyric",
                                {"id": str(candidate["mid"])},
                                provider=prov,
                            )
                            if lrc_resp.ok and (lrc_resp.data.get("lines") or []):
                                updated["lyrics"] = lrc_resp.data
                                need_lyrics = False

                    if need_cover and album:
                        al_query = f"{album} {singer}".strip()
                        al_search = await bridge.provider.request(
                            "search_albums",
                            {"keyword": al_query, "limit": 5, "offset": 0},
                            provider=prov,
                        )
                        albums = al_search.data.get("albums", []) if al_search.ok else []
                        for al_item in albums:
                            if isinstance(al_item, dict) and al_item.get("cover"):
                                updated["cover"] = al_item["cover"]
                                need_cover = False
                                break
                except Exception:
                    continue

        try:
            await asyncio.wait_for(_provider_phase(), timeout=PROVIDER_PHASE_TIMEOUT)
        except asyncio.TimeoutError:
            # 熔断：provider 连续两次超时就整轮跳过，别让每首歌都白等 15 秒
            provider_state["strikes"] = provider_state.get("strikes", 0) + 1
            if provider_state["strikes"] >= 2:
                provider_state["ready"] = False
        except Exception:
            pass

    # ---------- 第二阶段：国内直连 Web 接口 (网易云 Web -> QQ音乐 Web -> 酷狗音乐 Kugou) ----------
    for stage_name, domestic_fn in (("ncm", online_netease_web), ("qq", online_qq_web), ("qq", online_kugou_search)):
        if not (need_cover or need_lyrics or need_duration):
            break
        if stage:
            stage(stage_name)
        res = await asyncio.to_thread(domestic_fn, name, singer, need_cover, need_lyrics)
        if need_duration and res.get("duration", 0) > 0:
            updated["duration"] = res["duration"]
            need_duration = False
        if need_cover and res.get("cover"):
            updated["cover"] = res["cover"]
            need_cover = False
        if need_lyrics and (res.get("lyrics") or {}).get("lines"):
            updated["lyrics"] = res["lyrics"]
            need_lyrics = False

    # ---------- 第三阶段：国外接口自动兜底 (iTunes -> LRCLIB -> MusicBrainz) ----------
    if (need_cover or need_lyrics) and stage:
        stage("international")
    if need_cover:
        itunes_cov = await asyncio.to_thread(online_itunes_cover, name, singer, album)
        if itunes_cov:
            updated["cover"] = itunes_cov
            need_cover = False

    if need_cover:
        mb_cov = await asyncio.to_thread(online_musicbrainz_cover, singer, album, name)
        if mb_cov:
            updated["cover"] = mb_cov
            need_cover = False

    if need_lyrics:
        lrc_intl = await asyncio.to_thread(
            online_lrclib_lyrics, name, singer, album, int(updated.get("duration") or 0)
        )
        if (lrc_intl or {}).get("lines"):
            updated["lyrics"] = lrc_intl
            need_lyrics = False

    return updated


async def _enrich_tracks(bridge, tracks: list[dict], mode: str, progress=None, stage=None) -> list[dict]:
    need_any = False
    for track in tracks:
        if mode == "index" and int(track.get("duration") or 0) <= 0:
            need_any = True
            break
        elif mode == "covers" and (not track.get("cover") or int(track.get("duration") or 0) <= 0):
            need_any = True
            break
        elif mode == "lyrics" and (not (track.get("lyrics") or {}).get("lines") or int(track.get("duration") or 0) <= 0):
            need_any = True
            break

    if not need_any:
        return tracks

    provider_state = {"ready": await _ensure_provider_alive(bridge), "strikes": 0}
    semaphore = asyncio.Semaphore(4)
    if mode == "covers":
        initial_found = sum(1 for t in tracks if t.get("cover"))
    elif mode == "lyrics":
        initial_found = sum(1 for t in tracks if (t.get("lyrics") or {}).get("lines"))
    else:
        initial_found = 0
    state = {"done": 0, "found": initial_found}

    async def worker(track: dict) -> dict:
        has_duration = int(track.get("duration") or 0) > 0
        if mode == "index":
            needs = not has_duration
        elif mode == "covers":
            needs = not track.get("cover") or not has_duration
        else:
            needs = not (track.get("lyrics") or {}).get("lines") or not has_duration
        result = track
        if needs:
            async with semaphore:
                try:
                    result = await asyncio.wait_for(
                        _provider_search_and_enrich(bridge, track, mode, provider_state, stage),
                        timeout=PER_TRACK_TIMEOUT,
                    )
                except Exception:
                    result = track
            if mode == "covers" and result.get("cover") and not track.get("cover"):
                state["found"] += 1
            elif mode == "lyrics" and (result.get("lyrics") or {}).get("lines") and not (track.get("lyrics") or {}).get("lines"):
                state["found"] += 1
        state["done"] += 1
        if progress:
            progress(state["done"], state["found"], track.get("name", ""))
        return result

    # 硬性总时限：到点取消未完成的曲目并返回已拿到的结果，
    # 扫描永远有回音，不再出现界面无限加载。
    task_by_track = {asyncio.ensure_future(worker(t)): t for t in tracks}
    finished, pending = await asyncio.wait(list(task_by_track), timeout=ENRICH_DEADLINE)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    results = []
    for task, track in task_by_track.items():
        result = None
        if task in finished and not task.cancelled() and task.exception() is None:
            result = task.result()
        results.append(result if isinstance(result, dict) else track)
    return results


class LocalLibraryRPC:
    async def scan_local_library(self, roots: list, mode: str = "index") -> dict:
        if mode not in ("index", "covers", "lyrics"):
            mode = "index"
        tracks = await scan_local_library(roots, mode)
        if tracks:
            # 之前在线获取过的封面/歌词先从磁盘缓存回填，剩下的缺口再联网补
            for track in tracks:
                if track.get("cover") and (track.get("lyrics") or {}).get("lines"):
                    continue
                cached = _meta_cache_load(Path(track["id"]))
                if cached:
                    if not track.get("cover") and cached.get("cover"):
                        track["cover"] = cached["cover"]
                    if not (track.get("lyrics") or {}).get("lines") and (cached.get("lyrics") or {}).get("lines"):
                        track["lyrics"] = cached["lyrics"]
            last_emit = [0.0]
            phase_box = ["scan"]

            def stage(phase: str) -> None:
                phase_box[0] = phase

            def progress(done: int, found: int, current: str = "") -> None:
                now = time.monotonic()
                if now - last_emit[0] < 0.25:
                    return
                last_emit[0] = now
                # 事件字段与前端 LocalLibraryProgress 契约对齐：
                # {mode, phase, completed, total, matched}
                data = {"mode": mode, "phase": phase_box[0], "completed": done,
                        "total": len(tracks), "matched": found, "current": current}
                asyncio.ensure_future(decky.emit(
                    "local_library",
                    {"ev": "local_library", "type": "progress", "data": data}))

            before = {
                t["id"]: (bool(t.get("cover")), bool((t.get("lyrics") or {}).get("lines")))
                for t in tracks
            }
            # 先按“已有覆盖”发一帧进度：全部已齐时补全会直接跳过，
            # 没有这一帧前端就只剩点击时本地置的 0，看起来像没获取到
            if mode == "covers":
                coverage = sum(1 for t in tracks if t.get("cover"))
            elif mode == "lyrics":
                coverage = sum(1 for t in tracks if (t.get("lyrics") or {}).get("lines"))
            else:
                coverage = sum(1 for t in tracks if t.get("cover") or (t.get("lyrics") or {}).get("lines"))
            progress(0, coverage)
            tracks = await _enrich_tracks(self, tracks, mode, progress, stage)
            # 新补到的封面/歌词落盘缓存，下次扫描（含重启后）直接回填
            for track in tracks:
                had_cover, had_lyrics = before.get(track["id"], (True, True))
                fields = {}
                if not had_cover and track.get("cover"):
                    fields["cover"] = track["cover"]
                if not had_lyrics and (track.get("lyrics") or {}).get("lines"):
                    fields["lyrics"] = track["lyrics"]
                if fields:
                    _meta_cache_store(Path(track["id"]), fields)
        _enforce_cover_budget(tracks)
        if mode == "covers":
            found_total = sum(1 for t in tracks if t.get("cover"))
        elif mode == "lyrics":
            found_total = sum(1 for t in tracks if (t.get("lyrics") or {}).get("lines"))
        else:
            found_total = sum(1 for t in tracks if t.get("cover") or (t.get("lyrics") or {}).get("lines"))
        try:
            await decky.emit("local_library", {
                "ev": "local_library", "type": "progress",
                "data": {"mode": mode, "phase": "done", "completed": len(tracks),
                         "total": len(tracks), "matched": found_total}})
        except Exception:
            pass
        _log("bridge", "own", "info",
             f"local scan done mode={mode} tracks={len(tracks)} matched={found_total}")
        return {"tracks": tracks, "count": len(tracks)}
