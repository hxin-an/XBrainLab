import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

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

from tests.unit.ui.panel_support import forbid_calls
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
from XBrainLab.ui import main_window as desktop
from XBrainLab.ui.application_capabilities import ApplicationUiRuntime
from XBrainLab.ui.application_publication_renderer import (
    DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS,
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

    widths = []
    resize = main_window.resizeDocks

    def observe(docks, sizes, orientation):
        widths.append((docks, sizes, orientation))
        resize(docks, sizes, orientation)

    with (
        forbid_calls(dock, "setMinimumWidth"),
        patch.object(main_window, "resizeDocks", observe),
    ):
        main_window._apply_assistant_dock_width()
    [(docks, sizes, orientation)] = widths
    assert docks == [dock] and sizes[0] > 0
    assert orientation is Qt.Orientation.Horizontal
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


def test_assistant_dock_repeated_toggle_preserves_workflow_and_shell(
    main_window, qtbot
):
    """Every open preserves the workflow width and every hide restores geometry."""
    with _normal_shell(main_window, qtbot) as (dock, baseline):
        central = main_window.centralWidget()
        assert central is not None
        workflow_width = central.width()
        for _ in range(3):
            _set_dock_visible(qtbot, main_window, dock, True)
            # Allow two pixels for Qt dock chrome and frame rounding.
            assert abs(central.width() - workflow_width) <= 2
            _set_dock_visible(qtbot, main_window, dock, False)
            assert main_window.geometry() == baseline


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
    with patch.object(desktop, "_load_panel_class", load):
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


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("model", [False, True])
@pytest.mark.parametrize("settings", [False, True])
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


@pytest.fixture
def pending_stop(main_window, monkeypatch):
    """Hold the asynchronous stop until the test supplies a terminal callback."""
    get_application_service(main_window.study)
    pending = []

    def submit(window, command, *, on_result, on_error, allow_during_shutdown):
        assert window is main_window
        assert command == StopTrainingCommand(wait_timeout=0.0)
        assert allow_during_shutdown
        assert callable(on_error)
        pending.append((on_result, on_error))
        return True

    monkeypatch.setattr(desktop, "execute_application_command_async", submit)
    return pending


@pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "still-running"])
def test_close_shutdown_requests_nonblocking_training_stop(
    main_window, stopped, pending_stop
):
    result = CommandResult.success_result(
        "stop_training",
        "Stopped" if stopped else "Stopping",
        None,
        ChangedState(),
        {"stopped": stopped},
    )
    with forbid_calls(ApplicationUiRuntime, "wait_for_background_tasks"):
        main_window._begin_close_attempt()
        assert not main_window._stop_training_for_close()
        assert main_window._training_close_check_in_flight
        [(complete, _)] = pending_stop
        complete(result)

    assert main_window._training_close_ready is stopped
    assert main_window._closing_in_progress
    assert main_window._training_close_check_in_flight is False
    assert main_window._close_retry_timer.isActive()
    assert main_window._close_retry_timer.thread() is main_window.thread()


@pytest.fixture
def close_assistant(main_window):
    attempts = []

    def close():
        attempts.append(main_window._closing_in_progress)
        return main_window.agent_manager.ready

    main_window.agent_manager = SimpleNamespace(
        close=close,
        ready=True,
        assistant_runtime=None,
        assistant_owned_subprocess_count=lambda: 0,
    )
    return attempts


@pytest.fixture
def close_retries(main_window, monkeypatch):
    delays = []

    def schedule(*, delay_ms=None):
        delays.append(delay_ms)

    monkeypatch.setattr(main_window, "_schedule_close_retry", schedule)
    return delays


@pytest.fixture
def assistant_dock(main_window):
    dock = QDockWidget("Assistant", main_window)
    dock.setWidget(QWidget())
    main_window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    return dock


def test_close_waits_when_training_thread_does_not_stop(
    main_window, close_assistant, pending_stop
):
    event = QCloseEvent()
    main_window.closeEvent(event)
    assert len(pending_stop) == 1
    assert event.isAccepted() is False
    assert not close_assistant
    assert not main_window._close_retry_timer.isActive()
    assert "Training is still stopping" in main_window.statusBar().currentMessage()


