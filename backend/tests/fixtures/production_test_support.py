"""Synthetic Provider fixtures for PG integration tests."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.config import clear_settings_cache
from app.providers.catalog_loader import hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.models import ProviderConnection, ProviderModelBinding
from app.providers.registry import ProviderPlugin
from app.providers.runtime import (
    CompiledImageRequest,
    CompiledVideoRequest,
    CostResult,
    PollResult,
    ProviderResumeToken,
    SubmissionResult,
)
from app.providers.workspace_credentials import configured_byok_keyring
from app.security.credentials import store_credential
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.project_media import select_project_media


def _byok(monkeypatch: pytest.MonkeyPatch) -> None:
    from cryptography.fernet import Fernet

    keyring_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("BYOK_PRIMARY_KEY_VERSION", "v1")
    monkeypatch.setenv("BYOK_KEYRING", f"v1:{keyring_key}")
    clear_settings_cache()

async def _seed_binding(
    session: AsyncSession,
    *,
    project_id: UUID,
    workspace_id: UUID,
    user_id: UUID,
    provider_type: str,
    protocol_profile: str,
    model_id: str,
    media_kind: str,
    purpose: str,
    manifest: dict[str, Any],
    invoke_model_value: str,
    quality_gated: bool = True,
    connection: ProviderConnection | None = None,
    project_binding: bool = True,
) -> tuple[ProviderModelBinding, ProviderConnection]:
    from app.providers.models import (
        ProviderConnectionRevision,
    )

    credential = await store_credential(
        session,
        workspace_id=workspace_id,
        provider=provider_type,
        plaintext="p5-secret",
        keyring=configured_byok_keyring(),
    )
    entry = ModelCatalogEntry(
        provider_type=provider_type,
        protocol_profile=protocol_profile,
        model_id=model_id,
        model_revision="v1",
        display_name=f"{model_id}",
        media_kind=media_kind,
        lifecycle="active",
        catalog_source="official_static",
        capability_manifest_json=manifest,
        option_schema_json={},
        documented_at=date.fromisoformat("2026-08-10"),
        contract_manifest_hash=hash_manifest(manifest),
    )
    session.add(entry)
    await session.flush()
    if connection is None:
        connection = ProviderConnection(
            workspace_id=workspace_id,
            provider_type=provider_type,
            display_name=provider_type,
            base_url="https://unified.example.com",
            protocol_profile=protocol_profile,
            credential_id=credential.id,
            credential_revision=1,
            enabled=True,
            verification_status="verified",
            created_by=user_id,
            updated_by=user_id,
        )
        session.add(connection)
        await session.flush()
        session.add(
            ProviderConnectionRevision(
                connection_id=connection.id,
                revision_no=1,
                provider_type=provider_type,
                protocol_profile=protocol_profile,
                base_url=connection.base_url,
                credential_revision_id=credential.id,
            )
        )
        await session.flush()
    binding = ProviderModelBinding(
        workspace_id=workspace_id,
        connection_id=connection.id,
        media_type=media_kind,
        model_id=model_id,
        purpose=purpose,
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        quality_gated=quality_gated,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id=model_id,
        invoke_model_value=invoke_model_value,
        created_by=user_id,
        updated_by=user_id,
    )
    session.add(binding)
    await session.flush()
    from app.providers.availability_projection import (
        ModelAvailabilityObservation,
        record_model_availability,
    )

    revision = await session.scalar(
        select(ProviderConnectionRevision)
        .where(ProviderConnectionRevision.connection_id == connection.id)
        .order_by(ProviderConnectionRevision.revision_no.desc())
        .limit(1)
    )
    assert revision is not None
    await record_model_availability(
        session,
        ModelAvailabilityObservation(
            workspace_id=workspace_id,
            connection_id=connection.id,
            connection_revision_id=revision.id,
            credential_revision_id=revision.credential_revision_id,
            remote_model_id=model_id,
            verifier_kind="controlled_model_list",
            status="visible",
            listed_model_ids=(model_id,),
        ),
    )
    if project_binding:
        await select_project_media(session, project_id, binding)
        await session.flush()
    return binding, connection


# ---------------------------------------------------------------------------
# Fake unified plugin (modeled on test_unified_path) — zero network, records
# the compiled request so the test can assert which binding was actually used.
# ---------------------------------------------------------------------------

FAKE_PROVIDER = "p5_test"
FAKE_PROFILE = "p5_v1"

_FAKE_MANIFEST = {
    "manifest_version": "2026-08-10",
    "provider_type": FAKE_PROVIDER,
    "protocol_profile": FAKE_PROFILE,
    "model_id": "p5-img-model",
    "model_revision": "v1",
    "media_kind": "image",
    "display_name": "P5 Image",
    "lifecycle": "active",
    "catalog_source": "official_static",
    "documented_at": "2026-08-10",
    "operations": {
        "image.generate": {
            "operation": "image.generate",
            "capabilities": ["image.t2i", "image.i2i"],
            "output_constraints": {
                "size": "1K",
                "aspect_ratio": "9:16",
                "width": 736,
                "height": 1312,
            },
            "reference_constraints": {"reference_image": {"min": 0, "max": 1}},
            "exclusive_groups": [],
        }
    },
    "option_schema": {"namespace": "", "options": {}},
}


class _P5Runtime:
    provider = FAKE_PROVIDER
    protocol_profile = FAKE_PROFILE

    def __init__(self) -> None:
        self.submit_calls = 0
        self.compiled_model: str | None = None
        self._remote = f"p5-img-{uuid4().hex[:10]}"

    async def submit_image(self, request: CompiledImageRequest) -> SubmissionResult:
        self.submit_calls += 1
        self.compiled_model = request.model_id
        return SubmissionResult(
            remote_task_id=self._remote,
            status="succeeded",
            artifact_uri="fake://p5-result",
            request_fingerprint="f" * 64,
            request_summary={"operation": "image.t2i", "model": request.model_id},
            resume_token=ProviderResumeToken(
                provider_type=FAKE_PROVIDER,
                protocol_profile=FAKE_PROFILE,
                remote_task_id=self._remote,
                query_kind="task_id",
            ),
        )

    async def poll_video(self, resume: ProviderResumeToken) -> PollResult:
        return PollResult(status="succeeded", artifact_uri=None)

    async def fetch_cost(self, resume: ProviderResumeToken) -> CostResult:
        return CostResult(amount=Decimal("1.25"), currency="USD", units=1)

    async def submit_video(self, request: CompiledVideoRequest) -> SubmissionResult:
        raise AssertionError("image-only test")

    async def cancel_video(self, resume: ProviderResumeToken) -> object:
        return {"status": "cancelled"}


class _P5ImageCompiler:
    async def compile(
        self,
        intent: object,
        model: object,
        references: list[object],
        *,
        invoke_model_value: str,
    ) -> CompiledImageRequest:
        return CompiledImageRequest(
            provider_type=FAKE_PROVIDER,
            protocol_profile=FAKE_PROFILE,
            model_id=invoke_model_value,
            operation="image.generate",
            wire_request={
                "model": invoke_model_value,
                "prompt": getattr(intent, "prompt", ""),
                **{
                    name: value
                    for name in ("size", "aspect_ratio", "seed")
                    if (value := getattr(intent, name, None)) is not None
                },
            },
            request_schema_version="2026-08-10",
            safe_request_summary={"operation": "image.t2i", "model": invoke_model_value},
            reference_artifact_ids=[],
            reference_fingerprints=[],
        )


class _P5VideoCompiler:
    async def compile(
        self,
        intent: object,
        model: object,
        references: list[object],
        *,
        invoke_model_value: str,
    ) -> CompiledVideoRequest:
        raise AssertionError("image-only test")


_RUNTIME_HOLDER: dict[str, _P5Runtime] = {}


def _p5_plugin() -> ProviderPlugin:
    def _runtime_factory(**kwargs: object) -> _P5Runtime:
        runtime = _P5Runtime()
        _RUNTIME_HOLDER["runtime"] = runtime
        return runtime

    return ProviderPlugin(
        provider_type=FAKE_PROVIDER,
        protocol_profile=FAKE_PROFILE,
        display_name="P5 Test",
        default_base_url="https://unified.example.com",
        implemented=True,
        settings_prefix=FAKE_PROVIDER,
        credential_provider_key=FAKE_PROVIDER,
        catalog_manifests=(_FAKE_MANIFEST,),
        runtime_factory=_runtime_factory,
        compiler_factory=lambda: (_P5ImageCompiler(), _P5VideoCompiler()),
    )
