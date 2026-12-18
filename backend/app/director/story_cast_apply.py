"""Apply one approved empty-project story package through canonical story commands."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import ScriptDocument, Shot
from app.contracts.production_film import CompleteFilmDialogueSpeaker
from app.director.agent_sources import read_source_basis, require_source_basis
from app.director.assistant_models import DirectorToolCall
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.story_cast_setup import (
    STORY_CAST_EVENT,
    STORY_CAST_TOOL,
    AdoptedStoryLine,
    FrozenStoryCast,
    NewStoryRole,
    StoryCastReceipt,
    bind_approved_story_line,
    create_approved_story_roles,
    freeze_story_cast,
    require_empty_cast_story,
)
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.errors import ConflictError, ValidationAppError


@dataclass
class StoryCastApply:
    frozen: FrozenStoryCast
    roles: dict[str, CompleteFilmDialogueSpeaker]
    lines: list[AdoptedStoryLine] = field(default_factory=list)

    def bind(self, item: DirectorProposalItem, target: Shot) -> None:
        slot = (item.payload.get("episode_number"), item.payload.get("scene_number"),
                item.payload.get("shot_number"))
        if any(type(number) is not int for number in slot):
            raise ConflictError("新镜头缺少已批准的集、场、镜定位。")
        line = next((item for item in self.frozen.cast.lines if item.slot == slot), None)
        if line is not None:
            self.lines.append(bind_approved_story_line(target, line, self.roles[line.role_key]))
        elif target.dialogue.strip():
            raise ConflictError("实际新镜头存在未经批准的对白归属。")

    async def record(
        self, session: AsyncSession, *, project_id: UUID, actor_id: UUID, proposal_id: UUID,
    ) -> None:
        document = await session.scalar(select(ScriptDocument).where(
            ScriptDocument.project_id == project_id,
            ScriptDocument.content_hash == self.frozen.story_hash,
        ))
        if (
            document is None
            or len(self.lines) != len(self.frozen.cast.lines)
            or {item.line for item in self.lines} != set(self.frozen.cast.lines)
        ):
            raise ConflictError("未能读回完整的正式剧本和角色分配。")
        receipt = StoryCastReceipt(
            script_document_id=document.id, script_version=document.version,
            story_hash=self.frozen.story_hash, roles=self.roles, lines=tuple(self.lines),
        )
        session.add(EventLog(
            project_id=project_id, actor_id=actor_id, aggregate_type="proposal",
            aggregate_id=proposal_id, event_type=STORY_CAST_EVENT, schema_version=1,
            payload=receipt.model_dump(mode="json"),
        ))


async def begin_story_cast_apply(
    session: AsyncSession, *, project: Project, actor: User, proposal: DirectorProposal,
    document: DirectorProposalItem, frozen: FrozenStoryCast, source_turn_id: UUID,
) -> StoryCastApply:
    raw = document.payload.get("raw_text")
    if (
        not isinstance(raw, str) or document.payload.get("content_hash") != frozen.story_hash
        or freeze_story_cast(raw, cast=frozen.cast, serial=project.work_type == "serial_comic")
        != frozen
    ):
        raise ConflictError("人物和故事已与批准方案不一致。")
    turn = await session.scalar(select(DirectorTurn).where(
        DirectorTurn.id == source_turn_id, DirectorTurn.project_id == project.id,
        DirectorTurn.workspace_id == project.workspace_id, DirectorTurn.actor_id == actor.id,
        DirectorTurn.thread_id == proposal.thread_id, DirectorTurn.proposal_id == proposal.id,
        DirectorTurn.turn_kind == "agent",
    ))
    if turn is None:
        raise ValidationAppError("必须由原导演轮次提出此人物故事方案。")
    receipts = list(await session.scalars(select(DirectorToolCall).where(
        DirectorToolCall.project_id == project.id,
        DirectorToolCall.turn_id == turn.id,
        DirectorToolCall.tool_name == STORY_CAST_TOOL,
    )))
    provenance = [row.result for row in receipts if row.result.get("ok") is True]
    data = provenance[0].get("data") if len(provenance) == 1 else None
    if not isinstance(data, dict) or data.get("proposal_ids") != [str(proposal.id)]:
        raise ValidationAppError("无法核对原导演的人物故事提案回执。")
    source = read_source_basis(turn.response_summary.get("source_basis"))
    if source.has_sources and any(isinstance(role, NewStoryRole) for role in frozen.cast.roles):
        raise ValidationAppError("资料派生角色还不能注册成新的可供 AI 读取的角色卡。")
    await require_source_basis(
        session, basis=source, project=project, actor_id=actor.id,
        thread_id=proposal.thread_id, model_resolution=turn.model_resolution,
    )
    await require_empty_cast_story(session, project.id)
    roles = await create_approved_story_roles(
        session, project=project, actor=actor, proposal_id=proposal.id, frozen=frozen,
    )
    return StoryCastApply(frozen, roles)
