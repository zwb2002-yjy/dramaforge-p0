"""MS1-R/MS1-C tests for the one Professional execution resolver."""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.contracts.production_commands import ExecutionPlanBody
from app.providers.capabilities import Capability
from app.providers.catalog_loader import hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.slots import ModelSlot
from app.providers.model_resolution import ExecutionModelResolver
from app.providers.models import ProjectProviderBinding, ProviderConnection, ProviderModelBinding
from app.security.models import EncryptedProviderCredential
from app.shared.security import hash_password
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.unit.model_infra_fixture import unit_video_manifest


async def _seed(session: AsyncSession) -> tuple[Project, ProviderModelBinding, User]:
    user = User(
        email=f"resolution-{uuid4().hex}@example.com",
        display_name="Resolution",
        password_hash=hash_password("x"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        budget_limit=0,
    )
    session.add(project)
    await session.flush()
    credential = EncryptedProviderCredential(
        workspace_id=workspace.id,
        provider="agnes",
        revision_no=1,
        ciphertext="test-ciphertext",
        key_version="test-v1",
    )
    session.add(credential)
    await session.flush()
    manifest = unit_video_manifest()
    entry = ModelCatalogEntry(
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        model_id="unit-agnes-video",
        model_revision="v1",
        display_name="Agnes Video",
        media_kind="video",
        lifecycle="active",
        catalog_source="official_static",
        capability_manifest_json=manifest,
        option_schema_json={},
        documented_at=date.fromisoformat("2026-08-10"),
        contract_manifest_hash=hash_manifest(manifest),
    )
    session.add(entry)
    await session.flush()
    connection = ProviderConnection(
        workspace_id=workspace.id,
        provider_type="agnes",
        display_name="Agnes",
        base_url="https://api.agnes-ai.cn",
        protocol_profile="agnes_cn_v1",
        credential_id=credential.id,
        credential_revision=credential.revision_no,
        enabled=True,
        verification_status="verified",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(connection)
    await session.flush()
    binding = ProviderModelBinding(
        workspace_id=workspace.id,
        connection_id=connection.id,
        media_type="video",
        model_id="unit-agnes-video",
        purpose="video",
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        quality_gated=True,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id="unit-agnes-video",
        invoke_model_value="unit-agnes-video",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(binding)
    await session.flush()
    return project, binding, user


def _bindings(slot: ModelSlot, model_id: str) -> dict[str, object]:
    return {
        slot.value: {
            "slot": slot.value,
            "model_id": model_id,
            "native_options": {"seed": 7},
            "enabled": True,
        }
    }


async def _resolve(session: AsyncSession, project: Project, **kwargs: object):
    return await ExecutionModelResolver(session).resolve(
        project=project,
        capability=Capability.VIDEO_IMAGE_TO_VIDEO,
        purpose="video",
        mode_id="explicit_binding",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_same_named_models_require_an_explicit_connection_binding(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session)
    first = await session.get(ProviderConnection, binding.connection_id)
    assert first is not None
    second = ProviderConnection(
        workspace_id=project.workspace_id,
        provider_type=first.provider_type,
        display_name="Second endpoint",
        base_url="https://second.example.test",
        protocol_profile=first.protocol_profile,
        credential_id=first.credential_id,
        credential_revision=first.credential_revision,
        enabled=True,
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(second)
    await session.flush()
    other = ProviderModelBinding(
        workspace_id=project.workspace_id,
        connection_id=second.id,
        media_type=binding.media_type,
        model_id=binding.model_id,
        purpose=binding.purpose,
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        catalog_entry_id=binding.catalog_entry_id,
        capability_manifest_hash=binding.capability_manifest_hash,
        invoke_model_value=binding.invoke_model_value,
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(other)
    await session.flush()
    session.add(ProductionModelProfile(
        workspace_id=project.workspace_id,
        project_id=project.id,
        name="Project video default",
        version=1,
        video_model_binding_id=binding.id,
        bindings={},
        created_by=user.id,
        updated_by=user.id,
    ))
    await session.flush()
    resolved = await _resolve(session, project, requested_binding_id=other.id)
    assert resolved.provider_model_binding_id == other.id
    assert resolved.provider_connection_id == second.id
    assert resolved.source == "request_override"
    unchanged = await _resolve(session, project)
    assert unchanged.provider_model_binding_id == binding.id
    assert unchanged.source == "project_profile"


@pytest.mark.asyncio
async def test_explicit_binding_freezes_concrete_identity(session: AsyncSession) -> None:
    project, binding, _user = await _seed(session)
    result = await _resolve(session, project, requested_binding_id=binding.id)
    assert result.status == "RESOLVED"
    assert result.source == "request_override"
    assert result.provider_model_binding_id == binding.id
    assert result.resolved_model_id == "agnes/unit-agnes-video"
    assert result.manifest_hash == binding.capability_manifest_hash
    assert result.credential_revision_id is None


@pytest.mark.asyncio
async def test_unverified_protocol_is_blocked_without_replacing_discovered_id_with_slash(
    session: AsyncSession,
) -> None:
    project, binding, _user = await _seed(session)
    entry = await session.get(ModelCatalogEntry, binding.catalog_entry_id)
    assert entry is not None
    entry.model_id = "@contract/video-v1"
    entry.catalog_source = "protocol_contract"
    binding.model_id = "vendor/video-model"
    binding.remote_resource_id = "vendor/video-model"
    binding.invoke_model_value = "vendor/video-model"
    await session.flush()

    result = await _resolve(session, project, requested_binding_id=binding.id)

    assert result.status == "UNAVAILABLE"
    assert result.reason == "DYNAMIC_MODEL_CAPABILITY_UNVERIFIED"
    assert result.requested_model_id == "agnes/vendor/video-model"
    assert result.resolved_model_id is None
    assert result.provider_model_binding_id == binding.id
    assert result.invoke_model_value == "vendor/video-model"


@pytest.mark.asyncio
async def test_project_media_default_beats_workspace_slot(session: AsyncSession) -> None:
    project, binding, user = await _seed(session)
    session.add_all(
        [
            ProductionModelProfile(
                workspace_id=project.workspace_id,
                project_id=None,
                name="workspace",
                version=1,
                is_default=True,
                bindings=_bindings(ModelSlot.VIDEO_SHOT, "missing/video"),
                created_by=user.id,
                updated_by=user.id,
            ),
            ProductionModelProfile(
                workspace_id=project.workspace_id,
                project_id=project.id,
                name="project",
                version=1,
                is_default=False,
                bindings={},
                video_model_binding_id=binding.id,
                created_by=user.id,
                updated_by=user.id,
            ),
        ]
    )
    await session.flush()
    result = await _resolve(session, project)
    assert result.status == "RESOLVED"
    assert result.source == "project_profile"
    assert result.provider_model_binding_id == binding.id


@pytest.mark.asyncio
async def test_missing_project_media_default_does_not_inherit_workspace_slot(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session)
    session.add_all(
        [
            ProductionModelProfile(
                workspace_id=project.workspace_id,
                project_id=None,
                name="workspace",
                version=1,
                is_default=True,
                bindings=_bindings(ModelSlot.VIDEO_SHOT, "agnes/unit-agnes-video"),
                created_by=user.id,
                updated_by=user.id,
            ),
            ProductionModelProfile(
                workspace_id=project.workspace_id,
                project_id=project.id,
                name="project",
                version=1,
                is_default=False,
                bindings=_bindings(ModelSlot.VISUAL_KEYFRAME, "missing/image"),
                created_by=user.id,
                updated_by=user.id,
            ),
        ]
    )
    await session.flush()
    result = await _resolve(session, project)
    assert result.status == "UNAVAILABLE"
    assert result.reason == "MODEL_BINDING_MISSING"
    assert result.provider_model_binding_id is None


@pytest.mark.asyncio
async def test_no_profile_does_not_fall_back_to_legacy_project_binding(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session)
    session.add(
        ProjectProviderBinding(
            project_id=project.id,
            workspace_id=project.workspace_id,
            purpose="video",
            model_binding_id=binding.id,
            selection_strategy="explicit_binding",
            updated_by=user.id,
        )
    )
    await session.flush()
    result = await _resolve(session, project)
    assert result.status == "UNAVAILABLE"
    assert result.reason == "MODEL_MEDIA_REVIEW_REQUIRED"
    assert result.provider_model_binding_id is None


@pytest.mark.asyncio
async def test_unavailable_profile_model_does_not_run_legacy_binding(session: AsyncSession) -> None:
    project, binding, user = await _seed(session)
    inactive = ProviderModelBinding(
        workspace_id=project.workspace_id,
        connection_id=binding.connection_id,
        media_type="video",
        purpose="video",
        model_id="disabled-project-video",
        enabled=False,
        catalog_entry_id=binding.catalog_entry_id,
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(inactive)
    await session.flush()
    session.add_all(
        [
            ProductionModelProfile(
                workspace_id=project.workspace_id,
                project_id=project.id,
                name="Project with a disabled model",
                version=1,
                video_model_binding_id=inactive.id,
                bindings={},
                created_by=user.id,
                updated_by=user.id,
            ),
            ProjectProviderBinding(
                project_id=project.id,
                workspace_id=project.workspace_id,
                purpose="video",
                model_binding_id=binding.id,
                selection_strategy="explicit_binding",
                updated_by=user.id,
            ),
        ]
    )
    await session.flush()
    result = await _resolve(session, project)
    assert result.status == "UNAVAILABLE"
    assert result.source == "project_profile"
    assert result.provider_model_binding_id is None
    assert result.reason == "MODEL_BINDING_UNAVAILABLE"

def test_media_execution_request_accepts_binding_id_and_rejects_a_model_name():
    common = {
        "stage": "video",
        "prompt": "A synthetic shot",
        "mode_id": "text_to_video",
        "expected_shot_version": 1,
    }
    with pytest.raises(ValidationError) as exc_info:
        ExecutionPlanBody.model_validate({**common, "requested_model_id": "provider/name"})
    assert exc_info.value.errors()[0]["type"] == "extra_forbidden"
    binding_id = uuid4()
    accepted = ExecutionPlanBody.model_validate({**common, "requested_binding_id": binding_id})
    assert accepted.requested_binding_id == binding_id
