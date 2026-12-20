"""Synchronous transport for testing lifecycle decisions at the Qt boundary."""

from typing import Any, cast

from PyQt6.QtCore import QObject, pyqtSignal

from XBrainLab.llm.agent.confirmation import AgentConfirmationResolution
from XBrainLab.llm.agent.response_presentation import AssistantPanelNavigationRequest
from XBrainLab.llm.agent.turn import AssistantDebugToolRequest, AssistantTurnRequest
from XBrainLab.llm.agent.ui_handoff import WorkflowUiHandoffResolution
from XBrainLab.llm.core.runtime_selection import AssistantRuntimeLaunchSpec
from XBrainLab.ui.components.assistant_command_dispatcher import (
    AssistantCommandDispatcher,
)


class RuntimeController(QObject):
    runtime_state_changed = pyqtSignal(object)
    turn_finished = pyqtSignal(object)
    pending_confirmation_id: str | None = None
    closed = False

    def close(self) -> bool:
        self.closed = True
        return True


class RecordingDispatcher(AssistantCommandDispatcher):
    """Use real typed commands and Qt signals without starting a worker thread."""

    def __init__(self, *, failure: str = "") -> None:
        super().__init__()
        self.failure = failure
        self.bound_controller: RuntimeController | None = None
        self.bind_calls = 0
        self.closed = False
        self.outcomes: dict[str, bool | None] = {}
        self.launch_specs: list[AssistantRuntimeLaunchSpec] = []
        self.models: list[AssistantRuntimeLaunchSpec] = []
        self.turn_requests: list[AssistantTurnRequest] = []
        self.confirmation_resolutions: list[AgentConfirmationResolution] = []
        self.handoff_resolutions: list[WorkflowUiHandoffResolution] = []
        self.debug_requests: list[AssistantDebugToolRequest] = []
        self.navigation_resolutions: list[
            tuple[AssistantPanelNavigationRequest, bool]
        ] = []
        self.calls: list[str] = []
        self.initialize_requested.connect(self.launch_specs.append)
        self.model_requested.connect(self.models.append)
        self.input_requested.connect(self.turn_requests.append)
        self.confirmation_requested.connect(self.confirmation_resolutions.append)
        self.workflow_ui_handoff_resolved_requested.connect(
            self.handoff_resolutions.append
        )
        self.debug_requested.connect(self.debug_requests.append)
        self.panel_navigation_resolved_requested.connect(
            lambda request, success: self.navigation_resolutions.append(
                (request, success)
            )
        )

    def bind(self, controller: object) -> None:
        if self.failure == "bind":
            raise RuntimeError("bind failed")
        self.bind_calls += 1
        self.bound_controller = cast(RuntimeController, controller)

    @property
    def submissions(self) -> list[str]:
        return [request.text for request in self.turn_requests]

    def _emit_command(self, signal, method_name: str, *args: Any) -> bool:
        if self.failure == method_name:
            raise RuntimeError(f"{method_name} failed")
        self.calls.append(method_name)
        # Signal listeners record attempts. Only accepted commands reach the controller.
        signal.emit(*args)
        delivered = self.outcomes.get(method_name, True)
        if delivered is True and method_name == "on_user_confirmation_resolved":
            assert self.bound_controller is not None
            self.bound_controller.pending_confirmation_id = None
        return cast(bool, delivered)

    def close(self) -> bool:
        self.closed = True
        return self.bound_controller is None or self.bound_controller.close()
