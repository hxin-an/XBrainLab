"""Tests for TrainingManager extracted from Study."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from threading import Event, Thread
from unittest.mock import patch

import pytest

from tests.unit.backend.application.application_test_support import (
    _RecoveryBlockingPlan,
    _SlowCancellationPlan,
)
from tests.unit.backend.training.option_inputs import cpu_option_args
from tests.unit.backend.training.plan_fixtures import (
    FakeModel,
    TinyClassifier,
    tiny_binary_split,
    tiny_cpu_plan,
)
from XBrainLab.backend.exceptions import (
    StaleSaliencyUpdateError,
    StaleTrainingPipelineMutationError,
)
from XBrainLab.backend.training.manager import (
    TrainingManager,
)
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyStatus,
    TrainingOutcomeState,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.trainer import TRAINER_CLEAN_JOIN_TIMEOUT_SEC, Trainer


@contextmanager
def _paused_action(action, started: Event, release: Event):
    """Always drain a paused manager operation and report its worker failure."""
    errors: list[BaseException] = []

    def run():
        try:
            action()
        except BaseException as exc:
            errors.append(exc)

    worker = Thread(target=run, daemon=True)
    worker.start()
    try:
        assert started.wait(timeout=1.0)
        yield
    finally:
        release.set()
        worker.join(timeout=1.0)
        assert not worker.is_alive()
    if errors:
        raise errors[0]


class _ObservedTrainer(Trainer):
    """Record cleanup requests without simulating the trainer state machine."""

    def __init__(self):
        super().__init__([])
        self.clean_calls: list[bool] = []

    def clean(self, force_update=False, wait_timeout=TRAINER_CLEAN_JOIN_TIMEOUT_SEC):
        self.clean_calls.append(force_update)
        super().clean(force_update, wait_timeout)


def _valid_training_option() -> TrainingOption:
    args = cpu_option_args("test", bs=32)
    args.update(epoch=10, evaluation_option=TrainingEvaluation.VAL_ACC)
    return TrainingOption(**args)


class TestTrainingManagerInit:
    def test_defaults(self):
        tm = TrainingManager()
        assert tm.model_holder is None
        assert tm.training_option is None
        assert tm.trainer is None
        assert tm.saliency_params is None


class TestTrainingPipelineMutationBoundary:
    @pytest.mark.parametrize(
        "completed", [True, False], ids=["completed", "not-started"]
    )
    def test_compare_and_retire_preserves_one_stable_boundary(self, completed):
        manager = TrainingManager()
        manager.trainer = trainer = _ObservedTrainer()
        if completed:
            trainer.run()
        boundary = manager.capture_pipeline_mutation_boundary()

        assert manager.retire_trainer_if_current(boundary) is True
        assert manager.trainer is None
        assert trainer.clean_calls == [False]
        assert manager.get_post_training_saliency_status() == (
            PostTrainingSaliencyStatus.idle(generation=1)
        )

    @pytest.mark.parametrize(
        "changed_field",
        ["saliency", "trainer", "generation", "terminal_run", "unknown"],
    )
    def test_compare_and_retire_rejects_changed_trainer_state(
        self, monkeypatch, changed_field
    ):
        manager = TrainingManager()
        manager.trainer = trainer = _ObservedTrainer()
        trainer.run()
        if changed_field == "unknown":
            # Even a matching snapshot is unsafe if the outcome cannot be read.
            unknown = TrainingTerminalOutcome(state=TrainingOutcomeState.UNKNOWN)
            monkeypatch.setattr(trainer, "get_terminal_outcome", lambda: unknown)
        boundary = manager.capture_pipeline_mutation_boundary()
        current = trainer
        if changed_field == "saliency":
            manager._post_training_saliency_status = PostTrainingSaliencyStatus.idle(
                generation=9
            )
        elif changed_field == "trainer":
            current = _ObservedTrainer()
            current.run()
            manager.trainer = current
        elif changed_field == "generation":
            trainer.add_training_plan_holders([])
        elif changed_field == "terminal_run":
            # A real restart also advances the token. Isolate the run check.
            outcome = trainer.get_terminal_outcome()
            assert outcome.run is not None
            newer = replace(
                outcome, run=replace(outcome.run, run_id=outcome.run.run_id + 1)
            )
            monkeypatch.setattr(trainer, "get_terminal_outcome", lambda: newer)

        with pytest.raises(StaleTrainingPipelineMutationError):
            manager.retire_trainer_if_current(boundary)

        assert manager.trainer is current
        assert trainer.clean_calls == current.clean_calls == []

    def test_pipeline_replacement_fences_plan_generation_after_data_publication(
        self,
    ) -> None:
        publication_complete = Event()
        cleanup_started = Event()
        release_cleanup = Event()

        manager = TrainingManager()
        manager.trainer = trainer = Trainer([])
        boundary = manager.capture_pipeline_mutation_boundary()
        clean = trainer.clean

        def block_cleanup(*, force_update):
            cleanup_started.set()
            assert release_cleanup.wait(timeout=2.0)
            clean(force_update=force_update)

        def commit():
            manager.commit_pipeline_replacement(
                boundary, publish=publication_complete.set
            )

        with (
            patch.object(trainer, "clean", block_cleanup),
            _paused_action(commit, publication_complete, release_cleanup),
        ):
            assert cleanup_started.wait(timeout=1.0)
            with pytest.raises(
                RuntimeError, match="Another training lifecycle operation"
            ):
                manager.generate_plan([object()])

        assert manager.trainer is None

    def test_pipeline_publication_failure_releases_lease_and_preserves_trainer(
        self,
    ) -> None:
        manager = TrainingManager()
        manager.trainer = trainer = _ObservedTrainer()
        boundary = manager.capture_pipeline_mutation_boundary()

        def fail_publication() -> None:
            raise RuntimeError("dataset publication failed")

        with pytest.raises(RuntimeError, match="dataset publication failed"):
            manager.commit_pipeline_replacement(
                boundary,
                publish=fail_publication,
            )

        assert manager.trainer is trainer
        assert trainer.clean_calls == []
        assert manager._training_operation_owner is None

    def test_startup_rollback_restores_quiescent_trainer_and_saliency_truth(
        self, tmp_path
    ) -> None:
        manager = TrainingManager()
        first_holder = tiny_cpu_plan(tmp_path, "first")
        second_holder = tiny_cpu_plan(tmp_path, "second")
        (first_record,) = first_holder.get_plans()
        (second_record,) = second_holder.get_plans()
        trainer = Trainer([first_holder, second_holder])
        trainer.run(interact=False)
        assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED
        manager.trainer = trainer
        manager._saliency_request_sequence = 4
        manager._saliency_cancellation_epoch = 7
        manager._post_training_saliency_status = PostTrainingSaliencyStatus.idle(
            generation=4,
        )

        before = trainer.capture_startup_snapshot()
        snapshot = manager.capture_startup_rollback_snapshot()
        assert snapshot.trainer_startup_snapshot == before
        manager.clean_trainer(force_update=True)
        trainer.clear_history()

        manager.restore_startup_rollback_snapshot(snapshot)

        assert manager.trainer is trainer
        restored_holders = trainer.get_training_plan_holders()
        assert restored_holders == [first_holder, second_holder]
        assert restored_holders[0].train_record_list == [first_record]
        assert restored_holders[1].train_record_list == [second_record]
        assert trainer.capture_startup_snapshot() == before
        assert manager.get_post_training_saliency_status() == (
            PostTrainingSaliencyStatus.idle(generation=4)
        )
        assert manager._saliency_request_sequence == 4
        assert manager._saliency_cancellation_epoch == 7
        assert manager.has_active_saliency_work() is False
        assert manager._training_operation_owner is None


class TestTrainingCompletionIdentity:
    def test_wait_rejects_a_different_trainer_before_blocking(self) -> None:
        manager = TrainingManager()
        manager.trainer = trainer = Trainer([])
        trainer.run()
        with patch.object(
            trainer, "wait_for_completion", wraps=trainer.wait_for_completion
        ) as wait:
            assert (
                manager.wait_for_training_completion(
                    timeout=0.1, expected_trainer_identity="trainer-b"
                )
                is False
            )
        wait.assert_not_called()

    def test_wait_rejects_a_trainer_replaced_during_completion(self) -> None:
        wait_started, release_wait = Event(), Event()
        manager = TrainingManager()
        manager.trainer = original = Trainer([])
        original.run()
        replacement = Trainer([])
        replacement.run()
        results: list[bool] = []

        def block_wait(*, timeout, expected_run):
            assert timeout == 1.0 and expected_run is None
            wait_started.set()
            assert release_wait.wait(timeout=1.0)
            return True

        def wait():
            results.append(
                manager.wait_for_training_completion(
                    timeout=1.0,
                    expected_trainer_identity=original.get_state_snapshot_identity(),
                )
            )

        with (
            patch.object(
                original, "wait_for_completion", side_effect=block_wait
            ) as waited,
            _paused_action(wait, wait_started, release_wait),
            manager._training_pipeline_lock,
        ):
            manager.trainer = replacement

        assert results == [False]
        waited.assert_called_once_with(timeout=1.0, expected_run=None)


class TestSetTrainingOption:
    @pytest.mark.parametrize(
        ("field", "invalid_value"),
        [
            ("lr", float("nan")),
            ("epoch", 1.5),
            ("bs", 31.5),
            ("checkpoint_epoch", 2.5),
            ("repeat_num", 1.5),
            ("optim", None),
            ("output_dir", 123),
            ("evaluation_option", "mystery"),
        ],
    )
    def test_revalidates_mutated_option_before_replacing_existing_state(
        self,
        field,
        invalid_value,
    ):
        tm = TrainingManager()
        existing = _valid_training_option()
        candidate = _valid_training_option()
        tm.apply_configuration(training_option=existing)
        setattr(candidate, field, invalid_value)

        with pytest.raises(ValueError):
            tm.apply_configuration(training_option=candidate)

        published = tm.training_option
        assert published is not None
        assert published.epoch == existing.epoch

    @pytest.mark.parametrize("mutate", ["caller", "published"])
    def test_option_is_isolated_from_mutation(self, mutate, monkeypatch):
        manager = TrainingManager()
        option = _valid_training_option()
        manager.apply_configuration(training_option=option)
        published = manager.training_option
        assert published is not None and published is not option
        target = option if mutate == "caller" else published
        monkeypatch.setattr(target, "epoch", 1.5)
        saved = manager.training_option
        assert saved is not None and saved.epoch == 10


class TestSetModelHolder:
    def test_published_holder_is_isolated_from_caller_mutation(self):
        tm = TrainingManager()
        params = {"dropout": 0.25}
        holder = ModelHolder(FakeModel, params)

        tm.apply_configuration(model_holder=holder)
        params["dropout"] = 0.9

        published = tm.model_holder
        assert published is not holder
        assert published is not None
        assert published.model_params_map == {"dropout": 0.25}

    def test_returned_holder_cannot_mutate_manager_state(self):
        tm = TrainingManager()
        tm.apply_configuration(
            model_holder=ModelHolder(FakeModel, {"nested": {"depth": 2}})
        )

        published = tm.model_holder
        assert published is not None
        published.target_model = TinyClassifier
        returned_params = published.model_params_map
        returned_params["nested"]["depth"] = 9

        reread = tm.model_holder
        assert reread is not None
        assert reread.target_model is FakeModel
        assert reread.model_params_map == {"nested": {"depth": 2}}


class TestApplyConfiguration:
    @pytest.mark.parametrize(
        "invalid",
        [{"training_option": "not_an_option"}, {"model_holder": "not_a_holder"}],
        ids=["option", "model"],
    )
    def test_rejects_invalid_type(self, invalid):
        with pytest.raises(TypeError):
            TrainingManager().apply_configuration(**invalid)

    def test_applies_model_and_option_together(self):
        tm = TrainingManager()
        holder = ModelHolder(FakeModel, {})
        option = _valid_training_option()

        tm.apply_configuration(
            model_holder=holder,
            training_option=option,
        )

        published_holder = tm.model_holder
        assert published_holder is not holder
        assert published_holder is not None
        assert published_holder.target_model is holder.target_model
        published = tm.training_option
        assert published is not None
        assert published is not option
        assert published.epoch == option.epoch

    @pytest.mark.parametrize(
        "invalid, error",
        [("not-an-option", TypeError), (None, ValueError)],
        ids=["wrong-type", "nan-learning-rate"],
    )
    def test_validation_failure_leaves_existing_configuration_unchanged(
        self, invalid, error
    ):
        manager = TrainingManager()
        manager.apply_configuration(
            model_holder=ModelHolder(TinyClassifier, {}),
            training_option=_valid_training_option(),
        )
        if invalid is None:
            invalid = _valid_training_option()
            invalid.lr = float("nan")

        with pytest.raises(error):
            manager.apply_configuration(
                model_holder=ModelHolder(FakeModel, {}), training_option=invalid
            )

        holder, option = manager.model_holder, manager.training_option
        assert holder is not None and holder.target_model is TinyClassifier
        assert option is not None and option.epoch == 10 and option.lr == 0.001


class TestGeneratePlan:
    @pytest.fixture
    def configured(self, tmp_path):
        manager = TrainingManager()
        manager.apply_configuration(
            training_option=TrainingOption(**cpu_option_args(str(tmp_path), bs=2)),
            model_holder=ModelHolder(TinyClassifier, {}),
        )
        return manager

    @pytest.mark.parametrize("replace_existing", [False, True])
    def test_no_datasets_raises_before_cleanup(self, configured, replace_existing):
        previous = _ObservedTrainer() if replace_existing else None
        configured.trainer = previous
        with pytest.raises(ValueError, match="No valid dataset"):
            configured.generate_plan(datasets=[], force_update=replace_existing)
        assert configured.trainer is previous
        if previous is not None:
            assert previous.clean_calls == []

    @pytest.mark.parametrize("missing", ["training option", "model holder"])
    def test_missing_configuration(self, missing):
        manager = TrainingManager()
        if missing == "training option":
            manager.apply_configuration(model_holder=ModelHolder(TinyClassifier, {}))
        else:
            manager.apply_configuration(training_option=_valid_training_option())
        with pytest.raises(ValueError, match=missing):
            manager.generate_plan(datasets=[tiny_binary_split("incomplete")])

    def test_plan_construction_publishes_operation_without_holding_lock(
        self, configured
    ):
        construction_started, release_construction = Event(), Event()
        configured.trainer = trainer = Trainer([])
        dataset = tiny_binary_split("append")
        build = ModelHolder.get_model

        def construct_model(holder, args):
            construction_started.set()
            assert release_construction.wait(timeout=2.0)
            return build(holder, args)

        def generate():
            configured.generate_plan(datasets=[dataset], append=True)

        with (
            patch.object(ModelHolder, "get_model", construct_model),
            patch.object(
                trainer,
                "add_training_plan_holders",
                wraps=trainer.add_training_plan_holders,
            ) as append,
            _paused_action(generate, construction_started, release_construction),
        ):
            assert configured._training_pipeline_lock.acquire(timeout=0.25)
            configured._training_pipeline_lock.release()
            assert configured.capture_pipeline_mutation_boundary().training_work_active

        (plan,) = trainer.get_training_plan_holders()
        assert plan.dataset is dataset
        append.assert_called_once_with([plan])
        assert not configured.capture_pipeline_mutation_boundary().training_work_active

    def test_plan_construction_failure_releases_operation_lease(self, configured):
        configured.trainer = existing = _ObservedTrainer()
        with (
            patch.object(
                ModelHolder,
                "get_model",
                side_effect=RuntimeError("plan construction failed"),
            ),
            pytest.raises(RuntimeError, match="plan construction failed"),
        ):
            configured.generate_plan(
                datasets=[tiny_binary_split("failure")], force_update=True
            )
        assert configured.trainer is existing
        assert existing.clean_calls == []
        assert configured._training_operation_owner is None

    def test_append_publication_failure_releases_operation_lease(self, configured):
        configured.trainer = trainer = Trainer([])
        dataset = tiny_binary_split("failed-append")
        with (
            patch.object(
                trainer,
                "add_training_plan_holders",
                side_effect=RuntimeError("append failed"),
            ) as append,
            pytest.raises(RuntimeError, match="append failed"),
        ):
            configured.generate_plan(datasets=[dataset], append=True)
        append.assert_called_once()
        (plan,) = append.call_args.args[0]
        assert plan.dataset is dataset
        assert trainer.get_training_plan_holders() == []
        assert configured.trainer is trainer
        assert configured._training_operation_owner is None


class TestTrain:
    def test_no_trainer_raises(self):
        tm = TrainingManager()
        with pytest.raises(ValueError, match="No valid trainer"):
            tm.train()

    def test_synchronous_training_does_not_block_stop_admission(self) -> None:
        plan = _SlowCancellationPlan()
        manager = TrainingManager()
        manager.trainer = trainer = Trainer([plan])
        results: list[bool] = []

        def stop() -> None:
            results.append(manager.stop_training(wait_timeout=2))

        training = Thread(target=manager.train, daemon=True)
        stopping = Thread(target=stop, daemon=True)
        training.start()
        try:
            assert plan.started.wait(timeout=2)
            stopping.start()
            assert plan.interrupt_requested.wait(timeout=2)
            assert training.is_alive()
        finally:
            plan.release.set()
            training.join(timeout=2)
            if stopping.ident is not None:
                stopping.join(timeout=2)

        assert not training.is_alive() and not stopping.is_alive()
        assert results == [True]
        assert trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED

    def test_stop_during_training_admission_is_honored_after_saliency_cleanup(
        self,
        monkeypatch,
    ) -> None:
        cancellation_started = Event()
        release_cancellation = Event()
        run_started = Event()
        stop_after_run = Event()

        manager = TrainingManager()
        manager.trainer = trainer = Trainer([])
        run_trainer, stop_trainer = trainer.run, trainer.stop

        def observe_run(*, interact):
            assert interact is True
            run_started.set()
            run_trainer(interact=interact)

        def observe_stop(*, wait_timeout):
            assert wait_timeout == 0.0
            if run_started.is_set():
                stop_after_run.set()
            return stop_trainer(wait_timeout=wait_timeout)

        monkeypatch.setattr(trainer, "run", observe_run)
        monkeypatch.setattr(trainer, "stop", observe_stop)

        def block_saliency_cleanup(*, wait: bool) -> None:
            assert wait is True
            cancellation_started.set()
            assert release_cancellation.wait(timeout=2.0)

        monkeypatch.setattr(
            manager, "_cancel_post_training_saliency", block_saliency_cleanup
        )
        with _paused_action(
            lambda: manager.train(interact=True),
            cancellation_started,
            release_cancellation,
        ):
            lease = manager._training_operation_owner
            assert lease is not None and lease.admission is not None
            complete = lease.admission.complete
            wait_for_completion = complete.wait

            def release_on_stop(*, timeout):
                # Hold cleanup until the stop request has reached this admission.
                assert not run_started.is_set()
                release_cancellation.set()
                return wait_for_completion(timeout)

            monkeypatch.setattr(complete, "wait", release_on_stop)
            assert manager.stop_training(wait_timeout=1.0) is True

        assert run_started.is_set()
        assert stop_after_run.is_set()


class TestStopTraining:
    def test_no_trainer_raises(self):
        tm = TrainingManager()
        with pytest.raises(ValueError, match="No valid trainer"):
            tm.stop_training()

    def test_sets_interrupt(self):
        tm = TrainingManager()
        tm.trainer = trainer = Trainer([])
        with patch.object(trainer, "stop", wraps=trainer.stop) as stop:
            assert tm.stop_training(wait_timeout=0.25) is True
        stop.assert_called_once_with(wait_timeout=0.25)


class TestSaliencyParams:
    def test_get_none_default(self):
        tm = TrainingManager()
        assert tm.get_saliency_params() is None

    def test_set_and_get(self):
        tm = TrainingManager()
        params = {"SmoothGrad": {"n_samples": 50}}
        tm.set_saliency_params(params)
        assert tm.get_saliency_params() == params

    def test_propagates_to_existing_plans(self, tmp_path):
        tm = TrainingManager()
        plan_holder = tiny_cpu_plan(tmp_path, "parameters")
        tm.trainer = Trainer([plan_holder])
        params = {"SmoothGrad": {"n_samples": 50}}

        tm.set_saliency_params(params)

        assert plan_holder.saliency_params == params

    @pytest.mark.parametrize("replace_trainer", [False, True])
    def test_manual_saliency_rechecks_trainer_after_unlocked_compute(
        self, monkeypatch, replace_trainer, tmp_path
    ):
        compute_started = Event()
        release_compute = Event()
        manager = TrainingManager()
        holder = tiny_cpu_plan(tmp_path, "manual")
        original = Trainer([holder])
        manager.trainer = original
        params = {"SmoothGrad": {"n_samples": 5}}
        prepare = holder.prepare_saliency_update

        def pause(params):
            prepared = prepare(params)
            compute_started.set()
            assert release_compute.wait(timeout=2.0)
            return prepared

        monkeypatch.setattr(holder, "prepare_saliency_update", pause)

        expected = (
            pytest.raises(StaleSaliencyUpdateError)
            if replace_trainer
            else nullcontext()
        )
        with (
            expected,
            _paused_action(
                lambda: manager.set_saliency_params(params),
                compute_started,
                release_compute,
            ),
        ):
            assert manager._training_pipeline_lock.acquire(timeout=0.25)
            try:
                if replace_trainer:
                    manager.trainer = Trainer([])
            finally:
                manager._training_pipeline_lock.release()

        assert manager._training_operation_owner is None
        if replace_trainer:
            assert manager.trainer is not original
            assert manager.saliency_params is None
            assert holder.saliency_params == {}
        else:
            assert holder.saliency_params == manager.saliency_params == params

    def test_manual_saliency_releases_lease_when_plan_snapshot_fails(self) -> None:
        manager = TrainingManager()
        manager.trainer = trainer = Trainer([])
        with (
            patch.object(
                trainer,
                "get_training_plan_holders",
                side_effect=RuntimeError("plan snapshot failed"),
            ),
            pytest.raises(RuntimeError, match="plan snapshot failed"),
        ):
            manager.set_saliency_params({"SmoothGrad": {"n_samples": 5}})

        assert manager._training_operation_owner is None


class TestCleanTrainer:
    @pytest.mark.parametrize("active", [False, True])
    def test_force_update_interrupts_only_active_trainer(self, active):
        manager = TrainingManager()
        manager.trainer = trainer = _ObservedTrainer()
        if active:
            plan = _RecoveryBlockingPlan()
            trainer.add_training_plan_holders([plan])
            trainer.run(interact=True)
            try:
                assert plan.started.wait(timeout=2)
                manager.clean_trainer(force_update=True)
            finally:
                plan.release.set()
                assert trainer.wait_for_completion(timeout=2)
        else:
            manager.clean_trainer(force_update=True)
        assert trainer.clean_calls == [active]
        assert manager.trainer is None

    @pytest.mark.parametrize(
        "stage, message",
        [
            ("clean", "Training did not stop"),
            ("saliency", "saliency cancellation failed"),
        ],
    )
    def test_cleanup_failure_preserves_trainer_and_releases_lease(self, stage, message):
        manager = TrainingManager()
        manager.trainer = trainer = _ObservedTrainer()
        owner, method = (
            (trainer, "clean")
            if stage == "clean"
            else (manager, "_cancel_post_training_saliency")
        )
        with (
            patch.object(owner, method, side_effect=RuntimeError(message)),
            pytest.raises(RuntimeError, match=message),
        ):
            manager.clean_trainer(force_update=True)
        assert manager.trainer is trainer
        assert manager._training_operation_owner is None
        if stage == "saliency":
            assert trainer.clean_calls == []

    def test_cleanup_wait_does_not_hold_pipeline_lock(self) -> None:
        started, release = Event(), Event()
        manager = TrainingManager()
        manager.trainer = trainer = Trainer([])
        publication_attempted = Event()

        def block_cleanup(*, force_update):
            assert force_update is False
            started.set()
            assert release.wait(timeout=2.0)

        with (
            patch.object(trainer, "clean", block_cleanup),
            _paused_action(manager.clean_trainer, started, release),
        ):
            assert manager._training_pipeline_lock.acquire(timeout=0.25)
            manager._training_pipeline_lock.release()
            boundary = manager.capture_pipeline_mutation_boundary()
            assert boundary.training_work_active is True
            with pytest.raises(StaleTrainingPipelineMutationError):
                manager.commit_pipeline_replacement(
                    boundary, publish=publication_attempted.set
                )

        assert not publication_attempted.is_set()
        assert manager.trainer is None
        assert manager._training_operation_owner is None

    def test_force_update_false_with_trainer_raises(self):
        tm = TrainingManager()
        trainer = Trainer([])
        tm.trainer = trainer
        with (
            patch.object(tm, "_cancel_post_training_saliency") as cancel,
            pytest.raises(ValueError, match="already been done"),
        ):
            tm.clean_trainer(force_update=False)

        assert tm.trainer is trainer
        cancel.assert_not_called()

    def test_force_update_false_no_trainer_ok(self):
        tm = TrainingManager()
        tm.clean_trainer(force_update=False)
        assert tm.trainer is None


def test_run_bound_stop_releases_manager_lock_before_waiting(monkeypatch):
    manager = TrainingManager()
    assert not manager.has_trainer() and not manager.is_training()

    class LockingPlan(_SlowCancellationPlan):
        def train(self):
            super().train()
            with manager._training_pipeline_lock:
                pass

    plan = LockingPlan()
    trainer = Trainer([plan])
    manager.trainer = trainer
    assert manager.has_trainer() and not manager.is_training()
    started, finish = plan.started, plan.release
    original_stop = trainer.stop

    def stop(**kwargs):
        result = original_stop(**kwargs)
        finish.set()
        return result

    manager.train(interact=True)
    try:
        assert started.wait(timeout=2)
        assert manager.is_training()
        reviewed = trainer.get_terminal_outcome().run
        monkeypatch.setattr(trainer, "stop", stop)
        assert (
            manager.stop_training_if_present(wait_timeout=2, expected_run=reviewed)
            is True
        )
        assert trainer.get_terminal_outcome().state is TrainingOutcomeState.CANCELLED
        assert manager.has_trainer() and not manager.is_training()
    finally:
        finish.set()
        assert trainer.wait_for_completion(timeout=3)


@pytest.mark.parametrize("replace_trainer", [False, True])
def test_run_bound_stop_rejects_restart_or_replacement(replace_trainer):
    manager = TrainingManager()
    old = Trainer([])
    old.run(interact=False)
    reviewed = old.get_terminal_outcome().run
    current = Trainer([]) if replace_trainer else old
    manager.trainer = current
    plan = _SlowCancellationPlan()
    current.add_training_plan_holders([plan])
    started, finish = plan.started, plan.release
    current.run(interact=True)
    try:
        assert started.wait(timeout=2)
        before = current.get_terminal_outcome()
        assert not manager.wait_for_training_completion(
            expected_run=reviewed, timeout=0
        )
        assert manager.stop_training_if_present(expected_run=reviewed) is None
        assert current.get_terminal_outcome() == before
        assert not current.interrupt
    finally:
        current.stop()
        finish.set()
        assert current.wait_for_completion(timeout=3)
