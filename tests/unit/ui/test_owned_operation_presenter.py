from __future__ import annotations

import pytest
from PyQt6 import sip
from PyQt6.QtWidgets import QMainWindow, QPushButton, QWidget

from XBrainLab.backend.application.owned_work import OwnedWorkKind, OwnedWorkRegistry
from XBrainLab.ui.owned_operation_presenter import OwnedOperationPresenter
from XBrainLab.ui.status import publish_owned_operation_progress, show_status_message


@pytest.fixture
def surface(qtbot):
    window = QMainWindow()
    qtbot.addWidget(window)
    window.show()
    status = window.statusBar()
    assert status is not None
    return window, status


@pytest.fixture
def progress(surface):
    window, status = surface
    owner = QWidget(window)
    cancel = QPushButton("Cancel", owner)
    work = OwnedWorkRegistry()
    cancellations = []

    def request_cancel(operation_id):
        cancellations.append(operation_id)
        return work.cancel(operation_id)

    presenter = OwnedOperationPresenter(
        owner,
        cancel_button=cancel,
        snapshot_getter=work.snapshot,
        canceller=request_cancel,
        interval_ms=10_000,
    )
    owner.show()
    return work, presenter, status, cancel, cancellations


def _start(work: OwnedWorkRegistry, kind: OwnedWorkKind):
    operation = work.begin(kind, cancellable=True)
    work.claim_start(operation.operation_id)
    return operation.operation_id


def test_presenter_shows_real_stage_progress_and_nonblocking_cancel(progress) -> None:
    work, presenter, status, cancel, cancellations = progress
    operation = _start(work, OwnedWorkKind.PREPROCESS)
    work.update(operation, stage="Reading EEG files", completed=2, total=5)
    presenter.bind(operation, stage="Preparing import")
    presenter.refresh()

    assert status.currentMessage() == "Reading EEG files · 2/5"
    assert status.property("operationId") == operation
    assert status.property("operationKind") == "preprocess"
    assert status.property("progress") == "2/5"
    cancel.click()
    assert cancellations == [operation]
    assert work.snapshot(operation).cancel_requested
    assert not cancel.isEnabled()

    work.complete(operation)
    presenter.refresh()
    assert presenter.active_operation_id is None
    assert status.currentMessage() == ""


@pytest.mark.parametrize(
    ("kind", "preparing", "expected", "stages"),
    [
        (
            OwnedWorkKind.IMPORT_APPLY,
            "Preparing import",
            "Importing reviewed EEG data · Working…",
            [
                "Binding reviewed import resource scope",
                "Estimating reviewed import resources",
                "Inspecting reviewed label resource 1 of 10",
                "Hashing reviewed import content",
                "Loading EEG recording 1 of 10",
                "Applying reviewed label carriers",
            ],
        ),
        (
            OwnedWorkKind.IMPORT_REVIEW,
            "Preparing review",
            "Checking selected EEG data · Working…",
            [
                "Scanning selected BIDS files",
                "Inspecting import resource 1 of 10",
                "Reading BIDS recording metadata 2 of 5",
                "Building reviewed label matches",
            ],
        ),
    ],
)
def test_import_progress_keeps_stable_status_while_exact_stage_changes(
    progress, kind, preparing, expected, stages
):
    work, presenter, status, _, _ = progress
    operation = _start(work, kind)
    work.update(operation, stage=stages[0])
    presenter.bind(operation, stage=preparing)
    for stage in stages[1:]:
        work.update(operation, stage=stage)
        presenter.refresh()
        assert status.currentMessage() == expected
        assert status.property("stage") == stage
        assert status.property("operationDetail") == stage
        assert status.accessibleDescription() == stage


def test_import_apply_bounds_snapshot_detail_and_preserves_cancel_terminal(
    progress,
) -> None:
    work, presenter, status, cancel, _ = progress
    operation = _start(work, OwnedWorkKind.IMPORT_APPLY)
    stage = "Loading EEG recording 2 of 10 " * 20
    work.update(
        operation,
        stage=stage,
        message="separate snapshot message",
        completed=2,
        total=10,
    )
    presenter.bind(operation, stage="Preparing import")

    def check_detail(message):
        assert status.currentMessage() == message
        assert status.property("stage") == stage
        detail = status.property("operationDetail")
        assert 0 < len(detail) <= 240
        assert status.accessibleDescription() == detail

    check_detail("Importing reviewed EEG data · Working…")
    cancel.click()
    check_detail("Cancelling · Importing reviewed EEG data")

    work.complete(operation)
    presenter.refresh()
    assert presenter.active_operation_id is None
    assert status.currentMessage() == ""
    assert status.accessibleDescription() == ""


def test_typed_import_apply_immediately_replaces_transient_and_stays_visible(
    qtbot, progress
) -> None:
    work, presenter, status, _, _ = progress
    operation = _start(work, OwnedWorkKind.IMPORT_APPLY)
    assert show_status_message(status.window(), "Import review ready", 7_000)

    for completed, stage in enumerate(
        (
            "Hashing reviewed import content",
            "Loading reviewed EEG recording 2 of 4",
            "Applying reviewed label carriers",
        ),
        start=1,
    ):
        work.update(operation, stage=stage, completed=completed, total=4)
        if completed == 1:
            presenter.bind(operation, stage="Preparing import")
        else:
            presenter.refresh()
        qtbot.wait(0)
        assert status.currentMessage() == "Importing reviewed EEG data · Working…"
        assert status.property("operationId") == operation
        assert status.property("operationKind") == "import_apply"
        assert status.property("stage") == stage
        assert status.property("operationDetail") == stage


def test_owned_progress_does_not_overwrite_higher_priority_transient(
    qtbot, surface
) -> None:
    window, status = surface
    assert show_status_message(window, "Training failed · Adjust settings", 5_000)

    assert publish_owned_operation_progress(
        window,
        operation_id="operation-1",
        kind="saliency",
        stage="Computing saliency",
        phase="running",
    )

    assert status.currentMessage() == "Training failed · Adjust settings"
    assert status.property("stage") == "Computing saliency"
    assert status.property("operationKind") == "saliency"

    qtbot.waitUntil(
        lambda: status.currentMessage() == "Computing saliency · Working…",
        timeout=1500,
    )


def test_deferred_owned_progress_ignores_deleted_status_bar(
    qtbot, monkeypatch, surface
) -> None:
    window, status = surface
    assert show_status_message(window, "Training failed", 5_000)
    assert publish_owned_operation_progress(
        window,
        operation_id="operation-deleted-status",
        stage="Computing saliency",
        phase="running",
    )

    status.deleteLater()
    qtbot.waitUntil(lambda: sip.isdeleted(status), timeout=1_000)
    # SIP's liveness probe is advisory at the callback boundary: teardown can
    # invalidate the wrapped C++ child between the probe and the first Qt
    # method call.  The deferred callback must still fail closed.
    monkeypatch.setattr(
        "XBrainLab.ui.status.sip.isdeleted",
        lambda _status_bar: False,
    )
    qtbot.wait(1_100)
