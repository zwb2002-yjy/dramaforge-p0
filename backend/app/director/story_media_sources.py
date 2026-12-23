"""Carry the exact sources of saved shot and scene text into production."""

from collections.abc import Mapping
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.story_media_sources import StoryMediaSourceProof
from app.director.agent_sources import (
    formal_story_source_basis,
    freeze_media_context_sources,
    read_formal_story_refs,
    require_formal_story_refs,
)
from app.director.text_transport import content_hash
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import STORY_MEDIA_SOURCES as STORY_MEDIA_SOURCES
from app.shared.story_provenance import StoryEntityVersion, StorySourceReadRef

_STORY_READS = TypeAdapter(tuple[StorySourceReadRef, ...])


def _unproven() -> ValidationAppError:
    return ValidationAppError("无法核对制作正文的来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"})


def _story_members(semantic: Mapping[str, object], shot_id: UUID) -> list[StoryEntityVersion]:
    members = []
    kinds: tuple[Literal["shot"], Literal["scene"]] = ("shot", "scene")
    for kind in kinds:
        identity, version = semantic.get(f"{kind}_id"), semantic.get(f"{kind}_version")
        if not isinstance(identity, str) or type(version) is not int:
            raise _unproven()
        try:
            parsed = UUID(identity)
        except ValueError as exc:
            raise _unproven() from exc
        if (kind == "shot" and parsed != shot_id) or version < 1:
            raise _unproven()
        members.append(StoryEntityVersion(kind=kind, id=parsed, version=version))
    return members


async def read_story_media_sources(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    shot_id: UUID, semantic: Mapping[str, object],
) -> list[dict[str, object]]:
    refs = await read_formal_story_refs(
        session, project=project, actor_id=actor_id, members=_story_members(semantic, shot_id),
    )
    return [ref.model_dump(mode="json") for ref in refs]


async def require_story_media_sources(
    session: AsyncSession, *, project: Project, actor_id: UUID, raw: object,
) -> StoryMediaSourceProof | None:
    if raw is None:
        return None
    try:
        refs = _STORY_READS.validate_python(raw)
    except ValidationError as exc:
        raise _unproven() from exc
    if not refs:
        return None
    active = session.info.setdefault("active_story_media_sources", set())
    identity = (project.id, frozenset(refs))
    if identity in active or len(active) >= 16:
        raise _unproven()
    active.add(identity)
    try:
        await session.scalar(
            select(Project.id).where(Project.id == project.id).with_for_update(read=True)
        )
        await require_formal_story_refs(session, project=project, actor_id=actor_id, refs=refs)
        basis = await formal_story_source_basis(
            session, project=project, actor_id=actor_id, refs=refs,
        )
        grants = await freeze_media_context_sources(
            session, basis=basis, project=project, actor_id=actor_id, thread_id=None,
        )
        if basis.has_sources:
            return content_hash(basis.model_dump(mode="json")), grants
        return None
    finally:
        active.discard(identity)


async def recheck_workbench_story_media_sources(
    session: AsyncSession, *, project: Project, actor_id: UUID, shot_id: UUID,
    semantic: Mapping[str, object],
) -> StoryMediaSourceProof | None:
    """Revalidate the evidence already fixed in the plan; do not create new evidence."""
    frozen_story = semantic.get(STORY_MEDIA_SOURCES)
    if frozen_story is None and "scene_version" in semantic and await read_story_media_sources(
        session, project=project, actor_id=actor_id, shot_id=shot_id, semantic=semantic,
    ):
        raise ValidationAppError(
            "本次执行未冻结制作正文来源，请重新预览",
            details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        )
    return await require_story_media_sources(
        session, project=project, actor_id=actor_id, raw=frozen_story,
    )
