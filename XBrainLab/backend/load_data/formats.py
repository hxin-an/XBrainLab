"""Format capability boundaries for Data Interpretation sources."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from .bids_resources import is_bids_events_file, is_bids_events_name
from .resource_reader import AdmittedResourceReader

SUPPORTED_EEG_EXTENSIONS = (
    ".set",
    ".gdf",
    ".fif",
    ".fif.gz",
    ".edf",
    ".bdf",
    ".cnt",
    ".vhdr",
)
LABEL_CARRIER_EXTENSIONS = (".mat", ".txt", ".csv", ".tsv")
BIDS_METADATA_TABLE_NAMES = (
    "participants.tsv",
    "scans.tsv",
    "sessions.tsv",
    "channels.tsv",
    "electrodes.tsv",
)
BIDS_METADATA_TABLE_SUFFIXES = (
    "_scans.tsv",
    "_sessions.tsv",
    "_channels.tsv",
    "_electrodes.tsv",
)
_EDF_FIXED_HEADER_BYTES = 256
_EDF_SIGNAL_LABEL_BYTES = 16
_EDF_SIGNAL_HEADER_BYTES = 256
_EDF_SAMPLES_PER_RECORD_OFFSET_BYTES = 216
_EDF_SAMPLES_PER_RECORD_BYTES = 8
_EDF_SAMPLE_BYTES = 2
_EDF_MAX_SIGNAL_COUNT = 512


def is_edf_annotation_sidecar(
    path: Path,
    *,
    resource_reader: AdmittedResourceReader | None = None,
) -> bool:
    """Return whether an EDF file contains annotation signals only.

    EDF stores the signal count in its fixed header followed by one 16-byte
    label per signal. Reading only that admitted, bounded header distinguishes
    an EDF+ annotation sidecar from a physiological recording without loading
    samples.
    """
    if (
        path.suffix.casefold() != ".edf"
        or not path.is_file()
        or resource_reader is None
    ):
        return False
    with resource_reader.guard([path], purpose="EDF annotation-sidecar review"):
        try:
            with path.open("rb") as handle:
                return _only_edf_annotations(handle, path)
        except (OSError, UnicodeDecodeError, ValueError):
            return False


def _only_edf_annotations(handle: BinaryIO, path: Path) -> bool:
    fixed = handle.read(_EDF_FIXED_HEADER_BYTES)
    if len(fixed) != _EDF_FIXED_HEADER_BYTES:
        return False
    signal_count = int(fixed[252:256].decode("ascii").strip())
    declared = int(fixed[184:192].decode("ascii").strip())
    records = int(fixed[236:244].decode("ascii").strip())
    if not 0 < signal_count <= _EDF_MAX_SIGNAL_COUNT or records == 0 or records < -1:
        return False
    expected = _EDF_FIXED_HEADER_BYTES + signal_count * _EDF_SIGNAL_HEADER_BYTES
    size = path.stat().st_size
    if declared != expected or size < expected:
        return False
    labels = _edf_fields(handle, signal_count, _EDF_SIGNAL_LABEL_BYTES)
    handle.seek(
        _EDF_FIXED_HEADER_BYTES + signal_count * _EDF_SAMPLES_PER_RECORD_OFFSET_BYTES
    )
    samples = [
        int(field.decode("ascii").strip())
        for field in _edf_fields(handle, signal_count, _EDF_SAMPLES_PER_RECORD_BYTES)
    ]
    if min(samples) <= 0:
        return False
    minimum_size = expected + max(1, records) * sum(samples) * _EDF_SAMPLE_BYTES
    return size >= minimum_size and all(
        field.decode("ascii", errors="ignore").strip().casefold() == "edf annotations"
        for field in labels
    )


def _edf_fields(handle: BinaryIO, count: int, width: int) -> list[bytes]:
    data = handle.read(count * width)
    if len(data) != count * width:
        raise ValueError("Incomplete EDF signal header")
    return [data[i : i + width] for i in range(0, len(data), width)]


def is_text_context_sidecar(path: Path) -> bool:
    """Return whether a TXT file is a human-readable report, not row labels."""
    if path.suffix.casefold() != ".txt":
        return False
    stem = path.stem.casefold()
    return stem in {"readme", "summary", "notes", "report"} or stem.endswith(
        ("-summary", "_summary", "-readme", "_readme", "-report", "_report")
    )


def format_capabilities(
    files: list[Path],
    *,
    resource_reader: AdmittedResourceReader | None = None,
    on_file_classified: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Return user-facing import capability boundaries for discovered files."""
    capabilities: list[dict[str, Any]] = []
    for path in sorted(files, key=lambda item: item.name.lower()):
        capability = format_capability(path, resource_reader=resource_reader)
        if capability:
            capabilities.append(capability)
        if on_file_classified is not None:
            on_file_classified()
    return capabilities


_EDF_GUIDANCE = (
    "EDF / BDF annotations can describe events or intervals; review "
    "annotation roles, time units, and class map before supervised "
    "training."
)

