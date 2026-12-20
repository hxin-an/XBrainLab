"""Resource preflight checks for import, epoch, and training commands."""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import replace
from importlib import import_module
from typing import Any

import numpy as np

from XBrainLab.backend.load_data import import_resource_estimation
from XBrainLab.backend.preprocessor.epoch_validation import (
    epoch_event_selection,
    epoch_sample_offsets,
)
from XBrainLab.backend.utils.cuda_errors import (
    release_cuda_cache as _release_cuda_cache,
)
from XBrainLab.backend.utils.logger import logger

from .errors import ApplicationError, PreconditionError
from .owned_work import owned_work_checkpoint
from .resource_preflight import (
    RISK_BLOCKING,
    RISK_SAFE,
    RISK_UNKNOWN,
    RISK_WARNING,
    ResourceCheckResult,
    ResourceConfirmationChallenge,
    ResourcePreflightResult,
    ResourceRiskLevel,
)
from .results import ErrorType
from .training_resource_estimation import (
    TrainingResourcePreviewContext,
    TrainingResourcePreviewReceipt,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
    TrainingResourceRefinement,
    estimate_draft_working_set,
    estimate_training_resources,
    suggest_batch_size,
)

__all__ = [
    "RAM_BLOCKING_RATIO",
    "RAM_WARNING_RATIO",
    "RISK_BLOCKING",
    "RISK_SAFE",
    "RISK_UNKNOWN",
    "RISK_WARNING",
    "VRAM_BLOCKING_RATIO",
    "VRAM_WARNING_RATIO",
    "ResourceCheckResult",
    "ResourceChecker",
    "ResourceConfirmationRequiredError",
    "ResourcePreflightResult",
    "ResourceRiskLevel",
    "TrainingResourcePreviewContext",
    "TrainingResourcePreviewReceipt",
    "TrainingResourcePreviewRequest",
    "TrainingResourcePreviewResult",
    "TrainingResourceRefinement",
    "available_ram_bytes",
    "check_import_resource_preflight",
    "check_model_load_resource_preflight",
    "check_training_resource_preflight",
    "enforce_model_load_resource_preflight",
    "enforce_resource_preflight",
    "estimate_training_resources",
    "preview_training_resources",
    "release_cuda_cache",
    "training_gpu_index",
]

RAM_WARNING_RATIO = 0.60
RAM_BLOCKING_RATIO = 0.80
VRAM_WARNING_RATIO = 0.75
VRAM_BLOCKING_RATIO = 0.90

EPOCH_DTYPE_BYTES = 8
EPOCH_COPY_BUFFER_FACTOR = 2.0
EPOCH_PRELOAD_BUFFER_FACTOR = 1.0
EPOCH_RAM_SAFETY_MARGIN = 1.25
DATASET_RAM_SUGGESTIONS = (
    "select fewer subjects, sessions, or files",
    "reduce EEG epoch length if applicable",
    "downsample before import if supported",
    "close other applications",
    "use a smaller dataset split",
)
TRAINING_VRAM_SUGGESTIONS = (
    "reduce batch size",
    "reduce input length or EEG epoch window",
    "use mixed precision if supported",
    "close other GPU applications",
    "choose a smaller model",
)
MODEL_LOAD_MEMORY_SUGGESTIONS = (
    "close other memory-intensive applications",
    "stop active training or GPU visualization work",
    "restart the application to release retained runtime memory",
)
EPOCH_RAM_SUGGESTIONS = (
    "select fewer event classes",
    "shorten the EEG epoch window",
    "select fewer channels before EEG epoching",
    "resample to a lower sampling frequency",
    "close other applications",
)


