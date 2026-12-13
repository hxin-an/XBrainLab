from dataclasses import replace
from threading import Thread
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication

from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.ui.interaction_outcome import InteractionOutcome
from XBrainLab.ui.main_window import MainWindow
from XBrainLab.ui.product_language import workflow_stage_hint


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture
def main_window(qapp, qtbot):
    study = Study()
    window = MainWindow(study)
    assert window._ensure_application_publication_renderer() is not None
    qtbot.addWidget(window)
    return window


def test_mainwindow_launch(main_window, qtbot):
    """Smoke test: Ensure MainWindow launches and is visible."""
    main_window.show()
    qtbot.waitUntil(main_window.isVisible)
    assert main_window.isVisible()
    assert main_window.statusBar().property("operationKind") == ""


def test_mainwindow_owns_publication_renderer_before_assistant_init(main_window):
    assert main_window.agent_manager is None
    renderer = main_window._application_publication_renderer
    assert renderer.parent() is main_window


def test_assistant_first_start_installs_desktop_publication_owner(qapp, qtbot):
    observations = {}

    class RecordingAgentManager(QObject):
        status_message_received = pyqtSignal(str)

        def __init__(
            self,
            main_window,
            study,
            *,
            application_service,
        ):
            super().__init__(main_window)
            observations["renderer_before_manager"] = (
                main_window._application_publication_renderer is not None
            )
            observations["service"] = application_service
            self.chat_dock = None

        def init_ui(self):
            observations["ui_initialized"] = True

        def connect_visualization_monitor(self):
            return None

    study = Study()
    with (
        patch.object(MainWindow, "_schedule_startup_prewarm"),
        patch(
            "XBrainLab.ui.main_window._load_agent_manager_class",
            return_value=RecordingAgentManager,
        ),
    ):
        window = MainWindow(study)
        qtbot.addWidget(window)
        assert window._application_publication_renderer is None

        window.init_agent()

    renderer = window._application_publication_renderer
    assert renderer is not None
    assert observations == {
        "renderer_before_manager": True,
        "service": renderer.service,
        "ui_initialized": True,
    }


def _dataset_panel(window: MainWindow):
    from XBrainLab.ui.panels.dataset.panel import DatasetPanel

    panel = getattr(window, "dataset_panel", None)
    assert isinstance(panel, DatasetPanel)
    return panel


@pytest.fixture
def deferred_window(qapp, qtbot) -> MainWindow:
    study = Study()
    with patch.object(MainWindow, "_schedule_startup_prewarm"):
        window = MainWindow(study)
    qtbot.addWidget(window)
    assert window.study is study
    return window


def test_mainwindow_replays_initial_publication_after_deferred_startup(
    deferred_window: MainWindow, qtbot
):
    from XBrainLab.backend.application.runtime import application_service_initialized

    window = deferred_window
    dataset = _dataset_panel(window)
    study = window.study
    assert window._application_publication_renderer is None
    assert application_service_initialized(study) is False
    assert window._deferred_application_subscriptions
    assert dataset.sidebar.import_btn.isEnabled() is False

    with patch.object(
        dataset,
        "rebind_application_publication_port",
    ) as rebind_dataset:
        renderer = window._ensure_application_publication_renderer()

    assert renderer is not None
    rebind_dataset.assert_not_called()
    assert application_service_initialized(study) is True
    assert window._deferred_application_subscriptions == []
    publication = renderer.service.get_view_publication()
    qtbot.waitUntil(
        lambda: (dataset._last_application_revision >= publication.revision),
        timeout=1_000,
    )
    qtbot.waitUntil(
        lambda: renderer.service._view_event_publisher.has_delivered_revision(
            publication.revision
        ),
        timeout=1_000,
    )
    assert _dataset_panel(window) is dataset
    assert dataset.sidebar.import_btn.isEnabled() is True


