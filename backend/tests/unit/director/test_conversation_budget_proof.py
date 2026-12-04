import pytest
from fastapi import HTTPException
from tests.unit.test_litellm_text_bridge import context_proxy as context_proxy


async def test_conversation_with_tools_uses_a_single_use_estimate_without_the_upstream_counter(
    context_proxy,
):
    proxy, deployment, upstream = context_proxy
    body = {
        "model": "managed-alias",
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": "请核对钟楼所在的场景。"}],
        "tools": [{"type": "function", "function": {"name": "scene_get"}}],
        "metadata": {"dramaforge_context_estimate": True},
    }

    await proxy.prewarm_verification(body, deployment)
    receipt = await proxy.check_request(body, deployment)
    assert receipt["counting_mode"] == "estimated"
    assert receipt["input_tokens"] > 0

    submitted = {**body, "metadata": {**body["metadata"], proxy.PROOF_KEY: receipt["proof"]}}
    await proxy.consume_proof(submitted, deployment)
    with pytest.raises(HTTPException) as repeated:
        await proxy.consume_proof(submitted, deployment)
    assert repeated.value.detail["generation_submitted"] is False
    assert upstream["calls"] == []
