from __future__ import annotations

from contextlib import contextmanager

from PyQt6.QtCore import QPoint, QRect, QSize, Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QDialogButtonBox, QLabel, QPushButton, QScrollArea

from XBrainLab.backend.application.epoch_context import (
    EpochContextAvailability,
    EpochWindowMode,
)
from XBrainLab.ui.dialogs.preprocess.epoching_dialog import EpochingDialog


class _ScreenStub:
    def __init__(self, available: QRect) -> None:
        self._available = QRect(available)

    def availableGeometry(self) -> QRect:
        return QRect(self._available)

    def geometry(self) -> QRect:
        return QRect(self._available)


class _ScreenBoundEpochingDialog(EpochingDialog):
    def __init__(self, *args, available_geometry: QRect, **kwargs) -> None:
        self._screen_stub = _ScreenStub(available_geometry)
        super().__init__(*args, **kwargs)

    def screen(self):
        return self._screen_stub


def _epoch_context(
    event_count: int, *, confirmation_required: bool = False
) -> dict[str, object]:
    context: dict[str, object] = {
        "available_events": [
            {"name": f"event_{index:02d}", "count": 20} for index in range(event_count)
        ],
        "recommended_events": ["event_00", "event_01"],
        "suggested_t_min": -0.2,
        "suggested_t_max": 1.0,
        "suggested_baseline": (-0.2, 0.0),
        "has_import_hint": True,
        "source": "labels inside EEG files",
        "placement_method": "internal_events",
        "placement_label": "Events inside EEG files",
        "window_mode": "event_locked",
        "window_evidence": "Suggested from the import label matching step.",
        "window_warning": "",
        "context_availability": EpochContextAvailability.ready(
            window_mode=EpochWindowMode.EVENT_LOCKED,
            window_explanation="Use one fixed event-locked window.",
        ).to_payload(),
    }
    if confirmation_required:
        context.update(
            {
                "confirmation_context_fingerprint": "epoch-layout-test",
                "window_confirmation_message": (
                    "The reviewed BIDS durations vary substantially."
                ),
            }
        )
    return context


def _content_scroll(dialog: EpochingDialog) -> QScrollArea:
    scroll = dialog.findChild(QScrollArea, "EpochDialogContentScroll")
    assert scroll is not None
    return scroll


def _footer(dialog: EpochingDialog) -> QDialogButtonBox:
    footer = dialog.findChild(QDialogButtonBox)
    assert footer is not None
    return footer


def _assert_footer_is_fixed_and_visible(dialog: EpochingDialog) -> None:
    scroll = _content_scroll(dialog)
    footer = _footer(dialog)
    footer_rect = QRect(footer.mapTo(dialog, QPoint(0, 0)), footer.size())
    scroll_rect = QRect(scroll.mapTo(dialog, QPoint(0, 0)), scroll.size())

    assert footer.isVisibleTo(dialog)
    assert dialog.contentsRect().contains(footer_rect)
    assert footer_rect.top() > scroll_rect.top()


