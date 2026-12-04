"""Controlled real-process upload barrier for the Final Film crash proof."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

from app.access.work_scopes import select_node_run_scope
from app.config import get_settings
from app.execution.models import GraphNode, NodeRun
from app.production.final_film import execute_final_film_node_run
from app.shared.db import get_session_factory
from app.shared.model_registry import load_all_models
from app.storage.minio_store import MinioObjectStore, StoredObject


class UploadBarrierStore(MinioObjectStore):
    async def put_file(self, *, object_key: str, path: Path, mime_type: str) -> StoredObject:
        stored = await super().put_file(object_key=object_key, path=path, mime_type=mime_type)
        print(
            json.dumps({"uploaded_key": stored.object_key, "scratch": str(path.parent)}), flush=True
        )
        # The parent sends an actual SIGKILL after verifying the remote object.
        await asyncio.Event().wait()
        raise AssertionError("Upload barrier unexpectedly released")


async def main() -> None:
    load_all_models()
    run_id = UUID(sys.argv[1])
    phase = sys.argv[2] if len(sys.argv) > 2 else "upload"
    if phase == "encoding":
        from app.production import final_film

        async def encoding_barrier(**_kwargs):
            print(json.dumps({"phase": "encoding"}), flush=True)
            await asyncio.Event().wait()

        final_film._render_final_film_media = encoding_barrier
    async with get_session_factory()() as session:
        assert await select_node_run_scope(session, node_run_id=run_id)
        run = await session.get(NodeRun, run_id)
        assert run is not None
        node = await session.get(GraphNode, run.graph_node_id)
        assert node is not None
        from app.execution.product_path import claim_media_node_run

        await claim_media_node_run(session, node_run_id=run_id)
        if phase == "claimed":
            print(json.dumps({"phase": "claimed"}), flush=True)
            await asyncio.Event().wait()
        if node.node_key == "edit_session_render":
            from app.production.edit_session_render import execute_edit_session_render

            await execute_edit_session_render(
                session, run=run, node=node, obj_store=UploadBarrierStore(get_settings())
            )
            return
        await execute_final_film_node_run(
            session, run=run, node=node, obj_store=UploadBarrierStore(get_settings())
        )


if __name__ == "__main__":
    asyncio.run(main())
