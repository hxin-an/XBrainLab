"""Restoring a published review, editing choices and checking generation."""

from __future__ import annotations

import gc
from copy import deepcopy
from dataclasses import replace
from typing import Any
from unittest.mock import call, patch
from weakref import ref

import pytest
from PyQt6.QtCore import QTimer

from XBrainLab.backend.application import (
    ErrorType,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.view_publication import (
    InterpretationReviewIdentity,
)
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionStatus,
    InteractionOutcome,
    InteractionStatus,
)
from XBrainLab.ui.panels.dataset.data_interpretation_action_coordinator import (
    _InterpretationReviewState,
    _ReviewSource,
)

from .interpretation_support import (
    _command_replies,
    _drain_deferred_deletes,
    _publish_review,
    _record_handoff,
    _recoverable_failure,
    _review_publication,
    _review_state,
    _submit_edit,
    _submit_preview_dialog,
    _success_result,
    _use_preview_dialog,
)


def test_label_source_change_invalidates_decisions_from_previous_carrier_set(
    pending_import, monkeypatch
):
    handler, _, execute = pending_import
    _submit_preview_dialog(
        monkeypatch,
        {
            "label_sources_changed": True,
            "label_sources": ["/labels/new.mat"],
            "resume_step": "Match Labels",
        },
    )
    handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/eeg", "bids", ("/labels/old.mat",)),
        review_state=_review_state(17),
        choices={
            "skip_labels": True,
            "selected_eeg_files": ["/eeg/A01T.gdf"],
            "metadata_overrides": {"A01T.gdf": {"subject": "01"}},
            "excluded_label_carriers": ["/labels/rejected.mat"],
            "label_carrier": "embedded_events",
            "internal_event_selection": {"selected_codes": ["769"]},
            "run_event_mappings": {"A01T.gdf": {"769": "left"}},
            "class_map": {"769": "left"},
            "event_roles": {"769": "class label"},
            "required_label_carriers": ["/labels/old.mat"],
            "label_carrier_choices": {"/labels/old.mat": {"label_field": "classlabel"}},
            "label_carrier_remap": {"/labels/old.mat": "/labels/new.mat"},
        },
    )

    _drain_deferred_deletes()
    execute.assert_called_once()
    assert execute.call_args.kwargs["expected_publication_generation"] == 17
    assert execute.call_args.args[1] == ReviewInterpretationCommand(
        "/eeg",
        source_hint="bids",
        label_sources=["/labels/new.mat"],
        choices={
            "skip_labels": True,
            "selected_eeg_files": ["/eeg/A01T.gdf"],
            "metadata_overrides": {"A01T.gdf": {"subject": "01"}},
            "excluded_label_carriers": ["/labels/rejected.mat"],
        },
    )


@pytest.fixture
def published_review(handler, monkeypatch):
    """Simulate a replacement before or during the backend review read."""
    identity = InterpretationReviewIdentity(9, "scan-1", "candidate-2")
    review = {
        "source_path": "/data/sub-01_task-mi_eeg.edf",
        "scan_result": {"scan_id": identity.scan_id},
        "candidate": {"candidate_id": identity.candidate_id},
        "preview": {},
        "validation_decision": {
            "candidate_id": identity.candidate_id,
            "decision": "needs_confirmation",
        },
    }
    publications = [_review_publication(), _review_publication()]
    reads = []

    def read_publication():
        reads.append("publication")
        return publications.pop(0)

    def read_review(*, expected_identity):
        reads.append(expected_identity)
        return deepcopy(review)

    service = handler.panel.application_runtime.existing_service()
    monkeypatch.setattr(service, "get_view_publication", read_publication)
    monkeypatch.setattr(service, "get_interpretation_review", read_review)
    with patch.object(
        handler._data_interpretation,
        "_continue_data_interpretation_import",
        return_value=InteractionOutcome.completed("Applied."),
    ) as resume:
        yield identity, review, publications, reads, resume


