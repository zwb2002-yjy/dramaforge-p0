"""P7-07 Proposal partial apply service (03 §67).

Applies only the accepted proposal items via the typed command registry and
records per-item status. Rejected items are never executed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.contracts.director_shot_batch import SHOT_BATCH_SCHEMA, FrozenShotBatch, ShotBatchApproval
from app.contracts.domain_events import DeliveryFactsChanged, ProposalDecided
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import ProductionFilmPort
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.plan_retirement import is_retired_film_story_proposal, retired_film_plan
from app.director.proposal_commands import (
    FORMAL_STORY_TEXT_COMMANDS,
    ProposalCommandError,
    ProposalCommandRegistry,
)
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.story_cast_apply import StoryCastApply, begin_story_cast_apply
from app.director.story_cast_setup import STORY_CAST_COMMANDS, STORY_CAST_FIELD, FrozenStoryCast
from app.director.story_expression import (
    authorize_expression_apply,
    expression_receipt,
    read_expression_apply_document,
    text_hash,
)
from app.director.story_proposal import OWNER_STORY_DRAFT_EVENT
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.production.application.events import append_production_notice
from app.shared.errors import AppError, ConflictError, ValidationAppError
from app.shared.story_expression import (
    STORY_EXPRESSIONS_ITEM,
    StoryExpressionItem,
    StoryExpressionReceipt,
)
from app.shared.story_provenance import (
    STORY_CONTENT_AUTHORED_EVENT,
    STORY_CONTENT_GENERATED_EVENT,
    StoryAuthoredReceipt,
    StoryEntityVersion,
    StoryGeneratedReceipt,
)

_PLAN_APPLY_COMMAND = "director.master_run_plan_apply"
_PLAN_APPLY_CHOICE = "director.plan_apply_choice"


class ProposalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: UUID
    decision: str = Field(pattern="^(accepted|rejected)$")


class PartialApplyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decisions: list[ProposalDecision] = Field(min_length=1)
    continue_after_apply: StrictBool = False
    shot_batch_approval: ShotBatchApproval | None = None


class PartialApplyResult(BaseModel):
    accepted: list[UUID] = Field(default_factory=list)
    rejected: list[UUID] = Field(default_factory=list)
    failed: list[dict[str, object]] = Field(default_factory=list)


@dataclass(frozen=True)
class _OwnerStoryOrigin:
    request_fingerprint: str


@dataclass(frozen=True)
class _GeneratedStoryOrigin:
    turn_id: UUID | None


class ProposalService:
    def __init__(
        self, session: AsyncSession, *, actor: User,
        film_production: ProductionFilmPort | None = None,
        run_production: ProductionRunPort | None = None,
        planned_story_execution: PlannedExecution | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._film_production = film_production
        self._run_production = run_production
        self._planned_story_execution = planned_story_execution

    async def _require_same_plan_choice(self, item: DirectorProposalItem, requested: bool) -> None:
        choices = list(await self._session.scalars(select(EventLog).where(
            EventLog.project_id == item.project_id, EventLog.actor_id == self._actor.id,
            EventLog.aggregate_type == "proposal_item",
            EventLog.aggregate_id == item.id, EventLog.event_type == _PLAN_APPLY_CHOICE,
        ).limit(2)))
        if not choices and not requested:
            return
        if len(choices) != 1 or choices[0].schema_version != 1 or choices[0].payload != {
            "plan_id": item.payload.get("plan_id"), "plan_hash": item.payload.get("plan_hash"),
            "continue_after_apply": requested,
        }:
            raise ConflictError(
                "此计划已按原确认选项处理。", details={"code": "PLAN_APPLY_CHOICE_CONFLICT"},
            )

    async def _require_shot_batch_approval(
        self, item: DirectorProposalItem, approval: ShotBatchApproval | None,
    ) -> None:
        plan = await self._session.scalar(select(DirectorMasterRunPlan).where(
            DirectorMasterRunPlan.project_id == item.project_id,
            DirectorMasterRunPlan.decision_ref == item.id,
        ))
        if plan is None or plan.schema_version != SHOT_BATCH_SCHEMA:
            if approval is not None:
                raise ValidationAppError("批量授权必须对应一项镜头制作计划。")
            return
        selection = FrozenShotBatch.model_validate(plan.plan_data["shot_batch"]).selection
        if approval is None or (
            approval.plan_hash != plan.plan_hash
            or approval.max_provider_calls != selection.max_provider_calls
            or self._planned_story_execution is not None
        ):
            raise ConflictError(
                "请核对当前镜头预览和供应商操作数后再确认。",
                details={"code": "SHOT_BATCH_APPROVAL_MISMATCH"},
            )

    def _record_plan_choice(self, item: DirectorProposalItem, requested: bool) -> None:
        self._session.add(EventLog(
            project_id=item.project_id, actor_id=self._actor.id, aggregate_type="proposal_item",
            aggregate_id=item.id, event_type=_PLAN_APPLY_CHOICE, schema_version=1,
            payload={
                "plan_id": item.payload.get("plan_id"), "plan_hash": item.payload.get("plan_hash"),
                "continue_after_apply": requested,
            },
        ))

    async def _story_origin(
        self, proposal: DirectorProposal,
    ) -> _OwnerStoryOrigin | _GeneratedStoryOrigin | None:
        turns = list(await self._session.scalars(select(DirectorTurn.id).where(
            DirectorTurn.project_id == proposal.project_id,
            DirectorTurn.actor_id == proposal.created_by,
            DirectorTurn.proposal_id == proposal.id,
        ).limit(2)))
        if turns:
            return _GeneratedStoryOrigin(turn_id=turns[0] if len(turns) == 1 else None)
        if proposal.created_by != self._actor.id:
            return None
        records = list(await self._session.scalars(select(EventLog).where(
            EventLog.project_id == proposal.project_id,
            EventLog.actor_id == self._actor.id,
            EventLog.aggregate_type == "proposal",
            EventLog.aggregate_id == proposal.id,
            EventLog.event_type == OWNER_STORY_DRAFT_EVENT,
            EventLog.schema_version == 1,
        ).limit(2)))
        if len(records) != 1:
            return None
        draft = records[0].payload
        fingerprint, content = draft.get("request_fingerprint"), draft.get("draft_hash")
        if (
            isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            and isinstance(content, str) and re.fullmatch(r"[0-9a-f]{64}", content)
        ):
            return _OwnerStoryOrigin(request_fingerprint=fingerprint)
        return None

    def _record_story_write(
        self, *, origin: _OwnerStoryOrigin | _GeneratedStoryOrigin,
        item: DirectorProposalItem, target: Episode | Scene | Shot,
        expressions: StoryExpressionReceipt | None = None,
    ) -> None:
        identity = StoryEntityVersion(
            kind="episode" if isinstance(target, Episode)
            else "scene" if isinstance(target, Scene) else "shot",
            id=target.id, version=target.version,
        )
        if isinstance(origin, _GeneratedStoryOrigin):
            payload = StoryGeneratedReceipt(
                target=identity, proposal_id=item.proposal_id, proposal_item_id=item.id,
                source_turn_id=origin.turn_id, expressions=expressions,
            ).model_dump(mode="json")
            event = STORY_CONTENT_GENERATED_EVENT
        elif (
            item.command in {"story.upsert_episode", "story.upsert_scene", "story.upsert_shot"}
            and target.version == 1 and item.expected_target_version is None
            and item.payload.get("_story_request_fingerprint") == origin.request_fingerprint
        ):
            payload = StoryAuthoredReceipt(
                operation="manual_story_apply", target=identity,
                input_hash=origin.request_fingerprint,
                proposal_id=item.proposal_id, proposal_item_id=item.id,
            ).model_dump(mode="json")
            event = STORY_CONTENT_AUTHORED_EVENT
        else:
            return
        self._session.add(EventLog(
            project_id=item.project_id, actor_id=self._actor.id,
            aggregate_type=identity.kind, aggregate_id=identity.id,
            event_type=event, schema_version=1, payload=payload,
        ))

    async def _require_expression_document_basis(
        self, project: Project, turn_id: UUID, document: DirectorProposalItem,
        items: tuple[DirectorProposalItem, ...],
    ) -> None:
        try:
            evidence = tuple(
                StoryExpressionItem.model_validate(item.payload[STORY_EXPRESSIONS_ITEM])
                for item in items
            )
            raw = document.payload.get("raw_text")
            digest = document.payload.get("content_hash")
            if not isinstance(raw, str) or text_hash(raw) != digest or any(
                proof.document_hash != digest for proof in evidence
            ):
                raise ProposalCommandError("剧本已与提案中冻结的表达点不符。")
            await authorize_expression_apply(
                self._session, project=project, actor=self._actor,
                proposal_id=document.proposal_id, turn_id=turn_id, evidence=evidence,
            )
        except ValidationError as exc:
            raise ProposalCommandError("无法核对提案中冻结的表达点。") from exc
        except AppError as exc:
            raise ProposalCommandError(str(exc), details=exc.details) from exc

    async def partial_apply(
        self,
        *,
        project: Project,
        proposal_id: UUID,
        apply_input: PartialApplyInput,
    ) -> PartialApplyResult:
        # Accepted commands may create project-keyed facts after editing a
        # target. Keep the common lock order Project -> proposal -> target.
        await self._session.scalar(
            select(Project.id).where(Project.id == project.id).with_for_update()
        )
        proposal = await self._session.scalar(
            select(DirectorProposal).where(
                DirectorProposal.id == proposal_id,
                DirectorProposal.project_id == project.id,
            ).with_for_update().execution_options(populate_existing=True)
        )
        if proposal is None:
            raise ValidationAppError(
                "proposal not found", details={"code": "PROPOSAL_NOT_FOUND"}
            )
        items = (
            await self._session.execute(
                select(DirectorProposalItem).where(
                    DirectorProposalItem.proposal_id == proposal.id,
                    DirectorProposalItem.project_id == project.id,
                ).with_for_update().execution_options(populate_existing=True)
            )
        ).scalars().all()
        cast_items = [item for item in items if STORY_CAST_FIELD in item.payload]
        if not cast_items:
            return await self._apply_locked_items(project, proposal, items, apply_input)
        if len(cast_items) != 1 or cast_items[0].command != "story.set_script_document":
            raise ValidationAppError("无法核对人物和故事提案。")
        ids = [decision.item_id for decision in apply_input.decisions]
        if (
            len(ids) != len(items) or set(ids) != {item.id for item in items}
            or len({decision.decision for decision in apply_input.decisions}) != 1
            or self._planned_story_execution is not None
            or any(item.command not in STORY_CAST_COMMANDS
                   or item.payload.get("action") != "create" for item in items)
        ):
            raise ValidationAppError(
                "请整组确认或拒绝这份人物和故事，不可只保存一部分。",
                details={"code": "STORY_CAST_REQUIRES_WHOLE_DECISION"},
            )
        decisions = {decision.item_id: decision for decision in apply_input.decisions}
        order: dict[UUID, int] = {}
        for item in items:
            position = item.payload.get("sort_order")
            if type(position) is not int:
                raise ValidationAppError("人物故事的采用顺序无法核对。")
            order[item.id] = position
        if set(order.values()) != set(range(len(items))):
            raise ValidationAppError("人物故事的采用顺序无法核对。")
        ordered = sorted(items, key=lambda item: order[item.id])
        ordered_input = apply_input.model_copy(update={
            "decisions": [decisions[item.id] for item in ordered],
        })
        async with self._session.begin_nested():
            result = await self._apply_locked_items(
                project, proposal, items, ordered_input, cast_document=cast_items[0],
            )
            if result.failed:
                raise ConflictError(
                    "人物和故事未完整采用，没有保存其中任何一项。",
                    details={"code": "STORY_CAST_NOT_APPLIED", "failed": result.failed},
                )
        return result

    async def _apply_locked_items(
        self, project: Project, proposal: DirectorProposal, items: Sequence[DirectorProposalItem],
        apply_input: PartialApplyInput, *, cast_document: DirectorProposalItem | None = None,
    ) -> PartialApplyResult:
        by_id = {item.id: item for item in items}
        requested_ids = [decision.item_id for decision in apply_input.decisions]
        if len(requested_ids) != len(set(requested_ids)):
            raise ValidationAppError(
                "Each proposal item must have one decision",
                details={"code": "PROPOSAL_DUPLICATE_DECISION"},
            )
        if apply_input.shot_batch_approval is not None and (
            len(apply_input.decisions) != 1 or apply_input.decisions[0].decision != "accepted"
            or (batch_item := by_id.get(requested_ids[0])) is None
            or batch_item.command != _PLAN_APPLY_COMMAND
        ):
            raise ValidationAppError("批量授权必须只接受一项镜头制作计划。")
        for decision in apply_input.decisions:
            item_to_check = by_id.get(decision.item_id)
            if (decision.decision == "accepted" and item_to_check is not None
                    and item_to_check.command == _PLAN_APPLY_COMMAND):
                await self._require_shot_batch_approval(
                    item_to_check, apply_input.shot_batch_approval,
                )
        if apply_input.continue_after_apply and (
            len(apply_input.decisions) != 1
            or apply_input.decisions[0].decision != "accepted"
            or (plan_item := by_id.get(requested_ids[0])) is None
            or plan_item.command != _PLAN_APPLY_COMMAND
            or self._planned_story_execution is not None
        ):
            raise ValidationAppError(
                "确认并继续必须只接受一项明确的成片计划。",
                details={"code": "PLAN_APPLY_CHOICE_SCOPE"},
            )
        registry = ProposalCommandRegistry(
            self._session, actor_id=self._actor.id, film_production=self._film_production,
            run_production=self._run_production,
            planned_story_execution=self._planned_story_execution,
        )
        result = PartialApplyResult()
        historical_story = any(item.command.startswith("story.") for item in items) and (
            await is_retired_film_story_proposal(
                self._session, project_id=project.id, proposal_id=proposal.id,
            )
        )
        story_origin = (
            await self._story_origin(proposal)
            if not historical_story and any(
                decision.decision == "accepted" and (selected := by_id.get(decision.item_id))
                is not None and selected.status == "pending"
                and selected.command in FORMAL_STORY_TEXT_COMMANDS
                for decision in apply_input.decisions
            )
            else None
        )
        cast_apply: StoryCastApply | None = None
        if cast_document is not None and (
            apply_input.decisions[0].decision == "accepted"
            and any(item.status == "pending" for item in items)
        ):
            if (
                not all(item.status == "pending" for item in items)
                or not isinstance(story_origin, _GeneratedStoryOrigin)
                or story_origin.turn_id is None
            ):
                raise ConflictError("无法核对人物故事的原导演轮次或完整确认。")
            try:
                frozen = FrozenStoryCast.model_validate(cast_document.payload[STORY_CAST_FIELD])
            except ValidationError as exc:
                raise ValidationAppError("人物故事缺少已冻结的角色分配。") from exc
            cast_apply = await begin_story_cast_apply(
                self._session, project=project, actor=self._actor, proposal=proposal,
                document=cast_document, frozen=frozen, source_turn_id=story_origin.turn_id,
            )
        expression_items = tuple(
            item for item in items if STORY_EXPRESSIONS_ITEM in item.payload
        )
        changed = False
        delivery_changed = False
        for decision in apply_input.decisions:
            item = by_id.get(decision.item_id)
            if item is None:
                result.failed.append({"item_id": str(decision.item_id), "error": "unknown item"})
                continue
            if item.status != "pending":
                if item.status == decision.decision:
                    if item.status == "accepted" and item.command == _PLAN_APPLY_COMMAND:
                        await self._require_same_plan_choice(item, apply_input.continue_after_apply)
                    decided = result.accepted if item.status == "accepted" else result.rejected
                    decided.append(item.id)
                else:
                    message = "item is stale" if item.status == "stale" else "item already decided"
                    result.failed.append({"item_id": str(item.id), "error": message})
                continue
            if historical_story:
                error = retired_film_plan()
                result.failed.append({
                    "item_id": str(item.id), "error": str(error), "code": error.details["code"],
                })
                continue
            changed = True
            if decision.decision == "rejected":
                item.status = "rejected"
                item.decided_at = datetime.now(UTC)
                result.rejected.append(item.id)
                continue
            # accepted: execute via the typed command registry only
            recorded_expressions = None
            try:
                if item.command == "story.set_script_document" and expression_items:
                    if (
                        not isinstance(story_origin, _GeneratedStoryOrigin)
                        or not story_origin.turn_id
                    ):
                        raise ProposalCommandError("带出处的剧本缺少原编剧轮次。")
                    await self._require_expression_document_basis(
                        project, story_origin.turn_id, item, expression_items,
                    )
                if STORY_EXPRESSIONS_ITEM in item.payload:
                    if (
                        not isinstance(story_origin, _GeneratedStoryOrigin)
                        or not story_origin.turn_id
                    ):
                        raise ProposalCommandError("带出处的镜头缺少原编剧轮次。")
                    try:
                        async with self._session.begin_nested():
                            evidence = StoryExpressionItem.model_validate(
                                item.payload[STORY_EXPRESSIONS_ITEM],
                            )
                            document = await read_expression_apply_document(
                                self._session, project=project, actor=self._actor,
                                proposal_id=proposal.id, turn_id=story_origin.turn_id,
                                evidence=evidence,
                            )
                            target = await registry.apply(
                                project_id=project.id, command=item.command, payload=item.payload,
                                expected_target_version=item.expected_target_version,
                                selected_item_id=item.id,
                            )
                            if not isinstance(target, Shot):
                                raise ProposalCommandError("无法核对实际采用的出处镜头。")
                            recorded_expressions = await expression_receipt(
                                self._session, document, target, evidence,
                            )
                    except ProposalCommandError:
                        raise
                    except ValidationError as exc:
                        raise ProposalCommandError("无法核对提案中冻结的表达点。") from exc
                    except AppError as exc:
                        raise ProposalCommandError(str(exc), details=exc.details) from exc
                else:
                    target = await registry.apply(
                        project_id=project.id,
                        command=item.command,
                        payload=item.payload,
                        expected_target_version=item.expected_target_version,
                        selected_item_id=item.id,
                        continue_after_apply=apply_input.continue_after_apply,
                    )
            except ProposalCommandError as exc:
                if exc.details.get("code") == "PROPOSAL_STALE":
                    item.status = "stale"
                    item.decided_at = datetime.now(UTC)
                failure: dict[str, object] = {"item_id": str(item.id), "error": str(exc)}
                if exc.details.get("code"):
                    failure["code"] = exc.details["code"]
                result.failed.append(failure)
                continue
            if cast_apply is not None and isinstance(target, Shot):
                cast_apply.bind(item, target)
            item.status = "accepted"
            item.decided_at = datetime.now(UTC)
            if item.command == _PLAN_APPLY_COMMAND:
                self._record_plan_choice(item, apply_input.continue_after_apply)
            if story_origin is not None and isinstance(target, Episode | Scene | Shot):
                self._record_story_write(
                    origin=story_origin, item=item, target=target, expressions=recorded_expressions,
                )
            result.accepted.append(item.id)
            delivery_changed |= item.command.startswith("story.")

        if changed:
            pending_items = [it for it in items if it.status == "pending"]
            if not pending_items:
                has_accepted = any(item.status == "accepted" for item in items)
                proposal.status = "applied" if has_accepted else "decided"
                proposal.decided_at = datetime.now(UTC)
                await self._session.flush()
                await append_production_notice(
                    self._session, project_id=project.id, actor_id=self._actor.id,
                    notice=ProposalDecided(proposal_id=proposal.id),
                )
            else:
                await self._session.flush()
        if cast_apply is not None and not result.failed:
            await cast_apply.record(
                self._session, project_id=project.id, actor_id=self._actor.id,
                proposal_id=proposal.id,
            )
        if delivery_changed:
            await append_production_notice(
                self._session, project_id=project.id, actor_id=self._actor.id,
                notice=DeliveryFactsChanged(project_id=project.id),
            )
        return result
