"""Resolve a discussion's focus against the project before choosing any memory."""

from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.agent_read_service import AgentReadService
from app.director.agent_contracts import AgentUIContext
from app.director.assistant_models import DirectorThread
from app.shared.errors import ValidationAppError

Scope = Literal["project", "episode", "scene", "shot"]
LEVELS: tuple[Scope, ...] = ("project", "episode", "scene", "shot")
_MARKERS: dict[Scope, str] = {
    "project": r"全片|整部|全剧|所有[场镜集]|整个项目|全项目|throughout the film|project.wide",
    "episode": r"本集|这[一]?集|当前集|this episode",
    "scene": r"本场|这[一]?场|当前场|this scene",
    "shot": r"本镜|这[一]?镜|此镜|这个镜头|当前镜头|this shot",
}


# Only explicit exclusions or an exclusive sound mix are evidence of a conflict.
# Do not infer one just from a narrower scope, a shared word or the model's chosen ID.
_NEGATIVE = re.compile(
    r"不要|不用|不许|不得|禁止|禁用|不能|不加|不留|去掉|取消|避免|不出现|不允许|"
    r"不需要|不使用|不保留|没有|拒绝|不放|不配|不必|别加|别用|去除|"
    r"\b(?:no|never|without|avoid)\b", re.I,
)
_EXCLUSIVE = re.compile(
    r"(?:只|仅)(?:能|允许)?(?:听到?|有|留(?:下)?|保留|要|用|出现|放)|\bonly\b", re.I,
)
_SOUND = re.compile(
    r"脚步声?|钟声|钟响|铃声|铃响|旁白|对白|人声|配乐|音乐|音效|歌声|掌声|"
    r"(?:雨|风|雷|水|鸟|车|鼓|琴|笑|哭|欢呼|敲门|海浪|环境)声|"
    r"\b(?:footsteps?|bells?|narration|voiceover|music|dialogue)\b", re.I,
)
_SOUND_NAMES = {
    "钟响": "钟声", "铃响": "铃声", "脚步": "脚步声", "配乐": "音乐",
    "bells": "bell", "footsteps": "footstep",
}
_CLAUSE_BREAK = re.compile(r"[，,。；;！!\n]")


def _sounds(text: str) -> set[str]:
    return {_SOUND_NAMES.get(word, word) for word in _SOUND.findall(text.casefold())}


def _excludes(rule: str, request: str) -> bool:
    if _NEGATIVE.search(request):
        return False
    sounds = _sounds(request)
    negative = _NEGATIVE.search(rule)
    if not negative:
        only = _EXCLUSIVE.search(rule)
        if not only:
            return False
        allowed = _sounds(rule[only.end():])
        return bool(allowed and sounds - allowed)
    banned = re.sub(r"^(?:使用|采用|加入|添加|出现|有|用|加)", "", rule[negative.end():].strip())
    # A restriction on exaggerated narration is not a ban on all narration.
    if _SOUND.fullmatch(banned) and _sounds(banned) & sounds:
        return True
    return len(banned) >= 2 and banned.casefold() in request.casefold()


def _clauses(text: str) -> list[str]:
    return [
        part.strip() for part in _CLAUSE_BREAK.split(text)
        if part.strip() and not part.strip().startswith(("因为", "以免", "否则", "为了"))
    ]


def conflicting_quotes(rule: str, request: str) -> list[str]:
    """Keep the competing clause so confirmation cannot come from an unrelated one."""
    old = _clauses(rule)
    return [new for new in _clauses(request) if any(
        _excludes(prior, new) or _excludes(new, prior) for prior in old
    )]


def supports_correction(old: str, new: str, *, evidence: str, unique: bool) -> bool:
    """Bind the evidence to the clause that corrects the old rule."""
    if re.search(
        r"(?:不要|别|不许|不能|不可|不允许|不必|无需|拒绝)"
        r"(?:再|直接|立即)?(?:(?:把|将|在|对)[^，,。；;！!\n]*)?"
        r"(?:改|替换|取代|纠正|更正|取消)|是否|能否|可否|[?？]|吗[。！!]?\s*$", new,
    ):
        return False
    clauses = _clauses(new)
    for index, clause in enumerate(clauses):
        if evidence not in clause and clause not in evidence:
            continue
        if not re.search(r"纠正|改为|改成|改用|替换|取代|更正|取消|\b(?:replace|instead)\b",
                         clause, re.I):
            continue
        if old in clause or conflicting_quotes(old, clause):
            return True
        # The workbench prepares "please correct [quote], change to: [new wording]".
        if (
            index and re.match(r"改为[：:]", clause)
            and re.match(r"请纠正", clauses[index - 1]) and old in clauses[index - 1]
        ):
            return True
        # A single prohibition can be explicitly changed to a ban on a different subject.
        if unique and _NEGATIVE.search(old) and re.search(r"改(?:为|成)(?:禁用|禁止|不要)", clause):
            return True
        if _sounds(old) or _sounds(clause):
            if _sounds(old) & _sounds(clause):
                return True
            continue
        subjects = ("结尾", "画风", "构图", "色调", "景别", "镜位", "光线", "运镜", "逆光", "俯拍")
        if any(subject in old and subject in clause for subject in subjects):
            return True
    return False


