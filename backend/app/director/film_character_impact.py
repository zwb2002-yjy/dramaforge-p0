"""Reverse read of adopted reference editions, using only actual selected film media."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Episode
from app.contracts.delivered_film import DeliveredEpisodeEvidence, DeliveredFilmEvidence
from app.contracts.film_character_impact import (
    FilmAssetVersionImpact,
    FilmCharacterEpisodeUse,
    FilmCharacterVersionImpact,
    FilmCharacterWorkImpact,
    FilmClothingReferenceChange,
)
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmImageReference,
    CompleteFilmPinnedImageReference,
    ProductionFilmPort,
)
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import BusinessFlowService
from app.director.complete_film_plan import (
    SCHEMA_VERSION as COMPLETE_FILM_SCHEMA,
)
from app.director.complete_film_plan import (
    CompleteFilmPlanInput,
    GeneratedFilmSource,
    film_episode_key,
    film_media_key,
)
from app.director.delivered_film import delivery_from_receipt, retained_film_deliveries
from app.director.film_revision import FilmRevisionInput, ReplaceClip, ReplaceGeneration
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_plan_catalog import MasterRunPlanCatalog
from app.shared.errors import AppError


@dataclass(frozen=True)
class _SelectedClip:
    episode: int
    ordinal: int
    pins: tuple[CompleteFilmPinnedImageReference, ...]


@dataclass(frozen=True)
class _Work:
    title: str
    clip_counts: dict[int, int]
    selected: tuple[_SelectedClip, ...]

    def impact(
        self, asset_id: UUID, version_id: UUID | None, edited: set[int],
        *, purpose: str, previous_member_id: UUID | None = None,
    ) -> FilmCharacterWorkImpact:
        proven: dict[int, list[int]] = {}
        checked: dict[int, int] = {}
        for clip in self.selected:
            checked[clip.episode] = checked.get(clip.episode, 0) + 1
            if any(
                pin.source.purpose == purpose
                and pin.source.asset_id == asset_id
                and pin.source.asset_version_id == version_id
                and (purpose != "clothing"
                     or pin.source.asset_version_reference_id == previous_member_id)
                for pin in clip.pins
            ):
                proven.setdefault(clip.episode, []).append(clip.ordinal)
        # Other verified references don't rule out visual use of this asset elsewhere.
        # Legacy, manual and unselected material stays on the review list.
        review = [
            number for number, count in self.clip_counts.items()
            if number not in proven or checked.get(number, 0) != count
        ]
        return FilmCharacterWorkImpact(
            title=self.title,
            changed_episode_numbers=tuple(sorted(edited)),
            proven_uses=tuple(
                FilmCharacterEpisodeUse(episode_number=number, clip_ordinals=tuple(sorted(items)))
                for number, items in sorted(proven.items())
            ),
            review_episode_numbers=tuple(sorted(review)),
        )


@dataclass(frozen=True)
class _Change:
    source: CompleteFilmImageReference
    previous_version_id: UUID | None
    previous_member_id: UUID | None


def _image_refs(generation: object) -> tuple[CompleteFilmImageReference, ...]:
    return (generation.image_references or ()) if isinstance(
        generation, CompleteFilmDraftGeneration,
    ) else ()


def _asset_kind(purpose: str) -> Literal["character", "scene"]:
    return "scene" if purpose == "generic_reference" else "character"


def _reference_relation(ref: CompleteFilmImageReference) -> tuple[UUID, UUID | None]:
    return (
        ref.asset_version_id,
        ref.asset_version_reference_id if ref.purpose == "clothing" else None,
    )


def _explicit_changes(
    *, revision: FilmRevisionInput, before: CompleteFilmPlanInput,
    after: CompleteFilmPlanInput, observed: _Work,
) -> dict[_Change, set[int]]:
    before_episodes = {episode.episode_number: episode for episode in before.episodes}
    after_episodes = {episode.episode_number: episode for episode in after.episodes}
    clips = {(item.episode, item.ordinal): item.pins for item in observed.selected}
    edits: dict[_Change, set[int]] = {}
    for operation in revision.changes:
        number = operation.episode_number
        original = before_episodes[number]
        revised = after_episodes[number]
        old_refs: tuple[CompleteFilmImageReference, ...]
        if isinstance(operation, ReplaceGeneration):
            old = next(
                (item for item in original.generations if item.key == operation.generation_key),
                None,
            )
            old_refs = _image_refs(old)
            replacement = next(
                (item for item in revised.generations if item.key == operation.generation_key),
                None,
            )
            new_refs = _image_refs(replacement)
        elif isinstance(operation, ReplaceClip) and isinstance(
            operation.clip.source, GeneratedFilmSource,
        ):
            new_key = operation.clip.source.generation_key
            generation = next((item for item in revised.generations if item.key == new_key), None)
            new_refs = _image_refs(generation)
            ordinal = operation.clip_ordinal + 1
            old_refs = tuple(pin.source for pin in clips.get((number, ordinal), ()))
            old_source = original.clips[operation.clip_ordinal].source
            if isinstance(old_source, GeneratedFilmSource):
                proved_kinds = {_asset_kind(ref.purpose) for ref in old_refs}
                planned_refs = _image_refs(next(
                    (item for item in original.generations
                     if item.key == old_source.generation_key),
                    None,
                ))
                # A planned fallback for an unobserved kind identifies the old choice only;
                # the matching set of proved episodes always comes from selected receipts.
                old_refs += tuple(
                    ref for ref in planned_refs if _asset_kind(ref.purpose) not in proved_kinds
                )
        else:
            continue
        for source in new_refs:
            previous = [ref for ref in old_refs if ref.purpose == source.purpose]
            prior = {
                _reference_relation(ref) for ref in previous if ref.asset_id == source.asset_id
            }
            if _reference_relation(source) in prior:
                continue
            # An added scene or a different asset (even with the same display name)
            # is not a same-asset version change. Missing clothing stays unknown.
            if not prior and (previous or source.purpose == "generic_reference"):
                continue
            versions: tuple[tuple[UUID | None, UUID | None], ...] = (
                tuple(sorted(prior, key=lambda item: (str(item[0]), str(item[1]))))
                if prior else ((None, None),)
            )
            for version_id, member_id in versions:
                edits.setdefault(_Change(source, version_id, member_id), set()).add(number)
    return edits


class FilmReferenceImpactReader:
    """Resolve the movie's selected receipts, never a prompt or a current formal pointer."""

    def __init__(
        self, session: AsyncSession, *, project: Project, actor: User,
        catalog: MasterRunPlanCatalog, flows: BusinessFlowService, production: ProductionFilmPort,
    ) -> None:
        self.session = session
        self.project = project
        self.actor = actor
        self.catalog = catalog
        self.flows = flows
        self.production = production

    async def _original_consumption(
        self, selection: dict[str, object],
    ) -> tuple[CompleteFilmPinnedImageReference, ...]:
        try:
            origin = PlannedExecution.model_validate(selection.get("origin_execution"))
            candidate_id = UUID(str(selection.get("candidate_node_run_id")))
        except ValueError:
            return ()
        if (
            origin.actor_id != self.actor.id or origin.project_id != self.project.id
            or origin.workspace_id != self.project.workspace_id
        ):
            return ()
        origin_row = (await self.session.execute(
            select(
                DirectorMasterRunPlan,
                DirectorBusinessFlowInstance,
                DirectorBusinessFlowStepAttempt,
            )
            .join(DirectorMasterRun, DirectorMasterRun.id == DirectorMasterRunPlan.master_run_id)
            .join(DirectorBusinessFlowInstance,
                  DirectorBusinessFlowInstance.plan_id == DirectorMasterRunPlan.id)
            .join(DirectorBusinessFlowStepAttempt,
                  DirectorBusinessFlowStepAttempt.instance_id == DirectorBusinessFlowInstance.id)
            .join(DirectorBusinessFlowStep,
                  DirectorBusinessFlowStep.id == DirectorBusinessFlowStepAttempt.step_id)
            .where(
                DirectorMasterRun.project_id == self.project.id,
                DirectorMasterRun.workspace_id == self.project.workspace_id,
                DirectorMasterRun.actor_id == self.actor.id,
                DirectorMasterRunPlan.project_id == self.project.id,
                DirectorMasterRunPlan.created_by_actor_id == self.actor.id,
                DirectorMasterRunPlan.id == origin.plan_id,
                DirectorMasterRunPlan.master_run_id == origin.master_run_id,
                DirectorMasterRunPlan.revision == origin.plan_revision,
                DirectorMasterRunPlan.plan_hash == origin.plan_hash,
                DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
                DirectorBusinessFlowInstance.project_id == self.project.id,
                DirectorBusinessFlowInstance.supervisor_run_id == origin.master_run_id,
                DirectorBusinessFlowStep.project_id == self.project.id,
                DirectorBusinessFlowStep.step_key == "generate_media",
                DirectorBusinessFlowStepAttempt.project_id == self.project.id,
                DirectorBusinessFlowStepAttempt.plan_id == origin.plan_id,
                DirectorBusinessFlowStepAttempt.plan_revision == origin.plan_revision,
                DirectorBusinessFlowStepAttempt.control_epoch == origin.control_epoch,
                DirectorBusinessFlowStepAttempt.command_key == origin.command_key,
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.generate_media",
                DirectorBusinessFlowStepAttempt.node_run_id == candidate_id,
                DirectorBusinessFlowStepAttempt.status == "succeeded",
            )
        )).one_or_none()
        if origin_row is None:
            return ()
        plan, instance, attempt = origin_row
        number = instance.input_data.get("episode_number")
        key = instance.input_data.get("generation_key")
        if (
            type(number) is not int or not isinstance(key, str)
            or instance.flow_key != film_media_key(number, key)
            or attempt.receipt_ref is None
            or not await self.catalog.plan_confirmed(plan, lock=False)
        ):
            return ()
        facts_data = plan.plan_data.get("generation_facts")
        try:
            facts = CompleteFilmGenerationFacts.model_validate(
                facts_data.get(instance.flow_key) if isinstance(facts_data, dict) else None,
            )
        except ValidationError:
            return ()
        if not facts.pinned_image_references or not await self.production.proved_image_consumption(
            selection=selection, generation_receipt=attempt.receipt_ref,
            facts=facts, episode_number=number, generation_key=key,
        ):
            return ()
        return facts.pinned_image_references

    async def _delivery_selections(
        self, evidence: DeliveredEpisodeEvidence,
    ) -> dict[int, dict[str, object]]:
        try:
            snapshot = await self.production.original_delivery(
                project_id=self.project.id, evidence=evidence,
            )
        except (AppError, ValidationError):
            return {}
        matches: dict[int, dict[str, object]] = {}
        seen: set[int] = set()
        rows = snapshot.timeline.get("clips")
        if not isinstance(rows, list):
            return {}
        for clip in rows:
            if not isinstance(clip, dict):
                continue
            name = str(clip.get("id"))
            prefix = "film-clip-"
            suffix = name.removeprefix(prefix)
            source = clip.get("source")
            frozen = clip.get("selection_snapshot")
            if (
                not name.startswith(prefix) or not suffix.isascii() or not suffix.isdigit()
                or len(suffix) > 6 or int(suffix) < 1
            ):
                continue
            ordinal = int(suffix)
            if ordinal in seen:
                matches.pop(ordinal, None)
                continue
            seen.add(ordinal)
            if (
                not isinstance(source, dict) or source.get("kind") != "shot_formal"
                or not isinstance(frozen, dict)
            ):
                continue
            proofs = [
                proof for proof in snapshot.technical_selections
                if proof.get("stage") == "video"
                and proof.get("shot_id") == source.get("shot_id")
                and proof.get("artifact_id") == source.get("artifact_id")
                and proof.get("artifact_hash") == frozen.get("artifact_hash")
            ]
            if proofs and all(proof == proofs[0] for proof in proofs):
                matches[ordinal] = proofs[0]
        return matches

    async def _work(
        self, plan: DirectorMasterRunPlan, film: CompleteFilmPlanInput, *,
        delivered: DeliveredFilmEvidence | None = None, accepted: bool = True,
    ) -> _Work:
        counts = {episode.episode_number: len(episode.clips) for episode in film.episodes}
        if not accepted:
            return _Work(film.title, counts, ())
        receipts = {}
        frozen = {
            item.episode_number: item for item in delivered.episodes
        } if delivered is not None else retained_film_deliveries(plan.plan_data)
        if delivered is None:
            keys = {film_episode_key(number) for number in counts}
            keys.update(
                film_media_key(episode.episode_number, clip.source.generation_key)
                for episode in film.episodes for clip in episode.clips
                if isinstance(clip.source, GeneratedFilmSource)
            )
            receipts = {
                flow.flow_key: await self.flows.complete_film_receipts(flow.id)
                for flow in await self.flows.list_for_run(plan.master_run_id)
                if flow.plan_id == plan.id and flow.flow_key in keys
            }
        clips = []
        for episode in film.episodes:
            number = episode.episode_number
            evidence = frozen.get(number)
            raw = receipts.get(film_episode_key(number), {}).get("deliver")
            if evidence is None and raw is not None:
                try:
                    evidence = delivery_from_receipt(number, raw)
                except (AppError, ValidationError):
                    continue
            if evidence is not None:
                found = await self._delivery_selections(evidence)
            else:
                found = {}
                for ordinal, clip in enumerate(episode.clips, 1):
                    if not isinstance(clip.source, GeneratedFilmSource):
                        continue
                    key = film_media_key(number, clip.source.generation_key)
                    receipt = receipts.get(key, {}).get("adopt_media", {})
                    selection = receipt.get("technical_selection")
                    if isinstance(selection, dict) and (
                        receipt.get("node_run_id") == selection.get("candidate_node_run_id")
                        and receipt.get("artifact_id") == selection.get("artifact_id")
                        and receipt.get("artifact_hash") == selection.get("artifact_hash")
                    ):
                        found[ordinal] = selection
            for ordinal, selection in found.items():
                if ordinal <= len(episode.clips) and (pins := await self._original_consumption(
                    selection,
                )):
                    clips.append(_SelectedClip(number, ordinal, pins))
        return _Work(film.title, counts, tuple(clips))

    async def revision(
        self, plan: DirectorMasterRunPlan, *, revision: FilmRevisionInput,
        before: CompleteFilmPlanInput, after: CompleteFilmPlanInput,
        delivered: DeliveredFilmEvidence | None,
    ) -> tuple[FilmAssetVersionImpact, ...]:
        chosen = {
            (episode.episode_number, item.key)
            for episode in after.episodes for item in episode.generations if _image_refs(item)
        }
        prior_refs = {
            (episode.episode_number, item.key): _image_refs(item)
            for episode in before.episodes for item in episode.generations
        }
        if not any(
            (
                isinstance(change, ReplaceGeneration) and _image_refs(change.generation)
                and _image_refs(change.generation) != prior_refs.get(
                    (change.episode_number, change.generation_key), (),
                )
            )
            or (
                isinstance(change, ReplaceClip)
                and isinstance(change.clip.source, GeneratedFilmSource)
                and (change.episode_number, change.clip.source.generation_key) in chosen
            )
            for change in revision.changes
        ):
            return ()
        work = await self._work(
            plan, before, delivered=delivered, accepted=revision.base.kind != "pending",
        )
        changes = _explicit_changes(revision=revision, before=before, after=after, observed=work)
        grouped: dict[tuple[UUID, str, UUID | None, UUID, UUID | None, UUID | None], set[int]] = {}
        for change, edited in changes.items():
            next_id, member_id = _reference_relation(change.source)
            identity = (
                change.source.asset_id, change.source.purpose, change.previous_version_id,
                next_id, change.previous_member_id, member_id,
            )
            grouped.setdefault(identity, set()).update(edited)
        impacts: list[FilmAssetVersionImpact] = []
        for key, edited in grouped.items():
            asset_id, purpose, previous, next_id, prior_member, next_member = key
            kind = _asset_kind(purpose)
            target = (await self.session.execute(
                select(Asset.name, AssetVersion.version_number)
                .join(AssetVersion, AssetVersion.asset_id == Asset.id)
                .where(
                    Asset.id == asset_id, Asset.kind == kind,
                    Asset.project_id == self.project.id, AssetVersion.project_id == self.project.id,
                    AssetVersion.id == next_id,
                )
            )).one_or_none()
            if target is None:
                continue
            old_number = await self.session.scalar(select(AssetVersion.version_number).where(
                AssetVersion.id == previous, AssetVersion.asset_id == asset_id,
                AssetVersion.project_id == self.project.id,
            )) if previous is not None else None
            clothing = None
            if next_member is not None:
                member_rows = (await self.session.scalars(
                    select(AssetVersionReference).where(
                        AssetVersionReference.project_id == self.project.id,
                        AssetVersionReference.reference_role == "outfit",
                        AssetVersionReference.id.in_(
                            [item for item in (prior_member, next_member) if item is not None],
                        ),
                        AssetVersionReference.asset_version_id.in_(
                            [version for version in (previous, next_id) if version is not None],
                        ),
                    )
                )).all()
                labels = {(item.asset_version_id, item.id): item.label for item in member_rows}
                if (next_id, next_member) not in labels:
                    continue
                clothing = FilmClothingReferenceChange(
                    previous_member_id=prior_member,
                    previous_member_label=(
                        labels.get((previous, prior_member)) if previous and prior_member else None
                    ),
                    next_member_id=next_member, next_member_label=labels[next_id, next_member],
                )
            summary = FilmAssetVersionImpact(
                asset_id=asset_id, display_name=target.name,
                previous_version_id=previous, previous_version_number=old_number,
                next_version_id=next_id, next_version_number=target.version_number,
                works=(work.impact(
                    asset_id, previous, edited, purpose=purpose, previous_member_id=prior_member,
                ),),
            )
            impacts.append(summary if kind == "scene" else FilmCharacterVersionImpact(
                **summary.model_dump(), clothing_change=clothing,
            ))
        return tuple(impacts)

    async def adoption(self, version_id: UUID) -> FilmAssetVersionImpact | None:
        target = (await self.session.execute(
            select(Asset, AssetVersion)
            .join(AssetVersion, AssetVersion.asset_id == Asset.id)
            .where(
                Asset.project_id == self.project.id, AssetVersion.project_id == self.project.id,
                Asset.kind.in_(("character", "scene")), Asset.status != "recycled",
                AssetVersion.id == version_id, AssetVersion.status == "candidate",
            )
        )).one_or_none()
        if target is None:
            return None
        asset, candidate = target
        purpose = "generic_reference" if asset.kind == "scene" else "identity"
        previous = await self.session.scalar(select(AssetVersion).where(
            AssetVersion.id == asset.current_version_id, AssetVersion.asset_id == asset.id,
            AssetVersion.project_id == self.project.id, AssetVersion.status == "formal",
        ))
        if previous is None:
            return None
        plans = await self.session.scalars(
            select(DirectorMasterRunPlan)
            .join(DirectorMasterRun, DirectorMasterRun.current_plan_id == DirectorMasterRunPlan.id)
            .where(
                DirectorMasterRun.project_id == self.project.id,
                DirectorMasterRun.workspace_id == self.project.workspace_id,
                DirectorMasterRun.actor_id == self.actor.id,
                DirectorMasterRunPlan.project_id == self.project.id,
                DirectorMasterRunPlan.created_by_actor_id == self.actor.id,
                DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
            )
            .order_by(DirectorMasterRun.created_at, DirectorMasterRun.id)
        )
        works = []
        observed: set[int] = set()
        for plan in plans:
            if not await self.catalog.plan_confirmed(plan, lock=False):
                continue
            try:
                film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
            except ValidationError:
                continue
            work = await self._work(plan, film)
            observed.update(work.clip_counts)
            works.append(work.impact(asset.id, previous.id, set(), purpose=purpose))
        unscoped = set(await self.session.scalars(
            select(Episode.episode_number).where(Episode.project_id == self.project.id),
        )) - observed
        if unscoped:
            works.append(_Work(self.project.name, dict.fromkeys(unscoped, 0), ()).impact(
                asset.id, previous.id, set(), purpose=purpose,
            ))
        summary = FilmAssetVersionImpact(
            asset_id=asset.id, display_name=asset.name,
            previous_version_id=previous.id, previous_version_number=previous.version_number,
            next_version_id=candidate.id, next_version_number=candidate.version_number,
            works=tuple(works),
        )
        return summary if asset.kind == "scene" else FilmCharacterVersionImpact(
            **summary.model_dump(),
        )
