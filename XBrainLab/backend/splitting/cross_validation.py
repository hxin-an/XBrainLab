"""Deterministic allocation and bounded repair of cross-validation groups."""

from collections.abc import Callable, Iterator, Sequence
from itertools import islice, product

import numpy as np

FoldMasks = tuple[np.ndarray, np.ndarray]


def allocate_group_folds(
    keys: Sequence[int],
    fold_count: int,
    counts_by_group: np.ndarray,
    check_interrupted: Callable[[], None],
) -> list[list[int]]:
    """Keep exact fold capacities and place each group in its supplied seed order."""
    base, remainder = divmod(len(keys), fold_count)
    counts = counts_by_group.sum(axis=0)
    proportions = counts / counts.sum()
    partitions: list[list[int]] = [[] for _ in range(fold_count)]
    fold_counts = np.zeros((fold_count, len(counts)), dtype=int)

    for key, group_counts in zip(keys, counts_by_group, strict=True):
        check_interrupted()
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
    partitions: list[list[int]], masks: list[FoldMasks | None]
) -> Iterator[tuple[int, int, int, int]]:
    for left, ready in enumerate(masks):
        if ready is not None:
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
    evaluate: Callable[[list[int]], FoldMasks | None],
    check_interrupted: Callable[[], None],
    max_attempts: int,
) -> list[FoldMasks | None]:
    """Keep the first improving swap and the successful masks for publication."""
    masks = [evaluate(keys) for keys in partitions]
    remaining = max_attempts
    while remaining > 0 and any(pair is None for pair in masks):
        check_interrupted()
        candidates = islice(_swap_positions(partitions, masks), remaining)
        for left, right, left_index, right_index in candidates:
            check_interrupted()
            remaining -= 1
            left_keys = partitions[left].copy()
            right_keys = partitions[right].copy()
            left_keys[left_index], right_keys[right_index] = (
                right_keys[right_index],
                left_keys[left_index],
            )
            left_masks = evaluate(left_keys)
            right_masks = evaluate(right_keys)
            # Left is incomplete. Fix one side without breaking an existing fold.
            previous_ready = int(masks[right] is not None)
            new_ready = sum(pair is not None for pair in (left_masks, right_masks))
            if new_ready > previous_ready:
                partitions[left], partitions[right] = left_keys, right_keys
                masks[left], masks[right] = left_masks, right_masks
                break
        else:
            break
    return masks
