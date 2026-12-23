from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.api.deps import get_current_user
from app.config import get_settings
from app.execution.models import NodeRun, ProviderOperation
from app.main import create_app
from app.production.models import DirectorBoardState, ExperimentBranch, ShotReferenceBinding
from app.production.shot_reference_bindings import (
    BindingUpdate,
    ShotReferenceService,
)
from app.runtime.scheduler import NodeRunScheduler
from app.shared.db import get_session
from app.shared.errors import NotFoundError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from tests.unit.test_production_bounded_reads import add_run
from tests.unit.test_scene_workspace_snapshot import _make_env, _seed


@pytest.mark.asyncio
async def test_candidate_branch_history_retains_lineage_and_has_no_write_entry_points(monkeypatch):
    engine, session = await _make_env()
    try:
        user, project, _, _, shot = await _seed(session)
        other_user, other_project, _, _, other_shot = await _seed(session)
        branch_id = uuid4()
        env = engine, session, user, project, shot
        candidate = await add_run(env, "completed", 1, experiment_id=str(branch_id))
        unknown = await add_run(env, "failed", 2, experiment_id=str(branch_id))
        unknown.error_code = "PROVIDER_SUBMISSION_UNKNOWN"
        promotion = await add_run(env, "completed", 3, adopted_from_experiment_id=str(branch_id))
        downstream = await add_run(env, "running", 4)
        foreign = await add_run((engine, session, other_user, other_project, other_shot),
                                "completed", 1)
        timestamp = datetime(2026, 11, 20, tzinfo=UTC)
        branch = ExperimentBranch(
            id=branch_id, project_id=project.id, source_shot_id=shot.id, created_by=user.id,
            name="Original branch", idempotency_key="legacy-request", status="accepted",
            selected_model="archived/model", parameters={"target_node_key": "keyframe"},
            source_artifact_ids=[str(foreign.result_artifact_id)],
            created_at=timestamp, decided_at=timestamp, adopted_shot_ids=[str(shot.id)],
            comparison={"decision": "accepted", "adoption_scope": "current_node",
                        "promoted_run_id": str(promotion.id),
                        "promoted_artifact_id": str(promotion.result_artifact_id),
                        "downstream_run_ids": [str(downstream.id)]},
        )
        project_only = ExperimentBranch(
            project_id=project.id, created_by=user.id, name="Archived without Shot",
            idempotency_key="legacy-project", created_at=timestamp,
        )
        board = DirectorBoardState(
            project_id=project.id, shot_id=shot.id, updated_by=user.id, version=7,
            mode="rough_3d", camera={"framing": "wide"},
        )
        operation = ProviderOperation(
            node_run_id=unknown.id, operation_kind="video", actual_provider="archived",
            actual_model="video-old", request_fingerprint="a" * 64, status="unknown_submission",
        )
        session.add_all([branch, project_only, board, operation])
        await session.flush()
        reference = ShotReferenceBinding(
            project_id=project.id, shot_id=shot.id, experiment_branch_id=branch.id,
            artifact_id=candidate.result_artifact_id, resolution_mode="direct_artifact",
            purpose="generic_reference", created_by=user.id,
        )
        session.add(reference)
        await session.commit()

        async def forbidden(*_args, **_kwargs):
            raise AssertionError("A history or retired request cannot queue an execution")

        monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", forbidden)
        app = create_app(get_settings())

        async def get_test_session():
            yield session

        app.dependency_overrides[get_session] = get_test_session
        app.dependency_overrides[get_current_user] = lambda: user
        headers = {"X-Workspace-Id": str(project.workspace_id)}
        base = f"/api/v1/projects/{project.id}"
        history = base + "/production-history/candidate-branches"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers=headers) as client:
            scoped = await client.get(history, params={"shot_id": str(shot.id)})
            assert scoped.status_code == 200, scoped.text
            [item] = scoped.json()["items"]
            assert item["id"] == str(branch.id) and item["idempotency_key"] == "legacy-request"
            assert item["parameters"] == branch.parameters
            assert item["decided_at"] and item["comparison"]["decision"] == "accepted"
            assert item["candidate_artifact_ids"] == [str(candidate.result_artifact_id)]
            assert item["comparison"]["formal_artifacts"] == [
                {"artifact_id": str(foreign.result_artifact_id), "missing": True},
            ]
            assert item["promoted_run_id"] == str(promotion.id)
            assert item["promoted_artifact_id"] == str(promotion.result_artifact_id)
            assert item["downstream_run_ids"] == [str(downstream.id)]
            runs = {run["id"]: run for run in item["runs"]}
            assert set(runs) == {str(row.id) for row in (candidate, unknown, promotion, downstream)}
            assert runs[str(unknown.id)]["provider_operations"] == [
                {"id": str(operation.id), "status": "unknown_submission",
                 "provider_request_id": None},
            ]
            assert (await client.get(history, params={"shot_id": str(other_shot.id)})).json() == {
                "items": [], "next_cursor": None,
            }
            page_1 = (await client.get(history, params={"limit": 1})).json()
            page_2 = (await client.get(history, params={"limit": 1,
                                                      "cursor": page_1["next_cursor"]})).json()
            ids = [row["id"] for page in (page_1, page_2) for row in page["items"]]
            assert len(ids) == 2 and set(ids) == {str(branch.id), str(project_only.id)}
            assert page_2["next_cursor"] is None

            experiments = base + "/experiments"
            director_board = f"{base}/shots/{shot.id}/director-board"
            for method, url in (
                ("GET", experiments), ("POST", experiments),
                ("POST", f"{experiments}/{branch.id}/start"),
                ("POST", f"{experiments}/{branch.id}/decision"),
                ("GET", director_board), ("PUT", director_board),
            ):
                assert (await client.request(method, url)).status_code == 404
            assert all("/experiments" not in path and "/director-board" not in path
                       for path in app.openapi()["paths"])
            assert (await client.get(f"{base}/shots/{shot.id}/references")).json() == []

        references = ShotReferenceService(session)
        with pytest.raises(NotFoundError):
            await references.update_binding(
                project_id=project.id, binding_id=reference.id, actor=user,
                body=BindingUpdate(expected_version=reference.version, label="rewrite"),
            )
        with pytest.raises(NotFoundError):
            await references.delete_binding(
                project_id=project.id, binding_id=reference.id, actor=user,
            )
        assert await session.scalar(select(func.count()).select_from(ExperimentBranch)) == 2
        assert await session.scalar(select(func.count()).select_from(NodeRun)) == 5
        assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 1
        await session.refresh(board)
        await session.refresh(branch)
        await session.refresh(reference)
        assert board.version == 7 and board.camera == {"framing": "wide"}
        assert branch.status == "accepted" and reference.experiment_branch_id == branch.id
    finally:
        await session.close()
        await engine.dispose()