class ResourceConfirmationRequiredError(ApplicationError):
    """Raised before mutation when warning/unknown resource risk needs consent."""

    def __init__(
        self,
        preflight: ResourcePreflightResult,
        *,
        challenge: ResourceConfirmationChallenge | None = None,
    ):
        super().__init__(
            message=preflight.message,
            error_type=ErrorType.CONFIRMATION_REQUIRED,
            recoverable=True,
            diagnostics={
                "resource_preflight": preflight.to_diagnostics(
                    challenge=challenge,
                )
            },
        )


def enforce_resource_preflight(
    preflight: ResourcePreflightResult,
    *,
    confirmed: bool,
) -> None:
    """Enforce blocking and explicit warning/unknown continuation semantics."""
    diagnostics = {"resource_preflight": preflight.to_diagnostics()}
    if preflight.blocking:
        raise PreconditionError(preflight.message, diagnostics=diagnostics)
    if preflight.requires_confirmation and not confirmed:
        raise ResourceConfirmationRequiredError(preflight)


def enforce_model_load_resource_preflight(
    preflight: ResourcePreflightResult,
) -> None:
    """Fail closed when model-load memory risk is not independently confirmed."""
    diagnostics = {"resource_preflight": preflight.to_diagnostics()}
    if preflight.blocking:
        raise PreconditionError(preflight.message, diagnostics=diagnostics)
    if not preflight.requires_confirmation:
        return

    raise PreconditionError(
        (
            f"{preflight.message}\n\n"
            "Local model loading was not started because this activation cannot "
            "safely continue with the current memory risk. Close memory-intensive "
            "applications, verify the selected device, then choose Retry. Retry "
            "performs a new memory check."
        ),
        diagnostics={
            **diagnostics,
            "code": "local_model_load_resource_risk_unconfirmed",
            "operation": "local_model_load",
            "retryable": True,
            "runtime_state": "unloaded",
            "confirmation_available": False,
        },
    )


