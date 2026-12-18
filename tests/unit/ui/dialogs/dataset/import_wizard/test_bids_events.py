"""BIDS fields, per-run decisions and event coverage in Match Labels."""

from pathlib import Path

import pytest
from PyQt6.QtWidgets import (
    QLabel,
    QLineEdit,
    QPushButton,
)

from .controls import (
    _bids_events,
    _bids_scan,
    _interval_preview,
    _label_text,
    _make_dialog,
    _metadata,
    _metadata_row,
    _show_step,
    _show_wizard,
    _single_issue,
    _single_run_bids_scan,
    _source_scan,
    _validation_decision,
    _visible_step_text,
)


def _unresolved_value(name):
    return {
        "role": "unknown",
        "keep_event": None,
        "use_as_class": None,
        "suggested_name": name,
        "decision": "unresolved",
        "count": 3,
    }


def _bids_value_dialog(qtbot, events_path, values, *, task=None, **options):
    recording = "/tmp/source/sub-01_task-mi_eeg.vhdr"
    preview = {}
    if task is not None:
        preview["metadata_preview"] = [
            _metadata(
                Path(recording).name,
                subject=("01", "resolved"),
                session=("", "optional"),
                task=task,
                run=("", "optional"),
            )
        ]
    preview["label_carrier_preview"] = [
        _bids_events(
            events_path,
            selected_target_file=recording,
            selected_duration_field="duration",
            placement_method="interval",
            granularity="event",
            role="external labels",
            value_decisions=values,
        )
    ]
    return _make_dialog(
        qtbot,
        scan_result=_bids_scan([recording], [events_path]),
        preview=preview,
        validation_decision=_single_issue(
            "blocked", "Match Labels", "Event values are unresolved."
        ),
        **options,
    )


def test_same_named_recordings_and_labels_restore_only_their_own_edits(qtbot):
    eeg = ["/data/one/test_raw.fif", "/data/two/test_raw.fif"]
    labels = ["/data/one/events.tsv", "/data/two/events.tsv"]
    source_row = {
        "role": "stimulus",
        "keep_event": True,
        "use_as_class": True,
        "class_name": "left",
        "decision": "resolved",
        "count": 2,
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(eeg, labels, source="/data"),
        preview={
            "selected_eeg_files": eeg,
            "metadata_preview": [{"file": path} for path in eeg],
            "label_carrier_preview": [
                {"path": path, "value_decisions": {"left": source_row}}
                for path in labels
            ],
        },
        choices={
            "metadata_overrides": {eeg[0]: {"subject": "first"}},
            "label_carrier_choices": {
                labels[0]: {
                    "value_decisions": {
                        "left": {"class_name": "reviewed", "count": 900}
                    }
                }
            },
        },
        decision="safe",
    )
    rows = [_metadata_row(dialog, index) for index in range(2)]
    assert [row.text(0) for row in rows] == ["test_raw.fif"] * 2
    assert [row.text(1) for row in rows] == ["first", ""]
    dialog.file_tree.apply_parsed_values({eeg[1]: ("second", "-", "-", "-")})
    assert dialog.get_result()["choices"]["metadata_overrides"] == {
        eeg[0]: {"subject": "first"},
        eeg[1]: {"subject": "second"},
    }
    editor = dialog.match.event_value_editor
    assert editor is not None
    decisions = editor.changed_decisions_by_carrier()
    assert set(decisions) == {labels[0]}
    assert decisions[labels[0]]["left"]["class_name"] == "reviewed"
    counts = editor.findChildren(QLabel, "DataImportValueDecisionCoverage")
    assert counts
    assert all("2 occurrences" in label.toolTip() for label in counts)


