"""Resolve a fixed library member without entering the source project's private scope."""

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import MediaSource
from app.assets.public_assets import _sqlite_public_item_sql
from app.assets.render_lineage import source_scope_parameters
from app.shared.errors import NotFoundError, ValidationAppError
from app.shared.production_source_evidence import PublicContextAccess
from app.shared.vision import PublicVisionInput

# CTE names declared by the permitted public-item statement; they are renamed
# when its CTE list is spliced into the vision statement.
_PERMITTED_CTE_NAMES = (
    "candidate", "media", "bounded", "required", "grants", "arcs", "lineage",
    "renders", "selections", "declarations", "producers", "selected",
    "context_selected", "required_revisions", "required_subjects",
)


@lru_cache(maxsize=1)
def _sqlite_sql() -> str:
    library = _sqlite_public_item_sql(publication="NULL")
    template = Path(__file__).with_name("sql") / "public_vision_v1.sql"
    # The permitted statement is a full WITH query whose final SELECT is a
    # projection. Nesting that whole projection inside the candidate WHERE
    # clause (EXISTS (...)) stacks it four parser levels deep and overflows
    # the stack of the older SQLite build used by the quality image (3.40).
    # Keep the template's EXISTS shape (the PG migration shares it and passes
    # a function call) but feed it a flat statement: the CTE list verbatim,
    # then a bare "SELECT 1" over the permitted candidate. CTE names are
    # prefixed so they cannot collide with the vision statement's own CTEs.
    permitted = library.strip()
    marker = "SELECT c.object_key"
    start = permitted.find("candidate AS (")
    with_at = permitted.upper().find("WITH ")
    if with_at < 0 or start < 0 or marker not in permitted or with_at > start:
        raise ValueError("public item SQL has an unexpected shape")
    cte_list = permitted[start:permitted.index(marker)]
    cte_list = cte_list[: cte_list.rfind("\n)") + 2]
    for name in _PERMITTED_CTE_NAMES:
        cte_list = re.sub(rf"\b{name}\b", f"permitted_{name}", cte_list)
    flat = "WITH RECURSIVE " + cte_list + " SELECT 1 FROM permitted_candidate"
    return template.read_text(encoding="utf-8").format(
        schema="", project=":project", item=":item", link=":link", preview=":preview",
        permitted=flat, row_lock="", lock_ctes="", lock_check="",
        external_use="EXISTS (SELECT 1 FROM json_each(r.allowed_uses) "
                     "WHERE value='external_processing')",
        revision_key="SELECT group_concat(revision_id, ',') FROM "
                     "(SELECT revision_id FROM grants ORDER BY revision_id)",
    )


async def _public_visual_row(
    session: AsyncSession, project_id: UUID, part: PublicVisionInput, *,
    preview: bool, lock: bool,
) -> RowMapping | None:
    ids = {"project": project_id, "link": part.public_asset_link_id,
           "item": part.publication_item_id}
    if session.get_bind().dialect.name == "postgresql":
        stmt = text(
            "SELECT * FROM app.public_vision_source(:project,:link,:item,:preview,:lock,"
            ":actor,:workspace,:active)"
        )
        params: dict[str, object] = {
            **ids, "preview": preview, "lock": lock, **source_scope_parameters(session),
        }
    else:
        stmt = text(_sqlite_sql())
        scope = (await session.execute(text(
            "SELECT p.workspace_id, w.owner_user_id FROM projects p "
            "JOIN workspaces w ON p.workspace_id=w.id WHERE p.id=:project"
        ), {"project": project_id.hex})).one_or_none()
        if scope is None:
            return None
        selected = session.info.get("selected_workspace_id") or scope.workspace_id
        params = {key: value.hex for key, value in ids.items()}
        params.update(preview=preview, actor=scope.owner_user_id, workspace=UUID(str(selected)).hex)
    return (await session.execute(stmt, params)).mappings().one_or_none()


async def public_visual_source(
    session: AsyncSession, project_id: UUID, part: PublicVisionInput, *,
    preview: bool = False, lock: bool = False,
) -> tuple[MediaSource, str]:
    row = await _public_visual_row(session, project_id, part, preview=preview, lock=lock)
    if row is None:
        if preview:
            raise NotFoundError("公共画面不可用")
        raise ValidationAppError(
            "公共画面缺少当前外部处理许可", details={"code": "SOURCE_USE_BLOCKED"},
        )
    values = dict(row)
    fields = ("publication_revision", "link_version", "revision_key")
    revisions = [str(values.pop(key)) for key in fields]
    stamp = "|".join([str(part.public_asset_link_id), str(part.publication_item_id), *revisions])
    values.update(id=UUID(str(values["id"])), project_id=UUID(str(values["project_id"])))
    return MediaSource(**values), hashlib.sha256(stamp.encode()).hexdigest()


async def public_media_context_source(
    session: AsyncSession, project_id: UUID, part: PublicVisionInput, *, uses: frozenset[str],
) -> tuple[UUID, PublicContextAccess, dict[UUID, UUID]]:
    """Lock the fixed library member and read only its declaration identities."""
    def blocked() -> ValidationAppError:
        return ValidationAppError(
            "固定公共画面缺少本次制作或交付的来源许可",
            details={"code": "SOURCE_USE_BLOCKED"},
        )

    if session.get_bind().dialect.name == "postgresql":
        rows = (await session.execute(text(
            "SELECT * FROM app.public_media_context_source("
            ":project,:link,:item,:content_hash,CAST(:purposes AS text[]),true,"
            ":actor,:workspace,:active)"
        ), {
            "project": project_id, "link": part.public_asset_link_id,
            "item": part.publication_item_id, "content_hash": part.expected_content_hash,
            "purposes": sorted(uses), **source_scope_parameters(session),
        })).mappings().all()
        if not rows or len({
            (row["artifact_id"], row["link_version"], row["publication_revision"])
            for row in rows
        }) != 1 or any(row["content_hash"] != part.expected_content_hash for row in rows):
            raise blocked()
        first = rows[0]
        artifact_id = UUID(str(first["artifact_id"]))
        link_version = first["link_version"]
        publication_revision = first["publication_revision"]
    else:
        member = await _public_visual_row(session, project_id, part, preview=True, lock=False)
        if member is None or member["content_hash"] != part.expected_content_hash:
            raise blocked()
        artifact_id = UUID(str(member["id"]))
        link_version = member["link_version"]
        publication_revision = member["publication_revision"]
        rows = (await session.execute(text(_sqlite_media_context_sql()), {
            "artifact": artifact_id.hex, "uses": json.dumps(sorted({*uses, "library_reference"})),
        })).mappings().all()
    if not rows or len(rows) > 1024:
        raise blocked()
    projects = {
        UUID(str(row["subject_id"])): UUID(str(row["source_project_id"])) for row in rows
    }
    revisions = {UUID(str(row["subject_id"])): UUID(str(row["revision_id"])) for row in rows}
    return artifact_id, PublicContextAccess(
        source_projects=projects, public_asset_link_id=part.public_asset_link_id,
        publication_item_id=part.publication_item_id, link_version=link_version,
        publication_revision=publication_revision,
    ), revisions


@lru_cache(maxsize=1)
def _sqlite_media_context_sql() -> str:
    template = Path(__file__).with_name("sql") / "public_media_context_eligibility_v1.sql"
    return template.read_text(encoding="utf-8")
