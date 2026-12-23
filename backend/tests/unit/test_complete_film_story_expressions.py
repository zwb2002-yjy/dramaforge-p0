"""Selected direction expressions in the actual complete-film Story step."""

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.creative_direction import StoryDirectionComparison
from app.access.guard import select_access_scope
from app.access.models import ProjectCreativeProfile
from app.access.projects import ProjectService
from app.assets.models import ScriptDocument, Shot
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.agent_source_basis import AgentSourceBasis
from app.director.business_flow_worker import _advance_complete_film
from app.director.complete_film_plan import STORY_FLOW_KEY
from app.director.film_expressions import freeze_film_expressions
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_expression import text_hash
from app.execution.models import NodeRun, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.shared.errors import ValidationAppError
from app.shared.story_expression import (
    FILM_EXPRESSION_PLAN,
    FILM_EXPRESSION_PROOF,
    DirectionExpressionSnapshot,
    FilmExpressionReceipt,
    StoryExpressionPoint,
    StoryNarrationLocation,
)
from app.storage import minio_store
from app.workers.complete_film import execute_complete_film_step
from sqlalchemy import select
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
from tests.fixtures.film_narration import (
    institutional_narration_proposal,
    seed_local_narrator,
    seed_narration_still,
)
from tests.fixtures.institution_narration import SEGMENTS


def test_metadata_does_not_change_approved_narration_or_repeat_a_phrase() -> None:
    visual = {"kind": "asset_version", **{name: str(uuid4()) for name in (
        "asset_id", "asset_version_id", "asset_version_reference_id",
    )}}
    proposal = DeliveryPlanProposalInput.model_validate(institutional_narration_proposal(
        visual, voice_binding=uuid4(),
    ))
    film = proposal.complete_film
    assert film is not None
    point = SEGMENTS[-1]
    direction = DirectionExpressionSnapshot(
        profile_id=uuid4(), profile_version=2, selected_index=1,
        points=(StoryExpressionPoint(phrase=point.text, kind="artistic"),),
    )
    before = film.model_dump(mode="json")
    bound = freeze_film_expressions(film, direction)
    [anchor] = bound.points
    assert isinstance(anchor, StoryNarrationLocation) and anchor.segment_key == point.key
    assert anchor.field_hash == text_hash(point.text) and bound.document_hash == text_hash(
        film.combined_story,
    )
    assert film.model_dump(mode="json") == before
    [episode] = film.episodes
    duplicate = episode.model_copy(update={
        "story_markdown": episode.story_markdown + f"\nDialogue: {point.text}",
    })
    with pytest.raises(ValidationAppError) as repeated:
        freeze_film_expressions(film.model_copy(update={"episodes": [duplicate]}), direction)
    assert repeated.value.details["code"] == "STORY_EXPRESSION_UNMAPPED"
    no_voice = episode.model_copy(update={"generations": []})
    with pytest.raises(ValidationAppError) as unbound:
        freeze_film_expressions(film.model_copy(update={"episodes": [no_voice]}), direction)
    assert unbound.value.details["code"] == "FILM_EXPRESSION_NARRATION_UNBOUND"


async def test_real_film_story_worker_keeps_narration_metadata_in_original_receipt(
    session, monkeypatch,
) -> None:
    network = AsyncMock(side_effect=AssertionError("unmocked network"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", network)
    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    project, actor, thread = await seed_master_run_project(session, work_type="animation_promo")
    await select_access_scope(
        session, user_id=actor.id, project_id=project.id, workspace_id=project.workspace_id,
    )
    narrator = await seed_local_narrator(session, project, actor)
    assert narrator.binding_id is not None
    picture = await seed_narration_still(session, project, actor, store)
    result = DeliveryPlanProposalInput.model_validate(institutional_narration_proposal(
        picture, voice_binding=narrator.binding_id,
    ))
    film = result.complete_film
    assert film is not None
    direction = "从入口写到水中的灯影"
    profile = await session.scalar(select(ProjectCreativeProfile).where(
        ProjectCreativeProfile.project_id == project.id,
    ))
    assert profile is not None
    await ProjectService(session).set_creative_direction(
        project_id=project.id, actor=actor, expected_profile_version=profile.version,
        direction=direction,
        comparison=StoryDirectionComparison.model_validate({
            "options": [
                {"direction": direction, "reason": "实景到比喻", "cultural_basis": "人工标注",
                 "expression_points": [
                     {"phrase": SEGMENTS[0].text, "kind": "uncertain"},
                     {"phrase": SEGMENTS[1].text, "kind": "artistic"},
                 ]},
                {"direction": "从灯具工序起笔", "reason": "物件过程叙事", "cultural_basis": "未知"},
            ],
            "selected_index": 0,
        }),
    )
    port = FilmProduction(session)
    production = ProductionRunFacts(session)
    service = MasterRunService(
        session, actor=actor, project=project, film_production=port, run_production=production,
    )
    turn = await seed_master_run_turn(session, project, actor, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="保留旁白表达标注")
    plan, proposal_id = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(), max_provider_calls=2,
    )
    assert FILM_EXPRESSION_PLAN in plan.plan_data
    preview = await service.complete_film_preview(plan)
    assert preview is not None
    assert [item.phase for item in preview.episodes[0].expression_evidence] == ["planned"] * 2
    decisions = PartialApplyInput(decisions=[
        ProposalDecision(item_id=plan.decision_ref, decision="accepted"),
    ])
    applied = await ProposalService(
        session, actor=actor, film_production=port, run_production=production,
    ).partial_apply(project=project, proposal_id=proposal_id, apply_input=decisions)
    assert applied.accepted == [plan.decision_ref], applied.failed
    flows = service._flows()
    [instance] = [row for row in await flows.list_for_run(run.id) if row.flow_key == STORY_FLOW_KEY]
    async def execute_story():
        await _advance_complete_film(
            session, actor=actor, project=project, service=flows, instance=instance,
            execute_step=execute_complete_film_step, film_production=port,
        )
        return await flows.complete_film_receipts(instance.id)

    receipt = await execute_story()
    assert await execute_story() == receipt
    episode = receipt["apply_story"]["episodes"]["1"]
    proof = FilmExpressionReceipt.model_validate(episode[FILM_EXPRESSION_PROOF])
    assert proof.plan_id == plan.id and proof.plan_hash == plan.plan_hash
    assert proof.script_document_id == UUID(episode["script_document_id"])
    script = await session.get(ScriptDocument, proof.script_document_id)
    assert script is not None and script.raw_text == film.combined_story
    assert proof.document_hash == script.content_hash
    assert [row.kind for row in proof.points] == ["narration", "narration"]
    assert [row.location.field_hash for row in proof.points] == [
        text_hash(item.text) for item in SEGMENTS
    ]
    assert list(await session.scalars(select(Shot.dialogue).where(
        Shot.project_id == project.id,
    ))) == [""]
    latest = await service.complete_film_preview(plan)
    assert latest is not None
    readback = latest.episodes[0].expression_evidence
    assert [item.phase for item in readback] == ["applied"] * 2
    assert all(item.receipt_id and item.shot_number is None for item in readback)
    assert (await session.scalar(select(NodeRun.id))) is None
    assert (await session.scalar(select(ProviderOperation.id))) is None
    network.assert_not_called()
