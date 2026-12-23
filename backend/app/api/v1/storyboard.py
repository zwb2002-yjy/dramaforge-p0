"""Storyboard API."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import Field
from sqlalchemy import func, select

from app.access.models import Project
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.schemas.scenes import (
    AnimaticDialogueTrackRead,
    SceneActionRead,
    SceneMergeHistoryRead,
    SceneOperationPreviewRead,
    SceneSummaryRead,
    SceneWorkspaceRead,
)
from app.api.schemas.storyboard import (
    AssetAdoptionEligibilityRead,
    AssetAdoptionReceiptRead,
    AssetCandidateBody,
    AssetCardRead,
    AssetCreateBody,
    AssetFromArtifactBody,
    AssetImageExecutionInput,
    AssetImagePlanInput,
    AssetRead,
    AssetTagCreate,
    AssetTagRead,
    AssetTagsUpdate,
    AssetUpdateBody,
    AssetVersionRead,
    AssetVideoExecutionInput,
    AssetVideoPlanInput,
    AssetVoiceExecutionInput,
    AssetVoicePlanInput,
    CandidateReceiptRead,
    CanvasRevisionRead,
    EpisodeRead,
    GeneratedStoryProposalRead,
    MergeConfirmation,
    PromoteBody,
    ReorderConfirmation,
    SceneMergeBody,
    SceneRead,
    SceneReorderBody,
    SceneSplitBody,
    ScriptDocumentRead,
    ScriptImportBody,
    ScriptImportResponse,
    ScriptWorkspaceRead,
    ShotCanvasUpdateBody,
    ShotCanvasUpdateResponse,
    ShotChangePayload,
    ShotChangeProposalCreate,
    ShotChangeProposalRead,
    ShotChangeProposalResult,
    ShotRead,
    SplitConfirmation,
    StoryOperationRead,
    StoryProposalCreateBody,
    StoryProposalRead,
)
from app.assets.asset_card_service import AssetCardReadService
from app.assets.from_artifact_service import (
    AssetFromArtifactRequest,
    AssetFromArtifactService,
    scene_dialogue_tracks,
)
from app.assets.initial_asset import InitialAssetRegistration, insert_initial_asset
from app.assets.models import (
    Asset,
    AssetTag,
    AssetTagLink,
    AssetVersion,
    CanvasRevision,
    Episode,
    Scene,
    SceneMergeHistory,
    ScriptDocument,
    Shot,
    ShotChangeProposal,
)
from app.assets.research_bodies import content_hash
from app.assets.scene_service import SceneStructureService
from app.assets.script_import import IMPORT_OUTCOME_CREATED, import_script
from app.assets.tag_service import AssetTagService
from app.assets.version_service import AssetVersionService
from app.contracts.production_commands import ExecutionReceipt
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.proposal_service import (
    PartialApplyInput,
    PartialApplyResult,
    ProposalService,
)
from app.director.story_expression_read import read_applied_story_expressions
from app.director.story_generation import StoryGenerationRequest, StoryGenerationService
from app.director.story_proposal import create_story_proposal
from app.production.application.events import append_delivery_facts_changed
from app.production.application.facts import ProductionFacts
from app.production.asset_commands import (
    AssetExecutionRead,
    list_asset_executions,
    submit_asset_execution,
    submit_asset_video_execution,
    submit_asset_voice_batch,
    submit_asset_voice_execution,
)
from app.production.asset_plan import (
    AssetExecutionPlanRead,
    AssetVideoPlanRead,
    AssetVoicePlanRead,
    build_asset_image_plan,
    build_asset_video_plan,
    build_asset_voice_plan,
)
from app.production.models import (
    ShotReferenceBinding,
)
from app.production.shot_reference_bindings import (
    BindingCreate,
    BindingUpdate,
    ResolvedReferenceRead,
    ShotReferenceBindingRead,
    ShotReferenceService,
)
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.workbench.scene_service import SceneWorkspaceService
from app.workbench.scene_summary import SceneSummaryService

router = APIRouter(tags=["storyboard"], dependencies=[Depends(require_selected_workspace)])


def _operation_read(item: DirectorProposalItem) -> StoryOperationRead:
    payload = {key: value for key, value in (item.payload or {}).items()
               if key != "_story_request_fingerprint"}
    return StoryOperationRead(
        id=item.id,
        command=item.command,
        action=str(payload.get("action") or "create"),
        key=str(payload.get("key") or item.command),
        expected_target_version=item.expected_target_version,
        rationale=item.rationale,
        impact=item.impact,
        payload=payload,
    )


async def _story_proposal_read(
    session: SessionDep,
    *,
    project_id: UUID,
    proposal: DirectorProposal,
) -> StoryProposalRead:
    items = list(
        (
            await session.execute(
                select(DirectorProposalItem)
                .where(DirectorProposalItem.proposal_id == proposal.id)
                .order_by(DirectorProposalItem.created_at, DirectorProposalItem.id)
            )
        )
        .scalars()
        .all()
    )
    items.sort(key=lambda item: int(str((item.payload or {}).get("sort_order") or 0)))
    return StoryProposalRead(
        id=proposal.id,
        project_id=project_id,
        status=proposal.status,
        summary=("Story authoring proposal: script draft → typed Canonical Story diff"),
        created_at=proposal.created_at,
        operations=[_operation_read(item) for item in items],
    )


@router.post(
    "/projects/{project_id}/story/proposals",
    response_model=StoryProposalRead,
    status_code=201,
)
async def create_project_story_proposal(
    project_id: UUID,
    body: StoryProposalCreateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> StoryProposalRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    result = await create_story_proposal(
        session,
        project_id=project.id,
        actor=user,
        brief=body.brief,
        filename=body.filename,
        draft_text=body.draft_text,
        idempotency_key=body.idempotency_key,
        authored_by_owner=True,
    )
    await session.commit()
    return await _story_proposal_read(session, project_id=project.id, proposal=result.proposal)


@router.post(
    "/projects/{project_id}/story/proposals/generate",
    response_model=GeneratedStoryProposalRead,
    status_code=201,
)
async def generate_project_story_proposal(
    project_id: UUID,
    body: StoryGenerationRequest,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> GeneratedStoryProposalRead:
    """Generate one script draft and persist only its reviewable typed proposal."""

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    result = await StoryGenerationService(session).generate_proposal(
        project=project,
        actor=user,
        request=body,
    )
    proposal = await _story_proposal_read(
        session,
        project_id=project.id,
        proposal=result.proposal.proposal,
    )
    return GeneratedStoryProposalRead(
        proposal=proposal,
        draft_text=result.draft_text,
        director_evidence=result.evidence,
    )


@router.get(
    "/projects/{project_id}/story/proposals",
    response_model=list[StoryProposalRead],
)
async def list_project_story_proposals(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[StoryProposalRead]:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposals = list(
        (
            await session.execute(
                select(DirectorProposal)
                .where(
                    DirectorProposal.project_id == project.id,
                    DirectorProposal.scope_type == "project",
                )
                .order_by(DirectorProposal.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        await _story_proposal_read(session, project_id=project.id, proposal=proposal)
        for proposal in proposals
    ]


@router.get(
    "/projects/{project_id}/story/proposals/{proposal_id}",
    response_model=StoryProposalRead,
)
async def get_project_story_proposal(
    project_id: UUID,
    proposal_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> StoryProposalRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposal = await session.scalar(
        select(DirectorProposal).where(
            DirectorProposal.id == proposal_id,
            DirectorProposal.project_id == project.id,
            DirectorProposal.scope_type == "project",
        )
    )
    if proposal is None:
        raise NotFoundError("story proposal not found")
    return await _story_proposal_read(session, project_id=project.id, proposal=proposal)


@router.post(
    "/projects/{project_id}/story/proposals/{proposal_id}/apply",
    response_model=PartialApplyResult,
)
async def apply_project_story_proposal(
    project_id: UUID,
    proposal_id: UUID,
    body: PartialApplyInput,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> PartialApplyResult:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposal = await session.scalar(
        select(DirectorProposal).where(
            DirectorProposal.id == proposal_id,
            DirectorProposal.project_id == project.id,
            DirectorProposal.scope_type == "project",
        )
    )
    if proposal is None:
        raise NotFoundError("story proposal not found")

    # Retrying an applied proposal is idempotent.
    if proposal.status in {"applied", "decided"}:
        items = list(
            (
                await session.execute(
                    select(DirectorProposalItem).where(
                        DirectorProposalItem.proposal_id == proposal.id
                    )
                )
            )
            .scalars()
            .all()
        )
        return PartialApplyResult(
            accepted=[item.id for item in items if item.status == "accepted"],
            rejected=[item.id for item in items if item.status == "rejected"],
            failed=[],
        )

    service = ProposalService(session, actor=user)
    result = await service.partial_apply(
        project=project,
        proposal_id=proposal.id,
        apply_input=body,
    )
    await session.commit()
    return result


def _script_proposal_read(proposal: ShotChangeProposal) -> ShotChangeProposalRead:
    return ShotChangeProposalRead(
        id=proposal.id,
        shot_id=proposal.shot_id,
        summary=proposal.summary,
        base_shot_version=proposal.base_shot_version,
        replacement_payload=proposal.replacement_payload,
        affected_node_keys=list(proposal.affected_node_keys),
        reusable_artifact_ids=list(proposal.reusable_artifact_ids),
        status=proposal.status,
        confirmed_revision_id=proposal.confirmed_revision_id,
        created_at=proposal.created_at,
        confirmed_at=proposal.confirmed_at,
    )

def _shot_read(shot: Shot) -> ShotRead:
    return ShotRead(
        id=shot.id,
        scene_id=shot.scene_id,
        shot_number=shot.shot_number,
        shot_type=shot.shot_type,
        camera_move=shot.camera_move,
        visual_description=shot.visual_description,
        dialogue=shot.dialogue,
        duration_seconds=shot.duration_seconds,
        sort_order=shot.sort_order,
        status=shot.status,
        version=shot.version,
    )


@router.get("/projects/{project_id}/script", response_model=ScriptWorkspaceRead)
async def get_project_script(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ScriptWorkspaceRead:
    """Return the Script workspace for reading (raw text + Episodes/Scenes).

    This is a read-only workspace. It returns HTTP 200 with ``document=None`` and
    ``episodes=[]`` when no script has been imported yet — the frontend treats
    that as the empty state, not an error. Safe script replacement / re-parse
    (which must reconcile stale Scene/Shot rows) is a later Story-domain task and
    is NOT satisfied by re-POSTing ``/scripts/import`` here.
    """
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)

    doc = (
        await session.execute(
            select(ScriptDocument)
            .where(ScriptDocument.project_id == project_id)
            .order_by(ScriptDocument.created_at.desc(), ScriptDocument.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    episode_rows = (
        await session.execute(
            select(Episode)
            .where(Episode.project_id == project_id)
            .order_by(Episode.episode_number, Episode.id)
        )
    ).scalars().all()

    scenes_by_episode: dict[UUID, list[SceneRead]] = {}
    scene_rows = await session.execute(
        select(
            Scene.episode_id,
            Scene.id,
            Scene.scene_number,
            Scene.location_name,
            Scene.time_of_day,
            Scene.synopsis,
            Scene.version,
            func.count(Shot.id).label("shot_count"),
        )
        .join(Episode, Episode.id == Scene.episode_id)
        .outerjoin(Shot, (Shot.scene_id == Scene.id) & (Shot.project_id == project_id))
        .where(Episode.project_id == project_id)
        .group_by(Scene.id)
        .order_by(Scene.episode_id, Scene.scene_number, Scene.id)
    )
    for row in scene_rows:
        scenes_by_episode.setdefault(row.episode_id, []).append(
            SceneRead(
                id=row.id, scene_number=row.scene_number, location_name=row.location_name,
                time_of_day=row.time_of_day, synopsis=row.synopsis,
                shot_count=row.shot_count, version=row.version,
            )
        )
    episodes = [
        EpisodeRead(
            id=episode.id, episode_number=episode.episode_number, title=episode.title,
            synopsis=episode.synopsis, scenes=scenes_by_episode.get(episode.id, []),
            version=episode.version,
        )
        for episode in episode_rows
    ]

    document = (
        ScriptDocumentRead(
            script_document_id=doc.id,
            filename=doc.filename,
            content_hash=doc.content_hash,
            format=doc.format,
            raw_text=doc.raw_text,
            version=doc.version,
        )
        if doc is not None
        else None
    )
    evidence = (
        await read_applied_story_expressions(session, project=project, actor=user, document=doc)
        if doc is not None else []
    )
    return ScriptWorkspaceRead(document=document, episodes=episodes, expression_evidence=evidence)


@router.post("/projects/{project_id}/scripts/import", response_model=ScriptImportResponse)
async def import_project_script(
    project_id: UUID,
    body: ScriptImportBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ScriptImportResponse:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    result = await import_script(
        session,
        project_id=project_id,
        actor_id=user.id,
        filename=body.filename,
        text=body.text,
        actor=user,
        authored_by_owner=True,
    )
    # Canonical references are intentionally not fabricated during import.
    if result.outcome == IMPORT_OUTCOME_CREATED:
        await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return ScriptImportResponse(
        script_document_id=result.script_document_id,
        episode_id=result.episode_id,
        scene_count=result.scene_count,
        shot_count=result.shot_count,
        shot_ids=result.shot_ids,
        content_hash=result.content_hash,
        import_outcome=result.outcome,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/change-proposals",
    response_model=ShotChangeProposalResult,
    status_code=201,
)
async def create_shot_change_proposal(
    project_id: UUID,
    shot_id: UUID,
    body: ShotChangeProposalCreate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ShotChangeProposalResult:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    # Serialize same-key creation before the read-and-insert window: a concurrent
    # retry must return the committed proposal, not hit the unique constraint.
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    shot = (
        await session.execute(
            select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
        )
    ).scalar_one_or_none()
    if shot is None:
        raise NotFoundError("shot not found")
    existing = (
        await session.execute(
            select(ShotChangeProposal).where(
                ShotChangeProposal.project_id == project_id,
                ShotChangeProposal.idempotency_key == body.idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return ShotChangeProposalResult(
            proposal=_script_proposal_read(existing),
            impact={
                "affected_shot_ids": [str(existing.shot_id)],
                "invalidated_node_keys": list(existing.affected_node_keys),
                "reusable_artifact_ids": list(existing.reusable_artifact_ids),
            },
        )
    if shot.version != body.expected_version:
        raise ConflictError(
            "shot change proposal base version conflict",
            details={"expected_version": body.expected_version, "actual_version": shot.version},
        )
    # Validate the replacement payload at the boundary: unknown/invalid fields
    # fail closed here so no malformed proposal is persisted.
    try:
        ShotChangePayload.model_validate(dict(body.replacement_payload))
    except Exception as exc:  # noqa: BLE001 — surface a domain-consistent error
        raise ValidationAppError(
            f"invalid shot change replacement payload: {exc}",
            details={"code": "INVALID_SHOT_CHANGE_PAYLOAD"},
        ) from exc
    proposal = ShotChangeProposal(
        project_id=project_id,
        shot_id=shot.id,
        created_by=user.id,
        idempotency_key=body.idempotency_key,
        summary=body.summary,
        base_shot_version=shot.version,
        replacement_payload=dict(body.replacement_payload),
        affected_node_keys=list(body.affected_node_keys),
        reusable_artifact_ids=list(body.reusable_artifact_ids),
    )
    session.add(proposal)
    await session.commit()
    return ShotChangeProposalResult(
        proposal=_script_proposal_read(proposal),
        impact={
            "affected_shot_ids": [str(shot.id)],
            "invalidated_node_keys": list(proposal.affected_node_keys),
            "reusable_artifact_ids": list(proposal.reusable_artifact_ids),
        },
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/change-proposals",
    response_model=list[ShotChangeProposalRead],
)
async def list_shot_change_proposals(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[ShotChangeProposalRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = (
        await session.execute(
            select(ShotChangeProposal)
            .where(
                ShotChangeProposal.project_id == project_id,
                ShotChangeProposal.shot_id == shot_id,
            )
            .order_by(ShotChangeProposal.created_at.desc())
        )
    ).scalars().all()
    return [_script_proposal_read(row) for row in rows]


@router.post(
    "/projects/{project_id}/shots/{shot_id}/change-proposals/{proposal_id}/confirm",
    response_model=ShotChangeProposalRead,
)
async def confirm_shot_change_proposal(
    project_id: UUID,
    shot_id: UUID,
    proposal_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ShotChangeProposalRead:
    """Apply a confirmed agent proposal atomically (§19.5).

    User acceptance is the operation that applies the proposal: lock the Shot,
    require the proposal to be ``awaiting_confirmation`` and its base version to
    still match the Shot, validate the persisted replacement payload, compute the
    complete resulting Shot canvas state (current Shot + validated overrides),
    write that exact state to both a new ``source="assistant"`` CanvasRevision
    and the Shot, bump the Shot version, and mark the proposal applied — all in
    one transaction. Confirming an already-applied proposal is idempotent: it
    returns the existing result without creating another revision or bumping the
    version. A stale proposal whose base version no longer matches the Shot fails
    with Conflict and never overwrites newer user edits.
    """
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposal = (
        await session.execute(
            select(ShotChangeProposal).where(
                ShotChangeProposal.id == proposal_id,
                ShotChangeProposal.project_id == project_id,
                ShotChangeProposal.shot_id == shot_id,
            )
        )
    ).scalar_one_or_none()
    if proposal is None:
        raise NotFoundError("shot change proposal not found")
    if proposal.status == "applied":
        # Idempotent retry: no new revision, no version bump.
        return _script_proposal_read(proposal)
    if proposal.status != "awaiting_confirmation":
        raise ConflictError("shot change proposal is not awaiting confirmation")

    shot = (
        await session.execute(
            select(Shot)
            .where(Shot.id == shot_id, Shot.project_id == project_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if shot is None:
        raise NotFoundError("shot not found")
    if shot.version != proposal.base_shot_version:
        raise ConflictError(
            "shot change proposal base version conflict",
            details={
                "expected_version": proposal.base_shot_version,
                "actual_version": shot.version,
            },
        )

    # Re-validate the persisted payload (defense-in-depth against legacy JSON).
    try:
        payload = ShotChangePayload.model_validate(dict(proposal.replacement_payload))
    except Exception as exc:  # noqa: BLE001 — surface a domain-consistent error
        raise ValidationAppError(
            f"invalid shot change replacement payload: {exc}",
            details={"code": "INVALID_SHOT_CHANGE_PAYLOAD"},
        ) from exc

    # Complete resulting state = current Shot canvas + validated overrides.
    # A proposal is a partial replacement; fields not present keep the current
    # Shot value, and the exact same complete state goes to both the CanvasRevision
    # and the Shot.
    new_visual = (
        payload.visual_description
        if payload.visual_description is not None
        else shot.visual_description
    )
    new_shot_type = payload.shot_type if payload.shot_type is not None else shot.shot_type
    new_camera_move = payload.camera_move if payload.camera_move is not None else shot.camera_move
    new_dialogue = payload.dialogue if payload.dialogue is not None else shot.dialogue
    if payload.duration_seconds is not None:
        new_duration = payload.duration_seconds
    else:
        new_duration = shot.duration_seconds

    latest_revision = (
        await session.execute(
            select(func.max(CanvasRevision.revision_number)).where(
                CanvasRevision.shot_id == shot.id
            )
        )
    ).scalar_one()
    revision = CanvasRevision(
        project_id=project_id,
        shot_id=shot.id,
        revision_number=int(latest_revision or 0) + 1,
        base_shot_version=shot.version,
        visual_description=new_visual,
        shot_type=new_shot_type,
        camera_move=new_camera_move,
        dialogue=new_dialogue,
        duration_seconds=new_duration,
        source="assistant",
        created_by=user.id,
    )
    session.add(revision)
    await session.flush()

    shot.visual_description = new_visual
    shot.shot_type = new_shot_type
    shot.camera_move = new_camera_move
    shot.dialogue = new_dialogue
    shot.duration_seconds = new_duration
    shot.version += 1

    proposal.status = "applied"
    proposal.confirmed_revision_id = revision.id
    proposal.confirmed_at = datetime.now(UTC)
    await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return _script_proposal_read(proposal)

@router.patch(
    "/projects/{project_id}/shots/{shot_id}/canvas",
    response_model=ShotCanvasUpdateResponse,
)
async def update_shot_canvas(
    project_id: UUID,
    shot_id: UUID,
    body: ShotCanvasUpdateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ShotCanvasUpdateResponse:
    """Persist an immutable CanvasRevision and advance the Shot version."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = (
        await session.execute(
            select(Shot)
            .where(Shot.id == shot_id, Shot.project_id == project_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if shot is None:
        raise NotFoundError("shot not found")
    if shot.version != body.expected_version:
        raise ConflictError(
            "shot canvas version conflict",
            details={"expected_version": body.expected_version, "actual_version": shot.version},
        )
    latest_revision = (
        await session.execute(
            select(func.max(CanvasRevision.revision_number)).where(
                CanvasRevision.shot_id == shot.id
            )
        )
    ).scalar_one()
    revision = CanvasRevision(
        project_id=project_id,
        shot_id=shot.id,
        revision_number=int(latest_revision or 0) + 1,
        base_shot_version=shot.version,
        visual_description=body.visual_description,
        shot_type=body.shot_type,
        camera_move=body.camera_move,
        dialogue=body.dialogue,
        duration_seconds=body.duration_seconds or shot.duration_seconds,
        source=body.source,
        created_by=user.id,
    )
    shot.visual_description = body.visual_description
    shot.shot_type = body.shot_type
    shot.camera_move = body.camera_move
    shot.dialogue = body.dialogue
    if body.duration_seconds is not None:
        shot.duration_seconds = body.duration_seconds
    shot.version += 1
    session.add(revision)
    await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return ShotCanvasUpdateResponse(
        shot=_shot_read(shot), revision_id=revision.id, revision_number=revision.revision_number
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/canvas-revisions",
    response_model=list[CanvasRevisionRead],
)
async def list_shot_canvas_revisions(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[CanvasRevisionRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot_exists = (
        await session.execute(
            select(Shot.id).where(Shot.id == shot_id, Shot.project_id == project_id)
        )
    ).scalar_one_or_none()
    if shot_exists is None:
        raise NotFoundError("shot not found")
    rows = (
        await session.execute(
            select(CanvasRevision)
            .where(CanvasRevision.project_id == project_id, CanvasRevision.shot_id == shot_id)
            .order_by(CanvasRevision.revision_number.desc())
        )
    ).scalars().all()
    return [
        CanvasRevisionRead(
            id=row.id,
            revision_number=row.revision_number,
            base_shot_version=row.base_shot_version,
            visual_description=row.visual_description,
            shot_type=row.shot_type,
            camera_move=row.camera_move,
            dialogue=row.dialogue,
            duration_seconds=row.duration_seconds,
            source=row.source,
            created_at=row.created_at,
        )
        for row in rows
    ]

@router.get("/projects/{project_id}/shots", response_model=list[ShotRead])
async def list_project_shots(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[ShotRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = list(
        (
            await session.execute(
                select(Shot)
                .where(Shot.project_id == project_id)
                .order_by(Shot.sort_order, Shot.shot_number)
            )
        )
        .scalars()
        .all()
    )
    return [_shot_read(row) for row in rows]


@router.get(
    "/projects/{project_id}/shots/{shot_id}/dialogue-track",
    response_model=AnimaticDialogueTrackRead,
)
async def read_animatic_dialogue_track(
    project_id: UUID, shot_id: UUID, user: CurrentUser, session: SessionDep
) -> AnimaticDialogueTrackRead:
    """Recheck only the current shot before or during audio preview."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = await session.scalar(
        select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
    )
    if shot is None:
        raise NotFoundError("shot not found")
    tracks = await scene_dialogue_tracks(session, project_id, [shot])
    return AnimaticDialogueTrackRead.model_validate(tracks[str(shot_id)])


@router.get(
    "/projects/{project_id}/episodes/{episode_id}/scene-merge-history",
    response_model=list[SceneMergeHistoryRead],
)
async def scene_merge_history(
    project_id: UUID,
    episode_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> list[SceneMergeHistoryRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = await session.scalars(
        select(SceneMergeHistory)
        .where(
            SceneMergeHistory.project_id == project_id, SceneMergeHistory.episode_id == episode_id
        )
        .order_by(SceneMergeHistory.created_at.desc(), SceneMergeHistory.id)
        .limit(limit)
        .offset(offset)
    )
    return [SceneMergeHistoryRead.model_validate(row) for row in rows]


@router.get("/projects/{project_id}/scenes", response_model=list[SceneSummaryRead])
async def list_scene_summaries(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[SceneSummaryRead]:
    summaries = await SceneSummaryService(session).list_summaries(project_id=project_id, actor=user)
    return [SceneSummaryRead.model_validate(summary) for summary in summaries]


@router.get(
    "/projects/{project_id}/scenes/{scene_id}/workspace",
    response_model=SceneWorkspaceRead,
)
async def get_scene_workspace(
    project_id: UUID,
    scene_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> SceneWorkspaceRead:
    workspace = await SceneWorkspaceService(session).get_workspace(
        project_id=project_id, scene_id=scene_id, actor=user
    )
    return SceneWorkspaceRead.model_validate(workspace)


def _scene_structure_service(session: SessionDep) -> SceneStructureService:
    return SceneStructureService(
        session, lock_experiment_ids=ProductionFacts(session).lock_experiment_ids_for_shots,
    )


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/reorder-preview",
    response_model=SceneOperationPreviewRead,
)
async def reorder_scene_preview(
    project_id: UUID, scene_id: UUID, body: SceneReorderBody, user: CurrentUser, session: SessionDep
) -> SceneOperationPreviewRead:
    preview = await _scene_structure_service(session).preview(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        operation="reorder",
        args=body.model_dump(),
        target_scene_id=body.target_scene_id,
    )
    return SceneOperationPreviewRead.model_validate(preview)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/reorder",
    response_model=SceneActionRead,
)
async def reorder_scene(
    project_id: UUID,
    scene_id: UUID,
    body: ReorderConfirmation,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene = await _scene_structure_service(session).reorder(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        new_scene_number=body.new_scene_number,
        target_scene_id=body.target_scene_id,
        preview_fingerprint=body.preview_fingerprint,
    )
    await session.commit()
    return SceneActionRead(id=scene.id, scene_number=scene.scene_number)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/copy",
    response_model=SceneActionRead,
    status_code=201,
)
async def copy_scene(
    project_id: UUID,
    scene_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene = await _scene_structure_service(session).copy(
        project_id=project_id, scene_id=scene_id, actor=user
    )
    await session.commit()
    return SceneActionRead(id=scene.id, scene_number=scene.scene_number)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/split-preview",
    response_model=SceneOperationPreviewRead,
)
async def split_scene_preview(
    project_id: UUID,
    scene_id: UUID,
    body: SceneSplitBody,
    user: CurrentUser,
    session: SessionDep,
) -> SceneOperationPreviewRead:
    preview = await _scene_structure_service(session).preview(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        operation="split",
        args=body.model_dump(),
    )
    return SceneOperationPreviewRead.model_validate(preview)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/split",
    response_model=SceneActionRead,
    status_code=201,
)
async def split_scene(
    project_id: UUID,
    scene_id: UUID,
    body: SplitConfirmation,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene = await _scene_structure_service(session).split(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        at_shot_number=body.at_shot_number,
        title=body.title,
        location_name=body.location_name,
        time_of_day=body.time_of_day,
        preview_fingerprint=body.preview_fingerprint,
    )
    await session.commit()
    return SceneActionRead(id=scene.id, scene_number=scene.scene_number)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/merge-preview",
    response_model=SceneOperationPreviewRead,
)
async def merge_scene_preview(
    project_id: UUID,
    scene_id: UUID,
    body: SceneMergeBody,
    user: CurrentUser,
    session: SessionDep,
) -> SceneOperationPreviewRead:
    preview = await _scene_structure_service(session).preview(
        project_id=project_id,
        scene_id=scene_id,
        operation="merge",
        args=body.model_dump(),
        target_scene_id=body.target_scene_id,
        actor=user,
    )
    return SceneOperationPreviewRead.model_validate(preview)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/merge",
    response_model=SceneActionRead,
)
async def merge_scene(
    project_id: UUID,
    scene_id: UUID,
    body: MergeConfirmation,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene, history_id = await _scene_structure_service(session).merge(
        project_id=project_id,
        scene_id=scene_id,
        target_scene_id=body.target_scene_id,
        actor=user,
        preview_fingerprint=body.preview_fingerprint,
    )
    await session.commit()
    return SceneActionRead(
        id=scene.id, scene_number=scene.scene_number, merge_history_id=history_id
    )


AssetPlanInput = Annotated[
    AssetImagePlanInput | AssetVoicePlanInput | AssetVideoPlanInput,
    Field(discriminator="stage"),
]


AssetExecutionInput = Annotated[
    AssetImageExecutionInput | AssetVoiceExecutionInput | AssetVideoExecutionInput,
    Field(discriminator="stage"),
]


def _asset_read(asset: Asset, *, tags: list[str] | None = None) -> AssetRead:
    return AssetRead(
        id=asset.id,
        project_id=asset.project_id,
        kind=asset.kind,
        name=asset.name,
        description=asset.description,
        metadata=dict(asset.metadata_json),
        status=asset.status,
        tags=list(tags or []),
        version=asset.version,
        created_at=asset.created_at,
        updated_at=asset.updated_at,
    )


async def _asset_tag_names(session: SessionDep, asset_id: UUID) -> list[str]:
    rows = (
        await session.execute(
            select(AssetTag.name)
            .join(AssetTagLink, AssetTagLink.tag_id == AssetTag.id)
            .where(AssetTagLink.asset_id == asset_id)
            .order_by(AssetTag.normalized_name)
        )
    ).scalars()
    return list(rows)


def _version_read(version: AssetVersion) -> AssetVersionRead:
    return AssetVersionRead(
        base_publication_id=version.base_publication_id,
        base_public_asset_link_id=version.base_public_asset_link_id,
        id=version.id,
        asset_id=version.asset_id,
        version_number=version.version_number,
        kind=version.kind,
        name=version.name,
        description=version.description,
        metadata=dict(version.metadata_json),
        status=version.status,
        created_by=version.created_by,
        created_at=version.created_at,
    )


@router.get("/projects/{project_id}/assets", response_model=list[AssetRead])
async def list_project_assets(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    kind: str | None = None,
    status: str | None = None,
    name: str | None = None,
    tags: str | None = None,
) -> list[AssetRead]:
    tag_list = [item.strip() for item in tags.split(",") if item.strip()] if tags else None
    rows = await AssetTagService(session).list_assets(
        project_id=project_id,
        actor=user,
        kind=kind,
        status=status,
        name=name,
        tags=tag_list,
    )
    asset_ids = [row.id for row in rows]
    tag_rows = (
        (
            await session.execute(
                select(AssetTagLink.asset_id, AssetTag.name)
                .join(AssetTag, AssetTag.id == AssetTagLink.tag_id)
                .where(AssetTagLink.asset_id.in_(asset_ids))
                .order_by(AssetTag.normalized_name)
            )
        ).all()
        if asset_ids
        else []
    )
    tags_by_asset: dict[UUID, list[str]] = {asset_id: [] for asset_id in asset_ids}
    for asset_id, tag_name in tag_rows:
        tags_by_asset[asset_id].append(tag_name)
    return [_asset_read(row, tags=tags_by_asset[row.id]) for row in rows]


@router.post("/projects/{project_id}/assets", response_model=AssetRead, status_code=201)
async def create_project_asset(
    project_id: UUID,
    body: AssetCreateBody,
    response: Response,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    key = body.request_key.strip() if body.request_key is not None else None
    if key == "":
        raise ValidationAppError("请求键不能为空")
    link_id = body.base_public_asset_link_id
    if link_id is not None and (not key or body.status == "recycled"):
        raise ValidationAppError("新项目变体需要请求键及可用状态")
    digest = content_hash(body.model_dump(mode="json", exclude={"request_key"})) if key else None
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    if key:
        prev = await session.scalar(
            select(Asset).where(Asset.project_id == project_id, Asset.creation_request_key == key)
        )
        if prev is not None:
            if prev.creation_request_hash != digest:
                raise ConflictError(
                    "请求键已用于另一项创建决定", details={"code": "ASSET_CREATION_REQUEST_REUSED"}
                )
            response.status_code = 200
            return _asset_read(prev, tags=await _asset_tag_names(session, prev.id))
    if await session.scalar(
        select(Asset.id).where(
            Asset.project_id == project_id, Asset.kind == body.kind, Asset.name == body.name
        )
    ):
        raise ConflictError("项目中已有同类别、同名素材", details={"code": "ASSET_NAME_TAKEN"})
    publication_id = await AssetVersionService(session).public_base(
        project_id=project_id,
        asset_kind=body.kind,
        actor=user,
        link_id=link_id,
    )
    asset, _ = await insert_initial_asset(
        session, project_id=project_id, actor_id=user.id,
        registration=InitialAssetRegistration(
            kind=body.kind, name=body.name, description=body.description, status=body.status,
            metadata=dict(body.metadata), key=key, request_hash=digest,
            publication_id=publication_id, public_link_id=link_id,
        ),
    )
    tags = await AssetTagService(session).set_asset_tags(
        project_id=project_id,
        asset_id=asset.id,
        actor=user,
        names=list(body.tags),
    )
    await session.commit()
    return _asset_read(asset, tags=[tag.name for tag in tags])


@router.post(
    "/projects/{project_id}/assets/{asset_id}/execution-plan",
    response_model=AssetExecutionPlanRead | AssetVoicePlanRead | AssetVideoPlanRead,
)
async def plan_asset_media(
    project_id: UUID,
    asset_id: UUID,
    body: AssetPlanInput,
    user: CurrentUser,
    session: SessionDep,
) -> AssetExecutionPlanRead | AssetVoicePlanRead | AssetVideoPlanRead:
    """Read-only asset plan: zero Graph/NodeRun/Provider side effects."""
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    if isinstance(body, AssetVoicePlanInput):
        return await build_asset_voice_plan(
            session, project=project, asset_id=asset_id, body=body.request
        )
    if isinstance(body, AssetVideoPlanInput):
        return await build_asset_video_plan(
            session, project=project, asset_id=asset_id, body=body.request
        )
    return await build_asset_image_plan(
        session, project=project, asset_id=asset_id, body=body.request
    )


@router.post(
    "/projects/{project_id}/assets/{asset_id}/executions",
    response_model=ExecutionReceipt,
)
async def submit_asset_execution_route(
    project_id: UUID,
    asset_id: UUID,
    body: AssetExecutionInput,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> ExecutionReceipt:
    """One explicit asset command; the original receipt is returned on replay."""
    if isinstance(body, AssetVideoExecutionInput):
        receipt = await submit_asset_video_execution(
            session,
            actor=user,
            project_id=project_id,
            asset_id=asset_id,
            body=body.request,
            idempotency_key=idempotency_key,
        )
    elif isinstance(body, AssetVoiceExecutionInput):
        voice_submit = (
            submit_asset_voice_batch
            if body.request.max_provider_operations > 1
            else submit_asset_voice_execution
        )
        receipt = await voice_submit(
            session,
            actor=user,
            project_id=project_id,
            asset_id=asset_id,
            body=body.request,
            idempotency_key=idempotency_key,
        )
    else:
        receipt = await submit_asset_execution(
            session,
            actor=user,
            project_id=project_id,
            asset_id=asset_id,
            body=body.request,
            idempotency_key=idempotency_key,
        )
    await session.commit()
    return receipt


@router.get(
    "/projects/{project_id}/assets/{asset_id}/executions",
    response_model=list[AssetExecutionRead],
)
async def read_asset_executions(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AssetExecutionRead]:
    """Read the original NodeRuns for this asset; no model resolution or Provider call."""
    return await list_asset_executions(
        session, actor=user, project_id=project_id, asset_id=asset_id
    )


@router.patch("/projects/{project_id}/assets/{asset_id}", response_model=AssetRead)
async def update_project_asset(
    project_id: UUID,
    asset_id: UUID,
    body: AssetUpdateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    asset = (
        await session.execute(
            select(Asset)
            .where(Asset.id == asset_id, Asset.project_id == project_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if asset is None:
        raise NotFoundError("asset not found")
    if asset.version != body.expected_version:
        raise ConflictError(
            "asset version conflict",
            details={"expected_version": body.expected_version, "actual_version": asset.version},
        )
    publication, link = await AssetVersionService(session).version_base(asset, user, kind=body.kind)
    if link and asset.current_version_id is None:
        raise ConflictError(
            "请先明确采用项目变体候选", details={"code": "ASSET_VARIANT_REQUIRES_ADOPTION"}
        )
    next_version = asset.version + 1
    asset.kind = body.kind
    asset.name = body.name
    asset.description = body.description
    asset.metadata_json = dict(body.metadata)
    asset.status = body.status
    asset.version = next_version
    current_formals = (
        (
            await session.execute(
                select(AssetVersion)
                .where(
                    AssetVersion.project_id == project_id,
                    AssetVersion.asset_id == asset.id,
                    AssetVersion.status == "formal",
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for current in current_formals:
        current.status = "historical"
    version = AssetVersion(
        project_id=project_id,
        asset_id=asset.id,
        version_number=next_version,
        kind=body.kind,
        name=body.name,
        description=body.description,
        metadata_json=dict(body.metadata),
        status="formal",
        base_publication_id=publication,
        base_public_asset_link_id=link,
        created_by=user.id,
    )
    session.add(version)
    await session.flush()
    asset.current_version_id = version.id
    tags = await AssetTagService(session).set_asset_tags(
        project_id=project_id,
        asset_id=asset.id,
        actor=user,
        names=list(body.tags),
    )
    await session.commit()
    return _asset_read(asset, tags=[tag.name for tag in tags])


@router.get(
    "/projects/{project_id}/assets/{asset_id}/versions",
    response_model=list[AssetVersionRead],
)
async def list_asset_versions(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AssetVersionRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    asset_exists = (
        await session.execute(
            select(Asset.id).where(Asset.id == asset_id, Asset.project_id == project_id)
        )
    ).scalar_one_or_none()
    if asset_exists is None:
        raise NotFoundError("asset not found")
    rows = (
        (
            await session.execute(
                select(AssetVersion)
                .where(AssetVersion.project_id == project_id, AssetVersion.asset_id == asset_id)
                .order_by(AssetVersion.version_number.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_version_read(row) for row in rows]


@router.get("/projects/{project_id}/asset-tags", response_model=list[AssetTagRead])
async def list_asset_tags(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AssetTagRead]:
    tags = await AssetTagService(session).list_tags(project_id=project_id, actor=user)
    return [
        AssetTagRead(
            id=tag.id,
            project_id=tag.project_id,
            name=tag.name,
            normalized_name=tag.normalized_name,
        )
        for tag in tags
    ]


@router.post("/projects/{project_id}/asset-tags", response_model=AssetTagRead, status_code=201)
async def create_asset_tag(
    project_id: UUID,
    body: AssetTagCreate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetTagRead:
    tag = await AssetTagService(session).create_tag(
        project_id=project_id, actor=user, name=body.name
    )
    await session.commit()
    return AssetTagRead(
        id=tag.id,
        project_id=tag.project_id,
        name=tag.name,
        normalized_name=tag.normalized_name,
    )


@router.put("/projects/{project_id}/assets/{asset_id}/tags", response_model=list[AssetTagRead])
async def set_asset_tags(
    project_id: UUID,
    asset_id: UUID,
    body: AssetTagsUpdate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> list[AssetTagRead]:
    tags = await AssetTagService(session).set_asset_tags(
        project_id=project_id, asset_id=asset_id, actor=user, names=list(body.tags)
    )
    await session.commit()
    return [
        AssetTagRead(
            id=tag.id,
            project_id=tag.project_id,
            name=tag.name,
            normalized_name=tag.normalized_name,
        )
        for tag in tags
    ]


@router.post(
    "/projects/{project_id}/assets/{asset_id}/recycle",
    response_model=AssetRead,
)
async def recycle_asset(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    asset = await AssetTagService(session).recycle_asset(
        project_id=project_id, asset_id=asset_id, actor=user
    )
    response = _asset_read(asset, tags=await _asset_tag_names(session, asset.id))
    await session.commit()
    return response


@router.post(
    "/projects/{project_id}/assets/{asset_id}/restore",
    response_model=AssetRead,
)
async def restore_asset(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    asset = await AssetTagService(session).restore_asset(
        project_id=project_id, asset_id=asset_id, actor=user
    )
    response = _asset_read(asset, tags=await _asset_tag_names(session, asset.id))
    await session.commit()
    return response


@router.post(
    "/projects/{project_id}/assets/from-artifact",
    response_model=AssetAdoptionReceiptRead,
    status_code=201,
)
async def create_asset_from_artifact(
    project_id: UUID,
    body: AssetFromArtifactBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=160),
) -> AssetAdoptionReceiptRead:
    """Adopt one artifact and return its immutable first-adoption receipt."""
    from app.assets.public_assets import PublicDisplay

    receipt = await AssetFromArtifactService(session).create_with_receipt(
        project_id=project_id,
        actor=user,
        request=AssetFromArtifactRequest(
            kind=body.kind,
            name=body.name,
            artifact_id=body.artifact_id,
            description=body.description,
            metadata=body.metadata,
            reference_role=body.reference_role,
            target_asset_id=body.target_asset_id,
            expected_asset_version=body.expected_asset_version,
        ),
        request_key=idempotency_key,
        eligibility_fingerprint=body.eligibility_fingerprint,
        public_display=(
            PublicDisplay(
                name=body.public_display.name,
                description=body.public_display.description,
                style_labels=body.public_display.style_labels,
            )
            if body.public_display is not None
            else None
        ),
    )
    await session.commit()
    if not receipt.created:
        response.status_code = 200
    return AssetAdoptionReceiptRead(
        asset_id=receipt.asset_id,
        asset_version_id=receipt.asset_version_id,
        accepted_asset_revision=receipt.accepted_asset_revision,
        publication_id=receipt.publication_id,
    )


@router.get(
    "/projects/{project_id}/assets/adoption-eligibility",
    response_model=AssetAdoptionEligibilityRead,
)
async def read_asset_adoption_eligibility(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    artifact_id: UUID | None = None,
    asset_version_id: UUID | None = None,
) -> AssetAdoptionEligibilityRead:
    """Project-owner preview of the verified generated members and their availability."""
    from app.assets.public_assets import PublicAssetService

    eligibility = await PublicAssetService(session, actor=user).adoption_eligibility(
        project_id, artifact_id=artifact_id, asset_version_id=asset_version_id,
    )
    preview = AssetAdoptionEligibilityRead.model_validate(eligibility)
    if asset_version_id is None:
        return preview
    from app.contracts.film_character_impact import FilmCharacterVersionImpact
    from app.director.business_flows import BusinessFlowService
    from app.director.film_character_impact import FilmReferenceImpactReader
    from app.director.master_run_plan_catalog import MasterRunPlanCatalog
    from app.production.film_port import FilmProduction

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    flows = BusinessFlowService(session, project=project, actor=user)
    production = FilmProduction(session)
    catalog = MasterRunPlanCatalog(
        session, project=project, actor=user, flows=flows, film_production=production,
    )
    impact = await FilmReferenceImpactReader(
        session, project=project, actor=user, catalog=catalog, flows=flows, production=production,
    ).adoption(asset_version_id)
    if impact is None:
        return preview
    if isinstance(impact, FilmCharacterVersionImpact):
        return preview.model_copy(update={"character_version_impact": impact})
    return preview.model_copy(update={"scene_version_impact": impact})


@router.get("/projects/{project_id}/assets/{asset_id}/card", response_model=AssetCardRead)
async def read_asset_card(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> AssetCardRead:
    card = await AssetCardReadService(session).read_card(
        project_id=project_id, asset_id=asset_id, actor=user
    )
    return AssetCardRead.model_validate(card)


@router.post(
    "/projects/{project_id}/assets/{asset_id}/versions",
    response_model=CandidateReceiptRead,
    status_code=201,
)
async def create_asset_candidate(
    project_id: UUID,
    asset_id: UUID,
    body: AssetCandidateBody,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _csrf: CsrfDep,
) -> CandidateReceiptRead:
    request_hash = hashlib.sha256(
        f"candidate:{asset_id}:{body.expected_asset_version}:{body.name or ''}:"
        f"{body.description or ''}:{body.base_public_asset_link_id or ''}".encode()
    ).hexdigest()
    receipt = await AssetVersionService(session).create_candidate_with_receipt(
        project_id=project_id,
        asset_id=asset_id,
        actor=user,
        expected_asset_version=body.expected_asset_version,
        request_key=body.request_key,
        request_hash=request_hash,
        name=body.name,
        description=body.description,
        metadata_json=dict(body.metadata),
        base_public_asset_link_id=body.base_public_asset_link_id,
    )
    await session.commit()
    if not receipt.created:
        response.status_code = 200
    return CandidateReceiptRead(
        asset_id=receipt.asset_id,
        asset_version_id=receipt.asset_version_id,
        version_number=receipt.version_number,
        created_asset_revision=receipt.created_asset_revision,
    )


@router.post(
    "/projects/{project_id}/assets/{asset_id}/versions/{version_id}/promote",
    response_model=AssetAdoptionReceiptRead,
    status_code=201,
)
async def promote_asset_version(
    project_id: UUID,
    asset_id: UUID,
    version_id: UUID,
    body: PromoteBody,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _csrf: CsrfDep,
) -> AssetAdoptionReceiptRead:
    from app.assets.public_assets import PublicDisplay

    display = (
        PublicDisplay(
            name=body.public_display.name,
            description=body.public_display.description,
            style_labels=body.public_display.style_labels,
        )
        if body.public_display is not None
        else None
    )
    receipt = await AssetVersionService(session).promote_with_receipt(
        project_id=project_id,
        asset_id=asset_id,
        version_id=version_id,
        actor=user,
        expected_asset_version=body.expected_asset_version,
        request_key=body.request_key,
        public_display=display,
        eligibility_fingerprint=body.eligibility_fingerprint,
    )
    await session.commit()
    if not receipt.created:
        response.status_code = 200
    return AssetAdoptionReceiptRead(
        asset_id=receipt.asset_id,
        asset_version_id=receipt.asset_version_id,
        accepted_asset_revision=receipt.accepted_asset_revision,
        publication_id=receipt.publication_id,
    )


@router.post(
    "/projects/{project_id}/assets/{asset_id}/versions/{version_id}/reject",
    response_model=AssetVersionRead,
)
async def reject_asset_version(
    project_id: UUID,
    asset_id: UUID,
    version_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetVersionRead:

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    version = await AssetVersionService(session).reject(
        project_id=project_id, asset_id=asset_id, version_id=version_id, actor=user
    )
    await session.commit()
    return _version_read(version)


def _binding_read(binding: ShotReferenceBinding) -> ShotReferenceBindingRead:
    return ShotReferenceBindingRead(
        id=binding.id,
        project_id=binding.project_id,
        shot_id=binding.shot_id,
        stage=binding.stage,
        public_asset_link_id=binding.public_asset_link_id,
        publication_item_id=binding.publication_item_id,
        asset_id=binding.asset_id,
        asset_version_id=binding.asset_version_id,
        artifact_id=binding.artifact_id,
        resolution_mode=binding.resolution_mode,
        purpose=binding.purpose,
        label=binding.label,
        sort_order=binding.sort_order,
        metadata=dict(binding.metadata_json),
        version=binding.version,
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/references",
    response_model=list[ShotReferenceBindingRead],
)
async def list_shot_references(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[ShotReferenceBindingRead]:
    bindings = await ShotReferenceService(session).list_bindings(
        project_id=project_id, shot_id=shot_id, actor=user
    )
    return [_binding_read(binding) for binding in bindings]


@router.post(
    "/projects/{project_id}/shots/{shot_id}/references",
    response_model=ShotReferenceBindingRead,
    status_code=201,
)
async def create_shot_reference(
    project_id: UUID,
    shot_id: UUID,
    body: BindingCreate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ShotReferenceBindingRead:
    binding = await ShotReferenceService(session).create_binding(
        project_id=project_id, shot_id=shot_id, actor=user, body=body
    )
    await session.commit()
    return _binding_read(binding)


@router.patch(
    "/projects/{project_id}/references/{binding_id}",
    response_model=ShotReferenceBindingRead,
)
async def update_shot_reference(
    project_id: UUID,
    binding_id: UUID,
    body: BindingUpdate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ShotReferenceBindingRead:
    binding = await ShotReferenceService(session).update_binding(
        project_id=project_id, binding_id=binding_id, actor=user, body=body
    )
    await session.commit()
    return _binding_read(binding)


@router.delete(
    "/projects/{project_id}/references/{binding_id}",
    status_code=204,
)
async def delete_shot_reference(
    project_id: UUID,
    binding_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> None:
    await ShotReferenceService(session).delete_binding(
        project_id=project_id, binding_id=binding_id, actor=user
    )
    await session.commit()


@router.post(
    "/projects/{project_id}/shots/{shot_id}/references/resolve",
    response_model=list[ResolvedReferenceRead],
)
async def resolve_shot_references(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[ResolvedReferenceRead]:
    return await ShotReferenceService(session).resolve_shot(
        project_id=project_id, shot_id=shot_id, actor=user
    )
