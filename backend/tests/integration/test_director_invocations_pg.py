"""Real invocation identity, transition, replay and tenant boundaries."""

import asyncio
from uuid import uuid4

import pytest
from app.access.models import Project
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.text_transport import DirectorTextRuntimeAdapter
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.providers.contracts.common import ExecutionContext, GenerationStatus, ProviderCreateResult
from app.providers.contracts.text import (
    TextContextBudgetReceipt,
    TextGenerateRequest,
    TextMessage,
    text_request_hash,
)
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import ModelRegistry
from app.shared.db import set_rls_context
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from pydantic import BaseModel
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_director_turn_lifecycle_pg import _alembic, _async_url, _create_database, _drop_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark
from tests.unit.test_litellm_text_bridge import strict_text_budget
from tests.unit.test_workbench_execution import _seed


class Suggestion(BaseModel):
    text: str


class NeverTextModel:
    def __init__(self) -> None:
        self.calls = 0
        self.preflights = 0

    async def preflight_context(self, *, request, model_id):
        self.preflights += 1
        raise AssertionError("Stored invocation recovery must not need the unavailable counter")

    async def generate(
        self,
        *,
        request: TextGenerateRequest,
        model_id: str,
        context: ExecutionContext,
    ) -> ProviderCreateResult:
        self.calls += 1
        raise AssertionError((request, model_id, context))