def _show_bounded(qtbot, available, count, *, confirmation_required=False):
    dialog = _ScreenBoundEpochingDialog(
        None,
        epoch_context=_epoch_context(
            count, confirmation_required=confirmation_required
        ),
        available_geometry=available,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(0)
    return dialog


@contextmanager
def _larger_font_dialog(qapp, qtbot, available, count, *, increase):
    original = QFont(qapp.font())
    font = QFont(original)
    font.setPointSizeF(max(original.pointSizeF(), 9.0) + increase)
    qapp.setFont(font)
    dialog = None
    try:
        dialog = _show_bounded(qtbot, available, count)
        yield dialog
    finally:
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()
            qapp.processEvents()
        qapp.setFont(original)


def _scroll_limit(bar):
    assert bar is not None
    return bar.maximum()


def _assert_feedback_resizes_once(dialog, spin, feedback, *, invalid, valid):
    assert spin is not None and feedback is not None
    scroll = _content_scroll(dialog)
    before = dialog.height()
    spin.setValue(invalid)
    expanded = dialog.height()
    assert feedback.isVisibleTo(dialog)
    assert expanded >= before
    assert _scroll_limit(scroll.verticalScrollBar()) == 0

    spin.setValue(valid)
    assert not feedback.isVisibleTo(dialog)
    assert dialog.height() == expanded
    assert _scroll_limit(scroll.verticalScrollBar()) == 0


def test_epoching_primary_action_uses_short_confirm_copy_at_larger_font(qapp, qtbot):
    with _larger_font_dialog(
        qapp, qtbot, QRect(0, 0, 800, 620), 7, increase=2
    ) as dialog:
        button = dialog.findChild(QPushButton, "EpochPrimaryButton")
        assert button is not None
        assert button.text() == "Confirm"
        assert (
            button.fontMetrics().horizontalAdvance(button.text())
            <= button.contentsRect().width()
        )
        _assert_footer_is_fixed_and_visible(dialog)


def test_epoching_fits_seven_event_content_on_first_visible_frame_when_space_allows(
    qtbot,
):
    dialog = _ScreenBoundEpochingDialog(
        None,
        epoch_context=_epoch_context(7),
        available_geometry=QRect(0, 0, 1600, 1200),
    )
    qtbot.addWidget(dialog)
    scroll = _content_scroll(dialog)

    dialog.show()
    first_visible_size = QSize(dialog.size())
    qtbot.wait(50)

    assert dialog.size() == first_visible_size
    viewport, content = scroll.viewport(), scroll.widget()
    assert viewport is not None and content is not None
    assert viewport.height() <= content.sizeHint().height() + 12
    assert _scroll_limit(scroll.verticalScrollBar()) == 0
    assert dialog.baseline_group is not None
    assert dialog.baseline_group.isVisibleTo(dialog)
    _assert_footer_is_fixed_and_visible(dialog)


def test_epoching_keeps_larger_font_warning_visible_without_shrinking(qapp, qtbot):
    with _larger_font_dialog(
        qapp, qtbot, QRect(0, 0, 1600, 1200), 4, increase=1
    ) as dialog:
        _assert_feedback_resizes_once(
            dialog, dialog.tmax_spin, dialog.warning_label, invalid=0.5, valid=1.0
        )


def test_epoching_keeps_baseline_error_visible_without_shrinking(qtbot):
    dialog = _show_bounded(qtbot, QRect(0, 0, 1600, 1200), 6)
    _assert_feedback_resizes_once(
        dialog, dialog.b_min_spin, dialog.baseline_error_label, invalid=0.5, valid=-0.2
    )


def test_epoching_initial_confirmation_uses_available_height(qtbot):
    dialog = _show_bounded(
        qtbot, QRect(0, 0, 1600, 1200), 6, confirmation_required=True
    )

    assert dialog.confirmation_check is not None
    assert dialog.confirmation_check.isVisibleTo(dialog)
    scroll = _content_scroll(dialog)
    content = scroll.widget()
    assert content is not None and dialog.height() >= content.sizeHint().height()
    assert _scroll_limit(scroll.verticalScrollBar()) == 0
    _assert_footer_is_fixed_and_visible(dialog)


def test_epoching_hides_duplicate_window_evidence_and_uses_concise_confirmation(
    qtbot,
):
    dialog = EpochingDialog(
        None,
        epoch_context=_epoch_context(4, confirmation_required=True),
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(0)

    text = [label.text() for label in dialog.findChildren(QLabel)]
    assert "Suggested by" not in text
    assert not any(
        "Suggested from the import label matching step" in item for item in text
    )
    assert dialog.confirmation_check is not None
    assert dialog.confirmation_check.text() == "I reviewed this window."
    assert dialog.warning_label is not None
    assert (
        dialog.warning_label.text() == "Review event durations and the selected window."
    )


def test_epoching_caps_to_short_screen_and_keeps_one_scroll_owner(qtbot):
    available = QRect(0, 0, 800, 620)
    dialog = _show_bounded(qtbot, available, 16)

    scroll = _content_scroll(dialog)
    event_list = dialog.event_list
    assert event_list is not None

    assert dialog.height() == available.height() - 48
    assert _scroll_limit(scroll.verticalScrollBar()) > 0
    assert _scroll_limit(scroll.horizontalScrollBar()) == 0
    assert _scroll_limit(event_list.verticalScrollBar()) == 0
    _assert_footer_is_fixed_and_visible(dialog)


def test_epoching_content_owns_vertical_scroll_above_fixed_footer(qtbot):
    dialog = EpochingDialog(
        None,
        epoch_context=_epoch_context(16),
    )
    qtbot.addWidget(dialog)
    dialog.resize(620, 420)
    dialog.show()
    qtbot.wait(0)

    scroll = _content_scroll(dialog)
    event_list = dialog.event_list
    footer = _footer(dialog)
    assert event_list is not None
    event_scrollbar = event_list.verticalScrollBar()
    content_scrollbar = scroll.verticalScrollBar()
    last_event = event_list.item(15, 1)
    assert event_scrollbar is not None
    assert content_scrollbar is not None
    assert last_event is not None

    assert scroll.widgetResizable()
    assert scroll.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert event_list.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert event_scrollbar.maximum() == 0
    assert last_event.text() == "event_15"
    assert content_scrollbar.maximum() > 0
    assert footer.isVisibleTo(dialog)

    footer_y = footer.mapTo(dialog, footer.rect().topLeft()).y()
    content_scrollbar.setValue(content_scrollbar.maximum())
    qtbot.wait(0)

    assert footer.mapTo(dialog, footer.rect().topLeft()).y() == footer_y
