"""Application boundary: training lifecycle behavior."""

from __future__ import annotations

import gc
from threading import Condition, Event, Lock, Thread, current_thread
from typing import Any, cast
from unittest.mock import MagicMock
from weakref import ref

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _configured_training_service,
    _publish_mock_training_identity,
    _RecoveryBlockingPlan,
    _SlowCancellationPlan,
)
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ChangedState,
    CommandName,
    CommandResult,
    ErrorType,
    QueryStateCommand,
    SaveDatasetSplitCommand,
    StopTrainingCommand,
    TrainCommand,
    get_application_service,
)
from XBrainLab.backend.application.owned_work import OwnedWorkPhase
from XBrainLab.backend.application.synchronous_training_lifecycle import verify_delivery
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingLifecycleEvent,
    TrainingOutcomeState,
    TrainingRunIdentity,
)
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder


def _use_trainer_for_plan_generation(
    service: ApplicationService, trainer: Trainer
) -> None:
    def generate_plan(*, force_update: bool = False, append: bool = False) -> None:
        service.study.training_manager.trainer = trainer

    service.study.generate_plan = generate_plan  # type: ignore[method-assign]


def _ready_trainer(service: ApplicationService) -> Trainer:
    plan = _SlowCancellationPlan()
    plan.release.set()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    _use_trainer_for_plan_generation(service, trainer)
    return trainer


def _train_synchronously(service):
    return service.execute(
        TrainCommand(
            confirmed=True,
            interactive=False,
            resource_preflight_confirmed=True,
        ),
    )


def test_peer_train_rejected_during_training_started_callback():
    service = _configured_training_service()
    peer = ApplicationService(service.study)
    _ready_trainer(service)
    results = []

    def try_peer():
        results.append(_train_synchronously(peer))

    service.training.subscribe("training_started", try_peer)
    worker = Thread(target=_train_synchronously, args=(service,), daemon=True)
    worker.start()
    worker.join(THREAD_WATCHDOG_SECONDS)
    assert not worker.is_alive()
    assert results[0].failed and results[0].diagnostics["application_busy"]
    peer.close()
    service.close()


def test_training_started_close_leaves_a_retryable_fence():
    service = _configured_training_service()
    _ready_trainer(service)
    callbacks = []

    def close():
        service.close()
        callbacks.append(service.shutdown_lifecycle.snapshot())

    service.training.subscribe("training_started", close)
    worker = Thread(target=_train_synchronously, args=(service,), daemon=True)
    worker.start()
    worker.join(THREAD_WATCHDOG_SECONDS)
    assert not worker.is_alive()
    (state,) = callbacks
    assert state.fenced and not state.stopping
    service.close()
    assert service.is_closed


def test_unowned_training_does_not_belong_to_an_outer_study() -> None:
    outer = ApplicationService(Study())
    inner = _configured_training_service()
    plan = _RecoveryBlockingPlan()
    _use_trainer_for_plan_generation(inner, Trainer([cast(TrainingPlanHolder, plan)]))
    command = TrainCommand(
        confirmed=True, interactive=True, resource_preflight_confirmed=True
    )
    operation_id = outer.begin_owned_operation(command).operation_id
    outer.owned_work.claim_start(operation_id)
    try:
        with outer.owned_work.bind(operation_id):
            assert inner.execute(command).ok
        assert plan.started.wait(THREAD_WATCHDOG_SECONDS)
        assert outer.cancel_owned_operation(operation_id)
        assert not plan.interrupt_requested.is_set()
    finally:
        outer.owned_work.finish_cancelled(operation_id)
        plan.set_interrupt()
        inner.wait_for_background_tasks(timeout=THREAD_WATCHDOG_SECONDS)


