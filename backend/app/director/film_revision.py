"""Bounded reads and local edits of an exact complete-film draft."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.assets.script_import import parse_script_markdown, script_scope_range
from app.contracts.delivered_film import DeliveredFirstFrameChoice, DeliveredMediaSource
from app.contracts.film_character_impact import FilmAssetVersionImpact, FilmCharacterVersionImpact
from app.contracts.film_story_additions import (
    FilmSceneAddition,
    FilmStoryAddition,
    added_shot_slots,
)
from app.contracts.film_story_updates import FilmStoryUpdate, film_story_text_hash
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmGenerationInput,
    CompleteFilmNarrationGeneration,
    FilmGenerationKey,
)
from app.director.complete_film_plan import (
    CompleteFilmClip,
    CompleteFilmEpisodeInput,
    CompleteFilmPlanInput,
    FilmStoryUpdatePreview,
    GeneratedFilmSource,
    film_generation_dependencies,
)
from app.shared.errors import ConflictError, ValidationAppError

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
PositiveOrdinal = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
Offset = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
Section = Literal["index", "story", "clips", "generations"]


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FilmRevisionBase(_Frozen):
    kind: Literal["pending", "accepted", "delivered"]
    plan_id: UUID
    plan_revision: PositiveOrdinal
    plan_hash: Digest
    run_revision: PositiveOrdinal


class FilmPlanSectionInput(_Frozen):
    base: FilmRevisionBase
    section: Section
    episode_number: PositiveOrdinal | None = None
    clip_ordinal: Offset | None = None
    generation_key: FilmGenerationKey | None = None
    scene_number: PositiveOrdinal | None = None
    shot_number: PositiveOrdinal | None = None
    cursor: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}:[0-9]{1,10}:[0-9]{1,10}$")

    @model_validator(mode="after")
    def section_scope(self) -> Self:
        if (self.section == "index") != (self.episode_number is None):
            raise ValueError("Select an episode for story, clip or generation reads.")
        if self.clip_ordinal is not None and self.section != "clips":
            raise ValueError("A clip ordinal applies only to clips.")
        if self.generation_key is not None and self.section != "generations":
            raise ValueError("A generation key applies only to generation slots.")
        if (
            (self.scene_number is not None and self.section != "story")
            or (self.shot_number is not None and self.scene_number is None)
        ):
            raise ValueError("Select a scene in the story before selecting a shot.")
        return self


class FilmPlanSectionItem(_Frozen):
    ordinal: int
    episode_number: int
    generation_key: str | None
    encoding: Literal["json", "text"]
    start: int
    end: int
    range_start: int
    range_end: int
    total_chars: int
    item_hash: str
    fragment_hash: str
    fragment: str


class FilmPlanSectionRead(_Frozen):
    base: FilmRevisionBase
    section: Section
    episode_number: int | None
    total_items: int
    omitted_items_before: int
    omitted_items_after: int
    section_hash: str
    page_hash: str
    items: list[FilmPlanSectionItem]
    next_cursor: str | None
    delivered_first_frames: list[DeliveredFirstFrameChoice] = Field(default_factory=list)


def _episode(film: CompleteFilmPlanInput, number: int | None) -> CompleteFilmEpisodeInput:
    episode = next((episode for episode in film.episodes if episode.episode_number == number), None)
    if episode is None:
        raise ValidationAppError("指定的集号不在冻结的成片计划中。")
    return episode


@dataclass(frozen=True)
class _SectionRow:
    ordinal: int
    episode_number: int
    generation_key: str | None
    content: str
    source_start: int = 0


def _section_items(
    film: CompleteFilmPlanInput, request: FilmPlanSectionInput,
) -> list[_SectionRow]:
    if request.section == "index":
        return [
            _SectionRow(index, episode.episode_number, None, _json({
                "title": episode.title,
                "episode_number": episode.episode_number,
                "story_chars": len(episode.story_markdown),
                "clip_count": len(episode.clips),
                "generation_count": len(episode.generations),
            }))
            for index, episode in enumerate(film.episodes, 1)
        ]
    episode = _episode(film, request.episode_number)
    number = episode.episode_number
    if request.section == "story":
        story = episode.story_markdown
        if request.scene_number is None:
            return [_SectionRow(1, number, None, story)]
        start, end = script_scope_range(
            story, scene_number=request.scene_number, shot_number=request.shot_number,
        )
        return [_SectionRow(1, number, None, story[start:end], source_start=start)]
    if request.section == "clips":
        if request.clip_ordinal is not None and request.clip_ordinal >= len(episode.clips):
            raise ValidationAppError("指定的片段不在冻结的成片计划中。")
        return [
            _SectionRow(index, number, None, _clip_content(clip))
            for index, clip in enumerate(episode.clips)
            if request.clip_ordinal in (None, index)
        ]
    rows = [
        _SectionRow(index, number, generation.key, _generation_content(generation))
        for index, generation in enumerate(episode.generations, 1)
        if request.generation_key in (None, generation.key)
    ]
    if request.generation_key is not None and not rows:
        raise ValidationAppError("指定的生成槽不在冻结的成片计划中。")
    return rows


def _fragment(text: str, start: int, budget: int) -> str:
    """Select whole Unicode characters within the JSON-encoded content budget."""
    low, high = start, min(len(text), start + budget)
    while low < high:
        probe = (low + high + 1) // 2
        if len(_json(text[start:probe]).encode()) <= budget:
            low = probe
        else:
            high = probe - 1
    return text[start:low]


def read_film_plan_section(
    film: CompleteFilmPlanInput, *, request: FilmPlanSectionInput, content_bytes: int = 4096,
) -> FilmPlanSectionRead:
    rows = _section_items(film, request)
    item_hashes = [_digest(row.content) for row in rows]
    section_hash = _digest(_json(item_hashes))
    cursor_scope = _digest(_json({
        **request.model_dump(mode="json", exclude={"cursor"}), "section_hash": section_hash,
    }))
    start_index, start_char = 0, 0
    if request.cursor:
        scope, raw_index, raw_offset = request.cursor.split(":")
        start_index, start_char = int(raw_index), int(raw_offset)
        if (
            scope != cursor_scope or start_index >= len(rows)
            or start_char >= len(rows[start_index].content)
        ):
            raise ConflictError("分页游标不属于本轮冻结的计划和范围。")
    index, offset = start_index, start_char
    budget = max(32, min(4096, content_bytes))
    items: list[FilmPlanSectionItem] = []
    while index < len(rows) and len(items) < 8 and budget >= 32:
        row = rows[index]
        content = row.content
        part = _fragment(content, offset, budget)
        if not part:
            break
        end = offset + len(part)
        items.append(FilmPlanSectionItem(
            ordinal=row.ordinal, episode_number=row.episode_number,
            generation_key=row.generation_key,
            encoding="text" if request.section == "story" else "json",
            start=row.source_start + offset, end=row.source_start + end,
            range_start=row.source_start, range_end=row.source_start + len(content),
            total_chars=len(content), item_hash=item_hashes[index],
            fragment_hash=_digest(part), fragment=part,
        ))
        budget -= len(_json(part).encode()) + 220
        index, offset = (index + 1, 0) if end == len(content) else (index, end)
    return FilmPlanSectionRead(
        base=request.base, section=request.section, episode_number=request.episode_number,
        total_items=len(rows), omitted_items_before=start_index,
        omitted_items_after=max(0, len(rows) - start_index - len(items)),
        section_hash=section_hash,
        page_hash=_digest(_json([item.model_dump(mode="json") for item in items])),
        items=items,
        next_cursor=f"{cursor_scope}:{index}:{offset}" if index < len(rows) else None,
    )


class ReplaceStorySegment(_Frozen):
    kind: Literal["replace_story_segment"]
    episode_number: PositiveOrdinal
    start: Offset
    end: PositiveOrdinal
    expected_hash: Digest
    replacement: str

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if self.start >= self.end:
            raise ValueError("Select a nonempty range of the original story.")
        return self


class ReplaceClip(_Frozen):
    kind: Literal["replace_clip"]
    episode_number: PositiveOrdinal
    clip_ordinal: Offset
    expected_hash: Digest
    clip: CompleteFilmClip


class InsertClip(_Frozen):
    kind: Literal["insert_clip"]
    episode_number: PositiveOrdinal
    expected_section_hash: Digest
    # A missing ordinal appends after the final retained original clip.
    before_clip_ordinal: Offset | None = None
    clip: CompleteFilmClip


class RemoveClip(_Frozen):
    kind: Literal["remove_clip"]
    episode_number: PositiveOrdinal
    expected_section_hash: Digest
    clip_ordinal: Offset
    expected_hash: Digest


class ReorderClips(_Frozen):
    kind: Literal["reorder_clips"]
    episode_number: PositiveOrdinal
    expected_section_hash: Digest
    retained_ordinals: list[Offset] = Field(min_length=1)


class ReplaceGeneration(_Frozen):
    kind: Literal["replace_generation"]
    episode_number: PositiveOrdinal
    generation_key: FilmGenerationKey
    expected_hash: Digest
    generation: CompleteFilmGenerationInput


class InsertGeneration(_Frozen):
    kind: Literal["insert_generation"]
    episode_number: PositiveOrdinal
    expected_section_hash: Digest
    generation: CompleteFilmDraftGeneration | CompleteFilmNarrationGeneration


class UpdateFormalStory(_Frozen):
    kind: Literal["update_formal_story"]
    episode_number: PositiveOrdinal
    update: FilmStoryUpdate


class AddFormalStory(_Frozen):
    kind: Literal["add_formal_story"]
    episode_number: PositiveOrdinal
    addition: FilmStoryAddition

    @model_validator(mode="after")
    def matching_episode(self) -> Self:
        if self.addition.episode_number != self.episode_number:
            raise ValueError("The addition must use the same episode as the revision operation.")
        return self


FilmRevisionOperation = Annotated[
    ReplaceStorySegment | ReplaceClip | InsertClip | RemoveClip | ReorderClips
    | ReplaceGeneration | InsertGeneration | UpdateFormalStory | AddFormalStory,
    Field(discriminator="kind"),
]


class FilmRevisionInput(_Frozen):
    base: FilmRevisionBase
    changes: list[FilmRevisionOperation] = Field(min_length=1)
    max_total_provider_calls: int | None = Field(default=None, strict=True, ge=0, le=1000)


class FilmRevisionValue(_Frozen):
    hash: Digest
    summary: str
    truncated: bool


class FilmRevisionClipImpact(_Frozen):
    before_count: int
    after_count: int
    added_count: int
    removed_count: int
    reordered_count: int
    removed_generation_keys: list[str]


class FilmRevisionChange(_Frozen):
    kind: Literal[
        "replace_story_segment", "replace_clip", "replace_generation", "update_formal_story",
        "insert_clip", "remove_clip", "reorder_clips", "add_formal_story", "insert_generation",
    ]
    episode_number: int
    clip_ordinal: int | None = None
    generation_key: str | None = None
    story_start: int | None = None
    story_end: int | None = None
    story_entity_id: UUID | None = None
    story_scene_number: int | None = None
    story_shot_number: int | None = None
    clip_impact: FilmRevisionClipImpact | None = None
    before: FilmRevisionValue
    after: FilmRevisionValue


class FilmRevisionProviderCalls(_Frozen):
    before_total: int
    after_total: int
    before_new: int
    after_new: int


class FilmRevisionEpisodeImpact(_Frozen):
    episode_number: PositiveOrdinal
    story: Literal["retain", "review"]
    visuals: Literal["retain", "review"]
    audio: Literal["retain", "review"]
    subtitles: Literal["retain", "redo"]
    editing: Literal["retain", "redo"]
    export: Literal["retain", "redo"]
    caption_only: bool
    new_provider_calls: int = Field(ge=0)


class FilmRevisionDiff(_Frozen):
    base: FilmRevisionBase
    changes: list[FilmRevisionChange]
    affected_generation_keys: dict[str, list[str]]
    preserved_episode_numbers: list[int]
    provider_calls: FilmRevisionProviderCalls
    model_choice_flow_key: str | None = Field(default=None, exclude_if=lambda value: value is None)
    episode_impacts: list[FilmRevisionEpisodeImpact] | None = None
    character_version_impacts: tuple[FilmCharacterVersionImpact, ...] | None = Field(
        default=None, exclude_if=lambda value: not value,
    )
    scene_version_impacts: tuple[FilmAssetVersionImpact, ...] | None = Field(
        default=None, exclude_if=lambda value: not value,
    )


def delivered_revision_impacts(
    original: CompleteFilmPlanInput,
    revised: CompleteFilmPlanInput,
    *,
    story_changes: set[int],
    retained_deliveries: set[int],
    retained_edits: set[int],
    provider_calls: dict[int, int],
) -> list[FilmRevisionEpisodeImpact]:
    """Compare exact frozen clip instructions; old files are retained only by receipt."""
    old = {episode.episode_number: episode for episode in original.episodes}

    def timing(clip: CompleteFilmClip) -> tuple[float, float, float | None]:
        return clip.duration_seconds, clip.source_in_seconds, clip.source_out_seconds

    def audio_input(clip: CompleteFilmClip) -> tuple[object, object]:
        # A video without a separate audio track may contain its own audio.
        return clip.audio_source, clip.source if clip.audio_source is None else None

    results = []
    for episode in revised.episodes:
        number = episode.episode_number
        prior = old[number]
        pairs = list(zip(prior.clips, episode.clips, strict=False))
        same_count = len(prior.clips) == len(episode.clips)
        same_story = number not in story_changes and prior.story_markdown == episode.story_markdown
        same_visuals = same_count and all(
            a.source == b.source and timing(a) == timing(b) for a, b in pairs
        )
        same_audio = same_count and all(
            audio_input(a) == audio_input(b) and timing(a) == timing(b) for a, b in pairs
        )
        same_subtitles = same_count and all(
            a.subtitle == b.subtitle and a.duration_seconds == b.duration_seconds for a, b in pairs
        )
        new_calls = provider_calls.get(number, 0)
        export_retained = number in retained_deliveries
        results.append(FilmRevisionEpisodeImpact(
            episode_number=number,
            story="retain" if same_story else "review",
            visuals="retain" if same_visuals else "review",
            audio="retain" if same_audio else "review",
            subtitles="retain" if same_subtitles else "redo",
            editing="retain" if export_retained or number in retained_edits else "redo",
            export="retain" if export_retained else "redo",
            caption_only=(
                same_story and same_visuals and same_audio and not same_subtitles
                and not export_retained and new_calls == 0
                and prior.generations == episode.generations
            ),
            new_provider_calls=new_calls,
        ))
    return results


def _value(
    canonical: str, summary: str | None = None, *, focus: int = 0,
) -> FilmRevisionValue:
    text = canonical if summary is None else summary
    start = min(max(0, focus - 120), max(0, len(text) - 480))
    return FilmRevisionValue(
        hash=_digest(canonical), summary=text[start:start + 480], truncated=len(text) > 480,
    )


def _changed_fields(before: dict[str, object], after: dict[str, object]) -> tuple[str, str]:
    changed = sorted(key for key in (before.keys() | after.keys())
                     if before.get(key) != after.get(key))
    return (
        _json({key: before.get(key) for key in changed}),
        _json({key: after.get(key) for key in changed}),
    )


def _pair(
    before: str, after: str, *, before_summary: str | None = None,
    after_summary: str | None = None,
) -> tuple[FilmRevisionValue, FilmRevisionValue]:
    left = before if before_summary is None else before_summary
    right = after if after_summary is None else after_summary
    focus = next(
        (index for index, (a, b) in enumerate(zip(left, right, strict=False)) if a != b),
        min(len(left), len(right)),
    )
    return _value(before, left, focus=focus), _value(after, right, focus=focus)


def describe_formal_revision(
    change: FilmRevisionChange, update: FilmStoryUpdatePreview,
) -> FilmRevisionChange:
    if change.episode_number != update.episode_number:
        raise ValidationAppError("改稿对象不属于所声明的集号。")
    left, right = update.before_text.model_dump(mode="json"), update.after.model_dump(mode="json")
    before_summary, after_summary = _changed_fields(left, right)
    return change.model_copy(update={
        "before": _value(_json(left), before_summary),
        "after": _value(_json(right), after_summary),
    })


def _clip_pair(
    before: CompleteFilmClip, after: CompleteFilmClip,
) -> tuple[FilmRevisionValue, FilmRevisionValue]:
    left, right = before.model_dump(mode="json"), after.model_dump(mode="json")
    labels = {
        "source": "素材", "duration_seconds": "时长（秒）", "source_in_seconds": "入点（秒）",
        "source_out_seconds": "出点（秒）", "subtitle": "字幕", "audio_source": "音轨",
    }
    before_summary, after_summary = _changed_fields(
        {labels[key]: value for key, value in left.items()},
        {labels[key]: value for key, value in right.items()},
    )
    return _pair(
        _json(left), _json(right), before_summary=before_summary, after_summary=after_summary,
    )


def _clip_content(clip: CompleteFilmClip) -> str:
    return _json(clip.model_dump(mode="json"))


def _clip_section_hash(clips: Sequence[CompleteFilmClip]) -> str:
    return _digest(_json([_digest(_clip_content(clip)) for clip in clips]))


def _clip_order_summary(ordinals: Sequence[int]) -> str:
    return " → ".join(str(ordinal + 1) for ordinal in ordinals) or "没有保留的原片段"


def _apply_clip_layout(
    clips: list[CompleteFilmClip], *, removed: set[int],
    additions: dict[int | None, list[CompleteFilmClip]], order: ReorderClips | None,
) -> tuple[list[CompleteFilmClip], int]:
    retained = [index for index in range(len(clips)) if index not in removed]
    retained_ids = set(retained)
    ordered = retained if order is None else order.retained_ordinals
    if order is not None and (len(ordered) != len(retained) or set(ordered) != retained_ids):
        raise ValidationAppError("重新排序必须恰好包含每个保留的原片段一次。")
    if order is not None and ordered == retained:
        raise ValidationAppError("重新排序必须改变保留片段之间的顺序。")
    if any(index is not None and index not in retained_ids for index in additions):
        raise ValidationAppError("插入位置必须指向一个保留的原片段，或使用片尾位置。")
    result = [clip for index in ordered for clip in (*additions.get(index, ()), clips[index])]
    result.extend(additions.get(None, ()))
    if not result:
        raise ValidationAppError("每集至少需要保留一个可交付的片段。")
    return result, sum(left != right for left, right in zip(retained, ordered, strict=True))


def _retain_used_generations(
    generations: list[CompleteFilmGenerationInput], clips: list[CompleteFilmClip],
) -> tuple[list[CompleteFilmGenerationInput], list[str]]:
    used = {source.generation_key for clip in clips
            for source in (clip.source, clip.audio_source)
            if isinstance(source, GeneratedFilmSource)}
    used.update(command.first_frame.generation_key for command in generations
                if command.key in used and isinstance(command, CompleteFilmDraftGeneration)
                and command.first_frame is not None
                and command.first_frame.source == "approved_plan_formal_keyframe")
    removed = [command.key for command in generations if command.key not in used]
    removed_keys = set(removed)
    kept = [
        command.model_copy(update={
            "after": [key for key in command.after if key not in removed_keys],
        })
        for command in generations if command.key in used
    ]
    return kept, removed


def _generation_pair(
    before: CompleteFilmGenerationInput, after: CompleteFilmGenerationInput,
) -> tuple[FilmRevisionValue, FilmRevisionValue]:
    left, right = before.model_dump(mode="json"), after.model_dump(mode="json")
    before_summary, after_summary = _changed_fields(
        {**left, "execution": None, **before.execution.model_dump(mode="json")},
        {**right, "execution": None, **after.execution.model_dump(mode="json")},
    )
    return _pair(
        _json(left), _json(right), before_summary=before_summary, after_summary=after_summary,
    )


def _generation_content(generation: CompleteFilmGenerationInput) -> str:
    return _json(generation.model_dump(mode="json"))


def film_generation_hash(generation: CompleteFilmGenerationInput) -> str:
    return _digest(_generation_content(generation))


def _generation_section_hash(generations: Sequence[CompleteFilmGenerationInput]) -> str:
    return _digest(_json([film_generation_hash(command) for command in generations]))


def _story_slots_for_generation(
    episode: CompleteFilmEpisodeInput, *,
    pending: Sequence[FilmStoryAddition], operations: Sequence[FilmRevisionOperation],
) -> set[tuple[int, int]]:
    new = [operation.addition for operation in operations if isinstance(operation, AddFormalStory)]
    inserting_generation = any(isinstance(operation, InsertGeneration) for operation in operations)
    if not new and not inserting_generation:
        return set()
    original = parse_script_markdown(episode.story_markdown)
    if original.episode_number != episode.episode_number:
        raise ConflictError("原分集编号与冻结剧本不一致。")
    pending_scenes = {addition.scene_number for addition in pending
                      if isinstance(addition, FilmSceneAddition)}
    existing_scenes = {scene.scene_number for scene in original.scenes} - pending_scenes
    occupied = {(scene.scene_number, shot.shot_number)
                for scene in original.scenes for shot in scene.shots}
    added = {slot for addition in pending for slot in added_shot_slots(addition)}
    for addition in new:
        if isinstance(addition, FilmSceneAddition):
            if addition.scene_number in existing_scenes or addition.scene_number in pending_scenes:
                raise ConflictError("指定场次已存在，新增不能覆盖原场次。")
            pending_scenes.add(addition.scene_number)
        elif addition.scene_number not in existing_scenes:
            raise ValidationAppError("新增镜头必须选择既有正式场次；新场的镜头随场次一起声明。")
        slots = set(added_shot_slots(addition))
        if slots.intersection(occupied) or slots.intersection(added):
            raise ConflictError("新增镜头编号与原剧本或本轮其他新增项冲突。")
        added.update(slots)
    return occupied | added


def _check_value(expected: str, before: FilmRevisionValue, after: FilmRevisionValue) -> None:
    if before.hash != expected:
        raise ConflictError("原计划片段或生成槽已变化，请重新读取冻结内容。")
    if before.hash == after.hash:
        raise ValidationAppError("局部修订必须包含实际变化。")


def _generation_identity(command: CompleteFilmGenerationInput) -> tuple[object, ...]:
    data = command.model_dump()
    return (
        command.key, command.execution.stage, data.get("shot_id"), data.get("draft_shot"),
        isinstance(command, CompleteFilmNarrationGeneration),
    )


def _story_structure(story: str) -> tuple[int, tuple[tuple[int, tuple[int, ...]], ...]]:
    script = parse_script_markdown(story)
    return script.episode_number, tuple(
        (scene.scene_number, tuple(shot.shot_number for shot in scene.shots))
        for scene in script.scenes
    )


def _edit_episode(
    episode: CompleteFilmEpisodeInput, changes: Sequence[FilmRevisionOperation],
    pending_additions: Sequence[FilmStoryAddition] = (),
) -> tuple[CompleteFilmEpisodeInput, list[FilmRevisionChange]]:
    clips = list(episode.clips)
    generations = list(episode.generations)
    generation_indices = {command.key: index for index, command in enumerate(generations)}
    available_slots = _story_slots_for_generation(
        episode, pending=pending_additions, operations=changes,
    )
    generation_section_hash: str | None = None
    inserted_generations: set[str] = set()
    edited_clips: set[int] = set()
    reused_visuals: dict[str, int] = {}
    removed_clips: set[int] = set()
    additions: dict[int | None, list[CompleteFilmClip]] = {}
    order: ReorderClips | None = None
    layout_change: int | None = None
    original_section_hash: str | None = None
    edited_generations: set[str] = set()
    segments: list[ReplaceStorySegment] = []
    diffs: list[FilmRevisionChange] = []
    for change in changes:
        ordinal = start = end = None
        generation_key = None
        if isinstance(change, AddFormalStory):
            addition = change.addition
            shot_number = (
                None if isinstance(addition, FilmSceneAddition) else addition.shot.shot_number
            )
            addition_json = _json(addition.model_dump(mode="json", exclude={"parent", "kind"}))
            diffs.append(FilmRevisionChange(
                kind=change.kind, episode_number=episode.episode_number,
                story_scene_number=addition.scene_number, story_shot_number=shot_number,
                before=_value("null", "原剧本没有这项新增内容"), after=_value(addition_json),
            ))
            continue
        if isinstance(change, UpdateFormalStory):
            proposed_text = change.update.after
            diffs.append(FilmRevisionChange(
                kind=change.kind, episode_number=episode.episode_number,
                before=FilmRevisionValue(
                    hash=change.update.before.text_hash, summary="", truncated=False,
                ),
                after=FilmRevisionValue(hash=film_story_text_hash(proposed_text),
                                        summary="", truncated=False),
                story_entity_id=change.update.before.entity_id,
            ))
            continue
        if isinstance(change, ReplaceStorySegment):
            if change.end > len(episode.story_markdown):
                raise ValidationAppError("故事修订范围超出冻结文本。")
            before, after = _pair(
                episode.story_markdown[change.start:change.end], change.replacement,
            )
            segments.append(change)
            start, end = change.start, change.end
        elif isinstance(change, InsertClip | RemoveClip | ReorderClips):
            if original_section_hash is None:
                original_section_hash = _clip_section_hash(episode.clips)
            if change.expected_section_hash != original_section_hash:
                raise ConflictError("剪辑原顺序已变化，请重新读取完整片段范围。")
            if layout_change is None:
                layout_change = len(diffs)
            if isinstance(change, InsertClip):
                ordinal = change.before_clip_ordinal
                additions.setdefault(ordinal, []).append(change.clip)
                place = "片尾" if ordinal is None else f"原第 {ordinal + 1} 个片段之前"
                before = _value("null", f"{place}尚未插入此片段")
                after = _value(_clip_content(change.clip),
                               f"插入到{place}\n{_clip_content(change.clip)}")
            elif isinstance(change, RemoveClip):
                ordinal = change.clip_ordinal
                if ordinal >= len(clips) or ordinal in edited_clips or ordinal in removed_clips:
                    raise ValidationAppError("删除必须选择一个尚未修改的原片段，且只能删除一次。")
                original_clip = _clip_content(episode.clips[ordinal])
                if change.expected_hash != _digest(original_clip):
                    raise ConflictError("要删除的原片段已变化，请重新读取。")
                removed_clips.add(ordinal)
                before = _value(original_clip)
                after = _value("null", "从本版成片移除，原素材和任务回执保留")
            else:
                if order is not None:
                    raise ValidationAppError("同一集只能提交一次完整的片段排序。")
                order = change
                # Validated and described after all removals have been collected.
                before = _value("null")
                after = before
            diffs.append(FilmRevisionChange(
                kind=change.kind, episode_number=episode.episode_number, clip_ordinal=ordinal,
                before=before, after=after,
            ))
            continue
        elif isinstance(change, ReplaceClip):
            index = change.clip_ordinal
            if index >= len(clips) or index in edited_clips or index in removed_clips:
                raise ValidationAppError("片段编号必须存在且只能替换一次。")
            previous_clip = episode.clips[index]
            before, after = _clip_pair(previous_clip, change.clip)
            if isinstance(previous_clip.source, GeneratedFilmSource) and not isinstance(
                change.clip.source, GeneratedFilmSource | DeliveredMediaSource,
            ):
                reused_visuals.setdefault(previous_clip.source.generation_key, len(diffs))
            edited_clips.add(index)
            clips[index] = change.clip
            ordinal = index
        elif isinstance(change, InsertGeneration):
            if generation_section_hash is None:
                generation_section_hash = _generation_section_hash(episode.generations)
            if change.expected_section_hash != generation_section_hash:
                raise ConflictError("原生成范围已变化，请重新读取。")
            command = change.generation
            key = command.key
            slot = command.draft_shot if isinstance(command, CompleteFilmDraftGeneration) else None
            if slot is not None and (slot.scene_number, slot.shot_number) not in available_slots:
                raise ValidationAppError("新增生成必须引用本集已有或明确新增的逻辑镜头。")
            if key in generation_indices or key in inserted_generations:
                raise ValidationAppError("新增生成项必须使用全新的生成名称。")
            inserted_generations.add(key)
            generations.append(command)
            diffs.append(FilmRevisionChange(
                kind=change.kind, episode_number=episode.episode_number,
                generation_key=key, story_scene_number=slot.scene_number if slot else None,
                story_shot_number=slot.shot_number if slot else None,
                before=_value("null", "原方案没有这项生成"),
                after=_value(_generation_content(command)),
            ))
            continue
        else:
            key = change.generation_key
            if key not in generation_indices or key in edited_generations:
                raise ValidationAppError("生成槽必须存在且只能替换一次。")
            index = generation_indices[key]
            original = episode.generations[index]
            if _generation_identity(original) != _generation_identity(change.generation):
                raise ValidationAppError("局部修订不能改变生成槽、镜头或阶段身份。")
            before, after = _generation_pair(original, change.generation)
            edited_generations.add(key)
            generations[index] = change.generation
            generation_key = key
        _check_value(change.expected_hash, before, after)
        diffs.append(FilmRevisionChange(
            kind=change.kind, episode_number=episode.episode_number, before=before, after=after,
            clip_ordinal=ordinal, generation_key=generation_key, story_start=start, story_end=end,
        ))

    story = episode.story_markdown
    boundary = len(story)
    for segment in sorted(segments, key=lambda item: item.start, reverse=True):
        if segment.end > boundary:
            raise ValidationAppError("同一集的故事修订范围不能重叠。")
        story = story[:segment.start] + segment.replacement + story[segment.end:]
        boundary = segment.start
    if story != story.strip():
        raise ValidationAppError("故事修订不能改变未选择的首尾空白。")
    if segments and _story_structure(story) != _story_structure(episode.story_markdown):
        raise ValidationAppError("局部故事修订只修改原有场景与镜头的内容。")
    original_count = len(clips)
    moved = 0
    if layout_change is not None:
        clips, moved = _apply_clip_layout(clips, removed=removed_clips, additions=additions,
                                         order=order)
    removed_generations: list[str] = []
    if layout_change is not None or inserted_generations or reused_visuals:
        proposed_generations = generations
        generations, removed_generations = _retain_used_generations(proposed_generations, clips)
        removed = set(removed_generations)
        if inserted_generations & removed:
            raise ValidationAppError("新增生成必须供本集片段或明确的首帧引用使用。")
        explicit_generations = edited_generations | inserted_generations
        if edited_generations & removed or any(
            command.key in explicit_generations and removed.intersection(command.after)
            for command in proposed_generations
        ):
            raise ValidationAppError("不能同时编辑本次弃用的生成项或引用其作为前驱。")
        if layout_change is None and not inserted_generations:
            # Replacing a visual with a fixed member only retires its former generation
            # and an unused first frame. It does not silently discard unrelated slots.
            unused_visuals = set(reused_visuals)
            for key in reused_visuals:
                original_command = episode.generations[generation_indices[key]]
                if (
                    isinstance(original_command, CompleteFilmDraftGeneration)
                    and original_command.first_frame is not None
                    and original_command.first_frame.source == "approved_plan_formal_keyframe"
                ):
                    unused_visuals.add(original_command.first_frame.generation_key)
            if removed - unused_visuals:
                raise ValidationAppError("替换画面不能自动弃用其他生成项，请核对片段安排。")
    if layout_change is None and removed_generations:
        layout_change = next(
            (index for key, index in reused_visuals.items() if key in removed_generations), None,
        )
        if layout_change is None:
            layout_change = next(
                (i for i, change in enumerate(diffs) if change.kind == "replace_clip"), None,
            )
        if layout_change is None:
            layout_change = next(
                i for i, change in enumerate(diffs) if change.kind == "insert_generation"
            )
    if layout_change is not None:
        diffs[layout_change] = diffs[layout_change].model_copy(update={"clip_impact": (
            FilmRevisionClipImpact(
                before_count=original_count, after_count=len(clips),
                added_count=sum(len(values) for values in additions.values()),
                removed_count=len(removed_clips), reordered_count=moved,
                removed_generation_keys=removed_generations,
            )
        )})
        if order is not None:
            retained = [index for index in range(original_count) if index not in removed_clips]
            index = next(i for i, change in enumerate(diffs) if change.kind == "reorder_clips")
            diffs[index] = diffs[index].model_copy(update={
                "before": _value(_json(retained), _clip_order_summary(retained)),
                "after": _value(_json(order.retained_ordinals),
                                _clip_order_summary(order.retained_ordinals)),
            })
    changed = CompleteFilmEpisodeInput.model_validate({
        **episode.model_dump(), "story_markdown": story, "clips": clips, "generations": generations,
    })
    return changed, diffs


def _affected_generations(
    old: CompleteFilmEpisodeInput,
    new: CompleteFilmEpisodeInput,
) -> list[str]:
    if old.story_markdown != new.story_markdown:
        return [command.key for command in new.generations]
    before_by_key = {command.key: command for command in old.generations}
    affected = {
        command.key for command in new.generations if before_by_key.get(command.key) != command
    }
    dependents: dict[str, set[str]] = {command.key: set() for command in new.generations}
    for command in (*old.generations, *new.generations):
        for upstream in film_generation_dependencies(command):
            if upstream in dependents and command.key in dependents:
                dependents[upstream].add(command.key)
    queue = list(affected)
    while queue:
        for key in dependents[queue.pop()] - affected:
            affected.add(key)
            queue.append(key)
    return [command.key for command in new.generations if command.key in affected]


def revise_film_plan(
    film: CompleteFilmPlanInput, revision: FilmRevisionInput,
) -> tuple[CompleteFilmPlanInput, list[FilmRevisionChange], dict[str, list[str]], list[int]]:
    by_episode: dict[int, list[FilmRevisionOperation]] = {}
    for change in revision.changes:
        by_episode.setdefault(change.episode_number, []).append(change)
    if by_episode.keys() - {episode.episode_number for episode in film.episodes}:
        raise ValidationAppError("局部修订不能增加分集或修改不存在的集号。")
    episodes = []
    changed_items: list[FilmRevisionChange] = []
    affected: dict[str, list[str]] = {}
    preserved = []
    for original in film.episodes:
        if changes := by_episode.get(original.episode_number):
            pending = [addition for addition in film.story_additions
                       if addition.episode_number == original.episode_number]
            episode, diffs = _edit_episode(original, changes, pending)
            changed_items.extend(diffs)
            affected[str(original.episode_number)] = (
                [command.key for command in episode.generations]
                if any(isinstance(change, UpdateFormalStory) for change in changes)
                else _affected_generations(original, episode)
            )
        else:
            episode = original
            preserved.append(episode.episode_number)
        episodes.append(episode)
    changes_by_id = {item.before.entity_id: item for item in film.story_updates}
    edited_members = set()
    for change in revision.changes:
        if not isinstance(change, UpdateFormalStory):
            continue
        update = change.update
        target = update.before.entity_id
        if target in edited_members or (
            target in changes_by_id and changes_by_id[target].before != update.before
        ):
            raise ValidationAppError("正式改稿须绑定同一原对象且不能重复变更。")
        edited_members.add(target)
        changes_by_id[target] = update
    changed_film = CompleteFilmPlanInput.model_validate({
        "title": film.title, "episodes": episodes, "story_updates": list(changes_by_id.values()),
        "story_additions": [*film.story_additions, *(
            change.addition for change in revision.changes if isinstance(change, AddFormalStory)
        )],
    })
    return changed_film, changed_items, affected, preserved
