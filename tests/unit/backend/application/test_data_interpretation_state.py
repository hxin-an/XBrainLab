"""Focused tests for Data Interpretation session state."""

from __future__ import annotations

import gc
import weakref
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from XBrainLab.backend.application.applied_label_projection import applied_carriers
from XBrainLab.backend.application.commands import LabelImportPlan
from XBrainLab.backend.application.data_interpretation_state import (
    DataInterpretationSessionState,
    StagedInterpretationSessionState,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)
from XBrainLab.backend.load_data.pairing import (
    resolve_label_file_pairing,
)
from XBrainLab.backend.load_data.public_projection import (
    project_label_carrier_plan,
)
from XBrainLab.backend.load_data.recipe import (
    ImportRecipe,
    build_import_recipe,
    choices_from_import_recipe,
    load_import_recipe,
)
from XBrainLab.backend.load_data.review import (
    InterpretationPreview,
    ValidationDecision,
)
from XBrainLab.backend.load_data.scan import ScanResult


class _LoadedData:
    def __init__(self, filepath: str) -> None:
        self.filepath = filepath


def _data_filepath(data: Any) -> str:
    return str(getattr(data, "filepath", ""))


def _state() -> DataInterpretationSessionState:
    return DataInterpretationSessionState(data_filepath=_data_filepath)


def test_staged_session_state_transfers_once() -> None:
    state = _state()
    staged = StagedInterpretationSessionState(state.checkpoint_session_state())

    assert staged.take().scans == {}
    with pytest.raises(RuntimeError, match="already transferred"):
        staged.take()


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
    return InterpretationPreview(
        preview_id=preview_id,
        candidate_id=candidate.candidate_id,
        summary="Found 1 EEG file(s) and 1 label/event carrier(s).",
        file_count=1,
        label_carrier_count=1,
        label_carrier_preview=[dict(candidate.label_carrier_plan[0])],
        metadata_preview=[{"file": "sub-01_raw.fif"}],
        format_capabilities=[{"format": "fif", "status": "safe"}],
        warnings=list(candidate.warnings),
        confirmation_items=list(candidate.confirmation_items),
        event_roles=dict(candidate.event_roles),
        class_map=dict(candidate.class_map),
    )


def _decision(candidate: InterpretationCandidate) -> ValidationDecision:
    return ValidationDecision(
        candidate_id=candidate.candidate_id,
        decision="needs_confirmation",
        required_confirmations=list(candidate.confirmation_items),
    )


def _applied(
    state: DataInterpretationSessionState,
    candidate: InterpretationCandidate,
) -> AppliedInterpretation:
    return AppliedInterpretation(
        interpretation_id=state.next_id("interpretation"),
        candidate_id=candidate.candidate_id,
        source_path=candidate.source_path,
        source_kind=candidate.source_kind,
        loaded_files=list(candidate.selected_eeg_files),
        label_carriers=list(candidate.label_carriers),
        label_carrier_plan=[dict(item) for item in candidate.label_carrier_plan],
        format_capabilities=[dict(item) for item in candidate.format_capabilities],
        validation_decision="needs_confirmation",
        confirmations=list(candidate.confirmation_items),
        event_roles=dict(candidate.event_roles),
        class_map=dict(candidate.class_map),
        recipe_trace=[*candidate.recipe_trace, "validation:needs_confirmation"],
    )


def _recipe(
    state: DataInterpretationSessionState,
    applied: AppliedInterpretation,
) -> ImportRecipe:
    return build_import_recipe(
        recipe_id=state.next_id("recipe"), applied=applied, warnings=[]
    )


