"""Scene structural commands (reorder/copy/split/merge)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.assets.models import Episode, Scene, SceneMergeHistory, Shot
from app.assets.scene_copy import editable_copy
from app.events.models import EventLog
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.story_provenance import (
    STORY_CONTENT_DERIVED_EVENT,
    StoryDerivationReceipt,
    StoryEntityVersion,
)


@dataclass
class _Preview:
    scene: Scene
    episode: Episode
    siblings: list[Scene]
    target: Scene | None
    shots: list[Shot]
    moving: list[Shot]
    before: dict[str, object]
    read: dict[str, object]


def _snapshot(row: Scene | Shot) -> dict[str, object]:
    # All current editable fields and fixed identities, kept in private project history.
    result: dict[str, object] = {}
    for column in row.__table__.columns:
        val = getattr(row, column.name)
        result[column.name] = str(val) if isinstance(val, (UUID, datetime, Decimal)) else val
    return result


def _assert_current(expected: str, preview: _Preview) -> None:
    if expected != preview.read["preview_fingerprint"]:
        raise ConflictError(
            "场景结构或内容已更新，请重新预览", details={"code": "SCENE_PREVIEW_STALE"}
        )


def _story_identity(row: Scene | Shot) -> StoryEntityVersion:
    return StoryEntityVersion(
        kind="scene" if isinstance(row, Scene) else "shot", id=row.id, version=row.version,
    )


class SceneStructureService:
    """Reorder / copy / split / merge with mandatory preview for destructive ops."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _require_scene(self, *, project_id: UUID, scene_id: UUID, actor: User) -> Scene:
        await ProjectService(self._session).get_project_for_owner(
            project_id=project_id, actor=actor
        )
        await self._session.scalar(
            select(Project.id).where(Project.id == project_id).with_for_update()
        )
        scene = (
            await self._session.execute(
                select(Scene)
                .join(Episode, Episode.id == Scene.episode_id)
                .where(Scene.id == scene_id, Episode.project_id == project_id)
            )
        ).scalar_one_or_none()
        if scene is None:
            raise NotFoundError("scene not found")
        return scene

    async def _shots_in_scene(self, *, project_id: UUID, scene_id: UUID) -> list[Shot]:
        rows = (
            (
                await self._session.execute(
                    select(Shot)
                    .where(Shot.scene_id == scene_id, Shot.project_id == project_id)
                    .order_by(Shot.shot_number, Shot.sort_order)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)

    async def _episode_scene_numbers(self, *, episode_id: UUID) -> list[Scene]:
        rows = (
            (
                await self._session.execute(
                    select(Scene).where(Scene.episode_id == episode_id).order_by(Scene.scene_number)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)

    async def _record_derivations(
        self, *, project_id: UUID, actor_id: UUID, receipts: list[StoryDerivationReceipt],
    ) -> None:
        self._session.add_all([
            EventLog(
                project_id=project_id, actor_id=actor_id,
                aggregate_type=receipt.target.kind, aggregate_id=receipt.target.id,
                event_type=STORY_CONTENT_DERIVED_EVENT, schema_version=1,
                payload=receipt.model_dump(mode="json"),
            )
            for receipt in receipts
        ])
        await self._session.flush()

    async def copy(self, *, project_id: UUID, scene_id: UUID, actor: User) -> Scene:
        scene = await self._require_scene(project_id=project_id, scene_id=scene_id, actor=actor)
        siblings = await self._episode_scene_numbers(episode_id=scene.episode_id)
        max_number = max((item.scene_number for item in siblings), default=0)
        if max_number == 2147483647:
            raise ValidationAppError("场景序号超过上限，无法复制")
        new_scene = Scene(
            episode_id=scene.episode_id,
            scene_number=max_number + 1,
            location_name=f"{scene.location_name[:156]}（副本）",
            time_of_day=scene.time_of_day,
            synopsis=scene.synopsis,
            design_state=editable_copy(scene.design_state or {}, scene=True),
        )
        self._session.add(new_scene)
        await self._session.flush()
        copies: list[tuple[StoryEntityVersion, Shot]] = []
        for shot in await self._shots_in_scene(project_id=project_id, scene_id=scene.id):
            clone = Shot(
                project_id=project_id,
                scene_id=new_scene.id,
                shot_number=shot.shot_number,
                shot_type=shot.shot_type,
                camera_move=shot.camera_move,
                visual_description=shot.visual_description,
                dialogue=shot.dialogue,
                duration_seconds=shot.duration_seconds,
                status="draft",
                sort_order=shot.sort_order,
                director_state=editable_copy(shot.director_state or {}, scene=False),
                image_prompt=shot.image_prompt,
                video_prompt=shot.video_prompt,
            )
            copies.append((_story_identity(shot), clone))
            self._session.add(clone)
        await self._session.flush()
        await self._record_derivations(
            project_id=project_id, actor_id=actor.id,
            receipts=[
                StoryDerivationReceipt(
                    operation="scene_copy", source=_story_identity(scene),
                    target=_story_identity(new_scene),
                ),
                *(StoryDerivationReceipt(
                    operation="scene_copy", source=source, target=_story_identity(clone),
                ) for source, clone in copies),
            ],
        )
        return new_scene

    async def _preview(
        self,
        *,
        project_id: UUID,
        scene_id: UUID,
        actor: User,
        operation: str,
        args: dict[str, object],
        target_scene_id: UUID | None = None,
        expected_fingerprint: str | None = None,
    ) -> _Preview:
        from app.production.models import ExperimentBranch

        scene = await self._require_scene(project_id=project_id, scene_id=scene_id, actor=actor)
        episode = await self._session.scalar(
            select(Episode)
            .where(Episode.id == scene.episode_id, Episode.project_id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if episode is None:
            raise NotFoundError("episode not found")
        siblings = list(
            await self._session.scalars(
                select(Scene)
                .where(Scene.episode_id == episode.id)
                .order_by(Scene.scene_number, Scene.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        target = next((s for s in siblings if s.id == target_scene_id), None)
        if target_scene_id is not None and not target:
            if expected_fingerprint:
                raise ConflictError(
                    "目标场景已变更，请重新预览", details={"code": "SCENE_PREVIEW_STALE"}
                )
            await self._require_scene(project_id=project_id, scene_id=target_scene_id, actor=actor)
            raise ValidationAppError("请选择本集内另一个场景")
        if target and target.id == scene_id:
            raise ValidationAppError("请选择本集内另一个场景")
        involved = [scene.id] + ([target.id] if target else [])
        shots = list(
            await self._session.scalars(
                select(Shot)
                .where(Shot.project_id == project_id, Shot.scene_id.in_(involved))
                .order_by(Shot.scene_id, Shot.shot_number, Shot.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        read: dict[str, object] = {"scene_id": scene_id}
        if operation == "split":
            split = int(str(args["at_shot_number"]))
            moving = [shot for shot in shots if shot.shot_number >= split]
            if not moving or len(moving) == len(shots):
                if expected_fingerprint:
                    raise ConflictError(
                        "镜头分界已变更，请重新预览", details={"code": "SCENE_PREVIEW_STALE"}
                    )
                raise ValidationAppError("at_shot_number must split between shots")
            if any(
                s.scene_number == 2147483647 and s.scene_number >= scene.scene_number
                for s in siblings
            ):
                raise ValidationAppError("场景序号超过上限，无法拆分")
            read.update(
                at_shot_number=split,
                new_scene_hint=args.get("location_name")
                or args.get("title")
                or f"{scene.location_name[:157]}（续）",
            )
        elif operation == "merge":
            assert target
            moving = [shot for shot in shots if shot.scene_id == target.id]
            if (
                max((shot.shot_number for shot in shots if shot.scene_id == scene.id), default=0)
                + len(moving)
                > 2147483647
            ):
                raise ValidationAppError("镜头序号超过上限，无法合并")
            read.update(
                target_scene_id=target.id,
                kept_scene_name=scene.location_name,
                absorbed_scene_name=target.location_name,
            )
        else:
            moving = []
            if target and target.scene_number != args["new_scene_number"]:
                raise ConflictError(
                    "目标场景序号已改变，请刷新", details={"code": "SCENE_PREVIEW_STALE"}
                )
            read.update(new_scene_number=args["new_scene_number"], target_scene_id=target_scene_id)
            read["kept_scene_name"] = scene.location_name
            slots = [s.scene_number for s in siblings]
            ordered = list(siblings)
            new_number = int(str(args["new_scene_number"]))
            if new_number in slots:
                ordered.remove(scene)
                ordered.insert(slots.index(new_number), scene)
                changes = [(row, position) for row, position in zip(ordered, slots, strict=True)]
            else:
                changes = [(scene, new_number)]
            read["scene_number_changes"] = [
                {
                    "id": row.id,
                    "label": row.location_name,
                    "previous": row.scene_number,
                    "next": position,
                }
                for row, position in changes
                if row.scene_number != position
            ]

        moving_ids = [shot.id for shot in moving]
        experiments = list(
            await self._session.scalars(
                select(ExperimentBranch.id)
                .where(
                    ExperimentBranch.project_id == project_id,
                    ExperimentBranch.source_shot_id.in_(moving_ids),
                )
                .order_by(ExperimentBranch.id)
                .with_for_update()
            )
        )
        media = [
            {"shot_id": shot.id, "kind": kind, "artifact_id": artifact}
            for shot in moving
            for kind, artifact in (
                ("keyframe", shot.formal_keyframe_artifact_id),
                ("video", shot.formal_video_artifact_id),
                ("composite", shot.formal_composite_artifact_id),
            )
            if artifact
        ]
        read["affected"] = {
            "shot_ids": moving_ids,
            "shot_count": len(moving),
            "experiment_ids": experiments,
            "experiment_count": len(experiments),
            "formal_media": media,
            "formal_media_count": len(media),
        }
        before = {
            "scenes": [_snapshot(s) for s in siblings if s.id in involved],
            "shots": [_snapshot(shot) for shot in shots],
            "scene_order": [[str(s.id), s.scene_number, s.version] for s in siblings],
        }
        digest = json.dumps(
            [operation, project_id, episode.id, episode.version, actor.id, args, before, read],
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        ).encode()
        read["preview_fingerprint"] = hashlib.sha256(digest).hexdigest()
        preview = _Preview(scene, episode, siblings, target, shots, moving, before, read)
        if expected_fingerprint is not None:
            _assert_current(expected_fingerprint, preview)
        return preview

    async def preview(
        self,
        *,
        project_id: UUID,
        scene_id: UUID,
        actor: User,
        operation: str,
        args: dict[str, object],
        target_scene_id: UUID | None = None,
    ) -> dict[str, object]:
        return (
            await self._preview(
                project_id=project_id,
                scene_id=scene_id,
                actor=actor,
                operation=operation,
                args=args,
                target_scene_id=target_scene_id,
            )
        ).read

    async def reorder(
        self,
        *,
        project_id: UUID,
        scene_id: UUID,
        actor: User,
        new_scene_number: int,
        preview_fingerprint: str,
        target_scene_id: UUID | None = None,
    ) -> Scene:
        state = await self._preview(
            project_id=project_id,
            scene_id=scene_id,
            actor=actor,
            expected_fingerprint=preview_fingerprint,
            operation="reorder",
            args={"new_scene_number": new_scene_number, "target_scene_id": target_scene_id},
            target_scene_id=target_scene_id,
        )
        scene = state.scene
        if scene.scene_number == new_scene_number:
            return scene
        positions = [s.scene_number for s in state.siblings]
        if new_scene_number in positions:
            # Vacate the source slot first, then rotate the intervening rows into the free slot.
            old = positions.index(scene.scene_number)
            new = positions.index(new_scene_number)
            used = set(positions)
            scene.scene_number = next(n for n in range(1, len(used) + 2) if n not in used)
            await self._session.flush()
            direction = 1 if new > old else -1
            for index in range(old + direction, new + direction, direction):
                row = state.siblings[index]
                row.scene_number = positions[index - direction]
                row.version += 1
                await self._session.flush()
        scene.scene_number = new_scene_number
        scene.version += 1
        state.episode.version += 1
        await self._session.flush()
        return scene

    async def split(
        self,
        *,
        project_id: UUID,
        scene_id: UUID,
        actor: User,
        at_shot_number: int,
        preview_fingerprint: str,
        title: str | None = None,
        location_name: str | None = None,
        time_of_day: str | None = None,
    ) -> Scene:
        state = await self._preview(
            project_id=project_id,
            scene_id=scene_id,
            actor=actor,
            expected_fingerprint=preview_fingerprint,
            operation="split",
            args={
                "at_shot_number": at_shot_number,
                "title": title,
                "location_name": location_name,
                "time_of_day": time_of_day,
            },
        )
        scene = state.scene
        source = _story_identity(scene)
        new_number = scene.scene_number + 1
        for sibling in reversed(state.siblings):
            if sibling.scene_number >= new_number:
                sibling.scene_number += 1
                sibling.version += 1
                await self._session.flush()
        new_scene = Scene(
            episode_id=scene.episode_id,
            scene_number=new_number,
            location_name=str(state.read["new_scene_hint"]),
            time_of_day=time_of_day or scene.time_of_day,
            synopsis=scene.synopsis,
            design_state={},
        )
        self._session.add(new_scene)
        await self._session.flush()
        for shot in state.moving:
            shot.scene_id = new_scene.id
            shot.sort_order = shot.shot_number
            shot.version += 1
        scene.version += 1
        state.episode.version += 1
        await self._record_derivations(
            project_id=project_id, actor_id=actor.id,
            receipts=[StoryDerivationReceipt(
                operation="scene_split", source=source, target=_story_identity(new_scene),
            )],
        )
        return new_scene

    async def merge(
        self,
        *,
        project_id: UUID,
        scene_id: UUID,
        actor: User,
        target_scene_id: UUID,
        preview_fingerprint: str,
    ) -> tuple[Scene, UUID]:
        state = await self._preview(
            project_id=project_id,
            scene_id=scene_id,
            actor=actor,
            expected_fingerprint=preview_fingerprint,
            operation="merge",
            args={"target_scene_id": target_scene_id},
            target_scene_id=target_scene_id,
        )
        scene, target = state.scene, state.target
        assert target
        absorbed = _story_identity(target)
        history = SceneMergeHistory(
            project_id=project_id,
            episode_id=scene.episode_id,
            kept_scene_id=scene.id,
            absorbed_scene_id=target.id,
            actor_id=actor.id,
            preview_fingerprint=preview_fingerprint,
            before=state.before,
        )
        self._session.add(history)
        last = max(
            (shot.shot_number for shot in state.shots if shot.scene_id == scene.id), default=0
        )
        for n, shot in enumerate(state.moving, last + 1):
            shot.scene_id = scene.id
            shot.shot_number = shot.sort_order = n
            shot.version += 1
        await self._session.flush()
        await self._session.delete(target)
        await self._session.flush()
        scene.version += 1
        state.episode.version += 1
        for n, row in enumerate((s for s in state.siblings if s.id != target_scene_id), 1):
            if row.scene_number != n:
                row.scene_number = n
                if row.id != scene.id:
                    row.version += 1
                await self._session.flush()
        await self._session.flush()
        await self._record_derivations(
            project_id=project_id, actor_id=actor.id,
            receipts=[StoryDerivationReceipt(
                operation="scene_merge", source=absorbed, target=_story_identity(scene),
            )],
        )
        return scene, history.id
