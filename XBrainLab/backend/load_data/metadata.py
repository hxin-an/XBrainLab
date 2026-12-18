"""Metadata resolution helpers for Data Interpretation sources."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from .bids_resources import is_bids_events_name
from .parsed_cache import (
    open_delimited_rows,
    parsed_json_value,
)
from .path_identity import (
    normalized_path_identity,
    resolved_path_value,
)
from .scan_walk import BIDS_METADATA_READ_BUDGET_BYTES

# Recording fields in review and recipe order, paired with their BIDS entities.
RECORDING_ENTITIES = {"subject": "sub", "session": "ses", "task": "task", "run": "run"}

SAFE = "safe"
NEEDS_CONFIRMATION = "needs_confirmation"


@dataclass
class BidsMetadataReadBudget:
    """Bound aggregate dataset-description reads after resource admission."""

    limit_bytes: int = BIDS_METADATA_READ_BUDGET_BYTES
    bytes_read: int = 0
    exhausted: bool = False

    @property
    def remaining_bytes(self) -> int:
        return max(self.limit_bytes - self.bytes_read, 0)

    def to_diagnostics(self) -> dict[str, Any]:
        return {
            "budget_bytes": self.limit_bytes,
            "bytes_read": self.bytes_read,
            "budget_exhausted": self.exhausted,
        }


@dataclass(frozen=True)
class MetadataFieldResolution:
    """Resolved value and provenance for one metadata field."""

    field: str
    value: str | None
    source: str
    decision: str
    reason: str
    override: str | None = None
    recipe_trace: list[str] = dc_field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FileMetadataResolution:
    """Subject/session/task/run metadata preview for one source file."""

    file: str
    subject: MetadataFieldResolution
    session: MetadataFieldResolution
    task: MetadataFieldResolution
    run: MetadataFieldResolution

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def with_overrides(self, values: dict[str, str]) -> FileMetadataResolution:
        """Keep the scan's provenance and trace each explicit user decision."""

        def resolve(name: str) -> MetadataFieldResolution:
            original: MetadataFieldResolution = getattr(self, name)
            value = values.get(original.field)
            if value is None:
                return original
            return replace(
                original,
                value=value,
                source="user_override",
                decision=SAFE,
                reason="User confirmed this value in the Data Interpretation wizard.",
                override=value,
                recipe_trace=[
                    *original.recipe_trace,
                    f"metadata_override:{original.field}",
                ],
            )

        return _recording_metadata(self.file, resolve)


def metadata_for_file(
    path: Path,
    scan_root: Path,
    source_kind: str,
) -> FileMetadataResolution:
    """Resolve subject/session/task/run metadata for one EEG source file."""
    rel_text = relative_text(path, scan_root)
    is_bids = source_kind == "bids" or "sub-" in rel_text
    return _recording_metadata(
        str(path), lambda name: field_resolution(name, path, rel_text, is_bids)
    )


def _recording_metadata(
    file: str, resolve: Callable[[str], MetadataFieldResolution]
) -> FileMetadataResolution:
    """Resolve the same fields in order for scans, recipe reloads and edits."""
    return FileMetadataResolution(
        file=file,
        subject=resolve("subject"),
        session=resolve("session"),
        task=resolve("task"),
        run=resolve("run"),
    )


def field_resolution(
    field_name: str,
    path: Path,
    rel_text: str,
    is_bids: bool,
) -> MetadataFieldResolution:
    """Resolve one metadata field from BIDS entities or filename rules."""
    bids_key = RECORDING_ENTITIES[field_name]
    value = extract_bids_entity(rel_text, bids_key)
    if value is not None:
        return MetadataFieldResolution(
            field=field_name,
            value=value,
            source="bids_entity",
            decision=SAFE,
            reason=f"{field_name} resolved from BIDS entity.",
            recipe_trace=[f"bids:{bids_key}"],
        )

    value = extract_filename_metadata(path.name, field_name)
    if value is not None:
        return MetadataFieldResolution(
            field=field_name,
            value=value,
            source="filename_rule",
            decision=NEEDS_CONFIRMATION,
            reason=f"{field_name} inferred from filename and should be confirmed.",
            recipe_trace=[f"filename:{field_name}"],
        )

    reason = (
        f"{field_name} was not inferred from source path."
        if not is_bids
        else f"{field_name} BIDS entity is not present for this file."
    )
    return MetadataFieldResolution(
        field=field_name,
        value=None,
        source="missing",
        decision=NEEDS_CONFIRMATION,
        reason=reason,
        recipe_trace=[],
    )


