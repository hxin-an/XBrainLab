"""Per-run BIDS event compatibility and XBrainLab placement policy."""

from __future__ import annotations

import contextlib
import csv
import math
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from XBrainLab.backend.load_data.event_loader import (
    timestamp_interval_exceeds_recording,
    timestamp_onset_exceeds_recording,
    timestamp_rows_from_sample_index,
)
from XBrainLab.backend.load_data.label_loader import timestamp_duration_value
from XBrainLab.backend.load_data.raw_data_loader import load_raw_data

from .event_values import (
    RESOLVED,
    class_map_from_value_decisions,
)
from .parsed_cache import (
    ParsedContentTooLargeError,
    parsed_delimited_table,
    parsed_json_value,
)
from .path_identity import lexical_path_identity
from .placement import timestamp_placement_contract_review
from .public_projection import PUBLIC_EVIDENCE_PREVIEW_LIMIT
from .resource_reader import AdmittedResourceReader


@dataclass(frozen=True)
class StrictBidsEventReview:
    """Reviewed plans and evidence for the selected BIDS run scope."""

    label_carrier_plan: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    blocked_reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def review_strict_bids_event_runs(
    *,
    bids: dict[str, Any],
    selected_eeg_files: list[str],
    label_carrier_plan: list[dict[str, Any]],
    resource_reader: AdmittedResourceReader | None = None,
) -> StrictBidsEventReview:
    """Bind and validate each selected BIDS EEG run against its events file."""
    plans = [dict(plan) for plan in label_carrier_plan]
    layout = [dict(row) for row in bids.get("layout", []) if isinstance(row, dict)]
    if not bids.get("is_bids") or not selected_eeg_files or not layout:
        return StrictBidsEventReview(label_carrier_plan=plans)

    selected = {_path_key(path): str(path) for path in selected_eeg_files}
    layout_by_file = {
        _path_key(str(row.get("file") or "")): row
        for row in layout
        if str(row.get("file") or "").strip()
    }
    eeg_json_by_recording = {
        _path_key(str(recording)): [str(path) for path in paths if str(path).strip()]
        for recording, paths in dict(bids.get("eeg_json_by_recording") or {}).items()
        if isinstance(paths, list | tuple)
    }
    plan_indexes = {
        _path_key(str(plan.get("path") or "")): index
        for index, plan in enumerate(plans)
        if str(plan.get("path") or "").strip()
    }
    file_mapping: dict[str, str] = {}
    pairing_issues: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []
    blocked_reasons: list[str] = []
    warnings: list[str] = []
    configured_targets = {
        index: [
            *list(plan.get("selected_target_files") or []),
            *(
                [str(plan["selected_target_file"])]
                if plan.get("selected_target_file")
                else []
            ),
        ]
        for index, plan in enumerate(plans)
    }
    runs_by_plan: dict[int, list[dict[str, Any]]] = {}

    for selected_key, selected_path in selected.items():
        layout_row = layout_by_file.get(selected_key)
        if layout_row is None:
            pairing_issues.append(
                {
                    "code": "selected_run_missing_from_bids_layout",
                    "affected_eeg_file": selected_path,
                    "message": (
                        "Selected EEG file is missing from the scanned BIDS run layout."
                    ),
                }
            )
            continue
        eeg_path = str(layout_row.get("file") or selected_path)
        if "eeg_json_files" not in layout_row:
            layout_row["eeg_json_files"] = eeg_json_by_recording.get(
                _path_key(eeg_path),
                [],
            )
        events_path = str(layout_row.get("events_file") or "").strip()
        if not events_path:
            pairing_issues.append(
                {
                    "code": "selected_run_missing_events_file",
                    "affected_eeg_file": eeg_path,
                    "message": "Selected BIDS EEG run has no paired events.tsv.",
                }
            )
            continue
        file_mapping[eeg_path] = events_path
        plan_index = plan_indexes.get(_path_key(events_path))
        if plan_index is None:
            pairing_issues.append(
                {
                    "code": "selected_run_events_not_reviewed",
                    "affected_eeg_file": eeg_path,
                    "events_file": events_path,
                    "message": (
                        "The paired BIDS events.tsv is not in the reviewed plan."
                    ),
                }
            )
            continue

        plan = plans[plan_index]
        selected_targets = configured_targets[plan_index]
        resolved_targets = {
            _path_key(_resolve_selected_target(str(target), selected_eeg_files))
            for target in selected_targets
        }
        if selected_targets and _path_key(eeg_path) not in resolved_targets:
            pairing_issues.append(
                {
                    "code": "events_file_targets_wrong_run",
                    "affected_eeg_file": eeg_path,
                    "events_file": events_path,
                    "selected_target_file": ", ".join(selected_targets),
                    "expected_target_file": eeg_path,
                    "message": "BIDS events carrier targets the wrong BIDS run.",
                }
            )
        guard = (
            resource_reader.guard(
                [eeg_path, events_path],
                purpose="BIDS run review",
            )
            if resource_reader is not None
            else contextlib.nullcontext()
        )
        with guard:
            run_evidence, effective_class_map = _review_one_run(
                eeg_path=eeg_path,
                events_path=events_path,
                plan=plan,
                layout_row=layout_row,
                resource_reader=resource_reader,
            )
        if effective_class_map:
            plan["run_class_map"] = effective_class_map
        runs_by_plan.setdefault(plan_index, []).append(run_evidence)
        runs.append(run_evidence)
        if run_evidence["issues"]:
            issue_rows = _bounded_issue_rows_summary(run_evidence["issues"])
            if run_evidence["bids_schema"]["issues"]:
                blocked_reasons.append(
                    "BIDS events field value review for "
                    f"{Path(eeg_path).name} is blocked: {issue_rows}"
                )
            else:
                blocked_reasons.append(
                    f"XBrainLab event placement for {Path(eeg_path).name} is "
                    f"blocked: {issue_rows}"
                )
        else:
            warnings.extend(_run_placement_warnings(run_evidence))

    for plan_index, carrier_runs in runs_by_plan.items():
        plan = plans[plan_index]
        reviews = {
            run["eeg_file"]: {
                "eeg_file": run["eeg_file"],
                "events_file": run["events_file"],
                "source_event_count": run["event_count"],
                "row_evidence": [dict(row) for row in run["row_evidence"]],
                "placement": dict(run["placement"]),
            }
            for run in carrier_runs
        }
        if len(reviews) == 1:
            target, review = next(iter(reviews.items()))
            plan["selected_target_file"] = target
            plan["bids_expected_target_file"] = target
            plan["bids_event_review"] = review
        else:
            plan.pop("selected_target_file", None)
            plan.pop("bids_expected_target_file", None)
            plan.pop("bids_event_review", None)
            plan["selected_target_files"] = list(reviews)
            plan["bids_event_review_by_target"] = reviews
        blocked_run = next(
            (run for run in carrier_runs if run["placement"]["status"] == "blocked"),
            None,
        )
        plan["placement_review"] = _plan_placement_review(
            blocked_run or carrier_runs[0]
        )

    for issue in pairing_issues:
        eeg_name = Path(str(issue.get("affected_eeg_file") or "")).name
        events_name = Path(str(issue.get("events_file") or "")).name
        details = ": ".join(part for part in (events_name, eeg_name) if part)
        blocked_reasons.append(
            f"{issue['message']}" + (f" Affected run: {details}." if details else "")
        )

    # Per-carrier value decisions are namespaced by their selected EEG run.
    # Conflicting meanings within one run are rejected in ``_review_one_run``;
    # the same raw code may intentionally mean something else in another run.
    if blocked_reasons:
        status = "blocked"
    elif warnings:
        status = "needs_review"
    else:
        status = "safe"
    evidence = {
        "policy": "strict_bids_selected_run_events",
        "status": status,
        "file_mapping": file_mapping,
        "pairing_issues": pairing_issues,
        "mapping_conflicts": [],
        "mapping_scope": "per_carrier_selected_run",
        "runs": runs,
    }
    return StrictBidsEventReview(
        label_carrier_plan=plans,
        evidence=evidence,
        blocked_reasons=list(dict.fromkeys(blocked_reasons)),
        warnings=list(dict.fromkeys(warnings)),
    )


