"""FFmpeg renderer for the persisted OpenCut Timeline.

The Worker materializes verified Artifact files. This module applies only the
immutable Timeline edit instructions and writes to the caller-owned output file.
It never queries the database or invents production lineage.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.production.timeline_subtitles import (
    TimelineClipInstructions,
    TimelineTimingError,
    build_timeline_subtitles,
)
from app.storage.media_process import media_process_command


class TimelineRenderError(RuntimeError):
    """Raised when a Timeline edit cannot be rendered safely."""


class TimelineSourceAudioUnavailable(TimelineRenderError):
    """The explicitly selected video has no unique readable audio stream."""


@dataclass(frozen=True, kw_only=True)
class TimelineRenderClip(TimelineClipInstructions):
    video_path: Path
    audio_path: Path | None = None


@dataclass(frozen=True)
class TimelineRenderResult:
    output_path: Path
    ffprobe: dict[str, Any]
    summary: dict[str, Any]
    subtitle_data: bytes = b""


def _quote_subtitle_path(path: Path) -> str:
    return path.as_posix().replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


async def _run(command: list[str], *, timeout: float) -> tuple[bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *media_process_command(command),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise TimelineRenderError("Timeline FFmpeg process timed out") from exc
    except BaseException:
        if process.returncode is None:
            process.kill()
        await asyncio.shield(process.communicate())
        raise
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()[-1200:]
        raise TimelineRenderError(detail or f"FFmpeg exited with {process.returncode}")
    return stdout, stderr


async def _probe(path: Path, *, local_input: bool = False) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise TimelineRenderError("ffprobe executable not found")
    stdout, _stderr = await _run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration,format_name:stream=index,codec_type,codec_name,"
            "width,height,channels,sample_rate,duration",
            "-of",
            "json",
            *(["-protocol_whitelist", "file,pipe"] if local_input else []),
            str(path),
        ],
        timeout=60.0,
    )
    try:
        return dict(json.loads(stdout.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TimelineRenderError("ffprobe returned invalid JSON") from exc


async def _render_clip(
    clip: TimelineRenderClip,
    *,
    directory: Path,
    index: int,
    canvas: tuple[int, int] | None = None,
    local_inputs: bool = False,
) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise TimelineRenderError("ffmpeg executable not found")
    video = clip.video_path
    output = directory / f"timeline-clip-{index}.mp4"

    command = [ffmpeg, "-y"]
    source_duration = (
        clip.source_out_seconds - clip.source_in_seconds
        if clip.source_out_seconds is not None
        else clip.duration_seconds
    )
    if source_duration <= 0 or clip.duration_seconds <= 0:
        raise TimelineRenderError("Timeline clip durations must be positive")
    if local_inputs or canvas:
        command.extend(["-protocol_whitelist", "file,pipe"])
    still = clip.visual_media_kind == "image"
    if not still:
        command.extend(["-ss", f"{clip.source_in_seconds:.3f}", "-t", f"{source_duration:.3f}"])
    command.extend(["-i", str(video)])
    audio_mapping = "1:a:0"
    if clip.retain_source_audio:
        probe = await _probe(video, local_input=True)
        audio_streams = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
        if not audio_streams:
            raise TimelineSourceAudioUnavailable(
                "所选源视频没有可读取的原声，请选择静音或换用已有配音。"
            )
        if len(audio_streams) != 1:
            raise TimelineSourceAudioUnavailable(
                "源视频有多条音轨，无法明确哪条是原声。请选择静音或一个已有的独立音轨。"
            )
        audio_mapping = "0:a:0"
    elif clip.audio_path is not None:
        if local_inputs or canvas:
            command.extend(["-protocol_whitelist", "file,pipe"])
        command.extend(["-ss", f"{clip.source_in_seconds:.3f}",
                        "-t", f"{source_duration:.3f}", "-i", str(clip.audio_path)])
    else:
        command.extend(["-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono"])
    video_filters = []
    if still:
        video_filters.extend([
            r"select=eq(n\,0)", "loop=loop=-1:size=1:start=0", "setpts=N/(30*TB)",
        ])
    elif abs(source_duration - clip.duration_seconds) > 0.0005:
        video_filters.append(f"setpts=(PTS-STARTPTS)*{clip.duration_seconds / source_duration:.9f}")
    if canvas:
        width, height = canvas
        video_filters.extend([
            "fps=30",
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2",
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
            "setsar=1",
        ])
    if video_filters:
        command.extend(["-vf", ",".join(video_filters)])
    # Keep speech on the same source clock as video, including retiming.
    speed = source_duration / clip.duration_seconds
    audio_filters = ["asetpts=PTS-STARTPTS"]
    while speed > 2:
        audio_filters.append("atempo=2")
        speed /= 2
    while speed < 0.5:
        audio_filters.append("atempo=0.5")
        speed *= 2
    audio_filters.extend([f"atempo={speed:.9f}", f"volume={clip.audio_volume:.6f}", "apad"])
    command.extend(
        [
            "-map",
            "0:v:0",
            "-map",
            audio_mapping,
            "-t",
            f"{clip.duration_seconds:.3f}",
            "-af",
            ",".join(audio_filters),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            *(["-ar", "48000", "-ac", "2"] if canvas else []),
            "-metadata",
            f"comment=dramaforge-timeline-clip:{clip.clip_id}",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    await _run(command, timeout=300.0)
    if not output.is_file() or output.stat().st_size <= 0:
        raise TimelineRenderError(f"Timeline clip {clip.clip_id} produced no output")
    return output


async def _concat_cuts(paths: list[Path], *, output: Path, lineage: str) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise TimelineRenderError("ffmpeg executable not found")
    manifest = output.with_name("timeline-concat.txt")
    manifest.write_text(
        "\n".join(f"file '{path.resolve().as_posix()}'" for path in paths) + "\n",
        encoding="utf-8",
    )
    await _run(
        [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(manifest),
            "-c",
            "copy",
            "-metadata",
            f"comment=dramaforge-timeline-render:{lineage}",
            "-movflags",
            "+faststart",
            str(output),
        ],
        timeout=300.0,
    )


async def _assemble_segments(
    clips: list[TimelineRenderClip],
    paths: list[Path],
    *,
    output: Path,
    lineage: str,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise TimelineRenderError("ffmpeg executable not found")
    if any(clip.transition_kind not in {"crossfade", "cut", None} for clip in clips[1:]):
        raise TimelineRenderError("unsupported Timeline transition")
    command = [ffmpeg, "-y"]
    for path in paths:
        command.extend(["-i", str(path)])
    filters: list[str] = []
    for index in range(len(paths)):
        filters.append(f"[{index}:v]setpts=PTS-STARTPTS[v{index}]")
        filters.append(f"[{index}:a]asetpts=PTS-STARTPTS[a{index}]")
    current_video = "v0"
    current_audio = "a0"
    time_map = build_timeline_subtitles(clips)
    for index in range(1, len(paths)):
        timing = time_map.clips[index]
        duration = timing.overlap_ms / 1000
        next_video = f"vxf{index}"
        next_audio = f"axf{index}"
        if clips[index].transition_kind == "crossfade":
            filters.append(
                f"[{current_video}][v{index}]xfade=transition=fade:duration="
                f"{duration:.3f}:offset={timing.start_ms / 1000:.3f}[{next_video}]"
            )
            filters.append(
                f"[{current_audio}][a{index}]acrossfade=d={duration:.3f}:c1=tri:c2=tri[{next_audio}]"
            )
        else:
            filters.append(f"[{current_video}][v{index}]concat=n=2:v=1:a=0[{next_video}]")
            filters.append(f"[{current_audio}][a{index}]concat=n=2:v=0:a=1[{next_audio}]")
        current_video = next_video
        current_audio = next_audio
    filters.append(f"[{current_video}]format=yuv420p[vout]")
    filters.append(f"[{current_audio}]anull[aout]")
    command.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-metadata",
            f"comment=dramaforge-timeline-render:{lineage}",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    await _run(command, timeout=600.0)


async def _mix_music(
    *,
    source: Path,
    music: Path,
    output: Path,
    volume: float,
    duration: float,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise TimelineRenderError("ffmpeg executable not found")
    bounded_volume = min(1.0, max(0.0, volume))
    await _run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(source),
            "-stream_loop",
            "-1",
            "-i",
            str(music),
            "-filter_complex",
            f"[1:a]volume={bounded_volume:.3f}[music];[0:a][music]amix=inputs=2:duration=first:dropout_transition=0[aout]",
            "-map",
            "0:v:0",
            "-map",
            "[aout]",
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(output),
        ],
        timeout=300.0,
    )


def _test_render(
    clips: list[TimelineRenderClip], *, lineage: str, output_path: Path
) -> TimelineRenderResult:
    digest = hashlib.sha256(lineage.encode("utf-8"))
    time_map = build_timeline_subtitles(clips)
    digest.update(json.dumps(time_map.evidence(), sort_keys=True).encode("utf-8"))
    for clip in clips:
        digest.update(clip.video_artifact_id.encode("utf-8"))
        for path in (clip.video_path, clip.audio_path):
            if path is not None:
                with path.open("rb") as source:
                    while chunk := source.read(64 * 1024):
                        digest.update(chunk)
        if clip.retain_source_audio:
            digest.update(b"retain-source-audio")
        digest.update(f"{clip.audio_volume:.6f}".encode())
        digest.update(clip.subtitle_text.encode("utf-8"))
        digest.update(f"{clip.source_in_seconds:.3f}:{clip.duration_seconds:.3f}".encode())
    data = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + digest.digest()
    output_path.write_bytes(data)
    duration = time_map.duration_ms / 1000
    probe = {
        "format": {"duration": f"{duration:.3f}", "format_name": "mp4"},
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264"},
            {"index": 1, "codec_type": "audio", "codec_name": "aac"},
        ],
    }
    return TimelineRenderResult(
        output_path=output_path,
        ffprobe=probe,
        subtitle_data=time_map.srt_bytes,
        summary={
            "subtitle_cue_count": time_map.cue_count,
            "timeline_time_map": time_map.evidence(),
            "rendered_duration_seconds": duration,
            "subtitle_burn_applied": bool(time_map.srt_bytes),
            "test_render": True,
            "timeline_renderer": "ffmpeg-v2",
            "clip_count": len(clips),
            "subtitle_clip_count": sum(bool(clip.subtitle_text.strip()) for clip in clips),
            "audio_clip_count": sum(clip.audio_path is not None for clip in clips),
        },
    )


async def render_timeline(
    clips: list[TimelineRenderClip],
    *,
    lineage: str,
    output_path: Path,
    music_path: Path | None = None,
    music_volume: float = 0.12,
    normalize_visual: bool = False,
    local_inputs: bool = False,
) -> TimelineRenderResult:
    """Render the supplied Timeline edits into one playable MP4."""
    if not clips:
        raise TimelineRenderError("Timeline has no clips")
    if output_path.exists():
        raise TimelineRenderError("Timeline output file already exists")
    if any(clip.source_in_seconds < 0 or clip.duration_seconds <= 0 for clip in clips):
        raise TimelineRenderError("Timeline clip trim/duration is invalid")
    if any(not 0 <= clip.audio_volume <= 1 for clip in clips):
        raise TimelineRenderError("Timeline clip audio volume must be between zero and one")
    if any(
        clip.retain_source_audio and (
            not local_inputs or clip.visual_media_kind != "video"
            or clip.audio_path is not None or clip.audio_artifact_id is not None
        )
        for clip in clips
    ):
        raise TimelineRenderError("Original audio needs one eligible local video input")
    from app.runtime.encode_gate import encode_permit

    async with encode_permit():
        return await _render_timeline_locked(
            clips,
            lineage=lineage,
            output_path=output_path,
            music_path=music_path,
            music_volume=music_volume,
            normalize_visual=normalize_visual,
            local_inputs=local_inputs,
        )


async def _render_timeline_locked(
    clips: list[TimelineRenderClip],
    *,
    lineage: str,
    output_path: Path,
    music_path: Path | None,
    music_volume: float,
    normalize_visual: bool,
    local_inputs: bool,
) -> TimelineRenderResult:
    try:
        time_map = build_timeline_subtitles(clips)
    except TimelineTimingError as exc:
        raise TimelineRenderError(str(exc)) from exc
    clips = [
        replace(
            clip,
            source_in_seconds=timing.source_in_ms / 1000,
            source_out_seconds=timing.source_out_ms / 1000,
            duration_seconds=timing.duration_ms / 1000,
            transition_duration_seconds=timing.overlap_ms / 1000,
        )
        for clip, timing in zip(clips, time_map.clips, strict=True)
    ]
    if get_settings().app_env == "test":
        return _test_render(clips, lineage=lineage, output_path=output_path)

    canvas = None
    if normalize_visual or any(clip.visual_media_kind == "image" for clip in clips):
        probe = await _probe(clips[0].video_path, local_input=True)
        first = next(
            (stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"),
            None,
        )
        if first is None or not first.get("width") or not first.get("height"):
            raise TimelineRenderError("Timeline visual has no decodable picture")
        canvas = (max(2, first["width"] // 2 * 2), max(2, first["height"] // 2 * 2))

    with tempfile.TemporaryDirectory(prefix="timeline-", dir=output_path.parent) as temp:
        directory = Path(temp)
        paths = [
            await _render_clip(
                clip, directory=directory, index=index, canvas=canvas, local_inputs=local_inputs,
            )
            for index, clip in enumerate(clips, start=1)
        ]
        assembled = directory / "assembled.mp4"
        has_crossfade = any(clip.transition_kind == "crossfade" for clip in clips[1:])
        if has_crossfade:
            await _assemble_segments(clips, paths, output=assembled, lineage=lineage)
        else:
            await _concat_cuts(paths, output=assembled, lineage=lineage)
        duration = time_map.duration_ms / 1000
        if music_path is not None:
            mixed = directory / "mixed.mp4"
            await _mix_music(
                source=assembled,
                music=music_path,
                output=mixed,
                volume=music_volume,
                duration=duration,
            )
            assembled = mixed
        if time_map.srt_bytes:
            subtitle = directory / "final-subtitles.srt"
            subtitle.write_bytes(time_map.srt_bytes)
            burned = directory / "subtitled.mp4"
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg is None:
                raise TimelineRenderError("ffmpeg executable not found")
            await _run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(assembled),
                    "-vf",
                    f"subtitles=filename='{_quote_subtitle_path(subtitle)}'",
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "copy",
                    "-t",
                    f"{duration:.3f}",
                    "-movflags",
                    "+faststart",
                    str(burned),
                ],
                timeout=300.0,
            )
            assembled = burned
        probe = await _probe(assembled)
        shutil.move(str(assembled), output_path)
        return TimelineRenderResult(
            output_path=output_path,
            ffprobe=probe,
            subtitle_data=time_map.srt_bytes,
            summary={
                "subtitle_cue_count": time_map.cue_count,
                "timeline_time_map": time_map.evidence(),
                "subtitle_burn_applied": bool(time_map.srt_bytes),
                "timeline_renderer": "ffmpeg-v2",
                "clip_count": len(clips),
                "crossfade": has_crossfade,
                "music_mixed": music_path is not None,
                "rendered_duration_seconds": round(duration, 3),
                "subtitle_clip_count": sum(bool(clip.subtitle_text.strip()) for clip in clips),
                "audio_clip_count": sum(clip.audio_path is not None for clip in clips),
                **({"source_audio_clip_count": count}
                   if (count := sum(clip.retain_source_audio for clip in clips)) else {}),
            },
        )


__all__ = ["TimelineRenderClip", "TimelineRenderError", "TimelineRenderResult", "render_timeline"]
