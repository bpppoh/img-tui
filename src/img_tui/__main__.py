from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from . import __version__
from .app import run
from .compressor import compress_batch, format_bytes, parse_user_path, scan_inputs
from .presets import (
    OUTPUT_MODES,
    PRESETS,
    TARGET_FORMATS,
    VIDEO_AUDIO_MODES,
    VIDEO_CODECS,
    VIDEO_ENCODERS,
    VIDEO_FORMATS,
    VIDEO_FPS_CAPS,
    VIDEO_MAX_HEIGHTS,
    CompressionConfig,
    preset_by_key,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="img-tui",
        description="Offline keyboard-first image & video compression TUI inspired by ytd-tui and iLoveIMG.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Optional image/video files or folders to preload into the compression queue.",
    )
    parser.add_argument(
        "--ascii",
        action="store_true",
        help="Use plain ASCII glyphs instead of Unicode block/status symbols.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    # Headless batch CLI options (deterministic: never loads persisted overwrite mode or writes config.json)
    headless = parser.add_argument_group("headless batch mode")
    headless.add_argument(
        "--headless",
        action="store_true",
        help="Run non-interactively without a TTY (for scripts, Raycast, Shortcuts, CI).",
    )
    headless.add_argument(
        "--preset",
        choices=[p.key for p in PRESETS],
        default="balanced",
        help="Preset profile for headless mode (default: balanced).",
    )
    headless.add_argument(
        "--format",
        dest="target_format",
        choices=TARGET_FORMATS,
        default=None,
        help="Image target format override (keep, webp, jpg, png).",
    )
    headless.add_argument(
        "--quality",
        type=int,
        default=None,
        help="Image quality override (10-100).",
    )
    headless.add_argument(
        "--max-dim",
        type=int,
        default=None,
        help="Image max edge in pixels (0 = original).",
    )
    headless.add_argument(
        "--output-mode",
        choices=OUTPUT_MODES,
        default="subfolder",
        help="Output mode for headless runs (default: subfolder; ignores saved TUI config).",
    )
    headless.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Custom output folder (implies --output-mode custom).",
    )
    headless.add_argument(
        "--recursive",
        action="store_true",
        help="Scan subfolders recursively in headless mode.",
    )
    headless.add_argument(
        "--keep-metadata",
        action="store_true",
        help="Preserve EXIF/ICC/video metadata instead of stripping.",
    )
    headless.add_argument(
        "--no-keep-smaller",
        action="store_true",
        help="Allow output larger than original instead of keeping original.",
    )
    headless.add_argument(
        "--video-format",
        choices=VIDEO_FORMATS,
        default="mp4",
        help="Video output container (mp4, keep, mkv).",
    )
    headless.add_argument(
        "--video-codec",
        choices=VIDEO_CODECS,
        default="hevc",
        help="Video codec (hevc [default], h264, av1).",
    )
    headless.add_argument(
        "--video-encoder",
        choices=VIDEO_ENCODERS,
        default="cpu",
        help="Video encoder engine (cpu [smallest], hw [VideoToolbox], auto).",
    )
    headless.add_argument(
        "--video-crf",
        type=int,
        default=None,
        help="Video CRF quality (14-40, lower = higher quality).",
    )
    headless.add_argument(
        "--video-max-height",
        type=int,
        choices=VIDEO_MAX_HEIGHTS,
        default=None,
        help="Video max resolution height (0=original, 1080, 720, 480).",
    )
    headless.add_argument(
        "--video-fps",
        type=int,
        choices=VIDEO_FPS_CAPS,
        default=0,
        help="Cap video frame rate (0=original, 30, 24).",
    )
    headless.add_argument(
        "--video-audio",
        choices=VIDEO_AUDIO_MODES,
        default="aac_128k",
        help="Video audio mode (aac_128k, aac_96k, copy, mute).",
    )
    headless.add_argument(
        "--target-mb",
        type=float,
        default=0.0,
        help="Video target file size in MB (0 = CRF quality mode).",
    )
    headless.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON summary in headless mode.",
    )
    return parser


