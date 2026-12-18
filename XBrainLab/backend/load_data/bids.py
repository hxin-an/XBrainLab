"""Per-run BIDS event compatibility and XBrainLab placement policy."""

from __future__ import annotations

import contextlib
import csv
import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from XBrainLab.backend.load_data.raw_data_loader import load_raw_data

from .bids_event_rows import event_issue, review_event_table
from .event_loader import finite_timestamp_number
from .parsed_cache import (
    open_delimited_rows,
    parsed_json_value,
)
from .path_identity import absolute_path_value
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


_Binding = tuple[dict[str, Any], list[str], set[str]]


def _bind_event_tables(
    recordings: list[str], plans: list[dict[str, Any]]
) -> tuple[dict[str, str], dict[str, _Binding]]:
    """Index selected runs and resolve inherited event targets once per table."""
    selected: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for path in recordings:
        key = _path_key(path)
        selected[key] = str(path)
        # Ambiguous basenames require comparison against the original full path.
        name = Path(path).name
        by_name[name] = "" if name in by_name else key
    bindings = {}
    for plan in plans:
        if not str(plan.get("path") or "").strip():
            continue
        targets = [str(target) for target in plan.get("selected_target_files") or []]
        if plan.get("selected_target_file"):
            targets.append(str(plan["selected_target_file"]))
        resolved = {
            by_name.get(Path(target).name) or _path_key(target) for target in targets
        }
        bindings[_path_key(str(plan["path"]))] = plan, targets, resolved
    return selected, bindings


