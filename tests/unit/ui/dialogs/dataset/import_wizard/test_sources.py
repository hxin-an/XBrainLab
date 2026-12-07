"""Selecting, excluding and restoring label files and folders."""

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QLabel,
    QPushButton,
)

from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    _ConvertedLabelTableDialog,
)

from .controls import (
    _gdf_scan,
    _group_text,
    _make_dialog,
    _review_action,
    _show_step,
    _validation_decision,
    _visible_group_titles,
    _visible_step_text,
)


def _pairing_label_names(dialog):
    return {
        combo.itemText(index)
        for combo in dialog.label_pairing_rows_widget.findChildren(QComboBox)
        for index in range(combo.count())
        if combo.itemData(index)
    }


def test_load_labels_step_does_not_hidden_scroll_when_content_fits(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": [
                "/tmp/source/labels/A01T.mat",
                "/tmp/source/labels/A02T.mat",
                "/tmp/source/labels/A03T.mat",
            ],
        },
        preview={
            "summary": "Found 1 EEG file(s) and 3 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": f"/tmp/source/labels/A0{index}T.mat",
                    "name": f"A0{index}T.mat",
                    "source_kind": "auto",
                    "source_location": "/tmp/source/labels",
                }
                for index in range(1, 4)
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    scrollbar = dialog.scroll_area.verticalScrollBar()
    assert scrollbar is not None
    if scrollbar.maximum() == 0:
        assert (
            dialog.scroll_area.verticalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        scrollbar.setValue(20)
        dialog._sync_scroll_policy()
        assert scrollbar.value() == 0
    else:
        assert (
            dialog.scroll_area.verticalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )


def test_load_labels_many_file_rows_use_compact_source_context(qtbot):
    label_files = [f"/tmp/source/labels/A{index:02d}T.mat" for index in range(1, 9)]
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": label_files,
        },
        preview={
            "summary": "Found 1 EEG file(s) and 8 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_file,
                    "name": Path(label_file).name,
                    "source_kind": "auto",
                    "source_location": "/tmp/source/labels",
                }
                for label_file in label_files
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    rows = _visible_source_rows(dialog)
    details = [row.findChild(QLabel, "DataImportSourceDetail") for row in rows]

    assert len(rows) == 8
    assert all(row.property("dense") is True for row in rows)
    assert all(detail is not None for detail in details)
    assert all(detail.wordWrap() is False for detail in details if detail is not None)
    assert all(
        detail.text() == "Detected nearby · labels"
        for detail in details
        if detail is not None
    )
    assert "/tmp/source/labels" not in _visible_step_text(dialog, "Load Labels")
    assert all(
        detail.toolTip() == "Found in folder: /tmp/source/labels"
        for detail in details
        if detail is not None
    )


def test_long_bids_label_filenames_keep_remove_and_load_controls_reachable(qtbot):
    names = [f"{'session' * 18}{index}_events.tsv" for index in range(8)]
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_kind": "bids", "bids": {"is_bids": True}},
        preview={
            "label_carrier_preview": [
                {"name": name, "path": f"/data/{name}", "format": "BIDS events"}
                for name in names
            ]
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(740, 480)
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)
    viewport = dialog.scroll_area.viewport()
    assert viewport.rect().contains(
        dialog.skip_labels_btn.mapTo(viewport, dialog.skip_labels_btn.rect().center())
    )
    row = _visible_source_rows(dialog)[-1]
    dialog.scroll_area.ensureWidgetVisible(row)
    title = row.findChild(QLabel, "DataImportSourceTitle")
    remove = row.findChild(QPushButton)
    assert title.toolTip() == title.accessibleName() == names[-1]
    assert "…" in title.text()
    assert viewport.rect().contains(remove.mapTo(viewport, remove.rect().bottomRight()))


def test_cancelled_revalidation_restores_staged_external_label_draft(qtbot):
    eeg = "/tmp/A01T.gdf"
    label = "/tmp/A01T.csv"
    carrier_choices = {
        "target_file": Path(eeg).name,
        "label_field": "classlabel",
        "anchor": "event_id",
        "granularity": "trial",
        "role": "class cue labels",
        "placement_method": "event_code",
    }
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": eeg,
            "eeg_files": [eeg],
            "label_carriers": [label],
        },
        preview={
            "metadata_preview": [
                {
                    "file": Path(eeg).name,
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "", "decision": "safe"},
                }
            ],
            "label_carrier_preview": [
                {
                    "path": label,
                    "name": Path(label).name,
                    "format": "CSV",
                    "label_candidates": ["classlabel"],
                    "event_code_candidates": ["event_id"],
                }
            ],
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Match Labels",
                    issue="Label placement needs review.",
                    severity="blocked",
                )
            ],
        ),
        initial_step="Review and Import",
        choices={"label_carrier_choices": {label: carrier_choices}},
    )
    dialog.show()
    qtbot.wait(0)

    assert dialog._eeg_label_widgets[Path(eeg).name].currentData() == label
    assert dialog.placement_method_buttons["event_code"].isChecked()
    restored = dialog.get_result()["choices"]["label_carrier_choices"][label]
    for key, value in carrier_choices.items():
        if key == "target_file":
            continue
        assert restored[key] == value
    assert dialog.apply_button.isEnabled()
    assert not dialog.review_actions_panel.isVisibleTo(dialog)


