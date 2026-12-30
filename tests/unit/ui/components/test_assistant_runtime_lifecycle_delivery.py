"""Delivery-result regression tests for assistant runtime lifecycle commands."""

from __future__ import annotations

from typing import Any, cast

import pytest

from tests.assistant_runtime import local_launch_spec, ready_local_runtime
from tests.unit.ui.components.assistant_lifecycle import (
    RecordingDispatcher,
    RuntimeController,
)
from tests.unit.ui.components.assistant_resolutions import (
    cancelled_confirmation,
    cancelled_handoff,
)
from XBrainLab.llm.agent.response_presentation import (
    AssistantPanelNavigationRequest,
    AssistantPanelTarget,
)
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
)
from XBrainLab.llm.agent.turn import (
    AssistantTurnCorrelation,
    AssistantTurnDeliveryAcknowledgement,
    AssistantTurnDeliveryPhase,
    AssistantTurnTerminal,
)
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffResolution,
    WorkflowUiHandoffResolutionStatus,
)
from XBrainLab.llm.core.config import ActionConfirmation, LLMConfig
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeLaunchResolution,
    AssistantRuntimeLaunchSpec,
)
from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    AssistantRuntimeLifecycle,
    RuntimeActivationStatus,
    RuntimeCommandAdmissionStatus,
)


def _launch_spec(model_id: str) -> AssistantRuntimeLaunchSpec:
    config = LLMConfig(model_name=model_id)
    return local_launch_spec(config, f"Selected {model_id}.")


class _TerminalFallbackController(RuntimeController):
    def __init__(self) -> None:
        super().__init__()
        self.active_turn: AssistantTurnCorrelation | None = None
        self.handoff_resolutions: list[WorkflowUiHandoffResolution] = []

    def on_workflow_ui_handoff_resolved(self, payload: object) -> None:
        assert isinstance(payload, WorkflowUiHandoffResolution)
        self.handoff_resolutions.append(payload)
        if self.active_turn is not None:
            self.turn_finished.emit(
                AssistantTurnTerminal(
                    correlation=self.active_turn,
                    outcome="handoff_failed",
                )
            )
            self.active_turn = None


class _LaunchResolver:
    def resolve(
        self,
        config: LLMConfig,
        *,
        requested_backend_id: str | None = None,
        requested_model_id: str | None = None,
    ) -> AssistantRuntimeLaunchResolution:
        del requested_backend_id
        model_id = requested_model_id or config.model_name
        return AssistantRuntimeLaunchResolution(launch_spec=_launch_spec(model_id))


def _ready_lifecycle(
    dispatcher: RecordingDispatcher, *, controller=None, resolver: object | None = None
) -> tuple[AssistantRuntimeLifecycle, RuntimeController]:
    model_id = "test/local-primary"
    if controller is None:
        controller = RuntimeController()
    lifecycle = AssistantRuntimeLifecycle(
        study=object(),
        controller_factory=lambda _study: controller,
        dispatcher=dispatcher,
        config_loader=lambda: LLMConfig(model_name=model_id),
        resolver=cast(Any, resolver) if resolver is not None else None,
    )
    assert lifecycle.start(launch_spec=_launch_spec(model_id)) is True
    activation_id = lifecycle.expected_activation_id
    assert activation_id is not None
    lifecycle.accept_runtime_snapshot(
        ready_local_runtime(model_id, activation_id=activation_id)
    )
    return lifecycle, controller


@pytest.fixture
def delivery():
    """Always release runtime timers and connections, including rejected commands."""
    dispatcher = RecordingDispatcher()
    lifecycle, controller = _ready_lifecycle(dispatcher)
    yield lifecycle, controller, dispatcher
    lifecycle.close()


def test_direct_snapshot_admits_turn_without_qt_sender_context(
    delivery, monkeypatch
) -> None:
    def unexpected_sender(_self):
        raise AssertionError("Direct snapshot delivery has no Qt signal sender")

    monkeypatch.setattr(AssistantRuntimeLifecycle, "sender", unexpected_sender)
    lifecycle, _controller, dispatcher = delivery
    assert lifecycle.accepts_commands
    assert lifecycle.submit("inspect current state").accepted
    assert len(dispatcher.turn_requests) == 1


@pytest.mark.parametrize(
    "command_name",
    [
        "stop_generation",
        "reset_conversation",
        "on_user_confirmation_resolved",
        "on_workflow_ui_handoff_resolved",
        "execute_debug_tool",
    ],
)
def test_lifecycle_never_accepts_none_delivery(delivery, command_name: str) -> None:
    lifecycle, _controller, dispatcher = delivery
    dispatcher.outcomes[command_name] = None
    if command_name == "stop_generation":
        assert lifecycle.submit("active request").accepted
        result = lifecycle.stop_generation()
    elif command_name == "reset_conversation":
        result = lifecycle.reset_conversation()
    elif command_name == "on_user_confirmation_resolved":
        result = lifecycle.confirm(cancelled_confirmation())
    elif command_name == "on_workflow_ui_handoff_resolved":
        result = lifecycle.resolve_ui_handoff(cancelled_handoff())
    else:
        result = lifecycle.debug("inspect_state", {})

    assert dispatcher.calls[-1] == command_name
    assert result.status is RuntimeCommandAdmissionStatus.REJECTED
    assert "restart" in result.message.lower()