@pytest.mark.asyncio
async def test_invocation_identity_unknown_response_and_verified_result_survive_sessions():
    dbname = f"dramaforge_d3_invocation_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    app_engine = create_async_engine(
        _async_url(dbname),
        connect_args={"server_settings": {"role": "dramaforge_app"}},
    )
    try:
        _alembic(dbname)
        admin = async_sessionmaker(engine, expire_on_commit=False)
        factory = async_sessionmaker(app_engine, expire_on_commit=False)
        async with admin() as session:
            project, _binding, actor = await _seed(session)
            await session.commit()
            other, _other_binding, other_actor = await _seed(session)
            turn = DirectorTurn(
                project_id=project.id,
                workspace_id=project.workspace_id,
                actor_id=actor.id,
                scope_type="shot",
                scope_entity_id=uuid4(),
                request_key="invocation-test",
                context_hash="a" * 64,
            )
            session.add(turn)
            await session.commit()
        args = dict(
            project_id=project.id,
            turn_id=turn.id,
            invocation_key="step:1:primary:1",
            step_key="step:1:primary",
            attempt=1,
            model_resolution={"model_id": "test-model", "binding_revision": 1},
            request_snapshot={"prompt": "A bounded suggestion"},
            output_schema=Suggestion.model_json_schema(mode="validation"),
            intent_version="v1",
        )

        async def scope(session):
            await set_rls_context(
                session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id
            )

        async def prepare():
            async with factory() as session:
                await scope(session)
                row = await InvocationService(session).prepare(**args)
                await session.commit()
                return row.id

        first, second = await asyncio.gather(prepare(), prepare())
        assert first == second
        async with factory() as session:
            await scope(session)
            with pytest.raises(ConflictError):
                await InvocationService(session).prepare(
                    **{
                        **args,
                        "request_snapshot": {"prompt": "Changed"},
                    }
                )
            await session.rollback()

        async def start():
            async with factory() as session:
                await scope(session)
                accepted = await InvocationService(session).start(
                    project_id=project.id,
                    invocation_id=first,
                )
                await session.commit()
                return accepted

        assert sorted(await asyncio.gather(start(), start())) == [False, True]
        async with factory() as session:
            await scope(session)
            await InvocationService(session).mark_unknown(
                project_id=project.id,
                invocation_id=first,
            )
            await session.commit()
        assert not await start()
        async with factory() as session:
            await scope(session)
            row = await InvocationService(session).complete(
                project_id=project.id,
                invocation_id=first,
                output=Suggestion(text="Verified"),
                token_usage={"prompt_tokens": 10},
            )
            assert row.cost_status == "unknown" and row.reported_cost is None
            await session.commit()
        assert await prepare() == first
        assert not await start()
        async with factory() as session:
            await scope(session)
            journal = InvocationService(session)
            restored = await journal.get(project_id=project.id, invocation_id=first)
            assert restored.validated_output == {"text": "Verified"}
            with pytest.raises(ConflictError):
                await journal.complete(
                    project_id=project.id,
                    invocation_id=first,
                    output=Suggestion(text="Changed"),
                    token_usage={"prompt_tokens": 10},
                )
            await session.rollback()
        for invalid in ({"status": "prepared"}, {"cost_status": "reported"}):
            async with factory() as session:
                await scope(session)
                with pytest.raises(IntegrityError):
                    await session.execute(
                        update(DirectorInvocation)
                        .where(
                            DirectorInvocation.id == first,
                        )
                        .values(**invalid)
                    )
                await session.rollback()
        async with factory() as session:
            await set_rls_context(
                session,
                user_id=other_actor.id,
                workspace_id=other.workspace_id,
                project_id=other.id,
            )
            assert await session.scalar(select(DirectorInvocation)) is None
            with pytest.raises(NotFoundError):
                await InvocationService(session).get(project_id=project.id, invocation_id=first)
            result = await session.execute(
                update(DirectorInvocation)
                .where(
                    DirectorInvocation.id == first,
                )
                .values(status="failed")
            )
            assert result.rowcount == 0
            await session.rollback()
        # Even a privileged insert cannot attach a project's invocation to a
        # different project's turn: the composite foreign key is authoritative.
        async with admin() as session:
            bad = DirectorInvocation(
                **{**args, "project_id": other.id, "invocation_key": "forged"},
                input_hash="b" * 64,
            )
            session.add(bad)
            with pytest.raises(IntegrityError):
                await session.flush()
            await session.rollback()
    finally:
        await app_engine.dispose()
        await engine.dispose()
        await _drop_database(dbname)


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True], ids=["unverified", "strict-frozen"])
async def test_transport_recovers_completed_journal_and_never_replays_uncertain_submission(strict):
    dbname = f"dramaforge_d3_transport_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    app_engine = create_async_engine(
        _async_url(dbname),
        connect_args={"server_settings": {"role": "dramaforge_app"}},
    )
    try:
        _alembic(dbname)
        admin = async_sessionmaker(engine, expire_on_commit=False)
        factory = async_sessionmaker(app_engine, expire_on_commit=False)
        async with admin() as session:
            project, _binding, actor = await _seed(session)
            await session.commit()

        async def scope(session):
            await set_rls_context(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )

        async def make_turn(session, *, request_key: str):
            scope_entity_id = uuid4()
            context_payload = {"shot": "frozen"}
            intent_snapshot = {"request": "bounded"}
            input_versions = {"shot": 1}
            turn, created = await DirectorTurnService(session).create_or_get(
                project=project,
                actor=actor,
                scope_type="shot",
                scope_entity_id=scope_entity_id,
                request_key=request_key,
                context_snapshot={
                    "workspace_id": str(project.workspace_id),
                    "project_id": str(project.id),
                    "scope_type": "shot",
                    "scope_entity_id": str(scope_entity_id),
                    "slot": str(ModelSlot.PLANNING_STORYBOARD),
                    "input_versions": input_versions,
                    "intent": intent_snapshot,
                    "context": context_payload,
                },
                input_versions=input_versions,
                intent_snapshot=intent_snapshot,
                max_steps=4,
            )
            assert created
            await DirectorTurnService(session).claim(
                project_id=project.id,
                turn_id=turn.id,
                expected_revision=turn.revision,
            )
            turn.model_resolution = {
                "slot": str(ModelSlot.PLANNING_STORYBOARD),
                "model_id": "test/director",
                "model_binding_ref": "test/director:planning.storyboard",
                **({"text_context_budget": strict_text_budget().model_dump(mode="json")}
                   if strict else {}),
            }
            turn.transport_status = "prepared"
            return turn, scope_entity_id, context_payload, intent_snapshot, input_versions

        async with factory() as session:
            await scope(session)
            turn, entity_id, context, intent, versions = await make_turn(
                session,
                request_key="transport:completed",
            )
            await session.commit()
            await scope(session)
            invocation = await InvocationService(session).prepare(
                project_id=project.id,
                turn_id=turn.id,
                invocation_key="text:primary:1",
                step_key="text:primary",
                attempt=1,
                model_resolution=dict(turn.model_resolution),
                request_snapshot={"prompt": "frozen"},
                output_schema=Suggestion.model_json_schema(mode="validation"),
                intent_version="intent-v1",
            )
            await session.commit()
            await scope(session)
            assert await InvocationService(session).start(
                project_id=project.id,
                invocation_id=invocation.id,
            )
            await session.commit()
            await scope(session)
            completed = await InvocationService(session).complete(
                project_id=project.id,
                invocation_id=invocation.id,
                output=Suggestion(text="Recovered"),
                token_usage={"total_tokens": 9},
            )
            completed.response_summary = {
                "request_id": "persisted-call",
                "litellm_model_name": "upstream/director-v1",
                "output_text_hash": completed.output_hash,
            }
            await session.commit()

            never = NeverTextModel()
            await scope(session)
            restored = await DirectorTextRuntimeAdapter(
                session,
                registry=ModelRegistry(),
                text_model=never,
            ).generate_structured(
                project=project,
                actor=actor,
                scope_type="shot",
                scope_entity_id=entity_id,
                request_key="transport:completed",
                slot=ModelSlot.PLANNING_STORYBOARD,
                task_name="recovery_test",
                system_instruction="Return the bounded result.",
                input_versions=versions,
                intent_snapshot=intent,
                context_payload=context,
                output_type=Suggestion,
            )
            assert restored.value.text == "Recovered"
            assert restored.evidence.actual_model == "upstream/director-v1"
            assert never.calls == 0
            assert never.preflights == 0
            if strict:
                assert restored.turn.model_resolution["text_context_budget"] == (
                    strict_text_budget().model_dump(mode="json")
                )

            await scope(session)
            uncertain_turn, entity_id, context, intent, versions = await make_turn(
                session,
                request_key="transport:uncertain",
            )
            await session.commit()
            await scope(session)
            uncertain = await InvocationService(session).prepare(
                project_id=project.id,
                turn_id=uncertain_turn.id,
                invocation_key="text:primary:1",
                step_key="text:primary",
                attempt=1,
                model_resolution=dict(uncertain_turn.model_resolution),
                request_snapshot={"prompt": "uncertain"},
                output_schema=Suggestion.model_json_schema(mode="validation"),
                intent_version="intent-v1",
            )
            await session.commit()
            await scope(session)
            assert await InvocationService(session).start(
                project_id=project.id,
                invocation_id=uncertain.id,
            )
            await session.commit()

            await scope(session)
            with pytest.raises(ValidationAppError) as raised:
                await DirectorTextRuntimeAdapter(
                    session,
                    registry=ModelRegistry(),
                    text_model=never,
                ).generate_structured(
                    project=project,
                    actor=actor,
                    scope_type="shot",
                    scope_entity_id=entity_id,
                    request_key="transport:uncertain",
                    slot=ModelSlot.PLANNING_STORYBOARD,
                    task_name="recovery_test",
                    system_instruction="Return the bounded result.",
                    input_versions=versions,
                    intent_snapshot=intent,
                    context_payload=context,
                    output_type=Suggestion,
                )
            assert raised.value.details["code"] == "DIRECTOR_TEXT_CALL_UNKNOWN"
            assert never.calls == 0
            assert never.preflights == 0
            await scope(session)
            saved_uncertain = await InvocationService(session).get(
                project_id=project.id,
                invocation_id=uncertain.id,
            )
            saved_turn = await DirectorTurnService(session).get(
                project_id=project.id,
                turn_id=uncertain_turn.id,
            )
            assert saved_uncertain.status == "unknown_submission"
            assert saved_turn.status == "failed"
            assert saved_turn.transport_status == "unknown_submission"
    finally:
        await app_engine.dispose()
        await engine.dispose()
        await _drop_database(dbname)