@pytest.mark.parametrize("source", ["prewarm", "import", "gui"])
def test_close_waits_for_owned_ui_background_work(
    main_window, qtbot, source, close_assistant, close_retries
):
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
        forbid_calls(main_window, "_begin_desktop_render_shutdown"),
    ):
        main_window.closeEvent(event)
        assert not event.isAccepted()
        assert not close_assistant
        qtbot.waitUntil(lambda: main_window._training_close_ready)
        assert close_retries == [None]
        close_retries.clear()
        event = QCloseEvent()
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    assert close_assistant == [True]
    assert close_retries == [None]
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
    assert main_window.background_work_snapshot()["idle"]
    main_window._close_attempt_id = "pending-render"
    monkeypatch.setattr(
        main_window,
        "evaluation_panel",
        SimpleNamespace(evaluation_background_work_snapshot=lambda: owner_snapshot),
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


def _observe_shutdown(monkeypatch, events, *hooks):
    """Record call order without replacing any owner's shutdown behavior."""
    for label, hook in hooks:

        def record(*args, method=hook, event=label, **kwargs):
            events.append(event)
            return method(*args, **kwargs)

        monkeypatch.setattr(hook.__self__, hook.__name__, record)


@pytest.mark.parametrize(
    "runtime_closed,geometry_saved", [(False, False), (True, False), (True, True)]
)
def test_close_verifies_and_releases_owners_in_order(
    make_lazy_window, qtbot, monkeypatch, runtime_closed, geometry_saved
):
    steps = []
    emitted = []

    class ObservedWindow(MainWindow):
        def _arm_close_retry(self, attempt, delay_ms):
            assert delay_ms >= 0
            super()._arm_close_retry(attempt, delay_ms)
            assert self._close_retry_timer.isActive()
            steps.append("retry")

    main_window = make_lazy_window(ObservedWindow)
    if geometry_saved:
        main_window.show()
        qtbot.waitUntil(main_window.isVisible, timeout=1_000)

    from XBrainLab.ui.components.agent_manager import AgentManager

    def terminal(snapshot):
        steps.append("terminal")
        emitted.append(snapshot)

    main_window.shutdown_completed.connect(terminal)
    renderer = main_window._ensure_application_publication_renderer()
    assert renderer is not None
    manager = AgentManager(main_window, main_window.study)
    main_window.agent_manager = manager
    plots = main_window._materialize_panel(1).preview_widget
    visualization = main_window._materialize_panel(4)
    _observe_shutdown(
        monkeypatch,
        steps,
        ("fence", main_window._ensure_shutdown_fence_for_close),
        ("training", main_window._stop_training_for_close),
        ("qt-close", main_window._delegate_close_event_if_alive),
        ("assistant", manager.close),
        ("processes", manager.assistant_owned_subprocess_count),
        ("idle", visualization.native_render_work_idle),
        ("pause", plots.prepare_for_shutdown),
        ("visualization", visualization.finalize_native_render_resources),
        ("preprocess", plots.finalize_native_plot_shutdown),
        ("renderer", renderer.cleanup),
    )

    close_runtime = ApplicationUiRuntime.close

    def close(runtime):
        if runtime.study is main_window.study:
            steps.append("application")
            if not runtime_closed:
                return False
        return close_runtime(runtime)

    monkeypatch.setattr(ApplicationUiRuntime, "close", close)

    def persist():
        steps.append("geometry")
        return geometry_saved

    monkeypatch.setattr(main_window.window_geometry, "persist_before_close", persist)
    event = QCloseEvent()
    main_window.closeEvent(event)
    assert not event.isAccepted()
    qtbot.waitUntil(
        lambda: main_window._training_close_ready
        and main_window._close_retry_timer.isActive()
    )
    assert steps == ["fence", "training", "retry"]
    steps.clear()
    main_window._close_retry_timer.stop()
    main_window.closeEvent(event)
    assert plots._native_plot_finalized
    assert visualization.native_render_resources_finalized()
    assert renderer._disposed
    expected = [
        "fence",
        "training",
        "assistant",
        "idle",
        "processes",
        "pause",
        "visualization",
        "preprocess",
        "pause",  # Native finalization checks quiescence again.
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


@pytest.mark.parametrize("pending", ["render", "finalizer", "forced prewarm"])
def test_close_retries_until_owned_work_finishes(
    main_window, close_assistant, close_retries, pending
):
    steps = []
    if pending == "forced prewarm":
        main_window._force_shutdown_requested = True
        main_window._startup_prewarm_worker = object()
    else:
        main_window.visualization_panel = SimpleNamespace(
            begin_native_render_shutdown=lambda: steps.append("shutdown"),
            native_render_work_idle=lambda: steps.append("idle") or pending != "render",
            finalize_native_render_resources=lambda: steps.append("finalize") or False,
        )
    event = QCloseEvent()
    with forbid_calls(main_window, "_delegate_close_event_if_alive"):
        main_window.closeEvent(event)
    assert not event.isAccepted()
    if pending == "render":
        assert steps.count("shutdown") == 1
        assert "idle" in steps
        assert "finalize" not in steps
    if pending == "finalizer":
        assert steps.count("finalize") == 1
    assert close_assistant == [True]
    assert close_retries == [None]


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
    finalized = []
    visualization_panel = SimpleNamespace(
        native_render_work_idle=lambda: True,
        finalize_native_render_resources=lambda: finalized.append(finished.is_set())
        or True,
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

        assert finalized == [False]
        assert event.isAccepted()
        assert not finished.is_set()
    finally:
        release.set()
        qtbot.waitUntil(finished.is_set, timeout=1000)


def test_cancelled_close_restores_each_view_after_quiescence(main_window, monkeypatch):
    events = []
    renderer = main_window._ensure_application_publication_renderer()
    assert renderer is not None
    plots = main_window._materialize_panel(1).preview_widget
    sidebar = main_window._materialize_panel(2).sidebar
    evaluation = main_window._materialize_panel(3)
    visualization = main_window._materialize_panel(4)
    _observe_shutdown(
        monkeypatch,
        events,
        ("stop preview", sidebar.pause_training_resource_previews),
        ("resume preview", sidebar.resume_training_resource_previews),
        ("stop evaluation", evaluation.begin_evaluation_render_shutdown),
        ("resume evaluation", evaluation.cancel_evaluation_render_shutdown),
        ("stop render", visualization.begin_native_render_shutdown),
        ("resume render", visualization.cancel_native_render_shutdown),
        ("pause plots", plots.prepare_for_shutdown),
        ("resume plots", plots.resume_after_cancelled_shutdown),
        ("pause delivery", renderer.pause_for_shutdown),
        ("resume delivery", renderer.resume_after_cancelled_shutdown),
    )

    main_window._begin_close_attempt()
    assert events == ["stop preview", "stop evaluation", "stop render"]
    events.clear()
    main_window._begin_desktop_render_shutdown()
    main_window._begin_desktop_render_shutdown()
    assert events == ["pause delivery", "pause plots"]
    assert renderer._paused_for_shutdown and plots._native_plot_shutdown
    assert sidebar._training_resource_preview_shutdown_requested
    assert evaluation._evaluation_render_shutdown_requested
    assert visualization._native_render_shutdown_requested
    events.clear()
    main_window._restore_close_interaction()
    assert events == [
        "resume render",
        "resume evaluation",
        "resume preview",
        "resume plots",
        "resume delivery",
    ]
    assert not renderer._paused_for_shutdown
    assert not plots._native_plot_shutdown
    assert not sidebar._training_resource_preview_shutdown_requested
    assert not evaluation._evaluation_render_shutdown_requested
    assert not visualization._native_render_shutdown_requested
    assert not main_window._closing_in_progress


def test_force_close_does_not_pause_publications_before_application_work_is_idle(
    main_window,
    close_retries,
):
    main_window._force_shutdown_requested = True
    event = QCloseEvent()

    with (
        patch.object(
            ApplicationUiRuntime,
            "wait_for_background_tasks",
            lambda *_args, **_kw: False,
        ),
        forbid_calls(main_window, "_begin_desktop_render_shutdown"),
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    assert close_retries == [None]


@pytest.mark.parametrize("stage", ["queued", "gui", "background", "materialize"])
def test_cancelled_close_resumes_pending_panel_request(
    lazy_window, stage, qtbot, queued_imports
):
    window = lazy_window
    ready = []
    index = 3 if stage == "gui" else 1
    if stage == "queued":
        window.switch_page(0)
    window.switch_page(index, on_ready=ready.append)
    assert window._panel_preparation is not None
    if stage == "materialize":
        queued_imports[0].run()
    window._begin_close_attempt()
    if stage in {"queued", "background"}:
        queued_imports[0].run()
    QCoreApplication.processEvents()
    assert ready == []
    window._restore_close_interaction()
    if stage == "queued":
        qtbot.waitUntil(lambda: len(queued_imports) == 2, timeout=1000)
        queued_imports[1].run()
    qtbot.waitUntil(lambda: bool(ready), timeout=5000)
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
    assert not close_assistant
    assert not main_window.centralWidget().isEnabled()
    assert not dock.isEnabled()


@pytest.mark.parametrize("background", [False, True])
def test_close_retry_coalesces_and_arms_on_gui_thread(main_window, qtbot, background):
    main_window._begin_close_attempt()
    timer = main_window._close_retry_timer

    def schedule():
        main_window._schedule_close_retry(delay_ms=5000)
        main_window._schedule_close_retry(delay_ms=10000)

    if background:
        worker = threading.Thread(target=schedule)
        worker.start()
        worker.join(timeout=1)
        assert not worker.is_alive()
    else:
        schedule()
    qtbot.waitUntil(timer.isActive, timeout=1000)
    QCoreApplication.processEvents()
    assert timer.thread() is main_window.thread()
    assert timer.isSingleShot() and timer.interval() == 5000
    timer.stop()


def test_runtime_wrapper_panel_blocks_desktop_revision_until_ledger_commits(
    main_window,
):
    runtime = main_window.application_runtime
    assert runtime is not None
    service = get_application_service(main_window.study)
    publication = service.get_view_publication()
    panel = main_window._materialize_panel(
        4,
        panel_class=lambda parent, publication_port, **_: BasePanel(
            parent, publication_port=publication_port
        ),
    )
    assert panel.application_runtime is runtime
    assert not main_window._render_application_view_publication(publication)
    assert panel._application_render_ledger.record_rendered(publication)
    assert main_window._render_application_view_publication(publication)


def test_desktop_renderer_recovers_from_long_panel_deferral_without_false_error(
    main_window,
):
    from XBrainLab.ui import application_publication_renderer as publication_renderer

    renderer = main_window._ensure_application_publication_renderer()
    service = renderer.service
    initial = service.get_view_publication()
    first = replace(
        initial, generation=initial.generation + 1, revision=initial.revision + 1
    )
    latest = replace(
        first, generation=first.generation + 1, revision=first.revision + 1
    )
    panel = main_window._materialize_panel(
        0, panel_class=lambda parent, **_: BasePanel(parent)
    )
    ledger = panel._application_render_ledger
    with (
        patch.object(
            service,
            "acknowledge_view_publication_delivery",
            wraps=service.acknowledge_view_publication_delivery,
        ) as delivered,
        forbid_calls(publication_renderer.logger, "error"),
    ):
        assert renderer._render_and_acknowledge(first) is not True
        for _ in range(DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS):
            assert renderer._attempt_pending_render() is False

        assert renderer.pending_publication == first
        assert renderer.retry_timer.isActive() is True
        delivered.assert_not_called()
        assert (
            service._view_event_publisher.has_delivered_revision(first.revision)
            is False
        )

        assert renderer._render_and_acknowledge(latest) is not True
        assert renderer.pending_publication == latest
        assert ledger.record_rendered(latest) is True
        assert renderer._attempt_pending_render() is True

        assert delivered.call_count == 1
        assert delivered.call_args.args[0] == latest.revision
        assert service._view_event_publisher.has_delivered_revision(latest.revision)
        assert renderer.pending_publication is None


def test_materialized_panel_without_revision_ledger_blocks_desktop_revision(
    main_window,
):
    class PanelWithoutLedger(QWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self._publication_port = Observable()

    main_window._materialize_panel(
        4, panel_class=lambda parent, **_: PanelWithoutLedger(parent)
    )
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


def test_training_close_ready_is_not_reused_outside_active_close_attempt(
    main_window, pending_stop
):
    main_window._training_close_ready = True
    main_window._closing_in_progress = False
    assert not main_window._stop_training_for_close()
    assert len(pending_stop) == 1
    assert not main_window._training_close_ready


@pytest.mark.parametrize("queued", [False, True], ids=["timer", "queued-signal"])
def test_failed_training_stop_discards_queued_close(main_window, pending_stop, queued):
    event = QCloseEvent()
    main_window.closeEvent(event)
    assert not event.isAccepted()
    [(_, fail)] = pending_stop

    # A download can finish while the asynchronous training check is in flight.
    def retry():
        main_window._on_model_download_terminal(True, "")

    if queued:
        worker = threading.Thread(target=retry)
        worker.start()
        worker.join(timeout=1)
        assert not worker.is_alive()
    else:
        retry()

    fail((RuntimeError, RuntimeError("state failed"), ""))
    assert not main_window._closing_in_progress
    QCoreApplication.sendPostedEvents(main_window, QEvent.Type.MetaCall)
    assert not main_window._close_retry_timer.isActive()
    QCoreApplication.processEvents()
    assert len(pending_stop) == 1
    assert not main_window._closing_in_progress
    assert main_window.centralWidget().isEnabled()


def test_retired_stop_cannot_acknowledge_or_cancel_new_close(main_window, pending_stop):
    window = main_window
    window.closeEvent(QCloseEvent())
    [(complete, fail)] = pending_stop
    failure = (RuntimeError, RuntimeError("old stop failed"), "")
    fail(failure)
    assert not window._closing_in_progress
    window.closeEvent(QCloseEvent())
    assert len(pending_stop) == 2
    current = window._close_attempt_id
    complete(
        CommandResult.success_result(
            "stop_training", "Stopped", None, ChangedState(), {"stopped": True}
        )
    )
    assert window._training_close_check_in_flight
    assert not window._training_close_ready
    assert not window._close_retry_timer.isActive()
    fail(failure)
    assert window._close_attempt_id == current
    assert not window.centralWidget().isEnabled()


def test_recovery_rejects_new_close_and_nested_download_retry(
    main_window, pending_stop, qtbot, monkeypatch
):
    window = main_window
    window.closeEvent(QCloseEvent())
    [(_, fail)] = pending_stop
    window._shutdown_release_attempts = desktop.SHUTDOWN_FENCE_RELEASE_MAX_ATTEMPTS

    def retry_recovery(*args, **kwargs):
        window._on_model_download_terminal(True, "")
        QCoreApplication.processEvents()
        assert not window._close_retry_timer.isActive()
        return False

    monkeypatch.setattr(desktop, "ask_confirmation", retry_recovery)
    service = get_application_service(window.study)
    with patch.object(service, "release_shutdown_fence", return_value=False):
        fail((RuntimeError, RuntimeError("stop failed"), ""))
    assert window._shutdown_release_timer.isActive()
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted()
    assert len(pending_stop) == 1
    qtbot.waitUntil(lambda: not window._closing_in_progress, timeout=2500)
    assert not window._shutdown_fence_active
    window.closeEvent(QCloseEvent())
    assert len(pending_stop) == 2


def test_retired_timer_cannot_retry_the_next_close(main_window):
    main_window._begin_close_attempt()
    first = main_window._close_attempt_id
    main_window._cancel_close_attempt()
    main_window._begin_close_attempt()
    assert main_window._close_attempt_id != first
    main_window._arm_close_retry(first, 0)
    assert not main_window._close_retry_timer.isActive()
    main_window._schedule_close_retry()
    assert main_window._close_retry_timer.isActive()
    main_window._cancel_close_attempt()
    assert not main_window._close_retry_timer.isActive()


def test_failed_close_check_restores_window_interaction(
    main_window, close_assistant, assistant_dock, pending_stop
):
    event = QCloseEvent()
    main_window.closeEvent(event)
    assert not event.isAccepted()
    assert not main_window.centralWidget().isEnabled()
    assert not assistant_dock.isEnabled()
    [(_, fail)] = pending_stop
    fail((RuntimeError, RuntimeError("state failed"), ""))
    assert not main_window._closing_in_progress
    assert not main_window._shutdown_fence_active
    assert main_window.centralWidget().isEnabled()
    assert assistant_dock.isEnabled()
    assert not close_assistant


@pytest.mark.parametrize("released", [True, False])
def test_shutdown_fence_release_retries_before_restoring_interaction(
    lazy_window, qtbot, released
):
    from XBrainLab.ui.main_window import SHUTDOWN_FENCE_RELEASE_MAX_ATTEMPTS

    main_window = lazy_window
    main_window._closing_in_progress = True
    main_window._shutdown_fence_active = True
    main_window._set_close_interaction_enabled(False)
    forced = []
    main_window._shutdown_release_attempts = SHUTDOWN_FENCE_RELEASE_MAX_ATTEMPTS - 1
    with (
        patch.object(
            get_application_service(main_window.study),
            "release_shutdown_fence",
            side_effect=[False, released],
        ) as release,
        patch.object(desktop, "ask_confirmation", lambda *_a, **_kw: True),
        patch.object(
            main_window,
            "close",
            lambda: forced.append(main_window._force_shutdown_requested),
        ),
    ):
        main_window._cancel_close_attempt()
        assert main_window._shutdown_release_timer.isActive()
        assert main_window._closing_in_progress
        assert not main_window.centralWidget().isEnabled()
        qtbot.waitUntil(lambda: release.call_count == 2, timeout=2000)
        if released:
            assert not main_window._closing_in_progress
            assert not main_window._shutdown_fence_active
            assert main_window.centralWidget().isEnabled()
            assert not forced
            return
        qtbot.waitUntil(lambda: bool(forced), timeout=1000)

    assert main_window._closing_in_progress is True
    assert main_window._shutdown_fence_active is True
    assert main_window._shutdown_only_mode is True
    assert main_window._force_shutdown_requested is True
    assert main_window.centralWidget().isEnabled() is False
    assert forced == [True]
    assert (
        "could not resume normal operation" in main_window.statusBar().currentMessage()
    )


def test_force_shutdown_bypasses_failed_state_verification(
    main_window, close_assistant
):
    main_window._force_shutdown_requested = True
    event = QCloseEvent()

    with forbid_calls(main_window, "_stop_training_for_close"):
        main_window.closeEvent(event)

    assert event.isAccepted() is True
    assert close_assistant == [True]


def test_close_stop_ack_does_not_rebuild_unavailable_mutable_state(
    main_window, assistant_dock, pending_stop
):
    window = main_window
    study = window.study
    dock = assistant_dock

    service = get_application_service(study)
    event = QCloseEvent()
    window.closeEvent(event)
    [(complete, _)] = pending_stop

    assert event.isAccepted() is False
    assert service.shutdown_lifecycle.is_shutdown_fenced is True
    rebuilds = []

    def unavailable(*args, **kwargs):
        rebuilds.append(args)
        raise RuntimeError("state backend unavailable")

    service.state_snapshot.build = unavailable
    started_at = time.monotonic()
    result = service.execute(StopTrainingCommand(wait_timeout=0.0))
    elapsed = time.monotonic() - started_at

    assert elapsed < 0.1
    assert result.ok is True
    assert result.diagnostics["control_path"] == "lock_independent"
    assert result.diagnostics["state_publication_deferred"] is True
    assert not rebuilds

    complete(result)

    assert service.shutdown_lifecycle.is_shutdown_fenced is True
    assert window._closing_in_progress is True
    assert window._shutdown_fence_active is True
    assert window._training_close_ready is True
    assert window._shutdown_release_timer.isActive() is False
    central_widget = window.centralWidget()
    assert central_widget is not None
    assert central_widget.isEnabled() is False
    assert dock.isEnabled() is False


def test_close_does_not_wait_for_application_command_lock(
    main_window, qtbot, close_retries
):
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
        assert len(close_retries) == 1

    finally:
        release_lock.set()
        lock_holder.join(timeout=1.0)
        assert not lock_holder.is_alive()


def test_close_fences_headless_training_before_async_stop_dispatch(
    main_window, pending_stop
):
    window = main_window
    study = window.study
    service = get_application_service(study)

    event = QCloseEvent()
    window.closeEvent(event)
    assert len(pending_stop) == 1

    blocked = service.execute(TrainCommand(confirmed=True))

    assert event.isAccepted() is False
    assert window._shutdown_fence_active is True
    assert service.shutdown_lifecycle.is_shutdown_fenced is True
    assert blocked.failed is True
    assert "closing" in blocked.message

    [(complete, _)] = pending_stop
    complete(service.execute(StopTrainingCommand(wait_timeout=0.0)))
    assert window._training_close_ready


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
    main_window.agent_manager.ready = False
    event = QCloseEvent()

    with (
        patch.object(main_window, "_stop_training_for_close", return_value=True),
    ):
        main_window.closeEvent(event)

    assert event.isAccepted() is False
    assert main_window._close_retry_timer.isActive()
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
    loaded_classes = []

    def load(_module, name):
        loaded_classes.append(name)
        return lambda **kwargs: QWidget(kwargs["parent"])

    with patch.object(desktop, "_load_panel_class", load):
        window = make_lazy_window()
        assert not loaded_classes
        window.switch_page(0)
        ready_panels: list[QWidget] = []
        window.switch_page(2, on_ready=ready_panels.append)
        qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=1_000)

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
    assert window.stack.currentIndex() == 0
    placeholder = window.stack.currentWidget()
    window._schedule_initial_panel_load()
    assert window.stack.currentWidget() is not placeholder
    assert window.stack.currentWidget() is window.dataset_panel
    assert window.stack.currentIndex() == 0
    assert window.nav_btns[0].isChecked()


def test_startup_prewarm_keeps_the_dataset_panel_created_before_first_show(
    make_main_window,
):
    """Startup and the background prewarm result must share one Dataset widget."""
    from XBrainLab.ui.panels.dataset.panel import DatasetPanel

    with patch.object(
        desktop, "_load_panel_class", wraps=desktop._load_panel_class
    ) as load:
        window = make_main_window()
        dataset = window.stack.currentWidget()
        assert isinstance(dataset, DatasetPanel)
        assert dataset is window.dataset_panel
        assert window.stack.currentIndex() == 0
        assert window.nav_btns[0].isChecked()
        window._on_startup_prewarm_result({"loaded": [], "failed": []})
    assert [call.args[1] for call in load.call_args_list] == ["DatasetPanel"]
    assert window.stack.currentWidget() is dataset
    assert window._loaded_panel_indices == {0}


@pytest.mark.parametrize("panel", [False, True], ids=["startup", "panel"])
def test_worker_start_failure_releases_slot_for_retry(main_window, panel):
    window = main_window

    def submit():
        if panel:
            window._request_panel_prepare(1)
            return window._panel_preparation
        window._start_startup_prewarm()
        return window._startup_prewarm_worker

    pool = desktop._require_global_thread_pool()
    with patch.object(
        pool, "start", side_effect=[RuntimeError("worker rejected"), None]
    ) as start:
        assert submit() is None
        assert start.call_count == 1
        if panel:
            assert "Could not open Preprocess" in window.statusBar().currentMessage()
        retry = submit()
        assert retry is not None
        [failed, started] = [call.args[0] for call in start.call_args_list]
        assert failed is not started
        if panel:
            assert retry.index == 1 and started is retry.worker
            retry.handle_finished()
        else:
            assert started is retry


def test_startup_prewarm_does_not_start_during_shutdown(main_window):
    main_window._closing_in_progress = True
    with forbid_calls(desktop, "Worker", "_require_global_thread_pool"):
        main_window._start_startup_prewarm()
    assert main_window._startup_prewarm_worker is None


@pytest.mark.parametrize("failure_kind", ["constructor", "type", "compact"])
def test_prepared_panel_materialization_failure_rolls_back_and_can_retry(
    lazy_window,
    qtbot,
    failure_kind,
    queued_imports,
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

    bad_prepared_class = _wrong_type if failure_kind == "type" else _ConstructorFailure
    window._show_page(1)

    window._on_panel_prepare_result(1, bad_prepared_class)
    qtbot.waitUntil(
        lambda: not window._mount_timer.isActive(),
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

    if failure_kind == "compact":
        combo = window.compact_nav_combo
        combo.show()
        assert combo.currentIndex() == 1
        combo.showPopup()
        qtbot.keyClick(combo.view(), Qt.Key.Key_Return)
    else:
        assert not window.switch_page(1)
    retry_delivery = window._panel_preparation
    assert retry_delivery is not None and retry_delivery.index == 1
    assert queued_imports == [retry_delivery.worker]
    queued_imports[0].run()
    qtbot.waitUntil(lambda: 1 in window._loaded_panel_indices, timeout=1_000)
    from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel

    assert isinstance(window.stack.widget(1), PreprocessPanel)
    assert window.stack.widget(1) is window.preprocess_panel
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
    ("entry", "panel_index", "panel_name", "attribute"),
    [
        ("button", 1, "PreprocessPanel", "preprocess_panel"),
        ("button", 2, "TrainingPanel", "training_panel"),
        ("switch_page", 2, "TrainingPanel", "training_panel"),
        ("switch_page", 3, "EvaluationPanel", "evaluation_panel"),
        ("switch_page", 4, "VisualizationPanel", "visualization_panel"),
    ],
)
def test_navigation_refreshes_first_open_on_gui_thread_without_blocking(
    main_window, qtbot, entry, panel_index, panel_name, attribute
):
    """A slow import must yield to the GUI before the mounted panel is refreshed."""
    construction_threads: list[QThread] = []
    load_calls = []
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
        load_calls.append((class_name, QThread.currentThread()))
        if panel_index <= 2:
            time.sleep(0.18)
        return PreparedPanel

    def record_ready(panel):
        ready_panels.append((panel, window.stack.currentWidget(), panel.text()))

    with (
        patch.object(desktop, "_load_panel_class", slow_panel_load),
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
    assert [name for name, _ in load_calls] == [panel_name]
    if panel_index >= 2:
        assert load_calls[0][1] == application.thread()
    panel = window.stack.currentWidget()
    assert isinstance(panel, PreparedPanel)
    assert panel.text() == "Refreshed"
    if entry == "switch_page":
        assert panel is getattr(window, attribute)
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

    with patch.object(desktop, "_load_panel_class", load):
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

    loaded = []

    def load_manager():
        loaded.append(len(instances))
        return RetryManager

    with patch.object(desktop, "_load_agent_manager_class", load_manager):
        window = make_lazy_window()
        assert window.agent_manager is None
        assert not loaded
        if visualization_first:
            window._materialize_panel(4, panel_class=Visualization)
        window.show()

        window.ai_btn.click()

        assert loaded == [0]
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
    lazy_window, failure, monkeypatch, close_retries
):
    from XBrainLab.ui.components.agent_manager import AgentManager

    window = lazy_window
    monkeypatch.setattr("XBrainLab.ui.main_window.ASSISTANT_SHUTDOWN_MAX_ATTEMPTS", 1)
    manager = AgentManager(window, window.study)
    manager.init_ui()
    dock = manager.chat_dock
    attempts = []

    def load():
        attempts.append(window.agent_manager)
        return lambda *_args, **_kwargs: manager

    with (
        patch.object(desktop, "_load_agent_manager_class", load),
        patch.object(manager, "init_ui", side_effect=RuntimeError("partial setup")),
        patch.object(manager, "close", side_effect=[failure, False, False]),
    ):
        window.init_agent()
        window.toggle_ai_dock()
        assert attempts == [None]
        assert window.agent_manager is None
        assert window.dockWidgetArea(dock) == Qt.DockWidgetArea.NoDockWidgetArea
        window._force_shutdown_requested = True
        assert not window.close()
        assert window._shutdown_only_mode
        assert window._assistant_shutdown_attempts == 1
        assert close_retries == [None]
        manager.model_download_lifecycle.terminal.emit(False, "Cancelled")
        assert close_retries == [None, 0]
        manager.assistant_runtime.cleanup_finished.emit(True, "")
        assert close_retries == [None, 0, 0]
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
    lazy_window, qtbot, requested, queued_imports
):
    window = lazy_window
    state = ApplicationStateSnapshot.empty()
    state = replace(state, raw=replace(state.raw, loaded=True, count=1))
    publication = ApplicationViewPublication(1, state, build_capability_policy(state))
    failures = []
    start = queued_imports
    with patch.object(PythonThreadWorker, "start", autospec=True) as dependency:
        window._render_application_view_publication(publication)
        window._render_application_view_publication(publication)
        qtbot.waitUntil(lambda: bool(start) and dependency.called)
        assert window.stack.currentIndex() == 0
        assert not window._loaded_panel_indices
        status = window.statusBar().currentMessage()
        if requested:
            window.switch_page(1, on_failed=failures.append)
        [panel_worker] = start
        [dependency_start] = dependency.call_args_list
        for worker in (panel_worker, dependency_start.args[0]):
            worker.signals.error.emit((ImportError, ImportError("unavailable")))
            worker.signals.finished.emit()
        assert window.background_work_snapshot()["idle"]
        if requested:
            assert [failure.panel_index for failure in failures] == [1]
        else:
            assert window.statusBar().currentMessage() == status
        window.switch_page(1)
        assert len(start) == 2
        retry = start[-1]
        retry.run()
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
        patch.object(desktop, "_load_panel_class", lambda *_: lambda **kw: QWidget()),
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
