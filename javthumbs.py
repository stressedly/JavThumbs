#!/usr/bin/env python3
"""JavThumbs - media-player style browser for JAV video collections.

Scans a folder (recursively) for video files, extracts the JAV code from
each filename, downloads the matching cover art, title and tags, and shows
everything in a thumbnail grid. Double-click a tile to open the video in
mpv.
"""

import io
import json
import os
import re
import subprocess
import threading
import time
import queue
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, filedialog, messagebox

import requests
from PIL import Image, ImageDraw, ImageFont, ImageTk

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".flv",
              ".mpg", ".mpeg"}

CODE_RE = re.compile(r"\b([A-Za-z]{2,6})[-_ ]?(\d{2,5})(?!\d)")
CODE_ALNUM_RE = re.compile(r"\b([A-Za-z]{1,4}\d{1,3})[-_ ](\d{2,5})(?!\d)")
FC2_RE = re.compile(r"\bFC2[-_ ]?PPV[-_ ]?(\d{5,8})", re.I)
DOMAIN_PREFIX_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)+(?:com|net|cc|tv|xyz|me|io|vip|top|co|info)@", re.I)
DOMAIN_RE = re.compile(
    r"(?:[a-z0-9-]+\.)+(?:com|net|cc|tv|xyz|me|io|vip|top|co|info)\b", re.I)
CJK_RE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")

CACHE_DIR = Path(__file__).resolve().parent / "cache"
META_DIR = CACHE_DIR / "meta"
THUMB_W, THUMB_H = 300, 200  # card size at 100% zoom
CARD_R = 18                  # card corner radius
CARD_TEXT_H = 94             # text area below the cover

# palette
BG = "#141419"
BG_CARD = "#1f1f28"
BG_CARD_HOVER = "#2c2c3c"
BG_BAR = "#0e0e12"
FG = "#e6e6ee"
FG_DIM = "#9a9aac"
ACCENT = "#7aa2f7"

_ring_cache = {}
_mask_cache = {}


def _ring_photo(pct, size=34):
    """Antialiased circular progress ring (PIL, 4x supersampled)."""
    key = (round(pct * 100), size)
    photo = _ring_cache.get(key)
    if photo is not None:
        return photo
    S = 4
    px = size * S
    im = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    m = S
    d.ellipse([m, m, px - m, px - m], fill=(13, 13, 18, 235),
              outline=(58, 58, 82, 255), width=S)
    pad = 5 * S
    d.arc([pad, pad, px - pad, px - pad], start=-90,
          end=-90 + 360 * max(pct, 0.01), fill=(255, 255, 255, 255),
          width=3 * S)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 11 * S)
    except OSError:
        font = ImageFont.load_default()
    d.text((px / 2, px / 2 + S), f"{round(pct * 100)}", fill="white",
           font=font, anchor="mm")
    im = im.resize((size, size), Image.LANCZOS)
    photo = ImageTk.PhotoImage(im)
    if len(_ring_cache) > 512:
        _ring_cache.clear()
    _ring_cache[key] = photo
    return photo


