"""Typed, detached saliency render publications for UI consumers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from io import BytesIO
from math import prod
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

import numpy as np

from XBrainLab.backend.saliency.methods import SALIENCY_METHOD_STORE_NAMES
from XBrainLab.backend.training.state import TrainingReadBoundary

if TYPE_CHECKING:
    from XBrainLab.backend.saliency.provenance import SaliencyProducerIdentity
from .errors import PreconditionError
from .evaluation_render import (
    EvaluationCrossFoldChoice,
    build_evaluation_cross_fold_choices,
)
from .montage_capability import (
    MontageCoordinateDimension,
    project_montage_geometry,
)
from .render_arrays import readonly_array
from .training_runtime import TrainingRuntimePort
from .view_publication import ApplicationViewPublication


def _saliency_producer_identity_class() -> type[SaliencyProducerIdentity]:
    """Load training provenance only when a saliency render is requested."""
    from XBrainLab.backend.saliency.provenance import (  # noqa: PLC0415
        SaliencyProducerIdentity,
    )

    return SaliencyProducerIdentity


@dataclass(frozen=True)
class SaliencyPlanIdentity:
    """Stable index identity for one plan in an application publication."""

    plan_index: int

    def __post_init__(self) -> None:
        if (
            isinstance(self.plan_index, bool)
            or not isinstance(self.plan_index, int)
            or self.plan_index < 0
        ):
            raise ValueError("plan_index must be a non-negative integer")

    def to_dict(self) -> dict[str, int]:
        return {"plan_index": self.plan_index}


@dataclass(frozen=True)
class SaliencyRunIdentity:
    """Stable plan/run identity carried by visualization controls."""

    plan: SaliencyPlanIdentity
    run_index: int

    def __post_init__(self) -> None:
        if not isinstance(self.plan, SaliencyPlanIdentity):
            raise TypeError("plan must be a SaliencyPlanIdentity")
        if (
            isinstance(self.run_index, bool)
            or not isinstance(self.run_index, int)
            or self.run_index < 0
        ):
            raise ValueError("run_index must be a non-negative integer")

    def to_dict(self) -> dict[str, int]:
        return {
            "plan_index": self.plan.plan_index,
            "run_index": self.run_index,
        }


@dataclass(frozen=True)
class SaliencyCrossFoldIdentity:
    """One exact run index represented across a validated fold cohort."""

    members: tuple[SaliencyRunIdentity, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.members, tuple) or len(self.members) < 2:
            raise ValueError("cross-fold saliency requires at least two folds")
        if any(not isinstance(member, SaliencyRunIdentity) for member in self.members):
            raise TypeError("cross-fold members must be SaliencyRunIdentity values")
        plan_indexes = tuple(member.plan.plan_index for member in self.members)
        if len(set(plan_indexes)) != len(plan_indexes):
            raise ValueError("cross-fold saliency members must use distinct folds")
        if plan_indexes != tuple(sorted(plan_indexes)):
            raise ValueError("cross-fold saliency members must use canonical order")
        if len({member.run_index for member in self.members}) != 1:
            raise ValueError("cross-fold saliency members must use one run index")

    @property
    def run_index(self) -> int:
        return self.members[0].run_index

    def to_dict(self) -> dict[str, list[dict[str, int]]]:
        return {"members": [member.to_dict() for member in self.members]}


@dataclass(frozen=True)
class SaliencyCrossFoldClass:
    """One class identity shared by every admitted fold member."""

    class_index: int
    display_name: str
    event_code: object
    store_key: object


@dataclass(frozen=True)
class SaliencyCrossFoldChoice:
    """Backend-admitted pooled out-of-fold saliency summary."""

    identity: SaliencyCrossFoldIdentity
    display_name: str
    run_label: str
    methods: tuple[str, ...]
    source_split: str
    classes: tuple[SaliencyCrossFoldClass, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "display_name": self.display_name,
            "run_label": self.run_label,
            "methods": list(self.methods),
            "source_split": self.source_split,
            "fold_count": len(self.identity.members),
            "classes": [
                {
                    "class_index": item.class_index,
                    "display_name": item.display_name,
                    "event_code": item.event_code,
                    "store_key": item.store_key,
                }
                for item in self.classes
            ],
        }


@dataclass(frozen=True)
class _ValidatedSaliencyCrossFoldChoice:
    """One admitted choice and the exact records validated for its render."""

    choice: SaliencyCrossFoldChoice
    records: tuple[Any, ...]
    contexts: tuple[Any, ...]
    epoch_data: tuple[Any, ...]


SaliencySelectionIdentity = SaliencyRunIdentity | SaliencyCrossFoldIdentity
SaliencyRenderView = Literal[
    "channel_time",
    "topographic_map",
    "three_dimensional",
]
_POSITION_DEPENDENT_VIEWS = {"topographic_map", "three_dimensional"}


@dataclass(frozen=True)
class SaliencyRenderRequest:
    """Request one method payload from an exact application generation."""

    publication_generation: int
    run: SaliencySelectionIdentity
    method: str
    normalize: bool = False
    view: SaliencyRenderView = "channel_time"
    subject_id: int | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.publication_generation, bool)
            or not isinstance(self.publication_generation, int)
            or self.publication_generation < 1
        ):
            raise ValueError("publication_generation must be a positive integer")
        if not isinstance(
            self.run,
            (SaliencyRunIdentity, SaliencyCrossFoldIdentity),
        ):
            raise TypeError("run must be a saliency run or cross-fold identity")
        if self.subject_id is not None and (
            type(self.subject_id) is not int or self.subject_id < 0
        ):
            raise ValueError("subject_id must be a non-negative integer or None")
        method = str(self.method).strip()
        if not method:
            raise ValueError("method must be a non-empty string")
        if type(self.normalize) is not bool:
            raise TypeError("normalize must be a bool")
        view = str(self.view).strip()
        if view not in {
            "channel_time",
            "topographic_map",
            "three_dimensional",
        }:
            raise ValueError("view must identify a supported saliency render view")
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "view", view)


class _PublishedSaliencyArrays(Mapping[object, np.ndarray]):
    """Give each consumer a private shape header over the published numeric bytes."""

    def __init__(self, arrays: dict[object, np.ndarray]) -> None:
        self._arrays = arrays

    def __getitem__(self, key: object) -> np.ndarray:
        return readonly_array(self._arrays[key])

    def __iter__(self) -> Iterator[object]:
        return iter(self._arrays)

    def __len__(self) -> int:
        return len(self._arrays)


@dataclass(frozen=True)
class SaliencyRenderData:
    """Renderer-only EEG metadata and one detached saliency method store."""

    method: str
    saliency_by_class: Mapping[object, np.ndarray]
    class_map: tuple[tuple[object, str], ...]
    event_ids: Mapping[str, int]
    channel_names: tuple[str, ...]
    channel_positions: tuple[tuple[float, ...], ...]
    sfreq: float
    tmin: float
    source_split: str = "unknown"
    aggregation: str = "per-epoch"
    fold_count: int = 1
    normalized: bool = False
    producer_identities: tuple[SaliencyProducerIdentity, ...] = ()
    subject_choices: tuple[tuple[int, str], ...] = ()
    selected_subject_id: int | None = None

    def __post_init__(self) -> None:
        method = str(self.method).strip()
        if not method:
            raise ValueError("render method must be a non-empty string")
        if not isinstance(self.subject_choices, tuple) or any(
            not isinstance(choice, tuple)
            or len(choice) != 2
            or type(choice[0]) is not int
            or choice[0] < 0
            or not isinstance(choice[1], str)
            or not choice[1].strip()
            for choice in self.subject_choices
        ):
            raise ValueError("subject_choices must contain subject IDs and names")
        subject_ids = tuple(subject_id for subject_id, _name in self.subject_choices)
        if len(set(subject_ids)) != len(subject_ids):
            raise ValueError("subject_choices must have unique IDs")
        if self.selected_subject_id is not None and (
            type(self.selected_subject_id) is not int
            or self.selected_subject_id not in subject_ids
        ):
            raise ValueError("selected_subject_id must identify an available subject")
        # DTO construction is part of the owned RENDER read boundary. Keep a
        # cancellation point on both sides of every potentially large class
        # copy; ordinary non-owned callers observe these as no-ops.
        from .owned_work import owned_work_checkpoint  # noqa: PLC0415

        copied_store: dict[object, np.ndarray] = {}
        total_classes = len(self.saliency_by_class)
        for index, (key, value) in enumerate(self.saliency_by_class.items()):
            owned_work_checkpoint(
                "Copying saliency classes",
                completed=index,
                total=total_classes,
            )
            copied_store[key] = readonly_array(value)
            owned_work_checkpoint(
                "Copying saliency classes",
                completed=index + 1,
                total=total_classes,
            )
        if not copied_store:
            raise ValueError(f"No {method} saliency is available for this run")
        sfreq = float(self.sfreq)
        tmin = float(self.tmin)
        if not np.isfinite(sfreq) or sfreq <= 0:
            raise ValueError("Sampling frequency must be finite and positive")
        if not np.isfinite(tmin):
            raise ValueError("Epoch start time must be finite")
        source_split = str(self.source_split or "unknown").strip() or "unknown"
        aggregation = str(self.aggregation or "per-epoch").strip() or "per-epoch"
        if (
            isinstance(self.fold_count, bool)
            or not isinstance(self.fold_count, int)
            or self.fold_count < 1
        ):
            raise ValueError("fold_count must be a positive integer")
        if type(self.normalized) is not bool:
            raise TypeError("normalized must be a bool")
        if not isinstance(self.producer_identities, tuple):
            raise TypeError(
                "producer_identities must contain SaliencyProducerIdentity values"
            )
        identity_class = (
            _saliency_producer_identity_class() if self.producer_identities else None
        )
        if identity_class is not None and any(
            not isinstance(identity, identity_class)
            for identity in self.producer_identities
        ):
            raise TypeError(
                "producer_identities must contain SaliencyProducerIdentity values"
            )
        object.__setattr__(self, "method", method)
        object.__setattr__(
            self,
            "saliency_by_class",
            _PublishedSaliencyArrays(copied_store),
        )
        object.__setattr__(
            self,
            "class_map",
            tuple((key, str(name)) for key, name in self.class_map),
        )
        object.__setattr__(
            self,
            "event_ids",
            MappingProxyType(
                {str(name): int(code) for name, code in self.event_ids.items()}
            ),
        )
        object.__setattr__(
            self,
            "channel_names",
            tuple(str(name) for name in self.channel_names),
        )
        object.__setattr__(
            self,
            "channel_positions",
            tuple(
                tuple(float(coordinate) for coordinate in position)
                for position in self.channel_positions
            ),
        )
        object.__setattr__(self, "sfreq", sfreq)
        object.__setattr__(self, "tmin", tmin)
        object.__setattr__(self, "source_split", source_split)
        object.__setattr__(self, "aggregation", aggregation)

    @property
    def expected_class_count(self) -> int | None:
        """Return the authoritative model-class count when published."""
        return len(self.class_map) or None

    def get_channel_names(self) -> list[str]:
        """Return a detached channel-name list for existing render algorithms."""
        return list(self.channel_names)

    def get_montage_position(self) -> list[tuple[float, ...]]:
        """Return detached montage positions for existing render algorithms."""
        return list(self.channel_positions)

    def get_model_args(self) -> dict[str, float]:
        """Return the sampling metadata used by existing render algorithms."""
        return {"sfreq": self.sfreq}

    @property
    def event_id(self) -> Mapping[str, int]:
        """Expose immutable event IDs to existing render algorithms."""
        return self.event_ids

    @property
    def label_map(self) -> Mapping[object, str]:
        """Expose the validated class map without mutable dataset access."""
        return MappingProxyType(dict(self.class_map))


@dataclass(frozen=True)
class SaliencyRenderPublication:
    """One render payload proven to match an application/training generation."""

    request: SaliencyRenderRequest
    generation: int
    training_generation: int
    data: SaliencyRenderData
    operation_id: str | None = None
    split_specification_fingerprint: str | None = None
    split_epoch_revision: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request, SaliencyRenderRequest):
            raise TypeError("request must be a SaliencyRenderRequest")
        if self.generation != self.request.publication_generation:
            raise ValueError("render generation must match its request")
        if (
            isinstance(self.training_generation, bool)
            or not isinstance(self.training_generation, int)
            or self.training_generation < 0
        ):
            raise ValueError("training_generation must be a non-negative integer")
        if not isinstance(self.data, SaliencyRenderData):
            raise TypeError("data must be SaliencyRenderData")
        if self.operation_id is not None and (
            not isinstance(self.operation_id, str) or not self.operation_id.strip()
        ):
            raise TypeError("operation_id must be a non-empty string or None")
        if self.split_specification_fingerprint is not None and (
            not isinstance(self.split_specification_fingerprint, str)
            or not self.split_specification_fingerprint.strip()
        ):
            raise TypeError(
                "split_specification_fingerprint must be a non-empty string or None"
            )
        if self.split_epoch_revision is not None and (
            isinstance(self.split_epoch_revision, bool)
            or not isinstance(self.split_epoch_revision, int)
            or self.split_epoch_revision < 1
        ):
            raise TypeError("split_epoch_revision must be a positive integer or None")


def _plan_runs(holder: Any) -> list[Any]:
    getter = getattr(holder, "get_plans", None)
    value = getter() if callable(getter) else getattr(holder, "train_record_list", ())
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        return []
    return list(value)


def _holder_and_run(
    holders: list[Any],
    identity: SaliencyRunIdentity,
) -> tuple[Any, Any]:
    plan_index = identity.plan.plan_index
    if plan_index >= len(holders):
        raise SaliencyRenderPublisher._target_error(
            "The selected training plan is no longer available"
        )
    holder = holders[plan_index]
    runs = _plan_runs(holder)
    if identity.run_index >= len(runs):
        raise SaliencyRenderPublisher._target_error(
            "The selected training run is no longer available"
        )
    return holder, runs[identity.run_index]


def _saliency_eval_record(run: Any) -> Any | None:
    getter = getattr(run, "get_saliency_eval_record", None)
    if callable(getter):
        return getter()
    record_getter = getattr(run, "get_eval_record", None)
    if callable(record_getter):
        return record_getter()
    return getattr(run, "eval_record", None)


def _record_source_split(eval_record: Any) -> str:
    return str(getattr(eval_record, "evaluation_split", None) or "unknown").strip()


def _epoch_data_for_holder(holder: Any) -> Any:
    dataset_getter = getattr(holder, "get_dataset", None)
    dataset = (
        dataset_getter()
        if callable(dataset_getter)
        else getattr(holder, "dataset", None)
    )
    epoch_getter = getattr(dataset, "get_epoch_data", None)
    epoch_data = epoch_getter() if callable(epoch_getter) else None
    if epoch_data is None:
        raise SaliencyRenderPublisher._target_error(
            "EEG epoch data is no longer available"
        )
    return epoch_data


def _saliency_producer_identity(
    holder: Any,
    run: Any,
    eval_record: Any,
) -> Any | None:
    builder = getattr(holder, "build_saliency_producer_identity", None)
    source_split = _record_source_split(eval_record)
    if not callable(builder) or source_split not in {"test", "validation"}:
        return None
    context = getattr(eval_record, "saliency_context", None)
    fingerprint = getattr(context, "epoch_data_fingerprint", None)
    if not isinstance(fingerprint, str):
        return None
    return builder(
        run,
        evaluation_split=source_split,
        sealed_epoch_data_fingerprint=fingerprint,
    )


def _context_axis_identity(context: Any) -> tuple[Any, ...]:
    return (
        tuple(getattr(context, "class_map", ())),
        tuple(getattr(context, "channel_names", ())),
        float(context.sampling_frequency_hz),
        float(context.epoch_start_seconds),
        float(context.epoch_end_seconds),
        int(context.epoch_sample_count),
        getattr(context, "montage_fingerprint", None),
        str(context.epoch_data_fingerprint),
    )


def _ordered_store_keys(
    store: Mapping[object, Any],
    class_map: tuple[tuple[object, str], ...],
) -> tuple[object, ...] | None:
    indexed = tuple(range(len(class_map)))
    if all(key in store for key in indexed):
        return indexed
    event_codes = tuple(key for key, _name in class_map)
    if all(key in store for key in event_codes):
        return event_codes
    names = tuple(name for _key, name in class_map)
    if all(name in store for name in names):
        return names
    return None


def _validated_method_shape(
    records: list[Any],
    method: str,
    class_map: tuple[tuple[object, str], ...],
) -> tuple[tuple[object, ...], tuple[int, int]] | None:
    attribute = SALIENCY_METHOD_STORE_NAMES[method]
    expected_keys: tuple[object, ...] | None = None
    trailing_shape: tuple[int, int] | None = None
    expected_parameters: object | None = None
    for record in records:
        method_parameters = getattr(record, "saliency_method_parameters", None)
        if (
            not isinstance(method_parameters, Mapping)
            or method not in method_parameters
        ):
            return None
        parameters = method_parameters[method]
        if expected_parameters is None:
            expected_parameters = parameters
        elif parameters != expected_parameters:
            return None
        store = getattr(record, attribute, None)
        if not isinstance(store, Mapping) or not store:
            return None
        keys = _ordered_store_keys(store, class_map)
        if keys is None or (expected_keys is not None and keys != expected_keys):
            return None
        expected_keys = keys
        labels = np.asarray(getattr(record, "label", None))
        if labels.ndim != 1:
            return None
        for class_index, key in enumerate(keys):
            values = np.asarray(store[key])
            if (
                values.ndim != 3
                or values.shape[0] < 1
                or values.shape[0] != int(np.count_nonzero(labels == class_index))
                or not np.issubdtype(values.dtype, np.number)
            ):
                return None
            shape = (int(values.shape[1]), int(values.shape[2]))
            if trailing_shape is None:
                trailing_shape = shape
            elif shape != trailing_shape:
                return None
    if expected_keys is None or trailing_shape is None:
        return None
    return expected_keys, trailing_shape


def build_saliency_cross_fold_choices(
    plans: Iterable[Any],
) -> tuple[SaliencyCrossFoldChoice, ...]:
    """Publish pooled out-of-fold summaries admitted by Evaluation evidence."""
    return tuple(
        saliency
        for _, saliency in visualization_cross_fold_choices(plans)
        if saliency is not None
    )


def visualization_cross_fold_choices(
    plans: Iterable[Any],
) -> Iterator[tuple[EvaluationCrossFoldChoice, SaliencyCrossFoldChoice | None]]:
    """Pair each admitted evaluation fold set with its available saliency."""
    indexed_plans = list(plans)
    for evaluation in build_evaluation_cross_fold_choices(indexed_plans):
        try:
            saliency = _validate_saliency_cross_fold_choice(indexed_plans, evaluation)
        except (AssertionError, TypeError, ValueError):
            yield evaluation, None
        else:
            yield evaluation, saliency.choice


def _saliency_members(evaluation_choice: Any) -> tuple[SaliencyRunIdentity, ...]:
    return tuple(
        SaliencyRunIdentity(
            plan=SaliencyPlanIdentity(member.plan.plan_index),
            run_index=member.run_index,
        )
        for member in evaluation_choice.identity.members
    )


def _validate_saliency_cross_fold_choice(
    indexed_plans: list[Any],
    evaluation_choice: Any,
) -> _ValidatedSaliencyCrossFoldChoice:
    members = _saliency_members(evaluation_choice)
    records: list[Any] = []
    contexts: list[Any] = []
    epoch_data_items: list[Any] = []
    source_splits: set[str] = set()
    repeats: set[int] = set()
    for member in members:
        holder, run = _holder_and_run(indexed_plans, member)
        repeat = getattr(run, "repeat", None)
        if isinstance(repeat, bool) or not isinstance(repeat, int):
            raise ValueError("cross-fold run repeat is unavailable")
        repeats.add(repeat)
        record = _saliency_eval_record(run)
        if record is None:
            raise ValueError("cross-fold saliency record is unavailable")
        source_split = _record_source_split(record)
        if source_split != "test":
            raise ValueError("cross-fold saliency must use test data")
        source_splits.add(source_split)
        producer_identity = _saliency_producer_identity(holder, run, record)
        validator = getattr(record, "validate_sealed_saliency_render_snapshot", None)
        if producer_identity is None or not callable(validator):
            raise ValueError("saliency provenance is unavailable")
        epoch_data = _epoch_data_for_holder(holder)
        context = validator(
            epoch_data,
            producer_identity=producer_identity,
        )
        records.append(record)
        contexts.append(context)
        epoch_data_items.append(epoch_data)
    if len(repeats) != 1 or len(source_splits) != 1:
        raise ValueError("cross-fold run identity differs")
    axis_identities = {_context_axis_identity(context) for context in contexts}
    if len(axis_identities) != 1:
        raise ValueError("cross-fold EEG axes differ")
    class_map = tuple(getattr(contexts[0], "class_map", ()))
    if not class_map:
        raise ValueError("cross-fold class map is unavailable")
    methods: list[str] = []
    class_store_keys: tuple[object, ...] | None = None
    for method in SALIENCY_METHOD_STORE_NAMES:
        method_shape = _validated_method_shape(records, method, class_map)
        if method_shape is None:
            continue
        store_keys, _shape = method_shape
        if class_store_keys is None:
            class_store_keys = store_keys
        elif class_store_keys != store_keys:
            continue
        methods.append(method)
    if not methods or class_store_keys is None:
        raise ValueError("cross-fold methods are incomplete")
    return _ValidatedSaliencyCrossFoldChoice(
        choice=SaliencyCrossFoldChoice(
            identity=SaliencyCrossFoldIdentity(members=members),
            display_name=evaluation_choice.display_name,
            run_label=evaluation_choice.run_label,
            methods=tuple(methods),
            source_split="test",
            classes=tuple(
                SaliencyCrossFoldClass(
                    class_index=index,
                    display_name=str(class_map[index][1]),
                    event_code=class_map[index][0],
                    store_key=store_key,
                )
                for index, store_key in enumerate(class_store_keys)
            ),
        ),
        records=tuple(records),
        contexts=tuple(contexts),
        epoch_data=tuple(epoch_data_items),
    )


def _immutable_blocks(
    shape: tuple[int, ...], dtype: np.dtype, blocks: Iterable[np.ndarray]
) -> np.ndarray:
    """Write contiguous numeric blocks directly into this class's final storage."""
    if dtype.hasobject:
        raise TypeError("Saliency arrays must not contain Python objects")
    with BytesIO() as storage:
        byte_count = prod(shape) * dtype.itemsize
        if byte_count:
            storage.seek(byte_count - 1)
            storage.write(b"\0")
            storage.seek(0)
        for block in blocks:
            storage.write(np.ascontiguousarray(block, dtype=dtype).data)
        if storage.tell() != byte_count:
            raise ValueError("Saliency values do not match the expected shape")
        return np.ndarray(shape, dtype=dtype, buffer=storage.getvalue())