def test_match_labels_step_keeps_bids_decisions_without_duplicate_event_card(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_bids_scan(
            ["/tmp/source/sub-01_task-mi_run-01_raw.fif"],
            [events_path],
            subjects=["01"],
            sessions=[],
            tasks=["mi"],
            runs=["01"],
        ),
        preview={
            "class_map": {"left": "Left hand", "right": "Right hand"},
            "class_map_source": "label_carriers",
            "label_carrier_preview": [
                _bids_events(
                    events_path,
                    bids_event_columns=["onset", "duration", "trial_type"],
                    label_candidates=["trial_type"],
                    anchor_candidates=["onset"],
                    time_field_candidates=["onset"],
                    duration_candidates=["duration"],
                    label_field_recommendation={
                        "field": "trial_type",
                        "source": "bids_multi_run_evidence",
                        "reason_code": "trial_type_has_task_labels",
                        "facts": {"selected_run_count": 1},
                        "reason": "trial_type uses a generic event-role taxonomy and the semantic-refinement evaluator kept untouched runs.",
                    },
                    selected_duration_field="duration",
                    label_value_counts={"left": 3, "right": 3},
                    value_decisions={
                        "left": _unresolved_value("Left hand"),
                        "right": _unresolved_value("Right hand"),
                    },
                    placement_method="time_field",
                    events_json_sidecar_present=True,
                    warnings=[
                        "sub-01_task-mi_run-01_events.tsv events.json sidecar is missing; class names and event semantics need confirmation."
                    ],
                ),
            ],
        },
        decision="needs_confirmation",
    )
    _show_wizard(qtbot, dialog, 1040, 820)

    _show_step(dialog, "Match Labels", qtbot)
    text = _visible_step_text(dialog, "Match Labels")

    assert not hasattr(dialog, "bids_event_review_card")
    assert "events.tsv columns" not in text
    assert "EEG/event pairing" not in text
    assert "Timing fields" not in text
    assert "Read labels from" in text
    assert dialog.match.placement.rule_label_field_combo.currentText() == "Trial type"
    assert (
        "Trial type contains the task labels."
        in dialog.match.placement.rule_label_field_combo.toolTip()
    )
    assert dialog.match.placement.label_values_status_label.isHidden()
    assert "generic event-role taxonomy" not in text
    assert "semantic-refinement" not in text
    assert "untouched runs" not in text
    assert "Event value decisions" in text
    assert dialog.match.event_value_editor is not None
    assert any(
        editor.text() == "Left hand"
        for editor in dialog.match.event_value_editor.findChildren(QLineEdit)
    )
    assert "3 · 1/1" in text
    assert "events.json sidecar is missing" not in text
    assert "Choose which values are training classes" not in text
    assert "BIDS label values" in text
    assert "File pairing" not in text
    assert "Place labels by" not in text
    assert dialog.match.label_values_card.isVisibleTo(dialog)
    assert not dialog.match.pairing_card.isVisibleTo(dialog)
    assert not dialog.match.placement.placement_card.isVisibleTo(dialog)


def test_bids_value_recommendation_uses_short_product_copy(qtbot):
    events = "/tmp/source/sub-01_events.tsv"
    recommendation = {
        "field": "value",
        "source": "bids_multi_run_evidence",
        "reason_code": "value_has_described_classes",
        "facts": {"selected_run_count": 3},
        "reason": "generic event-role taxonomy; semantic-refinement across untouched runs",
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=_single_run_bids_scan(events),
        preview={
            "label_carrier_preview": [
                _bids_events(
                    events,
                    selected_label_field="value",
                    label_field_recommendation=recommendation,
                )
            ]
        },
    )
    text = dialog.match.placement.rule_label_field_combo.toolTip()
    assert text == "Recommended from class descriptions across 3 selected runs."
    assert "taxonomy" not in text
    assert "refinement" not in text
    assert "untouched" not in text


