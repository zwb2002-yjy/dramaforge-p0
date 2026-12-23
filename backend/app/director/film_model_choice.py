"""A model choice on a frozen, unstarted visual generation, not an execution command."""

from typing import cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGenerationFacts,
    FilmGenerationKey,
)
from app.director.business_flow_models import (
    FLOW_ACTIVE_ATTEMPT_STATUSES,
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_plan import CompleteFilmPlanInput, film_episode_key, film_media_key
from app.director.film_revision import (
    FilmRevisionBase,
    FilmRevisionInput,
    ReplaceGeneration,
    film_generation_hash,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.shared.errors import ConflictError, ValidationAppError


class FilmModelChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_number: int = Field(strict=True, ge=1)
    generation_key: FilmGenerationKey
    requested_binding_id: UUID


def film_model_revision(
    plan: DirectorMasterRunPlan, base: FilmRevisionBase, choice: FilmModelChoice,
) -> FilmRevisionInput:
    film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
    original = next((
        item for episode in film.episodes if episode.episode_number == choice.episode_number
        for item in episode.generations if item.key == choice.generation_key
    ), None)
    if not isinstance(original, CompleteFilmDraftGeneration) or isinstance(
        original.execution, CompleteFilmDraftVoiceExecution,
    ):
        raise ValidationAppError(
            "这里仅能更换完整方案中尚未制作的画面或视频模型，不能更换配音或已编译的镜头。",
            details={"code": "FILM_MODEL_CHOICE_UNSUPPORTED"},
        )
    return FilmRevisionInput(base=base, changes=[ReplaceGeneration(
        kind="replace_generation", episode_number=choice.episode_number,
        generation_key=choice.generation_key, expected_hash=film_generation_hash(original),
        generation=original.model_copy(update={
            "execution": original.execution.model_copy(update={
                "requested_binding_id": choice.requested_binding_id,
            }),
        }),
    )])


async def require_unstarted_model_choice(
    session: AsyncSession, *, run: DirectorMasterRun, affected: dict[str, list[str]],
) -> None:
    """The caller holds the Project/Run fence shared by control and dispatch."""
    scopes = {film_episode_key(int(number)) for number, keys in affected.items() if keys}
    scopes.update(
        film_media_key(int(number), key) for number, keys in affected.items() for key in keys
    )
    attempt, instance = DirectorBusinessFlowStepAttempt, DirectorBusinessFlowInstance
    # Preserve old submissions across revisions. Even an unstarted-looking step
    # is not eligible when it or its dependent delivery already has a receipt.
    blocked = await session.scalar(select(attempt.id).join(
        instance, instance.id == attempt.instance_id,
    ).where(
        attempt.supervisor_run_id == run.id, attempt.project_id == run.project_id,
        instance.supervisor_run_id == run.id, instance.project_id == run.project_id,
        or_(
            attempt.unresolved_external.is_(True),
            instance.flow_key.in_(scopes),
            and_(
                attempt.plan_id == run.current_plan_id,
                or_(
                    attempt.status.in_(FLOW_ACTIVE_ATTEMPT_STATUSES),
                    and_(
                        attempt.action_key == "complete_film.generate_media",
                        attempt.node_run_id.is_not(None), attempt.status != "succeeded",
                    ),
                ),
            ),
        ),
    ).limit(1))
    if blocked is not None:
        raise ConflictError(
            "要调整的步骤或依赖已有生产记录，或目标还有任务未核实。请先核对原任务，不能替换原提交。",
            details={"code": "FILM_MODEL_CHOICE_EXISTING_EXECUTION"},
        )


def require_only_selected_model_facts(
    before: DirectorMasterRunPlan, *, selected: str, after: dict[str, object],
) -> None:
    original = cast(dict[str, object], before.plan_data["generation_facts"])
    if selected not in original or selected not in after or {
        key: value for key, value in original.items() if key != selected
    } != {key: value for key, value in after.items() if key != selected}:
        raise ConflictError(
            "其他生成项的冻结依据也已变化，不能只更换此处模型，请重新核对完整制作方案。",
            details={"code": "FILM_MODEL_CHOICE_UNRELATED_CHANGE"},
        )
    previous = CompleteFilmGenerationFacts.model_validate(original[selected])
    chosen = CompleteFilmGenerationFacts.model_validate(after[selected])
    if (
        previous.pinned_image_references != chosen.pinned_image_references
        or previous.effective_prompt != chosen.effective_prompt
        or previous.previous_formal_artifact_id != chosen.previous_formal_artifact_id
        or previous.duration_seconds != chosen.duration_seconds
        or previous.output_aspect_ratio != chosen.output_aspect_ratio
        or previous.output_size != chosen.output_size
        or previous.output_resolution != chosen.output_resolution
        or (
            chosen.reference_scope is not None and chosen.reference_scope.transport == "public_url"
            and (
                previous.reference_scope is None
                or previous.reference_scope.transport != "public_url"
            )
        )
    ):
        raise ConflictError(
            "新模型还会改变参考、输出规格或交付方式，不能只更换模型，请单独核对改稿范围。",
            details={"code": "FILM_MODEL_CHOICE_INPUT_CHANGED"},
        )
