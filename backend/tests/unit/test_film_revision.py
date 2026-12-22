import json
from uuid import UUID, uuid4

import pytest
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.complete_film_plan import CompleteFilmClip, CompleteFilmPlanInput
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmRevisionBase,
    FilmRevisionInput,
    delivered_revision_impacts,
    read_film_plan_section,
    revise_film_plan,
)
from app.shared.errors import ConflictError, ValidationAppError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def base() -> FilmRevisionBase:
    return FilmRevisionBase(
        kind="pending", plan_id=uuid4(), plan_revision=2, plan_hash="f" * 64, run_revision=1,
    )


async def test_approved_story_updates_write_only_changed_fields_and_preserve_original_receipts(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.schemas.storyboard import (
        ShotCanvasUpdateBody,
    )
    from app.api.v1.storyboard import (
        update_shot_canvas,
    )
    from app.assets.models import ScriptDocument
    from app.contracts.film_story_updates import FilmStoryUpdate, ShotStoryText
    from app.director.agent_sources import AgentSourceBasis, read_formal_story_refs
    from app.director.business_flow_worker import _advance_complete_film
    from app.director.complete_film_plan import STORY_FLOW_KEY, read_film_story_members
    from app.director.master_runs import MasterRunService, pending_film_basis
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
    from app.shared.story_provenance import StoryEntityVersion
    from app.workers.complete_film import execute_complete_film_step
    from sqlalchemy import func, select
    from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn

    project, actor, thread = await seed_master_run_project(session)
    origin = await seed_master_run_turn(session, project, actor, thread)
    planner = MasterRunService(session, actor=actor, project=project)
    run = await planner.create_for_origin_turn(turn_id=origin.id, goal="修改两集中的指定镜头")

    async def frozen_timeline(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", frozen_timeline)
    draft = CompleteFilmPlanInput.model_validate({"title": "桥灯", "episodes": [
        {
            "episode_number": number, "title": "桥灯",
            "story_markdown": (
                f"# Episode {number} — 桥灯\n## Scene 1 — 桥 / day\n"
                "### Shot 1 — medium\nVisual: 桥头。\nDialogue: 算了。\n"
                "Camera: static\nDuration: 3"
            ),
            "clips": [{"source": {"kind": "public_material", "publication_id": str(uuid4()),
                                  "publication_item_id": str(uuid4()),
                                  "public_asset_link_id": str(uuid4())}, "duration_seconds": 2}],
        } for number in (1, 2)
    ]})

    async def adopt_film(plan_input: CompleteFilmPlanInput, turn, *, continue_after_apply=False):
        plan, proposal_id = await planner.propose_complete_film(
            turn, film=plan_input, source_basis=AgentSourceBasis(),
        )
        result = await ProposalService(session, actor=actor).partial_apply(
            project=project, proposal_id=proposal_id,
            apply_input=PartialApplyInput(
                decisions=[ProposalDecision(item_id=plan.decision_ref, decision="accepted")],
                continue_after_apply=continue_after_apply,
            ),
        )
        assert result.accepted == [plan.decision_ref], result.failed
        flows = planner._flows()
        [story] = [flow for flow in await flows.list_for_run(run.id)
                   if flow.flow_key == STORY_FLOW_KEY and flow.plan_id == plan.id]
        for _ in range(2):
            await _advance_complete_film(
                session, actor=actor, project=project, service=flows, instance=story,
                execute_step=execute_complete_film_step,
            )
        assert story.status == "succeeded"
        return plan, (await flows.complete_film_receipts(story.id))["apply_story"]

    first, initial = await adopt_film(draft, origin)
    first_id = UUID(initial["document"]["script_document_id"])
    episode_id = UUID(initial["episodes"]["1"]["episode_id"])
    sibling = initial["episodes"]["2"]

    async def revise(current, *, visual: str, prompt: str, dialogue: str | None = None):
        await planner.control(run_id=run.id, operation="pause", expected_revision=run.revision)
        [old] = [member for member in await read_film_story_members(
            session, project_id=project.id, episode_id=episode_id, lock=False,
        ) if isinstance(member.text, ShotStoryText)]
        updated = FilmStoryUpdate(
            before=old.member,
            after=old.text.model_copy(update={
                "visual_description": visual, "image_prompt": prompt,
                "dialogue": old.text.dialogue if dialogue is None else dialogue,
            }),
        )
        plan_input = CompleteFilmPlanInput.model_validate(current.plan_data["complete_film"])
        turn = await seed_master_run_turn(session, project, actor, thread)
        turn.master_run_id, turn.plan_revision = run.id, current.revision
        turn.intent_snapshot = {
            "intent": "revise_goal", "pending_film_basis": pending_film_basis(run, None),
        }
        return await adopt_film(
            plan_input.model_copy(update={"story_updates": [updated]}), turn,
            continue_after_apply=True,
        )

    prompt, prompt_result = await revise(first, visual="桥头。", prompt="桥头水波微动。")
    assert prompt_result["document"] == initial["document"]
    assert "proposal_id" not in prompt_result
    assert prompt_result["episodes"]["2"] == sibling
    [prompt_change] = prompt_result["story_update_receipts"]
    assert prompt_change["after"]["version"] == prompt_change["before"]["version"] + 1

    body, body_result = await revise(prompt, visual="桥头亮灯。", prompt="灯影随水摇曳。")
    assert body_result["document"]["script_document_id"] != str(first_id)
    assert body_result["episodes"]["2"] == sibling
    [body_change] = body_result["story_update_receipts"]
    assert body_change["before"] == prompt_change["after"]
    assert body_change["after"]["version"] == body_change["before"]["version"] + 2
    assert body_change["proposal_item_id"] in body_result["proposal_item_ids"]

    reverted, final = await revise(body, visual="桥头。", prompt="灯影随水摇曳。")
    assert final["document"]["story_hash"] == initial["document"]["story_hash"]
    assert final["document"]["script_document_id"] != str(first_id)
    assert final["episodes"]["2"] == sibling
    assert await session.scalar(select(func.count(ScriptDocument.id))) == 3
    [final_change] = final["story_update_receipts"]
    shot_id = UUID(final_change["after"]["shot_id"])
    owner_edit = await update_shot_canvas(
        project_id=project.id, shot_id=shot_id, user=actor, session=session, _csrf=None,
        body=ShotCanvasUpdateBody(
            expected_version=final_change["after"]["version"],
            visual_description="桥头。", shot_type="medium", camera_move="static",
            dialogue="主人已另存的对白。",
        ),
    )
    assert owner_edit.shot.dialogue == "主人已另存的对白。"
    restored, restored_result = await revise(
        reverted, visual="桥头。", prompt="灯影随水摇曳。", dialogue="算了。",
    )
    assert restored_result["document"] == final["document"]
    assert restored_result["episodes"]["2"] == sibling
    assert await session.scalar(select(func.count(ScriptDocument.id))) == 3
    [restored_change] = restored_result["story_update_receipts"]
    assert restored_result["proposal_item_ids"] == [restored_change["proposal_item_id"]]
    assert restored_change["after"]["version"] == owner_edit.shot.version + 1
    refs = await read_formal_story_refs(session, project=project, actor_id=actor.id, members=[
        StoryEntityVersion(kind="shot", id=shot_id, version=restored_change["after"]["version"]),
    ])
    assert {getattr(ref, "plan_id", None) for ref in refs} == {
        first.id, prompt.id, body.id, reverted.id, restored.id,
    }


@pytest.mark.parametrize("scope", ["caption", "local_fixed_version", "two_fixed_versions"])
def test_delivered_impact_tracks_exact_frame_and_audio_sources(base, scope):
    base = base.model_copy(update={"kind": "delivered"})
    asset_id = uuid4()

    def member():
        return {"kind": "asset_version", "asset_id": asset_id,
                "asset_version_id": uuid4(), "asset_version_reference_id": uuid4()}

    old_image, new_image, voice = member(), member(), member()
    original = CompleteFilmPlanInput.model_validate({
        "title": "桥灯", "episodes": [
            {"title": f"桥灯{number}", "episode_number": number, "story_markdown": "桥灯映水。",
             "clips": [{"source": old_image, "audio_source": voice,
                        "duration_seconds": 3, "subtitle": "乔灯映水。"}]}
            for number in (1, 2)
        ],
    })
    changed_numbers = [1, 2] if scope == "two_fixed_versions" else [2]
    changes = []
    for number in changed_numbers:
        page = read_film_plan_section(original, request=FilmPlanSectionInput(
            base=base, section="clips", episode_number=number, clip_ordinal=0,
        ))
        [item] = page.items
        clip = json.loads(item.fragment)
        if scope == "caption":
            clip["subtitle"] = "桥灯映水。"
        else:
            clip["source"] = new_image
        changes.append({"kind": "replace_clip", "episode_number": number, "clip_ordinal": 0,
                        "expected_hash": item.item_hash, "clip": clip})
    revised, _, affected, preserved = revise_film_plan(
        original, FilmRevisionInput.model_validate({"base": base, "changes": changes}),
    )
    assert all(keys == [] for keys in affected.values())
    assert preserved == ([] if len(changed_numbers) == 2 else [1])
    impacts = delivered_revision_impacts(
        original, revised, story_changes=set(), retained_deliveries=set(preserved),
        retained_edits=set(preserved), provider_calls={},
    )
    for impact in impacts:
        changed = impact.episode_number in changed_numbers
        assert impact.story == impact.audio == "retain"
        assert impact.caption_only is (scope == "caption" and changed)
        assert impact.visuals == ("review" if changed and scope != "caption" else "retain")
        assert impact.subtitles == ("redo" if changed and scope == "caption" else "retain")
        assert impact.export == impact.editing == ("redo" if changed else "retain")
        assert impact.new_provider_calls == 0
        original_clip = original.episodes[impact.episode_number - 1].clips[0]
        actual_clip = revised.episodes[impact.episode_number - 1].clips[0]
        assert actual_clip.audio_source == original_clip.audio_source
        if not changed:
            assert actual_clip == original_clip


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


def test_clip_layout_changes_bind_original_order_and_keep_generation_dependencies(film, base):
    episode = film.episodes[0]
    generated = episode.clips[0]
    first, second, extra = [CompleteFilmClip.model_validate({
        "source": {"kind": "asset_version", "asset_id": str(uuid4()),
                   "asset_version_id": str(uuid4()),
                   "asset_version_reference_id": str(uuid4())},
        "duration_seconds": 3, "subtitle": caption,
    }) for caption in ("原静图一", "原静图二", "新片段")]
    episode = episode.model_copy(update={"clips": [generated, first, second]})
    film = film.model_copy(update={"episodes": [episode, film.episodes[1]]})
    delivered = base.model_copy(update={"kind": "delivered"})
    original = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=delivered, section="clips", episode_number=2,
    ))
    scope = {"episode_number": 2, "expected_section_hash": original.section_hash}
    reorder = {**scope, "kind": "reorder_clips", "retained_ordinals": [2, 0]}
    remove = {**scope, "kind": "remove_clip", "clip_ordinal": 1,
              "expected_hash": original.items[1].item_hash}
    insert = {**scope, "kind": "insert_clip", "before_clip_ordinal": 0,
              "clip": extra.model_dump(mode="json")}

    def apply(*changes):
        return revise_film_plan(film, FilmRevisionInput.model_validate({
            "base": delivered, "changes": changes,
        }))

    updated, diffs, affected, preserved = apply(reorder, remove, insert)
    assert updated.episodes[0].clips == [second, extra, generated]
    assert updated.episodes[0].generations == episode.generations
    assert updated.episodes[1] == film.episodes[1] and preserved == [5]
    assert affected == {"2": []}
    assert diffs[0].before.summary == "1 → 3" and diffs[0].after.summary == "3 → 1"
    assert diffs[0].clip_impact.model_dump() == {
        "before_count": 3, "after_count": 3, "added_count": 1,
        "removed_count": 1, "reordered_count": 2, "removed_generation_keys": [],
    }
    assert "从本版成片移除" in diffs[1].after.summary and "原第 1 个片段" in diffs[2].after.summary

    cut, diffs, _, _ = apply({**remove, "clip_ordinal": 0,
                              "expected_hash": original.items[0].item_hash})
    assert cut.episodes[0].clips == [first, second]
    assert not cut.episodes[0].generations
    assert diffs[0].clip_impact.removed_generation_keys == ["frame", "video"]
    assert film.episodes[0] == episode and len(episode.generations) == 2

    with pytest.raises(ConflictError, match="剪辑原顺序已变化"):
        apply({**insert, "expected_section_hash": "2" * 64})
    with pytest.raises(ConflictError, match="原片段已变化"):
        apply({**remove, "expected_hash": "f" * 64})
    with pytest.raises(ValidationAppError, match="恰好包含"):
        apply({**reorder, "retained_ordinals": [2, 2]}, remove, insert)
    with pytest.raises(ValidationAppError, match="指向一个保留的原片段"):
        apply(remove, {**insert, "before_clip_ordinal": 1})


