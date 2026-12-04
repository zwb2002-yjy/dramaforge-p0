"""Keep catalogue and Director labels aligned with the actual document locator."""

from uuid import uuid4

import pytest
from app.assets.library_locators import library_locator_label
from app.assets.source_retrieval import _hit
from app.director.library_citations import LibraryCitation


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ({"kind": "page_region", "page_start": 11, "page_end": 12}, "第 12 页"),
        (
            {
                "kind": "page_region",
                "page_start": 11,
                "page_end": 12,
                "spans": [
                    {"page_start": 11, "page_end": 12},
                    {"page_start": 12, "page_end": 13},
                ],
            },
            "第 12–13 页",
        ),
        ({"kind": "paragraph", "section": "古桥沿革"}, "古桥沿革"),
        (
            {
                "kind": "paragraph",
                "section": "古桥沿革",
                "spans": [{"section": "古桥沿革"}, {"section": "石匠口述"}],
            },
            "古桥沿革 至 石匠口述",
        ),
    ],
)
def test_source_citation_and_search_hit_use_original_position(locator, expected):
    hit = _hit({
        "chunk_id": uuid4(),
        "chunk_index": 0,
        "scope": "institution",
        "kind": "knowledge",
        "source_id": uuid4(),
        "revision_id": uuid4(),
        "title": "桥梁文献",
        "locator": locator,
        "content_hash": "a" * 64,
        "text": "青石桥修葺记载。",
        "tags": [],
        "allow_ai": True,
    })
    assert library_locator_label(locator) == expected
    assert hit.locator["label"] == expected
    assert LibraryCitation.from_hit(hit).locator == expected
    assert "label" not in locator


def test_generated_record_body_keeps_paragraph_fallback():
    assert library_locator_label({"kind": "section", "section": "正文"}) is None
