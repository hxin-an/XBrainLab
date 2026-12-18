"""Detached dataset-splitting context and speculative preview publications."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from threading import Lock
from typing import Any

import numpy as np

from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.splitting.allocation import DatasetGenerator, generated_datasets
from XBrainLab.backend.splitting.audit import (
    audit_generated_splits,
    materialization_digest,
    split_preview_rows,
    split_protocols_for_config,
)
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    VALIDATION_SPLIT_TYPES,
    TrainingType,
    allowed_test_strategies,
)
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification

from .errors import PreconditionError
from .view_publication import ApplicationViewPublication


@dataclass(frozen=True, slots=True)
class DatasetSplitContextRequest:
    """Request split choices from one exact application publication."""

    publication_generation: int

    def __post_init__(self) -> None:
        _validate_generation(self.publication_generation)


@dataclass(frozen=True, slots=True)
class DatasetSplitChoice:
    """One detached value/label pair suitable for a UI selector."""

    value: str | int
    label: str

    def __post_init__(self) -> None:
        if isinstance(self.value, bool) or not isinstance(self.value, (str, int)):
            raise TypeError("Dataset split choice values must be strings or integers")
        label = str(self.label).strip()
        if not label:
            raise ValueError("Dataset split choice labels cannot be empty")
        object.__setattr__(self, "label", label)


@dataclass(frozen=True, slots=True)
class DatasetSplitContext:
    """Detached facts required to configure dataset splitting."""

    epoch_available: bool
    subject_count: int = 0
    session_count: int = 0
    label_count: int = 0
    trial_count: int = 0
    trial_group_count: int = 0
    minimum_subject_trial_group_count: int = 0
    minimum_subject_session_count: int = 0
    label_choices: tuple[DatasetSplitChoice, ...] = ()
    full_test_strategies: tuple[str, ...] = allowed_test_strategies(TrainingType.FULL)
    individual_test_strategies: tuple[str, ...] = allowed_test_strategies(
        TrainingType.IND
    )
    full_validation_strategies: tuple[str, ...] = ("Disable", *full_test_strategies)
    individual_validation_strategies: tuple[str, ...] = (
        "Disable",
        *individual_test_strategies,
    )
    non_cv_split_units: tuple[str, ...] = ("Ratio", "Number")
    cv_test_split_units: tuple[str, ...] = ("K Fold",)
    cv_validation_split_units: tuple[str, ...] = ("Ratio", "Number")
    individual_subject_unavailable_reason: str = (
        "Individual training cannot hold out whole subjects."
    )

    def validation_strategies_for(
        self, train_type: str, test_strategy: str
    ) -> tuple[str, ...]:
        """Expose only strategies admitted by the shared split contract."""
        choices = (
            self.individual_validation_strategies
            if train_type == TrainingType.IND.value
            else self.full_validation_strategies
        )
        allowed = VALIDATION_SPLIT_TYPES.get(test_strategy, ())
        return tuple(
            value for value in choices if value == "Disable" or value in allowed
        )

    def __post_init__(self) -> None:
        if type(self.epoch_available) is not bool:
            raise TypeError("epoch_available must be a bool")
        for field_name in (
            "subject_count",
            "session_count",
            "label_count",
            "trial_count",
            "trial_group_count",
            "minimum_subject_trial_group_count",
            "minimum_subject_session_count",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if any(
            not isinstance(choice, DatasetSplitChoice) for choice in self.label_choices
        ):
            raise TypeError("Dataset split choices must be DatasetSplitChoice values")
        if not self.epoch_available and any(
            (
                self.subject_count,
                self.session_count,
                self.label_count,
                self.trial_count,
                self.trial_group_count,
                self.minimum_subject_trial_group_count,
                self.minimum_subject_session_count,
                self.label_choices,
            )
        ):
            raise ValueError("Missing epoch context cannot publish dataset details")


@dataclass(frozen=True, slots=True)
class DatasetSplitContextPublication:
    """One detached dataset-splitting context tied to a verified generation."""

    request: DatasetSplitContextRequest
    generation: int
    context: DatasetSplitContext

    def __post_init__(self) -> None:
        if not isinstance(self.request, DatasetSplitContextRequest):
            raise TypeError("request must be a DatasetSplitContextRequest")
        if self.generation != self.request.publication_generation:
            raise ValueError("context generation must match its request")
        if not isinstance(self.context, DatasetSplitContext):
            raise TypeError("context must be DatasetSplitContext")


@dataclass(frozen=True, slots=True)
class DatasetSplitPreviewRequest:
    """Request one speculative preview for an exact application generation."""

    request_id: str
    publication_generation: int
    specification: DatasetSplitSpecification

    def __post_init__(self) -> None:
        request_id = str(self.request_id).strip()
        if not request_id:
            raise ValueError("request_id cannot be empty")
        _validate_generation(self.publication_generation)
        if not isinstance(self.specification, DatasetSplitSpecification):
            raise TypeError("specification must be DatasetSplitSpecification")
        object.__setattr__(self, "request_id", request_id)


@dataclass(frozen=True, slots=True)
class DatasetSplitPreviewRow:
    """Detached counts for one generated training split."""

    name: str
    train_count: int
    validation_count: int
    test_count: int
    test_scope_group_count: int = 0
    test_selected_group_count: int = 0
    test_requested_unit: str | None = None
    test_requested_value: str | None = None
    validation_scope_group_count: int = 0
    validation_selected_group_count: int = 0
    validation_requested_unit: str | None = None
    validation_requested_value: str | None = None
    test_missing_class_names: tuple[str, ...] = ()
    validation_missing_class_names: tuple[str, ...] = ()
    saliency_source: str = "unavailable"

    def _to_payload(self) -> dict[str, Any]:
        """Copy only the declared review fields, detaching both name lists."""
        payload = {
            field.name: getattr(self, field.name)
            for field in fields(DatasetSplitPreviewRow)
        }
        payload["test_missing_class_names"] = list(self.test_missing_class_names)
        payload["validation_missing_class_names"] = list(
            self.validation_missing_class_names
        )
        return payload

    def __post_init__(self) -> None:
        name = str(self.name).strip()
        if not name:
            raise ValueError("Dataset preview row names cannot be empty")
        for field_name in ("train_count", "validation_count", "test_count"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "name", name)
        for field in ("test_missing_class_names", "validation_missing_class_names"):
            object.__setattr__(self, field, tuple(getattr(self, field)))


@dataclass(frozen=True, slots=True)
class DatasetSplitPreviewPublication:
    """Detached speculative rows tied to one request and generation."""

    request: DatasetSplitPreviewRequest
    generation: int
    rows: tuple[DatasetSplitPreviewRow, ...]
    epoch_token: int = 1
    total_count: int | None = None
    truncated_count: int = 0
    train_count: int | None = None
    validation_count: int | None = None
    test_count: int | None = None
    materialization_digest: str = "unbound"

    def __post_init__(self) -> None:
        if not isinstance(self.request, DatasetSplitPreviewRequest):
            raise TypeError("request must be a DatasetSplitPreviewRequest")
        if self.generation != self.request.publication_generation:
            raise ValueError("preview generation must match its request")
        _validate_epoch_token(self.epoch_token)
        _normalize_preview_totals(self)
        _validate_materialization_digest(self.materialization_digest)

    @property
    def receipt(self) -> DatasetSplitPreviewReceipt:
        """Detach the exact preview evidence that may accompany split saving."""
        return DatasetSplitPreviewReceipt(
            request_id=self.request.request_id,
            publication_generation=self.generation,
            epoch_token=self.epoch_token,
            specification=self.request.specification,
            specification_fingerprint=self.request.specification.fingerprint,
            rows=self.rows,
            total_count=self.total_count,
            truncated_count=self.truncated_count,
            train_count=self.train_count,
            validation_count=self.validation_count,
            test_count=self.test_count,
            materialization_digest=self.materialization_digest,
        )


@dataclass(frozen=True, slots=True)
class DatasetSplitPreviewReceipt:
    """Generation-bound detached evidence from one completed split preview."""

    request_id: str
    publication_generation: int
    epoch_token: int
    specification: DatasetSplitSpecification
    specification_fingerprint: str
    rows: tuple[DatasetSplitPreviewRow, ...]
    total_count: int | None = None
    truncated_count: int = 0
    train_count: int | None = None
    validation_count: int | None = None
    test_count: int | None = None
    materialization_digest: str = "unbound"

    def __post_init__(self) -> None:
        request_id = str(self.request_id).strip()
        if not request_id:
            raise ValueError("request_id cannot be empty")
        _validate_generation(self.publication_generation)
        _validate_epoch_token(self.epoch_token)
        if not isinstance(self.specification, DatasetSplitSpecification):
            raise TypeError("specification must be DatasetSplitSpecification")
        if self.specification_fingerprint != self.specification.fingerprint:
            raise ValueError("specification_fingerprint does not match specification")
        _normalize_preview_totals(self)
        _validate_materialization_digest(self.materialization_digest)
        object.__setattr__(self, "request_id", request_id)

    def summary_payload(self) -> dict[str, Any]:
        """Return JSON-safe aggregate counts plus detached per-dataset rows."""
        return {
            "dataset_count": self.total_count,
            "total_count": self.total_count,
            "truncated_count": self.truncated_count,
            "train_count": self.train_count,
            "validation_count": self.validation_count,
            "test_count": self.test_count,
            "materialization_digest": self.materialization_digest,
            "split_seed": self.specification.seed,
            "rows": [row._to_payload() for row in self.rows],
        }


def _validate_epoch_token(token: int) -> None:
    if isinstance(token, bool) or not isinstance(token, int):
        raise TypeError("epoch_token must be an integer")
    if token < 1:
        raise ValueError("epoch_token must be positive")


def _normalize_preview_totals(
    publication: DatasetSplitPreviewPublication | DatasetSplitPreviewReceipt,
) -> None:
    rows = tuple(publication.rows)
    if not rows and isinstance(publication, DatasetSplitPreviewPublication):
        raise ValueError("A dataset split preview must contain at least one row")
    if not rows or any(not isinstance(row, DatasetSplitPreviewRow) for row in rows):
        raise TypeError("rows must contain DatasetSplitPreviewRow values")
    object.__setattr__(publication, "rows", rows)
    total_count = publication.total_count
    if total_count is None:
        total_count = len(rows)
    if (
        isinstance(total_count, bool)
        or not isinstance(total_count, int)
        or total_count < len(rows)
    ):
        raise ValueError("total_count must include every published preview row")
    expected_truncated = total_count - len(rows)
    if publication.truncated_count != expected_truncated:
        raise ValueError("truncated_count must equal total_count minus row count")

    for field_name in ("train_count", "validation_count", "test_count"):
        value = getattr(publication, field_name)
        if value is None:
            if expected_truncated:
                raise ValueError(
                    f"{field_name} is required when preview rows are truncated"
                )
            value = sum(getattr(row, field_name) for row in rows)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(publication, field_name, value)
    object.__setattr__(publication, "total_count", total_count)


@dataclass(slots=True)
class _ActivePreview:
    request_id: str
    generator: DatasetGenerator
    cancelled: bool = False

    def cancellation_error(self) -> PreconditionError:
        return PreconditionError(
            "Dataset split preview was cancelled.",
            diagnostics={"request_id": self.request_id},
        )

    def checkpoint(self) -> None:
        if self.cancelled:
            raise self.cancellation_error()

    def generate(self) -> list[Dataset]:
        self.checkpoint()
        try:
            result = self.generator.generate()
        except ValueError as exc:
            if self.cancelled:
                raise self.cancellation_error() from exc
            raise PreconditionError(
                f"Dataset split preview is infeasible: {exc}"
            ) from exc
        datasets = generated_datasets(result)
        self.checkpoint()
        return datasets


class DatasetSplitPreviewPublisher:
    """Keep Epochs and DatasetGenerator behind the application boundary."""

    def __init__(
        self,
        *,
        dataset: Any,
        generator_factory: Callable[[DataSplittingConfig], DatasetGenerator],
        get_publication: Callable[[], ApplicationViewPublication],
    ) -> None:
        self._dataset = dataset
        self._generator_factory = generator_factory
        self._get_publication = get_publication
        self._active_lock = Lock()
        self._generation_lock = Lock()
        self._active: dict[str, _ActivePreview] = {}

    def publish_context(
        self,
        request: DatasetSplitContextRequest,
    ) -> DatasetSplitContextPublication:
        """Publish detached split facts without transferring live Epochs."""
        if not isinstance(request, DatasetSplitContextRequest):
            raise TypeError("request must be a DatasetSplitContextRequest")
        self._validate_generation(
            request.publication_generation, self._get_publication()
        )
        epoch_data = self._dataset.get_epoch_data()
        context = self._copy_context(epoch_data)
        after = self._get_publication()
        self._validate_generation(request.publication_generation, after)
        return DatasetSplitContextPublication(
            request=request,
            generation=after.generation,
            context=context,
        )

    def publish_preview(
        self,
        request: DatasetSplitPreviewRequest,
    ) -> DatasetSplitPreviewPublication:
        """Generate temporary domain splits and publish detached count rows."""
        if not isinstance(request, DatasetSplitPreviewRequest):
            raise TypeError("request must be a DatasetSplitPreviewRequest")
        self._validate_generation(
            request.publication_generation, self._get_publication()
        )
        epoch_data = self._dataset.get_epoch_data()
        if epoch_data is None:
            raise PreconditionError(
                "Create EEG epochs before previewing training-data splits."
            )

        try:
            config = request.specification.to_config()
        except ValueError as exc:
            raise PreconditionError(
                f"Dataset split preview is infeasible: {exc}"
            ) from exc
        active = _ActivePreview(request.request_id, self._generator_factory(config))
        self._register(request.request_id, active)
        try:
            with self._generation_lock:
                datasets = active.generate()
                _, blocking_issues = audit_generated_splits(
                    datasets, split_protocols_for_config(config)
                )
                if blocking_issues:
                    raise PreconditionError(
                        "Dataset split preview is infeasible: "
                        + blocking_issues[0].message,
                    )
                row_payloads = split_preview_rows(
                    datasets,
                    test_rule=config.test_rule,
                    validation_rule=config.validation_rule,
                )
                rows = tuple(DatasetSplitPreviewRow(**row) for row in row_payloads)
                digest = materialization_digest(datasets)
                active.checkpoint()
            after = self._get_publication()
            self._validate_generation(request.publication_generation, after)
            if not self._claim_preview_completion(request.request_id, active):
                raise active.cancellation_error()
            return DatasetSplitPreviewPublication(
                request=request,
                generation=after.generation,
                epoch_token=id(epoch_data),
                rows=rows,
                materialization_digest=digest,
            )
        except KeyboardInterrupt as exc:
            if active.cancelled:
                raise active.cancellation_error() from exc
            raise
        finally:
            self._unregister(request.request_id, active)

    def cancel_preview(self, request_id: str) -> bool:
        """Interrupt one active application-owned generator."""
        normalized = str(request_id).strip()
        if not normalized:
            return False
        with self._active_lock:
            active = self._active.get(normalized)
            if active is None:
                return False
            active.cancelled = True
        active.generator.set_interrupt()
        return True

    def cancel_all(self) -> int:
        """Interrupt every active preview without waiting on worker completion."""
        with self._active_lock:
            active_items = list(self._active.values())
            for active in active_items:
                active.cancelled = True
        for active in active_items:
            active.generator.set_interrupt()
        return len(active_items)

    def _register(self, request_id: str, active: _ActivePreview) -> None:
        with self._active_lock:
            if request_id in self._active:
                raise PreconditionError(
                    "A dataset split preview with this request ID is already active.",
                    diagnostics={"request_id": request_id},
                )
            self._active[request_id] = active

    def _unregister(self, request_id: str, active: _ActivePreview) -> None:
        with self._active_lock:
            if self._active.get(request_id) is active:
                del self._active[request_id]

    def _claim_preview_completion(
        self,
        request_id: str,
        active: _ActivePreview,
    ) -> bool:
        """Atomically retire a successful preview before publishing its receipt."""
        with self._active_lock:
            if self._active.get(request_id) is not active or active.cancelled:
                return False
            del self._active[request_id]
            return True

    @staticmethod
    def _copy_context(epoch_data: Any | None) -> DatasetSplitContext:
        if epoch_data is None:
            return DatasetSplitContext(epoch_available=False)
        subject_map = _safe_group_map(epoch_data, "get_subject_map")
        session_map = _safe_group_map(epoch_data, "get_session_map")
        label_map = getattr(epoch_data, "label_map", {}) or {}
        label_count = len(label_map) if hasattr(label_map, "__len__") else 0
        trial_count = _safe_trial_count(epoch_data)
        trial_group_count = _safe_trial_group_count(epoch_data, trial_count)
        return DatasetSplitContext(
            epoch_available=True,
            subject_count=len(subject_map),
            session_count=len(session_map),
            label_count=max(0, int(label_count)),
            trial_count=trial_count,
            trial_group_count=trial_group_count,
            minimum_subject_trial_group_count=_minimum_subject_group_count(
                epoch_data, "get_trial_group_list"
            ),
            minimum_subject_session_count=_minimum_subject_group_count(
                epoch_data, "get_session_list"
            ),
            label_choices=_choices_from_keys(label_map),
        )

    @staticmethod
    def _validate_generation(
        requested_generation: int,
        publication: ApplicationViewPublication,
    ) -> None:
        if not publication.usable or publication.generation != requested_generation:
            raise PreconditionError(
                "The application data changed before dataset splitting could begin.",
                diagnostics={
                    "requested_generation": requested_generation,
                    "current_generation": publication.generation,
                },
            )


def _validate_generation(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("publication_generation must be a positive integer")


def _safe_group_map(epoch_data: Any, method_name: str) -> Mapping[Any, Any]:
    method = getattr(epoch_data, method_name, None)
    if not callable(method):
        return {}
    value = method()
    return value if isinstance(value, Mapping) else {}


def _choices_from_keys(mapping: Mapping[Any, Any]) -> tuple[DatasetSplitChoice, ...]:
    choices = [
        DatasetSplitChoice(
            value=(
                key
                if isinstance(key, (str, int)) and not isinstance(key, bool)
                else str(key)
            ),
            label=(
                str(value)
                if isinstance(value, (str, int)) and not isinstance(value, bool)
                else str(key)
            ),
        )
        for key, value in mapping.items()
    ]
    return tuple(
        sorted(choices, key=lambda item: (item.label.casefold(), str(item.value)))
    )


def _safe_trial_count(epoch_data: Any) -> int:
    get_length = getattr(epoch_data, "get_data_length", None)
    if callable(get_length):
        return _non_negative_count(get_length(), "trial")
    data = getattr(epoch_data, "data", ())
    try:
        return max(0, len(data))
    except TypeError:
        return 0


def _safe_trial_group_count(epoch_data: Any, trial_count: int) -> int:
    get_groups = getattr(epoch_data, "get_trial_group_list", None)
    if not callable(get_groups):
        return trial_count
    try:
        groups = np.asarray(get_groups())
        if groups.ndim != 1:
            return trial_count
        return _non_negative_count(len(set(groups.tolist())), "trial group")
    except (AttributeError, TypeError, ValueError):
        return trial_count


def _minimum_subject_group_count(epoch_data: Any, getter_name: str) -> int:
    subject_getter = getattr(epoch_data, "get_subject_list", None)
    group_getter = getattr(epoch_data, getter_name, None)
    if not callable(subject_getter) or not callable(group_getter):
        return 0
    subjects = np.asarray(subject_getter())
    groups = np.asarray(group_getter())
    if subjects.ndim != 1 or groups.shape != subjects.shape or not len(subjects):
        return 0
    return min(
        len(np.unique(groups[subjects == subject])) for subject in np.unique(subjects)
    )


def _non_negative_count(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} count must be a non-negative integer")
    converted = int(value)
    if converted < 0:
        raise ValueError(f"{field_name} count must be a non-negative integer")
    return converted


def _validate_materialization_digest(value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError("materialization_digest must be a non-empty string")
