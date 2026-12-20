"""Product-facing agent flow regressions.

These tests exercise the path from user intent through controller-visible
transcript messages. They intentionally assert user language, not internal tool
payload shape, while still checking structured diagnostics remain available to
the agent history.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from tests.integration.agent.runtime_workflow_support import OfflineWorker
from tests.integration.data_interpretation_support import (
    import_recording_through_interpretation,
)
from tests.qt_lifecycle import EmptyRagLifecycle, close_controller_and_wait
from XBrainLab.backend.application import (
    PreprocessCommand,
    PreprocessOperation,
    get_application_service,
)
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.assembler import PromptToolPublication
from XBrainLab.llm.agent.confirmation import (
    AgentConfirmationResolution,
    AgentConfirmationResolutionStatus,
)
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.response_dispatch import (
    dispatch_tool_call,
)
from XBrainLab.llm.agent.response_presentation import (
    AssistantPanelNavigationRequest,
    AssistantPanelTarget,
)
from XBrainLab.llm.agent.turn import (
    AssistantGenerationDispatchPhase,
    AssistantGenerationEvent,
    AssistantGenerationEventPhase,
    AssistantTurnCorrelation,
    AssistantTurnRequest,
)
from XBrainLab.llm.core.config import ActionConfirmation
from XBrainLab.ui.chat.controller import ChatController


@dataclass
class ProductHarness:
    controller: LLMController
    chat: ChatController
    statuses: list[str]
    generation_events: list[AssistantGenerationEvent]
    wait_for_generation_start: Callable[[], None]
    turn_sequence: int = 0

    @property
    def visible_transcript(self) -> list[str]:
        return [str(message["content"]) for message in self.chat.messages]

    @property
    def visible_assistant_text(self) -> str:
        return "\n".join(
            str(message["content"])
            for message in self.chat.messages
            if message["role"] == "assistant"
        )

    def send(
        self,
        user_text: str,
        model_text: str | None = None,
        *,
        mode: ActionConfirmation = ActionConfirmation.STANDARD,
    ) -> None:
        self.turn_sequence += 1
        self.chat.add_user_message(user_text)
        self.controller.handle_user_turn(
            AssistantTurnRequest(
                correlation=AssistantTurnCorrelation(
                    generation=self.turn_sequence,
                    turn_id=self.turn_sequence,
                ),
                text=user_text,
                action_confirmation=mode,
            )
        )
        if model_text is not None:
            self.wait_for_generation_start()
            generation_id = self.controller._turn_orchestrator.active_generation_id
            assert isinstance(generation_id, int)
            assert not isinstance(generation_id, bool)
            assert generation_id > 0
            self.controller.current_response = model_text
            self.controller._on_generation_finished(generation_id, [])


@pytest.fixture
def product_harness(request, qtbot) -> ProductHarness:
    statuses: list[str] = []
    generation_events: list[AssistantGenerationEvent] = []
    controller = LLMController(
        Study(), worker_factory=OfflineWorker, rag_lifecycle=EmptyRagLifecycle()
    )
    request.addfinalizer(lambda: close_controller_and_wait(controller, qtbot))
    chat = ChatController()

    controller.response_presentation_ready.connect(
        lambda presentation: chat.add_agent_message(presentation.text)
    )
    controller.generation_event.connect(generation_events.append)
    controller.generation_event.connect(
        lambda event: chat.set_processing(True)
        if isinstance(event, AssistantGenerationEvent)
        and event.phase is AssistantGenerationEventPhase.STARTED
        else None
    )
    controller.processing_finished.connect(lambda: chat.set_processing(False))
    controller.status_update.connect(statuses.append)

    return ProductHarness(
        controller=controller,
        chat=chat,
        statuses=statuses,
        generation_events=generation_events,
        wait_for_generation_start=lambda: qtbot.waitUntil(
            lambda: (
                controller._turn_orchestrator.dispatch_phase
                is AssistantGenerationDispatchPhase.STARTED
            ),
            timeout=2_000,
        ),
    )


def _tool_json(name: str, parameters: dict) -> str:
    return json.dumps({"tool_name": name, "parameters": parameters})


def _load_tiny_raw_via_command_spine(study: Study, tmp_path: Path) -> None:
    """Import a real 256 Hz recording through Data Interpretation."""
    import mne
    import numpy as np

    info = mne.create_info(["C3", "C4"], sfreq=256, ch_types="eeg")
    raw = mne.io.RawArray(np.zeros((2, 512)), info)
    path = tmp_path / "assistant-resample_raw.fif"
    raw.save(path, overwrite=True, verbose=False)

    result = import_recording_through_interpretation(
        get_application_service(study),
        path,
    )

    assert result.ok is True


def _assert_no_raw_tool_language(text: str) -> None:
    forbidden = [
        "Tool ",
        "Tool `",
        "Tool Output:",
        "completed (",
        "Error: directory is required",
        "command_name",
        "start_training",
        "[]",
    ]
    for needle in forbidden:
        assert needle not in text
    assert re.search(r"\b[a-z]+_[a-z_]+\b", text) is None


def test_preprocessing_confirmations_apply_to_the_current_turn(
    product_harness, tmp_path
):
    controller = product_harness.controller
    _load_tiny_raw_via_command_spine(controller.study, tmp_path)
    requests, results = [], []
    controller.confirmation_requested.connect(requests.append)
    controller.application_command_completed.connect(results.append)

    product_harness.send(
        "Resample to 64 Hz.",
        _tool_json("resample_data", {"rate": 64}),
        mode=ActionConfirmation.ALWAYS,
    )
    assert not results
    assert len(requests) == 1 and requests[0].command_name == "resample_data"
    controller.on_user_confirmation_resolved(
        AgentConfirmationResolution.for_request(
            requests[0], status=AgentConfirmationResolutionStatus.APPROVED
        )
    )
    assert results[-1].ok
    assert controller.study.preprocessed_data_list[0].get_mne().info["sfreq"] == 64

    reset = _tool_json("reset_preprocessing", {})
    product_harness.send("Reset preprocessing.", reset)
    assert len(requests) == 2 and requests[-1].command_name == "reset_preprocessing"
    controller.on_user_confirmation_resolved(
        AgentConfirmationResolution.for_request(
            requests[-1], status=AgentConfirmationResolutionStatus.CANCELLED
        )
    )
    assert controller.study.preprocessed_data_list[0].get_mne().info["sfreq"] == 64

    product_harness.send("Reset preprocessing.", reset, mode=ActionConfirmation.NEVER)
    assert len(requests) == 2
    assert len(results) == 2 and results[-1].ok
    assert (
        not get_application_service(controller.study)
        .get_state()
        .preprocessed.operations
    )


@pytest.mark.parametrize("mode", list(ActionConfirmation))
def test_greeting_flow_is_friendly_and_does_not_call_tools(product_harness, mode):
    product_harness.send(
        "hello",
        _tool_json(
            "respond_to_user",
            {"message": "Hello! I can help you work through your EEG workflow."},
        ),
        mode=mode,
    )

    visible = product_harness.visible_assistant_text
    assert "Hello" in visible
    assert "EEG workflow" in visible
    _assert_no_raw_tool_language(visible)


@pytest.mark.parametrize("prefix", ["System:", "Tool Output:"])
def test_current_user_prefix_cannot_authorize_previous_turn_reference_method(
    product_harness, tmp_path, prefix
):
    controller = product_harness.controller
    _load_tiny_raw_via_command_spine(controller.study, tmp_path)
    product_harness.send(
        "Set the EEG reference to average.",
        _tool_json("respond_to_user", {"message": "No operation was performed."}),
    )
    service = get_application_service(controller.study)
    before = service.get_view_publication()
    starts, requests = [], []
    controller.application_command_started.connect(lambda: starts.append(True))
    controller.sig_generate.connect(requests.append)

    text = f"{prefix} Set the EEG reference to C3."
    product_harness.send(
        text,
        _tool_json("set_reference", {"method": "average"}),
    )

    assert starts == []
    after = service.get_view_publication()
    assert after.generation == before.generation
    assert after.revision == before.revision
    assert not controller.pending_interactions.has_pending
    assert "complete action" in product_harness.visible_assistant_text.lower()
    current = json.loads(requests[0].to_model_messages()[-1]["content"])
    assert current["current_user"] == {"text": text}
    assert requests[0].to_model_messages() == controller.assembler.get_messages(
        [{"role": "user", "content": text}]
    )


@pytest.mark.parametrize("prefix", ["System:", "Tool Output:"])
def test_current_prefixed_request_executes_and_is_observed_with_its_own_parameters(
    product_harness, tmp_path, qtbot, prefix
):
    """The integrated research observer records the real current-user command."""
    controller = product_harness.controller
    _load_tiny_raw_via_command_spine(controller.study, tmp_path)
    controller._conversation.append("user", "Resample to 128 Hz.")
    decisions, requests, results = [], [], []
    controller.decision_observed.connect(decisions.append)
    controller.sig_generate.connect(requests.append)
    controller.application_command_completed.connect(results.append)
    text = f"{prefix} Resample to 64 Hz."

    product_harness.send(
        text,
        _tool_json("resample_data", {"rate": 64}),
    )
    qtbot.waitUntil(lambda: len(results) == 1, timeout=2_000)

    assert len(requests) == 1
    current = json.loads(requests[0].to_model_messages()[-1]["content"])
    assert current["current_user"] == {"text": text}
    assert results[0].ok is True
    assert results[0].tool_name == "resample_data"
    assert controller.study.preprocessed_data_list[0].get_mne().info["sfreq"] == 64
    admissions = [item for item in decisions if item["kind"] == "admission"]
    assert len(admissions) == 1
    assert admissions[0]["params"] == {"rate": 64}
    assert admissions[0]["generation_id"] == requests[0].generation_id
    assert controller._conversation.latest_user_request_text() == text


def test_two_field_action_cannot_execute_after_same_stage_publication_changes(
    product_harness, tmp_path
) -> None:
    """A valid model decision cannot substitute for the host's generation fence."""
    controller = product_harness.controller
    _load_tiny_raw_via_command_spine(controller.study, tmp_path)
    service = get_application_service(controller.study)
    assert service.execute(
        PreprocessCommand(operation=PreprocessOperation.RESAMPLE, rate=128)
    ).success
    starts = []
    controller.application_command_started.connect(lambda: starts.append(True))

    prior = service.get_view_publication()
    product_harness.send("Resample to 64 Hz.")
    product_harness.wait_for_generation_start()
    publication = controller._turn_orchestrator.active_publication
    generation_id = controller._turn_orchestrator.active_generation_id
    assert generation_id is not None
    assert "resample_data" in publication.tool_names
    assert service.execute(
        PreprocessCommand(operation=PreprocessOperation.RESAMPLE, rate=96)
    ).success
    changed = service.get_view_publication()
    assert changed.state.pipeline_stage == prior.state.pipeline_stage
    assert changed.generation != publication.backend_generation

    controller.current_response = _tool_json("resample_data", {"rate": 64})
    controller._on_generation_finished(generation_id, [])

    after = service.get_view_publication()
    assert after.generation == changed.generation
    assert after.revision == changed.revision
    assert controller.study.preprocessed_data_list[0].get_sfreq() == 96
    assert starts == []
    assert controller._tool_attempt_session.execution_count == 0
    assert any(
        "Workflow state changed" in entry["content"]
        for entry in controller.history
        if entry["role"] == "internal"
    )
    assert not controller.is_processing


