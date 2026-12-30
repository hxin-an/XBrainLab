"""Construct related import session objects with stable recording identities."""

from __future__ import annotations

from typing import Any

from XBrainLab.backend.application.data_interpretation_state import (
    DataInterpretationSessionState,
)
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)
from XBrainLab.backend.load_data.recipe import (
    ImportRecipe,
    build_import_recipe,
)
from XBrainLab.backend.load_data.review import (
    InterpretationPreview,
    ValidationDecision,
    build_interpretation_preview,
    validate_interpretation_candidate,
)
from XBrainLab.backend.load_data.scan import ScanResult


def _data_filepath(data: Any) -> str:
    return str(getattr(data, "filepath", ""))


def _state() -> DataInterpretationSessionState:
    return DataInterpretationSessionState(data_filepath=_data_filepath)


def _scan(scan_id: str) -> ScanResult:
    return ScanResult(
        scan_id=scan_id,
        source_path="/tmp/xbrainlab/source",
        source_kind="folder",
        eeg_files=["/tmp/xbrainlab/source/sub-01_raw.fif"],
        label_carriers=["/tmp/xbrainlab/source/events.tsv"],
        format_capabilities=[{"format": "fif", "status": "safe"}],
        warnings=["External label/event carriers require preview before apply."],
    )


def _candidate(scan: ScanResult, candidate_id: str) -> InterpretationCandidate:
    return InterpretationCandidate(
        candidate_id=candidate_id,
        scan_id=scan.scan_id,
        source_path=scan.source_path,
        source_kind=scan.source_kind,
        selected_eeg_files=list(scan.eeg_files),
        label_carriers=list(scan.label_carriers),
        label_carrier_plan=[
            {
                "path": scan.label_carriers[0],
                "selected_label_field": "trial_type",
                "selected_anchor": "onset",
            },
        ],
        event_roles={"label_carrier": "external label or event source"},
        class_map={"left": "left hand"},
        format_capabilities=[{"format": "fif", "status": "safe"}],
        confirmation_items=["Confirm label carrier alignment."],
        recipe_trace=[f"scan:{scan.scan_id}", f"candidate:{candidate_id}"],
    )


def _scanned_candidate(state: DataInterpretationSessionState):
    scan = _scan(state.next_id("scan"))
    return scan, _candidate(scan, state.next_id("candidate"))


def _preview(
    candidate: InterpretationCandidate, preview_id: str
) -> InterpretationPreview:
    return build_interpretation_preview(preview_id=preview_id, candidate=candidate)


def _decision(candidate: InterpretationCandidate) -> ValidationDecision:
    # State-only tests model an already reviewed source, without opening its files.
    return validate_interpretation_candidate(candidate, recheck_content_identity=False)


def _applied(
    state: DataInterpretationSessionState,
    candidate: InterpretationCandidate,
) -> AppliedInterpretation:
    return AppliedInterpretation.from_candidate(
        interpretation_id=state.next_id("interpretation"),
        candidate=candidate,
        decision=_decision(candidate),
        loaded_files=candidate.selected_eeg_files,
    )


def _recipe(
    state: DataInterpretationSessionState,
    applied: AppliedInterpretation,
) -> ImportRecipe:
    return build_import_recipe(
        recipe_id=state.next_id("recipe"), applied=applied, warnings=[]
    )


def _record_review(
    state: DataInterpretationSessionState,
    scan: ScanResult,
    candidate: InterpretationCandidate,
) -> None:
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))


def _apply_review(state, scan, candidate):
    _record_review(state, scan, candidate)
    applied = _applied(state, candidate)
    state.record_applied(applied)
    return applied
