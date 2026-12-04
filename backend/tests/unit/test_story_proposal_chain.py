"""V1 G1 Story authoring proposal chain tests."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_proposal import create_story_proposal
from app.events.models import EventLog
from app.execution.models import NodeRun, ProviderOperation
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER, hash_password
from app.shared.story_provenance import STORY_CONTENT_AUTHORED_EVENT, StoryAuthoredReceipt
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed(session: AsyncSession) -> tuple[Project, User]:
    user = User(
        email=f"story-{uuid4().hex}@example.com",
        display_name="Story",
        password_hash=hash_password("x"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = await ProjectService(session).create_project(
        work_type="serial_comic",
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        actor=user,
    )
    return project, user


DRAFT = """# Episode 1 — 双人冲突
## Scene 1 — 咖啡厅 / day
林墨与周野在窗边对峙。
### Shot 1 — medium
Visual: 林墨抬眼看向周野
Dialogue: 你到底知道多少？
Camera: push_in
### Shot 2 — close_up
Visual: 周野手指收紧
Dialogue: 比你多。
## Scene 2 — 车库 / night
周野独自走向车门。
### Shot 1 — wide
Visual: 车库灯下一个人影
Camera: static
"""


async def _counts(session: AsyncSession, project_id: object) -> dict[str, int]:
    return {
        "documents": (
            await session.scalar(
                select(func.count(ScriptDocument.id)).where(ScriptDocument.project_id == project_id)
            )
        )
        or 0,
        "episodes": (
            await session.scalar(
                select(func.count(Episode.id)).where(Episode.project_id == project_id)
            )
        )
        or 0,
        "scenes": (
            await session.scalar(
                select(func.count(Scene.id))
                .select_from(Scene)
                .join(Episode, Episode.id == Scene.episode_id)
                .where(Episode.project_id == project_id)
            )
        )
        or 0,
        "shots": (
            await session.scalar(select(func.count(Shot.id)).where(Shot.project_id == project_id))
        )
        or 0,
    }


async def _proposal(session: AsyncSession, project: Project, user: User, key: str):
    return await create_story_proposal(
        session,
        project_id=project.id,
        actor=user,
        brief="双人冲突短剧",
        filename="story.md",
        draft_text=DRAFT,
        idempotency_key=key,
    )


def _accept_all(items: list[DirectorProposalItem]) -> PartialApplyInput:
    return PartialApplyInput(
        decisions=[ProposalDecision(item_id=item.id, decision="accepted") for item in items]
    )


@pytest.mark.asyncio
async def test_proposal_creation_does_not_touch_canonical_story(session: AsyncSession) -> None:
    project, user = await _seed(session)
    before = await _counts(session, project.id)
    result = await _proposal(session, project, user, f"story-{uuid4().hex}")
    after = await _counts(session, project.id)
    assert before == after
    assert len(result.items) >= 5
    assert {item.command for item in result.items} >= {
        "story.upsert_episode",
        "story.upsert_scene",
        "story.upsert_shot",
        "story.set_script_document",
    }


@pytest.mark.asyncio
async def test_whole_apply_writes_canonical_without_provider_or_execution(
    session: AsyncSession,
) -> None:
    project, user = await _seed(session)
    result = await _proposal(session, project, user, f"story-{uuid4().hex}")
    outcome = await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=result.proposal.id,
        apply_input=_accept_all(result.items),
    )
    assert outcome.failed == []
    assert len(outcome.accepted) == len(result.items)
    counts = await _counts(session, project.id)
    assert counts["documents"] == 1
    assert counts["episodes"] == 1
    assert counts["scenes"] == 2
    assert counts["shots"] == 3

    assert (
        await session.scalar(select(func.count(NodeRun.id)).where(NodeRun.project_id == project.id))
    ) == 0
    assert (
        await session.scalar(
            select(func.count(ProviderOperation.id))
            .select_from(ProviderOperation)
            .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
            .where(NodeRun.project_id == project.id)
        )
    ) == 0


@pytest.mark.asyncio
async def test_idempotency_returns_existing_proposal(session: AsyncSession) -> None:
    project, user = await _seed(session)
    key = f"story-{uuid4().hex}"
    first = await _proposal(session, project, user, key)
    second = await _proposal(session, project, user, key)
    assert first.proposal.id == second.proposal.id
    assert len(first.items) == len(second.items)


@pytest.mark.asyncio
async def test_partial_apply_only_accepts_chosen_scene(session: AsyncSession) -> None:
    project, user = await _seed(session)
    result = await _proposal(session, project, user, f"story-{uuid4().hex}")
    chosen = [
        item
        for item in result.items
        if item.command
        in {
            "story.set_script_document",
            "story.upsert_episode",
        }
        or (
            item.command in {"story.upsert_scene", "story.upsert_shot"}
            and (item.payload or {}).get("scene_number") == 1
        )
    ]
    outcome = await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=result.proposal.id,
        apply_input=PartialApplyInput(
            decisions=[ProposalDecision(item_id=item.id, decision="accepted") for item in chosen]
        ),
    )
    assert outcome.failed == []
    counts = await _counts(session, project.id)
    assert counts["documents"] == 1
    assert counts["episodes"] == 1
    assert counts["scenes"] == 1
    assert counts["shots"] == 2

    # Proposal remains pending while pending items exist
    await session.refresh(result.proposal)
    assert result.proposal.status == "pending"

    # Now adopt Scene 2 on the same proposal
    chosen_scene_2 = [
        item
        for item in result.items
        if item.command in {"story.upsert_scene", "story.upsert_shot"}
        and (item.payload or {}).get("scene_number") == 2
    ]
    assert len(chosen_scene_2) > 0
    outcome_2 = await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=result.proposal.id,
        apply_input=PartialApplyInput(
            decisions=[
                ProposalDecision(item_id=item.id, decision="accepted") for item in chosen_scene_2
            ]
        ),
    )
    assert outcome_2.failed == []
    counts_2 = await _counts(session, project.id)
    assert counts_2["scenes"] == 2
    assert counts_2["shots"] == 3

    # Now all items are decided, proposal transitions to applied
    await session.refresh(result.proposal)
    assert result.proposal.status == "applied"


@pytest.mark.asyncio
async def test_stale_episode_apply_fails_closed(session: AsyncSession) -> None:
    project, user = await _seed(session)
    first = await _proposal(session, project, user, f"story-{uuid4().hex}")
    await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=first.proposal.id,
        apply_input=_accept_all(first.items),
    )
    episode = await session.scalar(
        select(Episode).where(
            Episode.project_id == project.id,
            Episode.episode_number == 1,
        )
    )
    assert episode is not None
    second = await _proposal(session, project, user, f"story-{uuid4().hex}")
    episode_item = next(item for item in second.items if item.command == "story.upsert_episode")
    episode.version += 1  # competing canonical write after proposal creation
    await session.flush()

    outcome = await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=second.proposal.id,
        apply_input=PartialApplyInput(
            decisions=[ProposalDecision(item_id=episode_item.id, decision="accepted")]
        ),
    )
    assert outcome.accepted == []
    assert outcome.failed
    assert "stale" in str(outcome.failed[0].get("error")).lower()
    episode_title = await session.scalar(
        select(Episode.title).where(
            Episode.project_id == project.id,
            Episode.episode_number == 1,
        )
    )
    assert episode_title == "双人冲突"


def test_story_proposal_api_create_preview_and_apply(client: TestClient) -> None:
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"story-api-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Story API",
        },
    )
    assert registered.status_code in {200, 201}, registered.text
    csrf = str(client.get("/api/v1/auth/csrf").json()["csrf_token"])
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    created = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": workspace_id,
            "name": "Story API project",
            "aspect_ratio": "16:9",
        },
        headers={CSRF_HEADER: csrf},
    )
    assert created.status_code in {200, 201}, created.text
    project_id = str(created.json()["id"])

    proposal_response = client.post(
        f"/api/v1/projects/{project_id}/story/proposals",
        json={
            "idempotency_key": f"story-api-{uuid4().hex}",
            "brief": "双人冲突",
            "filename": "api-story.md",
            "draft_text": DRAFT,
        },
        headers={CSRF_HEADER: csrf},
    )
    assert proposal_response.status_code == 201, proposal_response.text
    proposal = proposal_response.json()
    operations = proposal["operations"]
    assert operations
    assert proposal["status"] == "pending"

    workspace_before = client.get(f"/api/v1/projects/{project_id}/script")
    assert workspace_before.status_code == 200, workspace_before.text
    assert workspace_before.json()["episodes"] == []

    apply_response = client.post(
        f"/api/v1/projects/{project_id}/story/proposals/{proposal['id']}/apply",
        json={
            "decisions": [
                {"item_id": operation["id"], "decision": "accepted"} for operation in operations
            ]
        },
        headers={CSRF_HEADER: csrf},
    )
    assert apply_response.status_code == 200, apply_response.text
    result = apply_response.json()
    assert result["failed"] == []
    assert len(result["accepted"]) == len(operations)

    workspace_after = client.get(f"/api/v1/projects/{project_id}/script")
    assert workspace_after.status_code == 200, workspace_after.text
    assert workspace_after.json()["document"] is not None
    assert len(workspace_after.json()["episodes"]) == 1
    assert len(workspace_after.json()["episodes"][0]["scenes"]) == 2
    replay = client.post(
        f"/api/v1/projects/{project_id}/story/proposals/{proposal['id']}/apply",
        json={"decisions": [
            {"item_id": operation["id"], "decision": "accepted"} for operation in operations
        ]},
        headers={CSRF_HEADER: csrf},
    )
    assert replay.status_code == 200 and replay.json() == result
    owner = UUID(client.get("/api/v1/auth/me").json()["id"])

    async def check_authoring() -> None:
        async for session in client.app.dependency_overrides[get_session]():
            authored = list(await session.scalars(select(EventLog).where(
                EventLog.project_id == UUID(project_id),
                EventLog.event_type == STORY_CONTENT_AUTHORED_EVENT,
            )))
            assert len(authored) == 6
            for row in authored:
                proof = StoryAuthoredReceipt.model_validate(row.payload)
                assert proof.operation == "manual_story_apply"
                assert row.actor_id == owner and str(proof.proposal_id) == proposal["id"]
                assert proof.target.id == row.aggregate_id and proof.target.version == 1
                assert str(proof.proposal_item_id) in result["accepted"]
                item = await session.get(DirectorProposalItem, proof.proposal_item_id)
                assert item is not None and item.status == "accepted"
                assert proof.input_hash == item.payload["_story_request_fingerprint"]
                assert await session.get(
                    {"episode": Episode, "scene": Scene, "shot": Shot}[proof.target.kind],
                    proof.target.id,
                )
            return
        raise AssertionError("session unavailable")

    asyncio.run(check_authoring())


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["draft", "brief", "filename"])
async def test_story_key_cannot_be_reused_for_a_different_request(
    session: AsyncSession,
    changed: str,
) -> None:
    from app.shared.errors import ConflictError

    project, user = await _seed(session)
    request = dict(
        project_id=project.id,
        actor=user,
        brief="first",
        filename="first.md",
        draft_text=DRAFT,
        idempotency_key="same-request",
    )
    first = await create_story_proposal(session, **request)
    replay = await create_story_proposal(session, **request)
    assert replay.proposal.id == first.proposal.id
    field = {"draft": "draft_text", "brief": "brief", "filename": "filename"}[changed]
    request[field] += " changed"
    with pytest.raises(ConflictError):
        await create_story_proposal(session, **request)


@pytest.mark.asyncio
async def test_story_apply_rejects_edit_session_scope(session: AsyncSession) -> None:
    from app.api.v1.storyboard import apply_project_story_proposal
    from app.shared.errors import NotFoundError

    project, user = await _seed(session)
    result = await create_story_proposal(
        session,
        project_id=project.id,
        actor=user,
        brief="test",
        filename="draft.md",
        draft_text=DRAFT,
        idempotency_key="scope",
    )
    result.proposal.scope_type = "edit_session"
    await session.flush()
    with pytest.raises(NotFoundError):
        await apply_project_story_proposal(
            project_id=project.id,
            proposal_id=result.proposal.id,
            body=PartialApplyInput(
                decisions=[ProposalDecision(item_id=result.items[0].id, decision="accepted")]
            ),
            user=user,
            session=session,
            _csrf=None,
        )


async def test_serial_multi_episode_chinese_draft_has_one_document_and_distinct_episode_scopes(
    session,
):
    project, user = await _seed(session)
    project.work_type = "serial_comic"
    project.planned_episode_count = 3
    await session.flush()

    def draft(number: int) -> str:
        return (
            f"# 第 {number} 集 — 彩灯{number}\n## 场景 1 — 河岸 / 夜间\n"
            "### 镜头 1 — 中景\n画面：点灯\n对白：开始"
        )

    text = draft(1) + "\n" + draft(2)
    result = await create_story_proposal(
        session,
        project_id=project.id,
        actor=user,
        brief="灯会",
        filename="serial.md",
        draft_text=text,
        idempotency_key="serial-multiple",
    )
    assert sum(op.command == "story.set_script_document" for op in result.items) == 1
    shots = [op.payload for op in result.items if op.command == "story.upsert_shot"]
    assert [
        (shot["episode_number"], shot["dialogue"], shot["visual_description"]) for shot in shots
    ] == [(1, "开始", "点灯"), (2, "开始", "点灯")]
    await ProposalService(session, actor=user).partial_apply(
        project=project, proposal_id=result.proposal.id, apply_input=_accept_all(result.items)
    )
    episodes = list(
        await session.scalars(
            select(Episode).where(Episode.project_id == project.id).order_by(Episode.episode_number)
        )
    )
    assert [episode.title for episode in episodes] == ["彩灯1", "彩灯2"]
