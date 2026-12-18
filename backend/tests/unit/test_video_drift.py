"""Deterministic temporal-review sampling and evidence tests."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path

import cv2
import numpy as np
import pytest
from app.api.v1.production import get_artifact_video_frame
from app.api.v1.review_editing import read_review_summary
from app.consistency.video_drift import (
    VIDEO_DRIFT_POLICY_ID,
    VIDEO_DRIFT_POLICY_STATUS,
    VIDEO_DRIFT_SAMPLING_VERSION,
    VideoFrameSample,
    decide_video_drift,
    extract_video_samples,
    read_video_evidence,
    score_video_samples,
)
from sqlalchemy.ext.asyncio import AsyncSession
from tests.unit.test_review_gate import _artifact, _env, _review_run


def _make_sample_mp4(path: Path) -> bytes:
    writer = cv2.VideoWriter(
        str(path),
        cv2.VideoWriter_fourcc(*"mp4v"),
        10.0,
        (64, 64),
    )
    if not writer.isOpened():
        pytest.skip("OpenCV MP4 writer is unavailable in this environment")
    try:
        for index in range(30):
            if index < 10:
                color = (0, 0, 255)
            elif index < 20:
                color = (0, 255, 0)
            else:
                color = (255, 0, 0)
            writer.write(np.full((64, 64, 3), color, dtype=np.uint8))
    finally:
        writer.release()
    return path.read_bytes()


def test_video_samples_include_stable_anchors_and_scene_roles(tmp_path: Path) -> None:
    video_bytes = _make_sample_mp4(tmp_path / "drift.mp4")
    first = extract_video_samples(video_bytes)
    second = extract_video_samples(video_bytes)
    streamed = extract_video_samples(tmp_path / "drift.mp4")
    assert first == streamed

    assert {sample.role for sample in first}.issuperset({"start", "mid", "end"})
    assert [(sample.role, sample.timestamp_seconds) for sample in first] == [
        (sample.role, sample.timestamp_seconds) for sample in second
    ]
    assert first[0].timestamp_seconds == 0.0
    assert first[-1].timestamp_seconds >= first[0].timestamp_seconds
    assert all(sample.image_bytes.startswith(b"\x89PNG") for sample in first)


@pytest.mark.parametrize("unavailable_role", [None, "scene_change_2"])
async def test_review_summary_links_available_scene_change_frames(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    unavailable_role: str | None,
) -> None:
    path = tmp_path / "review.mp4"
    clip = _make_sample_mp4(path)
    decoded = extract_video_samples(path)
    samples = score_video_samples(decoded, canonical_image_bytes=decoded[0].image_bytes)
    scene_roles = {"scene_change_1", "scene_change_2"}
    assert scene_roles <= {sample["role"] for sample in samples}
    for sample in samples:
        if sample["role"] == unavailable_role:
            sample.update(status="unavailable", frame_content_hash=None)

    actor, project, shot = await _env(session)
    video = await _artifact(session, project_id=project.id, artifact_type="video")
    video.content_hash, video.byte_size = sha256(clip).hexdigest(), len(clip)
    evidence = await _artifact(session, project_id=project.id, artifact_type="document")
    evidence.mime_type = "application/json"
    review = await _review_run(
        session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
        node_key="video_drift_review", upstream_artifact_id=video.id,
        review_artifact_id=evidence.id,
    )
    evidence.produced_by_run_id = review.id
    review.output_summary = {
        "status": "needs_human",
        "video_artifact_id": str(video.id),
        "video_content_hash": video.content_hash,
        "video_drift_policy": {"sampling_version": VIDEO_DRIFT_SAMPLING_VERSION},
        "samples": samples,
    }
    await session.flush()

    class ClipStore:
        async def iter_bytes(self, *, object_key: str) -> AsyncIterator[bytes]:
            assert object_key == video.object_key
            yield clip

    monkeypatch.setattr("app.storage.minio_store.get_object_store", ClipStore)
    summary = await read_review_summary(
        project.id, shot.id, actor, session, video.id,
        review_kind="video_drift", stage="formal_video",
    )
    assert summary.evidence is not None
    assert summary.evidence.source_content_hash == video.content_hash
    assert summary.decision is None and "set_formal" not in summary.allowed_actions
    frames = {frame.role: frame for frame in summary.evidence.frames}
    for role in sorted(scene_roles):
        frame = frames[role]
        if role == unavailable_role:
            assert frame.delivery_path is None and frame.unavailable_reason
        else:
            assert frame.delivery_path == (
                f"/api/v1/projects/{project.id}/artifacts/{video.id}/video-frames/{role}"
            )
            response = await get_artifact_video_frame(project.id, video.id, role, actor, session)
            assert sha256(response.body).hexdigest() == frame.frame_content_hash


def test_video_samples_are_hashed_for_human_review() -> None:
    samples = [
        VideoFrameSample(0.0, "start", b"start"),
        VideoFrameSample(1.0, "mid", b"mid"),
        VideoFrameSample(2.0, "end", b"end"),
    ]
    rows = score_video_samples(samples, canonical_image_bytes=b"canonical")

    assert len(rows) == 3
    assert all(row["status"] == "available_for_human_review" for row in rows)
    assert all(row["rule_version"] == VIDEO_DRIFT_SAMPLING_VERSION for row in rows)
    assert all(len(str(row["frame_content_hash"])) == 64 for row in rows)
    assert len({str(row["canonical_content_hash"]) for row in rows}) == 1
    assert all("score" not in row for row in rows)
    assert all("embedding" not in row for row in rows)
    assert all("threshold" not in row for row in rows)
    assert VIDEO_DRIFT_POLICY_STATUS == "HUMAN_REVIEW_REQUIRED"


async def test_native_review_yields_and_keeps_its_file_until_cancelled_decode_finishes(
    tmp_path, monkeypatch
):
    started, finish = threading.Event(), threading.Event()
    paths = [tmp_path / "one", tmp_path / "two"]
    for path in paths:
        path.write_bytes(b"synthetic")
    entered = []
    reactor_thread = threading.get_ident()

    def decode(path):
        assert threading.get_ident() != reactor_thread
        entered.append(path)
        started.set()
        assert finish.wait(timeout=5) and path.read_bytes() == b"synthetic"
        return [VideoFrameSample(0, "start", b"synthetic")]

    monkeypatch.setattr("app.consistency.video_drift.extract_video_samples", decode)
    first = asyncio.create_task(read_video_evidence(paths[0], b"image"))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        second = asyncio.create_task(read_video_evidence(paths[1], b"image"))
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done() and entered == [paths[0]]
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await second)[0]["role"] == "start"
    assert entered == paths
    assert VIDEO_DRIFT_POLICY_ID == "live-dialogue-temporal-review-v1"


def test_video_drift_decision_always_requires_human_review() -> None:
    rows = [
        {"status": "available_for_human_review", "frame_content_hash": "a" * 64},
        {"status": "available_for_human_review", "frame_content_hash": "b" * 64},
    ]
    assert decide_video_drift(rows) == {
        "status": "needs_human",
        "reason": "temporal_identity_requires_human_review",
        "total_frames": 2,
        "policy_id": VIDEO_DRIFT_POLICY_ID,
    }
