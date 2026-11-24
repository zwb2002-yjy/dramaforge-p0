"""MasterRun use cases: origin binding, immutable plans, control receipts.

The service owns only goal/plan/control facts. Execution evidence stays in the
existing Turn, BusinessFlow, NodeRun and ProviderOperation records; nothing here
creates a second runtime or a second task state machine.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode
from app.contracts.delivery_verification import (
    COMPLETION_RULES,
    BoundDeliveryOutput,
    CompletionGoal,
    DeliveryPackage,
    DeliveryPlanRef,
    DeliverySlotVerifier,
    DeliveryVerifier,
    EpisodeArrangementSlot,
    EpisodeDeliveryGoal,
    EpisodeExportSlot,
    FlowCompletionGoal,
    ProjectDeliveryGoal,
    SeriesSlot,
    WorkEditVerifier,
    WorkProductionVerifier,
    WorkReferenceReader,
)
from app.contracts.domain_events import (
    MasterRunChanged,
    MasterRunPlanApplied,
    MasterRunPlanProposed,
)
from app.director.agent_proposals import AssetGoalInput, StoryGoalInput
from app.director.business_flow_models import FLOW_TERMINAL_STATUSES
from app.director.business_flows import (
    BusinessFlowDefinitionRegistry,
    BusinessFlowService,
    content_hash,
    normalize_dispositions,
    series_flow,
    slot_definition,
    validate_plan_flows,
)
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunControlReceipt,
    DirectorMasterRunPlan,
)
from app.director.master_run_notices import append_master_run_notice
from app.director.promo_review import PromoCultureReviewRead, review_promo_version
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.director.work_delivery_flows import (
    WORK_DELIVERY_KEYS,
    read_story_scope,
    reconcile_promo_culture,
    reconcile_work_delivery,
    story_delivery_targets,
    story_reference_basis,
    story_scope_hash,
    work_delivery_flow,
)
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

PLAN_COMMAND = "director.master_run_plan_apply"
PLAN_SCHEMA_VERSION = "master_plan_v1"
PLAN_TOP_LEVEL_KEYS = frozenset(
    {"goal", "flows", "dependencies", "completion", "input_versions", "limits", "decision_basis"}
)
PLAN_OPTIONAL_KEYS = frozenset({"supersedes_plan_id", "change_reason", "flow_dispositions"})

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})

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


class MasterRunService:
    """Caller owns the transaction; every method re-checks project ownership first."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        flow_registry: BusinessFlowDefinitionRegistry | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flow_registry = flow_registry

    def _flows(self) -> BusinessFlowService:
        return BusinessFlowService(
            self._session,
            actor=self._actor,
            project=self._project,
            registry=self._flow_registry,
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
        if status is not None:
            query = query.where(DirectorMasterRun.status == status)
        if not include_archived:
            query = query.where(DirectorMasterRun.archived_at.is_(None))
        return list(
            await self._session.scalars(
                query.order_by(DirectorMasterRun.updated_at.desc(), DirectorMasterRun.id)
                .limit(limit)
                .offset(offset)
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
    @staticmethod
    def _delivery_plan_scope(plan: DirectorMasterRunPlan | None) -> ProjectDeliveryGoal | None:
        if (
            plan is None or plan.schema_version != PLAN_SCHEMA_VERSION
            or not valid_delivery_limits(plan.plan_data.get("limits"))
        ):
            return None
        try:
            goals = COMPLETION_RULES.validate_python(plan.plan_data.get("completion"))
        except ValidationError:
            return None
        if len(goals) != 1 or not isinstance(goals[0], ProjectDeliveryGoal):
            return None
        return goals[0]

    def replaceable_delivery_scope(
        self, plan: DirectorMasterRunPlan | None,
    ) -> ProjectDeliveryGoal | None:
        scope = self._delivery_plan_scope(plan)
        if scope is None:
            return None
        return scope if scope.work_type == self._project.work_type else None

    async def propose_delivery_check(
        self,
        turn: DirectorTurn,
        *,
        story_arrangement: bool = False,
        creative: StoryGoalInput | AssetGoalInput | None = None,
        max_model_calls: int = 0,
        max_tool_calls: int = 0,
        max_provider_calls: int = 0,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        """Freeze a supported project goal for explicit Apply."""
        if turn.master_run_id is None or turn.thread_id is None or turn.scope_type != "project":
            raise ValidationAppError("当前对话未绑定项目级持续目标")
        run = await self._locked(turn.master_run_id)
        if (
            run.actor_id != self._actor.id
            or run.source_thread_id != turn.thread_id
            or run.origin_turn_id != turn.id
            or run.current_plan_id is not None
            or run.status != "planning"
            or run.desired_state != "run"
        ):
            raise ConflictError("只有当前目标的首次规划轮次可以提出初始交付计划")
        if creative is None:
            completion, flows = await self._delivery_scope(story_arrangement=story_arrangement)
            input_versions = dict(turn.input_versions)
        else:
            from app.director.creative_goal_flows import creative_goal_flow

            flows = [
                await creative_goal_flow(
                    self._session, project=self._project, actor=self._actor, turn=turn,
                    request=creative,
                )
            ]
            completion = {"rule_id": "business_flow_completed_v1"}
            input_versions = {}
        data: dict[str, object] = {
            "goal": run.goal,
            "flows": flows,
            "dependencies": [],
            "completion": [completion],
            "input_versions": input_versions,
            "limits": {
                "max_model_calls": max_model_calls,
                "max_tool_calls": max_tool_calls,
                "max_provider_calls": max_provider_calls,
            },
            "decision_basis": {
                "expected_run_revision": run.revision,
                "expected_control_epoch": run.control_epoch,
                "current_plan_id": None,
                "current_plan_revision": None,
            },
        }
        return await self._propose_delivery_plan(run, data, turn_id=turn.id)

    async def propose_delivery_replacement(
        self, *, run_id: UUID, expected_revision: int, current_plan_id: UUID, goal: str,
        change_reason: str, scope: Literal["keep", "current_delivery"],
    ) -> DirectorMasterRunPlan:
        """Freeze an explicit change to a paused delivery goal in its project conversation."""
        run = await self._locked(run_id)
        if run.revision != expected_revision or run.current_plan_id != current_plan_id:
            raise _state_conflict(
                "MASTER_RUN_PLAN_STALE", "原计划或目标状态已变化，请刷新后重新调整",
            )
        if run.status != "paused" or run.actor_id != self._actor.id:
            raise _state_conflict("MASTER_RUN_STATE_CONFLICT", "请暂停当前目标后再拟新计划")
        current = await self.current_plan(run)
        original_scope = self.replaceable_delivery_scope(current)
        if current is None or original_scope is None or not await self._plan_confirmed(current):
            raise ValidationAppError(
                "当前计划不支持使用交付范围重新规划",
                details={"code": "MASTER_RUN_REPLACEMENT_UNSUPPORTED"},
            )
        goal = goal.strip()
        if not goal:
            raise ValidationAppError("请输入调整后的目标")
        if scope == "current_delivery":
            current_scope, updated_flows = await self._delivery_scope(
                story_arrangement=isinstance(original_scope.output_slot, EpisodeArrangementSlot),
            )
            completion: object = [current_scope]
            plan_flows: object = updated_flows
        else:
            completion = current.plan_data["completion"]
            plan_flows = current.plan_data["flows"]
        try:
            goals = COMPLETION_RULES.validate_python(completion)
        except ValidationError as exc:
            raise ValidationAppError(
                "当前作品的交付范围尚未齐备",
                details={"code": "MASTER_RUN_COMPLETION_SHAPE"},
            ) from exc
        target_scope = goals[0]
        assert isinstance(target_scope, ProjectDeliveryGoal)
        input_versions = {f"project:{self._project.id}": self._project.version}
        episodes = {
            target.episode_id: target.episode_number
            for target in target_scope.targets if target.episode_id is not None
        }
        if episodes:
            rows = (await self._session.execute(
                select(Episode.id, Episode.episode_number, Episode.version)
                .where(Episode.project_id == self._project.id, Episode.id.in_(episodes))
                .with_for_update(read=True)
            )).all()
            if len(rows) != len(episodes) or any(
                episodes[episode_id] not in (None, number) for episode_id, number, _ in rows
            ):
                raise _state_conflict(
                    "MASTER_RUN_PLAN_STALE", "原分集范围已变化，请按当前作品的交付范围重新拟计划",
                )
            input_versions.update({
                f"episode:{episode_id}": version for episode_id, _, version in rows
            })

        specs = {
            spec.flow_key: spec for spec in validate_plan_flows(plan_flows, allow_empty=True)
        }
        dispositions: dict[str, str] = {}
        for instance in await self._flows().list_for_run(run.id):
            if instance.status in FLOW_TERMINAL_STATUSES:
                continue
            spec = specs.get(instance.flow_key)
            if spec is None:
                disposition = "cancel"
            elif (
                instance.definition_key not in {"episode_arrangement", "episode_delivery"}
                and instance.definition_key == spec.definition_key
                and instance.definition_version == spec.definition_version
                and instance.scope_type == spec.scope_type
                and instance.scope_entity_id == spec.scope_entity_id
                and instance.input_hash == content_hash(spec.input)
            ):
                disposition = "retain"
            else:
                disposition = "supersede"
            dispositions[str(instance.id)] = disposition
        data: dict[str, object] = {
            "goal": goal,
            "flows": plan_flows,
            "dependencies": current.plan_data["dependencies"],
            "completion": completion,
            "input_versions": input_versions,
            "limits": current.plan_data["limits"],
            "decision_basis": {
                "expected_run_revision": run.revision,
                "expected_control_epoch": run.control_epoch,
                "current_plan_id": str(current.id),
                "current_plan_revision": current.revision,
            },
            "supersedes_plan_id": str(current.id),
            "change_reason": change_reason.strip(),
            "flow_dispositions": dispositions,
        }
        plan, _ = await self._propose_delivery_plan(run, data)
        return plan

    async def _delivery_scope(
        self, *, story_arrangement: bool,
    ) -> tuple[dict[str, object], list[dict[str, object]]]:
        work_type = self._project.work_type
        flows: list[dict[str, object]] = []
        future_count: int | None = None
        slot: SeriesSlot = (
            EpisodeArrangementSlot(
                flow_key="episode_arrangement", step_key="apply_episodes", field="episode_ids"
            )
            if story_arrangement
            else EpisodeExportSlot(
                flow_key="episode_delivery", step_key="collect_exports", field="episode_exports"
            )
        )
        if story_arrangement and (
            work_type != "serial_comic" or not self._project.planned_episode_count
        ):
            raise ValidationAppError("请先确定连续剧计划集数，再按剧本采纳结果核验")

        if work_type == "animation_promo":
            targets: list[dict[str, object]] = [{"episode_id": None}]
        else:
            episodes = list(
                await self._session.scalars(
                    select(Episode)
                    .where(
                        Episode.project_id == self._project.id,
                    )
                    .order_by(Episode.episode_number)
                    .with_for_update(read=True)
                )
            )
            if (
                work_type == "serial_comic"
                and self._project.planned_episode_count is not None
                and (
                    story_arrangement
                    or len(episodes) != self._project.planned_episode_count
                    or any(e.episode_number != index for index, e in enumerate(episodes, start=1))
                )
            ):
                future_count = self._project.planned_episode_count
                flows = [series_flow(self._project.id, future_count, slot)]
            targets = [
                {"episode_id": str(episode.id), "episode_number": episode.episode_number}
                for episode in episodes
            ]
        completion: dict[str, object] = {
            "rule_id": "project_delivery_ready_v1",
            "work_type": work_type,
        }
        if future_count is not None:
            completion.update(
                planned_episode_count=future_count,
                output_slot=slot.model_dump(mode="json"),
            )
        elif (work_type == "single_comic" and not targets) or (
            work_type == "serial_comic" and len(targets) < 2
        ):
            completion["awaiting_story"] = True
        else:
            completion["targets"] = targets
        if work_type in WORK_DELIVERY_KEYS:
            goal = ProjectDeliveryGoal.model_validate(completion)
            story = await read_story_scope(self._session, project_id=self._project.id, goal=goal)
            flows.append(work_delivery_flow(self._project.id, goal, story))
        return completion, flows

    async def _propose_delivery_plan(
        self, run: DirectorMasterRun, data: dict[str, object], *, turn_id: UUID | None = None,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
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
        )
        item = await self._session.get(DirectorProposalItem, plan.decision_ref)
        assert item is not None
        if item.proposal_id != proposal.id:
            await self._session.delete(proposal)
        return plan, item.proposal_id

    @staticmethod
    def validate_plan_data(plan_data: dict[str, object]) -> None:
        keys = set(plan_data)
        if PLAN_TOP_LEVEL_KEYS - keys or keys - PLAN_TOP_LEVEL_KEYS - PLAN_OPTIONAL_KEYS:
            raise ValidationAppError(
                "计划字段不完整或包含未知字段",
                details={"code": "MASTER_RUN_PLAN_SHAPE"},
            )
        basis = plan_data.get("decision_basis")
        if not isinstance(basis, dict):
            raise ValidationAppError("计划缺少 decision_basis")
        required = {
            "expected_run_revision", "expected_control_epoch",
            "current_plan_id", "current_plan_revision",
        }
        if (
            set(basis) != required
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
            declarations = COMPLETION_RULES.validate_python(plan_data.get("completion"))
        except ValidationError as exc:
            raise ValidationAppError(
                "完成条件必须是已注册的目标声明",
                details={"code": "MASTER_RUN_COMPLETION_SHAPE"},
            ) from exc
        # Validate the flow list early so a bad plan never reaches Apply.
        specs = validate_plan_flows(plan_data.get("flows"), allow_empty=True)
        for declaration in declarations:
            if not isinstance(declaration, ProjectDeliveryGoal):
                continue
            if declaration.awaiting_story and not any(
                spec.definition_key == WORK_DELIVERY_KEYS[declaration.work_type]
                and spec.flow_key == spec.definition_key
                for spec in specs
            ):
                raise ValidationAppError(
                    "待采纳的作品范围必须绑定登记的业务流程",
                    details={"code": "MASTER_RUN_WORK_FLOW_REQUIRED"},
                )
            if declaration.output_slot is None:
                continue
            if not any(
                spec.flow_key == declaration.output_slot.flow_key
                and spec.definition_key == slot_definition(declaration.output_slot).definition_key
                and spec.definition_version
                == slot_definition(declaration.output_slot).definition_version
                and spec.scope_type == "project"
                and spec.input == {"planned_episode_count": declaration.planned_episode_count}
                for spec in specs
            ):
                raise ValidationAppError(
                    "输出槽必须对应计划内已注册的分集交付步骤",
                    details={"code": "MASTER_RUN_OUTPUT_SLOT"},
                )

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
        self.validate_plan_data(plan_data)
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
        current = await self.current_plan(run)
        if current is not None and plan.revision < current.revision:
            raise _state_conflict(
                "MASTER_RUN_PLAN_SUPERSEDED", "不能把目标退回到更早的计划快照",
                current_plan_revision=current.revision,
            )
        basis = plan.plan_data.get("decision_basis")
        if not isinstance(basis, dict) or not await self._basis_matches(run, basis):
            raise _state_conflict("MASTER_RUN_PLAN_STALE", "计划的原始确认依据已变化，请重新预览")
        if (
            plan.plan_data.get("supersedes_plan_id") is not None
            and self._delivery_plan_scope(plan) is not None
            and not await self._delivery_inputs_match(plan.plan_data.get("input_versions"))
        ):
            raise _state_conflict(
                "MASTER_RUN_PLAN_STALE", "交付范围所依据的作品已变化，请重新拟计划",
            )
        # A command rejection is returned per item. Roll back all changes made by
        # this item even when validation of a later flow fails after a flush.
        async with self._session.begin_nested():
            await self._activate_plan(run, plan)
        return plan

    async def _activate_plan(self, run: DirectorMasterRun, plan: DirectorMasterRunPlan) -> None:
        run.current_plan_id = plan.id
        if plan.plan_data.get("supersedes_plan_id") is not None:
            run.goal = str(plan.plan_data["goal"])
        run.control_epoch += 1
        run.revision += 1
        if run.status == "planning":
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
            from app.director.creative_goal_flows import reconcile_creative_run
            from app.director.fixed_file_flows import reconcile_file_run

            await reconcile_file_run(self._session, flows=self._flows(), run=run)
            await reconcile_creative_run(
                self._session, project=self._project, actor=self._actor, run=run,
            )
        return dict(result)

    async def _apply_control(
        self,
        run: DirectorMasterRun,
        *,
        operation: str,
        reason: str,
    ) -> dict[str, object]:
        if operation == "pause":
            self._require_edge(run, "paused")
            run.status = "paused"
            run.desired_state = "pause"
            run.control_epoch += 1
            run.wait_reason = "user_decision"
        elif operation == "resume":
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
            "unresolved_external_count": None,
            "reason": reason or None,
        }

    async def verify_delivery(
        self,
        *,
        scope: DeliveryPlanRef,
        delivery_verifier: DeliveryVerifier,
        slot_verifier: DeliverySlotVerifier,
        work_production: WorkProductionVerifier | None = None,
        work_edit: WorkEditVerifier | None = None,
        work_references: WorkReferenceReader | None = None,
    ) -> dict[str, object] | None:
        """Observe current committed delivery evidence for one approved plan epoch."""
        run = await self._locked(scope.master_run_id)
        if (
            run.desired_state != "run"
            or run.status not in {"waiting", "running"}
            or run.actor_id != self._actor.id
            or run.control_epoch != scope.control_epoch
            or run.current_plan_id != scope.plan_id
        ):
            return None
        plan = await self.current_plan(run)
        if plan is None or plan.master_run_id != run.id:
            return None
        try:
            goals = COMPLETION_RULES.validate_python(plan.plan_data.get("completion"))
        except ValidationError:
            return None
        if all(isinstance(goal, FlowCompletionGoal) for goal in goals):
            return None
        flows = self._flows()
        verification = await self._verify_plan(
            run, plan, goals, await flows.completion(run=run, plan=plan),
            delivery_verifier, slot_verifier, work_production, work_edit, work_references,
        )
        result = cast(dict[str, object], json.loads(_canonical({
            **verification, "control_epoch": scope.control_epoch, "source": "system",
        })))
        if run.delivery_verification == result:
            return result
        now = datetime.now(UTC)
        if verification["satisfied"]:
            self._require_edge(run, "succeeded")
            run.status = "succeeded"
            run.wait_reason = None
            run.finished_at = now
        run.delivery_verification = result
        run.revision += 1
        run.updated_at = now
        await self._session.flush()
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return result

    async def _plan_confirmed(self, plan: DirectorMasterRunPlan) -> bool:
        decision = await self._session.scalar(
            select(DirectorProposalItem)
            .where(
                DirectorProposalItem.id == plan.decision_ref,
                DirectorProposalItem.project_id == self._project.id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        return bool(
            decision
            and decision.status == "accepted"
            and decision.command == PLAN_COMMAND
            and decision.payload.get("plan_id") == str(plan.id)
            and decision.payload.get("master_run_id") == str(plan.master_run_id)
            and decision.payload.get("plan_hash") == plan.plan_hash
            and plan_hash(plan.schema_version, plan.plan_data) == plan.plan_hash
        )

    async def bind_plan_step(
        self, requested: DeliveryPlanRef, episode_number: int | None = None, *, story: bool = False
    ) -> BoundDeliveryOutput:
        run = await self._locked(requested.master_run_id)
        plan = await self.current_plan(run)
        if (
            plan is None
            or plan.id != requested.plan_id
            or run.control_epoch != requested.control_epoch
            or run.status not in {"waiting", "running"}
            or run.desired_state != "run"
            or not await self._plan_confirmed(plan)
        ):
            raise ConflictError("此目标尚未确认、已暂停或已更换计划")
        for goal in COMPLETION_RULES.validate_python(plan.plan_data.get("completion")):
            if (
                isinstance(goal, ProjectDeliveryGoal)
                and goal.output_slot is not None
                and isinstance(goal.output_slot, EpisodeArrangementSlot) == story
                and goal.planned_episode_count is not None
                and (
                    story
                    or (
                        episode_number is not None
                        and 1 <= episode_number <= goal.planned_episode_count
                    )
                )
                and goal.work_type == self._project.work_type
                and goal.planned_episode_count == self._project.planned_episode_count
            ):
                binding = await self._flows().delivery_output(
                    run,
                    plan,
                    goal.output_slot,
                    goal.planned_episode_count,
                )
                if binding is not None:
                    return binding
        raise ConflictError("分集不在此计划的导出范围内")

    async def _verify_plan(
        self,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        goals: list[CompletionGoal],
        flow_result: dict[str, object],
        reader: DeliveryVerifier,
        slot_reader: DeliverySlotVerifier,
        work_production: WorkProductionVerifier | None,
        work_edit: WorkEditVerifier | None,
        work_references: WorkReferenceReader | None,
    ) -> dict[str, object]:
        flow_checks = cast(list[dict[str, object]], flow_result["checks"])
        has_flows = bool(plan.plan_data.get("flows"))
        declared_rules = {goal.rule_id for goal in goals}
        checks = [
            check
            for check in flow_checks
            if has_flows
            or check["rule_id"] in declared_rules
            or check["rule_id"] == "no_unresolved_external"
        ]
        confirmed = await self._plan_confirmed(plan)
        checks.append(
            {
                "rule_id": "confirmed_plan",
                "satisfied": confirmed,
                "reason_code": None if confirmed else "PLAN_CONFIRMATION_UNAVAILABLE",
            }
        )
        observed = plan.plan_data.get("input_versions")
        if observed != {}:
            current_inputs = await self._delivery_inputs_match(observed)
            checks.append(
                {
                    "rule_id": "input_versions",
                    "satisfied": current_inputs,
                    "reason_code": None if current_inputs else "PLAN_INPUT_CHANGED",
                }
            )
        specs = validate_plan_flows(plan.plan_data.get("flows"), allow_empty=True)
        planned_flows = {spec.flow_key for spec in specs}
        flows = self._flows()
        culture_review: PromoCultureReviewRead | None = None
        for goal in goals:
            if isinstance(goal, FlowCompletionGoal):
                continue
            targets = goal.targets if isinstance(goal, ProjectDeliveryGoal) else [goal.target]
            reasons: list[str] = []
            evidence: list[dict[str, Any]] = []
            packages: list[DeliveryPackage] = []
            affected_episodes: tuple[int, ...] = ()
            planned_work = isinstance(goal, ProjectDeliveryGoal) and (
                WORK_DELIVERY_KEYS[goal.work_type] in planned_flows
            )
            story = None
            if isinstance(goal, ProjectDeliveryGoal):
                if goal.work_type != self._project.work_type:
                    reasons.append("DELIVERY_WORK_TYPE_CHANGED")
                actual = self._project.planned_episode_count
                if (
                    goal.work_type == "serial_comic" and not goal.awaiting_story
                    and (goal.output_slot or actual is not None)
                    and (goal.planned_episode_count or len(targets)) != actual
                ):
                    reasons.append("DELIVERY_EPISODE_COUNT_MISMATCH")
            missing_ranges: list[tuple[int, int]] = []
            story_receipts: list[dict[str, object]] = []
            if isinstance(goal, ProjectDeliveryGoal) and isinstance(
                goal.output_slot, EpisodeArrangementSlot
            ):
                from app.director.story_arrangement import arrangement_targets

                count = goal.planned_episode_count
                assert count is not None
                binding = await self._flows().delivery_output(run, plan, goal.output_slot, count)
                if binding is None:
                    reasons.append("DELIVERY_OUTPUT_SLOT_UNAVAILABLE")
                else:
                    targets, missing_ranges, errors, story_receipts = await arrangement_targets(
                        self._session,
                        binding,
                        count,
                    )
                    reasons.extend(errors)
                    if missing_ranges:
                        reasons.append("STORY_EPISODE_APPLY_MISSING")
            if isinstance(goal, ProjectDeliveryGoal) and planned_work:
                arranged = targets if isinstance(goal.output_slot, EpisodeArrangementSlot) else ()
                story = await read_story_scope(
                    self._session, project_id=self._project.id, goal=goal,
                    arrangement_targets=arranged,
                )
                if goal.awaiting_story and story is not None:
                    targets = story_delivery_targets(story)
            if isinstance(goal, ProjectDeliveryGoal) and isinstance(
                goal.output_slot, EpisodeExportSlot
            ):
                count = goal.planned_episode_count
                assert count is not None
                binding = await flows.delivery_output(run, plan, goal.output_slot, count)
                if binding is None:
                    reasons.append("DELIVERY_OUTPUT_SLOT_UNAVAILABLE")
                else:
                    output = await slot_reader(binding=binding, episode_count=count)
                    packages = output.packages
                    missing_ranges = output.missing_ranges
                    evidence.extend(p.model_dump(mode="json") for p in output.packages)
                    if missing_ranges or len(output.packages) != count:
                        reasons.append("DELIVERY_EPISODE_MISSING")
                    for package in output.packages:
                        reasons.extend(package.blockers)
                    inputs_valid = all(
                        c["satisfied"]
                        for c in checks
                        if c["rule_id"] in {"input_versions", "no_unresolved_external"}
                    )
                    if not reasons and confirmed and inputs_valid:
                        await flows.observe_episode_exports(run, binding, output)
                        refreshed = await flows.completion(run=run, plan=plan)
                        gate_results = cast(list[dict[str, object]], refreshed["checks"])
                        replacements = {c["rule_id"]: c for c in gate_results}
                        checks = [replacements.get(c["rule_id"], c) for c in checks]
            else:
                for target in targets:
                    package = await reader(
                        project_id=self._project.id,
                        episode_id=target.episode_id,
                        edit_session_id=target.edit_session_id,
                        timeline_version=target.timeline_version,
                        export_id=target.export_id,
                    )
                    if (
                        package.episode_number is not None
                        and target.episode_number is not None
                        and package.episode_number != target.episode_number
                    ):
                        reasons.append("DELIVERY_EPISODE_CHANGED")
                    evidence.append(package.model_dump(mode="json"))
                    packages.append(package)
                    reasons.extend(package.blockers)
            if isinstance(goal, ProjectDeliveryGoal) and planned_work:
                if work_production is None or work_edit is None or work_references is None:
                    reasons.append("WORK_DELIVERY_READER_UNAVAILABLE")
                elif confirmed and all(
                    item["satisfied"] for item in checks if item["rule_id"] == "input_versions"
                ):
                    blocker = await reconcile_work_delivery(
                        flows=flows, run=run, plan=plan, goal=goal, story=story, packages=packages,
                        read_production=work_production, read_edit=work_edit,
                        read_references=work_references,
                    )
                    if blocker:
                        reasons.insert(0, blocker.code)
                        affected_episodes = blocker.affected_episode_numbers
                    elif not reasons and goal.work_type == "animation_promo" and story is not None:
                        culture_review = await review_promo_version(
                            self._session, run=run, plan=plan, package=packages[0],
                            story_hash=story_scope_hash(story),
                            references=await story_reference_basis(
                                story, run.project_id, work_references,
                            ),
                        )
                        if culture_review is not None:
                            await reconcile_promo_culture(
                                flows=flows, run=run, plan=plan, review=culture_review,
                            )
                    refreshed = await flows.completion(run=run, plan=plan)
                    refreshed_checks = cast(list[dict[str, object]], refreshed["checks"])
                    replacements = {item["rule_id"]: item for item in refreshed_checks}
                    checks = [replacements.get(item["rule_id"], item) for item in checks]
            checks.append(
                {
                    "rule_id": goal.rule_id,
                    "scope_ref": str(
                        goal.target.episode_id
                        if isinstance(goal, EpisodeDeliveryGoal)
                        else self._project.id
                    ),
                    "satisfied": not reasons,
                    "reason_code": reasons[0] if reasons else None,
                    "evidence_refs": evidence,
                    "missing_episode_ranges": missing_ranges,
                    **(
                        {"affected_episode_numbers": affected_episodes} if affected_episodes else {}
                    ),
                    **({"story_receipts": story_receipts} if story_receipts else {}),
                }
            )
        return {
            "satisfied": all(check["satisfied"] is True for check in checks),
            "checks": checks,
            "plan_id": str(plan.id),
            "plan_revision": plan.revision,
            "plan_hash": plan.plan_hash,
            **(
                {"culture_review": culture_review.model_dump(mode="json")} if culture_review else {}
            ),
        }

    async def _delivery_inputs_match(self, observed: object) -> bool:
        from app.assets.models import Asset, Scene, Shot
        from app.editing.models import EditSession

        if not isinstance(observed, dict):
            return False
        for key, version in observed.items():
            kind, separator, raw_id = str(key).partition(":")
            if not separator or type(version) is not int:
                return False
            try:
                entity_id = UUID(raw_id)
            except ValueError:
                return False
            if kind == "project":
                if entity_id != self._project.id or version != self._project.version:
                    return False
                continue
            if kind == "scene":
                found = await self._session.scalar(select(Scene.version).join(
                    Episode, Episode.id == Scene.episode_id,
                ).where(Scene.id == entity_id, Episode.project_id == self._project.id)
                    .with_for_update(read=True))
                if found != version:
                    return False
                continue
            models: dict[str, type[Episode] | type[EditSession] | type[Shot] | type[Asset]] = {
                "episode": Episode, "edit_session": EditSession, "shot": Shot, "asset": Asset,
            }
            model = models.get(kind)
            if model is None:
                return False
            found = await self._session.scalar(select(model.version).where(
                model.id == entity_id, model.project_id == self._project.id,
            ).with_for_update(read=True))
            if found != version:
                return False
        return True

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

    async def summary(self, run: DirectorMasterRun) -> dict[str, Any]:
        """Counters come from original Flow/Step/Attempt facts, never a cache."""
        progress = await self._flows().progress(run.id)
        return {
            "progress": {
                "required_steps": progress["required_steps"],
                "completed_steps": progress["completed_steps"],
                "waiting_user": progress["waiting_user"],
                "waiting_execution": progress["waiting_execution"],
                "blocked_steps": progress["blocked_steps"],
            },
            "unresolved_external_count": progress["unresolved_external_count"],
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
