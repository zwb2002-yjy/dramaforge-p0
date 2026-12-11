"""Current AI permission for source items and their immutable revisions."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import current_access_scope
from app.access.models import Project, User, Workspace
from app.assets.knowledge_models import KnowledgeEntry, KnowledgeRevision
from app.assets.models import Asset, ProjectFile, ProjectFileRevision
from app.assets.public_asset_models import PublicAssetPublication
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.source_use_models import SourceUseRevision, SourceUseSubject
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.runtime_admission import require_new_work

SourceKind = Literal["knowledge", "project_file", "research", "public_asset"]
SourceItem = KnowledgeEntry | ProjectFile | ResearchResult | Asset


@dataclass(frozen=True)
class SourcePermissionState:
    allow_ai: bool
    permission_revision: int


def ai_disabled() -> ValidationAppError:
    return ValidationAppError("资料未允许 AI 引用", details={"code": "SOURCE_USE_AI_DISABLED"})


def _statement(kind: SourceKind, source_id: UUID, actor_id: UUID | None) -> Select[Any]:
    query: Select[Any]
    if kind == "knowledge":
        query = select(KnowledgeEntry).where(KnowledgeEntry.id == source_id)
        return query.where(KnowledgeEntry.owner_user_id == actor_id) if actor_id else query
    if kind == "public_asset":
        query = (
            select(Asset)
            .join(PublicAssetPublication, PublicAssetPublication.source_asset_id == Asset.id)
            .where(
                PublicAssetPublication.id == source_id,
                PublicAssetPublication.source_project_id == Asset.project_id,
            )
        )
        return query.where(PublicAssetPublication.owner_user_id == actor_id) if actor_id else query
    item = ProjectFile if kind == "project_file" else ResearchResult
    query = select(item).where(item.id == source_id)
    if actor_id is not None:
        query = (
            query.join(Project, Project.id == item.project_id)
            .join(Workspace, Workspace.id == Project.workspace_id)
            .where(Project.deleted_at.is_(None), Workspace.owner_user_id == actor_id)
        )
    return query


class SourcePermissions:
    """Manage the stable item switch without replacing historical declarations."""

    def __init__(self, session: AsyncSession, actor: User) -> None:
        self._session = session
        self._actor = actor

    async def _item(self, kind: SourceKind, source_id: UUID, *, lock: bool) -> SourceItem:
        principal = self._session.info.get("authenticated_user_id")
        if principal is not None and principal != self._actor.id:
            raise NotFoundError("source not found")
        if not await self._session.scalar(select(User.id).where(
            User.id == self._actor.id, User.is_active.is_(True),
        )):
            raise NotFoundError("source not found")
        query = _statement(kind, source_id, self._actor.id)
        selected = self._session.info.get("selected_workspace_id")
        if lock:
            if selected is not None and kind == "knowledge":
                query = query.where(KnowledgeEntry.workspace_id == selected)
            elif selected is not None and kind == "public_asset":
                query = query.where(PublicAssetPublication.workspace_id == selected)
            query = query.with_for_update()
        item = await self._session.scalar(query.execution_options(populate_existing=True))
        if not isinstance(item, (KnowledgeEntry, ProjectFile, ResearchResult, Asset)):
            raise NotFoundError("source not found")
        scope = current_access_scope(self._session)
        if isinstance(item, (ProjectFile, ResearchResult)):
            if scope is not None and scope.project_id not in {None, item.project_id}:
                raise NotFoundError("source not found")
            project = await self._session.get(Project, item.project_id)
            if project is None or (selected is not None and selected != project.workspace_id):
                raise NotFoundError("source not found")
        return item

    async def get(self, kind: SourceKind, source_id: UUID) -> bool:
        return (await self.get_state(kind, source_id)).allow_ai

    async def get_state(self, kind: SourceKind, source_id: UUID) -> SourcePermissionState:
        item = await self._item(kind, source_id, lock=False)
        return SourcePermissionState(item.allow_ai, item.ai_permission_revision)

    async def put(
        self, kind: SourceKind, source_id: UUID, *, allow_ai: bool,
    ) -> bool:
        current = await self.get_state(kind, source_id)
        state = await self.put_state(
            kind, source_id, allow_ai=allow_ai,
            expected_permission_revision=current.permission_revision,
        )
        return state.allow_ai

    async def put_state(
        self, kind: SourceKind, source_id: UUID, *, allow_ai: bool,
        expected_permission_revision: int,
    ) -> SourcePermissionState:
        require_new_work()
        item = await self._item(kind, source_id, lock=True)
        if item.allow_ai != allow_ai:
            if item.ai_permission_revision != expected_permission_revision:
                raise ConflictError(
                    "资料授权已变化，请刷新后再修改",
                    details={"permission_revision": item.ai_permission_revision},
                )
            item.allow_ai = allow_ai
            item.ai_permission_revision += 1
            await self._session.flush()
        return SourcePermissionState(item.allow_ai, item.ai_permission_revision)


async def require_source_ai(
    session: AsyncSession, *, kind: SourceKind, source_id: UUID,
    revision_id: UUID | None = None, required_uses: frozenset[str] = frozenset({"research"}),
    lock: bool = False, require_egress_declaration: bool = False,
) -> None:
    """Recheck one already-authorized item's exact source before any AI read."""
    if require_egress_declaration:
        required_uses = required_uses | {"research", "external_processing"}
    query = _statement(kind, source_id, None)
    if lock and kind != "knowledge":
        query = query.with_for_update(read=True)
    item = await session.scalar(query.execution_options(populate_existing=True))
    if item is None or not item.allow_ai:
        raise ai_disabled()

    if isinstance(item, ProjectFile):
        if item.detached_at is not None:
            raise ai_disabled()
        if revision_id is None:
            if require_egress_declaration:
                raise ai_disabled()
            return
        declaration = await session.scalar(
            select(SourceUseRevision)
            .join(SourceUseSubject, SourceUseSubject.current_revision_id == SourceUseRevision.id)
            .join(ProjectFileRevision, ProjectFileRevision.id == SourceUseSubject.file_revision_id)
            .where(
                ProjectFileRevision.id == revision_id,
                ProjectFileRevision.file_id == item.id,
                ProjectFileRevision.project_id == item.project_id,
                SourceUseSubject.project_id == item.project_id,
                SourceUseRevision.project_id == item.project_id,
                SourceUseRevision.subject_id == SourceUseSubject.id,
            )
        )
        if (declaration is None or declaration.state != "declared"
                or not required_uses.issubset(declaration.allowed_uses)):
            raise ai_disabled()
    elif isinstance(item, ResearchResult):
        from app.assets.research_source_access import research_source_permissions

        exact = revision_id or item.current_revision_id
        if item.archived_at is not None or exact is None or not await session.scalar(
            select(ResearchResultRevision.id).where(
                ResearchResultRevision.id == exact, ResearchResultRevision.result_id == item.id,
                ResearchResultRevision.project_id == item.project_id,
            )
        ):
            raise ai_disabled()
        grants = await research_source_permissions(
            session, item.project_id, {exact}, set(required_uses) | {"research"}, lock=lock,
        )
        if grants is None or (require_egress_declaration and not grants):
            raise ai_disabled()
    elif isinstance(item, KnowledgeEntry):
        from app.assets.knowledge_sources import KnowledgeSources

        exact = revision_id or item.current_revision_id
        if item.publication_status == "withdrawn" or exact is None:
            raise ai_disabled()
        ids = {exact, item.current_revision_id} - {None}
        revisions = (await session.execute(select(
            KnowledgeRevision.id, KnowledgeRevision.allowed_uses,
        ).where(KnowledgeRevision.id.in_(ids), KnowledgeRevision.entry_id == item.id))).all()
        if len(revisions) != len(ids) or any(
            not required_uses.issubset(uses) for _, uses in revisions
        ):
            raise ai_disabled()
        owner = await session.get(User, item.owner_user_id)
        if owner is None or not owner.is_active:
            raise ai_disabled()
        sources = KnowledgeSources(session, owner)
        try:
            stored = await sources.stored({row.id for row in revisions})
            await sources.resolve(
                {link for links in stored.values() for link in links}, uses=set(required_uses),
                lock=lock, require_declarations=require_egress_declaration,
            )
        except ValidationAppError as exc:
            raise ai_disabled() from exc
        if lock:
            current = await session.execute(select(
                KnowledgeEntry.current_revision_id,
                KnowledgeEntry.publication_status,
                KnowledgeEntry.allow_ai,
            ).where(KnowledgeEntry.id == item.id).with_for_update(read=True))
            if current.one_or_none() != (item.current_revision_id, item.publication_status, True):
                raise ai_disabled()
    elif kind == "public_asset":
        # Publishing a media card grants visibility, not a use for external embedding.
        if require_egress_declaration:
            raise ai_disabled()
        publication = await session.get(PublicAssetPublication, source_id, populate_existing=True)
        if (
            publication is None or publication.status != "available"
            or (revision_id is not None and publication.source_asset_version_id != revision_id)
        ):
            raise ai_disabled()
