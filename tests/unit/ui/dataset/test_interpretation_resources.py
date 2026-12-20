"""Resource challenge admission, receipt scope and retry outcomes."""

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import pytest
from PyQt6 import sip

from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components import modal_presentation
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionStatus,
    InteractionStatus,
)
from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    _ReviewSource,
)

from .interpretation_support import (
    _answer_resource_question,
    _apply_review,
    _assert_only_initial_apply,
    _cancelled_result,
    _command_replies,
    _confirmed_retry,
    _drain_deferred_deletes,
    _ImportPanel,
    _publish_review,
    _record_handoff,
    _resource_blocking_result,
    _resource_confirmation_result,
    _review_state,
    _submit_edit,
    _success_result,
    _successful_review_result,
)


def test_confirm_import_resource_check_cancel_replaces_preparing_status(
    monkeypatch, pending_import
) -> None:
    handler, statuses, execute = pending_import
    questions = _answer_resource_question(monkeypatch, confirm=False)
    _submit_edit(monkeypatch, handler, {"class_map": {"1": "Target"}})
    terminal = execute.call_args.kwargs["on_result"](
        _resource_confirmation_result(
            "preview-1", command_name="preview_interpretation"
        )
    )

    assert questions == [("Dataset Resource Check", "Cancel")]
    assert execute.call_count == 1
    assert terminal.status is InteractionStatus.CANCELLED
    assert statuses == ["Dataset import cancelled"]


@pytest.mark.parametrize(
    "challenge",
    ["confirmed", "missing", "wrong-command", "blocking"],
)
def test_review_retries_only_with_an_applicable_challenge(
    handler,
    qtbot,
    modal_alerts,
    monkeypatch,
    challenge,
    dismissed_previews,
):
    resource_questions = _answer_resource_question(monkeypatch)
    coordinator = handler._data_interpretation
    initial = ReviewInterpretationCommand(
        "/tmp/sub-01_raw.fif", label_sources=["/tmp/sub-01_events.tsv"]
    )
    name = initial.name.value
    receipt = "review-receipt-1"
    response = (
        _resource_blocking_result(name)
        if challenge == "blocking"
        else _resource_confirmation_result(
            None if challenge == "missing" else receipt,
            command_name=name,
            challenge_command_name="preview_interpretation"
            if challenge == "wrong-command"
            else None,
        )
    )
    _publish_review(handler, candidate_id="candidate-1")
    commands = _command_replies(
        monkeypatch,
        handler,
        response,
        _successful_review_result(),
    )
    with patch.object(
        coordinator,
        "_continue_data_interpretation_import",
        wraps=coordinator._continue_data_interpretation_import,
    ) as resume:
        outcome = coordinator._prepare_review_async(
            source=_ReviewSource(
                initial.source_path, "auto", tuple(initial.label_sources)
            ),
            choices={},
        )
        assert outcome.status is InteractionStatus.ACCEPTED
        qtbot.waitUntil(lambda: bool(dismissed_previews) or bool(modal_alerts))
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )
    if challenge == "confirmed":
        confirmed = _confirmed_retry(initial, receipt)
        assert commands == [call(initial), call(confirmed)]
        assert resource_questions == [("Dataset Resource Check", "Continue")]
        assert len(dismissed_previews) == 1
        assert not modal_alerts
        resume.assert_called_once()
        assert resume.call_args.kwargs["source"] == _ReviewSource(
            initial.source_path, "auto", tuple(initial.label_sources)
        )
    else:
        assert commands == [call(initial)]
        [alert] = modal_alerts
        assert alert[1] is AlertSeverity.CRITICAL
        assert not resource_questions
        assert not dismissed_previews
        resume.assert_not_called()
    coordinator.surface.close_loading()


def test_changed_choices_repreview_retries_with_receipt_before_validation(
    handler, qtbot, monkeypatch, dismissed_previews
):
    coordinator = handler._data_interpretation
    expected_receipt = "preview-receipt-1"
    generation = _publish_review(handler, candidate_id="candidate-1").generation
    state = _review_state(generation)
    commands = _command_replies(
        monkeypatch,
        handler,
        _resource_confirmation_result(
            expected_receipt, command_name="preview_interpretation"
        ),
        _success_result("preview_interpretation", candidate=state.candidate),
        _success_result("validate_interpretation", validation_decision=state.decision),
    )
    questions = _answer_resource_question(monkeypatch)

    coordinator._prepare_review_async(
        source=_ReviewSource("/data", "file"),
        choices={"skip_labels": True},
        review_state=state,
        initial_step=None,
    )
    qtbot.waitUntil(lambda: bool(dismissed_previews), timeout=3000)
    assert questions == [("Dataset Resource Check", "Continue")]
    assert dismissed_previews == [
        (
            state.scan,
            state.preview,
            state.decision,
            {"skip_labels": True},
            "Review and Import",
        )
    ]
    initial = PreviewInterpretationCommand(
        scan_id=state.identity.scan_id, choices={"skip_labels": True}
    )
    assert commands == [
        call(initial, expected_publication_generation=generation),
        call(
            _confirmed_retry(initial, expected_receipt),
            expected_publication_generation=generation,
        ),
        call(
            ValidateInterpretationCommand(candidate_id=state.identity.candidate_id),
            expected_publication_generation=generation,
        ),
    ]


