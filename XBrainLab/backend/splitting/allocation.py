"""Dataset generator module for creating train/val/test splits from epoch data."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import islice, product
from typing import Any, NoReturn
from uuid import uuid4

import numpy as np

from ..dataset.dataset import Dataset
from ..dataset.epochs import Epochs
from ..utils import validate_type
from ..utils.filesystem_identity import validate_filesystem_metadata
from .config import DataSplittingConfig
from .cross_validation import FoldMasks, allocate_group_folds, repair_group_folds
from .options import (
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)

MAX_CV_LOCAL_REPAIR_ATTEMPTS = 256
MAX_PAIRED_LOCAL_REPAIR_ATTEMPTS = 256


def generated_datasets(
    result: object, *, preview_generator: Any | None = None
) -> list[Dataset]:
    """Detach the fold list. Only previews may use a generator's stored folds."""
    if preview_generator is not None:
        if not isinstance(result, Sequence):
            return list(getattr(preview_generator, "datasets", []) or [])
    elif not isinstance(result, list):
        raise RuntimeError("Dataset generator returned an invalid prepared result.")
    return list(result)


@dataclass(frozen=True)
class _GroupCounts:
    """Seed-ordered groups and class counts shared by every retry in one scope."""

    keys: list[int]
    counts: np.ndarray
    source: np.ndarray
    remaining: np.ndarray

    def offsets(self) -> list[int]:
        """Prioritize different class supports, then retry equivalent starts."""
        seen = set()
        diverse, repeated = [], []
        for index, counts in enumerate(self.counts):
            support = (counts > 0).tobytes()
            # Offset zero leaves the greedy pass unconstrained. A full rotation
            # forces the first seeded group without changing the tie order.
            offset = index or len(self.keys)
            if support in seen:
                repeated.append(offset)
            else:
                diverse.append(offset)
                seen.add(support)
        return [0, *diverse, *repeated][:32]


