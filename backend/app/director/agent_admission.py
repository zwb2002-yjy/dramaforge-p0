"""Accept and retry a Director turn under the project and thread locks."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.agent import stored_question
from app.contracts.delivered_film import DELIVERED_FILM_INPUT
from app.director.agent_budget import (
    frozen_input_limit,
    frozen_tokens_per_byte,
    planned_context_bytes,
)
from app.director.agent_contracts import (
    AgentAcceptance,
    AgentRequest,
    can_resume_turn,
    fingerprint,
    retry_candidate,
)
from app.director.agent_facts import (
    goal_allows_text,
    goal_state_fact,
    master_run_basis,
    stale_question,
)
from app.director.agent_harness import AgentHalt
from app.director.agent_leases import recover_expired
from app.director.agent_memory import memory_selection_matches
from app.director.agent_queue import (
    WAITING_PREDECESSOR,
    enqueue_agent_turn,
)
from app.director.agent_sessions import AgentSessions
from app.director.assistant_models import DirectorMessage
from app.director.film_revision import FilmRevisionBase
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import (
    MasterRunService,
    can_revise_film_plan,
    is_unconfirmed_film_planning,
    latest_pending_film_plan,
    pending_film_basis,
    pending_film_basis_matches,
)
from app.director.natural_goal import discover_natural_film_targets
from app.director.personal_skill import PERSONAL_SKILL_VERSION
from app.director.read_continuation import READ_CONTINUATION
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.versions import AGENT_LOOP, engine_version
from app.director.task_root import bind_task_root
from app.director.text_transport import ResolvedAgentTextModel
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES
from app.shared.errors import AppError, ConflictError, NotFoundError, ValidationAppError

if TYPE_CHECKING:
    from app.director.context_assembler import ContextAssembler
    from app.director.film_plan_bridge import FilmPlanBridge


async def _require_question(
    session: AsyncSession, request: AgentRequest, latest: DirectorTurn | None,
) -> DirectorTurn:
    stale = stale_question()
    if latest is None or latest.status != "completed":
        raise stale
    message = await session.scalar(select(DirectorMessage).where(
        DirectorMessage.id == request.question_message_id,
        DirectorMessage.thread_id == latest.thread_id,
        DirectorMessage.project_id == latest.project_id,
        DirectorMessage.turn_id == latest.id, DirectorMessage.ordinal == 1,
        DirectorMessage.role == "assistant",
    ))
    question = stored_question(message.metadata_json.get("question")) if message else None
    ui = request.ui_context.model_dump(mode="json") if request.ui_context else None
    if (question is None or request.content not in question.options
            or latest.intent_snapshot.get("ui_context") != ui
            or latest.input_versions != request.expected_versions):
        raise stale
    # A damaged summary must not turn a sourced option into a source-free one.
    sent = await session.scalar(select(DirectorInvocation.request_snapshot["source_basis"]).where(
        DirectorInvocation.project_id == latest.project_id,
        DirectorInvocation.turn_id == latest.id,
        DirectorInvocation.invocation_key == f"agent:model:{latest.step_count}",
        DirectorInvocation.status == "completed",
        DirectorInvocation.intent_version == fingerprint(latest.intent_snapshot),
    ))
    if sent is None or sent != latest.response_summary.get("source_basis"):
        raise stale
    if latest.master_run_id is not None:
        run = await session.get(DirectorMasterRun, latest.master_run_id)
        if (run is None or run.project_id != latest.project_id or run.actor_id != latest.actor_id
                or run.source_thread_id != latest.thread_id
                or latest.intent_snapshot.get("goal_state") != goal_state_fact(run).model_dump(
                    mode="json",
                )):
            raise stale
    return latest


class AgentAdmission:
    def __init__(
        self,
        sessions: AgentSessions,
        context: ContextAssembler,
        film: FilmPlanBridge,
    ) -> None:
        self._sessions = sessions
        self._context = context
        self._film = film

    async def accept(
        self,
        thread_id: UUID,
        request: AgentRequest,
        *,
        model: ResolvedAgentTextModel | None = None,
        retry_of_turn_id: UUID | None = None,
        expected_retry_revision: int | None = None,
        confirm_unknown_submission: bool = False,
    ) -> tuple[AgentAcceptance, bool]:
        """Persist the acceptance (message, queued Turn, Outbox) without executing.

        The returned boolean is ``True`` only when this call created the
        acceptance. Everything validated here is durable: model binding, skills,
        scope, frozen context snapshot and request hash. No text request is
        submitted and no checkpoint is opened, so an HTTP disconnect cannot
        cancel accepted work and no second execution owner exists.
        """
        if not request.content.strip() or not request.request_key.strip():
            raise ValidationAppError("Content and request key cannot be blank")
        identity = {"thread_id": thread_id, "request": request.hash_input()}
        if retry_of_turn_id is not None:
            identity["retry"] = {
                "turn_id": retry_of_turn_id, "revision": expected_retry_revision,
                **({"confirm_unknown_submission": True} if confirm_unknown_submission else {}),
            }
        input_hash = fingerprint(identity)
        async with self._sessions.transaction() as session:
            project = await self._sessions.lock_project(session)
            thread = await self._sessions.thread(session, thread_id)
            existing = await session.scalar(
                select(DirectorTurn)
                .where(
                    DirectorTurn.project_id == self._sessions.project_id,
                    DirectorTurn.request_key == request.request_key,
                )
                .with_for_update()
            )
            if existing is not None:
                historical = request.historical_hash_input(existing.request_summary.get("request"))
                self._sessions.require_same_request(
                    existing, thread_id=thread_id, input_hash=input_hash,
                    historical_hash=fingerprint({**identity, "request": historical})
                    if historical is not None else None,
                )
                await recover_expired(session, project_id=self._sessions.project_id, turn=existing)
                return await self._sessions.acceptance(session, existing), False
            retry_source = None
            if retry_of_turn_id is not None:
                assert expected_retry_revision is not None
                retry_source = await self._retry_source(
                    session,
                    turn_id=retry_of_turn_id,
                    thread_id=thread_id,
                    expected_revision=expected_retry_revision,
                    confirm_unknown_submission=confirm_unknown_submission,
                )
            tail_query = (
                select(DirectorTurn)
                .where(
                    DirectorTurn.project_id == self._sessions.project_id,
                    DirectorTurn.workspace_id == self._sessions.workspace_id,
                    DirectorTurn.actor_id == self._sessions.actor_id,
                    DirectorTurn.thread_id == thread_id,
                    DirectorTurn.turn_kind == "agent",
                )
                .order_by(DirectorTurn.created_at.desc(), DirectorTurn.id.desc())
                .limit(1)
                .with_for_update()
            )
            active = await session.scalar(
                tail_query.where(DirectorTurn.status.in_(("queued", "thinking")))
            )
            if active is not None:
                await recover_expired(session, project_id=self._sessions.project_id, turn=active)
                if active.status in TERMINAL_TURN_STATUSES:
                    active = await session.scalar(
                        tail_query.where(DirectorTurn.status.in_(("queued", "thinking")))
                    )
            if request.intent == "director" and (
                thread.scope_type != "project" or thread.scope_entity_id != project.id
            ):
                raise ValidationAppError(
                    "请在当前项目的导演对话中提出完整制作需求。",
                    details={"request_accepted": False},
                )
            predecessor = None
            if request.predecessor_turn_id is not None:
                predecessor = active or await session.scalar(tail_query)
                if predecessor is None or predecessor.id != request.predecessor_turn_id:
                    raise ConflictError(
                        "The Director thread advanced before this supplement",
                        details={
                            "code": "DIRECTOR_AGENT_PREDECESSOR_CHANGED",
                            "request_accepted": False,
                            "predecessor_turn_id": str(predecessor.id) if predecessor else None,
                        },
                    )
            elif active is not None:
                raise ConflictError(
                    "This Director thread already has an active turn",
                    details={
                        "code": "DIRECTOR_AGENT_THREAD_BUSY",
                        "request_accepted": False,
                        "predecessor_turn_id": str(active.id),
                        "current_status": active.status,
                    },
                )
            deferred = active is not None
            question_turn = None
            if request.question_message_id is not None:
                question_turn = await _require_question(
                    session, request, await session.scalar(tail_query),
                )
            discussion = request.question_message_id is not None or request.purpose == "discussion"
            discussion = discussion or (
                request.intent == "supplement"
                and predecessor is not None
                and predecessor.intent_snapshot.get("purpose") == "discussion"
            )
            revision_target = None
            if request.intent == "revise_goal":
                try:
                    revision_target = await self._revision_target(
                        session, project=project, thread_id=thread_id, request=request,
                        retry_source=retry_source,
                    )
                except AppError as exc:
                    exc.details = {**exc.details, "request_accepted": False}
                    raise
            turn_id = uuid4()
            admitted_at = datetime.now(UTC)
            if deferred:
                snapshot: dict[str, object] = {"intent": request.intent}
                if discussion:
                    snapshot["purpose"] = "discussion"
                history = None
                resolution: dict[str, object] = {}
            else:
                model, snapshot, history = await self._context.prepared_snapshot(
                    session,
                    project=project,
                    thread=thread,
                    request=request,
                    turn_id=turn_id,
                    deadline=None,
                    admitted_at=admitted_at,
                    model=model,
                    discussion=discussion,
                    question_turn=question_turn,
                )
                resolution = model.resolution
                if (
                    retry_source is not None
                    and retry_source.model_resolution
                    and (resolution != retry_source.model_resolution)
                ):
                    raise ConflictError(
                        "Choose the original model before retrying",
                        details={
                            "code": "DIRECTOR_AGENT_RETRY_MODEL_CHANGED",
                        },
                    )
            if request.predecessor_turn_id is not None:
                snapshot["predecessor_turn_id"] = str(request.predecessor_turn_id)
            if retry_source is not None:
                snapshot["retry_of_turn_id"] = str(retry_source.id)
                snapshot["retry_origin_turn_id"] = str(
                    retry_source.intent_snapshot.get("retry_origin_turn_id") or retry_source.id,
                )
                if can_resume_turn(retry_source):
                    if not memory_selection_matches(
                        retry_source.intent_snapshot.get("conversation_memory_selection"),
                        snapshot.get("conversation_memory_selection"),
                    ):
                        raise ConflictError(
                            "对话记忆已变化，请重新读取。",
                            details={"code": "CONTEXT_STALE", "request_accepted": False},
                        )
                    if retry_source.intent_snapshot.get(PERSONAL_SKILL_VERSION) != snapshot.get(
                        PERSONAL_SKILL_VERSION,
                    ):
                        raise ConflictError(
                            "个人创作技能已变更，请发起新的对话请求。",
                            details={"code": "DIRECTOR_CHECKPOINT_PERSONAL_SKILL_CHANGED"},
                        )
                    position = retry_source.response_summary.get(READ_CONTINUATION)
                    receipt_hash = (
                        position.get("receipt_hash") if isinstance(position, dict) else None
                    )
                    if not isinstance(receipt_hash, str):
                        raise ConflictError(
                            "无法核对上轮查阅结果。",
                            details={"code": "DIRECTOR_READ_CONTINUATION_UNAVAILABLE"},
                        )
                    prior_grants = retry_source.intent_snapshot.get("tools")
                    current_grants = snapshot.get("tools")
                    if not isinstance(prior_grants, list) or not isinstance(current_grants, list):
                        raise ConflictError(
                            "无法核对上轮工具范围。",
                            details={"code": "DIRECTOR_READ_CONTINUATION_UNAVAILABLE"},
                        )
                    snapshot["tools"] = [
                        grant for grant in current_grants if grant in prior_grants
                    ]
                    snapshot[READ_CONTINUATION] = receipt_hash
            if request.intent == "director":
                try:
                    snapshot.update(await self._natural_film_context(
                        session, project=project, thread_id=thread.id, request=request,
                        retry_source=retry_source,
                    ))
                except AppError as exc:
                    exc.details = {**exc.details, "request_accepted": False}
                    raise
            limits = request.limits.model_dump()
            limits["context_bytes"] = planned_context_bytes(
                request.limits.context_bytes, frozen_input_limit(snapshot),
                frozen_tokens_per_byte(snapshot),
                goal_planning=request.intent in {"create_goal", "revise_goal", "director"},
            )
            turn = DirectorTurn(
                id=turn_id,
                created_at=admitted_at,
                project_id=self._sessions.project_id,
                workspace_id=self._sessions.workspace_id,
                actor_id=self._sessions.actor_id,
                thread_id=thread_id,
                turn_kind="agent",
                scope_type=thread.scope_type,
                scope_entity_id=thread.scope_entity_id,
                request_key=request.request_key,
                context_hash=fingerprint(snapshot),
                intent_snapshot=snapshot,
                input_versions=request.expected_versions,
                model_resolution=resolution,
                runtime_revision=1,
                status="queued",
                wait_reason=WAITING_PREDECESSOR if deferred else "director_worker",
                agent_control_epoch=0,
                request_summary={
                    "input_hash": input_hash,
                    "accepted_revision": 1,
                    "request": request.model_dump(mode="json"),
                    "limits": limits,
                    **({"queued_reason": WAITING_PREDECESSOR} if deferred else {}),
                },
                response_summary={
                    "model_calls": 0,
                    "tool_calls": 0,
                    **({"history_selection": history.audit} if history is not None else {}),
                },
            )
            if question_turn is not None:
                try:
                    await self._context.require_active_sources(session, turn=turn, project=project)
                except (AgentHalt, AppError) as exc:
                    raise stale_question() from exc
            session.add(turn)
            await session.flush()
            try:
                bound = await self._bind_goal(
                    session,
                    project=project,
                    turn=turn,
                    request=request,
                    predecessor=predecessor,
                    deferred=deferred,
                    retry_source=retry_source,
                    discussion=discussion,
                    revision_target=revision_target,
                )
            except AppError as exc:
                exc.details = {**exc.details, "request_accepted": False}
                raise
            if bound is not None:
                turn.intent_snapshot = {
                    **turn.intent_snapshot,
                    "master_run_basis": master_run_basis(bound),
                    "goal_state": goal_state_fact(bound).model_dump(mode="json"),
                }
                if request.intent in {"create_goal", "revise_goal"}:
                    pending = await latest_pending_film_plan(session, bound)
                    basis = pending_film_basis(bound, pending)
                    if retry_source is not None and (
                        retry_source.intent_snapshot.get("pending_film_basis") != basis
                    ):
                        raise ConflictError(
                            "待确认方案已变化，请根据最新方案继续。",
                            details={"code": "MASTER_RUN_PLAN_STALE", "request_accepted": False},
                        )
                    turn.intent_snapshot = {**turn.intent_snapshot, "pending_film_basis": basis}
                    if request.delivered_film_base is not None:
                        planner = await self._film.planner(session, project)
                        source = await planner.freeze_delivered_film(
                            request.delivered_film_base, thread_id=thread.id,
                        )
                        turn.intent_snapshot = {
                            **turn.intent_snapshot,
                            DELIVERED_FILM_INPUT: source.model_dump(mode="json"),
                            "film_revision_bases": [FilmRevisionBase(
                                kind="delivered", plan_id=source.base.plan_id,
                                plan_revision=source.base.plan_revision,
                                plan_hash=source.base.plan_hash,
                                run_revision=source.run_revision,
                            ).model_dump(mode="json")],
                        }
                    elif request.intent == "revise_goal":
                        planner = await self._film.planner(session, project)
                        turn.intent_snapshot = {
                            **turn.intent_snapshot,
                            "film_revision_bases": [
                                base.model_dump(mode="json")
                                for base in await planner.film_revision_bases(bound)
                            ],
                        }
                turn.context_hash = fingerprint(turn.intent_snapshot)
            if not deferred:
                await DirectorRuntimeControlService(session).bind(
                    project_id=self._sessions.project_id,
                    turn_id=turn.id,
                    engine_version=engine_version(AGENT_LOOP),
                    state_schema_version=AGENT_LOOP,
                )
            message = DirectorMessage(
                thread_id=thread_id,
                project_id=self._sessions.project_id,
                turn_id=turn_id,
                ordinal=0,
                role="user",
                content=request.content,
                created_by=self._sessions.actor_id,
                created_at=admitted_at,
            )
            session.add(message)
            await session.flush()
            await bind_task_root(session, turn=turn, message=message, retry_source=retry_source)
            if not deferred:
                await enqueue_agent_turn(session, turn, message)
            return self._sessions.acceptance_of(turn, message), True

    async def retry_failed(
        self,
        turn_id: UUID,
        *,
        expected_revision: int,
        request_key: str,
        model: ResolvedAgentTextModel | None = None,
        confirm_unknown_submission: bool = False,
    ) -> tuple[AgentAcceptance, bool]:
        """Copy one authenticated failed intent into a new, separately auditable Turn."""
        async with self._sessions.transaction() as session:
            source = await self._sessions.turn(session, turn_id)
            if (
                source.thread_id is None
                or source.actor_id != self._sessions.actor_id
                or source.workspace_id != self._sessions.workspace_id
            ):
                raise NotFoundError("Director retry source is unavailable")
            if source.request_key == request_key:
                raise ConflictError(
                    "Retry requires a new request key",
                    details={
                        "code": "DIRECTOR_AGENT_RETRY_REQUIRES_NEW_KEY",
                    },
                )
            try:
                original = AgentRequest.for_retry(source.request_summary.get("request"))
            except ValidationError as exc:
                raise ConflictError(
                    "The original intent is not available for retry",
                    details={
                        "code": "DIRECTOR_AGENT_RETRY_INTENT_MISSING",
                    },
                ) from exc
            thread_id = source.thread_id
            fresh = AgentRequest.model_validate(
                {
                    **original.model_dump(mode="json"),
                    "request_key": request_key,
                    **({"resume_policy": "manual"}
                       if can_resume_turn(source) or confirm_unknown_submission else {}),
                    **({"expected_versions": {}} if source.wait_reason == "proposal_target_changed"
                       or confirm_unknown_submission else {}),
                    "predecessor_turn_id": str(source.id)
                    if original.intent == "supplement"
                    else None,
                }
            )
        return await self.accept(
            thread_id,
            fresh,
            model=model,
            retry_of_turn_id=turn_id,
            expected_retry_revision=expected_revision,
            confirm_unknown_submission=confirm_unknown_submission,
        )

    async def replay(self, thread_id: UUID, request: AgentRequest) -> AgentAcceptance | None:
        """Read a durable acceptance without requiring the model or checkpoint service."""
        input_hash = fingerprint({"thread_id": thread_id, "request": request.hash_input()})
        async with self._sessions.transaction() as session:
            await self._sessions.lock_project(session)
            await self._sessions.thread(session, thread_id)
            turn = await session.scalar(
                select(DirectorTurn)
                .where(
                    DirectorTurn.project_id == self._sessions.project_id,
                    DirectorTurn.request_key == request.request_key,
                )
                .with_for_update()
            )
            if turn is None:
                return None
            historical = request.historical_hash_input(turn.request_summary.get("request"))
            self._sessions.require_same_request(
                turn, thread_id=thread_id, input_hash=input_hash,
                historical_hash=fingerprint({"thread_id": thread_id, "request": historical})
                if historical is not None else None,
            )
            await recover_expired(session, project_id=self._sessions.project_id, turn=turn)
            return await self._sessions.acceptance(session, turn)

    async def activate_deferred(
        self,
        session: AsyncSession,
        *,
        project: Project,
        turn: DirectorTurn,
        model: ResolvedAgentTextModel | None,
    ) -> ResolvedAgentTextModel:
        assert turn.thread_id is not None
        deferred = turn.intent_snapshot
        predecessor = await session.scalar(
            select(DirectorTurn).where(
                DirectorTurn.id == UUID(str(deferred["predecessor_turn_id"])),
                DirectorTurn.project_id == self._sessions.project_id,
                DirectorTurn.actor_id == self._sessions.actor_id,
                DirectorTurn.thread_id == turn.thread_id,
            )
        )
        if predecessor is None or predecessor.status not in TERMINAL_TURN_STATUSES:
            raise AgentHalt("predecessor_not_terminal")
        request = AgentRequest.from_stored(turn.request_summary["request"])
        discussion = deferred.get("purpose") == "discussion"
        thread = await self._sessions.thread(session, turn.thread_id)
        model, snapshot, history = await self._context.prepared_snapshot(
            session,
            project=project,
            thread=thread,
            request=request,
            turn_id=turn.id,
            deadline=None,
            admitted_at=turn.created_at,
            model=model,
            discussion=discussion,
        )
        snapshot["predecessor_turn_id"] = str(predecessor.id)
        if "task_root" in deferred:
            snapshot["task_root"] = deferred["task_root"]
        if turn.master_run_id is not None:
            run = await session.get(DirectorMasterRun, turn.master_run_id, populate_existing=True)
            if run is None:
                raise AgentHalt("context_stale")
            if request.intent == "revise_goal":
                pending = await latest_pending_film_plan(session, run)
                if (
                    not can_revise_film_plan(run)
                    or master_run_basis(run) != deferred.get("master_run_basis")
                    or not pending_film_basis_matches(turn, run, pending)
                ):
                    raise AgentHalt("context_stale")
                for key in ("pending_film_basis", "film_revision_bases"):
                    if key in deferred:
                        snapshot[key] = deferred[key]
            elif not goal_allows_text(run, discussion=discussion):
                raise AgentHalt("MASTER_RUN_CONTROL_FENCED")
            snapshot["master_run_basis"] = master_run_basis(run)
            snapshot["goal_state"] = goal_state_fact(run).model_dump(mode="json")
        turn.intent_snapshot = snapshot
        turn.context_hash = fingerprint(snapshot)
        turn.model_resolution = model.resolution
        limits = request.limits.model_dump()
        limits["context_bytes"] = planned_context_bytes(
            request.limits.context_bytes, frozen_input_limit(snapshot),
            frozen_tokens_per_byte(snapshot),
            goal_planning=request.intent in {"create_goal", "revise_goal"},
        )
        turn.request_summary = {**turn.request_summary, "limits": limits}
        turn.response_summary = {**turn.response_summary, "history_selection": history.audit}
        turn.wait_reason = "director_worker"
        await DirectorRuntimeControlService(session).bind(
            project_id=self._sessions.project_id,
            turn_id=turn.id,
            engine_version=engine_version(AGENT_LOOP),
            state_schema_version=AGENT_LOOP,
        )
        return model

    async def _retry_source(
        self,
        session: AsyncSession,
        *,
        turn_id: UUID,
        thread_id: UUID,
        expected_revision: int,
        confirm_unknown_submission: bool,
    ) -> DirectorTurn:
        row = await self._sessions.turn(session, turn_id)
        if (
            row.thread_id != thread_id
            or row.actor_id != self._sessions.actor_id
            or row.workspace_id != self._sessions.workspace_id
        ):
            raise NotFoundError("Director retry source is unavailable")
        if row.revision != expected_revision:
            raise ConflictError(
                "Director retry source revision changed",
                details={
                    "code": "DIRECTOR_AGENT_RETRY_SOURCE_CHANGED",
                },
            )
        indeterminate = row.transport_status in {"unknown_submission", "submission_started"}
        if indeterminate and not confirm_unknown_submission:
            raise ConflictError(
                "Starting another request requires explicit confirmation",
                details={"code": "DIRECTOR_AGENT_RETRY_CONFIRMATION_REQUIRED"},
            )
        separate_request = (
            indeterminate or row.wait_reason == "proposal_target_changed" or can_resume_turn(row)
        )
        if not retry_candidate(row) or (
            not separate_request and await session.scalar(
                select(DirectorInvocation.id)
                .where(
                    DirectorInvocation.project_id == self._sessions.project_id,
                    DirectorInvocation.turn_id == row.id,
                    or_(
                        DirectorInvocation.status.in_(
                            ("submission_started", "unknown_submission", "completed")
                        ),
                        DirectorInvocation.error_code == "MODEL_RESPONSE_INVALID",
                    ),
                )
                .limit(1)
            ) is not None
        ):
            raise ConflictError(
                "This turn has no intent eligible for a new request",
                details={
                    "code": "DIRECTOR_AGENT_RETRY_UNAVAILABLE",
                },
            )
        if (
            await session.scalar(
                select(DirectorMasterRunPlan.id)
                .where(
                    DirectorMasterRunPlan.project_id == self._sessions.project_id,
                    DirectorMasterRunPlan.created_by_turn_id == row.id,
                )
                .limit(1)
            )
            is not None
        ):
            raise ConflictError(
                "The original plan already exists",
                details={
                    "code": "DIRECTOR_AGENT_RETRY_UNAVAILABLE",
                },
            )
        prior = await session.scalar(
            select(DirectorTurn.id)
            .where(
                DirectorTurn.project_id == self._sessions.project_id,
                DirectorTurn.thread_id == thread_id,
                DirectorTurn.intent_snapshot["retry_of_turn_id"].as_string() == str(row.id),
            )
            .limit(1)
        )
        if prior is not None:
            raise ConflictError(
                "Another request already accepted this retry",
                details={
                    "code": "DIRECTOR_AGENT_RETRY_ALREADY_ACCEPTED",
                    "turn_id": str(prior),
                },
            )
        return row

    async def _natural_film_context(
        self, session: AsyncSession, *, project: Project, thread_id: UUID, request: AgentRequest,
        retry_source: DirectorTurn | None,
    ) -> dict[str, object]:
        """Capture a read target; accepting ordinary dialogue never binds or pauses a run."""
        actor_id = self._sessions.actor_id
        run_id = request.master_run_id
        if run_id is None:
            goals = await discover_natural_film_targets(
                session, project_id=project.id, workspace_id=project.workspace_id,
                actor_id=actor_id, thread_id=thread_id,
            )
            if len(goals) != 1:
                found: dict[str, object] = {"natural_goal_ambiguous": len(goals) > 1}
                if retry_source is not None and (
                    retry_source.intent_snapshot.get("natural_goal_ambiguous") != (len(goals) > 1)
                    or "master_run_basis" in retry_source.intent_snapshot
                ):
                    raise ConflictError("原对话中的制作目标已变化，请重新发起。")
                return found
            run_id = goals[0]
        planner = await self._film.planner(session, project)
        run = await planner._locked(run_id)
        if (
            run.source_thread_id != thread_id or run.actor_id != actor_id
            or run.workspace_id != project.workspace_id or run.archived_at is not None
        ):
            raise NotFoundError("Director goal scope not found")
        if (
            request.expected_run_revision is not None
            and run.revision != request.expected_run_revision
        ):
            raise ConflictError(
                "目标版本已变化", details={"code": "MASTER_RUN_VERSION_CONFLICT"},
            )
        facts: dict[str, object] = {
            "master_run_basis": master_run_basis(run),
            "pending_film_basis": pending_film_basis(
                run, await latest_pending_film_plan(session, run),
            ),
            "goal_state": goal_state_fact(run).model_dump(mode="json"),
            "film_revision_bases": [
                base.model_dump(mode="json") for base in await planner.film_revision_bases(run)
            ],
        }
        if retry_source is not None and any(
            retry_source.intent_snapshot.get(key) != facts[key]
            for key in ("master_run_basis", "pending_film_basis", "film_revision_bases")
        ):
            raise ConflictError("原对话所依据的制作方案已变化，请重新发起。")
        return facts

    async def _revision_target(
        self,
        session: AsyncSession,
        *,
        project: Project,
        thread_id: UUID,
        request: AgentRequest,
        retry_source: DirectorTurn | None,
    ) -> tuple[DirectorMasterRun, DirectorMasterRunPlan | None]:
        assert request.master_run_id is not None
        actor = await session.get(User, self._sessions.actor_id)
        if actor is None:
            raise NotFoundError("Director goal scope not found")
        service = MasterRunService(session, actor=actor, project=project)
        run = await service._locked(request.master_run_id)
        if run.source_thread_id != thread_id or run.actor_id != self._sessions.actor_id:
            raise NotFoundError("Director goal scope not found")
        if retry_source is None and run.revision != request.expected_run_revision:
            raise ConflictError(
                "目标版本已变化", details={"code": "MASTER_RUN_VERSION_CONFLICT"},
            )
        if is_unconfirmed_film_planning(run):
            return run, None
        current = await service.current_plan(run)
        if current is None:
            raise ConflictError("原计划不可用")
        await service.require_revisable_film_plan(current)
        return run, current

    async def _bind_goal(
        self,
        session: AsyncSession,
        *,
        project: Project,
        turn: DirectorTurn,
        request: AgentRequest,
        predecessor: DirectorTurn | None = None,
        deferred: bool = False,
        retry_source: DirectorTurn | None = None,
        discussion: bool = False,
        revision_target: tuple[DirectorMasterRun, DirectorMasterRunPlan | None] | None = None,
    ) -> DirectorMasterRun | None:
        if request.intent == "director":
            return None
        inherited = (
            predecessor.master_run_id if request.intent == "supplement" and predecessor else None
        )
        run_id = request.master_run_id or inherited
        if request.intent != "create_goal" and run_id is None:
            return None
        actor = await session.get(User, self._sessions.actor_id)
        if actor is None:
            raise NotFoundError("Director goal scope not found")
        service = MasterRunService(session, actor=actor, project=project)
        if request.intent == "create_goal" and retry_source is None:
            return await service.create_for_origin_turn(turn_id=turn.id, goal=request.content)
        if retry_source is not None and request.intent == "create_goal":
            run_id = retry_source.master_run_id
        assert run_id is not None
        run = revision_target[0] if revision_target is not None else await service._locked(run_id)
        if run.source_thread_id != turn.thread_id or run.actor_id != self._sessions.actor_id:
            raise NotFoundError("Director goal scope not found")
        if retry_source is not None and (
            retry_source.master_run_id != run.id
            or retry_source.intent_snapshot.get("master_run_basis") != master_run_basis(run)
        ):
            raise ConflictError(
                "The original goal or plan changed before retry",
                details={
                    "code": "MASTER_RUN_CONTROL_FENCED",
                },
            )
        if request.intent == "revise_goal":
            assert revision_target is not None
            current = revision_target[1]
            if current is not None:
                if run.desired_state != "pause":
                    await service.control(
                        operation="pause",
                        run_id=run.id,
                        expected_revision=run.revision,
                        reason="User requested a replacement plan.",
                    )
                turn.plan_revision = current.revision
        elif (
            discussion
            and retry_source is None
            and (
                request.expected_run_revision is not None
                and request.expected_run_revision != run.revision
            )
        ):
            raise ConflictError(
                "The discussion goal changed",
                details={
                    "code": "MASTER_RUN_VERSION_CONFLICT",
                },
            )
        elif not deferred and not goal_allows_text(run, discussion=discussion):
            raise ConflictError(
                "该目标当前不接受新推进", details={"code": "MASTER_RUN_CONTROL_FENCED"}
            )
        turn.master_run_id = run.id
        if request.intent in {"continue_goal", "supplement"} and not deferred and not discussion:
            from app.director.goal_limits import require_agent_goal_capacity

            await require_agent_goal_capacity(session, turn, category="model")
        return run
