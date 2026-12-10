"""ProductionGraph seeds for PostgreSQL integration tests."""

from __future__ import annotations

from uuid import UUID, uuid4

from app.execution.models import GraphNode, NodeRun
from app.production.service import GraphService
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed_graph_and_run(
    session: AsyncSession,
    *,
    project_id: UUID,
    user_id: UUID,
    node_key: str,
    node_type: str,
    status: str = "queued",
    snapshot: dict[str, object] | None = None,
) -> NodeRun:
    graph = await GraphService(session).create_graph(
        project_id=project_id,
        scope_type="shot",
        scope_entity_id=uuid4(),
        template_key="p5-restart-test",
        created_by=user_id,
        definition={},
    )
    node = GraphNode(
        graph_version_id=graph.current_version_id,
        node_key=node_key,
        node_type=node_type,
        display_name=node_key.capitalize(),
        cacheable=True,
    )
    session.add(node)
    await session.flush()
    run = NodeRun(
        project_id=project_id,
        graph_version_id=graph.current_version_id,
        graph_node_id=node.id,
        attempt_no=1,
        idempotency_key=f"p5:{uuid4()}",
        input_hash=uuid4().hex * 2,
        status=status,
        input_snapshot=snapshot or {},
        output_summary={},
        created_by=user_id,
    )
    session.add(run)
    await session.flush()
    return run
