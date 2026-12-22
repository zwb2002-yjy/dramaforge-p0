"""Compile a read-only draft for one proven shot-voice timing blocker."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.agent_read_service import AgentReadService
from app.assets.from_artifact_service import read_media_source
from app.assets.private_edit_media import read_private_edit_media
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import FilmClipTimingTarget, ProductionFilmPort
from app.director.agent_facts import GoalExecutionRead
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.business_flows import BusinessFlowService
from app.director.complete_film_inputs import (
    complete_film_input_changes,
    read_complete_film_inputs,
)
from app.director.complete_film_plan import (
    CompleteFilmClip,
    CompleteFilmPlanInput,
    GeneratedFilmSource,
    film_media_key,
)
from app.director.creative_capabilities.agent_skills import (
    SkillDraftInvocation,
    SkillMethodSelection,
    SkillProduct,
    compile_skill_product,
)
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmRevisionBase,
    FilmRevisionInput,
    ReplaceClip,
    read_film_plan_section,
)
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.turn_models import DirectorTurn
from app.editing.timeline_schema import ClipSource
from app.shared.errors import AppError
from app.shared.production_source_evidence import media_execution_hash

if TYPE_CHECKING:
    from app.director.master_run_plan_catalog import MasterRunPlanCatalog

_REVIEW = "review-film-evidence-v1"
_EDIT = "plan-cut-delivery-v1"
_MISMATCH = "COMPLETE_FILM_VOICE_DURATION_MISMATCH"


class _Timing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    voice_duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    clip_duration_seconds: float = Field(gt=0, allow_inf_nan=False)


@dataclass(frozen=True)
class FilmTimingAdvice:
    plan: DirectorMasterRunPlan
    read: GoalExecutionRead


def timing_drafts(data: object) -> dict[str, object]:
    """Read only the bound drafts, not unrelated pagination or status changes."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    return {
        attempt_id: item["voice_timing_draft"]
        for item in items if isinstance(item, dict) and "voice_timing_draft" in item
        and isinstance(attempt_id := item.get("attempt_id"), str)
    }


def _proposal_base(turn: DirectorTurn, read: GoalExecutionRead) -> FilmRevisionBase | None:
    bases = turn.intent_snapshot.get("film_revision_bases")
    if not isinstance(bases, list):
        return None
    for raw in bases:
        if (
            isinstance(raw, dict) and raw.get("kind") == "accepted"
            and raw.get("plan_id") == str(read.current_plan_id)
            and raw.get("run_revision") == read.run_revision
        ):
            return FilmRevisionBase.model_validate(raw)
    return None


def _observation(
    read: GoalExecutionRead,
) -> tuple[int, int, str, FilmClipTimingTarget, _Timing] | None:
    for index, item in enumerate(read.items):
        blocker = item.get("current_blocker")
        if (
            item.get("current_plan") is not True or item.get("plan_id") != str(read.current_plan_id)
            or item.get("unresolved_external") is not False
            or item.get("action") != "complete_film.save_edit"
            or not isinstance(blocker, dict) or blocker.get("status") != "waiting_user"
            or blocker.get("code") != _MISMATCH
            or blocker.get("next_step") != "preview_clip_timing_with_existing_shot_voice"
        ):
            continue
        number, attempt_id = item.get("episode_number"), item.get("attempt_id")
        if (
            type(number) is not int or not isinstance(attempt_id, str)
        ):
            return None
        return (
            index, number, attempt_id,
            FilmClipTimingTarget.model_validate(blocker.get("clip_timing_target")),
            _Timing.model_validate(blocker.get("voice_duration_mismatch")),
        )
    return None


