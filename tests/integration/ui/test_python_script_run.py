"""An edited workflow publishes into the visible Preprocess panel only on success."""

from contextlib import closing
from pathlib import Path
from threading import Event

import numpy as np
import pytest
from PyQt6.QtCore import QTimer

from XBrainLab import Session
from XBrainLab.backend.application.commands import SaveInterpretationRecipeCommand
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.ui.main_window import MainWindow

EEG = (
    Path(__file__).resolve().parents[3]
    / "tests/fixtures/data/multiformat/A01T-mini-real_raw.fif"
)


def test_edited_script_replaces_visible_signal_and_preserves_a_failed_draft(qtbot):
    session = Session()
    session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
    session.filter(1, 40)
    window = MainWindow(session.study)
    qtbot.addWidget(window)
    window.show()
    window.nav_btns[1].click()
    qtbot.waitUntil(lambda: hasattr(window.preprocess_panel, "sidebar"))
    panel = window.preprocess_panel
    history = panel.history_widget.history_list

    def open_editor():
        window.script_btn.click()
        qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
        return window._python_script_run.dialog

    def run_to_completion(editor):
        editor.run_button.click()
        assert editor.run_button.text() == "Run" and not editor.status_label.isVisible()
        qtbot.waitUntil(
            lambda: window._python_script_run is None
            or not window._python_script_run.busy,
            timeout=30_000,
        )
        assert window._python_script_run is None, editor.open_error.text()

    original = session.study.preprocessed_data_list[0].get_mne().get_data()
    editor = open_editor()
    source = editor.preview.toPlainText()
    assert "high_freq=40" in source
    edited = source.replace("high_freq=40", "high_freq=30")
    editor.preview.setPlainText(edited)
    run_to_completion(editor)
    recording = session.study.preprocessed_data_list[0]
    steps = recording.get_preprocess_history()
    assert len(steps) == 1 and "30" in steps[0]
    qtbot.waitUntil(lambda: history.count() == 1 and history.item(0).text() == steps[0])
    assert window.preprocess_panel is panel and window.study is session.study
    updated = recording.get_mne().get_data()
    assert np.max(np.abs(original - updated)) > 1e-8
    times, displayed = panel.preview_widget.time_current_curve.getData()
    channel = panel.preview_widget.chan_combo.currentText()
    ch_index = recording.get_mne().ch_names.index(channel)
    indices = np.rint(times * recording.get_sfreq()).astype(int)
    np.testing.assert_allclose(displayed, updated[ch_index, indices] * 1e6)

    editor = open_editor()
    assert "high_freq=30" in editor.preview.toPlainText()
    run_to_completion(editor)
    latest = session.study.preprocessed_data_list[0]
    np.testing.assert_array_equal(latest.get_mne().get_data(), updated)
    assert latest.get_preprocess_history() == steps

    editor = open_editor()
    draft = edited.replace(
        "    return session", '    raise ValueError("draft failed")\n    return session'
    )
    editor.preview.setPlainText(draft)
    editor.run_button.click()
    qtbot.waitUntil(lambda: editor.open_error.isVisible(), timeout=30_000)
    assert "draft failed" in editor.open_error.text()
    assert (
        'raise ValueError("draft failed")' in editor.preview.textCursor().selectedText()
    )
    assert editor.preview.toPlainText() == draft and editor.run_button.isEnabled()
    assert session.study.preprocessed_data_list[0] is latest
    np.testing.assert_array_equal(latest.get_mne().get_data(), updated)
    # Correct the highlighted draft and retry in the same dialog.
    editor.preview.setPlainText(edited)
    run_to_completion(editor)
    window.close()