@pytest.mark.parametrize("retained_key", [None, "frame", "video"])
def test_reuse_fixed_visual_prunes_only_unneeded_generation(film, base, retained_key):
    earlier, target = film.episodes
    generated = CompleteFilmClip.model_validate({
        **target.clips[0].model_dump(mode="json"),
        "audio_source": {
            "kind": "asset_version", "asset_id": str(uuid4()),
            "asset_version_id": str(uuid4()), "asset_version_reference_id": str(uuid4()),
        },
    })
    clips = [generated]
    if retained_key:
        clips.append(CompleteFilmClip.model_validate({
            **generated.model_dump(mode="json"),
            "source": {"kind": "generated_media", "generation_key": retained_key},
        }))
    target = target.model_copy(update={"clips": clips})
    film = film.model_copy(update={"episodes": [earlier, target]})
    [clip] = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=base, section="clips", episode_number=target.episode_number, clip_ordinal=0,
    )).items
    selection = {
        **generated.model_dump(mode="json"),
        "source": {
            "kind": "asset_version", "asset_id": str(uuid4()),
            "asset_version_id": str(uuid4()), "asset_version_reference_id": str(uuid4()),
        },
    }
    change = {
        "kind": "replace_clip", "episode_number": target.episode_number, "clip_ordinal": 0,
        "expected_hash": clip.item_hash, "clip": selection,
    }
    revision = FilmRevisionInput.model_validate({"base": base, "changes": [change]})
    revised, [diff], affected, preserved = revise_film_plan(film, revision)
    assert revised.episodes[0] == earlier and preserved == [earlier.episode_number]
    assert revised.episodes[1].story_markdown == target.story_markdown
    assert revised.episodes[1].clips[0] == CompleteFilmClip.model_validate(selection)
    assert revised.episodes[1].clips[1:] == target.clips[1:]
    assert affected == {str(target.episode_number): []}
    assert revised.episodes[1].clips[0].audio_source == generated.audio_source
    assert film.episodes[1] == target and len(target.generations) == 2
    if retained_key == "video":
        assert revised.episodes[1].generations == target.generations
        assert diff.clip_impact is None
    elif retained_key == "frame":
        assert revised.episodes[1].generations == target.generations[:1]
        assert diff.clip_impact.removed_generation_keys == ["video"]
    else:
        assert revised.episodes[1].generations == []
        assert diff.clip_impact.model_dump() == {
            "before_count": 1, "after_count": 1, "added_count": 0, "removed_count": 0,
            "reordered_count": 0, "removed_generation_keys": ["frame", "video"],
        }
        [video] = read_film_plan_section(film, request=FilmPlanSectionInput(
            base=base, section="generations", episode_number=target.episode_number,
            generation_key="video",
        )).items
        command = json.loads(video.fragment)
        command["execution"]["prompt"] = "用户仍要制作此片段"
        contradictory = FilmRevisionInput.model_validate({"base": base, "changes": [
            change, {
                "kind": "replace_generation", "episode_number": target.episode_number,
                "generation_key": "video", "expected_hash": video.item_hash,
                "generation": command,
            },
        ]})
        with pytest.raises(ValidationAppError, match="不能同时编辑"):
            revise_film_plan(film, contradictory)


