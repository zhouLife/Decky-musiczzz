"""Local audio discovery with accurate duration parsing and multi-source metadata matching."""

import asyncio
import base64
import hashlib
import json
import os
import re
import struct
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from pathlib import Path

SUPPORTED = {".mp3", ".flac", ".ogg", ".m4a", ".mp4", ".wav"}
MAX_ROOTS = 32
MAX_TRACKS = 10000
MAX_DEPTH = 32
# 本地内嵌/同目录封面放宽到 1MB，避免原版 64KB 导致绝大部分内嵌封面被丢弃
MAX_LOCAL_COVER = 1024 * 1024
MAX_LYRICS = 1024 * 1024
APP_VERSION = "0.1.10"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MB_USER_AGENT = f"Decky-musiczzz/{APP_VERSION} (https://github.com/zhouLife/Decky-musiczzz)"

_mb_lock = threading.Lock()
_mb_last_request = 0.0
_cover_cache: dict[str, str] = {}
_lyric_cache: dict[str, dict] = {}

# 在线获取到的封面/歌词按文件持久化到插件缓存目录，重启后扫描自动回填，
# 不必每次重新联网获取；音乐文件本身不做任何修改。
# 键 = 路径 + 大小 + 修改时间，文件被替换后会自动重新获取。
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
    if enc == 0:
        # 兼容国内常见的 GB18030/GBK 编码标签与 UTF-8
        for codec in ("utf-8", "gb18030", "latin1"):
            try:
                return body.decode(codec).strip("\x00\ufeff \r\n")
            except UnicodeError:
                continue
        return body.decode("latin1", "replace").strip("\x00\ufeff \r\n")
    codec = {1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "utf-8")
    try:
        return body.decode(codec, "replace").strip("\x00\ufeff \r\n")
    except (LookupError, UnicodeError):
        return ""


def _parse_lrc_lines(raw: str) -> list[tuple[int, str]]:
    parsed: list[tuple[int, str]] = []
    for line in raw.splitlines():
        tags = list(re.finditer(r"\[(\d{1,3}):(\d{1,2})(?:\.(\d{1,3}))?\]", line))
        if not tags:
            continue
        text = line[tags[-1].end():].strip()
        for match in tags:
            frac = match.group(3) or "0"
            ms = int(match.group(1)) * 60000 + int(match.group(2)) * 1000 + int((frac + "00")[:3])
            parsed.append((ms, text))
    return parsed


def _lrc(raw: str, trans_raw: str = "") -> dict:
    raw_items = _parse_lrc_lines(raw)
    if not raw_items:
        return _plain_lyric(raw)

    trans_map: dict[int, str] = {}
    if trans_raw:
        for ms, tr_text in _parse_lrc_lines(trans_raw):
            if tr_text and tr_text != "//":
                trans_map[ms] = tr_text

    # 按时间排序并合并同时间戳的双语行（本地双语 LRC 常见同时间戳两行：原文 + 译文）
    raw_items.sort(key=lambda x: x[0])
    lines: list[dict] = []
    for ms, text in raw_items:
        if lines and lines[-1]["t_ms"] == ms:
            if text and text != lines[-1]["text"] and not lines[-1].get("tr"):
                lines[-1]["tr"] = text
            continue
        item: dict = {"t_ms": ms, "text": text}
        if ms in trans_map and trans_map[ms] != text:
            item["tr"] = trans_map[ms]
        lines.append(item)

    for i, line in enumerate(lines[:-1]):
        line["end_ms"] = lines[i + 1]["t_ms"]
    return {"word_by_word": False, "synced": True, "lines": lines}


def _plain_lyric(raw: str) -> dict:
    text = raw.strip()[:MAX_LYRICS]
    return (
        {"word_by_word": False, "synced": False, "lines": [{"t_ms": 0, "text": text}]}
        if text
        else {"word_by_word": False, "lines": []}
    )


def _http_json(
    url: str,
    headers: dict | None = None,
    data: bytes | None = None,
    timeout: float = 6,
) -> dict | list | None:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"}
    if headers:
        req_headers.update(headers)
    try:
        request = Request(url, data=data, headers=req_headers)
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024).decode("utf-8", "replace")
            return json.loads(raw)
    except (OSError, ValueError, HTTPError, URLError):
        return None


def _clean_filename_title(stem: str) -> tuple[str, str]:
    """从文件名提取 (artist, title)，自动剥离前导曲目序号如 '01. '、'01 - '。"""
    s = re.sub(r"^\s*\d{1,3}[\s._-]+", "", stem).strip()
    for separator in (" - ", " – ", " — ", "_"):
        if separator in s:
            parts = [p.strip() for p in s.split(separator, 1)]
            if parts[0] and parts[1]:
                return parts[0], parts[1]
    return "", s


# ==================== 本地音频时长与内嵌标签解析 ====================