@pytest.mark.parametrize("delivered", [False, None])
def test_rejected_submit_releases_the_reserved_turn(delivery, delivered) -> None:
    lifecycle, _controller, dispatcher = delivery
    dispatcher.outcomes["handle_user_turn"] = delivered

    result = lifecycle.submit("inspect current state")

    assert result.status is RuntimeCommandAdmissionStatus.REJECTED
    assert result.turn_id is None
    assert lifecycle.turn_in_flight is False
    assert dispatcher.submissions == ["inspect current state"]


@pytest.mark.parametrize(
    ("success", "delivered"), [(True, True), (False, True), (True, False), (True, None)]
)
def test_panel_navigation_distinguishes_outcome_from_delivery(
    delivery, success, delivered
):
    lifecycle, _controller, dispatcher = delivery
    admission = lifecycle.submit("Show evaluation")
    dispatcher.outcomes["on_panel_navigation_resolved"] = delivered
    request = AssistantPanelNavigationRequest(
        AssistantPanelTarget.EVALUATION, correlation=admission.correlation
    )
    result = lifecycle.resolve_panel_navigation(request, success=success)
    assert dispatcher.navigation_resolutions == [(request, success)]
    if delivered:
        assert result.accepted
        assert lifecycle.turn_in_flight
    else:
        assert result.status is RuntimeCommandAdmissionStatus.REJECTED


@pytest.mark.parametrize("state", ["uncorrelated", "stale", "finished", "closed"])
def test_panel_navigation_cannot_complete_an_unowned_turn(delivery, state: str) -> None:
    lifecycle, controller, dispatcher = delivery
    admission = lifecycle.submit("Show evaluation")
    correlation = admission.correlation
    assert correlation is not None
    if state == "uncorrelated":
        request_correlation = None
    elif state == "stale":
        request_correlation = AssistantTurnCorrelation(
            generation=correlation.generation, turn_id=correlation.turn_id + 1
        )
    else:
        request_correlation = correlation
        if state == "finished":
            controller.turn_finished.emit(
                AssistantTurnTerminal(correlation=correlation, outcome="completed")
            )
            assert lifecycle.submit("A newer request").accepted
        else:
            assert lifecycle.close()
    request = AssistantPanelNavigationRequest(
        AssistantPanelTarget.EVALUATION, correlation=request_correlation
    )

    result = lifecycle.resolve_panel_navigation(request, success=True)

    assert not result.accepted
    assert dispatcher.navigation_resolutions == []


def test_submit_preserves_each_natural_request_without_host_scope_routing(
    delivery,
) -> None:
    lifecycle, controller, dispatcher = delivery

    single = lifecycle.submit("Explain the current workflow status.")

    assert single.accepted is True
    [single_request] = dispatcher.turn_requests
    controller.turn_finished.emit(
        AssistantTurnTerminal(
            correlation=single_request.correlation,
            outcome="completed",
        )
    )

    guided = lifecycle.submit("Load this EEG file, preprocess it, and create epochs.")

    assert guided.accepted is True
    guided_request = dispatcher.turn_requests[-1]
    assert (
        guided_request.text == "Load this EEG file, preprocess it, and create epochs."
    )


def test_submit_leaves_natural_request_meaning_to_the_model(delivery) -> None:
    lifecycle, _controller, dispatcher = delivery

    result = lifecycle.submit("Load the data but not preprocess it.")

    assert result.accepted is True
    [request] = dispatcher.turn_requests
    assert request.text == "Load the data but not preprocess it."


