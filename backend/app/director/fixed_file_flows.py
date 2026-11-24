"""File operations explicitly confirmed in the existing project conversation."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import ProjectFile, ProjectFileRevision
from app.assets.research_analysis_models import ResearchAnalysis
from app.assets.source_models import SourceExtraction
from app.assets.source_processors.media import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS
from app.contracts.domain_events import MasterRunChanged
from app.director.assistant_models import DirectorMessage
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.business_flows import (
    RESEARCH_IMPORT_V1,
    SOURCE_EXTRACT_V1,
    BusinessFlowDefinition,
    BusinessFlowService,
    DomainFlowObservation,
    content_hash,
    project_flow,
)
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_notices import append_master_run_notice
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


async def reconcile_file_run(
    session: AsyncSession, *, flows: BusinessFlowService, run: DirectorMasterRun,
) -> None:
    for instance in await flows.list_for_run(run.id):
        if instance.plan_id == run.current_plan_id:
            await reconcile_file_flow(session, flows=flows, run=run, instance=instance)


async def reconcile_file_flow(
    session: AsyncSession,
    *,
    flows: BusinessFlowService,
    run: DirectorMasterRun,
    instance: DirectorBusinessFlowInstance,
    source_blocks: list[dict[str, object]] | None = None,
) -> None:
    """Advance only from the original processing attempt or the original research turn."""
    if instance.definition_key == SOURCE_EXTRACT_V1.definition_key:
        definition = SOURCE_EXTRACT_V1
        observation = await _source_observation(session, instance)
        if source_blocks and "blocks" not in observation.evidence:
            observation = replace(
                observation, evidence={**observation.evidence, "blocks": source_blocks},
            )
    elif instance.definition_key == RESEARCH_IMPORT_V1.definition_key:
        definition = RESEARCH_IMPORT_V1
        observation = await _research_observation(session, instance)
    else:
        return
    step, = await flows.steps(instance.id)
    await flows.record_domain_observation(
        run=run, instance=instance, step=step, observation=observation,
    )
    if (
        run.desired_state == "run"
        and run.status in {"running", "waiting"}
        and run.current_plan_id == instance.plan_id
        and instance.status in {"succeeded", "failed"}
    ):
        plan = await session.get(DirectorMasterRunPlan, instance.plan_id)
        if (
            plan is None
            or plan.plan_data.get("flows") != [
                project_flow(definition, run.project_id, instance.input_data)
            ]
            or plan.plan_data.get("completion") != [{"rule_id": "business_flow_completed_v1"}]
        ):
            return
        if instance.status == "succeeded":
            completion = await flows.completion(run=run, plan=plan)
            if completion["satisfied"] is not True:
                return
        now = datetime.now(UTC)
        run.status = instance.status
        run.wait_reason = None
        run.finished_at = now
        run.updated_at = now
        run.revision += 1
        await append_master_run_notice(
            session,
            project_id=run.project_id,
            actor_id=run.actor_id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )


def _complete_coverage(coverage: dict[str, object]) -> bool:
    return (
        coverage.get("complete") is True
        and coverage.get("omitted_units") == 0
        and coverage.get("units_total") == coverage.get("units_processed")
    )


async def _source_observation(
    session: AsyncSession, instance: DirectorBusinessFlowInstance,
) -> DomainFlowObservation:
    data = instance.input_data
    revision_id = UUID(str(data["file_revision_id"]))
    event = await session.scalar(
        select(EventLog).where(
            EventLog.event_id == UUID(str(data["event_id"])),
            EventLog.project_id == instance.project_id,
            EventLog.aggregate_id == revision_id,
            EventLog.event_type == "project_file.extraction_requested",
            EventLog.schema_version == 2,
        ),
    )
    if (
        event is None
        or event.payload.get("accepted_attempt") != data["attempt"]
        or event.payload.get("processor_profile_revision") != data["processor_profile_revision"]
    ):
        return DomainFlowObservation("failed", "SOURCE_ACCEPTANCE_MISSING")
    extraction = await session.scalar(
        select(SourceExtraction).where(
            SourceExtraction.project_id == instance.project_id,
            SourceExtraction.file_revision_id == revision_id,
            SourceExtraction.attempt == data["attempt"],
        ),
    )
    evidence: dict[str, object] = {
        "file_revision_id": str(revision_id), "event_id": str(event.event_id),
    }
    if extraction is not None:
        complete = _complete_coverage(extraction.coverage)
        return DomainFlowObservation(
            "succeeded" if complete else "failed",
            None if complete else "SOURCE_EXTRACTION_INCOMPLETE",
            evidence={
                **evidence,
                "content_hash": extraction.content_hash,
                "coverage": extraction.coverage,
                "blocks": extraction.processor_evidence.get("blocks", []),
            },
            references=[{"kind": "source_extraction", "id": str(extraction.id)}],
        )
    revision = await session.get(ProjectFileRevision, revision_id)
    if revision is None or revision.project_id != instance.project_id:
        return DomainFlowObservation("failed", "SOURCE_REVISION_MISSING", evidence)
    file = await session.get(ProjectFile, revision.file_id)
    if file is None or file.detached_at is not None or file.content_version != revision.number:
        return DomainFlowObservation("failed", "SOURCE_REVISION_UNAVAILABLE", evidence)
    if revision.attempt != data["attempt"] or revision.status != "pending":
        return DomainFlowObservation("failed", "SOURCE_EXTRACTION_UNAVAILABLE", evidence)
    return DomainFlowObservation("waiting_execution", "source_extraction_pending", evidence)


async def _research_observation(
    session: AsyncSession, instance: DirectorBusinessFlowInstance,
) -> DomainFlowObservation:
    data = instance.input_data
    turn = await session.get(DirectorTurn, UUID(str(data["turn_id"])))
    if (
        turn is None
        or turn.project_id != instance.project_id
        or turn.scope_type != "research_analysis"
        or str(turn.scope_entity_id) != data["file_revision_id"]
        or turn.input_versions.get("source_extraction_id") != data["source_extraction_id"]
        or turn.input_versions.get("preview_fingerprint") != data["preview_fingerprint"]
    ):
        return DomainFlowObservation("failed", "RESEARCH_ACCEPTANCE_MISSING")
    evidence = {"turn_id": str(turn.id), "preview_fingerprint": data["preview_fingerprint"]}
    unresolved = await session.scalar(
        select(DirectorInvocation.id).where(
            DirectorInvocation.project_id == instance.project_id,
            DirectorInvocation.turn_id == turn.id,
            DirectorInvocation.status == "unknown_submission",
        ).limit(1),
    )
    if unresolved is not None:
        return DomainFlowObservation(
            "waiting_execution", "unknown_submission",
            evidence={**evidence, "invocation_id": str(unresolved)},
            unresolved_external=True,
        )
    if turn.status == "completed":
        analysis = await session.scalar(
            select(ResearchAnalysis).where(
                ResearchAnalysis.project_id == instance.project_id,
                ResearchAnalysis.file_revision_id == turn.scope_entity_id,
                ResearchAnalysis.source_extraction_id == UUID(str(data["source_extraction_id"])),
                ResearchAnalysis.request_key == f"analysis:{turn.request_key}",
                ResearchAnalysis.request_hash == turn.context_hash,
            ),
        )
        if analysis is not None:
            categories = turn.input_versions.get("categories")
            expected = categories if isinstance(categories, list) else []
            observed = analysis.category_outcomes
            missing = [
                str(category)
                for category in expected
                if not isinstance(outcome := observed.get(str(category)), dict)
                or outcome.get("outcome") not in {"findings", "none"}
            ]
            complete = (
                bool(expected)
                and analysis.coverage.get("categories") == expected
                and _complete_coverage(analysis.coverage)
                and not missing
            )
            return DomainFlowObservation(
                "succeeded" if complete else "failed",
                None if complete else "RESEARCH_ANALYSIS_INCOMPLETE",
                evidence={
                    **evidence,
                    "coverage": analysis.coverage,
                    "category_outcomes": analysis.category_outcomes,
                    "manifest_hash": analysis.manifest_hash,
                    "incomplete_categories": missing,
                },
                references=[{"kind": "research_analysis", "id": str(analysis.id)}],
            )
        return DomainFlowObservation("failed", "RESEARCH_ANALYSIS_UNAVAILABLE", evidence)
    if turn.status in {"failed", "stale", "cancelled"}:
        return DomainFlowObservation("failed", "RESEARCH_ANALYSIS_FAILED", evidence)
    return DomainFlowObservation("waiting_execution", "research_analysis_pending", evidence)
