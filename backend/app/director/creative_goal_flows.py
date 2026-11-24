"""BusinessFlow ports for the project's existing story and asset controls."""

from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Asset, AssetVersion, Episode, Scene, ScriptDocument, Shot
from app.assets.public_asset_models import ProjectPublicAssetLink
from app.assets.public_assets import PublicAssetService
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.research_source_access import research_source_permissions
from app.assets.version_service import AssetVersionService
from app.director.agent_proposals import AssetGoalInput, StoryGoalInput
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import (
    BusinessFlowDefinition,
    BusinessFlowService,
    DomainFlowObservation,
    FlowStepSpec,
    content_hash,
    project_flow,
)
from app.director.master_run_models import DirectorMasterRun
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.research_discussion import ResearchDiscussionRef
from app.director.story_proposal import create_story_proposal
from app.director.turn_models import DirectorTurn
from app.shared.errors import AppError, ValidationAppError

STORY_KEY = "story_development_v1"
ASSET_KEY = "asset_preparation_v1"
CREATIVE_RECEIPTS = frozenset({
    "story_basis", "story_propose", "story_apply",
    "asset_setting", "asset_ready",
})


def creative_goal_definitions() -> tuple[BusinessFlowDefinition, ...]:
    asset_inputs = (
        "asset_id", "asset_version_id", "public_link_id", "public_link_version", "needs_new_media",
    )
    return (
        BusinessFlowDefinition(
            flow_key=STORY_KEY, definition_key=STORY_KEY, definition_version="1",
            state_schema_version="business-flow-state-v1", scope_type="project",
            steps=(
                FlowStepSpec(
                    "story_basis", "read_story_basis", "read",
                    input_keys=("basis_hash", "research"),
                    completion_rule_id="current_creative_basis", domain_receipt="story_basis",
                ),
                FlowStepSpec(
                    "story_proposal", "create_story_proposal", "proposal",
                    dependencies=("story_basis",),
                    input_keys=("basis_hash", "brief", "draft_text", "research"),
                    completion_rule_id="created_typed_story_proposal",
                    domain_receipt="story_propose",
                ),
                FlowStepSpec(
                    "apply_story", "apply_story_proposal", "apply",
                    dependencies=("story_proposal",),
                    completion_rule_id="applied_typed_story_items", domain_receipt="story_apply",
                ),
            ),
            completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
            resume_rule_id="retain_completed_steps", graph_entrypoint=STORY_KEY,
        ),
        BusinessFlowDefinition(
            flow_key=ASSET_KEY, definition_key=ASSET_KEY, definition_version="1",
            state_schema_version="business-flow-state-v1", scope_type="project",
            steps=(
                FlowStepSpec(
                    "asset_setting", "read_asset_setting", "read",
                    input_keys=asset_inputs,
                    completion_rule_id="saved_asset_setting", domain_receipt="asset_setting",
                ),
                FlowStepSpec(
                    "asset_ready", "observe_asset_adoption", "review",
                    dependencies=("asset_setting",),
                    input_keys=asset_inputs,
                    completion_rule_id="current_adopted_asset", domain_receipt="asset_ready",
                ),
            ),
            completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
            resume_rule_id="retain_completed_steps", graph_entrypoint=ASSET_KEY,
        ),
    )


async def _story_basis_hash(session: AsyncSession, project: Project) -> str:
    episode_query = select(Episode.id, Episode.version).where(Episode.project_id == project.id)
    scene_query = (
        select(Scene.id, Scene.version).join(Episode, Episode.id == Scene.episode_id)
        .where(Episode.project_id == project.id)
    )
    shot_query = select(Shot.id, Shot.version).where(Shot.project_id == project.id)
    script_query = select(ScriptDocument.id, ScriptDocument.version).where(
        ScriptDocument.project_id == project.id,
    )
    rows = []
    for query in (episode_query, scene_query, shot_query, script_query):
        found = (await session.execute(query)).all()
        rows.append(sorted((str(row.id), row.version) for row in found))
    return content_hash([project.work_type, project.planned_episode_count, rows])


