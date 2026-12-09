import json
from collections.abc import Iterator
from contextlib import suppress
from copy import deepcopy
from threading import Event
from typing import cast
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, QThread, pyqtSignal

from tests.qt_lifecycle import EmptyRagLifecycle
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.assembler import ContextAssembler, PromptToolPublication
from XBrainLab.llm.agent.assistant_activity import AssistantTurnActivityPhase
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.rag_process_lifecycle import ProcessRAGRetrieverLifecycle
from XBrainLab.llm.agent.response_presentation import AssistantResponseKind
from XBrainLab.llm.agent.turn import (
    AssistantGenerationDispatchAcknowledgement,
    AssistantGenerationDispatchPhase,
    AssistantGenerationEventPhase,
    AssistantGenerationRequest,
    AssistantGenerationStopAcknowledgement,
    AssistantGenerationStopRequest,
    AssistantTurnCorrelation,
    AssistantTurnDeliveryPhase,
    AssistantTurnRequest,
)
from XBrainLab.llm.agent.verifier import VerificationLayer
from XBrainLab.llm.agent.worker import AgentWorker
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
)

EXPECTED_CONTROLLER_TOOL_NAMES = (
    "import_eeg_data",
    "select_channels",
    "set_montage",
    "create_epochs",
    "configure_dataset_split",
    "select_model",
    "configure_training",
    "compute_saliency",
    "apply_bandpass_filter",
    "apply_notch_filter",
    "resample_data",
    "set_reference",
    "normalize_data",
    "start_training",
    "stop_training",
    "reset_preprocessing",
    "clear_training_history",
    "switch_panel",
)


class _LateGenerationEmitter(QThread):
    """Publish one stale generation terminal from a native Qt thread."""

    chunk = pyqtSignal(int, str)
    generation_finished = pyqtSignal(int, list)
    generation_error = pyqtSignal(int, str)

    def __init__(self, generation_id: int, release: Event) -> None:
        super().__init__()
        self._generation_id = generation_id
        self._release = release

    def run(self) -> None:
        self._release.wait(timeout=2.0)
        self.chunk.emit(
            self._generation_id,
            '{"tool_name":"query_state","parameters":{"query":"state"}}',
        )
        self.generation_finished.emit(self._generation_id, [])
        self.generation_error.emit(self._generation_id, "late turn A failure")


class _DelayedStopAcknowledgementEmitter(QThread):
    """Publish delayed typed acknowledgements from a native Qt thread."""

    acknowledgement = pyqtSignal(object)

    def __init__(
        self,
        acknowledgement: AssistantGenerationStopAcknowledgement,
        release: Event,
        *,
        count: int = 1,
    ) -> None:
        super().__init__()
        self._acknowledgement = acknowledgement
        self._release = release
        self._count = count

    def run(self) -> None:
        self._release.wait(timeout=2.0)
        for _index in range(self._count):
            self.acknowledgement.emit(self._acknowledgement)


@pytest.fixture
def controller(qtbot) -> Iterator[LLMController]:
    """Run integration assertions against the real QObject worker lifecycle."""
    lifecycle = EmptyRagLifecycle()
    instance = LLMController(
        Study(),
        rag_lifecycle=cast(ProcessRAGRetrieverLifecycle, lifecycle),
    )
    worker = instance.worker
    worker_thread = instance.worker_thread

    assert isinstance(worker, AgentWorker)
    assert isinstance(worker, QObject)
    assert worker.thread() is worker_thread
    assert worker_thread.isRunning()

    yield instance

    shutdown_terminals: list[tuple[bool, str]] = []
    instance.shutdown_finished.connect(
        lambda ok, message: shutdown_terminals.append((ok, message))
    )
    assert instance.close() is False
    qtbot.waitUntil(lambda: bool(shutdown_terminals), timeout=2_000)
    assert shutdown_terminals[0][0] is True
    qtbot.waitUntil(lambda: sip.isdeleted(worker), timeout=2_000)
    assert worker_thread.isRunning() is False
    assert instance.worker is None
    assert instance.close() is True


