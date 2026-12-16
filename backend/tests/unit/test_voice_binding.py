"""Voice binding status projection: configured / unavailable / missing (I8a-02)."""

from __future__ import annotations

from datetime import date
from uuid import uuid4

import httpx
import pytest
from app.access.models import Project, User, Workspace
from app.contracts.director_model_tools import ModelToolScope, VoiceCapabilitiesRead
from app.director.agent_tools import ToolContext, ToolExecutor
from app.production.model_tools import DirectorModelTools
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.models import ProviderModelBinding
from app.providers.voice_binding import resolve_voice_binding
from app.providers.voice_config import voice_options_for_project
from model_infra_fixture import seed_model_infra
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.fixture
async def world(session: AsyncSession):
    suffix = uuid4().hex[:8]
    user = User(email=f"voice-{suffix}@example.com", display_name="V", password_hash="x")
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{suffix}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id, name=f"P-{suffix}", aspect_ratio="9:16", budget_limit=0,
        allow_external_cloud=True,
    )
    session.add(project)
    await session.flush()
    await seed_model_infra(session, project=project, user=user)
    return {"user": user, "workspace": workspace, "project": project}


async def _voice_binding(
    session: AsyncSession,
    world,
    *,
    enabled: bool = True,
    schema: dict[str, object] | None = None,
) -> ProviderModelBinding:
    connection_id = await session.scalar(
        select(ProviderModelBinding.connection_id).where(
            ProviderModelBinding.workspace_id == world["workspace"].id
        )
    )
    entry = ModelCatalogEntry(
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        model_id=f"unit-voice-{uuid4().hex[:6]}",
        model_revision="1",
        display_name="Unit Voice",
        media_kind="voice",
        capability_manifest_json={"manifest_version": "1", "media_kind": "voice"},
        option_schema_json=dict(schema or {}),
        pricing_snapshot_json={},
        documented_at=date(2026, 11, 19),
        contract_manifest_hash="a" * 64,
    )
    session.add(entry)
    await session.flush()
    binding = ProviderModelBinding(
        workspace_id=world["workspace"].id,
        connection_id=connection_id,
        media_type="voice",
        model_id=entry.model_id,
        purpose="voice",
        enabled=enabled,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        created_by=world["user"].id,
        updated_by=world["user"].id,
    )
    session.add(binding)
    await session.flush()
    return binding


async def _profile(session: AsyncSession, world):
    service = ProductionModelProfileService(session)
    profile = await service.get_project_profile(project_id=world["project"].id)
    assert profile is not None
    return profile


async def test_missing_voice_binding(session, world):
    status = await resolve_voice_binding(session, project=world["project"])
    assert status.status == "missing"
    assert status.reason_code == "VOICE_BINDING_MISSING"


async def test_configured_voice_binding_carries_options(session, world):
    binding = await _voice_binding(session, world)
    profile = await _profile(session, world)
    profile.voice_model_binding_id = binding.id
    profile.voice_options = {"voice_id": "v1", "speed": 1.0}
    await session.flush()
    status = await resolve_voice_binding(session, project=world["project"])
    assert status.status == "configured"
    assert status.binding_id == binding.id
    assert status.model_id == binding.model_id
    assert status.provider_type == "agnes"
    assert status.voice_options == {"voice_id": "v1", "speed": 1.0}


async def test_disabled_and_wrong_kind_bindings_are_unavailable(session, world):
    binding = await _voice_binding(session, world, enabled=False)
    profile = await _profile(session, world)
    profile.voice_model_binding_id = binding.id
    await session.flush()
    disabled = await resolve_voice_binding(session, project=world["project"])
    assert disabled.status == "unavailable"
    assert disabled.reason_code == "VOICE_BINDING_DISABLED"

    binding.enabled = True
    binding.media_type = "image"
    binding.purpose = "keyframe"
    await session.flush()
    wrong = await resolve_voice_binding(session, project=world["project"])
    assert wrong.status == "unavailable"
    assert wrong.reason_code == "VOICE_BINDING_KIND_MISMATCH"


async def test_voice_options_projection_from_binding_schema(session, world):
    binding = await _voice_binding(
        session,
        world,
        schema={
            "voices": [
                {"id": "v1", "label": "女声", "locale": "zh-CN"},
                {"id": "v2", "label": "男声", "locale": "zh-CN"},
                {"bad": True},
            ],
            "properties": {"voice_id": {}, "speed": {}},
        },
    )
    profile = await _profile(session, world)
    profile.voice_model_binding_id = binding.id
    profile.voice_options = {"voice_id": "v1"}
    await session.flush()
    projection = await voice_options_for_project(session, project=world["project"])
    assert projection.status == "configured"
    assert projection.binding_id == binding.id
    assert projection.default_voice == "v1"
    assert [voice.id for voice in projection.voices] == ["v1", "v2"]
    assert projection.supported_controls == ["speed", "voice_id"]


