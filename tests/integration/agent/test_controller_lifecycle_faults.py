"""Full-topology regressions for assistant turn lifecycle failures."""

from __future__ import annotations

import json
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, cast

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QThread, QTimer
from PyQt6.QtWidgets import QMainWindow

from tests.integration.agent.runtime_workflow_support import local_test_launch_spec
from tests.qt_lifecycle import EmptyRagLifecycle
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.rag_process_lifecycle import ProcessRAGRetrieverLifecycle
from XBrainLab.llm.agent.response_presentation import AssistantResponseKind
from XBrainLab.llm.agent.runtime_state import AssistantRuntimePhase
from XBrainLab.llm.agent.turn import (
    AssistantGenerationDispatchAcknowledgement,
    AssistantGenerationDispatchPhase,
    AssistantGenerationEvent,
    AssistantGenerationEventPhase,
    AssistantGenerationRequest,
    AssistantGenerationStopAcknowledgement,
    AssistantTurnDeliveryAcknowledgement,
    AssistantTurnDeliveryPhase,
    AssistantTurnRequest,
    AssistantTurnTerminal,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.ui.chat.controller import ChatMessagePresentationKind
from XBrainLab.ui.components.agent_manager import AgentManager
from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    AssistantRuntimeLifecycle,
    AssistantRuntimeLifecycleState,
    RuntimeCommandAdmissionStatus,
)

_RAG_CONTEXT = "EEG band context from the retriever."


class _RagWithContext(EmptyRagLifecycle):
    def retrieve(self, turn_id, query, callback, *, allowed_tool_names=None) -> bool:
        callback(turn_id, query, _RAG_CONTEXT, "")
        return True


