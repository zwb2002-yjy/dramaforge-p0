from uuid import uuid4

import pytest
from app.access.egress_admission import EgressAdmission
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.project_files import ProjectFileService
from app.assets.source_permissions import SourcePermissions, require_source_ai
from app.assets.source_use import SourceUseService
from app.shared.errors import ConflictError, ValidationAppError
from app.storage.minio_store import InMemoryObjectStore
from tests.unit.test_workbench_execution import _seed


async def test_current_item_permission_fences_an_exact_original_revision(session):
    project, _, owner = await _seed(session)
    files = ProjectFileService(
        session, store=InMemoryObjectStore(), actor=owner, project_id=project.id,
    )
    original = await files.upload(
        filename="local-notes.txt", data=b"Synthetic internal archive", mime_type="text/plain",
        request_key="upload", allow_ai=True,
    )
    permissions = SourcePermissions(session, owner)
    subject = await SourceUseService(session, actor=owner, project=project).find_subject(
        file_revision_id=original.id,
    )
    frozen_revision = subject.current_revision_id
    assert await permissions.get("project_file", original.file_id) is True
    await require_source_ai(
        session, kind="project_file", source_id=original.file_id, revision_id=original.id,
    )
    first = await permissions.get_state("project_file", original.file_id)
    disabled = await permissions.put_state(
        "project_file", original.file_id, allow_ai=False,
        expected_permission_revision=first.permission_revision,
    )
    await session.commit()

    with pytest.raises(ValidationAppError) as blocked:
        await require_source_ai(
            session, kind="project_file", source_id=original.file_id, revision_id=original.id,
        )
    assert blocked.value.details["code"] == "SOURCE_USE_AI_DISABLED"
    assert subject.current_revision_id == frozen_revision
    _, readable = await files.read_revision(original.id)
    assert readable.filename == "local-notes.txt"
    enabled = await permissions.put_state(
        "project_file", original.file_id, allow_ai=True,
        expected_permission_revision=disabled.permission_revision,
    )
    with pytest.raises(ValidationAppError):
        await require_source_ai(
            session, kind="project_file", source_id=original.file_id, revision_id=uuid4(),
        )
    await require_source_ai(
        session, kind="project_file", source_id=original.file_id, revision_id=original.id,
    )
    latest = await permissions.put_state(
        "project_file", original.file_id, allow_ai=False,
        expected_permission_revision=enabled.permission_revision,
    )
    with pytest.raises(ConflictError):
        await permissions.put_state(
            "project_file", original.file_id, allow_ai=True,
            expected_permission_revision=disabled.permission_revision,
        )
    assert await permissions.put_state(
        "project_file", original.file_id, allow_ai=False,
        expected_permission_revision=enabled.permission_revision,
    ) == latest


async def test_project_cloud_switch_is_required_alongside_the_existing_policy(session):
    project, _, owner = await _seed(session)
    policy = ProjectDataPolicy(session, actor=owner, project=project)
    admission = EgressAdmission(session)
    await policy.set_allow_external_cloud(allow_external_cloud=False)
    assert await policy.get_allow_external_cloud() is False
    assert (await admission.decide(
        project, purpose="director_text", processing_location="local",
    )).allowed
    refused = await admission.decide(
        project, purpose="director_text", processing_location="external",
    )
    assert not refused.allowed and refused.reason_code == "EGRESS_EXTERNAL_CLOUD_DISABLED"
    disabled = await policy.get_cloud_state()
    enabled = await policy.set_cloud_state(
        allow_external_cloud=True, expected_permission_revision=disabled.permission_revision,
    )
    assert (await admission.decide(
        project, purpose="director_text", processing_location="external",
    )).allowed
    await policy.put(
        expected_revision=0, mode="local_only",
        allowed_destination_revision_ids=[], allowed_purposes=[],
    )
    refused = await admission.decide(
        project, purpose="director_text", processing_location="external",
    )
    assert not refused.allowed and refused.reason_code == "EGRESS_LOCAL_ONLY"
    latest = await policy.set_cloud_state(
        allow_external_cloud=False, expected_permission_revision=enabled.permission_revision,
    )
    with pytest.raises(ConflictError):
        await policy.set_cloud_state(
            allow_external_cloud=True, expected_permission_revision=disabled.permission_revision,
        )
    assert await policy.set_cloud_state(
        allow_external_cloud=False, expected_permission_revision=enabled.permission_revision,
    ) == latest
