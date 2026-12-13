#!/usr/bin/env python3
"""Build deterministic Match Labels placement-mode capture fixtures."""

from __future__ import annotations

from typing import Any

from XBrainLab.ui.dialogs.dataset import DataInterpretationPreviewDialog

DATA_ROOT = "/mnt/d/workspace_v2/projects/lab/XBrainLab/tests/data"
SUBJECTS = ("A01", "A02", "A03")
EVENT_CLASSES = {
    "769": ("Left hand", 72),
    "770": ("Right hand", 70),
    "771": ("Feet", 70),
    "772": ("Tongue", 70),
}


def event(
    event_code: str,
    use_as: str,
    event_count: int,
    evidence: str,
    *,
    coverage: str = "3/3 files",
) -> dict[str, Any]:
    return {
        "event_code": event_code,
        "use_as": use_as,
        "event_count": event_count,
        **({"coverage": coverage} if coverage else {}),
        "evidence": evidence,
    }


def external_events(*, coverage: str = "") -> dict[str, Any]:
    return {
        "pattern_status": "Event pattern ready for review",
        "candidate_label_events": [
            event(
                code, "Class label", count, "Repeated count + timing", coverage=coverage
            )
            for code, (_, count) in EVENT_CLASSES.items()
        ],
        "not_used_events": [
            event("768", "Trial timing", 288, "Matches class total", coverage=coverage),
            event("1023", "Artifact", 6, "Artifact text", coverage=coverage),
        ],
    }


def build_dialog(method: str) -> DataInterpretationPreviewDialog:
    preview = preview_payload(method)
    return DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": DATA_ROOT,
            "source_kind": "file",
            "eeg_files": [
                f"{DATA_ROOT}/A01T.gdf",
            ],
            "label_carriers": [
                f"{DATA_ROOT}/label/A01T.mat",
            ],
        },
        preview=preview,
        validation_decision={"decision": "needs_confirmation"},
    )


def preview_payload(method: str) -> dict[str, Any]:
    selected_anchor = {
        "eeg_event": "trial order",
        "time_field": "onset",
        "interval": "onset",
        "event_code": "event_code",
    }[method]
    return {
        "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
        "source_selection": "1 selected file",
        "selected_eeg_files": [
            f"{DATA_ROOT}/A01T.gdf",
        ],
        "label_carrier_preview": [
            {
                "path": f"{DATA_ROOT}/label/A01T.mat",
                "name": "A01T.mat",
                "format": "MAT",
                "target_file": "A01T.gdf",
                "label_candidates": ["classlabel", "trial_type", "value"],
                "anchor_candidates": ["trial order", "onset", "sample", "event_code"],
                "time_field_candidates": ["onset", "sample"],
                "interval_start_candidates": ["onset", "sample"],
                "event_code_candidates": ["event_code", "value"],
                "duration_candidates": ["duration", "end"],
                "selected_label_field": "classlabel",
                "selected_anchor": selected_anchor,
                "selected_duration_field": "duration" if method == "interval" else "",
                "label_row_count": 282,
                "label_value_counts": {"1": 72, "2": 70, "3": 70, "4": 70},
                "time_label_preview": [
                    {"time": "0", "label": "1"},
                    {"time": "2.5", "label": "2"},
                    {"time": "5", "label": "1"},
                ],
                "selected_anchor_stats": {
                    "row_count": 282,
                    "value_counts": {
                        code: count for code, (_, count) in EVENT_CLASSES.items()
                    }
                    if method == "event_code"
                    else {},
                    "numeric_count": 282,
                    "min": 0.0,
                    "max": 719.5,
                },
                "selected_duration_stats": {
                    "row_count": 282,
                    "value_counts": {},
                    "numeric_count": 282,
                    "min": 0.5,
                    "max": 0.5,
                },
                "time_model": "trial_order" if method == "eeg_event" else "seconds",
                "granularity": "trial",
                "placement_method": method,
                "role": "external labels",
                "placement_reviews": placement_reviews(),
                "placement_review": placement_reviews()[method],
            }
        ],
        "internal_event_preview": external_events(),
    }


def placement_reviews() -> dict[str, dict[str, Any]]:
    return {
        "eeg_event": {
            "method": "eeg_event",
            "status": "needs_review",
            "label_field": "classlabel",
            "target_event": "768",
            "label_rows": 282,
            "selected_eeg_events": 288,
            "matched": 282,
            "unlabeled_eeg_events": 6,
            "unmatched_label_rows": 0,
            "excluded_eeg_events": 6,
            "summary": (
                "6 selected EEG events have no label "
                "(282 label rows, 288 selected events)."
            ),
            "next_action": (
                "Uncheck extra target events or choose a label field with more rows."
            ),
        },
        "time_field": {
            "method": "time_field",
            "status": "ready",
            "label_field": "classlabel",
            "time_field": "onset",
            "label_rows": 282,
            "numeric_rows": 282,
            "time_min": 0.0,
            "time_max": 719.5,
            "time_model": "seconds",
            "summary": "onset: 282/282 numeric rows, range 0 to 719.5.",
        },
        "interval": {
            "method": "interval",
            "status": "ready",
            "label_field": "classlabel",
            "time_field": "onset",
            "duration_field": "duration",
            "label_rows": 282,
            "numeric_rows": 282,
            "duration_numeric_rows": 282,
            "summary": "282 interval rows using onset and duration.",
        },
        "event_code": {
            "method": "event_code",
            "status": "ready",
            "label_field": "classlabel",
            "event_code_field": "event_code",
            "label_rows": 282,
            "label_code_count": 4,
            "matched_code_count": 4,
            "matched_codes": list(EVENT_CLASSES),
            "missing_codes": [],
            "code_mappings": [
                {
                    "event_code": code,
                    "label_values": [name],
                    "label_rows": count,
                    "eeg_event_count": count,
                    "status": "ready",
                    "review": "Ready.",
                }
                for code, (name, count) in EVENT_CLASSES.items()
            ],
            "unlabeled_eeg_events": [
                {key: value for key, value in event.items() if key != "evidence"}
                for event in external_events()["not_used_events"]
            ],
            "summary": "All 4 label event codes match EEG events.",
        },
    }
