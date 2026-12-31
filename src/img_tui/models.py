from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class MediaEntry:
    path: Path
    size_bytes: int
    ext: str
    width: int = 0
    height: int = 0
    mode: str = ""
    media_type: str = "image"  # image | video
    duration_sec: float = 0.0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    bitrate_bps: int = 0
    color_transfer: str = ""
    color_primaries: str = ""
    color_space: str = ""
    pix_fmt: str = ""
    is_10bit: bool = False
    is_hdr: bool = False
    selected: bool = True
    status: str = "pending"  # pending | running | done | skipped | failed
    output_path: Path | None = None
    output_bytes: int = 0
    kept_original: bool = False
    error: str = ""
    note: str = ""
    progress_pct: float = 0.0
    speed_x: str = ""

    @property
    def is_video(self) -> bool:
        return self.media_type == "video"

    @property
    def saved_bytes(self) -> int:
        if self.status != "done" or self.output_bytes <= 0:
            return 0
        return self.size_bytes - self.output_bytes

    @property
    def saved_percent(self) -> float:
        if self.status != "done" or self.size_bytes <= 0 or self.output_bytes <= 0:
            return 0.0
        return ((self.size_bytes - self.output_bytes) / self.size_bytes) * 100.0

    def reset_result(self) -> None:
        self.status = "pending"
        self.output_path = None
        self.output_bytes = 0
        self.kept_original = False
        self.error = ""
        self.note = ""
        self.progress_pct = 0.0
        self.speed_x = ""


# Backwards-compatible alias for callers and tests importing ImageEntry
ImageEntry = MediaEntry


@dataclass
class BatchSummary:
    total_files: int = 0
    succeeded: int = 0
    kept_original: int = 0
    failed: int = 0
    total_before_bytes: int = 0
    total_after_bytes: int = 0
    elapsed_seconds: float = 0.0
    cancelled: bool = False
    errors: list[tuple[Path, str]] = field(default_factory=list)

    @property
    def saved_bytes(self) -> int:
        return self.total_before_bytes - self.total_after_bytes

    @property
    def saved_percent(self) -> float:
        if self.total_before_bytes <= 0:
            return 0.0
        return (self.saved_bytes / self.total_before_bytes) * 100.0


def format_bytes(size: int) -> str:
    if size < 0:
        return f"-{format_bytes(-size)}"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.2f} MB"
    return f"{size / (1024 * 1024 * 1024):.2f} GB"


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return "0:00"
    total = round(seconds)
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"
