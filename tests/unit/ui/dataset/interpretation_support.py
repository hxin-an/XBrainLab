"""Qt test hosts and command outcomes for the import worker boundary."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import call

from PyQt6 import QtCore
from PyQt6.QtWidgets import QMainWindow, QWidget

from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    ChangedState,
    CommandResult,
    ErrorType,
    get_application_service,
)
from XBrainLab.backend.application.capabilities import (
    build_capability_policy,
)
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    InterpretationStateSnapshot,
    VisualizationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import (
    ApplicationViewPublication,
    InterpretationReviewIdentity,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.dialogs.dataset import (
    data_interpretation_preview_dialog,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionEvent,
    InteractionCompletionSession,
    InteractionStatus,
    bind_interaction_completion,
)
from XBrainLab.ui.panels.dataset import (
    import_commands,
)
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    _InterpretationReviewState,
    _ReviewSource,
)


class _ImportPanel(QWidget):
    """Minimal dataset surface for tests without the product sidebar."""

    def __init__(self, study: Study):
        super().__init__()
        self.study = study
        self.application_runtime = application_capabilities.ApplicationUiRuntime(study)
        self.busy_states: list[bool] = []

    def set_busy(self, busy: bool):
        self.busy_states.append(busy)


def _command_replies(monkeypatch, handler, *results, pause_last=None):
    """Keep real registration and terminal delivery around controlled replies."""
    commands = []
    service = get_application_service(handler.panel.application_runtime.study)

    def execute(command, *, expected_publication_generation, operation_id, **_kwargs):
        assert operation_id
        commands.append(
            call(command)
            if expected_publication_generation is None
            else call(
                command, expected_publication_generation=expected_publication_generation
            )
        )
        result = results[len(commands) - 1]
        assert command.name.value == result.command_name
        if pause_last and len(commands) == len(results):
            pause_last()
        return result

    monkeypatch.setattr(service, "_execute_command", execute)
    return commands


def _use_preview_dialog(monkeypatch, dialog_type):
    monkeypatch.setattr(
        data_interpretation_preview_dialog,
        "DataInterpretationPreviewDialog",
        dialog_type,
    )


def _submit_preview_dialog(monkeypatch, result):
    """Stand in for the modal boundary when testing coordinator continuations."""

    class Submitted(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self):
            self.accept()
            return self.result()

        def get_result(self):
            return result

    _use_preview_dialog(monkeypatch, Submitted)


@contextmanager
def _record_handoff(request_id, command_name, *, enabled=True):
    """Observe terminal events from the actual Assistant completion session."""
    terminal: list[InteractionCompletionEvent] = []
    if not enabled:
        yield terminal
        return
    session = InteractionCompletionSession(
        request_id=request_id, command_name=command_name, on_terminal=terminal.append
    )
    with bind_interaction_completion(session):
        yield terminal


def _review_publication(
    *,
    generation: int = 9,
    scan_id: str = "scan-1",
    candidate_id: str = "candidate-2",
    interpretation_id: str | None = None,
    montage_preparation_state: str = "not_applicable",
) -> ApplicationViewPublication:
    state = replace(
        ApplicationStateSnapshot.empty(),
        interpretation=InterpretationStateSnapshot(
            has_scan_result=True,
            has_candidate=True,
            has_preview=True,
            has_validation_decision=True,
            has_applied_interpretation=interpretation_id is not None,
            latest_scan_id=scan_id,
            latest_candidate_id=candidate_id,
            latest_interpretation_id=interpretation_id,
        ),
        visualization=VisualizationStateSnapshot(
            montage_preparation_state=montage_preparation_state,
        ),
    )
    return ApplicationViewPublication(
        generation=generation,
        state=state,
        capabilities=build_capability_policy(state),
    )


def _publish_review(handler, **fields) -> ApplicationViewPublication:
    """Commit a detached review through the real store, including its generation."""
    service = get_application_service(handler.panel.application_runtime.study)
    current = service.get_view_publication()
    service._view_coordinator._store.publish(
        _review_publication(**fields).state, current.training_boundary
    )
    return service.get_view_publication()


def _success_result(command_name: str, **diagnostics: Any) -> CommandResult:
    return CommandResult.success_result(
        command_name=command_name,
        message="ok",
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        diagnostics=diagnostics,
    )


def _successful_review_result() -> CommandResult:
    return _success_result(
        "review_interpretation",
        scan_result={"scan_id": "scan-1"},
        preview={"summary": "ready"},
        candidate={"candidate_id": "candidate-1"},
        validation_decision={"candidate_id": "candidate-1", "decision": "safe"},
    )


def _recoverable_failure(command_name, error_type, message, **diagnostics):
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=ApplicationStateSnapshot.empty(),
        changed_state=ChangedState(),
        error_type=error_type,
        recoverable=True,
        diagnostics=diagnostics,
    )


def _cancelled_result(command_name: str = "apply_interpretation") -> CommandResult:
    return _recoverable_failure(
        command_name,
        ErrorType.CANCELLED,
        "The operation was cancelled.",
        state_preserved=True,
    )


def _resource_confirmation_result(
    token: str | None,
    *,
    command_name: str = "apply_interpretation",
    challenge_command_name: str | None = None,
) -> CommandResult:
    applying = command_name == "apply_interpretation"
    message = (
        "Estimated RAM requires confirmation."
        if applying
        else "External label preview may use substantial RAM."
    )
    preflight: dict[str, Any] = {
        "schema_version": 1,
        "risk_level": "warning",
        "requires_confirmation": True,
        "message": message,
    }
    if token is not None:
        preflight["confirmation_challenge"] = {
            "schema_version": 1,
            "challenge_id": token,
            "command_name": challenge_command_name or command_name,
            "scope_fingerprint": "scope-1",
            "ttl_seconds": 120.0,
            "candidate_id": "candidate-1" if applying else None,
            "configuration_fingerprint": None if applying else "configuration-1",
            "preflight_fingerprint": "preflight-1",
        }
    return _recoverable_failure(
        command_name,
        ErrorType.CONFIRMATION_REQUIRED,
        message,
        resource_preflight=preflight,
    )


def _confirmed_retry(command, token):
    return replace(
        command, resource_preflight_confirmed=True, resource_preflight_token=token
    )


def _resource_blocking_result(
    command_name: str = "apply_interpretation",
) -> CommandResult:
    message = "Dataset is too large to load safely."
    return _recoverable_failure(
        command_name,
        ErrorType.PRECONDITION,
        message,
        resource_preflight={
            "risk_level": "blocking",
            "requires_confirmation": False,
            "message": message,
        },
    )


def _review_state(generation: int = 0) -> _InterpretationReviewState:
    return _InterpretationReviewState(
        scan={"scan_id": "scan-1"},
        preview={},
        candidate={"candidate_id": "candidate-1"},
        identity=InterpretationReviewIdentity(generation, "scan-1", "candidate-1"),
        decision={"candidate_id": "candidate-1", "decision": "safe"},
    )


class _ImportWindow(QMainWindow):
    def __init__(self, study: Study):
        super().__init__()
        self.study = study
        self.application_runtime = application_capabilities.ApplicationUiRuntime(study)
        self.resize(1180, 760)


def _submit_edit(monkeypatch, handler, choices, resume_step=None):
    result = {"confirmed": resume_step != "Match Labels", "choices": choices}
    if resume_step is not None:
        result["resume_step"] = resume_step
    _submit_preview_dialog(monkeypatch, result)
    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(17),
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    _drain_deferred_deletes()


def _apply_review(handler, generation=0, *, save_recipe=False):
    return handler._data_interpretation._apply_interpretation_async(
        _review_state(generation),
        {"confirmed": True, "save_recipe": save_recipe},
    )


def _assert_only_initial_apply(commands, generation=0):
    assert commands == [
        call(
            ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
            expected_publication_generation=generation,
        )
    ]


def _drain_deferred_deletes():
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtCore.QCoreApplication.processEvents()


def _save_reviewed_recipe(handler):
    import_commands.save_recipe(
        handler._data_interpretation.surface,
        InterpretationReviewIdentity(9, "scan-1", "candidate-2"),
        "applied",
    )


def _answer_resource_question(monkeypatch, *, confirm=True):
    """Drive the product confirmation buttons, leaving other alerts untouched."""
    questions = []
    original = modal_presentation.ModalAlertDialog.exec

    def answer(dialog):
        if not dialog.is_confirmation:
            return original(dialog)
        button = dialog.confirm_button if confirm else dialog.cancel_button
        assert button is not None and button.isEnabled()
        questions.append((dialog.windowTitle(), button.text()))
        button.click()
        return dialog.result()

    monkeypatch.setattr(modal_presentation.ModalAlertDialog, "exec", answer)
    return questions