def test_bids_mixed_explicit_label_fields_require_common_field_review(qtbot):
    carriers = []
    eeg_files = []
    events_files = []
    for run, field in ((1, "trial_type"), (2, "value")):
        eeg = f"/tmp/source/sub-01_task-P300_run-{run}_eeg.set"
        events = f"/tmp/source/sub-01_task-P300_run-{run}_events.tsv"
        eeg_files.append(eeg)
        events_files.append(events)
        carriers.append(
            {
                "path": events,
                "name": Path(events).name,
                "format": "BIDS events",
                "selected_target_file": eeg,
                "label_candidates": ["trial_type", "value"],
                "selected_label_field": field,
                "selected_anchor": "onset",
                "selected_duration_field": "duration",
                "label_field_recommendation": {
                    "field": field,
                    "source": "explicit_selection",
                    "reason": "Kept the explicit user or recipe selection.",
                },
                "value_decisions": {},
            }
        )

    dialog = _make_dialog(
        qtbot,
        scan_result=_bids_scan(eeg_files, events_files),
        preview={"label_carrier_preview": carriers},
        decision="needs_confirmation",
    )

    _show_step(dialog, "Match Labels", qtbot, show=True)
    assert dialog.match.placement.rule_label_field_combo.isVisible()
    assert not dialog.next_button.isEnabled()

    assert dialog.match.placement.rule_label_field_combo.currentData() == ""
    assert "Choose the field that contains the label values" in (
        dialog.match.placement.label_values_status_label.text()
    )

    combo = dialog.match.placement.rule_label_field_combo
    combo.setCurrentIndex(combo.findData("trial_type"))
    assert dialog.next_button.isEnabled()
    assert dialog.next_button.text() == "Refresh label preview"
    dialog.next_button.click()
    assert (
        dialog.get_result()["choices"]["label_carrier_choices"][events_files[1]][
            "label_field"
        ]
        == "trial_type"
    )


def test_bids_present_sidecar_without_selected_field_levels_requests_class_review(
    qtbot,
):
    events = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_bids_scan(["/tmp/source/sub-01_task-mi_eeg.vhdr"], [events]),
        preview={
            "label_carrier_preview": [
                {
                    "path": events,
                    "name": Path(events).name,
                    "format": "BIDS events",
                    "selected_target_file": "/tmp/source/sub-01_task-mi_eeg.vhdr",
                    "label_candidates": ["trial_type"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "events_json_sidecar_present": True,
                    "selected_label_field_levels_available": False,
                    "value_decisions": {
                        "left": {
                            "decision": "unresolved",
                            "suggested_name": "left",
                        },
                        "right": {
                            "decision": "unresolved",
                            "suggested_name": "right",
                        },
                    },
                }
            ]
        },
        decision="needs_confirmation",
    )

    _show_step(dialog, "Match Labels")

    assert (
        "Choose which values are training classes"
        in dialog.match.placement.label_values_status_label.text()
    )


def test_bids_value_decisions_are_returned_to_backend_choices(qtbot, monkeypatch):
    events_path = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _bids_value_dialog(
        qtbot,
        events_path,
        {
            "left": _unresolved_value("Left hand"),
            "button_press": _unresolved_value("Button press"),
        },
        task=("mi", "resolved"),
    )
    _show_wizard(qtbot, dialog, 752, 752)

    assert dialog.match.placement.rule_use_as_combo.currentData() == "external labels"
    for step_title in ("Review Metadata", "Match Labels", "Review and Import"):
        _show_step(dialog, step_title, qtbot)
        assert not dialog.match.placement.rule_use_as_combo.isVisibleTo(dialog)

    assert dialog.match.event_value_editor is not None
    _show_step(dialog, "Match Labels", qtbot)
    with monkeypatch.context() as hidden:
        hidden.setattr(
            dialog.review,
            "refresh",
            lambda *_, **_kwargs: pytest.fail(
                "Rebuilt a hidden review while editing labels"
            ),
        )
        dialog.match.event_value_editor.set_value_decision(
            "left",
            role="stimulus",
            use="class",
            class_name="Left hand",
        )
        dialog.match.event_value_editor.set_value_decision(
            "button_press",
            role="response",
            use="ignore",
        )

    assert dialog.apply_button.isEnabled()

    result = dialog.get_result()
    choices = result["choices"]["label_carrier_choices"][events_path]
    assert choices["role"] == "external labels"
    assert choices["value_decisions"]["left"]["use_as_class"] is True
    assert choices["value_decisions"]["button_press"] == {
        "role": "response",
        "keep_event": True,
        "use_as_class": False,
        "suggested_name": "Button press",
        "decision_source": "user_choice",
        "provenance": "ui_event_value_editor",
    }
    assert result["confirmed"] is True

    _show_step(dialog, "Review and Import", qtbot)
    review_rows = {row["item"]: row for row in dialog.review.status_rows()}
    assert review_rows["Label placement"]["status"] == "Ready"
    assert review_rows["Label placement"]["action"] == ""
    assert "2 event values reviewed" in review_rows["Label placement"]["summary"]
    assert "Needs review" not in _visible_step_text(dialog, "Review and Import")
    assert dialog.apply_button.isEnabled() is True


