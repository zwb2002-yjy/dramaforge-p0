"""Plan-facing views of a verified delivered work."""

from typing import cast

from app.contracts.delivered_film import (
    DELIVERED_FILM_INPUT,
    DELIVERED_RENDER_MEDIA,
    DeliveredEpisodeEvidence,
    DeliveredEpisodeSnapshot,
    DeliveredFilmEvidence,
    DeliveredFirstFrameBinding,
    DeliveredFirstFrameChoice,
    DeliveredMediaBinding,
    DeliveredMediaSource,
    DeliveredRenderMedia,
)
from app.contracts.production_film import CompleteFilmDraftGeneration
from app.director.complete_film_plan import CompleteFilmPlanInput, GeneratedFilmSource
from app.shared.errors import ConflictError

RETAINED_FILM_DELIVERIES = "retained_film_deliveries"


def delivered_film_stale() -> ConflictError:
    return ConflictError(
        "原作的方案、制作回执或交付文件已无法核对。",
        details={"code": "DELIVERED_FILM_INPUT_STALE"},
    )


def delivered_film_input(data: dict[str, object]) -> DeliveredFilmEvidence | None:
    raw = data.get(DELIVERED_FILM_INPUT)
    return DeliveredFilmEvidence.model_validate(raw) if raw is not None else None


def retained_film_deliveries(data: dict[str, object]) -> dict[int, DeliveredEpisodeEvidence]:
    episodes = [DeliveredEpisodeEvidence.model_validate(raw) for raw in cast(
        list[object], data.get(RETAINED_FILM_DELIVERIES, []),
    )]
    return {item.episode_number: item for item in episodes}


def delivered_render_media(data: dict[str, object], number: int) -> DeliveredRenderMedia | None:
    raw = data.get(DELIVERED_RENDER_MEDIA, {})
    if not isinstance(raw, dict):
        raise delivered_film_stale()
    value = raw.get(str(number))
    return DeliveredRenderMedia.model_validate(value) if value is not None else None


def delivery_from_receipt(number: int, receipt: dict[str, object]) -> DeliveredEpisodeEvidence:
    return DeliveredEpisodeEvidence.model_validate({
        "episode_number": number,
        **{key: receipt.get(key) for key in (
            "episode_id", "edit_session_id", "timeline_version", "timeline_hash", "export_id",
            "mp4_content_hash", "srt_content_hash",
        )},
        "render_node_run_id": receipt.get("node_run_id"),
        "mp4_artifact_id": receipt.get("artifact_id"),
        "srt_artifact_id": receipt.get("subtitle_artifact_id"),
    })