def _parse_id3v2(f, size: int, allow_cover: bool, allow_lyrics: bool) -> tuple[dict, int, str, int]:
    """解析前置 ID3v2 标签，返回 (meta, duration_from_tlen, cover, audio_offset)。"""
    meta: dict = {}
    tlen_duration = 0
    cover = ""
    f.seek(0)
    head = f.read(10)
    if len(head) < 10 or head[:3] != b"ID3":
        return meta, 0, "", 0

    offset = 10 + _synchsafe(head[6:10])
    version = head[3]
    flags = head[5]
    if flags & 0x40:
        ext_head = f.read(4)
        if len(ext_head) == 4:
            ext_size = _synchsafe(ext_head) if version == 4 else int.from_bytes(ext_head, "big")
            f.seek(10 + ext_size)

    while f.tell() + (6 if version == 2 else 10) <= min(offset, size):
        if version == 2:
            frame = f.read(6)
            if not frame.strip(b"\x00"):
                break
            fid = frame[:3].decode("ascii", "ignore")
            length = int.from_bytes(frame[3:6], "big")
            fid_map = {
                "TT2": "TIT2",
                "TP1": "TPE1",
                "TAL": "TALB",
                "ULT": "USLT",
                "TLE": "TLEN",
                "PIC": "APIC",
            }
            fid = fid_map.get(fid, fid)
        else:
            frame = f.read(10)
            if not frame.strip(b"\x00"):
                break
            fid = frame[:4].decode("ascii", "ignore")
            length = _synchsafe(frame[4:8]) if version == 4 else int.from_bytes(frame[4:8], "big")

        if length <= 0 or f.tell() + length > offset:
            break

        wanted = (fid != "APIC" or allow_cover) and (fid != "USLT" or allow_lyrics)
        if not wanted:
            f.seek(length, 1)
            continue

        payload = f.read(length)
        if fid in ("TIT2", "TPE1", "TALB"):
            val = _text(payload)
            if val:
                meta[{"TIT2": "title", "TPE1": "artist", "TALB": "album"}[fid]] = val
        elif fid == "TLEN":
            val = _text(payload)
            if val.isdigit() and int(val) > 0:
                tlen_duration = int(int(val) / 1000)
        elif fid == "USLT" and allow_lyrics and len(payload) > 4:
            term = b"\x00\x00" if payload[0] in (1, 2) else b"\x00"
            start = payload.find(term, 4)
            val = _text(payload[:1] + payload[start + len(term):]) if start >= 0 else _text(payload)
            if val:
                meta["lyrics"] = val
        elif fid == "APIC" and allow_cover and not cover and len(payload) > 5:
            enc = payload[0]
            if version == 2:
                fmt = payload[1:4].decode("ascii", "ignore").lower()
                mime = "image/png" if fmt == "png" else "image/jpeg"
                p = 5
            else:
                mime_end = payload.find(b"\x00", 1)
                if mime_end <= 0:
                    continue
                mime = payload[1:mime_end].decode("ascii", "ignore") or "image/jpeg"
                p = mime_end + 2
            term = b"\x00\x00" if enc in (1, 2) else b"\x00"
            if enc in (1, 2) and payload[p:p + 2] in (b"\xff\xfe", b"\xfe\xff"):
                p += 2
            end = payload.find(term, p)
            image = payload[end + len(term):] if end >= 0 else b""
            if not image.startswith((b"\xff\xd8", b"\x89PNG", b"RIFF")):
                for sig in (b"\xff\xd8\xff", b"\x89PNG"):
                    idx = payload.find(sig)
                    if idx > 0:
                        image = payload[idx:]
                        mime = "image/png" if sig == b"\x89PNG" else "image/jpeg"
                        break
            if 0 < len(image) <= MAX_LOCAL_COVER:
                cover = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")

    return meta, tlen_duration, cover, min(offset, size)


def _parse_id3v1(f, size: int, meta: dict):
    if size < 128:
        return
    f.seek(size - 128)
    tag = f.read(128)
    if len(tag) == 128 and tag[:3] == b"TAG":
        for key, raw in (("title", tag[3:33]), ("artist", tag[33:63]), ("album", tag[63:93])):
            if not meta.get(key):
                val = _text(b"\x00" + raw.rstrip(b"\x00 "))
                if val:
                    meta[key] = val


