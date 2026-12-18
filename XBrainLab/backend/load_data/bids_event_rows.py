"""Review BIDS events.tsv fields and placement against one recording's bounds."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .event_loader import (
    timestamp_interval_exceeds_recording,
    timestamp_onset_exceeds_recording,
    timestamp_rows_from_sample_index,
)
from .event_values import RESOLVED, class_map_from_value_decisions
from .label_loader import timestamp_duration_value


def _bids_numeric_value(value: Any) -> tuple[Decimal | None, str]:
    text = str(value).strip()
    if text == "n/a":
        return None, "unknown"
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, "malformed"
    if not result.is_finite():
        return None, "malformed"
    return result, "known"


def _selected_label(value: Any) -> str:
    text = str(value).strip()
    return "" if not text or text == "n/a" else text


def event_issue(code: str, row: int | None, message: str) -> dict[str, Any]:
    return {"code": code, "row": row, "message": message}


@dataclass(frozen=True, slots=True)
class _EventFields:
    """One run's resolved columns and placement inputs, shared across rows."""

    label: str
    code: str
    decisions: dict[str, Any]
    plan: dict[str, Any]
    recording: dict[str, Any]
    timestamp_placement: bool


def _review_fields(
    columns: dict[str, str],
    plan: dict[str, Any],
    recording: dict[str, Any],
    timestamp_placement: bool,
    schema_issues: list[dict[str, Any]],
    compatibility_issues: list[dict[str, Any]],
) -> _EventFields:
    label_field = str(plan.get("selected_label_field") or "trial_type").lower()
    schema_issues.extend(
        event_issue(f"missing_{name}_column", None, f"{name} column is missing")
        for name in ("onset", "duration")
        if name not in columns
    )
    if label_field not in columns:
        compatibility_issues.insert(
            0,
            event_issue(
                "selected_label_column_missing",
                None,
                f"selected label column {label_field} is missing",
            ),
        )
    decisions = plan.get("value_decisions")
    return _EventFields(
        label=label_field,
        code="value" if "value" in columns else label_field,
        decisions=decisions if isinstance(decisions, dict) else {},
        plan=plan,
        recording=recording,
        timestamp_placement=timestamp_placement,
    )


def _review_row(
    index: int,
    source_row: dict[str, str],
    fields: _EventFields,
    evidence: dict[str, Any],
    unresolved_values: set[str],
) -> tuple[dict[str, Any], str]:
    raw_onset = source_row.get("onset", "").strip()
    raw_duration = source_row.get("duration", "").strip()
    issues, duration_unknown = _review_bids_timing(index, source_row, evidence)
    evidence["bids_schema"]["issues"].extend(issues)
    selected_label = _selected_label(source_row.get(fields.label, ""))
    event_code = source_row.get(fields.code, "").strip()
    raw_decision = fields.decisions.get(selected_label)
    decision = raw_decision if isinstance(raw_decision, dict) else {}
    resolved = decision.get("decision") == RESOLVED
    if selected_label and not resolved:
        unresolved_values.add(selected_label)
    status, code, message, timing = _row_placement(
        source_row,
        fields,
        selected_label,
        decision if resolved else None,
        schema_invalid=bool(issues),
    )
    duration_unknown = timing.get("duration_unknown", duration_unknown)
    review: dict[str, Any] = {
        "row": index,
        "raw_onset": raw_onset,
        "raw_duration": raw_duration,
        "selected_label": selected_label,
        "event_code": event_code,
        "bids_schema_status": "invalid" if issues else "valid",
        "schema_issue_codes": [issue["code"] for issue in issues],
        "placement_status": status,
        "placement_code": code,
        "duration_provenance": "unknown_n/a" if duration_unknown else "known",
    }
    if fields.timestamp_placement:
        review["placement_onset_seconds"] = timing.get("onset")
        review["placement_duration_seconds"] = timing.get("duration")
    review["value_decision"] = dict(decision)
    return review, message


