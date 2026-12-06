"""Estimate import working memory from EEG headers, sidecars, and label carriers."""

from __future__ import annotations

import math
import os
from collections.abc import Iterable
from contextlib import suppress
from importlib import import_module
from pathlib import Path
from typing import Any

from .brainvision_preflight import brainvision_parser_dependencies
from .data_interpretation_bids_resources import is_bids_events_json_sidecar
from .data_interpretation_formats import (
    is_bids_metadata_table,
)
from .data_interpretation_path_identity import resolved_path_identity
from .eeglab_set_preflight import (
    MAT_COMPRESSED_HEADER_BUDGET_BYTES,
    EeglabSetHeaderInspection,
    inspect_eeglab_set_header,
)
from .owned_work import owned_work_checkpoint
from .resource_label_estimation import (
    SUPPORTED_EXTERNAL_LABEL_EXTENSIONS,
    create_mat_preflight_read_budget,
    estimate_label_carrier_working_set,
)
from .resource_preflight import RAM_SAFETY_MARGIN

RAW_IMPORT_DTYPE_BYTES = 8
IMPORT_HEADER_OVERHEAD_MULTIPLIER = 1.35
IMPORT_FILE_SIZE_FALLBACK_MULTIPLIER = 4.0
EEGLAB_FDT_TO_FLOAT64_MULTIPLIER = 2.0
IMPORT_METADATA_BYTES_PER_FILE = 1_048_576