def bids_summary(
    scan_root: Path,
    source_kind: str,
    eeg_files: list[str],
    label_carriers: list[str],
    *,
    materialize: bool = True,
    layout: list[dict[str, Any]] | None = None,
    discovered_files: Iterable[str | Path] | None = None,
    admitted_metadata_files: Iterable[str] | None = None,
    metadata_read_budget: BidsMetadataReadBudget | None = None,
    on_metadata_checkpoint: Callable[[], None] | None = None,
    metadata_file_guard: Callable[[Path], AbstractContextManager[None]] | None = None,
) -> dict[str, Any]:
    """Summarize BIDS entities discovered during source scan."""

    def checkpoint() -> None:
        if materialize and on_metadata_checkpoint is not None:
            on_metadata_checkpoint()

    checkpoint()
    discovered = _canonical_path_keys(discovered_files)
    admitted = _canonical_path_keys(admitted_metadata_files)
    bids_root, available_metadata = _metadata_scope(scan_root, discovered, admitted)
    events_files = [
        item for item in label_carriers if is_bids_events_name(Path(item).name)
    ]
    dataset_description = _available_regular_file(
        bids_root / "dataset_description.json",
        available_metadata,
        containment_root=bids_root,
    )
    if layout is None:
        layout = _local_eeg_layout(bids_root, eeg_files, discovered)
    layout = _restrict_bids_layout_to_admitted_files(
        layout,
        events_files=events_files,
        admitted_metadata=available_metadata,
        containment_root=bids_root,
    )
    participants_file = _available_regular_file(
        bids_root / "participants.tsv",
        available_metadata,
        containment_root=bids_root,
    )
    channels_files = _unique_paths(row.get("channels_file") for row in layout)
    checkpoint()
    read_budget = metadata_read_budget or BidsMetadataReadBudget()
    tables = _bids_tables(
        participants_file,
        dataset_description,
        channels_files,
        source_kind=source_kind,
        materialize=materialize,
        admitted=admitted,
        read_budget=read_budget,
        checkpoint=checkpoint,
        metadata_file_guard=metadata_file_guard,
    )
    return {
        "is_bids": source_kind == "bids",
        "root": str(bids_root),
        "scan_location": str(scan_root),
        **_entity_summary(
            _recording_entities(relative_text(Path(path), bids_root))
            for path in eeg_files
        ),
        "datatypes": _unique_strings(row.get("datatype") for row in layout),
        "eeg_file_count": len(eeg_files),
        "events_files": events_files,
        "channels_files": channels_files,
        "participants_file": str(participants_file) if participants_file else None,
        "participant_count": len(tables.participants),
        "participants": tables.participants,
        "metadata_materialized": materialize,
        "channel_status_summary": tables.channels,
        "layout": layout,
        "selected_scope": bids_scope_summary(eeg_files, layout),
        "dataset_description": (
            str(dataset_description) if dataset_description is not None else None
        ),
        "dataset": tables.dataset,
        "root_validation_issue": tables.issue,
        "metadata_read_budget": read_budget.to_diagnostics(),
    }


def _metadata_scope(
    scan_root: Path, discovered: set[str] | None, admitted: set[str] | None
) -> tuple[Path, set[str] | None]:
    available_metadata = discovered if admitted is None else admitted
    if discovered is not None and admitted is not None:
        available_metadata = discovered & admitted
    # Formal BIDS discovery has already selected the root. Ancestors outside
    # this scan are never eligible for metadata admission.
    bids_root = scan_root.expanduser().resolve(strict=False)
    if bids_root.is_file():
        bids_root = bids_root.parent
    return bids_root, available_metadata


@dataclass(frozen=True, slots=True)
class _BidsTables:
    participants: list[dict[str, str]]
    channels: dict[str, int]
    dataset: dict[str, Any]
    issue: str


def _bids_tables(
    participants_file: Path | None,
    dataset_description: Path | None,
    channels_files: list[str],
    *,
    source_kind: str,
    materialize: bool,
    admitted: set[str] | None,
    read_budget: BidsMetadataReadBudget,
    checkpoint: Callable[[], None],
    metadata_file_guard: Callable[[Path], AbstractContextManager[None]] | None,
) -> _BidsTables:
    def is_admitted(path: Path) -> bool:
        return admitted is None or resolved_path_value(path) in admitted

    @contextmanager
    def read_unit(path: Path | None) -> Iterator[None]:
        checkpoint()
        guard = (
            metadata_file_guard(path)
            if path is not None and metadata_file_guard is not None
            else nullcontext()
        )
        with guard:
            yield
        checkpoint()

    participants: list[dict[str, str]] = []
    dataset: dict[str, Any] = {}
    root_validation_issue = ""
    channel_status_summary = {"total": 0, "good": 0, "bad": 0, "other": 0}
    if materialize:
        with read_unit(participants_file):
            if participants_file is not None and is_admitted(participants_file):
                participants = _read_tsv_rows(participants_file)
        admitted_channels = [
            path for path in map(Path, channels_files) if is_admitted(path)
        ]
        with read_unit(dataset_description):
            if dataset_description is not None and is_admitted(dataset_description):
                dataset, root_validation_issue = _read_bids_dataset_description(
                    dataset_description, read_budget
                )
            elif source_kind == "bids":
                root_validation_issue = (
                    "dataset_description.json is missing from the selected BIDS root."
                )
        for path in admitted_channels:
            with read_unit(path):
                for row in _read_tsv_rows(path):
                    status = str(row.get("status") or "").strip().lower()
                    channel_status_summary["total"] += 1
                    channel_status_summary[
                        status if status in ("good", "bad") else "other"
                    ] += 1

    return _BidsTables(
        participants, channel_status_summary, dataset, root_validation_issue
    )


