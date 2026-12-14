"""Shared GUI interactions for real Python workflow tests."""

from pathlib import Path

from PyQt6.QtWidgets import QDialog, QFileDialog

from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel

ROOT = Path(__file__).resolve().parents[3]
EEG = ROOT / "tests/fixtures/data/multiformat/A01T-mini-real_raw.fif"


def open_editor(qtbot, window):
    window.script_btn.click()
    return wait_for_editor(qtbot, window)


def wait_for_editor(qtbot, window):
    controller = window._python_script_run
    assert controller is not None
    qtbot.waitUntil(lambda: controller.dialog is not None)
    assert controller.dialog is not None
    return controller.dialog


def choose_script_file(monkeypatch, path):
    def choose(picker):
        picker.selectFile(str(path))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QFileDialog, "exec", choose)


def open_preprocess(qtbot, window):
    window.nav_btns[1].click()
    qtbot.waitUntil(lambda: isinstance(window.stack.currentWidget(), PreprocessPanel))
    panel = window.stack.currentWidget()
    assert isinstance(panel, PreprocessPanel)
    assert getattr(window, "preprocess_panel", None) is panel
    assert panel.sidebar is not None
    return panel
