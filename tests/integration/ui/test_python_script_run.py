"""An edited workflow publishes into the visible Preprocess panel only on success."""

from contextlib import closing
from pathlib import Path
from threading import Event

import numpy as np
import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog

from tests.integration import script_study as scripts
from XBrainLab import Session
from XBrainLab.ui.main_window import MainWindow
from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel

EEG = (
    Path(__file__).resolve().parents[3]
    / "tests/fixtures/data/multiformat/A01T-mini-real_raw.fif"
)


@pytest.fixture
def session():
    with closing(Session()) as active:
        yield active


def _window(qtbot, session):
    window = MainWindow(session.study)
    qtbot.addWidget(window)
    window.show()
    return window


def _open_editor(qtbot, window):
    window.script_btn.click()
    return _wait_for_editor(qtbot, window)


def _wait_for_editor(qtbot, window):
    controller = window._python_script_run
    assert controller is not None
    qtbot.waitUntil(lambda: controller.dialog is not None)
    assert controller.dialog is not None
    return controller.dialog


def _load_script(editor, monkeypatch, path):
    def choose(picker):
        picker.selectFile(str(path))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QFileDialog, "exec", choose)
    editor.open_button.click()


def _run_script(qtbot, window, editor):
    editor.run_button.click()
    assert editor.run_button.text() == "Run" and not editor.status_label.isVisible()
    qtbot.waitUntil(
        lambda: window._python_script_run is None or not window._python_script_run.busy,
        timeout=30_000,
    )
    assert window._python_script_run is None, editor.open_error.text()


def test_edited_script_replaces_visible_signal_and_preserves_a_failed_draft(
    qtbot, session
):
    session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
    session.filter(1, 40)
    window = _window(qtbot, session)
    window.nav_btns[1].click()
    qtbot.waitUntil(lambda: isinstance(window.stack.currentWidget(), PreprocessPanel))
    panel = window.stack.currentWidget()
    assert isinstance(panel, PreprocessPanel)
    assert getattr(window, "preprocess_panel", None) is panel
    assert panel.sidebar is not None
    history = panel.history_widget.history_list

    original = session.study.preprocessed_data_list[0].get_mne().get_data()
    assert isinstance(original, np.ndarray)
    editor = _open_editor(qtbot, window)
    source = editor.preview.toPlainText()
    assert "high_freq=40" in source
    edited = source.replace("high_freq=40", "high_freq=30")
    editor.preview.setPlainText(edited)
    _run_script(qtbot, window, editor)
    recording = session.study.preprocessed_data_list[0]
    steps = recording.get_preprocess_history()
    assert len(steps) == 1 and "30" in steps[0]

    def assert_history():
        assert history.count() == 1
        item = history.item(0)
        assert item is not None and item.text() == steps[0]

    qtbot.waitUntil(assert_history)
    assert window.stack.currentWidget() is panel
    assert getattr(window, "preprocess_panel", None) is panel
    assert window.study is session.study
    updated = recording.get_mne().get_data()
    assert isinstance(updated, np.ndarray)
    assert np.max(np.abs(original - updated)) > 1e-8
    times, displayed = panel.preview_widget.time_current_curve.getData()
    channel = panel.preview_widget.chan_combo.currentText()
    ch_index = recording.get_mne().ch_names.index(channel)
    indices = np.rint(times * recording.get_sfreq()).astype(int)
    np.testing.assert_allclose(displayed, updated[ch_index, indices] * 1e6)

    editor = _open_editor(qtbot, window)
    assert "high_freq=30" in editor.preview.toPlainText()
    _run_script(qtbot, window, editor)
    latest = session.study.preprocessed_data_list[0]
    np.testing.assert_array_equal(latest.get_mne().get_data(), updated)
    assert latest.get_preprocess_history() == steps

    editor = _open_editor(qtbot, window)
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
    _run_script(qtbot, window, editor)
    window.close()


@pytest.mark.parametrize(
    "close_window", [False, True], ids=["edit-study", "close-desktop"]
)
def test_stale_or_closing_destination_rejects_background_script(
    qtbot, tmp_path, close_window, session
):
    session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
    window = _window(qtbot, session)
    editor = _open_editor(qtbot, window)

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
    controller = window._python_script_run
    assert controller is not None and not controller.busy
    editor.close()
    window.close()