def bids_metadata_resource_paths(summary: dict[str, Any]) -> list[str]:
    """Return files that ``bids_summary`` may fully materialize."""
    return _unique_paths(
        [
            summary.get("dataset_description"),
            summary.get("participants_file"),
            *(summary.get("channels_files") or []),
        ],
    )


def _recording_entities(relative: str) -> dict[str, str]:
    return {
        field: extract_bids_entity(relative, key) or ""
        for field, key in RECORDING_ENTITIES.items()
    }


def _entity_summary(rows: Iterable[dict[str, Any]]) -> dict[str, list[str]]:
    """Use the same entity order for scanned paths and selected layout rows."""
    values: dict[str, set[str]] = {field: set() for field in RECORDING_ENTITIES}
    for row in rows:
        for field, items in values.items():
            if text := str(row.get(field)).strip():
                items.add(text)
    return {f"{field}s": sorted(items) for field, items in values.items()}


def _local_eeg_layout(
    bids_root: Path,
    eeg_files: list[str],
    admitted: set[str] | None,
) -> list[dict[str, Any]]:
    """Outside an indexed BIDS root only sibling sidecars match a recording."""
    rows: list[dict[str, Any]] = []
    for file_path in sorted(eeg_files):
        path = Path(file_path).resolve()
        rel = relative_text(path, bids_root)
        datatype = _bids_datatype(rel)
        stem = _bids_raw_stem(path)
        events_file = _available_regular_file(
            path.with_name(f"{stem}_events.tsv"),
            admitted,
            containment_root=bids_root,
        )
        channels_file = _available_regular_file(
            path.with_name(f"{stem}_channels.tsv"),
            admitted,
            containment_root=bids_root,
        )
        rows.append(
            {
                "file": str(path),
                "name": path.name,
                "relative_path": rel,
                **_recording_entities(rel),
                "datatype": datatype,
                "events_file": str(events_file) if events_file else "",
                "channels_file": (
                    str(channels_file) if channels_file is not None else ""
                ),
            }
        )
    return rows


def bids_scope_summary(
    selected_eeg_files: list[str],
    layout: list[dict[str, Any]],
) -> dict[str, Any]:
    """Summarize BIDS entities and sidecars for the selected EEG scope."""
    selected = {normalized_path_identity(item) for item in selected_eeg_files}
    rows = [
        row
        for row in layout
        if normalized_path_identity(str(row.get("file") or "")) in selected
    ]
    return {
        "eeg_file_count": len(rows),
        **_entity_summary(rows),
        "datatypes": _unique_strings(row.get("datatype") for row in rows),
        "eeg_files": [str(row.get("file")) for row in rows if row.get("file")],
        "events_files": _unique_paths(row.get("events_file") for row in rows),
        "channels_files": _unique_paths(row.get("channels_file") for row in rows),
    }


def _bids_datatype(rel_text: str) -> str:
    parts = [part for part in rel_text.split("/") if part]
    for part in parts:
        if part in {"eeg", "ieeg", "meg"}:
            return part
    return ""


def _bids_raw_stem(path: Path) -> str:
    name = path.name
    stem = name[: -len(".fif.gz")] if name.lower().endswith(".fif.gz") else path.stem
    for suffix in ("_eeg", "_raw"):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem


def _read_tsv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    try:
        with open_delimited_rows(path) as (_, rows):
            return list(rows)
    except (OSError, UnicodeDecodeError, csv.Error):
        return []