def test_controller_initialization(controller: LLMController) -> None:
    assert isinstance(controller.assembler, ContextAssembler)
    assert isinstance(controller.verifier, VerificationLayer)
    assert controller.assembler.registry is controller.registry
    assert controller.assembler.study_state is controller.study
    assert isinstance(controller.worker, AgentWorker)
    assert controller.worker.thread() is controller.worker_thread

    tools = controller.registry.values()
    tool_names = tuple(tool.name for tool in tools)
    assert tool_names == EXPECTED_CONTROLLER_TOOL_NAMES
    assert controller.verifier.verify_tool_call(("import_eeg_data", {})).is_valid
    assert not controller.verifier.verify_tool_call(
        ("import_eeg_data", {"source": "unexpected"})
    ).is_valid


def test_controller_prompt_generation(controller: LLMController) -> None:
    controller._append_history("user", "Hello")

    msgs = controller.assembler.get_messages(controller.history)
    assert [message["role"] for message in msgs] == ["system", "user"]
    assert (
        "Action Contract Catalog (input definitions, never an output array):"
        in msgs[0]["content"]
    )
    context = json.loads(msgs[-1]["content"])
    assert context["application_state"]["workflow_stage"] == "empty"
    assert context["application_state"]["state_reliable"] is True
    assert context["current_user"] == {"text": "Hello"}


@pytest.mark.parametrize(
    "text",
    [
        "Create epochs now.",
        "What is ready now?",
        "Use the first option mentioned earlier.",
        "套用它",
        "40 Hz",
        "cancel",
    ],
)
def test_requests_reach_one_model_generation_without_host_action(
    controller, qtbot, text
):
    controller._sig_dispatch_generation.disconnect()
    requests = []
    handoffs = []
    presentations = []
    commands = []
    controller._sig_dispatch_generation.connect(requests.append)
    controller.workflow_ui_handoff_requested.connect(handoffs.append)
    controller.response_presentation_ready.connect(presentations.append)
    controller.application_command_started.connect(lambda: commands.append(True))
    request = AssistantTurnRequest(
        correlation=AssistantTurnCorrelation(generation=1, turn_id=1), text=text
    )
    ack = controller.handle_user_turn(request)
    assert ack.phase is AssistantTurnDeliveryPhase.ACCEPTED
    qtbot.waitUntil(lambda: bool(requests), timeout=2_000)
    assert len(requests) == 1
    messages = requests[0].to_model_messages()
    assert json.loads(messages[-1]["content"])["current_user"] == {"text": text}
    assert controller.history == [{"role": "user", "content": text}]
    assert controller.is_processing
    assert not controller.pending_interactions.has_pending
    assert not handoffs and not presentations and not commands


@pytest.fixture
def pending_model_request(controller, qtbot):
    """Admit a real turn and hold the model at the worker dispatch boundary."""
    controller._sig_dispatch_generation.disconnect()
    dispatched = []
    controller._sig_dispatch_generation.connect(dispatched.append)
    request = AssistantTurnRequest(
        correlation=AssistantTurnCorrelation(generation=3, turn_id=7),
        text="Explain alpha rhythms.",
    )
    ack = controller.handle_user_turn(request)
    assert ack.phase is AssistantTurnDeliveryPhase.ACCEPTED
    qtbot.waitUntil(lambda: len(dispatched) == 1, timeout=2_000)
    return request, dispatched[0].generation_id


