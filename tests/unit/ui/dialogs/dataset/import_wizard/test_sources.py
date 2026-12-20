"""Selecting, excluding and restoring label files and folders."""

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QLabel,
    QPushButton,
)

from .controls import (
    _choose_file,
    _click_source_row_button,
    _gdf_scan,
    _group_text,
    _make_dialog,
    _nearby_labels,
    _open_labels,
    _pairing_label_names,
    _show_step,
    _unlabelled_recording,
    _visible_source_rows,
    _visible_step_text,
)


def _remove_only_file(dialog):
    [remove] = [
        button
        for button in dialog.findChildren(QPushButton)
        if button.text() == "Remove file"
    ]
    remove.click()


def test_load_labels_step_does_not_hidden_scroll_when_content_fits(qtbot):
    dialog = _nearby_labels(qtbot, 3)
    dialog.resize(1040, 760)
    _open_labels(qtbot, dialog)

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
    dialog = _nearby_labels(qtbot, 8)
    dialog.resize(1040, 760)
    _open_labels(qtbot, dialog)

    rows = _visible_source_rows(dialog)
    assert len(rows) == 8
    for row in rows:
        assert row.property("dense") is True
        detail = row.findChild(QLabel, "DataImportSourceDetail")
        assert detail is not None and not detail.wordWrap()
        assert detail.text() == "Detected nearby · labels"
        assert detail.toolTip() == "Found in folder: /tmp/source/labels"
    assert "/tmp/source/labels" not in _visible_step_text(dialog, "Load Labels")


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
        decision="safe",
    )
    dialog.resize(740, 480)
    _open_labels(qtbot, dialog)
    viewport = dialog.scroll_area.viewport()
    assert viewport is not None
    assert viewport.rect().contains(
        dialog.labels.skip_labels_btn.mapTo(
            viewport, dialog.labels.skip_labels_btn.rect().center()
        )
    )
    row = _visible_source_rows(dialog)[-1]
    dialog.scroll_area.ensureWidgetVisible(row)
    title = row.findChild(QLabel, "DataImportSourceTitle")
    remove = row.findChild(QPushButton)
    assert title.toolTip() == title.accessibleName() == names[-1]
    assert "…" in title.text()
    assert viewport.rect().contains(remove.mapTo(viewport, remove.rect().bottomRight()))


def test_data_interpretation_preview_dialog_records_attached_label_folder(
    qtbot,
    monkeypatch,
):
    dialog = _unlabelled_recording(qtbot)
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: "/tmp/external-labels",
    )

    dialog.labels.add_label_folder_btn.click()

    result = dialog.get_result()
    assert result["label_sources"] == ["/tmp/external-labels"]
    assert result["label_sources_changed"] is True
    assert "external-labels" in _group_text(dialog, "Load Labels")
    assert dialog.labels.label_sources_label.isHidden()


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
        decision="safe",
    )
    _open_labels(qtbot, dialog)
    return dialog, paths


@pytest.mark.parametrize("count", [0, 2])
def test_remove_folder_scope_removes_all_its_visible_labels(qtbot, count):
    dialog, paths = _external_label_folder(qtbot, count)
    label = "Label source: /tmp/external-labels"
    assert _source_row_titles(dialog, scope=True) == [label]
    assert "Loaded folder" not in _visible_step_text(dialog, "Load Labels").splitlines()
    assert _source_row_button_texts(dialog, scope=True) == [
        "Remove all from this folder"
    ]
    assert _source_row_button_texts(dialog) == ["Remove file"] * count
    _click_source_row_button(dialog, label, "Remove all from this folder", scope=True)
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
    assert not _source_row_titles(dialog, scope=True)
    result = dialog.get_result()
    assert result["label_sources"] == []
    assert result["label_sources_changed"]
    assert result["choices"]["excluded_label_carriers"] == [path]
    _choose_file(monkeypatch, path)
    dialog.labels.add_label_file_btn.click()
    qtbot.waitUntil(lambda: "A01T.mat" in _visible_step_text(dialog, "Load Labels"))
    result = dialog.get_result()
    assert result["label_sources"] == [path]
    assert result["label_sources_changed"]
    assert "excluded_label_carriers" not in result["choices"]
    assert _visible_step_text(dialog, "Load Labels").splitlines().count("A01T.mat") == 1
    assert not _source_row_titles(dialog, scope=True)
    _show_step(dialog, "Match Labels")
    assert "A01T.mat" in _pairing_label_names(dialog)


