"""Durable Agent acceptance, atomic adoption, fencing and restart recovery."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from app.contracts.agent import AgentModelResponse
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_leases import recover_expired
from app.director.agent_queue import ACCEPTED_EVENT_TOPIC
from app.director.assistant_models import DirectorMessage
from app.director.runtime.models import DirectorRuntimeControl
from app.director.runtime.versions import AGENT_LOOP, AGENT_V1, AGENT_V2, engine_version
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog, OutboxEvent
from app.shared.errors import ConflictError, ValidationAppError
from sqlalchemy import func, select
from test_director_agent_service import (
    AgentWorld,
    ScriptedModel,
    accept_turn,
    execute,
    read_shot,
)
from test_director_agent_service import agent_world as agent_world


async def _turn(world: AgentWorld, turn_id: UUID) -> DirectorTurn:
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, turn_id)
        assert turn is not None
        return turn


async def test_policy_changed_after_acceptance_blocks_agent_before_submission(agent_world):
    from app.access.models import Project, User
    from app.access.project_data_policy import ProjectDataPolicy
    from app.director.invocation_models import DirectorInvocation

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel()
    receipt = await accept_turn(
        world, thread.id, AgentRequest(content="灯笼", request_key="local-only"), model=model
    )
    async with world.factory() as session:
        actor = await session.get(User, world.service.actor_id)
        project = await session.get(Project, world.service.project_id)
        await ProjectDataPolicy(session, actor=actor, project=project).put(
            expected_revision=0, mode="local_only",
            allowed_destination_revision_ids=[], allowed_purposes=[],
        )
        await session.commit()
    result = await execute(world, receipt, model=model)
    assert result.stop_reason == "EGRESS_LOCAL_ONLY" and not model.calls
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorInvocation.id))) == 0


async def test_acceptance_persists_queued_turn_message_and_outbox_without_model_call(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(text="Never called during acceptance."))

    acceptance, created = await world.service.accept(
        thread.id,
        AgentRequest(content="Read my shot", request_key="accept-once"),
        model=model,
    )

    assert created is True
    assert acceptance.status == "queued"
    assert acceptance.accepted_revision == 1
    assert acceptance.request_key == "accept-once"
    assert acceptance.master_run_id is None
    assert acceptance.read_url.endswith("/requests?request_key=accept-once")
    assert model.calls == []
    turn = await _turn(world, acceptance.turn_id)
    assert turn.status == "queued" and turn.turn_kind == "agent"
    assert turn.agent_control_epoch == 0 and turn.agent_lease_token is None
    assert turn.request_summary["accepted_revision"] == 1
    assert turn.request_summary["request"]["content"] == "Read my shot"
    async with world.factory() as session:
        message = await session.get(DirectorMessage, acceptance.user_message_id)
        assert message is not None
        assert message.turn_id == acceptance.turn_id
        assert message.ordinal == 0 and message.role == "user"
        assert message.content == "Read my shot"
        events = list(await session.scalars(select(EventLog)))
        outbox = list(await session.scalars(select(OutboxEvent)))
        assert len(events) == 1 and len(outbox) == 1
        assert outbox[0].topic == ACCEPTED_EVENT_TOPIC
        assert outbox[0].payload["turn_id"] == str(acceptance.turn_id)
        assert outbox[0].payload["user_message_id"] == str(acceptance.user_message_id)


async def test_acceptance_replay_returns_the_original_fact_without_new_rows(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    request = AgentRequest(content="Hello", request_key="replay-once")
    first, created = await world.service.accept(thread.id, request, model=ScriptedModel())
    assert created is True

    replay, replayed = await world.service.accept(thread.id, request, model=ScriptedModel())

    assert replayed is False
    assert replay == first
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorTurn.id))) == 1
        assert await session.scalar(select(func.count(DirectorMessage.id))) == 1
        assert await session.scalar(select(func.count(OutboxEvent.id))) == 1
    with pytest.raises(ConflictError) as conflict:
        await world.service.accept(
            thread.id,
            AgentRequest(content="Different content", request_key="replay-once"),
            model=ScriptedModel(),
        )
    assert conflict.value.details["code"] == "AGENT_REQUEST_KEY_REUSED"


async def test_supplement_waits_for_prior_turn_and_reads_fresh_project_intent(
    agent_world: AgentWorld,
) -> None:
    from app.access.models import Project

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    first = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="先读项目", request_key="prior", intent="create_goal"),
        model=ScriptedModel(),
    )
    request = AgentRequest(
        content="补充：请核对最新目标",
        request_key="supplement-once",
        intent="supplement",
        predecessor_turn_id=first.turn_id,
    )
    accepted, created = await world.service.accept(thread.id, request, model=ScriptedModel())
    assert created and accepted.predecessor_turn_id == first.turn_id
    assert accepted.master_run_id is not None and accepted.master_run_id == first.master_run_id
    assert accepted.queued_reason == "waiting_predecessor"
    assert (await world.service.accept(thread.id, request, model=ScriptedModel())) == (
        accepted,
        False,
    )
    model = ScriptedModel(AgentModelResponse(text="补充已完成"))
    early = await execute(world, accepted, model=model)
    assert early.status == "queued" and early.queued_reason == "waiting_predecessor"
    assert not model.calls
    async with world.factory() as session:
        assert await session.scalar(select(func.count(OutboxEvent.id)).where(
            OutboxEvent.topic == ACCEPTED_EVENT_TOPIC,
        )) == 1

    original = ScriptedModel(AgentModelResponse(text="原轮只运行一次"))
    assert (await execute(world, first, model=original)).status == "completed"
    assert len(original.calls) == 1
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        assert project is not None
        project.creative_goal = "新的已保存目标"
        project.version += 1
        await session.commit()
    finished = await execute(world, accepted, model=model)
    assert finished.status == "completed" and finished.predecessor_turn_id == first.turn_id
    assert await execute(world, accepted, model=model) == finished
    assert len(model.calls) == 1
    assert "project_delivery_plan_propose" not in {
        tool["function"]["name"] for tool in model.calls[0]["tools"]
    }
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        assert turn is not None
        assert turn.intent_snapshot["project_intent"]["intent"]["creative_goal"] == "新的已保存目标"
        assert await session.scalar(select(func.count(OutboxEvent.id)).where(
            OutboxEvent.topic == ACCEPTED_EVENT_TOPIC,
        )) == 2


@pytest.mark.parametrize("state_schema", [AGENT_V1, AGENT_V2, AGENT_LOOP])
async def test_atomic_adoption_runs_once_and_a_second_worker_never_executes(
    agent_world: AgentWorld,
    state_schema,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="adopt-once"),
        model=ScriptedModel(),
    )
    if state_schema != AGENT_LOOP:
        async with world.factory() as session:
            turn = await session.get(DirectorTurn, acceptance.turn_id)
            control = await session.get(DirectorRuntimeControl, turn.runtime_execution_id)
            if state_schema == AGENT_V1:
                await session.delete(control)
            else:
                control.state_schema_version = state_schema
                control.engine_version = engine_version(state_schema)
            turn.state_schema_version = state_schema
            turn.engine_version = engine_version(state_schema)
            await session.commit()
    model = ScriptedModel(AgentModelResponse(text="Adopted once."))

    first = await execute(world, acceptance, model=model)
    second = await execute(world, acceptance, model=model)

    if state_schema == AGENT_LOOP:
        assert first.status == "completed" and first.model_calls == len(model.calls) == 1
    else:
        assert first.status == "failed" and first.stop_reason == "agent_engine_retired"
        assert first.model_calls == len(model.calls) == 0
    assert second == first
    turn = await _turn(world, acceptance.turn_id)
    assert turn.agent_control_epoch == (2 if state_schema == AGENT_V1 else 0)
    assert turn.agent_lease_token is None
    async with world.factory() as session:
        control = await session.get(DirectorRuntimeControl, turn.runtime_execution_id)
        if state_schema == AGENT_V1:
            assert control is None
        else:
            assert control is not None and control.lease_epoch == 1
            assert control.lease_owner is None and control.status == first.status


async def test_late_owner_result_cannot_overwrite_a_newer_epoch(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="fenced-late"),
        model=ScriptedModel(),
    )
    observed: dict[str, object] = {}

    class ExpiringModel(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            async with world.factory() as session:
                turn = await session.get(DirectorTurn, kwargs["turn_id"])
                assert turn is not None and turn.status == "thinking"
                assert turn.agent_lease_token is None
                control = await session.get(DirectorRuntimeControl, turn.runtime_execution_id)
                assert control is not None and control.lease_owner is not None
                observed["epoch"] = control.lease_epoch
                # The worker stalls until its lease expires; recovery fences it.
                control.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
            async with world.factory() as session:
                expired = await session.get(DirectorTurn, kwargs["turn_id"])
                assert expired is not None
                await recover_expired(session, project_id=world.service.project_id, turn=expired)
                await session.commit()
            return AgentModelResponse(text="A late answer from the replaced owner.")

    model = ExpiringModel()
    result = await execute(world, acceptance, model=model)

    assert result.status == "failed"
    assert result.stop_reason == "unknown_submission"
    assert result.assistant_message_id is None
    assert len(model.calls) == 1
    turn = await _turn(world, acceptance.turn_id)
    assert observed["epoch"] == 1
    assert turn.agent_control_epoch == 0
    assert turn.agent_lease_token is None
    async with world.factory() as session:
        assert (
            await session.scalar(
                select(func.count(DirectorMessage.id)).where(
                    DirectorMessage.turn_id == acceptance.turn_id,
                    DirectorMessage.role == "assistant",
                )
            )
            == 0
        )
    # A later worker never adopts the fenced Turn or repeats the submission.
    assert await execute(world, acceptance, model=model) == result
    assert len(model.calls) == 1


async def test_unknown_submission_is_never_resent_by_any_later_worker(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="Analyze", request_key="unknown-never"),
        model=ScriptedModel(),
    )
    model = ScriptedModel(TimeoutError("possibly billed"))

    first = await execute(world, acceptance, model=model)
    again = await execute(world, acceptance, model=model)

    assert first.status == "failed" and first.stop_reason == "unknown_submission"
    assert again == first
    assert len(model.calls) == 1
    turn = await _turn(world, acceptance.turn_id)
    assert turn.transport_status == "unknown_submission"
    with pytest.raises(ConflictError) as refused:
        await world.service.retry_failed(
            acceptance.turn_id,
            expected_revision=first.version,
            request_key="must-not-retry-unknown",
            model=ScriptedModel(),
        )
    assert refused.value.details["code"] == "DIRECTOR_AGENT_RETRY_CONFIRMATION_REQUIRED"


async def test_known_failed_goal_retry_keeps_original_intent_and_run(
    agent_world: AgentWorld,
) -> None:
    from app.director.master_run_models import DirectorMasterRun

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = await accept_turn(
        world,
        thread.id,
        AgentRequest(
            content="请为灯会拟一个完整方案",
            request_key="failed-goal",
            intent="create_goal",
        ),
        model=ScriptedModel(),
    )
    failed = await execute(
        world,
        original,
        model=ScriptedModel(
            ValidationAppError(
                "Definitively rejected by the model",
                details={"code": "DIRECTOR_AGENT_MODEL_FAILED"},
            )
        ),
    )
    assert failed.status == "failed" and failed.retry_candidate
    args = {"expected_revision": failed.version, "request_key": "failed-goal-retry"}
    retry, created = await world.service.retry_failed(
        original.turn_id, **args, model=ScriptedModel()
    )
    assert created and retry.turn_id != original.turn_id
    assert (
        retry.retry_of_turn_id == original.turn_id and retry.master_run_id == original.master_run_id
    )
    assert await world.service.retry_failed(original.turn_id, **args, model=ScriptedModel()) == (
        retry,
        False,
    )
    model = ScriptedModel(AgentModelResponse(text="重试已收到灯会目标。"))
    current = await execute(world, retry, model=model)
    assert current.status == "completed" and current.retry_of_turn_id == original.turn_id
    assert current.context_usage and current.context_usage.request_bytes
    assert len(model.calls) == 1
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorMasterRun.id))) == 1
        row = await session.get(DirectorMessage, retry.user_message_id)
        assert row and row.content == "请为灯会拟一个完整方案"


async def test_queue_wait_is_recorded_without_consuming_execution_deadline(agent_world) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="long-queue-wait"),
        model=ScriptedModel(),
    )
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, acceptance.turn_id)
        assert turn is not None
        assert turn.deadline is None
        turn.created_at = datetime.now(UTC) - timedelta(hours=3)
        await session.commit()
    model = ScriptedModel(AgentModelResponse(text="Queue wait did not consume execution time."))

    result = await execute(world, acceptance, model=model)

    assert result.status == "completed" and len(model.calls) == 1
    assert result.queue_wait_seconds > 2 * 3600
    saved = await _turn(world, acceptance.turn_id)
    assert saved.deadline.replace(tzinfo=UTC) == result.execution_started_at + timedelta(hours=2)


async def test_running_model_stops_at_deadline_and_preserves_ambiguous_submission(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="灯会", request_key="queued-wait", limits={"deadline_seconds": 5}),
        model=ScriptedModel(),
    )

    class WaitingModel(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            await asyncio.Event().wait()

    model = WaitingModel()
    # The deadline must still fire while the model is running. A one-second
    # deadline expired before the first model call on a loaded host, which
    # measured admission latency rather than the deadline contract.
    async with asyncio.timeout(30):
        result = await execute(world, acceptance, model=model)
    assert result.stop_reason == "deadline_exceeded" and len(model.calls) == 1
    assert result.transport_status == "unknown_submission"
    assert result.halt_receipt and result.halt_receipt.retry_class == "none"
    assert result.halt_receipt.model_step == 1


async def test_worker_scan_finds_queued_work_without_any_published_wakeup(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="scan-only"),
        model=ScriptedModel(),
    )
    # Simulate a lost Outbox publish/Redis job: only the database fact remains.
    async with world.factory() as session:
        event = await session.scalar(select(OutboxEvent))
        assert event is not None and event.status == "pending"
        await session.delete(event)
        await session.commit()
    from app.access.work_scopes import list_pending_agent_turn_scopes

    async with world.factory() as session:
        found = await list_pending_agent_turn_scopes(session, limit=10)
    assert [turn_id for turn_id, _scope in found] == [acceptance.turn_id]

    model = ScriptedModel(AgentModelResponse(text="Executed from the durable scan."))
    result = await execute(world, acceptance, model=model)
    assert result.status == "completed" and len(model.calls) == 1
    async with world.factory() as session:
        assert await list_pending_agent_turn_scopes(session, limit=10) == []


async def test_acceptance_keeps_the_frozen_tool_contract_for_later_execution(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(read_shot(world.shot_id), AgentModelResponse(text="Read complete."))
    acceptance = await accept_turn(
        world,
        thread.id,
        AgentRequest(content="Read my shot", request_key="frozen-tools"),
        model=model,
    )
    turn = await _turn(world, acceptance.turn_id)
    frozen = turn.intent_snapshot["tools"]
    assert isinstance(frozen, list) and frozen

    result = await execute(world, acceptance, model=model)

    assert result.status == "completed"
    saved = await _turn(world, acceptance.turn_id)
    assert saved.intent_snapshot["tools"] == frozen
    assert saved.context_hash == turn.context_hash


async def test_compact_tool_grants_share_specs_and_reject_missing_evidence(agent_world):
    from app.director.agent_tools import ToolRegistry, openai_tools_from_specs
    from app.director.invocation_models import DirectorToolContract
    from app.director.journal_parts import load_tool_contracts

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(text="Read complete."))
    first = await accept_turn(
        world, thread.id, AgentRequest(content="Read my shot", request_key="tools-first"),
        model=model,
    )
    assert (await execute(world, first, model=model)).status == "completed"
    second_model = ScriptedModel()
    second = await accept_turn(
        world, thread.id, AgentRequest(content="Read again", request_key="tools-second"),
        model=second_model,
    )
    async with world.factory.begin() as session:
        prior = await session.get(DirectorTurn, first.turn_id)
        current = await session.get(DirectorTurn, second.turn_id)
        assert prior is not None and current is not None
        grants = current.intent_snapshot["tools"]
        assert grants == prior.intent_snapshot["tools"]
        assert all("contract_ref" in row and "input_schema" not in row for row in grants)
        full = await load_tool_contracts(session, project_id=current.project_id, grants=grants)
        # The pre-migration inline grants resolve in the same order independent
        # of a later registry; the current registry still gates execution.
        assert await load_tool_contracts(
            session, project_id=current.project_id, grants=full,
        ) == full
        context = world.service._context.execution_context(current)
        specs = ToolRegistry().frozen_specs(context, full)
        assert openai_tools_from_specs(specs) == model.calls[0]["tools"]
        saved = list(await session.scalars(select(DirectorToolContract).where(
            DirectorToolContract.project_id == current.project_id,
        )))
        assert {row.digest for row in saved} == {row["contract_ref"] for row in grants}
        await session.delete(saved[0])
    halted = await execute(world, second, model=second_model)
    assert halted.status == "failed" and halted.stop_reason == "tool_contract_changed"
    assert not second_model.calls


async def test_selected_candidate_is_bound_to_messages_and_replay(agent_world: AgentWorld) -> None:
    from app.director.agent_contracts import AgentUIContext, SelectedReference
    from app.execution.models import Artifact
    from app.shared.errors import NotFoundError

    w = agent_world
    thread = await w.service.open_thread(AgentThreadCreate())
    async with w.factory() as session:
        media = Artifact(
            project_id=w.service.project_id,
            artifact_type="image",
            storage_state="available",
            object_key="fixture/private",
            content_hash="f" * 64,
            mime_type="image/png",
            byte_size=100,
        )
        other = Artifact(
            project_id=w.other_project_id,
            artifact_type="image",
            storage_state="available",
            object_key="fixture/foreign",
            content_hash="e" * 64,
            mime_type="image/png",
            byte_size=100,
        )
        session.add_all([media, other])
        await session.commit()
    context = AgentUIContext(
        selected_refs=[
            SelectedReference(kind="artifact", id=media.id),
        ]
    )
    request = AgentRequest(content="讨论这个候选", request_key="selection", ui_context=context)
    model = ScriptedModel(AgentModelResponse(text="已记录候选。"))
    with pytest.raises(NotFoundError):
        await w.service.accept(
            thread.id,
            request.model_copy(
                update={
                    "ui_context": AgentUIContext(
                        selected_refs=[SelectedReference(kind="artifact", id=other.id)]
                    )
                }
            ),
            model=model,
        )
    with pytest.raises(NotFoundError):
        await w.service.accept(
            thread.id,
            request.model_copy(
                update={
                    "ui_context": AgentUIContext(
                        selected_refs=[
                            SelectedReference(kind="shot", id=w.shot_id),
                            SelectedReference(kind="artifact", id=media.id),
                        ]
                    )
                }
            ),
            model=model,
        )
    from app.execution.models import NodeRun
    from app.production.service import GraphService

    async with w.factory() as session:
        gs = GraphService(session)
        graph = await gs.create_graph(
            project_id=w.service.project_id,
            scope_type="shot",
            scope_entity_id=w.shot_id,
            template_key="ui-selection-test",
            created_by=w.service.actor_id,
            definition={
                "nodes": [{"key": "keyframe", "type": "keyframe", "name": "Frame"}],
                "edges": [],
            },
        )
        materialized = await gs.materialize_definition(version_id=graph.current_version_id)
        producer = NodeRun(
            project_id=w.service.project_id,
            graph_version_id=materialized.version.id,
            graph_node_id=materialized.nodes["keyframe"].id,
            attempt_no=1,
            idempotency_key="ui-candidate",
            input_hash="d" * 64,
            status="completed",
            result_artifact_id=media.id,
            created_by=w.service.actor_id,
            input_snapshot={"shot_id": str(w.shot_id)},
        )
        session.add(producer)
        await session.flush()
        stored = await session.get(Artifact, media.id)
        stored.produced_by_run_id = producer.id
        await session.commit()
    context.selected_refs.insert(0, SelectedReference(kind="shot", id=w.shot_id))
    accepted = await accept_turn(w, thread.id, request, model=model)
    assert not model.calls
    assert (await _turn(w, accepted.turn_id)).intent_snapshot["ui_context"] == context.model_dump(
        mode="json"
    )
    await execute(w, accepted, model=model)
    assert len(model.calls) == 1
    assert str(media.id) in str(model.calls[0]["messages"])
    assert "fixture/private" not in str(model.calls[0]["messages"])
    page = await w.service.read_thread(thread.id, limit=20, offset=None)
    messages = [row for row in page["messages"] if row["turn_id"] == accepted.turn_id]
    assert {row["role"] for row in messages} == {"user", "assistant"}
    assert all(row["context"] == context.model_dump(mode="json") for row in messages)
    with pytest.raises(ConflictError):
        await w.service.replay(thread.id, request.model_copy(update={"ui_context": None}))


@pytest.mark.parametrize("code", ["insufficient_balance", "quota_exhausted"])
async def test_initial_funding_rejection_allows_only_an_explicit_new_turn(agent_world, code):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())

    class RejectedModel(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            raise ValidationAppError(
                "Provider private account information",
                details={"code": "DIRECTOR_AGENT_MODEL_FAILED", "provider_code": code},
            )

    acceptance = await accept_turn(
        world, thread.id, AgentRequest(content="核对灯会目标", request_key=code),
        model=ScriptedModel(),
    )
    model = RejectedModel()
    result = await execute(world, acceptance, model=model)

    assert result.status == "failed" and result.stop_reason == code
    assert result.transport_status == "failed" and len(model.calls) == 1
    assert result.halt_receipt and result.halt_receipt.retry_class == "none"
    assert not result.halt_receipt.can_resume and result.retry_candidate
    assert "继续讨论" in result.halt_receipt.next_step
    assert "private account information" not in str(result)
    async with world.factory() as session:
        control = await session.scalar(
            select(DirectorRuntimeControl).where(DirectorRuntimeControl.turn_id == result.turn_id)
        )
        assert control.checkpoint_ref is None and control.status == "failed"

    class DifferentBinding(ScriptedModel):
        resolution = {**ScriptedModel.resolution, "connection_revision": "r2"}

    different_binding = DifferentBinding()
    with pytest.raises(ConflictError) as changed:
        await world.service.retry_failed(
            acceptance.turn_id, expected_revision=result.version, request_key=f"{code}-retry",
            model=different_binding,
        )
    assert changed.value.details["code"] == "DIRECTOR_AGENT_RETRY_MODEL_CHANGED"
    assert not different_binding.calls

    followup = ScriptedModel(AgentModelResponse(text="已继续核对灯会目标。"))
    continued, created = await world.service.retry_failed(
        acceptance.turn_id, expected_revision=result.version, request_key=f"{code}-retry",
        model=followup,
    )
    assert created and continued.turn_id != acceptance.turn_id
    assert not followup.calls
    successor = await _turn(world, continued.turn_id)
    assert "read_continuation" not in successor.intent_snapshot
    assert successor.intent_snapshot["retry_of_turn_id"] == str(acceptance.turn_id)
    original = await _turn(world, acceptance.turn_id)
    assert original.status == "failed" and original.revision == result.version

    completed = await execute(world, continued, model=followup)
    assert completed.status == "completed" and len(followup.calls) == 1
    assert len(model.calls) == 1
