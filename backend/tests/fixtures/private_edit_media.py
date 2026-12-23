"""Deterministic local bytes for the private project material editing journey."""

from pathlib import Path
from shutil import which

from app.production.timeline_renderer import _run


async def write_private_edit_media(directory: Path) -> dict[str, Path]:
    """Write two different images, a video with original audio, and a replacement WAV."""
    ffmpeg = which("ffmpeg")
    assert ffmpeg is not None, "Real FFmpeg is required for the private editing proof"
    directory.mkdir(parents=True, exist_ok=True)
    command = [ffmpeg, "-v", "error", "-y"]
    files = {
        name: directory / name for name in ("red.png", "green.png", "blue.mp4", "alternate.wav")
    }
    for color in ("red", "green"):
        await _run(
            [
                *command,
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=160x90:r=24",
                "-frames:v",
                "1",
                "-threads:v",
                "1",
                str(files[f"{color}.png"]),
            ],
            timeout=15,
        )
    await _run(
        [
            *command,
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x90:r=24:d=1.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=220:sample_rate=16000:duration=1.5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-shortest",
            str(files["blue.mp4"]),
        ],
        timeout=15,
    )
    await _run(
        [
            *command,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=16000:duration=1.5",
            "-c:a",
            "pcm_s16le",
            str(files["alternate.wav"]),
        ],
        timeout=15,
    )
    return files
