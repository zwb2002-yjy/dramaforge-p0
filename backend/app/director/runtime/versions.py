"""The supported persisted Director bindings and their control ownership."""

from importlib.metadata import version
from typing import Literal

from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError

LangGraphState = Literal[
    "director-agent-v1", "director-agent-v2",
    "director-runtime-state-v1", "director-runtime-state-v2",
]
AGENT_V1: LangGraphState = "director-agent-v1"
AGENT_V2: LangGraphState = "director-agent-v2"
WORKFLOW_V1: LangGraphState = "director-runtime-state-v1"
WORKFLOW_V2: LangGraphState = "director-runtime-state-v2"
_LANGGRAPH = version("langgraph")


AGENT_LOOP: Literal["director-agent-loop-v1"] = "director-agent-loop-v1"
WORKFLOW_STEPS: Literal["director-workflow-steps-v1"] = "director-workflow-steps-v1"
DirectorState = LangGraphState | Literal["director-agent-loop-v1", "director-workflow-steps-v1"]


def engine_version(state: DirectorState) -> str:
    if state in {AGENT_LOOP, WORKFLOW_STEPS}:
        return f"python:{state}"
    return f"langgraph:{_LANGGRAPH}:{state}"


def bound_state(turn: DirectorTurn) -> DirectorState:
    allowed = (
        (AGENT_V1, AGENT_V2, AGENT_LOOP) if turn.turn_kind == "agent"
        else (WORKFLOW_V1, WORKFLOW_V2, WORKFLOW_STEPS)
    )
    if turn.runtime_execution_id is not None:
        for state in allowed:
            if turn.state_schema_version == state and turn.engine_version == engine_version(state):
                return state
    raise ConflictError(
        "Director turn is bound to an unsupported engine",
        details={
            "code": "DIRECTOR_ENGINE_VERSION_UNSUPPORTED",
            "engine_version": turn.engine_version,
            "state_schema_version": turn.state_schema_version,
        },
    )