def estimate_dataset_ram(paths: Iterable[str]) -> dict[str, Any]:
    """Estimate EEG and label-carrier RAM without loading their payloads."""
    path_list = _deduplicated_resource_paths(paths)
    path_keys = {resolved_path_identity(Path(path)) for path in path_list}
    eeglab_headers: dict[str, EeglabSetHeaderInspection] = {}
    dependency_details: dict[str, tuple[str, str]] = {}
    brainvision_headers: dict[str, dict[str, Any]] = {}
    for path in tuple(path_list):
        if _normalized_suffix(Path(path)) != ".vhdr":
            continue
        header = _estimate_eeg_file_from_header(path)
        if header is None:
            # An unreadable header must not suppress fallback payload accounting.
            continue
        brainvision_headers[resolved_path_identity(Path(path))] = header
        for dependency in brainvision_parser_dependencies(path):
            dependency_key = resolved_path_identity(Path(dependency))
            dependency_details[dependency_key] = (
                path,
                "brainvision_parser_dependency",
            )
            if dependency_key not in path_keys:
                path_list.append(dependency)
                path_keys.add(dependency_key)
    eeglab_paths = [
        path for path in path_list if _normalized_suffix(Path(path)) == ".set"
    ]
    eeglab_path_count = len(eeglab_paths)
    for index, path in enumerate(eeglab_paths):
        resource_path = Path(path)
        owned_work_checkpoint(
            f"Inspecting EEGLAB import dependency {index + 1} of {eeglab_path_count}",
            completed=index,
            total=eeglab_path_count,
        )
        inspection = inspect_eeglab_set_header(resource_path)
        eeglab_headers[resolved_path_identity(resource_path)] = inspection
        dependency = str(inspection.external_data_file or "").strip()
        if not dependency:
            continue
        dependency_key = resolved_path_identity(Path(dependency))
        dependency_details[dependency_key] = (
            str(resource_path),
            "eeglab_external_data_dependency",
        )
        if dependency_key not in path_keys:
            path_list.append(dependency)
            path_keys.add(dependency_key)
    total_file_bytes = sum(_path_size(path) for path in path_list)
    raw_bytes = 0
    metadata_bytes = 0
    label_carrier_file_bytes = 0
    label_carrier_persistent_bytes = 0
    label_parser_transient_peak_bytes = 0
    scan_metadata_file_bytes = 0
    scan_metadata_persistent_bytes = 0
    scan_metadata_parser_transient_peak_bytes = 0
    preprocessing_buffer_bytes = 0
    epoch_cache_bytes = 0
    eeg_path_count = 0
    label_carrier_count = 0
    scan_metadata_count = 0
    unbounded_eeg_files: list[dict[str, str]] = []
    file_details: list[dict[str, Any]] = []
    mat_read_budget = create_mat_preflight_read_budget()

    resource_count = len(path_list)
    for index, path in enumerate(path_list):
        owned_work_checkpoint(
            f"Inspecting import resource {index + 1} of {resource_count}",
            completed=index,
            total=resource_count,
        )
        resource_path = Path(path)
        resource_key = resolved_path_identity(resource_path)
        suffix = _normalized_suffix(resource_path)
        dependency_detail = dependency_details.get(resource_key)
        if dependency_detail is not None:
            dependency_owner, dependency_source = dependency_detail
            file_bytes = _path_size(path)
            file_details.append(
                {
                    "path": path,
                    "resource_kind": "eeg_data_sidecar",
                    "format": suffix,
                    "file_bytes": file_bytes,
                    "estimated_working_set_bytes": 0,
                    "estimate_source": dependency_source,
                    "referenced_by": dependency_owner,
                }
            )
            continue
        is_scan_metadata = _is_scan_metadata_path(resource_path)
        if is_scan_metadata or suffix in SUPPORTED_EXTERNAL_LABEL_EXTENSIONS:
            file_bytes = _path_size(path)
            working_set_bytes, carrier_details = estimate_label_carrier_working_set(
                path,
                suffix=suffix,
                file_bytes=file_bytes,
                mat_read_budget=mat_read_budget,
            )
            resource_kind = "scan_metadata" if is_scan_metadata else "label_carrier"
            if is_scan_metadata:
                scan_metadata_count += 1
                scan_metadata_file_bytes += file_bytes
                scan_metadata_persistent_bytes += int(
                    carrier_details.get("persistent_bytes", working_set_bytes)
                )
                scan_metadata_parser_transient_peak_bytes = max(
                    scan_metadata_parser_transient_peak_bytes,
                    int(carrier_details.get("parser_transient_bytes", 0)),
                )
            else:
                label_carrier_count += 1
                label_carrier_file_bytes += file_bytes
                label_carrier_persistent_bytes += int(
                    carrier_details.get("persistent_bytes", working_set_bytes)
                )
                label_parser_transient_peak_bytes = max(
                    label_parser_transient_peak_bytes,
                    int(carrier_details.get("parser_transient_bytes", 0)),
                )
            file_details.append(
                {
                    "path": path,
                    "resource_kind": resource_kind,
                    "format": suffix,
                    "file_bytes": file_bytes,
                    "estimated_working_set_bytes": working_set_bytes,
                    **carrier_details,
                }
            )
            continue

        eeg_path_count += 1
        header = brainvision_headers.get(resource_key) or (
            _estimate_eeg_file_from_header(
                path,
                eeglab_inspection=eeglab_headers.get(resource_key),
            )
        )
        if header is None:
            fallback_bytes = int(
                _path_size(path) * IMPORT_FILE_SIZE_FALLBACK_MULTIPLIER
            )
            raw_bytes += fallback_bytes
            metadata_bytes += IMPORT_METADATA_BYTES_PER_FILE
            file_details.append(
                {
                    "path": path,
                    "resource_kind": "eeg",
                    "estimate_source": "file_size_fallback",
                    "file_bytes": _path_size(path),
                    "estimated_raw_bytes": fallback_bytes,
                }
            )
            continue

        header = {**header, "resource_kind": "eeg"}
        if not bool(header.get("size_bound_known", True)):
            unbounded_eeg_files.append(
                {
                    "path": str(path),
                    "reason_code": str(header.get("reason_code") or "unknown"),
                    "reason": str(header.get("estimate_reason") or ""),
                }
            )
        else:
            raw_bytes += int(header["raw_bytes"])
        annotations_bytes = int(header.get("annotations_bytes") or 0)
        metadata_bytes += IMPORT_METADATA_BYTES_PER_FILE + annotations_bytes
        file_details.append(header)

    owned_work_checkpoint(
        "Import resource estimate ready",
        completed=resource_count,
        total=resource_count or None,
    )
    label_carrier_working_set_bytes = (
        label_carrier_persistent_bytes + label_parser_transient_peak_bytes
    )
    scan_metadata_working_set_bytes = (
        scan_metadata_persistent_bytes + scan_metadata_parser_transient_peak_bytes
    )
    external_parser_transient_peak_bytes = max(
        label_parser_transient_peak_bytes,
        scan_metadata_parser_transient_peak_bytes,
    )
    preprocessing_buffer_bytes = int(
        raw_bytes * (IMPORT_HEADER_OVERHEAD_MULTIPLIER - 1.0)
    )
    partial_required = int(
        (
            raw_bytes
            + metadata_bytes
            + label_carrier_persistent_bytes
            + scan_metadata_persistent_bytes
            + external_parser_transient_peak_bytes
            + preprocessing_buffer_bytes
            + epoch_cache_bytes
        )
        * RAM_SAFETY_MARGIN
    )
    required: int | None = None if unbounded_eeg_files else partial_required
    return {
        "path_count": len(path_list),
        "eeg_path_count": eeg_path_count,
        "label_carrier_count": label_carrier_count,
        "scan_metadata_count": scan_metadata_count,
        "file_bytes": int(total_file_bytes),
        "raw_eeg_bytes": int(raw_bytes),
        "metadata_bytes": int(metadata_bytes),
        "label_carrier_file_bytes": int(label_carrier_file_bytes),
        "label_carrier_working_set_bytes": int(label_carrier_working_set_bytes),
        "label_carrier_persistent_bytes": int(label_carrier_persistent_bytes),
        "label_parser_transient_peak_bytes": int(label_parser_transient_peak_bytes),
        "scan_metadata_file_bytes": int(scan_metadata_file_bytes),
        "scan_metadata_working_set_bytes": int(
            scan_metadata_working_set_bytes,
        ),
        "scan_metadata_persistent_bytes": int(scan_metadata_persistent_bytes),
        "scan_metadata_parser_transient_peak_bytes": int(
            scan_metadata_parser_transient_peak_bytes
        ),
        "external_parser_transient_peak_bytes": int(
            external_parser_transient_peak_bytes
        ),
        "mat_preflight_read_budget_bytes": mat_read_budget.limit_bytes,
        "mat_preflight_bytes_read": mat_read_budget.bytes_read,
        "mat_preflight_budget_exhausted": mat_read_budget.exhausted,
        "labels_metadata_bytes": int(
            metadata_bytes
            + label_carrier_persistent_bytes
            + scan_metadata_persistent_bytes
            + external_parser_transient_peak_bytes
        ),
        "preprocessing_intermediate_bytes": int(preprocessing_buffer_bytes),
        "epoch_cache_bytes": int(epoch_cache_bytes),
        "estimated_ram_working_set_bytes": required,
        "partial_estimated_ram_working_set_bytes": partial_required,
        "size_bound_known": not unbounded_eeg_files,
        "unbounded_eeg_files": unbounded_eeg_files,
        "estimate_source": "header_or_file_size",
        "files": file_details,
        "safety_margin": RAM_SAFETY_MARGIN,
        "raw_import_dtype": "float64",
        "raw_import_dtype_bytes": RAW_IMPORT_DTYPE_BYTES,
        "file_size_fallback_multiplier": (IMPORT_FILE_SIZE_FALLBACK_MULTIPLIER),
        "ram_formula": (
            "(raw_eeg + metadata + persistent_label_payloads + "
            "persistent_scan_metadata + max_sequential_parser_transient + "
            "preprocessing_intermediate + epoch_cache) * safety_margin"
        ),
    }


