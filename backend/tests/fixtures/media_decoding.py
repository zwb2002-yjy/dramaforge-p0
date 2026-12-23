"""Decode synthetic media in delivery tests."""

import asyncio
import shutil
from pathlib import Path


async def _decode_whole_file(path: Path) -> str:
    """Decode every stream of ``path`` and return FFmpeg diagnostics.

    ``ffprobe`` only reports container metadata, so a file that cannot be
    decoded can still describe itself as H.264/AAC.  Decoding the complete file
    is the independent check the release contract requires; a non-zero exit code
    is reported as a diagnostic instead of raising, so callers can assert both
    "clean decode" and "refuses to decode".
    """
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "Real FFmpeg is required for formal delivery verification"
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-v",
        "error",
        "-i",
        str(path),
        "-f",
        "null",
        "-",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
    except TimeoutError:
        process.kill()
        await process.communicate()
        return "ffmpeg decode timed out"
    if process.returncode == 0:
        return stderr.decode("utf-8", errors="replace")
    return f"ffmpeg exited with {process.returncode}: {stderr.decode('utf-8', 'replace')}"