def test_dispatch_accepts_only_ordered_acknowledgements_for_active_turn(
    controller, pending_model_request
):
    request, generation_id = pending_model_request
    worker = controller.worker
    assert worker is not None
    events = []
    responses = []
    terminals = []
    controller.generation_event.connect(events.append)
    controller.response_presentation_ready.connect(responses.append)
    controller.turn_finished.connect(terminals.append)

    reject = controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=3, turn_id=8),
            text="Another request",
        )
    )
    assert reject.phase is AssistantTurnDeliveryPhase.REJECTED
    assert [(t.turn_id, t.outcome) for t in terminals] == [(8, "rejected_busy")]
    assert controller.history == [{"role": "user", "content": request.text}]
    assert not responses

    def dispatch(id_, phase):
        worker.generation_dispatch_acknowledged.emit(
            AssistantGenerationDispatchAcknowledgement(generation_id=id_, phase=phase)
        )

    accepted = AssistantGenerationDispatchPhase.ACCEPTED
    started = AssistantGenerationDispatchPhase.STARTED
    dispatch(generation_id + 1, accepted)
    dispatch(generation_id + 1, started)
    dispatch(generation_id, started)
    assert not events
    for phase in (accepted, accepted, started, started):
        dispatch(generation_id, phase)
    assert [(e.generation_id, e.phase) for e in events] == [
        (generation_id, AssistantGenerationEventPhase.STARTED)
    ]


@pytest.mark.parametrize("first_terminal", ["finish", "error"])
def test_stop_waits_for_worker_ack_and_publishes_once(
    controller, pending_model_request, first_terminal
):
    request, generation_id = pending_model_request
    worker = controller.worker
    assert worker is not None
    # Hold acknowledgement to deliver the competing worker signals in either order.
    controller.sig_cancel_generation.disconnect(worker.cancel_generation)
    stops = []
    events = []
    activities = []
    statuses = []
    terminals = []
    responses = []
    errors = []
    controller.sig_cancel_generation.connect(stops.append)
    controller.generation_event.connect(events.append)
    controller.activity_changed.connect(activities.append)
    controller.status_update.connect(statuses.append)
    controller.turn_finished.connect(terminals.append)
    controller.response_presentation_ready.connect(responses.append)
    controller.error_occurred.connect(errors.append)

    controller.stop_generation()
    controller.stop_generation()
    assert stops == [AssistantGenerationStopRequest(generation_id=generation_id)] * 2
    assert [
        a.turn_id for a in activities if a.phase is AssistantTurnActivityPhase.STOPPING
    ] == [7]
    assert controller.metrics.current_turn is None
    worker.generation_stop_finished.emit(
        AssistantGenerationStopAcknowledgement(
            generation_id=generation_id, stopped=False
        )
    )
    assert statuses[-1] == "Stopping..."
    for phase in (
        AssistantGenerationDispatchPhase.ACCEPTED,
        AssistantGenerationDispatchPhase.STARTED,
    ):
        worker.generation_dispatch_acknowledged.emit(
            AssistantGenerationDispatchAcknowledgement(
                generation_id=generation_id, phase=phase
            )
        )
    worker.generation_chunk_received.emit(generation_id, "late text")

    def emit_terminal(kind):
        if kind == "finish":
            worker.generation_finished.emit(generation_id, [])
        else:
            worker.generation_error.emit(generation_id, "late error")

    emit_terminal(first_terminal)
    assert controller.is_processing
    assert controller.current_response == ""
    assert not responses and not errors and not events and not terminals
    ack = AssistantGenerationStopAcknowledgement(
        generation_id=generation_id, stopped=True
    )
    worker.generation_stop_finished.emit(ack)
    emit_terminal("finish")
    emit_terminal("error")
    worker.generation_stop_finished.emit(ack)
    assert [(t.correlation, t.outcome) for t in terminals] == [
        (request.correlation, "cancelled")
    ]
    assert [(e.generation_id, e.phase) for e in events] == [
        (generation_id, AssistantGenerationEventPhase.CANCELLED)
    ]
    assert [p.kind for p in responses] == [AssistantResponseKind.CANCELLED]
    assert controller.history == [
        {"role": "user", "content": request.text},
        {"role": "assistant", "content": responses[0].text},
    ]
    assert not controller.is_processing and not errors