def _mp3_duration(f, size: int, offset: int) -> int:
    """精确解析 MP3 时长：支持 MPEG 1/2/2.5 Layer I/II/III，支持 Xing/Info/VBRI VBR 帧头与 CBR 计算。"""
    if size <= offset + 4:
        return 0
    f.seek(offset)
    buf = f.read(min(131072, size - offset))
    bitrates_v1_l3 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
    bitrates_v2_l3 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
    bitrates_v1_l2 = [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0]
    bitrates_v1_l1 = [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0]
    srates_table = {
        3: [44100, 48000, 32000, 0],
        2: [22050, 24000, 16000, 0],
        0: [11025, 12000, 8000, 0],
    }

    limit = len(buf) - 4
    for i in range(limit):
        if buf[i] != 0xFF or (buf[i + 1] & 0xE0) != 0xE0:
            continue
        b1, b2 = buf[i + 1], buf[i + 2]
        ver_id = (b1 >> 3) & 3
        layer_id = (b1 >> 1) & 3
        br_idx = (b2 >> 4) & 0x0F
        sr_idx = (b2 >> 2) & 0x03
        if ver_id == 1 or layer_id == 0 or br_idx in (0, 15) or sr_idx == 3:
            continue

        srate = srates_table[ver_id][sr_idx]
        if not srate:
            continue

        if ver_id == 3:
            bitrate = (
                bitrates_v1_l3[br_idx]
                if layer_id == 1
                else bitrates_v1_l2[br_idx]
                if layer_id == 2
                else bitrates_v1_l1[br_idx]
            )
            samples_per_frame = 384 if layer_id == 3 else 1152
        else:
            bitrate = bitrates_v2_l3[br_idx]
            samples_per_frame = 384 if layer_id == 3 else (576 if layer_id == 1 else 1152)

        if not bitrate:
            continue

        frame_bytes = buf[i:min(i + 512, len(buf))]
        for xing_tag in (b"Xing", b"Info"):
            x_pos = frame_bytes.find(xing_tag)
            if 0 < x_pos <= 64 and x_pos + 12 <= len(frame_bytes):
                flags = int.from_bytes(frame_bytes[x_pos + 4:x_pos + 8], "big")
                if flags & 0x01:
                    total_frames = int.from_bytes(frame_bytes[x_pos + 8:x_pos + 12], "big")
                    if total_frames > 0:
                        return int(round(total_frames * samples_per_frame / srate))

        vbri_pos = frame_bytes.find(b"VBRI")
        if 0 < vbri_pos <= 64 and vbri_pos + 18 <= len(frame_bytes):
            total_frames = int.from_bytes(frame_bytes[vbri_pos + 14:vbri_pos + 18], "big")
            if total_frames > 0:
                return int(round(total_frames * samples_per_frame / srate))

        audio_bytes = max(0, size - (offset + i))
        return int(round(audio_bytes * 8 / (bitrate * 1000)))
    return 0


def _flac_tags_and_duration(
    f,
    size: int,
    offset: int,
    meta: dict,
    cover: str,
    allow_cover: bool,
    allow_lyrics: bool,
) -> tuple[int, str]:
    duration = 0
    f.seek(offset)
    if f.read(4) != b"fLaC":
        f.seek(0)
        chunk = f.read(min(65536, size))
        idx = chunk.find(b"fLaC")
        if idx < 0:
            return 0, cover
        f.seek(idx + 4)

    last = False
    while not last and f.tell() + 4 <= size:
        block = f.read(4)
        if len(block) < 4:
            break
        last = bool(block[0] & 0x80)
        kind, length = block[0] & 0x7F, int.from_bytes(block[1:4], "big")
        if length < 0 or f.tell() + length > size:
            break
        wanted = kind in (0, 4) or (kind == 6 and allow_cover and not cover)
        if not wanted:
            f.seek(length, 1)
            continue
        data = f.read(length)
        if kind == 0 and len(data) >= 18:
            packed = int.from_bytes(data[10:18], "big")
            rate, samples = packed >> 44, packed & ((1 << 36) - 1)
            if rate > 0 and samples > 0:
                duration = int(round(samples / rate))
        elif kind == 4 and len(data) >= 8:
            pos = 0
            vendor_len = int.from_bytes(data[pos:pos + 4], "little")
            pos += 4 + vendor_len
            if pos + 4 <= len(data):
                count = int.from_bytes(data[pos:pos + 4], "little")
                pos += 4
                for _ in range(min(count, 1000)):
                    if pos + 4 > len(data):
                        break
                    n = int.from_bytes(data[pos:pos + 4], "little")
                    pos += 4
                    if n < 0 or pos + n > len(data):
                        break
                    pair = data[pos:pos + n].decode("utf-8", "replace")
                    pos += n
                    k, _, v = pair.partition("=")
                    key = k.strip().upper()
                    v = v.strip()
                    if not v:
                        continue
                    if key in ("TITLE", "ARTIST", "ALBUM"):
                        meta[{"TITLE": "title", "ARTIST": "artist", "ALBUM": "album"}[key]] = v
                    elif key in ("LYRICS", "UNSYNCEDLYRICS") and allow_lyrics:
                        meta["lyrics"] = v
        elif kind == 6 and allow_cover and not cover and len(data) >= 32:
            p = 4
            mime_len = int.from_bytes(data[p:p + 4], "big")
            p += 4
            mime = data[p:p + mime_len].decode("ascii", "ignore") or "image/jpeg"
            p += mime_len
            desc_len = int.from_bytes(data[p:p + 4], "big")
            p += 4 + desc_len + 16
            if p + 4 <= len(data):
                image_len = int.from_bytes(data[p:p + 4], "big")
                p += 4
                image = data[p:p + image_len]
                if 0 < len(image) <= MAX_LOCAL_COVER:
                    cover = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
    return duration, cover