def test_data_interpretation_preview_dialog_records_attached_label_folder(
    qtbot,
    monkeypatch,
):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
        },
        preview={"summary": "Found 1 EEG file(s)."},
        validation_decision={"decision": "safe"},
    )
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getExistingDirectory",
        lambda *_args, **_kwargs: "/tmp/external-labels",
    )

    dialog.add_label_folder_btn.click()

    result = dialog.get_result()
    assert result["label_sources"] == ["/tmp/external-labels"]
    assert result["label_sources_changed"] is True
    assert "external-labels" in _group_text(dialog, "Load Labels")
    assert dialog.label_sources_label.isHidden()


def _external_label_folder(qtbot, count):
    folder = "/tmp/external-labels"
    eeg_paths = [f"/tmp/source/A{index:02}T.gdf" for index in range(1, count + 1)]
    paths = [f"{folder}/{Path(eeg).stem}.mat" for eeg in eeg_paths]
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": eeg_paths,
            "label_sources": [folder],
            "label_source_folders": [folder],
            "label_carriers": paths,
        },
        preview={
            "label_carrier_preview": [
                {
                    "name": Path(path).name,
                    "path": path,
                    "format": "MAT",
                    "source_kind": "user_added",
                    "source_location": folder,
                    "selected_label_field": "classlabel",
                    "selected_anchor": "768",
                }
                for path in paths
            ]
        },
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)
    return dialog, paths


@pytest.mark.parametrize("count", [0, 2])
def test_remove_folder_scope_removes_all_its_visible_labels(qtbot, count):
    dialog, paths = _external_label_folder(qtbot, count)
    label = "Label source: /tmp/external-labels"
    assert _source_scope_texts(dialog) == [label]
    assert "Loaded folder" not in _visible_step_text(dialog, "Load Labels").splitlines()
    assert _source_scope_button_texts(dialog) == ["Remove all from this folder"]
    assert _source_row_button_texts(dialog) == ["Remove file"] * count
    _click_source_scope_button(dialog, label)
    result = dialog.get_result()
    assert result["label_sources"] == []
    assert result["label_sources_changed"]
    assert result["choices"].get("excluded_label_carriers", []) == paths
    assert "external-labels" not in _visible_step_text(dialog, "Load Labels")
    _show_step(dialog, "Match Labels")
    assert not _pairing_label_names(dialog)


def test_removing_last_file_then_restoring_only_that_file(qtbot, monkeypatch):
    dialog, [path] = _external_label_folder(qtbot, 1)
    _click_source_row_button(dialog, "A01T.mat", "Remove file")
    qtbot.waitUntil(lambda: not _source_row_titles(dialog))
    assert not _source_scope_texts(dialog)
    result = dialog.get_result()
    assert result["label_sources"] == []
    assert result["label_sources_changed"]
    assert result["choices"]["excluded_label_carriers"] == [path]
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getOpenFileNames",
        lambda *_args, **_kwargs: ([path], ""),
    )
    dialog.add_label_file_btn.click()
    qtbot.waitUntil(lambda: "A01T.mat" in _visible_step_text(dialog, "Load Labels"))
    result = dialog.get_result()
    assert result["label_sources"] == [path]
    assert result["label_sources_changed"]
    assert "excluded_label_carriers" not in result["choices"]
    assert _visible_step_text(dialog, "Load Labels").splitlines().count("A01T.mat") == 1
    assert not _source_scope_texts(dialog)
    _show_step(dialog, "Match Labels")
    assert "A01T.mat" in _pairing_label_names(dialog)


