"""Embedding is optional and cannot send a query without scoped destination admission."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.assets.retrieval_embedding import (
    EmbeddingUnavailable,
    GatewayEmbedding,
    configured_embedding,
)
from app.config import Settings


def test_default_embedding_is_disabled():
    assert configured_embedding(Settings()) is None


async def test_external_embedding_rejects_unapproved_destination_before_sending_model_input(
    monkeypatch,
):
    revision = str(uuid4())
    destination = uuid4()
    seen = []

    async def handler(request):
        seen.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})
        return httpx.Response(200, json={
            "model": "embedding", "revision": revision, "origin": "https://unapproved.invalid",
            "fingerprint": "a" * 64, "location": "external",
        })

    port = GatewayEmbedding(Settings(
        litellm_gateway_url="http://proxy.invalid", litellm_api_key="synthetic",
        litellm_embedding_model="embedding", litellm_embedding_revision=revision,
        litellm_embedding_dimensions=2, litellm_embedding_location="external",
    ), destination_revision_id=destination, transport=httpx.MockTransport(handler))
    project = SimpleNamespace(workspace_id=uuid4(), allow_external_cloud=False)
    session = AsyncMock()
    assert not await port.authorize_destination(session, project)
    assert seen == []
    project.allow_external_cloud = True
    session.execute.return_value = Mock()
    session.execute.return_value.one_or_none.return_value = SimpleNamespace(
        upstream_origin="https://approved.invalid", purposes=["research_text"],
    )
    monkeypatch.setattr(
        "app.assets.retrieval_embedding.EgressAdmission.decide",
        AsyncMock(return_value=SimpleNamespace(allowed=True)),
    )
    assert not await port.authorize_destination(session, project)
    with pytest.raises(EmbeddingUnavailable, match="no project admission"):
        await port.embed(["restricted passage"])
    assert seen == ["GET"]
    session.execute.return_value.one_or_none.return_value = SimpleNamespace(
        upstream_origin="https://unapproved.invalid", purposes=["director_text"],
    )
    assert not await port.authorize_destination(session, project)
    assert seen == ["GET"]
    session.execute.return_value.one_or_none.return_value.purposes = ["research_text"]
    assert await port.authorize_destination(session, project)
    assert await port.embed(["allowed passage"]) == [[1.0, 0.0]]
    assert seen == ["GET", "GET", "POST"]
