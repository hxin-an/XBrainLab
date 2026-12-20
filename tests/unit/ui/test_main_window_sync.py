import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import (
    QCoreApplication,
    QEvent,
    QObject,
    QRect,
    QRunnable,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
)
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QDockWidget, QLabel, QTabWidget, QWidget

from XBrainLab.backend.application import (
    ChangedState,
    CommandResult,
    StopTrainingCommand,
    TrainCommand,
    get_application_service,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.owned_work import OwnedWorkKind
from XBrainLab.backend.application.runtime import get_initialized_application_service
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.application.state import (
    ActiveDatasetSnapshot,
    ActiveTrainingSnapshot,
    ApplicationStateSnapshot,
    DatasetSplitLifecycle,
    DatasetStateSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_capabilities import ApplicationUiRuntime
from XBrainLab.ui.application_publication_renderer import (
    DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS,
    DesktopApplicationPublicationRenderer,
)
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.core.base_panel import BasePanel
from XBrainLab.ui.core.worker import PythonThreadWorker
from XBrainLab.ui.main_window import MainWindow
from XBrainLab.ui.status import publish_owned_operation_progress, show_status_message
from XBrainLab.ui.window_placement import ScreenGeometry


@pytest.fixture
def main_window(lazy_window):
    return lazy_window


def test_assistant_top_bar_action_reserves_full_label_width(main_window):
    """Dock pressure must not clip the Assistant entry-point label."""
    label_width = main_window.ai_btn.fontMetrics().horizontalAdvance(
        main_window.ai_btn.text()
    )

    assert main_window.ai_btn.minimumWidth() >= label_width + 24

    larger_font = main_window.ai_btn.font()
    larger_font.setPointSize(larger_font.pointSize() + 4)
    main_window.ai_btn.setFont(larger_font)
    main_window._update_navigation_layout()
    resized_label_width = main_window.ai_btn.fontMetrics().horizontalAdvance(
        main_window.ai_btn.text()
    )

    assert main_window.ai_btn.minimumWidth() >= resized_label_width + 24


def test_top_bar_flexible_space_does_not_cover_the_full_width_header(main_window):
    """The expanding spacer must reveal, not repaint, the TopBar background."""
    stylesheet = main_window.top_bar_spacer.styleSheet().replace(" ", "")

    assert "background-color:transparent" in stylesheet


def test_assistant_dock_width_keeps_constraints_on_content(main_window, qtbot):
    dock = _bind_hidden_assistant_dock(main_window)
    content = dock.widget()
    assert content is not None
    main_window.resize(1_200, 800)
    main_window.show()
    dock.show()
    qtbot.wait(0)

    with (
        patch.object(dock, "setMinimumWidth", wraps=dock.setMinimumWidth) as set_min,
        patch.object(
            main_window, "resizeDocks", wraps=main_window.resizeDocks
        ) as resize,
    ):
        main_window._apply_assistant_dock_width()

    set_min.assert_not_called()
    resize.assert_called_once()
    assert content.minimumWidth() == main_window.ASSISTANT_DOCK_MINIMUM_WIDTH


def _bind_hidden_assistant_dock(main_window: MainWindow) -> QDockWidget:
    """Attach the real shell dock seam without a model/runtime dependency."""
    dock = QDockWidget("Assistant", main_window)
    content = QWidget(dock)
    content.setMinimumWidth(main_window.ASSISTANT_DOCK_MINIMUM_WIDTH)
    dock.setWidget(content)
    main_window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    main_window.agent_manager = SimpleNamespace(chat_dock=dock, close=lambda: True)
    main_window._bind_assistant_dock_presentation()
    dock.hide()
    return dock


@contextmanager
def _normal_shell(window, qtbot, *, constrained=False):
    """Make shell expansion independent of the actual desktop work area."""
    dock = _bind_hidden_assistant_dock(window)
    window.setWindowState(Qt.WindowState.WindowNoState)
    width, height = (760, 620) if constrained else (860, 700)
    window.setGeometry(120, 120, width, height)
    baseline = window.geometry()
    available = QRect(0, 0, 760, 620) if constrained else QRect(0, 0, 1920, 1080)
    geometry = window.window_geometry
    with patch.object(
        geometry, "screen_geometry", return_value=ScreenGeometry(available, available)
    ):
        window.show()
        qtbot.waitUntil(window.isVisible, timeout=1000)
        yield dock, baseline


def _set_dock_visible(qtbot, window, dock, visible):
    dock.setVisible(visible)
    qtbot.waitUntil(dock.isVisible if visible else dock.isHidden, timeout=1000)
    # Dock sizing and shell expansion are queued separately, after visibility.
    heartbeat = threading.Event()
    QTimer.singleShot(0, heartbeat.set)
    qtbot.waitUntil(
        lambda: heartbeat.is_set()
        and not window._assistant_dock_resize_pending
        and not window._assistant_dock_expand_pending,
        timeout=1000,
    )


def _assert_responsive_split(window, dock):
    assert (
        window.ASSISTANT_DOCK_MINIMUM_WIDTH
        <= dock.width()
        <= window.ASSISTANT_DOCK_STANDARD_WIDTH
    )
    central = window.centralWidget()
    assert central is not None
    # Qt's dock separator/chrome consumes four client pixels on the test platform.
    assert central.width() >= window.ASSISTANT_DOCK_CENTRAL_MINIMUM_WIDTH - 4


def test_assistant_dock_expands_normal_shell_without_shrinking_workflow(
    main_window,
    qtbot,
):
    """A roomy normal window must preserve its pre-open workflow width."""
    with _normal_shell(main_window, qtbot) as (dock, _):
        central = main_window.centralWidget()
        assert central is not None
        workflow_width_before = central.width()
        _set_dock_visible(qtbot, main_window, dock, True)

    # A two-pixel tolerance covers Qt dock chrome/frame rounding only.
    assert abs(central.width() - workflow_width_before) <= 2


def test_assistant_dock_hide_restores_normal_geometry(main_window, qtbot):
    """Closing a temporarily expanded normal shell restores its baseline."""
    with _normal_shell(main_window, qtbot) as (dock, baseline):
        _set_dock_visible(qtbot, main_window, dock, True)
        _set_dock_visible(qtbot, main_window, dock, False)

    assert main_window.geometry() == baseline


def test_assistant_dock_repeated_toggle_does_not_accumulate_normal_width(
    main_window,
    qtbot,
):
    """Every open uses the same baseline instead of compounding shell growth."""
    with _normal_shell(main_window, qtbot) as (dock, baseline):
        for _ in range(3):
            _set_dock_visible(qtbot, main_window, dock, True)
            _set_dock_visible(qtbot, main_window, dock, False)
            assert main_window.width() == baseline.width()


def test_assistant_dock_uses_responsive_bounds_when_screen_space_is_insufficient(
    main_window,
    qtbot,
):
    """A constrained or maximized shell must keep the existing responsive split."""
    with _normal_shell(main_window, qtbot, constrained=True) as (dock, baseline):
        _set_dock_visible(qtbot, main_window, dock, True)

    assert main_window.geometry() == baseline
    _assert_responsive_split(main_window, dock)


def test_assistant_dock_does_not_expand_a_maximized_shell(main_window, qtbot):
    """Maximized windows retain the responsive dock split instead of growing."""
    dock = _bind_hidden_assistant_dock(main_window)
    main_window.showMaximized()
    qtbot.waitUntil(main_window.isMaximized, timeout=1_000)
    # The native window manager may resize after Qt reports the maximized flag.
    qtbot.wait(300)
    maximized_width = main_window.width()

    _set_dock_visible(qtbot, main_window, dock, True)
    assert main_window.isMaximized()
    assert main_window.width() == maximized_width
    _assert_responsive_split(main_window, dock)


def test_hiding_assistant_after_maximizing_preserves_collapsed_normal_geometry(
    main_window,
    qtbot,
):
    """A maximize/hide cycle stays maximized and restores the pre-open normal size."""
    with _normal_shell(main_window, qtbot) as (dock, baseline):
        dock.show()
        qtbot.waitUntil(lambda: main_window.width() > baseline.width(), timeout=1_000)
        main_window.showMaximized()
        qtbot.waitUntil(main_window.isMaximized, timeout=1_000)

        dock.hide()
        qtbot.waitUntil(dock.isHidden, timeout=1_000)
        qtbot.waitUntil(main_window.isMaximized, timeout=1_000)
        main_window.showNormal()
        qtbot.waitUntil(lambda: not main_window.isMaximized(), timeout=1_000)

    assert main_window.geometry() == baseline


def test_product_shell_repeated_hide_show_keeps_fixed_right_dock_and_heartbeat(
    main_window,
    qtbot,
):
    from XBrainLab.ui.components.agent_manager import AgentManager

    manager = AgentManager(main_window, main_window.study)
    main_window.agent_manager = manager
    manager.init_ui()
    main_window._bind_assistant_dock_presentation()
    dock = manager.chat_dock
    assert dock is not None
    main_window.resize(1_200, 800)
    main_window.show()
    dock.show()
    main_window._apply_assistant_dock_width()
    heartbeats: list[tuple[int, str]] = []

    for cycle in range(10):
        dock.hide()
        QTimer.singleShot(0, lambda index=cycle: heartbeats.append((index, "hidden")))
        qtbot.waitUntil(
            lambda index=cycle: (dock.isHidden() and (index, "hidden") in heartbeats),
            timeout=2_000,
        )
        dock.show()
        QTimer.singleShot(0, lambda index=cycle: heartbeats.append((index, "shown")))
        qtbot.waitUntil(
            lambda index=cycle: (
                not dock.isFloating()
                and dock.isVisible()
                and (index, "shown") in heartbeats
            ),
            timeout=2_000,
        )

    assert len(heartbeats) == 20


def test_navigation_refreshes_only_the_selected_materialized_panel(main_window):
    """Each revisit must select, refresh and identify the same page."""
    refreshed = []

    class PanelProbe(QWidget):
        def __init__(self, *, parent, **_ports):
            super().__init__(parent)

        def update_panel(self):
            refreshed.append(self)

    window = main_window
    panels = [window._materialize_panel(i, panel_class=PanelProbe) for i in range(5)]
    assert len(window.nav_btns) == len(panels)

    for index in (1, 2, 3, 4, 0):
        refreshed.clear()
        assert window.switch_page(index) is True
        assert window.stack.currentWidget() is panels[index]
        assert refreshed == [panels[index]]
        checked = [i for i, btn in enumerate(window.nav_btns) if btn.isChecked()]
        assert checked == [index]
        assert window.compact_nav_combo.currentIndex() == index


@pytest.mark.parametrize("failed", [False, True])
def test_coalesced_navigation_notifies_every_requester_once(lazy_window, qtbot, failed):
    deliveries = []

    def interrupted(result):
        deliveries.append(result)
        raise RuntimeError("observer disconnected")

    def load(*_args):
        if failed:
            raise ImportError("unavailable")
        return lambda **ports: QWidget(ports["parent"])

    ready, failures = [], []
    with patch("XBrainLab.ui.main_window._load_panel_class", load):
        lazy_window.switch_page(2, on_ready=interrupted, on_failed=interrupted)
        lazy_window.switch_page(2, on_ready=ready.append, on_failed=failures.append)
        qtbot.waitUntil(lambda: bool(ready or failures))
    if failed:
        assert ready == []
        assert len(failures) == 1 and failures[0].panel_index == 2
        assert deliveries == failures
    else:
        assert failures == []
        assert deliveries == ready == [lazy_window.stack.currentWidget()]


@pytest.mark.parametrize("stale", [False, True])
def test_navigation_uses_only_the_last_rendered_publication(lazy_window, stale):
    """Navigation never initializes a second source of workflow status."""

    window = lazy_window
    window._materialize_panel(0, panel_class=lambda **ports: QWidget(ports["parent"]))
    window.statusBar().showMessage("Training failed · Adjust settings")
    assert window.switch_page(0)
    assert window.statusBar().currentMessage() == "Training failed · Adjust settings"

    state = ApplicationStateSnapshot.empty()
    publication = ApplicationViewPublication(
        1, state, build_capability_policy(state), stale=stale
    )
    window._last_rendered_application_publication = publication
    window.statusBar().showMessage("Opening Dataset...")
    assert window.switch_page(0)
    expected = (
        "Workflow status unavailable · Try again"
        if stale
        else window._application_publication_status_message(publication)
    )
    assert window.statusBar().currentMessage() == expected
    assert get_initialized_application_service(window.study) is None


def test_publication_status_waits_for_transient_action_feedback(
    main_window,
    qtbot,
):
    """Committed state must not immediately erase visible command feedback."""

    service = ApplicationService(Study())
    publication = service.get_view_publication()
    main_window._last_rendered_application_publication = publication
    transient_message = "EEG epochs created. Preprocessing is now locked."
    publication_message = main_window._application_publication_status_message(
        publication
    )

    try:
        assert show_status_message(
            main_window,
            transient_message,
            timeout_ms=120,
        )

        assert main_window._show_application_publication_status(publication)
        assert main_window.statusBar().currentMessage() == transient_message

        qtbot.waitUntil(
            lambda: main_window.statusBar().currentMessage() == publication_message,
            timeout=2_000,
        )
    finally:
        service.close()


@pytest.mark.parametrize(
    "split,model,settings",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, False, True),
        (True, True, False),
        (True, False, True),
        (False, True, True),
        (True, True, True),
    ],
)
def test_training_status_reflects_saved_configuration(
    main_window, split, model, settings
):
    state = replace(
        ApplicationStateSnapshot.empty(),
        active_dataset=ActiveDatasetSnapshot(has_saved_split=split),
        active_training=ActiveTrainingSnapshot(
            has_model=model, has_training_option=settings
        ),
    )
    publication = ApplicationViewPublication(1, state, build_capability_policy(state))
    main_window.stack.setCurrentIndex(2)
    assert main_window._show_application_publication_status(publication)
    marks = ["✓" if saved else "—" for saved in (split, model, settings)]
    assert main_window.statusBar().currentMessage() == (
        f"Split {marks[0]}  ·  Model {marks[1]}  ·  Training settings {marks[2]}"
    )
    main_window.stack.setCurrentIndex(0)
    main_window._show_application_publication_status(publication)
    assert "Training settings" not in main_window.statusBar().currentMessage()


