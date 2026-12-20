"""Import worker completion, stale continuations, shutdown and cancellation."""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, call, patch

import pytest
from PyQt6 import QtWidgets

from tests.integration.ui.modal_helpers import answer_dialogs
from tests.unit.ui.dialogs.dataset.import_wizard.controls import _show_step
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CommandResult,
    ErrorType,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReviewInterpretationCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkKind,
    owned_work_checkpoint,
)
from XBrainLab.backend.application.view_publication import (
    InterpretationReviewIdentity,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset import (
    data_interpretation_loading_dialog,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionOutcome,
    InteractionStatus,
    bind_interaction_completion,
)
from XBrainLab.ui.panels.dataset import (
    data_interpretation_action_coordinator as import_flow,
)
from XBrainLab.ui.panels.dataset import (
    import_commands,
)
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    _ReviewSource,
)

from .interpretation_support import (
    _apply_review,
    _assert_only_initial_apply,
    _cancelled_result,
    _command_replies,
    _publish_review,
    _record_handoff,
    _review_state,
    _save_reviewed_recipe,
    _submit_preview_dialog,
    _success_result,
    _successful_review_result,
)


def _state_preserved_apply_failure_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> CommandResult:
    """Return product diagnostics from a real mixed-placement Apply failure."""
    from tests.unit.backend.application.application_test_support import (
        mixed_placement_sources,
    )
    from tests.unit.backend.application.preprocess_test_support import _minimal_raw

    first, second, choices = mixed_placement_sources(tmp_path, monkeypatch)
    raw_by_path = {str(path): _minimal_raw(path) for path in (first, second)}
    with closing(ApplicationService(Study())) as service:
        service.dataset._read_recording = lambda path: raw_by_path[str(path)]
        review = service.execute(
            ReviewInterpretationCommand(source_path=str(first.parent), choices=choices)
        )
        candidate_id = review.diagnostics["candidate"]["candidate_id"]
        assert service.execute(
            ValidateInterpretationCommand(candidate_id=candidate_id)
        ).ok
        result = service.execute(
            ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
        )
    assert result.failed
    assert result.error_type is ErrorType.VALIDATION
    assert result.diagnostics["label_apply"]["status"] == "failed"
    assert result.diagnostics["state_preserved"] is True
    return result


def _cancel_first_discovery(service, phase, monkeypatch):
    prepare = service.interpretation.prepare_interpretation_discovery

    cancelled = False

    def cancel_once(plan):
        nonlocal cancelled
        if not cancelled and plan.command.name.value == f"{phase}_interpretation":
            cancelled = True
            raise OwnedOperationCancelledError("test-cancel", phase)
        return prepare(plan)

    monkeypatch.setattr(
        service.interpretation, "prepare_interpretation_discovery", cancel_once
    )


