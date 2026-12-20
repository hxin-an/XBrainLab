"""Argument conventions shared by Session and generated Python source."""

from collections.abc import Sequence

from XBrainLab.backend.saliency.methods import RECOMMENDED_SALIENCY_METHODS
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.splitting.specification import DatasetSplitRule

TRAINING_MODES = {mode: mode.value.lower().replace(" ", "_") for mode in TrainingType}
TRAINING_MODE_VALUES = {name: mode.value for mode, name in TRAINING_MODES.items()}
_GROUPS = {group.name.lower(): group.value for group in SplitByType}
SPLIT_AMOUNTS = {
    SplitUnit.RATIO: "ratio",
    SplitUnit.NUMBER: "count",
    SplitUnit.KFOLD: "folds",
}


def split_rule(by: str, **amounts: float | int | None) -> DatasetSplitRule:
    """Translate one Python grouping using the same names as script export."""
    if by not in _GROUPS:
        raise ValueError("Split by 'trial', 'session', or 'subject'.")
    selected = [
        (unit.value, amount)
        for unit, key in SPLIT_AMOUNTS.items()
        if (amount := amounts.get(key)) is not None
    ]
    if len(selected) != 1:
        raise ValueError("Supply exactly one split amount for each grouping.")
    unit_name, value = selected[0]
    return DatasetSplitRule(_GROUPS[by], unit_name, str(value))


def default_saliency_profile(methods: Sequence[str]) -> str:
    return "recommended" if tuple(methods) == RECOMMENDED_SALIENCY_METHODS else ""
