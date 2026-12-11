"""The execution status vocabulary and the shared NodeRun fact projection.

``app.contracts.production_facts`` declares the status vocabulary once and every
read projection validates against it. These tests fail if the declared values
drift from the database enum, if a decision subset leaves the vocabulary, or if a
projection starts inventing a status the database cannot store.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args
from uuid import uuid4

import pytest
from app.contracts.production_facts import (
    ACTIVE_NODE_RUN_STATUSES,
    IN_FLIGHT_PROVIDER_STATUSES,
    NODE_RUN_STATUSES,
    PROVIDER_OPERATION_STATUSES,
    NodeRunFact,
)
from app.execution.models import NodeRun, ProviderOperation
from app.production.trace_query import node_run_fact
from pydantic import ValidationError
from sqlalchemy import Enum as SAEnum


def test_node_run_status_vocabulary_equals_the_database_enum() -> None:
    """The declared vocabulary is exactly what ``node_runs.status`` can store.

    ``tests/integration/test_alembic_metadata_pg.py`` proves this metadata
    matches the migrated PostgreSQL enum; this test proves the read vocabulary
    matches the metadata, so the two together pin the wire values to the DB.
    """
    column_type = NodeRun.__table__.c.status.type
    assert isinstance(column_type, SAEnum)
    assert column_type.name == "node_run_status"
    assert tuple(column_type.enums) == NODE_RUN_STATUSES
    # ``unknown_submission`` is a ProviderOperation outcome, never a run status.
    assert "unknown_submission" not in NODE_RUN_STATUSES


def test_provider_operation_status_vocabulary_equals_the_database_enum() -> None:
    column_type = ProviderOperation.__table__.c.status.type
    assert isinstance(column_type, SAEnum)
    assert column_type.name == "provider_operation_status"
    assert tuple(column_type.enums) == PROVIDER_OPERATION_STATUSES


def test_decision_status_subsets_stay_inside_the_declared_vocabulary() -> None:
    """Subsets are decisions, not a second copy: a typo must fail here or in mypy."""
    assert set(NODE_RUN_STATUSES) >= ACTIVE_NODE_RUN_STATUSES
    assert set(PROVIDER_OPERATION_STATUSES) >= IN_FLIGHT_PROVIDER_STATUSES
    assert set(ACTIVE_NODE_RUN_STATUSES) < set(NODE_RUN_STATUSES)
    assert set(IN_FLIGHT_PROVIDER_STATUSES) < set(PROVIDER_OPERATION_STATUSES)


def _run(**overrides: object) -> NodeRun:
    values: dict[str, object] = {
        "id": uuid4(),
        "created_at": datetime.now(UTC),
        "status": "queued",
        "input_snapshot": {"node_key": "video"},
    }
    values.update(overrides)
    return NodeRun(**values)  # type: ignore[arg-type]


def _operation(**overrides: object) -> ProviderOperation:
    values: dict[str, object] = {
        "id": uuid4(),
        "attempt_no": 1,
        "status": "created",
    }
    values.update(overrides)
    return ProviderOperation(**values)  # type: ignore[arg-type]


def test_fact_projects_the_stored_run_and_operation() -> None:
    run = _run(status="failed", error_code="PROVIDER_CREATE_FAILED")
    operation = _operation(attempt_no=2, status="unknown_submission")

    fact = node_run_fact(run, operation)

    assert fact.node_run_id == run.id
    assert fact.node_key == "video"
    assert fact.status == "failed"
    assert fact.operation_id == operation.id
    assert fact.operation_attempt == 2
    assert fact.operation_status == "unknown_submission"
    assert fact.operation_outcome_unknown is True
    assert fact.error_code == "PROVIDER_CREATE_FAILED"


def test_fact_without_an_operation_reports_no_operation_facts() -> None:
    fact = node_run_fact(_run(status="cached"), None)

    assert fact.operation_id is None
    assert fact.operation_attempt is None
    assert fact.operation_status is None
    assert fact.operation_outcome_unknown is False


def test_fact_keeps_the_error_summary_redaction_of_the_trace() -> None:
    run = _run(
        status="failed",
        error_code="PROVIDER_CREATE_FAILED",
        error_summary="Agnes video HTTP 503; no task ID: Old private prompt fragment",
    )

    fact = node_run_fact(run, _operation(status="failed"))

    assert fact.error_summary == "Agnes video HTTP 503; no task ID"
    assert "Old private prompt fragment" not in fact.model_dump_json()


@pytest.mark.parametrize("status", ["blocked_budget", "succeeded", "unrecognized", ""])
def test_fact_rejects_a_run_status_the_database_cannot_store(status: str) -> None:
    """A retired or invented status must fail, never be published as ``unrecognized``."""
    with pytest.raises(ValidationError):
        node_run_fact(_run(status=status), None)


@pytest.mark.parametrize("status", ["late_completed", "unrecognized", ""])
def test_fact_rejects_an_operation_status_the_database_cannot_store(status: str) -> None:
    with pytest.raises(ValidationError):
        node_run_fact(_run(), _operation(status=status))


def test_fact_status_fields_are_typed_with_the_declared_vocabulary() -> None:
    """The fact model, not just its values, uses the shared vocabulary."""
    fields = NodeRunFact.model_fields
    assert get_args(fields["status"].annotation) == NODE_RUN_STATUSES
    optional_status = [
        member for member in get_args(fields["operation_status"].annotation)
        if member is not type(None)
    ]
    assert len(optional_status) == 1
    assert get_args(optional_status[0]) == PROVIDER_OPERATION_STATUSES