def _run_headless(args: argparse.Namespace) -> int:
    if not args.paths:
        print("Error: --headless requires at least one input file or folder path.", file=sys.stderr)
        return 2

    cfg = CompressionConfig.from_preset(preset_by_key(args.preset))
    if args.target_format is not None:
        cfg.target_format = args.target_format
    if args.quality is not None:
        cfg.quality = max(10, min(100, args.quality))
        cfg.lossless_webp = False
    if args.max_dim is not None:
        cfg.max_dimension = max(0, args.max_dim)
    cfg.output_mode = args.output_mode
    if args.output_dir:
        cfg.custom_output_dir = parse_user_path(args.output_dir)
        cfg.output_mode = "custom"
    cfg.recursive = bool(args.recursive)
    if args.keep_metadata:
        cfg.strip_metadata = False
    if args.no_keep_smaller:
        cfg.keep_smaller = False

    cfg.video_format = args.video_format
    cfg.video_codec = args.video_codec
    cfg.video_encoder = args.video_encoder
    if args.video_crf is not None:
        cfg.video_crf = max(14, min(40, args.video_crf))
    if args.video_max_height is not None:
        cfg.video_max_height = args.video_max_height
    cfg.video_fps = args.video_fps
    cfg.video_audio = args.video_audio
    target_mb = float(args.target_mb)
    if not math.isfinite(target_mb) or target_mb < 0.0 or target_mb > 10000.0:
        print("Error: --target-mb must be a finite number between 0 and 10000.", file=sys.stderr)
        return 2
    cfg.video_target_mb = target_mb

    input_paths: list[Path] = [parse_user_path(p) for p in args.paths]
    entries = scan_inputs(
        input_paths,
        recursive=cfg.recursive,
        skip_dir_names=("compressed", cfg.subfolder_name),
    )
    if not entries:
        if args.json_output:
            print(json.dumps({"total_files": 0, "succeeded": 0, "failed": 0, "files": []}))
        else:
            print("No supported image or video files found.", file=sys.stderr)
        return 1

    summary = compress_batch(entries, cfg)

    if args.json_output:
        payload = {
            "total_files": summary.total_files,
            "succeeded": summary.succeeded,
            "kept_original": summary.kept_original,
            "failed": summary.failed,
            "total_before_bytes": summary.total_before_bytes,
            "total_after_bytes": summary.total_after_bytes,
            "saved_bytes": summary.saved_bytes,
            "saved_percent": round(summary.saved_percent, 2),
            "elapsed_seconds": round(summary.elapsed_seconds, 3),
            "files": [
                {
                    "path": str(e.path),
                    "media_type": e.media_type,
                    "status": e.status,
                    "before_bytes": e.size_bytes,
                    "after_bytes": e.output_bytes,
                    "output_path": str(e.output_path) if e.output_path else None,
                    "kept_original": e.kept_original,
                    "note": e.note,
                    "error": e.error,
                }
                for e in entries
            ],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for e in entries:
            if e.status == "done":
                pct = e.saved_percent
                sign = "-" if pct >= 0 else "+"
                print(
                    f"[OK] {e.path.name}: {format_bytes(e.size_bytes)} -> "
                    f"{format_bytes(e.output_bytes)} ({sign}{abs(pct):.1f}%)  {e.note}"
                )
            else:
                print(f"[ERR] {e.path.name}: {e.error}", file=sys.stderr)
        print(
            f"Summary: {summary.succeeded}/{summary.total_files} ok, {summary.failed} failed | "
            f"{format_bytes(summary.total_before_bytes)} -> {format_bytes(summary.total_after_bytes)} "
            f"(saved {format_bytes(summary.saved_bytes)}, {summary.saved_percent:.1f}%) in {summary.elapsed_seconds:.2f}s"
        )

    return 0 if summary.failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.headless:
        return _run_headless(args)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("img-tui requires an interactive terminal (TTY). Use --headless for non-interactive runs.")
    run(initial_paths=args.paths, ascii_only=args.ascii)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
