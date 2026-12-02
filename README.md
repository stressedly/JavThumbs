# JavThumbs

A dark-themed, media-player style browser for JAV video collections. Point it
at a folder and it scans recursively for video files, extracts the JAV code
from each filename, downloads cover art, titles and tags, and shows everything
in a thumbnail grid. Double-click a tile to play the video in **mpv**.

## Screenshots

*(cover art heavily blurred)*

![Grid view](screenshots/grid.png)

![Loading screen](screenshots/loading.png)

## Features

- **Recursive scan** of a chosen folder for video files (`.mp4`, `.mkv`,
  `.avi`, `.wmv`, `.mov`, `.m4v`, `.ts`, `.flv`, `.mpg`, `.mpeg`)
- **Smart code extraction** — handles `BDSR483`, `ssis-001`, `ABP_456`, and
  watermark prefixes like `hhd800.com@PIYO-217`; spam/ad files with CJK names
  and no valid code are skipped automatically
- **Covers, titles and English tags** fetched from JavDB, with an
  `r.jina.ai` proxy fallback and global backoff when rate-limited
- **Fully offline caching** — covers, metadata and translations are cached in
  `./cache/`, so rescanning is instant
- **Live download progress** — per-tile animated progress bar with an
  MB counter (`0.05MB/0.15MB`) plus a global progress bar and status line
- **Optional local translation** of Japanese titles to English via
  [Argos Translate](https://www.argosopentech.org/) — no cloud, no API keys
- **Filter box** matching code, filename, title, translated title and tags
- **Native folder picker** (zenity / yad / kdialog, tkinter fallback) with a
  recent-folders menu
- **mpv playback** — double-click (or right-click) any tile

## Requirements

- Python 3.10+
- `tkinter`, `requests`, `Pillow`
- `mpv` on your `PATH`
- Optional, for translations: `argostranslate` (see below)
- Optional, for the native folder picker: `zenity` (or `yad` / `kdialog`)

On Arch-based distros:

```sh
sudo pacman -S python python-pillow python-requests tk mpv zenity
```

On Ubuntu/Debian-based distros:

```sh
sudo apt install python3 python3-tk python3-pil python3-requests \
    python3-venv mpv zenity
```

## Running

```sh
./run
```

`run` launches the app with the project venv (enabling translation) and
falls back to system python if the venv doesn't exist yet. To run manually:

```sh
python3 javthumbs.py
```

### With local translation

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/pip install --no-deps argostranslate
.venv/bin/pip install ctranslate2 sentencepiece sacremoses minisbd
.venv/bin/python - <<'EOF'
import argostranslate.package as pkg
pkg.update_package_index()
p = next(p for p in pkg.get_available_packages()
         if p.from_code == "ja" and p.to_code == "en")
pkg.install_from_path(p.download())
EOF
.venv/bin/python javthumbs.py
```

Then enable the **EN titles** toggle in the toolbar. The app forces the
lightweight MiniSBD sentence splitter (`ARGOS_CHUNK_TYPE=MINISBD`), so the
~1 GB PyTorch/Stanza stack is not needed.

## Usage

1. Click **Choose Folder** (or the **▾** button for recent folders).
2. Wait for covers/metadata to download — progress shows per tile and in the
   status bar. Everything is cached for next time.
3. Type in the **Filter** box to narrow by code, title, tag, etc.
4. Toggle **Show title & tags** / **EN titles** as you like.
5. Double-click a tile to play it in mpv.

## Notes

- Cover/metadata sources are third-party sites with aggressive anti-bot
  protection; fetching degrades gracefully to placeholders if they are
  unreachable, and cached items always work offline.
- English titles are not available from any reachable source, so titles are
  the originals (usually Japanese) — use the local translation toggle, and
  the English genre tags, to identify content.

## Cache layout

```
cache/
  <CODE>.jpg        cover images
  meta/<CODE>.json  titles, tags, translations
  recents.json      recently scanned folders
```

Delete the `cache/` directory to force a full re-download.
