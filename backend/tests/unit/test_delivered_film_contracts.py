"""Delivered-film evidence and story-addition contracts reject incoherent facts."""

from decimal import Decimal
from uuid import uuid4

import pytest
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredFilmBase,
    DeliveredFilmEvidence,
    DeliveredMediaSource,
    DeliveredRenderMedia,
)
from app.contracts.film_story_additions import (
    FilmNewShot,
    FilmSceneAddition,
    FilmShotAddition,
    FilmStoryAdditionReceipt,
    added_shot_slots,
)
from app.contracts.film_story_updates import (
    FilmStoryMember,
    SceneStoryText,
    ShotStoryText,
    film_story_text_hash,
)
from pydantic import ValidationError

_DIGEST = "a" * 64


def _episode(number: int = 1, **overrides) -> dict:
    base = {
        "episode_number": number,
        "episode_id": uuid4(),
        "edit_session_id": uuid4(),
        "timeline_version": 1,
        "timeline_hash": _DIGEST,
        "export_id": uuid4(),
        "render_node_run_id": uuid4(),
        "mp4_artifact_id": uuid4(),
        "mp4_content_hash": _DIGEST,
    }
    base.update(overrides)
    return base


def _evidence(*episodes: dict) -> DeliveredFilmEvidence:
    return DeliveredFilmEvidence(
        base=DeliveredFilmBase(
            master_run_id=uuid4(),
            plan_id=uuid4(),
            plan_revision=1,
            plan_hash=_DIGEST,
        ),
        run_revision=1,
        story={},
        episodes=tuple(episodes),
    )


def test_episode_evidence_requires_subtitle_identity_and_hash_together() -> None:
    with pytest.raises(ValidationError):
        DeliveredEpisodeEvidence(**_episode(srt_artifact_id=uuid4()))
    with pytest.raises(ValidationError):
        DeliveredEpisodeEvidence(**_episode(srt_content_hash=_DIGEST))
    DeliveredEpisodeEvidence(**_episode(srt_artifact_id=uuid4(), srt_content_hash=_DIGEST))


def test_film_evidence_rejects_unordered_or_duplicate_episode_numbers() -> None:
    with pytest.raises(ValidationError):
        _evidence(_episode(2), _episode(1))
    with pytest.raises(ValidationError):
        _evidence(_episode(1), _episode(1))
    with pytest.raises(ValidationError):
        _evidence()
    _evidence(_episode(1), _episode(2))


def test_film_evidence_rejects_a_malformed_plan_hash_and_extra_facts() -> None:
    with pytest.raises(ValidationError):
        DeliveredFilmBase(
            master_run_id=uuid4(), plan_id=uuid4(), plan_revision=1, plan_hash="z" * 64
        )
    with pytest.raises(ValidationError):
        DeliveredFilmBase(
            master_run_id=uuid4(),
            plan_id=uuid4(),
            plan_revision=1,
            plan_hash=_DIGEST,
            unexpected=True,
        )


def test_render_media_requires_at_least_one_binding_per_original() -> None:
    original = DeliveredEpisodeEvidence(**_episode())
    with pytest.raises(ValidationError):
        DeliveredRenderMedia(original=original, bindings={})


def test_media_source_refuses_a_non_delivered_kind_or_empty_key() -> None:
    with pytest.raises(ValidationError):
        DeliveredMediaSource(kind="asset_version", generation_key="g")
    with pytest.raises(ValidationError):
        DeliveredMediaSource(kind="delivered_media", generation_key="")


def _shot(number: int) -> FilmNewShot:
    return FilmNewShot(
        shot_number=number,
        shot_type="medium",
        camera_move="static",
        duration_seconds=Decimal("3"),
        text=ShotStoryText(
            kind="shot",
            visual_description="v",
            dialogue="",
            image_prompt="p",
            video_prompt="q",
        ),
    )


def _scene_addition(episode_id) -> FilmSceneAddition:
    return FilmSceneAddition(
        kind="scene",
        parent=FilmStoryMember(
            kind="episode", episode_id=episode_id, version=1, text_hash="b" * 64
        ),
        episode_number=1,
        scene_number=2,
        location_name="Studio",
        time_of_day="day",
        text=SceneStoryText(kind="scene", synopsis="s"),
        shots=[_shot(1), _shot(2)],
    )


def _scene_members(addition: FilmSceneAddition, scene_id) -> tuple[FilmStoryMember, ...]:
    return (
        FilmStoryMember(
            kind="scene",
            episode_id=addition.parent.episode_id,
            scene_id=scene_id,
            version=1,
            text_hash=film_story_text_hash(addition.text),
        ),
        *(
            FilmStoryMember(
                kind="shot",
                episode_id=addition.parent.episode_id,
                scene_id=scene_id,
                shot_id=uuid4(),
                version=1,
                text_hash=film_story_text_hash(shot.text),
            )
            for shot in addition.shots
        ),
    )


