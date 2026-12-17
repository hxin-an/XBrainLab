"""Deterministic data for the Data Import wizard capture families."""

from __future__ import annotations

from typing import Any

from XBrainLab.ui.dialogs.dataset import DataInterpretationPreviewDialog
from XBrainLab.ui.dialogs.dataset.converted_label_table_dialog import (
    ConvertedLabelTableDialog,
)
from XBrainLab.ui.styles.import_wizard import IMPORT_WIZARD_STYLE

# A synthetic, intentionally deep path exercises long labels on both platforms.
DATA_ROOT = "/datasets/examples/motor-imagery/XBrainLab/tests/data"
EXTERNAL_LABELS = "/datasets/examples/motor-imagery/XBrainLab/external-labels"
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


def _wizard(
    carriers: list[dict[str, Any]],
    *,
    subjects: tuple[str, ...] = SUBJECTS,
    metadata_rows: list[dict[str, Any]] | None = None,
    preview: dict[str, Any] | None = None,
    decision: dict[str, Any] | None = None,
) -> DataInterpretationPreviewDialog:
    """Build the scan and visible counts from the same selected files."""
    paths = [row["path"] for row in carriers]
    summary = f"Found {len(subjects)} EEG file(s)"
    if paths:
        summary += f" and {len(paths)} label/event carrier(s)"
    if metadata_rows is None:
        metadata_rows = _metadata_rows(subjects)
    return DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": DATA_ROOT,
            "source_kind": "file",
            "eeg_files": [f"{DATA_ROOT}/{subject}T.gdf" for subject in subjects],
            "label_carriers": paths,
            "label_carrier_sources": {
                row["path"]: "/external-labels"
                if row.get("source_kind") == "user_added"
                else "auto"
                for row in carriers
            },
            "bids": {"is_bids": False, "events_files": []},
        },
        preview={
            "summary": summary + ".",
            "source_selection": "1 selected file"
            if len(subjects) == 1
            else f"{len(subjects)} selected file(s)",
            "metadata_preview": metadata_rows,
            **({"label_carrier_preview": carriers} if carriers else {}),
            **(preview or {}),
        },
        validation_decision=decision or {"decision": "needs_confirmation"},
    )


def _mat_carrier(subject: str) -> dict[str, Any]:
    return {
        "path": f"{DATA_ROOT}/label/{subject}T.mat",
        "name": f"{subject}T.mat",
        "format": "MAT",
        "selected_label_field": "classlabel",
        "selected_anchor": "trial order",
        "time_model": "trial_order",
        "granularity": "trial",
        "placement_method": "eeg_event",
    }


def _label_carrier(subject: str) -> dict[str, Any]:
    return {
        **_mat_carrier(subject),
        "target_file": f"{subject}T.gdf",
        "label_candidates": ["classlabel"],
        "anchor_candidates": ["trial order"],
        "event_code_candidates": ["event_code"],
        "label_row_count": 282,
        "label_value_counts": {
            str(index): count
            for index, (_, count) in enumerate(EVENT_CLASSES.values(), 1)
        },
        "role": "external labels",
    }


def _trial_carrier(subject: str) -> dict[str, Any]:
    return {
        **_label_carrier(subject),
        "selected_target_event_codes": list(EVENT_CLASSES),
        "placement_review": {
            "method": "eeg_event",
            "status": "ready",
            "label_field": "classlabel",
            "label_rows": 282,
            "selected_eeg_events": 282,
            "matched": 282,
            "summary": "282 label rows match 282 selected EEG events.",
        },
    }


def _metadata_rows(subjects: tuple[str, ...] = SUBJECTS) -> list[dict[str, Any]]:
    return [
        {
            "file": f"{subject}T.gdf",
            "subject": {"value": subject, "decision": "safe"},
            "session": {"value": "T", "decision": "needs_confirmation"},
            "task": {"value": "motor-imagery", "decision": "safe"},
            "run": {"value": "01", "decision": "safe"},
        }
        for subject in subjects
    ]


