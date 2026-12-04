"""Offline compiler examples for protocols outside the shipped catalog."""

import json
from pathlib import Path
from typing import Any


def compiler_input(model_id: str) -> dict[str, Any]:
    name = model_id.removeprefix("@contract/")
    path = Path(__file__).with_name("compiler_inputs") / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))
