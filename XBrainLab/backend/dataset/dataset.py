"""Dataset module for storing and managing split EEG data partitions."""

from __future__ import annotations

import numpy as np

from ..splitting.config import DataSplittingConfig
from ..utils import validate_type
from .epochs import Epochs


class Dataset:
    """Container for a single split dataset with train/val/test partitions.

    Manages boolean masks over epoch data to define train, validation, and test
    splits without duplicating the underlying data.

    Attributes:
        name: Human-readable name of the dataset.
        epoch_data: Epoch data that this dataset partitions.
        config: Splitting configuration used to create this dataset.
        remaining_mask: Boolean mask of trials not yet assigned to any split.
        train_mask: Boolean mask of trials assigned to the training set.
        val_mask: Boolean mask of trials assigned to the validation set.
        test_mask: Boolean mask of trials assigned to the test set.

    """

    def __init__(
        self,
        epoch_data: Epochs,
        config: DataSplittingConfig,
        *,
        scope: np.ndarray | None = None,
    ):
        """Initialize a Dataset with epoch data and splitting config.

        Args:
            epoch_data: Epoch data to be split.
            config: Splitting configuration defining how data is partitioned.
            scope: Boolean mask of the trials available to this fold.

        """
        validate_type(epoch_data, Epochs, "epoch_data")
        validate_type(config, DataSplittingConfig, "config")
        self.name = ""
        self.epoch_data = epoch_data
        self.config = config

        data_length = epoch_data.get_data_length()
        if scope is None:
            self.remaining_mask = np.ones(data_length, dtype=bool)
        else:
            if scope.dtype != np.bool_ or scope.shape != (data_length,):
                raise ValueError("Split scope must be a boolean mask over epochs")
            self.remaining_mask = scope.copy()

        self.train_mask = np.zeros(data_length, dtype=bool)
        self.val_mask = np.zeros(data_length, dtype=bool)
        self.test_mask = np.zeros(data_length, dtype=bool)
        self.cross_validation_cohort_id: str | None = None
        self._resource_fingerprint_revision = 0

    def get_epoch_data(self) -> Epochs:
        """Get the epoch data of the dataset."""
        return self.epoch_data

    def get_name(self) -> str:
        """Get the formatted name of the dataset."""
        return self.name

    def get_resource_fingerprint_revision(self) -> int:
        """Return the monotonic revision for training-admission freshness."""
        return int(getattr(self, "_resource_fingerprint_revision", 0))

    def _mark_resource_fingerprint_mutation(self) -> None:
        self._resource_fingerprint_revision = (
            self.get_resource_fingerprint_revision() + 1
        )

    def set_name(self, name: str):
        """Set the dataset name.

        Args:
            name: New name for the dataset.

        """
        self.name = name
        self._mark_resource_fingerprint_mutation()

    def set_cross_validation_cohort_id(self, cohort_id: str) -> None:
        """Bind this fold to one explicit cross-validation cohort."""
        validate_type(cohort_id, str, "cross_validation_cohort_id")
        if not cohort_id:
            raise ValueError("cross_validation_cohort_id must not be empty")
        self.cross_validation_cohort_id = cohort_id
        self._mark_resource_fingerprint_mutation()

    def _take_remaining(self, mask: np.ndarray) -> np.ndarray:
        """Consume only unassigned trials, without NumPy broadcasting across a fold."""
        mask = np.asarray(mask)
        if mask.dtype != np.bool_ or mask.shape != self.remaining_mask.shape:
            raise ValueError("Partition must be a boolean mask over epochs")
        selected = mask & self.remaining_mask
        self.remaining_mask[selected] = False
        self._mark_resource_fingerprint_mutation()
        return selected

    def set_test(self, mask: np.ndarray) -> None:
        self.test_mask = self._take_remaining(mask)

    def set_val(self, mask: np.ndarray) -> None:
        self.val_mask = self._take_remaining(mask)

    def set_remaining_to_train(self) -> None:
        """Set the remaining trials as training set."""
        self.train_mask |= self.remaining_mask
        self.remaining_mask.fill(False)
        self._mark_resource_fingerprint_mutation()

    def get_train_len(self) -> int:
        """Return the number of trials in training set."""
        return int(np.count_nonzero(self.train_mask))

    def get_val_len(self) -> int:
        """Return number of trials in validation set."""
        return int(np.count_nonzero(self.val_mask))

    def get_test_len(self) -> int:
        """Return number of trials in test set."""
        return int(np.count_nonzero(self.test_mask))
