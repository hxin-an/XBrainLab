"""Canonical numeric contract for training configuration inputs."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from XBrainLab.backend.training_contract import (
    DEFAULT_TRAINING_OUTPUT_DIR as _DEFAULT_TRAINING_OUTPUT_DIR,
)

REQUIRED_TRAINING_FIELDS = ("epoch", "batch_size", "learning_rate")
DEFAULT_TRAINING_OUTPUT_DIR = _DEFAULT_TRAINING_OUTPUT_DIR


class TrainingInputContractError(ValueError):
    """Raised when training inputs cannot build a valid configuration."""

    def __init__(
        self,
        message: str,
        *,
        missing_fields: tuple[str, ...] = (),
    ) -> None:
        public_message = (
            message
            if type(message) is str
            else "The training configuration is invalid."
        )
        self.public_message = public_message
        super().__init__(public_message)
        self.missing_fields = missing_fields


@dataclass(frozen=True, slots=True)
class NormalizedTrainingInput:
    """Canonical core values ready for a training configuration command."""

    epoch: int
    batch_size: int
    learning_rate: float


def normalize_training_input(params: Mapping[str, Any]) -> NormalizedTrainingInput:
    """Validate and normalize the required epoch/batch/learning-rate triplet."""
    missing = tuple(
        field
        for field in REQUIRED_TRAINING_FIELDS
        if field not in params or params[field] is None
    )
    if missing:
        raise TrainingInputContractError(
            "Missing required training parameter(s): " + ", ".join(missing) + ".",
            missing_fields=missing,
        )

    return NormalizedTrainingInput(
        epoch=normalize_positive_integer("epoch", params["epoch"]),
        batch_size=normalize_positive_integer("batch_size", params["batch_size"]),
        learning_rate=normalize_positive_finite_float(
            "learning_rate",
            params["learning_rate"],
        ),
    )


def normalize_positive_integer(field: str, value: Any) -> int:
    """Return an exact positive integer without silently truncating fractions."""
    return _normalize_integer(field, value, minimum=1)


def normalize_non_negative_integer(field: str, value: Any) -> int:
    """Return an exact non-negative integer without silent truncation."""
    return _normalize_integer(field, value, minimum=0)


def normalize_positive_finite_float(field: str, value: Any) -> float:
    """Return a finite floating-point value greater than zero."""
    return _normalize_finite_float(field, value, allow_zero=False)


def normalize_non_negative_finite_float(field: str, value: Any) -> float:
    """Return a finite floating-point value greater than or equal to zero."""
    return _normalize_finite_float(field, value, allow_zero=True)


def normalize_strict_boolean(field: str, value: Any) -> bool:
    """Return an exact boolean without Python truthiness coercion."""
    if type(value) is not bool:
        raise TrainingInputContractError(f"{field} must be a boolean.")
    return value


def _normalize_finite_float(
    field: str,
    value: Any,
    *,
    allow_zero: bool,
) -> float:
    qualifier = "non-negative" if allow_zero else "greater than zero"
    if isinstance(value, bool):
        raise TrainingInputContractError(f"{field} must be finite and {qualifier}.")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise TrainingInputContractError(
            f"{field} must be finite and {qualifier}."
        ) from exc
    if not math.isfinite(parsed) or parsed < 0 or (not allow_zero and parsed == 0):
        raise TrainingInputContractError(f"{field} must be finite and {qualifier}.")
    return parsed


def _normalize_integer(field: str, value: Any, *, minimum: int) -> int:
    if isinstance(value, bool):
        raise TrainingInputContractError(_integer_error(field, minimum))
    try:
        parsed = int(value)
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise TrainingInputContractError(_integer_error(field, minimum)) from exc
    if not math.isfinite(numeric) or parsed < minimum or numeric != parsed:
        raise TrainingInputContractError(_integer_error(field, minimum))
    return parsed


def _integer_error(field: str, minimum: int) -> str:
    qualifier = "positive" if minimum == 1 else "non-negative"
    return f"{field} must be a {qualifier} integer."
