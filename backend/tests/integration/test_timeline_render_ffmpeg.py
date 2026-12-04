"""R6 real FFmpeg proof; synthetic local media, never Provider output substitutes.

This file is the formal delivery proof for the EditSession -> Final Film render
path.  It deliberately runs the production FFmpeg branch (never ``_test_render``)
and verifies the produced bytes by decoding them, so a self-reported codec
dictionary can never stand in for a playable film.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import shutil
import struct
from dataclasses import replace
from pathlib import Path

import pytest
from app.config import get_settings
from app.production import timeline_renderer as renderer
from app.production.timeline_renderer import TimelineRenderClip, TimelineRenderError
from app.workers.render_context import resolve_manual_render_context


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


async def _mean_volume_db(path: Path) -> float:
    """Measure the decoded audio track's mean volume in dBFS."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "Real FFmpeg is required for formal delivery verification"
    _stdout, stderr = await renderer._run(
        [
            ffmpeg,
            "-v",
            "info",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        timeout=120,
    )
    match = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", stderr.decode("utf-8", "replace"))
    assert match, "FFmpeg reported no mean_volume for the delivered audio track"
    return float(match.group(1))


def _dialogue_wav(seconds: float, frequency: float, *, sample_rate: int = 22050) -> bytes:
    """Build a deterministic mono WAV standing in for one shot's dialogue audio."""
    frames = int(seconds * sample_rate)
    samples = bytearray()
    for index in range(frames):
        # Two-tone envelope keeps the track non-constant so volume analysis is meaningful.
        value = 0.45 * math.sin(2 * math.pi * frequency * index / sample_rate)
        value += 0.25 * math.sin(2 * math.pi * (frequency * 1.5) * index / sample_rate)
        samples += struct.pack("<h", int(max(-1.0, min(1.0, value)) * 32767))
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(samples))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", len(samples))
    )
    return header + bytes(samples)


@pytest.mark.asyncio
async def test_clip_voice_volume_is_applied_to_real_export(tmp_path, monkeypatch, record_property):
    monkeypatch.setattr(
        renderer,
        "get_settings",
        lambda: get_settings().model_copy(update={"app_env": "development"}),
    )
    video = Path(__file__).resolve().parents[3] / "fixtures/playback/red-tone.mp4"
    voice = tmp_path / "voice.wav"
    voice.write_bytes(_dialogue_wav(1.2, 440))
    clip = TimelineRenderClip(
        clip_id="trimmed",
        video_artifact_id="video",
        video_path=video,
        audio_path=voice,
        audio_artifact_id="voice",
        subtitle_text="裁切字幕",
        source_in_seconds=0.1,
        source_out_seconds=0.7,
        duration_seconds=0.3,
    )
    volumes = []
    for volume in (1.0, 0.25):
        result = await renderer.render_timeline(
            [replace(clip, audio_volume=volume)],
            lineage=f"volume:{volume}",
            output_path=tmp_path / f"volume-{volume}.mp4",
        )
        output = tmp_path / f"volume-{volume}.mp4"
        assert result.output_path == output
        assert await _decode_whole_file(output) == ""
        assert abs(float(result.ffprobe["format"]["duration"]) - 0.3) < 0.1
        assert result.summary["timeline_time_map"][0] == {
            "clip_id": "trimmed",
            "start_ms": 0,
            "end_ms": 300,
            "source_in_ms": 100,
            "source_out_ms": 700,
            "duration_ms": 300,
            "overlap_ms": 0,
        }
        assert b"00:00:00,000 --> 00:00:00,300" in result.subtitle_data
        volumes.append(await _mean_volume_db(output))
    assert 10 < volumes[0] - volumes[1] < 14
    record_property("clip_volume_dbfs", json.dumps(volumes))


