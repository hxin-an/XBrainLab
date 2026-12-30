"""Real Qt coverage for Data Interpretation resource-warning receipts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PyQt6 import sip

from tests.integration.data_interpretation_support import (
    MNE_BIDS_EEG,
    MNE_BIDS_ROOT,
    mne_bids_choices,
)
from tests.integration.ui.data_import_wizard_harness import build_dataset_panel
from tests.integration.ui.modal_helpers import answer_dialogs
from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    CommandName,
    ErrorType,
    ReviewInterpretationCommand,
    get_application_service,
    resource_guard,
)
from XBrainLab.backend.application.resource_guard import (
    check_import_resource_preflight,
)
from XBrainLab.backend.application.resource_preflight import (
    ResourceConfirmationChallenge,
    ResourcePreflightView,
)
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components.modal_presentation import ModalAlertDialog
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionEvent,
    InteractionCompletionSession,
    InteractionCompletionStatus,
    InteractionStatus,
    bind_interaction_completion,
)
from XBrainLab.ui.panels.dataset.import_review import (
    _InterpretationReviewState,
    verified_review,
)

pytestmark = [
    pytest.mark.optional_public_fixture,
    pytest.mark.usefixtures("allow_real_modals"),
]
IMPORT_COMPLETION_TIMEOUT_MS = 45_000


@pytest.fixture
def challenged_import(qtbot, monkeypatch):
    """Start each real import with a warning and a pending Apply challenge."""
    if not MNE_BIDS_EEG.exists():
        pytest.skip(
            "MNE-BIDS tiny fixture not downloaded; run "
            "scripts/validation/fetch_public_eeg_fixtures.py first."
        )

    host, panel, _ = build_dataset_panel(qtbot)
    host.resize(640, 480)
    qtbot.wait(0)
    service = get_application_service(host.study)
    assert service is get_application_service(host.study)
    review_result = service.execute(
        ReviewInterpretationCommand(
            source_path=str(MNE_BIDS_ROOT),
            source_hint="bids",
            choices=mne_bids_choices(),
        )
    )
    assert review_result.ok, review_result.message

    review = verified_review(panel, review_result)
    _force_warning_preflight(monkeypatch, review)
    candidate_id = review.identity.candidate_id
    assert candidate_id
    result = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )
    preflight = ResourcePreflightView.from_diagnostics(result.diagnostics)
    assert result.failed is True
    assert result.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert preflight is not None
    assert preflight.risk_level == "warning"
    challenge = preflight.challenge
    assert challenge is not None and challenge.command_name == "apply_interpretation"
    assert host.study.loaded_data_list == []
    assert panel.table.rowCount() == 0
    assert _pending_receipt(service, challenge) is not None
    yield panel, service, review, challenge


def _candidate_resource_paths(review_state: _InterpretationReviewState) -> list[str]:
    candidate = review_state.candidate
    identity = candidate.get("content_identity")
    identity_files = identity.get("files", []) if isinstance(identity, dict) else []
    paths = [
        *(str(path) for path in candidate.get("selected_eeg_files", [])),
        *(str(path) for path in candidate.get("label_carriers", [])),
        *(
            str(row.get("path"))
            for row in identity_files
            if isinstance(row, dict) and row.get("path")
        ),
    ]
    return list(dict.fromkeys(paths))


def _force_warning_preflight(
    monkeypatch: pytest.MonkeyPatch,
    review_state: _InterpretationReviewState,
) -> int:
    preflight = check_import_resource_preflight(_candidate_resource_paths(review_state))
    required = int(preflight.diagnostics["estimated_ram_working_set_bytes"])
    assert required > 0
    available = max(required + 1, (required * 10) // 7)
    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: available)
    return available


def _pending_receipt(
    service: ApplicationService,
    challenge: ResourceConfirmationChallenge,
) -> Any | None:
    # Read after the UI operation settles. Never consume or invalidate a challenge from an assertion.
    authority = service.interpretation._receipts[CommandName.APPLY_INTERPRETATION]
    record = authority._records.get(challenge.challenge_id)
    if record is not None:
        assert record.challenge == challenge
        assert authority._clock() - record.created_at < challenge.ttl_seconds
    return record


def _answer_warning(qtbot, panel, review, *, confirm, delete_owner=False):
    terminal: list[InteractionCompletionEvent] = []

    def answer(dialog):
        assert dialog.is_confirmation
        assert dialog.windowTitle() == "Dataset Resource Check"
        assert "Continue importing this dataset?" in dialog.message_label.text()
        target = dialog.confirm_button if confirm else dialog.cancel_button
        assert target is not None and target.isVisibleTo(dialog)
        if delete_owner:
            panel.deleteLater()
        target.click()

    completion = InteractionCompletionSession(
        request_id="data-import-resource-warning",
        command_name="apply_interpretation",
        on_terminal=terminal.append,
    )
    with answer_dialogs(
        (ModalAlertDialog, answer),
        expected_result=None,
        timeout_ms=IMPORT_COMPLETION_TIMEOUT_MS,
    ):
        with bind_interaction_completion(completion):
            outcome = (
                panel.action_handler._data_interpretation._apply_interpretation_async(
                    review, {"confirmed": True, "save_recipe": False}
                )
            )
        assert outcome.status is InteractionStatus.ACCEPTED
        if delete_owner:
            qtbot.waitUntil(
                lambda: sip.isdeleted(panel), timeout=IMPORT_COMPLETION_TIMEOUT_MS
            )
        qtbot.waitUntil(
            lambda: len(terminal) == 1, timeout=IMPORT_COMPLETION_TIMEOUT_MS
        )
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(panel) == 0,
        timeout=IMPORT_COMPLETION_TIMEOUT_MS,
    )
    qtbot.wait(200)
    return terminal


def test_warning_confirmation_retries_exact_receipt_and_mutates_once(
    qtbot, challenged_import
):
    panel, service, review, challenge = challenged_import
    publication_before = service.get_view_publication()
    terminal = _answer_warning(qtbot, panel, review, confirm=True)
    qtbot.waitUntil(
        lambda: len(service.study.loaded_data_list) == 1,
        timeout=IMPORT_COMPLETION_TIMEOUT_MS,
    )
    assert terminal[0].status is InteractionCompletionStatus.COMPLETED
    publication_after = service.get_view_publication()
    # The import must publish newer application truth.  BIDS montage discovery
    # may independently promote a ready montage after the import, so one user
    # mutation does not imply an exact single generation increment.
    assert publication_after.generation > publication_before.generation
    assert publication_after.state.active_dataset.has_raw_data is True
    qtbot.waitUntil(lambda: panel.table.rowCount() == 1)
    item = panel.table.item(0, 0)
    assert item is not None and item.text() == MNE_BIDS_EEG.name
    assert Path(service.study.loaded_data_list[0].get_filepath()).resolve() == (
        MNE_BIDS_EEG.resolve()
    )
    assert _pending_receipt(service, challenge) is None
    assert len(service.study.loaded_data_list) == 1
    assert len(terminal) == 1


def test_warning_refusal_has_no_mutation_and_one_cancelled_terminal(
    qtbot, challenged_import
):
    panel, service, review, challenge = challenged_import
    [event] = _answer_warning(qtbot, panel, review, confirm=False)
    assert event.status is InteractionCompletionStatus.CANCELLED
    assert "cancelled" in event.message.lower()
    assert service.study.loaded_data_list == []
    assert panel.table.rowCount() == 0
    assert _pending_receipt(service, challenge) is not None


def test_owner_deletion_before_confirmed_retry_drops_late_mutation(
    qtbot, challenged_import
):
    panel, service, review, challenge = challenged_import
    [event] = _answer_warning(qtbot, panel, review, confirm=True, delete_owner=True)
    assert event.status is InteractionCompletionStatus.FAILED
    assert service.study.loaded_data_list == []
    assert _pending_receipt(service, challenge) is not None
