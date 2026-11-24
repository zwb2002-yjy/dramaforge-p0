"""Read the production and editing facts needed by a confirmed work scope."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import Asset, Shot
from app.contracts.delivery_verification import DeliveryPackage, WorkEditFacts, WorkProductionFacts
from app.editing.models import EditSession
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.formal_selection import list_candidate_facts
from app.production.models import ShotReferenceBinding
from app.production.review_gate import evaluate_artifact_admissions
from app.production.session_exports import timeline_hash
from app.production.shot_overview import load_shot_overview
from app.production.typed_film import freeze_typed_film
from app.shared.errors import AppError


async def observe_shot_reference_basis(
    session: AsyncSession, *, project_id: UUID, shot_ids: tuple[UUID, ...],
) -> dict[UUID, list[dict[str, object]]]:
    """Freeze only formal shot references and the exact version each one resolves to."""
    rows = (await session.execute(
        select(ShotReferenceBinding, Asset.current_version_id, Asset.status)
        .outerjoin(
            Asset, (Asset.id == ShotReferenceBinding.asset_id) & (Asset.project_id == project_id),
        )
        .where(
            ShotReferenceBinding.project_id == project_id,
            ShotReferenceBinding.shot_id.in_(shot_ids),
            ShotReferenceBinding.experiment_branch_id.is_(None),
        )
        .order_by(
            ShotReferenceBinding.shot_id, ShotReferenceBinding.sort_order, ShotReferenceBinding.id,
        )
    )).all()
    references: dict[UUID, list[dict[str, object]]] = {}
    for binding, current_version, asset_status in rows:
        uses_current = binding.resolution_mode == "current_formal"
        version = current_version if uses_current else binding.asset_version_id
        values = {
            "binding_id": str(binding.id), "stage": binding.stage, "purpose": binding.purpose,
            "resolution_mode": binding.resolution_mode,
            "asset_version_id": str(version) if version else None,
            "asset_status": asset_status if uses_current else None,
            "artifact_id": str(binding.artifact_id) if binding.artifact_id else None,
            "public_asset_link_id": str(binding.public_asset_link_id)
            if binding.public_asset_link_id else None,
            "publication_item_id": str(binding.publication_item_id)
            if binding.publication_item_id else None,
        }
        references.setdefault(binding.shot_id, []).append(values)
    return references


async def observe_shot_production(
    session: AsyncSession, *, project_id: UUID,
    selected: tuple[tuple[UUID, UUID], ...] | None, shot_ids: tuple[UUID, ...] = (),
) -> WorkProductionFacts:
    if selected is None:
        shots = list(await session.scalars(select(Shot).where(
            Shot.project_id == project_id, Shot.id.in_(shot_ids),
        )))
        observed_candidates = await list_candidate_facts(
            session, project_id=project_id, shot_ids=[shot.id for shot in shots],
        )
        overview = await load_shot_overview(
            session, project_id=project_id, shots=shots, candidate_admissions=observed_candidates,
        )
        formal = tuple(
            (shot.id, shot.formal_video_artifact_id) for shot in shots
            if shot.formal_video_artifact_id is not None
        )
        available = await observe_shot_production(session, project_id=project_id, selected=formal)
        ready_shots = {shot_id for shot_id, _ in available.adopted}
        progress = {}
        for shot in shots:
            observed = overview[shot.id]
            if observed["outcome_unknown"]:
                state = "unknown_submission"
            elif observed["generating"]:
                state = "producing"
            elif observed["pending_review"] or (
                shot.id not in ready_shots and observed_candidates.get(shot.id)
            ):
                state = "review_required"
            elif shot.id in ready_shots:
                state = "ready_to_edit"
            else:
                state = "authorization_required"
            progress[shot.id] = state
        return WorkProductionFacts(
            available.candidates, available.adopted, available.unresolved_operation_ids, progress,
        )
    if not selected:
        return WorkProductionFacts({}, {}, ())
    selected_shots = list({shot_id for shot_id, _ in selected})
    selected_artifacts = [artifact_id for _, artifact_id in selected]
    results = await list_candidate_facts(session, project_id=project_id, shot_ids=selected_shots)
    rows = (await session.execute(
        select(Artifact, NodeRun, ProviderOperation)
        .join(NodeRun, NodeRun.id == Artifact.produced_by_run_id)
        .outerjoin(ProviderOperation, ProviderOperation.node_run_id == NodeRun.id)
        .where(
            Artifact.project_id == project_id,
            Artifact.id.in_(selected_artifacts),
            Artifact.byte_size > 0,
            Artifact.mime_type.like("video/%"),
            NodeRun.project_id == project_id,
            NodeRun.result_artifact_id == Artifact.id,
        )
    )).all()
    by_artifact: dict[UUID, tuple[UUID, UUID | None]] = {}
    unresolved: list[UUID] = []
    for artifact, producer, operation in rows:
        if operation is None or operation.status == "succeeded":
            by_artifact[artifact.id] = (producer.id, operation.id if operation else None)
        elif operation.status in {"submission_started", "unknown_submission"}:
            unresolved.append(operation.id)

    candidates: dict[tuple[UUID, UUID], dict[str, object]] = {}
    for shot_id, artifact_id in selected:
        lineage = by_artifact.get(artifact_id)
        candidate = next((
            row for row in results.get(shot_id, ())
            if row["artifact_id"] == artifact_id and row["stage"] == "video"
        ), None)
        if lineage is None or candidate is None:
            continue
        producer_id, operation_id = lineage
        candidates[(shot_id, artifact_id)] = {
            "shot_id": str(shot_id), "artifact_id": str(artifact_id),
            "node_run_id": str(candidate["node_run_id"]),
            "producing_node_run_id": str(producer_id),
            **({"provider_operation_id": str(operation_id)} if operation_id else {}),
        }

    reviewed: dict[tuple[UUID, UUID], dict[str, object]] = {}
    for target, admission in (await evaluate_artifact_admissions(
        session, project_id=project_id,
        targets=[(shot_id, artifact_id, "formal_video") for shot_id, artifact_id in candidates],
    )).items():
        shot_id, artifact_id, _ = target
        if not admission.allowed:
            continue
        reviewed[(shot_id, artifact_id)] = {
            **candidates[(shot_id, artifact_id)],
            "review_decisions": [str(item.decision_id) for item in admission.requirements],
        }
    return WorkProductionFacts(candidates, reviewed, tuple(sorted(unresolved)))


async def observe_saved_edit(
    session: AsyncSession,
    *,
    project_id: UUID,
    package: DeliveryPackage,
    shot_ids: tuple[UUID, ...],
) -> WorkEditFacts | None:
    if package.edit_session_id is None or not shot_ids:
        return None
    edit = await session.scalar(
        select(EditSession).where(
            EditSession.project_id == project_id,
            EditSession.id == package.edit_session_id,
            EditSession.episode_id == package.episode_id,
        ).execution_options(populate_existing=True).with_for_update(read=True)
    )
    if edit is None or edit.version <= 1 or edit.version != package.timeline_version:
        return None
    clips = (edit.timeline or {}).get("clips")
    if (
        not isinstance(clips, list) or not clips
        or timeline_hash(edit.timeline) != package.timeline_hash
    ):
        return None
    typed = edit.timeline.get("schema_version") == 2
    hashes: dict[str, str] = {}
    if typed:
        try:
            hashes = await freeze_typed_film(session, edit)
        except AppError:
            return None

    selected = set()
    reused = []
    for clip in clips:
        if not isinstance(clip, dict):
            return None
        source = clip.get("source")
        if typed:
            saved = clip.get("selection_snapshot")
            if not isinstance(source, dict) or not isinstance(saved, dict):
                return None
            identity = {key: value for key, value in source.items() if value is not None}
            artifact_id = str(saved.get("artifact_id"))
            digest = hashes.get(artifact_id)
            if digest is None or digest != saved.get("artifact_hash"):
                return None
            if saved.get("identity") != identity or saved.get("kind") != source.get("kind"):
                return None
            if saved.get("kind") in {"asset_version", "public_material"}:
                reused.append({
                    "clip_id": clip.get("id"), "source": identity, "artifact_hash": digest,
                })
                continue
        else:
            source = clip
            artifact_id = str(clip.get("artifact_id"))
        try:
            shot_id = UUID(str(source["shot_id"]))
            selected_artifact = UUID(artifact_id)
        except (KeyError, ValueError):
            return None
        if shot_id not in shot_ids:
            return None
        if not typed:
            current = await session.scalar(select(Shot.formal_video_artifact_id).where(
                Shot.id == shot_id, Shot.project_id == project_id,
            ))
            if current != selected_artifact:
                return None
        selected.add((shot_id, selected_artifact))
    receipt: dict[str, object] = {
        "episode_id": str(package.episode_id) if package.episode_id else None,
        "edit_session_id": str(edit.id), "timeline_version": edit.version,
        "timeline_hash": package.timeline_hash,
    }
    return WorkEditFacts(receipt, tuple(sorted(selected)), reused)
