"""Final subtitles derive from the same bounded Timeline clock as FFmpeg."""

from __future__ import annotations

import subprocess
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from app.production.timeline_renderer import (
    TimelineRenderClip,
    TimelineSourceAudioUnavailable,
    _probe,
    render_timeline,
)
from app.production.timeline_subtitles import (
    TimelineClipInstructions,
    TimelineTimingError,
    build_timeline_subtitles,
)


def clip(key="one", **changes):
    return replace(
        TimelineClipInstructions(
            clip_id=key,
            video_artifact_id=key,
            subtitle_text="第一行\nSecond line",
            source_in_seconds=1.25,
            duration_seconds=2.0,
        ),
        **changes,
    )


def test_reordered_trimmed_crossfade_and_cuts_share_one_clock():
    result = build_timeline_subtitles(
        [
            clip("B"),
            clip("A", transition_kind="crossfade", transition_duration_seconds=0.5),
            clip("C", subtitle_text="", transition_kind="cut", transition_duration_seconds=1),
        ]
    )
    assert [(item.start_ms, item.end_ms) for item in result.clips] == [
        (0, 2000),
        (1500, 3500),
        (3500, 5500),
    ]
    assert result.duration_ms == 5500 and result.cue_count == 2
    assert result.clips[0].source_in_ms == 1250
    text = result.srt_bytes.decode("utf-8")
    assert "00:00:01,500 --> 00:00:03,500" in text
    assert text.count("第一行\nSecond line") == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"duration_seconds": 0},
        {"duration_seconds": float("nan")},
        {"source_in_seconds": -1},
        {"transition_kind": "unsupported"},
        {"transition_kind": "crossfade", "transition_duration_seconds": 2},
    ],
)
def test_invalid_timing_fails_closed(changes):
    with pytest.raises(TimelineTimingError):
        build_timeline_subtitles([clip(), clip("two", **changes)])


def test_empty_subtitles_do_not_create_a_fake_file():
    result = build_timeline_subtitles([clip(subtitle_text="\r\n  ")])
    assert result.srt_bytes == b"" and result.cue_count == 0


@pytest.mark.asyncio
async def test_test_renderer_duration_matches_real_crossfade_map(tmp_path):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    result = await render_timeline(
        [
            TimelineRenderClip(**asdict(item), video_path=video)
            for item in [
                clip(),
                clip("two", transition_kind="crossfade", transition_duration_seconds=0.5),
            ]
        ],
        lineage="same",
        output_path=tmp_path / "final.mp4",
    )
    assert result.ffprobe["format"]["duration"] == "3.500"
    assert result.summary["timeline_time_map"][1]["start_ms"] == 1500
    assert b"00:00:01,500 --> 00:00:03,500" in result.subtitle_data


async def test_real_local_film_records_audio_stream_duration_and_paired_srt(tmp_path, monkeypatch):
    source = tmp_path / "video-only.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", "color=c=red:s=160x96:r=24:d=1", "-an", "-threads", "1",
        "-c:v", "libx264", str(source),
    ], check=True)
    silent_source = await _probe(source, local_input=True)
    assert [stream["codec_type"] for stream in silent_source["streams"]] == ["video"]
    monkeypatch.setattr(
        "app.production.timeline_renderer.get_settings",
        lambda: SimpleNamespace(app_env="production"),
    )

    clips = [
        clip("silent", subtitle_text="", source_in_seconds=0, duration_seconds=0.5),
        clip("marked", subtitle_text="Bridge", source_in_seconds=0, duration_seconds=0.5),
    ]
    result = await render_timeline(
        [TimelineRenderClip(**asdict(item), video_path=source) for item in clips],
        lineage="test-local-review-evidence",
        local_inputs=True,
        output_path=tmp_path / "film.mp4",
    )
    audio = [stream for stream in result.ffprobe["streams"] if stream["codec_type"] == "audio"]
    assert len(audio) == 1 and float(audio[0]["duration"]) == pytest.approx(1, abs=0.15)
    assert result.summary["audio_clip_count"] == 0  # A real stream need not have any speech.
    assert result.summary["timeline_time_map"][1]["start_ms"] == 500
    assert result.subtitle_data == b"1\n00:00:00,500 --> 00:00:01,000\nBridge\n"
    missing = tmp_path / "cannot-fallback-to-silence.mp4"
    with pytest.raises(TimelineSourceAudioUnavailable):
        await render_timeline(
            [
                TimelineRenderClip(
                    **asdict(replace(clips[0], retain_source_audio=True)), video_path=source,
                ),
            ],
            lineage="missing-local-original",
            local_inputs=True,
            output_path=missing,
        )
    assert not missing.exists()

    ambiguous = tmp_path / "two-voices.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(source),
            "-f", "lavfi", "-i", "sine=frequency=350:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=700:duration=1",
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
            "-c:v", "copy", "-c:a", "aac", "-shortest", str(ambiguous),
        ],
        check=True, timeout=30,
    )
    rejected = tmp_path / "no-selection-of-an-ambiguous-track.mp4"
    with pytest.raises(TimelineSourceAudioUnavailable, match="多条音轨"):
        await render_timeline(
            [
                TimelineRenderClip(
                    **asdict(replace(clips[0], retain_source_audio=True)), video_path=ambiguous,
                ),
            ],
            lineage="ambiguous-local-original", local_inputs=True, output_path=rejected,
        )
    assert not rejected.exists()