def test_session_state_owns_lifecycle_snapshot_and_clear() -> None:
    state = _state()
    scan, candidate = _scanned_candidate(state)
    preview = _preview(candidate, state.next_id("preview"))
    decision = _decision(candidate)
    applied = _applied(state, candidate)
    recipe = _recipe(state, applied)

    for mutate in (
        partial(state.record_scan, scan),
        partial(state.record_preview, candidate, preview),
        partial(state.record_validation, candidate.candidate_id, decision),
        partial(state.record_applied, applied),
        partial(state.record_recipe, recipe, recipe_path="/tmp/xbrainlab/recipe.json"),
    ):
        before = state.session_identity()
        mutate()
        assert not state.session_identity_is_current(before), mutate.func.__name__
    snapshot = state.snapshot()

    assert state.resolve_scan(None) == scan
    assert state.resolve_candidate(None) == candidate
    assert state.resolve_validation_decision(candidate.candidate_id) == decision
    assert state.resolve_applied_interpretation() == applied
    assert state.checkpoint_session_state().recipe == recipe
    assert snapshot.has_scan_result is True
    assert snapshot.has_candidate is True
    assert snapshot.has_preview is True
    assert snapshot.has_validation_decision is True
    assert snapshot.has_applied_interpretation is True
    assert snapshot.has_recipe is True
    assert snapshot.pending_confirmation is False
    assert snapshot.source_kind == "folder"
    assert snapshot.label_carrier_plan == candidate.label_carrier_plan
    assert snapshot.format_capabilities == candidate.format_capabilities
    assert snapshot.event_roles == {"label_carrier": "external label or event source"}
    assert snapshot.class_map == {"left": "left hand"}
    assert snapshot.recipe_path == "/tmp/xbrainlab/recipe.json"

    before = state.session_identity()
    state.clear()
    assert not state.session_identity_is_current(before)

    cleared = state.snapshot()
    assert cleared.has_scan_result is False
    assert cleared.has_candidate is False
    assert cleared.has_preview is False
    assert cleared.has_validation_decision is False
    assert cleared.has_applied_interpretation is False
    assert cleared.has_recipe is False


def test_legacy_raw_mutation_invalidation_clears_the_whole_lifecycle() -> None:
    state = _state()
    scan, candidate = _scanned_candidate(state)
    applied = _applied(state, candidate)
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    state.record_validation(candidate.candidate_id, _decision(candidate))
    state.record_applied(applied)
    state.record_recipe(_recipe(state, applied), recipe_path="/tmp/recipe.json")

    invalidated = state.invalidate_for_legacy_raw_mutation()

    assert invalidated is True
    assert state.snapshot().epoch_handoff == {}
    assert state.snapshot().has_applied_interpretation is False
    assert state.invalidate_for_legacy_raw_mutation() is False


def test_session_identity_is_lightweight_and_tracks_same_value_mutation() -> None:
    state = _state()
    scan, candidate = _scanned_candidate(state)
    decision = _decision(candidate)
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    state.record_validation(candidate.candidate_id, decision)
    identity = state.session_identity()

    assert state.session_identity_is_current(identity) is True

    state.record_validation(candidate.candidate_id, decision)

    assert state.session_identity_is_current(identity) is False


def test_empty_legacy_invalidation_keeps_session_identity_current() -> None:
    state = _state()
    identity = state.session_identity()

    assert state.invalidate_for_legacy_raw_mutation() is False

    assert state.session_identity_is_current(identity) is True


def test_saving_again_releases_obsolete_payload_and_preserves_saved_recipe(
    tmp_path,
) -> None:
    state = _state()
    _, candidate = _scanned_candidate(state)
    applied = _applied(state, candidate)
    first = _recipe(state, applied)
    saved = tmp_path / "first.json"
    first.write_json(str(saved))
    state.record_recipe(first, recipe_path=str(saved))
    first_id = first.recipe_id
    retained = weakref.ref(first)
    del first

    second = _recipe(state, applied)
    before = state.session_identity()
    state.record_recipe(second, recipe_path=str(tmp_path / "second.json"))
    assert not state.session_identity_is_current(before)
    gc.collect()
    assert retained() is None
    assert load_import_recipe(str(saved)).recipe_id == first_id
    checkpoint = state.checkpoint_session_state()
    second.label_imports.append({"later_edit": True})
    assert checkpoint.recipe is not None
    assert checkpoint.recipe.label_imports == []
    recipient = _state()
    before = recipient.session_identity()
    recipient.publish_staged_session_state(checkpoint)
    assert not recipient.session_identity_is_current(before)
    assert recipient.snapshot().latest_recipe_id == second.recipe_id
    assert recipient.snapshot().recipe_path == str(tmp_path / "second.json")


def test_checkpoint_isolates_prepare_input_before_staged_publish() -> None:
    source = _state()
    scan, candidate = _scanned_candidate(source)
    preview = _preview(candidate, source.next_id("preview"))
    source.record_scan(scan)
    other = replace(_scan(source.next_id("scan")), source_path="/tmp/other")
    source.record_scan(other)
    source.record_preview(candidate, preview)
    source.record_validation(candidate.candidate_id, _decision(candidate))
    checkpoint = source.checkpoint_session_state()
    preview.metadata_preview.append({"file": "later-source-state.fif"})
    candidate.class_map["later"] = "Later source class"
    published = _state()
    published.publish_staged_session_state(
        StagedInterpretationSessionState(checkpoint).take(),
    )

    assert published.snapshot().metadata_preview == [{"file": "sub-01_raw.fif"}]
    review = published.current_review()
    assert review["source_path"] == scan.source_path
    assert review["scan_result"]["scan_id"] == review["candidate"]["scan_id"]
    assert published.snapshot().latest_scan_id == scan.scan_id
    assert published.resolve_scan(other.scan_id) == other
    assert published.resolve_candidate(None) is not candidate
    assert published.snapshot().class_map == {"left": "left hand"}


