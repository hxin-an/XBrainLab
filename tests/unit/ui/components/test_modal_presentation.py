"""Focused behavior for the shared XBrainLab modal presentation shell."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QPoint, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

from XBrainLab.ui.components.modal_presentation import (
    AlertSeverity,
    ModalAlertDialog,
    ask_confirmation,
    show_alert,
    show_error,
    show_warning,
)


def _shown_alert(qtbot, *, severity=AlertSeverity.WARNING, title, message, **options):
    dialog = ModalAlertDialog(
        severity=severity, title=title, message=message, **options
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(dialog.isVisible)
    return dialog


def _heading(dialog: ModalAlertDialog):
    icon = dialog.severity_icon_label
    title = dialog.title_label
    assert icon is not None and title is not None
    pixmap = icon.pixmap()
    assert pixmap is not None and not pixmap.isNull()
    return icon, title


def test_alert_uses_xbrainlab_dialog_shell_and_wraps_message(qtbot):
    dialog = ModalAlertDialog(
        severity=AlertSeverity.WARNING,
        title="Storage warning",
        message="A deliberately long recovery message " * 12,
    )
    qtbot.addWidget(dialog)

    assert dialog.objectName() == "XBrainLabModalAlert"
    assert dialog.message_label.wordWrap()
    assert dialog.windowTitle() == "Storage warning"
    assert dialog.severity_label.text() == "Warning"
    assert dialog.acknowledge_button.text() == "OK"


def test_opt_out_is_bottom_left_in_same_row_as_acknowledgement(qtbot):
    dialog = _shown_alert(
        qtbot,
        title="GPU Memory Usage",
        message=(
            "Using the local Assistant with 3D Plot may increase GPU memory use."
            " If the app slows down, try using one at a time."
        ),
        opt_out_text="Don't show this again",
    )
    check = dialog.opt_out_checkbox
    button = dialog.acknowledge_button
    assert check is not None
    assert dialog.title_label is not None
    check_rect = check.rect().translated(check.mapTo(dialog, QPoint(0, 0)))
    button_rect = button.rect().translated(button.mapTo(dialog, QPoint(0, 0)))
    message_bottom = dialog.message_label.mapTo(
        dialog, dialog.message_label.rect().bottomLeft()
    ).y()
    assert abs(check_rect.center().y() - button_rect.center().y()) <= 2
    assert check_rect.right() < button_rect.left()
    assert check_rect.left() == dialog.message_label.mapTo(dialog, QPoint(0, 0)).x()
    assert check_rect.left() == dialog.title_label.mapTo(dialog, QPoint(0, 0)).x()
    assert button_rect.top() - message_bottom >= 16
    assert button_rect.left() - check_rect.right() >= 24
    assert dialog.message_label.height() >= dialog.message_label.heightForWidth(
        dialog.message_label.width()
    )
    assert dialog.rect().contains(check_rect)
    assert dialog.rect().contains(button_rect)


@pytest.mark.parametrize(
    ("severity", "title", "severity_text"),
    [
        (AlertSeverity.INFORMATION, "Saved", "Information"),
        (AlertSeverity.WARNING, "Review import", "Warning"),
        (AlertSeverity.CRITICAL, "Import failed", "Error"),
    ],
)
def test_acknowledgement_alert_has_single_surface_hierarchy_without_inner_card(
    qtbot,
    severity,
    title,
    severity_text,
):
    dialog = ModalAlertDialog(
        severity=severity,
        title=title,
        message="Read the detail before continuing.",
    )
    qtbot.addWidget(dialog)

    assert dialog.findChild(QFrame, "ModalAlertContentCard") is None
    assert all(
        frame.frameShape() is not QFrame.Shape.StyledPanel
        for frame in dialog.findChildren(QFrame)
    )
    icon, heading = _heading(dialog)
    assert icon.objectName() == "ModalAlertSeverityIcon"
    assert heading.objectName() == "ModalAlertTitle"
    assert heading.text() == title
    assert dialog.severity_label.text() == severity_text
    dialog.show()
    qtbot.waitUntil(dialog.isVisible)
    assert dialog.message_label.x() == heading.x()
    visible_labels = (heading, dialog.message_label)
    if severity is not AlertSeverity.WARNING:
        visible_labels += (dialog.severity_label,)
    assert all(
        label.height() == label.minimumSizeHint().height() for label in visible_labels
    )


def test_acknowledgement_alert_has_exactly_one_ok_action(qtbot):
    dialog = ModalAlertDialog(
        severity=AlertSeverity.WARNING,
        title="Review import",
        message="Read the detail before continuing.",
    )
    qtbot.addWidget(dialog)

    assert dialog.confirm_button is None
    assert dialog.cancel_button is None
    assert dialog.opt_out_checkbox is None
    assert dialog.acknowledge_button.text() == "OK"
    assert (
        dialog.findChild(QPushButton, "PrimaryConfirmButton")
        is dialog.acknowledge_button
    )


def test_optional_opt_out_is_unchecked_visible_and_keyboard_operable(qtbot):
    dialog = _shown_alert(
        qtbot,
        title="VRAM Warning",
        message="Close the 3D view if memory is insufficient.",
        opt_out_text="Do not ask again",
    )
    checkbox = dialog.opt_out_checkbox
    assert checkbox is not None
    assert checkbox.isVisible()
    assert checkbox.text() == "Do not ask again"
    assert not checkbox.isChecked()
    assert dialog.rect().contains(checkbox.geometry())
    assert (
        checkbox.geometry().right()
        < dialog.acknowledge_button.mapTo(dialog, QPoint(0, 0)).x()
    )
    checkbox.setFocus()
    qtbot.keyClick(checkbox, Qt.Key.Key_Space)
    assert checkbox.isChecked()


def test_generic_warning_title_does_not_repeat_visible_warning_copy(qtbot):
    dialog = _shown_alert(
        qtbot,
        title="Warning",
        message="No data loaded.",
    )

    visible_warning_labels = [
        label
        for label in dialog.findChildren(QLabel)
        if label.isVisible() and label.text() == "Warning"
    ]

    title = dialog.title_label
    assert title is not None and visible_warning_labels == [title]
    assert dialog.message_label.x() == title.x()
    assert 0 < dialog.message_label.y() - title.geometry().bottom() < title.height()


@pytest.mark.parametrize("confirm_text", [None, "Continue"])
def test_warning_modal_hides_redundant_severity_word(qtbot, confirm_text):
    dialog = _shown_alert(
        qtbot,
        title="VRAM Warning",
        message=(
            "This requires significant VRAM (Video Memory). "
            "If you experience crashes or lag, please close the 3D view "
            "before using the assistant."
        ),
        confirm_text=confirm_text,
    )

    assert not any(
        label.isVisible() and label.text() == "Warning"
        for label in dialog.findChildren(QLabel)
    )


def test_warning_confirmation_keeps_icon_cue_and_safe_cancel_contract(qtbot):
    dialog = _shown_alert(
        qtbot,
        title="VRAM Warning",
        message="Close the 3D view before using the assistant.",
        confirm_text="Continue",
    )

    icon, title = _heading(dialog)
    assert icon.isVisible() and icon.accessibleName() == "Warning icon"
    assert title.isVisible() and title.text() == "VRAM Warning"
    assert title.accessibleName() == "Alert title"
    assert dialog.cancel_button is not None
    assert dialog.cancel_button.isDefault()
    assert not any(
        label.isVisible() and label.text() == "Warning"
        for label in dialog.findChildren(QLabel)
    )

    qtbot.keyClick(dialog, Qt.Key.Key_Escape)

    assert dialog.result() == dialog.DialogCode.Rejected


@pytest.mark.parametrize("destructive", [False, True])
def test_severity_typography_keeps_acknowledgement_and_confirmation_contracts(
    qtbot, destructive
):
    acknowledgement = ModalAlertDialog(
        severity=AlertSeverity.INFORMATION,
        title="Review import",
        message="Read the detail before continuing.",
    )
    confirmation = ModalAlertDialog(
        severity=AlertSeverity.CRITICAL,
        title="Delete model",
        message="Delete this model from this device?",
        confirm_text="Delete Model",
        destructive=destructive,
    )
    qtbot.addWidget(acknowledgement)
    qtbot.addWidget(confirmation)
    acknowledgement.show()
    confirmation.show()
    qtbot.waitUntil(confirmation.isVisible)

    assert acknowledgement.severity_label.font().pixelSize() == 12
    assert confirmation.severity_label.font().pixelSize() == 14


def test_acknowledgement_enter_accepts(qtbot):
    dialog = _shown_alert(
        qtbot,
        severity=AlertSeverity.INFORMATION,
        title="Project saved",
        message="Your project was saved successfully.",
    )

    qtbot.keyClick(dialog, Qt.Key.Key_Return)

    assert dialog.result() == dialog.DialogCode.Accepted


def test_acknowledgement_escape_rejects(qtbot):
    dialog = _shown_alert(
        qtbot,
        title="Review import",
        message="Read the detail before continuing.",
    )

    qtbot.keyClick(dialog, Qt.Key.Key_Escape)

    assert dialog.result() == dialog.DialogCode.Rejected


def test_short_alert_fits_content_without_fixed_vertical_gaps(qtbot):
    dialog = ModalAlertDialog(
        severity=AlertSeverity.WARNING,
        title="Storage warning",
        message="Storage is almost full.",
    )
    qtbot.addWidget(dialog)

    assert 420 <= dialog.width() <= 640
    assert dialog.height() < 210


def test_short_descriptive_alert_keeps_footer_close_to_message(qtbot):
    dialog = _shown_alert(
        qtbot,
        title="Review import settings",
        message="One or more imported values need your review.",
    )

    footer_gap = (
        dialog.acknowledge_button.mapTo(dialog, QPoint(0, 0)).y()
        - dialog.message_label.geometry().bottom()
        - 1
    )

    assert footer_gap >= 0
    assert footer_gap <= dialog.acknowledge_button.height()


def test_long_alert_uses_bounded_scrollable_message_view(qtbot):
    dialog = _shown_alert(
        qtbot,
        severity=AlertSeverity.CRITICAL,
        title="Resource report",
        message="A detailed resource diagnostic line.\n" * 40,
    )

    assert dialog.message_scroll_area is not None
    assert dialog.message_scroll_area.maximumHeight() == 320
    assert "background-color: transparent" in dialog.message_scroll_area.styleSheet()
    assert dialog.width() <= 640
    icon, title = _heading(dialog)
    assert icon.y() == title.y()
    assert dialog.message_scroll_area.x() == title.x()
    scroll_bar = dialog.message_scroll_area.verticalScrollBar()
    assert scroll_bar is not None and scroll_bar.maximum() > 0
    scroll_bar.setValue(scroll_bar.maximum())
    assert scroll_bar.value() == scroll_bar.maximum()


def test_confirmation_keeps_cancel_as_default_and_escape_returns_rejected(qtbot):
    dialog = _shown_delete_confirmation(qtbot, cancel_text="Cancel")

    assert dialog.confirm_button is not None
    assert dialog.cancel_button is not None
    assert dialog.cancel_button.isDefault()

    qtbot.keyClick(dialog, Qt.Key.Key_Escape)

    assert dialog.result() == dialog.DialogCode.Rejected


def _shown_delete_confirmation(qtbot, **options):
    dialog = _shown_alert(
        qtbot,
        title="Delete model",
        message="Delete this model from this device?",
        confirm_text="Delete Model",
        destructive=True,
        **options,
    )
    return dialog


def test_confirmation_cancel_stays_default_after_show(qtbot):
    dialog = _shown_delete_confirmation(qtbot)

    assert dialog.cancel_button is not None
    assert dialog.cancel_button.isDefault()


def test_destructive_confirmation_click_accepts(qtbot):
    dialog = _shown_delete_confirmation(qtbot)

    assert dialog.confirm_button is not None
    qtbot.mouseClick(dialog.confirm_button, Qt.MouseButton.LeftButton)

    assert dialog.result() == dialog.DialogCode.Accepted


@pytest.mark.parametrize("approve", [False, True])
def test_public_confirmation_releases_dialog_and_returns_decision(
    qtbot, allow_real_modals, approve
):
    parent = QWidget()
    qtbot.addWidget(parent)

    def decide():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, ModalAlertDialog)
        try:
            confirm, cancel = dialog.confirm_button, dialog.cancel_button
            assert confirm is not None and cancel is not None
            assert confirm.text() == "Delete"
            assert confirm.objectName() == "ModalDestructiveConfirmButton"
            (confirm if approve else cancel).click()
            assert not dialog.isVisible()
        finally:
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, decide)
    assert (
        ask_confirmation(
            parent,
            severity=AlertSeverity.WARNING,
            title="Delete",
            message="Delete this item?",
            confirm_text="Delete",
            destructive=True,
        )
        is approve
    )
    qtbot.waitUntil(lambda: not parent.findChildren(ModalAlertDialog), timeout=500)


@pytest.mark.parametrize(
    ("severity", "label"),
    [
        (AlertSeverity.INFORMATION, "Information"),
        (AlertSeverity.WARNING, "Warning"),
        (AlertSeverity.CRITICAL, "Error"),
    ],
)
def test_public_alert_releases_dialog_and_preserves_severity(
    qtbot, allow_real_modals, severity, label
):
    parent = QWidget()
    qtbot.addWidget(parent)

    def acknowledge():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, ModalAlertDialog)
        try:
            assert dialog.severity_label.text() == label
            assert dialog.windowTitle() == "Review"
            assert dialog.message_label.text() == "Selected values."
            assert dialog.confirm_button is None
            dialog.acknowledge_button.click()
            assert not dialog.isVisible()
        finally:
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, acknowledge)
    if severity == AlertSeverity.INFORMATION:
        show_alert(
            parent, severity=severity, title="Review", message="Selected values."
        )
    elif severity == AlertSeverity.WARNING:
        show_warning(parent, "Review", "Selected values.")
    else:
        show_error(parent, "Review", "Selected values.")
    qtbot.waitUntil(lambda: not parent.findChildren(ModalAlertDialog), timeout=500)
