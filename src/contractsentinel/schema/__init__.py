"""JSON Schema for ContractSentinel contract files (editor autocomplete and validation in any language)."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any

SCHEMA_FILE = "contract.schema.json"


@lru_cache(maxsize=1)
def contract_json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) that every contract file must satisfy."""
    text = resources.files(__name__).joinpath(SCHEMA_FILE).read_text(encoding="utf-8")
    return json.loads(text)


def schema_errors(data: Any) -> list[str]:
    """Structural problems with a parsed contract document, as readable strings (empty = valid)."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import best_match

    validator = Draft202012Validator(contract_json_schema())
    problems = []
    for error in sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path]):
        # "not valid under any of the given schemas" says nothing useful: show the closest branch's reason
        while error.context:
            error = best_match(error.context)
        where = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in error.absolute_path)
        problems.append(f"{where}: {error.message}")
    return list(dict.fromkeys(problems))