def test_staged_session_transfer_clears_old_owner_and_publishes_new_owner() -> None:
    state = _state()
    scan = _scan(state.next_id("scan"))
    state.record_scan(scan)

    source_identity = state.session_identity()
    staged = state.stage_session_state()
    assert not state.session_identity_is_current(source_identity)
    published = _state()
    published.publish_staged_session_state(staged)

    assert staged.scans == {scan.scan_id: scan}
    assert state.snapshot().has_scan_result is False
    assert published.resolve_scan(None) is scan


def test_new_label_import_does_not_mutate_previous_recipe() -> None:
    state = _state()
    _, old_candidate = _scanned_candidate(state)
    old_applied = _applied(state, old_candidate)
    old_recipe = _recipe(state, old_applied)
    state.record_applied(old_applied)
    state.record_recipe(old_recipe, recipe_path="/tmp/xbrainlab/old-recipe.json")
    saved = state.checkpoint_session_state()
    previous = weakref.ref(old_applied)
    del old_applied
    scan, new_candidate = _scanned_candidate(state)
    state.record_scan(scan)
    state.record_preview(
        new_candidate, _preview(new_candidate, state.next_id("preview"))
    )
    current = _applied(state, new_candidate)
    state.record_applied(current)
    gc.collect()
    assert previous() is None
    assert state.snapshot().latest_interpretation_id == current.interpretation_id
    restored = _state()
    restored.publish_staged_session_state(saved)
    assert (
        restored.resolve_applied_interpretation().candidate_id
        == old_candidate.candidate_id
    )
    pending_scan, pending = _scanned_candidate(state)
    state.record_scan(pending_scan)
    state.record_preview(pending, _preview(pending, state.next_id("preview")))
    state.record_validation(pending.candidate_id, _decision(pending))
    pending_review = state.current_review()
    target = _LoadedData(new_candidate.selected_eeg_files[0])
    carrier = new_candidate.label_carriers[0]

    state.record_label_import_for_recipe(
        plan=LabelImportPlan(
            target_indices=[0],
            label_paths=[carrier],
            mapping={"left": "left hand"},
            file_mapping={target.filepath: carrier},
            selected_event_names={"768"},
            mode="sequence",
        ),
        target_files=[target],
        success_count=1,
    )

    assert state.current_review() == pending_review
    assert state.resolve_applied_interpretation().label_imports[0]["label_carriers"]
    assert state.checkpoint_session_state().recipe == old_recipe
    assert old_recipe.label_imports == []


def test_snapshot_uses_latest_review_state_before_previous_applied_truth() -> None:
    state = _state()
    old_scan, old_candidate = _scanned_candidate(state)
    state.record_scan(old_scan)
    preview = _preview(old_candidate, state.next_id("preview"))
    previous = weakref.ref(preview)
    state.record_preview(old_candidate, preview)
    del preview
    state.record_validation(old_candidate.candidate_id, _decision(old_candidate))
    state.record_applied(_applied(state, old_candidate))
    new_scan = ScanResult(
        scan_id=state.next_id("scan"),
        source_path="/tmp/xbrainlab/new_source",
        source_kind="folder",
        eeg_files=["/tmp/xbrainlab/new_source/sub-02_raw.fif"],
        label_sources=["/tmp/xbrainlab/new_labels"],
        label_carriers=["/tmp/xbrainlab/new_labels/sub-02_events.tsv"],
        format_capabilities=[{"format": "EDF", "status": "safe"}],
    )

    state.record_scan(new_scan)
    gc.collect()
    assert previous() is None
    assert state.resolve_candidate(old_candidate.candidate_id) == old_candidate
    replay = state.import_replay_source()
    assert replay is not None and replay.candidate == old_candidate
    snapshot = state.snapshot()

    assert snapshot.has_applied_interpretation is True
    assert snapshot.has_candidate is False
    assert snapshot.source_path == "/tmp/xbrainlab/new_source"
    assert snapshot.label_sources == ["/tmp/xbrainlab/new_labels"]
    assert snapshot.label_carriers == ["/tmp/xbrainlab/new_labels/sub-02_events.tsv"]
    assert snapshot.label_carrier_plan == []
    assert snapshot.format_capabilities == [{"format": "EDF", "status": "safe"}]
    assert snapshot.event_roles == {}
    assert snapshot.class_map == {}


