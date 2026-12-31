from __future__ import annotations

import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from img_tui.__main__ import main as cli_main
from img_tui.compressor import (
    compress_batch,
    compress_image,
    health_checks,
    resolve_output_ext,
    scan_inputs,
)
from img_tui.config_store import (
    load_persisted_config,
    resolve_config_path,
    sanitize_subfolder_name,
    save_persisted_config,
)
from img_tui.presets import CompressionConfig, preset_by_key
from img_tui.preview import launch_native_compare
from img_tui.video import (
    ActiveProcessRegistry,
    compute_video_target_size,
    crf_to_videotoolbox_q,
    probe_video,
)


def _make_photo(size: tuple[int, int] = (400, 300), color: tuple[int, int, int] = (60, 120, 200)) -> Image.Image:
    im = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(im)
    w, h = size
    for y in range(0, h, 6):
        draw.line([(0, y), (w, y)], fill=((color[0] + y) % 255, color[1], (color[2] + y) % 255))
    draw.ellipse([w // 4, h // 4, 3 * w // 4, 3 * h // 4], fill=(230, 130, 50))
    return im


def _make_synthetic_video(
    dest: Path,
    duration: float = 2.0,
    size: str = "640x360",
    fps: int = 30,
    audio_codec: str | None = "aac",
    extra_v_args: list[str] | None = None,
) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=duration={duration}:size={size}:rate={fps}",
    ]
    if audio_codec:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p"])
    if extra_v_args:
        cmd.extend(extra_v_args)
    if audio_codec:
        cmd.extend(["-c:a", audio_codec])
    else:
        cmd.append("-an")
    cmd.append(str(dest))
    subprocess.run(cmd, check=True, capture_output=True)


# ---------------------------------------------------------------------------
# Slice 1: Correctness & Repair Tests
# ---------------------------------------------------------------------------


def test_overwrite_format_conversion_protects_queued_and_unqueued_disk_files(tmp_path: Path) -> None:
    png = tmp_path / "photo.png"
    queued_jpg = tmp_path / "photo.jpg"
    other_png = tmp_path / "sibling.png"
    unqueued_jpg = tmp_path / "sibling.jpg"

    _make_photo((300, 200), (220, 30, 30)).save(png, format="PNG")
    _make_photo((300, 200), (30, 220, 30)).save(queued_jpg, format="JPEG", quality=95)
    _make_photo((300, 200), (220, 30, 30)).save(other_png, format="PNG")
    _make_photo((300, 200), (30, 30, 220)).save(unqueued_jpg, format="JPEG", quality=95)
    unqueued_before = unqueued_jpg.read_bytes()

    # Queue includes photo.png, photo.jpg, sibling.png (NOT sibling.jpg)
    entries = scan_inputs([png, queued_jpg, other_png])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.target_format = "jpg"
    cfg.output_mode = "overwrite"

    summary = compress_batch(entries, cfg)
    assert summary.succeeded == 3
    assert summary.failed == 0

    e_png = next(e for e in entries if e.path == png)
    e_jpg = next(e for e in entries if e.path == queued_jpg)
    e_other = next(e for e in entries if e.path == other_png)

    assert e_jpg.output_path == queued_jpg
    assert e_png.output_path != queued_jpg
    assert e_other.output_path != unqueued_jpg
    # Unqueued sibling.jpg on disk must be completely untouched
    assert unqueued_jpg.read_bytes() == unqueued_before
    # Queued photo.jpg must remain green (not overwritten by red photo.png)
    with Image.open(queued_jpg) as out_j:
        r, g, b = out_j.getpixel((10, 10))
        assert g > r and g > b


def test_atomic_write_preserves_readable_permissions(tmp_path: Path) -> None:
    src = tmp_path / "perm.jpg"
    _make_photo((400, 300)).save(src, format="JPEG", quality=96)
    os.chmod(src, 0o644)

    entry = scan_inputs([src])[0]
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    compress_image(entry, cfg)
    assert entry.output_path is not None
    mode = stat.S_IMODE(entry.output_path.stat().st_mode)
    # Must NOT be stuck at 0600 from tempfile.mkstemp
    assert mode == 0o644


def test_animated_webp_and_apng_preserve_frames(tmp_path: Path) -> None:
    frames = []
    for idx in range(4):
        im = Image.new("RGBA", (120, 90), (20, 30, 50, 255))
        ImageDraw.Draw(im).ellipse([10 + idx * 15, 20, 50 + idx * 15, 60], fill=(240, 100, 40, 255))
        frames.append(im)

    anim_webp = tmp_path / "anim.webp"
    frames[0].save(anim_webp, format="WEBP", save_all=True, append_images=frames[1:], duration=80, loop=0)

    entry_w = scan_inputs([anim_webp])[0]
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.max_dimension = 80
    compress_image(entry_w, cfg, dest_path=tmp_path / "anim_out.webp")
    with Image.open(entry_w.output_path) as out_w:
        assert getattr(out_w, "n_frames", 1) == 4
        assert max(out_w.size) <= 80

    anim_png = tmp_path / "anim.png"
    frames[0].save(anim_png, format="PNG", save_all=True, append_images=frames[1:], duration=80, loop=0)

    entry_p = scan_inputs([anim_png])[0]
    cfg_p = CompressionConfig.from_preset(preset_by_key("balanced"))
    compress_image(entry_p, cfg_p, dest_path=tmp_path / "anim_out.png")
    with Image.open(entry_p.output_path) as out_p:
        assert getattr(out_p, "n_frames", 1) == 4


def test_default_config_and_apply_preset_preserves_sticky_preferences(tmp_path: Path) -> None:
    cfg = CompressionConfig()
    assert cfg.png_quantize_colors == preset_by_key("balanced").png_quantize_colors

    cfg.output_mode = "suffix"
    cfg.custom_output_dir = tmp_path / "my_out"
    cfg.strip_metadata = False
    cfg.keep_smaller = False
    cfg.recursive = True
    cfg.video_codec = "h264"
    cfg.video_encoder = "hw"
    cfg.video_target_mb = 25.0

    for key in ("extreme", "lossless", "webp", "resize", "balanced"):
        cfg.apply_preset(preset_by_key(key))
        assert cfg.output_mode == "suffix"
        assert cfg.custom_output_dir == tmp_path / "my_out"
        assert cfg.strip_metadata is False
        assert cfg.keep_smaller is False
        assert cfg.recursive is True
        assert cfg.video_codec == "h264"
        assert cfg.video_encoder == "hw"
        assert cfg.video_target_mb == 25.0


# ---------------------------------------------------------------------------
# Slice 2: Parallelism & Monotonic Progress Tests
# ---------------------------------------------------------------------------


def test_parallel_scan_batch_collision_and_monotonic_progress(tmp_path: Path) -> None:
    for idx in range(8):
        _make_photo((360, 240), (idx * 25, 100, 180)).save(tmp_path / f"img_{idx:02d}.jpg", format="JPEG", quality=95)
    # Name collision when converting to webp
    _make_photo((360, 240), (200, 50, 80)).save(tmp_path / "img_00.png", format="PNG")

    entries = scan_inputs([tmp_path])
    assert [e.path.name for e in entries] == sorted(e.path.name for e in entries)
    assert len(entries) == 9

    cfg = CompressionConfig.from_preset(preset_by_key("webp"))
    progress_seen: list[int] = []
    lock = threading.Lock()

    def on_prog(done: int, total: int, _entry) -> None:
        assert total == 9
        with lock:
            progress_seen.append(done)

    summary = compress_batch(entries, cfg, on_progress=on_prog)
    assert summary.succeeded == 9
    assert summary.failed == 0
    assert progress_seen == sorted(progress_seen)
    assert progress_seen[-1] == 9
    out_paths = [e.output_path for e in entries]
    assert len(set(out_paths)) == 9


def test_parallel_batch_cancellation(tmp_path: Path) -> None:
    for idx in range(6):
        _make_photo((300, 200)).save(tmp_path / f"c_{idx}.jpg", format="JPEG", quality=95)
    entries = scan_inputs([tmp_path])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    summary = compress_batch(entries, cfg, cancel_check=lambda: True)
    assert summary.cancelled is True
    assert summary.succeeded == 0


# ---------------------------------------------------------------------------
# Slice 3: Cross-Session Config Persistence Tests
# ---------------------------------------------------------------------------


def test_config_persistence_roundtrip_sanitization_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "cfg" / "config.json"

    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.output_mode = "custom"
    cfg.custom_output_dir = tmp_path / "exported"
    cfg.subfolder_name = "out_min"
    cfg.suffix = "_tiny"
    cfg.strip_metadata = False
    cfg.keep_smaller = False
    cfg.recursive = True
    cfg.video_codec = "hevc"
    cfg.video_encoder = "hw"
    cfg.video_format = "mkv"
    cfg.video_crf = 22
    cfg.video_max_height = 720
    cfg.video_fps = 30
    cfg.video_audio = "aac_96k"
    cfg.video_target_mb = 25.0

    assert save_persisted_config(cfg, last_preset="extreme", path=cfg_file) is True
    assert cfg_file.exists()

    fresh = CompressionConfig.from_preset(preset_by_key("balanced"))
    last_preset = load_persisted_config(fresh, path=cfg_file)
    assert last_preset == "extreme"
    assert fresh.output_mode == "custom"
    assert fresh.custom_output_dir == tmp_path / "exported"
    assert fresh.subfolder_name == "out_min"
    assert fresh.suffix == "_tiny"
    assert fresh.strip_metadata is False
    assert fresh.keep_smaller is False
    assert fresh.recursive is True
    assert fresh.video_codec == "hevc"
    assert fresh.video_encoder == "hw"
    assert fresh.video_format == "mkv"
    assert fresh.video_crf == 22
    assert fresh.video_max_height == 720
    assert fresh.video_fps == 30
    assert fresh.video_audio == "aac_96k"
    assert fresh.video_target_mb == 25.0

    # Sanitization rejects dangerous subfolder names that could trigger overwrite/traversal
    for bad in ("", ".", "..", "../evil", "a/b", ".hidden", "a\\b"):
        assert sanitize_subfolder_name(bad) == "compressed"

    # Relative XDG_CONFIG_HOME is ignored per XDG spec
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
    assert resolve_config_path() == Path.home() / ".config" / "img-tui" / "config.json"

    # OSError during save (e.g. sandboxed / read-only dir) returns False gracefully without raising
    ro_parent = tmp_path / "ro_file"
    ro_parent.write_text("not a dir", encoding="utf-8")
    assert save_persisted_config(cfg, path=ro_parent / "config.json") is False


def test_tui_pty_output_mode_persists_across_sessions_and_overwrite_requires_y(
    tmp_path: Path,
) -> None:
    import sys as _sys

    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in _sys.path:
        _sys.path.insert(0, tests_dir)
    from test_tui_pty import _read_until_text, _spawn_pty_img_tui, _wait_and_drain

    img_path = tmp_path / "persist.jpg"
    _make_photo((480, 320)).save(img_path, format="JPEG", quality=96)
    orig_size = img_path.stat().st_size

    # Session 1: open options ('f'), navigate to Output Mode (index 6 -> 6x 'j'),
    # press 'h' once to wrap subfolder -> overwrite, close options, and quit cleanly.
    proc1, fd1 = _spawn_pty_img_tui([str(img_path)])
    try:
        _read_until_text(fd1, "Balanced", timeout=5.0)
        os.write(fd1, b"\r")
        _read_until_text(fd1, "Compression Queue", timeout=6.0)
        os.write(fd1, b"f")
        _read_until_text(fd1, "Output Mode", timeout=4.0)
        os.write(fd1, b"jjjjjjh")
        opt_scr = _read_until_text(fd1, "[! OVERWRITE !]", timeout=4.0)
        assert "[! OVERWRITE !]" in opt_scr
        os.write(fd1, b"q")
        _read_until_text(fd1, "Compression Queue", timeout=4.0)
        os.write(fd1, b"\x03")
        assert _wait_and_drain(proc1, fd1, timeout=5.0) == 0
    finally:
        try:
            os.close(fd1)
        except OSError:
            pass
        if proc1.poll() is None:
            proc1.kill()
            proc1.wait(timeout=2)

    # Session 2: relaunch img-tui -> verify OVERWRITE persisted, Enter is rejected on confirm, 'y' succeeds!
    proc2, fd2 = _spawn_pty_img_tui([str(img_path)])
    try:
        scr_start = _read_until_text(fd2, "[! OVERWRITE MODE ACTIVE !]", timeout=5.0)
        assert "[! OVERWRITE MODE ACTIVE !]" in scr_start
        os.write(fd2, b"\r")
        scr_cockpit = _read_until_text(fd2, "[! OVERWRITE !]", timeout=6.0)
        assert "[! OVERWRITE !]" in scr_cockpit

        # Open confirm popup -> Enter MUST NOT trigger overwrite
        os.write(fd2, b"c")
        confirm_scr = _read_until_text(fd2, "Press [y] to OVERWRITE", timeout=4.0)
        assert "Press [y] to OVERWRITE" in confirm_scr
        os.write(fd2, b"\r")
        time.sleep(0.25)
        assert img_path.stat().st_size == orig_size, "Enter must not trigger overwrite mode!"

        # Explicit 'y' executes overwrite cleanly
        os.write(fd2, b"y")
        done_scr = _read_until_text(fd2, "Done!", timeout=8.0)
        assert "Done!" in done_scr
        assert img_path.stat().st_size < orig_size
        assert not (tmp_path / "compressed").exists()

        os.write(fd2, b"\x03")
        assert _wait_and_drain(proc2, fd2, timeout=5.0) == 0
    finally:
        try:
            os.close(fd2)
        except OSError:
            pass
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=2)