def test_bids_staged_value_decisions_keep_baseline_evidence_and_recheck(qtbot):
    """A reopened BIDS review retains facts but returns its saved semantics."""
    events_path = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _bids_value_dialog(
        qtbot,
        events_path,
        {
            "left": {
                "role": "stimulus",
                "keep_event": True,
                "use_as_class": True,
                "class_name": "Suggested left",
                "suggested_name": "Left hand",
                "decision": "resolved",
                "decision_source": "dataset_evidence",
                "count": 7,
                "provenance": "BIDS trial_type",
            }
        },
        choices={
            "label_carrier_choices": {
                events_path: {
                    "value_decisions": {
                        "left": {
                            "role": "stimulus",
                            "keep_event": True,
                            "use_as_class": True,
                            "class_name": "Left hand",
                            "decision_source": "user_choice",
                            "provenance": "ui_event_value_editor",
                        }
                    }
                }
            }
        },
    )

    assert dialog.match.event_value_editor is not None
    coverage = dialog.match.event_value_editor.findChild(
        QLabel, "DataImportValueDecisionCoverage"
    )
    assert "7 occurrences" in coverage.toolTip()
    evidence = dialog.match.event_value_editor.findChild(
        QLabel,
        "DataImportValueDecisionEvidence",
    )
    assert evidence is not None
    assert evidence.text() == "BIDS trial_type"
    assert dialog.match.event_value_editor.is_complete() is True
    assert dialog.match.values_ready_for_recheck() is True
    assert dialog.get_result()["choices"].get("label_carrier_choices", {})[events_path][
        "value_decisions"
    ]["left"] == {
        "role": "stimulus",
        "keep_event": True,
        "use_as_class": True,
        "class_name": "Left hand",
        "suggested_name": "Left hand",
        "decision_source": "user_choice",
        "provenance": "ui_event_value_editor",
    }


def test_completed_event_values_can_recheck_with_only_optional_metadata_missing(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _bids_value_dialog(
        qtbot,
        events_path,
        {"left": _unresolved_value("Left hand")},
        task=("", "blocked"),
    )

    _show_step(dialog, "Match Labels")
    before = dialog.review.review_grid.cells["Label placement"].summary
    assert not dialog.apply_button.isEnabled()
    assert dialog.match.event_value_editor is not None
    dialog.match.event_value_editor.set_value_decision(
        "left",
        role="stimulus",
        use="class",
        class_name="Left hand",
    )

    assert dialog.match.values_ready_for_recheck() is True
    assert dialog.get_result()["confirmed"] is True
    assert dialog.review.review_grid.cells["Label placement"].summary is before
    assert dialog.apply_button.isEnabled()
    _show_step(dialog, "Review and Import")
    assert (
        "reviewed" in dialog.review.review_grid.cells["Label placement"].summary.text()
    )
    assert not dialog.review.confirmation_label.text()
    assert dialog.apply_button.isEnabled() is True
    assert dialog.get_result()["confirmed"] is True


def test_regular_folder_events_tsv_uses_general_label_flow(qtbot):
    events_path = "/tmp/source/events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "folder",
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": [events_path],
            "bids": {
                "is_bids": False,
                "looks_like_bids": False,
                "events_files": [events_path],
            },
        },
        preview=_interval_preview(events_path),
        validation_decision=_validation_decision("safe"),
    )
    _show_wizard(qtbot, dialog, 1040, 820)

    _show_step(dialog, "Choose EEG Data")
    choose_text = _visible_step_text(dialog, "Choose EEG Data")
    assert "BIDS folder import" not in choose_text

    _show_step(dialog, "Load Labels")
    load_text = _visible_step_text(dialog, "Load Labels")
    assert "Label files" in load_text
    assert "BIDS events.tsv" not in load_text
    assert dialog.labels.add_label_file_btn.isVisibleTo(dialog)
    assert dialog.labels.add_label_folder_btn.isVisibleTo(dialog)
    assert dialog.labels.skip_labels_btn.isVisibleTo(dialog)

    _show_step(dialog, "Match Labels", qtbot)
    assert not hasattr(dialog, "bids_event_review_card")
    assert dialog.match.pairing_card.isVisibleTo(dialog)
    assert dialog.match.placement.placement_card.isVisibleTo(dialog)
    assert dialog.match.label_source_mode_combo.currentText() == "Loaded label files"


