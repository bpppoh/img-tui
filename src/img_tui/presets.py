from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

TARGET_FORMATS = ("keep", "webp", "jpg", "png")
MAX_DIMENSIONS = (0, 2560, 1920, 1280, 800)  # 0 = original
OUTPUT_MODES = ("subfolder", "suffix", "custom", "overwrite")

VIDEO_FORMATS = ("mp4", "keep", "mkv")
VIDEO_CODECS = ("hevc", "h264", "av1")
VIDEO_ENCODERS = ("cpu", "hw", "auto")
VIDEO_MAX_HEIGHTS = (0, 1080, 720, 480)  # 0 = original
VIDEO_FPS_CAPS = (0, 30, 24)  # 0 = original
VIDEO_AUDIO_MODES = ("aac_128k", "aac_96k", "copy", "mute")
VIDEO_TARGET_MB_OPTIONS = (0.0, 8.0, 10.0, 25.0, 50.0, 100.0)


@dataclass(frozen=True)
class CompressionPreset:
    key: str
    name: str
    jpg_quality: int
    webp_quality: int
    png_quantize_colors: int  # 0 = keep full color, >0 = palette quantize
    lossless_webp: bool
    target_format: str
    max_dimension: int
    strip_metadata: bool
    description: str
    video_crf: int = 24
    video_max_height: int = 0


PRESETS: tuple[CompressionPreset, ...] = (
    CompressionPreset(
        key="balanced",
        name="Balanced (Recommended)",
        jpg_quality=80,
        webp_quality=80,
        png_quantize_colors=256,
        lossless_webp=False,
        target_format="keep",
        max_dimension=0,
        strip_metadata=True,
        description="iLoveIMG balance (MozJPEG Q80, pngquant+oxipng, cwebp) + HEVC CRF 24 video.",
        video_crf=24,
        video_max_height=0,
    ),
    CompressionPreset(
        key="extreme",
        name="Extreme Compression",
        jpg_quality=60,
        webp_quality=62,
        png_quantize_colors=256,
        lossless_webp=False,
        target_format="keep",
        max_dimension=0,
        strip_metadata=True,
        description="Aggressive size reduction (MozJPEG Q60, pngquant) + HEVC CRF 29 / 1080p.",
        video_crf=29,
        video_max_height=1080,
    ),
    CompressionPreset(
        key="lossless",
        name="Lossless / Safe",
        jpg_quality=94,
        webp_quality=100,
        png_quantize_colors=0,
        lossless_webp=True,
        target_format="keep",
        max_dimension=0,
        strip_metadata=True,
        description="Lossless oxipng/WebP/gifsicle + high-fidelity JPG (Q94) & HEVC CRF 19.",
        video_crf=19,
        video_max_height=0,
    ),
    CompressionPreset(
        key="webp",
        name="Convert to WebP",
        jpg_quality=82,
        webp_quality=82,
        png_quantize_colors=0,
        lossless_webp=False,
        target_format="webp",
        max_dimension=0,
        strip_metadata=True,
        description="Convert images to WebP (~25-45% smaller) + HEVC CRF 24 for videos.",
        video_crf=24,
        video_max_height=0,
    ),
    CompressionPreset(
        key="resize",
        name="Resize 1920px + Compress",
        jpg_quality=80,
        webp_quality=80,
        png_quantize_colors=256,
        lossless_webp=False,
        target_format="keep",
        max_dimension=1920,
        strip_metadata=True,
        description="Downscale images <=1920px & videos <=1080p + smart compression.",
        video_crf=24,
        video_max_height=1080,
    ),
)


def preset_by_key(key: str) -> CompressionPreset:
    for preset in PRESETS:
        if preset.key == key:
            return preset
    return PRESETS[0]


