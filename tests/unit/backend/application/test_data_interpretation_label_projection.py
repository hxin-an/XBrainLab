"""Post-load label changes, target identity and saved recipe projections."""

from __future__ import annotations

import gc
import weakref
from dataclasses import replace
from pathlib import Path

import pytest

from tests.unit.backend.application.interpretation_state_fixtures import (
    _applied,
    _candidate,
    _decision,
    _recipe,
    _record_review,
    _scan,
    _scanned_candidate,
    _state,
)
from XBrainLab.backend.application.applied_label_projection import applied_carriers
from XBrainLab.backend.application.commands import LabelImportPlan
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.load_data.pairing import (
    resolve_label_file_pairing,
)
from XBrainLab.backend.load_data.public_projection import (
    project_label_carrier_plan,
)
from XBrainLab.backend.load_data.recipe import (
    choices_from_import_recipe,
    load_import_recipe,
)
from XBrainLab.backend.load_data.review import (
    InterpretationPreview,
    ValidationDecision,
)


class _LoadedData:
    def __init__(self, filepath: str) -> None:
        self.filepath = filepath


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
    _record_review(state, scan, new_candidate)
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
    _record_review(state, pending_scan, pending)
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


def test_apply_does_not_overwrite_saved_recipe_with_matching_session_local_id(
    tmp_path: Path,
) -> None:
    state = _state()
    scan, candidate = _scanned_candidate(state)
    _record_review(state, scan, candidate)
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
    import numpy as np

    from tests.unit.backend.application.preprocess_test_support import _minimal_raw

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
    _record_review(state, scan, candidate)
    applied = _applied(state, candidate)
    state.record_applied(applied)
    recording = _minimal_raw(Path(second), sfreq=10)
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
    _record_review(state, scan, candidate)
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
    _record_review(state, scan, candidate)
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
    _record_review(state, scan, candidate)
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
