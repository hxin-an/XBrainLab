"""Review card geometry, resizing and footer reachability."""

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QPushButton,
)

from .controls import (
    _click_button,
    _gdf_scan,
    _label_text,
    _left_hand_preview,
    _make_dialog,
    _metadata,
    _metadata_row,
    _open_review,
    _show_step,
    _source_scan,
    _unconfirmed_metadata,
    _visible_step_text,
)


def test_review_and_import_optional_task_uses_compact_note_row(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf", "/tmp/source/A03T.gdf"]
        ),
        preview={
            "metadata_preview": [
                _unconfirmed_metadata(f"A0{index}T.gdf", subject=f"A0{index}")
                for index in range(1, 4)
            ],
            "action_items": [
                {
                    "target_step": "Review Metadata",
                    "issue": "Review metadata",
                    "impact": "Task metadata is missing.",
                    "next_action": "Review the metadata table.",
                },
            ],
        },
        decision="needs_confirmation",
    )
    _open_review(qtbot, dialog)

    review_text = _visible_step_text(dialog, "Review and Import")
    action_text = _label_text(dialog.review.review_actions_panel)

    assert "Import review" in review_text
    assert "Metadata" in review_text
    assert "Ready with notes" in review_text
    assert "Optional fields missing: session, task, run" in review_text
    assert "3 files affected" in review_text
    assert "Review before import" not in review_text
    assert "Review metadata" not in action_text
    assert any(
        button.text() == "Edit Metadata" for button in dialog.findChildren(QPushButton)
    )

    _click_button(dialog, "Edit Metadata")

    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Review Metadata"
    _metadata_row(dialog).setText(1, "")
    _show_step(dialog, "Review and Import")
    assert (
        "Missing: subject · 1 file affected"
        in dialog.review.review_grid.cells["Metadata"].summary.text()
    )


def test_review_and_import_status_badges_share_geometry(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview=_left_hand_preview(),
        decision="needs_confirmation",
    )
    dialog.resize(1040, 760)
    _show_step(dialog, "Review and Import", qtbot, show=True)

    badges = [
        label
        for label in dialog.findChildren(QLabel)
        if label.objectName().startswith("DataImportReviewStatus")
        and label.isVisibleTo(dialog)
    ]

    assert len(badges) == 6
    assert len({badge.height() for badge in badges}) == 1
    assert len({badge.width() for badge in badges}) == 1
    assert all(
        badge.alignment()
        == (Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        for badge in badges
    )
    assert all(badge.height() >= badge.fontMetrics().height() + 8 for badge in badges)


@pytest.mark.parametrize("count", [1, 40])
def test_source_and_metadata_fit_content_and_keep_footer_reachable(qtbot, count):
    files = [f"/tmp/sub-{i:02d}_eeg.fif" for i in range(count)]
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(files, source="/tmp"),
        preview={"metadata_preview": [{"file": path} for path in files]},
        decision="safe",
    )
    dialog.show()
    qtbot.wait(0)
    chooser_height = dialog.height()
    _show_step(dialog, "Match Labels")
    working_height = dialog.height()
    assert chooser_height < working_height

    _show_step(dialog, "Review Metadata", qtbot)
    assert dialog.file_tree.topLevelItemCount() == count
    scroll = dialog.scroll_area.verticalScrollBar()
    assert scroll is not None
    if count == 1:
        assert dialog.height() < working_height
        assert scroll.maximum() == 0
    else:
        assert dialog.height() <= working_height
        assert scroll.maximum() > 0
        scroll.setValue(scroll.maximum())
        last = _metadata_row(dialog, count - 1)
        rect = dialog.file_tree.visualItemRect(last)
        viewport = dialog.scroll_area.viewport()
        tree_view = dialog.file_tree.viewport()
        assert viewport is not None and tree_view is not None
        assert viewport.rect().contains(tree_view.mapTo(viewport, rect.center()))
    assert dialog.rect().contains(
        dialog.next_button.mapTo(dialog, dialog.next_button.rect().center())
    )
    _show_step(dialog, "Match Labels")
    assert dialog.height() == working_height


def _single_gdf_review(qtbot, *, task):
    path = "/tmp/source/A01T.gdf"
    return _make_dialog(
        qtbot,
        scan_result=_source_scan([path], source=path),
        preview={
            "metadata_preview": [
                _metadata("A01T.gdf", subject="A01", session=None, task=task, run=None)
            ],
            "class_map": {"769": "left", "770": "right"},
        },
        decision="safe",
    )


def test_review_step_compacts_and_restores_the_wizard_height(qtbot):
    dialog = _single_gdf_review(qtbot, task=None)
    dialog.resize(700, max(900, dialog.minimumSizeHint().height() + 160))
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Match Labels")
    working_height = dialog.height()
    working_center = dialog.geometry().center()

    _show_step(dialog, "Review and Import")
    assert dialog.height() < working_height
    review_center = dialog.geometry().center()
    assert abs(review_center.x() - working_center.x()) <= 2
    assert abs(review_center.y() - working_center.y()) <= 2

    _show_step(dialog, "Match Labels")
    assert dialog.height() == working_height
    restored_center = dialog.geometry().center()
    assert abs(restored_center.x() - working_center.x()) <= 2
    assert abs(restored_center.y() - working_center.y()) <= 2


def test_review_geometry_is_stable_when_reopened(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf", "/tmp/source/A03T.gdf"]
        ),
        preview={
            "summary": "Found 3 EEG files.",
            "metadata_preview": [
                _metadata(f"A0{index}T.gdf", subject=f"A0{index}")
                for index in range(1, 4)
            ],
        },
        decision="safe",
    )
    _open_review(qtbot, dialog)

    initial_size = dialog.size()
    initial_rows = {
        label.text(): label.size()
        for label in dialog.findChildren(QLabel, "DataImportReviewSummary")
        if label.isVisibleTo(dialog)
    }

    _show_step(dialog, "Match Labels")
    _show_step(dialog, "Review and Import", qtbot)

    assert dialog.size() == initial_size
    assert {
        label.text(): label.size()
        for label in dialog.findChildren(QLabel, "DataImportReviewSummary")
        if label.isVisibleTo(dialog)
    } == initial_rows


def test_review_opened_before_show_fits_card_and_footer(qtbot):
    dialog = _single_gdf_review(qtbot, task="mi")
    dialog.resize(1100, 800)
    _show_step(dialog, "Review and Import")
    dialog.review.save_recipe_check.setChecked(True)

    dialog.show()
    qtbot.wait(0)

    separator = dialog.findChild(QFrame, "DataImportFooterSeparator")
    assert separator is not None
    card_bottom = dialog.review.import_review_card.mapTo(
        dialog,
        dialog.review.import_review_card.rect().bottomRight(),
    ).y()
    separator_top = separator.mapTo(dialog, separator.rect().topLeft()).y()
    scrollbar = dialog.scroll_area.verticalScrollBar()
    assert scrollbar is not None
    assert separator_top - card_bottom <= 96
    if scrollbar.maximum() == 0:
        assert (
            dialog.scroll_area.verticalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert not scrollbar.isVisibleTo(dialog)
    else:
        assert (
            dialog.scroll_area.verticalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
    assert dialog.apply_button.isVisibleTo(dialog)
    assert dialog.rect().contains(
        dialog.apply_button.mapTo(
            dialog,
            dialog.apply_button.rect().bottomRight(),
        )
    )
