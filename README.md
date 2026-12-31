<div align="center">

```text
██╗███╗   ███╗ ██████╗       ████████╗██╗   ██╗██╗
██║████╗ ████║██╔════╝       ╚══██╔══╝██║   ██║██║
██║██╔████╔██║██║  ███╗█████╗   ██║   ██║   ██║██║
██║██║╚██╔╝██║██║   ██║╚════╝   ██║   ██║   ██║██║
██║██║ ╚═╝ ██║╚██████╔╝         ██║   ╚██████╔╝██║
╚═╝╚═╝     ╚═╝ ╚═════╝          ╚═╝    ╚═════╝ ╚═╝
```

<h3>Offline, Keyboard-First Terminal Image & Video Compressor</h3>

<p>
  Batch-optimize JPEG, PNG, WebP, GIF, HEIC images and MP4/MOV/MKV videos locally with <strong>iLoveIMG-grade</strong> codec pipelines &amp; <strong>FFmpeg HEVC/H.264/AV1/VideoToolbox</strong>,<br />
  packaged inside an adaptive <code>curses</code> cockpit inspired by <a href="https://github.com/sebidc/ytd-tui"><strong>ytd-tui</strong></a>.
</p>

<p>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-10B981?style=flat-square" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/100%25%20offline-no%20uploads-0EA5E9?style=flat-square" alt="100% Offline" />
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-64748B?style=flat-square" alt="macOS and Linux" />
  <a href="https://github.com/bpppoh/homebrew-tap"><img src="https://img.shields.io/badge/homebrew-bpppoh%2Ftap-F59E0B?style=flat-square&logo=homebrew&logoColor=white" alt="Homebrew Tap" /></a>
</p>

<br />

<p>
  <img src="assets/demo.gif" alt="img-tui interactive terminal demo" width="840" />
</p>

</div>

---

## Why `img-tui`?

Most media optimizers force you to choose between uploading private assets to web tools or memorizing long chains of `cjpeg`, `pngquant`, `oxipng`, `cwebp`, `gifsicle`, and `ffmpeg` flags.

**`img-tui`** brings high-efficiency local image & video compression into a fast, full-screen terminal interface:

- **100% Local & Private** — Images and videos never leave your machine. Zero network calls, zero file size caps.
- **iLoveIMG-Grade Image Pipelines** — Parallel multi-core orchestration of native CLI encoders (`MozJPEG`, `pngquant`, `oxipng`, `cwebp` / `gif2webp`, `gifsicle`, `sips` / `ffmpeg`) with seamless Pillow fallbacks and full support for animated GIF, WebP, and APNG.
- **Smart Video Compression (FFmpeg + Apple Silicon)** — Defaults to `libx265` (HEVC with `-tag:v hvc1` for QuickTime/iOS compatibility and native 10-bit HDR preservation) for maximum size reduction with near-original visual fidelity, plus H.264, SVT-AV1, Apple Silicon `VideoToolbox` hardware acceleration, Target File Size (MB) 2-pass encoding, portrait-aware scaling, live `% / speed` progress, and instant `q` cancellation.
- **Persistent User Settings** — Remembers your `output_mode`, custom folder, metadata preference, recursive flag, and video preferences across sessions under `~/.config/img-tui/config.json` (with extra `[y]`-only guardrails when `overwrite` mode is active).
- **Headless CLI Mode** — Scriptable `--headless` and `--json` mode for Raycast, macOS Shortcuts, shell pipelines, and CI.
- **True Multi-File Drag & Drop + Native QuickLook Compare** — Handles bracketed pastes of single or multiple dragged files (Unicode/Thai paths, quoted/escaped spaces) and opens full-res preview (`v`/`V`) or QuickLook before/after compare (`C`, flip with `←`/`→` on macOS).

---

## Compression Engines & Format Support

`img-tui` probes your system concurrently on startup (`Engine` and `Codecs / Video` panels) and uses the best available pipeline per format:

