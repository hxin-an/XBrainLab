"""Source and native lifecycle guards for the controller integration suite."""

from __future__ import annotations

import ast
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from tests.qt_lifecycle import close_controller_and_wait
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent import controller as controller_module
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.turn import (
    AssistantGenerationRequest,
    AssistantGenerationStopAcknowledgement,
    AssistantTurnCorrelation,
    AssistantTurnDeliveryPhase,
    AssistantTurnRequest,
    AssistantTurnTerminal,
)
from XBrainLab.llm.agent.worker import AgentWorker
from XBrainLab.llm.core.config import LLMConfig

from .controller_support import DeferredRagLifecycle, observe_shutdown

CONTROLLER_SOURCE = Path(__file__).parents[4] / "XBrainLab/llm/agent/controller.py"
WORKER_SOURCE = Path(__file__).parents[4] / "XBrainLab/llm/agent/worker.py"


class _WorkerThreadBlocker(QObject):
    block_requested = pyqtSignal()

    def __init__(self, thread, *, block_at_exit=False) -> None:
        super().__init__()
        self.entered = Event()
        self.release = Event()
        # The finished signal runs in the exiting thread. Keep the slot there so
        # only that thread waits, even while the GUI is observing the terminal.
        self.moveToThread(thread)
        if block_at_exit:
            thread.finished.connect(self._block)
        else:
            self.block_requested.connect(self._block)
        thread.finished.connect(self.deleteLater)

    @pyqtSlot()
    def _block(self) -> None:
        self.entered.set()
        self.release.wait(timeout=2)


def _wait_for_exit(qtbot, thread):
    qtbot.waitUntil(
        lambda: sip.isdeleted(thread) or not thread.isRunning(), timeout=2000
    )


def test_assistant_shutdown_source_forbids_nested_loops_and_blocking_waits() -> None:
    """Allow only immediate probes and the bounded generation-exit grace."""
    forbidden: list[tuple[str, int]] = []

    for source in (CONTROLLER_SOURCE, WORKER_SOURCE):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        generation_exit_waits: set[int] = set()
        if source == WORKER_SOURCE:
            grace = next(
                node.value.value
                for node in tree.body
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name)
                    and target.id == "GENERATION_THREAD_EXIT_WAIT_MS"
                    for target in node.targets
                )
                and isinstance(node.value, ast.Constant)
            )
            assert grace == 250
            cleanup = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef)
                and node.name == "_cleanup_generation_thread"
            )
            generation_exit_waits = {
                node.lineno
                for node in ast.walk(cleanup)
                if isinstance(node, ast.Call)
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "GENERATION_THREAD_EXIT_WAIT_MS"
                and not node.keywords
            }
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "QEventLoop":
                forbidden.append((f"{source.name}:QEventLoop", node.lineno))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "wait"
                and node.lineno not in generation_exit_waits
                and not (
                    len(node.args) == 1
                    and isinstance(node.args[0], ast.Constant)
                    and type(node.args[0].value) is int
                    and node.args[0].value == 0
                    and not node.keywords
                )
            ):
                forbidden.append((f"{source.name}:wait", node.lineno))

    assert forbidden == []


def test_real_controller_close_completes_from_worker_and_thread_signals(qtbot) -> None:
    """The first close returns immediately; Qt terminals complete ownership."""

    rag_lifecycle = DeferredRagLifecycle([True])
    controller = LLMController(Study(), rag_lifecycle=rag_lifecycle)
    worker = controller.worker
    thread = controller.worker_thread
    terminals = observe_shutdown(controller)

    started = monotonic()
    assert controller.close() is False
    assert monotonic() - started < 0.1

    qtbot.waitUntil(lambda: bool(terminals), timeout=2_000)
    _wait_for_exit(qtbot, thread)
    assert terminals == [(True, "")]
    assert controller.worker is None
    assert controller.close() is True
    assert rag_lifecycle.close_calls == 1
    assert rag_lifecycle.retriever.close_calls == 0
    if worker is not None:
        qtbot.waitUntil(lambda: sip.isdeleted(worker), timeout=2_000)


