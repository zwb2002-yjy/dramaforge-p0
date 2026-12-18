"""Validate pinned source declarations for Director context and tool results."""

from __future__ import annotations

import json
from typing import Any, Literal, Protocol

from pydantic import (
    TypeAdapter,
    ValidationError,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.agent import AgentMessage
from app.director.agent_audit import result_fingerprint
from app.director.agent_harness import (
    AgentHalt,
)
from app.director.agent_sessions import AgentSessions
from app.director.agent_source_basis import MaterialRead
from app.director.agent_sources import (
    AgentSourceBasis,
    formal_story_source_basis,
    merge_source_bases,
    read_formal_story_refs,
    read_source_basis,
    require_source_basis,
    vision_revision_basis,
)
from app.director.agent_tools import (
    FORMAL_STORY_READ_TOOLS,
)
from app.director.asset_sources import asset_reads
from app.director.assistant_models import DirectorToolCall
from app.director.film_timing_advice import timing_drafts
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from app.shared.story_provenance import StoryEntityVersion, StorySourceReadRef
from app.shared.vision import (
    SourceMediaInput,
)


class TimingAdviceCheck(Protocol):
    async def __call__(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project, data: object,
    ) -> None: ...


class TurnSources:
    def __init__(
        self, sessions: AgentSessions, *, check_timing: TimingAdviceCheck | None = None,
    ) -> None:
        self._sessions = sessions
        self._check_timing = check_timing

    async def check_timing_before_proposal(
        self, session: AsyncSession, *, project: Project, turn: DirectorTurn,
    ) -> None:
        if turn.intent_snapshot.get("intent") != "revise_goal":
            return
        rows = await session.execute(
            select(DirectorToolCall.call_id, DirectorToolCall.result).where(
                DirectorToolCall.project_id == project.id, DirectorToolCall.turn_id == turn.id,
                DirectorToolCall.tool_name == "goal_execution_get",
                DirectorToolCall.status == "completed",
            ),
        )
        for call_id, receipt in rows:
            if receipt.get("ok") is True and timing_drafts(receipt.get("data")):
                await self.checked_tool_sources(
                    session, project=project, turn=turn, name="goal_execution_get",
                    call_id=call_id, receipt=receipt, require_current=True,
                )

    async def _check_timing_result(
        self, session: AsyncSession, *, project: Project, turn: DirectorTurn,
        receipt: dict[str, object],
    ) -> None:
        data = receipt.get("data")
        if receipt.get("ok") is True and timing_drafts(data):
            if self._check_timing is None:
                raise self.unproven_tool_source()
            await self._check_timing(session, turn=turn, project=project, data=data)

    async def vision_revisions(
        self, session: AsyncSession, parts: list[SourceMediaInput],
    ) -> list[str]:
        return await vision_revision_basis(
            session, project_id=self._sessions.project_id, parts=parts,
        )

    async def check_vision(
        self,
        session: AsyncSession,
        parts: list[SourceMediaInput],
        frozen: dict[str, Any],
        egress: dict[str, object],
    ) -> list[str]:
        if egress != frozen["egress"] or egress["decision"] != "allowed":
            raise AgentHalt("VISION_PERMISSION_CHANGED")
        revisions = await self.vision_revisions(session, parts)
        if revisions != frozen["source_revisions"]:
            raise AgentHalt("VISION_PERMISSION_CHANGED")
        return revisions

    async def check_turn_sources(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project,
        basis: AgentSourceBasis, external_processing: bool = False,
    ) -> list[dict[str, object]]:
        assert turn.thread_id is not None
        return await require_source_basis(
            session, basis=basis, project=project, actor_id=self._sessions.actor_id,
            thread_id=turn.thread_id, model_resolution=dict(turn.model_resolution),
            submission_turn_id=turn.id,
            library_uses=(
                frozenset({"research", "external_processing"})
                if external_processing else frozenset({"research"})
            ),
        )

    @staticmethod
    def remember_tool_sources(
        turn: DirectorTurn, *, call_id: str, receipt: dict[str, object], basis: AgentSourceBasis,
        story_refs: tuple[StorySourceReadRef, ...] | None = None,
    ) -> None:
        if receipt.get("ok") is not True:
            return
        saved = turn.response_summary.get("tool_source_bases")
        records: dict[str, object] = dict(saved) if isinstance(saved, dict) else {}
        records[call_id] = {
            "result_hash": receipt["result_hash"],
            "source_basis": basis.model_dump(mode="json"),
            **({"formal_story_reads": [ref.model_dump(mode="json") for ref in story_refs]}
               if story_refs is not None else {}),
        }
        turn.response_summary = {**turn.response_summary, "tool_source_bases": records}

    @staticmethod
    def unproven_tool_source() -> ValidationAppError:
        return ValidationAppError(
            "无法核对工具回执的来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        )

    async def checked_tool_sources(
        self, session: AsyncSession, *, project: Project, turn: DirectorTurn,
        name: str, call_id: str, receipt: dict[str, object], require_current: bool = False,
    ) -> AgentSourceBasis:
        if receipt.get("ok") is not True:
            return AgentSourceBasis()
        records = turn.response_summary.get("tool_source_bases")
        record = records.get(call_id) if isinstance(records, dict) else None
        if (
            not isinstance(record, dict)
            or not isinstance(receipt.get("result_hash"), str)
            or record.get("result_hash") != receipt["result_hash"]
            or result_fingerprint(receipt) != receipt["result_hash"]
        ):
            raise self.unproven_tool_source()
        basis = read_source_basis(record.get("source_basis"))
        if not set(asset_reads(name, receipt, turn_id=turn.id)).issubset(basis.asset_reads):
            raise self.unproven_tool_source()
        if name == "film_materials_list" and MaterialRead(
            origin_turn_id=turn.id, call_id=call_id, result_hash=receipt["result_hash"],
        ) not in basis.material_reads:
            raise self.unproven_tool_source()
        if name == "goal_execution_get":
            await self._check_timing_result(session, project=project, turn=turn, receipt=receipt)
        if name not in FORMAL_STORY_READ_TOOLS:
            return basis
        data, versions = receipt.get("data"), receipt.get("observed_versions")
        if not isinstance(data, dict) or not isinstance(versions, dict):
            raise self.unproven_tool_source()
        rows = data.get("items") if name in {"scenes_list", "shots_list"} else [data]
        if not isinstance(rows, list) or len(rows) > 50:
            raise self.unproven_tool_source()
        kind: Literal["episode", "scene", "shot"] = (
            "episode" if name == "episode_get" else
            "scene" if name in {"scenes_list", "scene_get"} else "shot"
        )
        try:
            members = [StoryEntityVersion.model_validate({
                "kind": kind, "id": row["id"], "version": row["version"],
            }) for row in rows]
            refs = TypeAdapter(tuple[StorySourceReadRef, ...]).validate_python(
                record.get("formal_story_reads", []),
            )
        except (KeyError, TypeError, ValidationError) as exc:
            raise self.unproven_tool_source() from exc
        if any(versions.get(f"{kind}:{member.id}") != member.version for member in members):
            raise self.unproven_tool_source()
        if refs != await read_formal_story_refs(
            session, project=project, actor_id=self._sessions.actor_id, members=members,
        ):
            raise self.unproven_tool_source()
        if require_current and members:
            reader = self._sessions.reader(session)
            # Handwritten members have no derivation references but still carry a version.
            for member in members:
                if member.kind == "episode":
                    version = (await reader.episode(member.id)).version
                elif member.kind == "scene":
                    version = (await reader.scene(member.id)).version
                else:
                    version = (await reader.shot(member.id)).version
                if version != member.version:
                    raise self.unproven_tool_source()
        recorded = await formal_story_source_basis(
            session, project=project, actor_id=self._sessions.actor_id, refs=refs,
        )
        if (
            any(origin not in basis.origins for origin in recorded.origins)
            or any(not basis.includes_library_reference(ref) for ref in recorded.library_refs)
            or any(asset not in basis.asset_reads for asset in recorded.asset_reads)
            or not set(recorded.material_reads).issubset(basis.material_reads)
        ):
            raise self.unproven_tool_source()
        return basis

    async def message_tool_sources(
        self, session: AsyncSession, *, project: Project, turn: DirectorTurn,
        messages: list[AgentMessage],
    ) -> AgentSourceBasis:
        tool_messages = [message for message in messages if message.role == "tool"]
        if not tool_messages:
            return AgentSourceBasis()
        calls = [message.tool_call_id for message in tool_messages]
        rows = await session.scalars(select(DirectorToolCall).where(
            DirectorToolCall.project_id == self._sessions.project_id,
            DirectorToolCall.turn_id == turn.id,
            DirectorToolCall.call_id.in_(calls),
        ))
        known = {row.call_id: row for row in rows}
        sources = []
        for message in tool_messages:
            assert message.tool_call_id is not None
            record = known.get(message.tool_call_id)
            if record is None or json.loads(message.content) != record.result:
                raise ValidationAppError(
                    "模型工具正文与原回执不符", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
                )
            sources.append(await self.checked_tool_sources(
                session, project=project, turn=turn, name=record.tool_name,
                call_id=message.tool_call_id, receipt=record.result, require_current=True,
            ))
        return merge_source_bases(*sources)
