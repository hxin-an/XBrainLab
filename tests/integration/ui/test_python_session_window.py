"""Exercise a script-owned and host-owned event loop in fresh Python processes."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("mode", ["embedded", "standalone"])
def test_session_window_returns_to_python(mode, tmp_path):
    root = Path(__file__).resolve().parents[3]
    subprocess.run(  # noqa: S603
        [sys.executable, __file__, mode],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": str(root),
            "QT_QPA_PLATFORM": "offscreen",
            "XBRAINLAB_CONFIG_DIR": str(tmp_path),
        },
        check=True,
        timeout=65,
    )


def _run_window(mode):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    # Establish the caller's exception hook before the first GUI import.
    def host_hook(exc_type, value, tb):
        sys.__excepthook__(exc_type, value, tb)

    sys.excepthook = host_hook
    from XBrainLab import Session
    from XBrainLab.backend.application.runtime import get_application_service
    from XBrainLab.ui.dialogs.python_script_dialog import PythonScriptDialog
    from XBrainLab.ui.main_window import MainWindow, global_exception_handler

    session = Session()
    assert sys.excepthook is host_hook
    source = (
        Path(__file__).resolve().parents[3]
        / "tests/fixtures/data/multiformat/A01T-mini-real_raw.fif"
    )
    session.import_data(source, choices={"skip_labels": True}, confirmed=True)
    original = get_application_service(session.study)
    shown = []
    previews = []
    actual_show = MainWindow.show

    def close_after_show(window):
        shown.append((window.study, sys.excepthook))
        actual_show(window)
        window.script_btn.click()

        def read_preview():
            dialog = window.findChild(PythonScriptDialog)
            if dialog is None:
                QTimer.singleShot(10, read_preview)
                return
            previews.append(
                (dialog.export_button.isEnabled(), dialog.status_label.text())
            )
            dialog.close()
            window.close()

        QTimer.singleShot(0, read_preview)

    MainWindow.show = close_after_show
    if mode == "embedded":
        app = QApplication([])
        completed = []

        def return_to_host():
            session.show_ui()
            QTimer.singleShot(0, finish_host)

        def finish_host():
            completed.append(True)
            app.quit()

        QTimer.singleShot(0, return_to_host)
        app.exec()
        assert completed
        expected_hook = host_hook
    else:
        session.show_ui()
        expected_hook = global_exception_handler

    assert shown == [(session.study, expected_hook)]
    assert sys.excepthook is host_hook
    assert original.is_closed
    session.resample(100)
    assert session.study.preprocessed_data_list[0].get_sfreq() == 100
    session.show_ui()
    assert shown[1] == (session.study, expected_hook)
    assert sys.excepthook is host_hook
    assert previews[0] == (True, "")
    enabled, blocker = previews[1]
    assert not enabled and "no applied import review" in blocker


if __name__ == "__main__":
    _run_window(sys.argv[1])
