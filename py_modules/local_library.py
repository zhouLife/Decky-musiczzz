"""Local audio discovery with lightweight standard-library tag extraction."""

import asyncio
import hashlib
import base64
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
MAX_COVER = 64 * 1024
MAX_LYRICS = 1024 * 1024
APP_VERSION = "0.1.19"
USER_AGENT = f"Decky-musiczzz/{APP_VERSION} (https://github.com/zhouLife/Decky-musiczzz)"
MB_USER_AGENT = USER_AGENT
_mb_lock = threading.Lock()
_mb_last_request = 0.0
_mb_cache: dict[str, str] = {}
_lrclib_lock = threading.Lock()
_lrclib_last_request = 0.0
_lrclib_cache: dict[str, dict] = {}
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
    codec = {0: "latin1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "utf-8")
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
    return {"word_by_word": False, "synced": False, "lines": [{"t_ms": 0, "text": text}]} if text else {"word_by_word": False, "lines": []}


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
            request = Request(f"https://coverartarchive.org/release-group/{quote(mbid)}/front-250", headers={"User-Agent": USER_AGENT})
            with urlopen(request, timeout=8) as response:
                mime = response.headers.get_content_type()
                image = response.read(MAX_COVER + 1)
            if len(image) <= MAX_COVER and mime.startswith("image/"):
                cover = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
        except (OSError, HTTPError, URLError):
            pass
    _mb_cache[cache_key] = cover
    return cover


def _lrclib_lyrics(title: str, artist: str, album: str, duration: int) -> dict:
    global _lrclib_last_request
    if not title or not artist:
        return {"word_by_word": False, "lines": []}
    key = "\0".join((title.casefold(), artist.casefold(), album.casefold(), str(duration)))
    if key in _lrclib_cache:
        return _lrclib_cache[key]
    params = {"track_name": title, "artist_name": artist}
    if album:
        params["album_name"] = album
    if 0 < duration <= 3600:
        params["duration"] = duration
    with _lrclib_lock:
        delay = 0.35 - (time.monotonic() - _lrclib_last_request)
        if delay > 0:
            time.sleep(delay)
        data = _http_json("https://lrclib.net/api/get?" + urlencode(params))
        _lrclib_last_request = time.monotonic()
        if not isinstance(data, dict):
            # A second, broader query helps when album/duration tags differ.
            params = {"q": f"{title} {artist}"}
            time.sleep(0.35)
            results = _http_json("https://lrclib.net/api/search?" + urlencode(params))
            _lrclib_last_request = time.monotonic()
            if isinstance(results, list):
                title_key, artist_key = re.sub(r"\W+", "", title.casefold()), re.sub(r"\W+", "", artist.casefold())
                for candidate in results:
                    if not isinstance(candidate, dict):
                        continue
                    cand_title = re.sub(r"\W+", "", str(candidate.get("trackName", "")).casefold())
                    cand_artist = re.sub(r"\W+", "", str(candidate.get("artistName", "")).casefold())
                    cand_duration = candidate.get("duration")
                    if title_key != cand_title or (artist_key and artist_key not in cand_artist and cand_artist not in artist_key):
                        continue
                    if duration > 0 and isinstance(cand_duration, (int, float)) and abs(cand_duration - duration) > 5:
                        continue
                    data = candidate
                    break
    result = {"word_by_word": False, "lines": []}
    if isinstance(data, dict) and not data.get("instrumental"):
        synced = data.get("syncedLyrics")
        plain = data.get("plainLyrics")
        if isinstance(synced, str) and synced.strip():
            result = _lrc(synced)
        elif isinstance(plain, str):
            result = _plain_lyric(plain)
    _lrclib_cache[key] = result
    return result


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

def _ogg_duration(f, size: int) -> int:
    """Ogg Vorbis/Opus duration from the last page's granule position."""
    try:
        f.seek(0)
        head = f.read(min(size, 8192))
        sample_rate = 0
        idx = head.find(b"\x01vorbis")
        if idx >= 0 and idx + 16 <= len(head):
            sample_rate = int.from_bytes(head[idx + 12:idx + 16], "little")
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
    except OSError:
        pass
    return 0


def _tags(path: Path, allow_cover: bool = True, allow_lyrics: bool = True) -> tuple[dict, int, str, dict]:
    meta: dict = {}
    duration = 0
    cover = ""
    size = path.stat().st_size
    with path.open("rb") as f:
        head = f.read(10)
        offset = 0
        if head[:3] == b"ID3":
            offset = 10 + _synchsafe(head[6:10])
            version = head[3]
            f.seek(10)
            while f.tell() + 10 <= offset:
                frame = f.read(10)
                if not frame.strip(b"\x00"):
                    break
                fid = frame[:4].decode("ascii", "ignore")
                length = _synchsafe(frame[4:8]) if version >= 4 else int.from_bytes(frame[4:8], "big")
                if length <= 0 or length > 4 * 1024 * 1024:
                    break
                wanted = fid != "APIC" or allow_cover
                wanted = wanted and (fid != "USLT" or allow_lyrics)
                payload = f.read(length) if wanted else b""
                if not wanted:
                    f.seek(length, 1)
                if fid in ("TIT2", "TPE1", "TALB") or (fid == "USLT" and allow_lyrics):
                    value = _text(payload)
                    if fid == "USLT" and len(payload) > 4:
                        term = b"\x00\x00" if payload[0] in (1, 2) else b"\x00"
                        start = payload.find(term, 4)
                        value = _text(payload[:1] + payload[start + len(term):]) if start >= 0 else ""
                    meta[{"TIT2": "title", "TPE1": "artist", "TALB": "album", "USLT": "lyrics"}[fid]] = value
                elif fid == "APIC" and allow_cover and not cover and len(payload) > 5:
                    enc = payload[0]
                    mime_end = payload.find(b"\x00", 1)
                    if mime_end > 0:
                        p = mime_end + 2  # MIME terminator + picture type
                        term = b"\x00\x00" if enc in (1, 2) else b"\x00"
                        p += 2 if enc in (1, 2) and payload[p:p+2] == b"\x00\xff" else 0
                        end = payload.find(term, p)
                        if end >= 0:
                            image = payload[end + len(term):]
                            if len(image) <= MAX_COVER:
                                mime = payload[1:mime_end].decode("ascii", "ignore") or "image/jpeg"
                                cover = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
        elif path.suffix.lower() == ".flac":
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
                        pos = 4
                        vendor_len = int.from_bytes(data[pos:pos+4], "little"); pos += 4 + vendor_len
                        if pos + 4 <= len(data):
                            count = int.from_bytes(data[pos:pos+4], "little"); pos += 4
                            for _ in range(min(count, 1000)):
                                n = int.from_bytes(data[pos:pos+4], "little"); pos += 4
                                pair = data[pos:pos+n].decode("utf-8", "replace"); pos += n
                                k, _, v = pair.partition("=")
                                key = k.upper()
                                if key in ("TITLE", "ARTIST", "ALBUM") or (key == "LYRICS" and allow_lyrics):
                                    if not v: continue
                                    meta[{"TITLE":"title", "ARTIST":"artist", "ALBUM":"album", "LYRICS":"lyrics"}[key]] = v
                    elif kind == 6 and allow_cover and len(data) >= 32 and not cover:
                        p = 4
                        mime_len = int.from_bytes(data[p:p+4], "big"); p += 4
                        mime = data[p:p+mime_len].decode("ascii", "ignore"); p += mime_len
                        desc_len = int.from_bytes(data[p:p+4], "big"); p += 4 + desc_len + 16
                        image_len = int.from_bytes(data[p:p+4], "big"); p += 4
                        image = data[p:p+image_len]
                        if image_len <= MAX_COVER:
                            cover = f"data:{mime or 'image/jpeg'};base64," + base64.b64encode(image).decode("ascii")
        elif path.suffix.lower() == ".wav":
            f.seek(12)
            while f.tell() + 8 <= size:
                chunk, length = f.read(4), int.from_bytes(f.read(4), "little")
                if chunk == b"fmt ":
                    fmt = f.read(min(length, 64))
                    if len(fmt) >= 12:
                        byte_rate = int.from_bytes(fmt[8:12], "little")
                        duration = int(size / byte_rate) if byte_rate else 0
                    break
                f.seek(length + (length & 1), 1)
        elif path.suffix.lower() in (".m4a", ".mp4"):
            duration = _mp4_duration(f, size)
        elif path.suffix.lower() in (".mp3", ".ogg", ".m4a", ".mp4") and size > offset:
            # MP3 CBR duration estimate from the first MPEG frame; VBR falls back to file size.
            f.seek(offset)
            data = f.read(min(4096, size - offset))
            for i in range(len(data) - 4):
                b = data[i:i+4]
                if b[0] == 0xFF and b[1] & 0xE0 == 0xE0:
                    version, layer, index = (b[1] >> 3) & 3, (b[1] >> 1) & 3, (b[2] >> 4) & 15
                    rates = [0,32,40,48,56,64,80,96,112,128,160,192,224,256,320,0]
                    if version == 3 and layer == 1 and rates[index]:
                        duration = int((size - offset) * 8 / (rates[index] * 1000))
                    break
    if path.suffix.lower() == ".mp3" and size > offset:
        with path.open("rb") as df:
            df.seek(offset)
            walked = _mp3_duration(df.read(min(size - offset, 128 * 1024 * 1024)))
        if walked:
            duration = walked
    elif path.suffix.lower() == ".ogg" and not duration:
        with path.open("rb") as df:
            duration = _ogg_duration(df, size)
    if not duration and size:
        duration = 0
    sidecar = path.with_suffix(".lrc")
    lyric = ""
    if allow_lyrics and sidecar.is_file():
        try:
            lyric = sidecar.read_text(encoding="utf-8-sig")[:MAX_LYRICS]
        except OSError:
            pass
    if not lyric:
        lyric = meta.get("lyrics", "")[:MAX_LYRICS]
    return meta, duration, cover, _lrc(lyric) if lyric else {"word_by_word": False, "lines": []}


def _sidecar_cover(path: Path) -> str:
    candidates = (path.with_suffix(".jpg"), path.with_suffix(".jpeg"), path.with_suffix(".png"),
                  path.with_suffix(".webp"), path.parent / "cover.jpg", path.parent / "folder.jpg",
                  path.parent / "front.jpg")
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size <= MAX_COVER:
                data = candidate.read_bytes()
                mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}.get(candidate.suffix.lower(), "image/jpeg")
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

    # api/search/get/web 已改为加密响应，改用 cloudsearch 明文接口
    search_url = "https://music.163.com/api/cloudsearch/pc?" + urlencode(
        {"type": 1, "s": keyword, "offset": 0, "limit": 8})
    data = _http_json(search_url, headers={"Referer": "https://music.163.com/"}, timeout=5)
    songs = (data.get("result") or {}).get("songs") if isinstance(data, dict) else None
    if not isinstance(songs, list) or not songs:
        return result

    chosen = None
    for s in songs:
        if not isinstance(s, dict):
            continue
        c_title = str(s.get("name") or "")
        artists = s.get("ar") or s.get("artists") or []
        c_artist = " ".join(str(a.get("name", "")) for a in artists if isinstance(a, dict))
        if _is_match(title, artist, c_title, c_artist):
            chosen = s
            break
    if chosen is None:
        chosen = songs[0] if isinstance(songs[0], dict) else None
    if not chosen:
        return result

    song_id = chosen.get("id")
    dur_ms = chosen.get("dt") or chosen.get("duration")
    if isinstance(dur_ms, (int, float)) and dur_ms > 0:
        result["duration"] = int(dur_ms / 1000)

    if need_cover:
        album = chosen.get("al") or chosen.get("album")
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


