"""Enum definitions for dataset splitting and training configuration options."""

from enum import Enum


class SplitUnit(Enum):
    """Utility class for dataset splitting unit."""

    RATIO = "Ratio"
    NUMBER = "Number"
    KFOLD = "K Fold"


class TrainingType(Enum):
    """Utility class for model training type."""

    FULL = "Full Data"
    IND = "Individual"


class SplitByType(Enum):
    """Utility class for dataset splitting type."""

    SESSION = "By Session"
    TRIAL = "By Trial"
    SUBJECT = "By Subject"


class ValSplitByType(Enum):
    """Utility class for dataset splitting type for validation set."""

    DISABLE = "Disable"
    SESSION = "By Session"
    TRIAL = "By Trial"
    SUBJECT = "By Subject"


# Validation may only refine the isolation already established by Test.
VALIDATION_SPLIT_TYPES = {
    "By Trial": ("By Trial",),
    "By Session": ("By Trial", "By Session"),
    "By Subject": ("By Trial", "By Session", "By Subject"),
}


def allowed_test_strategies(training_type: TrainingType) -> tuple[str, ...]:
    """Ordered grouping choices for one training mode."""
    return tuple(
        strategy
        for strategy in VALIDATION_SPLIT_TYPES
        if training_type is not TrainingType.IND
        or strategy != SplitByType.SUBJECT.value
    )
