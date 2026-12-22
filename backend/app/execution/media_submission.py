"""Prepare a frozen media request and submission marker without submitting it."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.access.work_scopes import select_node_run_scope
from app.contracts.egress_preview import EgressPreview
from app.contracts.production_film import PlannedMediaSourceProof
from app.contracts.story_media_sources import WorkbenchStorySourceCheck
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.production_source_use import freeze_media_production_sources
from app.execution.run_state import (
    UNIFIED_PATH_VERSION,
    _commit_terminal_failure,
)
from app.production.execution_plan import WorkbenchExecutionPlan, generation_intent_from_plan
from app.providers.capability_resolver import ProductCapabilityPolicy
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.compile_preview import compiled_wire_evidence
from app.providers.compiled_options import (
    compiled_generation_evidence,
    uncompiled_requested_options,
)
from app.providers.create_admission import require_frozen_create_admission
from app.providers.execution_contract import execution_contract_gaps, freeze_execution_contract
from app.providers.execution_identity import (
    ExecutionIdentityReference,
    ExecutionIdentitySnapshot,
)
from app.providers.intents import (
    ArtifactReferenceIntent,
    ImageGenerationIntent,
    ModelSelectionIntent,
    VideoGenerationIntentV1,
    VideoOutputIntent,
)
from app.providers.manifest import ModelCapabilityManifest
from app.providers.model_resolution import ExecutionModelResolution
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.providers.reference_authority import (
    ReferenceDeliveryAuthority,
    admit_reference_delivery,
    freeze_reference_authority,
)
from app.providers.reference_delivery import (
    approved_first_frame_for_video,
    runtime_reference_transport,
)
from app.providers.request_summary import normalize_request_summary
from app.providers.runtime import (
    CompiledImageRequest,
    CompiledVideoRequest,
    ProviderRuntime,
    ProviderRuntimeResolver,
    ResolvedReference,
)
from app.providers.selection import SelectionPlan
from app.providers.workbench_contract import select_workbench_contract
from app.shared.errors import (
    ValidationAppError,
)
from app.shared.production_source_evidence import (
    MEDIA_CONTEXT_SOURCE_EVIDENCE,
    PRODUCTION_SOURCE_GRANTS,
    STORY_MEDIA_SOURCES,
    MediaContextSourceEvidence,
    media_completion_grants,
    media_execution_hash,
    production_source_error,
    serialized_grants,
)
from app.storage.minio_store import ObjectStore


async def _unified_resolved_reference(
    session: AsyncSession,
    *,
    project: Project,
    run: NodeRun,
    role: str,
    artifact: Artifact | None,
    content_bytes: bytes | None,
    mime_type: str,
    fingerprint: str | None,
    provider_type: str,
    reference_transport: str | None = None,
    reference_authority: ReferenceDeliveryAuthority | None = None,
    publication_id: UUID | None = None,
    publication_item_id: UUID | None = None,
    public_asset_link_id: UUID | None = None,
    owner_user_id: UUID | None = None,
) -> ResolvedReference:
    """Resolve one artifact reference through the provider delivery layer."""
    from app.providers.reference_delivery import resolve_reference_for_runtime

    return await resolve_reference_for_runtime(
        session,
        project=project,
        run=run,
        role=role,
        artifact=artifact,
        content_bytes=content_bytes,
        mime_type=mime_type,
        fingerprint=fingerprint,
        provider_type=provider_type,
        reference_transport=reference_transport,
        reference_authority=reference_authority,
        publication_id=publication_id,
        publication_item_id=publication_item_id,
        public_asset_link_id=public_asset_link_id,
        owner_user_id=owner_user_id,
    )


@dataclass(frozen=True)
class PreparedMediaSubmission:
    """Compiled request and durably recorded identity, ready for one submission."""

    operation: ProviderOperation
    compiled: CompiledImageRequest | CompiledVideoRequest
    runtime: ProviderRuntime
    identity_json: dict[str, Any]


async def _admit_media_context(
    run: NodeRun, *, proof: PlannedMediaSourceProof, identity: ExecutionIdentitySnapshot,
    admission: EgressPreview, verified_wire: object,
) -> MediaContextSourceEvidence:
    approved = proof.generation
    frozen = approved.egress
    if (
        run.id != proof.node_run_id
        or run.input_snapshot.get("planned_execution") != proof.scope.model_dump(mode="json")
        or identity.provider_model_binding_id != approved.binding_id
        or identity.resolved_model != approved.model_id
        or identity.model_revision != approved.model_revision
        or identity.connection_revision_id != approved.connection_revision_id
        or identity.credential_revision_id != approved.credential_revision_id
        or identity.manifest_hash != approved.manifest_hash
        or not isinstance(verified_wire, str)
        or (approved.wire_fingerprint is not None and verified_wire != approved.wire_fingerprint)
        or admission.destination_revision_id is None
        or admission.destination_revision_id != frozen.destination_revision_id
        or admission.actual_processing_location not in {"local", "external"}
        or admission.actual_processing_location != frozen.actual_processing_location
        or admission.mode != frozen.mode
        or admission.policy_revision_id != frozen.policy_revision_id
        or admission.policy_revision != frozen.policy_revision
        or admission.purpose != frozen.purpose
        or frozen.blockers or admission.blockers or not admission.source_eligibility.allowed
    ):
        raise ValidationAppError(
            "成片上下文所批准的模型或实际媒体目的地已变化",
            details={"code": "MEDIA_CONTEXT_DESTINATION_UNAVAILABLE"},
        )
    await proof.recheck()
    return MediaContextSourceEvidence(
        plan_id=proof.scope.plan_id, plan_revision=proof.scope.plan_revision,
        plan_hash=proof.scope.plan_hash, node_run_id=run.id, episode_number=proof.episode_number,
        generation_key=proof.generation_key, source_basis_hash=proof.source_basis_hash,
        execution_identity_hash=media_execution_hash(identity.model_dump(mode="json")),
        egress=admission.model_dump(mode="json"), sources=approved.context_sources,
    )


async def prepare_media_submission(
    session: AsyncSession,
    *,
    project: Project,
    run: NodeRun,
    node_type: str,
    snap: dict[str, object],
    obj_store: ObjectStore,
    prompt: str,
    canonical_image_bytes: bytes | None,
    has_canonical_binding: bool,
    canonical_artifact: Artifact | None,
    frozen_identity: ExecutionIdentitySnapshot | None,
    workbench_plan: WorkbenchExecutionPlan | None,
    op: ProviderOperation | None,
    now: datetime,
    check_workbench_story_sources: WorkbenchStorySourceCheck[Project] | None = None,
    before_planned_dispatch: (
        Callable[[AsyncSession, NodeRun], Awaitable[PlannedMediaSourceProof | None]] | None
    ) = None,
) -> PreparedMediaSubmission:
    """Resolve and compile before durably marking submission; never call submit/poll.

    The same frozen identity is revalidated on a rejected-operation retry. The
    transaction commit deliberately precedes the caller's paid network boundary.
    """
    if frozen_identity is not None:
        gaps = execution_contract_gaps(frozen_identity.execution_contract)
        if gaps:
            raise ValidationAppError(
                "已冻结执行合同无法核验，请重新预览并显式确认新请求",
                details={"code": gaps[0]},
            )
    applied_policy: ProductCapabilityPolicy | None = None
    context_proof: PlannedMediaSourceProof | None = None
    planned_dispatch_checked = False
    if (
        frozen_identity is None
        and workbench_plan is None
        and not isinstance(snap.get("execution_model_resolution"), dict)
    ):
        raise ValidationAppError(
            "Media execution requires a frozen execution plan",
            details={"code": "EXECUTION_PLAN_REQUIRED"},
        )
    workbench_planned_references = (
        list(workbench_plan.planned_references) if workbench_plan is not None else []
    )
    connection_revision: ProviderConnectionRevision | None = None
    plan: Any = None
    connection: Any = None
    binding: Any = None
    entry: Any = None
    invoke_model_value: str | None
    frozen_binding_id = (
        frozen_identity.provider_model_binding_id if frozen_identity is not None else None
    )
    if frozen_binding_id is None and snap.get("model_binding_id") is not None:
        try:
            frozen_binding_id = UUID(str(snap["model_binding_id"]))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValidationAppError(
                "frozen model binding is invalid",
                details={"code": "MODEL_BINDING_INVALID"},
            ) from exc
    canonical_intent = (
        generation_intent_from_plan(
            workbench_plan,
            fallback_aspect_ratio=str(snap.get("aspect_ratio") or project.aspect_ratio),
        )
        if workbench_plan is not None
        else None
    )
    workbench_mode = (
        canonical_intent.mode_id
        if canonical_intent is not None
        else (str(snap["mode_id"]) if snap.get("mode_id") else None)
    )
    first_frame: Artifact | None = None
    frame_bytes: bytes | None = None
    text_video = node_type == "video" and (
        (workbench_mode == "text_to_video")
        or (frozen_identity is not None and frozen_identity.mode_id == "text_to_video")
    )
    reference_video = node_type == "video" and (
        (workbench_mode == "omni_reference")
        or (frozen_identity is not None and frozen_identity.mode_id == "omni_reference")
    )
    last_frame_video = node_type == "video" and (
        (workbench_mode == "last_frame")
        or (frozen_identity is not None and frozen_identity.mode_id == "last_frame")
    )
    first_last_video = node_type == "video" and (
        (workbench_mode == "first_last_frame")
        or (frozen_identity is not None and frozen_identity.mode_id == "first_last_frame")
    )
    image_intent: ImageGenerationIntent | None = None
    video_intent: VideoGenerationIntentV1 | None = None
    effective_opts: dict[str, Any] = {}
    raw_options = snap.get("options")
    if isinstance(raw_options, dict):
        effective_opts.update(raw_options)
    if workbench_plan and workbench_plan.effective_options:
        effective_opts.update(workbench_plan.effective_options)
    if node_type == "keyframe":
        workbench_image_reference = next(
            (
                reference
                for reference in workbench_planned_references
                if reference.role == "reference_image"
                and reference.artifact_id is not None
                and reference.delivery != "unsupported"
            ),
            None,
        )
        canonical_artifact_id = (
            workbench_image_reference.artifact_id
            if workbench_image_reference is not None
            else snap.get("canonical_artifact_id")
        )
        reference_uuid: UUID | None = None
        if canonical_artifact_id is not None:
            try:
                reference_uuid = UUID(str(canonical_artifact_id))
            except (TypeError, ValueError, AttributeError):
                reference_uuid = None
        if isinstance(canonical_intent, ImageGenerationIntent):
            image_intent = canonical_intent
        else:
            raw_ratio = str(
                effective_opts.get("aspect_ratio")
                or snap.get("aspect_ratio")
                or project.aspect_ratio
                or ""
            )
            image_ratio: Literal["9:16", "16:9", "1:1"] | None = (
                cast(Literal["9:16", "16:9", "1:1"], raw_ratio)
                if raw_ratio in {"9:16", "16:9", "1:1"}
                else None
            )
            if image_ratio is None:
                raise ValidationAppError(
                    "unified image request has an unsupported aspect ratio",
                    details={"code": "ASPECT_RATIO_UNSUPPORTED", "aspect_ratio": raw_ratio},
                )
            image_size = (
                str(effective_opts["size"]) if effective_opts.get("size") is not None else None
            )
            image_seed: int | None = None
            if effective_opts.get("seed") is not None:
                try:
                    image_seed = int(str(effective_opts["seed"]))
                except (ValueError, TypeError) as exc:
                    raise ValidationAppError(
                        "invalid image seed",
                        details={"code": "MODEL_OPTION_INVALID", "option": "seed"},
                    ) from exc
            image_intent = ImageGenerationIntent(
                prompt=prompt,
                size=image_size,
                aspect_ratio=image_ratio,
                seed=image_seed,
                reference_artifact_ids=[
                    reference.artifact_id
                    for reference in workbench_planned_references
                    if reference.role == "reference_image"
                    and reference.artifact_id is not None
                    and reference.delivery != "unsupported"
                ]
                if workbench_plan is not None
                else [reference_uuid]
                if reference_uuid is not None
                else [],
                reference_fingerprint=(
                    workbench_image_reference.fingerprint
                    if workbench_image_reference is not None
                    else hashlib.sha256(canonical_image_bytes).hexdigest()
                    if canonical_image_bytes is not None
                    else None
                ),
                reference_mime=(
                    workbench_image_reference.mime_type
                    if workbench_image_reference is not None
                    else str(snap.get("canonical_mime_type") or "image/png")
                ),
                mode_id=workbench_plan.mode_id if workbench_plan is not None else None,
                selection=ModelSelectionIntent(
                    mode="explicit_binding",
                    model_binding_id=frozen_binding_id,
                ),
            )
    else:
        if not (text_video or reference_video or last_frame_video):
            first_frame = await approved_first_frame_for_video(session, video_run=run)
            try:
                frame_bytes = await obj_store.get_bytes(object_key=first_frame.object_key)
            except Exception:
                frame_bytes = None
            if not frame_bytes:
                raise ValidationAppError(
                    "UPSTREAM_ARTIFACT_MISSING: approved first-frame bytes "
                    "unavailable for video I2V"
                )
        if isinstance(canonical_intent, VideoGenerationIntentV1):
            video_intent = canonical_intent
            planned_first = next(
                (ref for ref in video_intent.references if ref.role == "first_frame"), None
            )
            if planned_first is not None and (
                first_frame is None or planned_first.artifact_id != first_frame.id
            ):
                raise ValidationAppError(
                    "Frozen first frame differs from the Formal snapshot",
                    details={"code": "FORMAL_KEYFRAME_SNAPSHOT_MISMATCH"},
                )
        else:
            raw_duration = effective_opts.get("duration_seconds")
            if raw_duration is None:
                raw_duration = snap.get("duration_seconds")
            try:
                parsed_duration = float(str(raw_duration))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValidationAppError(
                    "unified video request has no valid duration",
                    details={"code": "DURATION_REQUIRED"},
                ) from exc
            if (
                isinstance(raw_duration, bool)
                or not math.isfinite(parsed_duration)
                or parsed_duration <= 0
                or not parsed_duration.is_integer()
            ):
                raise ValidationAppError(
                    "unified video duration cannot be rounded or silently substituted",
                    details={"code": "MODEL_DURATION_UNSUPPORTED"},
                )
            duration_seconds = int(parsed_duration)
            raw_ratio = str(
                effective_opts.get("aspect_ratio")
                or snap.get("aspect_ratio")
                or project.aspect_ratio
                or ""
            )
            video_ratio: Literal["9:16", "16:9"] | None = (
                "9:16" if raw_ratio == "9:16" else "16:9" if raw_ratio == "16:9" else None
            )
            if video_ratio is None:
                raise ValidationAppError(
                    "unified video request has an unsupported aspect ratio",
                    details={"code": "ASPECT_RATIO_UNSUPPORTED", "aspect_ratio": raw_ratio},
                )
            video_resolution = (
                str(effective_opts["resolution"])
                if effective_opts.get("resolution") is not None
                else None
            )
            video_audio = (
                bool(effective_opts["generate_audio"])
                if effective_opts.get("generate_audio") is not None
                else None
            )
            video_seed: int | None = None
            if effective_opts.get("seed") is not None:
                try:
                    video_seed = int(str(effective_opts["seed"]))
                except (ValueError, TypeError) as exc:
                    raise ValidationAppError(
                        "invalid video seed",
                        details={"code": "MODEL_OPTION_INVALID", "option": "seed"},
                    ) from exc
            planned_video_references = [
                reference
                for reference in workbench_planned_references
                if reference.artifact_id is not None
                and reference.role is not None
                and reference.delivery != "unsupported"
            ]
            planned_first_frame = next(
                (
                    reference
                    for reference in planned_video_references
                    if reference.role == "first_frame"
                ),
                None,
            )
            if planned_first_frame is not None and (
                first_frame is None or planned_first_frame.artifact_id != first_frame.id
            ):
                raise ValidationAppError(
                    "frozen Workbench first_frame does not match the formal keyframe",
                    details={"code": "FORMAL_KEYFRAME_SNAPSHOT_MISMATCH"},
                )
            intent_references = [
                ArtifactReferenceIntent(
                    artifact_id=cast(UUID, reference.artifact_id),
                    role=cast(
                        Literal[
                            "first_frame",
                            "last_frame",
                            "reference_image",
                            "reference_video",
                            "reference_audio",
                        ],
                        reference.role,
                    ),
                    required=True,
                )
                for reference in planned_video_references
            ]
            if not intent_references and not (text_video or reference_video or last_frame_video):
                assert first_frame is not None
                intent_references = [
                    ArtifactReferenceIntent(
                        artifact_id=first_frame.id,
                        role="first_frame",
                        required=True,
                    )
                ]
            video_mode_id = "first_frame"
            if text_video:
                video_mode_id = "text_to_video"
            elif reference_video:
                video_mode_id = "omni_reference"
            elif last_frame_video:
                video_mode_id = "last_frame"
            elif first_last_video:
                video_mode_id = "first_last_frame"
            video_intent = VideoGenerationIntentV1(
                prompt=prompt,
                mode_id=video_mode_id,
                output=VideoOutputIntent(
                    aspect_ratio=video_ratio,
                    duration_seconds=duration_seconds,
                    resolution=video_resolution,
                    generate_audio=video_audio,
                    seed=video_seed,
                ),
                references=intent_references,
                selection=ModelSelectionIntent(
                    mode="explicit_binding",
                    model_binding_id=frozen_binding_id,
                ),
            )

    raw_frozen_selection = (
        op.selection_plan
        if op is not None and isinstance(op.selection_plan, dict)
        else snap.get("selection_plan")
    )
    if frozen_identity is not None:
        if not isinstance(raw_frozen_selection, dict):
            raise ValidationAppError(
                "frozen execution selection is missing",
                details={"code": "EXECUTION_IDENTITY_INVALID"},
            )
        selection_snapshot = json.loads(json.dumps(raw_frozen_selection))
        raw_resolution = selection_snapshot.get("execution_model_resolution")
        try:
            frozen_resolution = ExecutionModelResolution.model_validate(raw_resolution)
        except (TypeError, ValueError) as exc:
            raise ValidationAppError(
                "frozen model resolution is invalid",
                details={"code": "EXECUTION_IDENTITY_INVALID"},
            ) from exc
        if (
            frozen_resolution.provider_model_binding_id != frozen_identity.provider_model_binding_id
            or frozen_resolution.resolved_model_id != frozen_identity.resolved_model
            or frozen_resolution.manifest_hash != frozen_identity.manifest_hash
            or frozen_resolution.invoke_model_value != frozen_identity.invoke_model_value
        ):
            raise ValidationAppError(
                "frozen model resolution does not match execution identity",
                details={"code": "EXECUTION_IDENTITY_MISMATCH"},
            )
        resolved = await ProviderRuntimeResolver(session).resolve_runtime_for_identity(
            identity=frozen_identity,
            workspace_id=project.workspace_id,
            operation=op,
        )
        if (
            resolved.binding is None
            or resolved.catalog_entry is None
            or resolved.invoke_model_value is None
        ):
            raise ValidationAppError(
                "frozen runtime resolution returned incomplete identity",
                details={"code": "EXECUTION_IDENTITY_MODEL_UNAVAILABLE"},
            )
        connection = resolved.connection
        binding = resolved.binding
        entry = resolved.catalog_entry
        invoke_model_value = resolved.invoke_model_value
        connection_revision = await session.get(
            ProviderConnectionRevision,
            frozen_identity.connection_revision_id,
        )
        if (
            connection_revision is None
            or connection_revision.connection_id != frozen_identity.connection_id
            or connection_revision.credential_revision_id != frozen_identity.credential_revision_id
        ):
            raise ValidationAppError(
                "frozen provider connection revision is unavailable",
                details={"code": "EXECUTION_IDENTITY_REVISION_UNAVAILABLE"},
            )
        if (
            resolved.manifest_hash != frozen_identity.manifest_hash
            or resolved.invoke_model_value != frozen_identity.invoke_model_value
        ):
            raise ValidationAppError(
                "runtime resolution changed the frozen execution identity",
                details={"code": "EXECUTION_IDENTITY_MISMATCH"},
            )
        provider_type = connection.provider_type
        protocol_profile = connection.protocol_profile
        runtime = resolved.runtime
        plan = SimpleNamespace(
            model_binding_id=frozen_identity.provider_model_binding_id,
            provider_type=provider_type,
            protocol_profile=protocol_profile,
            catalog_entry_id=frozen_identity.catalog_entry_id,
            model_id=frozen_identity.resolved_model,
            invoke_model_value=frozen_identity.invoke_model_value,
            connection_id=frozen_identity.connection_id,
            execution_model_resolution=frozen_resolution,
            mode_id=frozen_identity.mode_id,
            manifest_hash=frozen_identity.manifest_hash,
        )
    else:
        if workbench_plan is not None:
            # P4 Workbench plans are already frozen at queue time.  Their
            # ExecutionModelResolution and connection/credential revision
            # must be consumed verbatim; re-running ModelSelectionService
            # here could silently observe a newer profile binding.
            frozen_resolution = workbench_plan.resolved_model
            if (
                frozen_resolution.status != "RESOLVED"
                or frozen_resolution.provider_model_binding_id is None
                or frozen_resolution.provider_connection_id is None
                or frozen_resolution.catalog_entry_id is None
                or frozen_resolution.provider_connection_revision_id is None
                or workbench_plan.connection_revision_id
                != frozen_resolution.provider_connection_revision_id
                or workbench_plan.credential_revision_id != frozen_resolution.credential_revision_id
            ):
                raise ValidationAppError(
                    "professional workbench plan has incomplete frozen identity",
                    details={"code": "EXECUTION_IDENTITY_INVALID"},
                )
            if (
                frozen_binding_id is not None
                and frozen_resolution.provider_model_binding_id != frozen_binding_id
            ):
                raise ValidationAppError(
                    "professional workbench plan changed its model binding",
                    details={"code": "MODEL_BINDING_SNAPSHOT_MISMATCH"},
                )
            connection = await session.get(
                ProviderConnection, frozen_resolution.provider_connection_id
            )
            binding = await session.get(
                ProviderModelBinding, frozen_resolution.provider_model_binding_id
            )
            entry = await session.get(ModelCatalogEntry, frozen_resolution.catalog_entry_id)
            if connection is None or binding is None or entry is None:
                raise ValidationAppError(
                    "professional workbench plan references missing identity",
                    details={"code": "MODEL_BINDING_MISSING"},
                )
            if (
                connection.workspace_id != project.workspace_id
                or binding.workspace_id != project.workspace_id
                or binding.connection_id != connection.id
                or connection.enabled is not True
            ):
                raise ValidationAppError(
                    "professional workbench provider identity is unavailable",
                    details={"code": "MODEL_RUNTIME_IDENTITY_INVALID"},
                )
            provider_type = connection.provider_type
            protocol_profile = connection.protocol_profile
            invoke_model_value = binding.invoke_model_value
            if (
                invoke_model_value is None
                or frozen_resolution.resolved_model_id is None
                or frozen_resolution.manifest_hash is None
                or frozen_resolution.model_revision is None
                or frozen_resolution.provider_connection_id != connection.id
                or frozen_resolution.invoke_model_value != invoke_model_value
                or frozen_resolution.resolved_model_id
                != f"{connection.provider_type}/{binding.model_id}"
                or frozen_resolution.manifest_hash != entry.contract_manifest_hash
                or frozen_resolution.model_revision != entry.model_revision
            ):
                raise ValidationAppError(
                    "professional workbench model identity is unavailable",
                    details={"code": "MODEL_RUNTIME_IDENTITY_INVALID"},
                )
            connection_revision = await session.get(
                ProviderConnectionRevision,
                frozen_resolution.provider_connection_revision_id,
            )
            if (
                connection_revision is None
                or connection_revision.connection_id != connection.id
                or connection_revision.provider_type != connection.provider_type
                or connection_revision.protocol_profile != connection.protocol_profile
                or connection_revision.credential_revision_id
                != frozen_resolution.credential_revision_id
            ):
                raise ValidationAppError(
                    "professional workbench connection revision is unavailable",
                    details={"code": "EXECUTION_IDENTITY_REVISION_UNAVAILABLE"},
                )
            resolved = await ProviderRuntimeResolver(session).resolve_runtime_for_resolution(
                resolution=frozen_resolution,
                workspace_id=project.workspace_id,
                connection_revision_id=connection_revision.id,
                credential_revision_id=connection_revision.credential_revision_id,
            )
            if (
                resolved.binding is None
                or resolved.catalog_entry is None
                or resolved.invoke_model_value is None
            ):
                raise ValidationAppError(
                    "professional workbench runtime resolution is incomplete",
                    details={"code": "MODEL_RUNTIME_IDENTITY_INVALID"},
                )
            connection = resolved.connection
            binding = resolved.binding
            entry = resolved.catalog_entry
            invoke_model_value = resolved.invoke_model_value
            runtime = resolved.runtime
            provider_type = connection.provider_type
            protocol_profile = connection.protocol_profile
            plan = SelectionPlan(
                intent_hash=workbench_plan.plan_fingerprint or "",
                purpose="keyframe" if node_type == "keyframe" else "video",
                mode=workbench_plan.mode_id,
                mode_id=workbench_plan.mode_id,
                model_binding_id=frozen_resolution.provider_model_binding_id,
                provider_type=provider_type,
                protocol_profile=protocol_profile,
                catalog_entry_id=frozen_resolution.catalog_entry_id,
                model_id=binding.model_id,
                invoke_model_value=invoke_model_value,
                connection_id=connection.id,
                execution_model_resolution=frozen_resolution,
                manifest_hash=frozen_resolution.manifest_hash,
                compiled_by=entry.catalog_source,
            )
            raw_frozen_selection = snap.get("selection_plan")
            if not isinstance(raw_frozen_selection, dict):
                raise ValidationAppError(
                    "professional workbench selection snapshot is missing",
                    details={"code": "EXECUTION_IDENTITY_INVALID"},
                )
            selection_snapshot = json.loads(json.dumps(raw_frozen_selection))
            selection_snapshot["execution_model_resolution"] = frozen_resolution.model_dump(
                mode="json"
            )
        else:
            # Experiment graphs defer upstream artifacts, but freeze the same
            # model/connection/credential identity at acceptance. Never select
            # a model or current connection revision in the worker.
            frozen_resolution = ExecutionModelResolution.model_validate(
                snap.get("execution_model_resolution")
            )
            if frozen_resolution.status != "RESOLVED":
                raise ValidationAppError("Frozen model resolution is unavailable")
            if frozen_resolution.provider_model_binding_id != frozen_binding_id:
                raise ValidationAppError("Frozen model binding identity differs")
            connection = await session.get(
                ProviderConnection,
                frozen_resolution.provider_connection_id,
            )
            binding = await session.get(
                ProviderModelBinding,
                frozen_resolution.provider_model_binding_id,
            )
            entry = await session.get(ModelCatalogEntry, frozen_resolution.catalog_entry_id)
            if connection is None or binding is None or entry is None:
                raise ValidationAppError("Frozen model identity is unavailable")
            from app.providers.eligibility import evaluate_candidate

            evaluation = await evaluate_candidate(
                session,
                binding=binding,
                connection=connection,
                catalog_entry=entry,
                operation="image.generate" if node_type == "keyframe" else "video.generate",
            )
            if not evaluation.eligible:
                raise ValidationAppError(
                    "Frozen model is no longer eligible",
                    details={"issues": [issue.code for issue in evaluation.issues]},
                )
            resolved = await ProviderRuntimeResolver(session).resolve_runtime_for_resolution(
                resolution=frozen_resolution,
                workspace_id=project.workspace_id,
            )
            connection_revision = await session.get(
                ProviderConnectionRevision,
                frozen_resolution.provider_connection_revision_id,
            )
            if connection_revision is None:
                raise ValidationAppError("Frozen connection revision is unavailable")
            plan = SelectionPlan(
                intent_hash=run.input_hash,
                purpose="keyframe" if node_type == "keyframe" else "video",
                mode="explicit_binding",
                mode_id=frozen_resolution.mode_id or "explicit_binding",
                model_binding_id=binding.id,
                connection_id=connection.id,
                provider_type=connection.provider_type,
                protocol_profile=connection.protocol_profile,
                catalog_entry_id=entry.id,
                model_id=frozen_resolution.resolved_model_id,
                invoke_model_value=frozen_resolution.invoke_model_value,
                execution_model_resolution=frozen_resolution,
                manifest_hash=frozen_resolution.manifest_hash,
            )
            selection_snapshot = json.loads(json.dumps(asdict(plan), default=str))
            selection_snapshot["execution_model_resolution"] = frozen_resolution.model_dump(
                mode="json"
            )
            invoke_model_value = plan.invoke_model_value
            provider_type = plan.provider_type
            protocol_profile = plan.protocol_profile

    if frozen_identity is None:
        snap = {
            **snap,
            "model_binding_id": str(plan.model_binding_id),
            "execution_model_resolution": plan.execution_model_resolution.model_dump(mode="json"),
            "selection_plan": selection_snapshot,
        }
        run.input_snapshot = snap
        await session.flush()
    manifest = ModelCapabilityManifest.model_validate(entry.capability_manifest_json)
    # Dispatch-time multi-subject fail-closed gate (G-WF-05 / G-WF-06).
    # The keyframe must not be submitted when the shot's frozen participation
    # plan carries more visible controlled subjects than this model's catalog
    # manifest can bind as reference images.  A silent single-reference POST
    # would prove only character A survived (the banned "只发角色 A 后宣称
    # multi-character PASS" outcome).  Planning surfaces are advisory; this is
    # the authoritative boundary and it raises before any Provider request.
    # The frozen plan lives in ``Shot.director_state``; we read it here, not
    # from the snapshot, because the snapshot is deliberately minimized.
    if node_type == "keyframe":
        from app.assets.models import Shot as _ShotModel
        from app.contracts.reference_capability import dispatch_capability_gate

        participation_snapshot: Mapping[str, object] = {}
        raw_shot_id = snap.get("shot_id")
        if isinstance(raw_shot_id, str) and raw_shot_id:
            try:
                shot_row = await session.get(_ShotModel, UUID(raw_shot_id))
            except (ValueError, TypeError):
                # A non-UUID (or missing) shot id means the run is not backed
                # by a real shot with a participation plan; there is nothing to
                # gate, so dispatch proceeds exactly as before.
                shot_row = None
            if shot_row is not None:
                participation_snapshot = shot_row.director_state or {}
        gate = dispatch_capability_gate(
            snapshot=participation_snapshot,
            operations=cast(Mapping[str, object], manifest.operations),
        )
        if gate is not None:
            await _commit_terminal_failure(
                session,
                run=run,
                error_code="MULTI_SUBJECT_UNSUPPORTED",
                error_summary=gate.reason,
            )
            raise ValidationAppError(
                f"MULTI_SUBJECT_UNSUPPORTED: {gate.reason}",
                details={
                    "code": "MULTI_SUBJECT_UNSUPPORTED",
                    "required_subject_references": gate.required_subject_references,
                    "max_subject_references": gate.max_subject_references,
                },
            )
    compiled: CompiledImageRequest | CompiledVideoRequest
    identity_references: list[ExecutionIdentityReference] = []
    reference_authority: ReferenceDeliveryAuthority | None = None

    async def _authority_for(transport: str | None) -> ReferenceDeliveryAuthority | None:
        nonlocal reference_authority
        if transport != "public_url":
            return None
        if connection_revision is None:
            raise ValidationAppError(
                "引用地址缺少冻结连接修订",
                details={"code": "EXECUTION_IDENTITY_REVISION_UNAVAILABLE"},
            )
        if reference_authority is None:
            reference_authority = await freeze_reference_authority(
                session, project=project, binding_id=binding.id,
                connection_revision_id=connection_revision.id,
                production_purpose="image_generation" if node_type == "keyframe"
                else "video_generation",
                frozen_egress=snap.get("egress"),
            )
        return reference_authority

    async def _load_workbench_reference(
        reference: Any,
        *,
        existing_artifact: Artifact | None = None,
        existing_bytes: bytes | None = None,
        reference_transport: str | None = None,
    ) -> ResolvedReference:
        """Load one frozen Workbench artifact for the existing compiler.

        The plan has already validated project/asset lineage.  At the
        worker boundary we additionally verify the immutable storage hash
        before handing bytes/URL transport to the provider adapter, so a
        later Asset/Binding change cannot alter a queued run.
        """

        artifact_id = getattr(reference, "artifact_id", None)
        role = getattr(reference, "role", None)
        if artifact_id is None or not isinstance(role, str) or not role:
            raise ValidationAppError(
                "frozen Workbench reference identity is incomplete",
                details={"code": "REFERENCE_IDENTITY_INVALID"},
            )
        artifact = existing_artifact or await session.get(Artifact, artifact_id)
        if (
            artifact is None
            or artifact.project_id != project.id
            or artifact.storage_state != "available"
            or artifact.deleted_at is not None
        ):
            raise ValidationAppError(
                "frozen Workbench reference artifact is unavailable",
                details={"code": "REFERENCE_ARTIFACT_REQUIRED"},
            )
        frozen_mime = getattr(reference, "mime_type", None)
        frozen_fingerprint = getattr(reference, "fingerprint", None)
        if frozen_mime and frozen_mime != artifact.mime_type:
            raise ValidationAppError(
                "frozen Workbench reference MIME does not match the artifact",
                details={"code": "REFERENCE_METADATA_MISMATCH"},
            )
        if frozen_fingerprint and frozen_fingerprint != artifact.content_hash:
            raise ValidationAppError(
                "frozen Workbench reference fingerprint does not match the artifact",
                details={"code": "REFERENCE_METADATA_MISMATCH"},
            )
        content_bytes: bytes | None = None
        content_bytes = existing_bytes if artifact.id == artifact_id else None
        if content_bytes is None:
            try:
                content_bytes = await obj_store.get_bytes(object_key=artifact.object_key)
            except Exception as exc:
                raise ValidationAppError(
                    "frozen Workbench reference bytes are unavailable",
                    details={"code": "REFERENCE_ARTIFACT_REQUIRED"},
                ) from exc
        if not content_bytes or hashlib.sha256(content_bytes).hexdigest() != artifact.content_hash:
            raise ValidationAppError(
                "frozen Workbench reference hash mismatch",
                details={"code": "ARTIFACT_HASH_MISMATCH"},
            )
        return await _unified_resolved_reference(
            session,
            project=project,
            run=run,
            role=role,
            artifact=artifact,
            content_bytes=content_bytes,
            mime_type=str(getattr(reference, "mime_type", None) or artifact.mime_type),
            fingerprint=str(getattr(reference, "fingerprint", None) or artifact.content_hash),
            provider_type=provider_type,
            reference_transport=reference_transport,
            reference_authority=await _authority_for(reference_transport),
            publication_id=getattr(reference, "publication_id", None),
            publication_item_id=getattr(reference, "publication_item_id", None),
            public_asset_link_id=getattr(reference, "public_asset_link_id", None),
        )

    if node_type == "keyframe":
        image_compiler = resolved.image_compiler
        if image_compiler is None:
            raise ValidationAppError("unified plugin has no image compiler")
        assert image_intent is not None
        # The delivery layer hands the compiler the transport it declares for
        # this catalog revision (bytes vs signed public URL).
        image_reference_transport = runtime_reference_transport(image_compiler, manifest)
        refs: list[ResolvedReference] = []
        if workbench_planned_references:
            refs = [
                await _load_workbench_reference(
                    reference,
                    reference_transport=image_reference_transport,
                )
                for reference in workbench_planned_references
                if reference.delivery != "unsupported"
            ]
        elif has_canonical_binding and canonical_image_bytes is not None:
            refs.append(
                await _unified_resolved_reference(
                    session,
                    project=project,
                    run=run,
                    role="reference_image",
                    artifact=canonical_artifact,
                    content_bytes=canonical_image_bytes,
                    mime_type=str(snap.get("canonical_mime_type") or "image/png"),
                    fingerprint=hashlib.sha256(canonical_image_bytes).hexdigest(),
                    provider_type=provider_type,
                    reference_transport=image_reference_transport,
                    reference_authority=await _authority_for(image_reference_transport),
                )
            )
        identity_references = [
            ExecutionIdentityReference(
                role=reference.role,
                artifact_id=reference.artifact_id,
                mime_type=reference.mime_type,
                fingerprint=reference.fingerprint,
            )
            for reference in refs
        ]
        image_operation = manifest.operations.get("image.generate")
        if image_operation is not None and image_operation.input_contracts:
            try:
                selected_contract = select_workbench_contract(
                    operation=image_operation,
                    media_kind="image",
                    references=[(ref.role, ref.mime_type) for ref in refs],
                    ui_mode_id=image_intent.mode_id,
                )
            except ValueError as exc:
                raise ValidationAppError(
                    str(exc), details={"code": "MODEL_INPUT_COMBINATION_UNSUPPORTED"}
                ) from exc
            applied_policy = selected_contract.policy
            if (
                workbench_plan is not None
                and (workbench_plan.input_contract_id or workbench_plan.mode_id)
                != selected_contract.contract_id
            ):
                raise ValidationAppError(
                    "frozen Workbench input contract does not match resolved references",
                    details={"code": "EXECUTION_PLAN_INVALID"},
                )
            compiled = await cast(Any, image_compiler).compile(
                image_intent,
                manifest,
                refs,
                invoke_model_value=invoke_model_value,
                policy=selected_contract.policy,
            )
        else:
            compiled = await image_compiler.compile(
                image_intent,
                manifest,
                refs,
                invoke_model_value=invoke_model_value,
            )
    else:
        assert video_intent is not None
        video_compiler = resolved.video_compiler
        if video_compiler is None:
            raise ValidationAppError("unified plugin has no video compiler")
        video_reference_transport = runtime_reference_transport(video_compiler, manifest)
        if (
            first_last_video and snap.get("planned_execution") is not None
            and before_planned_dispatch is None
        ):
            raise ValidationAppError(
                "媒体任务没有可用的方案授权检查",
                details={"code": "PLANNED_EXECUTION_UNAVAILABLE"},
            )
        if (
            (first_last_video or reference_video and video_reference_transport != "bytes")
            and snap.get("planned_execution") is not None and before_planned_dispatch is not None
        ):
            # A fixed-image or saved-frame film plan never authorizes URL delivery.
            # Consult its bound proof before resolving or signing any reference.
            context_proof = await before_planned_dispatch(session, run)
            planned_dispatch_checked = True
            if video_reference_transport != "bytes" and context_proof is not None and (
                context_proof.generation.pinned_image_references
                or context_proof.generation.reference_scope is not None
                and context_proof.generation.reference_scope.last_frame is not None
            ):
                raise ValidationAppError(
                    "固定参考图的字节传输合同已变更，须重新预览。",
                    details={"code": "COMPLETE_FILM_REFERENCE_TRANSPORT_UNSUPPORTED"},
                )
        if text_video and workbench_planned_references:
            raise ValidationAppError("text_to_video cannot carry artifact references")
        if reference_video and not workbench_planned_references:
            raise ValidationAppError("Ref2VA requires frozen artifact references")
        if last_frame_video and not workbench_planned_references:
            raise ValidationAppError("last-frame video requires a frozen last frame")
        if workbench_planned_references:
            video_references = [
                await _load_workbench_reference(
                    reference,
                    reference_transport=video_reference_transport,
                    existing_artifact=first_frame
                    if first_frame is not None and reference.artifact_id == first_frame.id
                    else None,
                    existing_bytes=frame_bytes
                    if first_frame is not None and reference.artifact_id == first_frame.id
                    else None,
                )
                for reference in workbench_planned_references
                if reference.delivery != "unsupported"
            ]
        elif text_video:
            video_references = []
        else:
            # Historical unified runs without a P4 plan retain the formal
            # first-frame path exactly as before.
            assert first_frame is not None and frame_bytes is not None
            video_references = [
                await _unified_resolved_reference(
                    session,
                    project=project,
                    run=run,
                    role="first_frame",
                    artifact=first_frame,
                    content_bytes=frame_bytes,
                    mime_type=first_frame.mime_type or "image/png",
                    fingerprint=first_frame.content_hash,
                    provider_type=provider_type,
                    reference_transport=video_reference_transport,
                    reference_authority=await _authority_for(video_reference_transport),
                )
            ]
        identity_references = [
            ExecutionIdentityReference(
                role=reference.role,
                artifact_id=reference.artifact_id,
                mime_type=reference.mime_type,
                fingerprint=reference.fingerprint,
            )
            for reference in video_references
        ]
        video_operation = manifest.operations.get("video.generate")
        if video_operation is not None and video_operation.input_contracts:
            try:
                selected_contract = select_workbench_contract(
                    operation=video_operation,
                    media_kind="video",
                    references=[(ref.role, ref.mime_type) for ref in video_references],
                    ui_mode_id=video_intent.mode_id,
                )
            except ValueError as exc:
                raise ValidationAppError(
                    str(exc), details={"code": "MODEL_INPUT_COMBINATION_UNSUPPORTED"}
                ) from exc
            applied_policy = selected_contract.policy
            if (
                workbench_plan is not None
                and (workbench_plan.input_contract_id or workbench_plan.mode_id)
                != selected_contract.contract_id
            ):
                raise ValidationAppError(
                    "frozen Workbench input contract does not match resolved references",
                    details={"code": "EXECUTION_PLAN_INVALID"},
                )
            compiled = await cast(Any, video_compiler).compile(
                video_intent,
                manifest,
                video_references,
                invoke_model_value=invoke_model_value,
                policy=selected_contract.policy,
            )
        else:
            compiled = await video_compiler.compile(
                video_intent,
                manifest,
                video_references,
                invoke_model_value=invoke_model_value,
            )

    verified_wire = None
    if workbench_plan is not None:
        expected_wire = snap.get("confirmed_compiler_wire_fingerprint")
        if snap.get("professional_unified") is True and not (
            isinstance(expected_wire, str) and len(expected_wire) == 64
        ):
            raise ValidationAppError(
                "Professional execution is missing its user-confirmed Compiler proof",
                details={"code": "COMPILER_WIRE_CONFIRMATION_REQUIRED"},
            )
        if expected_wire is not None:
            runtime_refs = refs if node_type == "keyframe" else video_references
            try:
                compiled_wire_hash, _redacted = compiled_wire_evidence(compiled, runtime_refs)
            except ValueError as exc:
                raise ValidationAppError(
                    "Provider compiler produced unbound transport data",
                    details={"code": "COMPILER_WIRE_PREVIEW_MISMATCH"},
                ) from exc
            if compiled_wire_hash != expected_wire:
                raise ValidationAppError(
                    "Provider compiler wire changed after user confirmation",
                    details={"code": "COMPILER_WIRE_FINGERPRINT_MISMATCH"},
                )
            verified_wire = compiled_wire_hash

    if workbench_planned_references:
        expected_reference_ids = [
            reference.artifact_id
            for reference in workbench_planned_references
            if reference.delivery != "unsupported" and reference.artifact_id is not None
        ]
        if list(compiled.reference_artifact_ids) != expected_reference_ids:
            raise ValidationAppError(
                "Provider compiler did not preserve the frozen Workbench references",
                details={"code": "REFERENCE_COMPILER_MISMATCH"},
            )

    kind = node_type
    fingerprint = hashlib.sha256(
        f"{kind}:{prompt}:{compiled.model_dump_json()}".encode()
    ).hexdigest()
    prompt_fingerprint = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    requested_options: dict[str, JsonValue] = (
        {
            "size": image_intent.size,
            "aspect_ratio": image_intent.aspect_ratio,
            "seed": image_intent.seed,
        }
        if image_intent is not None
        else video_intent.output.model_dump(mode="json")
        if video_intent is not None
        else {}
    )
    try:
        effective_options, option_changes = compiled_generation_evidence(compiled)
    except ValueError as exc:
        raise ValidationAppError(
            "Compiler option evidence is invalid",
            details={"code": "COMPILER_TRANSLATION_EVIDENCE_INVALID"},
        ) from exc
    uncompiled = uncompiled_requested_options(requested_options, effective_options, option_changes)
    if uncompiled:
        raise ValidationAppError(
            "Requested options did not reach the compiler Wire",
            details={"code": "MODEL_OPTION_NOT_COMPILED", "options": uncompiled},
        )
    effective_request = {
        "operation": compiled.operation,
        "model_id": compiled.model_id,
        "prompt_fingerprint": prompt_fingerprint,
        "common_options": effective_options,
        "reference_artifact_ids": [str(value) for value in compiled.reference_artifact_ids],
        "reference_fingerprints": list(compiled.reference_fingerprints),
    }
    transformations = [item.model_dump(mode="json") for item in option_changes]
    translation_report = {
        "requested_options": requested_options,
        "effective_options": effective_options,
        "transformations": transformations,
        "dropped_options": [],
        "warnings": [],
    }
    policy_snapshot = cast(
        dict[str, JsonValue],
        {
            "policy_id": "unified_media_mainchain_v1",
            "policy_kind": "formal_workbench_contract"
            if applied_policy
            else "explicit_legacy_binding",
            "allowed_operations": [compiled.operation],
            "allowed_contracts": sorted(applied_policy.allowed_contracts)
            if applied_policy
            else [plan.mode_id],
            "allowed_options": sorted(applied_policy.allowed_options)
            if applied_policy and applied_policy.allowed_options is not None
            else None,
            "requires_frozen_binding": True,
            "allow_model_fallback": False,
            "requires_explicit_user_create": True,
        },
    )
    execution_contract = freeze_execution_contract(
        provider_type=compiled.provider_type,
        protocol_profile=compiled.protocol_profile,
        product_policy=policy_snapshot,
    )
    if frozen_identity is None:
        identity = ExecutionIdentitySnapshot(
            requested_model=(plan.execution_model_resolution.requested_model_id or plan.model_id),
            resolved_model=(
                plan.execution_model_resolution.resolved_model_id
                or plan.model_id
                or invoke_model_value
            ),
            resolution_source=plan.execution_model_resolution.source,
            provider_model_binding_id=binding.id,
            catalog_entry_id=entry.id,
            model_revision=entry.model_revision,
            manifest_hash=entry.contract_manifest_hash,
            invoke_model_value=invoke_model_value,
            connection_id=connection.id,
            connection_revision_id=connection_revision.id,
            credential_revision_id=connection_revision.credential_revision_id,
            capability=plan.execution_model_resolution.capability.value,
            mode_id=plan.mode_id,
            effective_options=effective_options,
            resolved_references=identity_references,
            translation_report=cast(dict[str, JsonValue], translation_report),
            request_fingerprint=fingerprint,
            execution_contract=execution_contract,
        )
        # The selection resolver above is allowed to inspect mutable
        # configuration, but the network boundary must consume the exact
        # immutable revision captured in the identity.  Rebuild the
        # runtime from that identity before persisting submission_started
        # so an endpoint/credential update between selection and submit
        # cannot change the first Provider request.
        resolved = await ProviderRuntimeResolver(session).resolve_runtime_for_identity(
            identity=identity,
            workspace_id=project.workspace_id,
        )
        runtime = resolved.runtime
        connection = resolved.connection
        binding = resolved.binding
        entry = resolved.catalog_entry
        if binding is None or entry is None:
            raise ValidationAppError(
                "frozen runtime resolution returned incomplete identity",
                details={"code": "EXECUTION_IDENTITY_MODEL_UNAVAILABLE"},
            )
    else:
        candidate_identity = ExecutionIdentitySnapshot(
            requested_model=frozen_identity.requested_model,
            resolved_model=frozen_identity.resolved_model,
            resolution_source=frozen_identity.resolution_source,
            provider_model_binding_id=frozen_identity.provider_model_binding_id,
            catalog_entry_id=frozen_identity.catalog_entry_id,
            model_revision=frozen_identity.model_revision,
            manifest_hash=frozen_identity.manifest_hash,
            invoke_model_value=frozen_identity.invoke_model_value,
            connection_id=frozen_identity.connection_id,
            connection_revision_id=frozen_identity.connection_revision_id,
            credential_revision_id=frozen_identity.credential_revision_id,
            capability=frozen_identity.capability,
            mode_id=frozen_identity.mode_id,
            effective_options=effective_options,
            resolved_references=identity_references,
            translation_report=cast(dict[str, JsonValue], translation_report),
            request_fingerprint=fingerprint,
            execution_contract=execution_contract,
        )
        if candidate_identity != frozen_identity:
            raise ValidationAppError(
                "retry changed its frozen execution identity",
                details={"code": "EXECUTION_IDENTITY_MISMATCH"},
            )
        identity = frozen_identity
    if connection_revision is None:
        raise ValidationAppError(
            "unified execution has no frozen provider connection revision",
            details={"code": "EXECUTION_IDENTITY_REVISION_UNAVAILABLE"},
        )
    identity_json = identity.model_dump(mode="json")
    # The compiler's actual referenced artifacts and actual binding determine the final admission.
    # Existing manual current-mode shot operations keep their historical input contract.
    # Planned production requires the approved destination for every new submission.
    from app.production.media_egress import require_media_egress

    if before_planned_dispatch is not None:
        # Follow Project → Run → destination/source locks without a lock upgrade.
        # The operation marker is the last durable action before the external POST.
        if not planned_dispatch_checked:
            context_proof = await before_planned_dispatch(session, run)
    elif snap.get("planned_execution") is not None:
        raise ValidationAppError(
            "媒体任务没有可用的方案授权检查",
            details={"code": "PLANNED_EXECUTION_UNAVAILABLE"},
        )
    story_proof = None
    if context_proof is None and workbench_plan is not None and workbench_plan.shot_id is not None:
        semantic = workbench_plan.semantic_intent
        # Only historical plans with neither a frozen source nor a versioned scene
        # had no authority call. A missing port must not skip checks for new work.
        if semantic.get(STORY_MEDIA_SOURCES) is not None or "scene_version" in semantic:
            if check_workbench_story_sources is None:
                raise ValidationAppError(
                    "无法核对制作正文的来源，未提交本次生成。",
                    details={"code": "CONTEXT_SOURCE_UNPROVEN"},
                )
            story_proof = await check_workbench_story_sources(
                session, project=project, actor_id=run.created_by,
                shot_id=workbench_plan.shot_id, semantic=semantic,
            )
    admission = await require_media_egress(
        session,
        project=project,
        binding_id=identity.provider_model_binding_id,
        purpose="video_generation" if node_type == "video" else "image_generation",
        artifact_ids=list(compiled.reference_artifact_ids),
        frozen=snap.get("egress"),
        legacy_current=not snap.get("asset_id") and snap.get("planned_execution") is None,
    )
    if (
        first_frame is not None
        and workbench_plan is not None
        and workbench_plan.shot_id is not None
    ):
        from app.production.review_gate import require_unrejected_first_frame

        # Egress holds Project FOR SHARE through submission_started. A decision
        # serialized before that marker applies to the exact queued frame, not the
        # current Formal pointer. Already sent/unknown operations bypass creation.
        await require_unrejected_first_frame(
            session, project_id=project.id, shot_id=workbench_plan.shot_id,
            artifact_id=first_frame.id,
        )
    await require_frozen_create_admission(session, identity)
    if reference_authority is not None:
        await admit_reference_delivery(session, project, reference_authority)
    resolved_ids = [ref.artifact_id for ref in identity.resolved_references]
    resolved_hashes = [ref.fingerprint for ref in identity.resolved_references]
    if (
        list(compiled.reference_artifact_ids) != resolved_ids
        or list(compiled.reference_fingerprints) != resolved_hashes
    ):
        raise ValidationAppError(
            "Provider compiler references differ from execution identity",
            details={"code": "REFERENCE_COMPILER_MISMATCH"},
        )
    source_grants = await freeze_media_production_sources(
        session, project_id=project.id, references=identity.resolved_references,
        allow_undeclared=admission.source_eligibility.status == "legacy_undeclared",
    )
    if (
        MEDIA_CONTEXT_SOURCE_EVIDENCE in snap
        or op is not None and MEDIA_CONTEXT_SOURCE_EVIDENCE in op.request_summary
    ):
        # The existing marker belongs to its original operation; never create it again.
        raise production_source_error()
    context_fields: dict[str, object] = {}
    context_evidence = None
    if context_proof is not None:
        if not isinstance(context_proof, PlannedMediaSourceProof) or op is not None or (
            sum(len(grant.source_revisions) for grant in context_proof.generation.context_sources)
            + sum(len(grant["source_revisions"]) for grant in source_grants) > 1024
        ):
            raise production_source_error()
        context_evidence = await _admit_media_context(
            run, proof=context_proof, identity=identity, admission=admission,
            verified_wire=verified_wire,
        )
    elif story_proof is not None:
        source_basis_hash, story_grants = story_proof
        if (
            op is not None or workbench_plan is None or workbench_plan.plan_fingerprint is None
            or snap.get("plan_fingerprint") != workbench_plan.plan_fingerprint
            or sum(len(grant.source_revisions) for grant in story_grants)
            + sum(len(grant["source_revisions"]) for grant in source_grants) > 1024
        ):
            raise production_source_error()
        context_evidence = MediaContextSourceEvidence(
            workbench_plan_fingerprint=workbench_plan.plan_fingerprint, node_run_id=run.id,
            source_basis_hash=source_basis_hash,
            execution_identity_hash=media_execution_hash(identity_json),
            egress=admission.model_dump(mode="json"), sources=story_grants,
        )
    if context_evidence is not None:
        context_fields[MEDIA_CONTEXT_SOURCE_EVIDENCE] = context_evidence.model_dump(
            mode="json", exclude_none=True,
        )
    if (
        op is not None
        and (PRODUCTION_SOURCE_GRANTS in run.input_snapshot
             or PRODUCTION_SOURCE_GRANTS in op.request_summary)
        and serialized_grants(media_completion_grants(run.input_snapshot, op.request_summary))
        != source_grants
    ):
        raise ValidationAppError(
            "Production source permission changed after confirmation",
            details={"code": "SOURCE_USE_BLOCKED"},
        )
    selection_snapshot["execution_identity"] = identity_json
    snap = {
        **snap,
        "execution_identity": identity_json,
        PRODUCTION_SOURCE_GRANTS: source_grants,
        **context_fields,
    }
    if frozen_identity is not None:
        snap["selection_plan"] = selection_snapshot
    run.input_snapshot = snap
    # Revalidate after request compilation, immediately before persisting
    # the submission marker and making the paid call.
    if op is None:
        op = ProviderOperation(
            node_run_id=run.id,
            attempt_no=run.attempt_no,
            purpose="primary",
            operation_kind=f"{node_type}.generate",
            actual_provider=provider_type,
            actual_model=invoke_model_value,
            protocol_profile=protocol_profile,
            request_fingerprint=fingerprint,
            status="submission_started",
            request_summary=normalize_request_summary(
                {
                    "kind": kind,
                    "egress_admission": admission.model_dump(mode="json"),
                    "execution_path": UNIFIED_PATH_VERSION,
                    "intent": (
                        image_intent.model_dump(mode="json")
                        if image_intent is not None
                        else video_intent.model_dump(mode="json")
                        if video_intent is not None
                        else {}
                    ),
                    "compiled_request": compiled.safe_request_summary,
                    "effective_request_redacted": effective_request,
                    "translation_report": translation_report,
                    "reference_artifact_ids": [
                        str(value) for value in compiled.reference_artifact_ids
                    ],
                    "reference_fingerprints": list(compiled.reference_fingerprints),
                    "frozen_model_binding_id": str(binding.id),
                    "provider_connection_revision_id": str(connection_revision.id),
                    "execution_identity": identity_json,
                    PRODUCTION_SOURCE_GRANTS: source_grants,
                    **context_fields,
                    "capability_manifest_hash": plan.manifest_hash,
                    "execution_model_resolution": plan.execution_model_resolution.model_dump(
                        mode="json"
                    ),
                }
            ),
            response_summary={},
            submitted_at=now,
            connection_id=connection.id,
            provider_connection_revision_id=connection_revision.id,
            credential_revision_id=connection_revision.credential_revision_id,
            model_binding_id=binding.id,
            catalog_entry_id=entry.id,
            capability_manifest_hash=plan.manifest_hash,
            selection_plan=selection_snapshot,
            execution_path_version=UNIFIED_PATH_VERSION,
        )
        session.add(op)
    else:
        # Rejected earlier without a remote task: retry reuses the same op.
        op.request_summary = {**op.request_summary, PRODUCTION_SOURCE_GRANTS: source_grants}
        op.status = "submission_started"
        op.error_code = None
        op.error_summary = None
        op.provider_operation_id = None
        op.remote_secondary_id = None
        op.request_fingerprint = fingerprint
        op.response_summary = {}
        op.completed_at = None
        op.resume_token = None
    await session.flush()
    await session.commit()
    await select_node_run_scope(session, node_run_id=run.id)

    return PreparedMediaSubmission(
        operation=op,
        compiled=compiled,
        runtime=runtime,
        identity_json=identity_json,
    )
