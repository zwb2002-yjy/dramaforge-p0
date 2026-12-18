"""Canonical speech execution with immutable engine/voice identity and WAV artifacts.

Network Edge speech is explicit and best-effort; local legacy speech is never
a fallback. Both use the existing NodeRun → ProviderOperation → Artifact chain.
"""

from __future__ import annotations

import hashlib
import io
import json
import wave
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.work_scopes import select_node_run_scope
from app.contracts.production_film import PlannedMediaSourceProof
from app.execution.artifact_lineage import get_or_create_artifact
from app.execution.branches import is_retired_experiment_run
from app.execution.models import GraphNode, NodeRun, ProviderOperation
from app.execution.production_source_use import persist_production_artifact
from app.providers.voice_config import voice_identity
from app.providers.voice_runtime import get_voice_adapter
from app.shared.errors import AppError, ProviderTaskCancelledError, ValidationAppError
from app.shared.production_source_evidence import (
    MEDIA_CONTEXT_SOURCE_EVIDENCE,
    PRODUCTION_SOURCE_GRANTS,
    MediaContextSourceEvidence,
    media_context_completion_evidence,
    media_execution_hash,
)
from app.shared.voice import VoiceExecutionSpec
from app.storage.minio_store import ObjectStore

if TYPE_CHECKING:
    from app.execution.run_state import ExecuteNodeResult


