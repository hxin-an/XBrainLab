"""Behavioral tests for AgentManager's UI-facing lifecycle contracts."""

from __future__ import annotations

import gc
import json
from dataclasses import replace
from itertools import count
from threading import Thread
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import DEFAULT, Mock, call, create_autospec, patch
from weakref import ref

import pytest
from PyQt6 import sip
from PyQt6.QtCore import (
    QObject,
    QSignalBlocker,
    Qt,
    QThread,
    QTimer,
    pyqtSlot,
)
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import (
    QAbstractButton,
    QDockWidget,
    QMainWindow,
    QStackedWidget,
    QTabWidget,
    QWidget,
)

from tests.assistant_runtime import ready_local_runtime
from tests.integration.agent.runtime_workflow_support import (
    acknowledge_generation,
    emit_runtime_ready,
    local_test_launch_spec,
)
from tests.unit.ui.chat.support import AssistantWindow, ControllerSignals, admit_turn
from tests.unit.ui.components.assistant_resolutions import reset_request
from tests.unit.ui.panel_support import forbid_calls
from tests.unit.ui.publication_support import training_states
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    CommandName,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.state import (
    ActiveDatasetSnapshot,
    ApplicationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingLifecycleEvent,
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.observer import ObserverDeliveryStatus
from XBrainLab.chat_contract import CHAT_HISTORY_LIVE_WINDOW_ROWS
from XBrainLab.llm.agent.assistant_activity import (
    AssistantAttentionKind,
    AssistantDecisionOwner,
    AssistantTurnActivity,
    AssistantTurnActivityPhase,
)
from XBrainLab.llm.agent.confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationResolution,
    AgentConfirmationResolutionStatus,
)
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.response_presentation import (
    AssistantPanelNavigationRequest,
    AssistantPanelTarget,
    AssistantResponseKind,
    AssistantResponsePresentation,
)
from XBrainLab.llm.agent.runtime_state import (
    AssistantRuntimePhase,
    AssistantRuntimeSnapshot,
)
from XBrainLab.llm.agent.turn import (
    AssistantTurnCorrelation,
    AssistantTurnTerminal,
)
from XBrainLab.llm.agent.ui_handoff import (
    WorkflowUiHandoffRequest,
    WorkflowUiHandoffResolution,
    WorkflowUiHandoffResolutionStatus,
)
from XBrainLab.llm.agent.worker import AgentWorker
from XBrainLab.llm.core.config import LLMConfig, _LocalBackendStatus
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeSelectionFailure,
    AssistantRuntimeSelectionFailureCode,
)
from XBrainLab.llm.tools.result_contract import ToolCommandResult
from XBrainLab.ui.chat.controller import (
    ChatMessagePresentationKind,
)
from XBrainLab.ui.chat.message_bubble import MessageBubble
from XBrainLab.ui.chat.panel import ChatPanel
from XBrainLab.ui.chat.presentation import (
    ChatTurnCancelability,
    ChatTurnPresentationPhase,
)
from XBrainLab.ui.chat.turn_state import AssistantUiTurnPhase
from XBrainLab.ui.components.agent_manager import AgentManager
from XBrainLab.ui.components.assistant_runtime_lifecycle import (
    AssistantRuntimeLifecycle,
    AssistantRuntimeLifecycleState,
    RuntimeActivationResult,
    RuntimeActivationStatus,
    RuntimeCommandAdmissionResult,
    RuntimeCommandAdmissionStatus,
)
from XBrainLab.ui.components.assistant_status_projection import (
    build_assistant_status_projection,
)

PRUNE_NOTICE = (
    "Older messages were removed from this view to keep the conversation responsive."
)
DELIVERY_FAILURE = (
    "The assistant could not accept this request. Restart the assistant "
    "runtime and try again."
)
MISSING_MODEL_NOTICE = (
    "Assistant unavailable: The selected local model is missing from "
    "the model cache. Open assistant settings to install or select a model."
)


def _handoff_resolution(
    request: WorkflowUiHandoffRequest,
    status: WorkflowUiHandoffResolutionStatus,
) -> WorkflowUiHandoffResolution:
    return WorkflowUiHandoffResolution.for_request(
        request,
        status=status,
        message="Dialog outcome",
    )


def _install_handoff(manager, resolution):
    host = manager._workflow_ui_handoff_host
    host.opened = []

    def open_dialog(request, *, on_terminal):
        host.opened.append((request, on_terminal))
        return resolution

    host.open = open_dialog


def _waiting_handoff(agent_mgr, status, *, fields=(), stale=False):
    request = WorkflowUiHandoffRequest.for_decision(
        "create_epoch",
        tool_name="create_epochs" if fields else "",
        decision_fields=fields,
    )
    result_request = (
        WorkflowUiHandoffRequest.for_decision("create_epoch") if stale else request
    )
    resolution = _handoff_resolution(result_request, status)
    _install_handoff(agent_mgr, resolution)
    correlation = admit_turn(agent_mgr._assistant_turn_state)
    agent_mgr.on_assistant_activity_changed(
        AssistantTurnActivity(
            AssistantTurnActivityPhase.WAITING_FOR_DECISION,
            command_name=request.tool_name,
            request_id=request.request_id,
            turn_id=correlation.turn_id,
            generation=correlation.generation,
            decision_owner=AssistantDecisionOwner.GUI_DIALOG,
        )
    )
    if agent_mgr.chat_panel is not None:
        assert agent_mgr.chat_panel.notice_label.text() == ""
    return request, resolution


@pytest.fixture
def main_window(qtbot):
    window = AssistantWindow()
    qtbot.addWidget(window)
    return window


@pytest.fixture
def settings_dialog(monkeypatch):
    from XBrainLab.ui.dialogs.model_settings_dialog import ModelSettingsDialog

    choice = SimpleNamespace(accepted=True, dialogs=[], selection=None)

    def finish(dialog):
        choice.dialogs.append(dialog)
        if choice.accepted and choice.selection is not None:
            assert choice.selection.save_to_file()
        dialog.done(int(choice.accepted))
        return dialog.result()

    monkeypatch.setattr(ModelSettingsDialog, "exec", finish)
    return choice


@pytest.fixture(autouse=True)
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "assistant.json"
    monkeypatch.setattr(
        LLMConfig, "_default_settings_path", staticmethod(lambda: str(path))
    )
    path.write_text(
        '{"local": {"runtime_notice_acknowledged": true}}', encoding="utf-8"
    )
    return path


@pytest.fixture
def backend_check(monkeypatch):
    """Keep the resolver and saved settings real without requiring a model cache."""
    inspect = create_autospec(
        LLMConfig.inspect_local_backend,
        return_value=_LocalBackendStatus(True, "Local runtime ready."),
    )
    monkeypatch.setattr(LLMConfig, "inspect_local_backend", inspect)
    return inspect


@pytest.fixture
def idle_mgr(main_window):
    """Drive runtime admission through typed Qt commands without an inference thread."""
    from tests.unit.ui.components.assistant_lifecycle import RecordingDispatcher

    class Controller(ControllerSignals):
        def close(self):
            return True

    study = Study()
    runtime = AssistantRuntimeLifecycle(
        study,
        controller_factory=lambda owner: Controller(),
        dispatcher_factory=RecordingDispatcher,
    )
    manager = AgentManager(main_window, study, runtime_lifecycle=runtime)
    try:
        yield manager
    finally:
        assert manager.close()
        manager.application_service.close()


def _start_runtime(manager, *, ready=True):
    runtime = manager.assistant_runtime
    spec = local_test_launch_spec()
    assert runtime.start(launch_spec=spec)
    if ready:
        runtime.accept_runtime_snapshot(
            ready_local_runtime(
                spec.model_id, activation_id=runtime.expected_activation_id
            )
        )
        assert runtime.accepts_commands
    return runtime


@pytest.fixture
def agent_mgr(idle_mgr):
    _start_runtime(idle_mgr)
    return idle_mgr


@pytest.fixture
def dispatched(agent_mgr, ready_panel):
    return agent_mgr, agent_mgr.assistant_runtime.dispatcher


@pytest.fixture
def standalone_panel(idle_mgr, qtbot):
    """Keep chat rendering live without connecting transcript history signals."""
    panel = ChatPanel()
    qtbot.addWidget(panel)
    idle_mgr.chat_panel = panel
    return panel


@pytest.fixture
def status_panel(standalone_panel):
    panel = standalone_panel
    with patch.object(
        panel, "set_product_status", wraps=panel.set_product_status
    ) as render:
        yield render


@pytest.fixture
def ready_panel(agent_mgr):
    agent_mgr.init_ui()
    panel = agent_mgr.chat_panel
    panel.set_runtime_state("ready")
    return panel


@pytest.fixture
def local_manager(main_window):
    manager = AgentManager(main_window, Study())
    manager.init_ui()
    try:
        yield manager
    finally:
        assert manager.close()
        manager.application_service.close()


def _activity(manager, turn, phase):
    manager.on_assistant_activity_changed(
        AssistantTurnActivity(
            phase,
            turn_id=turn.turn_id,
            generation=turn.generation,
            command_name="create_epoch"
            if phase is AssistantTurnActivityPhase.RUNNING_COMMAND
            else "",
        )
    )


def _responses(kind, persisted, label, *texts, ambient=None):
    for text in texts:
        yield kind, persisted, label, text, None
    if ambient is not None:
        yield (
            kind,
            persisted,
            label,
            "Persist this response using only its own typed kind.",
            ambient,
        )


def _visible_notices(panel):
    messages = []
    show = panel.show_notice

    def record(*args, **kwargs):
        show(*args, **kwargs)
        messages.append(panel.notice_label.text())

    panel.show_notice = record
    return messages


def _training_start_result(running, generation):
    return ToolCommandResult(
        ok=True,
        tool_name="start_training",
        command_name="train",
        message="Training started.",
        state=running.to_dict(),
        diagnostics={"training_handoff_generation": generation},
        changed_state={"training_changed": True},
    )


def _status_publication(state, *, generation=4, revision=8):
    return ApplicationViewPublication(
        generation=generation,
        revision=revision,
        state=state,
        capabilities=build_capability_policy(state),
    )


