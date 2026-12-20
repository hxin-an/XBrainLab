import threading
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import numpy as np
import pytest

import XBrainLab.backend.training.trainer as trainer_module
from tests.unit.backend.training.plan_fixtures import prediction_record, tiny_cpu_plan
from XBrainLab.backend.training.manager import TrainingManager
from XBrainLab.backend.training.record import RecordKey
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingStateToken,
    read_training_terminal_outcome,
)
from XBrainLab.backend.training.state_tracker import TrainingStateTracker
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder


@pytest.fixture
def training_plan_holders(tmp_path):
    return [tiny_cpu_plan(tmp_path, name) for name in ("first", "second")]


def test_trainer_interrupt_propagates_and_clears_across_plans(
    training_plan_holders, monkeypatch
):
    trainer = Trainer(training_plan_holders)
    assert trainer.get_training_plan_holders() == training_plan_holders
    assert trainer.get_progress_text() == "Pending"
    initial = trainer.get_state_generation()

    progress_at_stop = []
    set_interrupt = TrainingPlanHolder.set_interrupt

    def observe_stop(holder):
        progress_at_stop.append(trainer.get_progress_text())
        set_interrupt(holder)

    monkeypatch.setattr(TrainingPlanHolder, "set_interrupt", observe_stop)
    trainer.set_interrupt()
    interrupted = trainer.get_state_generation()

    assert interrupted > initial
    assert progress_at_stop == ["Interrupting", "Interrupting"]
    assert trainer.interrupt
    assert trainer.get_progress_text() == "Interrupting"
    assert all(holder.interrupt for holder in training_plan_holders)

    trainer.clear_interrupt()

    assert trainer.get_state_generation() > interrupted
    assert trainer.interrupt is False
    assert trainer.get_progress_text() == "Pending"
    assert all(not holder.interrupt for holder in training_plan_holders)


def test_trainer_custom_progress_text(training_plan_holders):
    trainer = Trainer(training_plan_holders)
    trainer.progress_text = "Custom"
    assert trainer.get_progress_text() == "Custom"


def test_trainer_initial_outcome_is_not_started(training_plan_holders) -> None:
    trainer = Trainer(training_plan_holders)

    outcome = trainer.get_terminal_outcome()

    assert outcome.state is TrainingOutcomeState.NOT_STARTED
    assert outcome.run is None
    assert outcome.is_quiescent is True
    assert outcome.is_terminal is False


def test_typed_outcome_reader_fails_closed_for_invalid_backend() -> None:
    invalid = type(
        "InvalidOutcomeBackend",
        (),
        {"get_terminal_outcome": lambda self: 1},
    )()

    missing = read_training_terminal_outcome(None)
    malformed = read_training_terminal_outcome(invalid)

    assert missing.state is TrainingOutcomeState.UNKNOWN
    assert malformed.state is TrainingOutcomeState.UNKNOWN
    assert missing.detail
    assert malformed.detail


def _publish_predictions(record):
    evaluation = prediction_record(np.array([0, 1]), np.eye(2), split="test")
    record.set_evaluation_records({"test": evaluation}, primary_split="test")
    assert record.get_eval_record() is evaluation


def test_nested_record_mutation_exception_restores_stable_token(tmp_path):
    holder = tiny_cpu_plan(tmp_path, "tracked")
    [record] = holder.get_plans()
    trainer = Trainer([holder])

    with pytest.raises(KeyError):
        record.update_train({"not-a-metric": 1.0})

    assert trainer.get_state_snapshot_token().stable is True


def test_trainer_snapshot_identity_is_stable_and_unique() -> None:
    first = Trainer([])
    second = Trainer([])
    identity = first.get_state_snapshot_identity()

    first.add_training_plan_holders([])

    assert first.get_state_snapshot_identity() == identity
    assert second.get_state_snapshot_identity() != identity


