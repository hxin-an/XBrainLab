"""Identify and summarize saved runs for evaluation queries."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypedDict, cast

EVALUATION_SPLITS = ("training", "validation", "test")


def validate_result_index(value: int, name: str) -> None:
    """Evaluation and saliency must address the same saved plans and runs."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def validate_cross_fold_indices(
    indices: Iterable[tuple[int, int]], *, duplicate: str, unordered: str, mixed: str
) -> None:
    """Each fold contributes exactly once to the same repeat, in plan order."""
    folds, runs = zip(*indices, strict=True)
    if len(set(folds)) != len(folds):
        raise ValueError(duplicate)
    if folds != tuple(sorted(folds)):
        raise ValueError(unordered)
    if len(set(runs)) != 1:
        raise ValueError(mixed)


@dataclass(frozen=True, slots=True)
class EvaluationPlanIdentity:
    """Stable plan index within one application publication generation."""

    plan_index: int

    def __post_init__(self) -> None:
        validate_result_index(self.plan_index, "plan_index")

    def to_dict(self) -> dict[str, int]:
        return {"plan_index": self.plan_index}


@dataclass(frozen=True, slots=True)
class EvaluationRunIdentity:
    """Stable run index nested beneath one Evaluation plan identity."""

    plan: EvaluationPlanIdentity
    run_index: int

    def __post_init__(self) -> None:
        if not isinstance(self.plan, EvaluationPlanIdentity):
            raise TypeError("plan must be an EvaluationPlanIdentity")
        validate_result_index(self.run_index, "run_index")

    @classmethod
    def from_payload(cls, value: object) -> EvaluationRunIdentity:
        """Read exact integer indices from a serialized result identity."""
        if not isinstance(value, Mapping):
            raise TypeError("Evaluation run identity must be a mapping")
        return cls(
            EvaluationPlanIdentity(cast(int, value.get("plan_index"))),
            cast(int, value.get("run_index")),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "plan_index": self.plan.plan_index,
            "run_index": self.run_index,
        }


@dataclass(frozen=True, slots=True)
class EvaluationCrossFoldIdentity:
    """One exact repeat represented across a validated fold cohort."""

    members: tuple[EvaluationRunIdentity, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.members, tuple) or len(self.members) < 2:
            raise ValueError("cross-fold identity requires at least two run members")
        if any(
            not isinstance(member, EvaluationRunIdentity) for member in self.members
        ):
            raise TypeError("cross-fold members must be EvaluationRunIdentity values")
        validate_cross_fold_indices(
            ((member.plan.plan_index, member.run_index) for member in self.members),
            duplicate="cross-fold members must reference unique folds",
            unordered="cross-fold members must use canonical fold order",
            mixed="cross-fold members must reference the same run index",
        )

    @classmethod
    def from_payload(cls, value: object) -> EvaluationCrossFoldIdentity:
        """Decode the whole cohort without discarding or coercing members."""
        members = value.get("members") if isinstance(value, Mapping) else None
        if not isinstance(members, list):
            raise TypeError("Evaluation cross-fold members must be a list")
        return cls(
            tuple(EvaluationRunIdentity.from_payload(member) for member in members)
        )

    @property
    def run_index(self) -> int:
        return self.members[0].run_index

    def to_dict(self) -> dict[str, list[dict[str, int]]]:
        return {"members": [member.to_dict() for member in self.members]}