def test_load_labels_step_keeps_custom_fallback_out_of_first_layer(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={"summary": "Found 1 EEG file(s)."},
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Load Labels")
    assert "Load label file" not in visible_text
    assert "Custom label format?" not in visible_text
    assert "XBrainLab label table" not in visible_text
    assert "Required: label" not in visible_text
    assert "event_code" not in visible_text
    assert "Python file" not in visible_text
    assert "custom parser" not in visible_text


def test_load_labels_does_not_show_missing_external_source_for_internal_events(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": [],
        },
        preview={
            "event_roles": {"internal_events": "event role candidates"},
            "internal_event_preview": {
                "candidate_label_events": [
                    {"event_code": "769", "event_count": 12},
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    assert "No nearby label/event source detected." not in _visible_step_text(
        dialog,
        "Load Labels",
    )


def test_converted_label_table_dialog_shows_required_format(qtbot):
    dialog = _ConvertedLabelTableDialog(parent=None)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(0)

    visible_text = "\n".join(
        label.text()
        for label in dialog.findChildren(QLabel)
        if label.text().strip() and label.isVisibleTo(dialog)
    )
    assert "XBrainLab label table" in visible_text
    assert "which values are labels" in visible_text
    assert "One row per label" in visible_text
    assert "Column named label" in visible_text
    assert "One placement column" in visible_text
    assert "Choose the placement that matches your file" in visible_text
    assert "event_code,label" in visible_text
    assert "onset_seconds,label" in visible_text
    assert "sample,label" in visible_text
    assert "onset_seconds,duration_seconds,label" in visible_text
    assert "Example: labels follow EEG event codes" in visible_text
    assert "769,left_hand" in visible_text
    assert "Example: labels have timestamps" in visible_text
    assert "12.50,left_hand" in visible_text
    button_texts = [button.text() for button in dialog.findChildren(QPushButton)]
    assert "Close" in button_texts
    assert "Choose CSV/TSV table" not in button_texts


def test_load_labels_step_can_restore_removed_auto_detected_label_carrier(
    qtbot,
    monkeypatch,
):
    auto_label = "/tmp/source/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(auto_label),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": auto_label,
                    "name": "A01T.mat",
                    "source_kind": "auto_discovered",
                    "source_location": "/tmp/source/labels",
                    "selected_label_field": "classlabel",
                    "selected_anchor": "768",
                    "placement_method": "eeg_event_order",
                }
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    remove_buttons = [
        button
        for button in dialog.findChildren(QPushButton)
        if button.text() == "Remove file"
    ]
    assert len(remove_buttons) == 1
    remove_buttons[0].click()
    qtbot.wait(0)
    assert "A01T.mat" not in _visible_step_text(dialog, "Load Labels")

    assert dialog.get_result()["choices"]["excluded_label_carriers"] == [auto_label]
    assert dialog.label_sources_label.text() == "Removed label file."
    _show_step(dialog, "Match Labels")
    assert "A01T.mat" not in _pairing_label_names(dialog)
    _show_step(dialog, "Load Labels")

    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getOpenFileNames",
        lambda *_args, **_kwargs: ([auto_label], ""),
    )
    dialog.add_label_file_btn.click()
    qtbot.waitUntil(
        lambda: "A01T.mat" in _visible_step_text(dialog, "Load Labels"),
        timeout=1000,
    )

    assert "label_sources_changed" not in dialog.get_result()
    assert "excluded_label_carriers" not in dialog.get_result()["choices"]
    visible_lines = _visible_step_text(dialog, "Load Labels").splitlines()
    assert visible_lines.count("A01T.mat") == 1
    _show_step(dialog, "Match Labels")
    assert "A01T.mat" in _pairing_label_names(dialog)


def test_load_labels_step_hides_file_source_when_carrier_row_exists(qtbot):
    label_file = "/tmp/external-labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_sources": [label_file],
            "label_carriers": [label_file],
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_file,
                    "name": "A01T.mat",
                    "source_kind": "user_added",
                    "source_location": label_file,
                }
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    visible_lines = _visible_step_text(dialog, "Load Labels").splitlines()
    assert visible_lines.count("A01T.mat") == 1
    assert not any(line.startswith("File path:") for line in visible_lines)


def test_removing_one_carrier_preserves_remaining_folder_and_manual_pair(qtbot):
    dialog, label_files = _external_label_folder(qtbot, 3)
    _show_step(dialog, "Match Labels")
    target = "A02T.gdf"
    selector = dialog._eeg_label_widgets[target]
    selector.setCurrentIndex(selector.findData(label_files[0]))
    _show_step(dialog, "Load Labels")
    assert _source_row_button_texts(dialog) == [
        "Remove file",
        "Remove file",
        "Remove file",
    ]
    assert _source_scope_button_texts(dialog) == ["Remove all from this folder"]

    _click_source_row_button(dialog, "A02T.mat", "Remove file")
    qtbot.waitUntil(
        lambda: "A01T.mat" in _visible_step_text(dialog, "Load Labels"),
        timeout=1000,
    )

    result = dialog.get_result()
    assert result["choices"]["excluded_label_carriers"] == [label_files[1]]
    visible_text = _visible_step_text(dialog, "Load Labels")
    assert "A01T.mat" in visible_text
    assert "A02T.mat" not in visible_text
    assert "A03T.mat" in visible_text
    assert "Label source: /tmp/external-labels" in visible_text
    _show_step(dialog, "Match Labels")
    tree_text = _pairing_label_names(dialog)
    assert "A01T.mat" in tree_text
    assert "A02T.mat" not in tree_text
    assert "A03T.mat" in tree_text
    assert dialog._eeg_label_widgets[target].currentData() == label_files[0]
    persisted = dialog.get_result()["choices"]["label_carrier_choices"]
    assert persisted[label_files[0]]["target_file"] == target


def test_load_labels_step_replaces_stale_button_after_reload(qtbot, monkeypatch):
    label_file = "/tmp/source/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_file),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_file,
                    "name": "A01T.mat",
                    "source_kind": "auto",
                    "source_location": "/tmp/source/labels",
                }
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    _click_source_row_button(dialog, "A01T.mat", "Remove file")
    qtbot.wait(0)
    assert "A01T.mat" not in _visible_step_text(dialog, "Load Labels")

    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getOpenFileNames",
        lambda *_args, **_kwargs: ([label_file], ""),
    )
    dialog.add_label_file_btn.click()
    qtbot.waitUntil(
        lambda: "A01T.mat" in _visible_step_text(dialog, "Load Labels"),
        timeout=1000,
    )

    remove_buttons = [
        button
        for button in dialog.findChildren(QPushButton)
        if button.text() == "Remove file"
    ]
    assert len(remove_buttons) == 1
    remove_buttons[0].click()
    qtbot.waitUntil(
        lambda: "A01T.mat" not in _visible_step_text(dialog, "Load Labels"),
        timeout=1000,
    )