@pytest.mark.parametrize(
    "first_close_outcome",
    [False, RuntimeError("injected RAG close failure")],
    ids=["reports-pending", "contains-exception"],
)
def test_real_qt_close_retries_failed_rag_cleanup(
    qtbot,
    first_close_outcome: bool | BaseException,
) -> None:
    """RAG failure stays retryable while real QObject/QThread cleanup completes."""

    rag_lifecycle = DeferredRagLifecycle([first_close_outcome, True])
    controller = LLMController(Study(), rag_lifecycle=rag_lifecycle)
    worker = controller.worker
    thread = controller.worker_thread
    terminals = observe_shutdown(controller)

    try:
        assert isinstance(worker, AgentWorker)
        assert worker.thread() is thread
        assert thread.isRunning()
        assert controller.close() is False
        qtbot.waitUntil(lambda: bool(terminals), timeout=2_000)

        assert terminals == [
            (
                False,
                "Assistant retrieval cleanup did not finish; cleanup is still pending.",
            )
        ]
        assert controller.worker is None
        assert controller.close() is True
        assert terminals[-1] == (True, "")
        assert rag_lifecycle.close_calls == 2
    finally:
        rag_lifecycle.permit_final_cleanup()
        if not controller.close():
            qtbot.waitUntil(lambda: controller.worker is None, timeout=2_000)
            assert controller.close() is True

    _wait_for_exit(qtbot, thread)


@pytest.fixture
def deferred_controller(qtbot):
    """Always settle the live worker, including when a turn assertion fails."""
    rag_lifecycle = DeferredRagLifecycle([True])
    controller = LLMController(Study(), rag_lifecycle=rag_lifecycle)
    worker = controller.worker
    thread = controller.worker_thread
    try:
        assert isinstance(worker, AgentWorker)
        assert worker.thread() is thread
        yield controller, worker, rag_lifecycle
    finally:
        rag_lifecycle.permit_final_cleanup()
        close_controller_and_wait(controller, qtbot)
    assert worker is not None
    qtbot.waitUntil(lambda: sip.isdeleted(worker), timeout=2_000)
    _wait_for_exit(qtbot, thread)


def _request_alpha_explanation(controller):
    accepted = controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
            text="Explain alpha rhythms.",
        )
    )
    assert accepted.phase is AssistantTurnDeliveryPhase.ACCEPTED


def test_real_qt_shutdown_fences_late_rag_stop_and_new_typed_turn(
    qtbot, deferred_controller
) -> None:
    """Shutdown cancels one deferred RAG turn before any later delivery can run."""

    controller, _, rag_lifecycle = deferred_controller
    turn_terminals: list[AssistantTurnTerminal] = []
    generation_requests: list[object] = []
    shutdown_terminals = observe_shutdown(controller)
    controller.turn_finished.connect(turn_terminals.append)
    controller.sig_generate.connect(generation_requests.append)

    _request_alpha_explanation(controller)
    assert rag_lifecycle.pending_result_count == 1

    assert controller.close() is False
    rejected = controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=2, turn_id=2),
            text="This command must be rejected during cleanup.",
        )
    )
    assert rejected.phase is AssistantTurnDeliveryPhase.REJECTED
    assert rejected.message == "Assistant controller is closing."

    rag_lifecycle.complete(features="late context")
    controller.stop_generation()
    qtbot.waitUntil(lambda: bool(shutdown_terminals), timeout=2_000)

    assert shutdown_terminals == [(True, "")]
    assert rag_lifecycle.cancelled_turn_ids == [1]
    assert generation_requests == []
    assert [terminal.outcome for terminal in turn_terminals] == [
        "shutdown_cancelled",
        "rejected_closing",
    ]