def test_delivery_error_releases_only_its_correlated_turn(delivery) -> None:
    lifecycle, controller, dispatcher = delivery
    terminals: list[AssistantTurnTerminal] = []
    lifecycle.turn_finished.connect(terminals.append)

    first = lifecycle.submit("first request")
    first_correlation = first.correlation
    assert first_correlation is not None
    dispatcher.turn_delivery_acknowledged.emit(
        AssistantTurnDeliveryAcknowledgement(
            correlation=first_correlation,
            phase=AssistantTurnDeliveryPhase.ERROR,
            message="queued controller setup failed",
        )
    )

    assert lifecycle.turn_in_flight is False
    assert [terminal.outcome for terminal in terminals] == ["delivery_error"]

    second = lifecycle.submit("second request")
    second_correlation = second.correlation
    assert second_correlation is not None
    dispatcher.turn_delivery_acknowledged.emit(
        AssistantTurnDeliveryAcknowledgement(
            correlation=first_correlation,
            phase=AssistantTurnDeliveryPhase.ERROR,
            message="late duplicate",
        )
    )
    dispatcher.turn_delivery_acknowledged.emit(
        AssistantTurnDeliveryAcknowledgement(
            correlation=second_correlation,
            phase=AssistantTurnDeliveryPhase.ACCEPTED,
        )
    )

    assert lifecycle.turn_in_flight is True
    assert len(terminals) == 1

    controller.turn_finished.emit(
        AssistantTurnTerminal(
            correlation=second_correlation,
            outcome="completed",
        )
    )
    assert lifecycle.turn_in_flight is False
    assert [terminal.outcome for terminal in terminals] == [
        "delivery_error",
        "completed",
    ]


