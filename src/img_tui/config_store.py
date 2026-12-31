from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .presets import (
    OUTPUT_MODES,
    PRESETS,
    VIDEO_AUDIO_MODES,
    VIDEO_CODECS,
    VIDEO_ENCODERS,
    VIDEO_FORMATS,
    VIDEO_FPS_CAPS,
    VIDEO_MAX_HEIGHTS,
    CompressionConfig,
)

logger = logging.getLogger(__name__)

CONFIG_VERSION = 1
_VALID_PRESET_KEYS = frozenset(p.key for p in PRESETS)


def resolve_config_path() -> Path:
    """Resolve config.json honoring XDG Base Directory Specification."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        xdg_path = Path(xdg)
        if xdg_path.is_absolute():
            return xdg_path / "img-tui" / "config.json"
    return Path.home() / ".config" / "img-tui" / "config.json"


def sanitize_subfolder_name(value: Any, default: str = "compressed") -> str:
    """Reject traversal or current-dir values that could turn subfolder into overwrite."""
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned.startswith(".")
    ):
        return default
    return cleaned


def sanitize_suffix(value: Any, default: str = "_compressed") -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        return default
    return cleaned


def load_persisted_config(
    config: CompressionConfig,
    path: Path | None = None,
) -> str:
    """Load persisted sticky preferences onto `config` and return validated `last_preset`."""
    cfg_path = path or resolve_config_path()
    try:
        raw = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("Config load skipped (%s): %s", cfg_path, exc)
        return config.preset_key

    if not isinstance(data, dict):
        return config.preset_key

    out_mode = data.get("output_mode")
    if isinstance(out_mode, str) and out_mode in OUTPUT_MODES:
        config.output_mode = out_mode

    custom_dir = data.get("custom_output_dir")
    if isinstance(custom_dir, str) and custom_dir.strip() and "\x00" not in custom_dir:
        config.custom_output_dir = Path(custom_dir).expanduser()

    config.subfolder_name = sanitize_subfolder_name(
        data.get("subfolder_name", config.subfolder_name),
        default=config.subfolder_name,
    )
    config.suffix = sanitize_suffix(
        data.get("suffix", config.suffix),
        default=config.suffix,
    )

    for bool_field in ("strip_metadata", "keep_smaller", "recursive"):
        val = data.get(bool_field)
        if isinstance(val, bool):
            setattr(config, bool_field, val)

    v_fmt = data.get("video_format")
    if isinstance(v_fmt, str) and v_fmt in VIDEO_FORMATS:
        config.video_format = v_fmt

    v_codec = data.get("video_codec")
    if isinstance(v_codec, str) and v_codec in VIDEO_CODECS:
        config.video_codec = v_codec

    v_enc = data.get("video_encoder")
    if isinstance(v_enc, str) and v_enc in VIDEO_ENCODERS:
        config.video_encoder = v_enc

    v_audio = data.get("video_audio")
    if isinstance(v_audio, str) and v_audio in VIDEO_AUDIO_MODES:
        config.video_audio = v_audio

    v_crf = data.get("video_crf")
    if isinstance(v_crf, int) and not isinstance(v_crf, bool):
        config.video_crf = max(14, min(40, v_crf))

    v_mh = data.get("video_max_height")
    if isinstance(v_mh, int) and not isinstance(v_mh, bool) and v_mh in VIDEO_MAX_HEIGHTS:
        config.video_max_height = v_mh

    v_fps = data.get("video_fps")
    if isinstance(v_fps, int) and not isinstance(v_fps, bool) and v_fps in VIDEO_FPS_CAPS:
        config.video_fps = v_fps

    v_mb = data.get("video_target_mb")
    if isinstance(v_mb, (int, float)) and not isinstance(v_mb, bool):
        mb = float(v_mb)
        if 0.0 <= mb <= 10000.0:
            config.video_target_mb = mb

    last_preset = data.get("last_preset")
    if isinstance(last_preset, str) and last_preset in _VALID_PRESET_KEYS:
        return last_preset
    return config.preset_key


def save_persisted_config(
    config: CompressionConfig,
    last_preset: str | None = None,
    path: Path | None = None,
) -> bool:
    """Persist sticky user preferences atomically; swallow OSError (e.g. sandboxed environments)."""
    cfg_path = path or resolve_config_path()
    preset_key = last_preset if last_preset in _VALID_PRESET_KEYS else config.preset_key
    if preset_key not in _VALID_PRESET_KEYS:
        preset_key = "balanced"

    payload = {
        "version": CONFIG_VERSION,
        "last_preset": preset_key,
        "output_mode": config.output_mode if config.output_mode in OUTPUT_MODES else "subfolder",
        "custom_output_dir": str(config.custom_output_dir),
        "subfolder_name": sanitize_subfolder_name(config.subfolder_name),
        "suffix": sanitize_suffix(config.suffix),
        "strip_metadata": bool(config.strip_metadata),
        "keep_smaller": bool(config.keep_smaller),
        "recursive": bool(config.recursive),
        "video_format": config.video_format if config.video_format in VIDEO_FORMATS else "mp4",
        "video_codec": config.video_codec if config.video_codec in VIDEO_CODECS else "hevc",
        "video_encoder": config.video_encoder if config.video_encoder in VIDEO_ENCODERS else "cpu",
        "video_crf": max(14, min(40, int(config.video_crf))),
        "video_max_height": int(config.video_max_height),
        "video_fps": int(config.video_fps),
        "video_audio": config.video_audio if config.video_audio in VIDEO_AUDIO_MODES else "aac_128k",
        "video_target_mb": max(0.0, float(config.video_target_mb)),
    }
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    tmp_name: str | None = None
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".config_",
            suffix=".tmp",
            dir=str(cfg_path.parent),
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_name, 0o644)
        except OSError:
            pass
        os.replace(tmp_name, cfg_path)
        return True
    except OSError as exc:
        logger.debug("Config save skipped (%s): %s", cfg_path, exc)
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return False
