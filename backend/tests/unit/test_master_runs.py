"""MasterRun origin binding, immutable plans and control receipts (T06)."""

from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.models import Episode, ScriptDocument, Shot
from app.assets.script_import import parse_script_markdown
from app.contracts.domain_events import MasterRunPlanApplied, MasterRunPlanProposed
from app.contracts.film_story_updates import (
    EpisodeStoryText,
    FilmStoryMember,
    FilmStoryUpdate,
    ShotStoryText,
    film_story_text_hash,
)
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import CompleteFilmDraftGeneration
from app.director.agent_sources import AgentSourceBasis, direct_source_basis
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flow_worker import _advance_complete_film
from app.director.business_flows import DomainFlowObservation
from app.director.complete_film_inputs import require_open_film_generation_slot
from app.director.complete_film_plan import (
    SCHEMA_VERSION as COMPLETE_FILM_SCHEMA,
)
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPlanInput,
    FilmStoryUpdatePreview,
    complete_film_workflows,
    film_episode_key,
    film_media_key,
    read_film_story_members,
)
from app.director.film_revision import FilmPlanSectionInput
from app.director.master_run_film_scope import carry_film_receipts
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunControlReceipt,
    DirectorMasterRunPlan,
)
from app.director.master_runs import PLAN_COMMAND, MasterRunService, plan_hash
from app.director.planned_dispatch import require_planned_execution
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.product_path import claim_media_node_run
from app.production.application.run_facts import ProductionRunFacts
from app.production.service import GraphService
from app.shared.errors import (
    ConflictError,
    NodeRunAlreadyClaimedError,
    NotFoundError,
    ValidationAppError,
)
from app.workbench.shot_service import ShotDesignService
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_planned_node_run
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed(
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


async def _turn(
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


async def _plan_proposal(
    session: AsyncSession, project: Project, user: User, thread: DirectorThread,
):
    proposal = DirectorProposal(
        project_id=project.id, thread_id=thread.id, scope_type="project",
        scope_entity_id=project.id, created_by=user.id,
    )
    session.add(proposal)
    await session.flush()
    return proposal


async def _confirmed_plan_for_read(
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
    proposal = await _plan_proposal(session, project, user, thread)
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


async def test_goal_read_directory_filters_thread_before_paging(session):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    expected = set()
    for _ in range(2):
        origin = await _turn(session, project, user, thread)
        run = await service.create_for_origin_turn(turn_id=origin.id, goal="private goal text")
        expected.add(run.id)
    other = DirectorThread(
        project_id=project.id, scope_type="shot", scope_entity_id=uuid4(), created_by=user.id,
    )
    session.add(other)
    await session.flush()
    for _ in range(5):
        origin = await _turn(session, project, user, other)
        await service.create_for_origin_turn(turn_id=origin.id, goal="other conversation")
    await session.flush()
    first = await service.list_readable_goals(thread_id=thread.id, limit=1)
    second = await service.list_readable_goals(thread_id=thread.id, limit=1, offset=1)
    assert {row.id for row in [*first, *second]} == expected
    assert await service.list_readable_goals(thread_id=thread.id, limit=1, offset=2) == []
    assert await service.list_readable_goals(thread_id=other.id) == []


async def test_confirmed_film_plan_reads_are_bounded_and_do_not_bind_or_execute(session):
    project, user, thread = await _seed(session)
    origin = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal="拍灯会短片")
    plan, film, _ = await _confirmed_plan_for_read(
        session, project=project, user=user, thread=thread, run=run,
    )
    conversation = await _turn(session, project, user, thread)
    conversation.intent_snapshot = {"intent": "conversation"}
    await session.flush()
    watched = (
        DirectorMasterRun, DirectorMasterRunPlan, DirectorMasterRunControlReceipt,
        DirectorTurn, DirectorProposal, DirectorProposalItem, DirectorBusinessFlowInstance,
        NodeRun, ProviderOperation, EventLog,
    )
    before = [await session.scalar(select(func.count()).select_from(model)) for model in watched]
    controls = (run.revision, run.control_epoch, run.status, run.desired_state)
    directory = await service.read_confirmed_film_plan(
        run.id, thread_id=thread.id, model_resolution={}, content_bytes=512,
    )
    assert directory.master_run_id == run.id
    assert directory.page.base.plan_id == plan.id
    assert directory.page.base.plan_revision == plan.revision
    assert directory.page.base.plan_hash == plan.plan_hash
    assert directory.page.base.kind == "accepted"
    assert directory.page.total_items == 12 and directory.page.next_cursor
    assert len(directory.page.items) <= 8
    assert directory.source_basis == AgentSourceBasis()
    request = FilmPlanSectionInput(base=directory.page.base, section="story", episode_number=1)
    fragments = []
    while True:
        result = await service.read_confirmed_film_plan_section(
            run.id, thread_id=thread.id, request=request, model_resolution={}, content_bytes=512,
        )
        assert len(result.page.items) == 1
        assert len(result.page.items[0].fragment.encode()) <= 512
        fragments.append(result.page.items[0].fragment)
        if result.page.next_cursor is None:
            break
        request = request.model_copy(update={"cursor": result.page.next_cursor})
    assert "".join(fragments) == film.episodes[0].story_markdown
    assert conversation.master_run_id is None and conversation.plan_revision is None
    assert (run.revision, run.control_epoch, run.status, run.desired_state) == controls
    assert before == [
        await session.scalar(select(func.count()).select_from(model)) for model in watched
    ]
    assert not session.new and not session.dirty and not session.deleted


async def test_confirmed_film_plan_old_reference_never_switches_to_replacement(session):
    project, user, thread = await _seed(session)
    origin = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal="拍灯会短片")
    old, _, _ = await _confirmed_plan_for_read(
        session, project=project, user=user, thread=thread, run=run,
    )
    directory = await service.read_confirmed_film_plan(
        run.id, thread_id=thread.id, model_resolution={}, content_bytes=512,
    )
    new, _, _ = await _confirmed_plan_for_read(
        session, project=project, user=user, thread=thread, run=run, revision=2, title="新方案",
    )
    run.revision += 1
    await session.flush()
    original = await service.read_confirmed_film_plan_section(
        run.id, thread_id=thread.id, model_resolution={},
        request=FilmPlanSectionInput(
            base=directory.page.base, section="index", cursor=directory.page.next_cursor,
        ),
    )
    assert original.page.base.plan_id == old.id
    directory_text = "".join(
        item.fragment for item in [*directory.page.items, *original.page.items]
    )
    assert "已确认的灯会" in directory_text and "新方案" not in directory_text
    current = await service.read_confirmed_film_plan(
        run.id, thread_id=thread.id, model_resolution={},
    )
    assert current.page.base.plan_id == new.id and run.current_plan_id == new.id
    with pytest.raises(ConflictError):
        await service.read_confirmed_film_plan_section(
            run.id, thread_id=thread.id, model_resolution={},
            request=FilmPlanSectionInput(
                base=current.page.base, section="index", cursor=directory.page.next_cursor,
            ),
        )


@pytest.mark.parametrize("mismatch", [
    "owner", "project", "thread", "plan", "hash", "revision", "pending", "body",
])
async def test_confirmed_film_plan_read_refuses_wrong_identity(session, mismatch):
    project, user, thread = await _seed(session)
    origin = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal="拍灯会短片")
    plan, _, decision = await _confirmed_plan_for_read(
        session, project=project, user=user, thread=thread, run=run,
    )
    directory = await service.read_confirmed_film_plan(
        run.id, thread_id=thread.id, model_resolution={},
    )
    # Seed another owner outside the first request's selected workspace, then
    # restore that original request scope before exercising its denial paths.
    selected_workspace = session.info.pop("selected_workspace_id")
    try:
        other_project, other_user, _ = await _seed(session)
    finally:
        session.info["selected_workspace_id"] = selected_workspace
    read_thread = thread.id
    base = directory.page.base
    if mismatch == "owner":
        service = MasterRunService(session, actor=other_user, project=project)
    elif mismatch == "project":
        service = MasterRunService(session, actor=user, project=other_project)
    elif mismatch == "thread":
        read_thread = uuid4()
    elif mismatch == "plan":
        base = base.model_copy(update={"plan_id": uuid4()})
    elif mismatch == "hash":
        base = base.model_copy(update={"plan_hash": "0" * 64})
    elif mismatch == "revision":
        base = base.model_copy(update={"plan_revision": plan.revision + 1})
    elif mismatch == "body":
        plan.plan_data = {**plan.plan_data, "unconfirmed_change": True}
        await session.flush()
    else:
        decision.status = "pending"
        await session.flush()
    with pytest.raises((NotFoundError, ConflictError)):
        await service.read_confirmed_film_plan_section(
            run.id, thread_id=read_thread, model_resolution={},
            request=FilmPlanSectionInput(base=base, section="story", episode_number=1),
        )


async def test_confirmed_film_plan_checks_source_permission_before_every_page(session, monkeypatch):
    project, user, thread = await _seed(session)
    origin = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal="拍灯会短片")
    await _confirmed_plan_for_read(
        session, project=project, user=user, thread=thread, run=run,
    )
    resolution = {"model_id": "exact-text-model", "connection_revision_id": str(uuid4())}
    revoked = False
    checks = []

    async def require_current_sources(_session, **kwargs):
        assert kwargs["project"] is project and kwargs["actor_id"] == user.id
        assert kwargs["thread_id"] == thread.id and kwargs["model_resolution"] == resolution
        checks.append(kwargs["basis"])
        if revoked:
            raise ValidationAppError("source revoked", details={"code": "SOURCE_USE_BLOCKED"})
        return []

    monkeypatch.setattr("app.director.agent_sources.require_source_basis", require_current_sources)
    directory = await service.read_confirmed_film_plan(
        run.id, thread_id=thread.id, model_resolution=resolution,
    )
    assert checks == [AgentSourceBasis()]
    revoked = True
    for request in (
        FilmPlanSectionInput(base=directory.page.base, section="story", episode_number=1),
        FilmPlanSectionInput(base=directory.page.base, section="index"),
    ):
        with pytest.raises(ValidationAppError) as rejected:
            await service.read_confirmed_film_plan_section(
                run.id, thread_id=thread.id, model_resolution=resolution, request=request,
            )
        assert rejected.value.details["code"] == "SOURCE_USE_BLOCKED"
    assert len(checks) == 3