def test_real_qt_shutdown_supersedes_a_pending_worker_stop_ack(
    qtbot, deferred_controller
) -> None:
    """A real worker's delayed cancellation acknowledgement cannot reopen shutdown."""

    controller, worker, rag_lifecycle = deferred_controller
    pending_stop_acks: list[AssistantGenerationStopAcknowledgement] = []
    terminals: list[AssistantTurnTerminal] = []
    ack_capture_connected = False
    controller_stop_slot_disconnected = False
    controller.turn_finished.connect(terminals.append)

    try:
        controller._sig_dispatch_generation.disconnect()
        _request_alpha_explanation(controller)
        rag_lifecycle.complete(features="late context")
        generation_id = controller._turn_orchestrator.active_generation_id
        assert generation_id is not None

        worker.generation_stop_finished.disconnect(
            controller._on_generation_stop_finished
        )
        controller_stop_slot_disconnected = True
        worker.generation_stop_finished.connect(pending_stop_acks.append)
        ack_capture_connected = True
        controller.stop_generation()
        qtbot.waitUntil(lambda: bool(pending_stop_acks), timeout=2_000)
        assert controller.is_processing is True
        assert pending_stop_acks == [
            AssistantGenerationStopAcknowledgement(
                generation_id=generation_id,
                stopped=True,
            )
        ]

        assert controller.close() is False
        controller._on_generation_stop_finished(pending_stop_acks[0])
        assert [terminal.outcome for terminal in terminals] == ["shutdown_cancelled"]
        assert controller.is_processing is False
    finally:
        if ack_capture_connected:
            worker.generation_stop_finished.disconnect(pending_stop_acks.append)
        if controller_stop_slot_disconnected:
            worker.generation_stop_finished.connect(
                controller._on_generation_stop_finished
            )


def test_controller_terminal_waits_for_native_cleanup_after_finished(qtbot) -> None:
    """A finished signal must not release ownership before deferred deletion."""

    controller = LLMController(Study())
    worker = controller.worker
    thread = controller.worker_thread
    blocker = _WorkerThreadBlocker(thread, block_at_exit=True)
    terminals = observe_shutdown(controller)

    try:
        assert controller.close() is False
        qtbot.waitUntil(blocker.entered.is_set, timeout=1_000)
        qtbot.wait(25)
        assert not blocker.release.is_set()
        assert terminals == []
        assert controller.shutdown_in_progress
        assert controller.worker is worker
        assert controller.close() is False
    finally:
        blocker.release.set()
        assert thread.wait(2_000)
        qtbot.waitUntil(lambda: terminals == [(True, "")], timeout=2_000)

    assert controller.worker is None
    assert worker is not None and sip.isdeleted(worker)
    assert controller.close() is True


def test_shutdown_timeout_stays_pending_until_the_native_thread_exits(
    qtbot,
    monkeypatch,
) -> None:
    """Timeout reports pending cleanup and only succeeds after native exit."""

    monkeypatch.setattr(controller_module, "WORKER_SHUTDOWN_TIMEOUT_MS", 25)
    controller = controller_module.LLMController(Study())
    worker = controller.worker
    assert worker is not None
    thread = controller.worker_thread
    blocker = _WorkerThreadBlocker(thread)

    late_statuses: list[str] = []
    late_runtime_snapshots: list[Any] = []
    terminals = observe_shutdown(controller)
    controller.status_update.connect(late_statuses.append)
    controller.runtime_state_changed.connect(late_runtime_snapshots.append)

    try:
        blocker.block_requested.emit()
        assert blocker.entered.wait(timeout=1)
        assert controller.close() is False
        qtbot.waitUntil(lambda: bool(terminals), timeout=2_000)

        assert terminals[0][0] is False
        assert "still pending" in terminals[0][1]
        assert controller.worker is worker
        assert controller.close() is False
        assert thread.isRunning() is True

        worker.log.emit("late worker status")
        worker.runtime_snapshot_changed.emit(controller.runtime_snapshot())
        qtbot.wait(25)

        assert late_statuses == []
        assert late_runtime_snapshots == []
        assert terminals == [terminals[0]]
    finally:
        blocker.release.set()
        if not controller.shutdown_in_progress:
            controller.close()
        _wait_for_exit(qtbot, thread)

    qtbot.waitUntil(lambda: len(terminals) == 2, timeout=2_000)
    assert terminals[1] == (True, "")
    assert controller.worker is None
    assert controller.close() is True


