"""Two marked 《古城灯会》 segments and an offline artifact probe for institution QA.

These are synthetic test inputs, not a shipped story plan, source declaration,
Provider integration, or claim that the deployed film path supports narration.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import wave
from dataclasses import dataclass
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from struct import iter_unpack, pack
from typing import Literal
from uuid import UUID

PROJECT_NAME = "机构旁白技术样片 · 古城灯会"
DIRECTOR_FIXTURE_MODEL = "institution-narration-director"
SPEECH_FIXTURE_MODEL = "institution-narration-fixture"
SPEECH_FIXTURE_VOICE = "alloy"
SPEECH_FIXTURE_KEY = "synthetic-quality-institution-speech-token"
SAMPLE_RATE = 16_000
CLIP_MS = 2_000


@dataclass(frozen=True)
class NarrationSegment:
    key: str
    text: str
    source_title: str
    source_content: str
    source_kind: Literal["资料依据", "创作标记"]
    tone_hz: int


SEGMENTS = (
    NarrationSegment(
        key="stone-bridge",
        text="请从石桥边进入灯会。",
        source_title="古城灯会试验通知",
        source_content="隔离验收合成资料：灯会入口设在石桥边。不是现实活动通知。",
        source_kind="资料依据",
        tone_hz=440,
    ),
    NarrationSegment(
        key="water-light",
        text="灯影像在水里写信。",
        source_title="古城灯会创作说明",
        source_content="灯影写信是本片的创作比喻，不是史实或民俗记录。",
        source_kind="创作标记",
        tone_hz=880,
    ),
)


def complete_narration_proposal(
    visual_by_key: dict[str, dict[str, object]], *, binding_id: str, voice_id: str,
) -> dict[str, object]:
    """Use only the adopted still IDs and voice identity returned by real Director tools."""

    if set(visual_by_key) != {item.key for item in SEGMENTS}:
        raise ValueError("Missing the exact fixed visuals for the two fixture segments")
    story = "\n".join([
        "# Episode 1 — 古城灯会",
        *(f"{item.source_kind}：{item.source_title}（合成资料）" for item in SEGMENTS),
        *(f"旁白[{item.key}]：{item.text}" for item in SEGMENTS),
        "## Scene 1 — 水巷 / night",
        "### Shot 1 — wide",
        "Visual: 已许可的灯会静图，没有出镜角色。",
        "Duration: 4",
    ])
    return {
        "complete_film": {"title": "古城灯会", "episodes": [{
            "episode_number": 1, "title": "古城灯会", "story_markdown": story,
            "clips": [{
                "source": visual_by_key[item.key],
                "subtitle": item.text, "duration_seconds": CLIP_MS / 1000,
                "audio_source": {"kind": "generated_media", "generation_key": item.key},
            } for item in SEGMENTS],
            "generations": [{
                "key": item.key, "selection_rule": "approved_plan_technical_selection_v1",
                "execution": {
                    "stage": "voice", "mode_id": "narration", "language": "zh-CN",
                    "prompt": item.text, "requested_binding_id": binding_id,
                    "voice_id": voice_id, "rate_percent": 0,
                },
            } for item in SEGMENTS],
        }]},
        "max_provider_calls": len(SEGMENTS),
    }


def speech_wav(text: str) -> tuple[str, bytes]:
    """Return the deterministic tone for exactly one approved fixture utterance."""
    segment = next((item for item in SEGMENTS if item.text == text), None)
    if segment is None:
        raise ValueError("Unexpected synthetic narration text")
    frames = CLIP_MS * SAMPLE_RATE // 1_000
    amplitude = 8_192
    samples = (
        round(amplitude * math.sin(math.tau * segment.tone_hz * i / SAMPLE_RATE))
        for i in range(frames)
    )
    buffer = BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(pack(f"<{frames}h", *samples))
    return segment.key, buffer.getvalue()


def _stamp(ms: int) -> str:
    seconds, millis = divmod(ms, 1_000)
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{sec:02},{millis:03}"


def expected_srt() -> str:
    return "\n\n".join(
        f"{i}\n{_stamp((i - 1) * CLIP_MS)} --> {_stamp(i * CLIP_MS)}\n{segment.text}"
        for i, segment in enumerate(SEGMENTS, 1)
    )


def _tone_energy(samples: list[int], frequency: int) -> float:
    phase = math.tau * frequency / SAMPLE_RATE
    cosine = sum(value * math.cos(i * phase) for i, value in enumerate(samples))
    sine = sum(value * math.sin(i * phase) for i, value in enumerate(samples))
    return sine * sine + cosine * cosine


def _sha256(path: Path) -> str:
    with path.open("rb") as media:
        return file_digest(media, "sha256").hexdigest()


def verify_artifacts(mp4: Path, srt: Path) -> dict[str, object]:
    """Reject silent, swapped, truncated or misaligned output; run on the final download."""
    if srt.read_text(encoding="utf-8").strip() != expected_srt():
        raise ValueError("SRT does not match the ordered narration texts and time ranges")
    pcm = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
         "-i", str(mp4.resolve(strict=True)), "-map", "0:a:0", "-ac", "1", "-ar",
         str(SAMPLE_RATE), "-t", "5", "-f", "s16le", "pipe:1"],
        check=True, capture_output=True, timeout=20,
    ).stdout
    samples = [value for (value,) in iter_unpack("<h", pcm)]
    duration_ms = len(samples) * 1_000 / SAMPLE_RATE
    if abs(duration_ms - len(SEGMENTS) * CLIP_MS) > 75:
        raise ValueError(f"Unexpected decoded duration: {duration_ms:.1f} ms")
    result = []
    for index, segment in enumerate(SEGMENTS):
        other = SEGMENTS[1 - index].tone_hz
        signals = []
        # Verify both ends are voiced, not merely that an audio stream exists.
        # These windows avoid AAC priming/transition edges.
        for offset in (200, 1_450):
            start = (index * CLIP_MS + offset) * SAMPLE_RATE // 1_000
            window = samples[start : start + 350 * SAMPLE_RATE // 1_000]
            rms = math.sqrt(sum(value * value for value in window) / len(window))
            energy = _tone_energy(window, segment.tone_hz)
            if rms < 1_000 or energy < 10 * max(_tone_energy(window, other), 1):
                raise ValueError(f"Missing expected audio in {segment.key} at +{offset} ms")
            signals.append(round(rms, 1))
        result.append({"segment": segment.key, "tone_hz": segment.tone_hz, "rms": signals})
    return {
        "mp4_sha256": _sha256(mp4), "srt_sha256": _sha256(srt),
        "audio_duration_ms": round(duration_ms, 1), "segments": result,
    }


def verify_receipt_downloads(mp4: Path, srt: Path, manifest: Path) -> dict[str, object]:
    """Match actual downloads to the browser's validated delivery and wire receipts."""

    receipt = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or receipt.get("kind") != "synthetic-institution-narration":
        raise ValueError("Missing the synthetic browser delivery receipt")
    for field in ("project_id", "plan_id", "edit_session_id", "export_id", "render_node_run_id"):
        UUID(receipt[field])
    if not re.fullmatch("[0-9a-f]{64}", receipt["plan_hash"]):
        raise ValueError("Missing a fixed plan hash")
    runs = [UUID(run) for run in receipt["voice_run_ids"]]
    events = receipt["voice_requests"]
    if len(runs) != 2 or len(set(runs)) != 2 or len(events) != 2:
        raise ValueError("Expected exactly two accepted speech operations")
    by_key = {event["segment_key"]: event for event in events}
    for paragraph in SEGMENTS:
        event = by_key.get(paragraph.key)
        _, expected_wave = speech_wav(paragraph.text)
        if event != {
            "kind": "voice", "segment_key": paragraph.key,
            "path": "/n13-narration/v1/audio/speech",
            "model": SPEECH_FIXTURE_MODEL, "voice": SPEECH_FIXTURE_VOICE, "speed": 1.0,
            "input_hash": sha256(paragraph.text.encode()).hexdigest(),
            "wav_hash": sha256(expected_wave).hexdigest(),
        }:
            raise ValueError("Synthetic provider wire receipt differs from the approved passage")
    result = verify_artifacts(mp4, srt)
    if (result["mp4_sha256"], result["srt_sha256"]) != (
        receipt["mp4_content_hash"], receipt["srt_content_hash"],
    ):
        raise ValueError("Downloaded bytes do not match the browser's original delivery receipt")
    return {
        **result, "synthetic": True, "plan_id": receipt["plan_id"],
        "plan_hash": receipt["plan_hash"],
        "export_id": receipt["export_id"], "render_node_run_id": receipt["render_node_run_id"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mp4", type=Path)
    parser.add_argument("srt", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    verified = (
        verify_receipt_downloads(args.mp4, args.srt, args.manifest)
        if args.manifest else verify_artifacts(args.mp4, args.srt)
    )
    print(json.dumps(verified, ensure_ascii=False))


if __name__ == "__main__":
    main()