def _render_class_arrays(
    arrays: tuple[np.ndarray, ...], *, scale: float | None, fold_stage: str = ""
) -> np.ndarray:
    """Pool or normalize a class without a second full-size payload."""
    from .owned_work import owned_work_checkpoint  # noqa: PLC0415

    if len(arrays) == 1 and scale is None:
        return readonly_array(arrays[0])
    dtype = np.result_type(*(array.dtype for array in arrays))
    if scale is not None and not np.issubdtype(dtype, np.floating):
        dtype = np.dtype(np.float64)
    shape = arrays[0].shape
    if len(arrays) > 1:
        if not shape or any(a.shape[1:] != shape[1:] or not a.ndim for a in arrays):
            raise ValueError(
                "Cross-fold saliency arrays must share channel and time axes"
            )
        shape = (sum(array.shape[0] for array in arrays), *shape[1:])

    def blocks() -> Iterator[np.ndarray]:
        for index, array in enumerate(arrays):
            if fold_stage:
                owned_work_checkpoint(fold_stage, completed=index, total=len(arrays))
            for block in np.nditer(
                array,
                flags=["external_loop", "buffered", "zerosize_ok"],
                order="C",
                op_dtypes=[dtype],
                casting="safe",
                buffersize=65536,
            ):
                yield (
                    np.asarray(block)
                    if scale is None
                    else np.divide(block, np.asarray(scale, dtype=dtype))
                )
            if fold_stage:
                owned_work_checkpoint(
                    fold_stage, completed=index + 1, total=len(arrays)
                )

    return _immutable_blocks(shape, dtype, blocks())


