"""Research result reads and typed user decisions (I4-02).

Every write is a new immutable revision plus a pointer move; the request key and hash
make retries return the original receipt, and expected version/base checks reject a
stale editor instead of silently overwriting a newer decision. Citations are verified
against real fragments of the same project before they are stored.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.assets.domain_events import emit
from app.assets.library_index import index_research_revision, lexical_match
from app.assets.library_models import LibrarySearchChunk
from app.assets.models import ProjectFile, ProjectFileRevision
from app.assets.research_bodies import (
    MAX_CITATIONS,
    EventTimeReview,
    ResearchPairReview,
    TimePoint,
    claim_keys,
    content_hash,
    validate_body,
)
from app.assets.research_comparison import current_pair_evidence
from app.assets.research_models import (
    RESEARCH_KINDS,
    RESEARCH_VERIFICATIONS,
    ResearchCitation,
    ResearchResult,
    ResearchResultRevision,
)
from app.assets.source_models import SourceExtraction, SourceFragment
from app.shared.errors import AppError, NotFoundError, ValidationAppError


class ResearchConflictError(AppError):
    """Stable 409 for stale/concurrent research decisions."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code=code, message=message, status_code=409)


@dataclass(frozen=True)
class CitationSourceView:
    citation: ResearchCitation
    fragment: SourceFragment
    filename: str
    file_version: int
    extraction_schema_version: int
    source_available: bool

    def location_override(self) -> tuple[dict[str, object] | None, list[str]]:
        override = self.citation.locator_override
        limitations = self.fragment.limitations
        if override is not None:
            try:
                ResearchService._validate_locator(
                    self.fragment, override, self.citation.quoted_text
                )
            except ValidationAppError:
                return None, [*limitations, "unverified_locator_override"]
        return override, limitations


@dataclass(frozen=True)
class CitationInput:
    source_fragment_id: UUID
    file_revision_id: UUID
    claim_key: str = "root"
    locator_override: dict[str, object] | None = None
    quoted_text: str = ""


@dataclass(frozen=True)
class ResearchMutationReceipt:
    result_id: UUID
    revision_id: UUID
    result_version: int
    revision_number: int
    origin: str
    content_hash: str