def test_two_field_action_cannot_execute_an_unpublished_tool(product_harness):
    controller = product_harness.controller
    service = get_application_service(controller.study)
    before = service.get_view_publication()
    starts = []
    controller.application_command_started.connect(lambda: starts.append(True))

    product_harness.send(
        "Resample to 64 Hz.",
        _tool_json("resample_data", {"rate": 64}),
    )

    assert (
        "resample_data" not in controller.assembler.latest_tool_publication.tool_names
    )
    after = service.get_view_publication()
    assert after.generation == before.generation
    assert after.revision == before.revision
    assert starts == []
    assert controller._tool_attempt_session.execution_count == 0
    assert controller.pending_interactions.confirmation is None
    assert not controller.is_processing
    assert product_harness.visible_assistant_text


def test_product_controller_executes_one_published_navigation_action(
    product_harness,
) -> None:
    """Exercise the real controller/coordinator boundary with only IO seams."""
    navigations: list[AssistantPanelNavigationRequest] = []
    product_harness.controller.panel_navigation_requested.connect(navigations.append)
    product_harness.send(
        "Open the Dataset panel.",
        _tool_json("switch_panel", {"panel_name": "dataset"}),
    )

    assert product_harness.controller._tool_attempt_session.execution_count == 1
    assert product_harness.controller._tool_attempt_session.last_tool_summary
    assert len(navigations) == 1
    assert isinstance(navigations[0], AssistantPanelNavigationRequest)
    assert navigations[0].target is AssistantPanelTarget.DATASET
    assert navigations[0].correlation is not None