def review_strict_bids_event_runs(
    *,
    bids: dict[str, Any],
    selected_eeg_files: list[str],
    label_carrier_plan: list[dict[str, Any]],
    resource_reader: AdmittedResourceReader | None = None,
) -> StrictBidsEventReview:
    """Bind and validate each selected BIDS EEG run against its events file."""
    plans = [dict(plan) for plan in label_carrier_plan]
    layout = [row for row in bids.get("layout", []) if isinstance(row, dict)]
    if not bids.get("is_bids") or not selected_eeg_files or not layout:
        return StrictBidsEventReview(label_carrier_plan=plans)

    selected, bindings = _bind_event_tables(selected_eeg_files, plans)
    file_mapping: dict[str, str] = {}
    pairing_issues: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []
    runs_by_plan: dict[str, list[dict[str, Any]]] = {}

    for carrier, eeg_path, events_path, layout_row in _paired_runs(
        selected, layout, bids, bindings, file_mapping, pairing_issues
    ):
        plan = bindings[carrier][0]
        guard = (
            resource_reader.guard([eeg_path, events_path], purpose="BIDS run review")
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
        runs_by_plan.setdefault(carrier, []).append(run_evidence)
        runs.append(run_evidence)

    for carrier, carrier_runs in runs_by_plan.items():
        _attach_run_reviews(bindings[carrier][0], carrier_runs)
    blocked_reasons, warnings = _review_messages(runs, pairing_issues)
    status = "needs_review" if warnings else "safe"
    evidence = {
        "policy": "strict_bids_selected_run_events",
        "status": "blocked" if blocked_reasons else status,
        "file_mapping": file_mapping,
        "pairing_issues": pairing_issues,
        "mapping_conflicts": [],
        "mapping_scope": "per_carrier_selected_run",
        "runs": runs,
    }
    return StrictBidsEventReview(
        label_carrier_plan=plans,
        evidence=evidence,
        blocked_reasons=blocked_reasons,
        warnings=warnings,
    )


def _run_layout(
    layout: list[dict[str, Any]], bids: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Explicit per-run sidecar lists, including empty ones, take priority."""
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

    for key, paths in eeg_json_by_recording.items():
        row = layout_by_file.get(key)
        if row is not None and "eeg_json_files" not in row:
            layout_by_file[key] = {**row, "eeg_json_files": paths}
    return layout_by_file


def _paired_runs(
    selected: dict[str, str],
    layout: list[dict[str, Any]],
    bids: dict[str, Any],
    bindings: dict[str, _Binding],
    file_mapping: dict[str, str],
    pairing_issues: list[dict[str, Any]],
) -> Iterator[tuple[str, str, str, dict[str, Any]]]:
    """Record partial matches too. A wrong target still needs a run review."""
    layout_by_file = _run_layout(layout, bids)

    def issue(code: str, eeg: str, message: str, **details: str) -> None:
        pairing_issues.append(
            {"code": code, "affected_eeg_file": eeg, **details, "message": message}
        )

    for key, path in selected.items():
        row = layout_by_file.get(key)
        if row is None:
            issue(
                "selected_run_missing_from_bids_layout",
                path,
                "Selected EEG file is missing from the scanned BIDS run layout.",
            )
            continue
        eeg = str(row.get("file") or path)
        events = str(row.get("events_file") or "").strip()
        if not events:
            issue(
                "selected_run_missing_events_file",
                eeg,
                "Selected BIDS EEG run has no paired events.tsv.",
            )
            continue
        file_mapping[eeg] = events
        carrier = _path_key(events)
        if carrier not in bindings:
            issue(
                "selected_run_events_not_reviewed",
                eeg,
                "The paired BIDS events.tsv is not in the reviewed plan.",
                events_file=events,
            )
            continue
        _, targets, resolved = bindings[carrier]
        if targets and key not in resolved:
            issue(
                "events_file_targets_wrong_run",
                eeg,
                "BIDS events carrier targets the wrong BIDS run.",
                events_file=events,
                selected_target_file=", ".join(targets),
                expected_target_file=eeg,
            )
        yield carrier, eeg, events, row


def _attach_run_reviews(
    plan: dict[str, Any], carrier_runs: list[dict[str, Any]]
) -> None:
    """Keep per-recording evidence and surface any blocker on a shared table."""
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
    plan["placement_review"] = _plan_placement_review(blocked_run or carrier_runs[0])


def _review_messages(
    runs: list[dict[str, Any]], pairing_issues: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    blocked_reasons: list[str] = []
    warnings: list[str] = []
    for run_evidence in runs:
        eeg_path = run_evidence["eeg_file"]
        if run_evidence["issues"]:
            issue_rows = _bounded_issue_rows_summary(run_evidence["issues"])
            subject = (
                "BIDS events field value review"
                if run_evidence["bids_schema"]["issues"]
                else "XBrainLab event placement"
            )
            blocked_reasons.append(
                f"{subject} for {Path(eeg_path).name} is blocked: {issue_rows}"
            )
        else:
            warnings.extend(_run_placement_warnings(run_evidence))

    for issue in pairing_issues:
        eeg_name = Path(str(issue.get("affected_eeg_file") or "")).name
        events_name = Path(str(issue.get("events_file") or "")).name
        details = ": ".join(part for part in (events_name, eeg_name) if part)
        blocked_reasons.append(
            f"{issue['message']}" + (f" Affected run: {details}." if details else "")
        )

    return list(dict.fromkeys(blocked_reasons)), list(dict.fromkeys(warnings))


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


def _run_evidence(eeg_path: str, events_path: str) -> dict[str, Any]:
    return {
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


def _review_recording(
    recording: dict[str, Any],
    plan: dict[str, Any],
    layout_row: dict[str, Any],
    resource_reader: AdmittedResourceReader | None,
    evidence: dict[str, Any],
) -> tuple[bool, list[dict[str, Any]]]:
    compatibility_issues: list[dict[str, Any]] = []
    recording_issue = recording["issue"]
    recording_duration: Decimal | None = recording["recording_duration"]
    if recording_issue is None and recording_duration is not None:
        evidence.update(
            sampling_frequency_hz=recording["sampling_frequency_hz"],
            sample_count=recording["sample_count"],
            recording_duration_seconds=float(recording_duration),
        )
    else:
        compatibility_issues.append(
            recording_issue
            if isinstance(recording_issue, dict)
            else event_issue(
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
                event_issue(
                    contract_review["decision_code"],
                    None,
                    contract_review["summary"],
                )
            )
    timeline = _bids_recording_timeline_metadata(
        layout_row,
        resource_reader=resource_reader,
    )
    timeline_issue = timeline.pop("issue")
    evidence["recording_timeline"] = timeline
    if timestamp_placement and timeline_issue is not None:
        compatibility_issues.append(timeline_issue)
    return timestamp_placement, compatibility_issues


def _review_one_run(
    *,
    eeg_path: str,
    events_path: str,
    plan: dict[str, Any],
    layout_row: dict[str, Any],
    resource_reader: AdmittedResourceReader | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    evidence = _run_evidence(eeg_path, events_path)
    eeg_file = Path(eeg_path)
    events_file = Path(events_path)
    if eeg_file.is_file() and events_file.is_file():
        rows, columns, issue = _read_events_rows(events_file)
    else:
        issue = event_issue(
            "selected_run_file_unavailable",
            None,
            "paired EEG or events.tsv file is unavailable",
        )
        rows, columns = [], {}
    if issue is not None:
        evidence["status"] = "blocked"
        evidence["placement"]["status"] = "blocked"
        evidence["issues"] = [issue]
        return evidence, {}
    evidence["event_count"] = len(rows)
    recording = _recording_metadata(eeg_file, resource_reader=resource_reader)
    timestamp_placement, compatibility_issues = _review_recording(
        recording, plan, layout_row, resource_reader, evidence
    )
    effective_classes = review_event_table(
        rows,
        columns,
        plan=plan,
        recording=recording,
        evidence=evidence,
        timestamp_placement=timestamp_placement,
        compatibility_issues=compatibility_issues,
    )
    return evidence, effective_classes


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

    filtered, excluded_reasons, unknown_duration_rows = _approved_rows(
        labels, row_evidence
    )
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


def _approved_rows(
    labels: list[Any], row_evidence: list[Any]
) -> tuple[list[dict[str, Any]], dict[str, int], list[int]]:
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
        onset = finite_timestamp_number(
            row.get("onset"), field="onset", row=index, source="BIDS event"
        )
        duration = finite_timestamp_number(
            row.get("duration"), field="duration", row=index, source="BIDS event"
        )
        if onset < 0 or duration < 0:
            raise ValueError(
                f"BIDS event row {index} failed reviewed placement bounds."
            )
        row["onset"] = onset
        row["duration"] = duration
        filtered.append(row)

    return filtered, excluded_reasons, unknown_duration_rows


def _plan_placement_review(run_evidence: dict[str, Any]) -> dict[str, Any]:
    placement = run_evidence["placement"]
    usable = int(placement["usable_event_count"])
    excluded = int(placement["excluded_event_count"])
    blocked = placement["status"] == "blocked"
    if blocked:
        summary = (
            "No selected-label BIDS event rows are approved for XBrainLab placement."
            if usable == 0
            else "BIDS event rows contain blocking field or mapping issues."
        )
    elif excluded:
        summary = (
            f"{usable} selected-label event rows are placeable; "
            f"{excluded} rows will be excluded."
        )
    else:
        summary = f"{usable} selected-label event rows are placeable."
    return {
        "method": "bids_timestamp",
        "status": "blocked" if blocked else "ready",
        "summary": summary,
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
                "issue": event_issue(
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
            "issue": event_issue(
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


def _read_timeline_sidecar(
    path: Path, resource_reader: AdmittedResourceReader | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        guard = (
            resource_reader.guard([path], purpose="BIDS EEG timing metadata")
            if resource_reader is not None
            else contextlib.nullcontext()
        )
        with guard:
            payload, _ = parsed_json_value(
                path,
                parser_id="bids-eeg-timeline-metadata",
                schema_version=1,
            )
    except Exception as exc:
        # Keep admission failures on the existing controlled error path.
        if resource_reader is not None and not isinstance(exc, (OSError, ValueError)):
            raise
        return {}, event_issue(
            "bids_recording_timeline_metadata_unavailable",
            None,
            f"BIDS EEG timing metadata could not be read: {exc}",
        )
    if not isinstance(payload, dict):
        return {}, event_issue(
            "bids_recording_timeline_metadata_invalid",
            None,
            "BIDS EEG timing metadata must contain a JSON object.",
        )
    return payload, None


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
    raw_paths = layout_row.get("eeg_json_files", [])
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
        payload, issue = _read_timeline_sidecar(Path(raw_path), resource_reader)
        if issue is not None:
            return result(issue)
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
            event_issue(
                "unsupported_bids_recording_type_for_timestamp_placement",
                None,
                "BIDS RecordingType "
                f"{recording_type!r} cannot be placed on XBrainLab's continuous "
                "timestamp timeline.",
            )
        )
    return result()


def _invalid_bids_epoch_length_issue() -> dict[str, Any]:
    return event_issue(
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
        with open_delimited_rows(path) as (fieldnames, records):
            rows = list(records)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        return (
            [],
            {},
            event_issue(
                "events_file_unreadable", None, f"events.tsv could not be read: {exc}"
            ),
        )
    if not fieldnames:
        return (
            [],
            {},
            event_issue("events_header_missing", None, "events.tsv has no header"),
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
                event_issue(
                    "ambiguous_event_column",
                    None,
                    f"events.tsv contains multiple columns named {normalized!r}.",
                ),
            )
        columns[normalized] = name
    return rows, columns, None


def _path_key(path: str) -> str:
    if not path:
        return ""
    # Scan and admission already anchor BIDS paths below the canonical dataset
    # root. Keep equivalent lexical spellings comparable without another
    # filesystem walk for every selected/layout/plan lookup.
    return absolute_path_value(path)
