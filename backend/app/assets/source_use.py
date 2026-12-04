"""Source-use declarations and their intersection with egress admission.

A declaration never grants copyright and never overrides the project egress
policy: both must allow an outbound path. Revocation is a new immutable revision,
and an artifact keeps the revision identity it actually consumed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from functools import lru_cache
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.from_artifact_service import (
    lock_artifact_source_subject_target,
    read_media_origin_snapshots,
    read_verified_production_sources,
    verified_native_edit_media,
)
from app.assets.models import ProjectFile, ProjectFileRevision
from app.assets.render_lineage import (
    context_origins_available,
    project_source_scope,
    render_origins_available,
    source_scope_parameters,
)
from app.assets.source_use_models import (
    USE_PURPOSES,
    ArtifactSourceUse,
    SourceUseRevision,
    SourceUseSubject,
)
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.production_source_evidence import has_external_context


def _canonical(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


async def ai_file_revisions(
    session: AsyncSession, project_id: UUID, revision_ids: Collection[UUID], *, lock: bool = False,
) -> set[UUID]:
    if not revision_ids:
        return set()
    query = (
        select(ProjectFileRevision.id)
        .join(ProjectFile, ProjectFile.id == ProjectFileRevision.file_id)
        .where(
            ProjectFileRevision.id.in_(revision_ids),
            ProjectFileRevision.project_id == project_id,
            ProjectFile.project_id == project_id,
            ProjectFile.detached_at.is_(None), ProjectFile.allow_ai.is_(True),
        )
        .order_by(ProjectFile.id)
    )
    if lock:
        query = query.with_for_update(read=True, of=ProjectFile)
    return set(await session.scalars(query))


@lru_cache(maxsize=1)
def _sqlite_impact_count() -> str:
    template = Path(__file__).with_name("sql") / "source_other_project_impact_v1.sql"
    return template.read_text(encoding="utf-8").format(
        schema="",
        actor=":actor",
        workspace=":workspace",
        project=":project",
        subject=":subject",
        active_project=":project",
    )


class SourceUseService:
    """Project-scoped declarations; the caller owns the transaction."""

    def __init__(self, session: AsyncSession, *, actor: User, project: Project) -> None:
        self._session = session
        self._actor = actor
        self._project = project

    async def _subject(
        self, *, file_revision_id: UUID | None, artifact_id: UUID | None,
    ) -> SourceUseSubject | None:
        query = select(SourceUseSubject).where(
            SourceUseSubject.project_id == self._project.id
        )
        if file_revision_id is not None:
            query = query.where(SourceUseSubject.file_revision_id == file_revision_id)
        elif artifact_id is not None:
            query = query.where(SourceUseSubject.artifact_id == artifact_id)
        else:
            raise ValidationAppError("来源必须指定原件修订或既有素材")
        return cast(
            SourceUseSubject | None,
            await self._session.scalar(query.execution_options(populate_existing=True)),
        )

    async def find_subject(
        self, *, file_revision_id: UUID | None = None, artifact_id: UUID | None = None,
    ) -> SourceUseSubject | None:
        return await self._subject(
            file_revision_id=file_revision_id, artifact_id=artifact_id,
        )

    async def current(self, subject_id: UUID) -> SourceUseRevision | None:
        subject = await self._session.scalar(
            select(SourceUseSubject).where(
                SourceUseSubject.id == subject_id,
                SourceUseSubject.project_id == self._project.id,
            )
        )
        if subject is None:
            raise NotFoundError("source subject not found")
        if subject.current_revision_id is None:
            return None
        return cast(
            SourceUseRevision | None,
            await self._session.scalar(
                select(SourceUseRevision).where(
                    SourceUseRevision.id == subject.current_revision_id,
                    SourceUseRevision.project_id == self._project.id,
                )
            ),
        )

    async def list_subjects(
        self, *, limit: int = 50, offset: int = 0,
    ) -> list[SourceUseSubject]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid source-use page")
        return list(
            await self._session.scalars(
                select(SourceUseSubject)
                .where(SourceUseSubject.project_id == self._project.id)
                .order_by(SourceUseSubject.created_at, SourceUseSubject.id)
                .limit(limit)
                .offset(offset)
            )
        )

    async def declare(
        self,
        *,
        file_revision_id: UUID | None = None,
        artifact_id: UUID | None = None,
        allowed_uses: list[str],
        statement: str,
        evidence_note: str = "",
        request_key: str,
        state: str = "declared",
        expected_version: int | None = None,
    ) -> SourceUseRevision:
        if state not in {"declared", "revoked"}:
            raise ValidationAppError(
                "来源用途状态只能是 declared 或 revoked",
                details={"code": "SOURCE_USE_STATE_INVALID"},
            )
        revoke = state == "revoked"
        if (file_revision_id is None) == (artifact_id is None):
            raise ValidationAppError("来源必须且只能是原件修订或既有素材之一")
        uses = sorted({str(value) for value in allowed_uses})
        if any(value not in USE_PURPOSES for value in uses):
            raise ValidationAppError(
                "用途必须属于受支持的来源用途集合", details={"code": "SOURCE_USE_PURPOSE_INVALID"},
            )
        if revoke:
            uses = []
        if not revoke and not statement.strip():
            raise ValidationAppError(
                "声明用途时必须写明来源声明", details={"code": "SOURCE_USE_STATEMENT_REQUIRED"},
            )
        if len(statement) > 4000 or len(evidence_note) > 4000 or not 1 <= len(request_key) <= 160:
            raise ValidationAppError("来源声明内容或请求键不合规")
        request_hash = _hash(
            {
                "file_revision_id": str(file_revision_id) if file_revision_id else None,
                "artifact_id": str(artifact_id) if artifact_id else None,
                "allowed_uses": uses,
                "statement": statement,
                "evidence_note": evidence_note,
                "state": state,
            }
        )
        await self._session.scalar(
            select(Project.id).where(Project.id == self._project.id).with_for_update()
        )
        if artifact_id is not None:
            await lock_artifact_source_subject_target(self._session, self._project.id, artifact_id)
        subject = await self._subject(
            file_revision_id=file_revision_id, artifact_id=artifact_id,
        )
        if subject is None:
            if expected_version not in (None, 0):
                raise ConflictError(
                    "该来源尚无声明，请以期望版本0建立",
                    details={"code": "SOURCE_USE_VERSION_CONFLICT", "current_version": 0},
                )
            subject = SourceUseSubject(
                project_id=self._project.id,
                file_revision_id=file_revision_id,
                artifact_id=artifact_id,
                version=1,
            )
            self._session.add(subject)
            await self._session.flush()
        replay = await self._session.scalar(
            select(SourceUseRevision).where(
                SourceUseRevision.project_id == self._project.id,
                SourceUseRevision.request_key == request_key,
            )
        )

        if replay is not None:
            if replay.request_hash != request_hash:
                raise ConflictError(
                    "同一请求键已用于不同的来源声明",
                    details={"code": "SOURCE_USE_REQUEST_CONFLICT"},
                )
            return replay
        if (
            expected_version is not None
            and subject.current_revision_id is not None
            and expected_version != subject.version
        ):
            raise ConflictError(
                "来源用途声明已更新，请刷新后重新确认",
                details={
                    "code": "SOURCE_USE_VERSION_CONFLICT",
                    "current_version": subject.version,
                },
            )
        if subject.current_revision_id is not None and not revoke:
            current = await self.current(subject.id)
            if current is not None and current.state == "revoked":
                raise ConflictError(
                    "已撤回的来源不能原地恢复，请建立新的来源声明",
                    details={"code": "SOURCE_USE_REVOKED"},
                )
        next_number = subject.version + 1
        content_hash = _hash(
            {
                "state": state if (uses or revoke) else "unreviewed",
                "allowed_uses": uses,
                "statement": statement,
                "evidence_note": evidence_note,
            }
        )
        revision = SourceUseRevision(
            project_id=self._project.id,
            subject_id=subject.id,
            number=next_number - 1,
            origin_expected_version=subject.version,
            result_version=next_number,
            state=state if (uses or revoke) else "unreviewed",
            allowed_uses=uses,
            statement=statement,
            evidence_note=evidence_note,
            content_hash=content_hash,
            request_key=request_key,
            request_hash=request_hash,
        )
        self._session.add(revision)
        await self._session.flush()
        subject.current_revision_id = revision.id
        subject.version = next_number
        await self._session.flush()
        return revision

    async def gate(
        self, *, file_revision_ids: list[UUID], required_uses: list[str],
    ) -> dict[str, object]:
        """Return which inputs may be used for the required purposes right now."""
        required = sorted({str(value) for value in required_uses})
        blocked: list[dict[str, object]] = []
        permitted = await ai_file_revisions(self._session, self._project.id, file_revision_ids)
        allowed_subjects: list[UUID] = []
        allowed_revisions: list[UUID] = []
        for revision_id in file_revision_ids:
            if revision_id not in permitted:
                blocked.append({"file_revision_id": str(revision_id), "code": "AI_DISABLED"})
                continue
            subject = await self._subject(file_revision_id=revision_id, artifact_id=None)
            if subject is None or subject.current_revision_id is None:
                blocked.append({"file_revision_id": str(revision_id), "code": "UNDECLARED"})
                continue
            revision = await self.current(subject.id)
            if revision is None or revision.state == "revoked":
                blocked.append({"file_revision_id": str(revision_id), "code": "REVOKED"})
                continue
            declared = {str(value) for value in revision.allowed_uses}
            if not set(required) <= declared:
                blocked.append(
                    {"file_revision_id": str(revision_id), "code": "USE_NOT_DECLARED"},
                )
                continue
            allowed_subjects.append(subject.id)
            allowed_revisions.append(revision.id)
        return {
            "allowed": not blocked,
            "blocked": blocked,
            "allowed_subject_ids": [str(value) for value in allowed_subjects],
            "allowed_revision_ids": [str(value) for value in allowed_revisions],
        }

    async def impact(
        self, *, subject_id: UUID, limit: int = 50, cursor: str | None = None,
    ) -> tuple[list[ArtifactSourceUse], str | None]:
        """Read how this project's artifacts consumed one declaration (current project only)."""
        if not 1 <= limit <= 100:
            raise ValidationAppError("Invalid impact page")
        subject = await self._session.scalar(
            select(SourceUseSubject).where(
                SourceUseSubject.id == subject_id,
                SourceUseSubject.project_id == self._project.id,
            )
        )
        if subject is None:
            raise NotFoundError("source subject not found")
        query = (
            select(ArtifactSourceUse)
            .where(
                ArtifactSourceUse.project_id == self._project.id,
                ArtifactSourceUse.source_subject_id == subject_id,
            )
            .order_by(ArtifactSourceUse.id)
            .limit(limit + 1)
        )
        if cursor is not None:
            try:
                query = query.where(ArtifactSourceUse.id > UUID(cursor))
            except ValueError as exc:
                raise ValidationAppError("Invalid impact cursor") from exc
        rows = list(await self._session.scalars(query))
        page = rows[:limit]
        next_cursor = str(page[-1].id) if len(rows) > limit else None
        return page, next_cursor

    async def other_project_uses_count(self, subject_id: UUID) -> int:
        scope = await project_source_scope(self._session, self._project.id)
        if scope.user_id != self._actor.id:
            raise NotFoundError("source subject not found")
        if self._session.get_bind().dialect.name == "postgresql":
            value = await self._session.scalar(
                text(
                    "SELECT app.source_other_project_uses("
                    ":project,:subject,:actor,:workspace,:active)"
                ),
                {"project": self._project.id, "subject": subject_id,
                 **source_scope_parameters(scope)},
            )
        else:
            value = await self._session.scalar(
                text(_sqlite_impact_count()),
                {
                    "project": self._project.id.hex,
                    "subject": subject_id.hex,
                    **source_scope_parameters(scope, sqlite=True),
                },
            )
        if value is None or value == -1:
            raise NotFoundError("source subject not found")
        if value < 0:
            raise ValidationAppError(
                "来源依赖超出核验范围", details={"code": "SOURCE_IMPACT_REVIEW_REQUIRED"}
            )
        return int(value)

    async def record_artifact_source_use(
        self,
        *,
        artifact_id: UUID,
        source_subject_id: UUID,
        source_project_id: UUID,
        source_revision_id: UUID,
        consumer_node_run_id: UUID,
        input_role: str,
        source_access_kind: str = "private",
    ) -> ArtifactSourceUse:
        await self._session.scalar(
            select(Project.id).where(Project.id == self._project.id).with_for_update()
        )
        row = ArtifactSourceUse(
            project_id=self._project.id,
            artifact_id=artifact_id,
            source_subject_id=source_subject_id,
            source_project_id=source_project_id,
            source_revision_id=source_revision_id,
            consumer_node_run_id=consumer_node_run_id,
            input_role=input_role,
            source_access_kind=source_access_kind,
        )
        self._session.add(row)
        await self._session.flush()
        return row