class TestAgentManagerInit:
    def test_subprocesses_remain_owned_until_controller_release(self, idle_mgr, qtbot):
        from tests.qt_lifecycle import close_controller_and_wait

        runtime = idle_mgr.assistant_runtime
        rag = SimpleNamespace(has_active_process=True, close=lambda: True)
        controller = LLMController(Study(), rag_lifecycle=cast(Any, rag))
        runtime._controller = controller
        worker = controller.worker
        assert worker is not None
        try:
            assert idle_mgr.assistant_owned_subprocess_count() == 1
            worker.engine = cast(Any, SimpleNamespace(is_alive=True))
            assert idle_mgr.assistant_owned_subprocess_count() == 2
            rag.has_active_process = False
            assert idle_mgr.assistant_owned_subprocess_count() == 1
        finally:
            worker.engine = None
            close_controller_and_wait(controller, qtbot)
        assert idle_mgr.assistant_owned_subprocess_count() == 0
        runtime._controller = None
        assert idle_mgr.assistant_owned_subprocess_count() == 0

    @pytest.mark.parametrize("command", ["restart", "deactivate"])
    def test_runtime_owns_lifecycle_requests(self, agent_mgr, command, backend_check):
        runtime = agent_mgr.assistant_runtime
        previous = runtime.dispatcher
        restarted = QSignalSpy(runtime.restart_started)
        disabled = QSignalSpy(agent_mgr.assistant_deactivation_finished)
        config = runtime.load_config()
        config.max_new_tokens = 257
        if command == "restart":
            result = agent_mgr.request_assistant_restart()
            assert len(restarted) == 1 and not disabled
            (launch,) = runtime.dispatcher.launch_specs
            assert launch.model_id == config.model_name
            assert runtime.current.phase is AssistantRuntimePhase.LOADING
        else:
            result = agent_mgr.request_assistant_deactivation(config)
            assert list(disabled) == [[True, "Assistant disabled."]]
            assert not restarted and not runtime.dispatcher.launch_specs
            assert not config.local_model_enabled
            assert runtime.load_config() == config
        assert previous.closed and runtime.dispatcher is not previous
        assert result == RuntimeCommandAdmissionResult(
            command, RuntimeCommandAdmissionStatus.ACCEPTED
        )

    @pytest.mark.parametrize(
        "state",
        [
            "ready",
            "retired",
            "destroyed",
            "retired_destroyed",
            "restarting",
            "cleanup_failed",
        ],
    )
    def test_queued_controller_signals_require_a_live_ready_source(
        self, agent_mgr, qtbot, monkeypatch, state
    ):
        # Calling the real sender() on old code could crash the whole process.
        sender_queries = []
        monkeypatch.setattr(agent_mgr, "sender", lambda: sender_queries.append(True))
        runtime = agent_mgr._assistant_runtime
        controller = runtime.controller
        target = AssistantPanelNavigationRequest(target=AssistantPanelTarget.DATASET)
        events = [
            (
                controller.response_presentation_ready,
                "_handle_response_presentation",
                (object(),),
            ),
            (controller.status_update, "on_agent_status_update", ("Ready",)),
            (controller.activity_changed, "on_assistant_activity_changed", (object(),)),
            (
                controller.confirmation_requested,
                "_show_action_confirmation",
                (object(),),
            ),
            (
                controller.panel_navigation_requested,
                "handle_panel_navigation",
                (target,),
            ),
            (
                controller.workflow_ui_handoff_requested,
                "handle_workflow_ui_handoff",
                (object(),),
            ),
            (
                controller.application_command_started,
                "_on_application_command_started",
                (),
            ),
            (
                controller.application_command_completed,
                "_on_application_command_completed",
                (object(),),
            ),
        ]
        received = []

        def observe(handler):
            def record(*args):
                received.append((handler, args, QThread.currentThread()))

            return record

        for _, handler, _ in events:
            monkeypatch.setattr(agent_mgr, handler, observe(handler))

        def worker():
            for signal, _, args in events:
                signal.emit(*args)

        producer = Thread(target=worker)
        producer.start()
        producer.join(timeout=2)
        assert not producer.is_alive()
        assert not received
        if state in {"retired", "retired_destroyed"}:
            runtime._controller = ControllerSignals()
        if state in {"destroyed", "retired_destroyed"}:
            sip.delete(controller)
        runtime._initialized = state != "cleanup_failed"
        runtime._restart_in_progress = state == "restarting"
        drained = []
        QTimer.singleShot(0, lambda: drained.append(True))
        qtbot.waitUntil(lambda: bool(drained))
        expected = [(handler, args, agent_mgr.thread()) for _, handler, args in events]
        assert received == (expected if state == "ready" else [])
        assert not sender_queries

    def test_live_controller_releases_destroyed_manager(self, qtbot):
        window = QMainWindow()
        qtbot.addWidget(window)
        controller = ControllerSignals()
        manager = AgentManager(window, Study())
        manager._wire_assistant_controller(controller)
        manager_ref = ref(manager)
        sip.delete(manager)
        del manager
        gc.collect()
        assert manager_ref() is None
        assert controller.receivers(controller.application_command_started) == 0

    def test_restart_started_clears_only_assistant_after_turn_terminal(
        self, local_manager
    ):
        manager = local_manager
        manager.chat_controller.add_user_message("Import EEG data.")
        correlation = admit_turn(manager._assistant_turn_state)
        before = manager.application_service.get_view_publication()
        manager._on_assistant_turn_finished(
            AssistantTurnTerminal(correlation=correlation, outcome="restart_cancelled")
        )
        manager._assistant_runtime.restart_started.emit()
        assert not manager.chat_controller.messages
        assert manager._assistant_turn_state.phase is AssistantUiTurnPhase.IDLE
        after = manager.application_service.get_view_publication()
        assert after.state == before.state
        assert after.generation == before.generation
        next_correlation = admit_turn(manager._assistant_turn_state, turn_id=2)
        assert next_correlation.generation > correlation.generation

    @pytest.mark.parametrize("succeeded", [False, True])
    def test_runtime_deactivation_signal_preserves_workflow_and_updates_transcript(
        self, local_manager, succeeded
    ):
        manager = local_manager
        manager.chat_controller.add_user_message("Inspect the current dataset.")
        before = manager.application_service.get_view_publication()
        completed = []
        manager.assistant_deactivation_finished.connect(
            lambda ok, message: completed.append((ok, message))
        )
        manager.assistant_runtime.deactivation_finished.emit(
            succeeded, "Deactivation result."
        )

        assert completed == [(succeeded, "Deactivation result.")]
        messages = manager.chat_controller.messages
        assert len(messages) == (0 if succeeded else 1)
        if not succeeded:
            assert messages[0]["content"] == "Inspect the current dataset."
        after = manager.application_service.get_view_publication()
        assert after.generation == before.generation
        assert after.state == before.state

    def test_not_initialized_by_default(self, idle_mgr):
        assert not idle_mgr.agent_initialized


