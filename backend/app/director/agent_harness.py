"""In-memory Director loop with guarded model and tool boundaries."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from fractions import Fraction
from hashlib import sha256
from time import monotonic
from typing import Any, Literal, TypedDict, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.agent import (
    MAX_AGENT_DEADLINE_SECONDS,
    AgentHaltReceipt,
    AgentMessage,
    AgentModelResponse,
    AgentToolCall,
    parse_director_reply,
)
from app.contracts.director_shot_batch import SHOT_BATCH_TOOL
from app.director.agent_audit import displayable_skill_conflict
from app.director.agent_budget import (
    DEFAULT_CONTEXT_BYTES,
    DEFAULT_TOKENS_PER_BYTE,
    MAX_CONTEXT_BYTES,
    MIN_CONTEXT_BYTES,
)
from app.director.agent_context import (
    AgentContext,
    AgentContextInvalid,
    AgentContextOverflow,
    fit_agent_context,
)
from app.director.agent_tools import read_arguments_identity
from app.director.answer_stream import public_answer
from app.director.creative_capabilities.agent_skills import (
    SKILL_OUTPUT_CONFLICT,
    SkillConflictEvidence,
)
from app.director.stream_emitter import TurnStreamEmitter

NO_PROGRESS_SECONDS = 180
HALT_GUIDANCE = {
    "repeated_tool_call": "可以从已核对的结果继续，先调整重复的查阅条件。",
    "no_progress": "可以从已核对的结果继续，先缩小查阅范围。",
    "deadline_exceeded": "本轮执行时间已到，可以从已核对的结果继续。",
    "insufficient_balance": "模型连接余额不足。充值或切换连接后，可以继续讨论。",
    "quota_exhausted": "模型连接配额已用尽。补充配额或切换连接后，可以继续讨论。",
    "invalid_credentials": "请检查所选模型连接的密钥，再继续讨论。",
    "model_output_blocked": "模型拒绝了本次内容。可以调整表达后继续讨论。",
    "model_output_empty": "模型结束了本轮，但没有返回可读答复。若要继续，请发一条新的具体要求。",
    "model_output_truncated": "模型输出达到长度上限。可以缩小本轮请求后继续。",
    "context_limit": "模型窗口已满。可以缩小本轮请求后继续。",
    "context_stale": "请先核对资料版本和本次用途许可，再重新发起。",
    "read_continuation_unavailable": "无法核对上轮查阅结果，可以发起新的讨论。",
    "agent_engine_retired": "该轮仍绑定旧版导演引擎，可以重新发起讨论。",
    "request_evidence_unavailable": "无法完整核对原请求。本轮未自动重发，请先检查原轮次。",
    "rate_limited": "模型连接暂时受到限流。可以稍后继续。",
    "unknown_submission": "本次请求的提交结果待核对。请先检查提交回执。",
}
# These reads use separate snapshots and can overlap. Other tools retain ordering.
INDEPENDENT_READS = frozenset({
    "project_get", "episode_get", "scene_get", "scenes_list", "shot_get", "shots_list",
    "asset_get", "assets_list",
})

T = TypeVar("T")


def make_halt_receipt(
    reason: str,
    phase: Literal["preparation", "model", "tools"],
    *,
    model_step: int = 0,
    tool_step: int = 0,
    finished: dict[str, int] | None = None,
    not_executed: int = 0,
    not_completed: int = 0,
) -> AgentHaltReceipt:
    return AgentHaltReceipt(
        reason=reason,
        phase=phase,
        model_step=model_step,
        tool_step=tool_step,
        completed_tools=finished or {},
        not_executed=not_executed,
        not_completed=not_completed,
        retry_class="transient" if reason == "rate_limited" else "none",
        next_step=HALT_GUIDANCE.get(reason, "可以在对话中补充指令后继续。"),
    )


def tool_fingerprint(call: AgentToolCall, result: dict[str, Any]) -> str:
    value = [call.name, call.arguments, {
        key: result[key] for key in ("ok", "data", "error", "observed_versions") if key in result
    }]
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def _skill_choice(evidence: SkillConflictEvidence) -> tuple[str, list[str]]:
    current = evidence.fields[0]
    lines = ["创作方法给出的草稿不一致，请先选一个。选择只用于继续讨论，不会采纳或启动制作。"]
    total = len(evidence.fields) + evidence.omitted_fields
    if total > 1:
        lines.append(f"共有 {total} 个字段有分歧，先核对第一项。")
    if evidence.omitted_fields:
        lines.append(f"另有 {evidence.omitted_fields} 项草稿过长，缩小范围后再核对。")
    options = []
    for index, alternative in enumerate(current.alternatives, start=1):
        label = f"方案 {index}"
        lines.append(f"{label}（{alternative.display_name}）：\n{alternative.value}")
        options.append(f"选择{label}，仅用于讨论")
    return "\n\n".join(lines), options


class AgentLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    deadline_seconds: int = Field(
        default=MAX_AGENT_DEADLINE_SECONDS, ge=1, le=MAX_AGENT_DEADLINE_SECONDS,
    )
    context_bytes: int = Field(
        default=DEFAULT_CONTEXT_BYTES, ge=MIN_CONTEXT_BYTES, le=MAX_CONTEXT_BYTES,
    )

    @classmethod
    def from_stored(cls, raw: object) -> AgentLimits:
        if isinstance(raw, dict):
            raw = {key: value for key, value in raw.items()
                   if key not in {"model_calls", "tool_calls"}}
        return cls.model_validate(raw)


class AgentState(TypedDict):
    messages: list[dict[str, Any]]
    model_calls: int
    interjection_sequence: int
    carried_user_groups: int
    tool_calls: int
    pending: list[dict[str, Any]]
    repeated: dict[str, int]
    finished: dict[str, int]
    stop_reason: str
    halt_receipt: dict[str, Any] | None
    answer: str
    memory_update: Any
    memory_status: str
    memory_model_step: int
    citation_chunk_ids: list[str]
    question_options: list[str]


class AgentHalt(Exception):
    """A safe terminal reason, never a signal to repeat a model submission."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class DirectorAgentHarness:
    def __init__(
        self,
        *,
        limits: AgentLimits,
        model: Callable[[list[AgentMessage], int], Awaitable[AgentModelResponse]],
        tool: Callable[[AgentToolCall, int], Awaitable[dict[str, Any]]],
        guard: Callable[[], Awaitable[None]],
        tools: list[dict[str, Any]] | None = None,
        stream: TurnStreamEmitter | None = None,
        parallel_reads: frozenset[str] = frozenset(),
        read_only_tools: frozenset[str] = frozenset(),
        interjections: Callable[
            [int, bool], Awaitable[tuple[int, list[AgentMessage]]]
        ] | None = None,
        clock: Callable[[], float] = monotonic,
        tokens_per_byte: Fraction = DEFAULT_TOKENS_PER_BYTE,
    ) -> None:
        self._limits = limits
        self._tokens_per_byte = tokens_per_byte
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
        self._parallel_reads = parallel_reads & INDEPENDENT_READS
        self._read_only_tools = read_only_tools | self._parallel_reads
        self._interjections = interjections
        self._clock = clock
        self._deadline = 0.0
        self._last_progress = 0.0
        self.last_context: AgentContext | None = None
    async def run(
        self,
        *,
        messages: list[AgentMessage],
        remaining_seconds: float | None = None,
        carried_user_groups: int = 0,
    ) -> AgentState:
        initial: AgentState = {
            "messages": [message.model_dump(mode="json") for message in messages],
            "model_calls": 0,
            "interjection_sequence": 0,
            "carried_user_groups": carried_user_groups,
            "tool_calls": 0,
            "pending": [],
            "repeated": {},
            "finished": {},
            "stop_reason": "",
            "halt_receipt": None,
            "answer": "",
            "memory_update": None,
            "memory_status": "missing",
            "memory_model_step": 0,
            "citation_chunk_ids": [],
            "question_options": [],
        }
        self._deadline = self._clock() + (
            self._limits.deadline_seconds if remaining_seconds is None else remaining_seconds
        )
        return await self._advance(initial)

    async def _advance(self, state: AgentState) -> AgentState:
        self._last_progress = self._clock()
        while not state["stop_reason"]:
            state = await self._model_step(state)
            if state["pending"] and not state["stop_reason"]:
                state = await self._tool_step(state)
        return state

    async def continue_exploration(self, state: AgentState) -> AgentState:
        note = AgentMessage(
            role="system",
            content=(
                "Continue from the completed tool results in this exploration. "
                "Use a different read if needed, or provide a final answer. "
                "Do not repeat a previous tool call."
            ),
        )
        resume: AgentState = {
            **state,
            "messages": [note.model_dump(mode="json"), *state["messages"]],
            "answer": "",
            "halt_receipt": None,
            "stop_reason": "",
            "memory_update": None,
            "memory_status": "missing",
            "memory_model_step": 0,
            "citation_chunk_ids": [],
            "question_options": [],
        }
        return await self._advance(resume)

    def _time_left(self) -> tuple[float, str]:
        progress_deadline = self._last_progress + NO_PROGRESS_SECONDS
        if self._deadline <= progress_deadline:
            return self._deadline - self._clock(), "deadline_exceeded"
        return progress_deadline - self._clock(), "no_progress"

    async def _bounded(self, operation: Callable[[], Awaitable[T]]) -> T:
        remaining, reason = self._time_left()
        if remaining <= 0:
            raise AgentHalt(reason)
        timeout = asyncio.timeout(remaining)
        try:
            async with timeout:
                return await operation()
        except TimeoutError as exc:
            if not timeout.expired():
                raise
            raise AgentHalt(reason) from exc

    async def _intersperse(
        self, messages: list[dict[str, Any]], sequence: int, *, closing: bool,
    ) -> int:
        interjections = self._interjections
        if interjections is None:
            return sequence
        latest, additions = await self._bounded(lambda: interjections(sequence, closing))
        if latest != sequence + len(additions) or any(row.role != "user" for row in additions):
            raise AgentHalt("interjection_sequence_invalid")
        if additions:
            messages.extend(message.model_dump(mode="json") for message in additions)
            self._last_progress = self._clock()
        return latest

    async def _model_step(self, state: AgentState) -> AgentState:
        count = state["model_calls"]
        sequence = state.get("interjection_sequence", 0)
        carried_user_groups = state.get("carried_user_groups", 0)
        messages = list(state["messages"])
        try:
            await self._bounded(self._guard)
            sequence = await self._intersperse(messages, sequence, closing=False)
            async def submit(projection: AgentContext) -> AgentModelResponse:
                nonlocal count
                self.last_context = projection
                if self._stream:
                    await self._stream.thinking(count + 1)
                count += 1
                return await self._model(list(projection.messages), count)

            inputs = [AgentMessage.model_validate(message) for message in messages]
            projection = fit_agent_context(
                messages=inputs, tools=self._tools, max_bytes=self._limits.context_bytes,
                required_user_groups=1 + sequence + carried_user_groups,
                tokens_per_byte=self._tokens_per_byte,
            )
            try:
                response = await self._bounded(lambda: submit(projection))
            except AgentHalt as exc:
                if exc.reason != "provider_context_limit":
                    raise
                if not projection.retained_history_groups:
                    raise AgentHalt("context_limit") from exc
                await self._bounded(self._guard)
                compacted = fit_agent_context(
                    messages=inputs, tools=self._tools, max_bytes=self._limits.context_bytes,
                    required_user_groups=1 + sequence + carried_user_groups,
                    minimum_omitted_history_groups=(
                        projection.omitted_history_groups + projection.retained_history_groups
                    ),
                    tokens_per_byte=projection.tokens_per_byte,
                    buckets=dict(projection.bucket_caps),
                    task_root=projection.task_root,
                    max_input_tokens=projection.max_input_tokens,
                )
                try:
                    response = await self._bounded(lambda: submit(compacted))
                except AgentHalt as compacted_error:
                    if compacted_error.reason == "provider_context_limit":
                        raise AgentHalt("context_limit") from compacted_error
                    raise
            await self._bounded(self._guard)
            if response.stop_reason == "length":
                raise AgentHalt("model_output_truncated")
            if response.stop_reason in {"content_filter", "refusal"}:
                raise AgentHalt("model_output_blocked")
            allowed_reasons = (
                {None, "tool_calls"} if response.tool_calls else {None, "stop", "end_turn"}
            )
            if response.stop_reason not in allowed_reasons:
                raise AgentHalt("model_stop_unsupported")
            reply = parse_director_reply(response.text)
            if not reply.answer.strip() and not response.tool_calls:
                raise AgentHalt("model_output_empty")
            answer = public_answer(reply.answer) or ""
            if not answer and not response.tool_calls:
                raise AgentHalt("model_output_blocked")
            message = AgentMessage(role="assistant", content=answer, tool_calls=response.tool_calls)
            messages.append(message.model_dump(mode="json"))
            before_closing = sequence
            if not response.tool_calls:
                sequence = await self._intersperse(messages, sequence, closing=True)
            redirected = sequence != before_closing
            return {
                **state,
                "messages": messages,
                "model_calls": count,
                "interjection_sequence": sequence,
                "pending": [call.model_dump(mode="json") for call in response.tool_calls],
                "answer": answer,
                "memory_update": reply.memory,
                "memory_status": reply.memory_status,
                "memory_model_step": count,
                "citation_chunk_ids": [str(value) for value in reply.citation_chunk_ids],
                # A tool call continues the turn; its closing answer asks its own question.
                "question_options": (
                    list(reply.question.options)
                    if reply.question is not None and not response.tool_calls
                    else []
                ),
                "stop_reason": "" if response.tool_calls or redirected else "completed",
            }
        except (AgentHalt, AgentContextInvalid, AgentContextOverflow) as exc:
            return {
                **state,
                "messages": messages,
                "stop_reason": exc.reason,
                "interjection_sequence": sequence,
                "model_calls": count,
                "halt_receipt": make_halt_receipt(
                    exc.reason, "model", model_step=count, tool_step=state["tool_calls"],
                    finished=state["finished"],
                ).model_dump(mode="json"),
            }

    def _batch_size(self, pending: list[AgentToolCall]) -> int:
        # Decide for the whole assistant message. A proposal, dependent read or
        # duplicate anywhere in it keeps even the leading reads sequential.
        seen: set[tuple[str, str]] = set()
        for call in pending:
            if call.name not in self._parallel_reads:
                return 1
            arguments = read_arguments_identity(call.name, call.arguments)
            if arguments is None or (call.name, arguments) in seen:
                return 1
            seen.add((call.name, arguments))
        return 3

    async def _execute_batch(
        self,
        numbered: list[tuple[AgentToolCall, int]],
        attempted: set[str],
        *,
        parallel_group: bool,
    ) -> list[dict[str, Any]]:
        async def execute() -> list[dict[str, Any]]:
            # The shared emitter resets the previous answer on the first tool call.
            if self._stream:
                for call, step in numbered:
                    name = call.name if call.name in self._public_tools else "unknown_tool"
                    await self._stream.tool_call(step, name)
            attempted.update(call.call_id for call, _ in numbered)
            if not parallel_group:
                call, step = numbered[0]
                return [await self._tool(call, step)]
            outcomes = await asyncio.gather(
                *(self._tool(call, step) for call, step in numbered),
                return_exceptions=True,
            )
            # Drain all independent sessions before publishing any sibling content.
            # The durable audits remain authoritative even if the batch loses access.
            results: list[dict[str, Any]] = []
            for result in outcomes:
                if isinstance(result, BaseException):
                    raise result
                error = result.get("error")
                if isinstance(error, dict):
                    if error.get("code") == "ToolPermissionDenied":
                        raise AgentHalt("permission_denied")
                    if error.get("code") == "ContextStale":
                        raise AgentHalt("context_stale")
                results.append(result)
            return results

        results = await self._bounded(execute)
        if parallel_group:
            await self._bounded(self._guard)
        return results

    async def _tool_step(self, state: AgentState) -> AgentState:
        messages = list(state["messages"])
        repeated = dict(state["repeated"])
        finished = dict(state["finished"])
        count = state["tool_calls"]
        reason = ""
        answered: set[str] = set()
        attempted: set[str] = set()
        answer = state["answer"]
        skill_options: list[str] = []
        reference_blocked = False
        pending = [AgentToolCall.model_validate(raw) for raw in state["pending"]]
        batch_size = self._batch_size(pending)
        index = 0
        try:
            while index < len(pending) and not reason:
                await self._bounded(self._guard)
                batch = pending[index:index + batch_size]
                numbered = list(zip(batch, range(count + 1, count + 1 + len(batch)), strict=True))
                try:
                    outcomes = await self._execute_batch(
                        numbered, attempted, parallel_group=batch_size > 1 and len(pending) > 1,
                    )
                finally:
                    count += sum(call.call_id in attempted for call in batch)
                index += len(batch)
                for (call, step), result in zip(numbered, outcomes, strict=True):
                    name = call.name if call.name in self._public_tools else "unknown_tool"
                    ok = result.get("ok") is True
                    if self._stream:
                        await self._stream.tool_result(step, name, ok=ok)
                    messages.append(AgentMessage(
                        role="tool", content=json.dumps(result, ensure_ascii=False),
                        tool_call_id=call.call_id,
                    ).model_dump(mode="json"))
                    answered.add(call.call_id)
                    signature = tool_fingerprint(call, result)
                    seen = repeated.get(signature, 0)
                    repeated[signature] = seen + 1
                    if ok:
                        finished[name] = finished.get(name, 0) + 1
                        if seen == 0:
                            self._last_progress = self._clock()
                    data = result.get("data")
                    proposal_ids = data.get("proposal_ids") if isinstance(data, dict) else None
                    if ok and isinstance(proposal_ids, list) and proposal_ids:
                        if self._stream:
                            await self._stream.proposal_ready(proposal_ids)
                        reason = "completed"
                        answer = "已生成待采纳提案，请审阅后明确 Apply；尚未修改正式内容。"
                        break
                    error = result.get("error")
                    if isinstance(error, dict):
                        if (
                            not ok and error.get("code") == "REFERENCE_DELIVERY_NOT_CONFIGURED"
                            and call.name in {"project_delivery_plan_propose", SHOT_BATCH_TOOL}
                        ):
                            # End as an honest conversational answer, not a successful plan.
                            # The model must not retry by dropping an approved reference.
                            reference_blocked = True
                            answer = (
                                "当前制作方案需要参考素材，但部署尚未配置供应商可访问的 "
                                "HTTPS 入口。"
                                "请管理员配置后再继续；本轮未提交制作任务，不会自动丢弃参考素材或改成纯文生视频。"
                            )
                            reason = "completed"
                            break
                        if (
                            not ok and call.name == "creative_skill_run"
                            and error.get("code") == SKILL_OUTPUT_CONFLICT
                            and (conflict := displayable_skill_conflict(error.get("details")))
                            is not None
                        ):
                            # This is an ordinary question, never Proposal/Apply authority.
                            answer, skill_options = _skill_choice(conflict)
                            reason = "completed"
                            break
                        if error.get("code") == "ProposalTargetChanged":
                            reason = reason or "proposal_target_changed"
                        elif call.name not in self._read_only_tools:
                            if error.get("code") == "ToolPermissionDenied":
                                reason = reason or "permission_denied"
                            elif error.get("retry_class") == "refresh_context":
                                reason = reason or "context_stale"
                    if repeated[signature] >= (5 if call.name in self._read_only_tools else 3):
                        reason = reason or "repeated_tool_call"
        except AgentHalt as exc:
            reason = exc.reason

        receipt = None
        if reason:
            unresolved = [call for call in pending if call.call_id not in answered]
            not_completed = sum(call.call_id in attempted for call in unresolved)
            for call in unresolved:
                was_attempted = call.call_id in attempted
                result = {
                    "call_id": call.call_id,
                    "ok": False,
                    "execution_status": "not_completed" if was_attempted else "not_executed",
                    "error": {
                        "code": "AgentTurnStopped",
                        "reason": (
                            "skill_choice_pending" if skill_options else
                            "reference_delivery_not_configured" if reference_blocked else
                            "proposal_pending" if reason == "completed" else reason
                        ),
                        "message": (
                            "Tool completion was not confirmed; do not replay the call."
                            if was_attempted
                            else "The turn stopped before this tool was executed."
                        ),
                        "recoverable": False,
                        "retry_class": "none",
                    },
                }
                messages.append(AgentMessage(
                    role="tool", content=json.dumps(result, ensure_ascii=False),
                    tool_call_id=call.call_id,
                ).model_dump(mode="json"))
            if reason == "completed":
                messages.append(
                    AgentMessage(role="assistant", content=answer).model_dump(mode="json")
                )
            else:
                receipt = make_halt_receipt(
                    reason, "tools", model_step=state["model_calls"], tool_step=count,
                    finished=finished, not_executed=len(unresolved) - not_completed,
                    not_completed=not_completed,
                ).model_dump(mode="json")
        if skill_options or reference_blocked:
            state = {
                **state,
                "question_options": skill_options,
                "memory_update": None,
                "memory_status": "missing",
                "memory_model_step": 0,
                "citation_chunk_ids": [],
            }
        return {
            **state,
            "messages": messages,
            "tool_calls": count,
            "pending": [],
            "repeated": repeated,
            "finished": finished,
            "stop_reason": reason,
            "halt_receipt": receipt,
            "answer": answer,
        }
