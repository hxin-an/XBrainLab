"""Translate one published result catalog into the saliency fold and run selectors."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from XBrainLab.backend.application.saliency_render import (
    SaliencyCrossFoldIdentity,
    SaliencyPlanIdentity,
    SaliencyRunIdentity,
)
from XBrainLab.backend.application.state import (
    SaliencyClassCoverageSnapshot,
    SaliencyMethodCoverageSnapshot,
    SaliencyRunCoverageSnapshot,
)
from XBrainLab.backend.evaluation.results import EvaluationCrossFoldIdentity
from XBrainLab.backend.saliency.methods import ALL_SALIENCY_METHODS
from XBrainLab.ui.product_language import fold_display_label, run_display_label


@dataclass(frozen=True, slots=True)
class FoldGroup:
    plan_indexes: tuple[int, ...]

    @classmethod
    def from_run(cls, run: SaliencyCrossFoldIdentity) -> FoldGroup:
        return cls(tuple(member.plan.plan_index for member in run.members))


@dataclass(frozen=True, slots=True)
class _FoldSummary:
    identity: SaliencyCrossFoldIdentity
    display_name: str
    run_label: str
    methods: tuple[str, ...]
    classes: tuple[SaliencyClassCoverageSnapshot, ...]

    @property
    def coverage(self) -> dict[str, SaliencyMethodCoverageSnapshot]:
        """Expand class coverage only for the selected cross-fold run."""
        return {
            method: SaliencyMethodCoverageSnapshot(
                method=method, available=True, complete=True, classes=list(self.classes)
            )
            for method in self.methods
        }

    @classmethod
    def read(cls, choice: dict) -> _FoldSummary:
        identity = SaliencyCrossFoldIdentity.from_evaluation(
            EvaluationCrossFoldIdentity.from_payload(choice.get("identity"))
        )
        methods, classes = choice.get("methods", []), choice.get("classes", [])
        if not isinstance(methods, list) or not isinstance(classes, list):
            raise ValueError("Invalid saliency methods or classes")
        available = tuple(
            SaliencyClassCoverageSnapshot(
                class_index=int(item["class_index"]),
                display_name=str(item["display_name"]),
                event_code=item.get("event_code"),
                store_key=item.get("store_key"),
                available=True,
            )
            for item in classes
            if isinstance(item, dict)
        )
        return cls(
            identity,
            str(choice.get("display_name") or "All Folds"),
            str(
                choice.get("run_label") or run_display_label(identity.run_index)
            ).replace(" (Summary)", ""),
            tuple(
                method
                for method in methods
                if isinstance(method, str) and method in ALL_SALIENCY_METHODS
            ),
            available,
        )


Plan = SaliencyPlanIdentity | FoldGroup
Run = SaliencyRunIdentity | SaliencyCrossFoldIdentity


@dataclass(slots=True)
class SaliencyChoices:
    """Disposable presentation of an accepted publication; it never admits work."""

    folds: tuple[tuple[Plan, str], ...] = ()
    runs: dict[Plan, list[tuple[Run, str]]] = field(default_factory=dict)
    summaries: dict[SaliencyCrossFoldIdentity, _FoldSummary] = field(
        default_factory=dict
    )
    evaluation_cohorts: frozenset[SaliencyCrossFoldIdentity] = frozenset()

    def newest_group(self, previous: SaliencyChoices) -> FoldGroup | None:
        """Prefer the newest newly admitted evaluation cohort on refresh."""
        added = self.evaluation_cohorts - previous.evaluation_cohorts
        if not added:
            return None
        newest = max(added, key=lambda run: run.members[-1].plan.plan_index)
        return FoldGroup.from_run(newest)

    @classmethod
    def from_publication(
        cls, coverage: Sequence[SaliencyRunCoverageSnapshot], payload: dict | None
    ) -> SaliencyChoices:
        runs: dict[Plan, list[tuple[Run, str]]] = {}
        labels: dict[Plan, str] = {}
        for row in coverage:
            plan = SaliencyPlanIdentity(row.plan_index)
            identity = SaliencyRunIdentity(plan, row.run_index)
            runs.setdefault(plan, []).append(
                (identity, run_display_label(row.run_index))
            )
            labels.setdefault(plan, fold_display_label(row.plan_index, row.plan_name))

        evaluation = (payload or {}).get("evaluation_cross_fold_choices", [])
        saliency = (payload or {}).get("saliency_cross_fold_choices", [])

        def summaries(items: list) -> dict[SaliencyCrossFoldIdentity, _FoldSummary]:
            admitted = {}
            for item in items:
                if isinstance(item, dict):
                    try:
                        summary = _FoldSummary.read(item)
                    except (KeyError, TypeError, ValueError):
                        continue
                    admitted[summary.identity] = summary
            return admitted

        choices: dict[SaliencyCrossFoldIdentity, _FoldSummary] = {}
        evaluation_cohorts: frozenset[SaliencyCrossFoldIdentity] = frozenset()
        if isinstance(evaluation, list) and isinstance(saliency, list):
            choices = summaries(evaluation)
            evaluation_cohorts = frozenset(choices)
            # The computed result replaces the placeholder for exactly the same run.
            choices.update(summaries(saliency))
        for cohort, summary in choices.items():
            group = FoldGroup.from_run(cohort)
            labels[group] = summary.display_name
            runs.setdefault(group, []).append((cohort, summary.run_label))
        for options in runs.values():
            options.sort(key=lambda item: item[0].run_index)

        def order(item: tuple[Plan, str]) -> tuple[bool, int]:
            fold, _ = item
            if isinstance(fold, FoldGroup):
                return True, fold.plan_indexes[0]
            return False, fold.plan_index

        return cls(
            tuple(sorted(labels.items(), key=order)), runs, choices, evaluation_cohorts
        )