@pytest.mark.parametrize(
    "close_window", [False, True], ids=["edit-study", "close-desktop"]
)
def test_stale_or_closing_destination_rejects_background_script(
    qtbot, tmp_path, close_window
):
    session = Session()
    session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
    window = MainWindow(session.study)
    qtbot.addWidget(window)
    window.show()
    window.script_btn.click()
    qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
    editor = window._python_script_run.dialog

    # Coordinate with real Python on its worker without delaying the GUI thread.
    marker = tmp_path / "continue"
    pause = (
        "    from pathlib import Path\n"
        "    from time import monotonic, sleep\n"
        "    deadline = monotonic() + 15\n"
        f"    while not Path({str(marker)!r}).exists():\n"
        "        if monotonic() > deadline:\n"
        "            raise TimeoutError('test did not release the script')\n"
        "        sleep(0.03)\n"
    )
    editor.preview.setPlainText(
        editor.preview.toPlainText().replace(
            "    return session", pause + "    return session"
        )
    )
    editor.run_button.click()
    try:
        assert window.background_work_snapshot()["remaining_workers"] >= 1
        assert not editor.close()
        qtbot.waitUntil(lambda: editor.run_button.text() == "Running…")
        assert not editor.status_label.isVisible()
        if close_window:
            assert not window.close()
            assert window.isVisible()
        else:
            session.resample(100)
    finally:
        marker.touch()
    if close_window:
        qtbot.waitUntil(lambda: not window.isVisible(), timeout=30_000)
        assert session.study.preprocessed_data_list[0].get_sfreq() == 250
        return
    qtbot.waitUntil(lambda: editor.open_error.isVisible(), timeout=30_000)
    assert "test did not release" not in editor.open_error.text()
    assert session.study.preprocessed_data_list[0].get_sfreq() == 100
    assert window._python_script_run.busy is False
    editor.close()
    window.close()


def test_opened_bids_script_applies_external_event_classes_to_empty_window(
    qtbot, tmp_path, monkeypatch
):
    from PyQt6.QtWidgets import QDialog, QFileDialog

    from tests.integration.io.test_bids_timestamp_label_field import (
        _choices,
        _class_event_samples,
        _write_brainvision_bids_with_generic_flash_codes,
    )
    from XBrainLab.backend.application.runtime import get_application_service

    root, eeg, events = _write_brainvision_bids_with_generic_flash_codes(tmp_path)
    eeg.with_suffix(".json").write_text('{"RecordingType":"continuous"}')
    script = tmp_path / "reviewed.py"
    script.write_text(
        "from XBrainLab import Session\nfrom pathlib import Path\n"
        "def build_session():\n"
        "    session = Session()\n"
        f"    session.import_data(Path(__file__).parent / {root.name!r}, "
        f"source_hint='bids', choices={_choices(eeg, events)!r}, confirmed=True)\n"
        "    return session\n"
        "if __name__ == '__main__':\n    raise AssertionError('opened another window')\n",
        encoding="utf-8",
    )
    session = Session()
    window = MainWindow(session.study)
    qtbot.addWidget(window)
    window.show()
    window.script_btn.click()
    qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
    editor = window._python_script_run.dialog

    def choose_file(picker):
        picker.selectFile(str(script))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QFileDialog, "exec", choose_file)
    editor.open_button.click()
    assert not session.study.loaded_data_list
    editor.run_button.click()
    qtbot.waitUntil(
        lambda: window._python_script_run is None or editor.open_error.isVisible(),
        timeout=30_000,
    )
    assert window._python_script_run is None, editor.open_error.text()
    assert _class_event_samples(get_application_service(session.study)) == {
        "Target 0": [100],
        "Target 1": [300],
    }
    assert session.study.loaded_data_list[0].get_subject_name() == "01"
    window.close()