@pytest.mark.parametrize(
    ("entrypoint", "cancelled_phase"),
    [
        ("final_review", None),
        ("final_review", "preview"),
        ("final_review", "validate"),
        ("repreview", "preview"),
        ("repreview", "validate"),
    ],
)
def test_edited_bids_review_applies_only_freshly_validated_choices(
    visible_import,
    allow_real_modals,
    qtbot,
    modal_alerts,
    reviewed_bids,
    monkeypatch,
    pause_eeg_read,
    entrypoint,
    cancelled_phase,
) -> None:
    """Confirm through Qt and read the revised class and event from the loaded EEG."""
    service, root, events, original, initial = reviewed_bids
    revised = deepcopy(original)
    carrier = revised["label_carrier_choices"][str(events)]
    carrier["role"] = "external labels"
    for value, decision in carrier["value_decisions"].items():
        decision.update(
            decision_source="user_choice",
            provenance="ui_event_value_editor",
            suggested_name=f"Target {value}",
        )
    carrier["value_decisions"]["0"]["class_name"] = "Revised target"
    _window, handler, status = visible_import
    coordinator = handler._data_interpretation
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    expected_steps = [""] if entrypoint == "final_review" else []
    expected_steps.extend(["Review and Import"] * (2 if cancelled_phase else 1))
    decisions = []
    applied = []
    commands = []
    execute = service.execute

    def record(command, **kwargs):
        result = execute(command, **kwargs)
        commands.append((command.name.value, result.error_type))
        if isinstance(command, ApplyInterpretationCommand):
            applied.append(kwargs["expected_publication_generation"])
        return result

    def confirm(dialog):
        assert not service.study.loaded_data_list
        assert dialog._initial_step == expected_steps[len(decisions)]
        decisions.append(dialog.validation_decision["decision"])
        if dialog._initial_step:
            assert dialog._initial_choices == revised
        else:
            _show_step(dialog, "Match Labels")
            dialog.match.event_value_editor.set_value_decision(
                "0", role="stimulus", use="class", class_name="Revised target"
            )
        _show_step(dialog, "Review and Import")
        assert dialog.apply_button.isEnabled()
        dialog.apply_button.click()
        return dialog.result()

    if cancelled_phase:
        _cancel_first_discovery(service, cancelled_phase, monkeypatch)

    review = import_flow.verified_review(handler.panel, initial)
    monkeypatch.setattr(service, "execute", record)
    source = _ReviewSource(str(root), "bids")
    observe = pause_eeg_read() if cancelled_phase is None else None
    responses = [(DataInterpretationPreviewDialog, confirm) for _ in expected_steps]
    with answer_dialogs(*responses):
        with _record_handoff("edited-bids", "preview_interpretation") as terminal:
            if entrypoint == "final_review":
                outcome = coordinator._prepare_review_async(
                    source=source, choices=original
                )
            else:
                outcome = coordinator._prepare_review_async(
                    source=source,
                    review_state=review,
                    choices=revised,
                    initial_step="Review and Import",
                )
        assert outcome.status is InteractionStatus.ACCEPTED
        if observe:
            observe(status)
        qtbot.waitUntil(lambda: bool(terminal), timeout=10_000)
    assert [item.status for item in terminal] == [InteractionCompletionStatus.COMPLETED]
    assert [name for name, error in commands if error is ErrorType.CANCELLED] == (
        [f"{cancelled_phase}_interpretation"] if cancelled_phase else []
    )
    if cancelled_phase:
        assert "Dataset import cancelled · Review preserved" in messages
    assert not modal_alerts
    assert decisions[-1] == "safe"
    [applied_generation] = applied
    assert applied_generation > review.identity.publication_generation
    qtbot.waitUntil(
        lambda: status.property("operationPhase") == "completed"
        and status.property("operationKind") == "import_apply"
    )
    operation = service.get_owned_operation(status.property("operationId"))
    assert operation.kind is OwnedWorkKind.IMPORT_APPLY
    assert status.property("stage") == operation.stage
    data, event_ids = service.study.loaded_data_list[0].get_event_list()
    assert "Target 0" not in event_ids
    assert data[data[:, 2] == event_ids["Revised target"], 0].tolist() == [100]