class TestAgentManagerMethods:
    def test_refresh_failure_preserves_visible_tooltip_with_real_panel(
        self, agent_mgr, standalone_panel
    ):
        panel = standalone_panel
        statuses: list[str] = []
        agent_mgr.status_message_received.connect(statuses.append)
        with patch.object(
            agent_mgr.application_service,
            "get_view_publication",
            side_effect=RuntimeError("private backend diagnostic"),
        ):
            agent_mgr.refresh_backend_status()
        assert panel.empty_state_widget.toolTip() == (
            "Workflow: checking\nSetup: checking\n\n"
            "Workflow status could not be refreshed. Try again."
        )
        assert statuses == ["Workflow status unavailable · Try again"]
        assert agent_mgr.assistant_status_projection is None

    def test_backend_publication_events_ignore_only_old_or_equal_revisions(
        self,
        agent_mgr,
        status_panel,
    ):
        state = ApplicationStateSnapshot.empty()
        first = _status_publication(state)
        stale = replace(
            _status_publication(replace(state, state_reliable=False), revision=9),
            verified=False,
            stale=True,
            refresh_error="state refresh failed",
        )

        assert agent_mgr._application_publication_coordinator.deliver(first) is True
        status_panel.reset_mock()
        assert agent_mgr._application_publication_coordinator.deliver(first) is True
        assert not status_panel.called

        assert agent_mgr._application_publication_coordinator.deliver(stale) is True

        assert agent_mgr.assistant_status_projection.publication_revision == 9
        assert agent_mgr.assistant_status_projection.usable is False
        assert status_panel.call_count == 1

    def test_malformed_backend_publication_returns_false(self, agent_mgr):
        assert agent_mgr._application_publication_coordinator.deliver(object()) is False

    def test_pull_and_push_of_one_publication_render_exactly_once(
        self,
        agent_mgr,
        status_panel,
    ):
        state = ApplicationStateSnapshot.empty()
        first = _status_publication(state)
        second = replace(first, generation=5, revision=9)

        with patch.object(
            agent_mgr.application_service,
            "get_view_publication",
            side_effect=[first, second],
        ):
            agent_mgr._application_publication_coordinator.deliver(first)
            agent_mgr.refresh_backend_status()
            assert status_panel.call_count == 1
            status_panel.reset_mock()
            agent_mgr.refresh_backend_status()
            agent_mgr._application_publication_coordinator.deliver(second)
            assert status_panel.call_count == 1
        assert (
            agent_mgr.assistant_status_projection.publication_revision
            == second.revision
        )

    @pytest.fixture
    def publication_retry(self, agent_mgr):
        publication = _status_publication(ApplicationStateSnapshot.empty())
        coordinator = agent_mgr._application_publication_coordinator
        coordinator._render_status = Mock(wraps=coordinator._render_status)
        publisher = agent_mgr.application_service._view_event_publisher
        yield coordinator, publication
        assert not publisher.has_delivered_revision(publication.revision)

    def test_failed_publication_render_can_retry_the_same_revision(
        self,
        agent_mgr,
        publication_retry,
        status_panel,
    ):
        coordinator, publication = publication_retry
        render = status_panel
        render.side_effect = [RuntimeError("transient render failure"), DEFAULT]
        with pytest.raises(RuntimeError, match="transient render failure"):
            coordinator.deliver(publication)

        assert agent_mgr.assistant_status_projection is None
        assert coordinator.deliver(publication) is True
        projection = agent_mgr.assistant_status_projection
        assert projection is not None
        assert projection.publication_revision == 8
        assert coordinator._render_status.call_count == render.call_count == 2
        assert render.call_args_list[0] == render.call_args_list[1]

    @pytest.fixture
    def pending_publication(self, agent_mgr, publication_retry):
        coordinator, publication = publication_retry
        assert agent_mgr.chat_panel is None
        assert coordinator.deliver(publication) is False
        assert agent_mgr.assistant_status_projection is None
        publisher = agent_mgr.application_service._view_event_publisher
        assert not publisher.has_delivered_revision(publication.revision)
        return coordinator, publication

    @pytest.mark.parametrize(
        "replace_pending", [False, True], ids=["bounded-backoff", "coalesced"]
    )
    def test_publication_retry_delivers_latest_revision_when_panel_appears(
        self, agent_mgr, pending_publication, qtbot, replace_pending
    ):
        coordinator, first = pending_publication
        render = coordinator._render_status
        if replace_pending:
            assert (
                coordinator.deliver(replace(first, generation=5, revision=9)) is False
            )
            expected = [8, 9, 9]
        else:
            qtbot.waitUntil(lambda: render.call_count == 4, timeout=1_000)
            qtbot.wait(100)
            assert render.call_count == 4
            assert agent_mgr.assistant_status_projection is None
            expected = [8] * 5

        agent_mgr.chat_panel = ChatPanel()
        qtbot.addWidget(agent_mgr.chat_panel)
        qtbot.waitUntil(
            lambda: agent_mgr.assistant_status_projection is not None,
            timeout=1000 if replace_pending else 2000,
        )
        assert [
            entry.args[0].publication_revision for entry in render.call_args_list
        ] == expected
        assert (
            agent_mgr.assistant_status_projection.publication_revision == expected[-1]
        )
        assert coordinator._pending_publication is None

    def test_close_cancels_pending_publication_retry(
        self, agent_mgr, qtbot, pending_publication
    ):
        coordinator, publication = pending_publication
        agent_mgr.close()
        qtbot.wait(100)
        (rendered,) = coordinator._render_status.call_args_list
        assert rendered.args[0].publication_revision == publication.revision

    @pytest.mark.parametrize("entry", ["submit", "stale", "debug"])
    def test_correlated_ui_admission(self, dispatched, entry):
        manager, dispatcher = dispatched
        panel = manager.chat_panel
        expected = AssistantTurnCorrelation(generation=1, turn_id=1)
        if entry == "debug":
            manager._handle_debug_tool_requested("inspect_state", {"scope": "dataset"})
            (request,) = dispatcher.debug_requests
            assert request.tool_name == "inspect_state"
            assert dict(request.params) == {"scope": "dataset"}
            assert not request.confirmed and not request.authorization_text
        else:
            text = "hello" if entry == "submit" else "runtime-owned admission"
            if entry == "stale":
                panel.input_field.setText(text)
                manager.chat_controller.set_processing(True)
            result = manager.handle_user_input(text)
            assert result.accepted and result.correlation == expected
            (request,) = dispatcher.turn_requests
            assert request.text == text
            assert manager.chat_controller.messages == [
                {"role": "user", "content": text}
            ]
            assert not panel.input_field.text()
        assert manager._assistant_turn_state.lease == request.correlation == expected

    def test_controller_wiring_fails_fast_when_core_signals_are_missing(
        self,
        agent_mgr,
    ):
        incomplete_controller = QObject()

        with pytest.raises(TypeError, match="core signal contract"):
            agent_mgr._wire_assistant_controller(incomplete_controller)

    def test_default_controller_factory_closes_incomplete_product_controller(
        self,
        agent_mgr,
    ):
        class Incomplete(ControllerSignals):
            workflow_ui_handoff_requested = None
            closed = False

            def close(self):
                assert not self.closed
                self.closed = True

        controller = Incomplete()
        with (
            patch(
                "XBrainLab.ui.components.agent_manager.LLMController",
                return_value=controller,
            ),
            pytest.raises(TypeError, match="workflow_ui_handoff_requested"),
        ):
            agent_mgr._create_assistant_controller(object())
        assert controller.closed

    @pytest.mark.parametrize(
        ("status", "reason", "phase", "expected_notice"),
        [
            (
                RuntimeCommandAdmissionStatus.REJECTED,
                "Assistant runtime is shutting down.",
                AssistantRuntimePhase.READY,
                None,
            ),
            (
                RuntimeCommandAdmissionStatus.REJECTED,
                "Assistant runtime is loading.",
                AssistantRuntimePhase.LOADING,
                None,
            ),
            (
                RuntimeCommandAdmissionStatus.BUSY,
                "The assistant is still processing the previous request.",
                AssistantRuntimePhase.READY,
                None,
            ),
            (
                None,
                "",
                AssistantRuntimePhase.READY,
                "The assistant could not accept this request. Try again.",
            ),
            (
                RuntimeCommandAdmissionStatus.ACCEPTED,
                "",
                AssistantRuntimePhase.READY,
                "The assistant could not correlate this request. Try again.",
            ),
        ],
        ids=("shutting-down", "loading", "busy", "invalid", "missing-correlation"),
    )
    def test_unadmitted_full_history_is_byte_stable_and_does_not_rebuild_ui(
        self,
        idle_mgr,
        standalone_panel,
        status,
        reason,
        phase,
        expected_notice,
    ) -> None:
        admission = (
            RuntimeCommandAdmissionResult(
                command_name="submit", status=status, message=reason
            )
            if status is not None
            else None
        )
        runtime = _start_runtime(idle_mgr, ready=phase is AssistantRuntimePhase.READY)
        assert runtime.current.phase is phase
        controller = idle_mgr.chat_controller
        for index in range(499):
            controller.add_user_message(f"History row {index}")
        controller.add_agent_message("Keep this visible response.")

        def serialized():
            return json.dumps(
                controller.get_history(), ensure_ascii=False, separators=(",", ":")
            )

        serialized_before = serialized()
        records_before = controller.get_typed_history()
        ui_events: list[str] = []
        controller.history_replaced.connect(
            lambda replacement: ui_events.append(replacement.kind.value)
        )
        controller.message_record_added.connect(lambda _record: ui_events.append("add"))

        text = "This turn must not be admitted."
        with patch.object(runtime, "submit", return_value=admission) as submit:
            result = idle_mgr.handle_user_input(text)
        submit.assert_called_once_with(text, generation=1)
        assert standalone_panel.input_field.text() == text
        assert standalone_panel.notice_label.text() == (expected_notice or reason)
        assert not controller.is_processing
        assert result.accepted is False
        assert result.correlation is None
        assert serialized() == serialized_before

        assert controller.get_typed_history() == records_before
        assert ui_events == []

    @pytest.mark.parametrize(
        ("kind", "persisted", "label", "text", "phase"),
        [
            *_responses(
                AssistantResponseKind.CLARIFICATION,
                "clarification",
                "Needs input",
                "Choose a next step.",
                "Review the current workflow result.",
            ),
            *_responses(
                AssistantResponseKind.BLOCKED,
                "attention",
                "Needs attention",
                "Review the workflow before continuing.",
                "Review the current workflow result.",
            ),
            *_responses(
                AssistantResponseKind.TOOL_RESULT,
                "tool_result",
                "Completed",
                "Review the current workflow result.",
            ),
            *_responses(
                AssistantResponseKind.ERROR,
                "error",
                "Error",
                "Short failure.",
                "Completely different copy.",
                "The assistant could not complete the request.",
                "The assistant could not complete the request. Try again.",
            ),
            *_responses(
                AssistantResponseKind.MESSAGE,
                "assistant",
                "",
                "Request: review the imported EEG metadata.",
                '{"status": "ready", "summary": "Dataset is ready."}',
                '```json\n{"status": "ready"}\n```',
                ambient=AssistantTurnActivityPhase.RUNNING_COMMAND,
            ),
            *_responses(
                AssistantResponseKind.CANCELLED,
                "cancelled",
                "Cancelled",
                "Request cancelled. You can revise it or ask something else.",
                "Session reset cancelled. Your current workflow is unchanged.",
                "Dataset removal cancelled. Your current workspace is unchanged.",
                "Training history removal cancelled. Your current history is unchanged.",
                ambient=AssistantTurnActivityPhase.THINKING,
            ),
        ],
    )
    def test_response_persists_verbatim_with_its_typed_kind(
        self, agent_mgr, standalone_panel, qtbot, kind, persisted, label, text, phase
    ):
        from tests.qt_lifecycle import latest_visible_bubble

        panel = standalone_panel
        controller = agent_mgr.chat_controller
        panel.connect_controller(controller)
        panel.set_runtime_state("ready")
        panel.resize(320, 620)
        panel.show()
        view = panel.transcript_view
        correlation = admit_turn(
            agent_mgr._assistant_turn_state, turn_id=901 if phase else 1
        )
        if phase:
            _activity(agent_mgr, correlation, phase)
        agent_mgr._handle_response_presentation(
            AssistantResponsePresentation(text=text, correlation=correlation, kind=kind)
        )
        (record,) = controller.get_typed_history()
        assert record.content == text
        assert record.presentation_kind is ChatMessagePresentationKind(persisted)
        qtbot.waitUntil(lambda: latest_visible_bubble(view) is not None)
        (bubble,) = view.message_bubbles()
        assert bubble.property("chatMessageId") == record.message_id
        assert bubble.get_text() == text
        assert bubble.presentation_kind.value == persisted
        assert bubble.kind_label.text() == label
        assert bubble.kind_label.isVisible() is bool(label)
        assert bubble.bubble_frame.property("assistantMessageKind") == persisted
        assert bubble.bubble_frame.width() <= int(view.viewport().width() * 0.84)
        assert view.horizontalScrollBar().maximum() == 0
        if kind is AssistantResponseKind.ERROR:
            assert not bubble.findChildren(QAbstractButton)

    def test_invalid_typed_response_payload_is_not_rendered_or_reclassified(
        self, agent_mgr
    ) -> None:
        admit_turn(agent_mgr._assistant_turn_state)
        agent_mgr._handle_response_presentation(
            {"text": "Request: do not infer this payload"}
        )
        assert agent_mgr.chat_controller.get_typed_history() == ()

    @pytest.mark.parametrize(
        "message",
        ["", "generation failed with arbitrary user-facing copy"],
    )
    def test_ambient_attention_never_rewrites_persisted_response_kind(
        self,
        agent_mgr,
        message,
    ) -> None:
        correlation = admit_turn(agent_mgr._assistant_turn_state)
        presentation = AssistantResponsePresentation(
            text="The assistant could not complete the request.",
            correlation=correlation,
            kind=AssistantResponseKind.BLOCKED,
        )
        agent_mgr._handle_response_presentation(presentation)

        agent_mgr.on_assistant_activity_changed(
            AssistantTurnActivity(
                AssistantTurnActivityPhase.NEEDS_ATTENTION,
                message=message,
                turn_id=correlation.turn_id,
                generation=correlation.generation,
                attention_kind=AssistantAttentionKind.ERROR,
            )
        )

        (record,) = agent_mgr.chat_controller.get_typed_history()
        assert record.presentation_kind is ChatMessagePresentationKind.ATTENTION

    @pytest.mark.parametrize("automatic", [True, False])
    def test_panel_navigation_defers_sub_view_until_materialization(
        self, agent_mgr, automatic
    ):
        callbacks = []

        def _switch_page(index, *, on_ready=None):
            assert index == 4
            callbacks.append(on_ready)
            return False

        window = agent_mgr.main_window
        window.switch_page = _switch_page
        window.stack = QStackedWidget(window)
        for _ in range(4):
            window.stack.addWidget(QWidget())
        panel = cast(Any, QWidget())
        window.stack.addWidget(panel)
        panel.tabs = QTabWidget(panel)
        for label in ("Saliency", "Spectrogram", "Topography", "3D"):
            panel.tabs.addTab(QWidget(), label)
        changes = QSignalSpy(panel.tabs.currentChanged)
        checked = []
        agent_mgr.vram_checker.check = lambda *args, **kwargs: checked.append(
            panel.tabs.currentIndex()
        )
        panel.tabs.currentChanged.connect(agent_mgr.vram_checker.on_viz_tab_changed)

        agent_mgr.handle_panel_navigation(
            AssistantPanelNavigationRequest(
                AssistantPanelTarget.VISUALIZATION,
                view_mode="3d_plot",
                auto_accept_resource_warning=automatic,
            )
        )

        assert panel.tabs.currentIndex() == 0
        assert agent_mgr.main_window.statusBar().currentMessage() == (
            "Opening Visualization..."
        )
        assert len(callbacks) == 1
        assert callbacks[0] is not None

        assert len(changes) == 0
        callbacks[0](panel)
        assert len(changes) == 1
        assert changes[0] == [3]
        assert panel.tabs.currentIndex() == 3

        assert checked == [3] * int(not automatic)
        panel.tabs.setCurrentIndex(0)
        panel.tabs.setCurrentIndex(3)
        assert checked == [3] * (int(not automatic) + 1)
        assert agent_mgr.main_window.statusBar().currentMessage() == (
            "Opened Visualization panel."
        )

    @pytest.mark.parametrize(
        "existing_rows",
        [497, 498, 499, 500],
    )
    def test_turn_admission_prunes_old_rows_before_runtime_capacity_blocks(
        self,
        agent_mgr,
        standalone_panel,
        existing_rows: int,
    ) -> None:
        controller = agent_mgr.chat_controller
        for index in range(existing_rows):
            controller.add_user_message(f"History row {index}")
        notices = _visible_notices(standalone_panel)
        original_ids = [row.message_id for row in controller.get_typed_history()]
        history_seen_during_admission: list[list[str]] = []

        dispatcher = agent_mgr.assistant_runtime.dispatcher
        dispatcher.input_requested.connect(
            lambda request: history_seen_during_admission.append(
                [row.message_id for row in controller.get_typed_history()]
            )
        )
        agent_mgr.handle_user_input("Run the next safe step")
        (request,) = dispatcher.turn_requests
        assert request.text == "Run the next safe step" and request.generation == 1

        assert history_seen_during_admission == [original_ids]
        correlation = agent_mgr._assistant_turn_state.lease
        assert correlation is not None
        for text in (
            "The current workflow state is ready.",
            "The next safe step is ready.",
        ):
            agent_mgr._handle_response_presentation(
                AssistantResponsePresentation(correlation=correlation, text=text)
            )
        agent_mgr._on_assistant_turn_finished(
            AssistantTurnTerminal(correlation=correlation)
        )
        assert len(controller.get_typed_history()) <= 500
        assert [record.content for record in controller.get_typed_history()[-3:]] == [
            "Run the next safe step",
            "The current workflow state is ready.",
            "The next safe step is ready.",
        ]
        retained_ids = [row.message_id for row in controller.get_typed_history()[:-3]]
        expected_ids = (
            original_ids
            if existing_rows <= 497
            else original_ids[-CHAT_HISTORY_LIVE_WINDOW_ROWS:]
        )
        assert retained_ids == expected_ids
        assert (PRUNE_NOTICE in notices) is (existing_rows > 497)
        if existing_rows > 497:
            assert notices[-1] == PRUNE_NOTICE
        assert (
            "Chat history is full. Clear the conversation before sending another request."
            not in notices
        )

    @pytest.mark.parametrize(
        "diagnostic,outcome",
        [
            (True, None),
            (False, None),
            (False, "delivery_error"),
            (False, "delivery_rejected"),
            (False, "delivery_timeout"),
        ],
    )
    def test_admitted_turn_cannot_append_a_third_presentation(
        self, agent_mgr, ready_panel, diagnostic, outcome
    ):
        panel = ready_panel
        controller = agent_mgr.chat_controller
        prompt = "Inspect the current workflow."
        if diagnostic:
            agent_mgr._handle_debug_tool_requested("list_files", {})
        else:
            assert agent_mgr.handle_user_input(prompt).accepted
        correlation = agent_mgr._assistant_turn_state.lease
        assert correlation is not None
        replies = ["Intermediate workflow result.", "Terminal workflow result."]
        for text in replies:
            agent_mgr._handle_response_presentation(
                AssistantResponsePresentation(correlation=correlation, text=text)
            )
        expected = replies if diagnostic else [prompt, *replies]
        committed = controller.get_typed_history()
        assert [row.content for row in committed] == expected
        if outcome is None:
            agent_mgr._handle_response_presentation(
                AssistantResponsePresentation(
                    correlation=correlation, text="Unexpected third presentation."
                )
            )
            terminal = AssistantTurnTerminal(correlation=correlation)
        else:
            terminal = AssistantTurnTerminal(correlation=correlation, outcome=outcome)
        agent_mgr._on_assistant_turn_finished(terminal)
        assert controller.get_typed_history() == committed
        assert [
            bubble.get_text() for bubble in panel.transcript_view.message_bubbles()
        ] == expected
        assert agent_mgr._assistant_turn_state.lease is None

    @pytest.mark.parametrize(
        "finish_first", [True, False], ids=["after-terminal", "superseded"]
    )
    def test_stop_latch_matches_turn_and_generation(self, dispatched, finish_first):
        agent_mgr, dispatcher = dispatched
        ready_panel = agent_mgr.chat_panel
        # The runtime and the UI can have different counters.
        agent_mgr.assistant_runtime._turn_ids = count(41)
        admission = agent_mgr.handle_user_input("inspect the current workflow")
        assert admission.accepted
        first = admission.correlation
        assert first == AssistantTurnCorrelation(turn_id=41, generation=1)
        if finish_first:
            _activity(agent_mgr, first, AssistantTurnActivityPhase.THINKING)
        stops = QSignalSpy(dispatcher.stop_requested)
        processing = QSignalSpy(agent_mgr.chat_controller.processing_state_changed)
        agent_mgr.stop_generation()
        agent_mgr.stop_generation()
        assert len(stops) == 1
        assert len(processing) == 0
        assert agent_mgr._assistant_turn_state.phase is AssistantUiTurnPhase.STOPPING
        stopping = ready_panel._turn_presentation
        assert stopping.phase is ChatTurnPresentationPhase.STOPPING
        assert stopping.cancelability is ChatTurnCancelability.STOPPING
        assert not ready_panel.send_btn.isEnabled()

        for phase in (
            AssistantTurnActivityPhase.THINKING,
            AssistantTurnActivityPhase.RUNNING_COMMAND,
        ):
            _activity(agent_mgr, first, phase)
            assert ready_panel._turn_presentation == stopping
        agent_mgr._on_assistant_turn_finished(
            AssistantTurnTerminal(correlation=replace(first, turn_id=40))
        )
        assert ready_panel._turn_presentation == stopping
        terminal = AssistantTurnTerminal(correlation=first, outcome="cancelled")
        if finish_first:
            agent_mgr.agent_controller.turn_finished.emit(terminal)
            assert (
                ready_panel._turn_presentation.phase is ChatTurnPresentationPhase.IDLE
            )
            assert not agent_mgr.chat_controller.is_processing
        else:
            # Runtime released the turn but the UI has yet to receive its terminal.
            with QSignalBlocker(agent_mgr.assistant_runtime):
                agent_mgr.agent_controller.turn_finished.emit(terminal)
            assert ready_panel._turn_presentation == stopping
        current = agent_mgr.handle_user_input("replacement turn").correlation
        assert current == AssistantTurnCorrelation(turn_id=42, generation=2)
        _activity(agent_mgr, current, AssistantTurnActivityPhase.THINKING)
        _activity(agent_mgr, first, AssistantTurnActivityPhase.RUNNING_COMMAND)
        assert ready_panel._turn_presentation.phase is ChatTurnPresentationPhase.WORKING
        assert (
            ready_panel._turn_presentation.cancelability
            is ChatTurnCancelability.CANCELLABLE
        )
        assert ready_panel.send_btn.isEnabled()
        assert agent_mgr.chat_controller.is_processing

    def test_rejected_provisional_activity_cannot_clear_existing_stop(
        self,
        agent_mgr,
        ready_panel,
    ) -> None:
        active = agent_mgr.handle_user_input("stop this turn").correlation
        assert active is not None
        agent_mgr.stop_generation()

        def reject_after_late_activity(_text: str, *, generation: int):
            agent_mgr.on_assistant_activity_changed(
                AssistantTurnActivity(
                    AssistantTurnActivityPhase.THINKING,
                    turn_id=71,
                    generation=generation,
                )
            )
            return RuntimeCommandAdmissionResult(
                command_name="submit",
                status=RuntimeCommandAdmissionStatus.BUSY,
                message="The stopped turn is still terminating.",
            )

        agent_mgr._assistant_runtime.submit = reject_after_late_activity
        agent_mgr.handle_user_input("must remain blocked")

        assert agent_mgr._assistant_turn_state.phase is AssistantUiTurnPhase.STOPPING
        assert agent_mgr._assistant_turn_state.lease == active
        visible = ready_panel._turn_presentation
        assert visible.phase is ChatTurnPresentationPhase.STOPPING

    @pytest.mark.parametrize("generation", [None, 100])
    @pytest.mark.parametrize("diagnostic", [False, True])
    def test_mismatched_runtime_generation_releases_only_its_submission(
        self, agent_mgr, ready_panel, diagnostic, generation
    ):
        reply = RuntimeCommandAdmissionResult(
            command_name="debug" if diagnostic else "submit",
            status=RuntimeCommandAdmissionStatus.ACCEPTED,
            turn_id=1 if generation else None,
            generation=generation,
        )
        if diagnostic:
            agent_mgr._assistant_runtime.debug = Mock(return_value=reply)
            agent_mgr._handle_debug_tool_requested("test_tool", {})
            expected = "The diagnostic action could not be correlated. Try again."
        else:
            agent_mgr._assistant_runtime.submit = Mock(return_value=reply)
            assert not agent_mgr.handle_user_input("hello").accepted
            assert ready_panel.input_field.text() == "hello"
            expected = "The assistant could not correlate this request. Try again."
        assert ready_panel.notice_label.text() == expected
        assert agent_mgr.chat_controller.get_typed_history() == ()
        assert agent_mgr._assistant_turn_state.lease is None
        assert agent_mgr._assistant_turn_state.submission is None

    def test_superseded_admission_preserves_newer_submission_without_transcript(
        self,
        agent_mgr,
        ready_panel,
    ) -> None:
        newer_submission = None

        def supersede_during_submit(_text: str, *, generation: int):
            nonlocal newer_submission
            newer_submission = agent_mgr._assistant_turn_state.begin_submission()
            return RuntimeCommandAdmissionResult(
                command_name="submit",
                status=RuntimeCommandAdmissionStatus.ACCEPTED,
                turn_id=74,
                generation=generation,
            )

        agent_mgr._assistant_runtime.submit = supersede_during_submit

        agent_mgr.handle_user_input("stale accepted admission")

        assert ready_panel.input_field.text() == "stale accepted admission"
        assert agent_mgr._assistant_turn_state.submission == newer_submission
        assert agent_mgr._assistant_turn_state.lease is None
        assert agent_mgr.chat_controller.get_typed_history() == ()
        assert ready_panel.notice_label.text() == (
            "The assistant could not correlate this request. Try again."
        )

    @pytest.fixture
    def pending_handoff(self, agent_mgr):
        host = agent_mgr._workflow_ui_handoff_host
        request = WorkflowUiHandoffRequest.for_decision(
            "create_epoch", decision_fields=("epoch_window",)
        )
        callbacks = []

        def prepare(index, *, on_ready, on_failed):
            assert index == 1
            callbacks.append(on_ready)
            return False

        agent_mgr.main_window.switch_page = prepare
        assert (
            host.open(request).status
            is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
        )
        assert host.active_request is request
        assert len(callbacks) == 1
        return host

    def test_synchronous_stopping_activity_completes_stop_admission_once(
        self,
        agent_mgr,
        pending_handoff,
        ready_panel,
    ) -> None:
        host = pending_handoff
        correlation = agent_mgr.handle_user_input("stop this turn").correlation
        assert correlation is not None
        agent_mgr.assistant_runtime.dispatcher.stop_requested.connect(
            lambda: _activity(
                agent_mgr, correlation, AssistantTurnActivityPhase.STOPPING
            )
        )

        agent_mgr.stop_generation()

        assert agent_mgr._assistant_turn_state.phase is AssistantUiTurnPhase.STOPPING
        assert host.active_request is None
        visible = ready_panel._turn_presentation
        assert visible.phase is ChatTurnPresentationPhase.STOPPING

    def test_late_response_cannot_render_into_reused_runtime_turn_id(
        self,
        agent_mgr,
    ) -> None:
        first = admit_turn(agent_mgr._assistant_turn_state, turn_id=80)
        late = AssistantResponsePresentation(
            text="Late response from the previous generation.",
            correlation=first,
        )
        agent_mgr._on_assistant_turn_finished(AssistantTurnTerminal(correlation=first))
        second = admit_turn(agent_mgr._assistant_turn_state, turn_id=80)

        agent_mgr._handle_response_presentation(late)
        _activity(agent_mgr, second, AssistantTurnActivityPhase.THINKING)

        assert agent_mgr.chat_controller.get_typed_history() == ()
        assert agent_mgr._assistant_turn_state.lease == second

    def test_stop_does_not_claim_to_cancel_an_active_application_command(
        self,
        agent_mgr,
        pending_handoff,
        ready_panel,
    ):
        host = pending_handoff
        assert agent_mgr.handle_user_input("run command").accepted
        stops = QSignalSpy(agent_mgr.assistant_runtime.dispatcher.stop_requested)
        agent_mgr._on_application_command_started()

        agent_mgr.stop_generation()

        assert len(stops) == 0
        assert host.active_request is not None
        assert ready_panel.notice_label.text() == (
            "This action has already started and cannot be stopped safely. "
            "Wait for it to finish."
        )

        agent_mgr._on_application_command_completed(
            ToolCommandResult(
                ok=True,
                tool_name="inspect_state",
                command_name="query_state",
                message="State read.",
            )
        )

        agent_mgr.stop_generation()

        assert len(stops) == 1
        assert host.active_request is None

    @pytest.mark.parametrize(
        ("outcome", "message", "presentation_kind"),
        (
            (
                TrainingOutcomeState.COMPLETED,
                "Training completed. Results are ready in Evaluation.",
                ChatMessagePresentationKind.TOOL_RESULT,
            ),
            (
                TrainingOutcomeState.FAILED,
                "Training failed. Review the Training panel, adjust the "
                "configuration, and try again.",
                ChatMessagePresentationKind.ERROR,
            ),
            (
                TrainingOutcomeState.CANCELLED,
                "Training was cancelled.",
                ChatMessagePresentationKind.CANCELLED,
            ),
        ),
    )
    @pytest.mark.parametrize("terminal_first", [True, False])
    def test_agent_started_training_reports_each_current_terminal_once_after_turn(
        self,
        agent_mgr,
        ready_panel,
        terminal_first,
        outcome: TrainingOutcomeState,
        message: str,
        presentation_kind: ChatMessagePresentationKind,
    ) -> None:
        correlation = admit_turn(agent_mgr._assistant_turn_state, turn_id=32)
        run = TrainingRunIdentity(trainer_id="trainer-1", run_id=2)
        running, terminal = training_states(
            run, TrainingTerminalOutcome(state=outcome, run=run)
        )
        result = _training_start_result(running, 8)
        publication = _status_publication(terminal, generation=9, revision=90)
        coordinator_state = agent_mgr._application_publication_coordinator
        if terminal_first:
            agent_mgr.application_service.get_view_publication = lambda: publication
            assert coordinator_state.deliver(publication) is True
            assert agent_mgr.chat_controller.get_typed_history() == ()
            agent_mgr._on_application_command_completed(result)
        else:
            agent_mgr._on_application_command_completed(result)
            assert coordinator_state.deliver(publication) is True
        assert coordinator_state._training_watch is None
        assert coordinator_state._pending_training_terminal is not None
        assert agent_mgr.chat_controller.get_typed_history() == ()
        agent_mgr._on_assistant_turn_finished(
            AssistantTurnTerminal(correlation=correlation)
        )

        (record,) = agent_mgr.chat_controller.get_typed_history()
        assert record.content == message
        assert record.presentation_kind is presentation_kind

        newer = replace(publication, generation=10, revision=91)
        assert coordinator_state.deliver(newer) is True
        assert agent_mgr.chat_controller.get_typed_history() == (record,)

    @pytest.mark.parametrize(
        "outcome",
        (TrainingOutcomeState.FAILED, TrainingOutcomeState.CANCELLED),
    )
    @pytest.mark.parametrize(
        "published_run",
        [None, TrainingRunIdentity(trainer_id="trainer-1", run_id=3)],
        ids=("missing-identity", "stale-identity"),
    )
    def test_agent_started_training_rejects_non_success_terminal_without_current_identity(
        self,
        agent_mgr,
        outcome: TrainingOutcomeState,
        published_run: TrainingRunIdentity | None,
        ready_panel,
    ) -> None:
        correlation = admit_turn(agent_mgr._assistant_turn_state, turn_id=35)
        current_run = TrainingRunIdentity(trainer_id="trainer-1", run_id=4)
        running, terminal = training_states(
            current_run, TrainingTerminalOutcome(state=outcome, run=published_run)
        )
        agent_mgr._on_application_command_completed(_training_start_result(running, 9))
        watch_before = agent_mgr._application_publication_coordinator._training_watch
        assert watch_before is not None
        publication = _status_publication(terminal, generation=10, revision=100)
        coordinator_state = agent_mgr._application_publication_coordinator
        assert coordinator_state.deliver(publication) is True
        assert coordinator_state._training_watch == watch_before
        assert coordinator_state._pending_training_terminal is None
        agent_mgr._on_assistant_turn_finished(
            AssistantTurnTerminal(correlation=correlation)
        )
        assert agent_mgr.chat_controller.get_typed_history() == ()

    def test_training_watch_requires_typed_handoff_identity(
        self,
        agent_mgr,
    ) -> None:
        admit_turn(agent_mgr._assistant_turn_state, turn_id=34)
        result = ToolCommandResult(
            ok=True,
            tool_name="start_training",
            command_name="train",
            message="Training started.",
            state={
                "training": {
                    "is_running": True,
                    "finished_run_count": 0,
                }
            },
        )

        agent_mgr._on_application_command_completed(result)

        assert agent_mgr._application_publication_coordinator._training_watch is None

    def test_training_terminal_typed_renderer_prunes_capacity_before_retry(
        self,
        agent_mgr,
        standalone_panel,
    ) -> None:
        notices = _visible_notices(standalone_panel)
        presentation = AssistantResponsePresentation(
            text="Training completed. Results are ready in Evaluation.",
            correlation=AssistantTurnCorrelation(generation=4, turn_id=8),
            kind=AssistantResponseKind.TOOL_RESULT,
        )
        controller = agent_mgr.chat_controller
        for index in range(500):
            controller.add_user_message(f"History row {index}")
        retained = controller.get_typed_history()[-CHAT_HISTORY_LIVE_WINDOW_ROWS:]
        prunes = QSignalSpy(controller.history_replaced)
        with patch.object(
            controller, "add_agent_message", wraps=controller.add_agent_message
        ) as append:
            assert agent_mgr._try_render_visible_assistant_response(
                presentation, recover_capacity=True
            )
        assert append.call_count == 2
        assert len(prunes) == 1
        history = controller.get_typed_history()
        assert history[:-1] == retained
        assert history[-1].content == presentation.text
        assert PRUNE_NOTICE in notices

    def test_training_terminal_notice_retries_until_real_transcript_commit(
        self,
        qtbot,
        product_manager,
        monkeypatch,
    ) -> None:
        manager = product_manager
        manager.handle_user_input("Start training.")
        correlation = manager._assistant_turn_state.lease
        assert correlation is not None
        run = TrainingRunIdentity(trainer_id="assistant-trainer", run_id=1)
        running, completed = training_states(
            run, TrainingTerminalOutcome(state=TrainingOutcomeState.COMPLETED, run=run)
        )
        message = "Training completed. Results are ready in Evaluation."
        append = manager.chat_controller.add_agent_message
        attempts = []

        def append_after_one_failure(text, **kwargs):
            if text == message:
                attempts.append(text)
                if len(attempts) == 1:
                    raise TypeError("transient presentation failure")
            return append(text, **kwargs)

        monkeypatch.setattr(
            manager.chat_controller,
            "add_agent_message",
            append_after_one_failure,
        )
        manager._on_application_command_completed(_training_start_result(running, 7))
        publication = _status_publication(completed, generation=8, revision=80)
        coordinator = manager._application_publication_coordinator
        assert coordinator.deliver(publication)
        assert attempts == []
        assert coordinator._pending_training_terminal is not None
        # The queued turn terminal permits rendering; the first append fails.
        qtbot.waitUntil(lambda: len(attempts) == 1, timeout=1000)
        assert coordinator._pending_training_terminal is not None
        assert not any(
            record["content"] == message for record in manager.chat_controller.messages
        )
        # Only the real retry timer, not a second test call, completes delivery.
        qtbot.waitUntil(
            lambda: coordinator._pending_training_terminal is None,
            timeout=2000,
        )
        assert attempts == [message, message]
        assert (
            sum(
                record["content"] == message
                for record in manager.chat_controller.messages
            )
            == 1
        )
        assert coordinator.deliver(replace(publication, revision=81))
        qtbot.wait(600)
        assert attempts == [message, message]

    def test_manual_training_terminal_does_not_create_assistant_transcript_claim(
        self,
        agent_mgr,
        ready_panel,
    ) -> None:
        run = TrainingRunIdentity(trainer_id="manual-trainer", run_id=1)
        _, state = training_states(
            run, TrainingTerminalOutcome(state=TrainingOutcomeState.COMPLETED, run=run)
        )
        publication = _status_publication(state, generation=10, revision=100)
        assert (
            agent_mgr._application_publication_coordinator.deliver(publication) is True
        )
        assert agent_mgr.chat_controller.get_typed_history() == ()

    def test_new_chat_does_not_clear_transcript_when_runtime_turn_is_busy(
        self,
        agent_mgr,
        ready_panel,
    ):
        assert agent_mgr.handle_user_input("Keep this request.").accepted
        (row,) = agent_mgr.chat_controller.get_typed_history()
        replaced = QSignalSpy(agent_mgr.chat_controller.history_replaced)
        agent_mgr.start_new_conversation()
        assert len(replaced) == 0
        assert agent_mgr.chat_controller.get_typed_history() == (row,)
        assert ready_panel.notice_label.text() == (
            "The assistant is still processing the previous request. Use Stop or "
            "wait for the current response before sending again."
        )

    def test_new_chat_preserves_real_application_workflow_snapshot(self, dispatched):
        agent_mgr, dispatcher = dispatched
        row = agent_mgr.chat_controller.add_user_message("Clear this request.")
        assert agent_mgr.chat_controller.get_typed_history() == (row,)
        before = agent_mgr.application_service.get_view_publication()

        agent_mgr.start_new_conversation()

        assert dispatcher.calls.count("reset_conversation") == 1
        assert agent_mgr.chat_controller.get_typed_history() == ()
        after = agent_mgr.application_service.get_view_publication()
        assert after.generation == before.generation
        assert after.state == before.state

    @pytest.mark.parametrize(
        "error",
        [
            "Local model is missing",
            "Traceback (most recent call last): File /private/runtime.py RuntimeError: secret-token-123",
        ],
    )
    def test_new_conversation_restores_only_a_safe_setup_blocker(
        self, agent_mgr, ready_panel, error
    ):
        agent_mgr.assistant_runtime.mark_unavailable(error)
        ready_panel.set_runtime_state("idle")
        ready_panel.runtime_state_detail.clear()

        agent_mgr.start_new_conversation()

        assert ready_panel.runtime_state_detail.isVisibleTo(ready_panel)
        visible = ready_panel.runtime_state_detail.text()
        assert "Assistant unavailable" in visible
        assert "settings" in visible
        assert "Traceback" not in visible
        assert "RuntimeError" not in visible
        assert "/private/runtime.py" not in visible
        assert "secret-token-123" not in visible

    def test_failed_runtime_snapshot_is_sanitized_before_status_render(
        self, agent_mgr, ready_panel
    ):
        raw = "ValueError: secret-token-123 at /private/cache/model.bin"

        snapshot = AssistantRuntimeSnapshot(
            phase=AssistantRuntimePhase.FAILED,
            initialized=False,
            error=raw,
        )
        with patch.object(
            ready_panel, "set_runtime_state", wraps=ready_panel.set_runtime_state
        ) as render:
            agent_mgr._render_assistant_runtime(snapshot)

        phase, visible = render.call_args.args
        assert phase == "failed"
        assert ready_panel.runtime_state_detail.text() == visible
        assert ready_panel.retry_runtime_btn.isVisibleTo(ready_panel)
        assert not ready_panel.input_field.isEnabled()
        assert visible
        assert "ValueError" not in visible
        assert "secret-token-123" not in visible
        assert "/private/cache" not in visible

    @pytest.mark.parametrize(
        ("activity", "expected_phase", "expected_cancelability"),
        [
            (
                AssistantTurnActivity(AssistantTurnActivityPhase.THINKING),
                ChatTurnPresentationPhase.WORKING,
                ChatTurnCancelability.CANCELLABLE,
            ),
            (
                AssistantTurnActivity(
                    AssistantTurnActivityPhase.RUNNING_COMMAND,
                    command_name="create_epoch",
                ),
                ChatTurnPresentationPhase.APPLICATION_COMMAND,
                ChatTurnCancelability.NOT_CANCELLABLE,
            ),
            (
                AssistantTurnActivity(
                    AssistantTurnActivityPhase.WAITING_FOR_DECISION,
                    command_name="start_training",
                    request_id="training-confirmation-1",
                    decision_owner=AssistantDecisionOwner.CONFIRMATION_CARD,
                ),
                ChatTurnPresentationPhase.WAITING,
                ChatTurnCancelability.NOT_CANCELLABLE,
            ),
            (
                AssistantTurnActivity(AssistantTurnActivityPhase.STOPPING),
                ChatTurnPresentationPhase.STOPPING,
                ChatTurnCancelability.STOPPING,
            ),
        ],
    )
    def test_typed_activity_controls_workflow_ui(
        self,
        agent_mgr,
        ready_panel,
        activity,
        expected_phase,
        expected_cancelability,
    ):
        correlation = admit_turn(agent_mgr._assistant_turn_state)
        activity = replace(
            activity,
            turn_id=correlation.turn_id,
            generation=correlation.generation,
        )

        agent_mgr.on_assistant_activity_changed(activity)

        presentation = ready_panel._turn_presentation
        assert presentation.phase is expected_phase
        assert presentation.cancelability is expected_cancelability
        assert presentation.primary_status
        assert presentation.step

    def test_saliency_action_handoff_accepts_matching_running_command_activity(
        self, dispatched
    ):
        agent_mgr, dispatcher = dispatched
        request = WorkflowUiHandoffRequest.for_action(
            CommandName.SALIENCY,
            tool_name="compute_saliency",
        )
        resolution = _handoff_resolution(
            request,
            WorkflowUiHandoffResolutionStatus.COMMAND_PENDING,
        )
        _install_handoff(agent_mgr, resolution)
        correlation = admit_turn(agent_mgr._assistant_turn_state)
        agent_mgr.on_assistant_activity_changed(
            AssistantTurnActivity(
                AssistantTurnActivityPhase.RUNNING_COMMAND,
                command_name=request.tool_name,
                request_id=request.request_id,
                turn_id=correlation.turn_id,
                generation=correlation.generation,
                decision_owner=None,
            )
        )

        agent_mgr.handle_workflow_ui_handoff(request)

        assert agent_mgr._workflow_ui_handoff_host.opened == [
            (request, agent_mgr._handle_workflow_ui_handoff_terminal)
        ]
        assert dispatcher.handoff_resolutions == [resolution]

    def test_typed_panel_navigation_does_not_publish_manager_owned_activity(
        self,
        agent_mgr,
        ready_panel,
    ):
        pages = []
        agent_mgr.main_window.switch_page = pages.append
        request = AssistantPanelNavigationRequest(target=AssistantPanelTarget.TRAINING)

        prior = ready_panel._turn_presentation
        agent_mgr.handle_panel_navigation(request)
        assert pages == [2]
        assert ready_panel._turn_presentation is prior
        assert not ready_panel.notice_label.text()

    @pytest.mark.parametrize(
        ("status", "fields"),
        [
            (WorkflowUiHandoffResolutionStatus.COMPLETED, ()),
            (WorkflowUiHandoffResolutionStatus.CANCELLED, ()),
            (WorkflowUiHandoffResolutionStatus.BLOCKED, ()),
            (WorkflowUiHandoffResolutionStatus.UNAVAILABLE, ()),
            (WorkflowUiHandoffResolutionStatus.FAILED, ()),
            (WorkflowUiHandoffResolutionStatus.COMMAND_PENDING, ()),
            (
                WorkflowUiHandoffResolutionStatus.COMMAND_PENDING,
                ("epoch_window", "target_event"),
            ),
        ],
    )
    def test_typed_handoff_outcome_resolves_controller_lifecycle_once(
        self, dispatched, status, fields
    ):
        agent_mgr, dispatcher = dispatched
        ready_panel = agent_mgr.chat_panel
        request, resolution = _waiting_handoff(agent_mgr, status, fields=fields)

        prior = ready_panel._turn_presentation
        agent_mgr.handle_workflow_ui_handoff(request)
        assert dispatcher.handoff_resolutions == [resolution]
        if status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING:
            assert not ready_panel.notice_label.text()
            assert ready_panel._turn_presentation is prior

    def test_async_handoff_terminal_callback_is_forwarded_after_pending_ack(
        self, dispatched
    ):
        agent_mgr, dispatcher = dispatched
        request, pending = _waiting_handoff(
            agent_mgr, WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
        )
        completed = _handoff_resolution(
            request, WorkflowUiHandoffResolutionStatus.COMPLETED
        )
        host = agent_mgr._workflow_ui_handoff_host

        agent_mgr.handle_workflow_ui_handoff(request)
        [(opened, on_terminal)] = host.opened
        assert opened is request
        assert dispatcher.handoff_resolutions == [pending]
        on_terminal(completed)

        assert dispatcher.handoff_resolutions == [pending, completed]

    def test_rejected_handoff_resolution_is_visible_to_the_user(
        self, agent_mgr, ready_panel
    ):
        request, _ = _waiting_handoff(
            agent_mgr, WorkflowUiHandoffResolutionStatus.CANCELLED
        )
        dispatcher = agent_mgr.assistant_runtime.dispatcher
        dispatcher.outcomes["on_workflow_ui_handoff_resolved"] = False
        agent_mgr.handle_workflow_ui_handoff(request)

        (sent,) = dispatcher.handoff_resolutions
        assert sent.request_id == request.request_id
        assert ready_panel.notice_label.text() == DELIVERY_FAILURE

    @pytest.mark.parametrize(
        "approve", [True, False], ids=["approved", "cancel-rejected"]
    )
    def test_only_the_active_confirmation_card_dispatches_its_exact_decision(
        self, agent_mgr, ready_panel, approve
    ):
        correlation = admit_turn(agent_mgr._assistant_turn_state)
        runtime = agent_mgr.assistant_runtime
        dispatcher = runtime.dispatcher
        dispatcher.outcomes["on_user_confirmation_resolved"] = approve
        if approve:
            request = AgentConfirmationRequest.for_action(
                command_name="start_training",
                params={"learning_rate": 0.001},
                action_label="Start training",
                description="Start the configured training run.",
                destructive=False,
                publication_generation=4,
            )
        else:
            request = reset_request()
            # The decision must work even if the dock reference has been detached.
            agent_mgr.chat_dock = None

        card = ready_panel.confirmation_card_widget
        activity = AssistantTurnActivity(
            AssistantTurnActivityPhase.WAITING_FOR_DECISION,
            command_name=request.command_name,
            request_id=request.request_id,
            turn_id=correlation.turn_id,
            generation=correlation.generation,
            decision_owner=AssistantDecisionOwner.CONFIRMATION_CARD,
        )
        agent_mgr._show_action_confirmation(request)
        assert card.isHidden()
        agent_mgr.on_assistant_activity_changed(replace(activity, request_id="stale"))
        agent_mgr._show_action_confirmation(request)
        assert card.isHidden()

        agent_mgr.on_assistant_activity_changed(activity)
        agent_mgr._show_action_confirmation(request)
        assert card.isVisibleTo(ready_panel)
        assert card.request_id == request.request_id
        assert not dispatcher.confirmation_resolutions

        decisions: list[AgentConfirmationResolution] = []
        ready_panel.confirmation_decision_requested.connect(decisions.append)
        button = card.primary_button if approve else card.secondary_button
        button.click()
        (decision,) = decisions
        (sent,) = dispatcher.confirmation_resolutions
        assert sent is decision
        assert decision.matches(request)
        if approve:
            assert decision.status is AgentConfirmationResolutionStatus.APPROVED
            assert card.isHidden()
            assert card.request_id is None
        else:
            assert decision.status is AgentConfirmationResolutionStatus.CANCELLED
            assert card.isVisibleTo(ready_panel)
            assert card.primary_button.isEnabled()
            assert card.secondary_button.isEnabled()
            assert ready_panel.notice_label.isVisibleTo(ready_panel)
            assert ready_panel.notice_label.text() == DELIVERY_FAILURE

    def test_confirmation_context_requires_matching_reliable_publication(
        self,
        agent_mgr,
    ):
        request = AgentConfirmationRequest.for_action(
            command_name="start_training",
            params={},
            action_label="Start training",
            description="Run the reviewed training configuration.",
            destructive=False,
            publication_generation=4,
        )
        state = ApplicationStateSnapshot.empty()
        read = agent_mgr.application_service.get_view_publication = Mock(
            side_effect=[
                _status_publication(state, generation=4),
                _status_publication(state, generation=5),
                _status_publication(replace(state, state_reliable=False), generation=5),
                RuntimeError("publication unavailable"),
            ]
        )
        assert agent_mgr._confirmation_context_changed(request) is False
        assert agent_mgr._confirmation_context_changed(request) is True
        assert agent_mgr._confirmation_context_changed(request) is False
        assert agent_mgr._confirmation_context_changed(request) is False
        assert read.call_count == 4

    @pytest.mark.parametrize("invalid", ["untyped", "stale"])
    def test_rejected_handoff_does_not_consume_current_request(
        self, dispatched, invalid
    ):
        agent_mgr, dispatcher = dispatched
        ready_panel = agent_mgr.chat_panel
        request, resolution = _waiting_handoff(
            agent_mgr, WorkflowUiHandoffResolutionStatus.COMPLETED
        )
        host = agent_mgr._workflow_ui_handoff_host

        if invalid == "untyped":
            agent_mgr.handle_workflow_ui_handoff(
                {
                    "request_id": request.request_id,
                    "tool_name": request.tool_name,
                    "command": "configure_dataset_split",
                }
            )
            message = "The requested XBrainLab settings could not be opened."
            assert ready_panel.notice_label.text() == message
        else:
            agent_mgr.handle_workflow_ui_handoff(
                WorkflowUiHandoffRequest.for_decision("create_epoch")
            )
        assert not host.opened and not dispatcher.handoff_resolutions

        agent_mgr.handle_workflow_ui_handoff(request)
        assert host.opened == [
            (request, agent_mgr._handle_workflow_ui_handoff_terminal)
        ]
        assert dispatcher.handoff_resolutions == [resolution]

    def test_mismatched_handoff_resolution_is_not_forwarded(self, dispatched):
        agent_mgr, dispatcher = dispatched
        ready_panel = agent_mgr.chat_panel
        request, _ = _waiting_handoff(
            agent_mgr, WorkflowUiHandoffResolutionStatus.COMPLETED, stale=True
        )

        agent_mgr.handle_workflow_ui_handoff(request)

        assert agent_mgr._workflow_ui_handoff_host.opened == [
            (request, agent_mgr._handle_workflow_ui_handoff_terminal)
        ]
        assert not dispatcher.handoff_resolutions
        assert ready_panel.notice_label.text() == (
            "The requested XBrainLab settings did not return a valid result."
        )

    def test_untyped_panel_navigation_payload_is_rejected(
        self,
        agent_mgr,
        ready_panel,
    ):
        pages = []
        agent_mgr.main_window.switch_page = pages.append
        params = {
            "panel": "preprocess",
            "tool_name": "create_epoch",
            "command": "configure_dataset_split",
        }

        agent_mgr.handle_panel_navigation(params)

        assert pages == []
        assert ready_panel.notice_label.text() == (
            "The requested XBrainLab view could not be opened."
        )

    @pytest.mark.parametrize("accepted", [False, True])
    def test_cli_local_overrides_workstation_until_explicit_settings_acceptance(
        self, qapp, idle_mgr, settings_path, settings_dialog, backend_check, accepted
    ):
        model_id = LLMConfig.allowed_local_model_ids()[1]
        saved = LLMConfig(model_name=model_id).for_workstation(
            "http://localhost:8000/v1", "example/model", "ephemeral"
        )
        assert saved.save_to_file()
        before = settings_path.read_bytes()
        runtime = idle_mgr.assistant_runtime
        previous = qapp.property("assistant_startup_mode")
        qapp.setProperty("assistant_startup_mode", "local")
        try:
            effective = runtime.load_config()
            assert effective.inference_mode == "local"
            assert effective.model_name == model_id
            assert not effective.workstation_api_key
            assert runtime.needs_first_run(effective)
            idle_mgr._handle_inline_setup("enable")
            (launch,) = runtime.dispatcher.launch_specs
            assert launch.backend_mode == "local"
            assert launch.model_id == model_id
            assert not launch.settings.workstation_api_key
            assert settings_path.read_bytes() == before
            runtime.accept_runtime_snapshot(
                ready_local_runtime(
                    model_id, activation_id=runtime.expected_activation_id
                )
            )
            settings_dialog.accepted = accepted
            settings_dialog.selection = saved
            idle_mgr.open_settings_dialog()
            assert runtime.load_config().inference_mode == (
                "workstation" if accepted else "local"
            )
            assert [spec.backend_mode for spec in runtime.dispatcher.models] == (
                ["workstation"] if accepted else []
            )
        finally:
            qapp.setProperty("assistant_startup_mode", previous)

    @pytest.mark.parametrize("accepted", [False, True])
    def test_settings_activates_saved_selection_only_on_accept(
        self, agent_mgr, accepted, settings_dialog, backend_check
    ):
        runtime = agent_mgr.assistant_runtime
        config = runtime.load_config()
        initial = config.model_name
        assert initial == runtime.current.model_id
        config.model_name = LLMConfig.allowed_local_model_ids()[1]
        assert config.model_name != initial
        settings_dialog.selection = config
        settings_dialog.accepted = accepted
        agent_mgr.open_settings_dialog()
        (dialog,) = settings_dialog.dialogs
        assert dialog.parentWidget() is agent_mgr.main_window
        assert dialog.agent_manager is agent_mgr
        assert dialog.download_lifecycle is agent_mgr.model_download_lifecycle
        assert runtime.load_config().model_name == (
            config.model_name if accepted else initial
        )
        assert backend_check.call_count == int(accepted)
        assert [model.model_id for model in runtime.dispatcher.models] == (
            [config.model_name] if accepted else []
        )
        assert runtime.current.phase is (
            AssistantRuntimePhase.LOADING if accepted else AssistantRuntimePhase.READY
        )

    @pytest.fixture
    def activation_publication(self, idle_mgr, monkeypatch):
        publication = _status_publication(
            ApplicationStateSnapshot.empty(), revision=101
        )
        reads = []

        def read():
            reads.append(publication.revision)
            return publication

        monkeypatch.setattr(idle_mgr.application_service, "get_view_publication", read)
        yield
        assert reads == [101]
        assert idle_mgr.assistant_status_projection.publication_revision == 101

    @pytest.mark.parametrize("entry", ["toggle", "inline", "settings", "retry"])
    @pytest.mark.parametrize(
        "outcome", ["started", "already_ready", "unavailable", "disabled", "busy"]
    )
    def test_activation_entrypoints_preserve_visible_notice_and_ready_differences(
        self,
        idle_mgr,
        standalone_panel,
        entry,
        outcome,
        settings_dialog,
        activation_publication,
    ):
        panel = standalone_panel
        panel.set_runtime_state("idle")
        original_detail = panel.runtime_state_detail.text()
        idle_mgr.chat_dock = QDockWidget(idle_mgr.main_window)
        assert not idle_mgr.chat_dock.isVisible()
        runtime = idle_mgr.assistant_runtime
        message = "Model cache not found."
        failure = None
        if outcome == "disabled":
            message = "Assistant is disabled."
            failure = AssistantRuntimeSelectionFailure(
                code=AssistantRuntimeSelectionFailureCode.RUNTIME_DISABLED,
                message=message,
                requested_backend_id="local",
                requested_model_id=LLMConfig.default_local_model_id(),
            )
        status = {
            "started": RuntimeActivationStatus.STARTED,
            "already_ready": RuntimeActivationStatus.ALREADY_READY,
            "unavailable": RuntimeActivationStatus.UNAVAILABLE,
            "disabled": RuntimeActivationStatus.UNAVAILABLE,
            "busy": RuntimeActivationStatus.BUSY,
        }[outcome]
        result = RuntimeActivationResult(status, message=message, failure=failure)
        runtime.activate = Mock(return_value=result)
        # A repeated failure is deduplicated, except an explicit Retry must show it.
        idle_mgr._runtime_unavailable_notice = message

        if entry == "toggle":
            idle_mgr.toggle()
        elif entry == "inline":
            idle_mgr._handle_inline_setup("enable")
        elif entry == "retry":
            idle_mgr.retry_local_assistant()
        else:
            idle_mgr.open_settings_dialog()

        if outcome == "disabled":
            assert panel.runtime_state_detail.text() == (
                "Assistant is disabled. Open assistant settings to enable it."
            )
        elif outcome in {"unavailable", "busy"} and entry == "retry":
            assert (
                "selected local model is missing" in panel.runtime_state_detail.text()
            )
        elif not (entry == "settings" and outcome == "already_ready"):
            assert panel.runtime_state_detail.text() == original_detail
        assert panel.input_field.isEnabled() is (
            entry == "settings" and outcome == "already_ready"
        )
        assert idle_mgr._runtime_unavailable_notice == (
            message if outcome in {"unavailable", "busy"} else None
        )

    @pytest.mark.parametrize("device", ["", "cpu"])
    def test_runtime_publication_controls_the_visible_composer(
        self, agent_mgr, ready_panel, device
    ):
        state = ApplicationStateSnapshot.empty()
        assert agent_mgr._application_publication_coordinator.deliver(
            _status_publication(state, generation=3, revision=4)
        )
        panel = ready_panel
        agent_mgr._render_assistant_runtime(
            AssistantRuntimeSnapshot(
                phase=AssistantRuntimePhase.LOADING, initialized=False
            )
        )
        assert "Setup: Loading" in panel.empty_state_widget.toolTip()
        assert not panel.input_field.isEnabled()
        assert not panel.runtime_progress.isHidden()

        agent_mgr._render_assistant_runtime(
            AssistantRuntimeSnapshot(
                phase=AssistantRuntimePhase.READY,
                initialized=True,
                backend_mode="local",
                model_id="test-model",
                execution_device=device,
                device_fallback_reason="CUDA is not available" if device else "",
            )
        )
        assert "Setup: Ready" in panel.empty_state_widget.toolTip()
        assert panel.input_field.isEnabled()
        assert panel.runtime_progress.isHidden()
        if device:
            assert panel.header_status_text == "Local · CPU"

    @pytest.mark.parametrize(
        ("controller_present", "blocked"), [(False, False), (True, False), (True, True)]
    )
    def test_prepare_model_deletion(self, idle_mgr, controller_present, blocked):
        runtime = idle_mgr.assistant_runtime
        if blocked:
            _start_runtime(idle_mgr)
        elif controller_present:
            assert runtime.start_diagnostics()
        assert (runtime.controller is not None) is controller_present
        assert idle_mgr.prepare_model_deletion("test") is (not blocked)

    def test_processing_publication_updates_real_ready_chat_panel_once(
        self,
        local_manager,
        monkeypatch,
    ) -> None:
        agent_mgr = local_manager
        panel = agent_mgr.chat_panel
        assert panel is not None
        panel.set_runtime_state("ready")
        panel.input_field.setText("Continue")
        for raw_status in (
            "Thinking...",
            "Executing: create_epoch...",
            "Waiting for confirmation: train",
            "Stopping...",
            "Failed while executing but waiting for confirmation",
        ):
            agent_mgr.on_agent_status_update(raw_status)
            assert panel.send_btn.text() == "Send"
            assert panel.send_btn.isEnabled()
            assert not panel.is_processing
        processing = QSignalSpy(agent_mgr.chat_controller.processing_state_changed)

        agent_mgr.chat_controller.set_processing(True)

        assert panel.is_processing is True
        assert panel.send_btn.text() == "Working"
        assert panel.send_btn.isEnabled() is False
        assert panel.input_field.isEnabled() is False
        assert list(processing) == [[True]]

        agent_mgr.chat_controller.set_processing(False)

        assert panel.is_processing is False
        assert panel.send_btn.text() == "Send"
        assert panel.send_btn.isEnabled() is True
        assert panel.input_field.isEnabled() is True
        assert list(processing) == [[True], [False]]

    @pytest.mark.parametrize(
        ("first_run", "status"),
        [
            (True, RuntimeActivationStatus.STARTED),
            (False, RuntimeActivationStatus.STARTED),
            (False, RuntimeActivationStatus.UNAVAILABLE),
        ],
    )
    def test_toggle_first_open(
        self, idle_mgr, first_run, status, settings_dialog, backend_check
    ):
        idle_mgr.init_ui()
        ready_panel = idle_mgr.chat_panel
        runtime = idle_mgr.assistant_runtime
        config = runtime.load_config()
        config.local_runtime_notice_acknowledged = not first_run
        assert config.save_to_file()
        if first_run or status is RuntimeActivationStatus.UNAVAILABLE:
            backend_check.return_value = _LocalBackendStatus(
                False, "Model cache not found."
            )
        if status is RuntimeActivationStatus.UNAVAILABLE:
            # The activation error must be visible even before its snapshot arrives.
            runtime.runtime_snapshot_changed.disconnect(
                idle_mgr._render_assistant_runtime
            )
        snapshots = QSignalSpy(runtime.runtime_snapshot_changed)
        idle_mgr.main_window.show()
        ready_panel.set_runtime_state("idle")
        idle_mgr.toggle()

        assert not settings_dialog.dialogs
        assert idle_mgr.chat_dock.isVisible()
        assert idle_mgr.main_window.ai_btn.isChecked()
        if first_run:
            assert not snapshots and not runtime.dispatcher.launch_specs
            assert ready_panel.runtime_state_title.text() == "Start XBrainLab Assistant"
        else:
            assert ready_panel.runtime_state_title.text() != "Start XBrainLab Assistant"
            assert backend_check.call_args_list == [call(config, config.model_name)]
            assert len(snapshots) == 1
            if status is RuntimeActivationStatus.STARTED:
                (spec,) = runtime.dispatcher.launch_specs
                assert spec.model_id == config.model_name
                assert runtime.current.phase is AssistantRuntimePhase.LOADING
            else:
                assert runtime.current.phase is AssistantRuntimePhase.FAILED
        if status is RuntimeActivationStatus.UNAVAILABLE:
            assert ready_panel.runtime_state_detail.text() == MISSING_MODEL_NOTICE

    @pytest.mark.parametrize("cache_ready", [True, False])
    def test_inline_setup_projects_catalog_label_memory_and_preview(
        self, agent_mgr, backend_check, cache_ready, standalone_panel
    ):
        config = LLMConfig(model_name="ibm-granite/granite-4.0-micro", device="cpu")
        if not cache_ready:
            backend_check.return_value = _LocalBackendStatus(
                False, "Model cache not found."
            )
        agent_mgr.chat_panel = None
        agent_mgr._show_inline_setup(config)
        assert not backend_check.called

        agent_mgr.chat_panel = standalone_panel
        agent_mgr._show_inline_setup(config)

        assert backend_check.call_args_list == [call(config, config.model_name)]
        assert (
            standalone_panel.runtime_state_detail.text()
            == "Granite 4.0 Micro 3B (Recommended)\nEstimated 8 GB VRAM"
        )
        expected = "Enable Assistant" if cache_ready else "Set up model"
        assert (
            standalone_panel.retry_runtime_btn.property("assistantFullLabel")
            == expected
        )
        assert standalone_panel._runtime_primary_action == (
            "enable" if cache_ready else "open_settings"
        )

    def test_inline_enable_reloads_choice_and_surfaces_activation_failure(
        self, agent_mgr, ready_panel, activation_publication, backend_check
    ):
        ready_panel.set_runtime_state("failed")
        runtime = agent_mgr.assistant_runtime
        config = LLMConfig(local_model_enabled=False)
        assert config.save_to_file()
        backend_check.return_value = _LocalBackendStatus(
            False, "Model cache not found."
        )
        loaded = []

        def read_settings():
            settings = LLMConfig.load_from_file()
            loaded.append(settings)
            return settings

        runtime._config_loader = read_settings
        runtime.apply_first_run_choice = Mock(wraps=runtime.apply_first_run_choice)
        agent_mgr._handle_inline_setup("enable")

        first, reloaded = loaded
        assert runtime.apply_first_run_choice.call_args_list == [call(first, "enable")]
        assert first is not reloaded
        assert (
            reloaded.local_model_enabled and reloaded.local_runtime_notice_acknowledged
        )
        (check,) = backend_check.call_args_list
        assert check.args[0] is reloaded
        assert runtime.current.phase is AssistantRuntimePhase.FAILED
        assert (
            ready_panel.runtime_state_detail.text()
            == MISSING_MODEL_NOTICE.removeprefix("Assistant unavailable: ")
        )

    def test_inline_open_settings_never_activates(
        self, idle_mgr, settings_dialog, backend_check
    ):
        settings_dialog.accepted = False
        runtime = idle_mgr.assistant_runtime
        snapshots = QSignalSpy(runtime.runtime_snapshot_changed)
        with forbid_calls(runtime, "load_config"):
            idle_mgr._handle_inline_setup("open_settings")
        assert len(settings_dialog.dialogs) == 1
        assert not snapshots and not backend_check.called
        assert runtime.controller is None

    def test_inline_setup_save_failure_is_visible_without_runtime_activation(
        self, agent_mgr, ready_panel, settings_path, backend_check
    ):
        ready_panel.set_runtime_state("idle")
        # Replacing a directory with the JSON file must fail on both platforms.
        settings_path.unlink()
        settings_path.mkdir()
        agent_mgr._handle_inline_setup("enable")

        assert not backend_check.called and settings_path.is_dir()
        visible = ready_panel.runtime_state_detail.text()
        assert "Assistant unavailable" in visible
        assert "assistant settings" in visible

    def test_initialized_toggle_closes_then_reopens_dock(
        self, agent_mgr, qtbot, backend_check
    ):
        runtime = agent_mgr.assistant_runtime
        dock = QDockWidget()
        qtbot.addWidget(dock)
        agent_mgr.chat_dock = dock
        dock.show()

        agent_mgr.toggle()
        assert not dock.isVisible()
        agent_mgr.toggle()
        assert dock.isVisible()
        assert not backend_check.called
        assert runtime.accepts_commands

    def test_settings_retry_ready_recovery_uses_runtime_publications(
        self, unstarted_manager, settings_dialog, backend_check, qtbot
    ):
        manager = unstarted_manager
        runtime = manager.assistant_runtime
        panel = manager.chat_panel
        backend_check.side_effect = [
            _LocalBackendStatus(False, "Model cache not found."),
            _LocalBackendStatus(True, "Local runtime ready."),
        ]
        with (
            patch.object(
                panel, "set_runtime_state", wraps=panel.set_runtime_state
            ) as render,
        ):
            manager.open_settings_dialog()
            assert runtime.current.phase is AssistantRuntimePhase.FAILED
            manager.retry_local_assistant()
            qtbot.waitUntil(
                lambda: runtime.current.phase is AssistantRuntimePhase.READY
            )

        assert [event.args[0] for event in render.call_args_list][-3:] == [
            "failed",
            "loading",
            "ready",
        ]
        assert backend_check.call_count == 2
        assert manager._runtime_unavailable_notice is None

    def test_failed_runtime_retry_uses_persisted_runtime_owner(
        self, idle_mgr, backend_check
    ):
        runtime = idle_mgr.assistant_runtime
        runtime.mark_unavailable("model failed")
        config = runtime.load_config()
        config.max_new_tokens = 263
        assert config.save_to_file()

        idle_mgr.retry_local_assistant()

        (spec,) = runtime.dispatcher.launch_specs
        assert spec.settings.max_new_tokens == 263
        assert runtime.current.phase is AssistantRuntimePhase.LOADING
        assert idle_mgr._runtime_unavailable_notice is None

    @pytest.mark.parametrize("snapshot", [True, False])
    def test_handle_user_input_reports_runtime_reason_when_controller_missing(
        self,
        idle_mgr,
        standalone_panel,
        backend_check,
        snapshot,
    ):
        if not snapshot:
            idle_mgr.assistant_runtime.runtime_snapshot_changed.disconnect(
                idle_mgr._render_assistant_runtime
            )
        backend_check.return_value = _LocalBackendStatus(
            False, "Model cache not found."
        )
        standalone_panel.set_runtime_state("idle")
        idle_mgr.handle_user_input("train")

        assert idle_mgr.chat_controller.get_typed_history() == ()
        if snapshot:
            assert (
                standalone_panel.runtime_state_title.text() == "Assistant unavailable"
            )
            assert (
                standalone_panel.runtime_state_detail.text()
                == MISSING_MODEL_NOTICE.removeprefix("Assistant unavailable: ")
            )
        else:
            assert standalone_panel.runtime_state_detail.text() == MISSING_MODEL_NOTICE

    def test_debug_tool_flow_surfaces_backend_blocked_result(
        self, qtbot, product_manager
    ):
        """Cross the real admission, dispatcher, controller and tool boundary."""
        manager = product_manager
        manager.chat_panel.debug_tool_requested.emit("start_training", {}, False, "")
        assert manager._assistant_turn_state.lease is not None
        qtbot.waitUntil(lambda: manager._assistant_turn_state.lease is None)
        messages = [message["content"] for message in manager.chat_controller.messages]
        visible = "\n".join(messages)

        assert "Training can't start yet" in visible
        assert "**Required first:** Import EEG data." in visible
        assert "Save a valid data splitting specification" not in visible
        assert "Running a diagnostic action" not in visible
        assert "Tool Output:" not in visible
        assert "command_name" not in visible
        assert manager.chat_panel.empty_state_widget.accessibleDescription() == (
            "Choose a prompt or ask your own question."
        )