def _blocked_generation(timeout):
    started = Event()
    release = Event()

    class _BlockingEngine:
        def __init__(self) -> None:
            self.config = LLMConfig()
            self.config.timeout = 60
            self.close_calls = 0
            self.active_backend = self
            self.restart_required = False

        def generate_stream(self, _messages, *, profile):
            del profile
            started.set()
            release.wait(timeout=timeout)
            yield "done"

        def cancel_generation(self, *, wait_timeout: float) -> bool:
            del wait_timeout
            return False

        def close(self, *, wait_timeout: float = 0.0) -> bool:
            del wait_timeout
            self.close_calls += 1
            self.active_backend = None
            return True

    return started, release, _BlockingEngine()


def test_real_qobject_worker_shutdown_waits_only_for_finished_signal(
    qtbot,
    monkeypatch,
) -> None:
    """A live native generation makes shutdown pending without blocking its owner."""

    started, release, engine = _blocked_generation(2)
    worker = AgentWorker()
    worker.engine = engine  # type: ignore[assignment]
    terminals: list[bool] = []
    worker.shutdown_finished.connect(terminals.append)
    request = AssistantGenerationRequest.from_messages(
        [{"role": "user", "content": "run"}],
    ).correlated(1)
    monkeypatch.setattr(LLMConfig, "load_from_file", lambda: None)

    try:
        worker.generate_from_messages(request)
        qtbot.waitUntil(started.is_set, timeout=1_000)
        generation_thread = worker.generation_thread
        assert generation_thread is not None

        before = monotonic()
        assert worker.shutdown(wait_ms=1_500) is False
        elapsed = monotonic() - before

        assert elapsed < 0.1
        assert terminals == [False]
        assert generation_thread.isRunning() is True
        assert engine.close_calls == 0

        release.set()
        qtbot.waitUntil(lambda: worker.generation_thread is None, timeout=2_000)
        assert worker.shutdown() is True
        assert terminals == [False, True]
        assert engine.close_calls == 1
    finally:
        release.set()
        generation_thread = worker.generation_thread
        if generation_thread is not None:
            _wait_for_exit(qtbot, generation_thread)
        if worker.timeout_timer is not None:
            worker.timeout_timer.stop()


def test_controller_timeout_does_not_finalize_with_live_generation(
    qtbot,
    monkeypatch,
) -> None:
    """A timeout stays pending until the worker's generation thread is terminal."""

    started, release, engine = _blocked_generation(3)
    monkeypatch.setattr(controller_module, "WORKER_SHUTDOWN_TIMEOUT_MS", 25)
    monkeypatch.setattr(
        controller_module,
        "WORKER_SHUTDOWN_RETRY_INTERVAL_MS",
        10,
    )
    monkeypatch.setattr(LLMConfig, "load_from_file", lambda: None)
    controller = controller_module.LLMController(Study())
    worker = controller.worker
    assert worker is not None
    worker_thread = controller.worker_thread
    worker.engine = engine  # type: ignore[assignment]
    terminals = observe_shutdown(controller)
    request = AssistantGenerationRequest.from_messages(
        [{"role": "user", "content": "run"}],
    ).correlated(1)

    try:
        controller._sig_dispatch_generation.emit(request)
        qtbot.waitUntil(started.is_set, timeout=1_000)
        generation_thread = worker.generation_thread
        assert generation_thread is not None

        assert controller.close() is False
        qtbot.waitUntil(lambda: any(not ok for ok, _ in terminals), timeout=2_000)
        qtbot.wait(100)

        assert not any(ok for ok, _ in terminals)
        assert controller.worker is worker
        assert worker_thread.isRunning() is True
        assert generation_thread.isRunning() is True
        assert engine.close_calls == 0
    finally:
        release.set()

    qtbot.waitUntil(lambda: any(ok for ok, _ in terminals), timeout=2_000)
    _wait_for_exit(qtbot, worker_thread)
    assert terminals[-1] == (True, "")
    assert controller.worker is None
    assert engine.close_calls == 1
