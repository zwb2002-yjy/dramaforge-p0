"""P1-03 shot design updates with optimistic concurrency."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.assets.models import Shot
from app.assets.schemas import save_shot_director_state
from app.assets.voice import ShotVoiceSettings
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.story_provenance import ShotSuggestionDraftRef


class ShotDesignSaveEffects[PendingT](Protocol):
    """Participate in the Save transaction without giving Workbench Director state."""

    async def require_shot_suggestion_save(
        self, *, project_id: UUID, shot_id: UUID, actor_id: UUID,
        ref: ShotSuggestionDraftRef | None,
    ) -> PendingT | None: ...

    def record_shot_suggestion_save(
        self, *, project_id: UUID, shot_id: UUID, actor_id: UUID, version: int,
        pending: PendingT, changed_prompts: dict[Literal["image_prompt", "video_prompt"], str],
    ) -> None: ...

    async def mark_scope_stale(
        self, *, project_id: UUID, scope_type: Literal["shot"], scope_entity_id: UUID, reason: str,
    ) -> int: ...


class ShotDesignService[PendingT]:
    """Write structured director intent and free-text prompts for a shot.

    The update is an optimistic, user-initiated edit: it validates the shot
    belongs to the project, compares ``Shot.version``, writes the new design
    facts, and bumps ``Shot.version``. It never generates media or commits the
    caller's transaction.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        save_effects_factory: Callable[[AsyncSession], ShotDesignSaveEffects[PendingT]],
    ) -> None:
        self._session = session
        self._save_effects_factory = save_effects_factory

    async def update_shot_design(
        self,
        *,
        project_id: UUID,
        shot_id: UUID,
        actor: User,
        expected_version: int,
        director_state: dict[str, object] | None = None,
        image_prompt: str | None = None,
        video_prompt: str | None = None,
        suggestion: ShotSuggestionDraftRef | None = None,
    ) -> Shot:
        await ProjectService(self._session).get_project_for_owner(
            project_id=project_id, actor=actor
        )
        await self._session.scalar(
            select(Project.id).where(Project.id == project_id).with_for_update()
        )
        shot = (
            await self._session.execute(
                select(Shot)
                .where(Shot.id == shot_id, Shot.project_id == project_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if shot is None:
            raise NotFoundError("shot not found")
        if shot.version != expected_version:
            raise ConflictError(
                "shot version conflict",
                details={
                    "expected_version": expected_version,
                    "actual_version": shot.version,
                },
            )
        # Admission, draft receipt, and invalidation must use this same locked session.
        effects = self._save_effects_factory(self._session)
        writes_prompts = image_prompt is not None or video_prompt is not None
        pending = (
            await effects.require_shot_suggestion_save(
                project_id=project_id, shot_id=shot.id, actor_id=actor.id, ref=suggestion,
            )
            if writes_prompts or suggestion is not None else None
        )
        changed_prompts: dict[Literal["image_prompt", "video_prompt"], str] = {}
        if director_state is not None:
            if not isinstance(director_state, dict):
                raise ValidationAppError("director_state must be a JSON object")
            old_voice = ShotVoiceSettings.model_validate(
                (shot.director_state or {}).get("voice") or {}
            )
            new_voice = ShotVoiceSettings.model_validate(director_state.get("voice") or {})
            if old_voice != new_voice:
                # Shape is validated above; the voice binding is enforced at
                # generation time so saving never requires a configured model.
                pass
            try:
                shot.director_state = save_shot_director_state(
                    shot.director_state or {}, director_state
                )
            except ValueError as exc:
                raise ValidationAppError(str(exc)) from exc
        if image_prompt is not None:
            if image_prompt != shot.image_prompt:
                changed_prompts["image_prompt"] = image_prompt
            shot.image_prompt = image_prompt
        if video_prompt is not None:
            if video_prompt != shot.video_prompt:
                changed_prompts["video_prompt"] = video_prompt
            shot.video_prompt = video_prompt
        shot.version += 1
        shot.updated_at = datetime.now(UTC)
        if pending is not None and writes_prompts:
            effects.record_shot_suggestion_save(
                project_id=project_id, shot_id=shot.id, actor_id=actor.id,
                version=shot.version, pending=pending, changed_prompts=changed_prompts,
            )
        await effects.mark_scope_stale(
            project_id=project_id,
            scope_type="shot",
            scope_entity_id=shot.id,
            reason=f"Shot design was saved at version {shot.version} by the user.",
        )
        await self._session.flush()
        return shot