# ---------------------------------------------------------------------------
# Slice 4: Video Engine Unit & Integration Tests
# ---------------------------------------------------------------------------


def test_video_geometry_and_vt_quality_helpers() -> None:
    # Landscape 4K -> 1080p
    assert compute_video_target_size(3840, 2160, 1080) == (1920, 1080, True)
    # Portrait 1080p iPhone clip must NOT shrink to 608x1080 when max_height=1080
    assert compute_video_target_size(1080, 1920, 1080) == (1080, 1920, False)
    # Portrait 4K iPhone clip -> 1080x1920
    assert compute_video_target_size(2160, 3840, 1080) == (1080, 1920, True)
    # Odd macOS screen recording dimensions rounded to even even at Original (0)
    assert compute_video_target_size(1337, 751, 0) == (1336, 750, False)
    # VideoToolbox -q:v mapping is inversely monotonic with CRF (higher q = better quality)
    assert crf_to_videotoolbox_q(19) > crf_to_videotoolbox_q(24) > crf_to_videotoolbox_q(29)


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="Video tests require ffmpeg and ffprobe",
)
def test_video_probe_hevc_hvc1_compress_resize_and_mute(tmp_path: Path) -> None:
    src = tmp_path / "clip.mp4"
    _make_synthetic_video(src, duration=2.0, size="640x360", fps=30, audio_codec="aac")

    entries = scan_inputs([src])
    assert len(entries) == 1
    entry = entries[0]
    assert entry.is_video is True
    assert (entry.width, entry.height) == (640, 360)
    assert entry.duration_sec >= 1.8
    assert entry.video_codec == "h264"
    assert entry.audio_codec == "aac"

    # 1. Default HEVC (libx265 + hvc1 tag) compression
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.video_codec = "hevc"
    cfg.video_encoder = "cpu"
    cfg.video_crf = 26
    ticks: list[float] = []
    summary = compress_batch(
        entries,
        cfg,
        on_video_progress=lambda _e, pct, _spd: ticks.append(pct),
    )
    assert summary.succeeded == 1
    assert summary.failed == 0
    assert entry.output_path is not None and entry.output_path.exists()
    assert entry.output_bytes < entry.size_bytes
    assert stat.S_IMODE(entry.output_path.stat().st_mode) & 0o044
    assert ticks and max(ticks) >= 50.0

    # Verify HEVC + hvc1 tag for Apple QuickTime/QuickLook compatibility
    probe_json = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                str(entry.output_path),
            ],
            text=True,
        )
    )
    v_stream = next(s for s in probe_json["streams"] if s["codec_type"] == "video")
    assert v_stream["codec_name"] == "hevc"
    assert v_stream.get("codec_tag_string") == "hvc1"

    # 2. H.264 + 480p/30 -> mute + odd-dimension source
    odd_src = tmp_path / "odd.mkv"
    _make_synthetic_video(odd_src, duration=1.2, size="322x242", fps=30, audio_codec="aac")
    odd_entries = scan_inputs([odd_src])
    cfg_h264 = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg_h264.video_codec = "h264"
    cfg_h264.video_audio = "mute"
    cfg_h264.video_fps = 24
    s2 = compress_batch(odd_entries, cfg_h264)
    assert s2.succeeded == 1
    out2 = odd_entries[0].output_path
    assert out2 is not None and out2.suffix == ".mp4"
    p2 = probe_video(out2)
    assert p2["video_codec"] == "h264"
    assert p2["audio_codec"] == ""


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="Video tests require ffmpeg and ffprobe",
)
def test_video_pcm_mov_copy_auto_transcodes_in_mp4(tmp_path: Path) -> None:
    mov = tmp_path / "capture.mov"
    _make_synthetic_video(mov, duration=1.2, size="320x240", fps=24, audio_codec="pcm_s16le")

    entries = scan_inputs([mov])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.video_format = "mp4"
    cfg.video_codec = "h264"
    cfg.video_audio = "copy"  # pcm_s16le is invalid in mp4 -> must auto-transcode to AAC
    summary = compress_batch(entries, cfg)
    assert summary.succeeded == 1
    out = entries[0].output_path
    assert out is not None and out.exists()
    probed = probe_video(out)
    assert probed["audio_codec"] == "aac"


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="Video tests require ffmpeg and ffprobe",
)
def test_video_target_mb_2pass_isolated_no_cwd_pollution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_cwd = tmp_path / "cwd"
    work_cwd.mkdir()
    monkeypatch.chdir(work_cwd)

    src = tmp_path / "heavy.mp4"
    _make_synthetic_video(src, duration=2.0, size="640x360", fps=30, audio_codec="aac")

    entries = scan_inputs([src])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.video_codec = "hevc"
    cfg.video_encoder = "cpu"
    cfg.video_target_mb = 0.25
    summary = compress_batch(entries, cfg)
    assert summary.succeeded == 1
    assert entries[0].output_path is not None and entries[0].output_path.exists()
    # Zero ffmpeg2pass logs leaked into CWD
    assert list(work_cwd.iterdir()) == []

    # Impossibly tiny target MB fails fast cleanly
    entries_bad = scan_inputs([src])
    cfg_bad = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg_bad.video_target_mb = 0.001
    s_bad = compress_batch(entries_bad, cfg_bad)
    assert s_bad.failed == 1
    assert "too small" in entries_bad[0].error.lower()


