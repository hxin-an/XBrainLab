"""Data splitter module defining splitting configuration for dataset partitioning."""

from __future__ import annotations

from ..utils import validate_list_type, validate_type
from .options import SplitByType, SplitUnit, TrainingType, ValSplitByType

DEFAULT_SPLIT_SEED = 42


class DataSplitter:
    """Configuration for a single data splitting action.

    Encapsulates the split type, value, and unit for one splitting step
    (e.g. "split 20% of trials by session").

    Attributes:
        split_type: Type of splitting action (e.g. by session, trial, subject).
        value_var: String representation of the splitting value.
        split_unit: Unit of the splitting value (ratio, number, kfold).
        is_option: Whether this splitter is a real option or just a label.

    """

    def __init__(
        self,
        split_type: SplitByType | ValSplitByType,
        value_var: str | None = None,
        split_unit: SplitUnit | None = None,
        is_option: bool = True,
    ):
        """Initialize a DataSplitter.

        Args:
            split_type: Type of splitting action.
            value_var: String representation of the splitting value.
            split_unit: Unit of the splitting value.
            is_option: Whether this splitter is a real option or just a label.

        """
        validate_type(split_type, (SplitByType, ValSplitByType), "split_type")
        if split_unit:
            validate_type(split_unit, SplitUnit, "split_unit")
        self.is_option = is_option
        self.split_type = split_type
        self.value_var = value_var
        self.split_unit = split_unit

    def is_valid(self) -> bool:
        """Check whether the splitter's value matches its unit and constraints.

        Returns:
            True if the value is valid for the configured split unit.

        """
        if self.value_var is None or self.split_unit is None:
            return False
        if self.split_unit is SplitUnit.RATIO:
            try:
                return 0 < float(self.value_var) < 1
            except ValueError:
                return False
        if self.split_unit not in (SplitUnit.NUMBER, SplitUnit.KFOLD):
            raise NotImplementedError
        value = str(self.value_var)
        minimum = 2 if self.split_unit is SplitUnit.KFOLD else 1
        try:
            return value.isdecimal() and int(value) >= minimum
        except ValueError:
            return False

    def get_value(self) -> float:
        """Get the parsed option value based on split unit.

        Returns:
            Parsed numeric value for ratio/number/kfold.

        Raises:
            ValueError: If the splitter is invalid or value_var is None.

        """
        if self.value_var is None or not self.is_valid():
            raise ValueError("Splitter is not valid")
        return float(self.value_var)


class DataSplittingConfig:
    """Configuration container for a complete data splitting scheme.

    Stores the training type, cross-validation flag, and lists of splitters
    for both validation and test sets.

    Attributes:
        train_type: Training scheme type (full-data or individual).
        is_cross_validation: Whether cross-validation is enabled.
        val_splitter_list: List of splitters for the validation set.
        test_splitter_list: List of splitters for the test set.

    """

    def __init__(
        self,
        train_type: TrainingType,
        is_cross_validation: bool,
        val_splitter_list: list[DataSplitter],
        test_splitter_list: list[DataSplitter],
        seed: int = DEFAULT_SPLIT_SEED,
    ):
        """Initialize a DataSplittingConfig.

        Args:
            train_type: Training scheme type.
            is_cross_validation: Whether to use cross-validation.
            val_splitter_list: List of splitters for the validation set.
            test_splitter_list: List of splitters for the test set.
            seed: Reproducible tie order for allocation.

        """
        validate_type(train_type, TrainingType, "train_type")
        validate_type(is_cross_validation, bool, "is_cross_validation")
        validate_list_type(val_splitter_list, DataSplitter, "val_splitter_list")
        validate_list_type(test_splitter_list, DataSplitter, "test_splitter_list")

        if type(seed) is not int or not 0 <= seed < 2**32:
            raise ValueError("Split seed must be an unsigned 32-bit integer")
        self.seed = seed
        self.train_type = train_type  # TrainingType
        self.is_cross_validation = is_cross_validation
        self.val_splitter_list = val_splitter_list
        self.test_splitter_list = test_splitter_list

    @property
    def test_rule(self) -> DataSplitter:
        """Return the one admitted test rule.

        Application admission owns the public strategy matrix.  This guard
        keeps direct domain callers from silently materializing a different
        workflow when they bypass that command path.
        """
        active = [item for item in self.test_splitter_list if item.is_option]
        if len(active) != 1:
            raise ValueError("Exactly one active test split rule is required")
        splitter = active[0]
        if not splitter.is_valid():
            raise ValueError("Preview failed")
        return splitter

    @property
    def validation_rule(self) -> DataSplitter | None:
        active = [item for item in self.val_splitter_list if item.is_option]
        if len(active) > 1:
            raise ValueError("At most one active validation split rule is allowed")
        if not active or active[0].split_type == ValSplitByType.DISABLE:
            return None
        splitter = active[0]
        if not splitter.is_valid():
            raise ValueError("Preview failed")
        return splitter
