"""Nested event loops during wizard capture must not advance a dialog twice."""

from PyQt6.QtWidgets import QDialog

from . import modal_helpers


def test_answering_is_reentrant_only_for_a_different_dialog(
    qtbot, monkeypatch, allow_real_modals
):
    outer, nested = QDialog(), QDialog()
    visible = modal_helpers.visible_modal_dialog
    polls = []

    def observe():
        dialog = visible()
        polls.append(dialog)
        return dialog

    def capture(dialog):
        # Simulate a screenshot processing Qt events until the next polling tick.
        qtbot.waitUntil(lambda: polls.count(outer) >= 2)
        assert dialog.isVisible()
        assert nested.exec() == QDialog.DialogCode.Accepted
        dialog.accept()

    def confirm(dialog):
        assert dialog is nested
        dialog.accept()

    monkeypatch.setattr(modal_helpers, "visible_modal_dialog", observe)
    with modal_helpers.answer_dialogs(
        (QDialog, capture), (QDialog, confirm), expected_result=None, timeout_ms=2000
    ):
        outer.exec()
    assert outer.result() == QDialog.DialogCode.Accepted
