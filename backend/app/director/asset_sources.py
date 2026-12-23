"""Recheck project asset metadata carried forward by Director tools."""

from collections.abc import Collection
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import Asset
from app.assets.source_permissions import ai_disabled
from app.shared.errors import ValidationAppError

ASSET_READ_TOOLS = frozenset({"asset_get", "assets_list", "shot_get"})


class AssetSourceRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_id: UUID
    asset_version: int = Field(ge=1, strict=True)
    origin_turn_id: UUID


def asset_source_key(ref: AssetSourceRead) -> tuple[UUID, int, UUID]:
    return ref.asset_id, ref.asset_version, ref.origin_turn_id


def asset_reads(
    name: str, receipt: dict[str, object], *, turn_id: UUID,
) -> tuple[AssetSourceRead, ...]:
    if name not in ASSET_READ_TOOLS or receipt.get("ok") is not True:
        return ()
    data, observed = receipt.get("data"), receipt.get("observed_versions")
    identities: tuple[UUID, ...]
    try:
        if not isinstance(data, dict) or not isinstance(observed, dict):
            raise TypeError("missing read evidence")
        if name == "shot_get":
            speaker = data.get("saved_dialogue_speaker")
            # Earlier receipts and shots without one visible speaker disclose no asset.
            if speaker is None:
                return ()
            identities = (UUID(str(speaker["asset_id"])),)
        else:
            rows = data.get("items") if name == "assets_list" else [data]
            if not isinstance(rows, list):
                raise TypeError("missing asset rows")
            identities = tuple(UUID(str(row["id"])) for row in rows)
        return tuple(sorted({AssetSourceRead(
            asset_id=key, asset_version=observed[f"asset:{key}"], origin_turn_id=turn_id,
        ) for key in identities}, key=asset_source_key))
    except (TypeError, KeyError, ValueError) as exc:
        raise ValidationAppError(
            "无法核对素材读取来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
        ) from exc


async def require_asset_reads(
    session: AsyncSession, project_id: UUID, reads: Collection[AssetSourceRead],
) -> None:
    if not reads:
        return
    asset_ids = {item.asset_id for item in reads}
    allowed = dict((await session.execute(
        select(Asset.id, Asset.version).where(
            Asset.project_id == project_id, Asset.id.in_(asset_ids),
            Asset.status != "recycled", Asset.allow_ai.is_(True),
        ).order_by(Asset.id).with_for_update(read=True)
    )).tuples().all())
    if any(allowed.get(read.asset_id, 0) < read.asset_version for read in reads):
        raise ai_disabled()