@pytest.mark.skipif(
    sys.platform != "darwin"
    or platform.machine().lower() not in {"arm64", "aarch64"}
    or not shutil.which("ffmpeg"),
    reason="Apple Silicon VideoToolbox test",
)
def test_video_apple_silicon_videotoolbox_hw(tmp_path: Path) -> None:
    src = tmp_path / "vt.mp4"
    _make_synthetic_video(src, duration=1.5, size="640x360", fps=30, audio_codec="aac")

    entries = scan_inputs([src])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.video_codec = "hevc"
    cfg.video_encoder = "hw"
    cfg.video_crf = 26
    summary = compress_batch(entries, cfg)
    assert summary.succeeded == 1
    out = entries[0].output_path
    assert out is not None and out.exists()
    assert probe_video(out)["video_codec"] == "hevc"


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="Video cancel test requires ffmpeg",
)
def test_video_cancel_cleans_temp_files(tmp_path: Path) -> None:
    src = tmp_path / "cancel_me.mp4"
    _make_synthetic_video(src, duration=4.0, size="640x360", fps=30, audio_codec="aac")

    entries = scan_inputs([src])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.video_codec = "hevc"
    cfg.video_encoder = "cpu"
    registry = ActiveProcessRegistry()
    cancel_flag = {"stop": False}

    def trigger_cancel(_entry, pct: float, _spd: str) -> None:
        if pct >= 5.0:
            cancel_flag["stop"] = True
            registry.terminate_all()

    summary = compress_batch(
        entries,
        cfg,
        cancel_check=lambda: cancel_flag["stop"],
        on_video_progress=trigger_cancel,
        registry=registry,
    )
    assert summary.cancelled is True or summary.succeeded == 1
    comp_dir = tmp_path / "compressed"
    if comp_dir.exists():
        assert not any(p.name.startswith(".imgtui_") for p in comp_dir.iterdir())