async def _same_fixed_still(
    session: AsyncSession, *, plan: DirectorMasterRunPlan,
    number: int, target: FilmClipTimingTarget, clip: CompleteFilmClip,
) -> bool:
    source = clip.source
    if (
        not isinstance(source, ClipSource) or source.kind != "asset_version"
        or clip.source_in_seconds != 0 or clip.source_out_seconds is not None
    ):
        return False
    timelines = plan.plan_data.get("timelines")
    timeline = timelines.get(str(number)) if isinstance(timelines, dict) else None
    clips = timeline.get("clips") if isinstance(timeline, dict) else None
    if not isinstance(clips, list) or target.clip_ordinal >= len(clips):
        return False
    snapshot = clips[target.clip_ordinal]
    if not isinstance(snapshot, dict):
        return False
    chosen = snapshot.get("selection_snapshot")
    if (
        snapshot.get("id") != f"film-clip-{target.clip_ordinal + 1}"
        or snapshot.get("duration_seconds") != clip.duration_seconds
        or not isinstance(chosen, dict) or chosen.get("media_kind") != "image"
    ):
        return False
    media = await read_private_edit_media(
        session, project_id=plan.project_id, reference_id=source.asset_version_reference_id,
        asset_id=source.asset_id, version_id=source.asset_version_id,
        media_kinds=("image",), purpose="export", saved_artifact_id=UUID(chosen["artifact_id"]),
        saved_hash=chosen["artifact_hash"],
    )
    return chosen.get("source_revisions") == {
        str(subject): str(revision) for subject, revision in media.revisions.items()
    }


async def _same_adopted_voice(
    session: AsyncSession, *, flows: BusinessFlowService, production: ProductionFilmPort,
    plan: DirectorMasterRunPlan, turn: DirectorTurn, number: int,
    target: FilmClipTimingTarget, timing: _Timing,
) -> bool:
    instance = await session.scalar(select(DirectorBusinessFlowInstance).where(
        DirectorBusinessFlowInstance.project_id == turn.project_id,
        DirectorBusinessFlowInstance.supervisor_run_id == plan.master_run_id,
        DirectorBusinessFlowInstance.plan_id == plan.id,
        DirectorBusinessFlowInstance.flow_key == film_media_key(number, target.generation_key),
        DirectorBusinessFlowInstance.status == "succeeded",
    ))
    if instance is None:
        return False
    receipts = await flows.complete_film_receipts(instance.id)
    adopted = receipts.get("adopt_media", {}).get("voice_selection")
    if not isinstance(adopted, dict) or not adopted.get("shot_id") or "narration_target" in adopted:
        return False
    execution = PlannedExecution.model_validate(adopted.get("execution"))
    if (
        execution.project_id != turn.project_id or execution.workspace_id != turn.workspace_id
        or execution.actor_id != turn.actor_id or execution.master_run_id != plan.master_run_id
        or execution.plan_id != plan.id or execution.plan_hash != plan.plan_hash
        or execution.plan_revision != plan.revision
    ):
        # A carried historical take is not proof of this first-version recipe.
        return False
    reader = AgentReadService(
        session, actor_id=turn.actor_id, workspace_id=turn.workspace_id,
        project_id=turn.project_id,
    )
    shot = await reader.shot(UUID(adopted["shot_id"]))
    if shot.version != adopted.get("input_shot_version"):
        return False
    await production.require_selection(adopted)
    artifact = await read_media_source(session, artifact_id=UUID(adopted["artifact_id"]))
    return (
        artifact is not None and artifact.project_id == plan.project_id
        and artifact.artifact_type == "audio" and artifact.storage_state == "available"
        and artifact.content_hash == adopted.get("artifact_hash")
        and artifact.duration_seconds == timing.voice_duration_seconds
    )


def _method_product(
    turn: DirectorTurn, *, base: FilmRevisionBase, number: int, ordinal: int,
    attempt_id: str, timing: _Timing, old_clip_hash: str,
) -> SkillProduct | None:
    snapshot = turn.intent_snapshot.get("skills")
    if not isinstance(snapshot, dict):
        return None
    guidance = snapshot.get("skill_guidance")
    saved_hash = snapshot.get("context_hash")
    if not isinstance(guidance, list) or not isinstance(saved_hash, str):
        return None
    contracts: dict[str, dict[str, object]] = {
        key: item for item in guidance if isinstance(item, dict)
        and item.get("method_kind") == "work_method"
        and isinstance(key := item.get("skill_key"), str) and key in (_REVIEW, _EDIT)
    }
    if set(contracts) != {_REVIEW, _EDIT}:
        return None
    # Reuse the normal Skill compiler, but derive both methods' data from the verified
    # live blocker and exact plan, not from model-authored durations or prior summaries.
    return compile_skill_product(
        SkillMethodSelection(methods=[
            SkillDraftInvocation(skill_id=_REVIEW, draft_outputs={
                "review_observations": (
                    f"第 {number} 集第 {ordinal + 1} 段，已有对白 "
                    f"{timing.voice_duration_seconds:g} 秒，"
                    f"原画面 {timing.clip_duration_seconds:g} 秒。"
                ),
                "review_uncertainties": "这里只核对音轨和静态画面时长，未审看成片质量。",
            }),
            SkillDraftInvocation(skill_id=_EDIT, draft_outputs={
                "cut_outline": (
                    f"只把这一段静态画面延长到 {timing.voice_duration_seconds:g} 秒，"
                    "保留已有画面和对白。"
                ),
                "subtitle_plan": "保留原字幕文字与其它片段，不新增媒体生成；另行确认方案。",
            }),
        ]),
        contracts=contracts,
        observed_versions={f"master_run:{turn.master_run_id}": base.run_revision},
        allowed_tools=set(),
        source_context_hash=media_execution_hash([
            saved_hash, base.model_dump(mode="json"), attempt_id, old_clip_hash,
            timing.model_dump(mode="json"),
        ]),
    )