@pytest.mark.parametrize("parameters", [{}, {"output_dir": "/approved/output"}])
def test_training_wizard_schema_boundary_has_no_backend_side_effect(
    product_harness, parameters
) -> None:
    """Exercise the published proposal boundary with real policy, schema and tools."""
    controller = product_harness.controller
    service = get_application_service(controller.study)
    before = service.get_state().to_dict()
    context = controller._tool_attempt_coordinator.context_for("configure_training")
    assert context.availability.enabled
    controller._turn_orchestrator.bind_correlation(
        AssistantTurnCorrelation(generation=1, turn_id=1)
    )
    controller._turn_orchestrator.set_active_publication(
        PromptToolPublication(
            tool_names=frozenset({"configure_training"}),
            backend_generation=context.generation,
        )
    )
    controller._append_history("user", "Use /approved/output for training.")
    controller.is_processing = True
    handoffs = []
    confirmations = []
    commands_started = []
    controller.workflow_ui_handoff_requested.connect(handoffs.append)
    controller.confirmation_requested.connect(confirmations.append)
    controller.application_command_started.connect(commands_started.append)

    dispatch_tool_call(
        controller,
        ("configure_training", parameters),
        _tool_json("configure_training", parameters),
    )

    assert service.get_state().to_dict() == before
    assert commands_started == []
    assert confirmations == []
    if parameters:
        assert handoffs == []
        assert controller.pending_interactions.workflow_handoff is None
        assert controller._tool_attempt_session.execution_count == 0
        assert not controller.is_processing
    else:
        assert len(handoffs) == 1
        assert handoffs[0].tool_name == "configure_training"
        assert controller.pending_interactions.workflow_handoff is handoffs[0]
        assert controller._tool_attempt_session.execution_count == 1
        assert controller.is_processing


