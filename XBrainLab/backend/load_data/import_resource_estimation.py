"""Estimate import working memory from EEG headers, sidecars, and label carriers."""

from __future__ import annotations

import math
import os
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from XBrainLab.backend.application.owned_work import owned_work_checkpoint
from XBrainLab.backend.application.resource_preflight import RAM_SAFETY_MARGIN

from .bids_resources import is_bids_events_json_sidecar
from .brainvision_preflight import brainvision_parser_dependencies
from .eeglab_set_preflight import (
    MAT_COMPRESSED_HEADER_BUDGET_BYTES,
    EeglabSetHeaderInspection,
    inspect_eeglab_set_header,
)
from .formats import (
    is_bids_metadata_table,
)
from .path_identity import resolved_path_value
from .resource_label_estimation import (
    SUPPORTED_EXTERNAL_LABEL_EXTENSIONS,
    MatPreflightReadBudget,
    create_mat_preflight_read_budget,
    estimate_label_carrier_working_set,
)

RAW_IMPORT_DTYPE_BYTES = 8
IMPORT_HEADER_OVERHEAD_MULTIPLIER = 1.35
IMPORT_FILE_SIZE_FALLBACK_MULTIPLIER = 4.0
EEGLAB_FDT_TO_FLOAT64_MULTIPLIER = 2.0
IMPORT_METADATA_BYTES_PER_FILE = 1_048_576


@dataclass
class _CarrierMemory:
    """Payloads persist across files, but only one parser runs at a time."""

    count: int = 0
    file_bytes: int = 0
    persistent: int = 0
    parser_peak: int = 0

    def include(self, size: int, working_set: int, details: dict[str, Any]) -> None:
        self.count += 1
        self.file_bytes += size
        self.persistent += int(details.get("persistent_bytes", working_set))
        self.parser_peak = max(
            self.parser_peak, int(details.get("parser_transient_bytes", 0))
        )

    def report(self, prefix: str, parser: str) -> dict[str, int]:
        return {
            f"{prefix}_file_bytes": self.file_bytes,
            f"{prefix}_working_set_bytes": self.persistent + self.parser_peak,
            f"{prefix}_persistent_bytes": self.persistent,
            f"{parser}_transient_peak_bytes": self.parser_peak,
        }


def estimate_dataset_ram(paths: Iterable[str]) -> dict[str, Any]:
    """Estimate EEG and label-carrier RAM without loading their payloads."""
    sources = _inspect_sources(paths)
    budget = create_mat_preflight_read_budget()
    details = []
    resource_count = len(sources.paths)
    for index, path in enumerate(sources.paths.values()):
        owned_work_checkpoint(
            f"Inspecting import resource {index + 1} of {resource_count}",
            completed=index,
            total=resource_count,
        )
        details.append(_estimate_resource(path, sources, budget))
    owned_work_checkpoint(
        "Import resource estimate ready",
        completed=resource_count,
        total=resource_count or None,
    )
    return _memory_summary(details, budget)


@dataclass(frozen=True, slots=True)
class _ImportSources:
    paths: dict[str, str]
    dependencies: dict[str, tuple[str, str]]
    eeglab: dict[str, EeglabSetHeaderInspection]
    brainvision: dict[str, dict[str, Any]]


