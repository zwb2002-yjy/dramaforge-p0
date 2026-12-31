"""Require exact model-visible shot reads before proposing a prompt change."""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.director.agent_audit import result_fingerprint
from app.director.agent_proposals import ShotPromptProposalInput, ShotPromptReadEvidence
from app.director.assistant_models import DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.turn_models import DirectorTurn


async def shot_prompt_read_evidence(
    session: AsyncSession, *, project_id: UUID, turn: DirectorTurn, inputs: ShotPromptProposalInput,
) -> list[ShotPromptReadEvidence]:
    required_fields = {edit.shot_id: edit.field for edit in inputs.shots}
    # A read emitted alongside the proposal, or omitted by context fitting,
    # cannot have informed the model's decision.
    invocation = await session.scalar(
        select(DirectorInvocation).where(
            DirectorInvocation.project_id == turn.project_id,
            DirectorInvocation.turn_id == turn.id,
            DirectorInvocation.invocation_key == f"agent:model:{turn.step_count}",
            DirectorInvocation.status == "completed",
        )
    )
    if invocation is None:
        return []
    messages = (await InvocationService(session).read_request(invocation)).get("messages")
    sent: dict[str, object] = {}
    for message in messages if isinstance(messages, list) else ():
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        call_id, content = message.get("tool_call_id"), message.get("content")
        if isinstance(call_id, str) and isinstance(content, str):
            try:
                sent[call_id] = json.loads(content)
            except ValueError:
                continue
    if not sent:
        return []
    rows = await session.scalars(
        select(DirectorToolCall).where(
            DirectorToolCall.project_id == project_id,
            DirectorToolCall.turn_id == turn.id,
            DirectorToolCall.tool_name.in_(("shot_get", "shots_list")),
            DirectorToolCall.status == "completed",
            DirectorToolCall.call_id.in_(sent),
        ).order_by(DirectorToolCall.step.desc())
    )
    found: dict[UUID, ShotPromptReadEvidence] = {}
    for row in rows:
        result = row.result
        data, observed = result.get("data"), result.get("observed_versions")
        if (
            result.get("ok") is not True or result.get("truncated") is not False
            or not isinstance(data, dict) or not isinstance(observed, dict)
            or result.get("call_id") != row.call_id
            or result.get("result_hash") != result_fingerprint(result)
            or sent.get(row.call_id) != result
        ):
            continue
        raw_items = [data] if row.tool_name == "shot_get" else data.get("items")
        if not isinstance(raw_items, list):
            continue
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            raw_id = raw_item.get("id")
            version = raw_item.get("version")
            try:
                shot_id = UUID(raw_id) if isinstance(raw_id, str) else None
            except ValueError:
                continue
            if (
                shot_id is None or shot_id not in required_fields or type(version) is not int
                or version < 1 or observed.get(f"shot:{shot_id}") != version
                or not isinstance(raw_item.get(required_fields[shot_id]), str)
                or shot_id in found
            ):
                continue
            found[shot_id] = ShotPromptReadEvidence(
                shot_id=shot_id,
                version=version,
                field=required_fields[shot_id],
                read_call_id=row.call_id,
            )
        if len(found) == len(required_fields):
            break
    return list(found.values())

