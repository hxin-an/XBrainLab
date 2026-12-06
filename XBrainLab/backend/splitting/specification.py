"""Canonical split rules, payload conversion, validation, and fingerprint."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .config import DEFAULT_SPLIT_SEED, DataSplitter, DataSplittingConfig
from .options import (
    VALIDATION_SPLIT_TYPES,
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)


@dataclass(frozen=True, slots=True)
class DatasetSplitRule:
    """One serializable validation or test split rule."""

    split_type: str
    split_unit: str | None
    value: str | None
    is_option: bool = True

    def __post_init__(self) -> None:
        split_type = str(self.split_type).strip()
        if not split_type:
            raise ValueError("split_type cannot be empty")
        split_unit = (
            None if self.split_unit is None else str(self.split_unit).strip() or None
        )
        value = None if self.value is None else str(self.value)
        if type(self.is_option) is not bool:
            raise TypeError("is_option must be a bool")
        object.__setattr__(self, "split_type", split_type)
        object.__setattr__(self, "split_unit", split_unit)
        object.__setattr__(self, "value", value)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> DatasetSplitRule:
        """Normalize one external splitter payload."""
        if not isinstance(payload, Mapping):
            raise TypeError("Dataset split rules must be objects")
        value = payload.get("value")
        if value is None:
            value = payload.get("value_var")
        return cls(
            split_type=str(payload.get("split_type") or ""),
            split_unit=(
                None
                if payload.get("split_unit") is None
                else str(payload.get("split_unit"))
            ),
            value=None if value is None else str(value),
            is_option=_strict_bool(payload.get("is_option", True), "is_option"),
        )

    def to_payload(self) -> dict[str, Any]:
        """Return a fresh payload accepted by the command service."""
        return {
            "split_type": self.split_type,
            "split_unit": self.split_unit,
            "value": self.value,
            "is_option": self.is_option,
        }

    def to_config(
        self,
        split_type_enum: type[SplitByType] | type[ValSplitByType],
    ) -> DataSplitter:
        """Build one validated strategy using the domain's value semantics."""
        try:
            split_type = _enum_from_value(split_type_enum, self.split_type)
        except ValueError as error:
            raise ValueError(
                "Unsupported split strategy; reconfigure data splitting."
            ) from error
        try:
            split_unit = _enum_from_value(SplitUnit, self.split_unit)
        except ValueError as error:
            raise ValueError(
                f"Unsupported split unit {self.split_unit!r}; "
                "reconfigure data splitting."
            ) from error
        return DataSplitter(
            split_type=split_type,
            value_var=self.value,
            split_unit=split_unit,
            is_option=self.is_option,
        )