@pytest.mark.usefixtures("allow_real_modals")
def test_cancelling_downstream_replacement_does_not_start_the_script(
    qtbot, tmp_path, monkeypatch
):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog

    from tests.integration.io.test_python_script_projection import _write_eeg
    from XBrainLab.backend.application.commands import ApplyMontageCommand
    from XBrainLab.backend.application.runtime import get_application_service
    from XBrainLab.ui.components.modal_presentation import ModalAlertDialog

    eeg = tmp_path / "motor-raw.fif"
    _write_eeg(eeg)
    session = Session()
    session.import_data(eeg, choices={"skip_labels": True}, confirmed=True)
    service = get_application_service(session.study)
    source, blocker = service.get_python_script_preview()
    assert not blocker
    assert service.execute(
        ApplyMontageCommand(
            channels=["C3", "Cz", "C4"],
            positions=[(-0.07, 0, 0), (0, 0.07, 0), (0.07, 0, 0)],
        )
    ).ok
    marker = tmp_path / "ran"
    file = tmp_path / "replace.py"
    file.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + source
    )
    window = MainWindow(session.study)
    qtbot.addWidget(window)
    window.show()
    window.script_btn.click()
    qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
    editor = window._python_script_run.dialog

    def choose(picker):
        picker.selectFile(str(file))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QFileDialog, "exec", choose)
    editor.open_button.click()
    opened = editor.preview.toPlainText()

    button_states = []

    def respond(accept):
        alert = QApplication.activeModalWidget()
        assert isinstance(alert, ModalAlertDialog)
        button_states.append(
            (
                alert.cancel_button.geometry().right()
                < alert.confirm_button.geometry().left(),
                alert.cancel_button.isDefault(),
            )
        )
        (alert.confirm_button if accept else alert.cancel_button).click()

    QTimer.singleShot(0, lambda: respond(False))
    editor.run_button.click()
    assert button_states == [(True, True)]
    assert not marker.exists()
    assert editor.isVisible() and editor.preview.toPlainText() == opened
    assert service.get_state().electrode_layout.source == "manual"
    QTimer.singleShot(0, lambda: respond(True))
    editor.run_button.click()
    qtbot.waitUntil(
        lambda: window._python_script_run is None or editor.open_error.isVisible(),
        timeout=30_000,
    )
    assert window._python_script_run is None, editor.open_error.text()
    assert marker.is_file() and service.get_state().electrode_layout.source != "manual"
    window.close()


@pytest.mark.parametrize("during_read", ["open", "change_recipe", "close"])
def test_slow_recipe_preview_keeps_desktop_responsive(
    qtbot, tmp_path, monkeypatch, during_read
):
    recipe = tmp_path / "review.json"
    with closing(Session()) as source:
        source.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
        saved = get_application_service(source.study).execute(
            SaveInterpretationRecipeCommand(str(recipe))
        )
        assert saved.ok, saved.message

    started, heartbeat = Event(), Event()
    open_file = Path.open
    observations = []

    def wait_for_desktop(path, *args, **kwargs):
        if path == recipe and args == ("rb",):
            started.set()
            observations.append(heartbeat.wait(timeout=2))
        return open_file(path, *args, **kwargs)

    with closing(Session()) as session:
        session.load_recipe(recipe, confirmed=True)
        window = MainWindow(session.study)
        qtbot.addWidget(window)
        window.show()
        monkeypatch.setattr(Path, "open", wait_for_desktop)
        timer = QTimer(window)

        def interact():
            if not started.is_set():
                return
            timer.stop()
            owner = window._python_script_run
            window.script_btn.click()
            assert window._python_script_run is owner
            if during_read == "change_recipe":
                recipe.write_text("{}", encoding="utf-8")
            elif during_read == "close":
                window.close()
            heartbeat.set()

        timer.timeout.connect(interact)
        timer.start(10)
        window.script_btn.click()
        qtbot.waitUntil(lambda: bool(observations), timeout=5000)
        assert observations == [True]
        if during_read == "close":
            qtbot.waitUntil(lambda: not window.isVisible())
            assert window._python_script_run is None
            return
        qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
        dialog = window._python_script_run.dialog
        if during_read == "change_recipe":
            assert "recipe" in dialog.status_label.text().lower()
            assert not dialog.export_button.isEnabled()
        else:
            assert "session.load_recipe(" in dialog.preview.toPlainText()
        dialog.close()
        window.close()


def test_empty_preview_does_not_replace_a_newly_loaded_study(qtbot, monkeypatch):
    captured, release = Event(), Event()
    with closing(Session()) as session:
        service = get_application_service(session.study)
        preview = service.get_python_script_preview

        def wait_for_import():
            result = preview()
            captured.set()
            release.wait(timeout=5)
            return result

        monkeypatch.setattr(service, "get_python_script_preview", wait_for_import)
        window = MainWindow(session.study)
        qtbot.addWidget(window)
        window.show()
        window.script_btn.click()
        try:
            qtbot.waitUntil(captured.is_set)
            session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
        finally:
            release.set()
        qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
        dialog = window._python_script_run.dialog
        assert (
            dialog.status_label.text()
            == "Updating study. Reopen Python Script in a moment."
        )
        assert not dialog.export_button.isEnabled()
        dialog.close()
        window.close()
