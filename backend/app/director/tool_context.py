"""Freeze the authorized Director tool context and restore it from the durable turn."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.director.agent_contracts import AgentRequest
from app.director.agent_leases import utc
from app.director.agent_sessions import AgentSessions
from app.director.agent_tools import ToolContext
from app.director.assistant_models import DirectorThread
from app.director.dialogue_casting import explicit_speaker_instruction
from app.director.turn_models import DirectorTurn


def prepare_tool_context(
    sessions: AgentSessions, thread: DirectorThread, request: AgentRequest, *,
    turn_id: UUID, deadline: datetime | None, discussion: bool,
) -> ToolContext:
    return ToolContext.model_validate({
        "actor_id": sessions.actor_id,
        "workspace_id": sessions.workspace_id,
        "project_id": sessions.project_id,
        "turn_id": turn_id,
        "thread_id": thread.id,
        "scope_type": thread.scope_type,
        "scope_entity_id": thread.scope_entity_id,
        "expected_versions": request.expected_versions,
        "goal_planning": request.intent in {"create_goal", "revise_goal", "director"},
        "natural_goal": request.intent == "director",
        "goal_revision": request.intent == "revise_goal" or request.delivered_film_base is not None,
        "typed_result_limits": True,
        "dialogue_casting": not discussion and thread.scope_type in {"project", "scene", "shot"}
        and explicit_speaker_instruction(request.model_dump(mode="json")) is not None,
        "deadline": deadline,
    })


def restore_tool_context(sessions: AgentSessions, turn: DirectorTurn) -> ToolContext:
    assert turn.thread_id is not None
    scope = turn.intent_snapshot.get("scope")
    frozen_scope = scope if isinstance(scope, dict) else {}
    return ToolContext.model_validate({
        "actor_id": sessions.actor_id,
        "workspace_id": sessions.workspace_id,
        "project_id": sessions.project_id,
        "turn_id": turn.id,
        "thread_id": turn.thread_id,
        "scope_type": turn.scope_type,
        "scope_entity_id": turn.scope_entity_id,
        "expected_versions": dict(turn.input_versions),
        "goal_planning": frozen_scope.get("goal_planning") is True,
        "goal_revision": frozen_scope.get("goal_revision") is True,
        "natural_goal": frozen_scope.get("natural_goal") is True,
        "typed_result_limits": frozen_scope.get("typed_result_limits") is True,
        "dialogue_casting": frozen_scope.get("dialogue_casting") is True,
        "deadline": utc(turn.deadline) if turn.deadline is not None else None,
    })