def delivered_film_draft(
    original: CompleteFilmPlanInput,
    snapshots: dict[int, DeliveredEpisodeSnapshot],
    inherited_frames: tuple[DeliveredFirstFrameBinding, ...] = (),
) -> tuple[
    CompleteFilmPlanInput, dict[int, dict[str, DeliveredMediaBinding]],
    tuple[DeliveredFirstFrameBinding, ...],
]:
    episodes = []
    media: dict[int, dict[str, DeliveredMediaBinding]] = {}
    frames: dict[tuple[int, str], DeliveredFirstFrameBinding] = {}
    for episode in original.episodes:
        snapshot = snapshots[episode.episode_number]
        generations = {item.key: item for item in episode.generations}
        actual = {str(clip["id"]): clip for clip in snapshot.timeline["clips"]}
        bindings: dict[str, DeliveredMediaBinding] = {}
        clips = []
        for index, clip in enumerate(episode.clips, 1):
            if isinstance(clip.audio_source, (GeneratedFilmSource, DeliveredMediaSource)):
                clip_id = f"film-clip-{index}"
                saved = actual.get(clip_id, {})
                audio_proof = next((item for item in snapshot.voice_selections
                                    if item.get("artifact_id") == saved.get("audio_id")), None)
                if audio_proof is None:
                    raise delivered_film_stale()
                audio_key = clip.audio_source.generation_key
                voice_target = audio_proof.get("narration_target")
                origin = {"source_kind": "shot_voice", "shot_id": audio_proof.get("shot_id")}
                if voice_target is not None:
                    from app.contracts.production_film import FilmNarrationTarget

                    target = FilmNarrationTarget.model_validate(voice_target)
                    if (
                        target.episode_id != snapshot.evidence.episode_id
                        or target.approval.segment_key != audio_key
                    ):
                        raise delivered_film_stale()
                    origin = {
                        "source_kind": "episode_narration", "episode_id": str(target.episode_id),
                        "segment_key": target.approval.segment_key,
                    }
                bindings[audio_key] = DeliveredMediaBinding.model_validate({
                    **origin, "clip_id": clip_id,
                    "artifact_id": audio_proof.get("artifact_id"),
                    "artifact_hash": audio_proof.get("artifact_hash"),
                })
                clip = clip.model_copy(update={"audio_source": DeliveredMediaSource(
                    kind="delivered_media", generation_key=audio_key,
                )})
            if not isinstance(clip.source, (GeneratedFilmSource, DeliveredMediaSource)):
                clips.append(clip)
                continue
            clip_id = f"film-clip-{index}"
            frozen = actual.get(clip_id, {})
            source = frozen.get("source")
            selection = frozen.get("selection_snapshot")
            if not isinstance(source, dict) or not isinstance(selection, dict):
                raise delivered_film_stale()
            binding = DeliveredMediaBinding.model_validate({
                "clip_id": clip_id, "source_kind": source.get("kind"),
                "shot_id": source.get("shot_id"), "artifact_id": source.get("artifact_id"),
                "artifact_hash": selection.get("artifact_hash"),
            })
            key = clip.source.generation_key
            if key in bindings and (
                bindings[key].model_dump(exclude={"clip_id"})
                != binding.model_dump(exclude={"clip_id"})
            ):
                raise delivered_film_stale()
            if not any(
                (item.get("shot_id"), item.get("artifact_id"), item.get("artifact_hash"))
                == (str(binding.shot_id), str(binding.artifact_id), binding.artifact_hash)
                for item in snapshot.technical_selections
            ):
                raise delivered_film_stale()
            bindings[key] = binding
            generation = generations.get(key)
            prior = next((item for item in inherited_frames if (
                item.choice.episode_number == episode.episode_number
                and (item.video.artifact_id == binding.artifact_id or (
                    isinstance(generation, CompleteFilmDraftGeneration)
                    and generation.first_frame is not None
                    and generation.first_frame.source == "delivered_plan_formal_keyframe"
                    and item.choice.generation_key == generation.first_frame.generation_key
                    and item.video.shot_id == binding.shot_id
                ))
            )), None)
            if prior is not None:
                frame = prior.model_copy(update={"original": snapshot.evidence, "video": binding})
                frames[(episode.episode_number, frame.choice.generation_key)] = frame
            elif isinstance(generation, CompleteFilmDraftGeneration) and generation.first_frame:
                proof = next((item for item in snapshot.technical_selections if (
                    item.get("stage") == "image_keyframe"
                    and item.get("shot_id") == str(binding.shot_id)
                )), None)
                if proof is None or binding.source_kind != "shot_formal":
                    raise delivered_film_stale()
                choice = DeliveredFirstFrameChoice(
                    episode_number=episode.episode_number,
                    generation_key=generation.first_frame.generation_key,
                    scene_number=generation.draft_shot.scene_number,
                    shot_number=generation.draft_shot.shot_number,
                )
                frame_key = (episode.episode_number, choice.generation_key)
                frames[frame_key] = DeliveredFirstFrameBinding(
                    choice=choice, original=snapshot.evidence, video=binding, frame_selection=proof,
                )
            clips.append(clip.model_copy(update={"source": DeliveredMediaSource(
                kind="delivered_media", generation_key=key,
            )}))
        media[episode.episode_number] = bindings
        episodes.append(episode.model_copy(update={"clips": clips, "generations": []}))
    revised = original.model_copy(update={
        "episodes": episodes, "story_updates": [], "story_additions": [],
    })
    return revised, media, tuple(frames.values())


def delivered_first_frame(
    evidence: DeliveredFilmEvidence | None, *, episode_number: int,
    generation: CompleteFilmDraftGeneration,
) -> DeliveredFirstFrameBinding | None:
    spec = generation.first_frame
    if spec is None or spec.source != "delivered_plan_formal_keyframe":
        return None
    if evidence is not None:
        for binding in evidence.first_frames:
            choice = binding.choice
            if (
                choice.episode_number == episode_number
                and choice.generation_key == spec.generation_key
                and (choice.scene_number, choice.shot_number) == (
                    generation.draft_shot.scene_number, generation.draft_shot.shot_number,
                )
            ):
                return binding
    raise delivered_film_stale()
