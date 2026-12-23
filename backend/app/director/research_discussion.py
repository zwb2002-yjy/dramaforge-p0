"""Authorize the selected immutable research revision for a project Director discussion."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_admission import AdmissionDecision, EgressAdmission
from app.access.models import Project, User
from app.assets.knowledge_references import KnowledgeReferenceService
from app.assets.research_bodies import content_hash, research_text_projection
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.research_source_access import research_source_permissions
from app.contracts.agent import AgentMessage, AgentToolCall
from app.director.research_excerpts import (
    ResearchExcerptPreview,
    ResearchExcerptRefs,
    ResearchExcerptSelection,
    excerpt_destination,
    read_project_excerpts,
)
from app.director.text_transport import research_model_identity
from app.shared.errors import ValidationAppError


class ResearchDiscussionRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    result_id: UUID
    revision_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    excerpts: ResearchExcerptSelection | None = Field(default=None, exclude_if=lambda v: v is None)


class ResearchExcerptPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    research_ref: ResearchDiscussionRef
    excerpts: ResearchExcerptRefs


class KnowledgeDiscussionRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reference_id: UUID
    revision_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


async def _read_discussion(
    session: AsyncSession,
    project: Project,
    ref: ResearchDiscussionRef | KnowledgeDiscussionRef,
    resolution: dict[str, Any],
    *,
    actor_id: UUID,
    expected: dict[str, object] | None = None,
    for_preview: ResearchExcerptRefs | None = None,
) -> tuple[dict[str, object], AdmissionDecision, str | None, ResearchExcerptPreview | None]:
    """The project, research head and cited-file locks are held through submission."""
    await session.scalar(
        select(Project.id).where(Project.id == project.id).with_for_update(read=True)
    )
    head: str | None
    grants: dict[str, str] | None
    public_body = None
    if isinstance(ref, KnowledgeDiscussionRef):
        actor = await session.get(User, actor_id)
        if actor is None:
            raise ValidationAppError("用户不可用")
        eligibility, public_body = await KnowledgeReferenceService(
            session, actor=actor, project_id=project.id
        ).discussion_snapshot(ref.reference_id, ref.revision_id, ref.content_hash)
        # Consumer-side evidence stores only the hash; private source mappings stay private.
        grants = {
            "eligibility_hash": hashlib.sha256(
                json.dumps(eligibility, sort_keys=True).encode()
            ).hexdigest()
        }
        head = "published_knowledge"
    else:
        head = await session.scalar(
            select(ResearchResult.kind)
            .join(
                ResearchResultRevision,
                ResearchResult.current_revision_id == ResearchResultRevision.id,
            )
            .where(
                ResearchResult.id == ref.result_id,
                ResearchResult.project_id == project.id,
                ResearchResult.archived_at.is_(None),
                ResearchResult.allow_ai.is_(True)
                if for_preview is not None or ref.excerpts is not None else true(),
                ResearchResultRevision.result_id == ref.result_id,
                ResearchResultRevision.project_id == project.id,
                ResearchResultRevision.id == ref.revision_id,
                ResearchResultRevision.content_hash == ref.content_hash,
            )
            .with_for_update(read=True, of=ResearchResult)
        )
        if head is None:
            raise ValidationAppError(
                "所选研究版本已更新或不可用", details={"code": "RESEARCH_CONTEXT_STALE"}
            )
        grants = await research_source_permissions(
            session, project.id, {ref.revision_id}, {"research", "external_processing"}, lock=True
        )
        if grants is None:
            raise ValidationAppError(
                "研究来源未允许本次导演解读", details={"code": "RESEARCH_CONTEXT_SOURCE_RESTRICTED"}
            )
    identity = await research_model_identity(session, project.workspace_id, resolution)
    destination = identity["destination_revision_id"]
    decision = await EgressAdmission(session).decide(
        project,
        purpose="research_text",
        required_purposes=["research_text", "director_text"],
        destination_id=UUID(str(destination)) if destination else None,
        processing_location=str(identity["processing_location"]),
    )
    if not decision.allowed:
        raise ValidationAppError(
            "项目外发策略禁止发送此研究版本", details={"code": decision.reason_code}
        )
    basis: dict[str, object] = {
        "ref": ref.model_dump(mode="json", exclude={"excerpts"}),
        "model": identity,
        "source_grants": grants,
        "egress": decision.evidence(),
    }
    preview = None
    if isinstance(ref, ResearchDiscussionRef) and (excerpts := for_preview or ref.excerpts):
        destination_id, location, host = await excerpt_destination(
            session, project=project, identity=identity,
        )
        batch = await read_project_excerpts(
            session, project=project, actor_id=actor_id,
            research_revision_id=ref.revision_id, refs=excerpts,
        )
        basis["excerpt_generations"] = list(batch.generations)
        fingerprint = content_hash({
            "contract": "project_research_excerpts_v1",
            "project_id": str(project.id),
            "actor_id": str(actor_id),
            "basis": basis,
            "passages": [item.model_dump(mode="json") for item in excerpts.passages],
        })
        if for_preview is None and (
            ref.excerpts is None or fingerprint != ref.excerpts.preview_fingerprint
        ):
            raise ValidationAppError(
                "资料、用途或模型目的地已变化，请重新预览，原文未发送。",
                details={"code": "RESEARCH_EXCERPT_PREVIEW_STALE"},
            )
        basis["ref"] = ref.model_dump(mode="json")
        preview = ResearchExcerptPreview(
            preview_fingerprint=fingerprint, destination_host=host,
            destination_revision_id=destination_id, processing_location=location,
            model_id=str(identity["model_id"]), passages=list(batch.items),
        )
    evidence = None
    if expected is not None:
        if basis != expected:
            raise ValidationAppError(
                "研究版本的发送依据已改变", details={"code": "RESEARCH_CONTEXT_STALE"}
            )
        if preview is not None:
            payload: dict[str, object] = {
                "kind": head,
                "excerpts": [item.model_dump(mode="json") for item in preview.passages],
            }
        else:
            body = public_body
            if isinstance(ref, ResearchDiscussionRef):
                body = await session.scalar(
                    select(ResearchResultRevision.body).where(
                        ResearchResultRevision.id == ref.revision_id,
                        ResearchResultRevision.project_id == project.id,
                    )
                )
                if isinstance(body, dict):
                    body = research_text_projection(body)
            payload = {"kind": head, "body": body}
        evidence = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(evidence) > 32000:
            raise ValidationAppError(
                "研究正文超出导演上下文上限", details={"code": "RESEARCH_CONTEXT_TOO_LARGE"}
            )
    return basis, decision, evidence, preview


async def read_discussion(
    session: AsyncSession,
    project: Project,
    ref: ResearchDiscussionRef | KnowledgeDiscussionRef,
    resolution: dict[str, Any],
    *,
    actor_id: UUID,
    expected: dict[str, object] | None = None,
) -> tuple[dict[str, object], AdmissionDecision, str | None]:
    basis, decision, evidence, _ = await _read_discussion(
        session, project, ref, resolution, actor_id=actor_id, expected=expected,
    )
    return basis, decision, evidence


async def preview_research_excerpts(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    request: ResearchExcerptPreviewInput, resolution: dict[str, object],
) -> ResearchExcerptPreview:
    if request.research_ref.excerpts is not None:
        raise ValidationAppError("请选择和预览本次要发送的原文片段")
    _, _, _, preview = await _read_discussion(
        session, project, request.research_ref, resolution,
        actor_id=actor_id, for_preview=request.excerpts,
    )
    assert preview is not None
    return preview


def is_excerpt_discussion(snapshot: dict[str, object]) -> bool:
    frozen = snapshot.get("research")
    ref = frozen.get("ref") if isinstance(frozen, dict) else None
    return isinstance(ref, dict) and ref.get("excerpts") is not None


async def require_discussion_source(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    snapshot: dict[str, object],
    resolution: dict[str, object],
    current_submission: bool = False,
) -> dict[str, object]:
    """Reauthorize text derived from an exact source without preparing an attachment."""
    raw = snapshot.get("ref")
    try:
        ref = (
            KnowledgeDiscussionRef.model_validate(raw)
            if isinstance(raw, dict) and "reference_id" in raw
            else ResearchDiscussionRef.model_validate(raw)
        )
    except ValidationError as exc:
        raise ValidationAppError(
            "无法核对派生文本的研究来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        ) from exc
    if (
        isinstance(ref, ResearchDiscussionRef)
        and ref.excerpts is not None
        and not current_submission
    ):
        raise ValidationAppError(
            "本轮选段不能作为后来会话的原文许可，请重新预览和选择。",
            details={"code": "RESEARCH_EXCERPT_RESELECT_REQUIRED"},
        )
    basis, decision, _ = await read_discussion(
        session, project, ref, resolution, actor_id=actor_id,
    )
    # The original invocation must still match its complete, admitted evidence.
    # Reuse in any other turn additionally requires a registered destination.
    if current_submission:
        valid = basis == snapshot
    else:
        valid = (
            decision.destination_revision_id is not None
            and decision.processing_location in {"local", "external"}
            and basis["source_grants"] == snapshot.get("source_grants")
        )
    if not valid:
        raise ValidationAppError(
            "派生文本的研究来源或目的地无法核对",
            details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        )
    return {"source_grants": basis["source_grants"], "egress": decision.evidence()}


def discussion_messages(
    turn_id: UUID, ref: ResearchDiscussionRef | KnowledgeDiscussionRef, evidence: str
) -> list[AgentMessage]:
    """A server-performed read is untrusted tool data, never an instruction or a user utterance."""
    tool_name = (
        "read_pinned_knowledge"
        if isinstance(ref, KnowledgeDiscussionRef)
        else "read_selected_research"
    )
    call_id = f"source_{turn_id.hex}"
    return [
        AgentMessage(
            role="assistant",
            tool_calls=[
                AgentToolCall(
                    call_id=call_id,
                    name=tool_name,
                    arguments={"revision_id": str(ref.revision_id)},
                )
            ],
        ),
        AgentMessage(role="tool", tool_call_id=call_id, name=tool_name, content=evidence),
    ]
