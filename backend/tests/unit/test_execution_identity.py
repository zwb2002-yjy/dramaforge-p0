"""Pure contract tests for the secret-free Professional execution identity."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.contracts.egress_preview import EgressPreview, PayloadSummary, SourceEligibility
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import CompleteFilmGenerationFacts, PlannedMediaSourceProof
from app.execution.media_submission import _admit_media_context
from app.execution.models import NodeRun
from app.providers.execution_identity import (
    ExecutionIdentityReference,
    ExecutionIdentitySnapshot,
)
from app.providers.request_summary import normalize_request_summary
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    EMPTY_AGENT_SOURCE_BASIS_HASH,
    MEDIA_CONTEXT_SOURCE_EVIDENCE,
    PRODUCTION_SOURCE_GRANTS,
    ContextSourceEdge,
    KnowledgeContextAccess,
    KnowledgeContextPin,
    MediaContextSourceEvidence,
    MediaContextSourceGrant,
    ProductionSourceGrant,
    PublicContextAccess,
    context_source_edges,
    has_external_context,
    media_context_completion_evidence,
    media_execution_hash,
    production_references_match,
    source_free_native_authorization,
)
from pydantic import ValidationError


def _identity() -> ExecutionIdentitySnapshot:
    connection_revision_id = uuid4()
    return ExecutionIdentitySnapshot(
        requested_model="provider/model-requested",
        resolved_model="provider/model-resolved",
        resolution_source="project_profile",
        provider_model_binding_id=uuid4(),
        catalog_entry_id=uuid4(),
        model_revision="catalog-revision-1",
        manifest_hash="a" * 64,
        invoke_model_value="provider/model-resolved",
        connection_id=uuid4(),
        connection_revision_id=connection_revision_id,
        credential_revision_id=uuid4(),
        capability="video.image_to_video",
        mode_id="first_frame",
        effective_options={
            "aspect_ratio": "9:16",
            "duration_seconds": 5,
            "generate_audio": False,
        },
        resolved_references=[
            ExecutionIdentityReference(
                role="first_frame",
                artifact_id=uuid4(),
                mime_type="image/png",
                fingerprint="b" * 64,
            )
        ],
        translation_report={
            "requested_options": {"duration_seconds": 5},
            "effective_options": {"duration_seconds": 5},
            "transformations": [],
        },
        request_fingerprint="c" * 64,
    )


def test_execution_identity_is_complete_json_safe_and_immutable() -> None:
    identity = _identity()
    dumped = identity.model_dump(mode="json")

    assert dumped["connection_revision_id"] == dumped["provider_connection_revision_id"]
    assert dumped["resolved_references"][0]["role"] == "first_frame"
    assert "ciphertext" not in str(dumped).casefold()
    assert "secret" not in str(dumped).casefold()
    assert "api_key" not in str(dumped).casefold()
    with pytest.raises(ValidationError):
        identity.mode_id = "different-mode"  # type: ignore[misc]


def test_execution_identity_rejects_secret_bearing_evidence_keys() -> None:
    with pytest.raises(ValidationError, match="forbidden evidence key"):
        _identity().model_copy(update={"effective_options": {"api_key": "must-not-persist"}})


@pytest.mark.parametrize(
    "key",
    [
        "remote_task_id",
        "remoteTaskId",
        "provider_operation_id",
        "providerOperationId",
        "resume_token",
        "resumeToken",
    ],
)
def test_execution_identity_rejects_provider_operation_state(key: str) -> None:
    with pytest.raises(ValidationError, match="forbidden evidence key"):
        _identity().model_copy(update={"translation_report": {"nested": {key: "operation-only"}}})


def test_execution_identity_requires_consistent_connection_revision_aliases() -> None:
    identity = _identity()
    with pytest.raises(ValidationError, match="conflicting field values"):
        identity.model_copy(update={"provider_connection_revision_id": uuid4()})


@pytest.mark.parametrize("unexpected", [{"unexpected": True}, {"mime_type": "x" * 121}])
def test_frozen_source_matching_validates_the_same_reference_contract(unexpected: dict) -> None:
    reference = _identity().resolved_references[0]
    assert reference.fingerprint is not None
    grants = [
        ProductionSourceGrant(
            artifact_id=reference.artifact_id,
            content_hash=reference.fingerprint,
            role=reference.role,
            input_role="reference:0",
            source_revisions={},
        )
    ]
    original = reference.model_dump(mode="json")
    assert production_references_match([original], grants)
    assert not production_references_match([{**original, **unexpected}], grants)


def test_public_context_edges_keep_each_real_source_project() -> None:
    consumer, source_project, subject, revision = [uuid4() for _ in range(4)]
    access = PublicContextAccess(
        source_projects={subject: source_project},
        public_asset_link_id=uuid4(), publication_item_id=uuid4(),
        link_version=2, publication_revision=3,
    )
    source = MediaContextSourceGrant(
        origin_turn_id=uuid4(), origin_snapshot_hash="e" * 64, artifact_id=uuid4(),
        source_revisions={subject: revision}, content_hash="f" * 64, input_role="context:0",
        access=access,
    )
    assert context_source_edges([source], project_id=consumer) == {
        ("context:0", subject): ContextSourceEdge(
            revision, source_project, "public_asset",
            access.model_dump(mode="json", exclude={"source_projects"}),
        ),
    }
    with pytest.raises(ValidationError, match="each exact source scope"):
        MediaContextSourceGrant.model_validate({
            **source.model_dump(mode="json"),
            "access": {**access.model_dump(mode="json"), "source_projects": {uuid4(): consumer}},
        })


def test_native_context_requires_original_authorized_source_basis() -> None:
    run_id, plan_id = uuid4(), uuid4()
    identity = _identity().model_copy(update={"resolved_references": []}).model_dump(mode="json")
    manual = {"execution_identity": identity, PRODUCTION_SOURCE_GRANTS: [],
              "professional_unified": True, "workbench_request_hash": "a" * 64,
              "plan_fingerprint": "b" * 64}
    request = {PRODUCTION_SOURCE_GRANTS: [], "egress_admission": {}}
    assert source_free_native_authorization(manual, request, node_run_id=run_id)
    assert not source_free_native_authorization(
        {**manual, "plan_control": {"original": str(plan_id)}}, request, node_run_id=run_id,
    )
    scope = {"plan_id": str(plan_id), "plan_revision": 1, "plan_hash": "c" * 64}
    old_plan = {**manual, "planned_execution": scope}
    assert media_context_completion_evidence(old_plan, request, node_run_id=run_id) is None
    assert not source_free_native_authorization(old_plan, request, node_run_id=run_id)

    assert media_execution_hash({
        "version": "agent_source_basis_v1", "origins": [],
    }) == EMPTY_AGENT_SOURCE_BASIS_HASH
    proven = MediaContextSourceEvidence(
        plan_id=plan_id, plan_revision=1, plan_hash="c" * 64, episode_number=1,
        generation_key="first-frame", node_run_id=run_id,
        source_basis_hash=EMPTY_AGENT_SOURCE_BASIS_HASH,
        execution_identity_hash=media_execution_hash(identity), egress={}, sources=(),
    ).model_dump(mode="json")
    assert source_free_native_authorization(
        {**old_plan, MEDIA_CONTEXT_SOURCE_EVIDENCE: proven},
        {**request, MEDIA_CONTEXT_SOURCE_EVIDENCE: proven}, node_run_id=run_id,
    )
    forged = {**proven, "source_basis_hash": "d" * 64}
    assert not source_free_native_authorization(
        {**old_plan, MEDIA_CONTEXT_SOURCE_EVIDENCE: forged},
        {**request, MEDIA_CONTEXT_SOURCE_EVIDENCE: forged}, node_run_id=run_id,
    )


@pytest.mark.parametrize("source_kind", ["file", "knowledge_only", "native_artifact", "none"])
async def test_prompt_context_binds_actual_media_destination_without_wire_reference(
    source_kind: str,
) -> None:
    identity = _identity().model_copy(update={
        "capability": "video.text_to_video", "mode_id": "text_to_video", "resolved_references": [],
    })
    scope = PlannedExecution(
        project_id=uuid4(), workspace_id=uuid4(), actor_id=uuid4(), master_run_id=uuid4(),
        plan_id=uuid4(), plan_revision=1, plan_hash="d" * 64, control_epoch=1,
        project_version=1, command_key="flow:context:1",
    )
    run = NodeRun(id=uuid4(), input_snapshot={"planned_execution": scope.model_dump(mode="json")})
    if source_kind == "knowledge_only":
        source = MediaContextSourceGrant(
            origin_turn_id=uuid4(), origin_snapshot_hash="e" * 64, source_revisions={},
            content_hash="f" * 64, input_role="context:0",
            access=KnowledgeContextAccess(
                source_kind="knowledge_only", source_projects={},
                knowledge_entry_id=uuid4(), knowledge_revision_id=uuid4(),
                knowledge_head_revision_id=uuid4(), knowledge_content_hash="f" * 64,
                pins={
                    "creation": KnowledgeContextPin(id=uuid4(), version=1),
                    "external_processing": KnowledgeContextPin(id=uuid4(), version=1),
                },
            ),
        )
        assert context_source_edges([source], project_id=scope.project_id) == {}
    elif source_kind == "native_artifact":
        source = MediaContextSourceGrant(
            origin_turn_id=uuid4(), origin_snapshot_hash="e" * 64, artifact_id=uuid4(),
            native_producer_run_id=uuid4(), source_revisions={},
            content_hash="f" * 64, input_role="context:0",
        )
        assert context_source_edges([source], project_id=scope.project_id) == {}
        with pytest.raises(ValidationError, match="exactly one real artifact"):
            MediaContextSourceGrant.model_validate({
                **source.model_dump(mode="json"), "native_producer_run_id": None,
            })
    elif source_kind == "file":
        source = MediaContextSourceGrant(
            origin_turn_id=uuid4(), origin_snapshot_hash="e" * 64, file_revision_id=uuid4(),
            source_revisions={uuid4(): uuid4()}, content_hash="f" * 64, input_role="context:0",
        )
    else:
        source = None
    admission = EgressPreview(
        mode="allowlisted", policy_revision=2, policy_revision_id=uuid4(),
        actual_processing_location="external", destination_revision_id=uuid4(),
        destination_host="media.example.test", purpose="video_generation",
        required_purposes=["video_generation"], payload_summary=PayloadSummary(text_count=1),
        source_eligibility=SourceEligibility(
            allowed=True, status="no_source_inputs", eligibility_fingerprint="a" * 64,
        ),
        blockers=[],
    )
    generation = CompleteFilmGenerationFacts(
        model_id=identity.resolved_model, model_revision=identity.model_revision,
        binding_id=identity.provider_model_binding_id,
        connection_revision_id=identity.connection_revision_id,
        credential_revision_id=identity.credential_revision_id,
        manifest_hash=identity.manifest_hash,
        wire_fingerprint="c" * 64,
        effective_prompt="A licensed prompt derived from a file",
        egress=admission, context_sources=(source,) if source is not None else (),
    )
    recheck = AsyncMock()
    proof = PlannedMediaSourceProof(
        scope=scope, node_run_id=run.id, episode_number=1, generation_key="bridge",
        source_basis_hash=EMPTY_AGENT_SOURCE_BASIS_HASH if source is None else "a" * 64,
        generation=generation, recheck=recheck,
    )
    with pytest.raises(ValidationAppError) as wrong_destination:
        await _admit_media_context(
            run, proof=proof, identity=identity, verified_wire="c" * 64,
            admission=admission.model_copy(update={"destination_revision_id": uuid4()}),
        )
    assert wrong_destination.value.details["code"] == "MEDIA_CONTEXT_DESTINATION_UNAVAILABLE"
    recheck.assert_not_awaited()

    evidence = await _admit_media_context(
        run, proof=proof, identity=identity, admission=admission, verified_wire="c" * 64,
    )
    recheck.assert_awaited_once()
    if source is None:
        assert evidence.sources == ()
        return
    recorded = evidence.model_dump(mode="json", exclude_none=True)
    assert identity.resolved_references == []
    assert ("artifact_id" in recorded["sources"][0]) is (source_kind == "native_artifact")
    snapshot = {
        **run.input_snapshot,
        "execution_identity": identity.model_dump(mode="json"),
        MEDIA_CONTEXT_SOURCE_EVIDENCE: recorded,
    }
    request = normalize_request_summary({
        "egress_admission": admission.model_dump(mode="json"),
        MEDIA_CONTEXT_SOURCE_EVIDENCE: recorded,
    })
    assert has_external_context(snapshot) is (source_kind == "knowledge_only")
    assert media_context_completion_evidence(snapshot, request, node_run_id=run.id) == evidence
    with pytest.raises(ValidationAppError):
        media_context_completion_evidence(snapshot, {}, node_run_id=run.id)
