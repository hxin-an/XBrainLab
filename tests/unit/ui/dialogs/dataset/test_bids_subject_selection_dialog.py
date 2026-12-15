from typing import TypedDict

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QAbstractItemView, QDialogButtonBox

from tests.unit.ui.button_pixels import button_contains_color
from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (
    BidsSubjectSelectionDialog,
)
from XBrainLab.ui.styles.theme import Theme


class _Subject(TypedDict):
    subject: str
    label: str
    eeg_file_count: int
    sessions: list[str]
    tasks: list[str]
    runs: list[str]


def _subject(
    subject: str,
    *,
    eeg_file_count: int,
    sessions: list[str] | None = None,
    tasks: list[str] | None = None,
    runs: list[str] | None = None,
) -> _Subject:
    return {
        "subject": subject,
        "label": f"sub-{subject}",
        "eeg_file_count": eeg_file_count,
        "sessions": sessions or [],
        "tasks": tasks or [],
        "runs": runs or [],
    }


def _dialog(qtbot, *subjects: _Subject):
    catalog = {
        "root": "/data/bids",
        "subject_count": len(subjects),
        "eeg_file_count": sum(subject["eeg_file_count"] for subject in subjects),
        "subjects": list(subjects),
        "warnings": [],
    }
    dialog = BidsSubjectSelectionDialog(None, catalog=catalog)
    qtbot.addWidget(dialog)
    return dialog


def _item(dialog: BidsSubjectSelectionDialog, row: int, column: int = 0):
    item = dialog.subject_table.item(row, column)
    assert item is not None, f"Missing subject cell at ({row}, {column})"
    return item


def _select_remaining(dialog: BidsSubjectSelectionDialog):
    for row in range(1, dialog.subject_table.rowCount()):
        _item(dialog, row).setCheckState(Qt.CheckState.Checked)


def test_continue_renders_as_the_primary_action_across_enabled_states(qtbot) -> None:
    dialog = _dialog(qtbot, _subject("01", eeg_file_count=1, runs=["1"]))
    dialog.show()
    button = dialog.continue_button
    assert button is not None
    qtbot.waitUntil(button.isVisible)

    button_box = dialog.findChild(QDialogButtonBox)
    assert button_box is not None
    cancel_button = button_box.button(QDialogButtonBox.StandardButton.Cancel)
    assert cancel_button is not None

    assert button.text() == "Continue"
    assert button.objectName() == "PrimaryConfirmButton"
    assert button.isEnabled()
    assert button_contains_color(button, Theme.BLUE_PRIMARY)
    assert button_box.layoutDirection() is Qt.LayoutDirection.LeftToRight
    assert cancel_button.geometry().right() < button.geometry().left()
    layout = dialog.layout()
    assert layout is not None
    assert button_box.geometry().right() == (
        dialog.contentsRect().right() - layout.contentsMargins().right()
    )

    _item(dialog, 0).setCheckState(Qt.CheckState.Unchecked)
    qtbot.waitUntil(lambda: not button.isEnabled())
    assert not button_contains_color(button, Theme.BLUE_PRIMARY)

    _item(dialog, 0).setCheckState(Qt.CheckState.Checked)
    qtbot.waitUntil(button.isEnabled)
    assert button_contains_color(button, Theme.BLUE_PRIMARY)


def test_one_subject_is_the_conservative_default_and_keyboard_operable(qtbot) -> None:
    dialog = _dialog(
        qtbot,
        _subject(
            "01",
            eeg_file_count=3,
            sessions=["01", "02"],
            tasks=["p300"],
            runs=["1", "2", "3"],
        ),
        _subject("02", eeg_file_count=2, tasks=["rest"], runs=["1", "2"]),
        _subject("10", eeg_file_count=1, sessions=["01"], tasks=["mi"]),
    )
    dialog.show()

    assert dialog.subject_table.rowCount() == 3
    assert _item(dialog, 0).checkState() is Qt.CheckState.Checked
    assert _item(dialog, 1).checkState() is Qt.CheckState.Unchecked
    assert dialog.get_result() == ["01"]
    assert dialog.selection_summary.text() == (
        "1 subject (sub-01) · 3 EEG files · Runs 1, 2, 3"
    )
    button = dialog.continue_button
    assert button is not None and button.isEnabled() is True
    assert (
        dialog.subject_table.selectionMode()
        is QAbstractItemView.SelectionMode.NoSelection
    )

    dialog.subject_table.setCurrentCell(0, 0)
    dialog.subject_table.setFocus()
    qtbot.keyClick(dialog.subject_table, Qt.Key.Key_Space)

    assert dialog.get_result() == []
    assert button.isEnabled() is False
    assert dialog.selection_summary.text() == "Select at least one subject."