async def draft_voice_timing_repair(
    session: AsyncSession, *, project: Project, turn: DirectorTurn, read: GoalExecutionRead,
    production: ProductionFilmPort | None, flows: BusinessFlowService,
    catalog: MasterRunPlanCatalog,
) -> FilmTimingAdvice | None:
    """Offer one exact zero-generation patch or preserve the original factual read."""
    if (
        production is None or turn.intent_snapshot.get("intent") != "revise_goal"
        or turn.master_run_id != read.master_run_id or read.current_plan_id is None
    ):
        return None
    try:
        base = _proposal_base(turn, read)
        observation = _observation(read)
        if base is None or observation is None:
            return None
        index, number, attempt_id, target, timing = observation
        if target.audio_kind != "shot_voice" or (
            timing.voice_duration_seconds <= timing.clip_duration_seconds + 0.001
        ):
            return None
        plan = await catalog.revision_film_base(turn, base, lock=False)
        if complete_film_input_changes(
            await read_complete_film_inputs(
                session, project_id=project.id, project_version=project.version,
            ),
            plan.plan_data.get("input_versions"),
        ):
            return None
        film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
        episode = next((item for item in film.episodes if item.episode_number == number), None)
        if episode is None or target.clip_ordinal >= len(episode.clips):
            return None
        clip = episode.clips[target.clip_ordinal]
        if (
            clip.duration_seconds != timing.clip_duration_seconds
            or not isinstance(clip.audio_source, GeneratedFilmSource)
            or clip.audio_source.generation_key != target.generation_key
            or not await _same_fixed_still(
                session, plan=plan, number=number, target=target, clip=clip,
            )
            or not await _same_adopted_voice(
                session, flows=flows, production=production, plan=plan, turn=turn,
                number=number, target=target, timing=timing,
            )
        ):
            return None
        page = read_film_plan_section(film, request=FilmPlanSectionInput(
            base=base, section="clips", episode_number=number, clip_ordinal=target.clip_ordinal,
        ))
        if page.next_cursor is not None or len(page.items) != 1:
            return None
        expected_hash = page.items[0].item_hash
        methods = _method_product(
            turn, base=base, number=number, ordinal=target.clip_ordinal,
            attempt_id=attempt_id, timing=timing, old_clip_hash=expected_hash,
        )
        if methods is None:
            return None
        replacement = CompleteFilmClip.model_validate({
            **clip.model_dump(), "duration_seconds": timing.voice_duration_seconds,
        })
        revision = FilmRevisionInput(base=base, changes=[ReplaceClip(
            kind="replace_clip", episode_number=number, clip_ordinal=target.clip_ordinal,
            expected_hash=expected_hash, clip=replacement,
        )])
        patch: dict[str, JsonValue] = {
            "proposal_tool": "project_delivery_plan_propose",
            "proposal_arguments": {
                "revision": revision.model_dump(mode="json", exclude_none=True),
                "max_provider_calls": 0,
            },
            "requires_user_confirmation": True,
            "method_product": methods.model_dump(mode="json"),
        }
        items = list(read.items)
        items[index] = {**items[index], "voice_timing_draft": patch}
        return FilmTimingAdvice(plan=plan, read=read.model_copy(update={"items": items}))
    except (AppError, ValueError, KeyError, TypeError):
        # This draft is optional; missing or stale evidence never inhibits the status read.
        return None