@pytest.mark.parametrize("during_startup", [False, True])
def test_cancel_synchronous_training_owns_only_the_started_run(
    monkeypatch, during_startup
):
    service = _configured_training_service()
    plan = _RecoveryBlockingPlan()
    _use_trainer_for_plan_generation(service, Trainer([cast(TrainingPlanHolder, plan)]))
    command = TrainCommand(
        confirmed=True, interactive=False, resource_preflight_confirmed=True
    )
    operation_id = service.begin_owned_operation(command).operation_id
    results = []
    register = service.owned_work.on_cancel
    registered = Event()

    def bind_worker(identity, cancel):
        if during_startup:
            assert service.cancel_owned_operation(operation_id)
        register(identity, cancel)
        registered.set()

    monkeypatch.setattr(service.owned_work, "on_cancel", bind_worker)
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation_id)
        )
    )
    worker.start()
    try:
        assert registered.wait(THREAD_WATCHDOG_SECONDS)
        if not during_startup:
            assert plan.started.wait(THREAD_WATCHDOG_SECONDS)
            assert service.cancel_owned_operation(operation_id)
        assert plan.interrupt_requested.wait(THREAD_WATCHDOG_SECONDS)
    finally:
        plan.set_interrupt()
        worker.join(THREAD_WATCHDOG_SECONDS)
    assert not worker.is_alive()
    assert results[0].error_type is ErrorType.TRAINING
    assert results[0].diagnostics["terminal_outcome"] == "cancelled"
    assert service.get_owned_operation(operation_id).phase is OwnedWorkPhase.CANCELLED
    assert service.wait_for_background_tasks(timeout=THREAD_WATCHDOG_SECONDS)


def test_synchronous_train_command_allows_stop_command_to_reach_active_worker() -> None:
    service = _configured_training_service()
    plan = _RecoveryBlockingPlan()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])

    _use_trainer_for_plan_generation(service, trainer)
    train_results: list[CommandResult] = []
    stop_results: list[CommandResult] = []
    train_thread = Thread(
        target=lambda: train_results.append(_train_synchronously(service))
    )
    stop_thread = Thread(
        target=lambda: stop_results.append(
            service.execute(StopTrainingCommand(wait_timeout=THREAD_WATCHDOG_SECONDS))
        )
    )

    train_thread.start()
    assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    stop_thread.start()
    stop_reached_worker = plan.interrupt_requested.wait(timeout=0.25)
    if not stop_reached_worker:
        # Release only this test's worker so a red assertion cannot leak a thread.
        plan.set_interrupt()

    train_thread.join(timeout=THREAD_WATCHDOG_SECONDS)
    stop_thread.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not train_thread.is_alive()
    assert not stop_thread.is_alive()
    assert stop_reached_worker is True
    assert len(stop_results) == 1
    assert stop_results[0].ok is True
    assert stop_results[0].diagnostics["terminal_outcome"] == "cancelled"
    assert len(train_results) == 1
    assert train_results[0].failed is True
    assert train_results[0].error_type is ErrorType.TRAINING
    assert train_results[0].message == "Training was cancelled."


def test_stop_command_reports_requested_until_real_worker_exit() -> None:
    class MisnamedStop(StopTrainingCommand):
        _name = CommandName.QUERY_STATE

    service = ApplicationService(Study())
    plan = _SlowCancellationPlan()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    service.study.training_manager.trainer = trainer
    trainer.run(interact=True)
    assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    committed_before_stop = service.get_view_publication().state

    try:
        rejected = service.execute(MisnamedStop(wait_timeout=0.01))
        assert not plan.interrupt_requested.is_set()
        assert rejected.failed and rejected.error_type is ErrorType.VALIDATION
        assert rejected.state == committed_before_stop

        result = service.execute(StopTrainingCommand(wait_timeout=0.01))

        assert result.ok is True
        assert result.message == "Training stop requested."
        assert result.diagnostics["stopped"] is False
        assert result.diagnostics["terminal_outcome"] == "stop_requested"
        assert result.diagnostics["state_publication_deferred"] is True
        assert result.state == committed_before_stop
        assert trainer.is_running() is True
    finally:
        plan.release.set()
        thread = trainer.job_thread
        if thread is not None:
            thread.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert trainer.is_running() is False
    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED


def test_train_command_blocked_until_backend_ready():
    service = ApplicationService(Study())

    result = service.execute(TrainCommand())

    assert result.failed is True
    assert result.error_type == ErrorType.PRECONDITION
    assert (
        "Save a valid data splitting specification before training." in result.message
    )
    assert result.state.training.has_trainer is False


def test_train_command_requires_confirmation_before_long_running_start():
    service = _configured_training_service()
    service.training.start_training = MagicMock(return_value=1)

    result = service.execute(TrainCommand())
    _publish_mock_training_identity(service)
    confirmed = service.execute(TrainCommand(confirmed=True))

    assert result.failed is True
    assert result.error_type == ErrorType.CONFIRMATION_REQUIRED
    assert confirmed.ok is True
    service.training.start_training.assert_called_once()


@pytest.mark.parametrize(
    ("failure_message", "is_oom"),
    [
        ("CUDA out of memory during training. Reduce batch size.", True),
        ("training data loader failed", False),
    ],
)
def test_synchronous_train_command_returns_failed_result_for_plan_failure(
    failure_message: str,
    is_oom: bool,
) -> None:
    service = _configured_training_service()

    plan = _SlowCancellationPlan()

    def fail():
        plan.error = failure_message

    plan.train = fail
    _use_trainer_for_plan_generation(service, Trainer([plan]))

    result = _train_synchronously(service)

    assert result.ok is False
    assert result.failed is True
    assert result.error_type is ErrorType.TRAINING
    assert result.recoverable is True
    assert result.message == failure_message
    assert result.diagnostics["training_failed"] is True
    assert result.diagnostics["cuda_oom"] is is_oom
    assert result.state.training.progress_message == f"Error: {failure_message}"


def test_train_restart_cleanup_waits_before_command_lock_and_fails_recoverably(
    monkeypatch,
) -> None:
    service = _configured_training_service()
    trainer = _ready_trainer(service)
    command_lock = Lock()
    service._command_lock = command_lock
    lock_was_free: list[bool] = []

    def wait_until_restart_safe(*, timeout: float | None = None) -> bool:
        assert timeout == 2.0
        acquired = command_lock.acquire(blocking=False)
        lock_was_free.append(acquired)
        if acquired:
            command_lock.release()
        return False

    monkeypatch.setattr(
        service.training,
        "wait_until_restart_safe",
        wait_until_restart_safe,
    )

    result = service.execute(
        TrainCommand(
            confirmed=True, interactive=True, resource_preflight_confirmed=True
        )
    )

    assert lock_was_free == [True]
    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.recoverable is True
    assert result.diagnostics["training_restart_pending"] is True
    assert trainer.job_thread is None
    assert not service.training_runtime.has_trainer()


def test_wait_for_background_tasks_waits_for_saliency_job() -> None:
    service = ApplicationService(Study())
    call_order = []
    timeouts = []

    def record(stage):
        def wait(timeout=None):
            call_order.append(stage)
            timeouts.append(timeout)
            return True

        return wait

    def monitor(generation=None, timeout=None):
        return record(f"monitor_terminal:{generation}")(timeout)

    service.training.wait_for_terminal_notification = monitor
    service.publication_lifecycle.publish_training_terminal_state = record(
        "terminal_reconcile"
    )
    service.training_publications.wait_for_training_delivery = record(
        "training_terminal"
    )
    service.training_runtime.wait_for_saliency_job = record("saliency")
    service.training_runtime.wait_for_saliency_delivery = record("manager_terminal")
    service.training_publications.wait_for_saliency_delivery = record(
        "saliency_terminal"
    )

    assert (
        service.wait_for_background_tasks(timeout=1.0, training_handoff_generation=23)
        is True
    )
    assert call_order == [
        "monitor_terminal:23",
        "terminal_reconcile",
        "training_terminal",
        "saliency",
        "manager_terminal",
        "saliency_terminal",
    ]
    monitor_timeout, _, training_timeout, saliency_timeout, *_ = timeouts
    assert 0.0 <= saliency_timeout <= training_timeout <= monitor_timeout <= 1.0


