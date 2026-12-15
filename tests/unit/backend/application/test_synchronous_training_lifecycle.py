"""Synchronous training completion lifecycle contract tests."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.commands import CommandName, TrainCommand
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.results import (
    ChangedState,
    CommandResult,
    CommandStatus,
    ErrorType,
)
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.application.state import ApplicationStateSnapshot, ErrorSnapshot
from XBrainLab.backend.application.synchronous_training_lifecycle import (
    SynchronousTrainingLifecycleCoordinator,
)
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)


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


def _publication(state: ApplicationStateSnapshot) -> ApplicationViewPublication:
    return ApplicationViewPublication(
        generation=1,
        state=state,
        capabilities=build_capability_policy(state),
    )


def _started_result(
    *,
    handoff_generation: object = 17,
) -> CommandResult:
    state = ApplicationStateSnapshot.empty()
    running = TrainingTerminalOutcome(
        TrainingOutcomeState.RUNNING, TrainingRunIdentity("trainer-A", 1)
    )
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
            "training_trainer_identity": "trainer-A",
        },
    )


def _coordinator(
    *,
    runtime: _TrainingRuntime,
    notifications: _TerminalNotifications,
    lock: _TrackingLock,
    after: ApplicationStateSnapshot,
    complete_training: Any,
    handler_failure: Any,
    retry_terminal_delivery: Any = lambda: False,
) -> SynchronousTrainingLifecycleCoordinator:
    publication = _publication(after)
    return SynchronousTrainingLifecycleCoordinator(
        training_runtime=runtime,
        terminal_notifications=notifications,
        retry_terminal_delivery=retry_terminal_delivery,
        command_lock=lock,
        complete_training=complete_training,
        committed_publication=lambda: publication,
        handler_failure=handler_failure,
        completion_is_closed=lambda: False,
    )


def test_same_trainer_restart_cannot_complete_an_older_command(monkeypatch):
    service = ApplicationService(Study())
    newer = TrainingTerminalOutcome(
        TrainingOutcomeState.COMPLETED, TrainingRunIdentity("trainer-A", 2)
    )
    monkeypatch.setattr(service.training_runtime, "terminal_outcome", lambda: newer)
    try:
        with pytest.raises(ApplicationError, match="runtime changed"):
            service._complete_synchronous_training("trainer-A", _started_result().state)
    finally:
        service.close()


@pytest.mark.parametrize("reliable", [True, False])
def test_completion_waits_for_exact_terminal_then_verifies_and_merges_result(
    monkeypatch, reliable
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
    service = ApplicationService(Study())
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
        after=after,
        complete_training=service._complete_synchronous_training,
        handler_failure=lambda *_args: pytest.fail(
            "completion should not map to failure"
        ),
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
    service.close()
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
    state = _started_result().state
    captured_errors: list[Exception] = []

    def handler_failure(
        name: CommandName,
        before: ApplicationStateSnapshot,
        _publication: ApplicationViewPublication,
        error: Exception,
    ) -> CommandResult:
        assert lock.held is True
        assert name is CommandName.TRAIN
        assert before == state
        captured_errors.append(error)
        assert isinstance(error, ApplicationError)
        return CommandResult.failure_result(
            command_name=name.value,
            message=str(error),
            state=state,
            changed_state=ChangedState(error_changed=True),
            error_type=error.error_type,
            recoverable=error.recoverable,
            diagnostics=error.diagnostics,
        )

    coordinator = _coordinator(
        runtime=runtime,
        notifications=notifications,
        lock=lock,
        after=state,
        complete_training=lambda *_args: pytest.fail(
            "terminal outcome verification must not run"
        ),
        handler_failure=handler_failure,
    )

    result = coordinator.complete_deferred(
        _started_result(handoff_generation=handoff_generation)
    )

    assert len(captured_errors) == 1
    assert result.failed is True
    assert result.message == message
    assert result.error_type is ErrorType.TRAINING
    assert result.changed_state == ChangedState(
        datasets_changed=True,
        error_changed=True,
    )
    assert "synchronous_completion_deferred" not in result.diagnostics
    assert notifications.generations == (
        [17] if worker_complete and handoff_generation == 17 else []
    )
    assert runtime.calls == (0 if handoff_generation is None else 1)


def test_background_delivery_failure_keeps_completion_evidence() -> None:
    started = _started_result()

    result = SynchronousTrainingLifecycleCoordinator.background_delivery_failure(
        started,
        reason="Terminal delivery could not be verified.",
        invalid_handoff=True,
    )

    assert result.status is CommandStatus.FAILED
    assert result.error_type is ErrorType.INTERNAL
    assert result.recoverable is True
    assert result.changed_state == started.changed_state
    assert result.diagnostics == {
        **started.diagnostics,
        "background_delivery_incomplete": True,
        "training_handoff_generation_invalid": True,
    }


@pytest.mark.parametrize("value", [None, True, False, 0, -1, 1.5, "17"])
def test_handoff_generation_rejects_invalid_values(value: object) -> None:
    result = _started_result(handoff_generation=value)

    assert SynchronousTrainingLifecycleCoordinator.handoff_generation(result) is None


def test_handoff_generation_accepts_positive_integer() -> None:
    result = _started_result(handoff_generation=23)

    assert SynchronousTrainingLifecycleCoordinator.handoff_generation(result) == 23


def test_terminal_notification_can_be_recovered_without_unbounded_wait() -> None:
    lock = _TrackingLock()
    runtime = _TrainingRuntime(worker_complete=True, lock=lock)
    notifications = _TerminalNotifications(published=False, lock=lock)
    after = ApplicationStateSnapshot.empty()
    retries: list[bool] = []

    def retry() -> bool:
        retries.append(lock.held)
        notifications.published = True
        return True

    coordinator = _coordinator(
        runtime=runtime,
        notifications=notifications,
        lock=lock,
        after=after,
        complete_training=lambda _identity, _before: _started_result(),
        handler_failure=lambda *_args: pytest.fail("recovery should succeed"),
        retry_terminal_delivery=retry,
    )

    result = coordinator.complete_deferred(_started_result())

    assert result.ok is True
    assert retries == [False]
    assert notifications.generations == [17, 17]
    assert all(
        timeout is not None and timeout > 0 for timeout in notifications.timeouts
    )


def test_terminal_notification_retry_is_bounded_when_delivery_stays_missing() -> None:
    lock = _TrackingLock()
    runtime = _TrainingRuntime(worker_complete=True, lock=lock)
    notifications = _TerminalNotifications(published=False, lock=lock)
    state = ApplicationStateSnapshot.empty()
    retries: list[bool] = []

    def handler_failure(
        name: CommandName,
        _before: ApplicationStateSnapshot,
        _publication: ApplicationViewPublication,
        error: Exception,
    ) -> CommandResult:
        return CommandResult.failure_result(
            command_name=name.value,
            message=str(error),
            state=state,
            changed_state=ChangedState(error_changed=True),
            error_type=ErrorType.TRAINING,
            recoverable=True,
        )

    coordinator = _coordinator(
        runtime=runtime,
        notifications=notifications,
        lock=lock,
        after=state,
        complete_training=lambda *_args: pytest.fail(
            "terminal verification must not run"
        ),
        handler_failure=handler_failure,
        retry_terminal_delivery=lambda: (retries.append(lock.held) or True),
    )

    result = coordinator.complete_deferred(_started_result())

    assert result.failed is True
    assert result.message == "Training terminal status could not be verified."
    assert retries == [False]
    assert notifications.generations == [17, 17]
    assert len(notifications.timeouts) == 2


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


@pytest.mark.parametrize("interrupt", [None, "completion", "publication"])
def test_application_service_keeps_training_admitted_until_delivery(
    monkeypatch, interrupt
):
    service = ApplicationService(Study())
    lifecycle = service.synchronous_training_lifecycle
    started = _started_result(handoff_generation=29)
    completed = replace(
        started,
        message="Training completed.",
        diagnostics={"training_handoff_generation": 29},
    )
    stages = []

    def checkpoint(stage):
        assert not lifecycle.wait_until_quiescent(timeout=0)
        assert not service._synchronous_training_lifecycle_lock.locked()
        stages.append(stage)
        if stage == interrupt:
            raise InterruptedError(stage)

    def complete(result):
        assert result is started
        checkpoint("completion")
        return completed

    def wait(*, timeout, training_handoff_generation):
        assert timeout > 0
        assert training_handoff_generation == 29
        checkpoint("handoff")
        return True

    monkeypatch.setattr(service, "_execute_serialized", lambda _command: started)
    monkeypatch.setattr(lifecycle, "complete_deferred", complete)
    monkeypatch.setattr(service, "wait_for_background_tasks", wait)
    publish = service._publish_committed_view

    def publish_and_check():
        checkpoint("publication")
        return publish()

    monkeypatch.setattr(service, "_publish_committed_view", publish_and_check)
    command = TrainCommand(interactive=False)
    if interrupt:
        with pytest.raises(InterruptedError, match=interrupt):
            service.execute(command)
    else:
        assert service.execute(command) == completed
        assert stages == ["completion", "handoff", "publication"]
    assert lifecycle.wait_until_quiescent(timeout=0)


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