@pytest.mark.parametrize("with_identity", [False, True])
def test_review_current_import_preserves_the_published_choices_and_step(
    handler, published_review, with_identity
):
    identity, review, _, reads, resume = published_review
    labels = "/labels/sub-01_events.tsv"
    review.update(
        source_hint="file",
        label_sources=[labels],
        choices={} if with_identity else {"label_carrier": labels},
        preview={"preview_id": "preview-3"},
    )
    if with_identity:
        review["validation_decision"]["decision"] = "safe"

    outcome = handler.review_current_import(
        initial_step="Match Labels",
        expected_identity=identity if with_identity else None,
    )

    assert outcome.status is InteractionStatus.COMPLETED
    assert reads == ["publication", identity, "publication"]
    resume.assert_called_once_with(
        source=_ReviewSource(review["source_path"], "file", (labels,)),
        choices=review["choices"],
        initial_step="Match Labels",
        review_state=_InterpretationReviewState(
            scan=review["scan_result"],
            candidate=review["candidate"],
            preview=review["preview"],
            decision=review["validation_decision"],
            identity=identity,
        ),
    )


@pytest.mark.parametrize(
    "failure", ["unavailable", "before", "during", "payload", "decision"]
)
def test_review_current_import_rejects_superseded_review(
    handler, published_review, modal_alerts, failure
):
    identity, review, publications, reads, resume = published_review
    if failure == "unavailable":
        handler.panel.application_runtime = None
    elif failure in {"before", "during"}:
        publications[0 if failure == "before" else 1] = _review_publication(
            generation=10, candidate_id="candidate-new"
        )
    else:
        field = "candidate" if failure == "payload" else "validation_decision"
        review[field]["candidate_id"] = "old"

    outcome = handler.review_current_import(
        expected_identity=None if failure == "decision" else identity
    )

    assert outcome.status is InteractionStatus.BLOCKED
    resume.assert_not_called()
    assert modal_alerts == [
        (
            handler.panel,
            AlertSeverity.WARNING,
            "Import review unavailable",
            outcome.message,
        )
    ]
    if failure == "unavailable":
        assert "unavailable" in outcome.message.lower()
        assert not reads
        return
    if failure in {"before", "during"}:
        assert "changed" in outcome.message.lower()
    # A mismatched candidate fails before the second publication read.
    # Its validation decision is checked later, when rebuilding the review.
    if failure == "before":
        assert reads == ["publication"]
    elif failure == "payload":
        assert reads == ["publication", identity]
    else:
        assert reads == ["publication", identity, "publication"]


@pytest.mark.parametrize("resume_step", ["Match Labels", "Review and Import", ""])
def test_edited_review_checks_the_admitted_scan_before_apply(
    monkeypatch, pending_import, resume_step
):
    """Intermediate drafts and changed final confirmations must both revalidate."""
    handler, statuses, execute = pending_import
    if resume_step == "Review and Import":
        from tests.unit.ui.dialogs.dataset.import_wizard.controls import (
            _embedded_choices,
        )

        choices = _embedded_choices()
    else:
        choices = {
            "label_carrier_choices": {
                "/data/sub-01_events.tsv": {"label_field": "value"}
            }
        }
    _submit_edit(monkeypatch, handler, choices, resume_step)
    execute.assert_called_once()
    command = execute.call_args.args[1]
    assert isinstance(command, PreviewInterpretationCommand)
    assert command.scan_id == "scan-1"
    assert command.choices == choices
    assert execute.call_args.kwargs["expected_publication_generation"] == 17
    assert statuses == []
    loading = handler._data_interpretation.surface.loading
    assert (loading is not None) == bool(resume_step)
    if loading:
        assert loading.dialog.isVisible()
        assert loading.dialog.status_title.text() == "Checking selected EEG data"


