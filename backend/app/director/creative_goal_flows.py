"""BusinessFlow ports for the project's existing story and asset controls."""

from __future__ import annotations

from app.director.business_flows import (
    BusinessFlowDefinition,
    FlowStepSpec,
)

STORY_KEY = "story_development_v1"
ASSET_KEY = "asset_preparation_v1"
CREATIVE_RECEIPTS = frozenset({
    "story_basis", "story_propose", "story_apply",
    "asset_setting", "asset_ready",
})


def creative_goal_definitions() -> tuple[BusinessFlowDefinition, ...]:
    asset_inputs = (
        "asset_id", "asset_version_id", "public_link_id", "public_link_version", "needs_new_media",
    )
    return (
        BusinessFlowDefinition(
            flow_key=STORY_KEY, definition_key=STORY_KEY, definition_version="1",
            state_schema_version="business-flow-state-v1", scope_type="project",
            steps=(
                FlowStepSpec(
                    "story_basis", "read_story_basis", "read",
                    input_keys=("basis_hash", "research"),
                    completion_rule_id="current_creative_basis", domain_receipt="story_basis",
                ),
                FlowStepSpec(
                    "story_proposal", "create_story_proposal", "proposal",
                    dependencies=("story_basis",),
                    input_keys=("basis_hash", "brief", "draft_text", "research"),
                    completion_rule_id="created_typed_story_proposal",
                    domain_receipt="story_propose",
                ),
                FlowStepSpec(
                    "apply_story", "apply_story_proposal", "apply",
                    dependencies=("story_proposal",),
                    completion_rule_id="applied_typed_story_items", domain_receipt="story_apply",
                ),
            ),
            completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
            resume_rule_id="retain_completed_steps", graph_entrypoint=STORY_KEY,
        ),
        BusinessFlowDefinition(
            flow_key=ASSET_KEY, definition_key=ASSET_KEY, definition_version="1",
            state_schema_version="business-flow-state-v1", scope_type="project",
            steps=(
                FlowStepSpec(
                    "asset_setting", "read_asset_setting", "read",
                    input_keys=asset_inputs,
                    completion_rule_id="saved_asset_setting", domain_receipt="asset_setting",
                ),
                FlowStepSpec(
                    "asset_ready", "observe_asset_adoption", "review",
                    dependencies=("asset_setting",),
                    input_keys=asset_inputs,
                    completion_rule_id="current_adopted_asset", domain_receipt="asset_ready",
                ),
            ),
            completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
            resume_rule_id="retain_completed_steps", graph_entrypoint=ASSET_KEY,
        ),
    )