@dataclass
class CompressionConfig:
    preset_key: str = "balanced"
    target_format: str = "keep"  # keep | webp | jpg | png
    quality: int = 80
    png_quantize_colors: int = 256
    lossless_webp: bool = False
    max_dimension: int = 0  # 0 = original
    strip_metadata: bool = True
    keep_smaller: bool = True
    output_mode: str = "subfolder"  # subfolder | suffix | custom | overwrite
    custom_output_dir: Path = Path.home() / "Downloads" / "img-tui-compressed"
    subfolder_name: str = "compressed"
    suffix: str = "_compressed"
    recursive: bool = False
    # Video compression settings (libx265 HEVC default for best quality-to-size ratio)
    video_format: str = "mp4"  # mp4 | keep | mkv
    video_codec: str = "hevc"  # hevc | h264 | av1
    video_encoder: str = "cpu"  # cpu | hw | auto
    video_crf: int = 24
    video_max_height: int = 0  # 0 = original, 1080 | 720 | 480
    video_fps: int = 0  # 0 = original, 30 | 24
    video_audio: str = "aac_128k"  # aac_128k | aac_96k | copy | mute
    video_target_mb: float = 0.0  # 0 = CRF mode, >0 = target size in MB

    @classmethod
    def from_preset(cls, preset: CompressionPreset) -> CompressionConfig:
        return cls(
            preset_key=preset.key,
            target_format=preset.target_format,
            quality=preset.webp_quality if preset.target_format == "webp" else preset.jpg_quality,
            png_quantize_colors=preset.png_quantize_colors,
            lossless_webp=preset.lossless_webp,
            max_dimension=preset.max_dimension,
            strip_metadata=preset.strip_metadata,
            video_crf=preset.video_crf,
            video_max_height=preset.video_max_height,
        )

    def apply_preset(self, preset: CompressionPreset) -> None:
        """Apply preset quality/resize defaults without clobbering sticky user preferences."""
        self.preset_key = preset.key
        self.target_format = preset.target_format
        self.quality = preset.webp_quality if preset.target_format == "webp" else preset.jpg_quality
        self.png_quantize_colors = preset.png_quantize_colors
        self.lossless_webp = preset.lossless_webp
        self.max_dimension = preset.max_dimension
        self.video_crf = preset.video_crf
        self.video_max_height = preset.video_max_height

    def clone(self) -> CompressionConfig:
        return CompressionConfig(
            preset_key=self.preset_key,
            target_format=self.target_format,
            quality=self.quality,
            png_quantize_colors=self.png_quantize_colors,
            lossless_webp=self.lossless_webp,
            max_dimension=self.max_dimension,
            strip_metadata=self.strip_metadata,
            keep_smaller=self.keep_smaller,
            output_mode=self.output_mode,
            custom_output_dir=Path(self.custom_output_dir),
            subfolder_name=self.subfolder_name,
            suffix=self.suffix,
            recursive=self.recursive,
            video_format=self.video_format,
            video_codec=self.video_codec,
            video_encoder=self.video_encoder,
            video_crf=self.video_crf,
            video_max_height=self.video_max_height,
            video_fps=self.video_fps,
            video_audio=self.video_audio,
            video_target_mb=self.video_target_mb,
        )

    def video_summary_short(self) -> str:
        res = f"{self.video_max_height}p" if self.video_max_height > 0 else "orig"
        if self.video_target_mb > 0:
            mb = f"{self.video_target_mb:g}MB"
            return f"{self.video_codec}/{self.video_encoder} target:{mb} {res}"
        return f"{self.video_codec}/{self.video_encoder} crf:{self.video_crf} {res}"

    def summary_line(self, include_video: bool = False) -> str:
        dim = f"{self.max_dimension}px" if self.max_dimension > 0 else "orig"
        exif = "strip" if self.strip_metadata else "keep"
        if self.output_mode == "subfolder":
            out = f"./{self.subfolder_name}/"
        elif self.output_mode == "suffix":
            out = f"*{self.suffix}.ext"
        elif self.output_mode == "custom":
            out = str(self.custom_output_dir)
        else:
            out = "[! OVERWRITE !]"
        base = (
            f"preset={self.preset_key}  fmt={self.target_format}  q={self.quality}  "
            f"max={dim}  exif={exif}"
        )
        if include_video:
            base += f"  vid={self.video_summary_short()}"
        return f"{base}  out={out}"
