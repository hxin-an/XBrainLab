"""Match external label files to the selected EEG recordings before placing events."""

from PyQt6.QtWidgets import QComboBox, QFrame, QLabel

from XBrainLab.backend.load_data.label_carriers import review_label_carriers
from XBrainLab.backend.load_data.recipe import ImportRecipe, choices_from_import_recipe
from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
    merge_interpretation_choices,
)

from .controls import (
    _external_labels_dialog,
    _make_dialog,
    _mat_trials,
    _onset_table,
    _show_step,
    _source_scan,
    _three_selected_recordings,
    _validation_decision,
    _visible_step_text,
    _widget_left,
)


def test_match_labels_uses_selected_scope_not_scanned_folder(qtbot):
    labels = [f"/tmp/source/labels/A{index:02d}T.mat" for index in range(1, 4)]
    dialog = _three_selected_recordings(
        qtbot,
        labels,
        carriers=[_mat_trials(path, role="class cue labels") for path in labels],
    )
    _show_step(dialog, "Match Labels")

    assert "3/3 EEG files paired" in dialog.match.pairing.summary.text()
    assert "13" not in dialog.match.pairing.summary.text()
    assert sorted(dialog.match.pairing.selectors) == [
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
        "label_carrier_preview": [_onset_table(path, "TSV") for path in labels],
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=scan,
        preview=preview,
        validation_decision=_validation_decision("safe"),
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)
    assert not dialog.next_button.isEnabled()
    assert "Unused label file(s)" in _visible_step_text(dialog, "Match Labels")
    rows = dialog.findChildren(QFrame, "DataImportPairingRow")
    assert len(rows) == 2
    for row, label in zip(rows, labels, strict=True):
        selector = row.findChild(QComboBox)
        selector.setCurrentIndex(selector.findData(label))

    first, second = (row.findChild(QComboBox) for row in rows)
    assert first.model() is second.model()
    first.setCurrentIndex(first.findData(labels[1]))
    assert second.currentData() == ""
    assert "1/2 EEG files paired" in dialog.match.pairing.summary.text()
    assert not dialog.next_button.isEnabled()
    first.setCurrentIndex(first.findData(labels[0]))
    second.setCurrentIndex(second.findData(labels[1]))
    assert "2/2 EEG files paired" in dialog.match.pairing.summary.text()
    assert dialog.next_button.isEnabled()
    assert "Unused label file(s)" not in _visible_step_text(dialog, "Match Labels")
    dialog.next_button.click()
    assert dialog.step_stack.currentIndex() == dialog._step_titles.index(
        "Review and Import"
    )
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


def _recipe_pairing_dialog(qtbot, tmp_path, label_names, *, pending=None):
    eeg = [str(tmp_path / name) for name in ("a.fif", "b.fif")]
    labels = [tmp_path / name for name in label_names]
    for path in set(labels):
        path.write_text("onset\ttrial_type\n1\tleft\n", encoding="utf-8")
    original = dict(zip(eeg, map(str, labels), strict=True))
    carriers = list(dict.fromkeys(original.values()))
    recipe = ImportRecipe(
        recipe_id="saved",
        interpretation_id="applied",
        source_path=str(tmp_path),
        source_kind="folder",
        selected_eeg_files=eeg,
        label_carriers=carriers,
        label_carrier_plan=[_onset_table(path, "TSV") for path in carriers],
        label_imports=[{"file_mapping": original, "class_map": {"left": "Left"}}],
    )
    saved = choices_from_import_recipe(recipe)
    plans, pairing, _ = review_label_carriers(
        carriers, saved["label_carrier_choices"], selected_recordings=eeg
    )
    assert pairing is not None and pairing.complete and pairing.file_mapping == original
    if pending:
        saved = merge_interpretation_choices(saved, pending)
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(eeg, carriers),
        preview={"selected_eeg_files": eeg, "label_carrier_preview": plans},
        choices=saved,
        validation_decision=_validation_decision("safe"),
    )
    _show_step(dialog, "Match Labels")

    def submitted_pairing():
        choices = merge_interpretation_choices(saved, dialog.get_result()["choices"])
        _, result, _ = review_label_carriers(
            carriers, choices["label_carrier_choices"], selected_recordings=eeg
        )
        assert result is not None and result.complete
        return result.file_mapping

    return dialog, submitted_pairing, original


def test_shared_external_recipe_preserves_both_recordings(qtbot, tmp_path):
    dialog, submitted_pairing, original = _recipe_pairing_dialog(
        qtbot, tmp_path, ("shared.tsv", "shared.tsv")
    )
    first, second = dialog.match.pairing.selectors.values()
    assert [first.currentData(), second.currentData()] == list(original.values())
    assert dialog.next_button.isEnabled()
    shared = second.currentData()
    first.setCurrentIndex(0)
    assert not dialog.next_button.isEnabled()
    assert second.currentData() == shared
    first.setCurrentIndex(first.findData(shared))
    assert dialog.next_button.isEnabled()
    assert submitted_pairing() == original