def _normalize_saliency_store(
    store: Mapping[object, Any],
) -> dict[object, np.ndarray]:
    # Normalization is also used by the owned RENDER path.  These checkpoints
    # are no-ops for ordinary callers and become cooperative cancellation
    # boundaries when the controller has bound an operation to this thread.
    from .owned_work import owned_work_checkpoint  # noqa: PLC0415

    arrays: dict[object, np.ndarray] = {}
    total = len(store)
    for index, (key, value) in enumerate(store.items()):
        owned_work_checkpoint(
            "Inspecting saliency values",
            completed=index,
            total=total,
        )
        arrays[key] = np.asarray(value)
    if not arrays:
        raise PreconditionError(
            "Saliency data is unavailable for normalization",
            diagnostics={"retryable": False},
        )
    maxima: list[float] = []
    for index, values in enumerate(arrays.values()):
        owned_work_checkpoint(
            "Validating saliency values",
            completed=index,
            total=total,
        )
        if not np.isfinite(values).all():
            raise PreconditionError(
                "Saliency data contains non-finite values",
                diagnostics={"retryable": False},
            )
        maxima.append(
            max(abs(float(values.min(initial=0))), abs(float(values.max(initial=0))))
        )
    scale = max(maxima)
    normalized: dict[object, np.ndarray] = {}
    for index, (key, values) in enumerate(arrays.items(), start=1):
        owned_work_checkpoint(
            "Normalizing saliency values",
            completed=index - 1,
            total=total,
        )
        normalized[key] = _render_class_arrays(
            (values,), scale=scale if scale > np.finfo(np.float64).eps else None
        )
        owned_work_checkpoint(
            "Normalizing saliency values",
            completed=index,
            total=total,
        )
    return normalized


