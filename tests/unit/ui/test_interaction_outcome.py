"""Tests for the UI-neutral interaction completion contract."""

from __future__ import annotations

import gc
from unittest.mock import MagicMock
from weakref import ref

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QWidget

from XBrainLab.backend.application.results import (
    ChangedState,
    CommandResult,
    ErrorType,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionEvent,
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionOutcome,
    InteractionStatus,
    current_interaction_completion,
    reserve_interaction_continuation,
)


def _result(*, failed: bool = False) -> CommandResult:
    if failed:
        return CommandResult.failure_result(
            command_name="create_epoch",
            message="Epoch creation failed.",
            state={},
            changed_state=ChangedState(),
            error_type=ErrorType.PREPROCESSING,
            recoverable=True,
        )
    return CommandResult.success_result(
        command_name="create_epoch",
        message="Epoch creation completed.",
        state={},
        changed_state=ChangedState(epoch_changed=True),
    )


def _named_result(command_name: str, *, failed: bool = False) -> CommandResult:
    if failed:
        return CommandResult.failure_result(
            command_name=command_name,
            message=f"{command_name} requires confirmation.",
            state={},
            changed_state=ChangedState(),
            error_type=ErrorType.CONFIRMATION_REQUIRED,
            recoverable=True,
        )
    return CommandResult.success_result(
        command_name=command_name,
        message=f"{command_name} completed.",
        state={},
        changed_state=ChangedState(raw_changed=True),
    )


def _completion_session(request_id: str, command: str):
    terminal: list[InteractionCompletionEvent] = []
    session = InteractionCompletionSession(
        request_id=request_id, command_name=command, on_terminal=terminal.append
    )
    return session, terminal


def test_async_acceptance_is_not_reported_as_completed():
    outcome = InteractionOutcome.accepted("Command scheduled.")

    assert outcome.status is InteractionStatus.ACCEPTED


def test_only_completed_outcome_reports_completed():
    outcome = InteractionOutcome.completed("Settings saved.")

    assert outcome.status is InteractionStatus.COMPLETED


def test_interaction_outcome_redacts_private_exception_context() -> None:
    private_path = "/srv/clinical/subject-17/events.tsv"

    outcome = InteractionOutcome.failed(
        f"Could not import {private_path}\r\nsubject_id=Alice-Smith."
    )

    assert private_path not in outcome.message
    assert "subject-17" not in outcome.message
    assert "Alice-Smith" not in outcome.message
    assert "events.tsv" in outcome.message
    assert "[REDACTED_PATH]" in outcome.message
    assert "[SUBJECT_REF:" in outcome.message
    assert "\n" not in outcome.message


def test_interaction_completion_event_redacts_private_exception_context() -> None:
    private_path = r"C:\Users\Alice\EEG\sub-P001\recording.edf"

    event = InteractionCompletionEvent(
        request_id="request-private",
        command_name="scan_source",
        status=InteractionCompletionStatus.FAILED,
        message=f"Could not inspect {private_path}; patient_id=Clinical-42.",
    )

    assert private_path not in event.message
    assert "sub-P001" not in event.message
    assert "Clinical-42" not in event.message
    assert ".edf" in event.message


def _start_command(
    session,
    *,
    command=None,
    context=None,
    on_result=lambda _result: None,
    on_error=None,
):
    callbacks = session.prepare_command(
        context=object() if context is None else context,
        result_command_name=command,
        on_result=on_result,
        on_error=on_error,
    )
    callbacks.mark_started(True)
    return callbacks


