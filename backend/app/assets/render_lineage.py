"""Read-time proof for new uses of media with frozen production and render origins."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import current_access_scope
from app.shared.errors import NotFoundError


def source_scope_parameters(session: AsyncSession) -> dict[str, object]:
    """Bind the authenticated actor and workspace for a protected source read."""
    scope = current_access_scope(session)
    if scope is None or scope.workspace_id is None:
        raise NotFoundError("Source scope not found")
    return {"actor": scope.user_id, "workspace": scope.workspace_id, "active": scope.project_id}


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
    if session.get_bind().dialect.name == "postgresql":
        return bool(await session.scalar(
            text(
                "SELECT app.project_production_origins("
                ":project,:artifact,CAST(:purposes AS text[]),:check_render,"
                ":actor,:workspace,:active)"
            ),
            {"project": project_id, "artifact": artifact_id,
             "purposes": purposes, "check_render": check_render,
             **source_scope_parameters(session)},
        ))
    query = sqlite_production_lineage(":artifact", ":purposes")
    if check_render:
        query = "SELECT (" + sqlite_render_lineage(":artifact") + ") AND (" + query + ")"
    encoded_purposes = None if purposes is None else json.dumps(purposes)
    return bool(await session.scalar(
        text(query),
        {"artifact": artifact_id.hex, "purposes": encoded_purposes},
    ))


async def render_origins_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID
) -> bool:
    if session.get_bind().dialect.name == "postgresql":
        return bool(
            await session.scalar(
                text(
                    "SELECT app.project_render_origins("
                    ":project,:artifact,:actor,:workspace,:active)"
                ),
                {"project": project_id, "artifact": artifact_id,
                 **source_scope_parameters(session)},
            )
        )
    return bool(
        await session.scalar(
            text(
                "SELECT (" + sqlite_render_lineage(":artifact") + ") AND ("
                + sqlite_production_lineage(":artifact", "NULL") + ")"
            ),
            {"artifact": artifact_id.hex},
        )
    )


async def context_origins_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, *,
    purposes: list[ProductionUse], lock: bool,
) -> bool:
    """Recheck protected derived media without entering any source project scope."""
    if lock and session.get_bind().dialect.name == "postgresql":
        return bool(await session.scalar(text(
            "SELECT app.lock_project_context_origins(:project,:artifact,CAST(:purposes AS text[]),"
            ":actor,:workspace,:active)"
        ), {"project": project_id, "artifact": artifact_id, "purposes": purposes,
            **source_scope_parameters(session)}))
    return await _production_origins_available(
        session, project_id, artifact_id, purposes=purposes, check_render=True,
    )