@pytest.mark.asyncio
async def test_real_ffmpeg_uses_final_subtitle_clock_for_trim_crossfade_and_music(
    tmp_path, monkeypatch, record_property
):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "Real FFmpeg is required for R6 verification"
    settings = get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(renderer, "get_settings", lambda: settings)
    sources = []
    for name in ("red", "blue"):
        path = tmp_path / f"{name}.mp4"
        prefix = 1.0 if name == "red" else 0.5
        await renderer._run(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s=320x240:r=20:d={prefix}",
                "-f",
                "lavfi",
                "-i",
                f"color=c={name}:s=320x240:r=20:d={4 - prefix}",
                "-filter_complex",
                "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                "-map",
                "[v]",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            timeout=30,
        )
        sources.append(path)
    music = tmp_path / "music.wav"
    await renderer._run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=22050",
            "-t",
            "4",
            str(music),
        ],
        timeout=30,
    )
    voices = [tmp_path / "red.wav", tmp_path / "blue.wav"]
    for path, frequency in zip(voices, (220.0, 330.0), strict=True):
        path.write_bytes(_dialogue_wav(2.0, frequency))
    clips = [
        TimelineRenderClip(
            clip_id="red",
            video_artifact_id="red-video",
            video_path=sources[0],
            audio_path=voices[0],
            subtitle_text="第一行\nLine two",
            source_in_seconds=1,
            duration_seconds=2,
        ),
        TimelineRenderClip(
            clip_id="blue",
            video_artifact_id="blue-video",
            video_path=sources[1],
            audio_path=voices[1],
            subtitle_text="Blue shot",
            source_in_seconds=0.5,
            duration_seconds=2,
            transition_kind="crossfade",
            transition_duration_seconds=0.5,
        ),
    ]
    result = await renderer.render_timeline(
        clips, lineage="r6-local-proof", music_path=music, output_path=tmp_path / "final.mp4"
    )
    assert not result.summary.get("test_render")
    assert result.summary["subtitle_burn_applied"] and result.summary["music_mixed"]
    assert result.summary["subtitle_cue_count"] == 2
    assert result.summary["audio_clip_count"] == 2
    assert abs(float(result.ffprobe["format"]["duration"]) - 3.5) <= 0.12
    assert {s["codec_name"] for s in result.ffprobe["streams"]} == {"h264", "aac"}
    text = result.subtitle_data.decode("utf-8")
    assert "00:00:00,000 --> 00:00:02,000\n第一行\nLine two" in text
    assert "00:00:01,500 --> 00:00:03,500\nBlue shot" in text
    output = tmp_path / "final.mp4"
    assert result.output_path == output

    decode_errors = await _decode_whole_file(output)
    assert decode_errors.strip() == "", f"Delivered MP4 did not decode cleanly: {decode_errors}"
    delivered_mean_volume = await _mean_volume_db(output)
    assert delivered_mean_volume > -60.0, (
        f"Delivered MP4 has no audible audio content (mean volume {delivered_mean_volume} dBFS)"
    )

    async def sample(seconds):
        data, _ = await renderer._run(
            [
                ffmpeg,
                "-v",
                "error",
                "-ss",
                str(seconds),
                "-i",
                str(output),
                "-frames:v",
                "1",
                "-vf",
                "crop=40:40:0:0,scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            timeout=30,
        )
        assert len(data) == 3
        return tuple(data)

    red, blue = await sample(0.3), await sample(3.0)
    assert red[0] > red[2] + 100 and blue[2] > blue[0] + 100
    silent = await renderer.render_timeline(
        [replace(clips[0], subtitle_text="")], lineage="empty", output_path=tmp_path / "empty.mp4"
    )
    assert silent.subtitle_data == b"" and not silent.summary["subtitle_burn_applied"]
    assert abs(float(silent.ffprobe["format"]["duration"]) - 2) <= 0.12
    empty_output = tmp_path / "empty.mp4"
    assert silent.output_path == empty_output

    async def white_pixels(path):
        data, _ = await renderer._run(
            [
                ffmpeg,
                "-v",
                "error",
                "-ss",
                "0.3",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "crop=320:120:0:120",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            timeout=30,
        )
        return sum(min(data[index : index + 3]) > 170 for index in range(0, len(data), 3))

    burned_pixels = await white_pixels(output)
    empty_pixels = await white_pixels(empty_output)
    assert burned_pixels > empty_pixels + 10, "The final subtitle pass did not burn visible text"
    retimed = await renderer.render_timeline(
        [replace(clips[0], source_in_seconds=0.5, source_out_seconds=1.5, duration_seconds=2.0)],
        lineage="retimed",
        output_path=tmp_path / "retimed.mp4",
    )
    assert abs(float(retimed.ffprobe["format"]["duration"]) - 2) <= 0.12
    assert retimed.summary["timeline_time_map"][0]["source_out_ms"] == 1500
    assert b"00:00:00,000 --> 00:00:02,000" in retimed.subtitle_data
    record_property(
        "render_evidence",
        json.dumps(
            {
                "actual_renderer": "ffmpeg",
                "mp4_sha256": hashlib.file_digest(
                    result.output_path.open("rb"), "sha256"
                ).hexdigest(),
                "srt_sha256": hashlib.sha256(result.subtitle_data).hexdigest(),
                "duration": result.ffprobe["format"]["duration"],
                "time_map": result.summary["timeline_time_map"],
                "sampled_red": red,
                "sampled_blue": blue,
                "source_video_provider_calls": 0,
                "burned_text_pixels": burned_pixels,
                "empty_text_pixels": empty_pixels,
                "full_decode_stderr": decode_errors,
                "delivered_mean_volume_dbfs": delivered_mean_volume,
                "audio_clip_count": result.summary["audio_clip_count"],
            },
            sort_keys=True,
        ),
    )


async def test_corrupt_source_media_fails_the_delivery_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A damaged source must fail closed instead of producing a delivery artifact."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "Real FFmpeg is required for formal delivery verification"
    settings = get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(renderer, "get_settings", lambda: settings)
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    voice = tmp_path / "voice.wav"
    voice.write_bytes(_dialogue_wav(1.0, 220.0))
    clips = [
        TimelineRenderClip(
            clip_id="clip-1",
            video_artifact_id="video-1",
            video_path=corrupt,
            audio_path=voice,
            subtitle_text="Corrupt source",
            source_in_seconds=0,
            duration_seconds=1,
        )
    ]
    with pytest.raises(TimelineRenderError):
        await renderer.render_timeline(
            clips, lineage="corrupt-source", output_path=tmp_path / "final.mp4"
        )


async def test_test_mode_render_is_marked_and_cannot_prove_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test stub is labelled, and its bytes can never be delivered media."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "Real FFmpeg is required for formal delivery verification"
    settings = get_settings().model_copy(update={"app_env": "test"})
    monkeypatch.setattr(renderer, "get_settings", lambda: settings)
    video, voice = tmp_path / "video.mp4", tmp_path / "voice.wav"
    video.write_bytes(b"not-a-real-video")
    voice.write_bytes(b"not-a-real-audio")
    clips = [
        TimelineRenderClip(
            clip_id="clip-1",
            video_artifact_id="video-1",
            video_path=video,
            audio_path=voice,
            subtitle_text="stub subtitle",
            source_in_seconds=0,
            duration_seconds=1.5,
        )
    ]
    rendered = await renderer.render_timeline(
        clips, lineage="stub-proof", output_path=tmp_path / "stub.mp4"
    )
    assert rendered.summary.get("test_render") is True
    assert rendered.ffprobe["format"]["format_name"] == "mp4"
    stub_path = tmp_path / "stub.mp4"
    assert rendered.output_path == stub_path
    decode_errors = await _decode_whole_file(stub_path)
    assert decode_errors.strip() != "", (
        "The test-mode stub unexpectedly decoded as real media; a delivery proof "
        "would then accept rendered test artifacts"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [1.0, 2.0, 8.0])
async def test_trimmed_retimed_audio_uses_same_source_clock(
    tmp_path: Path, duration: float,
) -> None:
    import wave
    video = tmp_path / "source.mp4"
    audio = tmp_path / "speech.wav"
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    await renderer._run([ffmpeg, "-y", "-f", "lavfi", "-i",
                         "testsrc2=size=128x72:rate=10:duration=6", "-an", str(video)], timeout=30)
    # Loud source prefix must never leak into a clip trimmed to the silent tail.
    with wave.open(str(audio), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)
        wav.writeframes(b"".join(struct.pack("<h", int(12000 * math.sin(i * 0.3)))
                                 for i in range(22050)) + b"\0\0" * (22050 * 5))
    clip = TimelineRenderClip(clip_id="trim-audio", video_artifact_id="source",
        subtitle_text="", video_path=video, audio_path=audio,
        source_in_seconds=4, source_out_seconds=6, duration_seconds=duration)
    output = await renderer._render_clip(clip, directory=tmp_path, index=0)
    assert await _mean_volume_db(output) < -80
    assert await _decode_whole_file(output) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [1.0, 8.0])
async def test_audio_retiming_moves_audible_interval(tmp_path: Path, duration: float) -> None:
    import wave
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    video, audio = tmp_path / "video.mp4", tmp_path / "pulse.wav"
    await renderer._run([ffmpeg, "-y", "-f", "lavfi", "-i",
        "testsrc2=size=128x72:rate=10:duration=2", "-an", str(video)], timeout=30)
    rate = 22050
    with wave.open(str(audio), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"".join(struct.pack("<h", int(12000 * math.sin(i * 0.3))
            if rate // 2 <= i < rate else 0) for i in range(rate * 2)))
    clip = TimelineRenderClip(clip_id="speed-audio", video_artifact_id="source",
        subtitle_text="", video_path=video, audio_path=audio,
        source_in_seconds=0, source_out_seconds=2, duration_seconds=duration)
    output = await renderer._render_clip(clip, directory=tmp_path, index=0)
    pcm, _ = await renderer._run([ffmpeg, "-v", "error", "-i", str(output), "-map", "0:a:0",
        "-f", "s16le", "-ac", "1", "-ar", str(rate), "pipe:1"], timeout=30)
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)

    def rms(start: float, end: float) -> float:
        window = samples[int(start * rate):int(end * rate)]
        assert window
        return math.sqrt(sum(value * value for value in window) / len(window))

    assert rms(duration * 0.30, duration * 0.45) > 2000
    assert rms(duration * 0.05, duration * 0.15) < 100
    assert rms(duration * 0.70, duration * 0.85) < 100


@pytest.mark.asyncio
async def test_saved_episode_cut_delivers_playable_mp4_and_matching_srt(
    session, tmp_path, monkeypatch
):
    """Exercise session export and worker binding with real, locally decoded media."""
    from uuid import UUID

    from app.assets.models import Scene
    from app.editing.adapter import EditingAdapter
    from app.execution.models import Artifact, GraphNode
    from app.production.edit_session_render import (
        create_edit_session_render,
        execute_edit_session_render,
    )
    from app.production.session_exports import SessionExports
    from app.storage.minio_store import reset_object_store_for_tests

    from fixtures.final_film_seed import _seed_renderable_final_film

    store = reset_object_store_for_tests()
    project, owner, _, shots, formal = await _seed_renderable_final_film(
        session, shot_count=2, object_store=store
    )
    playback = Path(__file__).resolve().parents[3] / "fixtures" / "playback"
    for video, name in zip(formal, ["red-tone.mp4", "blue-tone.mp4"], strict=True):
        stored = await store.put_file(
            object_key=video.object_key, path=playback / name, mime_type="video/mp4"
        )
        video.byte_size, video.content_hash = stored.byte_size, stored.content_hash
    tone = await store.put_file(
        object_key=f"projects/{project.id}/tone.wav",
        path=playback / "tone.wav",
        mime_type="audio/wav",
    )
    audio = Artifact(
        project_id=project.id,
        artifact_type="audio",
        object_key=tone.object_key,
        content_hash=tone.content_hash,
        byte_size=tone.byte_size,
        mime_type=tone.mime_type,
        storage_state="available",
    )
    session.add(audio)
    scene = await session.get(Scene, shots[0].scene_id)
    editor = EditingAdapter(session)
    edit = await editor.create_session(
        project_id=project.id, user_id=owner.id, name="分集交付", episode_id=scene.episode_id
    )
    clips = [
        {
            "id": str(shot.id),
            "order": index + 1,
            "shot_id": str(shot.id),
            "artifact_id": str(video.id),
            "source_in_seconds": 0.1,
            "source_out_seconds": 0.5,
            "duration_seconds": 0.4,
            "subtitle": caption,
            "audio_id": str(audio.id),
            "muted": bool(index),
        }
        for index, (shot, video, caption) in enumerate(
            zip(shots, formal, ["灯会开场", "沿河赏灯"], strict=True)
        )
    ]
    saved = await editor.save_timeline(
        project_id=project.id,
        session_id=edit.id,
        expected_session_version=1,
        timeline={"clips": clips, "metadata": {}},
    )
    exports = SessionExports(session)
    receipt, _ = await exports.create_session_export(
        project_id=project.id, session_id=saved.id, requested_by=owner.id, format="mp4"
    )
    run = await create_edit_session_render(
        session, project_id=project.id, session_id=saved.id, export_id=receipt.id,
        actor_id=owner.id,
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    settings = get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(renderer, "get_settings", lambda: settings)
    node = await session.get(GraphNode, run.graph_node_id)
    await execute_edit_session_render(session, run=run, node=node, obj_store=store)
    await session.commit()

    delivered, video = await exports.delivery_artifact(project_id=project.id, export_id=receipt.id)
    assert delivered.episode_id == scene.episode_id and delivered.timeline_version == 2
    subtitle = await session.get(Artifact, UUID(receipt.manifest["subtitle_artifact_id"]))
    rendered = tmp_path / "episode-cut.mp4"
    rendered.write_bytes(await store.get_bytes(object_key=video.object_key))
    captions = tmp_path / "episode-cut.srt"
    captions.write_bytes(await store.get_bytes(object_key=subtitle.object_key))
    probe = await renderer._probe(rendered)
    assert abs(float(probe["format"]["duration"]) - 0.8) < 0.12
    assert {stream["codec_name"] for stream in probe["streams"]} == {"h264", "aac"}
    assert await _decode_whole_file(rendered) == ""
    assert await _mean_volume_db(rendered) > -60
    assert "00:00:00,400 --> 00:00:00,800\n沿河赏灯" in captions.read_text(encoding="utf-8")
