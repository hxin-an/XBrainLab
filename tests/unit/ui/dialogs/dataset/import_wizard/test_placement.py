"""Pairing external labels and choosing how they are placed in EEG."""

import re

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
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
    _widget_left,
)


def test_match_labels_uses_selected_scope_not_scanned_folder(qtbot):
    scanned_files = [f"/tmp/source/A{index:02d}T.gdf" for index in range(1, 17)]
    selected_files = scanned_files[:3]
    labels = [f"/tmp/source/labels/A{index:02d}T.mat" for index in range(1, 4)]
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "folder",
            "eeg_files": scanned_files,
            "label_carriers": labels,
        },
        preview={
            "summary": "Found 3 EEG file(s) and 3 label/event carrier(s).",
            "source_selection": "3 selected file(s)",
            "selected_eeg_files": selected_files,
            "file_count": 3,
            "label_carrier_count": 3,
            "label_carrier_preview": [
                {
                    "path": labels[index],
                    "name": f"A{index + 1:02d}T.mat",
                    "format": "MAT",
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "role": "class cue labels",
                }
                for index in range(3)
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    _show_step(dialog, "Match Labels")

    assert "3/3 EEG files paired" in dialog.pairing_status_label.text()
    assert "13" not in dialog.pairing_status_label.text()
    assert sorted(dialog._eeg_label_widgets) == [
        "A01T.gdf",
        "A02T.gdf",
        "A03T.gdf",
    ]


def test_pair_and_reopen_same_named_recordings(qtbot):
    eeg = ["/data/one/session.fif", "/data/two/session.fif"]
    labels = ["/data/one/labels.tsv", "/data/two/labels.tsv"]
    scan = {"eeg_files": eeg, "label_carriers": labels}
    preview = {
        "selected_eeg_files": eeg,
        "label_carrier_preview": [
            {"path": path, "selected_label_field": "label"} for path in labels
        ],
    }
    dialog = _make_dialog(qtbot, scan_result=scan, preview=preview)
    _show_step(dialog, "Match Labels")
    rows = dialog.findChildren(QFrame, "DataImportPairingRow")
    assert len(rows) == 2
    for row, label in zip(rows, labels, strict=True):
        selector = row.findChild(QComboBox)
        selector.setCurrentIndex(selector.findData(label))

    assert "2/2 EEG files paired" in dialog.pairing_status_label.text()
    choices = dialog.get_result()["choices"]
    assert {
        label: choice["target_file"]
        for label, choice in choices["label_carrier_choices"].items()
    } == dict(zip(labels, eeg, strict=True))

    restored = _make_dialog(qtbot, scan_result=scan, preview=preview, choices=choices)
    assert [
        row.findChild(QComboBox).currentData()
        for row in restored.findChildren(QFrame, "DataImportPairingRow")
    ] == labels


def test_saved_target_outside_scope_requires_explicit_pairing(qtbot):
    eeg = "/included/run.fif"
    label = "/labels/external.tsv"
    old_target = "/excluded/run.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result={"eeg_files": [eeg], "label_carriers": [label]},
        preview={
            "selected_eeg_files": [eeg],
            "label_carrier_preview": [
                {
                    "path": label,
                    "selected_target_file": old_target,
                    "selected_label_field": "label",
                }
            ],
        },
        choices={"label_carrier_choices": {label: {"target_file": old_target}}},
    )
    _show_step(dialog, "Match Labels")
    row = dialog.findChild(QFrame, "DataImportPairingRow")
    selector = row.findChild(QComboBox)
    assert not selector.currentData()
    assert "0/1 EEG files paired" in dialog.pairing_status_label.text()
    assert dialog._loaded_label_pairing_needs_review()
    selector.setCurrentIndex(selector.findData(label))
    assert not dialog._loaded_label_pairing_needs_review()
    assert (
        dialog.get_result()["choices"]["label_carrier_choices"][label]["target_file"]
        == "run.fif"
    )


def test_match_labels_pairing_board_applies_dataset_level_choices(qtbot):
    labels = ["/tmp/source/A01T.mat", "/tmp/source/A02T.mat"]
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf"],
            "label_carriers": labels,
        },
        preview={
            "summary": "Found 2 EEG file(s) and 2 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": labels[index],
                    "name": f"A0{index + 1}T.mat",
                    "format": "MAT",
                    "label_candidates": ["classlabel", "target"],
                    "anchor_candidates": ["trial order", "cue_onset"],
                    "selected_label_field": "",
                    "selected_anchor": "cue_onset",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "role": "external labels",
                }
                for index in range(2)
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "Pair by" not in visible_text
    assert "Same base name" not in visible_text
    assert "2/2 EEG files paired" in dialog.pairing_status_label.text()
    pairing_rows = [
        row
        for row in dialog.label_pairing_rows_widget.findChildren(
            QFrame,
            "DataImportPairingRow",
        )
        if row.findChildren(QComboBox)
    ]
    assert pairing_rows
    first_row = pairing_rows[0]
    eeg_label = next(
        label for label in first_row.findChildren(QLabel) if label.text() == "A01T.gdf"
    )
    label_selector = first_row.findChildren(QComboBox)[0]
    assert _widget_left(eeg_label, dialog) < _widget_left(label_selector, dialog)

    dialog.rule_label_field_combo.setCurrentIndex(
        dialog.rule_label_field_combo.findData("target")
    )
    dialog.rule_use_as_combo.setCurrentIndex(
        dialog.rule_use_as_combo.findData("class cue labels")
    )
    qtbot.wait(0)

    assert dialog.next_button.isEnabled() is True
    assert dialog.next_button.text() == "Refresh label preview"

    result = dialog.get_result()

    assert result["choices"]["label_carrier_choices"] == {
        labels[0]: {
            "label_field": "target",
            "anchor": "cue_onset",
            "time_model": "trial_order",
            "placement_method": "eeg_event",
            "granularity": "trial",
            "role": "class cue labels",
        },
        labels[1]: {
            "label_field": "target",
            "anchor": "cue_onset",
            "time_model": "trial_order",
            "placement_method": "eeg_event",
            "granularity": "trial",
            "role": "class cue labels",
        },
    }


def test_match_labels_pairing_header_has_vertical_text_breathing_room(qtbot):
    label_path = "/tmp/source/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "role": "external labels",
                }
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 860)
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    header = dialog.findChild(QFrame, "DataImportPairingHeader")
    assert header is not None
    labels = header.findChildren(QLabel, "DataImportPairingHeaderLabel")
    assert [label.text() for label in labels] == [
        "EEG file",
        "Label file",
        "Status",
    ]
    assert all(label.height() >= label.fontMetrics().height() + 4 for label in labels)
    assert header.height() >= max(label.height() for label in labels) + 4
    visible_header_labels = [
        label
        for label in dialog.findChildren(QLabel, "DataImportPairingHeaderLabel")
        if label.isVisible()
    ]
    assert visible_header_labels
    assert all(
        label.height() >= label.fontMetrics().height() + 4
        for label in visible_header_labels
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