def test_additive_story_and_generation_can_be_planned_without_rewriting_siblings(film, base):
    episode = film.episodes[0]
    frozen_episode = {"kind": "episode", "episode_id": str(uuid4()),
                      "version": 4, "text_hash": "a" * 64}
    frozen_scene = {**frozen_episode, "kind": "scene", "scene_id": str(uuid4())}
    new_shot = {
        "shot_number": 1, "shot_type": "wide", "camera_move": "static", "duration_seconds": "3",
        "text": {"kind": "shot", "visual_description": "桥头拱门", "dialogue": "晚安。",
                 "image_prompt": "桥头拱门", "video_prompt": ""},
    }
    new_scene = {
        "kind": "add_formal_story", "episode_number": 2,
        "addition": {"kind": "scene", "episode_number": 2, "parent": frozen_episode,
                     "scene_number": 3, "location_name": "拱桥", "time_of_day": "night",
                     "text": {"kind": "scene", "synopsis": "灯下的桥"}, "shots": [new_shot]},
    }
    another = {
        "kind": "add_formal_story", "episode_number": 2,
        "addition": {"kind": "shot", "episode_number": 2, "parent": frozen_scene,
                     "scene_number": 1, "shot": {**new_shot, "shot_number": 2}},
    }
    generation = episode.generations[0].model_dump(mode="json")
    generation.update(key="new-still", draft_shot={"scene_number": 3, "shot_number": 1})
    generation["execution"]["prompt"] = "桥头拱门"
    generation_page = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=base, section="generations", episode_number=2,
    ))
    clips_page = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=base, section="clips", episode_number=2,
    ))
    insert_generation = {
        "kind": "insert_generation", "episode_number": 2,
        "expected_section_hash": generation_page.section_hash, "generation": generation,
    }
    insert_clip = {
        "kind": "insert_clip", "episode_number": 2,
        "expected_section_hash": clips_page.section_hash,
        "clip": {"source": {"kind": "generated_media", "generation_key": "new-still"},
                 "duration_seconds": 3},
    }

    def apply(*changes):
        return revise_film_plan(film, FilmRevisionInput.model_validate({
            "base": base, "changes": changes,
        }))

    revised, changes, affected, preserved = apply(
        new_scene, another, insert_generation, insert_clip,
    )
    assert revised.episodes[1] == film.episodes[1] and preserved == [5]
    assert revised.episodes[0].story_markdown == episode.story_markdown
    assert revised.episodes[0].generations[:2] == episode.generations
    assert len(revised.story_additions) == 2 and affected == {"2": ["new-still"]}
    assert changes[0].story_scene_number == 3 and changes[1].story_shot_number == 2
    assert "拱桥" in changes[0].after.summary and "桥头拱门" in changes[1].after.summary
    with pytest.raises(ConflictError, match="场次已存在"):
        apply({**new_scene, "addition": {**new_scene["addition"], "scene_number": 1}})
    with pytest.raises(ConflictError, match="镜头编号"):
        apply({**another, "addition": {**another["addition"], "shot": new_shot}})
    with pytest.raises(ConflictError, match="原生成范围已变化"):
        apply(new_scene, {**insert_generation, "expected_section_hash": "0" * 64}, insert_clip)
    with pytest.raises(ValidationAppError, match="本集片段或明确的首帧引用"):
        apply(new_scene, insert_generation)


