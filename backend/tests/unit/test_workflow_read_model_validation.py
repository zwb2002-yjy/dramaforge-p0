"""Malformed stored participation stays visible as blocked, never a page crash."""

from copy import deepcopy
from uuid import uuid4

import pytest
from app.assets.models import Shot
from app.director.workflows.workflow_read_models import build_shot_production_workflow
from tests.unit.test_workflow_planning_freeze import _read_one_reference_limit


@pytest.mark.parametrize(
    "invalid",
    [
        "role",
        "asset",
        "version",
        "importance",
        "duplicate",
        "shape",
    ],
)
def test_invalid_participation_is_explicitly_unsupported(invalid):
    entry = {
        "asset_id": str(uuid4()),
        "asset_version_id": str(uuid4()),
        "screen_role": "primary",
        "importance": 50,
    }
    entries = [entry]
    if invalid == "role":
        entry["screen_role"] = "invented-role"
    elif invalid == "asset":
        entry["asset_id"] = "not-a-uuid"
    elif invalid == "version":
        entry["asset_version_id"] = "not-a-uuid"
    elif invalid == "importance":
        entry["importance"] = 101
    elif invalid == "duplicate":
        entries.append(dict(entry))
    else:
        entries = ["invalid"]
    shot = Shot(
        id=uuid4(),
        scene_id=uuid4(),
        project_id=uuid4(),
        shot_number=1,
        status="draft",
        director_state={"workflow_participations": entries},
    )
    before = deepcopy(shot.director_state)
    state = build_shot_production_workflow(
        shot=shot, episode_id=uuid4(), read_subject_reference_limit=_read_one_reference_limit
    )
    assert state.capability_assessment is not None
    assert state.capability_assessment.status == "UNSUPPORTED"
    assert state.capability_assessment.reason
    assert shot.director_state == before


def test_institution_projection_reads_historical_participation_without_claiming_model_capacity():
    shot = Shot(
        id=uuid4(),
        scene_id=uuid4(),
        shot_number=1,
        status="draft",
        director_state={
            "workflow_participations": [
                {
                    "asset_id": str(uuid4()),
                    "asset_version_id": str(uuid4()),
                    "screen_role": "primary",
                }
            ]
        },
    )
    state = build_shot_production_workflow(shot=shot, episode_id=uuid4())
    assert state.capability_assessment.status == "assessment_unavailable"
    assert state.capability_assessment.max_subject_references is None
    assert (
        state.participations[0].asset_id
        == shot.director_state["workflow_participations"][0]["asset_id"]
    )


def test_no_participation_does_not_read_the_model_mode():
    def unused_limit() -> int:
        raise AssertionError("a shot without participation does not need a mode")

    shot = Shot(
        id=uuid4(), scene_id=uuid4(), project_id=uuid4(), shot_number=1,
        status="draft", director_state={},
    )
    state = build_shot_production_workflow(
        shot=shot, episode_id=uuid4(), read_subject_reference_limit=unused_limit
    )
    assert state.capability_assessment is None


def test_only_institution_production_projections_are_registered():
    from app.main import app

    schema = app.openapi()
    paths = schema["paths"]
    project = "/api/v1/projects/{project_id}"
    shot = project + "/shots/{shot_id}"
    assert project + "/workflow-overview" not in paths and shot + "/workflow-state" not in paths
    assert "get" in paths[project + "/production-workflow/overview"]
    assert "get" in paths[shot + "/production-workflow"]
    assert (
        "production_workflow_state"
        in schema["components"]["schemas"]["ShotProductionWorkflowStateResponse"]["properties"]
    )


def test_reopening_and_saving_a_legacy_plan_exports_only_current_keys():
    from app.assets.schemas import editable_shot_director_state, save_shot_director_state

    original = {
        "workflow_template_key": "two-character-dialogue-v1",
        "workflow_participations": [],
        "model_overrides": {"video_model_id": "historical"},
    }
    untouched = deepcopy(original)
    draft = editable_shot_director_state(original)
    assert draft == {
        "production_planning_version": 2,
        "production_template_key": "two-character-dialogue-v1",
        "production_participations": [],
    }
    assert original == untouched
    saved = save_shot_director_state(original, {"action": {"description": "走向河岸"}})
    assert {k: saved[k] for k in draft} == draft
    assert saved["model_overrides"] == original["model_overrides"]
    assert "workflow_template_key" not in saved and "workflow_participations" not in saved
    with pytest.raises(ValueError):
        save_shot_director_state(original, {"workflow_template_key": "retired-write"})
