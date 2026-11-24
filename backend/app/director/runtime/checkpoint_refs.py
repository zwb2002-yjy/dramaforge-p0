"""Exact promotion and isolated copying of committed v2 checkpoint positions."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.director.agent_audit import fingerprint
from app.director.runtime.models import DirectorRuntimeControl
from app.director.runtime.versions import AGENT_V2, WORKFLOW_V2, LangGraphState, engine_version
from app.shared.errors import ConflictError


class CheckpointRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    thread_id: str = Field(min_length=1, max_length=240)
    checkpoint_ns: str = Field(max_length=120)
    checkpoint_id: str = Field(min_length=1, max_length=200)
    state_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    engine_version: str = Field(min_length=1, max_length=120)
    state_schema_version: LangGraphState
    lease_epoch: int = Field(ge=1)
    runtime_revision: int = Field(ge=1)

    def config(self) -> RunnableConfig:
        return {
            "configurable": {
                "thread_id": self.thread_id,
                "checkpoint_ns": self.checkpoint_ns,
                "checkpoint_id": self.checkpoint_id,
            },
        }


def epoch_key(*, project: object, turn: object, execution: object, epoch: int) -> str:
    return f"dramaforge:{project}:{turn}:{execution}:epoch:{epoch}"


def checkpoint_problem(code: str = "DIRECTOR_CHECKPOINT_UNAVAILABLE") -> ConflictError:
    return ConflictError(
        "Director checkpoint is unavailable for this execution",
        details={"code": code},
    )


def reference_from_snapshot(
    *, config: RunnableConfig, values: object, state: LangGraphState,
    epoch: int, revision: int,
) -> CheckpointRef:
    position = config.get("configurable", {})
    return CheckpointRef(
        thread_id=cast(str, position.get("thread_id")),
        checkpoint_ns=cast(str, position.get("checkpoint_ns", "")),
        checkpoint_id=cast(str, position.get("checkpoint_id")),
        state_hash=fingerprint(values), engine_version=engine_version(state),
        state_schema_version=state, lease_epoch=epoch, runtime_revision=revision,
    )


def validate_reference(control: DirectorRuntimeControl, ref: CheckpointRef) -> None:
    thread = epoch_key(
        project=control.project_id, turn=control.turn_id,
        execution=control.runtime_execution_id, epoch=ref.lease_epoch,
    )
    if (
        control.state_schema_version not in {AGENT_V2, WORKFLOW_V2}
        or ref.state_schema_version != control.state_schema_version
        or ref.engine_version != control.engine_version
        or ref.thread_id != thread
        or ref.lease_epoch > control.lease_epoch
    ):
        raise checkpoint_problem("DIRECTOR_CHECKPOINT_UNSUPPORTED")


def read_reference(control: DirectorRuntimeControl) -> CheckpointRef | None:
    if control.checkpoint_ref is None:
        return None
    try:
        ref = CheckpointRef.model_validate(control.checkpoint_ref)
    except ValidationError as exc:
        raise checkpoint_problem() from exc
    validate_reference(control, ref)
    return ref


async def fork_committed_checkpoint(
    saver: BaseCheckpointSaver[Any], ref: CheckpointRef, *, thread_id: str,
) -> RunnableConfig:
    """Copy one checked position and its local interrupt writes into a fresh epoch."""
    target = cast(RunnableConfig, {
        "configurable": {"thread_id": thread_id, "checkpoint_ns": ref.checkpoint_ns},
    })
    src = await saver.aget_tuple(ref.config())
    if src is None or await saver.aget_tuple(target) is not None:
        raise checkpoint_problem()
    config = await saver.aput(
        target, src.checkpoint, src.metadata, src.checkpoint["channel_versions"],
    )
    local_writes: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    for task, key, value in src.pending_writes or ():
        local_writes[task].append((key, value))
    for task, writes in local_writes.items():
        await saver.aput_writes(config, writes, task)
    return config