async def test_confirmed_film_plan_does_not_infer_missing_historical_sources(session):
    project, user, thread = await _seed(session)
    origin = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal="拍灯会短片")
    plan, _, decision = await _confirmed_plan_for_read(
        session, project=project, user=user, thread=thread, run=run,
    )
    plan.plan_data = {key: value for key, value in plan.plan_data.items() if key != "source_basis"}
    plan.plan_hash = plan_hash(plan.schema_version, plan.plan_data)
    decision.payload = {**decision.payload, "plan_hash": plan.plan_hash}
    await session.flush()
    with pytest.raises(ValidationAppError) as rejected:
        await service.read_confirmed_film_plan(run.id, thread_id=thread.id, model_resolution={})
    assert rejected.value.details["code"] == "CONTEXT_SOURCE_UNPROVEN"


async def test_complete_film_requires_exact_source_confirmation_and_preserves_pause(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    from app.director.film_revision import (
        FilmPlanSectionInput,
        FilmRevisionDiff,
        FilmRevisionInput,
        read_film_plan_section,
    )
    from app.director.master_runs import pending_film_basis

    project, user, thread = await _seed(session, work_type="single_comic")
    turn = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="拍灯会短片")
    film = CompleteFilmPlanInput.model_validate({
        "title": "灯会",
        "episodes": [{
            "episode_number": 1, "title": "灯会",
            "story_markdown": "# 第1集：灯会\n## 场景1：水巷 / 夜\n### 镜头1：全景\n画面：灯亮。",
            "clips": [{
                "source": {"kind": "public_material", "publication_id": str(uuid4()),
                           "publication_item_id": str(uuid4()),
                           "public_asset_link_id": str(uuid4())},
                "duration_seconds": 2, "subtitle": "灯亮了。",
            }],
        }],
    })
    # Isolate the confirmation fence from the independently tested media-rights reader.
    version = 1

    async def resolved_timeline(*args, **kwargs):
        return {
            "schema_version": 2,
            "clips": [{"id": "film-clip-1", "source_link_version": version}],
        }

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", resolved_timeline)
    plan, proposal_id = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(),
    )
    assert run.current_plan_id is None
    assert await service._flows().list_for_run(run.id) == []
    assert (await service.complete_film_preview(plan)).max_provider_calls == 0
    version = 2
    decisions = PartialApplyInput(decisions=[ProposalDecision(
        item_id=plan.decision_ref, decision="accepted",
    )])
    proposals = ProposalService(session, actor=user)
    refused = await proposals.partial_apply(
        project=project, proposal_id=proposal_id, apply_input=decisions,
    )
    assert refused.failed and run.current_plan_id is None
    assert await service._flows().list_for_run(run.id) == []

    direction_plan, direction_proposal = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(),
    )
    project_version = project.version
    assert not (await service.complete_film_preview(direction_plan)).input_stale_reasons
    await ProjectService(session).set_creative_direction(
        project_id=project.id, actor=user, expected_profile_version=1,
        direction="克制，避免奇观化", comparison=None,
    )
    assert project.version == project_version
    stale_preview = await service.complete_film_preview(direction_plan)
    assert stale_preview.input_stale_reasons == ["creative_profile_changed"]
    assert stale_preview.story_step.wait_reason == "input_stale"
    refused = await proposals.partial_apply(
        project=project, proposal_id=direction_proposal,
        apply_input=PartialApplyInput(decisions=[ProposalDecision(
            item_id=direction_plan.decision_ref, decision="accepted",
        )]),
    )
    assert refused.failed and run.current_plan_id is None

    new_plan, new_proposal = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(),
    )
    accepted = PartialApplyInput(decisions=[ProposalDecision(
        item_id=new_plan.decision_ref, decision="accepted",
    )])
    for _ in range(2):
        result = await proposals.partial_apply(
            project=project, proposal_id=new_proposal, apply_input=accepted,
        )
        assert result.accepted == [new_plan.decision_ref]
    assert {row.flow_key for row in await service._flows().list_for_run(run.id)} == {
        STORY_FLOW_KEY, film_episode_key(1),
    }
    approved = PlannedExecution(
        project_id=project.id, workspace_id=project.workspace_id, actor_id=user.id,
        master_run_id=run.id, plan_id=new_plan.id, plan_revision=new_plan.revision,
        plan_hash=new_plan.plan_hash, control_epoch=run.control_epoch,
        project_version=project_version, command_key=f"flow:{uuid4()}:1",
    )
    await require_planned_execution(session, approved)
    await ProjectService(session).set_creative_direction(
        project_id=project.id, actor=user, expected_profile_version=2,
        direction="更换叙述视角", comparison=None,
    )
    with pytest.raises(ConflictError) as stale:
        await require_planned_execution(session, approved)
    assert stale.value.details["code"] == "COMPLETE_FILM_INPUT_CHANGED"
    assert run.current_plan_id == new_plan.id
    await service.control(
        run_id=run.id, operation="pause", expected_revision=run.revision, reason="调整字幕",
    )
    revised = film.model_copy(update={"title": "水巷亮灯"})
    [accepted_base] = await service.film_revision_bases(run)
    candidate = await service.propose_complete_film_for_run(
        run_id=run.id, expected_run_revision=run.revision, film=revised, base=accepted_base,
    )
    assert candidate.plan_data["supersedes_plan_id"] == str(new_plan.id)
    assert run.current_plan_id == new_plan.id and run.desired_state == "pause"

    revision_turn = await _turn(session, project, user, thread)
    revision_turn.master_run_id, revision_turn.plan_revision = run.id, new_plan.revision
    pending_base, accepted_base = await service.film_revision_bases(run)
    assert pending_base.kind == "pending" and accepted_base.kind == "accepted"
    revision_turn.intent_snapshot = {
        "intent": "revise_goal", "pending_film_basis": pending_film_basis(run, candidate),
        "film_revision_bases": [
            base.model_dump(mode="json") for base in (pending_base, accepted_base)
        ],
    }
    assert (await service.revision_film_base(revision_turn, accepted_base)).id == new_plan.id
    source = CompleteFilmPlanInput.model_validate(candidate.plan_data["complete_film"])
    page = read_film_plan_section(source, request=FilmPlanSectionInput(
        base=pending_base, section="clips", episode_number=1, clip_ordinal=0,
    ))
    revision = FilmRevisionInput.model_validate({"base": pending_base, "changes": [{
        "kind": "replace_clip", "episode_number": 1, "clip_ordinal": 0,
        "expected_hash": page.items[0].item_hash,
        "clip": {**source.episodes[0].clips[0].model_dump(mode="json"), "subtitle": "灯影入河。"},
    }]})
    updated, _ = await service.propose_complete_film(
        revision_turn, revision=revision, source_basis=AgentSourceBasis(),
    )
    diff = FilmRevisionDiff.model_validate(updated.plan_data["film_revision"])
    assert diff.base == pending_base and "灯影入河。" in diff.changes[0].after.summary
    assert diff.provider_calls.before_total == diff.provider_calls.after_total == 0
    assert run.current_plan_id == new_plan.id and run.desired_state == "pause"
    assert {row.plan_id for row in await service._flows().list_for_run(run.id)} == {new_plan.id}
    with pytest.raises(ConflictError) as invalid_base:
        await service.revision_film_base(revision_turn, pending_base)
    assert invalid_base.value.details["code"] == "MASTER_RUN_PLAN_STALE"