class _InMemoryEngine:
    """Avoid model IO while retaining the real AgentWorker generation thread."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self.active_backend: object | None = None
        self.restart_required = False

    def load_model(self) -> None:
        self.active_backend = self

    def generate_stream(self, _messages: list[dict[str, Any]], *, profile: Any):
        del profile
        yield (
            '{"tool_name":"respond_to_user","parameters":'
            '{"message":"Recovered assistant response."}}'
        )

    def cancel_generation(self, wait_timeout: float = 0.25) -> bool:
        del wait_timeout
        return True

    def close(self, *, wait_timeout: float = 0.0) -> bool:
        del wait_timeout
        self.active_backend = None
        return True


def _assert_released(manager, lifecycle):
    assert lifecycle.turn_in_flight is False
    assert manager._assistant_turn_state.lease is None
    assert manager.chat_controller.is_processing is False


def _assert_controller_idle(controller):
    assert controller.is_processing is False
    turn = controller._turn_orchestrator
    assert turn.active_rag_turn_id is None
    assert turn.stopping_generation_id is None
    assert turn.active_generation_id is None
    assert turn.host_turn_id is None
    assert turn.host_turn_generation is None


@contextmanager
def _running_lifecycle(
    qtbot, monkeypatch, *, with_manager=False, rag_factory=EmptyRagLifecycle
):
    monkeypatch.setattr(
        "XBrainLab.llm.agent.worker.LocalRuntimeProcessOwner", _InMemoryEngine
    )
    study = Study()
    lifecycle = AssistantRuntimeLifecycle(
        study,
        controller_factory=lambda owner: LLMController(
            owner, rag_lifecycle=cast(ProcessRAGRetrieverLifecycle, rag_factory())
        ),
    )
    manager = None
    if with_manager:
        window = QMainWindow()
        qtbot.addWidget(window)
        manager = AgentManager(window, study, runtime_lifecycle=lifecycle)
    try:
        assert lifecycle.start(launch_spec=local_test_launch_spec()) is True
        qtbot.waitUntil(
            lambda: lifecycle.current.phase is AssistantRuntimePhase.READY,
            timeout=2_000,
        )
        controller = lifecycle.controller
        assert isinstance(controller, LLMController)
        worker = controller.worker
        thread = controller.worker_thread
        yield manager, lifecycle, controller
    finally:
        owner = manager if manager is not None else lifecycle
        if not owner.close():
            qtbot.waitUntil(
                lambda: lifecycle.state is AssistantRuntimeLifecycleState.CLOSED,
                timeout=5_000,
            )
    assert lifecycle.state is AssistantRuntimeLifecycleState.CLOSED
    assert not thread.isRunning()
    assert worker is not None
    qtbot.waitUntil(lambda: sip.isdeleted(worker), timeout=2_000)


@pytest.fixture
def lifecycle_harness(qtbot, monkeypatch):
    with _running_lifecycle(qtbot, monkeypatch) as (_, lifecycle, controller):
        yield lifecycle, controller


@pytest.fixture
def manager_lifecycle_harness(qtbot, monkeypatch, request):
    with _running_lifecycle(
        qtbot,
        monkeypatch,
        with_manager=True,
        rag_factory=getattr(request, "param", EmptyRagLifecycle),
    ) as harness:
        yield harness


@pytest.mark.parametrize("fail_preparation", [False, True], ids=["success", "failure"])
def test_preprocess_generation_keeps_gui_responsive_until_real_terminal(
    manager_lifecycle_harness, qtbot, monkeypatch, tmp_path, fail_preparation
) -> None:
    """Use real signal delivery, command admission, MNE transform and chat UI."""
    import mne
    import numpy as np

    from tests.integration.data_interpretation_support import (
        import_recording_through_interpretation,
    )
    from XBrainLab.backend.application import get_application_service
    from XBrainLab.ui.chat.presentation import ChatTurnPresentationPhase

    manager, lifecycle, controller = manager_lifecycle_harness
    study = controller.study
    values = np.random.default_rng(23).normal(size=(3, 2048)) * 1e-6
    recording = mne.io.RawArray(
        values.copy(),
        mne.create_info(["C3", "Cz", "C4"], 256.0, "eeg"),
        verbose="ERROR",
    )
    source_path = tmp_path / "assistant-responsive_raw.fif"
    recording.save(source_path, fmt="double", verbose="ERROR")
    service = get_application_service(study)
    import_recording_through_interpretation(service, source_path)
    source = study.loaded_data_list[0]
    before = service.get_view_publication()
    prepare = service.preprocess_commands.prepare_command
    entered = threading.Event()
    release = threading.Event()
    execution_threads = []
    terminals = []
    results = []
    heartbeats = []
    manager.init_ui()
    manager.main_window.resize(1000, 750)
    manager.main_window.show()
    manager.chat_dock.show()
    panel = manager.chat_panel
    assert panel is not None
    # This harness hosts the real ChatPanel, not the unrelated EEG panel stack.
    monkeypatch.setattr(manager, "_open_assistant_panel_target", lambda _target: True)

    def generate_bandpass(self, messages, *, profile):
        del self, profile, messages
        yield json.dumps(
            {
                "tool_name": "apply_bandpass_filter",
                "parameters": {"low_freq": 4, "high_freq": 40},
            }
        )

    def slow_prepare(plan):
        execution_threads.append(QThread.currentThread())
        entered.set()
        # The GUI releases real work. A blocked GUI can only escape by this
        # bounded safety timeout, and must fail the heartbeat assertion below.
        release.wait(timeout=2.0)
        if fail_preparation:
            raise RuntimeError("Injected preprocessing failure")
        return prepare(plan)

    def heartbeat():
        if not entered.is_set() or release.is_set():
            return
        if (
            panel._turn_presentation.phase
            is not ChatTurnPresentationPhase.APPLICATION_COMMAND
        ):
            return
        heartbeats.append(
            (
                panel.turn_activity_widget.isVisible(),
                panel.turn_activity_progress.isVisible(),
                lifecycle.turn_in_flight,
                len(terminals),
            )
        )
        if len(heartbeats) == 3:
            # Busy UI must not enqueue a second action or reset this turn.
            manager.handle_user_input("Apply a bandpass filter from 4 to 40 Hz.")
            manager.start_new_conversation()
            release.set()

    monkeypatch.setattr(_InMemoryEngine, "generate_stream", generate_bandpass)
    monkeypatch.setattr(service.preprocess_commands, "prepare_command", slow_prepare)
    lifecycle.turn_finished.connect(terminals.append)
    controller.application_command_completed.connect(results.append)
    timer = QTimer()
    timer.timeout.connect(heartbeat)
    timer.start(20)
    try:
        manager.handle_user_input("Apply a bandpass filter from 4 to 40 Hz.")
        qtbot.waitUntil(lambda: len(terminals) == 1, timeout=8_000)
        assert execution_threads == [lifecycle.dispatcher.command_thread]
        assert heartbeats == [(True, True, True, 0)] * 3
        assert len(results) == 1
        assert results[0].ok is not fail_preparation
        assert not lifecycle.turn_in_flight
        assert not manager.chat_controller.is_processing
        assert manager._assistant_turn_state.lease is None
        np.testing.assert_array_equal(source.get_mne().get_data(), values)
        after = service.get_view_publication()
        if fail_preparation:
            assert after.state.preprocessed == before.state.preprocessed
        else:
            assert after.state.preprocessed.operations
            assert not np.array_equal(
                study.preprocessed_data_list[0].get_mne().get_data(), values
            )
    finally:
        release.set()
        timer.stop()


def test_moved_controller_stop_and_late_generation_cannot_finish_next_turn(
    manager_lifecycle_harness, qtbot, monkeypatch
) -> None:
    """Keep real worker stop acknowledgement and all receiver thread moves."""
    manager, lifecycle, controller = manager_lifecycle_harness
    worker = controller.worker
    assert worker is not None
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    generation_ids = []
    terminals = []
    responses = []
    invocations = []

    def controlled_generation(self, messages, *, profile):
        del self, messages, profile
        index = len(invocations)
        invocations.append(index)
        entered[index].set()
        release[index].wait(timeout=3.0)
        yield (
            '{"tool_name":"respond_to_user","parameters":'
            '{"message":"Current response."}}'
        )

    def cancel_generation(self, wait_timeout=0.25):
        del self, wait_timeout
        release[0].set()
        return True

    monkeypatch.setattr(_InMemoryEngine, "generate_stream", controlled_generation)
    monkeypatch.setattr(_InMemoryEngine, "cancel_generation", cancel_generation)
    controller._sig_dispatch_generation.connect(
        lambda request: generation_ids.append(request.generation_id)
    )
    lifecycle.turn_finished.connect(terminals.append)
    controller.response_presentation_ready.connect(responses.append)
    try:
        manager.handle_user_input("Describe the current workflow.")
        qtbot.waitUntil(entered[0].is_set, timeout=2_000)
        manager.stop_generation()
        qtbot.waitUntil(lambda: len(terminals) == 1, timeout=3_000)
        assert terminals[0].outcome == "cancelled"
        assert not lifecycle.turn_in_flight

        manager.handle_user_input("Describe the current workflow again.")
        qtbot.waitUntil(entered[1].is_set, timeout=2_000)
        qtbot.waitUntil(lambda: len(generation_ids) == 2, timeout=2_000)
        old_id = generation_ids[0]
        worker.generation_chunk_received.emit(old_id, "stale previous response")
        worker.generation_finished.emit(old_id, [])
        worker.generation_error.emit(old_id, "stale previous error")
        worker.generation_stop_finished.emit(
            AssistantGenerationStopAcknowledgement(generation_id=old_id, stopped=True)
        )
        qtbot.wait(50)
        assert len(terminals) == 1
        assert lifecycle.turn_in_flight
        assert manager.chat_controller.is_processing
        release[1].set()
        qtbot.waitUntil(lambda: len(terminals) == 2, timeout=3_000)
        assert terminals[1].outcome == "completed"
        assert terminals[0].correlation != terminals[1].correlation
        assert [response.kind for response in responses] == [
            AssistantResponseKind.CANCELLED,
            AssistantResponseKind.MESSAGE,
        ]
        assert "stale previous" not in repr(controller.history)
        assert not lifecycle.turn_in_flight
    finally:
        for event in release:
            event.set()


def test_manager_queued_controller_slot_exception_releases_and_next_turn_succeeds(
    manager_lifecycle_harness,
    qtbot,
    monkeypatch,
) -> None:
    manager, lifecycle, controller = manager_lifecycle_harness
    original_handler = controller.handle_user_turn
    attempts = 0
    delivery_threads: list[QThread] = []
    uncaught: list[BaseException] = []
    terminals: list[AssistantTurnTerminal] = []
    visible_errors: list[str] = []
    original_add_agent_message = manager.chat_controller.add_agent_message

    def _capture_agent_message(message: str, *args: Any, **kwargs: Any) -> object:
        visible_errors.append(message)
        return original_add_agent_message(message, *args, **kwargs)

    def _fail_first_delivery(payload: object):
        nonlocal attempts
        attempts += 1
        current_thread = QThread.currentThread()
        assert current_thread is not None
        delivery_threads.append(current_thread)
        if attempts == 1:
            raise RuntimeError("fault injection: queued controller slot failed")
        return original_handler(payload)

    monkeypatch.setattr(controller, "handle_user_turn", _fail_first_delivery)
    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _type, value, _traceback: uncaught.append(value),
    )
    monkeypatch.setattr(
        manager.chat_controller,
        "add_agent_message",
        _capture_agent_message,
    )
    lifecycle.turn_finished.connect(terminals.append)
    command_thread = lifecycle.dispatcher.command_thread
    assert command_thread is not None
    assert command_thread.objectName() == "AssistantCommandThread"
    assert command_thread.isRunning()

    manager.handle_user_input("first queued request")
    first_correlation = manager._assistant_turn_state.lease
    assert first_correlation is not None
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)

    assert terminals[0].correlation == first_correlation
    assert terminals[0].outcome == "delivery_error"
    assert delivery_threads == [command_thread]
    assert uncaught == []
    _assert_released(manager, lifecycle)
    assert controller._turn_orchestrator.host_turn_id is None
    assert controller._turn_orchestrator.host_turn_generation is None
    assert controller._turn_orchestrator.active_generation_id is None
    assert len(visible_errors) == 1
    assert "could not receive this request" in visible_errors[0].lower()
    assert "retry" in visible_errors[0].lower()
    assert (
        manager.chat_controller.get_typed_history()[-1].presentation_kind
        is ChatMessagePresentationKind.ERROR
    )

    manager.handle_user_input("Explain event-related potentials in one sentence.")
    second_correlation = manager._assistant_turn_state.lease
    assert second_correlation is not None
    assert second_correlation != first_correlation
    qtbot.waitUntil(lambda: len(terminals) == 2, timeout=2_000)

    assert terminals[1].correlation == second_correlation
    assert terminals[1].outcome == "completed"
    assert delivery_threads == [command_thread, command_thread]
    _assert_released(manager, lifecycle)
    assert len(visible_errors) == 2


def test_manager_queued_controller_rejection_shows_recoverable_error(
    manager_lifecycle_harness,
    qtbot,
) -> None:
    """A controller-side rejection must not leave a user turn without a reply."""
    manager, lifecycle, controller = manager_lifecycle_harness
    terminals: list[AssistantTurnTerminal] = []
    controller.is_processing = True
    lifecycle.turn_finished.connect(terminals.append)

    manager.handle_user_input("Request while the controller is already busy.")
    correlation = manager._assistant_turn_state.lease
    assert correlation is not None

    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)

    assert terminals == [
        AssistantTurnTerminal(
            correlation=correlation,
            outcome="rejected_busy",
        )
    ]
    _assert_released(manager, lifecycle)
    response = manager.chat_controller.get_typed_history()[-1]
    assert response.presentation_kind is ChatMessagePresentationKind.ERROR
    assert "did not accept this request" in response.content.lower()
    assert "retry" in response.content.lower()


@pytest.mark.parametrize("fault_mode", ["ack_lost", "ack_handler_exception"])
def test_manager_delivery_watchdog_fences_retry_until_terminal_exactly_once(
    manager_lifecycle_harness,
    qtbot,
    monkeypatch,
    fault_mode: str,
) -> None:
    """A lost delivery ack cannot expose Retry before the original turn stops."""
    manager, lifecycle, controller = manager_lifecycle_harness
    original_handler = controller.handle_user_turn
    dispatcher = lifecycle.dispatcher
    bridge = dispatcher._shutdown_bridge
    assert bridge is not None
    lifecycle._turn_delivery_timeout_ms = 50
    terminals: list[AssistantTurnTerminal] = []
    visible_errors: list[str] = []
    uncaught: list[BaseException] = []
    original_add_agent_message = manager.chat_controller.add_agent_message

    def _capture_agent_message(message: str, *args: Any, **kwargs: Any) -> object:
        visible_errors.append(message)
        return original_add_agent_message(message, *args, **kwargs)

    def _accept_without_terminal(
        request: object,
    ) -> AssistantTurnDeliveryAcknowledgement:
        assert isinstance(request, AssistantTurnRequest)
        return AssistantTurnDeliveryAcknowledgement(
            correlation=request.correlation,
            phase=AssistantTurnDeliveryPhase.ACCEPTED,
        )

    def _raise_ack_handler(_payload: object) -> None:
        raise RuntimeError("fault injection: queued acknowledgement handler failed")

    monkeypatch.setattr(controller, "handle_user_turn", _accept_without_terminal)
    monkeypatch.setattr(
        manager.chat_controller,
        "add_agent_message",
        _capture_agent_message,
    )
    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _type, value, _traceback: uncaught.append(value),
    )
    lifecycle.turn_finished.connect(terminals.append)

    if fault_mode == "ack_lost":
        bridge.turn_delivery_acknowledged.disconnect()
    else:
        dispatcher.turn_delivery_acknowledged.disconnect(
            lifecycle._on_turn_delivery_acknowledged
        )
        dispatcher.turn_delivery_acknowledged.connect(_raise_ack_handler)

    manager.handle_user_input("Probe queued delivery acknowledgement.")
    correlation = manager._assistant_turn_state.lease
    assert correlation is not None
    assert lifecycle.turn_in_flight is True

    qtbot.waitUntil(
        lambda: lifecycle._stop_requested_for == correlation,
        timeout=2_000,
    )
    qtbot.wait(100)

    assert terminals == []
    assert lifecycle.turn_in_flight is True
    assert manager._assistant_turn_state.lease == correlation
    assert visible_errors == []
    duplicate = manager.handle_user_input("Do not execute this duplicate request.")
    assert duplicate.accepted is False
    assert lifecycle.turn_in_flight is True
    assert manager._assistant_turn_state.lease == correlation

    controller.turn_finished.emit(
        AssistantTurnTerminal(
            correlation=correlation,
            outcome="cancelled",
        )
    )
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)

    assert terminals == [
        AssistantTurnTerminal(
            correlation=correlation,
            outcome="delivery_timeout",
        )
    ]
    _assert_released(manager, lifecycle)
    assert len(visible_errors) == 1
    assert "did not acknowledge" in visible_errors[0].lower()
    assert "retry" in visible_errors[0].lower()
    if fault_mode == "ack_handler_exception":
        assert len(uncaught) == 1
        assert "acknowledgement handler failed" in str(uncaught[0])
        dispatcher.turn_delivery_acknowledged.disconnect(_raise_ack_handler)
        dispatcher.turn_delivery_acknowledged.connect(
            lifecycle._on_turn_delivery_acknowledged
        )
    else:
        assert uncaught == []
        bridge.turn_delivery_acknowledged.connect(
            dispatcher.turn_delivery_acknowledged.emit
        )

    worker = controller.worker
    assert worker is not None
    engine = worker.engine
    assert engine is not None

    def _valid_recovery_response(
        _messages: list[dict[str, Any]],
        *,
        profile: Any,
    ):
        del profile
        yield (
            '{"tool_name":"respond_to_user","parameters":'
            '{"message":"Transport recovered."}}'
        )

    monkeypatch.setattr(engine, "generate_stream", _valid_recovery_response)
    monkeypatch.setattr(controller, "handle_user_turn", original_handler)
    lifecycle._turn_delivery_timeout_ms = lifecycle.DEFAULT_TURN_DELIVERY_TIMEOUT_MS
    manager.handle_user_input("Complete a request after transport recovery.")
    recovered_correlation = manager._assistant_turn_state.lease
    assert recovered_correlation is not None
    assert recovered_correlation != correlation
    qtbot.waitUntil(lambda: len(terminals) == 2, timeout=2_000)

    assert terminals[1] == AssistantTurnTerminal(
        correlation=recovered_correlation,
        outcome="completed",
    )
    _assert_released(manager, lifecycle)
    assert len(visible_errors) == 2


def test_manager_controller_turn_setup_exception_releases_and_retries(
    manager_lifecycle_harness,
    qtbot,
    monkeypatch,
) -> None:
    manager, lifecycle, controller = manager_lifecycle_harness
    original_setup = controller._handle_admitted_user_input
    attempts = 0
    controller_terminals: list[AssistantTurnTerminal] = []
    runtime_terminals: list[AssistantTurnTerminal] = []

    def _fail_first_setup(text: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("fault injection: controller turn setup failed")
        original_setup(text)

    monkeypatch.setattr(
        controller,
        "_handle_admitted_user_input",
        _fail_first_setup,
    )
    controller.turn_finished.connect(controller_terminals.append)
    lifecycle.turn_finished.connect(runtime_terminals.append)

    manager.handle_user_input(
        "Explain the difference between alpha and beta EEG rhythms."
    )
    first_correlation = manager._assistant_turn_state.lease
    assert first_correlation is not None
    qtbot.waitUntil(lambda: len(runtime_terminals) == 1, timeout=2_000)
    qtbot.wait(25)

    assert controller_terminals == runtime_terminals
    assert runtime_terminals[0].correlation == first_correlation
    assert runtime_terminals[0].outcome == "delivery_error"
    _assert_released(manager, lifecycle)
    assert controller.is_processing is False
    assert controller._turn_orchestrator.host_turn_id is None
    assert controller._turn_orchestrator.host_turn_generation is None
    assert controller._turn_orchestrator.active_generation_id is None

    manager.handle_user_input("Explain event-related potentials in one sentence.")
    second_correlation = manager._assistant_turn_state.lease
    assert second_correlation is not None
    assert second_correlation != first_correlation
    qtbot.waitUntil(lambda: len(runtime_terminals) == 2, timeout=2_000)

    assert attempts == 2
    assert runtime_terminals[1].correlation == second_correlation
    assert runtime_terminals[1].outcome == "completed"
    _assert_released(manager, lifecycle)


def test_slow_generation_diagnostic_observer_cannot_delay_worker_dispatch(
    manager_lifecycle_harness,
    qtbot,
) -> None:
    manager, lifecycle, controller = manager_lifecycle_harness
    dispatch_started = threading.Event()
    diagnostic_entered = threading.Event()
    terminals: list[AssistantTurnTerminal] = []

    def _observe_dispatch(_request: object) -> None:
        dispatch_started.set()

    def _slow_diagnostic(_request: object) -> None:
        diagnostic_entered.set()
        time.sleep(0.30)

    controller._sig_dispatch_generation.connect(_observe_dispatch)
    controller.sig_generate.connect(_slow_diagnostic)
    lifecycle.turn_finished.connect(terminals.append)

    manager.handle_user_input(
        "Explain the difference between alpha and beta EEG rhythms."
    )
    qtbot.waitUntil(diagnostic_entered.is_set, timeout=2_000)
    assert dispatch_started.is_set()
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)

    assert terminals[0].outcome == "completed"


def test_raising_generation_diagnostic_observer_is_isolated_from_dispatch(
    manager_lifecycle_harness,
    qtbot,
    monkeypatch,
) -> None:
    manager, lifecycle, controller = manager_lifecycle_harness
    uncaught: list[BaseException] = []
    dispatched: list[int] = []
    terminals: list[AssistantTurnTerminal] = []

    def _observe_dispatch(request: object) -> None:
        assert isinstance(request, AssistantGenerationRequest)
        dispatched.append(request.generation_id)

    def _raise_diagnostic(_request: object) -> None:
        raise RuntimeError("fault injection: diagnostic observer failed")

    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _type, value, _traceback: uncaught.append(value),
    )
    controller._sig_dispatch_generation.connect(_observe_dispatch)
    controller.sig_generate.connect(_raise_diagnostic)
    lifecycle.turn_finished.connect(terminals.append)

    manager.handle_user_input("Explain event-related potentials in one sentence.")
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)

    assert uncaught == []
    assert len(dispatched) == 1
    assert terminals[0].outcome == "completed"


def test_prompt_assembly_failure_emits_one_terminal_and_releases_runtime_lease(
    lifecycle_harness: tuple[AssistantRuntimeLifecycle, LLMController],
    qtbot,
    monkeypatch,
) -> None:
    lifecycle, controller = lifecycle_harness
    original_get_generation_request = controller.assembler.get_generation_request
    request_build_count = 0

    def _fail_once(history, **request_context):
        nonlocal request_build_count
        request_build_count += 1
        if request_build_count == 1:
            raise RuntimeError("fault injection: prompt assembly failed")
        return original_get_generation_request(history, **request_context)

    monkeypatch.setattr(
        controller.assembler,
        "get_generation_request",
        _fail_once,
    )
    controller_terminals: list[AssistantTurnTerminal] = []
    runtime_terminals: list[AssistantTurnTerminal] = []
    generation_events: list[AssistantGenerationEvent] = []
    presentations = []
    controller.turn_finished.connect(controller_terminals.append)
    lifecycle.turn_finished.connect(runtime_terminals.append)
    controller.generation_event.connect(generation_events.append)
    controller.response_presentation_ready.connect(presentations.append)

    first = lifecycle.submit(
        "Explain the difference between alpha and beta EEG rhythms.",
        generation=1,
    )
    assert first.status is RuntimeCommandAdmissionStatus.ACCEPTED
    assert lifecycle.turn_in_flight is True

    qtbot.waitUntil(lambda: len(runtime_terminals) == 1, timeout=2_000)
    qtbot.wait(50)

    assert controller_terminals == runtime_terminals
    assert len(runtime_terminals) == 1
    assert runtime_terminals[0].correlation == first.correlation
    assert runtime_terminals[0].outcome == "generation_request_failed"
    assert lifecycle.turn_in_flight is False
    _assert_controller_idle(controller)
    assert [
        event
        for event in generation_events
        if event.phase
        in {
            AssistantGenerationEventPhase.ERROR,
            AssistantGenerationEventPhase.FINISHED,
            AssistantGenerationEventPhase.CANCELLED,
        }
    ] == []
    assert presentations[-1].kind is AssistantResponseKind.ERROR

    second = lifecycle.submit(
        "Explain event-related potentials in one sentence.",
        generation=2,
    )
    assert second.status is RuntimeCommandAdmissionStatus.ACCEPTED
    assert lifecycle.turn_in_flight is True

    qtbot.waitUntil(lambda: len(runtime_terminals) == 2, timeout=2_000)

    assert request_build_count == 2
    assert runtime_terminals[1].correlation == second.correlation
    assert runtime_terminals[1].outcome == "completed"
    assert lifecycle.turn_in_flight is False
    assert controller.is_processing is False
    assert [event.phase for event in generation_events] == [
        AssistantGenerationEventPhase.STARTED,
        AssistantGenerationEventPhase.CHUNK,
        AssistantGenerationEventPhase.FINISHED,
    ]


@pytest.mark.parametrize("manager_lifecycle_harness", [_RagWithContext], indirect=True)
def test_post_rag_context_failure_releases_full_topology_leases_and_next_turn(
    manager_lifecycle_harness, qtbot, monkeypatch
) -> None:
    manager, lifecycle, controller = manager_lifecycle_harness
    original_add_context = controller.assembler.add_context
    context_injection_count = 0

    def _fail_once(features: str) -> None:
        nonlocal context_injection_count
        context_injection_count += 1
        assert features == _RAG_CONTEXT
        if context_injection_count == 1:
            raise RuntimeError("fault injection: RAG context injection failed")
        original_add_context(features)

    monkeypatch.setattr(controller.assembler, "add_context", _fail_once)
    controller_terminals: list[AssistantTurnTerminal] = []
    runtime_terminals: list[AssistantTurnTerminal] = []
    generation_events: list[AssistantGenerationEvent] = []
    controller.turn_finished.connect(controller_terminals.append)
    lifecycle.turn_finished.connect(runtime_terminals.append)
    controller.generation_event.connect(generation_events.append)

    manager.handle_user_input(
        "Explain the difference between alpha and beta EEG rhythms."
    )
    first_correlation = manager._assistant_turn_state.lease
    assert first_correlation is not None
    assert lifecycle.turn_in_flight is True

    qtbot.waitUntil(lambda: len(runtime_terminals) == 1, timeout=2_000)
    qtbot.wait(50)

    assert controller_terminals == runtime_terminals
    assert len(runtime_terminals) == 1
    assert runtime_terminals[0].correlation == first_correlation
    assert runtime_terminals[0].outcome == "generation_request_failed"
    _assert_released(manager, lifecycle)
    _assert_controller_idle(controller)
    assert generation_events == []

    manager.handle_user_input("Explain event-related potentials in one sentence.")
    second_correlation = manager._assistant_turn_state.lease
    assert second_correlation is not None
    assert second_correlation != first_correlation
    assert lifecycle.turn_in_flight is True

    qtbot.waitUntil(lambda: len(runtime_terminals) == 2, timeout=2_000)

    assert context_injection_count == 2
    assert runtime_terminals[1].correlation == second_correlation
    assert runtime_terminals[1].outcome == "completed"
    _assert_released(manager, lifecycle)
    assert controller.is_processing is False
    assert [event.phase for event in generation_events] == [
        AssistantGenerationEventPhase.STARTED,
        AssistantGenerationEventPhase.CHUNK,
        AssistantGenerationEventPhase.FINISHED,
    ]


def test_worker_dispatch_setup_and_model_faults_release_manager_turns(
    manager_lifecycle_harness, qtbot, monkeypatch
) -> None:
    from XBrainLab.llm.agent import worker as worker_module

    manager, lifecycle, controller = manager_lifecycle_harness
    worker = controller.worker
    assert worker is not None
    original_thread_type = worker_module.GenerationThread
    setup_attempts = 0

    def _fail_first_thread_setup(engine, request):
        nonlocal setup_attempts
        setup_attempts += 1
        if setup_attempts == 1:
            raise RuntimeError("fault injection: worker thread setup failed")
        return original_thread_type(engine, request)

    original_generate_stream = _InMemoryEngine.generate_stream
    model_invocations = 0

    def _fail_first_model_invocation(self, messages, *, profile):
        nonlocal model_invocations
        model_invocations += 1
        if model_invocations == 1:
            raise RuntimeError("fault injection: model invocation failed")
        yield from original_generate_stream(self, messages, profile=profile)

    monkeypatch.setattr(
        worker_module,
        "GenerationThread",
        _fail_first_thread_setup,
    )
    monkeypatch.setattr(
        _InMemoryEngine,
        "generate_stream",
        _fail_first_model_invocation,
    )

    runtime_terminals: list[AssistantTurnTerminal] = []
    generation_events: list[AssistantGenerationEvent] = []
    dispatch_events: list[AssistantGenerationDispatchAcknowledgement] = []
    lifecycle.turn_finished.connect(runtime_terminals.append)
    controller.generation_event.connect(generation_events.append)
    worker.generation_dispatch_acknowledged.connect(dispatch_events.append)

    def _assert_turn_ownership_released() -> None:
        qtbot.waitUntil(lambda: worker.generation_thread is None, timeout=2_000)
        _assert_released(manager, lifecycle)
        _assert_controller_idle(controller)
        assert controller._turn_orchestrator.dispatch_phase is None
        assert worker._active_generation_id is None
        assert worker._generation_thread_id is None

    dispatch = AssistantGenerationDispatchPhase
    event = AssistantGenerationEventPhase
    # Keep the same worker across setup failure, inference failure and recovery.
    turns = [
        (
            "Explain alpha EEG rhythms.",
            "generation_error",
            [dispatch.ACCEPTED],
            [event.ERROR],
        ),
        (
            "Explain beta EEG rhythms.",
            "generation_error",
            [dispatch.ACCEPTED, dispatch.STARTED],
            [event.STARTED, event.ERROR],
        ),
        (
            "Explain event-related potentials.",
            "completed",
            [dispatch.ACCEPTED, dispatch.STARTED],
            [event.STARTED, event.CHUNK, event.FINISHED],
        ),
    ]
    seen = set()
    expected_dispatch = []
    expected_generation = []
    for index, (text, outcome, phases, events) in enumerate(turns, 1):
        manager.handle_user_input(text)
        correlation = manager._assistant_turn_state.lease
        assert correlation is not None and correlation not in seen
        seen.add(correlation)
        qtbot.waitUntil(
            lambda count=index: len(runtime_terminals) == count, timeout=2_000
        )

        assert runtime_terminals[-1] == AssistantTurnTerminal(correlation, outcome)
        _assert_turn_ownership_released()
        expected_dispatch.extend(phases)
        expected_generation.extend(events)
        assert [item.phase for item in dispatch_events] == expected_dispatch
        assert [item.phase for item in generation_events] == expected_generation
