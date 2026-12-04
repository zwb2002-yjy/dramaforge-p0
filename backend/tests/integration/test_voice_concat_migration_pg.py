"""Isolated PostgreSQL check for the existing local voice-concat node kind."""

from uuid import uuid4

from app.access.models import Project, User, Workspace
from app.assets.models import Asset
from app.execution.models import GraphNode, NodeRun
from app.production.service import GraphService
from pg_support import alembic_head
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_asset_graph_scope_pg import _migrate
from test_director_agent_http_pg import HttpDatabase
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import _async_url
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


async def test_voice_concat_enum_round_trips_empty_and_preserves_populated_graph(
    http_database: HttpDatabase,
) -> None:
    previous = "20261125_0137"
    engine = create_async_engine(_async_url(http_database.name))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        down = _migrate(http_database.name, "downgrade", previous)
        assert down.returncode == 0, down.stderr
        async with sessions() as db:
            assert not await db.scalar(text(
                "SELECT 'voice_concat' = ANY(enum_range(NULL::node_type)::text[])"
            ))
        up = _migrate(http_database.name, "upgrade", "head")
        assert up.returncode == 0, up.stderr
        check = _migrate(http_database.name, "check")
        assert check.returncode == 0, check.stderr

        async with sessions() as db:
            actor = User(
                email=f"voice-{uuid4()}@example.com", display_name="Voice", password_hash="x",
            )
            db.add(actor)
            await db.flush()
            workspace = Workspace(name="Voice fixture", owner_user_id=actor.id)
            db.add(workspace)
            await db.flush()
            project = Project(
                workspace_id=workspace.id, name="Synthetic voice", aspect_ratio="16:9",
                budget_limit=0,
            )
            db.add(project)
            await db.flush()
            asset = Asset(project_id=project.id, name="Synthetic audio", kind="audio")
            db.add(asset)
            await db.flush()
            graphs = GraphService(db)
            graph = await graphs.create_graph(
                project_id=project.id, scope_type="asset", scope_entity_id=asset.id,
                template_key="voice-concat-fixture", created_by=actor.id,
                definition={
                    "nodes": [
                        {"key": "voice_seg_0", "type": "voice"},
                        {"key": "voice_concat", "type": "voice_concat"},
                    ],
                    "edges": [["voice_seg_0", "voice_concat"]],
                },
            )
            assert graph.current_version_id is not None
            version = await graphs.publish(
                version_id=graph.current_version_id, published_by=actor.id,
            )
            nodes = (await graphs.materialize_definition(version_id=version.id)).nodes
            concat = nodes["voice_concat"]
            run = NodeRun(
                project_id=project.id, graph_version_id=version.id, graph_node_id=concat.id,
                created_by=actor.id, idempotency_key="voice-concat-boundary", status="queued",
                input_hash="3" * 64, input_snapshot={},
            )
            db.add(run)
            await db.commit()

        blocked = _migrate(http_database.name, "downgrade", previous)
        assert blocked.returncode != 0
        assert "0138 downgrade blocked: voice_concat is in use" in blocked.stderr
        async with sessions() as db:
            head = await db.scalar(text("SELECT version_num FROM alembic_version"))
            assert head == alembic_head()
            original_node = await db.get(GraphNode, concat.id)
            original_run = await db.get(NodeRun, run.id)
            assert original_node is not None and original_node.node_type == "voice_concat"
            assert original_run is not None and original_run.graph_node_id == concat.id
    finally:
        await engine.dispose()
