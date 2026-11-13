"""Local audio discovery with lightweight standard-library tag extraction.

Metadata priority for a local track:
  1. embedded tags / sidecar files (.lrc, cover.jpg ...) on disk
  2. online fallback chain in metadata_sources (covers/lyrics modes):
     NetEase > QQ > Kugou > iTunes > Deezer > LRCLIB
  3. MusicBrainz / Cover Art Archive (album level, rate limited, last)
  4. the logged-in provider catalogue (local_library_rpc, after this)

Progress: _scan accepts progress(done, total, found, current, phase);
the RPC layer forwards it to the UI as `local_library` events.
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from pathlib import Path

from metadata_sources import fetch_cover, fetch_lyrics

SUPPORTED = {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".mp4", ".wav"}
MAX_ROOTS = 32
MAX_TRACKS = 10000
MAX_DEPTH = 32
# Embedded artwork is commonly 200KB-1MB; the old 64KB cap silently
# dropped most covers. 1MB per cover, 24MB of data-URIs per scan.
MAX_COVER = 1024 * 1024
MAX_COVER_TOTAL = 24 * 1024 * 1024
MAX_LYRICS = 1024 * 1024
MAX_TAG = 16 * 1024 * 1024
APP_VERSION = "0.1.6"
USER_AGENT = f"Decky-musiczzz/{APP_VERSION} (https://github.com/zhouLife/Decky-musiczzz)"
_mb_lock = threading.Lock()
_mb_last_request = 0.0
_mb_cache: dict[str, str] = {}

# Online-fetched covers/lyrics are persisted per track file so they survive
# plugin/Deck restarts (the music files themselves are never modified).
# One small JSON per track under the plugin settings dir (or ~/.cache),
# keyed by path + size + mtime so an edited file refetches cleanly.
_meta_cache_dir_cache: Path | None = None


def _meta_cache_dir() -> Path | None:
    global _meta_cache_dir_cache
    if _meta_cache_dir_cache is not None:
        return _meta_cache_dir_cache
    base = os.environ.get("DECKY_PLUGIN_SETTINGS_DIR", "")
    directory = (Path(base) / "metadata-cache") if base else (
        Path.home() / ".cache" / "decky-musiczzz" / "metadata-cache")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    _meta_cache_dir_cache = directory
    return directory


def _meta_cache_file(path: Path) -> Path | None:
    directory = _meta_cache_dir()
    if directory is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    key = hashlib.sha1(f"{path}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")).hexdigest()
    return directory / f"{key}.json"


def _meta_cache_load(path: Path) -> dict:
    target = _meta_cache_file(path)
    if target is None:
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _meta_cache_store(path: Path, fields: dict) -> None:
    target = _meta_cache_file(path)
    if target is None or not fields:
        return
    try:
        existing = {}
        if target.is_file():
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        existing.update(fields)
        target.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _synchsafe(data: bytes) -> int:
    return sum((b & 0x7F) << shift for b, shift in zip(data[:4], (21, 14, 7, 0)))


def _text(data: bytes) -> str:
    if not data:
        return ""
    enc = data[0]
    body = data[1:]
    codec = {0: "latin1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "utf-8")
    try:
        return body.decode(codec, "replace").strip("\x00\ufeff \r\n")
    except (LookupError, UnicodeError):
        return ""


def _lrc(raw: str) -> dict:
    lines = []
    for line in raw.splitlines():
        match = re.match(r"\[(\d{1,3}):(\d{1,2})(?:\.(\d{1,3}))?\](.*)", line)
        if match:
            frac = (match.group(3) or "0")
            ms = int(match.group(1)) * 60000 + int(match.group(2)) * 1000 + int((frac + "00")[:3])
            lines.append({"t_ms": ms, "text": match.group(4).strip()})
    lines.sort(key=lambda x: x["t_ms"])
    for i, line in enumerate(lines[:-1]):
        line["end_ms"] = lines[i + 1]["t_ms"]
    if lines:
        return {"word_by_word": False, "synced": True, "lines": lines}
    return _plain_lyric(raw)


def _plain_lyric(raw: str) -> dict:
    text = re.sub(r"\[[a-z]+:[^\]]*\]", "", raw or "").strip()[:MAX_LYRICS]
    return {"word_by_word": False, "synced": False, "lines": [{"t_ms": 0, "text": text}]} if text else {"word_by_word": False, "lines": []}


def _lyric_result(raw: str) -> dict:
    """Embedded/sidecar lyrics: timed LRC if it has stamps, else plain."""
    if not raw or not raw.strip():
        return {"word_by_word": False, "lines": []}
    return _lrc(raw)


def _http_json(url: str, timeout: float = 8) -> dict | list | None:
    try:
        request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    except (OSError, ValueError, HTTPError, URLError):
        return None


def _musicbrainz_cover(artist: str, album: str) -> str:
    global _mb_last_request
    if not artist or not album:
        return ""
    cache_key = f"{artist.casefold()}\0{album.casefold()}"
    if cache_key in _mb_cache:
        return _mb_cache[cache_key]
    # MusicBrainz asks clients to stay at or below one request per second.
    with _mb_lock:
        delay = 1.05 - (time.monotonic() - _mb_last_request)
        if delay > 0:
            time.sleep(delay)
        query = f'releasegroup:"{album.replace(chr(34), " ")}" AND artist:"{artist.replace(chr(34), " ")}"'
        url = "https://musicbrainz.org/ws/2/release-group/?" + urlencode({"query": query, "fmt": "json", "limit": 5})
        data = _http_json(url)
        _mb_last_request = time.monotonic()
    groups = data.get("release-groups", []) if isinstance(data, dict) else []
    wanted_album = re.sub(r"\W+", "", album.casefold())
    mbid = ""
    for group in groups:
        title = re.sub(r"\W+", "", str(group.get("title", "")).casefold())
        if group.get("id") and (title == wanted_album or wanted_album in title or title in wanted_album):
            mbid = group["id"]
            break
    cover = ""
    if mbid:
        try:
            request = Request(f"https://coverartarchive.org/release-group/{quote(mbid)}/front-500", headers={"User-Agent": USER_AGENT})
            with urlopen(request, timeout=8) as response:
                mime = response.headers.get_content_type()
                image = response.read(MAX_COVER + 1)
            if len(image) <= MAX_COVER and mime.startswith("image/"):
                cover = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
        except (OSError, HTTPError, URLError):
            pass
    _mb_cache[cache_key] = cover
    return cover


# ------------------------------------------------------------------ ID3
def _apic_image(payload: bytes) -> tuple[str, bytes]:
    if len(payload) <= 5:
        return "", b""
    enc = payload[0]
    mime_end = payload.find(b"\x00", 1)
    if mime_end <= 0:
        return "", b""
    mime = payload[1:mime_end].decode("ascii", "ignore") or "image/jpeg"
    p = mime_end + 2  # MIME terminator + picture type byte
    term = b"\x00\x00" if enc in (1, 2) else b"\x00"
    end = payload.find(term, p)
    if end < 0:
        return "", b""
    # UTF-16 terminators must be 2-byte aligned relative to the description.
    if enc in (1, 2) and (end - p) % 2:
        alt = payload.find(term, end + 1)
        if alt >= 0:
            end = alt
    return mime, payload[end + len(term):]


def _parse_id3(data: bytes) -> tuple[dict, str]:
    """Parse an ID3v2.3/v2.4 tag (bytes starting with 'ID3')."""
    meta: dict = {}
    cover = ""
    if len(data) < 10 or data[:3] != b"ID3":
        return meta, cover
    version = data[3]
    flags = data[5]
    tag_size = _synchsafe(data[6:10])
    pos = 10
    end = min(len(data), 10 + tag_size)
    if flags & 0x40 and pos + 4 <= end:  # extended header
        if version >= 4:
            pos += _synchsafe(data[pos:pos + 4])
        else:
            pos += 4 + int.from_bytes(data[pos:pos + 4], "big")
    while pos + 10 <= end:
        frame = data[pos:pos + 10]
        if not frame.strip(b"\x00"):
            break
        fid = frame[:4].decode("ascii", "ignore")
        # v2.4 frame sizes are synchsafe; v2.3 sizes are plain big-endian.
        length = _synchsafe(frame[4:8]) if version >= 4 else int.from_bytes(frame[4:8], "big")
        if length <= 0 or pos + 10 + length > len(data) + 10 and length > MAX_TAG:
            break
        payload = data[pos + 10:pos + 10 + length]
        pos += 10 + length
        if fid in ("TIT2", "TPE1", "TALB"):
            meta[{"TIT2": "title", "TPE1": "artist", "TALB": "album"}[fid]] = _text(payload)
        elif fid == "TXXX" and len(payload) > 2:
            # Many taggers (ffmpeg, MusicBee) store lyrics in a TXXX frame
            # whose description is "lyrics" instead of a USLT frame.
            enc = payload[0]
            term = b"\x00\x00" if enc in (1, 2) else b"\x00"
            start = payload.find(term, 1)
            if start >= 0:
                desc = _text(payload[:1] + payload[1:start + len(term)]).casefold()
                if desc in ("lyrics", "lyric", "uslt", "unsynced lyrics", "unsynchronised lyrics", "歌词"):
                    meta["lyrics"] = _text(payload[:1] + payload[start + len(term):])
        elif fid == "USLT" and len(payload) > 4:
            enc = payload[0]
            term = b"\x00\x00" if enc in (1, 2) else b"\x00"
            start = payload.find(term, 4)
            if start >= 0:
                meta["lyrics"] = _text(payload[:1] + payload[start + len(term):])
        elif fid == "APIC" and not cover:
            mime, image = _apic_image(payload)
            if image and len(image) <= MAX_COVER:
                cover = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
    return meta, cover



def _mp3_duration(data: bytes) -> int:
    """Accurate MP3 duration by walking MPEG frame headers.

    The old first-frame CBR estimate is badly wrong for VBR files (and
    for files whose first frame is a Xing header), and a wrong duration
    makes every online cover/lyrics candidate fail the duration check.
    Walking frames is exact for both CBR and VBR Layer III streams.
    """
    rates_v1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
    rates_v2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
    sample_rates = {3: [44100, 48000, 32000, 0], 2: [22050, 24000, 16000, 0], 0: [11025, 12000, 8000, 0]}
    pos = 0
    frames = 0
    total_samples = 0
    rate_ref = 0
    misses = 0
    while pos + 4 <= len(data) and misses < 4096:
        b = data[pos:pos + 4]
        if b[0] != 0xFF or b[1] & 0xE0 != 0xE0:
            pos += 1
            misses += 1
            continue
        version = (b[1] >> 3) & 3
        layer = (b[1] >> 1) & 3
        br_index = (b[2] >> 4) & 15
        sr_index = (b[2] >> 2) & 3
        if version == 1 or layer != 1 or br_index in (0, 15) or sr_index == 3:
            pos += 1
            misses += 1
            continue
        rate = sample_rates[version][sr_index]
        bitrate = (rates_v1 if version == 3 else rates_v2)[br_index] * 1000
        if not rate or not bitrate:
            pos += 1
            misses += 1
            continue
        padding = (b[2] >> 1) & 1
        frame_len = (144 * bitrate // rate + padding) if version == 3 else (72 * bitrate // rate + padding)
        if frame_len < 4:
            pos += 1
            misses += 1
            continue
        frames += 1
        rate_ref = rate
        total_samples += 1152 if version == 3 else 576
        pos += frame_len
        misses = 0
    if frames and rate_ref:
        return int(total_samples / rate_ref)
    return 0

# ------------------------------------------------------------------ FLAC picture / Vorbis comments
def _picture_block(data: bytes) -> tuple[str, bytes]:
    if len(data) < 32:
        return "", b""
    try:
        p = 4
        mime_len = int.from_bytes(data[p:p + 4], "big"); p += 4
        mime = data[p:p + mime_len].decode("ascii", "ignore"); p += mime_len
        desc_len = int.from_bytes(data[p:p + 4], "big"); p += 4 + desc_len + 16
        image_len = int.from_bytes(data[p:p + 4], "big"); p += 4
        return mime, data[p:p + image_len]
    except (IndexError, ValueError):
        return "", b""


def _vorbis_fields(packet: bytes, offset: int) -> dict:
    fields: dict = {}
    try:
        pos = offset
        vendor_len = int.from_bytes(packet[pos:pos + 4], "little"); pos += 4 + vendor_len
        count = int.from_bytes(packet[pos:pos + 4], "little"); pos += 4
        for _ in range(min(count, 1000)):
            n = int.from_bytes(packet[pos:pos + 4], "little"); pos += 4
            pair = packet[pos:pos + n].decode("utf-8", "replace"); pos += n
            key, _, value = pair.partition("=")
            fields.setdefault(key.upper(), value)
    except (IndexError, ValueError):
        pass
    return fields


def _ogg_tags(path: Path) -> tuple[dict, str]:
    """Ogg Vorbis / Opus: demux the first pages, parse the comment packet."""
    meta: dict = {}
    cover = ""
    try:
        raw = path.read_bytes()[:8 * 1024 * 1024]
    except OSError:
        return meta, cover
    stream = bytearray()
    pos = 0
    while raw[pos:pos + 4] == b"OggS" and len(stream) < 4 * 1024 * 1024:
        if pos + 27 > len(raw):
            break
        seg_count = raw[pos + 26]
        seg_table = raw[pos + 27:pos + 27 + seg_count]
        body_start = pos + 27 + seg_count
        body_len = sum(seg_table)
        stream += raw[body_start:body_start + body_len]
        pos = body_start + body_len
        if b"\x03vorbis" in stream or b"OpusTags" in stream:
            # One extra page is enough for virtually all comment packets.
            if raw[pos:pos + 4] != b"OggS":
                break
    fields: dict = {}
    idx = stream.find(b"\x03vorbis")
    if idx >= 0:
        fields = _vorbis_fields(bytes(stream), idx + 7)
    else:
        idx = stream.find(b"OpusTags")
        if idx >= 0:
            fields = _vorbis_fields(bytes(stream), idx + 8)
    for key, target in (("TITLE", "title"), ("ARTIST", "artist"), ("ALBUM", "album"), ("LYRICS", "lyrics")):
        if fields.get(key):
            meta[target] = fields[key]
    picture = fields.get("METADATA_BLOCK_PICTURE", "")
    if picture:
        try:
            mime, image = _picture_block(base64.b64decode(picture))
            if image and len(image) <= MAX_COVER:
                cover = f"data:{mime or 'image/jpeg'};base64," + base64.b64encode(image).decode("ascii")
        except (ValueError, TypeError):
            pass
    return meta, cover


# ------------------------------------------------------------------ MP4 / M4A
def _mp4_atoms(buf: bytes, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(buf[pos:pos + 4], "big")
        kind = buf[pos + 4:pos + 8]
        head = 8
        if size == 1 and pos + 16 <= end:
            size = int.from_bytes(buf[pos + 8:pos + 16], "big")
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end + 8:
            break
        yield kind, pos + head, min(pos + size, end)
        pos += size


def _mp4_tags(path: Path) -> tuple[dict, str, int]:
    meta: dict = {}
    cover = ""
    duration = 0
    size = path.stat().st_size
    with path.open("rb") as f:
        duration = _mp4_duration(f, size)
        head = f.read(min(size, 8 * 1024 * 1024))
        region = head
        if b"moov" not in region and size > len(head):
            f.seek(max(0, size - 32 * 1024 * 1024))
            region = f.read(32 * 1024 * 1024)
    ilst = None
    for kind, start, end in _mp4_atoms(region, 0, len(region)):
        if kind != b"moov":
            continue
        for kind2, start2, end2 in _mp4_atoms(region, start, end):
            containers = [(start2, end2)] if kind2 == b"meta" else []
            if kind2 == b"udta":
                for kind3, start3, end3 in _mp4_atoms(region, start2, end2):
                    if kind3 == b"meta":
                        containers.append((start3, end3))
            for meta_start, meta_end in containers:
                # 'meta' carries 4 bytes of version/flags before its children.
                for kind4, start4, end4 in _mp4_atoms(region, meta_start + 4, meta_end):
                    if kind4 == b"ilst":
                        ilst = (start4, end4)
    if ilst:
        text_keys = {b"\xa9nam": "title", b"\xa9ART": "artist", b"aART": "artist",
                     b"\xa9alb": "album", b"\xa9lyr": "lyrics"}
        for kind, start, end in _mp4_atoms(region, ilst[0], ilst[1]):
            for sub, sub_start, sub_end in _mp4_atoms(region, start, end):
                if sub != b"data" or sub_start + 8 > sub_end:
                    continue
                payload = region[sub_start + 8:sub_end]
                if kind in text_keys:
                    try:
                        meta[text_keys[kind]] = payload.decode("utf-8", "replace").strip("\x00 \r\n")
                    except UnicodeError:
                        pass
                elif kind == b"covr" and not cover and len(payload) <= MAX_COVER:
                    mime = "image/png" if payload[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
                    cover = f"data:{mime};base64," + base64.b64encode(payload).decode("ascii")
    return meta, cover, duration


def _mp4_duration(f, size: int) -> int:
    """Read the movie header duration without loading the audio payload."""
    end = min(size, 1024 * 1024 * 1024)
    pos = 0
    while pos + 8 <= end:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8: break
        box_size, kind = int.from_bytes(header[:4], "big"), header[4:8]
        head_size = 8
        if box_size == 1:
            ext = f.read(8); head_size += 8
            if len(ext) != 8: break
            box_size = int.from_bytes(ext, "big")
        elif box_size == 0:
            box_size = end - pos
        if box_size < head_size: break
        if kind == b"moov":
            child = pos + head_size
            box_end = min(pos + box_size, end)
            while child + 8 <= box_end:
                f.seek(child); h = f.read(8)
                child_size, child_kind = int.from_bytes(h[:4], "big"), h[4:8]
                ch = 8
                if child_size == 1:
                    ext = f.read(8); ch += 8
                    if len(ext) != 8: break
                    child_size = int.from_bytes(ext, "big")
                if child_size < ch: break
                if child_kind == b"mvhd":
                    f.seek(child + ch); data = f.read(32)
                    if not data: return 0
                    version = data[0]
                    if version == 1 and len(data) >= 32:
                        scale = int.from_bytes(data[20:24], "big")
                        duration = int.from_bytes(data[24:32], "big")
                    elif len(data) >= 20:
                        scale = int.from_bytes(data[12:16], "big")
                        duration = int.from_bytes(data[16:20], "big")
                    else: return 0
                    return int(duration / scale) if scale else 0
                child += child_size
            return 0
        pos += box_size
    return 0


# ------------------------------------------------------------------ per-file tags
def _tags(path: Path, allow_cover: bool = True, allow_lyrics: bool = True) -> tuple[dict, int, str, dict]:
    meta: dict = {}
    duration = 0
    cover = ""
    size = path.stat().st_size
    suffix = path.suffix.lower()
    with path.open("rb") as f:
        head = f.read(10)
        if head[:3] == b"ID3":
            tag_size = 10 + _synchsafe(head[6:10])
            f.seek(0)
            meta, cover = _parse_id3(f.read(min(tag_size, MAX_TAG)))
            if not allow_cover:
                cover = ""
            if not allow_lyrics:
                meta.pop("lyrics", None)
            if suffix == ".mp3" and size > tag_size:
                f.seek(tag_size)
                duration = _mp3_duration(f.read())
        elif suffix == ".flac":
            f.seek(0)
            if f.read(4) == b"fLaC":
                last = False
                while not last:
                    block = f.read(4)
                    if len(block) < 4: break
                    last = bool(block[0] & 0x80)
                    kind, length = block[0] & 0x7F, int.from_bytes(block[1:4], "big")
                    wanted = kind in (0, 4) or (kind == 6 and allow_cover)
                    data = f.read(length) if wanted else b""
                    if not wanted:
                        f.seek(length, 1)
                    if kind == 0 and len(data) >= 18:
                        packed = int.from_bytes(data[10:18], "big")
                        rate, samples = packed >> 44, packed & ((1 << 36) - 1)
                        duration = int(samples / rate) if rate else 0
                    elif kind == 4 and len(data) >= 8:
                        fields = _vorbis_fields(data, 0)
                        for key, target in (("TITLE", "title"), ("ARTIST", "artist"), ("ALBUM", "album"), ("LYRICS", "lyrics")):
                            if fields.get(key) and (target != "lyrics" or allow_lyrics):
                                meta[target] = fields[key]
                    elif kind == 6 and allow_cover and not cover:
                        mime, image = _picture_block(data)
                        if image and len(image) <= MAX_COVER:
                            cover = f"data:{mime or 'image/jpeg'};base64," + base64.b64encode(image).decode("ascii")
        elif suffix in (".ogg", ".opus"):
            meta, cover = _ogg_tags(path)
            if not allow_cover:
                cover = ""
            if not allow_lyrics:
                meta.pop("lyrics", None)
        elif suffix == ".wav":
            f.seek(12)
            while f.tell() + 8 <= size:
                chunk_header = f.read(8)
                if len(chunk_header) < 8: break
                chunk, length = chunk_header[:4], int.from_bytes(chunk_header[4:8], "little")
                if chunk == b"fmt ":
                    fmt = f.read(min(length, 64))
                    if len(fmt) >= 12:
                        byte_rate = int.from_bytes(fmt[8:12], "little")
                        duration = int(size / byte_rate) if byte_rate else 0
                    f.seek(length - min(length, 64) + (length & 1), 1)
                elif chunk == b"ID3 " or chunk == b"id3 ":
                    chunk_data = f.read(min(length, MAX_TAG))
                    found_meta, found_cover = _parse_id3(chunk_data)
                    meta.update({k: v for k, v in found_meta.items() if v})
                    if allow_cover and not cover:
                        cover = found_cover
                    if not allow_lyrics:
                        meta.pop("lyrics", None)
                    f.seek(length - len(chunk_data) + (length & 1), 1)
                else:
                    f.seek(length + (length & 1), 1)
        elif suffix in (".m4a", ".mp4"):
            found_meta, found_cover, duration = _mp4_tags(path)
            meta.update({k: v for k, v in found_meta.items() if v})
            if allow_cover:
                cover = found_cover
            if not allow_lyrics:
                meta.pop("lyrics", None)
    lyric = ""
    lyric_source = ""
    if allow_lyrics:
        sidecar = path.with_suffix(".lrc")
        if sidecar.is_file():
            try:
                lyric = sidecar.read_text(encoding="utf-8-sig")[:MAX_LYRICS]
                lyric_source = "sidecar" if lyric.strip() else ""
            except OSError:
                pass
        if not lyric:
            lyric = meta.get("lyrics", "")[:MAX_LYRICS]
            lyric_source = "embedded" if lyric.strip() else ""
    return meta, duration, cover, (_lyric_result(lyric) if lyric else {"word_by_word": False, "lines": []}), lyric_source


def _sidecar_cover(path: Path) -> str:
    candidates = (path.with_suffix(".jpg"), path.with_suffix(".jpeg"), path.with_suffix(".png"),
                  path.with_suffix(".webp"), path.parent / "cover.jpg", path.parent / "folder.jpg",
                  path.parent / "front.jpg", path.parent / "album.jpg",
                  path.parent / "cover.png", path.parent / "folder.png")
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size <= MAX_COVER:
                data = candidate.read_bytes()
                mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}.get(candidate.suffix.lower(), "image/jpeg")
                return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        except OSError:
            continue
    return ""


def _collect_paths(roots: list[str]) -> list[Path]:
    paths: list[Path] = []
    seen: set[str] = set()
    for raw_root in roots[:MAX_ROOTS]:
        root = Path(raw_root).expanduser()
        try:
            root = root.resolve(strict=True)
            if not root.is_dir(): continue
        except (OSError, RuntimeError):
            continue
        pending = [(root, 0)]
        while pending and len(paths) < MAX_TRACKS:
            folder, depth = pending.pop()
            if depth > MAX_DEPTH: continue
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink(): continue
                            if entry.is_dir(follow_symlinks=False):
                                pending.append((Path(entry.path), depth + 1))
                            elif Path(entry.name).suffix.lower() in SUPPORTED and entry.is_file(follow_symlinks=False):
                                path = Path(entry.path).resolve(strict=True)
                                if str(path) in seen: continue
                                seen.add(str(path))
                                paths.append(path)
                        except (OSError, RuntimeError):
                            continue
            except OSError:
                continue
    return paths


def _scan(roots: list[str], mode: str, progress=None) -> list[dict]:
    paths = _collect_paths(roots)
    total = len(paths)
    tracks: list[dict] = []
    cover_budget = MAX_COVER_TOTAL
    found = 0
    for index, path in enumerate(paths):
        key = str(path)
        try:
            meta, duration, cover, lyric, lyric_source = _tags(
                path, allow_cover=(mode != "lyrics" and cover_budget > 0),
                allow_lyrics=(mode != "covers"))
            cover_source = ""
            if cover:
                cover_source = "embedded"
            elif mode != "lyrics" and cover_budget > 0:
                cover = _sidecar_cover(path)
                if cover:
                    cover_source = "sidecar"
            cover_budget -= len(cover)
            name = meta.get("title") or path.stem
            artist = meta.get("artist", "")
            if not artist:
                for separator in (" - ", " – ", " — "):
                    if separator in name:
                        artist, name = (part.strip() for part in name.split(separator, 1))
                        break
        except (OSError, ValueError, struct.error):
            meta, duration, cover, lyric = {}, 0, "", {"word_by_word": False, "lines": []}
            name, artist, cover_source, lyric_source = path.stem, "", "", ""
        if not cover or not lyric.get("lines"):
            cached = _meta_cache_load(path)
            if cached:
                if not cover and cached.get("cover"):
                    cover = str(cached["cover"])
                    cover_source = str(cached.get("cover_source") or "cache")
                cached_lyrics = cached.get("lyrics")
                if not lyric.get("lines") and isinstance(cached_lyrics, dict) and cached_lyrics.get("lines"):
                    lyric = cached_lyrics
                    lyric_source = str(cached.get("lyrics_source") or "cache")
        track = {"id": key, "mid": key, "name": name, "singer": artist,
                 "album": meta.get("album", ""), "duration": duration,
                 "cover": cover, "lyrics": lyric, "vip": False, "local_path": key,
                 "cover_source": cover_source, "lyrics_source": lyric_source}
        tracks.append(track)
        if (mode == "covers" and cover) or (mode == "lyrics" and lyric.get("lines")) or \
                (mode == "index" and (cover or lyric.get("lines"))):
            found += 1
        if progress:
            progress(index + 1, total, found, name, "scan")
    if mode in ("covers", "lyrics"):
        _enrich(tracks, mode, progress)
    tracks.sort(key=lambda track: (track["name"].casefold(), track["id"].casefold()))
    return tracks


def _enrich(tracks: list[dict], mode: str, progress=None) -> None:
    """Fill missing covers/lyrics from the online chain, 4 at a time."""
    if mode == "covers":
        missing = [t for t in tracks if not t.get("cover")]
    else:
        missing = [t for t in tracks if not t.get("lyrics", {}).get("lines")]
    total = len(missing)
    if not total:
        return
    done = 0
    found = sum(1 for t in tracks if (t.get("cover") if mode == "covers" else t.get("lyrics", {}).get("lines")))
    lock = threading.Lock()
    pending: dict[str, dict] = {}

    def work(track: dict) -> None:
        nonlocal done, found
        if mode == "covers":
            cover, source = fetch_cover(track["name"], track["singer"], track["album"], track["duration"])
            if not cover:
                cover = _musicbrainz_cover(track["singer"], track["album"])
                source = "musicbrainz" if cover else ""
            if cover:
                track["cover"] = cover
                track["cover_source"] = source
                with lock:
                    pending[track["id"]] = {"cover": cover, "cover_source": source}
        else:
            lyric, source = fetch_lyrics(track["name"], track["singer"], track["album"], track["duration"])
            if lyric.get("lines"):
                track["lyrics"] = lyric
                track["lyrics_source"] = source
                with lock:
                    pending[track["id"]] = {"lyrics": lyric, "lyrics_source": source}
        with lock:
            done += 1
            if (track.get("cover") if mode == "covers" else track.get("lyrics", {}).get("lines")):
                found += 1
            if progress:
                progress(done, total, found, track["name"], "fetch")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, missing))
    for key, fields in pending.items():
        _meta_cache_store(Path(key), fields)


async def scan_local_library(roots: list[str], mode: str = "index", progress=None) -> list[dict]:
    """Scan user-selected SteamOS paths without following symlinks."""
    if not isinstance(roots, list) or any(not isinstance(item, str) for item in roots):
        return []
    if mode not in ("index", "covers", "lyrics"):
        return []
    return await asyncio.to_thread(_scan, roots, mode, progress)
