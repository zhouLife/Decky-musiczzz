"""Online cover / lyrics fallback chain for local tracks.

Priority (user-specified, 2026-11-13):
  covers: NetEase Cloud Music > QQ Music > Kugou > Apple iTunes Search
          > Deezer > MusicBrainz / Cover Art Archive
  lyrics: NetEase Cloud Music > QQ Music > Kugou > LRCLIB (synced,
          strongest for non-Chinese songs) > provider catalogue
          (handled by local_library_rpc as a final fallback)

All endpoints are public and need no account or API key:
  - NetEase: music.163.com/api/cloudsearch/pc (search, album picUrl)
             music.163.com/api/song/lyric (synced LRC + translation)
  - QQ:      c.y.qq.com/soso/fcgi-bin/search_for_qq_cp (search; cover is
             the deterministic T002R800x800M000<albummid>.jpg URL)
             c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg (LRC)
  - Kugou:   songsearch.kugou.com/song_search_v2 (search, cover template)
             lyrics.kugou.com/search + /download?fmt=lrc (plain LRC,
             avoids decoding the encrypted KRC format)
  - iTunes:  itunes.apple.com/search (artworkUrl100 -> 1200x1200bb.jpg;
             the CN store misses some Mandopop, so TW/HK/JP/US follow)
  - Deezer:  api.deezer.com/search (album.cover_xl, 1000x1000)
  - LRCLIB:  lrclib.net/api/get + /api/search (open synced-lyrics DB)
  - MusicBrainz / Cover Art Archive: implemented in local_library as the
    last cover resort (album-level, 1 req/s rate limit).

Matching is strict on purpose: a wrong cover is worse than none. The
title must match after normalisation, the artist must overlap, versions
the local title does not mention (live / remix / cover ...) are
rejected, and a known duration must agree within tolerance. Every
source fails soft: timeouts or bad payloads move to the next source.
"""

import base64
import json
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

APP_VERSION = "0.1.6"
USER_AGENT = "Decky-musiczzz/" + APP_VERSION + " (https://github.com/zhouLife/Decky-musiczzz)"
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
MAX_BODY = 4 * 1024 * 1024
DURATION_TOLERANCE = 8  # seconds

_VERSION_WORDS = ("live", "remix", "spedup", "slowed", "acoustic",
                  "伴奏", "翻唱", "现场", "演唱会")
_cache_lock = threading.Lock()
_cover_cache = {}
_lyrics_cache = {}


def _norm(value):
    value = (value or "").casefold()
    value = re.sub(r"\([^)]*\)", " ", value)
    value = re.sub(r"（[^）]*）", " ", value)
    value = re.sub(r"\[[^\]]*\]", " ", value)
    value = re.sub(r"【[^】]*】", " ", value)
    value = re.sub(r"feat\..*$|ft\..*$", " ", value)
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", value)


def _score(title, artist, album, duration, cand_title, cand_artist,
           cand_album="", cand_duration=0):
    """0..1 match score; below 0.86 means not confident, do not use."""
    t, ct = _norm(title), _norm(cand_title)
    if not t or not ct or (t != ct and t not in ct and ct not in t):
        return 0.0
    score = 0.55 if t == ct else 0.45
    a, ca = _norm(artist), _norm(cand_artist)
    if a and ca:
        if a == ca or a in ca or ca in a:
            score += 0.30
        else:
            parts = [p for p in re.split(r"[^\w\u4e00-\u9fff]+", artist.casefold()) if len(p) > 1]
            if parts and any(_norm(p) and _norm(p) in ca for p in parts):
                score += 0.18
            else:
                return 0.0
    elif not a:
        score += 0.12
    al, cal = _norm(album), _norm(cand_album)
    if al and cal and (al == cal or al in cal or cal in al):
        score += 0.10
    if duration > 0 and cand_duration:
        diff = abs(duration - cand_duration)
        if diff > DURATION_TOLERANCE:
            return 0.0
        score += 0.05 * (1 - diff / (DURATION_TOLERANCE + 1))
    raw = (cand_title + " " + cand_album).casefold()
    local_raw = (title + " " + album).casefold()
    if any(w in raw for w in _VERSION_WORDS) and not any(w in local_raw for w in _VERSION_WORDS):
        return 0.0
    return score


def _best(candidates, title, artist, album, duration):
    best, best_score = None, 0.0
    for cand in candidates:
        s = _score(title, artist, album, duration,
                   cand.get("_title", ""), cand.get("_artist", ""),
                   cand.get("_album", ""), cand.get("_duration", 0) or 0)
        if s > best_score:
            best, best_score = cand, s
    return best if best_score >= 0.86 else None