@pytest.mark.parametrize("recovered", [False, True])
def test_background_wait_requires_terminal_reconciliation_after_empty_ledger(
    monkeypatch, recovered
) -> None:
    """Only a successful retry can recover from a monitor refresh failure."""
    service = ApplicationService(Study())
    reconcile = MagicMock(side_effect=[False, recovered])
    monkeypatch.setattr(
        service.publication_lifecycle, "publish_training_terminal_state", reconcile
    )

    assert service.wait_for_background_tasks(timeout=1.0) is recovered
    assert reconcile.call_count == 2


@pytest.mark.parametrize("failed", [False, True], ids=["success", "plan-failure"])
def test_synchronous_train_waits_for_real_monitor_terminal_handoff(
    monkeypatch, failed
) -> None:
    """Worker exit alone is not completion until monitor callbacks have returned."""
    service = _configured_training_service()
    plan = _SlowCancellationPlan()
    failure_message = "training data loader failed"
    if failed:
        train = plan.train

        def fail_after_release():
            train()
            plan.error = failure_message

        monkeypatch.setattr(plan, "train", fail_after_release)
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    monitor_waiting = Event()
    release_monitor_poll = Event()
    terminal_events: list[TrainingLifecycleEvent] = []
    results: list[CommandResult] = []
    failures: list[BaseException] = []

    def controlled_monitor_wait(_timeout: float | None = None) -> bool:
        monitor_waiting.set()
        assert release_monitor_poll.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return False

    def execute_train() -> None:
        try:
            results.append(_train_synchronously(service))
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    _use_trainer_for_plan_generation(service, trainer)
    training_state = cast(Any, service.training)
    monkeypatch.setattr(
        training_state._shutdown_event,
        "wait",
        controlled_monitor_wait,
    )
    service.training.subscribe("training_terminal_published", terminal_events.append)
    train_thread = Thread(target=execute_train, name="synchronous-train")

    train_thread.start()
    assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    assert monitor_waiting.wait(timeout=THREAD_WATCHDOG_SECONDS)
    plan.release.set()
    worker = trainer.job_thread
    assert worker is not None
    worker.join(timeout=THREAD_WATCHDOG_SECONDS)
    assert not worker.is_alive()
    returned_before_terminal_handoff = not train_thread.is_alive()
    release_monitor_poll.set()
    train_thread.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert returned_before_terminal_handoff is False
    assert not train_thread.is_alive()
    assert failures == []
    assert len(results) == 1
    if failed:
        assert results[0].failed is True
        assert results[0].error_type is ErrorType.TRAINING
        assert results[0].message == failure_message
        return
    assert results[0].ok is True
    assert isinstance(results[0].diagnostics["training_handoff_generation"], int)
    assert len(terminal_events) == 1


