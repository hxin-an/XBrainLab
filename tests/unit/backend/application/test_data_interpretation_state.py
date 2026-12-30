"""Session lifetime, checkpoint isolation and epoch handoff."""

from __future__ import annotations

import gc
import weakref
from dataclasses import replace
from functools import partial

import pytest

from tests.unit.backend.application.interpretation_state_fixtures import (
    _applied,
    _apply_review,
    _decision,
    _preview,
    _recipe,
    _record_review,
    _scan,
    _scanned_candidate,
    _state,
)
from tests.unit.backend.load_data.interpretation_fixtures import reviewed_decision
from XBrainLab.backend.application.commands import (
    RemoveFilesCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.data_interpretation_state import (
    StagedInterpretationSessionState,
)
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)
from XBrainLab.backend.load_data.recipe import (
    load_import_recipe,
)
from XBrainLab.backend.load_data.scan import ScanResult


def test_staged_session_state_transfers_once() -> None:
    state = _state()
    staged = StagedInterpretationSessionState(state.checkpoint_session_state())

    assert staged.take().scans == {}
    with pytest.raises(RuntimeError, match="already transferred"):
        staged.take()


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
    _record_review(state, scan, candidate)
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
    _record_review(state, scan, candidate)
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
    preview.metadata_preview.append({"file": "sub-01_raw.fif"})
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
    staged = state.stage_session_state().take()
    assert not state.session_identity_is_current(source_identity)
    published = _state()
    published.publish_staged_session_state(staged)

    assert staged.scans == {scan.scan_id: scan}
    assert state.snapshot().has_scan_result is False
    assert published.resolve_scan(None) is scan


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
    return _apply_review(state, scan, candidate)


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


@pytest.mark.parametrize("remove", [True, False])
def test_edited_runs_cannot_supply_a_missing_class_through_an_alias(remove):
    state = _state()
    scan, candidate = _scanned_candidate(state)
    files = ["a.fif", "b.fif"]
    t2_counts = {"b.fif": 3}
    if remove:
        files.append("c.fif")
        t2_counts["c.fif"] = 4
    labels = {"T1": "left", "T2": "right"}
    candidate = replace(
        candidate,
        selected_eeg_files=files,
        label_carriers=[],
        label_carrier_plan=[],
        class_map=labels,
        internal_event_selection={"label_event_codes": list(labels)},
        internal_event_preview={
            "candidate_label_events": [
                {"event_code": "T1", "file_counts": {"a.fif": 2}},
                {"event_code": "T2", "file_counts": t2_counts},
            ]
        },
        run_event_mappings={"b.fif": {"T1": "right", "T2": "left"}},
    )
    _apply_review(state, scan, candidate)
    if remove:
        assert state.snapshot().epoch_handoff["ready"]
        state.invalidate_for_legacy_raw_mutation(RemoveFilesCommand(indices=[2]))
    else:
        state.invalidate_for_legacy_raw_mutation(
            UpdateMetadataCommand(index=0, subject="new")
        )
    handoff = state.snapshot().epoch_handoff
    assert handoff["usable_class_labels"] == ["left"]
    assert not handoff["ready"]
    assert handoff["supervised_blocker_codes"] == ["insufficient_usable_classes"]


@pytest.mark.parametrize("complete", [True, False])
def test_shared_table_only_covers_its_remaining_recordings(complete):
    state = _state()
    scan, candidate = _scanned_candidate(state)
    files = ["a.fif", "b.fif", "c.fif"]
    plan = {
        "path": "events.tsv",
        "selected_target_files": files if complete else files[:2],
        "value_decisions": {
            "L": reviewed_decision("stimulus", True, "left"),
            "R": reviewed_decision("stimulus", True, "right"),
        },
        "placement_method": "interval",
    }
    candidate = replace(candidate, selected_eeg_files=files, label_carrier_plan=[plan])
    _record_review(state, scan, candidate)
    state.record_applied(
        replace(_applied(state, candidate), label_imports=[{"target_files": files}])
    )
    state.invalidate_for_legacy_raw_mutation(RemoveFilesCommand(indices=[1]))
    handoff = state.snapshot().epoch_handoff
    if not complete:
        assert handoff == {}
        return
    assert handoff["ready"]
    assert "label_imports" not in handoff
    assert handoff["label_carrier_plan"][0]["selected_target_files"] == [
        "a.fif",
        "c.fif",
    ]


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
