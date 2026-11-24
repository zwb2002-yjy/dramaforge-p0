"""The confirmed production path for each institutional work type."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile
from app.assets.models import Episode, Scene, Shot
from app.contracts.delivery_verification import (
    DeliveryPackage,
    DeliveryTarget,
    EpisodeArrangementSlot,
    ProjectDeliveryGoal,
    WorkEditFacts,
    WorkEditVerifier,
    WorkProductionVerifier,
    WorkReferenceReader,
)

if TYPE_CHECKING:
    from app.director.business_flows import BusinessFlowDefinition, BusinessFlowService
    from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
    from app.director.promo_review import PromoCultureReviewRead

WORK_DELIVERY_KEYS = {
    "animation_promo": "animation_promo_v1",
    "single_comic": "single_comic_v1",
    "serial_comic": "serial_comic_v1",
}

STEPS = ("adopt_story", "produce_shots", "review_shots", "save_edit", "export_film")
PROMO_REVIEW_STEP = "review_promo_culture"


class StoryScene(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: UUID
    shot_ids: tuple[UUID, ...] = Field(min_length=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class StoryEpisode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: UUID
    episode_number: int
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    scenes: tuple[StoryScene, ...] = Field(min_length=1)

    @property
    def shot_ids(self) -> tuple[UUID, ...]:
        return tuple(shot_id for scene in self.scenes for shot_id in scene.shot_ids)


StoryScope = tuple[StoryEpisode, ...]
_STORY_SCOPE = TypeAdapter(StoryScope)


@dataclass(frozen=True)
class WorkDeliveryWait:
    code: str
    affected_episode_numbers: tuple[int, ...] = ()


def work_delivery_definitions() -> tuple[BusinessFlowDefinition, ...]:
    from app.director.business_flows import BusinessFlowDefinition, FlowStepSpec

    return tuple(
        BusinessFlowDefinition(
            flow_key=key, definition_key=key, definition_version="1",
            state_schema_version="business-flow-state-v1", scope_type="project",
            steps=tuple(
                FlowStepSpec(
                    step_key=step, tool_name=f"work_delivery.{step}", action_kind="review",
                    dependencies=(STEPS[index - 1],) if index else (),
                    input_keys=("work_type", "story_scope"),
                    completion_rule_id=f"observed_{step}", domain_receipt="work_delivery",
                )
                for index, step in enumerate(work_delivery_steps(work_type))
            ),
            completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
            resume_rule_id="retain_completed_steps", graph_entrypoint=key,
        )
        for work_type, key in WORK_DELIVERY_KEYS.items()
    )


def work_delivery_steps(work_type: str) -> tuple[str, ...]:
    return (*STEPS, PROMO_REVIEW_STEP) if work_type == "animation_promo" else STEPS


def work_delivery_flow(
    project_id: UUID, goal: ProjectDeliveryGoal, story: StoryScope | None,
) -> dict[str, object]:
    key = WORK_DELIVERY_KEYS[goal.work_type]
    return {
        "flow_key": key, "definition_key": key, "definition_version": "1",
        "scope_type": "project", "scope_entity_id": str(project_id),
        "input": {
            "work_type": goal.work_type,
            "story_scope": None if story is None else _STORY_SCOPE.dump_python(story, mode="json"),
        },
    }


def matches_work_delivery_flow(
    raw: object, *, project_id: UUID, goal: ProjectDeliveryGoal,
) -> bool:
    if not isinstance(raw, dict) or not isinstance(raw.get("input"), dict):
        return False
    try:
        value = raw["input"]["story_scope"]
        story = None if value is None else _STORY_SCOPE.validate_python(value)
    except (KeyError, ValidationError):
        return False
    return (story != ()) and raw == work_delivery_flow(project_id, goal, story)


async def read_story_scope(
    session: AsyncSession,
    *,
    project_id: UUID,
    goal: ProjectDeliveryGoal,
    arrangement_targets: Sequence[DeliveryTarget] = (),
) -> StoryScope | None:
    """Use only persisted Episodes, Scenes and Shots, never unaccepted proposal payloads."""
    if isinstance(goal.output_slot, EpisodeArrangementSlot) and not arrangement_targets:
        return None
    from app.director.business_flows import content_hash

    project = await session.get(Project, project_id)
    if project is None:
        return None
    creative = await session.scalar(select(ProjectCreativeProfile.strategy_snapshot).where(
        ProjectCreativeProfile.project_id == project_id,
    ))
    project_basis = content_hash({
        "creative_goal": project.creative_goal,
        "audience": project.audience,
        "selected_direction": (creative or {}).get("creative_direction"),
        **({"shared_setting": project.style_bible} if goal.work_type == "serial_comic" else {}),
    })
    expected = {
        target.episode_id: target.episode_number
        for target in arrangement_targets or goal.targets if target.episode_id is not None
    }
    observed = tuple(await session.scalars(
        select(Episode).where(Episode.project_id == project_id)
        .order_by(Episode.episode_number, Episode.id).execution_options(populate_existing=True)
    ))
    episodes = tuple(episode for episode in observed if not expected or episode.id in expected)
    if not episodes or expected and (
        len(episodes) != len(expected)
        or any(expected[episode.id] not in (None, episode.episode_number) for episode in episodes)
    ):
        return None
    if goal.work_type == "single_comic" and len(episodes) != 1:
        return None
    if goal.work_type == "serial_comic":
        if len(episodes) < 2 or (
            goal.planned_episode_count is not None and len(episodes) != goal.planned_episode_count
        ) or (expected and len(episodes) != len(observed)):
            return None
        if any(episode.episode_number != index for index, episode in enumerate(episodes, start=1)):
            return None

    rows = (await session.execute(
        select(Scene, Shot)
        .outerjoin(Shot, (Shot.scene_id == Scene.id) & (Shot.project_id == project_id))
        .where(Scene.episode_id.in_([episode.id for episode in episodes]))
        .order_by(Scene.scene_number, Scene.id, Shot.sort_order, Shot.shot_number, Shot.id)
        .execution_options(populate_existing=True)
    )).all()
    scenes: dict[UUID, dict[UUID, list[Shot]]] = {}
    scene_basis: dict[UUID, str] = {}
    for scene, shot in rows:
        scene_basis[scene.id] = content_hash({
            "location": scene.location_name, "time": scene.time_of_day, "synopsis": scene.synopsis,
            "design": scene.design_state,
        })
        selected_shots = scenes.setdefault(scene.episode_id, {}).setdefault(scene.id, [])
        if shot is not None:
            if not shot.visual_description.strip():
                return None
            selected_shots.append(shot)
    if any(
        not scenes.get(episode.id) or any(not shots for shots in scenes[episode.id].values())
        for episode in episodes
    ):
        return None
    return tuple(
        StoryEpisode(
            episode_id=episode.id, episode_number=episode.episode_number,
            content_hash=content_hash([project_basis, episode.title, episode.synopsis]),
            scenes=tuple(
                StoryScene(
                    scene_id=scene_id,
                    shot_ids=tuple(shot.id for shot in shots),
                    content_hash=content_hash([
                        scene_basis[scene_id],
                        [{
                            "visual": shot.visual_description, "camera": shot.camera_move,
                            "shot_type": shot.shot_type, "dialogue": shot.dialogue,
                            "duration": str(shot.duration_seconds),
                            "roles": (shot.director_state or {}).get("production_participations"),
                        } for shot in shots],
                    ]),
                )
                for scene_id, shots in scenes[episode.id].items()
            ),
        )
        for episode in episodes
    )


def story_delivery_targets(scope: StoryScope) -> list[DeliveryTarget]:
    return [
        DeliveryTarget(episode_id=item.episode_id, episode_number=item.episode_number)
        for item in scope
    ]


async def reconcile_work_delivery(
    *,
    flows: BusinessFlowService,
    run: DirectorMasterRun,
    plan: DirectorMasterRunPlan,
    goal: ProjectDeliveryGoal,
    story: StoryScope | None,
    packages: list[DeliveryPackage],
    read_production: WorkProductionVerifier,
    read_edit: WorkEditVerifier,
    read_references: WorkReferenceReader,
) -> WorkDeliveryWait | None:
    """Observe business facts within the existing approved delivery transaction."""
    from app.director.business_flows import DomainFlowObservation, content_hash

    flow_key = WORK_DELIVERY_KEYS[goal.work_type]
    instance = await flows.effective_flow(run=run, plan=plan, flow_key=flow_key)
    if instance is None:
        return WorkDeliveryWait("WORK_DELIVERY_FLOW_UNAVAILABLE")
    steps = {step.step_key: step for step in await flows.steps(instance.id) if step.required}
    if set(steps) != set(work_delivery_steps(goal.work_type)):
        return WorkDeliveryWait("WORK_DELIVERY_FLOW_UNAVAILABLE")

    async def record(key: str, observation: DomainFlowObservation) -> None:
        await flows.record_domain_observation(
            run=run, instance=instance, step=steps[key], observation=observation,
        )

    recorded = steps["adopt_story"].result_refs
    frozen = instance.input_data.get("story_scope")
    if recorded:
        if len(recorded) != 1 or not isinstance(recorded[0], dict):
            return WorkDeliveryWait("WORK_STORY_SCOPE_UNAVAILABLE")
        frozen = recorded[0].get("story_scope")
    if story is None:
        await record("adopt_story", DomainFlowObservation(
            "waiting_user", "WORK_STORY_APPLY_REQUIRED",
        ))
        affected = story_scope_changes(frozen, None)
        return WorkDeliveryWait(
            "WORK_STORY_SCOPE_CHANGED" if frozen else "WORK_STORY_APPLY_REQUIRED", affected,
        )
    snapshot = _STORY_SCOPE.dump_python(story, mode="json")
    if frozen is not None and frozen != snapshot:
        return WorkDeliveryWait("WORK_STORY_SCOPE_CHANGED", story_scope_changes(frozen, story))
    shot_ids = tuple(shot_id for episode in story for shot_id in episode.shot_ids)
    story_receipt = {"story_scope": snapshot, "scope_hash": content_hash(snapshot)}
    await record("adopt_story", DomainFlowObservation("succeeded", references=[story_receipt]))

    scoped_shots: dict[UUID | None, tuple[UUID, ...]] = {
        episode.episode_id: episode.shot_ids for episode in story
    }
    if goal.work_type == "animation_promo":
        scoped_shots = {None: shot_ids}
    edits: list[WorkEditFacts] = []
    missing_edits: list[int] = []
    if {package.episode_id for package in packages} == set(scoped_shots):
        for package in packages:
            edit = await read_edit(
                project_id=run.project_id, package=package,
                shot_ids=scoped_shots[package.episode_id],
            )
            if edit is not None:
                edits.append(edit)
            elif package.episode_number is not None:
                missing_edits.append(package.episode_number)
    if len(edits) != len(scoped_shots):
        progress = await read_production(
            project_id=run.project_id, selected=None, shot_ids=shot_ids,
        )
        states = set(progress.progress.values())
        projected = {str(shot_id): state for shot_id, state in progress.progress.items()}
        unknown = "unknown_submission" in states
        reason = "WORK_MEDIA_SELECTION_REQUIRED"
        if unknown:
            reason = "WORK_PRODUCTION_UNRESOLVED"
        elif "producing" in states:
            reason = "WORK_SHOT_PRODUCTION_PENDING"
        elif "review_required" in states:
            reason = "WORK_REVIEW_REQUIRED"
        elif "authorization_required" in states:
            reason = "WORK_MEDIA_AUTHORIZATION_REQUIRED"
        await record("produce_shots", DomainFlowObservation(
            "waiting_execution" if unknown or "producing" in states else "waiting_user",
            "unknown_submission" if unknown else reason,
            unresolved_external=unknown,
            evidence={"shot_progress": projected},
        ))
        return WorkDeliveryWait(reason, tuple(missing_edits))

    selected = tuple(sorted({source for edit in edits for source in edit.shot_media}))
    reused = [source for edit in edits for source in edit.reused_media]
    production = await read_production(project_id=run.project_id, selected=selected)
    if production.unresolved_operation_ids:
        unresolved = [str(value) for value in production.unresolved_operation_ids]
        await record("produce_shots", DomainFlowObservation(
            "waiting_execution", "unknown_submission", unresolved_external=True,
            evidence={"operation_ids": unresolved},
        ))
        return WorkDeliveryWait("WORK_PRODUCTION_UNRESOLVED")
    if set(production.candidates) != set(selected):
        await record("produce_shots", DomainFlowObservation(
            "waiting_user", "WORK_SHOT_PRODUCTION_REQUIRED",
        ))
        return WorkDeliveryWait("WORK_SHOT_PRODUCTION_REQUIRED")
    reference_scope = await story_reference_basis(story, run.project_id, read_references)
    if steps["produce_shots"].status == "succeeded":
        attempts = await flows.attempts(steps["produce_shots"].id)
        receipt = attempts[0].receipt_ref if len(attempts) == 1 else None
        previous = receipt.get("reference_scope") if receipt is not None else None
        if not isinstance(previous, dict):
            return WorkDeliveryWait("WORK_STORY_SCOPE_UNAVAILABLE")
        changed = tuple(
            episode.episode_number for episode in story
            if previous.get(str(episode.episode_number))
            != reference_scope[str(episode.episode_number)]
        )
        if changed:
            return WorkDeliveryWait("WORK_STORY_SCOPE_CHANGED", changed)
    await record("produce_shots", DomainFlowObservation(
        "succeeded", evidence={"reference_scope": reference_scope},
        references=[*(production.candidates[item] for item in selected), *reused],
    ))
    if set(production.adopted) != set(selected):
        await record("review_shots", DomainFlowObservation("waiting_user", "WORK_REVIEW_REQUIRED"))
        return WorkDeliveryWait("WORK_REVIEW_REQUIRED")
    await record("review_shots", DomainFlowObservation(
        "succeeded", references=[*(production.adopted[item] for item in selected), *reused],
    ))
    await record("save_edit", DomainFlowObservation(
        "succeeded", references=[edit.receipt for edit in edits],
    ))
    if any(package.blockers for package in packages):
        await record("export_film", DomainFlowObservation("waiting_user", "WORK_EXPORT_REQUIRED"))
        return WorkDeliveryWait("WORK_EXPORT_REQUIRED")
    await record("export_film", DomainFlowObservation(
        "succeeded", references=[package.model_dump(mode="json") for package in packages],
    ))
    return None


async def reconcile_promo_culture(
    *, flows: BusinessFlowService, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    review: PromoCultureReviewRead,
) -> None:
    from app.director.business_flows import DomainFlowObservation

    instance = await flows.effective_flow(
        run=run, plan=plan, flow_key=WORK_DELIVERY_KEYS["animation_promo"],
    )
    if instance is None:
        return
    step = next((
        item for item in await flows.steps(instance.id) if item.step_key == PROMO_REVIEW_STEP
    ), None)
    if step is None:
        return
    accepted = review.status == "accepted"
    reason = (
        "WORK_CULTURE_REVIEW_REJECTED" if review.status == "rejected"
        else "WORK_CULTURE_REVIEW_PENDING"
    )
    await flows.record_domain_observation(
        run=run, instance=instance, step=step,
        observation=DomainFlowObservation(
            "succeeded" if accepted else "waiting_user", None if accepted else reason,
            references=[review.model_dump(mode="json")],
        ),
    )


def story_scope_changes(frozen: object, observed: StoryScope | None) -> tuple[int, ...]:
    if frozen is None:
        return ()
    try:
        previous = {item.episode_number: item for item in _STORY_SCOPE.validate_python(frozen)}
    except ValidationError:
        return ()
    current = {item.episode_number: item for item in observed or ()}
    return tuple(sorted(
        number for number in previous.keys() | current.keys()
        if previous.get(number) != current.get(number)
    ))


def story_scope_hash(story: StoryScope) -> str:
    from app.director.business_flows import content_hash

    return content_hash(_STORY_SCOPE.dump_python(story, mode="json"))


async def story_reference_basis(
    story: StoryScope, project_id: UUID, reader: WorkReferenceReader,
) -> dict[str, str]:
    from app.director.business_flows import content_hash

    shot_ids = tuple(shot_id for episode in story for shot_id in episode.shot_ids)
    references = await reader(project_id=project_id, shot_ids=shot_ids)
    return {
        str(episode.episode_number): content_hash([
            [str(shot_id), references.get(shot_id, [])] for shot_id in episode.shot_ids
        ])
        for episode in story
    }