_FORMAT_DETAILS: dict[str, tuple[str, str, str, str]] = {
    ".gdf": (
        "GDF",
        "eeg",
        "needs_review",
        "GDF event tables often mix trial starts, cues, artifacts, and class "
        "events; confirm trial anchor, class map, and external label "
        "alignment before supervised training.",
    ),
    ".edf": ("EDF", "eeg", "needs_review", _EDF_GUIDANCE),
    ".bdf": ("BDF", "eeg", "needs_review", _EDF_GUIDANCE),
    ".cnt": (
        "Neuroscan CNT",
        "eeg",
        "needs_review",
        "Neuroscan CNT reader available; review events, channel metadata, and "
        "class mapping. ANT Neuro CNT is not supported by this reader.",
    ),
    ".set": (
        "EEGLAB",
        "eeg",
        "needs_review",
        "EEGLAB events, urevents, and boundary markers require review; "
        "boundary must not be treated as a class label.",
    ),
    ".vhdr": (
        "BrainVision",
        "eeg",
        "needs_review",
        "BrainVision marker sidecars can include stimulus, response, sync, "
        "and new segment markers; review event roles before apply.",
    ),
    ".vmrk": (
        "BrainVision markers",
        "sidecar",
        "context",
        "BrainVision marker sidecar detected; use the associated .vhdr source "
        "and review marker roles.",
    ),
    ".fif": (
        "MNE FIF",
        "eeg",
        "supported",
        "FIF can be loaded as an EEG recording; review metadata and events "
        "before supervised training.",
    ),
    ".mat": (
        "MAT labels",
        "external_labels",
        "needs_review",
        "MAT labels require variable selection, anchor alignment, and class "
        "map confirmation.",
    ),
    ".csv": (
        "CSV / TSV labels",
        "external_labels",
        "needs_review",
        "CSV / TSV labels require label column, anchor, time model, and "
        "granularity confirmation.",
    ),
    ".txt": (
        "TXT labels",
        "external_labels",
        "needs_review",
        "Text label sequences require trial-order or anchor alignment confirmation.",
    ),
    ".xdf": (
        "XDF / LSL",
        "device_export",
        "blocked",
        "XDF / LSL stream selection is not available in this import wizard "
        "yet. Convert streams to a supported EEG format, preserving marker "
        "timing and meaning, then review the converted data and labels.",
    ),
    ".pkl": (
        "Pickle sidecar",
        "sidecar",
        "blocked",
        "Pickle label or metadata files are not loaded by this import wizard. "
        "Convert the labels to MAT, CSV, TSV, or TXT with one label column "
        "and one placement column.",
    ),
    ".log": (
        "Proprietary log",
        "sidecar",
        "limited",
        "Proprietary log sidecars are not interpreted by this wizard. Convert "
        "relevant labels or events to MAT, CSV, TSV, or TXT.",
    ),
}
_SUFFIX_ALIASES = {".tsv": ".csv", ".pickle": ".pkl"}


def format_capability(
    path: Path,
    *,
    resource_reader: AdmittedResourceReader | None = None,
) -> dict[str, Any]:
    """Return the import capability boundary for one path."""
    suffix = path.suffix.lower()
    if path.name.casefold().endswith(".edf.seizures"):
        return _capability(
            path,
            "Seizure annotation sidecar",
            "sidecar",
            "unsupported",
            "CHB-MIT seizure annotations are detected but are not interpreted "
            "as supervised labels. The recording remains importable as raw EEG.",
        )
    if is_edf_annotation_sidecar(path, resource_reader=resource_reader):
        return _capability(
            path,
            "EDF+ annotations",
            "sidecar",
            "limited",
            "Annotation-only EDF+ sidecar detected. XBrainLab will not load it "
            "as an EEG recording; convert its reviewed intervals to CSV or TSV "
            "before attaching them as labels.",
        )
    if is_text_context_sidecar(path):
        return _capability(
            path,
            "Text metadata / report",
            "sidecar",
            "limited",
            "Human-readable text summary detected. XBrainLab keeps it as context "
            "instead of interpreting every line as a label sequence.",
        )
    if is_bids_events_file(path):
        return _capability(
            path,
            "BIDS events",
            "external_labels",
            "needs_review",
            "BIDS events use onset and duration with label columns such as "
            "trial_type or value; review event column and sidecar semantics.",
        )
    if is_bids_metadata_table(path):
        return _capability(
            path,
            "BIDS metadata",
            "metadata",
            "context",
            "BIDS metadata table detected; use it for dataset context, not as "
            "a label/event carrier.",
        )
    if path.name.lower().endswith((".fif", ".fif.gz")):
        suffix = ".fif"
    details = _FORMAT_DETAILS.get(_SUFFIX_ALIASES.get(suffix, suffix))
    if details is not None:
        return _capability(path, *details)
    if suffix and suffix not in {".json", ".md"}:
        return _capability(
            path,
            "Unknown sidecar",
            "sidecar",
            "limited",
            "This sidecar format is not interpreted by this wizard. Convert "
            "relevant labels or events to MAT, CSV, TSV, or TXT.",
        )
    return {}


def _capability(
    path: Path,
    format_name: str,
    role: str,
    status: str,
    message: str,
) -> dict[str, Any]:
    return {
        "path": str(path),
        "name": path.name,
        "format": format_name,
        "role": role,
        "status": status,
        "message": message,
    }


def label_carrier_format(path: Path) -> str:
    """Describe the parser's label format in preview and post-load plans."""
    if is_bids_events_name(path.name):
        return "BIDS events"
    return path.suffix.lower().lstrip(".").upper() or "Unknown"


def is_bids_metadata_table(path: Path) -> bool:
    """Return whether a TSV file is BIDS metadata rather than labels/events."""
    name = path.name.lower()
    return name in BIDS_METADATA_TABLE_NAMES or any(
        name.endswith(suffix) for suffix in BIDS_METADATA_TABLE_SUFFIXES
    )