@pytest.mark.parametrize("name", ["labels", "session.tsv"])
def test_folder_scope_survives_rescan_and_excludes_only_its_files(
    qtbot, monkeypatch, tmp_path, name
):
    from XBrainLab.backend.load_data.scan import scan_source_path

    eeg = tmp_path / "study" / "A01T.gdf"
    eeg.parent.mkdir()
    eeg.touch()
    folder = tmp_path / name
    folder.mkdir()
    nested = folder / "nested"
    nested.mkdir()
    labels = [folder / "one.tsv", nested / "two.tsv"]
    if name == "session.tsv":
        labels.extend(folder / f"extra-{i}.tsv" for i in range(5))
    outside = tmp_path / "other.tsv"
    for path in [*labels, outside]:
        path.write_text("onset\ttrial_type\n0.0\tleft\n", encoding="utf-8")

    def review(sources):
        scan = scan_source_path(
            scan_id="scan-test",
            source_path=str(eeg),
            label_sources=sources,
        )
        return _make_dialog(
            qtbot,
            scan_result=scan.to_dict(),
            preview={},
            validation_decision={"decision": "safe"},
        )

    dialog = review([str(outside)])
    dialog.show()
    _show_step(dialog, "Load Labels")
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getExistingDirectory",
        lambda *_args: str(folder),
    )
    dialog.add_label_folder_btn.click()
    qtbot.waitUntil(lambda: bool(_source_scope_button_texts(dialog)))
    dialog.next_button.click()
    assert dialog.result() == QDialog.DialogCode.Accepted
    result = dialog.get_result()
    assert result["label_sources_changed"] is True
    assert result["resume_step"] == "Review Metadata"

    reopened = review(result["label_sources"])
    reopened.show()
    _show_step(reopened, "Load Labels")
    qtbot.wait(0)
    assert _source_scope_button_texts(reopened) == ["Remove all from this folder"]
    details = [
        label
        for label in reopened.findChildren(QLabel, "DataImportSourceDetail")
        if label.toolTip() == f"Added from folder: {folder}"
    ]
    assert len(details) == len(labels)
    expected = f"Loaded · {name}" if len(labels) > 6 else f"Added from folder: {folder}"
    assert all(label.text() == expected for label in details)
    remove_folder = next(
        button
        for button in reopened.findChildren(QPushButton)
        if button.text() == "Remove all from this folder"
    )
    remove_folder.click()
    assert reopened.get_result()["label_sources"] == [str(outside)]
    assert set(reopened.get_result()["choices"]["excluded_label_carriers"]) == {
        str(path) for path in labels
    }
    reopened.add_label_folder_btn.click()
    assert "excluded_label_carriers" not in reopened.get_result()["choices"]
    assert "label_sources_changed" not in reopened.get_result()


