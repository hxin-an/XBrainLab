"""Translate reviewed label decisions to values accepted by recording operations.

These functions do not open files, mutate recordings or publish session state.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import numpy as np

from XBrainLab.backend.event_semantics import nonblank_class_map
from XBrainLab.backend.load_data.candidate import InterpretationCandidate
from XBrainLab.backend.load_data.choices import carrier_targets, target_event_codes
from XBrainLab.backend.load_data.event_values import (
    class_map_from_value_decisions,
    kept_label_decision,
    normalized_label_decisions,
)
from XBrainLab.backend.load_data.internal_events import event_code_from_description


def event_code_rows(loaded: Any, carrier: dict[str, Any]) -> list[dict[str, str]]:
    if not isinstance(loaded, list) or not all(isinstance(row, dict) for row in loaded):
        raise ValueError("Event-code label carrier did not produce row records.")
    rows = []
    for item in loaded:
        if item.get("onset") is None or item.get("label") is None:
            continue
        code = event_code_from_description(str(item["onset"]))
        label = str(item["label"]).strip()
        if code and label:
            rows.append({"event_code": code, "label": label})
    rows = filter_reviewed_label_values(rows, carrier)
    if not rows:
        raise ValueError("Event-code label carrier contains no usable rows.")
    return rows


def remap_events_by_label_codes(
    events: Any,
    descriptions: dict[int, str],
    code_rows: list[dict[str, str]],
    mapping: dict[Any, str],
) -> tuple[Any, dict[str, int]]:
    code_to_label: dict[str, str] = {}
    for row in code_rows:
        code, label = row["event_code"], row["label"]
        existing = code_to_label.get(code)
        if existing is not None and existing != label:
            raise ValueError(f"Event code {code} maps to multiple labels.")
        code_to_label[code] = label
    selected_rows: list[Any] = []
    event_id: dict[str, int] = {}
    for row in events:
        value = int(row[-1])
        event_code = event_code_from_description(
            descriptions.get(value, ""), fallback=str(value)
        )
        if event_code not in code_to_label:
            continue
        label_value = code_to_label[event_code]
        display_name = str(mapping.get(label_value, label_value)).strip()
        updated = row.copy()
        updated[-1] = event_id.setdefault(display_name, len(event_id) + 1)
        selected_rows.append(updated)
    if not selected_rows:
        raise ValueError("No EEG events matched reviewed event-code labels.")
    return np.asarray(selected_rows, dtype=events.dtype), event_id


def _timestamp_row_records(labels: Any) -> list[dict[str, Any]]:
    if isinstance(labels, list):
        if not all(isinstance(item, dict) for item in labels):
            raise ValueError("Timestamp label payload contains a non-row value.")
        return labels
    array = np.asarray(labels)
    if array.ndim != 2 or array.shape[1] != 3:
        raise ValueError("Sample-anchored labels are not MNE event rows.")
    return [
        {
            "onset": _python_scalar(row[0]),
            "duration": 0.0,
            "label": _python_scalar(row[2]),
        }
        for row in array
    ]


def timestamp_rows(
    loaded: Any,
    plan: dict[str, Any],
) -> list[dict[str, Any]]:
    labels = _timestamp_row_records(loaded)
    raw_decisions = plan.get("value_decisions")
    if not isinstance(raw_decisions, dict):
        return [dict(row) for row in labels]
    decisions = normalized_label_decisions(raw_decisions)
    enriched: list[dict[str, Any]] = []
    for item in labels:
        decision = kept_label_decision(item.get("label"), decisions)
        if decision is None:
            continue
        row_index = len(enriched) + 1
        row = dict(item)
        use_as_class = decision.get("use_as_class")
        if not isinstance(use_as_class, bool):
            raise ValueError(
                f"Timestamp label row {row_index} has no class-use decision.",
            )
        row["role"] = str(decision.get("role") or "unknown")
        row["use_as_class"] = use_as_class
        if use_as_class:
            class_name = str(decision.get("class_name") or "").strip()
            if not class_name:
                raise ValueError(
                    f"Timestamp label row {row_index} has no reviewed class name.",
                )
            row["class_name"] = class_name
        enriched.append(row)
    return enriched


def _python_scalar(value: Any) -> Any:
    return value.item() if isinstance(value, np.generic) else value


def class_map_for_target(
    candidate: InterpretationCandidate,
    run_mapping: dict[str, str],
    plan: dict[str, Any] | None = None,
) -> dict[str, str]:
    if not plan:
        return {**candidate.class_map, **run_mapping}
    if isinstance(plan.get("value_decisions"), dict):
        return class_map_from_value_decisions(plan["value_decisions"])
    base = dict(candidate.class_map)
    if isinstance(plan.get("run_class_map"), dict):
        if isinstance(plan.get("bids_event_review"), dict):
            base.clear()
        base.update(nonblank_class_map(plan["run_class_map"]))
    return {**base, **run_mapping}


def filter_reviewed_label_values(
    labels: Any,
    plan: dict[str, Any],
) -> Any:
    decisions = plan.get("value_decisions")
    if not isinstance(decisions, dict):
        return labels

    normalized = normalized_label_decisions(decisions)

    def is_kept(item: Any) -> bool:
        raw_value: Any = item
        if isinstance(item, dict):
            raw_value = item.get("label")
        elif isinstance(item, (list, tuple, np.ndarray)):
            if len(item) == 0:
                raise ValueError("Reviewed label row is empty.")
            raw_value = item[-1]
        return kept_label_decision(raw_value, normalized) is not None

    if isinstance(labels, np.ndarray):
        if labels.ndim == 0:
            return labels if is_kept(labels.item()) else labels.reshape(-1)[:0]
        mask = np.asarray([is_kept(item) for item in labels], dtype=bool)
        return labels[mask]
    if isinstance(labels, list):
        return [item for item in labels if is_kept(item)]
    if isinstance(labels, tuple):
        return tuple(item for item in labels if is_kept(item))
    raise ValueError("Reviewed label payload has an unsupported value shape.")


def sequence_target_event_names(plan: dict[str, Any]) -> set[str]:
    codes = carrier_targets(plan.get("selected_target_event_codes"))
    return set(
        target_event_codes(
            [c for c in codes if c != "trial order"], plan.get("selected_anchor")
        )
    )


def placement_group(
    candidate: InterpretationCandidate,
) -> tuple[str, list[dict[str, Any]]] | str:
    """Return one applicable mode and its carriers, or a blocking reason."""
    blocked: list[str] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for plan in candidate.label_carrier_plan:
        review = plan.get("placement_review")
        status = review.get("status") if isinstance(review, dict) else None
        missing_target = (
            str(plan.get("time_model") or "").strip().lower() == "trial_order"
            and str(plan.get("placement_method") or "").strip().lower()
            in {"", "eeg_event"}
            and not sequence_target_event_names(plan)
        )
        if str(status).strip() != "ready" or missing_target:
            name = str(plan.get("name") or "").strip()
            path = str(plan.get("path") or "").strip()
            blocked.append(name or Path(path).name or "unnamed label carrier")
            continue
        mode = automatic_label_mode(plan, class_map_for_target(candidate, {}, plan))
        if mode is not None:
            groups.setdefault(mode, []).append(plan)
    if blocked:
        return "Label placement is not ready: " + "; ".join(blocked) + "."
    if not groups:
        return "No reviewed label carrier is safe to apply automatically."
    if len(groups) > 1:
        return (
            "Reviewed label carriers use mixed placement modes. "
            "Import one placement mode at a time or remap labels first."
        )
    return next(iter(groups.items()))


def automatic_label_mode(plan: dict[str, Any], class_map: dict[str, str]) -> str | None:
    """Select the placement allowed by the reviewed carrier and time model."""
    if not str(plan.get("selected_label_field") or "").strip():
        return None
    carrier = str(plan.get("format") or "").strip()
    placement = str(plan.get("placement_method") or "").strip().lower()
    anchor = str(plan.get("selected_anchor") or "").strip()
    time_model = str(plan.get("time_model") or "").strip().lower()
    table = carrier in {"BIDS events", "CSV", "TSV"}
    mat = carrier in {"MAT", "MAT labels"}
    if table and anchor:
        if placement == "event_code":
            return "event_code" if class_map else None
        if time_model in {"seconds", "relative_time", "sample_index"}:
            return "timestamp"

    if not class_map or str(plan.get("granularity") or "").strip().lower() != "trial":
        return None
    if mat and anchor and time_model == "sample_index":
        return "anchored"
    if (
        (table or mat or carrier == "TXT")
        and placement in {"", "eeg_event"}
        and time_model == "trial_order"
        and sequence_target_event_names(plan)
    ):
        return "sequence"
    return None


def import_mapping(
    class_map: dict[str, str],
) -> dict[Any, str]:
    # Text carriers keep exact categories (including "01"). MAT payloads
    # can carry the same canonical decimal keys as numeric scalars.
    mapping: dict[Any, str] = dict(class_map)
    for key, value in class_map.items():
        with contextlib.suppress(ValueError):
            code = int(key)
            if str(code) == key:
                mapping[code] = value
    return mapping