class _ReplyWorker(AgentWorker):
    """Deterministic inference, with real controller, command and worker threads."""

    @pyqtSlot(object)
    def initialize_agent(self, launch):
        emit_runtime_ready(self, launch)

    @pyqtSlot(object)
    def generate_from_messages(self, request):
        generation = request.generation_id
        acknowledge_generation(self, generation)
        self.generation_chunk_received.emit(
            generation,
            json.dumps(
                {
                    "tool_name": "respond_to_user",
                    "parameters": {
                        "message": "Hello from XBrainLab. I can inspect state or guide the EEG workflow."
                    },
                }
            ),
        )
        self.generation_finished.emit(generation, [])


@pytest.fixture
def unstarted_manager(qtbot):
    """Real runtime with deterministic inference and no retriever."""
    window = QMainWindow()
    # This owner must survive the event loop while command-thread cleanup drains.
    study = Study()
    workers = []

    def create_controller(owner):
        controller = LLMController(
            owner, worker_factory=_ReplyWorker, rag_enabled=False
        )
        workers.append((controller.worker, controller.worker_thread))
        return controller

    runtime = AssistantRuntimeLifecycle(study, controller_factory=create_controller)
    manager = AgentManager(window, study, runtime_lifecycle=runtime)
    manager.init_ui()
    try:
        yield manager
    finally:
        if not manager.close():
            qtbot.waitUntil(
                lambda: runtime.state is AssistantRuntimeLifecycleState.CLOSED,
                timeout=5000,
            )
        assert manager.close()
        manager.application_service.close()
        window.close()
        window.deleteLater()
    ((worker, thread),) = workers
    assert isinstance(worker, _ReplyWorker)
    qtbot.waitUntil(lambda: sip.isdeleted(worker), timeout=2000)
    qtbot.waitUntil(
        lambda: sip.isdeleted(thread) or not thread.isRunning(), timeout=2000
    )


