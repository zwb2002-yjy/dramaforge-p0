"""Synthetic recovery rows for provider queue integration tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.access.models import Project, User, Workspace
from app.execution.models import GraphNode, NodeRun, ProviderOperation
from app.production.models import GraphVersion, ProductionGraph


async def _seed(session, *, first_id, count, age=timedelta(hours=2), remote=True):
    user = User(
        email=f"provider-recovery-{uuid4()}@example.com", display_name="Owner", password_hash="x"
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name="Recovery")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name="Recovery",
        stage="draft",
        aspect_ratio="16:9",
        budget_limit=0,
    )
    session.add(project)
    await session.flush()
    graph = ProductionGraph(
        project_id=project.id,
        scope_type="project",
        scope_entity_id=project.id,
        template_key="recovery-test",
        created_by=user.id,
    )
    session.add(graph)
    await session.flush()
    version = GraphVersion(graph_id=graph.id, version_number=1, definition_hash="a" * 64)
    session.add(version)
    await session.flush()
    node = GraphNode(
        graph_version_id=version.id,
        node_key="video",
        node_type="video",
        display_name="Video",
    )
    session.add(node)
    await session.flush()
    old = datetime.now(UTC) - age
    ids = []
    for number in range(count):
        run = NodeRun(
            id=UUID(int=first_id + number),
            project_id=project.id,
            graph_version_id=version.id,
            graph_node_id=node.id,
            attempt_no=number + 1,
            idempotency_key=f"recovery:{number}",
            input_hash="b" * 64,
            status="running",
            created_by=user.id,
            input_snapshot={"source_commit": "historical-release"},
            started_at=old,
            created_at=old,
        )
        session.add(run)
        await session.flush()
        session.add(
            ProviderOperation(
                node_run_id=run.id,
                actual_provider="test",
                actual_model="test-video",
                operation_kind="video",
                request_fingerprint="c" * 64,
                execution_path_version="unified-v1",
                status="submitted" if remote else "submission_started",
                provider_operation_id=f"remote-{run.id}" if remote else None,
                created_at=old,
                submitted_at=old if remote else None,
            )
        )
        ids.append(run.id)
    await session.commit()
    return user, project, ids
