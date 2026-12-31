from __future__ import annotations

import concurrent.futures
import functools
import io
import logging
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageOps, ImageSequence

from .models import BatchSummary, ImageEntry, MediaEntry, format_bytes, format_duration
from .presets import CompressionConfig
from .video import (
    VIDEO_EXTENSIONS,
    ActiveProcessRegistry,
    VideoCancelledError,
    _find_ffmpeg,
    _find_ffprobe,
    compress_video,
    discover_video_encoders,
    ffmpeg_version,
    is_supported_video,
    probe_video,
)

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".heic",
    ".heif",
    ".bmp",
    ".tiff",
    ".tif",
}
HEIC_EXTENSIONS = {".heic", ".heif"}
SUPPORTED_MEDIA_EXTENSIONS = SUPPORTED_EXTENSIONS | VIDEO_EXTENSIONS
_MP4_OR_MKV_EXTS = {".mp4", ".mkv"}

__all__ = [
    "HEIC_EXTENSIONS",
    "SUPPORTED_EXTENSIONS",
    "SUPPORTED_MEDIA_EXTENSIONS",
    "VIDEO_EXTENSIONS",
    "BatchSummary",
    "ImageEntry",
    "MediaEntry",
    "clear_binary_caches",
    "compress_batch",
    "compress_image",
    "format_bytes",
    "format_duration",
    "health_checks",
    "is_supported_image",
    "is_supported_media",
    "is_supported_video",
    "parse_user_path",
    "parse_user_paths",
    "probe_image",
    "resolve_output_ext",
    "resolve_output_path",
    "scan_inputs",
]


def parse_user_path(raw: str) -> Path:
    text = raw.strip()
    if not text:
        return Path.cwd()
    direct = Path(text).expanduser()
    if direct.exists():
        return direct
    # Handle quoted paths or Terminal drag-and-drop backslash-escaped spaces
    if (text.startswith("'") and text.endswith("'")) or (text.startswith('"') and text.endswith('"')):
        try:
            parts = shlex.split(text)
            if len(parts) == 1:
                text = parts[0]
            elif parts:
                text = text[1:-1]
        except ValueError:
            text = text[1:-1]
    elif "\\" in text:
        try:
            parts = shlex.split(text)
            if parts:
                text = " ".join(parts)
        except ValueError:
            text = text.replace("\\ ", " ")
    return Path(text).expanduser()


def _parse_line_paths(line: str) -> list[Path]:
    text = line.strip()
    if not text:
        return []

    direct = Path(text).expanduser()
    if direct.exists():
        return [direct]

    abs_parts = [p.strip() for p in re.split(r"\s+(?=(?:/|~/))", text) if p.strip()]
    has_shell_escape = "\\" in text
    has_token_quote = bool(re.search(r'(?:^|\s)[\'"]', text))

    if any(ch in text for ch in ("'", '"', "\\")):
        try:
            parts = [p for p in shlex.split(text) if p.strip()]
            if parts:
                candidates = [Path(p).expanduser() for p in parts]
                if len(abs_parts) > 1:
                    abs_candidates = [parse_user_path(p) for p in abs_parts]
                    shlex_existing = sum(1 for c in candidates if c.exists())
                    abs_existing = sum(1 for c in abs_candidates if c.exists())
                    if abs_existing > shlex_existing:
                        return abs_candidates
                    if shlex_existing == 0 and abs_existing == 0 and not (
                        has_shell_escape or has_token_quote
                    ):
                        return abs_candidates
                if len(candidates) > 1 or any(c.exists() for c in candidates):
                    return candidates
                return candidates
        except ValueError:
            pass

    if len(abs_parts) > 1:
        return [parse_user_path(p) for p in abs_parts]

    tokens = text.split()
    if len(tokens) > 1:
        token_paths = [Path(t).expanduser() for t in tokens]
        if (
            all(p.exists() for p in token_paths)
            or all(t.startswith(("./", "../", "~/")) for t in tokens)
            or (sum(1 for p in token_paths if p.is_file()) >= 1 and all(Path(t).suffix for t in tokens))
        ):
            return token_paths

    return [parse_user_path(text)]


def parse_user_paths(raw: str) -> list[Path]:
    text = raw.strip()
    if not text:
        return []
    if "\n" in text or "\r" in text:
        lines = [
            ln.strip()
            for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            if ln.strip()
        ]
        paths: list[Path] = []
        for ln in lines:
            paths.extend(_parse_line_paths(ln))
        return paths
    return _parse_line_paths(text)


def is_supported_image(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS and not path.name.startswith(".")


def is_supported_media(path: Path, include_videos: bool = True) -> bool:
    if is_supported_image(path):
        return True
    return include_videos and is_supported_video(path)


def probe_image(path: Path) -> tuple[int, int, str]:
    ext = path.suffix.lower()
    if ext in HEIC_EXTENSIONS:
        if sys.platform == "darwin" and shutil.which("sips"):
            try:
                proc = subprocess.run(
                    ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                w = h = 0
                for line in proc.stdout.splitlines():
                    if "pixelWidth:" in line:
                        w = int(line.split(":", 1)[1].strip())
                    elif "pixelHeight:" in line:
                        h = int(line.split(":", 1)[1].strip())
                if w > 0 and h > 0:
                    return w, h, "HEIC"
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                logger.debug("sips probe failed for %s: %s", path, exc)
        if _find_ffprobe():
            v_info = probe_video(path)
            if v_info["width"] > 0 and v_info["height"] > 0:
                return int(v_info["width"]), int(v_info["height"]), "HEIC"
        return 0, 0, "HEIC"
    try:
        with Image.open(path) as im:
            w, h = im.size
            # Account for EXIF orientation tag 274 (Orientation 5..8 swap width/height)
            exif = im.getexif()
            orientation = exif.get(274, 1) if exif else 1
            if orientation in (5, 6, 7, 8):
                w, h = h, w
            return w, h, im.mode or ext.lstrip(".").upper()
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("probe_image failed for %s: %s", path, exc)
        return 0, 0, ext.lstrip(".").upper()


def _probe_candidate(item: tuple[Path, str, int]) -> MediaEntry:
    file_path, media_type, size = item
    ext = file_path.suffix.lower()
    if media_type == "video":
        v = probe_video(file_path)
        mode_lbl = (v["video_codec"] or ext.lstrip(".")).upper()
        if v["is_hdr"]:
            mode_lbl = f"{mode_lbl} HDR"
        return MediaEntry(
            path=file_path,
            size_bytes=size,
            ext=ext,
            width=int(v["width"]),
            height=int(v["height"]),
            mode=mode_lbl,
            media_type="video",
            duration_sec=float(v["duration_sec"]),
            fps=float(v["fps"]),
            video_codec=str(v["video_codec"]),
            audio_codec=str(v["audio_codec"]),
            bitrate_bps=int(v["bitrate_bps"]),
            color_transfer=str(v["color_transfer"]),
            color_primaries=str(v["color_primaries"]),
            color_space=str(v["color_space"]),
            pix_fmt=str(v["pix_fmt"]),
            is_10bit=bool(v["is_10bit"]),
            is_hdr=bool(v["is_hdr"]),
        )
    w, h, mode = probe_image(file_path)
    return MediaEntry(
        path=file_path,
        size_bytes=size,
        ext=ext,
        width=w,
        height=h,
        mode=mode,
        media_type="image",
    )


def scan_inputs(
    paths: list[Path | str],
    recursive: bool = False,
    skip_dir_names: tuple[str, ...] = ("compressed",),
    include_videos: bool = True,
) -> list[MediaEntry]:
    candidates: list[tuple[Path, str, int]] = []
    seen: set[Path] = set()
    skip_set = {name.lower() for name in skip_dir_names if name}

    def collect_file(file_path: Path) -> None:
        try:
            resolved = file_path.resolve()
        except OSError:
            resolved = file_path
        if resolved in seen:
            return
        if is_supported_image(file_path):
            media_type = "image"
        elif include_videos and is_supported_video(file_path):
            media_type = "video"
        else:
            return
        seen.add(resolved)
        try:
            size = file_path.stat().st_size
        except OSError:
            return
        candidates.append((file_path, media_type, size))

    for raw in paths:
        p = raw if isinstance(raw, Path) else parse_user_path(str(raw))
        if not p.exists():
            continue
        if p.is_file():
            collect_file(p)
        elif p.is_dir():
            if recursive:
                for root, dirs, files in os.walk(p):
                    dirs[:] = sorted(
                        d for d in dirs if not d.startswith(".") and d.lower() not in skip_set
                    )
                    for fname in sorted(files):
                        if not fname.startswith("."):
                            collect_file(Path(root) / fname)
            else:
                try:
                    children = sorted(p.iterdir(), key=lambda item: item.name.lower())
                except OSError:
                    children = []
                for child in children:
                    if child.is_file():
                        collect_file(child)

    if len(candidates) <= 1:
        return [_probe_candidate(c) for c in candidates]

    workers = min(len(candidates), os.cpu_count() or 4, 8)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_probe_candidate, candidates))


