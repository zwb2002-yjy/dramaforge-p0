"""One exact Owner decision activates a frozen batch and its scoped flows."""

import pytest
from app.assets.models import Episode, Scene, Shot
from app.contracts.director_shot_batch import (
    FrozenBatchShot,
    FrozenShotBatch,
    ShotBatchApproval,
    ShotBatchChoice,
    ShotBatchProposalInput,
)
from app.contracts.production_commands import ExecutionBody
from app.director import shot_batch_plan
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
)
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.execution.models import NodeRun, ProviderOperation
from app.shared.errors import ConflictError
from sqlalchemy import func, select
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn


async def test_batch_confirmation_binds_hash_cap_and_exact_current_preview(session, monkeypatch):
    project, actor, thread = await seed_master_run_project(session)
    turn = await seed_master_run_turn(session, project, actor, thread)
    service = MasterRunService(session, actor=actor, project=project)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="补齐两个镜头的关键帧")
    episode = Episode(project_id=project.id, episode_number=1, title="灯会", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id, scene_number=1, location_name="灯会",
        time_of_day="night", synopsis="",
    )
    session.add(scene)
    await session.flush()
    shots = [Shot(
        project_id=project.id, scene_id=scene.id, shot_number=index, version=2,
        visual_description=f"镜头 {index}",
    ) for index in (1, 2)]
    session.add_all(shots)
    await session.flush()
    choices = tuple(ShotBatchChoice(shot_id=shot.id, expected_shot_version=2) for shot in shots)
    selection = ShotBatchProposalInput(stage="image_keyframe", shots=choices, max_provider_calls=2)
    frozen = FrozenShotBatch(selection=selection, shots=tuple(
        FrozenBatchShot(
            shot_id=choice.shot_id, scene_id=scene.id, shot_number=index,
            model_id="saved-image-model", effective_prompt=f"镜头 {index}", effective_options={},
            command=ExecutionBody(
                stage=selection.stage, prompt=f"镜头 {index}", mode_id="text_to_image",
                expected_shot_version=choice.expected_shot_version,
                plan_fingerprint="a" * 64, compiler_wire_fingerprint="b" * 64,
            ),
        ) for index, choice in enumerate(choices, 1)
    ))
    current = frozen

    async def compile_preview(*args, **kwargs):
        assert kwargs["selection"] == selection
        return current

    monkeypatch.setattr(shot_batch_plan, "compile_director_shot_batch", compile_preview)
    plan, proposal_id = await service.propose_shot_batch(turn, selection=selection)
    assert run.current_plan_id is None
    assert await session.scalar(select(func.count(DirectorBusinessFlowInstance.id))) == 0
    assert await session.scalar(select(func.count(NodeRun.id))) == 0

    async def decide(approval):
        return await ProposalService(session, actor=actor).partial_apply(
            project=project, proposal_id=proposal_id,
            apply_input=PartialApplyInput(
                decisions=[ProposalDecision(item_id=plan.decision_ref, decision="accepted")],
                shot_batch_approval=approval,
            ),
        )

    correct = ShotBatchApproval(plan_hash=plan.plan_hash, max_provider_calls=2)
    for wrong in (None, correct.model_copy(update={"plan_hash": "c" * 64}),
                  correct.model_copy(update={"max_provider_calls": 1})):
        with pytest.raises(ConflictError) as denied:
            await decide(wrong)
        assert denied.value.details["code"] == "SHOT_BATCH_APPROVAL_MISMATCH"
    current = frozen.model_copy(update={"shots": (
        frozen.shots[0].model_copy(update={"effective_prompt": "changed"}), frozen.shots[1],
    )})
    failed = await decide(correct)
    assert failed.failed[0]["code"] == "SHOT_BATCH_SCOPE_STALE"
    assert await session.scalar(select(func.count(DirectorBusinessFlowInstance.id))) == 0
    current = frozen
    accepted = await decide(correct)
    assert accepted.accepted == [plan.decision_ref], accepted.failed
    assert (await decide(correct)).accepted == [plan.decision_ref]
    instances = list(await session.scalars(select(DirectorBusinessFlowInstance)))
    steps = list(await session.scalars(select(DirectorBusinessFlowStep)))
    assert run.current_plan_id == plan.id and run.status == "waiting"
    assert {instance.scope_entity_id for instance in instances} == {c.shot_id for c in choices}
    assert len(steps) == len(choices) and {step.step_key for step in steps} == {"produce"}
    assert await session.scalar(select(func.count(NodeRun.id))) == 0
    assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