def test_training_status_restores_after_message_and_marks_failed_split(
    main_window, qtbot
):
    state = replace(
        ApplicationStateSnapshot.empty(),
        active_dataset=ActiveDatasetSnapshot(has_saved_split=True),
        dataset=DatasetStateSnapshot(split_lifecycle=DatasetSplitLifecycle.FAILED),
    )
    publication = ApplicationViewPublication(1, state, build_capability_policy(state))
    main_window._last_rendered_application_publication = publication
    main_window.stack.setCurrentIndex(2)
    main_window._show_application_publication_status(publication)
    expected = "Split Review  ·  Model —  ·  Training settings —"
    assert main_window.statusBar().currentMessage() == expected
    # Also cover native QStatusBar messages, not only our transient helper.
    main_window.statusBar().showMessage("Settings saved", 60)
    assert main_window.statusBar().currentMessage() == "Settings saved"
    qtbot.waitUntil(lambda: main_window.statusBar().currentMessage() == expected)
    main_window.stack.setCurrentIndex(0)
    main_window.statusBar().showMessage("Opening another page", 60)
    qtbot.waitUntil(
        lambda: main_window.statusBar().currentMessage() != "Opening another page"
    )
    assert "Training settings" not in main_window.statusBar().currentMessage()


def test_training_status_does_not_replace_owned_progress(main_window, qtbot):
    state = ApplicationStateSnapshot.empty()
    publication = ApplicationViewPublication(1, state, build_capability_policy(state))
    main_window._last_rendered_application_publication = publication
    main_window.stack.setCurrentIndex(2)
    publish_owned_operation_progress(
        main_window,
        operation_id="split-preview",
        stage="Preparing data split",
        phase="running",
    )
    progress = main_window.statusBar().currentMessage()
    main_window._show_application_publication_status(publication)
    assert main_window.statusBar().currentMessage() == progress
    publish_owned_operation_progress(
        main_window,
        operation_id="split-preview",
        stage="Preparing data split",
        phase="completed",
    )
    qtbot.waitUntil(
        lambda: main_window.statusBar().currentMessage()
        == "Split —  ·  Model —  ·  Training settings —"
    )


@pytest.mark.parametrize("condition", ["running", "failed", "stale"])
def test_training_status_retains_non_summary_priority(condition):
    from XBrainLab.backend.training.state import (
        TrainingOutcomeState,
        TrainingTerminalOutcome,
    )

    state = ApplicationStateSnapshot.empty()
    if condition == "running":
        state = replace(state, active_training=ActiveTrainingSnapshot(is_running=True))
    elif condition == "failed":
        state = replace(
            state,
            training=replace(
                state.training,
                terminal_outcome=TrainingTerminalOutcome(TrainingOutcomeState.FAILED),
            ),
        )
    publication = ApplicationViewPublication(
        1, state, build_capability_policy(state), stale=condition == "stale"
    )
    assert MainWindow._application_publication_status_message(
        publication, training_page=True
    ) == (MainWindow._application_publication_status_message(publication))


@pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "still-running"])
def test_close_shutdown_requests_nonblocking_training_stop(main_window, stopped):
    result = CommandResult.success_result(
        "stop_training",
        "Stopped" if stopped else "Stopping",
        None,
        ChangedState(),
        {"stopped": stopped},
    )
    get_application_service(main_window.study)
    with (
        patch(
            "XBrainLab.ui.main_window.execute_application_command_async",
            return_value=True,
        ) as dispatch,
        patch(
            "XBrainLab.ui.application_capabilities.ApplicationUiRuntime.wait_for_background_tasks"
        ) as idle,
        patch("XBrainLab.ui.main_window.QTimer.singleShot") as timer,
    ):
        main_window._closing_in_progress = True
        assert main_window._stop_training_for_close() is False
        assert main_window._training_close_check_in_flight is True
        dispatch.assert_called_once()
        command = dispatch.call_args.args[1]
        assert isinstance(command, StopTrainingCommand)
        assert command.wait_timeout == 0.0
        assert callable(dispatch.call_args.kwargs["on_error"])
        # The callback still owns the async handle, so an idle check here would wait on itself.
        dispatch.call_args.kwargs["on_result"](result)

    assert main_window._training_close_ready is stopped
    assert main_window._closing_in_progress
    assert main_window._training_close_check_in_flight is False
    idle.assert_not_called()
    assert main_window._close_retry_pending
    timer.assert_called_once()


@pytest.fixture
def close_assistant(main_window):
    close = Mock(return_value=True)
    main_window.agent_manager = SimpleNamespace(
        close=close, assistant_runtime=None, assistant_owned_subprocess_count=lambda: 0
    )
    return close


@pytest.fixture
def assistant_dock(main_window):
    dock = QDockWidget("Assistant", main_window)
    dock.setWidget(QWidget())
    main_window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    return dock


def test_close_waits_when_training_thread_does_not_stop(main_window, close_assistant):
    event = QCloseEvent()

    with (
        patch.object(main_window, "_stop_training_for_close", return_value=False),
        patch("XBrainLab.ui.main_window.QTimer.singleShot") as retry,
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    close_assistant.assert_not_called()
    retry.assert_not_called()
    assert "Training is still stopping" in main_window.statusBar().currentMessage()


@pytest.mark.parametrize("source", ["prewarm", "import", "gui"])
def test_close_waits_for_owned_ui_background_work(main_window, qtbot, source):
    get_application_service(main_window.study)
    if source == "prewarm":
        main_window._startup_prewarm_worker = object()
    else:
        main_window._panel_preparation = SimpleNamespace(
            index=1, worker=object() if source == "import" else None
        )
    assert main_window.background_work_snapshot()["remaining_workers"] == 1
    event = QCloseEvent()

    with (
        patch.object(main_window, "_close_assistant_for_shutdown") as close_assistant,
        patch.object(
            main_window, "_begin_desktop_render_shutdown"
        ) as begin_render_shutdown,
        patch.object(main_window, "_schedule_close_retry") as retry,
    ):
        main_window.closeEvent(event)
        assert not event.isAccepted()
        close_assistant.assert_not_called()
        qtbot.waitUntil(lambda: main_window._training_close_ready)
        retry.assert_called_once_with()
        retry.reset_mock()
        event = QCloseEvent()
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    close_assistant.assert_called_once_with()
    begin_render_shutdown.assert_not_called()
    retry.assert_called_once_with()
    assert "background interface work" in main_window.statusBar().currentMessage()


def test_background_snapshot_observes_only_existing_work(main_window):
    study = main_window.study
    assert main_window.background_work_snapshot()["idle"]
    assert get_initialized_application_service(study) is None

    service = get_application_service(study)
    work = service.owned_work.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)
    try:
        with patch.object(
            service,
            "wait_for_background_tasks",
            wraps=service.wait_for_background_tasks,
        ) as wait:
            snapshot = main_window.background_work_snapshot()
        wait.assert_called_once_with(timeout=0.0)
        assert snapshot["remaining_workers"] == 0
        assert not snapshot["application_idle"]
        assert not snapshot["idle"]
    finally:
        service.owned_work.complete(work.operation_id)
    assert main_window.background_work_snapshot()["idle"]
    assert main_window._application_publication_renderer is None
    service.close()
    assert main_window.background_work_snapshot()["idle"]
    assert get_initialized_application_service(study) is None


@pytest.mark.parametrize(
    "owner_snapshot",
    [
        {"idle": False, "remaining_workers": 0, "alive_workers": 0},
        {"idle": True, "remaining_workers": 0, "alive_workers": 1},
        {},
    ],
)
def test_close_requires_explicit_terminal_panel_evidence(
    main_window, monkeypatch, owner_snapshot
):
    main_window._startup_prewarm_worker = None
    main_window._close_attempt_id = "pending-render"
    monkeypatch.setattr(
        main_window,
        "evaluation_panel",
        SimpleNamespace(evaluation_background_work_snapshot=lambda: owner_snapshot),
    )
    monkeypatch.setattr(main_window, "_visualization_native_render_idle", lambda: True)
    monkeypatch.setattr(
        "XBrainLab.ui.application_capabilities.ApplicationUiRuntime.wait_for_background_tasks",
        lambda *a, **kw: True,
    )
    assert not main_window.background_work_snapshot()["idle"]
    assert not main_window._capture_pre_close_background_snapshot()
    assert main_window._pre_close_background_snapshot is None


@pytest.mark.parametrize(
    "panel_name, read, metric, application_idle",
    [
        (
            "evaluation_panel",
            "evaluation_background_work_snapshot",
            "evaluation_workers",
            True,
        ),
        (
            "training_panel",
            "training_resource_preview_background_work_snapshot",
            "training_preview_workers",
            False,
        ),
    ],
)
def test_background_snapshot_reports_each_panels_workers(
    main_window, monkeypatch, panel_name, read, metric, application_idle
):
    def snapshot():
        return {"idle": False, "remaining_workers": 2, "alive_workers": 1}

    service = get_application_service(main_window.study)
    if panel_name == "training_panel":
        monkeypatch.setattr(service, read, snapshot)
        work = service.owned_work.begin(OwnedWorkKind.IMPORT_REVIEW, cancellable=True)
        try:
            observed = main_window.background_work_snapshot()
        finally:
            service.owned_work.complete(work.operation_id)
    else:
        monkeypatch.setattr(
            main_window, panel_name, SimpleNamespace(**{read: snapshot})
        )
        observed = main_window.background_work_snapshot()
    assert observed["idle"] is False
    assert observed["application_idle"] is application_idle
    assert observed[metric] == observed["remaining_workers"] == 2


@pytest.mark.parametrize("count", [0, 2, -1, True, "0", None, RuntimeError()])
def test_subprocess_ownership_is_reported_only_by_assistant(main_window, count):
    def read():
        if isinstance(count, Exception):
            raise count
        return count

    main_window.agent_manager = SimpleNamespace(
        assistant_owned_subprocess_count=read, close=lambda: True
    )
    snapshot = main_window.background_work_snapshot()
    assert snapshot["remaining_subprocesses"] == (
        count if type(count) is int and count >= 0 else 1
    )
    assert snapshot["idle"] is (type(count) is int and count == 0)


@pytest.mark.parametrize(
    "runtime_closed,geometry_saved", [(False, False), (True, False), (True, True)]
)
def test_close_verifies_and_releases_owners_in_order(
    make_lazy_window, qtbot, monkeypatch, runtime_closed, geometry_saved
):
    steps = []
    emitted = []

    class ObservedWindow(MainWindow):
        def _ensure_shutdown_fence_for_close(self):
            steps.append("fence")
            return super()._ensure_shutdown_fence_for_close()

        def _stop_training_for_close(self):
            steps.append("training")
            return super()._stop_training_for_close()

        def _arm_close_retry(self, delay_ms):
            # Observe the real scheduling path without leaving a timer in teardown.
            assert self._close_retry_pending and delay_ms >= 0
            steps.append("retry")

        def _delegate_close_event_if_alive(self, event):
            steps.append("qt-close")
            return super()._delegate_close_event_if_alive(event)

    main_window = make_lazy_window(ObservedWindow)
    if geometry_saved:
        main_window.show()
        qtbot.waitUntil(main_window.isVisible, timeout=1_000)

    def step(name, result: bool | int = True):
        def record(*_args):
            steps.append(name)
            return result

        return record

    def terminal(snapshot):
        steps.append("terminal")
        emitted.append(snapshot)

    main_window.shutdown_completed.connect(terminal)
    main_window.agent_manager = SimpleNamespace(
        close=step("assistant"), assistant_owned_subprocess_count=step("processes", 0)
    )
    monkeypatch.setattr(
        main_window,
        "visualization_panel",
        SimpleNamespace(
            native_render_work_idle=step("idle"),
            finalize_native_render_resources=step("visualization"),
        ),
    )
    monkeypatch.setattr(
        main_window,
        "preprocess_panel",
        SimpleNamespace(
            preview_widget=SimpleNamespace(
                prepare_for_shutdown=step("pause"),
                finalize_native_plot_shutdown=step("preprocess"),
            )
        ),
    )
    monkeypatch.setattr(
        main_window,
        "_application_publication_renderer",
        SimpleNamespace(cleanup=step("renderer")),
    )

    close_runtime = ApplicationUiRuntime.close

    def close(runtime):
        if runtime.study is main_window.study:
            steps.append("application")
            if not runtime_closed:
                return False
        return close_runtime(runtime)

    monkeypatch.setattr(ApplicationUiRuntime, "close", close)
    monkeypatch.setattr(
        main_window.window_geometry,
        "persist_before_close",
        step("geometry", geometry_saved),
    )

    event = QCloseEvent()
    main_window.closeEvent(event)
    expected = [
        "fence",
        "training",
        "assistant",
        "idle",
        "processes",
        "pause",
        "visualization",
        "preprocess",
        "renderer",
        "application",
    ]
    expected += ["terminal", "geometry"] if runtime_closed else ["retry"]
    if geometry_saved:
        expected.append("qt-close")
    assert steps == expected
    assert event.isAccepted() is runtime_closed
    assert main_window._close_attempt_id
    if not runtime_closed:
        assert emitted == []
        return
    (terminal_snapshot,) = emitted
    assert terminal_snapshot == {
        "close_attempt_id": main_window._close_attempt_id,
        "pre_close_application_idle": True,
        "pre_close_remaining_workers": 0,
        "pre_close_remaining_subprocesses": 0,
        "application_closed": True,
    }


