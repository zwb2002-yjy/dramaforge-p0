"""Execution-branch helpers shared by shot dependency resolution.

Formal and experimental NodeRuns share one Production Graph. These helpers
keep that single execution path while preventing an experiment from silently
becoming the formal source of truth. Experimental runs may reuse formal
upstream artifacts, but formal runs never consume an unadopted experiment.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.execution_branch import experiment_id, is_experiment_run

if TYPE_CHECKING:
    from app.execution.models import NodeRun


async def is_retired_experiment_run(session: AsyncSession, run: NodeRun) -> bool:
    if is_experiment_run(run.input_snapshot):
        return True
    from app.production.models import ExperimentBranch

    # Historical adoption queued formal downstream and missing prerequisite
    # runs. The accepted decision persisted their exact IDs on the same project.
    recorded = await session.scalars(select(
        ExperimentBranch.comparison["downstream_run_ids"],
    ).where(ExperimentBranch.project_id == run.project_id))
    run_id = str(run.id)
    return any(isinstance(run_ids, list) and run_id in run_ids for run_ids in recorded)


def branch_priority(
    candidate_snapshot: Mapping[str, Any] | None,
    target_snapshot: Mapping[str, Any] | None,
) -> int | None:
    """Return branch preference or ``None`` when a candidate is ineligible.

    An experimental target first prefers runs from the same experiment and may
    fall back to formal inputs. A formal target accepts formal runs only.
    """

    candidate_experiment = experiment_id(candidate_snapshot)
    target_experiment = experiment_id(target_snapshot)
    if target_experiment is None:
        return 2 if candidate_experiment is None else None
    if candidate_experiment == target_experiment:
        return 2
    if candidate_experiment is None:
        return 1
    return None