def test_apply_does_not_overwrite_saved_recipe_with_matching_session_local_id(
    tmp_path: Path,
) -> None:
    state = _state()
    scan, candidate = _scanned_candidate(state)
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    applied = _applied(state, candidate)
    recipe = _recipe(state, applied)
    state.record_applied(applied)
    path = tmp_path / "before-labels.json"
    recipe.write_json(str(path))
    state.record_recipe(recipe, recipe_path=str(path))
    plan = LabelImportPlan(
        target_indices=[0],
        label_paths=["/tmp/xbrainlab/source/events.tsv"],
        mapping={"left": "left hand"},
        file_mapping={
            "/tmp/xbrainlab/source/sub-01_raw.fif": (
                "/tmp/xbrainlab/source/events.tsv"
            ),
        },
        mode="timestamp",
        selected_event_names={"left"},
    )

    before = state.session_identity()
    record = state.record_label_import_for_recipe(
        plan=plan,
        target_files=[_LoadedData("/tmp/xbrainlab/source/sub-01_raw.fif")],
        success_count=1,
    )
    assert not state.session_identity_is_current(before)
    snapshot = state.snapshot()
    latest_recipe = _recipe(state, state.resolve_applied_interpretation())

    assert record is not None
    assert record["mode"] == "timestamp"
    assert record["success_count"] == 1
    assert record["selected_event_names"] == ["left"]
    assert snapshot.label_import_count == 1
    assert snapshot.label_imports == [record]
    assert snapshot.recipe_path == str(path)
    assert state.checkpoint_session_state().recipe == recipe
    assert load_import_recipe(str(path)).label_imports == []
    assert latest_recipe is not None
    assert latest_recipe.label_imports == [record]
    assert "label_import:timestamp:1" in latest_recipe.recipe_trace


def test_skipping_labels_cannot_reintroduce_a_previous_external_selection():
    state = _state()
    _, candidate = _scanned_candidate(state)
    applied = replace(
        _applied(state, candidate),
        skip_labels=True,
        label_carriers=[],
        label_carrier_plan=[],
    )
    state.record_applied(applied)
    before = state.session_identity()
    assert (
        state.record_label_import_for_recipe(
            plan=LabelImportPlan(
                label_paths=["external.tsv"],
                file_mapping={"recording.fif": "external.tsv"},
                mode="sequence",
                selected_event_names={"769"},
            ),
            target_files=[_LoadedData("recording.fif")],
            success_count=1,
        )
        is None
    )
    assert state.session_identity_is_current(before)
    assert not state.resolve_applied_interpretation().label_imports


def test_post_load_state_keeps_unproven_placement_blocked_across_projections() -> None:
    state = _state()
    scan = _scan(state.next_id("scan"))
    label_path = "/tmp/xbrainlab/source/external-labels.tsv"
    candidate = replace(
        _candidate(scan, state.next_id("candidate")),
        label_sources=[],
        label_carriers=[label_path],
        label_carrier_plan=[
            {
                "path": label_path,
                "selected_label_field": "trial_type",
                "placement_method": "eeg_event",
            }
        ],
        class_map={},
        internal_event_preview={},
        confirmation_items=[],
        choices={},
    )
    preview = InterpretationPreview(
        preview_id=state.next_id("preview"),
        candidate_id=candidate.candidate_id,
        summary="Awaiting review.",
        file_count=1,
        label_carrier_count=0,
    )
    applied = replace(_applied(state, candidate), confirmations=[])
    state.record_scan(scan)
    state.record_preview(candidate, preview)
    state.record_validation(
        candidate.candidate_id,
        ValidationDecision(candidate_id=candidate.candidate_id, decision="safe"),
    )
    state.record_applied(applied)
    target_path = candidate.selected_eeg_files[0]

    state.record_label_import_for_recipe(
        plan=LabelImportPlan(
            target_indices=[0],
            label_paths=[label_path],
            label_configs={label_path: {"label_field": "trial_type"}},
            mapping={1: "left", 2: "right"},
            file_mapping={target_path: label_path},
            selected_event_names=["769", "770"],
            mode="sequence",
        ),
        target_files=[_LoadedData(target_path)],
        success_count=1,
    )

    updated_candidate = state.resolve_candidate(candidate.candidate_id)
    updated_preview = state.current_review()["preview"]
    updated_decision = state.resolve_validation_decision(candidate.candidate_id)
    updated_applied = state.resolve_applied_interpretation()
    updated_recipe = _recipe(state, state.resolve_applied_interpretation())
    [carrier] = updated_candidate.label_carrier_plan
    assert carrier["placement_review"]["status"] == "blocked"
    assert updated_preview["label_carrier_preview"] == project_label_carrier_plan(
        updated_candidate.label_carrier_plan
    )
    assert updated_decision is not None
    assert updated_decision.decision == "blocked"
    assert set(updated_candidate.blocked_reasons).issubset(
        updated_decision.blocked_reasons
    )
    assert updated_applied.label_carrier_plan == updated_candidate.label_carrier_plan
    assert updated_applied.validation_decision == "blocked"
    assert updated_recipe.label_carrier_plan == updated_candidate.label_carrier_plan
    assert updated_recipe.validation_decision == "blocked"