def _rounded_mask(w, h, r):
    key = (w, h, r)
    mask = _mask_cache.get(key)
    if mask is None:
        mask = Image.new("L", (w, h), 0)
        d = ImageDraw.Draw(mask)
        d.rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
        d.rectangle([0, h // 2, w, h], fill=255)
        _mask_cache[key] = mask
    return mask


HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
                  "Gecko/20100101 Firefox/128.0",
    "Accept-Language": "en-US,en;q=0.9",
}



# ---------------------------------------------------------------- filenames

JUNK_TAGS = {"tags", "censored", "uncensored", "western", "fc2", "anime"}


TAG_COUNT_RE = re.compile(r"\(\d+\)$")


def clean_tags(tags):
    """Drop site categories and tag-cloud entries with vote counts."""
    return [t for t in tags or []
            if t.lower() not in JUNK_TAGS and not TAG_COUNT_RE.search(t)]


def display_tags(app, e):
    """Tags in the language currently shown (English when translated),
    with site categories included when 'All categories' is on."""
    meta = e.get("meta") or {}
    if app.translate_var.get() and meta.get("tags_en"):
        tags = meta["tags_en"]
    else:
        tags = meta.get("tags") or []
    if app.all_cats_var.get():
        return list(tags)
    return [t for t in tags if t.lower() not in JUNK_TAGS]


def extract_code(filename: str):
    """Pull a JAV code like BDSR483 or SSIS-001 out of a filename.

    Strips site-watermark prefixes such as "hhd800.com@" and ignores
    domain names (e.g. "996gg.cc") embedded in ad filenames.
    """
    stem = Path(filename).stem
    stem = DOMAIN_PREFIX_RE.sub("", stem)
    stem = DOMAIN_RE.sub(" ", stem)
    # "_" is a word char, so \b never fires next to it; treat as separator
    stem = stem.replace("_", " ")
    m = FC2_RE.search(stem)
    if m:
        return f"FC2-PPV-{m.group(1)}"
    m = CODE_RE.search(stem)
    if not m:
        # codes with a letter+digit prefix, e.g. T28-642
        m = CODE_ALNUM_RE.search(stem)
    if not m:
        return None
    return f"{m.group(1).upper()}-{m.group(2)}"


def is_ad(filename: str) -> bool:
    """Heuristic: CJK-heavy filenames with no JAV code are spam ads."""
    stem = Path(filename).stem
    return bool(CJK_RE.search(stem)) and extract_code(filename) is None


def scan_folder(root: Path):
    """Return [code_or_None, video_path, parts_list] for videos under root.

    Multi-part releases (same code, same folder, e.g. "..._1.mp4" and
    "..._2.mp4") are merged into a single entry whose parts list holds
    every file in playback order.
    """
    found = []
    index = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            check = name[:-4] if name.lower().endswith(".!qb") else name
            if Path(check).suffix.lower() not in VIDEO_EXTS or is_ad(check):
                continue
            code = extract_code(check)
            p = Path(dirpath) / name
            key = (dirpath, code) if code else None
            if key and key in index:
                index[key][2].append(p)
                continue
            entry = [code, p, [p]]
            found.append(entry)
            if key:
                index[key] = entry
    found.sort(key=lambda t: (t[0] is None, t[0] or "", t[1].name.lower()))
    return found


# ------------------------------------------------------------------- network

_route_lock = threading.Lock()
_route_state = {}  # route name -> epoch until which it is considered bad


def _route_ok(name) -> bool:
    with _route_lock:
        return time.time() >= _route_state.get(name, 0)


def _route_fail(name, cooldown=60):
    with _route_lock:
        _route_state[name] = time.time() + cooldown


def _route_success(name):
    with _route_lock:
        _route_state.pop(name, None)


def _get(url, extra_headers=None, **kw):
    headers = {**HEADERS, **(extra_headers or {})}
    return requests.get(url, headers=headers, timeout=(5, 20), **kw)


# Paste a free Jina API key (https://jina.ai) here to make the proxy
# route reliable; cache/settings.json "jina_api_key" overrides it.
DEFAULT_JINA_API_KEY = ""


def _jina_get(url, timeout=(5, 40)):
    """Fetch via the r.jina.ai reader proxy.

    Anonymous access is blocked on some networks; a free API key makes
    this route reliable.
    """
    key = None
    try:
        key = load_settings().get("jina_api_key")
    except Exception:
        pass
    if not key:
        key = DEFAULT_JINA_API_KEY
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return requests.get(f"https://r.jina.ai/{url}", headers=headers,
                        timeout=timeout)


def _get_cover_image(url: str, progress=None) -> bytes | None:
    """Download a cover, reporting (done, total, bytes_per_sec)."""
    try:
        r = _get(url, extra_headers={"Referer": "https://javdb.com/"},
                 stream=True)
        if r.status_code != 200:
            return None
        total = int(r.headers.get("Content-Length") or 0)
        chunks, done = [], 0
        t_start = t0 = time.time()
        b0, rate = 0, 0.0
        for chunk in r.iter_content(16384):
            chunks.append(chunk)
            done += len(chunk)
            if progress:
                now = time.time()
                if now - t0 >= 0.3:
                    rate = (done - b0) / (now - t0)
                    t0, b0 = now, done
                progress(done, total, rate)
        if progress and done:
            elapsed = max(time.time() - t_start, 0.001)
            progress(done, total, done / elapsed)  # average for fast grabs
        data = b"".join(chunks)
        return data or None
    except Exception:
        return None


def _search_javdb(code, note=None):
    """Return (movie_url, cover_url) from javdb, automatically failing
    over between the direct route and the r.jina.ai reader proxy.

    Whichever route last worked is tried first; a failing route is
    benched for a cooldown and re-probed afterwards, so we always ride
    the route that currently works.
    """

    def say(text, url=None):
        if note:
            note(text, url)

    def via_direct():
        r = _get("https://javdb.com/search", params={"q": code, "f": "all"})
        if r.status_code in (403, 429):
            _route_fail("javdb-direct", 300)
            return "fail"
        if r.status_code != 200:
            _route_fail("javdb-direct", 60)
            return "fail"
        _route_success("javdb-direct")
        m = re.search(r'<div class="item">.*?<a href="(/v/[^"]+)".*?'
                      r'<img[^>]+src="([^"]+)"', r.text, re.S)
        if not m:
            return "empty"  # genuine no-results
        return ("https://javdb.com" + m.group(1), m.group(2))

    def via_jina():
        r = _jina_get(f"https://javdb.com/search?q={code}&f=all")
        if r.status_code in (401, 403, 429):
            _route_fail("javdb-jina", 60)
            return "fail"
        if r.status_code != 200:
            _route_fail("javdb-jina", 60)
            return "fail"
        _route_success("javdb-jina")
        mv = re.search(r"\((https://javdb\.com/v/[^)\s]+)", r.text)
        cv = re.search(
            r"https://c\d\.jdbstatic\.com/covers/[^\s\)\"']+", r.text)
        if not mv and not cv:
            return "empty"
        return (mv.group(1) if mv else None, cv.group(0) if cv else None)

    routes = {"javdb-direct": via_direct, "javdb-jina": via_jina}
    order = [n for n in ("javdb-direct", "javdb-jina") if _route_ok(n)]
    if not order:  # both benched — probe direct again
        order = ["javdb-direct", "javdb-jina"]
    for name in order:
        if name == "javdb-jina":
            say("JavDB rate-limited — searching via proxy…",
                f"https://r.jina.ai/https://javdb.com/search?q={code}")
        try:
            result = routes[name]()
        except Exception:
            _route_fail(name, 60)
            continue
        if result == "fail":
            continue
        if result == "empty":
            return None
        return result
    return None


def _meta_from_markdown(text, code):
    """Parse title/tags out of a proxied javdb movie page (markdown)."""
    title = None
    m = re.search(r"^## \*\*([^*]+)\*\*\*\*(.+?)\*\*\s*$", text, re.M)
    if m:
        title = m.group(2).strip()
    tags = clean_tags(re.findall(
        r"\[([^\]]+)\]\(https://javdb\.com/tags[^)]*\)", text))
    if not title and not tags:
        return None
    return {"title": title, "tags": tags}


def _meta_direct(movie_url):
    if not _route_ok("javdb-direct"):
        return None
    try:
        r = _get(movie_url)
    except Exception:
        _route_fail("javdb-direct", 60)
        return None
    if r.status_code in (403, 429):
        _route_fail("javdb-direct", 300)
        return None
    if r.status_code != 200:
        return None
    _route_success("javdb-direct")
    title = None
    m = re.search(r'<h2 class="title[^"]*">(.*?)</h2>', r.text, re.S)
    if m:
        t = re.sub(r"<[^>]+>", " ", m.group(1))
        t = re.sub(r"\s+", " ", t).strip()
        t = re.sub(r"^[A-Za-z]{2,6}[-_]?\d{2,5}\s*", "", t)
        title = t or None
    tags = clean_tags(re.findall(r'href="/tags[^"]*"[^>]*>([^<]+)</a>',
                                 r.text))
    if not title and not tags:
        return None
    return {"title": title, "tags": tags}


def _meta_proxy(movie_url):
    if not _route_ok("javdb-jina"):
        return None
    try:
        r = _jina_get(movie_url)
    except Exception:
        _route_fail("javdb-jina", 60)
        return None
    if r.status_code != 200:
        _route_fail("javdb-jina", 60)
        return None
    _route_success("javdb-jina")
    return _meta_from_markdown(r.text, "")


def _fetch_javbus_cover(code: str) -> bytes | None:
    s = requests.Session()
    s.headers.update(HEADERS)
    try:
        r = s.get(f"https://www.javbus.com/search/{code}",
                  timeout=(5, 20), allow_redirects=True)
    except Exception:
        return None
    if r.status_code != 200 or "/movie/" not in r.url:
        return None
    m = re.search(r'class="bigImage"[^>]*>\s*<a[^>]*>\s*<img[^>]+src="([^"]+)"',
                  r.text)
    if not m:
        return None
    src = m.group(1)
    if src.startswith("/"):
        src = "https://www.javbus.com" + src
    try:
        img = s.get(src, timeout=(5, 20), headers={"Referer": r.url})
    except Exception:
        return None
    return img.content if img.status_code == 200 and img.content else None


def _meta_fc2(code):
    """Title/tags from the official FC2 marketplace (via reader proxy)."""
    m = re.match(r"FC2-PPV-(\d+)", code, re.I)
    if not m:
        return None
    try:
        r = _jina_get("https://adult.contents.fc2.com"
                      f"/article/{m.group(1)}/")
    except Exception:
        return None
    if r.status_code != 200:
        return None
    title = None
    tm = re.search(r"^Title: (.+)$", r.text, re.M)
    if tm:
        title = tm.group(1).strip()
    tags = re.findall(
        r"\[([^\]]+)\]\(https://adult\.contents\.fc2\.com/search/\?tag=",
        r.text)
    covers = re.findall(
        r"https://contents-thumbnail\d\.fc2\.com/w\d+/[^)\s]+\.(?:jpg|png)",
        r.text)
    cover = None
    if covers:
        big = [u for u in covers if "/w1280/" in u]
        cover = big[0] if big else covers[0]
    if not title and not tags:
        return None
    return {"title": title, "tags": tags, "cover": cover}


def _meta_javgg(code):
    """English title/tags from javgg.net (direct article URLs)."""
    try:
        r = _get(f"https://javgg.net/jav/{code.lower()}/")
    except Exception:
        return None
    if r.status_code != 200 or "h1titlesingle" not in r.text:
        return None
    title = None
    tm = re.search(r'<h1 class="h1titlesingle">(.*?)</h1>', r.text, re.S)
    if tm:
        t = re.sub(r"<[^>]+>", "", tm.group(1)).strip()
        t = re.sub(r"\s*-\s*JavGG\.net\s*$", "", t)
        t = re.sub(r"^[A-Za-z0-9-]+\s*[-–]?\s*", "", t)  # drop code prefix
        title = t or None
    tags = []
    for t in re.findall(
            r'href="https://javgg\.net/(?:tag|genre)/[^"]+"[^>]*>'
            r"([^<]{1,40})</a>", r.text):
        t = t.strip()
        if t and t.lower() not in (x.lower() for x in tags):
            tags.append(t)
    tags = clean_tags(tags)
    if not title and not tags:
        return None
    return {"title": title, "tags": tags}


def _meta_r18(code):
    """English metadata from the r18.dev JSON API (FANZA catalog)."""
    m = re.match(r"([A-Za-z]+\d*)-?(\d+)$", code)
    if not m:
        return None
    cid = f"{m.group(1).lower()}{int(m.group(2)):05d}"
    if not _route_ok("r18"):
        return None
    try:
        r = _get(f"https://r18.dev/videos/vod/movies/detail"
                 f"/-/id={cid}/json")
    except Exception:
        _route_fail("r18", 60)
        return None
    if r.status_code == 429:
        _route_fail("r18", 60)
        return None
    if r.status_code != 200:
        return None  # genuine catalog miss
    try:
        j = r.json()
    except ValueError:
        _route_fail("r18", 60)
        return None
    _route_success("r18")
    if not j.get("title"):
        return None
    meta = {"title": j["title"],
            "tags": clean_tags([c.get("name", "")
                                for c in j.get("categories", [])])}
    actresses = [a.get("name") for a in j.get("actresses", [])
                 if a.get("name")]
    if actresses:
        meta["actresses"] = actresses
    if j.get("release_date"):
        meta["date"] = str(j["release_date"])[:10]
    if j.get("runtime_minutes"):
        meta["runtime"] = j["runtime_minutes"]
    maker = (j.get("maker") or {}).get("name")
    if maker:
        meta["maker"] = maker
    cover = ((j.get("images") or {}).get("cover_image") or {}).get("large")
    if cover:
        meta["cover"] = cover
    return meta


ENGLISH_TITLE_SOURCES = {"JavGG", "R18"}
META_SOURCES = ["Auto", "JavDB", "FC2 Official", "R18", "JavGG"]


def fetch_all(code: str, progress=None, source="Auto", stage=None,
              need_cover=True, need_meta=True):
    """Fetch (meta_dict_or_None, cover_bytes_or_None) for a JAV code.

    `stage` is an optional callback receiving short status strings so the
    UI can show which part of the request pipeline is running.
    `need_cover` / `need_meta` skip work already satisfied by the cache.
    """
    def note(text, url=None):
        if stage:
            stage(text, url)

    if not need_cover and not need_meta:
        return None, None
    movie_url = cover_url = None
    img = None
    note("searching JavDB…", f"https://javdb.com/search?q={code}")
    search = _search_javdb(code, note)
    if search:
        movie_url, cover_url = search
    if need_cover and cover_url:
        note("downloading cover…", cover_url)
        img = _get_cover_image(cover_url, progress)
    if need_cover and img is None:
        note("trying JavBus for cover…",
             f"https://www.javbus.com/search/{code}")
        img = _fetch_javbus_cover(code)
    if not need_meta:
        return None, img

    def javdb_meta():
        if not movie_url:
            return None
        return _meta_direct(movie_url) or _meta_proxy(movie_url)

    getters = {"JavDB": javdb_meta, "FC2 Official": lambda: _meta_fc2(code),
               "R18": lambda: _meta_r18(code),
               "JavGG": lambda: _meta_javgg(code)}
    if source == "Auto":
        if code.upper().startswith("FC2"):
            chain = ["FC2 Official", "JavDB"]
        else:
            chain = ["JavDB", "R18", "JavGG"]
    else:
        chain = [source] + [s for s in getters
                            if s != source and s != "Auto"]
    title, tags, title_en = None, [], None
    alt_cover = None
    extras = {}
    meta_urls = {
        "JavDB": movie_url,
        "FC2 Official": ("https://adult.contents.fc2.com/article/"
                         + (code.upper().replace("FC2-PPV-", "") + "/"
                            if code.upper().startswith("FC2-PPV") else "")),
        "JavGG": f"https://javgg.net/jav/{code.lower()}/",
    }
    for name in chain:
        note(f"fetching title & tags from {name}…", meta_urls.get(name))
        try:
            m = getters[name]()
        except Exception:
            m = None
        if not m:
            continue
        if alt_cover is None and m.get("cover"):
            alt_cover = m["cover"]
        mt = m.get("title")
        if mt:
            if name in ENGLISH_TITLE_SOURCES:
                title_en = title_en or mt
            elif not title:
                title = mt
        if not tags and m.get("tags"):
            tags = m["tags"]
        for extra in ("actresses", "date", "runtime", "maker"):
            if extra not in extras and m.get(extra):
                extras[extra] = m[extra]
        if title and tags and title_en and "actresses" in extras:
            break
    if not title:
        title = title_en
        title_en = None
    if need_cover and img is None and alt_cover:
        note("downloading cover (FC2)…", alt_cover)
        img = _get_cover_image(alt_cover, progress)
    meta = None
    if title or tags or extras:
        meta = {"title": title, "tags": tags}
        if title_en:
            meta["title_en"] = title_en
        meta.update(extras)
    return meta, img


# -------------------------------------------------------------------- cache

def _cover_path(code):
    return CACHE_DIR / f"{code}.jpg"


def _meta_path(code):
    return META_DIR / f"{code}.json"


def load_cached_cover(code):
    p = _cover_path(code)
    if p.exists():
        try:
            return p.read_bytes()
        except OSError:
            return None
    return None


def save_cached_cover(code, data):
    try:
        _cover_path(code).write_bytes(data)
    except OSError:
        pass


def load_cached_meta(code):
    p = _meta_path(code)
    if p.exists():
        try:
            return json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            return None
    return None


def save_cached_meta(code, meta):
    try:
        _meta_path(code).write_text(json.dumps(meta, ensure_ascii=False),
                                    "utf-8")
    except OSError:
        pass


# -------------------------------------------------------------- translation

_translator = None  # None = untested, False = unavailable


def translator_available() -> bool:
    global _translator
    if _translator is None:
        try:
            # use the MiniSBD sentence splitter: the default stanza path
            # would require torch (~1 GB) for no quality gain here
            os.environ.setdefault("ARGOS_CHUNK_TYPE", "MINISBD")
            try:
                import stanza  # noqa: F401
            except ImportError:
                # argostranslate hard-imports stanza but only uses it for a
                # legacy sentence splitter; the default (MiniSBD) path never
                # touches it, so a stub satisfies the import.
                import sys
                import types
                stub = types.ModuleType("stanza")

                class _Pipeline:
                    def __init__(self, *a, **k):
                        raise RuntimeError("stanza is not installed")

                stub.Pipeline = _Pipeline
                sys.modules["stanza"] = stub
            import argostranslate.translate as atr
            # fails if the ja->en model is not installed
            atr.translate("テスト", "ja", "en")
            _translator = atr
        except Exception:
            _translator = False
    return bool(_translator)


def translate_text(text: str) -> str | None:
    if not text or not translator_available():
        return None
    try:
        return _translator.translate(text, "ja", "en")
    except Exception:
        return None


def has_japanese(text: str) -> bool:
    return bool(text) and bool(CJK_RE.search(text))


# --------------------------------------------------------------- qbittorrent

QB_API = "http://localhost:8080/api/v2"
QB_BT_BACKUP = Path.home() / ".local" / "share" / "qBittorrent" / "BT_backup"


def _bdecode(data, i=0):
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        out = []
        i += 1
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out = {}
        i += 1
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    j = data.index(b":", i)
    n = int(data[i:j])
    return data[j + 1:j + 1 + n], j + 1 + n


def _qb_via_api():
    try:
        r = requests.get(f"{QB_API}/torrents/info", timeout=3)
        data = r.json()
        if not isinstance(data, list):
            return None  # something else is listening on this port
        out = []
        for t in data:
            progress = t.get("progress", 1)
            if progress >= 1:
                continue
            out.append({
                "path": t.get("content_path")
                        or os.path.join(t.get("save_path", ""),
                                        t.get("name", "")),
                "code": extract_code(t.get("name", "")),
                "progress": progress,
            })
        return out
    except Exception:
        return None


def _qb_via_fastresume():
    """Read incomplete torrents straight from qBittorrent's BT_backup.

    Works without the WebUI; progress is the fraction of pieces present in
    the resume bitfield.
    """
    if not QB_BT_BACKUP.is_dir():
        return None
    out = []
    for f in QB_BT_BACKUP.glob("*.fastresume"):
        try:
            d, _ = _bdecode(f.read_bytes())
            if d.get(b"finished_time", 0) or d.get(b"completed_time", 0):
                continue  # finished
            name = (d.get(b"qBt-name") or d.get(b"name") or b"").decode(
                "utf-8", "replace")
            save_path = (d.get(b"qBt-savePath") or d.get(b"save_path")
                         or b"").decode("utf-8", "replace")
            bitfield = d.get(b"pieces", b"")
            npieces = len(d.get(b"piece_priority") or ()) \
                or len(bitfield) * 8
            have = sum(b.bit_count() for b in bitfield)
            progress = min(have / npieces, 1.0) if npieces else 0.0
            out.append({
                "path": os.path.join(save_path, name),
                "code": extract_code(name),
                "progress": progress,
            })
        except Exception:
            continue
    return out


def qb_incomplete():
    """Incomplete torrents: [{path, code, progress}], [] if unavailable."""
    result = _qb_via_api()
    if result is None:
        result = _qb_via_fastresume()
    return result or []


# ----------------------------------------------------------------------- UI

def pick_folder_native(parent):
    """Folder picker: native GTK/KDE dialog when available, tk as fallback."""
    import shutil
    for cmd in (
        ["zenity", "--file-selection", "--directory",
         "--title=Choose video folder"],
        ["yad", "--file-selection", "--directory",
         "--title=Choose video folder", "--width=900", "--height=600"],
        ["kdialog", "--getexistingdirectory", str(Path.home())],
    ):
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=600)
            path = r.stdout.strip()
            if r.returncode == 0 and path:
                return path
            if r.returncode in (1, 129):  # user cancelled
                return None
        except Exception:
            continue
    return filedialog.askdirectory(parent=parent) or None


