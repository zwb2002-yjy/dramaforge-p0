"""Actual authorized HTTP reads of the selected model's reference capacity."""

from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

from app.config import get_settings
from app.director.workflows.character_participation import (
    ScreenRole,
    ShotCharacterParticipation,
    ShotParticipationPlan,
    participation_director_state,
)
from app.events.models import OutboxEvent
from app.execution.models import NodeRun, ProviderOperation
from app.main import create_app
from app.providers.catalog_loader import hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.models import ProviderModelBinding
from app.shared.db import get_session
from app.shared.security import SESSION_COOKIE, issue_session_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.unit.model_infra_fixture import seed_model_infra
from tests.unit.test_scene_workspace_snapshot import _make_env, _seed


async def test_workflow_gets_use_the_exact_project_reference_capacity_without_writes():
    engine, session = await _make_env()
    try:
        owner, project, _, _, shot = await _seed(session)
        outsider, other_project, _, _, _ = await _seed(session)
        shot.director_state = participation_director_state(ShotParticipationPlan(
            participations=[
                ShotCharacterParticipation(
                    asset_id=uuid4(), asset_version_id=uuid4(), screen_role=role
                )
                for role in (ScreenRole.PRIMARY, ScreenRole.SECONDARY)
            ]
        ))
        before = deepcopy(shot.director_state)
        await session.commit()

        settings = get_settings()
        app = create_app(settings)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def get_test_session():
            async with sessions() as request_session:
                yield request_session

        app.dependency_overrides[get_session] = get_test_session
        shot_path = f"/api/v1/projects/{project.id}/shots/{shot.id}/production-workflow"
        overview_path = f"/api/v1/projects/{project.id}/production-workflow/overview"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(shot_path)).status_code == 401
            client.cookies.set(
                SESSION_COOKIE,
                issue_session_token(user_id=owner.id, secret=settings.session_secret),
            )
            client.headers["X-Workspace-Id"] = str(project.workspace_id)

            async def check(status: str, maximum: int | None) -> None:
                res = await client.get(shot_path)
                assert res.status_code == 200, res.text
                state = res.json()["production_workflow_state"]
                assessment = state["capability_assessment"]
                assert assessment["status"] == status
                assert assessment["max_subject_references"] == maximum
                assert assessment["required_subject_references"] == 2
                assert assessment["approximate_strategy_id"] is None

                res = await client.get(overview_path)
                assert res.status_code == 200, res.text
                overview = res.json()["overview"]
                assert overview["scenes"][0]["shots"] == [state]
                assert overview["unsupported_capability_shots"] == int(status == "UNSUPPORTED")

            await check("assessment_unavailable", None)
            await seed_model_infra(session, project=project, user=owner)
            profile = await session.scalar(
                select(ProductionModelProfile).where(
                    ProductionModelProfile.project_id == project.id
                )
            )
            assert profile is not None and profile.image_model_binding_id is not None
            binding = await session.get(ProviderModelBinding, profile.image_model_binding_id)
            assert binding is not None and binding.catalog_entry_id is not None
            entry = await session.get(ModelCatalogEntry, binding.catalog_entry_id)
            assert entry is not None

            for constraint, status, maximum in (
                ({}, "UNSUPPORTED", 0),
                ({"reference_image": {"max": 1}}, "UNSUPPORTED", 1),
                ({"reference_image": {"max": 2}}, "EXACT", 2),
                ({"reference_image": {"max": 0}}, "EXACT", 2**31 - 1),
            ):
                raw = deepcopy(entry.capability_manifest_json)
                operation = raw["operations"]["image.generate"]
                operation.pop("input_contracts", None)
                operation.pop("exclusive_groups", None)
                operation["reference_constraints"] = constraint
                entry.capability_manifest_json = raw
                entry.contract_manifest_hash = hash_manifest(raw)
                binding.capability_manifest_hash = entry.contract_manifest_hash
                await session.commit()
                await check(status, maximum)

            # The disabled exact project binding is unavailable, not another model.
            binding.enabled = False
            await session.commit()
            await check("assessment_unavailable", None)

            client.cookies.set(
                SESSION_COOKIE,
                issue_session_token(user_id=outsider.id, secret=settings.session_secret),
            )
            client.headers["X-Workspace-Id"] = str(other_project.workspace_id)
            for path in (shot_path, overview_path):
                assert (await client.get(path)).status_code == 404

        await session.refresh(shot)
        assert shot.director_state == before
        for table in (NodeRun, ProviderOperation, OutboxEvent):
            assert await session.scalar(select(func.count()).select_from(table)) == 0
    finally:
        await session.close()
        await engine.dispose()
