"""WP6: proposal commands must re-check the version the model observed.

``shot_reference.remove`` re-checks the Shot version and ``asset_version.promote``
re-checks the Asset revision, under the same Apply transaction the other typed
commands use. ``shot_reference.add`` stays additive and version-free so a batch
that also updates the same Shot does not invalidate itself. A versioned item that
does not name the observed revision is rejected by the builder instead of
persisting a silent ``None`` that would skip the check.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.models import Asset, Episode, Scene, Shot
from app.director.assistant_models import DirectorThread
from app.director.proposal_commands import ProposalCommandError, ProposalCommandRegistry
from app.director.proposal_creation import ProposalItemDraft, create_proposal
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import (
    PartialApplyInput,
    ProposalDecision,
    ProposalService,
)
from app.production.models import ShotReferenceBinding
from app.shared.errors import ValidationAppError
from app.shared.security import hash_password
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed(session: AsyncSession) -> tuple[Project, Shot, User]:
    user = User(
        email=f"wp6-{uuid4().hex}@example.com",
        display_name="WP6",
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
    episode = Episode(project_id=project.id, episode_number=1)
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id, scene_number=1, location_name="Studio", time_of_day="day",
        synopsis="",
    )
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id, scene_id=scene.id, shot_number=1, version=1,
        visual_description="Shot", image_prompt="kf", video_prompt="video",
        director_state={"camera": "static"},
    )
    session.add(shot)
    await session.flush()
    return project, shot, user


async def _thread(session: AsyncSession, *, project: Project, shot: Shot,
                   user: User) -> DirectorThread:
    thread = DirectorThread(
        project_id=project.id, scope_type="shot", scope_entity_id=shot.id,
        created_by=user.id,
    )
    session.add(thread)
    await session.flush()
    return thread


async def _binding(session: AsyncSession, *, project: Project, shot: Shot,
                   user: User) -> ShotReferenceBinding:
    binding = ShotReferenceBinding(
        project_id=project.id, shot_id=shot.id, purpose="identity",
        asset_id=uuid4(), created_by=user.id,
    )
    session.add(binding)
    await session.flush()
    return binding


@pytest.mark.asyncio
async def test_reference_removal_requires_the_observed_shot_version(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    binding = await _binding(session, project=project, shot=shot, user=user)
    registry = ProposalCommandRegistry(session, actor_id=user.id)
    with pytest.raises(ProposalCommandError) as missing:
        await registry.apply(
            project_id=project.id, command="shot_reference.remove",
            payload={"shot_id": str(shot.id), "binding_id": str(binding.id)},
        )
    assert missing.value.details.get("code") == "PROPOSAL_VERSION_REQUIRED"
    assert await session.get(ShotReferenceBinding, binding.id) is not None


@pytest.mark.asyncio
async def test_reference_removal_rejects_a_shot_that_changed(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    binding = await _binding(session, project=project, shot=shot, user=user)
    observed = shot.version
    shot.version = observed + 1
    await session.flush()
    with pytest.raises(ProposalCommandError) as stale:
        await ProposalCommandRegistry(session, actor_id=user.id).apply(
            project_id=project.id, command="shot_reference.remove",
            payload={"shot_id": str(shot.id), "binding_id": str(binding.id)},
            expected_target_version=observed,
        )
    assert stale.value.details.get("code") == "PROPOSAL_STALE"
    assert await session.get(ShotReferenceBinding, binding.id) is not None


@pytest.mark.asyncio
async def test_reference_addition_stays_additive_without_a_version(
    session: AsyncSession,
) -> None:
    """Adding a binding is reversible, so a batch that also edits the Shot stays
    applicable and the add itself needs no observed version."""
    project, shot, user = await _seed(session)
    asset = Asset(project_id=project.id, kind="character", name="Lead")
    session.add(asset)
    await session.flush()
    await ProposalCommandRegistry(session, actor_id=user.id).apply(
        project_id=project.id, command="shot_reference.add",
        payload={"shot_id": str(shot.id), "purpose": "identity",
                 "asset_id": str(asset.id)},
    )
    assert await session.scalar(
        select(func.count()).select_from(ShotReferenceBinding)
    ) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "shot_reference.remove",
    "asset_version.promote",
])
async def test_builder_rejects_a_versioned_command_without_a_version(
    session: AsyncSession, command: str,
) -> None:
    project, shot, user = await _seed(session)
    thread = await _thread(session, project=project, shot=shot, user=user)
    with pytest.raises(ValidationAppError) as missing:
        await create_proposal(
            session, thread=thread, scope_type="shot", scope_entity_id=shot.id,
            created_by=user.id,
            items=[ProposalItemDraft(
                command=command,
                payload={"shot_id": str(shot.id), "binding_id": str(uuid4())},
                rationale="缺少核对版本",
            )],
        )
    assert missing.value.details.get("code") == "PROPOSAL_VERSION_REQUIRED"
    assert await session.scalar(
        select(func.count()).select_from(DirectorProposalItem)
    ) == 0


@pytest.mark.asyncio
async def test_builder_persists_the_observed_version(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    thread = await _thread(session, project=project, shot=shot, user=user)
    _proposal, items = await create_proposal(
        session, thread=thread, scope_type="shot", scope_entity_id=shot.id,
        created_by=user.id,
        items=[ProposalItemDraft(
            command="shot_reference.remove",
            payload={"shot_id": str(shot.id), "binding_id": str(uuid4())},
            expected_target_version=shot.version,
            rationale="移除过时参考",
        )],
    )
    assert [item.expected_target_version for item in items] == [shot.version]


@pytest.mark.asyncio
async def test_partial_apply_marks_a_stale_reference_item_and_keeps_the_binding(
    session: AsyncSession,
) -> None:
    project, shot, user = await _seed(session)
    binding = await _binding(session, project=project, shot=shot, user=user)
    thread = await _thread(session, project=project, shot=shot, user=user)
    proposal, items = await create_proposal(
        session, thread=thread, scope_type="shot", scope_entity_id=shot.id,
        created_by=user.id,
        items=[ProposalItemDraft(
            command="shot_reference.remove",
            payload={"shot_id": str(shot.id), "binding_id": str(binding.id)},
            expected_target_version=shot.version,
            rationale="移除过时参考",
        )],
    )
    # The model observed version 1; the Shot changed before the user decided.
    shot.version += 1
    await session.flush()
    result = await ProposalService(session, actor=user).partial_apply(
        project=project, proposal_id=proposal.id,
        apply_input=PartialApplyInput(
            decisions=[ProposalDecision(item_id=items[0].id, decision="accepted")]
        ),
    )
    assert result.accepted == []
    assert result.failed[0]["code"] == "PROPOSAL_STALE"
    assert items[0].status == "stale"
    assert await session.get(ShotReferenceBinding, binding.id) is not None


@pytest.mark.asyncio
async def test_partial_apply_applies_a_current_reference_item(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    asset = Asset(project_id=project.id, kind="character", name="Lead")
    session.add(asset)
    await session.flush()
    thread = await _thread(session, project=project, shot=shot, user=user)
    proposal, items = await create_proposal(
        session, thread=thread, scope_type="shot", scope_entity_id=shot.id,
        created_by=user.id,
        items=[ProposalItemDraft(
            command="shot_reference.add",
            payload={"shot_id": str(shot.id), "purpose": "identity",
                     "asset_id": str(asset.id)},
            expected_target_version=shot.version,
            rationale="主角身份参考",
        )],
    )
    result = await ProposalService(session, actor=user).partial_apply(
        project=project, proposal_id=proposal.id,
        apply_input=PartialApplyInput(
            decisions=[ProposalDecision(item_id=items[0].id, decision="accepted")]
        ),
    )
    assert result.accepted == [items[0].id]
    assert items[0].status == "accepted"
    rows = (await session.execute(
        select(ShotReferenceBinding).where(ShotReferenceBinding.shot_id == shot.id)
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].asset_id == asset.id