| Input Format | Primary Native Pipeline | Automatic Fallback | Highlight Details |
| :--- | :--- | :--- | :--- |
| **JPEG** (`.jpg`, `.jpeg`) | `MozJPEG` (`cjpeg`) | Pillow `JPEG` | Trellis quantization, progressive Huffman scan, EXIF orientation transpose, ICC preservation |
| **PNG / APNG** (`.png`) | `pngquant` + `oxipng` (`-o 4`) | Pillow (`optimize=True`) | Perceptual palette quantization, lossless deflate/chunk optimization, PNG `iCCP`/`sRGB` spec cleanup, 16-bit normalization, APNG preservation |
| **WebP** (`.webp` / target) | `cwebp` (`-m 6 -mt -sharp_yuv`) & `gif2webp` | Pillow `libwebp` | Evaluates both `cwebp` and Pillow when lossy and keeps the smaller valid output; supports lossless & animated WebP |
| **GIF** (`.gif`) | `gifsicle` (`-O3 --lossy=...`) | Pillow multi-frame | Preserves animation frame durations, disposal modes, transparency, and loop counts |
| **HEIC / HEIF** (`.heic`, `.heif`) | macOS `sips` / `ffmpeg` + `ffprobe` | — | Reads dimensions/EXIF orientation and converts/compresses cleanly to `.webp`, `.jpg`, or `.png` |
| **BMP / TIFF** | Pillow decode + target pipeline | Pillow encode | Seamlessly ingested for batch optimization or WebP/JPEG/PNG conversion |
| **Video** (`.mp4`, `.mov`, `.mkv`, `.webm`, `.avi`, `.m4v`, `.ts`, `.mts`) | `ffmpeg` + `ffprobe` (`libx265`, `libx264`, `libsvtav1`, `VideoToolbox`) | — | Default `libx265` HEVC (`hvc1` + 10-bit HDR), optional Apple Silicon VideoToolbox HW, 2-pass Target MB mode, portrait-safe & even-dimension scaling, container-safe audio, live `% / speed`, instant cancel |

> **Keep-Smaller Guard:** When keeping the original format without resizing, if an already-optimized file turns out larger after re-encoding, `img-tui` safely copies the original bytes instead of bloating your file.

---

## Installation

### Homebrew (macOS & Linux — Recommended)

```sh
brew install bpppoh/tap/img-tui
```

### Alternative: `uv` / `pipx` / Source

Optional native codecs:

- **macOS:** `brew install mozjpeg pngquant oxipng webp gifsicle ffmpeg`
- **Ubuntu / Debian:** `sudo apt update && sudo apt install -y pngquant webp gifsicle ffmpeg`

**Using `uv`:**

```sh
uv tool install git+https://github.com/bpppoh/img-tui.git
```

**From source (development / editable):**

```sh
git clone https://github.com/bpppoh/img-tui.git
cd img-tui
uv tool install --editable .
```

---

## Usage

### Interactive Cockpit TUI

```sh
img-tui
img-tui ~/Downloads/media
img-tui hero.png demo.mov ./assets
img-tui --ascii      # Plain ASCII symbols for minimal fonts / terminals
img-tui --version    # Print installed version
```

### Headless Batch CLI (Scripts / Raycast / CI)

Headless mode runs without a TTY, always defaults to non-destructive `subfolder` output (ignoring any saved TUI `overwrite` preference unless `--output-mode overwrite` is explicitly passed), and never modifies `~/.config/img-tui/config.json`:

```sh
img-tui --headless ~/Downloads/photos --preset balanced
img-tui --headless clip.mov --video-codec hevc --video-crf 24 --video-max-height 1080
img-tui --headless demo.mp4 --target-mb 25 --json
img-tui --headless ./assets --recursive --output-dir ./dist --json
```

---

## Presets & Configuration

Press `p` (or keys `1`–`5`) at any time to switch modes, or press `f` / `o` to fine-tune image, video, and output settings interactively. Sticky preferences (`output_mode`, `custom_output_dir`, `strip_metadata`, `keep_smaller`, `recursive`, and video codec/encoder/audio/target settings) automatically persist across sessions in `~/.config/img-tui/config.json` (respecting `XDG_CONFIG_HOME`).

### Built-in Presets

| Key | Preset Mode | Image Settings | Video Defaults (`libx265` HEVC) |
| :---: | :--- | :--- | :--- |
| `1` | **Balanced (iLoveIMG)** | `Q80`, 256-color PNG | `CRF 24`, Original resolution |
| `2` | **Extreme Compression** | `Q60` / `Q62`, 256-color PNG | `CRF 29`, Max `1080p` |
| `3` | **Lossless / Safe** | `Q94`, Lossless PNG/WebP/GIF | `CRF 19`, Original resolution |
| `4` | **WebP Convert** | Convert images -> `.webp` (`Q82`) | `CRF 24`, Original resolution |
| `5` | **Resize + Compress** | Max `1920px`, `Q80` | `CRF 24`, Max `1080p` |

