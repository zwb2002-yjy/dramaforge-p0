"""Phase 10 PostgreSQL fixtures for RLS and proposal-command tests."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.assets.models import Asset, AssetVersion, Shot
from app.assets.script_import import import_script
from app.delivery.models import ReviewAnnotation
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.editing.models import EditSession
from app.execution.models import Artifact
from app.production.models import ExperimentBranch, ShotReferenceBinding
from app.shared.security import hash_password
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
    await select_access_scope(session, user_id=user.id, workspace_id=workspace.id)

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
    await select_access_scope(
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