def _inspect_sources(paths: Iterable[str]) -> _ImportSources:
    # Keep the first source spelling for the report, even for symlinks.
    sources: dict[str, str] = {}
    for raw_path in paths:
        text = str(raw_path).strip()
        if text:
            source = Path(text).expanduser()
            sources.setdefault(resolved_path_value(source), str(source))
    eeglab_headers: dict[str, EeglabSetHeaderInspection] = {}
    dependency_details: dict[str, tuple[str, str]] = {}
    brainvision_headers: dict[str, dict[str, Any]] = {}
    for path in tuple(sources.values()):
        if _normalized_suffix(Path(path)) != ".vhdr":
            continue
        header = _estimate_eeg_file_from_header(path)
        if header is None:
            # An unreadable header must not suppress fallback payload accounting.
            continue
        # A link can change between discovery and I/O. Resolve again when
        # caching and consuming a header, never bind it to the discovery key.
        brainvision_headers[resolved_path_value(Path(path))] = header
        for dependency in brainvision_parser_dependencies(path):
            dependency_key = resolved_path_value(Path(dependency))
            dependency_details[dependency_key] = (
                path,
                "brainvision_parser_dependency",
            )
            sources.setdefault(dependency_key, dependency)
    eeglab_paths = [
        path for path in sources.values() if _normalized_suffix(Path(path)) == ".set"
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
        eeglab_headers[resolved_path_value(resource_path)] = inspection
        dependency = str(inspection.external_data_file or "").strip()
        if not dependency:
            continue
        dependency_key = resolved_path_value(Path(dependency))
        dependency_details[dependency_key] = (
            str(resource_path),
            "eeglab_external_data_dependency",
        )
        sources.setdefault(dependency_key, dependency)

    return _ImportSources(
        sources, dependency_details, eeglab_headers, brainvision_headers
    )


def _estimate_resource(
    path: str,
    sources: _ImportSources,
    budget: MatPreflightReadBudget,
) -> dict[str, Any]:
    resource_path = Path(path)
    key = resolved_path_value(resource_path)
    suffix = _normalized_suffix(resource_path)
    dependency = sources.dependencies.get(key)
    if dependency is not None:
        owner, source = dependency
        return {
            "path": path,
            "resource_kind": "eeg_data_sidecar",
            "format": suffix,
            "file_bytes": _path_size(path),
            "estimated_working_set_bytes": 0,
            "estimate_source": source,
            "referenced_by": owner,
        }
    is_metadata = _is_scan_metadata_path(resource_path)
    if is_metadata or suffix in SUPPORTED_EXTERNAL_LABEL_EXTENSIONS:
        size = _path_size(path)
        working_set, details = estimate_label_carrier_working_set(
            path, suffix=suffix, file_bytes=size, mat_read_budget=budget
        )
        return {
            "path": path,
            "resource_kind": "scan_metadata" if is_metadata else "label_carrier",
            "format": suffix,
            "file_bytes": size,
            "estimated_working_set_bytes": working_set,
            **details,
        }
    header = sources.brainvision.get(key) or _estimate_eeg_file_from_header(
        path, eeglab_inspection=sources.eeglab.get(key)
    )
    if header is not None:
        return {**header, "resource_kind": "eeg"}
    size = _path_size(path)
    return {
        "path": path,
        "resource_kind": "eeg",
        "estimate_source": "file_size_fallback",
        "file_bytes": size,
        "estimated_raw_bytes": int(size * IMPORT_FILE_SIZE_FALLBACK_MULTIPLIER),
    }


def _memory_summary(
    file_details: list[dict[str, Any]], mat_read_budget: MatPreflightReadBudget
) -> dict[str, Any]:
    labels, metadata = _CarrierMemory(), _CarrierMemory()
    carriers = {"label_carrier": labels, "scan_metadata": metadata}
    eeg = []
    for item in file_details:
        kind = item["resource_kind"]
        if kind in carriers:
            carriers[kind].include(
                item["file_bytes"], item["estimated_working_set_bytes"], item
            )
        elif kind == "eeg":
            eeg.append(item)
    raw_bytes, metadata_bytes, unbounded_eeg_files = _eeg_memory(eeg)
    parser_peak = max(labels.parser_peak, metadata.parser_peak)
    labels_metadata_bytes = (
        metadata_bytes + labels.persistent + metadata.persistent + parser_peak
    )
    preprocessing_buffer_bytes = int(
        raw_bytes * (IMPORT_HEADER_OVERHEAD_MULTIPLIER - 1.0)
    )
    partial_required = int(
        (raw_bytes + labels_metadata_bytes + preprocessing_buffer_bytes)
        * RAM_SAFETY_MARGIN
    )
    required: int | None = None if unbounded_eeg_files else partial_required
    return {
        "path_count": len(file_details),
        "eeg_path_count": len(eeg),
        "label_carrier_count": labels.count,
        "scan_metadata_count": metadata.count,
        "file_bytes": sum(item["file_bytes"] for item in file_details),
        "raw_eeg_bytes": raw_bytes,
        "metadata_bytes": metadata_bytes,
        **labels.report("label_carrier", "label_parser"),
        **metadata.report("scan_metadata", "scan_metadata_parser"),
        "external_parser_transient_peak_bytes": parser_peak,
        "mat_preflight_read_budget_bytes": mat_read_budget.limit_bytes,
        "mat_preflight_bytes_read": mat_read_budget.bytes_read,
        "mat_preflight_budget_exhausted": mat_read_budget.exhausted,
        "labels_metadata_bytes": labels_metadata_bytes,
        "preprocessing_intermediate_bytes": preprocessing_buffer_bytes,
        "epoch_cache_bytes": 0,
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


def _eeg_memory(eeg: list[dict[str, Any]]) -> tuple[int, int, list[dict[str, str]]]:
    """Keep unbounded sources visible, without treating a partial bound as safe."""
    unbounded_eeg_files = [
        {
            "path": str(item["path"]),
            "reason_code": str(item.get("reason_code") or "unknown"),
            "reason": str(item.get("estimate_reason") or ""),
        }
        for item in eeg
        if not item.get("size_bound_known", True)
    ]
    raw_bytes = sum(
        int(item["raw_bytes"] if "raw_bytes" in item else item["estimated_raw_bytes"])
        for item in eeg
        if item.get("size_bound_known", True)
    )
    metadata_bytes = len(eeg) * IMPORT_METADATA_BYTES_PER_FILE + sum(
        int(item.get("annotations_bytes") or 0) for item in eeg
    )
    return raw_bytes, metadata_bytes, unbounded_eeg_files
