"""Pure payload helpers shared by Data Interpretation UI workflows."""

from __future__ import annotations

from typing import Any


def diagnostic_payload(result: Any, key: str) -> dict[str, Any]:
    """Return one detached dictionary from command diagnostics."""
    diagnostics = getattr(result, "diagnostics", {})
    value = diagnostics.get(key, {}) if isinstance(diagnostics, dict) else {}
    return dict(value) if isinstance(value, dict) else {}


def optional_payload_id(payload: dict[str, Any], key: str) -> str | None:
    """Normalize an optional command identity field."""
    value = payload.get(key)
    return str(value) if value else None


def decision_reason(decision: dict[str, Any]) -> str:
    """Build the user-facing reason for a blocked interpretation decision."""
    reasons = decision.get("blocked_reasons") or decision.get("reasons") or []
    if reasons:
        return "\n".join(str(reason) for reason in reasons)
    return "This data interpretation cannot be applied."


def _merge_file_edits(previous: Any, updates: dict[str, Any]) -> dict[str, Any]:
    """Overlay edited fields per recording or carrier, and decisions per event value."""
    merged = dict(previous) if isinstance(previous, dict) else {}
    for path, edits in updates.items():
        original = merged.get(path)
        if not isinstance(original, dict) or not isinstance(edits, dict):
            merged[path] = edits
            continue
        fields = original | edits
        if edits.get("placement_method") == "time_field" and edits.get(
            "time_model"
        ) in {"seconds", "relative_time"}:
            fields.pop("sample_index_base", None)
            fields.pop("sample_index_origin", None)
        # A manual pairing replaces all previous targets for this carrier.
        # Untouched shared BIDS carriers retain their multi-recording scope.
        if "target_file" in edits and "target_files" not in edits:
            fields.pop("target_files", None)
        elif "target_files" in edits and "target_file" not in edits:
            fields.pop("target_file", None)
        prior_decisions = original.get("value_decisions")
        new_decisions = edits.get("value_decisions")
        if isinstance(prior_decisions, dict) and isinstance(new_decisions, dict):
            fields["value_decisions"] = prior_decisions | new_decisions
        merged[path] = fields
    return merged


def merge_interpretation_choices(
    base: dict[str, Any],
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Replace mutually exclusive label choices while merging metadata edits."""
    merged = dict(base)
    label_choice_keys = (
        "skip_labels",
        "label_carrier",
        "class_map",
        "event_roles",
        "excluded_label_carriers",
        "label_carrier_choices",
        "label_carrier_remap",
    )
    skip_labels = bool(updates.get("skip_labels"))
    label_carrier = str(updates.get("label_carrier") or "").strip()
    if any(key in updates for key in label_choice_keys):
        for key in label_choice_keys:
            merged.pop(key, None)

        if skip_labels or label_carrier == "embedded_events":
            merged.pop("required_label_carriers", None)
        if skip_labels or label_carrier != "embedded_events":
            merged.pop("internal_event_selection", None)
            merged.pop("run_event_mappings", None)

    for key, value in updates.items():
        if key == "metadata_overrides" and isinstance(value, dict):
            merged[key] = _merge_file_edits(base.get(key), value)
        elif key == "label_carrier_choices" and isinstance(value, dict):
            previous = (
                None
                if skip_labels or label_carrier == "embedded_events"
                else base.get(key)
            )
            merged[key] = _merge_file_edits(previous, value)
        else:
            merged[key] = value
    return merged
