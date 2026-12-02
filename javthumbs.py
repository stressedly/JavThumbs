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
from tkinter import ttk, filedialog, messagebox

import requests
from PIL import Image, ImageDraw, ImageTk

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".flv",
              ".mpg", ".mpeg"}

CODE_RE = re.compile(r"\b([A-Za-z]{2,6})[-_ ]?(\d{2,5})\b")
DOMAIN_PREFIX_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)+(?:com|net|cc|tv|xyz|me|io|vip|top|co|info)@", re.I)
DOMAIN_RE = re.compile(
    r"(?:[a-z0-9-]+\.)+(?:com|net|cc|tv|xyz|me|io|vip|top|co|info)\b", re.I)
CJK_RE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")

CACHE_DIR = Path(__file__).resolve().parent / "cache"
META_DIR = CACHE_DIR / "meta"
THUMB_W, THUMB_H = 300, 200

# palette
BG = "#141419"
BG_CARD = "#1f1f28"
BG_CARD_HOVER = "#2c2c3c"
BG_BAR = "#0e0e12"
FG = "#e6e6ee"
FG_DIM = "#9a9aac"
ACCENT = "#7aa2f7"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
                  "Gecko/20100101 Firefox/128.0",
    "Accept-Language": "en-US,en;q=0.9",
}

PLACEHOLDER = None  # built lazily once Tk exists


# ---------------------------------------------------------------- filenames

def extract_code(filename: str):
    """Pull a JAV code like BDSR483 or SSIS-001 out of a filename.

    Strips site-watermark prefixes such as "hhd800.com@" and ignores
    domain names (e.g. "996gg.cc") embedded in ad filenames.
    """
    stem = Path(filename).stem
    stem = DOMAIN_PREFIX_RE.sub("", stem)
    stem = DOMAIN_RE.sub(" ", stem)
    m = CODE_RE.search(stem)
    if not m:
        return None
    return f"{m.group(1).upper()}-{m.group(2)}"


def is_ad(filename: str) -> bool:
    """Heuristic: CJK-heavy filenames with no JAV code are spam ads."""
    stem = Path(filename).stem
    return bool(CJK_RE.search(stem)) and extract_code(filename) is None


def scan_folder(root: Path):
    """Return list of (code_or_None, video_path) for every video under root."""
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if Path(name).suffix.lower() in VIDEO_EXTS and not is_ad(name):
                found.append((extract_code(name), Path(dirpath) / name))
    found.sort(key=lambda t: (t[0] is None, t[0] or "", t[1].name.lower()))
    return found


# ------------------------------------------------------------------- network

_javdb_lock = threading.Lock()
_javdb_blocked_until = 0.0  # epoch; javdb rate-limits aggressively (403)


def _note_javdb_blocked():
    global _javdb_blocked_until
    with _javdb_lock:
        _javdb_blocked_until = time.time() + 300


def _javdb_blocked() -> bool:
    with _javdb_lock:
        return time.time() < _javdb_blocked_until


def _get(url, extra_headers=None, **kw):
    headers = {**HEADERS, **(extra_headers or {})}
    return requests.get(url, headers=headers, timeout=(5, 20), **kw)