class ResourceChecker:
    """Centralized RAM/VRAM estimator for memory-sensitive workflows."""

    @staticmethod
    def estimate_epoch_ram(
        preprocessed_data: Iterable[Any],
        *,
        selected_event_names: list[str] | dict[str, int] | None,
        tmin: float,
        tmax: float,
    ) -> dict[str, Any]:
        """Estimate peak RAM for eager epoch copy and preload materialization."""
        tmin_value = float(tmin)
        tmax_value = float(tmax)
        if not math.isfinite(tmin_value) or not math.isfinite(tmax_value):
            raise ValueError("Epoch window values must be finite.")
        if tmax_value < tmin_value:
            raise ValueError("Epoch end time must not be before its start time.")

        source_details: list[dict[str, Any]] = []
        total_selected_events = 0
        total_channel_samples = 0

        for index, source in enumerate(list(preprocessed_data or [])):
            events, event_id = source.get_event_list()
            if not isinstance(event_id, dict):
                raise ValueError("Epoch event identifiers could not be inspected.")
            mask, _ = epoch_event_selection(
                np.asarray(events), event_id, selected_event_names
            )
            selected_count = int(np.count_nonzero(mask))
            channel_count = int(source.get_nchan())
            sfreq = float(source.get_sfreq())
            if channel_count <= 0 or not math.isfinite(sfreq) or sfreq <= 0:
                raise ValueError("Epoch channel or sampling metadata is invalid.")
            start_offset, stop_offset = epoch_sample_offsets(
                tmin_value, tmax_value, sfreq
            )
            window_samples = stop_offset - start_offset + 1
            if window_samples <= 0:
                raise ValueError("Epoch window does not contain any samples.")

            channel_samples = selected_count * channel_count * window_samples
            total_selected_events += selected_count
            total_channel_samples += channel_samples
            filename_getter = getattr(source, "get_filename", None)
            filename = (
                str(filename_getter())
                if callable(filename_getter)
                else f"source-{index}"
            )
            source_details.append(
                {
                    "index": index,
                    "filename": filename,
                    "selected_event_count": selected_count,
                    "channel_count": channel_count,
                    "sfreq": sfreq,
                    "window_samples": window_samples,
                    "channel_samples": channel_samples,
                }
            )

        epoch_payload_bytes = total_channel_samples * EPOCH_DTYPE_BYTES
        copy_buffer_bytes = int(epoch_payload_bytes * EPOCH_COPY_BUFFER_FACTOR)
        preload_buffer_bytes = int(epoch_payload_bytes * EPOCH_PRELOAD_BUFFER_FACTOR)
        estimated_before_safety_bytes = copy_buffer_bytes + preload_buffer_bytes
        estimated_ram_working_set_bytes = math.ceil(
            estimated_before_safety_bytes * EPOCH_RAM_SAFETY_MARGIN
        )
        return {
            "source_count": len(source_details),
            "selected_event_count": total_selected_events,
            "channel_samples": total_channel_samples,
            "dtype_bytes": EPOCH_DTYPE_BYTES,
            "epoch_payload_bytes": epoch_payload_bytes,
            "copy_buffer_factor": EPOCH_COPY_BUFFER_FACTOR,
            "copy_buffer_bytes": copy_buffer_bytes,
            "preload_buffer_factor": EPOCH_PRELOAD_BUFFER_FACTOR,
            "preload_buffer_bytes": preload_buffer_bytes,
            "estimated_before_safety_bytes": estimated_before_safety_bytes,
            "safety_margin": EPOCH_RAM_SAFETY_MARGIN,
            "estimated_ram_working_set_bytes": estimated_ram_working_set_bytes,
            "sources": source_details,
            "formula": (
                "selected_events * channels * window_samples * dtype_bytes * "
                "(copy_buffer_factor + preload_buffer_factor) * safety_margin"
            ),
        }

    @staticmethod
    def check_epoch_materialization_safe(
        preprocessed_data: Iterable[Any],
        *,
        selected_event_names: list[str] | dict[str, int] | None,
        tmin: float,
        tmax: float,
    ) -> ResourceCheckResult:
        """Return whether eager epoch materialization fits available RAM."""
        ram = ResourceChecker.get_system_ram_status()
        try:
            estimate = ResourceChecker.estimate_epoch_ram(
                preprocessed_data,
                selected_event_names=selected_event_names,
                tmin=tmin,
                tmax=tmax,
            )
        except Exception as exc:
            return ResourceCheckResult(
                required_memory_bytes=None,
                available_memory_bytes=ram.get("available_bytes"),
                total_memory_bytes=ram.get("total_bytes"),
                used_memory_bytes=ram.get("used_bytes"),
                risk_level=RISK_UNKNOWN,
                message=("Unable to bound EEG epoch RAM before creating EEG epochs."),
                suggestions=EPOCH_RAM_SUGGESTIONS,
                details={
                    "estimate_status": RISK_UNKNOWN,
                    "reason": "epoch_metadata_unavailable",
                    "exception_type": exc.__class__.__name__,
                },
            )
        return _memory_check_result(
            required_memory_bytes=estimate["estimated_ram_working_set_bytes"],
            memory=ram,
            gpu=False,
            blocking_title="EEG epoch data is too large for available RAM.",
            warning_title="EEG epoch data is close to available RAM.",
            operation_risk=(
                "Creating these EEG epochs may freeze or crash the application."
            ),
            suggestions=EPOCH_RAM_SUGGESTIONS,
            details=estimate,
        )

    @staticmethod
    def get_system_ram_status() -> dict[str, int | None]:
        """Return system RAM status in bytes."""
        available = available_ram_bytes()
        total = None
        used = None
        try:
            psutil = import_module("psutil")
            memory = psutil.virtual_memory()
            total = int(memory.total)
            used = int(memory.used)
        except Exception:
            logger.debug("System RAM detail query failed", exc_info=True)
        if total is not None and used is None and available is not None:
            used = max(total - available, 0)
        return {
            "total_bytes": total,
            "available_bytes": available,
            "used_bytes": used,
        }

    @staticmethod
    def check_dataset_load_safe(paths: Iterable[str]) -> ResourceCheckResult:
        """Return whether selected EEG and label payloads are safe to import."""
        estimate = import_resource_estimation.estimate_dataset_ram(paths)
        ram = ResourceChecker.get_system_ram_status()
        unbounded = estimate.get("unbounded_eeg_files")
        if isinstance(unbounded, list) and unbounded:
            first = unbounded[0] if isinstance(unbounded[0], dict) else {}
            path = str(first.get("path") or "the selected .set file")
            reason = str(first.get("reason") or "").strip()
            message = (
                "EEGLAB .set signal memory could not be bounded safely before "
                f"loading: {path}."
            )
            if reason:
                message = f"{message} {reason}"
            return ResourceCheckResult(
                required_memory_bytes=None,
                available_memory_bytes=ram.get("available_bytes"),
                total_memory_bytes=ram.get("total_bytes"),
                used_memory_bytes=ram.get("used_bytes"),
                risk_level=RISK_BLOCKING,
                message=message,
                suggestions=(
                    "resave the EEGLAB dataset with a readable data header",
                    "use an external .fdt file referenced by the SET header",
                    "choose a smaller or verified source file",
                ),
                details={
                    **estimate,
                    "estimate_status": RISK_UNKNOWN,
                    "risk_level": RISK_BLOCKING,
                },
            )
        return _memory_check_result(
            required_memory_bytes=estimate["estimated_ram_working_set_bytes"],
            memory=ram,
            gpu=False,
            blocking_title="Dataset is too large to load safely.",
            warning_title="Dataset may be large for available RAM.",
            operation_risk=(
                "Loading this dataset may exceed available RAM, freeze, or "
                "crash the application."
            ),
            suggestions=DATASET_RAM_SUGGESTIONS,
            details=estimate,
        )

    @staticmethod
    def get_gpu_vram_status(gpu_idx: int | None = None) -> dict[str, Any]:
        """Return CUDA memory status for a device, or unknown values."""
        try:
            index = 0 if gpu_idx is None else int(gpu_idx)
        except (TypeError, ValueError):
            index = None
        status: dict[str, Any] = {
            "gpu_name": None,
            "available_bytes": None,
            "total_bytes": None,
            "used_bytes": None,
            "allocated_bytes": None,
            "reserved_bytes": None,
            "gpu_index": index,
            "device_count": None,
            "reason": None,
            "query_error_type": None,
        }

        reason = "torch_unavailable"
        try:
            torch = _torch_module()
            reason = "cuda_availability_query_failed"
            cuda = torch.cuda
            if not cuda.is_available():
                return {**status, "reason": "cuda_not_available"}
            if index is None:
                return {**status, "reason": "invalid_gpu_index"}
            reason = "gpu_device_query_failed"
            count = int(cuda.device_count())
            status["device_count"] = count
            if not 0 <= index < count:
                return {**status, "reason": "invalid_gpu_index"}
        except Exception as exc:
            return {**status, "reason": reason, "query_error_type": type(exc).__name__}

        # A failed free-memory query still permits device diagnostics.
        try:
            available, total = map(int, cuda.mem_get_info(index))
            status.update(
                available_bytes=available,
                total_bytes=total,
                used_bytes=max(total - available, 0),
            )
        except Exception as exc:
            status.update(
                reason="gpu_memory_query_failed", query_error_type=type(exc).__name__
            )
        try:
            status["allocated_bytes"] = int(cuda.memory_allocated(index))
            status["reserved_bytes"] = int(cuda.memory_reserved(index))
        except Exception:
            logger.debug(
                "CUDA memory counters unavailable for device %s", index, exc_info=True
            )
        with suppress(Exception):
            status["gpu_name"] = str(cuda.get_device_name(index))
        return status

    @staticmethod
    def check_training_config_safe(
        estimate: dict[str, Any],
        training_option: Any,
    ) -> ResourceCheckResult:
        """Check a current training estimate against freshly queried VRAM."""
        if _uses_cpu(training_option):
            missing = training_option is None
            return ResourceCheckResult(
                required_memory_bytes=None if missing else 0,
                available_memory_bytes=None,
                total_memory_bytes=None,
                used_memory_bytes=None,
                risk_level=RISK_UNKNOWN if missing else RISK_SAFE,
                message=(
                    "Unable to estimate GPU memory before training settings are saved."
                    if missing
                    else "CPU training selected; GPU memory check is not required."
                ),
                details={"uses_cpu": True, "reason": "missing_training_option"}
                if missing
                else {"uses_cpu": True},
            )

        estimate = {
            "estimated_vram_bytes": estimate["estimated_gpu_batch_working_set_bytes"],
            **estimate,
        }
        # Preserve cancellation after the RAM query without repeating estimation.
        owned_work_checkpoint("Training preview model parameters ready")
        gpu_idx = training_gpu_index(training_option)
        vram = ResourceChecker.get_gpu_vram_status(gpu_idx)
        result = _memory_check_result(
            required_memory_bytes=estimate["estimated_vram_bytes"],
            memory=vram,
            gpu=True,
            requested_index=gpu_idx,
            blocking_title="Training configuration may exceed available GPU memory.",
            warning_title="Training configuration is close to available GPU memory.",
            operation_risk=(
                "The current configuration may fail with CUDA out of memory."
            ),
            suggestions=TRAINING_VRAM_SUGGESTIONS,
            details={**estimate, **vram, "uses_cpu": False, "gpu_index": gpu_idx},
        )
        if (
            vram.get("available_bytes") is None
            or estimate["model_parameter_estimate_reliable"]
            or result.blocking
        ):
            return result
        return replace(
            result,
            risk_level=RISK_UNKNOWN,
            message=(
                "Unable to verify GPU memory because the selected model could "
                "not be instantiated for estimation."
            ),
            suggestions=TRAINING_VRAM_SUGGESTIONS,
            details={
                **result.details,
                "reason": "model_parameter_estimate_unavailable",
            },
        )

    @staticmethod
    def format_memory_size(value: int | float | None) -> str:
        """Return a compact human-readable memory string."""
        if value is None:
            return "Unknown"
        return _format_bytes(value)