@pytest.mark.parametrize(
    ("own_code", "aggregate_only", "mode"),
    [
        (None, False, "sequence"),
        ("20", False, "sequence"),
        (None, True, "sequence"),
        ("20", False, "timestamp"),
        ("20", False, "event_code"),
        ("20", False, "anchored"),
    ],
)
def test_post_load_recipe_anchor_comes_from_the_recording_that_received_labels(
    tmp_path, own_code, aggregate_only, mode
):
    import mne
    import numpy as np

    from XBrainLab.backend.dataset.recording import Raw

    first, second = (str(tmp_path / subject / "same.fif") for subject in ("a", "b"))
    label = str(tmp_path / "external.tsv")
    state = _state()
    scan = replace(
        _scan(state.next_id("scan")), eeg_files=[first, second], label_carriers=[label]
    )
    events = [{"event_code": "10", "event_count": 3, "file_counts": {first: 3}}]
    if own_code:
        events.append(
            {"event_code": own_code, "event_count": 3, "file_counts": {second: 3}}
        )
    evidence: dict[str, object] = {"candidate_label_events": events}
    if aggregate_only:
        del events[0]["file_counts"]
    else:
        evidence["scanned_files"] = scan.eeg_files
    candidate = replace(
        _candidate(scan, state.next_id("candidate")), internal_event_preview=evidence
    )
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    applied = _applied(state, candidate)
    state.record_applied(applied)
    recording = Raw(
        second,
        mne.io.RawArray(
            np.zeros((1, 50)), mne.create_info(["Cz"], 10, "eeg"), verbose=False
        ),
    )
    recording.set_event(
        np.array([[1, 0, 1], [2, 0, 2], [3, 0, 1]]), {"left": 1, "right": 2}
    )
    plan = LabelImportPlan(
        target_indices=[1],
        label_paths=[label],
        mapping={1: "left", 2: "right"},
        file_mapping={second: label},
        mode=mode,
    )
    state.record_label_import_for_recipe(
        plan=plan,
        target_files=[recording],
        success_count=1,
    )
    recipe = _recipe(state, state.resolve_applied_interpretation())
    assert recipe is not None
    output = tmp_path / "reviewed.json"
    recipe.write_json(str(output))
    reloaded = load_import_recipe(str(output))
    [carrier] = reloaded.label_carrier_plan
    expected_code = own_code if mode == "sequence" else None
    if expected_code:
        assert choices_from_import_recipe(reloaded)["label_carrier_choices"][label][
            "target_event_codes"
        ] == [expected_code]
    assert carrier["selected_target_files"] == [second]
    assert carrier["selected_target_event_codes"] == (
        [expected_code] if expected_code else []
    )
    # Without matching evidence the previously reviewed anchor survives.
    assert carrier["selected_anchor"] == (expected_code or "onset")


@pytest.mark.parametrize(
    ("anchor", "expected"), [("cue_onset", "cue_onset"), ("", "trial order")]
)
def test_applied_sequence_keeps_reviewed_anchor_or_defaults_if_missing(
    anchor, expected
):
    state = _state()
    scan, candidate = _scanned_candidate(state)
    target, carrier = scan.eeg_files[0], scan.label_carriers[0]
    candidate = replace(
        candidate, label_carrier_plan=[{"path": carrier, "selected_anchor": anchor}]
    )
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    state.record_applied(_applied(state, candidate))
    state.record_label_import_for_recipe(
        plan=LabelImportPlan(file_mapping={target: carrier}, mode="sequence"),
        target_files=[_LoadedData(target)],
        success_count=1,
    )
    [row] = state.resolve_applied_interpretation().label_carrier_plan
    assert row["selected_anchor"] == expected


