import json
from uuid import uuid4

import pytest
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.complete_film_plan import CompleteFilmPlanInput
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmRevisionBase,
    FilmRevisionInput,
    read_film_plan_section,
    revise_film_plan,
)
from app.shared.errors import ConflictError, ValidationAppError
from pydantic import ValidationError


@pytest.fixture
def base() -> FilmRevisionBase:
    return FilmRevisionBase(
        kind="pending", plan_id=uuid4(), plan_revision=2, plan_hash="f" * 64, run_revision=1,
    )


@pytest.fixture
def film() -> CompleteFilmPlanInput:
    binding = str(uuid4())
    shot = {"scene_number": 1, "shot_number": 1}
    selection = {"selection_rule": "approved_plan_technical_selection_v1"}
    frame = {
        **selection, "key": "frame", "draft_shot": shot,
        "execution": {"stage": "image_keyframe", "mode_id": "text_to_image",
                      "requested_binding_id": binding, "prompt": "旧桥灯" * 1000,
                      "output": {"aspect_ratio": "16:9"}},
    }
    video = {
        **selection, "key": "video", "draft_shot": shot,
        "first_frame": {"generation_key": "frame"},
        "execution": {"stage": "video", "mode_id": "first_frame",
                      "requested_binding_id": binding, "prompt": "水波",
                      "output": {"aspect_ratio": "16:9", "duration_seconds": 5}},
    }
    return CompleteFilmPlanInput.model_validate({
        "title": "河灯", "episodes": [
            {
                "episode_number": number, "title": f"第{number}集",
                "story_markdown": (
                    f"# 第{number}集：水巷\n## 场景1：桥 / 夜\n### 镜头1：远景\n"
                    + "桥边的灯影🌙" * 1200
                ),
                "clips": [{"source": {"kind": "generated_media", "generation_key": "video"},
                           "duration_seconds": 5, "subtitle": "河灯亮起"}],
                "generations": [frame, video],
            }
            for number in (2, 5)
        ],
    })


def test_section_pages_keep_unicode_and_bind_cursor_to_exact_selection(film, base):
    request = FilmPlanSectionInput(base=base, section="story", episode_number=2)
    page = read_film_plan_section(film, request=request, content_bytes=801)
    cursor = page.next_cursor
    assert cursor is not None
    assert len(page.items[0].fragment.encode()) <= 801
    fragments = []
    while True:
        item = page.items[0]
        fragments.append(item.fragment)
        assert item.start == sum(len(fragment) for fragment in fragments[:-1])
        assert item.end == sum(len(fragment) for fragment in fragments)
        if page.next_cursor is None:
            break
        page = read_film_plan_section(
            film, request=request.model_copy(update={"cursor": page.next_cursor}),
            content_bytes=801,
        )
    assert "".join(fragments) == film.episodes[0].story_markdown
    for replacement in (
        {"episode_number": 5},
        {"section": "generations", "generation_key": "frame"},
        {"base": base.model_copy(update={"plan_revision": 3})},
    ):
        with pytest.raises(ConflictError):
            read_film_plan_section(
                film, request=request.model_copy(update={**replacement, "cursor": cursor}),
            )
    generated = FilmPlanSectionInput(
        base=base, section="generations", episode_number=2, generation_key="frame",
    )
    page = read_film_plan_section(film, request=generated)
    parts = [page.items[0].fragment]
    while page.next_cursor:
        page = read_film_plan_section(
            film, request=generated.model_copy(update={"cursor": page.next_cursor}),
        )
        parts.append(page.items[0].fragment)
    assert json.loads("".join(parts)) == film.episodes[0].generations[0].model_dump(mode="json")