def test_data_interpretation_preview_dialog_rejects_duplicate_label_sources(
    qtbot,
    monkeypatch,
):
    auto_label = "/tmp/source/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(auto_label),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": auto_label,
                    "name": "A01T.mat",
                    "source_kind": "auto",
                    "source_location": "/tmp/source/labels",
                }
            ],
        },
        validation_decision={"decision": "safe"},
    )
    _show_step(dialog, "Load Labels")
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getOpenFileNames",
        lambda *_args, **_kwargs: ([auto_label], ""),
    )

    before_rows = len(
        dialog.label_source_rows_widget.findChildren(QFrame, "DataImportSourceRow")
    )
    dialog.add_label_file_btn.click()
    after_rows = len(
        dialog.label_source_rows_widget.findChildren(QFrame, "DataImportSourceRow")
    )

    assert before_rows == after_rows == 1
    assert "label_sources" not in dialog.get_result()
    assert "Already included" in dialog.label_sources_label.text()


def test_label_source_identity_does_not_resolve_the_filesystem(monkeypatch):
    from XBrainLab.ui.dialogs.dataset.wizard_state import LabelSourceState

    def unexpected_resolve(*_args, **_kwargs):
        raise AssertionError("UI label-source identity must not resolve the filesystem")

    monkeypatch.setattr(Path, "resolve", unexpected_resolve)
    state = LabelSourceState.from_review(
        {"label_sources": [r"D:\datasets\labels", "/mnt/d/datasets/labels/A01T.mat"]},
        {},
        {},
    )
    assert state.add_source(r"d:\DATASETS\labels\A01T.mat") == "duplicate"
    assert state.add_source("/mnt/d/datasets/labels/A01T.mat/") == "duplicate"


def test_data_interpretation_preview_dialog_rejects_duplicate_label_folder(
    qtbot,
    monkeypatch,
):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan("/tmp/source/labels/A01T.mat"),
        preview={"summary": "Found 1 EEG file(s)."},
        validation_decision={"decision": "safe"},
    )
    _show_step(dialog, "Load Labels")
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getExistingDirectory",
        lambda *_args, **_kwargs: "/tmp/source/labels",
    )

    dialog.add_label_folder_btn.click()

    assert "label_sources" not in dialog.get_result()
    assert "Already included" in dialog.label_sources_label.text()


@pytest.mark.parametrize("skip_labels", [False, True])
def test_data_interpretation_preview_dialog_add_label_folder_requests_rescan(
    qtbot,
    monkeypatch,
    skip_labels,
):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
            "label_carriers": ["/tmp/labels/sub-01_task-mi_events.tsv"],
        },
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "sub-01_task-mi_raw.fif",
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "1", "decision": "safe"},
                },
            ],
            "label_carrier_preview": [
                {
                    "path": "/tmp/labels/sub-01_task-mi_events.tsv",
                    "name": "sub-01_task-mi_events.tsv",
                    "format": "TSV",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                    "role": "class cue labels",
                    "source_kind": "user_added",
                    "source_location": "/tmp/labels",
                },
            ],
            "action_items": [
                {
                    "target_step": "Review Metadata",
                    "issue": "Confirm session metadata.",
                    "impact": "Session labels affect split and traceability.",
                    "next_action": "Review Metadata",
                    "severity": "needs_confirmation",
                }
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getExistingDirectory",
        lambda *_args, **_kwargs: "/tmp/external-labels",
    )

    assert _visible_group_titles_after_show(qtbot, dialog) == ["Choose EEG Data"]
    dialog.next_button.click()
    qtbot.wait(0)
    assert _visible_group_titles(dialog) == ["Load Labels"]

    dialog.add_label_folder_btn.click()
    assert "external-labels" in _group_text(dialog, "Load Labels")

    button = dialog.skip_labels_btn if skip_labels else dialog.next_button
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    qtbot.wait(0)
    assert dialog.result() == QDialog.DialogCode.Accepted

    result = dialog.get_result()
    assert result["label_sources"] == ["/tmp/external-labels"]
    assert result["label_sources_changed"] is True
    assert result["resume_step"] == "Review Metadata"
    assert result["choices"].get("skip_labels", False) is skip_labels


def test_data_interpretation_preview_dialog_skip_labels_marks_choice(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
        },
        preview={"summary": "Found 1 EEG file(s)."},
        validation_decision={"decision": "safe"},
    )

    dialog.show()
    dialog.next_button.click()
    assert _visible_group_titles(dialog) == ["Load Labels"]
    qtbot.mouseClick(dialog.skip_labels_btn, Qt.MouseButton.LeftButton)
    assert _visible_group_titles(dialog) == ["Review Metadata"]
    qtbot.mouseClick(dialog.back_button, Qt.MouseButton.LeftButton)
    assert _visible_group_titles(dialog) == ["Load Labels"]

    result = dialog.get_result()
    assert result["choices"]["skip_labels"] is True
    assert "label_carrier" not in result["choices"]
    assert "label_carrier_choices" not in result["choices"]
    assert "Skipped" in dialog.label_sources_label.text()
    assert dialog._review_label_source_text() == "Labels explicitly skipped"
    assert (
        "Supervised epoching and training are unavailable"
        in dialog._review_label_placement_text()
    )

    assert dialog.skip_labels_btn.text() == "Use labels"
    qtbot.mouseClick(dialog.skip_labels_btn, Qt.MouseButton.LeftButton)
    assert _visible_group_titles(dialog) == ["Load Labels"]
    assert not dialog.get_result()["choices"].get("skip_labels")
    assert not dialog.label_sources_label.isVisible()
    assert dialog.skip_labels_btn.text() == "Continue without labels"


