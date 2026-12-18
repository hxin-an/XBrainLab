"""Layout regressions for the second data-splitting step."""

from __future__ import annotations

import threading

import pytest
from PyQt6.QtCore import QEvent, QObject, QPoint, Qt
from PyQt6.QtWidgets import QBoxLayout, QLabel

from tests.unit.ui.data_split_test_support import dialog_context_kwargs
from XBrainLab.backend.application.dataset_split_preview import (
    DatasetSplitPreviewPublication,
    DatasetSplitPreviewRequest,
    DatasetSplitPreviewRow,
)
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    TrainingType,
    ValSplitByType,
)
from XBrainLab.ui.core.base_dialog import BaseDialog
from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
    PREVIEW_STATUS_SUCCEEDED,
    DataSplittingPreviewDialog,
)


class _VisibleResizeRecorder(QObject):
    def __init__(self, target) -> None:
        super().__init__(target)
        self.target = target
        self.armed = False
        self.sizes: list[tuple[int, int]] = []

    def eventFilter(self, watched, event) -> bool:
        if (
            self.armed
            and watched is self.target
            and event.type() is QEvent.Type.Resize
            and self.target.isVisible()
        ):
            size = event.size()
            self.sizes.append((size.width(), size.height()))
        return super().eventFilter(watched, event)


def _preview_rows(count: int) -> tuple[DatasetSplitPreviewRow, ...]:
    return tuple(
        DatasetSplitPreviewRow(
            name=f"Fold_{index}",
            train_count=80,
            validation_count=10,
            test_count=10,
        )
        for index in range(count)
    )


def _preview_config() -> DataSplittingConfig:
    return DataSplittingConfig(
        train_type=TrainingType.FULL,
        is_cross_validation=True,
        val_splitter_list=[DataSplitter(ValSplitByType.TRIAL)],
        test_splitter_list=[DataSplitter(SplitByType.TRIAL)],
    )


def _async_preview_provider(
    rows: tuple[DatasetSplitPreviewRow, ...],
    release: threading.Event,
):
    def provide(
        request: DatasetSplitPreviewRequest,
    ) -> DatasetSplitPreviewPublication:
        if not release.wait(timeout=2):
            raise TimeoutError("Test did not release the split preview provider")
        return DatasetSplitPreviewPublication(
            request=request,
            generation=request.publication_generation,
            rows=rows,
            total_count=len(rows),
            truncated_count=0,
            train_count=sum(row.train_count for row in rows),
            validation_count=sum(row.validation_count for row in rows),
            test_count=sum(row.test_count for row in rows),
        )

    return provide


def _pending_dialog(qtbot, rows):
    release = threading.Event()
    dialog = DataSplittingPreviewDialog(
        None,
        "Data Splitting Step 2",
        config=_preview_config(),
        **dialog_context_kwargs(
            preview_provider=_async_preview_provider(rows, release)
        ),
    )
    qtbot.addWidget(dialog)
    return dialog, release


def _complete_preview(qtbot, dialog, release):
    release.set()
    qtbot.waitUntil(
        lambda: dialog._preview_state()[0] == PREVIEW_STATUS_SUCCEEDED,
        timeout=3000,
    )
    dialog.update_table()


def _make_dialog(qtbot, *, row_count: int):
    dialog, release = _pending_dialog(qtbot, _preview_rows(row_count))
    dialog.show()
    qtbot.wait(10)
    center_before = dialog.geometry().center()
    _complete_preview(qtbot, dialog, release)
    qtbot.waitUntil(
        lambda: dialog.tree is not None
        and dialog.tree.topLevelItemCount() == row_count,
        timeout=1000,
    )
    qtbot.wait(10)
    return dialog, center_before


def _scroll_limit(bar):
    assert bar is not None
    return bar.maximum()


