"""Decky RPC facade for local media discovery with multi-provider Chinese & international fallback."""

import asyncio
import re
import time
from difflib import SequenceMatcher
from pathlib import Path

import decky

from local_library import (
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
    """确保内置 Rust provider 进程已启动并注入已保存的 ncm/qq 凭证。"""
    if getattr(bridge, "provider", None) is None:
        return False
    configured = (getattr(bridge, "settings", {}) or {}).get("provider")
    if configured in ("qq", "ncm"):
        try:
            await bridge._ensure_provider(configured)
        except Exception:
            pass
    try:
        async with bridge.provider_lock:
            alive = getattr(bridge, "provider_proc", None) is not None and bridge.provider_proc.returncode is None
            if not (alive and bridge.provider.connected.is_set()):
                await bridge._spawn_provider()
    except Exception:
        return False

    if not bridge.provider.connected.is_set():
        return False

    accounts = (getattr(bridge, "settings", {}) or {}).get("accounts") or {}
    for prov in ("ncm", "qq"):
        cred = accounts.get(prov)
        if cred:
            try:
                await bridge.provider.request("set_credential", {"cred": cred}, provider=prov)
            except Exception:
                pass
    return True


async def _provider_search_and_enrich(bridge, track: dict, mode: str, provider_ready: bool) -> dict:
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
    if provider_ready:
        for prov in ("ncm", "qq"):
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

    # ---------- 第二阶段：国内直连 Web 接口 (网易云 Web -> QQ音乐 Web -> 酷狗音乐 Kugou) ----------
    for domestic_fn in (online_netease_web, online_qq_web, online_kugou_search):
        if not (need_cover or need_lyrics or need_duration):
            break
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


async def _enrich_tracks(bridge, tracks: list[dict], mode: str, progress=None) -> list[dict]:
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

    provider_ready = await _ensure_provider_alive(bridge)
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
                result = await _provider_search_and_enrich(bridge, track, mode, provider_ready)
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
            last_emit = [0.0]

            def progress(done: int, found: int, current: str) -> None:
                now = time.monotonic()
                if now - last_emit[0] < 0.25:
                    return
                last_emit[0] = now
                data = {"mode": mode, "phase": "fetch", "done": done, "total": len(tracks),
                        "found": found, "current": current}
                asyncio.ensure_future(decky.emit(
                    "local_library",
                    {"ev": "local_library", "type": "progress", "data": data}))

            before = {
                t["id"]: (bool(t.get("cover")), bool((t.get("lyrics") or {}).get("lines")))
                for t in tracks
            }
            tracks = await _enrich_tracks(self, tracks, mode, progress)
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
                "ev": "local_library", "type": "done",
                "data": {"mode": mode, "total": len(tracks), "found": found_total}})
        except Exception:
            pass
        return {"tracks": tracks, "count": len(tracks)}