def resolve_output_ext(
    src_ext: str,
    target_format: str,
    media_type: str = "image",
    video_format: str = "mp4",
    video_codec: str = "hevc",
) -> str:
    if media_type == "video":
        vfmt = video_format.lower()
        vcodec = video_codec.lower()
        if vfmt == "keep":
            if src_ext in _MP4_OR_MKV_EXTS:
                return src_ext
            if src_ext == ".mov" and vcodec in {"hevc", "h264"}:
                return ".mov"
            if src_ext == ".m4v" and vcodec == "h264":
                return ".m4v"
            return ".mp4"
        if vfmt == "mkv":
            return ".mkv"
        return ".mp4"

    fmt = target_format.lower()
    if fmt == "keep":
        if src_ext in (".bmp", ".tif", ".tiff"):
            return ".png"
        if src_ext == ".jpeg":
            return ".jpg"
        return src_ext
    if fmt == "jpg":
        return ".jpg"
    if fmt == "png":
        return ".png"
    if fmt == "webp":
        return ".webp"
    return src_ext


def _is_same_format_ext(src_ext: str, out_ext: str, media_type: str) -> bool:
    if out_ext == src_ext:
        return True
    return media_type == "image" and {out_ext, src_ext} <= {".jpg", ".jpeg"}


@functools.lru_cache(maxsize=64)
def _dir_is_case_insensitive(directory: Path) -> bool:
    """Detect whether the volume hosting `directory` is case-insensitive (read-only)."""
    if os.name == "nt":
        return True
    cur = directory
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    if not cur.exists():
        return sys.platform == "darwin"
    # Probe an existing named ancestor (or child) whose name contains ASCII letters
    probe = cur
    while probe.parent != probe:
        swapped_name = probe.name.swapcase()
        if swapped_name != probe.name:
            swapped = probe.parent / swapped_name
            try:
                return swapped.exists() and os.path.samefile(probe, swapped)
            except OSError:
                return sys.platform == "darwin"
        probe = probe.parent
    return sys.platform == "darwin"


def _collision_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    raw = str(resolved)
    return raw.casefold() if _dir_is_case_insensitive(resolved.parent) else raw


def resolve_output_path(
    entry: MediaEntry,
    config: CompressionConfig,
    used_paths: set[str] | set[Path] | None = None,
) -> Path:
    out_ext = resolve_output_ext(
        entry.ext,
        config.target_format,
        media_type=entry.media_type,
        video_format=config.video_format,
        video_codec=config.video_codec,
    )
    stem = entry.path.stem
    entry_key = _collision_key(entry.path)

    is_overwrite_inplace = config.output_mode == "overwrite" and _is_same_format_ext(
        entry.ext, out_ext, entry.media_type
    )
    if is_overwrite_inplace:
        if used_paths is not None:
            used_paths.add(entry_key)  # type: ignore[arg-type]
        return entry.path

    if config.output_mode == "overwrite":
        candidate_dir = entry.path.parent
    elif config.output_mode == "suffix":
        candidate_dir = entry.path.parent
        stem = f"{stem}{config.suffix}"
    elif config.output_mode == "custom":
        candidate_dir = config.custom_output_dir
    else:
        candidate_dir = entry.path.parent / config.subfolder_name

    # Normalize any caller-provided set[Path] into collision keys
    norm_used: set[str]
    if used_paths is None:
        norm_used = set() if config.output_mode == "overwrite" else {entry_key}
    else:
        norm_used = {
            _collision_key(p) if isinstance(p, Path) else p
            for p in used_paths
        }

    candidate = candidate_dir / f"{stem}{out_ext}"
    cand_key = _collision_key(candidate)
    counter = 1
    while (
        cand_key in norm_used
        or (cand_key == entry_key and config.output_mode != "overwrite")
        or (config.output_mode == "overwrite" and cand_key != entry_key and candidate.exists())
    ):
        candidate = candidate_dir / f"{stem}_{counter}{out_ext}"
        cand_key = _collision_key(candidate)
        counter += 1

    if used_paths is not None:
        used_paths.add(cand_key)  # type: ignore[arg-type]
    return candidate


def _desired_file_mode(dest: Path, src: Path | None = None) -> int:
    try:
        if dest.exists():
            return stat.S_IMODE(dest.stat().st_mode)
    except OSError:
        pass
    if src is not None:
        try:
            return (stat.S_IMODE(src.stat().st_mode) & 0o666) | 0o600
        except OSError:
            pass
    return 0o644


def _atomic_write_bytes(dest: Path, payload: bytes, src: Path | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    target_mode = _desired_file_mode(dest, src=src)
    fd, tmp_name = tempfile.mkstemp(prefix=".imgtui_", suffix=dest.suffix, dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_name, target_mode)
        except OSError:
            pass
        os.replace(tmp_name, dest)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_copy_file(src: Path, dest: Path) -> None:
    if src.resolve() == dest.resolve():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".imgtui_", suffix=dest.suffix, dir=str(dest.parent))
    os.close(fd)
    try:
        shutil.copy2(src, tmp_name)
        os.replace(tmp_name, dest)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _has_transparency(im: Image.Image) -> bool:
    return im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)


