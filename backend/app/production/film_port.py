"""Production adapter for the approved film plan's read and compile boundaries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Shot
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredEpisodeSnapshot,
    DeliveredFirstFrameBinding,
    DeliveredRenderMedia,
)
from app.contracts.egress_preview import EgressPreview
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_commands import ExecutionBody, ExecutionPlanBody
from app.contracts.production_film import (
    CompleteFilmDialogueSpeaker,
    CompleteFilmDraftExecution,
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmFirstFrame,
    CompleteFilmFirstFrameApproval,
    CompleteFilmGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmGenerationInput,
    CompleteFilmNarrationApproval,
    CompleteFilmNarrationGeneration,
    CompleteFilmSavedLastFrameProof,
    FilmFormalMedia,
    FilmMediaDisplay,
    FilmShotTarget,
)
from app.contracts.shot_reference import ShotReferenceIntent
from app.editing.timeline_schema import ClipSource
from app.execution.models import Artifact, NodeRun
from app.production.film_formal_reuse import observe_formal_film_source
from app.production.film_frame_references import (
    film_last_frame_intent,
    film_pair_egress_preview,
    freeze_film_last_frame,
    matches_film_last_frame,
    require_frozen_film_last_frame,
)
from app.production.film_image_references import (
    film_image_reference_intents,
    freeze_film_image_references,
    matches_film_image_references,
    require_frozen_film_image_references,
)
from app.production.planned_selection import (
    PlannedTechnicalSelection,
    matches_planned_first_frame,
    require_planned_selection,
)
from app.production.series_delivery import (
    read_original_film_delivery,
    require_delivered_render_media,
)
from app.shared.errors import ConflictError, ValidationAppError

if TYPE_CHECKING:
    from app.production.execution_plan import WorkbenchExecutionPlan
    from app.providers.manifest import ModelCapabilityManifest
    from app.providers.model_resolution import ExecutionModelResolution


async def _previous_formal(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    stage: str,
) -> UUID | None:
    field = Shot.formal_video_artifact_id if stage == "video" else Shot.formal_keyframe_artifact_id
    return await session.scalar(
        select(field)
        .where(
            Shot.id == shot_id,
            Shot.project_id == project_id,
        )
        .with_for_update(read=True)
    )


class _OutputLabels(TypedDict, total=False):
    output_aspect_ratio: str
    output_size: str
    output_resolution: str


def _output_labels(options: Mapping[str, object]) -> _OutputLabels:
    return cast(
        _OutputLabels,
        {
            f"output_{key}": value
            for key in ("aspect_ratio", "size", "resolution")
            if isinstance(value := options.get(key), str) and value
        },
    )


async def _preview_existing_generation(
    session: AsyncSession,
    *,
    actor_id: UUID,
    project: Project,
    generation: CompleteFilmGeneration,
) -> CompleteFilmGenerationFacts:
    from app.production.application.commands import execution_input
    from app.production.workbench_execution import WorkbenchExecutionService

    body = generation.execution
    if body.requested_binding_id is None or body.compiler_wire_fingerprint is None:
        raise ValidationAppError("生成必须使用本作品已锁定的镜头、模型和编译预览。")
    service = WorkbenchExecutionService(session, user_id=actor_id)
    checked = await service.build_plan(
        project=project,
        execution_input=execution_input(project.id, generation.shot_id, body),
        legacy_current=False,
    )
    wire = await service.preview_compiler_contract(project=project, plan=checked)
    model = checked.resolved_model
    formal = await _previous_formal(
        session,
        project_id=project.id,
        shot_id=generation.shot_id,
        stage=body.stage,
    )
    if (
        checked.plan_fingerprint != body.plan_fingerprint
        or sorted(checked.accepted_approximations) != sorted(body.accepted_approximations)
        or wire is None
        or wire.readiness != "contract_validated"
        or wire.wire_fingerprint != body.compiler_wire_fingerprint
        or checked.egress is None
        or checked.egress.blockers
        or not model.resolved_model_id
        or not model.manifest_hash
        or model.provider_model_binding_id != body.requested_binding_id
    ):
        raise ConflictError(
            "生成输入、模型或外发许可已变更，需重新确认。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )
    duration = checked.duration_seconds if body.stage == "video" else None
    if body.stage == "video" and duration is None:
        raise ValidationAppError("方案缺少已锁定的视频时长。")
    return CompleteFilmGenerationFacts(
        model_id=model.resolved_model_id,
        model_revision=model.model_revision,
        binding_id=body.requested_binding_id,
        connection_revision_id=model.provider_connection_revision_id,
        credential_revision_id=model.credential_revision_id,
        manifest_hash=model.manifest_hash,
        wire_fingerprint=body.compiler_wire_fingerprint,
        effective_prompt=checked.prompt,
        duration_seconds=duration,
        previous_formal_artifact_id=formal,
        egress=checked.egress,
        **_output_labels({**checked.effective_options, **wire.effective_options}),
    )


async def _freeze_draft_generation(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    generation: CompleteFilmDraftGeneration,
    known_shot_id: UUID | None,
    require_create_qualification: bool = False,
) -> CompleteFilmGenerationFacts:
    from app.production.media_egress import media_egress_preview
    from app.production.workbench_execution import (
        freeze_workbench_model_revision,
        preview_draft_prompt,
    )
    from app.providers.capabilities import Capability
    from app.providers.catalog_models import ModelCatalogEntry
    from app.providers.compile_preview import PreviewReference, preview_compile
    from app.providers.intents import (
        ArtifactReferenceIntent,
        ImageGenerationIntent,
        ModelSelectionIntent,
        VideoGenerationIntentV1,
        VideoOutputIntent,
    )
    from app.providers.manifest import ModelCapabilityManifest
    from app.providers.model_resolution import ExecutionModelResolver
    from app.providers.workbench_contract import (
        implemented_workbench_options,
        select_workbench_contract,
    )

    body = generation.execution
    if isinstance(body, CompleteFilmDraftVoiceExecution):
        raise ValidationAppError("配音须使用已批准的语音执行入口。")
    video = isinstance(body, CompleteFilmDraftExecution)
    first_frame = generation.first_frame
    last_frame = (
        await freeze_film_last_frame(
            session, project=project, actor_id=actor_id, shot_id=known_shot_id,
            selection=generation.last_frame,
        ) if generation.last_frame is not None else None
    )
    duration = (
        body.output.duration_seconds if isinstance(body, CompleteFilmDraftExecution) else None
    )
    model = await ExecutionModelResolver(session).resolve(
        project=project,
        capability=(
            Capability.VIDEO_REFERENCE_TO_VIDEO
            if body.mode_id == "omni_reference"
            else Capability.VIDEO_FIRST_LAST_FRAME
            if body.mode_id == "first_last_frame"
            else Capability.VIDEO_IMAGE_TO_VIDEO
            if first_frame
            else Capability.VIDEO_TEXT_TO_VIDEO
            if video
            else Capability.IMAGE_GENERATE
        ),
        purpose="video" if video else "keyframe",
        mode_id=body.mode_id,
        requested_binding_id=body.requested_binding_id,
    )
    if model.status == "RESOLVED":
        model = await freeze_workbench_model_revision(session, project=project, model=model)
    if require_create_qualification:
        from app.providers.create_admission import require_resolved_create_qualification

        await require_resolved_create_qualification(session, model)
    entry = (
        await session.get(ModelCatalogEntry, model.catalog_entry_id)
        if model.catalog_entry_id
        else None
    )
    static_images = await freeze_film_image_references(
        session, project=project, actor_id=actor_id, inputs=generation.image_references or (),
    )
    egress = (
        await film_pair_egress_preview(
            session, project=project, binding_id=body.requested_binding_id, tail=last_frame,
        ) if last_frame is not None else await media_egress_preview(
            session,
            project=project,
            binding_id=body.requested_binding_id,
            purpose="video_generation" if video else "image_generation",
            artifact_ids=[image.artifact_id for image in static_images],
            lock=True,
        )
    )
    if (
        entry is None
        or model.status != "RESOLVED"
        or not model.resolved_model_id
        or not model.manifest_hash
        or not model.invoke_model_value
        or entry.contract_manifest_hash != model.manifest_hash
        or model.provider_model_binding_id != body.requested_binding_id
        or egress.blockers
    ):
        raise ValidationAppError(
            "草稿镜头的模型或外发许可不可用。",
            details={
                "code": egress.blockers[0]
                if egress.blockers
                else (
                    (model.reason if static_images or last_frame is not None else None)
                    or "COMPLETE_FILM_DRAFT_MODEL_UNAVAILABLE"
                )
            },
        )
    manifest = ModelCapabilityManifest.model_validate(entry.capability_manifest_json)
    if static_images:
        from app.providers.reference_delivery import runtime_reference_transport
        from app.providers.registry import get_plugin

        plugin = get_plugin(manifest.provider_type, manifest.protocol_profile)
        if (
            not plugin.implemented or plugin.compiler_factory is None
            or runtime_reference_transport(plugin.compiler_factory()[1], manifest) != "bytes"
        ):
            raise ValidationAppError(
                "完整方案的固定多参考目前只接受现有字节传输合同，不签发新的公开图片链接。",
                details={"code": "COMPLETE_FILM_REFERENCE_TRANSPORT_UNSUPPORTED"},
            )
    options = body.output.model_dump(mode="json", exclude_none=True)
    unsupported = set(options) - implemented_workbench_options(manifest)
    unsupported -= {"aspect_ratio", "duration_seconds"}
    if unsupported:
        raise ValidationAppError(
            "所选模型不支持计划中的输出选项。",
            details={"code": "MODEL_OPTION_NOT_IMPLEMENTED", "options": sorted(unsupported)},
        )
    prompt = await preview_draft_prompt(session, project_id=project.id, base_prompt=body.prompt)
    previous_formal = (
        await _previous_formal(
            session,
            project_id=project.id,
            shot_id=known_shot_id,
            stage=body.stage,
        )
        if known_shot_id is not None
        else None
    )
    if first_frame is not None:
        approval = await _freeze_first_frame_approval(
            session,
            project=project,
            reference=first_frame,
            manifest=manifest,
            model=model,
            egress=egress,
            last_frame=last_frame,
            draft_video=body if isinstance(body, CompleteFilmDraftExecution) else None,
            prompt=prompt,
        )
        return CompleteFilmGenerationFacts(
            model_id=model.resolved_model_id,
            model_revision=model.model_revision,
            binding_id=body.requested_binding_id,
            connection_revision_id=model.provider_connection_revision_id,
            credential_revision_id=model.credential_revision_id,
            manifest_hash=model.manifest_hash,
            wire_fingerprint=None,
            effective_prompt=prompt,
            duration_seconds=duration,
            previous_formal_artifact_id=previous_formal,
            egress=egress.model_copy(
                update={
                    "payload_summary": egress.payload_summary.model_copy(
                        update={"reference_count": 2 if last_frame is not None else 1},
                    )
                }
            ),
            reference_scope=approval,
            **_output_labels(options),
        )
    selection = ModelSelectionIntent(
        mode="explicit_binding", model_binding_id=body.requested_binding_id
    )
    references = [
        PreviewReference(role="reference_image", artifact_id=ref.artifact_id,
                         fingerprint=ref.fingerprint, mime_type=ref.mime_type)
        for ref in static_images
    ]
    intent = (
        VideoGenerationIntentV1(
            prompt=prompt,
            mode_id=body.mode_id,
            output=VideoOutputIntent.model_validate(body.output.model_dump()),
            selection=selection,
            references=[
                ArtifactReferenceIntent(artifact_id=ref.artifact_id, role=ref.role)
                for ref in references
            ],
        )
        if isinstance(body, CompleteFilmDraftExecution)
        else ImageGenerationIntent(
            prompt=prompt,
            mode_id=body.mode_id,
            selection=selection,
            **body.output.model_dump(),
        )
    )
    operation = manifest.operations.get("video.generate" if video else "image.generate")
    contract_id = None
    if operation is not None and operation.input_contracts:
        try:
            contract_id = select_workbench_contract(
                operation=operation,
                media_kind="video" if video else "image",
                ui_mode_id=body.mode_id,
                references=[(ref.role, ref.mime_type) for ref in references],
            ).contract_id
        except ValueError as exc:
            raise ValidationAppError(
                "该模型没有匹配本方案的输入合同。",
                details={"code": "MODEL_INPUT_COMBINATION_UNSUPPORTED"},
            ) from exc
    result = await preview_compile(
        manifest=manifest,
        invoke_model_value=model.invoke_model_value,
        intent=intent,
        references=references,
        expected_mode_id=contract_id,
    )
    if result.readiness != "contract_validated" or result.wire_fingerprint is None:
        raise ValidationAppError(
            "草稿的生成规格尚未通过编译器检查。",
            details={"code": "COMPLETE_FILM_DRAFT_COMPILER_BLOCKED", "errors": result.errors},
        )
    return CompleteFilmGenerationFacts(
        model_id=model.resolved_model_id,
        model_revision=model.model_revision,
        binding_id=body.requested_binding_id,
        connection_revision_id=model.provider_connection_revision_id,
        credential_revision_id=model.credential_revision_id,
        manifest_hash=model.manifest_hash,
        wire_fingerprint=result.wire_fingerprint,
        effective_prompt=prompt,
        duration_seconds=duration,
        previous_formal_artifact_id=previous_formal,
        egress=egress,
        pinned_image_references=static_images,
        **_output_labels({**options, **result.effective_options}),
    )


async def _freeze_first_frame_approval(
    session: AsyncSession,
    *,
    project: Project,
    reference: CompleteFilmFirstFrame,
    manifest: ModelCapabilityManifest,
    model: ExecutionModelResolution,
    egress: EgressPreview,
    last_frame: CompleteFilmSavedLastFrameProof | None = None,
    draft_video: CompleteFilmDraftExecution | None = None,
    prompt: str = "",
) -> CompleteFilmFirstFrameApproval:
    from app.providers.capabilities import Capability, capability_satisfied
    from app.providers.reference_authority import (
        admit_reference_delivery,
        freeze_reference_authority,
    )
    from app.providers.reference_delivery import (
        require_reference_public_origin,
        runtime_reference_transport,
    )
    from app.providers.registry import get_plugin
    from app.providers.workbench_contract import select_workbench_contract

    operation = manifest.operations.get("video.generate")
    plugin = get_plugin(manifest.provider_type, manifest.protocol_profile)
    paired = last_frame is not None
    if (
        operation is None
        or (
            not capability_satisfied(Capability.VIDEO_FIRST_LAST_FRAME, set(operation.capabilities))
            if paired else "video.i2v.first_frame" not in operation.capabilities
        )
        or not plugin.implemented
        or plugin.compiler_factory is None
        or model.provider_model_binding_id is None
        or model.provider_connection_revision_id is None
        or egress.destination_revision_id is None
        or egress.actual_processing_location == "unknown"
    ):
        raise ValidationAppError("所选模型或已声明目的地不能接收已批准的首帧。")
    _, compiler = plugin.compiler_factory()
    transport = runtime_reference_transport(compiler, manifest)
    if transport not in {"bytes", "public_url"}:
        raise ValidationAppError("所选模型未声明首帧传输方式。")
    if paired and transport != "bytes":
        raise ValidationAppError(
            "完整方案的首尾帧只使用现有字节传输合同，不签发公开图片链接。",
            details={"code": "COMPLETE_FILM_REFERENCE_TRANSPORT_UNSUPPORTED"},
        )
    contracts: dict[str, str | None] = {}
    for mime in ("image/png", "image/jpeg", "image/webp"):
        inputs = [("first_frame", mime)]
        if last_frame is not None:
            inputs.append(("last_frame", last_frame.mime_type))
        if operation.input_contracts:
            try:
                selected = select_workbench_contract(
                    operation=operation,
                    media_kind="video",
                    ui_mode_id="first_last_frame" if paired else "first_frame",
                    references=inputs,
                )
            except ValueError:
                continue
            contracts[mime] = selected.contract_id
        else:
            roles = {role for role, _ in inputs}
            if all(
                (bound := operation.reference_constraints.get(role)) is not None
                and bound.min <= 1 <= bound.max
                for role in roles
            ) and not any(
                rule.min > 0 for role, rule in operation.reference_constraints.items()
                if role not in roles
            ):
                contracts[mime] = None
    if last_frame is not None:
        if draft_video is None or draft_video.mode_id != "first_last_frame":
            raise ValidationAppError("已保存尾帧必须绑定使用首尾帧模式的原方案。")
        contracts = await _preview_frame_pair_contracts(
            manifest=manifest, model=model, body=draft_video, prompt=prompt,
            tail=last_frame, candidates=contracts,
        )
    if not contracts:
        raise ValidationAppError(
            "所选模型没有匹配一张正式首帧和一张已保存尾帧的规格。"
            if paired else "所选模型不接受恰好一份图片作为首帧。"
        )
    if transport == "public_url":
        require_reference_public_origin()
        authority = await freeze_reference_authority(
            session,
            project=project,
            binding_id=model.provider_model_binding_id,
            connection_revision_id=model.provider_connection_revision_id,
            production_purpose="video_generation",
            frozen_egress=egress.model_dump(mode="json"),
        )
        await admit_reference_delivery(session, project, authority)
    return CompleteFilmFirstFrameApproval(
        **reference.model_dump(),
        contracts_by_mime=contracts,
        transport=cast(Literal["bytes", "public_url"], transport),
        model_native_options=model.native_options,
        last_frame=last_frame,
    )


async def _preview_frame_pair_contracts(
    *, manifest: ModelCapabilityManifest, model: ExecutionModelResolution,
    body: CompleteFilmDraftExecution, prompt: str, tail: CompleteFilmSavedLastFrameProof,
    candidates: Mapping[str, str | None],
) -> dict[str, str | None]:
    """Dry-compile the candidate format(s), without a future first frame identity.

    This local placeholder is never included in the approved facts, execution,
    receipt, or wire. The actual first frame must be adopted and read later.
    """
    from app.providers.compile_preview import PreviewReference, preview_compile
    from app.providers.intents import (
        ArtifactReferenceIntent,
        ModelSelectionIntent,
        VideoGenerationIntentV1,
        VideoOutputIntent,
    )

    if not model.invoke_model_value:
        return {}
    valid: dict[str, str | None] = {}
    unknown_first = UUID(int=0)
    if tail.artifact_id == unknown_first:
        return valid
    for mime, contract_id in candidates.items():
        refs = [
            PreviewReference(
                role="first_frame", artifact_id=unknown_first, fingerprint="0" * 64, mime_type=mime,
            ),
            PreviewReference(
                role="last_frame", artifact_id=tail.artifact_id, fingerprint=tail.fingerprint,
                mime_type=tail.mime_type,
            ),
        ]
        compiled = await preview_compile(
            manifest=manifest, invoke_model_value=model.invoke_model_value, references=refs,
            expected_mode_id=contract_id,
            intent=VideoGenerationIntentV1(
                prompt=prompt, mode_id="first_last_frame",
                output=VideoOutputIntent.model_validate(body.output.model_dump()),
                selection=ModelSelectionIntent(
                    mode="explicit_binding", model_binding_id=body.requested_binding_id,
                ),
                references=[
                    ArtifactReferenceIntent(artifact_id=ref.artifact_id, role=ref.role)
                    for ref in refs
                ],
            ),
        )
        if compiled.readiness == "contract_validated":
            valid[mime] = contract_id
    return valid


def _first_frame_unavailable() -> ConflictError:
    return ConflictError(
        "计划指定的首帧尚未正式选用，或原引用已变化。",
        details={"code": "COMPLETE_FILM_FIRST_FRAME_NOT_READY"},
    )


async def require_film_first_frame(
    session: AsyncSession,
    *,
    scope: PlannedExecution,
    shot_id: UUID,
    receipt: dict[str, object] | None,
) -> tuple[ShotReferenceIntent, int]:
    """Read the approved predecessor's still-current Formal selection."""
    unavailable = _first_frame_unavailable()
    if not receipt:
        raise unavailable
    try:
        evidence = PlannedTechnicalSelection.model_validate(receipt.get("technical_selection"))
    except ValidationError as exc:
        raise unavailable from exc
    version = evidence.input_shot_version + 1
    if (
        not scope.same_run(evidence.execution)
        or evidence.stage != "image_keyframe"
        or evidence.shot_id != shot_id
        or receipt.get("shot_id") != str(shot_id)
        or receipt.get("shot_version") != version
        or receipt.get("artifact_id") != str(evidence.artifact_id)
        or receipt.get("artifact_hash") != evidence.artifact_hash
        or receipt.get("node_run_id") != str(evidence.candidate_node_run_id)
    ):
        raise unavailable
    return await _current_film_frame(session, evidence)


