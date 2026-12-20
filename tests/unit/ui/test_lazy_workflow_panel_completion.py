"""Completion and lifecycle guards for lazy workflow-panel first open."""

from __future__ import annotations

import threading
from collections import defaultdict
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QCoreApplication, QThread
from PyQt6.QtWidgets import QStatusBar, QWidget

from tests.import_probe import run_import_probe
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolutionStatus,
)
from XBrainLab.ui.components.workflow_ui_handoff_host import WorkflowUiHandoffHost
from XBrainLab.ui.interaction_outcome import InteractionOutcome
from XBrainLab.ui.main_window import MainWindow
from XBrainLab.ui.panel_navigation import PanelPreparationFailure


def _current_thread() -> QThread:
    thread = QThread.currentThread()
    assert thread is not None
    return thread


@pytest.mark.parametrize("index", [1, 2], ids=["background", "gui"])
def test_panel_failure_callback_can_retry_immediately(lazy_window, qtbot, index):
    ready = []

    def retry(_failure):
        lazy_window.switch_page(index, on_ready=ready.append)

    with patch(
        "XBrainLab.ui.main_window._load_panel_class",
        side_effect=[ImportError("first"), lambda **_: QWidget()],
    ) as load:
        lazy_window.switch_page(index, on_failed=retry)
        qtbot.waitUntil(lambda: len(ready) == 1, timeout=10000)
    assert load.call_count == 2
    assert ready == [lazy_window.stack.currentWidget()]


def test_construction_failure_cannot_lose_retry_before_worker_finishes(
    lazy_window, qtbot
):
    ready = []

    def fail(**_):
        raise ValueError("bad panel")

    with patch("XBrainLab.ui.main_window._require_global_thread_pool") as pool:
        start = pool.return_value.start
        lazy_window.switch_page(
            1, on_failed=lambda _: lazy_window.switch_page(1, on_ready=ready.append)
        )
        signals = start.call_args.args[0].signals
        signals.result.emit(fail)
        QCoreApplication.processEvents()
        signals.finished.emit()
        qtbot.waitUntil(lambda: start.call_count == 2, timeout=1000)
        retry = start.call_args.args[0].signals
        retry.result.emit(lambda **_: QWidget())
        retry.finished.emit()
        qtbot.waitUntil(lambda: bool(ready), timeout=1000)
    assert ready == [lazy_window.stack.currentWidget()]


def test_prepare_failure_settles_callbacks_before_manual_retry(
    lazy_window: MainWindow,
    qtbot,
) -> None:
    ready_panels: list[QWidget] = []
    failures: list[PanelPreparationFailure] = []

    class RetryPanel(QWidget):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()

    with patch.object(lazy_window, "_request_panel_prepare"):
        assert (
            lazy_window.switch_page(
                1,
                on_ready=ready_panels.append,
                on_failed=failures.append,
            )
            is False
        )
        lazy_window._on_panel_prepare_error(
            1,
            (RuntimeError, RuntimeError("injected prepare failure"), ""),
        )
        qtbot.waitUntil(lambda: len(failures) == 1, timeout=1_000)

        assert ready_panels == []
        preprocess_panel = cast(Any, lazy_window).preprocess_panel
        assert "Select it again to retry" in preprocess_panel.detail.text()

        assert lazy_window.switch_page(1) is False
        lazy_window._on_panel_prepare_result(1, RetryPanel)
        qtbot.waitUntil(
            lambda: 1 in lazy_window._loaded_panel_indices,
            timeout=1_000,
        )

    assert ready_panels == []
    assert failures[0].panel_index == 1
    assert failures[0].panel_name == "Preprocess"


def test_failed_handoff_cannot_open_dialog_after_manual_panel_retry(
    lazy_window: MainWindow,
    qtbot,
) -> None:
    class RetryPanel(QWidget):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            self.sidebar = SimpleNamespace(
                open_epoching=MagicMock(
                    return_value=InteractionOutcome.completed(
                        "Epoch settings were applied."
                    )
                )
            )

    host = WorkflowUiHandoffHost(lazy_window)
    request = WorkflowUiHandoffRequest.for_decision("create_epoch")
    terminal: list[Any] = []

    with patch.object(lazy_window, "_request_panel_prepare"):
        initial = host.open(request, on_terminal=terminal.append)
        lazy_window._on_panel_prepare_error(
            1,
            (RuntimeError, RuntimeError("injected prepare failure"), ""),
        )

        assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
        assert len(terminal) == 1
        assert terminal[0].status is WorkflowUiHandoffResolutionStatus.FAILED
        assert terminal[0].matches(request)
        assert host.active_request is None

        assert lazy_window.switch_page(1) is False
        lazy_window._on_panel_prepare_result(1, RetryPanel)
        qtbot.waitUntil(
            lambda: 1 in lazy_window._loaded_panel_indices,
            timeout=1_000,
        )

    retry_panel = cast(Any, lazy_window).preprocess_panel
    retry_panel.sidebar.open_epoching.assert_not_called()