@pytest.mark.parametrize("restoring", [False, True])
def test_repreview_cancel_reopens_the_preserved_label_draft(
    qtbot,
    dismissed_previews,
    pending_import,
    restoring,
) -> None:
    """Orange Cancel Import must restore the edited review, not its defaults."""
    handler, _, execute = pending_import
    coordinator = handler._data_interpretation
    choices: dict[str, bool | dict[str, str]] = (
        {"skip_labels": False}
        if restoring
        else {"label_carrier_choices": {"events.tsv": "trial_type"}}
    )
    step = "Load Labels" if restoring else "Match Labels"
    review_state = _review_state(17)
    source = _ReviewSource("/data", "bids", ("events.tsv",))
    outcome = coordinator._prepare_review_async(
        source=source,
        choices=deepcopy(choices),
        review_state=deepcopy(review_state),
        initial_step=step,
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    cancelled = execute.call_args.kwargs["on_result"](
        _cancelled_result("preview_interpretation")
    )
    assert cancelled.status is InteractionStatus.ACCEPTED
    assert not dismissed_previews
    qtbot.waitUntil(lambda: bool(dismissed_previews))
    assert dismissed_previews == [
        (
            review_state.scan,
            review_state.preview,
            review_state.decision,
            {"skip_labels": True} if restoring else choices,
            step,
        )
    ]
    execute.assert_called_once()


def test_repreview_cancelled_worker_queues_exact_match_labels_reopen(
    visible_import,
    qtbot,
    monkeypatch,
    paused_worker,
    review_service,
    dismissed_previews,
) -> None:
    """The real loading dialog cancels the owned preview before a draft reopens."""
    _window, handler, _status = visible_import
    coordinator = handler._data_interpretation
    hold, resume_after_heartbeat = paused_worker
    commands = []

    def preview(command, *, expected_publication_generation, **_kwargs):
        commands.append((command, expected_publication_generation))
        hold()
        owned_work_checkpoint("Reading label choices")
        raise AssertionError("Preview continued after cancellation")

    monkeypatch.setattr(review_service, "_execute_command", preview)
    choices = {
        "label_carrier_choices": {
            "events.tsv": {"label_field": "trial_type", "class_name": "Left"}
        }
    }
    review_state = replace(
        _review_state(17),
        decision={"candidate_id": "candidate-1", "decision": "safe", "keep": True},
    )
    outcome = coordinator._prepare_review_async(
        source=_ReviewSource("/data/source", "bids", ("events.tsv",)),
        choices=choices,
        review_state=review_state,
        initial_step="Match Labels",
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    session = coordinator.surface.loading
    assert session is not None
    loading = session.dialog
    assert loading.isVisible()
    resume_after_heartbeat(
        lambda: bool(dismissed_previews), while_paused=loading.cancel_button.click
    )

    qtbot.waitUntil(lambda: bool(dismissed_previews))
    assert (
        review_service.get_owned_operation(session.operation_id).phase.value
        == "cancelled"
    )
    assert commands == [
        (PreviewInterpretationCommand(scan_id="scan-1", choices=choices), 17)
    ]
    assert dismissed_previews == [
        (
            review_state.scan,
            review_state.preview,
            review_state.decision,
            choices,
            "Match Labels",
        )
    ]


def test_apply_uses_the_generation_reviewed_by_the_user(handler, qtbot, monkeypatch):
    commands = _command_replies(
        monkeypatch,
        handler,
        _success_result("apply_interpretation", applied_interpretation={}),
    )

    assert _apply_review(handler, 17).status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )
    _assert_only_initial_apply(commands, generation=17)


def test_apply_leaves_in_flight_status_to_owned_operation_presenter(pending_import):
    handler, statuses, execute = pending_import

    outcome = _apply_review(handler, 17)

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == []

    on_result = execute.call_args.kwargs["on_result"]
    completed = _success_result(
        "apply_interpretation",
        applied_interpretation={},
        success_count=6,
    )
    on_result(completed)

    assert statuses[-1] == completed.message


def test_apply_failure_explains_that_existing_data_was_preserved(
    tmp_path, monkeypatch, pending_import, modal_alerts
):
    handler, statuses, execute = pending_import

    outcome = _apply_review(handler, 17)
    terminal = execute.call_args.kwargs["on_result"](
        _state_preserved_apply_failure_result(tmp_path, monkeypatch)
    )

    assert outcome.status is InteractionStatus.ACCEPTED
    assert terminal.status is InteractionStatus.BLOCKED
    assert "mixed placement modes" in terminal.message
    assert statuses == ["Dataset import failed · Existing data preserved"]
    [alert] = modal_alerts
    assert alert[1:3] == (AlertSeverity.CRITICAL, "Interpretation apply failed")
    assert "mixed placement modes" in alert[3]
    assert "Existing data was preserved." in alert[3]


def test_apply_replaces_loading_status_when_the_worker_fails(
    monkeypatch, pending_import
):
    handler, statuses, execute = pending_import
    present_error = MagicMock()
    monkeypatch.setattr(
        import_commands,
        "present_unexpected_error",
        present_error,
    )

    outcome = _apply_review(handler)
    error = (RuntimeError, RuntimeError("worker failed"), None)
    execute.call_args.kwargs["on_error"](error)

    assert outcome.status is InteractionStatus.ACCEPTED
    assert statuses == ["Dataset import failed · Review the import settings"]
    assert present_error.call_args.kwargs["error_info"] == error


def test_apply_owned_cancel_reopens_review_without_presenting_a_failure(
    visible_import,
    qtbot,
    monkeypatch,
) -> None:
    _window, handler, status = visible_import
    reopened = []
    _command_replies(monkeypatch, handler, _cancelled_result())

    def retry(**_kwargs):
        reopened.append(status.currentMessage())
        return InteractionOutcome.accepted("retry scheduled")

    monkeypatch.setattr(handler._data_interpretation, "review_current_import", retry)
    outcome = _apply_review(handler, 17)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(lambda: bool(reopened))
    assert reopened == ["Dataset import cancelled · Review preserved"]


def test_apply_cancel_retry_reopens_the_same_review_without_rescanning(
    handler,
    qtbot,
    monkeypatch,
) -> None:
    source = "/bids/MNE-BIDS-example"
    generation = _publish_review(handler, candidate_id="candidate-1").generation
    commands = _command_replies(
        monkeypatch,
        handler,
        _successful_review_result(),
        _cancelled_result(),
    )
    coordinator = handler._data_interpretation
    reopen = MagicMock(return_value=InteractionOutcome.completed("reopened"))
    monkeypatch.setattr(coordinator, "review_current_import", reopen)
    _submit_preview_dialog(monkeypatch, {"confirmed": True, "choices": {}})
    with _record_handoff("cancel-reopen", "apply_interpretation") as terminal:
        outcome = coordinator._prepare_review_async(
            source=_ReviewSource(source, "bids"), choices={}
        )
    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: bool(terminal)
        and application_command_registry().active_count(handler.panel) == 0
    )
    [completion] = terminal
    assert completion.status is InteractionCompletionStatus.COMPLETED
    assert completion.message == "reopened"
    assert commands == [
        call(
            ReviewInterpretationCommand(
                source_path=source, source_hint="bids", choices={}, label_sources=[]
            )
        ),
        call(
            ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=True),
            expected_publication_generation=generation,
        ),
    ]
    reopen.assert_called_once_with(
        initial_step="Review and Import",
        expected_identity=InterpretationReviewIdentity(
            generation, "scan-1", "candidate-1"
        ),
    )