@pytest.mark.parametrize("resume_step", ["", "Review and Import"])
@pytest.mark.parametrize("accepted", [True, False])
def test_review_continuation_survives_gc_before_deferred_delete(
    handler, qtbot, monkeypatch, allow_real_modals, resume_step, accepted
) -> None:
    """GC must not disconnect an accepted wizard's pending continuation."""
    events: list[str] = []
    dialogs: list[ref[DataInterpretationPreviewDialog]] = []

    class _Dialog(DataInterpretationPreviewDialog):
        def __init__(self, parent, **kwargs) -> None:
            super().__init__(parent, **kwargs)
            # Retain only a weak reference to the real wizard and its signal cycles.
            dialogs.append(ref(self))
            self.destroyed.connect(lambda: events.append("destroyed"))
            QTimer.singleShot(0, self.accept if accepted else self.reject)

        @staticmethod
        def get_result() -> dict[str, Any]:
            return {
                "confirmed": True,
                "choices": {"class_map": {"1": "Target"}} if resume_step else {},
                "resume_step": resume_step,
            }

    _use_preview_dialog(monkeypatch, _Dialog)

    def record_command(_panel, command, **_kwargs):
        events.append(command.name.value)
        return True

    coordinator = handler._data_interpretation
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", record_command
    )
    outcome = coordinator._continue_data_interpretation_import(
        source=_ReviewSource("/data", "bids"),
        choices={},
        review_state=_review_state(17),
    )
    gc.collect()
    assert (
        "apply_interpretation" not in events and "preview_interpretation" not in events
    )
    if accepted:
        assert outcome.status is InteractionStatus.ACCEPTED
        expected = [
            "destroyed",
            "preview_interpretation" if resume_step else "apply_interpretation",
        ]
        if resume_step:
            qtbot.waitUntil(lambda: coordinator.surface.loading is not None)
            coordinator.surface.close_loading()
        qtbot.waitUntil(lambda: events == expected, timeout=1_000)
        qtbot.wait(30)
        assert events == expected
    else:
        assert outcome.status is InteractionStatus.CANCELLED
        qtbot.wait(30)
        assert (
            "apply_interpretation" not in events
            and "preview_interpretation" not in events
        )

    gc.collect()
    assert dialogs[0]() is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            (
                RuntimeError,
                RuntimeError("Import failed for /srv/private/sub-P0491/recording.edf"),
                None,
            ),
            "Import failed",
        ),
        (
            (ValueError, "Invalid file /srv/private/sub-P0491/recording.edf"),
            "Invalid file",
        ),
        (
            (
                PermissionError,
                PermissionError(
                    13, "Permission denied", "/srv/private/sub-P0491/recording.edf"
                ),
                None,
            ),
            "Permission denied",
        ),
        ((), "The import review failed."),
    ],
)
def test_import_review_worker_keeps_private_sources_out_of_loading_text(
    pending_import, error, reason
):
    handler, _, execute = pending_import
    coordinator = handler._data_interpretation
    coordinator._prepare_review_async(source=_ReviewSource("/data", "file"), choices={})
    execute.call_args.kwargs["on_error"](error)
    dialog = coordinator.surface.loading.dialog
    message = dialog.status_detail.text()
    assert reason in message
    assert dialog.retry_button.isEnabled()
    assert not dialog.retry_button.isHidden()
    assert "/srv/private" not in message and "P0491" not in message


def test_confirm_import_revalidation_worker_failure_replaces_preparing_status(
    monkeypatch, pending_import, modal_alerts
) -> None:
    handler, statuses, execute = pending_import
    _submit_edit(monkeypatch, handler, {"class_map": {"1": "Target"}})
    execute.call_args.kwargs["on_error"](
        (
            RuntimeError,
            RuntimeError(
                "revalidation failed for /srv/private/sub-P0491/recording.edf"
            ),
            None,
        )
    )

    assert statuses == ["Dataset import failed · Review the import settings"]
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    warning_text = alert[3]
    assert "revalidation failed" in warning_text
    assert "/srv/private" not in warning_text and "P0491" not in warning_text
    assert "Reopen Import EEG Data" in warning_text


