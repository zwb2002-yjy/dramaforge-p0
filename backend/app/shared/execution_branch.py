"""Interpret the branch identity saved in an original execution snapshot."""

from collections.abc import Mapping


def experiment_id(snapshot: Mapping[str, object] | None) -> str | None:
    if not snapshot:
        return None
    value = snapshot.get("experiment_id")
    if value is None:
        return None
    return str(value).strip() or None


def is_experiment_run(snapshot: Mapping[str, object] | None) -> bool:
    return experiment_id(snapshot) is not None or (
        snapshot is not None and snapshot.get("execution_branch") == "experiment"
    )
