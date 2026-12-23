"""Edit timeline schema 2 is typed and its sources are verified at Save (I9-01)."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.models import Episode, Scene, Shot
from app.editing.adapter import EditingAdapter
from app.editing.timeline_schema import timeline_hash
from app.execution.models import Artifact
from app.production.edit_render_plan import build_render_plan
from app.production.models import ShotReferenceBinding  # noqa: F401 - document intent
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def _shot(
    session: AsyncSession, *, formal: bool = True
) -> tuple[Project, User, Shot, Artifact | None]:
    suffix = uuid4().hex[:8]
    user = User(email=f"edit-{suffix}@example.com", display_name="E", password_hash="x")
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{suffix}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"P-{suffix}",
        aspect_ratio="9:16",
        budget_limit=0,
        work_type="single_comic",
        planned_episode_count=1,
    )
    session.add(project)
    await session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="E1", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id,
        scene_number=1,
        location_name="Studio",
        time_of_day="day",
        synopsis="",
    )
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        sort_order=1,
        status="draft",
        visual_description="frame",
        duration_seconds=5,
    )
    session.add(shot)
    await session.flush()
    artifact = None
    if formal:
        artifact = Artifact(
            project_id=project.id,
            artifact_type="video",
            storage_state="available",
            object_key=f"obj/{uuid4().hex}",
            content_hash="a" * 64,
            mime_type="video/mp4",
            byte_size=1024,
            duration_seconds=5,
        )
        session.add(artifact)
        await session.flush()
        shot.formal_video_artifact_id = artifact.id
        await session.flush()
    return project, user, shot, artifact


def _clip(shot: Shot, artifact: Artifact, *, order: int = 1, kind: str = "shot_formal"):
    return {
        "id": f"clip-{order}",
        "order": order,
        "duration_seconds": 5.0,
        "subtitle": "",
        "transition": None,
        "source": {
            "kind": kind,
            "shot_id": str(shot.id),
            "artifact_id": str(artifact.id),
        },
    }


async def test_formal_keyframe_is_an_exact_still_with_subtitle_timing(
    session: AsyncSession,
) -> None:
    project, user, shot, _ = await _shot(session, formal=False)
    image = Artifact(
        project_id=project.id, artifact_type="image", mime_type="image/png",
        storage_state="available", content_hash="b" * 64, byte_size=1024,
        object_key=f"obj/{uuid4().hex}", width=720, height=1280,
    )
    session.add(image)
    await session.flush()
    shot.formal_keyframe_artifact_id = image.id
    await session.flush()
    adapter = EditingAdapter(session)
    edit = await adapter.create_session(project_id=project.id, user_id=user.id, name="静态剪辑")
    clip = {**_clip(shot, image, kind="shot_formal_keyframe"), "subtitle": "正式关键帧"}
    with pytest.raises(ValidationAppError, match="静态图片"):
        await adapter.save_timeline(
            project_id=project.id, session_id=edit.id, expected_session_version=edit.version,
            timeline={"schema_version": 2, "clips": [{**clip, "source_in_seconds": 1}]},
        )
    saved = await adapter.save_timeline(
        project_id=project.id, session_id=edit.id, expected_session_version=edit.version,
        timeline={"schema_version": 2, "clips": [clip]},
    )
    assert saved.timeline["clips"][0]["selection_snapshot"]["artifact_hash"] == image.content_hash
    render = build_render_plan(
        edit_session_id=saved.id, timeline_version=saved.version, episode_id=saved.episode_id,
        timeline_hash=timeline_hash(saved.timeline), document=saved.timeline,
    )
    assert render.instructions[0].visual_media_kind == "image"
    assert render.instructions[0].video_artifact_id == str(image.id)
    assert render.duration_ms == 5000
    assert "正式关键帧".encode() in render.srt_bytes


@pytest.mark.asyncio
async def test_schema1_timeline_is_stored_without_an_upgrade(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    legacy = {
        "clips": [
            {
                "id": "clip-1",
                "shot_id": str(shot.id),
                "artifact_id": str(artifact.id),
                "order": 1,
                "duration_seconds": 5.0,
                "subtitle": "",
                "audio_id": None,
                "transition": None,
            }
        ],
        "metadata": {"note": "legacy"},
    }
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={**legacy, "schema_version": 1},
        expected_session_version=1,
    )
    # No on-disk schema marker is invented for a schema 1 document.
    assert "schema_version" not in saved.timeline
    assert saved.timeline["clips"] == legacy["clips"]
    assert saved.version == 2


@pytest.mark.asyncio
async def test_cleared_audio_in_legacy_muted_clip_survives_explicit_typed_save(session):
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    original = {"id":"muted", "order":1, "duration_seconds":1, "subtitle":"",
                "shot_id":str(shot.id), "artifact_id":str(artifact.id),
                "audio_id":"", "muted":True}
    adapter = EditingAdapter(session)
    edit = await adapter.create_session(project_id=project.id, user_id=user.id, name="旧版静音",
                                        timeline={"clips":[original]})
    saved = await adapter.save_timeline(project_id=project.id,session_id=edit.id,
        expected_session_version=1,timeline={"schema_version":2,"clips":[original]})
    clip = saved.timeline["clips"][0]
    assert clip["muted"] and clip["audio_id"] is None and clip["source"]["shot_id"]==str(shot.id)


@pytest.mark.asyncio
async def test_schema2_shot_formal_source_is_verified_and_stored(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=1,
    )
    assert saved.timeline["schema_version"] == 2
    clip = saved.timeline["clips"][0]
    assert clip["source"]["kind"] == "shot_formal"
    assert clip["source"]["artifact_id"] == str(artifact.id)


@pytest.mark.asyncio
async def test_schema2_rejects_a_source_that_is_not_the_current_formal_video(
    session: AsyncSession,
) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    other = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="b" * 64,
        mime_type="video/mp4",
        byte_size=1024,
    )
    session.add(other)
    await session.flush()
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    stale = _clip(shot, artifact)
    stale["source"]["artifact_id"] = str(other.id)
    with pytest.raises(ValidationAppError) as rejected:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=row.id,
            timeline={"schema_version": 2, "clips": [stale], "metadata": {}},
            expected_session_version=1,
        )
    assert rejected.value.details["code"] == "EDIT_SOURCE_NOT_FORMAL"
    await session.rollback()


@pytest.mark.asyncio
async def test_schema2_refuses_public_material_without_a_real_link(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    forged = _clip(shot, artifact)
    forged["source"] = {
        "kind": "public_material",
        "publication_id": str(uuid4()),
        "publication_item_id": str(uuid4()),
        "public_asset_link_id": str(uuid4()),
    }
    with pytest.raises(ValidationAppError) as refused:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=row.id,
            timeline={"schema_version": 2, "clips": [forged], "metadata": {}},
            expected_session_version=1,
        )
    # Identities in the JSON are never trusted; the link must really exist.
    assert refused.value.details["code"] == "EDIT_SOURCE_NOT_ADOPTED"
    await session.rollback()


async def _adopted_version(session: AsyncSession, *, project: Project, user: User):
    """One formal, current asset version with a playable video reference."""
    from app.assets.models import Asset, AssetVersion, AssetVersionReference
    from app.assets.source_use import SourceUseService

    asset = Asset(project_id=project.id, kind="character", name="Hero", version=1)
    session.add(asset)
    await session.flush()
    version = AssetVersion(
        project_id=project.id,
        asset_id=asset.id,
        version_number=1,
        kind="character",
        name="Hero",
        description="",
        metadata_json={},
        status="formal",
        created_by=user.id,
    )
    session.add(version)
    await session.flush()
    asset.current_version_id = version.id
    media = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="d" * 64,
        mime_type="video/mp4",
        byte_size=4096,
    )
    session.add(media)
    await session.flush()
    reference = AssetVersionReference(
        project_id=project.id,
        asset_version_id=version.id,
        artifact_id=media.id,
        reference_role="performance",
        label="take",
        sort_order=0,
        metadata_json={},
    )
    session.add(reference)
    await session.flush()
    await SourceUseService(session, actor=user, project=project).declare(
        artifact_id=media.id,
        allowed_uses=["creation", "export"],
        statement="合成剪辑素材的项目内用途",
        request_key=f"private-edit:{media.id}",
    )
    return asset, version, media, reference


@pytest.mark.parametrize("scenario", ["formal", "still", "mute", "replacement_voice", "revoked"])
async def test_original_video_sound_does_not_bypass_private_selection_or_mix_a_second_voice(
    session: AsyncSession, scenario: str,
) -> None:
    from app.assets.source_use import SourceUseService
    from app.production.final_film import preview_timeline

    project, user, shot, formal = await _shot(session)
    assert formal is not None
    asset, version, media, member = await _adopted_version(session, project=project, user=user)
    adapter = EditingAdapter(session)
    row = await adapter.create_session(
        project_id=project.id, user_id=user.id, name="Original sound",
    )
    clip = _clip(shot, formal)
    if scenario != "formal":
        clip["source"] = {
            "kind": "asset_version", "asset_id": str(asset.id), "asset_version_id": str(version.id),
            "asset_version_reference_id": str(member.id),
        }
    clip["retain_source_audio"] = True
    if scenario == "still":
        media.artifact_type, media.mime_type = "image", "image/png"
        await session.flush()
    elif scenario == "mute":
        clip["muted"] = True
    elif scenario == "replacement_voice":
        # Exclusivity also applies to typed audio; the declaration of the
        # separate track could not affect original-source eligibility.
        clip["audio_source"] = dict(clip["source"])
    draft = {"schema_version": 2, "clips": [clip], "metadata": {}}
    if scenario != "revoked":
        with pytest.raises(ValidationAppError) as blocked:
            await adapter.save_timeline(
                project_id=project.id, session_id=row.id, timeline=draft,
                expected_session_version=1,
            )
        assert blocked.value.details["code"] == "EDIT_SOURCE_AUDIO_CONFLICT"
        assert row.version == 1
        return

    saved = await adapter.save_timeline(
        project_id=project.id, session_id=row.id, timeline=draft, expected_session_version=1,
    )
    declarations = SourceUseService(session, actor=user, project=project)
    subject = await declarations.find_subject(artifact_id=media.id)
    assert subject is not None
    await declarations.declare(
        artifact_id=media.id, allowed_uses=[], state="revoked", statement="Withdrawn",
        request_key="original-sound-revoked", expected_version=subject.version,
    )
    with pytest.raises(ValidationAppError) as revoked:
        await preview_timeline(
            session, project_id=project.id, edit_session_id=row.id,
            expected_timeline_version=saved.version, draft_timeline=saved.timeline,
        )
    assert revoked.value.details["code"] == "SOURCE_USE_BLOCKED"
    assert (await adapter.load_timeline(project_id=project.id, session_id=row.id)).timeline[
        "clips"
    ][0]["retain_source_audio"] is True


@pytest.mark.asyncio
async def test_adopted_asset_version_clip_is_verified_and_snapshotted(
    session: AsyncSession,
) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    asset, version, media, reference = await _adopted_version(session, project=project, user=user)
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    clip = _clip(shot, artifact)
    clip["source"] = {
        "kind": "asset_version",
        "asset_id": str(asset.id),
        "asset_version_id": str(version.id),
        "asset_version_reference_id": str(reference.id),
    }
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [clip], "metadata": {}},
        expected_session_version=1,
    )
    snapshot = saved.timeline["clips"][0]["selection_snapshot"]
    assert snapshot["kind"] == "asset_version"
    assert snapshot["artifact_id"] == str(media.id)
    assert snapshot["artifact_hash"] == media.content_hash


@pytest.mark.asyncio
async def test_stale_or_medialess_asset_version_is_rejected(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    asset, version, _media, reference = await _adopted_version(session, project=project, user=user)
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    clip = _clip(shot, artifact)
    clip["source"] = {
        "kind": "asset_version",
        "asset_id": str(asset.id),
        "asset_version_id": str(version.id),
        "asset_version_reference_id": str(reference.id),
    }
    # A newer candidate takes over the asset: the pinned version is no longer current.
    version.status = "historical"
    asset.current_version_id = None
    await session.flush()
    with pytest.raises(ValidationAppError) as rejected:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=row.id,
            timeline={"schema_version": 2, "clips": [clip], "metadata": {}},
            expected_session_version=1,
        )
    assert rejected.value.details["code"] == "EDIT_SOURCE_NOT_ADOPTED"
    await session.rollback()


@pytest.mark.asyncio
async def test_schema2_rejects_malformed_documents(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    # Build the documents before committing: the commit expires ORM attributes.
    missing_source = _clip(shot, artifact)
    missing_source.pop("source")
    duplicate = [_clip(shot, artifact, order=1), _clip(shot, artifact, order=2)]
    duplicate[1]["id"] = duplicate[0]["id"]
    gap = [_clip(shot, artifact, order=1), _clip(shot, artifact, order=3)]
    unknown_kind = _clip(shot, artifact, kind="private_upload")

    # Each rejected save rolls back, so the session row must already be durable.
    # Capture raw ids first: committing expires the ORM instances.
    project_id, session_id = project.id, row.id
    await session.commit()

    for document in (missing_source, duplicate, gap, unknown_kind):
        clips = document if isinstance(document, list) else [document]
        with pytest.raises(ValidationAppError) as rejected:
            await adapter.save_timeline(
                project_id=project_id,
                session_id=session_id,
                timeline={"schema_version": 2, "clips": clips, "metadata": {}},
                expected_session_version=1,
            )
        assert rejected.value.details["code"] == "EDIT_TIMELINE_INVALID"
        await session.rollback()


@pytest.mark.asyncio
async def test_episode_scoped_session_rejects_a_clip_from_another_episode(
    session: AsyncSession,
) -> None:
    """Episode scope is enforced at Save, not by trusting the timeline JSON."""
    from app.assets.models import Episode

    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    other_episode = Episode(project_id=project.id, episode_number=2, title="E2", synopsis="")
    session.add(other_episode)
    await session.flush()
    adapter = EditingAdapter(session)
    scoped = await adapter.create_session(
        project_id=project.id,
        user_id=user.id,
        name="Episode 2",
        episode_id=other_episode.id,
    )
    with pytest.raises(ValidationAppError) as rejected:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=scoped.id,
            timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
            expected_session_version=1,
        )
    assert rejected.value.details["code"] == "EDIT_CLIP_OUT_OF_EPISODE"
    with pytest.raises(ValidationAppError) as legacy:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=scoped.id,
            timeline={
                "clips": [
                    {
                        "id": "legacy",
                        "shot_id": str(shot.id),
                        "artifact_id": str(artifact.id),
                        "episode_id": str(other_episode.id),
                    }
                ]
            },
            expected_session_version=1,
        )
    assert legacy.value.details["code"] == "EDIT_CLIP_OUT_OF_EPISODE"
    await session.rollback()


@pytest.mark.asyncio
async def test_episode_scoped_session_accepts_its_own_clip_and_rejects_foreign_episode(
    session: AsyncSession,
) -> None:
    from app.assets.models import Episode

    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    episode = await session.scalar(select(Episode).where(Episode.project_id == project.id))
    assert episode is not None
    adapter = EditingAdapter(session)
    scoped = await adapter.create_session(
        project_id=project.id,
        user_id=user.id,
        name="Episode 1",
        episode_id=episode.id,
    )
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=scoped.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=1,
    )
    assert saved.episode_id == episode.id
    assert saved.timeline["schema_version"] == 2

    with pytest.raises(ValidationAppError) as downgrade:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=saved.id,
            timeline={"clips": []},
            expected_session_version=saved.version,
        )
    assert downgrade.value.details["code"] == "EDIT_SCHEMA_DOWNGRADE"

    # An episode from a different project is not a valid scope at creation.
    _other_project, _other_user, _other_shot, _other_artifact = await _shot(session)
    with pytest.raises(NotFoundError):
        await adapter.create_session(
            project_id=project.id,
            user_id=user.id,
            name="Foreign",
            episode_id=uuid4(),
        )


@pytest.mark.asyncio
async def test_save_records_a_server_side_selection_snapshot(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=1,
    )
    snapshot = saved.timeline["clips"][0]["selection_snapshot"]
    assert snapshot["schema_version"] == 2
    assert snapshot["session_version"] == 2
    assert snapshot["clip_id"] == "clip-1"
    assert snapshot["kind"] == "shot_formal"
    assert snapshot["artifact_hash"] == artifact.content_hash
    assert snapshot["identity"]["artifact_id"] == str(artifact.id)
    assert snapshot["confirmed_at"]


@pytest.mark.asyncio
async def test_unchanged_source_reuses_the_previous_observation(session: AsyncSession) -> None:
    """Saving again without touching the source must not re-date the proof."""
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    first = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=1,
    )
    original = dict(first.timeline["clips"][0]["selection_snapshot"])
    second = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=2,
    )
    reused = second.timeline["clips"][0]["selection_snapshot"]
    assert reused["confirmed_at"] == original["confirmed_at"]
    assert reused["session_version"] == original["session_version"]


@pytest.mark.asyncio
async def test_changed_source_redates_and_keeps_the_initial_source(
    session: AsyncSession,
) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=1,
    )
    replacement = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="c" * 64,
        mime_type="video/mp4",
        byte_size=2048,
    )
    session.add(replacement)
    await session.flush()
    shot.formal_video_artifact_id = replacement.id
    await session.flush()
    updated = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={
            "schema_version": 2,
            "clips": [_clip(shot, replacement)],
            "metadata": {},
        },
        expected_session_version=2,
    )
    snapshot = updated.timeline["clips"][0]["selection_snapshot"]
    assert snapshot["artifact_hash"] == replacement.content_hash
    assert snapshot["session_version"] == 3
    assert snapshot["initial_source"]["artifact_id"] == str(artifact.id)


async def _published_material(session: AsyncSession, *, project: Project, user: User):
    """Publish an adopted version and link it into the consuming project."""
    from app.assets.public_asset_models import PublicAssetPublicationItem
    from app.assets.public_assets import (
        ProjectPublicAssetLinkService,
        PublicAssetService,
        PublicDisplay,
    )
    from tests.fixtures.public_asset_seed import _seed_asset

    version, media = await _seed_asset(session, project=project, owner=user, media_kind="video")
    from app.assets.source_use import SourceUseService

    await SourceUseService(session, actor=user, project=project).declare(
        artifact_id=media.id, allowed_uses=["library_reference", "creation", "export"],
        statement="Licensed synthetic media", request_key="edit-material-license",
    )
    publication = await PublicAssetService(session, actor=user).publish(
        version.id,
        display=PublicDisplay(name="Hero take", description="", style_labels=[]),
    )
    item = (
        await session.scalars(
            select(PublicAssetPublicationItem).where(
                PublicAssetPublicationItem.publication_id == publication.id
            )
        )
    ).first()
    assert item is not None
    link, _created = await ProjectPublicAssetLinkService(
        session, actor=user, project_id=project.id
    ).create(
        publication_id=publication.id,
        local_label="hero",
        request_key=f"link-{uuid4().hex}",
    )
    return publication, item, link, media


@pytest.mark.asyncio
async def test_public_material_clip_resolves_through_the_project_link(
    session: AsyncSession,
) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    publication, item, link, media = await _published_material(session, project=project, user=user)
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    clip = _clip(shot, artifact)
    clip["source"] = {
        "kind": "public_material",
        "publication_id": str(publication.id),
        "publication_item_id": str(item.id),
        "public_asset_link_id": str(link.id),
    }
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [clip], "metadata": {}},
        expected_session_version=1,
    )
    snapshot = saved.timeline["clips"][0]["selection_snapshot"]
    assert snapshot["kind"] == "public_material"
    assert snapshot["artifact_id"] == str(media.id)
    assert snapshot["artifact_hash"] == media.content_hash


@pytest.mark.asyncio
async def test_detached_public_link_or_withdrawn_publication_is_rejected(
    session: AsyncSession,
) -> None:
    from datetime import UTC, datetime

    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    publication, item, link, _media = await _published_material(session, project=project, user=user)
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    clip = _clip(shot, artifact)
    clip["source"] = {
        "kind": "public_material",
        "publication_id": str(publication.id),
        "publication_item_id": str(item.id),
        "public_asset_link_id": str(link.id),
    }

    from app.assets.public_asset_models import ProjectPublicAssetLink

    stored_link = await session.get(ProjectPublicAssetLink, link.id)
    assert stored_link is not None
    stored_link.detached_at = datetime.now(UTC)
    await session.flush()
    with pytest.raises(ValidationAppError) as detached:
        await adapter.save_timeline(
            project_id=project.id,
            session_id=row.id,
            timeline={"schema_version": 2, "clips": [clip], "metadata": {}},
            expected_session_version=1,
        )
    assert detached.value.details["code"] == "EDIT_SOURCE_NOT_ADOPTED"
    await session.rollback()

    project2, user2, shot2, artifact2 = await _shot(session)
    assert artifact2 is not None
    publication2, item2, link2, _media2 = await _published_material(
        session, project=project2, user=user2
    )
    adapter2 = EditingAdapter(session)
    row2 = await adapter2.create_session(project_id=project2.id, user_id=user2.id, name="Edit")
    withdrawn = _clip(shot2, artifact2)
    withdrawn["source"] = {
        "kind": "public_material",
        "publication_id": str(publication2.id),
        "publication_item_id": str(item2.id),
        "public_asset_link_id": str(link2.id),
    }
    from app.assets.public_asset_models import PublicAssetPublication

    stored_publication = await session.get(PublicAssetPublication, publication2.id)
    assert stored_publication is not None
    stored_publication.status = "withdrawn"
    stored_publication.withdrawn_at = datetime.now(UTC)
    await session.flush()
    with pytest.raises(ValidationAppError) as revoked:
        await adapter2.save_timeline(
            project_id=project2.id,
            session_id=row2.id,
            timeline={"schema_version": 2, "clips": [withdrawn], "metadata": {}},
            expected_session_version=1,
        )
    assert revoked.value.details["code"] == "EDIT_SOURCE_NOT_ADOPTED"


@pytest.mark.asyncio
async def test_scope_switch_narrows_only_when_every_clip_belongs(
    session: AsyncSession,
) -> None:
    """Switching episode must refuse, not silently drop, a foreign clip."""
    from app.assets.models import Episode

    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    episode = await session.scalar(select(Episode).where(Episode.project_id == project.id))
    other = Episode(project_id=project.id, episode_number=2, title="E2", synopsis="")
    session.add(other)
    await session.flush()
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
        expected_session_version=1,
    )
    assert saved.version == 2

    # The clip's shot lives in episode 1, so episode 2 must reject the switch.
    with pytest.raises(ValidationAppError) as rejected:
        await adapter.switch_episode(
            project_id=project.id,
            session_id=row.id,
            episode_id=other.id,
            expected_session_version=2,
        )
    assert rejected.value.details["code"] == "EDIT_SCOPE_SWITCH_REJECTED"
    assert rejected.value.details["clip_ids"] == ["clip-1"]

    # Narrowing to its own episode is accepted and bumps the version.
    narrowed = await adapter.switch_episode(
        project_id=project.id,
        session_id=row.id,
        episode_id=episode.id,
        expected_session_version=2,
    )
    assert narrowed.episode_id == episode.id
    assert narrowed.version == 3

    # Widening back to project scope is always allowed.
    widened = await adapter.switch_episode(
        project_id=project.id,
        session_id=row.id,
        episode_id=None,
        expected_session_version=3,
    )
    assert widened.episode_id is None
    assert widened.version == 4


@pytest.mark.asyncio
async def test_scope_switch_keeps_the_version_conflict_contract(
    session: AsyncSession,
) -> None:
    project, user, _shot_row, _artifact = await _shot(session)
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    with pytest.raises(ConflictError):
        await adapter.switch_episode(
            project_id=project.id,
            session_id=row.id,
            episode_id=None,
            expected_session_version=9,
        )


@pytest.mark.asyncio
async def test_building_a_session_for_one_episode_scopes_it(session: AsyncSession) -> None:
    from app.assets.models import Episode
    from app.editing.timeline_builder import build_edit_session_for_project

    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    episode = await session.scalar(select(Episode).where(Episode.project_id == project.id))
    assert episode is not None

    built = await build_edit_session_for_project(
        session, project_id=project.id, user_id=user.id, episode_id=episode.id
    )
    assert len(built["clips"]) == 1
    row = await EditingAdapter(session).load_timeline(
        project_id=project.id, session_id=UUID(str(built["session_id"]))
    )
    assert row.episode_id == episode.id

    with pytest.raises(ValidationAppError) as unknown:
        await build_edit_session_for_project(
            session, project_id=project.id, user_id=user.id, episode_id=uuid4()
        )
    assert unknown.value.details["code"] == "EDIT_EPISODE_NOT_FOUND"


@pytest.mark.asyncio
async def test_save_keeps_the_version_conflict_contract(session: AsyncSession) -> None:
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    with pytest.raises(ConflictError):
        await adapter.save_timeline(
            project_id=project.id,
            session_id=row.id,
            timeline={"schema_version": 2, "clips": [_clip(shot, artifact)], "metadata": {}},
            expected_session_version=7,
        )


async def test_typed_soundtrack_observation_uses_the_adopted_audio(session: AsyncSession) -> None:
    from app.production.edit_render_plan import build_render_plan

    project, user, shot, video = await _shot(session)
    assert video is not None
    asset, version, sound, reference = await _adopted_version(session, project=project, user=user)
    sound.artifact_type = "audio"
    sound.mime_type = "audio/wav"
    await session.flush()
    editor = EditingAdapter(session)
    edit = await editor.create_session(project_id=project.id, user_id=user.id, name="有声剪辑")
    clip = _clip(shot, video)
    clip.update(
        audio_source={
            "kind": "asset_version",
            "asset_id": str(asset.id),
            "asset_version_id": str(version.id),
            "asset_version_reference_id": str(reference.id),
        },
        audio_volume=0.25,
        source_in_seconds=0.2,
        source_out_seconds=0.6,
        duration_seconds=0.4,
        audio_selection_snapshot={"artifact_id": str(video.id)},
    )
    saved = await editor.save_timeline(
        project_id=project.id,
        session_id=edit.id,
        timeline={"schema_version": 2, "clips": [clip]},
        expected_session_version=1,
    )
    item = saved.timeline["clips"][0]
    assert item["selection_snapshot"]["artifact_id"] == str(video.id)
    assert item["audio_selection_snapshot"]["artifact_id"] == str(sound.id)
    plan = build_render_plan(
        edit_session_id=edit.id,
        timeline_version=saved.version,
        timeline_hash="f" * 64,
        episode_id=None,
        document=saved.timeline,
    )
    assert plan.instructions[0].audio_artifact_id == str(sound.id)
    assert plan.instructions[0].audio_volume == 0.25


def test_private_edit_origin_graph_distinguishes_shared_ancestors_from_cycles() -> None:
    from app.assets.private_edit_media import _bounded_private_graph

    latest, left, right, shared = (uuid4() for _ in range(4))
    diamond = {latest: {left, right}, left: {shared}, right: {shared}, shared: set()}
    assert _bounded_private_graph(diamond)
    assert not _bounded_private_graph({**diamond, shared: {left}})
    assert not _bounded_private_graph({**diamond, shared: {shared}})
    assert not _bounded_private_graph({latest: {shared}})


def test_private_edit_origin_graph_limits_long_paths_even_with_shortcuts() -> None:
    from app.assets.private_edit_media import _bounded_private_graph

    chain = [uuid4() for _ in range(34)]
    graph = {item: {parent} for item, parent in zip(chain[:-1], chain[1:], strict=True)}
    graph[chain[-1]] = set()
    graph[chain[0]].update(chain[2:])
    assert not _bounded_private_graph(graph)
    assert _bounded_private_graph({**graph, chain[-2]: set()})
