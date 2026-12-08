"""Transactional snapshots for active EEG pipeline mutations."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Any

from XBrainLab.backend.training.state import TrainingPipelineMutationBoundary

from .errors import ApplicationError, map_exception
from .training_runtime import (
    StudyTrainingRuntime,
    TrainingPipelineMutationPort,
    is_stale_pipeline_boundary_error,
)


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


@dataclass(frozen=True, slots=True)
class PipelineStateIdentity:
    """Object identity boundary for one captured EEG pipeline state."""

    loaded_data: tuple[int, ...]
    backup_loaded_data: tuple[int, ...] | None
    preprocessed_data: tuple[int, ...]
    epoch_data: int | None
    datasets: tuple[int, ...]
    dataset_generator: int | None
    dataset_locked: bool

    @classmethod
    def from_snapshot(cls, snapshot: PipelineStateSnapshot) -> PipelineStateIdentity:
        return cls(
            loaded_data=tuple(id(item) for item in snapshot.loaded_data),
            backup_loaded_data=(
                None
                if snapshot.backup_loaded_data is None
                else tuple(id(item) for item in snapshot.backup_loaded_data)
            ),
            preprocessed_data=tuple(id(item) for item in snapshot.preprocessed_data),
            epoch_data=None if snapshot.epoch_data is None else id(snapshot.epoch_data),
            datasets=tuple(id(item) for item in snapshot.datasets),
            dataset_generator=(
                None
                if snapshot.dataset_generator is None
                else id(snapshot.dataset_generator)
            ),
            dataset_locked=snapshot.dataset_locked,
        )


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
        study: Any,
        *,
        training_runtime: TrainingPipelineMutationPort | None = None,
    ) -> None:
        self._study = study
        self._training_runtime = training_runtime or StudyTrainingRuntime(study)

    def capture(self) -> PipelineStateSnapshot:
        data_manager = self._study.data_manager
        backup = getattr(data_manager, "backup_loaded_data_list", None)
        epoch_data = getattr(data_manager, "epoch_data", None)

        return PipelineStateSnapshot(
            loaded_data=tuple(getattr(data_manager, "loaded_data_list", []) or []),
            backup_loaded_data=None if backup is None else tuple(backup),
            preprocessed_data=tuple(
                getattr(data_manager, "preprocessed_data_list", []) or []
            ),
            epoch_data=epoch_data,
            datasets=tuple(getattr(data_manager, "datasets", []) or []),
            dataset_generator=getattr(data_manager, "dataset_generator", None),
            dataset_locked=bool(getattr(data_manager, "dataset_locked", False)),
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

    def publish_dataset_candidate(
        self,
        snapshot: DatasetPublicationSnapshot,
    ) -> None:
        """Publish the prepared split for its original epoch data."""
        data_manager = self._study.data_manager
        if getattr(data_manager, "epoch_data", None) is not snapshot.epoch_data:
            raise RuntimeError(
                "Epoch data changed before the prepared dataset split was published."
            )
        data_manager.set_datasets(list(snapshot.datasets), force_update=True)
        data_manager.dataset_generator = snapshot.dataset_generator
        data_manager.dataset_locked = snapshot.dataset_locked

    def capture_dataset_publication(self) -> DatasetPublicationSnapshot:
        """Capture dataset identities without copying epochs, masks, or history."""
        data_manager = self._study.data_manager
        epoch_data = getattr(data_manager, "epoch_data", None)

        return DatasetPublicationSnapshot(
            datasets=tuple(getattr(data_manager, "datasets", []) or []),
            dataset_generator=getattr(data_manager, "dataset_generator", None),
            dataset_locked=bool(getattr(data_manager, "dataset_locked", False)),
            epoch_data=epoch_data,
        )

    def restore_dataset_publication(
        self,
        snapshot: DatasetPublicationSnapshot,
    ) -> None:
        """Restore one failed dataset publish while leaving epochs untouched."""
        data_manager = self._study.data_manager
        if getattr(data_manager, "epoch_data", None) is not snapshot.epoch_data:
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

    def commit_pipeline_replacement(
        self,
        expected: TrainingPipelineMutationBoundary,
        *,
        publish: Callable[[], None],
        training_snapshot: Any,
        pipeline_snapshot: PipelineStateSnapshot,
        restore_session: Callable[[], None] | None = None,
    ) -> bool:
        """Publish a prepared replacement, restoring captured owners on failure."""
        try:
            return self._training_runtime.commit_pipeline_replacement(
                expected,
                publish=publish,
            )
        except BaseException as exc:
            if is_stale_pipeline_boundary_error(exc):
                raise  # The newer generation owns the state now.
            restores: list[Callable[[], None]] = [
                partial(self.restore_training_startup_snapshot, training_snapshot)
            ]
            if restore_session is not None:
                restores.append(restore_session)
            restores.append(partial(self.restore, pipeline_snapshot))
            if not isinstance(exc, Exception):
                for restore in restores:
                    with suppress(BaseException):
                        restore()
                raise

            errors = []
            for restore in restores:
                try:
                    restore()
                except Exception as rollback_exc:
                    errors.append(map_exception(rollback_exc).message)
            if errors:
                mapped = map_exception(exc)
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
                ) from exc
            raise
