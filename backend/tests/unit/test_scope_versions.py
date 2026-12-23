"""One scope/version contract for Director diagnostics and the model tools.

Execution diagnostics (``ProductionRunFacts.diagnostics``) and the read-only
model tools (``DirectorModelTools``) resolve the same Director scope, so they
must report the same ``observed_versions`` for it and reject the same stale or
out-of-scope reads.
"""

from uuid import UUID, uuid4

import pytest
from app.assets.models import Scene, Shot
from app.contracts.director_model_tools import ModelCapabilitiesInput, ModelToolScope
from app.contracts.production_facts import DiagnosticScope, ExecutionDiagnosticsInput
from app.production.application.run_facts import ProductionRunFacts
from app.shared.errors import ConflictError, ValidationAppError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.unit.test_director_model_tools import _fixture, _preview

_CAPABILITIES = ModelCapabilitiesInput(stage="image_keyframe", mode_id="text_to_image")


def _fields(project_scope: ModelToolScope, scope_type: str, entity_id: UUID) -> dict[str, object]:
    return {
        **project_scope.model_dump(exclude={"expected_versions"}),
        "scope_type": scope_type,
        "scope_entity_id": entity_id,
    }


def _model_scope(
    project_scope: ModelToolScope,
    scope_type: str,
    entity_id: UUID,
    expected_versions: dict[str, int] | None = None,
) -> ModelToolScope:
    return ModelToolScope(
        **_fields(project_scope, scope_type, entity_id),
        expected_versions=expected_versions or {},
    )


def _diagnostic_scope(
    project_scope: ModelToolScope,
    scope_type: str,
    entity_id: UUID,
    expected_versions: dict[str, int] | None = None,
) -> DiagnosticScope:
    return DiagnosticScope(
        **_fields(project_scope, scope_type, entity_id),
        expected_versions=expected_versions or {},
    )


async def _diagnostics(
    session: AsyncSession, scope: DiagnosticScope, shot_id: UUID,
):
    return await ProductionRunFacts(session).diagnostics(
        scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot_id),
    )


async def test_both_paths_report_the_same_observed_versions_for_a_scope(
    session: AsyncSession,
) -> None:
    port, project_scope, shot, _, project, _ = await _fixture(session)
    report = await port.inspect(scope=project_scope, request=_CAPABILITIES)
    request = _preview(shot, report)
    scene_version = await session.scalar(select(Scene.version).where(Scene.id == shot.scene_id))
    project_key = f"project:{project.id}"
    for scope_type, entity_id, expected in (
        (
            "shot",
            shot.id,
            {project_key: project.version, f"shot:{shot.id}": shot.version},
        ),
        (
            "scene",
            shot.scene_id,
            {
                project_key: project.version,
                f"scene:{shot.scene_id}": scene_version,
                f"shot:{shot.id}": shot.version,
            },
        ),
    ):
        previewed = await port.preview(
            scope=_model_scope(project_scope, scope_type, entity_id), request=request,
        )
        diagnosed = await _diagnostics(
            session, _diagnostic_scope(project_scope, scope_type, entity_id), shot.id,
        )
        assert previewed.observed_versions == diagnosed.observed_versions == expected


async def test_a_project_scope_names_only_its_own_row(session: AsyncSession) -> None:
    port, project_scope, shot, _, project, _ = await _fixture(session)
    observed = {f"project:{project.id}": project.version}
    inspected = await port.inspect(
        scope=project_scope.model_copy(update={"expected_versions": {f"shot:{shot.id}": 999}}),
        request=_CAPABILITIES,
    )
    # Inspection reads no shot, so the scope map stays one row and an expectation
    # for a row that was not read is not compared.
    assert inspected.observed_versions == observed
    # Diagnostics reads its request shot, so it adds that key at the call site.
    diagnosed = await _diagnostics(
        session, _diagnostic_scope(project_scope, "project", project.id), shot.id,
    )
    assert diagnosed.observed_versions == {**observed, f"shot:{shot.id}": shot.version}


@pytest.mark.parametrize("scope_type", ["shot", "scene"])
async def test_both_paths_reject_stale_scope_versions(
    session: AsyncSession, scope_type: str,
) -> None:
    port, project_scope, shot, _, _, _ = await _fixture(session)
    report = await port.inspect(scope=project_scope, request=_CAPABILITIES)
    request = _preview(shot, report)
    entity_id = shot.id if scope_type == "shot" else shot.scene_id
    stale = {f"{scope_type}:{entity_id}": 999}
    with pytest.raises(ConflictError) as model_error:
        await port.preview(
            scope=_model_scope(project_scope, scope_type, entity_id, stale), request=request,
        )
    assert model_error.value.details["code"] == "CONTEXT_STALE"
    with pytest.raises(ConflictError) as facts_error:
        await _diagnostics(
            session, _diagnostic_scope(project_scope, scope_type, entity_id, stale), shot.id,
        )
    assert facts_error.value.details["code"] == "CONTEXT_STALE"


async def test_both_paths_compare_the_request_shot_added_by_the_call_site(
    session: AsyncSession,
) -> None:
    port, project_scope, shot, _, project, _ = await _fixture(session)
    report = await port.inspect(scope=project_scope, request=_CAPABILITIES)
    request = _preview(shot, report)
    stale = {f"shot:{shot.id}": 999}
    with pytest.raises(ConflictError) as model_error:
        await port.preview(
            scope=project_scope.model_copy(update={"expected_versions": stale}), request=request,
        )
    assert model_error.value.details["code"] == "CONTEXT_STALE"
    with pytest.raises(ConflictError) as facts_error:
        await _diagnostics(
            session,
            _diagnostic_scope(project_scope, "project", project.id, stale),
            shot.id,
        )
    assert facts_error.value.details["code"] == "CONTEXT_STALE"


async def test_both_paths_keep_the_permission_denied_code(session: AsyncSession) -> None:
    port, project_scope, shot, _, project, _ = await _fixture(session)
    report = await port.inspect(scope=project_scope, request=_CAPABILITIES)
    request = _preview(shot, report)
    with pytest.raises(ValidationAppError) as model_project:
        await port.inspect(
            scope=_model_scope(project_scope, "story", uuid4()), request=_CAPABILITIES,
        )
    assert model_project.value.details["code"] == "ToolPermissionDenied"
    with pytest.raises(ValidationAppError) as facts_project:
        await _diagnostics(session, _diagnostic_scope(project_scope, "story", uuid4()), shot.id)
    assert facts_project.value.details["code"] == "ToolPermissionDenied"

    other = Shot(
        project_id=project.id,
        scene_id=shot.scene_id,
        shot_number=2,
        version=1,
        visual_description="Other shot",
        image_prompt="Other shot prompt",
    )
    session.add(other)
    await session.commit()
    with pytest.raises(ValidationAppError) as model_outside:
        await port.preview(scope=_model_scope(project_scope, "shot", other.id), request=request)
    assert model_outside.value.details["code"] == "ToolPermissionDenied"
    with pytest.raises(ValidationAppError) as facts_outside:
        await _diagnostics(session, _diagnostic_scope(project_scope, "shot", other.id), shot.id)
    assert facts_outside.value.details["code"] == "ToolPermissionDenied"
