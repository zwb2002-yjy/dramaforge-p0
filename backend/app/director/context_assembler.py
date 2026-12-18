"""Assemble Director context and check the turn's admitted inputs."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile
from app.assets.vision_media import resolve_visual_source
from app.contracts.agent import AgentMessage
from app.contracts.production_facts import ShotMediaCandidateReadPort
from app.director import research_discussion
from app.director.agent_admission import goal_allows_text, master_run_basis, stale_question
from app.director.agent_budget import (
    DEFAULT_TOKENS_PER_BYTE,
    estimated_input_limit,
    planned_context_bytes,
)
from app.director.agent_context import DIRECTOR_PROMPT_VERSION, initial_messages, prompt_evidence
from app.director.agent_contracts import (
    AgentRequest,
    AgentUIContext,
    SelectedReference,
)
from app.director.agent_creative_context import load_agent_creative_context
from app.director.agent_facts import (
    has_execution_artifact_receipt,
    project_intent_fact,
    read_director_ledger,
)
from app.director.agent_harness import AgentHalt
from app.director.agent_history import (
    AgentHistory,
    AgentHistoryInvalid,
    HistorySearchInput,
    frozen_history_scan,
    history_scan_groups,
    load_agent_history,
)
from app.director.agent_leases import AgentLease, owns_agent_lease, utc
from app.director.agent_memory import (
    MemorySelection,
    MemorySelectionCache,
    memory_labels,
    memory_message,
    require_same_selection,
    select_memory,
)
from app.director.agent_sessions import AgentSessions
from app.director.agent_sources import (
    AgentSourceBasis,
    merge_source_bases,
    read_source_basis,
    require_source_basis,
)
from app.director.agent_tools import FORMAL_STORY_READ_TOOLS, ToolContext, ToolRegistry
from app.director.asset_sources import ASSET_READ_TOOLS
from app.director.assistant_models import DirectorThread, DirectorToolCall
from app.director.context_calibration import sample_context_calibration
from app.director.creative_capabilities.agent_skills import build_agent_skill_context
from app.director.creative_capabilities.contracts import ContentStage
from app.director.creative_capabilities.skill_library import WORK_METHODS
from app.director.frame_review import frame_review_instruction
from app.director.history_ancestors import include_ancestor_hits
from app.director.history_scope import admission_clock, with_question_sources
from app.director.library_tools import LIBRARY_TOOLS
from app.director.master_run_models import DirectorMasterRun
from app.director.master_runs import (
    can_revise_film_plan,
    latest_pending_film_plan,
    pending_film_basis_matches,
)
from app.director.memory_scope import resolve_focus
from app.director.personal_skill import (
    PERSONAL_SKILL_VERSION,
    DirectorPersonalSkillRead,
    check_turn_personal_skill,
    read_personal_skill,
    require_turn_skill_version,
)
from app.director.runtime.control import database_time
from app.director.task_root import read_task_root
from app.director.text_transport import (
    ResolvedAgentTextModel,
    agent_binding_supports_images,
    director_egress_decision,
    resolve_agent_text_model,
)
from app.director.turn_models import DirectorTurn
from app.director.turn_sources import TurnSources
from app.providers.contracts.text import TextContextContract
from app.shared.errors import AppError, ConflictError, NotFoundError, ValidationAppError
from app.shared.vision import ArtifactVisionInput

if TYPE_CHECKING:
    from app.director.proposal_bridge import FilmPlanBridge


class ContextAssembler:
    def __init__(
        self,
        sessions: AgentSessions,
        sources: TurnSources,
        film: FilmPlanBridge,
        registry: ToolRegistry,
        *,
        shot_media_candidates: Callable[[AsyncSession], ShotMediaCandidateReadPort] | None,
    ) -> None:
        self._sessions = sessions
        self._sources = sources
        self._film = film
        self._registry = registry
        self._shot_media_candidates = shot_media_candidates
        # One Turn guards itself many times; validate its advisory notes once.
        self._memory_cache = MemorySelectionCache()

    async def prepared_snapshot(
        self,
        session: AsyncSession,
        *,
        project: Project,
        thread: DirectorThread,
        request: AgentRequest,
        turn_id: UUID,
        deadline: datetime | None,
        model: ResolvedAgentTextModel | None = None,
        discussion: bool = False,
        admitted_at: datetime | None = None,
        question_turn: DirectorTurn | None = None,
    ) -> tuple[ResolvedAgentTextModel, dict[str, object], AgentHistory]:
        thread_id = thread.id
        # A deferred supplement can start on a different day from the original request.
        if admitted_at is None and request.predecessor_turn_id is not None:
            queued = await session.get(DirectorTurn, turn_id)
            if queued is not None:
                admitted_at = queued.created_at
        admitted_at = utc(admitted_at or datetime.now(UTC)).astimezone(UTC)
        try:
            model = model or await resolve_agent_text_model(session, project=project)
        except AppError as exc:
            # This phase has not created a Turn or submitted any model request.
            exc.details = {**exc.details, "request_accepted": False}
            raise
        profile = await session.scalar(
            select(ProjectCreativeProfile).where(
                ProjectCreativeProfile.project_id == self._sessions.project_id,
            )
        )
        project_intent = project_intent_fact(project)
        ledger = await read_director_ledger(
            session,
            project=project,
            actor_id=self._sessions.actor_id,
            thread_id=thread.id,
        )
        creative_values: dict[str, object] = {}
        if project_intent.intent.audience:
            creative_values["target_audience"] = project_intent.intent.audience
        if project_intent.intent.planned_duration_seconds is not None:
            creative_values["target_duration"] = str(project_intent.intent.planned_duration_seconds)
        required_context = [*creative_values, "project_intent"]
        has_source = request.research_ref is not None or request.knowledge_ref is not None
        if has_source:
            required_context.append("source_material")
        if await has_execution_artifact_receipt(
            session, project_id=project.id, actor_id=self._sessions.actor_id, thread_id=thread.id,
        ):
            required_context.append("execution_receipt")
        if thread.scope_type in {"scene", "shot"}:
            required_context.append("scene_context")
        stage = {
            "story": ContentStage.SCRIPT,
            "scene": ContentStage.STORYBOARD,
            "shot": ContentStage.SHOT,
        }.get(thread.scope_type)
        try:
            skills = build_agent_skill_context(
                selected_skill_ids=profile.selected_skill_ids if profile else [],
                requested_skill_ids=request.skill_ids,
                profile_version=profile.version if profile else None,
                stage=stage,
                project_context=creative_values,
                available_context=required_context,
                work_method_ids=(
                    ["research-source-basis-v1"]
                    if has_source
                    else [method.skill_key for method in WORK_METHODS]
                ),
            )
        except ValueError as exc:
            raise ValidationAppError(
                str(exc),
                details={
                    "code": "DIRECTOR_AGENT_SKILLS_UNAVAILABLE",
                    "request_accepted": False,
                },
            ) from exc
        context = ToolContext.model_validate(
            {
                "actor_id": self._sessions.actor_id,
                "workspace_id": self._sessions.workspace_id,
                "project_id": self._sessions.project_id,
                "turn_id": turn_id,
                "thread_id": thread_id,
                "scope_type": thread.scope_type,
                "scope_entity_id": thread.scope_entity_id,
                "expected_versions": request.expected_versions,
                "goal_planning": request.intent in {"create_goal", "revise_goal"},
                "goal_revision": request.intent == "revise_goal"
                or request.delivered_film_base is not None,
                "typed_result_limits": True,
                "deadline": deadline,
            }
        )
        reader = self._sessions.reader(session)
        if thread.scope_type == "scene":
            await reader.scene(thread.scope_entity_id)
        elif thread.scope_type == "shot":
            await reader.shot(thread.scope_entity_id)
        elif thread.scope_entity_id != self._sessions.project_id:
            raise NotFoundError("Director scope not found")
        if request.ui_context is not None:
            await request.ui_context.validate_scope(
                session,
                project_id=self._sessions.project_id,
                reader=reader,
                scope_type=thread.scope_type,
                scope_entity_id=thread.scope_entity_id,
            )
        creative_state = await load_agent_creative_context(
            session,
            project_id=self._sessions.project_id,
            scope_type=context.scope_type,
            scope_entity_id=context.scope_entity_id,
        )
        model_budget = TextContextContract.model_validate(
            model.resolution.get("text_context_budget") or {},
        )
        input_limit = estimated_input_limit(model_budget)
        calibration = await sample_context_calibration(
            session, project_id=self._sessions.project_id, model_resolution=model.resolution,
            admitted_at=admitted_at,
        )
        tokens_per_byte = (
            DEFAULT_TOKENS_PER_BYTE if calibration is None else calibration.tokens_per_byte
        )
        context_bytes = planned_context_bytes(
            request.limits.context_bytes, input_limit, tokens_per_byte,
        )
        vision_supported = agent_binding_supports_images(model.resolution)
        replay_vision = vision_supported and not request.frame_review
        focus_versions: dict[str, int] = {}
        focus = await resolve_focus(
            reader, project_id=project.id, scope_type=thread.scope_type,
            scope_entity_id=thread.scope_entity_id, ui=request.ui_context,
            requested=request.memory_scope, observed_versions=focus_versions,
        )
        memory = await select_memory(
            session, project=project, actor_id=self._sessions.actor_id, thread_id=thread_id,
            scope_type=thread.scope_type, scope_entity_id=thread.scope_entity_id,
            model_resolution=model.resolution, focus=focus,
            strict_versions=request.question_message_id is not None,
        )
        try:
            history = await self.model_history(
                session,
                project=project, thread_id=thread_id, model_resolution=model.resolution,
                max_turn_groups=history_scan_groups(context_bytes, model_budget, tokens_per_byte),
                replay_vision=replay_vision, memory=memory, question_turn=question_turn,
            )
        except AgentHistoryInvalid as exc:
            raise ValidationAppError(
                "Director conversation history is incomplete",
                details={"code": "AGENT_HISTORY_INVALID"},
            ) from exc
        skill = await read_personal_skill(
            session, project=project, actor_id=self._sessions.actor_id,
        )
        snapshot: dict[str, object] = {
            "intent": request.intent,
            "prompt_version": DIRECTOR_PROMPT_VERSION,
            "prompt": prompt_evidence(),
            **admission_clock(admitted_at, request.utc_offset_minutes),
            **({PERSONAL_SKILL_VERSION: skill.version}
               if skill and skill.status == "active" else {}),
            **({"context_input_limit": input_limit} if input_limit is not None else {}),
            **({"context_calibration": calibration.evidence()} if calibration else {}),
            **({"purpose": "discussion"} if discussion else {}),
            **({"resume_policy": request.resume_policy}
               if request.resume_policy == "auto_on_checkpoint" else {}),
            "skills": skills,
            "tools": [
                s.model_dump(mode="json")
                for s in self._registry.specs(context)
                if (
                    s.risk == "READ"
                    or (not discussion and request.resume_policy == "manual")
                )
                if s.name
                not in {"creative_skill_prepare", "creative_skill_run", "creative_skill_list"}
                or skills.get("skill_guidance")
            ],
            "scope": context.model_dump(mode="json"),
            "history_selection": history.audit,
            **({"history_image_replay": True} if replay_vision else {}),
            "conversation_memory_selection": memory.audit,
            **({"memory_focus_versions": focus_versions} if focus_versions else {}),
            "creative_state": creative_state,
            "project_intent": project_intent.model_dump(mode="json"),
            "director_ledger": ledger.model_dump(mode="json"),
        }
        if request.question_message_id is not None:
            if (
                question_turn is None or question_turn.thread_id != thread_id
                or question_turn.scope_type != thread.scope_type
                or question_turn.scope_entity_id != thread.scope_entity_id
            ):
                raise stale_question()
            snapshot["question_message_id"] = str(request.question_message_id)
            snapshot["question_turn_id"] = str(question_turn.id)
            snapshot["question_source_basis"] = question_turn.response_summary["source_basis"]
        if profile is not None:
            direction = profile.strategy_snapshot.get("creative_direction")
            snapshot["confirmed_direction"] = {
                "profile_id": str(profile.id),
                "profile_version": profile.version,
                "text": direction if isinstance(direction, str) and direction else None,
                "source": "current_explicit_project_direction",
            }
        if request.ui_context is not None:
            snapshot["ui_context"] = request.ui_context.model_dump(mode="json")
        if selected_ref := request.research_ref or request.knowledge_ref:
            try:
                if thread.scope_type != "project":
                    raise ValidationAppError("请在当前项目对话中附上研究")
                basis, _, _ = await research_discussion.read_discussion(
                    session,
                    project,
                    selected_ref,
                    model.resolution,
                    actor_id=self._sessions.actor_id,
                )
                snapshot["research"] = basis
                snapshot["tools"] = [
                    spec.model_dump(mode="json")
                    for spec in self._registry.specs(context)
                    if spec.name
                    in {"creative_skill_prepare", "creative_skill_run", "creative_skill_list"}
                    or (
                        request.intent == "create_goal"
                        and spec.name == "project_delivery_plan_propose"
                    )
                ]
            except AppError as exc:
                exc.details = {**exc.details, "request_accepted": False}
                raise
        if request.media_parts:
            try:
                if not vision_supported:
                    raise ValidationAppError(
                        "所选导演模型不支持图片输入，请选择视觉模型",
                        details={"code": "VISION_MODEL_UNSUPPORTED"},
                    )
                ui = request.ui_context or AgentUIContext()
                related = [r for r in ui.selected_refs if r.kind != "artifact"]
                for part in request.media_parts:
                    await resolve_visual_source(session, self._sessions.project_id, part)
                    if not isinstance(part, ArtifactVisionInput):
                        continue
                    scoped = AgentUIContext(
                        episode_id=ui.episode_id,
                        selected_refs=[
                            *related,
                            SelectedReference(kind="artifact", id=part.artifact_id),
                        ],
                    )
                    await scoped.validate_scope(
                        session,
                        project_id=self._sessions.project_id,
                        reader=reader,
                        scope_type=thread.scope_type,
                        scope_entity_id=thread.scope_entity_id,
                    )
                if request.frame_review:
                    # Only this project/Shot's actual review candidate or Formal media.
                    shot_id = next(ref.id for ref in ui.selected_refs if ref.kind == "shot")
                    shot = await reader.shot(shot_id)
                    part = request.media_parts[0]
                    assert isinstance(part, ArtifactVisionInput)
                    keyframe = part.transform.frame_time_ms is None
                    formal = (
                        shot.formal_keyframe_artifact_id if keyframe
                        else shot.formal_video_artifact_id
                    )
                    if shot.version != request.expected_versions[f"shot:{shot_id}"]:
                        raise ValidationAppError(
                            "镜头已变化，请重新选择审看片段。",
                            details={"code": "FRAME_REVIEW_TARGET_STALE"},
                        )
                    if part.artifact_id != formal and (
                        self._shot_media_candidates is None
                        or not await self._shot_media_candidates(session).is_shot_media_candidate(
                            project_id=project.id, shot_id=shot_id, artifact_id=part.artifact_id,
                            keyframe=keyframe,
                        )
                    ):
                        raise ValidationAppError(
                            "当前画面不是本镜头的审片产物。",
                            details={"code": "FRAME_REVIEW_TARGET_UNAVAILABLE"},
                        )
                    snapshot["frame_review_shot_id"] = str(shot_id)
                    snapshot["tools"] = []
                admission = await director_egress_decision(
                    session, project=project, resolution=model.resolution, vision=True
                )
                if not admission.allowed:
                    raise ValidationAppError(
                        "项目策略禁止将画面发送到所选模型",
                        details={"code": admission.reason_code},
                    )
                snapshot["vision"] = {
                    "parts": [part.model_dump(mode="json") for part in request.media_parts],
                    "egress": admission.evidence(),
                    "source_revisions": await self._sources.vision_revisions(
                        session,
                        request.media_parts,
                    ),
                }
            except AppError as exc:
                exc.details = {**exc.details, "request_accepted": False}
                raise
        return model, snapshot, history

    def execution_context(self, turn: DirectorTurn) -> ToolContext:
        assert turn.thread_id is not None
        scope = turn.intent_snapshot.get("scope")
        return ToolContext.model_validate(
            {
                "actor_id": self._sessions.actor_id,
                "workspace_id": self._sessions.workspace_id,
                "project_id": self._sessions.project_id,
                "turn_id": turn.id,
                "thread_id": turn.thread_id,
                "scope_type": turn.scope_type,
                "scope_entity_id": turn.scope_entity_id,
                "expected_versions": dict(turn.input_versions),
                "goal_planning": isinstance(scope, dict) and scope.get("goal_planning") is True,
                "goal_revision": isinstance(scope, dict) and scope.get("goal_revision") is True,
                "typed_result_limits": isinstance(scope, dict)
                and scope.get("typed_result_limits") is True,
                "deadline": utc(turn.deadline) if turn.deadline is not None else None,
            }
        )

    async def model_history(
        self, session: AsyncSession, *, project: Project, thread_id: UUID,
        model_resolution: dict[str, object], max_turn_groups: int, offset_groups: int = 0,
        search: HistorySearchInput | None = None,
        suppressed_messages: frozenset[UUID] = frozenset(),
        replay_vision: bool = False,
        memory: MemorySelection | None = None,
        question_turn: DirectorTurn | None = None,
        include_ancestors: bool = True,
        source_free_only: bool = False,
    ) -> AgentHistory:
        async def check(basis: AgentSourceBasis) -> None:
            await require_source_basis(
                session, basis=basis, project=project, actor_id=self._sessions.actor_id,
                thread_id=thread_id, model_resolution=model_resolution,
            )

        personal_skill: DirectorPersonalSkillRead | None = None
        personal_skill_checked = False

        async def check_record(turn: DirectorTurn, basis: AgentSourceBasis) -> None:
            nonlocal personal_skill, personal_skill_checked
            if turn.actor_id != self._sessions.actor_id or (memory and not memory.allows(turn)):
                raise ConflictError("History outside current discussion scope")
            if source_free_only and basis.has_sources:
                raise ConflictError("Sourced history stays in its own conversation")
            if with_question_sources(turn, basis) != basis:
                raise stale_question()
            if PERSONAL_SKILL_VERSION in turn.intent_snapshot:
                if not personal_skill_checked:
                    personal_skill = await read_personal_skill(
                        session, project=project, actor_id=self._sessions.actor_id,
                    )
                    personal_skill_checked = True
                require_turn_skill_version(
                    personal_skill, actor_id=self._sessions.actor_id, turn=turn,
                )
            query = select(DirectorToolCall).where(
                DirectorToolCall.turn_id == turn.id, DirectorToolCall.project_id == project.id,
                DirectorToolCall.tool_name.in_(
                    FORMAL_STORY_READ_TOOLS | LIBRARY_TOOLS | ASSET_READ_TOOLS
                    | {"history_search", "director_history_read", "film_materials_list"}
                ),
                DirectorToolCall.status == "completed",
            ).order_by(DirectorToolCall.id).execution_options(yield_per=32)
            records = await session.stream_scalars(query)
            try:
                async for record in records:
                    read_basis = await self._sources.checked_tool_sources(
                        session, project=project, turn=turn, name=record.tool_name,
                        call_id=record.call_id, receipt=record.result,
                    )
                    if (
                        any(origin.formal_read is not None and origin not in basis.origins
                            for origin in read_basis.origins)
                        or any(
                            not basis.includes_library_reference(ref)
                            for ref in read_basis.library_refs
                        )
                        or any(asset not in basis.asset_reads for asset in read_basis.asset_reads)
                        or not set(read_basis.material_reads).issubset(basis.material_reads)
                    ):
                        raise self._sources.unproven_tool_source()
            finally:
                await records.close()

        history = await load_agent_history(
            session, project_id=project.id, thread_id=thread_id,
            max_turn_groups=max_turn_groups, offset_groups=offset_groups,
            model_visible=True, source_check=check, record_check=check_record,
            replay_vision=replay_vision,
            search=search, search_actor_id=self._sessions.actor_id,
            suppressed_messages=suppressed_messages,
        )
        if search is not None and include_ancestors:
            # Ancestor hits are additional evidence, never extra prompt history.
            async def load_ancestor(
                ancestor: DirectorThread, memory: MemorySelection,
            ) -> AgentHistory:
                return await self.model_history(
                    session, project=project, thread_id=ancestor.id,
                    model_resolution=model_resolution, max_turn_groups=12,
                    offset_groups=0, search=search,
                    suppressed_messages=memory.suppressed_message_ids, memory=memory,
                    include_ancestors=False, source_free_only=True,
                )

            history = await include_ancestor_hits(
                session, project=project, actor_id=self._sessions.actor_id,
                current_thread_id=thread_id, search=search, history=history,
                load_history=load_ancestor,
            )
        # A mandatory choice retains its origin even when the prompt scans no history.
        # The same active notes and skill must also be selected for the new turn's guards.
        if question_turn is not None and question_turn.id not in history.selected_turn_ids:
            denied = history.audit.get("denied_model_turn_ids")
            if isinstance(denied, list) and str(question_turn.id) in denied:
                raise stale_question()
            try:
                basis = read_source_basis(question_turn.response_summary.get("source_basis"))
                await check_record(question_turn, basis)
            except AppError as exc:
                raise stale_question() from exc
        return history

    async def task_root(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project,
        memory: MemorySelection,
    ) -> tuple[dict[str, object] | None, AgentSourceBasis]:
        async def check_history(thread_id: UUID, origin: DirectorTurn) -> None:
            # Reuse the complete authorization even outside the history window.
            await self.model_history(
                session, project=project, thread_id=thread_id, max_turn_groups=0,
                model_resolution=dict(turn.model_resolution), memory=memory, question_turn=origin,
            )

        return await read_task_root(
            session, turn=turn, project=project, memory=memory, check_history=check_history,
        )

    async def execution_inputs(
        self,
        session: AsyncSession,
        *,
        turn: DirectorTurn,
        context: ToolContext,
    ) -> tuple[list[AgentMessage], AgentSourceBasis]:
        """Rebuild the exact prompt from the frozen acceptance snapshot."""
        assert turn.thread_id is not None
        message = await self._sessions.user_message(session, turn)
        snapshot = turn.intent_snapshot or {}
        version = snapshot.get("prompt_version")
        if "prompt" in snapshot and snapshot["prompt"] != prompt_evidence():
            raise AgentHalt("context_stale")
        if version is not None and version != DIRECTOR_PROMPT_VERSION:
            raise AgentHalt("context_stale")
        project = await self._sessions.reader(session).project()
        memory = await self.selected_memory(session, turn=turn, project=project)
        try:
            history = await self.model_history(
                session, project=project, thread_id=turn.thread_id,
                memory=memory,
                model_resolution=dict(turn.model_resolution),
                max_turn_groups=frozen_history_scan(snapshot),
                replay_vision=snapshot.get("history_image_replay") is True,
            )
        except AgentHistoryInvalid as exc:
            raise AgentHalt("history_invalid") from exc
        selection = snapshot.get("history_selection")
        if (
            isinstance(selection, dict)
            and selection.get("source_range_hash") != history.source_range_hash
        ):
            raise AgentHalt("context_stale")
        labels = await memory_labels(session, turn=turn, history=history, selected=memory)
        messages = initial_messages(snapshot, context.model_dump(mode="json"), history.time_range)
        root, root_sources = await self.task_root(
            session, turn=turn, project=project, memory=memory,
        )
        if root is not None:
            messages.append(AgentMessage(
                role="system", content=json.dumps({"task_root": root}, ensure_ascii=False),
            ))
        facts: dict[str, object] = {
            key: snapshot[key]
            for key in (
                "project_intent", "confirmed_direction", "goal_state", "director_ledger",
                "pending_film_basis", "film_revision_bases",
            )
            if key in snapshot
        }
        if isinstance(goal_state := facts.get("goal_state"), dict):
            facts["goal_state"] = {**goal_state, "confirmed_objective": None}
        draft, plan_sources = await self._film.inline_draft(
            session, turn=turn, project=project,
        )
        if draft is not None:
            facts["pending_film_draft"] = draft
        if facts:
            messages.append(
                AgentMessage(
                    role="system",
                    content=json.dumps(
                        {
                            "recorded_facts": facts,
                            **({"prompt_version": version} if version is not None else {}),
                            "instruction": "These read-only snapshots grant no actions. "
                            "Read current goal state and receipts before describing progress.",
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        if history.history_notice is not None:
            messages.append(history.history_notice)
        if history.legacy_advisory is not None:
            messages.append(history.legacy_advisory)
        if "conversation_memory_selection" in snapshot:
            messages.append(memory_message(memory, labels))
        skill = await self.selected_personal_skill(session, turn=turn, project=project)
        if skill is not None:
            messages.append(skill.prompt())
        if snapshot.get("ui_context"):
            messages.append(
                AgentMessage(
                    role="system",
                    content=json.dumps(
                        {
                            "selected_context": snapshot["ui_context"],
                            "media_attached": bool(snapshot.get("vision")),
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        if snapshot.get("frame_review_shot_id"):
            try:
                vision = snapshot.get("vision")
                parts = vision.get("parts") if isinstance(vision, dict) else None
                if not isinstance(parts, list) or not parts:
                    raise ValueError("No review evidence")
                frames = [ArtifactVisionInput.model_validate(raw) for raw in parts]
            except (KeyError, TypeError, ValueError) as exc:
                raise AgentHalt("context_stale") from exc
            messages.append(AgentMessage(role="system", content=frame_review_instruction(frames)))
        messages.extend(history.messages)
        messages.append(AgentMessage(role="user", content=message.content))
        try:
            sources = merge_source_bases(
                history.source_basis, plan_sources, memory.sources, root_sources,
            )
            return messages, with_question_sources(turn, sources)
        except AppError as exc:
            raise AgentHalt("context_stale") from exc

    async def selected_personal_skill(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project,
    ) -> DirectorPersonalSkillRead | None:
        try:
            return await check_turn_personal_skill(
                session, project=project, actor_id=self._sessions.actor_id, turn=turn,
            )
        except ConflictError as exc:
            raise AgentHalt("context_stale") from exc

    async def selected_memory(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project,
    ) -> MemorySelection:
        if "conversation_memory_selection" not in turn.intent_snapshot or turn.thread_id is None:
            return MemorySelection(None, None, ())
        try:
            request = AgentRequest.from_stored(turn.request_summary["request"])
            focus = await resolve_focus(
                self._sessions.reader(session), project_id=project.id, scope_type=turn.scope_type,
                scope_entity_id=turn.scope_entity_id, ui=request.ui_context,
                requested=request.memory_scope,
            )
            # A choice quotes a prior answer. Even a local preference can become
            # version-stale while this reply is in flight, without another chat turn.
            cache = self._memory_cache
            if request.question_message_id is not None:
                cache = MemorySelectionCache()
            selected = await cache.select(
                session, turn_id=turn.id, project=project, actor_id=self._sessions.actor_id,
                thread_id=turn.thread_id, scope_type=turn.scope_type,
                scope_entity_id=turn.scope_entity_id,
                model_resolution=dict(turn.model_resolution), focus=focus,
            )
            require_same_selection(turn.intent_snapshot["conversation_memory_selection"], selected)
        except (AppError, ValueError, KeyError) as exc:
            raise AgentHalt("context_stale") from exc
        return selected

    async def guard_creative_sources(self, session: AsyncSession, turn: DirectorTurn) -> None:
        """Recheck scoped creative facts while the harness is still producing an answer."""
        creative = turn.intent_snapshot.get("creative_state")
        sources = creative.get("adopted_sources") if isinstance(creative, dict) else None
        if not isinstance(sources, list):
            return
        reader = self._sessions.reader(session)
        for source in sources:
            if not isinstance(source, dict) or source.get("available") is not True:
                continue
            kind = source["source_type"]
            if kind not in {"scene", "shot"}:
                raise AgentHalt("context_stale")
            try:
                target = UUID(source["source_id"])
                row = await reader.scene(target) if kind == "scene" else await reader.shot(target)
            except (AppError, ValueError) as exc:
                raise AgentHalt("context_stale") from exc
            if row.version != source["source_version"]:
                raise AgentHalt("context_stale")

    async def require_active_sources(
        self, session: AsyncSession, *, turn: DirectorTurn, project: Project,
    ) -> None:
        # Before the first invocation there is no response summary basis yet. A choice
        # already carries the original answer's sources, independent of history fitting.
        basis = (
            read_source_basis(turn.response_summary["source_basis"])
            if "source_basis" in turn.response_summary else AgentSourceBasis()
        )
        basis = with_question_sources(turn, basis)
        if not basis.has_sources:
            return
        admission = await director_egress_decision(
            session, project=project, resolution=dict(turn.model_resolution),
            vision=any(source.kind == "vision" for source in basis.origins),
        )
        if not admission.allowed:
            raise AgentHalt("context_stale")
        await self._sources.check_turn_sources(
            session, turn=turn, project=project, basis=basis,
            external_processing=admission.processing_location != "local",
        )

    async def guard(
        self, session: AsyncSession, turn_id: UUID, lease: AgentLease,
    ) -> DirectorTurn:
        lease.check_heartbeat()
        run = None
        if lease.runtime is not None:
            await session.scalar(select(Project.id).where(
                Project.id == self._sessions.project_id,
            ).with_for_update())
            run = await session.scalar(
                select(DirectorMasterRun)
                .join(DirectorTurn, DirectorTurn.master_run_id == DirectorMasterRun.id)
                .where(
                    DirectorTurn.id == turn_id,
                    DirectorMasterRun.project_id == self._sessions.project_id,
                )
                .with_for_update(of=DirectorMasterRun)
            )
        turn = await self._sessions.turn(session, turn_id)
        if turn.stop_requested_at is not None or turn.status == "cancelled":
            raise AgentHalt("cancelled")
        if turn.status == "stale":
            raise AgentHalt("context_stale")
        if not await owns_agent_lease(session, turn, lease):
            raise AgentHalt("lease_lost")
        current_time = await database_time(session)
        if turn.deadline is None or utc(turn.deadline) <= current_time:
            raise AgentHalt("deadline_exceeded")
        revising = turn.intent_snapshot.get("intent") == "revise_goal"
        discussing = turn.intent_snapshot.get("purpose") == "discussion"
        if (
            lease.runtime is not None
            and turn.master_run_id is not None
            and (
                run is None
                or (
                    not can_revise_film_plan(run)
                    if revising
                    else not goal_allows_text(run, discussion=discussing)
                )
                or (
                    not discussing
                    and run.deadline_at is not None
                    and utc(run.deadline_at) <= current_time
                )
                or turn.intent_snapshot.get("master_run_basis") != master_run_basis(run)
            )
        ):
            raise AgentHalt("context_stale")
        if lease.runtime is not None and (revising or "pending_film_basis" in turn.intent_snapshot):
            if run is None or "pending_film_basis" not in turn.intent_snapshot:
                raise AgentHalt("context_stale")
            if revising and not isinstance(turn.intent_snapshot.get("film_revision_bases"), list):
                raise AgentHalt("context_stale")
            pending = await latest_pending_film_plan(session, run)
            if not pending_film_basis_matches(turn, run, pending):
                raise AgentHalt("context_stale")
        project = await self._sessions.reader(session).project()
        await self.selected_personal_skill(session, turn=turn, project=project)
        await self.selected_memory(session, turn=turn, project=project)
        # The provider may finish after a grant was withdrawn. The invocation still
        # owns that response, but no later tool, proposal or message may consume it.
        try:
            if raw := turn.intent_snapshot.get("frame_review_shot_id"):
                shot = await self._sessions.reader(session).shot(UUID(str(raw)))
                if shot.version != turn.input_versions.get(f"shot:{shot.id}"):
                    raise AgentHalt("context_stale")
            await self.require_active_sources(session, turn=turn, project=project)
        except AppError as exc:
            raise AgentHalt("context_stale") from exc
        return turn