def test_format_retry_dispatch_uses_system_policy_and_resets_for_next_turn(
    controller: LLMController,
    qtbot,
) -> None:
    from XBrainLab.llm.agent.prompt_policy import STRICT_TOOL_RESPONSE_PROMPT_POLICY

    controller._sig_dispatch_generation.disconnect()
    controller._turn_orchestrator.host_turn_generation = 1
    controller._turn_orchestrator.host_turn_id = 1
    controller.is_processing = True
    controller.metrics.start_turn()
    controller._append_history("user", "Describe the current workflow.")
    dispatched = []
    controller._sig_dispatch_generation.connect(dispatched.append)
    correction = STRICT_TOOL_RESPONSE_PROMPT_POLICY.recovery_instructions()

    assert controller._generate_response() is True
    assert correction not in dispatched[0].to_model_messages()[0]["content"]
    controller.current_response = "A bare sentence instead of the required envelope."
    controller._on_generation_finished(dispatched[0].generation_id, [])

    assert len(dispatched) == 2
    retry = dispatched[1].to_model_messages()
    assert retry[0]["content"].endswith(correction)
    assert correction not in retry[1]["content"]
    assert retry[-1] == dispatched[0].to_model_messages()[-1]
    assert controller.assembler.context_notes == []
    assert controller._tool_attempt_session.retry_count == 1
    controller.current_response = json.dumps(
        {
            "tool_name": "respond_to_user",
            "parameters": {"message": "The workflow is awaiting input."},
        }
    )
    controller._on_generation_finished(dispatched[1].generation_id, [])

    assert controller.is_processing is False
    assert len(dispatched) == 2
    acknowledgement = controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=2, turn_id=2),
            text="Explain what preprocessing prepares data for.",
        )
    )
    assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
    qtbot.waitUntil(lambda: len(dispatched) == 3, timeout=2_000)
    assert controller._tool_attempt_session.retry_count == 0
    assert correction not in dispatched[2].to_model_messages()[0]["content"]


def test_generation_diagnostic_observer_cannot_reenter_dispatch(
    controller: LLMController,
) -> None:
    """A diagnostic callback cannot create a second generation for one turn."""
    controller._sig_dispatch_generation.disconnect()
    controller._turn_orchestrator.host_turn_generation = 1
    controller._turn_orchestrator.host_turn_id = 1
    controller.is_processing = True
    controller.metrics.start_turn()
    dispatched = []
    diagnostic_generations = []
    reentry_results = []

    controller._sig_dispatch_generation.connect(dispatched.append)

    def _reenter_once(request: object) -> None:
        assert isinstance(request, AssistantGenerationRequest)
        diagnostic_generations.append(request.generation_id)
        if len(diagnostic_generations) == 1:
            reentry_results.append(controller._generate_response())

    controller.sig_generate.connect(_reenter_once)

    assert controller._generate_response() is True

    assert [request.generation_id for request in dispatched] == [1]
    assert diagnostic_generations == [1]
    assert reentry_results == [False]
    assert controller._turn_orchestrator.generation_sequence == 1
    assert controller._turn_orchestrator.active_generation_id == 1


