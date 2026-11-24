"""Bounded audio/video extraction: FFprobe/FFmpeg plus local whisper.cpp and OCR.

Audio is transcribed in fixed 30 s windows with a 1 s alignment overlap. Repeated text
is reconciled only where transcript segments actually overlap. Video keeps its own time base and
samples bounded key frames for OCR/visual input. Silence, music and noise never become
invented dialogue, and sampling is reported as sampling, not frame-by-frame review.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import wave
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path

from PIL import Image

from app.assets.source_processors import asr, ocr
from app.assets.source_processors.contracts import (
    AUDIO_WINDOW_MS,
    AUDIO_WINDOW_OVERLAP_MS,
    MAX_IMAGE_PIXELS,
    MAX_MEDIA_DURATION_MS,
    MAX_VIDEO_FRAMES,
    MEDIA_TIMEOUT_SECONDS,
    BlockSpan,
    Collector,
    FragmentDraft,
    ParsedBlock,
    ParsedSource,
    ProcessorUse,
    SourceParseError,
    coverage,
    processor_evidence,
    processor_settings_hash,
)

PARSER_KEY = "ffmpeg-whisper-tesseract-v1"
PARSER_VERSION = "ffmpeg-whisper-tesseract-v2"
PROCESSOR_REF = "ffmpeg"
AUDIO_EXTENSIONS = {".wav", ".mp3", ".flac", ".ogg"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv"}
INPUT_FORMATS = {
    ".wav": "wav", ".mp3": "mp3", ".flac": "flac", ".ogg": "ogg",
    ".mp4": "mov", ".mov": "mov", ".mkv": "matroska",
}
SAMPLE_RATE = 16_000
FRAME_MAX_WIDTH = 1280
MAX_AUDIO_WINDOW_BYTES = 2 * 1024 * 1024
MAX_VIDEO_FRAME_BYTES = 16 * 1024 * 1024
LOCAL_PROTOCOLS = "file,pipe"
MEDIA_BLOCK_CONTRACT = "untrimmed-transcript-segments-v1"
MAX_OVERLAP_TEXT = 256


@dataclass(frozen=True)
class MediaInfo:
    duration_ms: int
    has_audio: bool
    has_video: bool
    width: int | None
    height: int | None
    rotation: int


@dataclass(frozen=True)
class MediaPlan:
    extension: str
    media: MediaInfo
    spans: tuple[BlockSpan, ...]
    processors: tuple[ProcessorUse, ...]
    language: str | None


def _run(
    args: list[str], *, timeout: int = MEDIA_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError:
        raise SourceParseError("source_processor_unavailable") from None
    except (OSError, subprocess.SubprocessError):
        raise SourceParseError("source_processor_unavailable") from None


def _tool_version(binary: str) -> str:
    completed = _run([binary, "-version"], timeout=20)
    first = (completed.stdout or b"").decode("utf-8", "replace").splitlines()
    if not first:
        raise SourceParseError("source_processor_unavailable")
    return first[0].strip()


def ffmpeg_use() -> ProcessorUse:
    return ProcessorUse(
        ref=PROCESSOR_REF,
        engine="ffmpeg",
        version=_tool_version("ffmpeg"),
        settings_hash=processor_settings_hash({
            "format_family": "media",
            "sample_rate": SAMPLE_RATE,
            "window_ms": AUDIO_WINDOW_MS,
            "overlap_ms": AUDIO_WINDOW_OVERLAP_MS,
            "frame_max_width": FRAME_MAX_WIDTH,
            "local_protocols": LOCAL_PROTOCOLS,
            "index_base": 0,
        }),
    )


def _local_input(extension: str) -> list[str]:
    demuxer = INPUT_FORMATS.get(extension)
    if demuxer is None:
        raise SourceParseError("source_format_unsupported")
    args = ["-protocol_whitelist", LOCAL_PROTOCOLS, "-f", demuxer]
    if demuxer == "mov":
        args.extend(["-enable_drefs", "0", "-use_absolute_path", "0"])
    return args


def probe(path: Path, *, extension: str | None = None) -> MediaInfo:
    completed = _run(
        [
            "ffprobe", "-v", "error", *_local_input(extension or path.suffix.lower()),
            "-print_format", "json",
            "-show_format", "-show_streams", str(path),
        ],
        timeout=60,
    )
    if completed.returncode != 0:
        raise SourceParseError("source_media_invalid")
    try:
        payload = json.loads(completed.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise SourceParseError("source_media_invalid") from exc
    streams = payload.get("streams") or []
    audio = [item for item in streams if item.get("codec_type") == "audio"]
    video = [item for item in streams if item.get("codec_type") == "video"]
    try:
        duration_ms = int(float((payload.get("format") or {}).get("duration") or 0) * 1000)
    except (OverflowError, TypeError, ValueError):
        raise SourceParseError("source_media_invalid") from None
    if duration_ms <= 0:
        raise SourceParseError("source_media_invalid")
    if duration_ms > MAX_MEDIA_DURATION_MS:
        raise SourceParseError("source_duration_limit")
    width = height = None
    rotation = 0
    if video:
        width = int(video[0].get("width") or 0) or None
        height = int(video[0].get("height") or 0) or None
        if (
            width is None or height is None
            or min(width, height) < 1 or width * height > MAX_IMAGE_PIXELS
        ):
            raise SourceParseError("source_media_dimensions_limit")
        for side_data in video[0].get("side_data_list") or []:
            if "rotation" in side_data:
                rotation = int(float(side_data["rotation"]))
    return MediaInfo(
        duration_ms=duration_ms,
        has_audio=bool(audio),
        has_video=bool(video),
        width=width,
        height=height,
        rotation=rotation,
    )


def _decode_audio_window(source: Path, span: BlockSpan, *, extension: str) -> bytes:
    with tempfile.TemporaryDirectory(prefix="df-audio-window-") as work:
        target = Path(work) / "audio.wav"
        completed = _run(
            [
                "ffmpeg", "-v", "error", "-nostdin", "-y",
                "-ss", f"{span.start / 1000:.3f}",
                *_local_input(extension), "-i", str(source),
                "-t", f"{(span.end - span.start) / 1000:.3f}",
                "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
                "-f", "wav", str(target),
            ],
        )
        if completed.returncode or not target.exists():
            raise SourceParseError("source_media_decode_failed")
        if target.stat().st_size > MAX_AUDIO_WINDOW_BYTES:
            raise SourceParseError("source_content_limit")
        data = target.read_bytes()
    try:
        with wave.open(BytesIO(data), "rb") as source_wave:
            frames = source_wave.getnframes()
            if (
                source_wave.getframerate() != SAMPLE_RATE
                or source_wave.getnchannels() != 1
                or source_wave.getsampwidth() != 2
                or frames > (span.end - span.start) * SAMPLE_RATE // 1000
                or len(source_wave.readframes(frames)) != frames * 2
            ):
                raise SourceParseError("source_media_decode_failed")
    except (EOFError, wave.Error):
        raise SourceParseError("source_media_decode_failed") from None
    return data


def _window_spans(duration_ms: int) -> list[BlockSpan]:
    spans: list[BlockSpan] = []
    for start in range(0, duration_ms, AUDIO_WINDOW_MS - AUDIO_WINDOW_OVERLAP_MS):
        end = min(start + AUDIO_WINDOW_MS, duration_ms)
        spans.append(BlockSpan(len(spans), start, end, "audio_ms"))
        if end == duration_ms:
            break
    return spans


def _transcribe_window(data: bytes, span: BlockSpan, collector: Collector) -> int:
    with wave.open(BytesIO(data), "rb") as source_wave:
        pcm = source_wave.readframes(source_wave.getnframes())
    end_byte = len(pcm.rstrip(b"\x00"))
    if not end_byte:
        return 0
    # Only trim complete, exactly silent 16-bit samples. Preserve their offset
    # because Whisper may assign leading silence to the first spoken segment.
    first_sample = (len(pcm) - len(pcm.lstrip(b"\x00"))) // 2
    last_sample = (end_byte + 1) // 2
    decoded_start = span.start + first_sample * 1000 // SAMPLE_RATE
    with tempfile.TemporaryDirectory(prefix="df-media-") as work:
        window = Path(work) / "window.wav"
        with wave.open(str(window), "wb") as target:
            target.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
            target.writeframes(pcm[first_sample * 2 : last_sample * 2])
        segments = asr.transcribe(window)
    for segment in segments:
        start = decoded_start + segment.start_ms
        if not span.start <= start < span.end:
            continue
        end = min(span.end, max(decoded_start + segment.end_ms, start + 1))
        collector.add(
            segment.text,
            locator_kind="time_range",
            locator={
                "kind": "time_range", "start_ms": start, "end_ms": end,
                "char_start": 0, "char_end": len(segment.text), "window_index": span.index,
            },
            evidence_meta={
                "processor": asr.PROCESSOR_REF, "machine_transcript": True,
                "window_start_ms": span.start, "window_end_ms": span.end,
            },
            extraction_method="transcript",
            processor_ref=asr.PROCESSOR_REF,
        )
    return int(bool(collector.items))


def _sample_times(duration_ms: int) -> list[int]:
    minutes = max(1, (duration_ms + 59_999) // 60_000)
    count = min(MAX_VIDEO_FRAMES, minutes)
    step = duration_ms / (count + 1)
    return [int(step * (index + 1)) for index in range(count)]


def _frame_png(source: Path, time_ms: int, *, extension: str) -> bytes:
    scale = (
        f"scale=w='min({FRAME_MAX_WIDTH},iw)':h='min({FRAME_MAX_WIDTH},ih)'"
        ":force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    completed = _run(
        [
            "ffmpeg", "-v", "error", "-nostdin",
            "-ss", f"{time_ms / 1000:.3f}",
            *_local_input(extension), "-i", str(source),
            "-frames:v", "1", "-vf", scale,
            "-f", "image2pipe", "-vcodec", "png", "pipe:1",
        ],
        timeout=120,
    )
    if completed.returncode != 0 or not completed.stdout:
        raise SourceParseError("source_media_decode_failed")
    if len(completed.stdout) > MAX_VIDEO_FRAME_BYTES:
        raise SourceParseError("source_content_limit")
    return completed.stdout


def _video_frame(
    data: bytes, plan: MediaPlan, span: BlockSpan, collector: Collector,
) -> int:
    with Image.open(BytesIO(data)) as frame:
        frame.verify()
        width, height = frame.size
    locator: dict[str, object] = {
        "kind": "image_region", "frame": span.index, "time_ms": span.start,
        "image_width": width, "image_height": height,
        "char_start": 0, "char_end": 0,
    }
    evidence: dict[str, object] = {
        "sampled_frame": True, "rotation": plan.media.rotation,
    }
    collector.add(
        "",
        locator_kind="image_region",
        locator={**locator, "bbox": {"x": 0, "y": 0, "width": width, "height": height}},
        evidence_meta={**evidence, "processor": PROCESSOR_REF},
        extraction_method="visual_input",
        processor_ref=PROCESSOR_REF,
        keep_empty=True,
    )
    if plan.language is None:
        return 0
    with tempfile.TemporaryDirectory(prefix="df-video-") as work:
        frame_path = Path(work) / "frame.png"
        frame_path.write_bytes(data)
        lines, meta = ocr.ocr_image(frame_path, language=plan.language)
    for line in lines:
        collector.add(
            line.text,
            locator_kind="image_region",
            locator={
                **locator, "char_end": len(line.text),
                "bbox": {"x": line.left, "y": line.top, "width": line.width, "height": line.height},
            },
            evidence_meta={
                **evidence, "processor": ocr.PROCESSOR_REF, "ocr_language": meta["language"],
                "confidence": line.confidence,
            },
            extraction_method="ocr",
            processor_ref=ocr.PROCESSOR_REF,
        )
    return int(bool(lines))


def plan_media(source: Path, *, extension: str) -> MediaPlan:
    if extension not in AUDIO_EXTENSIONS | VIDEO_EXTENSIONS:
        raise SourceParseError("source_format_unsupported")
    info = probe(source, extension=extension)
    if (extension in AUDIO_EXTENSIONS and not info.has_audio) or (
        extension in VIDEO_EXTENSIONS and not info.has_video
    ):
        raise SourceParseError("source_media_invalid")
    uses = [ffmpeg_use()]
    spans: list[BlockSpan] = []
    if info.has_audio:
        if asr.executable() is None:
            raise SourceParseError("source_processor_unavailable")
        _model_path, model_digest = asr.require_model()
        uses.append(
            ProcessorUse(
                ref=asr.PROCESSOR_REF,
                engine="whisper.cpp",
                version=asr.version(),
                model_sha256=model_digest,
                settings_hash=processor_settings_hash({
                    "model_sha256": model_digest, "language": asr.DEFAULT_LANGUAGE,
                    "window_ms": AUDIO_WINDOW_MS, "overlap_ms": AUDIO_WINDOW_OVERLAP_MS,
                    "trim_digital_silence": True,
                    "transcript_segments": MEDIA_BLOCK_CONTRACT,
                }),
            )
        )
        spans.extend(_window_spans(info.duration_ms))
    language = None
    if info.has_video:
        if ocr.executable() is not None:
            language = ocr.selected_language()
            uses.append(ocr.processor_use(language))
        spans.extend(
            BlockSpan(index, time, time + 1, "video_ms")
            for index, time in enumerate(_sample_times(info.duration_ms))
        )
    return MediaPlan(extension, info, tuple(spans), tuple(uses), language)


def stage_media_block(source: Path, plan: MediaPlan, span: BlockSpan) -> bytes:
    if span.unit == "audio_ms":
        return _decode_audio_window(source, span, extension=plan.extension)
    return _frame_png(source, span.start, extension=plan.extension)


def parse_media_block(data: bytes, plan: MediaPlan, span: BlockSpan) -> ParsedBlock:
    collector = Collector()
    if span.unit == "audio_ms":
        speech = _transcribe_window(data, span, collector)
        counts = {"windows": 1, "windows_with_speech": speech}
        refs = {PROCESSOR_REF, asr.PROCESSOR_REF}
    else:
        counts = {"frames": 1, "frames_with_text": _video_frame(data, plan, span, collector)}
        refs = {PROCESSOR_REF, ocr.PROCESSOR_REF}
    return ParsedBlock(
        tuple(collector.items), tuple(use for use in plan.processors if use.ref in refs), counts,
    )


def _same_window_boundary(earlier: FragmentDraft, later: FragmentDraft) -> bool:
    left_index = earlier.locator.get("window_index")
    right_index = later.locator.get("window_index")
    left_start, left_end = earlier.locator.get("start_ms"), earlier.locator.get("end_ms")
    right_start, right_end = later.locator.get("start_ms"), later.locator.get("end_ms")
    return (
        type(left_index) is int and type(right_index) is int and right_index == left_index + 1
        and type(left_end) is int and type(right_start) is int and right_start < left_end
        and type(left_start) is int and type(right_end) is int and left_start < right_end
    )


def _exact_overlap_prefix(earlier: str, later: str) -> str:
    """Return only a literal shared suffix/prefix. Leave uncertain text intact."""
    for size in range(min(len(earlier), len(later), MAX_OVERLAP_TEXT), 1, -1):
        candidate = later[:size]
        if not earlier.endswith(candidate) or not any(char.isalnum() for char in candidate):
            continue
        # A suffix inside an ASCII word is not evidence of a repeated word.
        left = len(earlier) - size
        if left and earlier[left - 1].isascii() and earlier[left - 1].isalnum() and (
            candidate[0].isascii() and candidate[0].isalnum()
        ):
            continue
        if size < len(later) and candidate[-1].isascii() and candidate[-1].isalnum() and (
            later[size].isascii() and later[size].isalnum()
        ):
            continue
        return candidate
    return ""


def _merge_transcripts(parts: list[ParsedBlock]) -> list[FragmentDraft]:
    fragments: list[FragmentDraft] = []
    preceding: list[int] = []
    for part in parts:
        window_start = (
            part.fragments[0].evidence_meta.get("window_start_ms") if part.fragments else None
        )
        preceding = [
            index for index in preceding
            if isinstance(window_start, int)
            and isinstance(end := fragments[index].locator.get("end_ms"), int)
            and end > window_start
        ]
        current: list[int] = []
        for later in part.fragments:
            matched = None
            for index in reversed(preceding):
                earlier = fragments[index]
                if not _same_window_boundary(earlier, later):
                    continue
                repeated = (
                    later.text if earlier.text == later.text
                    else _exact_overlap_prefix(earlier.text, later.text)
                )
                if repeated:
                    matched = index, repeated
                    break
            if matched is None:
                current.append(len(fragments))
                fragments.append(later)
                continue
            index, repeated = matched
            earlier = fragments[index]
            if repeated == later.text:
                continue
            if repeated == earlier.text:
                # The newer window has the complete phrase plus its continuation.
                fragments[index] = later
                current.append(index)
            else:
                suffix = later.text[len(repeated):].lstrip()
                if suffix:
                    current.append(len(fragments))
                    fragments.append(replace(
                        later,
                        text=suffix,
                        locator={**later.locator, "char_end": len(suffix)},
                        evidence_meta={
                            **later.evidence_meta,
                            "window_prefix_chars_removed": len(later.text) - len(suffix),
                        },
                    ))
        preceding = current
    return fragments


def merge_media_blocks(plan: MediaPlan, parts: list[ParsedBlock]) -> ParsedSource:
    if len(parts) != len(plan.spans):
        raise SourceParseError("source_block_incomplete")
    collector = Collector()
    collector.extend(_merge_transcripts(parts))
    windows = sum(part.counts.get("windows", 0) for part in parts)
    windows_with_speech = sum(part.counts.get("windows_with_speech", 0) for part in parts)
    frames = sum(part.counts.get("frames", 0) for part in parts)
    frames_with_text = sum(part.counts.get("frames_with_text", 0) for part in parts)
    limitations: list[str] = []
    if not plan.media.has_audio:
        limitations.append("no_audio_track")
    if plan.media.has_video and plan.language is None:
        limitations.append("frame_ocr_unavailable")
    if windows and not windows_with_speech:
        limitations.append("no_speech_detected")
    return ParsedSource(
        format=plan.extension[1:],
        parser_key=PARSER_KEY,
        parser_version=PARSER_VERSION,
        processor_ref=PROCESSOR_REF,
        extraction_schema_version=2,
        coverage=coverage(
            len(plan.spans), windows=windows, windows_with_speech=windows_with_speech,
            sampled_frames=frames, frames_with_ocr_text=frames_with_text,
            duration_ms=plan.media.duration_ms, audio_track=plan.media.has_audio,
            video_track=plan.media.has_video,
        ),
        processor_evidence=processor_evidence(list(plan.processors)),
        fragments=tuple(collector.items),
        limitations=tuple(limitations),
    )


def parse_media(data: bytes, *, extension: str) -> ParsedSource:
    if extension not in AUDIO_EXTENSIONS | VIDEO_EXTENSIONS:
        raise SourceParseError("source_format_unsupported")
    with tempfile.TemporaryDirectory(prefix="df-media-") as work:
        source = Path(work) / f"source{extension}"
        source.write_bytes(data)
        plan = plan_media(source, extension=extension)
        parts = [
            parse_media_block(stage_media_block(source, plan, span), plan, span)
            for span in plan.spans
        ]
    return merge_media_blocks(plan, parts)


__all__ = [
    "AUDIO_EXTENSIONS",
    "PARSER_KEY",
    "PARSER_VERSION",
    "PROCESSOR_REF",
    "VIDEO_EXTENSIONS",
    "parse_media",
    "probe",
]