__all__ = ["SourceUseService"]


async def vision_source_revisions(
    session: AsyncSession,
    *,
    project_id: UUID,
    artifact_ids: list[UUID],
    file_revision_ids: tuple[UUID, ...] = (),
    required_uses: frozenset[str] = frozenset({"external_processing"}),
    production_reference_lock: bool | None = None,
) -> list[str]:
    """Freeze current declared uses of every private source of every attachment."""
    from app.assets.private_edit_media import _bounded_private_graph, _render_inputs
    from app.director.story_media_sources import STORY_MEDIA_SOURCES, require_story_media_sources

    revisions: set[str] = set()
    if file_revision_ids:
        if await ai_file_revisions(session, project_id, file_revision_ids, lock=True) != set(
            file_revision_ids
        ):
            raise _vision_denied()
        rows = (
            await session.execute(
                select(SourceUseSubject.file_revision_id, SourceUseRevision)
                .join(
                    SourceUseRevision, SourceUseRevision.id == SourceUseSubject.current_revision_id
                )
                .where(
                    SourceUseSubject.project_id == project_id,
                    SourceUseRevision.project_id == project_id,
                    SourceUseRevision.subject_id == SourceUseSubject.id,
                    SourceUseSubject.file_revision_id.in_(file_revision_ids),
                )
            )
        ).all()
        if {file_id for file_id, _ in rows} != set(file_revision_ids) or any(
            r.state != "declared" or not required_uses.issubset(r.allowed_uses) for _, r in rows
        ):
            raise _vision_denied()
        revisions.update(str(r.id) for _, r in rows)
    for root in artifact_ids:
        if not await render_origins_available(session, project_id, root):
            raise _vision_denied()
        seen: set[UUID] = set()
        frontier = {root}
        graph: dict[UUID, set[UUID]] = {}
        original_runs: dict[UUID, tuple[UUID | None, dict[str, Any] | None]] = {}
        found = False
        for _ in range(33):
            if not frontier:
                break
            seen.update(frontier)
            if len(seen) > 1024:
                raise _vision_denied()
            verified = await read_verified_production_sources(session, project_id, frontier)
            if set(verified) != frontier:
                raise _vision_denied()
            edges = list(
                await session.scalars(
                    select(ArtifactSourceUse)
                    .where(
                        ArtifactSourceUse.project_id == project_id,
                        ArtifactSourceUse.artifact_id.in_(frontier),
                    )
                    .limit(1025)
                )
            )
            if len(edges) > 1024:
                raise _vision_denied()
            protected = [edge for edge in edges if edge.source_access_kind != "private"]
            edges = [edge for edge in edges if edge.source_access_kind == "private"]
            originals = await read_media_origin_snapshots(session, project_id, frontier)
            original_runs.update(originals)
            for _, snapshot in originals.values():
                stored_plan = snapshot.get("workbench_plan") if snapshot else None
                semantic = (
                    stored_plan.get("semantic_intent") if isinstance(stored_plan, dict) else None
                )
                if isinstance(semantic, dict) and STORY_MEDIA_SOURCES in semantic:
                    scope = await project_source_scope(session, project_id)
                    project = await session.get(Project, project_id)
                    if project is None:
                        raise _vision_denied()
                    await require_story_media_sources(
                        session, project=project, actor_id=scope.user_id,
                        raw=semantic[STORY_MEDIA_SOURCES],
                    )
            derived = {edge.artifact_id for edge in protected}
            derived.update(
                artifact_id for artifact_id, (_, snapshot) in originals.items()
                if snapshot is not None and has_external_context(snapshot)
            )
            if any(edge.source_project_id != project_id for edge in edges) or (
                derived and production_reference_lock is None
            ):
                raise _vision_denied()
            if derived:
                if any(
                    edge.source_access_kind not in {"public_asset", "published_knowledge"}
                    or not edge.input_role.startswith("context:") for edge in protected
                ):
                    raise _vision_denied()
                for artifact_id in sorted(derived):
                    if not await context_origins_available(
                        session, project_id, artifact_id,
                        purposes=["creation", "external_processing"],
                        lock=bool(production_reference_lock),
                    ):
                        raise _vision_denied()
                # The original artifact is frozen as the reference parent. Its
                # cross-project declarations stay with that original producer.
                found = True
            required = {row.source_subject_id for row in edges}
            subjects = list(
                await session.scalars(
                    select(SourceUseSubject)
                    .where(
                        SourceUseSubject.project_id == project_id,
                        (SourceUseSubject.artifact_id.in_(frontier))
                        | SourceUseSubject.id.in_(required),
                    )
                    .limit(1025)
                    .execution_options(populate_existing=True)
                )
            )
            if len(subjects) > 1024 or required.difference(subject.id for subject in subjects):
                raise _vision_denied()
            files = {subject.file_revision_id for subject in subjects if subject.file_revision_id}
            if await ai_file_revisions(session, project_id, files, lock=True) != files:
                raise _vision_denied()
            rows = list(
                await session.scalars(
                    select(SourceUseRevision)
                    .join(
                        SourceUseSubject,
                        SourceUseSubject.current_revision_id == SourceUseRevision.id,
                    )
                    .where(
                        SourceUseSubject.id.in_([subject.id for subject in subjects]),
                        SourceUseRevision.subject_id == SourceUseSubject.id,
                        SourceUseRevision.project_id == project_id,
                    )
                )
            )
            if len(rows) != len(subjects) or any(
                row.state != "declared" or not required_uses.issubset(row.allowed_uses)
                for row in rows
            ):
                raise _vision_denied()
            revisions.update(str(row.id) for row in rows)
            found = found or bool(rows)
            origin = {subject.id: subject.artifact_id for subject in subjects}
            parents = {artifact_id: set(inputs) for artifact_id, inputs in verified.items()}
            for edge in edges:
                parent = origin[edge.source_subject_id]
                if parent is not None:
                    parents[edge.artifact_id].add(parent)
            for artifact_id, (run_id, snapshot) in originals.items():
                if snapshot is None or run_id is None:
                    continue
                try:
                    frozen_edges, local_parents = _render_inputs(snapshot)
                except (KeyError, TypeError, ValueError) as exc:
                    raise _vision_denied() from exc
                actual_edges = {
                    (edge.input_role, edge.source_subject_id, edge.source_revision_id)
                    for edge in edges if edge.artifact_id == artifact_id
                    and edge.consumer_node_run_id == run_id
                }
                if not frozen_edges.issubset(actual_edges):
                    raise _vision_denied()
                parents[artifact_id].update(local_parents)
            graph.update(parents)
            frontier = {parent for inputs in parents.values() for parent in inputs} - seen
        if frontier or not _bounded_private_graph(graph):
            raise _vision_denied()
        if not found and seen != await verified_native_edit_media(
            session, project_id, original_runs, require_source_basis=True,
        ):
            raise _vision_denied()
    return sorted(revisions)


def _vision_denied() -> ValidationAppError:
    return ValidationAppError(
        "请先核对该画面及其来源的外部处理许可", details={"code": "SOURCE_USE_BLOCKED"}
    )