def _pool_cross_fold_saliency(
    fold_stores: tuple[Mapping[object, Any], ...],
    classes: tuple[SaliencyCrossFoldClass, ...],
    *,
    normalize: bool,
) -> dict[object, np.ndarray]:
    """Pool every admitted fold once into final owned render arrays."""
    from .owned_work import owned_work_checkpoint  # noqa: PLC0415

    arrays_by_key: dict[object, tuple[np.ndarray, ...]] = {}
    read_total = len(classes) * len(fold_stores)
    read_count = 0
    for item in classes:
        class_arrays: list[np.ndarray] = []
        for store in fold_stores:
            owned_work_checkpoint(
                "Reading cross-fold saliency",
                completed=read_count,
                total=read_total,
            )
            class_arrays.append(np.asarray(store[item.store_key]))
            read_count += 1
            owned_work_checkpoint(
                "Reading cross-fold saliency",
                completed=read_count,
                total=read_total,
            )
        arrays_by_key[item.store_key] = tuple(class_arrays)

    def concatenate_classes(stage: str) -> dict[object, np.ndarray]:
        pooled: dict[object, np.ndarray] = {}
        total = len(arrays_by_key)
        for index, (key, arrays) in enumerate(arrays_by_key.items()):
            owned_work_checkpoint(stage, completed=index, total=total)
            pooled[key] = _render_class_arrays(arrays, scale=None)
            owned_work_checkpoint(stage, completed=index + 1, total=total)
        return pooled

    if not normalize:
        return concatenate_classes("Pooling cross-fold saliency classes")

    maxima: list[float] = []
    scale_total = sum(len(arrays) for arrays in arrays_by_key.values())
    scale_count = 0
    for arrays in arrays_by_key.values():
        for values in arrays:
            owned_work_checkpoint(
                "Scaling cross-fold saliency",
                completed=scale_count,
                total=scale_total,
            )
            maxima.append(
                max(
                    abs(float(values.min(initial=0))), abs(float(values.max(initial=0)))
                )
            )
            scale_count += 1
            owned_work_checkpoint(
                "Scaling cross-fold saliency",
                completed=scale_count,
                total=scale_total,
            )
    scale = max(maxima)
    if scale <= np.finfo(np.float64).eps:
        return concatenate_classes("Pooling cross-fold saliency classes")

    pooled: dict[object, np.ndarray] = {}
    class_total = len(arrays_by_key)
    for class_index, (key, arrays) in enumerate(arrays_by_key.items()):
        owned_work_checkpoint(
            "Normalizing cross-fold saliency classes",
            completed=class_index,
            total=class_total,
        )
        pooled[key] = _render_class_arrays(
            arrays, scale=scale, fold_stage="Normalizing cross-fold saliency folds"
        )
        owned_work_checkpoint(
            "Normalizing cross-fold saliency classes",
            completed=class_index + 1,
            total=class_total,
        )
    return pooled