def test_rapid_switch_does_not_activate_or_construct_stale_panel(
    lazy_window: MainWindow,
    qtbot,
) -> None:
    application = QCoreApplication.instance()
    assert application is not None
    construction_threads: list[tuple[int, QThread]] = []
    preprocess_ready: list[QWidget] = []
    training_ready: list[QWidget] = []

    class PreprocessPanel(QWidget):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            construction_threads.append((1, _current_thread()))

    class TrainingPanel(QWidget):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            construction_threads.append((2, _current_thread()))

    with patch.object(lazy_window, "_request_panel_prepare"):
        assert lazy_window.switch_page(1, on_ready=preprocess_ready.append) is False
        assert lazy_window.switch_page(2, on_ready=training_ready.append) is False

        lazy_window._on_panel_prepare_result(1, PreprocessPanel)
        qtbot.wait(0)
        assert 1 not in lazy_window._loaded_panel_indices
        assert preprocess_ready == []
        assert lazy_window.stack.currentIndex() == 2

        lazy_window._on_panel_prepare_result(2, TrainingPanel)
        qtbot.waitUntil(lambda: len(training_ready) == 1, timeout=1_000)
        assert lazy_window.stack.currentIndex() == 2
        assert preprocess_ready == []

        assert lazy_window.switch_page(1) is False
        lazy_window._schedule_panel_materialization(1)
        qtbot.waitUntil(lambda: len(preprocess_ready) == 1, timeout=1_000)

    assert construction_threads == [
        (2, application.thread()),
        (1, application.thread()),
    ]
    assert training_ready == [cast(Any, lazy_window).training_panel]
    assert preprocess_ready == [cast(Any, lazy_window).preprocess_panel]


def test_rapid_first_open_serializes_panel_prepare_workers(
    lazy_window: MainWindow,
    qtbot,
) -> None:
    class RecordingPool:
        def __init__(self) -> None:
            self.workers = []

        def start(self, worker) -> None:
            self.workers.append(worker)

    pool = RecordingPool()
    with patch(
        "XBrainLab.ui.main_window.QThreadPool.globalInstance",
        return_value=pool,
    ):
        assert lazy_window.switch_page(1) is False
        assert lazy_window.switch_page(0) is False

        assert len(pool.workers) == 1
        assert lazy_window.background_work_snapshot()["remaining_workers"] == 1
        first_delivery = lazy_window._panel_preparation
        assert first_delivery is not None and first_delivery.index == 1
        assert first_delivery.worker is pool.workers[0]
        assert lazy_window._panel_prepare_queue == [0]

        first_delivery.handle_finished()
        qtbot.waitUntil(lambda: len(pool.workers) == 2, timeout=1_000)

    current = lazy_window._panel_preparation
    assert current is not None and current.index == 0
    assert current.worker is pool.workers[1]
    assert lazy_window._panel_prepare_queue == []
    first_delivery.handle_result(object())
    first_delivery.handle_finished()
    assert 1 not in lazy_window._prepared_panel_classes
    assert lazy_window._panel_preparation is current
    current.handle_finished()


@pytest.mark.parametrize(
    ("panel_index", "panel_attr"),
    (
        (2, "training_panel"),
        (3, "evaluation_panel"),
        (4, "visualization_panel"),
    ),
)
def test_matplotlib_panel_prepare_and_construction_stay_on_gui_thread(
    lazy_window: MainWindow,
    qtbot,
    panel_index: int,
    panel_attr: str,
) -> None:
    application = QCoreApplication.instance()
    assert application is not None
    load_threads: list[QThread] = []
    construction_threads: list[QThread] = []
    ready_panels: list[QWidget] = []

    class MatplotlibPanel(QWidget):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            construction_threads.append(_current_thread())

    def _load_panel(_module: str, _class_name: str):
        load_threads.append(_current_thread())
        return MatplotlibPanel

    with patch(
        "XBrainLab.ui.main_window._load_panel_class",
        side_effect=_load_panel,
    ):
        assert (
            lazy_window.switch_page(panel_index, on_ready=ready_panels.append) is False
        )
        qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=10_000)

    assert load_threads == [application.thread()]
    assert construction_threads == [application.thread()]
    assert ready_panels == [getattr(lazy_window, panel_attr)]


class _DeferredMainWindow:
    def __init__(self) -> None:
        self.callbacks: dict[int, list[Any]] = defaultdict(list)
        self.navigation_calls: list[int] = []
        self.status_bar = QStatusBar()
        self.opened: list[str] = []

        def open_settings(name):
            self.opened.append(name)
            return InteractionOutcome.completed(f"{name} settings opened.")

        self.preprocess_panel = SimpleNamespace(
            sidebar=SimpleNamespace(open_epoching=lambda: open_settings("Epoch"))
        )
        self.training_panel = SimpleNamespace(
            sidebar=SimpleNamespace(split_data=lambda: open_settings("Dataset"))
        )

    def switch_page(self, index: int, *, on_ready=None, on_failed=None) -> bool:
        self.navigation_calls.append(index)
        if on_ready is not None:
            self.callbacks[index].append(on_ready)
        return False

    def statusBar(self):
        return self.status_bar


