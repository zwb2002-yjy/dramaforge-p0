"""Bounded, thread-scoped projections of authoritative Director receipts."""

from __future__ import annotations

import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.access.models import Project, User
from app.access.project_intent import ProjectIntent
from app.assets.private_edit_media import list_private_edit_media, read_private_edit_media
from app.assets.public_assets import ProjectPublicAssetLinkService, PublicAssetService
from app.assets.public_edit_media import read_public_edit_media
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.shared.errors import NotFoundError, ValidationAppError

_RECEIPT_IDS = frozenset(
    {
        "proposal_id",
        "script_document_id",
        "episode_id",
        "edit_session_id",
        "node_run_id",
        "export_id",
        "artifact_id",
        "subtitle_artifact_id",
    }
)
_RECEIPT_VERSIONS = frozenset({"episode_version", "timeline_version"})
_RECEIPT_HASHES = frozenset({"content_hash", "subtitle_content_hash", "timeline_hash"})
_SAFE_CODE = re.compile(r"[a-zA-Z0-9_.:-]{1,120}")


class ProjectIntentFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: UUID
    version: int
    name: str
    aspect_ratio: str
    target_platform: str
    intent: ProjectIntent


def project_intent_fact(project: Project) -> ProjectIntentFact:
    return ProjectIntentFact(
        project_id=project.id,
        version=project.version,
        name=project.name,
        aspect_ratio=project.aspect_ratio,
        target_platform=project.target_platform,
        intent=ProjectIntent.model_validate(project),
    )


class GoalStateFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    plan_id: UUID | None
    revision: int
    control_epoch: int
    status: str
    desired_state: str
    wait_reason: str | None
    confirmed_objective: str | None = None