async def _research_current(
    session: AsyncSession, project_id: UUID, evidence: object,
) -> UUID | None:
    if evidence is None:
        return None
    if not isinstance(evidence, dict):
        raise ValidationAppError("研究依据不可用")
    try:
        ref = ResearchDiscussionRef.model_validate(evidence.get("ref"))
    except ValidationError as exc:
        raise ValidationAppError("研究依据不可用") from exc
    found = await session.scalar(
        select(ResearchResultRevision.id)
        .join(ResearchResult, ResearchResult.current_revision_id == ResearchResultRevision.id)
        .where(
            ResearchResult.project_id == project_id,
            ResearchResult.id == ref.result_id,
            ResearchResult.archived_at.is_(None),
            ResearchResultRevision.id == ref.revision_id,
            ResearchResultRevision.content_hash == ref.content_hash,
        )
        .with_for_update(read=True, of=ResearchResult)
    )
    grants = await research_source_permissions(
        session, project_id, {ref.revision_id}, {"research", "external_processing"}, lock=True,
    )
    if found is None or grants is None or grants != evidence.get("source_grants"):
        raise ValidationAppError("所选研究依据已变化", details={"code": "STORY_RESEARCH_CHANGED"})
    return ref.revision_id


async def creative_goal_flow(
    session: AsyncSession, *, project: Project, actor: User, turn: DirectorTurn,
    request: StoryGoalInput | AssetGoalInput,
) -> dict[str, object]:
    """Freeze a change proposed for an explicit create_goal, before its user Apply."""
    story, assets = creative_goal_definitions()
    if isinstance(request, StoryGoalInput):
        research = turn.intent_snapshot.get("research")
        await _research_current(session, project.id, research)
        return project_flow(story, project.id, {
            **request.model_dump(mode="json"),
            "research": research,
            "basis_hash": await _story_basis_hash(session, project),
        })
    selected = request.model_dump(mode="json")
    if request.public_link_id is not None:
        link = await session.get(ProjectPublicAssetLink, request.public_link_id)
        if link is None or link.project_id != project.id or link.owner_user_id != actor.id:
            raise ValidationAppError("请选择本项目固定引用的公共素材")
        publication = await PublicAssetService(session, actor=actor).read(link.publication_id)
        if link.detached_at is not None or publication.status != "available":
            raise ValidationAppError("公共素材引用不可用")
        return project_flow(assets, project.id, {
            **selected, "public_link_version": link.version, "display_name": link.local_label,
        })
    asset = await session.get(Asset, request.asset_id) if request.asset_id is not None else None
    if asset is None or asset.project_id != project.id or asset.status == "recycled":
        raise ValidationAppError("请选择本项目素材")
    version_id = request.asset_version_id or asset.current_version_id
    version = (
        await session.get(AssetVersion, version_id)
        if version_id is not None else await session.scalar(
            select(AssetVersion).where(
                AssetVersion.project_id == project.id,
                AssetVersion.asset_id == asset.id,
                AssetVersion.version_number == asset.version,
                AssetVersion.status == "candidate",
            ),
        )
    )
    if version is None or version.asset_id != asset.id or version.project_id != project.id:
        raise ValidationAppError("请先保存要使用的素材版本")
    return project_flow(assets, project.id, {
        **selected, "asset_version_id": str(version.id), "asset_name": version.name,
        "asset_version_number": version.version_number,
    })


