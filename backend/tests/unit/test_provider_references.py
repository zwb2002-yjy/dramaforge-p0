"""Reference Artifact HEAD/GET, expiry, tamper, and one-artifact binding tests."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.source_use import SourceUseService
from app.config import Settings
from app.execution.models import Artifact
from app.providers.models import ArtifactReferenceToken
from app.providers.reference_delivery import (
    issue_artifact_reference,
    read_public_reference_bytes,
    resolve_public_reference,
    resolve_reference_for_runtime,
)
from app.shared.base import Base
from app.shared.errors import NotFoundError, ValidationAppError
from app.shared.security import hash_password
from app.storage.minio_store import get_object_store, reset_object_store_for_tests
from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fixtures.reference_delivery_seed import seed_reference_delivery, seed_reference_result


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    reset_object_store_for_tests()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as db_session:
        yield db_session
    await engine.dispose()
    reset_object_store_for_tests()


async def _seed_artifact(
    session: AsyncSession,
    *,
    user: User,
    workspace: Workspace,
    suffix: str,
    data: bytes,
) -> Artifact:
    project = Project(
        workspace_id=workspace.id,
        name=f"Reference-{suffix}",
        aspect_ratio="9:16",
        budget_limit=0,
    )
    session.add(project)
    await session.flush()
    store = get_object_store()
    stored = await store.put_bytes(
        object_key=f"projects/{project.id}/reference/{suffix}.png",
        data=data,
        mime_type="image/png",
    )
    artifact = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=stored.object_key,
        content_hash=stored.content_hash,
        mime_type=stored.mime_type,
        byte_size=stored.byte_size,
    )
    session.add(artifact)
    await session.flush()
    return artifact


def _request(method: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/api/v1/provider-references/token",
            "headers": [],
        }
    )


@pytest.mark.asyncio
async def test_reference_head_get_hash_length_and_one_artifact_binding(
    session: AsyncSession,
) -> None:
    user = User(
        email=f"reference-{uuid4().hex}@example.com",
        display_name="Reference",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"Reference-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    first_bytes = b"\x89PNG\r\n\x1a\nfirst-reference"
    second_bytes = b"\x89PNG\r\n\x1a\nsecond-reference"
    first = await _seed_artifact(
        session, user=user, workspace=workspace, suffix="first", data=first_bytes
    )
    second = await _seed_artifact(
        session, user=user, workspace=workspace, suffix="second", data=second_bytes
    )
    first_project = await session.get(Project, first.project_id)
    second_project = await session.get(Project, second.project_id)
    assert first_project is not None and second_project is not None
    first_seed = await seed_reference_delivery(
        session, project=first_project, owner=user, source=first,
    )
    settings = Settings(
        app_env="test",
        reference_public_base_url="https://references.example",
        reference_token_ttl_seconds=60,
    )
    first_grant = await issue_artifact_reference(
        session,
        artifact=first,
        project=first_project,
        run=first_seed.run,
        authority=first_seed.authority,
        settings=settings,
    )
    second_seed = await seed_reference_delivery(
        session, project=second_project, owner=user, source=second,
    )
    second_grant = await issue_artifact_reference(
        session,
        artifact=second,
        project=second_project,
        run=second_seed.run,
        authority=second_seed.authority,
        settings=settings,
    )
    first_token = urlsplit(first_grant.url).path.rsplit("/", 1)[-1]
    second_token = urlsplit(second_grant.url).path.rsplit("/", 1)[-1]
    assert first_token != second_token

    # Provider requests redeem the token without the issuing project's request scope.
    session.info.pop("access_scope", None)
    session.info.pop("selected_workspace_id", None)
    from app.api.v1.models import (
        provider_reference_get,
        provider_reference_head,
    )

    get_response = await provider_reference_get(first_token, _request("GET"), session)
    assert get_response.status_code == 200
    assert get_response.body == first_bytes
    assert get_response.headers["content-type"] == "image/png"
    assert get_response.headers["content-length"] == str(len(first_bytes))
    assert get_response.headers["x-content-sha256"] == hashlib.sha256(first_bytes).hexdigest()

    head_response = await provider_reference_head(first_token, _request("HEAD"), session)
    assert head_response.status_code == 200
    assert head_response.body == b""
    assert head_response.headers["content-length"] == str(len(first_bytes))

    resolved_first = await resolve_public_reference(session, token=first_token)
    resolved_second = await resolve_public_reference(session, token=second_token)
    assert resolved_first.artifact_id == first.id
    assert resolved_second.artifact_id == second.id
    assert await read_public_reference_bytes(resolved_first) == first_bytes

    with pytest.raises(NotFoundError):
        await resolve_public_reference(session, token=first_token + "tampered")

    token_record = await session.scalar(
        select(ArtifactReferenceToken).where(ArtifactReferenceToken.artifact_id == first.id)
    )
    assert token_record is not None
    token_record.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()
    with pytest.raises(NotFoundError):
        await resolve_public_reference(session, token=first_token)


@pytest.mark.asyncio
async def test_reference_issuance_requires_project_egress_admission(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(
        email=f"reference-egress-{uuid4().hex}@example.com",
        display_name="Reference",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"Reference-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    artifact = await _seed_artifact(
        session, user=user, workspace=workspace, suffix="egress", data=b"\x89PNG\r\n\x1a\nx",
    )
    project = await session.get(Project, artifact.project_id)
    assert project is not None
    await SourceUseService(session, project=project, actor=user).declare(
        artifact_id=artifact.id, allowed_uses=["creation", "external_processing"],
        statement="Synthetic source for the domain test", request_key="reference-purpose",
    )
    settings = Settings(
        app_env="test",
        reference_public_base_url="https://references.example",
        reference_token_ttl_seconds=60,
    )
    seed = await seed_reference_delivery(
        session, project=project, owner=user, source=artifact, allowed=True,
    )
    from app.providers import reference_delivery

    monkeypatch.setattr(reference_delivery, "get_settings", lambda: settings)
    resolved = await resolve_reference_for_runtime(
        session, project=project, run=seed.run, role="reference_image", artifact=artifact,
        content_bytes=None, mime_type=artifact.mime_type, fingerprint=artifact.content_hash,
        provider_type=seed.connection.provider_type, reference_transport="public_url",
        reference_authority=seed.authority,
    )
    assert resolved.content_url is not None
    token = resolved.content_url.rsplit("/", 1)[-1]
    record = await session.scalar(select(ArtifactReferenceToken))
    assert record is not None and record.egress_admission is not None
    assert record.egress_admission["schema_version"] == 2
    assert record.egress_admission["destination_revision_id"] == str(seed.destination.id)
    assert (await resolve_public_reference(session, token=token)).artifact_id == artifact.id

    policy = ProjectDataPolicy(session, actor=user, project=project)
    await policy.put(
        expected_revision=1, mode="allowlisted",
        allowed_destination_revision_ids=[str(seed.destination.id)],
        allowed_purposes=["image_generation"],
    )
    with pytest.raises(ValidationAppError) as missing_purpose:
        await issue_artifact_reference(
            session, artifact=artifact, project=project, run=seed.run,
            authority=seed.authority,
        )
    assert missing_purpose.value.details["code"] == "EGRESS_PURPOSE_NOT_ALLOWED"
    assert await session.scalar(
        select(func.count()).select_from(ArtifactReferenceToken)
    ) == 1

    from app.api.v1.models import provider_reference_get, provider_reference_head

    async def unexpected_io(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("a denied reference must not read object bytes")

    from app.api.v1 import models as provider_references

    monkeypatch.setattr(provider_references, "read_public_reference_bytes", unexpected_io)
    for handler, method in ((provider_reference_get, "GET"), (provider_reference_head, "HEAD")):
        with pytest.raises(NotFoundError):
            await handler(token, _request(method), session)
    await policy.put(
        expected_revision=2, mode="local_only",
        allowed_destination_revision_ids=[], allowed_purposes=[],
    )
    with pytest.raises(ValidationAppError) as local:
        await issue_artifact_reference(
            session, artifact=artifact, project=project, run=seed.run,
            authority=seed.authority, settings=settings,
        )
    assert local.value.details["code"] == "EGRESS_LOCAL_ONLY"
    await policy.put(
        expected_revision=3, mode="allowlisted",
        allowed_destination_revision_ids=[str(seed.destination.id)],
        allowed_purposes=["image_generation", "reference_delivery"],
    )
    assert (await resolve_public_reference(session, token=token)).artifact_id == artifact.id
    record.egress_admission = {"schema_version": 1, "decision": "allowed"}
    await session.flush()
    with pytest.raises(NotFoundError):
        await resolve_public_reference(session, token=token)


@pytest.mark.parametrize("public_item", [False, True], ids=["private-frozen-leaf", "public-item"])
async def test_reference_issue_and_fetch_recheck_frozen_production_origins(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    public_item: bool,
) -> None:
    from app.api.v1.models import provider_reference_get, provider_reference_head
    from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
    from app.assets.public_assets import (
        ProjectPublicAssetLinkService,
        PublicAssetService,
        PublicDisplay,
    )

    owner = User(
        email=f"source-proof-{uuid4()}@example.com", display_name="Owner", password_hash="x"
    )
    session.add(owner)
    await session.flush()
    workspace = Workspace(owner_user_id=owner.id, name="Synthetic provenance")
    session.add(workspace)
    await session.flush()
    blob = b"\x89PNG\r\n\x1a\nsynthetic-derived-image"
    output = await _seed_artifact(
        session, user=owner, workspace=workspace, suffix="derived", data=blob
    )
    project = await session.get(Project, output.project_id)
    assert project is not None
    ancestor = Artifact(
        project_id=project.id,
        artifact_type="image",
        mime_type="image/png",
        storage_state="available",
        object_key=f"fixture/reference-origin/{uuid4()}",
        content_hash=hashlib.sha256(b"ancestor").hexdigest(),
        byte_size=8,
    )
    session.add(ancestor)
    await session.flush()
    uses = SourceUseService(session, project=project, actor=owner)
    purposes = ["creation", "external_processing"]
    if public_item:
        purposes.append("library_reference")
    await uses.declare(
        artifact_id=output.id,
        allowed_uses=purposes,
        statement="Synthetic result",
        request_key="result-use",
    )
    initial_ancestor = None
    if public_item:
        initial_ancestor = await uses.declare(
            artifact_id=ancestor.id,
            allowed_uses=purposes,
            statement="Synthetic public origin",
            request_key="origin-use",
        )
    await seed_reference_result(
        session, project=project, owner=owner, artifact=output, source=ancestor,
        source_revision=initial_ancestor,
    )
    seed = await seed_reference_delivery(
        session, project=project, owner=owner, source=output, allowed=True
    )
    settings = Settings(app_env="test", reference_public_base_url="https://references.example")
    public_identity: dict[str, UUID] = {}
    if public_item:
        library = PublicAssetService(session, actor=owner)
        preview = await library.adoption_eligibility(project.id, artifact_id=output.id)
        assert preview.status == "available"
        adopted = await AssetFromArtifactService(session).create_with_receipt(
            project_id=project.id,
            actor=owner,
            request=AssetFromArtifactRequest(
                kind="image", name="Synthetic material", artifact_id=output.id
            ),
            request_key="adopt-reference-result",
            public_display=PublicDisplay("Synthetic material", "", []),
            eligibility_fingerprint=preview.eligibility_fingerprint,
        )
        assert adopted.publication_id is not None
        published = await library.read(adopted.publication_id)
        link, _ = await ProjectPublicAssetLinkService(
            session, actor=owner, project_id=project.id
        ).create(
            publication_id=published.id,
            local_label="fixture",
            request_key="same-project-public-link",
        )
        public_identity = {
            "publication_id": published.id,
            "publication_item_id": published.items[0].id,
            "public_asset_link_id": link.id,
            "owner_user_id": owner.id,
        }

    async def issue(**identity: UUID):
        return await issue_artifact_reference(
            session,
            artifact=output,
            project=project,
            run=seed.run,
            authority=seed.authority,
            settings=settings,
            **identity,
        )

    issued = await issue(**public_identity)
    token = issued.url.rsplit("/", 1)[-1]
    assert (await provider_reference_get(token, _request("GET"), session)).body == blob
    private_token = (await issue()).url.rsplit("/", 1)[-1] if public_item else None
    await uses.declare(
        artifact_id=ancestor.id,
        allowed_uses=["creation", "external_processing"]
        if public_item
        else ["external_processing"],
        expected_version=initial_ancestor.result_version if initial_ancestor else 0,
        statement="Synthetic current use narrowed",
        request_key="restrict-origin",
    )
    if private_token is not None:
        assert (
            await resolve_public_reference(session, token=private_token)
        ).artifact_id == output.id
    with pytest.raises(ValidationAppError) as blocked:
        await issue(**public_identity)
    assert blocked.value.details["code"] == "SOURCE_USE_BLOCKED"
    assert await session.scalar(select(func.count(ArtifactReferenceToken.id))) == (
        2 if public_item else 1
    )

    async def unexpected_io(**kwargs):
        raise AssertionError("A denied reference touched the object store")

    store = get_object_store()
    for name in ("get_bytes", "get_size", "get_range"):
        monkeypatch.setattr(store, name, unexpected_io)
    for handler, method in ((provider_reference_get, "GET"), (provider_reference_head, "HEAD")):
        with pytest.raises(NotFoundError):
            await handler(token, _request(method), session)