async def test_whole_film_authoring_inherits_the_exact_pending_source_basis(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.director.master_runs import pending_film_basis
    from app.shared.production_source_evidence import MediaContextSourceGrant

    project, actor, thread = await _seed(session, work_type="single_comic")
    origin = await _turn(session, project, actor, thread)
    origin.intent_snapshot = {
        "intent": "create_goal", "vision": {"source_revisions": ["protected"]},
    }
    service = MasterRunService(session, actor=actor, project=project)
    run = await service.create_for_origin_turn(turn_id=origin.id, goal="桥下短片")
    film = CompleteFilmPlanInput.model_validate({
        "title": "桥", "episodes": [{
            "episode_number": 1, "title": "桥",
            "story_markdown": "# 第1集：桥\n## 场景1：桥底\n### 镜头1：远景\n画面：河灯。",
            "clips": [{"source": {
                "kind": "public_material", "publication_id": str(uuid4()),
                "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4()),
            }, "duration_seconds": 2}],
        }],
    })

    async def frozen_timeline(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", frozen_timeline)
    request = {"run_id": run.id, "expected_run_revision": run.revision, "film": film}
    with pytest.raises(ValidationAppError) as unknown_origin:
        await service.propose_complete_film_for_run(**request)
    assert unknown_origin.value.details["code"] == "CONTEXT_SOURCE_UNPROVEN"
    protected_snapshot = origin.intent_snapshot
    origin.intent_snapshot = {"intent": "create_goal"}
    origin.transport_status = "succeeded"
    with pytest.raises(ValidationAppError) as unrecorded_model:
        await service.propose_complete_film_for_run(**request)
    assert unrecorded_model.value.details["code"] == "CONTEXT_SOURCE_UNPROVEN"
    origin.intent_snapshot = protected_snapshot
    assert not await service.list_plans(run.id)

    protected = direct_source_basis(origin, "vision")
    origin.response_summary = {"source_basis": protected.model_dump(mode="json")}
    grant = MediaContextSourceGrant(
        origin_turn_id=origin.id, origin_snapshot_hash=protected.origins[0].snapshot_hash,
        artifact_id=uuid4(), content_hash="a" * 64, input_role="context:0",
        source_revisions={uuid4(): uuid4()},
    )

    async def render_sources(*args, **kwargs):
        assert kwargs["basis"] == protected and kwargs["purpose"] == "render"
        return (grant,)

    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_media_context_sources", render_sources,
    )
    first, _ = await service.propose_complete_film(origin, film=film, source_basis=protected)
    [first_base] = await service.film_revision_bases(run)
    expected = protected.model_dump(mode="json")
    assert first_base.kind == "pending" and first.plan_data["source_basis"] == expected
    assert first.plan_data["render_context_sources"] == [grant.model_dump(mode="json")]
    with pytest.raises(ConflictError) as missing_base:
        await service.propose_complete_film_for_run(**request)
    assert missing_base.value.details["code"] == "MASTER_RUN_PLAN_BASE_REQUIRED"
    with pytest.raises(ConflictError) as wrong_base:
        await service.propose_complete_film_for_run(
            **request, base=first_base.model_copy(update={"plan_hash": "0" * 64}),
        )
    assert wrong_base.value.details["code"] == "MASTER_RUN_PLAN_STALE"
    manual = await service.propose_complete_film_for_run(
        **{**request, "film": film.model_copy(update={"title": "人工整案"})}, base=first_base,
    )
    assert manual.id != first.id and manual.plan_data["source_basis"] == expected
    with pytest.raises(ConflictError) as stale_base:
        await service.propose_complete_film_for_run(**request, base=first_base)
    assert stale_base.value.details["code"] == "MASTER_RUN_PLAN_STALE"

    revise = await _turn(session, project, actor, thread)
    revise.master_run_id = run.id
    revise.intent_snapshot = {
        "intent": "revise_goal", "pending_film_basis": pending_film_basis(run, manual),
    }
    candidate, _ = await service.propose_complete_film(
        revise, film=film.model_copy(update={"title": "导演整案"}),
        source_basis=AgentSourceBasis(),
    )
    assert candidate.plan_data["source_basis"] == expected
    assert run.current_plan_id is None and not await service._flows().list_for_run(run.id)

    # Represent an older persisted candidate whose integrity is known but provenance is missing.
    candidate.plan_data = {
        key: value for key, value in candidate.plan_data.items() if key != "source_basis"
    }
    candidate.plan_hash = plan_hash(candidate.schema_version, candidate.plan_data)
    item = await session.get(DirectorProposalItem, candidate.decision_ref)
    assert item is not None
    item.payload = {**item.payload, "plan_hash": candidate.plan_hash}
    await session.flush()
    [unknown_base] = await service.film_revision_bases(run)
    with pytest.raises(ValidationAppError) as unproven:
        await service.propose_complete_film_for_run(**request, base=unknown_base)
    assert unproven.value.details["code"] == "CONTEXT_SOURCE_UNPROVEN"
    assert len(await service.list_plans(run.id)) == 3 and run.current_plan_id is None


async def test_film_candidate_and_apply_verify_the_same_media_context_grant(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.production import _plan_read
    from app.contracts.egress_preview import EgressPreview, PayloadSummary, SourceEligibility
    from app.contracts.production_film import (
        CompleteFilmGenerationFacts,
        CompleteFilmGenerationPreview,
    )
    from app.shared.production_source_evidence import MediaContextSourceGrant

    project, actor, thread = await _seed(session, work_type="single_comic")
    turn = await _turn(session, project, actor, thread)
    turn.intent_snapshot = {"intent": "create_goal", "research": {"fixture": "approved file"}}
    sources = direct_source_basis(turn, "research")
    service = MasterRunService(session, actor=actor, project=project)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="用研究制作桥边短片")
    binding_id, connection, destination, file_revision = (
        uuid4(), uuid4(), uuid4(), uuid4(),
    )
    film = CompleteFilmPlanInput.model_validate({
        "title": "桥", "episodes": [{
            "episode_number": 1, "title": "桥",
            "story_markdown": "# 第1集：桥\n## 场景1：桥底\n### 镜头1：远景\n画面：河灯。",
            "clips": [{"source": {"kind": "generated_media", "generation_key": "bridge"},
                       "duration_seconds": 2}],
            "generations": [{
                "key": "bridge", "draft_shot": {"scene_number": 1, "shot_number": 1},
                "selection_rule": "approved_plan_technical_selection_v1",
                "execution": {
                    "stage": "image_keyframe", "mode_id": "text_to_image",
                    "requested_binding_id": str(binding_id), "prompt": "河灯",
                    "output": {"aspect_ratio": "9:16"},
                },
            }],
        }],
    })
    grant = MediaContextSourceGrant(
        origin_turn_id=turn.id, origin_snapshot_hash=sources.origins[0].snapshot_hash,
        file_revision_id=file_revision, content_hash="d" * 64,
        input_role="context:0", source_revisions={uuid4(): uuid4()},
    )

    eligible_destination, allowed_sources = False, True
    calls: list[str] = []

    async def frozen_timeline(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    async def freeze_generation(*args, **kwargs):
        calls.append("destination")
        return CompleteFilmGenerationFacts(
            model_id="fixture/image", model_revision="1", binding_id=binding_id,
            connection_revision_id=connection, credential_revision_id=None,
            manifest_hash="e" * 64, wire_fingerprint="f" * 64, effective_prompt="河灯",
            egress=EgressPreview(
                mode="fixture", policy_revision=1, policy_revision_id=None,
                actual_processing_location="external",
                destination_revision_id=destination if eligible_destination else None,
                destination_host="fixture.invalid", purpose="image_generation",
                required_purposes=[], payload_summary=PayloadSummary(), blockers=[],
                source_eligibility=SourceEligibility(
                    allowed=True, status="no_source_inputs", eligibility_fingerprint="a" * 64,
                ),
            ),
        )

    async def freeze_sources(*args, **kwargs):
        calls.append(kwargs.get("purpose", "provider"))
        assert kwargs["basis"] == sources and kwargs["thread_id"] == thread.id
        if not allowed_sources:
            return ()
        return (grant,)

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", frozen_timeline)
    monkeypatch.setattr("app.director.master_run_film_scope.freeze_generation", freeze_generation)
    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_media_context_sources", freeze_sources,
    )
    with pytest.raises(ValidationAppError) as invalid_destination:
        await service.propose_complete_film(turn, film=film, source_basis=sources)
    assert invalid_destination.value.details["code"] == "MEDIA_CONTEXT_DESTINATION_UNAVAILABLE"
    assert calls == ["destination"] and not await service.list_plans(run.id)

    eligible_destination = True
    plan, proposal_id = await service.propose_complete_film(turn, film=film, source_basis=sources)
    facts = CompleteFilmGenerationFacts.model_validate(
        plan.plan_data["generation_facts"][film_media_key(1, "bridge")],
    )
    assert facts.context_sources == (grant,)
    assert calls[-3:] == ["destination", "provider", "render"] and run.current_plan_id is None
    shown = await _plan_read(plan, session, service)
    assert shown.source_evidence_redacted and shown.complete_film is not None
    assert shown.plan_hash == plan.plan_hash == plan_hash(plan.schema_version, plan.plan_data)
    assert shown.plan_data["complete_film"] == film.model_dump(mode="json")
    public_facts = shown.complete_film.episodes[0].generation_facts["bridge"]
    assert type(public_facts) is CompleteFilmGenerationPreview
    assert public_facts.effective_prompt == facts.effective_prompt
    assert "context_sources" not in public_facts.model_dump()
    assert "context_sources" not in public_facts.model_json_schema(
        mode="serialization",
    )["properties"]
    for private_id in (grant.file_revision_id, *grant.source_revisions,
                       *grant.source_revisions.values()):
        assert str(private_id) not in shown.model_dump_json()
    assert plan.plan_data["generation_facts"][film_media_key(1, "bridge")] == facts.model_dump(
        mode="json",
    )

    allowed_sources = False
    decision = PartialApplyInput(decisions=[ProposalDecision(
        item_id=plan.decision_ref, decision="accepted",
    )])
    result = await ProposalService(session, actor=actor).partial_apply(
        project=project, proposal_id=proposal_id, apply_input=decision,
    )
    assert not result.accepted and result.failed[0]["code"] == "MEDIA_CONTEXT_SOURCE_UNAVAILABLE"
    assert calls[-2:] == ["destination", "provider"]
    assert run.current_plan_id is None and not await service._flows().list_for_run(run.id)


def test_complete_film_draft_generation_addresses_story_slot_with_explicit_duration():
    story = (
        "# 第1集：灯会\n## 场景1：水巷 / 夜\n### 镜头1：特写\n"
        "画面：水巷亮灯。\n时长：5"
    )
    film = CompleteFilmPlanInput.model_validate({
        "title": "灯会", "episodes": [{
            "episode_number": 1, "title": "灯会", "story_markdown": story,
            "clips": [{"source": {"kind": "generated_media", "generation_key": "first"},
                       "duration_seconds": 5, "subtitle": "灯亮了。"}],
            "generations": [{
                "key": "first", "draft_shot": {"scene_number": 1, "shot_number": 1},
                "execution": {"stage": "video", "mode_id": "text_to_video",
                              "prompt": "水巷亮灯。", "requested_binding_id": str(uuid4()),
                              "output": {"aspect_ratio": "9:16", "duration_seconds": 5}},
                "selection_rule": "approved_plan_technical_selection_v1",
            }],
        }],
    })
    episode = film.episodes[0]
    parsed = parse_script_markdown(episode.story_markdown)
    generation = episode.generations[0]
    assert parsed.scenes[0].shots[0].duration_seconds == 5
    assert isinstance(generation, CompleteFilmDraftGeneration)
    assert generation.draft_shot.slot == "1:1"
    assert generation.execution.prompt == parsed.scenes[0].shots[0].visual
    existing = episode.model_dump(mode="json")
    scope = CompleteFilmPlanInput.model_validate({"title": film.title, "episodes": [
        {
            **existing,
            "story_markdown": f"{story}\n### 镜头2：远景\n画面：水巷亮灯。\n时长：5",
            "generations": [*existing["generations"], {
                **existing["generations"][0], "key": "second", "after": ["first"],
                "draft_shot": {"scene_number": 1, "shot_number": 2},
            }],
            "clips": [*existing["clips"], {
                **existing["clips"][0],
                "source": {"kind": "generated_media", "generation_key": "second"},
            }],
        },
        {**existing, "episode_number": 2, "story_markdown": story.replace("第1集", "第2集")},
    ]})
    flows, edges = complete_film_workflows(uuid4(), scope)
    assert len(flows) == 6
    assert {"before": film_media_key(1, "first"), "after": film_media_key(1, "second")} in edges
    assert {"before": film_media_key(1, "second"), "after": film_episode_key(1)} in edges
    assert {"before": film_media_key(2, "first"), "after": film_episode_key(1)} not in edges


def test_complete_film_accepts_existing_timeline_scope_without_subtitles():
    clip = {
        "source": {"kind": "public_material", "publication_id": str(uuid4()),
                   "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4())},
        "duration_seconds": 2,
    }
    film = CompleteFilmPlanInput.model_validate({
        "title": "无字幕样片", "episodes": [{
            "episode_number": 1, "title": "样片", "story_markdown": "样片草稿",
            "clips": [clip] * 13,
        }],
    })
    assert not film.episodes[0].expects_subtitles
    assert len(film.episodes[0].clips) == 13


async def test_agent_film_plan_cannot_exceed_declared_new_provider_limit(session: AsyncSession):
    from app.director.agent_proposals import DeliveryPlanProposalInput

    project, user, thread = await _seed(session, work_type="single_comic")
    turn = await _turn(session, project, user, thread)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="画桥")
    outline = {"title": "桥", "episodes": [{
        "episode_number": 1, "title": "桥",
        "story_markdown": "# 第1集：桥\n## 场景1：古桥\n### 镜头1：远景\n画面：古桥",
        "clips": [{"source": {"kind": "generated_media", "generation_key": "still"},
                   "duration_seconds": 2}],
        "generations": [{
            "key": "still", "draft_shot": {"scene_number": 1, "shot_number": 1},
            "execution": {"stage": "image_keyframe", "mode_id": "text_to_image",
                          "prompt": "古桥", "requested_binding_id": str(uuid4()),
                          "output": {"aspect_ratio": "9:16"}},
            "selection_rule": "approved_plan_technical_selection_v1",
        }],
    }]}
    proposed = DeliveryPlanProposalInput.model_validate({"complete_film": outline})
    with pytest.raises(ValidationAppError) as over_limit:
        await service.propose_complete_film(
            turn, film=proposed.complete_film, max_provider_calls=proposed.max_provider_calls,
            source_basis=AgentSourceBasis(),
        )
    assert over_limit.value.details["code"] == "FLOW_PRODUCTION_LIMIT"
    assert await service.list_plans(run.id) == [] and run.current_plan_id is None
    assert await service._flows().list_for_run(run.id) == []


def test_complete_film_first_frame_follows_same_shot_and_replans_changed_source():
    shot = {"scene_number": 1, "shot_number": 1}
    binding = str(uuid4())
    frame = {
        "key": "keyframe", "draft_shot": shot,
        "execution": {"stage": "image_keyframe", "mode_id": "text_to_image",
                      "prompt": "灯笼", "requested_binding_id": binding,
                      "output": {"aspect_ratio": "9:16"}},
        "selection_rule": "approved_plan_technical_selection_v1",
    }
    video = {
        "key": "video", "draft_shot": shot, "first_frame": {"generation_key": "keyframe"},
        "execution": {"stage": "video", "mode_id": "first_frame", "prompt": "灯笼",
                      "requested_binding_id": binding,
                      "output": {"aspect_ratio": "9:16", "duration_seconds": 5}},
        "selection_rule": "approved_plan_technical_selection_v1",
    }
    episode = {
        "episode_number": 1, "title": "灯会", "story_markdown": "灯笼",
        "clips": [{"source": {"kind": "generated_media", "generation_key": "video"},
                   "duration_seconds": 5}],
        "generations": [video, frame],
    }
    film = CompleteFilmPlanInput.model_validate({"title": "灯会", "episodes": [episode]})
    frame_key, video_key = film_media_key(1, "keyframe"), film_media_key(1, "video")
    _, edges = complete_film_workflows(uuid4(), film)
    assert {"before": frame_key, "after": video_key} in edges
    assert {"before": video_key, "after": film_episode_key(1)} in edges
    with pytest.raises(ValueError, match="同一镜头"):
        CompleteFilmPlanInput.model_validate({"title": "灯会", "episodes": [{
            **episode, "generations": [video, {**frame, "draft_shot": {**shot, "shot_number": 2}}],
        }]})
    prior = {
        key: {"generate_media": {"node_run_id": str(uuid4())}}
        for key in (frame_key, video_key)
    }
    changed_frame = {
        **frame, "execution": {**frame["execution"], "requested_binding_id": str(uuid4())},
    }
    replacement = CompleteFilmPlanInput.model_validate({"title": "灯会", "episodes": [{
        **episode, "generations": [video, changed_frame],
    }]})
    carried, _ = carry_film_receipts(
        replacement, film, prior, {frame_key: {}, video_key: {}},
    )
    assert frame_key not in carried and video_key not in carried


@pytest.mark.parametrize(
    ("frame_status", "image_input_changed", "frame_body_changed", "expected_new"),
    [
        ("adopted", False, False, 1),
        ("adopted", True, False, 2),
        ("adopted", False, True, 2),
        ("not_formal", False, False, None),
        ("unknown_submission", False, False, None),
    ],
)
def test_replan_reuses_only_an_unchanged_formal_keyframe_for_the_new_video(
    frame_status, image_input_changed, frame_body_changed, expected_new,
):
    shot = {"scene_number": 1, "shot_number": 1}
    binding = str(uuid4())
    plan_story = "# Episode {} — Fair\n## Scene 1 — Canal\n### Shot 1 — wide\nVisual: Lantern"
    frame = {
        "key": "frame", "draft_shot": shot,
        "execution": {"stage": "image_keyframe", "mode_id": "text_to_image", "prompt": "Lantern",
                      "requested_binding_id": binding, "output": {"aspect_ratio": "9:16"}},
        "selection_rule": "approved_plan_technical_selection_v1",
    }
    video = {
        "key": "video", "draft_shot": shot, "first_frame": {"generation_key": "frame"},
        "execution": {"stage": "video", "mode_id": "first_frame", "prompt": "Slow push",
                      "requested_binding_id": binding,
                      "output": {"aspect_ratio": "9:16", "duration_seconds": 3}},
        "selection_rule": "approved_plan_technical_selection_v1",
    }
    first = {
        "episode_number": 1, "title": "One", "story_markdown": plan_story.format(1),
        "generations": [frame, video],
        "clips": [{"source": {"kind": "generated_media", "generation_key": "video"},
                   "duration_seconds": 3}],
    }
    second = {
        "episode_number": 2, "title": "Two", "story_markdown": plan_story.format(2),
        "clips": [{"source": {"kind": "public_material", "publication_id": str(uuid4()),
                              "publication_item_id": str(uuid4()),
                              "public_asset_link_id": str(uuid4())}, "duration_seconds": 3}],
    }
    old = CompleteFilmPlanInput.model_validate({"title": "Fair", "episodes": [first, second]})
    new = CompleteFilmPlanInput.model_validate({"title": "Fair", "episodes": [{
        **first, "generations": [
            {**frame, "execution": {**frame["execution"], "requested_binding_id": str(uuid4())}}
            if frame_body_changed else frame,
            {**video, "execution": {**video["execution"], "prompt": "Pan across the light"}},
        ],
    }, second]})
    shot_id, second_shot_id = uuid4(), uuid4()
    first_id, scene_id = uuid4(), uuid4()
    text = ShotStoryText(kind="shot", visual_description="Lantern", dialogue="Old line",
                         image_prompt="Lantern", video_prompt="Slow push")
    change = FilmStoryUpdatePreview(
        episode_number=1, scene_number=1, shot_number=1, before_text=text,
        before=FilmStoryMember(kind="shot", episode_id=first_id, scene_id=scene_id,
                               shot_id=shot_id, version=4, text_hash=film_story_text_hash(text)),
        after=text.model_copy(update={
            "dialogue": "New line", "video_prompt": "Pan across the light",
            "image_prompt": "New image" if image_input_changed else text.image_prompt,
        }),
    )
    frame_key, video_key = film_media_key(1, "frame"), film_media_key(1, "video")
    frame_receipt = {"generate_media": {"node_run_id": str(uuid4()), "status": frame_status}}
    if frame_status == "adopted":
        frame_receipt["adopt_media"] = {
            "shot_id": str(shot_id), "shot_version": 3, "artifact_id": str(uuid4()),
            "artifact_hash": "a" * 64,
        }
    sibling = {"save_edit": {"edit_session_id": str(uuid4())},
               "queue_export": {"node_run_id": str(uuid4())},
               "deliver": {"artifact_id": str(uuid4())}}
    story_hashes = {str(number): hashlib.sha256(plan_story.format(number).encode()).hexdigest()
                    for number in (1, 2)}
    committed = {
        STORY_FLOW_KEY: {"apply_story": {"episodes": {
            str(part): {"episode_draft_hash": story_hashes[str(part)],
                        "shot_versions": {str(identity): 2}, "shot_slots": {"1:1": str(identity)}}
            for part, identity in ((1, shot_id), (2, second_shot_id))
        }}},
        frame_key: frame_receipt,
        film_episode_key(2): sibling,
    }
    if frame_status == "adopted":
        committed[video_key] = {
            "generate_media": {"node_run_id": str(uuid4())},
            "adopt_media": {"shot_id": str(shot_id), "shot_version": 4},
        }
    facts = {frame_key: {"wire_fingerprint": "b" * 64}, video_key: {}}
    if expected_new is None:
        with pytest.raises(ConflictError) as occupied:
            carry_film_receipts(
                new, old, committed, facts, story_updates=[change],
            )
        assert occupied.value.details["code"] == "COMPLETE_FILM_INPUT_CHANGED"
        assert frame_receipt["generate_media"]["status"] == frame_status
        return
    carried, frozen = carry_film_receipts(
        new, old, committed, facts, story_updates=[change],
    )
    assert carried[film_episode_key(2)] == sibling
    assert video_key not in carried
    new_calls = sum("generate_media" not in carried.get(key, {}) for key in (frame_key, video_key))
    assert new_calls == expected_new
    if expected_new == 1:
        assert carried[frame_key] == frame_receipt and frozen[frame_key] == facts[frame_key]


@pytest.mark.parametrize("continue_after_apply", [False, True])
async def test_formal_revision_is_frozen_until_the_existing_story_flow_applies(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, continue_after_apply: bool,
) -> None:
    from app.api.schemas.storyboard import (
        ShotCanvasUpdateBody,
    )
    from app.api.v1.storyboard import (
        update_shot_canvas,
    )

    project, owner, thread = await _seed(session)
    turn = await _turn(session, project, owner, thread)
    service = MasterRunService(session, actor=owner, project=project)
    flows, proposals = service._flows(), ProposalService(session, actor=owner)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="交付两集灯会")
    clip = {"source": {"kind": "public_material", "publication_id": str(uuid4()),
                      "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4())},
            "duration_seconds": 2}
    film = CompleteFilmPlanInput.model_validate({"title": "灯会", "episodes": [
        {"episode_number": number, "title": f"第{number}集", "clips": [clip],
         "story_markdown": f"# 第{number}集：灯会\n## 场景1：水巷\n### 镜头1：远景\n画面：灯亮。"}
        for number in (1, 2)
    ]})

    async def resolved_timeline(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", resolved_timeline)

    async def accept(plan, proposal_id, *, continuing=False):
        return await proposals.partial_apply(
            project=project, proposal_id=proposal_id,
            apply_input=PartialApplyInput(
                decisions=[ProposalDecision(item_id=plan.decision_ref, decision="accepted")],
                continue_after_apply=continuing,
            ),
        )

    async def apply_story(plan) -> dict:
        instance = next(row for row in await flows.list_for_run(run.id)
                        if row.plan_id == plan.id and row.flow_key == STORY_FLOW_KEY)
        await _advance_complete_film(
            session, actor=owner, project=project, service=flows, instance=instance,
            execute_step=execute_complete_film_step,
        )
        return (await flows.complete_film_receipts(instance.id))["apply_story"]

    original, original_proposal = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(),
    )
    assert (await accept(original, original_proposal)).accepted == [original.decision_ref]
    original_story = await apply_story(original)
    first = original_story["episodes"]["1"]
    second = original_story["episodes"]["2"]
    shot_id = UUID(first["shot_slots"]["1:1"])
    await update_shot_canvas(
        project_id=project.id, shot_id=shot_id, user=owner, session=session, _csrf=None,
        body=ShotCanvasUpdateBody(
            expected_version=first["shot_versions"][str(shot_id)],
            visual_description="Owner saves this close-up", dialogue="", shot_type="wide",
            camera_move="static",
        ),
    )
    states = await read_film_story_members(
        session, project_id=project.id, episode_id=UUID(first["episode_id"]), lock=False,
    )
    shot = next(state for state in states if state.member.kind == "shot")
    episode = next(state for state in states if state.member.kind == "episode")
    assert isinstance(shot.text, ShotStoryText)
    assert isinstance(episode.text, EpisodeStoryText)
    changed = film.model_copy(update={"story_updates": [
        FilmStoryUpdate(
            before=shot.member, after=shot.text.model_copy(update={"dialogue": "夜色刚刚亮。"}),
        ),
        FilmStoryUpdate(
            before=episode.member, after=episode.text.model_copy(update={"title": "水巷亮灯"}),
        ),
    ]})
    await service.control(run_id=run.id, operation="pause", expected_revision=run.revision)
    rev, epoch = run.revision, run.control_epoch
    [base] = await service.film_revision_bases(run)
    requested, renamed = changed.story_updates
    forged = changed.model_copy(update={"story_updates": [requested.model_copy(update={
        "before": requested.before.model_copy(update={"text_hash": "f" * 64}),
    }), renamed]})
    with pytest.raises(ConflictError) as stale:
        await service.propose_complete_film_for_run(
            run_id=run.id, expected_run_revision=run.revision, film=forged, base=base,
        )
    assert stale.value.details["code"] == "COMPLETE_FILM_PLAN_STALE"
    candidate = await service.propose_complete_film_for_run(
        run_id=run.id, expected_run_revision=run.revision, film=changed, base=base,
    )
    preview = await service.complete_film_preview(candidate)
    assert preview is not None and preview.input_stale_reasons == []
    assert preview.episodes[0].story_updates[0].before == shot.member
    assert preview.episodes[1].story_updates == []
    assert preview.episodes[1].story_markdown == film.episodes[1].story_markdown
    assert preview.episodes[0].title == "水巷亮灯"
    assert preview.episodes[0].story_markdown.startswith("# Episode 1 — 水巷亮灯")
    assert "Owner saves this close-up" in preview.episodes[0].story_markdown
    assert "夜色刚刚亮。" in preview.episodes[0].story_markdown
    row = await session.get(Shot, shot.member.entity_id)
    assert row is not None and row.dialogue == "" and row.version == shot.member.version
    assert run.current_plan_id == original.id
    assert await session.scalar(select(func.count(ScriptDocument.id))) == 1
    decision = await session.get(DirectorProposalItem, candidate.decision_ref)
    assert decision is not None
    accepted = await accept(candidate, decision.proposal_id, continuing=continue_after_apply)
    assert accepted.accepted == [candidate.decision_ref], accepted.failed
    assert (run.revision, run.control_epoch) == (rev + 1, epoch + 1)
    replay = await accept(candidate, decision.proposal_id, continuing=continue_after_apply)
    assert replay == accepted and (run.revision, run.control_epoch) == (rev + 1, epoch + 1)
    with pytest.raises(ConflictError):
        await accept(candidate, decision.proposal_id, continuing=not continue_after_apply)
    assert row.dialogue == "" and row.version == shot.member.version
    if continue_after_apply:
        assert (run.status, run.desired_state) == ("waiting", "run")
    else:
        assert (run.status, run.desired_state) == ("paused", "pause")
        await service.control(run_id=run.id, operation="resume", expected_revision=run.revision)
    updated = await apply_story(candidate)
    assert updated["episodes"]["2"] == second
    assert updated["episodes"]["1"]["shot_slots"] == first["shot_slots"]
    await session.refresh(row)
    assert row.dialogue == "夜色刚刚亮。" and row.version == shot.member.version + 1
    assert row.visual_description == "Owner saves this close-up"
    new_doc = await session.get(ScriptDocument, UUID(updated["document"]["script_document_id"]))
    assert new_doc is not None
    assert new_doc.raw_text == CompleteFilmPlanInput.model_validate(
        candidate.plan_data["complete_film"],
    ).combined_story
    live_episode = await session.get(Episode, episode.member.entity_id)
    assert live_episode is not None and live_episode.title == preview.episodes[0].title
    assert await apply_story(candidate) == updated
    assert await session.scalar(select(func.count(ScriptDocument.id))) == 2


async def test_complete_film_serial_story_receipt_unlocks_both_episode_instances(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    project, user, thread = await _seed(session)
    turn = await _turn(session, project, user, thread)
    scope = MasterRunService(
        session, actor=user, project=project, run_production=ProductionRunFacts(session),
    )
    run = await scope.create_for_origin_turn(turn_id=turn.id, goal="交付两集灯会短片")
    clip = {
        "source": {"kind": "public_material", "publication_id": str(uuid4()),
                   "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4())},
        "duration_seconds": 2,
    }
    film = CompleteFilmPlanInput.model_validate({"title": "灯会", "episodes": [
        {"episode_number": number, "title": f"第{number}集", "clips": [clip],
         "story_markdown": f"# 第{number}集：灯会\n## 场景1：水巷\n### 镜头1：远景\n画面：灯亮。"}
        for number in (1, 2)
    ]})

    async def resolved_timeline(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", resolved_timeline)
    plan, proposal_id = await scope.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(),
    )
    result = await ProposalService(session, actor=user).partial_apply(
        project=project, proposal_id=proposal_id,
        apply_input=PartialApplyInput(decisions=[ProposalDecision(
            item_id=plan.decision_ref, decision="accepted",
        )]),
    )
    assert not result.failed
    flows = scope._flows()
    assert run.status == "waiting" and await scope.activity(run) == ("running", None)
    assert [row.id for row in await scope.list_runs(status="running")] == [run.id]
    assert not await scope.list_runs(status="waiting")
    instances = {row.flow_key: row for row in await flows.list_for_run(run.id)}
    for number in (1, 2):
        instance = instances[film_episode_key(number)]
        assert await flows.complete_film_predecessors(plan, instance) is None
    story = instances[STORY_FLOW_KEY]
    for _ in range(2):
        await _advance_complete_film(
            session, actor=user, project=project, service=flows, instance=story,
            execute_step=execute_complete_film_step,
        )
    assert story.status == "succeeded"
    assert await session.scalar(select(func.count(ScriptDocument.id))) == 1
    numbers = await session.scalars(select(Episode.episode_number).order_by(Episode.episode_number))
    assert list(numbers) == [1, 2]
    for number in (1, 2):
        instance = instances[film_episode_key(number)]
        predecessors = await flows.complete_film_predecessors(plan, instance)
        assert predecessors is not None
        assert set(predecessors) == {STORY_FLOW_KEY}
        receipt = predecessors[STORY_FLOW_KEY]["apply_story"]["episodes"][str(number)]
        assert receipt["episode_number"] == number and set(receipt["shot_slots"]) == {"1:1"}

    first = instances[film_episode_key(1)]
    second = instances[film_episode_key(2)]
    first_steps = {step.step_key: step for step in await flows.steps(first.id)}
    second_steps = {step.step_key: step for step in await flows.steps(second.id)}
    first_steps["save_edit"].status = "waiting_user"
    first_steps["save_edit"].wait_reason = "WORK_REVIEW_REQUIRED"
    second_steps["save_edit"].status = "waiting_user"
    second_steps["save_edit"].wait_reason = "WORK_MEDIA_AUTHORIZATION_REQUIRED"
    await session.flush()
    assert await scope.activity(run) == ("waiting", "review_required")

    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        template_key="activity-fixture", created_by=user.id,
        definition={"nodes": [{"key": "video", "type": "video"}], "edges": []},
    )
    version = graph.current_version_id
    assert version is not None
    nodes = await graphs.materialize_definition(version_id=version)
    queued_step = first_steps["queue_export"]
    approved = PlannedExecution(
        project_id=project.id, workspace_id=project.workspace_id, actor_id=user.id,
        master_run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
        plan_hash=plan.plan_hash, control_epoch=run.control_epoch, project_version=project.version,
        command_key=f"flow:{queued_step.id}:1",
    )
    node = NodeRun(
        project_id=project.id, graph_version_id=version, graph_node_id=nodes.nodes["video"].id,
        idempotency_key=f"activity:{uuid4()}", input_hash="a" * 64,
        input_snapshot={"planned_execution": approved.model_dump(mode="json")},
        status="queued", created_by=user.id,
    )
    session.add(node)
    first_steps["save_edit"].status = "succeeded"
    await session.flush()
    first_story = (await flows.complete_film_receipts(story.id))["apply_story"]["episodes"]["1"]
    await flows.record_domain_observation(
        run=run, instance=first, step=queued_step,
        observation=DomainFlowObservation(
            "succeeded", evidence={"node_run_id": str(node.id), "story": first_story},
        ),
    )
    assert await scope.activity(run) == ("waiting", "authorization_required")
    revision = run.revision
    await claim_media_node_run(session, node_run_id=node.id)
    with pytest.raises(NodeRunAlreadyClaimedError):
        await claim_media_node_run(session, node_run_id=node.id)
    node.status = "queued"
    node.started_at = None
    await session.flush()
    await claim_media_node_run(session, node_run_id=node.id)
    assert await scope.activity(run) == ("running", None)
    assert run.status == "waiting" and run.revision == revision
    starts = await session.scalars(select(EventLog).where(
        EventLog.event_type == "execution_started",
    ))
    assert [event.aggregate_id for event in starts] == [node.id]
    await require_planned_node_run(session, node)
    shot_id = first_story["shot_slots"]["1:1"]
    await ShotDesignService(session).update_shot_design(
        project_id=project.id, shot_id=UUID(shot_id), actor=user,
        expected_version=first_story["shot_versions"][shot_id], image_prompt="灯笼改用侧光",
    )
    with pytest.raises(ConflictError) as stale_render:
        await require_planned_node_run(session, node)
    assert stale_render.value.details["code"] == "COMPLETE_FILM_INPUT_CHANGED"
    preview = await scope.complete_film_preview(plan)
    assert preview.input_stale_reasons == ["story_changed"]
    first_preview = {step.key: step for step in preview.episodes[0].steps}
    second_preview = {step.key: step for step in preview.episodes[1].steps}
    assert first_preview["queue_export"].receipt["node_run_id"] == str(node.id)
    assert first_preview["deliver"].wait_reason == "input_stale"
    assert second_preview["save_edit"].wait_reason == "WORK_MEDIA_AUTHORIZATION_REQUIRED"
    assert second_preview["queue_export"].wait_reason is None

    node.status = "failed"
    session.add(ProviderOperation(
        node_run_id=node.id, operation_kind="video.generate", purpose="primary",
        actual_provider="fixture", actual_model="fixture", request_fingerprint="a" * 64,
        status="unknown_submission",
    ))
    await session.flush()
    assert await scope.activity(run) == ("waiting", "unknown_submission")
    await scope.control(run_id=run.id, operation="pause", expected_revision=revision)
    assert await scope.activity(run) == ("paused", "user_decision")
    [accepted_base] = await scope.film_revision_bases(run)
    replacement = await scope.propose_complete_film_for_run(
        run_id=run.id, expected_run_revision=run.revision, film=film, base=accepted_base,
    )
    replacement_story = replacement.plan_data["carried_receipts"][STORY_FLOW_KEY]["apply_story"]
    assert replacement_story["episodes"]["1"]["shot_versions"][shot_id] == (
        first_story["shot_versions"][shot_id] + 1
    )
    assert replacement_story["episodes"]["2"] == (
        await flows.complete_film_receipts(story.id)
    )["apply_story"]["episodes"]["2"]
    assert not (await scope.complete_film_preview(replacement)).input_stale_reasons
    assert (await flows.complete_film_receipts(first.id))["queue_export"]["story"] == first_story


def _plan(run: DirectorMasterRun, **overrides) -> dict[str, object]:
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


@pytest.mark.parametrize("completion", [
    [],
    [{"rule_id": "all_required_steps_succeeded", "satisfied": True}],
])
def test_plan_completion_accepts_only_registered_flow_rules(completion):
    basis = {"expected_run_revision": 1, "expected_control_epoch": 0,
             "current_plan_id": None, "current_plan_revision": None}
    with pytest.raises(ValidationAppError) as refused:
        MasterRunService.validate_plan_data({
            "goal":"Film", "flows":[], "dependencies":[], "completion":completion,
            "input_versions":{}, "limits":{}, "decision_basis":basis,
        })
    assert refused.value.details["code"] == "MASTER_RUN_COMPLETION_SHAPE"


@pytest.mark.parametrize(
    "completion,flows",
    [
        (
            [{
                "rule_id": "project_delivery_ready_v1", "work_type": "serial_comic",
                "planned_episode_count": 2,
                "output_slot": {
                    "flow_key": "episode_delivery", "step_key": "collect_exports",
                    "field": "episode_exports",
                },
            }],
            [],
        ),
        ([{"rule_id": "episode_export_ready_v1", "target": {"episode_id": str(uuid4())}}], []),
        (
            [{"rule_id": "business_flow_completed_v1"}],
            [{"definition_key": "story_development_v1"}],
        ),
    ],
)
def test_plan_writer_refuses_retired_film_rules_or_definitions(completion, flows):
    with pytest.raises(ConflictError) as refused:
        MasterRunService.validate_plan_data(
            {
                "goal": "Deliver",
                "flows": flows,
                "dependencies": [],
                "input_versions": {},
                "limits": {},
                "decision_basis": {
                    "expected_run_revision": 1,
                    "expected_control_epoch": 0,
                    "current_plan_id": None,
                    "current_plan_revision": None,
                },
                "completion": completion,
            }
        )
    assert refused.value.details["code"] == "FILM_PLAN_RETIRED"


async def test_only_a_thread_bound_agent_turn_can_originate_one_goal(session: AsyncSession):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    workflow_turn = await _turn(session, project, user, thread, kind="workflow")
    with pytest.raises(ValidationAppError) as refused:
        await service.create_for_origin_turn(turn_id=workflow_turn.id, goal="研究古城")
    assert refused.value.details["code"] == "MASTER_RUN_ORIGIN_KIND"
    threadless = await _turn(session, project, user, thread, thread_id=None)
    threadless.thread_id = None
    await session.flush()
    with pytest.raises(ValidationAppError):
        await service.create_for_origin_turn(turn_id=threadless.id, goal="研究古城")
    assert await session.scalar(select(func.count(DirectorMasterRun.id))) == 0

    turn = await _turn(session, project, user, thread)
    turn.request_summary = {"request": {"intent": "create_goal", "content": "整理古城灯会资料"}}
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="  整理古城灯会资料  ")
    assert run.goal == "整理古城灯会资料"
    assert run.status == "planning" and run.revision == 1 and run.control_epoch == 0
    assert run.source_thread_id == thread.id and run.origin_turn_id == turn.id
    assert run.origin_turn_kind == "agent"
    assert (await session.get(DirectorTurn, turn.id)).master_run_id == run.id
    # Replaying the same origin returns the binding; a different goal cannot rebind.
    run.goal = "调整后的古城任务"
    assert (await service.create_for_origin_turn(
        turn_id=turn.id, goal="整理古城灯会资料"
    )).goal == "调整后的古城任务"
    with pytest.raises(ConflictError) as rebound:
        await service.create_for_origin_turn(turn_id=turn.id, goal="调整后的古城任务")
    assert rebound.value.details["code"] == "MASTER_RUN_ORIGIN_REBOUND"
    # Ordinary conversation (a turn without create_goal) never creates a run.
    await _turn(session, project, user, thread)
    assert await session.scalar(select(func.count(DirectorMasterRun.id))) == 1


async def test_plan_candidates_are_immutable_hash_deduplicated_and_do_not_advance_the_run(
    session: AsyncSession,
):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    turn = await _turn(session, project, user, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="拍一支灯会宣传片")
    proposal = await _plan_proposal(session, project, user, thread)
    basis = _plan(run)
    plan = await service.append_plan(
        run_id=run.id, proposal_id=proposal.id, plan_data=basis, created_by_turn_id=turn.id,
    )
    assert plan.revision == 1
    assert plan.plan_hash == plan_hash(plan.schema_version, basis)
    assert len(plan.plan_hash) == 64
    # A candidate plan never advances the accepted business state.
    refreshed = await session.get(DirectorMasterRun, run.id)
    await session.refresh(refreshed)
    assert refreshed.revision == 1 and refreshed.current_plan_id is None
    assert refreshed.status == "planning"
    assert (await session.get(DirectorTurn, turn.id)).plan_revision == 1
    # The same content returns the original row instead of a second revision.
    assert (await service.append_plan(
        run_id=run.id, proposal_id=proposal.id, plan_data=basis,
    )).id == plan.id
    # A stale basis (a different revision isn't observed state) is refused.
    stale = _plan(refreshed)
    stale["decision_basis"]["expected_run_revision"] = 99
    with pytest.raises(ConflictError) as refused:
        await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=stale)
    assert refused.value.details["code"] == "MASTER_RUN_PLAN_STALE"
    # Unknown top-level fields are rejected instead of silently stored.
    broken = _plan(refreshed)
    broken["freeform_sql"] = "select 1"
    with pytest.raises(ValidationAppError):
        await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=broken)
    # The decision reference must be this project's typed plan item.
    other_proposal = await _plan_proposal(session, project, user, thread)
    session.add(DirectorProposalItem(
        proposal_id=other_proposal.id, project_id=project.id,
        command="story.upsert_episode", status="pending", payload={},
    ))
    await session.flush()
    with pytest.raises(ValidationAppError):
        await service.append_plan(
            run_id=run.id, proposal_id=other_proposal.id, plan_data=_plan(refreshed),
        )
    events = list(await session.scalars(select(EventLog)))
    assert any(
        event.event_type == "master_run_plan_proposed"
        and isinstance(event.payload, dict)
        and event.payload["notice"]["kind"] == MasterRunPlanProposed.model_fields["kind"].default
        for event in events
    )


