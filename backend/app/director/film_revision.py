"""Bounded reads and local edits of an exact complete-film draft."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.assets.script_import import parse_script_markdown, script_scope_range
from app.contracts.film_story_updates import FilmStoryUpdate, film_story_text_hash
from app.contracts.production_film import CompleteFilmGenerationInput, FilmGenerationKey
from app.director.complete_film_plan import (
    CompleteFilmClip,
    CompleteFilmEpisodeInput,
    CompleteFilmPlanInput,
    FilmStoryUpdatePreview,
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
    kind: Literal["pending", "accepted"]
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
            _SectionRow(index, number, None, _json(clip.model_dump(mode="json")))
            for index, clip in enumerate(episode.clips)
            if request.clip_ordinal in (None, index)
        ]
    rows = [
        _SectionRow(index, number, generation.key, _json(generation.model_dump(mode="json")))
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


class ReplaceGeneration(_Frozen):
    kind: Literal["replace_generation"]
    episode_number: PositiveOrdinal
    generation_key: FilmGenerationKey
    expected_hash: Digest
    generation: CompleteFilmGenerationInput


class UpdateFormalStory(_Frozen):
    kind: Literal["update_formal_story"]
    episode_number: PositiveOrdinal
    update: FilmStoryUpdate


FilmRevisionOperation = Annotated[
    ReplaceStorySegment | ReplaceClip | ReplaceGeneration | UpdateFormalStory,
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


class FilmRevisionChange(_Frozen):
    kind: Literal[
        "replace_story_segment", "replace_clip", "replace_generation", "update_formal_story",
    ]
    episode_number: int
    clip_ordinal: int | None = None
    generation_key: str | None = None
    story_start: int | None = None
    story_end: int | None = None
    story_entity_id: UUID | None = None
    before: FilmRevisionValue
    after: FilmRevisionValue


class FilmRevisionProviderCalls(_Frozen):
    before_total: int
    after_total: int
    before_new: int
    after_new: int


class FilmRevisionDiff(_Frozen):
    base: FilmRevisionBase
    changes: list[FilmRevisionChange]
    affected_generation_keys: dict[str, list[str]]
    preserved_episode_numbers: list[int]
    provider_calls: FilmRevisionProviderCalls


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
        "source_out_seconds": "出点（秒）", "subtitle": "字幕",
    }
    before_summary, after_summary = _changed_fields(
        {labels[key]: value for key, value in left.items()},
        {labels[key]: value for key, value in right.items()},
    )
    return _pair(
        _json(left), _json(right), before_summary=before_summary, after_summary=after_summary,
    )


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


def _check_value(expected: str, before: FilmRevisionValue, after: FilmRevisionValue) -> None:
    if before.hash != expected:
        raise ConflictError("原计划片段或生成槽已变化，请重新读取冻结内容。")
    if before.hash == after.hash:
        raise ValidationAppError("局部修订必须包含实际变化。")


def _generation_identity(command: CompleteFilmGenerationInput) -> tuple[object, ...]:
    data = command.model_dump()
    return (command.key, command.execution.stage, data.get("shot_id"), data.get("draft_shot"))


def _story_structure(story: str) -> tuple[int, tuple[tuple[int, tuple[int, ...]], ...]]:
    script = parse_script_markdown(story)
    return script.episode_number, tuple(
        (scene.scene_number, tuple(shot.shot_number for shot in scene.shots))
        for scene in script.scenes
    )


def _edit_episode(
    episode: CompleteFilmEpisodeInput, changes: Sequence[FilmRevisionOperation],
) -> tuple[CompleteFilmEpisodeInput, list[FilmRevisionChange]]:
    clips = list(episode.clips)
    generations = list(episode.generations)
    generation_indices = {command.key: index for index, command in enumerate(generations)}
    edited_clips: set[int] = set()
    edited_generations: set[str] = set()
    segments: list[ReplaceStorySegment] = []
    diffs: list[FilmRevisionChange] = []
    for change in changes:
        ordinal = start = end = None
        generation_key = None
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
        elif isinstance(change, ReplaceClip):
            index = change.clip_ordinal
            if index >= len(clips) or index in edited_clips:
                raise ValidationAppError("片段编号必须存在且只能替换一次。")
            before, after = _clip_pair(episode.clips[index], change.clip)
            edited_clips.add(index)
            clips[index] = change.clip
            ordinal = index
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
    affected = {
        before.key for before, after in zip(old.generations, new.generations, strict=True)
        if before != after
    }
    dependents: dict[str, set[str]] = {command.key: set() for command in new.generations}
    for command in (*old.generations, *new.generations):
        for upstream in film_generation_dependencies(command):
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
            episode, diffs = _edit_episode(original, changes)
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
    })
    return changed_film, changed_items, affected, preserved