@pytest.mark.parametrize(
    ("target", "already_skipped", "can_recheck"),
    [
        ("Load Labels", False, True),
        ("Match Labels", False, True),
        ("Review Metadata", False, False),
        ("Choose EEG Data", False, False),
        ("Match Labels", True, False),
    ],
)
def test_skip_labels_only_rechecks_new_label_edits(
    qtbot, target, already_skipped, can_recheck
):
    """Skipping labels cannot bypass unrelated or already-revalidated blockers."""
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "bids": {"is_bids": True},
            "eeg_files": ["/tmp/source/sub-01_task-mi_eeg.vhdr"],
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step=target, issue="Needs review.", severity="blocked"
                )
            ],
        ),
        choices={"skip_labels": True} if already_skipped else {},
    )
    _show_step(dialog, "Load Labels")
    if already_skipped:
        assert dialog.skip_labels_btn.text() == "Use labels"
        dialog.next_button.click()
    else:
        dialog.skip_labels_btn.click()
    assert dialog.get_result()["choices"]["skip_labels"] is True
    assert dialog._edited_choices_can_resolve_blocker() is can_recheck
    assert dialog.decision == "blocked"
    assert not dialog.get_result()["confirmed"]
    if already_skipped:
        dialog.back_button.click()
        dialog.skip_labels_btn.click()
        assert dialog.get_result()["choices"]["skip_labels"] is False


def test_match_labels_selecting_source_after_skip_clears_skip_choice(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "internal_event_preview": {
                "pattern_status": "Shared event pattern detected",
                "candidate_label_events": [
                    {
                        "event_code": "769",
                        "use_as": "Class label",
                        "event_count": 72,
                        "coverage": "1/1 files",
                        "evidence": "Repeated count",
                    }
                ],
                "not_used_events": [],
            },
        },
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    dialog.skip_labels_btn.click()
    qtbot.wait(0)
    assert dialog.get_result()["choices"]["skip_labels"] is True

    _show_step(dialog, "Match Labels")
    qtbot.wait(0)
    internal_index = dialog.label_source_mode_combo.findData("internal_events")
    dialog.label_source_mode_combo.setCurrentIndex(internal_index)
    dialog.label_source_mode_combo.activated.emit(internal_index)
    qtbot.wait(0)

    result = dialog.get_result()
    assert "skip_labels" not in result["choices"]
    assert result["choices"]["label_carrier"] == "embedded_events"


def test_dialog_rehydrates_skip_exclusions_and_embedded_source_choices(qtbot):
    label_path = "/tmp/source/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "label_carrier_preview": [],
            "internal_event_preview": {
                "candidate_label_events": [
                    {
                        "event_code": "769",
                        "use_as": "Class label",
                        "event_count": 72,
                        "coverage": "1/1 files",
                        "evidence": "Repeated count",
                    }
                ],
                "not_used_events": [],
            },
        },
        validation_decision={"decision": "safe"},
        choices={
            "skip_labels": True,
            "excluded_label_carriers": [label_path],
            "label_carrier": "embedded_events",
        },
    )

    assert dialog._label_sources.skip_labels is True
    assert dialog._label_sources.excluded_carriers == [label_path]
    assert dialog.label_source_mode_combo.currentData() == "internal_events"
    assert not _pairing_label_names(dialog)


def test_explicit_empty_label_carrier_preview_does_not_restore_scan_carriers(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan("/tmp/source/labels/A01T.mat"),
        preview={"label_carrier_preview": []},
        validation_decision={"decision": "safe"},
    )
    assert not _pairing_label_names(dialog)
    assert dialog.label_source_mode_combo.currentData() == "internal_events"


