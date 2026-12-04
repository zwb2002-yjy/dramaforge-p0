"""Recheck project asset metadata carried forward by Director tools."""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import Asset
from app.assets.source_permissions import ai_disabled
from app.shared.errors import ValidationAppError

ASSET_READ_TOOLS = frozenset({"asset_get", "assets_list"})


def asset_reads(name: str, receipt: dict[str, object]) -> tuple[UUID, ...]:
    if name not in ASSET_READ_TOOLS or receipt.get("ok") is not True:
        return ()
    data, observed = receipt.get("data"), receipt.get("observed_versions")
    rows = data.get("items") if isinstance(data, dict) and name == "assets_list" else [data]
    if not isinstance(rows, list) or not isinstance(observed, dict):
        raise ValidationAppError(
            "无法核对素材读取来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        )
    try:
        identities = tuple(UUID(str(row["id"])) for row in rows)
        if any(observed.get(f"asset:{key}") is None for key in identities):
            raise ValueError("missing asset observation")
    except (TypeError, KeyError, ValueError) as exc:
        raise ValidationAppError(
            "无法核对素材读取来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        ) from exc
    return identities


async def require_asset_reads(
    session: AsyncSession, project_id: UUID, asset_ids: Collection[UUID],
) -> None:
    if not asset_ids:
        return
    allowed = set(await session.scalars(
        select(Asset.id).where(
            Asset.project_id == project_id, Asset.id.in_(asset_ids),
            Asset.status != "recycled", Asset.allow_ai.is_(True),
        ).order_by(Asset.id).with_for_update(read=True)
    ))
    if allowed != set(asset_ids):
        raise ai_disabled()
