"""Canonical script import → Episode/Scene/Shot tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from app.access.models import User, Workspace
from app.access.projects import ProjectService
from app.api.schemas.storyboard import (
    ShotCanvasUpdateBody,
    ShotChangeProposalCreate,
)
from app.api.v1.storyboard import (
    confirm_shot_change_proposal,
    create_shot_change_proposal,
    get_project_script,
    update_shot_canvas,
)
from app.assets import models as _am  # noqa: F401
from app.assets.models import (
    CanvasRevision,
    Episode,
    Scene,
    ScriptDocument,
    Shot,
    ShotChangeProposal,
)
from app.assets.script_import import (
    MAX_SCRIPT_TEXT_BYTES,
    import_script,
    parse_script_markdown,
    script_text_size_error,
)
from app.delivery import models as _dm  # noqa: F401
from app.events import models as _em  # noqa: F401
from app.execution import models as _xm  # noqa: F401
from app.production import models as _pm  # noqa: F401
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.security import hash_password
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "fixtures" / "scripts" / "episode_script.md"


async def _project(session: AsyncSession):
    user = User(
        email=f"s-{uuid4().hex[:8]}@example.com",
        display_name="S",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"SO-{uuid4().hex[:6]}")
    session.add(workspace)
    await session.flush()
    project = await ProjectService(session).create_project(
        work_type="serial_comic",
        workspace_id=workspace.id,
        name=f"Script-{uuid4().hex[:6]}",
        aspect_ratio="9:16",
        actor=user,
    )
    await session.commit()
    return user, project


def test_parse_script_fixture() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    parsed = parse_script_markdown(text)
    assert parsed.episode_number == 1
    assert len(parsed.scenes) == 2
    assert sum(len(s.shots) for s in parsed.scenes) == 3
    assert parsed.scenes[0].shots[0].visual


@pytest.mark.parametrize("kind,limit", [("single_comic", 1), ("serial_comic", 2)])
async def test_script_import_rejects_episode_over_plan_without_partial_document(
    session, kind, limit
):
    from app.assets.models import Episode

    user, project = await _project(session)
    project.work_type = kind
    project.planned_episode_count = limit if kind == "serial_comic" else None
    await session.commit()
    source = SCRIPT.read_text(encoding="utf-8")
    for number in range(1, limit + 1):
        await import_script(
            session, project_id=project.id, actor_id=user.id, actor=user,
            filename=f"episode-{number}.md",
            text=source.replace("# Episode 1", f"# Episode {number}", 1),
        )
    await session.commit()
    documents_before = await session.scalar(select(func.count()).select_from(ScriptDocument))
    shots_before = await session.scalar(select(func.count()).select_from(Shot))
    with pytest.raises(ConflictError) as caught:
        await import_script(
            session, project_id=project.id, actor_id=user.id, actor=user,
            filename="extra.md", text=source.replace("# Episode 1", f"# Episode {limit + 1}", 1),
        )
    assert caught.value.details["code"] == "PROJECT_STRUCTURE_CONFLICT"
    assert await session.scalar(select(func.count()).select_from(Episode)) == limit
    assert (
        await session.scalar(select(func.count()).select_from(ScriptDocument)) == documents_before
    )
    assert await session.scalar(select(func.count()).select_from(Shot)) == shots_before


@pytest.mark.asyncio
async def test_import_script_creates_variable_shot_count(session: AsyncSession) -> None:
    user, project = await _project(session)
    text = SCRIPT.read_text(encoding="utf-8")
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=text,
        actor=user,
    )
    assert result.shot_count == 3
    assert result.scene_count == 2
    assert len(result.content_hash) == 64
    rows = list(
        (
            await session.execute(
                select(Shot).where(Shot.project_id == project.id).order_by(Shot.sort_order)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 3
    assert rows[0].sort_order == 1
    assert rows[2].sort_order == 3
    assert "neon" in rows[0].visual_description.lower() or "Lin" in rows[0].visual_description


@pytest.mark.asyncio
async def test_duplicate_shot_number_is_rejected_before_any_insert(
    session: AsyncSession,
) -> None:
    user, project = await _project(session)
    text = SCRIPT.read_text(encoding="utf-8")
    duplicated = text.replace("### Shot 2", "### Shot 1", 1)
    assert duplicated != text
    with pytest.raises(ValidationAppError) as exc:
        await import_script(
            session,
            project_id=project.id,
            actor_id=user.id,
            filename="duplicate.md",
            text=duplicated,
            actor=user,
        )
    assert exc.value.details["code"] == "SCRIPT_DUPLICATE_NUMBER"
    assert (
        await session.scalar(select(func.count()).select_from(Shot))
    ) == 0

    duplicated_scene = text.replace("## Scene 2", "## Scene 1", 1)
    assert duplicated_scene != text
    with pytest.raises(ValidationAppError) as scene_exc:
        await import_script(
            session,
            project_id=project.id,
            actor_id=user.id,
            filename="duplicate-scene.md",
            text=duplicated_scene,
            actor=user,
        )
    assert scene_exc.value.details["code"] == "SCRIPT_DUPLICATE_NUMBER"


@pytest.mark.asyncio
async def test_import_same_script_twice_is_idempotent(session: AsyncSession) -> None:
    user, project = await _project(session)
    text = SCRIPT.read_text(encoding="utf-8")

    first = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=text,
        actor=user,
    )
    await session.commit()
    second = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=text,
        actor=user,
    )
    await session.commit()

    assert second.script_document_id == first.script_document_id
    assert second.episode_id == first.episode_id
    assert second.shot_ids == first.shot_ids
    assert first.outcome == "created"
    assert second.outcome == "reused"
    documents = (
        await session.execute(
            select(ScriptDocument).where(ScriptDocument.project_id == project.id)
        )
    ).scalars().all()
    shots = (
        await session.execute(select(Shot).where(Shot.project_id == project.id))
    ).scalars().all()
    assert len(documents) == 1
    assert len(shots) == 3


@pytest.mark.asyncio
async def test_get_script_workspace_reads_text_and_episodes(session: AsyncSession) -> None:
    user, project = await _project(session)
    text = SCRIPT.read_text(encoding="utf-8")
    await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=text,
        actor=user,
    )
    await session.commit()

    ws = await get_project_script(project.id, user, session)
    assert ws.document is not None
    assert ws.document.raw_text == text
    assert ws.document.filename == "episode_script.md"
    assert len(ws.document.content_hash) == 64
    assert len(ws.episodes) == 1
    episode = ws.episodes[0]
    assert episode.episode_number == 1
    assert episode.title == "Rain Station"
    assert len(episode.scenes) == 2
    assert [scene.shot_count for scene in episode.scenes] == [2, 1]


@pytest.mark.asyncio
async def test_get_script_workspace_empty_when_no_import(session: AsyncSession) -> None:
    user, project = await _project(session)
    ws = await get_project_script(project.id, user, session)
    assert ws.document is None
    assert ws.episodes == []


async def test_script_tree_query_count_is_constant_and_preserves_empty_groups(session):
    user, project = await _project(session)
    queries = []

    def count(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        await get_project_script(project.id, user, session)
        empty_queries = len(queries)
        for number in (3, 1, 2):
            episode = Episode(project_id=project.id, episode_number=number)
            session.add(episode)
            await session.flush()
            if number != 3:
                session.add_all(
                    Scene(
                        episode_id=episode.id, scene_number=n, location_name="桥", time_of_day="夜"
                    )
                    for n in (2, 1)
                )
        await session.flush()
        queries.clear()
        result = await get_project_script(project.id, user, session)
        assert len(queries) == empty_queries
        assert [e.episode_number for e in result.episodes] == [1, 2, 3]
        assert [[(s.scene_number, s.shot_count) for s in e.scenes] for e in result.episodes] == [
            [(1, 0), (2, 0)], [(1, 0), (2, 0)], []
        ]
    finally:
        event.remove(engine, "before_cursor_execute", count)


@pytest.mark.asyncio
async def test_script_text_over_the_import_bound_is_rejected_before_writing(
    session: AsyncSession,
) -> None:
    """The 1 MiB bound is enforced by the parser, so nothing is persisted."""
    user, project = await _project(session)
    oversized = "# Episode 1 — Big\n## Scene 1 — Room / day\n### Shot 1 — medium\n" + "x" * (
        MAX_SCRIPT_TEXT_BYTES + 1
    )

    with pytest.raises(ValidationAppError) as failure:
        await import_script(
            session,
            project_id=project.id,
            actor_id=user.id,
            filename="too-big.md",
            text=oversized,
            actor=user,
        )

    assert failure.value.details.get("code") == "SCRIPT_TEXT_TOO_LARGE"
    assert "超过上限" in failure.value.message
    documents = (
        await session.execute(
            select(func.count()).select_from(ScriptDocument).where(
                ScriptDocument.project_id == project.id
            )
        )
    ).scalar_one()
    assert documents == 0


def test_script_text_size_error_measures_utf8_bytes_not_characters() -> None:
    assert script_text_size_error("x" * MAX_SCRIPT_TEXT_BYTES) is None
    assert script_text_size_error("x" * (MAX_SCRIPT_TEXT_BYTES + 1)) is not None
    # 349,525 CJK characters are 1,048,575 UTF-8 bytes: one byte under the bound.
    nearly_full = "剧" * (MAX_SCRIPT_TEXT_BYTES // 3)
    assert len(nearly_full.encode("utf-8")) == MAX_SCRIPT_TEXT_BYTES - 1
    assert script_text_size_error(nearly_full) is None
    # One more character crosses the byte bound even though the character count
    # is nowhere near it.
    assert script_text_size_error(nearly_full + "剧") is not None


@pytest.mark.asyncio
async def test_get_script_workspace_deterministic_latest_document(session: AsyncSession) -> None:
    user, project = await _project(session)
    first_text = SCRIPT.read_text(encoding="utf-8")
    # A second, different script that parses to a valid scene/shot structure.
    second_text = first_text.replace("Lin Xia", "Han Yu")
    assert second_text != first_text, "script fixture no longer contains the replaced name"
    await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=first_text,
        actor=user,
    )
    await session.commit()
    # Force the first document's created_at clearly earlier so the ordering rule
    # (created_at DESC, id DESC) is deterministic regardless of the clock-tick
    # tie and the random uuid4 id (which would otherwise make the "latest"
    # ambiguous when both docs share the same created_at).
    first_doc = (
        await session.execute(
            select(ScriptDocument).where(
                ScriptDocument.project_id == project.id,
                ScriptDocument.filename == "episode_script.md",
            )
        )
    ).scalar_one()
    old = datetime(2020, 1, 1, tzinfo=UTC)
    first_doc.created_at = old
    await session.commit()
    await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script_2.md",
        text=second_text,
        actor=user,
    )
    await session.commit()

    ws = await get_project_script(project.id, user, session)
    assert ws.document is not None
    # The latest import (newer created_at) wins via created_at DESC, id DESC.
    assert ws.document.content_hash == hash_of(second_text)
    assert ws.document.filename == "episode_script_2.md"
    docs = (
        await session.execute(
            select(ScriptDocument).where(ScriptDocument.project_id == project.id)
        )
    ).scalars().all()
    assert len(docs) == 2


def hash_of(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_canvas_revision_persists_with_optimistic_lock(session: AsyncSession) -> None:
    user, project = await _project(session)
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=SCRIPT.read_text(encoding="utf-8"),
        actor=user,
    )
    await session.commit()
    shot = (await session.execute(select(Shot).where(Shot.id == result.shot_ids[0]))).scalar_one()
    original_version = shot.version
    response = await update_shot_canvas(
        project.id,
        shot.id,
        ShotCanvasUpdateBody(
            expected_version=original_version,
            visual_description="用户确认后的正式镜头语义",
            shot_type=shot.shot_type,
            camera_move="slow_push_in",
            dialogue=shot.dialogue,
        ),
        user,
        session,
        None,
    )
    await session.commit()
    assert response.revision_number == 1
    assert response.shot.version == original_version + 1
    revision = (
        await session.execute(
            select(CanvasRevision).where(CanvasRevision.id == response.revision_id)
        )
    ).scalar_one()
    assert revision.visual_description == "用户确认后的正式镜头语义"
    with pytest.raises(ConflictError):
        await update_shot_canvas(
            project.id,
            shot.id,
            ShotCanvasUpdateBody(
                expected_version=original_version,
                visual_description="过期编辑器覆盖",
                shot_type=shot.shot_type,
                camera_move="static",
                dialogue=shot.dialogue,
            ),
            user,
            session,
            None,
        )
@pytest.mark.asyncio
async def test_shot_change_proposal_is_idempotent_and_confirms_on_canvas_revision(
    session: AsyncSession,
) -> None:
    user, project = await _project(session)
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=SCRIPT.read_text(encoding="utf-8"),
        actor=user,
    )
    await session.commit()
    shot = (await session.execute(select(Shot).where(Shot.id == result.shot_ids[0]))).scalar_one()
    body = ShotChangeProposalCreate(
        idempotency_key="proposal-1",
        summary="补齐动作因果",
        expected_version=shot.version,
        replacement_payload={"visual_description": "新的导演语义"},
        affected_node_keys=["video"],
        reusable_artifact_ids=["keyframe-1"],
    )
    first = await create_shot_change_proposal(project.id, shot.id, body, user, session, None)
    second = await create_shot_change_proposal(project.id, shot.id, body, user, session, None)
    assert first.proposal.id == second.proposal.id
    assert first.proposal.status == "awaiting_confirmation"
    stored = (
        await session.execute(
            select(ShotChangeProposal).where(ShotChangeProposal.id == first.proposal.id)
        )
    ).scalar_one()
    assert stored.base_shot_version == shot.version


@pytest.mark.asyncio
async def test_confirm_applies_proposal_and_creates_assistant_canvas_revision(
    session: AsyncSession,
) -> None:
    user, project = await _project(session)
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=SCRIPT.read_text(encoding="utf-8"),
        actor=user,
    )
    await session.commit()
    shot = (await session.execute(select(Shot).where(Shot.id == result.shot_ids[0]))).scalar_one()
    original_version = shot.version
    body = ShotChangeProposalCreate(
        idempotency_key="proposal-apply",
        summary="导演助手建议的正式镜头语义",
        expected_version=original_version,
        replacement_payload={"visual_description": "新的导演语义"},
        affected_node_keys=["video"],
        reusable_artifact_ids=[],
    )
    created = await create_shot_change_proposal(project.id, shot.id, body, user, session, None)
    await session.commit()
    # Before-accept invariant: the Shot is unchanged by proposal creation.
    shot_before = (
        await session.execute(select(Shot).where(Shot.id == shot.id))
    ).scalar_one()
    assert shot_before.visual_description != "新的导演语义"
    assert shot_before.version == original_version

    confirmed = await confirm_shot_change_proposal(
        project.id, shot.id, created.proposal.id, user, session, None
    )
    await session.commit()
    assert confirmed.status == "applied"
    assert confirmed.confirmed_revision_id is not None
    assert confirmed.confirmed_at is not None
    applied = (
        await session.execute(select(Shot).where(Shot.id == shot.id))
    ).scalar_one()
    assert applied.visual_description == "新的导演语义"
    assert applied.version == original_version + 1
    # The assistant CanvasRevision carries the complete resulting state, not just
    # the overridden field.
    revisions = (
        await session.execute(
            select(CanvasRevision)
            .where(CanvasRevision.shot_id == shot.id)
            .order_by(CanvasRevision.revision_number)
        )
    ).scalars().all()
    assert len(revisions) == 1
    rev = revisions[0]
    assert rev.source == "assistant"
    assert rev.visual_description == "新的导演语义"
    assert rev.shot_type == applied.shot_type
    assert rev.camera_move == applied.camera_move
    assert rev.dialogue == applied.dialogue
    assert rev.base_shot_version == original_version


@pytest.mark.asyncio
async def test_confirm_is_idempotent_no_new_revision_or_version_bump(
    session: AsyncSession,
) -> None:
    user, project = await _project(session)
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=SCRIPT.read_text(encoding="utf-8"),
        actor=user,
    )
    await session.commit()
    shot = (await session.execute(select(Shot).where(Shot.id == result.shot_ids[0]))).scalar_one()
    body = ShotChangeProposalCreate(
        idempotency_key="proposal-idem",
        summary="建议",
        expected_version=shot.version,
        replacement_payload={"visual_description": "幂等语义"},
        affected_node_keys=[],
        reusable_artifact_ids=[],
    )
    created = await create_shot_change_proposal(project.id, shot.id, body, user, session, None)
    await session.commit()
    first = await confirm_shot_change_proposal(
        project.id, shot.id, created.proposal.id, user, session, None
    )
    await session.commit()
    shot_after_first = (
        await session.execute(select(Shot).where(Shot.id == shot.id))
    ).scalar_one()
    version_after_first = shot_after_first.version
    revision_count_after_first = (
        await session.execute(
            select(func.count())
            .select_from(CanvasRevision)
            .where(CanvasRevision.shot_id == shot.id)
        )
    ).scalar_one()

    second = await confirm_shot_change_proposal(
        project.id, shot.id, created.proposal.id, user, session, None
    )
    await session.commit()
    shot_after_second = (
        await session.execute(select(Shot).where(Shot.id == shot.id))
    ).scalar_one()
    revision_count_after_second = (
        await session.execute(
            select(func.count())
            .select_from(CanvasRevision)
            .where(CanvasRevision.shot_id == shot.id)
        )
    ).scalar_one()
    assert second.id == first.id
    assert second.status == "applied"
    assert shot_after_second.version == version_after_first
    assert revision_count_after_second == revision_count_after_first


@pytest.mark.asyncio
async def test_confirm_stale_proposal_fails_without_overwriting(session: AsyncSession) -> None:
    user, project = await _project(session)
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=SCRIPT.read_text(encoding="utf-8"),
        actor=user,
    )
    await session.commit()
    shot = (await session.execute(select(Shot).where(Shot.id == result.shot_ids[0]))).scalar_one()
    original_version = shot.version
    body = ShotChangeProposalCreate(
        idempotency_key="proposal-stale",
        summary="过期建议",
        expected_version=original_version,
        replacement_payload={"visual_description": "过期覆盖"},
        affected_node_keys=[],
        reusable_artifact_ids=[],
    )
    created = await create_shot_change_proposal(project.id, shot.id, body, user, session, None)
    await session.commit()
    # User edits the shot first, bumping the version → proposal becomes stale.
    await update_shot_canvas(
        project.id,
        shot.id,
        ShotCanvasUpdateBody(
            expected_version=original_version,
            visual_description="用户更新的正式语义",
            shot_type=shot.shot_type,
            camera_move="static",
            dialogue=shot.dialogue,
        ),
        user,
        session,
        None,
    )
    await session.commit()
    with pytest.raises(ConflictError):
        await confirm_shot_change_proposal(
            project.id, shot.id, created.proposal.id, user, session, None
        )
    await session.commit()
    stale_shot = (
        await session.execute(select(Shot).where(Shot.id == shot.id))
    ).scalar_one()
    # The stale proposal must not overwrite the newer user edit.
    assert stale_shot.visual_description == "用户更新的正式语义"
    assert stale_shot.version == original_version + 1


@pytest.mark.asyncio
async def test_create_proposal_rejects_unknown_payload_field(session: AsyncSession) -> None:
    user, project = await _project(session)
    result = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename="episode_script.md",
        text=SCRIPT.read_text(encoding="utf-8"),
        actor=user,
    )
    await session.commit()
    shot = (await session.execute(select(Shot).where(Shot.id == result.shot_ids[0]))).scalar_one()
    body = ShotChangeProposalCreate(
        idempotency_key="proposal-bad",
        summary="非法负载",
        expected_version=shot.version,
        replacement_payload={"visual_description": "ok", "unknown_field": "nope"},
        affected_node_keys=[],
        reusable_artifact_ids=[],
    )
    with pytest.raises(ValidationAppError, match="invalid shot change replacement payload"):
        await create_shot_change_proposal(project.id, shot.id, body, user, session, None)