def _estimate_eeg_file_from_header(
    path: str,
    *,
    eeglab_inspection: EeglabSetHeaderInspection | None = None,
) -> dict[str, Any] | None:
    file_path = Path(path)
    if not file_path.is_file():
        return None
    suffix = _normalized_suffix(file_path)
    if suffix == ".set":
        return _estimate_eeglab_set_without_materializing_data(
            file_path,
            inspection=eeglab_inspection,
        )
    reader_name = {
        ".bdf": "read_raw_bdf",
        ".cnt": "read_raw_cnt",
        ".edf": "read_raw_edf",
        ".fif": "read_raw_fif",
        ".fif.gz": "read_raw_fif",
        ".gdf": "read_raw_gdf",
        ".vhdr": "read_raw_brainvision",
    }.get(suffix)
    if reader_name is None:
        return None
    raw: Any | None = None
    try:
        mne = import_module("mne")
        reader = getattr(mne.io, reader_name)
        raw = reader(str(file_path), preload=False, verbose="ERROR")
        n_channels = len(getattr(raw, "ch_names", []) or [])
        n_times = int(getattr(raw, "n_times", 0) or 0)
        info_getter = getattr(getattr(raw, "info", {}), "get", lambda *_: 0)
        sfreq = float(info_getter("sfreq", 0))
        raw_bytes = int(n_channels * n_times * RAW_IMPORT_DTYPE_BYTES)
        annotations = getattr(raw, "annotations", None)
        annotations_bytes = (
            int(len(annotations) * 256) if annotations is not None else 0
        )
        return {
            "path": str(file_path),
            "estimate_source": "mne_header",
            "file_bytes": _path_size(str(file_path)),
            "channels": n_channels,
            "time_samples": n_times,
            "sampling_rate_hz": sfreq,
            "first_sample": getattr(raw, "first_samp", None),
            "dtype_size_bytes": RAW_IMPORT_DTYPE_BYTES,
            "estimated_raw_bytes": raw_bytes,
            "raw_bytes": raw_bytes,
            "annotations_bytes": annotations_bytes,
        }
    except Exception:
        return None
    finally:
        if raw is not None:
            with suppress(Exception):
                close = getattr(raw, "close", None)
                if callable(close):
                    close()


