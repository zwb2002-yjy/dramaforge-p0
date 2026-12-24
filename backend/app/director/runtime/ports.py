"""Application runtime boundary; adapters own scheduling and deduplication."""

from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.contracts.director_runtime import (
    ResumeSignal,
    RuntimeInput,
)
from app.contracts.production_commands import ExecutionReceipt
from app.contracts.production_facts import ExecutionFact


class RuntimeProposalFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    proposal_id: UUID | None
    proposal_version: int
    command_key: str | None = None
    persisted_decision: Literal["accept", "reject"] | None = None
    next_action: Literal["complete", "execute"] = "complete"


class RuntimeDecisionFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: Literal["accept", "reject"]
    decision_version: int
    next_action: Literal["complete", "execute"] = "execute"


class DirectorRuntimeToolPort(Protocol):
    async def propose(self, request: RuntimeInput) -> RuntimeProposalFact: ...

    async def decision(self, signal: ResumeSignal) -> RuntimeDecisionFact: ...

    async def submit_execution(
        self,
        *,
        request: RuntimeInput,
        proposal: RuntimeProposalFact,
        command_key: str,
    ) -> ExecutionReceipt: ...

    async def execution_fact(self, signal: ResumeSignal) -> ExecutionFact: ...


__all__ = [
    "DirectorRuntimeToolPort",
    "RuntimeDecisionFact",
    "RuntimeProposalFact",
]
