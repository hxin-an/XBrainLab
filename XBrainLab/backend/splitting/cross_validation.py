"""Deterministic allocation and bounded repair of cross-validation groups."""

from collections.abc import Callable, Iterator, Sequence
from itertools import islice, product

import numpy as np


def allocate_group_folds(
    keys: Sequence[int],
    fold_count: int,
    scope_labels: np.ndarray,
    group_labels: Callable[[int], np.ndarray],
) -> list[list[int]]:
    """Keep exact fold capacities and place each group in its supplied seed order."""
    base, remainder = divmod(len(keys), fold_count)
    classes, counts = np.unique(scope_labels, return_counts=True)
    proportions = counts / counts.sum()
    partitions: list[list[int]] = [[] for _ in range(fold_count)]
    fold_counts = np.zeros((fold_count, len(classes)), dtype=int)

    for key in keys:
        labels = group_labels(key)
        group_counts = np.asarray([np.count_nonzero(labels == cls) for cls in classes])
        scores = []
        for index, partition in enumerate(partitions):
            capacity = base + int(index < remainder)
            if len(partition) < capacity:
                proposed = fold_counts[index] + group_counts
                deviation = float(np.abs(proposed - proposed.sum() * proportions).sum())
                scores.append((deviation, len(partition), index))
        fold = min(scores)[2]
        partitions[fold].append(key)
        fold_counts[fold] += group_counts
    return partitions


def _swap_positions(
    partitions: list[list[int]], complete: list[bool]
) -> Iterator[tuple[int, int, int, int]]:
    for left, ready in enumerate(complete):
        if ready:
            continue
        for right in range(len(partitions)):
            if right != left:
                for left_index, right_index in product(
                    range(len(partitions[left])), range(len(partitions[right]))
                ):
                    yield left, right, left_index, right_index


def repair_group_folds(
    partitions: list[list[int]],
    *,
    is_complete: Callable[[list[int]], bool],
    check_interrupted: Callable[[], None],
    max_attempts: int,
) -> None:
    """Keep the first improving swap; each attempt changes only its two folds."""
    complete = [is_complete(keys) for keys in partitions]
    remaining = max_attempts
    while remaining > 0 and not all(complete):
        check_interrupted()
        candidates = islice(_swap_positions(partitions, complete), remaining)
        for left, right, left_index, right_index in candidates:
            check_interrupted()
            remaining -= 1
            left_keys = partitions[left].copy()
            right_keys = partitions[right].copy()
            left_keys[left_index], right_keys[right_index] = (
                right_keys[right_index],
                left_keys[left_index],
            )
            left_ready = is_complete(left_keys)
            right_ready = is_complete(right_keys)
            if left_ready + right_ready > complete[left] + complete[right]:
                partitions[left], partitions[right] = left_keys, right_keys
                complete[left], complete[right] = left_ready, right_ready
                break
        else:
            break