def test_terminal_before_delivery_ack_is_not_reported_as_stale(
    delivery,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lifecycle, controller, dispatcher = delivery

    admission = lifecycle.submit("request resolved synchronously")
    correlation = admission.correlation
    assert correlation is not None
    controller.turn_finished.emit(
        AssistantTurnTerminal(
            correlation=correlation,
            outcome="blocked",
        )
    )

    with caplog.at_level("WARNING"):
        dispatcher.turn_delivery_acknowledged.emit(
            AssistantTurnDeliveryAcknowledgement(
                correlation=correlation,
                phase=AssistantTurnDeliveryPhase.ACCEPTED,
            )
        )

    assert lifecycle.turn_in_flight is False
    assert "Ignored stale assistant turn delivery" not in caplog.text


def test_delivery_timeout_fences_retry_until_correlated_terminal(
    delivery, qtbot
) -> None:
    lifecycle, controller, dispatcher = delivery
    terminals: list[AssistantTurnTerminal] = []
    lifecycle.turn_finished.connect(terminals.append)

    lifecycle._turn_delivery_timeout_ms = 10
    admission = lifecycle.submit("request with a lost delivery acknowledgement")
    correlation = admission.correlation
    assert correlation is not None

    qtbot.waitUntil(lambda: "stop_generation" in dispatcher.calls, timeout=1000)

    assert lifecycle.turn_in_flight is True
    assert lifecycle._stop_requested_for == correlation
    assert terminals == []
    assert dispatcher.calls[-1] == "stop_generation"
    retry = lifecycle.submit("do not execute this duplicate request")
    assert retry.status is RuntimeCommandAdmissionStatus.BUSY

    controller.turn_finished.emit(
        AssistantTurnTerminal(
            correlation=correlation,
            outcome="cancelled",
        )
    )

    assert lifecycle.turn_in_flight is False
    assert terminals == [
        AssistantTurnTerminal(correlation=correlation, outcome="delivery_timeout")
    ]
    assert lifecycle.submit("new request after terminal").accepted is True


def test_async_close_disarms_delivery_watchdog_until_shutdown_terminal(
    delivery,
) -> None:
    lifecycle, _controller, dispatcher = delivery
    terminals: list[AssistantTurnTerminal] = []
    lifecycle.turn_finished.connect(terminals.append)
    dispatcher.close = lambda: False

    admission = lifecycle.submit("request still waiting for delivery acknowledgement")
    correlation = admission.correlation
    assert correlation is not None
    assert lifecycle._turn_delivery_watchdog.isActive()

    assert lifecycle.close() is False
    assert not lifecycle._turn_delivery_watchdog.isActive()
    lifecycle._turn_delivery_watchdog.timeout.emit()
    assert "stop_generation" not in dispatcher.calls

    assert lifecycle.turn_in_flight is True
    assert terminals == []

    dispatcher.cleanup_finished.emit(True, "")

    assert lifecycle.turn_in_flight is False
    assert terminals == [
        AssistantTurnTerminal(
            correlation=correlation,
            outcome="shutdown_cancelled",
        )
    ]


def test_rejected_confirmation_delivery_preserves_pending_interaction(delivery) -> None:
    lifecycle, controller, dispatcher = delivery
    resolution = cancelled_confirmation()
    controller.pending_confirmation_id = resolution.request_id
    dispatcher.outcomes["on_user_confirmation_resolved"] = False

    result = lifecycle.confirm(resolution)

    assert result.status is RuntimeCommandAdmissionStatus.REJECTED
    assert controller.pending_confirmation_id == resolution.request_id
    assert "restart" in result.message.lower()


def test_rejected_terminal_handoff_delivery_finalizes_one_correlated_turn() -> None:
    dispatcher = RecordingDispatcher()
    controller = _TerminalFallbackController()
    lifecycle, _ = _ready_lifecycle(dispatcher, controller=controller)
    admitted = lifecycle.submit("open epoch settings")
    assert admitted.turn_id is not None
    controller.active_turn = admitted.correlation
    dispatcher.outcomes["on_workflow_ui_handoff_resolved"] = False
    resolution = cancelled_handoff()

    result = lifecycle.resolve_ui_handoff(resolution)

    assert result.status is RuntimeCommandAdmissionStatus.ACCEPTED
    assert result.turn_id == admitted.turn_id
    assert lifecycle.turn_in_flight is False
    assert len(controller.handoff_resolutions) == 1
    failed = controller.handoff_resolutions[0]
    assert failed.request_id == resolution.request_id
    assert failed.status is WorkflowUiHandoffResolutionStatus.FAILED


@pytest.mark.parametrize("delivery_result", [False, None])
def test_start_rolls_back_when_initial_command_delivery_is_rejected(
    delivery_result: bool | None,
) -> None:
    dispatcher = RecordingDispatcher()
    dispatcher.outcomes["initialize"] = delivery_result
    controller = RuntimeController()
    lifecycle = AssistantRuntimeLifecycle(
        study=object(),
        controller_factory=lambda _study: controller,
        dispatcher=dispatcher,
    )

    assert lifecycle.start(launch_spec=_launch_spec("test/local-primary")) is False
    assert lifecycle.initialized is False
    assert lifecycle.controller is None
    assert controller.closed is True
    assert lifecycle.current.phase is AssistantRuntimePhase.FAILED


def test_rejected_model_switch_enters_observable_recovery_state() -> None:
    dispatcher = RecordingDispatcher()
    lifecycle, _controller = _ready_lifecycle(
        dispatcher,
        resolver=_LaunchResolver(),
    )
    dispatcher.outcomes["set_model"] = None

    result = lifecycle.activate(LLMConfig(model_name="test/local-secondary"))

    assert result.status is RuntimeActivationStatus.UNAVAILABLE
    assert lifecycle.current.phase is AssistantRuntimePhase.FAILED
    assert lifecycle.current.initialized is True
    assert lifecycle.current.model_id == "test/local-primary"
    assert lifecycle.expected_activation_id is None
    assert "restart" in result.message.lower()


def test_debug_dispatch_reserves_and_reports_exact_turn_correlation(delivery) -> None:
    lifecycle, _controller, dispatcher = delivery

    result = lifecycle.debug("inspect_state", {}, generation=37)

    assert result.status is RuntimeCommandAdmissionStatus.ACCEPTED
    assert result.generation == 37
    assert result.turn_id is not None
    assert lifecycle.turn_in_flight is True
    assert dispatcher.calls[-1] == "execute_debug_tool"
    [request] = dispatcher.debug_requests
    assert request.correlation == result.correlation
    assert request.tool_name == "inspect_state"
    assert request.to_params() == {}

    second = lifecycle.debug("inspect_state", {}, generation=38)

    assert second.status is RuntimeCommandAdmissionStatus.BUSY
    assert dispatcher.calls.count("execute_debug_tool") == 1


def test_same_model_uses_saved_confirmation_for_next_turn_only():
    dispatcher = RecordingDispatcher()
    lifecycle, controller = _ready_lifecycle(dispatcher, resolver=_LaunchResolver())
    try:
        config = lifecycle.load_config()
        config.action_confirmation = ActionConfirmation.NEVER
        lifecycle.activate(config)
        assert lifecycle.submit("Start training.").accepted
        config.action_confirmation = ActionConfirmation.ALWAYS
        lifecycle.activate(config)
        [first] = dispatcher.turn_requests
        assert first.action_confirmation is ActionConfirmation.NEVER
        controller.turn_finished.emit(
            AssistantTurnTerminal(first.correlation, "completed")
        )
        assert lifecycle.submit("Open the import wizard.").accepted
        assert (
            dispatcher.turn_requests[1].action_confirmation is ActionConfirmation.ALWAYS
        )
    finally:
        lifecycle.close()


def test_busy_switch_does_not_change_next_turn_confirmation():
    dispatcher = RecordingDispatcher()
    lifecycle, controller = _ready_lifecycle(dispatcher, resolver=_LaunchResolver())
    try:
        assert lifecycle.submit("Open settings.").accepted
        [first] = dispatcher.turn_requests
        other = LLMConfig(
            model_name="test/other", action_confirmation=ActionConfirmation.NEVER
        )
        lifecycle.activate(other)
        controller.turn_finished.emit(
            AssistantTurnTerminal(first.correlation, "completed")
        )
        assert lifecycle.submit("Start training.").accepted
        assert (
            dispatcher.turn_requests[1].action_confirmation is first.action_confirmation
        )
        assert first.action_confirmation is not ActionConfirmation.NEVER
    finally:
        lifecycle.close()
