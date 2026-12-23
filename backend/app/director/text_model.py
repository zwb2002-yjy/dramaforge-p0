"""Text dispatch and binding interfaces consumed by Director."""

from typing import Protocol
from uuid import UUID

from app.providers.contracts.common import ExecutionContext, ProviderCreateResult
from app.providers.contracts.text import TextGenerateRequest
from app.shared.text_binding import TextBindingFacts


class TextModelPort(Protocol):
    async def generate(
        self, *, request: TextGenerateRequest, model_id: str, context: ExecutionContext,
    ) -> ProviderCreateResult: ...


class TextBindingResolver(Protocol):
    """Give Director the selected facts and dispatch port, never the registry."""

    async def resolve_text(
        self, *, workspace_id: UUID, project_id: UUID, slot: str,
    ) -> tuple[TextBindingFacts, TextModelPort]: ...