def test_three_selected_subjects_show_compact_ids_files_and_runs(qtbot) -> None:
    dialog = _dialog(
        qtbot,
        _subject("01", eeg_file_count=3, runs=["1", "2", "3"]),
        _subject("02", eeg_file_count=2, runs=["1", "2"]),
        _subject("10", eeg_file_count=1),
    )

    _select_remaining(dialog)

    assert dialog.get_result() == ["01", "02", "10"]
    assert dialog.selection_summary.text() == (
        "3 subjects (sub-01, sub-02, sub-10) · 6 EEG files · Runs 1, 2, 3"
    )
    assert dialog.selection_summary.toolTip() == (
        "Subjects: sub-01, sub-02, sub-10\nEEG files: 6\nRuns: 1, 2, 3"
    )


def test_three_standard_bids_subject_ids_remain_visible_in_summary(qtbot) -> None:
    dialog = _dialog(
        qtbot,
        *(
            _subject(name, eeg_file_count=3, runs=["1", "2", "3"])
            for name in ("001", "002", "003")
        ),
    )

    _select_remaining(dialog)

    assert dialog.selection_summary.text() == (
        "3 subjects (sub-001, sub-002, sub-003) · 9 EEG files · Runs 1, 2, 3"
    )


def test_zero_file_row_is_wholly_noninteractive_and_skipped_by_default(qtbot) -> None:
    dialog = _dialog(
        qtbot,
        _subject("empty", eeg_file_count=0, sessions=["01"], runs=["1"]),
        _subject("usable", eeg_file_count=1, sessions=["02"], runs=["2"]),
    )

    for column in range(dialog.subject_table.columnCount()):
        assert _item(dialog, 0, column).flags() == Qt.ItemFlag.NoItemFlags
    assert _item(dialog, 0).checkState() is Qt.CheckState.Unchecked
    assert _item(dialog, 1).checkState() is Qt.CheckState.Checked
    assert dialog.get_result() == ["usable"]


def test_long_scope_is_bounded_and_full_values_remain_in_tooltips(qtbot) -> None:
    subjects = [
        _subject(
            f"participant-with-a-very-long-identifier-{index}",
            eeg_file_count=1,
            runs=[f"recording-run-with-a-very-long-identifier-{index}"],
        )
        for index in range(1, 5)
    ]
    dialog = _dialog(qtbot, *subjects)

    _select_remaining(dialog)

    summary = dialog.selection_summary.text()
    assert summary.startswith("4 subjects (sub-participant-")
    assert ", +3) · 4 EEG files · Runs recording-run-" in summary
    assert summary.endswith(", +3")
    assert len(summary) <= 100
    assert _item(dialog, 0).toolTip() == subjects[0]["label"]
    assert _item(dialog, 0, 4).toolTip() == subjects[0]["runs"][0]
    assert dialog.selection_summary.toolTip() == (
        "Subjects: "
        + ", ".join(subject["label"] for subject in subjects)
        + "\nEEG files: 4\nRuns: "
        + ", ".join(subject["runs"][0] for subject in subjects)
    )


def test_summary_and_display_cells_are_read_only(qtbot) -> None:
    dialog = _dialog(
        qtbot,
        _subject("01", eeg_file_count=1, sessions=["01"], tasks=["rest"], runs=["1"]),
    )

    subject_flags = _item(dialog, 0).flags()
    assert subject_flags & Qt.ItemFlag.ItemIsUserCheckable
    assert subject_flags & Qt.ItemFlag.ItemIsSelectable
    assert not subject_flags & Qt.ItemFlag.ItemIsEditable
    for column in range(1, dialog.subject_table.columnCount()):
        flags = _item(dialog, 0, column).flags()
        assert flags == Qt.ItemFlag.ItemIsEnabled


@pytest.mark.parametrize("count", [1, 2, 5, 40])
def test_initial_height_fits_subject_rows_and_keeps_footer_visible(qtbot, count):
    dialog = _dialog(qtbot, *[_subject(str(i), eeg_file_count=1) for i in range(count)])
    with qtbot.waitExposed(dialog):
        dialog.show()
    table = dialog.subject_table
    scrollbar = table.verticalScrollBar()
    viewport = table.viewport()
    assert scrollbar is not None and viewport is not None
    if count <= 5:
        header = table.verticalHeader()
        assert header is not None
        unused = viewport.height() - header.length()
        assert 0 <= unused < table.rowHeight(0)
        assert scrollbar.maximum() == 0
    else:
        assert scrollbar.maximum() > 0
        initial_height = viewport.height()
        dialog.resize(dialog.width(), dialog.height() + table.rowHeight(0))
        qtbot.waitUntil(lambda: viewport.height() > initial_height)
        table.scrollToBottom()

    last = table.visualItemRect(_item(dialog, count - 1))
    assert viewport.rect().contains(last.center())
    button = dialog.continue_button
    assert button is not None
    assert dialog.rect().contains(button.mapTo(dialog, button.rect().bottomRight()))
