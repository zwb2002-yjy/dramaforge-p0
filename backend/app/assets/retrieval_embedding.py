"""Use one explicitly configured LiteLLM deployment for optional library embeddings."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from uuid import UUID

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_admission import EgressAdmission
from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project
from app.config import Settings
from app.providers.litellm_gateway.client import LiteLLMGatewayClient


class EmbeddingUnavailable(RuntimeError):
    """The query can continue using lexical retrieval."""


class EmbeddingDeployment(BaseModel):
    model: str
    revision: str
    origin: str
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    location: str


class GatewayEmbedding:
    def __init__(
        self, settings: Settings, *, destination_revision_id: UUID | None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._gateway = LiteLLMGatewayClient(settings=settings, transport=transport)
        self._model = settings.litellm_embedding_model
        self._revision = settings.litellm_embedding_revision
        self._dimensions = settings.litellm_embedding_dimensions
        self._location = settings.litellm_embedding_location
        self._destination = destination_revision_id
        self._deployment: EmbeddingDeployment | None = None

    @property
    def model_key(self) -> str:
        identity = json.dumps([self._model, self._revision, self._dimensions, self._location])
        return hashlib.sha256(identity.encode()).hexdigest()

    @property
    def local_only(self) -> bool:
        return self._location == "local"

    @property
    def destination_revision_id(self) -> UUID | None:
        return self._destination

    async def _discover(self) -> EmbeddingDeployment:
        try:
            deployment = EmbeddingDeployment.model_validate(
                await self._gateway.embedding_configuration(),
            )
        except (httpx.HTTPError, ValueError):
            raise EmbeddingUnavailable("Embedding deployment could not be verified") from None
        if (deployment.model, deployment.revision, deployment.location) != (
            self._model, self._revision, self._location,
        ):
            raise EmbeddingUnavailable("Embedding deployment identity changed")
        return deployment

    async def authorize_destination(self, session: AsyncSession, project: Project) -> bool:
        if self.local_only:
            return True
        self._deployment = None
        if self._destination is None or not getattr(project, "allow_external_cloud", False):
            return False
        destination = (await session.execute(select(
            ProviderDestinationRevision.upstream_origin, ProviderDestinationRevision.purposes,
        ).where(
                ProviderDestinationRevision.id == self._destination,
                ProviderDestinationRevision.workspace_id == project.workspace_id,
                ProviderDestinationRevision.processing_location == "external",
        ))).one_or_none()
        if destination is None or "research_text" not in destination.purposes:
            return False
        decision = await EgressAdmission(session).decide(
            project, purpose="research_text", processing_location="external",
            destination_id=self._destination,
        )
        if not decision.allowed:
            return False
        deployment = await self._discover()
        if deployment.origin != destination.upstream_origin:
            return False
        self._deployment = deployment
        return True

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        if not texts:
            return []
        if len(texts) > 32 or any(not text or len(text) > 16000 for text in texts):
            raise EmbeddingUnavailable("Embedding input exceeds service limits")
        deployment = self._deployment
        if deployment is None:
            if not self.local_only:
                raise EmbeddingUnavailable("External embedding has no project admission")
            deployment = self._deployment = await self._discover()
        try:
            payload = await self._gateway.embeddings(
                model=self._model, inputs=list(texts), fingerprint=deployment.fingerprint,
            )
            vectors = payload.get("data")
            if not isinstance(vectors, list) or len(vectors) != len(texts):
                raise ValueError
            ordered = {}
            for item in vectors:
                if not isinstance(item, dict):
                    raise ValueError
                index, vector = item.get("index"), item.get("embedding")
                if (
                    type(index) is not int or not 0 <= index < len(texts) or index in ordered
                    or not isinstance(vector, list) or len(vector) != self._dimensions
                    or any(type(value) not in {int, float} or not math.isfinite(value)
                           for value in vector)
                ):
                    raise ValueError
                ordered[index] = [float(value) for value in vector]
        except (httpx.HTTPError, ValueError, OverflowError):
            raise EmbeddingUnavailable("Embedding response was unavailable or invalid") from None
        return [ordered[index] for index in range(len(texts))]


def configured_embedding(settings: Settings) -> GatewayEmbedding | None:
    if not all((
        settings.litellm_gateway_url, settings.litellm_api_key, settings.litellm_embedding_model,
        settings.litellm_embedding_revision, settings.litellm_embedding_dimensions,
    )):
        return None
    destination = None
    if settings.litellm_embedding_location == "external":
        try:
            destination = UUID(settings.litellm_embedding_destination_revision_id)
        except ValueError:
            return None
    return GatewayEmbedding(settings, destination_revision_id=destination)
