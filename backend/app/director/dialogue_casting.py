"""One explicitly requested speaker change on a saved shot, with no media side effects."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.assets.models import Asset, AssetVersion, Shot
from app.contracts.production_film import CompleteFilmDialogueSpeaker
from app.director.workflows.character_participation import (
    DialogueRole,
    ShotParticipationPlan,
)
from app.shared.errors import ConflictError, ValidationAppError

SHOT_SPEAKER_TOOL = "shot_dialogue_speaker_propose"
SPEAKER_CHANGE_FIELD = "dialogue_speaker_change"
SPEAKER_REQUEST = "为当前这句对白安排我选中的说话人。"


@dataclass(frozen=True)
class SpeakerInstruction:
    shot_id: UUID
    shot_version: int
    asset_id: UUID


def explicit_speaker_instruction(request: Mapping[str, object]) -> SpeakerInstruction | None:
    """Only the current user's standalone, scoped command can enable this proposal."""
    if (
        request.get("intent") != "conversation"
        or request.get("resume_policy", "manual") != "manual"
    ):
        return None
    if any(request.get(key) for key in (
        "purpose", "question_message_id", "research_ref", "knowledge_ref", "media_parts",
        "delivered_film_base", "predecessor_turn_id", "master_run_id", "expected_run_revision",
        "frame_review",
    )):
        return None
    target = request.get("ui_context")
    versions = request.get("expected_versions")
    if request.get("content") != SPEAKER_REQUEST or not isinstance(target, dict):
        return None
    refs = target.get("selected_refs")
    if not isinstance(refs, list) or not isinstance(versions, dict):
        return None
    if any(
        not isinstance(ref, dict) or ref.get("kind") not in {"shot", "asset", "scene"}
        for ref in refs
    ):
        return None
    shots = [ref.get("id") for ref in refs if isinstance(ref, dict) and ref.get("kind") == "shot"]
    assets = [ref.get("id") for ref in refs if isinstance(ref, dict) and ref.get("kind") == "asset"]
    if (
        len(shots) != 1 or not isinstance(shots[0], str)
        or len(assets) != 1 or not isinstance(assets[0], str)
    ):
        return None
    try:
        shot_id, asset_id = UUID(shots[0]), UUID(assets[0])
    except ValueError:
        return None
    version = versions.get(f"shot:{shot_id}")
    if type(version) is not int or version < 1:
        return None
    return SpeakerInstruction(shot_id, version, asset_id)


class ShotSpeakerProposalInput(BaseModel):
    """The model cannot supply the shot, character, version or command payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ShotSpeakerChange(BaseModel):
    """User-facing before/after and the immutable target adopted role."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    before: tuple[CompleteFilmDialogueSpeaker, ...]
    after: CompleteFilmDialogueSpeaker
    dialogue: str


def _stale() -> ConflictError:
    return ConflictError(
        "镜头或角色安排已变化，请重新选择说话人。",
        details={"code": "PROPOSAL_TARGET_CHANGED"},
    )


async def plan_speaker_change(
    session: AsyncSession, *, project_id: UUID, shot: Shot, asset_id: UUID,
    asset_version_id: UUID | None = None, lock: bool = False,
) -> tuple[ShotSpeakerChange, dict[str, object]]:
    """Change only the sole speaking role; do not move any saved visual identity."""
    require_project_scope(session, project_id)
    if shot.project_id != project_id or not shot.dialogue.strip():
        raise ValidationAppError("请先保存这句对白。")
    state = dict(shot.director_state or {})
    raw = state.get("production_participations", [])
    if "workflow_participations" in state or not isinstance(raw, list):
        raise ValidationAppError("原角色安排无法核对。")
    try:
        old = ShotParticipationPlan.model_validate({"participations": raw})
    except ValidationError as exc:
        raise ValidationAppError("原角色安排无法核对。") from exc
    selected = next((item for item in old.participations if item.asset_id == asset_id), None)
    if selected is None or selected.asset_version_id is None:
        raise ValidationAppError("请在此镜头的已保存角色中选择说话人。")
    if asset_version_id is not None and selected.asset_version_id != asset_version_id:
        raise _stale()
    asset_version_id = selected.asset_version_id
    previous = [item for item in old.participations if item.dialogue_role == DialogueRole.SPEAKING]
    if any(item.asset_version_id is None for item in previous):
        raise ValidationAppError("原说话人缺少已采用版本。")
    if len(previous) == 1 and selected == previous[0]:
        raise ValidationAppError("这句对白已经归给这个角色。")

    # Casting is an AI proposal. Both its past and new role metadata must be
    # visible in the same project: a name or caller-supplied UUID grants nothing.
    version_ids = {asset_version_id} | {
        item.asset_version_id for item in previous if item.asset_version_id is not None
    }
    query = select(Asset, AssetVersion).join(AssetVersion, AssetVersion.asset_id == Asset.id).where(
        Asset.project_id == project_id, Asset.kind == "character", Asset.status != "recycled",
        Asset.allow_ai, AssetVersion.project_id == project_id, AssetVersion.kind == "character",
        AssetVersion.id.in_(version_ids), AssetVersion.status.in_(("formal", "historical")),
    ).execution_options(populate_existing=True).order_by(Asset.id, AssetVersion.id)
    if lock:
        query = query.with_for_update(read=True, of=(Asset, AssetVersion))
    rows = {
        version.id: (asset, version)
        for asset, version in (await session.execute(query)).all()
    }
    target = rows.get(asset_version_id)
    if target is None or target[0].id != asset_id:
        raise ValidationAppError("没有可核对的同项目已采用角色和版本。")

    def describe(version: AssetVersion) -> CompleteFilmDialogueSpeaker:
        return CompleteFilmDialogueSpeaker(
            asset_id=version.asset_id, asset_version_id=version.id,
            version_number=version.version_number, display_name=version.name,
        )

    before = []
    for previous_participant in previous:
        former_id = previous_participant.asset_version_id
        former = rows.get(former_id) if former_id is not None else None
        if former is None or former[0].id != previous_participant.asset_id:
            raise ValidationAppError("原说话人的已采用版本不再可核对。")
        before.append(describe(former[1]))
    change = ShotSpeakerChange(
        before=tuple(before), after=describe(target[1]), dialogue=shot.dialogue,
    )
    roles = [dict(item) for item in cast(list[dict[str, object]], raw)]
    for participation, value in zip(old.participations, roles, strict=True):
        if participation.asset_id == asset_id:
            value["dialogue_role"] = DialogueRole.SPEAKING.value
        elif participation.dialogue_role == DialogueRole.SPEAKING:
            value["dialogue_role"] = DialogueRole.NONE.value
    ShotParticipationPlan.model_validate({"participations": roles})
    return change, {**state, "production_participations": roles}