def test_mainwindow_rebinds_dataset_publication_after_service_reinitialization(
    main_window,
) -> None:
    """A replacement Study service must not leave Dataset on a stale port."""
    original_renderer = main_window._application_publication_renderer
    assert original_renderer is not None
    original_service = original_renderer.service

    main_window.study._application_service = None
    replacement_renderer = main_window._ensure_application_publication_renderer()

    assert replacement_renderer is not None
    assert replacement_renderer is not original_renderer
    assert replacement_renderer.service is not original_service
    assert original_renderer._disposed is True
    dataset_port = main_window.dataset_panel._publication_port
    assert dataset_port is not None
    assert (
        dataset_port.get_view_publication()
        == replacement_renderer.service.get_view_publication()
    )


@pytest.mark.parametrize(
    ("closing", "deleted"),
    ((True, False), (False, True)),
)
def test_mainwindow_does_not_rebuild_or_rebind_publication_while_unavailable(
    main_window,
    closing: bool,
    deleted: bool,
) -> None:
    """Close/deleted short-circuits must precede service construction."""
    original_renderer = main_window._application_publication_renderer
    assert original_renderer is not None
    original_renderer.cleanup()
    main_window._application_publication_renderer = None
    main_window.study._application_service = None
    main_window._closing_in_progress = closing
    rebind = MagicMock()
    main_window.dataset_panel.rebind_application_publication_port = rebind

    with (
        patch("XBrainLab.ui.main_window.sip.isdeleted", return_value=deleted),
        patch(
            "XBrainLab.backend.application.runtime.get_application_service"
        ) as get_service,
    ):
        assert main_window._ensure_application_publication_renderer() is None

    get_service.assert_not_called()
    rebind.assert_not_called()
    assert main_window.study._application_service is None


def test_mainwindow_typed_dataset_import_does_not_require_legacy_controller(
    monkeypatch,
    deferred_window: MainWindow,
):
    from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
        EegSourceSelection,
    )

    class _AcceptedChooser:
        def __init__(self, _parent, *, start_directory=""):
            assert isinstance(start_directory, str)

        def exec(self):
            return True

        def get_result(self):
            return EegSourceSelection(kind="files", paths=("/tmp/example.edf",))

    window = deferred_window
    renderer = window._ensure_application_publication_renderer()
    assert renderer is not None
    dataset = _dataset_panel(window)
    assert dataset._publication_port is not None
    assert (
        dataset._publication_port.get_view_publication()
        == renderer.service.get_view_publication()
    )

    handler = dataset.action_handler
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog.EegSourceChooserDialog",
        _AcceptedChooser,
    )
    expected = InteractionOutcome.accepted("Review started")
    with (
        patch.object(
            handler._data_interpretation,
            "_run_data_interpretation_import",
            return_value=expected,
        ) as run_interpretation,
    ):
        outcome = handler.import_data()

    assert outcome == expected
    run_interpretation.assert_called_once_with(
        ["/tmp/example.edf"],
        source_hint="file",
    )


def test_mainwindow_typed_preprocess_sidebar_uses_publication_without_controller(
    deferred_window: MainWindow,
):
    window = deferred_window
    renderer = window._ensure_application_publication_renderer()
    assert renderer is not None

    from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel

    panel = window._materialize_panel(1)
    assert isinstance(panel, PreprocessPanel)
    assert panel is getattr(window, "preprocess_panel", None)
    assert panel._publication_port is not None
    assert (
        panel._publication_port.get_view_publication()
        == renderer.service.get_view_publication()
    )
    panel.sidebar.update_sidebar()
    assert panel.sidebar.btn_filter.isEnabled() is False
    assert panel.sidebar.btn_epoch.isEnabled() is False


def test_mainwindow_renderer_delays_terminal_until_qt_render(main_window, qtbot):
    main_window.show()
    qtbot.waitUntil(main_window.isVisible)
    service = get_application_service(main_window.study)
    trainer = Trainer([])
    service.study.training_manager.trainer = trainer
    trainer.run(interact=False)
    terminal_events = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_events.append,
    )
    results = []
    worker = Thread(
        target=lambda: results.append(
            service.publication_lifecycle.publish_training_terminal_state()
        ),
    )

    worker.start()
    worker.join(timeout=1.0)

    assert worker.is_alive() is False
    assert results == [False]
    assert terminal_events == []
    qtbot.waitUntil(lambda: len(terminal_events) == 1, timeout=1_000)
    publication = service.get_view_publication()
    assert service._view_event_publisher.has_delivered_revision(publication.revision)
    assert main_window.statusBar().currentMessage() == workflow_stage_hint(
        publication.state.pipeline_stage
    )

    assert service._view_event_publisher.publish(publication) is True
    assert len(terminal_events) == 1