def test_label_import_carrier_plan_indexes_85_alias_aware_targets_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_root = tmp_path / "eeg"
    label_root = tmp_path / "labels"
    alias_root = tmp_path / "aliases"
    eeg_root.mkdir()
    label_root.mkdir()
    alias_root.mkdir()
    target_paths: list[str] = []
    label_paths: list[str] = []
    for index in range(85):
        target_path = eeg_root / f"sub-{index:02d}_eeg.edf"
        label_path = label_root / f"sub-{index:02d}_events.tsv"
        target_path.touch()
        label_path.touch()
        target_paths.append(str(target_path))
        label_paths.append(str(label_path))
    alias_path = alias_root / ".." / "labels" / "sub-00_events.tsv"
    file_mapping = {
        target_path: str(alias_path) if index == 0 else label_paths[index]
        for index, target_path in enumerate(target_paths)
    }
    real_resolve = Path.resolve
    calls = []

    def observed(path, *args, **kwargs):
        calls.append(str(path))
        return real_resolve(path, *args, **kwargs)

    class LabeledRecording(_LoadedData):
        def get_filepath(self):
            return self.filepath

        def get_event_list(self):
            return [(0, 0, 1), (2, 0, 1)], {"left": 1}

    monkeypatch.setattr(Path, "resolve", observed)

    candidate = replace(
        _candidate(_scan("scan"), "candidate"),
        label_carrier_plan=[
            {"path": path, "selected_label_field": "trial_type"} for path in label_paths
        ],
        selected_eeg_files=target_paths,
        label_carriers=label_paths,
    )
    carrier_plan = applied_carriers(
        candidate,
        LabelImportPlan(file_mapping=file_mapping, mode="timestamp"),
        [LabeledRecording(path) for path in target_paths],
        {"left": "left"},
        {},
    )
    assert len(carrier_plan) == 85
    assert [row["selected_target_files"] for row in carrier_plan] == [
        [target_path] for target_path in target_paths
    ]
    assert carrier_plan[0]["selected_target_file"] == target_paths[0]
    assert [row["applied_event_counts_by_target"] for row in carrier_plan] == [
        {target: 2} for target in target_paths
    ]
    assert all(row["value_decisions"]["left"]["count"] == 2 for row in carrier_plan)
    # The first label also has a second spelling through an alias.
    assert len(calls) <= len(target_paths) + len(label_paths) + 1


def test_external_label_recipe_round_trip_preserves_multi_target_pairing_and_events(
    tmp_path: Path,
) -> None:
    state = _state()
    source_path = tmp_path / "source"
    shared_labels = str((source_path / "shared.mat").resolve())
    target_paths = [
        str((source_path / "sub01.gdf").resolve()),
        str((source_path / "sub02.gdf").resolve()),
    ]
    scan = replace(
        _scan(state.next_id("scan")),
        eeg_files=target_paths,
        label_carriers=[shared_labels],
    )
    candidate = replace(
        _candidate(scan, state.next_id("candidate")),
        selected_eeg_files=target_paths,
        label_carriers=[shared_labels],
        label_carrier_plan=[
            {
                "path": shared_labels,
                "selected_label_field": "classlabel",
            }
        ],
    )
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    applied = _applied(state, candidate)
    state.record_applied(applied)
    file_mapping = dict.fromkeys(target_paths, shared_labels)

    record = state.record_label_import_for_recipe(
        plan=LabelImportPlan(
            target_indices=[0, 1],
            label_paths=[shared_labels],
            label_configs={
                shared_labels: {
                    "label_field": "classlabel",
                    "sequence_only": True,
                }
            },
            mapping={1: "left", 2: "right"},
            file_mapping=file_mapping,
            selected_event_names=["769", "770"],
            mode="sequence",
        ),
        target_files=[_LoadedData(path) for path in target_paths],
        success_count=2,
    )

    assert record is not None
    assert record["file_mapping"] == file_mapping
    assert record["selected_event_names"] == ["769", "770"]
    recipe = _recipe(state, state.resolve_applied_interpretation())
    recipe_path = tmp_path / "multi-target-recipe.json"
    recipe.write_json(str(recipe_path))
    reloaded = load_import_recipe(str(recipe_path))

    assert choices_from_import_recipe(reloaded) == choices_from_import_recipe(recipe)
    [carrier] = reloaded.label_carrier_plan
    assert carrier["selected_target_files"] == target_paths
    assert carrier["selected_target_event_codes"] == ["769", "770"]
    carrier_choices = choices_from_import_recipe(reloaded)["label_carrier_choices"][
        shared_labels
    ]
    assert carrier_choices["target_files"] == target_paths
    assert carrier_choices["target_event_codes"] == ["769", "770"]
    pairing = resolve_label_file_pairing(
        reloaded.label_carrier_plan,
        target_paths,
    )
    assert pairing.complete is True
    assert pairing.file_mapping == file_mapping

    audit_only_recipe = replace(
        reloaded,
        label_carrier_plan=[
            {
                "path": shared_labels,
                "selected_label_field": "",
                "selected_target_file": "",
            }
        ],
    )
    audit_choices = choices_from_import_recipe(audit_only_recipe)[
        "label_carrier_choices"
    ][shared_labels]
    assert audit_choices["label_field"] == "classlabel"
    assert audit_choices["target_files"] == target_paths
    assert audit_choices["target_event_codes"] == ["769", "770"]