@dataclass(frozen=True)
class CreativeFlowObserver:
    session: AsyncSession
    project: Project
    actor: User
    flows: BusinessFlowService

    async def observe(
        self, run: DirectorMasterRun, instance: DirectorBusinessFlowInstance,
        step: DirectorBusinessFlowStep, receipt_kind: str,
    ) -> DomainFlowObservation:
        try:
            if receipt_kind in {"story_basis", "story_propose"}:
                return await self._story_prepare(instance, step, receipt_kind)
            if receipt_kind == "story_apply":
                return await self._story_apply(run, instance)
            return await self._asset(step, adopted=receipt_kind == "asset_ready")
        except (AppError, ValidationError) as exc:
            return DomainFlowObservation("failed", str(getattr(exc, "code", "FLOW_INPUT_DRIFT")))

    async def _story_prepare(
        self, instance: DirectorBusinessFlowInstance, step: DirectorBusinessFlowStep, kind: str,
    ) -> DomainFlowObservation:
        basis = step.input_refs
        if basis.get("basis_hash") != await _story_basis_hash(self.session, self.project):
            return DomainFlowObservation("failed", "STORY_BASIS_CHANGED")
        research = await _research_current(self.session, self.project.id, basis.get("research"))
        if kind == "story_basis":
            refs: list[object] = (
                [{"kind": "research_revision", "id": str(research)}] if research else []
            )
            return DomainFlowObservation(
                "succeeded", evidence={"basis_hash": basis["basis_hash"]}, references=refs,
            )
        async with self.session.begin_nested():
            proposal = await create_story_proposal(
                self.session, project_id=self.project.id, actor=self.actor,
                brief=str(basis["brief"]), draft_text=str(basis["draft_text"]),
                filename="director-draft.md", idempotency_key=f"flow-story:{instance.id}",
            )
        return DomainFlowObservation(
            "succeeded",
            evidence={
                "proposal_id": str(proposal.proposal.id),
                "item_ids": sorted(str(item.id) for item in proposal.items),
            },
            references=[{"kind": "story_proposal", "id": str(proposal.proposal.id)}],
        )

    async def _story_apply(
        self, run: DirectorMasterRun, instance: DirectorBusinessFlowInstance,
    ) -> DomainFlowObservation:
        steps = {item.step_key: item for item in await self.flows.steps(instance.id)}
        step = steps["story_proposal"]
        attempt, = await self.flows.attempts(step.id)
        receipt = attempt.receipt_ref or {}
        proposal_id = UUID(str(receipt["proposal_id"]))
        observation = await observe_proposal_items(
            self.session, project_id=self.project.id, thread_id=run.source_thread_id,
            proposal_id=proposal_id, expected_ids=receipt["item_ids"],
        )
        if observation.status != "succeeded":
            return observation
        basis = await _story_basis_hash(self.session, self.project)
        prior = await self.flows.attempts(steps["apply_story"].id)
        previous = (prior[0].receipt_ref or {}) if prior else {}
        if previous.get("applied_basis_hash") not in (None, basis):
            return replace(observation, status="failed", detail="STORY_APPLIED_BASIS_CHANGED")
        return replace(
            observation, evidence={**observation.evidence, "applied_basis_hash": basis},
        )

    async def _asset(
        self, step: DirectorBusinessFlowStep, *, adopted: bool,
    ) -> DomainFlowObservation:
        refs = step.input_refs
        if link_id := refs.get("public_link_id"):
            link = await self.session.get(ProjectPublicAssetLink, UUID(str(link_id)))
            if (
                link is None or link.project_id != self.project.id
                or link.owner_user_id != self.actor.id
                or link.detached_at is not None or link.version != refs["public_link_version"]
            ):
                return DomainFlowObservation("failed", "ASSET_LINK_CHANGED")
            public = await PublicAssetService(self.session, actor=self.actor).read(
                link.publication_id,
            )
            if public.status != "available":
                return DomainFlowObservation("failed", "ASSET_LINK_UNAVAILABLE")
            return DomainFlowObservation(
                "succeeded", evidence={"publication_id": str(link.publication_id)},
                references=[{"kind": "public_asset_link", "id": str(link.id)}],
            )
        asset = await self.session.get(Asset, UUID(str(refs["asset_id"])))
        version = await self.session.get(AssetVersion, UUID(str(refs["asset_version_id"])))
        if (
            asset is None or version is None or asset.project_id != self.project.id
            or asset.status == "recycled" or version.asset_id != asset.id
            or version.project_id != self.project.id or version.status == "rejected"
        ):
            return DomainFlowObservation("failed", "ASSET_VERSION_UNAVAILABLE")
        references: list[object] = [{"kind": "asset_version", "id": str(version.id)}]
        evidence: dict[str, object] = {
            "asset_id": str(asset.id), "asset_version_id": str(version.id),
        }
        if version.base_public_asset_link_id is not None:
            await AssetVersionService(self.session).public_base(
                project_id=self.project.id, asset_kind=version.kind, actor=self.actor,
                link_id=version.base_public_asset_link_id,
            )
            evidence["public_link_id"] = str(version.base_public_asset_link_id)
        if adopted and refs.get("needs_new_media") is True:
            return await self._new_asset_media(step, evidence, references)
        if not adopted or (asset.current_version_id == version.id and version.status == "formal"):
            return DomainFlowObservation("succeeded", evidence=evidence, references=references)
        if version.status != "candidate":
            return DomainFlowObservation("failed", "ASSET_VERSION_SUPERSEDED")
        return DomainFlowObservation(
            "waiting_user", "asset_adoption_pending", evidence=evidence, references=references,
        )

    async def _new_asset_media(
        self, step: DirectorBusinessFlowStep, evidence: dict[str, object],
        references: list[object],
    ) -> DomainFlowObservation:
        from app.assets.models import AssetVersionReference

        attempts = list(await self.session.scalars(
            select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.instance_id == step.instance_id,
                DirectorBusinessFlowStepAttempt.action_kind == "production",
                DirectorBusinessFlowStepAttempt.status == "succeeded",
            )
        ))
        artifact_ids = {
            UUID(str(ref["id"]))
            for attempt in attempts
            for ref in attempt.result_refs
            if isinstance(ref, dict) and ref.get("kind") == "artifact"
        }
        if not artifact_ids:
            return DomainFlowObservation(
                "waiting_user", "production_admission_pending", evidence, references,
            )
        accepted = await self.session.scalar(
            select(AssetVersionReference.asset_version_id)
            .join(AssetVersion, AssetVersion.id == AssetVersionReference.asset_version_id)
            .join(Asset, Asset.current_version_id == AssetVersion.id)
            .where(
                AssetVersion.project_id == self.project.id,
                Asset.project_id == self.project.id,
                Asset.status == "active",
                AssetVersion.status == "formal",
                AssetVersionReference.artifact_id.in_(artifact_ids),
            )
            .order_by(AssetVersion.version_number, AssetVersion.id)
            .limit(1)
        )
        references = [
            *references, *({"kind": "artifact", "id": str(item)} for item in sorted(artifact_ids)),
        ]
        if accepted is None:
            return DomainFlowObservation(
                "waiting_user", "asset_adoption_pending", evidence, references,
            )
        return DomainFlowObservation(
            "succeeded",
            evidence={**evidence, "adopted_asset_version_id": str(accepted)},
            references=[*references, {"kind": "asset_version", "id": str(accepted)}],
        )


