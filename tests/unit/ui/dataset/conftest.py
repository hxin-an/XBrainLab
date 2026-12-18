"""Small Qt host for tests that exercise the Dataset page with a real Study."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import closing
from unittest.mock import MagicMock

import mne
import numpy as np
import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.application import (
    ReviewInterpretationCommand,
)
from XBrainLab.backend.application.owned_work import OwnedWorkKind
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.dialogs.dataset import (
    data_interpretation_preview_dialog,
)
from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler
from XBrainLab.ui.panels.dataset.panel import DatasetPanel

from .interpretation_support import _ImportPanel, _ImportWindow


@pytest.fixture
def dataset_window(qtbot):
    from tests.unit.ui.panel_support import StudyWindow
    from XBrainLab.backend.study import Study

    window = StudyWindow(Study())
    qtbot.addWidget(window)
    yield window
    window.close_service()


@pytest.fixture
def dataset_panel(qtbot, dataset_window):
    panel = DatasetPanel(parent=dataset_window)
    qtbot.addWidget(panel)
    return panel


@pytest.fixture
def paused_worker(qtbot, request):
    """Hold the backend until a GUI event runs and the result is still pending."""
    ui_thread = threading.current_thread()
    worker_thread = None
    entered = threading.Event()
    release = threading.Event()
    request.addfinalizer(release.set)

    def hold():
        nonlocal worker_thread
        worker_thread = threading.current_thread()
        entered.set()
        # A synchronous dispatch must fail the thread assertion without deadlocking Qt.
        if worker_thread is not ui_thread and not release.wait(timeout=15):
            raise TimeoutError("GUI never released the paused command")

    def resume_after_heartbeat(completed: Callable[[], bool], *, while_paused=None):
        qtbot.waitUntil(entered.is_set)
        assert worker_thread is not ui_thread, "Backend work ran on the GUI thread"
        heartbeat = threading.Event()
        QTimer.singleShot(0, heartbeat.set)
        qtbot.waitUntil(heartbeat.is_set)
        assert not completed(), "Completion was delivered while the backend was paused"
        if while_paused is not None:
            while_paused()
        release.set()

    return hold, resume_after_heartbeat


@pytest.fixture
def import_window(qtbot, review_service):
    window = _ImportWindow(review_service.study)
    qtbot.addWidget(window)
    return window


@pytest.fixture
def visible_import(import_window):
    """Use the product sidebar and presenter with the same Study as the worker."""
    panel = DatasetPanel(parent=import_window)
    import_window.setCentralWidget(panel)
    status = import_window.statusBar()
    assert status is not None
    status.setObjectName("OwnedOperationProgress")
    status.setProperty("operationPhase", "idle")
    import_window.show()
    try:
        yield import_window, panel.action_handler, status
    finally:
        panel.cleanup()


@pytest.fixture
def loading_import(import_window):
    """The loading dialog owns progress when there is no sidebar presenter."""
    panel = QWidget(import_window)
    import_window.setCentralWidget(panel)
    import_window.show()
    status = import_window.statusBar()
    assert status is not None
    return import_window, DatasetActionHandler(panel), status


@pytest.fixture
def reviewed_bids(tmp_path, review_service):
    """Review a small BrainVision recording with two distinct labeled samples."""
    from tests.integration.data_interpretation_support import (
        flash_trial_choices,
        write_flash_bids,
    )

    root, eeg, events = write_flash_bids(tmp_path)
    choices = flash_trial_choices(eeg, events)
    initial = review_service.execute(
        ReviewInterpretationCommand(str(root), source_hint="bids", choices=choices)
    )
    assert initial.ok, initial.message
    return review_service, root, events, choices, initial


@pytest.fixture
def pending_import(loading_import, monkeypatch):
    """Deliver worker callbacks manually and observe the real status bar."""
    _window, handler, status = loading_import
    statuses: list[str] = []
    status.messageChanged.connect(statuses.append)
    execute = MagicMock(return_value=True)
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", execute
    )
    yield handler, statuses, execute
    handler._data_interpretation.surface.close_loading()


@pytest.fixture
def dismissed_previews(monkeypatch):
    """Inspect the real wizard draft at the modal boundary and decline Apply."""
    previews = []

    def dismiss(dialog):
        previews.append(
            (
                dialog.scan_result,
                dialog.preview,
                dialog.validation_decision,
                dialog._initial_choices,
                dialog._initial_step,
            )
        )
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(
        data_interpretation_preview_dialog.DataInterpretationPreviewDialog,
        "exec",
        dismiss,
    )
    return previews


@pytest.fixture
def review_service():
    with closing(get_application_service()) as service:
        yield service


@pytest.fixture
def rest_eeg(tmp_path):
    source = tmp_path / "recordings"
    source.mkdir()
    eeg = source / "sub-01_task-rest_raw.fif"
    mne.io.RawArray(
        np.zeros((1, 128)),
        mne.create_info(["Cz"], sfreq=128, ch_types="eeg"),
        verbose=False,
    ).save(eeg, verbose=False)
    return eeg


@pytest.fixture
def handler(qtbot, review_service) -> DatasetActionHandler:
    panel = _ImportPanel(review_service.study)
    qtbot.addWidget(panel)
    return DatasetActionHandler(panel)


@pytest.fixture
def pause_eeg_read(qtbot, monkeypatch, paused_worker, review_service):
    """Observe the owned Apply operation before allowing the EEG read to finish."""
    hold, resume_after_heartbeat = paused_worker

    def install():
        read = review_service.dataset._read_recording

        def pause_read(*args, **kwargs):
            hold()
            return read(*args, **kwargs)

        monkeypatch.setattr(review_service.dataset, "_read_recording", pause_read)
        return observe_and_release

    def observe_and_release(status):
        def observe():
            active = review_service.get_active_owned_operation(
                OwnedWorkKind.IMPORT_APPLY
            )
            assert active is not None
            qtbot.waitUntil(
                lambda: status.property("operationPhase") == "running"
                and status.property("stage") == active.stage
            )
            assert status.property("operationId") == active.operation_id
            assert status.property("operationKind") == "import_apply"
            assert status.property("operationDetail") == active.stage
            assert status.currentMessage() == "Importing reviewed EEG data · Working…"
            assert review_service.study.loaded_data_list == []

        resume_after_heartbeat(
            lambda: status.property("operationPhase") == "completed",
            while_paused=observe,
        )

    return install