def _ogg_tags_and_duration(f, size: int, meta: dict, allow_lyrics: bool) -> int:
    f.seek(0)
    head = f.read(min(65536, size))
    sample_rate = 0
    if b"\x01vorbis" in head:
        idx = head.find(b"\x01vorbis")
        if idx + 15 <= len(head):
            sample_rate = int.from_bytes(head[idx + 11:idx + 15], "little")
        c_idx = head.find(b"\x03vorbis", idx)
        if c_idx > 0:
            pos = c_idx + 7
            if pos + 4 <= len(head):
                v_len = int.from_bytes(head[pos:pos + 4], "little")
                pos += 4 + v_len
                if pos + 4 <= len(head):
                    cnt = int.from_bytes(head[pos:pos + 4], "little")
                    pos += 4
                    for _ in range(min(cnt, 200)):
                        if pos + 4 > len(head):
                            break
                        n = int.from_bytes(head[pos:pos + 4], "little")
                        pos += 4
                        if n < 0 or pos + n > len(head):
                            break
                        pair = head[pos:pos + n].decode("utf-8", "replace")
                        pos += n
                        k, _, v = pair.partition("=")
                        key = k.strip().upper()
                        if key in ("TITLE", "ARTIST", "ALBUM") and v.strip():
                            meta[{"TITLE": "title", "ARTIST": "artist", "ALBUM": "album"}[key]] = v.strip()
                        elif key in ("LYRICS", "UNSYNCEDLYRICS") and allow_lyrics and v.strip():
                            meta["lyrics"] = v.strip()
    elif b"OpusHead" in head:
        sample_rate = 48000

    if sample_rate <= 0:
        return 0

    tail_size = min(65536, size)
    f.seek(size - tail_size)
    tail = f.read(tail_size)
    pos = tail.rfind(b"OggS")
    while pos >= 0:
        if pos + 14 <= len(tail):
            granule = int.from_bytes(tail[pos + 6:pos + 14], "little", signed=True)
            if granule > 0:
                return int(granule / sample_rate)
        pos = tail.rfind(b"OggS", 0, pos)
    return 0


def _mp4_tags_and_duration(
    f,
    size: int,
    meta: dict,
    cover: str,
    allow_cover: bool,
    allow_lyrics: bool,
) -> tuple[int, str]:
    duration = 0
    end = min(size, 1024 * 1024 * 1024)
    containers = {b"moov", b"udta", b"trak", b"mdia", b"meta", b"ilst"}

    def walk(start: int, stop: int, depth: int = 0):
        nonlocal duration, cover
        if depth > 8:
            return
        pos = start
        while pos + 8 <= stop:
            f.seek(pos)
            header = f.read(8)
            if len(header) < 8:
                break
            box_size, kind = int.from_bytes(header[:4], "big"), header[4:8]
            head_size = 8
            if box_size == 1:
                ext = f.read(8)
                if len(ext) != 8:
                    break
                box_size = int.from_bytes(ext, "big")
                head_size = 16
            elif box_size == 0:
                box_size = stop - pos
            if box_size < head_size or pos + box_size > stop:
                break

            payload_start = pos + head_size
            payload_end = pos + box_size

            if kind in (b"mvhd", b"mdhd") and duration == 0:
                f.seek(payload_start)
                data = f.read(32)
                if data:
                    ver = data[0]
                    if ver == 1 and len(data) >= 32:
                        scale = int.from_bytes(data[20:24], "big")
                        dur = int.from_bytes(data[24:32], "big")
                    elif len(data) >= 20:
                        scale = int.from_bytes(data[12:16], "big")
                        dur = int.from_bytes(data[16:20], "big")
                    else:
                        scale, dur = 0, 0
                    if scale > 0 and 0 < dur < (1 << 62):
                        duration = int(dur / scale)
            elif kind in containers:
                extra = 4 if kind == b"meta" else 0
                walk(payload_start + extra, payload_end, depth + 1)
            elif kind in (b"\xa9nam", b"\xa9ART", b"\xa9alb", b"\xa9lyr", b"covr"):
                sub = payload_start
                while sub + 16 <= payload_end:
                    f.seek(sub)
                    dh = f.read(16)
                    if len(dh) < 16:
                        break
                    d_size, d_kind = int.from_bytes(dh[:4], "big"), dh[4:8]
                    if d_size < 16 or sub + d_size > payload_end:
                        break
                    if d_kind == b"data":
                        d_type = int.from_bytes(dh[8:12], "big")
                        body_len = d_size - 16
                        if kind == b"covr" and allow_cover and not cover and 0 < body_len <= MAX_LOCAL_COVER:
                            img = f.read(body_len)
                            mime = "image/png" if d_type == 14 or img.startswith(b"\x89PNG") else "image/jpeg"
                            cover = f"data:{mime};base64," + base64.b64encode(img).decode("ascii")
                        elif kind != b"covr" and 0 < body_len <= MAX_LYRICS:
                            txt = f.read(min(body_len, 65536)).decode("utf-8", "replace").strip("\x00 ")
                            if txt:
                                if kind == b"\xa9nam":
                                    meta["title"] = txt
                                elif kind == b"\xa9ART":
                                    meta["artist"] = txt
                                elif kind == b"\xa9alb":
                                    meta["album"] = txt
                                elif kind == b"\xa9lyr" and allow_lyrics:
                                    meta["lyrics"] = txt
                        break
                    sub += d_size
            pos += box_size

    walk(0, end)
    return duration, cover