async def test_plan_apply_advances_pointer_epoch_and_revision_with_cas(session: AsyncSession):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    turn = await _turn(session, project, user, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="拍一支灯会宣传片")
    proposal = await _plan_proposal(session, project, user, thread)
    plan = await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=_plan(run))
    await session.refresh(run)
    assert await service.apply_plan(
        decision_ref=plan.decision_ref, expected_plan_hash=plan.plan_hash,
        run_id=run.id, plan_id=plan.id, expected_revision=1, expected_control_epoch=0,
    )
    await session.refresh(run)
    assert run.current_plan_id == plan.id
    assert run.revision == 2 and run.control_epoch == 1
    assert run.status == "waiting" and run.wait_reason == "production_pending"
    applied = [
        event for event in await session.scalars(select(EventLog))
        if event.payload.get("notice", {}).get("kind") == "master_run_plan_applied"
    ]
    assert applied and applied[0].payload["notice"]["applied_run_revision"] == 2
    assert MasterRunPlanApplied.model_fields["kind"].default == "master_run_plan_applied"
    with pytest.raises(ConflictError) as stale_epoch:
        await service.apply_plan(
            decision_ref=plan.decision_ref, expected_plan_hash=plan.plan_hash,
            run_id=run.id, plan_id=plan.id, expected_revision=2, expected_control_epoch=0,
        )
    assert stale_epoch.value.details["code"] == "MASTER_RUN_EPOCH_CONFLICT"
    # A later accepted plan may replace the pointer, but never move it backwards.
    # Each candidate plan owns exactly one typed decision item (UNIQUE decision_ref).
    second_proposal = await _plan_proposal(session, project, user, thread)
    second = await service.append_plan(
        run_id=run.id, proposal_id=second_proposal.id, plan_data=_plan(run, current_plan=plan),
    )
    assert second.revision == 2
    await service.apply_plan(
        decision_ref=second.decision_ref, expected_plan_hash=second.plan_hash,
        run_id=run.id, plan_id=second.id, expected_revision=2, expected_control_epoch=1,
    )
    await session.refresh(run)
    with pytest.raises(ConflictError) as backwards:
        await service.apply_plan(
            decision_ref=plan.decision_ref, expected_plan_hash=plan.plan_hash,
            run_id=run.id, plan_id=plan.id,
            expected_revision=run.revision, expected_control_epoch=run.control_epoch,
        )
    assert backwards.value.details["code"] == "MASTER_RUN_PLAN_SUPERSEDED"