def test_handoff_first_open_completes_surface_through_public_ready_callback(
    qapp,
) -> None:
    window = _DeferredMainWindow()
    host = WorkflowUiHandoffHost(window)

    outcome = host.open(
        WorkflowUiHandoffRequest.for_decision(
            "create_epoch",
            decision_fields=("epoch_window",),
        )
    )

    assert outcome.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
    assert host.active_request is not None
    assert not window.opened
    assert window.navigation_calls == [1]
    assert len(window.callbacks[1]) == 1
    messages = []
    window.statusBar().messageChanged.connect(messages.append)

    window.callbacks[1][0](window.preprocess_panel)
    window.callbacks[1][0](window.preprocess_panel)

    assert window.opened == ["Epoch"]
    assert "Opened Preprocess panel." in messages
    assert window.statusBar().currentMessage() == "Epoch settings opened."
    assert host.active_request is None


def test_abandon_and_new_handoff_invalidate_stale_first_open_callback(qapp) -> None:
    window = _DeferredMainWindow()
    host = WorkflowUiHandoffHost(window)

    host.open(WorkflowUiHandoffRequest.for_decision("create_epoch"))
    stale_callback = window.callbacks[1][0]
    host.abandon_active()
    host.open(WorkflowUiHandoffRequest.for_decision("configure_dataset_split"))
    current_callback = window.callbacks[2][0]

    assert window.navigation_calls == [1, 2]
    pending = window.statusBar().currentMessage()
    stale_callback(window.preprocess_panel)
    stale_callback(window.preprocess_panel)
    assert not window.opened

    host.abandon_active()
    current_callback(window.training_panel)
    assert not window.opened
    assert window.statusBar().currentMessage() == pending


def test_cold_training_import_keeps_navigation_live_until_model_selection_is_ready():
    """Pause a real first import and exercise navigation before releasing it."""
    run_import_probe(
        """
        import sys
        import threading
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtTest import QTest
        from scripts.validation.ui_navigation import open_workflow_panel
        from XBrainLab.backend.study import Study
        from XBrainLab.ui.main_window import MainWindow

        app = QApplication([])
        window = MainWindow(Study())
        window.show()
        # Reuse of the previous PyQt worker crashed torch autograd on Linux.
        open_workflow_panel(window, 1, timeout_ms=15000)
        started = threading.Event()
        loader_threads = []
        release = threading.Event()

        class PauseTorch:
            def find_spec(self, name, *args):
                if name == "torch":
                    loader_threads.append(threading.current_thread())
                    started.set()
                    if threading.current_thread() is not threading.main_thread():
                        release.wait(15)

        assert "torch" not in sys.modules
        sys.meta_path.insert(0, PauseTorch())
        ready = []
        try:
            window.switch_page(2, on_ready=ready.append)
            for _ in range(500):
                QTest.qWait(10)
                if started.is_set():
                    break
            assert started.is_set() and not ready
            assert threading.main_thread() not in loader_threads
            assert not window.background_work_snapshot()["idle"]
            assert window.switch_page(0)
            assert window.stack.currentWidget() is window.dataset_panel
        finally:
            release.set()
        window.switch_page(2)
        for _ in range(1500):
            QTest.qWait(10)
            if ready:
                break
        assert ready == [window.training_panel]
        assert window.training_panel.sidebar.btn_model.isEnabled()
        window.close()
        app.processEvents()
        """,
    )


def test_visualization_panel_does_not_import_native_3d_renderer():
    run_import_probe(
        """
        import sys
        import XBrainLab.ui.panels.visualization.panel
        assert_light(sys.modules, ("pyvistaqt", "pyvista", "vtkmodules"))
        """,
    )


def test_cancelled_close_retries_failed_dependency_off_gui(lazy_window, qtbot):
    """A failure during the close fence cannot fall through to a GUI import."""
    imports = []
    ready = []
    release = threading.Event()

    def load(module):
        assert module == "torch"
        imports.append(threading.current_thread())
        if len(imports) == 1:
            release.wait(5)
            raise ImportError("injected cold dependency failure")
        return SimpleNamespace(__name__=module)

    with (
        patch("XBrainLab.ui.main_window.import_module", side_effect=load),
        patch(
            "XBrainLab.ui.main_window._load_panel_class",
            return_value=lambda **_: QWidget(),
        ),
    ):
        try:
            lazy_window.switch_page(2, on_ready=ready.append)
            qtbot.waitUntil(lambda: bool(imports), timeout=1500)
            lazy_window._begin_close_attempt()
        finally:
            release.set()
        qtbot.waitUntil(lambda: lazy_window.background_work_snapshot()["idle"])
        assert not ready
        lazy_window._restore_close_interaction()
        qtbot.waitUntil(lambda: bool(ready))
    assert len(imports) == 2
    assert all(thread is not threading.main_thread() for thread in imports)
    assert ready == [lazy_window.training_panel]