def _wav_duration(f, size: int, offset: int) -> int:
    f.seek(offset if offset > 0 else 12)
    byte_rate = 0
    data_size = size
    while f.tell() + 8 <= size:
        header = f.read(8)
        if len(header) < 8:
            break
        chunk, length = header[:4], int.from_bytes(header[4:8], "little")
        if chunk == b"fmt ":
            fmt = f.read(min(length, 64))
            if len(fmt) >= 12:
                byte_rate = int.from_bytes(fmt[8:12], "little")
            if length > 64:
                f.seek(length - 64 + (length & 1), 1)
        elif chunk == b"data":
            data_size = length
            break
        else:
            f.seek(length + (length & 1), 1)
    return int(data_size / byte_rate) if byte_rate > 0 else 0


def _tags(path: Path, allow_cover: bool = True, allow_lyrics: bool = True) -> tuple[dict, int, str, dict]:
    """提取本地音频标签、精确时长、内嵌封面与歌词（修复 ID3 与后缀解析互斥导致 00:00 的问题）。"""
    size = path.stat().st_size
    ext = path.suffix.lower()
    with path.open("rb") as f:
        meta, duration, cover, offset = _parse_id3v2(f, size, allow_cover, allow_lyrics)

        if ext == ".flac":
            flac_dur, cover = _flac_tags_and_duration(f, size, offset, meta, cover, allow_cover, allow_lyrics)
            if flac_dur > 0:
                duration = flac_dur
        elif ext == ".mp3":
            if duration <= 0:
                duration = _mp3_duration(f, size, offset)
            if not meta.get("title") or not meta.get("artist"):
                _parse_id3v1(f, size, meta)
        elif ext in (".m4a", ".mp4"):
            mp4_dur, cover = _mp4_tags_and_duration(f, size, meta, cover, allow_cover, allow_lyrics)
            if mp4_dur > 0:
                duration = mp4_dur
        elif ext == ".ogg":
            ogg_dur = _ogg_tags_and_duration(f, size, meta, allow_lyrics)
            if ogg_dur > 0:
                duration = ogg_dur
        elif ext == ".wav":
            wav_dur = _wav_duration(f, size, offset)
            if wav_dur > 0:
                duration = wav_dur

    sidecar = path.with_suffix(".lrc")
    lyric = ""
    if allow_lyrics and sidecar.is_file():
        for enc in ("utf-8-sig", "gb18030", "utf-16"):
            try:
                lyric = sidecar.read_text(encoding=enc)[:MAX_LYRICS]
                if lyric:
                    break
            except (OSError, UnicodeError):
                continue
    if not lyric:
        lyric = meta.get("lyrics", "")[:MAX_LYRICS]

    parsed_lyric = _lrc(lyric) if lyric else {"word_by_word": False, "lines": []}
    return meta, max(0, int(duration)), cover, parsed_lyric


def _sidecar_cover(path: Path) -> str:
    candidates = (
        path.with_suffix(".jpg"),
        path.with_suffix(".jpeg"),
        path.with_suffix(".png"),
        path.with_suffix(".webp"),
        path.parent / "cover.jpg",
        path.parent / "cover.png",
        path.parent / "folder.jpg",
        path.parent / "front.jpg",
        path.parent / "album.jpg",
    )
    for candidate in candidates:
        try:
            if candidate.is_file() and 0 < candidate.stat().st_size <= MAX_LOCAL_COVER:
                data = candidate.read_bytes()
                mime = {
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".png": "image/png",
                    ".webp": "image/webp",
                }.get(candidate.suffix.lower(), "image/jpeg")
                return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        except OSError:
            continue
    return ""


# ==================== 多源在线接口（国内：网易云/QQ/酷狗 + 国外：iTunes/LRCLIB/MusicBrainz） ====================

