"""Private research provenance and current permissions for shared knowledge."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.access.models import Project, User, Workspace
from app.assets.knowledge_models import KnowledgeRevision, KnowledgeSourceLink
from app.assets.models import ProjectFileRevision
from app.assets.research_models import ResearchResultRevision
from app.assets.research_source_access import research_source_permissions
from app.assets.source_use_models import SourceUseRevision, SourceUseSubject
from app.shared.errors import ValidationAppError


@dataclass(frozen=True, order=True)
class SourceLinkInput:
    project_id: UUID
    research_revision_id: UUID


@dataclass(frozen=True)
class KnowledgeMediaFile:
    project_id: UUID
    file_revision_id: UUID
    content_hash: str
    subject_id: UUID
    revision_id: UUID


class KnowledgeSources:
    def __init__(
        self, session: AsyncSession, actor: User, *, consumer: UUID | None = None,
        consumer_workspace: UUID | None = None,
    ):
        self.session = session
        self.actor = actor
        self.consumer = consumer
        self.consumer_workspace = consumer_workspace

    async def _projects(self, ids: set[UUID] | None) -> dict[UUID, UUID]:
        """Resolve ownership of the source projects explicitly, including archived origins."""
        query = select(Project.id, Project.workspace_id).join(
            Workspace, Workspace.id == Project.workspace_id
        ).where(Workspace.owner_user_id == self.actor.id)
        if ids is not None:
            query = query.where(Project.id.in_(ids))
        return dict((await self.session.execute(query)).tuples().all())

    async def stored(self, revisions: set[UUID]) -> dict[UUID, set[SourceLinkInput]]:
        """Read stored provenance across the owner's source projects."""
        result: dict[UUID, set[SourceLinkInput]] = {revision: set() for revision in revisions}
        if revisions:
            # Older writers did not carry provenance into every superseding revision.
            # Recover recorded sources up to each immutable snapshot, never from later ones.
            previous = aliased(KnowledgeRevision)
            q = (
                select(KnowledgeRevision.id, KnowledgeSourceLink.research_revision_id)
                .join(
                    previous,
                    (previous.entry_id == KnowledgeRevision.entry_id)
                    & (previous.number <= KnowledgeRevision.number),
                )
                .join(KnowledgeSourceLink, KnowledgeSourceLink.knowledge_revision_id == previous.id)
                .where(
                    KnowledgeRevision.id.in_(revisions),
                    KnowledgeRevision.owner_user_id == self.actor.id,
                    KnowledgeSourceLink.owner_user_id == self.actor.id,
                )
                .distinct()
            )
            for project in await self._projects(None):
                rows = await self.session.execute(
                    q.where(KnowledgeSourceLink.project_id == project)
                )
                for knowledge, research in rows:
                    result[knowledge].add(SourceLinkInput(project, research))
        return result

    async def resolve(
        self,
        links: Iterable[SourceLinkInput],
        *,
        uses: set[str] | None,
        lock: bool,
        explicit: Iterable[SourceLinkInput] = (),
        grant_revisions: dict[str, str] | None = None,
        media_files: dict[UUID, KnowledgeMediaFile] | None = None,
        require_declarations: bool = False,
    ) -> dict[UUID, UUID]:
        grouped: dict[UUID, set[UUID]] = defaultdict(set)
        for link in links:
            grouped[link.project_id].add(link.research_revision_id)
        if not grouped:
            return {}
        scopes = await self._projects(set(grouped))
        if scopes.keys() != grouped.keys():
            raise ValidationAppError(
                "来源项目不可用", details={"code": "KNOWLEDGE_SOURCE_FORBIDDEN"}
            )
        explicit_projects = {link.project_id for link in explicit}
        for project, ids in sorted(grouped.items()):
            q = select(Project.id).where(
                Project.id == project, Project.workspace_id == scopes[project]
            )
            if require_declarations or project in explicit_projects:
                q = q.where(Project.deleted_at.is_(None))
            if lock and media_files is None:
                q = q.with_for_update(read=True)
            if (
                await self.session.scalar(q) is None
                or set(
                    await self.session.scalars(
                        select(ResearchResultRevision.id).where(
                            ResearchResultRevision.id.in_(ids),
                            ResearchResultRevision.project_id == project,
                        )
                    )
                )
                != ids
            ):
                raise ValidationAppError(
                    "研究来源不可用", details={"code": "KNOWLEDGE_SOURCE_UNKNOWN"}
                )
            if uses is not None:
                groups = [{revision} for revision in sorted(ids)] if require_declarations else [ids]
                for group in groups:
                    current = await research_source_permissions(
                        self.session, project, group, uses, lock=lock,
                    )
                    if current is None or (require_declarations and not current):
                        raise ValidationAppError(
                            "研究来源未允许本次用途",
                            details={"code": "KNOWLEDGE_SOURCE_USE_RESTRICTED"},
                        )
                    if grant_revisions is not None:
                        grant_revisions.update(current)
                    if media_files is not None:
                        media_files.update(await self._media_files(project, current))
        return scopes

    async def _media_files(
        self, project: UUID, declarations: dict[str, str],
    ) -> dict[UUID, KnowledgeMediaFile]:
        if not declarations:
            return {}
        expected = {UUID(file_id): UUID(rev) for file_id, rev in declarations.items()}
        # The file rows have already been locked. A declaration writer takes
        # its project lock before updating the subject, which this read pins.
        rows = await self.session.execute(select(
            ProjectFileRevision.id, ProjectFileRevision.content_hash,
            SourceUseSubject.id, SourceUseRevision.id,
        ).join(
            SourceUseSubject, SourceUseSubject.file_revision_id == ProjectFileRevision.id,
        ).join(
            SourceUseRevision, SourceUseRevision.id == SourceUseSubject.current_revision_id,
        ).where(
            ProjectFileRevision.project_id == project,
            ProjectFileRevision.id.in_(expected),
            SourceUseSubject.project_id == project,
            SourceUseRevision.project_id == project,
            SourceUseRevision.subject_id == SourceUseSubject.id,
        ).order_by(SourceUseSubject.id).with_for_update(read=True, of=SourceUseSubject))
        result = {
            file_id: KnowledgeMediaFile(project, file_id, digest, subject_id, revision_id)
            for file_id, digest, subject_id, revision_id in rows if digest
        }
        if {key: value.revision_id for key, value in result.items()} != expected:
            raise ValidationAppError(
                "研究来源的当前声明已变化",
                details={"code": "KNOWLEDGE_SOURCE_USE_RESTRICTED"},
            )
        return result

    async def persist(
        self, revision_id: UUID, links: set[SourceLinkInput], scopes: dict[UUID, UUID]
    ) -> None:
        for project, workspace in scopes.items():
            self.session.add_all(
                [
                    KnowledgeSourceLink(
                        project_id=project,
                        workspace_id=workspace,
                        owner_user_id=self.actor.id,
                        knowledge_revision_id=revision_id,
                        research_revision_id=link.research_revision_id,
                    )
                    for link in links
                    if link.project_id == project
                ]
            )
            await self.session.flush()
