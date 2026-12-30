"""Evaluation selectors derived from one backend result catalog."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from XBrainLab.backend.evaluation.results import (
    EVALUATION_SPLITS,
    EvaluationCrossFoldChoice,
    EvaluationCrossFoldIdentity,
    EvaluationPlanIdentity,
    EvaluationRunIdentity,
    EvaluationSelectionIdentity,
)
from XBrainLab.ui.product_language import fold_display_label, run_display_label

SPLIT_LABELS = {"training": "Train", "validation": "Validation", "test": "Test"}


def _items(value: object) -> list:
    if not isinstance(value, list):
        raise TypeError("Expected a list in the evaluation result catalog")
    return value


def _record(value: object) -> Mapping:
    if not isinstance(value, Mapping):
        raise TypeError("Expected a record in the evaluation result catalog")
    return value


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing evaluation label")
    return value.strip()


def _splits(value: object) -> tuple[str, ...]:
    names = {str(item).strip().casefold() for item in _items(value)}
    return tuple(split for split in EVALUATION_SPLITS if split in names)


@dataclass(frozen=True, slots=True)
class FoldGroup:
    plan_indexes: tuple[int, ...]
    choices: tuple[EvaluationCrossFoldChoice, ...]


Fold = EvaluationPlanIdentity | FoldGroup
Options = list[tuple[EvaluationSelectionIdentity, str]]


@dataclass(slots=True)
class EvaluationChoices:
    """Index verified menu choices by their exact result identities."""

    available: bool
    folds: list[tuple[Fold, str]]
    runs: dict[Fold, Options]
    splits: dict[EvaluationSelectionIdentity, tuple[str, ...]]

    @classmethod
    def from_payload(cls, value: object) -> EvaluationChoices:
        data = _record(value)
        available = data.get("available")
        if data.get("payload_type") != "evaluation_summary" or not isinstance(
            available, bool
        ):
            raise ValueError("Invalid evaluation summary")
        plans = _items(data.get("plans"))
        if available and not plans:
            raise ValueError("Available evaluation summary must contain plans")
        catalog = cls(available, [], {}, {})
        for index, item in enumerate(plans):
            catalog._read_plan(index, _record(item))
        catalog._read_groups(_items(data.get("cross_fold_choices", [])))
        return catalog

    def _read_plan(self, index: int, raw: Mapping) -> None:
        plan = EvaluationPlanIdentity(
            cast(int, _record(raw.get("identity")).get("plan_index"))
        )
        if plan.plan_index != index:
            raise ValueError("Invalid evaluation plan order")
        options: Options = []
        for run_index, item in enumerate(_items(raw.get("runs"))):
            row = _record(item)
            run = EvaluationRunIdentity.from_payload(row.get("identity"))
            finished = row.get("finished")
            _label(row.get("name"))
            if (
                run.plan != plan
                or run.run_index != run_index
                or type(finished) is not bool
            ):
                raise ValueError("Invalid evaluation run")
            splits = _splits(row.get("evaluation_splits"))
            if finished:
                options.append((run, run_display_label(run_index)))
                self.splits[run] = splits

        name = _label(raw.get("name"))
        self.runs[plan] = options
        if options:
            self.folds.append((plan, fold_display_label(index, name)))
            self.splits[plan] = tuple(
                split
                for split in EVALUATION_SPLITS
                if all(split in self.splits[run] for run, _ in options)
            )
            if len(options) > 1:
                options.append((plan, "Summary"))

    def _read_groups(self, items: list) -> None:
        groups: dict[tuple[int, ...], list[EvaluationCrossFoldChoice]] = {}
        for item in items:
            raw = _record(item)
            cohort = EvaluationCrossFoldIdentity.from_payload(raw.get("identity"))
            if cohort in self.splits:
                raise ValueError("Duplicate cross-fold identity")
            if not all(member in self.splits for member in cohort.members):
                raise ValueError("Cross-fold member is not complete")
            indexes = tuple(member.plan.plan_index for member in cohort.members)
            splits = _splits(raw.get("evaluation_splits"))
            count, samples = raw.get("fold_count"), raw.get("sample_count")
            if (
                splits != ("test",)
                or type(count) is not int
                or count != len(indexes)
                or type(samples) is not int
                or samples < 1
            ):
                raise ValueError("Invalid cross-fold test summary")
            choice = EvaluationCrossFoldChoice(
                cohort,
                _label(raw.get("display_name")),
                _label(raw.get("run_label")),
                splits,
                count,
                samples,
            )
            groups.setdefault(indexes, []).append(choice)
            self.splits[cohort] = splits

        for indexes, choices in groups.items():
            group = FoldGroup(indexes, tuple(choices))
            self.folds.append((group, choices[0].display_name))
            self.runs[group] = [
                (choice.identity, choice.run_label) for choice in choices
            ]

    def splits_for(self, selection: object) -> tuple[str, ...]:
        if not isinstance(selection, EvaluationSelectionIdentity):
            return ()
        return self.splits.get(selection, ())