def check_training_resource_preflight(
    datasets: Iterable[Any],
    training_option: Any,
    model_holder: Any | None = None,
) -> ResourcePreflightResult:
    """Return resource issues before a training run starts."""
    estimate = estimate_training_resources(
        datasets,
        training_option,
        model_holder=model_holder,
    )
    dataset_result = _training_dataset_ram_check(estimate)
    vram_result = ResourceChecker.check_training_config_safe(
        estimate,
        training_option,
    )

    diagnostics = {
        **dataset_result.to_diagnostics(),
        "dataset_ram_risk_level": dataset_result.risk_level,
        "vram_risk_level": vram_result.risk_level,
        "vram": vram_result.to_diagnostics(),
        "estimated_gpu_batch_working_set_bytes": (
            vram_result.required_memory_bytes or 0
        ),
        "available_vram_bytes": vram_result.available_memory_bytes,
        "gpu_index": training_gpu_index(training_option),
        "uses_cpu": _uses_cpu(training_option),
    }
    return ResourcePreflightResult.from_checks(diagnostics, dataset_result, vram_result)


def check_import_resource_preflight(paths: Iterable[str]) -> ResourcePreflightResult:
    """Return resource issues before loading EEG or label payloads into memory."""
    result = ResourceChecker.check_dataset_load_safe(paths)
    diagnostics = {
        **result.to_diagnostics(),
        "path_count": result.details.get("path_count", 0),
        "file_bytes": result.details.get("file_bytes", 0),
        "estimated_ram_working_set_bytes": result.required_memory_bytes,
        "available_ram_bytes": result.available_memory_bytes,
    }
    return ResourcePreflightResult.from_checks(diagnostics, result)