def test_recipe_pairing_can_be_cleared_restored_and_swapped(qtbot, tmp_path):
    dialog, submitted_pairing, original = _recipe_pairing_dialog(
        qtbot, tmp_path, ("first.tsv", "second.tsv")
    )
    eeg = list(original)
    labels = list(original.values())
    first, second = dialog.match.pairing.selectors.values()
    assert [first.currentData(), second.currentData()] == labels
    first.setCurrentIndex(0)
    assert not dialog.next_button.isEnabled()
    first.setCurrentIndex(first.findData(labels[0]))
    assert dialog.next_button.isEnabled()

    assert submitted_pairing() == original
    first.setCurrentIndex(first.findData(labels[1]))
    second.setCurrentIndex(second.findData(labels[0]))
    assert dialog.next_button.isEnabled()
    assert submitted_pairing() == {eeg[0]: labels[1], eeg[1]: labels[0]}


def test_return_from_validation_can_undo_a_pending_swap(qtbot, tmp_path):
    labels = ("a.tsv", "b.tsv")
    dialog, _, original = _recipe_pairing_dialog(qtbot, tmp_path, labels)
    for selector, path in zip(
        dialog.match.pairing.selectors.values(),
        reversed(original.values()),
        strict=True,
    ):
        selector.setCurrentIndex(selector.findData(path))

    reopened, submitted, _ = _recipe_pairing_dialog(
        qtbot, tmp_path, labels, pending=dialog.get_result()["choices"]
    )
    assert submitted() == dict(zip(original, reversed(original.values()), strict=True))
    for selector, path in zip(
        reopened.match.pairing.selectors.values(), original.values(), strict=True
    ):
        selector.setCurrentIndex(selector.findData(path))
    assert reopened.next_button.isEnabled()
    assert submitted() == original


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
    assert "0/1 EEG files paired" in dialog.match.pairing.summary.text()
    assert "0/1 EEG files paired" in dialog.match.placement_text()
    selector.setCurrentIndex(selector.findData(label))
    assert "1/1 EEG files paired" in dialog.match.pairing.summary.text()
    assert "need label" not in dialog.match.placement_text()
    assert (
        dialog.get_result()["choices"]["label_carrier_choices"][label]["target_file"]
        == "run.fif"
    )


def test_match_labels_pairing_board_applies_dataset_level_choices(qtbot):
    labels = ["/tmp/source/A01T.mat", "/tmp/source/A02T.mat"]
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf"], labels
        ),
        preview={
            "label_carrier_preview": [
                _mat_trials(
                    path,
                    label_candidates=["classlabel", "target"],
                    anchor_candidates=["trial order", "cue_onset"],
                    selected_label_field="",
                    selected_anchor="cue_onset",
                    role="external labels",
                )
                for path in labels
            ],
        },
        decision="needs_confirmation",
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "Pair by" not in visible_text
    assert "Same base name" not in visible_text
    assert "2/2 EEG files paired" in dialog.match.pairing.summary.text()
    pairing_rows = [
        row
        for row in dialog.match.pairing.rows.findChildren(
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

    dialog.match.placement.rule_label_field_combo.setCurrentIndex(
        dialog.match.placement.rule_label_field_combo.findData("target")
    )
    dialog.match.placement.rule_use_as_combo.setCurrentIndex(
        dialog.match.placement.rule_use_as_combo.findData("class cue labels")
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
    dialog = _external_labels_dialog(
        qtbot,
        _mat_trials("/tmp/source/A01T.mat", role="external labels"),
        selected_eeg_files=["/tmp/source/A01T.gdf"],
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


def test_staged_recording_controls_pairing_and_metadata_without_a_full_preview(qtbot):
    first, last = "/eeg/first.fif", "/eeg/last.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([first, last], ["/labels/last.mat"]),
        choices={"selected_eeg_files": [last]},
        preview={"source_selection": "1 selected file", "file_count": 1},
    )
    assert list(dialog.match.pairing.selectors) == ["last.fif"]
    assert dialog.file_tree.recording_paths() == [last]


def test_explicit_empty_review_supersedes_staged_files_and_scan(qtbot):
    path = "/eeg/run.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([path], ["/labels/run.mat"]),
        choices={"selected_eeg_files": [path]},
        preview={"selected_eeg_files": []},
    )
    assert not dialog.match.pairing.selectors
    assert not dialog.file_tree.recording_paths()
    assert not dialog.apply_button.isEnabled()