def _request_hash(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _citation_payload(citations: list[CitationInput]) -> list[object]:
    return [
        [
            str(item.source_fragment_id),
            str(item.file_revision_id),
            item.claim_key,
            item.locator_override,
            item.quoted_text,
        ]
        for item in citations
    ]


def _citation_input(row: ResearchCitation) -> CitationInput:
    return CitationInput(
        row.source_fragment_id, row.file_revision_id, row.claim_key,
        row.locator_override, row.quoted_text,
    )


class ResearchService:
    """Caller owns commit; every public operation rechecks authenticated ownership."""

    def __init__(self, session: AsyncSession, *, actor: User, project_id: UUID) -> None:
        self.session = session
        self.actor = actor
        self.project_id = project_id

    async def _authorize(self) -> None:
        await ProjectService(self.session).get_project_for_owner(
            project_id=self.project_id, actor=self.actor
        )

    async def _lock_project(self) -> None:
        await self.session.scalar(
            select(Project).where(Project.id == self.project_id).with_for_update()
        )

    async def _result(self, result_id: UUID, *, lock: bool = False) -> ResearchResult:
        query = select(ResearchResult).where(
            ResearchResult.id == result_id, ResearchResult.project_id == self.project_id,
        )
        if lock:
            query = query.with_for_update()
        result = await self.session.scalar(query.execution_options(populate_existing=True))
        if result is None:
            raise NotFoundError("research result not found")
        return result

    async def _revision(self, revision_id: UUID) -> ResearchResultRevision:
        revision = await self.session.scalar(
            select(ResearchResultRevision).where(
                ResearchResultRevision.id == revision_id,
                ResearchResultRevision.project_id == self.project_id,
            )
        )
        if revision is None:
            raise NotFoundError("research revision not found")
        return revision

    async def _replay(
        self, request_key: str, request_hash: str
    ) -> ResearchResultRevision | None:
        existing = await self.session.scalar(
            select(ResearchResultRevision).where(
                ResearchResultRevision.project_id == self.project_id,
                ResearchResultRevision.request_key == request_key,
            )
        )
        if existing is None:
            return None
        if existing.request_hash != request_hash:
            raise ResearchConflictError(
                "RESEARCH_REQUEST_KEY_REUSED",
                "Research request key already used for a different request",
            )
        return existing

    async def _next_number(self, result_id: UUID) -> int:
        current = await self.session.scalar(
            select(func.max(ResearchResultRevision.number)).where(
                ResearchResultRevision.project_id == self.project_id,
                ResearchResultRevision.result_id == result_id,
            )
        )
        return int(current or 0) + 1

    async def _add_citations(
        self,
        revision: ResearchResultRevision,
        citations: list[CitationInput],
        *,
        kind: str,
        body: dict[str, object],
    ) -> None:
        allowed = claim_keys(kind, body)
        seen: set[tuple[str, UUID]] = set()
        for citation in citations:
            key = (citation.claim_key, citation.source_fragment_id)
            if key in seen:
                raise ValidationAppError(
                    "Duplicate citation for the same claim",
                    details={"code": "RESEARCH_CITATION_DUPLICATE"},
                )
            seen.add(key)
            if citation.claim_key not in allowed:
                raise ValidationAppError(
                    "Citation claim does not exist in this body",
                    details={"code": "RESEARCH_CLAIM_UNKNOWN"},
                )
            fragment = await self.session.scalar(
                select(SourceFragment).where(
                    SourceFragment.id == citation.source_fragment_id,
                    SourceFragment.project_id == self.project_id,
                )
            )
            if fragment is None:
                raise ValidationAppError(
                    "Citation source fragment not found",
                    details={"code": "RESEARCH_FRAGMENT_UNKNOWN"},
                )
            if fragment.file_revision_id != citation.file_revision_id:
                raise ValidationAppError(
                    "Citation revision does not match its fragment",
                    details={"code": "RESEARCH_FRAGMENT_REVISION_MISMATCH"},
                )
            if citation.quoted_text and citation.quoted_text not in fragment.text_content:
                raise ValidationAppError(
                    "Quoted text is not verbatim from the source fragment",
                    details={"code": "RESEARCH_QUOTE_NOT_VERBATIM"},
                )
            if citation.locator_override is not None:
                self._validate_locator(fragment, citation.locator_override, citation.quoted_text)
            self.session.add(
                ResearchCitation(
                    project_id=self.project_id,
                    research_revision_id=revision.id,
                    source_fragment_id=citation.source_fragment_id,
                    file_revision_id=citation.file_revision_id,
                    claim_key=citation.claim_key,
                    locator_override=citation.locator_override,
                    quoted_text=citation.quoted_text,
                )
            )

    @staticmethod
    def _validate_locator(
        fragment: SourceFragment, locator: dict[str, object], quoted_text: str = ""
    ) -> None:
        """The override must stay inside the fragment it claims to locate."""
        kind = locator.get("kind")
        if kind != fragment.locator_kind:
            raise ValidationAppError(
                "Locator kind does not match the fragment",
                details={"code": "RESEARCH_LOCATOR_KIND_MISMATCH"},
            )
        parent = fragment.locator
        allowed = set(parent)
        if set(locator) - allowed:
            raise ValidationAppError(
                "Unexpected locator field", details={"code": "RESEARCH_LOCATOR_INVALID"}
            )
        dimensions = (
            ("char_start", "char_end"),
            ("page_start", "page_end"),
            ("paragraph_start", "paragraph_end"),
            ("start_ms", "end_ms"),
            ("row_start", "row_end"),
            ("column_start", "column_end"),
        )
        bounded = {"kind", "bbox"}
        for low, high in dimensions:
            if low not in locator and high not in locator:
                continue
            bounded.update((low, high))
            left, right, minimum, maximum = (
                locator.get(low),
                locator.get(high),
                parent.get(low),
                parent.get(high),
            )
            if not (
                type(left) is int
                and type(right) is int
                and type(minimum) is int
                and type(maximum) is int
                and minimum <= left <= right <= maximum
                and (left < right or low == "char_start" and minimum == maximum)
            ):
                raise ValidationAppError(
                    "Range is outside the fragment",
                    details={"code": "RESEARCH_LOCATOR_OUT_OF_RANGE"},
                )
            if (
                low == "char_start"
                and quoted_text
                and quoted_text not in fragment.text_content[left - minimum : right - minimum]
            ):
                raise ValidationAppError(
                    "Quoted text is outside the cited character range",
                    details={"code": "RESEARCH_QUOTE_NOT_VERBATIM"},
                )
        if locator.get("bbox") != parent.get("bbox") and "bbox" in locator:
            area, base = locator["bbox"], parent.get("bbox")
            keys = {"x", "y", "width", "height"}
            if (
                not isinstance(area, dict)
                or not isinstance(base, dict)
                or set(area) != keys
                or not keys <= set(base)
            ):
                raise ValidationAppError(
                    "Invalid image region", details={"code": "RESEARCH_LOCATOR_INVALID"}
                )
            if not all(type(area[k]) is int and type(base[k]) is int for k in keys) or not (
                base["x"] <= area["x"]
                and base["y"] <= area["y"]
                and 0 < area["width"] <= base["x"] + base["width"] - area["x"]
                and 0 < area["height"] <= base["y"] + base["height"] - area["y"]
            ):
                raise ValidationAppError(
                    "Region is outside the fragment",
                    details={"code": "RESEARCH_LOCATOR_OUT_OF_RANGE"},
                )
        if any(
            type(value) is not type(parent[key]) or parent[key] != value
            for key, value in locator.items()
            if key not in bounded
        ):
            raise ValidationAppError(
                "Locator addresses another source",
                details={"code": "RESEARCH_LOCATOR_OUT_OF_RANGE"},
            )

    async def _citations_to_copy(
        self, source_id: UUID, *, fixed: tuple[UUID, set[str]] | None = None,
    ) -> list[ResearchCitation]:
        revision = ResearchCitation.research_revision_id
        claim = ResearchCitation.claim_key
        selected: ColumnElement[bool] = revision == source_id
        if fixed is not None:
            fixed_revision, fixed_claims = fixed
            selected = (selected & claim.not_in(fixed_claims)) | (
                (revision == fixed_revision) & claim.in_(fixed_claims)
            )
        citations = list(await self.session.scalars(
            select(ResearchCitation).where(ResearchCitation.project_id == self.project_id, selected)
        ))
        if fixed is not None and len(citations) > MAX_CITATIONS:
            raise ValidationAppError("引用数超过上限")
        return citations

    def _copy_citations(
        self, citations: list[ResearchCitation], target: ResearchResultRevision,
    ) -> None:
        for citation in citations:
            self.session.add(
                ResearchCitation(
                    project_id=self.project_id,
                    research_revision_id=target.id,
                    source_fragment_id=citation.source_fragment_id,
                    file_revision_id=citation.file_revision_id,
                    claim_key=citation.claim_key,
                    locator_override=citation.locator_override,
                    quoted_text=citation.quoted_text,
                )
            )

    async def create_result(
        self,
        *,
        kind: str,
        body: object,
        verification: str,
        citations: list[CitationInput],
        request_key: str,
    ) -> ResearchMutationReceipt:
        if kind not in RESEARCH_KINDS:
            raise ValidationAppError("Unknown research kind")
        if verification not in RESEARCH_VERIFICATIONS:
            raise ValidationAppError("Unknown verification")
        if len(request_key) < 1 or len(request_key) > 160:
            raise ValidationAppError("Invalid research request key")
        canonical = validate_body(kind, body)
        request_hash = _request_hash(
            ["create", kind, canonical, verification, _citation_payload(citations)]
        )
        await self._authorize()
        await self._lock_project()
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            result = await self._result(replay.result_id)
            return self._receipt(result, replay)
        result = ResearchResult(
            project_id=self.project_id,
            kind=kind,
            version=1,
            current_revision_id=None,
        )
        self.session.add(result)
        await self.session.flush()
        revision = ResearchResultRevision(
            project_id=self.project_id,
            result_id=result.id,
            number=1,
            origin="user",
            body=canonical,
            content_hash=content_hash(canonical),
            verification=verification,
            base_revision_id=None,
            applied_result_version=2,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        await self._add_citations(revision, citations, kind=kind, body=canonical)
        result.current_revision_id = revision.id
        result.version += 1
        await self.session.flush()
        await self.session.refresh(result)
        await index_research_revision(self.session, self.actor.id, result, revision)
        await emit(
            self.session,
            project_id=self.project_id,
            aggregate_type="ResearchResult",
            aggregate_id=result.id,
            event_type="research.result.created",
            payload={
                "result_id": str(result.id),
                "revision_id": str(revision.id),
                "kind": result.kind,
                "version": result.version,
            },
            actor_id=self.actor.id,
        )
        return self._receipt(result, revision)

    async def _time_review(
        self,
        base: ResearchResultRevision,
        body: dict[str, object],
        citations: list[CitationInput],
        verification: str,
    ) -> list[CitationInput]:
        """Apply a human date choice using exact, current project evidence."""
        previous = base.body.get("time_review")
        review = body.get("time_review", previous)
        if review is None:
            return citations
        selected = EventTimeReview.model_validate(review)
        body["time_review"] = selected.model_dump(mode="json")
        body["time"] = (
            TimePoint(precision="year", start=selected.year).model_dump(mode="json")
            if selected.year is not None else None
        )
        if verification != "user_asserted":
            raise ValidationAppError(
                "年代判断必须明确记录为人工确认",
                details={"code": "RESEARCH_TIME_REVIEW_USER_REQUIRED"},
            )
        if review == previous:
            # A prose correction keeps the already accepted review and its evidence intact.
            fixed = [_citation_input(row) for row in await self.list_citations(base.id)
                     if row.claim_key == "time"]
        else:
            if selected.evidence[0].revision_id != base.id:
                raise ResearchConflictError(
                    "RESEARCH_TIME_REVIEW_STALE", "对照的原研究版本已变化，请重新对照"
                )
            fixed = []
            for evidence in selected.evidence:
                revision = await self._revision(evidence.revision_id)
                result = await self._result(revision.result_id)
                if (
                    result.kind != "event" or result.archived_at is not None
                    or result.current_revision_id != revision.id
                ):
                    raise ResearchConflictError(
                        "RESEARCH_TIME_REVIEW_STALE", "对照条目的当前版本已变化，请重新对照"
                    )
                view = next((
                    row for row in await self.citation_views(revision.id)
                    if row.citation.id == evidence.citation_id and row.source_available
                    and row.citation.claim_key in {"root", "time"}
                ), None)
                if view is None:
                    raise ValidationAppError(
                        "请选择该版本实际可读的原件引文",
                        details={"code": "RESEARCH_TIME_EVIDENCE_UNAVAILABLE"},
                    )
                quote = view.citation.quoted_text or view.fragment.text_content
                picked = evidence == selected.evidence[0 if selected.choice == "first" else 1]
                if picked and selected.year and not re.search(
                    rf"(?<![0-9]){selected.year}(?![0-9])", quote,
                ):
                    raise ValidationAppError(
                        "所选引文没有写出该年份，不能据此填写",
                        details={"code": "RESEARCH_TIME_YEAR_NOT_CITED"},
                    )
                fixed.append(CitationInput(
                    view.fragment.id, view.citation.file_revision_id, "time",
                    view.location_override()[0], view.citation.quoted_text,
                ))
            if fixed[0].file_revision_id == fixed[1].file_revision_id:
                raise ValidationAppError(
                    "请选用来自不同原件版本的两条引文",
                    details={"code": "RESEARCH_TIME_EVIDENCE_DUPLICATE"},
                )
        merged = {(cite.claim_key, cite.source_fragment_id): cite for cite in citations}
        if len(merged) != len(citations):
            raise ValidationAppError(
                "同一主张重复引用了同一片段",
                details={"code": "RESEARCH_CITATION_DUPLICATE"},
            )
        merged.update({(cite.claim_key, cite.source_fragment_id): cite for cite in fixed})
        if len(merged) > MAX_CITATIONS:
            raise ValidationAppError("引用数超过上限")
        return list(merged.values())

    async def _event_review(
        self,
        base: ResearchResultRevision,
        body: dict[str, object],
        citations: list[CitationInput],
        verification: str,
    ) -> tuple[list[CitationInput], str]:
        """Record a stage disagreement without adjudicating any date or rewriting the event."""
        previous = base.body.get("event_stage_review")
        raw = body.get("event_stage_review", previous)
        if raw is None:
            return await self._time_review(base, body, citations, verification), verification
        review = ResearchPairReview.model_validate(raw)
        body["event_stage_review"] = review.model_dump(mode="json")
        if raw == previous:
            fixed = [_citation_input(row) for row in await self.list_citations(base.id)
                     if row.claim_key == "event_stage"]
            retained = await self._time_review(
                base, body, [cite for cite in citations if cite.claim_key != "event_stage"],
                verification,
            )
        else:
            if verification != "user_asserted":
                raise ValidationAppError(
                    "事件阶段对照必须由用户明确确认。",
                    details={"code": "RESEARCH_EVENT_STAGE_REVIEW_USER_REQUIRED"},
                )
            before = validate_body(
                "event", {key: value for key, value in base.body.items()
                          if key != "event_stage_review"}, allow_time_review=True,
            )
            if citations or before != {key: value for key, value in body.items()
                                       if key != "event_stage_review"}:
                raise ResearchConflictError(
                    "RESEARCH_EVENT_STAGE_SAVE_TEXT_FIRST",
                    "先保存正文、年代或引文修正，再单独记录事件阶段对照。",
                )
            views = await current_pair_evidence(
                self, base=base, kind="event", review=review, comparison="EVENT_STAGE",
            )
            fixed = [
                CitationInput(
                    view.fragment.id, view.citation.file_revision_id, "event_stage",
                    view.location_override()[0], view.citation.quoted_text,
                ) for view in views
            ]
            retained = [_citation_input(row) for row in await self.list_citations(base.id)
                        if row.claim_key != "event_stage"]
            verification = base.verification
        if len(retained) + len(fixed) > MAX_CITATIONS:
            raise ValidationAppError("引用数超过上限")
        return retained + fixed, verification

    async def _identity_review(
        self,
        base: ResearchResultRevision,
        kind: str,
        body: dict[str, object],
        citations: list[CitationInput],
        verification: str,
    ) -> tuple[list[CitationInput], str]:
        previous = base.body.get("identity_review")
        raw = body.get("identity_review", previous)
        if raw is None:
            return citations, verification
        review = ResearchPairReview.model_validate(raw)
        if raw == previous:
            fixed = [
                CitationInput(
                    row.source_fragment_id, row.file_revision_id, row.claim_key,
                    row.locator_override, row.quoted_text,
                ) for row in await self.list_citations(base.id) if row.claim_key == "identity"
            ]
        else:
            if verification != "user_asserted":
                raise ValidationAppError(
                    "同名对照必须由用户明确确认。",
                    details={"code": "RESEARCH_IDENTITY_REVIEW_USER_REQUIRED"},
                )
            previous_prose = validate_body(kind, {
                key: value for key, value in base.body.items() if key != "identity_review"
            })
            if {key: value for key, value in body.items() if key != "identity_review"} != (
                previous_prose
            ):
                raise ResearchConflictError(
                    "RESEARCH_IDENTITY_SAVE_TEXT_FIRST", "请先保存正文修正，再完成同名对照。",
                )
            views = await current_pair_evidence(
                self, base=base, kind=kind, review=review, comparison="IDENTITY",
            )
            fixed = [
                CitationInput(
                    view.fragment.id, view.citation.file_revision_id, "identity",
                    view.location_override()[0], view.citation.quoted_text,
                ) for view in views
            ]
            # Adjudicating a comparison does not verify the rest of the research body.
            verification = base.verification
        body["identity_review"] = review.model_dump(mode="json")
        sources = [cite for cite in citations if cite.claim_key != "identity"] + fixed
        if len(sources) > MAX_CITATIONS:
            raise ValidationAppError("引用数超过上限")
        return sources, verification

    async def append_revision(
        self,
        result_id: UUID,
        *,
        expected_version: int,
        base_revision_id: UUID | None,
        body: object,
        verification: str,
        citations: list[CitationInput],
        request_key: str,
    ) -> ResearchMutationReceipt:
        if verification not in RESEARCH_VERIFICATIONS:
            raise ValidationAppError("Unknown verification")
        if len(request_key) < 1 or len(request_key) > 160:
            raise ValidationAppError("Invalid research request key")
        await self._authorize()
        await self._lock_project()
        result = await self._result(result_id, lock=True)
        canonical = validate_body(
            result.kind, body, allow_time_review=True, allow_identity_review=True,
            allow_event_stage_review=True,
        )
        request_hash = _request_hash(
            ["append", str(result_id), expected_version, str(base_revision_id),
             canonical, verification, _citation_payload(citations)]
        )
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            return self._receipt(result, replay)
        self._require_editable(result, expected_version=expected_version)
        if result.current_revision_id != base_revision_id:
            raise ResearchConflictError(
                "RESEARCH_STALE_BASE", "The base revision is no longer current"
            )
        if result.current_revision_id is not None:
            if result.kind == "event":
                citations, verification = await self._event_review(
                    await self._revision(result.current_revision_id), canonical, citations,
                    verification,
                )
            elif result.kind in {"person", "place"}:
                citations, verification = await self._identity_review(
                    await self._revision(result.current_revision_id), result.kind, canonical,
                    citations, verification,
                )
        elif canonical.get("identity_review") is not None:
            raise ResearchConflictError(
                "RESEARCH_IDENTITY_STALE", "先保存原始条目，才能进行同名对照。",
            )
        elif canonical.get("event_stage_review") is not None:
            raise ResearchConflictError(
                "RESEARCH_EVENT_STAGE_STALE", "先保存原始事件条目，才能进行阶段对照。",
            )
        revision = ResearchResultRevision(
            project_id=self.project_id,
            result_id=result.id,
            number=await self._next_number(result.id),
            origin="user",
            body=canonical,
            content_hash=content_hash(canonical),
            verification=verification,
            base_revision_id=result.current_revision_id,
            applied_result_version=result.version + 1,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        await self._add_citations(revision, citations, kind=result.kind, body=canonical)
        result.current_revision_id = revision.id
        result.version += 1
        await self.session.flush()
        await self.session.refresh(result)
        await index_research_revision(self.session, self.actor.id, result, revision)
        await emit(
            self.session,
            project_id=self.project_id,
            aggregate_type="ResearchResult",
            aggregate_id=result.id,
            event_type="research.result.revised",
            payload={
                "result_id": str(result.id),
                "revision_id": str(revision.id),
                "number": revision.number,
                "origin": revision.origin,
                "version": result.version,
            },
            actor_id=self.actor.id,
        )
        return self._receipt(result, revision)

    async def accept_candidate(
        self,
        result_id: UUID,
        *,
        expected_version: int,
        candidate_revision_id: UUID,
        base_revision_id: UUID | None,
        request_key: str,
    ) -> ResearchMutationReceipt:
        await self._authorize()
        await self._lock_project()
        result = await self._result(result_id, lock=True)
        candidate = await self._revision(candidate_revision_id)
        if candidate.result_id != result.id:
            raise NotFoundError("research revision not found")
        request_hash = _request_hash(
            ["accept", str(result_id), expected_version, str(candidate_revision_id),
             str(base_revision_id)]
        )
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            return self._receipt(result, replay)
        self._require_editable(result, expected_version=expected_version)
        if result.current_revision_id != base_revision_id:
            raise ResearchConflictError(
                "RESEARCH_STALE_BASE", "The base revision is no longer current"
            )
        if candidate.applied_result_version is not None:
            raise ResearchConflictError(
                "RESEARCH_CANDIDATE_ALREADY_APPLIED",
                "This candidate is already part of an applied decision",
            )
        if candidate.base_revision_id != result.current_revision_id:
            raise ResearchConflictError(
                "RESEARCH_CANDIDATE_STALE_BASE",
                "候选不是根据当前研究版本生成的。历史仍可查看，请根据当前版本重新分析。",
            )
        # Adopting new prose never replaces a human evidence comparison.
        base = (
            await self._revision(base_revision_id)
            if result.kind in {"event", "person", "place"} and base_revision_id is not None
            else None
        )
        fixed = None
        body, digest = candidate.body, candidate.content_hash
        if base is not None:
            payload = dict(candidate.body)
            claims = {"time", "event_stage"} if result.kind == "event" else {"identity"}
            fixed_claims = set()
            for claim in claims:
                field = f"{claim}_review"
                if base.body.get(field) is not None:
                    payload[field] = base.body[field]
                    fixed_claims.add(claim)
            if fixed_claims:
                if result.kind == "event":
                    payload["time"] = base.body.get("time")
                    fixed_claims.add("time")
                body = validate_body(
                    result.kind, payload, allow_time_review=True, allow_identity_review=True,
                    allow_event_stage_review=True,
                )
                digest, fixed = content_hash(body), (base.id, fixed_claims)
        citations = await self._citations_to_copy(candidate.id, fixed=fixed)
        revision = ResearchResultRevision(
            project_id=self.project_id,
            result_id=result.id,
            number=await self._next_number(result.id),
            origin="accept",
            body=body,
            content_hash=digest,
            verification="unverified" if fixed is not None else candidate.verification,
            base_revision_id=result.current_revision_id,
            accepts_revision_id=candidate.id,
            applied_result_version=result.version + 1,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        self._copy_citations(citations, revision)
        result.current_revision_id = revision.id
        result.version += 1
        await self.session.flush()
        await self.session.refresh(result)
        await index_research_revision(self.session, self.actor.id, result, revision)
        await emit(
            self.session,
            project_id=self.project_id,
            aggregate_type="ResearchResult",
            aggregate_id=result.id,
            event_type="research.result.accepted",
            payload={
                "result_id": str(result.id),
                "revision_id": str(revision.id),
                "accepts_revision_id": str(candidate.id),
                "number": revision.number,
                "version": result.version,
            },
            actor_id=self.actor.id,
        )
        return self._receipt(result, revision)

    async def restore(
        self,
        result_id: UUID,
        *,
        expected_version: int,
        restore_revision_id: UUID,
        base_revision_id: UUID | None,
        request_key: str,
    ) -> ResearchMutationReceipt:
        await self._authorize()
        await self._lock_project()
        result = await self._result(result_id, lock=True)
        target = await self._revision(restore_revision_id)
        if target.result_id != result.id:
            raise NotFoundError("research revision not found")
        request_hash = _request_hash(
            ["restore", str(result_id), expected_version, str(restore_revision_id),
             str(base_revision_id)]
        )
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            return self._receipt(result, replay)
        self._require_editable(result, expected_version=expected_version)
        if result.current_revision_id != base_revision_id:
            raise ResearchConflictError(
                "RESEARCH_STALE_BASE", "The base revision is no longer current"
            )
        if target.applied_result_version is None:
            raise ResearchConflictError(
                "RESEARCH_RESTORE_UNAPPLIED",
                "未采纳的候选不是已保存的历史版本，请先核对候选和当前研究版本。",
            )
        citations = await self._citations_to_copy(target.id)
        revision = ResearchResultRevision(
            project_id=self.project_id,
            result_id=result.id,
            number=await self._next_number(result.id),
            origin="restore",
            body=target.body,
            content_hash=target.content_hash,
            verification=target.verification,
            base_revision_id=result.current_revision_id,
            restores_revision_id=target.id,
            applied_result_version=result.version + 1,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        self._copy_citations(citations, revision)
        result.current_revision_id = revision.id
        result.version += 1
        await self.session.flush()
        await self.session.refresh(result)
        await index_research_revision(self.session, self.actor.id, result, revision)
        await emit(
            self.session,
            project_id=self.project_id,
            aggregate_type="ResearchResult",
            aggregate_id=result.id,
            event_type="research.result.restored",
            payload={
                "result_id": str(result.id),
                "revision_id": str(revision.id),
                "restores_revision_id": str(target.id),
                "number": revision.number,
                "version": result.version,
            },
            actor_id=self.actor.id,
        )
        return self._receipt(result, revision)

    async def archive(
        self, result_id: UUID, *, expected_version: int, archived: bool
    ) -> ResearchResult:
        await self._authorize()
        await self._lock_project()
        result = await self._result(result_id, lock=True)
        if result.version != expected_version:
            raise ResearchConflictError(
                "RESEARCH_STALE_VERSION",
                "Research result version changed; reload before deciding",
            )
        if (result.archived_at is not None) == archived:
            return result
        result.archived_at = datetime.now(UTC) if archived else None
        result.version += 1
        await self.session.flush()
        await self.session.refresh(result)
        await emit(
            self.session,
            project_id=self.project_id,
            aggregate_type="ResearchResult",
            aggregate_id=result.id,
            event_type="research.result.archived",
            payload={
                "result_id": str(result.id),
                "archived": archived,
                "version": result.version,
            },
            actor_id=self.actor.id,
        )
        return result

    def _require_editable(self, result: ResearchResult, *, expected_version: int) -> None:
        if result.archived_at is not None:
            raise ResearchConflictError(
                "RESEARCH_RESULT_ARCHIVED", "Archived results do not accept new revisions"
            )
        if result.version != expected_version:
            raise ResearchConflictError(
                "RESEARCH_STALE_VERSION",
                "Research result version changed; reload before deciding",
            )

    def _receipt(
        self, result: ResearchResult, revision: ResearchResultRevision
    ) -> ResearchMutationReceipt:
        return ResearchMutationReceipt(
            result_id=result.id,
            revision_id=revision.id,
            result_version=result.version,
            revision_number=revision.number,
            origin=revision.origin,
            content_hash=revision.content_hash,
        )

    async def list_results(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        archived: bool = False,
        view: str = "current",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ResearchResult], int]:
        await self._authorize()
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid research page")
        if view not in {"current", "suggestions"}:
            raise ValidationAppError("Invalid research view")
        if kind is not None and kind not in RESEARCH_KINDS:
            raise ValidationAppError("Unknown research kind")
        condition = [ResearchResult.project_id == self.project_id]
        if kind is not None:
            condition.append(ResearchResult.kind == kind)
        if not archived:
            condition.append(ResearchResult.archived_at.is_(None))
        if view == "current":
            condition.append(ResearchResult.current_revision_id.is_not(None))
        else:
            condition.append(
                exists().where(
                    ResearchResultRevision.project_id == self.project_id,
                    ResearchResultRevision.result_id == ResearchResult.id,
                    ResearchResultRevision.applied_result_version.is_(None),
                )
            )
        if query:
            if len(query) > 200:
                raise ValidationAppError("Research query is too long")
            condition.append(exists().where(
                LibrarySearchChunk.kind == "research",
                LibrarySearchChunk.project_id == self.project_id,
                LibrarySearchChunk.source_id == ResearchResult.id,
                LibrarySearchChunk.revision_id == ResearchResult.current_revision_id,
                lexical_match(
                    query, postgresql=self.session.get_bind().dialect.name == "postgresql",
                ),
            ))
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(ResearchResult).where(*condition)
            )
            or 0
        )
        rows = list(
            await self.session.scalars(
                select(ResearchResult)
                .where(*condition)
                .order_by(ResearchResult.created_at, ResearchResult.id)
                .offset(offset)
                .limit(limit)
            )
        )
        return rows, total

    async def list_revisions(
        self, result_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> tuple[list[ResearchResultRevision], int]:
        await self._authorize()
        await self._result(result_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid research revision page")
        condition = [
            ResearchResultRevision.project_id == self.project_id,
            ResearchResultRevision.result_id == result_id,
        ]
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(ResearchResultRevision).where(*condition)
            )
            or 0
        )
        rows = list(
            await self.session.scalars(
                select(ResearchResultRevision)
                .where(*condition)
                .order_by(ResearchResultRevision.number.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        return rows, total

    async def read_result(self, result_id: UUID) -> ResearchResult:
        await self._authorize()
        return await self._result(result_id)

    async def current_revisions(self, ids: set[UUID]) -> dict[UUID, ResearchResultRevision]:
        if not ids:
            return {}
        rows = await self.session.scalars(
            select(ResearchResultRevision).where(
                ResearchResultRevision.project_id == self.project_id,
                ResearchResultRevision.id.in_(ids),
            )
        )
        return {row.id: row for row in rows}

    async def read_revision(self, revision_id: UUID) -> ResearchResultRevision:
        await self._authorize()
        return await self._revision(revision_id)

    async def list_citations(self, revision_id: UUID) -> list[ResearchCitation]:
        await self._authorize()
        await self._revision(revision_id)
        return list(
            await self.session.scalars(
                select(ResearchCitation)
                .where(
                    ResearchCitation.project_id == self.project_id,
                    ResearchCitation.research_revision_id == revision_id,
                )
                .order_by(ResearchCitation.created_at, ResearchCitation.id)
            )
        )

    async def citation_views(self, revision_id: UUID) -> list[CitationSourceView]:
        """Read evidence from the cited extraction and file revision, including old revisions."""
        await self._authorize()
        await self._revision(revision_id)
        rows = await self.session.execute(
            select(
                ResearchCitation,
                SourceFragment,
                ProjectFileRevision.filename,
                ProjectFileRevision.number,
                SourceExtraction.extraction_schema_version,
                ProjectFile.detached_at,
            )
            .join(SourceFragment, SourceFragment.id == ResearchCitation.source_fragment_id)
            .join(SourceExtraction, SourceExtraction.id == SourceFragment.extraction_id)
            .join(ProjectFileRevision, ProjectFileRevision.id == ResearchCitation.file_revision_id)
            .join(ProjectFile, ProjectFile.id == ProjectFileRevision.file_id)
            .where(
                ResearchCitation.research_revision_id == revision_id,
                ResearchCitation.project_id == self.project_id,
                SourceFragment.file_revision_id == ProjectFileRevision.id,
                SourceExtraction.file_revision_id == ProjectFileRevision.id,
                SourceFragment.project_id == self.project_id,
                SourceExtraction.project_id == self.project_id,
                ProjectFileRevision.project_id == self.project_id,
                ProjectFile.project_id == self.project_id,
            )
            .order_by(ResearchCitation.created_at, ResearchCitation.id)
        )
        return [
            CitationSourceView(citation, fragment, name, number, schema, detached is None)
            for citation, fragment, name, number, schema, detached in rows
        ]


__all__ = [
    "CitationInput",
    "ResearchConflictError",
    "ResearchMutationReceipt",
    "ResearchService",
]
