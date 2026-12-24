"""Fixed Workflow decisions, three waits, limits and production receipt identity."""

from __future__ import annotations

from typing import Literal
from uuid import UUID, uuid4

import pytest
from app.contracts.director_runtime import ResumeSignal, RuntimeInput, RuntimeScope, RuntimeView
from app.contracts.production_commands import ExecutionReceipt
from app.contracts.production_facts import ExecutionFact
from app.director.runtime.ports import RuntimeDecisionFact, RuntimeProposalFact
from app.director.runtime.versions import WORKFLOW_STEPS, engine_version
from app.director.runtime.workflow_steps import WorkflowSteps
from app.shared.errors import ConflictError, ValidationAppError


class FakeRuntimeTools:
    def __init__(self, *, project_id: UUID) -> None:
        self.project_id = project_id
        self.proposal_id = uuid4()
        self.node_run_id = uuid4()
        self.artifact_id = uuid4()
        self.decisions: dict[UUID, Literal["accept", "reject"]] = {}
        self.submit_attempts = 0
        self.production_creates = 0
        self.reject_submit = False
        self._receipts: dict[str, ExecutionReceipt] = {}

    async def propose(self, request: RuntimeInput) -> RuntimeProposalFact:
        return RuntimeProposalFact(
            proposal_id=self.proposal_id, proposal_version=3,
            command_key=f"approved:{request.authorization_ref}",
        )

    async def decision(self, signal: ResumeSignal) -> RuntimeDecisionFact:
        return RuntimeDecisionFact(
            decision=self.decisions[signal.reference_id], decision_version=signal.expected_revision,
        )

    async def submit_execution(
        self, *, request: RuntimeInput, proposal: RuntimeProposalFact, command_key: str,
    ) -> ExecutionReceipt:
        assert proposal.proposal_id == self.proposal_id
        assert request.scope.project_id == self.project_id
        assert request.authorization_ref is not None
        assert command_key == f"approved:{request.authorization_ref}"
        if self.reject_submit:
            raise ValidationAppError(
                "Production authorization was revoked",
                details={"code": "PRODUCTION_COMMAND_NOT_AUTHORIZED"},
            )
        self.submit_attempts += 1
        if command_key not in self._receipts:
            self.production_creates += 1
            self._receipts[command_key] = ExecutionReceipt(
                node_run_id=self.node_run_id, graph_id=uuid4(), graph_version_id=uuid4(),
                status="queued", plan_fingerprint="a" * 64,
            )
        return self._receipts[command_key]

    async def execution_fact(self, signal: ResumeSignal) -> ExecutionFact:
        return ExecutionFact(
            id=self.node_run_id, project_id=self.project_id, shot_id=signal.reference_id,
            status="succeeded", stage="video", result_artifact_id=self.artifact_id,
        )


class DetachedRuntimeTools(FakeRuntimeTools):
    async def propose(self, request: RuntimeInput) -> RuntimeProposalFact:
        assert request.input_reference == request.turn_id
        return RuntimeProposalFact(proposal_id=None, proposal_version=3)

    async def decision(self, signal: ResumeSignal) -> RuntimeDecisionFact:
        return (await super().decision(signal)).model_copy(update={"next_action": "complete"})


class PreauthorizedRuntimeTools(FakeRuntimeTools):
    async def propose(self, request: RuntimeInput) -> RuntimeProposalFact:
        return (await super().propose(request)).model_copy(update={
            "persisted_decision": "accept", "next_action": "execute",
        })


def _request(scope: RuntimeScope, turn_id: UUID, *, max_steps: int = 6) -> RuntimeInput:
    return RuntimeInput(
        scope=scope, turn_id=turn_id, runtime_execution_id=uuid4(),
        engine_version=engine_version(WORKFLOW_STEPS), input_reference=uuid4(),
        authorization_ref=uuid4(), max_steps=max_steps,
    )


def _initial(request: RuntimeInput) -> RuntimeView:
    return RuntimeView(
        turn_id=request.turn_id, runtime_execution_id=request.runtime_execution_id,
        engine_version=request.engine_version, state_schema_version=WORKFLOW_STEPS,
        revision=1, step_count=0, status="thinking",
    )


def _signal(
    scope: RuntimeScope, turn_id: UUID, *, reason: Literal["user_decision", "production_fact"],
    reference_id: UUID, revision: int, signal_id: UUID | None = None,
) -> ResumeSignal:
    return ResumeSignal(
        scope=scope, turn_id=turn_id, signal_id=signal_id or uuid4(), reason=reason,
        reference_id=reference_id, expected_revision=revision,
    )


@pytest.fixture
def workflow_request() -> RuntimeInput:
    scope = RuntimeScope(workspace_id=uuid4(), project_id=uuid4(), actor_id=uuid4())
    return _request(scope, uuid4())


async def test_persisted_one_shot_decision_advances_without_second_signal(workflow_request):
    request = workflow_request
    tools = PreauthorizedRuntimeTools(project_id=request.scope.project_id)
    view = await WorkflowSteps(tools).start(_initial(request), request)
    assert view.status == "awaiting_execution" and view.wait_reason == "production_fact"
    assert view.dispatched_command_key == f"approved:{request.authorization_ref}"
    assert tools.submit_attempts == tools.production_creates == 1


