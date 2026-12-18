"""Source scanning boundary for the Data Interpretation lifecycle."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from XBrainLab.backend.application.owned_work import owned_work_checkpoint

from . import bids_dataset_index as bids_index_module
from .bids_dataset_index import BidsDatasetIndex
from .bids_resources import (
    bids_events_json_resources_by_carrier,
    is_bids_events_name,
)
from .formats import (
    LABEL_CARRIER_EXTENSIONS,
    SUPPORTED_EEG_EXTENSIONS,
    is_bids_metadata_table,
    is_edf_annotation_sidecar,
    is_text_context_sidecar,
)
from .formats import (
    format_capabilities as _format_capabilities,
)
from .metadata import (
    FileMetadataResolution,
)
from .metadata import (
    bids_metadata_resource_paths as _bids_metadata_resource_paths,
)
from .metadata import (
    bids_summary as _bids_summary,
)
from .metadata import (
    metadata_for_file as _metadata_for_file,
)
from .pairing import label_mapping_key
from .resource_reader import AdmittedResourceReader
from .scan_walk import (
    _candidate_files,
    _has_bids_subject_structure,
    _nearby_label_candidates_for_file,
    _path_entry_exists,
    _provisional_bids_root,
    _ScanBudget,
)

BIDS_REVIEW_METADATA_STAGE = "Materializing BIDS review metadata"


@dataclass(frozen=True)
class ScanResult:
    """Files, label carriers, and metadata discovered from a source path."""

    scan_id: str
    source_path: str
    source_hint: str = "auto"
    source_kind: str = "unknown"
    eeg_files: list[str] = dc_field(default_factory=list)
    label_sources: list[str] = dc_field(default_factory=list)
    label_source_folders: list[str] = dc_field(default_factory=list, kw_only=True)
    label_carriers: list[str] = dc_field(default_factory=list)
    label_carrier_sources: dict[str, str] = dc_field(default_factory=dict)
    metadata: list[FileMetadataResolution] = dc_field(default_factory=list)
    bids: dict[str, Any] = dc_field(default_factory=dict)
    format_capabilities: list[dict[str, Any]] = dc_field(default_factory=list)
    warnings: list[str] = dc_field(default_factory=list)
    blocked_reasons: list[str] = dc_field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScanPreflightScope:
    """Bounded, metadata-free discovery used before full scan materialization."""

    source_path: str
    source_hint: str
    source_kind: str
    scan_root: str
    eeg_files: list[str] = dc_field(default_factory=list)
    label_sources: list[str] = dc_field(default_factory=list)
    label_source_folders: list[str] = dc_field(default_factory=list, kw_only=True)
    label_carriers: list[str] = dc_field(default_factory=list)
    label_carrier_sources: dict[str, str] = dc_field(default_factory=dict)
    metadata_files: list[str] = dc_field(default_factory=list)
    bids_events_json_by_carrier: dict[str, tuple[str, ...]] = dc_field(
        default_factory=dict
    )
    all_files: list[str] = dc_field(default_factory=list)
    bids: dict[str, Any] = dc_field(default_factory=dict)
    skipped_nested_bids_roots: list[str] = dc_field(default_factory=list)
    discovery_warnings: list[str] = dc_field(default_factory=list)
    bids_index: BidsDatasetIndex | None = dc_field(
        default=None,
        repr=False,
        compare=False,
    )

    @property
    def paths(self) -> list[str]:
        """Return every payload or scan-metadata path that may be materialized."""
        return _dedupe_strings(
            [*self.eeg_files, *self.label_carriers, *self.metadata_files],
        )

    def selection_scan_result(self, *, scan_id: str) -> ScanResult:
        """Return a metadata-free scan shape for candidate-scope selection."""
        return ScanResult(
            scan_id=scan_id,
            source_path=self.source_path,
            source_hint=self.source_hint,
            source_kind=self.source_kind,
            eeg_files=list(self.eeg_files),
            label_sources=list(self.label_sources),
            label_source_folders=list(self.label_source_folders),
            label_carriers=list(self.label_carriers),
            label_carrier_sources=dict(self.label_carrier_sources),
            bids=dict(self.bids),
        )


def _scan_progress(stage: str, total: int) -> Callable[[], None]:
    """Open a nonempty scan stage and checkpoint each completed unit."""
    completed = 0
    if total:
        owned_work_checkpoint(stage, completed=0, total=total)

    def advance() -> None:
        nonlocal completed
        if total:
            completed += 1
            owned_work_checkpoint(stage, completed=completed, total=total)

    return advance


def scan_source_path(
    *,
    scan_id: str,
    source_path: str,
    source_hint: str = "auto",
    label_sources: list[str] | None = None,
    preflight_scope: ScanPreflightScope | None = None,
    materialize_metadata: bool = True,
    resource_reader: AdmittedResourceReader | None = None,
) -> ScanResult:
    """Scan a file, folder, BIDS root, device export, or recipe path."""
    scope = preflight_scope or discover_source_preflight_scope(
        source_path=source_path,
        source_hint=source_hint,
        label_sources=label_sources,
    )
    if resource_reader is not None:
        scope = _admitted_scope(scope, resource_reader, materialize_metadata)
    source_kind, bids, metadata = _review_metadata(
        scope, source_hint, materialize_metadata, resource_reader
    )
    all_files = list(map(Path, scope.all_files))
    capabilities = _format_capabilities(
        all_files,
        resource_reader=resource_reader,
        on_file_classified=_scan_progress("Classifying import formats", len(all_files)),
    )
    warnings = _scan_warnings(
        source_kind, scope.eeg_files, scope.label_carriers, bids, capabilities
    )
    warnings.extend(
        _nested_bids_warnings(list(map(Path, scope.skipped_nested_bids_roots)))
    )
    warnings.extend(scope.discovery_warnings)
    blocked = _scan_blocked_reasons(
        scope.eeg_files, capabilities, source_kind=source_kind, bids=bids
    )
    completeness = bids.get("index_completeness")
    if bids.get("is_bids") and isinstance(completeness, dict):
        blocked.extend(
            str(reason)
            for reason in completeness.get("blocked_reasons", [])
            if str(reason).strip()
        )
    return replace(
        scope.selection_scan_result(scan_id=scan_id),
        source_kind=source_kind,
        metadata=metadata,
        bids=bids,
        format_capabilities=capabilities,
        warnings=warnings,
        blocked_reasons=_dedupe_strings(blocked),
    )


def _admitted_scope(
    scope: ScanPreflightScope, reader: AdmittedResourceReader, materialize: bool
) -> ScanPreflightScope:
    return replace(
        scope,
        eeg_files=[
            p
            for p in scope.eeg_files
            if reader.admits(p)
            and not is_edf_annotation_sidecar(Path(p), resource_reader=reader)
        ],
        label_carriers=[p for p in scope.label_carriers if reader.admits(p)],
        metadata_files=[p for p in scope.metadata_files if reader.admits(p)],
        all_files=(
            [p for p in scope.all_files if reader.admits(Path(p))]
            if materialize
            else scope.all_files
        ),
    )


def _review_metadata(
    scope: ScanPreflightScope,
    source_hint: str,
    materialize_metadata: bool,
    resource_reader: AdmittedResourceReader | None,
) -> tuple[str, dict[str, Any], list[FileMetadataResolution]]:
    scan_root = Path(scope.scan_root)
    source_kind = scope.source_kind
    bids_layout = [
        dict(row) for row in scope.bids.get("layout", []) if isinstance(row, dict)
    ]
    admitted_metadata = set(scope.metadata_files)
    metadata_units = 0
    if materialize_metadata and source_kind == "bids":
        channels = {str(row.get("channels_file") or "") for row in bids_layout}
        channels.discard("")
        # Start and end of summary, participants, description, channels and EEG rows.
        metadata_units = 2 * (
            3 + len(channels & admitted_metadata) + len(scope.eeg_files)
        )
    advance_metadata = _scan_progress(BIDS_REVIEW_METADATA_STAGE, metadata_units)

    def _metadata_file_guard(path: Path) -> contextlib.AbstractContextManager[None]:
        return (
            resource_reader.guard(
                [path],
                purpose="BIDS metadata materialization",
            )
            if resource_reader is not None
            else contextlib.nullcontext()
        )

    bids = _bids_summary(
        scan_root,
        source_kind,
        scope.eeg_files,
        scope.label_carriers,
        layout=bids_layout,
        materialize=materialize_metadata,
        admitted_metadata_files=scope.metadata_files,
        on_metadata_checkpoint=advance_metadata if metadata_units else None,
        metadata_file_guard=(
            _metadata_file_guard
            if materialize_metadata and resource_reader is not None
            else None
        ),
    )
    source_kind = _bind_discovery(
        scope, bids, source_hint, materialize_metadata, admitted_metadata
    )
    metadata: list[FileMetadataResolution] = []
    for file_path in scope.eeg_files:
        advance_metadata()
        metadata.append(_metadata_for_file(Path(file_path), scan_root, source_kind))
        advance_metadata()

    return source_kind, bids, metadata


def _bind_discovery(
    scope: ScanPreflightScope,
    bids: dict[str, Any],
    source_hint: str,
    materialize: bool,
    admitted_metadata: set[str],
) -> str:
    source_kind = scope.source_kind
    issue = str(scope.bids.get("root_validation_issue") or "")
    looks_like_bids = bool(scope.bids.get("looks_like_bids"))
    if materialize:
        issue = str(bids.get("root_validation_issue") or issue)
        hint = str(scope.source_hint or source_hint or "auto").strip().lower()
        if issue and hint == "auto" and source_kind == "bids":
            source_kind = "folder"
        looks_like_bids = looks_like_bids and not issue
        bids["is_bids"] = source_kind == "bids" and looks_like_bids
    else:
        bids["is_bids"] = bool(scope.bids.get("is_bids"))
    bids["looks_like_bids"] = looks_like_bids
    bids["root_validation_issue"] = issue
    bids["metadata_discovery"] = dict(
        scope.bids.get("metadata_discovery") or {},
    )
    for key in ("electrodes_files", "coordsystem_files", "json_sidecar_files"):
        bids[key] = [
            str(path)
            for path in list(scope.bids.get(key) or [])
            if str(path) in admitted_metadata
        ]
    for key in (
        "selected_subjects",
        "index_completeness",
        "skipped_nested_bids_roots",
        "nested_bids_candidates",
    ):
        if key in scope.bids:
            value = scope.bids[key]
            bids[key] = dict(value) if isinstance(value, dict) else list(value)
    if "selection_root" in scope.bids:
        bids["selection_root"] = str(scope.bids["selection_root"])
    return source_kind


def discover_source_preflight_scope(
    *,
    source_path: str,
    source_hint: str = "auto",
    label_sources: list[str] | None = None,
    selected_bids_subjects: list[str] | tuple[str, ...] | None = None,
    bids_index: BidsDatasetIndex | None = None,
) -> ScanPreflightScope:
    """Discover an exact bounded scan scope without parsing BIDS TSV rows."""
    if not str(source_path).strip():
        raise ValueError("source_path is required.")

    path = Path(source_path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"Source path does not exist: {source_path}")
    resolved = path.resolve()
    scan_root = resolved.parent if resolved.is_file() else resolved
    scan_budget = _ScanBudget()
    normalized_hint = str(source_hint or "auto").strip().casefold()
    active_bids_index = bids_index
    if active_bids_index is not None and (
        not active_bids_index.matches_root(scan_root)
        or not active_bids_index.is_current()
    ):
        active_bids_index = None
    if active_bids_index is None and normalized_hint == "bids":
        active_bids_index = bids_index_module.build_bids_dataset_index(scan_root)
    if active_bids_index is not None:
        looks_like_bids = active_bids_index.looks_like_bids
        bids_root_issue = active_bids_index.root_validation_issue
    else:
        looks_like_bids, bids_root_issue = _provisional_bids_root(
            scan_root,
            scan_budget,
            scan_root=scan_root,
        )
    source_kind = _source_kind(
        resolved,
        source_hint,
        looks_like_bids=looks_like_bids,
    )
    scope = ScanPreflightScope(
        source_path=str(resolved),
        scan_root=str(scan_root),
        source_hint=source_hint,
        source_kind=source_kind,
        bids={
            "looks_like_bids": looks_like_bids,
            "is_bids": source_kind == "bids" and looks_like_bids,
            "root_validation_issue": bids_root_issue,
        },
        bids_index=active_bids_index,
    )
    return _discover_recordings(
        scope, scan_budget, label_sources, selected_bids_subjects
    )


def _discover_recordings(
    scope: ScanPreflightScope,
    scan_budget: _ScanBudget,
    label_sources: list[str] | None,
    selected_bids_subjects: list[str] | tuple[str, ...] | None,
) -> ScanPreflightScope:
    resolved = Path(scope.source_path)
    scan_root = Path(scope.scan_root)
    active_bids_index = scope.bids_index
    skipped_nested_bids_roots: list[Path] = []
    bids_projection = None
    if scope.source_kind == "bids":
        if active_bids_index is None:
            active_bids_index = bids_index_module.build_bids_dataset_index(
                scan_root, _scan_budget=scan_budget
            )
        bids_projection = active_bids_index.project(selected_bids_subjects)
        # A user may select a download/container folder only when the index can
        # prove it contains one formal BIDS root. All downstream source identity
        # and inheritance semantics then use that resolved dataset root.
        scan_root = resolved = Path(active_bids_index.root)
        files = list(map(Path, bids_projection.all_files))
    else:
        files = _candidate_files(
            resolved,
            skipped_bids_roots=skipped_nested_bids_roots,
            budget=scan_budget,
        )
    if bids_projection is not None and scope.bids["looks_like_bids"]:
        eeg_files = list(bids_projection.eeg_files)
        auto_label_carriers = [Path(item) for item in bids_projection.events_files]
    else:
        eeg_files = sorted(
            str(item)
            for item in files
            if str(item).lower().endswith(SUPPORTED_EEG_EXTENSIONS)
        )
        auto_label_carriers = _auto_label_carriers_for_source(
            resolved, files, scan_budget
        )
    if scope.source_kind != "bids" and not (
        _has_bids_subject_structure(scan_root, files)
        or _path_entry_exists(scan_root / "dataset_description.json")
    ):
        scope = replace(scope, bids={**scope.bids, "root_validation_issue": ""})
    return _discovered_scope(
        replace(
            scope,
            source_path=str(resolved),
            scan_root=str(scan_root),
            eeg_files=eeg_files,
            bids_index=active_bids_index,
            skipped_nested_bids_roots=list(map(str, skipped_nested_bids_roots)),
        ),
        files,
        auto_label_carriers,
        label_sources,
        scan_budget,
        bids_projection=bids_projection,
    )


def discover_explicit_file_preflight_scope(
    *,
    source_path: str,
    selected_eeg_files: list[str],
    label_sources: list[str] | None = None,
) -> ScanPreflightScope:
    """Discover only explicitly selected EEG files and their nearby labels.

    A multi-file picker commonly returns several files from one directory. The
    directory remains useful as the displayed scan location, but it must not
    silently widen the EEG selection into a recursive folder import.
    """
    scan_budget = _ScanBudget()
    selected_paths = _explicit_recordings(selected_eeg_files, scan_budget)
    if not selected_paths:
        return discover_source_preflight_scope(
            source_path=source_path,
            source_hint="file",
            label_sources=label_sources,
        )

    eeg_files = [
        str(path)
        for path in selected_paths
        if str(path).lower().endswith(SUPPORTED_EEG_EXTENSIONS)
    ]
    auto_label_carriers = _dedupe_paths(
        [
            carrier
            for path in selected_paths
            for carrier in _auto_label_carriers_for_source(path, [path], scan_budget)
        ]
    )
    requested_source = Path(source_path).expanduser().resolve(strict=False)
    scan_root = (
        requested_source.parent if requested_source.is_file() else requested_source
    )
    return _discovered_scope(
        ScanPreflightScope(
            source_path=str(requested_source),
            scan_root=str(scan_root),
            source_hint="file",
            source_kind="file",
            eeg_files=eeg_files,
            bids={
                "looks_like_bids": False,
                "is_bids": False,
                "root_validation_issue": "",
            },
        ),
        [*selected_paths, *auto_label_carriers],
        auto_label_carriers,
        label_sources,
        scan_budget,
        explicit=True,
    )


def _explicit_recordings(
    selected_eeg_files: list[str], scan_budget: _ScanBudget
) -> list[Path]:
    selected_paths = _dedupe_paths(
        [
            Path(item).expanduser().resolve(strict=False)
            for item in selected_eeg_files
            if str(item).strip()
        ],
    )
    bounded_selected_paths: list[Path] = []
    for selected_path in selected_paths:
        if not selected_path.is_file():
            raise FileNotFoundError(
                f"Selected EEG file does not exist: {selected_path}",
            )
        if not scan_budget.claim_file(selected_path):
            break
        bounded_selected_paths.append(selected_path)
    return bounded_selected_paths


def _discovered_scope(
    scope: ScanPreflightScope,
    files: list[Path],
    auto_label_carriers: list[Path],
    label_sources: list[str] | None,
    scan_budget: _ScanBudget,
    *,
    explicit: bool = False,
    bids_projection: bids_index_module.BidsDatasetProjection | None = None,
) -> ScanPreflightScope:
    """Bind label sources and metadata to the recordings admitted by each picker."""
    source_label_carriers, label_folders, source_warnings = (
        _label_carriers_from_sources(label_sources or [], scan_budget)
    )
    sources = dict.fromkeys(map(str, auto_label_carriers), "auto")
    source_label_files = []
    for label_source, carriers in source_label_carriers.items():
        for carrier in carriers:
            source_label_files.append(carrier)
            sources.setdefault(str(carrier), str(label_source))
    label_carriers = sorted(sources)

    # Explicit picks do not admit folder-level metadata.
    bids_events_json_by_carrier: dict[str, tuple[str, ...]] = {}
    if not explicit:
        indexed = bids_projection.events_json_by_carrier if bids_projection else {}
        external = bids_events_json_resources_by_carrier(map(str, source_label_files))
        bids_events_json_by_carrier = {
            carrier: indexed.get(carrier, external.get(carrier, ()))
            for carrier in label_carriers
            if is_bids_events_name(Path(carrier).name)
        }
    warnings = scope.bids_index.warnings if scope.bids_index else scan_budget.warnings
    all_files = _dedupe_paths([*files, *source_label_files])
    bids = _discovery_summary(
        scope,
        label_carriers,
        all_files if explicit else files,
        bids_projection,
        scan_budget,
    )
    metadata_files: list[str] = []
    if not explicit:
        metadata_files = list(
            bids_projection.metadata_files if bids_projection else ()
        ) or _bids_metadata_resource_paths(bids)
        for paths in bids_events_json_by_carrier.values():
            metadata_files.extend(paths)
    return replace(
        scope,
        label_sources=[str(path) for path in source_label_carriers],
        label_source_folders=[str(path) for path in label_folders],
        label_carriers=label_carriers,
        label_carrier_sources=sources,
        metadata_files=_dedupe_strings(metadata_files),
        bids_events_json_by_carrier=bids_events_json_by_carrier,
        all_files=[str(item) for item in all_files],
        bids=bids,
        discovery_warnings=[*warnings, *source_warnings],
    )


def _discovery_summary(
    scope: ScanPreflightScope,
    label_carriers: list[str],
    files: list[Path],
    bids_projection: bids_index_module.BidsDatasetProjection | None,
    scan_budget: _ScanBudget,
) -> dict[str, Any]:
    active_bids_index = scope.bids_index
    bids = _bids_summary(
        Path(scope.scan_root),
        scope.source_kind,
        scope.eeg_files,
        label_carriers,
        materialize=False,
        layout=list(bids_projection.layout) if bids_projection else None,
        discovered_files=files,
    )
    bids.update(scope.bids)
    bids["metadata_discovery"] = (
        active_bids_index.metadata_discovery_diagnostics
        if active_bids_index is not None
        else scan_budget.metadata_discovery_diagnostics()
    )
    if bids_projection is not None and active_bids_index is not None:
        bids.update(
            {
                "selected_subjects": list(bids_projection.selected_subjects),
                "selection_root": active_bids_index.selection_root,
                "nested_bids_candidates": list(
                    active_bids_index.nested_bids_candidates
                ),
                "electrodes_files": list(bids_projection.electrodes_files),
                "coordsystem_files": list(bids_projection.coordsystem_files),
                "json_sidecar_files": list(bids_projection.json_sidecar_files),
                "index_completeness": active_bids_index.completeness.to_dict(),
                "skipped_nested_bids_roots": list(
                    active_bids_index.skipped_nested_bids_roots
                ),
            }
        )
    return bids


def _source_kind(
    path: Path,
    source_hint: str,
    *,
    looks_like_bids: bool,
) -> str:
    hint = str(source_hint or "auto").strip().lower()
    if hint in {"file", "folder", "bids", "device_export", "recipe"}:
        return hint
    if path.is_file():
        return "recipe" if path.suffix.lower() == ".json" else "file"
    return "bids" if looks_like_bids else "folder"


def _auto_label_carriers_for_source(
    source_path: Path,
    files: list[Path],
    budget: _ScanBudget,
) -> list[Path]:
    if not source_path.is_file():
        return [item for item in files if _is_label_carrier(item)]
    source_key = label_mapping_key(source_path)
    candidates: list[Path] = []
    for item in _nearby_label_candidates_for_file(source_path, budget):
        if not item.is_file():
            continue
        resolved = item.resolve()
        if not _is_label_carrier(resolved):
            continue
        if _nearby_label_matches_source(source_key, resolved):
            candidates.append(resolved)
    return candidates


def _nearby_label_matches_source(source_key: str, label_path: Path) -> bool:
    label_name = label_path.name.lower()
    if label_name == "events.tsv":
        return True
    return label_mapping_key(label_path) == source_key


def _label_carriers_from_sources(
    label_sources: list[str],
    budget: _ScanBudget,
) -> tuple[dict[Path, list[Path]], list[Path], list[str]]:
    source_carriers: dict[Path, list[Path]] = {}
    folders: list[Path] = []
    warnings: list[str] = []
    for source_text in label_sources:
        if not str(source_text).strip():
            continue
        source = Path(source_text).expanduser()
        if not source.exists():
            warnings.append(f"Label source was not found: {source_text}.")
            continue
        resolved = source.resolve()
        if resolved in source_carriers:
            continue
        candidates = _candidate_files(resolved, budget=budget)
        explicit = resolved.is_file()
        if not explicit:
            folders.append(resolved)
        carriers = [
            item for item in candidates if _is_label_carrier(item, explicit=explicit)
        ]
        if not carriers:
            warnings.append(
                "Label source did not contain a supported label/event file: "
                f"{resolved}."
            )
        source_carriers[resolved] = carriers
    return source_carriers, folders, warnings


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    # Keep case-distinct names even on Windows.
    return list({str(path): path for path in paths}.values())


def _dedupe_strings(paths: list[str]) -> list[str]:
    return list(dict.fromkeys(path for path in paths if path))


def _is_label_carrier(path: Path, *, explicit: bool = False) -> bool:
    # Explicit TXT picks may include reports excluded by automatic discovery.
    if is_bids_metadata_table(path) or (not explicit and is_text_context_sidecar(path)):
        return False
    return str(path).lower().endswith(LABEL_CARRIER_EXTENSIONS)


def _scan_warnings(
    source_kind: str,
    eeg_files: list[str],
    label_carriers: list[str],
    bids: dict[str, Any],
    format_capabilities: list[dict[str, Any]],
) -> list[str]:
    warnings: list[str] = []
    if source_kind == "folder" and bids.get("looks_like_bids"):
        warnings.append(
            "BIDS folder detected during a regular folder import. Return to Import "
            "Data so subjects can be selected before review."
        )
    root_issue = str(bids.get("root_validation_issue") or "").strip()
    if source_kind != "bids" and root_issue:
        warnings.append(root_issue)
    if source_kind == "bids" and bids.get("is_bids") and not bids.get("events_files"):
        warnings.append(
            "BIDS folder has no events.tsv carrier for the selected scan scope.",
        )
    blocked_formats = [
        str(item.get("format"))
        for item in format_capabilities
        if item.get("status") == "blocked"
    ]
    if blocked_formats and eeg_files:
        warnings.append(
            "Some discovered sources are not applied by this wizard yet: "
            + ", ".join(blocked_formats)
            + ".",
        )
    return warnings


def _nested_bids_warnings(skipped_roots: list[Path]) -> list[str]:
    return [
        "Nested BIDS folder was skipped during regular folder import: "
        f"{root}. Return to Import Data and choose that dataset root."
        for root in skipped_roots
    ]


def _scan_blocked_reasons(
    eeg_files: list[str],
    format_capabilities: list[dict[str, Any]],
    *,
    source_kind: str,
    bids: dict[str, Any],
) -> list[str]:
    if source_kind == "bids" and not bids.get("is_bids"):
        root_issue = str(bids.get("root_validation_issue") or "").strip()
        detail = root_issue or "The selected folder is not a valid BIDS dataset root."
        return [f"{detail} Return to Import Data for regular EEG files."]
    if eeg_files:
        return []
    blocked = [
        str(item.get("message"))
        for item in format_capabilities
        if item.get("status") == "blocked" and item.get("message")
    ]
    if blocked:
        return sorted(set(blocked))
    return ["No supported EEG data files were found."]
