"""Turn package results into JSON-friendly values and enforce output caps."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

MAX_OUTPUT_CHARS = 20_000


def to_jsonable(value: Any) -> Any:
    """Recursively convert Decimals/datetimes to strings and drop floats.

    Floats should not occur in these packages, but converting them here keeps
    the agent-facing contract strict: tool results never contain a float.
    """
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, float):
        return str(Decimal(str(value)))
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _list_refs(value: Any) -> list[list[Any]]:
    found: list[list[Any]] = []
    if isinstance(value, list):
        if value:
            found.append(value)
        for item in value:
            found.extend(_list_refs(item))
    elif isinstance(value, dict):
        for item in value.values():
            found.extend(_list_refs(item))
    return found


def _trim_longest_string(value: Any) -> bool:
    best_holder: Any = None
    best_key: Any = None
    best_length = 0

    def visit(item: Any) -> None:
        nonlocal best_holder, best_key, best_length
        if isinstance(item, dict):
            for key, child in item.items():
                if isinstance(child, str) and len(child) > best_length:
                    best_holder, best_key, best_length = item, key, len(child)
                visit(child)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                if isinstance(child, str) and len(child) > best_length:
                    best_holder, best_key, best_length = item, index, len(child)
                visit(child)

    visit(value)
    if best_holder is None or best_length <= 1:
        return False
    text = best_holder[best_key]
    best_holder[best_key] = text[: max(1, best_length // 2)]
    return True


def cap_output(value: Any, max_chars: int = MAX_OUTPUT_CHARS) -> Any:
    """Normalize a result and shrink it until it serializes within the cap."""
    result = to_jsonable(value)
    if len(_dump(result)) <= max_chars:
        return result

    if isinstance(result, dict):
        result["truncated"] = True

    while len(_dump(result)) > max_chars:
        lists = _list_refs(result)
        if lists:
            longest = max(lists, key=lambda rows: len(_dump(rows)))
            if len(longest) > 1:
                del longest[len(longest) // 2 :]
            else:
                longest.pop()
            if isinstance(result, dict):
                result["truncated"] = True
            continue
        if _trim_longest_string(result):
            if isinstance(result, dict):
                result["truncated"] = True
            continue
        break

    if len(_dump(result)) <= max_chars:
        return result

    ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
    minimal: dict[str, Any] = {
        "ok": ok,
        "truncated": True,
        "message": "result exceeded the output limit",
    }
    if not ok:
        minimal["error"] = "OUTPUT_LIMIT"
    return minimal
