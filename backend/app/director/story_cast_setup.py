"""Typed, zero-production story and character approval through one existing proposal."""

from __future__ import annotations

from collections.abc import Sequence
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.project_intent import ProjectIntent, WorkType
from app.assets.initial_asset import InitialAssetRegistration, insert_initial_asset
from app.assets.models import Asset, AssetVersion, Episode, ScriptDocument, Shot
from app.assets.script_import import ParsedScript, parse_script_markdown, parse_serial_draft
from app.contracts.production_film import CompleteFilmDialogueSpeaker
from app.director.workflows.character_participation import (
    DialogueRole,
    ScreenRole,
    ShotCharacterParticipation,
    ShotParticipationPlan,
    participation_director_state,
)
from app.shared.errors import ConflictError, ValidationAppError

STORY_CAST_TOOL = "project_story_cast_propose"
STORY_CAST_FIELD = "approved_story_cast"
STORY_CAST_EVENT = "story_cast_setup_applied"
STORY_CAST_COMMANDS = frozenset({
    "story.set_script_document", "story.upsert_episode", "story.upsert_scene", "story.upsert_shot",
})

_Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class NewStoryRole(_Frozen):
    kind: Literal["new"]
    key: _Key
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=1600)


class ReusedStoryRole(_Frozen):
    kind: Literal["adopted"]
    key: _Key
    name: str = Field(min_length=1, max_length=160)
    asset_id: UUID
    asset_version_id: UUID
    version_number: int = Field(ge=1, strict=True)


StoryCastRole = Annotated[NewStoryRole | ReusedStoryRole, Field(discriminator="kind")]


class StorySpokenLine(_Frozen):
    episode_number: int = Field(ge=1, strict=True)
    scene_number: int = Field(ge=1, strict=True)
    shot_number: int = Field(ge=1, strict=True)
    role_key: _Key
    dialogue: str = Field(min_length=1, max_length=6000)
    screen_role: Literal["primary", "secondary", "offscreen"]

    @property
    def slot(self) -> tuple[int, int, int]:
        return (self.episode_number, self.scene_number, self.shot_number)


class StoryCast(_Frozen):
    roles: tuple[StoryCastRole, ...] = Field(min_length=1, max_length=16)
    lines: tuple[StorySpokenLine, ...] = Field(min_length=1, max_length=96)

    @model_validator(mode="after")
    def unique_assignments(self) -> Self:
        role_keys = {role.key for role in self.roles}
        if len(role_keys) != len(self.roles) or {line.role_key for line in self.lines} != role_keys:
            raise ValueError("每位已确认角色须通过唯一角色键对应至少一处台词。")
        if len({role.name.casefold() for role in self.roles}) != len(self.roles):
            raise ValueError("请为这份剧本的角色使用不同的名字。")
        reused = [role.asset_id for role in self.roles if isinstance(role, ReusedStoryRole)]
        if len(set(reused)) != len(reused):
            raise ValueError("同一已采用角色不能代替两个不同角色。")
        if len({line.slot for line in self.lines}) != len(self.lines):
            raise ValueError("同一镜头只能指明一个已确认说话人。")
        return self


class StoryCastProposalInput(_Frozen):
    story_markdown: str = Field(min_length=1, max_length=14000)
    cast: StoryCast


class FrozenStoryCast(_Frozen):
    story_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    work_type: WorkType
    planned_episode_count: int | None
    cast: StoryCast


class AdoptedStoryLine(_Frozen):
    line: StorySpokenLine
    shot_id: UUID
    shot_version: int = Field(ge=1)
    speaker: CompleteFilmDialogueSpeaker


class StoryCastReceipt(_Frozen):
    script_document_id: UUID
    script_version: int = Field(ge=1)
    story_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    roles: dict[_Key, CompleteFilmDialogueSpeaker] = Field(min_length=1, max_length=16)
    lines: tuple[AdoptedStoryLine, ...] = Field(min_length=1, max_length=96)

    @model_validator(mode="after")
    def actual_speakers(self) -> Self:
        if (
            {row.line.role_key for row in self.lines} != set(self.roles)
            or any(self.roles.get(row.line.role_key) != row.speaker for row in self.lines)
            or len({row.shot_id for row in self.lines}) != len(self.lines)
        ):
            raise ValueError("回执须将每句对白对应到已保存的角色版本和不同镜头。")
        return self


