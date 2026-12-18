"""Read the existing Story receipt only for the exact current formal text."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.assets.source_retrieval import SourceRetrieval
from app.director.library_citations import LibraryCitation, LibraryReference
from app.director.story_expression import text_hash
from app.events.models import EventLog
from app.shared.errors import AppError
from app.shared.story_expression import StoryExpressionField, StoryExpressionKind
from app.shared.story_provenance import STORY_CONTENT_GENERATED_EVENT, StoryGeneratedReceipt


class AppliedStoryExpressionRead(BaseModel):
    """Owner-selected source or explicit label, not an independent fact check."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: UUID
    shot_id: UUID
    shot_version: int
    episode_number: int
    scene_number: int
    shot_number: int
    field: StoryExpressionField
    phrase: str
    kind: StoryExpressionKind
    citation: LibraryCitation | None = None


async def read_applied_story_expressions(
    session: AsyncSession, *, project: Project, actor: User, document: ScriptDocument,
) -> list[AppliedStoryExpressionRead]:
    if document.project_id != project.id or text_hash(document.raw_text) != document.content_hash:
        return []
    rows = await session.execute(select(EventLog, Shot, Episode.episode_number, Scene.scene_number)
        .join(Shot, Shot.id == EventLog.aggregate_id)
        .join(Scene, Scene.id == Shot.scene_id)
        .join(Episode, Episode.id == Scene.episode_id)
        .where(
            EventLog.project_id == project.id, Shot.project_id == project.id,
            Episode.project_id == project.id, EventLog.actor_id == actor.id,
            EventLog.event_type == STORY_CONTENT_GENERATED_EVENT,
            EventLog.aggregate_type == "shot", EventLog.schema_version == 1,
            EventLog.payload["target"]["version"].as_integer() == Shot.version,
            EventLog.payload["expressions"]["script_document_id"].as_string() == str(document.id),
            EventLog.payload["expressions"]["script_version"].as_integer() == document.version,
        ).order_by(Episode.episode_number, Scene.scene_number, Shot.shot_number, EventLog.id))
    retrieval = SourceRetrieval(
        session, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    visible = []
    citations: dict[tuple[UUID, str], LibraryCitation | None] = {}
    for receipt, shot, episode_no, scene_no in rows:
        try:
            recorded = StoryGeneratedReceipt.model_validate(receipt.payload)
        except ValidationError:
            continue
        expressions = recorded.expressions
        if (
            not expressions or not recorded.source_turn_id
            or recorded.target.kind != "shot" or recorded.target.id != shot.id
            or recorded.target.version != shot.version
            or expressions.script_document_id != document.id
            or expressions.script_version != document.version
            or expressions.evidence.document_hash != document.content_hash
        ):
            continue
        for location in expressions.evidence.points:
            point = location.point
            text = getattr(shot, location.field) or ""
            if (
                (location.episode_number, location.scene_number, location.shot_number)
                != (episode_no, scene_no, shot.shot_number)
                or text_hash(text) != location.field_hash
                or text[location.char_start:location.char_end] != point.manuscript_phrase
            ):
                continue
            citation = None
            if (
                (access := point.citation) and access.chunk_id is not None
                and access.content_hash is not None
            ):
                identity = (access.chunk_id, access.content_hash)
                if identity not in citations:
                    citations[identity] = None
                    try:
                        hit = await retrieval.read_cited_chunk(
                            access.chunk_id, expected_hash=access.content_hash,
                        )
                        if LibraryReference.passage(hit).production_access() == access:
                            citations[identity] = LibraryCitation.from_hit(hit)
                    except AppError:
                        pass
                citation = citations[identity]
                if citation is not None and (
                    citation.doc_id != access.doc_id or citation.revision_id != access.revision_id
                    or citation.kind != access.source_kind or citation.scope != access.scope
                ):
                    citation = None
            visible.append(AppliedStoryExpressionRead(
                receipt_id=receipt.event_id, shot_id=shot.id, shot_version=shot.version,
                episode_number=episode_no, scene_number=scene_no, shot_number=shot.shot_number,
                field=location.field, phrase=point.phrase, kind=point.kind, citation=citation,
            ))
    return visible