def test_load_labels_step_can_restore_removed_auto_detected_label_carrier(
    qtbot,
    monkeypatch,
):
    auto_label = "/tmp/source/labels/A01T.mat"
    dialog = _nearby_labels(
        qtbot,
        source_kind="auto_discovered",
        selected_label_field="classlabel",
        selected_anchor="768",
        placement_method="eeg_event_order",
    )
    _open_labels(qtbot, dialog)

    _remove_only_file(dialog)
    qtbot.wait(0)
    assert "A01T.mat" not in _visible_step_text(dialog, "Load Labels")

    assert dialog.get_result()["choices"]["excluded_label_carriers"] == [auto_label]
    assert dialog.labels.label_sources_label.text() == "Removed label file."
    _show_step(dialog, "Match Labels")
    assert "A01T.mat" not in _pairing_label_names(dialog)
    _show_step(dialog, "Load Labels")

    _choose_file(monkeypatch, auto_label)
    dialog.labels.add_label_file_btn.click()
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
            "label_carrier_preview": [
                {
                    "path": label_file,
                    "name": "A01T.mat",
                    "source_kind": "user_added",
                    "source_location": label_file,
                }
            ],
        },
        decision="safe",
    )
    _open_labels(qtbot, dialog)

    visible_lines = _visible_step_text(dialog, "Load Labels").splitlines()
    assert visible_lines.count("A01T.mat") == 1
    assert not any(line.startswith("File path:") for line in visible_lines)


def test_removing_one_carrier_preserves_remaining_folder_and_manual_pair(qtbot):
    dialog, label_files = _external_label_folder(qtbot, 3)
    _show_step(dialog, "Match Labels")
    target = "A02T.gdf"
    selector = dialog.match.pairing.selectors[target]
    selector.setCurrentIndex(selector.findData(label_files[0]))
    _show_step(dialog, "Load Labels")
    assert _source_row_button_texts(dialog) == [
        "Remove file",
        "Remove file",
        "Remove file",
    ]
    assert _source_row_button_texts(dialog, scope=True) == [
        "Remove all from this folder"
    ]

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
    assert dialog.match.pairing.selectors[target].currentData() == label_files[0]
    persisted = dialog.get_result()["choices"]["label_carrier_choices"]
    assert persisted[label_files[0]]["target_file"] == target


def test_load_labels_step_replaces_stale_button_after_reload(qtbot, monkeypatch):
    label_file = "/tmp/source/labels/A01T.mat"
    dialog = _nearby_labels(qtbot)
    _open_labels(qtbot, dialog)

    _click_source_row_button(dialog, "A01T.mat", "Remove file")
    qtbot.wait(0)
    assert "A01T.mat" not in _visible_step_text(dialog, "Load Labels")

    _choose_file(monkeypatch, label_file)
    dialog.labels.add_label_file_btn.click()
    qtbot.waitUntil(
        lambda: "A01T.mat" in _visible_step_text(dialog, "Load Labels"),
        timeout=1000,
    )

    _remove_only_file(dialog)
    qtbot.waitUntil(
        lambda: "A01T.mat" not in _visible_step_text(dialog, "Load Labels"),
        timeout=1000,
    )


