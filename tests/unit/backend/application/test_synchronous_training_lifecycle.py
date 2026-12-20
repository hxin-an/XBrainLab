"""Synchronous training completion lifecycle contract tests."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace

import pytest

from tests.unit.backend.application.application_test_support import (
    _SlowCancellationPlan,
)
from XBrainLab.backend.application.commands import CommandName
from XBrainLab.backend.application.results import (
    ChangedState,
    CommandResult,
    ErrorType,
)
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.application.state import ApplicationStateSnapshot, ErrorSnapshot
from XBrainLab.backend.application.synchronous_training_lifecycle import (
    SynchronousTrainingLifecycleCoordinator,
    TrainingCompletionRuntimePort,
)
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.trainer import Trainer


class _TrackingLock:
    def __init__(self) -> None:
        self.held = False

    def __enter__(self) -> _TrackingLock:
        assert self.held is False
        self.held = True
        return self

    def __exit__(self, *_args: object) -> None:
        assert self.held is True
        self.held = False


class _TrainingRuntime:
    def __init__(self, *, worker_complete: bool, lock: _TrackingLock) -> None:
        self.worker_complete = worker_complete
        self.lock = lock
        self.calls = 0
        self.expected_identities: list[str] = []
        self.timeouts: list[float | None] = []

    def wait_for_training_completion(
        self,
        *,
        expected_trainer_identity: str,
        expected_run: TrainingRunIdentity | None = None,
        timeout: float | None = None,
    ) -> bool:
        assert timeout is not None and timeout > 0
        assert self.lock.held is False
        self.calls += 1
        assert expected_run == TrainingRunIdentity("trainer-A", 1)
        self.expected_identities.append(expected_trainer_identity)
        self.timeouts.append(timeout)
        return self.worker_complete


class _TerminalNotifications:
    def __init__(self, *, published: bool, lock: _TrackingLock) -> None:
        self.published = published
        self.lock = lock
        self.generations: list[int | None] = []
        self.timeouts: list[float | None] = []

    def wait_for_terminal_notification(
        self,
        generation: int | None = None,
        *,
        timeout: float | None = None,
    ) -> bool:
        assert timeout is not None and timeout > 0
        assert self.lock.held is False
        self.generations.append(generation)
        self.timeouts.append(timeout)
        return self.published


@pytest.fixture
def service() -> Iterator[ApplicationService]:
    with closing(ApplicationService()) as app:
        yield app


def _started_result(
    *,
    handoff_generation: object = 17,
    run: TrainingRunIdentity | None = None,
) -> CommandResult:
    state = ApplicationStateSnapshot.empty()
    run = run or TrainingRunIdentity("trainer-A", 1)
    running = TrainingTerminalOutcome(TrainingOutcomeState.RUNNING, run)
    return CommandResult.success_result(
        command_name=CommandName.TRAIN.value,
        message="Training started.",
        state=replace(
            state, training=replace(state.training, terminal_outcome=running)
        ),
        changed_state=ChangedState(datasets_changed=True),
        diagnostics={
            "append": False,
            "synchronous_completion_deferred": True,
            "training_handoff_generation": handoff_generation,
            "training_trainer_identity": run.trainer_id,
        },
    )


def _coordinator(
    *,
    runtime: TrainingCompletionRuntimePort,
    notifications: _TerminalNotifications,
    lock: _TrackingLock,
    service: ApplicationService,
    retry_terminal_delivery: Callable[[], bool] = lambda: False,
) -> SynchronousTrainingLifecycleCoordinator:
    def finish(
        outcome: str | Exception, before: ApplicationStateSnapshot
    ) -> CommandResult:
        assert lock.held
        return service._complete_synchronous_training(outcome, before)

    return SynchronousTrainingLifecycleCoordinator(
        training_runtime=runtime,
        terminal_notifications=notifications,
        retry_terminal_delivery=retry_terminal_delivery,
        command_lock=lock,
        complete_training=finish,
        completion_is_closed=lambda: service.is_closed,
    )


@pytest.fixture
def completed_run(service) -> TrainingRunIdentity:
    plan = _SlowCancellationPlan()
    plan.release.set()
    trainer = Trainer([plan])
    service.study.training_manager.trainer = trainer
    trainer.run()
    outcome = trainer.get_terminal_outcome()
    assert outcome.successful and outcome.run is not None
    return outcome.run


def test_same_trainer_restart_cannot_complete_an_older_command(service, completed_run):
    started = _started_result(run=completed_run)
    service.study.training_manager.trainer.run()
    result = service._complete_synchronous_training(
        completed_run.trainer_id, started.state
    )
    assert result.failed
    assert result.error_type is ErrorType.TRAINING
    assert "runtime changed" in result.message


@pytest.mark.parametrize("reliable", [True, False])
def test_completion_waits_for_exact_terminal_then_verifies_and_merges_result(
    monkeypatch, service, reliable
) -> None:
    lock = _TrackingLock()
    runtime = _TrainingRuntime(worker_complete=True, lock=lock)
    notifications = _TerminalNotifications(published=True, lock=lock)
    after = replace(
        ApplicationStateSnapshot.empty(),
        training=replace(
            ApplicationStateSnapshot.empty().training,
            progress_message="Training completed.",
        ),
    )
    if not reliable:
        after = ApplicationStateSnapshot.empty(
            read_errors=["training projection unavailable"]
        )
    service._last_error = ErrorSnapshot(message="previous failure")
    call_order: list[str] = []

    def terminal_outcome() -> TrainingTerminalOutcome:
        assert lock.held is True
        call_order.append("verify_terminal_outcome")
        return TrainingTerminalOutcome(
            TrainingOutcomeState.COMPLETED, TrainingRunIdentity("trainer-A", 1)
        )

    def get_state() -> ApplicationStateSnapshot:
        assert lock.held is True
        assert service._last_error is None
        call_order.append("verify_state")
        return after

    monkeypatch.setattr(service.training_runtime, "terminal_outcome", terminal_outcome)
    monkeypatch.setattr(service, "get_state", get_state)
    coordinator = _coordinator(
        runtime=runtime,
        notifications=notifications,
        lock=lock,
        service=service,
    )

    result = coordinator.complete_deferred(_started_result())

    assert runtime.calls == 1
    assert runtime.expected_identities == ["trainer-A"]
    assert len(runtime.timeouts) == 1
    assert notifications.generations == [17]
    assert call_order == ["verify_terminal_outcome", "verify_state"]
    assert result.diagnostics["terminal_outcome"] == "completed"
    assert result.diagnostics["training_handoff_generation"] == 17
    assert "synchronous_completion_deferred" not in result.diagnostics
    if not reliable:
        assert result.failed and not result.recoverable
        assert result.error_type is ErrorType.INTERNAL
        assert result.changed_state == ChangedState(
            datasets_changed=True, error_changed=True, state_unknown=True
        )
        assert result.diagnostics["state_refresh_failed"] is True
        assert (
            result.diagnostics["state_refresh_error"]
            == "training projection unavailable"
        )
        return
    assert result.ok
    assert result.message == "Training completed."
    assert result.state == after
    assert result.changed_state == ChangedState(
        datasets_changed=True,
        training_changed=True,
    )
    assert result.diagnostics == {
        "append": False,
        "training_handoff_generation": 17,
        "training_trainer_identity": "trainer-A",
        "terminal_outcome": "completed",
        "training_run": {"trainer_id": "trainer-A", "run_id": 1},
    }


def test_late_completion_after_close_cannot_mutate_application_state() -> None:
    service = ApplicationService(Study())
    before_error = service._last_error
    before_publication = service._view_coordinator.committed()
    callbacks: list[ApplicationViewPublication] = []
    service.subscribe("application_view_publication_changed", callbacks.append)
    service.close()

    result = service.synchronous_training_lifecycle.complete_deferred(_started_result())

    assert service.is_closed is True
    assert service._last_error is before_error
    assert service._view_coordinator.committed() == before_publication
    assert callbacks == []
    assert result.failed is True
    assert result.changed_state == ChangedState()
    assert result.diagnostics["application_service_closed"] is True


@pytest.mark.parametrize(
    ("worker_complete", "handoff_generation", "terminal_published", "message"),
    [
        (False, 17, True, "Training completion could not be verified."),
        (True, None, True, "Training terminal handoff identity is unavailable."),
        (True, 17, False, "Training terminal status could not be verified."),
    ],
)
def test_completion_resolution_failures_use_normal_handler_failure_mapping(
    service: ApplicationService,
    worker_complete: bool,
    handoff_generation: object,
    terminal_published: bool,
    message: str,
) -> None:
    lock = _TrackingLock()
    runtime = _TrainingRuntime(worker_complete=worker_complete, lock=lock)
    notifications = _TerminalNotifications(
        published=terminal_published,
        lock=lock,
    )
    coordinator = _coordinator(
        runtime=runtime,
        notifications=notifications,
        lock=lock,
        service=service,
    )

    result = coordinator.complete_deferred(
        _started_result(handoff_generation=handoff_generation)
    )

    assert result.state.last_error is not None
    assert result.state.last_error.message == message
    assert result.failed is True
    assert result.message == message
    assert result.error_type is ErrorType.TRAINING
    assert result.changed_state.datasets_changed
    assert result.changed_state.error_changed
    assert result.diagnostics["training_failed"]
    assert "synchronous_completion_deferred" not in result.diagnostics
    assert notifications.generations == (
        [17] if worker_complete and handoff_generation == 17 else []
    )
    assert runtime.calls == (0 if handoff_generation is None else 1)


@pytest.mark.parametrize("delivered", [True, False])
def test_terminal_notification_has_one_bounded_retry(
    service, completed_run, delivered
) -> None:
    lock = _TrackingLock()
    notifications = _TerminalNotifications(published=False, lock=lock)
    retries: list[bool] = []

    def retry() -> bool:
        retries.append(lock.held)
        notifications.published = delivered
        return True

    coordinator = _coordinator(
        runtime=service.training_runtime,
        notifications=notifications,
        lock=lock,
        service=service,
        retry_terminal_delivery=retry,
    )
    result = coordinator.complete_deferred(_started_result(run=completed_run))

    assert result.ok is delivered
    if not delivered:
        assert result.message == "Training terminal status could not be verified."
    assert retries == [False]
    assert notifications.generations == [17, 17]
    assert all(
        timeout is not None and timeout > 0 for timeout in notifications.timeouts
    )


def test_start_phase_identity_cannot_be_overwritten_by_completion_diagnostics() -> None:
    started = _started_result(handoff_generation=37)
    completed = replace(
        started,
        diagnostics={
            "training_handoff_generation": 99,
            "training_trainer_identity": "trainer-B",
            "terminal_outcome": "completed",
        },
    )

    merged = SynchronousTrainingLifecycleCoordinator._merge_result_envelopes(
        started,
        completed,
    )

    assert merged.diagnostics["training_handoff_generation"] == 37
    assert merged.diagnostics["training_trainer_identity"] == "trainer-A"
    assert merged.diagnostics["terminal_outcome"] == "completed"


def test_application_services_share_one_study_training_admission_lock() -> None:
    study = Study()
    first = ApplicationService(study)
    second = ApplicationService(study)
    try:
        assert first._synchronous_training_lifecycle_lock is (
            second._synchronous_training_lifecycle_lock
        )
        assert first._synchronous_training_lifecycle_lock is (
            study._synchronous_training_lifecycle_lock
        )
    finally:
        first.close()
        second.close()