def check_model_load_resource_preflight(
    *,
    required_memory_bytes: int,
    device: str,
) -> ResourcePreflightResult:
    """Check the selected device immediately before model materialization."""
    selected_device = str(device or "cpu").strip().lower()
    gpu = selected_device.startswith("cuda")
    details: dict[str, Any] = {
        "operation": "local_model_load",
        "selected_device": selected_device,
        "memory_kind": "vram" if gpu else "ram",
    }
    gpu_idx = _gpu_index_from_device(selected_device) if gpu else None
    if gpu:
        memory = ResourceChecker.get_gpu_vram_status(gpu_idx)
        details.update(memory)
        details.setdefault("gpu_index", gpu_idx)
    else:
        memory = ResourceChecker.get_system_ram_status()

    resource = "GPU memory" if gpu else "RAM"
    result = _memory_check_result(
        required_memory_bytes=required_memory_bytes,
        memory=memory,
        gpu=gpu,
        requested_index=gpu_idx,
        blocking_title=(
            f"Local model cannot be loaded safely with available {resource}."
        ),
        warning_title=f"Local model loading is close to available {resource}.",
        operation_risk=(
            "Loading may fail with CUDA out of memory or make the "
            "application unresponsive."
            if gpu
            else "Loading may exhaust system memory or make the application "
            "unresponsive."
        ),
        suggestions=MODEL_LOAD_MEMORY_SUGGESTIONS,
        details=details,
    )
    if result.risk_level == RISK_UNKNOWN:
        result = replace(
            result,
            message=(
                f"{result.message} Local model loading remains blocked until "
                f"{resource} can be queried again."
            ),
        )
    return ResourcePreflightResult.from_checks(result.to_diagnostics(), result)