def test_bids_preset_uses_compact_actionable_first_layer(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_single_run_bids_scan(events_path, has_participants_tsv=False),
        preview={
            "source_selection": "BIDS folder",
            "metadata_preview": [
                _metadata(
                    "sub-01_task-mi_run-01_raw.fif",
                    subject="01",
                    task="mi",
                    run="01",
                )
            ],
            "label_carrier_preview": [
                _bids_events(
                    events_path,
                    selected_target_file="/tmp/source/sub-01_task-mi_run-01_raw.fif",
                    bids_event_columns=["onset", "duration", "trial_type"],
                    label_candidates=["trial_type", "value"],
                    anchor_candidates=["onset"],
                    duration_candidates=["duration"],
                    selected_duration_field="duration",
                    placement_method="interval",
                    events_json_sidecar_present=False,
                    value_decisions={
                        "left": {"decision": "unresolved", "suggested_name": "left"}
                    },
                    warnings=["events.json sidecar is missing."],
                ),
            ],
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm BIDS class names.",
                    "impact": "events.json was not found.",
                    "next_action": "Confirm class names in Match Labels.",
                }
            ],
        },
        decision="needs_confirmation",
    )
    _show_wizard(qtbot, dialog, 1040, 820)

    _show_step(dialog, "Choose EEG Data")
    choose_text = _visible_step_text(dialog, "Choose EEG Data")
    assert "BIDS folder import" in choose_text
    assert "1 subject" in choose_text
    assert "1 task" in choose_text
    assert "1 events.tsv file" in choose_text
    assert "Not a full BIDS validator" not in choose_text
    assert "Boundary" not in choose_text

    _show_step(dialog, "Load Labels")
    load_text = _visible_step_text(dialog, "Load Labels")
    assert "BIDS events.tsv" in load_text
    assert dialog.labels.label_detection_label.isHidden()
    assert "Paired with sub-01_task-mi_run-01_raw.fif" in load_text
    assert "Detected nearby" not in load_text
    assert "events.json" not in load_text
    assert dialog.labels.skip_labels_btn.isVisibleTo(dialog)
    assert not dialog.labels.add_label_file_btn.isVisibleTo(dialog)
    assert not dialog.labels.add_label_folder_btn.isVisibleTo(dialog)

    _show_step(dialog, "Review Metadata")
    metadata_text = _visible_step_text(dialog, "Review Metadata")
    assert "Review subject, session, task, and run." not in metadata_text
    assert "BIDS metadata" not in metadata_text
    assert "participants.tsv" not in metadata_text
    assert "Metadata" in metadata_text
    assert dialog.smart_parse_btn.text() == "Adjust parsing"

    _show_step(dialog, "Match Labels")
    match_text = _visible_step_text(dialog, "Match Labels")
    assert not hasattr(dialog, "bids_event_review_card")
    assert "events.tsv columns" not in match_text
    assert "Choose which values are training classes" in match_text

    _show_step(dialog, "Review and Import", qtbot)
    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Optional field missing: session" in review_text
    assert "BIDS events.tsv" in review_text
    assert "event value" in review_text
    placement = dialog.review.review_grid.cells["Label placement"].summary.text()
    assert placement.count("events.json sidecar is missing.") == 1
    assert "Recipe" in review_text
    action_text = _label_text(dialog.review.review_actions_panel)
    assert "Import review" in review_text
    assert "Review before import" not in review_text
    assert "Needs your decision" not in action_text
    assert "Confirm class names in Match Labels." not in action_text
    assert not any(
        button.text() == "Fix Match Labels"
        for button in dialog.review.review_actions_panel.findChildren(QPushButton)
    )