@pytest.mark.parametrize(
    ("confirm", "expected_terminal", "expected_status"),
    [
        pytest.param(True, None, "ok", id="standalone-gui-approval"),
        pytest.param(
            True, InteractionCompletionStatus.COMPLETED, "ok", id="handoff-approval"
        ),
        pytest.param(
            False,
            InteractionCompletionStatus.CANCELLED,
            "Dataset import cancelled",
            id="handoff-decline",
        ),
    ],
)
def test_apply_warning_transfers_only_confirmed_receipt_and_settles_once(
    visible_import, qtbot, monkeypatch, confirm, expected_terminal, expected_status
):
    _window, handler, status = visible_import
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    expected_receipt = "handoff-receipt"
    commands = _command_replies(
        monkeypatch,
        handler,
        _resource_confirmation_result(expected_receipt),
        _success_result("apply_interpretation", applied_interpretation={}),
    )
    questions = _answer_resource_question(monkeypatch, confirm=confirm)
    with _record_handoff(
        "handoff-apply", "scan_source", enabled=expected_terminal is not None
    ) as terminal:
        outcome = _apply_review(handler)
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: status.currentMessage() == expected_status
        and application_command_registry().active_count(handler.panel) == 0
    )
    if expected_terminal is not None:
        [finished] = terminal
        assert finished.status is expected_terminal
        assert ("ok" if confirm else "cancelled") in finished.message.lower()
    assert questions == [
        ("Dataset Resource Check", "Continue" if confirm else "Cancel")
    ]
    progress = [
        "Preparing selected EEG data · Working…",
        "Importing reviewed EEG data · Working…",
    ]
    assert messages == progress * (2 if confirm else 1) + [expected_status]
    initial = ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True)
    expected = [call(initial, expected_publication_generation=0)]
    if confirm:
        confirmed = _confirmed_retry(initial, expected_receipt)
        expected.append(call(confirmed, expected_publication_generation=0))
    assert commands == expected


def test_apply_warning_handoff_retry_start_failure_reports_only_failed(
    handler,
    qtbot,
    modal_alerts,
    monkeypatch,
):
    commands = _command_replies(
        monkeypatch, handler, _resource_confirmation_result("start-failure-receipt")
    )
    questions = _answer_resource_question(monkeypatch)
    real_execute_async = application_capabilities.execute_application_command_async

    def _execute_or_reject_retry(context, command, **kwargs):
        if getattr(command, "resource_preflight_confirmed", False):
            return False
        return real_execute_async(context, command, **kwargs)

    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        _execute_or_reject_retry,
    )
    with _record_handoff("handoff-start-failed", "scan_source") as terminal:
        outcome = _apply_review(handler)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: len(terminal) == 1, timeout=2000)

    _assert_only_initial_apply(commands)
    assert questions == [("Dataset Resource Check", "Continue")]
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING


def test_apply_resource_callback_is_dropped_after_owner_deletion(
    qtbot, monkeypatch, paused_worker, review_service
):
    # The test deletes this owner before the worker returns.
    panel = _ImportPanel(review_service.study)
    handler = DatasetActionHandler(panel)
    hold, resume_after_heartbeat = paused_worker
    question = MagicMock()

    commands = _command_replies(
        monkeypatch,
        handler,
        _resource_confirmation_result("receipt-deleted"),
        pause_last=hold,
    )
    monkeypatch.setattr(modal_presentation, "ask_confirmation", question)
    assert _apply_review(handler).status is InteractionStatus.ACCEPTED

    def delete_owner():
        panel.deleteLater()
        qtbot.waitUntil(lambda: sip.isdeleted(panel))

    resume_after_heartbeat(lambda: question.called, while_paused=delete_owner)
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    question.assert_not_called()
    _assert_only_initial_apply(commands)


@pytest.mark.parametrize(
    "wrong_command", [False, True], ids=["blocking", "wrong-command"]
)
def test_apply_resource_rejection_is_presented_without_resubmit(
    handler, qtbot, modal_alerts, monkeypatch, wrong_command
):
    questions = _answer_resource_question(monkeypatch, confirm=False)
    result = (
        _resource_confirmation_result(
            "wrong", challenge_command_name="preview_interpretation"
        )
        if wrong_command
        else _resource_blocking_result()
    )
    commands = _command_replies(monkeypatch, handler, result)
    assert _apply_review(handler).status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(modal_alerts) or bool(questions))
    _assert_only_initial_apply(commands)
    assert not questions
    [alert] = modal_alerts
    assert alert[1:3] == (AlertSeverity.CRITICAL, "Dataset Resource Check")


@pytest.mark.parametrize("late", ["cancelled", "warning", "success", "queued-reopen"])
def test_replaced_preview_cannot_interrupt_a_new_import(
    pending_import, monkeypatch, late, dismissed_previews
):
    handler, _, execute = pending_import
    coordinator = handler._data_interpretation
    questions = _answer_resource_question(monkeypatch)
    coordinator._prepare_review_async(
        source=_ReviewSource("/old", "file"),
        choices={},
        review_state=_review_state(17),
        initial_step="Match Labels",
    )
    deliver = execute.call_args.kwargs["on_result"]
    name = "preview_interpretation"
    if late == "queued-reopen":
        assert deliver(_cancelled_result(name)).status is InteractionStatus.ACCEPTED
    coordinator._prepare_review_async(source=_ReviewSource("/new", "file"), choices={})
    current = coordinator.surface.loading
    if late != "queued-reopen":
        result = {
            "cancelled": _cancelled_result(name),
            "warning": _resource_confirmation_result("old", command_name=name),
            "success": _success_result(name, candidate=_review_state().candidate),
        }[late]
        assert deliver(result).status is InteractionStatus.CANCELLED
    _drain_deferred_deletes()
    assert coordinator.surface.loading is current and current.dialog.isVisible()
    assert not dismissed_previews and not questions
    assert execute.call_count == 2