def test_scene_addition_rejects_a_non_episode_parent_and_duplicate_shot_numbers() -> None:
    scene_id = uuid4()
    with pytest.raises(ValidationError):
        FilmSceneAddition(
            **{
                **_scene_addition(uuid4()).model_dump(),
                "parent": {
                    "kind": "scene",
                    "episode_id": str(uuid4()),
                    "scene_id": str(scene_id),
                    "version": 1,
                    "text_hash": "b" * 64,
                },
            },
        )
    with pytest.raises(ValidationError):
        FilmSceneAddition(
            **{
                **_scene_addition(uuid4()).model_dump(),
                "shots": [_shot(1).model_dump(), _shot(1).model_dump()],
            }
        )
    _scene_addition(uuid4())


def test_shot_addition_requires_a_scene_parent() -> None:
    scene_id = uuid4()
    with pytest.raises(ValidationError):
        FilmShotAddition(
            kind="shot",
            parent=FilmStoryMember(
                kind="episode", episode_id=uuid4(), version=1, text_hash="b" * 64
            ),
            episode_number=1,
            scene_number=2,
            shot=_shot(1),
        )
    FilmShotAddition(
        kind="shot",
        parent=FilmStoryMember(
            kind="scene",
            episode_id=uuid4(),
            scene_id=scene_id,
            version=1,
            text_hash="b" * 64,
        ),
        episode_number=1,
        scene_number=2,
        shot=_shot(1),
    )


def test_added_shot_slots_report_every_new_shot_with_its_scene() -> None:
    scene = _scene_addition(uuid4())
    assert added_shot_slots(scene) == ((2, 1), (2, 2))
    scene_id = uuid4()
    shot = FilmShotAddition(
        kind="shot",
        parent=FilmStoryMember(
            kind="scene",
            episode_id=uuid4(),
            scene_id=scene_id,
            version=1,
            text_hash="b" * 64,
        ),
        episode_number=1,
        scene_number=2,
        shot=_shot(7),
    )
    assert added_shot_slots(shot) == ((2, 7),)


def test_receipt_binds_every_created_member_to_its_actual_text_and_parent() -> None:
    addition = _scene_addition(uuid4())
    scene_id = uuid4()
    members = _scene_members(addition, scene_id)
    items = (uuid4(), uuid4(), uuid4())
    FilmStoryAdditionReceipt(addition=addition, members=members, proposal_item_ids=items)

    # A member whose text hash drifted from the approved addition is refused.
    with pytest.raises(ValidationError):
        FilmStoryAdditionReceipt(
            addition=addition,
            members=(members[0].model_copy(update={"text_hash": "c" * 64}), *members[1:]),
            proposal_item_ids=items,
        )
    # A member attached to a different parent than the addition names is refused.
    with pytest.raises(ValidationError):
        FilmStoryAdditionReceipt(
            addition=addition,
            members=tuple(m.model_copy(update={"scene_id": uuid4()}) for m in members),
            proposal_item_ids=items,
        )
    # Fewer proposal items than created members is refused.
    with pytest.raises(ValidationError):
        FilmStoryAdditionReceipt(addition=addition, members=members, proposal_item_ids=items[:2])
    # A duplicated proposal item across distinct members is refused.
    with pytest.raises(ValidationError):
        FilmStoryAdditionReceipt(
            addition=addition,
            members=members,
            proposal_item_ids=(items[0], items[0], items[2]),
        )


def test_receipt_for_a_shot_addition_requires_exactly_one_matching_member() -> None:
    scene_id = uuid4()
    episode_id = uuid4()
    shot = FilmShotAddition(
        kind="shot",
        parent=FilmStoryMember(
            kind="scene",
            episode_id=episode_id,
            scene_id=scene_id,
            version=1,
            text_hash="b" * 64,
        ),
        episode_number=1,
        scene_number=2,
        shot=_shot(3),
    )
    member = FilmStoryMember(
        kind="shot",
        episode_id=episode_id,
        scene_id=scene_id,
        shot_id=uuid4(),
        version=1,
        text_hash=film_story_text_hash(shot.shot.text),
    )
    FilmStoryAdditionReceipt(addition=shot, members=(member,), proposal_item_ids=(uuid4(),))
    with pytest.raises(ValidationError):
        FilmStoryAdditionReceipt(addition=shot, members=(member,), proposal_item_ids=())
    with pytest.raises(ValidationError):
        FilmStoryAdditionReceipt(
            addition=shot,
            members=(member,),
            proposal_item_ids=(uuid4(), uuid4()),
        )
