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
class _Run:
    identity: EvaluationRunIdentity
    finished: bool
    splits: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Plan:
    identity: EvaluationPlanIdentity
    name: str
    runs: tuple[_Run, ...]

    @classmethod
    def from_payload(cls, item: object, index: int) -> _Plan:
        raw = _record(item)
        identity = EvaluationPlanIdentity(
            cast(int, _record(raw.get("identity")).get("plan_index"))
        )
        if identity.plan_index != index:
            raise ValueError("Invalid evaluation plan order")
        runs = []
        for run_index, run_record in enumerate(_items(raw.get("runs"))):
            row = _record(run_record)
            run = EvaluationRunIdentity.from_payload(row.get("identity"))
            finished = row.get("finished")
            _label(row.get("name"))
            if (
                run.plan != identity
                or run.run_index != run_index
                or not isinstance(finished, bool)
            ):
                raise ValueError("Invalid evaluation run")
            runs.append(_Run(run, finished, _splits(row.get("evaluation_splits"))))
        return cls(identity, _label(raw.get("name")), tuple(runs))


@dataclass(frozen=True, slots=True)
class FoldGroup:
    display_name: str
    plan_indexes: tuple[int, ...]
    choices: tuple[EvaluationCrossFoldChoice, ...]


@dataclass(frozen=True, slots=True)
class EvaluationChoices:
    available: bool
    plans: tuple[_Plan, ...]
    groups: tuple[FoldGroup, ...]

    @classmethod
    def from_payload(cls, value: object) -> EvaluationChoices:
        data = _record(value)
        available = data.get("available")
        if data.get("payload_type") != "evaluation_summary" or not isinstance(
            available, bool
        ):
            raise ValueError("Invalid evaluation summary")
        plans = tuple(
            _Plan.from_payload(item, index)
            for index, item in enumerate(_items(data.get("plans")))
        )
        if available and not plans:
            raise ValueError("Available evaluation summary must contain plans")
        groups: dict[tuple[int, ...], list[EvaluationCrossFoldChoice]] = {}
        seen = set()
        for item in _items(data.get("cross_fold_choices", [])):
            raw = _record(item)
            cohort = EvaluationCrossFoldIdentity.from_payload(raw.get("identity"))
            if cohort in seen:
                raise ValueError("Duplicate cross-fold identity")
            seen.add(cohort)
            indexes = tuple(member.plan.plan_index for member in cohort.members)
            for member in cohort.members:
                index = member.plan.plan_index
                if (
                    index >= len(plans)
                    or member.run_index >= len(plans[index].runs)
                    or not plans[index].runs[member.run_index].finished
                ):
                    raise ValueError("Cross-fold member is not complete")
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
        return cls(
            available,
            plans,
            tuple(
                FoldGroup(choices[0].display_name, indexes, tuple(choices))
                for indexes, choices in groups.items()
            ),
        )

    def fold_options(self):
        for plan in self.plans:
            if any(run.finished for run in plan.runs):
                yield (
                    fold_display_label(plan.identity.plan_index, plan.name),
                    plan.identity,
                )
        for group in self.groups:
            yield group.display_name, group

    def run_options(self, fold: EvaluationPlanIdentity | FoldGroup):
        if isinstance(fold, FoldGroup):
            return [(choice.run_label, choice.identity) for choice in fold.choices]
        if fold.plan_index >= len(self.plans):
            return None
        plan = self.plans[fold.plan_index]
        options: list[tuple[str, EvaluationSelectionIdentity]] = [
            (run_display_label(run.identity.run_index), run.identity)
            for run in plan.runs
            if run.finished
        ]
        if len(options) > 1:
            options.append(("Summary", fold))
        return options

    def splits_for(self, selection: object) -> tuple[str, ...]:
        if isinstance(selection, EvaluationCrossFoldIdentity):
            return next(
                (
                    choice.evaluation_splits
                    for group in self.groups
                    for choice in group.choices
                    if choice.identity == selection
                ),
                (),
            )
        plan = (
            selection.plan
            if isinstance(selection, EvaluationRunIdentity)
            else selection
        )
        if not isinstance(plan, EvaluationPlanIdentity) or plan.plan_index >= len(
            self.plans
        ):
            return ()
        runs = self.plans[plan.plan_index].runs
        if isinstance(selection, EvaluationRunIdentity):
            if (
                selection.run_index >= len(runs)
                or not runs[selection.run_index].finished
            ):
                return ()
            return runs[selection.run_index].splits
        finished = [run for run in runs if run.finished]
        return tuple(
            split
            for split in EVALUATION_SPLITS
            if finished and all(split in run.splits for run in finished)
        )
