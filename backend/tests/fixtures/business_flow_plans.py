"""Shared BusinessFlow plan fixtures for PostgreSQL integration tests."""

from uuid import UUID

from app.director.business_flows import (
    BusinessFlowDefinition,
    BusinessFlowDefinitionRegistry,
    FlowStepSpec,
)

FLOW = BusinessFlowDefinition(
    flow_key="pg_probe",
    definition_key="pg_probe",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="project",
    steps=(
        FlowStepSpec(step_key="read", tool_name="project_get", action_kind="read"),
        FlowStepSpec(
            step_key="propose",
            tool_name="shot_prompt_propose",
            action_kind="proposal",
            dependencies=("read",),
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="pg_probe",
)
REGISTRY = BusinessFlowDefinitionRegistry((FLOW,))


def _flow_spec(project_id: UUID, *, mark: str = "keep") -> dict[str, object]:
    return {
        "flow_key": "pg_probe",
        "definition_key": "pg_probe",
        "definition_version": "1",
        "scope_type": "project",
        "scope_entity_id": str(project_id),
        "input": {"mark": mark},
    }


def _plan(run, *, flows, current_plan=None, dispositions=None):
    data = {
        "goal": run.goal,
        "flows": flows,
        "dependencies": [],
        "completion": [{"rule_id": "all_required_steps_succeeded"}],
        "input_versions": {},
        "limits": {"max_steps": 3},
        "decision_basis": {
            "expected_run_revision": run.revision,
            "expected_control_epoch": run.control_epoch,
            "current_plan_id": str(run.current_plan_id) if run.current_plan_id else None,
            "current_plan_revision": current_plan.revision if current_plan else None,
        },
    }
    if dispositions is not None:
        data["flow_dispositions"] = dispositions
    return data
