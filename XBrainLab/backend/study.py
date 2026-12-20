"""Study module providing the central state container for an XBrainLab experiment."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from itertools import count
from threading import Lock, RLock, Thread
from typing import TYPE_CHECKING
from weakref import ReferenceType

from .application.saliency_state import VisualizationStateService
from .data_manager import DataManager
from .dataset.state import DatasetStateService
from .preprocessor.state import PreprocessStateService
from .training.lifecycle import TrainingStateService
from .training.manager import TrainingManager
from .utils.check import validate_type
from .utils.logger import logger

if TYPE_CHECKING:
    from .application.service import ApplicationService
    from .application.study_session import _StudySession
    from .dataset.dataset import Dataset
    from .dataset.epochs import Epochs
    from .dataset.recording import Raw
    from .splitting.allocation import DatasetGenerator
    from .splitting.config import DataSplittingConfig
    from .training.option import TrainingOption
    from .training.trainer import Trainer


class Study:
    """One analysis workspace shared by the GUI, Assistant and Python session.

    DataManager owns recordings, epochs and splits. TrainingManager owns model
    configuration and training work. Study coordinates changes that invalidate
    both, and holds the per-workspace locks and application runtime reference.
    """

    def __init__(self) -> None:
        # A write spans unlocked preparation and publication, even across services.
        self._application_writer = Lock()
        self._application_command_lock = RLock()
        self._application_mutating = False
        self._publication_deferred = False
        # Close and startup serialize here. Worker waits run outside both locks.
        self._training_startup_lock = Lock()
        self._application_writer_thread: Thread | None = None
        self.data_manager = DataManager()
        self.training_manager = TrainingManager()
        self.dataset_state_service = DatasetStateService(self)
        self.training_state_service = TrainingStateService(self)
        self.preprocess_state_service = PreprocessStateService(self)
        self.visualization_state_service = VisualizationStateService(
            self.training_manager
        )

        self._application_service: ApplicationService | None = None
        self._application_service_lock = RLock()
        self._application_session: ReferenceType[_StudySession] | None = None
        # Confirmations can outlive a service. Never reuse a generation when
        # the same Study opens a replacement service.
        self._application_view_generations = count(1)

        logger.info("Study initialized (with DataManager + TrainingManager)")

    @contextmanager
    def _defer_publication(self, *, mutating: bool = False) -> Iterator[None]:
        """Under the command lock, nested reads inherit the outer write fence."""
        previous = self._application_mutating, self._publication_deferred
        self._application_mutating |= mutating
        self._publication_deferred = True
        try:
            yield
        finally:
            self._application_mutating, self._publication_deferred = previous

    @property
    def loaded_data_list(self) -> list[Raw]:
        return self.data_manager.loaded_data_list

    @property
    def preprocessed_data_list(self) -> list[Raw]:
        return self.data_manager.preprocessed_data_list

    @property
    def epoch_data(self) -> Epochs | None:
        return self.data_manager.epoch_data

    @property
    def datasets(self) -> list[Dataset]:
        return self.data_manager.datasets

    @property
    def dataset_generator(self) -> DatasetGenerator | None:
        return self.data_manager.dataset_generator

    @property
    def training_option(self) -> TrainingOption | None:
        return self.training_manager.training_option

    @property
    def trainer(self) -> Trainer | None:
        return self.training_manager.trainer

    def set_loaded_data_list(
        self,
        loaded_data_list: list[Raw],
        force_update: bool = False,
    ) -> None:
        """Release old training work only after the replacement EEG is valid."""

        def release_training() -> None:
            if (
                self.training_manager.has_trainer()
                or self.training_manager.has_active_saliency_work()
            ):
                self.clean_trainer(force_update=force_update)

        self.data_manager.set_loaded_data_list(
            loaded_data_list,
            force_update,
            before_publish=release_training,
        )

    def set_preprocessed_data_list(
        self,
        preprocessed_data_list: list[Raw],
        force_update: bool = False,
    ) -> None:
        """Set preprocessed data list in DataManager."""
        self.data_manager.set_preprocessed_data_list(
            preprocessed_data_list,
            force_update,
        )

    def reset_preprocess(self, force_update=False) -> None:
        """Reset preprocessing via DataManager."""
        self.data_manager.reset_preprocess(force_update)

    def get_datasets_generator(self, config: DataSplittingConfig) -> DatasetGenerator:
        """Create a dataset generator based on current epoch data.

        Args:
            config: Data splitting configuration.

        Returns:
            A dataset generator ready to produce train/val/test splits.

        Raises:
            ValueError: If no epoch data is available.

        """
        from .splitting.allocation import DatasetGenerator  # noqa: PLC0415
        from .splitting.config import DataSplittingConfig  # noqa: PLC0415

        if not self.epoch_data:
            raise ValueError("No valid epoch data is generated")
        validate_type(config, DataSplittingConfig, "config")
        return DatasetGenerator(self.epoch_data, config)

    def generate_plan(self, force_update: bool = False, append: bool = False) -> None:
        """Generate training plan via TrainingManager.

        Args:
            force_update: Whether to clear existing plan.
            append: Whether to append to existing plan.

        """
        self.training_manager.generate_plan(
            self.datasets,
            force_update=force_update,
            append=append,
        )

    def train(self, interact: bool = False) -> None:
        """Start training process via TrainingManager."""
        self.training_manager.train(interact=interact)

    def stop_training(self, wait_timeout: float | None = None) -> bool:
        """Stop training execution via TrainingManager."""
        return self.training_manager.stop_training(wait_timeout=wait_timeout)

    def is_training(self) -> bool:
        """Return whether training is currently running."""
        return self.training_manager.is_training()

    def set_channels(self, chs: list[str], positions: list[tuple]) -> None:
        """Set channels and positions for visualization."""
        if not self.epoch_data:
            raise ValueError("No valid epoch data is generated")
        current_channels = list(self.epoch_data.get_channel_names())
        changes_channel_identity = list(chs) != current_channels
        downstream_exists = bool(self.datasets) or self.trainer is not None
        if changes_channel_identity and downstream_exists:
            raise ValueError(
                "Change the montage channel subset or order before generating "
                "datasets or starting training. Existing model inputs and "
                "saliency must keep their original channel identity."
            )
        self.epoch_data.set_channels(chs, positions)

    # --- Clean Workflow ---
    # Study extends DataManager's cleaning by adding trainer awareness.

    def lock_dataset(self) -> None:
        """Lock dataset via DataManager."""
        self.data_manager.lock_dataset()

    def is_locked(self) -> bool:
        """Check if dataset is locked via DataManager."""
        return self.data_manager.dataset_locked

    def clean_raw_data(self, force_update: bool = True) -> None:
        """Clean raw data and all downstream state including trainer."""
        if not force_update:
            self.data_manager.require_empty_raw_data()
        self.clean_trainer(force_update=force_update)
        self.data_manager.clean_raw_data(force_update=True)

    def clean_datasets(self, force_update: bool = True) -> None:
        """Clean datasets and trainer."""
        if not force_update:
            self.data_manager.require_empty_datasets()
        self.clean_trainer(force_update=force_update)
        self.data_manager.clean_datasets(force_update=True)

    def clean_trainer(self, force_update: bool = True) -> None:
        """Clean the trainer via TrainingManager."""
        self.training_manager.clean_trainer(force_update=force_update)
