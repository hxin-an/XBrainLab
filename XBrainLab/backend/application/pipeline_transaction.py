"""Transactional snapshots for active EEG pipeline mutations."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from XBrainLab.backend.training.state import TrainingPipelineMutationBoundary
from XBrainLab.backend.utils.logger import logger

from .errors import ApplicationError, map_exception
from .training_runtime import (
    StudyTrainingRuntime,
    TrainingPipelineMutationPort,
    is_stale_pipeline_boundary_error,
)

if TYPE_CHECKING:
    from XBrainLab.backend.study import Study


def restore_after_failure(cause: BaseException, *restores: Callable[[], None]) -> None:
    """Try every owner in order. Never hide cancellation or the primary error."""
    if not isinstance(cause, Exception):
        for restore in restores:
            with suppress(BaseException):
                restore()
        return

    errors = []
    for restore in restores:
        try:
            restore()
        except Exception as exc:
            logger.error("Failed to restore pipeline state.", exc_info=True)
            errors.append(map_exception(exc).message)
    if errors:
        mapped = map_exception(cause)
        raise ApplicationError(
            message=mapped.message,
            error_type=mapped.error_type,
            recoverable=mapped.recoverable,
            diagnostics={
                **mapped.diagnostics,
                "state_preserved": False,
                "rollback_failed": True,
                "rollback_errors": errors,
            },
        ) from cause


@dataclass(frozen=True)
class PipelineStateSnapshot:
    """Data references needed to restore a failed speculative pipeline mutation."""

    loaded_data: tuple[Any, ...]
    backup_loaded_data: tuple[Any, ...] | None
    preprocessed_data: tuple[Any, ...]
    epoch_data: Any | None
    datasets: tuple[Any, ...]
    dataset_generator: Any | None
    dataset_locked: bool

    def matches(self, other: PipelineStateSnapshot) -> bool:
        """Compare holders in order without invoking EEG or array equality."""
        return (
            self.epoch_data is other.epoch_data
            and self.dataset_generator is other.dataset_generator
            and self.dataset_locked == other.dataset_locked
            and _same_objects(self.loaded_data, other.loaded_data)
            and _same_objects(self.backup_loaded_data, other.backup_loaded_data)
            and _same_objects(self.preprocessed_data, other.preprocessed_data)
            and _same_objects(self.datasets, other.datasets)
        )


def _same_objects(left: tuple[Any, ...] | None, right: tuple[Any, ...] | None) -> bool:
    if left is None or right is None:
        return left is right
    return len(left) == len(right) and all(
        a is b for a, b in zip(left, right, strict=True)
    )


@dataclass(frozen=True, slots=True)
class PipelineReplacement:
    """Training lease and rollback inputs from the same admission."""

    boundary: TrainingPipelineMutationBoundary
    training_snapshot: Any
    pipeline: PipelineStateSnapshot


@dataclass(frozen=True)
class DatasetPublicationSnapshot:
    """Bounded references required to restore one dataset publication."""

    datasets: tuple[Any, ...]
    dataset_generator: Any | None
    dataset_locked: bool
    epoch_data: Any | None


class PipelineStateTransaction:
    """Coordinate data rollback with typed training-runtime invalidation."""

    def __init__(
        self,
        study: Study,
        *,
        training_runtime: TrainingPipelineMutationPort | None = None,
    ) -> None:
        self._study = study
        self._training_runtime = training_runtime or StudyTrainingRuntime(study)

    def capture(self) -> PipelineStateSnapshot:
        data_manager = self._study.data_manager
        backup = data_manager.backup_loaded_data_list
        epoch_data = data_manager.epoch_data

        return PipelineStateSnapshot(
            loaded_data=tuple(data_manager.loaded_data_list),
            backup_loaded_data=None if backup is None else tuple(backup),
            preprocessed_data=tuple(data_manager.preprocessed_data_list),
            epoch_data=epoch_data,
            datasets=tuple(data_manager.datasets),
            dataset_generator=data_manager.dataset_generator,
            dataset_locked=data_manager.dataset_locked,
        )

    def restore(self, snapshot: PipelineStateSnapshot) -> None:
        """Restore previously captured data without rewriting training runtime."""
        data_manager = self._study.data_manager
        data_manager.loaded_data_list = list(snapshot.loaded_data)
        data_manager.backup_loaded_data_list = (
            None
            if snapshot.backup_loaded_data is None
            else list(snapshot.backup_loaded_data)
        )
        data_manager.preprocessed_data_list = list(snapshot.preprocessed_data)
        data_manager.epoch_data = snapshot.epoch_data
        data_manager.datasets = list(snapshot.datasets)
        data_manager.dataset_generator = snapshot.dataset_generator
        data_manager.dataset_locked = snapshot.dataset_locked

    @contextmanager
    def transfer_from(
        self,
        source: PipelineStateTransaction,
        *,
        adopt_split: Callable[[], None] | None,
    ) -> Iterator[None]:
        """Move recordings between two reserved studies until publication succeeds."""
        previous = self.capture()
        staged = source.capture()
        try:
            self.restore(staged)
            # Validate both owners against the same epochs before releasing the source.
            if adopt_split is not None:
                adopt_split()
            source._study.data_manager.clean_raw_data()
            yield
        except BaseException as exc:
            restore_after_failure(
                exc, partial(source.restore, staged), partial(self.restore, previous)
            )
            raise

    def publish_dataset_candidate(
        self,
        snapshot: DatasetPublicationSnapshot,
    ) -> None:
        """Publish the prepared split for its original epoch data."""
        data_manager = self._study.data_manager
        if data_manager.epoch_data is not snapshot.epoch_data:
            raise RuntimeError(
                "Epoch data changed before the prepared dataset split was published."
            )
        data_manager.set_datasets(list(snapshot.datasets), force_update=True)
        data_manager.dataset_generator = snapshot.dataset_generator
        data_manager.dataset_locked = snapshot.dataset_locked

    def capture_dataset_publication(self) -> DatasetPublicationSnapshot:
        """Capture dataset identities without copying epochs, masks, or history."""
        data_manager = self._study.data_manager
        epoch_data = data_manager.epoch_data

        return DatasetPublicationSnapshot(
            datasets=tuple(data_manager.datasets),
            dataset_generator=data_manager.dataset_generator,
            dataset_locked=data_manager.dataset_locked,
            epoch_data=epoch_data,
        )

    def restore_dataset_publication(
        self,
        snapshot: DatasetPublicationSnapshot,
    ) -> None:
        """Restore one failed dataset publish while leaving epochs untouched."""
        data_manager = self._study.data_manager
        if data_manager.epoch_data is not snapshot.epoch_data:
            raise RuntimeError(
                "Epoch data changed before dataset publication could be restored."
            )
        data_manager.datasets = list(snapshot.datasets)
        data_manager.dataset_generator = snapshot.dataset_generator
        data_manager.dataset_locked = snapshot.dataset_locked

    def commit_dataset_replacement(
        self,
        candidate: DatasetPublicationSnapshot,
        *,
        expected: TrainingPipelineMutationBoundary,
    ) -> bool:
        """Publish datasets and retire dependent training under one runtime lease."""
        return self._training_runtime.commit_pipeline_replacement(
            expected,
            publish=lambda: self.publish_dataset_candidate(candidate),
        )

    def capture_training_startup_snapshot(self) -> Any:
        """Capture complete quiescent training truth through the runtime port."""
        return self._training_runtime.capture_startup_rollback_snapshot()

    def restore_training_startup_snapshot(self, snapshot: Any) -> None:
        """Restore complete training truth after a failed dataset commit."""
        self._training_runtime.restore_startup_rollback_snapshot(snapshot)

    def begin_raw_replacement(self) -> TrainingPipelineMutationBoundary:
        """Capture a typed boundary that requires no trainer."""
        return self._training_runtime.begin_raw_replacement()

    def begin_downstream_replacement(self) -> TrainingPipelineMutationBoundary:
        """Capture a typed boundary for dataset/preprocess replacement."""
        return self._training_runtime.begin_downstream_replacement()

    def commit_pipeline_invalidation(
        self,
        expected: TrainingPipelineMutationBoundary,
    ) -> bool:
        """Compare-and-retire training truth after data mutation succeeds."""
        return self._training_runtime.commit_pipeline_invalidation(expected)

    def capture_replacement(self, *, replace_raw: bool) -> PipelineReplacement:
        boundary = (
            self.begin_raw_replacement()
            if replace_raw
            else self.begin_downstream_replacement()
        )
        return PipelineReplacement(
            boundary, self.capture_training_startup_snapshot(), self.capture()
        )

    def commit_pipeline_replacement(
        self,
        replacement: PipelineReplacement,
        *,
        publish: Callable[[], None],
        restore_session: Callable[[], None] | None = None,
    ) -> bool:
        """Publish a prepared replacement, restoring captured owners on failure."""
        try:
            return self._training_runtime.commit_pipeline_replacement(
                replacement.boundary,
                publish=publish,
            )
        except BaseException as exc:
            if is_stale_pipeline_boundary_error(exc):
                raise  # The newer generation owns the state now.
            restores: list[Callable[[], None]] = [
                partial(
                    self.restore_training_startup_snapshot,
                    replacement.training_snapshot,
                )
            ]
            if restore_session is not None:
                restores.append(restore_session)
            restores.append(partial(self.restore, replacement.pipeline))
            restore_after_failure(exc, *restores)
            raise
