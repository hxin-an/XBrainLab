"""Construct scan inputs with paired recording, metadata and carrier paths."""

from tests.unit.backend.load_data.interpretation_fixtures import (
    metadata_field as _field,
)
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
    build_interpretation_candidate,
)
from XBrainLab.backend.load_data.metadata import (
    FileMetadataResolution,
)
from XBrainLab.backend.load_data.scan import ScanResult


def _mi_metadata(file: str, subject: str | None = None) -> FileMetadataResolution:
    return FileMetadataResolution(
        file=file,
        subject=_field("subject", subject),
        session=_field("session", "01"),
        task=_field("task", "mi"),
        run=_field("run", "1"),
    )


def _scan(
    *, label_carriers=("/data/sub-01_task-mi_events.tsv",), **overrides
) -> ScanResult:
    """Derive consistent default carrier origins and BIDS events from the same paths."""
    paths = list(map(str, label_carriers))
    data = {
        "scan_id": "scan-1",
        "source_path": "/data",
        "source_kind": "bids",
        "eeg_files": ["/data/sub-01_task-mi_raw.fif"],
        "label_carriers": paths,
        "label_sources": [],
        "label_carrier_sources": dict.fromkeys(paths, "auto"),
        "metadata": [_mi_metadata("/data/sub-01_task-mi_raw.fif")],
        "bids": {"is_bids": True, "events_files": paths.copy()},
        "format_capabilities": [{"format": "MNE FIF", "status": "supported"}],
        "warnings": ["Review external labels."],
        "blocked_reasons": [],
    }
    data.update(overrides)
    return ScanResult(**data)


def _candidate(scan: ScanResult, **options) -> InterpretationCandidate:
    return build_interpretation_candidate(
        candidate_id="candidate-1", scan=scan, **options
    )


def _recordings(*files, labels=(), source_kind="folder", **overrides):
    return _scan(
        source_kind=source_kind,
        eeg_files=list(map(str, files)),
        label_carriers=labels,
        bids=overrides.pop("bids", {"is_bids": False, "events_files": []}),
        **overrides,
    )


def _mi_run(recording, events="", *, run="", channels=""):
    return {
        "file": str(recording),
        "subject": "01",
        "task": "mi",
        "run": run,
        "datatype": "eeg",
        "events_file": str(events),
        "channels_file": channels,
    }


def _bids_runs(layout, *, selected_scope=None, **overrides):
    events = [row["events_file"] for row in layout if row["events_file"]]
    bids = {"is_bids": True, "events_files": events, "layout": layout}
    if selected_scope is not None:
        bids["selected_scope"] = selected_scope
    return _scan(
        eeg_files=[row["file"] for row in layout],
        label_carriers=events.copy(),
        bids=bids,
        **overrides,
    )
