"""Shared text route and context-window facts; no adapter or transport code."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

TEXT_CONTEXT_BUDGET_ERRORS = frozenset({
    "DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "DIRECTOR_MODEL_CONTEXT_UNKNOWN",
    "DIRECTOR_TOKEN_CONTENT_UNSUPPORTED", "DIRECTOR_CONTEXT_CONTRACT_STALE",
    "DIRECTOR_TOKEN_CONTEXT_LIMIT", "DIRECTOR_TOKEN_COUNT_UNAVAILABLE",
    "DIRECTOR_TOKEN_OPTION_UNSUPPORTED",
})


@dataclass(frozen=True, slots=True)
class TextBindingFacts:
    """Identity evidence from the chosen text route, not a new binding or grant."""

    model_id: str
    source: str
    profile_id: UUID | None
    profile_version: int | None
    native_options: dict[str, Any]
    manifest_version: str
    provider_id: str | None
    metadata: Mapping[str, object]


class TextContextContract(BaseModel):
    """Explicit per-connection input-window contract; missing facts stay unknown."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["unverified", "strict"] = "unverified"
    counter_profile: Literal["vllm_chat_render_text_v1"] | None = None
    counter_version: Literal[
        "vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389"
    ] | None = None
    context_window_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    max_input_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    max_output_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    reserved_output_tokens: int = Field(default=4096, strict=True, ge=1, le=2147483647)
    tokenizer_config_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    deployment_evidence_ref: str | None = Field(default=None, min_length=1, max_length=240)

    @model_validator(mode="after")
    def complete_strict_contract(self) -> Self:
        if self.mode == "unverified" and self.context_window_tokens is not None:
            if self.reserved_output_tokens >= self.context_window_tokens:
                raise ValueError("Output reservation must leave room for input")
            if (self.max_input_tokens or 0) > self.context_window_tokens:
                raise ValueError("Input limit cannot exceed the model window")
        if self.mode == "strict":
            if (
                self.counter_profile is None or self.counter_version is None
                or self.context_window_tokens is None or self.max_output_tokens is None
                or self.tokenizer_config_hash is None or not self.deployment_evidence_ref
            ):
                raise ValueError(
                    "Strict checking requires a verified controlled-deployment contract",
                )
            if not (
                self.reserved_output_tokens <= self.max_output_tokens <= self.context_window_tokens
            ):
                raise ValueError("Output reservation and limit must fit the model window")
            if (
                self.max_input_tokens is not None
                and self.max_input_tokens > self.context_window_tokens
            ):
                raise ValueError("Input limit cannot exceed the model window")
        return self

    def fingerprint(self) -> str:
        return sha256(json.dumps(
            self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()


class TextContextBudgetReceipt(BaseModel):
    """Non-content proof for the exact outgoing request, not generation authorization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    counting_mode: Literal["exact", "proven_upper_bound", "estimated", "unknown"]
    contract_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_tokens: int | None = Field(default=None, strict=True, ge=0)
    reserved_output_tokens: int = Field(strict=True, ge=1)
    context_window_tokens: int | None = Field(default=None, strict=True, ge=1)
    counter_version: str | None = None
    # The Proxy holds this non-replayable proof only until the matching generation request.
    proof: str | None = Field(default=None, max_length=128, exclude=True, repr=False)
