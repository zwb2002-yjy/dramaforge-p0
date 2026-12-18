"""Read original film expression proof and check whether citations remain visible."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import ScriptDocument
from app.assets.source_retrieval import SourceRetrieval
from app.director.agent_story_sources import _story_apply_plan
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.film_expression_receipts import require_film_expression_receipt
from app.director.film_expressions import read_film_expression_plan
from app.director.library_citations import LibraryCitation, LibraryReference
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.master_run_plan_contract import plan_hash
from app.director.story_expression import text_hash
from app.shared.errors import AppError
from app.shared.story_expression import (
    FILM_EXPRESSION_PROOF,
    FilmExpressionPlan,
    FilmExpressionReceipt,
    StoryExpressionKind,
    StoryNarrationLocation,
)


class FilmExpressionView(BaseModel):
    """Sources are exposed only as existing citation links, never private receipt JSON."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: Literal["planned", "applied", "delivered"]
    phrase: str
    kind: StoryExpressionKind
    field: Literal["visual_description", "dialogue", "narration"]
    scene_number: int | None = None
    shot_number: int | None = None
    segment_key: str | None = None
    script_version: int | None = None
    receipt_id: UUID | None = None
    citation: LibraryCitation | None = None


async def _current_applied_proof(
    session: AsyncSession, *, plan: DirectorMasterRunPlan, project: Project, actor: User,
    story: dict[str, object], own_frozen: FilmExpressionPlan | None,
) -> tuple[FilmExpressionReceipt, UUID] | None:
    from app.director.complete_film_plan import CompleteFilmPlanInput

    try:
        proof = FilmExpressionReceipt.model_validate(story[FILM_EXPRESSION_PROOF])
        original = plan if proof.plan_id == plan.id else await session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.id == proof.plan_id,
                DirectorMasterRunPlan.project_id == project.id,
                DirectorMasterRunPlan.created_by_actor_id == actor.id,
            ),
        )
        if (
            original is None
            or original.project_id != project.id or original.created_by_actor_id != actor.id
            or original.revision != proof.plan_revision or original.plan_hash != proof.plan_hash
            or plan_hash(original.schema_version, original.plan_data) != proof.plan_hash
        ):
            return None
        frozen = own_frozen if original.id == plan.id else read_film_expression_plan(
            original.plan_data,
            CompleteFilmPlanInput.model_validate(original.plan_data["complete_film"]),
        )
        if frozen is None or require_film_expression_receipt(
            story, frozen, plan_id=original.id, plan_revision=original.revision,
            plan_hash=original.plan_hash,
        ) != proof:
            return None
        doc = await session.scalar(select(ScriptDocument).where(
            ScriptDocument.id == proof.script_document_id, ScriptDocument.project_id == project.id,
        ))
        if (
            doc is None or proof.script_version != doc.version
            or proof.document_hash != doc.content_hash
            or proof.document_hash != text_hash(doc.raw_text)
        ):
            return None
        attempt = DirectorBusinessFlowStepAttempt
        rows = list(await session.scalars(select(attempt).where(
            attempt.project_id == project.id, attempt.plan_id == original.id,
            attempt.supervisor_run_id == original.master_run_id,
            attempt.action_key == "complete_film.apply_story", attempt.status == "succeeded",
        ).limit(2)))
        if len(rows) != 1:
            return None
        recorded = rows[0].receipt_ref
        if not isinstance(recorded, dict):
            return None
        plan_origin = await _story_apply_plan(
            session, project=project, actor_id=actor.id, attempt=rows[0], receipt=recorded,
        )
        original_episodes = recorded.get("episodes")
        if plan_origin is None or plan_origin[0].id != original.id or not isinstance(
            original_episodes, dict,
        ):
            return None
        original_episode = original_episodes.get(str(proof.episode_number))
        if (
            not isinstance(original_episode, dict)
            or original_episode.get(FILM_EXPRESSION_PROOF) != proof.model_dump(mode="json")
        ):
            return None
        return proof, rows[0].id
    except (AppError, KeyError, ValidationError, ValueError):
        return None


async def film_expression_views(
    session: AsyncSession, *, plan: DirectorMasterRunPlan, project: Project, actor: User,
    number: int, own_frozen: FilmExpressionPlan | None, draft_hash: str,
    story: dict[str, object] | None, delivered: dict[str, object] | None,
) -> list[FilmExpressionView]:
    if story is not None:
        if story.get("episode_draft_hash") != draft_hash or FILM_EXPRESSION_PROOF not in story:
            return []
        verified = await _current_applied_proof(
            session, plan=plan, project=project, actor=actor, story=story, own_frozen=own_frozen,
        )
        if verified is None:
            return []
        proof, receipt_id = verified
        locations = [item.location for item in proof.points]
        exported_story = delivered.get("story") if delivered else None
        phase: Literal["planned", "applied", "delivered"] = (
            "delivered" if isinstance(exported_story, dict)
            and exported_story.get(FILM_EXPRESSION_PROOF) == story[FILM_EXPRESSION_PROOF]
            and exported_story.get("episode_id") == str(proof.episode_id)
            else "applied"
        )
        script_version = proof.script_version
    elif own_frozen is not None:
        locations = [point for point in own_frozen.points if point.episode_number == number]
        phase = "planned"
        script_version = None
        receipt_id = None
    else:
        return []
    retrieval = SourceRetrieval(
        session, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    visible = []
    for location in locations:
        point = location.point
        citation = None
        if (access := point.citation) and access.chunk_id and access.content_hash:
            try:
                hit = await retrieval.read_cited_chunk(
                    access.chunk_id, expected_hash=access.content_hash,
                )
                if LibraryReference.passage(hit).production_access() == access:
                    citation = LibraryCitation.from_hit(hit)
            except AppError:
                pass
        scene: int | None
        shot: int | None
        segment: str | None
        if isinstance(location, StoryNarrationLocation):
            scene, shot, segment = None, None, location.segment_key
        else:
            scene, shot, segment = location.scene_number, location.shot_number, None
        visible.append(FilmExpressionView(
            phase=phase, phrase=point.phrase, kind=point.kind, field=location.field,
            segment_key=segment, scene_number=scene, shot_number=shot,
            script_version=script_version, receipt_id=receipt_id, citation=citation,
        ))
    return visible