async def _current_film_frame(
    session: AsyncSession, evidence: PlannedTechnicalSelection,
) -> tuple[ShotReferenceIntent, int]:
    unavailable = _first_frame_unavailable()
    await require_planned_selection(session, evidence)
    if (
        await _previous_formal(
            session,
            project_id=evidence.execution.project_id,
            shot_id=evidence.shot_id,
            stage="image_keyframe",
        )
        != evidence.artifact_id
    ):
        raise unavailable
    artifact = await session.scalar(
        select(Artifact)
        .where(
            Artifact.project_id == evidence.execution.project_id,
            Artifact.id == evidence.artifact_id,
            Artifact.artifact_type == "image",
            Artifact.content_hash == evidence.artifact_hash,
            Artifact.produced_by_run_id == evidence.candidate_node_run_id,
            Artifact.storage_state == "available",
            Artifact.deleted_at.is_(None),
        )
        .with_for_update(read=True)
    )
    if artifact is None:
        raise unavailable
    return ShotReferenceIntent(
        purpose="first_frame",
        artifact_id=artifact.id,
        fingerprint=artifact.content_hash,
        mime_type=artifact.mime_type,
    ), evidence.input_shot_version + 1


async def require_delivered_first_frame(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, shot_id: UUID,
    binding: DeliveredFirstFrameBinding,
) -> tuple[ShotReferenceIntent, int]:
    """Verify the actual image referenced by a different run's completed video."""
    original = await read_original_film_delivery(
        session, project_id=project_id, evidence=binding.original,
    )
    video = binding.video
    clip = next((item for item in original.timeline["clips"] if item["id"] == video.clip_id), None)
    if (
        video.source_kind != "shot_formal" or video.shot_id != shot_id or clip is None
        or clip["source"].get("artifact_id") != str(video.artifact_id)
        or clip["selection_snapshot"].get("artifact_hash") != video.artifact_hash
    ):
        raise _first_frame_unavailable()
    frame = PlannedTechnicalSelection.model_validate(binding.frame_selection)
    proof = next((
        item for raw in original.technical_selections
        if (item := PlannedTechnicalSelection.model_validate(raw)).stage == "video"
        and item.shot_id == shot_id and item.artifact_id == video.artifact_id
        and item.artifact_hash == video.artifact_hash
    ), None)
    if (
        proof is None or proof.execution.project_id != project_id
        or proof.execution.actor_id != actor_id or frame.execution.project_id != project_id
        or frame.execution.actor_id != actor_id or frame.shot_id != shot_id
        or frame.stage != "image_keyframe"
    ):
        raise _first_frame_unavailable()
    await require_planned_selection(session, proof)
    reference, version = await _current_film_frame(session, frame)
    workbench = await session.scalar(select(NodeRun.input_snapshot["workbench_plan"]).where(
        NodeRun.id == proof.candidate_node_run_id, NodeRun.project_id == project_id,
    ).with_for_update(read=True))
    if not matches_planned_first_frame(
        workbench, artifact_id=frame.artifact_id, artifact_hash=frame.artifact_hash,
        mime_type=reference.mime_type, allow_saved_last_frame=True,
    ):
        raise _first_frame_unavailable()
    return reference, version


