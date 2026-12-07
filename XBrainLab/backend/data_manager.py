"""Data lifecycle management for loading, preprocessing, epoching, and datasets."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .utils.check import validate_list_type
from .utils.logger import logger

if TYPE_CHECKING:
    from .dataset.dataset import Dataset
    from .dataset.epochs import Epochs
    from .dataset.recording import Raw
    from .splitting.allocation import DatasetGenerator


class DataManager:
    """Manages the data lifecycle for loading, preprocessing, epoching, and datasets.

    Extracted from the monolithic Study class (Reference: BR01).

    Attributes:
        loaded_data_list: List of loaded raw data objects.
        preprocessed_data_list: List of preprocessed raw data objects.
        epoch_data: Epoch data generated from preprocessed data, or None.
        datasets: List of generated dataset objects.
        dataset_generator: Dataset generator instance, or None.
        dataset_locked: Whether the dataset is locked for modification.
        backup_loaded_data_list: Backup of loaded data for undo, or None.

    """

    def __init__(self):
        # Data States
        self.loaded_data_list: list[Raw] = []
        self.preprocessed_data_list: list[Raw] = []
        self.epoch_data: Epochs | None = None

        # Generation
        self.datasets: list[Dataset] = []
        self.dataset_generator: DatasetGenerator | None = None

        # Locking & Backup
        self.dataset_locked = False
        self.backup_loaded_data_list: list[Raw] | None = None

    def set_loaded_data_list(
        self,
        loaded_data_list: list[Raw],
        force_update: bool = False,
        *,
        before_publish: Callable[[], None] | None = None,
    ) -> None:
        """Validate replacement EEG before releasing associated training results."""
        from .dataset.recording import Raw  # noqa: PLC0415

        validate_list_type(loaded_data_list, Raw, "loaded_data_list")
        if not force_update:
            self.require_empty_raw_data()
        processed = list(loaded_data_list)
        epochs = self._assemble_epochs(processed)
        if before_publish is not None:
            before_publish()
        self._publish_preprocessed(processed, epochs)
        self.loaded_data_list = loaded_data_list
        self.backup_loaded_data_list = None
        self.unlock_dataset()
        logger.info("Loaded %s raw data files", len(loaded_data_list))

    @staticmethod
    def _assemble_epochs(rows: list[Raw]) -> Epochs | None:
        if not rows or any(row.is_raw() for row in rows):
            return None
        from .dataset.epochs import Epochs  # noqa: PLC0415

        return Epochs(rows)

    def _publish_preprocessed(self, rows: list[Raw], epochs: Epochs | None) -> None:
        self.clean_datasets(force_update=True)
        self.preprocessed_data_list = rows
        self.epoch_data = epochs
        logger.info("Set preprocessed data list with %s items", len(rows))

    def set_preprocessed_data_list(
        self,
        preprocessed_data_list: list[Raw],
        force_update: bool = False,
    ) -> None:
        from .dataset.recording import Raw  # noqa: PLC0415

        validate_list_type(preprocessed_data_list, Raw, "preprocessed_data_list")
        if not force_update:
            self.require_empty_datasets()
        epochs = self._assemble_epochs(preprocessed_data_list)
        self._publish_preprocessed(preprocessed_data_list, epochs)

    def reset_preprocess(self, force_update=False) -> None:
        """Reset preprocessing to the original loaded data state.

        Args:
            force_update (bool, optional): Whether to force update. Defaults to False.

        """
        source = self.backup_loaded_data_list or self.loaded_data_list
        if source:
            self.set_preprocessed_data_list(list(source), force_update)
        if self.backup_loaded_data_list:
            self.loaded_data_list = source
            self.backup_loaded_data_list = None
            self.unlock_dataset()
        logger.info("Reset preprocess to loaded data")

    # --- Datasets ---
    def set_datasets(self, datasets: list[Dataset], force_update: bool = False) -> None:
        """Set the generated datasets.

        Args:
            datasets (list[Dataset]): List of dataset objects.
            force_update (bool, optional): Whether to force update. Defaults to False.

        """
        from .dataset.dataset import Dataset  # noqa: PLC0415

        validate_list_type(datasets, Dataset, "datasets")
        self.clean_datasets(force_update=force_update)
        self.datasets = datasets
        logger.info("Set %s datasets for training", len(datasets))

    # --- Cleaning ---
    def has_raw_data(self) -> bool:
        """Return whether raw data (or downstream datasets) exist.

        Pure query — never raises.
        """
        return bool(self.loaded_data_list) or self.has_datasets()

    def has_datasets(self) -> bool:
        """Return whether generated datasets exist.

        Pure query — never raises.
        """
        return bool(self.datasets)

    def require_empty_raw_data(self) -> None:
        """Raise if raw data or datasets exist (interactive guard)."""
        if self.has_raw_data():
            raise ValueError("This step has already been done… clean_raw_data first.")

    def require_empty_datasets(self) -> None:
        """Raise if datasets exist (interactive guard)."""
        if self.has_datasets():
            raise ValueError("This step has already been done… clean_datasets first.")

    def clean_raw_data(self, force_update: bool = True) -> None:
        """Clear all raw, preprocessed, and epoch data.

        Args:
            force_update: If ``False``, raises when data already exists.

        """
        if not force_update:
            self.require_empty_raw_data()
        self.clean_datasets(force_update=force_update)
        self.loaded_data_list = []
        self.backup_loaded_data_list = None
        self.preprocessed_data_list = []
        self.epoch_data = None
        self.unlock_dataset()
        logger.info("Cleared raw data and downstream data")

    def clean_datasets(self, force_update: bool = True) -> None:
        """Clear generated datasets.

        Args:
            force_update: If ``False``, raises when datasets already exist.

        """
        if not force_update:
            self.require_empty_datasets()
        self.datasets = []
        self.dataset_generator = None

    # --- Locking ---
    def lock_dataset(self) -> None:
        """Lock the dataset to prevent modification."""
        self.dataset_locked = True
        logger.info("Dataset locked")

    def unlock_dataset(self) -> None:
        """Unlock the dataset to allow modification."""
        self.dataset_locked = False
        logger.info("Dataset unlocked")

    def is_locked(self) -> bool:
        """Check if the dataset is locked.

        Returns:
            bool: True if locked, False otherwise.

        """
        return self.dataset_locked
