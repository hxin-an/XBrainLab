"""Data Interpretation choice mapping normalization."""

from __future__ import annotations

from typing import Any, Literal

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.event_semantics import event_code_sort_key, sorted_event_codes

from .path_identity import path_basename, remap_paths, resolve_scan_paths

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


def reviewed_carrier_fields(carrier: dict[str, Any]) -> dict[str, str]:
    """Reconstruct the scalar placement contract for both Recipe and Script."""
    return {
        name: text
        for name, field in CARRIER_CHOICE_FIELDS.items()
        if (text := str(carrier.get(field) or "").strip())
    }


LabelMode = Literal["skip", "embedded", "external"]


def selected_eeg_paths(choices: dict[str, Any]) -> dict[str, str]:
    """Keep original recording identities through preflight and recipe remapping."""
    raw = choices.get("eeg_files", choices.get("selected_eeg_files", []))
    if not isinstance(raw, (list, tuple)):
        raise PreconditionError("No EEG files were selected for interpretation.")
    paths = [str(value).strip() for value in raw if str(value).strip()]
    if raw and not paths:
        raise PreconditionError("No EEG files were selected for interpretation.")
    remap = string_mapping(choices.get("eeg_file_remap"))
    return remap_paths(paths, remap)


def label_mode(choices: dict[str, Any]) -> LabelMode:
    if choices.get("skip_labels"):
        return "skip"
    if str(choices.get("label_carrier") or "").strip() == "embedded_events":
        return "embedded"
    return "external"


def selected_bids_subjects(choices: dict[str, Any]) -> list[str]:
    raw_subjects = choices.get("selected_bids_subjects", [])
    if not isinstance(raw_subjects, (list, tuple)):
        return []
    return [str(value).strip() for value in raw_subjects if str(value).strip()]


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
    selected, not_label = _apply_event_roles(selected, not_label, event_roles)
    if "class_map" not in explicit:
        class_map = {
            row["event_code"]: label
            for row in candidates
            if (label := str(row.get("class_name") or "").strip())
        }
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


def _apply_event_roles(
    selected: list[str], not_label: list[str], event_roles: dict[str, str]
) -> tuple[list[str], list[str]]:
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
    return sorted_event_codes(labels), [item for item in excluded if item not in labels]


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


def remapped_per_file_choices(
    payload: Any,
    remap: dict[str, str],
    *,
    known_paths: list[str],
    unavailable: set[str],
) -> dict[str, dict[str, str]]:
    if not isinstance(payload, dict) or not (remap or unavailable):
        return nested_string_mapping(payload)
    keys = [str(key) for key in payload]
    ambiguous = {
        match.requested
        for match in resolve_scan_paths(
            [key for key in keys if key == path_basename(key)], known_paths
        )
        if match.status == "ambiguous"
    }
    # A rename cannot turn an ambiguous alias into consent.
    eligible = [key for key in keys if key not in unavailable and key not in ambiguous]
    mapped_paths = remap_paths(eligible, remap, [*known_paths, *keys])
    result: dict[str, Any] = {}
    for key, fields in zip(keys, payload.values(), strict=True):
        if key not in mapped_paths:
            continue
        mapped = mapped_paths[key]
        if mapped == key:
            result.setdefault(mapped, fields)
        elif mapped:
            result[mapped] = fields
    return nested_string_mapping(result)


def choice_recipe_trace(
    choices: dict[str, Any], had_carrier_choices: bool, *, skip: bool
) -> list[str]:
    labels = {} if skip else choices
    metadata = choices.get("metadata_overrides")
    # Preserve the order recorded in saved recipes, including empty selections.
    selected = {
        "metadata_overrides": isinstance(metadata, dict) and metadata,
        "class_map": string_mapping(labels.get("class_map")),
        "event_roles": string_mapping(labels.get("event_roles")),
        "label_carriers": had_carrier_choices,
        "label_carrier": str(labels.get("label_carrier") or "").strip(),
        "label_sources": choice_strings(labels.get("label_sources")),
        "excluded_label_carriers": choice_strings(
            labels.get("excluded_label_carriers")
        ),
        "skip_labels": skip,
        "eeg_file_remap": string_mapping(choices.get("eeg_file_remap")),
        "label_carrier_remap": string_mapping(labels.get("label_carrier_remap")),
        "run_event_mappings": nested_string_mapping(labels.get("run_event_mappings")),
        "internal_event_selection": isinstance(
            labels.get("internal_event_selection"), dict
        ),
    }
    return [f"choices:{key}" for key, value in selected.items() if value]
