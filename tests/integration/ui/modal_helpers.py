"""Shared helpers for driving real modal Qt surfaces in integration tests."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget

from XBrainLab.ui.components.modal_presentation import AlertSeverity, ModalAlertDialog


def visible_modal_dialog() -> QWidget | None:
    """Return the active modal or the one settled visible modal surface.

    Qt's offscreen platform can lose ``activeModalWidget()`` while an
    application-modal loading dialog hands ownership to an already-visible
    preview dialog. A user can still see and interact with that preview, so a
    UI driver should follow the unambiguous visible modal surface instead of
    waiting forever on platform bookkeeping.
    """
    active_modal = QApplication.activeModalWidget()
    if active_modal is not None and active_modal.isVisible():
        return active_modal
    visible_modals = [
        widget
        for widget in QApplication.topLevelWidgets()
        if isinstance(widget, QDialog) and widget.isVisible() and widget.isModal()
    ]
    return visible_modals[0] if len(visible_modals) == 1 else None


@contextmanager
def capture_modal_alerts():
    """Report any unexpected alert and release its blocking event loop."""
    messages = []

    def dismiss_alert():
        dialog = visible_modal_dialog()
        if isinstance(dialog, (ModalAlertDialog, QMessageBox)):
            text = (
                dialog.text()
                if isinstance(dialog, QMessageBox)
                else dialog.message_label.text()
            )
            critical = (
                dialog.icon() == QMessageBox.Icon.Critical
                if isinstance(dialog, QMessageBox)
                else dialog._severity is AlertSeverity.CRITICAL
            )
            messages.append((dialog.windowTitle(), text, critical))
            dialog.reject()

    timer = QTimer()
    timer.timeout.connect(dismiss_alert)
    timer.start(20)
    try:
        yield messages
    finally:
        timer.stop()


@contextmanager
def answer_dialogs(
    *steps, expected_result=QDialog.DialogCode.Accepted, timeout_ms=15_000
):
    """Drive real exec loops, including the split preview nested in step one."""
    pending = list(steps)
    answering: list[QDialog] = []
    errors = []
    timer = QTimer()
    timer.setSingleShot(True)
    watchdog = QTimer()

    def advance():
        dialog = visible_modal_dialog()
        kind, respond = pending[0]
        # Capture can pump events mid-answer. Only a different dialog can be nested.
        if (
            not isinstance(dialog, QDialog)
            or not isinstance(dialog, kind)
            or any(dialog is active for active in answering)
        ):
            timer.start(10)
            return
        pending.pop(0)
        answering.append(dialog)
        if pending:
            timer.start(10)
        try:
            result = respond(dialog)
            assert result == expected_result
        except (Exception, pytest.fail.Exception) as exc:
            errors.append(exc)
            dialog.reject()
        finally:
            answering.pop()

    def abort():
        dialog = visible_modal_dialog()
        errors.append(
            TimeoutError(
                f"Walkthrough stalled at {type(dialog).__name__} with {len(pending)} response(s) pending"
            )
        )
        if isinstance(dialog, QDialog):
            dialog.reject()

    timer.timeout.connect(advance)
    watchdog.timeout.connect(abort)
    timer.start(10)
    watchdog.start(timeout_ms)
    try:
        yield
    finally:
        timer.stop()
        watchdog.stop()
    if errors:
        raise errors[0]
    assert not pending, [kind.__name__ for kind, _ in pending]
