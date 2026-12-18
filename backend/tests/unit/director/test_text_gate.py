"""Director text submission gates reuse the shared per-loop semaphore."""

from app.director.text_gate import TEXT_CONNECTION_CONCURRENCY, text_submission_gate


async def test_text_gate_is_shared_per_connection_revision():
    first = text_submission_gate({"connection_revision_id": "rev-1"})
    assert first is text_submission_gate({"connection_revision_id": "rev-1"})
    assert first is not text_submission_gate({"connection_revision_id": "rev-2"})
    assert first is not text_submission_gate({"model_id": "model-1"})
    assert TEXT_CONNECTION_CONCURRENCY == 4