def test_same_study_rejects_a_second_writer_until_training_handoff_finishes(
    monkeypatch,
):
    """A second service can retry only after the first handoff."""
    first = _configured_training_service()
    second = ApplicationService(first.study)
    first_trainer = _ready_trainer(first)
    waiting = Event()
    release = Event()
    generations = []
    results = []

    def wait(*, timeout, training_handoff_generation):
        assert timeout == 300.0
        generations.append(training_handoff_generation)
        waiting.set()
        return release.wait(THREAD_WATCHDOG_SECONDS)

    monkeypatch.setattr(first, "wait_for_background_tasks", wait)
    worker = Thread(target=lambda: results.append(_train_synchronously(first)))
    worker.start()
    try:
        assert waiting.wait(THREAD_WATCHDOG_SECONDS)
        split = SaveDatasetSplitCommand(split_strategy="trial")
        rejected = second.execute(split)
        assert rejected.error_type is ErrorType.PRECONDITION
        assert rejected.diagnostics["application_busy"]
    finally:
        release.set()
        worker.join(THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert results[0].ok
    assert results[0].diagnostics["training_trainer_identity"] == (
        first_trainer.get_state_snapshot_identity()
    )
    assert generations == [results[0].diagnostics["training_handoff_generation"]]
    assert second.execute(split).ok
    second_trainer = _ready_trainer(second)
    second_result = _train_synchronously(second)
    assert second_result.ok
    assert second_result.diagnostics["training_trainer_identity"] == (
        second_trainer.get_state_snapshot_identity()
    )
    assert second_result.diagnostics["training_handoff_generation"] > generations[0]


@pytest.mark.parametrize(
    "waiting_for_terminal", [True, False], ids=["terminal", "worker"]
)
def test_close_unblocks_synchronous_train(monkeypatch, waiting_for_terminal):
    service = _configured_training_service()
    plan = _SlowCancellationPlan() if waiting_for_terminal else _RecoveryBlockingPlan()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    _use_trainer_for_plan_generation(service, trainer)
    waiting = Event()
    cancelled = Event()
    results = []
    cancel = service.study.training_state_service.cancel_terminal_notification_waits
    wait_worker = service.training_runtime.wait_for_training_completion

    def wait_for_terminal(generation=None, *, timeout=None):
        assert generation is not None and generation > 0
        waiting.set()
        assert cancelled.wait(THREAD_WATCHDOG_SECONDS)
        return False

    def cancel_terminal(reason):
        cancel(reason)
        assert reason == "Application service is closing."
        cancelled.set()

    def wait_for_worker(**kwargs):
        assert (
            kwargs["expected_trainer_identity"] == trainer.get_state_snapshot_identity()
        )
        assert kwargs["timeout"] > 0
        waiting.set()
        return wait_worker(**kwargs)

    if waiting_for_terminal:
        plan.release.set()
        monkeypatch.setattr(
            service.training, "wait_for_terminal_notification", wait_for_terminal
        )
        monkeypatch.setattr(
            service.training, "cancel_terminal_notification_waits", cancel_terminal
        )
    else:
        monkeypatch.setattr(
            service.training_runtime, "wait_for_training_completion", wait_for_worker
        )

    worker = Thread(target=lambda: results.append(_train_synchronously(service)))
    worker.start()
    try:
        assert waiting.wait(THREAD_WATCHDOG_SECONDS)
        service.close()
        assert service.is_closed
        if waiting_for_terminal:
            assert cancelled.is_set()
        else:
            assert plan.interrupt_requested.is_set()
    finally:
        cancelled.set()
        plan.set_interrupt()
        worker.join(THREAD_WATCHDOG_SECONDS)

    assert not worker.is_alive()
    assert results[0].failed


def test_close_does_not_commit_while_real_synchronous_worker_ignores_stop() -> None:
    service = _configured_training_service()
    plan = _SlowCancellationPlan()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    results: list[CommandResult] = []

    _use_trainer_for_plan_generation(service, trainer)
    train_thread = Thread(
        target=lambda: results.append(_train_synchronously(service)),
        name="stubborn-synchronous-train",
    )

    train_thread.start()
    assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    try:
        service.close()
        closed_while_worker_was_alive = service.is_closed
    finally:
        plan.release.set()
        train_thread.join(timeout=THREAD_WATCHDOG_SECONDS)
        if not service.is_closed:
            service.close()

    assert plan.interrupt_requested.is_set()
    assert closed_while_worker_was_alive is False
    assert not train_thread.is_alive()
    assert len(results) == 1


def test_close_stop_exception_keeps_service_open_and_runtime_owned(monkeypatch) -> None:
    study = Study()
    service = get_application_service(study)
    original_stop = service.training_runtime.stop_training

    def fail_stop(*, wait_timeout: float | None = None) -> bool:
        del wait_timeout
        raise RuntimeError("stop failed")

    monkeypatch.setattr(service.training_runtime, "stop_training", fail_stop)

    service.close()

    assert service.is_closed is False
    assert get_application_service(study) is service

    monkeypatch.setattr(service.training_runtime, "stop_training", original_stop)
    service.close()


def test_close_retries_without_releasing_runtime_when_preview_is_not_quiescent(
    monkeypatch,
) -> None:
    study = Study()
    service = get_application_service(study)
    close_results = iter((False, True))
    monkeypatch.setattr(
        service.training_resource_preview,
        "close",
        lambda timeout=2.0: next(close_results),
    )

    service.close()

    assert service.is_closed is False
    assert get_application_service(study) is service

    service.close()

    assert service.is_closed is True


@pytest.mark.parametrize("other_service", [False, True])
def test_close_waits_for_synchronous_completion_publication_to_quiesce(
    monkeypatch,
    other_service,
) -> None:
    service = _configured_training_service()
    plan = _SlowCancellationPlan()
    trainer = Trainer([cast(TrainingPlanHolder, plan)])
    completion_wait_entered = Event()
    release_completion_wait = Event()
    close_done = Event()
    callback_states: list[bool] = []
    results: list[CommandResult] = []
    original_wait = service.training_runtime.wait_for_training_completion

    def delayed_completion_wait(
        *,
        expected_trainer_identity: str | None = None,
        expected_run: TrainingRunIdentity | None = None,
        timeout: float | None = None,
    ) -> bool:
        completion_wait_entered.set()
        assert release_completion_wait.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_wait(
            expected_trainer_identity=expected_trainer_identity,
            expected_run=expected_run,
            timeout=timeout,
        )

    def observe_publication(_publication: object) -> bool:
        callback_states.append(service.is_closed)
        return True

    _use_trainer_for_plan_generation(service, trainer)
    monkeypatch.setattr(
        service.training_runtime,
        "wait_for_training_completion",
        delayed_completion_wait,
    )
    service.subscribe(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        observe_publication,
    )
    train_thread = Thread(
        target=lambda: results.append(_train_synchronously(service)),
        name="late-synchronous-completion",
    )
    closing = ApplicationService(service.study) if other_service else service
    close_thread = Thread(
        target=lambda: (closing.close(), close_done.set()),
        name="close-during-synchronous-completion",
    )

    train_thread.start()
    assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
    plan.release.set()
    assert completion_wait_entered.wait(timeout=THREAD_WATCHDOG_SECONDS)
    close_thread.start()
    closed_while_completion_was_blocked = close_done.wait(timeout=0.25)
    release_completion_wait.set()
    train_thread.join(timeout=THREAD_WATCHDOG_SECONDS)
    close_thread.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert closed_while_completion_was_blocked is False
    assert close_done.is_set()
    assert closing.is_closed is True
    if other_service:
        service.close()
    assert not train_thread.is_alive()
    assert not close_thread.is_alive()
    assert len(results) == 1
    assert all(closed is False for closed in callback_states)


def test_close_fences_train_queued_before_lifecycle_admission() -> None:
    """A Train already approaching admission cannot pass a queued close."""

    class _FifoLifecycleLock:
        def __init__(self) -> None:
            self._condition = Condition()
            self._next_ticket = 0
            self._serving = 0
            self._held = False
            self.close_queued = Event()
            self.train_queued = Event()

        def acquire(self, *, timeout: float) -> bool:
            with self._condition:
                ticket = self._next_ticket
                self._next_ticket += 1
                if current_thread().name == "application-service-close":
                    self.close_queued.set()
                if current_thread().name == "queued-synchronous-train":
                    self.train_queued.set()
                admitted = self._condition.wait_for(
                    lambda: ticket == self._serving and not self._held,
                    timeout=timeout,
                )
                assert admitted and ticket == self._serving and not self._held
                self._held = True
            return True

        def release(self) -> None:
            with self._condition:
                self._held = False
                self._serving += 1
                self._condition.notify_all()

    service = _configured_training_service()
    trainer = _ready_trainer(service)
    lifecycle_lock = _FifoLifecycleLock()
    service.study._training_startup_lock = cast(Any, lifecycle_lock)
    close_done = Event()
    train_results: list[CommandResult] = []
    queued_train = Thread(
        target=lambda: train_results.append(_train_synchronously(service)),
        name="queued-synchronous-train",
    )

    def close_service() -> None:
        service.close()
        close_done.set()

    closing = Thread(target=close_service, name="application-service-close")
    lifecycle_lock.acquire(timeout=THREAD_WATCHDOG_SECONDS)
    try:
        closing.start()
        assert lifecycle_lock.close_queued.wait(timeout=THREAD_WATCHDOG_SECONDS)
        assert service.shutdown_lifecycle.is_shutdown_fenced is True
        queued_train.start()
        assert lifecycle_lock.train_queued.wait(timeout=THREAD_WATCHDOG_SECONDS)
    finally:
        lifecycle_lock.release()

    assert close_done.wait(timeout=THREAD_WATCHDOG_SECONDS)
    queued_train.join(timeout=THREAD_WATCHDOG_SECONDS)
    closing.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert not queued_train.is_alive()
    assert not closing.is_alive()
    assert len(train_results) == 1
    assert train_results[0].failed is True
    assert train_results[0].diagnostics["application_service_closed"] is True
    assert trainer.job_thread is None
    assert not service.training_runtime.has_trainer()


@pytest.mark.parametrize(
    "interrupt", [None, "completion", "publication", "delivery_failed"]
)
def test_application_service_keeps_training_admitted_until_delivery(
    monkeypatch, interrupt
):
    service = _configured_training_service()
    _ready_trainer(service)
    stages = []
    complete = service._complete_deferred_training
    publish = service._publish_committed_view
    generations = []

    def checkpoint(stage):
        assert service.study._application_writer.locked()
        assert not service.study._training_startup_lock.locked()
        stages.append(stage)
        if stage == interrupt:
            raise InterruptedError(stage)

    def complete_and_check(result):
        checkpoint("completion")
        generations.append(result.diagnostics["training_handoff_generation"])
        return complete(result)

    def wait(*, timeout, training_handoff_generation):
        assert timeout == 300.0
        assert generations == [training_handoff_generation]
        checkpoint("handoff")
        return interrupt != "delivery_failed"

    def publish_and_check():
        if stages and stages[-1] == "handoff":
            checkpoint("publication")
        return publish()

    monkeypatch.setattr(service, "_complete_deferred_training", complete_and_check)
    monkeypatch.setattr(service, "wait_for_background_tasks", wait)
    monkeypatch.setattr(service, "_publish_committed_view", publish_and_check)
    if interrupt == "delivery_failed":
        result = _train_synchronously(service)
        assert result.failed and result.diagnostics["background_delivery_incomplete"]
    elif interrupt:
        with pytest.raises(InterruptedError, match=interrupt):
            _train_synchronously(service)
    else:
        assert _train_synchronously(service).ok
        assert stages == ["completion", "handoff", "publication"]
    assert not service.study._application_writer.locked()
    service.close()
    assert service.is_closed


@pytest.mark.parametrize(
    ("generation", "delivered"),
    [
        (61, True),
        (61, False),
        *((v, False) for v in (None, True, False, 0, -1, 1.5, "17")),
    ],
)
def test_synchronous_train_requires_exact_terminal_delivery(
    generation, delivered
) -> None:
    service = ApplicationService(Study())
    expected = CommandResult.success_result(
        command_name=CommandName.TRAIN.value,
        message="Training completed.",
        state=service.get_view_publication().state,
        changed_state=ChangedState(datasets_changed=True),
        diagnostics={
            "training_completed": True,
            "training_handoff_generation": generation,
        },
    )
    waits = []

    def wait(identity):
        waits.append(identity)
        return delivered

    result = verify_delivery(expected, wait)

    assert waits == ([61] if generation == 61 else [])
    if delivered:
        assert result is expected
        return
    assert result.failed and result.recoverable
    assert result.error_type is ErrorType.INTERNAL
    assert result.changed_state == expected.changed_state
    assert result.diagnostics == {
        **expected.diagnostics,
        "background_delivery_incomplete": True,
        **({"training_handoff_generation_invalid": True} if generation != 61 else {}),
    }


def test_interactive_train_retries_terminal_delivery_without_waiting(
    monkeypatch,
) -> None:
    service = _configured_training_service()
    plan = _RecoveryBlockingPlan()
    _use_trainer_for_plan_generation(service, Trainer([cast(TrainingPlanHolder, plan)]))
    retried = []
    retry_pending = service.training_publications.retry_training_terminal_delivery

    def retry():
        delivered = retry_pending()
        retried.append(delivered)
        return delivered

    def wait(*args, **kwargs):
        pytest.fail("interactive training must not block on background tasks")

    monkeypatch.setattr(service, "wait_for_background_tasks", wait)
    monkeypatch.setattr(
        service.training_publications, "retry_training_terminal_delivery", retry
    )

    try:
        result = service.execute(
            TrainCommand(
                confirmed=True, interactive=True, resource_preflight_confirmed=True
            )
        )
        assert result.ok
        assert plan.started.wait(THREAD_WATCHDOG_SECONDS)
        assert service.training.is_training()
        assert len(retried) == 1
    finally:
        plan.set_interrupt()
        service.close()


def test_published_state_query_does_not_retry_training_terminal_delivery() -> None:
    service = ApplicationService(Study())
    service.training_publications.retry_training_terminal_delivery = MagicMock(
        return_value=True
    )

    result = service.execute(QueryStateCommand(query="state"))

    assert result.ok is True
    service.training_publications.retry_training_terminal_delivery.assert_not_called()


@pytest.mark.parametrize("remaining_renderer", [True, False])
@pytest.mark.parametrize("collect", [True, False])
def test_closing_renderer_preserves_shared_terminal_handoff(
    remaining_renderer, collect
):
    service = _configured_training_service()
    desktop = ApplicationService(service.study)
    desktop.require_visible_view_publication_acknowledgement(object())
    owner = object()
    if remaining_renderer:
        service.require_visible_view_publication_acknowledgement(owner)
    stopped = Event()
    published = Event()
    service.training.subscribe("training_stopped", stopped.set)
    service.training.subscribe("training_terminal_published", lambda _: published.set())
    _ready_trainer(service)
    try:
        result = service.execute(
            TrainCommand(
                confirmed=True, interactive=True, resource_preflight_confirmed=True
            )
        )
        assert result.ok
        assert stopped.wait(THREAD_WATCHDOG_SECONDS)
        deliveries = service.training_publications
        assert not deliveries.wait_for_training_delivery(
            timeout=THREAD_WATCHDOG_SECONDS
        )
        assert deliveries.training_delivery_state().retry_exhausted
        assert not published.is_set()

        if collect:
            renderer = ref(desktop)
            desktop = None
            gc.collect()
            assert renderer() is None
        else:
            desktop.close()
            assert desktop.is_closed
        if remaining_renderer:
            assert not service.training.wait_until_restart_safe(timeout=0.2)
            assert not published.is_set()
            assert service.acknowledge_view_publication_delivery(
                service.get_view_publication().revision, owner=owner
            )

        assert published.wait(THREAD_WATCHDOG_SECONDS)
        assert service.training.wait_for_terminal_notification(
            result.diagnostics["training_handoff_generation"],
            timeout=THREAD_WATCHDOG_SECONDS,
        )
    finally:
        if desktop is not None:
            desktop.close()
        service.close()