def freeze_story_cast(
    text: str, *, cast: StoryCast, project: Project,
    episodes: Sequence[ParsedScript] | None = None,
) -> FrozenStoryCast:
    intent = ProjectIntent.model_validate(project)
    if intent.work_type is None:
        raise ValidationAppError("请先确认作品类型，再确认人物和故事。")
    serial = intent.work_type == "serial_comic"
    if episodes is None:
        episodes = parse_serial_draft(text) if serial else [parse_script_markdown(text)]
    numbers = {episode.episode_number for episode in episodes}
    if (
        len(numbers) != len(episodes)
        or (not serial and numbers != {1})
        or (numbers and intent.planned_episode_count is not None
            and max(numbers) > intent.planned_episode_count)
    ):
        raise ValidationAppError("人物故事中的分集超出已确认的作品范围或重复。")
    if any(
        len({scene.scene_number for scene in ep.scenes}) != len(ep.scenes)
        or any(len({shot.shot_number for shot in scene.shots}) != len(scene.shots)
               for scene in ep.scenes) for ep in episodes
    ):
        raise ValidationAppError("人物故事包含重复的场次或镜头。")
    dialogue = {
        (episode.episode_number, scene.scene_number, shot.shot_number): shot.dialogue.strip()
        for episode in episodes for scene in episode.scenes for shot in scene.shots
        if shot.dialogue.strip()
    }
    if not episodes or any(not ep.scenes or any(not scene.shots for scene in ep.scenes)
                           for ep in episodes):
        raise ValidationAppError("角色故事须包含完整分集、场景和镜头。")
    if dialogue != {line.slot: line.dialogue for line in cast.lines}:
        raise ValidationAppError("每一句完整镜头对白须对应批准的唯一角色，旁白不能当作角色对白。")
    return FrozenStoryCast(
        story_hash=sha256(text.encode()).hexdigest(), work_type=intent.work_type,
        planned_episode_count=intent.planned_episode_count, cast=cast,
    )


async def require_empty_cast_story(session: AsyncSession, project_id: UUID) -> None:
    for row in (ScriptDocument, Episode, Shot):
        if await session.scalar(select(row.id).where(row.project_id == project_id).limit(1)):
            raise ConflictError(
                "项目已含正式故事，不能使用从空项目确认人物和故事。",
                details={"code": "COMPLETE_FILM_STORY_EXISTS"},
            )


async def _read_reused_role(
    session: AsyncSession, project_id: UUID, role: ReusedStoryRole, *, lock: bool,
) -> CompleteFilmDialogueSpeaker:
    query = select(AssetVersion).join(Asset, Asset.id == AssetVersion.asset_id).where(
        Asset.project_id == project_id, Asset.id == role.asset_id, Asset.kind == "character",
        Asset.status != "recycled", Asset.allow_ai,
        AssetVersion.project_id == project_id, AssetVersion.kind == "character",
        AssetVersion.id == role.asset_version_id,
        AssetVersion.version_number == role.version_number,
        AssetVersion.name == role.name, AssetVersion.status.in_(("formal", "historical")),
    ).execution_options(populate_existing=True)
    version = await session.scalar(
        query.with_for_update(read=True, of=(Asset, AssetVersion)) if lock else query,
    )
    if version is None:
        raise ConflictError("批准采用的角色版本已无法核对。")
    return CompleteFilmDialogueSpeaker(
        asset_id=version.asset_id, asset_version_id=version.id,
        version_number=version.version_number, display_name=version.name,
    )


async def check_story_roles(
    session: AsyncSession, project_id: UUID, cast: StoryCast, *, lock: bool = False,
) -> dict[str, CompleteFilmDialogueSpeaker]:
    adopted = {}
    for role in sorted(cast.roles, key=lambda role: role.key):
        if isinstance(role, ReusedStoryRole):
            adopted[role.key] = await _read_reused_role(session, project_id, role, lock=lock)
            continue
        if await session.scalar(select(Asset.id).where(
            Asset.project_id == project_id, Asset.kind == "character", Asset.name == role.name,
        )):
            raise ConflictError("已有同名角色，请精确核对采用版本或改名，不会自动复用或覆盖。")
    return adopted


async def create_approved_story_roles(
    session: AsyncSession, *, project: Project, actor: User, proposal_id: UUID,
    frozen: FrozenStoryCast,
) -> dict[str, CompleteFilmDialogueSpeaker]:
    """Caller already holds the project lock and an exact whole-proposal decision."""
    actual = await check_story_roles(session, project.id, frozen.cast, lock=True)
    for role in frozen.cast.roles:
        if not isinstance(role, NewStoryRole):
            continue
        key = f"story-cast:{proposal_id}:{role.key}"
        digest = sha256(f"{frozen.story_hash}:{role.model_dump_json()}".encode()).hexdigest()
        asset, version = await insert_initial_asset(
            session, project_id=project.id, actor_id=actor.id,
            registration=InitialAssetRegistration(
                kind="character", name=role.name, description=role.description,
                status="active", key=key, request_hash=digest,
            ),
        )
        if version.status != "formal" or asset.current_version_id != version.id:
            raise ConflictError("角色卡未落成实际正式版本。")
        actual[role.key] = CompleteFilmDialogueSpeaker(
            asset_id=asset.id, asset_version_id=version.id, version_number=version.version_number,
            display_name=version.name,
        )
    return actual


def bind_approved_story_line(
    shot: Shot, line: StorySpokenLine, identity: CompleteFilmDialogueSpeaker,
) -> AdoptedStoryLine:
    if shot.dialogue.strip() != line.dialogue or shot.director_state or shot.version != 1:
        raise ConflictError("实际新镜头和已批准的角色对白不一致。")
    shot.director_state = participation_director_state(ShotParticipationPlan(participations=[
        ShotCharacterParticipation(
            asset_id=identity.asset_id, asset_version_id=identity.asset_version_id,
            screen_role=ScreenRole(line.screen_role), dialogue_role=DialogueRole.SPEAKING,
        ),
    ]))
    return AdoptedStoryLine(line=line, shot_id=shot.id, shot_version=shot.version, speaker=identity)