async def test_confirmation_rechecks_content_when_both_hash_fields_agree(session: AsyncSession):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    turn = await _turn(session, project, user, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="核对保存的候选")
    proposal = await _plan_proposal(session, project, user, thread)
    plan = await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=_plan(run))
    # Simulate an inconsistent saved snapshot in the isolated SQLite fixture.
    plan.plan_data = {**plan.plan_data, "limits": {"max_steps": 99}}
    await session.flush()
    with pytest.raises(ConflictError) as refused:
        await service.apply_plan(
            run_id=run.id, plan_id=plan.id, decision_ref=plan.decision_ref,
            expected_plan_hash=plan.plan_hash, expected_revision=1, expected_control_epoch=0,
        )
    assert refused.value.details["code"] == "MASTER_RUN_PLAN_DECISION"
    assert (run.current_plan_id, run.revision, run.control_epoch) == (None, 1, 0)


async def test_planned_dispatch_fences_pending_pause_resume_and_changed_project(
    session: AsyncSession,
) -> None:
    project, actor, thread = await _seed(session)
    service = MasterRunService(session, actor=actor, project=project)
    turn = await _turn(session, project, actor, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="完成一条批准的制作任务")
    proposal = await _plan_proposal(session, project, actor, thread)
    plan = await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=_plan(run))
    scope = PlannedExecution(
        project_id=project.id,
        workspace_id=project.workspace_id,
        actor_id=actor.id,
        master_run_id=run.id,
        plan_id=plan.id,
        plan_revision=plan.revision,
        plan_hash=plan.plan_hash,
        control_epoch=1,
        project_version=project.version,
        command_key=f"flow:{uuid4()}:1",
    )
    with pytest.raises(ConflictError) as pending:
        await require_planned_execution(session, scope)
    assert pending.value.details["code"] == "PLANNED_EXECUTION_STALE"
    applied = await ProposalService(session, actor=actor).partial_apply(
        project=project, proposal_id=proposal.id,
        apply_input=PartialApplyInput(decisions=[ProposalDecision(
            item_id=plan.decision_ref, decision="accepted",
        )]),
    )
    assert applied.accepted == [plan.decision_ref]
    await require_planned_execution(session, scope)

    paused = await service.control(run_id=run.id, operation="pause", expected_revision=run.revision)
    with pytest.raises(ConflictError) as paused_scope:
        await require_planned_execution(session, scope)
    assert paused_scope.value.details["code"] == "PLANNED_EXECUTION_STALE"

    resumed = await service.control(
        run_id=run.id, operation="resume", expected_revision=paused["result_revision"],
    )
    with pytest.raises(ConflictError) as old_epoch:
        await require_planned_execution(session, scope)
    assert old_epoch.value.details["code"] == "PLANNED_EXECUTION_STALE"
    currently_approved = scope.model_copy(update={"control_epoch": resumed["control_epoch"]})
    await require_planned_execution(session, currently_approved)

    project.version += 1
    await session.flush()
    with pytest.raises(ConflictError) as changed_input:
        await require_planned_execution(session, currently_approved)
    assert changed_input.value.details["code"] == "PLANNED_EXECUTION_STALE"