# ---------------------------------------------------------------------------
# Slice 5: Headless CLI, Mixed Batch, Health Check & QuickLook Compare
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="Mixed headless test requires ffmpeg",
)
def test_headless_cli_mixed_image_video_and_ignores_saved_overwrite(tmp_path: Path, capsys) -> None:
    # Persist overwrite mode into XDG config to prove --headless ignores it safely
    saved_cfg = CompressionConfig(output_mode="overwrite")
    assert save_persisted_config(saved_cfg) is True

    img = tmp_path / "pic.jpg"
    vid = tmp_path / "clip.mp4"
    _make_photo((400, 300)).save(img, format="JPEG", quality=96)
    _make_synthetic_video(vid, duration=1.2, size="320x240", fps=24, audio_codec="aac")
    img_orig = img.read_bytes()
    vid_orig = vid.read_bytes()

    rc = cli_main(["--headless", "--json", "--video-codec", "h264", str(tmp_path)])
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["total_files"] == 2
    assert captured["succeeded"] == 2
    assert captured["failed"] == 0
    # Originals MUST NOT be overwritten despite persisted overwrite in config.json
    assert img.read_bytes() == img_orig
    assert vid.read_bytes() == vid_orig
    assert (tmp_path / "compressed" / "pic.jpg").exists()
    assert (tmp_path / "compressed" / "clip.mp4").exists()