def _collect_rows(
    rows: list[dict[str, str]],
    columns: dict[str, str],
    fields: _EventFields,
    evidence: dict[str, Any],
    compatibility_issues: list[dict[str, Any]],
) -> tuple[dict[str, None], dict[str, set[str]]]:
    """Keep input order, including excluded rows and unresolved values."""
    placement = evidence["placement"]
    by_code = (
        str(fields.plan.get("placement_method") or "").strip().lower() == "event_code"
    )
    usable_labels: dict[str, None] = {}
    code_labels: dict[str, set[str]] = {}
    unresolved_values: set[str] = set()
    row_issues: list[dict[str, Any]] = []
    for index, raw_row in enumerate(rows, start=2):
        source = {name: raw_row.get(column, "") for name, column in columns.items()}
        row, message = _review_row(index, source, fields, evidence, unresolved_values)
        evidence["row_evidence"].append(row)
        label, code = row["selected_label"], row["event_code"]
        if row["placement_status"] == "usable":
            placement["usable_event_count"] += 1
            if by_code and code:
                code_labels.setdefault(code, set()).add(label)
            elif not by_code:
                usable_labels[label] = None
            if row["duration_provenance"] == "unknown_n/a":
                placement["unknown_duration_rows"].append(
                    {
                        "row": index,
                        "raw_duration": row["raw_duration"],
                        "placement_duration_seconds": 0.0,
                    }
                )
        elif row["placement_status"] == "excluded":
            placement["excluded_rows"].append(
                {
                    "row": index,
                    "code": row["placement_code"],
                    "message": message,
                    "raw_onset": row["raw_onset"],
                    "raw_duration": row["raw_duration"],
                    "selected_label": label,
                }
            )
        elif row["placement_code"]:
            row_issues.append(event_issue(row["placement_code"], index, message))

    if unresolved_values:
        compatibility_issues.append(
            event_issue(
                "unresolved_event_value_decisions",
                None,
                "selected event values have no complete semantic decision: "
                + ", ".join(sorted(unresolved_values)),
            )
        )
    compatibility_issues.extend(row_issues)
    return usable_labels, code_labels


def review_event_table(
    rows: list[dict[str, str]],
    columns: dict[str, str],
    *,
    plan: dict[str, Any],
    recording: dict[str, Any],
    timestamp_placement: bool,
    compatibility_issues: list[dict[str, Any]],
    evidence: dict[str, Any],
) -> dict[str, str]:
    """Accumulate schema, placement and class evidence in source-row order."""
    schema = evidence["bids_schema"]
    schema_issues = schema["issues"]
    fields = _review_fields(
        columns,
        plan,
        recording,
        timestamp_placement,
        schema_issues,
        compatibility_issues,
    )
    usable_labels, code_labels = _collect_rows(
        rows, columns, fields, evidence, compatibility_issues
    )
    schema["status"] = "invalid" if schema_issues else "valid"
    placement = evidence["placement"]
    excluded_rows = placement["excluded_rows"]
    unknown_duration_rows = placement["unknown_duration_rows"]
    can_place = not schema_issues and recording["issue"] is None
    if can_place and not placement["usable_event_count"]:
        compatibility_issues.append(
            event_issue(
                "no_usable_selected_label_events",
                None,
                "no usable selected-label BIDS events remain after XBrainLab "
                "placement review",
            )
        )
    event_code_class_map = _resolve_code_labels(code_labels, compatibility_issues)
    usable_labels.update(dict.fromkeys(event_code_class_map.values()))
    all_issues = [*schema_issues, *compatibility_issues]
    if all_issues:
        status = placement_status = "blocked"
    else:
        placement_status = "ready_with_exclusions" if excluded_rows else "ready"
        status = "needs_review" if excluded_rows or unknown_duration_rows else "safe"
    placement.update(
        status=placement_status,
        excluded_event_count=len(excluded_rows),
        unknown_duration_count=len(unknown_duration_rows),
    )
    evidence.update(
        status=status,
        event_code_class_map=event_code_class_map,
        issues=all_issues,
    )
    classes = class_map_from_value_decisions(fields.decisions)
    return {label: classes[label] for label in usable_labels if label in classes}


def _resolve_code_labels(
    code_labels: dict[str, set[str]],
    compatibility_issues: list[dict[str, Any]],
) -> dict[str, str]:
    """Admit only unambiguous codes within this run, in stable code order."""
    event_code_class_map = {}
    for code, labels in sorted(code_labels.items()):
        if len(labels) > 1:
            compatibility_issues.append(
                event_issue(
                    "event_code_has_multiple_classes",
                    None,
                    f"event code {code} maps to multiple classes in one run",
                )
            )
        else:
            event_code_class_map[code] = next(iter(labels))
    return event_code_class_map


