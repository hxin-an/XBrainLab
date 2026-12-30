"""Shared real window and study before the first panel is requested."""

from unittest.mock import patch

import pytest


@pytest.fixture
def make_main_window(qtbot):
    """Release each real desktop's commands before the next test starts."""
    from PyQt6 import sip

    from XBrainLab.backend.study import Study
    from XBrainLab.ui.async_command_runner import application_command_registry
    from XBrainLab.ui.main_window import MainWindow

    windows = []

    def create(study=None, window_type=MainWindow):
        window = window_type(Study() if study is None else study)
        windows.append(window)
        return window

    yield create
    registry = application_command_registry()
    for window in windows:
        if not sip.isdeleted(window):
            window.close()
            window.deleteLater()
        qtbot.waitUntil(lambda owner=window: registry.active_count(owner) == 0)


@pytest.fixture
def make_lazy_window(make_main_window):
    """Hold first load and prewarming only while the desktop is constructed."""
    from XBrainLab.ui.main_window import MainWindow

    def create(window_type=MainWindow):
        with (
            patch.object(window_type, "_schedule_initial_panel_load"),
            patch.object(window_type, "_schedule_startup_prewarm"),
        ):
            return make_main_window(window_type=window_type)

    return create


@pytest.fixture
def lazy_window(make_lazy_window):
    return make_lazy_window()


@pytest.fixture
def queued_imports(monkeypatch):
    """Hold real desktop import workers until tests run them or inject a fault."""
    from PyQt6.QtCore import QThreadPool

    from XBrainLab.ui import main_window

    workers = []
    pool = QThreadPool()
    monkeypatch.setattr(pool, "start", workers.append)
    monkeypatch.setattr(main_window, "_require_global_thread_pool", lambda: pool)
    return workers


@pytest.fixture
def modal_alerts(monkeypatch):
    """Inspect the constructed alert and decline any unexpected confirmation."""
    from XBrainLab.ui.components.modal_presentation import ModalAlertDialog

    alerts = []
    confirmations = []

    def dismiss(dialog):
        if dialog.is_confirmation:
            confirmations.append(dialog.windowTitle())
        alerts.append(
            (
                dialog.parentWidget(),
                dialog._severity,
                dialog.windowTitle(),
                dialog.message_label.text(),
            )
        )
        return dialog.DialogCode.Rejected

    monkeypatch.setattr(ModalAlertDialog, "exec", dismiss)
    yield alerts
    assert not confirmations


@pytest.fixture
def motor_imagery_names():
    return {
        0: "Left hand motor imagery",
        1: "Right hand motor imagery",
        2: "Both feet motor imagery",
        3: "Tongue movement motor imagery",
    }


@pytest.fixture
def choose_standard_montage(tmp_path, monkeypatch):
    """Drive the real mapping dialog, keeping its saved mapping local to the test."""
    import numpy as np
    from PyQt6.QtCore import QSettings
    from PyQt6.QtWidgets import QComboBox

    from XBrainLab.ui.dialogs.visualization.montage_picker_dialog import (
        PickMontageDialog,
    )

    def choose(dialog):
        dialog.settings = QSettings(
            str(tmp_path / "montage.ini"), QSettings.Format.IniFormat
        )
        dialog.show_mapping_page()
        dialog.montage_combo.setCurrentText("standard_1020")
        assert dialog.table is not None
        for row, channel in enumerate(dialog.channel_names):
            combo = dialog.table.cellWidget(row, 1)
            assert isinstance(combo, QComboBox)
            combo.setCurrentText(channel)
        assert dialog.apply_button is not None and dialog.apply_button.isEnabled()
        dialog.apply_button.click()
        assert isinstance(dialog.get_result()[1], np.ndarray)
        return dialog.result()

    monkeypatch.setattr(PickMontageDialog, "exec", choose)


@pytest.fixture
def choose_eeg_file(monkeypatch):
    """Exercise the real EEG chooser with a test file instead of a native picker."""
    from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
        EegSourceChooserDialog,
    )

    def choose(path):
        def select(dialog):
            assert isinstance(dialog._start_directory, str)
            dialog._choose_files = lambda: (path,)
            dialog.choose_files_button.click()
            dialog.accept()
            assert dialog.get_result() is not None
            assert dialog.get_result().paths == (path,)
            return dialog.result()

        monkeypatch.setattr(EegSourceChooserDialog, "exec", select)

    return choose


@pytest.fixture
def local_saliency_meshes(tmp_path, monkeypatch):
    """Exercise production mesh lookup and scaling with local PLY files."""
    import pyvista as pv

    from XBrainLab.backend.visualization import saliency_3d_engine

    models = tmp_path / "3Dmodel"
    models.mkdir()
    # Head coordinates use metres and brain coordinates use millimetres.
    for filename, radius in (("head.ply", 0.125), ("brain.ply", 100.0)):
        mesh = pv.Sphere(radius=radius)
        assert mesh is not None
        mesh.save(models / filename)
    monkeypatch.setattr(
        saliency_3d_engine, "__file__", str(tmp_path / "saliency_3d_engine.py")
    )