def test_training_state_tracker_nested_exception_restores_stability():
    tracker = TrainingStateTracker()

    with pytest.raises(RuntimeError), tracker.mutation(), tracker.mutation():
        raise RuntimeError("nested mutation failed")

    token = tracker.token()
    assert token == TrainingStateToken(generation=2, stable=True)


def test_stable_training_read_does_not_wait_when_already_stable(monkeypatch):
    tracker = TrainingStateTracker()

    def unexpected_wait(*_args, **_kwargs):
        pytest.fail("Stable reads must not wait")

    monkeypatch.setattr(tracker.lock, "wait", unexpected_wait)
    with tracker.stable_read():
        assert tracker.token().stable is True


def test_same_thread_busy_snapshot_times_out_without_claiming_stability():
    tracker = TrainingStateTracker()
    with tracker.mutation():
        started = time.monotonic()
        with tracker.stable_read():
            assert tracker.token().stable is False
        assert time.monotonic() - started < 0.5
    assert tracker.token().stable is True


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_training_snapshot_wait_exception_releases_tracker_lock(monkeypatch, failure):
    tracker = TrainingStateTracker()

    def interrupted_wait(*_args, **_kwargs):
        raise failure("wait interrupted")

    monkeypatch.setattr(tracker.lock, "wait", interrupted_wait)
    with (
        tracker.mutation(),
        pytest.raises(failure, match="wait interrupted"),
        tracker.stable_read(),
    ):
        pytest.fail("Interrupted acquisition must not enter a snapshot")

    lock_available = []

    def check_lock():
        acquired = tracker.lock.acquire(timeout=0.2)
        lock_available.append(acquired)
        if acquired:
            tracker.lock.release()

    checker = threading.Thread(target=check_lock)
    checker.start()
    checker.join(timeout=1.0)
    assert not checker.is_alive()
    assert lock_available == [True]