def _get_cover_image(url: str, progress=None) -> bytes | None:
    """Download a cover, reporting (bytes_done, bytes_total) via progress."""
    try:
        r = _get(url, extra_headers={"Referer": "https://javdb.com/"},
                 stream=True)
        if r.status_code != 200:
            return None
        total = int(r.headers.get("Content-Length") or 0)
        chunks, done = [], 0
        for chunk in r.iter_content(16384):
            chunks.append(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
        data = b"".join(chunks)
        return data or None
    except Exception:
        return None


def _search_direct(code):
    """Return (movie_url, cover_url) from javdb search HTML, or None."""
    if _javdb_blocked():
        return None
    try:
        r = _get("https://javdb.com/search", params={"q": code, "f": "all"})
    except Exception:
        return None
    if r.status_code == 403:
        _note_javdb_blocked()
        return None
    if r.status_code != 200:
        return None
    m = re.search(r'<div class="item">.*?<a href="(/v/[^"]+)".*?'
                  r'<img[^>]+src="([^"]+)"', r.text, re.S)
    if not m:
        return None
    return "https://javdb.com" + m.group(1), m.group(2)


def _search_proxy(code):
    """Same as _search_direct but through the r.jina.ai reader proxy.

    Used when javdb itself has rate-limited us; cover images live on
    jdbstatic.com which is not rate-limited.
    """
    try:
        r = requests.get(
            f"https://r.jina.ai/https://javdb.com/search?q={code}&f=all",
            timeout=(5, 40))
    except Exception:
        return None
    if r.status_code != 200:
        return None
    mv = re.search(r"\((https://javdb\.com/v/[^)\s]+)", r.text)
    cv = re.search(r"https://c\d\.jdbstatic\.com/covers/[^\s\)\"']+", r.text)
    if not mv and not cv:
        return None
    return (mv.group(1) if mv else None, cv.group(0) if cv else None)


def _meta_from_markdown(text, code):
    """Parse title/tags out of a proxied javdb movie page (markdown)."""
    title = None
    m = re.search(r"^## \*\*([^*]+)\*\*\*\*(.+?)\*\*\s*$", text, re.M)
    if m:
        title = m.group(2).strip()
    tags = re.findall(r"\[([^\]]+)\]\(https://javdb\.com/tags[^)]*\)", text)
    tags = [t for t in tags if t.lower() not in ("tags", "censored",
                                                 "uncensored", "western",
                                                 "fc2", "anime")]
    if not title and not tags:
        return None
    return {"title": title, "tags": tags}


def _meta_direct(movie_url):
    if _javdb_blocked():
        return None
    try:
        r = _get(movie_url)
    except Exception:
        return None
    if r.status_code == 403:
        _note_javdb_blocked()
        return None
    if r.status_code != 200:
        return None
    title = None
    m = re.search(r'<h2 class="title[^"]*">(.*?)</h2>', r.text, re.S)
    if m:
        t = re.sub(r"<[^>]+>", " ", m.group(1))
        t = re.sub(r"\s+", " ", t).strip()
        t = re.sub(r"^[A-Za-z]{2,6}[-_]?\d{2,5}\s*", "", t)
        title = t or None
    tags = re.findall(r'href="/tags[^"]*"[^>]*>([^<]+)</a>', r.text)
    if not title and not tags:
        return None
    return {"title": title, "tags": tags}


def _meta_proxy(movie_url):
    try:
        r = requests.get(f"https://r.jina.ai/{movie_url}", timeout=(5, 40))
    except Exception:
        return None
    if r.status_code != 200:
        return None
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


def fetch_all(code: str, progress=None):
    """Fetch (meta_dict_or_None, cover_bytes_or_None) for a JAV code."""
    movie_url = cover_url = None
    meta = img = None
    for attempt in range(2):
        search = _search_direct(code) or _search_proxy(code)
        if search:
            movie_url, cover_url = search
            break
        time.sleep(2)
    if cover_url:
        img = _get_cover_image(cover_url, progress)
    if movie_url:
        meta = _meta_direct(movie_url) or _meta_proxy(movie_url)
    if img is None:
        img = _fetch_javbus_cover(code)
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
        self._thumb_refs = []
        self._queue = queue.Queue()
        self._scan_gen = 0
        self._cols = 0

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        META_DIR.mkdir(parents=True, exist_ok=True)

        self._build_style()
        self._build_ui()
        self.after(100, self._drain_queue)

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
        self.filter_var.trace_add("write", lambda *_: self._apply_filter())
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
        tk.Label(top, textvariable=self.path_var, bg=BG, fg=FG_DIM,
                 font=("sans-serif", 9)).pack(side=tk.RIGHT, padx=14)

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
        # Button-4/5 covers X11 (wheel, touchpad)
        self.canvas.bind_all("<MouseWheel>", lambda e: self.canvas.yview_scroll(
            -1 if e.delta > 0 else 1, "units"))
        self.canvas.bind_all("<Button-4>",
                             lambda e: self.canvas.yview_scroll(-3, "units"))
        self.canvas.bind_all("<Button-5>",
                             lambda e: self.canvas.yview_scroll(3, "units"))
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        self._tile_w = THUMB_W + 60  # refined after the first tile is built

        # status bar with progress
        bar = tk.Frame(self, bg=BG_BAR)
        bar.pack(fill=tk.X, side=tk.BOTTOM)
        self.status_var = tk.StringVar(value="Select a folder to begin")
        tk.Label(bar, textvariable=self.status_var, bg=BG_BAR, fg="#8fd48f",
                 anchor="w", font=("sans-serif", 9),
                 padx=10, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress = ttk.Progressbar(bar, length=220, mode="determinate")
        # packed only while fetching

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
        coded = [(c, p) for c, p in vids if c]
        total = len(coded)
        self._queue.put(("progress", gen, 0, total, ""))

        def job(code):
            meta = load_cached_meta(code)
            img = load_cached_cover(code)
            cached = meta is not None and img is not None
            if not cached:
                def cb(done_bytes, total_bytes):
                    self._queue.put(("dl", gen, code, done_bytes, total_bytes))
                new_meta, new_img = fetch_all(code, cb)
                if new_meta and meta is None:
                    meta = new_meta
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
        if not title or meta.get("title_en") or not has_japanese(title):
            return
        key = e["code"] or str(e["path"])
        if key in self._tr_pending:
            return
        self._tr_pending.add(key)
        if self._tr_thread is None or not self._tr_thread.is_alive():
            self._tr_thread = threading.Thread(target=self._tr_worker,
                                               daemon=True)
            self._tr_thread.start()
        self._tr_queue.put((self._scan_gen, key, e["path"], title))

    def _tr_worker(self):
        while True:
            try:
                gen, key, path, title = self._tr_queue.get(timeout=5)
            except queue.Empty:
                return  # idle; thread exits, restarted on next request
            text = translate_text(title)
            self._tr_pending.discard(key)
            if text:
                self._queue.put(("translated", gen, path, text))

    def _render_all_meta(self):
        for e in self.filtered:
            self._render_meta(e)

    # ---------- queue / UI updates ----------
    def _drain_queue(self):
        try:
            while True:
                msg = self._queue.get_nowait()
                if msg[1] != self._scan_gen:
                    continue  # stale scan
                kind = msg[0]
                if kind == "scanned":
                    _, _, vids = msg
                    self.entries = [
                        {"code": c, "path": p, "img": None, "meta": None,
                         "photo": None, "tile": None}
                        for c, p in vids
                    ]
                    self._apply_filter()
                    self.status_var.set(
                        f"Found {len(vids)} videos — fetching covers…")
                elif kind == "cover":
                    _, _, code, path, meta, img = msg
                    entry = next((e for e in self.entries
                                  if e["path"] == path), None)
                    if entry:
                        entry["img"], entry["meta"] = img, meta
                        self._hide_dl_progress(entry)
                        self._update_tile(path)
                        if self.translate_var.get():
                            self._request_translation(entry)
                    if self.filter_var.get().strip():
                        self._apply_filter()  # meta may affect matching
                elif kind == "dl":
                    _, _, code, done_b, total_b = msg
                    for e in self.entries:
                        if e["code"] == code and e.get("tile") is not None:
                            self._show_dl_progress(e, done_b, total_b)
                elif kind == "translated":
                    _, _, path, text = msg
                    for e in self.entries:
                        if e["path"] == path:
                            if e["meta"] is None:
                                e["meta"] = {}
                            e["meta"]["title_en"] = text
                            if e["code"]:
                                save_cached_meta(e["code"], e["meta"])
                            break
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
                elif kind == "tr_ready":
                    self._on_tr_ready(msg[2])
                elif kind == "done":
                    have = sum(1 for e in self.entries if e["img"])
                    self.status_var.set(
                        f"{msg[2]} videos, {have} covers — "
                        f"double-click a thumbnail to play in mpv.")
        except queue.Empty:
            pass
        self.after(100, self._drain_queue)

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

    def _apply_filter(self):
        f = self.filter_var.get().strip().lower()
        self.filtered = [e for e in self.entries if self._matches(e, f)]
        self._rebuild_grid()

    def _rebuild_grid(self):
        for w in self.grid_frame.winfo_children():
            w.destroy()
        self._thumb_refs.clear()
        for e in self.filtered:
            e["tile"] = None
        self._cols = 0
        self._relayout()

    def _on_canvas_configure(self, e):
        # keep the grid window exactly as wide as the visible canvas so
        # columns re-wrap instead of being clipped on the right
        self.canvas.itemconfigure(self._grid_win, width=e.width)
        self._relayout()

    def _relayout(self):
        if not self.filtered:
            return
        cols = max(1, self.canvas.winfo_width() // self._tile_w)
        if cols == self._cols and all(e["tile"] is not None
                                      for e in self.filtered):
            return
        for w in self.grid_frame.winfo_children():
            w.destroy()
        self._thumb_refs.clear()
        for e in self.filtered:
            e["tile"] = None
        self._cols = cols
        for i, e in enumerate(self.filtered):
            r, c = divmod(i, cols)
            self._build_tile(e, r, c)
        # measure the real tile width once so future wraps are exact
        first = self.filtered[0]["tile"]
        if first is not None:
            self.grid_frame.update_idletasks()
            actual = first.winfo_reqwidth() + 22  # + padx
            if actual > 0 and actual != self._tile_w:
                self._tile_w = actual

    def _build_tile(self, e, row, col):
        tile = tk.Frame(self.grid_frame, bg=BG_CARD,
                        highlightthickness=1,
                        highlightbackground="#2a2a38",
                        highlightcolor=ACCENT)
        tile.grid(row=row, column=col, padx=10, pady=10, sticky="n")
        pad = tk.Frame(tile, bg=BG_CARD)
        pad.pack(padx=10, pady=10)

        img_label = tk.Label(pad, bg=BG_CARD, cursor="hand2")
        img_label.pack()

        code_text = e["code"] or e["path"].stem
        code_label = tk.Label(pad, text=code_text, bg=BG_CARD, fg=FG,
                              font=("sans-serif", 11, "bold"), anchor="w")
        code_label.pack(fill=tk.X, pady=(8, 0))

        title_label = tk.Label(pad, text="", bg=BG_CARD, fg=FG_DIM,
                               font=("sans-serif", 9), anchor="nw",
                               justify="left", wraplength=THUMB_W,
                               height=2)
        tags_label = tk.Label(pad, text="", bg=BG_CARD, fg=ACCENT,
                              font=("sans-serif", 8), anchor="w",
                              justify="left", wraplength=THUMB_W)

        prog_frame = tk.Frame(pad, bg=BG_CARD)
        prog_bar = tk.Canvas(prog_frame, height=4, bg="#33334a",
                             highlightthickness=0, width=THUMB_W)
        prog_bar.pack(fill=tk.X)
        prog_bar.create_rectangle(0, 0, 0, 4, fill=ACCENT, width=0,
                                  tags="fill")
        prog_label = tk.Label(prog_frame, text="", bg=BG_CARD, fg=FG_DIM,
                              font=("monospace", 8), anchor="e")
        prog_label.pack(fill=tk.X)

        widgets = [tile, pad, img_label, code_label, title_label, tags_label]
        e.update(tile=tile, img_label=img_label, code_label=code_label,
                 title_label=title_label, tags_label=tags_label,
                 prog_frame=prog_frame, prog_bar=prog_bar,
                 prog_label=prog_label)

        for w in widgets:
            w.bind("<Double-Button-1>", lambda ev, p=e["path"]: self.play(p))
            w.bind("<Button-3>", lambda ev, p=e["path"]: self.play(p))
            w.bind("<Enter>", lambda ev, e=e: self._hover(e, True))
            w.bind("<Leave>", lambda ev, e=e: self._hover(e, False))

        self._render_cover(e)
        self._render_meta(e)
        self._toggle_details(e)

    def _hover(self, e, on):
        bg = BG_CARD_HOVER if on else BG_CARD
        for w in (e["tile"], e["img_label"], e["code_label"],
                  e["title_label"], e["tags_label"], e["prog_frame"],
                  e["prog_label"]):
            try:
                w.configure(bg=bg)
            except tk.TclError:
                pass
        e["tile"].configure(highlightbackground=ACCENT if on else "#2a2a38")
        # the inner padding frame is the only Frame child of the tile
        for child in e["tile"].winfo_children():
            try:
                child.configure(bg=bg)
            except tk.TclError:
                pass
        if on:
            self.status_var.set(f"Double-click to play: {e['path'].name}")

    def _toggle_details(self, entry=None):
        show = self.details_var.get()
        entries = [entry] if entry else self.filtered
        for e in entries:
            if e.get("title_label") is None:
                continue
            if show:
                e["title_label"].pack(fill=tk.X, after=e["code_label"])
                e["tags_label"].pack(fill=tk.X, after=e["title_label"])
            else:
                e["title_label"].pack_forget()
                e["tags_label"].pack_forget()

    def _show_dl_progress(self, e, done, total):
        if e.get("prog_frame") is None:
            return
        if not e["prog_frame"].winfo_ismapped():
            e["prog_frame"].pack(fill=tk.X, pady=(6, 0))
        frac = done / total if total else 0
        e["prog_bar"].coords("fill", 0, 0, max(2, frac * THUMB_W), 4)
        if total:
            e["prog_label"].configure(
                text=f"{done / 1e6:.2f}MB/{total / 1e6:.2f}MB")
        else:
            e["prog_label"].configure(text=f"{done / 1e6:.2f}MB")

    def _hide_dl_progress(self, e):
        if e.get("prog_frame") is not None:
            e["prog_frame"].pack_forget()

    def _render_meta(self, e):
        if e.get("title_label") is None:
            return
        meta = e.get("meta") or {}
        title = meta.get("title") or ""
        if self.translate_var.get() and meta.get("title_en"):
            title = meta["title_en"]
        e["title_label"].configure(text=title)
        tags = meta.get("tags") or []
        e["tags_label"].configure(
            text=" · ".join(tags[:5]) if tags else "")

    def _placeholder_photo(self):
        global PLACEHOLDER
        if PLACEHOLDER is None:
            img = Image.new("RGB", (THUMB_W, THUMB_H), (32, 32, 42))
            d = ImageDraw.Draw(img)
            d.text((THUMB_W // 2, THUMB_H // 2), "no cover", fill=(110, 110, 130),
                   anchor="mm")
            PLACEHOLDER = ImageTk.PhotoImage(img)
        return PLACEHOLDER

    def _render_cover(self, e):
        if e.get("img_label") is None:
            return
        if e["img"]:
            try:
                img = Image.open(io.BytesIO(e["img"])).convert("RGB")
                img.thumbnail((THUMB_W, THUMB_H))
                frame = Image.new("RGB", (THUMB_W, THUMB_H), (24, 24, 32))
                frame.paste(img, ((THUMB_W - img.width) // 2,
                                  (THUMB_H - img.height) // 2))
                photo = ImageTk.PhotoImage(frame)
                e["photo"] = photo
                self._thumb_refs.append(photo)
                e["img_label"].configure(image=photo)
                return
            except Exception:
                pass
        e["img_label"].configure(image=self._placeholder_photo())

    def _update_tile(self, path):
        for e in self.filtered:
            if e["path"] == path:
                self._render_cover(e)
                self._render_meta(e)
                break

    # ---------- playback ----------
    def play(self, path: Path):
        self.status_var.set(f"Playing: {path.name}")
        try:
            subprocess.Popen(["mpv", str(path)],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            messagebox.showerror(
                "mpv not found",
                "Could not find mpv. Please install it and try again.")


if __name__ == "__main__":
    app = JavThumbsApp()
    app.mainloop()