def _http_json(url, headers=None, timeout=7):
    merged = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    if headers:
        merged.update(headers)
    try:
        request = Request(url, headers=merged)
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read(MAX_BODY).decode("utf-8", "replace"))
    except (OSError, ValueError, HTTPError, URLError):
        return None


def _lrc_lines(raw):
    lines = []
    stamp_re = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:\.(\d{1,3}))?\]")
    for line in (raw or "").splitlines():
        stamps = stamp_re.findall(line)
        if not stamps:
            continue
        text = stamp_re.sub("", line).strip()
        for mins, secs, frac in stamps:
            ms = int(mins) * 60000 + int(secs) * 1000 + int(((frac or "0") + "00")[:3])
            lines.append({"t_ms": ms, "text": text})
    lines.sort(key=lambda x: x["t_ms"])
    for i, line in enumerate(lines[:-1]):
        line["end_ms"] = lines[i + 1]["t_ms"]
    return lines


def _lyrics_from_lrc(raw):
    lines = _lrc_lines(raw or "")
    if lines:
        return {"word_by_word": False, "synced": True, "lines": lines}
    text = re.sub(r"\[[a-z]+:[^\]]*\]", "", raw or "").strip()
    if text:
        return {"word_by_word": False, "synced": False,
                "lines": [{"t_ms": 0, "text": text[:1024 * 1024]}]}
    return {"word_by_word": False, "lines": []}


# ------------------------------------------------------------ NetEase
_NCM_HEADERS = {"Referer": "https://music.163.com/", "Cookie": "os=pc; appver=2.9.7"}


def _ncm_search(title, artist):
    query = (title + " " + artist).strip()
    url = "https://music.163.com/api/cloudsearch/pc?" + urlencode(
        {"s": query, "type": 1, "limit": 10, "offset": 0})
    data = _http_json(url, _NCM_HEADERS)
    songs = []
    if isinstance(data, dict):
        songs = ((data.get("result") or {}).get("songs")) or []
    out = []
    for song in songs:
        if not isinstance(song, dict):
            continue
        album = song.get("al") or song.get("album") or {}
        artists = song.get("ar") or song.get("artists") or []
        out.append({
            "_title": song.get("name", ""),
            "_artist": " ".join(a.get("name", "") for a in artists if isinstance(a, dict)),
            "_album": album.get("name", ""),
            "_duration": (song.get("dt") or song.get("duration") or 0) / 1000,
            "id": song.get("id"),
            "cover": album.get("picUrl", ""),
        })
    return out


def _ncm_cover(title, artist, album, duration):
    match = _best(_ncm_search(title, artist), title, artist, album, duration)
    if not match or not match.get("cover"):
        return ""
    return match["cover"] + "?param=600y600"


def _ncm_lyrics(title, artist, album, duration):
    empty = {"word_by_word": False, "lines": []}
    match = _best(_ncm_search(title, artist), title, artist, album, duration)
    if not match or not match.get("id"):
        return empty
    url = "https://music.163.com/api/song/lyric?" + urlencode(
        {"id": match["id"], "os": "pc", "lv": -1, "kv": -1, "tv": -1})
    data = _http_json(url, _NCM_HEADERS)
    if not isinstance(data, dict):
        return empty
    raw = ((data.get("lrc") or {}).get("lyric")) or ""
    return _lyrics_from_lrc(raw)


# ------------------------------------------------------------ QQ Music
def _qq_search(title, artist):
    query = (title + " " + artist).strip()
    url = "https://c.y.qq.com/soso/fcgi-bin/search_for_qq_cp?" + urlencode(
        {"w": query, "format": "json", "p": 1, "n": 10, "cr": 1, "g_tk": 5381})
    data = _http_json(url, {"Referer": "https://y.qq.com/"})
    songs = []
    if isinstance(data, dict):
        songs = (((data.get("data") or {}).get("song") or {}).get("list")) or []
    out = []
    for song in songs:
        if not isinstance(song, dict):
            continue
        albummid = song.get("albummid", "")
        cover = ""
        if albummid:
            cover = "https://y.qq.com/music/photo_new/T002R800x800M000" + albummid + ".jpg"
        out.append({
            "_title": song.get("songname", ""),
            "_artist": " ".join(s.get("name", "") for s in (song.get("singer") or []) if isinstance(s, dict)),
            "_album": song.get("albumname", ""),
            "_duration": song.get("interval", 0),
            "mid": song.get("songmid", ""),
            "cover": cover,
        })
    return out