@pytest.mark.parametrize(
    "signal",
    ["result", "failure", "callback", "error", "finished", "cancel", "mismatch"],
)
def test_epoch_completion_is_correlated_and_terminal_once(signal):
    session, terminal = _completion_session("request-1", "create_epoch")
    received = []

    def deliver(result):
        received.append(result)
        if signal == "callback":
            raise RuntimeError("callback exploded")

    callbacks = _start_command(session, on_result=deliver, on_error=lambda _: None)
    if signal == "cancel":
        session.cancel("The pending settings command was cancelled.")
    elif signal == "error":
        callbacks.on_error((RuntimeError, RuntimeError("failed"), "traceback"))
    elif signal == "finished":
        callbacks.on_finished()
    elif signal == "mismatch":
        callbacks.on_result(
            CommandResult.success_result(
                "configure_dataset_split",
                "Wrong command completed.",
                {},
                ChangedState(datasets_changed=True),
            )
        )
    else:
        callbacks.on_result(_result(failed=signal == "failure"))

    [event] = terminal
    assert session.is_terminal
    assert event.request_id == "request-1"
    assert event.command_name == "create_epoch"
    if signal == "result":
        assert event.status is InteractionCompletionStatus.COMPLETED
    elif signal == "cancel":
        assert event.status is InteractionCompletionStatus.CANCELLED
    else:
        assert event.status is InteractionCompletionStatus.FAILED
    if signal == "callback":
        assert "callback" in event.message.lower()
        assert "exploded" not in event.message
    elif signal == "failure":
        assert event.message == "Epoch creation failed."
    elif signal == "mismatch":
        assert (
            event.message
            == "The asynchronous UI command result did not match the scheduled command."
        )
    elif signal == "finished":
        assert (
            event.message
            == "The asynchronous UI command finished without returning a result."
        )

    callbacks.on_result(_result())
    callbacks.on_finished()
    assert terminal == [event]
    if signal in {"result", "callback", "failure"}:
        assert received == [_result(failed=signal == "failure")]
    else:
        assert not received


@pytest.mark.parametrize("mode", ["inline", "deferred", "immediate"])
def test_retry_settles_only_once_after_successor(mode):
    pending = []

    def start(*args):
        assert current_interaction_completion() is session
        retry = _start_command(
            session,
            command="apply_interpretation",
            on_result=lambda _: InteractionOutcome.completed("Data imported."),
        )
        pending.append(retry)
        if mode == "immediate":
            retry.on_result(_named_result("apply_interpretation"))
        return InteractionOutcome.accepted("Confirmed retry started.")

    if mode == "inline":
        session, terminal = _completion_session("request-retry", "scan_source")
        initial = _start_command(
            session, command="review_interpretation", on_result=start
        )
        initial.on_result(_named_result("review_interpretation", failed=True))
    else:
        session, terminal, lease = _pending_retry("request-delayed")
        assert not terminal
        assert current_interaction_completion() is None
        assert lease.start(start)

    [retry] = pending
    if mode != "immediate":
        assert not session.is_terminal and not terminal
        retry.on_result(_named_result("apply_interpretation"))
    assert session.is_terminal
    retry.on_result(_named_result("apply_interpretation"))
    [event] = terminal
    assert event.status is InteractionCompletionStatus.COMPLETED
    assert event.message == "Data imported."


def test_rejected_confirmation_reports_cancelled_and_ignores_late_result() -> None:
    on_result = MagicMock(
        return_value=InteractionOutcome.cancelled("Import confirmation declined.")
    )
    session, terminal = _completion_session("request-cancel", "scan_source")
    callbacks = _start_command(
        session, command="review_interpretation", on_result=on_result
    )

    callbacks.on_result(_named_result("review_interpretation", failed=True))
    callbacks.on_result(_named_result("review_interpretation"))

    assert len(terminal) == 1
    assert terminal[0].status is InteractionCompletionStatus.CANCELLED
    assert terminal[0].message == "Import confirmation declined."
    on_result.assert_called_once()


def _pending_retry(request_id: str):
    session, terminal = _completion_session(request_id, "scan_source")
    leases = []

    def reserve(_result: CommandResult) -> InteractionOutcome:
        lease = reserve_interaction_continuation()
        assert lease is not None
        leases.append(lease)
        return InteractionOutcome.accepted("Confirmed retry queued.")

    callbacks = _start_command(
        session, command="apply_interpretation", on_result=reserve
    )
    callbacks.on_result(_named_result("apply_interpretation", failed=True))
    (lease,) = leases
    return session, terminal, lease


def test_reopened_review_can_pass_ownership_to_deferred_dialog_close() -> None:
    session, terminal, reopen = _pending_retry("review-reopened")
    assert session.reserve_continuation() is None
    pending = []

    def close_dialog() -> InteractionOutcome:
        successor = reserve_interaction_continuation()
        assert successor is not None
        pending.append(successor)
        return InteractionOutcome.accepted("Waiting for the dialog to close.")

    assert reopen.start(close_dialog)
    assert terminal == []
    session.cancel("The handoff was stopped.")
    assert not pending[0].start(lambda: pytest.fail("Cancelled review applied"))
    assert [event.status for event in terminal] == [
        InteractionCompletionStatus.CANCELLED
    ]