def converted_label_table_dialog() -> ConvertedLabelTableDialog:
    dialog = ConvertedLabelTableDialog()
    dialog.setStyleSheet(IMPORT_WIZARD_STYLE)
    return dialog


def main_dialog() -> DataInterpretationPreviewDialog:
    return _wizard(
        [_trial_carrier(subject) for subject in SUBJECTS],
        preview={
            "confirmation_items": [
                "Confirm session metadata for A01T.gdf.",
                "Confirm label placement for A01T.mat: 6 selected EEG events have no label.",
            ],
        },
    )


def many_labels_dialog() -> DataInterpretationPreviewDialog:
    return _wizard(
        [
            {
                **_mat_carrier(f"A{index:02d}"),
                "source_kind": "auto_discovered" if index <= 6 else "user_added",
                "source_location": "" if index <= 6 else EXTERNAL_LABELS,
            }
            for index in range(1, 13)
        ]
    )


def internal_events_dialog() -> DataInterpretationPreviewDialog:
    return _wizard(
        [],
        preview={
            "internal_event_preview": {
                "pattern_status": "Shared event pattern detected",
                "candidate_label_events": [
                    event("769", "Class label", 216, "Repeats once per trial"),
                    event("770", "Class label", 216, "Repeats once per trial"),
                    event("771", "Class label", 216, "Repeats once per trial"),
                    event(
                        "772",
                        "Class label",
                        144,
                        "Missing in A03T.gdf",
                        coverage="2/3 files",
                    ),
                ],
                "not_used_events": [
                    event("768", "Trial timing", 864, "Trial start marker"),
                    event("1023", "Exclude bad trials", 18, "Rejected trial marker"),
                    event("32766", "Ignore", 3, "System / boundary marker"),
                ],
            },
        },
    )


def loaded_label_files_dialog() -> DataInterpretationPreviewDialog:
    return _wizard(
        [_trial_carrier("A01")],
        subjects=("A01",),
        preview={"internal_event_preview": external_events(coverage="1/1 files")},
    )


def bids_events_dialog() -> DataInterpretationPreviewDialog:
    names = {name.lower().replace(" ", "_"): name for name, _ in EVENT_CLASSES.values()}
    root = f"{DATA_ROOT}/bids"
    stem = "sub-01_task-mi_run-01"
    eeg_path = f"{root}/sub-01/eeg/{stem}_raw.fif"
    events_name = f"{stem}_events.tsv"
    events_path = f"{root}/sub-01/eeg/{events_name}"
    return DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": root,
            "source_kind": "bids",
            "eeg_files": [eeg_path],
            "label_carriers": [events_path],
            "bids": {
                "is_bids": True,
                "subjects": ["01"],
                "sessions": [],
                "tasks": ["mi"],
                "runs": ["01"],
                "events_files": [events_path],
                "has_participants_tsv": False,
            },
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "source_selection": "BIDS folder",
            "metadata_preview": [
                {
                    "file": eeg_path,
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": None, "decision": "needs_confirmation"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "01", "decision": "safe"},
                }
            ],
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": events_name,
                    "format": "BIDS events",
                    "bids_event_columns": ["onset", "duration", "trial_type"],
                    "label_candidates": ["trial_type"],
                    "anchor_candidates": ["onset"],
                    "time_field_candidates": ["onset"],
                    "duration_candidates": ["duration"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "trial",
                    "label_value_counts": dict.fromkeys(names, 72),
                    "value_decisions": {
                        value: {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": name,
                            "decision": "unresolved",
                            "decision_source": "unresolved",
                            "provenance": "observed:BIDS events:trial_type",
                            "count": 72,
                        }
                        for value, name in names.items()
                    },
                    "placement_review": {
                        "method": "interval",
                        "status": "ready",
                        "label_field": "trial_type",
                        "time_field": "onset",
                        "duration_field": "duration",
                        "label_rows": 288,
                        "numeric_rows": 288,
                        "duration_numeric_rows": 288,
                        "summary": (
                            "288 labels have onset and duration fields from events.tsv."
                        ),
                    },
                    "warnings": [
                        "events.json sidecar is missing; class names need review."
                    ],
                },
            ],
        },
        validation_decision={
            "decision": "needs_confirmation",
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm BIDS class names.",
                    "impact": (
                        "events.json was not found, so class descriptions come "
                        "from raw trial_type values."
                    ),
                    "next_action": "Confirm class names in Match Labels.",
                    "severity": "needs_confirmation",
                }
            ],
        },
    )


