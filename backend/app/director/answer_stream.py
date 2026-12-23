"""Incrementally decode only the declared public answer in the Director envelope."""

from __future__ import annotations

import json
import re

_PREFIX = re.compile(r'^\s*\{\s*"protocol"\s*:\s*"dramaforge_reply_v1"\s*,\s*"answer"\s*:\s*"')
_TEXT = re.compile(r'[^"\\\x00-\x1f]+')
_PRIVATE_TAGS = ("<think", "<analysis", "<reasoning")


def public_answer(text: str) -> str | None:
    """Older receipts can contain a failed envelope or raw reasoning markers."""
    content = text.lstrip()
    if any(tag in content.lower() for tag in _PRIVATE_TAGS):
        return None
    if content.startswith(("{", "```")) and "dramaforge_reply_v1" in content:
        return None
    return text or None


class AnswerDeltaDecoder:
    def __init__(self) -> None:
        self._pending = ""
        self._tag_prefix = ""
        self._opened = False
        self._closed = False

    def feed(self, fragment: str) -> str:
        if self._closed:
            return ""
        self._pending += fragment
        if not self._opened:
            match = _PREFIX.match(self._pending)
            if match is None:
                leading = self._pending.lstrip()
                if len(self._pending) > 512 or (leading and not leading.startswith("{")):
                    self._closed = True
                return ""
            self._opened = True
            self._pending = self._pending[match.end():]

        decoded: list[str] = []
        offset = 0
        while offset < len(self._pending):
            match = _TEXT.match(self._pending, offset)
            if match:
                decoded.append(match.group())
                offset = match.end()
            elif self._pending[offset] == "\\":
                try:
                    value, consumed = _escaped(self._pending[offset:])
                except ValueError:
                    self._closed = True
                    break
                if consumed == 0:
                    break
                decoded.append(value)
                offset += consumed
            else:
                self._closed = True
                break
        self._pending = "" if self._closed else self._pending[offset:]
        return self._visible("".join(decoded))

    def _visible(self, fragment: str) -> str:
        text = self._tag_prefix + fragment
        self._tag_prefix = ""
        lowered = text.lower()
        matches = [pos for tag in _PRIVATE_TAGS if (pos := lowered.find(tag)) >= 0]
        if matches:
            self._closed = True
            return text[:min(matches)]
        index = text.rfind("<")
        if not self._closed and index >= 0 and any(
            tag.startswith(lowered[index:]) for tag in _PRIVATE_TAGS
        ):
            self._tag_prefix = text[index:]
            return text[:index]
        return text


def _escaped(fragment: str) -> tuple[str, int]:
    if len(fragment) < 2:
        return "", 0
    size = 2
    if fragment[1] == "u":
        if len(fragment) < 6:
            return "", 0
        size = 6
        if 0xD800 <= int(fragment[2:6], 16) <= 0xDBFF:
            if len(fragment) < 12:
                return "", 0
            if fragment[6:8] != "\\u" or not 0xDC00 <= int(fragment[8:12], 16) <= 0xDFFF:
                raise ValueError("invalid surrogate pair")
            size = 12
    value = str(json.loads('"' + fragment[:size] + '"'))
    value.encode("utf-8")
    return value, size