def test_five_fold_success_refits_content_and_uses_primary_confirm(qtbot):
    dialog, center_before = _make_dialog(qtbot, row_count=5)

    assert dialog.tree is not None
    assert dialog.content_scroll is not None
    assert dialog.btn_confirm is not None
    assert _scroll_limit(dialog.content_scroll.verticalScrollBar()) == 0
    assert dialog.btn_confirm.objectName() == "PrimaryConfirmButton"
    assert dialog.btn_confirm.isEnabled()
    assert dialog.btn_confirm.isVisible()
    assert _scroll_limit(dialog.tree.verticalScrollBar()) == 0
    available = _assert_footer_fits_screen(dialog).adjusted(24, 24, -24, -24)
    assert (center_before - available.center()).manhattanLength() <= 2
    assert (dialog.geometry().center() - available.center()).manhattanLength() <= 2
    assert (dialog.geometry().center() - center_before).manhattanLength() <= 4


def test_preview_refit_preserves_a_window_moved_while_waiting(qtbot):
    dialog, release = _pending_dialog(qtbot, _preview_rows(12))
    with qtbot.waitExposed(dialog):
        dialog.show()
    available = _assert_footer_fits_screen(dialog).adjusted(24, 24, -24, -24)
    offset = min(80, (available.width() - dialog.width()) // 2)
    dialog.move(dialog.pos() + QPoint(offset, 0))
    moved_center = dialog.geometry().center()

    _complete_preview(qtbot, dialog, release)
    qtbot.waitUntil(lambda: not dialog._content_refit_pending)

    assert (dialog.geometry().center() - moved_center).manhattanLength() <= 2


@pytest.mark.parametrize("width", (752, 760))
def test_summary_rows_keep_the_count_table_horizontal_at_compact_widths(qtbot, width):
    dialog, _center_before = _make_dialog(qtbot, row_count=5)

    dialog.resize(width, dialog.height())
    qtbot.wait(10)

    assert dialog.content_layout is not None
    assert dialog.tree is not None
    assert dialog.content_layout.direction() == QBoxLayout.Direction.LeftToRight
    assert _scroll_limit(dialog.tree.horizontalScrollBar()) == 0


def _assert_footer_fits_screen(dialog: DataSplittingPreviewDialog):
    screen = dialog.screen()
    assert screen is not None
    available = screen.availableGeometry()
    assert dialog.height() <= available.height() - 48
    button = dialog.btn_confirm
    assert button is not None
    assert dialog.rect().contains(button.mapTo(dialog, button.rect().bottomRight()))
    return available


def test_narrow_success_keeps_vertical_flow_and_footer_visible(qtbot):
    dialog, _center_before = _make_dialog(qtbot, row_count=5)
    dialog.resize(719, dialog.height())
    qtbot.wait(10)

    assert dialog.content_layout is not None
    assert dialog.btn_confirm is not None
    assert dialog.content_layout.direction() == QBoxLayout.Direction.TopToBottom
    _assert_footer_fits_screen(dialog)


def test_more_than_eight_rows_keeps_dialog_bounded_and_scrolls_tree(qtbot):
    dialog, _center_before = _make_dialog(qtbot, row_count=12)

    assert dialog.tree is not None
    assert dialog.btn_confirm is not None
    assert dialog.tree.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert _scroll_limit(dialog.tree.verticalScrollBar()) > 0
    _assert_footer_fits_screen(dialog)


def test_more_than_fifty_rows_remains_complete_and_scrollable(qtbot):
    dialog, _center_before = _make_dialog(qtbot, row_count=51)

    assert dialog.tree is not None
    assert dialog.tree.topLevelItemCount() == 51
    labels = [label.text() for label in dialog.findChildren(QLabel)]
    assert not any("Showing" in text for text in labels)
    assert not any(text.startswith("Train ") for text in labels)
    last = dialog.tree.topLevelItem(50)
    assert last is not None and last.text(0) == "Fold 51"


def _single_row_preview(qtbot, row):
    dialog, release = _pending_dialog(qtbot, (row,))
    dialog.show()
    _complete_preview(qtbot, dialog, release)
    assert dialog.tree is not None and dialog.tree.topLevelItemCount() == 1
    item = dialog.tree.topLevelItem(0)
    assert item is not None
    return dialog, item


def test_each_preview_row_exposes_split_evidence_without_changing_count_columns(qtbot):
    row = DatasetSplitPreviewRow(
        name="Fold_0",
        train_count=80,
        validation_count=10,
        test_count=10,
        test_scope_group_count=5,
        test_selected_group_count=1,
        test_requested_unit="Ratio",
        test_requested_value="0.2",
        validation_scope_group_count=4,
        validation_selected_group_count=1,
        validation_requested_unit="Number",
        validation_requested_value="1",
        test_missing_class_names=("12 Hz",),
        validation_missing_class_names=(),
        saliency_source="validation",
    )
    dialog, item = _single_row_preview(qtbot, row)
    assert [item.text(column) for column in range(4)] == ["Fold 1", "80", "10", "10"]
    titles = dialog.findChildren(QLabel, "SplitPreviewSectionTitle")
    assert all("Hover a split row" not in label.text() for label in titles)
    evidence = item.toolTip(0)
    assert "Test: Ratio 0.2 · groups 5 → 1 · missing class: 12 Hz" in evidence
    assert "Validation: Number 1 · groups 4 → 1 · all classes covered" in evidence
    assert "Saliency: validation" in evidence
    assert item.data(0, Qt.ItemDataRole.AccessibleTextRole) == evidence
    assert item.data(0, Qt.ItemDataRole.AccessibleDescriptionRole) == evidence


def test_disabled_validation_evidence_does_not_claim_missing_classes(qtbot):
    row = DatasetSplitPreviewRow(
        name="Fold_0",
        train_count=80,
        validation_count=0,
        test_count=20,
        test_scope_group_count=5,
        test_selected_group_count=1,
        test_requested_unit="Number",
        test_requested_value="1",
        test_missing_class_names=(),
        saliency_source="test",
    )
    _dialog, item = _single_row_preview(qtbot, row)
    evidence = item.toolTip(0)
    assert "Validation: Disabled" in evidence
    assert "Validation: Disabled ·" not in evidence


def test_success_rows_schedule_one_refit_not_one_per_poll(qtbot, monkeypatch):
    dialog, release = _pending_dialog(qtbot, _preview_rows(5))
    dialog.show()

    refit_calls = 0
    original_refit = dialog._refit_to_current_content

    def counted_refit() -> None:
        nonlocal refit_calls
        refit_calls += 1
        original_refit()

    monkeypatch.setattr(dialog, "_refit_to_current_content", counted_refit)
    _complete_preview(qtbot, dialog, release)
    dialog.update_table()
    qtbot.waitUntil(lambda: refit_calls == 1, timeout=1000)
    dialog.update_table()
    qtbot.wait(10)

    assert refit_calls == 1


def test_success_rows_do_not_resize_the_visible_wide_dialog(qtbot, monkeypatch):
    monkeypatch.setattr(BaseDialog, "_fit_to_available_screen", lambda self: None)
    monkeypatch.setattr(
        BaseDialog,
        "resize_preserving_center",
        lambda self, size: self.resize(size),
    )
    dialog, release = _pending_dialog(qtbot, _preview_rows(5))
    recorder = _VisibleResizeRecorder(dialog)
    dialog.installEventFilter(recorder)
    dialog.show()
    qtbot.waitUntil(lambda: dialog.isVisible())
    initial_size = (dialog.width(), dialog.height())
    initial_center = dialog.geometry().center()
    recorder.armed = True

    _complete_preview(qtbot, dialog, release)
    qtbot.waitUntil(
        lambda: dialog.tree is not None
        and dialog.tree.topLevelItemCount() == 5
        and not dialog._content_refit_pending,
        timeout=1000,
    )

    assert (dialog.width(), dialog.height()) == initial_size
    assert dialog.geometry().center() == initial_center
    assert all(size == initial_size for size in recorder.sizes)


def test_wide_resize_refits_all_header_sections_into_viewport(qtbot):
    dialog, _center_before = _make_dialog(qtbot, row_count=5)

    dialog.resize(980, 520)
    qtbot.wait(10)

    assert dialog.tree is not None
    header = dialog.tree.header()
    viewport = dialog.tree.viewport()
    assert header is not None
    assert viewport is not None
    test_column = 3
    test_section_right = header.sectionViewportPosition(
        test_column
    ) + header.sectionSize(test_column)
    minimum_test_width = dialog.tree.fontMetrics().horizontalAdvance("Test") + 24

    assert header.length() <= viewport.width() + 2
    assert test_section_right <= viewport.width() + 2
    assert header.sectionSize(test_column) >= minimum_test_width
    assert _scroll_limit(dialog.tree.horizontalScrollBar()) == 0
