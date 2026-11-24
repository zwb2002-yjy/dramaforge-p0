"""Explicit owner decisions on a verified promotional film version."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.delivery_verification import (
    COMPLETION_RULES,
    DeliveryPackage,
    DeliveryVerifier,
    ProjectDeliveryGoal,
    WorkReferenceReader,
)
from app.director.business_flows import content_hash
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.work_delivery_flows import (
    read_story_scope,
    story_reference_basis,
    story_scope_hash,
)

PROMO_CULTURE_COMMAND = "director.promo_culture_review"


class PromoCultureReviewRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: UUID
    item_id: UUID
    status: Literal["pending", "accepted", "rejected"]
    export_id: UUID
    timeline_version: int


class PromoCultureBasis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    plan_id: UUID
    plan_hash: str
    export_id: UUID
    edit_session_id: UUID
    timeline_version: int = Field(ge=1)
    timeline_hash: str
    mp4_content_hash: str
    srt_content_hash: str
    story_hash: str
    reference_scope: dict[str, str]


def _basis(
    run: DirectorMasterRun, plan: DirectorMasterRunPlan, package: DeliveryPackage,
    story_hash: str, references: dict[str, str],
) -> PromoCultureBasis | None:
    if (
        package.episode_id is not None or package.blockers or package.export_id is None
        or package.edit_session_id is None or package.timeline_version is None
        or not package.timeline_hash or not package.mp4_content_hash or not package.srt_content_hash
    ):
        return None
    return PromoCultureBasis(
        master_run_id=run.id, plan_id=plan.id, plan_hash=plan.plan_hash,
        export_id=package.export_id, edit_session_id=package.edit_session_id,
        timeline_version=package.timeline_version, timeline_hash=package.timeline_hash,
        mp4_content_hash=package.mp4_content_hash, srt_content_hash=package.srt_content_hash,
        story_hash=story_hash, reference_scope=references,
    )


def _review_read(item: DirectorProposalItem, basis: PromoCultureBasis) -> PromoCultureReviewRead:
    assert item.status in ("pending", "accepted", "rejected")
    return PromoCultureReviewRead(
        proposal_id=item.proposal_id, item_id=item.id,
        status=cast(Literal["pending", "accepted", "rejected"], item.status),
        export_id=basis.export_id, timeline_version=basis.timeline_version,
    )


def _verdict_hash(basis: PromoCultureBasis) -> str:
    return content_hash(basis.model_dump(
        mode="json", exclude={"master_run_id", "plan_id", "plan_hash"},
    ))


async def review_promo_version(
    session: AsyncSession, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    package: DeliveryPackage, story_hash: str, references: dict[str, str],
) -> PromoCultureReviewRead | None:
    """Issue at most one decision candidate for this exact approved export and epoch."""
    basis = _basis(run, plan, package, story_hash, references)
    if basis is None:
        return None
    frozen = basis.model_dump(mode="json")
    digest = content_hash(frozen)
    verdict_hash = _verdict_hash(basis)
    existing_verdict = await session.scalar(
        select(DirectorProposalItem).join(DirectorProposal).where(
            DirectorProposalItem.project_id == run.project_id,
            DirectorProposal.created_by == run.actor_id,
            DirectorProposalItem.command == PROMO_CULTURE_COMMAND,
            DirectorProposalItem.status.in_(("accepted", "rejected")),
            DirectorProposalItem.payload["verdict_hash"].as_string() == verdict_hash,
        ).order_by(DirectorProposalItem.decided_at.desc(), DirectorProposalItem.id.desc()).limit(1)
    )
    if existing_verdict is not None:
        return _review_read(existing_verdict, basis)
    proposals = await session.scalars(select(DirectorProposalItem).where(
        DirectorProposalItem.project_id == run.project_id,
        DirectorProposalItem.command == PROMO_CULTURE_COMMAND,
        DirectorProposalItem.payload["review_hash"].as_string() == digest,
    ).order_by(DirectorProposalItem.created_at.desc(), DirectorProposalItem.id.desc()))
    for item in proposals:
        if item.payload.get("basis") != frozen:
            continue
        if item.status in {"accepted", "rejected"} or (
            item.status == "pending" and item.payload.get("control_epoch") == run.control_epoch
        ):
            return _review_read(item, basis)
        if item.status == "pending":
            item.status = "stale"
            item.decided_at = datetime.now(UTC)
    proposal = DirectorProposal(
        project_id=run.project_id, thread_id=run.source_thread_id, created_by=run.actor_id,
        scope_type="project", scope_entity_id=run.project_id, status="pending",
    )
    session.add(proposal)
    await session.flush()
    item = DirectorProposalItem(
        project_id=run.project_id, proposal_id=proposal.id, command=PROMO_CULTURE_COMMAND,
        payload={
            "basis": frozen, "review_hash": digest, "verdict_hash": verdict_hash,
            "control_epoch": run.control_epoch,
        },
        rationale="核对成片能否准确表达已确认的宣传重点与文化内容。",
        impact="判断只关联这个成片版本。",
        status="pending",
    )
    session.add(item)
    await session.flush()
    return _review_read(item, basis)


async def promo_decision_is_current(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor_id: UUID,
    item_id: UUID | None,
    read_delivery: DeliveryVerifier,
    read_references: WorkReferenceReader,
) -> bool:
    item = await session.get(DirectorProposalItem, item_id) if item_id else None
    if (
        item is None or item.project_id != project_id
        or item.command != PROMO_CULTURE_COMMAND or item.status != "pending"
    ):
        return False
    try:
        basis = PromoCultureBasis.model_validate(item.payload.get("basis"))
    except ValidationError:
        return False
    if (
        content_hash(basis.model_dump(mode="json")) != item.payload.get("review_hash")
        or _verdict_hash(basis) != item.payload.get("verdict_hash")
    ):
        return False
    project = await session.scalar(select(Project).where(
        Project.id == project_id,
        Project.deleted_at.is_(None),
        Project.work_type == "animation_promo",
    ).with_for_update())
    if project is None:
        return False
    run = await session.scalar(select(DirectorMasterRun).where(
        DirectorMasterRun.id == basis.master_run_id,
        DirectorMasterRun.project_id == project_id,
        DirectorMasterRun.actor_id == actor_id,
    ).with_for_update().execution_options(populate_existing=True))
    if (
        run is None or run.current_plan_id != basis.plan_id or run.desired_state != "run"
        or run.status not in {"waiting", "running"}
        or run.control_epoch != item.payload.get("control_epoch")
    ):
        return False
    plan = await session.get(DirectorMasterRunPlan, basis.plan_id)
    if plan is None or plan.plan_hash != basis.plan_hash:
        return False
    try:
        declared = COMPLETION_RULES.validate_python(plan.plan_data.get("completion"))
    except ValidationError:
        return False
    if len(declared) != 1 or not isinstance(declared[0], ProjectDeliveryGoal):
        return False
    story = await read_story_scope(session, project_id=project_id, goal=declared[0])
    if story is None:
        return False
    package = await read_delivery(
        project_id=project_id, episode_id=None,
        edit_session_id=None, timeline_version=None, export_id=None,
    )
    references = await story_reference_basis(story, project_id, read_references)
    return _basis(run, plan, package, story_scope_hash(story), references) == basis
