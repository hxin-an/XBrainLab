"""Data Interpretation choice mapping normalization."""

from __future__ import annotations

from typing import Any


def string_mapping(payload: Any) -> dict[str, str]:
    """Return a cleaned string mapping from a user-choice payload."""
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): str(value).strip()
        for key, value in payload.items()
        if str(value).strip()
    }


def nested_string_mapping(payload: Any) -> dict[str, dict[str, str]]:
    """Return cleaned nested string mappings from review choices."""
    if not isinstance(payload, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for outer_key, inner_payload in payload.items():
        inner = string_mapping(inner_payload)
        if inner:
            result[str(outer_key)] = inner
    return result
