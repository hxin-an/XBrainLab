"""Leakage audits and materialization evidence for dataset splits."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from typing import Any

import numpy as np

from XBrainLab.backend.supervised_readiness import (
    INSUFFICIENT_USABLE_CLASSES_KIND,
    MINIMUM_SUPERVISED_CLASS_COUNT,
    insufficient_usable_classes_message,
)
from XBrainLab.backend.utils.logger import logger

from ..dataset.dataset import Dataset
from ..dataset.epochs import EpochWindowProvenance, is_opaque_source_recording_id
from .config import DataSplittingConfig
from .options import SplitByType, ValSplitByType

EPOCH_WINDOW_INTERVAL_SEMANTICS = "half-open [start, end) samples"
MAX_DIAGNOSTIC_INDICES = 100
_VALIDATION_PAIRS = (("train", "validation"),)
_TEST_PAIRS = (("train", "test"), ("validation", "test"))
_PARTITION_PAIRS = _VALIDATION_PAIRS + _TEST_PAIRS
_TRIAL_PROTOCOLS = {"trial", "trial-wise", "trialwise"}


def _protocol_pairs(
    protocol: str, protocols: Mapping[str, str] | None
) -> Iterable[tuple[str, tuple[tuple[str, str], ...]]]:
    """Test isolates both other partitions. Validation only isolates train."""
    if protocols is None:
        yield protocol, _PARTITION_PAIRS
        return
    for role, pairs in (
        ("test", _TEST_PAIRS),
        ("validation", _VALIDATION_PAIRS),
    ):
        selected = protocols.get(role)
        if selected is not None:
            yield selected, pairs


def _partitions(dataset: Dataset) -> dict[str, np.ndarray]:
    return {
        "train": dataset.train_mask,
        "validation": dataset.val_mask,
        "test": dataset.test_mask,
    }


def split_protocols_for_config(config: DataSplittingConfig) -> dict[str, str]:
    """Describe the requested audit scope for each enabled split rule."""
    protocols = {"test": _split_protocol_for_rule(config.test_rule)}
    validation_rule = config.validation_rule
    if validation_rule is not None:
        protocols["validation"] = _split_protocol_for_rule(validation_rule)
    return protocols


def _split_protocol_for_rule(rule: Any) -> str:
    split_type = getattr(rule, "split_type", None)
    if split_type in {SplitByType.SUBJECT, ValSplitByType.SUBJECT}:
        return "subject-wise"
    if split_type in {SplitByType.SESSION, ValSplitByType.SESSION}:
        return "session-wise"
    return "trial-wise"


@dataclass(frozen=True)
class SplitAuditIssue:
    """One split-audit issue."""

    dataset_name: str
    severity: str
    message: str
    indices: list[int] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SplitAuditResult:
    """Validation result for generated split datasets."""

    ok: bool
    dataset_count: int
    issues: list[SplitAuditIssue]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dataset_count": self.dataset_count,
            "issues": [asdict(issue) for issue in self.issues],
        }


def materialization_digest(datasets: Iterable[Dataset]) -> str:
    """Return a canonical identity for split membership, rows, and coverage."""
    records: list[dict[str, Any]] = []
    for dataset in datasets:
        epoch_data = dataset.get_epoch_data()
        partitions: dict[str, dict[str, Any]] = {}
        counts: list[int] = []
        for name, mask in _partitions(dataset).items():
            indices = _mask_indices(mask)
            labels = sorted(
                int(value)
                for value in set(epoch_data.get_label_list_by_mask(mask).tolist())
            )
            partitions[name] = {"indices": indices, "labels": labels}
            counts.append(len(indices))
        records.append(
            {
                "name": dataset.get_name(),
                "rows": counts,
                "partitions": partitions,
            }
        )
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def split_preview_rows(
    datasets: Iterable[Dataset],
    *,
    test_rule: Any,
    validation_rule: Any | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for dataset in datasets:
        epoch_data = dataset.get_epoch_data()
        names = _label_names(epoch_data)
        all_mask = np.asarray(
            dataset.train_mask | dataset.val_mask | dataset.test_mask,
            dtype=bool,
        )
        all_labels = _unique_ints(epoch_data.get_label_list_by_mask(all_mask))
        test = _partition_evidence(
            epoch_data, all_mask, dataset.test_mask, all_labels, names, test_rule
        )
        validation_scope = all_mask
        if validation_rule is not None and _rule_value(
            validation_rule, "split_type"
        ) != _rule_value(test_rule, "split_type"):
            validation_scope = all_mask & ~dataset.test_mask
        validation = _partition_evidence(
            epoch_data,
            validation_scope,
            dataset.val_mask,
            all_labels,
            names,
            validation_rule,
        )
        rows.append(
            {
                "name": str(dataset.get_name()),
                "train_count": int(dataset.get_train_len()),
                "validation_count": int(dataset.get_val_len()),
                "test_count": int(dataset.get_test_len()),
                **{f"test_{key}": value for key, value in test.items()},
                **{f"validation_{key}": value for key, value in validation.items()},
                "saliency_source": (
                    "test"
                    if not test["missing_class_names"]
                    else "validation"
                    if validation_rule is not None
                    and not validation["missing_class_names"]
                    else "unavailable"
                ),
            }
        )
    return rows


def audit_generated_splits(
    datasets: list[Dataset], protocols: Mapping[str, str]
) -> tuple[SplitAuditResult, list[SplitAuditIssue]]:
    """Apply identical partition and blocking rules to preview and training."""
    audit = audit_dataset_splits(
        datasets, protocol=protocols["test"], protocols=protocols
    )
    return audit, blocking_split_audit_issues(
        audit, validation_enabled="validation" in protocols
    )


def blocking_split_audit_issues(
    audit: SplitAuditResult,
    *,
    validation_enabled: bool,
) -> list[SplitAuditIssue]:
    """Return the same materialization-blocking issues for preview and Train."""
    required_splits = (
        ("train", "test", "validation") if validation_enabled else ("train", "test")
    )
    return [
        issue
        for issue in audit.issues
        if issue.severity == "error"
        or any(
            f"{split_name} split is empty" in issue.message.lower()
            for split_name in required_splits
        )
    ]


def _partition_evidence(
    epoch_data: Any,
    scope_mask: np.ndarray,
    partition_mask: np.ndarray,
    all_labels: list[int],
    label_names: Mapping[Any, str],
    rule: Any | None,
) -> dict[str, Any]:
    if rule is None:
        return {
            "scope_group_count": 0,
            "selected_group_count": 0,
            "requested_unit": None,
            "requested_value": None,
            "missing_class_names": [],
        }
    split_type = _rule_value(rule, "split_type")
    return {
        "scope_group_count": _group_count(epoch_data, scope_mask, split_type),
        "selected_group_count": _group_count(epoch_data, partition_mask, split_type),
        "requested_unit": _rule_value(rule, "split_unit"),
        "requested_value": _rule_value(rule, "value"),
        "missing_class_names": _missing_label_names(
            epoch_data, partition_mask, all_labels, label_names
        ),
    }


def audit_dataset_splits(
    datasets: list[Dataset],
    *,
    protocol: str = "trial-wise",
    protocols: Mapping[str, str] | None = None,
) -> SplitAuditResult:
    """Check split mutual exclusivity, leakage, and empty split risks."""
    issues: list[SplitAuditIssue] = []
    for dataset in datasets:
        name = dataset.get_name()
        indices = {
            role: set(_mask_indices(mask))
            for role, mask in _partitions(dataset).items()
        }
        for left_name, right_name in _PARTITION_PAIRS:
            overlap = sorted(indices[left_name] & indices[right_name])
            if overlap:
                issues.append(
                    SplitAuditIssue(
                        dataset_name=name,
                        severity="error",
                        message=(
                            f"{left_name} and {right_name} splits overlap; "
                            "this is data leakage."
                        ),
                        indices=overlap,
                    )
                )

        for split_name, values in indices.items():
            if not values:
                issues.append(
                    SplitAuditIssue(
                        dataset_name=name,
                        severity="warning",
                        message=f"{split_name} split is empty.",
                    )
                )

        issues.extend(_class_coverage_issues(dataset))
        issues.extend(
            _group_leakage_issues(dataset, protocol=protocol, protocols=protocols)
        )
        issues.extend(
            _epoch_window_leakage_issues(
                dataset,
                indices,
                protocol=protocol,
                protocols=protocols,
            ),
        )

    return SplitAuditResult(
        ok=not any(issue.severity == "error" for issue in issues),
        dataset_count=len(datasets),
        issues=issues,
    )


def _mask_indices(mask: np.ndarray) -> list[int]:
    return np.where(mask)[0].tolist()


def _unique_ints(values: np.ndarray) -> list[int]:
    return [int(value) for value in sorted(set(np.asarray(values).tolist()))]


def _epoch_window_provenance(
    dataset: Dataset,
) -> tuple[list[EpochWindowProvenance | None], int]:
    """Return provenance aligned to dataset epoch indices and reported count."""
    expected_count = len(np.asarray(dataset.train_mask))
    epoch_data = dataset.get_epoch_data()
    getter = getattr(epoch_data, "get_epoch_window_provenance", None)
    if not callable(getter):
        return [None] * expected_count, 0

    try:
        raw_reported = getter()
        if not isinstance(raw_reported, Iterable):
            return [None] * expected_count, 0
        reported = list(raw_reported)
    except Exception:
        logger.debug("Failed to read epoch-window provenance", exc_info=True)
        return [None] * expected_count, 0

    aligned: list[EpochWindowProvenance | None] = []
    for index in range(expected_count):
        item = reported[index] if index < len(reported) else None
        aligned.append(item if _is_valid_epoch_window(item) else None)
    return aligned, len(reported)


def _is_valid_epoch_window(value: Any) -> bool:
    return (
        isinstance(value, EpochWindowProvenance)
        and is_opaque_source_recording_id(value.source_recording_id)
        and value.window_start_sample < value.window_end_sample_exclusive
        and np.isfinite(value.source_sfreq)
        and value.source_sfreq > 0
        and np.isfinite(value.epoch_sfreq)
        and value.epoch_sfreq > 0
    )


def _epoch_window_leakage_issues(
    dataset: Dataset,
    partitions: dict[str, set[int]],
    *,
    protocol: str,
    protocols: Mapping[str, str] | None = None,
) -> list[SplitAuditIssue]:
    provenance, reported_count = _epoch_window_provenance(dataset)
    partition_indices = set().union(*partitions.values())
    unavailable = {
        index
        for index in partition_indices
        if (window := provenance[index]) is None
        or not window.source_coordinates_verified
    }
    issues: list[SplitAuditIssue] = []
    if unavailable:
        trial_indices, trial_protocol = _trial_protocol_epoch_indices(
            partitions, protocol=protocol, protocols=protocols
        )
        for scope, selected, severity in (
            (trial_indices, trial_protocol or "trial-wise", "error"),
            (partition_indices - trial_indices, protocol, "warning"),
        ):
            if missing := sorted(unavailable & scope):
                issues.append(
                    _missing_epoch_window_issue(
                        dataset,
                        indices=missing,
                        scope_indices=scope,
                        provenance=provenance,
                        reported_count=reported_count,
                        protocol=selected,
                        severity=severity,
                    )
                )

    split_windows = _split_epoch_windows(partitions, provenance)
    issues.extend(_overlap_issues(dataset, split_windows))
    return issues


# Sort by half-open interval then original epoch index for stable diagnostics.
_Window = tuple[int, int, int]


def _overlap_issues(
    dataset: Dataset,
    split_windows: dict[str, dict[str, list[_Window]]],
) -> Iterable[SplitAuditIssue]:
    for left_name, right_name in _PARTITION_PAIRS:
        left = split_windows[left_name]
        right = split_windows[right_name]
        overlaps: list[dict[str, Any]] = []
        for source_id in sorted(left.keys() & right.keys()):
            pair = _first_epoch_window_overlap(left[source_id], right[source_id])
            if pair is None:
                continue
            (start_a, end_a, index_a), (start_b, end_b, index_b) = pair
            overlaps.append(
                {
                    "source_recording_id": source_id,
                    "left_epoch_index": index_a,
                    "right_epoch_index": index_b,
                    "left_window": [start_a, end_a],
                    "right_window": [start_b, end_b],
                    "overlap_window": [max(start_a, start_b), min(end_a, end_b)],
                }
            )
            if len(overlaps) >= MAX_DIAGNOSTIC_INDICES:
                break

        if overlaps:
            indices = sorted(
                {
                    int(item[index_key])
                    for item in overlaps
                    for index_key in ("left_epoch_index", "right_epoch_index")
                },
            )
            yield SplitAuditIssue(
                dataset_name=dataset.get_name(),
                severity="error",
                message=(
                    f"{left_name} and {right_name} epoch windows overlap "
                    "within the same source recording; this is temporal "
                    "data leakage."
                ),
                indices=indices,
                details={
                    "kind": "epoch_window_overlap",
                    "left_split": left_name,
                    "right_split": right_name,
                    "interval_semantics": EPOCH_WINDOW_INTERVAL_SEMANTICS,
                    "overlaps": overlaps,
                },
            )


def _trial_protocol_epoch_indices(
    partitions: dict[str, set[int]],
    *,
    protocol: str,
    protocols: Mapping[str, str] | None,
) -> tuple[set[int], str | None]:
    """Return only partitions whose pair is constrained by a Trial protocol."""
    roles: set[str] = set()
    trial_protocol = None
    for selected, pairs in _protocol_pairs(protocol, protocols):
        if selected.strip().lower() in _TRIAL_PROTOCOLS:
            roles.update(role for pair in pairs for role in pair)
            trial_protocol = selected
    return set().union(*(partitions[role] for role in roles)), trial_protocol


def _missing_epoch_window_issue(
    dataset: Dataset,
    *,
    indices: list[int],
    scope_indices: set[int],
    provenance: list[EpochWindowProvenance | None],
    reported_count: int,
    protocol: str,
    severity: str,
) -> SplitAuditIssue:
    displayed_indices = indices[:MAX_DIAGNOSTIC_INDICES]
    missing_count = sum(provenance[index] is None for index in indices)
    unverified_count = len(indices) - missing_count
    trial_wise = severity == "error"
    return SplitAuditIssue(
        dataset_name=dataset.get_name(),
        severity=severity,
        message=(
            (
                "Trial-wise split is blocked because temporal leakage "
                "cannot be ruled out"
                if trial_wise
                else "Epoch-window leakage audit is incomplete"
            )
            + "; verified source-recording coordinates are unavailable "
            f"for {len(indices)} of {len(scope_indices)} epoch(s) in the "
            "audited partition pair(s)."
        ),
        indices=displayed_indices,
        details={
            "kind": "missing_epoch_window_provenance",
            "protocol": protocol,
            "interval_semantics": EPOCH_WINDOW_INTERVAL_SEMANTICS,
            "epoch_count": len(scope_indices),
            "total_epoch_count": len(provenance),
            "reported_count": reported_count,
            "available_count": len(scope_indices) - len(indices),
            "missing_count": missing_count,
            "unverified_count": unverified_count,
            "unavailable_count": len(indices),
            "indices_truncated": len(displayed_indices) < len(indices),
        },
    )


def _split_epoch_windows(
    partitions: dict[str, set[int]],
    provenance: list[EpochWindowProvenance | None],
) -> dict[str, dict[str, list[_Window]]]:
    result: dict[str, dict[str, list[_Window]]] = {}
    for split_name, indices in partitions.items():
        by_source: dict[str, list[_Window]] = {}
        for index in indices:
            item = provenance[index]
            if item is None or not item.source_coordinates_verified:
                continue
            by_source.setdefault(item.source_recording_id, []).append(
                (item.window_start_sample, item.window_end_sample_exclusive, index)
            )
        for windows in by_source.values():
            windows.sort()
        result[split_name] = by_source
    return result


def _first_epoch_window_overlap(
    left: list[_Window], right: list[_Window]
) -> tuple[_Window, _Window] | None:
    i = j = 0
    while i < len(left) and j < len(right):
        start_a, end_a, _ = left[i]
        start_b, end_b, _ = right[j]
        if end_a <= start_b:
            i += 1
        elif end_b <= start_a:
            j += 1
        else:
            return left[i], right[j]
    return None


def _class_coverage_issues(dataset: Dataset) -> list[SplitAuditIssue]:
    epoch_data = dataset.get_epoch_data()
    all_mask = np.ones_like(dataset.train_mask, dtype=bool)
    try:
        labels = np.asarray(epoch_data.get_label_list_by_mask(all_mask))
        all_labels = _unique_ints(labels)
    except Exception:
        logger.debug("Failed to read all labels for split audit", exc_info=True)
        return []
    if len(all_labels) < MINIMUM_SUPERVISED_CLASS_COUNT:
        return [
            SplitAuditIssue(
                dataset_name=dataset.get_name(),
                severity="error",
                message=insufficient_usable_classes_message(
                    str(label) for label in all_labels
                ),
                indices=list(range(len(np.asarray(dataset.train_mask)))),
                details={
                    "kind": INSUFFICIENT_USABLE_CLASSES_KIND,
                    "minimum_class_count": MINIMUM_SUPERVISED_CLASS_COUNT,
                    "usable_class_labels": all_labels,
                },
            )
        ]

    issues: list[SplitAuditIssue] = []
    for split_name, mask in _partitions(dataset).items():
        if not np.asarray(mask).any():
            continue
        present = set(_unique_ints(labels[mask]))
        missing = [label for label in all_labels if label not in present]
        if not missing:
            continue
        severity = "error" if split_name == "train" else "warning"
        missing_set = set(missing)
        missing_indices = [
            index
            for index, value in enumerate(labels.tolist())
            if int(value) in missing_set
        ]
        issues.append(
            SplitAuditIssue(
                dataset_name=dataset.get_name(),
                severity=severity,
                message=(
                    f"{split_name} split is missing class label(s) "
                    f"{', '.join(str(label) for label in missing)}."
                ),
                indices=missing_indices,
            )
        )
    return issues


def _missing_label_names(
    epoch_data: Any,
    mask: np.ndarray,
    all_labels: list[int],
    label_names: Mapping[Any, Any],
) -> list[str]:
    present = set(_unique_ints(epoch_data.get_label_list_by_mask(mask)))
    return [
        str(label_names.get(label, label))
        for label in all_labels
        if label not in present
    ]


def _label_names(epoch_data: Any) -> dict[Any, str]:
    label_map = getattr(epoch_data, "label_map", {}) or {}
    if not isinstance(label_map, Mapping):
        return {}
    if all(isinstance(key, int) for key in label_map):
        return {key: str(value) for key, value in label_map.items()}
    return {
        value: str(key)
        for key, value in label_map.items()
        if isinstance(value, int) and not isinstance(value, bool)
    }


def _rule_value(rule: Any, field_name: str) -> Any:
    if isinstance(rule, Mapping):
        return rule.get(field_name)
    if field_name == "value":
        return getattr(rule, "value_var", getattr(rule, "value", None))
    value = getattr(rule, field_name, None)
    return getattr(value, "value", value)


def _group_count(epoch_data: Any, mask: np.ndarray, split_type: object) -> int:
    normalized = str(getattr(split_type, "value", split_type) or "").casefold()
    if "subject" in normalized:
        values = epoch_data.get_subject_list_by_mask(mask)
    elif "session" in normalized:
        return len(set(_group_values(epoch_data, mask, "session")))
    else:
        values = np.asarray(epoch_data.get_trial_group_list())[mask]
    return len(set(np.asarray(values).tolist()))


def _group_leakage_issues(
    dataset: Dataset,
    *,
    protocol: str,
    protocols: Mapping[str, str] | None = None,
) -> list[SplitAuditIssue]:
    issues: list[SplitAuditIssue] = []
    groups_by_key: dict[str, dict[str, set[Any]]] = {}
    for selected_protocol, pairs in _protocol_pairs(protocol, protocols):
        normalized = selected_protocol.strip().lower()
        if normalized in _TRIAL_PROTOCOLS:
            if protocols is None:
                continue
            key = "trial"
        elif normalized in {"subject", "subject-wise", "subjectwise"}:
            key = "subject"
        elif normalized in {"session", "session-wise", "sessionwise"}:
            key = "session"
        else:
            issues.append(
                SplitAuditIssue(
                    dataset_name=dataset.get_name(),
                    severity="warning",
                    message=(
                        f"Unknown split protocol '{selected_protocol}'; "
                        "group leakage was not audited."
                    ),
                )
            )
            continue
        if key not in groups_by_key:
            groups_by_key[key] = _split_groups(dataset, key=key)
        groups = groups_by_key[key]
        for left_name, right_name in pairs:
            overlap = sorted(groups[left_name] & groups[right_name])
            if overlap:
                issues.append(
                    SplitAuditIssue(
                        dataset_name=dataset.get_name(),
                        severity="error",
                        message=(
                            f"{key} groups overlap between {left_name} and "
                            f"{right_name}; this violates "
                            f"{selected_protocol} validation."
                        ),
                        indices=_indices_for_groups(dataset, groups=overlap, key=key),
                    )
                )
    return issues


def _group_values(epoch_data: Any, mask: np.ndarray, key: str) -> Iterable[Any]:
    if key == "subject":
        return (int(value) for value in epoch_data.get_subject_list_by_mask(mask))
    if key == "trial":
        return np.asarray(epoch_data.get_trial_group_list())[mask].tolist()
    # Session names identify sessions within a subject, not across people.
    return (
        (int(subject), int(session))
        for subject, session in zip(
            epoch_data.get_subject_list_by_mask(mask),
            epoch_data.get_session_list_by_mask(mask),
            strict=True,
        )
    )


def _split_groups(dataset: Dataset, *, key: str) -> dict[str, set[Any]]:
    epoch_data = dataset.get_epoch_data()
    return {
        role: set(_group_values(epoch_data, mask, key))
        for role, mask in _partitions(dataset).items()
    }


def _indices_for_groups(dataset: Dataset, *, groups: list[Any], key: str) -> list[int]:
    values = _group_values(
        dataset.get_epoch_data(), np.ones_like(dataset.train_mask, dtype=bool), key
    )
    selected = set(groups)
    return [index for index, value in enumerate(values) if value in selected]
