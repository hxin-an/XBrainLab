"""Group completed CV runs and verify saved predictions against their test masks."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

import numpy as np

from .results import (
    EvaluationCrossFoldChoice,
    EvaluationCrossFoldIdentity,
    EvaluationPlanIdentity,
    EvaluationRunIdentity,
)

EvaluationTargets = tuple[tuple[Any, Any, Any], ...]


def run_finished(run: Any) -> bool:
    checker = getattr(run, "is_finished", None)
    return bool(checker()) if callable(checker) else False


def run_class_labels(run: Any, plan: Any) -> Mapping[Any, Any]:
    dataset = getattr(run, "dataset", None) or getattr(plan, "dataset", None)
    epoch_getter = getattr(dataset, "get_epoch_data", None)
    if not callable(epoch_getter):
        return {}
    epoch_data = epoch_getter()
    labels = getattr(epoch_data, "label_map", {})
    return labels if isinstance(labels, Mapping) else {}


def cross_fold_cohorts(plans: Iterable[Any]) -> list[list[tuple[int, Any]]]:
    cohorts: dict[tuple[int, int, str, str], list[tuple[int, Any]]] = {}
    for plan_index, plan in enumerate(plans):
        dataset = getattr(plan, "dataset", None)
        epoch_data = getattr(dataset, "epoch_data", None)
        config = getattr(dataset, "config", None)
        cohort_id = getattr(dataset, "cross_validation_cohort_id", None)
        training_round_id = getattr(plan, "training_round_id", None)
        if (
            dataset is None
            or epoch_data is None
            or config is None
            or not isinstance(cohort_id, str)
            or not cohort_id
            or getattr(config, "is_cross_validation", False) is not True
        ):
            continue
        round_key = (
            training_round_id
            if isinstance(training_round_id, str) and training_round_id
            else "legacy-training-round"
        )
        cohorts.setdefault(
            (id(epoch_data), id(config), cohort_id, round_key),
            [],
        ).append((plan_index, plan))

    return [cohort for cohort in cohorts.values() if len(cohort) >= 2]


def admitted_cross_fold_runs(
    plans: Iterable[Any], plan_runs: Callable[[Any], list[Any]]
) -> Iterator[tuple[EvaluationCrossFoldChoice, EvaluationTargets]]:
    """Keep each test mask bound to the exact predictions admitted for pooling."""
    cohorts = cross_fold_cohorts(plans)
    for position, cohort in enumerate(cohorts, start=1):
        display_name = "All Folds" if len(cohorts) == 1 else f"Fold Set {position}"
        run_lists = [plan_runs(plan) for _, plan in cohort]
        for index, runs in enumerate(zip(*run_lists, strict=False)):
            admitted = _admit_predictions(cohort, runs, index)
            if admitted is None:
                continue
            targets, sample_count = admitted
            members = tuple(
                EvaluationRunIdentity(EvaluationPlanIdentity(plan_index), index)
                for plan_index, _ in cohort
            )
            yield (
                EvaluationCrossFoldChoice(
                    identity=EvaluationCrossFoldIdentity(members),
                    display_name=display_name,
                    run_label=f"Run {index + 1}",
                    evaluation_splits=("test",),
                    fold_count=len(members),
                    sample_count=sample_count,
                ),
                targets,
            )


def _admit_predictions(
    cohort: list[tuple[int, Any]], runs: tuple[Any, ...], index: int
) -> tuple[EvaluationTargets, int] | None:
    seen_samples: np.ndarray | None = None
    sample_count = 0
    class_labels: dict[Any, Any] | None = None
    selected = []
    record_ids: set[int] = set()
    for (_, plan), run in zip(cohort, runs, strict=True):
        repeat = getattr(run, "repeat", index)
        if type(repeat) is not int or repeat != index or not run_finished(run):
            return None
        plan_dataset = getattr(plan, "dataset", None)
        dataset = getattr(run, "dataset", None) or plan_dataset
        if dataset is None or dataset is not plan_dataset:
            return None
        mask = np.asarray(getattr(dataset, "test_mask", None))
        if mask.ndim != 1 or mask.dtype.kind != "b" or not mask.any():
            return None
        record = run.get_evaluation_record_for_split("test")
        if record is None or id(record) in record_ids:
            return None
        record_ids.add(id(record))
        current_labels = dict(run_class_labels(run, plan))
        expected_count = int(np.count_nonzero(mask))
        if not _matches_test_data(
            record, dataset.epoch_data, mask, expected_count, len(current_labels)
        ):
            return None
        if class_labels is not None and current_labels != class_labels:
            return None
        class_labels = current_labels
        if seen_samples is None:
            seen_samples = mask.copy()
        elif mask.shape != seen_samples.shape or np.any(mask & seen_samples):
            return None
        else:
            seen_samples |= mask
        sample_count += expected_count
        selected.append((plan, run, record))
    return tuple(selected), sample_count


def _matches_test_data(
    record: Any, epochs: Any, mask: np.ndarray, expected_count: int, class_count: int
) -> bool:
    """The test loader visits the masked, already encoded epoch labels in order."""
    labels = np.asarray(getattr(record, "label", None))
    outputs = np.asarray(getattr(record, "output", None))
    if (
        not class_count
        or labels.shape != (expected_count,)
        or outputs.shape != (expected_count, class_count)
    ):
        return False
    get_labels = getattr(epochs, "get_label_list", None)
    if not callable(get_labels):
        return True  # Older result sources may expose only a class map.
    source = np.asarray(get_labels())
    return source.shape == mask.shape and np.array_equal(source[mask], labels)