def test_delivery_setup_fault_unwinds_all_controller_turn_state(
    controller: LLMController,
    monkeypatch,
) -> None:
    """Outer setup faults leave no state that can reject the next host turn."""
    attempts = 0

    def _fault_then_complete(_text: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            controller.is_processing = True
            controller.metrics.start_turn()
            controller._begin_rag_turn()
            controller.assembler.add_context("stale RAG context")
            controller._turn_orchestrator.set_active_publication(
                PromptToolPublication(
                    tool_names=frozenset({"import_eeg_data"}),
                    backend_generation=12,
                )
            )
            controller._turn_orchestrator.active_generation_id = 91
            controller._turn_orchestrator.dispatch_phase = MagicMock()
            controller.pending_interactions._workflow_handoff = MagicMock()
            raise RuntimeError("fault injection after setup side effects")
        controller._emit_processing_finished()

    monkeypatch.setattr(
        controller,
        "_handle_admitted_user_input",
        _fault_then_complete,
    )
    first = AssistantTurnRequest(
        correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
        text="first request",
    )

    acknowledgement = controller.handle_user_turn(first)

    assert acknowledgement.phase is AssistantTurnDeliveryPhase.ERROR
    assert controller.metrics.current_turn is None
    assert controller.pending_interactions.has_pending is False
    assert controller._turn_orchestrator.active_rag_turn_id is None
    assert controller.assembler.context_notes == []
    assert (
        controller._turn_orchestrator.active_publication
        == PromptToolPublication.empty()
    )
    assert controller._turn_orchestrator.active_generation_id is None
    assert controller._turn_orchestrator.dispatch_phase is None
    assert controller._turn_orchestrator.host_turn_id is None
    assert controller._turn_orchestrator.host_turn_generation is None
    assert controller.is_processing is False

    second = controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=2, turn_id=2),
            text="second request",
        )
    )

    assert second.phase is AssistantTurnDeliveryPhase.ACCEPTED
    assert attempts == 2
    assert controller._turn_orchestrator.host_turn_id is None
    assert controller._turn_orchestrator.host_turn_generation is None


def test_internal_setup_fault_unwinds_pending_metrics_and_rag_context(
    controller: LLMController,
    monkeypatch,
) -> None:
    """Faults caught inside admitted setup use the same complete rollback."""

    def _fail_after_side_effects(_text: str) -> frozenset[str]:
        controller.assembler.add_context("partial RAG context")
        controller.pending_interactions._workflow_handoff = MagicMock()
        raise RuntimeError("fault injection inside request setup")

    monkeypatch.setattr(
        controller.assembler,
        "rag_allowed_tool_names",
        _fail_after_side_effects,
    )
    terminals = []
    controller.turn_finished.connect(terminals.append)

    acknowledgement = controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
            text="request with setup fault",
        )
    )

    assert acknowledgement.phase is AssistantTurnDeliveryPhase.ACCEPTED
    assert [terminal.outcome for terminal in terminals] == ["failed_to_start"]
    assert controller.metrics.current_turn is None
    assert controller.pending_interactions.has_pending is False
    assert controller._turn_orchestrator.active_rag_turn_id is None
    assert controller.assembler.context_notes == []
    assert controller._turn_orchestrator.host_turn_id is None
    assert controller._turn_orchestrator.host_turn_generation is None
    assert controller.is_processing is False


def test_controller_verification_flow_rejection(controller: LLMController) -> None:
    """Test that if Verifier rejects, the tool is not executed and error is logged."""
    status_mock = MagicMock()
    controller.status_update.connect(status_mock)
    controller._turn_orchestrator.host_turn_generation = 1
    controller._turn_orchestrator.host_turn_id = 1

    mock_result = MagicMock()
    mock_result.is_valid = False
    mock_result.error_message = "Safety Violation"
    controller.verifier.verify_tool_call = MagicMock(return_value=mock_result)
    controller._turn_orchestrator.active_publication = PromptToolPublication(
        tool_names=frozenset({"SomeTool"}),
        backend_generation=1,
    )
    context_source = MagicMock()
    context_source.get_context.return_value = ToolAvailabilityContext(
        availability=ToolAvailability(tool_name="SomeTool", enabled=True),
        state={"pipeline_stage": "empty"},
        generation=1,
    )
    controller._tool_attempt_coordinator._context_source = context_source

    command = ("SomeTool", {"param": 1})
    response_text = '{"tool_name":"SomeTool","parameters":{"param":1}}'
    controller._process_tool_call(command, response_text)

    assert any(
        "Blocked:" in str(call.args[0]) and "Safety Violation" in str(call.args[0])
        for call in status_mock.call_args_list
    )
    last_msg = controller.history[-1]
    assert last_msg["role"] == "internal"
    assert "Tool Output:" in last_msg["content"]
    assert "Safety Violation" in last_msg["content"]