def test_unreviewed_carrier_cannot_extend_applied_or_pending_state():
    state = _state()
    scan, candidate = _scanned_candidate(state)
    state.record_scan(scan)
    state.record_preview(candidate, _preview(candidate, state.next_id("preview")))
    state.record_validation(candidate.candidate_id, _decision(candidate))
    applied = _applied(state, candidate)
    state.record_applied(applied)
    review = state.current_review()
    target = candidate.selected_eeg_files[0]
    with pytest.raises(PreconditionError, match="reviewed carriers"):
        state.record_label_import_for_recipe(
            plan=LabelImportPlan(file_mapping={target: "other.csv"}, mode="timestamp"),
            target_files=[_LoadedData(target)],
            success_count=1,
        )
    assert state.current_review() == review
    assert state.resolve_applied_interpretation() is applied
    assert not applied.label_imports


def test_partial_label_import_count_cannot_update_recipe_truth() -> None:
    state = _state()
    _, candidate = _scanned_candidate(state)
    applied = _applied(state, candidate)
    recipe = _recipe(state, applied)
    state.record_applied(applied)
    state.record_recipe(recipe, recipe_path=None)
    targets = [
        _LoadedData("/tmp/xbrainlab/source/sub-01_raw.fif"),
        _LoadedData("/tmp/xbrainlab/source/sub-02_raw.fif"),
    ]

    record = state.record_label_import_for_recipe(
        plan=LabelImportPlan(
            label_paths=["/tmp/xbrainlab/source/events.tsv"],
            mapping={"left": "left hand", "right": "right hand"},
            file_mapping={
                target.filepath: "/tmp/xbrainlab/source/events.tsv"
                for target in targets
            },
            mode="sequence",
        ),
        target_files=targets,
        success_count=1,
    )

    assert record is None
    assert state.snapshot().label_import_count == 0
    recipe = state.checkpoint_session_state().recipe
    assert recipe is not None and recipe.label_imports == []


def _apply_embedded_events(state, classes, codes):
    scan = ScanResult(
        scan_id=state.next_id("scan"),
        source_path="/tmp/xbrainlab/source",
        source_kind="file",
        eeg_files=["/tmp/xbrainlab/source/A01T.gdf"],
        label_carriers=[],
    )
    candidate = InterpretationCandidate(
        candidate_id=state.next_id("candidate"),
        scan_id=scan.scan_id,
        source_path=scan.source_path,
        source_kind=scan.source_kind,
        selected_eeg_files=list(scan.eeg_files),
        event_roles={"internal_events": "event role candidates"},
        class_map=classes,
        internal_event_selection={
            "label_event_codes": codes,
            "class_map": dict(classes),
        },
        choices={"label_carrier": "embedded_events"},
    )
    applied = AppliedInterpretation(
        interpretation_id=state.next_id("interpretation"),
        candidate_id=candidate.candidate_id,
        source_path=candidate.source_path,
        source_kind=candidate.source_kind,
        loaded_files=list(candidate.selected_eeg_files),
        validation_decision="safe",
        event_roles=dict(candidate.event_roles),
        class_map=dict(candidate.class_map),
        internal_event_selection=dict(candidate.internal_event_selection),
    )

    state.record_scan(scan)
    state.record_preview(
        candidate,
        InterpretationPreview(
            preview_id=state.next_id("preview"),
            candidate_id=candidate.candidate_id,
            summary="Found 1 EEG file(s).",
            file_count=1,
            label_carrier_count=0,
            event_roles=dict(candidate.event_roles),
            class_map=dict(candidate.class_map),
        ),
    )
    state.record_applied(applied)
    return applied


