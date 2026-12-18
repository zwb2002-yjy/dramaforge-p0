"""Two marked 《古城灯会》 segments and an offline artifact probe for institution QA.

These are synthetic test inputs, not a shipped story plan, source declaration,
Provider integration, or claim that the deployed film path supports narration.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import wave
from dataclasses import dataclass
from hashlib import file_digest
from io import BytesIO
from pathlib import Path
from struct import iter_unpack, pack
from typing import Literal

PROJECT_NAME = "机构旁白技术样片 · 古城灯会"
SPEECH_FIXTURE_MODEL = "institution-narration-fixture"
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mp4", type=Path)
    parser.add_argument("srt", type=Path)
    args = parser.parse_args()
    print(json.dumps(verify_artifacts(args.mp4, args.srt), ensure_ascii=False))


if __name__ == "__main__":
    main()