@dataclass(frozen=True, slots=True)
class EvaluationCrossFoldChoice:
    """Backend-admitted cross-fold result available to product consumers."""

    identity: EvaluationCrossFoldIdentity
    display_name: str
    run_label: str
    evaluation_splits: tuple[str, ...]
    fold_count: int
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "display_name": self.display_name,
            "run_label": self.run_label,
            "evaluation_splits": list(self.evaluation_splits),
            "fold_count": self.fold_count,
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True, slots=True)
class EvaluationSummaryIdentity:
    """Plan or exact run whose model summary may be requested."""

    plan: EvaluationPlanIdentity
    run: EvaluationRunIdentity | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.plan, EvaluationPlanIdentity):
            raise TypeError("plan must be an EvaluationPlanIdentity")
        if self.run is not None:
            if not isinstance(self.run, EvaluationRunIdentity):
                raise TypeError("run must be an EvaluationRunIdentity or None")
            if self.run.plan != self.plan:
                raise ValueError(
                    "summary run and summary plan must reference the same plan"
                )

    @classmethod
    def for_selection(
        cls, selection: EvaluationSelectionIdentity
    ) -> EvaluationSummaryIdentity | None:
        """A pooled fold set has no single model to inspect."""
        if isinstance(selection, EvaluationRunIdentity):
            return cls(selection.plan, selection)
        if isinstance(selection, EvaluationPlanIdentity):
            return cls(selection)
        return None

    def to_dict(self) -> dict[str, int | None]:
        return {
            "plan_index": self.plan.plan_index,
            "run_index": self.run.run_index if self.run is not None else None,
        }


EvaluationSelectionIdentity = (
    EvaluationPlanIdentity | EvaluationRunIdentity | EvaluationCrossFoldIdentity
)


class _EvaluationRunSummary(TypedDict):
    identity: dict[str, int]
    name: str
    finished: bool
    evaluation_split: str
    evaluation_splits: list[str]


class _EvaluationPlanSummary(TypedDict):
    identity: dict[str, int]
    name: str
    run_count: int
    finished_run_count: int
    evaluation_splits: list[str]
    runs: list[_EvaluationRunSummary]


def result_name(result: Any, fallback: str) -> str:
    try:
        return str(result.get_name())
    except Exception:
        return fallback


def summarize_runs(
    plans: list[Any],
    checkpoint: Callable[..., object],
) -> tuple[list[_EvaluationPlanSummary], set[str], int]:
    """Read completion and available splits without loading model weights."""
    summaries: list[_EvaluationPlanSummary] = []
    evaluation_splits: set[str] = set()
    for plan_idx, plan in enumerate(plans):
        checkpoint(
            f"Reading evaluation plan {plan_idx + 1} of {len(plans)}",
            completed=plan_idx,
            total=len(plans),
        )
        plan_identity = EvaluationPlanIdentity(plan_index=plan_idx)
        runs = list(plan.get_plans())
        completed_splits: set[str] = set()
        finished_count = 0
        run_summaries: list[_EvaluationRunSummary] = []
        for run_index, run in enumerate(runs):
            checkpoint(
                (f"Reading evaluation run {run_index + 1} of {len(runs)}"),
                completed=run_index,
                total=len(runs),
            )
            run_finished = bool(run.is_finished())
            run_splits = list(run.get_available_evaluation_splits())
            if run_finished:
                finished_count += 1
                completed_splits.update(run_splits)
            run_summaries.append(
                {
                    "identity": EvaluationRunIdentity(
                        plan=plan_identity,
                        run_index=run_index,
                    ).to_dict(),
                    "name": result_name(run, f"Repeat-{run_index}"),
                    "finished": run_finished,
                    "evaluation_split": str(
                        getattr(
                            run.get_eval_record(),
                            "evaluation_split",
                            None,
                        )
                        or "unknown"
                    ),
                    "evaluation_splits": run_splits,
                }
            )
        evaluation_splits.update(completed_splits)
        summaries.append(
            {
                "identity": plan_identity.to_dict(),
                "name": result_name(plan, f"Plan {plan_idx + 1}"),
                "run_count": len(runs),
                "finished_run_count": finished_count,
                "evaluation_splits": sorted(completed_splits),
                "runs": run_summaries,
            }
        )
        checkpoint(
            f"Evaluation plan {plan_idx + 1} ready",
            completed=plan_idx + 1,
            total=len(plans),
        )
    finished_total = sum(item["finished_run_count"] for item in summaries)
    return summaries, evaluation_splits, finished_total
