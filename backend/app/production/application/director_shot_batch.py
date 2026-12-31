"""Compile a bounded selected-shot preview through the Workbench batch planner."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.contracts.director_shot_batch import (
    FrozenBatchShot,
    FrozenShotBatch,
    ShotBatchProposalInput,
    ShotBatchReference,
)
from app.contracts.production_commands import ExecutionBody
from app.production.application.batch_production import prepare_batch
from app.shared.errors import ConflictError, ValidationAppError


async def compile_director_shot_batch(
    session: AsyncSession, *, project: Project, actor: User, selection: ShotBatchProposalInput,
) -> FrozenShotBatch:
    owner_project = await ProjectService(session).get_project_for_owner(
        project_id=project.id, actor=actor,
    )
    choices = {choice.shot_id: choice for choice in selection.shots}
    preview, prepared = await prepare_batch(
        session, project=owner_project, user_id=actor.id, stage=selection.stage,
        scene_id=None, shot_choices=choices,
    )
    if set(choices) != prepared.keys():
        # Only disclose this fixed deployment reason once every requested shot
        # is found in scope and no other blocker (including a stale version) exists.
        not_ready = [item for item in preview.items if item.disposition != "ready"]
        if (
            {item.shot_id for item in preview.items} == set(choices)
            and not_ready
            and all(
                item.disposition == "blocked"
                and item.reason == "REFERENCE_DELIVERY_NOT_CONFIGURED"
                for item in not_ready
            )
        ):
            raise ValidationAppError(
                "Reference delivery requires administrator configuration",
                details={"code": "REFERENCE_DELIVERY_NOT_CONFIGURED"},
            )
        raise ConflictError(
            "镜头无法按该范围制作，请重新核对保存后的镜头和模型。",
            details={
                "code": "SHOT_BATCH_SCOPE_STALE",
                "blocked": [
                    {"shot_id": str(item.shot_id), "reason": item.reason}
                    for item in preview.items if item.disposition != "ready"
                ],
            },
        )
    frozen = []
    for item in preview.items:
        command_input, plan, compiler_proof = prepared[item.shot_id]
        model_id = plan.resolved_model.resolved_model_id
        if not plan.plan_fingerprint or not model_id:
            raise ValidationAppError("镜头缺少冻结的计划指纹")
        frozen.append(FrozenBatchShot(
            shot_id=item.shot_id,
            scene_id=item.scene_id,
            shot_number=item.shot_number,
            model_id=model_id,
            effective_prompt=plan.prompt,
            effective_options=plan.effective_options,
            references=tuple(ShotBatchReference(
                purpose=ref.purpose, role=ref.role, artifact_id=ref.artifact_id,
                asset_version_id=ref.asset_version_id, delivery=ref.delivery,
            ) for ref in plan.planned_references),
            command=ExecutionBody(
                **command_input.model_dump(
                    exclude={"project_id", "shot_id", "experiment_branch_id"},
                ),
                plan_fingerprint=plan.plan_fingerprint,
                compiler_wire_fingerprint=compiler_proof,
                accepted_approximations=plan.accepted_approximations,
            ),
        ))
    return FrozenShotBatch(selection=selection, shots=tuple(frozen))