async def _matches_film_reference_approval(
    session: AsyncSession,
    *,
    project: Project,
    expected: CompleteFilmGenerationFacts,
    actual: WorkbenchExecutionPlan,
    reference: ShotReferenceIntent | None,
    requested_options: Mapping[str, object],
    draft_video: CompleteFilmDraftExecution | None = None,
) -> bool:
    from app.providers.catalog_models import ModelCatalogEntry
    from app.providers.manifest import ModelCapabilityManifest

    scope = expected.reference_scope
    if scope is None:
        return (
            reference is None and not actual.planned_references and actual.egress == expected.egress
        )
    tail = scope.last_frame
    if (
        reference is None
        or actual.ui_mode_id != ("first_last_frame" if tail is not None else "first_frame")
        or actual.egress is None
        or actual.egress.blockers
        or not actual.egress.source_eligibility.allowed
        or len(actual.planned_references) != scope.max_count + int(tail is not None)
        or reference.mime_type not in scope.contracts_by_mime
        or actual.input_contract_id != scope.contracts_by_mime[reference.mime_type]
        or actual.egress.model_dump(exclude={"source_eligibility"})
        != expected.egress.model_dump(exclude={"source_eligibility"})
        or any(
            actual.effective_options.get(key) != value for key, value in requested_options.items()
        )
    ):
        return False
    workbench = actual.model_dump(mode="json")
    if (
        reference.artifact_id is None
        or reference.fingerprint is None
        or not matches_planned_first_frame(
            workbench, artifact_id=reference.artifact_id, artifact_hash=reference.fingerprint,
            mime_type=reference.mime_type, allow_saved_last_frame=tail is not None,
        )
        or tail is not None and not matches_film_last_frame(workbench, tail)
    ):
        return False
    model = actual.resolved_model
    entry = (
        await session.get(ModelCatalogEntry, model.catalog_entry_id)
        if model.catalog_entry_id
        else None
    )
    if entry is None or entry.contract_manifest_hash != expected.manifest_hash:
        return False
    current = await _freeze_first_frame_approval(
        session,
        project=project,
        reference=CompleteFilmFirstFrame(
            generation_key=scope.generation_key, role=scope.role, source=scope.source,
        ),
        manifest=ModelCapabilityManifest.model_validate(entry.capability_manifest_json),
        model=model,
        egress=actual.egress,
        last_frame=tail,
        draft_video=draft_video,
        prompt=actual.prompt,
    )
    return current == scope


