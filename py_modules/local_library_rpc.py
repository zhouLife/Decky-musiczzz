"""Decky RPC facade for local media discovery, with progress events.

Progress protocol (bridge -> UI emit):
  decky.emit("local_library", {"ev": "local_library", "type": "progress",
      "data": {"mode", "phase", "done", "total", "found", "current"}})
  ... and a final {"type": "done", "data": {"mode", "total", "found"}}
`phase` is "scan" (reading local tags) or "fetch" (online cover/lyrics
chain). Emits are throttled to ~4/s; the RPC return value stays the
source of truth, events are only for the progress display.
"""

import asyncio
import re
import time
from difflib import SequenceMatcher

import decky

from local_library import scan_local_library


def _key(value: str) -> str:
    return re.sub(r"[^\w]+", "", value.casefold())


def _match_song(track: dict, candidates: list) -> dict | None:
    title = _key(track.get("name", ""))
    artist = _key(track.get("singer", ""))
    best, best_score = None, 0.0
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        candidate_title = _key(candidate.get("name", ""))
        title_score = SequenceMatcher(None, title, candidate_title).ratio()
        candidate_artist = _key(candidate.get("singer", ""))
        artist_score = SequenceMatcher(None, artist, candidate_artist).ratio() if artist and candidate_artist else 0.5
        score = title_score * 0.75 + artist_score * 0.25
        if score > best_score:
            best, best_score = candidate, score
    return best if best_score >= 0.86 else None


async def _provider_metadata(bridge, tracks: list, mode: str) -> list:
    """Use the currently selected QQ/NetEase catalogue as a Chinese-music fallback."""
    which = getattr(bridge, "settings", {}).get("provider")
    if which not in ("qq", "ncm"):
        return tracks
    try:
        await bridge._ensure_provider(which)
    except Exception:
        return tracks

    semaphore = asyncio.Semaphore(2)

    async def enrich(track: dict):
        missing = not track.get("cover") if mode == "covers" else not track.get("lyrics", {}).get("lines")
        if not missing:
            return track
        async with semaphore:
            if mode == "covers":
                album = track.get("album", "")
                if not album:
                    return track
                query = f"{album} {track.get('singer', '')}".strip()
                search = await bridge.provider.request("search_albums", {"keyword": query, "limit": 10, "offset": 0}, provider=which)
                items = search.data.get("albums", []) if search.ok else []
                title_key = _key(album)
                match = next((x for x in items if isinstance(x, dict) and _key(x.get("name", "")) == title_key and x.get("cover")), None)
                if match:
                    return {**track, "cover": match["cover"], "cover_source": which}
                return track

            query = f"{track.get('name', '')} {track.get('singer', '')}".strip()
            search = await bridge.provider.request("search_songs", {"keyword": query, "limit": 10, "offset": 0}, provider=which)
            candidate = _match_song(track, search.data.get("songs", [])) if search.ok else None
            if not candidate or not candidate.get("mid"):
                return track
            response = await bridge.provider.request("lyric", {"id": str(candidate["mid"])}, provider=which)
            lines = response.data.get("lines", []) if response.ok else []
            if lines:
                return {**track, "lyrics": response.data, "lyrics_source": which}
            return track

    results = await asyncio.gather(*(enrich(track) for track in tracks), return_exceptions=True)
    return [result if isinstance(result, dict) else track for result, track in zip(results, tracks)]


class LocalLibraryRPC:
    async def scan_local_library(self, roots: list, mode: str = "index") -> dict:
        if mode not in ("index", "covers", "lyrics"):
            mode = "index"
        loop = asyncio.get_running_loop()
        last_emit = [0.0]

        def progress(done: int, total: int, found: int, current: str, phase: str) -> None:
            now = time.monotonic()
            if done < total and now - last_emit[0] < 0.25:
                return
            last_emit[0] = now
            data = {"mode": mode, "phase": phase, "done": done, "total": total,
                    "found": found, "current": current}

            def _emit() -> None:
                asyncio.ensure_future(decky.emit(
                    "local_library",
                    {"ev": "local_library", "type": "progress", "data": data}))

            try:
                loop.call_soon_threadsafe(_emit)
            except RuntimeError:
                pass

        tracks = await scan_local_library(roots, mode, progress)
        if mode in ("covers", "lyrics"):
            tracks = await _provider_metadata(self, tracks, mode)
        if mode == "covers":
            found = sum(1 for t in tracks if t.get("cover"))
        elif mode == "lyrics":
            found = sum(1 for t in tracks if t.get("lyrics", {}).get("lines"))
        else:
            found = sum(1 for t in tracks if t.get("cover") or t.get("lyrics", {}).get("lines"))
        try:
            await decky.emit("local_library", {
                "ev": "local_library", "type": "done",
                "data": {"mode": mode, "total": len(tracks), "found": found}})
        except Exception:
            pass
        return {"tracks": tracks, "count": len(tracks)}
