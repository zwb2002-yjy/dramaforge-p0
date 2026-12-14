"""Sample recorded prompt usage of the bound model for context calibration."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from app.director.agent_budget import (
    CALIBRATION_SAMPLE_LIMIT,
    ContextCalibration,
    calibrate_tokens,
)
from app.director.invocation_models import DirectorInvocation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# Image tokens do not scale with request bytes, so such calls are no evidence.
_VISUAL_EVIDENCE = ("media_parts", "history_media")


def calibration_samples(
    rows: Iterable[Sequence[object]], *, model_resolution: dict[str, object],
) -> list[tuple[int, int]]:
    """Keep (prompt tokens, request bytes) of text-only calls that used this exact model."""
    samples: list[tuple[int, int]] = []
    for usage, byte_count, resolution, *visual in rows:
        if resolution != model_resolution or any(value is not None for value in visual):
            continue
        tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if type(tokens) is int and tokens > 0 and type(byte_count) is int and byte_count > 0:
            samples.append((tokens, byte_count))
    return samples


async def sample_context_calibration(
    session: AsyncSession, *, project_id: UUID, model_resolution: dict[str, object],
) -> ContextCalibration | None:
    """Read the most recent completed calls once, at admission, without their transcripts."""
    snapshot = DirectorInvocation.request_snapshot
    rows = (await session.execute(
        select(
            DirectorInvocation.token_usage,
            snapshot[("context_projection", "request_bytes")].as_integer(),
            DirectorInvocation.model_resolution,
            *(snapshot[key] for key in _VISUAL_EVIDENCE),
        )
        .where(
            DirectorInvocation.project_id == project_id,
            DirectorInvocation.status == "completed",
        )
        .order_by(DirectorInvocation.created_at.desc(), DirectorInvocation.id.desc())
        .limit(CALIBRATION_SAMPLE_LIMIT)
    )).all()
    return calibrate_tokens(calibration_samples(rows, model_resolution=model_resolution))
