"""Bind new Workflow turns to the durable business-step engine."""

from typing import Literal

from app.config import Settings
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.models import DirectorRuntimeControl
from app.director.runtime.versions import WORKFLOW_STEPS, bound_state, engine_version
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError

DirectorEngine = Literal["python"]


class DirectorEngineRouter:
    def __init__(
        self,
        *,
        settings: Settings,
        controls: DirectorRuntimeControlService,
    ) -> None:
        self._settings = settings
        self._controls = controls

    async def bind_new(
        self,
        turn: DirectorTurn,
        *,
        created: bool,
    ) -> DirectorRuntimeControl:
        if turn.runtime_execution_id is not None:
            self.engine_for(turn)
            assert turn.runtime_execution_id is not None
            return await self._controls.bind(
                project_id=turn.project_id,
                turn_id=turn.id,
                engine_version=str(turn.engine_version),
                state_schema_version=str(turn.state_schema_version),
            )
        if created and turn.engine_version is None and turn.state_schema_version is None:
            return await self._controls.bind(
                project_id=turn.project_id,
                turn_id=turn.id,
                engine_version=engine_version(WORKFLOW_STEPS),
                state_schema_version=WORKFLOW_STEPS,
            )
        raise ConflictError(
            "Director turn engine binding is invalid",
            details={"code": "DIRECTOR_ENGINE_BINDING_INVALID"},
        )

    @staticmethod
    def engine_for(turn: DirectorTurn) -> DirectorEngine:
        if bound_state(turn) == WORKFLOW_STEPS:
            return "python"
        raise ConflictError(
            "Director turn is bound to an unsupported engine",
            details={
                "code": "DIRECTOR_ENGINE_VERSION_UNSUPPORTED",
                "engine_version": turn.engine_version,
                "state_schema_version": turn.state_schema_version,
            },
        )


__all__ = ["DirectorEngine", "DirectorEngineRouter"]