async def test_cancel_requests_only_original_accepted_production(session: AsyncSession) -> None:
    project, actor, thread = await _seed(session)
    service = MasterRunService(
        session, actor=actor, project=project, run_production=ProductionRunFacts(session),
    )
    turn = await _turn(session, project, actor, thread)
    goal = await service.create_for_origin_turn(turn_id=turn.id, goal="制作办公室宣传片")
    proposal = await _plan_proposal(session, project, actor, thread)
    plan = await service.append_plan(run_id=goal.id, proposal_id=proposal.id, plan_data=_plan(goal))
    await service.apply_plan(
        run_id=goal.id, plan_id=plan.id, decision_ref=plan.decision_ref,
        expected_plan_hash=plan.plan_hash, expected_revision=1, expected_control_epoch=0,
    )
    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        template_key="cancel-fixture", created_by=actor.id,
        definition={"nodes": [{"key": "video", "type": "video"}], "edges": []},
    )
    assert graph.current_version_id is not None
    nodes = await graphs.materialize_definition(version_id=graph.current_version_id)
    node = nodes.nodes["video"]
    media = Artifact(
        project_id=project.id, artifact_type="video", storage_state="available",
        mime_type="video/mp4", object_key=f"fixture/{uuid4()}",
        content_hash="b" * 64, byte_size=100,
    )
    session.add(media)
    await session.flush()
    executions = [NodeRun(
        project_id=project.id, graph_version_id=graph.current_version_id, graph_node_id=node.id,
        attempt_no=index, idempotency_key=f"fixture:{index}", input_hash="a" * 64,
        input_snapshot={}, status=status, created_by=actor.id,
        result_artifact_id=media.id if status == "completed" else None,
        error_code="ORIGINAL_FAILURE" if status == "failed" else None,
    ) for index, status in enumerate(("running", "queued", "failed", "completed", "running"), 1)]
    session.add_all(executions)
    await session.flush()
    remote, unsent, unknown, completed, outside = executions
    operations = [ProviderOperation(
        node_run_id=original.id, operation_kind="video.generate", purpose="primary",
        actual_provider="fixture", actual_model="fixture", request_fingerprint="a" * 64,
        provider_operation_id=handle, status=state,
    ) for original, handle, state in (
        (remote, "remote-original", "submitted"),
        (unknown, None, "unknown_submission"),
        (outside, "remote-unrelated", "submitted"),
    )]
    session.add_all(operations)
    instance = DirectorBusinessFlowInstance(
        project_id=project.id, supervisor_run_id=goal.id, plan_id=plan.id,
        plan_revision=plan.revision, flow_key="cancel-fixture", definition_key="cancel-fixture",
        definition_version="1", input_hash="a" * 64, contract_hash="a" * 64,
        input_data={}, scope_type="project", scope_entity_id=project.id,
    )
    session.add(instance)
    await session.flush()
    for index, execution in enumerate(executions[:-1], start=1):
        step = DirectorBusinessFlowStep(
            project_id=project.id, supervisor_run_id=goal.id, plan_id=plan.id,
            plan_revision=plan.revision, instance_id=instance.id, step_key=f"execute-{index}",
            scope_type="project", scope_entity_id=project.id,
        )
        session.add(step)
        await session.flush()
        session.add(DirectorBusinessFlowStepAttempt(
            project_id=project.id, supervisor_run_id=goal.id, plan_id=plan.id,
            plan_revision=plan.revision, instance_id=instance.id, step_id=step.id,
            scope_type="project", scope_entity_id=project.id, attempt_no=1,
            control_epoch=goal.control_epoch, input_hash="a" * 64, payload_hash="a" * 64,
            input_snapshot={}, action_kind="production", action_key="video",
            command_key=f"flow:{step.id}:1", node_run_id=execution.id,
            status="waiting_execution", unresolved_external=execution is unknown,
        ))
    await session.flush()

    paused = await service.control(run_id=goal.id, operation="pause", expected_revision=2)
    assert paused["production_stop"] is None and remote.status == "running"
    stopped = await service.control(run_id=goal.id, operation="cancel", expected_revision=3)
    assert stopped["production_stop"] == {
        "in_flight_count": 1, "cancellation_requested_count": 1,
        "completed_count": 1, "completed_after_cancel_count": 0, "cancelled_count": 1,
        "cancelled_before_submission_count": 1, "unresolved_external_count": 1,
    }
    assert remote.status == "cancel_requested" and unsent.status == "cancelled"
    assert unknown.status == "failed" and unknown.error_code == "ORIGINAL_FAILURE"
    assert completed.status == "completed" and outside.status == "running"
    assert [operation.status for operation in operations] == [
        "submitted", "unknown_submission", "submitted",
    ]
    assert len(list(await session.scalars(select(ProviderOperation)))) == 3
    assert await service.control(run_id=goal.id, operation="cancel", expected_revision=3) == stopped