@pytest.mark.asyncio
async def test_strict_preflight_and_generation_release_transactions_then_restore_real_rls(
    monkeypatch,
):
    dbname = f"dramaforge_context_scope_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    app_engine = create_async_engine(
        _async_url(dbname), connect_args={"server_settings": {"role": "dramaforge_app"}},
    )
    try:
        _alembic(dbname)
        admin = async_sessionmaker(engine, expire_on_commit=False)
        factory = async_sessionmaker(app_engine, expire_on_commit=False)
        budget = strict_text_budget()
        async with admin() as session:
            project, _binding, actor = await _seed(session)
            other, _other_binding, other_actor = await _seed(session)
            turn = DirectorTurn(
                project_id=project.id, workspace_id=project.workspace_id, actor_id=actor.id,
                scope_type="shot", scope_entity_id=uuid4(), request_key="strict-context-scope",
                context_hash="a" * 64, status="thinking", transport_status="prepared",
                intent_snapshot={"request": "bounded"},
                model_resolution={
                    "slot": str(ModelSlot.PLANNING_STORYBOARD), "model_id": "test/director",
                    "text_context_budget": budget.model_dump(mode="json"),
                },
            )
            foreign_turn = DirectorTurn(
                project_id=other.id, workspace_id=other.workspace_id, actor_id=other_actor.id,
                scope_type="shot", scope_entity_id=uuid4(), request_key="foreign-context-scope",
                context_hash="b" * 64, status="thinking",
            )
            session.add_all([turn, foreign_turn])
            await session.commit()

        async def scope(session):
            await set_rls_context(
                session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
            )

        async def assert_actual_scope(session):
            identity = (await session.execute(text(
                "SELECT current_user, current_setting('app.current_user_id', true), "
                "current_setting('app.current_workspace_id', true), "
                "current_setting('app.current_project_id', true)"
            ))).one()
            assert tuple(identity) == (
                "dramaforge_app", str(actor.id), str(project.workspace_id), str(project.id),
            )
            assert await session.scalar(select(Project.id).where(
                Project.id == project.id,
            )) == project.id
            assert await session.scalar(select(Project.id).where(Project.id == other.id)) is None
            assert await session.scalar(select(DirectorTurn.id).where(
                DirectorTurn.id == turn.id,
            )) == turn.id
            assert await session.scalar(select(DirectorTurn.id).where(
                DirectorTurn.id == foreign_turn.id,
            )) is None

        async with factory() as session:
            await scope(session)
            current = await session.get(DirectorTurn, turn.id)
            assert current is not None
            counted = []
            generated = []
            journal_events = []
            prepare = InvocationService.prepare
            complete = InvocationService.complete

            async def checked_prepare(journal, **kwargs):
                assert len(counted) == 1 and not generated
                await assert_actual_scope(journal._session)
                assert kwargs["request_snapshot"]["context_budget"]["counting_mode"] == "exact"
                journal_events.append("prepare")
                return await prepare(journal, **kwargs)

            async def checked_complete(journal, **kwargs):
                assert len(generated) == 1
                await assert_actual_scope(journal._session)
                journal_events.append("complete")
                return await complete(journal, **kwargs)

            monkeypatch.setattr(InvocationService, "prepare", checked_prepare)
            monkeypatch.setattr(InvocationService, "complete", checked_complete)

            class StrictTextModel:
                async def preflight_context(self, *, request, model_id):
                    assert not session.in_transaction()
                    counted.append(request)
                    # The admission's Project share lock is genuinely released,
                    # not merely hidden behind an AsyncSession bookkeeping flag.
                    async with admin() as observer:
                        assert await observer.scalar(select(Project.id).where(
                            Project.id == project.id,
                        ).with_for_update(nowait=True)) == project.id
                        assert await observer.scalar(select(func.count(DirectorInvocation.id))) == 0
                    assert not session.in_transaction()
                    return TextContextBudgetReceipt(
                        counting_mode="exact", contract_hash=budget.fingerprint(),
                        request_hash=text_request_hash(model_id, request.model_dump(mode="json")),
                        input_tokens=200, reserved_output_tokens=budget.reserved_output_tokens,
                        context_window_tokens=budget.context_window_tokens,
                        counter_version=budget.counter_version, proof="synthetic-pg-proof",
                    )

                async def generate(self, *, request, model_id, context):
                    assert not session.in_transaction()
                    assert request is counted[0]
                    assert request.context_budget_receipt.proof == "synthetic-pg-proof"
                    assert (context.user_id, context.workspace_id, context.project_id) == (
                        str(actor.id), str(project.workspace_id), str(project.id),
                    )
                    async with factory() as observer:
                        await scope(observer)
                        saved = (await observer.scalars(select(DirectorInvocation))).one()
                        assert saved.status == "submission_started" and saved.turn_id == turn.id
                        assert context.operation_id == f"director-invocation:{saved.id}"
                    generated.append(request)
                    assert not session.in_transaction()
                    return ProviderCreateResult(
                        status=GenerationStatus.SUCCEEDED,
                        provider_metadata={"text": '{"text":"PG structured result"}'},
                    )

            model = StrictTextModel()
            request = TextGenerateRequest(
                messages=[TextMessage(role="user", content="Return the bounded suggestion")],
                max_tokens=budget.reserved_output_tokens,
                response_format={"type": "json_schema", "json_schema": {
                    "name": "suggestion", "strict": True, "schema": Suggestion.model_json_schema(),
                }},
            )
            result = await DirectorTextRuntimeAdapter(
                session, registry=ModelRegistry(), text_model=model,
            )._dispatch(
                request=request, project=project, actor=actor, turn=current,
                slot=ModelSlot.PLANNING_STORYBOARD, model_id="test/director", text_model=model,
                purpose="primary", output_type=Suggestion,
            )
            assert result.status == GenerationStatus.SUCCEEDED
            assert len(counted) == len(generated) == 1
            assert journal_events == ["prepare", "complete"]
            await assert_actual_scope(session)
            saved = (await session.scalars(select(DirectorInvocation))).one()
            assert saved.status == "completed" and saved.validated_output == {
                "text": "PG structured result",
            }
            assert saved.model_resolution["text_context_budget"] == budget.model_dump(mode="json")
            assert saved.request_snapshot["context_budget"]["input_tokens"] == 200
            assert "proof" not in saved.request_snapshot["context_budget"]
        async with factory() as session:
            await set_rls_context(
                session, user_id=other_actor.id, workspace_id=other.workspace_id,
                project_id=other.id,
            )
            assert await session.scalar(select(DirectorInvocation)) is None
    finally:
        await app_engine.dispose()
        await engine.dispose()
        await _drop_database(dbname)