def preview_training_resources(
    request: TrainingResourcePreviewRequest,
    context: TrainingResourcePreviewContext,
    *,
    model_holder: Any | None = None,
) -> TrainingResourcePreviewResult:
    """Estimate one draft without changing saved training configuration.

    This query is advisory. The start-training resource preflight remains the
    authoritative admission check and is intentionally not reused here.
    """
    if not isinstance(request, TrainingResourcePreviewRequest):
        raise TypeError("request must be a TrainingResourcePreviewRequest")
    if not isinstance(context, TrainingResourcePreviewContext):
        raise TypeError("context must be a TrainingResourcePreviewContext")
    owned_work_checkpoint("Validating training resource preview")
    if request.device == "cpu":
        owned_work_checkpoint("CPU training resource preview ready")
        return TrainingResourcePreviewResult(
            request_generation=request.request_generation,
            publication_generation=request.publication_generation,
            requested_batch_size=request.batch_size,
            suggested_batch_size=request.batch_size,
            estimated_vram_bytes=0,
            available_vram_bytes=None,
            risk_level=RISK_SAFE,
            vram_known=False,
            warning=None,
        )

    estimate = estimate_draft_working_set(request, context, model_holder)
    owned_work_checkpoint("Training resource working set ready")
    estimated_vram = int(estimate["estimated_gpu_batch_working_set_bytes"])
    gpu_index = _gpu_index_from_device(request.device)
    owned_work_checkpoint("Reading available GPU memory")
    vram = ResourceChecker.get_gpu_vram_status(gpu_index)
    owned_work_checkpoint("GPU memory status ready")
    available = vram.get("available_bytes")
    available_bytes = None if available is None else max(int(available), 0)
    suggested_batch = request.batch_size
    risk_level = RISK_UNKNOWN
    if available_bytes is not None:
        # Preview deliberately reserves headroom at the threshold. The final
        # preflight checks actual consumption against the unrounded limit.
        warning_budget = int(available_bytes * VRAM_WARNING_RATIO)
        if estimated_vram >= int(available_bytes * VRAM_BLOCKING_RATIO):
            risk_level = RISK_BLOCKING
        elif estimated_vram >= warning_budget:
            risk_level = RISK_WARNING
        else:
            risk_level = RISK_SAFE
        if risk_level != RISK_SAFE:
            suggested_batch = suggest_batch_size(
                request.batch_size, estimate, warning_budget
            )

    warning = None
    refinement = None
    if suggested_batch < request.batch_size:
        warning = (
            f"Available GPU memory suggests batch size {suggested_batch} for this "
            "draft. Start Training will run the final resource check."
        )
        refinement = TrainingResourceRefinement.batch_size(
            requested=request.batch_size,
            refined=suggested_batch,
        )
    return TrainingResourcePreviewResult(
        request_generation=request.request_generation,
        publication_generation=request.publication_generation,
        requested_batch_size=request.batch_size,
        suggested_batch_size=suggested_batch,
        estimated_vram_bytes=estimated_vram,
        available_vram_bytes=available_bytes,
        risk_level=risk_level,
        vram_known=available_bytes is not None,
        warning=warning,
        refinement=refinement,
        model_parameter_estimate_reliable=bool(
            estimate.get("model_parameter_estimate_reliable")
        ),
        model_parameter_estimate_source=str(
            estimate.get("model_parameter_estimate_source") or "unavailable"
        ),
    )