def test_mainwindow_failed_render_keeps_terminal_retryable(main_window, qtbot):
    service = get_application_service(main_window.study)
    trainer = Trainer([])
    service.study.training_manager.trainer = trainer
    trainer.run(interact=False)
    terminal_events = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_events.append,
    )
    renderer = main_window._application_publication_renderer
    render = renderer._render_publication
    renderer._render_publication = lambda _publication: False

    assert service.publication_lifecycle.publish_training_terminal_state() is False
    publication = service.get_view_publication()
    assert terminal_events == []
    assert (
        service._view_event_publisher.has_delivered_revision(publication.revision)
        is False
    )

    renderer._render_publication = render
    assert service._view_event_publisher.publish(publication) is False
    qtbot.waitUntil(lambda: len(terminal_events) == 1, timeout=1_000)
    assert len(terminal_events) == 1


def test_mainwindow_failed_training_publication_keeps_actionable_status(
    main_window,
):
    service = get_application_service(main_window.study)
    publication = service.get_view_publication()
    failed = replace(
        publication,
        state=replace(
            publication.state,
            training=replace(
                publication.state.training,
                terminal_outcome=TrainingTerminalOutcome(
                    state=TrainingOutcomeState.FAILED,
                    detail="CUDA out of memory during training.",
                ),
            ),
        ),
    )

    main_window._render_application_view_publication(failed)

    assert main_window.statusBar().currentMessage() == (
        "Training failed · Adjust settings"
    )


def test_mainwindow_application_publication_updates_registered_data_summary(
    main_window,
):
    """A rendered workflow revision must also refresh aggregate sidebars."""
    from XBrainLab.ui.components.info_panel import AggregateInfoPanel

    panel = AggregateInfoPanel(main_window)
    publication = replace(
        get_application_service(main_window.study).get_view_publication(),
        data_summary_rows=(
            {
                "filepath": "/data/sub-01.edf",
                "filename": "sub-01.edf",
                "subject": "01",
                "session": "baseline",
                "n_channels": 22,
                "sampling_frequency": 250.0,
                "epochs_length": 0,
                "is_raw": True,
                "event": {"count": 48, "labels": ["left", "right"]},
                "highpass": 1.0,
                "lowpass": 40.0,
            },
        ),
    )

    assert panel.has_data is False

    main_window._render_application_view_publication(publication)

    assert panel.has_data is True
    for field, expected in (("EEG files", "1"), ("Channels", "22")):
        item = panel.table.item(panel.row_map[field], 1)
        assert item is not None
        assert item.text() == expected


def test_navigation(main_window, qtbot):
    """Test that clicking navigation buttons switches the stacked widget page."""
    # Define expected mapping: Button Text -> Stack Index
    # Based on MainWindow.init_panels:
    # 0: Dataset, 1: Preprocess, 2: Training, 3: Evaluation, 4: Visualization
    nav_map = {
        "Dataset": 0,
        "Preprocess": 1,
        "Training": 2,
        "Evaluation": 3,
        "Visualization": 4,
    }

    for btn_text, expected_index in nav_map.items():
        # Find the button by text
        btn = None
        for b in main_window.nav_btns:
            if b.text() == btn_text:
                btn = b
                break

        assert btn is not None, f"Navigation button '{btn_text}' not found."

        # Click the button
        qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)

        # Verify stack index
        assert main_window.stack.currentIndex() == expected_index, (
            f"Failed to switch to {btn_text} (Index {expected_index})"
        )

        # Verify button is checked
        assert btn.isChecked(), f"Button '{btn_text}' should be checked."