def test_shared_bids_events_display_both_reviewed_recordings(qtbot):
    from tests.integration.ui.data_import_wizard_harness import capture_teacher_ui

    eeg_files = [
        f"/tmp/source/sub-01_task-mi_run-{run}_eeg.vhdr" for run in ("01", "02")
    ]
    events = "/tmp/source/task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_bids_scan(eeg_files, [events]),
        preview={
            "selected_eeg_files": eeg_files,
            "metadata_preview": [
                {
                    "file": Path(eeg).name,
                    "subject": {"value": "01", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": str(index), "decision": "safe"},
                }
                for index, eeg in enumerate(eeg_files, start=1)
            ],
            "label_carrier_preview": [
                _bids_events(
                    events,
                    selected_target_files=eeg_files,
                    placement_method="time_field",
                )
            ],
        },
        validation_decision=_validation_decision("safe"),
    )
    _show_step(dialog, "Load Labels", show=True)
    load_text = _visible_step_text(dialog, "Load Labels")
    assert "Pairing needs review" not in load_text
    for eeg in eeg_files:
        assert Path(eeg).name in load_text
    capture_teacher_ui(dialog, "bids-shared-events-load-labels.png")
    _show_step(dialog, "Review and Import")
    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Seconds from EEG start" in review_text
    assert "need label" not in review_text
    assert dialog.apply_button.isEnabled()
    capture_teacher_ui(dialog, "bids-shared-events-review.png")


def test_bids_review_blocks_when_one_selected_run_has_no_events_tsv(qtbot):
    eeg_1 = "/tmp/source/sub-01_task-mi_run-01_raw.fif"
    eeg_2 = "/tmp/source/sub-01_task-mi_run-02_raw.fif"
    events_1 = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    blocker = (
        "Label carrier pairing is incomplete: 1/2 selected EEG files are paired; "
        "unpaired EEG files: sub-01_task-mi_run-02_raw.fif."
    )
    action_item = {
        "target_step": "Match Labels",
        "issue": blocker,
        "impact": "Every selected EEG file needs a label carrier.",
        "next_action": "Go to Label Alignment.",
        "severity": "blocked",
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=_bids_scan([eeg_1, eeg_2], [events_1]),
        preview={
            "source_selection": "BIDS folder",
            "selected_eeg_files": [eeg_1, eeg_2],
            "metadata_preview": [
                _metadata(eeg.rsplit("/", 1)[-1], subject="01", task="mi", run=run)
                for eeg, run in ((eeg_1, "01"), (eeg_2, "02"))
            ],
            "label_carrier_preview": [
                _bids_events(
                    events_1,
                    selected_duration_field="duration",
                    placement_method="interval",
                )
            ],
            "blocked_reasons": [blocker],
            "action_items": [action_item],
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": [blocker],
            "action_items": [action_item],
        },
    )
    _show_step(dialog, "Review and Import", qtbot, show=True)

    review_text = _visible_step_text(dialog, "Review and Import")
    assert "1/2 EEG files paired" in review_text
    assert "1 need label" in review_text
    assert "Needs review" in review_text
    assert not dialog.apply_button.isEnabled()

    metadata_item = _metadata_row(dialog)
    metadata_item.setText(3, "updated-task")
    dialog._sync_apply_state()

    assert not dialog.apply_button.isEnabled()


def test_unread_bids_retains_staged_roles_until_the_preview_is_refreshed(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_bids_scan(["/tmp/sub-01_eeg.fif"], []),
        preview={
            "class_map_source": "user_choices",
            "class_map": {"1": "Left", "2": "Right"},
        },
        choices={"event_roles": {"2": "not a label"}},
        decision="blocked",
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)
    assert dialog.match.internal_event_card.isHidden()
    assert dialog.next_button.text() == "Refresh label preview"
    dialog.next_button.click()
    result = dialog.get_result()
    assert result["resume_step"] == "Match Labels"
    assert result["choices"]["internal_event_selection"] == {
        "label_event_codes": ["1"],
        "not_label_event_codes": ["2"],
        "class_map": {},
    }
