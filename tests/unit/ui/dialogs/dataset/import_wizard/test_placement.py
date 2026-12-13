"""Select how matched labels are placed in EEG recordings."""

import re

import pytest
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QLabel,
    QPushButton,
)

from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)

from .controls import (
    _click_button,
    _gdf_scan,
    _make_dialog,
    _show_step,
    _visible_step_text,
)


def test_match_labels_advanced_details_fit_at_752_and_explain_evidence(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "internal_event_preview": {
                "candidate_label_events": [
                    {
                        "event_code": "769",
                        "event_count": 48,
                    },
                ],
                "not_used_events": [
                    {
                        "event_code": "768",
                        "event_count": 48,
                    },
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(752, 720)
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    first_layer_text = _visible_step_text(dialog, "Match Labels")
    assert "Use as" in first_layer_text
    assert "Action" in first_layer_text
    assert (
        re.search(
            r"\b(?:role|evidence)\b",
            first_layer_text,
            re.IGNORECASE,
        )
        is None
    )
    assert dialog.match_advanced_toggle.isVisibleTo(dialog)
    assert (
        dialog.match_advanced_toggle.mapTo(
            dialog,
            dialog.match_advanced_toggle.rect().topRight(),
        ).x()
        <= dialog.contentsRect().right()
    )

    dialog.match_advanced_toggle.click()
    qtbot.wait(0)

    tables = [
        dialog.findChild(QFrame, "DataImportInternalLabelsTable"),
        dialog.findChild(QFrame, "DataImportInternalOtherEventsTable"),
    ]
    assert all(table is not None for table in tables)
    expected_headers = [
        [
            "Event",
            "Use as",
            "Occurrences",
            "Class name",
            "Action",
            "Source evidence",
        ],
        [
            "Event",
            "Use as",
            "Occurrences",
            "Action",
            "Source evidence",
        ],
    ]
    viewport = dialog.scroll_area.viewport()
    assert viewport is not None
    for table, headers in zip(tables, expected_headers, strict=True):
        assert table is not None
        visible_headers = [
            label.text()
            for label in table.findChildren(QLabel, "DataImportPairingHeaderLabel")
            if label.isVisibleTo(table)
        ]
        assert visible_headers == headers
        assert table.mapTo(viewport, table.rect().topLeft()).x() >= (
            viewport.contentsRect().left()
        )
        assert (
            table.mapTo(viewport, table.rect().topRight()).x()
            <= viewport.contentsRect().right()
        )

    other_table = tables[1]
    assert other_table is not None
    other_text = "\n".join(
        label.text()
        for label in other_table.findChildren(QLabel)
        if label.text().strip() and label.isVisibleTo(other_table)
    )
    assert "No source evidence was provided by the import preview." in other_text
    assert "Suggested by event pattern" not in other_text


def test_match_labels_preserves_placement_and_duration_for_epoch_handoff(qtbot):
    events_path = "/tmp/labels/sub-01_task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
            "label_carriers": [events_path],
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_events.tsv",
                    "format": "BIDS events",
                    "label_candidates": ["trial_type", "value"],
                    "anchor_candidates": ["onset"],
                    "duration_candidates": ["duration", "end"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "granularity": "event",
                    "placement_method": "interval",
                    "role": "external labels",
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    _show_step(dialog, "Match Labels")

    assert dialog.label_source_mode_combo.currentData() == "loaded_label_files"
    assert dialog.placement_method_buttons["interval"].isChecked()
    assert dialog.interval_duration_combo.currentData() == "duration"

    dialog.interval_duration_combo.setCurrentIndex(
        dialog.interval_duration_combo.findData("end")
    )
    result = dialog.get_result()

    assert result["choices"]["label_carrier_choices"] == {
        events_path: {
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "placement_method": "interval",
            "duration_field": "end",
            "granularity": "event",
            "role": "external labels",
        }
    }
    assert "Label interval" in dialog.placement_status_label.text()
    assert "duration/end field End" in dialog.placement_status_label.text()


def test_match_labels_loaded_label_files_use_discussed_rule_wording(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "target_file": "A01T.gdf",
                    "label_candidates": ["classlabel"],
                    "anchor_candidates": ["trial order"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "role": "external labels",
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")

    assert "File pairing" in visible_text
    assert "Label values and placement" in visible_text
    assert "Read labels from" in visible_text
    assert "Place labels by" in visible_text
    assert "Target EEG events" in visible_text
    assert "Use as" in visible_text
    assert "Label field" not in visible_text
    assert "Align to" not in visible_text
    assert "Label unit" not in visible_text
    assert "<-" not in visible_text
    assert "Target event / time" not in visible_text
    assert "Placement method" not in visible_text


def test_match_labels_eeg_event_order_shows_target_event_check(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "target_file": "A01T.gdf",
                    "label_candidates": ["classlabel"],
                    "anchor_candidates": ["trial order"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "label_row_count": 282,
                    "label_value_counts": {"1": 72, "2": 70, "3": 70, "4": 70},
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "placement_method": "eeg_event",
                    "role": "external labels",
                },
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {
                        "event_code": "769",
                        "use_as": "Class label",
                        "event_count": 72,
                    }
                ],
                "not_used_events": [
                    {
                        "event_code": "768",
                        "use_as": "Trial timing",
                        "event_count": 288,
                        "reason": "Count matches candidate label group",
                    },
                    {
                        "event_code": "1023",
                        "use_as": "Artifact",
                        "event_count": 6,
                    },
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert dialog.placement_method_buttons["eeg_event"].isChecked()
    target_checks = {
        check.property("event_code"): check
        for check in dialog.findChildren(QCheckBox)
        if check.objectName() == "DataImportTargetEventCheckbox"
    }
    assert "768" in target_checks
    assert "checkmark.svg" in dialog.styleSheet()
    for code, check in target_checks.items():
        check.setChecked(code == "768")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "EEG event order" in visible_text
    assert "Target EEG events" in visible_text
    assert "Target" in visible_text
    assert "Event" in visible_text
    assert "Source evidence" not in visible_text
    assert "Use" in visible_text
    assert "768" in visible_text
    assert "288 selected EEG events" in visible_text
    assert "282 label rows" in visible_text
    assert "6 selected EEG events have no label" in visible_text
    assert "Uncheck extra target events or choose another label field" in visible_text
    assert "6 EEG events excluded" in visible_text
    assert "Label file needs conversion" not in visible_text
    assert visible_text.count("Check:") == 1

    result = dialog.get_result()

    assert result["choices"]["label_carrier_choices"][label_path]["anchor"] == "768"
    assert result["choices"]["label_carrier_choices"][label_path][
        "target_event_codes"
    ] == ["768"]
    assert (
        result["choices"]["label_carrier_choices"][label_path]["placement_method"]
        == "eeg_event"
    )


def test_match_labels_eeg_event_order_allows_multiple_target_events(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "target_file": "A01T.gdf",
                    "label_candidates": ["classlabel"],
                    "anchor_candidates": ["trial order"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "selected_target_event_codes": [],
                    "label_row_count": 4,
                    "label_value_counts": {"1": 2, "2": 2},
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "placement_method": "eeg_event",
                    "role": "external labels",
                },
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {
                        "event_code": "769",
                        "use_as": "Class label",
                        "event_count": 2,
                        "evidence": "Balanced candidate label event",
                    },
                    {
                        "event_code": "770",
                        "use_as": "Class label",
                        "event_count": 2,
                        "evidence": "Balanced candidate label event",
                    },
                ],
                "not_used_events": [
                    {
                        "event_code": "768",
                        "use_as": "Trial timing",
                        "event_count": 4,
                    },
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    target_checks = {
        check.property("event_code"): check
        for check in dialog.findChildren(QCheckBox)
        if check.objectName() == "DataImportTargetEventCheckbox"
    }
    assert set(target_checks) >= {"768", "769", "770"}

    target_checks["768"].setChecked(False)
    target_checks["769"].setChecked(True)
    target_checks["770"].setChecked(True)
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "4 selected EEG events" in visible_text
    assert "4 label rows" in visible_text

    choices = dialog.get_result()["choices"]["label_carrier_choices"][label_path]
    assert choices["target_event_codes"] == ["769", "770"]
    assert choices["anchor"] == "769"
    assert choices["placement_method"] == "eeg_event"


def test_match_labels_placement_methods_use_mode_specific_panels(qtbot):
    label_path = "/tmp/labels/sub-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
            "label_carriers": [label_path],
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "sub-01_events.tsv",
                    "format": "TSV",
                    "target_file": "sub-01_task-mi_raw.fif",
                    "label_candidates": ["trial_type", "value"],
                    "anchor_candidates": ["onset", "event_code"],
                    "time_field_candidates": ["onset"],
                    "interval_start_candidates": ["onset"],
                    "event_code_candidates": ["event_code"],
                    "duration_candidates": ["duration", "end"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "label_row_count": 12,
                    "label_value_counts": {"left": 6, "right": 6},
                    "time_model": "seconds",
                    "granularity": "event",
                    "placement_method": "time_field",
                    "role": "external labels",
                    "time_label_preview": [
                        {"time": "0", "label": "left"},
                        {"time": "5.5", "label": "right"},
                        {"time": "11", "label": "left"},
                    ],
                    "placement_reviews": {
                        "time_field": {
                            "method": "time_field",
                            "status": "ready",
                            "time_field": "onset",
                            "label_rows": 12,
                            "numeric_rows": 12,
                            "time_min": 0,
                            "time_max": 11,
                            "time_model": "seconds",
                            "summary": "12/12 numeric rows, range 0 to 11.",
                        },
                        "interval": {
                            "method": "interval",
                            "status": "ready",
                            "time_field": "onset",
                            "duration_field": "duration",
                            "summary": "12 interval rows using onset and duration.",
                        },
                        "event_code": {
                            "method": "event_code",
                            "status": "needs_review",
                            "event_code_field": "event_code",
                            "label_code_count": 2,
                            "matched_code_count": 1,
                            "matched_codes": ["11"],
                            "missing_codes": ["13"],
                            "code_mappings": [
                                {
                                    "event_code": "11",
                                    "label_values": ["left"],
                                    "label_rows": 6,
                                    "eeg_event_count": 6,
                                    "status": "ready",
                                    "review": "Ready.",
                                },
                                {
                                    "event_code": "13",
                                    "label_values": ["right"],
                                    "label_rows": 6,
                                    "eeg_event_count": None,
                                    "status": "needs_review",
                                    "review": "Not found in EEG events.",
                                },
                            ],
                            "unlabeled_eeg_events": [
                                {
                                    "event_code": "768",
                                    "use_as": "Trial timing",
                                    "event_count": 12,
                                }
                            ],
                            "summary": "1/2 label event codes were found in EEG events.",
                        },
                    },
                },
            ],
            "internal_event_preview": {
                "not_used_events": [
                    {
                        "event_code": "768",
                        "use_as": "Trial timing",
                        "event_count": 12,
                    },
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    expectations = {
        "eeg_event": ("Target EEG events", "Time column"),
        "time_field": ("Time column", "Target EEG events"),
        "interval": ("Start field", "Label event code field"),
        "event_code": ("Label event code field", "Start field"),
    }
    for method, (included, excluded) in expectations.items():
        dialog.placement_method_buttons[method].click()
        qtbot.wait(0)
        visible_text = _visible_step_text(dialog, "Match Labels")
        assert dialog.placement_method_buttons[method].isChecked()
        assert included in visible_text
        assert excluded not in visible_text
        assert "Align to" not in visible_text
        if method == "time_field":
            assert (
                "If rows simply follow EEG events, use EEG event order" in visible_text
            )
            assert "Time numbers mean" in visible_text
            time_model_values = [
                dialog.rule_time_model_combo.itemData(index)
                for index in range(dialog.rule_time_model_combo.count())
            ]
            assert "trial_order" not in time_model_values
            assert "Preview rows" in visible_text
            assert "Time in EEG" in visible_text
            assert "Label value" in visible_text
            assert "Showing first 3 rows from trial_type using onset" in visible_text
            assert dialog.time_field_preview_row_labels[0][0].text() == "0"
            assert dialog.time_field_preview_row_labels[0][1].text() == "left"
            assert dialog.time_field_preview_row_labels[1][0].text() == "5.5"
            assert dialog.time_field_preview_row_labels[1][1].text() == "right"
            assert "Check" in visible_text
            assert "12/12 rows have usable time values" in visible_text
            assert "Range: 0 to 11 seconds" in visible_text
            assert "The EEG epoch window will be set later" in visible_text
        if method == "event_code":
            assert "Code mapping review" in visible_text
            assert "Label code" in visible_text
            assert "Label value" in visible_text
            assert "11" in visible_text
            assert "left" in visible_text
            assert "13" in visible_text
            assert "Not found in EEG events" in visible_text
            assert "EEG events not labeled" in visible_text
            assert "Trial timing" in visible_text
            assert "1/2 label event codes were found" in (
                dialog.placement_status_label.text()
            )

    dialog.event_code_combo.setCurrentIndex(
        dialog.event_code_combo.findData("event_code")
    )
    dialog.placement_method_buttons["interval"].click()
    dialog.interval_duration_combo.setCurrentIndex(
        dialog.interval_duration_combo.findData("end")
    )
    rule = dialog.get_result()["choices"]["label_carrier_choices"][label_path]
    assert (rule["placement_method"], rule["anchor"], rule["duration_field"]) == (
        "interval",
        "onset",
        "end",
    )
    dialog.placement_method_buttons["event_code"].click()
    rule = dialog.get_result()["choices"]["label_carrier_choices"][label_path]
    assert (rule["placement_method"], rule["anchor"]) == ("event_code", "event_code")

    target_checks = [
        checkbox
        for checkbox in dialog.findChildren(QCheckBox)
        if checkbox.objectName() == "DataImportTargetEventCheckbox"
    ]
    assert target_checks


def test_match_labels_label_time_records_time_base_choice(qtbot):
    label_path = "/tmp/labels/sub-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
            "label_carriers": [label_path],
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "sub-01_events.tsv",
                    "format": "TSV",
                    "target_file": "sub-01_task-mi_raw.fif",
                    "label_candidates": ["trial_type"],
                    "anchor_candidates": ["onset", "sample"],
                    "time_field_candidates": ["onset", "sample"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "label_row_count": 2,
                    "time_model": "seconds",
                    "granularity": "event",
                    "placement_method": "time_field",
                    "role": "external labels",
                    "placement_reviews": {
                        "time_field": {
                            "method": "time_field",
                            "status": "ready",
                            "time_field": "onset",
                            "label_rows": 2,
                            "numeric_rows": 2,
                            "time_min": 0,
                            "time_max": 1,
                            "time_model": "seconds",
                            "summary": "2/2 numeric rows, range 0 to 1.",
                        },
                    },
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert dialog.rule_time_model_combo.currentData() == "seconds"
    dialog.rule_time_model_combo.setCurrentIndex(
        dialog.rule_time_model_combo.findData("sample_index")
    )
    qtbot.wait(0)

    choices = dialog.get_result()["choices"]["label_carrier_choices"][label_path]
    assert choices["time_model"] == "sample_index"
    assert choices["placement_method"] == "time_field"
    assert choices["anchor"] == "onset"


def test_match_labels_shows_conversion_fallback_when_label_field_is_missing(
    qtbot,
    monkeypatch,
):
    label_path = "/tmp/labels/custom_labels.mat"
    opened = {"value": False}
    monkeypatch.setattr(
        DataInterpretationPreviewDialog,
        "_show_converted_label_table_format",
        lambda _dialog: opened.__setitem__("value", True),
    )
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "custom_labels.mat",
                    "format": "MAT",
                    "target_file": "A01T.gdf",
                    "label_candidates": [],
                    "anchor_candidates": [],
                    "selected_label_field": "",
                    "selected_anchor": "",
                    "placement_method": "eeg_event",
                }
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "label format needs conversion" in visible_text
    assert "ready to place on EEG" not in visible_text
    assert "Needs setup" in visible_text
    assert "Matched" not in visible_text
    assert "XBrainLab cannot match this label file yet" in visible_text
    assert "cannot tell which column or variable contains the labels" in visible_text
    current_widget = dialog.step_stack.currentWidget()
    assert current_widget is not None
    visible_buttons = [
        button.text()
        for button in current_widget.findChildren(QPushButton)
        if button.isVisibleTo(current_widget)
    ]
    assert "View required format" in visible_buttons
    assert "Go to Load Labels" in visible_buttons
    assert dialog.next_button.isEnabled() is False
    assert "Resolve label matching" in dialog.next_button.toolTip()
    assert "One row per label" not in visible_text
    assert "One placement column" not in visible_text
    assert "event_code,label" not in visible_text
    assert "769,left_hand" not in visible_text
    assert "Label values and placement" not in visible_text
    assert "Read labels from" not in visible_text
    assert "Place labels by" not in visible_text
    assert "Check" not in visible_text
    assert "converted CSV/TSV" not in visible_text

    _click_button(dialog, "View required format")
    qtbot.wait(0)

    assert opened["value"] is True

    _click_button(dialog, "Go to Load Labels")
    qtbot.wait(0)

    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Load Labels"


def test_match_labels_keeps_controls_visible_when_target_events_need_selection(
    qtbot,
):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "label_candidates": ["classlabel"],
                    "anchor_candidates": ["trial order"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "selected_target_event_codes": [],
                    "label_row_count": 4,
                    "label_value_counts": {"1": 2, "2": 2},
                    "value_decisions": {
                        "1": {"role": "", "use_as": "", "class_name": ""},
                        "2": {"role": "", "use_as": "", "class_name": ""},
                    },
                    "placement_method": "eeg_event",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "role": "external labels",
                    "placement_reviews": {
                        "eeg_event": {
                            "method": "eeg_event",
                            "status": "blocked",
                            "decision_code": "sequence_target_events_required",
                            "summary": "Select one or more target EEG events.",
                        }
                    },
                    "placement_review": {
                        "method": "eeg_event",
                        "status": "blocked",
                        "decision_code": "sequence_target_events_required",
                        "summary": "Select one or more target EEG events.",
                    },
                }
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {
                        "event_code": "769",
                        "use_as": "Class label",
                        "event_count": 2,
                    },
                    {
                        "event_code": "770",
                        "use_as": "Class label",
                        "event_count": 2,
                    },
                ]
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    current = dialog.step_stack.currentWidget()
    assert current is not None
    assert dialog.label_table_fallback_card.isVisibleTo(current) is False
    assert dialog.label_values_card.isVisibleTo(current) is True
    assert dialog.placement_card.isVisibleTo(current) is True
    assert dialog.event_value_editor is not None
    assert dialog.event_value_editor.isVisibleTo(current) is True
    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "Event value decisions" in visible_text
    assert "Target EEG events" in visible_text


@pytest.mark.parametrize("saved", [False, True])
def test_eeg_event_targets_remain_per_recording_until_checkbox_edit(qtbot, saved):
    codes = {"a": "769", "b": "770"}
    paths = {name: f"/tmp/source/{name}.mat" for name in codes}
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [f"/tmp/source/{name}.gdf" for name in codes],
            "label_carriers": list(paths.values()),
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": paths[name],
                    "name": f"{name}.mat",
                    "format": "MAT",
                    "target_file": f"{name}.gdf",
                    "label_candidates": ["classlabel", "category"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order" if saved else code,
                    "selected_target_event_codes": [] if saved else [code],
                    "label_row_count": 2,
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "placement_method": "eeg_event",
                    "role": "external labels",
                }
                for name, code in codes.items()
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {"event_code": code, "use_as": "Class label", "event_count": 2}
                    for code in codes.values()
                ],
            },
        },
        choices={
            "label_carrier_choices": {
                paths[name]: {"anchor": code, "target_event_codes": [code]}
                for name, code in codes.items()
            }
        }
        if saved
        else {},
        validation_decision={"decision": "needs_confirmation"},
    )
    choices = dialog.get_result()["choices"].get("label_carrier_choices", {})
    for name, code in codes.items():
        carrier = choices.get(paths[name], {})
        if saved or carrier:
            assert carrier["target_event_codes"] == [code]
            assert carrier["anchor"] == code

    field = dialog.rule_label_field_combo
    field.setCurrentIndex(field.findData("category"))
    choices = dialog.get_result()["choices"]["label_carrier_choices"]
    for name, code in codes.items():
        carrier = choices[paths[name]]
        assert carrier["label_field"] == "category"
        assert carrier["anchor"] == code
        assert carrier["target_event_codes"] == [code]

    for targets in (["770"], ["769", "770"]):
        dialog.target_event_buttons["769"].click()
        choices = dialog.get_result()["choices"]["label_carrier_choices"]
        for path in paths.values():
            assert choices[path]["target_event_codes"] == targets
            assert choices[path]["anchor"] == targets[0]


def test_repeated_event_code_keeps_first_evidence_before_display_sort(qtbot):
    path = "/tmp/source/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(path),
        preview={
            "label_carrier_preview": [
                {
                    "path": path,
                    "selected_label_field": "classlabel",
                    "selected_anchor": "769",
                    "placement_method": "eeg_event",
                    "label_row_count": 3,
                }
            ],
            "internal_event_preview": {
                "not_used_events": [{"code": "769", "event_count": 3}],
                "candidate_label_events": [
                    {"event_code": "769", "use_as": "Class label", "event_count": 55},
                    {"event_code": "770", "use_as": "Class label"},
                ],
            },
        },
    )
    _show_step(dialog, "Match Labels")
    assert "3 selected EEG events" in dialog.placement_status_label.text()
    dialog.target_event_buttons["770"].click()
    assert "unknown count" in dialog.target_event_status_label.text()
    assert "selected EEG events" not in dialog.placement_status_label.text()
    assert dialog.get_result()["choices"]["label_carrier_choices"][path][
        "target_event_codes"
    ] == ["769", "770"]


def test_removing_carrier_updates_inferred_targets_and_label_row_count(qtbot):
    paths = ["/tmp/source/A01T.mat", "/tmp/source/A02T.mat"]
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "label_carriers": paths,
            "eeg_files": [path.replace(".mat", ".gdf") for path in paths],
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": path,
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "label_row_count": "2",
                    "placement_method": "eeg_event",
                }
                for path in paths
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {"code": code, "event_count": 2, "use_as": "Class label"}
                    for code in ("769", "770")
                ]
            },
        },
    )
    _show_step(dialog, "Load Labels")
    assert "4 label rows" in dialog.placement_status_label.text()
    assert all(button.isChecked() for button in dialog.target_event_buttons.values())
    _click_button(dialog, "Remove file")
    _show_step(dialog, "Match Labels")
    assert "2 label rows" in dialog.placement_status_label.text()
    assert dialog.target_event_buttons["769"].isChecked()
    assert not dialog.target_event_buttons["770"].isChecked()
    assert len(dialog.get_result()["choices"]["excluded_label_carriers"]) == 1