@pytest.mark.parametrize(
    ("node_status", "operation_status", "blocks_slot"),
    [
        ("queued", None, True),
        ("running", None, True),
        ("cancel_requested", None, True),
        ("failed", "unknown_submission", True),
        ("failed", "timed_out", True),
        ("completed", "succeeded", False),
        ("cancelled", None, False),
        ("failed", None, False),
    ],
)
async def test_film_slot_reads_original_execution_before_attempt_observation(
    session: AsyncSession, node_status: str, operation_status: str | None, blocks_slot: bool,
) -> None:
    project, actor, thread = await _seed(session)
    service = MasterRunService(session, actor=actor, project=project)
    turn = await _turn(session, project, actor, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="修订镜头")
    proposal = await _plan_proposal(session, project, actor, thread)
    plan = await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=_plan(run))
    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        template_key="slot-revision", created_by=actor.id,
        definition={"nodes": [{"key": "video", "type": "video"}], "edges": []},
    )
    assert graph.current_version_id is not None
    nodes = await graphs.materialize_definition(version_id=graph.current_version_id)
    shot_id = uuid4()
    artifact_id = None
    if node_status == "completed":
        result = Artifact(
            project_id=project.id, artifact_type="video", storage_state="available",
            mime_type="video/mp4", object_key=f"fixture/{uuid4()}", content_hash="c" * 64,
            byte_size=100,
        )
        session.add(result)
        await session.flush()
        artifact_id = result.id
    node = NodeRun(
        project_id=project.id, graph_version_id=graph.current_version_id,
        graph_node_id=nodes.nodes["video"].id, idempotency_key=str(uuid4()),
        input_hash="a" * 64, input_snapshot={"shot_id": str(shot_id), "stage": "video"},
        status=node_status, created_by=actor.id,
        result_artifact_id=artifact_id,
    )
    instance = DirectorBusinessFlowInstance(
        project_id=project.id, supervisor_run_id=run.id, plan_id=plan.id,
        plan_revision=plan.revision, flow_key=film_media_key(1, "old-video"),
        definition_key="complete_film_media_v1", definition_version="1",
        input_hash="a" * 64, contract_hash="b" * 64, input_data={"episode_number": 1},
        scope_type="project", scope_entity_id=project.id,
    )
    session.add_all([node, instance])
    await session.flush()
    step = DirectorBusinessFlowStep(
        project_id=project.id, supervisor_run_id=run.id, plan_id=plan.id,
        plan_revision=plan.revision,
        instance_id=instance.id, step_key="generate_media", scope_type="project",
        scope_entity_id=project.id,
    )
    session.add(step)
    await session.flush()
    original = DirectorBusinessFlowStepAttempt(
        project_id=project.id, supervisor_run_id=run.id, plan_id=plan.id,
        plan_revision=plan.revision,
        instance_id=instance.id, step_id=step.id, scope_type="project", scope_entity_id=project.id,
        attempt_no=1, control_epoch=1, input_hash="a" * 64, payload_hash="b" * 64,
        input_snapshot={
            "episode_number": 1, "generation_key": "old-video", "max_provider_calls": 1,
        },
        action_kind="production", action_key="complete_film.generate_media", status="succeeded",
        command_key=f"flow:{step.id}:1", node_run_id=node.id, unresolved_external=False,
        receipt_ref={"node_run_id": str(node.id), "shot_id": str(shot_id), "stage": "video"},
    )
    session.add(original)
    operation = None
    if operation_status is not None:
        operation = ProviderOperation(
            node_run_id=node.id, operation_kind="video.generate", purpose="primary",
            actual_provider="fixture", actual_model="fixture", request_fingerprint="a" * 64,
            status=operation_status,
        )
        session.add(operation)
    await session.flush()
    next_turn = await _turn(session, project, actor, thread)
    next_run = await service.create_for_origin_turn(turn_id=next_turn.id, goal="后续镜头修订")
    scope = {"project_id": project.id, "run_id": next_run.id, "episode_number": 1,
             "generation_key": "new-video", "shot_id": shot_id}
    if blocks_slot:
        with pytest.raises(ConflictError) as occupied:
            await require_open_film_generation_slot(
                session, **scope, stage="video", production=ProductionRunFacts(session),
            )
        assert occupied.value.details["code"] == "COMPLETE_FILM_GENERATION_SLOT_OCCUPIED"
    else:
        await require_open_film_generation_slot(
            session, **scope, stage="video", production=ProductionRunFacts(session),
        )
    with pytest.raises(ConflictError) as missing_reader:
        await require_open_film_generation_slot(session, **scope, stage="video", production=None)
    assert missing_reader.value.details["code"] == "COMPLETE_FILM_PRODUCTION_UNAVAILABLE"
    await require_open_film_generation_slot(
        session, **scope, stage="image_keyframe", production=ProductionRunFacts(session),
    )
    assert original.unresolved_external is False and node.status == node_status
    if operation is not None:
        assert operation.status == operation_status


