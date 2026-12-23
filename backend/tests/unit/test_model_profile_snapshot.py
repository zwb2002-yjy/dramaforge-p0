"""Model-profile snapshot + M9 slot-integration tests (spec §22, §43, §92)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.providers.model_profiles.models import ModelSlotBinding
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.model_profiles.slots import ModelSlot
from model_profile_helpers import (
    TEST_TEXT_A,
    build_test_registry,
)
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
async def world(session: AsyncSession):
    suffix = uuid4().hex[:8]
    user = User(
        email=f"snap-{suffix}@example.com",
        display_name="S",
        password_hash="x",
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{suffix}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"P-{suffix}",
        aspect_ratio="9:16",
        budget_limit=0,
    )
    session.add(project)
    await session.flush()
    return {"user": user, "workspace": workspace, "project": project}


@pytest.fixture
def registry():
    return build_test_registry()


async def test_text_slot_snapshots_round_trip(session: AsyncSession, world, registry) -> None:
    service = ProductionModelProfileService(session, registry=registry)
    profile = await service.create(
        workspace_id=world["workspace"].id,
        actor_id=world["user"].id,
        name="方案",
        bindings={
            ModelSlot.PLANNING_SCRIPT: ModelSlotBinding(
                slot=ModelSlot.PLANNING_SCRIPT, model_id=TEST_TEXT_A
            )
        },
        is_default=True,
    )
    await session.flush()
    snapshot = await service.snapshot_for_project(project=world["project"])
    assert snapshot.profile_id == profile.id
    binding = snapshot.bindings[ModelSlot.PLANNING_SCRIPT]
    assert binding.model_id == TEST_TEXT_A