def conversion_fallback_dialog() -> DataInterpretationPreviewDialog:
    return _wizard(
        [
            {
                "path": f"{DATA_ROOT}/custom_labels.mat",
                "name": "custom_labels.mat",
                "format": "MAT",
                "label_candidates": [],
                "anchor_candidates": [],
                "selected_label_field": "",
                "selected_anchor": "",
                "time_model": "",
                "granularity": "",
                "placement_method": "eeg_event",
                "role": "external labels",
            }
        ],
        subjects=("A01",),
        decision={"decision": "blocked"},
    )


def review_import_dialog() -> DataInterpretationPreviewDialog:
    metadata_rows = _metadata_rows()
    for row in metadata_rows:
        row["task"] = {"value": "", "decision": "needs_confirmation"}
    return _wizard(
        [_trial_carrier(subject) for subject in SUBJECTS],
        metadata_rows=metadata_rows,
        preview={
            "resource_preflight": {
                "risk_level": "safe",
                "requires_confirmation": False,
                "issues": [],
                "warnings": [],
                "unknowns": [],
                "message": "Resource check: Safe",
                "required_memory_bytes": 2 * 1024**3,
                "available_memory_bytes": 24 * 1024**3,
            },
        },
        decision={
            "decision": "safe",
            "action_items": [
                {
                    "target_step": "Review and Import",
                    "issue": "Optional session values were inferred",
                    "impact": (
                        "Session T was inferred from the selected file names for "
                        "A01T.gdf, A02T.gdf, and A03T.gdf."
                    ),
                    "next_action": (
                        "No action is required unless the import summary is unexpected."
                    ),
                    "severity": "warning",
                },
            ],
        },
    )


def placement_dialog(method: str) -> DataInterpretationPreviewDialog:
    selected_anchor = {
        "eeg_event": "trial order",
        "time_field": "onset",
        "interval": "onset",
        "event_code": "event_code",
    }[method]
    reviews = placement_reviews()
    carrier = {
        **_label_carrier("A01"),
        "label_candidates": ["classlabel", "trial_type", "value"],
        "anchor_candidates": ["trial order", "onset", "sample", "event_code"],
        "time_field_candidates": ["onset", "sample"],
        "interval_start_candidates": ["onset", "sample"],
        "event_code_candidates": ["event_code", "value"],
        "duration_candidates": ["duration", "end"],
        "selected_anchor": selected_anchor,
        "selected_duration_field": "duration" if method == "interval" else "",
        "time_label_preview": [
            {"time": "0", "label": "1"},
            {"time": "2.5", "label": "2"},
            {"time": "5", "label": "1"},
        ],
        "selected_anchor_stats": {
            "row_count": 282,
            "value_counts": {code: count for code, (_, count) in EVENT_CLASSES.items()}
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
        "placement_method": method,
        "placement_reviews": reviews,
        "placement_review": reviews[method],
    }
    return DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": DATA_ROOT,
            "source_kind": "file",
            "eeg_files": [f"{DATA_ROOT}/A01T.gdf"],
            "label_carriers": [carrier["path"]],
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "source_selection": "1 selected file",
            "selected_eeg_files": [f"{DATA_ROOT}/A01T.gdf"],
            "label_carrier_preview": [carrier],
            "internal_event_preview": external_events(),
        },
        validation_decision={"decision": "needs_confirmation"},
    )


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
