"""Synthetic Director continuations through the read executor and durable receipt journal."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.assets.public_asset_models import ProjectPublicAssetLink
from app.assets.public_assets import (
    ProjectPublicAssetLinkService,
    PublicAssetService,
    PublicDisplay,
)
from app.assets.source_permissions import SourcePermissions
from app.assets.source_use import SourceUseService
from app.contracts.agent import AgentMessage, AgentToolCall
from app.director.agent_audit import AgentToolAudit, result_fingerprint
from app.director.agent_history import load_agent_history
from app.director.agent_paging import digest, encoded
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.agent_source_basis import MaterialRead
from app.director.agent_sources import (
    AgentSourceBasis,
    freeze_media_context_sources,
    merge_source_bases,
    require_source_basis,
)
from app.director.agent_tools import ToolExecutor, _Definition
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.film_materials import require_film_materials_page, require_material_reads
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from sqlalchemy import select
from test_director_agent_tools import World, _thread
from test_director_agent_tools import world as world

from fixtures.public_asset_seed import _seed_asset

MATERIALS = "film_materials_list"
HISTORY = "director_history_read"
AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
async def planning(world: World) -> World:
    ctx = world.context.model_copy(update={"goal_planning": True, "typed_result_limits": True})
    async with world.factory() as session:
        await _thread(world, session)
        session.add(DirectorTurn(
            id=ctx.turn_id, project_id=ctx.project_id, workspace_id=ctx.workspace_id,
            actor_id=ctx.actor_id, thread_id=ctx.thread_id, scope_type="project",
            scope_entity_id=ctx.project_id, turn_kind="agent", status="thinking",
            request_key="read-pages", context_hash="1" * 64,
        ))
        await session.commit()
    return replace(world, context=ctx)


async def _read(w, arguments, *, name=MATERIALS, context=None, call_id="page"):
    return await w.executor.execute(
        name=name, arguments=arguments, context=context or w.context, call_id=call_id,
    )


async def _journal(w, arguments, step, name=MATERIALS):
    ctx = w.context
    spec = next(item for item in w.executor.registry.specs(ctx) if item.name == name)
    call = AgentToolCall(name=name, call_id=f"page-{step}-" + '桥"\\' * 60, arguments=arguments)
    keys = {"project_id": ctx.project_id, "turn_id": ctx.turn_id}
    async with w.factory() as session:
        admission = await AgentToolAudit(session).prepare(**keys, call=call, step=step, spec=spec)
        assert admission.should_execute
        await session.commit()
    w.statements.clear()
    result = await _read(w, arguments, name=name, call_id=call.call_id)
    assert not any(sql.lstrip().startswith(("INSERT", "UPDATE", "DELETE")) for sql in w.statements)
    assert result.ok and not result.truncated, result.error
    async with w.factory() as session:
        receipt = await AgentToolAudit(session).complete(
            **keys, call_id=call.call_id, result=result.model_dump(mode="json"),
            latency_ms=86_400_000,
        )
        await session.commit()
    assert receipt["ok"] and receipt["data"] == result.data and not receipt["truncated"]
    assert receipt["result_hash"] == result_fingerprint(receipt)
    assert len(encoded(receipt)) <= spec.max_result_bytes
    wire = AgentMessage(
        role="tool", tool_call_id=call.call_id, content=json.dumps(receipt, ensure_ascii=False),
    )
    async with w.factory() as session:
        repeat = await AgentToolAudit(session).prepare(**keys, call=call, step=step, spec=spec)
        assert not repeat.should_execute and repeat.result == json.loads(wire.content)
    return receipt["data"]


async def _private(w, count, *, no_creation=(), no_export=(), no_ai=(), name="私有"):
    async with w.factory() as session:
        owner = await session.get(User, w.context.actor_id)
        project = await session.get(Project, w.context.project_id)
        service = SourceUseService(session, actor=owner, project=project)
        for number in range(1, count + 1):
            version, artifact = await _seed_asset(
                session, project=project, owner=owner, seed_lineage=False,
            )
            ref = await session.scalar(select(AssetVersionReference).where(
                AssetVersionReference.asset_version_id == version.id,
            ))
            ref.id = UUID(int=number)
            asset = await session.get(Asset, version.asset_id)
            asset.allow_ai = number not in no_ai
            asset.name = f"{name}{number}"
            permissions = (("creation", no_creation), ("export", no_export))
            uses = [purpose for purpose, blocked in permissions if number not in blocked]
            await service.declare(
                artifact_id=artifact.id, allowed_uses=uses,
                statement="Synthetic private grant", request_key=f"private-{number}",
            )
        await session.commit()


async def _public(w):
    # Use actual publication and link services. Source-project identities stay off the wire.
    async with w.factory() as session:
        owner = await session.get(User, w.context.actor_id)
        project = await session.get(Project, w.other_project_id)
        service = SourceUseService(session, actor=owner, project=project)
        publications = PublicAssetService(session, actor=owner)
        versions = []
        artifacts = []
        for number in range(1, 8):
            version, artifact = await _seed_asset(session, project=project, owner=owner)
            asset = await session.get(Asset, version.asset_id)
            asset.name = f"公开素材{number}"
            versions.append(version)
            artifacts.append(artifact)
            uses = ["library_reference"]
            if number != 5:
                uses.append("creation")
            if number != 3:
                uses.append("export")
            await service.declare(
                artifact_id=artifact.id, allowed_uses=uses,
                statement="Synthetic public grant", request_key=f"public-{number}",
            )
        for index in (1, 2, 4):
            session.add(AssetVersionReference(
                project_id=project.id, asset_version_id=versions[-1].id,
                artifact_id=artifacts[index - 1].id, reference_role="primary", sort_order=index,
            ))
        await session.flush()
        cards = [await publications.publish(
            version.id, display=PublicDisplay(f"公开{index}", "", []),
        ) for index, version in enumerate(versions, 1)]
        await select_access_scope(
            session, user_id=owner.id, workspace_id=w.context.workspace_id,
            project_id=w.context.project_id,
        )
        links = ProjectPublicAssetLinkService(session, actor=owner, project_id=w.context.project_id)
        expected = []
        for number, card in enumerate(cards, 1):
            link, _ = await links.create(
                publication_id=card.id, local_label=f"关联{number}", request_key=f"link-{number}",
            )
            stored = await session.get(ProjectPublicAssetLink, link.id)
            stored.created_at = AT + timedelta(seconds=number)
            if number == 6:
                await SourcePermissions(session, owner).put("public_asset", card.id, allow_ai=False)
            if number not in {3, 5, 6}:
                expected.extend({
                    "kind": "public_material", "publication_id": str(card.id),
                    "publication_item_id": str(item.id), "public_asset_link_id": str(link.id),
                } for item in card.items)
        assert len(cards[-1].items) == 4
        await session.commit()
        return expected, cards[2], cards[-1], artifacts[0].id


async def test_all_permitted_sources_reach_the_plan_across_both_catalogs(planning):
    w = planning
    await _private(w, 10, no_creation={2}, no_export={5}, no_ai={8})
    public, denied, last, artifact_id = await _public(w)
    pages, rows = [], []
    args = {"limit": 3}
    for step in range(1, 10):
        data = await _journal(w, args, step)
        assert data["start"] == len(rows) and 0 < len(data["items"]) <= 3
        rows.extend(data["items"])
        pages.append(data)
        assert data["end"] == len(rows) and data["total"] == 7 + len(public)
        assert data["revision"] == pages[0]["revision"]
        assert data["has_more"] == (len(rows) < data["total"]) == bool(data["next_cursor"])
        if not data["has_more"]:
            break
        args = {**args, "cursor": data["next_cursor"]}
    assert pages[-1]["next_cursor"] is None
    assert [UUID(row["source"]["asset_version_reference_id"]).int for row in rows[:7]] == [
        1, 3, 4, 6, 7, 9, 10,
    ]
    assert [row["source"] for row in rows[7:]] == public
    assert len({digest(row["source"]) for row in rows}) == len(rows)
    assert rows[-1]["source"]["publication_item_id"] == str(last.items[3].id)
    assert rows[-1]["name"] == "关联7" and rows[4]["name"] == "私有7"
    assert len(pages[-1]["items"]) == 2 and pages[-1]["items"][0]["source"] == public[-2]
    assert all(value not in json.dumps(pages, ensure_ascii=False) for value in (
        str(w.other_project_id), str(denied.id), str(artifact_id), "object_key", "preview_url",
        "关联3", "关联5", "关联6", "私有2", "私有5", "私有8",
    ))
    chosen = [rows[4]["source"], rows[6]["source"], rows[-1]["source"]]
    draft = DeliveryPlanProposalInput.model_validate({"complete_film": {
        "title": "灯会", "episodes": [{
            "episode_number": 1, "title": "灯影", "story_markdown": "河畔灯火。",
            "clips": [{"source": source, "duration_seconds": 2} for source in chosen],
        }],
    }})
    assert draft.max_provider_calls == 0
    assert [clip.source.model_dump(mode="json", exclude_none=True)
            for clip in draft.complete_film.episodes[0].clips] == chosen
    async with w.factory() as session:
        owner = await session.get(User, w.context.actor_id)
        source = await session.get(Project, w.other_project_id)
        await SourceUseService(session, actor=owner, project=source).declare(
            artifact_id=artifact_id, allowed_uses=["creation", "library_reference"],
            expected_version=2, request_key="remove-export", statement="Withdraw export",
        )
        await session.commit()
    stale = await _read(w, args)
    assert stale.data is None and stale.error.code == "ContextStale"
    refreshed = await _read(w, {"limit": 50})
    assert refreshed.ok and refreshed.data["total"] == len(rows) - 2
    assert public[0] not in [row["source"] for row in refreshed.data["items"]]
    before_detach = await _read(w, {"limit": 1})
    async with w.factory() as session:
        owner = await session.get(User, w.context.actor_id)
        links = ProjectPublicAssetLinkService(session, actor=owner, project_id=w.context.project_id)
        await links.patch(
            UUID(public[-1]["public_asset_link_id"]), expected_version=1, attached=False,
            local_label=None,
        )
        await session.commit()
    detached = await _read(w, {"limit": 1, "cursor": before_detach.data["next_cursor"]})
    assert detached.data is None and detached.error.code == "ContextStale"
    current = await _read(w, {"limit": 50})
    assert current.ok and str(last.id) not in current.model_dump_json()
    async with w.factory() as session:
        project = await session.get(Project, w.context.project_id)
        with pytest.raises(ValidationAppError, match="重新读取"):
            await require_film_materials_page(
                session, project=project, actor_id=w.context.actor_id, data=pages[-1],
            )


async def test_default_first_page_and_continuation_are_query_and_scope_bound(planning):
    w = planning
    await _private(w, 7)
    first = await _read(w, {})
    assert first.ok and first.data["end"] == 6 and first.data["has_more"]
    cursor = first.data["next_cursor"]
    assert (await _read(w, {})).data == first.data
    second = await _read(w, {"cursor": cursor})
    assert [entry["name"] for entry in second.data["items"]] == ["私有7"]
    assert second.data["start"] == 6 and second.data["end"] == 7
    assert not second.data["has_more"] and second.data["next_cursor"] is None
    for update in (
        {"thread_id": uuid4()}, {"turn_id": uuid4()}, {"goal_revision": True},
        {"project_id": w.other_project_id, "scope_entity_id": w.other_project_id},
        {"actor_id": uuid4()}, {"workspace_id": uuid4()}, {"scope_entity_id": uuid4()},
        {"goal_planning": False}, {"scope_type": "story"},
    ):
        denied = await _read(w, {"cursor": cursor}, context=w.context.model_copy(update=update))
        assert not denied.ok and denied.data is None and "私有7" not in denied.model_dump_json()
    for args in (
        {"limit": 7, "cursor": cursor}, {"cursor": cursor.replace(":6:0", ":1:0")},
        {"cursor": cursor[:-1] + "1"},
    ):
        denied = await _read(w, args)
        assert denied.error.code == "ContextStale" and not denied.data
        assert denied.error.retry_class == "refresh_context"


@pytest.mark.parametrize("change", ["new_content", "replace_grant", "revoke", "ai_disabled"])
async def test_changed_private_facts_forbid_old_pages_even_without_project_bump(planning, change):
    w = planning
    await _private(w, 3)
    first = await _read(w, {"limit": 1})
    assert first.ok
    async with w.factory() as session:
        project = await session.get(Project, w.context.project_id)
        await require_film_materials_page(
            session, project=project, actor_id=w.context.actor_id, data=first.data,
        )
        source = first.data["items"][0]["source"]
        if change in {"replace_grant", "revoke"}:
            ref_id = UUID(source["asset_version_reference_id"])
            ref = await session.get(AssetVersionReference, ref_id)
            owner = await session.get(User, w.context.actor_id)
            await SourceUseService(session, actor=owner, project=project).declare(
                artifact_id=ref.artifact_id, allowed_uses=["creation", "export"],
                state="revoked" if change == "revoke" else "declared", expected_version=2,
                statement="Updated license", request_key="replace-grant",
            )
        else:
            asset = await session.get(Asset, UUID(source["asset_id"]))
            if change == "ai_disabled":
                asset.allow_ai = False
                asset.ai_permission_revision += 1
            else:
                asset.name = "改名"
                asset.version += 1
        await session.commit()
    stale = await _read(w, {"limit": 1, "cursor": first.data["next_cursor"]})
    assert not stale.ok and stale.error.code == "ContextStale" and stale.data is None
    assert "重新读取" in stale.error.message
    current = await _read(w, {})
    assert current.ok and current.data["revision"] != first.data["revision"]
    assert current.data["total"] == (2 if change in {"ai_disabled", "revoke"} else 3)
    async with w.factory() as session:
        project = await session.get(Project, w.context.project_id)
        with pytest.raises(ValidationAppError, match="许可已变化"):
            await require_film_materials_page(
                session, project=project, actor_id=w.context.actor_id, data=first.data,
            )


async def test_recalled_materials_recheck_the_journal_and_actual_destination(planning):
    w = planning
    ctx = w.context
    await _private(w, 2)
    page = await _journal(w, {"limit": 1}, 1)
    external = ctx.model_copy(update={"external_materials": True})
    hidden = await _read(w, {}, context=external)
    assert hidden.ok and hidden.data["items"] == []
    changed = await _read(w, {"cursor": page["next_cursor"], "limit": 1}, context=external)
    assert not changed.ok and changed.error.code == "ContextStale"
    async with w.factory() as session:
        row = await session.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == ctx.turn_id,
        ))
        ref = MaterialRead(origin_turn_id=ctx.turn_id, call_id=row.call_id,
                           result_hash=row.result["result_hash"])
    basis = AgentSourceBasis(material_reads=(ref,))
    assert basis.has_sources and merge_source_bases(basis, basis) == basis

    async def check(scope=basis, *, outbound=False):
        async with w.factory() as session:
            await require_source_basis(
                session, basis=scope, project=await session.get(Project, ctx.project_id),
                actor_id=ctx.actor_id, thread_id=ctx.thread_id, model_resolution={},
                library_uses=frozenset(
                    {"research", "external_processing"} if outbound else {"research"},
                ),
            )

    await check()
    with pytest.raises(ValidationAppError, match="许可已变化"):
        await check(outbound=True)
    with pytest.raises(ValidationAppError, match="许可已变化"):
        unknown = ref.model_copy(update={"call_id": "unknown"})
        await check(AgentSourceBasis(material_reads=(unknown,)))
    for index in (2, 1):
        async with w.factory() as session:
            item = await session.scalar(select(Asset).where(
                Asset.project_id == ctx.project_id, Asset.name == f"私有{index}",
            ))
            item.allow_ai = False
            item.ai_permission_revision += 1
            await session.commit()
        if index == 2:
            await check()
        else:
            with pytest.raises(ValidationAppError, match="许可已变化"):
                await check()


async def test_empty_creation_batch_advances_to_the_next_raw_member(planning):
    w = planning
    empty = await _read(w, {})
    assert empty.ok and empty.data["items"] == [] and empty.data["next_cursor"] is None
    await _private(w, 17, no_creation=range(1, 17))
    result = await _read(w, {})
    assert result.ok and result.data["total"] == 1 and result.data["end"] == 1
    assert result.data["items"][0]["name"] == "私有17"
    assert not result.data["has_more"]


def _budget(monkeypatch, tool, limit):
    original = _Definition.spec

    def bounded(self, **kwargs):
        spec = original(self, **kwargs)
        return spec.model_copy(update={"max_result_bytes": limit}) if self.name == tool else spec

    monkeypatch.setattr(_Definition, "spec", bounded)


async def test_byte_limited_receipts_keep_whole_sources_and_no_skipped_item(planning, monkeypatch):
    w = planning
    name = '灯"\n\\' * 38
    await _private(w, 5, name=name)
    _budget(monkeypatch, MATERIALS, 2300)
    args, seen = {}, []
    for step in range(1, 7):
        data = await _journal(w, args, step)
        assert data["start"] == len(seen) and 0 < len(data["items"]) < 5
        for item in data["items"]:
            assert set(item["source"]) == {
                "kind", "asset_id", "asset_version_id", "asset_version_reference_id",
            }
            seen.append(item["name"])
        if not data["has_more"]:
            break
        args = {"cursor": data["next_cursor"]}
    assert seen == [f"{name}{number}" for number in range(1, 6)]
    _budget(monkeypatch, MATERIALS, 1024)
    denied = await _read(w, {"limit": 1}, call_id="桥" * 190)
    assert denied.error.code == "ToolResultTooLarge" and denied.data is None
    assert not denied.truncated and denied.error.retry_class == "correct_input"
    assert "缩小范围" in denied.error.message


async def _transcript(w, groups):
    ctx = w.context
    async with w.factory() as session:
        for index, (user, answer) in enumerate(groups, 1):
            turn = DirectorTurn(
                id=UUID(int=index), project_id=ctx.project_id, actor_id=ctx.actor_id,
                workspace_id=ctx.workspace_id, thread_id=ctx.thread_id, turn_kind="agent",
                scope_type="project", scope_entity_id=ctx.project_id, status="completed",
                request_key=f"transcript-{index}", context_hash="2" * 64,
                response_summary={"source_basis": AgentSourceBasis().model_dump(mode="json")},
                created_at=AT + timedelta(seconds=index),
            )
            session.add(turn)
            await session.flush()
            for number, text in enumerate((user, answer)):
                session.add(DirectorMessage(
                    id=UUID(int=10 * index + number), project_id=ctx.project_id,
                    thread_id=ctx.thread_id, turn_id=turn.id, ordinal=number,
                    role="assistant" if number else "user", content=text,
                ))
        await session.commit()


async def test_history_oversize_text_round_trips_with_audited_fragments(planning):
    w = planning
    long_text = '灯影"\n\\🪷' * 3000
    await _transcript(w, [("上次", "早期"), ("读完", long_text)])
    args = {"limit_groups": 1}
    parts, offset = [], 0
    for step in range(1, 12):
        page = await _journal(w, args, step, HISTORY)
        assert page["total_messages"] == 2
        assert page["selected_turn_ids"] == [str(UUID(int=2))]
        if step == 1:
            assert [row["content"] for row in page["messages"]] == ["读完"]
            original = page["source_range_hash"]
        else:
            fragment = page["fragment"]
            assert fragment["message_id"] == str(UUID(int=21)) and page["messages"] == []
            assert fragment["content_hash"] == digest(long_text)
            assert fragment["fragment_hash"] == digest(fragment["text"])
            assert fragment["start"] == offset < fragment["end"]
            offset = fragment["end"]
            parts.append(fragment["text"])
            assert page["source_range_hash"] == original
        assert page["has_more"] and page["next_cursor"]
        if offset == len(long_text):
            break
        args["cursor"] = page["next_cursor"]
    assert len(parts) > 1 and "".join(parts) == long_text and offset == len(long_text)
    older = await _journal(w, {**args, "cursor": page["next_cursor"]}, step + 1, HISTORY)
    assert [row["content"] for row in older["messages"]] == ["上次", "早期"]
    assert older["next_cursor"] is None and not older["has_more"]
    assert (await _read(w, {**args, "limit_groups": 2}, name=HISTORY)).error.code == "ContextStale"
    async with w.factory() as session:
        message = await session.get(DirectorMessage, UUID(int=21))
        message.content = long_text + "改"
        await session.commit()
    changed = await _read(w, args, name=HISTORY)
    assert changed.error.code == "ContextStale" and changed.data is None


async def test_history_reauthorizes_complete_groups_before_every_continuation(planning):
    w = planning
    await _transcript(w, [("早", "桥" * 3000), ("晚", "水" * 3000)])
    revoked = False

    async def history_reader(session, context, *, collect_sources=True, **request):
        async def check(turn, basis):
            if revoked and turn.id == UUID(int=1):
                raise ValidationAppError("revoked")

        return await load_agent_history(
            session, project_id=context.project_id, thread_id=context.thread_id,
            model_visible=True, record_check=check, **request,
        )

    w = replace(w, executor=ToolExecutor(w.factory, history_reader=history_reader))
    first = await _journal(w, {}, 1, HISTORY)
    assert [row["content"] for row in first["messages"]] == ["早", "桥" * 3000]
    assert first["selected_turn_ids"] == [str(UUID(int=1))]
    second = await _journal(w, {"cursor": first["next_cursor"]}, 2, HISTORY)
    assert [row["content"] for row in second["messages"]] == ["晚", "水" * 3000]
    assert second["next_cursor"] is None
    revoked = True
    denied = await _read(w, {"cursor": first["next_cursor"]}, name=HISTORY)
    assert denied.error.code == "ContextStale" and denied.data is None
    fresh = await _read(w, {}, name=HISTORY)
    assert [row["content"] for row in fresh.data["messages"]] == ["晚", "水" * 3000]


async def test_history_cross_group_cursor_binds_original_query_thread_and_position(planning):
    w = planning
    await _transcript(w, [("早", "笔记"), ("中", "大纲"), ("晚", "草稿")])
    args = {"limit_groups": 1, "offset_groups": 1}
    first = await _journal(w, args, 1, HISTORY)
    assert first["selected_turn_ids"] == [str(UUID(int=2))]
    assert first["has_more"] and first["next_cursor"]
    args["cursor"] = first["next_cursor"]
    tampered = "1:" + args["cursor"].split(":", 1)[1]
    for request, context in (
        ({**args, "offset_groups": 0}, w.context),
        ({**args, "limit_groups": 2}, w.context),
        ({**args, "cursor": tampered}, w.context),
        (args, w.context.model_copy(update={"thread_id": uuid4()})),
    ):
        denied = await _read(w, request, name=HISTORY, context=context)
        assert denied.error.code == "ContextStale" and denied.data is None
    second = await _journal(w, args, 2, HISTORY)
    assert [row["content"] for row in second["messages"]] == ["早", "笔记"]
    assert second["next_cursor"] is None and not second["has_more"]
    async with w.factory() as session:
        project = await session.get(Project, w.context.project_id)
        project.version += 1
        await session.commit()
    denied = await _read(w, args, name=HISTORY)
    assert denied.error.code == "ContextStale" and denied.data is None


@pytest.mark.parametrize("change", ["original_revoked", "target_revoked", "target_edited"])
async def test_history_cross_group_cursor_revalidates_both_windows(planning, change):
    w = planning
    await _transcript(w, [("早", "笔记"), ("晚", "草稿")])
    revoked = None

    async def history_reader(session, context, *, collect_sources=True, **request):
        async def check(turn, basis):
            if turn.id == revoked:
                raise ValidationAppError("revoked")

        return await load_agent_history(
            session, project_id=context.project_id, thread_id=context.thread_id,
            model_visible=True, record_check=check, **request,
        )

    w = replace(w, executor=ToolExecutor(w.factory, history_reader=history_reader))
    args = {"limit_groups": 1}
    first = await _journal(w, args, 1, HISTORY)
    assert first["selected_turn_ids"] == [str(UUID(int=2))] and first["next_cursor"]
    if change.endswith("revoked"):
        revoked = UUID(int=2 if change == "original_revoked" else 1)
    else:
        async with w.factory() as session:
            message = await session.get(DirectorMessage, UUID(int=11))
            message.content = "已修订的笔记"
            await session.commit()
    denied = await _read(w, {**args, "cursor": first["next_cursor"]}, name=HISTORY)
    assert denied.error.code == "ContextStale" and denied.data is None
    fresh = await _read(w, {**args, "offset_groups": 1}, name=HISTORY)
    assert fresh.ok
    expected = {"original_revoked": ["早", "笔记"], "target_revoked": [],
                "target_edited": ["早", "已修订的笔记"]}
    assert [row["content"] for row in fresh.data["messages"]] == expected[change]


async def test_history_cross_group_cursor_keeps_prior_windows_across_empty_pages(planning):
    w = planning
    await _transcript(w, [("一", "甲"), ("二", "乙"), ("三", "丙"), ("四", "丁")])

    async def history_reader(session, context, *, collect_sources=True, **request):
        async def check(turn, basis):
            if turn.id == UUID(int=2):
                raise ValidationAppError("revoked")

        return await load_agent_history(
            session, project_id=context.project_id, thread_id=context.thread_id,
            model_visible=True, record_check=check, **request,
        )

    w = replace(w, executor=ToolExecutor(w.factory, history_reader=history_reader))
    args = {"limit_groups": 1}
    for step, selected in enumerate(([4], [3], []), 1):
        page = await _journal(w, args, step, HISTORY)
        assert page["selected_turn_ids"] == [str(UUID(int=key)) for key in selected]
        assert page["has_more"] and page["next_cursor"]
        args["cursor"] = page["next_cursor"]
    final = await _journal(w, args, 4, HISTORY)
    assert [row["content"] for row in final["messages"]] == ["一", "甲"]
    assert not final["has_more"]
    async with w.factory() as session:
        earlier = await session.get(DirectorMessage, UUID(int=31))
        earlier.content = "已修订的丙"
        await session.commit()
    denied = await _read(w, args, name=HISTORY)
    assert denied.error.code == "ContextStale" and denied.data is None


@pytest.mark.parametrize("catalog", ["private", "public"])
async def test_material_page_freezes_render_grants_without_external_permission(planning, catalog):
    w = planning
    if catalog == "private":
        await _private(w, 1)
    else:
        await _public(w)
    page = await _journal(w, {"limit": 1}, 1)
    source = page["items"][0]["source"]
    async with w.factory() as session:
        row = await session.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == w.context.turn_id,
        ))
        receipt = MaterialRead(
            origin_turn_id=w.context.turn_id, call_id=row.call_id,
            result_hash=row.result["result_hash"],
        )
        [grant] = await freeze_media_context_sources(
            session, basis=AgentSourceBasis(material_reads=(receipt,)),
            project=await session.get(Project, w.context.project_id),
            actor_id=w.context.actor_id, thread_id=w.context.thread_id, purpose="render",
        )
        assert grant.origin_turn_id == receipt.origin_turn_id
        assert grant.origin_snapshot_hash == receipt.result_hash
        assert grant.source_revisions and grant.artifact_id
        if catalog == "private":
            ref = await session.get(
                AssetVersionReference, UUID(source["asset_version_reference_id"]),
            )
            assert grant.artifact_id == ref.artifact_id and grant.access is None
        else:
            assert str(grant.access.public_asset_link_id) == source["public_asset_link_id"]
            assert str(grant.access.publication_item_id) == source["publication_item_id"]


async def test_outfit_filter_binds_cursor_and_rechecks_actual_mixed_read_receipts(planning):
    w = planning
    ctx = w.context
    await _private(w, 2)
    async with w.factory() as session:
        chosen = await session.get(AssetVersionReference, UUID(int=1))
        other = await session.get(AssetVersionReference, UUID(int=2))
        version = await session.get(AssetVersion, chosen.asset_version_id)
        other_version = await session.get(AssetVersion, other.asset_version_id)
        chosen.reference_role = "outfit"
        chosen.label = "Travel coat"
        other.reference_role = "outfit"
        other.label = "Other role coat"
        session.add_all([
            AssetVersionReference(
                id=UUID(int=3), project_id=ctx.project_id, asset_version_id=version.id,
                artifact_id=other.artifact_id, reference_role="outfit", label="Ceremony coat",
            ),
            AssetVersionReference(
                id=UUID(int=4), project_id=ctx.project_id, asset_version_id=other_version.id,
                artifact_id=chosen.artifact_id, reference_role="outfit", label="Other role jacket",
            ),
        ])
        selected_asset_id, other_asset_id = version.asset_id, other_version.asset_id
        revoked_artifact_id = other.artifact_id
        await session.commit()
    selection = {"limit": 1, "outfits_for_asset_id": str(selected_asset_id)}
    filtered = await _journal(w, selection, 1)
    default = await _journal(w, {"limit": 1}, 2)
    assert filtered["outfits_for_asset_id"] == str(selected_asset_id)
    assert filtered["next_cursor"]
    assert filtered["items"][0]["reference_role"] == "outfit"
    assert filtered["items"][0]["member_label"] == "Travel coat"
    assert "outfits_for_asset_id" not in default and "reference_role" not in default["items"][0]

    alternate_filter = {"limit": 1, "outfits_for_asset_id": str(other_asset_id)}
    alternate = await _read(w, alternate_filter)
    assert alternate.ok and alternate.data["total"] == 2
    for args in (
        {**alternate_filter, "cursor": filtered["next_cursor"]},
        {"limit": 1, "cursor": filtered["next_cursor"]},
        {**selection, "cursor": default["next_cursor"]},
    ):
        denied = await _read(w, args)
        assert not denied.ok and denied.error.code == "ContextStale" and denied.data is None

    continuation_args = {**selection, "cursor": filtered["next_cursor"]}
    other_project = ctx.model_copy(update={
        "project_id": w.other_project_id, "scope_entity_id": w.other_project_id,
        "thread_id": uuid4(), "turn_id": uuid4(),
    })
    foreign = await _read(w, selection, context=other_project)
    assert foreign.ok and foreign.data["total"] == 0 and foreign.data["items"] == []
    denied = await _read(w, continuation_args, context=other_project)
    assert not denied.ok and denied.error.code == "ContextStale" and denied.data is None
    continued = await _journal(w, continuation_args, 3)
    assert continued["start"] == filtered["end"] == 1
    assert continued["revision"] == filtered["revision"]
    assert continued["items"][0]["member_label"] == "Ceremony coat"
    assert continued["items"][0]["source"]["asset_id"] == str(selected_asset_id)
    assert continued["items"][0]["source"]["asset_version_reference_id"] == str(UUID(int=3))
    assert continued["end"] == continued["total"] == 2 and continued["next_cursor"] is None
    async with w.factory() as session:
        recorded = list(await session.scalars(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == ctx.turn_id,
        ).order_by(DirectorToolCall.step)))
        reads = tuple(MaterialRead(
            origin_turn_id=ctx.turn_id, call_id=call.call_id,
            result_hash=call.result["result_hash"],
        ) for call in recorded)
        project = await session.get(Project, ctx.project_id)
        pages = await require_material_reads(
            session, project=project, actor_id=ctx.actor_id, reads=reads, external=False,
        )
        assert [page.model_dump(mode="json") for page in pages] == [filtered, default, continued]
        other = await session.get(Project, w.other_project_id)
        with pytest.raises(ValidationAppError) as foreign_receipt:
            await require_material_reads(
                session, project=other, actor_id=ctx.actor_id, reads=reads, external=False,
            )
        assert foreign_receipt.value.details["code"] == "CONTEXT_STALE"
        await require_film_materials_page(
            session, project=project, actor_id=ctx.actor_id, data=continued,
        )
        owner = await session.get(User, ctx.actor_id)
        await SourceUseService(session, actor=owner, project=project).declare(
            artifact_id=revoked_artifact_id, allowed_uses=["creation", "export"],
            state="revoked", expected_version=2, statement="Outfit permission withdrawn",
            request_key="revoke-ceremony-coat",
        )
        await session.commit()
    stale_cursor = await _read(w, continuation_args)
    assert stale_cursor.error.code == "ContextStale" and stale_cursor.data is None
    refreshed = await _read(w, selection)
    assert refreshed.ok and refreshed.data["total"] == 1
    assert refreshed.data["items"] == filtered["items"]

    async with w.factory() as session:
        project = await session.get(Project, ctx.project_id)
        # Previously delivered, still-permitted members remain readable; the revoked page doesn't.
        [kept] = await require_material_reads(
            session, project=project, actor_id=ctx.actor_id, reads=reads[:1], external=False,
        )
        assert kept.page_hash == filtered["page_hash"]
        with pytest.raises(ValidationAppError) as stale:
            await require_material_reads(
                session, project=project, actor_id=ctx.actor_id, reads=reads, external=False,
            )
        assert stale.value.details["code"] == "CONTEXT_STALE"
        with pytest.raises(ValidationAppError) as stale:
            await require_film_materials_page(
                session, project=project, actor_id=ctx.actor_id, data=continued,
            )
        assert stale.value.details["code"] == "CONTEXT_STALE"
        asset = await session.get(Asset, selected_asset_id)
        asset.allow_ai = False
        asset.ai_permission_revision += 1
        await session.flush()
        with pytest.raises(ValidationAppError) as stale:
            await require_material_reads(
                session, project=project, actor_id=ctx.actor_id, reads=reads[:1], external=False,
            )
        assert stale.value.details["code"] == "CONTEXT_STALE"