def bids_plan_for_target(plan: dict[str, Any], eeg_file: str) -> dict[str, Any]:
    """Select one run's reviewed evidence from a shared inherited carrier."""
    reviews = plan.get("bids_event_review_by_target")
    if not isinstance(reviews, dict):
        return plan
    review = reviews.get(eeg_file)
    if not isinstance(review, dict):
        raise ValueError("Shared BIDS events have no review for the selected EEG run.")
    return {**plan, "bids_event_review": review}


def _bounded_issue_rows_summary(issues: list[dict[str, Any]]) -> str:
    """Keep blocker text reviewable while retaining full structured evidence."""
    preview = issues[:PUBLIC_EVIDENCE_PREVIEW_LIMIT]
    summary = ", ".join(
        f"row {issue['row']} ({issue['message']})"
        if issue.get("row") is not None
        else str(issue["message"])
        for issue in preview
    )
    omitted = len(issues) - len(preview)
    if omitted:
        noun = "issue" if omitted == 1 else "issues"
        summary += f", and {omitted} more {noun}"
    return summary


def _review_one_run(
    *,
    eeg_path: str,
    events_path: str,
    plan: dict[str, Any],
    layout_row: dict[str, Any],
    resource_reader: AdmittedResourceReader | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    evidence: dict[str, Any] = {
        "eeg_file": eeg_path,
        "events_file": events_path,
        "status": "not_checked",
        "sampling_frequency_hz": None,
        "sample_count": None,
        "recording_duration_seconds": None,
        "recording_timeline": {
            "recording_type": "continuous",
            "epoch_length_seconds": None,
            "source_files": [],
        },
        "event_count": 0,
        "zero_duration_event_count": 0,
        "event_code_class_map": {},
        "bids_schema": {
            "status": "not_checked",
            "issues": [],
            "legal_special_values": {
                "negative_onset_count": 0,
                "unknown_onset_count": 0,
                "unknown_duration_count": 0,
            },
        },
        "placement": {
            "status": "not_checked",
            "usable_event_count": 0,
            "excluded_event_count": 0,
            "excluded_rows": [],
            "unknown_duration_count": 0,
            "unknown_duration_rows": [],
        },
        "row_evidence": [],
        "issues": [],
    }
    eeg_file = Path(eeg_path)
    events_file = Path(events_path)
    if not eeg_file.is_file() or not events_file.is_file():
        issue = _issue(
            "selected_run_file_unavailable",
            None,
            "paired EEG or events.tsv file is unavailable",
        )
        rows, columns = [], {}
    else:
        rows, columns, issue = _read_events_rows(events_file)
    if issue is not None:
        evidence["status"] = "blocked"
        evidence["placement"]["status"] = "blocked"
        evidence["issues"] = [issue]
        return evidence, {}
    evidence["event_count"] = len(rows)
    compatibility_issues: list[dict[str, Any]] = []
    recording = _recording_metadata(eeg_file, resource_reader=resource_reader)
    recording_issue = recording["issue"]
    recording_duration: Decimal | None = recording["recording_duration"]
    if recording_issue is None and recording_duration is not None:
        evidence.update(
            {
                "sampling_frequency_hz": recording["sampling_frequency_hz"],
                "sample_count": recording["sample_count"],
                "recording_duration_seconds": float(recording_duration),
            }
        )
    else:
        compatibility_issues.append(
            recording_issue
            if isinstance(recording_issue, dict)
            else _issue(
                "recording_metadata_unavailable",
                None,
                "recording duration metadata is unavailable",
            )
        )

    timestamp_placement = str(plan.get("placement_method") or "").strip() in {
        "time_field",
        "interval",
    }
    if timestamp_placement:
        contract_review = timestamp_placement_contract_review(plan)
        if contract_review.get("status") == "blocked":
            compatibility_issues.append(
                _issue(
                    contract_review["decision_code"],
                    None,
                    contract_review["summary"],
                )
            )
    timeline = _bids_recording_timeline_metadata(
        layout_row,
        resource_reader=resource_reader,
    )
    evidence["recording_timeline"] = {
        "recording_type": timeline["recording_type"],
        "epoch_length_seconds": timeline["epoch_length_seconds"],
        "source_files": timeline["source_files"],
    }
    if timestamp_placement and timeline["issue"] is not None:
        compatibility_issues.append(timeline["issue"])
    effective_classes = _review_event_table(
        rows,
        columns,
        plan=plan,
        recording=recording,
        evidence=evidence,
        timestamp_placement=timestamp_placement,
        compatibility_issues=compatibility_issues,
    )
    return evidence, effective_classes


def _review_event_table(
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
    legal_special_values = schema["legal_special_values"]
    onset_column = columns.get("onset")
    duration_column = columns.get("duration")
    label_field = str(plan.get("selected_label_field") or "trial_type").lower()
    label_column = columns.get(label_field)
    code_column = columns.get("value") or label_column
    if onset_column is None:
        schema_issues.append(
            _issue("missing_onset_column", None, "onset column is missing")
        )
    if duration_column is None:
        schema_issues.append(
            _issue("missing_duration_column", None, "duration column is missing")
        )
    if label_column is None:
        compatibility_issues.insert(
            0,
            _issue(
                "selected_label_column_missing",
                None,
                f"selected label column {label_field} is missing",
            ),
        )

    row_evidence: list[dict[str, Any]] = []
    usable_count = 0
    usable_labels: dict[str, None] = {}
    code_labels: dict[str, set[str]] = {}
    event_code_placement = (
        str(plan.get("placement_method") or "").strip().lower() == "event_code"
    )
    excluded_rows: list[dict[str, Any]] = []
    unknown_duration_rows: list[dict[str, Any]] = []
    raw_decisions = plan.get("value_decisions")
    value_decisions = raw_decisions if isinstance(raw_decisions, dict) else {}
    unresolved_values: set[str] = set()
    row_issues: list[dict[str, Any]] = []
    zero_duration_count = 0
    for index, raw_row in enumerate(rows, start=2):
        raw_onset = str(raw_row.get(onset_column) or "").strip() if onset_column else ""
        raw_duration = (
            str(raw_row.get(duration_column) or "").strip() if duration_column else ""
        )
        onset, onset_kind = _bids_numeric_value(raw_onset)
        event_duration, duration_kind = _bids_numeric_value(raw_duration)
        row_schema_issues: list[dict[str, Any]] = []
        if onset_column is not None and onset_kind == "malformed":
            row_schema_issues.append(
                _issue(
                    "malformed_onset",
                    index,
                    "onset is neither finite numeric nor canonical n/a",
                )
            )
        if duration_column is not None and duration_kind == "malformed":
            row_schema_issues.append(
                _issue(
                    "malformed_duration",
                    index,
                    "duration is neither finite numeric nor canonical n/a",
                )
            )
        if event_duration is not None and event_duration < 0:
            row_schema_issues.append(
                _issue("negative_duration", index, "known duration is negative")
            )
        schema_issues.extend(row_schema_issues)
        if onset_kind == "unknown":
            legal_special_values["unknown_onset_count"] += 1
        elif onset is not None and onset < 0:
            legal_special_values["negative_onset_count"] += 1
        if duration_kind == "unknown":
            legal_special_values["unknown_duration_count"] += 1
        elif event_duration == 0:
            zero_duration_count += 1
        raw_label = str(raw_row.get(label_column) or "").strip() if label_column else ""
        selected_label = _selected_label(raw_label)
        event_code = (
            str(raw_row.get(code_column) or "").strip()
            if code_column is not None
            else ""
        )
        value_decision = value_decisions.get(selected_label)
        if selected_label and (
            not isinstance(value_decision, dict)
            or value_decision.get("decision") != RESOLVED
        ):
            unresolved_values.add(selected_label)
        placement_status, placement_code, placement_message, timing = _row_placement(
            raw_row,
            columns,
            selected_label=selected_label,
            decision=value_decision,
            schema_invalid=bool(row_schema_issues),
            recording=recording,
            plan=plan,
            timestamp_placement=timestamp_placement,
        )
        duration_unknown = timing.get("duration_unknown", duration_kind == "unknown")
        row_review = {
            "row": index,
            "raw_onset": raw_onset,
            "raw_duration": raw_duration,
            "selected_label": selected_label,
            "event_code": event_code,
            "bids_schema_status": ("invalid" if row_schema_issues else "valid"),
            "schema_issue_codes": [issue["code"] for issue in row_schema_issues],
            "placement_status": placement_status,
            "placement_code": placement_code,
            "duration_provenance": ("unknown_n/a" if duration_unknown else "known"),
            **(
                {
                    "placement_onset_seconds": timing.get("onset"),
                    "placement_duration_seconds": timing.get("duration"),
                }
                if timestamp_placement
                else {}
            ),
            "value_decision": dict(value_decision)
            if isinstance(value_decision, dict)
            else {},
        }
        row_evidence.append(row_review)
        if placement_status == "usable":
            usable_count += 1
            if event_code_placement and event_code:
                code_labels.setdefault(event_code, set()).add(selected_label)
            elif not event_code_placement:
                usable_labels[selected_label] = None
            if duration_unknown:
                unknown_duration_rows.append(
                    {
                        "row": index,
                        "raw_duration": raw_duration,
                        "placement_duration_seconds": 0.0,
                    }
                )
        elif placement_status == "excluded":
            excluded_rows.append(
                {
                    "row": index,
                    "code": placement_code,
                    "message": placement_message,
                    "raw_onset": raw_onset,
                    "raw_duration": raw_duration,
                    "selected_label": selected_label,
                }
            )
        elif placement_status == "blocked" and placement_code:
            row_issues.append(_issue(placement_code, index, placement_message))

    schema["status"] = "invalid" if schema_issues else "valid"
    if unresolved_values:
        compatibility_issues.append(
            _issue(
                "unresolved_event_value_decisions",
                None,
                "selected event values have no complete semantic decision: "
                + ", ".join(sorted(unresolved_values)),
            )
        )
    compatibility_issues.extend(row_issues)
    if not schema_issues and recording["issue"] is None and not usable_count:
        compatibility_issues.append(
            _issue(
                "no_usable_selected_label_events",
                None,
                "no usable selected-label BIDS events remain after XBrainLab "
                "placement review",
            )
        )

    event_code_class_map = {}
    for code, labels in sorted(code_labels.items()):
        if len(labels) > 1:
            compatibility_issues.append(
                _issue(
                    "event_code_has_multiple_classes",
                    None,
                    f"event code {code} maps to multiple classes in one run",
                )
            )
        else:
            label = next(iter(labels))
            event_code_class_map[code] = label
            usable_labels[label] = None
    carrier_class_map = class_map_from_value_decisions(value_decisions)
    effective_class_map = {
        label: carrier_class_map[label]
        for label in usable_labels
        if label in carrier_class_map
    }

    all_issues = [*schema_issues, *compatibility_issues]
    if all_issues:
        placement_status = "blocked"
    elif excluded_rows:
        placement_status = "ready_with_exclusions"
    else:
        placement_status = "ready"
    evidence["placement"].update(
        {
            "status": placement_status,
            "usable_event_count": usable_count,
            "excluded_event_count": len(excluded_rows),
            "excluded_rows": excluded_rows,
            "unknown_duration_count": len(unknown_duration_rows),
            "unknown_duration_rows": unknown_duration_rows,
        }
    )
    if all_issues:
        status = "blocked"
    elif excluded_rows or unknown_duration_rows:
        status = "needs_review"
    else:
        status = "safe"
    evidence.update(
        {
            "status": status,
            "zero_duration_event_count": zero_duration_count,
            "event_code_class_map": event_code_class_map,
            "row_evidence": row_evidence,
            "issues": all_issues,
        }
    )
    return effective_class_map


def _row_placement(
    raw_row: dict[str, str],
    columns: dict[str, str],
    *,
    selected_label: str,
    decision: Any,
    schema_invalid: bool,
    recording: dict[str, Any],
    plan: dict[str, Any],
    timestamp_placement: bool,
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
    if not isinstance(decision, dict) or decision.get("decision") != RESOLVED:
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
    duration = recording["recording_duration"]
    if duration is None:
        return "blocked", "", "", {}
    if not timestamp_placement:
        return "usable", "", "", {}
    try:
        timing = _selected_timestamp_timing(
            {name: raw_row.get(column, "") for name, column in columns.items()},
            plan=plan,
            recording=recording,
        )
    except (KeyError, TypeError, ValueError) as exc:
        return "blocked", "selected_timing_invalid", str(exc), {}
    onset, interval = timing["onset"], timing["duration"]
    if onset is None or interval is None:
        return (
            "blocked",
            "onset_unknown",
            "onset is unknown and cannot be placed on stored EEG",
            timing,
        )
    if onset < 0:
        return (
            "blocked",
            "onset_before_stored_recording",
            "onset precedes the stored EEG time range",
            timing,
        )
    if interval < 0:
        return (
            "blocked",
            "selected_duration_negative",
            "selected placement duration is negative",
            timing,
        )
    if onset >= duration:
        return (
            "blocked",
            "onset_at_or_after_recording_end",
            "onset is at or after the stored EEG end",
            timing,
        )
    bounds = {
        "sfreq": recording["sampling_frequency_hz"],
        "n_times": recording["sample_count"],
    }
    if timestamp_onset_exceeds_recording(onset, **bounds):
        return (
            "blocked",
            "onset_after_last_stored_sample",
            "onset is after the last stored EEG sample",
            timing,
        )
    if timestamp_interval_exceeds_recording(onset, interval, **bounds):
        return (
            "blocked",
            "interval_exceeds_recording_end",
            "onset plus duration exceeds the stored EEG end",
            timing,
        )
    return "usable", "", "", timing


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


def prepare_bids_timestamp_rows_for_placement(
    labels: Any,
    plan: dict[str, Any],
) -> tuple[Any, dict[str, Any] | None]:
    """Apply the reviewed BIDS row policy before timestamp annotations."""
    review = plan.get("bids_event_review")
    if not isinstance(review, dict):
        return labels, None
    if not isinstance(labels, list):
        raise ValueError("Reviewed BIDS timestamp labels are not row records.")
    row_evidence = review.get("row_evidence")
    if not isinstance(row_evidence, list) or len(row_evidence) != len(labels):
        raise ValueError(
            "Reviewed BIDS event rows changed after preview; rescan before applying."
        )

    filtered: list[dict[str, Any]] = []
    excluded_reasons: dict[str, int] = {}
    unknown_duration_rows: list[int] = []
    for index, (item, raw_review) in enumerate(
        zip(labels, row_evidence, strict=True),
        start=2,
    ):
        if not isinstance(raw_review, dict) or int(raw_review.get("row", -1)) != index:
            raise ValueError(
                "Reviewed BIDS event row order changed after preview; rescan before "
                "applying."
            )
        placement_status = str(raw_review.get("placement_status") or "")
        if placement_status == "excluded":
            code = str(raw_review.get("placement_code") or "unspecified")
            excluded_reasons[code] = excluded_reasons.get(code, 0) + 1
            continue
        if placement_status != "usable" or not isinstance(item, dict):
            raise ValueError(f"BIDS event row {index} is not approved for placement.")
        row = dict(item)
        if raw_review.get("duration_provenance") == "unknown_n/a":
            row["duration"] = 0.0
            unknown_duration_rows.append(index)
        onset = _finite_float(row.get("onset"), field="onset", row=index)
        duration = _finite_float(row.get("duration"), field="duration", row=index)
        if onset < 0 or duration < 0:
            raise ValueError(
                f"BIDS event row {index} failed reviewed placement bounds."
            )
        row["onset"] = onset
        row["duration"] = duration
        filtered.append(row)

    placement = review.get("placement")
    if not isinstance(placement, dict) or len(filtered) != int(
        placement.get("usable_event_count", -1)
    ):
        raise ValueError(
            "Reviewed BIDS usable event count changed after preview; rescan before "
            "applying."
        )
    if not filtered:
        raise ValueError("No reviewed BIDS event rows are usable for placement.")
    summary = {
        "eeg_file": str(review.get("eeg_file") or ""),
        "events_file": str(review.get("events_file") or ""),
        "source_event_count": int(review.get("source_event_count", len(labels))),
        "usable_event_count": len(filtered),
        "excluded_event_count": sum(excluded_reasons.values()),
        "excluded_reasons": dict(sorted(excluded_reasons.items())),
        "unknown_duration_count": len(unknown_duration_rows),
        "unknown_duration_rows": unknown_duration_rows,
    }
    return filtered, summary


def _plan_placement_review(run_evidence: dict[str, Any]) -> dict[str, Any]:
    placement = run_evidence["placement"]
    usable = int(placement["usable_event_count"])
    excluded = int(placement["excluded_event_count"])
    if placement["status"] == "blocked":
        return {
            "method": "bids_timestamp",
            "status": "blocked",
            "summary": (
                "No selected-label BIDS event rows are approved for XBrainLab "
                "placement."
                if usable == 0
                else "BIDS event rows contain blocking field or mapping issues."
            ),
            "usable_rows": usable,
            "excluded_rows": excluded,
        }
    return {
        "method": "bids_timestamp",
        "status": "ready",
        "summary": (
            f"{usable} selected-label event rows are placeable; "
            f"{excluded} rows will be excluded."
            if excluded
            else f"{usable} selected-label event rows are placeable."
        ),
        "usable_rows": usable,
        "excluded_rows": excluded,
    }


def _run_placement_warnings(run_evidence: dict[str, Any]) -> list[str]:
    placement = run_evidence["placement"]
    eeg_name = Path(str(run_evidence["eeg_file"])).name
    warnings: list[str] = []
    excluded = int(placement["excluded_event_count"])
    if excluded:
        review_rows = [
            row
            for row in placement["excluded_rows"]
            if str(row.get("code") or "") != "value_decision_drop"
        ]
        if review_rows:
            reasons = ", ".join(sorted({str(row["code"]) for row in review_rows}))
            warnings.append(
                "XBrainLab excluded "
                f"{len(review_rows)} BIDS event row(s) from label placement "
                f"for {eeg_name} ({reasons}); the source rows remain in "
                "review evidence."
            )
    unknown = int(placement["unknown_duration_count"])
    if unknown:
        warnings.append(
            f"BIDS event labels for {eeg_name} include {unknown} unknown duration "
            "value(s); XBrainLab uses point placement while preserving n/a provenance."
        )
    return warnings


def _finite_float(value: Any, *, field: str, row: int) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"BIDS event row {row} has non-numeric {field}.") from exc
    if not math.isfinite(result):
        raise ValueError(f"BIDS event row {row} has non-finite {field}.")
    return result


def _recording_metadata(
    path: Path,
    *,
    resource_reader: AdmittedResourceReader | None = None,
) -> dict[str, Any]:
    if resource_reader is not None:
        bounds = resource_reader.recording_bounds_for(path)
        if bounds is None:
            return {
                "sample_count": None,
                "sampling_frequency_hz": None,
                "recording_duration": None,
                "issue": _issue(
                    "recording_metadata_unavailable",
                    None,
                    "recording bounds were not established by resource preflight",
                ),
            }
        duration = Decimal(bounds.sample_count) / Decimal(
            str(bounds.sampling_frequency_hz)
        )
        return {
            "sample_count": bounds.sample_count,
            "sampling_frequency_hz": bounds.sampling_frequency_hz,
            "first_sample": bounds.first_sample,
            "recording_duration": duration,
            "issue": None,
        }

    wrapper: Any | None = None
    try:
        wrapper = load_raw_data(str(path))
        sample_count, sfreq, duration = _validated_recording_metadata(wrapper)
    except Exception as exc:
        return {
            "sample_count": None,
            "sampling_frequency_hz": None,
            "recording_duration": None,
            "issue": _issue(
                "recording_metadata_unavailable",
                None,
                f"recording duration metadata is unavailable: {exc}",
            ),
        }
    else:
        return {
            "sample_count": sample_count,
            "sampling_frequency_hz": sfreq,
            "first_sample": getattr(wrapper.get_mne(), "first_samp", None),
            "recording_duration": duration,
            "issue": None,
        }
    finally:
        if wrapper is not None:
            with contextlib.suppress(Exception):
                raw = wrapper.get_mne()
                close = getattr(raw, "close", None)
                if callable(close):
                    close()


def _bids_recording_timeline_metadata(
    layout_row: dict[str, Any],
    *,
    resource_reader: AdmittedResourceReader | None,
) -> dict[str, Any]:
    """Read reviewed BIDS EEG timing metadata without assuming continuity.

    An absent ``RecordingType`` preserves BIDS' continuous default.  Once a
    sidecar explicitly declares a different recording topology, its event
    onset coordinates cannot safely be placed against one concatenated Raw
    duration, so timestamp placement is rejected before data is loaded.
    """
    raw_paths = layout_row.get("eeg_json_files")
    sidecar_paths = (
        [str(path).strip() for path in raw_paths if str(path).strip()]
        if isinstance(raw_paths, list | tuple)
        else []
    )
    recording_type = "continuous"
    epoch_length: float | None = None

    def result(issue: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "recording_type": recording_type,
            "epoch_length_seconds": epoch_length,
            "source_files": sidecar_paths,
            "issue": issue,
        }

    for raw_path in sidecar_paths:
        path = Path(raw_path)
        try:
            guard = (
                resource_reader.guard([path], purpose="BIDS EEG timing metadata")
                if resource_reader is not None
                else contextlib.nullcontext()
            )
            with guard:
                payload, _content_key = parsed_json_value(
                    path,
                    parser_id="bids-eeg-timeline-metadata",
                    schema_version=1,
                )
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return result(
                _issue(
                    "bids_recording_timeline_metadata_unavailable",
                    None,
                    f"BIDS EEG timing metadata could not be read: {exc}",
                )
            )
        except Exception as exc:
            # Resource admission failures retain their normal controlled error
            # path.  Parsing failures become a review blocker with source
            # context rather than permitting timestamp placement by default.
            if resource_reader is not None:
                raise
            return result(
                _issue(
                    "bids_recording_timeline_metadata_unavailable",
                    None,
                    f"BIDS EEG timing metadata could not be read: {exc}",
                )
            )
        if not isinstance(payload, dict):
            return result(
                _issue(
                    "bids_recording_timeline_metadata_invalid",
                    None,
                    "BIDS EEG timing metadata must contain a JSON object.",
                )
            )
        raw_type = payload.get("RecordingType")
        if raw_type is not None and str(raw_type).strip():
            recording_type = str(raw_type).strip().casefold()
        raw_epoch_length = payload.get("EpochLength")
        if raw_epoch_length is not None:
            try:
                candidate_epoch_length = float(raw_epoch_length)
            except (TypeError, ValueError):
                return result(_invalid_bids_epoch_length_issue())
            if not math.isfinite(candidate_epoch_length) or candidate_epoch_length <= 0:
                return result(_invalid_bids_epoch_length_issue())
            epoch_length = candidate_epoch_length

    if recording_type != "continuous":
        return result(
            _issue(
                "unsupported_bids_recording_type_for_timestamp_placement",
                None,
                "BIDS RecordingType "
                f"{recording_type!r} cannot be placed on XBrainLab's continuous "
                "timestamp timeline.",
            )
        )
    return result()


def _invalid_bids_epoch_length_issue() -> dict[str, Any]:
    return _issue(
        "bids_recording_timeline_metadata_invalid",
        None,
        "BIDS EpochLength must be a finite positive number.",
    )


def _validated_recording_metadata(wrapper: Any) -> tuple[int, float, Decimal]:
    if not wrapper.is_raw():
        raise ValueError("selected BIDS EEG file is not a continuous recording")
    raw = wrapper.get_mne()
    sample_count = int(getattr(raw, "n_times", 0) or 0)
    sfreq = float(wrapper.get_sfreq())
    if sample_count <= 0 or sfreq <= 0:
        raise ValueError("sample count and sampling frequency must be positive")
    return sample_count, sfreq, Decimal(sample_count) / Decimal(str(sfreq))


def _read_events_rows(
    path: Path,
) -> tuple[list[dict[str, str]], dict[str, str], dict[str, Any] | None]:
    try:
        try:
            table = parsed_delimited_table(path, delimiter="\t")
        except ParsedContentTooLargeError:
            # Large tables bypass retention but use the same header and error policy.
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle, delimiter="\t")
                fieldnames = tuple(reader.fieldnames or ())
                rows = [
                    {str(key): str(value or "") for key, value in row.items() if key}
                    for row in reader
                ]
        else:
            fieldnames = table.fieldnames
            rows = table.dict_rows()
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        return (
            [],
            {},
            _issue(
                "events_file_unreadable", None, f"events.tsv could not be read: {exc}"
            ),
        )
    if not fieldnames:
        return (
            [],
            {},
            _issue("events_header_missing", None, "events.tsv has no header"),
        )
    columns = {}
    for name in fieldnames:
        normalized = name.strip().lower()
        if not normalized:
            continue
        if normalized in columns:
            return (
                [],
                {},
                _issue(
                    "ambiguous_event_column",
                    None,
                    f"events.tsv contains multiple columns named {normalized!r}.",
                ),
            )
        columns[normalized] = name
    return rows, columns, None


def _resolve_selected_target(selected: str, targets: list[str]) -> str:
    if not selected:
        return ""
    exact = [target for target in targets if target == selected]
    if len(exact) == 1:
        return exact[0]
    by_name = [target for target in targets if Path(target).name == Path(selected).name]
    return by_name[0] if len(by_name) == 1 else selected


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


def _issue(code: str, row: int | None, message: str) -> dict[str, Any]:
    return {"code": code, "row": row, "message": message}


def _path_key(path: str) -> str:
    if not path:
        return ""
    # Scan and admission already anchor BIDS paths below the canonical dataset
    # root. Keep equivalent lexical spellings comparable without another
    # filesystem walk for every selected/layout/plan lookup.
    return lexical_path_identity(path)