async def _materialize_generation(
    session: AsyncSession,
    *,
    actor_id: UUID,
    project: Project,
    generation: CompleteFilmDraftGeneration,
    target: FilmShotTarget,
    expected: CompleteFilmGenerationFacts,
    scope: PlannedExecution | None = None,
    first_frame_receipt: dict[str, object] | None = None,
    delivered_first_frame: DeliveredFirstFrameBinding | None = None,
) -> ExecutionBody:
    """Compile the concrete target against the previously approved production scope."""
    from app.production.application.commands import execution_input
    from app.production.workbench_execution import WorkbenchExecutionService

    body = generation.execution
    if isinstance(body, CompleteFilmDraftVoiceExecution):
        raise ValidationAppError("配音须使用已批准的语音执行入口。")
    shot_id = target.shot_id
    version = target.shot_version
    reference = None
    if generation.first_frame is not None:
        if (
            scope is None
            or scope.project_id != project.id or scope.actor_id != actor_id
            or expected.reference_scope is None
            or expected.reference_scope.generation_key != generation.first_frame.generation_key
            or expected.reference_scope.source != generation.first_frame.source
        ):
            raise ConflictError(
                "方案缺少已批准的首帧来源。", details={"code": "COMPLETE_FILM_PLAN_STALE"}
            )
        if generation.first_frame.source == "delivered_plan_formal_keyframe":
            if delivered_first_frame is None or first_frame_receipt is not None:
                raise _first_frame_unavailable()
            reference, source_version = await require_delivered_first_frame(
                session, project_id=scope.project_id, actor_id=actor_id, shot_id=shot_id,
                binding=delivered_first_frame,
            )
        else:
            reference, source_version = await require_film_first_frame(
                session, scope=scope, shot_id=shot_id, receipt=first_frame_receipt,
            )
        version = max(version, source_version)
    last_frame = expected.reference_scope.last_frame if expected.reference_scope else None
    if generation.last_frame is not None or last_frame is not None:
        if (
            scope is None or reference is None or last_frame is None
            or body.mode_id != "first_last_frame" or last_frame.selection != generation.last_frame
            or last_frame.artifact_id == reference.artifact_id
            or last_frame.fingerprint == reference.fingerprint
        ):
            raise _first_frame_unavailable()
        await require_frozen_film_last_frame(
            session, project=project, actor_id=actor_id, shot_id=shot_id,
            model_binding_id=expected.binding_id, expected=last_frame, egress=expected.egress,
        )
    static_images = expected.pinned_image_references or ()
    if generation.image_references or static_images:
        if (
            scope is None or not static_images or body.mode_id != "omni_reference"
            or reference is not None or expected.wire_fingerprint is None
            or set(generation.image_references or ()) != {image.source for image in static_images}
        ):
            raise ConflictError(
                "固定参考图与原批准方案不一致。",
                details={"code": "COMPLETE_FILM_PLAN_STALE"},
            )
        await require_frozen_film_image_references(
            session, project=project, actor_id=actor_id, expected=static_images,
        )
    refs = film_image_reference_intents(static_images) if static_images else (
        [reference] if reference is not None else []
    )
    if last_frame is not None:
        refs.append(film_last_frame_intent(last_frame))
    command = ExecutionPlanBody(
        stage=body.stage,
        mode_id=body.mode_id,
        prompt=body.prompt,
        requested_binding_id=body.requested_binding_id,
        expected_shot_version=version,
        references=refs,
    )
    service = WorkbenchExecutionService(session, user_id=actor_id)
    options = body.output.model_dump(mode="json", exclude_none=True)
    actual = await service.build_plan(
        project=project,
        execution_input=execution_input(project.id, shot_id, command),
        approved_output_options=options,
        legacy_current=False,
    )
    wire = await service.preview_compiler_contract(project=project, plan=actual)
    model = actual.resolved_model
    current_formal = await _previous_formal(
        session, project_id=project.id, shot_id=shot_id, stage=body.stage
    )
    if (
        actual.plan_fingerprint is None
        or wire is None
        or wire.readiness != "contract_validated"
        or wire.wire_fingerprint is None
        or wire.reference_ids != [ref.artifact_id for ref in refs]
        or expected.wire_fingerprint is not None
        and wire.wire_fingerprint != expected.wire_fingerprint
        or actual.prompt != expected.effective_prompt
        or actual.accepted_approximations
        or not (
            actual.egress == expected.egress
            and matches_film_image_references(actual.model_dump(mode="json"), static_images)
            if static_images
            else await _matches_film_reference_approval(
                session,
                project=project,
                expected=expected,
                actual=actual,
                reference=reference,
                requested_options=options,
                draft_video=body if isinstance(body, CompleteFilmDraftExecution) else None,
            )
        )
        or body.stage == "video"
        and actual.duration_seconds != expected.duration_seconds
        or actual.effective_options.get("aspect_ratio") != body.output.aspect_ratio
        or model.provider_model_binding_id != expected.binding_id
        or model.resolved_model_id != expected.model_id
        or model.model_revision != expected.model_revision
        or model.provider_connection_revision_id != expected.connection_revision_id
        or model.credential_revision_id != expected.credential_revision_id
        or model.manifest_hash != expected.manifest_hash
        or current_formal != expected.previous_formal_artifact_id
    ):
        raise ConflictError(
            "实际镜头的编译结果、模型或外发范围与所确认规格不同，等待重新规划。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )
    return ExecutionBody(
        **command.model_dump(),
        plan_fingerprint=actual.plan_fingerprint,
        compiler_wire_fingerprint=wire.wire_fingerprint,
        planned_output_options=options,
    )


class FilmProduction:
    """Use the session the API or worker already holds, with no session or commit of our own."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def original_delivery(
        self, *, project_id: UUID, evidence: DeliveredEpisodeEvidence,
        require_current_use: bool = False,
    ) -> DeliveredEpisodeSnapshot:
        return await read_original_film_delivery(
            self._session, project_id=project_id, evidence=evidence,
            require_current_use=require_current_use,
        )

    async def require_delivered_media(
        self, *, project_id: UUID, actor_id: UUID, media: DeliveredRenderMedia,
    ) -> None:
        await require_delivered_render_media(
            self._session, project_id=project_id, actor_id=actor_id, media=media,
        )

    async def require_delivered_first_frame(
        self, *, project_id: UUID, actor_id: UUID, shot_id: UUID,
        binding: DeliveredFirstFrameBinding, model_binding_id: UUID,
    ) -> None:
        from app.production.media_egress import media_egress_preview

        reference, _ = await require_delivered_first_frame(
            self._session, project_id=project_id, actor_id=actor_id, shot_id=shot_id,
            binding=binding,
        )
        assert reference.artifact_id is not None
        admission = await media_egress_preview(
            self._session, project=await self._project(project_id), binding_id=model_binding_id,
            purpose="video_generation", artifact_ids=[reference.artifact_id], lock=True,
        )
        if admission.blockers or not admission.source_eligibility.allowed:
            raise ValidationAppError(
                "原作首帧没有当前模型的制作及外发许可。",
                details={
                    "code": admission.blockers[0] if admission.blockers else "SOURCE_USE_BLOCKED",
                },
            )

    async def _project(self, project_id: UUID) -> Project:
        project = await self._session.get(Project, project_id)
        if project is None or project.deleted_at is not None:
            raise ValidationAppError("制作方案的作品不可用。")
        return project

    async def preview_generation(
        self,
        *,
        project_id: UUID,
        actor_id: UUID,
        generation: CompleteFilmGenerationInput,
        known_shot_id: UUID | None,
        require_create_qualification: bool = False,
    ) -> CompleteFilmGenerationFacts:
        project = await self._project(project_id)
        from app.contracts.production_film import CompleteFilmDraftVoiceExecution
        from app.production.film_voice import preview_film_voice

        if isinstance(generation, CompleteFilmDraftGeneration) and isinstance(
            generation.execution, CompleteFilmDraftVoiceExecution,
        ):
            return await preview_film_voice(
                self._session, project=project, generation=generation, shot_id=known_shot_id,
            )
        if isinstance(generation, CompleteFilmDraftGeneration):
            return await _freeze_draft_generation(
                self._session,
                project=project,
                actor_id=actor_id,
                generation=generation,
                known_shot_id=known_shot_id,
                require_create_qualification=require_create_qualification,
            )
        if isinstance(generation, CompleteFilmNarrationGeneration):
            raise ValidationAppError("独立旁白必须有明确段落和成片区间。")
        return await _preview_existing_generation(
            self._session,
            project=project,
            actor_id=actor_id,
            generation=generation,
        )

    async def preview_narration(
        self, *, project_id: UUID, generation: CompleteFilmNarrationGeneration,
        approval: CompleteFilmNarrationApproval,
    ) -> CompleteFilmGenerationFacts:
        from app.production.film_voice import preview_film_narration

        return await preview_film_narration(
            self._session, project=await self._project(project_id), generation=generation,
            approval=approval,
        )

    async def materialize_generation(
        self,
        *,
        project_id: UUID,
        actor_id: UUID,
        generation: CompleteFilmDraftGeneration,
        target: FilmShotTarget,
        facts: CompleteFilmGenerationFacts,
        scope: PlannedExecution | None,
        first_frame_receipt: dict[str, object] | None,
        delivered_first_frame: DeliveredFirstFrameBinding | None = None,
    ) -> ExecutionBody:
        return await _materialize_generation(
            self._session,
            project=await self._project(project_id),
            actor_id=actor_id,
            generation=generation,
            target=target,
            expected=facts,
            scope=scope,
            first_frame_receipt=first_frame_receipt,
            delivered_first_frame=delivered_first_frame,
        )

    async def require_selection(self, proof: dict[str, object]) -> None:
        if proof.get("stage") == "voice":
            from app.production.film_voice import read_film_voice_selection, require_film_voice

            await require_film_voice(self._session, read_film_voice_selection(proof))
            return
        await require_planned_selection(
            self._session, PlannedTechnicalSelection.model_validate(proof)
        )

    async def proved_image_consumption(
        self, *, selection: dict[str, object], generation_receipt: dict[str, object],
        facts: CompleteFilmGenerationFacts, episode_number: int, generation_key: str,
    ) -> bool:
        from app.production.film_reference_consumption import proved_film_image_consumption

        return await proved_film_image_consumption(
            self._session, selection=selection, generation_receipt=generation_receipt,
            facts=facts, episode_number=episode_number, generation_key=generation_key,
        )

    async def require_retained_first_frame(
        self, *, project_id: UUID, run_id: UUID, actor_id: UUID, shot_id: UUID,
        receipt: dict[str, object],
    ) -> None:
        try:
            proof = PlannedTechnicalSelection.model_validate(receipt.get("technical_selection"))
        except ValidationError as exc:
            raise _first_frame_unavailable() from exc
        if (proof.execution.project_id != project_id or proof.execution.master_run_id != run_id
                or proof.execution.actor_id != actor_id):
            raise _first_frame_unavailable()
        await require_film_first_frame(
            self._session, scope=proof.execution, shot_id=shot_id, receipt=receipt,
        )

    async def describe_dialogue_speakers(
        self, *, project_id: UUID, version_ids: set[UUID],
    ) -> dict[UUID, CompleteFilmDialogueSpeaker]:
        from app.production.film_voice import read_dialogue_speakers

        return await read_dialogue_speakers(
            self._session, project_id=project_id, version_ids=version_ids,
        )

    async def observe_formal_source(
        self, *, project_id: UUID, episode_id: UUID, shot_id: UUID,
        artifact_id: UUID, keyframe: bool,
    ) -> FilmFormalMedia:
        observed, _media = await observe_formal_film_source(
            self._session, project_id=project_id, episode_id=episode_id,
            source=ClipSource(
                kind="shot_formal_keyframe" if keyframe else "shot_formal",
                shot_id=shot_id, artifact_id=artifact_id,
            ),
        )
        return observed

    async def describe_private_source(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        asset_version_id: UUID,
        reference_id: UUID,
        artifact_id: UUID,
    ) -> FilmMediaDisplay:
        row = (
            await self._session.execute(
                select(Asset.name, AssetVersionReference.label, Artifact.width, Artifact.height)
                .select_from(Asset)
                .join(AssetVersion, AssetVersion.asset_id == Asset.id)
                .join(
                    AssetVersionReference, AssetVersionReference.asset_version_id == AssetVersion.id
                )
                .join(Artifact, Artifact.id == AssetVersionReference.artifact_id)
                .where(
                    Asset.id == asset_id,
                    Asset.project_id == project_id,
                    AssetVersion.id == asset_version_id,
                    AssetVersion.project_id == project_id,
                    Artifact.id == artifact_id,
                    Artifact.project_id == project_id,
                    AssetVersionReference.id == reference_id,
                    AssetVersionReference.project_id == project_id,
                )
            )
        ).one_or_none()
        if row is None:
            raise ValidationAppError("所选素材无法用于成片导出。")
        return FilmMediaDisplay(row.label.strip() or row.name, row.width, row.height)