class DatasetGenerator:
    """Publish the reviewed folds only after every training scope succeeds."""

    def __init__(self, epoch_data: Epochs, config: DataSplittingConfig):
        validate_type(epoch_data, Epochs, "epoch_data")
        validate_type(config, DataSplittingConfig, "config")
        self.epoch_data = epoch_data
        self.config = config
        self.datasets: list[Dataset] = []
        self.interrupted = False
        self.preview_failed = False
        self._trial_groups: np.ndarray | None = None

    def _generate_folds(self) -> Iterator[Dataset]:
        self.config.validate_strategy(
            self.config.test_rule, self.config.validation_rule
        )
        if self.config.train_type == TrainingType.FULL:
            scope = np.ones(self.epoch_data.get_data_length(), dtype=bool)
            yield from self._folds_for_scope("Fold", scope)
        elif self.config.train_type == TrainingType.IND:
            for subject_idx in self.epoch_data.get_subject_index_list():
                self._raise_if_interrupted()
                name = self.epoch_data.get_subject_name(subject_idx)
                validate_filesystem_metadata(name, field="subject metadata")
                scope = self.epoch_data.pick_subject_mask_by_idx(subject_idx)
                yield from self._folds_for_scope(f"Subject-{name}", scope)
        else:
            raise NotImplementedError

    def _folds_for_scope(
        self, name_prefix: str, scope: np.ndarray
    ) -> Iterator[Dataset]:
        """Materialize every fold within a single training scope."""
        self._raise_if_interrupted()
        if not scope.any():
            raise ValueError("Split scope is empty")
        test_splitter = self.config.test_rule
        scopes = (
            [scope]
            if self.config.train_type == TrainingType.IND
            or test_splitter.split_type == SplitByType.SUBJECT
            else self._subject_scopes(scope)
        )
        combined_folds: list[tuple[np.ndarray, np.ndarray]] = []
        for allocation_scope in scopes:
            try:
                subject_folds = self._scope_folds(test_splitter, allocation_scope)
            except ValueError as error:
                self._raise_scope_error(allocation_scope, error)
            if not combined_folds:
                combined_folds = subject_folds
            else:
                for (test, validation), (subject_test, subject_validation) in zip(
                    combined_folds, subject_folds, strict=True
                ):
                    np.logical_or(test, subject_test, out=test)
                    np.logical_or(validation, subject_validation, out=validation)
        cross_validation_cohort_id = (
            uuid4().hex if self.config.is_cross_validation else None
        )
        for group_idx, (test_mask, validation_mask) in enumerate(combined_folds):
            self._raise_if_interrupted()
            dataset = Dataset(self.epoch_data, self.config, scope=scope)
            dataset.set_name(f"{name_prefix}_{group_idx}")
            if cross_validation_cohort_id is not None:
                dataset.set_cross_validation_cohort_id(cross_validation_cohort_id)
            dataset.set_test(test_mask)
            if validation_mask.any():
                dataset.set_val(validation_mask)
            dataset.set_remaining_to_train()
            self._validate_partition(dataset, scope)
            yield dataset

    def _subject_scopes(self, scope: np.ndarray) -> Iterator[np.ndarray]:
        subjects = self.epoch_data.get_subject_list()
        for subject in np.unique(subjects[scope]):
            self._raise_if_interrupted()
            yield scope & (subjects == subject)

    def _raise_scope_error(self, scope: np.ndarray, error: ValueError) -> NoReturn:
        subjects = np.unique(self.epoch_data.get_subject_list()[scope])
        context = (
            f"Subject {self.epoch_data.get_subject_name(int(subjects[0]))}"
            if len(subjects) == 1
            else "Full subject scope"
        )
        raise ValueError(f"{context}: {error}") from error

    def _scope_folds(
        self, splitter, scope: np.ndarray
    ) -> list[tuple[np.ndarray, np.ndarray]]:
        fold_count = self._fold_count(splitter, scope)
        if fold_count > 1:
            folds = self._cross_validation_folds(splitter, scope, fold_count)
        elif self.config.validation_rule is not None:
            folds = [self._paired_masks(scope)]
        else:
            keys = self._select_with_retries(splitter, scope, None, "test")
            test = self._mask_for_keys(splitter, scope, keys)
            folds = [(test, np.zeros_like(scope))]
        labels = self.epoch_data.get_label_list()
        for test, validation in folds:
            train = scope & ~test & ~validation
            if not test.any() or not train.any():
                raise ValueError("Test and train partitions must be non-empty")
            if set(labels[train].tolist()) != set(labels[scope].tolist()):
                raise ValueError("Training split is missing one or more classes")
        return folds

    def _ordered_keys(
        self, values: np.ndarray, scope: np.ndarray, excluded: np.ndarray | None = None
    ) -> list[int]:
        """Exclude groups after seeding to preserve their relative order."""
        subjects = self.epoch_data.get_subject_list()[scope]
        seed = np.random.SeedSequence([self.config.seed, int(subjects.min())])
        keys = (
            np.random.default_rng(seed).permutation(self._keys(values, scope)).tolist()
        )
        if excluded is None:
            return keys
        blocked = set(values[scope & excluded].tolist())
        return [key for key in keys if key not in blocked]

    def _target_values(self, splitter) -> np.ndarray:
        split_type = splitter.split_type
        if split_type in (SplitByType.TRIAL, ValSplitByType.TRIAL):
            # Epochs returns a detached array. Share it within this allocation only.
            if self._trial_groups is None:
                self._trial_groups = self.epoch_data.get_trial_group_list()
            return self._trial_groups
        if split_type in (SplitByType.SESSION, ValSplitByType.SESSION):
            # Allocation scopes isolate subjects; equal labels on different
            # subjects never force them into the same partition. Runs are not sessions.
            return self.epoch_data.get_session_list()
        if split_type in (SplitByType.SUBJECT, ValSplitByType.SUBJECT):
            return self.epoch_data.get_subject_list()
        raise ValueError(f"Unsupported split type: {split_type.value}")

    @staticmethod
    def _keys(values: np.ndarray, scope: np.ndarray) -> list[int]:
        return sorted(int(value) for value in np.unique(values[scope]))

    def _mask_for_keys(
        self, splitter, scope: np.ndarray, keys: list[int]
    ) -> np.ndarray:
        return scope & np.isin(self._target_values(splitter), keys)

    def _fold_count(self, splitter, scope: np.ndarray) -> int:
        if not self.config.is_cross_validation:
            return 1
        count = int(splitter.get_value())
        groups = self._keys(self._target_values(splitter), scope)
        if count < 2 or count > len(groups):
            if splitter.split_type == SplitByType.TRIAL:
                raise ValueError(
                    f"K-fold trial split requires at least {count} atomic groups; "
                    f"found {len(groups)}.",
                )
            raise ValueError(
                f"K Fold requires 2 to {len(groups)} groups in every split scope",
            )
        return count

    def _cross_validation_folds(
        self, splitter, scope: np.ndarray, fold_count: int
    ) -> list[FoldMasks]:
        groups = self._group_counts(splitter, scope)
        partitions = allocate_group_folds(
            groups.keys, fold_count, groups.counts, self._raise_if_interrupted
        )
        labels = self.epoch_data.get_label_list()
        all_labels = set(labels[scope].tolist())

        def evaluate(keys: list[int]) -> FoldMasks | None:
            test = self._mask_for_keys(splitter, scope, keys)
            remainder = scope & ~test
            if set(labels[remainder].tolist()) != all_labels:
                return None
            try:
                validation = self._validation_mask(scope, test)
            except ValueError:
                return None
            if set(labels[remainder & ~validation].tolist()) != all_labels:
                return None
            return test, validation

        masks = repair_group_folds(
            partitions,
            evaluate=evaluate,
            check_interrupted=self._raise_if_interrupted,
            max_attempts=MAX_CV_LOCAL_REPAIR_ATTEMPTS,
        )
        folds = []
        for keys, pair in zip(partitions, masks, strict=True):
            if pair is None:
                # Surface the original validation error in fold order after repair.
                test = self._mask_for_keys(splitter, scope, keys)
                folds.append((test, self._validation_mask(scope, test)))
            else:
                folds.append(pair)
        return folds

    def _requested_count(self, splitter, scope: np.ndarray) -> int:
        total = len(self._keys(self._target_values(splitter), scope))
        unit = splitter.split_unit
        if unit == SplitUnit.NUMBER:
            count = int(splitter.get_value())
        elif unit == SplitUnit.RATIO:
            count = max(1, int(float(splitter.get_value()) * total))
        else:
            raise ValueError("Only Ratio and Number are valid outside K Fold")
        if count >= total:
            raise ValueError(
                f"Requested {count} groups but scope contains {total}; "
                "train must retain at least one group"
            )
        return count

    def _group_counts(
        self, splitter, scope: np.ndarray, excluded: np.ndarray | None = None
    ) -> _GroupCounts:
        values = self._target_values(splitter)
        keys = self._ordered_keys(values, scope, excluded)
        positions = {key: index for index, key in enumerate(keys)}
        labels, label_indices, source = np.unique(
            self.epoch_data.get_label_list()[scope],
            return_inverse=True,
            return_counts=True,
        )
        counts = np.zeros((len(keys), len(labels)), dtype=int)
        # Same-unit validation excludes entire test groups but scores against
        # the original distribution. Finer validation already has a reduced scope.
        for key, label in zip(values[scope], label_indices, strict=True):
            position = positions.get(int(key))
            if position is not None:
                counts[position, label] += 1
        remaining = (
            source
            if excluded is None
            else np.bincount(label_indices[~excluded[scope]], minlength=len(labels))
        )
        return _GroupCounts(keys, counts, source, remaining)

    def _select_with_retries(
        self,
        splitter,
        scope: np.ndarray,
        excluded: np.ndarray | None,
        partition: str,
    ) -> list[int]:
        self._raise_if_interrupted()
        last_error = None
        try:
            desired = self._requested_count(splitter, scope)
        except ValueError as error:
            last_error = error
        else:
            groups = self._group_counts(splitter, scope, excluded)
            for offset in groups.offsets():
                self._raise_if_interrupted()
                try:
                    return self._select_non_cv_keys(groups, desired, partition, offset)
                except ValueError as error:
                    last_error = error
        raise ValueError(
            f"{partition.title()} split is infeasible at the requested group count "
            f"while preserving all training classes: {last_error}"
        ) from last_error

    def _select_non_cv_keys(
        self, groups: _GroupCounts, desired: int, partition: str, candidate_offset: int
    ) -> list[int]:
        candidates = groups.keys
        if desired <= 0 or desired >= len(candidates):
            raise ValueError(
                f"{partition.title()} cannot allocate {desired} of "
                f"{len(candidates)} available groups and keep train non-empty"
            )
        group_label_counts = groups.counts
        # Rotate the seed-order tie breaker, leaving the counts in place.
        tie_order = (np.arange(len(candidates)) - candidate_offset) % len(candidates)
        group_sizes = group_label_counts.sum(axis=1)
        remaining_label_counts = groups.remaining
        selected: list[int] = []
        selected_positions: set[int] = set()
        selected_label_counts = np.zeros_like(groups.source)
        source_proportions = groups.source / groups.source.sum()

        def select_if_class_complete(candidate_position: int) -> bool:
            nonlocal remaining_label_counts
            proposed_remaining = (
                remaining_label_counts - group_label_counts[candidate_position]
            )
            if np.any(proposed_remaining <= 0):
                return False
            remaining_label_counts = proposed_remaining
            selected_label_counts[:] += group_label_counts[candidate_position]
            selected_positions.add(candidate_position)
            selected.append(candidates[candidate_position])
            return True

        # Retry a different first group when proportional greedy selection gets
        # stuck. Counts stay fixed; this is a bounded repair, not a solver.
        if candidate_offset and not select_if_class_complete(
            candidate_offset % len(candidates)
        ):
            raise ValueError(
                f"{partition.title()} split is infeasible while preserving "
                "all training classes",
            )
        while len(selected) < desired:
            self._raise_if_interrupted()
            # Train class coverage is a hard admission constraint.  Vectorized
            # scoring preserves source class proportions while allowing prompt
            # cancellation at each allocation boundary.
            class_complete = np.all(
                remaining_label_counts - group_label_counts > 0,
                axis=1,
            )
            if selected_positions:
                class_complete[list(selected_positions)] = False
            if not np.any(class_complete):
                raise ValueError(
                    f"{partition.title()} split is infeasible while preserving "
                    "all training classes",
                )
            proposed_label_counts = selected_label_counts + group_label_counts
            expected_counts = (
                proposed_label_counts.sum(axis=1, keepdims=True) * source_proportions
            )
            class_imbalance = np.abs(proposed_label_counts - expected_counts).sum(
                axis=1
            )
            admissible_positions = np.flatnonzero(class_complete)
            position = admissible_positions[
                np.lexsort(
                    (
                        tie_order[admissible_positions],
                        group_sizes[admissible_positions],
                        class_imbalance[admissible_positions],
                    )
                )[0]
            ]
            select_if_class_complete(int(position))
        return selected

    def _paired_masks(self, scope: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Retry group choices with fixed targets; never change requested ratios."""
        test = self.config.test_rule
        validation = self.config.validation_rule
        if validation is None:
            raise ValueError("Paired allocation requires validation")
        test_count = self._requested_count(test, scope)
        same_unit = test.split_type.value == validation.split_type.value
        if same_unit:
            validation_count = self._requested_count(validation, scope)
            if test_count + validation_count >= len(
                self._keys(self._target_values(test), scope)
            ):
                raise ValueError(
                    "Requested test and validation groups cannot leave non-empty train"
                )
        last_error = None
        repair_keys = None
        self._raise_if_interrupted()
        groups = self._group_counts(test, scope)
        for offset in groups.offsets():
            self._raise_if_interrupted()
            test_keys = None
            try:
                test_keys = self._select_non_cv_keys(groups, test_count, "test", offset)
                test_mask = self._mask_for_keys(test, scope, test_keys)
                return test_mask, self._validation_mask(scope, test_mask)
            except ValueError as error:
                last_error = error
                if repair_keys is None and test_keys is not None:
                    repair_keys = test_keys
        if repair_keys is not None:
            repaired = self._repair_paired_masks(scope, repair_keys, groups)
            if repaired is not None:
                return repaired
        raise ValueError(
            "Test / validation split is infeasible at the requested group counts "
            f"while preserving all training classes: {last_error}"
        ) from last_error

    def _repair_paired_masks(
        self, scope: np.ndarray, test_keys: list[int], groups: _GroupCounts
    ) -> tuple[np.ndarray, np.ndarray] | None:
        """Repair a failed paired split with bounded, count-preserving Test swaps.

        Greedy Test allocation can consume groups needed to leave class-complete
        Train after Validation. Try a local alternative only after the ordinary
        retries fail, preserving all already-successful allocations.
        """
        self._raise_if_interrupted()
        test = self.config.test_rule
        keys, group_counts, source_counts = groups.keys, groups.counts, groups.source
        validation = self.config.validation_rule
        if (
            validation is not None
            and validation.split_type.value == test.split_type.value
        ):
            train_capacity = (
                len(keys) - len(test_keys) - self._requested_count(validation, scope)
            )
            maximum_support = int(np.count_nonzero(group_counts, axis=1).max())
            # Even disjoint class supports cannot cover every class within this
            # exact Train capacity. Avoid repeating expensive Validation searches
            # for swaps that cannot possibly repair the split.
            if train_capacity * maximum_support < len(source_counts):
                return None
        positions = {int(key): index for index, key in enumerate(keys)}
        selected = set(test_keys)
        remaining = [key for key in keys if key not in selected]
        test_counts = group_counts[[positions[key] for key in test_keys]].sum(axis=0)
        proportions = source_counts / source_counts.sum()
        candidates = []
        # Each pair generates a different Test set; no full-mask candidate cache
        # or repeated swap spends the bounded repair budget.
        for order, (removed, added) in enumerate(
            islice(product(test_keys, remaining), MAX_PAIRED_LOCAL_REPAIR_ATTEMPTS)
        ):
            self._raise_if_interrupted()
            counts = (
                test_counts
                - group_counts[positions[removed]]
                + group_counts[positions[added]]
            )
            if np.any(source_counts - counts <= 0):
                continue
            deviation = float(np.abs(counts - counts.sum() * proportions).sum())
            candidates.append((deviation, order, removed, added))
        # Retain the source-proportion objective among the bounded alternatives;
        # seeded allocation order settles equal scores. Validation still uses its
        # existing scope, counts, class policy and proportional allocator.
        for _, _, removed, added in sorted(candidates):
            self._raise_if_interrupted()
            swapped = [key for key in test_keys if key != removed] + [added]
            test_mask = self._mask_for_keys(test, scope, swapped)
            try:
                validation_mask = self._validation_mask(scope, test_mask)
            except ValueError:
                continue
            return test_mask, validation_mask
        return None

    def _validation_mask(self, scope: np.ndarray, test_mask: np.ndarray) -> np.ndarray:
        splitter = self.config.validation_rule
        if splitter is None:
            return np.zeros_like(scope)
        test = self.config.test_rule
        same_unit = splitter.split_type.value == test.split_type.value
        remainder = scope & ~test_mask
        # A finer validation unit counts the remaining data. Under Subject Test,
        # Trial / Session validation still owns one independent scope per person.
        scopes = (
            self._subject_scopes(remainder)
            if test.split_type == SplitByType.SUBJECT and not same_unit
            else [scope if same_unit else remainder]
        )
        result = np.zeros_like(scope)
        for validation_scope in scopes:
            try:
                selected = self._select_with_retries(
                    splitter,
                    validation_scope,
                    test_mask,
                    "validation",
                )
            except ValueError as error:
                self._raise_scope_error(validation_scope, error)
            result |= self._mask_for_keys(splitter, validation_scope, selected)
        if not result.any():
            raise ValueError("Validation partition must be non-empty")
        return result

    def _validate_partition(self, dataset: Dataset, scope: np.ndarray) -> None:
        if not dataset.test_mask.any() or not dataset.train_mask.any():
            raise ValueError("Test and train partitions must be non-empty")
        if self.config.validation_rule is not None and not dataset.val_mask.any():
            raise ValueError("Validation partition must be non-empty")
        labels = self.epoch_data.get_label_list()
        if set(labels[dataset.train_mask].tolist()) != set(labels[scope].tolist()):
            raise ValueError("Training split is missing one or more classes")

    def generate(self) -> list[Dataset]:
        """Return a complete split, or retain the empty result on failure."""
        if self.preview_failed:
            raise ValueError(
                "Dataset generation is not clean. Reset the generator and try again."
            )
        if not self.datasets:
            try:
                self._raise_if_interrupted()
                folds = list(self._generate_folds())
                self._raise_if_interrupted()
                if not folds:
                    raise ValueError("No datasets were generated.")  # noqa: TRY301
            except BaseException:
                self.preview_failed = True
                raise
            finally:
                self._trial_groups = None
            self.datasets = folds
        return self.datasets

    def set_interrupt(self) -> None:
        """Set the interrupt flag to break the dataset generation."""
        self.preview_failed = True
        self.interrupted = True

    def _raise_if_interrupted(self) -> None:
        """Stop at bounded allocation boundaries after an owner cancellation."""
        if self.interrupted:
            raise KeyboardInterrupt
