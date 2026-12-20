"""Dataset generator module for creating train/val/test splits from epoch data."""

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice, product
from typing import NoReturn
from uuid import uuid4

import numpy as np

from ..dataset.dataset import Dataset
from ..dataset.epochs import Epochs
from ..utils import validate_type
from ..utils.filesystem_identity import validate_filesystem_metadata
from .config import DataSplitter, DataSplittingConfig
from .cross_validation import (
    FoldMasks,
    allocate_group_folds,
    proportional_deviation,
    repair_group_folds,
)
from .options import (
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)

MAX_CV_LOCAL_REPAIR_ATTEMPTS = 256
MAX_PAIRED_LOCAL_REPAIR_ATTEMPTS = 256


def generated_datasets(result: object) -> list[Dataset]:
    """Detach the list returned by DatasetGenerator, never stale stored folds."""
    if not isinstance(result, list):
        raise RuntimeError("Dataset generator returned an invalid prepared result.")
    return list(result)


@dataclass(frozen=True)
class _GroupCounts:
    """Seed-ordered groups and class counts shared by every retry in one scope."""

    keys: list[int]
    counts: np.ndarray
    source: np.ndarray
    remaining: np.ndarray
    scope_size: int

    def excluding(self, selected: list[int]) -> "_GroupCounts":
        """Keep the original seed order and distribution for same-unit validation."""
        keys = np.asarray(self.keys)
        keep = ~np.isin(keys, selected)
        counts = self.counts[keep]
        return _GroupCounts(
            keys[keep].tolist(),
            counts,
            self.source,
            counts.sum(axis=0),
            self.scope_size,
        )

    def offsets(self) -> Iterator[int]:
        """Prioritize different class supports, then retry equivalent starts."""
        # The unconstrained pass usually succeeds. Only scan the supports on
        # failure, keeping at most the remaining 31 alternate starts.
        yield 0
        seen = set()
        repeated = []
        for index, counts in enumerate(self.counts):
            support = (counts > 0).tobytes()
            # A full rotation forces the first seeded group without changing ties.
            offset = index or len(self.keys)
            if support not in seen:
                yield offset
                seen.add(support)
                if len(seen) == 31:
                    return
            elif len(repeated) < 31:
                repeated.append(offset)
        yield from repeated[: 31 - len(seen)]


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
        combined_folds: list[FoldMasks] = []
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
        self, splitter: DataSplitter, scope: np.ndarray
    ) -> list[FoldMasks]:
        groups = self._group_counts(splitter, scope)
        if self.config.is_cross_validation:
            folds = self._cross_validation_folds(splitter, scope, groups)
        elif self.config.validation_rule is not None:
            folds = [self._paired_masks(scope, groups)]
        else:
            keys = self._select_with_retries(splitter, groups, "test")
            test = self._mask_for_keys(splitter, scope, keys)
            folds = [(test, np.zeros_like(scope))]
        for test, validation in folds:
            self._validate_partition(scope, test, validation)
        return folds

    def _target_values(self, splitter: DataSplitter) -> np.ndarray:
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

    def _mask_for_keys(
        self, splitter: DataSplitter, scope: np.ndarray, keys: list[int]
    ) -> np.ndarray:
        return scope & np.isin(self._target_values(splitter), keys)

    def _cross_validation_folds(
        self, splitter: DataSplitter, scope: np.ndarray, groups: _GroupCounts
    ) -> list[FoldMasks]:
        fold_count = int(splitter.get_value())
        total = len(groups.keys)
        if not 2 <= fold_count <= total:
            if splitter.split_type == SplitByType.TRIAL:
                raise ValueError(
                    f"K-fold trial split requires at least {fold_count} atomic groups; "
                    f"found {total}.",
                )
            raise ValueError(
                f"K Fold requires 2 to {total} groups in every split scope",
            )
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
                validation = self._validation_mask(scope, test, groups, keys)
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
                folds.append((test, self._validation_mask(scope, test, groups, keys)))
            else:
                folds.append(pair)
        return folds

    @staticmethod
    def _requested_count(splitter: DataSplitter, total: int) -> int:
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

    def _group_counts(self, splitter: DataSplitter, scope: np.ndarray) -> _GroupCounts:
        """Count each group once per scope, then apply the seeded tie order."""
        self._raise_if_interrupted()
        subjects = self.epoch_data.get_subject_list()[scope]
        seed = np.random.SeedSequence([self.config.seed, int(subjects.min())])
        keys, group_indices = np.unique(
            self._target_values(splitter)[scope], return_inverse=True
        )
        labels, label_indices, source = np.unique(
            self.epoch_data.get_label_list()[scope],
            return_inverse=True,
            return_counts=True,
        )
        counts = np.zeros((len(keys), len(labels)), dtype=int)
        np.add.at(counts, (group_indices, label_indices), 1)
        order = np.random.default_rng(seed).permutation(len(keys))
        return _GroupCounts(
            keys[order].tolist(), counts[order], source, source, len(keys)
        )

    def _select_with_retries(
        self,
        splitter: DataSplitter,
        groups: _GroupCounts,
        partition: str,
    ) -> list[int]:
        self._raise_if_interrupted()
        last_error = None
        try:
            desired = self._requested_count(splitter, groups.scope_size)
        except ValueError as error:
            last_error = error
        else:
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
        remaining = groups.remaining.copy()
        available = np.ones(len(candidates), dtype=bool)
        selected_counts = np.zeros_like(groups.source)
        proportions = groups.source / groups.source.sum()
        selected = []
        for step in range(desired):
            self._raise_if_interrupted()
            # Retries force one seeded start but keep train coverage mandatory.
            eligible = available & np.all(group_label_counts < remaining, axis=1)
            if step == 0 and candidate_offset:
                eligible &= tie_order == 0
            positions = np.flatnonzero(eligible)
            if not len(positions):
                raise ValueError(
                    f"{partition.title()} split is infeasible while preserving "
                    "all training classes",
                )
            proposed = selected_counts + group_label_counts[positions]
            imbalance = proportional_deviation(proposed, proportions)
            ranking = np.lexsort(
                (tie_order[positions], group_sizes[positions], imbalance)
            )
            position = positions[ranking[0]]
            available[position] = False
            remaining -= group_label_counts[position]
            selected_counts += group_label_counts[position]
            selected.append(candidates[position])
        return selected

    def _paired_masks(self, scope: np.ndarray, groups: _GroupCounts) -> FoldMasks:
        """Retry group choices with fixed targets; never change requested ratios."""
        test = self.config.test_rule
        validation = self.config.validation_rule
        if validation is None:
            raise ValueError("Paired allocation requires validation")
        test_count = self._requested_count(test, len(groups.keys))
        same_unit = test.split_type.value == validation.split_type.value
        if same_unit:
            validation_count = self._requested_count(validation, len(groups.keys))
            if test_count + validation_count >= len(groups.keys):
                raise ValueError(
                    "Requested test and validation groups cannot leave non-empty train"
                )
        last_error = None
        repair_keys = None
        self._raise_if_interrupted()
        for offset in groups.offsets():
            self._raise_if_interrupted()
            test_keys = None
            try:
                test_keys = self._select_non_cv_keys(groups, test_count, "test", offset)
                test_mask = self._mask_for_keys(test, scope, test_keys)
                return test_mask, self._validation_mask(
                    scope, test_mask, groups, test_keys
                )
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
    ) -> FoldMasks | None:
        """Swap Test groups only after ordinary retries exhaust all starts."""
        self._raise_if_interrupted()
        test = self.config.test_rule
        keys, group_counts, source_counts = groups.keys, groups.counts, groups.source
        validation = self.config.validation_rule
        if (
            validation is not None
            and validation.split_type.value == test.split_type.value
        ):
            train_capacity = (
                len(keys)
                - len(test_keys)
                - self._requested_count(validation, len(keys))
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
            deviation = float(proportional_deviation(counts, proportions))
            candidates.append((deviation, order, removed, added))
        # Retain the source-proportion objective among the bounded alternatives;
        # seeded allocation order settles equal scores. Validation still uses its
        # existing scope, counts, class policy and proportional allocator.
        for _, _, removed, added in sorted(candidates):
            self._raise_if_interrupted()
            swapped = [key for key in test_keys if key != removed] + [added]
            test_mask = self._mask_for_keys(test, scope, swapped)
            try:
                validation_mask = self._validation_mask(
                    scope, test_mask, groups, swapped
                )
            except ValueError:
                continue
            return test_mask, validation_mask
        return None

    def _validation_mask(
        self,
        scope: np.ndarray,
        test_mask: np.ndarray,
        groups: _GroupCounts,
        test_keys: list[int],
    ) -> np.ndarray:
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
                    groups.excluding(test_keys)
                    if same_unit
                    else self._group_counts(splitter, validation_scope),
                    "validation",
                )
            except ValueError as error:
                self._raise_scope_error(validation_scope, error)
            result |= self._mask_for_keys(splitter, validation_scope, selected)
        return result

    def _validate_partition(
        self, scope: np.ndarray, test: np.ndarray, validation: np.ndarray
    ) -> None:
        # Check before merging subjects. A complete cohort could hide one
        # subject's missing class or empty training set.
        train = scope & ~test & ~validation
        if not test.any() or not train.any():
            raise ValueError("Test and train partitions must be non-empty")
        if self.config.validation_rule is not None and not validation.any():
            raise ValueError("Validation partition must be non-empty")
        labels = self.epoch_data.get_label_list()
        if set(labels[train].tolist()) != set(labels[scope].tolist()):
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
