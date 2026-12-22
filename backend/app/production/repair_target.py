"""Freeze the observed review Artifact without changing production input authority."""

from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import Shot
from app.contracts.production_facts import SUCCESSFUL_NODE_RUN_STATUSES
from app.delivery.models import HumanReviewDecision
from app.execution.models import Artifact, NodeRun
from app.production.formal_selection import is_shot_media_candidate
from app.production.review_gate import (
    STAGE_REVIEW_KIND,
    latest_review_decision,
    subject_fingerprint,
)
from app.shared.errors import ConflictError

_SHA256 = r"^[0-9a-f]{64}$"


class _RepairTargetSubject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: UUID
    stage: Literal["formal_keyframe", "formal_video"]
    expected_shot_version: int = Field(ge=1, strict=True)


class RepairArtifactTarget(_RepairTargetSubject):
    """Exact selection for preview, with a comparison hash when the reader has one."""

    artifact_hash: str | None = Field(default=None, pattern=_SHA256)


class FrozenRepairArtifactTarget(_RepairTargetSubject):
    """Server-observed exact selection; confirmation must repeat this identity."""

    artifact_hash: str = Field(pattern=_SHA256)


async def freeze_repair_artifact_target(
    session: AsyncSession,
    *,
    shot: Shot,
    target: RepairArtifactTarget | FrozenRepairArtifactTarget,
    lock: bool,
) -> FrozenRepairArtifactTarget:
    if (shot.version or 1) != target.expected_shot_version:
        raise ConflictError(
            "镜头版本已变化，请回到审片核对后重新预览。",
            details={"code": "REPAIR_TARGET_STALE"},
        )
    expected_type = "image" if target.stage == "formal_keyframe" else "video"
    formal_id = (
        shot.formal_keyframe_artifact_id
        if expected_type == "image"
        else shot.formal_video_artifact_id
    )
    query = select(Artifact).where(
        Artifact.id == target.artifact_id,
        Artifact.project_id == shot.project_id,
        Artifact.artifact_type == expected_type,
        Artifact.deleted_at.is_(None),
        Artifact.storage_state.in_(("available", "stored")),
    ).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(read=True)
    artifact = await session.scalar(query)
    if (
        artifact is None
        or not re.fullmatch(_SHA256, artifact.content_hash or "")
        or (
            artifact.id != formal_id
            and not await is_shot_media_candidate(
                session, project_id=shot.project_id, shot_id=shot.id,
                artifact_id=artifact.id, keyframe=expected_type == "image",
            )
        )
    ):
        raise ConflictError(
            "当前素材不是本镜头可核对的审片对象，请重新选择。",
            details={"code": "REPAIR_TARGET_UNAVAILABLE"},
        )
    if target.artifact_hash is not None and target.artifact_hash != artifact.content_hash:
        raise ConflictError(
            "审片素材已变化，请核对新素材后重新预览。",
            details={"code": "REPAIR_TARGET_STALE"},
        )
    return FrozenRepairArtifactTarget(
        artifact_id=artifact.id,
        stage=target.stage,
        expected_shot_version=target.expected_shot_version,
        artifact_hash=artifact.content_hash,
    )

class FrozenRepairRejection(BaseModel):
    """Existing latest human rejection as issue evidence, not as production authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: UUID
    subject_fingerprint: str = Field(pattern=_SHA256)
    reason: str


async def read_current_repair_rejection(
    session: AsyncSession,
    *,
    shot: Shot,
    target: FrozenRepairArtifactTarget,
    lock: bool,
) -> FrozenRepairRejection | None:
    """Re-read the same verdict head and verify the exact bytes it judged."""
    kind = STAGE_REVIEW_KIND[target.stage]
    rows = await session.scalars(
        select(HumanReviewDecision).where(
            HumanReviewDecision.project_id == shot.project_id,
            HumanReviewDecision.artifact_id == target.artifact_id,
            HumanReviewDecision.review_kind == kind,
        ).execution_options(populate_existing=True),
    )
    latest = latest_review_decision(rows.all())
    if latest is None or latest.shot_id != shot.id or latest.decision != "rejected":
        return None

    checked_evidence = (
        select(Artifact)
        .join(NodeRun, NodeRun.result_artifact_id == Artifact.id)
        .where(
            NodeRun.id == latest.review_node_run_id,
            NodeRun.project_id == shot.project_id,
            NodeRun.status.in_(SUCCESSFUL_NODE_RUN_STATUSES),
            Artifact.id == latest.review_artifact_id,
            Artifact.project_id == shot.project_id,
            Artifact.deleted_at.is_(None),
            Artifact.storage_state.in_(("available", "stored")),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        checked_evidence = checked_evidence.with_for_update(of=Artifact, read=True)
    evidence = await session.scalar(checked_evidence)
    if evidence is None or latest.subject_fingerprint != subject_fingerprint(
        artifact_id=target.artifact_id,
        artifact_content_hash=target.artifact_hash,
        review_kind=kind,
        review_node_run_id=latest.review_node_run_id,
        review_artifact_id=evidence.id,
        review_evidence_hash=evidence.content_hash,
    ):
        return None
    return FrozenRepairRejection(
        decision_id=latest.id, subject_fingerprint=latest.subject_fingerprint, reason=latest.reason,
    )
