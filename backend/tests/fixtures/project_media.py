"""Configure an existing test project's normal media defaults through the current service."""

from uuid import UUID

from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.models import ProviderModelBinding
from sqlalchemy.ext.asyncio import AsyncSession


async def select_project_media(
    session: AsyncSession, project_id: UUID, binding: ProviderModelBinding
) -> None:
    service = ProductionModelProfileService(session)
    profile = await service.get_project_profile(project_id=project_id)
    if profile is None:
        profile = await service.create(
            workspace_id=binding.workspace_id,
            project_id=project_id,
            actor_id=binding.created_by,
            name="Project media",
            bindings={},
        )
    await service.update_media_config(
        profile_id=profile.id,
        expected_version=profile.version,
        actor_id=binding.created_by,
        image_model_binding_id=binding.id
        if binding.media_type == "image"
        else profile.image_model_binding_id,
        video_model_binding_id=binding.id
        if binding.media_type == "video"
        else profile.video_model_binding_id,
        voice_model_binding_id=profile.voice_model_binding_id,
        voice_options=dict(profile.voice_options),
    )