def _scan(roots: list[str], mode: str) -> list[dict]:
    tracks: list[dict] = []
    seen: set[str] = set()
    cover_budget = 8 * 1024 * 1024
    for raw_root in roots[:MAX_ROOTS]:
        root = Path(raw_root).expanduser()
        try:
            root = root.resolve(strict=True)
            if not root.is_dir(): continue
        except (OSError, RuntimeError):
            continue
        pending = [(root, 0)]
        while pending and len(tracks) < MAX_TRACKS:
            folder, depth = pending.pop()
            if depth > MAX_DEPTH: continue
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink(): continue
                            if entry.is_dir(follow_symlinks=False): pending.append((Path(entry.path), depth + 1))
                            elif Path(entry.name).suffix.lower() in SUPPORTED and entry.is_file(follow_symlinks=False):
                                path = Path(entry.path).resolve(strict=True)
                                key = str(path)
                                if key in seen: continue
                                seen.add(key)
                                try:
                                    meta, duration, cover, lyric = _tags(path, mode != "lyrics" and cover_budget > 0, mode != "covers")
                                    if mode != "lyrics" and not cover and cover_budget > 0:
                                        cover = _sidecar_cover(path)
                                    name = meta.get("title") or path.stem
                                    artist = meta.get("artist", "")
                                    if not artist:
                                        for separator in (" - ", " – ", " — "):
                                            if separator in name:
                                                artist, name = (part.strip() for part in name.split(separator, 1))
                                                break
                                    cover_budget -= len(cover)
                                except (OSError, ValueError, struct.error):
                                    meta, duration, cover, lyric = {}, 0, "", {"word_by_word": False, "lines": []}
                                    name, artist = path.stem, ""
                                tracks.append({"id": key, "mid": key, "name": name,
                                    "singer": artist, "album": meta.get("album", ""),
                                    "duration": duration, "cover": cover, "lyrics": lyric, "vip": False, "local_path": key})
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
