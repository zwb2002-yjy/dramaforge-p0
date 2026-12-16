"""Deterministic task-root replacement detection for Director conversations."""

from __future__ import annotations

import re
import unicodedata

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