async def test_voice_options_missing_and_unavailable(session, world):
    missing = await voice_options_for_project(session, project=world["project"])
    assert missing.status == "missing"
    assert missing.reason_code == "VOICE_BINDING_MISSING"
    binding = await _voice_binding(session, world, enabled=False)
    profile = await _profile(session, world)
    profile.voice_model_binding_id = binding.id
    await session.flush()
    unavailable = await voice_options_for_project(session, project=world["project"])
    assert unavailable.status == "unavailable"
    assert unavailable.reason_code == "VOICE_BINDING_DISABLED"


async def test_director_reads_voice_binding_through_scoped_tool_without_writes(
    session, world, monkeypatch,
):
    binding = await _voice_binding(
        session, world, schema={"voices": [{"id": "v1"}, {"id": "v2"}]},
    )
    profile = await _profile(session, world)
    profile.voice_model_binding_id = binding.id
    profile.voice_options = {"voice_id": "v2", "private_option": "private-value"}
    await session.commit()
    project = world["project"]
    factory = async_sessionmaker(bind=session.bind, expire_on_commit=False)
    executor = ToolExecutor(factory, model_tools=DirectorModelTools(factory))
    context = ToolContext(
        actor_id=world["user"].id, workspace_id=project.workspace_id,
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        turn_id=uuid4(), thread_id=uuid4(),
        expected_versions={f"project:{project.id}": project.version},
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("voice capability reads must not use network or credentials")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr("app.security.credentials.read_credential_by_id", forbidden)
    statements = []

    def capture(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(session.bind.sync_engine, "before_cursor_execute", capture)
    try:
        result = await executor.execute(
            name="voice_capabilities", arguments={}, call_id="voice-options", context=context,
        )
    finally:
        event.remove(session.bind.sync_engine, "before_cursor_execute", capture)
    assert result.ok, result.error
    report = VoiceCapabilitiesRead.model_validate(result.data)
    assert report.status == "configured"
    assert report.binding_id == binding.id
    assert report.model_id == binding.model_id
    assert report.manifest_hash == binding.capability_manifest_hash
    assert report.connection_revision_id is not None
    assert report.default_voice == "v2" and report.voices == ["v1", "v2"]
    assert not report.account_verified and not report.transport_verified
    assert result.observed_versions == context.expected_versions
    assert result.provenance["tool"] == "voice_capabilities"
    assert "private-value" not in result.model_dump_json()
    assert all(
        sql.lstrip().split(" ", 1)[0].upper() not in {"INSERT", "UPDATE", "DELETE"}
        for sql in statements
    )
    assert all("encrypted_provider_credentials" not in sql for sql in statements)

    binding.enabled = False
    await session.commit()
    disabled = await executor.execute(
        name="voice_capabilities", arguments={}, call_id="voice-disabled", context=context,
    )
    assert disabled.ok, disabled.error
    assert disabled.data["status"] == "unavailable"
    assert disabled.data["reason_code"] == "VOICE_BINDING_DISABLED"
    assert disabled.data["voices"] == [] and disabled.data["default_voice"] is None

    for changed, expected_code in (
        ({"actor_id": uuid4()}, "ToolExecutionFailed"),
        ({"workspace_id": uuid4()}, "ToolExecutionFailed"),
        ({"expected_versions": {f"project:{project.id}": project.version + 1}}, "ContextStale"),
    ):
        denied = await executor.execute(
            name="voice_capabilities", arguments={}, call_id="voice-denied",
            context=context.model_copy(update=changed),
        )
        assert not denied.ok and denied.data is None
        assert denied.error.code == expected_code

    invalid = await executor.execute(
        name="voice_capabilities", arguments={"binding_id": str(binding.id)},
        call_id="voice-extra-input", context=context,
    )
    assert not invalid.ok and invalid.error.code == "ToolInputInvalid"


async def test_director_voice_capabilities_preserve_missing_selection(session, world):
    project = world["project"]
    await session.commit()
    factory = async_sessionmaker(bind=session.bind, expire_on_commit=False)
    result = await DirectorModelTools(factory).inspect_voice(scope=ModelToolScope(
        actor_id=world["user"].id, workspace_id=project.workspace_id,
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
    ))
    assert result.status == "missing"
    assert result.binding_id is None and result.model_id is None
    assert result.reason_code == "VOICE_BINDING_MISSING"
    assert result.voices == [] and result.default_voice is None
