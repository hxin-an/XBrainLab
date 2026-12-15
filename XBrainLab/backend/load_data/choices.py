"""Data Interpretation choice mapping normalization."""

from __future__ import annotations

from typing import Any

from XBrainLab.backend.event_semantics import event_code_sort_key, sorted_event_codes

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


# These decision fields survive review and are bound to the content identity.
VALUE_DECISION_FIELDS = (
    "role",
    "keep_event",
    "use_as_class",
    "class_name",
    "suggested_name",
    "decision",
    "decision_source",
    "provenance",
    "count",
)


def choice_strings(values: Any) -> list[str]:
    """Keep the first occurrence of each nonblank entry in a saved list."""
    if not isinstance(values, list):
        return []
    entries = (str(item).strip() for item in values)
    return list(dict.fromkeys(entry for entry in entries if entry))


def carrier_targets(values: Any) -> list[str]:
    """Carrier targets also accept comma-separated text and legacy sequences."""
    if isinstance(values, str):
        values = values.split(",")
    elif isinstance(values, (tuple, set)):
        values = list(values)
    return choice_strings(values)


def target_event_codes(values: Any, anchor: Any) -> list[str]:
    """A named EEG anchor is the fallback only when no codes were chosen."""
    codes = carrier_targets(values)
    if codes:
        return codes
    name = str(anchor or "").strip()
    return [name] if name and name != "trial order" else []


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


def review_event_selection(
    internal_event_preview: dict[str, Any],
    choices: dict[str, Any],
    event_roles: dict[str, str],
    *,
    embedded: bool,
) -> tuple[dict[str, Any], bool]:
    """Keep explicit confirmation separate from preview defaults and role edits."""
    payload = choices.get("internal_event_selection")
    explicit = payload if isinstance(payload, dict) else {}
    if not internal_event_preview or (not embedded and not explicit):
        return {}, False

    candidates = internal_event_preview["candidate_label_events"]
    unused = internal_event_preview["not_used_events"]
    event_counts = {
        row["event_code"]: row["event_count"] for row in candidates + unused
    }
    selected = choice_strings(explicit.get("label_event_codes"))
    not_label = choice_strings(explicit.get("not_label_event_codes"))
    class_map = string_mapping(explicit.get("class_map"))
    # Validate the submitted partition before adding any suggested values.
    complete = {
        "label_event_codes",
        "not_label_event_codes",
        "class_map",
    } <= explicit.keys() and _covers_observed_events(
        set(event_counts),
        set(selected),
        set(not_label),
        class_map,
        choices.get("event_roles"),
    )
    if "label_event_codes" not in explicit:
        selected = [row["event_code"] for row in candidates]
    if "not_label_event_codes" not in explicit:
        not_label = [
            row["event_code"] for row in sorted(unused, key=_not_label_event_sort_key)
        ]
    # Preserve review order when roles move a code between buckets.
    labels = dict.fromkeys(selected)
    excluded = dict.fromkeys(not_label)
    for code, role in event_roles.items():
        normalized_role = str(role).strip().lower()
        code_text = str(code).strip()
        if not code_text:
            continue
        if normalized_role == "class label":
            labels[code_text] = None
            excluded.pop(code_text, None)
        elif normalized_role == "not a label":
            excluded[code_text] = None
            labels.pop(code_text, None)
    if "class_map" not in explicit:
        class_map = {
            row["event_code"]: label
            for row in candidates
            if (label := str(row.get("class_name") or "").strip())
        }
    selected = sorted_event_codes(labels)
    not_label = [item for item in excluded if item not in labels]
    result: dict[str, Any] = {
        "label_event_codes": selected,
        "label_event_counts": {code: event_counts.get(code, 0) for code in selected},
        "not_label_event_codes": not_label,
    }
    if class_map:
        # Sorting must never rewrite a saved key or merge conflicting classes.
        keys = sorted(class_map, key=lambda key: event_code_sort_key(key.strip()))
        result["class_map"] = {key: class_map[key] for key in keys}
    return result, complete


def _covers_observed_events(
    observed: set[str],
    selected: set[str],
    not_selected: set[str],
    class_map: dict[str, str],
    explicit_roles: Any,
) -> bool:
    if (
        not observed
        or bool(selected & not_selected)
        or selected | not_selected != observed
    ):
        return False
    if any(key != key.strip() for key in class_map):
        return False
    if not selected.issubset(class_map):
        return False
    if not isinstance(explicit_roles, dict):
        return True
    roles = {
        str(code).strip(): str(role).strip().lower()
        for code, role in explicit_roles.items()
        if str(code).strip()
    }
    return all(
        roles.get(code) == ("class label" if code in selected else "not a label")
        for code in observed
    )


def _not_label_event_sort_key(row: dict[str, Any]) -> tuple[int, tuple[int, int | str]]:
    text = " ".join(
        str(row.get(key) or "").lower() for key in ("use_as", "reason", "evidence")
    )
    if any(token in text for token in ("artifact", "artefact", "exclude", "bad")):
        rank = 0
    elif any(token in text for token in ("boundary", "system", "ignore")):
        rank = 1
    elif any(token in text for token in ("trial", "start", "anchor", "timing")):
        rank = 2
    else:
        rank = 3
    return (rank, event_code_sort_key(row["event_code"]))