@pytest.mark.parametrize("during_format_recovery", (False, True))
def test_late_generation_events_cannot_mutate_the_next_host_turn(
    controller: LLMController,
    qtbot,
    during_format_recovery: bool,
) -> None:
    """A queued native turn-A terminal cannot attach itself to active turn B."""
    controller._sig_dispatch_generation.disconnect()
    generation_requests = []
    controller.sig_generate.connect(generation_requests.append)
    terminals = []
    controller.turn_finished.connect(terminals.append)

    controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
            text="summarize the current dataset",
        )
    )
    qtbot.waitUntil(lambda: len(generation_requests) == 1, timeout=2_000)
    if during_format_recovery:
        controller.current_response = '{"tool_name":"import_eeg_data"}'
        controller._on_generation_finished(generation_requests[0].generation_id, [])
        assert len(generation_requests) == 2
        assert controller._tool_attempt_session.execution_count == 0
        assert controller.pending_interactions.has_pending is False
    turn_a_generations = len(generation_requests)
    generation_a = generation_requests[-1].generation_id

    release_late_a = Event()
    emitter = _LateGenerationEmitter(generation_a, release_late_a)
    worker = controller.worker
    assert worker is not None
    emitter.chunk.connect(worker.generation_chunk_received)
    emitter.generation_finished.connect(worker.generation_finished)
    emitter.generation_error.connect(worker.generation_error)
    emitter.start()

    try:
        controller.stop_generation()
        qtbot.waitUntil(lambda: not controller.is_processing, timeout=2_000)
        assert [(item.turn_id, item.outcome) for item in terminals] == [
            (1, "cancelled")
        ]

        controller.handle_user_turn(
            AssistantTurnRequest(
                correlation=AssistantTurnCorrelation(generation=2, turn_id=2),
                text="Compare alpha and beta EEG rhythms",
            )
        )
        qtbot.waitUntil(
            lambda: len(generation_requests) == turn_a_generations + 1,
            timeout=2_000,
        )
        generation_b = generation_requests[-1].generation_id
        assert generation_b > generation_a

        before_buffer = controller.current_response
        before_history = deepcopy(controller.history)
        before_tool_count = controller._tool_attempt_session.execution_count

        release_late_a.set()
        qtbot.waitUntil(lambda: not emitter.isRunning(), timeout=2_000)
        qtbot.wait(50)

        assert controller.current_response == before_buffer
        assert controller.history == before_history
        assert controller._tool_attempt_session.execution_count == before_tool_count
        assert controller.pending_interactions.has_pending is False
        assert controller.is_processing is True
        assert controller._turn_orchestrator.host_turn_id == 2
        assert controller._turn_orchestrator.active_generation_id == generation_b
        assert [(item.turn_id, item.outcome) for item in terminals] == [
            (1, "cancelled")
        ]
    finally:
        release_late_a.set()
        emitter.wait(2_000)
        if controller.is_processing:
            controller.stop_generation()
            qtbot.waitUntil(lambda: not controller.is_processing, timeout=2_000)


