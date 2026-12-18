"""Planning adapter for the shared multi-character reference-capacity contract."""

from __future__ import annotations

from app.contracts import reference_capability as capacity
from app.director.workflows.character_participation import ShotParticipationPlan


def required_subject_references(plan: ShotParticipationPlan) -> int:
    """Number of distinct visible controlled characters that need identity refs."""
    return plan.visible_controlled_count


def assess_multi_character_capability(
    *,
    plan: ShotParticipationPlan,
    maximum: int,
    accept_approximations: bool = False,
    staged_strategy_id: str | None = None,
) -> capacity.ReferenceCapabilityAssessment:
    """Translate planning inputs into the shared capacity and consent contract."""
    return capacity.assess_reference_capacity(
        required=required_subject_references(plan),
        maximum=maximum,
        accept_approximations=accept_approximations,
        staged_strategy_id=staged_strategy_id,
    )
