"""Read-time proof for new uses of media with frozen production and render origins."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import AccessScope, current_access_scope, require_project_scope
from app.access.models import Project, User, Workspace
from app.shared.errors import NotFoundError, ValidationAppError
from app.shared.production_source_evidence import STORY_MEDIA_SOURCES


async def project_source_scope(session: AsyncSession, project_id: UUID) -> AccessScope:
    """Use the authorized project or resolve ownership for an internal source read."""
    require_project_scope(session, project_id)
    scope = current_access_scope(session)
    if scope is not None:
        return scope
    row = (await session.execute(
        select(Workspace.owner_user_id, Workspace.id)
        .join(Project, Project.workspace_id == Workspace.id)
        .join(User, User.id == Workspace.owner_user_id)
        .where(Project.id == project_id, Project.deleted_at.is_(None), User.is_active.is_(True))
    )).one_or_none()
    if row is None:
        raise NotFoundError("Source scope not found")
    actor_id, workspace_id = row
    selected = session.info.get("selected_workspace_id")
    if selected is not None and selected != workspace_id:
        raise NotFoundError("Source scope not found")
    return AccessScope(actor_id, workspace_id, project_id)


def source_scope_parameters(scope: AccessScope, *, sqlite: bool = False) -> dict[str, object]:
    """Bind the same access scope with each driver's UUID representation."""
    identities = {
        "actor": scope.user_id, "workspace": scope.workspace_id, "active": scope.project_id,
    }
    return {
        key: value.hex if sqlite and value is not None else value
        for key, value in identities.items()
    }


ProductionUse = Literal["library_reference", "creation", "export", "external_processing"]


@lru_cache(maxsize=8)
def sqlite_render_lineage(root: str) -> str:
    templates = Path(__file__).with_name("sql")
    return (
        (templates / "render_lineage_v2.sql")
        .read_text(encoding="utf-8")
        .format(
            root=root,
            schema="",
            length="json_array_length",
            json_type="json_type",
            library_allowed=("EXISTS (SELECT 1 FROM json_each(r.allowed_uses) "
                             "WHERE value='library_reference')"),
            array_each="json_each", object_each="json_each", document="text", ordinality="",
            index="CAST(grant_row.key AS integer)",
            render_allowed=(
                "(SELECT count(DISTINCT value) FROM json_each(current_revision.allowed_uses) "
                "WHERE value IN ('creation','export'))=2"
            ),
            cross_edge_match="0", cross_access_current="0", cross_logical_match="0",
        )
    )


@lru_cache(maxsize=8)
def sqlite_production_lineage(root: str, purposes: str) -> str:
    return (
        (Path(__file__).with_name("sql") / "production_origins_v2.sql")
        .read_text(encoding="utf-8")
        .format(
            root=root, schema="", array_each="json_each", object_each="json_each",
            json_type="json_type", length="json_array_length", document="text", ordinality="",
            index="CAST(grant_row.key AS integer)", purpose=purposes,
            requires_declaration=(
                f"EXISTS (SELECT 1 FROM json_each({purposes}) WHERE value='library_reference')"
            ),
            permits_use=(
                f"NOT EXISTS (SELECT 1 FROM json_each({purposes}) required_use "
                "WHERE NOT EXISTS (SELECT 1 FROM json_each(r.allowed_uses) allowed_use "
                "WHERE allowed_use.value=required_use.value))"
            ),
        )
    )


async def production_origins_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, *, purpose: ProductionUse | None,
) -> bool:
    return await _production_origins_available(
        session, project_id, artifact_id, purposes=[purpose] if purpose is not None else None,
        check_render=purpose is not None,
    )


async def reference_source_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, *, public: bool,
) -> bool:
    """Check the approved reference's actual origin and every current source-use declaration."""
    purposes: list[ProductionUse] = ["creation", "external_processing"]
    if public:
        purposes.append("library_reference")
    return await _production_origins_available(
        session, project_id, artifact_id, purposes=purposes, check_render=True,
    )


