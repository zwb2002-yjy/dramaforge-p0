"""Bind and revalidate original user messages as Director task roots."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.director.agent_contracts import fingerprint
from app.director.agent_sources import AgentSourceBasis, read_source_basis, require_source_basis
from app.director.assistant_models import DirectorMessage
from app.director.memory_records import MemorySelection
from app.director.turn_models import DirectorTurn
from app.shared.errors import AppError

_DELIVERABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("trailer", ("预告片", "预告短片", "trailer")),
    ("feature_film", ("正片", "完整影片", "电影正片", "feature film")),
    ("short_video", ("短视频", "短片", "short film")),
    ("script", ("剧本", "分场剧本", "拍摄剧本", "script")),
    ("story_outline", ("故事大纲", "故事梗概", "故事方案")),
    ("storyboard", ("分镜脚本", "分镜", "故事板", "storyboard")),
    ("poster", ("海报", "宣传图", "poster")),
    ("article", ("文章", "公众号推文", "推文", "article")),
    ("presentation", ("演示文稿", "汇报稿", "presentation")),
    ("video", ("视频", "影片", "video")),
)
_TERMS = sorted(
    ((term, family) for family, terms in _DELIVERABLES for term in terms),
    key=lambda item: len(item[0]), reverse=True,
)
_NEGATIVE_VERB = re.compile(
    r"不(?:要|做|拍|制作|再做|再拍|再制作)|取消|放弃|no longer(?: make)?", re.IGNORECASE,
)
_REPLACEMENT_VERB = re.compile(
    r"改为|改成|改做|改(?=[\u4e00-\u9fff])|转为|转成|换成|"
    r"switch to|change to|instead(?: of| make)?",
    re.IGNORECASE,
)


def _deliverables(text: str) -> list[tuple[str, int, int]]:
    text = unicodedata.normalize("NFKC", text).casefold()
    occupied: set[int] = set()
    found: list[tuple[str, int, int]] = []
    for term, family in _TERMS:
        for match in re.finditer(re.escape(term), text):
            positions = range(match.start(), match.end())
            if occupied.isdisjoint(positions):
                occupied.update(positions)
                found.append((family, match.start(), match.end()))
    return found


def _has_verb(text: str, start: int, end: int, pattern: re.Pattern[str]) -> bool:
    # Bind negation/replacement to the words immediately introducing an output.
    # This avoids treating “the film, no narration” as negating the film itself.
    left = max((text.rfind(mark, 0, start) for mark in "，。；！？,;!?\n"), default=-1) + 1
    prefix = text[left:start]
    return bool(pattern.search(prefix))


def starts_replacement_task(previous_root: str, current_message: str) -> bool:
    """Require an explicit negation/replacement and a positively named new output."""
    previous = unicodedata.normalize("NFKC", previous_root).casefold()
    current = unicodedata.normalize("NFKC", current_message).casefold()
    old_outputs = [family for family, start, end in _deliverables(previous)
                   if not _has_verb(previous, start, end, _NEGATIVE_VERB)]
    if not old_outputs:
        return False
    mentions = _deliverables(current)
    new_outputs = [(family, start, end) for family, start, end in mentions
                   if family not in old_outputs
                   and not _has_verb(current, start, end, _NEGATIVE_VERB)]
    if not new_outputs:
        return False
    old_negated = any(
        family in old_outputs and _has_verb(current, start, end, _NEGATIVE_VERB)
        for family, start, end in mentions
    )
    explicit_replace = any(
        _has_verb(current, start, end, _REPLACEMENT_VERB)
        for _, start, end in new_outputs
    )
    return old_negated or explicit_replace


def _identity(root: DirectorMessage) -> dict[str, str]:
    return {"message_id": str(root.id), "content_hash": fingerprint(root.content)}


async def _find_root(
    session: AsyncSession, *, turn: DirectorTurn, root_id: UUID, project_id: UUID,
) -> DirectorMessage | None:
    root: DirectorMessage | None = await session.scalar(select(DirectorMessage).where(
        DirectorMessage.id == root_id,
        DirectorMessage.project_id == project_id,
        DirectorMessage.thread_id == turn.thread_id,
        DirectorMessage.created_by == turn.actor_id,
        DirectorMessage.role == "user", DirectorMessage.ordinal == 0,
    ))
    return root


async def bind_task_root(
    session: AsyncSession, *, turn: DirectorTurn, message: DirectorMessage,
    retry_source: DirectorTurn | None,
) -> None:
    previous = retry_source or await session.scalar(
        select(DirectorTurn).where(
            DirectorTurn.project_id == turn.project_id,
            DirectorTurn.workspace_id == turn.workspace_id,
            DirectorTurn.actor_id == turn.actor_id,
            DirectorTurn.thread_id == turn.thread_id,
            DirectorTurn.turn_kind == "agent", DirectorTurn.id != turn.id,
            DirectorTurn.created_at <= turn.created_at,
        ).order_by(DirectorTurn.created_at.desc(), DirectorTurn.id.desc()).limit(1)
    )
    root = None
    if previous is not None and previous.task_root_message_id is not None:
        root = await _find_root(
            session, turn=turn, root_id=previous.task_root_message_id, project_id=turn.project_id,
        )
        if root is not None and previous.intent_snapshot.get("task_root") != _identity(root):
            root = None
    if root is None or (
        retry_source is None and starts_replacement_task(root.content, message.content)
    ):
        root = message
    turn.task_root_message_id = root.id
    turn.intent_snapshot = {**turn.intent_snapshot, "task_root": _identity(root)}
    turn.context_hash = fingerprint(turn.intent_snapshot)


async def read_task_root(
    session: AsyncSession, *, turn: DirectorTurn, project: Project, memory: MemorySelection,
    check_history: Callable[[UUID, DirectorTurn], Awaitable[None]],
) -> tuple[dict[str, object] | None, AgentSourceBasis]:
    """Revalidate the original user quote independently of the history window."""
    empty = AgentSourceBasis()
    identity = turn.intent_snapshot.get("task_root")
    if (turn.thread_id is None or turn.task_root_message_id is None
            or not isinstance(identity, dict)):
        return None, empty
    root = await _find_root(
        session, turn=turn, root_id=turn.task_root_message_id, project_id=project.id,
    )
    if root is None or identity != _identity(root) or root.id in memory.suppressed_message_ids:
        return None, empty
    basis = empty
    if root.turn_id != turn.id:
        origin = await session.get(DirectorTurn, root.turn_id)
        if (
            origin is None or origin.status != "completed" or origin.turn_kind != "agent"
            or origin.project_id != turn.project_id or origin.workspace_id != turn.workspace_id
            or origin.actor_id != turn.actor_id or origin.thread_id != turn.thread_id
            or origin.scope_type != turn.scope_type
            or origin.scope_entity_id != turn.scope_entity_id
            or not memory.allows_task_root(origin)
        ):
            return None, empty
        try:
            basis = read_source_basis(origin.response_summary.get("source_basis"))
            await require_source_basis(
                session, basis=basis, project=project, actor_id=turn.actor_id,
                thread_id=turn.thread_id, model_resolution=dict(turn.model_resolution),
            )
            await check_history(turn.thread_id, origin)
        except AppError:
            return None, empty
    return {"message_id": str(root.id), "content": root.content[:200]}, basis
