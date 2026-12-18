"""Capture, validate and publish a batch of post-training attributions."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..exceptions import StaleSaliencyUpdateError
from ..utils.logger import logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..dataset.epochs import Epochs
    from .record import EvalRecord, TrainRecord
    from .state_tracker import TrainingStateTracker
    from .trainer import Trainer
    from .training_plan import TrainingPlanHolder

    FinishedRecords = list[tuple[TrainingPlanHolder, tuple[TrainRecord, ...]]]


@dataclass(frozen=True, slots=True)
class SaliencySource:
    """The primary metric and the actual attribution split can be different."""

    record: TrainRecord
    primary: EvalRecord
    split: str | None
    sidecar: EvalRecord | None

    def current(self) -> bool:
        if self.record.eval_record is not self.primary:
            return False
        return self.split is None or (
            self.record.get_evaluation_record_for_split(self.split) is self.sidecar
        )


@dataclass(frozen=True, slots=True)
class SaliencyUpdatePlan:
    """Stable record selection captured before expensive saliency computation."""

    holder: TrainingPlanHolder
    saliency_params: dict
    tracker: TrainingStateTracker | None
    tracker_generation: int | None
    records: tuple[SaliencySource, ...]

    def require_records(self) -> None:
        """Check identities even inside a mutation, where the generation is odd."""
        if self.holder._state_tracker is not self.tracker:
            raise StaleSaliencyUpdateError
        owned = {id(record) for record in self.holder.train_record_list}
        if any(
            id(source.record) not in owned or not source.current()
            for source in self.records
        ):
            raise StaleSaliencyUpdateError

    def require_current(self, should_cancel: Callable[[], bool] | None = None) -> None:
        if should_cancel is not None and should_cancel():
            raise StaleSaliencyUpdateError
        if self.tracker is not None:
            token = self.tracker.token()
            if not token.stable or token.generation != self.tracker_generation:
                raise StaleSaliencyUpdateError
        self.require_records()

    def evaluate_record(
        self,
        source: SaliencySource,
        epoch_data: Epochs,
        epoch_fingerprint: str | None,
        should_cancel: Callable[[], bool] | None,
    ) -> EvalRecord:
        """Evaluate the selected split and always release the temporary model."""
        # Querying training state must not initialize Captum or plotting libraries.
        from ..saliency import attribution  # noqa: PLC0415
        from .evaluator import Evaluator  # noqa: PLC0415

        train_record = source.record
        evaluation_split = source.split
        if evaluation_split is None:
            raise IncompleteSaliencyUpdateError("No usable evaluation split.")
        _, validation, test = self.holder.get_loader(train_record)
        expected = test if evaluation_split == "test" else validation
        target, target_loader = self.holder.get_eval_pair(
            train_record, validation, test if evaluation_split == "test" else None
        )
        try:
            self.require_current(should_cancel)
            if expected is None or target_loader is not expected:
                raise StaleSaliencyUpdateError
            if self.saliency_params:
                producer_identity = self.holder.build_saliency_producer_identity(
                    train_record,
                    evaluation_split=evaluation_split,
                    sealed_epoch_data_fingerprint=epoch_fingerprint,
                )
                eval_record = attribution.evaluate_with_saliency(
                    target,
                    target_loader,
                    self.saliency_params,
                    evaluation_split=evaluation_split,
                    should_cancel=should_cancel,
                )
                self.require_current(should_cancel)
                eval_record.bind_saliency_context(
                    epoch_data,
                    producer_identity=producer_identity,
                    _sealed_epoch_data_fingerprint=epoch_fingerprint,
                )
                recomputed_methods = attribution.selected_saliency_methods(
                    self.saliency_params
                )
                eval_record.retain_compatible_saliency_methods(
                    source.sidecar if source.sidecar is not None else source.primary,
                    recomputed_methods=recomputed_methods,
                )
            else:
                eval_record = Evaluator.evaluate(
                    target,
                    target_loader,
                    evaluation_split=evaluation_split,
                )
            self.require_current(should_cancel)
            return eval_record
        finally:
            self._release_evaluation_model(target, train_record)

    @staticmethod
    def _release_evaluation_model(target, train_record: TrainRecord) -> None:
        """Return temporary evaluation models to CPU after saliency computation."""
        if target is None or target is getattr(train_record, "model", None):
            return
        move_to_cpu = getattr(target, "cpu", None)
        if callable(move_to_cpu):
            try:
                move_to_cpu()
            except RuntimeError:
                logger.debug("Failed to move saliency model to CPU", exc_info=True)


@dataclass(frozen=True, slots=True)
class PreparedSaliencyUpdate:
    """Fully computed saliency state that is ready for atomic publication."""

    plan: SaliencyUpdatePlan
    eval_records: tuple[tuple[TrainRecord, EvalRecord, EvalRecord], ...]


class IncompleteSaliencyUpdateError(ValueError):
    """A requested run is missing, repeated or replaced in the result."""


def finished_records_by_holder(trainer: Trainer) -> FinishedRecords:
    """Select only finished runs, preserving both holder and repeat order."""
    selected = []
    for holder in trainer.get_training_plan_holders():
        records = tuple(record for record in holder.get_plans() if record.is_finished())
        if records:
            selected.append((holder, records))
    return selected


def compute_saliency_updates(
    trainer: Trainer | None,
    plans: list[SaliencyUpdatePlan],
    *,
    should_cancel: Callable[[], bool] | None = None,
) -> list[PreparedSaliencyUpdate]:
    """Compute one batch and recheck its selection outside publication locks."""
    if trainer is None:
        raise StaleSaliencyUpdateError
    # Folds may share the same EEG. Never reuse its digest across commands.
    fingerprints: dict[int, str] = {}
    updates = [
        plan.holder.compute_saliency_update(
            plan, should_cancel=should_cancel, epoch_data_fingerprints=fingerprints
        )
        for plan in plans
    ]
    captured = [
        (id(plan.holder), id(source.record))
        for plan in plans
        for source in plan.records
    ]
    current = [
        (id(holder), id(record))
        for holder, records in finished_records_by_holder(trainer)
        for record in records
    ]
    if current != captured:
        raise StaleSaliencyUpdateError
    return updates


def _complete_batch(
    updates: list[PreparedSaliencyUpdate], plans: list[SaliencyUpdatePlan] | None
) -> bool:
    if plans is None:
        plans = [update.plan for update in updates]
    if len(updates) != len(plans):
        return False
    seen = set()
    for update, plan in zip(updates, plans, strict=True):
        if update.plan is not plan or len(update.eval_records) != len(plan.records):
            return False
        for (record, previous, _), source in zip(
            update.eval_records, plan.records, strict=True
        ):
            if (
                record is not source.record
                or previous is not source.primary
                or id(record) in seen
            ):
                return False
            seen.add(id(record))
    return True


def _publication_scope(
    first: SaliencyUpdatePlan | None,
) -> AbstractContextManager[bool | None]:
    """Compare the shared generation at the last moment before publication."""
    if first is None:
        return nullcontext()
    if first.tracker is None:
        return first.holder._state_mutation()
    if first.tracker_generation is None:
        raise StaleSaliencyUpdateError
    return first.tracker.mutation_if_current(first.tracker_generation)


def publish_prepared_saliency_updates(
    updates: list[PreparedSaliencyUpdate],
    *,
    expected_plans: list[SaliencyUpdatePlan] | None = None,
    manager_params: dict | None = None,
    publish_manager_params: Callable[[dict], None] | None = None,
) -> None:
    """Publish prepared holder and manager state in one tracked mutation."""
    if not _complete_batch(updates, expected_plans):
        raise IncompleteSaliencyUpdateError(
            "Saliency unavailable: incomplete evaluation coverage."
        )
    manager_params_copy = dict(manager_params or {})
    first = updates[0].plan if updates else None
    if first is not None and any(
        update.plan.tracker is not first.tracker for update in updates
    ):
        raise RuntimeError("Saliency updates do not share one state tracker")

    holder_params = [dict(update.plan.saliency_params) for update in updates]
    for update in updates:
        update.plan.require_current()

    with _publication_scope(first) as current:
        if current is False:
            raise StaleSaliencyUpdateError
        for update in updates:
            update.plan.require_records()
        if publish_manager_params is not None:
            publish_manager_params(manager_params_copy)
        for update, params in zip(updates, holder_params, strict=True):
            update.plan.holder.saliency_params = params
            for record, _previous, evaluation in update.eval_records:
                record._replace_saliency_evaluation_record(evaluation)