def _review_bids_timing(
    index: int,
    source_row: dict[str, str],
    evidence: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Check required BIDS fields independently of the selected placement clock."""
    issues: list[dict[str, Any]] = []
    special = evidence["bids_schema"]["legal_special_values"]
    duration_unknown = False
    for name in ("onset", "duration"):
        if name not in source_row:
            continue  # Missing columns are reported once at the table level.
        value, kind = _bids_numeric_value(source_row[name])
        if kind == "malformed":
            issues.append(
                event_issue(
                    f"malformed_{name}",
                    index,
                    f"{name} is neither finite numeric nor canonical n/a",
                )
            )
        elif kind == "unknown":
            special[f"unknown_{name}_count"] += 1
            if name == "duration":
                duration_unknown = True
        elif value is not None and value < 0:
            if name == "duration":
                issues.append(
                    event_issue(
                        "negative_duration", index, "known duration is negative"
                    )
                )
            else:
                special["negative_onset_count"] += 1
        elif name == "duration" and value == 0:
            evidence["zero_duration_event_count"] += 1
    return issues, duration_unknown


def _row_placement(
    source_row: dict[str, str],
    fields: _EventFields,
    selected_label: str,
    decision: dict[str, Any] | None,
    *,
    schema_invalid: bool,
) -> tuple[str, str, str, dict[str, Any]]:
    """Decide one row against the selected fields and the stored recording."""
    if schema_invalid:
        return "blocked", "", "", {}
    if not selected_label:
        return (
            "excluded",
            "selected_label_missing",
            "selected label is empty or BIDS n/a",
            {},
        )
    if decision is None:
        return (
            "blocked",
            "value_decision_unresolved",
            "selected label has no complete semantic decision",
            {},
        )
    if decision.get("keep_event") is not True:
        return (
            "excluded",
            "value_decision_drop",
            "selected label was explicitly excluded",
            {},
        )
    duration = fields.recording["recording_duration"]
    if duration is None:
        return "blocked", "", "", {}
    if not fields.timestamp_placement:
        return "usable", "", "", {}
    try:
        timing = _selected_timestamp_timing(
            source_row,
            plan=fields.plan,
            recording=fields.recording,
        )
    except (KeyError, TypeError, ValueError) as exc:
        return "blocked", "selected_timing_invalid", str(exc), {}
    code, message = _timestamp_issue(timing, fields.recording, duration)
    return "blocked" if code else "usable", code, message, timing


def _timestamp_issue(
    timing: dict[str, Any], recording: dict[str, Any], duration: Decimal
) -> tuple[str, str]:
    onset, interval = timing["onset"], timing["duration"]
    if onset is None or interval is None:
        return (
            "onset_unknown",
            "onset is unknown and cannot be placed on stored EEG",
        )
    if onset < 0:
        return (
            "onset_before_stored_recording",
            "onset precedes the stored EEG time range",
        )
    if interval < 0:
        return (
            "selected_duration_negative",
            "selected placement duration is negative",
        )
    if onset >= duration:
        return (
            "onset_at_or_after_recording_end",
            "onset is at or after the stored EEG end",
        )
    bounds = {
        "sfreq": recording["sampling_frequency_hz"],
        "n_times": recording["sample_count"],
    }
    if timestamp_onset_exceeds_recording(onset, **bounds):
        return (
            "onset_after_last_stored_sample",
            "onset is after the last stored EEG sample",
        )
    if timestamp_interval_exceeds_recording(onset, interval, **bounds):
        return (
            "interval_exceeds_recording_end",
            "onset plus duration exceeds the stored EEG end",
        )
    return "", ""


def _selected_timestamp_timing(
    source_row: dict[str, Any],
    *,
    plan: dict[str, Any],
    recording: dict[str, Any],
) -> dict[str, Any]:
    """Use the loader's selected fields and sample coordinate conversion."""
    anchor = str(plan.get("selected_anchor") or "onset").strip().lower()
    duration_field = (
        str(plan.get("selected_duration_field") or "duration").strip().lower()
    )
    onset, onset_kind = _bids_numeric_value(str(source_row[anchor]).strip())
    duration = timestamp_duration_value(
        source_row, onset_field=anchor, duration_field=duration_field
    )
    parsed_duration, duration_kind = _bids_numeric_value(str(duration).strip())
    if onset_kind == "malformed" or duration_kind == "malformed":
        raise ValueError(
            "Selected onset or duration is not finite numeric or BIDS n/a."
        )
    if onset is None:
        return {
            "onset": None,
            "duration": None,
            "duration_unknown": duration_kind == "unknown",
        }
    timing = {
        "onset": float(onset),
        "duration": float(parsed_duration) if parsed_duration is not None else 0.0,
    }
    if str(plan.get("time_model") or "").strip().lower() == "sample_index":
        if onset < 0:
            raise ValueError("Selected BIDS sample coordinates must be non-negative.")
        origin = str(plan.get("sample_index_origin") or "")
        first_sample = recording.get("first_sample")
        if first_sample is None and origin == "absolute":
            raise ValueError(
                "Absolute sample placement requires the stored first sample."
            )
        timing = timestamp_rows_from_sample_index(
            [timing],
            sfreq=recording["sampling_frequency_hz"],
            # The first sample algebraically cancels for recording-relative indexes.
            first_samp=first_sample if first_sample is not None else 0,
            sample_index_base=str(plan.get("sample_index_base") or ""),
            sample_index_origin=origin,
        )[0]
    return {**timing, "duration_unknown": duration_kind == "unknown"}