def test_load_labels_duplicate_source_after_skip_reenables_existing_labels(
    qtbot,
    monkeypatch,
):
    auto_label = "/tmp/source/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(auto_label),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": auto_label,
                    "name": "A01T.mat",
                    "source_kind": "auto",
                    "source_location": "/tmp/source/labels",
                    "selected_label_field": "classlabel",
                    "selected_anchor": "768",
                    "placement_method": "eeg_event",
                }
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    dialog.skip_labels_btn.click()
    qtbot.wait(0)
    assert dialog.get_result()["choices"]["skip_labels"] is True

    dialog.back_button.click()
    assert _visible_group_titles(dialog) == ["Load Labels"]
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getOpenFileNames",
        lambda *_args, **_kwargs: ([auto_label], ""),
    )
    dialog.add_label_file_btn.click()
    qtbot.wait(0)

    result = dialog.get_result()
    assert "skip_labels" not in result["choices"]
    assert "Already included" in dialog.label_sources_label.text()
    qtbot.waitUntil(
        lambda: _visible_step_text(dialog, "Load Labels").splitlines().count("A01T.mat")
        == 1,
        timeout=1000,
    )
    assert _visible_step_text(dialog, "Load Labels").splitlines().count("A01T.mat") == 1
    _show_step(dialog, "Match Labels")
    assert dialog.label_source_mode_combo.currentData() == "loaded_label_files"
    assert "A01T.mat" in _pairing_label_names(dialog)


def test_reselect_external_file_after_validated_skip_reopens_label_review(
    qtbot, monkeypatch
):
    source = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "eeg_files": ["/tmp/data/A01T.gdf"],
            "label_sources": [source],
            "label_carriers": [],
        },
        preview={"label_carrier_preview": []},
        validation_decision={"decision": "safe"},
        choices={"skip_labels": True},
        initial_step="Load Labels",
    )
    dialog.show()
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog.QFileDialog.getOpenFileNames",
        lambda *_args, **_kwargs: ([source], ""),
    )
    qtbot.mouseClick(dialog.add_label_file_btn, Qt.MouseButton.LeftButton)
    assert dialog.result() == QDialog.DialogCode.Accepted
    result = dialog.get_result()
    assert result.get("resume_step") == "Load Labels"
    assert result["choices"] == {"skip_labels": False}
    assert "label_sources_changed" not in result


def test_attach_labels_buttons_use_clear_action_hierarchy(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_raw.fif"],
        },
        preview={"summary": "Found 1 EEG file(s)."},
        validation_decision={"decision": "safe"},
    )

    assert dialog.add_label_file_btn.objectName() == "DataImportToolButton"
    assert dialog.add_label_folder_btn.objectName() == "DataImportToolButton"
    assert dialog.skip_labels_btn.objectName() == "DataImportTertiaryButton"
    assert "supervised workflows" in dialog.skip_labels_btn.toolTip()


def test_load_labels_removing_bids_events_refreshes_active_bids_state(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_run-01_raw.fif"],
            "label_carriers": [events_path],
            "bids": {
                "is_bids": True,
                "subjects": ["01"],
                "tasks": ["mi"],
                "runs": ["01"],
                "events_files": [events_path],
            },
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_run-01_events.tsv",
                    "format": "BIDS events",
                    "bids_event_columns": ["onset", "duration", "trial_type"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "trial",
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    qtbot.wait(0)

    assert dialog._has_bids_events()
    assert dialog.skip_labels_btn.isVisibleTo(dialog)
    assert not dialog.add_label_file_btn.isVisibleTo(dialog)
    assert not dialog.add_label_folder_btn.isVisibleTo(dialog)

    _click_source_row_button(
        dialog,
        "sub-01_task-mi_run-01_events.tsv",
        "Remove file",
    )
    qtbot.wait(0)

    assert not dialog._has_bids_events()
    assert _visible_group_titles(dialog) == ["Load Labels"]
    assert not dialog.get_result()["choices"].get("skip_labels")
    assert dialog.skip_labels_btn.isVisibleTo(dialog)
    assert not dialog.add_label_file_btn.isVisibleTo(dialog)
    assert not dialog.add_label_folder_btn.isVisibleTo(dialog)
    assert "BIDS events.tsv" in _visible_step_text(dialog, "Load Labels")
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)
    assert not hasattr(dialog, "bids_event_review_card")
    assert dialog.get_result()["choices"]["excluded_label_carriers"] == [events_path]


def test_data_interpretation_preview_dialog_shows_label_carrier_matches(qtbot):
    events_1 = "/tmp/source/sub-01_task-mi_run-1_events.tsv"
    events_2 = "/tmp/source/sub-01_task-mi_run-2_events.tsv"
    generic_events = "/tmp/source/events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [
                "/tmp/source/sub-01_task-mi_run-1_raw.fif",
                "/tmp/source/sub-01_task-mi_run-2_raw.fif",
            ],
            "label_carriers": [events_1, events_2, generic_events],
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": events_1,
                    "name": "sub-01_task-mi_run-1_events.tsv",
                    "format": "BIDS events",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                },
                {
                    "path": events_2,
                    "name": "sub-01_task-mi_run-2_events.tsv",
                    "format": "BIDS events",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                },
                {
                    "path": generic_events,
                    "name": "events.tsv",
                    "format": "BIDS events",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    assert {
        eeg: combo.currentData() for eeg, combo in dialog._eeg_label_widgets.items()
    } == {
        "sub-01_task-mi_run-1_raw.fif": events_1,
        "sub-01_task-mi_run-2_raw.fif": events_2,
    }
    assert "events.tsv" in _pairing_label_names(dialog)


def test_data_interpretation_preview_dialog_returns_manual_label_target_mapping(qtbot):
    generic_events = "/tmp/source/events.tsv"
    target_name = "sub-01_task-mi_run-2_raw.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [
                "/tmp/source/sub-01_task-mi_run-1_raw.fif",
                f"/tmp/source/{target_name}",
            ],
            "label_carriers": [generic_events],
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": generic_events,
                    "name": "events.tsv",
                    "format": "BIDS events",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                },
            ],
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": (
                        "Label carrier pairing is incomplete: 0/2 selected EEG "
                        "files are paired."
                    ),
                    "impact": "Every selected EEG file needs a label carrier.",
                    "next_action": "Go to Label Alignment.",
                    "severity": "blocked",
                }
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    visible_selector = dialog._eeg_label_widgets[target_name]
    assert [
        visible_selector.itemText(index) for index in range(visible_selector.count())
    ] == [
        "Choose label file",
        "events.tsv",
    ]

    visible_selector.setCurrentIndex(visible_selector.findData(generic_events))
    assert "1/2 EEG files paired" in dialog.pairing_status_label.text()

    _show_step(dialog, "Review and Import")
    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Label placement" in review_text
    assert "Needs review" in review_text
    assert "1/2 EEG files paired" in review_text
    assert "1 need label" in review_text
    assert "0/2 selected EEG files are paired" not in review_text
    assert "0/2 EEG files paired" not in review_text
    assert not dialog.apply_button.isEnabled()

    result = dialog.get_result()

    assert result["choices"]["label_carrier_choices"] == {
        generic_events: {
            "target_file": target_name,
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "placement_method": "time_field",
            "granularity": "trial",
            "role": "external labels",
        }
    }


