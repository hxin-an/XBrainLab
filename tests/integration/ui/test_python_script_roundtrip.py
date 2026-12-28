"""Round trip a real EEG waveform through Python, the GUI, and an exported file."""

import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication

from tests.integration.ui.script_desktop import (
    EEG,
    ROOT,
    choose_script_file,
    open_editor,
    open_preprocess,
)
from XBrainLab import Session
from XBrainLab.ui.dialogs.preprocess.resampling_dialog import ResampleDialog
from XBrainLab.ui.dialogs.python_script_dialog import PythonScriptDialog
from XBrainLab.ui.main_window import MainWindow


@pytest.mark.parametrize("rate", [100, 128.75])
def test_python_gui_export_replays_the_signal_in_a_new_interpreter(
    qtbot, monkeypatch, tmp_path, rate
):
    session = Session()
    session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
    session.filter(1, 40)
    script = tmp_path / "my_study.py"

    def choose_rate(dialog):
        dialog.sfreq_spin.setValue(rate)
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(ResampleDialog, "exec", choose_rate)
    choose_script_file(monkeypatch, script)
    errors = []

    def use_desktop():
        window = next(
            w for w in QApplication.topLevelWidgets() if isinstance(w, MainWindow)
        )
        try:
            assert window.study is session.study
            panel = open_preprocess(qtbot, window)
            panel.sidebar.btn_resample.click()
            status = window.statusBar()
            assert status is not None
            qtbot.waitUntil(
                lambda: status.currentMessage() == "Resampling applied.",
                timeout=30_000,
            )
            preview = open_editor(qtbot, window)
            assert preview is window.findChild(PythonScriptDialog)
            assert preview.isVisible() and preview.export_button.isEnabled(), (
                preview.status_label.text()
            )
            preview.export_button.click()
            assert script.read_text(encoding="utf-8") == preview.preview.toPlainText()
            preview.close()
        except Exception as exc:
            errors.append(exc)
        finally:
            window.close()

    QTimer.singleShot(0, use_desktop)
    session.show_ui()
    if errors:
        raise errors[0]

    waveform = session.study.preprocessed_data_list[0]
    assert waveform.get_mne().info["sfreq"] == rate
    assert f"session.resample(rate={rate})" in script.read_text(encoding="utf-8")
    target = tmp_path / "replayed.npz"
    child = (
        "import runpy, sys, numpy as np\n"
        "session = runpy.run_path(sys.argv[1])['build_session']()\n"
        "recording = session.study.preprocessed_data_list[0]\n"
        "np.savez(sys.argv[2], data=recording.get_mne().get_data(), "
        "rate=recording.get_sfreq(), history=recording.get_preprocess_history(), "
        "path=recording.get_filepath(), channels=recording.get_mne().ch_names)\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")])

    def replay():
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", child, str(script), str(target)],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return np.load(target)

    with replay() as saved:
        np.testing.assert_allclose(
            saved["data"], waveform.get_mne().get_data(), rtol=1e-12, atol=1e-15
        )
        assert saved["rate"] == rate
        assert saved["history"].tolist() == waveform.get_preprocess_history()
        assert Path(str(saved["path"])) == EEG
        assert saved["channels"].tolist() == waveform.get_mne().ch_names

    lines = script.read_text(encoding="utf-8").splitlines(keepends=True)
    line_idx = next(i for i, line in enumerate(lines) if "session.filter(" in line)
    assert "40" in lines[line_idx]
    lines[line_idx] = lines[line_idx].replace("40", "15")
    script.write_text("".join(lines), encoding="utf-8")
    with replay() as changed:
        difference = changed["data"] - waveform.get_mne().get_data()
        assert np.max(np.abs(difference)) > 1e-8
