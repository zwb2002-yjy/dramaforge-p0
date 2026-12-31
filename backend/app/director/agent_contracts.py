"""Director Agent requests and projections of durable turn facts."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.agent_read_service import AgentReadService
from app.assets.from_artifact_service import read_media_shot_id, read_media_source
from app.assets.models import Episode
from app.contracts.agent import AgentHaltReceipt
from app.contracts.delivered_film import DeliveredFilmBase
from app.director.agent_budget import frozen_calibration
from app.director.agent_harness import AgentLimits
from app.director.context_metrics import DirectorUsageRead
from app.director.creative_capabilities.agent_skills import SkillProduct
from app.director.research_discussion import (
    KnowledgeDiscussionRef,
    ResearchDiscussionRef,
)
from app.director.runtime.versions import AGENT_LOOP
from app.director.submission_review import SubmissionCheck, submission_check
from app.director.turn_models import DirectorTurn
from app.director.usage_advisory import UsageAdvisory, usage_advisory
from app.shared.errors import ConflictError, NotFoundError
from app.shared.vision import (
    MAX_VISION_PARTS,
    ArtifactVisionInput,
    SourceMediaInput,
)


class SelectedReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["artifact", "shot", "scene", "asset"]
    id: UUID


class AgentUIContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    episode_id: UUID | None = None
    selected_refs: list[SelectedReference] = Field(default_factory=list, max_length=20)

    async def validate_scope(
        self,
        session: AsyncSession,
        *,
        project_id: UUID,
        reader: AgentReadService,
        scope_type: str,
        scope_entity_id: UUID,
    ) -> None:
        if self.episode_id is not None:
            episode = await session.scalar(
                select(Episode.id).where(
                    Episode.id == self.episode_id, Episode.project_id == project_id
                )
            )
            if episode is None:
                raise NotFoundError("Director context not found")
        shots = {ref.id for ref in self.selected_refs if ref.kind == "shot"}
        scenes = {ref.id for ref in self.selected_refs if ref.kind == "scene"}
        for ref in self.selected_refs:
            if ref.kind == "artifact":
                media = await read_media_source(session, artifact_id=ref.id)
                if (
                    media is None
                    or media.project_id != project_id
                    or media.storage_state != "available"
                ):
                    raise NotFoundError("Director context not found")
                if shots or scenes or self.episode_id or scope_type != "project":
                    shot_id = await read_media_shot_id(
                        session, project_id=project_id, artifact_id=ref.id
                    )
                    if (
                        not shot_id
                        or (shots and shot_id not in shots)
                        or (scope_type == "shot" and shot_id != scope_entity_id)
                    ):
                        raise NotFoundError("Director context not found")
                    producer_shot = await reader.shot(shot_id)
                    scene = await reader.scene(producer_shot.scene_id)
                    if (
                        (scenes and scene.id not in scenes)
                        or (self.episode_id and self.episode_id != scene.episode_id)
                        or (scope_type == "scene" and scene.id != scope_entity_id)
                    ):
                        raise NotFoundError("Director context not found")
            elif ref.kind == "asset":
                await reader.asset(ref.id)
            else:
                shot = await reader.shot(ref.id) if ref.kind == "shot" else None
                scene = await reader.scene(shot.scene_id if shot else ref.id)
                if (
                    (self.episode_id and self.episode_id != scene.episode_id)
                    or (scope_type == "scene" and scene.id != scope_entity_id)
                    or (scope_type == "shot" and (not shot or shot.id != scope_entity_id))
                ):
                    raise NotFoundError("Director context not found")


class AgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=16000)
    request_key: str = Field(min_length=1, max_length=160)
    intent: Literal[
        "conversation", "create_goal", "continue_goal", "supplement", "revise_goal", "director",
    ] = "conversation"
    master_run_id: UUID | None = None
    delivered_film_base: DeliveredFilmBase | None = None
    predecessor_turn_id: UUID | None = None
    expected_run_revision: int | None = Field(default=None, ge=1, strict=True)
    purpose: Literal["discussion"] | None = None
    ui_context: AgentUIContext | None = None
    question_message_id: UUID | None = None
    memory_scope: Literal["project", "episode", "scene", "shot"] | None = None
    research_ref: ResearchDiscussionRef | None = None
    knowledge_ref: KnowledgeDiscussionRef | None = None
    media_parts: list[SourceMediaInput] = Field(default_factory=list, max_length=MAX_VISION_PARTS)
    frame_review: bool | None = Field(default=None, strict=True)
    expected_versions: dict[str, StrictInt] = Field(default_factory=dict, max_length=100)
    skill_ids: list[str] | None = Field(default=None, max_length=20)
    limits: AgentLimits = Field(default_factory=AgentLimits)
    resume_policy: Literal["manual", "auto_on_checkpoint"] = "manual"
    # The user's clock, minutes ahead of UTC, so a relative date is read in their day.
    utc_offset_minutes: int | None = Field(default=None, ge=-840, le=840, strict=True)

    @property
    def has_original_excerpts(self) -> bool:
        return self.research_ref is not None and self.research_ref.excerpts is not None

    @classmethod
    def from_stored(cls, raw: object) -> Self:
        if isinstance(raw, dict) and "limits" in raw:
            raw = {**raw, "limits": AgentLimits.from_stored(raw["limits"])}
        return cls.model_validate(raw)

    @classmethod
    def for_retry(cls, raw: object) -> Self:
        request = cls.from_stored(raw)
        if request.has_original_excerpts:
            raise ConflictError(
                "原文综合需要重新预览和显式发送。",
                details={"code": "RESEARCH_EXCERPT_RESELECT_REQUIRED"},
            )
        return request

    def historical_hash_input(self, stored: object) -> dict[str, Any] | None:
        """Reconstruct the exact accepted legacy identity for an idempotent read."""
        if not isinstance(stored, dict) or self.resume_policy != "manual":
            return None
        old_limits = stored.get("limits")
        retired_counts = {"model_calls", "tool_calls"}
        if not isinstance(old_limits, dict) or not retired_counts <= old_limits.keys():
            return None
        current_limits = self.limits.model_dump()
        if "deadline_seconds" not in self.limits.model_fields_set:
            current_limits["deadline_seconds"] = 120
        if current_limits != AgentLimits.from_stored(old_limits).model_dump():
            return None
        return {**self.hash_input(), "limits": old_limits}

    def hash_input(self) -> dict[str, Any]:
        # Preserve old text-only request hashes across upgrades.
        omit = set()
        if self.ui_context is None:
            omit.add("ui_context")
        if self.question_message_id is None:
            omit.add("question_message_id")
        if self.memory_scope is None:
            omit.add("memory_scope")
        if self.knowledge_ref is None:
            omit.add("knowledge_ref")
        if self.research_ref is None:
            omit.add("research_ref")
        if not self.media_parts:
            omit.add("media_parts")
        if not self.frame_review:
            omit.add("frame_review")
        if self.predecessor_turn_id is None:
            omit.add("predecessor_turn_id")
        if self.expected_run_revision is None:
            omit.add("expected_run_revision")
        if self.purpose is None:
            omit.add("purpose")
        if self.delivered_film_base is None:
            omit.add("delivered_film_base")
        if self.resume_policy == "manual":
            omit.add("resume_policy")
        if self.utc_offset_minutes is None:
            omit.add("utc_offset_minutes")
        return self.model_dump(exclude=omit)

    @field_validator("expected_versions")
    @classmethod
    def validate_versions(cls, value: dict[str, int]) -> dict[str, int]:
        for key, version_number in value.items():
            kind, _, identity = key.partition(":")
            if kind not in {"project", "episode", "scene", "shot", "asset"} or version_number < 1:
                raise ValueError("Invalid observed version")
            UUID(identity)
        return value

    @model_validator(mode="after")
    def validate_intent_binding(self) -> Self:
        if self.frame_review:
            frames = [part for part in self.media_parts if isinstance(part, ArtifactVisionInput)]
            refs = self.ui_context.selected_refs if self.ui_context else []
            shots = [ref.id for ref in refs if ref.kind == "shot"]
            media = [ref.id for ref in refs if ref.kind == "artifact"]
            if (
                self.intent != "conversation" or self.memory_scope is not None
                or self.skill_ids is not None or self.resume_policy != "manual"
                or not frames or len(frames) != len(self.media_parts)
                or len(shots) != 1 or len(media) != 1 or len(refs) != 2
                or f"shot:{shots[0]}" not in self.expected_versions
                or any(part.artifact_id != media[0] for part in frames)
                or len({part.expected_content_hash for part in frames}) != 1
                or len({part.transform.frame_time_ms for part in frames}) != len(frames)
            ):
                raise ValueError("Visual review needs a selected Shot, version and exact frames")
        if self.question_message_id is not None and (
            self.intent != "conversation" or self.memory_scope or self.research_ref
            or self.knowledge_ref or self.media_parts or self.resume_policy != "manual"
            or self.skill_ids
        ):
            raise ValueError("A question answer requires a standalone conversation")
        if self.memory_scope is not None and self.intent != "conversation":
            raise ValueError("A memory scope applies only to a discussion")
        if self.resume_policy == "auto_on_checkpoint" and (
            self.intent != "conversation" or self.media_parts or self.research_ref
            or self.knowledge_ref or self.master_run_id
        ):
            raise ValueError("Automatic continuation requires a standalone read-only exploration")
        if self.research_ref is not None and self.knowledge_ref is not None:
            raise ValueError("Select one discussion source")
        if self.knowledge_ref and (self.intent != "conversation" or self.media_parts):
            raise ValueError("Knowledge discussion requires a standalone conversation input")
        if self.research_ref and (
            self.intent not in {"conversation", "create_goal", "director"} or self.media_parts
        ):
            raise ValueError("Research requires a conversation or an explicit new story goal")
        if self.has_original_excerpts and (
            self.intent != "conversation" or self.memory_scope is not None or self.skill_ids
        ):
            raise ValueError("Exact research excerpts require a standalone research discussion")
        if self.intent == "director":
            if self.media_parts or self.frame_review:
                raise ValueError("Natural film planning requires a project text message")
            if (self.master_run_id is None) != (self.expected_run_revision is None):
                raise ValueError("A selected production goal requires its exact version")
        elif (self.intent in {"continue_goal", "revise_goal"}) != (self.master_run_id is not None):
            raise ValueError("Existing goals must be bound explicitly")
        if self.delivered_film_base is not None and self.intent != "create_goal":
            raise ValueError("An existing delivery requires a new goal")
        if self.purpose is not None and self.intent != "continue_goal":
            raise ValueError("Discussion purpose requires an explicit existing goal")
        if self.intent == "revise_goal" and self.expected_run_revision is None:
            raise ValueError("Goal revision requires an expected run revision")
        if (
            self.expected_run_revision is not None
            and self.intent not in {"revise_goal", "director"}
            and self.purpose != "discussion"
        ):
            raise ValueError("Only explicit revision or discussion may name a goal version")
        if self.intent == "supplement" and self.predecessor_turn_id is None:
            raise ValueError("A supplement requires its predecessor turn")
        if self.predecessor_turn_id is not None and self.intent not in {
            "supplement",
            "revise_goal",
        }:
            raise ValueError("Only an explicit supplement or revision can name the predecessor")
        return self


class AgentContextUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_bytes: int | None = None
    compacted_history_groups: int | None = None
    retained_history_groups: int | None = None
    window_omitted_groups: int
    excluded_incomplete_turns: int
    excluded_protected_turns: int = 0
    # The token estimate this turn was planned with and how many completed calls
    # taught it. Absent for turns admitted before the model had recorded usage.
    tokens_per_byte: float | None = None
    calibration_samples: int | None = None
    # Share of the declared window the latest model pass is reported to have used.
    window_tokens: int | None = None
    utilization: float | None = None


class AgentTurnResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: UUID
    thread_id: UUID
    master_run_id: UUID | None = None
    status: str
    transport_status: str
    assistant_message_id: UUID | None = None
    proposal_ids: list[UUID] = Field(default_factory=list)
    proposal_item_ids: list[UUID] = Field(default_factory=list)
    plan_id: UUID | None = None
    predecessor_turn_id: UUID | None = None
    queued_reason: str | None = None
    retry_of_turn_id: UUID | None = None
    retry_candidate: bool = False
    submission_check: SubmissionCheck | None = None
    next_step: str | None = None
    stop_reason: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    model_usage: DirectorUsageRead | None = None
    model_calls: int = 0
    tool_calls: int = 0
    execution_started_at: datetime | None = None
    queue_wait_seconds: float | None = None
    halt_receipt: AgentHaltReceipt | None = None
    context_usage: AgentContextUsage | None = None
    usage_advisory: UsageAdvisory | None = None
    memory_status: Literal["updated", "invalid", "missing"] | None = None
    memory_issue: Literal[
        "memory_budget_exceeded", "scope_unconfirmed", "exception_unconfirmed",
    ] | None = None
    version: int


class AgentAcceptance(BaseModel):
    """Immutable admission fact for one accepted Agent request.

    ``status`` stays ``queued`` after completion: this object describes what was
    accepted, never how the Turn later finished. Current progress is read from
    the Turn receipt (``AgentRequestState.turn``).
    """

    model_config = ConfigDict(extra="forbid")

    thread_id: UUID
    turn_id: UUID
    user_message_id: UUID
    master_run_id: UUID | None = None
    status: Literal["queued"] = "queued"
    accepted_revision: int
    predecessor_turn_id: UUID | None = None
    queued_reason: str | None = None
    retry_of_turn_id: UUID | None = None
    read_url: str
    request_key: str


class AgentRequestState(BaseModel):
    """The durable acceptance plus the current Turn receipt for one request key."""

    model_config = ConfigDict(extra="forbid")

    acceptance: AgentAcceptance
    turn: AgentTurnResult


class AgentSkillProductReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: UUID
    call_id: str
    result_hash: str
    product: SkillProduct


class AgentThreadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_type: Literal["project", "scene", "shot"] = "project"
    scope_entity_id: UUID | None = None


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()


def _can_retry_initial_funding_rejection(turn: DirectorTurn) -> bool:
    receipt = turn.output_snapshot.get("halt_receipt")
    return (
        turn.status == "failed"
        and turn.transport_status == "failed"
        and turn.intent_snapshot.get("intent") == "conversation"
        and turn.master_run_id is None
        and not turn.token_usage
        and isinstance(receipt, dict)
        and receipt.get("reason") == turn.wait_reason
        and receipt.get("phase") == "model"
        and receipt.get("model_step") == 1
        and receipt.get("tool_step") == 0
    )


def retry_candidate(turn: DirectorTurn) -> bool:
    if turn.wait_reason in {"insufficient_balance", "quota_exhausted"}:
        allowed = can_resume_turn(turn) or _can_retry_initial_funding_rejection(turn)
    elif turn.wait_reason == "invalid_credentials":
        allowed = can_resume_turn(turn)
    else:
        allowed = (
            can_resume_turn(turn)
            or (turn.status in {"failed", "cancelled"} and submission_check(turn) is not None)
            or (turn.status == "stale" and turn.wait_reason == "proposal_target_changed")
            or (
                turn.status in {"failed", "stale"}
                and turn.transport_status not in {"unknown_submission", "submission_started"}
                and turn.wait_reason not in {"unknown_submission", "PROVIDER_SUBMISSION_UNKNOWN"}
                and not turn.token_usage
            )
        )
    return (
        allowed
        and turn.proposal_id is None
        and not turn.output_snapshot.get("proposal_ids")
        and isinstance(turn.request_summary.get("request"), dict)
    )


def can_resume_turn(turn: DirectorTurn) -> bool:
    receipt = turn.output_snapshot.get("halt_receipt")
    return (
        turn.status == "failed"
        and turn.state_schema_version == AGENT_LOOP
        and turn.transport_status not in {"submission_started", "unknown_submission"}
        and isinstance(receipt, dict)
        and receipt.get("can_resume") is True
    )


def _count(values: dict[str, object], key: str) -> int | None:
    value = values.get(key)
    return value if type(value) is int and value >= 0 else None


def _share(values: dict[str, object], key: str) -> float | None:
    value = values.get(key)
    return value if type(value) is float and 0 <= value <= 1 else None


def _context_usage(
    summary: dict[str, object], snapshot: dict[str, object] | None = None,
) -> AgentContextUsage | None:
    history = summary.get("history_selection")
    projected = summary.get("context")
    if not isinstance(history, dict):
        return None
    window_omitted = _count(history, "window_omitted_groups")
    incomplete = _count(history, "excluded_incomplete_turns")
    if window_omitted is None or incomplete is None:
        return None
    projection = projected if isinstance(projected, dict) else {}
    calibration = frozen_calibration(snapshot or {})
    ratio = calibration.tokens_per_byte if calibration is not None else None
    return AgentContextUsage(
        request_bytes=_count(projection, "request_bytes"),
        compacted_history_groups=_count(projection, "omitted_history_groups"),
        retained_history_groups=_count(projection, "retained_history_groups"),
        window_omitted_groups=window_omitted,
        excluded_incomplete_turns=incomplete,
        excluded_protected_turns=_count(history, "excluded_protected_turns") or 0,
        tokens_per_byte=(
            round(ratio.numerator / ratio.denominator, 4) if ratio is not None else None
        ),
        calibration_samples=calibration.samples if calibration is not None else None,
        window_tokens=_count(projection, "window_tokens"),
        utilization=_share(projection, "utilization"),
    )


def turn_result(turn: DirectorTurn) -> AgentTurnResult:
    assert turn.thread_id is not None
    usage = _context_usage(turn.response_summary, turn.intent_snapshot)
    halt = turn.output_snapshot.get("halt_receipt")
    if isinstance(halt, dict) and halt.get("can_resume") and not can_resume_turn(turn):
        halt = {**halt, "can_resume": False}
    memory = turn.response_summary.get("memory_update")
    memory_status = memory.get("status") if isinstance(memory, dict) else None
    if turn.status != "completed" or memory_status not in {"updated", "invalid", "missing"}:
        memory_status = None
    reasons = memory.get("reasons") if isinstance(memory, dict) else None
    issue = (reasons[0] if memory_status == "invalid" and isinstance(reasons, list) and reasons
             else None)
    return AgentTurnResult.model_validate(
        {
            "turn_id": turn.id,
            "thread_id": turn.thread_id,
            "master_run_id": turn.master_run_id,
            "status": turn.status,
            "transport_status": turn.transport_status,
            "assistant_message_id": turn.output_snapshot.get("assistant_message_id"),
            "proposal_ids": turn.output_snapshot.get("proposal_ids", []),
            "proposal_item_ids": turn.output_snapshot.get("proposal_item_ids", []),
            "plan_id": turn.output_snapshot.get("plan_id"),
            "predecessor_turn_id": turn.intent_snapshot.get("predecessor_turn_id"),
            "queued_reason": turn.wait_reason if turn.status == "queued" else None,
            "retry_of_turn_id": turn.intent_snapshot.get("retry_of_turn_id"),
            "retry_candidate": retry_candidate(turn),
            "submission_check": submission_check(turn),
            "next_step": halt.get("next_step") if isinstance(halt, dict) else None,
            "halt_receipt": halt,
            "execution_started_at": turn.response_summary.get("execution_started_at"),
            "queue_wait_seconds": turn.response_summary.get("queue_wait_seconds"),
            "stop_reason": turn.wait_reason,
            "usage": turn.token_usage,
            "model_usage": DirectorUsageRead.from_turn(turn),
            "model_calls": turn.response_summary.get("model_calls", 0),
            "tool_calls": turn.response_summary.get("tool_calls", 0),
            "context_usage": usage,
            "usage_advisory": usage_advisory(turn),
            "memory_status": memory_status,
            "memory_issue": issue if issue in (
                "memory_budget_exceeded", "scope_unconfirmed", "exception_unconfirmed",
            ) else None,
            "version": turn.revision,
        }
    )
