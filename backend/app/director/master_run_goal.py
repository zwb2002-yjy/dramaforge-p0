"""Bind goals to their origin turns and project their activity from production facts."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User, Workspace
from app.contracts.domain_events import (
    MasterRunChanged,
)
from app.contracts.production_facts import ProductionRunPort
from app.director.assistant_models import DirectorThread
from app.director.business_flows import (
    BusinessFlowService,
)
from app.director.cancel_execution import run_production_stop
from app.director.complete_film_plan import (
    SCHEMA_VERSION as COMPLETE_FILM_SCHEMA,
)
from app.director.complete_film_plan import (
    CompleteFilmPreview,
)
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunControlReceipt,
    DirectorMasterRunPlan,
)
from app.director.master_run_notices import append_master_run_notice
from app.director.master_run_plan_catalog import MasterRunPlanCatalog
from app.director.master_run_state import get_master_run
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError


class MasterRunGoals:
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        flows: BusinessFlowService,
        run_production: ProductionRunPort | None,
        catalog: MasterRunPlanCatalog,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flows = flows
        self._run_production = run_production
        self._catalog = catalog

    async def get(self, run_id: UUID) -> DirectorMasterRun:
        return await get_master_run(self._session, self._project.id, run_id)

    async def list_runs(
        self, *, status: str | None = None, include_archived: bool = False,
        limit: int = 50, offset: int = 0,
    ) -> list[DirectorMasterRun]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid master run page")
        query = select(DirectorMasterRun).where(
            DirectorMasterRun.project_id == self._project.id
        )
        if status in {"waiting", "running"}:
            query = query.where(DirectorMasterRun.status.in_(("waiting", "running")))
        elif status is not None:
            query = query.where(DirectorMasterRun.status == status)
        if not include_archived:
            query = query.where(DirectorMasterRun.archived_at.is_(None))
        query = query.order_by(DirectorMasterRun.updated_at.desc(), DirectorMasterRun.id)
        if status in {"waiting", "running"}:
            result: list[DirectorMasterRun] = []
            scan_offset = 0
            while len(result) < limit:
                batch = list(await self._session.scalars(query.limit(50).offset(scan_offset)))
                for run in batch:
                    if (await self.activity(run))[0] != status:
                        continue
                    if offset:
                        offset -= 1
                        continue
                    result.append(run)
                    if len(result) == limit:
                        return result
                if len(batch) < 50:
                    break
                scan_offset += len(batch)
            return result
        return list(
            await self._session.scalars(
                query.limit(limit).offset(offset)
            )
        )

    async def list_readable_goals(
        self, *, thread_id: UUID, limit: int = 6, offset: int = 0,
    ) -> list[DirectorMasterRun]:
        """Discover same-thread goal identities without creative text or control actions."""
        if not 1 <= limit <= 11 or not 0 <= offset <= 100_000:
            raise ValidationAppError("Invalid Director goal directory page")
        query = select(DirectorMasterRun).join(
            DirectorThread, DirectorThread.id == DirectorMasterRun.source_thread_id,
        ).join(Workspace, Workspace.id == DirectorMasterRun.workspace_id).where(
            DirectorMasterRun.project_id == self._project.id,
            DirectorMasterRun.workspace_id == self._project.workspace_id,
            DirectorMasterRun.actor_id == self._actor.id,
            DirectorMasterRun.source_thread_id == thread_id,
            Workspace.owner_user_id == self._actor.id,
            DirectorThread.project_id == self._project.id,
            DirectorThread.created_by == self._actor.id,
            DirectorThread.scope_type == "project",
            DirectorThread.scope_entity_id == self._project.id,
        ).order_by(DirectorMasterRun.created_at.desc(), DirectorMasterRun.id.desc())
        return list(await self._session.scalars(query.offset(offset).limit(limit)))

    async def create_for_origin_turn(
        self, *, turn_id: UUID, goal: str,
    ) -> DirectorMasterRun:
        """Bind one continuous goal to an existing Agent Turn (same transaction).

        Only a real, thread-bound Agent Turn originated by this actor may own a
        run. A second goal for the same turn returns the original binding or
        refuses a different goal; the origin can never be re-bound.
        """
        if len(goal) > 16000:
            raise ValidationAppError("创作目标必须为1至16000个字符")
        text = goal.strip()
        if not text:
            raise ValidationAppError("创作目标必须为1至16000个字符")
        turn = await self._session.scalar(
            select(DirectorTurn).where(
                DirectorTurn.id == turn_id,
                DirectorTurn.project_id == self._project.id,
            )
        )
        if turn is None:
            raise NotFoundError("director turn not found")
        if turn.turn_kind != "agent" or turn.thread_id is None:
            raise ValidationAppError(
                "只有对话中的 Agent Turn 可以建立持续目标",
                details={"code": "MASTER_RUN_ORIGIN_KIND"},
            )
        if (
            turn.actor_id != self._actor.id
            or turn.workspace_id != self._project.workspace_id
        ):
            raise ConflictError(
                "该轮次不属于当前用户或工作空间",
                details={"code": "MASTER_RUN_ORIGIN_MISMATCH"},
            )
        existing = await self._session.scalar(
            select(DirectorMasterRun).where(
                DirectorMasterRun.project_id == self._project.id,
                DirectorMasterRun.origin_turn_id == turn_id,
            )
        )
        if existing is not None:
            request = turn.request_summary.get("request")
            original = request.get("content") if isinstance(request, dict) else None
            if (
                not isinstance(request, dict)
                or request.get("intent") != "create_goal"
                or not isinstance(original, str)
                or original.strip() != text
            ):
                raise ConflictError(
                    "该轮次已经绑定了另一个持续目标",
                    details={"code": "MASTER_RUN_ORIGIN_REBOUND", "run_id": str(existing.id)},
                )
            return existing
        run = DirectorMasterRun(
            project_id=self._project.id,
            workspace_id=self._project.workspace_id,
            actor_id=self._actor.id,
            source_thread_id=turn.thread_id,
            origin_turn_id=turn.id,
            origin_turn_kind="agent",
            goal=text,
            status="planning",
            desired_state="run",
            revision=1,
            control_epoch=0,
        )
        self._session.add(run)
        await self._session.flush()
        if turn.master_run_id is None:
            turn.master_run_id = run.id
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return run

    async def last_verification(self, run: DirectorMasterRun) -> dict[str, object] | None:
        current = run.delivery_verification
        if current is not None:
            if (
                current.get("plan_id") == str(run.current_plan_id)
                and current.get("control_epoch") == run.control_epoch
            ):
                return current
            return None
        data = await self._session.scalar(select(DirectorMasterRunControlReceipt.result_data).where(
            DirectorMasterRunControlReceipt.master_run_id == run.id,
            DirectorMasterRunControlReceipt.project_id == self._project.id,
            DirectorMasterRunControlReceipt.operation == "verify",
        ).order_by(DirectorMasterRunControlReceipt.result_revision.desc()).limit(1))
        result = data.get("verification") if isinstance(data, dict) else None
        if isinstance(result, dict) and result.get("plan_id") == str(run.current_plan_id):
            return {**result, "source": "historical"}
        return None

    async def activity(
        self, run: DirectorMasterRun, *, plan: DirectorMasterRunPlan | None = None,
        unresolved_external_count: int | None = None,
        film_preview: CompleteFilmPreview | None = None,
    ) -> tuple[str, str | None]:
        if (run.desired_state != "run" or run.status not in {"waiting", "running"}
                or run.current_plan_id is None):
            return run.status, run.wait_reason
        plan = plan or await self._catalog.current_plan(run)
        if plan is None:
            return run.status, run.wait_reason
        flows = self._flows
        if unresolved_external_count is None:
            unresolved_external_count = (await flows.progress(run.id))["unresolved_external_count"]
        stale_flow_keys: set[str] = set()
        if plan.schema_version == COMPLETE_FILM_SCHEMA:
            if film_preview is None:
                film_preview = await self._catalog.complete_film_preview(plan)
            if film_preview:
                stale_flow_keys = {
                    step.flow_key
                    for step in [film_preview.story_step, *(
                        step for episode in film_preview.episodes for step in episode.steps
                    )]
                    if step.wait_reason == "input_stale"
                }
        return await flows.run_activity(
            run=run, plan=plan, unresolved_external_count=unresolved_external_count,
            stale_flow_keys=stale_flow_keys,
        )

    async def summary(
        self, run: DirectorMasterRun, *, plan: DirectorMasterRunPlan | None = None,
        film_preview: CompleteFilmPreview | None = None,
    ) -> dict[str, Any]:
        """Counters come from original Flow/Step/Attempt facts, never a cache."""
        progress = await self._flows.progress(run.id)
        status, wait_reason = await self.activity(
            run, plan=plan, unresolved_external_count=progress["unresolved_external_count"],
            film_preview=film_preview,
        )
        production_stop = (
            await run_production_stop(self._session, run, production=self._run_production)
            if run.desired_state == "cancel" else None
        )
        return {
            "status": status,
            "wait_reason": wait_reason,
            "progress": {
                "required_steps": progress["required_steps"],
                "completed_steps": progress["completed_steps"],
                "waiting_user": progress["waiting_user"],
                "waiting_execution": progress["waiting_execution"],
                "blocked_steps": progress["blocked_steps"],
            },
            "unresolved_external_count": (
                production_stop["unresolved_external_count"]
                if production_stop is not None else progress["unresolved_external_count"]
            ),
            "production_stop": production_stop,
            "read_blockers": [],
        }
