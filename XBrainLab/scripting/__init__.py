"""Argument conventions shared by Session and generated Python source."""

from collections.abc import Sequence

from XBrainLab.backend.saliency.methods import RECOMMENDED_SALIENCY_METHODS
from XBrainLab.backend.splitting.options import SplitUnit, TrainingType

TRAINING_MODES = {mode: mode.value.lower().replace(" ", "_") for mode in TrainingType}
SPLIT_AMOUNTS = {
    SplitUnit.RATIO: "ratio",
    SplitUnit.NUMBER: "count",
    SplitUnit.KFOLD: "folds",
}


def default_saliency_profile(methods: Sequence[str]) -> str:
    return "recommended" if tuple(methods) == RECOMMENDED_SALIENCY_METHODS else ""