def _read_bids_dataset_description(
    path: Path,
    budget: BidsMetadataReadBudget,
) -> tuple[dict[str, Any], str]:
    if not path.is_file():
        return {}, "dataset_description.json is missing from the selected BIDS root."
    try:
        file_bytes = max(int(path.stat().st_size), 0)
    except OSError:
        return {}, f"{path.name} could not be read."
    if file_bytes > budget.remaining_bytes:
        budget.exhausted = True
        return {}, (
            f"{path.name} exceeds the bounded discovery limit of "
            f"{budget.limit_bytes} bytes (the shared BIDS metadata byte budget)."
        )
    try:
        payload, _content_key = parsed_json_value(
            path,
            parser_id="bids-dataset-description",
            schema_version=1,
        )
    except OSError:
        return {}, f"{path.name} could not be read."
    except (UnicodeDecodeError, json.JSONDecodeError):
        budget.bytes_read += file_bytes
        return {}, "dataset_description.json is not valid JSON."
    budget.bytes_read += file_bytes
    if not isinstance(payload, dict):
        return {}, "dataset_description.json must contain a JSON object."
    missing_fields = [
        field_name
        for field_name in ("Name", "BIDSVersion")
        if not str(payload.get(field_name) or "").strip()
    ]
    if missing_fields:
        return (
            payload,
            "dataset_description.json is missing required field(s): "
            + ", ".join(missing_fields)
            + ".",
        )
    return payload, ""


def _canonical_path_keys(
    values: Iterable[str | Path] | None,
) -> set[str] | None:
    if values is None:
        return None
    return {resolved_path_value(Path(value)) for value in values}


def _available_regular_file(
    path: Path,
    admitted: set[str] | None,
    *,
    containment_root: Path,
) -> Path | None:
    if not path.is_relative_to(containment_root):
        return None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(containment_root):
        return None
    if admitted is not None and resolved_path_value(resolved) not in admitted:
        return None
    return resolved if resolved.is_file() else None


def _restrict_bids_layout_to_admitted_files(
    layout: list[dict[str, Any]],
    *,
    events_files: list[str],
    admitted_metadata: set[str] | None,
    containment_root: Path,
) -> list[dict[str, Any]]:
    admitted_events = _canonical_path_keys(events_files) or set()
    result: list[dict[str, Any]] = []
    for source_row in layout:
        row = dict(source_row)
        events_file = str(row.get("events_file") or "")
        if admitted_metadata is not None and (
            events_file
            and resolved_path_value(Path(events_file)) not in admitted_events
        ):
            row["events_file"] = ""
        channels_file = str(row.get("channels_file") or "")
        if channels_file:
            admitted_channel = _available_regular_file(
                Path(channels_file),
                admitted_metadata,
                containment_root=containment_root,
            )
            row["channels_file"] = (
                str(admitted_channel) if admitted_channel is not None else ""
            )
        result.append(row)
    return result


def _unique_paths(values: Iterable[Any]) -> list[str]:
    paths = (str(value or "").strip() for value in values)
    return list(dict.fromkeys(str(Path(path).resolve()) for path in paths if path))


def _unique_strings(values: Iterable[Any]) -> list[str]:
    return sorted({str(value).strip() for value in values if str(value).strip()})


def extract_bids_entity(text: str, entity: str) -> str | None:
    """Extract a BIDS entity value from a relative path string."""
    match = re.search(rf"(?:^|[/_]){entity}-([A-Za-z0-9]+)", text)
    return match.group(1) if match else None


def extract_filename_metadata(filename: str, field_name: str) -> str | None:
    """Infer metadata from conservative non-BIDS filename patterns."""
    patterns = {
        "subject": [
            r"(?:^|[_-])sub(?:ject)?[_-]?([A-Za-z0-9]+)",
            r"(?:^|[_-])s([0-9]{1,3})(?:[_-]|$)",
        ],
        "session": [
            r"(?:^|[_-])ses(?:sion)?[_-]?([A-Za-z0-9]+)",
        ],
        "task": [
            r"(?:^|[_-])task[_-]?([A-Za-z0-9]+)",
        ],
        "run": [
            r"(?:^|[_-])run[_-]?([A-Za-z0-9]+)",
            r"(?:^|[_-])r([0-9]{1,3})(?:[_-]|$)",
        ],
    }
    normalized = Path(filename).stem
    for pattern in patterns[field_name]:
        match = re.search(pattern, normalized, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def relative_text(path: Path, root: Path) -> str:
    """Return POSIX-style path text relative to scan root when possible."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def file_metadata_from_dict(payload: dict[str, Any]) -> FileMetadataResolution:
    """Build file metadata resolution from serialized recipe payload."""
    return _recording_metadata(
        str(payload.get("file", "")),
        lambda name: field_from_dict(payload.get(name, {}), name),
    )


def field_from_dict(
    payload: dict[str, Any],
    field_name: str,
) -> MetadataFieldResolution:
    """Build one metadata-field resolution from serialized recipe payload."""
    return MetadataFieldResolution(
        field=str(payload.get("field", field_name)),
        value=payload.get("value"),
        source=str(payload.get("source", "unknown")),
        decision=str(payload.get("decision", NEEDS_CONFIRMATION)),
        reason=str(payload.get("reason", "")),
        override=payload.get("override"),
        recipe_trace=[str(item) for item in payload.get("recipe_trace", [])],
    )