def normalized_saliency_render_publication(
    publication: SaliencyRenderPublication,
) -> SaliencyRenderPublication:
    """Derive the existing display normalization from a verified raw DTO."""
    if not isinstance(publication, SaliencyRenderPublication):
        raise TypeError("publication must be a SaliencyRenderPublication")
    if publication.request.normalize:
        if not publication.data.normalized:
            raise ValueError("normalized render request contains raw saliency data")
        return publication
    if publication.data.normalized:
        raise ValueError("raw render request contains normalized saliency data")

    source = publication.data
    normalized_data = SaliencyRenderData(
        method=source.method,
        saliency_by_class=_normalize_saliency_store(source.saliency_by_class),
        class_map=source.class_map,
        event_ids=source.event_ids,
        channel_names=source.channel_names,
        channel_positions=source.channel_positions,
        sfreq=source.sfreq,
        tmin=source.tmin,
        source_split=source.source_split,
        aggregation=source.aggregation,
        fold_count=source.fold_count,
        normalized=True,
        producer_identities=source.producer_identities,
        subject_choices=source.subject_choices,
        selected_subject_id=source.selected_subject_id,
    )
    return SaliencyRenderPublication(
        request=replace(publication.request, normalize=True),
        generation=publication.generation,
        training_generation=publication.training_generation,
        data=normalized_data,
        operation_id=publication.operation_id,
        split_specification_fingerprint=publication.split_specification_fingerprint,
        split_epoch_revision=publication.split_epoch_revision,
    )


