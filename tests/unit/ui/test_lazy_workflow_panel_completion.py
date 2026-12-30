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
    lazy_window, qtbot, queued_imports
):
    ready = []

    def fail(**_):
        raise ValueError("bad panel")

    lazy_window.switch_page(
        1, on_failed=lambda _: lazy_window.switch_page(1, on_ready=ready.append)
    )
    [first] = queued_imports
    first.signals.result.emit(fail)
    QCoreApplication.processEvents()
    first.signals.finished.emit()
    qtbot.waitUntil(lambda: len(queued_imports) == 2, timeout=1000)
    queued_imports[1].run()
    qtbot.waitUntil(lambda: bool(ready), timeout=1000)
    assert ready == [lazy_window.stack.currentWidget()]


def test_prepare_failure_settles_callbacks_before_manual_retry(
    lazy_window, qtbot, queued_imports
):
    ready, failures = [], []
    assert not lazy_window.switch_page(
        1, on_ready=ready.append, on_failed=failures.append
    )
    [first] = queued_imports
    first.signals.error.emit((ImportError, ImportError("unavailable")))
    first.signals.finished.emit()
    assert not ready
    assert len(failures) == 1
    assert "Select it again to retry" in lazy_window.preprocess_panel.detail.text()

    assert not lazy_window.switch_page(1)
    queued_imports[1].run()
    qtbot.waitUntil(lambda: 1 in lazy_window._loaded_panel_indices, timeout=1_000)
    assert ready == []
    assert len(failures) == 1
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


@pytest.mark.parametrize("import_finished", [True, False])
def test_rapid_switch_does_not_activate_or_construct_stale_panel(
    lazy_window, qtbot, queued_imports, import_finished
):
    first, second = [], []
    constructed = []
    create_widget = lazy_window._create_panel_widget

    def observe(spec, panel_class):
        constructed.append((spec.attr, _current_thread()))
        return create_widget(spec, panel_class)

    with patch.object(lazy_window, "_create_panel_widget", observe):
        assert not lazy_window.switch_page(1, on_ready=first.append)
        [preprocess] = queued_imports
        if import_finished:
            preprocess.run()
        assert not lazy_window.switch_page(2, on_ready=second.append)
        if not import_finished:
            preprocess.run()
        qtbot.waitUntil(lambda: len(second) == 1, timeout=10_000)
        assert lazy_window.stack.currentIndex() == 2
        assert not first
        assert 1 not in lazy_window._loaded_panel_indices

        assert not lazy_window.switch_page(1)
        qtbot.waitUntil(lambda: len(first) == 1, timeout=1_000)

    assert constructed == [
        ("training_panel", lazy_window.thread()),
        ("preprocess_panel", lazy_window.thread()),
    ]
    assert second == [lazy_window.training_panel]
    assert first == [lazy_window.preprocess_panel]


def test_rapid_first_open_serializes_panel_prepare_workers(
    lazy_window, qtbot, queued_imports
):
    assert not lazy_window.switch_page(1)
    assert not lazy_window.switch_page(0)
    [first] = queued_imports
    assert lazy_window.background_work_snapshot()["remaining_workers"] == 1
    first_delivery = lazy_window._panel_preparation
    assert first_delivery is not None and first_delivery.index == 1
    assert first_delivery.worker is first
    assert lazy_window._panel_prepare_queue == [0]

    first.signals.finished.emit()
    qtbot.waitUntil(lambda: len(queued_imports) == 2, timeout=1_000)
    current = lazy_window._panel_preparation
    assert current is not None and current.index == 0
    assert current.worker is queued_imports[1]
    assert lazy_window._panel_prepare_queue == []
    first_delivery.handle_result(object())
    first_delivery.handle_finished()
    assert 1 not in lazy_window._prepared_panel_classes
    assert lazy_window._panel_preparation is current
    current.handle_finished()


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