async def observe_proposal_items(
    session: AsyncSession, *, project_id: UUID, thread_id: UUID, proposal_id: UUID,
    expected_ids: object,
) -> DomainFlowObservation:
    """Observe the typed Apply decisions. Partial acceptance keeps its exact evidence."""
    proposal = await session.scalar(
        select(DirectorProposal).where(
            DirectorProposal.id == proposal_id,
            DirectorProposal.project_id == project_id,
            DirectorProposal.thread_id == thread_id,
        )
    )
    if proposal is None:
        return DomainFlowObservation("failed", "PROPOSAL_SCOPE_CHANGED")
    items = list(await session.scalars(
        select(DirectorProposalItem)
        .where(
            DirectorProposalItem.proposal_id == proposal.id,
            DirectorProposalItem.project_id == project_id,
            DirectorProposalItem.command.startswith("story."),
        )
        .order_by(DirectorProposalItem.id)
    ))
    if not items or sorted(str(item.id) for item in items) != expected_ids:
        return DomainFlowObservation("failed", "PROPOSAL_SCOPE_CHANGED")
    evidence: dict[str, object] = {
        "proposal_id": str(proposal_id),
        "items": [
            {
                "id": str(item.id), "command": item.command, "status": item.status,
                "expected_target_version": item.expected_target_version,
            }
            for item in items
        ],
    }
    refs: list[object] = [{"kind": "story_proposal", "id": str(proposal_id)}]
    statuses = {item.status for item in items}
    if proposal.status in {"expired", "stale"}:
        return DomainFlowObservation("failed", "PROPOSAL_STALE", evidence, refs)
    if "pending" in statuses:
        return DomainFlowObservation(
            "waiting_user", "proposal_pending", evidence=evidence, references=refs,
        )
    if statuses == {"accepted"}:
        return DomainFlowObservation("succeeded", evidence=evidence, references=refs)
    detail = (
        "PROPOSAL_STALE" if "stale" in statuses else
        "PROPOSAL_PARTIAL" if "accepted" in statuses else "PROPOSAL_REJECTED"
    )
    return DomainFlowObservation("failed", detail, evidence=evidence, references=refs)