def _qq_cover(title, artist, album, duration):
    match = _best(_qq_search(title, artist), title, artist, album, duration)
    return (match or {}).get("cover", "")


def _qq_lyrics(title, artist, album, duration):
    empty = {"word_by_word": False, "lines": []}
    match = _best(_qq_search(title, artist), title, artist, album, duration)
    if not match or not match.get("mid"):
        return empty
    url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urlencode(
        {"songmid": match["mid"], "format": "json", "nobase64": 1, "g_tk": 5381,
         "loginUin": 0, "hostUin": 0, "inCharset": "utf8", "outCharset": "utf-8",
         "notice": 0, "platform": "yqq.json", "needNewCode": 0})
    data = _http_json(url, {"Referer": "https://y.qq.com/portal/player.html"})
    if not isinstance(data, dict):
        return empty
    return _lyrics_from_lrc(data.get("lyric", ""))


# ------------------------------------------------------------ Kugou
def _kugou_search(title, artist):
    query = (title + " " + artist).strip()
    url = "https://songsearch.kugou.com/song_search_v2?" + urlencode(
        {"keyword": query, "page": 1, "pagesize": 10, "platform": "WebFilter"})
    data = _http_json(url)
    items = []
    if isinstance(data, dict):
        items = ((data.get("data") or {}).get("lists")) or []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cover = item.get("Image") or ((item.get("trans_param") or {}).get("union_cover")) or ""
        out.append({
            "_title": item.get("SongName", "") or item.get("OriSongName", ""),
            "_artist": item.get("SingerName", ""),
            "_album": item.get("AlbumName", ""),
            "_duration": item.get("Duration", 0),
            "hash": item.get("FileHash", ""),
            "cover": cover.replace("{size}", "480") if cover else "",
        })
    return out


def _kugou_cover(title, artist, album, duration):
    match = _best(_kugou_search(title, artist), title, artist, album, duration)
    return (match or {}).get("cover", "")


def _kugou_lyrics(title, artist, album, duration):
    empty = {"word_by_word": False, "lines": []}
    query = (artist + " - " + title) if artist else title
    params = {"ver": 1, "man": "yes", "client": "pc", "keyword": query, "hash": ""}
    if duration > 0:
        params["duration"] = duration * 1000
    data = _http_json("http://lyrics.kugou.com/search?" + urlencode(params))
    if not isinstance(data, dict):
        return empty
    candidates = [c for c in (data.get("candidates") or []) if isinstance(c, dict)]

    def closeness(cand):
        raw = cand.get("duration") or 0
        secs = raw / 1000 if raw > 10000 else raw
        return abs(secs - duration) if duration > 0 and secs else 9999

    candidates.sort(key=lambda c: (closeness(c), -(c.get("score") or 0)))
    for cand in candidates[:3]:
        if duration > 0 and closeness(cand) > DURATION_TOLERANCE:
            continue
        url = "http://lyrics.kugou.com/download?" + urlencode(
            {"ver": 1, "client": "pc", "id": cand.get("id", ""),
             "accesskey": cand.get("accesskey", ""), "fmt": "lrc", "charset": "utf8"})
        payload = _http_json(url)
        if not isinstance(payload, dict) or not payload.get("content"):
            continue
        try:
            raw = base64.b64decode(payload["content"]).decode("utf-8-sig", "replace")
        except (ValueError, TypeError):
            continue
        result = _lyrics_from_lrc(raw)
        if result.get("lines"):
            return result
    return empty


# ------------------------------------------------------------ iTunes
def _itunes_cover(title, artist, album, duration):
    query = (artist + " " + title).strip()
    for country in ("CN", "TW", "HK", "JP", "US"):
        url = "https://itunes.apple.com/search?" + urlencode(
            {"term": query, "media": "music", "entity": "song", "limit": 10,
             "country": country})
        data = _http_json(url, {"User-Agent": USER_AGENT})
        results = data.get("results", []) if isinstance(data, dict) else []
        candidates = []
        for r in results:
            if not isinstance(r, dict):
                continue
            candidates.append({
                "_title": r.get("trackName", ""),
                "_artist": r.get("artistName", ""),
                "_album": r.get("collectionName", ""),
                "_duration": (r.get("trackTimeMillis") or 0) / 1000,
                "cover": (r.get("artworkUrl100", "") or "").replace("100x100bb.jpg", "1200x1200bb.jpg"),
            })
        match = _best(candidates, title, artist, album, duration)
        if match and match.get("cover"):
            return match["cover"]
    return ""