def test_delivered_first_frame_is_not_an_authorization_for_another_keyframe_call(film, base):
    delivered = base.model_copy(update={"kind": "delivered"})
    episode = film.episodes[0]
    template = episode.generations[1].model_dump(mode="json")
    template.update(key="new-video", first_frame={
        "source": "delivered_plan_formal_keyframe", "generation_key": "frame",
    })
    generation_page = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=delivered, section="generations", episode_number=2,
    ))
    clips = read_film_plan_section(film, request=FilmPlanSectionInput(
        base=delivered, section="clips", episode_number=2,
    ))
    revision = FilmRevisionInput.model_validate({"base": delivered, "changes": [
        {"kind": "insert_generation", "episode_number": 2,
         "expected_section_hash": generation_page.section_hash, "generation": template},
        {"kind": "replace_clip", "episode_number": 2, "clip_ordinal": 0,
         "expected_hash": clips.items[0].item_hash,
         "clip": {"source": {"kind": "generated_media", "generation_key": "new-video"},
                  "duration_seconds": 5}},
    ]})
    revised, changes, affected, preserved = revise_film_plan(film, revision)
    assert [item.key for item in revised.episodes[0].generations] == ["new-video"]
    assert len(episode.generations) == 2 and preserved == [5]
    assert affected == {"2": ["new-video"]}
    assert changes[1].clip_impact.removed_generation_keys == ["frame", "video"]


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
