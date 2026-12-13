"""Match external label files to the selected EEG recordings before placing events."""

from PyQt6.QtWidgets import QComboBox, QFrame, QLabel

from .controls import (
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

    first, second = (row.findChild(QComboBox) for row in rows)
    assert first.model() is second.model()
    first.setCurrentIndex(first.findData(labels[1]))
    assert second.currentData() == ""
    assert "1/2 EEG files paired" in dialog.pairing_status_label.text()
    first.setCurrentIndex(first.findData(labels[0]))
    second.setCurrentIndex(second.findData(labels[1]))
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
    assert "0/1 EEG files paired" in dialog._review_label_placement_text()
    selector.setCurrentIndex(selector.findData(label))
    assert "1/1 EEG files paired" in dialog.pairing_status_label.text()
    assert "need label" not in dialog._review_label_placement_text()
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
