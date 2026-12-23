"""Shared MasterRun setup for focused service and PostgreSQL contract tests."""

from __future__ import annotations

import hashlib
from uuid import uuid4

from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.director.agent_sources import AgentSourceBasis
from app.director.assistant_models import DirectorThread
from app.director.complete_film_plan import SCHEMA_VERSION as COMPLETE_FILM_SCHEMA
from app.director.complete_film_plan import CompleteFilmPlanInput
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_plan_contract import PLAN_COMMAND, plan_hash
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.turn_models import DirectorTurn
from sqlalchemy.ext.asyncio import AsyncSession


async def seed_master_run_project(
    session: AsyncSession, *, work_type="serial_comic",
) -> tuple[Project, User, DirectorThread]:
    user = User(
        email=f"master-run-{uuid4().hex}@example.com", display_name="Owner", password_hash="x",
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = await ProjectService(session).create_project(
        work_type=work_type,
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        actor=user,
    )
    thread = DirectorThread(
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        title="机构创作", created_by=user.id,
    )
    session.add(thread)
    await session.flush()
    session.info["selected_workspace_id"] = workspace.id
    return project, user, thread


async def seed_master_run_turn(
    session: AsyncSession, project: Project, user: User, thread: DirectorThread,
    *, kind: str = "agent", thread_id=None,
) -> DirectorTurn:
    turn = DirectorTurn(
        workspace_id=project.workspace_id,
        project_id=project.id,
        actor_id=user.id,
        thread_id=thread.id if thread_id is None else thread_id,
        turn_kind=kind,
        scope_type="project",
        scope_entity_id=project.id,
        request_key=f"turn-{uuid4().hex}",
        context_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
        status="thinking",
    )
    session.add(turn)
    await session.flush()
    return turn


async def seed_master_run_plan_proposal(
    session: AsyncSession, project: Project, user: User, thread: DirectorThread,
):
    proposal = DirectorProposal(
        project_id=project.id, thread_id=thread.id, scope_type="project",
        scope_entity_id=project.id, created_by=user.id,
    )
    session.add(proposal)
    await session.flush()
    return proposal


async def seed_confirmed_film_plan(
    session, *, project, user, thread, run, revision=1, title="已确认的灯会",
):
    """Persist the immutable plan and its accepted decision, without running production."""
    film = CompleteFilmPlanInput.model_validate({
        "title": title,
        "episodes": [{
            "episode_number": number, "title": f"{title} {number}",
            "story_markdown": f"# 第{number}集：灯会\n## 场景1：水巷 / 夜\n"
                              "### 镜头1：全景\n画面：" + "河灯亮起🏮。" * 100,
            "clips": [{
                "source": {"kind": "public_material", "publication_id": str(uuid4()),
                           "publication_item_id": str(uuid4()),
                           "public_asset_link_id": str(uuid4())},
                "duration_seconds": 2, "subtitle": "灯亮了。",
            }],
        } for number in range(1, 13)],
    })
    data = {
        "complete_film": film.model_dump(mode="json"),
        "source_basis": AgentSourceBasis().model_dump(mode="json"),
    }
    digest = plan_hash(COMPLETE_FILM_SCHEMA, data)
    identifier = uuid4()
    proposal = await seed_master_run_plan_proposal(session, project, user, thread)
    decision = DirectorProposalItem(
        id=uuid4(), proposal_id=proposal.id, project_id=project.id, command=PLAN_COMMAND,
        status="accepted",
        payload={"plan_id": str(identifier), "master_run_id": str(run.id), "plan_hash": digest},
    )
    session.add(decision)
    await session.flush()
    plan = DirectorMasterRunPlan(
        id=identifier, project_id=project.id, master_run_id=run.id, revision=revision,
        schema_version=COMPLETE_FILM_SCHEMA, plan_hash=digest, plan_data=data,
        decision_ref=decision.id, created_by_actor_id=user.id,
        created_by_turn_id=run.origin_turn_id,
    )
    session.add(plan)
    await session.flush()
    run.current_plan_id = plan.id
    run.status = "waiting"
    await session.flush()
    return plan, film, decision


def master_plan_payload(run: DirectorMasterRun, **overrides) -> dict[str, object]:
    current_plan = overrides.pop("current_plan", None)
    data: dict[str, object] = {
        "goal": run.goal,
        "flows": [],
        "dependencies": [],
        "completion": [{"rule_id": "all_required_steps_succeeded"}],
        "input_versions": {"research": 1},
        "limits": {"max_model_calls": 4, "max_steps": 6},
        "decision_basis": {
            "expected_run_revision": run.revision,
            "expected_control_epoch": run.control_epoch,
            "current_plan_id": str(run.current_plan_id) if run.current_plan_id else None,
            "current_plan_revision": current_plan.revision if current_plan else None,
        },
    }
    data.update(overrides)
    return data
