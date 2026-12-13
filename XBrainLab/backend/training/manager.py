"""Training lifecycle management for model config, plan generation, and execution."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from threading import Event, RLock, Thread, current_thread
from time import monotonic
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from ..exceptions import (
    SaliencyCancellationTimeoutError,
    SaliencyRecomputationResourceError,
    StaleSaliencyUpdateError,
    StaleTrainingPipelineMutationError,
)
from ..utils.check import validate_type
from ..utils.cuda_errors import is_cuda_oom_error, release_cuda_cache
from ..utils.logger import logger
from ..utils.observer import Observable
from .lifecycle import SaliencyDelivery
from .lifecycle import (
    SaliencyTerminalDeliveryState as PostTrainingSaliencyTerminalDeliveryState,
)
from .state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyScheduleDisposition,
    PostTrainingSaliencyScheduleOutcome,
    PostTrainingSaliencyStatus,
    TrainingOutcomeState,
    TrainingPipelineMutationBoundary,
    TrainingReadBoundary,
    TrainingRunIdentity,
    TrainingStateToken,
    TrainingTerminalOutcome,
    read_training_terminal_outcome,
)
from .state import (
    PostTrainingSaliencyScheduleReason as _Reason,
)

if TYPE_CHECKING:
    from .model_holder import ModelHolder
    from .option import TrainingOption
    from .record.train import TrainRecord
    from .saliency_update import SaliencyUpdatePlan
    from .trainer import Trainer
    from .training_plan import TrainingPlanHolder


_POST_TRAINING_SALIENCY_CANCEL_WAIT_SECONDS = 2.0
_POST_TRAINING_SALIENCY_CANCELLED_MESSAGE = "Saliency computation was cancelled."
_POST_TRAINING_SALIENCY_FAILED_MESSAGE = (
    "Saliency computation failed. See the application log for details."
)
_POST_TRAINING_SALIENCY_OOM_MESSAGE = (
    "Saliency could not finish because GPU memory was exhausted."
)
_POST_TRAINING_SALIENCY_TERMINAL_EVENT = "post_training_saliency_terminal"
_POST_TRAINING_SALIENCY_SCHEDULE_MESSAGES = {
    _Reason.TRAINER_UNAVAILABLE: (
        "Saliency was not scheduled because its trainer is no longer available."
    ),
    _Reason.TRAINING_NOT_COMPLETED: (
        "Saliency was not scheduled because training did not complete successfully."
    ),
    _Reason.TRAINING_RUN_CHANGED: (
        "Saliency was cancelled because the completed training run changed."
    ),
    _Reason.TRAINING_STATE_UNAVAILABLE: (
        "Saliency could not verify the completed training state."
    ),
    _Reason.TRAINING_STATE_UNSTABLE: (
        "Saliency was cancelled because training state is still changing."
    ),
    _Reason.FINISHED_RUN_COUNT_CHANGED: (
        "Saliency was cancelled because the finished run set changed."
    ),
    _Reason.NO_FINISHED_RECORDS: (
        "Saliency found no finished evaluation records to compute."
    ),
    _Reason.PLAN_PREPARATION_FAILED: (
        "Saliency could not prepare a safe computation plan."
    ),
    _Reason.TRAINING_GENERATION_CHANGED: (
        "Saliency was cancelled because the training generation changed."
    ),
    _Reason.REQUEST_SUPERSEDED: (
        "Saliency was cancelled because a newer request owns the lifecycle."
    ),
    _Reason.PREVIOUS_JOB_NOT_CANCELLED: (
        "Saliency could not start while the previous saliency job is still stopping."
    ),
    _Reason.TRAINER_REPLACED: (
        "Saliency was cancelled because its trainer was replaced."
    ),
    _Reason.THREAD_START_FAILED: ("Saliency could not start its background worker."),
}


@dataclass(frozen=True, slots=True)
class PostTrainingSaliencyTarget:
    """Verified complete finished-record set for an explicit saliency command."""

    run: TrainingRunIdentity
    finished_runs_after: int
    _command_completed: Event = field(
        default_factory=Event,
        init=False,
        repr=False,
        compare=False,
    )
    _schedule_outcome: PostTrainingSaliencyScheduleOutcome | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )
    _schedule_outcome_lock: Any = field(
        default_factory=RLock,
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self.run, TrainingRunIdentity):
            raise TypeError("post-training saliency run identity is invalid")
        if (
            isinstance(self.finished_runs_after, bool)
            or not isinstance(self.finished_runs_after, int)
            or self.finished_runs_after < 0
        ):
            raise TypeError("finished_runs_after must be a non-negative integer")

    def mark_command_completed(self) -> None:
        """Release heavy computation after the command boundary has returned."""
        self._command_completed.set()

    def wait_for_command_completion(self) -> None:
        """Wait for the command boundary without holding backend locks."""
        self._command_completed.wait()

    @property
    def schedule_outcome(self) -> PostTrainingSaliencyScheduleOutcome | None:
        """Return the scheduler acknowledgement published by TrainingManager."""
        with self._schedule_outcome_lock:
            return self._schedule_outcome

    def publish_schedule_outcome(
        self,
        outcome: PostTrainingSaliencyScheduleOutcome,
    ) -> None:
        """Publish exactly one immutable scheduler acknowledgement."""
        if not isinstance(outcome, PostTrainingSaliencyScheduleOutcome):
            raise TypeError("post-training saliency schedule outcome is invalid")
        with self._schedule_outcome_lock:
            if self._schedule_outcome is not None and self._schedule_outcome != outcome:
                raise RuntimeError(
                    "post-training saliency target already has an outcome"
                )
            object.__setattr__(self, "_schedule_outcome", outcome)


@dataclass(frozen=True, slots=True)
class _SaliencyRequest:
    """One candidate, retained by identity from admission through publication."""

    generation: int
    target: PostTrainingSaliencyTarget
    trainer: Trainer | None
    cancellation_epoch: int
    methods: tuple[str, ...]
    training_generation: int | None = None

    def supersedes(self, previous: _SaliencyRequest) -> bool:
        if self.target is previous.target:
            return False
        run = self.target.run
        prior = previous.target.run
        if self.trainer is not previous.trainer or run.trainer_id != prior.trainer_id:
            return True
        return (
            run.run_id > prior.run_id
            and self.training_generation is not None
            and previous.training_generation is not None
            and self.training_generation > previous.training_generation
        )


@dataclass(frozen=True, slots=True)
class _SaliencyWorker:
    thread: Thread
    cancel: Event
    cleanup_complete: Event


@dataclass(frozen=True, slots=True)
class _TrainingPipelineOperationLease:
    """Short manager-owned lease for work executed outside the lifecycle lock."""

    trainer: object | None
    admission: _TrainingStartAdmission | None = None


@dataclass(slots=True)
class _TrainingStartAdmission:
    """Cancellation intent and the resulting run of one pending start."""

    stop_requested: bool = False
    run: TrainingRunIdentity | None = None
    complete: Event = field(default_factory=Event)


@dataclass(frozen=True, slots=True)
class CompletedStudyTraining:
    """Quiescent result references that can move without copying EEG or weights."""

    model: ModelHolder | None
    option: TrainingOption | None
    trainer: Trainer | None
    saliency_params: dict | None
    saliency_status: PostTrainingSaliencyStatus


@dataclass(frozen=True, slots=True)
class TrainingStartupRollbackSnapshot:
    """Quiescent trainer and saliency truth retained across deferred startup."""

    trainer: object | None
    trainer_startup_snapshot: object | None
    saliency_status: PostTrainingSaliencyStatus
    saliency_request_sequence: int
    saliency_cancellation_epoch: int


class _PostTrainingSaliencyTerminalBoundary:
    """Defer typed terminal statuses until the outer command scope exits."""

    def __init__(
        self,
        deliver: Callable[[PostTrainingSaliencyStatus], object],
    ) -> None:
        self._deliver = deliver
        self._pending: ContextVar[
            tuple[
                list[PostTrainingSaliencyStatus],
                Callable[[PostTrainingSaliencyStatus], object] | None,
            ]
            | None
        ] = ContextVar(
            f"xbrainlab_manager_saliency_notifications_{id(self)}",
            default=None,
        )

    @contextmanager
    def capture(
        self,
        stage: Callable[[PostTrainingSaliencyStatus], object] | None = None,
    ) -> Iterator[None]:
        """Deliver nested statuses only after the outer command has returned."""
        active = self._pending.get()
        if active is not None:
            yield
            return

        pending: list[PostTrainingSaliencyStatus] = []
        token = self._pending.set((pending, stage))
        try:
            yield
        finally:
            self._pending.reset(token)
            for status in pending:
                self._deliver(status)

    def publish(self, status: PostTrainingSaliencyStatus) -> None:
        """Queue in an active command scope or deliver immediately."""
        if (
            not isinstance(status, PostTrainingSaliencyStatus)
            or not status.phase.terminal
        ):
            raise TypeError("post-training saliency terminal status is invalid")
        active = self._pending.get()
        if active is None:
            self._deliver(status)
            return
        pending, stage = active
        pending.append(status)
        if stage is not None:
            stage(status)


_POST_TRAINING_SALIENCY_TARGET: ContextVar[PostTrainingSaliencyTarget | None] = (
    ContextVar("xbrainlab_post_training_saliency_target", default=None)
)


@contextmanager
def post_training_saliency_target(
    target: PostTrainingSaliencyTarget,
) -> Iterator[None]:
    """Scope one explicit saliency command to its completed trainer run."""
    token = _POST_TRAINING_SALIENCY_TARGET.set(target)
    try:
        yield
    finally:
        _POST_TRAINING_SALIENCY_TARGET.reset(token)
        target.mark_command_completed()


def current_post_training_saliency_target() -> PostTrainingSaliencyTarget | None:
    """Return the explicit saliency target active on this command thread."""
    return _POST_TRAINING_SALIENCY_TARGET.get()


class TrainingManager:
    """Manages the training lifecycle: model holder, option, plan, and execution.

    Extracted from the monolithic Study class, following the same pattern as
    :class:`DataManager`.

    Attributes:
        model_holder: The model with parameters, or None.
        training_option: The training option, or None.
        trainer: The model trainer, or None.
        saliency_params: Parameters for saliency computation, or None.

    """

    def __init__(self) -> None:
        self._model_holder: ModelHolder | None = None
        self._training_option: TrainingOption | None = None
        self.trainer: Trainer | None = None
        self.saliency_params: dict | None = None
        # Acquire pipeline before saliency when both are needed; never wait for a
        # worker while holding the saliency lock.
        self._training_pipeline_lock = RLock()
        self._training_operation_owner: _TrainingPipelineOperationLease | None = None
        self._saliency_job_lock = RLock()
        self._saliency_request_sequence = 0
        self._saliency_cancellation_epoch = 0
        self._saliency_request_owner: _SaliencyRequest | None = None
        self._saliency_request_cleanup_events: dict[int, Event] = {}
        self._saliency_job_owner: _SaliencyRequest | None = None
        self._saliency_worker: _SaliencyWorker | None = None
        self._post_training_saliency_status = PostTrainingSaliencyStatus.idle()
        self._saliency_lifecycle_events = Observable()
        self._terminal_delivery = SaliencyDelivery[PostTrainingSaliencyStatus](
            lambda status: self._saliency_lifecycle_events.notify(
                _POST_TRAINING_SALIENCY_TERMINAL_EVENT,
                status,
            ),
            delivered=0,
        )
        self._saliency_terminal_boundary = _PostTrainingSaliencyTerminalBoundary(
            lambda status: self._terminal_delivery.publish(status.generation, status),
        )

    # --- Configuration ---

    @property
    def model_holder(self) -> ModelHolder | None:
        """Return an isolated snapshot of the published model configuration."""
        return deepcopy(self._model_holder)

    @property
    def training_option(self) -> TrainingOption | None:
        """Return an isolated snapshot of the published training option."""
        return deepcopy(self._training_option)

    @contextmanager
    def replace_study_training(
        self,
        expected: TrainingPipelineMutationBoundary,
        replacement: CompletedStudyTraining | None,
    ) -> Iterator[CompletedStudyTraining]:
        """Detach or adopt a completed study under the existing lifecycle locks."""
        with self._training_pipeline_lock, self._saliency_job_lock:
            if self._capture_pipeline_mutation_boundary_locked() != expected:
                raise StaleTrainingPipelineMutationError
            previous = CompletedStudyTraining(
                self._model_holder,
                self._training_option,
                self.trainer,
                self.saliency_params,
                self._post_training_saliency_status,
            )
            generation = self._saliency_request_sequence + 1
            status = (
                replace(replacement.saliency_status, generation=generation)
                if replacement
                else PostTrainingSaliencyStatus.idle(generation=generation)
            )
            self._model_holder = replacement.model if replacement else None
            self._training_option = replacement.option if replacement else None
            self.trainer = replacement.trainer if replacement else None
            self.saliency_params = replacement.saliency_params if replacement else None
            self._post_training_saliency_status = status
            try:
                yield previous
            except BaseException:
                self._model_holder = previous.model
                self._training_option = previous.option
                self.trainer = previous.trainer
                self.saliency_params = previous.saliency_params
                self._post_training_saliency_status = previous.saliency_status
                raise
            # Each service keeps its own observers and monotonic notification ledger.
            self._saliency_request_sequence = generation
            self._saliency_cancellation_epoch += 1
            self._saliency_job_owner = None

    def apply_configuration(
        self,
        *,
        model_holder: ModelHolder | None = None,
        training_option: TrainingOption | None = None,
    ) -> None:
        """Validate all supplied fields before publishing either."""
        if model_holder is not None:
            from .model_holder import ModelHolder  # noqa: PLC0415

            validate_type(model_holder, ModelHolder, "model_holder")
            model_holder = deepcopy(model_holder)
        if training_option is not None:
            training_option = self._validated_training_option_copy(training_option)
        if model_holder is not None:
            self._model_holder = model_holder
        if training_option is not None:
            self._training_option = training_option

    def clear_configuration(self) -> None:
        self._model_holder = None
        self._training_option = None
        self.saliency_params = None

    @staticmethod
    def _validated_training_option_copy(
        training_option: TrainingOption | None,
    ) -> TrainingOption:
        """Validate and isolate mutable options before state publication."""
        from .option import TrainingOption  # noqa: PLC0415

        validate_type(training_option, TrainingOption, "training_option")
        validated_option = deepcopy(cast("TrainingOption", training_option))
        validated_option.validate()
        return validated_option

    # --- Plan Generation ---

    def generate_plan(
        self,
        datasets: list,
        force_update: bool = False,
        append: bool = False,
    ) -> None:
        """Generate training plan based on current configuration.

        Args:
            datasets: List of datasets to create plans from.
            force_update: Whether to clear existing plan.
            append: Whether to append to existing plan.

        """
        if not datasets:
            raise ValueError("No valid dataset is generated")
        with self._training_pipeline_lock:
            self._require_training_operation_idle_locked()
            option = self.training_option
            if option is None:
                raise ValueError("No valid training option is generated")
            model_holder = self.model_holder
            if model_holder is None:
                raise ValueError("No valid model holder is generated")
            trainer = self.trainer
            if not append and trainer is not None and not force_update:
                raise ValueError(
                    "This step has already been done, "
                    "all following data will be removed if you reset this step.\n"
                    "Please clean_trainer first.",
                )

            saliency_params = (
                deepcopy(self.saliency_params)
                if isinstance(self.saliency_params, dict)
                else self.saliency_params
            )
            append_to_existing = append and trainer is not None
            lease = self._begin_training_operation_locked()

        try:
            from .trainer import Trainer  # noqa: PLC0415
            from .training_plan import TrainingPlanHolder  # noqa: PLC0415

            training_round_id = uuid4().hex
            training_plan_holders = [
                TrainingPlanHolder(
                    model_holder,
                    dataset,
                    option,
                    saliency_params,
                    training_round_id=training_round_id,
                )
                for dataset in datasets
            ]
            replacement = None if append_to_existing else Trainer(training_plan_holders)
        except BaseException:
            with self._training_pipeline_lock:
                self._finish_training_operation_locked(lease)
            raise

        if replacement is None:
            if trainer is None:
                raise RuntimeError("append operation lost its existing trainer")
            try:
                self._cancel_post_training_saliency(wait=True)
                with self._training_pipeline_lock:
                    self._require_operation_current_locked(lease)
                    trainer.add_training_plan_holders(training_plan_holders)
                logger.info("Appended %s training plans", len(training_plan_holders))
            finally:
                with self._training_pipeline_lock:
                    self._finish_training_operation_locked(lease)
            return

        self._replace_trainer_with_lease(
            trainer=trainer,
            replacement=replacement,
            lease=lease,
            force_update=force_update,
        )
        logger.info("Generated training plan")

    # --- Execution ---

    def train(self, interact: bool = False) -> None:
        """Start training process.

        Args:
            interact: Whether to run interactively.

        """
        with self._training_pipeline_lock:
            trainer = self.trainer
            if trainer is None:
                raise ValueError("No valid trainer is generated")
            admission = _TrainingStartAdmission()
            lease = self._begin_training_operation_locked(admission)

        try:
            self._cancel_post_training_saliency(wait=True)
        except BaseException:
            with self._training_pipeline_lock:
                self._finish_training_operation_locked(lease)
            raise
        with self._training_pipeline_lock:
            try:
                if not self._training_operation_is_current_locked(lease):
                    raise RuntimeError("Trainer changed before training could start")
                self._retire_post_training_saliency_status()
                trainer.run(interact=True)
                if not interact or admission.stop_requested:
                    admission.run = read_training_terminal_outcome(trainer).run
                if admission.stop_requested:
                    trainer.stop(wait_timeout=0.0)
            finally:
                self._finish_training_operation_locked(lease)
        if not interact:
            trainer.wait_for_completion(expected_run=admission.run)
        logger.info("Started training (interact=%s)", interact)

    def stop_training(self, wait_timeout: float | None = None) -> bool:
        """Stop training execution."""
        stopped = self._stop_training_if_present(wait_timeout=wait_timeout)
        if stopped is None:
            raise ValueError("No valid trainer is generated")
        if stopped:
            logger.info("Stopped training")
        else:
            logger.warning(
                "Training stop requested but worker did not exit within %.2fs",
                wait_timeout if wait_timeout is not None else 0.0,
            )
        return stopped

    def stop_training_if_present(
        self,
        wait_timeout: float | None = None,
        *,
        expected_run: TrainingRunIdentity | None = None,
    ) -> bool | None:
        """Atomically capture and stop the current trainer, if one exists."""
        if expected_run is not None:
            with self._training_pipeline_lock:
                trainer = self.trainer
                lease = self._training_operation_owner
                if trainer is None or (
                    lease is not None and lease.admission is not None
                ):
                    return None
                stopped = trainer.stop(expected_run=expected_run)
            if stopped is not False or wait_timeout is None:
                return stopped
            # Join only the captured trainer, outside manager admission locks.
            return trainer.wait_for_completion(
                timeout=max(0.0, float(wait_timeout)),
                expected_run=expected_run,
            )
        stopped = self._stop_training_if_present(wait_timeout=wait_timeout)
        return bool(stopped)

    def _stop_training_if_present(
        self,
        *,
        wait_timeout: float | None,
    ) -> bool | None:
        """Stop an active or preparing run without losing an admission race."""
        with self._training_pipeline_lock:
            trainer = self.trainer
            lease = self._training_operation_owner
            if trainer is None:
                return None
            admission = lease.admission if lease and lease.trainer is trainer else None
            if admission is not None:
                admission.stop_requested = True

        if admission is None:
            return bool(trainer.stop(wait_timeout=wait_timeout))
        if wait_timeout is None:
            return False
        deadline = monotonic() + max(0.0, float(wait_timeout))
        if not admission.complete.wait(timeout=max(0.0, deadline - monotonic())):
            return False
        # A later start may already own the same trainer. Never stop it again.
        return admission.run is None or trainer.wait_for_completion(
            timeout=max(0.0, deadline - monotonic()), expected_run=admission.run
        )

    def wait_for_training_completion(
        self,
        timeout: float | None = None,
        *,
        expected_trainer_identity: str | None = None,
        expected_run: TrainingRunIdentity | None = None,
    ) -> bool:
        """Wait for one exact trainer without retaining mutable runtime access."""
        with self._training_pipeline_lock:
            trainer = self.trainer
            boundary = self._capture_training_read_boundary_locked()
        if trainer is None:
            return False
        if (
            expected_trainer_identity is not None
            and boundary.trainer_identity != expected_trainer_identity
        ):
            return False
        if not trainer.wait_for_completion(timeout=timeout, expected_run=expected_run):
            return False
        with self._training_pipeline_lock:
            if self.trainer is not trainer:
                return False
            if (
                expected_run is not None
                and read_training_terminal_outcome(trainer).run != expected_run
            ):
                return False
            current = self._capture_training_read_boundary_locked()
            return (
                expected_trainer_identity is None
                or current.trainer_identity == expected_trainer_identity
            )

    def is_training(self) -> bool:
        """Return whether training is currently running."""
        with self._training_pipeline_lock:
            if self.trainer:
                return self.trainer.is_running()
            return False

    def get_training_terminal_outcome(self) -> TrainingTerminalOutcome:
        """Return typed terminal truth from one lock-scoped trainer read."""
        with self._training_pipeline_lock:
            return read_training_terminal_outcome(self.trainer)

    def get_training_plan_holders_snapshot(self) -> tuple[Any, ...]:
        """Return the current plan-holder sequence from one trainer generation."""
        with self._training_pipeline_lock:
            trainer = self.trainer
            if trainer is None:
                return ()
            return tuple(trainer.get_training_plan_holders())

    def get_current_training_plan_index(self) -> int | None:
        """Return the current plan index without exposing trainer ownership."""
        with self._training_pipeline_lock:
            trainer = self.trainer
            if trainer is None:
                return None
            getter = getattr(trainer, "get_current_index", None)
            value = getter() if callable(getter) else None
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    def get_training_progress_text(self) -> str:
        """Return progress text without exposing the current trainer."""
        with self._training_pipeline_lock:
            trainer = self.trainer
        if trainer is None:
            return ""
        try:
            progress = trainer.get_progress_text()
        except Exception:
            return ""
        return str(progress or "")

    # --- Saliency ---

    def get_saliency_params(self) -> dict | None:
        """Return parameters for saliency computation."""
        return self.saliency_params

    def get_post_training_saliency_status(self) -> PostTrainingSaliencyStatus:
        """Return the immutable status of the latest background saliency job."""
        with self._saliency_job_lock:
            return self._post_training_saliency_status

    def get_post_training_saliency_terminal_delivery_state(
        self,
    ) -> PostTrainingSaliencyTerminalDeliveryState:
        """Return terminal queue and acknowledgement truth under one lock."""
        return self._terminal_delivery.state()

    def subscribe_post_training_saliency_terminal(
        self,
        callback: Callable[[PostTrainingSaliencyStatus], object],
    ) -> Callable[[], None]:
        """Register a worker-terminal observer and return its release action."""
        return self._saliency_lifecycle_events.subscribe_with_cleanup(
            _POST_TRAINING_SALIENCY_TERMINAL_EVENT,
            callback,
        )

    @contextmanager
    def defer_post_training_saliency_terminal_notifications(
        self,
        stage: Callable[[PostTrainingSaliencyStatus], object] | None = None,
    ) -> Iterator[None]:
        """Hold synchronous terminal delivery until a command boundary exits."""
        with self._saliency_terminal_boundary.capture(stage):
            yield

    def set_saliency_params(
        self,
        saliency_params,
    ) -> PostTrainingSaliencyScheduleOutcome | None:
        """Compute directly or schedule the scoped explicit saliency command."""
        params = dict(saliency_params or {})
        target = current_post_training_saliency_target()
        if target is not None:
            outcome = self._schedule_post_training_saliency(params, target)
            if outcome.status.phase.terminal:
                self._notify_post_training_saliency_terminal(outcome.status)
            target.publish_schedule_outcome(outcome)
            return outcome

        self._cancel_post_training_saliency(wait=True)
        lease: _TrainingPipelineOperationLease | None = None
        try:
            with self._training_pipeline_lock:
                trainer = self.trainer
                if trainer is None:
                    self.saliency_params = params
                    return None
                lease = self._begin_training_operation_locked()
                holders = tuple(trainer.get_training_plan_holders())

            from . import saliency_update  # noqa: PLC0415

            updates = [holder.prepare_saliency_update(params) for holder in holders]
            self._require_finished_selection(
                trainer, [update.plan for update in updates]
            )
            with self._training_pipeline_lock:
                self._require_operation_current_locked(lease, StaleSaliencyUpdateError)
                saliency_update.publish_prepared_saliency_updates(
                    updates,
                    manager_params=params,
                    publish_manager_params=self._publish_saliency_params,
                )
        except Exception as exc:
            if not is_cuda_oom_error(exc):
                raise
            import torch  # noqa: PLC0415

            release_cuda_cache(torch)
            raise SaliencyRecomputationResourceError from exc
        finally:
            if lease is not None:
                with self._training_pipeline_lock:
                    self._finish_training_operation_locked(lease)
        return None

    def _schedule_post_training_saliency(
        self,
        params: dict,
        target: PostTrainingSaliencyTarget,
    ) -> PostTrainingSaliencyScheduleOutcome:
        """Verify the completed run before reserving a generation for preparation."""
        methods = self._requested_saliency_methods(params)
        with self._training_pipeline_lock, self._saliency_job_lock:
            trainer = self.trainer
            request = _SaliencyRequest(
                self._saliency_request_sequence + 1,
                target,
                trainer,
                self._saliency_cancellation_epoch,
                methods,
            )

        if trainer is None:
            return self._decline(request, _Reason.TRAINER_UNAVAILABLE)
        outcome = read_training_terminal_outcome(trainer)
        if outcome.state is not TrainingOutcomeState.COMPLETED:
            return self._decline(request, _Reason.TRAINING_NOT_COMPLETED)
        if outcome.run != target.run:
            return self._decline(request, _Reason.TRAINING_RUN_CHANGED)

        try:
            token = trainer.get_state_snapshot_token()
        except Exception as exc:
            return self._decline(request, _Reason.TRAINING_STATE_UNAVAILABLE, exc)
        if not isinstance(token, TrainingStateToken):
            return self._decline(
                request,
                _Reason.TRAINING_STATE_UNAVAILABLE,
                TypeError("Trainer returned an invalid training state token"),
            )
        request = replace(request, training_generation=token.generation)
        if not token.stable:
            return self._decline(request, _Reason.TRAINING_STATE_UNSTABLE)
        try:
            entries = self._finished_record_entries(trainer)
        except Exception as exc:
            return self._decline(request, _Reason.TRAINING_STATE_UNAVAILABLE, exc)
        if len(entries) != target.finished_runs_after:
            return self._decline(request, _Reason.FINISHED_RUN_COUNT_CHANGED)
        if not entries:
            return self._decline(request, _Reason.NO_FINISHED_RECORDS)

        with self._training_pipeline_lock, self._saliency_job_lock:
            if not self._can_admit_saliency_locked(request):
                return self._decline_locked(request, _Reason.REQUEST_SUPERSEDED)
            self._saliency_request_sequence = request.generation
            self._saliency_request_owner = request
            self._saliency_request_cleanup_events[request.generation] = Event()
        try:
            return self._prepare_and_start_post_training_saliency(
                request, params, entries
            )
        finally:
            with self._saliency_job_lock:
                if self._saliency_request_owner is request:
                    self._saliency_request_owner = None
                self._saliency_request_cleanup_events.pop(request.generation).set()

    def _can_admit_saliency_locked(self, request: _SaliencyRequest) -> bool:
        if (
            self._training_operation_owner is not None
            or self.trainer is not request.trainer
            or request.cancellation_epoch != self._saliency_cancellation_epoch
            or request.generation != self._saliency_request_sequence + 1
        ):
            return False
        outcome = read_training_terminal_outcome(request.trainer)
        if (
            outcome.state is not TrainingOutcomeState.COMPLETED
            or outcome.run != request.target.run
        ):
            return False
        incumbent = self._saliency_request_owner or self._saliency_job_owner
        if incumbent is None or request.supersedes(incumbent):
            return True
        # Only a completed generation can be recomputed for the very same run.
        status = self._post_training_saliency_status
        return (
            incumbent is self._saliency_job_owner
            and request.trainer is incumbent.trainer
            and request.target == incumbent.target
            and status.generation == incumbent.generation
            and status.phase.terminal
        )

    def _prepare_and_start_post_training_saliency(
        self,
        request: _SaliencyRequest,
        params: dict,
        entries: list[tuple[TrainingPlanHolder, TrainRecord]],
    ) -> PostTrainingSaliencyScheduleOutcome:
        records_by_holder: dict[TrainingPlanHolder, list[TrainRecord]] = {}
        for holder, record in entries:
            records_by_holder.setdefault(holder, []).append(record)
        try:
            plans = [
                holder.prepare_saliency_update_plan(params, records=records)
                for holder, records in records_by_holder.items()
            ]
        except Exception as exc:
            return self._decline(request, _Reason.PLAN_PREPARATION_FAILED, exc)
        if any(
            plan.tracker_generation != request.training_generation for plan in plans
        ):
            return self._decline(request, _Reason.TRAINING_GENERATION_CHANGED)
        try:
            current = self._cancel_post_training_saliency(
                wait=True,
                request_generation=request.generation,
            )
        except Exception as exc:
            return self._decline(request, _Reason.PREVIOUS_JOB_NOT_CANCELLED, exc)
        with self._training_pipeline_lock, self._saliency_job_lock:
            if not current or self._saliency_request_owner is not request:
                return self._decline_locked(request, _Reason.REQUEST_SUPERSEDED)
            if self.trainer is not request.trainer:
                return self._decline_locked(request, _Reason.TRAINER_REPLACED)
            return self._start_saliency_worker_locked(request, params, plans)

    def _start_saliency_worker_locked(
        self,
        request: _SaliencyRequest,
        params: dict,
        plans: list[SaliencyUpdatePlan],
    ) -> PostTrainingSaliencyScheduleOutcome:
        # The worker waits for command completion and then takes the job lock.
        # Publish its handles and pending status together only after start succeeds.
        if request.training_generation is None:
            raise RuntimeError("Saliency admission requires a training generation")
        status = PostTrainingSaliencyStatus.pending(
            generation=request.generation,
            run=request.target.run,
            training_generation=request.training_generation,
            methods=request.methods,
        )
        cleanup = Event()
        try:
            thread = Thread(
                target=self._run_post_training_saliency,
                args=(request, cleanup, params, plans),
                name=f"xbrainlab-saliency-{request.target.run.run_id}",
                daemon=True,
            )
            worker = _SaliencyWorker(thread, Event(), cleanup)
            thread.start()
        except Exception as exc:
            return self._decline_locked(request, _Reason.THREAD_START_FAILED, exc)
        self._saliency_worker = worker
        self._saliency_job_owner = request
        self._saliency_request_owner = None
        self._post_training_saliency_status = status
        return PostTrainingSaliencyScheduleOutcome(
            disposition=PostTrainingSaliencyScheduleDisposition.SCHEDULED,
            reason=_Reason.SCHEDULED,
            message=status.message or "",
            status=status,
        )

    def _decline(
        self,
        request: _SaliencyRequest,
        reason: _Reason,
        exc: Exception | None = None,
    ) -> PostTrainingSaliencyScheduleOutcome:
        if exc is not None:
            logger.warning(
                "Could not schedule saliency: %s", reason.value, exc_info=exc
            )
        with self._saliency_job_lock:
            return self._decline_locked(request, reason, exc)

    def _decline_locked(
        self,
        request: _SaliencyRequest,
        reason: _Reason,
        exc: Exception | None = None,
    ) -> PostTrainingSaliencyScheduleOutcome:
        """A stale attempt gets an acknowledgement without overwriting its successor."""
        failed = reason in {
            _Reason.TRAINING_STATE_UNAVAILABLE,
            _Reason.NO_FINISHED_RECORDS,
            _Reason.PLAN_PREPARATION_FAILED,
            _Reason.PREVIOUS_JOB_NOT_CANCELLED,
            _Reason.THREAD_START_FAILED,
        }
        message = _POST_TRAINING_SALIENCY_SCHEDULE_MESSAGES[reason]
        status = PostTrainingSaliencyStatus(
            phase=PostTrainingSaliencyPhase.FAILED
            if failed
            else PostTrainingSaliencyPhase.CANCELLED,
            generation=request.generation,
            run=request.target.run,
            training_generation=request.training_generation,
            methods=request.methods,
            error_code=reason.value if failed else None,
            message=message,
            diagnostic_type=type(exc).__name__ if exc else None,
        )
        if self._saliency_request_owner is request:
            self._saliency_job_owner = request
            self._saliency_request_owner = None
            self._post_training_saliency_status = status
        elif (
            self._saliency_request_sequence == 0
            and self._post_training_saliency_status == PostTrainingSaliencyStatus.idle()
        ):
            self._saliency_request_sequence = request.generation
            self._post_training_saliency_status = status
        return PostTrainingSaliencyScheduleOutcome(
            disposition=PostTrainingSaliencyScheduleDisposition.REJECTED
            if failed
            else PostTrainingSaliencyScheduleDisposition.STALE,
            reason=reason,
            message=message,
            status=status,
        )

    @staticmethod
    def _requested_saliency_methods(params: dict) -> tuple[str, ...]:
        methods = params.get("_methods") or params.get("methods") or ()
        if not isinstance(methods, (list, tuple, set)):
            return ()
        return tuple(str(method) for method in methods if str(method).strip())

    def _run_post_training_saliency(
        self,
        request: _SaliencyRequest,
        cleanup_complete: Event,
        params: dict,
        plans: list[SaliencyUpdatePlan],
    ) -> None:
        """Compute outside shared locks, then compare-and-publish once."""

        def should_cancel() -> bool:
            with self._saliency_job_lock:
                return not self._saliency_job_is_current_locked(request)

        sequence = request.generation
        terminal_status: PostTrainingSaliencyStatus | None = None
        try:
            from . import saliency_update  # noqa: PLC0415

            request.target.wait_for_command_completion()
            with self._saliency_job_lock:
                if not self._saliency_job_is_current_locked(request):
                    return
                self._transition_post_training_saliency_locked(
                    sequence,
                    PostTrainingSaliencyPhase.RUNNING,
                    message="Saliency is being computed.",
                )

            epoch_data_fingerprints: dict[int, str] = {}
            updates = [
                plan.holder.compute_saliency_update(
                    plan,
                    should_cancel=should_cancel,
                    epoch_data_fingerprints=epoch_data_fingerprints,
                )
                for plan in plans
            ]
            self._require_finished_selection(request.trainer, plans)
            with self._saliency_job_lock:
                if not self._saliency_job_is_current_locked(request):
                    return
                try:
                    saliency_update.publish_prepared_saliency_updates(
                        updates,
                        expected_plans=plans,
                        manager_params=params,
                        publish_manager_params=self._publish_saliency_params,
                    )
                except saliency_update.IncompleteSaliencyUpdateError as exc:
                    terminal_status = self._transition_post_training_saliency_locked(
                        sequence,
                        PostTrainingSaliencyPhase.FAILED,
                        error_code="evaluation_unavailable",
                        message=str(exc),
                    )
                    return
                terminal_status = self._transition_post_training_saliency_locked(
                    sequence,
                    PostTrainingSaliencyPhase.SUCCEEDED,
                    message="Saliency is available.",
                )
        except StaleSaliencyUpdateError:
            logger.debug("Discarded stale post-training saliency result")
        except Exception as exc:
            oom = is_cuda_oom_error(exc)
            logger.exception("Automatic post-training saliency failed")
            with self._saliency_job_lock:
                terminal_status = self._transition_post_training_saliency_locked(
                    sequence,
                    PostTrainingSaliencyPhase.FAILED,
                    error_code="cuda_oom" if oom else "computation_failed",
                    message=_POST_TRAINING_SALIENCY_OOM_MESSAGE
                    if oom
                    else _POST_TRAINING_SALIENCY_FAILED_MESSAGE,
                    diagnostic_type=type(exc).__name__,
                )
        finally:
            import torch  # noqa: PLC0415

            try:
                release_cuda_cache(torch)
            finally:
                cleanup_complete.set()
                self._finish_saliency_worker(request, terminal_status)

    def _finish_saliency_worker(
        self,
        request: _SaliencyRequest,
        status: PostTrainingSaliencyStatus | None,
    ) -> None:
        if status is None:
            with self._saliency_job_lock:
                status = self._transition_post_training_saliency_locked(
                    request.generation,
                    PostTrainingSaliencyPhase.CANCELLED,
                    message=_POST_TRAINING_SALIENCY_CANCELLED_MESSAGE,
                )
        try:
            if status is not None:
                self._notify_post_training_saliency_terminal(status)
        finally:
            with self._saliency_job_lock:
                if (
                    self._saliency_worker
                    and self._saliency_worker.thread is current_thread()
                ):
                    self._saliency_worker = None

    @staticmethod
    def _finished_record_entries(
        trainer: Trainer,
    ) -> list[tuple[TrainingPlanHolder, TrainRecord]]:
        """Return finished records in stable holder/repeat order."""
        return [
            (holder, record)
            for holder in trainer.get_training_plan_holders()
            for record in holder.get_plans()
            if record.is_finished()
        ]

    def _require_finished_selection(
        self, trainer: Trainer | None, plans: list[SaliencyUpdatePlan]
    ) -> None:
        """Verify membership outside the job lock before the final generation check."""
        if trainer is None:
            raise StaleSaliencyUpdateError
        current = self._finished_record_entries(trainer)
        captured = [
            (plan.holder, source.record) for plan in plans for source in plan.records
        ]
        if len(current) != len(captured) or any(
            holder is not previous or record is not expected
            for (holder, record), (previous, expected) in zip(
                current, captured, strict=True
            )
        ):
            raise StaleSaliencyUpdateError

    def _saliency_job_is_current_locked(self, request: _SaliencyRequest) -> bool:
        worker = self._saliency_worker
        trainer = request.trainer
        if (
            worker is None
            or worker.cancel.is_set()
            or self._saliency_job_owner is not request
            or trainer is None
            or self.trainer is not trainer
        ):
            return False
        outcome = read_training_terminal_outcome(trainer)
        if (
            outcome.state is not TrainingOutcomeState.COMPLETED
            or outcome.run != request.target.run
        ):
            return False
        token = trainer.get_state_snapshot_token()
        return token.stable and token.generation == request.training_generation

    def _transition_post_training_saliency_locked(
        self,
        generation: int,
        phase: PostTrainingSaliencyPhase,
        *,
        error_code: str | None = None,
        message: str | None = None,
        diagnostic_type: str | None = None,
    ) -> PostTrainingSaliencyStatus | None:
        """Compare-and-transition while ``_saliency_job_lock`` is held."""
        current = self._post_training_saliency_status
        if current.generation != generation or current.phase not in {
            PostTrainingSaliencyPhase.PENDING,
            PostTrainingSaliencyPhase.RUNNING,
        }:
            return None
        self._post_training_saliency_status = current.transition(
            generation=generation,
            phase=phase,
            error_code=error_code,
            message=message,
            diagnostic_type=diagnostic_type,
        )
        return self._post_training_saliency_status

    def _notify_post_training_saliency_terminal(
        self,
        status: PostTrainingSaliencyStatus,
    ) -> None:
        """Notify observers only while this terminal generation remains current."""
        if not status.phase.terminal:
            return
        with self._saliency_job_lock:
            if self._post_training_saliency_status != status:
                return
        self._saliency_terminal_boundary.publish(status)

    def retry_post_training_saliency_terminal_delivery(self) -> None:
        """Retry retained notifications without waiting for an external state change."""
        self._terminal_delivery.resume()

    def wait_for_saliency_terminal_delivery(self, timeout: float | None = None) -> bool:
        return self._terminal_delivery.idle.wait(timeout)

    def discard_post_training_saliency_terminal_delivery(self) -> None:
        """Release retained terminal delivery work during permanent shutdown."""
        with self._terminal_delivery.lock:
            self._terminal_delivery.discard_locked()

    def _cancel_post_training_saliency(
        self,
        *,
        wait: bool,
        request_generation: int | None = None,
    ) -> bool:
        """Cancel one job, bounding any wait before the GPU can be reused."""
        cancelled_status: PostTrainingSaliencyStatus | None = None
        with self._saliency_job_lock:
            if (
                request_generation is not None
                and request_generation != self._saliency_request_sequence
            ):
                return False
            if request_generation is None:
                self._saliency_cancellation_epoch += 1
                self._saliency_request_owner = None
            worker = self._saliency_worker
            terminal = self._post_training_saliency_status.phase.terminal
            if worker is not None:
                worker.cancel.set()
                cancelled_status = self._transition_post_training_saliency_locked(
                    self._post_training_saliency_status.generation,
                    PostTrainingSaliencyPhase.CANCELLED,
                    message=_POST_TRAINING_SALIENCY_CANCELLED_MESSAGE,
                )
        if cancelled_status is not None:
            self._notify_post_training_saliency_terminal(cancelled_status)
        if wait and not self._wait_for_saliency_work(
            timeout=_POST_TRAINING_SALIENCY_CANCEL_WAIT_SECONDS,
            exclude_request_generation=request_generation,
            cleanup_only=worker if terminal else None,
        ):
            logger.warning(
                "Post-training saliency did not stop within %.2fs; "
                "new GPU work remains blocked",
                _POST_TRAINING_SALIENCY_CANCEL_WAIT_SECONDS,
            )
            raise SaliencyCancellationTimeoutError
        return True

    def _retire_post_training_saliency_status(self) -> None:
        """Start a fresh lifecycle generation after its trainer becomes stale."""
        with self._saliency_job_lock:
            self._saliency_cancellation_epoch += 1
            self._saliency_request_sequence += 1
            self._saliency_request_owner = None
            self._saliency_job_owner = None
            self._post_training_saliency_status = PostTrainingSaliencyStatus.idle(
                generation=self._saliency_request_sequence,
            )

    def wait_for_saliency_job(self, timeout: float | None = None) -> bool:
        """Wait for the current background saliency job at lifecycle gates."""
        return self._wait_for_saliency_work(timeout=timeout)

    def _wait_for_saliency_work(
        self,
        *,
        timeout: float | None,
        exclude_request_generation: int | None = None,
        cleanup_only: _SaliencyWorker | None = None,
    ) -> bool:
        """Use one deadline across preparation, worker handoff, and cleanup."""
        deadline = None if timeout is None else monotonic() + max(0.0, timeout)

        def remaining() -> float | None:
            return None if deadline is None else max(0.0, deadline - monotonic())

        while True:
            with self._saliency_job_lock:
                preparations = self._saliency_request_cleanup_events
                events = [
                    event
                    for generation, event in preparations.items()
                    if generation != exclude_request_generation
                ]
                worker = self._saliency_worker
                thread = None
                if worker is not None and worker.thread is not current_thread():
                    # A terminal callback may itself be waiting on the command lock.
                    # For GPU reuse only its resource cleanup must have completed.
                    if worker is cleanup_only:
                        if not worker.cleanup_complete.is_set():
                            events.append(worker.cleanup_complete)
                    else:
                        thread = worker.thread
            if not events and thread is None:
                return True
            for event in events:
                if not event.wait(timeout=remaining()):
                    return False
            if thread is not None:
                thread.join(timeout=remaining())
                if thread.is_alive():
                    return False

    def cancel_saliency_job(self) -> None:
        """Request cancellation without blocking the caller's thread."""
        self._cancel_post_training_saliency(wait=False)

    def _publish_saliency_params(self, params: dict) -> None:
        """Replace manager parameters inside the shared publication boundary."""
        self.saliency_params = params

    # --- State Queries ---

    def capture_training_read_boundary(self) -> TrainingReadBoundary:
        """Capture trainer identity and generation under the lifecycle lock."""
        with self._training_pipeline_lock:
            return self._capture_training_read_boundary_locked()

    @contextmanager
    def training_snapshot_read(self) -> Iterator[None]:
        """Capture one view in the same lock order as result publication.

        Identity and saliency publication precede the trainer tracker. Status
        getters re-enter these manager locks while assembling the view; no
        callback or worker join runs inside this read scope. Active training
        mutations touch only trainer/holder/record state, so their completion
        needs neither manager lock while the tracker waits briefly. Untracked
        or long-busy trainers still require optimistic boundary verification.
        """
        with self._training_pipeline_lock, self._saliency_job_lock:
            trainer = self.trainer
            read = getattr(type(trainer), "state_snapshot_read", None)
            if callable(read):
                snapshot_read = cast(
                    Callable[[Any], AbstractContextManager[None]], read
                )
                with snapshot_read(trainer):
                    yield
            else:
                yield

    def capture_pipeline_mutation_boundary(
        self,
    ) -> TrainingPipelineMutationBoundary:
        """Capture all training truth that a pipeline commit must preserve."""
        with self._training_pipeline_lock, self._saliency_job_lock:
            return self._capture_pipeline_mutation_boundary_locked()

    def capture_startup_rollback_snapshot(self) -> TrainingStartupRollbackSnapshot:
        """Retain one quiescent trainer, its results, and saliency lifecycle."""
        with self._training_pipeline_lock, self._saliency_job_lock:
            boundary = self._capture_pipeline_mutation_boundary_locked()
            trainer = self.trainer
            if (
                not boundary.read_boundary.stable
                or boundary.saliency_work_active
                or boundary.training_work_active
                or (trainer is not None and not boundary.terminal_outcome.is_quiescent)
            ):
                raise StaleTrainingPipelineMutationError
            trainer_snapshot = None
            if trainer is not None:
                capture = getattr(trainer, "capture_startup_snapshot", None)
                if not callable(capture):
                    raise RuntimeError(
                        "Trainer does not support startup rollback snapshots"
                    )
                # The trainer snapshot retains holder and evaluation-record
                # identities, including completed saliency results.
                trainer_snapshot = capture()
            return TrainingStartupRollbackSnapshot(
                trainer=trainer,
                trainer_startup_snapshot=trainer_snapshot,
                saliency_status=boundary.saliency_status,
                saliency_request_sequence=self._saliency_request_sequence,
                saliency_cancellation_epoch=self._saliency_cancellation_epoch,
            )

    def restore_startup_rollback_snapshot(
        self,
        snapshot: TrainingStartupRollbackSnapshot,
    ) -> None:
        """Clean failed startup state before atomically restoring prior truth."""
        if not isinstance(snapshot, TrainingStartupRollbackSnapshot):
            raise TypeError("snapshot must be a TrainingStartupRollbackSnapshot")
        with self._training_pipeline_lock, self._saliency_job_lock:
            self._require_training_operation_idle_locked()
            if self._has_active_saliency_work_locked():
                raise StaleTrainingPipelineMutationError
            current = self.trainer
            lease = self._begin_training_operation_locked()

        try:
            if current is not None:
                clean = getattr(current, "clean", None)
                if not callable(clean):
                    raise RuntimeError(
                        "Failed startup trainer does not support cleanup"
                    )
                clean(force_update=True)

            trainer = snapshot.trainer
            if trainer is not None and snapshot.trainer_startup_snapshot is not None:
                restore = getattr(trainer, "restore_startup_snapshot", None)
                if not callable(restore):
                    raise RuntimeError(
                        "Trainer does not support startup rollback snapshots"
                    )
                restore(snapshot.trainer_startup_snapshot)

            with self._training_pipeline_lock, self._saliency_job_lock:
                self._require_operation_current_locked(lease)
                if self._has_active_saliency_work_locked():
                    raise StaleTrainingPipelineMutationError
                self.trainer = cast(Any, trainer)
                self._saliency_request_sequence = snapshot.saliency_request_sequence
                self._saliency_cancellation_epoch = snapshot.saliency_cancellation_epoch
                self._post_training_saliency_status = snapshot.saliency_status
        finally:
            with self._training_pipeline_lock:
                self._finish_training_operation_locked(lease)

    def _capture_pipeline_mutation_boundary_locked(
        self,
    ) -> TrainingPipelineMutationBoundary:
        outcome = read_training_terminal_outcome(self.trainer)
        worker_exiting = outcome.is_terminal and self.is_training()
        return TrainingPipelineMutationBoundary(
            read_boundary=self._capture_training_read_boundary_locked(),
            terminal_outcome=outcome,
            saliency_status=self._post_training_saliency_status,
            saliency_work_active=self._has_active_saliency_work_locked(),
            training_work_active=self._training_operation_owner is not None
            or worker_exiting,
        )

    def _require_training_operation_idle_locked(self) -> None:
        if self._training_operation_owner is not None:
            raise RuntimeError(
                "Another training lifecycle operation is still in progress"
            )

    def _begin_training_operation_locked(
        self,
        admission: _TrainingStartAdmission | None = None,
    ) -> _TrainingPipelineOperationLease:
        self._require_training_operation_idle_locked()
        lease = _TrainingPipelineOperationLease(self.trainer, admission)
        self._training_operation_owner = lease
        return lease

    def _training_operation_is_current_locked(
        self,
        lease: _TrainingPipelineOperationLease,
    ) -> bool:
        return self._training_operation_owner is lease and self.trainer is lease.trainer

    def _require_operation_current_locked(
        self,
        lease: _TrainingPipelineOperationLease,
        error: type[Exception] = StaleTrainingPipelineMutationError,
    ) -> None:
        if not self._training_operation_is_current_locked(lease):
            raise error

    def _finish_training_operation_locked(
        self,
        lease: _TrainingPipelineOperationLease,
    ) -> None:
        if self._training_operation_owner is lease:
            self._training_operation_owner = None
        if lease.admission is not None:
            lease.admission.complete.set()

    def _capture_training_read_boundary_locked(self) -> TrainingReadBoundary:
        trainer = self.trainer
        if trainer is None:
            return TrainingReadBoundary.no_trainer()
        token_getter = getattr(type(trainer), "get_state_snapshot_token", None)
        identity_getter = getattr(type(trainer), "get_state_snapshot_identity", None)
        if not callable(token_getter) or not callable(identity_getter):
            return self._untracked_training_boundary(trainer)
        try:
            token = token_getter(trainer)
            identity = identity_getter(trainer)
        except Exception:
            return self._untracked_training_boundary(trainer)
        if (
            not isinstance(token, TrainingStateToken)
            or not isinstance(identity, str)
            or not identity.strip()
        ):
            return self._untracked_training_boundary(trainer)
        return TrainingReadBoundary(identity.strip(), token)

    @staticmethod
    def _untracked_training_boundary(trainer: object) -> TrainingReadBoundary:
        return TrainingReadBoundary(
            trainer_identity=(
                f"untracked:{type(trainer).__module__}.{type(trainer).__qualname__}"
            ),
            token=TrainingStateToken(generation=0, stable=False),
        )

    def has_active_saliency_work(self) -> bool:
        """Return whether a saliency request, worker, or cleanup still owns work."""
        with self._saliency_job_lock:
            return self._has_active_saliency_work_locked()

    def _has_active_saliency_work_locked(self) -> bool:
        return bool(
            self._saliency_request_cleanup_events
            or self._saliency_worker is not None
            or self._post_training_saliency_status.phase
            in {
                PostTrainingSaliencyPhase.PENDING,
                PostTrainingSaliencyPhase.RUNNING,
            }
        )

    def retire_trainer_if_current(
        self,
        expected: TrainingPipelineMutationBoundary,
    ) -> bool:
        """Compare-and-retire one stable trainer after speculative data work."""
        return self.commit_pipeline_replacement(expected, publish=lambda: None)

    def commit_pipeline_replacement(
        self,
        expected: TrainingPipelineMutationBoundary,
        *,
        publish: Callable[[], None],
    ) -> bool:
        """Publish data and fence trainer retirement under one lifecycle lease."""
        if not isinstance(expected, TrainingPipelineMutationBoundary):
            raise TypeError("expected must be a TrainingPipelineMutationBoundary")
        if not callable(publish):
            raise TypeError("publish must be callable")
        with self._training_pipeline_lock:
            with self._saliency_job_lock:
                current = self._capture_pipeline_mutation_boundary_locked()
            if current != expected:
                raise StaleTrainingPipelineMutationError
            if (
                not current.read_boundary.stable
                or current.saliency_work_active
                or current.training_work_active
                or (
                    current.read_boundary.trainer_identity is not None
                    and not current.terminal_outcome.is_quiescent
                )
            ):
                raise StaleTrainingPipelineMutationError
            trainer = self.trainer
            lease = self._begin_training_operation_locked()
            try:
                publish()
            except BaseException:
                self._finish_training_operation_locked(lease)
                raise
        self._replace_trainer_with_lease(
            trainer=trainer,
            replacement=None,
            lease=lease,
            force_update=True,
        )
        return trainer is not None

    def has_trainer(self) -> bool:
        """Return whether a trainer is configured."""
        with self._training_pipeline_lock:
            return self.trainer is not None

    # --- Cleanup ---

    def clean_trainer(self, force_update: bool = True) -> None:
        """Clean the trainer.

        Args:
            force_update: If ``False``, raises when a trainer exists.

        """
        with self._training_pipeline_lock:
            trainer = self.trainer
            if not force_update and trainer is not None:
                raise ValueError(
                    "This step has already been done, "
                    "all following data will be removed if you reset this step.\n"
                    "Please clean_trainer first.",
                )
            lease = self._begin_training_operation_locked()
        self._replace_trainer_with_lease(
            trainer=trainer,
            replacement=None,
            lease=lease,
            force_update=force_update,
        )

    def _replace_trainer_with_lease(
        self,
        *,
        trainer: Trainer | None,
        replacement: Trainer | None,
        lease: _TrainingPipelineOperationLease,
        force_update: bool,
    ) -> None:
        """Clean outside the manager lock, then compare-and-publish replacement."""
        try:
            self._cancel_post_training_saliency(wait=True)
            if trainer is not None:
                force_running_cleanup = force_update and trainer.is_running()
                trainer.clean(force_update=force_running_cleanup)
            with self._training_pipeline_lock:
                self._require_operation_current_locked(lease)
                self.trainer = replacement
                self._retire_post_training_saliency_status()
        finally:
            with self._training_pipeline_lock:
                self._finish_training_operation_locked(lease)
