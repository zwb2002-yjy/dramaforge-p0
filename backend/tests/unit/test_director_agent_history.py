"""Real DB history selection preserves complete turns and makes omissions explicit."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from app.contracts.agent import AgentMessage
from app.director.agent_budget import (
    estimated_input_limit,
    frozen_input_limit,
    planned_context_bytes,
)
from app.director.agent_context import fit_agent_context
from app.director.agent_contracts import AgentThreadCreate
from app.director.agent_history import (
    AgentHistoryInvalid,
    HistorySearchInput,
    frozen_history_scan,
    history_scan_groups,
    load_agent_history,
)
from app.director.agent_sources import AgentSourceBasis
from app.director.assistant_models import DirectorMessage
from app.director.interjections import DirectorInterjectionBody, consume_interjections
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.text_binding import TextContextContract
from sqlalchemy import select
from tests.unit.test_director_agent_service import AgentWorld
from tests.unit.test_director_agent_service import agent_world as agent_world

AT = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)


def test_history_scan_is_budgeted_and_replay_uses_the_frozen_window():
    model = TextContextContract(context_window_tokens=16_384, reserved_output_tokens=4096)
    assert history_scan_groups(4096, model) == 1
    assert history_scan_groups(64000, model) == 9
    assert history_scan_groups(128000, TextContextContract()) == 20
    assert frozen_history_scan({"history_selection": {"max_turn_groups": 9}}) == 9
    assert frozen_history_scan({}) == 4


def test_declared_model_window_controls_default_budget():
    small = TextContextContract(context_window_tokens=8192)
    wide = TextContextContract(context_window_tokens=131_072, max_input_tokens=100_000)
    assert estimated_input_limit(small) == 3306
    assert planned_context_bytes(64_000, estimated_input_limit(small)) == 9918
    assert planned_context_bytes(64_000, estimated_input_limit(wide)) == 249_678
    assert planned_context_bytes(128_000, estimated_input_limit(wide)) == 128_000
    assert planned_context_bytes(64_000, estimated_input_limit(TextContextContract())) == 64_000
    assert planned_context_bytes(64_000, 900_000) == 512_000
    assert frozen_input_limit({"context_input_limit": 3306}) == 3306
    assert frozen_input_limit({}) is None


async def _turn(
    world: AgentWorld,
    thread_id: UUID,
    number: int,
    *,
    status: str = "completed",
    kind: str = "agent",
    content: str = "",
    complete: bool = True,
    extra_assistant: bool = False,
) -> UUID:
    identity = UUID(int=1000 + number)
    async with world.factory() as session:
        session.add(
            DirectorTurn(
                id=identity,
                project_id=world.service.project_id,
                workspace_id=world.service.workspace_id,
                actor_id=world.service.actor_id,
                thread_id=thread_id,
                turn_kind=kind,
                scope_type="project",
                scope_entity_id=world.service.project_id,
                request_key=f"history-{number}",
                context_hash="a" * 64,
                status=status,
                created_at=AT,
            )
        )
        await session.flush()
        for ordinal, role in enumerate(["user", *(["assistant"] if complete else [])]):
            session.add(
                DirectorMessage(
                    project_id=world.service.project_id,
                    thread_id=thread_id,
                    turn_id=identity,
                    ordinal=ordinal,
                    role=role,
                    content=content or f"{role}-{number}",
                    # Deliberately disagree with ordinal: order must not come from timestamps.
                    created_at=AT + timedelta(seconds=1 - ordinal),
                )
            )
        if extra_assistant:
            session.add(
                DirectorMessage(
                    project_id=world.service.project_id,
                    thread_id=thread_id,
                    turn_id=identity,
                    ordinal=2,
                    role="assistant",
                    content=f"extra-{number}",
                    created_at=AT,
                )
            )
        await session.commit()
    return identity


async def test_selects_latest_complete_turn_groups_with_stable_ties_and_ordinals(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    ids = [
        await _turn(world, thread.id, number, extra_assistant=number == 4) for number in range(6)
    ]
    for number, status in enumerate(("failed", "cancelled", "thinking", "stale"), start=90):
        await _turn(world, thread.id, number, status=status)
    await _turn(world, thread.id, 94, kind="workflow")
    await _turn(world, thread.id, 95, complete=False)
    async with world.factory() as session:
        first = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id, max_turn_groups=2
        )
        second = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id, max_turn_groups=2
        )
    assert first.selected_turn_ids == tuple(ids[-2:])
    assert first.total_completed_groups == 6 and first.window_omitted_groups == 4
    assert [message.content for message in first.messages] == [
        "user-4",
        "assistant-4",
        "extra-4",
        "user-5",
        "assistant-5",
    ]
    assert first.audit["excluded_incomplete_turns"] == 1
    assert first.source_range_hash == second.source_range_hash
    assert first.history_notice is not None
    notice = json.loads(first.history_notice.content)["history_window"]
    assert notice["omitted_completed_groups"] == 4
    assert notice["excluded_incomplete_turns"] == 1
    assert "assistant-4" not in json.dumps(first.audit)


async def test_query_window_omissions_are_separate_from_byte_budget_omissions(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    for number in range(6):
        await _turn(world, thread.id, number, content="complete historical evidence; " * 300)
    async with world.factory() as session:
        history = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id, max_turn_groups=2
        )
    assert history.history_notice is not None
    current = AgentMessage(role="user", content="Only current scope is authoritative.")
    projection = fit_agent_context(
        messages=[
            AgentMessage(role="system", content="Safety and frozen scope"),
            history.history_notice,
            *history.messages,
            current,
        ],
        tools=[],
        max_bytes=4096,
    )
    assert history.window_omitted_groups == 4
    assert projection.omitted_history_groups == 2
    assert projection.messages[-1] == current
    assert (
        json.loads(projection.messages[1].content)["history_window"]["omitted_completed_groups"]
        == 4
    )


async def test_older_ranges_keep_versions_and_exclude_private_source_turns(agent_world) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    old = await _turn(world, thread.id, 1, content="早先明确要求：保留暖色，不能用冷蓝灯。")
    protected = await _turn(world, thread.id, 2, content="仅本轮许可的内容")
    await _turn(world, thread.id, 3)
    async with world.factory() as session:
        row = await session.get(DirectorTurn, protected)
        assert row is not None
        row.intent_snapshot = {"vision": {"parts": [{"private": True}]}}
        await session.commit()
        wider = await load_agent_history(
            session,
            project_id=world.service.project_id,
            thread_id=thread.id,
            max_turn_groups=1,
            offset_groups=1,
        )
    assert wider.selected_turn_ids == (old,)
    assert wider.audit["excluded_protected_turns"] == 1
    assert wider.window_omitted_groups == 1
    assert len(wider.source_range_hash) == 64
    assert "保留暖色" in wider.messages[0].content


async def test_legacy_messages_are_explicit_advisory_not_invented_completed_turns(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    texts = [
        "orphan legacy assistant",
        "legacy question " * 200,
        "legacy answer; keep final marker",
    ]
    async with world.factory() as session:
        for index, content in enumerate(texts):
            session.add(
                DirectorMessage(
                    id=UUID(int=2000 + index),
                    project_id=world.service.project_id,
                    thread_id=thread.id,
                    role="user" if index == 1 else "assistant",
                    content=content,
                    created_at=AT,
                )
            )
        await session.commit()
        excluded = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id
        )
        included = await load_agent_history(
            session,
            project_id=world.service.project_id,
            thread_id=thread.id,
            legacy_message_limit=2,
        )
    assert excluded.messages == included.messages == ()
    assert excluded.total_completed_groups == included.total_completed_groups == 0
    assert excluded.window_omitted_groups == included.window_omitted_groups == 0
    assert excluded.legacy_advisory is None and excluded.legacy_omitted_messages == 3
    assert included.legacy_message_count == 2 and included.legacy_omitted_messages == 1
    assert included.legacy_advisory is not None
    data = json.loads(included.legacy_advisory.content)["legacy_history_advisory"]
    assert data["complete_turns"] is False
    assert [row["content"] for row in data["messages"]] == texts[-2:]
    assert excluded.source_range_hash != included.source_range_hash


async def test_scope_is_rechecked_and_other_threads_are_not_included(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    project_thread = await world.service.open_thread(AgentThreadCreate())
    shot_thread = await world.service.open_thread(
        AgentThreadCreate(scope_type="shot", scope_entity_id=world.shot_id)
    )
    await _turn(world, project_thread.id, 1)
    await _turn(world, shot_thread.id, 2)
    async with world.factory() as session:
        history = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=project_thread.id
        )
        assert [message.content for message in history.messages] == ["user-1", "assistant-1"]
        for project_id, thread_id in (
            (world.other_project_id, project_thread.id),
            (world.service.project_id, uuid4()),
        ):
            with pytest.raises(NotFoundError):
                await load_agent_history(session, project_id=project_id, thread_id=thread_id)


async def test_source_hash_covers_selected_revision_and_content(agent_world: AgentWorld) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    identity = await _turn(world, thread.id, 1)
    async with world.factory() as session:
        before = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id
        )
        turn = await session.get(DirectorTurn, identity)
        assert turn is not None
        turn.revision += 1
        await session.commit()
        changed = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id
        )
        message = await session.scalar(
            select(DirectorMessage).where(
                DirectorMessage.turn_id == identity,
                DirectorMessage.ordinal == 1,
            )
        )
        assert message is not None
        message.content = "A corrected stored answer"
        await session.commit()
        corrected = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id
        )
    assert changed.source_range_hash != before.source_range_hash
    assert corrected.source_range_hash != changed.source_range_hash


@pytest.mark.parametrize("invalid", ["gap", "role", "blank"])
async def test_malformed_completed_transcript_is_not_silently_repaired(
    agent_world: AgentWorld,
    invalid: str,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    identity = await _turn(world, thread.id, 1)
    async with world.factory() as session:
        session.add(
            DirectorMessage(
                project_id=world.service.project_id,
                thread_id=thread.id,
                turn_id=identity,
                ordinal=3 if invalid == "gap" else 2,
                role="user" if invalid == "role" else "assistant",
                content=" " if invalid == "blank" else "extra",
            )
        )
        await session.commit()
        with pytest.raises(AgentHistoryInvalid):
            await load_agent_history(
                session, project_id=world.service.project_id, thread_id=thread.id
            )


@pytest.mark.parametrize("limit", [-1, 21, True])
async def test_history_window_bound_is_validated(agent_world: AgentWorld, limit) -> None:
    async with agent_world.factory() as session:
        with pytest.raises(AgentHistoryInvalid):
            await load_agent_history(
                session,
                project_id=agent_world.service.project_id,
                thread_id=uuid4(),
                max_turn_groups=limit,
            )


async def test_history_search_keeps_only_authorized_completed_messages(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    needle = "石桥拱洞"
    ancient = await _turn(world, thread.id, 1, content=f"偏好{needle}，保留原样。")
    private = await _turn(world, thread.id, 2, content=f"{needle} 不可披露")
    failed = await _turn(world, thread.id, 3, content=needle, status="failed")
    foreign = await _turn(world, thread.id, 4, content=needle)
    incomplete = await _turn(world, thread.id, 5, content=needle, complete=False)
    async with world.factory() as session:
        for key in (ancient, private, failed, foreign, incomplete):
            turn = await session.get(DirectorTurn, key)
            turn.response_summary = {"source_basis": AgentSourceBasis().model_dump(mode="json")}
        # Search under an unrelated actor ID must return no project transcript.
        forgotten = await session.scalar(select(DirectorMessage.id).where(
            DirectorMessage.turn_id == ancient, DirectorMessage.ordinal == 1,
        ))
        assert forgotten is not None
        await session.commit()

        async def permit_basis(_basis):
            pass

        async def check_record(turn, _basis):
            if turn.id == private:
                raise ValidationAppError("Source was withdrawn")

        search = dict(
            project_id=world.service.project_id, thread_id=thread.id, model_visible=True,
            source_check=permit_basis, record_check=check_record,
            search=HistorySearchInput(query=needle), suppressed_messages=frozenset({forgotten}),
        )
        other_actor = await load_agent_history(session, **search, search_actor_id=uuid4())
        result = await load_agent_history(session, **search, search_actor_id=world.service.actor_id)
    assert other_actor.search_hits == ()
    assert {hit.turn_id for hit in result.search_hits} == {ancient, foreign}
    approved = [hit for hit in result.search_hits if hit.turn_id == ancient]
    assert len(approved) == 1 and approved[0].role == "user"
    assert approved[0].excerpt == f"偏好{needle}，保留原样。"
    # A hit says when it happened; a search load names no history range of its own.
    assert approved[0].at == AT.isoformat()
    assert result.time_range is None
    async with world.factory() as session:
        plain = await load_agent_history(
            session, **{key: value for key, value in search.items() if key != "search"},
        )
    # A prompt load names when its retained history started and ended.
    assert plain.time_range == (AT.isoformat(), AT.isoformat())


async def test_interjections_are_durable_and_checkpoint_sequence_controls_replay(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    turn_id = await _turn(world, thread.id, 301, status="thinking", complete=False)
    body = DirectorInterjectionBody(
        thread_id=thread.id, request_key="steer-first", content="先检索灯会史料",
    )
    first = await world.service.interject(turn_id, body)
    assert (await world.service.interject(turn_id, body)).message_id == first.message_id

    with pytest.raises(ConflictError):
        await world.service.interject(turn_id, body.model_copy(update={"content": "更改要求"}))
    with pytest.raises(NotFoundError):
        await world.service.interject(turn_id, body.model_copy(update={"thread_id": UUID(int=9)}))
    turn_page = await world.service.read_thread(thread.id)
    assert turn_page["messages"][-1]["interjection_status"] == "pending"

    async with world.factory.begin() as session:
        turn = await session.get(DirectorTurn, turn_id)
        assert turn is not None
        after, additions = await consume_interjections(session, turn, after=0, close_if_empty=False)
        assert after == 1 and [m.content for m in additions] == ["先检索灯会史料"]
    async with world.factory.begin() as session:
        turn = await session.get(DirectorTurn, turn_id)
        assert turn is not None
        assert await consume_interjections(session, turn, after=0, close_if_empty=False) == (
            after, additions,
        )
        assert await consume_interjections(session, turn, after=after, close_if_empty=True) == (
            after, [],
        )
    assert (await world.service.interject(turn_id, body)).consumed
    with pytest.raises(ConflictError) as closed:
        await world.service.interject(turn_id, body.model_copy(update={"request_key": "late"}))
    assert closed.value.details["code"] == "DIRECTOR_INTERJECTION_CLOSED"

    async with world.factory.begin() as session:
        turn = await session.get(DirectorTurn, turn_id)
        assert turn is not None
        turn.status = "completed"
        session.add(DirectorMessage(
            project_id=world.service.project_id, thread_id=thread.id, turn_id=turn_id,
            ordinal=1, role="assistant", content="找到史料",
        ))
    async with world.factory() as session:
        history = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id,
        )
    assert [message.content for message in history.messages] == [
        "user-301", "先检索灯会史料", "找到史料",
    ]


async def test_history_request_cache_reuses_thread_counts_and_boundaries(
    agent_world: AgentWorld,
) -> None:
    from sqlalchemy import event

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    for number in range(1, 6):
        await _turn(world, thread.id, number)

    async def measure(shared: bool) -> int:
        async with world.factory() as session:
            statements: list[str] = []
            engine = session.bind.sync_engine

            def record(_conn, _cursor, statement, _parameters, _context, _executemany):
                statements.append(statement)

            event.listen(engine, "before_cursor_execute", record)
            try:
                cache: dict[str, object] | None = {} if shared else None
                for offset in range(3):
                    await load_agent_history(
                        session,
                        project_id=world.service.project_id,
                        thread_id=thread.id,
                        max_turn_groups=1,
                        offset_groups=offset,
                        model_visible=True,
                        history_cache=cache,
                    )
            finally:
                event.remove(engine, "before_cursor_execute", record)
            return sum(
                1 for sql in statements if sql.lstrip().upper().startswith("SELECT")
            )

    assert await measure(shared=True) < await measure(shared=False)


async def test_interrupted_turns_are_status_advisories_excluding_unfinished_content(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    failed = await _turn(world, thread.id, 303, status="failed", content="untrusted draft")
    cancelled = await _turn(world, thread.id, 304, status="cancelled", complete=False)
    async with world.factory.begin() as session:
        failure = await session.get(DirectorTurn, failed)
        assert failure is not None
        failure.wait_reason = "insufficient_balance"
    page = await world.service.read_thread(thread.id)
    hints = {message["turn_id"]: message["advisory"]
             for message in page["messages"] if message["advisory"]}
    assert hints[failed].reason == "insufficient_balance"
    assert hints[cancelled].status == "cancelled"
    async with world.factory() as session:
        history = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=thread.id,
            model_visible=True, search_actor_id=world.service.actor_id,
        )
    assert not history.messages and not history.selected_turn_ids
    assert history.history_notice is not None
    assert "untrusted draft" not in history.history_notice.content
    advisory = json.loads(history.history_notice.content)["interrupted_turns_advisory"]
    assert advisory == [
        {"turn_id": str(cancelled), "status": "cancelled", "reason": None},
        {"turn_id": str(failed), "status": "failed", "reason": "insufficient_balance"},
    ]
