"""Use the existing film planner with the accepted Agent scope and source receipts."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import ProductionFilmPort
from app.director.agent_facts import GoalExecutionRead, read_goal_execution
from app.director.agent_harness import AgentHalt, AgentLimits
from app.director.agent_leases import utc
from app.director.agent_sessions import AgentSessions
from app.director.agent_sources import AgentSourceBasis, require_plan_sources
from app.director.film_revision import FilmRevisionBase
from app.director.film_timing_advice import timing_drafts
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.turn_models import DirectorTurn
from app.shared.errors import AppError, ConflictError, NotFoundError, ValidationAppError


class FilmPlanBridge:
    def __init__(
        self,
        sessions: AgentSessions,
        film_production_factory: Callable[[AsyncSession], ProductionFilmPort] | None,
        run_production_factory: Callable[[AsyncSession], ProductionRunPort] | None,
    ) -> None:
        self._sessions = sessions
        self.film_production_factory = film_production_factory
        self.run_production_factory = run_production_factory

    async def planner(
        self, session: AsyncSession, project: Project,
    ) -> MasterRunService:
        owner = await session.get(User, self._sessions.actor_id)
        if owner is None:
            raise NotFoundError("Director goal owner not found")
        return MasterRunService(
            session, actor=owner, project=project,
            film_production=(
                self.film_production_factory(session) if self.film_production_factory else None
            ),
            run_production=(
                self.run_production_factory(session) if self.run_production_factory else None
            ),
        )

    async def plan_sources(
        self, session: AsyncSession, *,
        turn: DirectorTurn, project: Project, plan: DirectorMasterRunPlan,
    ) -> AgentSourceBasis:
        assert turn.thread_id is not None
        return await require_plan_sources(
            session, plan=plan, project=project, actor_id=self._sessions.actor_id,
            thread_id=turn.thread_id, model_resolution=dict(turn.model_resolution),
        )

    async def require_timing_advice(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project, data: object,
    ) -> None:
        def stale() -> ValidationAppError:
            return ValidationAppError(
                "原配音时长或素材依据已变化，请重新读取。",
                details={"code": "CONTEXT_STALE"},
            )

        saved = GoalExecutionRead.model_validate(data)
        if (
            turn.thread_id is None or turn.master_run_id != saved.master_run_id
            or not 1 <= len(saved.items) <= 10
            or turn.deadline is not None and utc(turn.deadline) <= datetime.now(UTC)
        ):
            raise stale()
        live = await read_goal_execution(
            session, project_id=project.id, actor_id=turn.actor_id, thread_id=turn.thread_id,
            run_id=saved.master_run_id, delivery_only=False, limit=len(saved.items), offset=0,
        )
        planner = await self.planner(session, project)
        advice = await planner.draft_voice_timing(turn, live)
        if advice is None or timing_drafts(advice.read.model_dump(mode="json")) != timing_drafts(
            data,
        ):
            raise stale()

    async def inline_draft(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project,
    ) -> tuple[dict[str, object] | None, AgentSourceBasis]:
        frozen = turn.intent_snapshot.get("film_revision_bases")
        if not isinstance(frozen, list):
            return None, AgentSourceBasis()
        for raw in frozen:
            if not isinstance(raw, dict) or raw.get("kind") != "pending":
                continue
            try:
                base = FilmRevisionBase.model_validate(raw)
                planner = await self.planner(session, project)
                plan = await planner.revision_film_base(turn, base)
            except (ConflictError, NotFoundError, ValidationError) as exc:
                raise AgentHalt("context_stale") from exc
            film = plan.plan_data.get("complete_film")
            limit = AgentLimits.from_stored(turn.request_summary["limits"]).context_bytes
            if isinstance(film, dict) and len(
                json.dumps(film, ensure_ascii=False).encode("utf-8")
            ) <= min(16384, limit // 6):
                try:
                    sources = await self.plan_sources(
                        session, turn=turn, project=project, plan=plan,
                    )
                except AppError:
                    # The local historical plan is intact. Only its model projection is withheld.
                    return None, AgentSourceBasis()
                return film, sources
        return None, AgentSourceBasis()