@pytest.mark.parametrize(
    ("initial_step", "decision", "reopened_step"),
    [
        (None, "safe", "Review and Import"),
        (None, "needs_confirmation", "Review and Import"),
        ("Match Labels", "safe", "Review and Import"),
        ("Match Labels", "needs_confirmation", "Review and Import"),
        ("Load Labels", "safe", "Load Labels"),
        ("Review and Import", "blocked", "Match Labels"),
    ],
)
def test_changed_choices_reopen_fresh_review_without_applying(
    visible_import,
    qtbot,
    monkeypatch,
    dismissed_previews,
    initial_step,
    decision,
    reopened_step,
):
    """Only intermediate edits transfer the loading dialog to the new review."""
    _window, handler, status = visible_import
    messages: list[str] = []
    status.messageChanged.connect(messages.append)
    coordinator = handler._data_interpretation
    previous = handler.panel.application_runtime.get_view_publication().generation
    generation = _publish_review(handler, candidate_id="candidate-1").generation
    refreshed = _review_state(generation)
    if decision == "blocked":
        source = _ReviewSource("/data/ssvep.bdf", "file")
        choices = {"class_map": {"1": "10 Hz"}}
        refreshed = replace(refreshed, preview={"summary": "updated"})
    else:
        source = _ReviewSource("/data/A01T.gdf", "file")
        choices = {"metadata_overrides": {"A01T.gdf": {"subject": "01"}}}
    if decision != "safe":
        issue = "SSVEP class" if decision == "blocked" else "class"
        action = {
            "target_step": "Match Labels",
            "issue": f"Confirm the selected {issue} events.",
            "impact": "Training labels remain ambiguous.",
            "next_action": "Review Match Labels.",
            "severity": decision,
        }
        refreshed = replace(
            refreshed,
            decision=dict(refreshed.decision, decision=decision, action_items=[action]),
        )

    commands = _command_replies(
        monkeypatch,
        handler,
        _success_result(
            "preview_interpretation",
            preview=refreshed.preview,
            candidate=refreshed.candidate,
        ),
        _success_result(
            "validate_interpretation", validation_decision=refreshed.decision
        ),
    )
    with _record_handoff(
        "edited-review", "preview_interpretation", enabled=bool(initial_step)
    ) as terminal:
        outcome = coordinator._prepare_review_async(
            source=source,
            choices=choices,
            review_state=_review_state(previous),
            initial_step=initial_step,
        )
        assert outcome.status is InteractionStatus.ACCEPTED
        session = coordinator.surface.loading
        if initial_step:
            assert session is not None and session.dialog.isVisible()
            qtbot.waitUntil(lambda: bool(terminal))
            [completion] = terminal
            assert completion.status is InteractionCompletionStatus.CANCELLED
            assert completion.message == "Data interpretation review was cancelled."
            assert (
                messages.count(f"Import review updated · Continue in {reopened_step}")
                == 1
            )
        else:
            assert session is None
        qtbot.waitUntil(lambda: bool(dismissed_previews))

    assert coordinator.surface.loading is None
    assert dismissed_previews == [
        (refreshed.scan, refreshed.preview, refreshed.decision, choices, reopened_step)
    ]
    assert commands == [
        call(
            PreviewInterpretationCommand(scan_id="scan-1", choices=choices),
            expected_publication_generation=previous,
        ),
        call(
            ValidateInterpretationCommand(candidate_id="candidate-1"),
            expected_publication_generation=generation,
        ),
    ]


def test_blocked_review_closes_without_a_second_error_dialog(
    handler, monkeypatch, modal_alerts
) -> None:
    _submit_preview_dialog(monkeypatch, {"confirmed": False, "choices": {}})
    # Inspect the blocked result itself, before it is consumed by the Qt callback.
    monkeypatch.setattr(
        handler._data_interpretation.surface,
        "close_review",
        lambda dialog, proceed: proceed(),
    )
    review_state = replace(
        _review_state(),
        decision={
            "candidate_id": "candidate-1",
            "decision": "blocked",
            "blocked_reasons": ["EEG data has not been selected."],
        },
    )

    outcome = handler._data_interpretation._continue_data_interpretation_import(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=review_state,
    )

    assert outcome.status is InteractionStatus.BLOCKED
    assert not modal_alerts


def test_retry_after_failed_validation_uses_the_preview_generation(
    handler, qtbot, monkeypatch, dismissed_previews
):
    coordinator = handler._data_interpretation
    previous = handler.panel.application_runtime.get_view_publication().generation
    generation = _publish_review(handler, candidate_id="candidate-1").generation
    state = _review_state(generation)
    preview = _success_result("preview_interpretation", candidate=state.candidate)
    commands = _command_replies(
        monkeypatch,
        handler,
        preview,
        _recoverable_failure("validate_interpretation", ErrorType.VALIDATION, "Retry"),
        preview,
        _success_result("validate_interpretation", validation_decision=state.decision),
    )
    coordinator._prepare_review_async(
        source=_ReviewSource("/data", "file"),
        choices={},
        review_state=_review_state(previous),
        initial_step="Match Labels",
    )
    retry = coordinator.surface.loading.dialog.retry_button
    qtbot.waitUntil(retry.isVisible)
    retry.click()
    qtbot.waitUntil(lambda: bool(dismissed_previews))
    assert [entry.kwargs["expected_publication_generation"] for entry in commands] == [
        previous,
        generation,
        generation,
        generation,
    ]
