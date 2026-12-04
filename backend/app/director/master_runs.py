"""MasterRun use cases: origin binding, immutable plans, control receipts.

The service owns only goal/plan/control facts. Execution evidence stays in the
existing Turn, BusinessFlow, NodeRun and ProviderOperation records; nothing here
creates a second runtime or a second task state machine.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from math import gcd
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.access.models import Project, User, Workspace
from app.assets.script_import import parse_script_markdown, parse_serial_draft
from app.contracts.delivered_film import (
    DELIVERED_FILM_INPUT,
    DELIVERED_RENDER_MEDIA,
    DeliveredEpisodeEvidence,
    DeliveredEpisodeSnapshot,
    DeliveredFilmBase,
    DeliveredFilmEvidence,
    DeliveredFirstFrameBinding,
    DeliveredMediaBinding,
    DeliveredMediaSource,
    DeliveredRenderMedia,
)
from app.contracts.delivery_verification import COMPLETION_RULES
from app.contracts.domain_events import (
    MasterRunChanged,
    MasterRunPlanApplied,
    MasterRunPlanProposed,
)
from app.contracts.film_story_updates import ShotStoryText
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmGenerationPreview,
    ProductionFilmPort,
)
from app.director.agent_sources import (
    AgentSourceBasis,
    SourceKind,
    direct_source_basis,
    freeze_media_context_sources,
    merge_source_bases,
    read_source_basis,
    require_plan_sources,
)
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import (
    FLOW_TERMINAL_STATUSES,
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import (
    BusinessFlowDefinitionRegistry,
    BusinessFlowService,
    normalize_dispositions,
    validate_plan_flows,
)
from app.director.cancel_execution import run_production_stop
from app.director.complete_film_inputs import (
    CompleteFilmInputChange,
    complete_film_input_changes,
    read_complete_film_inputs,
    require_complete_film_inputs,
    require_open_film_generation_slot,
    story_with_adopted_versions,
)
from app.director.complete_film_plan import (
    COMPLETION as COMPLETE_FILM_COMPLETION,
)
from app.director.complete_film_plan import (
    SCHEMA_VERSION as COMPLETE_FILM_SCHEMA,
)
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmChanges,
    CompleteFilmEpisodePreview,
    CompleteFilmPlanInput,
    CompleteFilmPreview,
    CompleteFilmRenderFrame,
    CompleteFilmReviewTarget,
    CompleteFilmSourceFact,
    CompleteFilmStepPreview,
    FilmReceipts,
    FilmStepKey,
    FilmStoryUpdatePreview,
    complete_film_definitions,
    complete_film_story_matches,
    complete_film_workflows,
    existing_story_receipt,
    film_episode_key,
    film_media_key,
    film_story_document,
    film_story_receipt_matches,
    freeze_film_story_draft,
    freeze_generation,
    freeze_timeline,
    read_story_receipt,
    require_empty_story,
    require_film_production,
    require_film_story_additions,
    require_film_story_updates,
)
from app.director.delivered_film import (
    RETAINED_FILM_DELIVERIES,
    delivered_film_draft,
    delivered_film_input,
    delivered_film_stale,
    delivered_first_frame,
    delivered_render_media,
    delivery_from_receipt,
    retained_film_deliveries,
)
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmPlanSectionRead,
    FilmRevisionBase,
    FilmRevisionDiff,
    FilmRevisionInput,
    FilmRevisionProviderCalls,
    describe_formal_revision,
    read_film_plan_section,
    revise_film_plan,
)
from app.director.goal_limits import reserved_production_calls
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunControlReceipt,
    DirectorMasterRunPlan,
)
from app.director.master_run_notices import append_master_run_notice
from app.director.plan_retirement import (
    is_retired_film_plan,
    is_retired_film_plan_data,
    retired_film_plan,
)
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.production_source_evidence import (
    MEDIA_PLAN_CONTEXT_SOURCES,
    PLAN_SOURCE_BASIS,
    RENDER_PLAN_CONTEXT_SOURCES,
)

PLAN_COMMAND = "director.master_run_plan_apply"
PLAN_SCHEMA_VERSION = "master_plan_v1"
PLAN_TOP_LEVEL_KEYS = frozenset(
    {"goal", "flows", "dependencies", "completion", "input_versions", "limits", "decision_basis"}
)
PLAN_OPTIONAL_KEYS = frozenset({"supersedes_plan_id", "change_reason", "flow_dispositions"})
_PREVIOUS_FILM_CANDIDATE = "previous_candidate_plan_id"

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
_GENERATION_CONFIRMATION_FIELDS: dict[str, Literal[True] | set[str]] = {
    "after": True,
    "key": True,
    "execution": {"expected_shot_version", "plan_fingerprint", "compiler_wire_fingerprint"},
}
FilmStepRecord = tuple[
    DirectorBusinessFlowInstance, DirectorBusinessFlowStep, DirectorBusinessFlowStepAttempt | None,
]

# Frozen edges from DIRECTOR_RUNTIME; unlisted pairs are refused without a write.
ALLOWED_EDGES: dict[str, frozenset[str]] = {
    "planning": frozenset({"waiting", "paused", "stopping", "failed"}),
    "waiting": frozenset({"running", "paused", "stopping", "succeeded", "failed"}),
    "running": frozenset({"waiting", "paused", "stopping", "succeeded", "failed"}),
    "paused": frozenset({"planning", "waiting", "stopping", "failed"}),
    "stopping": frozenset({"cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

CONTROL_OPERATIONS = frozenset({"pause", "resume", "cancel"})
DELIVERY_LIMITS = {"max_model_calls": 0, "max_tool_calls": 0, "max_provider_calls": 0}


def valid_delivery_limits(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != DELIVERY_LIMITS.keys():
        return False
    return (
        type(value["max_model_calls"]) is int and 0 <= value["max_model_calls"] <= 6
        and type(value["max_tool_calls"]) is int and 0 <= value["max_tool_calls"] <= 12
        and type(value["max_provider_calls"]) is int
        and 0 <= value["max_provider_calls"] <= 1000
    )


class PlanConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    plan_id: UUID
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_run_revision: int = Field(strict=True, ge=1)
    expected_control_epoch: int = Field(strict=True, ge=0)


@dataclass(frozen=True)
class ConfirmedFilmPlanRead:
    """A bounded read plus private provenance for rechecking later model submissions.

    Only ``master_run_id`` and ``page`` belong in a tool response. ``source_basis``
    stays with the caller's internal tool receipt and submission checks.
    """

    master_run_id: UUID
    page: FilmPlanSectionRead
    source_basis: AgentSourceBasis


def _canonical(value: object) -> str:
    """Stable JSON: sorted keys, preserved array order, no NaN/infinity."""
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )


def plan_hash(schema_version: str, plan_data: dict[str, object]) -> str:
    return hashlib.sha256(
        _canonical({"schema_version": schema_version, "plan_data": plan_data}).encode()
    ).hexdigest()


def _request_hash(operation: str, expected_revision: int, reason: str) -> str:
    return hashlib.sha256(
        _canonical(
            {"operation": operation, "expected_revision": expected_revision, "reason": reason}
        ).encode()
    ).hexdigest()


def _state_conflict(code: str, message: str, **details: object) -> ConflictError:
    return ConflictError(message, details={"code": code, **details})


def is_unconfirmed_film_planning(run: DirectorMasterRun) -> bool:
    return run.status == "planning" and run.desired_state == "run" and run.current_plan_id is None


def can_revise_film_plan(run: DirectorMasterRun) -> bool:
    return is_unconfirmed_film_planning(run) or (
        run.status == "paused" and run.desired_state == "pause" and run.current_plan_id is not None
    )


def _film_plan_scope(run: DirectorMasterRun) -> Select[tuple[DirectorMasterRunPlan]]:
    return select(DirectorMasterRunPlan).where(
        DirectorMasterRunPlan.master_run_id == run.id,
        DirectorMasterRunPlan.project_id == run.project_id,
        DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
    )


def _film_generation_keys(film: CompleteFilmPlanInput) -> Iterator[str]:
    return (
        film_media_key(episode.episode_number, generation.key)
        for episode in film.episodes for generation in episode.generations
    )


async def latest_pending_film_plan(
    session: AsyncSession, run: DirectorMasterRun,
) -> DirectorMasterRunPlan | None:
    result = await session.execute(
        _film_plan_scope(run).join(
            DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
        ).where(
            DirectorProposalItem.project_id == run.project_id,
            DirectorProposalItem.command == PLAN_COMMAND,
            DirectorProposalItem.status == "pending",
        ).order_by(DirectorMasterRunPlan.revision.desc()).limit(1)
    )
    return result.scalar_one_or_none()


def pending_film_basis(
    run: DirectorMasterRun, candidate: DirectorMasterRunPlan | None,
) -> dict[str, object]:
    return {
        "run_revision": run.revision,
        "pending_plan": ({
            "plan_id": str(candidate.id), "revision": candidate.revision,
            "plan_hash": candidate.plan_hash,
        } if candidate is not None else None),
    }


def pending_film_basis_matches(
    turn: DirectorTurn, run: DirectorMasterRun, candidate: DirectorMasterRunPlan | None,
) -> bool:
    if candidate is not None and (
        plan_hash(candidate.schema_version, candidate.plan_data) != candidate.plan_hash
    ):
        return False
    expected = turn.intent_snapshot.get("pending_film_basis")
    if expected == pending_film_basis(run, candidate):
        return True
    # A later step of this same Turn may observe the candidate it wrote.
    return (
        isinstance(expected, dict) and expected.get("run_revision") == run.revision
        and candidate is not None and candidate.created_by_turn_id == turn.id
        and candidate.revision == turn.plan_revision
    )


def _film_revision_ref(
    run: DirectorMasterRun,
    plan: DirectorMasterRunPlan,
    kind: Literal["pending", "accepted", "delivered"],
) -> FilmRevisionBase:
    return FilmRevisionBase(
        kind=kind, plan_id=plan.id, plan_revision=plan.revision, plan_hash=plan.plan_hash,
        run_revision=run.revision,
    )


class MasterRunService:
    """Caller owns the transaction; every method re-checks project ownership first."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        flow_registry: BusinessFlowDefinitionRegistry | None = None,
        run_production: ProductionRunPort | None = None,
        film_production: ProductionFilmPort | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flow_registry = flow_registry
        self._run_production = run_production
        self._film_production = film_production

    def _flows(self) -> BusinessFlowService:
        return BusinessFlowService(
            self._session,
            actor=self._actor,
            project=self._project,
            registry=self._flow_registry,
            run_production=self._run_production,
        )

    # ----- reads -----------------------------------------------------------
    async def _locked(self, run_id: UUID) -> DirectorMasterRun:
        """Project is locked first so control, plan and turn binding serialize."""
        await self._session.scalar(
            select(Project)
            .where(Project.id == self._project.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = await self._session.scalar(
            select(DirectorMasterRun)
            .where(
                DirectorMasterRun.id == run_id,
                DirectorMasterRun.project_id == self._project.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if run is None:
            raise NotFoundError("master run not found")
        return run

    async def get(self, run_id: UUID) -> DirectorMasterRun:
        require_project_scope(self._session, self._project.id)
        run = await self._session.scalar(
            select(DirectorMasterRun).where(
                DirectorMasterRun.id == run_id,
                DirectorMasterRun.project_id == self._project.id,
            )
        )
        if run is None:
            raise NotFoundError("master run not found")
        return run

    async def list_runs(
        self, *, status: str | None = None, include_archived: bool = False,
        limit: int = 50, offset: int = 0,
    ) -> list[DirectorMasterRun]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid master run page")
        query = select(DirectorMasterRun).where(
            DirectorMasterRun.project_id == self._project.id
        )
        if status in {"waiting", "running"}:
            query = query.where(DirectorMasterRun.status.in_(("waiting", "running")))
        elif status is not None:
            query = query.where(DirectorMasterRun.status == status)
        if not include_archived:
            query = query.where(DirectorMasterRun.archived_at.is_(None))
        query = query.order_by(DirectorMasterRun.updated_at.desc(), DirectorMasterRun.id)
        if status in {"waiting", "running"}:
            result: list[DirectorMasterRun] = []
            scan_offset = 0
            while len(result) < limit:
                batch = list(await self._session.scalars(query.limit(50).offset(scan_offset)))
                for run in batch:
                    if (await self.activity(run))[0] != status:
                        continue
                    if offset:
                        offset -= 1
                        continue
                    result.append(run)
                    if len(result) == limit:
                        return result
                if len(batch) < 50:
                    break
                scan_offset += len(batch)
            return result
        return list(
            await self._session.scalars(
                query.limit(limit).offset(offset)
            )
        )

    async def list_plans(
        self, run_id: UUID, *, limit: int = 50, offset: int = 0,
    ) -> list[DirectorMasterRunPlan]:
        await self.get(run_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid plan page")
        return list(
            await self._session.scalars(
                select(DirectorMasterRunPlan)
                .where(
                    DirectorMasterRunPlan.master_run_id == run_id,
                    DirectorMasterRunPlan.project_id == self._project.id,
                )
                .order_by(DirectorMasterRunPlan.revision.desc())
                .limit(limit)
                .offset(offset)
            )
        )

    async def get_plan(self, run_id: UUID, plan_id: UUID) -> DirectorMasterRunPlan:
        await self.get(run_id)
        plan = await self._session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.id == plan_id,
                DirectorMasterRunPlan.master_run_id == run_id,
                DirectorMasterRunPlan.project_id == self._project.id,
            )
        )
        if plan is None:
            raise NotFoundError("master run plan not found")
        return plan

    async def current_plan(self, run: DirectorMasterRun) -> DirectorMasterRunPlan | None:
        if run.current_plan_id is None:
            return None
        return await self.plan_by_id(run.current_plan_id)

    async def plan_by_id(self, plan_id: UUID) -> DirectorMasterRunPlan | None:
        return cast(
            DirectorMasterRunPlan | None,
            await self._session.scalar(
                select(DirectorMasterRunPlan).where(
                    DirectorMasterRunPlan.id == plan_id,
                    DirectorMasterRunPlan.project_id == self._project.id,
                )
            ),
        )

    async def list_readable_goals(
        self, *, thread_id: UUID, limit: int = 6, offset: int = 0,
    ) -> list[DirectorMasterRun]:
        """Discover same-thread goal identities without creative text or control actions."""
        if not 1 <= limit <= 11 or not 0 <= offset <= 100_000:
            raise ValidationAppError("Invalid Director goal directory page")
        query = select(DirectorMasterRun).join(
            DirectorThread, DirectorThread.id == DirectorMasterRun.source_thread_id,
        ).join(Workspace, Workspace.id == DirectorMasterRun.workspace_id).where(
            DirectorMasterRun.project_id == self._project.id,
            DirectorMasterRun.workspace_id == self._project.workspace_id,
            DirectorMasterRun.actor_id == self._actor.id,
            DirectorMasterRun.source_thread_id == thread_id,
            Workspace.owner_user_id == self._actor.id,
            DirectorThread.project_id == self._project.id,
            DirectorThread.created_by == self._actor.id,
            DirectorThread.scope_type == "project",
            DirectorThread.scope_entity_id == self._project.id,
        ).order_by(DirectorMasterRun.created_at.desc(), DirectorMasterRun.id.desc())
        return list(await self._session.scalars(query.offset(offset).limit(limit)))

    async def read_confirmed_film_plan(
        self, run_id: UUID, *, thread_id: UUID, model_resolution: dict[str, object],
        content_bytes: int = 4096,
    ) -> ConfirmedFilmPlanRead:
        """Read the bounded directory of this goal's current confirmed plan.

        This does not bind the conversation to a goal or grant revision authority.
        The returned base identifies the immutable plan for subsequent page reads.
        """
        require_project_scope(self._session, self._project.id)
        run = await self._session.scalar(select(DirectorMasterRun).where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == self._project.id,
            DirectorMasterRun.workspace_id == self._project.workspace_id,
            DirectorMasterRun.actor_id == self._actor.id,
            DirectorMasterRun.source_thread_id == thread_id,
        ).execution_options(populate_existing=True))
        if run is None or run.current_plan_id is None:
            raise NotFoundError("confirmed film plan not found")
        plan = await self._session.scalar(select(DirectorMasterRunPlan).where(
            DirectorMasterRunPlan.id == run.current_plan_id,
            DirectorMasterRunPlan.master_run_id == run.id,
            DirectorMasterRunPlan.project_id == self._project.id,
        ).execution_options(populate_existing=True))
        if plan is None:
            raise NotFoundError("confirmed film plan not found")
        return await self.read_confirmed_film_plan_section(
            run_id, thread_id=thread_id, model_resolution=model_resolution,
            content_bytes=content_bytes,
            request=FilmPlanSectionInput(
                base=FilmRevisionBase(
                    kind="accepted", plan_id=plan.id, plan_revision=plan.revision,
                    plan_hash=plan.plan_hash, run_revision=run.revision,
                ),
                section="index",
            ),
        )

    async def read_confirmed_film_plan_section(
        self, run_id: UUID, *, thread_id: UUID, request: FilmPlanSectionInput,
        model_resolution: dict[str, object], content_bytes: int = 4096,
    ) -> ConfirmedFilmPlanRead:
        """Read an exact previously confirmed plan, never substitute the latest one.

        ``base.run_revision`` records the directory read, not a control precondition:
        progress, pause or replacement cannot change the immutable page being read.
        Revision commands retain their separate, stricter admission path.
        """
        require_project_scope(self._session, self._project.id)
        if request.base.kind != "accepted":
            raise ValidationAppError("只读入口仅接受已确认方案的精确引用。")
        plan = await self._session.scalar(
            select(DirectorMasterRunPlan)
            .join(DirectorMasterRun, DirectorMasterRun.id == DirectorMasterRunPlan.master_run_id)
            .join(Workspace, Workspace.id == DirectorMasterRun.workspace_id)
            .join(DirectorThread, DirectorThread.id == DirectorMasterRun.source_thread_id)
            .join(
                DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
            )
            .join(DirectorProposal, DirectorProposal.id == DirectorProposalItem.proposal_id)
            .where(
                DirectorMasterRun.id == run_id,
                DirectorMasterRun.project_id == self._project.id,
                DirectorMasterRun.workspace_id == self._project.workspace_id,
                DirectorMasterRun.actor_id == self._actor.id,
                DirectorMasterRun.source_thread_id == thread_id,
                Workspace.owner_user_id == self._actor.id,
                DirectorThread.project_id == self._project.id,
                DirectorThread.created_by == self._actor.id,
                DirectorThread.scope_type == "project",
                DirectorThread.scope_entity_id == self._project.id,
                DirectorMasterRunPlan.id == request.base.plan_id,
                DirectorMasterRunPlan.project_id == self._project.id,
                DirectorMasterRunPlan.created_by_actor_id == self._actor.id,
                DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
                DirectorProposalItem.project_id == self._project.id,
                DirectorProposal.project_id == self._project.id,
                DirectorProposal.thread_id == thread_id,
                DirectorProposal.created_by == self._actor.id,
            ).execution_options(populate_existing=True)
        )
        if plan is None:
            raise NotFoundError("confirmed film plan not found")
        if (
            plan.revision != request.base.plan_revision or plan.plan_hash != request.base.plan_hash
            or not await self._plan_confirmed(plan, lock=False)
        ):
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "已确认方案引用不匹配或确认依据已失效。")
        basis = await require_plan_sources(
            self._session, plan=plan, project=self._project, actor_id=self._actor.id,
            thread_id=thread_id, model_resolution=model_resolution,
        )
        film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
        return ConfirmedFilmPlanRead(
            master_run_id=run_id, source_basis=basis,
            page=read_film_plan_section(film, request=request, content_bytes=content_bytes),
        )

    # ----- goal creation ---------------------------------------------------
    async def create_for_origin_turn(
        self, *, turn_id: UUID, goal: str,
    ) -> DirectorMasterRun:
        """Bind one continuous goal to an existing Agent Turn (same transaction).

        Only a real, thread-bound Agent Turn originated by this actor may own a
        run. A second goal for the same turn returns the original binding or
        refuses a different goal; the origin can never be re-bound.
        """
        if len(goal) > 16000:
            raise ValidationAppError("创作目标必须为1至16000个字符")
        text = goal.strip()
        if not text:
            raise ValidationAppError("创作目标必须为1至16000个字符")
        turn = await self._session.scalar(
            select(DirectorTurn).where(
                DirectorTurn.id == turn_id,
                DirectorTurn.project_id == self._project.id,
            )
        )
        if turn is None:
            raise NotFoundError("director turn not found")
        if turn.turn_kind != "agent" or turn.thread_id is None:
            raise ValidationAppError(
                "只有对话中的 Agent Turn 可以建立持续目标",
                details={"code": "MASTER_RUN_ORIGIN_KIND"},
            )
        if (
            turn.actor_id != self._actor.id
            or turn.workspace_id != self._project.workspace_id
        ):
            raise ConflictError(
                "该轮次不属于当前用户或工作空间",
                details={"code": "MASTER_RUN_ORIGIN_MISMATCH"},
            )
        existing = await self._session.scalar(
            select(DirectorMasterRun).where(
                DirectorMasterRun.project_id == self._project.id,
                DirectorMasterRun.origin_turn_id == turn_id,
            )
        )
        if existing is not None:
            request = turn.request_summary.get("request")
            original = request.get("content") if isinstance(request, dict) else None
            if (
                not isinstance(request, dict)
                or request.get("intent") != "create_goal"
                or not isinstance(original, str)
                or original.strip() != text
            ):
                raise ConflictError(
                    "该轮次已经绑定了另一个持续目标",
                    details={"code": "MASTER_RUN_ORIGIN_REBOUND", "run_id": str(existing.id)},
                )
            return existing
        run = DirectorMasterRun(
            project_id=self._project.id,
            workspace_id=self._project.workspace_id,
            actor_id=self._actor.id,
            source_thread_id=turn.thread_id,
            origin_turn_id=turn.id,
            origin_turn_kind="agent",
            goal=text,
            status="planning",
            desired_state="run",
            revision=1,
            control_epoch=0,
        )
        self._session.add(run)
        await self._session.flush()
        if turn.master_run_id is None:
            turn.master_run_id = run.id
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return run

    # ----- plans -----------------------------------------------------------
    async def _initial_plan_turn(self, run: DirectorMasterRun, turn: DirectorTurn) -> bool:
        if (
            run.current_plan_id is not None or run.status != "planning"
            or run.desired_state != "run"
            or turn.master_run_id != run.id or turn.project_id != run.project_id
            or turn.actor_id != run.actor_id or run.actor_id != self._actor.id
            or turn.thread_id != run.source_thread_id or turn.scope_type != "project"
        ):
            return False
        if run.origin_turn_id == turn.id:
            return True
        snapshot = turn.intent_snapshot
        if (
            snapshot.get("intent") != "create_goal"
            or snapshot.get("retry_origin_turn_id") != str(run.origin_turn_id)
        ):
            return False
        try:
            prior_id = UUID(str(snapshot.get("retry_of_turn_id")))
        except ValueError:
            return False
        prior = await self._session.scalar(select(DirectorTurn).where(
            DirectorTurn.id == prior_id, DirectorTurn.project_id == run.project_id,
            DirectorTurn.master_run_id == run.id, DirectorTurn.thread_id == run.source_thread_id,
            DirectorTurn.actor_id == run.actor_id, DirectorTurn.status == "failed",
        ).execution_options(populate_existing=True))
        indeterminate = {"submission_started", "unknown_submission"}
        if (
            prior is None or prior.transport_status in indeterminate
            or prior.wait_reason in indeterminate
            or prior.proposal_id is not None or prior.output_snapshot.get("proposal_ids")
        ):
            return False
        earlier_plan = await self._session.scalar(select(DirectorMasterRunPlan.id).where(
            DirectorMasterRunPlan.master_run_id == run.id,
            DirectorMasterRunPlan.project_id == run.project_id,
            DirectorMasterRunPlan.created_by_turn_id.in_((prior_id, run.origin_turn_id)),
        ).limit(1))
        uncertain = await self._session.scalar(select(DirectorInvocation.id).where(
            DirectorInvocation.project_id == run.project_id,
            DirectorInvocation.turn_id == prior.id,
            DirectorInvocation.status.in_(indeterminate),
        ).limit(1))
        return earlier_plan is None and uncertain is None

    async def film_revision_bases(self, run: DirectorMasterRun) -> list[FilmRevisionBase]:
        """Capture available immutable sources while the caller holds the goal lock."""
        pending = await latest_pending_film_plan(self._session, run)
        bases = []
        if (
            pending is not None
            and plan_hash(pending.schema_version, pending.plan_data) == pending.plan_hash
        ):
            bases.append(_film_revision_ref(run, pending, "pending"))
        if current := await self.confirmed_complete_film(run):
            bases.append(_film_revision_ref(run, current, "accepted"))
        return bases

    async def _original_film_plan(
        self, base: DeliveredFilmBase, *, thread_id: UUID,
    ) -> tuple[DirectorMasterRun, DirectorMasterRunPlan]:
        run = await self.get(base.master_run_id)
        if (
            run.status != "succeeded" or run.current_plan_id != base.plan_id
            or run.workspace_id != self._project.workspace_id
            or run.actor_id != self._actor.id or run.source_thread_id != thread_id
        ):
            raise delivered_film_stale()
        plan = await self.confirmed_complete_film(run)
        if (
            plan is None or plan.revision != base.plan_revision or plan.plan_hash != base.plan_hash
            or not self._film_plan_intact(plan)
        ):
            raise delivered_film_stale()
        return run, plan

    async def freeze_delivered_film(
        self, base: DeliveredFilmBase, *, thread_id: UUID,
    ) -> DeliveredFilmEvidence:
        run, plan = await self._original_film_plan(base, thread_id=thread_id)
        film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
        receipts = {
            instance.flow_key: await self._flows().complete_film_receipts(instance.id)
            for instance in await self._flows().list_for_run(run.id) if instance.plan_id == plan.id
        }
        story = receipts.get(STORY_FLOW_KEY, {}).get("apply_story")
        if story is None:
            raise delivered_film_stale()
        retained = retained_film_deliveries(plan.plan_data)
        episodes = []
        try:
            for episode in film.episodes:
                number = episode.episode_number
                if (prior := retained.get(number)) is None:
                    raw = receipts.get(film_episode_key(number), {}).get("deliver")
                    if raw is None:
                        raise delivered_film_stale()
                    prior = delivery_from_receipt(number, raw)
                episodes.append(prior)
        except ValidationError as exc:
            raise delivered_film_stale() from exc
        frozen = DeliveredFilmEvidence(
            base=base, run_revision=run.revision, story=story, episodes=tuple(episodes),
        )
        _, _, first_frames = await self.delivered_revision_content(frozen, plan)
        return frozen.model_copy(update={"first_frames": first_frames})

    async def delivered_revision_content(
        self, evidence: DeliveredFilmEvidence, plan: DirectorMasterRunPlan,
    ) -> tuple[
        CompleteFilmPlanInput, dict[int, dict[str, DeliveredMediaBinding]],
        tuple[DeliveredFirstFrameBinding, ...],
    ]:
        production = require_film_production(self._film_production)
        snapshots: dict[int, DeliveredEpisodeSnapshot] = {}
        for episode in evidence.episodes:
            snapshots[episode.episode_number] = await production.original_delivery(
                project_id=self._project.id, evidence=episode,
            )
        try:
            parent = delivered_film_input(plan.plan_data)
            return delivered_film_draft(
                CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"]), snapshots,
                inherited_frames=parent.first_frames if parent is not None else (),
            )
        except ValidationError as exc:
            raise delivered_film_stale() from exc

    async def _delivered_origin(self, run: DirectorMasterRun) -> DeliveredFilmEvidence | None:
        origin = await self._session.scalar(select(DirectorTurn).where(
            DirectorTurn.id == run.origin_turn_id,
            DirectorTurn.project_id == run.project_id,
            DirectorTurn.workspace_id == run.workspace_id,
            DirectorTurn.actor_id == run.actor_id,
            DirectorTurn.thread_id == run.source_thread_id,
        ))
        return delivered_film_input(origin.intent_snapshot) if origin is not None else None

    async def revision_film_base(
        self, turn: DirectorTurn, base: FilmRevisionBase, *, lock: bool = True,
    ) -> DirectorMasterRunPlan:
        def stale() -> ConflictError:
            return _state_conflict("MASTER_RUN_PLAN_STALE", "修订所依据的方案已变化，请重新读取。")

        frozen = turn.intent_snapshot.get("film_revision_bases")
        if (
            turn.master_run_id is None or turn.scope_type != "project"
            or turn.scope_entity_id != self._project.id
            or turn.intent_snapshot.get("intent") not in {"revise_goal", "create_goal"}
            or not isinstance(frozen, list) or base.model_dump(mode="json") not in frozen
        ):
            raise stale()
        run = await self._locked(turn.master_run_id) if lock else await self.get(turn.master_run_id)
        if (
            turn.project_id != run.project_id or turn.actor_id != run.actor_id
            or self._actor.id != run.actor_id or turn.thread_id != run.source_thread_id
            or turn.workspace_id != run.workspace_id
            or run.workspace_id != self._project.workspace_id
        ):
            raise stale()
        pending = await latest_pending_film_plan(self._session, run)
        if turn.intent_snapshot.get("pending_film_basis") != pending_film_basis(run, pending):
            raise stale()
        if base.kind == "delivered":
            delivered = await self._delivered_origin(run)
            if delivered is None or run.status not in {"planning", "paused"}:
                raise stale()
            original, plan = await self._original_film_plan(
                delivered.base, thread_id=run.source_thread_id,
            )
            if _film_revision_ref(original, plan, "delivered") != base:
                raise stale()
            return plan
        if (
            turn.intent_snapshot.get("intent") != "revise_goal"
            or not can_revise_film_plan(run) or run.revision != base.run_revision
        ):
            raise stale()
        current_plan = pending if base.kind == "pending" else await self.current_plan(run)
        if (
            current_plan is None or current_plan.schema_version != COMPLETE_FILM_SCHEMA
            or _film_revision_ref(run, current_plan, base.kind) != base
            or plan_hash(current_plan.schema_version, current_plan.plan_data)
            != current_plan.plan_hash
            or (base.kind == "accepted" and not await self._plan_confirmed(current_plan, lock=lock))
        ):
            raise stale()
        return current_plan

    async def propose_complete_film(
        self, turn: DirectorTurn, *, film: CompleteFilmPlanInput | None = None,
        revision: FilmRevisionInput | None = None,
        max_provider_calls: int | None = None,
        source_basis: AgentSourceBasis,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if (film is None) == (revision is None):
            raise ValidationAppError("必须恰好提供一个完整成片方案或冻结方案的局部修订。")
        if turn.master_run_id is None or turn.scope_type != "project":
            raise ValidationAppError("成片计划必须来自当前作品的持续目标")
        run = await self._locked(turn.master_run_id)
        current = await self.current_plan(run)
        initial = await self._initial_plan_turn(run, turn)
        current_revision = current.revision if current else None
        revision_turn = (
            turn.intent_snapshot.get("intent") == "revise_goal"
            and can_revise_film_plan(run)
            and (current is None or turn.plan_revision == current_revision)
        )
        if (
            turn.project_id != run.project_id or turn.actor_id != run.actor_id
            or turn.thread_id != run.source_thread_id
            or not (initial or revision_turn)
        ):
            raise ConflictError("当前对话轮次无法更改该成片计划")
        if (revision_turn or "pending_film_basis" in turn.intent_snapshot) and not (
            pending_film_basis_matches(
                turn, run, await latest_pending_film_plan(self._session, run),
            )
        ):
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "待确认方案已变化，请根据最新方案继续。")
        if revision is not None:
            base = await self.revision_film_base(turn, revision.base)
            return await self._revise_complete_film(
                run, turn, base, revision, max_provider_calls=max_provider_calls,
                source_basis=source_basis,
            )
        assert film is not None
        return await self._complete_film_candidate(
            run, film, turn_id=turn.id, max_provider_calls=max_provider_calls,
            source_basis=source_basis,
        )

    async def _revise_complete_film(
        self,
        run: DirectorMasterRun,
        turn: DirectorTurn,
        base: DirectorMasterRunPlan,
        revision: FilmRevisionInput,
        *,
        max_provider_calls: int | None,
        source_basis: AgentSourceBasis,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        delivered = await self._delivered_origin(run) if revision.base.kind == "delivered" else None
        if delivered is not None:
            original, _, _ = await self.delivered_revision_content(delivered, base)
        else:
            original = CompleteFilmPlanInput.model_validate(base.plan_data["complete_film"])
        if base.id == run.current_plan_id and (
            not (original.story_updates or original.story_additions) or any(
                instance.flow_key == STORY_FLOW_KEY and step.step_key == "apply_story"
                and step.status == "succeeded"
                for instance, step, _ in await self._flows().complete_film_steps(base)
            )
        ):
            original = original.model_copy(update={"story_updates": [], "story_additions": []})
        film, changes, affected, preserved = revise_film_plan(original, revision)
        limit = cast(dict[str, int], base.plan_data["limits"])["max_provider_calls"]
        prior_new_calls = cast(int, base.plan_data["new_provider_calls"])
        diff = FilmRevisionDiff(
            base=revision.base, changes=changes, affected_generation_keys=affected,
            preserved_episode_numbers=preserved, provider_calls=FilmRevisionProviderCalls(
                before_total=limit, before_new=prior_new_calls, after_total=0, after_new=0,
            ),
        )
        total_cap = revision.max_total_provider_calls
        return await self._complete_film_candidate(
            run, film, turn_id=turn.id, source_basis=source_basis, revision_diff=diff,
            max_provider_calls=(
                (0 if delivered is not None else prior_new_calls)
                if max_provider_calls is None else max_provider_calls
            ),
            max_total_provider_calls=(
                limit if delivered is None and total_cap is None else total_cap
            ),
        )

    async def propose_complete_film_for_run(
        self, *, run_id: UUID, expected_run_revision: int, film: CompleteFilmPlanInput,
        base: FilmRevisionBase | None = None,
    ) -> DirectorMasterRunPlan:
        run = await self._locked(run_id)
        if run.actor_id != self._actor.id:
            raise ConflictError("仅当前目标的所有者可以提交制作计划")
        if expected_run_revision != run.revision:
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "目标已变化，请重新预览")
        current = await self.current_plan(run)
        if is_retired_film_plan(current):
            raise retired_film_plan()
        pending = await latest_pending_film_plan(self._session, run)
        prior = pending if pending is not None else current
        if prior is not None and base is None:
            raise _state_conflict("MASTER_RUN_PLAN_BASE_REQUIRED", "请提交当前成片方案的准确版本。")
        if prior is None:
            matches = base is None and run.current_plan_id is None
        else:
            kind: Literal["pending", "accepted"] = "pending" if pending is not None else "accepted"
            matches = base == _film_revision_ref(run, prior, kind) and self._film_plan_intact(prior)
        if not matches:
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "原成片方案已变化，请重新读取。")
        plan, _ = await self._complete_film_candidate(
            run, film, source_basis=await self._manual_film_origin(run),
        )
        return plan

    @staticmethod
    def _film_plan_intact(plan: DirectorMasterRunPlan) -> bool:
        return (
            plan.schema_version == COMPLETE_FILM_SCHEMA
            and plan_hash(plan.schema_version, plan.plan_data) == plan.plan_hash
        )

    async def _manual_film_origin(self, run: DirectorMasterRun) -> AgentSourceBasis:
        origin = await self._session.scalar(select(DirectorTurn).where(
            DirectorTurn.id == run.origin_turn_id,
            DirectorTurn.project_id == run.project_id,
            DirectorTurn.workspace_id == run.workspace_id,
            DirectorTurn.actor_id == run.actor_id,
            DirectorTurn.thread_id == run.source_thread_id,
            DirectorTurn.turn_kind == "agent",
        ))
        if origin is None:
            return read_source_basis(None)
        raw = origin.response_summary.get("source_basis")
        kinds: tuple[SourceKind, ...] = ("research", "vision")
        protected = [kind for kind in kinds if isinstance(origin.intent_snapshot.get(kind), dict)]
        if (
            "source_basis" not in origin.response_summary and not protected
            and origin.transport_status in {"created", "not_required"}
            and origin.response_summary.get("model_calls") in (None, 0)
        ):
            return AgentSourceBasis()
        basis = read_source_basis(raw)
        if any(direct_source_basis(origin, kind).origins[0] not in basis.origins
               for kind in protected):
            return read_source_basis(None)
        return basis

    async def _film_candidate_sources(
        self, run: DirectorMasterRun, current: DirectorMasterRunPlan | None,
        supplied: AgentSourceBasis,
    ) -> AgentSourceBasis:
        pending = await latest_pending_film_plan(self._session, run)
        prior = [plan for plan in (current, pending) if plan is not None]
        if not prior:
            # Rejection does not make earlier protected provenance disappear.
            historical = (await self._session.execute(
                _film_plan_scope(run).order_by(DirectorMasterRunPlan.revision.desc()).limit(1)
            )).scalar_one_or_none()
            if historical is not None:
                prior.append(historical)
        if any(
            plan.master_run_id != run.id or plan.project_id != run.project_id
            or plan.created_by_actor_id != run.actor_id or not self._film_plan_intact(plan)
            for plan in prior
        ):
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "原成片方案已变化，请重新读取。")
        return merge_source_bases(
            supplied, *(read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS)) for plan in prior),
        )

    async def require_revisable_film_plan(self, plan: DirectorMasterRunPlan) -> None:
        if is_retired_film_plan(plan):
            raise retired_film_plan()
        if plan.schema_version != COMPLETE_FILM_SCHEMA or not await self._plan_confirmed(plan):
            raise _state_conflict("MASTER_RUN_STATE_CONFLICT", "当前目标没有已确认的成片计划")
        self.validate_plan_data(plan.plan_data, plan.schema_version)

    async def _complete_film_candidate(
        self, run: DirectorMasterRun, film: CompleteFilmPlanInput, *,
        turn_id: UUID | None = None,
        max_provider_calls: int | None = None,
        source_basis: AgentSourceBasis,
        revision_diff: FilmRevisionDiff | None = None,
        max_total_provider_calls: int | None = None,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if run.actor_id != self._actor.id:
            raise ConflictError("仅当前目标的所有者可以提交制作计划")
        inputs = await read_complete_film_inputs(
            self._session, project_id=run.project_id, project_version=self._project.version,
            lock=True,
        )
        current = await self.current_plan(run)
        if run.current_plan_id is not None and current is None:
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "当前成片方案已无法核对。")
        carried: FilmReceipts = {}
        dispositions: dict[str, str] = {}
        generation_facts: dict[str, object] = {}
        story_before: dict[str, object] | None = None
        story_updates: list[FilmStoryUpdatePreview] = []
        delivered = await self._delivered_origin(run)
        retained_deliveries = retained_film_deliveries(current.plan_data) if current else {}
        delivered_media: dict[int, dict[str, DeliveredMediaBinding]] = {}
        original_plan = None
        original_film = None
        if delivered is not None:
            original_run, original_plan = await self._original_film_plan(
                delivered.base, thread_id=run.source_thread_id,
            )
            if delivered.run_revision != original_run.revision:
                raise delivered_film_stale()
            original_film, delivered_media, first_frames = await self.delivered_revision_content(
                delivered, original_plan,
            )
            if first_frames != delivered.first_frames:
                raise delivered_film_stale()
        if current is None:
            if run.status not in {"planning", "paused"}:
                raise _state_conflict("MASTER_RUN_STATE_CONFLICT", "目标已离开规划状态")
            if delivered is not None and original_film is not None:
                previous = original_film
                if [item.episode_number for item in film.episodes] != [
                    item.episode_number for item in previous.episodes
                ]:
                    raise ValidationAppError("交付后改稿必须保留原作品分集。")
                adopted_story = delivered.story
                current_story = await self._current_film_story_inputs(film, adopted_story)
                if film.story_updates or film.story_additions:
                    story_before = {
                        "document": film_story_document(adopted_story), "episodes": current_story,
                        "drafts": {str(item.episode_number): item.story_markdown
                                   for item in previous.episodes},
                    }
                    story_updates = await require_film_story_updates(
                        self._session, project_id=run.project_id, film=film,
                        story_before=story_before,
                    )
                    await require_film_story_additions(
                        self._session, project_id=run.project_id, film=film,
                        story_before=story_before,
                    )
                    film = await freeze_film_story_draft(
                        self._session, project_id=run.project_id, film=film, previous=previous,
                        story_before=story_before,
                    )
                committed = {STORY_FLOW_KEY: {"apply_story": adopted_story}}
                for episode in delivered.episodes:
                    edit = await self._session.scalar(select(EditSession).where(
                        EditSession.id == episode.edit_session_id,
                        EditSession.project_id == run.project_id,
                        EditSession.episode_id == episode.episode_id,
                    ).with_for_update(read=True).execution_options(populate_existing=True))
                    if edit is None:
                        raise delivered_film_stale()
                    committed[film_episode_key(episode.episode_number)] = {"save_edit": {
                        "episode_id": str(episode.episode_id), "edit_session_id": str(edit.id),
                        "timeline_version": edit.version,
                        "timeline_hash": timeline_hash(edit.timeline),
                    }}
                carried, generation_facts = self._carry_film_receipts(
                    film, previous, committed, {}, current_story=current_story,
                    story_updates=story_updates,
                )
                retained_deliveries = {item.episode_number: item for item in delivered.episodes}
                max_provider_calls = 0 if max_provider_calls is None else max_provider_calls
        else:
            if run.status != "paused":
                raise _state_conflict("MASTER_RUN_STATE_CONFLICT", "请从当前已暂停的成片计划修改")
            await self.require_revisable_film_plan(current)
            previous = CompleteFilmPlanInput.model_validate(current.plan_data["complete_film"])
            retained = cast(FilmReceipts, current.plan_data["carried_receipts"])
            committed = {key: dict(receipts) for key, receipts in retained.items()}
            for instance in await self._flows().list_for_run(run.id):
                if instance.plan_id == current.id:
                    committed.setdefault(instance.flow_key, {}).update(
                        await self._flows().complete_film_receipts(instance.id),
                    )
                if instance.status not in FLOW_TERMINAL_STATUSES:
                    dispositions[str(instance.id)] = "supersede"
            committed_story: dict[str, object] | None = (
                committed.get(STORY_FLOW_KEY, {}).get("apply_story")
            )
            pending_story = current.plan_data.get("story_before")
            if committed_story is None and isinstance(pending_story, dict):
                drafts = cast(dict[str, str], pending_story["drafts"])
                previous = previous.model_copy(update={"episodes": [
                    episode.model_copy(update={
                        "story_markdown": drafts[str(episode.episode_number)],
                    })
                    for episode in previous.episodes
                ]})
                committed_story = pending_story
                committed[STORY_FLOW_KEY] = {"apply_story": pending_story}
            current_story = await self._current_film_story_inputs(film, committed_story)
            if film.story_updates or film.story_additions:
                if committed_story is None:
                    raise ValidationAppError("修改正式正文需要原计划已完成真实剧本采用。")
                story_before = {
                    "document": film_story_document(committed_story),
                    "episodes": current_story,
                    "drafts": {str(item.episode_number): item.story_markdown
                               for item in previous.episodes},
                }
                story_updates = await require_film_story_updates(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                await require_film_story_additions(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                film = await freeze_film_story_draft(
                    self._session, project_id=run.project_id, film=film, previous=previous,
                    story_before=story_before,
                )
            carried, generation_facts = self._carry_film_receipts(
                film, previous, committed,
                cast(dict[str, object], current.plan_data["generation_facts"]),
                inputs_changed=bool(
                    complete_film_input_changes(inputs, current.plan_data["input_versions"]),
                ),
                current_story=current_story,
                story_updates=story_updates,
            )
        sources = await self._film_candidate_sources(run, current, source_basis)
        media_proofs: dict[int, DeliveredRenderMedia] = {}
        if original_plan is not None and original_film is not None:
            sources = merge_source_bases(
                sources, read_source_basis(original_plan.plan_data.get(PLAN_SOURCE_BASIS)),
            )
            updates = {item.episode_number for item in story_updates}
            added_episodes = {item.parent.episode_id for item in film.story_additions}
            if added_episodes:
                # The delivered evidence is required before any addition is read.
                assert delivered is not None
                updates.update(
                    item.episode_number for item in delivered.episodes
                    if item.episode_id in added_episodes
                )
            original_by_number = {item.episode_number: item for item in original_film.episodes}
            retained_deliveries = {
                item.episode_number: retained_deliveries[item.episode_number]
                for item in film.episodes
                if item.episode_number in retained_deliveries
                and item == original_by_number[item.episode_number]
                and item.episode_number not in updates
            }
            if len(retained_deliveries) == len(film.episodes):
                raise ValidationAppError("请先声明实际要修改的分集内容或剪辑。")
            assert delivered is not None
            originals = {item.episode_number: item for item in delivered.episodes}
            for entry in film.episodes:
                number = entry.episode_number
                keys = {clip.source.generation_key for clip in entry.clips
                        if isinstance(clip.source, DeliveredMediaSource)}
                if not keys or number in retained_deliveries:
                    continue
                possible = delivered_media.get(number, {})
                if keys - possible.keys():
                    raise delivered_film_stale()
                proof = DeliveredRenderMedia(
                    original=originals[number],
                    bindings={key: possible[key] for key in sorted(keys)},
                )
                await require_film_production(self._film_production).require_delivered_media(
                    project_id=run.project_id, actor_id=run.actor_id, media=proof,
                )
                media_proofs[number] = proof

        if (film.story_updates or film.story_additions) and story_before is None:
            raise ValidationAppError("只有已有正式剧本的方案可以修改或新增正式故事内容。")
        if story_before is None and STORY_FLOW_KEY not in carried and (
            story := await existing_story_receipt(
                self._session, project_id=run.project_id, film=film,
            )
        ):
            carried[STORY_FLOW_KEY] = {"apply_story": story}
        if story_before is None and STORY_FLOW_KEY not in carried:
            await require_empty_story(self._session, self._project.id)

        new_calls = sum(
            "generate_media" not in carried.get(key, {}) for key in _film_generation_keys(film)
        )
        if max_provider_calls is not None and new_calls > max_provider_calls:
            raise ValidationAppError(
                "计划中的新增生成超过已声明的次数上限。",
                details={"code": "FLOW_PRODUCTION_LIMIT", "required": new_calls},
            )
        reserved = await reserved_production_calls(
            self._session, project_id=run.project_id, run_id=run.id,
        )
        total_calls = reserved + new_calls
        if max_total_provider_calls is not None and total_calls > max_total_provider_calls:
            raise ValidationAppError(
                "本次修订超出原方案或本次声明的累计生成次数，请核对新增操作。",
                details={"code": "FLOW_PRODUCTION_LIMIT", "required": total_calls},
            )
        timelines, generation_facts = await self._freeze_film_scope(
            run, film, carried, generation_facts, sources=sources, story_before=story_before,
            delivered_media={number: proof.bindings for number, proof in media_proofs.items()},
            retained_deliveries=retained_deliveries,
            delivered=delivered,
        )
        render_sources = await self._freeze_film_render_sources(run, film, carried, sources)
        flows, dependencies = complete_film_workflows(
            self._project.id, film, retained_episodes=frozenset(retained_deliveries),
        )
        data: dict[str, object] = {
            "goal": film.title,
            "flows": flows,
            "dependencies": dependencies,
            "completion": COMPLETE_FILM_COMPLETION,
            "input_versions": inputs,
            "limits": {**DELIVERY_LIMITS, "max_provider_calls": total_calls},
            "provider_reservations": reserved,
            "new_provider_calls": new_calls,
            "decision_basis": {
                "expected_run_revision": run.revision,
                "expected_control_epoch": run.control_epoch,
                "current_plan_id": str(current.id) if current else None,
                "current_plan_revision": current.revision if current else None,
            },
            "complete_film": film.model_dump(mode="json"),
            "timelines": timelines,
            "carried_receipts": carried,
            "generation_facts": generation_facts,
            PLAN_SOURCE_BASIS: sources.model_dump(mode="json"),
        }
        if revision_diff is not None:
            calls = revision_diff.provider_calls.model_copy(
                update={"after_total": total_calls, "after_new": new_calls},
            )
            verified = {item.before.entity_id: item for item in story_updates}
            updated_episodes = {item.episode_number for item in story_updates}
            affected = {**revision_diff.affected_generation_keys, **{
                str(episode.episode_number): [
                    command.key for command in episode.generations
                    if "generate_media" not in carried.get(
                        film_media_key(episode.episode_number, command.key), {},
                    )
                ]
                for episode in film.episodes if episode.episode_number in updated_episodes
            }}
            data["film_revision"] = revision_diff.model_copy(
                update={"provider_calls": calls, "changes": [
                    describe_formal_revision(change, verified[change.story_entity_id])
                    if change.story_entity_id is not None else change
                    for change in revision_diff.changes
                ], "affected_generation_keys": affected},
            ).model_dump(mode="json")
        if render_sources:
            data[RENDER_PLAN_CONTEXT_SOURCES] = render_sources
        if delivered is not None:
            data[DELIVERED_FILM_INPUT] = delivered.model_dump(mode="json")
            data[RETAINED_FILM_DELIVERIES] = [
                item.model_dump(mode="json") for item in retained_deliveries.values()
            ]
            data[DELIVERED_RENDER_MEDIA] = {
                str(number): proof.model_dump(mode="json") for number, proof in media_proofs.items()
            }
        if story_before is not None:
            data["story_before"] = story_before
            data["story_update_previews"] = [
                change.model_dump(mode="json") for change in story_updates
            ]
        if current is not None:
            data.update(
                supersedes_plan_id=str(current.id), change_reason=film.title,
                flow_dispositions=dispositions,
            )
        return await self._propose_delivery_plan(
            run, data, turn_id=turn_id, schema_version=COMPLETE_FILM_SCHEMA,
        )

    async def _current_film_story_inputs(
        self, film: CompleteFilmPlanInput, adopted: dict[str, object] | None,
    ) -> dict[str, dict[str, object]]:
        if adopted is None:
            return {}
        frozen = cast(dict[str, dict[str, object]], adopted["episodes"])
        current = {}
        for episode in film.episodes:
            number = str(episode.episode_number)
            original = frozen.get(number)
            if original is None:
                continue
            observed = await read_story_receipt(
                self._session, project_id=self._project.id,
                episode_id=UUID(str(original["episode_id"])),
                script_id=UUID(str(original["script_document_id"])),
            )
            expected = original
            if observed["shot_versions"] != original["shot_versions"]:
                # A fresh candidate may bind Shots the Owner already changed via the normal
                # versioned Save. It still captures today's exact digest for confirmation.
                expected = {key: value for key, value in original.items()
                            if key != "episode_semantic_hash"}
            if not film_story_receipt_matches(expected, observed, ignore_shot_versions=True):
                raise _state_conflict(
                    "COMPLETE_FILM_PLAN_STALE", "原剧本、分集或镜头结构已变化，请重新核对",
                )
            current[number] = {**original, **observed}
        return current

    @staticmethod
    def _carry_film_receipts(
        film: CompleteFilmPlanInput, previous: CompleteFilmPlanInput, committed: FilmReceipts,
        original_facts: dict[str, object], *, inputs_changed: bool = False,
        current_story: dict[str, dict[str, object]] | None = None,
        story_updates: list[FilmStoryUpdatePreview] | None = None,
    ) -> tuple[FilmReceipts, dict[str, object]]:
        carried: FilmReceipts = {}
        facts: dict[str, object] = {}
        story = committed.get(STORY_FLOW_KEY, {}).get("apply_story")
        prior_story = cast(dict[str, dict[str, object]], story["episodes"]) if story else {}
        prior_episodes = {episode.episode_number: episode for episode in previous.episodes}
        selected_story: dict[str, dict[str, object]] = {}
        for episode in film.episodes:
            number = episode.episode_number
            updates = [change for change in story_updates or () if change.episode_number == number]
            added = any(str(item.parent.episode_id) == str(
                (prior_story.get(str(number)) or {}).get("episode_id"),
            ) for item in film.story_additions)
            prior = prior_episodes.get(number)
            changed_shots = set()
            slots: dict[str, str] = {}
            if story is not None:
                source = prior_story.get(str(number))
                if source is None or (
                    not updates and not added
                    and source["episode_draft_hash"]
                    != sha256(episode.story_markdown.encode()).hexdigest()
                ):
                    raise ValidationAppError("已采用的分集剧本必须保留原内容，才能调整后续制作。")
                adoptions = (
                    receipt for item in prior.generations
                    if (receipt := committed.get(film_media_key(number, item.key), {}).get(
                        "adopt_media",
                    ))
                ) if prior is not None else ()
                expected = story_with_adopted_versions(source, adoptions)
                latest = (current_story or {}).get(str(number), expected)
                expected_versions = cast(dict[str, int], expected["shot_versions"])
                latest_versions = cast(dict[str, int], latest["shot_versions"])
                changed_shots = {
                    shot for shot, version in latest_versions.items()
                    if expected_versions[shot] != version
                }
                slots = cast(dict[str, str], latest["shot_slots"])
                selected_story[str(number)] = latest

            old_commands = {command.key: command for command in prior.generations} if prior else {}
            story_shots = {str(change.before.shot_id): change for change in updates
                           if change.before.shot_id is not None}
            first_frame_keys = {
                command.first_frame.generation_key for command in episode.generations
                if isinstance(command, CompleteFilmDraftGeneration) and command.first_frame
                and command.first_frame.source == "approved_plan_formal_keyframe"
            }
            broadly_changed = any(change.before.kind != "shot" for change in updates)
            changed_generations = set()
            for command in old_commands.values():
                shot_id = (slots.get(command.draft_shot.slot)
                           if isinstance(command, CompleteFilmDraftGeneration)
                           else str(command.shot_id))
                if broadly_changed or shot_id in changed_shots:
                    changed_generations.add(command.key)
                elif shot_id is not None and (update := story_shots.get(shot_id)) is not None:
                    retained_frame = (
                        not inputs_changed and command.key in first_frame_keys
                        and command.execution.stage == "image_keyframe"
                        and "adopt_media" in committed.get(film_media_key(number, command.key), {})
                        and isinstance(update.before_text, ShotStoryText)
                        and isinstance(update.after, ShotStoryText)
                        and update.before_text.visual_description == update.after.visual_description
                        and update.before_text.image_prompt == update.after.image_prompt
                    )
                    if not retained_frame:
                        changed_generations.add(command.key)

            episode_key = film_episode_key(number)
            old_edit = committed.get(episode_key, {})
            if saved := old_edit.get("save_edit"):
                carried[episode_key] = {"save_edit": saved}
                if (
                    not inputs_changed and not changed_shots and not updates and not added and prior
                    and prior.clips == episode.clips and prior.generations == episode.generations
                ):
                    carried[episode_key].update({
                        key: old_edit[key] for key in ("queue_export", "deliver") if key in old_edit
                    })
            if inputs_changed or broadly_changed or changed_generations:
                unfinished = [
                    old for old in old_commands.values()
                    if (inputs_changed or old.key in changed_generations)
                    and "generate_media" in committed.get(film_media_key(number, old.key), {})
                    and "adopt_media" not in committed[film_media_key(number, old.key)]
                ]
                if any(
                    old.model_dump(exclude=_GENERATION_CONFIRMATION_FIELDS)
                    == candidate.model_dump(exclude=_GENERATION_CONFIRMATION_FIELDS)
                    for old in unfinished for candidate in episode.generations
                ):
                    raise _state_conflict(
                        "COMPLETE_FILM_INPUT_CHANGED",
                        "创作依据已变化，需先复核原生成结果或调整生成要求，再确认新方案",
                    )
            reusable = {
                command.key for command in episode.generations
                if (old := old_commands.get(command.key)) is not None
                and command.key not in changed_generations
                and old.model_dump(exclude={"after"}) == command.model_dump(exclude={"after"})
                and "generate_media" in committed.get(film_media_key(number, command.key), {})
            }
            for command in episode.generations:
                key = film_media_key(number, command.key)
                if (
                    isinstance(command, CompleteFilmDraftGeneration) and command.first_frame
                    and command.first_frame.source == "approved_plan_formal_keyframe"
                    and command.first_frame.generation_key not in reusable
                ):
                    reusable.discard(command.key)
                if command.key in reusable:
                    carried[key] = committed[key]
                    facts[key] = original_facts[key]
        if story is not None and not story_updates and not film.story_additions:
            carried[STORY_FLOW_KEY] = {"apply_story": {**story, "episodes": selected_story}}
        return carried, facts

    async def _freeze_film_scope(
        self, run: DirectorMasterRun, film: CompleteFilmPlanInput, carried: FilmReceipts,
        retained_facts: dict[str, object], *, sources: AgentSourceBasis,
        story_before: dict[str, object] | None = None,
        delivered_media: dict[int, dict[str, DeliveredMediaBinding]] | None = None,
        retained_deliveries: dict[int, DeliveredEpisodeEvidence] | None = None,
        delivered: DeliveredFilmEvidence | None = None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        numbers = {episode.episode_number for episode in film.episodes}
        if self._project.work_type == "serial_comic":
            declared_count = self._project.planned_episode_count
            if declared_count is not None and max(numbers) > declared_count:
                raise ValidationAppError("成片计划中的集号超出作品范围。")
            combined = parse_serial_draft(film.combined_story)
            if [script.episode_number for script in combined] != [
                episode.episode_number for episode in film.episodes
            ]:
                raise ValidationAppError("连续剧方案须在每集草稿中明确标注集号。")
        elif self._project.work_type not in {"animation_promo", "single_comic"}:
            raise ValidationAppError("请确认作品类型后提交成片计划。")
        elif numbers != {1}:
            raise ValidationAppError("该作品类型只包含第一集。")
        story = story_before or carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        story_episodes = cast(dict[str, dict[str, object]], story["episodes"]) if story else {}
        timelines: dict[str, object] = {}
        gen_facts: dict[str, object] = {}
        new_generations: dict[str, CompleteFilmGenerationFacts] = {}
        for episode in film.episodes:
            number = episode.episode_number
            script = parse_script_markdown(episode.story_markdown)
            if script.episode_number != number or not script.scenes or any(
                not scene.shots for scene in script.scenes
            ):
                raise ValidationAppError("每集草稿须注明对应集号，并包含场景和镜头。")
            if len({scene.scene_number for scene in script.scenes}) != len(script.scenes) or any(
                len({shot.shot_number for shot in scene.shots}) != len(scene.shots)
                for scene in script.scenes
            ):
                raise ValidationAppError("计划中的场景号或镜头号重复。")
            observed = story_episodes.get(str(number), {})
            if story is not None and not observed:
                raise _state_conflict("COMPLETE_FILM_PLAN_STALE", "计划中有未绑定的正式分集。")
            await self._check_film_episode(
                observed, carried.get(film_episode_key(number), {}).get("save_edit"),
            )
            if retained := (retained_deliveries or {}).get(number):
                saved = await require_film_production(self._film_production).original_delivery(
                    project_id=run.project_id, evidence=retained, require_current_use=True,
                )
                timelines[str(number)] = saved.timeline
                continue
            timelines[str(number)] = await freeze_timeline(
                self._session, project_id=self._project.id, actor=self._actor, film=episode,
                production=self._film_production,
                delivered_media=(delivered_media or {}).get(number),
            )
            slots = cast(dict[str, str], observed.get("shot_slots", {}))
            edited_shots = {str(change.before.shot_id) for change in film.story_updates
                            if change.before.shot_id is not None}
            identities = {}
            for generation in episode.generations:
                identity = (
                    slots.get(generation.draft_shot.slot, generation.draft_shot.slot)
                    if isinstance(generation, CompleteFilmDraftGeneration)
                    else str(generation.shot_id)
                )
                stage_key = (identity, generation.execution.stage)
                is_edited = identity in edited_shots
                if is_edited and not isinstance(generation, CompleteFilmDraftGeneration):
                    raise ValidationAppError("改稿后生成须绑定逻辑镜头及实际采用的版本。")
                if stage_key in identities:
                    raise ValidationAppError("本集同一镜头阶段不能重复指定生成任务。")
                identities[stage_key] = generation
                key = film_media_key(number, generation.key)
                prior = carried.get(key, {})
                if "generate_media" in prior:
                    if adopted := prior.get("adopt_media"):
                        production = require_film_production(self._film_production)
                        if is_edited and generation.execution.stage == "image_keyframe":
                            await production.require_retained_first_frame(
                                project_id=run.project_id, run_id=run.id, shot_id=UUID(identity),
                                actor_id=run.actor_id,
                                receipt=adopted,
                            )
                        else:
                            await production.require_selection(
                                cast(dict[str, object], adopted["technical_selection"]),
                            )
                    gen_facts[key] = retained_facts[key]
                else:
                    if isinstance(generation, CompleteFilmDraftGeneration) and (
                        first_frame := delivered_first_frame(
                            delivered, episode_number=number, generation=generation,
                        )
                    ) is not None:
                        if identity not in cast(list[str], observed.get("shot_ids", [])):
                            raise delivered_film_stale()
                        production = require_film_production(self._film_production)
                        await production.require_delivered_first_frame(
                            project_id=run.project_id,
                            actor_id=run.actor_id,
                            shot_id=UUID(identity),
                            binding=first_frame,
                            model_binding_id=generation.execution.requested_binding_id,
                        )
                    if identity in cast(list[str], observed.get("shot_ids", [])):
                        await require_open_film_generation_slot(
                            self._session, project_id=run.project_id, run_id=run.id,
                            episode_number=number, generation_key=generation.key,
                            shot_id=UUID(identity), stage=generation.execution.stage,
                            production=self._run_production,
                        )
                    new_generations[key] = await freeze_generation(
                        self._session, actor=self._actor, project=self._project, film=episode,
                        generation=generation, story_receipt=observed,
                        story_updates=tuple(film.story_updates),
                        story_additions=tuple(film.story_additions),
                        production=self._film_production,
                    )
            for (identity, stage), command in identities.items():
                frame = identities.get((identity, "image_keyframe"))
                if stage != "video" or frame is None:
                    continue
                if (
                    not isinstance(command, CompleteFilmDraftGeneration)
                    or command.first_frame is None
                    or command.first_frame.source != "approved_plan_formal_keyframe"
                    or command.first_frame.generation_key != frame.key
                ):
                    raise ValidationAppError("同镜头的两阶段生成须绑定到明确的首帧来源。")
        # Freeze the actual media destinations before acquiring the source declaration locks.
        if new_generations and (sources.library_refs or sources.asset_reads):
            raise ValidationAppError(
                "无法核对知识库派生内容的媒体生成许可。",
                details={"code": "MEDIA_CONTEXT_SOURCE_UNAVAILABLE"},
            )
        if new_generations and sources.origins:
            for facts in new_generations.values():
                egress = facts.egress
                if (
                    egress.blockers or not egress.source_eligibility.allowed
                    or egress.destination_revision_id is None
                    or egress.actual_processing_location == "unknown"
                    or facts.connection_revision_id is None
                ):
                    raise ValidationAppError(
                        "无法核对派生内容的媒体处理目的地和许可。",
                        details={"code": "MEDIA_CONTEXT_DESTINATION_UNAVAILABLE"},
                    )
            grants = await freeze_media_context_sources(
                self._session, basis=sources, project=self._project,
                actor_id=self._actor.id, thread_id=run.source_thread_id,
            )
            if not grants:
                raise ValidationAppError(
                    "无法核对派生内容的媒体来源和许可。",
                    details={"code": "MEDIA_CONTEXT_SOURCE_UNAVAILABLE"},
                )
            new_generations = {
                key: generation.model_copy(update={MEDIA_PLAN_CONTEXT_SOURCES: grants})
                for key, generation in new_generations.items()
            }
        gen_facts.update({
            key: generation.model_dump(mode="json") for key, generation in new_generations.items()
        })
        return timelines, gen_facts

    async def _freeze_film_render_sources(
        self, run: DirectorMasterRun, film: CompleteFilmPlanInput, carried: FilmReceipts,
        sources: AgentSourceBasis,
    ) -> list[dict[str, object]]:
        if not sources.origins or all(
            "deliver" in carried.get(film_episode_key(episode.episode_number), {})
            for episode in film.episodes
        ):
            return []
        grants = await freeze_media_context_sources(
            self._session, basis=sources, project=self._project, actor_id=self._actor.id,
            thread_id=run.source_thread_id, purpose="render",
        )
        if not grants:
            raise ValidationAppError(
                "无法核对本地成片使用的派生内容和导出许可。",
                details={"code": "RENDER_CONTEXT_SOURCE_UNAVAILABLE"},
            )
        return [grant.model_dump(mode="json") for grant in grants]

    async def _check_film_episode(
        self, story: dict[str, object], edit: dict[str, object] | None,
    ) -> None:
        if not story:
            return
        actual = await read_story_receipt(
            self._session, project_id=self._project.id,
            episode_id=UUID(str(story["episode_id"])),
            script_id=UUID(str(story["script_document_id"])),
        )
        if not film_story_receipt_matches(story, actual):
            raise _state_conflict("COMPLETE_FILM_PLAN_STALE", "方案所依据的剧本已变化，请重新预览")
        rows = list(await self._session.scalars(select(EditSession).where(
            EditSession.project_id == self._project.id,
            EditSession.episode_id == UUID(str(story["episode_id"])),
        ).with_for_update(read=True)))
        matches = edit is not None and any(
            str(row.id) == edit["edit_session_id"] and row.version == edit["timeline_version"]
            and timeline_hash(row.timeline) == edit["timeline_hash"] for row in rows
        )
        if (edit is not None and not matches) or (edit is None and rows):
            raise _state_conflict(
                "COMPLETE_FILM_PLAN_STALE", "作品剪辑已变更，请保留已有版本",
            )

    async def _propose_delivery_plan(
        self, run: DirectorMasterRun, data: dict[str, object], *, turn_id: UUID | None = None,
        schema_version: str = PLAN_SCHEMA_VERSION,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if schema_version == COMPLETE_FILM_SCHEMA:
            pending = await latest_pending_film_plan(self._session, run)
            if (pending is not None
                    and pending.plan_hash == plan_hash(pending.schema_version, pending.plan_data)
                    and {
                        key: value for key, value in pending.plan_data.items()
                        if key != _PREVIOUS_FILM_CANDIDATE
                    } == data):
                decision = await self._session.get(DirectorProposalItem, pending.decision_ref)
                assert decision is not None
                return pending, decision.proposal_id
            previous = await self._session.scalar(
                _film_plan_scope(run).order_by(DirectorMasterRunPlan.revision.desc()).limit(1)
            )
            if previous is not None:
                data = {**data, _PREVIOUS_FILM_CANDIDATE: str(previous.id)}
        proposal = DirectorProposal(
            project_id=run.project_id,
            thread_id=run.source_thread_id,
            scope_type="project",
            scope_entity_id=run.project_id,
            created_by=self._actor.id,
        )
        self._session.add(proposal)
        await self._session.flush()
        plan = await self.append_plan(
            run_id=run.id,
            proposal_id=proposal.id,
            plan_data=data,
            created_by_turn_id=turn_id,
            schema_version=schema_version,
        )
        item = await self._session.get(DirectorProposalItem, plan.decision_ref)
        assert item is not None
        if item.proposal_id != proposal.id:
            await self._session.delete(proposal)
        elif schema_version == COMPLETE_FILM_SCHEMA:
            await self._stale_prior_film_candidates(run, plan)
        return plan, item.proposal_id

    async def _stale_prior_film_candidates(
        self, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    ) -> None:
        rows = await self._session.execute(select(DirectorProposalItem, DirectorProposal).join(
            DirectorMasterRunPlan, DirectorMasterRunPlan.decision_ref == DirectorProposalItem.id,
        ).join(DirectorProposal, DirectorProposal.id == DirectorProposalItem.proposal_id).where(
            DirectorMasterRunPlan.project_id == run.project_id,
            DirectorMasterRunPlan.master_run_id == run.id,
            DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
            DirectorMasterRunPlan.revision < plan.revision,
            DirectorProposalItem.project_id == run.project_id,
            DirectorProposalItem.command == PLAN_COMMAND,
            DirectorProposalItem.status == "pending",
        ).with_for_update(of=(DirectorProposalItem, DirectorProposal)))
        decided_at = datetime.now(UTC)
        for item, proposal in rows:
            item.status, item.decided_at = "stale", decided_at
            proposal.status, proposal.decided_at = "stale", decided_at

    @staticmethod
    def validate_plan_data(
        plan_data: dict[str, object], schema_version: str = PLAN_SCHEMA_VERSION,
    ) -> None:
        if is_retired_film_plan_data(schema_version, plan_data):
            raise retired_film_plan()
        keys = set(plan_data)
        required = PLAN_TOP_LEVEL_KEYS
        optional = PLAN_OPTIONAL_KEYS
        if schema_version == COMPLETE_FILM_SCHEMA:
            required |= {
                "complete_film", "timelines", "carried_receipts", "generation_facts",
                "provider_reservations", "new_provider_calls",
            }
            optional |= {
                _PREVIOUS_FILM_CANDIDATE, "film_revision", PLAN_SOURCE_BASIS,
                RENDER_PLAN_CONTEXT_SOURCES,
                "story_before", "story_update_previews",
                DELIVERED_FILM_INPUT, RETAINED_FILM_DELIVERIES, DELIVERED_RENDER_MEDIA,
            }
        if required - keys or keys - required - optional:
            raise ValidationAppError(
                "计划字段不完整或包含未知字段",
                details={"code": "MASTER_RUN_PLAN_SHAPE"},
            )
        basis = plan_data.get("decision_basis")
        if not isinstance(basis, dict):
            raise ValidationAppError("计划缺少 decision_basis")
        basis_keys = {
            "expected_run_revision", "expected_control_epoch",
            "current_plan_id", "current_plan_revision",
        }
        if (
            set(basis) != basis_keys
            or type(basis.get("expected_run_revision")) is not int
            or type(basis.get("expected_control_epoch")) is not int
            or (basis.get("current_plan_revision") is not None
                and type(basis["current_plan_revision"]) is not int)
        ):
            raise ValidationAppError(
                "decision_basis 字段不正确", details={"code": "MASTER_RUN_PLAN_BASIS"},
            )
        if (basis["current_plan_id"] is None) != (basis["current_plan_revision"] is None):
            raise ValidationAppError(
                "current_plan_id 与 current_plan_revision 必须同时为空或同时存在",
                details={"code": "MASTER_RUN_PLAN_BASIS"},
            )
        try:
            COMPLETION_RULES.validate_python(plan_data.get("completion"))
        except ValidationError as exc:
            raise ValidationAppError(
                "完成条件必须是已注册的目标声明",
                details={"code": "MASTER_RUN_COMPLETION_SHAPE"},
            ) from exc
        # Validate the flow list early so a bad plan never reaches Apply.
        specs = validate_plan_flows(plan_data.get("flows"), allow_empty=True)
        if schema_version == COMPLETE_FILM_SCHEMA:
            try:
                film = CompleteFilmPlanInput.model_validate(plan_data["complete_film"])
                generation_facts = cast(dict[str, object], plan_data["generation_facts"])
                keys = set(_film_generation_keys(film))
                if generation_facts.keys() != keys:
                    raise ValidationAppError("成片计划缺少冻结的生成槽范围。")
                for generation in generation_facts.values():
                    CompleteFilmGenerationFacts.model_validate(generation)
                if "film_revision" in plan_data:
                    FilmRevisionDiff.model_validate(plan_data["film_revision"])
                original = delivered_film_input(plan_data)
                retained = retained_film_deliveries(plan_data)
                originals = (
                    {item.episode_number: item for item in original.episodes} if original else {}
                )
                if (
                    set(retained) - {item.episode_number for item in film.episodes}
                    or any(originals.get(number) != item for number, item in retained.items())
                    or (original is None and DELIVERED_RENDER_MEDIA in plan_data)
                ):
                    raise ValidationAppError("保留的分集交付不属于原作。")
                for episode in film.episodes:
                    number = episode.episode_number
                    proof = delivered_render_media(plan_data, number)
                    referenced = {clip.source.generation_key for clip in episode.clips
                                  if isinstance(clip.source, DeliveredMediaSource)}
                    if (
                        (number not in retained and
                         referenced != (set(proof.bindings) if proof else set()))
                        or (proof is not None and originals.get(number) != proof.original)
                        or (number in retained and (episode.generations or proof is not None))
                    ):
                        raise ValidationAppError("原作素材缺少确切、完整的交付依据。")
                if film.story_updates or film.story_additions:
                    previews = cast(list[object], plan_data.get("story_update_previews"))
                    if (
                        not isinstance(plan_data.get("story_before"), dict)
                        or not isinstance(previews, list)
                        or len(previews) != len(film.story_updates)
                    ):
                        raise ValidationAppError("正式改稿缺少冻结原文和真实目标依据。")
                    for item in previews:
                        FilmStoryUpdatePreview.model_validate(item)
                elif "story_before" in plan_data or "story_update_previews" in plan_data:
                    raise ValidationAppError("没有正式改稿时不能声明原稿更新授权。")
                read_source_basis(plan_data.get(PLAN_SOURCE_BASIS))
            except ValidationError as exc:
                raise ValidationAppError("成片计划的生成与剪辑范围不完整") from exc
            if not specs:
                raise ValidationAppError("成片计划必须包含登记的工作流。")
            expected_flows, expected_edges = complete_film_workflows(
                specs[0].scope_entity_id, film, retained_episodes=frozenset(retained),
            )
            reserved = plan_data["provider_reservations"]
            new_calls = plan_data["new_provider_calls"]
            carried = cast(FilmReceipts, plan_data["carried_receipts"])
            if (
                plan_data["flows"] != expected_flows
                or plan_data["dependencies"] != expected_edges
                or plan_data["completion"] != COMPLETE_FILM_COMPLETION
                or type(reserved) is not int or reserved < 0
                or type(new_calls) is not int
                or new_calls != sum("generate_media" not in carried.get(key, {}) for key in keys)
                or plan_data["limits"] != {
                    **DELIVERY_LIMITS, "max_provider_calls": reserved + new_calls,
                }
            ):
                raise ValidationAppError("成片计划须绑定登记的步骤、完成规则和制作次数")

    async def _basis_matches(self, run: DirectorMasterRun, basis: dict[str, object]) -> bool:
        current = await self.current_plan(run)
        return (
            basis["expected_run_revision"] == run.revision
            and basis["expected_control_epoch"] == run.control_epoch
            and (str(current.id) if current else None) == (
                str(basis["current_plan_id"]) if basis["current_plan_id"] else None
            )
            and (current.revision if current else None) == basis["current_plan_revision"]
        )

    async def append_plan(
        self,
        *,
        run_id: UUID,
        proposal_id: UUID,
        plan_data: dict[str, object],
        created_by_turn_id: UUID | None = None,
        schema_version: str = PLAN_SCHEMA_VERSION,
    ) -> DirectorMasterRunPlan:
        """Append an immutable plan candidate; the run's business revision is untouched."""
        self.validate_plan_data(plan_data, schema_version)
        run = await self._locked(run_id)
        if run.status in TERMINAL_STATUSES:
            raise _state_conflict("MASTER_RUN_TERMINAL", "持续目标已结束，不能再提交计划")
        basis = plan_data["decision_basis"]
        assert isinstance(basis, dict)
        if not await self._basis_matches(run, basis):
            raise _state_conflict(
                "MASTER_RUN_PLAN_STALE",
                "计划依据已过期，请基于当前目标状态重新生成",
                run_revision=run.revision,
                control_epoch=run.control_epoch,
            )
        proposal = await self._session.scalar(
            select(DirectorProposal).where(
                DirectorProposal.id == proposal_id,
                DirectorProposal.project_id == self._project.id,
                DirectorProposal.thread_id == run.source_thread_id,
            ).with_for_update().execution_options(populate_existing=True)
        )
        if proposal is None:
            raise ValidationAppError(
                "计划提案不属于当前目标的项目对话",
                details={"code": "MASTER_RUN_PLAN_DECISION"},
            )
        digest = plan_hash(schema_version, plan_data)
        existing = await self._session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.master_run_id == run.id,
                DirectorMasterRunPlan.plan_hash == digest,
            )
        )
        occupied = await self._session.scalar(
            select(DirectorProposalItem.id).where(
                DirectorProposalItem.proposal_id == proposal.id,
            ).limit(1)
        )
        if existing is not None and (occupied is None or existing.decision_ref == occupied):
            return existing
        if occupied is not None or proposal.status != "pending":
            raise ValidationAppError(
                "新计划需要独立的待确认提案", details={"code": "MASTER_RUN_PLAN_DECISION"},
            )
        next_revision = int(
            await self._session.scalar(
                select(func.coalesce(func.max(DirectorMasterRunPlan.revision), 0)).where(
                    DirectorMasterRunPlan.master_run_id == run.id
                )
            )
            or 0
        ) + 1
        plan_id = uuid4()
        item = DirectorProposalItem(
            id=uuid4(), proposal_id=proposal.id, project_id=run.project_id, command=PLAN_COMMAND,
            status="pending", payload=PlanConfirmation(
                master_run_id=run.id, plan_id=plan_id, plan_hash=digest,
                expected_run_revision=run.revision, expected_control_epoch=run.control_epoch,
            ).model_dump(mode="json"),
        )
        plan = DirectorMasterRunPlan(
            id=plan_id,
            project_id=self._project.id,
            master_run_id=run.id,
            revision=next_revision,
            schema_version=schema_version,
            plan_hash=digest,
            plan_data=plan_data,
            decision_ref=item.id,
            created_by_turn_id=created_by_turn_id,
            created_by_actor_id=self._actor.id,
        )
        self._session.add_all([item, plan])
        await self._session.flush()
        if created_by_turn_id is not None:
            turn = await self._session.scalar(
                select(DirectorTurn).where(
                    DirectorTurn.id == created_by_turn_id,
                    DirectorTurn.project_id == self._project.id,
                )
            )
            if turn is not None and turn.master_run_id == run.id:
                turn.plan_revision = plan.revision
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunPlanProposed(
                run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
                decision_ref=item.id,
            ),
        )
        return plan

    async def apply_plan(
        self, *, run_id: UUID, plan_id: UUID, expected_revision: int,
        expected_control_epoch: int, decision_ref: UUID, expected_plan_hash: str,
        continue_after_apply: bool = False,
    ) -> DirectorMasterRunPlan:
        """Persist the accepted plan: current pointer, epoch and revision advance."""
        run = await self._locked(run_id)
        if run.status in TERMINAL_STATUSES:
            raise _state_conflict("MASTER_RUN_TERMINAL", "持续目标已结束，不能确认计划")
        if run.revision != expected_revision:
            raise _state_conflict(
                "MASTER_RUN_VERSION_CONFLICT", "目标已变化，请刷新后重新确认",
                current_revision=run.revision,
            )
        if run.control_epoch != expected_control_epoch:
            raise _state_conflict(
                "MASTER_RUN_EPOCH_CONFLICT", "目标控制状态已变化，请重新生成计划",
                current_epoch=run.control_epoch,
            )
        plan = await self._session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.id == plan_id,
                DirectorMasterRunPlan.master_run_id == run.id,
                DirectorMasterRunPlan.project_id == self._project.id,
            )
        )
        if plan is None:
            raise NotFoundError("master run plan not found")
        if (
            plan.decision_ref != decision_ref or plan.plan_hash != expected_plan_hash
            or plan_hash(plan.schema_version, plan.plan_data) != expected_plan_hash
        ):
            raise _state_conflict("MASTER_RUN_PLAN_DECISION", "点选的确认项与计划内容不一致")
        if is_retired_film_plan(plan):
            raise retired_film_plan()
        current = await self.current_plan(run)
        if continue_after_apply and (
            plan.schema_version != COMPLETE_FILM_SCHEMA or current is None
            or run.status != "paused" or run.desired_state != "pause"
            or plan.plan_data.get("supersedes_plan_id") != str(current.id)
        ):
            raise _state_conflict(
                "MASTER_RUN_STATE_CONFLICT", "仅可在替换已暂停的成片计划时同时继续制作。",
            )
        if current is not None and plan.revision < current.revision:
            raise _state_conflict(
                "MASTER_RUN_PLAN_SUPERSEDED", "不能把目标退回到更早的计划快照",
                current_plan_revision=current.revision,
            )
        basis = plan.plan_data.get("decision_basis")
        if not isinstance(basis, dict) or not await self._basis_matches(run, basis):
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "计划的原始确认依据已变化，请重新预览")
        if plan.schema_version == COMPLETE_FILM_SCHEMA:
            pending = await latest_pending_film_plan(self._session, run)
            if pending is None or pending.id != plan.id:
                raise _state_conflict(
                    "MASTER_RUN_PLAN_STALE", "此方案已失效，请核对最新待确认方案。",
                )
            await require_complete_film_inputs(
                self._session, project_id=run.project_id, project_version=self._project.version,
                expected=plan.plan_data["input_versions"],
            )
            film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
            reserved = await reserved_production_calls(
                self._session, project_id=run.project_id, run_id=run.id,
            )
            if reserved != plan.plan_data["provider_reservations"]:
                raise _state_conflict("MASTER_RUN_PLAN_STALE", "作品或生产占用已变化，请重新预览")
            carried = cast(FilmReceipts, plan.plan_data["carried_receipts"])
            story_before = plan.plan_data.get("story_before")
            if isinstance(story_before, dict):
                updates = await require_film_story_updates(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                await require_film_story_additions(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                if [item.model_dump(mode="json") for item in updates] != plan.plan_data.get(
                    "story_update_previews",
                ):
                    raise _state_conflict(
                        "COMPLETE_FILM_PLAN_STALE", "被修改的原文已变化，请重新预览。",
                    )
            elif STORY_FLOW_KEY not in carried:
                await require_empty_story(self._session, self._project.id)
            frozen_facts = cast(dict[str, object], plan.plan_data["generation_facts"])
            sources = read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
            original = delivered_film_input(plan.plan_data)
            media: dict[int, dict[str, DeliveredMediaBinding]] = {}
            if original is not None:
                if await self._delivered_origin(run) != original:
                    raise delivered_film_stale()
                origin_run, _ = await self._original_film_plan(
                    original.base, thread_id=run.source_thread_id,
                )
                if origin_run.revision != original.run_revision:
                    raise delivered_film_stale()
                production = require_film_production(self._film_production)
                for item in original.episodes:
                    await production.original_delivery(
                        project_id=run.project_id, evidence=item,
                    )
                for episode in film.episodes:
                    if proof := delivered_render_media(plan.plan_data, episode.episode_number):
                        await production.require_delivered_media(
                            project_id=run.project_id, actor_id=run.actor_id, media=proof,
                        )
                        media[episode.episode_number] = proof.bindings
            timelines, facts = await self._freeze_film_scope(
                run, film, carried, frozen_facts, sources=sources,
                story_before=story_before if isinstance(story_before, dict) else None,
                delivered_media=media,
                retained_deliveries=retained_film_deliveries(plan.plan_data),
                delivered=original,
            )
            render_sources = await self._freeze_film_render_sources(run, film, carried, sources)
            if (
                timelines != plan.plan_data["timelines"] or facts != frozen_facts
                or render_sources != plan.plan_data.get(RENDER_PLAN_CONTEXT_SOURCES, [])
            ):
                raise _state_conflict(
                    "COMPLETE_FILM_PLAN_STALE", "素材、模型或外发许可已变化，请重新预览",
                )
        # A command rejection is returned per item. Roll back all changes made by
        # this item even when validation of a later flow fails after a flush.
        async with self._session.begin_nested():
            await self._activate_plan(run, plan, continue_after_apply=continue_after_apply)
        return plan

    async def _activate_plan(
        self, run: DirectorMasterRun, plan: DirectorMasterRunPlan, *, continue_after_apply: bool,
    ) -> None:
        run.current_plan_id = plan.id
        if plan.plan_data.get("supersedes_plan_id") is not None:
            run.goal = str(plan.plan_data["goal"])
        run.control_epoch += 1
        run.revision += 1
        if continue_after_apply:
            self._require_edge(run, "waiting")
            run.desired_state = "run"
        if run.status == "planning" or continue_after_apply:
            run.status = "waiting"
            run.wait_reason = "production_pending"
        run.updated_at = datetime.now(UTC)
        await self._session.flush()
        # Flow dispositions must cover every prior non-terminal instance before
        # the new plan may create its own frozen instances. Retained flows keep
        # their original plan identity and are not duplicated.
        flows = self._flows()
        dispositions = await flows.apply_dispositions(
            run=run,
            plan=plan,
            dispositions=normalize_dispositions(plan.plan_data.get("flow_dispositions")),
        )
        retained = dispositions.get("retained_flow_keys")
        await flows.create_from_plan(
            run=run,
            plan=plan,
            created_by_turn_id=plan.created_by_turn_id,
            skip_flow_keys=set(retained) if isinstance(retained, list) else (),
        )
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunPlanApplied(
                run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
                applied_run_revision=run.revision, control_epoch=run.control_epoch,
            ),
        )

    # ----- control ---------------------------------------------------------
    async def _receipt(
        self, run_id: UUID, operation: str, expected_revision: int,
    ) -> DirectorMasterRunControlReceipt | None:
        return cast(
            DirectorMasterRunControlReceipt | None,
            await self._session.scalar(
                select(DirectorMasterRunControlReceipt).where(
                    DirectorMasterRunControlReceipt.master_run_id == run_id,
                    DirectorMasterRunControlReceipt.expected_revision == expected_revision,
                    DirectorMasterRunControlReceipt.operation == operation,
                )
            ),
        )

    async def control(
        self,
        *,
        run_id: UUID,
        operation: str,
        expected_revision: int,
        reason: str = "",
    ) -> dict[str, object]:
        if operation not in CONTROL_OPERATIONS:
            raise ValidationAppError("不支持的控制操作")
        if expected_revision < 1 or len(reason) > 1000:
            raise ValidationAppError("控制请求参数不正确")
        digest = _request_hash(operation, expected_revision, reason)
        run = await self._locked(run_id)
        replay = await self._receipt(run.id, operation, expected_revision)
        if replay is not None:
            if replay.request_hash != digest:
                raise _state_conflict(
                    "MASTER_RUN_RECEIPT_CONFLICT",
                    "同一版本与操作已经受理了不同的控制请求",
                    operation=operation,
                )
            return dict(replay.result_data)
        if run.revision != expected_revision:
            raise _state_conflict(
                "MASTER_RUN_VERSION_CONFLICT",
                "目标已变化，请刷新后重新确认",
                current_revision=run.revision,
            )
        result = await self._apply_control(
            run,
            operation=operation,
            reason=reason,
        )
        run.revision += 1
        run.updated_at = datetime.now(UTC)
        receipt = DirectorMasterRunControlReceipt(
            project_id=self._project.id,
            master_run_id=run.id,
            actor_id=self._actor.id,
            operation=operation,
            expected_revision=expected_revision,
            request_hash=digest,
            result_revision=run.revision,
            result_data=result,
        )
        self._session.add(receipt)
        await self._session.flush()
        await append_master_run_notice(
            self._session,
            project_id=self._project.id,
            actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id,
                revision=run.revision,
                status=run.status,
                desired_state=run.desired_state,
                control_epoch=run.control_epoch,
            ),
        )
        if operation == "resume":
            from app.director.fixed_file_flows import reconcile_file_run

            await reconcile_file_run(self._session, flows=self._flows(), run=run)
        return dict(result)

    async def _apply_control(
        self,
        run: DirectorMasterRun,
        *,
        operation: str,
        reason: str,
    ) -> dict[str, object]:
        production_stop = None
        if operation == "pause":
            self._require_edge(run, "paused")
            run.status = "paused"
            run.desired_state = "pause"
            run.control_epoch += 1
            run.wait_reason = "user_decision"
        elif operation == "resume":
            if is_retired_film_plan(await self.current_plan(run)):
                raise retired_film_plan()
            target = "waiting" if run.current_plan_id is not None else "planning"
            self._require_edge(run, target)
            run.status = target
            run.desired_state = "run"
            run.control_epoch += 1
            run.wait_reason = "production_pending" if target == "waiting" else None
        elif operation == "cancel":
            self._require_edge(run, "stopping")
            run.status = "stopping"
            run.desired_state = "cancel"
            run.control_epoch += 1
            # Unfinished flows and steps are cancelled; successes stay readable.
            await self._flows().cancel_run(run, reason="cancelled")
            production_stop = await run_production_stop(
                self._session, run, production=self._run_production, request=True,
            )
            run.status = "cancelled"
            run.finished_at = datetime.now(UTC)
            run.wait_reason = None
        return {
            "master_run_id": str(run.id),
            "operation": operation,
            "expected_revision": run.revision,
            "result_revision": run.revision + 1,
            "status": run.status,
            "desired_state": run.desired_state,
            "control_epoch": run.control_epoch,
            "unresolved_external_count": (
                production_stop["unresolved_external_count"] if production_stop else None
            ),
            "production_stop": production_stop,
            "reason": reason or None,
        }

    async def _plan_confirmed(self, plan: DirectorMasterRunPlan, *, lock: bool = True) -> bool:
        query = select(DirectorProposalItem).where(
            DirectorProposalItem.id == plan.decision_ref,
            DirectorProposalItem.project_id == self._project.id,
        ).execution_options(populate_existing=True)
        decision = await self._session.scalar(query.with_for_update(read=True) if lock else query)
        return bool(
            decision
            and decision.status == "accepted"
            and decision.command == PLAN_COMMAND
            and decision.payload.get("plan_id") == str(plan.id)
            and decision.payload.get("master_run_id") == str(plan.master_run_id)
            and decision.payload.get("plan_hash") == plan.plan_hash
            and plan_hash(plan.schema_version, plan.plan_data) == plan.plan_hash
        )

    async def confirmed_complete_film(self, run: DirectorMasterRun) -> DirectorMasterRunPlan | None:
        plan = await self.current_plan(run)
        if (
            plan is not None and plan.schema_version == COMPLETE_FILM_SCHEMA
            and await self._plan_confirmed(plan)
        ):
            return plan
        return None

    async def _film_input_staleness(
        self, plan: DirectorMasterRunPlan, film: CompleteFilmPlanInput,
        recorded: dict[tuple[str, str], FilmStepRecord],
    ) -> tuple[list[CompleteFilmInputChange], set[int]]:
        stale_reasons = complete_film_input_changes(
            await read_complete_film_inputs(
                self._session, project_id=plan.project_id, project_version=self._project.version,
            ),
            plan.plan_data["input_versions"],
        )
        carried = cast(FilmReceipts, plan.plan_data["carried_receipts"])
        story_row = recorded.get((STORY_FLOW_KEY, "apply_story"))
        story = carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        if story_row and story_row[1].status == "succeeded" and story_row[2] is not None:
            story = story_row[2].receipt_ref
        elif story is None and isinstance(before := plan.plan_data.get("story_before"), dict):
            story = before
        stale_episodes: set[int] = set()
        if story is not None:
            episode_receipts = cast(dict[str, dict[str, object]], story["episodes"])
            for episode in film.episodes:
                number = episode.episode_number
                adoptions = []
                for command in episode.generations:
                    key = film_media_key(number, command.key)
                    row = recorded.get((key, "adopt_media"))
                    receipt = carried.get(key, {}).get("adopt_media")
                    if row and row[1].status == "succeeded" and row[2] is not None:
                        receipt = row[2].receipt_ref
                    if receipt:
                        adoptions.append(receipt)
                expected = story_with_adopted_versions(episode_receipts[str(number)], adoptions)
                if not await complete_film_story_matches(
                    self._session, project_id=plan.project_id, expected=expected, lock=False,
                ):
                    stale_episodes.add(number)
        else:
            try:
                await require_empty_story(self._session, plan.project_id)
            except ConflictError:
                return [*stale_reasons, "story_changed"], set()
        return stale_reasons, stale_episodes

    async def complete_film_preview(
        self, plan: DirectorMasterRunPlan,
    ) -> CompleteFilmPreview | None:
        if plan.schema_version != COMPLETE_FILM_SCHEMA:
            return None
        film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
        rows = await self._flows().complete_film_steps(plan)
        recorded = {(instance.flow_key, step.step_key): (instance, step, attempt)
                    for instance, step, attempt in rows}
        stale_reasons, stale_episodes = await self._film_input_staleness(plan, film, recorded)
        definitions = {item.definition_key: item for item in complete_film_definitions()}
        specs = validate_plan_flows(plan.plan_data["flows"])
        generation_facts = cast(dict[str, object], plan.plan_data["generation_facts"])
        steps: dict[str, list[CompleteFilmStepPreview]] = {}
        for spec in specs:
            steps[spec.flow_key] = []
            for action in definitions[spec.definition_key].steps:
                row = recorded.get((spec.flow_key, action.step_key))
                instance, step, attempt = row if row else (None, None, None)
                receipt = attempt.receipt_ref if attempt else None
                waiting_review = receipt.get("review_target") if receipt else None
                wait_reason = step.wait_reason if step else None
                number = cast(int | None, spec.input.get("episode_number"))
                input_stale = bool(stale_reasons) or number in stale_episodes
                facts = generation_facts.get(spec.flow_key)
                if (step and step.status == "pending" and action.step_key == "generate_media"
                        and number is not None and isinstance(facts, dict)
                        and isinstance(reference := facts.get("reference_scope"), dict)):
                    predecessor = film_media_key(number, str(reference["generation_key"]))
                    source = recorded.get((predecessor, "adopt_media"))
                    if source is None or source[1].status != "succeeded":
                        wait_reason = "COMPLETE_FILM_FIRST_FRAME_NOT_READY"
                if input_stale and (step is None or step.status in {
                    "pending", "ready", "waiting_user", "blocked",
                }) and wait_reason != "unknown_submission":
                    wait_reason = "input_stale"
                steps[spec.flow_key].append(CompleteFilmStepPreview(
                    key=cast(FilmStepKey, action.step_key), flow_key=spec.flow_key,
                    instance_id=instance.id if instance else None,
                    episode_number=number,
                    generation_key=cast(str | None, spec.input.get("generation_key")),
                    status=step.status if step else "proposed",
                    wait_reason=wait_reason,
                    retryable=bool(
                        not input_stale and step and step.status == "waiting_user" and receipt
                        and receipt.get("retryable") is True
                    ),
                    receipt=receipt,
                    review_target=(
                        CompleteFilmReviewTarget.model_validate(waiting_review)
                        if step and step.status == "waiting_user"
                        and isinstance(waiting_review, dict) else None
                    ),
                ))

        timelines = cast(dict[str, dict[str, object]], plan.plan_data["timelines"])
        carried = cast(FilmReceipts, plan.plan_data["carried_receipts"])
        story = carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        if story is None and isinstance(before := plan.plan_data.get("story_before"), dict):
            story = before
        story_episodes = cast(dict[str, dict[str, object]], story["episodes"]) if story else {}
        story_updates = [FilmStoryUpdatePreview.model_validate(change) for change in cast(
            list[object], plan.plan_data.get("story_update_previews", []),
        )]
        retained = retained_film_deliveries(plan.plan_data)
        limits = cast(dict[str, int], plan.plan_data["limits"])
        episodes = []
        for episode in film.episodes:
            number = episode.episode_number
            episode_key = film_episode_key(number)
            timeline = timelines[str(number)]
            source_facts = [
                CompleteFilmSourceFact.model_validate({
                    "clip_id": clip["id"],
                    "display_name": "原作正式素材",
                    "media_kind": "video" if snapshot.get("kind") == "shot_formal" else None,
                    **snapshot,
                })
                for clip in cast(list[dict[str, object]], timeline["clips"])
                if isinstance(snapshot := clip.get("selection_snapshot"), dict)
            ]
            frame = None
            first = next(
                (source for source in source_facts if source.clip_id == "film-clip-1"), None,
            )
            if first is not None and first.width and first.height:
                width = max(2, first.width // 2 * 2)
                height = max(2, first.height // 2 * 2)
                divisor = gcd(width, height)
                frame = CompleteFilmRenderFrame(
                    width=width, height=height,
                    aspect_ratio=f"{width // divisor}:{height // divisor}",
                )
            edit = carried.get(episode_key, {})
            updates = [change for change in story_updates if change.episode_number == number]
            story_episode_id = (story_episodes.get(str(number)) or {}).get("episode_id")
            additions = [
                item for item in film.story_additions
                if str(item.parent.episode_id) == str(story_episode_id)
            ]
            story_action: Literal["create", "retain", "update"] = (
                "update" if updates or additions else "retain" if str(number) in story_episodes
                else "create"
            )
            episodes.append(CompleteFilmEpisodePreview(
                **episode.model_dump(),
                outputs=("mp4", "srt") if episode.expects_subtitles else ("mp4",),
                render_frame=frame, source_facts=source_facts,
                generation_facts={
                    command.key: CompleteFilmGenerationPreview.model_validate(
                        generation_facts[film_media_key(number, command.key)],
                    ) for command in episode.generations
                },
                steps=[
                    *(step for command in episode.generations
                      for step in steps[film_media_key(number, command.key)]),
                    *steps.get(episode_key, []),
                ],
                changes=CompleteFilmChanges(
                    story=story_action,
                    editing=("retain" if number in retained or "queue_export" in edit else
                             "replace" if "save_edit" in edit else "create"),
                    prior_story=story_episodes.get(str(number)), prior_edit=edit.get("save_edit"),
                ),
                story_updates=updates,
                retained_delivery=retained.get(number),
                story_additions=additions,
            ))
        if stale_episodes:
            stale_reasons.append("story_changed")
        return CompleteFilmPreview(
            title=film.title, episodes=episodes, story_step=steps[STORY_FLOW_KEY][0],
            max_provider_calls=limits["max_provider_calls"],
            new_provider_calls=cast(int, plan.plan_data["new_provider_calls"]),
            input_stale_reasons=stale_reasons,
        )

    async def retry_complete_film_step(
        self, *, run_id: UUID, expected_revision: int, instance_id: UUID, step_key: str,
    ) -> DirectorMasterRun:
        run = await self._locked(run_id)
        plan = await self.confirmed_complete_film(run)
        if (
            run.actor_id != self._actor.id or run.revision != expected_revision
            or run.desired_state != "run" or run.status not in {"waiting", "running"}
            or plan is None
        ):
            raise _state_conflict("MASTER_RUN_STATE_CONFLICT", "目标状态已变化，请刷新后重试")
        await require_complete_film_inputs(
            self._session, project_id=run.project_id, project_version=self._project.version,
            expected=plan.plan_data["input_versions"],
        )
        preview = await self.complete_film_preview(plan)
        if preview and any(
            step.instance_id == instance_id and step.key == step_key
            and step.wait_reason == "input_stale"
            for step in [preview.story_step, *(
                step for episode in preview.episodes for step in episode.steps
            )]
        ):
            raise _state_conflict("COMPLETE_FILM_INPUT_CHANGED", "创作依据已变化，请核对方案")
        await self._flows().retry_complete_film(run=run, instance_id=instance_id, step_key=step_key)
        run.revision += 1
        run.wait_reason = "production_pending"
        run.updated_at = datetime.now(UTC)
        await append_master_run_notice(
            self._session, project_id=run.project_id, actor_id=run.actor_id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return run

    @staticmethod
    def _require_edge(run: DirectorMasterRun, target: str) -> None:
        if target not in ALLOWED_EDGES.get(run.status, frozenset()):
            raise _state_conflict(
                "MASTER_RUN_STATE_CONFLICT",
                "当前状态不允许该操作",
                status=run.status,
                operation_target=target,
            )

    async def archive(
        self, *, run_id: UUID, expected_revision: int, archived: bool,
    ) -> DirectorMasterRun:
        run = await self._locked(run_id)
        if run.revision != expected_revision:
            raise _state_conflict(
                "MASTER_RUN_VERSION_CONFLICT", "目标已变化，请刷新后重新确认",
                current_revision=run.revision,
            )
        if archived:
            if run.status not in TERMINAL_STATUSES:
                raise _state_conflict(
                    "MASTER_RUN_STATE_CONFLICT", "只有已结束的持续目标可以归档",
                    status=run.status,
                )
            if run.archived_at is None:
                run.archived_at = datetime.now(UTC)
                run.revision += 1
        elif run.archived_at is not None:
            run.archived_at = None
            run.revision += 1
        run.updated_at = datetime.now(UTC)
        await self._session.flush()
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return run

    async def last_verification(self, run: DirectorMasterRun) -> dict[str, object] | None:
        current = run.delivery_verification
        if current is not None:
            if (
                current.get("plan_id") == str(run.current_plan_id)
                and current.get("control_epoch") == run.control_epoch
            ):
                return current
            return None
        data = await self._session.scalar(select(DirectorMasterRunControlReceipt.result_data).where(
            DirectorMasterRunControlReceipt.master_run_id == run.id,
            DirectorMasterRunControlReceipt.project_id == self._project.id,
            DirectorMasterRunControlReceipt.operation == "verify",
        ).order_by(DirectorMasterRunControlReceipt.result_revision.desc()).limit(1))
        result = data.get("verification") if isinstance(data, dict) else None
        if isinstance(result, dict) and result.get("plan_id") == str(run.current_plan_id):
            return {**result, "source": "historical"}
        return None

    async def activity(
        self, run: DirectorMasterRun, *, plan: DirectorMasterRunPlan | None = None,
        unresolved_external_count: int | None = None,
        film_preview: CompleteFilmPreview | None = None,
    ) -> tuple[str, str | None]:
        if (run.desired_state != "run" or run.status not in {"waiting", "running"}
                or run.current_plan_id is None):
            return run.status, run.wait_reason
        plan = plan or await self.current_plan(run)
        if plan is None:
            return run.status, run.wait_reason
        flows = self._flows()
        if unresolved_external_count is None:
            unresolved_external_count = (await flows.progress(run.id))["unresolved_external_count"]
        stale_flow_keys: set[str] = set()
        if plan.schema_version == COMPLETE_FILM_SCHEMA:
            if film_preview is None:
                film_preview = await self.complete_film_preview(plan)
            if film_preview:
                stale_flow_keys = {
                    step.flow_key
                    for step in [film_preview.story_step, *(
                        step for episode in film_preview.episodes for step in episode.steps
                    )]
                    if step.wait_reason == "input_stale"
                }
        return await flows.run_activity(
            run=run, plan=plan, unresolved_external_count=unresolved_external_count,
            stale_flow_keys=stale_flow_keys,
        )

    async def summary(
        self, run: DirectorMasterRun, *, plan: DirectorMasterRunPlan | None = None,
        film_preview: CompleteFilmPreview | None = None,
    ) -> dict[str, Any]:
        """Counters come from original Flow/Step/Attempt facts, never a cache."""
        progress = await self._flows().progress(run.id)
        status, wait_reason = await self.activity(
            run, plan=plan, unresolved_external_count=progress["unresolved_external_count"],
            film_preview=film_preview,
        )
        production_stop = (
            await run_production_stop(self._session, run, production=self._run_production)
            if run.desired_state == "cancel" else None
        )
        return {
            "status": status,
            "wait_reason": wait_reason,
            "progress": {
                "required_steps": progress["required_steps"],
                "completed_steps": progress["completed_steps"],
                "waiting_user": progress["waiting_user"],
                "waiting_execution": progress["waiting_execution"],
                "blocked_steps": progress["blocked_steps"],
            },
            "unresolved_external_count": (
                production_stop["unresolved_external_count"]
                if production_stop is not None else progress["unresolved_external_count"]
            ),
            "production_stop": production_stop,
            "read_blockers": [],
        }


__all__ = [
    "ALLOWED_EDGES",
    "CONTROL_OPERATIONS",
    "MasterRunService",
    "PLAN_COMMAND",
    "PLAN_SCHEMA_VERSION",
    "plan_hash",
]