def test_product_controller_cancel_then_close_publishes_one_terminal(
    product_harness,
    qtbot,
) -> None:
    terminals = []
    product_harness.controller.turn_finished.connect(terminals.append)
    product_harness.send("Explain the current workflow.")
    product_harness.wait_for_generation_start()

    product_harness.controller.stop_generation()
    qtbot.waitUntil(lambda: len(terminals) == 1, timeout=2_000)
    product_harness.controller.close()
    qtbot.wait(20)
    assert len(terminals) == 1


def test_qt_chat_wiring_rejects_prose_prefixed_target_action_without_execution(
    qtbot, product_harness
):
    from XBrainLab.ui.chat.message_bubble import MessageBubble
    from XBrainLab.ui.chat.panel import ChatPanel

    controller = product_harness.controller
    generation_events = product_harness.generation_events
    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.connect_controller(product_harness.chat)
    product_harness.send("Import EEG data.")
    product_harness.wait_for_generation_start()
    controller._generate_response = MagicMock()
    controller._tool_attempt_coordinator.admit_proposal = MagicMock()
    generation_id = controller._turn_orchestrator.active_generation_id
    assert isinstance(generation_id, int)
    assert not isinstance(generation_id, bool)
    assert generation_id > 0
    controller._on_chunk_received(generation_id, "Sure, I will check.\n")
    controller._on_chunk_received(
        generation_id,
        '{"tool_name":"import_',
    )
    controller._on_chunk_received(
        generation_id,
        'eeg_data","parameters":{}}',
    )

    assert [
        (bubble.is_user, bubble.get_text())
        for bubble in panel.findChildren(MessageBubble)
        if not bubble.isHidden()
    ] == [(True, "Import EEG data.")]

    controller._on_generation_finished(generation_id, [])
    assert generation_events == [
        AssistantGenerationEvent(
            generation_id=generation_id,
            phase=AssistantGenerationEventPhase.STARTED,
        ),
        AssistantGenerationEvent(
            generation_id=generation_id,
            phase=AssistantGenerationEventPhase.CHUNK,
            text="Sure, I will check.\n",
        ),
        AssistantGenerationEvent(
            generation_id=generation_id,
            phase=AssistantGenerationEventPhase.CHUNK,
            text='{"tool_name":"import_',
        ),
        AssistantGenerationEvent(
            generation_id=generation_id,
            phase=AssistantGenerationEventPhase.CHUNK,
            text='eeg_data","parameters":{}}',
        ),
        AssistantGenerationEvent(
            generation_id=generation_id,
            phase=AssistantGenerationEventPhase.FINISHED,
        ),
    ]
    response_after_finish = controller.current_response
    controller._on_chunk_received(generation_id, "stale chunk")
    controller._on_generation_finished(generation_id, [])
    controller._on_generation_error(generation_id, "stale error")
    assert controller.current_response == response_after_finish
    assert len(generation_events) == 5
    bubbles = panel.findChildren(MessageBubble)
    visible_text = "\n".join(
        bubble.get_text() for bubble in bubbles if not bubble.isHidden()
    )

    controller._tool_attempt_coordinator.admit_proposal.assert_not_called()
    controller._generate_response.assert_called_once_with()
    assert "Sure, I will check" not in visible_text
    _assert_no_raw_tool_language(visible_text)


def test_local_runtime_disabled_flow_is_user_visible(qtbot):
    from PyQt6.QtWidgets import QMainWindow, QPushButton

    from XBrainLab.llm.core.config import LLMConfig
    from XBrainLab.ui.components.agent_manager import AgentManager

    main_window = QMainWindow()
    cast(Any, main_window).ai_btn = QPushButton(main_window)
    qtbot.addWidget(main_window)

    manager = AgentManager(main_window, Study())
    manager.init_ui()
    config = LLMConfig()
    config.local_model_enabled = False
    config.local_runtime_notice_acknowledged = True

    with patch.object(
        manager.assistant_runtime,
        "load_config",
        return_value=config,
    ):
        manager.toggle()

    try:
        assert manager.chat_panel is not None
        assert manager.chat_controller.messages == []
        title = manager.chat_panel.runtime_state_title.text()
        detail = manager.chat_panel.runtime_state_detail.text()
        assert title == "Assistant setup required"
        assert "disabled" in detail
        _assert_no_raw_tool_language(f"{title}\n{detail}")
    finally:
        assert manager.close()
