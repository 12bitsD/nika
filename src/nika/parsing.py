"""Transport-neutral JSON object, string field, and ASCII uint parsing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def str_field(mapping: Mapping[str, Any], key: str) -> str:
    val = mapping.get(key)
    return val.strip() if isinstance(val, str) else ""


def parse_json_object(raw: bytes) -> tuple[dict[str, Any], bool]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}, False
    if isinstance(parsed, dict):
        return parsed, True
    return {}, False


def parse_ascii_uint(raw: str, *, max_digits: int = 12) -> int | None:
    if (
        not raw
        or len(raw) > max_digits
        or not raw.isascii()
        or not raw.isdigit()
    ):
        return None
    return int(raw)
