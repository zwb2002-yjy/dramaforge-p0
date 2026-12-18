"""Existing film HTTP plan and decision routes, with two offline model connections."""

from uuid import UUID

import httpx
import pytest
from app.config import get_settings
from app.director.agent_sources import AgentSourceBasis
from app.director.business_flow_worker import _advance_complete_film
from app.director.complete_film_plan import STORY_FLOW_KEY, CompleteFilmPlanInput, film_media_key
from app.director.master_runs import MasterRunService
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.main import create_app
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.providers.availability_models import ProviderModelAvailability
from app.providers.model_profiles.service import ProductionModelProfileService
from app.shared.db import get_session
from app.shared.security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    issue_csrf_token,
    issue_session_token,
)
from app.storage.minio_store import InMemoryObjectStore
from app.workers.complete_film import execute_complete_film_step
from sqlalchemy import select
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
from tests.fixtures.project_media import select_project_media
from tests.unit.test_complete_film_image_references import (
    _film,
    _h3,
    _image,
    offline_approved_h3_contract,  # noqa: F401 - reused pytest fixture
    offline_byok,  # noqa: F401
)
from tests.unit.test_film_character_impact import _finish_video


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_approved_h3_contract")
@pytest.mark.parametrize("paused", [False, True], ids=["first-preview", "paused"])
async def test_exact_film_model_choice_needs_fresh_confirmation_and_never_replaces_prior_media(
    session, monkeypatch, paused,
):
    project, owner, thread = await seed_master_run_project(session, work_type="serial_comic")
    origin = await seed_master_run_turn(session, project, owner, thread)
    old, old_revision, _ = await _h3(session, project=project, actor=owner)
    alternative, new_revision, destination = await _h3(session, project=project, actor=owner)
    assert old.model_id == alternative.model_id and old.connection_id != alternative.connection_id
    assert old_revision.credential_revision_id != new_revision.credential_revision_id
    await select_project_media(session, project.id, old)
    _, still, reference = await _image(
        session, project=project, actor=owner, kind="scene", name="Riverside", order=0,
    )
    initial = _film(old, [reference]).episodes[0].model_dump(mode="json")
    episodes = [initial, {
        **initial, "episode_number": 2,
        "story_markdown": initial["story_markdown"].replace("# 第1集", "# 第2集"),
    }]
    film = CompleteFilmPlanInput.model_validate({"title": "Riverside", "episodes": episodes})
    production = FilmProduction(session)
    scope = MasterRunService(
        session, actor=owner, project=project,
        film_production=production, run_production=ProductionRunFacts(session),
    )
    run = await scope.create_for_origin_turn(turn_id=origin.id, goal="Make a two-episode film")
    old_plan, old_proposal = await scope.propose_complete_film(
        origin, film=film, source_basis=AgentSourceBasis(),
    )
    first_flow, second_flow = film_media_key(1, "motion"), film_media_key(2, "motion")
    calls = []

    async def stub(request):
        assert request.method == "POST" and request.url.path == "/v1/videos"
        calls.append(await request.aread())
        return httpx.Response(200, json={"id": "offline-job", "status": "queued"})

    monkeypatch.setattr(
        "app.providers.egress.guarded_provider_transport", lambda **_: httpx.MockTransport(stub),
    )
    store = InMemoryObjectStore()
    await store.put_bytes(object_key=still.object_key, data=b"Riverside", mime_type=still.mime_type)
    app = create_app(get_settings())

    async def fixture_session():
        yield session

    app.dependency_overrides[get_session] = fixture_session
    secret = get_settings().session_secret
    csrf = issue_csrf_token(secret=secret)
    root = f"/api/v1/projects/{project.id}/director"
    path = f"{root}/master-runs/{run.id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://director.fixture",
        headers={"X-Workspace-Id": str(project.workspace_id), CSRF_HEADER: csrf},
        cookies={
            SESSION_COOKIE: issue_session_token(user_id=owner.id, secret=secret), CSRF_COOKIE: csrf,
        },
    ) as client:
        async def accept(proposal_id, item_id, *, continuing=False):
            result = await client.post(f"{root}/proposals/{proposal_id}/apply", json={
                "decisions": [{"item_id": str(item_id), "decision": "accepted"}],
                "continue_after_apply": continuing,
            })
            assert result.status_code == 200, result.text
            return result

        async def flows_for(plan_id):
            return {row.flow_key: row for row in await scope._flows().list_for_run(run.id)
                    if row.plan_id == plan_id}

        async def advance(instance):
            await _advance_complete_film(
                session, actor=owner, project=project, service=scope._flows(), instance=instance,
                execute_step=execute_complete_film_step, film_production=production,
            )

        async def complete(instance):
            await advance(instance)
            receipt = (await scope._flows().complete_film_receipts(instance.id))["generate_media"]
            node = await session.get(NodeRun, UUID(receipt["node_run_id"]))
            assert node is not None
            await _finish_video(
                session, project=project, node=node, sources=(still,), store=store,
            )
            await advance(instance)
            return node

        earlier = original_media = original_bytes = None
        if paused:
            assert (await accept(old_proposal, old_plan.decision_ref)).json()["accepted"]
            flows = await flows_for(old_plan.id)
            await advance(flows[STORY_FLOW_KEY])
            await advance(flows[STORY_FLOW_KEY])
            other_node = await complete(flows[second_flow])
            earlier = await scope._flows().complete_film_receipts(flows[second_flow].id)
            artifact = await session.get(Artifact, other_node.result_artifact_id)
            assert artifact is not None
            original_media = (artifact.id, artifact.object_key, artifact.content_hash)
            original_bytes = await store.get_bytes(object_key=artifact.object_key)
            pause = await client.post(f"{path}/pause", json={"expected_revision": run.revision})
            assert pause.status_code == 200 and pause.json()["status"] == "paused", pause.text

        old_facts = old_plan.plan_data["generation_facts"]
        original_ops = len(calls)
        body = {
            "expected_run_revision": run.revision,
            "base": {
                "kind": "accepted" if paused else "pending",
                "plan_id": str(old_plan.id), "plan_revision": old_plan.revision,
                "plan_hash": old_plan.plan_hash, "run_revision": run.revision,
            },
            "model_choice": {
                "episode_number": 1, "generation_key": "motion",
                "requested_binding_id": str(alternative.id),
            },
        }
        bound = await session.scalar(select(ProviderModelAvailability).where(
            ProviderModelAvailability.connection_id == alternative.connection_id,
        ))
        assert bound is not None
        bound.effective_status = "not_visible"
        await session.flush()
        no_access = await client.post(f"{path}/plans/complete-film", json=body)
        assert no_access.status_code == 422 and "MODEL_VISIBILITY_NOT_VERIFIED" in no_access.text
        assert len(calls) == original_ops
        bound.effective_status = "visible"
        await session.commit()

        if paused:
            occupied = await client.post(f"{path}/plans/complete-film", json={
                **body, "model_choice": {**body["model_choice"], "episode_number": 2},
            })
            assert occupied.status_code == 409
            assert "FILM_MODEL_CHOICE_EXISTING_EXECUTION" in occupied.text
            recorded = await scope._flows().complete_film_steps(
                old_plan, instance_id=flows[second_flow].id,
            )
            previous = next(
                attempt for _, step, attempt in recorded if step.step_key == "generate_media"
            )
            assert previous is not None and previous.status == "succeeded"
            # Inject an unknown external result in an unrelated slot; never supersede it.
            previous.status, previous.unresolved_external = "unknown_submission", True
            await session.commit()
            unresolved = await client.post(f"{path}/plans/complete-film", json=body)
            assert unresolved.status_code == 409
            assert "FILM_MODEL_CHOICE_EXISTING_EXECUTION" in unresolved.text
            assert len(calls) == original_ops
            previous.status, previous.unresolved_external = "succeeded", False
            await session.commit()

        new = await client.post(f"{path}/plans/complete-film", json=body)
        assert new.status_code == 201, new.text
        candidate = new.json()
        assert candidate["decision_status"] == "pending"
        assert len(calls) == original_ops
        assert run.current_plan_id == (old_plan.id if paused else None)
        facts = candidate["complete_film"]["episodes"][0]["generation_facts"]["motion"]
        assert facts["binding_id"] == str(alternative.id)
        assert facts["connection_revision_id"] == str(new_revision.id)
        assert facts["credential_revision_id"] == str(new_revision.credential_revision_id)
        assert facts["egress"]["destination_revision_id"] == str(destination.id)
        assert facts["pinned_image_references"] == old_facts[first_flow]["pinned_image_references"]
        assert candidate["complete_film"]["max_provider_calls"] == 2
        other_facts = candidate["complete_film"]["episodes"][1]["generation_facts"]["motion"]
        assert other_facts["binding_id"] == str(old.id)

        stale = await client.post(f"{path}/plans/complete-film", json=body)
        assert stale.status_code == 409 and "MASTER_RUN_PLAN_STALE" in stale.text
        if not paused:
            assert not (await accept(old_proposal, old_plan.decision_ref)).json()["accepted"]
        bound = await session.get(ProviderModelAvailability, bound.id, populate_existing=True)
        assert bound is not None
        bound.effective_status = "not_visible"
        await session.commit()
        refused = await accept(
            candidate["proposal_id"], candidate["decision_ref"], continuing=paused,
        )
        assert not refused.json()["accepted"] and "MODEL_VISIBILITY_NOT_VERIFIED" in refused.text
        assert len(calls) == original_ops
        bound = await session.get(ProviderModelAvailability, bound.id, populate_existing=True)
        assert bound is not None
        bound.effective_status = "visible"
        await session.commit()
        result = await accept(
            candidate["proposal_id"], candidate["decision_ref"], continuing=paused,
        )
        assert result.json()["accepted"] == [candidate["decision_ref"]], result.text
        assert len(calls) == original_ops

        plan_id = UUID(candidate["id"])
        revised_flows = await flows_for(plan_id)
        await advance(revised_flows[STORY_FLOW_KEY])
        await advance(revised_flows[STORY_FLOW_KEY])
        node = await complete(revised_flows[first_flow])
        operation = await session.scalar(select(ProviderOperation).where(
            ProviderOperation.node_run_id == node.id,
        ))
        assert operation is not None and operation.model_binding_id == alternative.id
        assert operation.provider_connection_revision_id == new_revision.id
        assert operation.credential_revision_id == new_revision.credential_revision_id
        assert len(calls) == original_ops + 1
        if paused:
            plan = await scope.get_plan(run.id, plan_id)
            assert plan.plan_data["carried_receipts"][second_flow] == earlier
            assert original_media is not None
            artifact = await session.get(Artifact, original_media[0], populate_existing=True)
            assert artifact is not None
            assert (artifact.object_key, artifact.content_hash) == original_media[1:]
            assert await store.get_bytes(object_key=artifact.object_key) == original_bytes
        profile = await ProductionModelProfileService(session).get_project_profile(
            project_id=project.id,
        )
        assert profile is not None and profile.video_model_binding_id == old.id
