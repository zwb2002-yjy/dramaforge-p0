"""Human identity comparisons keep two independent, fixed originals and never merge entries."""

from uuid import uuid4

import pytest
from app.access.models import Project
from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchConflictError, ResearchService
from app.assets.research_bodies import content_hash, research_text_projection, validate_body
from app.assets.research_models import ResearchResultRevision
from app.shared.errors import AppError, ConflictError, ValidationAppError
from app.storage.minio_store import InMemoryObjectStore
from tests.unit.test_research_results import research as research


async def _record(service, files, *, label, kind, text, key):
    source = await files.upload(
        filename=f"{key}.txt", data=text.encode(),
        mime_type="text/plain", request_key=f"file-{key}",
    )
    await files.extract(source.id)
    fragments, _ = await files.list_fragments(source.current_extraction_id, limit=10)
    citation = CitationInput(
        fragments[0].id, source.id, quoted_text=fragments[0].text_content,
    )
    body = {"display_name": label, "description": text}
    result = await service.create_result(
        kind=kind, body=body, verification="unverified", citations=[citation], request_key=key,
    )
    return result, citation, body, source


async def _reference(service, result):
    [cite] = await service.list_citations(result.revision_id)
    return {"revision_id": str(result.revision_id), "citation_id": str(cite.id)}


@pytest.mark.parametrize(("kind", "label", "first_text", "second_text", "decision"), [
    ("person", "林川", "县志：北村林川是木匠。", "访谈：南村林川经营药铺。", "different"),
    ("place", "白石桥", "县志：东河的白石桥位于东门。", "水程簿：西河亦有白石桥。", "unknown"),
])
async def test_identity_review_keeps_explicit_unknown_or_distinction_through_reanalysis(
    research, kind, label, first_text, second_text, decision,
):
    service = research["service"]
    session = research["session"]
    files = ProjectFileService(session, store=InMemoryObjectStore(), actor=service.actor,
                               project_id=service.project_id)
    left, cite, _, _ = await _record(
        service, files, label=label, kind=kind, text=first_text, key="identity-left",
    )
    right, _, _, _ = await _record(
        service, files, label=label, kind=kind, text=second_text, key="identity-right",
    )
    first_state = await service.read_revision(left.revision_id)
    review = {
        "decision": decision,
        "evidence": [await _reference(service, left), await _reference(service, right)],
    }
    with pytest.raises(ValidationAppError) as model_guard:
        validate_body(kind, {**first_state.body, "identity_review": review})
    assert model_guard.value.details["code"] == "RESEARCH_IDENTITY_REVIEW_USER_REQUIRED"

    async def save(body, verification, key):
        return await service.append_revision(
            left.result_id, expected_version=left.result_version, base_revision_id=left.revision_id,
            body=body, verification=verification, citations=[cite], request_key=key,
        )

    with pytest.raises(ValidationAppError):
        await save({**first_state.body, "identity_review": review}, "unverified", "not-a-review")
    with pytest.raises(ResearchConflictError) as mixed:
        await save(
            {**first_state.body, "identity_review": review, "description": "意外的正文改动"},
            "user_asserted", "identity-and-text",
        )
    assert mixed.value.code == "RESEARCH_IDENTITY_SAVE_TEXT_FIRST"

    anchored = await save(
        {**first_state.body, "identity_review": review}, "user_asserted", "identity-decision",
    )
    decided = await service.read_revision(anchored.revision_id)
    assert decided.body["identity_review"] == review
    assert decided.verification == first_state.verification == "unverified"
    assert (await service.read_result(right.result_id)).current_revision_id == right.revision_id
    assert (await service.read_revision(left.revision_id)).body == first_state.body
    assert "identity_review" not in research_text_projection(decided.body)
    assert {item.quoted_text for item in await service.list_citations(decided.id)
            if item.claim_key == "identity"} == {first_text, second_text}
    assert left.result_id != right.result_id

    edited = await service.append_revision(
        left.result_id, expected_version=anchored.result_version,
        base_revision_id=anchored.revision_id,
        body={"display_name": label, "description": "独立的人工正文修正"},
        verification="user_asserted", citations=[cite], request_key="identity-prose-correction",
    )
    edited_revision = await service.read_revision(edited.revision_id)
    assert edited_revision.body["identity_review"] == review

    async def candidate(base, number, key):
        body = validate_body(kind, {"display_name": label, "description": "重新分析的正文"})
        row = ResearchResultRevision(
            project_id=service.project_id, result_id=left.result_id, number=number, origin="model",
            body=body, content_hash=content_hash(body), verification="unverified",
            base_revision_id=base, request_key=key, request_hash="0" * 64,
            origin_invocation_id=uuid4(), output_item_key="identity-test",
        )
        session.add(row)
        await session.flush()
        return row

    old = await candidate(left.revision_id, edited_revision.number + 1, "old-identity-candidate")
    with pytest.raises(ResearchConflictError) as old_candidate:
        await service.accept_candidate(
            left.result_id, expected_version=edited.result_version,
            base_revision_id=edited.revision_id, candidate_revision_id=old.id,
            request_key="old-accept",
        )
    assert old_candidate.value.code == "RESEARCH_CANDIDATE_STALE_BASE"
    fresh = await candidate(edited.revision_id, old.number + 1, "fresh-identity-candidate")
    adopted = await service.accept_candidate(
        left.result_id, expected_version=edited.result_version, base_revision_id=edited.revision_id,
        candidate_revision_id=fresh.id, request_key="fresh-accept",
    )
    approved = await service.read_revision(adopted.revision_id)
    assert approved.verification == "unverified"
    assert approved.body["description"] == "重新分析的正文"
    assert approved.body["identity_review"] == review
    assert "identity_review" not in (await service.read_revision(fresh.id)).body
    assert {item.quoted_text for item in await service.list_citations(approved.id)
            if item.claim_key == "identity"} == {first_text, second_text}


