"""Project the original source and research attempts into their confirmed file flows."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import ProjectFile, ProjectFileRevision
from app.assets.research_analysis_models import ResearchAnalysis
from app.assets.source_models import SourceExtraction
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.business_flows import (
    RESEARCH_IMPORT_V1,
    SOURCE_EXTRACT_V1,
    BusinessFlowService,
    DomainFlowObservation,
)
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import DirectorMasterRun
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog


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
    observed_control_epoch: int | None = None,
) -> None:
    """Advance only from the original processing attempt or the original research turn."""
    if instance.definition_key == SOURCE_EXTRACT_V1.definition_key:
        observation = await _source_observation(session, instance)
        if source_blocks and "blocks" not in observation.evidence:
            observation = replace(
                observation, evidence={**observation.evidence, "blocks": source_blocks},
            )
    elif instance.definition_key == RESEARCH_IMPORT_V1.definition_key:
        observation = await _research_observation(session, instance)
    else:
        return
    step, = await flows.steps(instance.id)
    await flows.record_domain_observation(
        run=run, instance=instance, step=step, observation=observation,
        observed_control_epoch=observed_control_epoch,
    )
    if observed_control_epoch is None or observed_control_epoch == run.control_epoch:
        await flows.settle_domain_goal(run, instance)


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