@pytest.mark.parametrize(
    "corrupt",
    [
        {},
        {"close_attempt_id": "older"},
        {"pre_close_application_idle": 1},
        {"pre_close_remaining_workers": False},
        {"pre_close_remaining_subprocesses": 1},
    ],
)
def test_only_verified_current_attempt_can_emit_once(main_window, corrupt):
    emitted = []
    main_window.shutdown_completed.connect(emitted.append)
    main_window._begin_close_attempt()
    assert main_window._capture_pre_close_background_snapshot()
    main_window._pre_close_background_snapshot.update(corrupt)
    main_window._publish_terminal_shutdown_snapshot()
    main_window._publish_terminal_shutdown_snapshot()
    assert len(emitted) == (0 if corrupt else 1)


def test_cancelled_close_clears_attempt_identity_and_pre_close_snapshot(main_window):
    main_window._begin_close_attempt()
    assert main_window._capture_pre_close_background_snapshot()
    assert main_window._close_attempt_id
    main_window._restore_close_interaction()
    assert main_window._close_attempt_id is None
    assert main_window._pre_close_background_snapshot is None


def test_close_waits_for_active_visualization_native_render(main_window):
    steps = []
    visualization_panel = SimpleNamespace(
        begin_native_render_shutdown=lambda: steps.append("shutdown"),
        native_render_work_idle=lambda: steps.append("idle") or False,
    )
    main_window.visualization_panel = visualization_panel
    event = QCloseEvent()

    with (
        patch.object(main_window, "_close_assistant_for_shutdown") as close_assistant,
        patch.object(main_window, "_schedule_close_retry") as retry,
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    assert steps.count("shutdown") == 1
    assert "idle" in steps
    close_assistant.assert_called_once_with()
    retry.assert_called_once_with()


def test_unrelated_global_qthreadpool_work_does_not_block_app_owned_close(
    main_window,
    qtbot,
):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class _UnrelatedWork(QRunnable):
        def run(self) -> None:
            started.set()
            release.wait(timeout=3.0)
            finished.set()

    pool = QThreadPool.globalInstance()
    assert pool is not None
    work = _UnrelatedWork()
    visualization_panel = SimpleNamespace(
        native_render_work_idle=lambda: True,
        finalize_native_render_resources=Mock(return_value=True),
    )
    main_window.visualization_panel = visualization_panel
    event = QCloseEvent()
    event.ignore()

    try:
        pool.start(work)
        qtbot.waitUntil(started.is_set, timeout=1000)
        assert not finished.is_set()
        with (
            patch.object(
                main_window.window_geometry,
                "persist_before_close",
                return_value=True,
            ),
        ):
            main_window.closeEvent(event)

        visualization_panel.finalize_native_render_resources.assert_called_once_with()
        assert event.isAccepted()
        assert not finished.is_set()
    finally:
        release.set()
        qtbot.waitUntil(finished.is_set, timeout=1000)


def test_close_retries_when_native_resource_finalizer_is_not_terminal(main_window):
    calls = []

    def finalize():
        calls.append("finalize")
        return len(calls) > 1

    main_window.visualization_panel = SimpleNamespace(
        native_render_work_idle=lambda: True,
        finalize_native_render_resources=finalize,
    )
    event = QCloseEvent()
    with (
        patch.object(
            main_window, "_close_assistant_for_shutdown", return_value=True
        ) as close_assistant,
        patch.object(main_window, "_delegate_close_event_if_alive") as accept_close,
        patch.object(main_window, "_schedule_close_retry") as retry,
    ):
        main_window.closeEvent(event)

    assert not event.isAccepted()
    assert calls == ["finalize"]
    close_assistant.assert_called_once_with()
    accept_close.assert_not_called()
    retry.assert_called_once_with()


def test_cancelled_close_restores_each_view_after_quiescence(main_window):
    events = []
    main_window.training_panel = SimpleNamespace(
        sidebar=SimpleNamespace(
            pause_training_resource_previews=lambda: events.append("stop preview"),
            resume_training_resource_previews=lambda: events.append("resume preview"),
        )
    )
    main_window.evaluation_panel = SimpleNamespace(
        begin_evaluation_render_shutdown=lambda: events.append("stop evaluation"),
        cancel_evaluation_render_shutdown=lambda: events.append("resume evaluation"),
    )
    main_window.visualization_panel = SimpleNamespace(
        begin_native_render_shutdown=lambda: events.append("stop render"),
        cancel_native_render_shutdown=lambda: events.append("resume render"),
    )
    main_window.preprocess_panel = SimpleNamespace(
        preview_widget=SimpleNamespace(
            prepare_for_shutdown=lambda: events.append("pause plots"),
            resume_after_cancelled_shutdown=lambda: events.append("resume plots"),
        )
    )
    main_window._application_publication_renderer = SimpleNamespace(
        pause_for_shutdown=lambda: events.append("pause delivery"),
        resume_after_cancelled_shutdown=lambda: events.append("resume delivery"),
    )

    main_window._begin_close_attempt()
    assert events == ["stop preview", "stop evaluation", "stop render"]
    events.clear()
    main_window._begin_desktop_render_shutdown()
    main_window._begin_desktop_render_shutdown()
    assert events == ["pause delivery", "pause plots"]
    events.clear()
    main_window._restore_close_interaction()
    assert events == [
        "resume render",
        "resume evaluation",
        "resume preview",
        "resume plots",
        "resume delivery",
    ]
    assert not main_window._closing_in_progress


def test_force_close_still_waits_for_owned_ui_background_work(main_window):
    main_window._force_shutdown_requested = True
    main_window._startup_prewarm_worker = object()
    event = QCloseEvent()

    with (
        patch.object(main_window, "_close_assistant_for_shutdown") as close_assistant,
        patch.object(main_window, "_delegate_close_event_if_alive") as delegate,
        patch.object(main_window, "_schedule_close_retry") as retry,
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    close_assistant.assert_called_once_with()
    delegate.assert_not_called()
    retry.assert_called_once_with()


def test_force_close_does_not_pause_publications_before_application_work_is_idle(
    main_window,
):
    main_window._force_shutdown_requested = True
    event = QCloseEvent()

    with (
        patch(
            "XBrainLab.ui.application_capabilities.ApplicationUiRuntime.wait_for_background_tasks",
            return_value=False,
        ),
        patch.object(main_window, "_begin_desktop_render_shutdown") as begin_shutdown,
        patch.object(main_window, "_schedule_close_retry") as retry,
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    begin_shutdown.assert_not_called()
    retry.assert_called_once_with()


@pytest.mark.parametrize("stage", ["queued", "gui", "background", "materialize"])
def test_cancelled_close_resumes_pending_panel_request(lazy_window, stage, qtbot):
    window = lazy_window
    ready = []

    def panel(**kwargs):
        return QWidget(kwargs["parent"])

    # Evaluation uses GUI-only preparation without a compute prerequisite.
    index = 3 if stage == "gui" else 1
    with (
        _capture_worker_starts() as start,
        patch("XBrainLab.ui.main_window._load_panel_class", return_value=panel),
    ):
        if stage == "queued":
            window.switch_page(0)
        window.switch_page(index, on_ready=ready.append)
        job = window._panel_preparation
        assert job is not None
        if stage == "materialize":
            job.handle_result(panel)
            job.handle_finished()
        window._begin_close_attempt()
        if stage == "background":
            job.handle_result(panel)
        if stage in {"queued", "background"}:
            job.handle_finished()
        QCoreApplication.processEvents()
        assert ready == []
        window._restore_close_interaction()
        if stage == "queued":
            qtbot.waitUntil(lambda: start.call_count == 2, timeout=1000)
            start.call_args.args[0].run()
        qtbot.waitUntil(lambda: bool(ready), timeout=1000)
        assert ready == [window.stack.currentWidget()]
        assert not window._panel_prepare_queue
        assert window._panel_preparation is None


def test_close_disables_all_ui_before_training_check(
    main_window, close_assistant, assistant_dock
):
    dock = assistant_dock
    enabled_at_stop = []

    def stop_training():
        enabled_at_stop.append(
            (main_window.centralWidget().isEnabled(), dock.isEnabled())
        )
        return False

    with patch.object(main_window, "_stop_training_for_close", stop_training):
        event = QCloseEvent()
        main_window.closeEvent(event)

    assert not event.isAccepted()
    assert enabled_at_stop == [(False, False)]
    close_assistant.assert_not_called()
    assert not main_window.centralWidget().isEnabled()
    assert not dock.isEnabled()


def test_close_coalesces_repeated_training_shutdown_retries(main_window):
    with patch("XBrainLab.ui.main_window.QTimer.singleShot") as retry:
        main_window._schedule_close_retry()
        main_window._schedule_close_retry()

    retry.assert_called_once()


def test_close_retry_from_worker_is_armed_on_the_gui_thread(main_window, qtbot):
    timer_threads = []

    def record_timer(_delay, _callback):
        timer_threads.append(QThread.currentThread())

    with patch(
        "XBrainLab.ui.main_window.QTimer.singleShot",
        side_effect=record_timer,
    ):
        worker = threading.Thread(target=main_window._schedule_close_retry)
        worker.start()
        worker.join(timeout=1.0)

        assert worker.is_alive() is False
        qtbot.waitUntil(lambda: bool(timer_threads), timeout=1_000)

    assert timer_threads == [main_window.thread()]


def test_runtime_wrapper_panel_blocks_desktop_revision_until_ledger_commits(
    main_window,
):
    study = Study()
    runtime = ApplicationUiRuntime(study)
    assert runtime is not None
    service = get_application_service(study)
    publication = service.get_view_publication()
    panel = BasePanel(main_window, publication_port=runtime)
    main_window.visualization_panel = panel
    main_window._loaded_panel_indices.add(4)
    main_window._application_publication_renderer = SimpleNamespace(
        service=service,
    )

    try:
        assert panel.application_runtime is runtime
        assert main_window._render_application_view_publication(publication) is False

        assert panel._application_render_ledger.record_rendered(publication) is True
        assert main_window._render_application_view_publication(publication) is True
    finally:
        service.close()


def test_desktop_renderer_recovers_from_long_panel_deferral_without_false_error(
    main_window,
):
    from XBrainLab.ui.components.info_panel_service import InfoPanelService

    study = Study()
    service = ApplicationService(study)
    initial = service.get_view_publication()
    first = replace(
        initial,
        generation=initial.generation + 1,
        revision=initial.revision + 1,
    )
    latest = replace(
        first,
        generation=first.generation + 1,
        revision=first.revision + 1,
    )
    panel = BasePanel(main_window)
    ledger = panel._application_render_ledger
    main_window.dataset_panel = panel
    main_window._loaded_panel_indices.add(0)
    main_window.info_service = InfoPanelService()
    renderer = DesktopApplicationPublicationRenderer(
        service=service,
        render_publication=main_window._render_application_view_publication,
        parent=main_window,
    )
    main_window._application_publication_renderer = renderer
    try:
        with (
            patch.object(
                service,
                "acknowledge_view_publication_delivery",
                wraps=service.acknowledge_view_publication_delivery,
            ) as acknowledge,
            patch(
                "XBrainLab.ui.application_publication_renderer.logger.error"
            ) as log_error,
        ):
            assert renderer._render_and_acknowledge(first) is not True
            for _ in range(DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS):
                assert renderer._attempt_pending_render() is False

            assert renderer.pending_publication == first
            assert renderer.retry_timer.isActive() is True
            acknowledge.assert_not_called()
            assert (
                service._view_event_publisher.has_delivered_revision(first.revision)
                is False
            )

            assert renderer._render_and_acknowledge(latest) is not True
            assert renderer.pending_publication == latest
            assert ledger.record_rendered(latest) is True
            assert renderer._attempt_pending_render() is True

            acknowledge.assert_called_once()
            assert acknowledge.call_args.args[0] == latest.revision
            assert service._view_event_publisher.has_delivered_revision(latest.revision)
            assert renderer.pending_publication is None
            log_error.assert_not_called()
    finally:
        renderer.cleanup()
        ledger.cleanup()
        main_window._application_publication_renderer = None
        service.close()


def test_materialized_panel_without_revision_ledger_blocks_desktop_revision(
    main_window,
):
    class PanelWithoutLedger(QWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self._publication_port = Observable()

    panel = PanelWithoutLedger(main_window)
    main_window.visualization_panel = panel
    main_window._loaded_panel_indices.add(4)
    main_window._application_publication_renderer = SimpleNamespace(service=object())

    publication = get_application_service(main_window.study).get_view_publication()
    assert main_window._render_application_view_publication(publication) is False


@pytest.mark.parametrize(
    ("training_reliable", "state_reliable", "message", "allows_close"),
    [
        (True, True, "No active trainer.", True),
        (False, True, "Training state unavailable.", False),
        (True, False, "No active trainer.", True),
    ],
    ids=["no-active-trainer", "unreliable-liveness", "unrelated-snapshot-error"],
)
def test_failed_stop_depends_only_on_training_liveness(
    training_reliable, state_reliable, message, allows_close
):
    state = replace(
        ApplicationStateSnapshot.empty(),
        training_liveness_reliable=training_reliable,
        state_reliable=state_reliable,
        active_training=ActiveTrainingSnapshot(is_running=False),
    )
    result = SimpleNamespace(failed=True, message=message, state=state)
    assert MainWindow._training_stop_result_allows_close(result) is allows_close


def test_training_close_ready_is_not_reused_outside_active_close_attempt(main_window):
    main_window._training_close_ready = True
    main_window._closing_in_progress = False

    get_application_service(main_window.study)
    with (
        patch(
            "XBrainLab.ui.main_window.execute_application_command_async",
            return_value=True,
        ) as execute,
    ):
        assert main_window._stop_training_for_close() is False

    execute.assert_called_once()
    assert main_window._training_close_ready is False


def test_failed_close_check_restores_window_interaction(
    main_window, close_assistant, assistant_dock
):
    dock = assistant_dock

    get_application_service(main_window.study)
    with (
        patch(
            "XBrainLab.ui.main_window.execute_application_command_async",
            return_value=True,
        ) as dispatch,
    ):
        event = QCloseEvent()
        main_window.closeEvent(event)
        assert event.isAccepted() is False
        dispatch.assert_called_once()
        assert main_window.centralWidget().isEnabled() is False
        assert dock.isEnabled() is False

        dispatch.call_args.kwargs["on_error"](
            (RuntimeError, RuntimeError("state failed"), "")
        )

    assert main_window._closing_in_progress is False
    assert main_window._shutdown_fence_active is False
    assert main_window.centralWidget().isEnabled() is True
    assert dock.isEnabled() is True
    close_assistant.assert_not_called()


@pytest.mark.parametrize("released", [True, False])
def test_shutdown_fence_release_retries_before_restoring_interaction(
    lazy_window, qtbot, released
):
    from XBrainLab.ui.main_window import SHUTDOWN_FENCE_RELEASE_MAX_ATTEMPTS

    main_window = lazy_window
    main_window._closing_in_progress = True
    main_window._shutdown_fence_active = True
    main_window._set_close_interaction_enabled(False)
    main_window._shutdown_release_attempts = SHUTDOWN_FENCE_RELEASE_MAX_ATTEMPTS - 1
    with (
        patch.object(
            get_application_service(main_window.study),
            "release_shutdown_fence",
            side_effect=[False, released],
        ) as release,
        patch("XBrainLab.ui.main_window.ask_confirmation", return_value=True),
        patch.object(main_window, "close") as close,
    ):
        main_window._cancel_close_attempt()
        assert main_window._shutdown_release_retry_pending
        assert main_window._closing_in_progress
        assert not main_window.centralWidget().isEnabled()
        qtbot.waitUntil(lambda: release.call_count == 2, timeout=2000)
        if released:
            assert not main_window._closing_in_progress
            assert not main_window._shutdown_fence_active
            assert main_window.centralWidget().isEnabled()
            close.assert_not_called()
            return
        qtbot.waitUntil(lambda: close.called, timeout=1000)

    assert main_window._closing_in_progress is True
    assert main_window._shutdown_fence_active is True
    assert main_window._shutdown_only_mode is True
    assert main_window._force_shutdown_requested is True
    assert main_window.centralWidget().isEnabled() is False
    close.assert_called_once_with()
    assert (
        "could not resume normal operation" in main_window.statusBar().currentMessage()
    )


def test_force_shutdown_bypasses_failed_state_verification(
    main_window, close_assistant
):
    main_window._force_shutdown_requested = True
    event = QCloseEvent()

    with patch.object(main_window, "_stop_training_for_close") as stop:
        main_window.closeEvent(event)

    assert event.isAccepted() is True
    stop.assert_not_called()
    close_assistant.assert_called_once_with()


def test_close_stop_ack_does_not_rebuild_unavailable_mutable_state(
    main_window, assistant_dock
):
    window = main_window
    study = window.study
    dock = assistant_dock

    service = get_application_service(study)
    with patch(
        "XBrainLab.ui.main_window.execute_application_command_async",
        return_value=True,
    ) as dispatch:
        event = QCloseEvent()
        window.closeEvent(event)

    assert event.isAccepted() is False
    assert service.shutdown_lifecycle.is_shutdown_fenced is True
    service.state_snapshot.build = Mock(
        side_effect=RuntimeError("state backend unavailable"),
    )
    started_at = time.monotonic()
    result = service.execute(StopTrainingCommand(wait_timeout=0.0))
    elapsed = time.monotonic() - started_at

    assert elapsed < 0.1
    assert result.ok is True
    assert result.diagnostics["control_path"] == "lock_independent"
    assert result.diagnostics["state_publication_deferred"] is True
    service.state_snapshot.build.assert_not_called()

    dispatch.assert_called_once()
    dispatch.call_args.kwargs["on_result"](result)

    assert service.shutdown_lifecycle.is_shutdown_fenced is True
    assert window._closing_in_progress is True
    assert window._shutdown_fence_active is True
    assert window._training_close_ready is True
    assert window._shutdown_release_retry_pending is False
    central_widget = window.centralWidget()
    assert central_widget is not None
    assert central_widget.isEnabled() is False
    assert dock.isEnabled() is False


def test_close_does_not_wait_for_application_command_lock(main_window, qtbot):
    window = main_window
    study = window.study
    service = get_application_service(study)
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_command_lock() -> None:
        with service._command_lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    lock_holder = threading.Thread(target=hold_command_lock)
    lock_holder.start()
    try:
        assert lock_acquired.wait(timeout=1.0)

        with patch.object(window, "_schedule_close_retry") as retry:
            event = QCloseEvent()
            started_at = time.monotonic()
            window.closeEvent(event)
            elapsed = time.monotonic() - started_at

            assert elapsed < 0.1
            assert event.isAccepted() is False
            assert window._shutdown_fence_active is True
            assert window._training_close_check_in_flight is True

            heartbeat: list[bool] = []
            QTimer.singleShot(0, lambda: heartbeat.append(True))
            qtbot.waitUntil(lambda: bool(heartbeat), timeout=1000)

            release_lock.set()
            qtbot.waitUntil(lambda: window._training_close_ready, timeout=1000)
            retry.assert_called_once()

    finally:
        release_lock.set()
        lock_holder.join(timeout=1.0)
        assert not lock_holder.is_alive()
    window._closing_in_progress = True
    window._shutdown_fence_active = True
    window._training_close_ready = True


def test_close_fences_headless_training_before_async_stop_dispatch(main_window):
    window = main_window
    study = window.study
    service = get_application_service(study)

    with patch(
        "XBrainLab.ui.main_window.execute_application_command_async",
        return_value=True,
    ):
        event = QCloseEvent()
        window.closeEvent(event)

    blocked = service.execute(TrainCommand(confirmed=True))

    assert event.isAccepted() is False
    assert window._shutdown_fence_active is True
    assert service.shutdown_lifecycle.is_shutdown_fenced is True
    assert blocked.failed is True
    assert "closing" in blocked.message

    service.release_shutdown_fence()
    window._training_close_check_in_flight = False
    window._closing_in_progress = True
    window._shutdown_fence_active = True
    window._training_close_ready = True


def test_close_before_runtime_initialization_does_not_construct_service(
    main_window, qtbot
):
    window = main_window
    study = window.study
    window.show()

    assert getattr(study, "_application_service", None) is None
    assert window.close() is True
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=1000)

    assert window._closing_in_progress is True
    assert window._training_close_ready is False
    assert window._training_close_check_in_flight is False
    assert window._shutdown_fence_active is False
    assert getattr(study, "_application_service", None) is None
    assert application_command_registry().active_count(window) == 0


def test_close_waits_when_assistant_thread_ownership_is_not_released(
    main_window, close_assistant
):
    close_assistant.return_value = False
    event = QCloseEvent()

    with (
        patch.object(main_window, "_stop_training_for_close", return_value=True),
        patch("XBrainLab.ui.main_window.QTimer.singleShot") as retry,
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    retry.assert_called_once()
    assert "Assistant is still stopping" in main_window.statusBar().currentMessage()


def test_main_window_replays_latest_info_to_new_panels(main_window):
    """Product MainWindow should not double-subscribe aggregate info refresh."""
    from XBrainLab.ui.components.info_panel import AggregateInfoPanel

    window = main_window
    panel = AggregateInfoPanel(window)
    state = ApplicationStateSnapshot.empty()
    publication = ApplicationViewPublication(
        generation=1,
        state=state,
        capabilities=build_capability_policy(state),
        data_summary_rows=({"is_raw": True, "n_channels": 22},),
    )
    assert window.info_service.render_publication(publication)

    def summary_value(name: str) -> str:
        item = panel.table.item(panel.row_map[name], 1)
        assert item is not None
        return item.text()

    assert summary_value("Channels") == "22"
    panel = AggregateInfoPanel(window)
    assert summary_value("EEG files") == "1"
    assert summary_value("Channels") == "22"


def test_init_panels_never_resolves_workflow_controllers(
    make_lazy_window,
    qtbot,
):
    """Lazy product panels must materialize only through typed ports."""
    with (
        patch(
            "XBrainLab.ui.main_window._load_panel_class",
            return_value=lambda **kwargs: QWidget(kwargs["parent"]),
        ) as load_panel_class,
    ):
        window = make_lazy_window()
        load_panel_class.assert_not_called()
        window.switch_page(0)
        ready_panels: list[QWidget] = []
        window.switch_page(2, on_ready=ready_panels.append)
        qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=1_000)

    loaded_classes = [call.args[1] for call in load_panel_class.call_args_list]
    assert sorted(loaded_classes) == ["DatasetPanel", "TrainingPanel"]
    assert window.stack.count() == 5


@pytest.mark.parametrize(
    ("index", "attribute", "port_names"),
    [
        (0, "dataset_panel", ("publication_port",)),
        (1, "preprocess_panel", ("publication_port",)),
        (
            2,
            "training_panel",
            ("publication_port", "query_port", "action_port", "transient_port"),
        ),
        (3, "evaluation_panel", ("publication_port", "query_port", "action_port")),
        (4, "visualization_panel", ("publication_port", "query_port", "action_port")),
    ],
)
def test_materialized_panel_receives_its_declared_ports(
    index, attribute, port_names, main_window
):
    window = main_window
    runtime = window.application_runtime
    assert runtime is not None
    received = []

    class PanelProbe(QWidget):
        def __init__(self, *, parent, **ports):
            super().__init__(parent)
            received.append((parent, ports))

    panel = window._materialize_panel(index, panel_class=PanelProbe)
    expected = dict.fromkeys(port_names, runtime)
    expected["desktop_dispatch"] = True
    if "transient_port" in expected:
        expected["transient_port"] = runtime.training_progress
    assert received == [(window, expected)]
    assert panel is getattr(window, attribute)
    assert window.stack.widget(index) is panel

    # A mounted widget without an update_panel hook is still ready to open.
    ready: list[QWidget] = []
    assert window.switch_page(index, on_ready=ready.append) is True
    assert window.stack.currentWidget() is panel
    assert ready == [panel]


def test_initial_panel_lazy_load_preserves_current_page(lazy_window):
    """Replacing the visible placeholder must not jump to the next panel."""
    window = lazy_window
    with patch(
        "XBrainLab.ui.main_window._load_panel_class",
        return_value=lambda **kwargs: QWidget(),
    ):
        assert window.stack.currentIndex() == 0
        window._schedule_initial_panel_load()

    assert window.stack.currentIndex() == 0
    assert window.nav_btns[0].isChecked()


def test_startup_prewarm_keeps_the_dataset_panel_created_before_first_show(
    make_main_window,
):
    """Startup and the background prewarm result must share one Dataset widget."""
    with (
        patch.object(MainWindow, "_schedule_startup_prewarm"),
        patch(
            "XBrainLab.ui.main_window._load_panel_class",
            return_value=lambda **kwargs: QLabel("Ready", kwargs["parent"]),
        ) as load_panel,
    ):
        window = make_main_window()
        dataset = window.stack.currentWidget()
        assert isinstance(dataset, QLabel)
        assert dataset is getattr(window, "dataset_panel", None)
        assert window.stack.currentIndex() == 0
        assert window.nav_btns[0].isChecked()

        window._on_startup_prewarm_result({"loaded": [], "failed": []})

    load_panel.assert_called_once()
    assert load_panel.call_args.args[1] == "DatasetPanel"
    assert window.stack.currentWidget() is dataset
    assert window._loaded_panel_indices == {0}


@contextmanager
def _capture_worker_starts():
    """Keep the real worker and its signals without launching background imports."""
    pool = QThreadPool()
    with (
        patch(
            "XBrainLab.ui.main_window._require_global_thread_pool", return_value=pool
        ),
        patch.object(pool, "start") as start,
    ):
        yield start


def test_startup_prewarm_start_failure_releases_worker_for_retry(main_window):
    """A thread-pool setup fault must not permanently disable prewarming."""
    with _capture_worker_starts() as start:
        start.side_effect = RuntimeError("injected prewarm start failure")
        main_window._start_startup_prewarm()
        assert main_window._startup_prewarm_worker is None
        start.assert_called_once()

        start.reset_mock(side_effect=True)
        main_window._start_startup_prewarm()
        assert main_window._startup_prewarm_worker is not None
        start.assert_called_once_with(main_window._startup_prewarm_worker)


def test_startup_prewarm_does_not_start_during_shutdown(main_window):
    window = main_window
    window._closing_in_progress = True

    with (
        patch("XBrainLab.ui.main_window.Worker") as worker,
        patch("XBrainLab.ui.main_window._require_global_thread_pool") as thread_pool,
    ):
        window._start_startup_prewarm()

    worker.assert_not_called()
    thread_pool.assert_not_called()
    assert window._startup_prewarm_worker is None


def test_panel_prepare_start_failure_is_visible_and_retryable(lazy_window):
    """A failed worker start must release the panel slot for the next click."""
    window = lazy_window

    with _capture_worker_starts() as start:
        start.side_effect = RuntimeError("injected panel start failure")
        window._request_panel_prepare(1)
        start.assert_called_once()
        assert window._panel_preparation is None
        status_bar = window.statusBar()
        assert status_bar is not None
        assert "Could not open Preprocess" in status_bar.currentMessage()

        start.reset_mock(side_effect=True)
        window._request_panel_prepare(1)
        preparation = window._panel_preparation
        assert preparation is not None and preparation.index == 1
        start.assert_called_once_with(preparation.worker)
    preparation.handle_finished()


@pytest.mark.parametrize("failure_kind", ["constructor", "type"])
def test_prepared_panel_materialization_failure_rolls_back_and_can_retry(
    lazy_window,
    qtbot,
    failure_kind,
):
    """A bad prepared class must not poison the cache or replace its placeholder."""
    window = lazy_window
    wrong_type_objects: list[QObject] = []

    class _ConstructorFailure(QWidget):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            raise RuntimeError("injected constructor failure")

    def _wrong_type(*args, **kwargs):
        parent = kwargs.get("parent") or args[-1]
        wrong_type = QObject(parent)
        wrong_type_objects.append(wrong_type)
        return wrong_type

    class _RetryPanel(QWidget):
        def __init__(self, *_args, **_kwargs):
            super().__init__()

    bad_prepared_class = (
        _ConstructorFailure if failure_kind == "constructor" else _wrong_type
    )
    window._show_page(1)

    window._on_panel_prepare_result(1, bad_prepared_class)
    qtbot.waitUntil(
        lambda: 1 not in window._panel_materialization_pending,
        timeout=1_000,
    )

    assert 1 not in window._prepared_panel_classes
    assert 1 not in window._loaded_panel_indices
    assert window.stack.count() == 5
    placeholder = window.stack.widget(1)
    assert placeholder is not None
    assert placeholder is getattr(window, "preprocess_panel", None)
    detail = placeholder.findChild(QLabel, "LazyPanelPlaceholderDetail")
    assert detail is not None
    assert "Select it again to retry" in detail.text()
    if wrong_type_objects:
        assert sip.isdeleted(wrong_type_objects[0])

    with _capture_worker_starts() as start:
        assert window.switch_page(1) is False

    retry_delivery = window._panel_preparation
    assert retry_delivery is not None and retry_delivery.index == 1
    start.assert_called_once_with(retry_delivery.worker)
    retry_delivery.handle_result(_RetryPanel)
    retry_delivery.handle_finished()
    qtbot.waitUntil(lambda: 1 in window._loaded_panel_indices, timeout=1_000)

    assert isinstance(window.stack.widget(1), _RetryPanel)
    assert window.stack.widget(1) is getattr(window, "preprocess_panel", None)
    assert window._prepared_panel_classes == {}
    assert window._panel_preparation is None


def test_failed_panel_insert_restores_current_page_and_releases_replacement(
    lazy_window, qtbot
):
    window = lazy_window
    window._show_page(1)
    stack = window.stack
    original = stack.currentWidget()
    replacement = QWidget(window)
    insert = stack.insertWidget

    def fail_after_insert(index, widget):
        insert(index, widget)
        if widget is replacement:
            raise RuntimeError("failed after insertion")

    with (
        patch.object(stack, "insertWidget", fail_after_insert),
        pytest.raises(RuntimeError, match="failed after insertion"),
    ):
        window._materialize_panel(1, panel_class=lambda **_ports: replacement)
    assert stack.count() == 5
    assert original is not None
    assert (
        stack.currentWidget() is original is getattr(window, "preprocess_panel", None)
    )
    assert 1 not in window._loaded_panel_indices
    qtbot.waitUntil(lambda: sip.isdeleted(replacement), timeout=1000)


def test_materialize_panel_disposes_rejected_qobject_before_raising(
    lazy_window,
):
    """A newly constructed wrong-type QObject must not outlive the failed call."""
    window = lazy_window
    rejected_objects: list[QObject] = []

    def _wrong_type(*args, **kwargs):
        parent = kwargs.get("parent") or args[-1]
        rejected = QObject(parent)
        rejected_objects.append(rejected)
        return rejected

    with pytest.raises(TypeError, match="did not create a QWidget"):
        window._materialize_panel(1, panel_class=_wrong_type)

    assert len(rejected_objects) == 1
    assert sip.isdeleted(rejected_objects[0])


def test_main_window_background_worker_construction_failures_release_ownership(
    lazy_window,
):
    """Worker construction faults must leave both background paths retryable."""
    window = lazy_window

    with patch(
        "XBrainLab.ui.main_window.Worker",
        side_effect=RuntimeError("injected worker construction failure"),
    ):
        window._start_startup_prewarm()
        window._request_panel_prepare(1)

    assert window._startup_prewarm_worker is None
    assert window._panel_preparation is None
    status_bar = window.statusBar()
    assert status_bar is not None
    assert "Could not open Preprocess" in status_bar.currentMessage()


@pytest.mark.parametrize(
    ("entry", "panel_index", "panel_name"),
    [
        ("button", 1, "PreprocessPanel"),
        ("button", 2, "TrainingPanel"),
        ("switch_page", 2, "TrainingPanel"),
    ],
)
def test_navigation_refreshes_first_open_on_gui_thread_without_blocking(
    main_window, qtbot, entry, panel_index, panel_name
):
    """A slow import must yield to the GUI before the mounted panel is refreshed."""
    construction_threads: list[QThread] = []
    load_calls: list[str] = []
    ready_panels = []

    class PreparedPanel(QLabel):
        def __init__(self, *, parent, **_ports):
            super().__init__("Waiting for refresh", parent)
            current_thread = QThread.currentThread()
            assert current_thread is not None
            construction_threads.append(current_thread)

        def update_panel(self):
            self.setText("Refreshed")

    def slow_panel_load(_module: str, class_name: str):
        load_calls.append(class_name)
        time.sleep(0.18)
        return PreparedPanel

    def record_ready(panel):
        ready_panels.append((panel, window.stack.currentWidget(), panel.text()))

    with (
        patch(
            "XBrainLab.ui.main_window._load_panel_class", side_effect=slow_panel_load
        ),
    ):
        window = main_window

        started_at = time.perf_counter()
        if entry == "button":
            window.nav_btns[panel_index].click()
        else:
            assert window.switch_page(panel_index, on_ready=record_ready) is False

        assert time.perf_counter() - started_at < 0.05
        assert window.stack.currentIndex() == panel_index
        assert construction_threads == []
        if entry == "button":
            # A second click during preparation must reuse the same job.
            window.nav_btns[panel_index].click()
        qtbot.waitUntil(
            lambda: isinstance(window.stack.currentWidget(), PreparedPanel),
            timeout=2_000,
        )

    application = QCoreApplication.instance()
    assert application is not None
    assert construction_threads == [application.thread()]
    assert load_calls == [panel_name]
    panel = window.stack.currentWidget()
    assert isinstance(panel, PreparedPanel)
    assert panel.text() == "Refreshed"
    if entry == "switch_page":
        assert panel is getattr(window, "training_panel", None)
        assert ready_panels == [(panel, panel, "Refreshed")]


@pytest.mark.parametrize("index", [1, 3], ids=["background", "gui"])
def test_panel_prepare_result_is_dropped_after_window_deletion(
    lazy_window, qtbot, index
):
    window = lazy_window
    release = threading.Event()
    constructed = []

    def load(*_args):
        if index == 1:
            assert release.wait(3)

        def panel(**_kwargs):
            constructed.append(True)
            return QWidget()

        return panel

    with patch("XBrainLab.ui.main_window._load_panel_class", side_effect=load):
        window.nav_btns[index].click()
        preparation = window._panel_preparation
        assert preparation is not None
        if index == 1:
            assert preparation.worker is not None
            with qtbot.waitSignal(preparation.worker.signals.finished, timeout=3000):
                try:
                    window.deleteLater()
                    qtbot.waitUntil(lambda: sip.isdeleted(window), timeout=1000)
                finally:
                    release.set()
        else:
            assert preparation.worker is None
            window.deleteLater()
            qtbot.waitUntil(lambda: sip.isdeleted(window), timeout=1000)
        QCoreApplication.processEvents()
    assert constructed == []


def test_navigation_does_not_prepare_panels_during_shutdown(lazy_window):
    lazy_window._begin_close_attempt()
    assert not lazy_window.switch_page(2)
    assert lazy_window.stack.currentIndex() == 0
    assert lazy_window._panel_preparation is None
    assert not lazy_window._panel_prepare_queue


@pytest.mark.parametrize("visualization_first", [True, False])
@pytest.mark.parametrize("retry_before_delete", [True, False])
def test_agent_manager_init_failure_rolls_back_and_second_click_opens_dock(
    make_lazy_window,
    visualization_first,
    retry_before_delete,
):
    """A failed first assistant construction must leave the button retryable."""

    from XBrainLab.ui.components.agent_manager import AgentManager

    instances = []

    class Visualization(QWidget):
        def __init__(self, parent, **_ports):
            super().__init__(parent)
            self.tabs = QTabWidget(self)
            self.initial_receivers = self.tabs.receivers(self.tabs.currentChanged)

    class RetryManager(AgentManager):
        def init_ui(self):
            instances.append(self)
            super().init_ui()
            if len(instances) == 1:
                raise RuntimeError("simulated first construction failure")

        def toggle(self):
            self.chat_dock.show()

    with patch(
        "XBrainLab.ui.main_window._load_agent_manager_class", return_value=RetryManager
    ) as load_manager:
        window = make_lazy_window()
        assert window.agent_manager is None
        load_manager.assert_not_called()
        if visualization_first:
            window._materialize_panel(4, panel_class=Visualization)
        window.show()

        window.ai_btn.click()

        load_manager.assert_called_once()
        first_manager = instances[0]
        assert window.agent_manager is None
        assert first_manager._application_publication_coordinator._closed
        assert first_manager.chat_dock is not None
        assert first_manager.chat_dock.isVisible() is False
        assert window.ai_btn.isChecked() is False
        status_bar = window.statusBar()
        assert status_bar is not None
        assert "Try again" in status_bar.currentMessage()

        if not retry_before_delete:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        window.ai_btn.click()
        if not visualization_first:
            window._materialize_panel(4, panel_class=Visualization)

    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(instances) == 2
    second_manager = instances[1]
    assert second_manager.chat_dock is not None
    assert second_manager.chat_dock.isVisible() is True
    assert window.agent_manager is second_manager
    assert window.ai_btn.isChecked() is True
    panel = window.visualization_panel
    assert (
        panel.tabs.receivers(panel.tabs.currentChanged) == panel.initial_receivers + 1
    )
    assert window.findChildren(QDockWidget) == [second_manager.chat_dock]
    assert sip.isdeleted(first_manager.chat_dock)
    assert sip.isdeleted(first_manager)


@pytest.mark.parametrize("failure", [False, RuntimeError("cleanup pending")])
def test_failed_assistant_keeps_ownership_until_terminal(
    lazy_window, failure, monkeypatch
):
    from XBrainLab.ui.components.agent_manager import AgentManager

    window = lazy_window
    monkeypatch.setattr("XBrainLab.ui.main_window.ASSISTANT_SHUTDOWN_MAX_ATTEMPTS", 1)
    manager = AgentManager(window, window.study)
    manager.init_ui()
    dock = manager.chat_dock
    with (
        patch(
            "XBrainLab.ui.main_window._load_agent_manager_class",
            return_value=lambda *_args, **_kwargs: manager,
        ) as load,
        patch.object(manager, "init_ui", side_effect=RuntimeError("partial setup")),
        patch.object(manager, "close", side_effect=[failure, False, False]),
    ):
        window.init_agent()
        window.toggle_ai_dock()
        load.assert_called_once()
        assert window.agent_manager is None
        assert window.dockWidgetArea(dock) == Qt.DockWidgetArea.NoDockWidgetArea
        window._force_shutdown_requested = True
        with patch.object(window, "_schedule_close_retry") as retry:
            assert not window.close()
            assert window._shutdown_only_mode
            assert window._assistant_shutdown_attempts == 1
            retry.assert_called_once_with()
            retry.reset_mock()
            manager.model_download_lifecycle.terminal.emit(False, "Cancelled")
            retry.assert_called_once_with(delay_ms=0)
            retry.reset_mock()
            manager.assistant_runtime.cleanup_finished.emit(True, "")
            retry.assert_called_once_with(delay_ms=0)
            assert window._assistant_shutdown_attempts == 0
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not sip.isdeleted(manager)
        assert not sip.isdeleted(dock)
    assert window.close()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert sip.isdeleted(manager)
    assert sip.isdeleted(dock)


@pytest.mark.parametrize("requested", [False, True])
def test_data_prewarm_does_not_open_hidden_widgets_or_lose_first_click(
    lazy_window, qtbot, requested
):
    window = lazy_window
    state = ApplicationStateSnapshot.empty()
    state = replace(state, raw=replace(state.raw, loaded=True, count=1))
    publication = ApplicationViewPublication(1, state, build_capability_policy(state))
    failures = []
    with (
        _capture_worker_starts() as start,
        patch.object(PythonThreadWorker, "start", autospec=True) as dependency,
    ):
        window._render_application_view_publication(publication)
        window._render_application_view_publication(publication)
        qtbot.waitUntil(lambda: start.called and dependency.called)
        assert window.stack.currentIndex() == 0
        assert not window._loaded_panel_indices
        status = window.statusBar().currentMessage()
        if requested:
            window.switch_page(1, on_failed=failures.append)
        start.assert_called_once()
        dependency.assert_called_once()
        for worker in (start.call_args.args[0], dependency.call_args.args[0]):
            worker.signals.error.emit((ImportError, ImportError("unavailable")))
            worker.signals.finished.emit()
        assert window.background_work_snapshot()["idle"]
        if requested:
            assert [failure.panel_index for failure in failures] == [1]
        else:
            assert window.statusBar().currentMessage() == status
        window.switch_page(1)
        assert start.call_count == 2
        retry = start.call_args.args[0]
        retry.signals.result.emit(lambda **kwargs: QWidget(kwargs["parent"]))
        retry.signals.finished.emit()
        qtbot.waitUntil(lambda: 1 in window._loaded_panel_indices)
        assert window.stack.currentWidget() is window.preprocess_panel


def test_dependency_submission_failure_allows_immediate_retry_with_another_page_queued(
    lazy_window, qtbot
):
    window = lazy_window
    ready = []
    window._startup_prewarm_worker = object()
    window.switch_page(
        2, on_failed=lambda _: window.switch_page(2, on_ready=ready.append)
    )
    window.switch_page(3)
    with (
        patch.object(PythonThreadWorker, "start", autospec=True) as start,
        patch(
            "XBrainLab.ui.main_window._load_panel_class",
            return_value=lambda **_: QWidget(),
        ),
    ):
        start.side_effect = [RuntimeError("thread unavailable"), None]
        window._startup_prewarm_worker = None
        window._start_next_panel_prepare()
        qtbot.waitUntil(lambda: start.call_count == 2)
        retry = start.call_args.args[0]
        retry.signals.result.emit(SimpleNamespace(__name__="torch"))
        retry.signals.finished.emit()
        qtbot.waitUntil(lambda: bool(ready))
    assert ready == [window.training_panel]
    assert window.stack.currentWidget() is window.training_panel
    assert 3 in window._prepared_panel_classes
    assert window.background_work_snapshot()["idle"]
