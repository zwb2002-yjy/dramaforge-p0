"""Advance a fixed Director workflow from its durable Turn and domain facts."""

from app.contracts.director_runtime import ResumeSignal, RuntimeInput, RuntimeView
from app.director.runtime.ports import (
    DirectorRuntimeToolPort,
    RuntimeDecisionFact,
    RuntimeProposalFact,
)
from app.shared.errors import ConflictError, ValidationAppError

_SUCCESS = frozenset({
    "succeeded", "completed", "cached", "completed_after_cancel", "late_completed",
})
_FAILURE = frozenset({"failed", "cancelled"})


class WorkflowSteps:
    def __init__(self, tools: DirectorRuntimeToolPort) -> None:
        self._tools = tools

    async def start(self, view: RuntimeView, request: RuntimeInput) -> RuntimeView:
        advanced = self._step(view, request)
        proposal = await self._tools.propose(request)
        waiting = advanced.model_copy(update={
            "status": "awaiting_user", "wait_reason": "proposal_decision",
            "proposal_id": proposal.proposal_id,
        })
        if proposal.persisted_decision is None:
            return waiting
        return await self._apply_decision(waiting, request, proposal, RuntimeDecisionFact(
            decision=proposal.persisted_decision,
            decision_version=proposal.proposal_version,
            next_action=proposal.next_action,
        ))

    async def resume(
        self, view: RuntimeView, request: RuntimeInput, signal: ResumeSignal,
    ) -> RuntimeView:
        expected_reason = {
            "proposal_decision": "user_decision",
            "runtime_decision_pending": "user_decision",
            "production_fact": "production_fact",
            "confirm_candidate": "user_decision",
        }.get(view.wait_reason or "")
        if signal.reason != expected_reason:
            raise ValidationAppError(
                "Director signal does not match the current wait",
                details={"code": "DIRECTOR_RESUME_REASON_INVALID"},
            )
        advanced = self._step(view, request)
        if view.wait_reason == "production_fact":
            fact = await self._tools.execution_fact(signal)
            if view.node_run_ids != (fact.id,) or fact.project_id != request.scope.project_id:
                raise ConflictError(
                    "Production fact does not match the runtime receipt",
                    details={"code": "DIRECTOR_PRODUCTION_FACT_MISMATCH"},
                )
            if fact.status not in _SUCCESS | _FAILURE:
                raise ConflictError(
                    "Production execution has not reached a terminal fact",
                    details={"code": "DIRECTOR_PRODUCTION_NOT_COMPLETE", "status": fact.status},
                )
            if fact.status in _FAILURE:
                return advanced.model_copy(update={
                    "status": "failed", "wait_reason": "execution_failed",
                })
            return advanced.model_copy(update={
                "status": "awaiting_user", "wait_reason": "confirm_candidate",
            })

        decision = await self._tools.decision(signal)
        if view.wait_reason == "confirm_candidate":
            return advanced.model_copy(update={
                "status": "completed",
                "wait_reason": (
                    "candidate_confirmed" if decision.decision == "accept" else "candidate_rejected"
                ),
            })
        proposal = await self._tools.propose(request) if decision.next_action == "execute" else None
        return await self._apply_decision(advanced, request, proposal, decision)

    async def _apply_decision(
        self, view: RuntimeView, request: RuntimeInput, proposal: RuntimeProposalFact | None,
        decision: RuntimeDecisionFact,
    ) -> RuntimeView:
        if decision.decision == "reject" or decision.next_action == "complete":
            return view.model_copy(update={
                "status": "completed",
                "wait_reason": (
                    "proposal_rejected" if decision.decision == "reject" else "proposal_applied"
                ),
            })
        if (
            proposal is None or proposal.proposal_id != view.proposal_id
            or proposal.command_key is None
        ):
            raise ConflictError(
                "Director execution has no matching proposal command",
                details={"code": "PRODUCTION_COMMAND_NOT_AUTHORIZED"},
            )
        advanced = self._step(view, request)
        receipt = await self._tools.submit_execution(
            request=request, proposal=proposal, command_key=proposal.command_key,
        )
        return advanced.model_copy(update={
            "status": "awaiting_execution", "wait_reason": "production_fact",
            "dispatched_command_key": proposal.command_key,
            "node_run_ids": (receipt.node_run_id,),
        })

    @staticmethod
    def _step(view: RuntimeView, request: RuntimeInput) -> RuntimeView:
        if view.step_count >= request.max_steps:
            raise ConflictError(
                "Director runtime reached its step limit",
                details={"code": "DIRECTOR_RUNTIME_STEP_LIMIT"},
            )
        return view.model_copy(update={
            "step_count": view.step_count + 1, "revision": view.revision + 1,
        })
