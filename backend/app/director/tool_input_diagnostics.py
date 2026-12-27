"""Use the admitted tool input schema to describe failed argument locations."""

from pydantic import ValidationError

_REASONS = {"missing", "unknown_field", "invalid_value", "limit"}
_TYPES = {"array", "boolean", "integer", "number", "object", "string"}


def validation_locations(error: ValidationError) -> list[dict[str, object]]:
    return [
        {
            "location": list(issue["loc"]),
            "reason": {"missing": "missing", "extra_forbidden": "unknown_field"}.get(
                issue["type"], "invalid_value",
            ),
        }
        for issue in error.errors(
            include_input=False, include_context=False, include_url=False,
        )[:8]
    ]


def _resolve(node: dict[str, object], definitions: dict[str, object]) -> dict[str, object]:
    # Tool schemas can use local definitions and nullable fields. Stop at a
    # genuine union, since guessing its branch would misdescribe the contract.
    for _ in range(8):
        reference = node.get("$ref")
        if isinstance(reference, str) and reference.startswith("#/$defs/"):
            target = definitions.get(reference.removeprefix("#/$defs/"))
            if not isinstance(target, dict):
                break
            node = target
            continue
        alternatives = node.get("anyOf")
        if isinstance(alternatives, list):
            concrete = [item for item in alternatives
                        if isinstance(item, dict) and item.get("type") != "null"]
            if len(concrete) == 1:
                node = concrete[0]
                continue
        break
    return node


def _type(node: dict[str, object]) -> str | None:
    kind = node.get("type")
    if isinstance(kind, list) and len(kind) == 2 and "null" in kind:
        kind = next((item for item in kind if item != "null"), None)
    return kind if isinstance(kind, str) and kind in _TYPES else None


def input_issues(
    schema: dict[str, object], raw: object, *, retain_location: bool = False,
) -> list[dict[str, object]]:
    """Keep published field names and bounded list indices, discarding submitted values."""
    if not isinstance(raw, list):
        return []
    definitions = schema.get("$defs")
    definitions = definitions if isinstance(definitions, dict) else {}
    safe: list[dict[str, object]] = []
    for entry in raw[:8]:
        if not isinstance(entry, dict):
            continue
        location, reason = entry.get("location"), entry.get("reason")
        if not isinstance(location, list) or not isinstance(reason, str) or reason not in _REASONS:
            continue
        path = ""
        checked: list[str | int] = []
        node = _resolve(schema, definitions)
        for segment in location[:8]:
            properties = node.get("properties")
            if type(segment) is str and isinstance(properties, dict):
                child = properties.get(segment)
                suffix = f".{segment}" if path else segment
            elif type(segment) is int and 0 <= segment <= 9999 and _type(node) == "array":
                child = node.get("items")
                suffix = f"[{segment}]"
            else:
                break
            if not isinstance(child, dict) or len(path) + len(suffix) > 160:
                break
            path += suffix
            checked.append(segment)
            node = _resolve(child, definitions)
        kind = _type(node)
        issue: dict[str, object] = {"field": path or "input", "reason": reason}
        if kind is not None:
            issue["expected"] = "uuid" if node.get("format") == "uuid" else kind
        if retain_location:
            issue["location"] = checked
        if issue not in safe:
            safe.append(issue)
    return safe