def test_health_checks_includes_ffmpeg_and_compare_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = health_checks(True)
    assert any(name == "FFmpeg" for name, _, _ in checks)

    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    _make_photo((40, 40)).save(a)
    _make_photo((40, 40)).save(b)

    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **_kw: calls.append(list(cmd)) or object())
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "qlmanage" else None)

    assert launch_native_compare(a, b) == "QuickLook compare"
    assert calls[-1] == ["qlmanage", "-p", str(a), str(b)]


# ---------------------------------------------------------------------------
# Post-Audit Regression Tests (Carbon P0/P1/P2 Fixes)
# ---------------------------------------------------------------------------


def test_case_insensitive_custom_and_parallel_collisions(tmp_path: Path) -> None:
    # 1. Direct compress_image & custom mode pointing at source folder with uppercase IMG_1234.JPG
    upper_jpg = tmp_path / "IMG_1234.JPG"
    _make_photo((300, 200), (200, 40, 40)).save(upper_jpg, format="JPEG", quality=96)
    orig_bytes = upper_jpg.read_bytes()

    cfg_custom = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg_custom.output_mode = "custom"
    cfg_custom.custom_output_dir = tmp_path

    entry_direct = scan_inputs([upper_jpg])[0]
    compress_image(entry_direct, cfg_custom)
    assert entry_direct.output_path is not None and entry_direct.output_path.exists()
    assert not os.path.samefile(upper_jpg, entry_direct.output_path)
    assert upper_jpg.read_bytes() == orig_bytes

    # 2. Case-only sibling stems (Photo.png + photo.webp -> .jpg) in parallel batch
    sub_dir = tmp_path / "mix"
    sub_dir.mkdir()
    p1 = sub_dir / "Photo.png"
    p2 = sub_dir / "photo.webp"
    _make_photo((240, 180), (220, 40, 40)).save(p1, format="PNG")
    _make_photo((240, 180), (40, 220, 40)).save(p2, format="WEBP", quality=95)

    entries = scan_inputs([p1, p2])
    cfg_jpg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg_jpg.target_format = "jpg"
    summary = compress_batch(entries, cfg_jpg)
    assert summary.succeeded == 2
    assert summary.failed == 0
    out1, out2 = entries[0].output_path, entries[1].output_path
    assert out1 is not None and out2 is not None
    assert out1.exists() and out2.exists()
    assert not os.path.samefile(out1, out2)


