"""Data Interpretation choice mapping normalization."""

from __future__ import annotations

from typing import Any

# Serialized scalar choice name → field on a reviewed label-carrier plan.
CARRIER_CHOICE_FIELDS = {
    "target_file": "selected_target_file",
    "label_field": "selected_label_field",
    "anchor": "selected_anchor",
    "duration_field": "selected_duration_field",
    "time_model": "time_model",
    "sample_index_base": "sample_index_base",
    "sample_index_origin": "sample_index_origin",
    "placement_method": "placement_method",
    "granularity": "granularity",
    "role": "role",
}


def selected_event_roles(selection: dict[str, Any]) -> dict[str, str]:
    """Translate the complete reviewed event buckets into command roles."""
    return {
        **dict.fromkeys(selection["label_event_codes"], "class label"),
        **dict.fromkeys(selection["not_label_event_codes"], "not a label"),
    }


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