def test_retry_cannot_claim_an_unrelated_pending_continuation() -> None:
    session, terminal, retry = _pending_retry("unrelated-retry")
    callbacks = _start_command(
        session, on_result=lambda _result: InteractionOutcome.completed()
    )
    unrelated = session.reserve_continuation()
    assert unrelated is not None
    assert not retry.start(lambda: InteractionOutcome.accepted("No actual follow-up"))
    assert [event.status for event in terminal] == [InteractionCompletionStatus.FAILED]
    assert not unrelated.start(lambda: pytest.fail("Terminal handoff resumed"))


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            InteractionOutcome.blocked("Retry could not be started."),
            InteractionCompletionStatus.FAILED,
        ),
        (
            InteractionOutcome.cancelled("Confirmed retry was cancelled."),
            InteractionCompletionStatus.CANCELLED,
        ),
    ],
)
def test_unsuccessful_retry_consumes_the_lease(result, expected):
    _, terminal, lease = _pending_retry("request-retry")
    assert not lease.start(lambda: result)
    assert not lease.start(lambda: pytest.fail("retry repeated"))
    [event] = terminal
    assert event.status is expected
    assert event.message == result.message


def test_cancelled_session_invalidates_pending_retry_lease():
    session, terminal, lease = _pending_retry("request-stale-retry")
    session.cancel("The handoff was stopped.")
    assert not lease.start(lambda: pytest.fail("late retry"))
    [event] = terminal
    assert event.status is InteractionCompletionStatus.CANCELLED


def test_callback_claiming_follow_up_without_owner_fails_session() -> None:
    session, terminal = _completion_session("request-no-successor", "scan_source")
    callbacks = _start_command(
        session,
        command="review_interpretation",
        on_result=lambda _result: InteractionOutcome.accepted(
            "Retry was reported but not started."
        ),
    )

    callbacks.on_result(_named_result("review_interpretation", failed=True))

    assert len(terminal) == 1
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message == (
        "The UI command did not start its reported follow-up action."
    )


def test_continuation_cannot_be_reserved_without_an_active_command() -> None:
    session = InteractionCompletionSession(
        request_id="request-idle",
        command_name="scan_source",
        on_terminal=lambda _event: None,
    )

    assert session.reserve_continuation() is None


def test_deleted_async_context_fails_pending_session(qtbot) -> None:
    owner = QWidget()
    qtbot.addWidget(owner)
    session, terminal = _completion_session("request-1", "create_epoch")
    callbacks = _start_command(session, context=owner)

    owner.deleteLater()
    qtbot.waitUntil(lambda: bool(terminal))

    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert session.is_terminal is True


def test_shared_surface_releases_settled_sessions_before_deferred_deletion(qtbot):
    parent = QWidget()
    qtbot.addWidget(parent)
    surface = QWidget(parent)
    initial_receivers = surface.receivers(surface.destroyed)
    observed: list[InteractionCompletionEvent] = []
    settled = []
    for index in range(8):
        session = InteractionCompletionSession(
            request_id=str(index),
            command_name="create_epoch",
            on_terminal=observed.append,
        )
        callbacks = _start_command(
            session,
            context=surface,
            on_result=lambda _: InteractionOutcome.completed("done"),
        )
        if index % 2:
            session.cancel("cancelled")
        else:
            callbacks.on_result(_result())
        settled.append(ref(session))
        del callbacks, session
    gc.collect()
    assert not any(reference() for reference in settled)
    assert surface.receivers(surface.destroyed) == initial_receivers

    pending, terminal = _completion_session("pending", "create_epoch")
    delivered = []
    callbacks = _start_command(pending, context=surface, on_result=delivered.append)
    parent.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    pending.cancel("late cancel")
    callbacks.on_result(_result())
    callbacks.on_finished()

    assert [item.status for item in terminal] == [InteractionCompletionStatus.FAILED]
    assert not delivered
    assert [item.status for item in observed] == [
        InteractionCompletionStatus.COMPLETED,
        InteractionCompletionStatus.CANCELLED,
    ] * 4
