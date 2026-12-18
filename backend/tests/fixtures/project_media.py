"""Configure an existing test project's normal media defaults through the current service."""

from uuid import UUID

from app.access.models import Project
from app.providers.model_profiles.schemas import ProjectProfileUpdate
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.models import ProviderModelBinding
from sqlalchemy.ext.asyncio import AsyncSession


async def select_project_media(
    session: AsyncSession, project_id: UUID, binding: ProviderModelBinding
) -> None:
    service = ProductionModelProfileService(session)
    project = await session.get(Project, project_id)
    assert project is not None
    profile = await service.get_project_profile(project_id=project_id)
    await service.save_project_configuration(
        project=project,
        actor_id=binding.created_by,
        body=ProjectProfileUpdate.model_validate(
            {
                "expected_version": profile.version if profile else 0,
                "media": {binding.media_type: {"model_binding_id": binding.id}},
            }
        ),
    )