def _norm(s: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", s.casefold())


def _is_match(target_title: str, target_artist: str, cand_title: str, cand_artist: str) -> bool:
    t1, t2 = _norm(target_title), _norm(cand_title)
    if not t1 or not t2:
        return False
    if t1 != t2 and t1 not in t2 and t2 not in t1:
        return False
    if target_artist and cand_artist:
        a1, a2 = _norm(target_artist), _norm(cand_artist)
        if a1 and a2 and a1 not in a2 and a2 not in a1:
            return False
    return True


def _https_cover(url: str) -> str:
    if not url:
        return ""
    if url.startswith("http://"):
        url = "https://" + url[7:]
    if "music.126.net" in url and "param=" not in url:
        url += ("&" if "?" in url else "?") + "param=300y300"
    return url


def online_netease_web(title: str, artist: str, need_cover: bool = False, need_lyrics: bool = False) -> dict:
    """网易云音乐 Web 免登录直连查询（支持中英文封面、时长、原词+中文翻译双语歌词）。"""
    result = {"cover": "", "lyrics": {"word_by_word": False, "lines": []}, "duration": 0}
    keyword = f"{title} {artist}".strip()
    if not keyword:
        return result

    headers = {
        "Referer": "https://music.163.com/",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    body = urlencode({"s": keyword, "type": 1, "offset": 0, "limit": 8}).encode("utf-8")
    data = _http_json("https://music.163.com/api/search/get/web", headers=headers, data=body, timeout=5)
    songs = (data.get("result") or {}).get("songs") if isinstance(data, dict) else None
    if not isinstance(songs, list) or not songs:
        return result

    chosen = None
    for s in songs:
        if not isinstance(s, dict):
            continue
        c_title = str(s.get("name") or "")
        artists = s.get("artists") or []
        c_artist = " ".join(str(a.get("name", "")) for a in artists if isinstance(a, dict))
        if _is_match(title, artist, c_title, c_artist):
            chosen = s
            break
    if chosen is None:
        chosen = songs[0] if isinstance(songs[0], dict) else None
    if not chosen:
        return result

    song_id = chosen.get("id")
    dur_ms = chosen.get("duration")
    if isinstance(dur_ms, (int, float)) and dur_ms > 0:
        result["duration"] = int(dur_ms / 1000)

    if need_cover:
        album = chosen.get("album")
        if isinstance(album, dict) and isinstance(album.get("picUrl"), str) and album["picUrl"]:
            result["cover"] = _https_cover(album["picUrl"])
        elif song_id:
            detail_url = f"https://music.163.com/api/song/detail/?id={song_id}&ids=%5B{song_id}%5D"
            d_data = _http_json(detail_url, headers={"Referer": "https://music.163.com/"}, timeout=5)
            d_songs = d_data.get("songs") if isinstance(d_data, dict) else None
            if isinstance(d_songs, list) and d_songs and isinstance(d_songs[0], dict):
                al = d_songs[0].get("album") or {}
                if isinstance(al.get("picUrl"), str):
                    result["cover"] = _https_cover(al["picUrl"])

    if need_lyrics and song_id:
        lrc_url = f"https://music.163.com/api/song/lyric?os=pc&id={song_id}&lv=-1&kv=-1&tv=-1"
        lrc_data = _http_json(lrc_url, headers={"Referer": "https://music.163.com/"}, timeout=5)
        if isinstance(lrc_data, dict):
            raw_lrc = (lrc_data.get("lrc") or {}).get("lyric") or ""
            trans_lrc = (lrc_data.get("tlyric") or {}).get("lyric") or ""
            if isinstance(raw_lrc, str) and raw_lrc.strip():
                parsed = _lrc(raw_lrc, trans_lrc if isinstance(trans_lrc, str) else "")
                if parsed.get("lines"):
                    result["lyrics"] = parsed
    return result


def online_qq_web(title: str, artist: str, need_cover: bool = False, need_lyrics: bool = False) -> dict:
    """QQ音乐 Web 免登录直连查询（支持中英文封面、时长、原词+翻译双语歌词）。"""
    result = {"cover": "", "lyrics": {"word_by_word": False, "lines": []}, "duration": 0}
    keyword = f"{title} {artist}".strip()
    if not keyword:
        return result

    payload = {
        "req_1": {
            "method": "DoSearchForQQMusicDesktop",
            "module": "music.search.SearchCgiService",
            "param": {"query": keyword, "page_num": 1, "num_per_page": 8, "search_type": 0},
        }
    }
    headers = {
        "Referer": "https://y.qq.com/",
        "Content-Type": "application/json",
    }
    data = _http_json(
        "https://u.y.qq.com/cgi-bin/musicu.fcg",
        headers=headers,
        data=json.dumps(payload).encode("utf-8"),
        timeout=5,
    )
    songs = (
        (((data.get("req_1") or {}).get("data") or {}).get("body") or {}).get("song") or {}
    ).get("list") if isinstance(data, dict) else None
    if not isinstance(songs, list) or not songs:
        return result

    chosen = None
    for s in songs:
        if not isinstance(s, dict):
            continue
        c_title = str(s.get("name") or s.get("title") or "")
        singers = s.get("singer") or []
        c_artist = " ".join(str(a.get("name", "")) for a in singers if isinstance(a, dict))
        if _is_match(title, artist, c_title, c_artist):
            chosen = s
            break
    if chosen is None:
        chosen = songs[0] if isinstance(songs[0], dict) else None
    if not chosen:
        return result

    interval = chosen.get("interval")
    if isinstance(interval, int) and interval > 0:
        result["duration"] = interval

    if need_cover:
        album = chosen.get("album") or {}
        pmid = str(album.get("pmid") or album.get("mid") or "").strip()
        if pmid:
            result["cover"] = f"https://y.qq.com/music/photo_new/T002R300x300M000{pmid}.jpg"

    song_mid = str(chosen.get("mid") or "").strip()
    if need_lyrics and song_mid:
        lrc_url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urlencode(
            {"songmid": song_mid, "format": "json", "nobase64": 0}
        )
        lrc_data = _http_json(lrc_url, headers={"Referer": "https://y.qq.com/"}, timeout=5)
        if isinstance(lrc_data, dict) and isinstance(lrc_data.get("lyric"), str):
            try:
                raw_lrc = base64.b64decode(lrc_data["lyric"]).decode("utf-8", "replace")
                trans_lrc = ""
                if isinstance(lrc_data.get("trans"), str) and lrc_data["trans"]:
                    trans_lrc = base64.b64decode(lrc_data["trans"]).decode("utf-8", "replace")
                parsed = _lrc(raw_lrc, trans_lrc)
                if parsed.get("lines"):
                    result["lyrics"] = parsed
            except Exception:
                pass
    return result


def online_kugou_search(title: str, artist: str, need_cover: bool = False, need_lyrics: bool = False) -> dict:
    """酷狗音乐公开接口：支持中英文歌曲搜索、时长获取、封面与歌词提取。"""
    result = {"cover": "", "lyrics": {"word_by_word": False, "lines": []}, "duration": 0}
    keyword = f"{title} {artist}".strip()
    if not keyword:
        return result

    search_url = "http://mobilecdn.kugou.com/api/v3/search/song?" + urlencode(
        {"format": "json", "keyword": keyword, "page": 1, "pagesize": 8, "showtype": 1}
    )
    data = _http_json(search_url, timeout=5)
    info_list = (data.get("data") or {}).get("info") if isinstance(data, dict) else None
    if not isinstance(info_list, list) or not info_list:
        return result

    chosen = None
    for item in info_list:
        if not isinstance(item, dict):
            continue
        c_title = str(item.get("songname_original") or item.get("songname") or "")
        c_artist = str(item.get("singername") or "")
        if _is_match(title, artist, c_title, c_artist):
            chosen = item
            break
    if chosen is None:
        chosen = info_list[0] if isinstance(info_list[0], dict) else None
    if not chosen:
        return result

    dur = chosen.get("duration")
    if isinstance(dur, int) and dur > 0:
        result["duration"] = dur

    song_hash = str(chosen.get("hash") or "")

    if need_cover and song_hash:
        detail_url = "http://m.kugou.com/app/i/getSongInfo.php?" + urlencode({"cmd": "playInfo", "hash": song_hash})
        detail = _http_json(detail_url, timeout=5)
        if isinstance(detail, dict):
            img_url = str(detail.get("album_img") or detail.get("imgUrl") or "")
            if img_url:
                result["cover"] = _https_cover(img_url.replace("{size}", "400"))
            if not result["duration"] and isinstance(detail.get("timeLength"), int):
                result["duration"] = detail["timeLength"]

    if need_lyrics and song_hash:
        dur_ms = (result["duration"] or 200) * 1000
        lrc_search_url = "http://krcs.kugou.com/search?" + urlencode(
            {"ver": 1, "man": "yes", "client": "mobi", "keyword": keyword, "duration": dur_ms, "hash": song_hash}
        )
        lrc_data = _http_json(lrc_search_url, timeout=5)
        candidates = lrc_data.get("candidates") if isinstance(lrc_data, dict) else None
        if isinstance(candidates, list) and candidates:
            cand = candidates[0]
            if isinstance(cand, dict) and cand.get("id") and cand.get("accesskey"):
                dl_url = "http://lyrics.kugou.com/download?" + urlencode(
                    {
                        "ver": 1,
                        "client": "pc",
                        "id": cand["id"],
                        "accesskey": cand["accesskey"],
                        "fmt": "lrc",
                        "charset": "utf8",
                    }
                )
                dl_data = _http_json(dl_url, timeout=5)
                if isinstance(dl_data, dict) and isinstance(dl_data.get("content"), str):
                    try:
                        raw_lrc = base64.b64decode(dl_data["content"]).decode("utf-8", "replace")
                        parsed = _lrc(raw_lrc)
                        if parsed.get("lines"):
                            result["lyrics"] = parsed
                    except Exception:
                        pass
    return result


def online_itunes_cover(title: str, artist: str, album: str = "") -> str:
    """国外接口1：Apple iTunes Search API（无需鉴权、欧美/日韩曲库封面极准）。"""
    query = f"{title} {artist}".strip() or f"{album} {artist}".strip()
    if not query:
        return ""
    cache_key = f"itunes\0{query.casefold()}"
    if cache_key in _cover_cache:
        return _cover_cache[cache_key]

    url = "https://itunes.apple.com/search?" + urlencode({"term": query, "media": "music", "entity": "song", "limit": 5})
    data = _http_json(url, timeout=6)
    results = data.get("results") if isinstance(data, dict) else None
    cover = ""
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                continue
            if _is_match(
                title or album,
                artist,
                str(item.get("trackName") or item.get("collectionName") or ""),
                str(item.get("artistName") or ""),
            ):
                art = str(item.get("artworkUrl100") or "")
                if art:
                    cover = art.replace("100x100bb", "300x300bb")
                    break
        if not cover and results and isinstance(results[0], dict):
            art = str(results[0].get("artworkUrl100") or "")
            if art:
                cover = art.replace("100x100bb", "300x300bb")
    _cover_cache[cache_key] = cover
    return cover


def online_musicbrainz_cover(artist: str, album: str, title: str = "") -> str:
    """国外接口2：MusicBrainz / Cover Art Archive 兜底。"""
    global _mb_last_request
    target = album or title
    if not artist or not target:
        return ""
    cache_key = f"mb\0{artist.casefold()}\0{target.casefold()}"
    if cache_key in _cover_cache:
        return _cover_cache[cache_key]

    with _mb_lock:
        delay = 1.05 - (time.monotonic() - _mb_last_request)
        if delay > 0:
            time.sleep(delay)
        query = f'releasegroup:"{target.replace(chr(34), " ")}" AND artist:"{artist.replace(chr(34), " ")}"'
        url = "https://musicbrainz.org/ws/2/release-group/?" + urlencode({"query": query, "fmt": "json", "limit": 5})
        data = _http_json(url, headers={"User-Agent": MB_USER_AGENT}, timeout=6)
        _mb_last_request = time.monotonic()

    groups = data.get("release-groups", []) if isinstance(data, dict) else []
    wanted = _norm(target)
    mbid = ""
    for group in groups:
        g_title = _norm(str(group.get("title", "")))
        if group.get("id") and (g_title == wanted or wanted in g_title or g_title in wanted):
            mbid = group["id"]
            break
    cover = ""
    if mbid:
        cover = f"https://coverartarchive.org/release-group/{quote(mbid)}/front-250"
    _cover_cache[cache_key] = cover
    return cover


def online_lrclib_lyrics(title: str, artist: str, album: str, duration: int) -> dict:
    """国外歌词接口：LRCLIB。"""
    if not title:
        return {"word_by_word": False, "lines": []}
    key = "\0".join((title.casefold(), artist.casefold(), album.casefold(), str(duration)))
    if key in _lyric_cache:
        return _lyric_cache[key]

    data = None
    if artist:
        params = {"track_name": title, "artist_name": artist}
        if album:
            params["album_name"] = album
        if 0 < duration <= 3600:
            params["duration"] = duration
        data = _http_json("https://lrclib.net/api/get?" + urlencode(params), timeout=6)

    if not isinstance(data, dict):
        q = f"{title} {artist}".strip()
        results = _http_json("https://lrclib.net/api/search?" + urlencode({"q": q}), timeout=6)
        if isinstance(results, list):
            for candidate in results:
                if not isinstance(candidate, dict):
                    continue
                if _is_match(title, artist, str(candidate.get("trackName", "")), str(candidate.get("artistName", ""))):
                    data = candidate
                    break
            if not isinstance(data, dict) and results and isinstance(results[0], dict):
                data = results[0]

    result = {"word_by_word": False, "lines": []}
    if isinstance(data, dict) and not data.get("instrumental"):
        synced = data.get("syncedLyrics")
        plain = data.get("plainLyrics")
        if isinstance(synced, str) and synced.strip():
            result = _lrc(synced)
        elif isinstance(plain, str) and plain.strip():
            result = _plain_lyric(plain)
    _lyric_cache[key] = result
    return result


# ==================== 本地目录扫描主流程 ====================

def _scan(roots: list[str], mode: str) -> list[dict]:
    """扫描本地音频文件（提取内嵌标签、精确时长、同名封面与同名 LRC；在线接口统一交由 RPC 异步并发调度）。"""
    tracks: list[dict] = []
    seen: set[str] = set()
    # 内嵌封面以 data URI 形式随扫描结果一次性回传，单张上限放宽到 1MB 的同时
    # 总量必须压住：可用版（full.zip）总量 8MB 时一切正常，0.1.5 提到 24MB 后
    # 出现整个插件界面假死（后端日志无异常），故总量回到 8MB。
    cover_budget = 8 * 1024 * 1024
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
                                path = Path(entry.path).resolve(strict=True)
                                key = str(path)
                                if key in seen:
                                    continue
                                seen.add(key)
                                try:
                                    meta, duration, cover, lyric = _tags(
                                        path,
                                        allow_cover=(mode != "lyrics" and cover_budget > 0),
                                        allow_lyrics=(mode != "covers"),
                                    )
                                    if mode != "lyrics" and not cover and cover_budget > 0:
                                        cover = _sidecar_cover(path)
                                    if not cover or not lyric.get("lines"):
                                        cached = _meta_cache_load(path)
                                        if cached:
                                            if not cover and cached.get("cover"):
                                                cover = str(cached["cover"])
                                            cached_lyrics = cached.get("lyrics")
                                            if not lyric.get("lines") and isinstance(cached_lyrics, dict) and cached_lyrics.get("lines"):
                                                lyric = cached_lyrics
                                    fn_artist, fn_title = _clean_filename_title(path.stem)
                                    name = meta.get("title") or fn_title or path.stem
                                    artist = meta.get("artist") or fn_artist
                                    cover_budget -= len(cover)
                                except (OSError, ValueError, struct.error):
                                    meta, duration, cover, lyric = {}, 0, "", {"word_by_word": False, "lines": []}
                                    fn_artist, fn_title = _clean_filename_title(path.stem)
                                    name, artist = fn_title or path.stem, fn_artist
                                tracks.append(
                                    {
                                        "id": key,
                                        "mid": key,
                                        "name": name,
                                        "singer": artist,
                                        "album": meta.get("album", ""),
                                        "duration": duration,
                                        "cover": cover,
                                        "lyrics": lyric,
                                        "vip": False,
                                        "local_path": key,
                                    }
                                )
                        except (OSError, RuntimeError):
                            continue
            except OSError:
                continue
    tracks.sort(key=lambda track: (track["name"].casefold(), track["id"].casefold()))
    return tracks


async def scan_local_library(roots: list[str], mode: str = "index") -> list[dict]:
    """Scan user-selected SteamOS paths without following symlinks."""
    if not isinstance(roots, list) or any(not isinstance(item, str) for item in roots):
        return []
    if mode not in ("index", "covers", "lyrics"):
        return []
    return await asyncio.to_thread(_scan, roots, mode)