async def execute_voice_node_run(
    session: AsyncSession,
    *,
    run: NodeRun,
    node: GraphNode,
    snapshot: dict[str, object],
    store: ObjectStore,
    prompt: str,
    before_planned_dispatch: (
        Callable[[AsyncSession, NodeRun], Awaitable[PlannedMediaSourceProof | None]] | None
    ) = None,
) -> ExecuteNodeResult:
    """Execute the speech identity frozen by the explicit Export/production gate."""

    from app.execution.run_state import ExecuteNodeResult, _commit_terminal_failure

    raw_spec = snapshot.get("voice_execution")
    if not isinstance(raw_spec, dict):
        raise ValidationAppError(
            "VOICE_IDENTITY_MISSING: 请重新确认导出，旧任务缺少冻结的配音身份。"
        )
    spec = VoiceExecutionSpec.model_validate(raw_spec)
    provider, model, path_version = voice_identity(spec)
    await session.scalar(select(NodeRun.id).where(NodeRun.id == run.id).with_for_update())
    operation = await session.scalar(
        select(ProviderOperation)
        .where(ProviderOperation.node_run_id == run.id)
        .order_by(ProviderOperation.attempt_no.desc(), ProviderOperation.created_at.desc())
        .limit(1)
    )
    if await is_retired_experiment_run(session, run):
        if operation is not None:
            if operation.status == "unknown_submission" or (
                operation.status == "submission_started" and not operation.provider_operation_id
            ):
                raise ValidationAppError(
                    "历史配音提交结果未知，请核对原操作",
                    details={"code": "PROVIDER_SUBMISSION_UNKNOWN"},
                )
            if operation.provider_operation_id:
                raise ValidationAppError(
                    "历史配音已提交，请核对原操作",
                    details={"code": "VOICE_OPERATION_ALREADY_SUBMITTED"},
                )
        raise ValidationAppError(
            "历史实验任务只可核对已提交的操作",
            details={"code": "EXPERIMENT_SUBMISSION_RETIRED"},
        )
    request_fingerprint = hashlib.sha256(
        json.dumps(
            {"text": prompt, "input_hash": run.input_hash, "voice": spec.model_dump(mode="json")},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    if operation is not None and (
        operation.request_fingerprint != request_fingerprint
        or operation.actual_provider != provider
        or operation.actual_model != model
        or operation.execution_path_version != path_version
    ):
        raise ValidationAppError(
            "VOICE_IDENTITY_MISMATCH: 已有配音请求与冻结身份不一致，拒绝重试。"
        )
    if operation is not None and spec.engine == "voice_model":
        raise ValidationAppError("VOICE_OPERATION_ALREADY_SUBMITTED")
    proof = await before_planned_dispatch(session, run) if before_planned_dispatch else None
    context_fields: dict[str, object] = {}
    if snapshot.get("planned_execution") is not None:
        if proof is None or proof.node_run_id != run.id or (
            proof.generation.voice_execution != spec or proof.generation.effective_prompt != prompt
            or proof.scope.model_dump(mode="json") != snapshot.get("planned_execution")
        ):
            raise ValidationAppError("配音缺少当前已批准方案的执行依据。")
        await proof.recheck()
        identity = {
            "voice_execution": spec.model_dump(mode="json"), "prompt": prompt,
            "film_generation": snapshot.get("film_generation"),
            **({"narration_target": snapshot["narration_target"]}
               if "narration_target" in snapshot else {}),
        }
        context = MediaContextSourceEvidence(
            plan_id=proof.scope.plan_id, plan_revision=proof.scope.plan_revision,
            plan_hash=proof.scope.plan_hash, episode_number=proof.episode_number,
            generation_key=proof.generation_key, node_run_id=run.id,
            source_basis_hash=proof.source_basis_hash,
            execution_identity_hash=media_execution_hash(identity),
            egress=proof.generation.egress.model_dump(mode="json"),
            sources=proof.generation.context_sources,
        )
        context_fields = {
            MEDIA_CONTEXT_SOURCE_EVIDENCE: context.model_dump(mode="json", exclude_none=True),
            PRODUCTION_SOURCE_GRANTS: [],
        }
        run.input_snapshot = {
            **run.input_snapshot, **context_fields, "execution_identity": identity,
        }
    if operation is None:
        from app.shared.runtime_admission import require_new_work

        if snapshot.get("asset_id") and spec.engine == "voice_model":
            from app.access.models import Project
            from app.production.media_egress import media_egress_preview

            project=await session.get(Project,run.project_id)
            if project is None:
                raise ValidationAppError("资产项目不存在")
            admitted=await media_egress_preview(session,project=project,binding_id=spec.binding_id,
                                              purpose="voice_generation",text_count=1,lock=True)
            if admitted.blockers or snapshot.get("egress")!=admitted.model_dump(mode="json"):
                raise ValidationAppError(
                    "资产语音的来源或外发依据已变化", details={"code": "ASSET_EGRESS_CHANGED"}
                )
        require_new_work()
        operation = ProviderOperation(
            node_run_id=run.id,
            attempt_no=run.attempt_no,
            provider_connection_revision_id=spec.connection_revision_id,
            purpose="primary",
            operation_kind="voice.generate",
            actual_provider=provider,
            actual_model=model,
            request_fingerprint=request_fingerprint,
            status="submission_started",
            request_summary={
                "kind": "voice",
                **context_fields,
                **({"egress_admission": proof.generation.egress.model_dump(mode="json")}
                   if proof else {}),
                **(
                    {"egress": snapshot["egress"]}
                    if snapshot.get("asset_id") and snapshot.get("egress")
                    else {}
                ),
                "execution_path": path_version,
                "voice_execution": spec.model_dump(mode="json"),
            },
            response_summary={},
            submitted_at=datetime.now(UTC),
            provider_cost=Decimal("0"),
            currency="USD",
            execution_path_version=path_version,
        )
        session.add(operation)
    await session.flush()
    await session.commit()
    # The worker establishes the node-run scope with SET LOCAL.  That scope is
    # cleared by the operation commit, so restore it before inserting the WAV
    # Artifact and updating the operation/run lineage.
    if await select_node_run_scope(session, node_run_id=run.id) is None:
        raise ValidationAppError("voice node ownership context unavailable")

    # A cancellation committed while the operation row was being written wins
    # before the create boundary: no speech request is sent for a cancelled run.
    await session.refresh(run)
    if run.status == "cancel_requested" or bool(
        (run.output_summary or {}).get("cancel_requested")
    ):
        operation.status = "cancelled"
        operation.error_code = "PROVIDER_TASK_CANCELLED"
        operation.error_summary = "cancelled before provider submission"
        operation.completed_at = datetime.now(UTC)
        run.status = "cancelled"
        run.finished_at = datetime.now(UTC)
        await session.commit()
        raise ProviderTaskCancelledError()

    try:
        adapter = await get_voice_adapter(spec, session=session, project_id=run.project_id)
        if proof is not None and before_planned_dispatch is not None:
            await before_planned_dispatch(session, run)
    except AppError as exc:
        operation.status = "rejected"
        operation.error_code = exc.code
        operation.completed_at = datetime.now(UTC)
        operation.submitted_at = None
        await _commit_terminal_failure(
            session, run=run, error_code=exc.code, error_summary=exc.message
        )
        raise
    created = await adapter.create({"prompt": prompt, "kind": "voice"})
    remote = str(created.get("remote_task_id") or "")
    if str(created.get("status") or "failed") not in {"succeeded", "completed", "success"}:
        message = str(created.get("error") or "voice runtime failed")[:500]
        operation.status = "failed"
        operation.error_code = "VOICE_RUNTIME_FAILED"
        operation.error_summary = message
        operation.completed_at = datetime.now(UTC)
        await _commit_terminal_failure(
            session, run=run, error_code="VOICE_RUNTIME_FAILED", error_summary=message
        )
        raise ValidationAppError(f"VOICE_RUNTIME_FAILED: {message}")

    polled = await adapter.poll(remote)
    if str(polled.get("status") or "failed") not in {"succeeded", "completed", "success"}:
        message = str(polled.get("error") or "voice runtime failed")[:500]
        operation.status = "failed"
        operation.error_code = "VOICE_RUNTIME_FAILED"
        operation.error_summary = message
        operation.completed_at = datetime.now(UTC)
        await _commit_terminal_failure(
            session, run=run, error_code="VOICE_RUNTIME_FAILED", error_summary=message
        )
        raise ValidationAppError(f"VOICE_RUNTIME_FAILED: {message}")

    data = adapter.blobs.get(remote)
    if not data:
        message = "voice runtime returned no WAV bytes"
        operation.status = "failed"
        operation.error_code = "VOICE_OUTPUT_MISSING"
        operation.error_summary = message
        operation.completed_at = datetime.now(UTC)
        await _commit_terminal_failure(
            session, run=run, error_code="VOICE_OUTPUT_MISSING", error_summary=message
        )
        raise ValidationAppError(f"VOICE_OUTPUT_MISSING: {message}")

    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            samples = audio.readframes(audio.getnframes())
            duration = Decimal(len(samples)) / Decimal(
                audio.getframerate() * audio.getnchannels() * audio.getsampwidth()
            )
            if duration <= 0 or audio.getcomptype() != "NONE":
                raise ValueError("empty or unsupported WAV")
    except (wave.Error, EOFError, ValueError, ZeroDivisionError) as exc:
        operation.status = "failed"
        operation.error_code = "VOICE_OUTPUT_INVALID"
        operation.error_summary = "配音返回的文件不是有效的非空 PCM WAV。"
        operation.completed_at = datetime.now(UTC)
        await _commit_terminal_failure(
            session,
            run=run,
            error_code="VOICE_OUTPUT_INVALID",
            error_summary=operation.error_summary,
        )
        raise ValidationAppError("VOICE_OUTPUT_INVALID") from exc

    stored = await store.put_bytes(
        object_key=f"projects/{run.project_id}/nodes/{node.node_key}/{run.id}.wav",
        data=data,
        mime_type="audio/wav",
    )
    if proof is not None:
        completion_context = media_context_completion_evidence(
            run.input_snapshot, operation.request_summary, node_run_id=run.id,
        )
        artifact = await persist_production_artifact(
            session, run=run, artifact_type="audio", stored=stored, grants=[],
            context=completion_context,
        )
    else:
        artifact = await get_or_create_artifact(
            session, project_id=run.project_id, artifact_type="audio",
            object_key=stored.object_key, content_hash=stored.content_hash,
            mime_type=stored.mime_type, byte_size=stored.byte_size, produced_by_run_id=run.id,
            allow_cross_run_reuse=True, preserve_original_producer=spec.engine == "voice_model",
        )
    if (
        artifact.produced_by_run_id is None or artifact.storage_state != "available"
        or artifact.deleted_at is not None
    ):
        raise ValidationAppError(
            "已有相同配音字节缺少可核验的生产归属",
            details={"code": "PRODUCTION_SOURCE_EVIDENCE_INVALID"},
        )
    if artifact.duration_seconds is None and artifact.produced_by_run_id == run.id:
        artifact.duration_seconds = duration
    operation.provider_operation_id = remote
    operation.status = "succeeded"
    operation.provider_cost = Decimal("0")
    operation.response_summary = {
        "status": "succeeded",
        "local": spec.engine in {"pcm-silence", "espeak-ng"},
        "voice_execution": spec.model_dump(mode="json"),
    }
    operation.completed_at = datetime.now(UTC)
    run.status = "cached" if artifact.produced_by_run_id != run.id else "completed"
    run.result_artifact_id = artifact.id
    run.reused_from_run_id = (
        artifact.produced_by_run_id if artifact.produced_by_run_id != run.id else None
    )
    run.provider_cost = Decimal("0")
    run.finished_at = datetime.now(UTC)
    run.output_summary = {
        "status": "completed",
        "artifact_id": str(artifact.id),
        "node_type": "voice",
        "content_hash": artifact.content_hash,
        "source": provider,
        "voice_execution": spec.model_dump(mode="json"),
    }
    node.latest_successful_run_id = run.id
    await session.flush()
    return ExecuteNodeResult(
        node_run_id=run.id,
        artifact_id=artifact.id,
        object_key=artifact.object_key,
        content_hash=artifact.content_hash,
        byte_size=artifact.byte_size,
        identity_status=None,
        provider_operation_id=operation.id,
        node_type="voice",
    )
