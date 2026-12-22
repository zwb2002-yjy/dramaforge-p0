"""Read two exact originals for an explicit, project-private human comparison."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from sqlalchemy import select

from app.assets.models import ProjectFileRevision
from app.shared.errors import ConflictError, ValidationAppError

if TYPE_CHECKING:
    from app.assets.research import CitationSourceView, ResearchService
    from app.assets.research_bodies import ResearchPairReview
    from app.assets.research_models import ResearchResultRevision


async def current_pair_evidence(
    service: ResearchService,
    *,
    base: ResearchResultRevision,
    kind: str,
    review: ResearchPairReview,
    comparison: Literal["IDENTITY", "EVENT_STAGE"],
) -> list[CitationSourceView]:
    """The existing append transaction already owns the project write fence."""
    if review.evidence[0].revision_id != base.id:
        raise ConflictError(
            "第一条研究版本已变化，请重新对照。",
            details={"code": f"RESEARCH_{comparison}_STALE"},
        )
    claims = {"root", "time"} if comparison == "EVENT_STAGE" else {"root"}
    evidence = []
    for ref in review.evidence:
        revision = await service.read_revision(ref.revision_id)
        result = await service.read_result(revision.result_id)
        if (
            result.archived_at is not None or result.kind != kind
            or result.current_revision_id != revision.id
        ):
            raise ConflictError(
                "请选择本项目中两个未归档、类型相同的当前研究版本。",
                details={"code": f"RESEARCH_{comparison}_STALE"},
            )
        selected = next((
            item for item in await service.citation_views(revision.id)
            if item.citation.id == ref.citation_id and item.citation.claim_key in claims
            and item.source_available
        ), None)
        if selected is None:
            raise ValidationAppError(
                "请选择这版记录可读的原件引文。",
                details={"code": f"RESEARCH_{comparison}_EVIDENCE_UNAVAILABLE"},
            )
        evidence.append(selected)

    version_ids = {item.citation.file_revision_id for item in evidence}
    originals = (await service.session.execute(select(
        ProjectFileRevision.file_id, ProjectFileRevision.content_hash,
    ).where(
        ProjectFileRevision.project_id == service.project_id,
        ProjectFileRevision.id.in_(version_ids),
    ))).all()
    if (
        len({file_id for file_id, _ in originals}) != 2
        or len({digest for _, digest in originals}) != 2
    ):
        raise ValidationAppError(
            "请使用两份不同的原件；同一文件的不同版本或相同的副本不能作为两份依据。",
            details={"code": f"RESEARCH_{comparison}_EVIDENCE_DUPLICATE"},
        )
    return evidence