def test_internal_event_epoch_handoff_keeps_raw_event_codes_with_aliases() -> None:
    state = _state()
    _apply_embedded_events(
        state,
        {"769": "Left hand", "770": "Right hand", "771": "Feet"},
        ["770", "769", "771"],
    )
    handoff = state.snapshot().epoch_handoff

    assert handoff["label_source"] == "internal_events"
    assert handoff["default_epoch_events"] == ["769", "770", "771"]
    assert handoff["event_label_aliases"] == {
        "769": "Left hand",
        "770": "Right hand",
        "771": "Feet",
    }
    assert handoff["epoch_targets"] == [
        {"event": "769", "source": "internal_events", "label": "Left hand"},
        {"event": "770", "source": "internal_events", "label": "Right hand"},
        {"event": "771", "source": "internal_events", "label": "Feet"},
    ]


def test_pending_recipe_review_does_not_replace_active_epoch_handoff() -> None:
    """A pending review must not rewrite truth for already-loaded EEG data."""
    state = _state()
    active_applied = _apply_embedded_events(
        state, {"769": "Left hand", "770": "Right hand"}, ["769", "770"]
    )
    pending_scan, pending_candidate = _scanned_candidate(state)
    pending_preview = _preview(pending_candidate, state.next_id("preview"))
    pending_recipe = _recipe(state, active_applied)
    before = state.session_identity()
    state.record_preview(
        pending_candidate,
        pending_preview,
        scan=pending_scan,
        decision=_decision(pending_candidate),
    )
    state.record_recipe(
        pending_recipe,
        recipe_path="/tmp/xbrainlab/pending.recipe.json",
        reloaded_scan_id=pending_scan.scan_id,
    )

    snapshot = state.snapshot()

    assert not state.session_identity_is_current(before)
    assert snapshot.pending_confirmation is True
    assert snapshot.latest_candidate_id == pending_candidate.candidate_id
    assert snapshot.has_applied_interpretation is True
    assert snapshot.epoch_handoff["source"] == "applied_interpretation"
    assert snapshot.epoch_handoff["ready"] is True
    assert snapshot.epoch_handoff["supervised_ready"] is True
    assert snapshot.epoch_handoff["default_epoch_events"] == ["769", "770"]


@pytest.mark.parametrize(
    ("classes", "counts"),
    [
        pytest.param({"769": "Left hand"}, {}, id="only-one-selected"),
        pytest.param(
            {"769": "Left hand", "770": "Right hand"},
            {"769": 12, "770": 0},
            id="no-trials-for-second",
        ),
    ],
)
def test_internal_event_handoff_requires_two_usable_classes(classes, counts) -> None:
    state = _state()
    selection = {"label_event_codes": list(classes), "class_map": classes}
    if counts:
        selection["label_event_counts"] = counts
    state.record_applied(
        AppliedInterpretation(
            interpretation_id="one-usable",
            candidate_id="candidate",
            source_path="/tmp/xbrainlab/source",
            source_kind="file",
            loaded_files=["/tmp/xbrainlab/source/run.gdf"],
            label_carrier="embedded_events",
            class_map=classes,
            internal_event_selection=selection,
        )
    )
    handoff = state.snapshot().epoch_handoff
    assert handoff["usable_class_labels"] == ["Left hand"]
    assert handoff["supervised_ready"] is False
    assert handoff["supervised_blocker_codes"] == ["insufficient_usable_classes"]


def test_epoch_handoff_compacts_bids_event_evidence() -> None:
    event_rows = [
        {"row": index, "onset": float(index), "value": str(index % 2)}
        for index in range(50)
    ]
    applied = AppliedInterpretation(
        interpretation_id="interpretation-bids",
        candidate_id="candidate-bids",
        source_path="/tmp/xbrainlab/bids",
        source_kind="bids",
        loaded_files=["/tmp/xbrainlab/bids/sub-01_task-test_eeg.set"],
        bids={
            "is_bids": True,
            "event_validation": {
                "runs": [
                    {
                        "file": "/tmp/xbrainlab/bids/sub-01_task-test_eeg.set",
                        "row_evidence": event_rows,
                    }
                ]
            },
        },
    )

    state = _state()
    state.record_applied(applied)
    handoff = state.snapshot().epoch_handoff

    [run] = handoff["bids"]["event_validation"]["runs"]
    assert "row_evidence" not in run
    assert run["row_evidence_count"] == len(event_rows)
