"""Authenticated acceptance of a persisted Proposal into the Director runtime."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.config import Settings
from app.contracts.director_runtime import RuntimeInput, RuntimeScope
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.runtime.capabilities import require_director_runtime_available
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.models import DirectorRuntimeWakeup
from app.director.runtime.routing import DirectorEngineRouter
from app.director.runtime.wakeups import DirectorRuntimeWakeupService
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.production.command_models import ProductionCommandAuthorization
from app.shared.errors import ConflictError, NotFoundError


class DirectorRuntimeStartService:
    def __init__(self, session: AsyncSession, *, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def accept(
        self,
        *,
        project: Project,
        actor: User,
        proposal_id: UUID,
        authorization_ref: UUID | None,
        request_key: str,
        max_steps: int,
    ) -> tuple[DirectorTurn, DirectorRuntimeWakeup]:
        require_director_runtime_available(self._settings)
        result = await self._session.execute(
            select(DirectorProposal, DirectorThread)
            .join(DirectorThread, DirectorThread.id == DirectorProposal.thread_id)
            .where(
                DirectorProposal.id == proposal_id,
                DirectorProposal.project_id == project.id,
                DirectorThread.project_id == project.id,
            )
        )
        row = result.one_or_none()
        if row is None:
            raise NotFoundError("Director proposal not found")
        proposal, thread = row
        items = list(
            (
                await self._session.scalars(
                    select(DirectorProposalItem)
                    .where(
                        DirectorProposalItem.proposal_id == proposal.id,
                        DirectorProposalItem.project_id == project.id,
                    )
                    .order_by(DirectorProposalItem.id)
                )
            ).all()
        )
        grant: ProductionCommandAuthorization | None = None
        production_attempt: DirectorBusinessFlowStepAttempt | None = None
        if authorization_ref is not None:
            grant = await self._session.scalar(
                select(ProductionCommandAuthorization).where(
                    ProductionCommandAuthorization.id == authorization_ref,
                    ProductionCommandAuthorization.project_id == project.id,
                    ProductionCommandAuthorization.actor_id == actor.id,
                )
            )
            if grant is None:
                raise NotFoundError("Production authorization not found")
            grant.require_director_authorization()
            decision_id = grant.command_key.removeprefix("approved:")
            if (
                thread.scope_type != "shot"
                or grant.shot_id != thread.scope_entity_id
                or request_key != f"director-delegation:{decision_id}"
                or not any(
                    item.command == "production.request_stage_execution"
                    and item.payload.get("authorization_ref") == str(grant.id)
                    for item in items
                )
            ):
                raise ConflictError(
                    "Production authorization is outside the Proposal scope",
                    details={"code": "DIRECTOR_AUTHORIZATION_SCOPE_MISMATCH"},
                )
            production_attempt = await self._session.scalar(
                select(DirectorBusinessFlowStepAttempt).where(
                    DirectorBusinessFlowStepAttempt.project_id == project.id,
                    DirectorBusinessFlowStepAttempt.authorization_ref == grant.id,
                    DirectorBusinessFlowStepAttempt.command_key == grant.command_key,
                ),
            )
            if production_attempt is not None and (
                production_attempt.scope_type != "shot"
                or production_attempt.scope_entity_id != grant.shot_id
                or production_attempt.payload_hash != grant.request_hash
            ):
                raise ConflictError("委托与已确认的制作范围不一致")
        context_snapshot: dict[str, object] = {
            "proposal_id": str(proposal.id),
            "proposal_status": proposal.status,
            "proposal_items": [
                {
                    "id": str(item.id),
                    "command": item.command,
                    "status": item.status,
                    "expected_target_version": item.expected_target_version,
                }
                for item in items
            ],
            "authorization_ref": str(grant.id) if grant is not None else None,
            "authorization_request_hash": grant.request_hash if grant is not None else None,
        }
        intent_snapshot: dict[str, object] = {
            "task": "proposal_runtime",
            "proposal_id": str(proposal.id),
            "proposal_version": 1,
            "authorization_ref": str(grant.id) if grant is not None else None,
        }
        if production_attempt is not None:
            context_snapshot["flow_attempt"] = str(production_attempt.id)
            intent_snapshot["master_run_epoch"] = production_attempt.control_epoch
        turn, created = await DirectorTurnService(self._session).create_or_get(
            project=project,
            actor=actor,
            scope_type=thread.scope_type,
            scope_entity_id=thread.scope_entity_id,
            request_key=request_key,
            context_snapshot=context_snapshot,
            intent_snapshot=intent_snapshot,
            max_steps=max_steps,
        )
        if created:
            turn.proposal_id = proposal.id
            turn.thread_id = thread.id
            if production_attempt is not None:
                turn.master_run_id = production_attempt.supervisor_run_id
                turn.plan_revision = production_attempt.plan_revision
                turn.business_flow_step_attempt_id = production_attempt.id
            turn.origin_agent_turn_id = await self._session.scalar(select(DirectorTurn.id).where(
                DirectorTurn.project_id == project.id,
                DirectorTurn.turn_kind == "agent",
                DirectorTurn.proposal_id == proposal.id,
                DirectorTurn.status == "completed",
            ))
            await self._session.flush()
        elif turn.proposal_id != proposal.id or turn.business_flow_step_attempt_id != (
            production_attempt.id if production_attempt is not None else None
        ):
            raise ConflictError(
                "Director request key belongs to another Proposal",
                details={"code": "DIRECTOR_RUNTIME_REQUEST_CONFLICT"},
            )
        control = await DirectorEngineRouter(
            settings=self._settings,
            controls=DirectorRuntimeControlService(self._session),
        ).bind_new(turn, created=created)
        request = RuntimeInput(
            scope=RuntimeScope(
                workspace_id=project.workspace_id,
                project_id=project.id,
                actor_id=actor.id,
            ),
            turn_id=turn.id,
            runtime_execution_id=control.runtime_execution_id,
            engine_version=control.engine_version,
            input_reference=proposal.id,
            authorization_ref=authorization_ref,
            max_steps=max_steps,
        )
        wakeup = await DirectorRuntimeWakeupService(self._session).enqueue_start(request)
        return turn, wakeup

    async def accept_existing_new_turn(
        self,
        *,
        project: Project,
        actor: User,
        turn: DirectorTurn,
        proposal_id: UUID,
        created: bool,
        authorization_ref: UUID | None = None,
    ) -> DirectorRuntimeWakeup | None:
        """Bind or replay an exact durable Turn; unbound old Turns are rejected."""

        require_director_runtime_available(self._settings)
        if turn.project_id != project.id or turn.actor_id != actor.id:
            raise NotFoundError("Director turn not found")
        proposal = await self._session.scalar(
            select(DirectorProposal).where(
                DirectorProposal.id == proposal_id,
                DirectorProposal.project_id == project.id,
            )
        )
        if proposal is None:
            raise NotFoundError("Director proposal not found")
        if turn.proposal_id is None:
            turn.proposal_id = proposal.id
        elif turn.proposal_id != proposal.id:
            raise ConflictError(
                "Director turn belongs to another Proposal",
                details={"code": "DIRECTOR_RUNTIME_REQUEST_CONFLICT"},
            )
        intent = dict(turn.intent_snapshot or {})
        intent.update(
            {
                "proposal_id": str(proposal.id),
                "proposal_version": 1,
                "authorization_ref": (
                    str(authorization_ref) if authorization_ref is not None else None
                ),
            }
        )
        turn.intent_snapshot = intent
        await self._session.flush()
        control = await DirectorEngineRouter(
            settings=self._settings,
            controls=DirectorRuntimeControlService(self._session),
        ).bind_new(turn, created=created)
        max_steps_raw = (turn.request_summary or {}).get("max_steps", 6)
        max_steps = (
            max_steps_raw if isinstance(max_steps_raw, int) and 1 <= max_steps_raw <= 8 else 6
        )
        request = RuntimeInput(
            scope=RuntimeScope(
                workspace_id=project.workspace_id,
                project_id=project.id,
                actor_id=actor.id,
            ),
            turn_id=turn.id,
            runtime_execution_id=control.runtime_execution_id,
            engine_version=control.engine_version,
            input_reference=proposal.id,
            authorization_ref=authorization_ref,
            max_steps=max_steps,
        )
        return await DirectorRuntimeWakeupService(self._session).enqueue_start(request)

    async def accept_existing_detached_turn(
        self,
        *,
        project: Project,
        actor: User,
        turn: DirectorTurn,
        created: bool,
    ) -> DirectorRuntimeWakeup | None:
        """Bind a newly generated draft-only suggestion without inventing a Proposal row."""

        require_director_runtime_available(self._settings)
        if turn.project_id != project.id or turn.actor_id != actor.id:
            raise NotFoundError("Director turn not found")
        task = (turn.request_summary or {}).get("task")
        if (
            turn.proposal_id is not None
            or task != "shot_director_suggestion"
            or not turn.output_hash
            or not turn.output_snapshot
        ):
            raise ConflictError(
                "Director turn is not a persisted draft-only suggestion",
                details={"code": "DIRECTOR_RUNTIME_INPUT_INVALID"},
            )
        control = await DirectorEngineRouter(
            settings=self._settings,
            controls=DirectorRuntimeControlService(self._session),
        ).bind_new(turn, created=created)
        max_steps_raw = (turn.request_summary or {}).get("max_steps", 4)
        max_steps = (
            max_steps_raw if isinstance(max_steps_raw, int) and 1 <= max_steps_raw <= 8 else 4
        )
        request = RuntimeInput(
            scope=RuntimeScope(
                workspace_id=project.workspace_id,
                project_id=project.id,
                actor_id=actor.id,
            ),
            turn_id=turn.id,
            runtime_execution_id=control.runtime_execution_id,
            engine_version=control.engine_version,
            input_reference=turn.id,
            max_steps=max_steps,
        )
        return await DirectorRuntimeWakeupService(self._session).enqueue_start(request)


__all__ = ["DirectorRuntimeStartService"]