def test_video_keep_format_codec_container_compatibility() -> None:
    # .webm never stays .webm with HEVC/H.264/AV1+AAC
    for codec in ("hevc", "h264", "av1"):
        assert resolve_output_ext(".webm", "keep", media_type="video", video_format="keep", video_codec=codec) == ".mp4"
    # .m4v (ipod muxer) only supports h264; hevc/av1 fall back to .mp4
    assert resolve_output_ext(".m4v", "keep", media_type="video", video_format="keep", video_codec="h264") == ".m4v"
    assert resolve_output_ext(".m4v", "keep", media_type="video", video_format="keep", video_codec="hevc") == ".mp4"
    assert resolve_output_ext(".m4v", "keep", media_type="video", video_format="keep", video_codec="av1") == ".mp4"
    # .mov supports hevc & h264; av1 falls back to .mp4
    assert resolve_output_ext(".mov", "keep", media_type="video", video_format="keep", video_codec="hevc") == ".mov"
    assert resolve_output_ext(".mov", "keep", media_type="video", video_format="keep", video_codec="h264") == ".mov"
    assert resolve_output_ext(".mov", "keep", media_type="video", video_format="keep", video_codec="av1") == ".mp4"
    # .mp4 and .mkv stay intact for all codecs
    for ext in (".mp4", ".mkv"):
        for codec in ("hevc", "h264", "av1"):
            assert resolve_output_ext(ext, "keep", media_type="video", video_format="keep", video_codec=codec) == ext


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="AV1 Target MB test requires ffmpeg",
)
def test_video_av1_target_mb_succeeds_without_maxrate_crash(tmp_path: Path) -> None:
    from img_tui.video import discover_video_encoders

    if "libsvtav1" not in discover_video_encoders():
        pytest.skip("libsvtav1 not compiled in local ffmpeg")

    src = tmp_path / "av1_src.mp4"
    _make_synthetic_video(src, duration=1.5, size="320x240", fps=24, audio_codec="aac")
    entries = scan_inputs([src])
    cfg = CompressionConfig.from_preset(preset_by_key("balanced"))
    cfg.video_codec = "av1"
    cfg.video_encoder = "cpu"
    cfg.video_target_mb = 0.25
    summary = compress_batch(entries, cfg)
    assert summary.succeeded == 1
    assert summary.failed == 0
    assert entries[0].output_path is not None and entries[0].output_path.exists()
    assert probe_video(entries[0].output_path)["video_codec"] == "av1"