# ------------------------------------------------------------ Deezer
def _deezer_cover(title, artist, album, duration):
    if artist:
        query = 'artist:"' + artist + '" track:"' + title + '"'
    else:
        query = 'track:"' + title + '"'
    url = "https://api.deezer.com/search?" + urlencode({"q": query, "limit": 10})
    data = _http_json(url, {"User-Agent": USER_AGENT})
    results = data.get("data", []) if isinstance(data, dict) else []
    candidates = []
    for r in results:
        if not isinstance(r, dict):
            continue
        candidates.append({
            "_title": r.get("title", ""),
            "_artist": (r.get("artist") or {}).get("name", ""),
            "_album": (r.get("album") or {}).get("title", ""),
            "_duration": r.get("duration", 0),
            "cover": (r.get("album") or {}).get("cover_xl", ""),
        })
    match = _best(candidates, title, artist, album, duration)
    return (match or {}).get("cover", "")


# ------------------------------------------------------------ LRCLIB
_lrclib_lock = threading.Lock()
_lrclib_last = [0.0]


def _lrclib_lyrics(title, artist, album, duration):
    empty = {"word_by_word": False, "lines": []}
    if not title:
        return empty
    with _lrclib_lock:
        delay = 0.35 - (time.monotonic() - _lrclib_last[0])
        if delay > 0:
            time.sleep(delay)
        params = {"track_name": title, "artist_name": artist}
        if album:
            params["album_name"] = album
        if 0 < duration <= 3600:
            params["duration"] = duration
        data = _http_json("https://lrclib.net/api/get?" + urlencode(params),
                          {"User-Agent": USER_AGENT})
        _lrclib_last[0] = time.monotonic()
        if not isinstance(data, dict):
            results = _http_json("https://lrclib.net/api/search?" + urlencode(
                {"q": (title + " " + artist).strip()}), {"User-Agent": USER_AGENT})
            _lrclib_last[0] = time.monotonic()
            if isinstance(results, list):
                candidates = []
                for r in results:
                    if not isinstance(r, dict):
                        continue
                    candidates.append({
                        "_title": r.get("trackName", ""), "_artist": r.get("artistName", ""),
                        "_album": r.get("albumName", ""), "_duration": r.get("duration", 0),
                        "raw": r,
                    })
                match = _best(candidates, title, artist, album, duration)
                data = (match or {}).get("raw")
    if not isinstance(data, dict) or data.get("instrumental"):
        return empty
    synced = data.get("syncedLyrics")
    if isinstance(synced, str) and synced.strip():
        return _lyrics_from_lrc(synced)
    plain = data.get("plainLyrics")
    if isinstance(plain, str):
        return _lyrics_from_lrc(plain)
    return empty


# ------------------------------------------------------------ chains
COVER_SOURCES = (
    ("netease", _ncm_cover),
    ("qq", _qq_cover),
    ("kugou", _kugou_cover),
    ("itunes", _itunes_cover),
    ("deezer", _deezer_cover),
)
LYRIC_SOURCES = (
    ("netease", _ncm_lyrics),
    ("qq", _qq_lyrics),
    ("kugou", _kugou_lyrics),
    ("lrclib", _lrclib_lyrics),
)


def fetch_cover(title, artist, album, duration):
    """Return (cover_url, source_name); ("", "") when every source misses."""
    key = "\0".join((title.casefold(), artist.casefold(), album.casefold()))
    with _cache_lock:
        if key in _cover_cache:
            cached = _cover_cache[key]
            return cached, ("cache" if cached else "")
    cover, source = "", ""
    for name, fn in COVER_SOURCES:
        try:
            cover = fn(title, artist, album, duration) or ""
        except Exception:
            cover = ""
        if cover:
            source = name
            break
    with _cache_lock:
        _cover_cache[key] = cover
    return cover, source


def fetch_lyrics(title, artist, album, duration):
    """Return (lyrics_dict, source_name); empty lines when all sources miss."""
    key = "\0".join((title.casefold(), artist.casefold(), album.casefold(), str(duration)))
    with _cache_lock:
        if key in _lyrics_cache:
            return _lyrics_cache[key], "cache"
    result, source = {"word_by_word": False, "lines": []}, ""
    for name, fn in LYRIC_SOURCES:
        try:
            candidate = fn(title, artist, album, duration)
        except Exception:
            candidate = None
        if isinstance(candidate, dict) and candidate.get("lines"):
            result, source = candidate, name
            break
    with _cache_lock:
        _lyrics_cache[key] = result
    return result, source
