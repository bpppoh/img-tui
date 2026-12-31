from __future__ import annotations

import functools
import json
import logging
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import MediaEntry
from .presets import CompressionConfig

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".avi",
    ".m4v",
    ".ts",
    ".mts",
}

_MP4_FAMILY_EXTS = {".mp4", ".mov", ".m4v"}
_MP4_COMPATIBLE_AUDIO = {"aac", "mp3", "ac3", "eac3", "alac"}
_HDR_TRANSFERS = {"arib-std-b67", "smpte2084"}


class VideoCancelledError(RuntimeError):
    """Raised when an active FFmpeg job is aborted by user cancellation."""


class ActiveProcessRegistry:
    """Tracks live child processes and temp artifacts so cancel/Ctrl+C leaves zero orphans."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen[Any]] = set()
        self._temp_paths: set[Path] = set()

    def register_process(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.add(proc)

    def unregister_process(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.discard(proc)

    def register_temp(self, path: Path) -> None:
        with self._lock:
            self._temp_paths.add(path)

    def unregister_temp(self, path: Path) -> None:
        with self._lock:
            self._temp_paths.discard(path)

    def terminate_all(self, grace_sec: float = 0.4) -> None:
        with self._lock:
            procs = list(self._procs)
            temps = list(self._temp_paths)

        for proc in procs:
            if proc.poll() is not None:
                continue
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass

        for proc in procs:
            if proc.poll() is not None:
                continue
            try:
                proc.wait(timeout=grace_sec)
            except subprocess.TimeoutExpired:
                try:
                    if os.name != "nt":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass

        for p in temps:
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                elif p.exists():
                    p.unlink()
            except OSError:
                pass


def is_supported_video(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS and not path.name.startswith(".")


@functools.lru_cache(maxsize=1)
def _find_ffmpeg() -> str | None:
    for candidate in ("ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        hit = shutil.which(candidate)
        if hit:
            return hit
    return None


@functools.lru_cache(maxsize=1)
def _find_ffprobe() -> str | None:
    for candidate in ("ffprobe", "/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe"):
        hit = shutil.which(candidate)
        if hit:
            return hit
    return None


@functools.lru_cache(maxsize=1)
def discover_video_encoders() -> frozenset[str]:
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return frozenset()
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        found: set[str] = set()
        for line in proc.stdout.splitlines():
            m = re.match(r"^\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+([A-Za-z0-9_\-]+)\s+", line)
            if m:
                found.add(m.group(1))
        return frozenset(found)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("discover_video_encoders failed: %s", exc)
        return frozenset()


@functools.lru_cache(maxsize=1)
def discover_video_filters() -> frozenset[str]:
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return frozenset()
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-filters"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        found: set[str] = set()
        for line in proc.stdout.splitlines():
            m = re.match(r"^\s*[T\.][S\.][C\.]\s+([A-Za-z0-9_\-]+)\s+", line)
            if m:
                found.add(m.group(1))
        return frozenset(found)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("discover_video_filters failed: %s", exc)
        return frozenset()


@functools.lru_cache(maxsize=1)
def ffmpeg_version() -> str:
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return ""
    try:
        proc = subprocess.run(
            [ffmpeg, "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        first = (proc.stdout or proc.stderr or "").strip().splitlines()
        if first:
            parts = first[0].split()
            if len(parts) >= 3 and parts[0].lower() == "ffmpeg" and parts[1].lower() == "version":
                return parts[2]
            return first[0][:24]
    except (OSError, subprocess.SubprocessError):
        pass
    return "installed"


def clear_video_caches() -> None:
    _find_ffmpeg.cache_clear()
    _find_ffprobe.cache_clear()
    discover_video_encoders.cache_clear()
    discover_video_filters.cache_clear()
    ffmpeg_version.cache_clear()


def _parse_rate(rate_str: str | None) -> float:
    if not rate_str or rate_str in {"0/0", "N/A"}:
        return 0.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
            return num / den if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


def _stream_rotation(stream: dict[str, Any]) -> int:
    tags = stream.get("tags") or {}
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            return int(float(str(tags["rotate"])))
        except ValueError:
            pass
    side_data = stream.get("side_data_list") or []
    if isinstance(side_data, list):
        for item in side_data:
            if isinstance(item, dict) and "rotation" in item:
                try:
                    return int(float(str(item["rotation"])))
                except ValueError:
                    pass
    return 0


def probe_video(path: Path) -> dict[str, Any]:
    """Probe video stream metadata via ffprobe, respecting display rotation and HDR tags."""
    info: dict[str, Any] = {
        "width": 0,
        "height": 0,
        "duration_sec": 0.0,
        "fps": 0.0,
        "video_codec": "",
        "audio_codec": "",
        "bitrate_bps": 0,
        "pix_fmt": "",
        "color_transfer": "",
        "color_primaries": "",
        "color_space": "",
        "is_10bit": False,
        "is_hdr": False,
    }
    ffprobe = _find_ffprobe()
    if not ffprobe:
        return info
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return info
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("probe_video failed for %s: %s", path, exc)
        return info

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    # Prefer real video tracks over embedded cover-art thumbnails (attached_pic == 1)
    v_stream = next(
        (s for s in video_streams if not (s.get("disposition") or {}).get("attached_pic")),
        video_streams[0] if video_streams else None,
    )
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if v_stream:
        w = int(v_stream.get("width") or 0)
        h = int(v_stream.get("height") or 0)
        rot = _stream_rotation(v_stream)
        if abs(rot) % 180 == 90:
            w, h = h, w
        info["width"] = w
        info["height"] = h
        info["video_codec"] = str(v_stream.get("codec_name") or "")
        info["pix_fmt"] = str(v_stream.get("pix_fmt") or "")
        info["color_transfer"] = str(v_stream.get("color_transfer") or "")
        info["color_primaries"] = str(v_stream.get("color_primaries") or "")
        info["color_space"] = str(v_stream.get("color_space") or "")
        pf_lower = info["pix_fmt"].lower()
        info["is_10bit"] = bool(
            re.search(r"(?:p010|p210|p410|(?:10|12)(?:le|be)?$)", pf_lower)
        )
        info["is_hdr"] = info["color_transfer"].lower() in _HDR_TRANSFERS
        fps = _parse_rate(v_stream.get("avg_frame_rate"))
        if fps <= 0:
            fps = _parse_rate(v_stream.get("r_frame_rate"))
        info["fps"] = fps

    if a_stream:
        info["audio_codec"] = str(a_stream.get("codec_name") or "")

    dur_raw = fmt.get("duration") or (v_stream.get("duration") if v_stream else None)
    if dur_raw not in (None, "N/A"):
        try:
            info["duration_sec"] = max(0.0, float(dur_raw))
        except ValueError:
            pass

    br_raw = fmt.get("bit_rate") or (v_stream.get("bit_rate") if v_stream else None)
    if br_raw not in (None, "N/A"):
        try:
            info["bitrate_bps"] = max(0, int(float(br_raw)))
        except ValueError:
            pass

    return info


def _is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}


def crf_to_videotoolbox_q(crf: int) -> int:
    """Map CRF (lower=better, 14..40) onto VideoToolbox -q:v (higher=better, 1..100)."""
    clamped = max(14, min(40, crf))
    # CRF 19 -> 74, CRF 24 -> 62, CRF 29 -> 49, CRF 34 -> 37
    q = round(120 - clamped * 2.45)
    return max(25, min(88, q))


def select_video_encoder(
    codec: str,
    engine: str,
    available: frozenset[str],
) -> tuple[str, bool]:
    """Choose the concrete FFmpeg encoder and whether it is Apple VideoToolbox hardware."""
    can_vt_q = _is_apple_silicon()
    want_hw = engine == "hw"

    if codec == "av1":
        if "libsvtav1" in available:
            return "libsvtav1", False
        if "libx265" in available:
            return "libx265", False
        if "libx264" in available:
            return "libx264", False
        raise RuntimeError("No supported video encoder found in ffmpeg (need libsvtav1, libx265, or libx264).")

    if codec == "hevc":
        if want_hw and can_vt_q and "hevc_videotoolbox" in available:
            return "hevc_videotoolbox", True
        if "libx265" in available:
            return "libx265", False
        if can_vt_q and "hevc_videotoolbox" in available:
            return "hevc_videotoolbox", True
        if "libx264" in available:
            return "libx264", False
        raise RuntimeError("No HEVC/H.264 encoder found in ffmpeg.")

    # h264
    if want_hw and can_vt_q and "h264_videotoolbox" in available:
        return "h264_videotoolbox", True
    if "libx264" in available:
        return "libx264", False
    if can_vt_q and "h264_videotoolbox" in available:
        return "h264_videotoolbox", True
    raise RuntimeError("No H.264 encoder found in ffmpeg.")


def compute_video_target_size(
    src_w: int,
    src_h: int,
    max_height: int,
) -> tuple[int, int, bool]:
    """Orientation-agnostic bounding box downscale (never upscale) with even dimensions."""
    if src_w <= 0 or src_h <= 0:
        return 0, 0, False

    resized = False
    target_w, target_h = src_w, src_h
    if max_height > 0:
        max_long = round(max_height * 16 / 9)
        if src_w >= src_h:
            box_w, box_h = max_long, max_height
        else:
            box_w, box_h = max_height, max_long
        scale = min(box_w / src_w, box_h / src_h)
        if scale < 1.0:
            target_w = max(2, int(src_w * scale))
            target_h = max(2, int(src_h * scale))
            resized = True

    even_w = max(2, target_w - (target_w % 2))
    even_h = max(2, target_h - (target_h % 2))
    return even_w, even_h, resized


def _resolve_audio_args(
    entry: MediaEntry,
    out_ext: str,
    audio_mode: str,
    available_encoders: frozenset[str],
    bitrate_override_kbps: int | None = None,
) -> tuple[list[str], int]:
    """Return ffmpeg audio arguments and effective audio bitrate in bps."""
    if not entry.audio_codec or audio_mode == "mute":
        return ["-an"], 0

    if audio_mode == "copy" and bitrate_override_kbps is None:
        a_codec = entry.audio_codec.lower()
        if out_ext == ".mkv" or (out_ext in _MP4_FAMILY_EXTS and a_codec in _MP4_COMPATIBLE_AUDIO):
            return ["-c:a", "copy"], 128_000
        # Incompatible audio codec (e.g. PCM in .mov -> .mp4): fall back to AAC transcode

    kbps = bitrate_override_kbps if bitrate_override_kbps is not None else (96 if audio_mode == "aac_96k" else 128)
    aac_enc = "aac_at" if "aac_at" in available_encoders else "aac"
    return ["-c:a", aac_enc, "-b:a", f"{kbps}k"], kbps * 1000


def _compute_target_bitrates(
    target_mb: float,
    duration_sec: float,
    has_audio: bool,
    audio_mode: str,
) -> tuple[int, int | None]:
    """Calculate (video_bps, audio_kbps_override) for target file size in MB."""
    if duration_sec <= 0.1:
        raise RuntimeError("Cannot use Target MB mode: video duration is unknown.")

    usable_bits = target_mb * 1024 * 1024 * 8 * 0.95
    total_bps = usable_bits / duration_sec

    if not has_audio or audio_mode == "mute":
        video_bps = int(total_bps)
        if video_bps < 45_000:
            min_mb = (45_000 * duration_sec) / (1024 * 1024 * 8 * 0.95)
            raise RuntimeError(f"Target {target_mb:g} MB is too small for this clip (min ~{min_mb:.1f} MB).")
        return video_bps, None

    default_audio_kbps = 96 if audio_mode == "aac_96k" else 128
    candidates = [k for k in (default_audio_kbps, 96, 64, 48) if k <= default_audio_kbps]
    seen: list[int] = []
    for c in candidates:
        if c not in seen:
            seen.append(c)

    for audio_kbps in seen:
        video_bps = int(total_bps - audio_kbps * 1000)
        if video_bps >= 45_000:
            return video_bps, audio_kbps

    min_mb = ((45_000 + 48_000) * duration_sec) / (1024 * 1024 * 8 * 0.95)
    raise RuntimeError(f"Target {target_mb:g} MB is too small for this clip (min ~{min_mb:.1f} MB).")


def _escape_x265_param_path(path: Path) -> str:
    return (
        str(path)
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("=", "\\=")
    )


def _run_ffmpeg_with_progress(
    cmd: list[str],
    duration_sec: float,
    progress_range: tuple[float, float],
    on_progress: Callable[[float, str], None] | None,
    cancel_check: Callable[[], bool] | None,
    registry: ActiveProcessRegistry | None,
) -> None:
    """Run FFmpeg with deadlock-free stderr temp file and live -progress pipe:1 parsing."""
    if cancel_check and cancel_check():
        raise VideoCancelledError("Cancelled by user")

    p_start, p_end = progress_range
    dur_us = max(1.0, duration_sec * 1_000_000.0) if duration_sec > 0 else 0.0
    last_speed = ""
    last_pct = p_start

    with tempfile.TemporaryFile(mode="w+b") as err_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_file,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        if registry is not None:
            registry.register_process(proc)
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if cancel_check and cancel_check():
                    if registry is not None:
                        registry.terminate_all()
                    else:
                        proc.terminate()
                    raise VideoCancelledError("Cancelled by user")
                line = raw_line.strip()
                if not line or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k == "speed" and v and v != "N/A":
                    last_speed = v.strip()
                elif k == "out_time_us" and dur_us > 0 and v not in {"N/A", ""}:
                    try:
                        val_us = int(v)
                    except ValueError:
                        continue
                    if val_us >= 0:
                        frac = max(0.0, min(1.0, val_us / dur_us))
                        last_pct = p_start + (p_end - p_start) * frac
                elif k == "progress" and on_progress:
                    if v == "end":
                        on_progress(p_end, last_speed)
                    else:
                        on_progress(last_pct, last_speed)
            rc = proc.wait()
            if cancel_check and cancel_check():
                raise VideoCancelledError("Cancelled by user")
            if rc != 0:
                err_file.seek(0)
                err_tail = err_file.read().decode("utf-8", errors="replace").strip()
                lines = [ln.strip() for ln in err_tail.splitlines() if ln.strip()]
                msg = lines[-1] if lines else f"ffmpeg exited with code {rc}"
                raise RuntimeError(msg[:240])
        finally:
            if registry is not None:
                registry.unregister_process(proc)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.SubprocessError):
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except (OSError, subprocess.SubprocessError):
                        pass


def _copy_file_atomic(src: Path, dest: Path) -> None:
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


def _apply_normal_permissions(target: Path, src: Path) -> None:
    try:
        src_mode = stat.S_IMODE(src.stat().st_mode)
        os.chmod(target, (src_mode & 0o666) | 0o600)
    except OSError:
        try:
            os.chmod(target, 0o644)
        except OSError:
            pass


def compress_video(
    entry: MediaEntry,
    config: CompressionConfig,
    dest_path: Path,
    on_video_progress: Callable[[float, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    registry: ActiveProcessRegistry | None = None,
) -> MediaEntry:
    """Compress a video using FFmpeg (HEVC libx265 default, H.264, AV1, or Apple VideoToolbox)."""
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("FFmpeg not found. Install ffmpeg (`brew install ffmpeg`) to compress videos.")

    src = entry.path
    if entry.width <= 0 or entry.duration_sec <= 0:
        probed = probe_video(src)
        if probed["width"] > 0:
            entry.width = probed["width"]
            entry.height = probed["height"]
        if probed["duration_sec"] > 0:
            entry.duration_sec = probed["duration_sec"]
        if probed["fps"] > 0:
            entry.fps = probed["fps"]
        if probed["video_codec"]:
            entry.video_codec = probed["video_codec"]
        if probed["audio_codec"]:
            entry.audio_codec = probed["audio_codec"]
        if probed["bitrate_bps"] > 0:
            entry.bitrate_bps = probed["bitrate_bps"]
        entry.pix_fmt = probed["pix_fmt"]
        entry.color_transfer = probed["color_transfer"]
        entry.color_primaries = probed["color_primaries"]
        entry.color_space = probed["color_space"]
        entry.is_10bit = bool(probed["is_10bit"])
        entry.is_hdr = bool(probed["is_hdr"])

    available_encoders = discover_video_encoders()
    available_filters = discover_video_filters()
    out_ext = dest_path.suffix.lower() or ".mp4"
    same_container = out_ext == entry.ext.lower()

    target_w, target_h, resized = compute_video_target_size(
        entry.width, entry.height, config.video_max_height
    )
    fps_capped = config.video_fps > 0 and entry.fps > (config.video_fps + 0.5)

    # Short-circuit Target-MB mode when source is already under target size and no transform requested
    if (
        config.video_target_mb > 0
        and config.keep_smaller
        and same_container
        and not resized
        and not fps_capped
        and config.video_audio != "mute"
        and entry.size_bytes <= int(config.video_target_mb * 1024 * 1024)
    ):
        _copy_file_atomic(src, dest_path)
        entry.output_path = dest_path
        entry.output_bytes = entry.size_bytes
        entry.kept_original = True
        entry.progress_pct = 100.0
        entry.error = ""
        entry.note = f"already <= {config.video_target_mb:g} MB (kept original)"
        entry.status = "done"
        return entry

    encoder_name, is_hw = select_video_encoder(config.video_codec, config.video_encoder, available_encoders)
    notes: list[str] = []

    # Build video filter graph
    vf_chain: list[str] = []
    if resized and target_w > 0 and target_h > 0:
        vf_chain.append(f"scale={target_w}:{target_h}:flags=lanczos")
    elif entry.width > 0 and entry.height > 0 and ((entry.width % 2 != 0) or (entry.height % 2 != 0)) or entry.width <= 0:
        vf_chain.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    if fps_capped:
        vf_chain.append(f"fps={config.video_fps}")

    # Pixel format & 10-bit / HDR handling
    color_args: list[str] = []
    pix_fmt_args: list[str] = []
    keep_10bit = entry.is_hdr or entry.is_10bit
    if keep_10bit and encoder_name in {"libx265", "hevc_videotoolbox", "libsvtav1"}:
        if encoder_name == "hevc_videotoolbox":
            pix_fmt_args = ["-profile:v", "main10", "-pix_fmt", "p010le"]
        else:
            pix_fmt_args = ["-pix_fmt", "yuv420p10le"]
        if entry.color_primaries and entry.color_primaries != "unknown":
            color_args.extend(["-color_primaries", entry.color_primaries])
        if entry.color_transfer and entry.color_transfer != "unknown":
            color_args.extend(["-color_trc", entry.color_transfer])
        if entry.color_space and entry.color_space != "unknown":
            color_args.extend(["-colorspace", entry.color_space])
    elif entry.is_hdr:
        # Actual PQ/HLG HDR clip forced into 8-bit H.264
        if "zscale" in available_filters and "tonemap" in available_filters:
            vf_chain.append(
                "zscale=t=linear:npl=100,format=gbrpf32le,"
                "tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
            )
            color_args = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
        else:
            pix_fmt_args = ["-pix_fmt", "yuv420p"]
            notes.append("HDR->8bit (HEVC keeps HDR)")
    else:
        pix_fmt_args = ["-pix_fmt", "yuv420p"]

    common_in = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
        str(src),
        "-map",
        "0:V:0",
    ]
    if entry.audio_codec and config.video_audio != "mute":
        common_in.extend(["-map", "0:a:0?"])

    vf_args: list[str] = ["-vf", ",".join(vf_chain)] if vf_chain else []
    if fps_capped:
        vf_args.extend(["-fps_mode", "vfr"])

    meta_args: list[str] = ["-map_metadata", "-1", "-map_chapters", "-1"] if config.strip_metadata else []
    tag_args: list[str] = []
    if encoder_name in {"libx265", "hevc_videotoolbox"} and out_ext in _MP4_FAMILY_EXTS:
        tag_args = ["-tag:v", "hvc1"]
    faststart_args: list[str] = ["-movflags", "+faststart"] if out_ext in _MP4_FAMILY_EXTS else []

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_out_str = tempfile.mkstemp(prefix=".imgtui_", suffix=out_ext, dir=str(dest_path.parent))
    os.close(fd)
    tmp_out = Path(tmp_out_str)
    if registry is not None:
        registry.register_temp(tmp_out)

    try:
        if config.video_target_mb > 0:
            video_bps, audio_kbps_override = _compute_target_bitrates(
                config.video_target_mb,
                entry.duration_sec,
                has_audio=bool(entry.audio_codec),
                audio_mode=config.video_audio,
            )
            audio_args, _ = _resolve_audio_args(
                entry,
                out_ext,
                config.video_audio,
                available_encoders,
                bitrate_override_kbps=audio_kbps_override,
            )
            v_kbps = max(45, video_bps // 1000)

            if is_hw or encoder_name == "libsvtav1":
                if is_hw:
                    # VideoToolbox doesn't support 2-pass stats; use 1-pass constrained ABR
                    rate_args = [
                        "-c:v",
                        encoder_name,
                        "-allow_sw",
                        "1",
                        "-b:v",
                        f"{int(v_kbps * 0.92)}k",
                        "-maxrate",
                        f"{int(v_kbps * 1.05)}k",
                        "-bufsize",
                        f"{max(200, int(v_kbps * 2))}k",
                    ]
                else:
                    # SVT-AV1 forbids -maxrate in VBR (-b:v) mode
                    rate_args = [
                        "-c:v",
                        "libsvtav1",
                        "-preset",
                        "7",
                        "-b:v",
                        f"{int(v_kbps * 0.92)}k",
                    ]
                cmd = [
                    *common_in,
                    *vf_args,
                    *rate_args,
                    *pix_fmt_args,
                    *color_args,
                    *tag_args,
                    *audio_args,
                    *meta_args,
                    *faststart_args,
                    str(tmp_out),
                ]
                _run_ffmpeg_with_progress(
                    cmd, entry.duration_sec, (0.0, 100.0), on_video_progress, cancel_check, registry
                )
            else:
                # Software 2-pass in isolated temp dir (zero CWD pollution)
                with tempfile.TemporaryDirectory(prefix="imgtui_2pass_") as pass_dir:
                    pass_dir_path = Path(pass_dir)
                    if registry is not None:
                        registry.register_temp(pass_dir_path)
                    try:
                        null_sink = "NUL" if os.name == "nt" else "/dev/null"
                        if encoder_name == "libx265":
                            stats_path = pass_dir_path / "x265.stats"
                            esc_stats = _escape_x265_param_path(stats_path)
                            p1_enc = [
                                "-c:v",
                                "libx265",
                                "-preset",
                                "medium",
                                "-b:v",
                                f"{v_kbps}k",
                                "-x265-params",
                                f"log-level=error:pass=1:stats={esc_stats}",
                            ]
                            p2_enc = [
                                "-c:v",
                                "libx265",
                                "-preset",
                                "medium",
                                "-b:v",
                                f"{v_kbps}k",
                                "-x265-params",
                                f"log-level=error:pass=2:stats={esc_stats}",
                            ]
                        else:
                            passlog = str(pass_dir_path / "passlog")
                            p1_enc = [
                                "-c:v",
                                "libx264",
                                "-preset",
                                "medium",
                                "-b:v",
                                f"{v_kbps}k",
                                "-pass",
                                "1",
                                "-passlogfile",
                                passlog,
                            ]
                            p2_enc = [
                                "-c:v",
                                "libx264",
                                "-preset",
                                "medium",
                                "-b:v",
                                f"{v_kbps}k",
                                "-pass",
                                "2",
                                "-passlogfile",
                                passlog,
                            ]

                        cmd_p1 = [
                            *common_in,
                            *vf_args,
                            *p1_enc,
                            *pix_fmt_args,
                            *color_args,
                            "-an",
                            "-f",
                            "null",
                            null_sink,
                        ]
                        _run_ffmpeg_with_progress(
                            cmd_p1, entry.duration_sec, (0.0, 45.0), on_video_progress, cancel_check, registry
                        )

                        cmd_p2 = [
                            *common_in,
                            *vf_args,
                            *p2_enc,
                            *pix_fmt_args,
                            *color_args,
                            *tag_args,
                            *audio_args,
                            *meta_args,
                            *faststart_args,
                            str(tmp_out),
                        ]
                        _run_ffmpeg_with_progress(
                            cmd_p2, entry.duration_sec, (45.0, 100.0), on_video_progress, cancel_check, registry
                        )
                    finally:
                        if registry is not None:
                            registry.unregister_temp(pass_dir_path)
            notes.insert(0, f"{encoder_name} ~{config.video_target_mb:g}MB")
        else:
            audio_args, _ = _resolve_audio_args(
                entry,
                out_ext,
                config.video_audio,
                available_encoders,
            )
            crf = max(14, min(40, int(config.video_crf)))
            if is_hw:
                vt_q = crf_to_videotoolbox_q(crf)
                enc_args = ["-c:v", encoder_name, "-allow_sw", "1", "-q:v", str(vt_q)]
                notes.insert(0, f"{encoder_name} q={vt_q}")
            elif encoder_name == "libx265":
                enc_args = [
                    "-c:v",
                    "libx265",
                    "-preset",
                    "medium",
                    "-crf",
                    str(crf),
                    "-x265-params",
                    "log-level=error",
                ]
                notes.insert(0, f"libx265 CRF {crf}")
            elif encoder_name == "libsvtav1":
                av1_crf = max(18, min(50, crf + 6))
                enc_args = ["-c:v", "libsvtav1", "-preset", "7", "-crf", str(av1_crf)]
                notes.insert(0, f"SVT-AV1 CRF {av1_crf}")
            else:
                enc_args = ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf)]
                notes.insert(0, f"libx264 CRF {crf}")

            cmd = [
                *common_in,
                *vf_args,
                *enc_args,
                *pix_fmt_args,
                *color_args,
                *tag_args,
                *audio_args,
                *meta_args,
                *faststart_args,
                str(tmp_out),
            ]
            _run_ffmpeg_with_progress(
                cmd, entry.duration_sec, (0.0, 100.0), on_video_progress, cancel_check, registry
            )

        if not tmp_out.exists() or tmp_out.stat().st_size <= 0:
            raise RuntimeError("FFmpeg produced an empty video output.")

        out_size = tmp_out.stat().st_size
        if (
            config.keep_smaller
            and same_container
            and not resized
            and not fps_capped
            and config.video_target_mb <= 0
            and config.video_audio != "mute"
            and out_size >= entry.size_bytes
        ):
            try:
                tmp_out.unlink()
            except OSError:
                pass
            _copy_file_atomic(src, dest_path)
            entry.output_path = dest_path
            entry.output_bytes = entry.size_bytes
            entry.kept_original = True
            entry.progress_pct = 100.0
            entry.error = ""
            entry.note = "already optimal (kept original)"
            entry.status = "done"
            return entry

        _apply_normal_permissions(tmp_out, src)
        os.replace(tmp_out, dest_path)
        entry.output_path = dest_path
        entry.output_bytes = out_size
        entry.kept_original = False
        entry.progress_pct = 100.0
        entry.error = ""
        if resized and target_w > 0 and target_h > 0:
            notes.append(f"{entry.width}x{entry.height}->{target_w}x{target_h}")
        entry.note = ", ".join(notes)
        entry.status = "done"
        return entry
    except BaseException:
        try:
            if tmp_out.exists():
                tmp_out.unlink()
        except OSError:
            pass
        raise
    finally:
        if registry is not None:
            registry.unregister_temp(tmp_out)