def test_delayed_duplicate_stop_ack_for_a_cannot_affect_active_or_stopping_b(
    controller: LLMController,
    qtbot,
) -> None:
    """Exercise A/B stop correlation through real QObject/QThread signal routing."""
    controller._sig_dispatch_generation.disconnect()
    generation_requests = []
    controller.sig_generate.connect(generation_requests.append)
    terminals = []
    controller.turn_finished.connect(terminals.append)

    controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
            text="Compare alpha and beta EEG rhythms",
        )
    )
    qtbot.waitUntil(lambda: len(generation_requests) == 1, timeout=2_000)
    generation_a = generation_requests[-1].generation_id

    controller.stop_generation()
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)
    assert [(item.turn_id, item.outcome) for item in terminals] == [(1, "cancelled")]

    controller.handle_user_turn(
        AssistantTurnRequest(
            correlation=AssistantTurnCorrelation(generation=2, turn_id=2),
            text="Explain event-related potentials",
        )
    )
    qtbot.waitUntil(lambda: len(generation_requests) == 2, timeout=2_000)
    generation_b = generation_requests[-1].generation_id
    assert generation_b > generation_a

    stale_ack = AssistantGenerationStopAcknowledgement(
        generation_id=generation_a,
        stopped=True,
    )
    active_release = Event()
    active_emitter = _DelayedStopAcknowledgementEmitter(
        stale_ack,
        active_release,
        count=2,
    )
    active_emitter.acknowledgement.connect(controller._on_generation_stop_finished)
    active_emitter.start()
    delayed_emitters = [(active_emitter, active_release)]

    delayed_b_acks = []
    worker = controller.worker
    assert worker is not None
    worker.generation_stop_finished.disconnect(controller._on_generation_stop_finished)
    worker.generation_stop_finished.connect(delayed_b_acks.append)

    try:
        active_release.set()
        qtbot.waitUntil(lambda: not active_emitter.isRunning(), timeout=2_000)
        qtbot.wait(25)

        assert controller.is_processing is True
        assert controller._turn_orchestrator.host_turn_id == 2
        assert controller._turn_orchestrator.active_generation_id == generation_b
        assert len(terminals) == 1

        controller.stop_generation()
        qtbot.waitUntil(lambda: len(delayed_b_acks) == 1, timeout=2_000)
        assert delayed_b_acks == [
            AssistantGenerationStopAcknowledgement(
                generation_id=generation_b,
                stopped=True,
            )
        ]
        assert controller.is_processing is True

        stopping_release = Event()
        stopping_emitter = _DelayedStopAcknowledgementEmitter(
            stale_ack,
            stopping_release,
            count=2,
        )
        stopping_emitter.acknowledgement.connect(
            controller._on_generation_stop_finished
        )
        stopping_emitter.start()
        delayed_emitters.append((stopping_emitter, stopping_release))
        stopping_release.set()
        qtbot.waitUntil(
            lambda: not stopping_emitter.isRunning(),
            timeout=2_000,
        )
        qtbot.wait(25)

        assert controller.is_processing is True
        assert controller._turn_orchestrator.host_turn_id == 2
        assert controller._turn_orchestrator.active_generation_id == generation_b
        assert [(item.turn_id, item.outcome) for item in terminals] == [
            (1, "cancelled")
        ]

        completion_release = Event()
        completion_emitter = _DelayedStopAcknowledgementEmitter(
            delayed_b_acks[0],
            completion_release,
        )
        completion_emitter.acknowledgement.connect(
            controller._on_generation_stop_finished
        )
        completion_emitter.start()
        delayed_emitters.append((completion_emitter, completion_release))
        completion_release.set()
        qtbot.waitUntil(
            lambda: not completion_emitter.isRunning(),
            timeout=2_000,
        )
        qtbot.waitUntil(lambda: len(terminals) == 2, timeout=2_000)

        assert [(item.turn_id, item.outcome) for item in terminals] == [
            (1, "cancelled"),
            (2, "cancelled"),
        ]
        assert controller.is_processing is False
    finally:
        for emitter, release in delayed_emitters:
            release.set()
            emitter.wait(2_000)
        with suppress(TypeError, RuntimeError):
            worker.generation_stop_finished.disconnect(delayed_b_acks.append)
        with suppress(TypeError, RuntimeError):
            worker.generation_stop_finished.connect(
                controller._on_generation_stop_finished
            )
        if controller.is_processing:
            controller._on_generation_stop_finished(
                AssistantGenerationStopAcknowledgement(
                    generation_id=generation_b,
                    stopped=True,
                )
            )