@pytest.mark.parametrize("name", ["labels", "session.tsv"])
def test_folder_scope_survives_rescan_and_excludes_only_its_files(
    qtbot, monkeypatch, tmp_path, name
):
    from tests.unit.backend.load_data.interpretation_fixtures import scan_fixture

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
        scan = scan_fixture(
            scan_id="scan-test",
            source_path=str(eeg),
            label_sources=sources,
        )
        return _make_dialog(
            qtbot,
            scan_result=scan.to_dict(),
            preview={},
            decision="safe",
        )

    dialog = review([str(outside)])
    _show_step(dialog, "Load Labels", show=True)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(folder))
    dialog.labels.add_label_folder_btn.click()
    qtbot.waitUntil(lambda: bool(_source_row_button_texts(dialog, scope=True)))
    dialog.next_button.click()
    assert dialog.result() == QDialog.DialogCode.Accepted
    result = dialog.get_result()
    assert result["label_sources_changed"] is True
    assert result["resume_step"] == "Review Metadata"

    reopened = review(result["label_sources"])
    reopened.show()
    _show_step(reopened, "Load Labels")
    qtbot.wait(0)
    assert _source_row_button_texts(reopened, scope=True) == [
        "Remove all from this folder"
    ]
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
    reopened.labels.add_label_folder_btn.click()
    assert "excluded_label_carriers" not in reopened.get_result()["choices"]
    assert "label_sources_changed" not in reopened.get_result()


def test_data_interpretation_preview_dialog_rejects_duplicate_label_sources(
    qtbot,
    monkeypatch,
):
    auto_label = "/tmp/source/labels/A01T.mat"
    dialog = _nearby_labels(qtbot)
    _show_step(dialog, "Load Labels")
    _choose_file(monkeypatch, auto_label)

    before_rows = len(
        dialog.labels.label_source_rows_widget.findChildren(
            QFrame, "DataImportSourceRow"
        )
    )
    dialog.labels.add_label_file_btn.click()
    after_rows = len(
        dialog.labels.label_source_rows_widget.findChildren(
            QFrame, "DataImportSourceRow"
        )
    )

    assert before_rows == after_rows == 1
    assert "label_sources" not in dialog.get_result()
    assert "Already included" in dialog.labels.label_sources_label.text()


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
    assert state.add_sources([r"d:\DATASETS\labels\A01T.mat"]) == {"duplicate"}
    assert state.add_sources(["/mnt/d/datasets/labels/A01T.mat/"]) == {"duplicate"}


def test_label_source_batch_drops_only_the_previous_exclusion():
    from XBrainLab.ui.dialogs.dataset.wizard_state import LabelSourceState

    first = r"C:\data\run-1\labels.tsv"
    other = r"C:\data\run-2\labels.tsv"
    next_file = r"C:\data\run-3\labels.tsv"
    state = LabelSourceState.from_review(
        {
            "label_sources": [first, other],
            "label_carriers": [first, other],
            "label_carrier_sources": {first: first, other: other},
        },
        {},
        {},
    )
    assert state.remove_carrier(first)
    assert state.remove_carrier(other)
    alias = "c:/DATA/run-1/labels.tsv"
    assert state.add_sources([alias, first, next_file]) == {
        "restored",
        "duplicate",
        "added",
    }
    assert state.extra_sources == [first, next_file]
    assert state.excluded_carriers == [other]
    folders, carriers, unmatched = state.source_rows()
    assert not folders
    assert [row["path"] for row in carriers] == [first]
    assert unmatched == [next_file]
    assert state.remove_carrier(alias)
    assert state.extra_sources == [next_file]
    assert state.source_rows() == ([], [], [next_file])

    share = r"\\wsl.localhost\Ubuntu\home\user"
    pair = [share + r"\A\x.mat", share + r"\a\x.mat"]
    assert state.add_sources(pair) == {"added"}
    assert state.extra_sources[-2:] == pair


def test_data_interpretation_preview_dialog_rejects_duplicate_label_folder(
    qtbot,
    monkeypatch,
):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan("/tmp/source/labels/A01T.mat"),
        decision="safe",
    )
    _show_step(dialog, "Load Labels")
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: "/tmp/source/labels",
    )

    dialog.labels.add_label_folder_btn.click()

    assert "label_sources" not in dialog.get_result()
    assert "Already included" in dialog.labels.label_sources_label.text()


def _source_row_button_texts(dialog, *, scope=False) -> list[str]:
    result = []
    for row in _visible_source_rows(dialog, scope=scope):
        [button] = row.findChildren(QPushButton)
        result.append(button.text())
    return result


def _source_row_titles(dialog, *, scope=False) -> list[str]:
    result = []
    for row in _visible_source_rows(dialog, scope=scope):
        labels = row.findChildren(QLabel)
        assert labels
        result.append(labels[0].text())
    return result
