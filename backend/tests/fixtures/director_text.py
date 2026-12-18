"""Assemble the real text binding resolver around a test-only registry."""

from functools import partial

from app.director.text_transport import DirectorTextRuntimeAdapter
from app.providers.model_profiles.resolver import ModelBindingResolver
from app.providers.registry import ModelRegistry
from sqlalchemy.ext.asyncio import AsyncSession


def text_adapter(
    session: AsyncSession, *, registry: ModelRegistry,
) -> DirectorTextRuntimeAdapter:
    return DirectorTextRuntimeAdapter(
        session, model_resolver_factory=partial(ModelBindingResolver, registry=registry),
    )
