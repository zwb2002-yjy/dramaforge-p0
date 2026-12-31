"""Import UTF-8 .txt/.md scripts into Episode / Scene / Shot rows (P0-02 / §3.1.8)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import User
from app.access.projects import ProjectService
from app.assets.episodes import lock_episode_project, require_new_episode_capacity
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.events.models import EventLog
from app.shared.errors import ValidationAppError
from app.shared.story_provenance import (
    STORY_CONTENT_AUTHORED_EVENT,
    StoryAuthoredReceipt,
    StoryEntityVersion,
)

_SCENE_RE = re.compile(
    r"^##\s*(?:Scene\s+|场景\s*)(\d+)\s*[—\-–:：]\s*(.+?)(?:\s*/\s*(.+))?\s*$",
    re.IGNORECASE,
)
_SHOT_RE = re.compile(
    r"^###\s*(?:Shot\s+|镜头\s*)(\d+)\s*[—\-–:：]\s*(.+)$",
    re.IGNORECASE,
)
_EPISODE_RE = re.compile(
    r"^#\s*(?:Episode\s+(\d+)|第\s*(\d+)\s*集)\s*[—\-–:：]\s*(.+)$", re.IGNORECASE
)

# A complete-film narration lives in the episode text before its first scene;
# it must never become a shot's spoken dialogue.
_NARRATION_RE = re.compile(r"^旁白\s*\[([a-zA-Z0-9_-]{1,48})\]\s*[:：]\s*(\S(?:.*\S)?)\s*$")

# First-release bound for one pasted/uploaded script. The browser converts the
# file to text, so the same limit is enforced on both sides and stated in the UI.
MAX_SCRIPT_TEXT_BYTES = 1024 * 1024
IMPORT_OUTCOME_CREATED = "created"
IMPORT_OUTCOME_REUSED = "reused"


def script_text_size_error(text: str) -> str | None:
    """Return a user-facing reason when ``text`` exceeds the import bound."""
    size = len(text.encode("utf-8"))
    if size <= MAX_SCRIPT_TEXT_BYTES:
        return None
    return (
        f"剧本文本为 {size} 字节，超过上限 {MAX_SCRIPT_TEXT_BYTES} 字节（1 MiB）；"
        "请拆分为多次导入。"
    )


@dataclass(frozen=True)
class ParsedShot:
    shot_number: int
    shot_type: str
    visual: str
    dialogue: str
    camera_move: str = "static"
    duration_seconds: Decimal = Decimal("3")


@dataclass(frozen=True)
class ParsedScene:
    scene_number: int
    location_name: str
    time_of_day: str
    synopsis: str
    shots: list[ParsedShot]


@dataclass(frozen=True)
class ParsedScript:
    episode_number: int
    title: str
    synopsis: str
    scenes: list[ParsedScene]
    narration: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ImportResult:
    script_document_id: UUID
    episode_id: UUID
    scene_count: int
    shot_count: int
    shot_ids: list[UUID]
    content_hash: str
    # ``created`` when this call wrote canonical rows, ``reused`` when the same
    # content was already imported. A retry must never be reported as a new
    # creation.
    outcome: str = IMPORT_OUTCOME_CREATED


def _script_lines(text: str) -> Iterator[tuple[int, str]]:
    offset = 0
    for line in text.split("\n"):
        yield offset, line.rstrip()
        offset += len(line) + 1


def script_scope_range(
    text: str, *, scene_number: int, shot_number: int | None = None,
) -> tuple[int, int]:
    """Locate canonical scene/shot headings while preserving original character offsets."""
    start: int | None = None
    ranges: list[tuple[int, int]] = []
    in_scene = False
    matched_scenes = 0
    for offset, line in _script_lines(text):
        if scene := _SCENE_RE.match(line):
            if start is not None:
                ranges.append((start, offset))
                start = None
            in_scene = int(scene.group(1)) == scene_number
            matched_scenes += int(in_scene)
            if in_scene and shot_number is None:
                start = offset
        elif in_scene and shot_number is not None and (shot := _SHOT_RE.match(line)):
            if start is not None:
                ranges.append((start, offset))
                start = None
            if int(shot.group(1)) == shot_number:
                start = offset
    if start is not None:
        ranges.append((start, len(text)))
    if matched_scenes != 1 or len(ranges) != 1:
        raise ValidationAppError("请指定冻结故事中的唯一场景或镜头。")
    return ranges[0]


def parse_script_markdown(text: str) -> ParsedScript:
    """Parse a simple markdown script fixture into episodes/scenes/shots.

    Expected shape (fixtures/scripts/episode_script.md):
      # Episode 1 — Title
      ## Scene 1 — Location / night
      synopsis...
      ### Shot 1 — medium
      Visual: ...
      Dialogue: ...

    All non-structural lines remain story text. Identity assets and their
    references are attached explicitly in the Asset/Shot workbench flows.
    """
    if not text or not text.strip():
        raise ValidationAppError("empty script")
    size_error = script_text_size_error(text)
    if size_error is not None:
        raise ValidationAppError(size_error, details={"code": "SCRIPT_TEXT_TOO_LARGE"})
    episode_number = 1
    title = "Untitled"
    synopsis_parts: list[str] = []
    narration: dict[str, str] = {}
    scenes: list[ParsedScene] = []
    cur_scene: dict[str, Any] | None = None
    cur_shot: dict[str, Any] | None = None

    def flush_shot() -> None:
        nonlocal cur_shot, cur_scene
        if cur_shot is None or cur_scene is None:
            return
        try:
            duration = Decimal(str(cur_shot.get("duration") or "3"))
        except InvalidOperation as exc:
            raise ValidationAppError("镜头时长必须填写秒数") from exc
        if not duration.is_finite() or not Decimal("0.001") <= duration <= 120:
            raise ValidationAppError("镜头时长须在 0.001 到 120 秒之间")
        cur_scene["shots"].append(
            ParsedShot(
                shot_number=int(cur_shot["shot_number"]),
                shot_type=str(cur_shot.get("shot_type") or "medium"),
                visual=str(cur_shot.get("visual") or "").strip() or "visual pending",
                dialogue=str(cur_shot.get("dialogue") or "").strip(),
                camera_move=str(cur_shot.get("camera_move") or "static"),
                duration_seconds=duration,
            )
        )
        cur_shot = None

    def flush_scene() -> None:
        nonlocal cur_scene
        flush_shot()
        if cur_scene is None:
            return
        scenes.append(
            ParsedScene(
                scene_number=int(cur_scene["scene_number"]),
                location_name=str(cur_scene["location_name"]),
                time_of_day=str(cur_scene["time_of_day"]),
                synopsis=str(cur_scene.get("synopsis") or ""),
                shots=list(cur_scene["shots"]),
            )
        )
        cur_scene = None

    episode_header_seen = False
    for _, line in _script_lines(text):
        if not line.strip():
            continue
        m_ep = _EPISODE_RE.match(line)
        if m_ep:
            flush_scene()
            if episode_header_seen:
                raise ValidationAppError("逐集导入只接受一集。多集草稿请在连续剧的剧本提案中采用。")
            episode_header_seen = True
            episode_number = int(m_ep.group(1) or m_ep.group(2))
            title = m_ep.group(3).strip()
            continue
        if episode_header_seen and cur_scene is None and (narrator := _NARRATION_RE.match(line)):
            key, passage = narrator.groups()
            if key in narration:
                raise ValidationAppError("同一集的旁白段编号不能重复。")
            narration[key] = passage
            continue
        m_sc = _SCENE_RE.match(line)
        if m_sc:
            flush_scene()
            loc = m_sc.group(2).strip()
            tod = (m_sc.group(3) or "day").strip()
            tod = {"日间": "day", "夜间": "night"}.get(tod, tod)
            cur_scene = {
                "scene_number": int(m_sc.group(1)),
                "location_name": loc,
                "time_of_day": tod,
                "synopsis": "",
                "shots": [],
            }
            continue
        m_sh = _SHOT_RE.match(line)
        if m_sh:
            flush_shot()
            cur_shot = {
                "shot_number": int(m_sh.group(1)),
                "shot_type": {"中景": "medium", "特写": "close_up", "远景": "wide"}.get(
                    m_sh.group(2).strip(), m_sh.group(2).strip()
                ),
                "visual": "",
                "dialogue": "",
                "camera_move": "static",
            }
            continue
        low = line.strip()
        if cur_shot is not None:
            field = re.match(
                r"^(visual|画面|dialogue|对白|camera|运镜|duration|时长)\s*[:：]\s*(.*)$",
                low, re.IGNORECASE,
            )
            if field:
                key = {
                    "visual": "visual",
                    "画面": "visual",
                    "dialogue": "dialogue",
                    "对白": "dialogue",
                    "camera": "camera_move",
                    "运镜": "camera_move",
                    "duration": "duration",
                    "时长": "duration",
                }[field.group(1).lower()]
                cur_shot[key] = field.group(2).strip()
            elif not cur_shot["visual"]:
                cur_shot["visual"] = low
            else:
                cur_shot["dialogue"] = (cur_shot.get("dialogue") or "") + (" " + low)
            continue
        if cur_scene is not None and not str(cur_scene.get("synopsis") or ""):
            cur_scene["synopsis"] = low
            continue
        synopsis_parts.append(low)

    flush_scene()
    if not scenes:
        raise ValidationAppError("script has no scenes")
    total_shots = sum(len(s.shots) for s in scenes)
    if total_shots == 0:
        raise ValidationAppError("script has no shots")
    return ParsedScript(
        episode_number=episode_number,
        title=title,
        synopsis=" ".join(synopsis_parts).strip(),
        scenes=scenes,
        narration=tuple(narration.items()),
    )


def script_narration_for_episode(text: str, episode_number: int) -> dict[str, str]:
    """Read the exact adopted text without inferring a role or using any other episode."""

    if "旁白" not in text or not any(_NARRATION_RE.match(line) for _, line in _script_lines(text)):
        return {}
    for episode in parse_serial_draft(text):
        if episode.episode_number == episode_number:
            return dict(episode.narration)
    raise ValidationAppError("已采用剧本缺少旁白所属分集。")


def serial_draft_parts(text: str) -> tuple[str, ...]:
    """Split at numbered episode headings without changing any original characters."""
    lines = text.splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if _EPISODE_RE.match(line.rstrip())]
    if len(starts) < 2:
        return (text,)
    starts[0] = 0
    return tuple(
        "".join(lines[start:end])
        for start, end in zip(starts, [*starts[1:], len(lines)], strict=True)
    )


def parse_serial_draft(text: str) -> list[ParsedScript]:
    """Read the numbered episodes explicitly present in a serial proposal."""
    episodes = [parse_script_markdown(part) for part in serial_draft_parts(text)]
    if len({item.episode_number for item in episodes}) != len(episodes):
        raise ValidationAppError("同一草稿中出现了重复集号，请核对分集标题。")
    return episodes


async def import_script(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor_id: UUID,
    filename: str,
    text: str,
    actor: User | None = None,
    authored_by_owner: bool = False,
) -> ImportResult:
    """Persist ScriptDocument + Episode + Scenes + Shots under an owned project."""
    if authored_by_owner and (actor is None or actor.id != actor_id):
        raise ValidationAppError("Owner-authored script import requires the authenticated owner")
    if actor is not None:
        await ProjectService(session).get_project_for_owner(project_id=project_id, actor=actor)
    parsed = parse_script_markdown(text)
    scene_numbers: set[int] = set()
    for scene_input in parsed.scenes:
        numbers = [shot.shot_number for shot in scene_input.shots]
        if scene_input.scene_number in scene_numbers or len(numbers) != len(set(numbers)):
            raise ValidationAppError(
                "scene numbers and shot numbers within each scene must be unique",
                details={"code": "SCRIPT_DUPLICATE_NUMBER"},
            )
        scene_numbers.add(scene_input.scene_number)
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    project = await lock_episode_project(session, project_id)
    existing_doc = (
        await session.execute(
            select(ScriptDocument)
            .where(ScriptDocument.project_id == project_id)
            .where(ScriptDocument.content_hash == content_hash)
            .order_by(ScriptDocument.created_at, ScriptDocument.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_doc is not None:
        existing_episode = (
            await session.execute(
                select(Episode).where(
                    Episode.project_id == project_id,
                    Episode.episode_number == parsed.episode_number,
                )
            )
        ).scalar_one_or_none()
        if existing_episode is None:
            raise ValidationAppError(
                "existing script import is incomplete",
                details={"code": "SCRIPT_IMPORT_INCOMPLETE"},
            )
        existing_scenes = list(
            (
                await session.execute(
                    select(Scene)
                    .where(Scene.episode_id == existing_episode.id)
                    .order_by(Scene.scene_number, Scene.id)
                )
            )
            .scalars()
            .all()
        )
        scenes_by_number = {scene.scene_number: scene for scene in existing_scenes}
        existing_shots = list(
            (
                await session.execute(
                    select(Shot)
                    .where(Shot.project_id == project_id)
                    .where(Shot.scene_id.in_([scene.id for scene in existing_scenes]))
                    .order_by(Shot.sort_order, Shot.shot_number, Shot.id)
                )
            )
            .scalars()
            .all()
        )
        shots_by_scene_number = {(shot.scene_id, shot.shot_number): shot for shot in existing_shots}
        expected_shot_count = sum(len(scene.shots) for scene in parsed.scenes)
        ordered_shots: list[Shot] = []
        for parsed_scene in parsed.scenes:
            scene = scenes_by_number.get(parsed_scene.scene_number)
            if scene is None:
                continue
            for parsed_shot in parsed_scene.shots:
                shot = shots_by_scene_number.get((scene.id, parsed_shot.shot_number))
                if shot is not None:
                    ordered_shots.append(shot)
        if (
            len(ordered_shots) != expected_shot_count
            or len({shot.id for shot in ordered_shots}) != expected_shot_count
        ):
            raise ValidationAppError(
                "existing script import is incomplete",
                details={
                    "code": "SCRIPT_IMPORT_INCOMPLETE",
                    "expected_scene_count": len(parsed.scenes),
                    "actual_scene_count": len(existing_scenes),
                    "expected_shot_count": expected_shot_count,
                    "actual_shot_count": len(ordered_shots),
                },
            )
        return ImportResult(
            script_document_id=existing_doc.id,
            episode_id=existing_episode.id,
            scene_count=len(parsed.scenes),
            shot_count=len(ordered_shots),
            shot_ids=[shot.id for shot in ordered_shots],
            content_hash=content_hash,
            outcome=IMPORT_OUTCOME_REUSED,
        )

    existing = await session.scalar(
        select(Episode).where(
            Episode.project_id == project_id,
            Episode.episode_number == parsed.episode_number,
        )
    )
    if existing is None:
        await require_new_episode_capacity(session, project)

    fmt = "md" if filename.lower().endswith(".md") else "txt"
    doc = ScriptDocument(
        project_id=project_id,
        filename=filename[:260],
        content_hash=content_hash,
        raw_text=text,
        format=fmt,
        imported_by=actor_id,
    )
    session.add(doc)
    await session.flush()

    # Upsert episode by number
    if existing is None:
        ep = Episode(
            project_id=project_id,
            episode_number=parsed.episode_number,
            title=parsed.title,
            synopsis=parsed.synopsis,
        )
        session.add(ep)
        await session.flush()
    else:
        ep = existing
        ep.title = parsed.title
        ep.synopsis = parsed.synopsis
        ep.version += 1
        await session.flush()

    existing_scenes = list(
        (
            await session.execute(
                select(Scene)
                .where(Scene.episode_id == ep.id)
                .order_by(Scene.scene_number, Scene.id)
            )
        )
        .scalars()
        .all()
    )
    scenes_by_number = {scene.scene_number: scene for scene in existing_scenes}
    existing_shots = list(
        (
            await session.execute(
                select(Shot)
                .where(Shot.project_id == project_id)
                .where(Shot.scene_id.in_([scene.id for scene in existing_scenes]))
                .order_by(Shot.sort_order, Shot.shot_number, Shot.id)
            )
        )
        .scalars()
        .all()
    )
    shots_by_scene_number = {(shot.scene_id, shot.shot_number): shot for shot in existing_shots}
    shots_by_number: dict[int, Shot | None] = {}
    for shot in existing_shots:
        if shot.shot_number in shots_by_number:
            shots_by_number[shot.shot_number] = None
        else:
            shots_by_number[shot.shot_number] = shot

    shot_ids: list[UUID] = []
    authored: list[StoryEntityVersion] = []
    if authored_by_owner and existing is None:
        authored.append(StoryEntityVersion(kind="episode", id=ep.id, version=ep.version))
    assigned_shot_ids: set[UUID] = set()
    global_order = 0
    for sc in parsed.scenes:
        scene = scenes_by_number.get(sc.scene_number)
        if scene is None:
            scene = Scene(
                episode_id=ep.id,
                scene_number=sc.scene_number,
                location_name=sc.location_name,
                time_of_day=sc.time_of_day,
                synopsis=sc.synopsis,
            )
            session.add(scene)
            await session.flush()
            scenes_by_number[sc.scene_number] = scene
            if authored_by_owner:
                authored.append(
                    StoryEntityVersion(kind="scene", id=scene.id, version=scene.version)
                )
        else:
            scene.location_name = sc.location_name
            scene.time_of_day = sc.time_of_day
            scene.synopsis = sc.synopsis
            scene.version += 1
        for sh in sc.shots:
            global_order += 1
            shot = shots_by_scene_number.get((scene.id, sh.shot_number))
            if shot is None or shot.id in assigned_shot_ids:
                by_number = shots_by_number.get(sh.shot_number)
                if by_number is not None and by_number.id not in assigned_shot_ids:
                    shot = by_number
            if shot is None or shot.id in assigned_shot_ids:
                shot = Shot(
                    project_id=project_id,
                    scene_id=scene.id,
                    shot_number=sh.shot_number,
                    shot_type=sh.shot_type,
                    camera_move=sh.camera_move,
                    visual_description=sh.visual,
                    dialogue=sh.dialogue,
                    duration_seconds=sh.duration_seconds,
                    status="draft",
                    sort_order=global_order,
                )
                session.add(shot)
                await session.flush()
                if authored_by_owner:
                    authored.append(
                        StoryEntityVersion(kind="shot", id=shot.id, version=shot.version)
                    )
            else:
                shot.scene_id = scene.id
                shot.shot_number = sh.shot_number
                shot.shot_type = sh.shot_type
                shot.camera_move = sh.camera_move
                shot.visual_description = sh.visual
                shot.dialogue = sh.dialogue
                shot.duration_seconds = sh.duration_seconds
                shot.sort_order = global_order
                shot.version += 1
            assigned_shot_ids.add(shot.id)
            shot_ids.append(shot.id)

    for target in authored:
        receipt = StoryAuthoredReceipt(
            operation="script_import", target=target, input_hash=doc.content_hash,
            script_document_id=doc.id, script_version=doc.version,
        )
        session.add(EventLog(
            project_id=project_id, actor_id=actor_id,
            aggregate_type=target.kind, aggregate_id=target.id,
            event_type=STORY_CONTENT_AUTHORED_EVENT, schema_version=1,
            payload=receipt.model_dump(mode="json"),
        ))
    await session.flush()
    return ImportResult(
        script_document_id=doc.id,
        episode_id=ep.id,
        scene_count=len(parsed.scenes),
        shot_count=len(shot_ids),
        shot_ids=shot_ids,
        content_hash=content_hash,
        outcome=IMPORT_OUTCOME_CREATED,
    )