async def _production_origins_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID,
    *, purposes: list[ProductionUse] | None, check_render: bool,
) -> bool:
    scope = await project_source_scope(session, project_id)
    if session.get_bind().dialect.name == "postgresql":
        return bool(await session.scalar(
            text(
                "SELECT app.project_production_origins("
                ":project,:artifact,CAST(:purposes AS text[]),:check_render,"
                ":actor,:workspace,:active)"
            ),
            {"project": project_id, "artifact": artifact_id,
             "purposes": purposes, "check_render": check_render,
             **source_scope_parameters(scope)},
        ))
    if purposes is not None and not await _workbench_story_available(
        session, project_id, artifact_id, scope.user_id,
    ):
        return False
    query = sqlite_production_lineage(":artifact", ":purposes")
    if check_render:
        query = "SELECT (" + sqlite_render_lineage(":artifact") + ") AND (" + query + ")"
    encoded_purposes = None if purposes is None else json.dumps(purposes)
    return bool(await session.scalar(
        text("SELECT EXISTS (SELECT 1 FROM artifacts WHERE id=:artifact AND project_id=:project) "
             f"AND ({query})"),
        {"artifact": artifact_id.hex, "project": project_id.hex, "purposes": encoded_purposes},
    ))


async def render_origins_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID
) -> bool:
    scope = await project_source_scope(session, project_id)
    if not await _workbench_story_available(session, project_id, artifact_id, scope.user_id):
        return False
    if session.get_bind().dialect.name == "postgresql":
        return bool(
            await session.scalar(
                text(
                    "SELECT app.project_render_origins("
                    ":project,:artifact,:actor,:workspace,:active)"
                ),
                {"project": project_id, "artifact": artifact_id,
                 **source_scope_parameters(scope)},
            )
        )
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM artifacts WHERE id=:artifact AND project_id=:project)"
                " AND (" + sqlite_render_lineage(":artifact") + ") AND ("
                + sqlite_production_lineage(":artifact", "NULL") + ")"
            ),
            {"artifact": artifact_id.hex, "project": project_id.hex},
        )
    )


async def context_origins_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, *,
    purposes: list[ProductionUse], lock: bool,
) -> bool:
    """Recheck protected derived media without entering any source project scope."""
    if lock and session.get_bind().dialect.name == "postgresql":
        scope = await project_source_scope(session, project_id)
        return bool(await session.scalar(text(
            "SELECT app.lock_project_context_origins(:project,:artifact,CAST(:purposes AS text[]),"
            ":actor,:workspace,:active)"
        ), {"project": project_id, "artifact": artifact_id, "purposes": purposes,
            **source_scope_parameters(scope)}))
    return await _production_origins_available(
        session, project_id, artifact_id, purposes=purposes, check_render=True,
    )


async def _workbench_story_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, actor_id: UUID,
) -> bool:
    from app.director.story_media_sources import require_story_media_sources
    from app.execution.models import Artifact, NodeRun

    semantic = NodeRun.input_snapshot["workbench_plan"]["semantic_intent"]
    raw = await session.scalar(
        select(semantic[STORY_MEDIA_SOURCES])
        .select_from(Artifact)
        .join(NodeRun, NodeRun.id == Artifact.produced_by_run_id)
        .where(
            Artifact.id == artifact_id, Artifact.project_id == project_id,
            NodeRun.project_id == project_id,
        )
    )
    if raw is None:
        return True
    if session.get_bind().dialect.name == "postgresql":
        return await _production_origins_available(
            session, project_id, artifact_id, purposes=["creation"], check_render=False,
        )
    project = await session.get(Project, project_id)
    if project is None:
        return False
    try:
        await require_story_media_sources(session, project=project, actor_id=actor_id, raw=raw)
    except (NotFoundError, ValidationAppError):
        return False
    return True