async def _reconcile_creative_flow(
    session: AsyncSession, *, project: Project, actor: User,
    instance: DirectorBusinessFlowInstance,
) -> None:
    from app.director.fixed_file_flows import lock_file_run

    run = await lock_file_run(session, instance)
    if run.current_plan_id != instance.plan_id:
        return
    flows = BusinessFlowService(session, project=project, actor=actor)
    observer = CreativeFlowObserver(session, project, actor, flows)
    step_key = "apply_story" if instance.definition_key == STORY_KEY else "asset_ready"
    receipt_kind = "story_apply" if instance.definition_key == STORY_KEY else "asset_ready"
    steps = {step.step_key: step for step in await flows.steps(instance.id)}
    step = steps[step_key]
    if step.status in {"pending", "waiting_user"} and all(
        steps[str(dependency)].status == "succeeded" for dependency in step.dependencies
    ):
        await flows.record_domain_observation(
            run=run, instance=instance, step=step,
            observation=await observer.observe(run, instance, step, receipt_kind),
        )
    await flows.settle_domain_goal(run, instance)


async def reconcile_story_decisions(
    session: AsyncSession, *, project: Project, actor: User, proposal_id: UUID,
) -> None:
    for instance in await session.scalars(
        select(DirectorBusinessFlowInstance)
        .join(
            DirectorBusinessFlowStepAttempt,
            DirectorBusinessFlowStepAttempt.instance_id == DirectorBusinessFlowInstance.id,
        )
        .where(
            DirectorBusinessFlowInstance.project_id == project.id,
            DirectorBusinessFlowInstance.definition_key == STORY_KEY,
            DirectorBusinessFlowStepAttempt.action_key == "create_story_proposal",
            DirectorBusinessFlowStepAttempt.receipt_ref["proposal_id"].as_string()
            == str(proposal_id),
        )
    ):
        await _reconcile_creative_flow(session, project=project, actor=actor, instance=instance)


async def reconcile_asset_adoption(
    session: AsyncSession, *, project: Project, actor: User, version_id: UUID,
) -> None:
    for instance in await session.scalars(
        select(DirectorBusinessFlowInstance).where(
            DirectorBusinessFlowInstance.project_id == project.id,
            DirectorBusinessFlowInstance.definition_key == ASSET_KEY,
            DirectorBusinessFlowInstance.input_data["asset_version_id"].as_string()
            == str(version_id),
        )
    ):
        await _reconcile_creative_flow(session, project=project, actor=actor, instance=instance)


async def reconcile_asset_flow_result(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, instance_id: UUID,
) -> None:
    project = await session.get(Project, project_id)
    actor = await session.get(User, actor_id)
    instance = await session.get(DirectorBusinessFlowInstance, instance_id)
    if (
        project is not None and actor is not None and instance is not None
        and instance.project_id == project_id and instance.definition_key == ASSET_KEY
    ):
        await _reconcile_creative_flow(session, project=project, actor=actor, instance=instance)


async def reconcile_asset_artifact_adoption(
    session: AsyncSession, *, project: Project, actor: User, artifact_id: UUID,
) -> None:
    instances = await session.scalars(
        select(DirectorBusinessFlowInstance)
        .join(
            DirectorBusinessFlowStepAttempt,
            DirectorBusinessFlowStepAttempt.instance_id == DirectorBusinessFlowInstance.id,
        )
        .where(
            DirectorBusinessFlowInstance.project_id == project.id,
            DirectorBusinessFlowInstance.definition_key == ASSET_KEY,
            DirectorBusinessFlowStepAttempt.project_id == project.id,
            DirectorBusinessFlowStepAttempt.receipt_ref["execution_observation"]["artifact_id"]
            .as_string() == str(artifact_id),
        ).distinct()
    )
    for instance in instances:
        await _reconcile_creative_flow(session, project=project, actor=actor, instance=instance)


async def reconcile_creative_run(
    session: AsyncSession, *, project: Project, actor: User, run: DirectorMasterRun,
) -> None:
    flows = BusinessFlowService(session, project=project, actor=actor)
    for instance in await flows.list_for_run(run.id):
        if instance.definition_key in (STORY_KEY, ASSET_KEY):
            await _reconcile_creative_flow(session, project=project, actor=actor, instance=instance)
