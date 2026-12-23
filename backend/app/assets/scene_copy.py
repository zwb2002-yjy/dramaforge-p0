"""Project editable scene and shot details into an independent draft."""

from __future__ import annotations

from uuid import UUID

# Generation settings, frozen capabilities, workflow receipts, and reference
# bindings are deliberately absent. Unknown JSON structures need their own
# copy semantics before they can become defaults on a new shot.
SCENE_FIELDS = {
    "palette": (),
    "layout": (),
    "mood": (),
    "visual_override": ("palette", "lighting", "mood", "style", "description"),
    "continuity_rules": ("role", "rule", "kind", "value", "description"),
    "role_states": ("role", "name", "state", "description"),
    "key_props": ("name", "location", "description"),
    "layout_spec": ("units", "description", "width", "height", "depth"),
    "composition_bounds": ("x", "y", "width", "height"),
    "continuity_context": ("story_entry_state", "story_exit_target"),
}
SHOT_FIELDS = {
    "era": (),
    "period": (),
    "tone": (),
    "color_tone": (),
    "palette": (),
    "aspect_ratio": (),
    "visual_style": ("era", "tone", "palette", "aspect_ratio"),
    "framing": ("shot_size", "angle", "summary"),
    "camera": ("movement", "focal_length_mm", "summary"),
    "action": ("description",),
    "expression": ("emotion", "description"),
    "composition": ("description",),
    "gaze": ("target_type", "target"),
    "continuity_constraints": ("kind", "value", "rule", "description"),
    "performance": ("description", "emotion", "gesture"),
    "voice": ("rate_percent",),
    "production_design": (),
    "mood": (),
}
_POINT = ("kind", "name", "x", "y", "z", "angle", "rotation", "scale")


def _simple(value: object) -> bool:
    return isinstance(value, (str, float, int, bool))


def _label(value: object) -> bool:
    if not isinstance(value, str) or "://" in value:
        return False
    try:
        UUID(value)
    except ValueError:
        return bool(value)
    return False


def _fields(value: object, keys: tuple[str, ...]) -> object:
    if _simple(value):
        return value
    if isinstance(value, list):
        return [copied for item in value if (copied := _fields(item, keys)) is not None]
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key in keys:
            v = value.get(key)
            if _simple(v):
                result[key] = v
            elif key == "palette" and isinstance(v, list):
                result[key] = [color for color in v if isinstance(color, str)]
        return result or None
    return None


def editable_copy(state: dict[str, object], *, scene: bool) -> dict[str, object]:
    fields = SCENE_FIELDS if scene else SHOT_FIELDS
    copied: dict[str, object] = {
        key: draft
        for key, keys in fields.items()
        if (draft := _fields(state.get(key), keys)) is not None
    }
    voice = state.get("voice")
    if "voice" in copied and not isinstance(voice, dict):
        copied.pop("voice")
    gaze = copied.get("gaze")
    if "gaze" in copied and (
        not isinstance(gaze, dict)
        or gaze.get("target_type") not in ("point", "direction", "person", "character", "object")
        or not _label(gaze.get("target"))
    ):
        copied.pop("gaze")
    if scene:
        for key in ("blocking_2d", "blocking_3d"):
            points = state.get(key)
            if isinstance(points, list):
                copied[key] = [
                    point for p in points if isinstance(p, dict) and (point := _fields(p, _POINT))
                ]
            elif isinstance(points, dict):
                # Named actor positions use coordinates; only numeric axes are portable.
                positions = {
                    name: {
                        axis: p[axis]
                        for axis in ("x", "y", "z")
                        if type(p.get(axis)) in (int, float)
                    }
                    for name, p in points.items()
                    if _label(name) and isinstance(p, dict)
                }
                copied[key] = {name: p for name, p in positions.items() if p}
    return copied