class SaliencyRenderPublisher:
    """Copy one domain render target across a verified read boundary."""

    def __init__(
        self,
        *,
        training_runtime: TrainingRuntimePort,
        get_publication: Callable[[], ApplicationViewPublication],
        capture_training_boundary: Callable[[], TrainingReadBoundary],
        effective_montage_provider: Callable[[], Any] | None = None,
    ) -> None:
        self._training_runtime = training_runtime
        self._get_publication = get_publication
        self._capture_training_boundary = capture_training_boundary
        self._effective_montage_provider = effective_montage_provider

    def publish(self, request: SaliencyRenderRequest) -> SaliencyRenderPublication:
        """Return a detached payload or reject a generation-crossing read."""
        if not isinstance(request, SaliencyRenderRequest):
            raise TypeError("request must be a SaliencyRenderRequest")
        before_publication = self._get_publication()
        before_boundary = self._capture_training_boundary()
        self._validate_guard(
            request,
            publication=before_publication,
            boundary=before_boundary,
        )

        data = self._copy_render_data(request)

        after_boundary = self._capture_training_boundary()
        after_publication = self._get_publication()
        if (
            after_publication.generation != before_publication.generation
            or after_publication.usable is False
            or after_boundary != before_boundary
            or not after_boundary.stable
        ):
            raise self._stale_error(
                request,
                before_publication,
                after_publication,
                before_boundary,
                after_boundary,
            )
        self._validate_guard(
            request,
            publication=after_publication,
            boundary=after_boundary,
        )
        publication_state = getattr(after_publication, "state", None)
        dataset_state = getattr(publication_state, "dataset", None)
        split_fingerprint = getattr(
            dataset_state, "split_specification_fingerprint", None
        )
        split_epoch_revision = getattr(dataset_state, "split_epoch_revision", None)
        return SaliencyRenderPublication(
            request=request,
            generation=after_publication.generation,
            training_generation=after_boundary.token.generation,
            data=data,
            split_specification_fingerprint=(
                split_fingerprint
                if isinstance(split_fingerprint, str) and split_fingerprint.strip()
                else None
            ),
            split_epoch_revision=(
                split_epoch_revision
                if isinstance(split_epoch_revision, int)
                and not isinstance(split_epoch_revision, bool)
                and split_epoch_revision > 0
                else None
            ),
        )

    def _validate_guard(
        self,
        request: SaliencyRenderRequest,
        *,
        publication: ApplicationViewPublication,
        boundary: TrainingReadBoundary,
    ) -> None:
        if (
            not publication.usable
            or publication.generation != request.publication_generation
            or not boundary.stable
            or publication.training_boundary != boundary
        ):
            raise self._stale_error(
                request,
                publication,
                publication,
                boundary,
                boundary,
            )

    def _copy_render_data(self, request: SaliencyRenderRequest) -> SaliencyRenderData:
        if not self._training_runtime.has_trainer():
            raise self._target_error("Training results are no longer available")
        holders = self._iterable_items(
            self._training_runtime.training_plan_holders(),
            "Training plan collection",
        )
        if isinstance(request.run, SaliencyCrossFoldIdentity):
            return self._copy_cross_fold_render_data(request, holders)
        return self._copy_single_run_render_data(request, holders)

    def _copy_single_run_render_data(
        self,
        request: SaliencyRenderRequest,
        holders: list[Any],
    ) -> SaliencyRenderData:
        if not isinstance(request.run, SaliencyRunIdentity):
            raise TypeError("single-run render requires a SaliencyRunIdentity")
        plan_index = request.run.plan.plan_index
        if plan_index >= len(holders):
            raise self._target_error(
                "The selected training plan is no longer available"
            )
        holder = holders[plan_index]
        runs_getter = getattr(holder, "get_plans", None)
        runs = (
            self._iterable_items(runs_getter(), "Training run collection")
            if callable(runs_getter)
            else []
        )
        if request.run.run_index >= len(runs):
            raise self._target_error("The selected training run is no longer available")
        run = runs[request.run.run_index]
        eval_record = _saliency_eval_record(run)
        if eval_record is None:
            raise self._target_error("The selected run has no evaluation record")

        dataset_getter = getattr(holder, "get_dataset", None)
        dataset = (
            dataset_getter()
            if callable(dataset_getter)
            else getattr(holder, "dataset", None)
        )
        epoch_getter = getattr(dataset, "get_epoch_data", None)
        epoch_data = epoch_getter() if callable(epoch_getter) else None
        if epoch_data is None:
            raise self._target_error("EEG epoch data is no longer available")

        saliency_store = self._saliency_store(eval_record, request.method)
        class_map, producer_identities = self._validated_class_map(
            eval_record,
            epoch_data,
            producer_identity=_saliency_producer_identity(holder, run, eval_record),
        )
        saliency_store, subject_choices = self._subject_saliency_store(
            request,
            dataset,
            epoch_data,
            eval_record,
            saliency_store,
            class_map,
        )
        self._validate_subject_selection(request, subject_choices)
        if request.normalize:
            saliency_store = _normalize_saliency_store(saliency_store)
        return self._render_data_from_epoch(
            request=request,
            epoch_data=epoch_data,
            saliency_store=saliency_store,
            class_map=class_map,
            source_split=_record_source_split(eval_record),
            aggregation="per-epoch",
            fold_count=1,
            producer_identities=producer_identities,
            subject_choices=subject_choices,
        )

    def _copy_cross_fold_render_data(
        self,
        request: SaliencyRenderRequest,
        holders: list[Any],
    ) -> SaliencyRenderData:
        if not isinstance(request.run, SaliencyCrossFoldIdentity):
            raise TypeError("cross-fold render requires a SaliencyCrossFoldIdentity")
        evaluation_choice = next(
            (
                candidate
                for candidate in build_evaluation_cross_fold_choices(holders)
                if SaliencyCrossFoldIdentity(
                    members=_saliency_members(candidate),
                )
                == request.run
            ),
            None,
        )
        if evaluation_choice is None:
            raise self._target_error(
                "The selected cross-fold saliency summary is no longer available"
            )
        try:
            validated = _validate_saliency_cross_fold_choice(
                holders,
                evaluation_choice,
            )
        except (AssertionError, TypeError, ValueError):
            raise self._target_error(
                "The selected cross-fold saliency summary is no longer available"
            ) from None
        choice = validated.choice
        if choice.identity != request.run or request.method not in choice.methods:
            raise self._target_error(
                "The selected cross-fold saliency summary is no longer available"
            )

        if not validated.epoch_data or not validated.contexts:
            raise self._target_error("Cross-fold epoch metadata is unavailable")
        fold_stores: list[Mapping[object, Any]] = []
        subject_names: dict[int, str] = {}
        for member, record, epoch_data, context in zip(
            choice.identity.members,
            validated.records,
            validated.epoch_data,
            validated.contexts,
            strict=True,
        ):
            holder, _run = _holder_and_run(holders, member)
            store, subjects = self._subject_saliency_store(
                request,
                holder.get_dataset(),
                epoch_data,
                record,
                self._saliency_store(record, request.method),
                tuple(context.class_map),
            )
            fold_stores.append(store)
            subject_names.update(subjects)
        subject_choices = tuple(sorted(subject_names.items()))
        self._validate_subject_selection(request, subject_choices)
        aggregated = _pool_cross_fold_saliency(
            tuple(fold_stores),
            choice.classes,
            normalize=request.normalize,
        )
        first_class_map = tuple(
            (key, str(name))
            for key, name in getattr(validated.contexts[0], "class_map", ())
        )
        if not first_class_map:
            raise self._target_error("Cross-fold class metadata is unavailable")
        identity_class = _saliency_producer_identity_class()
        return self._render_data_from_epoch(
            request=request,
            epoch_data=validated.epoch_data[0],
            saliency_store=aggregated,
            class_map=first_class_map,
            source_split=choice.source_split,
            aggregation="pooled out-of-fold epochs",
            fold_count=len(choice.identity.members),
            producer_identities=tuple(
                identity
                for context in validated.contexts
                if isinstance(
                    (identity := getattr(context, "producer_identity", None)),
                    identity_class,
                )
            ),
            subject_choices=subject_choices,
        )

    @staticmethod
    def _validate_subject_selection(
        request: SaliencyRenderRequest,
        subject_choices: tuple[tuple[int, str], ...],
    ) -> None:
        if request.subject_id is not None and request.subject_id not in dict(
            subject_choices
        ):
            raise SaliencyRenderPublisher._target_error(
                "The selected subject has no saliency trials in this selection"
            )

    @staticmethod
    def _subject_saliency_store(
        request: SaliencyRenderRequest,
        dataset: Any,
        epoch_data: Any,
        record: Any,
        store: Mapping[object, Any],
        class_map: tuple[tuple[object, str], ...],
    ) -> tuple[Mapping[object, Any], tuple[tuple[int, str], ...]]:
        """Match stored class rows to the unshuffled evaluation split order.

        Producer validation has already verified the exact split. Evaluation
        traverses np.flatnonzero(mask), then retains that order within each
        true-label class. No model work or persisted representation is needed.
        """
        subject_getter = getattr(epoch_data, "get_subject_list", None)
        names_getter = getattr(epoch_data, "get_subject_map", None)
        if not callable(subject_getter) or not callable(names_getter):
            if request.subject_id is None:
                return store, ()
            raise SaliencyRenderPublisher._target_error(
                "Subject mapping is unavailable for this saliency result"
            )

        def invalid_mapping() -> PreconditionError:
            return SaliencyRenderPublisher._target_error(
                "Subject mapping does not match the saved saliency evaluation"
            )

        split = _record_source_split(record)
        mask_name = {"test": "test_mask", "validation": "val_mask"}.get(split)
        label_getter = getattr(epoch_data, "get_label_list", None)
        if mask_name is None or not callable(label_getter):
            raise invalid_mapping()
        subjects = np.asarray(subject_getter())
        labels = np.asarray(label_getter())
        mask = np.asarray(getattr(dataset, mask_name, None))
        names = names_getter()
        saved_labels = np.asarray(getattr(record, "label", None))
        if (
            subjects.ndim != 1
            or not np.issubdtype(subjects.dtype, np.integer)
            or bool(np.any(subjects < 0))
            or labels.ndim != 1
            or subjects.shape != labels.shape
            or mask.dtype != np.dtype(bool)
            or mask.shape != labels.shape
            or saved_labels.ndim != 1
            or not np.issubdtype(saved_labels.dtype, np.integer)
            or bool(np.any((saved_labels < 0) | (saved_labels >= len(class_map))))
            or not np.array_equal(labels[mask], saved_labels)
            or not isinstance(names, Mapping)
        ):
            raise invalid_mapping()
        split_subjects = subjects[mask]
        present_ids = tuple(int(value) for value in np.unique(split_subjects))
        if any(
            subject_id not in names
            or not isinstance(names[subject_id], str)
            or not names[subject_id].strip()
            for subject_id in present_ids
        ):
            raise invalid_mapping()
        choices = tuple((subject_id, names[subject_id]) for subject_id in present_ids)
        keys = _ordered_store_keys(store, class_map)
        if keys is None or len(keys) != len(store):
            raise invalid_mapping()
        filtered: dict[object, np.ndarray] = {}
        for class_index, key in enumerate(keys):
            class_subjects = split_subjects[saved_labels == class_index]
            values = np.asarray(store[key])
            if values.ndim != 3 or values.shape[0] != len(class_subjects):
                raise invalid_mapping()
            if request.subject_id is not None:
                rows = np.flatnonzero(class_subjects == request.subject_id)
                if len(rows) == len(values):
                    filtered[key] = values
                else:
                    filtered[key] = _immutable_blocks(
                        (len(rows), *values.shape[1:]),
                        values.dtype,
                        (values[index] for index in rows),
                    )
        return (filtered if request.subject_id is not None else store), choices

    def _render_data_from_epoch(
        self,
        *,
        request: SaliencyRenderRequest,
        epoch_data: Any,
        saliency_store: Mapping[object, Any],
        class_map: tuple[tuple[object, str], ...],
        source_split: str,
        aggregation: str,
        fold_count: int,
        producer_identities: tuple[SaliencyProducerIdentity, ...] = (),
        subject_choices: tuple[tuple[int, str], ...] = (),
    ) -> SaliencyRenderData:
        event_ids = getattr(epoch_data, "event_id", {}) or {}
        if not isinstance(event_ids, Mapping):
            raise PreconditionError(
                "Saliency render event metadata is unavailable",
                diagnostics={"retryable": True},
            )
        channel_names = self._iterable_items(
            self._required_call(epoch_data, "get_channel_names"),
            "Channel-name collection",
        )
        positions_getter = getattr(epoch_data, "get_montage_position", None)
        positions = (
            self._iterable_items(
                positions_getter(),
                "Channel-position collection",
            )
            if callable(positions_getter)
            else []
        )
        if len(positions) != len(channel_names):
            positions = []
        elif any(position is None for position in positions) and (
            request.view not in _POSITION_DEPENDENT_VIEWS
        ):
            # Partial layouts retain the complete EEG channel axis.  Their
            # geometry is not used by channel-time rendering, so do not carry
            # incomplete coordinates into the detached render DTO.
            positions = []
        if positions and request.view in _POSITION_DEPENDENT_VIEWS:
            geometry = project_montage_geometry(
                positions,
                coordinate_dimension=3,
            )
            if not geometry.supports_view(request.view):
                raise self._position_precondition_error(request.view)
            positions = list(geometry.positions)
        if not positions and request.view in _POSITION_DEPENDENT_VIEWS:
            positions = self._automatic_montage_projection(
                channel_names,
                view=request.view,
            )
            if not positions:
                raise self._position_precondition_error(request.view)
        model_args = self._required_call(epoch_data, "get_model_args")
        sfreq = model_args.get("sfreq") if isinstance(model_args, dict) else None
        if sfreq is None:
            sfreq = getattr(epoch_data, "sfreq", None)
        if sfreq is None:
            raise PreconditionError(
                "Saliency render sampling frequency is unavailable",
                diagnostics={"retryable": True},
            )
        return SaliencyRenderData(
            method=request.method,
            saliency_by_class=saliency_store,
            class_map=class_map,
            event_ids=event_ids,
            channel_names=tuple(channel_names or ()),
            channel_positions=tuple(tuple(position) for position in positions),
            sfreq=float(sfreq),
            tmin=float(getattr(epoch_data, "tmin", 0.0)),
            source_split=source_split,
            aggregation=aggregation,
            fold_count=fold_count,
            normalized=request.normalize,
            producer_identities=producer_identities,
            subject_choices=subject_choices,
            selected_subject_id=request.subject_id,
        )

    def _automatic_montage_projection(
        self,
        channel_names: list[Any],
        *,
        view: str,
    ) -> list[tuple[float, float, float]] | None:
        provider = self._effective_montage_provider
        if provider is None:
            return None
        try:
            montage = provider()
        except Exception:
            return None
        if montage is None or getattr(montage, "source", None) != "bids":
            return None
        names = tuple(str(name) for name in getattr(montage, "channel_names", ()))
        positions: tuple[object, ...] = tuple(getattr(montage, "positions_m", ()))
        if len(names) != len(positions) or len(set(names)) != len(names):
            return None
        by_name = dict(zip(names, positions, strict=True))
        ordered: list[object] = []
        for channel_name in channel_names:
            normalized_name = str(channel_name)
            source_position = by_name.get(normalized_name)
            if source_position is None:
                return None
            ordered.append(source_position)
        raw_coordinate_dimension = getattr(montage, "coordinate_dimension", 3)
        coordinate_dimension: MontageCoordinateDimension | None
        if raw_coordinate_dimension == 2:
            coordinate_dimension = 2
        elif raw_coordinate_dimension == 3:
            coordinate_dimension = 3
        else:
            coordinate_dimension = None
        geometry = project_montage_geometry(
            ordered,
            coordinate_dimension=coordinate_dimension,
        )
        supports_topographic = geometry.supports_topographic and bool(
            getattr(
                montage,
                "supports_topographic",
                geometry.supports_topographic,
            )
        )
        supports_three_dimensional = geometry.supports_three_dimensional and bool(
            getattr(
                montage,
                "supports_three_dimensional",
                geometry.supports_three_dimensional,
            )
        )
        if view == "topographic_map" and not supports_topographic:
            return None
        if view == "three_dimensional" and not supports_three_dimensional:
            return None
        return list(geometry.positions)

    @staticmethod
    def _position_precondition_error(view: str) -> PreconditionError:
        return PreconditionError(
            "The selected visualization requires compatible electrode positions.",
            diagnostics={"retryable": True, "view": view},
        )

    @staticmethod
    def _validated_class_map(
        eval_record: Any,
        epoch_data: Any,
        *,
        producer_identity: Any | None = None,
    ) -> tuple[
        tuple[tuple[object, str], ...],
        tuple[SaliencyProducerIdentity, ...],
    ]:
        validator = getattr(
            eval_record, "validate_sealed_saliency_render_snapshot", None
        )
        if not callable(validator):
            raise PreconditionError(
                "Saliency identity context is unavailable. Recompute saliency "
                "before rendering.",
                diagnostics={"retryable": False},
            )
        context = validator(epoch_data, producer_identity=producer_identity)
        class_map = getattr(context, "class_map", None)
        if not class_map:
            raise PreconditionError(
                "Saliency identity context has no class mapping. Recompute "
                "saliency before rendering.",
                diagnostics={"retryable": False},
            )
        context_identity = getattr(context, "producer_identity", None)
        identity_class = _saliency_producer_identity_class()
        typed_identities = (
            (context_identity,) if isinstance(context_identity, identity_class) else ()
        )
        return tuple((key, str(name)) for key, name in class_map), typed_identities

    @staticmethod
    def _saliency_store(eval_record: Any, method: str) -> Mapping[object, Any]:
        attribute = SALIENCY_METHOD_STORE_NAMES.get(method)
        if attribute is None:
            raise PreconditionError(
                f"Unknown saliency method: {method}",
                diagnostics={"retryable": False},
            )
        store = getattr(eval_record, attribute, None)
        if not isinstance(store, Mapping) or not store:
            raise PreconditionError(
                f"No {method} saliency is available for this run",
                diagnostics={"retryable": False},
            )
        return store

    @staticmethod
    def _required_call(target: Any, method_name: str) -> Any:
        method = getattr(target, method_name, None)
        if not callable(method):
            raise PreconditionError(
                f"Saliency render metadata {method_name} is unavailable",
                diagnostics={"retryable": True},
            )
        return method()

    @staticmethod
    def _iterable_items(value: object, description: str) -> list[Any]:
        if value is None:
            return []
        if isinstance(value, (str, bytes, Mapping)) or not isinstance(
            value,
            Iterable,
        ):
            raise PreconditionError(
                f"{description} is unavailable",
                diagnostics={"retryable": True},
            )
        return list(value)

    @staticmethod
    def _target_error(message: str) -> PreconditionError:
        return PreconditionError(
            f"{message}. Refresh Visualization and try again.",
            diagnostics={
                "saliency_render_stale": True,
                "retryable": True,
            },
        )

    @staticmethod
    def _stale_error(
        request: SaliencyRenderRequest,
        before_publication: ApplicationViewPublication,
        after_publication: ApplicationViewPublication,
        before_boundary: TrainingReadBoundary,
        after_boundary: TrainingReadBoundary,
    ) -> PreconditionError:
        return PreconditionError(
            "Visualization results changed while render data was being read. "
            "Refresh Visualization and try again.",
            diagnostics={
                "saliency_render_stale": True,
                "training_state_changed": before_boundary != after_boundary
                or not after_boundary.stable,
                "retryable": True,
                "publication_generation_before": request.publication_generation,
                "publication_generation_after": after_publication.generation,
                "observed_publication_generation_before": (
                    before_publication.generation
                ),
                "training_generation_before": before_boundary.token.generation,
                "training_generation_after": after_boundary.token.generation,
                "trainer_identity_changed": (
                    before_boundary.trainer_identity != after_boundary.trainer_identity
                ),
            },
        )


__all__ = [
    "SaliencyCrossFoldChoice",
    "SaliencyCrossFoldClass",
    "SaliencyCrossFoldIdentity",
    "SaliencyPlanIdentity",
    "SaliencyRenderData",
    "SaliencyRenderPublication",
    "SaliencyRenderPublisher",
    "SaliencyRenderRequest",
    "SaliencyRunIdentity",
    "SaliencySelectionIdentity",
    "build_saliency_cross_fold_choices",
    "normalized_saliency_render_publication",
    "visualization_cross_fold_choices",
]