def _normalize_16bit(im: Image.Image) -> Image.Image:
    if im.mode in ("I;16", "I;16B", "I;16L", "I;16N"):
        info = dict(im.info)
        out = im.point(lambda v: v * (255.0 / 65535.0)).convert("L")
        out.info.update(info)
        return out
    if im.mode in ("I", "F"):
        info = dict(im.info)
        extrema = im.getextrema()
        lo, hi = extrema if isinstance(extrema, tuple) else (0, 255)
        if hi > 255 or lo < 0:
            span = max(1e-6, hi - lo)
            scale = 255.0 / span
            out = im.point(lambda v, lo=lo, scale=scale: (v - lo) * scale).convert("L")
        else:
            out = im.convert("L")
        out.info.update(info)
        return out
    return im


def _decode_heic_to_pillow(src: Path) -> Image.Image:
    with tempfile.TemporaryDirectory(prefix="imgtui_heic_") as tmpdir:
        tmp_png = Path(tmpdir) / "decoded.png"
        if sys.platform == "darwin" and shutil.which("sips"):
            proc = subprocess.run(
                ["sips", "-s", "format", "png", str(src), "--out", str(tmp_png)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and tmp_png.exists():
                with Image.open(tmp_png) as im:
                    im.load()
                    return im.copy()
        ffmpeg = _find_ffmpeg()
        if ffmpeg:
            proc = subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-i", str(src), "-frames:v", "1", "-update", "1", str(tmp_png)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and tmp_png.exists():
                with Image.open(tmp_png) as im:
                    im.load()
                    return im.copy()
    raise RuntimeError("Cannot decode HEIC: sips or ffmpeg is required.")


def _encode_heic_via_sips(im: Image.Image, quality: int) -> bytes:
    if sys.platform != "darwin" or not shutil.which("sips"):
        raise RuntimeError("HEIC encoding requires macOS sips.")
    with tempfile.TemporaryDirectory(prefix="imgtui_heic_out_") as tmpdir:
        tmp_in = Path(tmpdir) / "in.png"
        tmp_out = Path(tmpdir) / "out.heic"
        im.save(tmp_in, format="PNG", compress_level=1)
        proc = subprocess.run(
            [
                "sips",
                "-s",
                "format",
                "heic",
                "-s",
                "formatOptions",
                str(max(10, min(100, quality))),
                str(tmp_in),
                "--out",
                str(tmp_out),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not tmp_out.exists():
            raise RuntimeError(proc.stderr.strip() or "sips failed to encode HEIC")
        return tmp_out.read_bytes()


def _flatten_alpha_for_jpeg(im: Image.Image) -> Image.Image:
    im = _normalize_16bit(im)
    if _has_transparency(im):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def _find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        hit = shutil.which(candidate)
        if hit:
            return hit
    return None


def _is_mozjpeg_binary(binary_path: str) -> bool:
    try:
        proc = subprocess.run(
            [binary_path, "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return "mozjpeg" in (proc.stdout + proc.stderr).lower()
    except (OSError, subprocess.SubprocessError):
        return False


@functools.lru_cache(maxsize=1)
def _find_mozjpeg() -> str | None:
    for candidate in (
        shutil.which("mozjpeg-cjpeg"),
        shutil.which("cjpeg"),
        shutil.which("/opt/homebrew/opt/mozjpeg/bin/cjpeg"),
        shutil.which("/usr/local/opt/mozjpeg/bin/cjpeg"),
    ):
        if candidate and _is_mozjpeg_binary(candidate):
            return candidate
    return None


@functools.lru_cache(maxsize=1)
def _find_pngquant() -> str | None:
    return _find_binary("pngquant", ("/opt/homebrew/bin/pngquant", "/usr/local/bin/pngquant"))


@functools.lru_cache(maxsize=1)
def _find_oxipng() -> str | None:
    return _find_binary("oxipng", ("/opt/homebrew/bin/oxipng", "/usr/local/bin/oxipng"))


@functools.lru_cache(maxsize=1)
def _find_gifsicle() -> str | None:
    return _find_binary("gifsicle", ("/opt/homebrew/bin/gifsicle", "/usr/local/bin/gifsicle"))


@functools.lru_cache(maxsize=1)
def _find_cwebp() -> str | None:
    return _find_binary("cwebp", ("/opt/homebrew/bin/cwebp", "/usr/local/bin/cwebp"))


@functools.lru_cache(maxsize=1)
def _find_gif2webp() -> str | None:
    return _find_binary("gif2webp", ("/opt/homebrew/bin/gif2webp", "/usr/local/bin/gif2webp"))


def clear_binary_caches() -> None:
    for fn in (
        _find_mozjpeg,
        _find_pngquant,
        _find_oxipng,
        _find_gifsicle,
        _find_cwebp,
        _find_gif2webp,
    ):
        if hasattr(fn, "cache_clear"):
            fn.cache_clear()


def _inject_jpeg_exif(jpeg_bytes: bytes, exif_bytes: bytes) -> bytes:
    if len(jpeg_bytes) < 4 or jpeg_bytes[:2] != b"\xff\xd8" or not exif_bytes:
        return jpeg_bytes
    payload = exif_bytes if exif_bytes.startswith(b"Exif\x00\x00") else (b"Exif\x00\x00" + exif_bytes)
    if len(payload) > 65533:
        # Try re-serializing via Pillow Image.Exif to drop oversized IFD1 thumbnails/padding
        try:
            exif_obj = Image.Exif()
            exif_obj.load(payload)
            shrunk = exif_obj.tobytes()
            payload = shrunk if shrunk.startswith(b"Exif\x00\x00") else (b"Exif\x00\x00" + shrunk)
        except (ValueError, OSError, RuntimeError):
            return jpeg_bytes
        if len(payload) > 65533:
            return jpeg_bytes
    pos = 2
    # Skip APP0 (JFIF) if immediately after SOI so JFIF stays first
    if jpeg_bytes[pos : pos + 2] == b"\xff\xe0" and len(jpeg_bytes) >= pos + 4:
        seg_len = struct.unpack(">H", jpeg_bytes[pos + 2 : pos + 4])[0]
        if pos + 2 + seg_len <= len(jpeg_bytes):
            pos += 2 + seg_len
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg_bytes[:pos] + app1 + jpeg_bytes[pos:]


def _make_png_chunk(chunk_type: bytes, chunk_data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
    return struct.pack(">I", len(chunk_data)) + chunk_type + chunk_data + struct.pack(">I", crc)


def _inject_png_metadata(
    png_bytes: bytes,
    icc_bytes: bytes | None = None,
    exif_bytes: bytes | None = None,
) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    if (not icc_bytes and not exif_bytes) or not png_bytes.startswith(sig) or len(png_bytes) < 33:
        return png_bytes
    pos = 8
    chunks: list[tuple[bytes, bytes]] = []
    has_iccp = False
    has_exif = False
    while pos + 8 <= len(png_bytes):
        chunk_len = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        chunk_type = png_bytes[pos + 4 : pos + 8]
        chunk_end = pos + 12 + chunk_len
        if chunk_end > len(png_bytes):
            return png_bytes
        raw_chunk = png_bytes[pos:chunk_end]
        if chunk_type == b"iCCP":
            has_iccp = True
        elif chunk_type == b"eXIf":
            has_exif = True
        chunks.append((chunk_type, raw_chunk))
        pos = chunk_end
        if chunk_type == b"IEND":
            break
    if not chunks or chunks[0][0] != b"IHDR":
        return png_bytes

    insert_chunks: list[bytes] = []
    strip_fallback_color = False
    if icc_bytes and not has_iccp:
        iccp_data = b"icc\x00\x00" + zlib.compress(icc_bytes, level=9)
        insert_chunks.append(_make_png_chunk(b"iCCP", iccp_data))
        # PNG spec forbids sRGB alongside iCCP; remove pngquant's fallback sRGB/gAMA/cHRM chunks
        strip_fallback_color = True

    if exif_bytes and not has_exif:
        raw_exif = exif_bytes[6:] if exif_bytes.startswith(b"Exif\x00\x00") else exif_bytes
        if raw_exif:
            insert_chunks.append(_make_png_chunk(b"eXIf", raw_exif))

    if not insert_chunks:
        return png_bytes

    out_parts = [sig, chunks[0][1], *insert_chunks]
    for ctype, raw_chunk in chunks[1:]:
        if strip_fallback_color and ctype in (b"sRGB", b"gAMA", b"cHRM"):
            continue
        out_parts.append(raw_chunk)
    return b"".join(out_parts)


def _encode_webp(im: Image.Image, config: CompressionConfig) -> bytes:
    # Evaluate Pillow libwebp (method=6) and cwebp (-mt -m 6 -sharp_yuv) when lossy; pick smaller valid output.
    work = _normalize_16bit(im)
    if work.mode not in ("RGB", "RGBA"):
        work = work.convert("RGBA" if _has_transparency(work) else "RGB")

    buf = io.BytesIO()
    save_kwargs: dict[str, object] = {
        "format": "WEBP",
        "method": 6,
    }
    if config.lossless_webp:
        save_kwargs["lossless"] = True
        save_kwargs["quality"] = 100
    else:
        save_kwargs["quality"] = max(1, min(100, config.quality))
    if not config.strip_metadata:
        for key in ("exif", "icc_profile"):
            if key in im.info:
                save_kwargs[key] = im.info[key]
    work.save(buf, **save_kwargs)
    best_bytes = buf.getvalue()

    cwebp = _find_cwebp()
    if cwebp and not config.lossless_webp:
        try:
            with tempfile.TemporaryDirectory(prefix="imgtui_webp_") as tmpdir:
                tmp_png = Path(tmpdir) / "src.png"
                tmp_webp = Path(tmpdir) / "out.webp"
                png_kwargs: dict[str, object] = {"format": "PNG", "compress_level": 1}
                if not config.strip_metadata:
                    for key in ("exif", "icc_profile"):
                        if key in im.info:
                            png_kwargs[key] = im.info[key]
                work.save(tmp_png, **png_kwargs)
                cmd = [
                    cwebp,
                    "-quiet",
                    "-mt",
                    "-m",
                    "6",
                    "-sharp_yuv",
                    "-q",
                    str(max(1, min(100, config.quality))),
                ]
                if not config.strip_metadata:
                    cmd.extend(["-metadata", "icc,exif"])
                cmd.extend([str(tmp_png), "-o", str(tmp_webp)])
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and tmp_webp.exists():
                    cwebp_bytes = tmp_webp.read_bytes()
                    if 0 < len(cwebp_bytes) < len(best_bytes):
                        best_bytes = cwebp_bytes
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("cwebp failed, keeping Pillow WebP output: %s", exc)

    return best_bytes


def _pngquant_quality_range(quality: int) -> tuple[int, int]:
    q = max(10, min(100, quality))
    q_min = max(20, min(85, q - 18))
    q_max = max(q_min + 10, min(98, q + 12))
    return q_min, q_max


def _run_oxipng(
    oxipng_bin: str,
    png_path: Path,
    strip_metadata: bool,
    optimize_alpha: bool,
    threads: int = 2,
) -> bool:
    cmd = [oxipng_bin, "-o", "4", "--quiet", "--threads", str(max(1, threads))]
    if optimize_alpha:
        cmd.append("-a")
    if strip_metadata:
        cmd.extend(["--strip", "all"])
    else:
        cmd.extend(["--keep", "eXIf,display"])
    cmd.append(str(png_path))
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return proc.returncode == 0 and png_path.exists() and png_path.stat().st_size > 0


def _encode_png(im: Image.Image, config: CompressionConfig, oxipng_threads: int = 2) -> bytes:
    work = _normalize_16bit(im)
    if work.mode not in ("1", "L", "P", "RGB", "RGBA", "LA"):
        work = work.convert("RGBA" if _has_transparency(work) else "RGB")

    oxipng_bin = _find_oxipng()
    pngquant_bin = _find_pngquant()
    is_lossless = config.png_quantize_colors <= 0

    meta_kwargs: dict[str, object] = {}
    if config.strip_metadata:
        meta_kwargs["icc_profile"] = None
    else:
        for key in ("icc_profile", "exif"):
            if key in im.info:
                meta_kwargs[key] = im.info[key]

    with tempfile.TemporaryDirectory(prefix="imgtui_png_") as tmpdir:
        tmp_dir = Path(tmpdir)

        # Fast path for lossy quantization: try pngquant (+ oxipng) BEFORE slow lossless deflate/oxipng
        if not is_lossless and work.mode != "1" and pngquant_bin:
            try:
                tmp_fast = tmp_dir / "fast_in.png"
                tmp_pq = tmp_dir / "pq.png"
                work.save(tmp_fast, format="PNG", compress_level=1, **meta_kwargs)
                q_min, q_max = _pngquant_quality_range(config.quality)
                colors = max(2, min(256, config.png_quantize_colors))
                cmd = [
                    pngquant_bin,
                    "--force",
                    "--speed",
                    "1",
                    "--quality",
                    f"{q_min}-{q_max}",
                    str(colors),
                    "--output",
                    str(tmp_pq),
                    "--",
                    str(tmp_fast),
                ]
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and tmp_pq.exists() and tmp_pq.stat().st_size > 0:
                    pq_bytes = tmp_pq.read_bytes()
                    if not config.strip_metadata and ("icc_profile" in im.info or "exif" in im.info):
                        pq_bytes = _inject_png_metadata(
                            pq_bytes,
                            icc_bytes=im.info.get("icc_profile"),
                            exif_bytes=im.info.get("exif"),
                        )
                        tmp_pq.write_bytes(pq_bytes)
                    if oxipng_bin and _run_oxipng(
                        oxipng_bin,
                        tmp_pq,
                        strip_metadata=config.strip_metadata,
                        optimize_alpha=True,
                        threads=oxipng_threads,
                    ):
                        pq_bytes = tmp_pq.read_bytes()
                    if len(pq_bytes) > 0:
                        return pq_bytes
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("pngquant pipeline failed, falling back: %s", exc)

        # Lossless path or fallback when pngquant is absent or refused (exit 98/99)
        buf_opt = io.BytesIO()
        work.save(buf_opt, format="PNG", optimize=True, compress_level=9, **meta_kwargs)
        best_bytes = buf_opt.getvalue()

        if oxipng_bin:
            try:
                tmp_lossless = tmp_dir / "lossless.png"
                tmp_lossless.write_bytes(best_bytes)
                if _run_oxipng(
                    oxipng_bin,
                    tmp_lossless,
                    strip_metadata=config.strip_metadata,
                    optimize_alpha=not is_lossless,
                    threads=oxipng_threads,
                ):
                    ox_bytes = tmp_lossless.read_bytes()
                    if 0 < len(ox_bytes) < len(best_bytes):
                        best_bytes = ox_bytes
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("oxipng lossless pass failed: %s", exc)

        if not is_lossless and not pngquant_bin and work.mode in ("RGB", "RGBA"):
            try:
                quant_method = (
                    Image.Quantize.FASTOCTREE
                    if work.mode == "RGBA"
                    else Image.Quantize.MEDIANCUT
                )
                quantized = work.quantize(
                    colors=max(2, min(256, config.png_quantize_colors)),
                    method=quant_method,
                )
                buf_q = io.BytesIO()
                quantized.save(buf_q, format="PNG", optimize=True, compress_level=9, **meta_kwargs)
                q_bytes = buf_q.getvalue()
                if oxipng_bin:
                    tmp_pil_q = tmp_dir / "pil_q.png"
                    tmp_pil_q.write_bytes(q_bytes)
                    if _run_oxipng(
                        oxipng_bin,
                        tmp_pil_q,
                        strip_metadata=config.strip_metadata,
                        optimize_alpha=True,
                        threads=oxipng_threads,
                    ):
                        q_bytes = tmp_pil_q.read_bytes()
                if 0 < len(q_bytes) < len(best_bytes):
                    best_bytes = q_bytes
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("Pillow PNG quantize fallback failed: %s", exc)

    return best_bytes


def _encode_jpeg(im: Image.Image, config: CompressionConfig) -> bytes:
    quality = max(1, min(95, config.quality))
    if im.mode == "L" and not _has_transparency(im):
        work = im
    else:
        work = _flatten_alpha_for_jpeg(im)

    cjpeg_bin = _find_mozjpeg()
    if cjpeg_bin:
        try:
            with tempfile.TemporaryDirectory(prefix="imgtui_mozjpeg_") as tmpdir:
                tmp_ppm = Path(tmpdir) / "in.ppm"
                tmp_jpg = Path(tmpdir) / "out.jpg"
                work.save(tmp_ppm, format="PPM")
                cmd = [
                    cjpeg_bin,
                    "-quality",
                    str(quality),
                    "-progressive",
                    "-optimize",
                    "-quant-table",
                    "3",
                ]
                if work.mode == "L":
                    cmd.append("-grayscale")
                if not config.strip_metadata and "icc_profile" in im.info:
                    tmp_icc = Path(tmpdir) / "profile.icc"
                    tmp_icc.write_bytes(im.info["icc_profile"])
                    cmd.extend(["-icc", str(tmp_icc)])
                cmd.extend(["-outfile", str(tmp_jpg), str(tmp_ppm)])
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and tmp_jpg.exists():
                    moz_bytes = tmp_jpg.read_bytes()
                    if moz_bytes:
                        if not config.strip_metadata and "exif" in im.info:
                            moz_bytes = _inject_jpeg_exif(moz_bytes, im.info["exif"])
                        return moz_bytes
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("MozJPEG failed, falling back to Pillow JPEG: %s", exc)

    buf = io.BytesIO()
    save_kwargs: dict[str, object] = {
        "format": "JPEG",
        "quality": quality,
        "optimize": True,
        "progressive": True,
    }
    if not config.strip_metadata:
        for key in ("exif", "icc_profile"):
            if key in im.info:
                save_kwargs[key] = im.info[key]
    work.save(buf, **save_kwargs)
    return buf.getvalue()


def _gifsicle_lossy_level(quality: int) -> int:
    q = max(10, min(95, quality))
    return max(20, min(160, round((95 - q) * 2.5)))


def _quantize_rgba_for_gif(rgba: Image.Image) -> tuple[Image.Image, bool]:
    alpha = rgba.getchannel("A")
    lo, _ = alpha.getextrema()
    if lo < 128:
        q = rgba.convert("RGB").quantize(colors=255, method=Image.Quantize.MEDIANCUT)
        pal = list(q.getpalette() or [])[: 255 * 3]
        if len(pal) < 255 * 3:
            pal.extend([0] * (255 * 3 - len(pal)))
        pal.extend([0, 0, 0])
        q.putpalette(pal)
        mask = alpha.point(lambda a: 255 if a < 128 else 0)
        q.paste(255, mask=mask)
        q.info["transparency"] = 255
        return q, True
    q = rgba.convert("RGB").quantize(colors=256, method=Image.Quantize.MEDIANCUT)
    return q, False


def _compress_gif(
    src: Path,
    config: CompressionConfig,
) -> tuple[bytes, tuple[int, int], tuple[int, int], bool]:
    with Image.open(src) as opened:
        orig_w, orig_h = opened.size
        resized = config.max_dimension > 0 and max(orig_w, orig_h) > config.max_dimension
        is_lossless = config.quality >= 95 or (
            config.preset_key == "lossless" and config.lossless_webp and config.quality >= 94
        )

    gifsicle_bin = _find_gifsicle()
    if gifsicle_bin:
        try:
            with tempfile.TemporaryDirectory(prefix="imgtui_gif_") as tmpdir:
                tmp_out = Path(tmpdir) / "out.gif"
                cmd = [gifsicle_bin, "-O3"]
                if not is_lossless:
                    cmd.append(f"--lossy={_gifsicle_lossy_level(config.quality)}")
                if config.strip_metadata:
                    cmd.extend(["--no-comments", "--no-names"])
                if resized:
                    cmd.extend(["--resize-fit", f"{config.max_dimension}x{config.max_dimension}"])
                cmd.extend([str(src), "-o", str(tmp_out)])
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
                    payload = tmp_out.read_bytes()
                    with Image.open(io.BytesIO(payload)) as out_im:
                        new_size = out_im.size
                    return payload, (orig_w, orig_h), new_size, resized
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("gifsicle failed, falling back to Pillow GIF: %s", exc)

    # Pillow fallback preserving animated frames, transparency, disposal, delays, and loop count
    with Image.open(src) as opened:
        loop = opened.info.get("loop", 0)
        frames: list[Image.Image] = []
        durations: list[int] = []
        disposals: list[int] = []
        for frame in ImageSequence.Iterator(opened):
            durations.append(int(frame.info.get("duration", opened.info.get("duration", 100))))
            orig_disposal = int(frame.info.get("disposal", 2))
            if resized:
                rgba = frame.convert("RGBA")
                rgba.thumbnail((config.max_dimension, config.max_dimension), Image.Resampling.LANCZOS)
                q_frame, has_alpha = _quantize_rgba_for_gif(rgba)
                frames.append(q_frame)
                disposals.append(2 if has_alpha else orig_disposal)
            elif frame.mode in ("RGBA", "LA", "PA"):
                q_frame, has_alpha = _quantize_rgba_for_gif(frame.convert("RGBA"))
                frames.append(q_frame)
                disposals.append(2 if has_alpha else orig_disposal)
            else:
                work_frame = frame.copy()
                if "transparency" in frame.info:
                    work_frame.info["transparency"] = frame.info["transparency"]
                    disposals.append(2 if orig_disposal == 0 else orig_disposal)
                else:
                    disposals.append(orig_disposal)
                frames.append(work_frame)
        if not frames:
            raise RuntimeError("GIF contains no readable frames")
        buf = io.BytesIO()
        save_kwargs: dict[str, object] = {
            "format": "GIF",
            "optimize": True,
        }
        if len(frames) > 1:
            save_kwargs["save_all"] = True
            save_kwargs["append_images"] = frames[1:]
            save_kwargs["duration"] = durations
            save_kwargs["loop"] = loop
            save_kwargs["disposal"] = disposals
        frames[0].save(buf, **save_kwargs)
        return buf.getvalue(), (orig_w, orig_h), frames[0].size, resized


def _encode_animated_to_webp(
    src: Path,
    config: CompressionConfig,
    try_gif2webp: bool = False,
) -> tuple[bytes, tuple[int, int], tuple[int, int], bool]:
    with Image.open(src) as opened:
        orig_w, orig_h = opened.size
        resized = config.max_dimension > 0 and max(orig_w, orig_h) > config.max_dimension

    if try_gif2webp and not resized:
        gif2webp_bin = _find_gif2webp()
        if gif2webp_bin:
            try:
                with tempfile.TemporaryDirectory(prefix="imgtui_gif2webp_") as tmpdir:
                    tmp_webp = Path(tmpdir) / "out.webp"
                    cmd = [gif2webp_bin, "-quiet", "-mt", "-m", "6"]
                    if not config.lossless_webp:
                        cmd.extend(["-lossy", "-q", str(max(1, min(100, config.quality)))])
                    cmd.extend(["-metadata", "none" if config.strip_metadata else "icc,xmp"])
                    cmd.extend([str(src), "-o", str(tmp_webp)])
                    proc = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=30,
                        check=False,
                    )
                    if proc.returncode == 0 and tmp_webp.exists():
                        cand = tmp_webp.read_bytes()
                        if len(cand) > 0:
                            return cand, (orig_w, orig_h), (orig_w, orig_h), False
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("gif2webp failed, falling back to Pillow WebP: %s", exc)

    with Image.open(src) as opened:
        loop = opened.info.get("loop", 0)
        frames: list[Image.Image] = []
        durations: list[int] = []
        for frame in ImageSequence.Iterator(opened):
            durations.append(int(frame.info.get("duration", opened.info.get("duration", 100))))
            rgba = frame.convert("RGBA")
            if resized:
                rgba.thumbnail((config.max_dimension, config.max_dimension), Image.Resampling.LANCZOS)
            frames.append(rgba)
    if not frames:
        raise RuntimeError("Animated image contains no readable frames")

    buf = io.BytesIO()
    save_kwargs: dict[str, object] = {
        "format": "WEBP",
        "save_all": True,
        "append_images": frames[1:],
        "duration": durations,
        "loop": loop,
        "method": 6,
    }
    if config.lossless_webp:
        save_kwargs["lossless"] = True
        save_kwargs["quality"] = 100
    else:
        save_kwargs["quality"] = max(1, min(100, config.quality))
    frames[0].save(buf, **save_kwargs)
    return buf.getvalue(), (orig_w, orig_h), frames[0].size, resized


def _encode_animated_png(
    src: Path,
    config: CompressionConfig,
) -> tuple[bytes, tuple[int, int], tuple[int, int], bool]:
    with Image.open(src) as opened:
        orig_w, orig_h = opened.size
        resized = config.max_dimension > 0 and max(orig_w, orig_h) > config.max_dimension
        loop = opened.info.get("loop", 0)
        frames: list[Image.Image] = []
        durations: list[int] = []
        for frame in ImageSequence.Iterator(opened):
            durations.append(int(frame.info.get("duration", opened.info.get("duration", 100))))
            rgba = frame.convert("RGBA")
            if resized:
                rgba.thumbnail((config.max_dimension, config.max_dimension), Image.Resampling.LANCZOS)
            frames.append(rgba)
    if not frames:
        raise RuntimeError("Animated PNG contains no readable frames")
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="PNG",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=loop,
        optimize=True,
        compress_level=9,
    )
    return buf.getvalue(), (orig_w, orig_h), frames[0].size, resized


def compress_image(
    entry: MediaEntry,
    config: CompressionConfig,
    dest_path: Path | None = None,
    oxipng_threads: int = 2,
    cancel_check: Callable[[], bool] | None = None,
) -> MediaEntry:
    src = entry.path
    out_path = dest_path or resolve_output_path(entry, config)
    out_ext = out_path.suffix.lower()
    src_ext = entry.ext.lower()

    if src_ext == ".gif" and out_ext == ".gif":
        payload, (orig_w, orig_h), new_size, resized = _compress_gif(src, config)
        entry.width = orig_w
        entry.height = orig_h
        if config.keep_smaller and not resized and len(payload) >= entry.size_bytes:
            _atomic_copy_file(src, out_path)
            entry.output_path = out_path
            entry.output_bytes = entry.size_bytes
            entry.kept_original = True
            entry.error = ""
            entry.note = "already optimal (kept original)"
            entry.status = "done"
            return entry
        _atomic_write_bytes(out_path, payload, src=src)
        entry.output_path = out_path
        entry.output_bytes = len(payload)
        entry.kept_original = False
        entry.error = ""
        entry.note = f"{orig_w}x{orig_h} -> {new_size[0]}x{new_size[1]}" if resized else "GIF -> GIF"
        entry.status = "done"
        return entry

    if src_ext in (".gif", ".webp", ".png") and out_ext in (".webp", ".png"):
        with Image.open(src) as probe:
            n_frames = getattr(probe, "n_frames", 1)
            is_anim = bool(getattr(probe, "is_animated", False)) or n_frames > 1
        if is_anim and n_frames > 1:
            if out_ext == ".webp":
                payload, (orig_w, orig_h), new_size, resized = _encode_animated_to_webp(
                    src, config, try_gif2webp=(src_ext == ".gif")
                )
                entry.width = orig_w
                entry.height = orig_h
                if config.keep_smaller and src_ext == ".webp" and not resized and len(payload) >= entry.size_bytes:
                    _atomic_copy_file(src, out_path)
                    entry.output_path = out_path
                    entry.output_bytes = entry.size_bytes
                    entry.kept_original = True
                    entry.error = ""
                    entry.note = "already optimal (kept animated original)"
                    entry.status = "done"
                    return entry
                _atomic_write_bytes(out_path, payload, src=src)
                entry.output_path = out_path
                entry.output_bytes = len(payload)
                entry.kept_original = False
                entry.error = ""
                label = f"{src_ext.lstrip('.').upper()} -> WEBP (anim)"
                entry.note = f"{orig_w}x{orig_h} -> {new_size[0]}x{new_size[1]}" if resized else label
                entry.status = "done"
                return entry
            if out_ext == ".png":
                payload, (orig_w, orig_h), new_size, resized = _encode_animated_png(src, config)
                entry.width = orig_w
                entry.height = orig_h
                if cancel_check and cancel_check():
                    raise VideoCancelledError("Cancelled by user")
                if config.keep_smaller and src_ext == ".png" and not resized and len(payload) >= entry.size_bytes:
                    _atomic_copy_file(src, out_path)
                    entry.output_path = out_path
                    entry.output_bytes = entry.size_bytes
                    entry.kept_original = True
                    entry.error = ""
                    entry.note = "animated PNG preserved"
                    entry.status = "done"
                    return entry
                _atomic_write_bytes(out_path, payload, src=src)
                entry.output_path = out_path
                entry.output_bytes = len(payload)
                entry.kept_original = False
                entry.error = ""
                label = f"{src_ext.lstrip('.').upper()} -> APNG"
                entry.note = f"{orig_w}x{orig_h} -> {new_size[0]}x{new_size[1]}" if resized else label
                entry.status = "done"
                return entry

    if src_ext in HEIC_EXTENSIONS:
        decoded = _decode_heic_to_pillow(src)
        im = ImageOps.exif_transpose(decoded)
    else:
        with Image.open(src) as opened:
            opened.load()
            im = ImageOps.exif_transpose(opened)
            # Copy info before file closes
            info = dict(opened.info)
            if "exif" in info and not config.strip_metadata:
                # Orientation has been applied via exif_transpose; update tag 274=1 if kept
                try:
                    exif = opened.getexif()
                    if 274 in exif:
                        exif[274] = 1
                        info["exif"] = exif.tobytes()
                except (ValueError, OSError):
                    pass
            im.info.update(info)

    orig_w, orig_h = im.size
    entry.width = orig_w
    entry.height = orig_h
    resized = False
    if config.max_dimension > 0 and max(orig_w, orig_h) > config.max_dimension:
        info = dict(im.info)
        im = _normalize_16bit(im)
        if im.mode == "P":
            im = im.convert("RGBA" if _has_transparency(im) else "RGB")
        else:
            im = im.copy()
        im.info.update(info)
        im.thumbnail((config.max_dimension, config.max_dimension), Image.Resampling.LANCZOS)
        resized = True

    if out_ext in (".jpg", ".jpeg"):
        payload = _encode_jpeg(im, config)
    elif out_ext == ".png":
        payload = _encode_png(im, config, oxipng_threads=oxipng_threads)
    elif out_ext == ".webp":
        payload = _encode_webp(im, config)
    elif out_ext in HEIC_EXTENSIONS:
        payload = _encode_heic_via_sips(im, config.quality)
    else:
        payload = _encode_png(im, config, oxipng_threads=oxipng_threads)

    if cancel_check and cancel_check():
        raise VideoCancelledError("Cancelled by user")

    same_format = (out_ext == src_ext) or ({out_ext, src_ext} <= {".jpg", ".jpeg"})
    if config.keep_smaller and same_format and not resized and len(payload) >= entry.size_bytes:
        _atomic_copy_file(src, out_path)
        entry.output_path = out_path
        entry.output_bytes = entry.size_bytes
        entry.kept_original = True
        entry.error = ""
        entry.note = "already optimal (kept original)"
        entry.status = "done"
        return entry

    _atomic_write_bytes(out_path, payload, src=src)
    entry.output_path = out_path
    entry.output_bytes = len(payload)
    entry.kept_original = False
    entry.error = ""
    if resized:
        entry.note = f"{orig_w}x{orig_h} -> {im.size[0]}x{im.size[1]}"
    else:
        entry.note = f"{src_ext.lstrip('.').upper()} -> {out_ext.lstrip('.').upper()}"
    entry.status = "done"
    return entry


def compress_batch(
    entries: list[MediaEntry],
    config: CompressionConfig,
    on_progress: Callable[[int, int, MediaEntry], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_video_progress: Callable[[MediaEntry, float, str], None] | None = None,
    registry: ActiveProcessRegistry | None = None,
) -> BatchSummary:
    started = time.monotonic()
    selected_entries = [e for e in entries if e.selected]
    total = len(selected_entries)
    summary = BatchSummary(total_files=total)
    if total == 0:
        summary.elapsed_seconds = time.monotonic() - started
        return summary

    # Reset transient state on all selected entries before starting so re-runs stay clean
    for entry in selected_entries:
        entry.reset_result()

    # Pre-resolve every output path sequentially so collision disambiguation is 100% deterministic
    used_paths: set[str] = set()
    if config.output_mode != "overwrite":
        for item in entries:
            used_paths.add(_collision_key(item.path))
    else:
        # In overwrite mode, still register queued files that overwrite themselves in place
        # so a sibling format conversion (e.g. photo.png -> photo.jpg) can NEVER clobber photo.jpg
        for item in entries:
            item_out_ext = resolve_output_ext(
                item.ext,
                config.target_format,
                media_type=item.media_type,
                video_format=config.video_format,
                video_codec=config.video_codec,
            )
            if _is_same_format_ext(item.ext, item_out_ext, item.media_type):
                used_paths.add(_collision_key(item.path))

    planned_jobs: list[tuple[MediaEntry, Path]] = []
    for entry in selected_entries:
        dest_path = resolve_output_path(entry, config, used_paths=used_paths)
        planned_jobs.append((entry, dest_path))

    image_jobs = [(e, d) for e, d in planned_jobs if not e.is_video]
    video_jobs = [(e, d) for e, d in planned_jobs if e.is_video]

    cpu = os.cpu_count() or 4
    has_cpu_video = bool(video_jobs) and config.video_encoder != "hw"
    img_workers = max(1, min(len(image_jobs), 3 if has_cpu_video else 6, cpu)) if image_jobs else 1
    vid_workers = max(1, min(len(video_jobs), 2 if config.video_encoder == "hw" else 1)) if video_jobs else 1
    oxipng_threads = 2 if img_workers > 1 else min(4, cpu)

    state_lock = threading.Lock()
    completed_count = 0

    def notify_start(entry: MediaEntry) -> None:
        if on_progress:
            with state_lock:
                on_progress(completed_count, total, entry)

    def run_image_job(entry: MediaEntry, dest_path: Path) -> None:
        nonlocal completed_count
        if cancel_check and cancel_check():
            with state_lock:
                summary.cancelled = True
            return
        entry.status = "running"
        notify_start(entry)
        try:
            compress_image(
                entry,
                config,
                dest_path=dest_path,
                oxipng_threads=oxipng_threads,
                cancel_check=cancel_check,
            )
            with state_lock:
                summary.succeeded += 1
                if entry.kept_original:
                    summary.kept_original += 1
                summary.total_before_bytes += entry.size_bytes
                summary.total_after_bytes += entry.output_bytes
                completed_count += 1
                if on_progress:
                    on_progress(completed_count, total, entry)
        except VideoCancelledError:
            entry.reset_result()
            with state_lock:
                summary.cancelled = True
                if on_progress:
                    on_progress(completed_count, total, entry)
        except Exception as exc:  # noqa: BLE001
            entry.output_path = None
            entry.output_bytes = 0
            entry.error = str(exc)
            entry.status = "failed"
            with state_lock:
                summary.failed += 1
                summary.errors.append((entry.path, str(exc)))
                completed_count += 1
                if on_progress:
                    on_progress(completed_count, total, entry)

    def run_video_job(entry: MediaEntry, dest_path: Path) -> None:
        nonlocal completed_count
        if cancel_check and cancel_check():
            with state_lock:
                summary.cancelled = True
            return
        entry.status = "running"
        entry.progress_pct = 0.0
        entry.speed_x = ""
        notify_start(entry)

        def _vid_prog(pct: float, speed_x: str) -> None:
            entry.progress_pct = pct
            entry.speed_x = speed_x
            if on_video_progress:
                on_video_progress(entry, pct, speed_x)

        try:
            compress_video(
                entry,
                config,
                dest_path=dest_path,
                on_video_progress=_vid_prog,
                cancel_check=cancel_check,
                registry=registry,
            )
            with state_lock:
                summary.succeeded += 1
                if entry.kept_original:
                    summary.kept_original += 1
                summary.total_before_bytes += entry.size_bytes
                summary.total_after_bytes += entry.output_bytes
                completed_count += 1
                if on_progress:
                    on_progress(completed_count, total, entry)
        except VideoCancelledError:
            entry.reset_result()
            with state_lock:
                summary.cancelled = True
                if on_progress:
                    on_progress(completed_count, total, entry)
        except Exception as exc:  # noqa: BLE001
            entry.output_path = None
            entry.output_bytes = 0
            entry.error = str(exc)
            entry.status = "failed"
            with state_lock:
                summary.failed += 1
                summary.errors.append((entry.path, str(exc)))
                completed_count += 1
                if on_progress:
                    on_progress(completed_count, total, entry)

    # Separate pools prevent long video jobs from starving lightweight image jobs
    img_pool = concurrent.futures.ThreadPoolExecutor(max_workers=img_workers) if image_jobs else None
    vid_pool = concurrent.futures.ThreadPoolExecutor(max_workers=vid_workers) if video_jobs else None
    futures: list[concurrent.futures.Future[None]] = []
    try:
        if img_pool is not None:
            for e, d in image_jobs:
                futures.append(img_pool.submit(run_image_job, e, d))
        if vid_pool is not None:
            for e, d in video_jobs:
                futures.append(vid_pool.submit(run_video_job, e, d))

        pending = set(futures)
        while pending:
            done_set, pending = concurrent.futures.wait(
                pending,
                timeout=0.1,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done_set:
                fut.result()
            if cancel_check and cancel_check():
                with state_lock:
                    summary.cancelled = True
                for fut in list(pending):
                    if fut.cancel():
                        pending.discard(fut)
                if registry is not None:
                    registry.terminate_all()
    finally:
        if img_pool is not None:
            img_pool.shutdown(wait=True, cancel_futures=True)
        if vid_pool is not None:
            vid_pool.shutdown(wait=True, cancel_futures=True)

    summary.elapsed_seconds = time.monotonic() - started
    return summary


def _short_version(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return out[0] if out else "installed"
    except (OSError, subprocess.SubprocessError):
        return "installed"


def _check_pillow() -> tuple[str, str, str]:
    try:
        import PIL

        return ("Pillow", "ok", f"v{PIL.__version__}")
    except ImportError:
        return ("Pillow", "warn", "missing")


def _check_mozjpeg() -> tuple[str, str, str]:
    mozjpeg = _find_mozjpeg()
    if mozjpeg:
        ver = _short_version([mozjpeg, "-version"])
        tag = ver.split()[2] if "version" in ver and len(ver.split()) >= 3 else "installed"
        return ("MozJPEG", "ok", f"v{tag} (trellis)" if tag and tag[0].isdigit() else ver)
    return ("MozJPEG", "warn", "Pillow JPEG fallback")


def _check_png() -> tuple[str, str, str]:
    pq = _find_pngquant()
    ox = _find_oxipng()
    if pq and ox:
        return ("PNG", "ok", "pngquant + oxipng")
    if pq:
        return ("PNG", "ok", "pngquant (no oxipng)")
    if ox:
        return ("PNG", "ok", "oxipng (no pngquant)")
    return ("PNG", "warn", "Pillow PNG fallback")


def _check_cwebp() -> tuple[str, str, str]:
    cwebp = _find_cwebp()
    if cwebp:
        out = _short_version([cwebp, "-version"])
        return ("cwebp", "ok", f"v{out} (sharpyuv)" if out != "installed" else "installed")
    return ("cwebp", "warn", "Pillow WebP fallback")


def _check_gifsicle() -> tuple[str, str, str]:
    gifsicle = _find_gifsicle()
    if gifsicle:
        ver = _short_version([gifsicle, "--version"])
        tag = ver.split()[-1] if "Gifsicle" in ver else "installed"
        return ("gifsicle", "ok", f"v{tag} (-O3 lossy)" if tag and tag[0].isdigit() else "installed")
    return ("gifsicle", "warn", "Pillow GIF fallback")


def _check_heic() -> tuple[str, str, str]:
    if sys.platform == "darwin" and shutil.which("sips"):
        return ("HEIC", "ok", "macOS sips native")
    if _find_ffmpeg():
        return ("HEIC", "ok", "ffmpeg decode")
    return ("HEIC", "warn", "no sips/ffmpeg")


def _check_ffmpeg() -> tuple[str, str, str]:
    if not _find_ffmpeg():
        return ("FFmpeg", "warn", "install for video")
    ver = ffmpeg_version()
    encs = discover_video_encoders()
    tags: list[str] = []
    if "libx265" in encs:
        tags.append("x265")
    if "libx264" in encs:
        tags.append("x264")
    if "hevc_videotoolbox" in encs or "h264_videotoolbox" in encs:
        tags.append("VT")
    if "libsvtav1" in encs:
        tags.append("AV1")
    detail = f"v{ver} ({'/'.join(tags)})" if tags else f"v{ver}"
    return ("FFmpeg", "ok", detail)


def health_checks(nerd: bool = True) -> list[tuple[str, str, str]]:
    probe_fns = (
        _check_pillow,
        _check_mozjpeg,
        _check_png,
        _check_cwebp,
        _check_gifsicle,
        _check_heic,
        _check_ffmpeg,
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(probe_fns)) as pool:
        checks = list(pool.map(lambda fn: fn(), probe_fns))

    term = os.environ.get("TERM_PROGRAM") or os.environ.get("TERM") or "terminal"
    color = os.environ.get("COLORTERM") or "256/16"
    glyph_mode = "unicode" if nerd else "ascii"
    checks.append(("terminal", "ok", f"{term} ({color}, {glyph_mode})"))
    return checks