async def test_identity_review_rejects_unrelated_stale_or_duplicate_evidence(research):
    service = research["service"]
    session = research["session"]
    store = InMemoryObjectStore()
    files = ProjectFileService(
        session, store=store, actor=service.actor, project_id=service.project_id,
    )
    left, _, _, _ = await _record(
        service, files, label="白石桥", kind="place", text="东河白石桥", key="first-place",
    )
    right, right_cite, right_body, right_source = await _record(
        service, files, label="白石桥", kind="place", text="西河白石桥", key="second-place",
    )
    same, _, _, _ = await _record(
        service, files, label="白石桥", kind="place", text="东河白石桥", key="duplicate-place",
    )
    person, _, _, _ = await _record(
        service, files, label="白石桥", kind="person", text="白石桥是书信署名", key="similar-name",
    )
    project = await session.get(Project, service.project_id)
    foreign = Project(workspace_id=project.workspace_id, name="别的项目", aspect_ratio="16:9",
                      budget_limit=0)
    session.add(foreign)
    await session.flush()
    foreign_service = ResearchService(session, actor=service.actor, project_id=foreign.id)
    foreign_files = ProjectFileService(
        session, store=store, actor=service.actor, project_id=foreign.id,
    )
    another, _, _, _ = await _record(
        foreign_service, foreign_files, label="白石桥", kind="place",
        text="另一项目的固定原件", key="foreign-place",
    )
    saved = await service.read_revision(left.revision_id)
    first = await _reference(service, left)
    second = await _reference(service, right)

    async def try_pair(other, key):
        return await service.append_revision(
            left.result_id, expected_version=left.result_version, base_revision_id=left.revision_id,
            body={
                **saved.body,
                "identity_review": {"decision": "different", "evidence": [first, other]},
            },
            verification="user_asserted", citations=[], request_key=key,
        )

    with pytest.raises(ValidationAppError) as wrong_cite:
        await try_pair({**second, "citation_id": first["citation_id"]}, "wrong-citation")
    assert wrong_cite.value.details["code"] == "RESEARCH_IDENTITY_EVIDENCE_UNAVAILABLE"
    with pytest.raises(ValidationAppError) as same_bytes:
        await try_pair(await _reference(service, same), "duplicate-source")
    assert same_bytes.value.details["code"] == "RESEARCH_IDENTITY_EVIDENCE_DUPLICATE"
    with pytest.raises(AppError) as wrong_project:
        await try_pair(await _reference(foreign_service, another), "other-project")
    assert wrong_project.value.status_code == 404
    with pytest.raises(ConflictError) as wrong_kind:
        await try_pair(await _reference(service, person), "other-kind")
    assert wrong_kind.value.details["code"] == "RESEARCH_IDENTITY_STALE"
    newer = await service.append_revision(
        right.result_id, expected_version=right.result_version, base_revision_id=right.revision_id,
        body={**right_body, "description": "记录原文不变，补充本段的核对说明"},
        verification="user_asserted", citations=[right_cite], request_key="update-other-place",
    )
    with pytest.raises(ConflictError) as stale:
        await try_pair(second, "outdated-comparison")
    assert stale.value.details["code"] == "RESEARCH_IDENTITY_STALE"

    newest = await _reference(service, newer)
    await files.unlink(right_source.file_id, expected_version=1)
    with pytest.raises(ValidationAppError) as unavailable:
        await try_pair(newest, "detached-evidence")
    assert unavailable.value.details["code"] == "RESEARCH_IDENTITY_EVIDENCE_UNAVAILABLE"
    await service.archive(right.result_id, expected_version=newer.result_version, archived=True)
    with pytest.raises(ConflictError) as archived:
        await try_pair(newest, "archived-comparison")
    assert archived.value.details["code"] == "RESEARCH_IDENTITY_STALE"
    assert (await service.read_result(left.result_id)).current_revision_id == left.revision_id
    assert (await service.read_revision(left.revision_id)).body == saved.body