RECENTS_PATH = CACHE_DIR / "recents.json"
SETTINGS_PATH = CACHE_DIR / "settings.json"


def load_settings():
    try:
        return json.loads(SETTINGS_PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    try:
        SETTINGS_PATH.write_text(json.dumps(settings), "utf-8")
    except OSError:
        pass


def load_recents():
    try:
        data = json.loads(RECENTS_PATH.read_text("utf-8"))
        return [p for p in data if Path(p).is_dir()][:8]
    except (OSError, ValueError):
        return []


def save_recents(recents):
    try:
        RECENTS_PATH.write_text(json.dumps(recents), "utf-8")
    except OSError:
        pass


class JavThumbsApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("JavThumbs")
        self.geometry("1360x840")
        self.configure(bg=BG)

        self.entries = []          # dicts: code, path, img, meta, photo, widgets
        self.filtered = []
        self._by_path = {}
        self._queue = queue.Queue()
        self._scan_gen = 0
        self._cols = 0
        self._tip_job = None
        self._zoom_job = None
        self._filter_job = None
        self._fit_scheduled = False
        self._preview_widgets = None
        self._preview_entry = None
        self._dl_rates = {}       # code -> (bytes/sec, timestamp)
        self._dl_latest = {}      # code -> cumulative bytes this scan
        self._dl_current = None   # (code, done, total) of the active file
        self._relayout_pending = False
        self._loading = None      # loading-screen widgets dict
        self._loading_skip = False
        self._detail = None       # detail-modal overlay
        self._detail_job = None
        try:
            self.zoom = min(2.0, max(0.5,
                                     float(load_settings().get("zoom", 1.0))))
        except (TypeError, ValueError):
            self.zoom = 1.0
        self._placeholder = None
        self._building = False
        self._update_card_dims()

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        META_DIR.mkdir(parents=True, exist_ok=True)

        self._chip_font = tkfont.Font(family="sans-serif", size=8)
        self._build_style()
        self._build_ui()
        self.after(100, self._drain_queue)
        self.after(15000, self._poll_qb)

    def _update_card_dims(self):
        self.card_w = int(THUMB_W * self.zoom)
        self.card_img_h = int(THUMB_H * self.zoom)
        self.card_h = self.card_img_h + CARD_TEXT_H

    def _poll_qb(self):
        if self.entries:
            def work():
                self._queue.put(("qb", self._scan_gen, qb_incomplete()))
            threading.Thread(target=work, daemon=True).start()
        self.after(15000, self._poll_qb)

    # ---------- look & feel ----------
    def _build_style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Horizontal.TProgressbar", troughcolor=BG_BAR,
                        background=ACCENT, bordercolor=BG_BAR,
                        lightcolor=ACCENT, darkcolor=ACCENT)
        style.configure("TCheckbutton", background=BG, foreground=FG_DIM,
                        focuscolor=BG)
        style.map("TCheckbutton",
                  background=[("active", BG)],
                  foreground=[("active", FG)])

    def _flat_button(self, parent, text, command):
        b = tk.Label(parent, text=text, bg="#2a2a38", fg=FG, padx=14, pady=6,
                     cursor="hand2", font=("sans-serif", 10))
        b.bind("<Button-1>", lambda _e: command())
        b.bind("<Enter>", lambda _e: b.configure(bg=ACCENT, fg="#101018"))
        b.bind("<Leave>", lambda _e: b.configure(bg="#2a2a38", fg=FG))
        return b

    def _build_ui(self):
        top = tk.Frame(self, bg=BG)
        top.pack(fill=tk.X, padx=14, pady=(12, 8))

        self._flat_button(top, "📁  Choose Folder", self.choose_folder
                          ).pack(side=tk.LEFT)
        self.recents_btn = self._flat_button(top, "▾", self._show_recents)
        self.recents_btn.pack(side=tk.LEFT, padx=(4, 0))

        tk.Label(top, text="Filter", bg=BG, fg=FG_DIM,
                 font=("sans-serif", 10)).pack(side=tk.LEFT, padx=(18, 6))
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self._debounced_filter())
        fentry = tk.Entry(top, textvariable=self.filter_var, width=24,
                          bg="#22222e", fg=FG, insertbackground=FG,
                          relief=tk.FLAT, highlightthickness=1,
                          highlightcolor=ACCENT, highlightbackground="#33334a")
        fentry.pack(side=tk.LEFT, ipady=4)
        clear = tk.Label(top, text="✕", bg=BG, fg=FG_DIM, cursor="hand2",
                         padx=6)
        clear.pack(side=tk.LEFT)
        clear.bind("<Button-1>", lambda _e: self.filter_var.set(""))
        clear.bind("<Enter>", lambda _e: clear.configure(fg=FG))
        clear.bind("<Leave>", lambda _e: clear.configure(fg=FG_DIM))

        self.selected_tags = set()
        self.tags_btn = self._flat_button(top, "Tags ▾", self._open_tag_picker)
        self.tags_btn.pack(side=tk.LEFT, padx=(14, 0))

        tk.Label(top, text="Source", bg=BG, fg=FG_DIM,
                 font=("sans-serif", 10)).pack(side=tk.LEFT, padx=(14, 4))
        self.source_var = tk.StringVar(value="Auto")
        self._source_snapshot = "Auto"
        src_menu = tk.OptionMenu(top, self.source_var, *META_SOURCES,
                                 command=lambda _: self._on_source_change())
        src_menu.configure(bg="#2a2a38", fg=FG, activebackground=ACCENT,
                           activeforeground="#101018", relief=tk.FLAT,
                           highlightthickness=0, padx=8)
        src_menu["menu"].configure(bg="#22222e", fg=FG,
                                   activebackground=ACCENT,
                                   activeforeground="#101018")
        src_menu.pack(side=tk.LEFT)

        self.completed_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Completed only",
                        variable=self.completed_var,
                        command=self._apply_filter).pack(side=tk.RIGHT,
                                                         padx=(0, 10))

        self.jav_only_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="JAV only",
                        variable=self.jav_only_var,
                        command=self._apply_filter).pack(side=tk.RIGHT)

        self.all_cats_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="All categories",
                        variable=self.all_cats_var,
                        command=self._rerender_tags).pack(side=tk.RIGHT)

        self.details_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="Show title & tags",
                        variable=self.details_var,
                        command=self._toggle_details).pack(side=tk.RIGHT)

        self.translate_var = tk.BooleanVar(value=False)
        self._tr_queue = queue.Queue()
        self._tr_pending = set()
        self._tr_thread = None
        self.translate_btn = ttk.Checkbutton(
            top, text="EN titles", variable=self.translate_var,
            command=self._toggle_translate)
        self.translate_btn.pack(side=tk.RIGHT, padx=(0, 10))

        self.path_var = tk.StringVar(value="")

        # scrollable thumbnail canvas
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0)
        vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.canvas.pack(fill=tk.BOTH, expand=True, padx=6)
        self.grid_frame = tk.Frame(self.canvas, bg=BG)
        self._grid_win = self.canvas.create_window((0, 0),
                                                   window=self.grid_frame,
                                                   anchor="nw")
        self.grid_frame.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        # wheel scrolling: <MouseWheel> covers Windows/macOS,
        # Button-4/5 covers X11 (wheel, touchpad).
        # All feed an eased pixel-scroll animator for smooth motion.
        self._scroll_target = None
        self._scroll_job = None
        self.canvas.bind_all("<MouseWheel>", lambda e: self._wheel_scroll(
            -60 if e.delta > 0 else 60))
        self.canvas.bind_all("<Button-4>", lambda e: self._wheel_scroll(-60))
        self.canvas.bind_all("<Button-5>", lambda e: self._wheel_scroll(60))
        # Ctrl+wheel zooms the cards
        self.canvas.bind_all("<Control-Button-4>",
                             lambda e: self.set_zoom(self.zoom + 0.1))
        self.canvas.bind_all("<Control-Button-5>",
                             lambda e: self.set_zoom(self.zoom - 0.1))
        self.canvas.bind_all("<Control-MouseWheel>",
                             lambda e: self.set_zoom(
                                 self.zoom + (0.1 if e.delta > 0 else -0.1)))
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        self._tile_w = self.card_w + 22  # refined after the first tile

        # status bar with progress
        bar = tk.Frame(self, bg=BG_BAR)
        bar.pack(fill=tk.X, side=tk.BOTTOM)

        zoomf = tk.Frame(bar, bg=BG_BAR)
        zoomf.pack(side=tk.RIGHT, padx=(4, 8))

        def _zbtn(parent, text, cmd):
            b = tk.Label(parent, text=text, bg="#2a2a38", fg=FG,
                         padx=8, pady=1, cursor="hand2",
                         font=("sans-serif", 9))
            b.bind("<Button-1>", lambda _e: cmd())
            b.bind("<Enter>", lambda _e: b.configure(bg=ACCENT,
                                                     fg="#101018"))
            b.bind("<Leave>", lambda _e: b.configure(bg="#2a2a38", fg=FG))
            return b

        _zbtn(zoomf, "−", lambda: self.set_zoom(self.zoom - 0.1)
              ).pack(side=tk.LEFT)
        self.zoom_label = tk.Label(zoomf, text=f"{int(self.zoom * 100)}%",
                                   bg=BG_BAR, fg=FG_DIM,
                                   font=("sans-serif", 9), width=5)
        self.zoom_label.pack(side=tk.LEFT)
        _zbtn(zoomf, "+", lambda: self.set_zoom(self.zoom + 0.1)
              ).pack(side=tk.LEFT)

        self.status_var = tk.StringVar(value="Select a folder to begin")
        tk.Label(bar, textvariable=self.status_var, bg=BG_BAR, fg="#8fd48f",
                 anchor="w", font=("sans-serif", 9),
                 padx=10, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress = ttk.Progressbar(bar, length=220, mode="determinate")
        # packed only while fetching
        self.speed_var = tk.StringVar(value="")
        tk.Label(bar, textvariable=self.speed_var, bg=BG_BAR, fg=ACCENT,
                 font=("monospace", 9), padx=8).pack(side=tk.RIGHT)
        tk.Label(bar, textvariable=self.path_var, bg=BG_BAR, fg=FG_DIM,
                 font=("sans-serif", 9), padx=10).pack(side=tk.RIGHT)

    # ---------- loading screen ----------
    def _show_loading(self):
        self._loading_skip = False
        self._hide_loading()
        f = tk.Frame(self.canvas, bg=BG)
        f.place(x=0, y=0, relwidth=1, relheight=1)
        inner = tk.Frame(f, bg=BG)
        inner.place(relx=0.5, rely=0.5, anchor="center")
        # fixed-size stage so the layout never shifts between covers
        cw = max(self.canvas.winfo_width(), 700)
        ch = max(self.canvas.winfo_height(), 500)
        box_w, box_h = int(cw * 0.72), int(ch * 0.58)
        flow = tk.Canvas(inner, width=box_w, height=box_h, bg=BG,
                         highlightthickness=0, bd=0)
        flow.pack()
        code_label = tk.Label(inner, text="Fetching covers…", bg=BG, fg=FG,
                              font=("sans-serif", 15, "bold"))
        code_label.pack(pady=(16, 6))
        stats_label = tk.Label(inner, text="", bg=BG, fg=FG,
                               font=("monospace", 11))
        stats_label.pack()
        stage_label = tk.Label(inner, text="", bg=BG, fg=FG_DIM,
                               font=("sans-serif", 10))
        stage_label.pack(pady=(2, 0))
        url_label = tk.Label(inner, text="", bg=BG, fg="#5a5a70",
                             font=("monospace", 8))
        url_label.pack()
        bar = ttk.Progressbar(inner, length=520, mode="determinate")
        bar.pack(pady=(14, 0))
        spin_cv = tk.Canvas(inner, width=44, height=44, bg=BG,
                            highlightthickness=0)
        spin_cv.pack(pady=(16, 0))
        spin_arc = spin_cv.create_arc(6, 6, 38, 38, start=0, extent=110,
                                      style="arc", outline="#ffffff",
                                      width=4)
        skip = self._flat_button(inner, "✕  Skip", self._dismiss_loading)
        skip.pack(pady=(14, 0))
        self._loading = {"frame": f, "flow": flow, "code": code_label,
                         "stats": stats_label, "stage": stage_label,
                         "url": url_label, "bar": bar,
                         "box": (box_w, box_h), "items": [],
                         "spin_cv": spin_cv, "spin_arc": spin_arc,
                         "spin_angle": 0, "spin_job": None,
                         "flow_job": None, "tick_job": None}
        self._spin_step()
        self._loading_tick()

    def _spin_step(self):
        ld = self._loading
        if ld is None:
            return
        ld["spin_angle"] = (ld["spin_angle"] + 14) % 360
        try:
            ld["spin_cv"].itemconfigure(ld["spin_arc"],
                                        start=ld["spin_angle"])
        except tk.TclError:
            return
        ld["spin_job"] = self.after(28, self._spin_step)

    def _dismiss_loading(self):
        self._loading_skip = True
        self._hide_loading()

    def _hide_loading(self):
        if self._loading is not None:
            for job_key in ("spin_job", "tick_job"):
                if self._loading.get(job_key) is not None:
                    try:
                        self.after_cancel(self._loading[job_key])
                    except tk.TclError:
                        pass
            try:
                self._loading["frame"].destroy()
            except tk.TclError:
                pass
            self._loading = None
        if self._relayout_pending:
            self._relayout_pending = False
            self._relayout()

    def _img_pool_submit(self, fn):
        pool = getattr(self, "_img_pool", None)
        if pool is None:
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(max_workers=3,
                                      thread_name_prefix="img")
            self._img_pool = pool
        pool.submit(fn)

    def _prerender_photo(self, e):
        """Decode a card's cover off the UI thread (used while loading)."""
        img = e["img"]
        w, h = self.card_w, self.card_img_h
        zoom = self.zoom
        path = e["path"]
        gen = self._scan_gen

        def work():
            try:
                im = Image.open(io.BytesIO(img))
                im.draft("RGB", (w * 2, h * 2))
                im = im.convert("RGB")
                im.thumbnail((w, h))
                frame = Image.new("RGB", (w, h), (31, 31, 40))
                frame.paste(im, ((w - im.width) // 2,
                                 (h - im.height) // 2))
                rgba = frame.convert("RGBA")
                rgba.putalpha(_rounded_mask(w, h, CARD_R))
            except Exception:
                return
            self._queue.put(("photo_ready", gen, path, rgba, zoom))

        self._img_pool_submit(work)

    def _loading_cover(self, code, img):
        """Decode/resize on a worker thread so the UI never stalls."""
        ld = self._loading
        if ld is None or not img:
            return
        bw, bh = ld["box"]
        gen = self._scan_gen

        def work():
            def cover_fit(src, w, h):
                s = max(w / src.width, h / src.height)
                r = src.resize((max(1, int(src.width * s + 0.5)),
                                max(1, int(src.height * s + 0.5))),
                               Image.LANCZOS)
                x = (r.width - w) // 2
                y = (r.height - h) // 2
                return r.crop((x, y, x + w, y + h))

            try:
                im = Image.open(io.BytesIO(img))
                im.draft("RGB", (1400, 1400))
                im = im.convert("RGB")
                rendered = {
                    "L": cover_fit(im, int(bw * 0.40), int(bh * 0.92)),
                    "M": cover_fit(im, int(bw * 0.27), int(bh * 0.66)),
                    "S": cover_fit(im, int(bw * 0.19), int(bh * 0.50)),
                }
            except Exception:
                return
            self._queue.put(("flow_ready", gen, code, rendered))

        self._img_pool_submit(work)

    def _flow_add(self, code, rendered):
        """Main-thread part: wrap rendered PIL images and start the slide."""
        ld = self._loading
        if ld is None:
            return
        try:
            sizes = {k: ImageTk.PhotoImage(v) for k, v in rendered.items()}
        except Exception:
            return
        bw, bh = ld["box"]
        flow = ld["flow"]
        # new cover enters from the right edge
        item = flow.create_image(bw + 250, bh // 2, image=sizes["M"])
        ld["items"].append({"item": item, "x": float(bw + 250),
                            "tx": 0.0, "photos": sizes})
        del ld["items"][:-5]
        ld["code"].configure(text=code or "")
        self._flow_targets()
        if ld.get("flow_job") is None:
            ld["flow_job"] = self.after(16, self._flow_step)

    def _flow_targets(self):
        ld = self._loading
        if ld is None:
            return
        bw, bh = ld["box"]
        slots = [(bw * 0.60, "L"), (bw * 0.26, "M"), (bw * 0.08, "S"),
                 (bw * -0.05, "S"), (bw * -0.15, "S")]
        items = ld["items"]
        for rank, entry in enumerate(reversed(items)):
            if rank >= len(slots):
                try:
                    ld["flow"].delete(entry["item"])
                except tk.TclError:
                    pass
                entry["dead"] = True
                continue
            x, size = slots[rank]
            entry["tx"] = x
            try:
                ld["flow"].itemconfigure(entry["item"],
                                         image=entry["photos"][size])
                ld["flow"].tag_raise(entry["item"])
            except tk.TclError:
                entry["dead"] = True
        ld["items"] = [e for e in items if not e.get("dead")]
        # raise in slot order so the newest is on top
        for entry in items:
            if not entry.get("dead"):
                try:
                    ld["flow"].tag_raise(entry["item"])
                except tk.TclError:
                    pass

    def _flow_step(self):
        ld = self._loading
        if ld is None:
            return
        ld["flow_job"] = None
        moving = False
        for entry in ld["items"]:
            diff = entry["tx"] - entry["x"]
            if abs(diff) > 0.8:
                entry["x"] += diff * 0.22
                moving = True
            else:
                entry["x"] = entry["tx"]
            try:
                ld["flow"].coords(entry["item"], entry["x"],
                                  ld["box"][1] // 2)
            except tk.TclError:
                pass
        if moving:
            ld["flow_job"] = self.after(16, self._flow_step)

    @staticmethod
    def _fmt_bytes(n):
        if n >= 1e9:
            return f"{n / 1e9:.2f} GB"
        if n >= 1e6:
            return f"{n / 1e6:.1f} MB"
        return f"{n / 1e3:.0f} KB"

    def _loading_tick(self):
        """Keep the stats line (total bytes + speed) always up to date."""
        ld = self._loading
        if ld is None:
            return
        now = time.time()
        total = sum(self._dl_latest.values())
        rate = sum(r for r, ts in self._dl_rates.values() if now - ts < 2.5)
        speed = (f"{rate / 1e6:.1f} MB/s" if rate >= 1e6
                 else f"{rate / 1e3:.0f} KB/s")
        text = f"↓ {self._fmt_bytes(total)} total   {speed}"
        cur = self._dl_current
        if cur is not None and rate > 0:
            code, done_b, total_b = cur
            pct = f" — {done_b * 100 // total_b}%" if total_b else ""
            text += f"   |   {code} {self._fmt_bytes(done_b)}{pct}"
        try:
            ld["stats"].configure(text=text)
        except tk.TclError:
            return
        ld["tick_job"] = self.after(400, self._loading_tick)

    # ---------- scanning ----------
    def choose_folder(self):
        folder = pick_folder_native(self)
        if folder:
            self.start_scan(Path(folder))

    def _show_recents(self):
        menu = tk.Menu(self, tearoff=0, bg="#22222e", fg=FG,
                       activebackground=ACCENT, activeforeground="#101018")
        recents = load_recents()
        if not recents:
            menu.add_command(label="(no recent folders)", state=tk.DISABLED)
        for p in recents:
            menu.add_command(label=p,
                             command=lambda p=p: self.start_scan(Path(p)))
        menu.tk_popup(self.recents_btn.winfo_rootx(),
                      self.recents_btn.winfo_rooty()
                      + self.recents_btn.winfo_height())

    def _remember_folder(self, folder: str):
        recents = [folder] + [p for p in load_recents() if p != folder]
        save_recents(recents[:8])

    def start_scan(self, root: Path):
        self.path_var.set(str(root))
        self._remember_folder(str(root))
        self._source_snapshot = self.source_var.get()
        self.entries.clear()
        self._scan_gen += 1
        gen = self._scan_gen
        self.status_var.set("Scanning…")
        threading.Thread(target=self._scan_worker, args=(root, gen),
                         daemon=True).start()

    def _scan_worker(self, root, gen):
        from concurrent.futures import ThreadPoolExecutor, as_completed

        vids = scan_folder(root)
        self._queue.put(("scanned", gen, vids))
        self._queue.put(("qb", gen, qb_incomplete()))
        coded = [(c, p) for c, p, _parts in vids if c]
        total = len(coded)
        self._queue.put(("progress", gen, 0, total, ""))

        def job(code):
            meta = load_cached_meta(code)
            img = load_cached_cover(code)
            cached = meta is not None and img is not None
            if not cached:
                def cb(done_bytes, total_bytes, rate=0.0):
                    self._queue.put(("dl", gen, code, done_bytes,
                                     total_bytes, rate))

                def st(text, url=None):
                    self._queue.put(("stage", gen, code, text, url))

                new_meta, new_img = fetch_all(
                    code, cb, self._source_snapshot, st,
                    need_cover=img is None, need_meta=meta is None)
                if new_meta:
                    if meta is None:
                        meta = new_meta
                    else:  # merge into partial cached meta
                        merged = dict(meta)
                        if not clean_tags(merged.get("tags")):
                            merged["tags"] = new_meta.get("tags") or []
                        if not merged.get("title"):
                            merged["title"] = new_meta.get("title")
                        if not merged.get("title_en"):
                            merged["title_en"] = new_meta.get("title_en")
                        if merged != meta:
                            meta = merged
                    save_cached_meta(code, meta)
                if new_img and img is None:
                    img = new_img
                    save_cached_cover(code, img)
            return meta, img, cached

        done = 0
        with ThreadPoolExecutor(max_workers=2) as ex:
            futs = {ex.submit(job, c): (c, p) for c, p in coded}
            for fut in as_completed(futs):
                code, path = futs[fut]
                try:
                    meta, img, cached = fut.result()
                except Exception:
                    meta, img, cached = None, None, False
                done += 1
                self._queue.put(("cover", gen, code, path, meta, img))
                self._queue.put(("progress", gen, done, total,
                                 f"{code}{' (cached)' if cached else ''}"))
        self._queue.put(("done", gen, len(vids)))

    # ---------- qbittorrent ----------
    def _apply_qb(self, torrents):
        used = set()
        for e in self.entries:
            pct = None
            sp = str(e["path"])
            for i, t in enumerate(torrents):
                if t["path"] and (sp == t["path"] or sp.startswith(
                        t["path"].rstrip("/") + "/")):
                    pct = t["progress"]
                    used.add(i)
                    break
            if pct is None and e["code"]:
                for i, t in enumerate(torrents):
                    if t["code"] and t["code"] == e["code"]:
                        pct = t["progress"]
                        used.add(i)
                        break
            e["qb"] = pct
            self._render_qb(e)

        # ghost cards for incomplete torrents outside the scanned folder
        added = False
        for i, t in enumerate(torrents):
            if i in used or not t["path"]:
                continue
            path = Path(t["path"])
            if any(e["path"] == path for e in self.entries):
                continue
            e = {"code": t["code"] or extract_code(path.name),
                 "path": path, "img": None, "meta": None, "photo": None,
                 "tile": None, "qb": t["progress"], "ghost": True}
            self.entries.append(e)
            self._by_path[path] = e
            added = True
            if e["code"]:
                if getattr(self, "_ghost_pool", None) is None:
                    from concurrent.futures import ThreadPoolExecutor
                    self._ghost_pool = ThreadPoolExecutor(
                        max_workers=3, thread_name_prefix="ghost")
                self._ghost_pool.submit(self._ghost_fetch,
                                        self._scan_gen, e["code"], path)
        if added or self.completed_var.get():
            self._apply_filter()

    def _ghost_fetch(self, gen, code, path):
        meta = load_cached_meta(code)
        img = load_cached_cover(code)
        if meta is None or img is None:
            def cb(done_b, total_b, rate=0.0):
                self._queue.put(("dl", gen, code, done_b, total_b, rate))

            def st(text, url=None):
                self._queue.put(("stage", gen, code, text, url))

            new_meta, new_img = fetch_all(
                code, cb, self._source_snapshot, st,
                need_cover=img is None, need_meta=meta is None)
            if new_meta and meta is None:
                meta = new_meta
                save_cached_meta(code, meta)
            if new_img and img is None:
                img = new_img
                save_cached_cover(code, img)
        self._queue.put(("cover", gen, code, path, meta, img))

    def _on_source_change(self):
        """Re-fetch metadata for entries that currently have no tags."""
        self._source_snapshot = self.source_var.get()
        targets = [e for e in self.entries
                   if e["code"]
                   and not clean_tags((e.get("meta") or {}).get("tags"))]
        if not targets:
            return
        gen = self._scan_gen
        self.status_var.set(
            f"Re-fetching tags for {len(targets)} videos "
            f"from {self._source_snapshot}…")

        def work(e):
            def cb(done_b, total_b, rate=0.0):
                self._queue.put(("dl", gen, e["code"], done_b,
                                 total_b, rate))

            def st(text, url=None):
                self._queue.put(("stage", gen, e["code"], text, url))

            try:
                meta, _img = fetch_all(e["code"], cb,
                                       self._source_snapshot, st)
            except Exception:
                return
            if meta and clean_tags(meta.get("tags")):
                old = e.get("meta") or {}
                if not meta.get("title"):
                    meta["title"] = old.get("title")
                save_cached_meta(e["code"], meta)
                self._queue.put(("cover", gen, e["code"], e["path"],
                                 meta, e.get("img")))

        def pool():
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as ex:
                list(ex.map(work, targets))
            self._queue.put(("done_refetch", gen, len(targets)))

        threading.Thread(target=pool, daemon=True).start()

    def _render_qb(self, e):
        cv = e.get("tile")
        if cv is None:
            return
        for item in e.get("qb_items", []):
            cv.delete(item)
        e["qb_items"] = []
        pct = e.get("qb")
        if pct is None:
            return
        try:
            img_id = cv.create_image(9, 9, anchor="nw",
                                     image=_ring_photo(pct))
            e["qb_items"] = [img_id]
        except tk.TclError:
            pass

    # ---------- translation ----------
    def _toggle_translate(self):
        if not self.translate_var.get():
            self._render_all_meta()
            return
        self.status_var.set("Loading translation model…")
        threading.Thread(target=self._tr_check_worker, daemon=True).start()

    def _tr_check_worker(self):
        self._queue.put(("tr_ready", self._scan_gen,
                         translator_available()))

    def _on_tr_ready(self, ok):
        if not ok:
            self.translate_var.set(False)
            self.status_var.set("Translation unavailable.")
            messagebox.showinfo(
                "Translation unavailable",
                "Local translation needs the 'argostranslate' package "
                "and its ja→en model.\n\nInstall with:\n"
                "  .venv/bin/pip install argostranslate\n"
                "then run the app with .venv/bin/python.")
            return
        self.status_var.set("Translation ready.")
        for e in self.entries:
            self._request_translation(e)
        self._render_all_meta()

    def _request_translation(self, e):
        meta = e.get("meta") or {}
        title = meta.get("title")
        tags = clean_tags(meta.get("tags"))
        need_title = bool(title and has_japanese(title)
                          and not meta.get("title_en"))
        need_tags = bool(tags and not meta.get("tags_en"))
        if not (need_title or need_tags):
            return
        key = e["code"] or str(e["path"])
        if key in self._tr_pending:
            return
        self._tr_pending.add(key)
        if self._tr_thread is None or not self._tr_thread.is_alive():
            self._tr_thread = threading.Thread(target=self._tr_worker,
                                               daemon=True)
            self._tr_thread.start()
        self._tr_queue.put((self._scan_gen, key, e["path"],
                            title if need_title else None,
                            tags if need_tags else None))

    def _tr_worker(self):
        while True:
            try:
                gen, key, path, title, tags = self._tr_queue.get(timeout=5)
            except queue.Empty:
                return  # idle; thread exits, restarted on next request
            text = translate_text(title) if title else None
            tags_en = None
            if tags:
                tags_en = [translate_text(t) or t for t in tags]
            self._tr_pending.discard(key)
            if text or tags_en:
                self._queue.put(("translated", gen, path, text, tags_en))

    def _render_all_meta(self):
        for e in self.filtered:
            self._render_meta(e)

    def _rerender_tags(self):
        self._render_all_meta()

    # ---------- queue / UI updates ----------
    def _drain_queue(self):
        n = 0
        try:
            for _ in range(40):
                msg = self._queue.get_nowait()
                n += 1
                if msg[1] != self._scan_gen:
                    continue  # stale scan
                kind = msg[0]
                if kind == "scanned":
                    _, _, vids = msg
                    self._stop_video_preview()
                    for w in self.grid_frame.winfo_children():
                        w.destroy()
                    self._cols = 0
                    self.entries = [
                        {"code": c, "path": p, "parts": parts,
                         "img": None, "meta": None,
                         "photo": None, "tile": None}
                        for c, p, parts in vids
                    ]
                    self._by_path = {e["path"]: e for e in self.entries}
                    self._show_loading()
                    self._apply_filter()
                    self.status_var.set(
                        f"Found {len(vids)} videos — fetching covers…")
                    self._dl_rates.clear()
                    self._dl_latest.clear()
                    self._dl_current = None
                    self.speed_var.set("")
                elif kind == "cover":
                    _, _, code, path, meta, img = msg
                    entry = self._by_path.get(path)
                    if entry:
                        entry["img"], entry["meta"] = img, meta
                        self._hide_dl_progress(entry)
                        self._update_tile(path)
                        self._loading_cover(code, img)
                        if self._loading is not None and img:
                            self._prerender_photo(entry)
                        if self.translate_var.get():
                            self._request_translation(entry)
                    if self.filter_var.get().strip():
                        self._apply_filter()  # meta may affect matching
                elif kind == "photo_ready":
                    _, _, path, rgba, zoom = msg
                    e = self._by_path.get(path)
                    if (e is not None and zoom == self.zoom
                            and e.get("photo_src") != "img"):
                        try:
                            e["photo"] = ImageTk.PhotoImage(rgba)
                            e["photo_zoom"] = zoom
                            e["photo_src"] = "img"
                            if e.get("tile") is not None:
                                e["tile"].itemconfigure(
                                    e["cover_item"], image=e["photo"])
                        except tk.TclError:
                            pass
                elif kind == "flow_ready":
                    self._flow_add(msg[2], msg[3])
                elif kind == "stage":
                    _, _, code, text, url = msg
                    if self._loading is not None:
                        self._loading["stage"].configure(
                            text=f"{code} — {text}")
                        if url:
                            self._loading["url"].configure(
                                text=url if len(url) <= 95
                                else url[:92] + "…")
                elif kind == "dl":
                    _, _, code, done_b, total_b, rate = msg
                    for e in self.entries:
                        if e["code"] == code and e.get("tile") is not None:
                            self._show_dl_progress(e, done_b, total_b)
                    now = time.time()
                    self._dl_latest[code] = done_b
                    self._dl_current = (code, done_b, total_b)
                    if rate > 0:
                        self._dl_rates[code] = (rate, now)
                    total_rate = sum(r for r, ts in self._dl_rates.values()
                                     if now - ts < 2.5)
                    speed = ""
                    if total_rate > 0:
                        speed = (f"{total_rate / 1e6:.1f} MB/s"
                                 if total_rate >= 1e6
                                 else f"{total_rate / 1e3:.0f} KB/s")
                    self.speed_var.set(speed)
                elif kind == "translated":
                    _, _, path, text, tags_en = msg
                    e = self._by_path.get(path)
                    if e is not None:
                        if e["meta"] is None:
                            e["meta"] = {}
                        if text:
                            e["meta"]["title_en"] = text
                        if tags_en:
                            e["meta"]["tags_en"] = tags_en
                        if e["code"]:
                            save_cached_meta(e["code"], e["meta"])
                    self._update_tile(path)
                elif kind == "progress":
                    _, _, done, total, last = msg
                    if total == 0:
                        self.progress.pack_forget()
                        self.status_var.set(
                            "No JAV codes found in this folder.")
                    elif done < total:
                        self.progress.configure(maximum=total, value=done)
                        if not self.progress.winfo_ismapped():
                            self.progress.pack(side=tk.RIGHT, padx=10)
                        self.status_var.set(
                            f"Fetching covers… {done}/{total}  (last: {last})")
                    else:
                        self.progress.pack_forget()
                    if self._loading is not None:
                        self._loading["bar"].configure(maximum=max(total, 1),
                                                       value=done)
                elif kind == "tr_ready":
                    self._on_tr_ready(msg[2])
                elif kind == "qb":
                    self._apply_qb(msg[2])
                elif kind == "preview_ready":
                    w = getattr(self, "_preview_widgets", None)
                    entry = self._preview_entry
                    if w is not None and entry is not None:
                        cv, win, _holder = w
                        try:
                            cv.itemconfigure(
                                win, width=self.card_w - 2,
                                height=self.card_img_h - 1)
                            cv.coords(win, 1, 1)
                            cv.tag_raise(win)
                            for item in entry.get("qb_items", []):
                                cv.tag_raise(item)
                            if entry.get("spin") is not None:
                                cv.tag_raise(entry["spin"])
                        except tk.TclError:
                            pass
                elif kind == "done_refetch":
                    self.status_var.set(
                        f"Tag re-fetch from {self._source_snapshot} done.")
                elif kind == "done":
                    have = sum(1 for e in self.entries if e["img"])
                    self.status_var.set(
                        f"{msg[2]} videos, {have} covers — "
                        f"double-click a thumbnail to play in mpv.")
                    self.speed_var.set("")
                    self._hide_loading()
        except queue.Empty:
            pass
        self.after(15 if n >= 40 else 100, self._drain_queue)

    # ---------- grid ----------
    def _matches(self, e, f):
        if not f:
            return True
        if f in (e["code"] or "").lower() or f in e["path"].name.lower():
            return True
        meta = e.get("meta") or {}
        if f in (meta.get("title") or "").lower():
            return True
        if f in (meta.get("title_en") or "").lower():
            return True
        return any(f in t.lower() for t in meta.get("tags") or [])

    def _debounced_filter(self):
        if self._filter_job is not None:
            self.after_cancel(self._filter_job)
        self._filter_job = self.after(200, self._apply_filter)

    def _apply_filter(self):
        self._filter_job = None
        f = self.filter_var.get().strip().lower()
        toks = {t.lower() for t in self.selected_tags}
        completed_only = self.completed_var.get()

        jav_only = self.jav_only_var.get()

        def keep(e):
            if jav_only and not e["code"]:
                return False
            if completed_only and e.get("qb") is not None:
                return False  # still downloading
            if toks:
                tags = {t.lower() for t in display_tags(self, e)}
                if not toks <= tags:
                    return False
            return self._matches(e, f)

        self.filtered = [e for e in self.entries if keep(e)]
        self._relayout()

    # ---------- tag picker ----------
    def _open_tag_picker(self):
        existing = getattr(self, "_tag_popup", None)
        if existing is not None:
            try:
                existing.destroy()
            except tk.TclError:
                pass
            self._tag_popup = None
            return
        tags = sorted({t for e in self.entries
                       for t in display_tags(self, e)},
                      key=str.lower)
        tw = tk.Toplevel(self)
        tw.wm_overrideredirect(True)
        self._tag_popup = tw
        outer = tk.Frame(tw, bg=BG_BAR, highlightthickness=1,
                         highlightbackground=ACCENT)
        outer.pack()
        head = tk.Frame(outer, bg=BG_BAR)
        head.pack(fill=tk.X)
        tk.Label(head, text="Filter by tags (all must match)", bg=BG_BAR,
                 fg=FG_DIM, font=("sans-serif", 9)).pack(side=tk.LEFT,
                                                         padx=10, pady=6)
        done = tk.Label(head, text="Done", bg=BG_BAR, fg=ACCENT,
                        cursor="hand2", font=("sans-serif", 9, "bold"))
        done.pack(side=tk.RIGHT, padx=10)
        done.bind("<Button-1>", lambda _e: self._open_tag_picker())
        clear = tk.Label(head, text="Clear", bg=BG_BAR, fg=FG_DIM,
                         cursor="hand2", font=("sans-serif", 9))
        clear.pack(side=tk.RIGHT)
        clear.bind("<Button-1>", lambda _e: self._clear_tags())

        cv = tk.Canvas(outer, bg=BG_BAR, highlightthickness=0,
                       width=240, height=min(420, 34 + 26 * max(len(tags), 1)))
        sb = ttk.Scrollbar(outer, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        inner = tk.Frame(cv, bg=BG_BAR)
        cv.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: cv.configure(
            scrollregion=cv.bbox("all")))
        def _pscroll(d):
            cv.yview_scroll(d, "units")

        for w in (cv, inner):
            w.bind("<Button-4>", lambda e: _pscroll(-2))
            w.bind("<Button-5>", lambda e: _pscroll(2))
        if not tags:
            tk.Label(inner, text="(no tags loaded yet)", bg=BG_BAR,
                     fg=FG_DIM).pack(anchor="w", padx=10, pady=6)
        tw._tag_vars = []
        for t in tags:
            var = tk.BooleanVar(value=t in self.selected_tags)
            tw._tag_vars.append(var)
            cb = tk.Checkbutton(inner, text=t, variable=var, bg=BG_BAR,
                                fg=FG, selectcolor="#22222e",
                                activebackground=BG_BAR,
                                activeforeground=FG, anchor="w",
                                highlightthickness=0,
                                command=lambda t=t, v=var:
                                self._toggle_tag(t, v.get()))
            cb.bind("<Button-4>", lambda e: _pscroll(-2))
            cb.bind("<Button-5>", lambda e: _pscroll(2))
            cb.pack(fill=tk.X, padx=10)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        cv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tw.wm_geometry(f"+{self.tags_btn.winfo_rootx()}"
                       f"+{self.tags_btn.winfo_rooty() + self.tags_btn.winfo_height() + 4}")

    def _toggle_tag(self, tag, on):
        if on:
            self.selected_tags.add(tag)
        else:
            self.selected_tags.discard(tag)
        self._update_tags_btn()
        self._apply_filter()

    def _clear_tags(self):
        self.selected_tags.clear()
        self._update_tags_btn()
        self._apply_filter()
        popup = getattr(self, "_tag_popup", None)
        if popup is not None:
            for var in getattr(popup, "_tag_vars", []):
                var.set(False)

    def _update_tags_btn(self):
        n = len(self.selected_tags)
        self.tags_btn.configure(
            text=f"Tags ({n}) ▾" if n else "Tags ▾")

    def _rebuild_grid(self):
        """Full rebuild — only when card sizes change (zoom)."""
        self._stop_video_preview()
        for e in self.entries:
            if e.get("tile") is not None:
                try:
                    e["tile"].destroy()
                except tk.TclError:
                    pass
                e["tile"] = None
        self._cols = 0
        self._relayout()

    def _on_canvas_configure(self, e):
        # keep the grid window exactly as wide as the visible canvas so
        # columns re-wrap instead of being clipped on the right
        self.canvas.itemconfigure(self._grid_win, width=e.width)
        self._relayout()

    # ---------- smooth scrolling ----------
    def set_zoom(self, z):
        z = min(2.0, max(0.5, round(z, 2)))
        if z == self.zoom:
            return
        self.zoom = z
        self._update_card_dims()
        self.zoom_label.configure(text=f"{int(z * 100)}%")
        self._placeholder = None
        self._tile_w = self.card_w + 22
        self._stop_video_preview()
        # debounce: wheel zooms arrive in bursts, rebuild only once
        if self._zoom_job is not None:
            self.after_cancel(self._zoom_job)
        self._zoom_job = self.after(180, self._apply_zoom)

    def _apply_zoom(self):
        self._zoom_job = None
        self._rebuild_grid()
        settings = load_settings()
        settings["zoom"] = self.zoom
        save_settings(settings)

    def _wheel_scroll(self, delta_px):
        region = self.canvas.bbox("all")
        if not region:
            return
        total = region[3] - region[1]
        if total <= 0:
            return
        first, last = self.canvas.yview()
        base = self._scroll_target if self._scroll_target is not None else first
        max_first = max(0.0, 1.0 - (last - first))
        self._scroll_target = min(max(base + delta_px / total, 0.0), max_first)
        if self._scroll_job is None:
            self._scroll_step()

    def _scroll_step(self):
        if self._scroll_target is None:
            self._scroll_job = None
            return
        first, _last = self.canvas.yview()
        diff = self._scroll_target - first
        if abs(diff) < 0.0005:
            self.canvas.yview_moveto(self._scroll_target)
            self._scroll_target = None
            self._scroll_job = None
            return
        self.canvas.yview_moveto(first + diff * 0.3)
        self._scroll_job = self.after(16, self._scroll_step)

    def _relayout(self):
        """Incremental layout: re-grid existing cards, build only new ones,
        hide filtered-out ones. Cheap enough to run per keystroke."""
        if self._building:
            return
        if self._loading is not None:
            # grid is hidden behind the loading screen — don't burn UI
            # time building cards now; build once when it closes
            self._relayout_pending = True
            return
        cols = max(1, self.canvas.winfo_width() // self._tile_w)
        self._building = True
        try:
            self._stop_video_preview()
            shown = set()
            to_build = []
            for i, e in enumerate(self.filtered):
                r, c = divmod(i, cols)
                if e.get("tile") is None:
                    to_build.append((e, r, c))
                else:
                    e["tile"].grid(row=r, column=c)
                shown.add(id(e))
            for e in self.entries:
                if e.get("tile") is not None and id(e) not in shown:
                    e["tile"].grid_forget()
            self._cols = cols
        finally:
            self._building = False
        # build new cards in chunks so big scans don't freeze the UI
        self._build_gen = getattr(self, "_build_gen", 0) + 1
        gen = self._build_gen

        def chunk(items):
            if gen != self._build_gen:
                return  # a newer layout superseded this one
            for e, r, c in items[:12]:
                if e.get("tile") is None:
                    self._build_tile(e, r, c)
            if len(items) > 12:
                self.after(1, lambda: chunk(items[12:]))

        chunk(to_build)

    def _build_tile(self, e, row, col):
        cv = tk.Canvas(self.grid_frame, width=self.card_w,
                       height=self.card_h,
                       bg=BG, highlightthickness=0, cursor="hand2")
        cv.grid(row=row, column=col, padx=10, pady=10, sticky="n")
        card = self._rounded_rect(cv, 1, 1, self.card_w - 1,
                                  self.card_h - 1, CARD_R,
                                  fill=BG_CARD, outline="#2a2a38")
        cover_item = cv.create_image(0, 0, anchor="nw")

        txt = tk.Frame(cv, bg=BG_CARD)
        code_text = e["code"] or e["path"].stem
        parts = e.get("parts") or []
        if len(parts) > 1:
            code_text += f"  ·{len(parts)} parts"
        if len(code_text) > 34:
            code_text = code_text[:33] + "…"
        code_label = tk.Label(txt, text=code_text, bg=BG_CARD, fg=FG,
                              font=("sans-serif", 11, "bold"), anchor="w")
        code_label.pack(fill=tk.X)
        title_label = tk.Label(txt, text="", bg=BG_CARD, fg=FG_DIM,
                               font=("sans-serif", 9), anchor="nw",
                               justify="left",
                               wraplength=self.card_w - 24)
        title_label.pack(fill=tk.X)
        tags_cv = tk.Canvas(txt, bg=BG_CARD, highlightthickness=0, bd=0,
                            height=0)
        tags_cv.pack(fill=tk.X)
        cv.create_window(self.card_w // 2, self.card_img_h + 8,
                         window=txt, anchor="n", width=self.card_w - 24)

        # circular download indicator (hidden until a cover downloads)
        spin_img = cv.create_image(self.card_w - 43, 9, anchor="nw",
                                   state="hidden")

        e.update(tile=cv, card=card, cover_item=cover_item,
                 txt_frame=txt, code_label=code_label,
                 title_label=title_label, card_h_px=None,
                 tags_cv=tags_cv, qb_items=[], spin=spin_img,
                 dl_last=0.0)

        for w in (cv, txt, code_label, title_label, tags_cv):
            w.bind("<Button-1>", lambda ev, e=e: self._schedule_detail(e))
            w.bind("<Double-Button-1>", lambda ev, p=e["path"]:
                   self._play_from_card(p))
            w.bind("<Button-3>", lambda ev, p=e["path"]: self.play(p))
            w.bind("<Enter>", lambda ev, e=e: self._hover(e, True))
            w.bind("<Leave>", lambda ev, e=e: self._hover(e, False))

        self._render_cover(e)
        self._render_meta(e)
        self._render_qb(e)
        self._toggle_details(e)
        self._fit_card(e)

    @staticmethod
    def _rr_points(x1, y1, x2, y2, r):
        return [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
                x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
                x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]

    def _rounded_rect(self, cv, x1, y1, x2, y2, r, **kw):
        return cv.create_polygon(self._rr_points(x1, y1, x2, y2, r),
                                 smooth=True, splinesteps=24, **kw)

    def _fit_card(self, e):
        """Schedule a card resize; coalesced so bursts of cover/meta
        updates cause a single geometry pass instead of one per card."""
        e["fit_pending"] = True
        if not self._fit_scheduled:
            self._fit_scheduled = True
            self.after_idle(self._fit_pending_cards)

    def _fit_pending_cards(self):
        self._fit_scheduled = False
        pending = [e for e in self.entries if e.pop("fit_pending", False)]
        if not pending:
            return
        try:
            self.grid_frame.update_idletasks()
        except tk.TclError:
            return
        for e in pending:
            cv = e.get("tile")
            if cv is None or "txt_frame" not in e:
                continue
            try:
                req = e["txt_frame"].winfo_reqheight()
                h = max(self.card_img_h + CARD_TEXT_H,
                        self.card_img_h + 14 + req + 10)
                if cv.winfo_height() == h or e.get("card_h_px") == h:
                    continue
                e["card_h_px"] = h
                cv.configure(height=h)
                cv.coords(e["card"],
                          *self._rr_points(1, 1, self.card_w - 1, h - 1,
                                           CARD_R))
            except tk.TclError:
                continue

    def _hover(self, e, on):
        cv = e.get("tile")
        if cv is None:
            return
        try:
            cv.itemconfigure(e["card"],
                             outline=ACCENT if on else "#2a2a38")
        except tk.TclError:
            pass
        if on:
            self.status_var.set(f"Double-click to play: {e['path'].name}")
            self._tip_job = self.after(
                500, lambda: self._start_video_preview(e))
        else:
            # ignore Leave events caused by the pointer moving onto a
            # child of this card (e.g. the embedded video preview)
            w = self.winfo_containing(self.winfo_pointerx(),
                                      self.winfo_pointery())
            while w is not None:
                if w is cv:
                    return
                w = getattr(w, "master", None)
            if self._tip_job is not None:
                self.after_cancel(self._tip_job)
                self._tip_job = None
            self._stop_video_preview()

    # ---------- hover preview (video embedded in the card) ----------
    def _start_video_preview(self, e):
        """Play the video muted inside the card's cover area via
        mpv --wid (no separate window), seeking to a new scene every
        few seconds over mpv's IPC socket."""
        if (getattr(self, "_preview_entry", None) is e
                and self._preview_proc is not None
                and self._preview_proc.poll() is None):
            return  # already previewing this card
        if e.get("qb") is not None:
            return  # still downloading — no preview
        self._stop_video_preview()
        cv = e.get("tile")
        if cv is None:
            return
        path = e["path"]
        if path.is_dir():
            vids = [p for p in path.rglob("*")
                    if p.suffix.lower() in VIDEO_EXTS]
            path = vids[0] if vids else None
        if path is None or not path.is_file():
            return
        try:
            if path.stat().st_size < 100_000:
                return
        except OSError:
            return
        holder = tk.Frame(cv, bg="black")
        # start as a tiny dot; expanded to full size once mpv reports
        # actual playback, so the cover stays visible during load
        win = cv.create_window(0, 0, anchor="nw", window=holder,
                               width=2, height=2)
        holder.update_idletasks()
        wid = holder.winfo_id()  # must be read on the main thread
        # the holder covers the card: forward hover/click events so the
        # preview stops when the pointer actually leaves the card
        holder.bind("<Leave>", lambda ev, e=e: self._hover(e, False))
        holder.bind("<Enter>", lambda ev, e=e: self._hover(e, True))
        holder.bind("<Double-Button-1>",
                    lambda ev, p=e["path"]: self.play(p))
        holder.bind("<Button-3>", lambda ev, p=e["path"]: self.play(p))
        self._preview_widgets = (cv, win, holder)
        self._preview_entry = e
        sock_path = f"/tmp/javthumbs-mpv-{os.getpid()}.sock"
        try:
            os.unlink(sock_path)
        except OSError:
            pass
        stop = threading.Event()
        self._preview_stop = stop
        gen = self._scan_gen

        def run():
            try:
                p = subprocess.Popen(
                    ["mpv", "--mute=yes", "--really-quiet",
                     "--no-input-default-bindings", "--no-osc",
                     "--loop=inf",
                     f"--input-ipc-server={sock_path}",
                     f"--wid={wid}",
                     "--start=4%", str(path)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except FileNotFoundError:
                return
            self._preview_proc = p
            # wait for the IPC socket to appear
            t0 = time.time()
            while (not os.path.exists(sock_path) and p.poll() is None
                   and time.time() - t0 < 5):
                time.sleep(0.05)
            positions = [25, 50, 75, 90, 4]
            i = 0
            import socket as sk

            def ipc(cmd):
                s = sk.socket(sk.AF_UNIX, sk.SOCK_STREAM)
                s.settimeout(1)
                s.connect(sock_path)
                s.sendall(json.dumps({"command": cmd}).encode() + b"\n")
                try:
                    return s.recv(4096)
                finally:
                    s.close()

            # wait until mpv reports a playback position (= first frame
            # rendered), then reveal the video over the cover
            t0 = time.time()
            while (p.poll() is None and not stop.is_set()
                   and time.time() - t0 < 8):
                try:
                    reply = ipc(["get_property", "time-pos"])
                    if b'"error":"success"' in reply \
                            and b'"data":null' not in reply:
                        self._queue.put(("preview_ready", gen, None))
                        break
                except OSError:
                    pass
                time.sleep(0.15)

            while p.poll() is None and not stop.wait(3.0):
                try:
                    ipc(["seek", positions[i % len(positions)],
                         "absolute-percent"])
                except OSError:
                    pass
                i += 1
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=2)
                except Exception:
                    pass
            try:
                os.unlink(sock_path)
            except OSError:
                pass

        threading.Thread(target=run, daemon=True).start()

    def _stop_video_preview(self):
        stop = getattr(self, "_preview_stop", None)
        if stop is not None:
            stop.set()
            self._preview_stop = None
        p = getattr(self, "_preview_proc", None)
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                pass
        self._preview_proc = None
        self._preview_entry = None
        w = getattr(self, "_preview_widgets", None)
        if w is not None:
            cv, win, holder = w
            try:
                cv.delete(win)
            except tk.TclError:
                pass
            try:
                holder.destroy()
            except tk.TclError:
                pass
            self._preview_widgets = None

    def _filter_by_tags(self, e):
        tags = display_tags(self, e)
        if tags:
            self.selected_tags = set(tags)
            self._update_tags_btn()
            self._apply_filter()

    def _toggle_details(self, entry=None):
        show = self.details_var.get()
        entries = [entry] if entry else self.filtered
        for e in entries:
            if e.get("title_label") is None:
                continue
            if show:
                e["title_label"].pack(fill=tk.X, after=e["code_label"])
                e["tags_cv"].pack(fill=tk.X, after=e["title_label"])
            else:
                e["title_label"].pack_forget()
                e["tags_cv"].pack_forget()
            self._fit_card(e)

    def _show_dl_progress(self, e, done, total):
        cv = e.get("tile")
        if cv is None or "spin" not in e:
            return
        now = time.time()
        if now - e.get("dl_last", 0.0) < 0.1:  # throttle chunk spam
            return
        e["dl_last"] = now
        frac = done / total if total else 0
        try:
            cv.itemconfigure(e["spin"], image=_ring_photo(frac),
                             state="normal")
            cv.tag_raise(e["spin"])
        except tk.TclError:
            pass

    def _hide_dl_progress(self, e):
        cv = e.get("tile")
        if cv is None or "spin" not in e:
            return
        try:
            cv.itemconfigure(e["spin"], state="hidden")
        except tk.TclError:
            pass

    def _draw_chips(self, cv, tags, max_w, on_click=None):
        cv.delete("all")
        if not tags:
            cv.configure(height=0)
            return
        f = self._chip_font
        chip_h, gap = 18, 5
        x = y = 0
        for t in tags:
            w = f.measure(t) + 16
            if x + w > max_w and x > 0:
                x = 0
                y += chip_h + gap
            chip_tag = f"chip_{x}_{y}"
            rect = self._rounded_rect(cv, x, y, x + w, y + chip_h, 9,
                                      fill="#262640", outline="",
                                      tags=chip_tag)
            cv.create_text(x + w / 2, y + chip_h / 2, text=t,
                           fill=ACCENT, font=f, tags=chip_tag)
            if on_click:
                cv.tag_bind(chip_tag, "<Button-1>",
                            lambda ev, t=t: on_click(t))
            cv.tag_bind(chip_tag, "<Enter>",
                        lambda ev, r=rect: cv.itemconfigure(
                            r, fill="#3a3a5c"))
            cv.tag_bind(chip_tag, "<Leave>",
                        lambda ev, r=rect: cv.itemconfigure(
                            r, fill="#262640"))
            x += w + gap
        cv.configure(height=y + chip_h)

    def _layout_chips(self, e):
        cv = e.get("tags_cv")
        if cv is None:
            return
        self._draw_chips(cv, display_tags(self, e), self.card_w - 24,
                         self._filter_single_tag)

    def _filter_single_tag(self, tag):
        self.selected_tags = {tag}
        self._update_tags_btn()
        self._apply_filter()

    def _render_meta(self, e):
        if e.get("title_label") is None:
            return
        meta = e.get("meta") or {}
        title = meta.get("title") or ""
        if self.translate_var.get() and meta.get("title_en"):
            title = meta["title_en"]
        e["title_label"].configure(text=title)
        self._layout_chips(e)
        self._fit_card(e)

    @staticmethod
    def _round_top_corners(img):
        """Round only the top corners (image sits flush at the card top)."""
        out = img.convert("RGBA")
        out.putalpha(_rounded_mask(img.width, img.height, CARD_R))
        return out

    def _placeholder_photo(self):
        if self._placeholder is None:
            img = Image.new("RGB", (self.card_w, self.card_img_h),
                            (32, 32, 42))
            d = ImageDraw.Draw(img)
            d.text((self.card_w // 2, self.card_img_h // 2), "no cover",
                   fill=(110, 110, 130), anchor="mm")
            self._placeholder = ImageTk.PhotoImage(
                self._round_top_corners(img))
        return self._placeholder

    def _render_cover(self, e):
        if e.get("tile") is None or "cover_item" not in e:
            return
        photo = None
        if (e.get("photo") is not None and e.get("photo_zoom") == self.zoom
                and e.get("photo_src") == "img"):
            photo = e["photo"]  # reuse: avoids re-decoding every JPEG
        elif e["img"]:
            try:
                img = Image.open(io.BytesIO(e["img"]))
                img.draft("RGB", (self.card_w * 2, self.card_img_h * 2))
                img = img.convert("RGB")
                img.thumbnail((self.card_w, self.card_img_h))
                frame = Image.new("RGB", (self.card_w, self.card_img_h),
                                  (31, 31, 40))
                frame.paste(img, ((self.card_w - img.width) // 2,
                                  (self.card_img_h - img.height) // 2))
                photo = ImageTk.PhotoImage(self._round_top_corners(frame))
                e["photo_src"] = "img"
            except Exception:
                photo = None
        if photo is None:
            photo = self._placeholder_photo()
            e["photo_src"] = "placeholder"
        e["photo"] = photo
        e["photo_zoom"] = self.zoom
        try:
            e["tile"].itemconfigure(e["cover_item"], image=photo)
        except tk.TclError:
            pass

    def _update_tile(self, path):
        e = self._by_path.get(path)
        if e is not None and e.get("tile") is not None:
            self._render_cover(e)
            self._render_meta(e)

    # ---------- detail modal ----------
    def _schedule_detail(self, e):
        self._cancel_detail_job()
        self._detail_job = self.after(260, lambda: self._open_detail(e))

    def _cancel_detail_job(self):
        if self._detail_job is not None:
            try:
                self.after_cancel(self._detail_job)
            except tk.TclError:
                pass
            self._detail_job = None

    def _play_from_card(self, path):
        self._cancel_detail_job()
        self.play(path)

    def _close_detail(self):
        if self._detail is not None:
            try:
                self._detail.destroy()
            except tk.TclError:
                pass
            self._detail = None

    @staticmethod
    def _fmt_size(n):
        if n >= 1e9:
            return f"{n / 1e9:.2f} GB"
        if n >= 1e6:
            return f"{n / 1e6:.1f} MB"
        return f"{n / 1e3:.0f} KB"

    def _open_detail(self, e):
        self._detail_job = None
        self._close_detail()
        self._stop_video_preview()
        ov = tk.Frame(self, bg="#050508")
        ov.place(x=0, y=0, relwidth=1, relheight=1)
        self._detail = ov

        # darkened snapshot of the window behind the modal
        bg_label = tk.Label(ov, bg="#050508", bd=0)
        bg_label.place(x=0, y=0, relwidth=1, relheight=1)
        try:
            from PIL import ImageGrab, ImageEnhance
            x0, y0 = self.winfo_rootx(), self.winfo_rooty()
            shot = ImageGrab.grab(bbox=(x0, y0, x0 + self.winfo_width(),
                                        y0 + self.winfo_height()))
            shot = ImageEnhance.Brightness(shot).enhance(0.22)
            photo = ImageTk.PhotoImage(shot)
            ov._bg_ref = photo
            bg_label.configure(image=photo)
        except Exception:
            pass
        bg_label.bind("<Button-1>", lambda ev: self._close_detail())

        card = tk.Frame(ov, bg=BG_CARD, highlightthickness=1,
                        highlightbackground=ACCENT)
        card.place(relx=0.5, rely=0.5, anchor="center")

        # huge cover
        cover_holder = tk.Frame(card, bg=BG_CARD)
        cover_holder.pack(side=tk.LEFT, padx=16, pady=16)
        if e.get("img"):
            try:
                im = Image.open(io.BytesIO(e["img"])).convert("RGB")
                im.thumbnail((460, 640))
                photo = ImageTk.PhotoImage(im)
                ov._cover_ref = photo
                tk.Label(cover_holder, image=photo, bg=BG_CARD,
                         bd=0).pack()
            except Exception:
                pass
        else:
            tk.Label(cover_holder, text="no cover", bg="#20202a", fg=FG_DIM,
                     width=40, height=18).pack()

        info = tk.Frame(card, bg=BG_CARD)
        info.pack(side=tk.LEFT, fill=tk.BOTH, expand=True,
                  padx=(0, 16), pady=16)
        meta = e.get("meta") or {}
        tk.Label(info, text=e["code"] or e["path"].stem, bg=BG_CARD, fg=FG,
                 font=("sans-serif", 16, "bold"), anchor="w"
                 ).pack(fill=tk.X)
        title = meta.get("title") or ""
        if title:
            tk.Label(info, text=title, bg=BG_CARD, fg=FG_DIM,
                     font=("sans-serif", 10), wraplength=400,
                     justify="left", anchor="nw").pack(fill=tk.X, pady=(6, 0))
        en = meta.get("title_en")
        if en:
            tk.Label(info, text=en, bg=BG_CARD, fg=FG,
                     font=("sans-serif", 10, "italic"), wraplength=400,
                     justify="left", anchor="nw").pack(fill=tk.X, pady=(4, 0))

        chips_cv = tk.Canvas(info, bg=BG_CARD, highlightthickness=0, bd=0)
        chips_cv.pack(fill=tk.X, pady=(10, 0))

        def chip_filter(t):
            self._close_detail()
            self._filter_single_tag(t)

        self._draw_chips(chips_cv, display_tags(self, e), 400, chip_filter)

        # file info
        rows = []
        if meta.get("actresses"):
            rows.append(("Cast", ", ".join(meta["actresses"])))
        if meta.get("date"):
            rows.append(("Released", meta["date"]))
        if meta.get("runtime"):
            rows.append(("Runtime", f"{meta['runtime']} min"))
        if meta.get("maker"):
            rows.append(("Maker", meta["maker"]))
        parts = e.get("parts") or [e["path"]]
        try:
            size = sum(p.stat().st_size for p in parts if p.is_file())
        except OSError:
            size = 0
        rows.append(("Path", str(e["path"])))
        if size:
            rows.append(("Size", self._fmt_size(size)))
        if len(parts) > 1:
            rows.append(("Parts", str(len(parts))))
        if e.get("qb") is not None:
            rows.append(("Download", f"{e['qb'] * 100:.0f}%"))
        if e.get("ghost"):
            rows.append(("Status", "not in scanned folder (torrent)"))
        for k, v in rows:
            row = tk.Frame(info, bg=BG_CARD)
            row.pack(fill=tk.X, pady=(6, 0))
            tk.Label(row, text=k, bg=BG_CARD, fg=FG_DIM, width=9,
                     font=("sans-serif", 9), anchor="nw").pack(side=tk.LEFT)
            tk.Label(row, text=v, bg=BG_CARD, fg=FG,
                     font=("sans-serif", 9), wraplength=330,
                     justify="left", anchor="nw").pack(side=tk.LEFT,
                                                       fill=tk.X)

        btns = tk.Frame(info, bg=BG_CARD)
        btns.pack(fill=tk.X, pady=(14, 0))
        play_b = self._flat_button(btns, "▶  Play",
                                   lambda p=e["path"]: (self._close_detail(),
                                                        self.play(p)))
        play_b.pack(side=tk.LEFT)
        open_b = self._flat_button(btns, "Open Folder",
                                   lambda p=e["path"]: subprocess.Popen(
                                       ["xdg-open", str(p.parent)],
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL))
        open_b.pack(side=tk.LEFT, padx=8)
        close_b = self._flat_button(btns, "✕  Close", self._close_detail)
        close_b.pack(side=tk.LEFT)

        ov.configure(takefocus=1)
        ov.focus_set()
        ov.bind("<Escape>", lambda ev: self._close_detail())

    # ---------- playback ----------
    def play(self, path: Path):
        if path.is_dir():  # ghost card for a folder torrent
            vids = [p for p in path.rglob("*")
                    if p.suffix.lower() in VIDEO_EXTS
                    or p.suffix.lower() == ".!qb"]
            if not vids:
                self.status_var.set(f"Nothing playable in {path.name} yet")
                return
            path = vids[0]
        e = next((x for x in self.entries if x["path"] == path), None)
        parts = [p for p in (e or {}).get("parts", [path])
                 if p.suffix.lower() != ".!qb" or p.exists()]
        if not parts:
            parts = [path]
        if len(parts) > 1:
            self.status_var.set(
                f"Playing: {path.name} (+{len(parts) - 1} more part(s))")
        else:
            self.status_var.set(f"Playing: {path.name}")
        try:
            subprocess.Popen(["mpv", *[str(p) for p in parts]],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            messagebox.showerror(
                "mpv not found",
                "Could not find mpv. Please install it and try again.")


if __name__ == "__main__":
    app = JavThumbsApp()
    app.mainloop()