def available_ram_bytes() -> int | None:
    """Return available system RAM when the platform exposes it."""
    try:
        psutil = import_module("psutil")
        return int(psutil.virtual_memory().available)
    except Exception:
        logger.debug("psutil available-RAM query failed", exc_info=True)

    if not hasattr(os, "sysconf"):
        return None
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        available_pages = os.sysconf("SC_AVPHYS_PAGES")
        return int(page_size * available_pages)
    except (AttributeError, OSError, ValueError):
        return None


def release_cuda_cache() -> None:
    """Release cached CUDA memory when CUDA is available."""
    _release_cuda_cache(_torch_module())


def _training_dataset_ram_check(
    estimate: dict[str, Any],
) -> ResourceCheckResult:
    ram = ResourceChecker.get_system_ram_status()
    required_ram = int(estimate["estimated_ram_working_set_bytes"] or 0)
    return _memory_check_result(
        required_memory_bytes=required_ram,
        memory=ram,
        gpu=False,
        blocking_title="Training dataset is too large for available RAM.",
        warning_title="Training dataset is close to available RAM.",
        operation_risk="Training may freeze or crash the application.",
        suggestions=DATASET_RAM_SUGGESTIONS,
        details=estimate,
    )


def _memory_check_result(
    *,
    required_memory_bytes: int | float | None,
    memory: Mapping[str, Any],
    gpu: bool,
    requested_index: int | None = None,
    blocking_title: str,
    warning_title: str,
    operation_risk: str,
    suggestions: tuple[str, ...],
    details: dict[str, Any],
) -> ResourceCheckResult:
    required = None if required_memory_bytes is None else int(required_memory_bytes)
    available = memory.get("available_bytes")
    resource = "GPU memory" if gpu else "RAM"
    warning = VRAM_WARNING_RATIO if gpu else RAM_WARNING_RATIO
    blocking = VRAM_BLOCKING_RATIO if gpu else RAM_BLOCKING_RATIO

    if gpu and available is None:
        # Keep device query failures distinct from estimates with measured ratios.
        risk = RISK_UNKNOWN
        reason = str(memory.get("reason") or "gpu_memory_unavailable")
        message = _gpu_memory_unavailable_message(reason, requested_index)
    else:
        details = {
            **details,
            "warning_ratio": warning,
            "blocking_ratio": blocking,
            "required_to_available_ratio": (
                None
                if required is None or not available
                else float(required / available)
            ),
        }
        if required is None or available is None:
            risk = RISK_UNKNOWN
            message = f"Unable to estimate available {resource}."
        else:
            if required > available * blocking:
                risk, title, label = RISK_BLOCKING, blocking_title, "Too large"
            elif required > available * warning:
                risk, title, label = RISK_WARNING, warning_title, "Warning"
            else:
                risk, title, label = RISK_SAFE, "Resource check: Safe", "Safe"
                operation_risk, suggestions = "", ()
            message = _resource_message(
                title=title,
                required=required,
                available=available,
                resource_name=resource,
                risk_text=label,
                operation_risk=operation_risk,
                suggestions=suggestions,
            )
    return ResourceCheckResult(
        required_memory_bytes=required,
        available_memory_bytes=available,
        total_memory_bytes=memory.get("total_bytes"),
        used_memory_bytes=memory.get("used_bytes"),
        risk_level=risk,
        message=message,
        suggestions=suggestions,
        details=details,
    )