def _estimate_eeglab_set_without_materializing_data(
    file_path: Path,
    *,
    inspection: EeglabSetHeaderInspection | None = None,
) -> dict[str, Any]:
    """Estimate EEGLAB RAM from bounded MAT metadata, never signal payloads."""
    inspection = inspection or inspect_eeglab_set_header(file_path)
    set_file_bytes = _path_size(str(file_path))
    shape = inspection.source_shape
    sample_count = int(math.prod(shape)) if shape else 0
    if inspection.storage_mode == "external" and inspection.external_data_file_bytes:
        raw_bytes = int(
            inspection.external_data_file_bytes * EEGLAB_FDT_TO_FLOAT64_MULTIPLIER
        )
        estimate_source = "eeglab_mat_header_external_fdt"
    elif inspection.storage_mode == "embedded" and sample_count:
        raw_bytes = int(sample_count * RAW_IMPORT_DTYPE_BYTES)
        estimate_source = "eeglab_mat_header_embedded"
    else:
        raw_bytes = 0
        estimate_source = "eeglab_header_unknown"
    return {
        "path": str(file_path),
        "estimate_source": estimate_source,
        "estimate_reason": inspection.reason,
        "reason_code": inspection.reason_code,
        "size_bound_known": inspection.bound_known,
        "storage_mode": inspection.storage_mode,
        "materializes_signal_data": False,
        "file_bytes": set_file_bytes,
        "associated_data_file": inspection.external_data_file,
        "associated_data_file_bytes": inspection.external_data_file_bytes or 0,
        "data_reference": inspection.data_reference,
        "channels": inspection.channels,
        "time_samples": inspection.time_samples,
        "trials": inspection.trials,
        "sampling_rate_hz": inspection.sampling_rate_hz,
        # RawEEGLAB constructs BaseRaw without a first_samps override.
        "first_sample": 0,
        "source_shape": list(shape) if shape is not None else None,
        "source_dtype": inspection.source_dtype,
        "dtype_size_bytes": RAW_IMPORT_DTYPE_BYTES,
        "estimated_raw_bytes": raw_bytes,
        "raw_bytes": raw_bytes,
        "annotations_bytes": 0,
        "mat_format": inspection.mat_format,
        "compressed_header": inspection.compressed_header,
        "header_bytes_read": inspection.header_bytes_read,
        "decoded_header_bytes": inspection.decoded_header_bytes,
        "compressed_header_budget_bytes": (
            MAT_COMPRESSED_HEADER_BUDGET_BYTES if inspection.compressed_header else 0
        ),
    }


def _normalized_suffix(path: Path) -> str:
    suffixes = [suffix.lower() for suffix in path.suffixes]
    if len(suffixes) >= 2 and suffixes[-2:] == [".fif", ".gz"]:
        return ".fif.gz"
    return path.suffix.lower()


def _is_scan_metadata_path(path: Path) -> bool:
    return (
        is_bids_metadata_table(path)
        or path.name == "dataset_description.json"
        or is_bids_events_json_sidecar(path)
    )


def _path_size(path: str) -> int:
    try:
        if os.path.isfile(path):
            return max(int(os.path.getsize(path)), 0)
        if os.path.isdir(path):
            total = 0
            for root, _dirs, files in os.walk(path):
                for name in files:
                    total += _path_size(os.path.join(root, name))
            return total
    except OSError:
        return 0
    return 0


def _deduplicated_resource_paths(paths: Iterable[str]) -> list[str]:
    """Return stable unique resource paths without opening their contents."""
    result: list[str] = []
    seen: set[str] = set()
    for raw_path in paths:
        text = str(raw_path).strip()
        if not text:
            continue
        path = Path(text).expanduser()
        normalized = resolved_path_identity(path)
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append(str(path))
    return result
