"""Frozen inputs for an Owner-confirmed batch of existing shots."""

from __future__ import annotations

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.director_shot_batch import (
    SHOT_BATCH_SCHEMA,
    FrozenBatchShot,
    FrozenShotBatch,
    ShotBatchProposalInput,
)
from app.director.business_flows import SHOT_BATCH_PRODUCTION_V1, PlanFlowSpec
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.turn_models import DirectorTurn
from app.production.application.director_shot_batch import compile_director_shot_batch
from app.shared.errors import ConflictError, ValidationAppError

SHOT_BATCH_COMPLETION = [{"rule_id": "business_flow_completed_v1"}]


def shot_batch_flows(batch: FrozenShotBatch) -> list[dict[str, object]]:
    definition = SHOT_BATCH_PRODUCTION_V1
    return [{
        "flow_key": f"shot-batch:{shot.shot_id}",
        "definition_key": definition.definition_key,
        "definition_version": definition.definition_version,
        "scope_type": "shot",
        "scope_entity_id": str(shot.shot_id),
        "input": {"shot_id": str(shot.shot_id)},
    } for shot in batch.shots]


def shot_batch_input_versions(batch: FrozenShotBatch, project_version: int) -> dict[str, int]:
    return {
        "project": project_version,
        **{f"shot:{shot.shot_id}": shot.expected_shot_version for shot in batch.selection.shots},
    }


def validate_shot_batch_plan(
    schema_version: str, data: dict[str, object], flows: list[PlanFlowSpec],
) -> None:
    if schema_version != SHOT_BATCH_SCHEMA:
        if any(flow.definition_key == SHOT_BATCH_PRODUCTION_V1.definition_key for flow in flows):
            raise ValidationAppError("批量镜头流程必须来自已登记的批量计划。")
        return
    try:
        batch = FrozenShotBatch.model_validate(data.get("shot_batch"))
    except ValidationError as exc:
        raise ValidationAppError("批量计划缺少完整的镜头确认范围。") from exc
    versions = data.get("input_versions")
    project_version = versions.get("project") if isinstance(versions, dict) else None
    if (
        type(project_version) is not int or project_version < 1
        or versions != shot_batch_input_versions(batch, project_version)
        or data["flows"] != shot_batch_flows(batch)
        or data["dependencies"] != []
        or data["completion"] != SHOT_BATCH_COMPLETION
        or data["limits"] != {
            "max_model_calls": 0, "max_tool_calls": 0,
            "max_provider_calls": batch.selection.max_provider_calls,
        }
    ):
        raise ValidationAppError("批量计划必须绑定镜头版本、操作数授权和登记流程。")


async def prepare_shot_batch_plan(
    session: AsyncSession, *, actor: User, project: Project, run: DirectorMasterRun,
    turn: DirectorTurn, selection: ShotBatchProposalInput,
) -> dict[str, object]:
    if (
        turn.master_run_id != run.id or turn.thread_id != run.source_thread_id
        or turn.actor_id != actor.id or run.actor_id != actor.id
        or run.status != "planning" or run.current_plan_id is not None
        or run.desired_state != "run"
    ):
        raise ConflictError(
            "请在尚未确认制作的目标中预览镜头批量计划。",
            details={"code": "SHOT_BATCH_GOAL_NOT_PLANNING"},
        )
    batch = await compile_director_shot_batch(
        session, project=project, actor=actor, selection=selection,
    )
    return {
        "goal": run.goal,
        "shot_batch": batch.model_dump(mode="json"),
        "flows": shot_batch_flows(batch),
        "dependencies": [],
        "completion": SHOT_BATCH_COMPLETION,
        "input_versions": shot_batch_input_versions(batch, project.version),
        "limits": {
            "max_model_calls": 0, "max_tool_calls": 0,
            "max_provider_calls": selection.max_provider_calls,
        },
        "decision_basis": {
            "expected_run_revision": run.revision,
            "expected_control_epoch": run.control_epoch,
            "current_plan_id": None,
            "current_plan_revision": None,
        },
    }


async def require_shot_batch_confirmation(
    session: AsyncSession, *, project: Project, actor: User, plan: DirectorMasterRunPlan,
) -> None:
    frozen = FrozenShotBatch.model_validate(plan.plan_data["shot_batch"])
    current = await compile_director_shot_batch(
        session, project=project, actor=actor, selection=frozen.selection,
    )
    if (
        plan.plan_data.get("input_versions") != shot_batch_input_versions(current, project.version)
        or frozen != current
    ):
        raise ConflictError(
            "批量制作预览已变化，请重新预览后确认。",
            details={"code": "SHOT_BATCH_SCOPE_STALE"},
        )


def shot_batch_project_version(plan: DirectorMasterRunPlan) -> int:
    versions = plan.plan_data.get("input_versions")
    version = versions.get("project") if isinstance(versions, dict) else None
    if type(version) is not int or version < 1:
        raise ValidationAppError("批量计划缺少已确认的项目版本")
    return version


def match_frozen_batch_shot(plan: DirectorMasterRunPlan, shot_id: UUID) -> FrozenBatchShot | None:
    batch = FrozenShotBatch.model_validate(plan.plan_data["shot_batch"])
    return next((shot for shot in batch.shots if shot.shot_id == shot_id), None)
