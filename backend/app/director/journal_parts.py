"""Scoped, single-hop references for frozen Director evidence."""

from __future__ import annotations

import hashlib
import json
import re
from itertools import batched
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.director.invocation_models import DirectorRequestFragment, DirectorToolContract
from app.shared.errors import ConflictError

_FORMAT = "director_request_parts_v1"
_PARTS = "request_parts"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TOOL_HEADER = ("name", "version", "schema_hash", "risk")
_PartModel = type[DirectorRequestFragment] | type[DirectorToolContract]


class JournalEvidenceUnavailable(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "Director journal evidence is missing or changed",
            details={"code": "DIRECTOR_JOURNAL_EVIDENCE_UNAVAILABLE"},
        )


def _body(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _ref(value: object) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise JournalEvidenceUnavailable()
    return value


async def _put_parts(
    session: AsyncSession, model: _PartModel, scope: dict[str, UUID],
    parts: dict[str, str],
) -> None:
    if not parts:
        return
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    # Stable key order for concurrent tool admissions. Do not send the already
    # stored bodies back to PG even as ON CONFLICT input.
    for keys in batched(sorted(parts), 256):
        present = set(await session.scalars(
            select(model.digest).filter_by(**scope).where(model.digest.in_(keys)),
        ))
        missing = [
            {**scope, "digest": key, "payload": parts[key]} for key in keys if key not in present
        ]
        if missing:
            await session.execute(insert(model).values(missing).on_conflict_do_nothing())


async def _get_parts(
    session: AsyncSession, model: _PartModel, scope: dict[str, UUID], keys: list[str],
) -> dict[str, dict[str, object]]:
    found: dict[str, dict[str, object]] = {}
    for chunk in batched(sorted(set(keys)), 256):
        rows = await session.execute(
            select(model.digest, model.payload).filter_by(**scope).where(model.digest.in_(chunk)),
        )
        for digest, body in rows:
            if digest != _digest(body):
                raise JournalEvidenceUnavailable()
            try:
                payload = json.loads(body)
            except ValueError as exc:
                raise JournalEvidenceUnavailable() from exc
            if not isinstance(payload, dict):
                raise JournalEvidenceUnavailable()
            found[digest] = payload
        if not found.keys() >= set(chunk):
            raise JournalEvidenceUnavailable()
    return found


async def freeze_tool_contracts(
    session: AsyncSession, *, project_id: UUID, specs: list[dict[str, object]],
) -> list[dict[str, object]]:
    require_project_scope(session, project_id)
    bodies = [_body(spec) for spec in specs]
    refs = [_digest(body) for body in bodies]
    await _put_parts(
        session, DirectorToolContract, {"project_id": project_id},
        dict(zip(refs, bodies, strict=True)),
    )
    return [
        {**{key: spec[key] for key in _TOOL_HEADER}, "contract_ref": ref}
        for spec, ref in zip(specs, refs, strict=True)
    ]


async def load_tool_contracts(
    session: AsyncSession, *, project_id: UUID, grants: object,
) -> list[dict[str, object]]:
    """Resolve this grant in order, never from the running registry or another project."""
    require_project_scope(session, project_id)
    if not isinstance(grants, list) or not all(isinstance(grant, dict) for grant in grants):
        raise JournalEvidenceUnavailable()
    rows = cast(list[dict[str, object]], grants)
    if all("contract_ref" not in row for row in rows):
        return rows  # Read-only interpretation of pre-migration evidence.
    refs = [_ref(row.get("contract_ref")) for row in rows]
    parts = await _get_parts(session, DirectorToolContract, {"project_id": project_id}, refs)
    for row, ref in zip(rows, refs, strict=True):
        if set(row) != {*_TOOL_HEADER, "contract_ref"} or any(
            row[key] != parts[ref].get(key) for key in _TOOL_HEADER
        ):
            raise JournalEvidenceUnavailable()
    return [parts[ref] for ref in refs]


def request_uses_parts(snapshot: dict[str, object]) -> bool:
    return _PARTS in snapshot


async def pack_agent_request(
    session: AsyncSession, *, project_id: UUID, turn_id: UUID, snapshot: dict[str, object],
) -> dict[str, object]:
    require_project_scope(session, project_id)
    messages, tools = snapshot.get("messages"), snapshot.get("tools")
    if (
        _PARTS in snapshot or not isinstance(messages, list) or not isinstance(tools, list)
        or not all(isinstance(row, dict) for row in messages)
        or not all(isinstance(row, dict) for row in tools)
    ):
        raise JournalEvidenceUnavailable()
    parts: dict[str, str] = {}
    ordered: list[str] = []
    for raw in messages:
        body = _body({"message": raw})
        digest = _digest(body)
        parts[digest] = body
        ordered.append(digest)
    tool_body = _body({"tools": tools})
    tool_ref = _digest(tool_body)
    parts[tool_ref] = tool_body
    await _put_parts(
        session, DirectorRequestFragment, {"project_id": project_id, "turn_id": turn_id}, parts,
    )
    return {
        **{key: value for key, value in snapshot.items() if key not in {"messages", "tools"}},
        _PARTS: {"version": _FORMAT, "messages": ordered, "tools": tool_ref},
    }


async def unpack_agent_request(
    session: AsyncSession, *, project_id: UUID, turn_id: UUID, snapshot: dict[str, object],
) -> dict[str, object]:
    require_project_scope(session, project_id)
    if not request_uses_parts(snapshot):
        return snapshot
    refs = snapshot[_PARTS]
    if (
        "messages" in snapshot or "tools" in snapshot or not isinstance(refs, dict)
        or set(refs) != {"version", "messages", "tools"} or refs.get("version") != _FORMAT
        or not isinstance(messages := refs.get("messages"), list)
    ):
        raise JournalEvidenceUnavailable()
    ordered, tool_ref = [_ref(key) for key in messages], _ref(refs["tools"])
    parts = await _get_parts(
        session, DirectorRequestFragment, {"project_id": project_id, "turn_id": turn_id},
        [*ordered, tool_ref],
    )
    tool_body = parts[tool_ref]
    if set(tool_body) != {"tools"} or not isinstance(tool_body["tools"], list):
        raise JournalEvidenceUnavailable()
    if any(
        set(parts[key]) != {"message"} or not isinstance(parts[key]["message"], dict)
        for key in ordered
    ):
        raise JournalEvidenceUnavailable()
    return {
        **{key: value for key, value in snapshot.items() if key != _PARTS},
        "messages": [parts[key]["message"] for key in ordered],
        "tools": tool_body["tools"],
    }
