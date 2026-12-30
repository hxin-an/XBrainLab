"""Training working sets for draft previews and materialized splits.

Estimation uses the model, epoch dimensions and split masks. Live device memory,
confirmation and admission belong to resource_guard.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from itertools import islice
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from XBrainLab.backend.utils.logger import logger

from .errors import PreconditionError
from .owned_work import owned_work_checkpoint
from .resource_preflight import RISK_BLOCKING, RISK_SAFE, RISK_UNKNOWN, RISK_WARNING

if TYPE_CHECKING:
    from .state import EpochStateSnapshot

VRAM_SAFETY_MARGIN = 1.25
TRAINING_RAM_WORKING_SET_MULTIPLIER = 2.0
TRAINING_RAM_SAFETY_MARGIN = 1.25
TRAINING_RETAINED_GRADIENT_COPIES = 1
TRAINING_BEST_CHECKPOINT_COPIES = 3
TRAINING_INPUT_DTYPE_BYTES = 4
DEFAULT_ACTIVATION_FACTOR = 4.0
TRAINING_RUNTIME_WORKSPACE_BYTES = 64 * 1024 * 1024
MODEL_PARAMETER_FALLBACK_BYTES = 16 * 1024 * 1024
CLASS_COUNT_SCAN_LIMIT = 4_096
MODEL_ACTIVATION_FACTORS = {
    "eegnet": 8.0,
    "sccnet": 10.0,
    "shallowconvnet": 6.0,
    "shallowfbcspnet": 6.0,
    "deep4net": 12.0,
    "eegconformer": 18.0,
    "atcnet": 14.0,
    "eeginceptionerp": 10.0,
    "eegnex": 10.0,
    "eegitnet": 12.0,
    "ctnet": 18.0,
    "transformer": 18.0,
}


def _valid_count(value: object, *, minimum: int = 1) -> bool:
    # A boolean cannot identify a publication or specify a resource quantity.
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _validate_generations(request_generation: int, publication_generation: int) -> None:
    if not _valid_count(request_generation, minimum=0):
        raise ValueError("request_generation must be a non-negative integer.")
    if not _valid_count(publication_generation, minimum=0):
        raise ValueError("publication_generation must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class TrainingResourceRefinement:
    """Typed provenance for one estimator-adjusted draft field."""

    field: str
    requested_value: int
    refined_value: int
    source: str = "resource_adjusted"
    reason_code: str = "available_vram"

    def __post_init__(self) -> None:
        if self.field != "batch_size":
            raise ValueError("Only batch_size resource refinement is supported.")
        for field_name in ("requested_value", "refined_value"):
            value = getattr(self, field_name)
            if not _valid_count(value):
                raise ValueError(f"{field_name} must be a positive integer.")
        if self.refined_value >= self.requested_value:
            raise ValueError("A resource refinement must reduce the requested value.")
        if self.source != "resource_adjusted":
            raise ValueError("Resource refinement source is invalid.")
        if not str(self.reason_code).strip():
            raise ValueError("Resource refinement reason_code cannot be empty.")

    @classmethod
    def batch_size(
        cls,
        *,
        requested: int,
        refined: int,
    ) -> TrainingResourceRefinement:
        """Build the supported batch-size refinement contract."""
        return cls(
            field="batch_size",
            requested_value=requested,
            refined_value=refined,
        )


@dataclass(frozen=True, slots=True)
class TrainingResourcePreviewReceipt:
    """Opaque proof that one exact advisory preview was accepted by the host."""

    token: str
    request_generation: int
    publication_generation: int
    requested_batch_size: int
    suggested_batch_size: int

    def __post_init__(self) -> None:
        if not str(self.token).strip():
            raise ValueError("Training resource preview receipt token cannot be empty.")
        for field_name in (
            "request_generation",
            "publication_generation",
            "requested_batch_size",
            "suggested_batch_size",
        ):
            value = getattr(self, field_name)
            minimum = 0 if field_name.endswith("generation") else 1
            if not _valid_count(value, minimum=minimum):
                raise ValueError(f"{field_name} is invalid.")


@dataclass(frozen=True, slots=True)
class TrainingResourcePreviewRequest:
    """Only user-editable draft settings for a non-authoritative estimate."""

    request_generation: int
    publication_generation: int
    model_name: str | None
    model_params: Mapping[str, Any]
    device: str
    batch_size: int
    optimizer: str

    def __post_init__(self) -> None:
        _validate_generations(self.request_generation, self.publication_generation)
        if not _valid_count(self.batch_size):
            raise ValueError("batch_size must be a positive integer.")
        device = str(self.device).strip().lower()
        if device not in {"auto", "cpu", "cuda", "gpu"} and not device.startswith(
            "cuda:"
        ):
            raise ValueError("device must identify CPU, auto, or a CUDA device.")
        optimizer = str(self.optimizer).strip()
        if not optimizer:
            raise ValueError("optimizer cannot be empty.")
        model_name = None if self.model_name is None else str(self.model_name).strip()
        if self.model_name is not None and not model_name:
            raise ValueError("model_name cannot be empty when provided.")
        object.__setattr__(self, "device", device)
        object.__setattr__(self, "optimizer", optimizer)
        object.__setattr__(self, "model_name", model_name)
        object.__setattr__(
            self,
            "model_params",
            MappingProxyType(deepcopy(dict(self.model_params))),
        )


@dataclass(frozen=True, slots=True)
class TrainingResourcePreviewContext:
    """Application-owned epoch facts used by the resource estimator."""

    input_shape: tuple[int, int]
    sample_count: int
    class_count: int
    sampling_frequency: float
    # The request's publication generation identifies this detached MNE metadata.
    # Its channel locations contain NumPy arrays without scalar equality.
    channel_info: list[dict[str, Any]] | None = field(
        default=None, repr=False, compare=False
    )

    @classmethod
    def from_epochs(
        cls, epoch: EpochStateSnapshot, *, channel_info: list[dict[str, Any]] | None
    ) -> TrainingResourcePreviewContext:
        if (
            epoch.n_channels is None
            or epoch.n_times is None
            or epoch.epoch_count is None
            or epoch.sfreq is None
        ):
            raise PreconditionError(
                "Training resource preview requires prepared EEG epochs."
            )
        event_ids = epoch.event_ids if isinstance(epoch.event_ids, dict) else {}
        return cls(
            input_shape=(int(epoch.n_channels), int(epoch.n_times)),
            sample_count=int(epoch.epoch_count),
            class_count=max(len(event_ids), len(epoch.event_names), 1),
            sampling_frequency=float(epoch.sfreq),
            channel_info=channel_info,
        )

    def __post_init__(self) -> None:
        if (
            not isinstance(self.input_shape, tuple)
            or len(self.input_shape) != 2
            or any(not _valid_count(value) for value in self.input_shape)
        ):
            raise ValueError(
                "input_shape must contain positive channel and sample counts."
            )
        for field_name in ("sample_count", "class_count"):
            value = getattr(self, field_name)
            if not _valid_count(value):
                raise ValueError(f"{field_name} must be a positive integer.")
        if (
            isinstance(self.sampling_frequency, bool)
            or not isinstance(self.sampling_frequency, (int, float))
            or not math.isfinite(float(self.sampling_frequency))
            or self.sampling_frequency <= 0
        ):
            raise ValueError("sampling_frequency must be positive and finite.")
        object.__setattr__(self, "sampling_frequency", float(self.sampling_frequency))


@dataclass(frozen=True, slots=True)
class TrainingResourcePreviewResult:
    """Typed advisory result for one exact draft request generation."""

    request_generation: int
    publication_generation: int
    requested_batch_size: int
    suggested_batch_size: int
    estimated_vram_bytes: int
    available_vram_bytes: int | None
    risk_level: str
    vram_known: bool
    warning: str | None = None
    refinement: TrainingResourceRefinement | None = None
    receipt: TrainingResourcePreviewReceipt | None = None
    model_parameter_estimate_reliable: bool = False
    model_parameter_estimate_source: str = "unavailable"

    def __post_init__(self) -> None:
        _validate_generations(self.request_generation, self.publication_generation)
        for field_name in (
            "requested_batch_size",
            "suggested_batch_size",
            "estimated_vram_bytes",
        ):
            value = getattr(self, field_name)
            minimum = 0 if field_name == "estimated_vram_bytes" else 1
            if not _valid_count(value, minimum=minimum):
                raise ValueError(f"{field_name} is invalid.")
        if self.available_vram_bytes is not None and not _valid_count(
            self.available_vram_bytes, minimum=0
        ):
            raise ValueError("available_vram_bytes is invalid.")
        if self.suggested_batch_size > self.requested_batch_size:
            raise ValueError("A draft resource preview cannot increase batch size.")
        if self.risk_level not in {
            RISK_SAFE,
            RISK_WARNING,
            RISK_BLOCKING,
            RISK_UNKNOWN,
        }:
            raise ValueError("risk_level is invalid.")
        if self.vram_known != (self.available_vram_bytes is not None):
            raise ValueError("vram_known must match available_vram_bytes.")
        if (
            self.suggested_batch_size < self.requested_batch_size
            and self.risk_level == RISK_SAFE
        ):
            raise ValueError("A safe preview cannot reduce batch size.")
        if self.refinement is not None and (
            self.refinement.requested_value != self.requested_batch_size
            or self.refinement.refined_value != self.suggested_batch_size
        ):
            raise ValueError("Resource refinement must match the preview batch values.")
        if self.receipt is not None and (
            self.receipt.request_generation != self.request_generation
            or self.receipt.publication_generation != self.publication_generation
            or self.receipt.requested_batch_size != self.requested_batch_size
            or self.receipt.suggested_batch_size != self.suggested_batch_size
        ):
            raise ValueError("Resource preview receipt must match the result.")
        if not str(self.model_parameter_estimate_source).strip():
            raise ValueError("model_parameter_estimate_source cannot be empty.")


@dataclass(frozen=True, slots=True)
class _ModelParameterMemoryEstimate:
    """Model-memory estimate plus whether it came from a real model instance."""

    bytes: int
    source: str
    reliable: bool
    error_type: str | None = None


def estimate_training_resources(
    datasets: Iterable[Any],
    option: Any,
    *,
    model_holder: Any | None = None,
) -> dict[str, Any]:
    """Estimate CPU and GPU working-set sizes for selected training datasets."""
    owned_work_checkpoint("Reading training preview datasets")
    dataset_list = list(datasets or [])
    dataset_bytes = 0
    peak_input_batch_bytes = 0
    peak_validation_batch_bytes = 0
    peak_batch_samples = 0
    # Folds share epochs but have independent masks. Keep the owner alive
    # during this estimate so distinct temporary epochs cannot reuse an id.
    epoch_sizes: dict[int, tuple[Any, int, int]] = {}
    batch_size = _positive_int(getattr(option, "bs", None))
    repeat_count = _positive_int(getattr(option, "repeat_num", None))
    class_count = 1
    model_args: dict[str, Any] | None = None

    for dataset_index, dataset in enumerate(dataset_list):
        owned_work_checkpoint(
            "Reading training preview dataset "
            f"{dataset_index + 1} of {len(dataset_list)}",
            completed=dataset_index,
            total=len(dataset_list),
        )
        epoch_data = read_optional_resource_input(dataset, "get_epoch_data")
        if epoch_data is None:
            continue
        if model_holder is not None and model_args is None:
            args = read_optional_resource_input(epoch_data, "get_model_args")
            if isinstance(args, dict):
                model_args = dict(args)
        key = id(epoch_data)
        if key not in epoch_sizes:
            data = read_optional_resource_input(epoch_data, "get_data")
            labels = read_optional_resource_input(epoch_data, "get_label_list")
            dataset_bytes += _nbytes(data) + _nbytes(labels)
            class_count = max(class_count, _epoch_class_count(epoch_data, labels))
            epoch_sizes[key] = (
                epoch_data,
                max(_first_dim(data), 1),
                _per_sample_tensor_bytes(data),
            )
        _, n_samples, per_sample_gpu_bytes = epoch_sizes[key]
        train_count = _mask_count(getattr(dataset, "train_mask", None), n_samples)
        val_count = max(
            _mask_count(getattr(dataset, "val_mask", None), n_samples),
            _mask_count(getattr(dataset, "test_mask", None), n_samples),
        )
        train_batch_samples = min(batch_size, max(train_count, 1))
        validation_batch_samples = min(batch_size, max(val_count, 1))
        peak_input_batch_bytes = max(
            peak_input_batch_bytes,
            per_sample_gpu_bytes * train_batch_samples,
        )
        peak_validation_batch_bytes = max(
            peak_validation_batch_bytes,
            per_sample_gpu_bytes * validation_batch_samples,
        )
        peak_batch_samples = max(
            peak_batch_samples,
            train_batch_samples,
            validation_batch_samples,
        )

    gpu = _estimate_gpu_working_set(
        model_holder=model_holder,
        model_args=model_args or {},
        optimizer=getattr(option, "optim", None),
        peak_batch_bytes=max(peak_input_batch_bytes, peak_validation_batch_bytes),
        peak_batch_samples=peak_batch_samples,
        class_count=class_count,
    )
    # Folds execute in sequence, but every completed record remains in RAM.
    fold_count = len(dataset_list)
    record_count = fold_count * repeat_count
    retained_model = gpu["model_parameter_bytes"] * record_count
    retained = {
        "retained_model_bytes": retained_model,
        "retained_gradient_bytes": retained_model * TRAINING_RETAINED_GRADIENT_COPIES,
        "retained_optimizer_state_bytes": gpu["optimizer_state_bytes"] * record_count,
        "retained_checkpoint_bytes": retained_model * TRAINING_BEST_CHECKPOINT_COPIES,
    }
    retained_bytes = sum(retained.values())
    dataset_ram = int(dataset_bytes * TRAINING_RAM_WORKING_SET_MULTIPLIER)
    before_margin = dataset_ram + retained_bytes
    return {
        "dataset_count": fold_count,
        "fold_count": fold_count,
        "repeat_count": repeat_count,
        "training_record_count": record_count,
        "folds_repeats_concurrent": False,
        "peak_execution_scope": "one_fold_one_repeat_one_batch",
        "dataset_bytes": dataset_bytes,
        "dataset_ram_working_set_bytes": dataset_ram,
        **retained,
        "retained_training_record_bytes": retained_bytes,
        "training_best_checkpoint_copies": TRAINING_BEST_CHECKPOINT_COPIES,
        "training_retained_gradient_copies": TRAINING_RETAINED_GRADIENT_COPIES,
        "estimated_ram_before_margin_bytes": before_margin,
        "estimated_ram_working_set_bytes": int(
            before_margin * TRAINING_RAM_SAFETY_MARGIN
        ),
        "training_ram_safety_margin": TRAINING_RAM_SAFETY_MARGIN,
        "ram_formula": (
            "(dataset_working_set + fold_repeat_records * "
            "(model + gradient + optimizer_states + best_checkpoints)) * "
            "safety_margin"
        ),
        "peak_input_batch_bytes": int(peak_input_batch_bytes),
        "peak_validation_batch_bytes": int(peak_validation_batch_bytes),
        "batch_size": int(batch_size),
        **gpu,
    }


def _estimate_gpu_working_set(
    *,
    model_holder: Any | None,
    model_args: dict[str, Any],
    optimizer: Any,
    peak_batch_bytes: int,
    peak_batch_samples: int,
    class_count: int,
) -> dict[str, Any]:
    """Apply the same VRAM formula to draft dimensions and materialized splits."""
    owned_work_checkpoint("Estimating training preview model parameters")
    model_estimate = _estimate_model_parameter_memory(model_holder, model_args)
    owned_work_checkpoint("Training preview model parameters ready")
    optimizer_factor = _optimizer_state_multiplier(optimizer)
    activation_factor = model_activation_factor(model_holder)
    # Evaluation creates a second model before the original optimizer is released.
    components = {
        "model_parameter_bytes": model_estimate.bytes,
        "gradient_bytes": model_estimate.bytes,
        "optimizer_state_bytes": int(model_estimate.bytes * optimizer_factor),
        "evaluation_model_bytes": model_estimate.bytes,
        "peak_batch_bytes": peak_batch_bytes,
        "activation_bytes": int(peak_batch_bytes * activation_factor),
        "logits_bytes": peak_batch_samples
        * class_count
        * TRAINING_INPUT_DTYPE_BYTES
        * 3,
        "runtime_workspace_bytes": TRAINING_RUNTIME_WORKSPACE_BYTES,
    }
    before_margin = sum(components.values())
    return {
        **components,
        "peak_batch_samples": peak_batch_samples,
        "model_parameter_estimate_source": model_estimate.source,
        "model_parameter_estimate_reliable": model_estimate.reliable,
        "model_parameter_estimate_error": model_estimate.error_type,
        "optimizer_state_multiplier": optimizer_factor,
        "activation_factor": activation_factor,
        "class_count": class_count,
        "training_dtype": "float32",
        "training_dtype_bytes": TRAINING_INPUT_DTYPE_BYTES,
        "mixed_precision_applied": False,
        "estimated_gpu_before_margin_bytes": before_margin,
        "estimated_gpu_batch_working_set_bytes": int(
            before_margin * VRAM_SAFETY_MARGIN
        ),
        "vram_safety_margin": VRAM_SAFETY_MARGIN,
        "vram_formula": (
            "(parameters + gradients + optimizer_states + evaluation_model + "
            "peak_batch + activations + logits + runtime_workspace) * "
            "safety_margin"
        ),
    }


def estimate_draft_working_set(
    request: TrainingResourcePreviewRequest,
    context: TrainingResourcePreviewContext,
    model_holder: Any | None,
) -> dict[str, Any]:
    """Size the draft without constructing splits or reading hardware state."""
    owned_work_checkpoint("Preparing training resource estimate")
    channels, samples = context.input_shape
    batch_samples = min(request.batch_size, context.sample_count)
    owned_work_checkpoint("Estimating training resource working set")
    model_args: dict[str, Any] = {
        "channels": channels,
        "samples": samples,
        "n_classes": context.class_count,
        "sfreq": context.sampling_frequency,
    }
    if context.channel_info is not None:
        model_args["chs_info"] = context.channel_info
    return _estimate_gpu_working_set(
        model_holder=model_holder,
        model_args=model_args,
        optimizer=request.optimizer,
        peak_batch_bytes=batch_samples
        * channels
        * samples
        * TRAINING_INPUT_DTYPE_BYTES,
        peak_batch_samples=batch_samples,
        class_count=context.class_count,
    )


def suggest_batch_size(
    batch_size: int, estimate: Mapping[str, Any], warning_budget: int
) -> int:
    """Try smaller powers of two, keeping the model and optimizer cost fixed."""
    peak_samples = max(int(estimate.get("peak_batch_samples") or 1), 1)
    variable_before_margin = sum(
        int(estimate.get(key) or 0)
        for key in ("peak_batch_bytes", "activation_bytes", "logits_bytes")
    )
    before_margin = int(estimate.get("estimated_gpu_before_margin_bytes") or 0)
    fixed_before_margin = max(before_margin - variable_before_margin, 0)
    variable_per_sample = variable_before_margin / peak_samples
    if batch_size <= 1:
        return 1
    candidate = 1 << ((batch_size - 1).bit_length() - 1)
    while candidate > 1:
        owned_work_checkpoint("Refining preview batch size")
        candidate_estimate = math.ceil(
            (fixed_before_margin + variable_per_sample * candidate) * VRAM_SAFETY_MARGIN
        )
        if candidate_estimate < warning_budget:
            break
        candidate //= 2
    return candidate


def read_optional_resource_input(obj: Any, method_name: str) -> Any:
    """Read an optional resource estimate or fingerprint input when available."""
    method = getattr(obj, method_name, None)
    if not callable(method):
        return None
    try:
        return method()
    except Exception:
        return None


def _nbytes(value: Any) -> int:
    try:
        return max(int(getattr(value, "nbytes", 0)), 0)
    except (TypeError, ValueError):
        return 0


def _first_dim(value: Any) -> int:
    shape = getattr(value, "shape", None)
    if not shape:
        return 0
    try:
        return max(int(shape[0]), 0)
    except (TypeError, ValueError, IndexError):
        return 0


def _positive_int(value: Any) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def _per_sample_tensor_bytes(data: Any) -> int:
    shape = getattr(data, "shape", None)
    if shape and len(shape) > 1:
        try:
            elements = math.prod(max(int(dim), 1) for dim in shape[1:])
            return elements * TRAINING_INPUT_DTYPE_BYTES
        except (TypeError, ValueError):
            pass
    n_samples = max(_first_dim(data), 1)
    return int(_nbytes(data) / n_samples)


def _mask_count(mask: Any, fallback: int) -> int:
    if mask is None:
        return fallback
    try:
        return max(int(sum(mask)), 0)
    except TypeError:
        try:
            return max(int(mask.sum()), 0)
        except Exception:
            return fallback


def _class_count(labels: Any) -> int:
    shape = getattr(labels, "shape", None)
    if shape and len(shape) > 1:
        try:
            return max(int(shape[-1]), 1)
        except (TypeError, ValueError, IndexError):
            pass
    try:
        unique = set(islice(iter(labels), CLASS_COUNT_SCAN_LIMIT))
        return max(len(unique), 1)
    except Exception:
        logger.debug("Label class-count scan failed", exc_info=True)
    return 1


def _epoch_class_count(epoch_data: Any, labels: Any) -> int:
    reported = read_optional_resource_input(epoch_data, "get_label_number")
    with suppress(TypeError, ValueError):
        if (count := int(reported)) > 0:
            return count
    label_map = getattr(epoch_data, "label_map", None)
    with suppress(TypeError, ValueError):
        if label_map is not None and len(label_map) > 0:
            return len(label_map)
    return _class_count(labels)


def model_parameter_size(parameters: Iterable[Any]) -> int:
    """Count parameter bytes for both training and saliency preflight."""
    return sum(int(p.numel()) * int(p.element_size()) for p in parameters)


def _estimate_model_parameter_memory(
    model_holder: Any | None,
    args: dict[str, Any],
) -> _ModelParameterMemoryEstimate:
    if model_holder is None:
        return _ModelParameterMemoryEstimate(
            bytes=MODEL_PARAMETER_FALLBACK_BYTES,
            source="unavailable",
            reliable=False,
        )
    try:
        owned_work_checkpoint("Instantiating training preview model")
        model = model_holder.get_model(args)
        owned_work_checkpoint("Reading training preview model parameters")
        total = model_parameter_size(model.parameters())
        with suppress(Exception):
            model.cpu()
        del model
        owned_work_checkpoint("Training preview model estimate ready")
        return _ModelParameterMemoryEstimate(
            bytes=max(total, 0),
            source="instantiated",
            reliable=True,
        )
    except Exception as exc:
        return _ModelParameterMemoryEstimate(
            bytes=MODEL_PARAMETER_FALLBACK_BYTES,
            source="fallback",
            reliable=False,
            error_type=type(exc).__name__,
        )


def _optimizer_state_multiplier(optim: Any) -> float:
    name = str(getattr(optim, "__name__", optim) or "").lower()
    if "adam" in name:
        return 2.0
    if "sgd" in name:
        return 1.0
    return 1.5


def model_activation_factor(model_holder: Any | None) -> float:
    """Look up the activation multiplier by model identity or factory name."""
    target_model = getattr(model_holder, "target_model", None)
    name = " ".join(
        str(value or "")
        for value in (
            getattr(model_holder, "model_id", None),
            getattr(model_holder, "display_name", None),
            getattr(target_model, "__name__", ""),
        )
    ).lower()
    for key, factor in MODEL_ACTIVATION_FACTORS.items():
        if key in name:
            return factor
    return DEFAULT_ACTIVATION_FACTOR
