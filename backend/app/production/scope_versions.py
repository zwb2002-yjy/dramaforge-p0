"""One Director scope resolution and observed-version contract.

The execution-diagnostics read port (``application/run_facts.py``) and the
read-only model tools (``model_tools.py``) authorize a Director scope the same
way: they read the project through :class:`AgentReadService`, resolve the scope
entity, compare the caller's expected versions and report what they observed.
This module owns that one implementation so a scope never means two things.

``observed_versions`` rule
--------------------------
:func:`resolve_scope_versions` returns exactly the rows the scope itself names:
``project:{project_id}`` always, plus ``scene:{scene_id}`` for a scene scope and
``shot:{shot_id}`` for a shot scope. A ``project``/``story`` scope names no
further row. The helper never invents a key for a row the scope does not name,
so every caller reports the same base keys for the same scope. A call site that
observes one more row for its own request (execution diagnostics and a compile
preview both read their request shot) adds that ``shot:{shot_id}`` entry itself
and calls :func:`require_expected_versions` again, so the extra entry is
compared as well. Two callers of the same scope therefore differ only by the
rows they actually read.

Only keys present in ``expected_versions`` are compared: a version the caller
did not pin is reported but never rejects the read. A mismatch raises
``ConflictError`` with ``details["code"] == "CONTEXT_STALE"``; an entity outside
the authorized scope raises ``ValidationAppError`` with ``details["code"] ==
"ToolPermissionDenied"``. Both codes are model-visible and must stay stable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from app.access.models import Project
from app.assets.agent_read_service import AgentReadService
from app.assets.models import Scene, Shot
from app.shared.errors import ConflictError, ValidationAppError

ScopeType = Literal["project", "story", "scene", "shot"]


def stale_context() -> ConflictError:
    """The one CONTEXT_STALE error for a Director read that is out of date."""
    return ConflictError(
        "Model, binding or observed version changed; inspect current facts again.",
        details={"code": "CONTEXT_STALE"},
    )


def _denied(message: str) -> ValidationAppError:
    return ValidationAppError(message, details={"code": "ToolPermissionDenied"})


@dataclass(frozen=True)
class ScopeVersions:
    """The authorized project plus the versions the scope itself names."""

    project: Project
    observed: dict[str, int]
    scene_id: UUID | None = None
    shot_id: UUID | None = None


def require_expected_versions(
    expected_versions: Mapping[str, int], observed: Mapping[str, int],
) -> None:
    """Reject the read when a version the caller pinned differs from the observed one."""
    for key, version in observed.items():
        if key in expected_versions and expected_versions[key] != version:
            raise stale_context()


def require_shot_in_scope(shot: Shot, versions: ScopeVersions) -> None:
    """Reject a request shot the resolved scope does not contain.

    A scene scope contains its own shots, a shot scope contains only itself, and
    a project or story scope contains every shot of the project, which
    :meth:`AgentReadService.shot` already restricted to the project.
    """
    if versions.scene_id is not None and shot.scene_id != versions.scene_id:
        raise _denied("Shot outside Director scope")
    if versions.shot_id is not None and shot.id != versions.shot_id:
        raise _denied("Shot outside Director scope")


async def resolve_scope_versions(
    reader: AgentReadService,
    *,
    scope_type: ScopeType,
    scope_entity_id: UUID,
    expected_versions: Mapping[str, int],
) -> ScopeVersions:
    """Authorize one Director scope, compare its pinned versions and observe it.

    Reading the project first enforces actor, workspace and project access and
    raises ``NotFoundError`` when any of them is unavailable. See the module
    docstring for the ``observed_versions`` rule.
    """
    project = await reader.project()
    observed = {f"project:{project.id}": project.version}
    scene: Scene | None = None
    scope_shot: Shot | None = None
    if scope_type in {"project", "story"}:
        if scope_entity_id != project.id:
            raise _denied("Project scope mismatch")
    elif scope_type == "scene":
        scene = await reader.scene(scope_entity_id)
        observed[f"scene:{scene.id}"] = scene.version
    else:
        scope_shot = await reader.shot(scope_entity_id)
        observed[f"shot:{scope_shot.id}"] = scope_shot.version
    require_expected_versions(expected_versions, observed)
    return ScopeVersions(
        project=project,
        observed=observed,
        scene_id=None if scene is None else scene.id,
        shot_id=None if scope_shot is None else scope_shot.id,
    )