@dataclass(frozen=True, slots=True)
class DatasetSplitSpecification:
    """Immutable split configuration shared by preview and final generation."""

    train_type: str
    is_cross_validation: bool
    val_splitters: tuple[DatasetSplitRule, ...] = ()
    test_splitters: tuple[DatasetSplitRule, ...] = ()
    seed: int = DEFAULT_SPLIT_SEED

    def __post_init__(self) -> None:
        if type(self.seed) is not int or not 0 <= self.seed < 2**32:
            raise ValueError("split seed must be an unsigned 32-bit integer")
        train_type = str(self.train_type).strip()
        if not train_type:
            raise ValueError("train_type cannot be empty")
        if type(self.is_cross_validation) is not bool:
            raise TypeError("is_cross_validation must be a bool")
        if any(
            not isinstance(rule, DatasetSplitRule)
            for rule in (*self.val_splitters, *self.test_splitters)
        ):
            raise TypeError("splitters must contain DatasetSplitRule values")
        object.__setattr__(self, "train_type", train_type)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> DatasetSplitSpecification:
        """Copy an external split payload into immutable value objects."""
        if not isinstance(payload, Mapping):
            raise TypeError("Dataset split configuration must be an object")
        if "train_type" not in payload or not str(payload["train_type"] or "").strip():
            raise ValueError("train_type is required")
        if "is_cross_validation" not in payload:
            raise ValueError("is_cross_validation is required")
        return cls(
            train_type=str(payload["train_type"]),
            seed=payload.get("seed", DEFAULT_SPLIT_SEED),
            is_cross_validation=_strict_bool(
                payload["is_cross_validation"],
                "is_cross_validation",
            ),
            val_splitters=_rules_from_payload(payload.get("val_splitters")),
            test_splitters=_rules_from_payload(payload.get("test_splitters")),
        )

    def to_payload(self) -> dict[str, Any]:
        """Return a fresh payload for the authoritative generation command."""
        return {
            "train_type": self.train_type,
            "seed": self.seed,
            "is_cross_validation": self.is_cross_validation,
            "val_splitters": [rule.to_payload() for rule in self.val_splitters],
            "test_splitters": [rule.to_payload() for rule in self.test_splitters],
        }

    @classmethod
    def from_config(cls, config: DataSplittingConfig) -> DatasetSplitSpecification:
        """Copy a domain configuration without a payload round trip."""

        def rule(splitter: DataSplitter) -> DatasetSplitRule:
            return DatasetSplitRule(
                split_type=splitter.split_type.value,
                split_unit=(
                    None if splitter.split_unit is None else splitter.split_unit.value
                ),
                value=splitter.value_var,
                is_option=bool(splitter.is_option),
            )

        return cls(
            train_type=config.train_type.value,
            seed=config.seed,
            is_cross_validation=bool(config.is_cross_validation),
            val_splitters=tuple(
                rule(splitter) for splitter in config.val_splitter_list
            ),
            test_splitters=tuple(
                rule(splitter) for splitter in config.test_splitter_list
            ),
        )

    def to_config(self) -> DataSplittingConfig:
        """Validate supported workflow rules and build a fresh domain config."""
        config = DataSplittingConfig(
            train_type=_enum_from_value(TrainingType, self.train_type),
            seed=self.seed,
            is_cross_validation=self.is_cross_validation,
            val_splitter_list=[
                rule.to_config(ValSplitByType) for rule in self.val_splitters
            ],
            test_splitter_list=[
                rule.to_config(SplitByType) for rule in self.test_splitters
            ],
        )
        self._validate_split_config(config)
        return config

    @staticmethod
    def _validate_split_config(config: DataSplittingConfig) -> None:
        DatasetSplitSpecification._validate_split_contract(config)
        for splitter in (*config.val_splitter_list, *config.test_splitter_list):
            if (
                splitter.split_unit is None
                or splitter.value_var is None
                or not str(splitter.value_var).strip()
            ):
                raise ValueError(
                    "Enabled dataset split rules require a unit and amount."
                )
            if not splitter.is_valid():
                raise ValueError("Dataset split rule has an invalid unit or amount.")

    @staticmethod
    def _validate_split_contract(config: DataSplittingConfig) -> None:
        """Reject configurations the supported workflow cannot materialize."""
        if any(
            not bool(rule.is_option)
            for rule in (*config.test_splitter_list, *config.val_splitter_list)
        ):
            raise ValueError(
                "Inactive split rules are not supported; reconfigure data splitting."
            )
        test_rules = config.test_splitter_list
        val_rules = config.val_splitter_list
        if len(test_rules) != 1:
            raise ValueError(
                "Dataset splitting requires exactly one supported test rule."
            )
        if len(val_rules) > 1:
            raise ValueError("Dataset splitting supports at most one validation rule.")

        test_rule = test_rules[0]
        allowed_test = {SplitByType.TRIAL, SplitByType.SESSION, SplitByType.SUBJECT}
        if test_rule.split_type not in allowed_test:
            raise ValueError("Test split strategy is not supported by this workflow.")
        allowed_val = {
            ValSplitByType.TRIAL,
            ValSplitByType.SESSION,
            ValSplitByType.SUBJECT,
        }
        if val_rules and val_rules[0].split_type not in allowed_val:
            raise ValueError(
                "Validation split strategy is not supported by this workflow."
            )

        if config.train_type is TrainingType.IND and (
            test_rule.split_type is SplitByType.SUBJECT
            or (val_rules and val_rules[0].split_type is ValSplitByType.SUBJECT)
        ):
            raise ValueError("Individual training does not support By Subject splits.")

        if (
            val_rules
            and val_rules[0].split_type.value
            not in VALIDATION_SPLIT_TYPES[test_rule.split_type.value]
        ):
            raise ValueError(
                "Validation must use the same or a finer grouping than Test; "
                "reconfigure data splitting."
            )

        if config.is_cross_validation:
            if test_rule.split_unit is not SplitUnit.KFOLD:
                raise ValueError("Cross-validation test split must use K Fold.")
            if val_rules and val_rules[0].split_unit not in {
                SplitUnit.RATIO,
                SplitUnit.NUMBER,
            }:
                raise ValueError(
                    "Cross-validation validation supports only Ratio or Number."
                )
        elif test_rule.split_unit is SplitUnit.KFOLD:
            raise ValueError("K Fold test splits require cross-validation.")
        if val_rules and val_rules[0].split_unit is SplitUnit.KFOLD:
            raise ValueError("Validation split cannot use K Fold.")

    @property
    def fingerprint(self) -> str:
        """Return a stable identity without reading EEG or generated masks."""
        payload = json.dumps(
            self.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
        return hashlib.sha256(payload).hexdigest()


def _enum_from_value(enum_type: Any, value: Any) -> Any:
    text = str(value or "").strip()
    for item in enum_type:
        enum_repr = f"{item.__class__.__name__}.{item.name}"
        if text in {item.value, item.name, enum_repr}:
            return item
    raise ValueError(f"Unknown {enum_type.__name__} value: {value}")


def _rules_from_payload(raw: Any) -> tuple[DatasetSplitRule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TypeError("Dataset splitters must be a list")
    return tuple(DatasetSplitRule.from_payload(item) for item in raw)


def _strict_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{field_name} must be a bool")
    return value
