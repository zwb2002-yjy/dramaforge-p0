"""Bind outbound structured text to the exact formal Story rows it includes."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.director.agent_source_basis import AgentSourceBasis, merge_source_bases
from app.director.agent_sources import (
    formal_story_source_basis,
    read_formal_story_refs,
    read_source_basis,
    require_source_basis,
)
from app.director.formal_edit_sources import read_applied_edit_sources
from app.director.library_citations import validate_library_references
from app.director.story_expression import current_direction_expressions, expression_sources
from app.director.story_proposal import get_or_create_project_thread
from app.director.text_transport import DirectorTextSourceAdmission, DirectorTextSourceCheck
from app.director.turn_models import DirectorTurn
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash as saved_timeline_hash
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import PLAN_SOURCE_BASIS
from app.shared.story_expression import DirectionExpressionSnapshot
from app.shared.story_provenance import FormalEditReadRef, StoryEntityVersion, StorySourceReadRef


def _stale() -> ValidationAppError:
    return ValidationAppError(
        "The formal Story context changed before text submission",
        details={"code": "SOURCE_USE_CONTEXT_CHANGED"},
    )


async def _text_thread(session: AsyncSession, project: Project, actor: User) -> UUID:
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    thread = await get_or_create_project_thread(session, project_id=project.id, actor=actor)
    return thread.id


def _require_scope(
    turn: DirectorTurn, project: Project, actor: User, thread_id: UUID, project_version: int,
) -> None:
    if (
        turn.project_id != project.id or turn.workspace_id != project.workspace_id
        or turn.actor_id != actor.id or turn.thread_id != thread_id
        or project.version != project_version
    ):
        raise _stale()


def require_proposal_text_sources(turn: DirectorTurn, thread_id: UUID) -> None:
    if turn.thread_id != thread_id:
        raise ValidationAppError(
            "Stored text cannot form a new proposal without its original source scope",
            details={"code": "SOURCE_USE_CONTEXT_UNPROVEN"},
        )
    read_source_basis(turn.response_summary.get(PLAN_SOURCE_BASIS))


async def _authorize_reads(
    session: AsyncSession,
    *,
    project: Project,
    actor: User,
    thread_id: UUID,
    turn: DirectorTurn,
    refs: Sequence[StorySourceReadRef | FormalEditReadRef],
    extra: AgentSourceBasis | None = None,
) -> DirectorTextSourceAdmission:
    basis = await formal_story_source_basis(
        session, project=project, actor_id=actor.id, refs=refs,
    )
    if extra is not None:
        basis = merge_source_bases(basis, extra)
    admissions = await require_source_basis(
        session, basis=basis, project=project, actor_id=actor.id, thread_id=thread_id,
        model_resolution=dict(turn.model_resolution),
    )
    return DirectorTextSourceAdmission(
        basis=basis.model_dump(mode="json"),
        admissions=admissions,
        formal_reads=[ref.model_dump(mode="json") for ref in refs],
    )


async def prepare_story_text_check(
    session: AsyncSession,
    *,
    project: Project,
    actor: User,
    members: Sequence[StoryEntityVersion],
    direction: DirectionExpressionSnapshot | None = None,
) -> tuple[UUID, DirectorTextSourceCheck]:
    """Capture scope for the check which runs at each actual submission marker."""
    project_version = project.version
    thread_id = await _text_thread(session, project, actor)
    observed = tuple(members)
    episodes = {item.id: item.version for item in observed if item.kind == "episode"}
    scenes = {item.id: item.version for item in observed if item.kind == "scene"}
    shots = {item.id: item.version for item in observed if item.kind == "shot"}

    async def check(current: AsyncSession, turn: DirectorTurn) -> DirectorTextSourceAdmission:
        _require_scope(turn, project, actor, thread_id, project_version)
        extra = None
        if direction is not None:
            if await current_direction_expressions(current, project.id) != direction:
                raise _stale()
            extra = expression_sources(direction.points)
            if extra.library_refs:
                # The text transport already authorizes the actual destination.
                # This new input also needs an explicit existing source grant;
                # local/unknown destinations acquire no new exemption.
                await validate_library_references(
                    current, actor_id=actor.id, workspace_id=project.workspace_id,
                    project_id=project.id, refs=extra.library_refs,
                    required_uses=frozenset({"research", "creation"}),
                    require_egress_declaration=True,
                )
        queries = (
            (episodes, select(Episode.id, Episode.version).where(
                Episode.project_id == project.id, Episode.id.in_(episodes),
            )),
            (scenes, select(Scene.id, Scene.version).join(Episode, Episode.id == Scene.episode_id)
             .where(Episode.project_id == project.id, Scene.id.in_(scenes))),
            (shots, select(Shot.id, Shot.version).where(
                Shot.project_id == project.id, Shot.id.in_(shots),
            )),
        )
        for expected, statement in queries:
            if expected and dict((await current.execute(statement)).tuples().all()) != expected:
                raise _stale()
        refs = await read_formal_story_refs(
            current, project=project, actor_id=actor.id, members=observed,
        )
        return await _authorize_reads(
            current, project=project, actor=actor, thread_id=thread_id, turn=turn, refs=refs,
            extra=extra,
        )

    return thread_id, check


async def prepare_editing_text_check(
    session: AsyncSession,
    *,
    project: Project,
    actor: User,
    edit_session_id: UUID,
    timeline_version: int,
    timeline_hash: str,
) -> tuple[UUID, DirectorTextSourceCheck]:
    """Carry known complete-film Save ancestry into an actual subtitle text request."""
    project_version = project.version
    thread_id = await _text_thread(session, project, actor)

    async def check(current: AsyncSession, turn: DirectorTurn) -> DirectorTextSourceAdmission:
        _require_scope(turn, project, actor, thread_id, project_version)
        live = (await current.execute(select(EditSession.version, EditSession.timeline).where(
            EditSession.id == edit_session_id, EditSession.project_id == project.id,
        ))).one_or_none()
        if live is None or live.version != timeline_version or (
            saved_timeline_hash(live.timeline) != timeline_hash
        ):
            raise _stale()
        sources = await read_applied_edit_sources(
            current, project=project, actor_id=actor.id, edit_session_id=edit_session_id,
            timeline_version=timeline_version, timeline_hash=timeline_hash,
        )
        return await _authorize_reads(
            current, project=project, actor=actor, thread_id=thread_id, turn=turn,
            refs=[source.reference for source in sources],
        )

    return thread_id, check
