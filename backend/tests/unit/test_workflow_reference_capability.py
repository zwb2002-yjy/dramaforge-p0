"""WF6 — multi-character reference / capability gate."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.contracts.reference_capability import (
    MultiCharacterCapabilityStatus,
    dispatch_capability_gate,
)
from app.contracts.shot_reference import ShotReferenceIntent
from app.director.workflows.character_participation import (
    ScreenRole,
    ShotCharacterParticipation,
    ShotParticipationPlan,
)
from app.director.workflows.reference_capability import (
    assess_multi_character_capability,
)
from app.production.model_contract import manifest_subject_reference_limit
from app.production.reference_intents import compile_references
from app.providers.capabilities import Capability
from app.providers.manifest import (
    CapabilitySpec,
    ConstraintSpec,
    InputModeSpec,
    InputSlotSpec,
    ModelManifest,
    SubmissionSemantics,
)


def _manifest(*, max_reference_images: int) -> ModelManifest:
    return ModelManifest(
        manifest_version="1",
        id="agnes/image-model",
        provider_id="agnes",
        model_name="image-model",
        display_name="Image Model",
        capability_specs={
            Capability.IMAGE_GENERATE: CapabilitySpec(
                capability=Capability.IMAGE_GENERATE,
                transport_profile_id="t1",
                input_slots={
                    "reference_image": InputSlotSpec(
                        minimum=0,
                        maximum=max_reference_images,
                        media_types=["image/*"],
                    ),
                },
                constraints=ConstraintSpec(),
            ),
        },
        execution_mode="sync",
        submission_semantics=SubmissionSemantics(),
    )


def _reference_limit(maximum: int) -> int:
    return manifest_subject_reference_limit(
        _manifest(max_reference_images=maximum), Capability.IMAGE_GENERATE, None
    )


def _plan(n: int) -> ShotParticipationPlan:
    chars = [uuid4() for _ in range(n)]
    return ShotParticipationPlan(
        participations=[
            ShotCharacterParticipation(
                asset_id=char,
                asset_version_id=uuid4(),
                screen_role=ScreenRole.PRIMARY if i == 0 else ScreenRole.SECONDARY,
            )
            for i, char in enumerate(chars)
        ]
    )


@pytest.mark.parametrize("maximum", [0, 1, 2])
@pytest.mark.parametrize("accepted,strategy", [
    (False, None), (False, "two-pass-i2i-stabilize-v1"),
    (True, "unknown"), (True, "two-pass-i2i-stabilize-v1"),
])
def test_planning_and_dispatch_share_capacity_and_explicit_consent(maximum, accepted, strategy):
    planning = assess_multi_character_capability(
        maximum=_reference_limit(maximum), plan=_plan(2),
        accept_approximations=accepted, staged_strategy_id=strategy,
    )
    dispatch = dispatch_capability_gate(
        snapshot={"workflow_participations": [
            {"screen_role": "primary"}, {"screen_role": "secondary"},
        ]},
        operations={"image.generate": {"reference_constraints": {"reference_image": {
            "max": maximum,
        }}}},
        accept_approximations=accepted, staged_strategy_id=strategy,
    )
    if planning.status is MultiCharacterCapabilityStatus.EXACT:
        assert dispatch is None
    else:
        assert dispatch is not None
        assert dispatch.model_dump(mode="json") == planning.model_dump(mode="json")


def test_two_character_exact_when_model_supports_two() -> None:
    assessment = assess_multi_character_capability(
        maximum=_reference_limit(2),
        plan=_plan(2),
    )
    assert assessment.status == MultiCharacterCapabilityStatus.EXACT
    assert assessment.required_subject_references == 2
    assert assessment.max_subject_references == 2


def test_two_character_unsupported_when_model_supports_one() -> None:
    assessment = assess_multi_character_capability(
        maximum=_reference_limit(1),
        plan=_plan(2),
    )
    assert assessment.status == MultiCharacterCapabilityStatus.UNSUPPORTED
    assert assessment.max_subject_references == 1
    assert "cannot be preserved" in assessment.reason


def test_two_character_approximate_only_with_accepted_strategy() -> None:
    assessment = assess_multi_character_capability(
        maximum=_reference_limit(1),
        plan=_plan(2),
        accept_approximations=True,
        staged_strategy_id="two-pass-i2i-stabilize-v1",
    )
    assert assessment.status == MultiCharacterCapabilityStatus.APPROXIMATE
    assert assessment.approximate_strategy_id == "two-pass-i2i-stabilize-v1"


def test_two_character_not_approximate_without_accepted_strategy() -> None:
    assessment = assess_multi_character_capability(
        maximum=_reference_limit(1),
        plan=_plan(2),
    )
    assert assessment.status == MultiCharacterCapabilityStatus.UNSUPPORTED


def test_subject_reference_limit_is_exact_to_the_selected_mode() -> None:
    capability = Capability.IMAGE_GENERATE
    manifest = _manifest(max_reference_images=2)
    assert manifest_subject_reference_limit(manifest, capability, None) == 2
    assert manifest_subject_reference_limit(manifest, Capability.VIDEO_IMAGE_TO_VIDEO, None) == 0
    spec = manifest.capability_specs[capability]
    spec.modes = {
        "no_subject": InputModeSpec(id="no_subject", title="No subject slot"),
        "unlimited": InputModeSpec(
            id="unlimited", title="Unlimited subjects",
            input_slots={"reference_image": InputSlotSpec(maximum=None)},
        ),
    }
    spec.default_mode = "no_subject"
    # A parent-level slot must not supply capacity to a mode without it.
    assert manifest_subject_reference_limit(manifest, capability, None) == 0
    assert manifest_subject_reference_limit(manifest, capability, "unlimited") == 2**31 - 1
    with pytest.raises(ValueError, match="mode is not declared"):
        manifest_subject_reference_limit(manifest, capability, "absent")
    spec.default_mode = None
    with pytest.raises(ValueError, match="mode_id is required"):
        manifest_subject_reference_limit(manifest, capability, None)


def test_reference_compiler_no_silent_primary_collapse() -> None:
    """A model that supports only one reference_image must not silently drop B."""
    manifest = _manifest(max_reference_images=1)
    references = [
        ShotReferenceIntent(purpose="identity", artifact_id=uuid4()),
        ShotReferenceIntent(purpose="identity", artifact_id=uuid4()),
    ]
    result = compile_references(
        manifest=manifest,
        capability=Capability.IMAGE_GENERATE,
        references=references,
        mode_id=None,
    )
    assert len(result.planned_references) == 2
    # The second identity reference exceeds cardinality -> unsupported, not dropped.
    deliveries = [ref.delivery for ref in result.planned_references]
    assert "unsupported" in deliveries
    assert len(result.planned_references) == 2


def test_quality_report_one_char_fail_cannot_silently_pass() -> None:
    from app.director.workflows.quality_report import (
        IdentityResultStatus,
        MultiCharacterIdentityReport,
        PerCharacterIdentityResult,
    )

    report = MultiCharacterIdentityReport(
        results=[
            PerCharacterIdentityResult(
                asset_id=uuid4(),
                status=IdentityResultStatus.PASSED,
                evidence="A matches",
                rule="two-source",
            ),
            PerCharacterIdentityResult(
                asset_id=uuid4(),
                status=IdentityResultStatus.FAILED,
                evidence="B drifted",
                rule="two-source",
            ),
        ],
        overall_status="blocked",
    )
    assert report.all_passed is False
    assert report.overall_status == "blocked"


def test_quality_report_forces_blocked_when_fail_and_asked_pass() -> None:
    import pytest
    from app.director.workflows.quality_report import (
        IdentityResultStatus,
        MultiCharacterIdentityReport,
        PerCharacterIdentityResult,
    )

    with pytest.raises(ValueError):
        MultiCharacterIdentityReport(
            results=[
                PerCharacterIdentityResult(
                    asset_id=uuid4(),
                    status=IdentityResultStatus.FAILED,
                    evidence="B drifted",
                ),
            ],
            overall_status="passed",
        )