@pytest.fixture
def product_manager(qtbot, unstarted_manager):
    manager = unstarted_manager
    runtime = manager.assistant_runtime
    assert runtime.start(launch_spec=local_test_launch_spec())
    assert manager.agent_controller is not None
    assert isinstance(manager.agent_controller.worker, _ReplyWorker)
    qtbot.waitUntil(lambda: runtime.current.phase is AssistantRuntimePhase.READY)
    return manager


class TestAgentManagerProductChatFlow:
    def test_assistant_publication_projection_does_not_acknowledge_desktop_delivery(
        self,
        qtbot,
        product_manager,
    ) -> None:
        manager = product_manager
        service = manager.application_service
        publication = service.get_view_publication()
        delivery = service.notify_delivery(
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            publication,
        )

        assert delivery is ObserverDeliveryStatus.UNACKNOWLEDGED
        assert not service._view_event_publisher.has_delivered_revision(
            publication.revision
        )
        assert manager.assistant_status_projection is not None
        assert (
            manager.assistant_status_projection.publication_revision
            == publication.revision
        )

    def test_background_queued_render_failure_retries_and_delivers_terminal_once(
        self,
        qtbot,
        product_manager,
    ):
        from XBrainLab.backend.training.trainer import Trainer
        from XBrainLab.ui.application_publication_renderer import (
            DesktopApplicationPublicationRenderer,
        )

        manager = product_manager
        service = manager.application_service
        render_projection = manager._render_assistant_status_projection
        assistant_render_results: list[bool] = []
        desktop_render_results: list[bool] = []

        def render_after_one_failure(projection):
            rendered = bool(assistant_render_results)
            assistant_render_results.append(rendered)
            if not rendered:
                return False
            return render_projection(projection)

        def render_desktop_after_one_failure(_publication):
            rendered = bool(desktop_render_results)
            desktop_render_results.append(rendered)
            return rendered

        desktop_renderer = DesktopApplicationPublicationRenderer(
            service=service,
            render_publication=render_desktop_after_one_failure,
            parent=manager,
        )
        manager._application_publication_coordinator._render_status = (
            render_after_one_failure
        )
        trainer = Trainer([])
        service.study.training_manager.trainer = trainer
        trainer.run(interact=False)
        terminal_events: list[TrainingLifecycleEvent] = []
        service.training.subscribe(
            "training_terminal_published",
            terminal_events.append,
        )
        publish_results: list[bool] = []
        worker = Thread(
            target=lambda: publish_results.append(
                service.publication_lifecycle.publish_training_terminal_state()
            ),
            name="training-terminal-publication-test",
        )

        worker.start()
        worker.join(timeout=2.0)

        assert worker.is_alive() is False
        assert publish_results == [False]
        assert terminal_events == []

        qtbot.waitUntil(lambda: len(terminal_events) == 1, timeout=2_000)

        publication = service.get_view_publication()
        delivery = service.training_publications.training_delivery_state()
        assert assistant_render_results == [False, True]
        assert desktop_render_results == [False, True]
        assert manager.assistant_status_projection.publication_revision == (
            publication.revision
        )
        assert service._view_event_publisher.has_delivered_revision(
            publication.revision
        )
        assert terminal_events[0].publication_revision == publication.revision
        assert delivery.pending_count == 0
        assert delivery.delivered_count == 1

        qtbot.wait(100)

        assert len(terminal_events) == 1
        assert (
            service.training_publications.training_delivery_state().delivered_count == 1
        )
        desktop_renderer.cleanup()

    def test_product_next_steps_use_data_interpretation_in_empty_state(self, agent_mgr):
        service = agent_mgr.application_service

        projection = build_assistant_status_projection(
            service.get_view_publication(),
        )

        assert "Suggested next action:" in projection.tooltip
        assert "load_data" not in projection.tooltip
        assert "attach_labels" not in projection.tooltip

    def test_product_next_steps_leave_raw_preparation_choice_open(self):
        state = replace(
            ApplicationStateSnapshot.empty(),
            pipeline_stage="data_loaded",
            active_dataset=ActiveDatasetSnapshot(
                has_datasets=False,
                has_epoch_data=False,
                has_preprocessed_data=False,
                has_raw_data=True,
            ),
        )
        projection = build_assistant_status_projection(
            _status_publication(state, generation=1, revision=1)
        )

        assert "Suggested next action: none" in projection.tooltip
        assert "Required choices:" not in projection.tooltip

    @pytest.mark.parametrize("keyboard", [False, True], ids=["panel", "enter"])
    def test_normal_chat_response_product_flow(self, qtbot, product_manager, keyboard):
        manager = product_manager
        panel = manager.chat_panel
        composer = panel.input_field
        new_chat_requests = QSignalSpy(
            manager.chat_dock.new_conversation_button.clicked
        )
        if keyboard:
            manager.main_window.show()
            manager.chat_dock.show()
            composer.setFocus()
            qtbot.waitUntil(composer.hasFocus)
        composer.setText("hello")
        if keyboard:
            qtbot.keyClick(composer, Qt.Key.Key_Return)
        else:
            panel._on_send()
        assert manager._assistant_turn_state.lease is not None
        prompt = {"role": "user", "content": "hello"}
        assert manager.chat_controller.messages == [prompt]
        qtbot.waitUntil(lambda: manager._assistant_turn_state.lease is None)

        first, reply = manager.chat_controller.messages
        assert first == prompt
        assert [
            m["content"]
            for m in manager.agent_controller.history
            if m["role"] == "user"
        ] == ["hello"]
        bubbles = panel.findChildren(MessageBubble)
        assert bubbles and "Hello from XBrainLab" in bubbles[-1].get_text()
        assert bubbles[-1].get_text() == reply["content"]
        assert manager.chat_controller.is_processing is False
        assert panel.is_processing is False
        if keyboard:
            qtbot.waitUntil(composer.hasFocus)
            qtbot.keyClicks(composer, "   ")
            assert composer.text() == "   "
            assert len(new_chat_requests) == 0

    def test_local_unavailable_first_open_is_visible_with_real_panel(
        self, local_manager, backend_check
    ):
        manager = local_manager
        assert manager.chat_dock is not None
        backend_check.return_value = _LocalBackendStatus(
            False, "Model cache not found."
        )
        manager.toggle()

        assert manager.chat_controller.messages == []
        assert manager.chat_panel.runtime_state_title.text() == (
            "Assistant unavailable"
        )
        assert manager.chat_panel.runtime_state_widget.isHidden() is False
        assert (
            manager.chat_panel.runtime_state_detail.text()
            == MISSING_MODEL_NOTICE.removeprefix("Assistant unavailable: ")
        )
        assert "Model cache not found" not in (
            manager.chat_panel.runtime_state_detail.text()
        )
        assert manager.chat_dock.isHidden() is False
