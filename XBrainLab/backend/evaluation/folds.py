"""Group completed CV runs and verify saved predictions against their test masks."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import numpy as np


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

    return [
        cohort
        for cohort in sorted(cohorts.values(), key=lambda value: value[0][0])
        if len(cohort) >= 2
    ]


def cross_fold_sample_count(
    cohort: list[tuple[int, Any]],
    run_lists: list[list[Any]],
    *,
    run_index: int,
) -> int | None:
    masks: list[np.ndarray] = []
    output_width: int | None = None
    class_labels: dict[Any, Any] | None = None
    mask_shape: tuple[int, ...] | None = None
    sample_count = 0
    for (_plan_index, plan), runs in zip(cohort, run_lists, strict=True):
        run = runs[run_index]
        if not run_finished(run):
            return None
        plan_dataset = getattr(plan, "dataset", None)
        dataset = getattr(run, "dataset", None) or plan_dataset
        if dataset is not plan_dataset:
            return None
        mask = np.asarray(getattr(dataset, "test_mask", None))
        if mask.ndim != 1 or mask.dtype.kind != "b" or not mask.any():
            return None
        if mask_shape is None:
            mask_shape = mask.shape
        elif mask.shape != mask_shape:
            return None
        record = run.get_evaluation_record_for_split("test")
        if record is None:
            return None
        labels = np.asarray(getattr(record, "label", None))
        outputs = np.asarray(getattr(record, "output", None))
        expected_count = int(np.count_nonzero(mask))
        if (
            labels.ndim != 1
            or outputs.ndim != 2
            or labels.shape[0] != expected_count
            or outputs.shape[0] != expected_count
        ):
            return None
        if output_width is None:
            output_width = int(outputs.shape[1])
        elif outputs.shape[1] != output_width:
            return None
        current_labels = dict(run_class_labels(run, plan))
        if not current_labels or len(current_labels) != output_width:
            return None
        if class_labels is None:
            class_labels = current_labels
        elif current_labels != class_labels:
            return None
        if any(np.any(mask & previous) for previous in masks):
            return None
        masks.append(mask)
        sample_count += expected_count
    return sample_count if sample_count > 0 else None
