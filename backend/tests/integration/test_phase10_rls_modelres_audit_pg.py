"""Phase 10 P10-05 RLS audit + 07 §23 Final Model Resolution audit on real PG.

P10-05 (plan 03 §92): every new tenant table must be FORCE RLS with a
project-scoped policy, and cross-project reads must return zero rows. The
schema check covers workspace state / asset version / tag / binding /
experiment / annotation / director assistant / proposal (+ edit session); the
runtime negative test seeds project B rows and verifies they are invisible
under project A's RLS context.

07 §23 (plan 07 §23): the professional formal path must have no real media call
bypassing ExecutionModelResolver. WorkbenchExecutionService.build_plan resolves
through ExecutionModelResolver and create_and_dispatch persists the frozen
resolution into NodeRun.input_snapshot for the worker (no direct provider
HTTP). No secret material is written.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from app.access.models import Project, ProjectCreativeProfile, User, Workspace
from app.api.schemas.storyboard import (
    StoryProposalCreateBody,
)
from app.api.v1.projects import list_workspace_projects
from app.api.v1.storyboard import (
    create_project_story_proposal,
)
from app.assets.models import Asset, AssetVersion, Shot
from app.assets.script_import import import_script
from app.delivery.models import ReviewAnnotation
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.editing.models import EditSession
from app.execution.models import Artifact, NodeRun
from app.production.models import ExperimentBranch, ShotReferenceBinding
from app.production.workbench_execution import (
    WorkbenchExecutionError,
    WorkbenchExecutionInput,
    WorkbenchExecutionService,
)
from app.providers.catalog_loader import hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.schemas import ProjectProfileUpdate
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.model_profiles.slots import ModelSlot
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.security.models import EncryptedProviderCredential
from app.shared.db import set_rls_context
from app.shared.security import hash_password
from pg_support import available, database_url
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.unit.model_infra_fixture import unit_video_manifest


def _postgres_is_available() -> bool:
    return available(database_url())


pytestmark = pytest.mark.skipif(
    os.environ.get("TEST_PG_ENABLED") != "1" or not _postgres_is_available(),
    reason="set TEST_PG_ENABLED=1 with an explicitly configured PostgreSQL target",
)


@pytest.fixture
async def pg_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine(database_url(), pool_pre_ping=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        try:
            yield session
        finally:
            await session.rollback()
    await engine.dispose()


# Tables named by P10-05 plus edit_sessions (P9). All must be FORCE RLS.
P10_05_TABLES = [
    "user_project_preferences",  # workspace state
    "asset_versions",  # asset version
    "asset_tags",
    "asset_tag_links",  # tag
    "shot_reference_bindings",
    "asset_version_references",  # binding
    "experiment_branches",  # experiment
    "review_annotations",  # annotation
    "director_threads",
    "director_messages",  # director assistant
    "director_proposals",
    "director_proposal_items",  # proposal
    "edit_sessions",  # P9 editing
]

_SCRIPT = """# Episode 1 - RLS Rain

Lead: Lin Xia

## Scene 1 - Street / night
Rainy.

