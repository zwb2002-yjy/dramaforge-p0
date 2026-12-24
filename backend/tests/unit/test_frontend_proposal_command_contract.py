"""Guard the frontend copy of the backend proposal command whitelist against drift.

The proposal card renders every whitelisted proposal command locally, so its label
map is a deliberate copy of ``COMMAND_WHITELIST``. This contract fails the
backend suite the moment either side adds or retires a command without the
other, mirroring the gateway whitelist cross-check.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.director.proposal_commands import COMMAND_WHITELIST

ROOT = Path(__file__).resolve().parents[3]
PANEL = ROOT / "frontend" / "src" / "features" / "director" / "AgentProposalCard.tsx"


def _section(source: str, name: str) -> str:
    match = re.search(rf"const {name}\b.*?\n\]\);", source, re.DOTALL)
    assert match, f"{name} section not found in the proposal card"
    return match.group(0)


def _command_keys(source: str, name: str) -> set[str]:
    return set(re.findall(r'[\'"]([a-z_]+\.[a-z_]+)[\'"]', _section(source, name)))


def test_frontend_panel_labels_track_the_backend_command_whitelist() -> None:
    source = PANEL.read_text(encoding="utf-8")
    labels = _command_keys(source, "COMMAND_LABELS")
    assert labels == set(COMMAND_WHITELIST), (
        "The proposal card command labels and the backend whitelist drifted; "
        "retired or new commands must be synchronized on both sides"
    )


def test_frontend_local_guards_only_reference_whitelisted_commands() -> None:
    source = PANEL.read_text(encoding="utf-8")
    for section in ("SHOT_TARGETED_COMMANDS", "PROMPT_FIELDS"):
        assert _command_keys(source, section) <= set(COMMAND_WHITELIST), (
            f"{section} references a command the backend whitelist does not accept"
        )