def test_tui_pty_video_crf_persists_and_86x24_min_layout(tmp_path: Path) -> None:
    import sys as _sys

    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in _sys.path:
        _sys.path.insert(0, tests_dir)
    from test_tui_pty import _read_until_text, _spawn_pty_img_tui, _wait_and_drain

    img_path = tmp_path / "minsize.jpg"
    _make_photo((300, 200)).save(img_path, format="JPEG", quality=95)

    # Save custom video_crf=21, video_max_height=720, output_mode=overwrite
    saved = CompressionConfig.from_preset(preset_by_key("balanced"))
    saved.output_mode = "overwrite"
    saved.video_crf = 21
    saved.video_max_height = 720
    assert save_persisted_config(saved, last_preset="balanced") is True

    # Launch at exact minimum 86x24 geometry
    proc, fd = _spawn_pty_img_tui([str(img_path)], rows=24, cols=86)
    try:
        _read_until_text(fd, "Balanced", timeout=5.0)
        os.write(fd, b"\r")
        scr = _read_until_text(fd, "actions", timeout=6.0)
        assert "Compression Queue" in scr
        assert "WARNING: output_mode = [! OVERWRITE" in scr
        assert "actions" in scr

        # Open scrollable options popup at 86x24 and scroll to Video CRF & Video Max Res
        os.write(fd, b"f")
        _read_until_text(fd, "compression options", timeout=4.0)
        os.write(fd, b"jjjjjjjjjjjjjjjj")
        opt_scr = _read_until_text(fd, "720p", timeout=4.0)
        assert "21 (lower=sharper)" in opt_scr
        assert "720p" in opt_scr

        os.write(fd, b"\x03")
        assert _wait_and_drain(proc, fd, timeout=5.0) == 0
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)

    # Ensure relaunch did NOT wipe custom video_crf / video_max_height on disk
    reloaded = CompressionConfig.from_preset(preset_by_key("balanced"))
    load_persisted_config(reloaded)
    assert reloaded.video_crf == 21
    assert reloaded.video_max_height == 720
    assert reloaded.output_mode == "overwrite"


def test_headless_cli_rejects_nonfinite_target_mb(tmp_path: Path, capsys) -> None:
    rc = cli_main(["--headless", "--target-mb", "inf", str(tmp_path)])
    assert rc == 2
    assert "finite" in capsys.readouterr().err.lower()