def _available_memory_line(resource: str, available: int) -> str:
    return f"Available {resource}: {_format_bytes(available)}"


def memory_warning_scope(warning: str, diagnostics: Mapping[str, Any]) -> str:
    """Remove only the current reading from a generated RAM or VRAM warning."""
    for name, check in (("RAM", diagnostics), ("GPU memory", diagnostics.get("vram"))):
        if not isinstance(check, Mapping) or check.get("message") != warning:
            continue
        available = check.get("available_memory_bytes")
        if isinstance(available, int):
            line = _available_memory_line(name, available)
            return warning.replace(f"\n{line}\n", "\n", 1)
    return warning


def _resource_message(
    *,
    title: str,
    required: int,
    available: int,
    resource_name: str,
    risk_text: str,
    operation_risk: str,
    suggestions: tuple[str, ...],
) -> str:
    lines = [
        title,
        "",
        f"Estimated memory required: {_format_bytes(required)}",
        _available_memory_line(resource_name, available),
        f"Risk level: {risk_text}",
    ]
    if operation_risk:
        lines.extend(["", operation_risk])
    if suggestions:
        lines.extend(["", "Suggestions:"])
        lines.extend(f"- {item}" for item in suggestions)
    return "\n".join(lines)


def _gpu_memory_unavailable_message(reason: str, gpu_idx: int | None) -> str:
    if reason == "cuda_not_available":
        return "Unable to estimate GPU memory because CUDA is not available."
    if reason == "invalid_gpu_index":
        return f"Unable to estimate GPU memory because GPU index {gpu_idx} is invalid."
    if reason == "torch_unavailable":
        return "Unable to estimate GPU memory because PyTorch is unavailable."
    if reason == "gpu_device_query_failed":
        return (
            "Unable to estimate GPU memory because CUDA devices could not be queried."
        )
    if reason == "cuda_availability_query_failed":
        return "Unable to estimate GPU memory because CUDA status could not be queried."
    return "Unable to estimate GPU memory because free VRAM could not be queried."


def _gpu_index_from_device(device: str) -> int | None:
    """Return an explicit CUDA index, leaving device discovery to the checker."""
    prefix, separator, raw_index = str(device or "").partition(":")
    if prefix != "cuda" or not separator:
        return None
    try:
        return int(raw_index)
    except (TypeError, ValueError):
        return None


def _torch_module() -> Any:
    return import_module("torch")


def _uses_cpu(option: Any) -> bool:
    return bool(getattr(option, "use_cpu", True))


def training_gpu_index(option: Any) -> int | None:
    value = getattr(option, "gpu_idx", None)
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _format_bytes(value: int | float) -> str:
    number = float(value)
    units = ("B", "KB", "MB", "GB", "TB")
    unit = units[0]
    for unit in units:
        if number < 1024 or unit == units[-1]:
            break
        number /= 1024
    if unit == "B":
        return f"{int(number)} {unit}"
    return f"{number:.1f} {unit}"