@pytest.mark.parametrize("fail", [False, True])
def test_worker_completion_clears_busy_state_after_a_responsive_wait(
    handler, qtbot, monkeypatch, paused_worker, review_service, fail, modal_alerts
):
    panel = handler.panel
    hold, resume_after_heartbeat = paused_worker
    results = []
    error = RuntimeError("scan failed")
    execute = review_service._execute_command

    def query(command, **kwargs):
        assert isinstance(command, QueryStateCommand)
        hold()
        if fail:
            raise error
        return execute(command, **kwargs)

    monkeypatch.setattr(review_service, "_execute_command", query)
    # Public logs redact the exception. Observe the original exception object
    # at the presentation boundary while still rendering the real alert.
    with patch.object(
        import_commands,
        "present_unexpected_error",
        wraps=import_commands.present_unexpected_error,
    ) as present_error:
        outcome = import_commands.ImportCommand(
            QueryStateCommand(), on_result=results.append, error_title="Review failed"
        ).start(handler._data_interpretation.surface)
        assert outcome.status is InteractionStatus.ACCEPTED

        resume_after_heartbeat(lambda: bool(results) or present_error.called)
        assert not panel.table.isEnabled()
        qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
        assert panel.table.isEnabled()
    if fail:
        assert not results
        [alert] = modal_alerts
        assert alert[1:3] == (AlertSeverity.CRITICAL, "Review failed")
        assert "Reopen the source" in alert[3]
        assert str(error) not in alert[3]
        present_error.assert_called_once()
        assert (
            present_error.call_args.args[1].value.title
            == "Interpretation review failed"
        )
        assert present_error.call_args.kwargs["error_info"][1] is error
    else:
        assert not modal_alerts
        present_error.assert_not_called()
        [result] = results
        assert result.ok
        assert result.state == review_service.get_view_publication().state