async def test_control_receipts_are_idempotent_and_state_machine_stays_closed(
    session: AsyncSession,
):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    turn = await _turn(session, project, user, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="整理古城资料")

    paused = await service.control(run_id=run.id, operation="pause", expected_revision=1)
    assert paused["status"] == "paused" and paused["desired_state"] == "pause"
    assert paused["result_revision"] == 2 and paused["control_epoch"] == 1
    await session.refresh(run)
    assert run.revision == 2
    # Same operation+revision replays the stored receipt; a different payload 409s.
    assert await service.control(
        run_id=run.id, operation="pause", expected_revision=1,
    ) == paused
    with pytest.raises(ConflictError) as changed:
        await service.control(
            run_id=run.id, operation="pause", expected_revision=1, reason="different",
        )
    assert changed.value.details["code"] == "MASTER_RUN_RECEIPT_CONFLICT"
    # A stale revision cannot mint a second receipt for the same operation.
    with pytest.raises(ConflictError) as stale:
        await service.control(run_id=run.id, operation="pause", expected_revision=2)
    assert stale.value.details["code"] == "MASTER_RUN_STATE_CONFLICT"
    assert await session.scalar(
        select(func.count(DirectorMasterRunControlReceipt.id))
    ) == 1

    resumed = await service.control(run_id=run.id, operation="resume", expected_revision=2)
    assert resumed["status"] == "planning" and resumed["desired_state"] == "run"
    with pytest.raises(ConflictError) as invalid:
        await service.control(run_id=run.id, operation="resume", expected_revision=3)
    assert invalid.value.details["code"] == "MASTER_RUN_STATE_CONFLICT"

    cancelled = await service.control(
        run_id=run.id, operation="cancel", expected_revision=3, reason="用户结束",
    )
    assert cancelled["status"] == "cancelled" and cancelled["desired_state"] == "cancel"
    await session.refresh(run)
    assert run.finished_at is not None
    terminal_revision = run.revision
    for operation in ("pause", "resume"):
        with pytest.raises(ConflictError):
            await service.control(
                run_id=run.id, operation=operation, expected_revision=terminal_revision,
            )
    with pytest.raises(ConflictError) as archived_too_early:
        await service.archive(
            run_id=run.id, expected_revision=terminal_revision - 1, archived=True,
        )
    assert archived_too_early.value.details["code"] == "MASTER_RUN_VERSION_CONFLICT"
    archived = await service.archive(
        run_id=run.id, expected_revision=terminal_revision, archived=True,
    )
    assert archived.archived_at is not None and archived.revision == terminal_revision + 1
    restored = await service.archive(
        run_id=run.id, expected_revision=archived.revision, archived=False,
    )
    assert restored.archived_at is None


async def test_non_delivery_plan_and_historical_verification_do_not_start_a_check(
    session: AsyncSession,
):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    turn = await _turn(session, project, user, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="整理古城资料")
    with pytest.raises(ValidationAppError):
        await service.control(run_id=run.id, operation="verify", expected_revision=1)
    proposal = await _plan_proposal(session, project, user, thread)
    plan = await service.append_plan(run_id=run.id, proposal_id=proposal.id, plan_data=_plan(run))
    await session.refresh(run)
    await service.apply_plan(
        decision_ref=plan.decision_ref, expected_plan_hash=plan.plan_hash,
        run_id=run.id, plan_id=plan.id, expected_revision=run.revision,
        expected_control_epoch=run.control_epoch,
    )
    await session.refresh(run)
    revision = run.revision
    assert await service.last_verification(run) is None
    # A historic control receipt remains readable, while the worker's current
    # projection never treats it as proof that this epoch was checked.
    legacy = {"plan_id": str(plan.id), "satisfied": False, "checks": []}
    session.add(
        DirectorMasterRunControlReceipt(
            project_id=project.id, master_run_id=run.id, actor_id=user.id,
            operation="verify", expected_revision=revision, request_hash="a" * 64,
            result_revision=revision + 1, result_data={"verification": legacy},
        ),
    )
    await session.flush()
    assert await service.last_verification(run) == {**legacy, "source": "historical"}
    await session.refresh(run)
    assert run.status == "waiting" and run.finished_at is None
    assert run.revision == revision and run.delivery_verification is None


async def test_unknown_run_and_plan_are_project_scoped(session: AsyncSession):
    project, user, thread = await _seed(session)
    service = MasterRunService(session, actor=user, project=project)
    with pytest.raises(NotFoundError):
        await service.get(uuid4())
    turn = await _turn(session, project, user, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="整理古城资料")
    with pytest.raises(NotFoundError):
        await service.get_plan(run.id, uuid4())
    assert await session.scalar(select(func.count(DirectorMasterRunPlan.id))) == 0