def _visible_source_rows(dialog) -> list[QFrame]:
    panel = dialog.step_stack.widget(dialog._step_titles.index("Load Labels"))
    return [
        row
        for row in dialog.label_source_rows_widget.findChildren(
            QFrame,
            "DataImportSourceRow",
        )
        if row.isVisibleTo(panel)
    ]


def _visible_source_scope_rows(dialog) -> list[QFrame]:
    panel = dialog.step_stack.widget(dialog._step_titles.index("Load Labels"))
    return [
        row
        for row in dialog.label_source_rows_widget.findChildren(
            QFrame,
            "DataImportSourceScopeRow",
        )
        if row.isVisibleTo(panel)
    ]


def _source_row_button_texts(dialog) -> list[str]:
    result: list[str] = []
    for row in _visible_source_rows(dialog):
        buttons = row.findChildren(QPushButton)
        assert len(buttons) == 1
        result.append(buttons[0].text())
    return result


def _source_scope_button_texts(dialog) -> list[str]:
    result: list[str] = []
    for row in _visible_source_scope_rows(dialog):
        buttons = row.findChildren(QPushButton)
        assert len(buttons) == 1
        result.append(buttons[0].text())
    return result


def _source_row_titles(dialog) -> list[str]:
    result: list[str] = []
    for row in _visible_source_rows(dialog):
        labels = [label.text() for label in row.findChildren(QLabel)]
        assert labels
        result.append(labels[0])
    return result


def _source_scope_texts(dialog) -> list[str]:
    result: list[str] = []
    for row in _visible_source_scope_rows(dialog):
        labels = [label.text() for label in row.findChildren(QLabel)]
        assert labels
        result.append(labels[0])
    return result


def _click_source_row_button(dialog, title: str, button_text: str) -> None:
    for row in _visible_source_rows(dialog):
        labels = [label.text() for label in row.findChildren(QLabel)]
        if title not in labels:
            continue
        for button in row.findChildren(QPushButton):
            if button.text() == button_text:
                button.click()
                return
    raise AssertionError(f"No {button_text!r} button found for source row {title!r}")


def _click_source_scope_button(dialog, text: str) -> None:
    for row in _visible_source_scope_rows(dialog):
        labels = [label.text() for label in row.findChildren(QLabel)]
        if text not in labels:
            continue
        buttons = row.findChildren(QPushButton)
        assert len(buttons) == 1
        buttons[0].click()
        return
    raise AssertionError(f"No source scope button found for {text!r}")


def _visible_group_titles_after_show(qtbot, dialog) -> list[str]:
    dialog.resize(960, 640)
    dialog.show()
    qtbot.wait(0)
    return _visible_group_titles(dialog)