### Output Modes (`f` / `o` Options — Persisted Across Sessions)

| Output Mode | Destination Behavior | Original Files |
| :--- | :--- | :---: |
| **`subfolder`** *(default)* | Writes to `./compressed/` beside each source file | Untouched |
| **`suffix`** | Writes alongside source as `<name>_compressed.<ext>` | Untouched |
| **`custom`** | Writes all outputs to a chosen directory (default `~/Downloads/img-tui-compressed`) | Untouched |
| **`overwrite`** | Replaces source files in place (shows `[! OVERWRITE !]` warning badges and requires explicit `y` to confirm) | Replaced |

---

## Keyboard Shortcuts

| Key | Action |
| :--- | :--- |
| `?` | Open scrollable keyboard shortcuts help |
| `b` | Open interactive file & folder browser (shows `[IMG]`/`[VID]`, remembers last folder) |
| `/` | Focus input bar to type, paste, or drag-and-drop file/folder paths |
| `p` / `1`–`5` | Open mode selector / switch preset immediately |
| `f` / `o` | Open scrollable options (image, video, output mode — saved across sessions) |
| `j` / `k` / `↑` `↓` | Move cursor through media list (`PgUp`/`PgDn` & mouse wheel supported) |
| `Space` | Toggle include/exclude on the highlighted item |
| `a` / `n` | Select all / Deselect all items in queue |
| `r` | Toggle recursive folder scanning (persisted) |
| `<` / `>` (or `←` `→`) | Cycle filter (`all`, `images`, `videos`, `selected`, `pending`, `done`, `failed`) |
| `s` | Cycle sort (`name`, `size`, `ext`, `saved`) |
| `v` / `V` | Open native full-res preview (`v` = compressed output, `V` = original) |
| `C` | Open QuickLook before/after compare (`←`/`→` arrows on macOS) |
| `d` / `Del` | Remove highlighted item from queue |
| `X` | Clear entire queue |
| `Enter` / `c` | Confirm & start compression (`q` cancels active jobs & cleans temp files immediately) |
| `x` | View detailed per-file before/after compression summary |
| `O` | Open highlighted file's output folder in Finder / file manager |
| `Tab` | Cycle panel focus highlight |
| `q` / `Ctrl+C` | Return to mode selector / quit cleanly |

---

## Architecture & Development

```text
img-tui/
├── pyproject.toml
├── src/img_tui/
│   ├── __init__.py
│   ├── __main__.py      # CLI entry point (TUI + --headless batch mode)
│   ├── ansi_shadow.py   # Startup splash banner renderer
│   ├── app.py           # Curses cockpit UI, scrollable popups, idle-wait loop
│   ├── compressor.py    # Multi-file parser, parallel scan/batch, iLoveIMG image pipelines
│   ├── config_store.py  # Atomic XDG config persistence & path sanitization
│   ├── models.py        # MediaEntry, BatchSummary, byte/duration formatters
│   ├── presets.py       # Preset definitions & CompressionConfig state
│   ├── preview.py       # Native QuickLook preview & before/after compare launcher
│   ├── themes.py        # Adaptive truecolor / 256 / 16 / mono palettes per mode
│   └── video.py         # FFmpeg/FFprobe engine (HEVC/H.264/AV1/VT, 2-pass, live progress)
└── tests/
    ├── conftest.py      # Hermetic XDG_CONFIG_HOME test isolation
    ├── test_compressor.py
    ├── test_tui_pty.py  # End-to-end PTY interaction tests
    └── test_video_and_config.py  # Video engine, persistence, concurrency & CLI tests
```

Run tests and linter locally:

```sh
uv run --with pytest pytest -v
uvx ruff check src/ tests/
```

---

## Credits & Acknowledgments

- **UI Architecture & Color Theming:** Designed with huge inspiration from [**`sebidc/ytd-tui`**](https://github.com/sebidc/ytd-tui).
- **Compression Philosophy:** Inspired by [iLoveIMG](https://www.iloveimg.com/compress-image).
- **Powered by Open-Source Codecs:** [MozJPEG](https://github.com/mozilla/mozjpeg), [pngquant](https://pngquant.org/), [oxipng](https://github.com/shssoichiro/oxipng), [libwebp / cwebp](https://developers.google.com/speed/webp), [Gifsicle](https://www.lcdf.org/gifsicle/), [Pillow](https://python-pillow.org/), and [FFmpeg](https://ffmpeg.org/).

---

## License

Released under the [MIT License](LICENSE).
