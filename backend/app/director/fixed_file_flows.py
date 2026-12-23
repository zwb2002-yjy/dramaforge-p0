"""File operations explicitly confirmed in the existing project conversation."""

from __future__ import annotations

from pathlib import PurePosixPath
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import ProjectFileRevision
from app.assets.source_processors.media import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS
from app.director.assistant_models import DirectorMessage
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.business_flows import (
    RESEARCH_IMPORT_V1,
    SOURCE_EXTRACT_V1,
    BusinessFlowDefinition,
    BusinessFlowService,
    content_hash,
    project_flow,
)
from app.director.fixed_file_flow_observations import reconcile_file_flow as reconcile_file_flow
from app.director.master_run_models import DirectorMasterRun
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposal
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_proposal import get_or_create_project_thread
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.errors import ConflictError

_FIXED_SOURCE_EXTENSIONS = {".pdf", *AUDIO_EXTENSIONS, *VIDEO_EXTENSIONS}


async def confirm_source_extraction(
    session: AsyncSession,
    *,
    project: Project,
    actor: User,
    revision: ProjectFileRevision,
    event: EventLog,
) -> None:
    if PurePosixPath(revision.filename).suffix.lower() not in _FIXED_SOURCE_EXTENSIONS:
        return
    await confirm_file_flow(
        session, project=project, actor=actor, definition=SOURCE_EXTRACT_V1,
        accepted_request_key=str(event.event_id),
        goal=f"本地识别资料「{revision.filename}」",
        inputs={
            "file_revision_id": str(revision.id),
            "attempt": revision.attempt,
            "processor_profile_revision": revision.processor_profile_revision,
            "event_id": str(event.event_id),
        },
    )


async def source_flow_for_attempt(
    session: AsyncSession, *, project_id: UUID, revision_id: UUID, attempt: int,
) -> DirectorBusinessFlowInstance | None:
    flow = DirectorBusinessFlowInstance
    instance: DirectorBusinessFlowInstance | None = await session.scalar(
        select(flow).where(
            flow.project_id == project_id,
            flow.definition_key == SOURCE_EXTRACT_V1.definition_key,
            flow.input_data["file_revision_id"].as_string() == str(revision_id),
            flow.input_data["attempt"].as_integer() == attempt,
        ),
    )
    return instance


def _origin_request_key(definition: BusinessFlowDefinition, request_key: str) -> str:
    return f"file-flow:{definition.definition_key}:{content_hash(request_key)}"


async def confirmed_file_flow_for_request(
    session: AsyncSession,
    *,
    project_id: UUID,
    definition: BusinessFlowDefinition,
    request_key: str,
) -> DirectorBusinessFlowInstance | None:
    instance: DirectorBusinessFlowInstance | None = await session.scalar(
        select(DirectorBusinessFlowInstance)
        .join(
            DirectorMasterRun,
            DirectorMasterRun.id == DirectorBusinessFlowInstance.supervisor_run_id,
        )
        .join(DirectorTurn, DirectorTurn.id == DirectorMasterRun.origin_turn_id)
        .where(
            DirectorBusinessFlowInstance.project_id == project_id,
            DirectorBusinessFlowInstance.definition_key == definition.definition_key,
            DirectorTurn.request_key == _origin_request_key(definition, request_key),
        ),
    )
    return instance


async def confirm_file_flow(
    session: AsyncSession,
    *,
    project: Project,
    actor: User,
    definition: BusinessFlowDefinition,
    accepted_request_key: str,
    goal: str,
    inputs: dict[str, object],
) -> DirectorBusinessFlowInstance:
    """Record an already explicit UI decision through the shared Proposal Apply gate."""
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    request_key = _origin_request_key(definition, accepted_request_key)
    existing = await confirmed_file_flow_for_request(
        session,
        project_id=project.id,
        definition=definition,
        request_key=accepted_request_key,
    )
    if existing is not None:
        if existing.input_hash != content_hash(inputs):
            raise ConflictError("文件操作已绑定不同的处理依据")
        return existing
    thread = await get_or_create_project_thread(session, project_id=project.id, actor=actor)
    origin = DirectorTurn(
        workspace_id=project.workspace_id,
        project_id=project.id,
        actor_id=actor.id,
        thread_id=thread.id,
        turn_kind="agent",
        scope_type="project",
        scope_entity_id=project.id,
        request_key=request_key,
        context_hash=content_hash(inputs),
        intent_snapshot={"purpose": "user_request", "operation": definition.definition_key},
        input_versions=inputs,
        request_summary={"request": {"intent": "create_goal", "content": goal}},
        response_summary={"model_calls": 0, "tool_calls": 0},
        transport_status="not_required",
        status="completed",
    )
    session.add(origin)
    await session.flush()
    session.add(
        DirectorMessage(
            project_id=project.id,
            thread_id=thread.id,
            turn_id=origin.id,
            ordinal=0,
            role="user",
            content=goal,
            created_by=actor.id,
        )
    )
    service = MasterRunService(session, actor=actor, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal=goal)
    proposal = DirectorProposal(
        project_id=project.id,
        thread_id=thread.id,
        scope_type="project",
        scope_entity_id=project.id,
        created_by=actor.id,
    )
    session.add(proposal)
    await session.flush()
    plan = await service.append_plan(
        run_id=run.id,
        proposal_id=proposal.id,
        created_by_turn_id=origin.id,
        plan_data={
            "goal": goal,
            "flows": [project_flow(definition, project.id, inputs)],
            "dependencies": [],
            "completion": [{"rule_id": "business_flow_completed_v1"}],
            "input_versions": {},
            "limits": {
                "max_model_calls": int(definition == RESEARCH_IMPORT_V1),
                "max_tool_calls": 0,
                "max_provider_calls": 0,
            },
            "decision_basis": {
                "expected_run_revision": run.revision,
                "expected_control_epoch": run.control_epoch,
                "current_plan_id": None,
                "current_plan_revision": None,
            },
        },
    )
    await ProposalService(session, actor=actor).partial_apply(
        project=project,
        proposal_id=proposal.id,
        apply_input=PartialApplyInput(
            decisions=[ProposalDecision(item_id=plan.decision_ref, decision="accepted")],
        ),
    )
    flows = BusinessFlowService(session, actor=actor, project=project)
    instance, = await flows.list_for_run(run.id)
    if definition == RESEARCH_IMPORT_V1:
        execution = await session.get(DirectorTurn, UUID(str(inputs["turn_id"])))
        if (
            execution is None or execution.project_id != project.id
            or execution.actor_id != actor.id
        ):
            raise ConflictError("研究轮次不属于当前目标")
        execution.master_run_id = run.id
        execution.plan_revision = plan.revision
    await reconcile_file_flow(session, flows=flows, run=run, instance=instance)
    return instance


async def lock_file_run(
    session: AsyncSession, instance: DirectorBusinessFlowInstance,
) -> DirectorMasterRun:
    run = await session.scalar(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.id == instance.supervisor_run_id,
            DirectorMasterRun.project_id == instance.project_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True),
    )
    assert run is not None
    return run