def _code(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_CODE.fullmatch(value) else None


def goal_state_fact(run: DirectorMasterRun) -> GoalStateFact:
    return GoalStateFact(
        master_run_id=run.id,
        plan_id=run.current_plan_id,
        revision=run.revision,
        control_epoch=run.control_epoch,
        status=run.status,
        desired_state=run.desired_state,
        wait_reason=_code(run.wait_reason),
        confirmed_objective=run.goal if run.current_plan_id is not None else None,
    )


async def read_goal_state(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor_id: UUID,
    thread_id: UUID,
    run_id: UUID,
) -> GoalStateFact:
    return goal_state_fact(await _owned_goal(
        session, project_id=project_id, actor_id=actor_id, thread_id=thread_id, run_id=run_id,
    ))


async def _owned_goal(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, thread_id: UUID, run_id: UUID,
) -> DirectorMasterRun:
    run = await session.scalar(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.actor_id == actor_id,
            DirectorMasterRun.source_thread_id == thread_id,
        )
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise NotFoundError("Director goal is unavailable in this thread")
    return run


class LedgerFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[dict[str, JsonValue]]
    total: int
    omitted: int


class DirectorLedgerRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: UUID
    thread_id: UUID
    project_version: int
    proposals: LedgerFact
    decisions: LedgerFact
    execution_receipts: LedgerFact


class GoalExecutionRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    run_revision: int
    current_plan_id: UUID | None
    items: list[dict[str, JsonValue]]
    next_offset: int | None


class FilmMaterialsRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[dict[str, JsonValue]]
    more_private_members: bool
    omitted_public_links: int
    omitted_public_items: int


async def read_film_materials(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
) -> FilmMaterialsRead:
    """Return exact source pointers with current creation/export eligibility, never media URLs."""
    actor = await session.get(User, actor_id)
    if actor is None:
        raise NotFoundError("Director actor is unavailable")
    private = await list_private_edit_media(
        session, project.id, slot="visual", limit=6, cursor=None
    )
    rows: list[dict[str, JsonValue]] = []
    for item in private.items:
        try:
            await read_private_edit_media(
                session,
                project_id=project.id,
                reference_id=item.asset_version_reference_id,
                media_kinds=("image", "video"),
                purpose="export",
                asset_id=item.asset_id,
                version_id=item.asset_version_id,
            )
        except ValidationAppError:
            continue
        rows.append(
            {
                "name": item.asset_name,
                "media_kind": item.media_kind,
                "duration_seconds": item.duration_seconds,
                "version": item.version_number,
                "source": {
                    "kind": "asset_version",
                    "asset_id": str(item.asset_id),
                    "asset_version_id": str(item.asset_version_id),
                    "asset_version_reference_id": str(item.asset_version_reference_id),
                },
            }
        )
    links, count = await ProjectPublicAssetLinkService(
        session, actor=actor, project_id=project.id
    ).list(limit=6)
    library = PublicAssetService(session, actor=actor)
    omitted = 0
    for link in links:
        if link.availability != "available":
            continue
        card = await library.read(link.publication_id)
        visual = [
            item
            for item in card.items
            if item.preview_available and item.media_kind in {"image", "video"}
        ]
        omitted += max(0, len(visual) - 3)
        for member in visual[:3]:
            ids = {
                "project_id": project.id,
                "link_id": link.id,
                "publication_id": card.id,
                "item_id": member.id,
            }
            if not await read_public_edit_media(
                session, **ids, purpose="creation"
            ) or not await read_public_edit_media(
                session,
                **ids,
                purpose="export",
            ):
                continue
            rows.append(
                {
                    "name": link.local_label or card.safe_name,
                    "media_kind": member.media_kind,
                    "version": link.version,
                    "duration_seconds": member.duration_ms / 1000
                    if member.duration_ms is not None
                    else None,
                    "source": {
                        "kind": "public_material",
                        "publication_id": str(card.id),
                        "publication_item_id": str(member.id),
                        "public_asset_link_id": str(link.id),
                    },
                }
            )
    return FilmMaterialsRead(
        items=rows,
        more_private_members=private.next_cursor is not None,
        omitted_public_links=max(0, count - len(links)),
        omitted_public_items=omitted,
    )


def _ids(value: object) -> str | None:
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def _receipt_summary(value: dict[str, object] | None) -> dict[str, JsonValue]:
    if value is None:
        return {}
    evidence: dict[str, JsonValue] = {}
    for key in _RECEIPT_IDS:
        if identity := _ids(value.get(key)):
            evidence[key] = identity
    for key in _RECEIPT_VERSIONS:
        version = value.get(key)
        if type(version) is int and version > 0:
            evidence[key] = version
    for key in _RECEIPT_HASHES:
        digest = value.get(key)
        if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
            evidence[key] = digest
    for key in ("shot_ids", "scene_ids"):
        content = value.get(key)
        if isinstance(content, list):
            evidence[key] = [identity for item in content[:8] if (identity := _ids(item))]
            evidence[f"{key}_omitted"] = max(0, len(content) - 8)
    return evidence


def _attempt_summary(row: DirectorBusinessFlowStepAttempt) -> dict[str, JsonValue]:
    return {
        "master_run_id": str(row.supervisor_run_id),
        "plan_id": str(row.plan_id),
        "attempt_id": str(row.id),
        "revision": row.revision,
        "plan_revision": row.plan_revision,
        "control_epoch": row.control_epoch,
        "action": _code(row.action_key),
        "status": row.status,
        "error_code": _code(row.error_code),
        "unresolved_external": row.unresolved_external,
        "node_run_id": str(row.node_run_id) if row.node_run_id else None,
        "receipt": _receipt_summary(row.receipt_ref),
    }


def _goal_attempt_summary(row: DirectorBusinessFlowStepAttempt) -> dict[str, JsonValue]:
    episode = row.input_snapshot.get("episode_number")
    receipt = row.receipt_ref or {}
    summary: dict[str, JsonValue] = {
        **_attempt_summary(row),
        "instance_id": str(row.instance_id),
        "episode_number": episode if type(episode) is int and episode > 0 else None,
        "receipt_code": _code(receipt.get("code")),
    }
    if isinstance(target := receipt.get("review_target"), dict):
        shot_id = _ids(target.get("shot_id"))
        artifact_id = _ids(target.get("artifact_id"))
        stage = _code(target.get("stage"))
        if shot_id and artifact_id and stage in {"image_keyframe", "video"}:
            summary["review_target"] = {
                "shot_id": shot_id, "artifact_id": artifact_id, "stage": stage,
                "review_node_run_id": _ids(target.get("review_node_run_id")),
                "reason": _code(target.get("reason")),
            }
    if isinstance(proof := receipt.get("technical_selection"), dict):
        summary["review_evidence"] = {
            "review_node_run_id": _ids(proof.get("review_node_run_id")),
            "review_artifact_id": _ids(proof.get("review_artifact_id")),
            "human_review_decision_id": _ids(proof.get("human_review_decision_id")),
            "selection_origin": _code(proof.get("selection_origin")),
            "machine_result": _code(proof.get("machine_result")),
        }
    return summary


def _thread_attempts(
    *, project_id: UUID, actor_id: UUID, thread_id: UUID,
) -> Select[tuple[DirectorBusinessFlowStepAttempt]]:
    attempt = DirectorBusinessFlowStepAttempt
    return (
        select(attempt)
        .join(DirectorMasterRun, DirectorMasterRun.id == attempt.supervisor_run_id)
        .where(
            attempt.project_id == project_id,
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.actor_id == actor_id,
            DirectorMasterRun.source_thread_id == thread_id,
        )
    )


async def has_execution_artifact_receipt(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, thread_id: UUID,
) -> bool:
    """Check the full scoped history for artifact evidence before preparing a method."""
    attempt = DirectorBusinessFlowStepAttempt
    query = _thread_attempts(project_id=project_id, actor_id=actor_id, thread_id=thread_id).where(
        attempt.status == "succeeded",
        or_(
            attempt.receipt_ref["artifact_id"].as_string().is_not(None),
            attempt.receipt_ref["subtitle_artifact_id"].as_string().is_not(None),
        ),
    )
    return bool(await session.scalar(select(query.exists())))


async def read_goal_execution(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor_id: UUID,
    thread_id: UUID,
    run_id: UUID,
    delivery_only: bool,
    limit: int,
    offset: int,
) -> GoalExecutionRead:
    """Read actual attempts with their original plan and receipt identities."""
    run = await _owned_goal(
        session, project_id=project_id, actor_id=actor_id, thread_id=thread_id, run_id=run_id,
    )
    attempt = DirectorBusinessFlowStepAttempt
    query = select(attempt).where(
        attempt.project_id == project_id, attempt.supervisor_run_id == run.id,
    )
    if delivery_only:
        query = query.where(attempt.action_key == "complete_film.deliver")
    rows = list(await session.scalars(query.order_by(
        attempt.updated_at.desc(), attempt.id.desc(),
    ).offset(offset).limit(limit + 1)))
    return GoalExecutionRead(
        master_run_id=run.id,
        run_revision=run.revision,
        current_plan_id=run.current_plan_id,
        items=[_goal_attempt_summary(row) for row in rows[:limit]],
        next_offset=offset + limit if len(rows) > limit else None,
    )


async def read_director_ledger(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    thread_id: UUID,
    limit: int = 6,
) -> DirectorLedgerRead:
    """Read metadata only. Raw requests, tool output, source bodies and credentials are omitted."""
    proposals = (
        DirectorProposal.project_id == project.id,
        DirectorProposal.thread_id == thread_id,
        DirectorProposal.created_by == actor_id,
    )
    items = (
        select(
            DirectorProposalItem.id,
            DirectorProposalItem.proposal_id,
            DirectorProposalItem.command,
            DirectorProposalItem.status,
            DirectorProposalItem.expected_target_version,
        )
        .join(DirectorProposal, DirectorProposal.id == DirectorProposalItem.proposal_id)
        .where(
            *proposals,
            DirectorProposalItem.project_id == project.id,
        )
    )

    async def proposal_items(*, pending: bool) -> LedgerFact:
        selected = items.where(
            DirectorProposalItem.status == "pending"
            if pending
            else DirectorProposalItem.status != "pending"
        )
        total = int(
            await session.scalar(select(func.count()).select_from(selected.subquery())) or 0
        )
        rows = (
            await session.execute(
                selected.order_by(
                    (
                        DirectorProposalItem.created_at
                        if pending
                        else DirectorProposalItem.decided_at
                    ).desc(),
                    DirectorProposalItem.id.desc(),
                ).limit(limit)
            )
        ).all()
        return LedgerFact(
            items=[
                {
                    "item_id": str(row.id),
                    "proposal_id": str(row.proposal_id),
                    "command": _code(row.command),
                    "status": row.status,
                    "expected_target_version": row.expected_target_version,
                }
                for row in rows
            ],
            total=total,
            omitted=total - len(rows),
        )

    attempts = _thread_attempts(
        project_id=project.id, actor_id=actor_id, thread_id=thread_id,
    )
    total = int(await session.scalar(select(func.count()).select_from(attempts.subquery())) or 0)
    rows = list(
        await session.scalars(
            attempts.order_by(
                DirectorBusinessFlowStepAttempt.updated_at.desc(),
                DirectorBusinessFlowStepAttempt.id.desc(),
            ).limit(limit)
        )
    )
    results = [_attempt_summary(row) for row in rows]
    return DirectorLedgerRead(
        project_id=project.id,
        thread_id=thread_id,
        project_version=project.version,
        proposals=await proposal_items(pending=True),
        decisions=await proposal_items(pending=False),
        execution_receipts=LedgerFact(items=results, total=total, omitted=total - len(rows)),
    )
