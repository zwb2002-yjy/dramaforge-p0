"""Render the original page and section positions of a library passage."""

from collections.abc import Mapping


def library_locator_label(locator: Mapping[str, object]) -> str | None:
    spans = locator.get("spans")
    locations = [locator]
    if isinstance(spans, list):
        locations.extend(span for span in spans if isinstance(span, dict))

    ranges: list[tuple[int, int]] = []
    sections: list[str] = []
    for location in locations:
        start, end = location.get("page_start"), location.get("page_end")
        if type(start) is int and type(end) is int and 0 <= start < end:
            ranges.append((start + 1, end))
        else:
            page = location.get("page", location.get("page_number"))
            if type(page) is int and page > 0:
                ranges.append((page, page))
        for key in ("section", "heading"):
            section = location.get(key)
            if isinstance(section, str) and section.strip():
                name = section.strip()
                # Generated records give their whole body a generic section name.
                if key == "section" and location.get("kind") == "section" and name in {
                    "正文", "研究记录",
                }:
                    continue
                sections.append(name)
                break

    parts = []
    if ranges:
        first = min(start for start, _ in ranges)
        last = max(end for _, end in ranges)
        parts.append(f"第 {first} 页" if first == last else f"第 {first}–{last} 页")
    if sections:
        parts.append(
            sections[0] if sections[0] == sections[-1] else f"{sections[0]} 至 {sections[-1]}"
        )
    return " · ".join(parts) or None
