"""Local audio library scanner adapted from QPlayer's LibraryScanner model."""

import asyncio
import os
from pathlib import Path

SUPPORTED = {".mp3", ".flac", ".ogg", ".m4a", ".mp4", ".wav"}
MAX_ROOTS = 32
MAX_TRACKS = 10000
MAX_DEPTH = 32


def _scan(roots: list[str]) -> list[dict]:
    tracks: list[dict] = []
    seen: set[str] = set()
    for raw_root in roots[:MAX_ROOTS]:
        root = Path(raw_root).expanduser()
        try:
            root = root.resolve(strict=True)
            if not root.is_dir():
                continue
        except (OSError, RuntimeError):
            continue
        pending = [(root, 0)]
        while pending and len(tracks) < MAX_TRACKS:
            folder, depth = pending.pop()
            if depth > MAX_DEPTH:
                continue
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                pending.append((Path(entry.path), depth + 1))
                            elif Path(entry.name).suffix.lower() in SUPPORTED and entry.is_file(follow_symlinks=False):
                                path = str(Path(entry.path).resolve(strict=True))
                                if path in seen:
                                    continue
                                seen.add(path)
                                title = Path(path).stem
                                tracks.append({
                                    "id": path,
                                    "mid": path,
                                    "name": title,
                                    "singer": "",
                                    "album": "",
                                    "duration": 0,
                                    "cover": "",
                                    "vip": False,
                                    "local_path": path,
                                })
                        except (OSError, RuntimeError):
                            continue
            except OSError:
                continue
    tracks.sort(key=lambda track: (track["name"].casefold(), track["id"].casefold()))
    return tracks


async def scan_local_library(roots: list[str]) -> list[dict]:
    """Scan user-selected SteamOS paths without following symlinks."""
    if not isinstance(roots, list) or any(not isinstance(item, str) for item in roots):
        return []
    return await asyncio.to_thread(_scan, roots)