def test_opened_bids_script_applies_external_event_classes_to_empty_window(
    qtbot, tmp_path, monkeypatch, session
):
    from tests.integration.data_interpretation_support import (
        flash_class_event_samples,
        flash_trial_choices,
        write_flash_bids,
    )

    root, eeg, events = write_flash_bids(tmp_path)
    eeg.with_suffix(".json").write_text('{"RecordingType":"continuous"}')
    script = tmp_path / "reviewed.py"
    script.write_text(
        "from XBrainLab import Session\nfrom pathlib import Path\n"
        "def build_session():\n"
        "    session = Session()\n"
        f"    session.import_data(Path(__file__).parent / {root.name!r}, "
        f"source_hint='bids', choices={flash_trial_choices(eeg, events)!r}, confirmed=True)\n"
        "    return session\n"
        "if __name__ == '__main__':\n    raise AssertionError('opened another window')\n",
        encoding="utf-8",
    )
    window = _window(qtbot, session)
    editor = _open_editor(qtbot, window)

    _load_script(editor, monkeypatch, script)
    assert not session.study.loaded_data_list
    _run_script(qtbot, window, editor)
    assert flash_class_event_samples(scripts.backend(session)) == {
        "Target 0": [100],
        "Target 1": [300],
    }
    assert session.study.loaded_data_list[0].get_subject_name() == "01"
    window.close()


@pytest.mark.usefixtures("allow_real_modals")
def test_cancelling_downstream_replacement_does_not_start_the_script(
    qtbot, tmp_path, monkeypatch, session
):
    from XBrainLab.ui.components.modal_presentation import ModalAlertDialog

    eeg = tmp_path / "motor-raw.fif"
    scripts.write_eeg(eeg)
    session.import_data(eeg, choices={"skip_labels": True}, confirmed=True)
    service = scripts.backend(session)
    source = scripts.export(service)
    assert service.execute(scripts.manual_montage()).ok
    marker = tmp_path / "ran"
    file = tmp_path / "replace.py"
    file.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + source
    )
    window = _window(qtbot, session)
    editor = _open_editor(qtbot, window)

    _load_script(editor, monkeypatch, file)
    opened = editor.preview.toPlainText()

    button_states = []

    def respond(accept):
        alert = QApplication.activeModalWidget()
        assert isinstance(alert, ModalAlertDialog)
        cancel, confirm = alert.cancel_button, alert.confirm_button
        assert cancel is not None and confirm is not None
        button_states.append(
            (cancel.geometry().right() < confirm.geometry().left(), cancel.isDefault())
        )
        (confirm if accept else cancel).click()

    QTimer.singleShot(0, lambda: respond(False))
    editor.run_button.click()
    assert button_states == [(True, True)]
    assert not marker.exists()
    assert editor.isVisible() and editor.preview.toPlainText() == opened
    assert service.get_state().electrode_layout.source == "manual"
    QTimer.singleShot(0, lambda: respond(True))
    _run_script(qtbot, window, editor)
    assert marker.is_file() and service.get_state().electrode_layout.source != "manual"
    window.close()


@pytest.mark.parametrize("during_read", ["open", "change_recipe", "close"])
def test_slow_recipe_preview_keeps_desktop_responsive(
    qtbot, tmp_path, monkeypatch, during_read, session
):
    recipe = tmp_path / "review.json"
    scripts.save_recipe(EEG, recipe)

    started, heartbeat = Event(), Event()
    open_file = Path.open
    observations = []

    def wait_for_desktop(path, *args, **kwargs):
        if path == recipe and args == ("rb",):
            started.set()
            observations.append(heartbeat.wait(timeout=2))
        return open_file(path, *args, **kwargs)

    session.load_recipe(recipe, confirmed=True)
    window = _window(qtbot, session)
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
    try:
        window.script_btn.click()
        qtbot.waitUntil(lambda: bool(observations), timeout=5000)
    finally:
        timer.stop()
        heartbeat.set()
    assert observations == [True]
    if during_read == "close":
        qtbot.waitUntil(lambda: not window.isVisible())
        assert window._python_script_run is None
        return
    dialog = _wait_for_editor(qtbot, window)
    if during_read == "change_recipe":
        assert "recipe" in dialog.status_label.text().lower()
        assert not dialog.export_button.isEnabled()
    else:
        assert "session.load_recipe(" in dialog.preview.toPlainText()
    dialog.close()
    window.close()


def test_empty_preview_does_not_replace_a_newly_loaded_study(qtbot, monkeypatch):
    captured, release = Event(), Event()
    with scripts.analysis() as (session, service):
        preview = service.get_python_script_preview

        def wait_for_import():
            result = preview()
            captured.set()
            release.wait(timeout=5)
            return result

        monkeypatch.setattr(service, "get_python_script_preview", wait_for_import)
        window = _window(qtbot, session)
        window.script_btn.click()
        try:
            qtbot.waitUntil(captured.is_set)
            session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
        finally:
            release.set()
        dialog = _wait_for_editor(qtbot, window)
        assert (
            dialog.status_label.text()
            == "Updating study. Reopen Python Script in a moment."
        )
        assert not dialog.export_button.isEnabled()
        dialog.close()
        window.close()
