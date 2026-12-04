"""Bounded LangGraph tool loop; persistence and authority belong to injected ports."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, TypedDict, cast

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from app.contracts.agent import (
    MAX_AGENT_DEADLINE_SECONDS,
    AgentMessage,
    AgentModelResponse,
    AgentToolCall,
    parse_director_reply,
)
from app.director.agent_context import (
    AgentContext,
    AgentContextInvalid,
    AgentContextOverflow,
    fit_agent_context,
)
from app.director.answer_stream import public_answer
from app.director.runtime.checkpoint_refs import CheckpointRef, reference_from_snapshot
from app.director.runtime.versions import AGENT_V2
from app.director.stream_emitter import TurnStreamEmitter

LIMIT_SUMMARY_REASONS = frozenset({"model_call_limit", "tool_call_limit"})


def next_step_for_limit(reason: str | None) -> str | None:
    if reason in LIMIT_SUMMARY_REASONS:
        return "继续当前讨论，先整理已经核对的结果，再列出最值得补充的一项。"
    return None


def _limit_answer(answer: str, tool_calls: int) -> str:
    status = f"本轮先到这里，已取得 {tool_calls} 项工具结果。"
    return f"{answer.strip()[:1400]}\n\n{status}" if answer.strip() else status


class AgentLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_calls: int = Field(default=6, ge=1, le=6)
    tool_calls: int = Field(default=12, ge=1, le=12)
    deadline_seconds: int = Field(
        default=MAX_AGENT_DEADLINE_SECONDS, ge=1, le=MAX_AGENT_DEADLINE_SECONDS
    )
    context_bytes: int = Field(default=64000, ge=4096, le=128000)


class AgentState(TypedDict):
    messages: list[dict[str, Any]]
    model_calls: int
    tool_calls: int
    pending: list[dict[str, Any]]
    repeated: list[str]
    stop_reason: str
    answer: str
    memory_update: Any
    memory_status: str
    memory_model_step: int


class AgentHalt(Exception):
    """A safe terminal reason, never a signal to repeat a model submission."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class DirectorAgentHarness:
    def __init__(
        self,
        *,
        checkpointer: Any,
        limits: AgentLimits,
        model: Callable[[list[AgentMessage], int], Awaitable[AgentModelResponse]],
        tool: Callable[[AgentToolCall, int], Awaitable[dict[str, Any]]],
        guard: Callable[[], Awaitable[None]],
        tools: list[dict[str, Any]] | None = None,
        stream: TurnStreamEmitter | None = None,
    ) -> None:
        self._limits = limits
        self._model = model
        self._tool = tool
        self._guard = guard
        self._tools = tools or []
        self._stream = stream
        self._public_tools = {
            function["name"] for spec in self._tools
            if isinstance((function := spec.get("function")), dict)
            and isinstance(function.get("name"), str)
        }
        self.last_context: AgentContext | None = None
        graph = StateGraph(AgentState)
        graph.add_node("model", self._model_step)
        graph.add_node("tools", self._tool_step)
        graph.add_edge(START, "model")
        graph.add_conditional_edges(
            "model",
            lambda state: "done" if state["stop_reason"] else "tools",
            {"done": END, "tools": "tools"},
        )
        graph.add_conditional_edges(
            "tools",
            lambda state: "done" if state["stop_reason"] else "model",
            {"done": END, "model": "model"},
        )
        self._graph = graph.compile(checkpointer=checkpointer)

    async def run(
        self,
        *,
        messages: list[AgentMessage],
        checkpoint_key: str,
    ) -> AgentState:
        config: RunnableConfig = {
            "configurable": {"thread_id": checkpoint_key},
            "recursion_limit": 16,
        }
        initial: AgentState = {
            "messages": [message.model_dump(mode="json") for message in messages],
            "model_calls": 0,
            "tool_calls": 0,
            "pending": [],
            "repeated": [],
            "stop_reason": "",
            "answer": "",
            "memory_update": None,
            "memory_status": "missing",
            "memory_model_step": 0,
        }
        # Admission owns once-only execution. Re-entering HTTP reads the receipt;
        # it never uses a checkpoint to replay external side effects.
        return cast(AgentState, await self._graph.ainvoke(initial, config, durability="sync"))

    async def committed_candidate(self, *, checkpoint_key: str, epoch: int) -> CheckpointRef:
        snapshot = await self._graph.aget_state({"configurable": {"thread_id": checkpoint_key}})
        return reference_from_snapshot(
            config=snapshot.config, values=snapshot.values, state=AGENT_V2, epoch=epoch,
            revision=int((snapshot.metadata or {})["step"]) + 1,
        )

    async def _model_step(self, state: AgentState) -> dict[str, Any]:
        count = state["model_calls"]
        try:
            await self._guard()
            if count >= self._limits.model_calls:
                raise AgentHalt("model_call_limit")
            projection = fit_agent_context(
                messages=[AgentMessage.model_validate(message) for message in state["messages"]],
                tools=self._tools,
                max_bytes=self._limits.context_bytes,
            )
            self.last_context = projection
            count += 1
            if self._stream:
                await self._stream.thinking(count)
            response = await self._model(
                list(projection.messages),
                count,
            )
            await self._guard()
            if response.stop_reason == "length":
                raise AgentHalt("model_output_truncated")
            if response.stop_reason in {"content_filter", "refusal"}:
                raise AgentHalt("model_output_blocked")
            allowed_reasons = (
                {None, "tool_calls"} if response.tool_calls else {None, "stop", "end_turn"}
            )
            if response.stop_reason not in allowed_reasons:
                # A partial/blocked/unknown response cannot authorize tool execution
                # or be presented as a completed answer, even when its JSON parses.
                raise AgentHalt("model_stop_unsupported")
            reply = parse_director_reply(response.text)
            answer = public_answer(reply.answer) or ""
            if not answer and not response.tool_calls:
                raise AgentHalt("model_output_blocked")
            message = AgentMessage(
                role="assistant",
                content=answer,
                tool_calls=response.tool_calls,
            )
            return {
                "messages": [*state["messages"], message.model_dump(mode="json")],
                "model_calls": count,
                "pending": [call.model_dump(mode="json") for call in response.tool_calls],
                "answer": answer,
                "memory_update": reply.memory,
                "memory_status": reply.memory_status,
                "memory_model_step": count,
                "stop_reason": "" if response.tool_calls else "completed",
            }
        except AgentHalt as exc:
            # A late stop must not pretend the preceding model request never ran.
            if exc.reason in LIMIT_SUMMARY_REASONS:
                answer = _limit_answer(state["answer"], state["tool_calls"])
                return {
                    "stop_reason": exc.reason,
                    "model_calls": count,
                    "answer": answer,
                    "messages": [
                        *state["messages"],
                        AgentMessage(role="assistant", content=answer).model_dump(mode="json"),
                    ],
                }
            return {"stop_reason": exc.reason, "model_calls": count}
        except (AgentContextInvalid, AgentContextOverflow) as exc:
            return {"stop_reason": exc.reason, "model_calls": count}

    async def _tool_step(self, state: AgentState) -> dict[str, Any]:
        messages = list(state["messages"])
        repeated = list(state["repeated"])
        count = state["tool_calls"]
        reason = ""
        answered: set[str] = set()
        attempted: set[str] = set()
        answer = state["answer"]
        try:
            for raw in state["pending"]:
                await self._guard()
                if count >= self._limits.tool_calls:
                    raise AgentHalt("tool_call_limit")
                call = AgentToolCall.model_validate(raw)
                count += 1
                attempted.add(call.call_id)
                name = call.name if call.name in self._public_tools else "unknown_tool"
                if self._stream:
                    await self._stream.tool_call(count, name)
                result = await self._tool(call, count)
                if self._stream:
                    await self._stream.tool_result(count, name, ok=result.get("ok") is True)
                fingerprint = json.dumps(
                    [call.name, call.arguments, result.get("observed_versions", {})],
                    sort_keys=True,
                    ensure_ascii=False,
                )
                repeated = [*repeated[-2:], fingerprint]
                messages.append(
                    AgentMessage(
                        role="tool",
                        content=json.dumps(result, ensure_ascii=False),
                        tool_call_id=call.call_id,
                    ).model_dump(mode="json")
                )
                answered.add(call.call_id)
                error = result.get("error")
                if isinstance(error, dict) and error.get("code") == "ToolPermissionDenied":
                    raise AgentHalt("permission_denied")
                if isinstance(error, dict) and error.get("code") == "ProposalTargetChanged":
                    raise AgentHalt("proposal_target_changed")
                if isinstance(error, dict) and error.get("retry_class") == "refresh_context":
                    raise AgentHalt("context_stale")
                data = result.get("data")
                proposal_ids = data.get("proposal_ids") if isinstance(data, dict) else None
                if result.get("ok") is True and isinstance(proposal_ids, list) and proposal_ids:
                    if self._stream:
                        await self._stream.proposal_ready(proposal_ids)
                    # The trusted proposal port has committed actual pending rows.
                    # No further tool/model call may follow that user decision gate.
                    reason = "completed"
                    answer = "已生成待采纳提案，请审阅后明确 Apply；尚未修改正式内容。"
                    break
                if len(repeated) == 3 and len(set(repeated)) == 1:
                    raise AgentHalt("repeated_tool_call")
        except AgentHalt as exc:
            reason = exc.reason
        if reason:
            for raw in state["pending"]:
                call = AgentToolCall.model_validate(raw)
                if call.call_id in answered:
                    continue
                was_attempted = call.call_id in attempted
                result = {
                    "call_id": call.call_id,
                    "ok": False,
                    "execution_status": "not_completed" if was_attempted else "not_executed",
                    "error": {
                        "code": "AgentTurnStopped",
                        "reason": "proposal_pending" if reason == "completed" else reason,
                        "message": (
                            "Tool completion was not confirmed; do not replay the call."
                            if was_attempted
                            else "The turn stopped before this tool was executed."
                        ),
                        "recoverable": False,
                        "retry_class": "none",
                    },
                }
                messages.append(
                    AgentMessage(
                        role="tool",
                        content=json.dumps(result, ensure_ascii=False),
                        tool_call_id=call.call_id,
                    ).model_dump(mode="json")
                )
            if reason in LIMIT_SUMMARY_REASONS:
                answer = _limit_answer(answer, count)
            if reason == "completed" or reason in LIMIT_SUMMARY_REASONS:
                messages.append(
                    AgentMessage(
                        role="assistant",
                        content=answer,
                    ).model_dump(mode="json")
                )
        return {
            "messages": messages,
            "tool_calls": count,
            "pending": [],
            "repeated": repeated,
            "stop_reason": reason,
            "answer": answer,
        }
