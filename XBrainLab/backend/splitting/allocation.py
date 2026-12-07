"""Dataset generator module for creating train/val/test splits from epoch data."""

from collections.abc import Iterator
from itertools import islice, product
from typing import NoReturn
from uuid import uuid4

import numpy as np

from ..dataset.dataset import Dataset
from ..dataset.epochs import Epochs
from ..utils import validate_type
from ..utils.filesystem_identity import validate_filesystem_metadata
from .config import DataSplittingConfig
from .cross_validation import allocate_group_folds, repair_group_folds
from .options import (
    VALIDATION_SPLIT_TYPES,
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)

MAX_CV_LOCAL_REPAIR_ATTEMPTS = 256
MAX_PAIRED_LOCAL_REPAIR_ATTEMPTS = 256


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

    def _generate_folds(self) -> Iterator[Dataset]:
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
        validation = self.config.validation_rule
        if (
            self.config.train_type == TrainingType.IND
            and test_splitter.split_type == SplitByType.SUBJECT
        ):
            raise ValueError("Individual training cannot split by Subject")
        if (
            validation is not None
            and validation.split_type.value
            not in (VALIDATION_SPLIT_TYPES[test_splitter.split_type.value])
        ):
            raise ValueError("Validation must use the same or a finer unit than Test")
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
        if fold_count == 1 and self.config.validation_rule is not None:
            folds = [self._paired_masks(scope)]
        else:
            folds = [
                (test, self._validation_mask(scope, test))
                for test in self._test_folds(splitter, scope, fold_count)
            ]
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
            return self.epoch_data.get_trial_group_list()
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
            if splitter.split_unit == SplitUnit.KFOLD:
                raise ValueError("K Fold requires cross-validation")
            return 1
        if splitter.split_unit != SplitUnit.KFOLD:
            raise ValueError("Cross-validation test split must use K Fold")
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

    def _test_folds(
        self, splitter, scope: np.ndarray, fold_count: int
    ) -> list[np.ndarray]:
        if fold_count == 1:
            selected = self._select_with_retries(splitter, scope, None, "test")
            return [self._mask_for_keys(splitter, scope, selected)]
        labels = self.epoch_data.get_label_list()
        scope_labels = labels[scope]
        all_labels = set(scope_labels.tolist())

        def group_labels(key: int) -> np.ndarray:
            self._raise_if_interrupted()
            return labels[self._mask_for_keys(splitter, scope, [key])]

        def train_classes_complete(fold_keys: list[int]) -> bool:
            test_mask = self._mask_for_keys(splitter, scope, fold_keys)
            remainder = scope & ~test_mask
            if set(labels[remainder].tolist()) != all_labels:
                return False
            try:
                validation = self._validation_mask(scope, test_mask)
            except ValueError:
                return False
            return set(labels[remainder & ~validation].tolist()) == all_labels

        keys = self._ordered_keys(self._target_values(splitter), scope)
        partitions = allocate_group_folds(keys, fold_count, scope_labels, group_labels)
        repair_group_folds(
            partitions,
            is_complete=train_classes_complete,
            check_interrupted=self._raise_if_interrupted,
            max_attempts=MAX_CV_LOCAL_REPAIR_ATTEMPTS,
        )
        return [self._mask_for_keys(splitter, scope, group) for group in partitions]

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

    def _selection_offsets(
        self,
        splitter,
        scope: np.ndarray,
        excluded: np.ndarray | None = None,
    ) -> list[int]:
        """Try distinct class supports before spending retries on equivalent starts."""
        values = self._target_values(splitter)
        candidates = self._ordered_keys(values, scope, excluded)
        supports: dict[int, set[int]] = {key: set() for key in candidates}
        labels = self.epoch_data.get_label_list()
        for key, label in zip(values[scope], labels[scope], strict=True):
            if int(key) in supports:
                supports[int(key)].add(int(label))
        seen = set()
        diverse, repeated = [], []
        for index, key in enumerate(candidates):
            support = frozenset(supports[key])
            # Zero means the ordinary proportional greedy pass; len(candidates)
            # forces the first seeded key after rotating back to its position.
            offset = index or len(candidates)
            if support in seen:
                repeated.append(offset)
            else:
                diverse.append(offset)
                seen.add(support)
        return [0, *diverse, *repeated][:32]

    def _select_with_retries(
        self,
        splitter,
        scope: np.ndarray,
        excluded: np.ndarray | None,
        partition: str,
        requested_count: int | None = None,
    ) -> list[int]:
        last_error = None
        for offset in self._selection_offsets(splitter, scope, excluded):
            self._raise_if_interrupted()
            try:
                return self._select_non_cv_keys(
                    splitter,
                    scope,
                    excluded,
                    partition,
                    requested_count=requested_count,
                    candidate_offset=offset,
                )
            except ValueError as error:
                last_error = error
        raise ValueError(
            f"{partition.title()} split is infeasible at the requested group count "
            f"while preserving all training classes: {last_error}"
        ) from last_error

    def _select_non_cv_keys(
        self,
        splitter,
        scope: np.ndarray,
        excluded: np.ndarray | None,
        partition: str,
        requested_count: int | None = None,
        candidate_offset: int = 0,
    ) -> list[int]:
        desired = (
            self._requested_count(splitter, scope)
            if requested_count is None
            else requested_count
        )
        values = self._target_values(splitter)
        candidates = self._ordered_keys(values, scope, excluded)
        if candidates and candidate_offset:
            offset = candidate_offset % len(candidates)
            candidates = candidates[offset:] + candidates[:offset]
        if desired <= 0 or desired >= len(candidates):
            raise ValueError(
                f"{partition.title()} cannot allocate {desired} of "
                f"{len(candidates)} available groups and keep train non-empty"
            )
        labels = self.epoch_data.get_label_list()
        all_labels = sorted(set(labels[scope].tolist()))
        label_positions = {label: index for index, label in enumerate(all_labels)}
        candidate_positions = {key: index for index, key in enumerate(candidates)}
        group_label_counts = np.zeros((len(candidates), len(all_labels)), dtype=int)
        group_sizes = np.zeros(len(candidates), dtype=int)
        remaining_label_counts = np.zeros(len(all_labels), dtype=int)
        excluded_scope = np.zeros_like(scope) if excluded is None else excluded
        # Summarize once: candidates are disjoint and never overlap Test.
        # Subtracting their counts checks train class coverage without rebuilding
        # one full epoch mask per candidate at every allocation step.
        for value, label, is_excluded in zip(
            values[scope], labels[scope], excluded_scope[scope], strict=True
        ):
            label_position = label_positions[label]
            if not is_excluded:
                remaining_label_counts[label_position] += 1
            candidate_position = candidate_positions.get(int(value))
            if candidate_position is None:
                continue
            group_sizes[candidate_position] += 1
            group_label_counts[candidate_position, label_position] += 1
        selected: list[int] = []
        selected_positions: set[int] = set()
        selected_label_counts = np.zeros(len(all_labels), dtype=int)
        # Same-unit validation retains the original source distribution; finer
        # validation receives a remainder scope from _validation_mask.
        _, source_counts = np.unique(labels[scope], return_counts=True)
        source_proportions = source_counts / source_counts.sum()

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
        if candidate_offset and not select_if_class_complete(0):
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
                        admissible_positions,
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
        for offset in self._selection_offsets(test, scope):
            self._raise_if_interrupted()
            test_keys = None
            try:
                test_keys = self._select_non_cv_keys(
                    test,
                    scope,
                    None,
                    "test",
                    requested_count=test_count,
                    candidate_offset=offset,
                )
                test_mask = self._mask_for_keys(test, scope, test_keys)
                return test_mask, self._validation_mask(scope, test_mask)
            except ValueError as error:
                last_error = error
                if repair_keys is None and test_keys is not None:
                    repair_keys = test_keys
        if repair_keys is not None:
            repaired = self._repair_paired_masks(scope, repair_keys)
            if repaired is not None:
                return repaired
        raise ValueError(
            "Test / validation split is infeasible at the requested group counts "
            f"while preserving all training classes: {last_error}"
        ) from last_error

    def _repair_paired_masks(
        self, scope: np.ndarray, test_keys: list[int]
    ) -> tuple[np.ndarray, np.ndarray] | None:
        """Repair a failed paired split with bounded, count-preserving Test swaps.

        Greedy Test allocation can consume groups needed to leave class-complete
        Train after Validation. Try a local alternative only after the ordinary
        retries fail, preserving all already-successful allocations.
        """
        self._raise_if_interrupted()
        test = self.config.test_rule
        keys, group_indices = np.unique(
            self._target_values(test)[scope], return_inverse=True
        )
        labels, label_indices, source_counts = np.unique(
            self.epoch_data.get_label_list()[scope],
            return_inverse=True,
            return_counts=True,
        )
        group_counts = np.zeros((len(keys), len(labels)), dtype=int)
        np.add.at(group_counts, (group_indices, label_indices), 1)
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
            if train_capacity * maximum_support < len(labels):
                return None
        positions = {int(key): index for index, key in enumerate(keys)}
        selected = set(test_keys)
        remaining = [
            key
            for key in self._ordered_keys(self._target_values(test), scope)
            if key not in selected
        ]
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
        if splitter.split_unit not in (SplitUnit.RATIO, SplitUnit.NUMBER):
            raise ValueError("Validation supports only Ratio or Number")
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
