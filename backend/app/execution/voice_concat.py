"""Local voice concatenation for segmented speech (I8a-03).

The concat node depends on the segment voice nodes through required GraphEdges.
It never calls a Provider: it reads the completed segment WAV artifacts from the
object store, joins their PCM frames and stores one artifact. A missing or
incomplete segment defers the run instead of inventing audio.
"""

from __future__ import annotations

import hashlib
import io
import wave
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.execution.artifact_lineage import get_or_create_artifact
from app.execution.models import Artifact, GraphEdge, GraphNode, NodeRun
from app.shared.errors import ProviderTaskPendingError, ValidationAppError
from app.storage.minio_store import ObjectStore


async def _segment_artifacts(
    session: AsyncSession, *, run: NodeRun, node: GraphNode
) -> list[tuple[NodeRun, Artifact]]:
    upstream_nodes = (
        await session.execute(
            select(GraphNode)
            .select_from(GraphEdge)
            .join(GraphNode, GraphNode.id == GraphEdge.upstream_node_id)
            .where(GraphEdge.graph_version_id == run.graph_version_id)
            .where(GraphEdge.downstream_node_id == node.id)
            .where(GraphEdge.required.is_(True))
            .order_by(GraphNode.node_key)
        )
    ).scalars().all()
    if not upstream_nodes:
        raise ValidationAppError(
            "voice_concat has no required segment edges",
            details={"code": "VOICE_CONCAT_INPUTS_MISSING"},
        )
    eligible_ids = {item.id for item in upstream_nodes}
    completed = ("completed", "cached", "completed_after_cancel")
    snapshot = run.input_snapshot
    raw_ids = snapshot.get("segment_run_ids")
    segments: list[NodeRun | None]
    if raw_ids is None:
        segments = [
            await session.scalar(
                select(NodeRun)
                .where(NodeRun.graph_node_id == upstream.id, NodeRun.status.in_(completed))
                .order_by(NodeRun.attempt_no.desc())
                .limit(1)
            )
            for upstream in upstream_nodes
        ]
    else:
        if not isinstance(raw_ids, list) or not 2 <= len(raw_ids) <= 1000:
            raise ValidationAppError("无效的冻结配音分段")
        try:
            ids = [UUID(str(value)) for value in raw_ids]
        except ValueError as exc:
            raise ValidationAppError("无效的冻结配音分段") from exc
        if len(set(ids)) != len(ids) or snapshot.get("segment_count") != len(ids):
            raise ValidationAppError("冻结配音分段数量不一致")
        saved = {
            item.id: item for item in await session.scalars(
                select(NodeRun).where(
                    NodeRun.id.in_(ids),
                    NodeRun.project_id == run.project_id,
                    NodeRun.graph_version_id == run.graph_version_id,
                )
            )
        }
        if set(saved) != set(ids) or any(
            saved[identity].graph_node_id not in eligible_ids
            or saved[identity].input_snapshot.get("segment_index") != index
            or saved[identity].input_snapshot.get("plan_fingerprint")
            != snapshot.get("plan_fingerprint")
            or saved[identity].input_snapshot.get("target") != snapshot.get("target")
            for index, identity in enumerate(ids)
        ):
            raise ValidationAppError("冻结配音分段与当前生产图不一致")
        segments = [saved[identity] for identity in ids]
    artifacts: list[tuple[NodeRun, Artifact]] = []
    for segment_run in segments:
        if segment_run is None or segment_run.result_artifact_id is None:
            raise ProviderTaskPendingError()
        if segment_run.status not in completed:
            raise ProviderTaskPendingError()
        artifact = await session.get(Artifact, segment_run.result_artifact_id)
        if artifact is None or artifact.project_id != run.project_id:
            raise ValidationAppError(
                "voice_concat segment artifact is missing",
                details={"code": "VOICE_CONCAT_INPUTS_MISSING"},
            )
        artifacts.append((segment_run, artifact))
    return artifacts


def _concat_wav(parts: list[bytes]) -> bytes:
    frames: list[bytes] = []
    params: tuple[int, int, int] | None = None
    for part in parts:
        with wave.open(io.BytesIO(part), "rb") as wav:
            current = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
            if params is None:
                params = current
            elif current != params:
                raise ValidationAppError(
                    "voice segments use different audio formats",
                    details={"code": "VOICE_CONCAT_FORMAT_MISMATCH"},
                )
            frames.append(wav.readframes(wav.getnframes()))
    if params is None:
        raise ValidationAppError(
            "voice_concat has no audio", details={"code": "VOICE_CONCAT_INPUTS_MISSING"}
        )
    target = io.BytesIO()
    with wave.open(target, "wb") as out:
        out.setnchannels(params[0])
        out.setsampwidth(params[1])
        out.setframerate(params[2])
        for frame in frames:
            out.writeframes(frame)
    return target.getvalue()


async def execute_voice_concat_node_run(
    session: AsyncSession,
    *,
    run: NodeRun,
    node: GraphNode,
    store: ObjectStore,
) -> None:
    artifacts = await _segment_artifacts(session, run=run, node=node)
    parts: list[bytes] = []
    for _, artifact in artifacts:
        if artifact.storage_state != "available" or artifact.deleted_at is not None:
            raise ValidationAppError(
                "voice_concat segment artifact is unavailable",
                details={"code": "VOICE_CONCAT_INPUTS_MISSING"},
            )
        try:
            data = await store.get_bytes(object_key=artifact.object_key)
        except Exception as exc:  # noqa: BLE001 - storage read must fail closed
            raise ValidationAppError(
                "voice_concat segment bytes are unavailable",
                details={"code": "VOICE_CONCAT_INPUTS_MISSING"},
            ) from exc
        if hashlib.sha256(data).hexdigest() != artifact.content_hash:
            raise ValidationAppError(
                "配音分段内容与原产物不一致",
                details={"code": "ARTIFACT_HASH_MISMATCH"},
            )
        parts.append(data)
    data = _concat_wav(parts)
    stored = await store.put_bytes(
        object_key=f"projects/{run.project_id}/nodes/{node.node_key}/{run.id}.wav",
        data=data,
        mime_type="audio/wav",
    )
    artifact = await get_or_create_artifact(
        session,
        project_id=run.project_id,
        artifact_type="audio",
        object_key=stored.object_key,
        content_hash=stored.content_hash,
        mime_type=stored.mime_type,
        byte_size=stored.byte_size,
        produced_by_run_id=run.id,
    )
    run.status = "completed"
    run.result_artifact_id = artifact.id
    run.provider_cost = Decimal("0")
    run.platform_cost = Decimal("0")
    run.finished_at = datetime.now(UTC)
    run.output_summary = {
        "artifact_id": str(artifact.id),
        "node_type": "voice_concat",
        "byte_size": artifact.byte_size,
        "content_hash": artifact.content_hash,
        "segment_count": len(parts),
        "segments": [
            {
                "node_run_id": str(segment_run.id),
                "artifact_id": str(segment.id),
                "content_hash": segment.content_hash,
            }
            for segment_run, segment in artifacts
        ],
    }

__all__ = ["execute_voice_concat_node_run"]