def test_training_state_tracker_concurrent_overlap_stays_unstable():
    tracker = TrainingStateTracker()
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]

    def mutate(index: int) -> None:
        with tracker.mutation():
            entered[index].set()
            assert release[index].wait(timeout=2.0)

    threads = [threading.Thread(target=mutate, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    assert all(event.wait(timeout=2.0) for event in entered)
    assert tracker.token().stable is False

    release[0].set()
    threads[0].join(timeout=2.0)
    assert not threads[0].is_alive()
    assert tracker.token().stable is False

    release[1].set()
    threads[1].join(timeout=2.0)
    assert not threads[1].is_alive()
    token = tracker.token()
    assert token == TrainingStateToken(generation=2, stable=True)


@pytest.mark.parametrize(
    "prepend_count", [None, 0, 1], ids=["initial", "append", "append-many"]
)
def test_plans_track_metrics_epochs_and_predictions(prepend_count, tmp_path):
    holder = tiny_cpu_plan(tmp_path, "tracked")
    [record] = holder.get_plans()
    plans = [holder]
    if prepend_count:
        plans.insert(0, tiny_cpu_plan(tmp_path, "first"))

    if prepend_count is None:
        trainer = Trainer(plans)
    else:
        trainer = Trainer([])
        initial = trainer.get_state_generation()
        trainer.add_training_plan_holders(plans)
        assert initial < trainer.get_state_generation()
    assert trainer.get_training_plan_holders() == plans
    before_metric = trainer.get_state_generation()
    record.update_train({RecordKey.LOSS: 1.0})
    after_metric = trainer.get_state_generation()
    record.step()
    after_epoch = trainer.get_state_generation()
    _publish_predictions(record)
    after_evaluation = trainer.get_state_generation()

    assert before_metric < after_metric < after_epoch < after_evaluation
    assert trainer.get_state_snapshot_token().stable is True


def test_trainer_owns_plan_collection_and_cannot_be_bypassed_by_list_alias(tmp_path):
    original: list[TrainingPlanHolder] = []
    trainer = Trainer(original)
    holder = tiny_cpu_plan(tmp_path, "independent")

    original.append(holder)

    assert trainer.get_training_plan_holders() == []
    assert holder._state_tracker is None

    trainer.add_training_plan_holders([holder])

    assert trainer.get_training_plan_holders() == [holder]
    assert holder._state_tracker is not None


@pytest.mark.parametrize("interact", [True, False])
def test_trainer_run(training_plan_holders, interact, monkeypatch):
    trainer = Trainer(training_plan_holders)
    observed = []

    def train():
        trainer.run()
        with pytest.raises(RuntimeError):
            trainer.clean()
        observed.append((threading.current_thread(), trainer.is_running()))
        trainer.clean(force_update=True)

    monkeypatch.setattr(training_plan_holders[0], "train", train)
    trainer.run(interact=interact)
    assert trainer.wait_for_completion(timeout=2)
    worker = trainer.job_thread
    if interact:
        assert worker is not None and worker.daemon
    assert observed == [(worker if interact else threading.main_thread(), True)]
    assert not trainer.is_running()
    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED


def test_concurrent_run_callers_admit_exactly_one_background_worker(
    training_plan_holders,
):
    trainer = Trainer(training_plan_holders)
    native_thread = threading.Thread
    callers_ready = threading.Barrier(2)
    start_entered = threading.Event()
    allow_start = threading.Event()
    worker_entered = threading.Event()
    release_worker = threading.Event()
    worker_threads: list[threading.Thread] = []
    caller_errors: list[BaseException] = []

    def blocking_train() -> None:
        worker_entered.set()
        assert release_worker.wait(timeout=2.0)

    def create_worker(*args, **kwargs):
        class StartBlockedThread(native_thread):
            def start(self) -> None:
                start_entered.set()
                assert allow_start.wait(timeout=2.0)
                super().start()

        thread = StartBlockedThread(*args, **kwargs)
        worker_threads.append(thread)
        return thread

    def call_run() -> None:
        try:
            callers_ready.wait(timeout=2.0)
            trainer.run(interact=True)
        except BaseException as exc:
            caller_errors.append(exc)

    callers = [native_thread(target=call_run) for _ in range(2)]
    with (
        patch.object(training_plan_holders[0], "train", side_effect=blocking_train),
        patch.object(
            trainer_module.threading,
            "Thread",
            side_effect=create_worker,
        ),
    ):
        for caller in callers:
            caller.start()
        assert start_entered.wait(timeout=2.0)
        allow_start.set()
        for caller in callers:
            caller.join(timeout=2.0)

        try:
            assert all(not caller.is_alive() for caller in callers)
            assert caller_errors == []
            assert worker_entered.wait(timeout=2.0)
            assert len(worker_threads) == 1
            active = trainer.get_terminal_outcome()
            assert active.state is TrainingOutcomeState.RUNNING
            assert active.run is not None
            assert active.run.run_id == 1
        finally:
            release_worker.set()
            for thread in worker_threads:
                thread.join(timeout=2.0)

    assert all(not thread.is_alive() for thread in worker_threads)
    completed = trainer.get_terminal_outcome()
    assert completed.state is TrainingOutcomeState.COMPLETED
    assert completed.run == active.run


def test_stop_before_background_thread_start_cancels_without_starting_worker(
    training_plan_holders,
) -> None:
    trainer = Trainer(training_plan_holders)
    native_thread = threading.Thread
    clear_entered = threading.Event()
    release_clear = threading.Event()
    worker_threads: list[threading.Thread] = []
    caller_errors: list[BaseException] = []

    def block_clear_interrupt() -> None:
        clear_entered.set()
        assert release_clear.wait(timeout=2.0)

    def create_worker(*args, **kwargs):
        thread = native_thread(*args, **kwargs)
        worker_threads.append(thread)
        return thread

    def call_run() -> None:
        try:
            trainer.run(interact=True)
        except BaseException as exc:
            caller_errors.append(exc)

    caller = native_thread(target=call_run)
    with (
        patch.object(
            training_plan_holders[0],
            "clear_interrupt",
            side_effect=block_clear_interrupt,
        ),
        patch.object(
            trainer_module.threading,
            "Thread",
            side_effect=create_worker,
        ),
    ):
        caller.start()
        assert clear_entered.wait(timeout=2.0)
        assert trainer.is_running() is True

        assert trainer.stop(wait_timeout=0.1) is True
        release_clear.set()
        caller.join(timeout=2.0)

    assert not caller.is_alive()
    assert caller_errors == []
    assert len(worker_threads) == 1
    assert worker_threads[0].ident is None
    assert all(
        record.start_timestamp is None
        for holder in training_plan_holders
        for record in holder.get_plans()
    )
    assert trainer.is_running() is False
    outcome = trainer.get_terminal_outcome()
    assert outcome.state is TrainingOutcomeState.CANCELLED
    assert outcome.run is not None


def test_snapshot_token_is_not_mutated_by_observing_dead_worker() -> None:
    trainer = Trainer([])
    native_thread = threading.Thread
    target_returned = threading.Event()
    allow_thread_exit = threading.Event()
    worker_threads: list[threading.Thread] = []

    def create_delayed_exit_worker(*args, **kwargs):
        target = kwargs.pop("target")
        target_args = kwargs.pop("args", ())
        target_kwargs = kwargs.pop("kwargs", {})

        def delayed_exit_target() -> None:
            target(*target_args, **target_kwargs)
            target_returned.set()
            assert allow_thread_exit.wait(timeout=2.0)

        thread = native_thread(*args, target=delayed_exit_target, **kwargs)
        worker_threads.append(thread)
        return thread

    with patch.object(
        trainer_module.threading,
        "Thread",
        side_effect=create_delayed_exit_worker,
    ):
        trainer.run(interact=True)
        assert target_returned.wait(timeout=2.0)
        thread = trainer.job_thread
        assert thread is not None
        assert thread.is_alive()
        assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED
        manager = TrainingManager()
        manager.trainer = trainer
        assert manager.capture_pipeline_mutation_boundary().training_work_active
        alive_token = trainer.get_state_snapshot_token()
        assert alive_token.stable is True

        allow_thread_exit.set()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert not manager.capture_pipeline_mutation_boundary().training_work_active
        dead_token = trainer.get_state_snapshot_token()

    assert dead_token.stable is True
    assert dead_token == alive_token
    assert trainer.get_state_snapshot_token() == dead_token
    assert trainer.is_running() is False


def test_trainer_job(training_plan_holders):
    trainer = Trainer(training_plan_holders)
    progress = []

    def record_progress(optimizer, args, kwargs):
        progress.append(trainer.get_progress_text())

    with ExitStack() as hooks:
        for holder in training_plan_holders:
            optimizer = holder.get_plans()[0].optim
            hooks.enter_context(optimizer.register_step_post_hook(record_progress))
        trainer.job()
    assert all(holder.is_finished() for holder in training_plan_holders)
    assert progress == ["Now training: first", "Now training: second"]
    assert trainer.get_progress_text() == "Pending"
    outcome = trainer.get_terminal_outcome()
    assert outcome.state is TrainingOutcomeState.COMPLETED
    assert outcome.run is not None
    assert not trainer.is_running()


def test_trainer_job_publishes_uncaught_plan_exception_and_stops_queue(
    training_plan_holders,
):
    trainer = Trainer(training_plan_holders)
    failed_holder, queued_holder = training_plan_holders

    with patch.object(failed_holder, "train", side_effect=RuntimeError("boom")):
        trainer.job()

    assert queued_holder.get_plans()[0].start_timestamp is None
    assert trainer.get_progress_text() == "Error: boom"
    outcome = trainer.get_terminal_outcome()
    assert outcome.state is TrainingOutcomeState.FAILED
    assert outcome.detail == "boom"
    assert outcome.run is not None
    assert trainer.is_running() is False
    assert trainer.job_thread is None


def test_trainer_preserves_plan_failure_and_stops_remaining_queue(
    training_plan_holders,
):
    trainer = Trainer(training_plan_holders)
    failed_holder, queued_holder = training_plan_holders

    def fail_training(optimizer, args, kwargs):
        trainer.set_interrupt()
        raise RuntimeError("failed during optimizer step")

    with failed_holder.get_plans()[0].optim.register_step_pre_hook(fail_training):
        trainer.job()

    assert failed_holder.error == "failed during optimizer step"
    assert queued_holder.get_plans()[0].start_timestamp is None
    assert trainer.get_progress_text() == "Error: failed during optimizer step"
    assert trainer.get_current_index() == len(training_plan_holders)
    outcome = trainer.get_terminal_outcome()
    assert outcome.state is TrainingOutcomeState.FAILED
    assert outcome.detail == failed_holder.error


def test_trainer_does_not_infer_failure_from_display_status(training_plan_holders):
    trainer = Trainer(training_plan_holders)
    holder = training_plan_holders[0]
    holder.status = "Failed: display-only stale text"

    with patch.object(holder, "train"):
        trainer.run(interact=False)

    assert training_plan_holders[1].is_finished()
    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED


def test_new_run_preserves_terminal_error_on_prior_history_holder(
    training_plan_holders,
) -> None:
    failed_holder, next_holder = training_plan_holders
    failed_holder.error = "CUDA out of memory during training."
    trainer = Trainer([failed_holder])
    trainer.current_idx = 1
    trainer.add_training_plan_holders([next_holder])

    next_holder.set_interrupt()
    next_holder.error = "previous attempt"
    trainer.run()
    assert next_holder.is_finished()
    assert next_holder.interrupt is False
    assert next_holder.error is None
    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED
    assert failed_holder.error == "CUDA out of memory during training."


def test_trainer_interrupt(training_plan_holders):
    trainer = Trainer(training_plan_holders)
    trainer.set_interrupt()
    trainer.job()
    assert all(
        holder.get_plans()[0].start_timestamp is None
        for holder in training_plan_holders
    )
    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED


@pytest.mark.parametrize("cancel", [False, True])
def test_append_during_training_is_reserved_for_the_next_run(
    training_plan_holders, cancel
):
    admitted, later = training_plan_holders
    trainer = Trainer([admitted])

    def append_during_step(optimizer, args, kwargs):
        trainer.add_training_plan_holders([later])
        if cancel:
            trainer.stop()

    with admitted.get_plans()[0].optim.register_step_pre_hook(append_during_step):
        trainer.run()

    first = trainer.get_terminal_outcome()
    assert first.state is (
        TrainingOutcomeState.CANCELLED if cancel else TrainingOutcomeState.COMPLETED
    )
    assert trainer.get_current_index() == 1
    assert later.get_plans()[0].start_timestamp is None
    assert later.get_training_status() == "Pending"

    trainer.run()
    assert trainer.get_terminal_outcome().successful
    assert trainer.get_terminal_outcome().run != first.run
    assert later.is_finished()


@pytest.mark.parametrize("force_clean", [False, True], ids=["stop", "clean"])
def test_interruption_timeout_preserves_the_worker_until_it_exits(
    training_plan_holders, force_clean
):
    with _running_trainer(training_plan_holders) as trainer:
        thread = trainer.job_thread
        if force_clean:
            with pytest.raises(RuntimeError, match="did not stop"):
                trainer.clean(force_update=True, wait_timeout=0)
        else:
            assert trainer.stop(wait_timeout=0) is False
        requested = trainer.get_terminal_outcome()
        assert requested.state is TrainingOutcomeState.STOP_REQUESTED
        assert requested.run is not None
        assert trainer.is_running()
        assert thread is not None and trainer.job_thread is thread

    assert not trainer.is_running()
    cancelled = trainer.get_terminal_outcome()
    assert cancelled.state is TrainingOutcomeState.CANCELLED
    assert cancelled.run == requested.run


def test_each_training_run_has_a_distinct_typed_identity(
    training_plan_holders, tmp_path
):
    trainer = Trainer(training_plan_holders)
    trainer.run(interact=False)
    first = trainer.get_terminal_outcome()
    added = tiny_cpu_plan(tmp_path, "added")
    trainer.add_training_plan_holders([added])
    trainer.run(interact=False)
    second = trainer.get_terminal_outcome()

    assert first.state is TrainingOutcomeState.COMPLETED
    assert second.state is TrainingOutcomeState.COMPLETED
    assert first.run is not None
    assert second.run is not None
    assert first.run.trainer_id == second.run.trainer_id
    assert second.run.run_id == first.run.run_id + 1


@pytest.mark.parametrize("bound", [False, True], ids=["ordinary", "run-bound"])
def test_stop_after_terminal_completion_preserves_completed_truth(
    training_plan_holders, bound
):
    trainer = Trainer(training_plan_holders)
    trainer.run()
    completed = trainer.get_terminal_outcome()
    assert completed.state is TrainingOutcomeState.COMPLETED

    stopped = trainer.stop(expected_run=completed.run if bound else None)

    assert stopped is (None if bound else True)
    assert trainer.get_terminal_outcome() == completed
    assert trainer.get_progress_text() == "Pending"
    assert not trainer.interrupt
    assert all(holder.is_finished() for holder in training_plan_holders)


@contextmanager
def _running_trainer(training_plan_holders, *, release_on_stop=False):
    trainer = Trainer(training_plan_holders)
    holder = training_plan_holders[0]
    started = threading.Event()
    release = holder._interrupt if release_on_stop else threading.Event()

    def pause_batch(optimizer, args, kwargs):
        started.set()
        assert release.wait(timeout=5)

    with holder.get_plans()[0].optim.register_step_post_hook(pause_batch):
        trainer.run(interact=True)
        try:
            assert started.wait(timeout=2)
            yield trainer
        finally:
            trainer.stop()
            release.set()
            assert trainer.wait_for_completion(timeout=3)


def test_run_bound_stop_accepts_progress_but_rejects_a_second_stop(
    training_plan_holders,
):
    with _running_trainer(training_plan_holders) as trainer:
        reviewed = trainer.get_terminal_outcome()
        with trainer._state_tracker.mutation():
            training_plan_holders[0].train_record_list[0].epoch = 1
        assert trainer.stop(expected_run=reviewed.run) is False
        assert (
            trainer.get_terminal_outcome().state is TrainingOutcomeState.STOP_REQUESTED
        )
        assert trainer.stop(expected_run=reviewed.run) is None


@pytest.mark.parametrize("replacement", [False, True])
def test_run_bound_stop_cannot_interrupt_a_different_running_run(
    training_plan_holders, replacement
):
    with _running_trainer(training_plan_holders) as trainer:
        current = trainer.get_terminal_outcome()
        assert current.run is not None
        wrong_run = TrainingRunIdentity(
            trainer_id="replaced-trainer" if replacement else current.run.trainer_id,
            run_id=current.run.run_id if replacement else current.run.run_id + 1,
        )
        assert trainer.stop(expected_run=wrong_run) is None
        assert trainer.get_terminal_outcome() == current
        assert not trainer.interrupt
        assert not training_plan_holders[0].interrupt


@pytest.mark.parametrize("force_clean", [False, True], ids=["stop", "clean"])
def test_interruption_waits_for_the_active_batch_and_retires_worker(
    training_plan_holders, force_clean
):
    with _running_trainer(training_plan_holders, release_on_stop=True) as trainer:
        if force_clean:
            trainer.clean(force_update=True, wait_timeout=2)
        else:
            assert trainer.stop(wait_timeout=2)
        assert trainer.job_thread is None
        assert trainer.interrupt
        assert trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED
        assert training_plan_holders[0].get_plans()[0].epoch == 0


@pytest.mark.parametrize("force_clean", [False, True], ids=["stop", "clean"])
def test_late_join_does_not_retire_the_next_run(
    training_plan_holders, monkeypatch, force_clean
):
    first, second = training_plan_holders
    release = threading.Event()
    next_worker = None

    def pause_second_batch(optimizer, args, kwargs):
        assert release.wait(timeout=5)

    with (
        _running_trainer([first], release_on_stop=True) as trainer,
        second.get_plans()[0].optim.register_step_post_hook(pause_second_batch),
    ):
        original = trainer.job_thread
        assert original is not None
        first_run = trainer.get_terminal_outcome().run
        join = original.join

        def restart_before_join_returns(timeout):
            nonlocal next_worker
            join(timeout)
            assert not original.is_alive()
            assert (
                trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED
            )
            trainer.add_training_plan_holders([second])
            trainer.run(interact=True)
            next_worker = trainer.job_thread

        monkeypatch.setattr(original, "join", restart_before_join_returns)
        try:
            if force_clean:
                trainer.clean(force_update=True, wait_timeout=2)
            else:
                assert trainer.stop(wait_timeout=2, expected_run=first_run)
            assert next_worker is not None and next_worker.is_alive()
            assert trainer.job_thread is next_worker
            active = trainer.get_terminal_outcome()
            assert active.run != first_run
            assert active.state is TrainingOutcomeState.RUNNING
        finally:
            release.set()
            if next_worker is not None:
                next_worker.join(timeout=3)
        assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED


def test_trainer_clear_history_resets_collection_and_terminal_state(
    training_plan_holders,
):
    trainer = Trainer(training_plan_holders)
    initial_generation = trainer.get_state_generation()

    trainer.clear_history()

    assert trainer.get_training_plan_holders() == []
    assert trainer.get_current_index() == 0
    assert trainer.get_progress_text() == "Pending"
    outcome = trainer.get_terminal_outcome()
    assert outcome.state is TrainingOutcomeState.NOT_STARTED
    assert outcome.run is None
    assert trainer.get_state_generation() > initial_generation


def test_trainer_clear_history_rejects_running_worker_without_mutation(
    training_plan_holders,
):
    with _running_trainer(training_plan_holders) as trainer:
        initial_generation = trainer.get_state_generation()
        outcome = trainer.get_terminal_outcome()
        with pytest.raises(RuntimeError, match=r"Cannot clear history while training"):
            trainer.clear_history()
        assert trainer.get_training_plan_holders() == training_plan_holders
        assert trainer.get_current_index() == 0
        assert trainer.get_terminal_outcome() == outcome
        assert trainer.get_state_generation() == initial_generation


def test_trainer_clean_when_idle_preserves_quiescent_state(training_plan_holders):
    trainer = Trainer(training_plan_holders)
    initial_holders = trainer.get_training_plan_holders()
    initial_outcome = trainer.get_terminal_outcome()
    initial_generation = trainer.get_state_generation()

    trainer.clean(force_update=False)

    assert trainer.get_training_plan_holders() == initial_holders
    assert trainer.get_terminal_outcome() == initial_outcome
    assert trainer.get_state_generation() == initial_generation
    assert trainer.is_running() is False
    assert trainer.job_thread is None


def test_stop_after_thread_start_before_job_keeps_original_run(monkeypatch):
    trainer = Trainer([])
    entered, release = threading.Event(), threading.Event()
    native_thread = threading.Thread

    class PausedWorker(native_thread):
        def run(self):
            entered.set()
            assert release.wait(timeout=5)
            super().run()

    monkeypatch.setattr(trainer_module.threading, "Thread", PausedWorker)
    trainer.run(interact=True)
    try:
        assert entered.wait(timeout=2)
        admitted = trainer.get_terminal_outcome().run
        assert admitted is not None
        assert trainer.stop(expected_run=admitted) is False
    finally:
        release.set()
        assert trainer.wait_for_completion(timeout=2)
    cancelled = trainer.get_terminal_outcome()
    assert cancelled.state is TrainingOutcomeState.CANCELLED
    assert cancelled.run == admitted