@pytest.mark.parametrize("confirm", ["accept", "reject"])
async def test_three_waits_keep_original_receipt_across_fresh_steppers(workflow_request, confirm):
    request = workflow_request
    tools = FakeRuntimeTools(project_id=request.scope.project_id)
    decision = await WorkflowSteps(tools).start(_initial(request), request)
    assert decision.status == "awaiting_user" and decision.wait_reason == "proposal_decision"
    assert decision.proposal_id == tools.proposal_id and tools.submit_attempts == 0
    decision_ref = uuid4()
    tools.decisions[decision_ref] = "accept"
    execution = await WorkflowSteps(tools).resume(decision, request, _signal(
        request.scope, request.turn_id, reason="user_decision", reference_id=decision_ref,
        revision=decision.revision,
    ))
    assert execution.status == "awaiting_execution"
    assert execution.node_run_ids == (tools.node_run_id,)
    candidate = await WorkflowSteps(tools).resume(execution, request, _signal(
        request.scope, request.turn_id, reason="production_fact", reference_id=uuid4(),
        revision=execution.revision,
    ))
    assert candidate.status == "awaiting_user" and candidate.wait_reason == "confirm_candidate"
    reference = uuid4()
    tools.decisions[reference] = confirm
    complete = await WorkflowSteps(tools).resume(candidate, request, _signal(
        request.scope, request.turn_id, reason="user_decision", reference_id=reference,
        revision=candidate.revision,
    ))
    assert complete.status == "completed"
    assert complete.wait_reason == ("candidate_confirmed" if confirm == "accept"
                                    else "candidate_rejected")
    assert tools.submit_attempts == tools.production_creates == 1


@pytest.mark.parametrize("decision", ["accept", "reject"])
async def test_detached_draft_decision_completes_without_production(workflow_request, decision):
    request = workflow_request
    request = request.model_copy(update={"input_reference": request.turn_id})
    tools = DetachedRuntimeTools(project_id=request.scope.project_id)
    waiting = await WorkflowSteps(tools).start(_initial(request), request)
    reference = uuid4()
    tools.decisions[reference] = decision
    completed = await WorkflowSteps(tools).resume(waiting, request, _signal(
        request.scope, request.turn_id, reason="user_decision", reference_id=reference,
        revision=waiting.revision,
    ))
    assert completed.status == "completed"
    assert completed.wait_reason == ("proposal_applied" if decision == "accept"
                                     else "proposal_rejected")
    assert tools.submit_attempts == tools.production_creates == 0


async def test_step_limit_and_mismatched_wait_stop_before_any_production(workflow_request):
    request = workflow_request
    request = request.model_copy(update={"max_steps": 1})
    tools = FakeRuntimeTools(project_id=request.scope.project_id)
    runtime = WorkflowSteps(tools)
    waiting = await runtime.start(_initial(request), request)
    reference = uuid4()
    tools.decisions[reference] = "accept"
    signal = _signal(request.scope, request.turn_id, reason="user_decision",
                     reference_id=reference, revision=waiting.revision)
    with pytest.raises(ConflictError) as limited:
        await runtime.resume(waiting, request, signal)
    assert limited.value.details["code"] == "DIRECTOR_RUNTIME_STEP_LIMIT"
    with pytest.raises(ValidationAppError) as mismatched:
        await runtime.resume(
            waiting, request, signal.model_copy(update={"reason": "production_fact"}),
        )
    assert mismatched.value.details["code"] == "DIRECTOR_RESUME_REASON_INVALID"
    assert tools.submit_attempts == 0


@pytest.mark.parametrize("problem", ["foreign_project", "foreign_run", "running", "failed"])
async def test_production_fact_must_match_original_receipt_and_be_terminal(
    workflow_request, problem,
):
    request = workflow_request
    class ChangedFact(FakeRuntimeTools):
        async def execution_fact(self, signal):
            fact = await super().execution_fact(signal)
            if problem == "foreign_project":
                return fact.model_copy(update={"project_id": uuid4()})
            if problem == "foreign_run":
                return fact.model_copy(update={"id": uuid4()})
            return fact.model_copy(update={"status": problem})

    tools = ChangedFact(project_id=request.scope.project_id)
    waiting = _initial(request).model_copy(update={
        "status": "awaiting_execution", "wait_reason": "production_fact",
        "node_run_ids": (tools.node_run_id,),
    })
    signal = _signal(request.scope, request.turn_id, reason="production_fact",
                     reference_id=uuid4(), revision=waiting.revision)
    if problem == "failed":
        ended = await WorkflowSteps(tools).resume(waiting, request, signal)
        assert ended.status == "failed" and ended.wait_reason == "execution_failed"
    else:
        with pytest.raises(ConflictError) as denied:
            await WorkflowSteps(tools).resume(waiting, request, signal)
        expected = ("DIRECTOR_PRODUCTION_NOT_COMPLETE" if problem == "running"
                    else "DIRECTOR_PRODUCTION_FACT_MISMATCH")
        assert denied.value.details["code"] == expected
    assert tools.submit_attempts == 0


async def test_domain_gate_rejects_revoked_authorization_before_receipt(workflow_request):
    request = workflow_request
    tools = FakeRuntimeTools(project_id=request.scope.project_id)
    tools.reject_submit = True
    runtime = WorkflowSteps(tools)
    waiting = await runtime.start(_initial(request), request)
    reference = uuid4()
    tools.decisions[reference] = "accept"
    with pytest.raises(ValidationAppError) as denied:
        await runtime.resume(waiting, request, _signal(
            request.scope, request.turn_id, reason="user_decision", reference_id=reference,
            revision=waiting.revision,
        ))
    assert denied.value.details["code"] == "PRODUCTION_COMMAND_NOT_AUTHORIZED"
    assert tools.submit_attempts == tools.production_creates == 0