def test_revision_changes_exact_items_and_retains_siblings_and_dependencies(film, base):
    original = film.episodes[0]
    clip = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=base, section="clips", episode_number=2, clip_ordinal=0,
    )).items[0]
    generation = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=base, section="generations", episode_number=2, generation_key="frame",
    )).items[0]
    item = original.generations[0].model_dump(mode="json")
    item["execution"]["prompt"] = "晚灯"
    revision = FilmRevisionInput.model_validate({
        "base": base, "changes": [
            {"kind": "replace_generation", "episode_number": 2, "generation_key": "frame",
             "expected_hash": generation.item_hash, "generation": item},
            {"kind": "replace_clip", "episode_number": 2, "clip_ordinal": 0,
             "expected_hash": clip.item_hash,
             "clip": {**original.clips[0].model_dump(mode="json"), "subtitle": "桥灯次第亮起"}},
        ],
    })
    revised, changes, affected, preserved = revise_film_plan(film, revision)
    assert revised.episodes[1].model_dump() == film.episodes[1].model_dump()
    assert revised.episodes[0].story_markdown == original.story_markdown
    assert revised.episodes[0].generations[1] == original.generations[1]
    assert revised.episodes[0].clips[0].subtitle == "桥灯次第亮起"
    assert list(affected.items()) == [("2", ["frame", "video"])] and preserved == [5]
    assert "河灯亮起" in changes[1].before.summary
    assert "桥灯次第亮起" in changes[1].after.summary
    assert changes[0].before.truncated and "晚灯" in changes[0].after.summary

    with pytest.raises(ValidationError):
        DeliveryPlanProposalInput(complete_film=film, revision=revision)
    with pytest.raises(ValidationError):
        DeliveryPlanProposalInput.model_validate({"complete_film": film, "revision": None})
    with pytest.raises(ValidationAppError, match="只能替换一次"):
        revise_film_plan(film, revision.model_copy(update={"changes": [revision.changes[1]] * 2}))
    wrong = revision.changes[1].model_copy(update={"expected_hash": "0" * 64})
    with pytest.raises(ConflictError):
        revise_film_plan(film, revision.model_copy(update={"changes": [wrong]}))
    rewired = {**item, "after": ["video"]}
    broken = revision.model_dump(mode="json")
    broken["changes"][0]["generation"] = rewired
    with pytest.raises(ValidationError, match="不能形成循环"):
        revise_film_plan(film, FilmRevisionInput.model_validate(broken))


def test_story_fragment_replacement_rejects_overlap_and_keeps_rest_literal(film, base):
    page = read_film_plan_section(
        film, request=FilmPlanSectionInput(base=base, section="story", episode_number=5),
        content_bytes=35,
    )
    original = film.episodes[1].story_markdown
    fragment = page.items[0]
    replacement = fragment.fragment.replace("水巷", "纸灯")
    edit = FilmRevisionInput.model_validate({
        "base": base, "changes": [{
            "kind": "replace_story_segment", "episode_number": 5, "start": fragment.start,
            "end": fragment.end, "expected_hash": fragment.fragment_hash,
            "replacement": replacement,
        }],
    })
    revised, _, _, preserved = revise_film_plan(film, edit)
    assert revised.episodes[1].story_markdown == replacement + original[fragment.end:]
    assert preserved == [2]
    with pytest.raises(ValidationAppError, match="不能重叠"):
        revise_film_plan(film, edit.model_copy(update={"changes": [edit.changes[0]] * 2}))
    rekeyed = edit.changes[0].model_copy(update={
        "replacement": fragment.fragment.replace("第5集", "第7集"),
    })
    with pytest.raises(ValidationAppError, match="原有场景与镜头"):
        revise_film_plan(film, edit.model_copy(update={"changes": [rekeyed]}))


def test_story_read_can_address_a_late_shot_without_scanning_prior_pages(film, base):
    data = film.model_dump()
    body = data["episodes"][0]["story_markdown"]
    selected = "### 镜头8：特写\r\n画面：钟影。\r\n"
    prefix = f"{body}\r\n## 场景7：钟楼\r\n"
    following = "### 镜头9：远景\r\n画面：河。"
    data["episodes"][0]["story_markdown"] = prefix + selected + following
    request = FilmPlanSectionInput(
        base=base, section="story", episode_number=2, scene_number=7, shot_number=8,
    )
    page = read_film_plan_section(CompleteFilmPlanInput.model_validate(data), request=request)
    item = page.items[0]
    assert item.fragment == selected and item.start == len(prefix)
    assert item.end == item.range_end == len(prefix + selected) and page.next_cursor is None
    data["episodes"][0]["story_markdown"] += "\r\n" + selected
    with pytest.raises(ValidationAppError, match="唯一场景或镜头"):
        read_film_plan_section(CompleteFilmPlanInput.model_validate(data), request=request)
