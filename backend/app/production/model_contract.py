"""Read the exact project model contract through the execution resolver."""

from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.reference_capability import SUBJECT_REFERENCE_ROLE, SubjectReferenceLimitRead
from app.providers.capabilities import Capability
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.manifest import ModelCapabilityManifest, ModelManifest, to_v3_model_manifest
from app.providers.model_resolution import ExecutionModelResolver


def manifest_subject_reference_limit(
    manifest: ModelManifest,
    capability: Capability,
    mode_id: str | None,
) -> int:
    """Maximum subject (identity) references the model supports for a capability."""
    spec = manifest.capability_specs.get(capability)
    if spec is None:
        return 0
    slot = spec.mode_spec(mode_id).input_slots.get(SUBJECT_REFERENCE_ROLE)
    if slot is None:
        return 0
    if slot.maximum is None:
        return 2**31 - 1  # Preserve the historical unbounded projection.
    return slot.maximum


async def resolve_project_keyframe_reference_limit(
    session: AsyncSession,
    *,
    project: Project,
) -> SubjectReferenceLimitRead | None:
    """Expose only a local capacity read from the exact resolved keyframe manifest.

    Defer mode lookup until a shot actually needs an assessment, as before.
    The reader captures no session, credentials or provider transport.
    """
    resolution = await ExecutionModelResolver(session).resolve(
        project=project,
        capability=Capability.IMAGE_GENERATE,
        purpose="keyframe",
        mode_id=None,
    )
    if resolution.status != "RESOLVED" or resolution.catalog_entry_id is None:
        return None
    entry = await session.get(ModelCatalogEntry, resolution.catalog_entry_id)
    if entry is None or entry.lifecycle != "active":
        return None
    manifest = to_v3_model_manifest(
        ModelCapabilityManifest.model_validate(entry.capability_manifest_json),
        transport_profile_id=entry.protocol_profile,
    )
    return partial(manifest_subject_reference_limit, manifest, Capability.IMAGE_GENERATE, None)