### Shot 1 - medium
Visual: Lin Xia turns at the corner
Dialogue: I understand.
Camera: static
"""


async def _seed_user_workspace_projects(session: AsyncSession, suffix: str) -> dict[str, Any]:
    user = User(
        email=f"p10-rls-{suffix}@example.com",
        display_name="P10 RLS owner",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"P10 RLS {suffix}")
    session.add(workspace)
    await session.flush()
    await set_rls_context(session, user_id=user.id, workspace_id=workspace.id)

    project_a = Project(
        workspace_id=workspace.id,
        name=f"Project A {suffix}",
        aspect_ratio="9:16",
        budget_limit=Decimal("0"),
    )
    project_b = Project(
        workspace_id=workspace.id,
        name=f"Project B {suffix}",
        aspect_ratio="9:16",
        budget_limit=Decimal("0"),
    )
    session.add_all([project_a, project_b])
    await session.flush()

    # Project B: historical-style rows in every P10-05 table.
    await set_rls_context(
        session, user_id=user.id, workspace_id=workspace.id, project_id=project_b.id
    )
    _ = await import_script(
        session,
        project_id=project_b.id,
        actor_id=user.id,
        filename=f"rls-{suffix}.md",
        text=_SCRIPT,
        actor=user,
    )
    shot = await session.scalar(
        select(Shot).where(Shot.project_id == project_b.id).order_by(Shot.sort_order).limit(1)
    )
    assert shot is not None

    asset = Asset(
        project_id=project_b.id,
        kind="character",
        name="Lin Xia",
        description="Lead",
        status="active",
        metadata_json={},
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetVersion(
            project_id=project_b.id,
            asset_id=asset.id,
            version_number=1,
            kind="character",
            name="Lin Xia",
            description="Lead",
            metadata_json={},
            status="formal",
            created_by=user.id,
        )
    )
    await session.flush()

    artifact = Artifact(
        project_id=project_b.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"p10-rls/{suffix}/kf.png",
        content_hash="e" * 64,
        mime_type="image/png",
        byte_size=64,
    )
    session.add(artifact)
    await session.flush()

    session.add(
        ReviewAnnotation(
            project_id=project_b.id,
            shot_id=shot.id,
            created_by=user.id,
            note="drift",
            status="open",
        )
    )
    thread = DirectorThread(
        project_id=project_b.id,
        scope_type="project",
        scope_entity_id=project_b.id,
        title="B thread",
        created_by=user.id,
    )
    session.add(thread)
    await session.flush()
    session.add(
        DirectorMessage(
            thread_id=thread.id,
            project_id=project_b.id,
            role="assistant",
            content="advice",
        )
    )
    proposal = DirectorProposal(
        project_id=project_b.id,
        thread_id=thread.id,
        scope_type="shot",
        scope_entity_id=shot.id,
        status="pending",
        created_by=user.id,
    )
    session.add(proposal)
    await session.flush()
    session.add(
        DirectorProposalItem(
            proposal_id=proposal.id, project_id=project_b.id, command="shot.update_design"
        )
    )
    session.add(
        ExperimentBranch(
            project_id=project_b.id,
            source_shot_id=shot.id,
            name="B exp",
            idempotency_key=f"exp-{suffix}",
            status="draft",
            created_by=user.id,
        )
    )
    session.add(
        ShotReferenceBinding(
            project_id=project_b.id,
            shot_id=shot.id,
            purpose="identity",
            resolution_mode="current_formal",
            asset_id=asset.id,
            stage="image",
            created_by=user.id,
        )
    )
    session.add(
        EditSession(
            project_id=project_b.id,
            name="B edit",
            timeline={"clips": []},
            production_lineage={},
            created_by=user.id,
        )
    )
    await session.flush()
    return {
        "user": user,
        "workspace": workspace,
        "project_a": project_a,
        "project_b": project_b,
        "shot": shot,
    }


@pytest.mark.asyncio
async def test_phase10_rls_tables_forced_pg(pg_session: AsyncSession) -> None:
    """P10-05 schema audit: every listed table is FORCE RLS with >=1 policy."""
    rows = (
        await pg_session.execute(
            text(
                "SELECT c.relname, c.relforcerowsecurity, count(p.polname) AS policies "
                "FROM pg_class c "
                "LEFT JOIN pg_policy p ON p.polrelid = c.oid "
                "WHERE c.relkind='r' "
                "AND c.relnamespace=(SELECT oid FROM pg_namespace WHERE nspname='public') "
                "GROUP BY c.relname, c.relforcerowsecurity"
            )
        )
    ).all()
    by_name = {row[0]: (row[1], row[2]) for row in rows}
    missing: list[str] = []
    for table in P10_05_TABLES:
        forced, policies = by_name.get(table, (False, 0))
        if not forced or policies < 1:
            missing.append(f"{table}(forced={forced}, policies={policies})")
    assert not missing, "P10-05 tables missing FORCE RLS or policies: " + ", ".join(missing)


@pytest.mark.asyncio
async def test_workspace_project_list_rebinds_profile_scope_pg(
    pg_session: AsyncSession,
) -> None:
    """Workspace lobby reads each Creative Profile under its Project RLS scope."""
    suffix = uuid4().hex[:8]
    user = User(
        email=f"project-list-{suffix}@example.com",
        display_name="Project list owner",
        password_hash=hash_password("password123"),
    )
    pg_session.add(user)
    await pg_session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"Project list {suffix}")
    pg_session.add(workspace)
    await pg_session.flush()

    projects = [
        Project(
            workspace_id=workspace.id,
            name=f"Project {number} {suffix}",
            aspect_ratio="9:16",
            budget_limit=Decimal("0"),
        )
        for number in (1, 2)
    ]
    pg_session.add_all(projects)
    await pg_session.flush()
    pg_session.add_all(
        [
            ProjectCreativeProfile(
                project_id=project.id,
                start_type="FREE",
                selected_style_ids=[],
                selected_skill_ids=[],
                asset_slot_requirements={"required": [], "optional": []},
                strategy_snapshot={"source": "free"},
            )
            for project in projects
        ]
    )
    await pg_session.flush()

    await pg_session.execute(text("SET LOCAL ROLE dramaforge_app"))
    pg_session.info["selected_workspace_id"] = workspace.id
    await set_rls_context(
        pg_session,
        user_id=user.id,
        workspace_id=workspace.id,
    )

    reads = await list_workspace_projects(workspace.id, user, pg_session)
    assert {read.id for read in reads} == {project.id for project in projects}
    assert all(read.creative_profile.project_id == read.id for read in reads)


@pytest.mark.asyncio
async def test_story_proposal_create_rebinds_scope_after_commit_pg(
    pg_session: AsyncSession,
) -> None:
    """A create response keeps its typed diff visible after its internal commit."""
    suffix = uuid4().hex[:8]
    user = User(
        email=f"story-create-{suffix}@example.com",
        display_name="Story create owner",
        password_hash=hash_password("password123"),
    )
    pg_session.add(user)
    await pg_session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"Story create {suffix}")
    pg_session.add(workspace)
    await pg_session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"Story create {suffix}",
        aspect_ratio="9:16",
        budget_limit=Decimal("0"),
    )
    pg_session.add(project)
    await pg_session.commit()

    # SET ROLE is session-scoped, while the route's commit clears app.* GUCs.
    # This mirrors the permanently non-bypass role used by the API container.
    await pg_session.execute(text("SET ROLE dramaforge_app"))
    pg_session.info["selected_workspace_id"] = workspace.id
    await set_rls_context(
        pg_session,
        user_id=user.id,
        workspace_id=workspace.id,
        project_id=project.id,
    )
    try:
        response = await create_project_story_proposal(
            project.id,
            StoryProposalCreateBody(
                idempotency_key=f"story-create-{suffix}",
                brief="RLS response proof",
                filename="story-create.md",
                draft_text=_SCRIPT,
            ),
            user,
            pg_session,
            None,
        )
        assert response.status == "pending"
        assert response.operations
        assert {operation.command for operation in response.operations} >= {
            "story.set_script_document",
            "story.upsert_episode",
            "story.upsert_scene",
            "story.upsert_shot",
        }
    finally:
        await pg_session.rollback()
        await pg_session.execute(text("RESET ROLE"))


@pytest.mark.asyncio
async def test_phase10_rls_cross_project_negative_pg(pg_session: AsyncSession) -> None:
    """P10-05 runtime negative: project B rows are invisible under project A context."""
    suffix = uuid4().hex[:8]
    seed = await _seed_user_workspace_projects(pg_session, suffix)
    project_a = seed["project_a"]
    project_b = seed["project_b"]

    # Run the read phase as the non-bypass application role so RLS is enforced
    # (the dramaforge test role is SUPERUSER/BYPASSRLS and would skip RLS).
    await pg_session.execute(text("SET LOCAL ROLE dramaforge_app"))
    # Under project A context, project B rows must be invisible.
    await set_rls_context(
        pg_session,
        user_id=seed["user"].id,
        workspace_id=seed["workspace"].id,
        project_id=project_a.id,
    )
    queries: list[tuple[str, Any]] = [
        ("asset_versions", select(AssetVersion.id).where(AssetVersion.project_id == project_b.id)),
        (
            "review_annotations",
            select(ReviewAnnotation.id).where(ReviewAnnotation.project_id == project_b.id),
        ),
        (
            "director_threads",
            select(DirectorThread.id).where(DirectorThread.project_id == project_b.id),
        ),
        (
            "director_messages",
            select(DirectorMessage.id).where(DirectorMessage.project_id == project_b.id),
        ),
        (
            "director_proposals",
            select(DirectorProposal.id).where(DirectorProposal.project_id == project_b.id),
        ),
        (
            "director_proposal_items",
            select(DirectorProposalItem.id).where(DirectorProposalItem.project_id == project_b.id),
        ),
        (
            "experiment_branches",
            select(ExperimentBranch.id).where(ExperimentBranch.project_id == project_b.id),
        ),
        (
            "shot_reference_bindings",
            select(ShotReferenceBinding.id).where(ShotReferenceBinding.project_id == project_b.id),
        ),
        ("edit_sessions", select(EditSession.id).where(EditSession.project_id == project_b.id)),
    ]
    leaked: list[str] = []
    for table, query in queries:
        visible = (await pg_session.execute(query)).scalars().all()
        if visible:
            leaked.append(f"{table}:{len(visible)}")
    assert not leaked, "cross-project rows leaked under project A context: " + ", ".join(leaked)

    # Positive control: under project B context the rows ARE visible.
    await set_rls_context(
        pg_session,
        user_id=seed["user"].id,
        workspace_id=seed["workspace"].id,
        project_id=project_b.id,
    )
    assert (
        (
            await pg_session.execute(
                select(EditSession.id).where(EditSession.project_id == project_b.id)
            )
        )
        .scalars()
        .all()
    )


async def _seed_professional_resolution(session: AsyncSession, suffix: str) -> dict[str, Any]:
    user = User(
        email=f"p10-res-{suffix}@example.com",
        display_name="P10 resolution",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"P10 resolution {suffix}")
    session.add(workspace)
    await session.flush()
    await set_rls_context(session, user_id=user.id, workspace_id=workspace.id)
    project = Project(
        workspace_id=workspace.id,
        name=f"Resolution {suffix}",
        aspect_ratio="9:16",
        budget_limit=Decimal("0"),
    )
    session.add(project)
    await session.flush()
    await set_rls_context(
        session, user_id=user.id, workspace_id=workspace.id, project_id=project.id
    )

    _ = await import_script(
        session,
        project_id=project.id,
        actor_id=user.id,
        filename=f"res-{suffix}.md",
        text=_SCRIPT,
        actor=user,
    )
    shot = await session.scalar(
        select(Shot).where(Shot.project_id == project.id).order_by(Shot.sort_order).limit(1)
    )
    assert shot is not None
    keyframe = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"p10-res/{suffix}/formal.png",
        content_hash="a1" * 32,
        mime_type="image/png",
        byte_size=128,
    )
    session.add(keyframe)
    await session.flush()
    shot.formal_keyframe_artifact_id = keyframe.id
    await session.flush()

    manifest = unit_video_manifest()
    model_id = f"p10-res-{suffix}"
    entry = ModelCatalogEntry(
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        model_id=model_id,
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
    credential_revision = EncryptedProviderCredential(
        workspace_id=workspace.id,
        provider="agnes",
        revision_no=1,
        ciphertext="test-ciphertext",
        key_version="test-key-version",
    )
    session.add_all([entry, credential_revision])
    await session.flush()
    connection = ProviderConnection(
        workspace_id=workspace.id,
        provider_type="agnes",
        display_name="Agnes",
        base_url="https://api.agnes-ai.cn",
        protocol_profile="agnes_cn_v1",
        credential_id=credential_revision.id,
        credential_revision=credential_revision.revision_no,
        enabled=True,
        verification_status="verified",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(connection)
    await session.flush()
    # New Professional execution requires the exact immutable connection
    # revision.  Keep this PG seed aligned with the production service rather
    # than weakening the fail-closed missing-revision behavior.
    connection_revision = ProviderConnectionRevision(
        connection_id=connection.id,
        revision_no=1,
        provider_type=connection.provider_type,
        protocol_profile=connection.protocol_profile,
        base_url=connection.base_url,
        credential_revision_id=credential_revision.id,
    )
    session.add(connection_revision)
    await session.flush()
    binding = ProviderModelBinding(
        workspace_id=workspace.id,
        connection_id=connection.id,
        media_type="video",
        model_id=model_id,
        purpose="video",
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        quality_gated=True,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id=model_id,
        invoke_model_value=model_id,
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(binding)
    await session.flush()
    profile = ProductionModelProfile(
        workspace_id=workspace.id,
        project_id=project.id,
        name="Default video",
        version=1,
        is_default=True,
        video_model_binding_id=binding.id,
        bindings={
            ModelSlot.VIDEO_SHOT.value: {
                "slot": ModelSlot.VIDEO_SHOT.value,
                "model_id": f"binding:{binding.id}",
                "native_options": {"seed": 7},
                "enabled": True,
            }
        },
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(profile)
    await session.flush()
    return {
        "user": user,
        "workspace": workspace,
        "project": project,
        "shot": shot,
        "binding": binding,
        "keyframe": keyframe,
        "credential_revision": credential_revision,
        "connection_revision": connection_revision,
    }


@pytest.mark.asyncio
async def test_phase10_professional_resolution_no_bypass_pg(pg_session: AsyncSession) -> None:
    """07 §23: professional path resolves via ExecutionModelResolver only."""
    suffix = uuid4().hex[:8]
    seed = await _seed_professional_resolution(pg_session, suffix)
    project = seed["project"]
    shot = seed["shot"]
    binding = seed["binding"]
    user = seed["user"]
    credential_revision = seed["credential_revision"]
    connection_revision = seed["connection_revision"]
    await set_rls_context(
        pg_session, user_id=user.id, workspace_id=seed["workspace"].id, project_id=project.id
    )

    service = WorkbenchExecutionService(pg_session, user_id=user.id)
    request = WorkbenchExecutionInput(
        project_id=project.id,
        stage="video",
        shot_id=shot.id,
        prompt="Lin Xia turns at the corner",
        semantic_intent={"action": "turn"},
        mode_id="explicit_binding",
    )
    # Older profile options block generation until the user confirms an exact
    # current selection. The old slot remains available as historical evidence.
    with pytest.raises(WorkbenchExecutionError) as invalid_profile:
        await service.build_plan(project=project, execution_input=request)
    assert invalid_profile.value.details["code"] == "MODEL_MEDIA_REVIEW_REQUIRED"
    assert (
        await pg_session.scalar(select(NodeRun.id).where(NodeRun.project_id == project.id)) is None
    )
    profiles = ProductionModelProfileService(pg_session)
    review = await profiles.read_project_configuration(project)
    assert review.migration_state == "needs_review" and review.review_fingerprint
    updated = await profiles.save_project_configuration(
        project=project,
        actor_id=user.id,
        body=ProjectProfileUpdate.model_validate({
            "expected_version": review.version,
            "media": {"image": None, "video": {"model_binding_id": binding.id}, "voice": None},
            "resolve_configuration": {"review_fingerprint": review.review_fingerprint},
        }),
    )
    archived_slot = updated.bindings["historical_media_slots"][ModelSlot.VIDEO_SHOT.value]
    assert archived_slot["native_options"] == {"seed": 7}
    assert ModelSlot.VIDEO_SHOT.value not in updated.bindings

    original_design = shot.director_state
    shot.director_state = {"generation_settings": {"video": {"native_options": {"seed": 7}}}}
    await pg_session.flush()
    with pytest.raises(WorkbenchExecutionError) as invalid_shot:
        await service.build_plan(project=project, execution_input=request)
    assert invalid_shot.value.details["code"] == "MODEL_OPTION_UNDECLARED"
    assert invalid_shot.value.details["option"] == "seed"
    assert (
        await pg_session.scalar(select(NodeRun.id).where(NodeRun.project_id == project.id)) is None
    )
    shot.director_state = original_design
    await pg_session.flush()
    plan = await service.build_plan(project=project, execution_input=request)
    assert plan.resolved_model.status == "RESOLVED"
    assert plan.resolved_model.source == "project_profile"
    assert plan.resolved_model.provider_model_binding_id == binding.id
    assert plan.resolved_model.catalog_entry_id is not None
    assert plan.connection_revision_id == connection_revision.id
    assert plan.credential_revision_id == credential_revision.id
    assert plan.resolved_model.provider_connection_revision_id == connection_revision.id
    assert plan.resolved_model.credential_revision_id == credential_revision.id
    assert plan.resolved_model.native_options == {}
    assert not plan.capability_gaps

    run = await service.create_and_dispatch(project=project, execution_input=request)
    await pg_session.flush()
    stored = await pg_session.scalar(select(NodeRun.input_snapshot).where(NodeRun.id == run.id))
    assert stored is not None
    workbench_plan = stored.get("workbench_plan") or {}
    assert workbench_plan.get("resolved_model", {}).get("status") == "RESOLVED"
    assert workbench_plan.get("resolved_model", {}).get("provider_model_binding_id") == str(
        binding.id
    )
    assert workbench_plan.get("connection_revision_id") == str(connection_revision.id)
    assert workbench_plan.get("credential_revision_id") == str(credential_revision.id)
    # frozen identity travels to the worker; no direct provider HTTP at dispatch.
    assert run.status == "queued"
    assert stored.get("node_key") == "video"


async def test_editing_recovery_reads_obey_runtime_role_and_frozen_scope_pg(
    pg_session: AsyncSession,
) -> None:
    from app.api.v1.review_editing import get_edit_session_final_films, list_edit_sessions
    from app.editing.adapter import EditingAdapter
    from app.production.final_film import _ensure_final_graph, list_final_film_jobs
    from app.shared.errors import NotFoundError

    seeded = await _seed_user_workspace_projects(pg_session, uuid4().hex[:8])
    user, workspace = seeded["user"], seeded["workspace"]
    project_a, project_b = seeded["project_a"], seeded["project_b"]
    await set_rls_context(
        pg_session, user_id=user.id, workspace_id=workspace.id, project_id=project_b.id
    )
    edit = await pg_session.scalar(
        select(EditSession).where(EditSession.project_id == project_b.id)
    )
    assert edit is not None
    graph, node, _version = await _ensure_final_graph(
        pg_session, project_id=project_b.id, actor_id=user.id
    )
    run = NodeRun(
        project_id=project_b.id,
        graph_version_id=graph.current_version_id,
        graph_node_id=node.id,
        created_by=user.id,
        attempt_no=1,
        idempotency_key=f"recovery-{uuid4()}",
        input_hash="c" * 64,
        status="queued",
        input_snapshot={
            "edit_session_id": str(edit.id),
            "timeline_version": 7,
            "timeline": {"clips": []},
        },
    )
    pg_session.add(run)
    await pg_session.flush()
    run_id, edit_id = run.id, edit.id
    await pg_session.execute(text("SET LOCAL ROLE dramaforge_app"))
    pg_session.info["selected_workspace_id"] = workspace.id
    await set_rls_context(
        pg_session, user_id=user.id, workspace_id=workspace.id, project_id=project_a.id
    )
    assert await EditingAdapter(pg_session).list_sessions(project_id=project_b.id) == []
    with pytest.raises(NotFoundError):
        await list_final_film_jobs(pg_session, project_id=project_a.id, edit_session_id=edit_id)
    # A separate HTTP request starts with user/workspace context, not the
    # previous negative probe's project-A transaction scope.
    await set_rls_context(pg_session, user_id=user.id, workspace_id=workspace.id)
    rows = await list_edit_sessions(project_id=project_b.id, user=user, session=pg_session)
    assert [row.id for row in rows] == [edit_id]
    history = await get_edit_session_final_films(
        project_id=project_b.id, session_id=edit_id, user=user, session=pg_session
    )
    assert [job.node_run_id for job in history] == [run_id]
    assert history[0].timeline_version == 7
    assert history[0].result is None
    assert not pg_session.new and not pg_session.dirty


@pytest.mark.asyncio
async def test_asset_mutation_responses_keep_tags_across_commit_pg(
    pg_session: AsyncSession,
) -> None:
    from app.api.schemas.storyboard import (
        AssetFromArtifactBody,
    )
    from app.api.v1.storyboard import (
        _asset_tag_names,
        create_asset_from_artifact,
        recycle_asset,
        restore_asset,
    )
    from app.assets.models import AssetTag, AssetTagLink
    from starlette.responses import Response

    user = User(email=f"tag-response-{uuid4().hex}@example.com", display_name="Owner",
                password_hash=hash_password("password123"))
    pg_session.add(user)
    await pg_session.flush()
    workspace = Workspace(owner_user_id=user.id, name="Tags")
    pg_session.add(workspace)
    await pg_session.flush()
    project = Project(workspace_id=workspace.id, name="Tags", aspect_ratio="9:16", budget_limit=0)
    pg_session.add(project)
    await pg_session.flush()
    artifact = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"test-tag-response/{project.id}/lead.png",
        content_hash="a" * 64,
        mime_type="image/png",
        byte_size=64,
    )
    pg_session.add(artifact)
    await pg_session.flush()
    await pg_session.commit()
    body = AssetFromArtifactBody(
        kind="character", name="Lead", artifact_id=artifact.id, reference_role="front_face",
    )
    # The session-scoped role survives each endpoint commit; LOCAL GUCs do not.
    await pg_session.execute(text("SET ROLE dramaforge_app"))
    pg_session.info["selected_workspace_id"] = workspace.id
    try:
        await set_rls_context(
            pg_session, user_id=user.id, workspace_id=workspace.id, project_id=project.id,
        )
        original = await create_asset_from_artifact(
            project_id=project.id, body=body, user=user, session=pg_session, _csrf=None,
            response=Response(), idempotency_key="replay-tagged-card",
        )
        assert original.accepted_asset_revision == 1 and original.publication_id is None
        await set_rls_context(
            pg_session, user_id=user.id, workspace_id=workspace.id, project_id=project.id,
        )
        tag = AssetTag(project_id=project.id, name="lead", normalized_name="lead")
        pg_session.add(tag)
        await pg_session.flush()
        pg_session.add(AssetTagLink(asset_id=original.asset_id, tag_id=tag.id))
        await pg_session.commit()
        for endpoint in (recycle_asset, restore_asset):
            await set_rls_context(pg_session, user_id=user.id, workspace_id=workspace.id,
                                  project_id=project.id)
            response = await endpoint(project_id=project.id, asset_id=original.asset_id, user=user,
                                      session=pg_session, _csrf=None)
            assert response.tags == ["lead"]
            assert await _asset_tag_names(pg_session, original.asset_id) == []
        await set_rls_context(pg_session, user_id=user.id, workspace_id=workspace.id,
                              project_id=project.id)
        replay_response = Response()
        replay = await create_asset_from_artifact(
            project_id=project.id,
            body=body,
            user=user,
            session=pg_session,
            response=replay_response,
            _csrf=None,
            idempotency_key="replay-tagged-card",
        )
        assert replay_response.status_code == 200
        assert replay == original
    finally:
        await pg_session.rollback()
        await pg_session.execute(text("RESET ROLE"))
        await pg_session.commit()


@pytest.mark.asyncio
async def test_terminal_execution_changed_is_emitted_by_database_pg(
    pg_session: AsyncSession,
) -> None:
    from app.events.models import EventLog, OutboxEvent
    from app.execution.models import GraphNode
    from app.production.models import GraphVersion, ProductionGraph

    seeded = await _seed_user_workspace_projects(pg_session, uuid4().hex[:8])
    project, shot, user = seeded["project_b"], seeded["shot"], seeded["user"]
    graph = ProductionGraph(project_id=project.id, scope_type="shot", scope_entity_id=shot.id,
                            template_key="shot-p0-v1", created_by=user.id)
    pg_session.add(graph)
    await pg_session.flush()
    version = GraphVersion(graph_id=graph.id, version_number=1, definition_hash="f" * 64)
    pg_session.add(version)
    await pg_session.flush()
    node = GraphNode(graph_version_id=version.id, node_key="video", node_type="video",
                     display_name="Video")
    pg_session.add(node)
    await pg_session.flush()
    run = NodeRun(project_id=project.id, graph_version_id=version.id, graph_node_id=node.id,
                  idempotency_key=f"notice-{uuid4()}", input_hash="a" * 64, status="running",
                  input_snapshot={"workbench_plan": {}, "shot_id": str(shot.id)},
                  created_by=user.id)
    pg_session.add(run)
    await pg_session.flush()
    await pg_session.execute(text("SET LOCAL ROLE dramaforge_app"))
    await set_rls_context(pg_session, user_id=user.id, workspace_id=seeded["workspace"].id,
                          project_id=project.id)
    run.status = "failed"
    await pg_session.flush()
    notices = list(await pg_session.scalars(select(EventLog).where(
        EventLog.aggregate_id == shot.id, EventLog.event_type == "execution_changed")))
    assert len(notices) == 1
    assert notices[0].payload["notice"]["node_run_id"] == str(run.id)
    outbox = await pg_session.scalar(select(OutboxEvent).where(
        OutboxEvent.event_id == notices[0].event_id, OutboxEvent.topic == "production.facts.v1"))
    assert outbox is not None
    # Rolled-back facts and notices disappear together.
    notice_id = notices[0].event_id
    await pg_session.rollback()
    assert await pg_session.scalar(select(EventLog).where(EventLog.event_id == notice_id)) is None
    assert await pg_session.scalar(select(OutboxEvent).where(
        OutboxEvent.event_id == notice_id,
    )) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("archived_downstream", [False, True])
async def test_branch_history_keeps_run_states_under_the_runtime_role_pg(
    pg_session: AsyncSession,
    archived_downstream: bool,
) -> None:
    from app.api.v1.production import production_candidate_branch_history
    from app.execution.branches import is_retired_experiment_run
    from app.execution.models import GraphNode
    from app.production.models import GraphVersion, ProductionGraph

    seeded = await _seed_user_workspace_projects(pg_session, uuid4().hex[:8])
    project, shot, user = seeded["project_b"], seeded["shot"], seeded["user"]
    branch = ExperimentBranch(
        id=uuid4(), name="Archived branch", idempotency_key=f"history-{uuid4()}",
        project_id=project.id, created_by=user.id, source_shot_id=shot.id,
    )
    pg_session.add(branch)
    await pg_session.flush()
    graph = ProductionGraph(project_id=project.id, scope_type="shot", scope_entity_id=shot.id,
                            template_key="shot-p0-v1", created_by=user.id)
    pg_session.add(graph)
    await pg_session.flush()
    version = GraphVersion(graph_id=graph.id, version_number=1, definition_hash="a" * 64)
    pg_session.add(version)
    await pg_session.flush()
    node = GraphNode(graph_version_id=version.id, node_key="video", node_type="video",
                     display_name="Video")
    pg_session.add(node)
    await pg_session.flush()
    branch_snapshot = (
        {"execution_branch": "formal"} if archived_downstream else {"experiment_id": str(branch.id)}
    )
    run = NodeRun(project_id=project.id, graph_version_id=version.id, graph_node_id=node.id,
                  idempotency_key=f"exp-{uuid4()}", input_hash="c" * 64, status="failed",
                  input_snapshot={**branch_snapshot, "node_key": "video"},
                  created_by=user.id)
    pg_session.add(run)
    await pg_session.flush()
    if archived_downstream:
        branch.status = "accepted"
        branch.comparison = {
            "adoption_scope": "keyframe_rerun_downstream", "downstream_run_ids": [str(run.id)],
        }
    else:
        branch.status = "running"
        branch.parameters = {**branch.parameters, "run_ids": [str(run.id)]}
    await pg_session.commit()
    await pg_session.execute(text("SET ROLE dramaforge_app"))
    pg_session.info["selected_workspace_id"] = seeded["workspace"].id
    try:
        await set_rls_context(pg_session, user_id=user.id, workspace_id=seeded["workspace"].id,
                              project_id=project.id)
        assert await is_retired_experiment_run(pg_session, run)
        history = await production_candidate_branch_history(
            project_id=project.id, user=user, session=pg_session, shot_id=shot.id,
        )
        archived = next(item for item in history.items if item.id == branch.id)
        assert archived.idempotency_key == branch.idempotency_key
        run_id = run.id
        assert archived.runs[0].id == run_id and archived.runs[0].status == "failed"
        assert await pg_session.scalar(select(NodeRun.id).where(NodeRun.id == run_id)) == run_id
        # Stay in the runtime role while checking that the other project cannot read it.
        await set_rls_context(pg_session, user_id=user.id, workspace_id=seeded["workspace"].id,
                              project_id=seeded["project_a"].id)
        assert await pg_session.scalar(select(NodeRun.id).where(NodeRun.id == run_id)) is None
    finally:
        await pg_session.rollback()
        await pg_session.execute(text("RESET ROLE"))
        await pg_session.commit()


@pytest.mark.asyncio
async def test_synchronous_image_receipt_is_discovered_without_remote_id_pg(
    pg_session: AsyncSession,
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.execution.models import GraphNode, ProviderOperation
    from app.execution.synchronous_results import SynchronousImageReceipt
    from app.production.models import GraphVersion, ProductionGraph
    from app.shared.db import list_resumable_provider_node_run_rls_scopes

    seeded = await _seed_user_workspace_projects(pg_session, uuid4().hex[:8])
    project, shot, user = seeded["project_b"], seeded["shot"], seeded["user"]
    graph = ProductionGraph(project_id=project.id, scope_type="shot", scope_entity_id=shot.id,
                            template_key="shot-p0-v1", created_by=user.id)
    pg_session.add(graph)
    await pg_session.flush()
    version = GraphVersion(graph_id=graph.id, version_number=1, definition_hash="d" * 64)
    pg_session.add(version)
    await pg_session.flush()
    node = GraphNode(graph_version_id=version.id, node_key="keyframe", node_type="keyframe",
                     display_name="Keyframe")
    pg_session.add(node)
    await pg_session.flush()
    stale = datetime.now(UTC) - timedelta(hours=2)
    run = NodeRun(project_id=project.id, graph_version_id=version.id, graph_node_id=node.id,
                  idempotency_key=f"sync-{uuid4()}", input_hash="e" * 64, status="running",
                  input_snapshot={"shot_id": str(shot.id)}, created_by=user.id,
                  started_at=stale, created_at=stale)
    pg_session.add(run)
    await pg_session.flush()
    operation = ProviderOperation(node_run_id=run.id, operation_kind="image",
        actual_provider="openai_compatible_media", actual_model="image",
        request_fingerprint="f" * 64, execution_path_version="unified-v1",
        status="submitted", created_at=stale, submitted_at=stale)
    pg_session.add(operation)
    await pg_session.flush()
    operation.response_summary = {"synchronous_result": SynchronousImageReceipt(
        operation_id=operation.id, node_run_id=run.id,
        artifact_uri="https://media.example/received.png",
    ).model_dump(mode="json")}
    await pg_session.commit()
    await pg_session.execute(text("SET ROLE dramaforge_app"))
    try:
        candidates = await list_resumable_provider_node_run_rls_scopes(pg_session, limit=50)
        match = next(scope for run_id, scope in candidates if run_id == run.id)
        assert match.project_id == project.id
        assert match.workspace_id == seeded["workspace"].id
        assert match.user_id == user.id
    finally:
        await pg_session.rollback()
        await pg_session.execute(text("RESET ROLE"))
        await pg_session.commit()
