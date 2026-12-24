"""Durable turn lifecycle for Director text: persist, await, stale, fail and restore."""

from __future__ import annotations

import hashlib
from uuid import UUID

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.text_evidence import (
    DirectorInvocationEvidence,
    StructuredDirectorTextResult,
    _aggregate_usage,
    _bounded_error,
    _error_code,
    _evidence_reported_cost,
    _reported_cost,
    _safe_json,
    _turn_source_evidence,
    content_hash,
)
from app.director.turn_models import DirectorTurn
from app.director.turn_service import ACTIVE_TURN_STATUSES, DirectorTurnService
from app.providers.contracts.common import (
    GenerationStatus,
    ProviderCreateResult,
)
from app.providers.model_profiles.slots import ModelSlot
from app.shared.errors import ConflictError, ValidationAppError


class TextTurnLifecycle:
    """Owns the persisted turn state transitions for one text runtime."""

    def __init__(self, session: AsyncSession, turns: DirectorTurnService) -> None:
        self._session = session
        self._turns = turns

    async def _persist_verified_result[OutputT: BaseModel](
        self,
        *,
        turn: DirectorTurn,
        value: OutputT,
        attempts: list[dict[str, object]],
        schema_repair_count: int,
        turn_created: bool,
    ) -> StructuredDirectorTextResult[OutputT]:
        output_snapshot = value.model_dump(mode="json")
        output_fingerprint = content_hash(output_snapshot)
        provider_cost, cost_status = _reported_cost(attempts)
        actual_model = next(
            (
                str(attempt["actual_model"])
                for attempt in reversed(attempts)
                if attempt.get("actual_model")
            ),
            None,
        )
        request_id = next(
            (
                str(attempt["provider_request_id"])
                for attempt in attempts
                if attempt.get("provider_request_id")
            ),
            None,
        )
        evidence_patch: dict[str, object] = {
            "transport_record_id": request_id,
            "transport_status": "succeeded",
            "response_summary": {
                **_turn_source_evidence(turn),
                "output_hash": output_fingerprint,
                "actual_model": actual_model,
                "attempts": attempts,
            },
            "token_usage": _aggregate_usage(attempts),
            "provider_cost": provider_cost,
            "cost_status": cost_status,
            "output_hash": output_fingerprint,
            "output_snapshot": output_snapshot,
            "schema_repair_count": schema_repair_count,
            "wait_reason": "version_recheck",
        }
        try:
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=("thinking",),
                target_status="thinking",
                updates=evidence_patch,
            )
        except ConflictError:
            # A concurrent user stop/manual edit wins the decision state, but
            # the already-returned model evidence is still recorded without
            # reviving the turn or applying its output.
            if turn.status not in {"cancelled", "stale"}:
                raise
            terminal_status = turn.status
            evidence_patch.pop("wait_reason", None)
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=(terminal_status,),
                target_status=terminal_status,
                updates=evidence_patch,
            )
            await self._commit_and_restore_scope(turn)
            raise ConflictError(
                "Director turn stopped while the text model was running",
                details={
                    "code": "DIRECTOR_TURN_STOPPED",
                    "turn_id": str(turn.id),
                    "status": terminal_status,
                },
            ) from None
        from app.director.runtime.control import DirectorRuntimeControlService
        from app.director.runtime.versions import WORKFLOW_STEPS, bound_state, engine_version

        binding = WORKFLOW_STEPS if turn.runtime_execution_id is None else bound_state(turn)
        await DirectorRuntimeControlService(self._session).bind(
            project_id=turn.project_id,
            turn_id=turn.id,
            engine_version=engine_version(binding),
            state_schema_version=binding,
        )
        await self._commit_and_restore_scope(turn)
        return StructuredDirectorTextResult(
            value=value,
            turn=turn,
            evidence=self._evidence(turn),
            turn_created=turn_created,
        )


    async def mark_awaiting_user(
        self,
        turn: DirectorTurn,
        *,
        proposal_id: UUID | None = None,
        allow_rejected_context_retry: bool = False,
    ) -> None:
        if not allow_rejected_context_retry:
            try:
                await self._turns.assert_context_not_rejected(
                    project_id=turn.project_id,
                    context_hash=turn.context_hash,
                )
            except ConflictError:
                await self.mark_stale(turn, reason="The user rejected this suggestion context.")
                raise
        if turn.status == "awaiting_user" and (
            proposal_id is None or proposal_id == turn.proposal_id
        ):
            return
        updates: dict[str, object] = {"wait_reason": "proposal_decision"}
        if proposal_id is not None:
            updates["proposal_id"] = proposal_id
        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=("thinking",),
            target_status="awaiting_user",
            updates=updates,
        )
        await self._commit_and_restore_scope(turn)


    async def mark_stale(self, turn: DirectorTurn, *, reason: str) -> None:
        if turn.status == "stale":
            return
        if turn.status not in ACTIVE_TURN_STATUSES:
            return
        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=tuple(ACTIVE_TURN_STATUSES),
            target_status="stale",
            updates={"wait_reason": "context_changed", "last_error": reason},
        )
        await self._commit_and_restore_scope(turn)


    async def mark_failed(
        self,
        turn: DirectorTurn,
        *,
        reason: str,
        wait_reason: str = "output_invalid",
    ) -> None:
        if turn.status not in ACTIVE_TURN_STATUSES:
            return
        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=tuple(ACTIVE_TURN_STATUSES),
            target_status="failed",
            updates={"wait_reason": wait_reason, "last_error": reason},
        )
        await self._commit_and_restore_scope(turn)


    async def _commit_and_restore_scope(self, turn: DirectorTurn) -> None:
        """Commit durable evidence and recheck the turn's project ownership."""

        await self._session.commit()
        await select_access_scope(
            self._session,
            user_id=turn.actor_id,
            workspace_id=turn.workspace_id,
            project_id=turn.project_id,
        )


    @staticmethod
    def _record_attempt(
        attempts: list[dict[str, object]],
        *,
        result: ProviderCreateResult,
        purpose: str,
    ) -> str:
        metadata = result.provider_metadata
        text = str(metadata.get("text") or "")
        provider_cost = metadata.get("litellm_response_cost")
        if provider_cost is None:
            provider_cost = metadata.get("litellm_response_cost_original")
        attempt: dict[str, object] = {
            "attempt_no": len(attempts) + 1,
            "purpose": purpose,
            "status": str(result.status),
            "provider_request_id": metadata.get("request_id"),
            # The pinned Proxy rewrites response.model to the requested alias.
            # Only its deployment-model header identifies the reported upstream.
            "actual_model": metadata.get("litellm_model_name"),
            "usage": _safe_json(metadata.get("usage") or {}),
            "provider_cost": _safe_json(provider_cost),
            "output_text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "error_code": metadata.get("error_code"),
            "df_proxy_transport_attempts": metadata.get("df_proxy_transport_attempts"),
            "df_proxy_failure_phase": metadata.get("df_proxy_failure_phase"),
        }
        attempts.append(attempt)
        return text


    @staticmethod
    def _require_success(
        result: ProviderCreateResult,
        *,
        turn: DirectorTurn,
        attempts: list[dict[str, object]],
    ) -> None:
        if result.status == GenerationStatus.SUCCEEDED:
            return
        metadata = result.provider_metadata
        if result.status == GenerationStatus.SUBMIT_UNKNOWN:
            raise ValidationAppError(
                "Director text submission result is unknown; no automatic retry was made",
                details={
                    "code": "DIRECTOR_TEXT_CALL_UNKNOWN",
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                    "attempts": len(attempts),
                },
            )
        raise ValidationAppError(
            "Director text model call failed",
            details={
                "code": "DIRECTOR_TEXT_CALL_FAILED",
                "provider_error_code": str(metadata.get("error_code") or "unknown"),
                "manual_ok": True,
                "turn_id": str(turn.id),
                "attempts": len(attempts),
            },
        )


    async def _fail_turn(
        self,
        *,
        turn: DirectorTurn,
        attempts: list[dict[str, object]],
        exc: Exception,
        schema_repair_count: int,
    ) -> None:
        provider_cost, cost_status = _reported_cost(attempts)
        transport_status = (
            "unknown_submission" if _error_code(exc) == "DIRECTOR_TEXT_CALL_UNKNOWN" else "failed"
        )
        evidence_patch: dict[str, object] = {
            "transport_status": transport_status,
            "response_summary": {
                **_turn_source_evidence(turn),
                "error_code": _error_code(exc),
                "attempts": attempts,
            },
            "token_usage": _aggregate_usage(attempts),
            "provider_cost": provider_cost,
            "cost_status": cost_status,
            "schema_repair_count": schema_repair_count,
        }
        if turn.status in {"cancelled", "stale"}:
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=(turn.status,),
                target_status=turn.status,
                updates=evidence_patch,
            )
        else:
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=("thinking",),
                target_status="failed",
                updates={
                    **evidence_patch,
                    "wait_reason": (
                        "model_result_unknown"
                        if transport_status == "unknown_submission"
                        else "model_failed"
                    ),
                    "last_error": _bounded_error(exc),
                },
            )
        await self._commit_and_restore_scope(turn)


    async def _restore_existing[OutputT: BaseModel](
        self,
        *,
        turn: DirectorTurn,
        context_hash: str,
        output_type: type[OutputT],
    ) -> StructuredDirectorTextResult[OutputT] | None:
        if turn.context_hash != context_hash:
            raise ConflictError(
                "Director request key was already used for different context",
                details={"code": "DIRECTOR_REQUEST_KEY_REUSED", "turn_id": str(turn.id)},
            )
        if turn.status == "stale":
            raise ConflictError(
                "Director turn is stale because its source context changed",
                details={"code": "DIRECTOR_TURN_STALE", "turn_id": str(turn.id)},
            )
        if turn.transport_status == "succeeded" and turn.output_hash:
            try:
                value = output_type.model_validate(turn.output_snapshot)
            except ValidationError as exc:
                raise ConflictError(
                    "Stored Director result no longer matches its schema",
                    details={"code": "DIRECTOR_TURN_RESULT_INVALID", "turn_id": str(turn.id)},
                ) from exc
            return StructuredDirectorTextResult(
                value=value,
                turn=turn,
                evidence=self._evidence(turn),
                turn_created=False,
            )
        if turn.status != "thinking":
            raise ConflictError(
                "Director request already exists without a reusable completed result",
                details={
                    "code": "DIRECTOR_TURN_NOT_REUSABLE",
                    "turn_id": str(turn.id),
                    "status": turn.status,
                    "transport_status": turn.transport_status,
                },
            )

        journal = InvocationService(self._session)
        invocations = await journal.list_for_turn(project_id=turn.project_id, turn_id=turn.id)
        if not invocations and turn.transport_status == "prepared":
            # No create has happened, but a persisted execution must not silently
            # rebind to another deployment/revision after a restart.
            raise ConflictError(
                "Prepared text execution requires an explicit rebuild and new request key",
                details={"code": "DIRECTOR_TEXT_REQUIRES_REVIEW", "turn_id": str(turn.id)},
            )
        completed = [row for row in invocations if row.status == "completed"]
        if completed:
            restored = completed[-1]
            try:
                value = output_type.model_validate(restored.validated_output)
            except ValidationError as exc:
                raise ConflictError(
                    "Stored Director invocation result no longer matches its schema",
                    details={
                        "code": "DIRECTOR_INVOCATION_RESULT_INVALID",
                        "turn_id": str(turn.id),
                        "invocation_id": str(restored.id),
                    },
                ) from exc
            attempts = [self._journal_attempt(row) for row in invocations]
            return await self._persist_verified_result(
                turn=turn,
                value=value,
                attempts=attempts,
                schema_repair_count=int(restored.invocation_key.startswith("text:schema_repair:")),
                turn_created=False,
            )

        uncertain = next(
            (
                row
                for row in invocations
                if row.status in {"submission_started", "unknown_submission"}
            ),
            None,
        )
        if uncertain is not None:
            if uncertain.status == "submission_started":
                await journal.mark_unknown(project_id=turn.project_id, invocation_id=uncertain.id)
            unknown_error = ValidationAppError(
                "Director text submission result is unknown; no automatic retry was made",
                details={
                    "code": "DIRECTOR_TEXT_CALL_UNKNOWN",
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                    "invocation_id": str(uncertain.id),
                },
            )
            await self._fail_turn(
                turn=turn,
                attempts=[self._journal_attempt(row) for row in invocations],
                exc=unknown_error,
                schema_repair_count=int(uncertain.invocation_key.startswith("text:schema_repair:")),
            )
            raise unknown_error

        failed = next((row for row in reversed(invocations) if row.status == "failed"), None)
        if failed is not None:
            failed_error = ValidationAppError(
                "Director text model call failed",
                details={
                    "code": (
                        "INVALID_DIRECTOR_TEXT_OUTPUT"
                        if failed.error_code == "INVALID_DIRECTOR_TEXT_OUTPUT"
                        else "DIRECTOR_TEXT_CALL_FAILED"
                    ),
                    "provider_error_code": failed.error_code,
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                    "invocation_id": str(failed.id),
                },
            )
            await self._fail_turn(
                turn=turn,
                attempts=[self._journal_attempt(row) for row in invocations],
                exc=failed_error,
                schema_repair_count=int(failed.invocation_key.startswith("text:schema_repair:")),
            )
            raise failed_error

        raise ConflictError(
            "Director request is prepared but has no reusable completed result",
            details={
                "code": "DIRECTOR_INVOCATION_PREPARED",
                "turn_id": str(turn.id),
                "manual_ok": True,
            },
        )


    @staticmethod
    def _journal_attempt(invocation: DirectorInvocation) -> dict[str, object]:
        summary = invocation.response_summary or {}
        return {
            "attempt_no": invocation.attempt,
            "purpose": (
                "schema_repair"
                if invocation.invocation_key.startswith("text:schema_repair:")
                else "primary"
            ),
            "status": (
                str(GenerationStatus.SUCCEEDED)
                if invocation.status == "completed"
                else str(GenerationStatus.SUBMIT_UNKNOWN)
                if invocation.status in {"submission_started", "unknown_submission"}
                else str(GenerationStatus.FAILED)
            ),
            "provider_request_id": summary.get("request_id"),
            "actual_model": summary.get("litellm_model_name"),
            "usage": dict(invocation.token_usage or {}),
            "provider_cost": (
                str(invocation.reported_cost) if invocation.reported_cost is not None else None
            ),
            "output_text_hash": summary.get("output_text_hash"),
            "error_code": invocation.error_code,
            "df_proxy_transport_attempts": summary.get("df_proxy_transport_attempts"),
            "df_proxy_failure_phase": summary.get("df_proxy_failure_phase"),
        }


    @staticmethod
    def _evidence(turn: DirectorTurn) -> DirectorInvocationEvidence:
        resolution = turn.model_resolution
        actual_model = turn.response_summary.get("actual_model")
        return DirectorInvocationEvidence(
            turn_id=turn.id,
            request_key=turn.request_key,
            context_hash=turn.context_hash,
            output_hash=str(turn.output_hash),
            slot=ModelSlot(str(resolution["slot"])),
            model_id=str(resolution["model_id"]),
            model_binding_ref=str(resolution["model_binding_ref"]),
            actual_model=str(actual_model) if actual_model else None,
            token_usage=dict(turn.token_usage or {}),
            reported_cost=_evidence_reported_cost(turn),
            cost_status=turn.cost_status,  # type: ignore[arg-type]
            currency=turn.currency,
            schema_repair_count=turn.schema_repair_count,
        )
