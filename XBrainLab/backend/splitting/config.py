"""Data splitter module defining splitting configuration for dataset partitioning."""

from __future__ import annotations

from dataclasses import dataclass

from ..utils import validate_list_type, validate_type
from .options import (
    VALIDATION_SPLIT_TYPES,
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
    allowed_test_strategies,
)

DEFAULT_SPLIT_SEED = 42


def is_split_seed(value: object) -> bool:
    """Split seeds are uint32 integers. Reject booleans even though bool extends int."""
    return type(value) is int and 0 <= value < 2**32


@dataclass(eq=False, repr=False)
class DataSplitter:
    """One editable rule. Inactive display options do not allocate data."""

    split_type: SplitByType | ValSplitByType
    value_var: str | None = None
    split_unit: SplitUnit | None = None
    is_option: bool = True

    def __post_init__(self) -> None:
        validate_type(self.split_type, (SplitByType, ValSplitByType), "split_type")
        if self.split_unit:
            validate_type(self.split_unit, SplitUnit, "split_unit")

    def _parsed_value(self) -> float | None:
        if self.value_var is None or self.split_unit is None:
            return None
        try:
            if self.split_unit is SplitUnit.RATIO:
                ratio = float(self.value_var)
                return ratio if 0 < ratio < 1 else None
            if self.split_unit not in (SplitUnit.NUMBER, SplitUnit.KFOLD):
                raise NotImplementedError
            value = str(self.value_var)
            minimum = 2 if self.split_unit is SplitUnit.KFOLD else 1
            if value.isdecimal() and int(value) >= minimum:
                return float(value)
        except ValueError:
            return None
        return None

    def is_valid(self) -> bool:
        """Check the editable rule against its unit and minimum amount."""
        return self._parsed_value() is not None

    def get_value(self) -> float:
        """Read a valid amount or fail before allocating any partition."""
        value = self._parsed_value()
        if value is None:
            raise ValueError("Splitter is not valid")
        return value


@dataclass(eq=False, repr=False)
class DataSplittingConfig:
    """Editable training scheme with independently enabled test and validation rules."""

    train_type: TrainingType
    is_cross_validation: bool
    val_splitter_list: list[DataSplitter]
    test_splitter_list: list[DataSplitter]
    seed: int = DEFAULT_SPLIT_SEED

    def __post_init__(self) -> None:
        validate_type(self.train_type, TrainingType, "train_type")
        validate_type(self.is_cross_validation, bool, "is_cross_validation")
        validate_list_type(self.val_splitter_list, DataSplitter, "val_splitter_list")
        validate_list_type(self.test_splitter_list, DataSplitter, "test_splitter_list")
        if not is_split_seed(self.seed):
            raise ValueError("Split seed must be an unsigned 32-bit integer")

    def validate_strategy(
        self, test: DataSplitter, validation: DataSplitter | None
    ) -> None:
        """Check the grouping and unit rules shared by admission and allocation."""
        test_type = test.split_type.value
        val_type = validation.split_type.value if validation is not None else None
        if test_type not in VALIDATION_SPLIT_TYPES:
            raise ValueError("Test split strategy is not supported by this workflow.")
        allowed = allowed_test_strategies(self.train_type)
        if test_type not in allowed or (
            val_type is not None and val_type not in allowed
        ):
            raise ValueError("Individual training does not support By Subject splits.")
        if val_type is not None and val_type not in VALIDATION_SPLIT_TYPES[test_type]:
            raise ValueError(
                "Validation must use the same or a finer grouping than Test; "
                "reconfigure data splitting."
            )
        if self.is_cross_validation:
            if test.split_unit is not SplitUnit.KFOLD:
                raise ValueError("Cross-validation test split must use K Fold.")
            if validation is not None and validation.split_unit not in (
                SplitUnit.RATIO,
                SplitUnit.NUMBER,
            ):
                raise ValueError(
                    "Cross-validation validation supports only Ratio or Number."
                )
        elif test.split_unit is SplitUnit.KFOLD:
            raise ValueError("K Fold test splits require cross-validation.")
        elif validation is not None and validation.split_unit is SplitUnit.KFOLD:
            raise ValueError("Validation split cannot use K Fold.")

    @property
    def test_rule(self) -> DataSplitter:
        """Return the one admitted test rule.

        Direct domain configurations may contain inactive display options.
        Only one active, valid rule can contribute the test partition.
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