@pytest.mark.parametrize("apply", [False, True], ids=["read", "apply"])
def test_async_dispatch_refusal_blocks_without_delivering_a_sync_result(
    handler, review_service, modal_alerts, monkeypatch, apply
) -> None:
    def reject_sync(*args, **kwargs):
        pytest.fail("Refused async dispatch must not execute synchronously")

    monkeypatch.setattr(review_service, "execute", reject_sync)
    monkeypatch.setattr(
        application_capabilities,
        "execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )

    if apply:
        outcome = _apply_review(handler)
    else:
        delivered = []
        outcome = import_commands.ImportCommand(
            QueryStateCommand(), on_result=delivered.append, error_title="Review failed"
        ).start(handler._data_interpretation.surface)
        assert not delivered

    assert outcome.status is InteractionStatus.BLOCKED
    assert outcome.message
    assert modal_alerts == [
        (
            handler.panel,
            AlertSeverity.WARNING,
            "Interpretation Blocked",
            outcome.message,
        )
    ]


def _abandon_recipe_picker(handler, stage, stop, monkeypatch):
    def recipe_path(*_args):
        stop()
        return "import_recipe.json", ""

    method = "getOpenFileName" if stage == "reload" else "getSaveFileName"
    monkeypatch.setattr(QtWidgets.QFileDialog, method, recipe_path)
    if stage == "reload":
        handler.reload_interpretation_recipe()
    else:
        _save_reviewed_recipe(handler)


@pytest.mark.usefixtures("allow_real_modals")
@pytest.mark.parametrize("stage", ["source", "subjects", "save", "reload", "loading"])
@pytest.mark.parametrize("abandon", ["stop", "shutdown"])
def test_abandoned_import_never_dispatches_after_a_modal(
    visible_import, monkeypatch, stage, abandon
) -> None:
    window, handler, _status = visible_import
    coordinator = handler._data_interpretation
    terminal = []
    session = InteractionCompletionSession(
        request_id="abandoned", command_name="scan_source", on_terminal=terminal.append
    )

    _publish_review(handler, interpretation_id="applied")
    commands = _command_replies(monkeypatch, handler)

    def stop():
        if abandon == "stop":
            session.cancel("Assistant stopped", notify=False)
        else:
            cast(Any, window)._closing_in_progress = True

    def choose(dialog):
        if stage == "source":
            dialog.path_edit.setText("reviewed.fif")
            button = dialog.button_box.button(
                QtWidgets.QDialogButtonBox.StandardButton.Ok
            )
        else:
            button = dialog.continue_button
        assert button.isEnabled()
        stop()
        button.click()
        assert dialog.get_result()
        return dialog.result()

    with bind_interaction_completion(session):
        if stage == "loading":
            loading_dialog = (
                data_interpretation_loading_dialog.DataInterpretationLoadingDialog
            )
            show = loading_dialog.show

            def show_then_stop(dialog):
                show(dialog)
                stop()

            monkeypatch.setattr(loading_dialog, "show", show_then_stop)
            outcome = coordinator._prepare_review_async(
                source=_ReviewSource("/data", "file"), choices={}
            )
            assert outcome.status is InteractionStatus.CANCELLED
        elif stage in {"source", "subjects"}:
            from XBrainLab.ui.dialogs.dataset.bids_subject_selection_dialog import (
                BidsSubjectSelectionDialog,
            )
            from XBrainLab.ui.dialogs.dataset.eeg_source_chooser_dialog import (
                EegSourceChooserDialog,
            )

            chooser = (
                EegSourceChooserDialog
                if stage == "source"
                else BidsSubjectSelectionDialog
            )
            with answer_dialogs((chooser, choose)):
                if stage == "source":
                    outcome = handler.import_data()
                else:
                    outcome = coordinator._present_bids_subject_catalog(
                        "/data",
                        {
                            "subjects": [{"subject": "01", "eeg_file_count": 1}],
                            "eeg_file_count": 1,
                        },
                    )
            assert outcome.status is InteractionStatus.CANCELLED
        else:
            _abandon_recipe_picker(handler, stage, stop, monkeypatch)

    assert session.is_terminal or getattr(window, "_closing_in_progress", False)
    assert application_command_registry().active_count(handler.panel) == 0
    assert not terminal
    assert not commands
    assert coordinator.surface.loading is None


def test_apply_interpretation_real_study_keeps_qt_event_loop_responsive(
    import_window, qtbot, monkeypatch, paused_worker, handler
):
    """A safe decision may be submitted without explicit confirmation."""
    panel = handler.panel
    statuses = []
    import_window.statusBar().messageChanged.connect(statuses.append)
    hold, resume_after_heartbeat = paused_worker
    commands = _command_replies(
        monkeypatch,
        handler,
        _success_result("apply_interpretation", applied_interpretation={}),
        pause_last=hold,
    )
    _submit_preview_dialog(monkeypatch, {"confirmed": False, "save_recipe": False})
    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/tmp/sub-01_task-mi.fif", "auto"),
        choices={},
        review_state=_review_state(),
    )
    assert outcome.status is InteractionStatus.ACCEPTED
    resume_after_heartbeat(lambda: "ok" in statuses)
    assert not panel.table.isEnabled()
    qtbot.waitUntil(lambda: application_command_registry().active_count(panel) == 0)
    assert panel.table.isEnabled()
    assert statuses[-1] == "ok"
    assert commands == [
        call(
            ApplyInterpretationCommand(candidate_id="candidate-1", confirmed=False),
            expected_publication_generation=0,
        )
    ]
