"""Read tools enforce authorization, scope, versions and bounded safe output."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.agent_read_service import AgentReadService
from app.assets.models import Asset, Episode, Scene, Shot
from app.contracts.production_facts import DiagnosticScope
from app.director.agent_facts import has_execution_artifact_receipt
from app.director.agent_proposals import (
    DeliveryPlanProposalInput,
    ShotPromptProposalInput,
    ShotPromptReadEvidence,
    create_agent_shot_proposal,
)
from app.director.agent_tools import (
    ToolContext,
    ToolExecutor,
    ToolRegistry,
    _compact_input_schema,
    _Definition,
    openai_tools_from_specs,
)
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import (
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.creative_capabilities.agent_skills import build_agent_skill_context
from app.director.film_revision import FilmRevisionBase
from app.director.master_run_models import DirectorMasterRun
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.execution.models import Artifact, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.production.shot_reference_bindings import BindingCreate, ShotReferenceService
from app.shared.base import Base
from app.shared.errors import ConflictError, ForbiddenError, UnauthorizedError, ValidationAppError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@dataclass
class World:
    executor: ToolExecutor
    factory: async_sessionmaker[AsyncSession]
    context: ToolContext
    scene_id: UUID
    shot_ids: list[UUID]
    asset_id: UUID
    other_project_id: UUID
    other_shot_id: UUID
    statements: list[str]


@pytest.fixture
async def world() -> AsyncIterator[World]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        actor = User(
            email="agent@example.com",
            display_name="Agent",
            password_hash="private-secret",
        )
        session.add(actor)
        await session.flush()
        workspace = Workspace(name="Owned", owner_user_id=actor.id)
        session.add(workspace)
        await session.flush()
        projects = [
            Project(workspace_id=workspace.id, name=name, aspect_ratio="16:9", budget_limit=0)
            for name in ("Culture", "Other")
        ]
        session.add_all(projects)
        await session.flush()
        episodes = [Episode(project_id=project.id, episode_number=1) for project in projects]
        session.add_all(episodes)
        await session.flush()
        scenes = [
            Scene(
                episode_id=episode.id, scene_number=1, location_name="Old bridge", time_of_day="day"
            )
            for episode in episodes
        ]
        session.add_all(scenes)
        await session.flush()
        shots = [
            Shot(
                project_id=projects[0].id,
                scene_id=scenes[0].id,
                shot_number=index,
                sort_order=index,
                visual_description=f"Bridge {index}",
                image_prompt="Documented stone bridge, no invented ornament.",
                video_prompt="Slow pan along the bridge.",
            )
            for index in (1, 2)
        ]
        other = Shot(
            project_id=projects[1].id,
            scene_id=scenes[1].id,
            shot_number=1,
            visual_description="Private other shot",
        )
        asset = Asset(
            project_id=projects[0].id,
            kind="character",
            name="Guide",
            description="Blue coat",
        )
        session.add_all([*shots, other, asset])
        await session.commit()
        context = ToolContext(
            actor_id=actor.id,
            workspace_id=workspace.id,
            project_id=projects[0].id,
            turn_id=uuid4(),
            thread_id=uuid4(),
            scope_type="project",
            scope_entity_id=projects[0].id,
        )
        statements: list[str] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def record_statement(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        yield World(
            ToolExecutor(factory),
            factory,
            context,
            scenes[0].id,
            [shot.id for shot in shots],
            asset.id,
            projects[1].id,
            other.id,
            statements,
        )
    await engine.dispose()


async def test_reads_real_services_and_preserves_domain_rows(world: World) -> None:
    queries = [
        ("project_get", {}),
        ("scenes_list", {}),
        ("scene_get", {"scene_id": str(world.scene_id)}),
        ("shots_list", {"scene_id": str(world.scene_id)}),
        ("shot_get", {"shot_id": str(world.shot_ids[0])}),
        ("assets_list", {}),
        ("asset_get", {"asset_id": str(world.asset_id)}),
    ]
    for index, (name, arguments) in enumerate(queries):
        result = await world.executor.execute(
            name=name, arguments=arguments, call_id=f"call-{index}", context=world.context
        )
        assert result.ok, result.error
        assert result.call_id == f"call-{index}"
        assert len(result.result_hash) == 64
        assert result.observed_versions[f"project:{world.context.project_id}"] == 1
        assert "private-secret" not in result.model_dump_json()
        if name == "shot_get":
            assert result.data and result.data["image_prompt"] == (
                "Documented stone bridge, no invented ornament."
            )
            assert result.data["video_prompt"] == "Slow pan along the bridge."
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in world.statements
    )


async def test_shot_get_reads_saved_tail_only_through_scoped_production_port(world: World) -> None:
    async with world.factory() as session:
        actor = await session.get(User, world.context.actor_id)
        assert actor is not None
        artifact = Artifact(
            project_id=world.context.project_id, artifact_type="image", storage_state="available",
            object_key="test-tail.png", content_hash="c" * 64, mime_type="image/png", byte_size=1,
        )
        session.add(artifact)
        await session.flush()
        binding = await ShotReferenceService(session).create_binding(
            project_id=world.context.project_id, shot_id=world.shot_ids[0], actor=actor,
            body=BindingCreate(
                purpose="last_frame", stage="video", resolution_mode="direct_artifact",
                artifact_id=artifact.id,
            ),
        )
        await session.commit()
    world.statements.clear()
    scope = world.context.model_copy(update={
        "scope_type": "shot", "scope_entity_id": world.shot_ids[0],
    })
    arguments = {"shot_id": str(world.shot_ids[0])}
    no_port = await world.executor.execute(
        name="shot_get", arguments=arguments, call_id="without-port", context=scope,
    )
    assert no_port.ok and no_port.data is not None and "saved_last_frame" not in no_port.data
    executor = ToolExecutor(world.factory, run_production_factory=ProductionRunFacts)
    read = await executor.execute(
        name="shot_get", arguments=arguments, call_id="saved-tail", context=scope,
    )
    assert read.ok and read.data is not None, read.error
    assert read.data["saved_last_frame"] == {
        "binding_id": str(binding.id), "binding_version": binding.version,
    }
    rejected = await executor.execute(
        name="shot_get", arguments={"shot_id": str(world.shot_ids[1])},
        call_id="sibling-tail", context=scope,
    )
    assert rejected.error and rejected.error.code == "ToolPermissionDenied"
    assert rejected.data is None
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in world.statements
    )


async def test_shot_get_includes_bounded_production_receipts_before_media_absence_claims(
    world: World,
) -> None:
    from app.contracts.production_facts import ExecutionDiagnostic, ExecutionDiagnosticsRead

    artifact_id, node_run_id = uuid4(), uuid4()
    scopes = []

    class ExistingProduction(ProductionRunFacts):
        async def diagnostics(self, *, scope, request):
            scopes.append((scope, request))
            return ExecutionDiagnosticsRead(
                shot_id=request.shot_id,
                items=[ExecutionDiagnostic(
                    node_run_id=node_run_id, node_key="keyframe", status="completed",
                    created_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                    result_artifact_id=artifact_id, operation_id=None, operation_attempt=None,
                    operation_status=None, operation_outcome_unknown=False,
                    error_code=None, error_category=None, model=None, review=None,
                )],
                next_before_run_id=uuid4(),
                observed_versions={f"shot:{request.shot_id}": 1},
            )

    executor = ToolExecutor(world.factory, run_production_factory=ExistingProduction)
    context = world.context.model_copy(update={
        "scope_type": "shot", "scope_entity_id": world.shot_ids[0],
    })
    world.statements.clear()
    read = await executor.execute(
        name="shot_get", arguments={"shot_id": str(world.shot_ids[0])},
        call_id="existing-candidate", context=context,
    )
    assert read.ok and read.data is not None, read.error
    assert read.data["status"] == "draft"
    execution = read.data["execution"]
    assert execution["items"][0]["result_artifact_id"] == str(artifact_id)
    assert execution["items"][0]["node_run_id"] == str(node_run_id)
    assert execution["next_before_run_id"] is not None
    assert len(scopes) == 1
    scope, request = scopes[0]
    assert request.limit == 3 and request.shot_id == world.shot_ids[0]
    assert scope.actor_id == context.actor_id and scope.workspace_id == context.workspace_id
    assert scope.project_id == context.project_id
    assert scope.scope_entity_id == context.scope_entity_id
    assert read.observed_versions[f"shot:{world.shot_ids[0]}"] == 1
    denied = await executor.execute(
        name="shot_get", arguments={"shot_id": str(world.shot_ids[1])},
        call_id="other-shot", context=context,
    )
    assert denied.error and denied.error.code == "ToolPermissionDenied"
    assert len(scopes) == 1
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for sql in world.statements
    )

async def test_model_can_correct_invalid_argument_then_page(world: World) -> None:
    invalid = await world.executor.execute(
        name="shots_list",
        arguments={"scene_id": str(world.scene_id), "execute": True},
        call_id="bad",
        context=world.context,
    )
    assert invalid.error and invalid.error.code == "ToolInputInvalid"
    assert invalid.call_id == "bad" and invalid.error.recoverable
    assert world.statements == []
    first = await world.executor.execute(
        name="shots_list",
        arguments={"scene_id": str(world.scene_id), "limit": 1},
        call_id="fixed",
        context=world.context,
    )
    assert first.data and first.data["next_offset"] == 1
    second = await world.executor.execute(
        name="shots_list",
        arguments={"scene_id": str(world.scene_id), "limit": 1, "offset": 1},
        call_id="page-2",
        context=world.context,
    )
    assert second.data and second.data["next_offset"] is None
    assert first.data["items"] != second.data["items"]


@pytest.mark.parametrize("replacement", ["actor_id", "workspace_id"])
async def test_actor_and_selected_workspace_rechecked(world: World, replacement: str) -> None:
    context = world.context.model_copy(update={replacement: uuid4()})
    result = await world.executor.execute(
        name="project_get", arguments={}, call_id="scope", context=context
    )
    assert not result.ok and result.data is None


async def test_foreign_project_and_narrow_shot_scope_do_not_disclose(world: World) -> None:
    result = await world.executor.execute(
        name="shot_get",
        arguments={"shot_id": str(world.other_shot_id)},
        call_id="foreign",
        context=world.context,
    )
    assert not result.ok and "Private other shot" not in result.model_dump_json()
    scope = world.context.model_copy(
        update={
            "scope_type": "shot",
            "scope_entity_id": world.shot_ids[0],
        }
    )
    result = await world.executor.execute(
        name="shot_get",
        arguments={"shot_id": str(world.shot_ids[1])},
        call_id="sibling",
        context=scope,
    )
    assert result.error and result.error.code == "ToolPermissionDenied"
    assert not result.error.recoverable and result.error.retry_class == "none"
    assert "shots_list" not in {spec.name for spec in ToolRegistry().specs(scope)}


@pytest.mark.parametrize("error_type", [ForbiddenError, UnauthorizedError])
async def test_permission_errors_are_not_parameter_corrections(world, monkeypatch, error_type):
    async def denied(self):
        raise error_type("private policy detail")

    monkeypatch.setattr(AgentReadService, "project", denied)
    result = await world.executor.execute(
        name="project_get", arguments={}, call_id="denied", context=world.context
    )
    assert not result.ok and result.data is None
    assert result.error.code == "ToolPermissionDenied"
    assert not result.error.recoverable and result.error.retry_class == "none"
    assert "private policy detail" not in result.model_dump_json()


async def test_changed_observed_version_requires_refresh(world: World) -> None:
    scope = world.context.model_copy(
        update={
            "expected_versions": {f"shot:{world.shot_ids[0]}": 2},
        }
    )
    result = await world.executor.execute(
        name="shot_get",
        arguments={"shot_id": str(world.shot_ids[0])},
        call_id="stale",
        context=scope,
    )
    assert result.error and result.error.code == "ContextStale"
    assert result.observed_versions[f"shot:{world.shot_ids[0]}"] == 1
    assert result.data is None and not result.error.recoverable


async def test_safe_exception_and_timeout(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(self):
        raise RuntimeError("postgresql://secret-password@host")

    monkeypatch.setattr(AgentReadService, "project", broken)
    result = await world.executor.execute(
        name="project_get", arguments={}, call_id="safe", context=world.context
    )
    assert result.error and result.error.code == "ToolExecutionFailed"
    assert "secret-password" not in result.model_dump_json()

    async def delayed(self):
        await asyncio.sleep(1)

    monkeypatch.setattr(AgentReadService, "project", delayed)
    scope = world.context.model_copy(
        update={
            "deadline": datetime.now(UTC) + timedelta(milliseconds=5),
        }
    )
    result = await world.executor.execute(
        name="project_get",
        arguments={},
        call_id="slow",
        context=scope,
    )
    assert result.error and result.error.code == "ToolTimeout"


async def test_large_result_is_not_silently_truncated(world: World) -> None:
    async with world.factory() as session:
        shot = await session.scalar(select(Shot).where(Shot.id == world.shot_ids[0]))
        assert shot
        shot.visual_description = "桥" * 12000
        await session.commit()
    result = await world.executor.execute(
        name="shot_get",
        arguments={"shot_id": str(world.shot_ids[0])},
        call_id="large",
        context=world.context,
    )
    assert result.truncated and not result.ok and result.data is None
    assert result.error and result.error.code == "ToolResultTooLarge"
    assert len(result.model_dump_json().encode()) < 32768


async def test_registry_specs_are_detached_and_deny_execution(world: World) -> None:
    registry = ToolRegistry()
    fingerprint = registry.fingerprint(world.context)
    spec = registry.specs()[0]
    spec.input_schema["properties"] = {"stolen": True}
    assert registry.fingerprint(world.context) == fingerprint
    assert registry.resolve("video_generate", world.context) is None
    assert all(tool["type"] == "function" for tool in registry.openai_tools())


def test_compact_input_schema_preserves_title_fields_literals_and_validation():
    class TitledInput(BaseModel):
        model_config = ConfigDict(extra="forbid")

        title: str = Field(min_length=1, max_length=100, description="The work's title")
        base: FilmRevisionBase
        kind: Literal["title", "story"] = "title"
        optional: str | None = Field(default=None, min_length=2)
        metadata: dict[str, str] = Field(default={"title": "literal default"})

    original = TitledInput.model_json_schema()
    spec = _Definition("titled_input", "Read the supplied title", TitledInput, TitledInput).spec()
    compact = spec.input_schema
    assert compact["properties"]["title"] == {
        "type": "string", "minLength": 1, "maxLength": 100, "description": "The work's title",
    }
    assert compact["required"] == original["required"] == ["title", "base"]
    assert compact["additionalProperties"] is False
    assert compact["properties"]["kind"]["enum"] == ["title", "story"]
    assert compact["properties"]["kind"]["default"] == "title"
    assert compact["properties"]["optional"] == {"type": ["string", "null"], "minLength": 2}
    assert compact["properties"]["metadata"]["default"] == {"title": "literal default"}
    assert compact["properties"]["base"]["$ref"] == "#/$defs/FilmRevisionBase"
    base = compact["$defs"]["FilmRevisionBase"]
    assert base["required"] == original["$defs"]["FilmRevisionBase"]["required"]
    assert base["properties"]["plan_id"]["format"] == "uuid"
    assert base["properties"]["plan_hash"]["pattern"] == "^[0-9a-f]{64}$"
    assert spec.output_schema == original and TitledInput.model_json_schema() == original
    valid = {
        "title": "Bridge", "base": {"kind": "accepted", "plan_id": str(uuid4()),
                                    "plan_revision": 1, "plan_hash": "a" * 64, "run_revision": 2},
    }
    assert TitledInput.model_validate(valid).title == "Bridge"
    for changes in ({"title": ""}, {"kind": "unknown"}, {"execute": True}):
        with pytest.raises(ValidationError):
            TitledInput.model_validate({**valid, **changes})

    literal = {"title": "literal", "properties": {"title": {"title": "also literal"}}}
    schema = {
        "title": "Annotation", "$defs": {"title": {"title": "Annotation", "type": "string"}},
        "properties": {"title": {"$ref": "#/$defs/title"}}, "required": ["title"],
        "default": literal, "enum": [literal], "const": literal, "examples": [literal],
        "discriminator": {"propertyName": "title", "mapping": {"title": "#/$defs/title"}},
        "oneOf": [{"required": ["title"], "not": {"title": "Annotation", "type": "null"}}],
    }
    before = deepcopy(schema)
    cleaned = _compact_input_schema(schema)
    assert schema == before and _compact_input_schema(cleaned) == cleaned
    for key in ("default", "enum", "const", "examples", "discriminator", "properties", "required"):
        assert cleaned[key] == before[key]
    assert cleaned["$defs"]["title"] == {"type": "string"}
    assert cleaned["oneOf"] == [{"required": ["title"], "not": {"type": "null"}}]


async def test_revision_tools_freeze_and_send_the_same_compact_contract(world: World):
    registry = ToolRegistry(include_model_tools=True)
    context = world.context.model_copy(update={"goal_planning": True, "goal_revision": True})
    snapshot = [spec.model_dump(mode="json") for spec in registry.specs(context)]
    frozen = registry.frozen_specs(context, snapshot)
    wire = openai_tools_from_specs(frozen)
    assert {tool["function"]["name"] for tool in wire} == {spec.name for spec in frozen}
    assert {"goal_film_plan_get", "shot_execution_diagnostics", "project_film_plan_section_get",
            "project_delivery_plan_propose", "model_capabilities"} <= {spec.name for spec in frozen}
    for spec, tool in zip(frozen, wire, strict=True):
        assert tool["function"]["parameters"] == spec.input_schema
        assert "title" not in spec.input_schema
    plan = next(spec for spec in frozen if spec.name == "project_delivery_plan_propose")
    original = DeliveryPlanProposalInput.model_json_schema()
    assert plan.input_schema["oneOf"] == original["oneOf"]
    for name in ("CompleteFilmPlanInput", "CompleteFilmEpisodeInput", "EpisodeStoryText"):
        schema = plan.input_schema["$defs"][name]
        assert schema["required"] == original["$defs"][name]["required"]
        assert "title" in schema["properties"]
    snapshot[0]["input_schema"]["title"] = "A different frozen schema"
    with pytest.raises(ValueError, match="no longer matches"):
        registry.frozen_specs(context, snapshot)


async def test_material_continuations_stay_inside_the_frozen_goal_grant(world: World):
    tool = "film_materials_list"
    registry = world.executor.registry
    context = world.context.model_copy(update={"goal_planning": True})
    spec = next(item for item in registry.specs(context) if item.name == tool)
    properties = spec.input_schema["properties"]
    assert set(properties) == {"cursor", "limit", "outfits_for_asset_id"}
    assert properties["outfits_for_asset_id"] == {"format": "uuid", "type": ["string", "null"]}
    assert spec.input_schema["additionalProperties"] is False
    assert spec.risk == "READ" and spec.side_effect == "none"
    assert registry.frozen_specs(context, [spec.model_dump(mode="json")]) == (spec,)
    obsolete_snapshot = spec.model_dump(mode="json")
    obsolete_snapshot["input_schema"]["properties"].pop("outfits_for_asset_id")
    with pytest.raises(ValueError, match="no longer matches"):
        registry.frozen_specs(context, [obsolete_snapshot])
    for scope in (world.context, context.model_copy(update={"scope_type": "story"})):
        assert registry.resolve(tool, scope) is None
        with pytest.raises(ValueError, match="frozen|Frozen"):
            registry.frozen_specs(scope, [spec.model_dump(mode="json")])
    for args in (
        {"offset": 1}, {"limit": True}, {"limit": 51}, {"cursor": "broken"},
        {"outfits_for_asset_id": "not-a-uuid"}, {"outfits_for_asset_id": [str(uuid4())]},
    ):
        result = await world.executor.execute(
            name=tool, context=context, call_id="invalid", arguments=args,
        )
        assert result.error and result.error.code == "ToolInputInvalid" and result.data is None


async def test_frozen_scope_does_not_expand_when_registry_has_extra_tools(world: World) -> None:
    registry = ToolRegistry(include_model_tools=True)
    base = next(spec for spec in registry.specs(world.context) if spec.name == "project_get")
    snapshot = [base.model_dump(mode="json")]
    assert registry.frozen_specs(world.context, snapshot) == (base,)
    assert len(openai_tools_from_specs(registry.frozen_specs(world.context, snapshot))) == 1
    snapshot[0]["version"] = "replaced"
    with pytest.raises(ValueError, match="no longer matches"):
        registry.frozen_specs(world.context, snapshot)


async def test_tool_result_budgets_are_frozen_per_read_type(world: World) -> None:
    registry = ToolRegistry()
    context = world.context.model_copy(update={"typed_result_limits": True})
    specs = {spec.name: spec for spec in registry.specs(context)}
    assert specs["project_get"].max_result_bytes == 8192
    assert specs["history_search"].max_result_bytes == 16384
    assert specs["director_history_read"].max_result_bytes == 16384
    assert specs["knowledge_search"].max_result_bytes == 24576
    assert specs["knowledge_search"].timeout_ms == 15000
    snapshot = [spec.model_dump(mode="json") for spec in specs.values()]
    assert registry.frozen_specs(context, snapshot) == tuple(specs.values())
    legacy = {spec.name: spec for spec in registry.specs(world.context)}
    assert legacy["project_get"].max_result_bytes == 24576
    assert legacy["knowledge_search"].timeout_ms == 5000


async def test_selected_skill_requires_context_and_cannot_grant_tools(world: World) -> None:
    skill_id = "short-drama-hook-v1"
    snapshot = build_agent_skill_context(
        selected_skill_ids=[skill_id],
        available_context=["target_audience"],
    )
    executor = ToolExecutor(
        world.factory, skill_snapshot=snapshot, allowed_tools=frozenset({"shot_get"})
    )
    result = await executor.execute(
        name="creative_skill_prepare",
        arguments={"skill_id": skill_id},
        call_id="prepare",
        context=world.context,
    )
    assert result.ok and result.data is not None
    assert result.data["readiness"] == "missing_context"
    assert "core_conflict" in result.data["missing_context"]
    assert result.data["contract"] == {}
    assert result.data["allowed_tools"] == ["shot_get"]
    denied = await executor.execute(
        name="creative_skill_prepare",
        arguments={"skill_id": "suspense-reversal-v1"},
        call_id="denied-skill",
        context=world.context,
    )
    assert denied.error and denied.error.code == "ToolPermissionDenied"


async def test_goal_execution_reads_original_scoped_receipts_without_side_effects(world: World):
    run_id, current_plan_id, original_plan_id, export_id, artifact_id = (uuid4() for _ in range(5))
    review_run_id = uuid4()
    review_target = {
        "shot_id": str(world.shot_ids[0]), "artifact_id": str(artifact_id), "stage": "video",
        "review_node_run_id": str(review_run_id), "reason": "MACHINE_EVIDENCE_REQUIRES_HUMAN",
    }
    ctx = world.context
    now = datetime.now(UTC)
    async with world.factory() as session:
        await _thread(world, session)
        session.add(DirectorMasterRun(
            id=run_id, project_id=ctx.project_id, workspace_id=ctx.workspace_id,
            actor_id=ctx.actor_id, source_thread_id=ctx.thread_id, origin_turn_id=ctx.turn_id,
            goal="Deliver a film", current_plan_id=current_plan_id,
            status="waiting", wait_reason="production_pending",
        ))
        for number, plan_id, action, status, receipt in [
            (1, original_plan_id, "complete_film.deliver", "succeeded", {
                "export_id": str(export_id), "artifact_id": str(artifact_id),
                "private_path": "/private/film.mp4",
            }),
            (2, current_plan_id, "complete_film.adopt_media", "waiting_user", {
                "code": "COMPLETE_FILM_AWAITING_TECHNICAL_REVIEW",
                "review_target": {**review_target, "object_key": "/private/candidate"},
            }),
        ]:
            session.add(DirectorBusinessFlowStepAttempt(
                project_id=ctx.project_id, supervisor_run_id=run_id, plan_id=plan_id,
                plan_revision=number, scope_type="project", scope_entity_id=ctx.project_id,
                step_id=uuid4(), instance_id=uuid4(), attempt_no=1, input_hash="a" * 64,
                payload_hash="b" * 64, input_snapshot={"episode_number": number},
                action_kind="apply", action_key=action, command_key=f"goal-execution-{number}",
                status=status, receipt_ref=receipt, updated_at=now + timedelta(seconds=number),
            ))
        await session.commit()

    async def observe(context: ToolContext = ctx, **arguments: object):
        return await world.executor.execute(
            name="goal_execution_get", arguments={"master_run_id": str(run_id), **arguments},
            call_id="goal-execution", context=context,
        )

    world.statements.clear()
    first = await observe(limit=1)
    assert first.ok and first.data is not None
    assert first.data["current_plan_id"] == str(current_plan_id)
    waiting = first.data["items"][0]
    assert waiting["plan_id"] == str(current_plan_id)
    assert waiting["receipt_code"] == "COMPLETE_FILM_AWAITING_TECHNICAL_REVIEW"
    assert waiting["review_target"] == review_target
    assert first.data["next_offset"] == 1
    original = await observe(limit=1, offset=1)
    assert original.ok and original.data is not None
    assert original.data["next_offset"] is None
    item = original.data["items"][0]
    assert item["plan_id"] == str(original_plan_id) and item["episode_number"] == 1
    assert item["receipt"] == {"export_id": str(export_id), "artifact_id": str(artifact_id)}
    delivery = await observe(delivery_only=True)
    assert delivery.data is not None and delivery.data["items"] == [item]
    assert not any(
        sql.lstrip().startswith(("UPDATE", "INSERT", "DELETE")) for sql in world.statements
    )
    async with world.factory() as session:
        assert await has_execution_artifact_receipt(
            session, project_id=ctx.project_id, actor_id=ctx.actor_id, thread_id=ctx.thread_id,
        )
        assert not await has_execution_artifact_receipt(
            session, project_id=ctx.project_id, actor_id=ctx.actor_id, thread_id=uuid4(),
        )
    inaccessible = await observe(ctx.model_copy(update={"thread_id": uuid4()}))
    assert not inaccessible.ok and inaccessible.data is None
    too_large = await observe(limit=11)
    assert too_large.error is not None and too_large.error.code == "ToolInputInvalid"


async def test_goal_execution_prioritizes_current_unknown(world: World):
    ctx = world.context
    run_id, head, old, latest_id, prior_id, stale_plan_id, node_id = (uuid4() for _ in range(7))
    now = datetime.now(UTC)
    async with world.factory() as session:
        await _thread(world, session)
        session.add(DirectorMasterRun(
            id=run_id, project_id=ctx.project_id, workspace_id=ctx.workspace_id,
            actor_id=ctx.actor_id, source_thread_id=ctx.thread_id, origin_turn_id=ctx.turn_id,
            goal="Review the current plan", current_plan_id=head,
            status="paused", desired_state="pause", wait_reason="user_pause", control_epoch=2,
        ))
        for plan_id, revision, status, reason in (
            (head, 2, "waiting_execution", "unknown_submission"),
            (old, 1, "waiting_user", "PROVIDER_MEDIA_DOWNLOAD_FAILED"),
        ):
            step = DirectorBusinessFlowStep(
                id=uuid4(), instance_id=uuid4(), supervisor_run_id=run_id,
                plan_id=plan_id, plan_revision=revision, project_id=ctx.project_id,
                scope_type="project", scope_entity_id=ctx.project_id,
                step_key="adopt_media", status=status, wait_reason=reason,
            )
            session.add(step)
            if plan_id == head:
                kinds = [
                    (prior_id, "failed", {"code": "PRIOR_FAILURE"}, 4),
                    (latest_id, "unknown_submission", {
                        "code": "PROVIDER_SUBMISSION_UNKNOWN", "node_run_id": str(node_id),
                        "retryable": True, "untrusted_secret": "never project this",
                    }, 1),
                ]
            else:
                kinds = [(stale_plan_id, "waiting_user", {
                    "code": "PROVIDER_MEDIA_DOWNLOAD_FAILED",
                    "download_recovery": {"node_run_id": str(uuid4()), "private_link": "hidden"},
                }, 9)]
            for attempt_no, (attempt_id, attempt_status, receipt, elapsed) in enumerate(kinds, 1):
                session.add(DirectorBusinessFlowStepAttempt(
                    id=attempt_id, project_id=ctx.project_id, supervisor_run_id=run_id,
                    plan_id=plan_id, plan_revision=revision, scope_type="project",
                    scope_entity_id=ctx.project_id, step_id=step.id, instance_id=step.instance_id,
                    attempt_no=attempt_no, input_hash="a" * 64, payload_hash="b" * 64,
                    input_snapshot={"episode_number": 2, "generation_key": "closing-video"},
                    action_kind="apply", action_key="complete_film.adopt_media",
                    command_key=f"outcome-test:{attempt_id}", status=attempt_status,
                    unresolved_external=attempt_status == "unknown_submission", receipt_ref=receipt,
                    updated_at=now + timedelta(seconds=elapsed),
                ))
        await session.commit()

    world.statements.clear()
    row = await world.executor.execute(
        name="goal_execution_get", arguments={"master_run_id": str(run_id), "limit": 3},
        call_id="outcome", context=ctx,
    )
    assert row.ok and row.data is not None
    current, historical, superseded = row.data["items"]
    assert current["attempt_id"] == str(latest_id) and current["current_plan"]
    assert current["episode_number"] == 2 and current["generation_key"] == "closing-video"
    assert current["current_blocker"] == {
        "step_key": "adopt_media", "status": "waiting_execution",
        "wait_reason": "unknown_submission", "code": "PROVIDER_SUBMISSION_UNKNOWN",
        "next_step": "check_original_submission_do_not_resubmit",
        "original_node_run_id": str(node_id),
    }
    assert historical["attempt_id"] == str(stale_plan_id) and not historical["current_plan"]
    assert superseded["attempt_id"] == str(prior_id) and superseded["current_plan"]
    assert all("current_blocker" not in item for item in (historical, superseded))
    assert "untrusted_secret" not in str(row.data) and "private_link" not in str(row.data)
    assert not any(
        sql.lstrip().startswith(("UPDATE", "INSERT", "DELETE")) for sql in world.statements
    )


async def test_execution_diagnostics_reuse_production_port_and_enforce_scope(world: World):
    async def read(session, context, request):
        return await ProductionRunFacts(session).diagnostics(
            scope=DiagnosticScope(
                actor_id=context.actor_id, workspace_id=context.workspace_id,
                project_id=context.project_id, scope_type=context.scope_type,
                scope_entity_id=context.scope_entity_id,
                expected_versions=context.expected_versions,
            ),
            request=request,
        )

    executor = ToolExecutor(world.factory, execution_diagnostics_reader=read)

    async def query(context=world.context, **arguments):
        return await executor.execute(
            name="shot_execution_diagnostics", call_id="diagnostic", context=context,
            arguments={"shot_id": str(world.shot_ids[0]), **arguments},
        )

    world.statements.clear()
    observed = await query()
    assert observed.ok and observed.data and observed.data["items"] == []
    assert f"shot:{world.shot_ids[0]}" in observed.observed_versions
    assert not any(
        sql.lstrip().startswith(("INSERT", "UPDATE", "DELETE")) for sql in world.statements
    )
    contexts = [
        world.context.model_copy(update={
            "scope_type": "shot", "scope_entity_id": world.shot_ids[1],
        }),
        world.context.model_copy(update={"actor_id": uuid4()}),
        world.context.model_copy(update={"workspace_id": uuid4()}),
    ]
    for context in contexts:
        denied = await query(context)
        assert not denied.ok and denied.data is None
    foreign = await query(shot_id=str(world.other_shot_id))
    assert not foreign.ok and foreign.data is None
    invalid = await query(limit=11)
    assert invalid.error and invalid.error.code == "ToolInputInvalid"
    stale = await query(world.context.model_copy(update={
        "expected_versions": {f"shot:{world.shot_ids[0]}": 999},
    }))
    assert stale.error and stale.error.code == "ContextStale"


async def test_skill_product_limit_is_actionable_before_tool_receipt_truncation(world: World):
    methods = {
        "research-source-basis-v1": ("usable_source_facts", "source_uncertainties"),
        "plan-visual-continuity-v1": ("visual_anchors", "reference_requirements"),
        "review-film-evidence-v1": ("review_observations", "review_uncertainties"),
        "plan-cut-delivery-v1": ("cut_outline", "subtitle_plan"),
    }
    snapshot = build_agent_skill_context(
        selected_skill_ids=[], work_method_ids=list(methods),
        available_context=["project_intent", "source_material", "execution_receipt"],
    )
    executor = ToolExecutor(world.factory, skill_snapshot=snapshot)
    request = [
        {"skill_id": key, "draft_outputs": {field: "\n\\" * 995 for field in fields}}
        for key, fields in methods.items()
    ]
    result = await executor.execute(
        name="creative_skill_run", arguments={"methods": request},
        call_id="large-product", context=world.context,
    )
    assert result.error is not None and result.error.code == "SkillProductTooLarge"
    assert not result.truncated and result.error.retry_class == "correct_input"
    smaller = await executor.execute(
        name="creative_skill_run", arguments={"methods": request[:1]},
        call_id="smaller-product", context=world.context,
    )
    assert smaller.ok and smaller.data is not None and len(smaller.data["outputs"]) == 2


async def test_transient_read_retries_once_only_after_scope_recheck(world: World) -> None:
    class OneFailedRead(ToolExecutor):
        reads = 0

        async def _read(self, *args, **kwargs):
            self.reads += 1
            if self.reads == 1:
                raise DBAPIError(None, None, ConnectionError(), connection_invalidated=True)
            return await super()._read(*args, **kwargs)

    denied = OneFailedRead(world.factory)

    async def denied_scope() -> None:
        raise RuntimeError("scope changed")

    with pytest.raises(RuntimeError, match="scope changed"):
        await denied.execute(
            name="project_get", arguments={}, call_id="denied", context=world.context,
            recheck=denied_scope,
        )
    assert denied.reads == 1

    allowed = OneFailedRead(world.factory)
    fences = 0

    async def allowed_scope() -> None:
        nonlocal fences
        fences += 1

    result = await allowed.execute(
        name="project_get", arguments={}, call_id="retry", context=world.context,
        recheck=allowed_scope,
    )
    assert result.ok and result.provenance["read_attempts"] == "2"
    assert allowed.reads == 2 and fences == 1


async def _thread(world: World, session: AsyncSession) -> None:
    session.add(
        DirectorThread(
            id=world.context.thread_id,
            project_id=world.context.project_id,
            scope_type=world.context.scope_type,
            scope_entity_id=world.context.scope_entity_id,
            created_by=world.context.actor_id,
        )
    )
    await session.flush()


def _prompt_read(
    shot_id: UUID, *, version: int = 1,
    field: Literal["image_prompt", "video_prompt"] = "image_prompt",
) -> ShotPromptReadEvidence:
    return ShotPromptReadEvidence(
        shot_id=shot_id,
        version=version,
        field=field,
        read_call_id=f"shot-read-{shot_id.hex}",
    )


async def test_prompt_proposal_is_pending_and_leaves_shot_unchanged(world: World) -> None:
    async with world.factory() as session:
        await _thread(world, session)
        original = await session.get(Shot, world.shot_ids[0])
        assert original is not None
        original_prompt = original.image_prompt
        result = await create_agent_shot_proposal(
            session,
            context=world.context,
            call_id="propose-1",
            read_evidence=[_prompt_read(world.shot_ids[0])],
            arguments={
                "shots": [{
                    "shot_id": str(world.shot_ids[0]),
                    "expected_version": 1,
                    "image_prompt": "Use the documented stone bridge structure.",
                    "rationale": "Preserve the reference architecture.",
                }],
            },
        )
        proposal = await session.get(DirectorProposal, result.proposal_ids[0])
        item = await session.scalar(
            select(DirectorProposalItem).where(
                DirectorProposalItem.proposal_id == result.proposal_ids[0],
            )
        )
        shot = await session.get(Shot, world.shot_ids[0])
        assert proposal and proposal.status == "pending"
        assert item and item.command == "shot.update_image_prompt" and item.status == "pending"
        assert item.expected_target_version == 1
        assert shot and shot.image_prompt == original_prompt and shot.version == 1
        assert result.requires_apply and result.target_shot_ids == [shot.id]
        assert result.observed_versions[f"shot:{shot.id}"] == 1
        assert await session.scalar(select(ProviderOperation.id)) is None
        await session.rollback()
    async with world.factory() as session:
        assert await session.get(DirectorProposal, result.proposal_ids[0]) is None


@pytest.mark.parametrize("manual_conflict", [False, True])
async def test_multi_shot_prompt_proposal_is_read_bound_and_partially_recoverable(
    world: World, manual_conflict: bool,
) -> None:
    async with world.factory() as session:
        await _thread(world, session)
        project = await session.get(Project, world.context.project_id)
        actor = await session.get(User, world.context.actor_id)
        assert project is not None and actor is not None
        extra_shots = [
            Shot(
                project_id=project.id,
                scene_id=world.scene_id,
                shot_number=index,
                sort_order=index,
                visual_description=f"Bridge {index}",
                image_prompt=f"Original prompt {index}.",
                video_prompt=f"Original video {index}.",
            )
            for index in range(3, 6)
        ]
        session.add_all(extra_shots)
        await session.flush()
        shot_ids = [*world.shot_ids, *(shot.id for shot in extra_shots)]
        changes = [
            {
                "shot_id": str(shot_id),
                "expected_version": 1,
                "image_prompt": f"Dusk lighting for shot {index}.",
                "rationale": f"Keep the existing scene facts in shot {index}.",
            }
            for index, shot_id in enumerate(shot_ids, start=1)
            if index != 3
        ]
        proposal_read = await create_agent_shot_proposal(
            session,
            context=world.context,
            call_id="multi-propose",
            read_evidence=[_prompt_read(shot_id) for shot_id in shot_ids],
            arguments={
                "whole_scene_id": str(world.scene_id),
                "shots": [*changes, {
                    "shot_id": str(shot_ids[2]), "expected_version": 1,
                    "rationale": "This interior does not show daylight.",
                }],
            },
        )
        proposal = await session.get(DirectorProposal, proposal_read.proposal_ids[0])
        items = list(await session.scalars(
            select(DirectorProposalItem).where(
                DirectorProposalItem.proposal_id == proposal_read.proposal_ids[0],
            )
        ))
        item_by_shot = {UUID(item.payload["shot_id"]): item for item in items}
        assert proposal and proposal.status == "pending" and proposal.scope_type == "scene"
        assert len(items) == 4 and proposal_read.target_shot_ids == [*shot_ids[:2], *shot_ids[3:]]
        assert [keep.shot_id for keep in proposal_read.kept_shots] == [shot_ids[2]]
        assert all(item.status == "pending" and item.expected_target_version == 1 for item in items)
        for shot_id in shot_ids:
            shot = await session.get(Shot, shot_id)
            assert shot is not None and shot.version == 1
        assert await session.scalar(select(ProviderOperation.id)) is None

        conflicted = await session.get(Shot, shot_ids[1])
        assert conflicted is not None
        if manual_conflict:
            conflicted.image_prompt = "Manual edit after proposal."
            conflicted.version = 2
        result = await ProposalService(session, actor=actor).partial_apply(
            project=project,
            proposal_id=proposal.id,
            apply_input=PartialApplyInput(decisions=[
                ProposalDecision(item_id=item_by_shot[shot_ids[0]].id, decision="accepted"),
                ProposalDecision(item_id=item_by_shot[shot_ids[1]].id, decision="accepted"),
                ProposalDecision(item_id=item_by_shot[shot_ids[3]].id, decision="rejected"),
            ]),
        )
        assert result.accepted == [
            item_by_shot[shot_id].id for shot_id in shot_ids[:1 if manual_conflict else 2]
        ]
        assert result.rejected == [item_by_shot[shot_ids[3]].id]
        if manual_conflict:
            assert result.failed[0]["item_id"] == str(item_by_shot[shot_ids[1]].id)
            assert item_by_shot[shot_ids[1]].status == "stale"
        else:
            assert not result.failed and item_by_shot[shot_ids[1]].status == "accepted"
        assert item_by_shot[shot_ids[4]].status == "pending"
        assert (await session.get(Shot, shot_ids[0])).image_prompt == "Dusk lighting for shot 1."
        assert conflicted.image_prompt == (
            "Manual edit after proposal." if manual_conflict else "Dusk lighting for shot 2."
        )
        assert conflicted.version == 2

        await ProposalService(session, actor=actor).partial_apply(
            project=project,
            proposal_id=proposal.id,
            apply_input=PartialApplyInput(decisions=[
                ProposalDecision(item_id=item_by_shot[shot_ids[0]].id, decision="accepted"),
            ]),
        )
        assert (await session.get(Shot, shot_ids[0])).version == 2
        assert await session.scalar(select(ProviderOperation.id)) is None
        await session.commit()

    async with world.factory() as session:
        for index in range(2, 5):
            unchanged = await session.get(Shot, shot_ids[index])
            assert unchanged is not None and unchanged.version == 1
            assert unchanged.image_prompt == f"Original prompt {index + 1}."
            assert unchanged.video_prompt == f"Original video {index + 1}."
        assert (await session.get(DirectorProposalItem, item_by_shot[shot_ids[4]].id)).status == (
            "pending"
        )


async def test_prompt_proposal_requires_each_targets_same_version_read(world: World) -> None:
    async with world.factory() as session:
        await _thread(world, session)
        with pytest.raises(ValidationAppError) as missing:
            await create_agent_shot_proposal(
                session,
                context=world.context,
                call_id="missing-read",
                read_evidence=[_prompt_read(world.shot_ids[0])],
                arguments={"shots": [
                    {
                        "shot_id": str(world.shot_ids[0]), "expected_version": 1,
                        "image_prompt": "First change.", "rationale": "Read first.",
                    },
                    {
                        "shot_id": str(world.shot_ids[1]), "expected_version": 1,
                        "image_prompt": "Second change.", "rationale": "Read second.",
                    },
                ]},
            )
        assert missing.value.details["code"] == "SHOT_PROMPT_READ_BASIS_MISSING"
        assert list(await session.scalars(select(DirectorProposal))) == []


async def test_proposal_requires_current_version_and_scope(world: World) -> None:
    async with world.factory() as session:
        await _thread(world, session)
        with pytest.raises(ConflictError):
            await create_agent_shot_proposal(
                session,
                context=world.context,
                call_id="stale",
                read_evidence=[_prompt_read(world.shot_ids[0], version=2, field="video_prompt")],
                arguments={"shots": [{
                    "shot_id": str(world.shot_ids[0]),
                    "expected_version": 2,
                    "video_prompt": "A gentle pan.",
                    "rationale": "Improve flow.",
                }]},
            )
        wrong_context = world.context.model_copy(
            update={
                "scope_type": "shot",
                "scope_entity_id": world.shot_ids[0],
            }
        )
        with pytest.raises(ValidationAppError):
            await create_agent_shot_proposal(
                session,
                context=wrong_context,
                call_id="scope",
                read_evidence=[],
                arguments={"shots": [{
                    "shot_id": str(world.shot_ids[1]),
                    "expected_version": 1,
                    "video_prompt": "A gentle pan.",
                    "rationale": "Improve flow.",
                }]},
            )
        assert list(await session.scalars(select(DirectorProposal))) == []


def test_proposal_schema_rejects_ambiguous_or_executable_input() -> None:
    shot_id = str(uuid4())
    invalid_changes = [
        [],
        [{"shot_id": shot_id, "expected_version": 1, "rationale": "reason"}],
        [{
            "shot_id": shot_id, "expected_version": 1, "rationale": "reason",
            "image_prompt": "a", "video_prompt": "b",
        }],
        [{
            "shot_id": shot_id, "expected_version": 1, "rationale": "reason",
            "image_prompt": " ",
        }],
        [{
            "shot_id": shot_id, "expected_version": 1, "rationale": "reason",
            "video_prompt": "a", "apply": True,
        }],
        [
            {"shot_id": shot_id, "expected_version": 1, "rationale": "one", "image_prompt": "a"},
            {"shot_id": shot_id, "expected_version": 1, "rationale": "two", "image_prompt": "b"},
        ],
    ]
    for changes in invalid_changes:
        with pytest.raises(ValidationError):
            ShotPromptProposalInput.model_validate({"shots": changes})

async def test_standalone_read_executor_cannot_write_proposals(world: World) -> None:
    result = await world.executor.execute(
        name="shot_prompt_propose",
        arguments={"shots": [{
            "shot_id": str(world.shot_ids[0]),
            "expected_version": 1,
            "image_prompt": "A bridge.",
            "rationale": "Reason.",
        }]},
        call_id="proposal",
        context=world.context,
    )
    assert result.error and result.error.code == "ToolTransactionRequired"
    assert world.statements == []