def confirms_scope_choice(text: str, scope: Scope) -> bool:
    """A scope-only answer needs a separately verified question and original directive."""
    return bool(re.fullmatch(
        rf"(?:仅|只)(?:限|在|限于|对)?(?:{_MARKERS[scope]})(?:破例|例外)?[。！!]?",
        text.strip(), re.I,
    ))


def confirms_exception(clause: str, scope: Scope, original: str) -> bool:
    """Require the claimed exception in the same user clause, including its polarity."""
    # A quote can be an exact substring of a question or a negated request.
    matches = [part for part in _CLAUSE_BREAK.split(original) if clause in part]
    if len(matches) != 1 or re.search(
        r"(?:不(?:要|能|可|允许)?|别|无需|不必|拒绝)"
        r"(?:再|直接|立即)?(?:(?:在|对|让)[^，,。；;！!\n]*)?(?:破例|例外)|"
        r"不要(?:只|仅)|不(?:只|仅)|是否|能否|可否|"
        r"[?？]|吗\s*$|\bnot\b", matches[0], re.I,
    ):
        return False
    marker = _MARKERS[scope]
    unit = {"shot": "镜", "scene": "场", "episode": "集"}.get(scope)
    if unit:
        marker += rf"|第\s*\d+\s*{unit}"
    return bool(re.search(
        rf"破例|例外|(?:仅|只)(?:限|在|限于|对|让)?(?:{marker})|"
        rf"(?:{marker})单独|\bexception\b|\bonly (?:in |for )?(?:{marker})",
        clause, re.I,
    ))


class MemoryFocus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: dict[Scope, UUID]
    numbers: dict[Scope, int] = Field(default_factory=dict)
    requested: Scope | None = None
    ambiguous: bool = False

    @property
    def leaf(self) -> Scope:
        return next(level for level in reversed(LEVELS) if level in self.path)

    def target(self, text: str, *, explicit_only: bool = False) -> Scope | None:
        if self.requested:
            return self.requested
        named = {key for key, pattern in _MARKERS.items() if re.search(pattern, text, re.I)}
        units: dict[str, Scope] = {"集": "episode", "场": "scene", "镜": "shot"}
        for number, unit in re.findall(r"第\s*(\d+)\s*([集场镜])", text):
            level = units[unit]
            if self.numbers.get(level) != int(number):
                return None
            named.add(level)
        if len(named) > 1:
            return None
        if named:
            return next(iter(named))
        if self.ambiguous or explicit_only:
            return None
        return self.leaf

    async def ancestor_threads(
        self, session: AsyncSession, *, thread_scope: str,
    ) -> list[DirectorThread]:
        if thread_scope == "project":
            return []
        kinds = ("project", "scene") if thread_scope == "shot" else ("project",)
        rows = await session.scalars(select(DirectorThread).where(
            DirectorThread.project_id == self.path["project"],
            DirectorThread.scope_type.in_(kinds),
            DirectorThread.scope_entity_id.in_(list(self.path.values())),
        ).order_by(DirectorThread.scope_type))
        allowed = {(kind, self.path[kind]) for kind in self.path if kind in kinds}
        return [row for row in rows if (row.scope_type, row.scope_entity_id) in allowed]


async def resolve_focus(
    reader: AgentReadService, *, project_id: UUID, scope_type: str, scope_entity_id: UUID,
    ui: AgentUIContext | None = None, requested: Scope | None = None,
    observed_versions: dict[str, int] | None = None,
) -> MemoryFocus:
    path: dict[Scope, UUID] = {"project": project_id}
    numbers: dict[Scope, int] = {}
    versions: dict[Scope, int] = {}
    refs = ui.selected_refs if ui else []
    shots = {ref.id for ref in refs if ref.kind == "shot"}
    scenes = {ref.id for ref in refs if ref.kind == "scene"}
    if scope_type == "shot":
        shots.add(scope_entity_id)
    if scope_type == "scene":
        scenes.add(scope_entity_id)
    episode_id = ui.episode_id if ui else None
    if len(shots) == 1:
        shot = await reader.shot(next(iter(shots)))
        path["shot"], numbers["shot"] = shot.id, shot.shot_number
        versions["shot"] = shot.version
        if scenes and shot.scene_id not in scenes:
            raise ValidationAppError("镜头不属于当前场次，请重新选择。")
        scenes.add(shot.scene_id)
    if len(scenes) == 1:
        scene = await reader.scene(next(iter(scenes)))
        path["scene"], numbers["scene"] = scene.id, scene.scene_number
        versions["scene"] = scene.version
        if episode_id and episode_id != scene.episode_id:
            raise ValidationAppError("场次不属于当前集，请重新选择。")
        episode_id = scene.episode_id
    if episode_id:
        episode = await reader.episode(episode_id)
        path["episode"], numbers["episode"] = episode.id, episode.episode_number
        versions["episode"] = episode.version
    ambiguous = len(shots) > 1 or len(scenes) > 1
    if ambiguous:
        path.pop("shot", None)
        numbers.pop("shot", None)
    if requested and (requested not in path or LEVELS.index(requested) < LEVELS.index(scope_type)):
        raise ValidationAppError("请在对应对话中选择唯一的记忆对象。")
    if observed_versions is not None:
        observed_versions.update({
            f"{scope}:{path[scope]}": version for scope, version in versions.items()
            if scope in path
        })
    return MemoryFocus(path=path, numbers=numbers, requested=requested, ambiguous=ambiguous)
