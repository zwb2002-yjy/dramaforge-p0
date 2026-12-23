"""P7-05 Typed proposal commands (03 §65).

A whitelist of typed commands the Director Assistant may propose. Raw SQL,
arbitrary JSON Patch and direct table writes are forbidden: every command is a
bounded, reviewed operation that re-checks ``expected_target_version`` before
mutating.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.episodes import lock_episode_project, require_new_episode_capacity
from app.assets.models import Asset, Episode, Scene, ScriptDocument, Shot
from app.assets.schemas import save_shot_director_state
from app.assets.version_service import AssetVersionService
from app.contracts.film_story_additions import FilmSceneAddition, FilmStoryAddition
from app.contracts.film_story_updates import (
    EpisodeStoryText,
    FilmStoryUpdate,
    SceneStoryText,
    ShotStoryText,
    film_story_text_hash,
)
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import ProductionFilmPort
from app.director.dialogue_casting import (
    SPEAKER_CHANGE_FIELD,
    ShotSpeakerChange,
    plan_speaker_change,
)
from app.editing.models import EditSession
from app.editing.proposal_plan import (
    EditingRepairProposalCommand,
    EditSessionTimelineCommand,
    ReorderClipsOperation,
    SetClipDurationOperation,
    SetClipSubtitleOperation,
)
from app.production.models import ShotReferenceBinding
from app.shared.errors import AppError, ConflictError, ValidationAppError

COMMAND_WHITELIST = frozenset(
    {
        "story.set_script_document",
        "story.upsert_episode",
        "story.upsert_scene",
        "story.upsert_shot",
        "story.delete_shot",
        "story.delete_scene",
        "story.delete_episode",
        "shot.update_director_state",
        "shot.update_image_prompt",
        "shot.update_video_prompt",
        "shot_reference.add",
        "shot_reference.remove",
        "asset_version.promote",
        "scene.update_design",
        "edit_session.apply_timeline_plan",
        "editing.repair_proposal",
        "director.master_run_plan_apply",
        }
)

# Commands that mutate a shot and therefore carry expected_target_version.
_SHOT_VERSIONED = frozenset(
    {
        "shot.update_director_state",
        "shot.update_image_prompt",
        "shot.update_video_prompt",
    }
)

_EDIT_SESSION_VERSIONED = frozenset({"edit_session.apply_timeline_plan"})
# Commands whose target can change without the command itself being safe to
# replay: they must name the revision the model observed. A proposal that omits
# it is rejected instead of silently skipping the staleness check.
VERSION_REQUIRED_COMMANDS = frozenset(
    {
        # Destructive or global-effect commands must name the revision the model
        # observed. Adding a reference is additive and reversible, and a batch
        # that also updates the same Shot would otherwise invalidate itself.
        "shot_reference.remove",
        "asset_version.promote",
    }
)
FORMAL_STORY_TEXT_COMMANDS = frozenset({
    "story.upsert_episode", "story.upsert_scene", "story.upsert_shot",
    "shot.update_image_prompt", "shot.update_video_prompt",
})
FILM_STORY_UPDATE_PAYLOAD = "_film_story_update"
FILM_STORY_DOCUMENT_PAYLOAD = "_film_story_document"
FILM_STORY_ADDITION_PAYLOAD = "_film_story_addition"


class ProposalCommandError(ValidationAppError):
    """Raised when a proposal command is unknown, stale or cannot apply."""


def _require_uuid_field(payload: dict[str, Any], field: str, command: str) -> UUID:
    raw = payload.get(field)
    if raw is None:
        raise ProposalCommandError(f"{command} payload requires {field}")
    try:
        return UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        raise ProposalCommandError(f"{command} payload has an invalid {field}") from None


def _story_stale(
    *,
    entity: str,
    expected_version: int | None,
    actual_version: int,
) -> ProposalCommandError:
    return ProposalCommandError(
        f"{entity} version mismatch: proposal is stale",
        details={
            "code": "PROPOSAL_STALE",
            "entity": entity,
            "expected_version": expected_version,
            "actual_version": actual_version,
        },
    )


async def _episode_number_row(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    command: str,
    expected_version: int | None,
    required: bool,
) -> tuple[Episode | None, int]:
    raw_number = payload.get("episode_number")
    if not isinstance(raw_number, int):
        raise ProposalCommandError(f"{command} payload requires integer episode_number")
    episode = await session.scalar(
        select(Episode).where(
            Episode.project_id == project_id,
            Episode.episode_number == raw_number,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if episode is None:
        if required:
            raise ProposalCommandError(f"{command}: episode {raw_number} not found")
        return None, raw_number
    if expected_version is not None and episode.version != expected_version:
        raise _story_stale(
            entity=f"episode {raw_number}",
            expected_version=expected_version,
            actual_version=episode.version,
        )
    return episode, raw_number


async def _scene_number_row(
    session: AsyncSession,
    *,
    project_id: UUID,
    episode: Episode,
    payload: dict[str, Any],
    command: str,
    expected_version: int | None,
    required: bool,
) -> tuple[Scene | None, int]:
    raw_number = payload.get("scene_number")
    if not isinstance(raw_number, int):
        raise ProposalCommandError(f"{command} payload requires integer scene_number")
    scene = await session.scalar(
        select(Scene).where(
            Scene.episode_id == episode.id,
            Scene.scene_number == raw_number,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if scene is None:
        if required:
            raise ProposalCommandError(
                f"{command}: scene {raw_number} not found in episode {episode.episode_number}"
            )
        return None, raw_number
    if expected_version is not None and scene.version != expected_version:
        raise _story_stale(
            entity=f"scene {raw_number}",
            expected_version=expected_version,
            actual_version=scene.version,
        )
    return scene, raw_number


async def _shot_row(
    session: AsyncSession,
    *,
    project_id: UUID,
    scene: Scene,
    payload: dict[str, Any],
    command: str,
    expected_version: int | None,
    required: bool,
) -> tuple[Shot | None, int]:
    raw_number = payload.get("shot_number")
    if not isinstance(raw_number, int):
        raise ProposalCommandError(f"{command} payload requires integer shot_number")
    shot = await session.scalar(
        select(Shot).where(
            Shot.project_id == project_id,
            Shot.scene_id == scene.id,
            Shot.shot_number == raw_number,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if shot is None:
        if required:
            raise ProposalCommandError(
                f"{command}: shot {raw_number} not found in scene {scene.scene_number}"
            )
        return None, raw_number
    if expected_version is not None and shot.version != expected_version:
        raise _story_stale(
            entity=f"shot {raw_number}",
            expected_version=expected_version,
            actual_version=shot.version,
        )
    return shot, raw_number


async def _apply_story_set_script_document(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    actor_id: UUID,
) -> None:
    filename = str(payload.get("filename") or "story-draft.md")[:260]
    content_hash = str(payload.get("content_hash") or "")
    raw_text = str(payload.get("raw_text") or "")
    if not content_hash or not raw_text.strip():
        raise ProposalCommandError("story.set_script_document requires content_hash and raw_text")
    existing = await session.scalar(
        select(ScriptDocument)
        .where(
            ScriptDocument.project_id == project_id,
            ScriptDocument.content_hash == content_hash,
        )
        .order_by(ScriptDocument.created_at, ScriptDocument.id)
        .limit(1)
    )
    if existing is not None:
        return
    document = ScriptDocument(
        project_id=project_id,
        filename=filename,
        content_hash=content_hash,
        raw_text=raw_text,
        format=str(payload.get("format") or "md")[:16],
        imported_by=actor_id,
    )
    session.add(document)
    await session.flush()


def film_story_document_id(scope: PlannedExecution) -> UUID:
    key = f"dramaforge:film-story-document:{scope.project_id}:{scope.command_key}"
    return uuid5(NAMESPACE_URL, key)


def film_story_addition_id(
    project_id: UUID, command_key: str, addition: FilmStoryAddition, shot_number: int | None,
) -> UUID:
    return uuid5(NAMESPACE_URL, (
        f"dramaforge:film-story-addition:{project_id}:{command_key}:"
        f"{addition.parent.episode_id}:{addition.scene_number}:{shot_number}"
    ))


async def _write_film_story_addition(
    session: AsyncSession, *, scope: PlannedExecution, command: str,
    addition: FilmStoryAddition, shot_number: int | None,
) -> Scene | Shot:
    from app.director.complete_film_plan import read_film_story_members

    states = await read_film_story_members(
        session, project_id=scope.project_id, episode_id=addition.parent.episode_id, lock=False,
    )
    parent = next((state for state in states if state.member == addition.parent), None)
    if parent is None or parent.episode_number != addition.episode_number:
        raise ProposalCommandError("新增段落的原父级已变化", details={"code": "PROPOSAL_STALE"})
    if any((state.scene_number, state.shot_number) == (addition.scene_number, shot_number)
           for state in states):
        raise ProposalCommandError("新增段落的位置已被占用", details={"code": "PROPOSAL_STALE"})
    identity = film_story_addition_id(scope.project_id, scope.command_key, addition, shot_number)
    if shot_number is None:
        if command != "story.upsert_scene" or not isinstance(addition, FilmSceneAddition):
            raise ProposalCommandError("新增场景与批准内容不一致")
        scene = Scene(
            id=identity, episode_id=addition.parent.episode_id, scene_number=addition.scene_number,
            location_name=addition.location_name, time_of_day=addition.time_of_day,
            synopsis=addition.text.synopsis,
        )
        session.add(scene)
        await session.flush()
        return scene
    if command != "story.upsert_shot":
        raise ProposalCommandError("新增镜头与批准内容不一致")
    added_scene_id: UUID | None
    if isinstance(addition, FilmSceneAddition):
        added_scene_id = film_story_addition_id(scope.project_id, scope.command_key, addition, None)
        if not any(state.member.scene_id == added_scene_id and state.member.kind == "scene"
                   for state in states):
            raise ProposalCommandError("新增镜头缺少本命令真正创建的场景")
        draft = next((item for item in addition.shots if item.shot_number == shot_number), None)
    else:
        if parent.scene_number != addition.scene_number:
            raise ProposalCommandError("新增镜头不属于批准的原场景")
        added_scene_id = addition.parent.scene_id
        draft = addition.shot if addition.shot.shot_number == shot_number else None
    if draft is None or added_scene_id is None:
        raise ProposalCommandError("新增镜头未被该方案批准")
    shot = Shot(
        id=identity, project_id=scope.project_id, scene_id=added_scene_id,
        shot_number=shot_number, shot_type=draft.shot_type, camera_move=draft.camera_move,
        duration_seconds=draft.duration_seconds, visual_description=draft.text.visual_description,
        dialogue=draft.text.dialogue, image_prompt=draft.text.image_prompt,
        video_prompt=draft.text.video_prompt, status="draft", sort_order=shot_number,
    )
    session.add(shot)
    await session.flush()
    return shot


async def require_film_story_document(
    session: AsyncSession, *, scope: PlannedExecution, raw_before: object,
) -> ScriptDocument:
    if not isinstance(raw_before, dict):
        raise ProposalCommandError("改稿缺少原剧本回执")
    original_id = _require_uuid_field(raw_before, "script_document_id", "story.set_script_document")
    original = await session.scalar(select(ScriptDocument).where(
        ScriptDocument.project_id == scope.project_id, ScriptDocument.id == original_id,
    ).with_for_update())
    if original is None or raw_before != {
        "script_document_id": str(original.id), "script_version": original.version,
        "story_hash": original.content_hash,
    }:
        raise ProposalCommandError("原剧本已经变更", details={"code": "PROPOSAL_STALE"})
    newer = await session.scalar(select(ScriptDocument.id).where(
        ScriptDocument.project_id == scope.project_id,
        or_(ScriptDocument.created_at > original.created_at, and_(
            ScriptDocument.created_at == original.created_at, ScriptDocument.id > original.id,
        )),
    ).limit(1))
    if newer is not None:
        raise ProposalCommandError("已有另一份当前剧本", details={"code": "PROPOSAL_STALE"})
    return original


async def _write_film_story_document(
    session: AsyncSession, *, scope: PlannedExecution, payload: dict[str, Any],
) -> None:
    original = await require_film_story_document(
        session, scope=scope, raw_before=payload.get(FILM_STORY_DOCUMENT_PAYLOAD),
    )
    raw_text = payload.get("raw_text")
    digest = payload.get("content_hash")
    if not isinstance(raw_text, str) or not raw_text.strip() or (
        sha256(raw_text.encode()).hexdigest() != digest or raw_text == original.raw_text
    ):
        raise ProposalCommandError("改稿必须写入新的准确剧本内容")
    session.add(ScriptDocument(
        id=film_story_document_id(scope), project_id=scope.project_id, filename=original.filename,
        content_hash=digest, raw_text=raw_text, format=original.format, imported_by=scope.actor_id,
        version=original.version + 1, created_at=datetime.now(UTC),
    ))
    await session.flush()


async def _write_film_story_body(
    session: AsyncSession, *, project_id: UUID, command: str, payload: dict[str, Any],
    update: FilmStoryUpdate, expected_version: int | None,
) -> Episode | Scene | Shot:
    before, after = update.before, update.after
    if expected_version != before.version or command != f"story.upsert_{before.kind}":
        raise ProposalCommandError("改稿命令不属于批准的目标版本")
    episode, _ = await _episode_number_row(
        session, project_id=project_id, payload=payload, command=command,
        expected_version=before.version if isinstance(after, EpisodeStoryText) else None,
        required=True,
    )
    if episode is None or episode.id != before.episode_id:
        raise ProposalCommandError("原分集已变更", details={"code": "PROPOSAL_STALE"})
    if isinstance(after, EpisodeStoryText):
        current = EpisodeStoryText(kind="episode", title=episode.title, synopsis=episode.synopsis)
        if film_story_text_hash(current) != before.text_hash:
            raise ProposalCommandError("原分集正文已变更", details={"code": "PROPOSAL_STALE"})
        episode.title, episode.synopsis = after.title, after.synopsis
        episode.version += 1
        await session.flush()
        return episode
    scene, _ = await _scene_number_row(
        session, project_id=project_id, episode=episode, payload=payload, command=command,
        expected_version=before.version if isinstance(after, SceneStoryText) else None,
        required=True,
    )
    if scene is None or scene.id != before.scene_id:
        raise ProposalCommandError("原场景已变更", details={"code": "PROPOSAL_STALE"})
    if isinstance(after, SceneStoryText):
        current_scene = SceneStoryText(kind="scene", synopsis=scene.synopsis)
        if film_story_text_hash(current_scene) != before.text_hash:
            raise ProposalCommandError("原场景正文已变更", details={"code": "PROPOSAL_STALE"})
        scene.synopsis = after.synopsis
        scene.version += 1
        await session.flush()
        return scene
    shot, _ = await _shot_row(
        session, project_id=project_id, scene=scene, payload=payload, command=command,
        expected_version=before.version, required=True,
    )
    if shot is None or shot.id != before.shot_id:
        raise ProposalCommandError("原镜头已变更", details={"code": "PROPOSAL_STALE"})
    current_shot = ShotStoryText(
        kind="shot", visual_description=shot.visual_description, dialogue=shot.dialogue,
        image_prompt=shot.image_prompt, video_prompt=shot.video_prompt,
    )
    if film_story_text_hash(current_shot) != before.text_hash:
        raise ProposalCommandError("原镜头正文已变更", details={"code": "PROPOSAL_STALE"})
    if (current_shot.visual_description, current_shot.dialogue) == (
        after.visual_description, after.dialogue,
    ):
        raise ProposalCommandError("镜头提示词应通过实际保存更新")
    shot.visual_description, shot.dialogue = after.visual_description, after.dialogue
    shot.version += 1
    await session.flush()
    return shot


async def _apply_story_upsert_episode(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_version: int | None,
) -> Episode:
    project = await lock_episode_project(session, project_id)
    episode, episode_number = await _episode_number_row(
        session,
        project_id=project_id,
        payload=payload,
        command="story.upsert_episode",
        expected_version=expected_version,
        required=False,
    )
    title = str(payload.get("title") or "")[:160]
    synopsis = str(payload.get("synopsis") or "")
    if episode is None:
        try:
            await require_new_episode_capacity(session, project)
        except ConflictError as exc:
            raise ProposalCommandError(str(exc), details=exc.details) from exc
        episode = Episode(
            project_id=project_id,
            episode_number=episode_number,
            title=title or None,
            synopsis=synopsis,
        )
        session.add(episode)
        await session.flush()
        return episode
    episode.title = title or None
    episode.synopsis = synopsis
    episode.version = (episode.version or 1) + 1
    await session.flush()
    return episode


async def _apply_story_upsert_scene(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_version: int | None,
) -> Scene:
    episode, _ = await _episode_number_row(
        session,
        project_id=project_id,
        payload=payload,
        command="story.upsert_scene",
        expected_version=None,
        required=True,
    )
    assert episode is not None
    scene, scene_number = await _scene_number_row(
        session,
        project_id=project_id,
        episode=episode,
        payload=payload,
        command="story.upsert_scene",
        expected_version=expected_version,
        required=False,
    )
    location = str(payload.get("location_name") or "")[:160]
    time_of_day = str(payload.get("time_of_day") or "day")[:40]
    synopsis = str(payload.get("synopsis") or "")
    if scene is None:
        scene = Scene(
            episode_id=episode.id,
            scene_number=scene_number,
            location_name=location,
            time_of_day=time_of_day,
            synopsis=synopsis,
        )
        session.add(scene)
        await session.flush()
        return scene
    scene.location_name = location
    scene.time_of_day = time_of_day
    scene.synopsis = synopsis
    scene.version = (scene.version or 1) + 1
    await session.flush()
    return scene


async def _apply_story_upsert_shot(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_version: int | None,
) -> Shot:
    episode, _ = await _episode_number_row(
        session,
        project_id=project_id,
        payload=payload,
        command="story.upsert_shot",
        expected_version=None,
        required=True,
    )
    assert episode is not None
    scene, _ = await _scene_number_row(
        session,
        project_id=project_id,
        episode=episode,
        payload=payload,
        command="story.upsert_shot",
        expected_version=None,
        required=True,
    )
    assert scene is not None
    shot, shot_number = await _shot_row(
        session,
        project_id=project_id,
        scene=scene,
        payload=payload,
        command="story.upsert_shot",
        expected_version=expected_version,
        required=False,
    )
    from decimal import Decimal

    if shot is None:
        shot = Shot(
            project_id=project_id,
            scene_id=scene.id,
            shot_number=shot_number,
            shot_type=str(payload.get("shot_type") or "medium")[:40],
            camera_move=str(payload.get("camera_move") or "static")[:80],
            visual_description=str(payload.get("visual_description") or ""),
            dialogue=str(payload.get("dialogue") or ""),
            duration_seconds=Decimal(str(payload.get("duration_seconds") or 3)),
            status="draft",
            sort_order=int(payload.get("sort_order") or shot_number),
        )
        session.add(shot)
        await session.flush()
        return shot
    shot.shot_type = str(payload.get("shot_type") or shot.shot_type)[:40]
    shot.camera_move = str(payload.get("camera_move") or shot.camera_move)[:80]
    shot.visual_description = str(payload.get("visual_description") or shot.visual_description)
    shot.dialogue = str(
        payload.get("dialogue") if payload.get("dialogue") is not None else shot.dialogue
    )
    shot.duration_seconds = Decimal(str(payload.get("duration_seconds") or shot.duration_seconds))
    shot.sort_order = int(payload.get("sort_order") or shot.sort_order)
    shot.version = (shot.version or 1) + 1
    await session.flush()
    return shot


async def _ensure_shot_has_no_execution(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot: Shot,
    command: str,
) -> None:
    if (
        shot.formal_keyframe_artifact_id is not None
        or shot.formal_video_artifact_id is not None
        or shot.formal_composite_artifact_id is not None
    ):
        raise ProposalCommandError(
            f"{command} refuses to delete a Shot with formal media",
            details={"code": "STORY_DELETE_FORMAL_SHOT"},
        )
    from app.execution.models import GraphNode, NodeRun
    from app.production.models import GraphVersion, ProductionGraph

    execution_id = await session.scalar(
        select(NodeRun.id)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .join(GraphVersion, GraphVersion.id == NodeRun.graph_version_id)
        .join(ProductionGraph, ProductionGraph.id == GraphVersion.graph_id)
        .where(
            ProductionGraph.project_id == project_id,
            ProductionGraph.scope_type == "shot",
            ProductionGraph.scope_entity_id == shot.id,
        )
        .limit(1)
    )
    if execution_id is not None:
        raise ProposalCommandError(
            f"{command} refuses to delete a Shot with NodeRun lineage",
            details={"code": "STORY_DELETE_EXECUTED_SHOT"},
        )


async def _apply_story_delete_shot(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_version: int | None,
) -> None:
    episode, _ = await _episode_number_row(
        session,
        project_id=project_id,
        payload=payload,
        command="story.delete_shot",
        expected_version=None,
        required=True,
    )
    assert episode is not None
    scene, _ = await _scene_number_row(
        session,
        project_id=project_id,
        episode=episode,
        payload=payload,
        command="story.delete_shot",
        expected_version=None,
        required=True,
    )
    assert scene is not None
    shot, _ = await _shot_row(
        session,
        project_id=project_id,
        scene=scene,
        payload=payload,
        command="story.delete_shot",
        expected_version=expected_version,
        required=True,
    )
    assert shot is not None
    await _ensure_shot_has_no_execution(
        session,
        project_id=project_id,
        shot=shot,
        command="story.delete_shot",
    )
    await session.delete(shot)
    await session.flush()


async def _apply_story_delete_scene(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_version: int | None,
) -> None:
    episode, _ = await _episode_number_row(
        session,
        project_id=project_id,
        payload=payload,
        command="story.delete_scene",
        expected_version=None,
        required=True,
    )
    assert episode is not None
    scene, _ = await _scene_number_row(
        session,
        project_id=project_id,
        episode=episode,
        payload=payload,
        command="story.delete_scene",
        expected_version=expected_version,
        required=True,
    )
    assert scene is not None
    shot_count = await session.scalar(
        select(Shot.id).where(Shot.project_id == project_id, Shot.scene_id == scene.id).limit(1)
    )
    if shot_count is not None:
        raise ProposalCommandError(
            "story.delete_scene requires every Shot to be deleted first",
            details={"code": "STORY_DELETE_SCENE_NOT_EMPTY"},
        )
    await session.delete(scene)
    await session.flush()


async def _apply_story_delete_episode(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_version: int | None,
) -> None:
    episode, _ = await _episode_number_row(
        session,
        project_id=project_id,
        payload=payload,
        command="story.delete_episode",
        expected_version=expected_version,
        required=True,
    )
    assert episode is not None
    scene_count = await session.scalar(
        select(Scene.id).where(Scene.episode_id == episode.id).limit(1)
    )
    if scene_count is not None:
        raise ProposalCommandError(
            "story.delete_episode requires every Scene to be deleted first",
            details={"code": "STORY_DELETE_EPISODE_NOT_EMPTY"},
        )
    await session.delete(episode)
    await session.flush()


async def _require_shot(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_target_version: int | None,
) -> Shot:
    shot_id = payload.get("shot_id")
    if shot_id is None:
        raise ProposalCommandError("payload requires shot_id")
    shot = await session.scalar(
        select(Shot).where(Shot.id == UUID(str(shot_id)), Shot.project_id == project_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if shot is None or shot.project_id != project_id:
        raise ProposalCommandError("shot not found")
    if expected_target_version is not None and shot.version != expected_target_version:
        raise ProposalCommandError(
            "shot version mismatch: proposal is stale",
            details={"code": "PROPOSAL_STALE"},
        )
    return shot


async def _apply_shot_update(
    session: AsyncSession,
    *,
    project_id: UUID,
    command: str,
    payload: dict[str, Any],
    expected_target_version: int | None,
) -> Shot:
    shot = await _require_shot(
        session,
        project_id=project_id,
        payload=payload,
        expected_target_version=expected_target_version,
    )
    if command == "shot.update_director_state":
        if SPEAKER_CHANGE_FIELD in payload:
            if (
                expected_target_version is None
                or payload.keys() != {"shot_id", SPEAKER_CHANGE_FIELD}
            ):
                raise ProposalCommandError(
                    "说话人提案缺少精确版本。", details={"code": "PROPOSAL_STALE"},
                )
            try:
                frozen = ShotSpeakerChange.model_validate(payload[SPEAKER_CHANGE_FIELD])
                observed, edited = await plan_speaker_change(
                    session, project_id=project_id, shot=shot, asset_id=frozen.after.asset_id,
                    asset_version_id=frozen.after.asset_version_id, lock=True,
                )
            except (AppError, ValidationError) as exc:
                raise ProposalCommandError(
                    "说话人或其版本已变化，请重新核对。", details={"code": "PROPOSAL_STALE"},
                ) from exc
            if frozen != observed:
                raise ProposalCommandError(
                    "说话人或其版本已变化，请重新核对。", details={"code": "PROPOSAL_STALE"},
                )
        else:
            edited = dict(payload.get("director_state") or {})
        try:
            shot.director_state = save_shot_director_state(shot.director_state or {}, edited)
        except ValueError as exc:
            raise ProposalCommandError(str(exc)) from exc
    elif command == "shot.update_image_prompt":
        shot.image_prompt = str(payload.get("image_prompt", ""))
    elif command == "shot.update_video_prompt":
        shot.video_prompt = str(payload.get("video_prompt", ""))
    shot.version = (shot.version or 1) + 1
    await session.flush()
    return shot


def _edit_session_plan_error(message: str, *, code: str) -> ProposalCommandError:
    return ProposalCommandError(message, details={"code": code})


async def _apply_edit_session_timeline_plan(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_target_version: int | None,
) -> None:
    """Apply a validated timeline operation plan to one EditSession only."""

    try:
        command_payload = EditSessionTimelineCommand.model_validate(payload)
    except ValidationError as exc:
        raise _edit_session_plan_error(
            "invalid edit-session timeline plan",
            code="INVALID_EDIT_SESSION_TIMELINE_PLAN",
        ) from exc
    if expected_target_version is None:
        raise _edit_session_plan_error(
            "edit-session timeline proposals require expected_target_version",
            code="PROPOSAL_STALE",
        )

    edit_session = await session.scalar(
        select(EditSession).where(
            EditSession.id == command_payload.edit_session_id,
            EditSession.project_id == project_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if edit_session is None:
        raise ProposalCommandError("edit session not found")
    if edit_session.version != expected_target_version:
        raise ProposalCommandError(
            "edit session version mismatch: proposal is stale",
            details={
                "code": "PROPOSAL_STALE",
                "expected_version": expected_target_version,
                "actual_version": edit_session.version,
            },
        )

    # Apply to a deep copy first. Any malformed operation fails before the ORM
    # row, version, or production lineage can be changed.
    timeline = deepcopy(dict(edit_session.timeline or {}))
    raw_clips = timeline.get("clips")
    if not isinstance(raw_clips, list) or any(not isinstance(clip, dict) for clip in raw_clips):
        raise _edit_session_plan_error(
            "edit-session timeline clips must be an array of objects",
            code="INVALID_EDIT_SESSION_TIMELINE",
        )
    clips = [deepcopy(clip) for clip in raw_clips]
    current_ids: list[str] = []
    for clip in clips:
        clip_id = clip.get("id")
        if not isinstance(clip_id, str) or not clip_id.strip():
            raise _edit_session_plan_error(
                "every timeline clip requires a non-empty id",
                code="INVALID_EDIT_SESSION_TIMELINE",
            )
        current_ids.append(clip_id)
    if len(set(current_ids)) != len(current_ids):
        raise _edit_session_plan_error(
            "timeline clip ids must be unique",
            code="INVALID_EDIT_SESSION_TIMELINE",
        )

    for operation in command_payload.plan.operations:
        if isinstance(operation, ReorderClipsOperation):
            operation_ids = list(operation.clip_ids)
            if len(operation_ids) != len(current_ids) or set(operation_ids) != set(current_ids):
                raise _edit_session_plan_error(
                    "reorder_clips must be an exact permutation of existing clip ids",
                    code="INVALID_EDIT_SESSION_TIMELINE_PLAN",
                )
            by_id = {str(clip["id"]): clip for clip in clips}
            clips = [deepcopy(by_id[clip_id]) for clip_id in operation_ids]
            for order, clip in enumerate(clips, start=1):
                clip["order"] = order
            current_ids = operation_ids
        elif isinstance(operation, SetClipDurationOperation):
            if operation.clip_id not in current_ids:
                raise _edit_session_plan_error(
                    "set_clip_duration requires an existing clip id",
                    code="INVALID_EDIT_SESSION_TIMELINE_PLAN",
                )
            for clip in clips:
                if clip.get("id") == operation.clip_id:
                    clip["duration_seconds"] = operation.duration_seconds
                    break
        elif isinstance(operation, SetClipSubtitleOperation):
            if operation.clip_id not in current_ids:
                raise _edit_session_plan_error(
                    "set_clip_subtitle requires an existing clip id",
                    code="INVALID_EDIT_SESSION_TIMELINE_PLAN",
                )
            for clip in clips:
                if clip.get("id") == operation.clip_id:
                    clip["subtitle"] = operation.subtitle
                    break

    timeline["clips"] = clips
    edit_session.timeline = timeline
    edit_session.version += 1
    edit_session.updated_at = datetime.now(UTC)
    await session.flush()


async def _acknowledge_editing_repair(
    session: AsyncSession, *, project_id: UUID, payload: dict[str, Any],
    expected_target_version: int | None,
) -> None:
    try:
        command = EditingRepairProposalCommand.model_validate(payload)
    except ValidationError as exc:
        raise ProposalCommandError("invalid editing repair proposal") from exc
    edit = await session.scalar(
        select(EditSession).where(EditSession.id == command.edit_session_id,
                                   EditSession.project_id == project_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if edit is None:
        raise ProposalCommandError("edit session not found")
    if expected_target_version is None or edit.version != expected_target_version:
        raise ProposalCommandError("edit session version mismatch: proposal is stale",
                                   details={"code": "PROPOSAL_STALE"})
    clips = (edit.timeline or {}).get("clips")
    if not isinstance(clips, list) or any(not isinstance(clip, dict) for clip in clips):
        raise ProposalCommandError("invalid editing repair timeline")
    timeline_shots = {str(clip.get("shot_id")) for clip in clips if clip.get("shot_id")}
    requested = set(command.shot_ids)
    if len(requested) != len(command.shot_ids) or not {
        str(shot_id) for shot_id in requested
    }.issubset(timeline_shots):
        raise ProposalCommandError("repair shots must belong to the current timeline")
    owned = set(await session.scalars(select(Shot.id).where(
        Shot.project_id == project_id, Shot.id.in_(requested),
    )))
    if owned != requested:
        raise ProposalCommandError("repair shot not found")
    # The caller only records the proposal decision. Repair planning/execution
    # keeps its independent explicit user gate; no timeline/production writes.


async def _apply_reference(
    session: AsyncSession,
    *,
    project_id: UUID,
    command: str,
    payload: dict[str, Any],
    actor_id: UUID,
    expected_target_version: int | None,
) -> None:
    shot_id = payload.get("shot_id")
    if shot_id is None:
        raise ProposalCommandError("payload requires shot_id")
    # Removing a binding is destructive, so it must match the Shot version the
    # model observed. Adding one is additive and reversible, and a batch that
    # also updates the same Shot would otherwise invalidate itself; it stays
    # version-free like the other additive commands.
    if command == "shot_reference.remove":
        if expected_target_version is None:
            raise ProposalCommandError(
                "shot reference removal requires the observed shot version",
                details={"code": "PROPOSAL_VERSION_REQUIRED"},
            )
        shot = await _require_shot(session, project_id=project_id, payload=payload,
                                   expected_target_version=expected_target_version)
    else:
        shot = await _require_shot(session, project_id=project_id, payload=payload,
                                   expected_target_version=None)
    purpose = str(payload.get("purpose", "generic_reference"))
    if command == "shot_reference.add":
        asset_id = payload.get("asset_id")
        if asset_id is None:
            raise ProposalCommandError("payload requires asset_id")
        asset = await session.scalar(select(Asset).where(
            Asset.id == UUID(str(asset_id)), Asset.project_id == project_id,
        ))
        if asset is None:
            raise ProposalCommandError("asset not found")
        binding = ShotReferenceBinding(
            project_id=project_id,
            shot_id=shot.id,
            purpose=purpose,
            asset_id=UUID(str(asset_id)),
            resolution_mode=str(payload.get("resolution_mode", "current_formal")),
            sort_order=int(payload.get("sort_order", 0)),
            created_by=actor_id,
        )
        session.add(binding)
    elif command == "shot_reference.remove":
        binding_id = payload.get("binding_id")
        if binding_id is None:
            raise ProposalCommandError("payload requires binding_id")
        existing_binding = await session.get(ShotReferenceBinding, UUID(str(binding_id)))
        if (existing_binding is None or existing_binding.project_id != project_id
                or existing_binding.shot_id != shot.id
                or existing_binding.experiment_branch_id is not None):
            raise ProposalCommandError("binding not found")
        await session.delete(existing_binding)
    await session.flush()


async def _apply_scene_update(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    expected_target_version: int | None,
) -> None:
    scene_id = payload.get("scene_id")
    if scene_id is None:
        raise ProposalCommandError("payload requires scene_id")
    scene = await session.scalar(
        select(Scene).join(Episode, Episode.id == Scene.episode_id).where(
            Scene.id == UUID(str(scene_id)), Episode.project_id == project_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if scene is None:
        raise ProposalCommandError("scene not found")
    if expected_target_version is None or scene.version != expected_target_version:
        raise ProposalCommandError(
            "scene version mismatch: proposal is stale",
            details={"code": "PROPOSAL_STALE", "expected_version": expected_target_version,
                     "actual_version": scene.version},
        )
    scene.design_state = dict(payload.get("design_state") or {})
    scene.version = (scene.version or 1) + 1
    await session.flush()


async def _apply_asset_promote(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    actor_id: UUID,
    expected_target_version: int | None,
) -> None:
    version_id = payload.get("asset_version_id")
    asset_id = payload.get("asset_id")
    if version_id is None or asset_id is None:
        raise ProposalCommandError("payload requires asset_version_id and asset_id")
    asset = await session.scalar(
        select(Asset).where(Asset.id == UUID(str(asset_id)), Asset.project_id == project_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if asset is None:
        raise ProposalCommandError("asset not found")
    # Apply already holds the Project lock, so the Asset lock taken here keeps
    # the same Project -> target order the adoption service uses.
    # Promoting changes which version is formal for every later consumer, so the
    # proposal must name the asset revision the model observed.
    if expected_target_version is None:
        raise ProposalCommandError(
            "asset promotion requires the observed asset version",
            details={"code": "PROPOSAL_VERSION_REQUIRED"},
        )
    if asset.version != expected_target_version:
        raise ProposalCommandError(
            "asset version mismatch: proposal is stale",
            details={"code": "PROPOSAL_STALE", "expected_version": expected_target_version,
                     "actual_version": asset.version},
        )
    actor = await session.get(User, actor_id)
    if actor is None:
        raise ProposalCommandError("actor not found")
    await AssetVersionService(session).promote(
        project_id=project_id,
        asset_id=UUID(str(asset_id)),
        version_id=UUID(str(version_id)),
        actor=actor,
    )


async def _apply_master_run_plan(
    session: AsyncSession,
    *,
    project_id: UUID,
    payload: dict[str, Any],
    actor_id: UUID,
    selected_item_id: UUID | None,
    film_production: ProductionFilmPort | None,
    run_production: ProductionRunPort | None,
    continue_after_apply: bool,
) -> None:
    """Confirm one accepted plan under the frozen MasterRun CAS basis."""
    from app.director.master_runs import MasterRunService, PlanConfirmation
    from app.shared.errors import NotFoundError

    if selected_item_id is None:
        raise ProposalCommandError(
            "计划需要用户明确点选确认项", details={"code": "MASTER_RUN_PLAN_DECISION"},
        )
    try:
        confirmation = PlanConfirmation.model_validate(payload)
    except ValidationError as exc:
        raise ProposalCommandError(
            "计划确认参数不完整", details={"code": "MASTER_RUN_PLAN_APPLY_INPUT"},
        ) from exc
    project = await session.get(Project, project_id)
    actor = await session.get(User, actor_id)
    if project is None or actor is None:
        raise ProposalCommandError(
            "项目或执行人不存在", details={"code": "MASTER_RUN_PLAN_APPLY_SCOPE"},
        )
    service = MasterRunService(
        session, actor=actor, project=project, film_production=film_production,
        run_production=run_production,
    )
    try:
        await service.apply_plan(
            run_id=confirmation.master_run_id, plan_id=confirmation.plan_id,
            expected_revision=confirmation.expected_run_revision,
            expected_control_epoch=confirmation.expected_control_epoch,
            expected_plan_hash=confirmation.plan_hash, decision_ref=selected_item_id,
            continue_after_apply=continue_after_apply,
        )
    except NotFoundError as exc:
        raise ProposalCommandError(
            str(exc), details={"code": "MASTER_RUN_PLAN_NOT_FOUND"},
        ) from exc
    except AppError as exc:
        code = exc.details.get("code", exc.code)
        raise ProposalCommandError(str(exc), details={"code": code}) from exc


class ProposalCommandRegistry:
    """Typed command registry (03 §65). Only whitelisted commands apply."""

    def __init__(
        self, session: AsyncSession, *, actor_id: UUID,
        film_production: ProductionFilmPort | None = None,
        run_production: ProductionRunPort | None = None,
        planned_story_execution: PlannedExecution | None = None,
    ) -> None:
        self._session = session
        self._actor_id = actor_id
        self._film_production = film_production
        self._run_production = run_production
        self._planned_story_execution = planned_story_execution

    async def _apply_frozen_story_item(
        self, *, project_id: UUID, command: str, payload: dict[str, Any],
        expected_target_version: int | None, selected_item_id: UUID | None,
    ) -> Episode | Scene | Shot | None:
        from app.director.complete_film_plan import CompleteFilmPlanInput
        from app.director.planned_dispatch import require_planned_execution

        scope = self._planned_story_execution
        if (
            scope is None or scope.project_id != project_id or scope.actor_id != self._actor_id
            or selected_item_id is None or payload.get("idempotency_key") != scope.command_key
            or payload.get("action") != ("create" if FILM_STORY_ADDITION_PAYLOAD in payload
                                         else "update")
        ):
            raise ProposalCommandError("改稿命令需要本轮成片计划的实际授权")
        try:
            plan = await require_planned_execution(self._session, scope)
        except AppError as exc:
            raise ProposalCommandError(
                "改稿计划已失效", details={"code": "PROPOSAL_STALE"},
            ) from exc
        if FILM_STORY_ADDITION_PAYLOAD in payload:
            film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
            raw = payload[FILM_STORY_ADDITION_PAYLOAD]
            addition = next((item for item in film.story_additions
                             if item.model_dump(mode="json") == raw), None)
            shot_number = payload.get("shot_number")
            if (
                addition is None or expected_target_version is not None
                or (shot_number is not None and type(shot_number) is not int)
                or payload.get("key") != str(film_story_addition_id(
                    project_id, scope.command_key, addition, shot_number,
                ))
                or FILM_STORY_DOCUMENT_PAYLOAD in payload or FILM_STORY_UPDATE_PAYLOAD in payload
            ):
                raise ProposalCommandError("新增镜头或场景与批准内容不一致")
            return await _write_film_story_addition(
                self._session, scope=scope, command=command,
                addition=addition, shot_number=shot_number,
            )
        if FILM_STORY_DOCUMENT_PAYLOAD in payload:
            before = plan.plan_data.get("story_before")
            if not isinstance(before, dict) or payload[FILM_STORY_DOCUMENT_PAYLOAD] != before.get(
                "document"
            ) or command != "story.set_script_document":
                raise ProposalCommandError("改稿原文档与批准计划不一致")
            film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
            if payload.get("raw_text") != film.combined_story:
                raise ProposalCommandError("新剧本文字与批准计划不一致")
            await _write_film_story_document(self._session, scope=scope, payload=payload)
            return None
        raw = payload.get(FILM_STORY_UPDATE_PAYLOAD)
        raw_film = plan.plan_data.get("complete_film")
        updates = raw_film.get("story_updates") if isinstance(raw_film, dict) else None
        if not isinstance(updates, list) or raw not in updates:
            raise ProposalCommandError("改稿对象与批准计划不一致")
        try:
            update = FilmStoryUpdate.model_validate(raw)
        except ValidationError as exc:
            raise ProposalCommandError("改稿对象缺少准确批准内容") from exc
        return await _write_film_story_body(
            self._session, project_id=project_id, command=command, payload=payload,
            update=update, expected_version=expected_target_version,
        )

    def is_known(self, command: str) -> bool:
        return command in COMMAND_WHITELIST

    async def apply(
        self,
        *,
        project_id: UUID,
        command: str,
        payload: dict[str, Any],
        expected_target_version: int | None = None,
        selected_item_id: UUID | None = None,
        continue_after_apply: bool = False,
    ) -> Episode | Scene | Shot | None:
        if not self.is_known(command):
            raise ProposalCommandError(
                f"unknown proposal command: {command}",
                details={"code": "UNKNOWN_COMMAND"},
            )
        if {FILM_STORY_UPDATE_PAYLOAD, FILM_STORY_DOCUMENT_PAYLOAD,
            FILM_STORY_ADDITION_PAYLOAD}.intersection(payload):
            return await self._apply_frozen_story_item(
                project_id=project_id, command=command, payload=payload,
                expected_target_version=expected_target_version, selected_item_id=selected_item_id,
            )
        if command == "story.set_script_document":
            await _apply_story_set_script_document(
                self._session,
                project_id=project_id,
                payload=payload,
                actor_id=self._actor_id,
            )
        elif command == "story.upsert_episode":
            return await _apply_story_upsert_episode(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_version=expected_target_version,
            )
        elif command == "story.upsert_scene":
            return await _apply_story_upsert_scene(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_version=expected_target_version,
            )
        elif command == "story.upsert_shot":
            return await _apply_story_upsert_shot(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_version=expected_target_version,
            )
        elif command == "story.delete_shot":
            await _apply_story_delete_shot(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_version=expected_target_version,
            )
        elif command == "story.delete_scene":
            await _apply_story_delete_scene(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_version=expected_target_version,
            )
        elif command == "story.delete_episode":
            await _apply_story_delete_episode(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_version=expected_target_version,
            )
        elif command in _SHOT_VERSIONED:
            updated_shot = await _apply_shot_update(
                self._session,
                project_id=project_id,
                command=command,
                payload=payload,
                expected_target_version=expected_target_version,
            )
            if command in FORMAL_STORY_TEXT_COMMANDS:
                return updated_shot
        elif command == "editing.repair_proposal":
            await _acknowledge_editing_repair(
                self._session, project_id=project_id, payload=payload,
                expected_target_version=expected_target_version,
            )
        elif command in ("shot_reference.add", "shot_reference.remove"):
            await _apply_reference(
                self._session,
                project_id=project_id,
                command=command,
                payload=payload,
                actor_id=self._actor_id,
                expected_target_version=expected_target_version,
            )
        elif command == "scene.update_design":
            await _apply_scene_update(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_target_version=expected_target_version,
            )
        elif command == "asset_version.promote":
            await _apply_asset_promote(
                self._session,
                project_id=project_id,
                payload=payload,
                actor_id=self._actor_id,
                expected_target_version=expected_target_version,
            )
        elif command in _EDIT_SESSION_VERSIONED:
            await _apply_edit_session_timeline_plan(
                self._session,
                project_id=project_id,
                payload=payload,
                expected_target_version=expected_target_version,
            )
        elif command == "director.master_run_plan_apply":
            await _apply_master_run_plan(
                self._session,
                project_id=project_id,
                payload=payload,
                actor_id=self._actor_id,
                selected_item_id=selected_item_id,
                film_production=self._film_production,
                run_production=self._run_production,
                continue_after_apply=continue_after_apply,
            )
        else:  # pragma: no cover - registry covers all whitelisted commands
            raise ProposalCommandError(f"command not implemented: {command}")
        return None
