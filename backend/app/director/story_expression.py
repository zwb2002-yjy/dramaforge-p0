"""Exact expression scope and bindings shared by Story proposal and Apply."""

from __future__ import annotations

import json
from collections.abc import Sequence
from hashlib import sha256
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.creative_direction import StoryDirectionComparison
from app.access.models import Project, ProjectCreativeProfile, User
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.assets.script_import import ParsedScript
from app.assets.source_retrieval import SourceRetrieval
from app.director.agent_source_basis import AgentSourceBasis, merge_source_bases, read_source_basis
from app.director.library_citations import LibraryReference, validate_library_references
from app.director.proposal_models import DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import PLAN_SOURCE_BASIS
from app.shared.story_expression import (
    DirectionExpressionSnapshot,
    StoryExpressionItem,
    StoryExpressionPoint,
    StoryExpressionReceipt,
    StoryNarrationLocation,
    StoryPointLocation,
)

StoryField = Literal["visual_description", "dialogue"]


def text_hash(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def direction_hash(snapshot: DirectionExpressionSnapshot) -> str:
    normalized = json.dumps(snapshot.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return text_hash(normalized)


def selected_direction_expressions(
    profile_id: UUID, profile_version: int, strategy: dict[str, object],
) -> DirectionExpressionSnapshot | None:
    raw = strategy.get("creative_direction_comparison")
    if not raw:
        return None
    comparison = StoryDirectionComparison.model_validate(raw)
    points = comparison.options[comparison.selected_index].expression_points
    if not points:
        return None
    return DirectionExpressionSnapshot(
        profile_id=profile_id, profile_version=profile_version,
        selected_index=comparison.selected_index, points=tuple(points),
    )


async def current_direction_expressions(
    session: AsyncSession, project_id: UUID,
) -> DirectionExpressionSnapshot | None:
    row = (await session.execute(select(
        ProjectCreativeProfile.id, ProjectCreativeProfile.version,
        ProjectCreativeProfile.strategy_snapshot,
    ).where(ProjectCreativeProfile.project_id == project_id))).one_or_none()
    if row is None:
        return None
    return selected_direction_expressions(row.id, row.version, row.strategy_snapshot or {})


def expression_sources(points: Sequence[StoryExpressionPoint]) -> AgentSourceBasis:
    sources = []
    for point in points:
        if (access := point.citation) is not None:
            kind = access.source_kind
            if not (kind == "knowledge" or kind == "research" or kind == "project_file"):
                raise _unmapped()
            ref = LibraryReference(
                doc_id=access.doc_id, revision_id=access.revision_id,
                kind=kind, scope=access.scope, chunk_id=access.chunk_id,
                content_hash=access.content_hash,
            )
            sources.append(AgentSourceBasis(library_refs=(ref,)))
    return merge_source_bases(*sources)


async def resolve_direction_expressions(
    session: AsyncSession, *, project: Project, actor: User, comparison: StoryDirectionComparison,
) -> StoryDirectionComparison:
    """Resolve user-selected chunk identities through the existing authorized reader."""
    reader = SourceRetrieval(
        session, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    options = []
    for option in comparison.options:
        if not option.expression_points:
            options.append(option)
            continue
        resolved = []
        for point in option.expression_points:
            if (expected := point.citation) is None:
                resolved.append(point)
                continue
            assert expected.chunk_id is not None and expected.content_hash is not None
            hit = await reader.read_chunk(
                expected.chunk_id, audience="director", expected_hash=expected.content_hash,
            )
            access = LibraryReference.passage(hit).production_access()
            if (
                access.doc_id != expected.doc_id or access.revision_id != expected.revision_id
                or access.source_kind != expected.source_kind or access.scope != expected.scope
            ):
                raise ValidationAppError(
                    "方向表达点的引用已变化，请重新选择固定片段。",
                    details={"code": "STORY_EXPRESSION_SOURCE_STALE"},
                )
            resolved.append(point.model_copy(update={"citation": access}))
        options.append(option.model_copy(update={"expression_points": resolved}))
    return comparison.model_copy(update={"options": options})


def _range(text: str, phrase: str) -> int | None:
    first = text.find(phrase)
    if first < 0:
        return None
    if text.find(phrase, first + 1) >= 0:
        raise _unmapped()
    return first


def _unmapped() -> ValidationAppError:
    return ValidationAppError(
        "每个已确认表达点必须在剧本允许的画面、对白或旁白中原样出现一次。",
        details={"code": "STORY_EXPRESSION_UNMAPPED"},
    )


def map_expression_points(
    draft: str, episodes: Sequence[ParsedScript], direction: DirectionExpressionSnapshot,
    *, include_narration: bool = False,
) -> tuple[StoryPointLocation | StoryNarrationLocation, ...]:
    """The one exact mapping rule for ordinary and complete-film stories."""
    results: list[StoryPointLocation | StoryNarrationLocation] = []
    for point in direction.points:
        expected = point.manuscript_phrase
        binding: StoryPointLocation | StoryNarrationLocation | None = None
        for episode in episodes:
            if include_narration:
                for key, value in episode.narration:
                    # Keep the approved spoken phrase unchanged. Its creation
                    # or uncertainty classification belongs to metadata only.
                    start = _range(value, point.phrase)
                    if start is None:
                        continue
                    if binding is not None:
                        raise _unmapped()
                    binding = StoryNarrationLocation(
                        point=point, episode_number=episode.episode_number,
                        segment_key=key, field_hash=text_hash(value),
                        char_start=start, char_end=start + len(point.phrase),
                    )
            for scene in episode.scenes:
                for shot in scene.shots:
                    fields: tuple[tuple[StoryField, str], ...] = (
                        ("visual_description", shot.visual), ("dialogue", shot.dialogue),
                    )
                    for name, value in fields:
                        start = _range(value, expected)
                        if start is None:
                            continue
                        if binding is not None:
                            raise _unmapped()
                        binding = StoryPointLocation(
                            point=point, episode_number=episode.episode_number,
                            scene_number=scene.scene_number, shot_number=shot.shot_number,
                            field=name, field_hash=text_hash(value),
                            char_start=start, char_end=start + len(expected),
                        )
        if binding is None:
            raise _unmapped()
        anchor = point.phrase if isinstance(binding, StoryNarrationLocation) else expected
        raw_start = _range(draft, anchor)
        if raw_start is None or (
            point.kind == "cited"
            and draft[:raw_start].rstrip().endswith(("【艺术创作】", "【待核实】"))
        ):
            raise _unmapped()
        results.append(binding)
    return tuple(results)


def freeze_story_expressions(
    draft: str, episodes: Sequence[ParsedScript], direction: DirectionExpressionSnapshot,
) -> dict[str, StoryExpressionItem]:
    """The ordinary Story proposal only has real Shot commands."""
    grouped: dict[str, list[StoryPointLocation]] = {}
    for binding in map_expression_points(draft, episodes, direction):
        if not isinstance(binding, StoryPointLocation):
            raise _unmapped()
        key = f"shot:{binding.episode_number}.{binding.scene_number}.{binding.shot_number}"
        grouped.setdefault(key, []).append(binding)
    return {
        key: StoryExpressionItem(
            profile_id=direction.profile_id, profile_version=direction.profile_version,
            selected_index=direction.selected_index,
            document_hash=text_hash(draft), direction_hash=direction_hash(direction),
            points=tuple(points),
        )
        for key, points in grouped.items()
    }


async def authorize_expression_apply(
    session: AsyncSession, *, project: Project, actor: User, proposal_id: UUID, turn_id: UUID,
    evidence: Sequence[StoryExpressionItem],
) -> None:
    """Both stored prose and its Shot may carry the same protected expression."""
    current = await current_direction_expressions(session, project.id)
    if current is None or not evidence:
        raise _unmapped()
    digest = direction_hash(current)
    points = [location.point for item in evidence for location in item.points]
    if any(
        item.direction_hash != digest
        or (item.profile_id, item.profile_version, item.selected_index) != (
            current.profile_id, current.profile_version, current.selected_index,
        )
        for item in evidence
    ) or any(point not in current.points for point in points):
        raise _unmapped()
    refs = expression_sources(points).library_refs
    turn = await session.get(DirectorTurn, turn_id)
    if turn is None or (
        turn.project_id != project.id or turn.workspace_id != project.workspace_id
        or turn.actor_id != actor.id or turn.proposal_id != proposal_id
    ):
        raise _unmapped()
    admitted = read_source_basis((turn.response_summary or {}).get(PLAN_SOURCE_BASIS))
    if any(not admitted.includes_library_reference(ref) for ref in refs):
        raise _unmapped()
    await validate_library_references(
        session, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        refs=refs, required_uses=frozenset({"research", "creation"}),
    )


async def read_expression_apply_document(
    session: AsyncSession, *, project: Project, actor: User, proposal_id: UUID,
    turn_id: UUID, evidence: StoryExpressionItem,
) -> ScriptDocument:
    """Use the document adopted by this proposal and the actual text admission."""
    await authorize_expression_apply(
        session, project=project, actor=actor, proposal_id=proposal_id,
        turn_id=turn_id, evidence=(evidence,),
    )
    doc_items = list(await session.scalars(select(DirectorProposalItem).where(
        DirectorProposalItem.project_id == project.id,
        DirectorProposalItem.proposal_id == proposal_id,
        DirectorProposalItem.command == "story.set_script_document",
        DirectorProposalItem.status == "accepted",
    ).limit(2)))
    document = await session.scalar(select(ScriptDocument).where(
        ScriptDocument.project_id == project.id,
    ).order_by(ScriptDocument.created_at.desc(), ScriptDocument.id.desc()).limit(1))
    if (
        len(doc_items) != 1 or doc_items[0].payload.get("content_hash") != evidence.document_hash
        or document is None or document.content_hash != evidence.document_hash
        or text_hash(document.raw_text) != evidence.document_hash
    ):
        raise ValidationAppError(
            "先采用当前提案的剧本正文，再采用带出处的镜头。",
            details={"code": "STORY_EXPRESSION_DOCUMENT_REQUIRED"},
        )
    return document


async def expression_receipt(
    session: AsyncSession, document: ScriptDocument, target: Shot, evidence: StoryExpressionItem,
) -> StoryExpressionReceipt:
    slot = (await session.execute(select(Episode.episode_number, Scene.scene_number)
        .join(Scene, Scene.episode_id == Episode.id)
        .where(Scene.id == target.scene_id, Episode.project_id == document.project_id)
    )).one_or_none()
    for location in evidence.points:
        text = getattr(target, location.field) or ""
        if (
            slot is None or tuple(slot) != (location.episode_number, location.scene_number)
            or target.shot_number != location.shot_number or text_hash(text) != location.field_hash
            or text[location.char_start:location.char_end] != location.point.manuscript_phrase
        ):
            raise _unmapped()
    return StoryExpressionReceipt(
        script_document_id=document.id, script_version=document.version, evidence=evidence,
    )
