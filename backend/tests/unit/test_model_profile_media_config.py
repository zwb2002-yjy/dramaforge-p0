"""Project media configuration CAS and explicit legacy review."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.providers.model_profiles.errors import MODEL_PROFILE_VERSION_CONFLICT
from app.providers.model_profiles.schemas import ProjectProfileUpdate
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.models import ProviderModelBinding
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from model_infra_fixture import seed_model_infra
from model_profile_helpers import build_test_registry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
async def world(session: AsyncSession):
    suffix = uuid4().hex[:8]
    user = User(email=f"media-{suffix}@example.com", display_name="M", password_hash="x")
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{suffix}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id, name=f"P-{suffix}", aspect_ratio="9:16", budget_limit=0
    )
    session.add(project)
    await session.flush()
    await seed_model_infra(session, project=project, user=user)
    return project, user


@pytest.fixture
async def service(session: AsyncSession):
    return ProductionModelProfileService(session, registry=build_test_registry())


async def _binding(session: AsyncSession, purpose: str) -> ProviderModelBinding:
    row = await session.scalar(
        select(ProviderModelBinding).where(ProviderModelBinding.purpose == purpose)
    )
    assert row is not None
    return row


async def _save(service, world, **fields):
    project, user = world
    return await service.save_project_configuration(
        project=project, actor_id=user.id, body=ProjectProfileUpdate.model_validate(fields)
    )


async def test_media_config_cas_partial_patch_explicit_clear_and_unavailability(
    session, world, service,
):
    project, _ = world
    previous = await service.read_project_configuration(project)
    image = await _binding(session, "keyframe")
    video = await _binding(session, "video")
    updated = await _save(
        service, world, expected_version=previous.version, media={"image": None}
    )
    assert updated.version == previous.version + 1
    config = await service.read_project_configuration(project)
    assert config.media.image is None
    assert config.media.video.model_binding_id == video.id
    with pytest.raises(ConflictError) as stale:
        await _save(service, world, expected_version=previous.version, media={"video": None})
    assert stale.value.details["code"] == MODEL_PROFILE_VERSION_CONFLICT
    with pytest.raises(ValidationAppError) as kind:
        await _save(
            service, world, expected_version=config.version,
            media={"video": {"model_binding_id": image.id}},
        )
    assert kind.value.details["code"] == "MODEL_MEDIA_BINDING_KIND"
    with pytest.raises(NotFoundError):
        await _save(
            service, world, expected_version=config.version,
            media={"image": {"model_binding_id": uuid4()}},
        )
    video.enabled = False
    await session.flush()
    current = await service.read_project_configuration(project)
    assert current.media.video.model_binding_id == video.id
    assert current.media.video.status == "unavailable"
    with pytest.raises(ValidationAppError) as disabled:
        await _save(
            service, world, expected_version=current.version,
            media={"video": {"model_binding_id": video.id}},
        )
    assert disabled.value.details["code"] == "MODEL_MEDIA_BINDING_DISABLED"


async def test_legacy_review_requires_fingerprint_and_all_three_choices(session, world, service):
    project, _ = world
    profile = await service.get_project_profile(project_id=project.id)
    assert profile is not None
    profile.media_config_version = 1
    historical = {
        "visual.keyframe": {"model_id": "unit-agnes-image"},
        "video.shot": {"model_id": "unit-agnes-video"},
    }
    profile.bindings = historical
    await session.flush()
    review = await service.read_project_configuration(project)
    assert review.migration_state == "needs_review"
    assert review.media.image is None
    assert [conflict.purpose for conflict in review.configuration_conflicts] == ["video", "image"]
    image = await _binding(session, "keyframe")
    media = {"image": {"model_binding_id": image.id}, "video": None, "voice": None}
    with pytest.raises(ConflictError) as required:
        await _save(service, world, expected_version=review.version, media=media)
    assert required.value.details["code"] == "MODEL_MEDIA_REVIEW_REQUIRED"
    with pytest.raises(ConflictError) as stale:
        await _save(
            service, world, expected_version=review.version, media=media,
            resolve_configuration={"review_fingerprint": "0" * 64},
        )
    assert stale.value.details["code"] == "MODEL_MEDIA_REVIEW_CHANGED"
    with pytest.raises(ValidationAppError) as incomplete:
        await _save(
            service, world, expected_version=review.version, media={"image": None},
            resolve_configuration={"review_fingerprint": review.review_fingerprint},
        )
    assert incomplete.value.details["code"] == "MODEL_MEDIA_REVIEW_INCOMPLETE"
    updated = await _save(
        service, world, expected_version=review.version, media=media,
        resolve_configuration={"review_fingerprint": review.review_fingerprint},
    )
    assert updated.media_config_version == 2
    assert updated.bindings == {"historical_media_slots": historical}
    read = await service.read_project_configuration(project)
    assert read.migration_state == "ready"
    assert read.media.image.model_binding_id == image.id
    assert review.version + 1 == read.version
