from dataclasses import replace
from pathlib import Path

import mne
import numpy as np
import pytest

from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.application.data_interpretation_state import (
    DataInterpretationSessionState,
)
from XBrainLab.backend.application.label_resource_admission import admit_label_resources
from XBrainLab.backend.application.resource_guard import check_import_resource_preflight
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data.applied import AppliedInterpretation
from XBrainLab.backend.load_data.candidate import (
    InterpretationCandidate,
)
from XBrainLab.backend.load_data.event_values import (
    derive_class_views,
    external_label_decisions,
)
from XBrainLab.backend.load_data.label_carriers import (
    review_label_carriers,
)
from XBrainLab.backend.load_data.label_resource_reader import LabelResourceSpec
from XBrainLab.backend.load_data.metadata import metadata_for_file
from XBrainLab.backend.load_data.recipe import (
    build_import_recipe,
    choices_from_import_recipe,
    load_import_recipe,
)
from XBrainLab.backend.load_data.review import build_interpretation_preview


@pytest.mark.parametrize(
    "reviewed_file, expected",
    [
        ("sub-02/recording.fif", ["0", "02"]),
        ("sub-03/recording.fif", ["0", "0"]),
        ("recording.fif", ["0", "0"]),
    ],
)
def test_apply_metadata_never_crosses_recordings_with_the_same_basename(
    tmp_path: Path, reviewed_file: str, expected: list[str]
) -> None:
    paths = [tmp_path / folder / "recording.fif" for folder in ("sub-01", "sub-02")]
    signals = mne.io.RawArray(
        np.zeros((1, 16)), mne.create_info(["Cz"], 100, "eeg"), verbose=False
    )
    recordings = [Raw(str(path), signals) for path in paths]
    metadata = metadata_for_file(paths[1], tmp_path, "bids")
    metadata = replace(
        metadata,
        file=str(tmp_path / reviewed_file) if "/" in reviewed_file else reviewed_file,
    )
    candidate = InterpretationCandidate(
        candidate_id="candidate-1",
        scan_id="scan-1",
        source_path=str(tmp_path),
        source_kind="bids",
        selected_eeg_files=list(map(str, paths)),
        metadata=[metadata],
    )
    service = DataInterpretationApplyService(
        recordings,
        data_filepath=lambda row: row.get_filepath(),
        record_label_import=lambda **_kwargs: None,
    )
    service.apply_candidate_metadata_to_loaded_data(candidate)
    assert [row.get_subject_name() for row in recordings] == expected


@pytest.mark.parametrize("short_second", [False, True])
def test_per_run_sequence_mapping_applies_as_one_batch(tmp_path, short_second):
    recordings, plans, specs = [], [], []
    for name in ("left", "right"):
        folder = tmp_path / name
        folder.mkdir()
        path = str(folder / "same.fif")
        carrier = folder / "same.csv"
        carrier.write_text("classlabel\n1\n01\n", encoding="utf-8")
        specs.append(
            LabelResourceSpec(
                path=str(carrier), label_field="classlabel", sequence_only=True
            )
        )
        raw = Raw(
            path,
            mne.io.RawArray(
                np.zeros((1, 100)), mne.create_info(["Cz"], 100, "eeg"), verbose=False
            ),
        )
        events = np.array([[10, 0, 7], [20, 0, 7]])
        raw.set_event(
            events[:1] if short_second and name == "right" else events, {name: 7}
        )
        recordings.append(raw)
        other = "right" if name == "left" else "left"
        plans.append(
            {
                "path": str(carrier),
                "format": "CSV",
                "selected_target_file": path,
                "placement_review": {"status": "ready"},
                "time_model": "trial_order",
                "granularity": "trial",
                "selected_label_field": "classlabel",
                "placement_method": "eeg_event",
                "selected_target_event_codes": [name],
                "value_decisions": external_label_decisions({"1": name, "01": other}),
            }
        )
    class_map, mappings = derive_class_views(plans)
    assert class_map == {}
    paths = [spec.path for spec in specs]
    candidate = InterpretationCandidate(
        candidate_id="c",
        scan_id="s",
        source_path=str(tmp_path),
        source_kind="folder",
        selected_eeg_files=list(mappings),
        label_carriers=paths,
        label_carrier_plan=plans,
        class_map=class_map,
    )
    state = DataInterpretationSessionState(data_filepath=Raw.get_filepath)
    state.record_preview(
        candidate,
        build_interpretation_preview(preview_id="preview", candidate=candidate),
    )
    state.record_applied(
        AppliedInterpretation(
            interpretation_id="applied",
            candidate_id=candidate.candidate_id,
            source_path=candidate.source_path,
            source_kind=candidate.source_kind,
            loaded_files=candidate.selected_eeg_files,
            label_carriers=paths,
            label_carrier_plan=plans,
        )
    )
    service = DataInterpretationApplyService(
        recordings,
        data_filepath=Raw.get_filepath,
        record_label_import=state.record_label_import_for_recipe,
    )
    resources = admit_label_resources(specs, check_import_resource_preflight(paths))
    result = service.apply_label_carriers(candidate, resources)
    applied = state.resolve_applied_interpretation()
    if short_second:
        assert result["status"] == "failed"
        assert not applied.label_imports
        for raw, name in zip(recordings, ("left", "right"), strict=True):
            assert not raw.is_labels_imported()
            assert raw.get_event_list()[1] == {name: 7}
    else:
        assert result["status"] == "applied"
        codes = {path: [Path(path).parent.name] for path in paths}
        assert applied.label_imports[0]["label_configs"] == {
            path: {"target_event_codes": values} for path, values in codes.items()
        }
        assert {
            row["path"]: row["selected_target_event_codes"]
            for row in applied.label_carrier_plan
        } == codes
        path = str(tmp_path / "recipe.json")
        build_import_recipe(recipe_id="mixed", applied=applied, warnings=[]).write_json(
            path
        )
        choices = choices_from_import_recipe(load_import_recipe(path))[
            "label_carrier_choices"
        ]
        assert {
            path: row["target_event_codes"] for path, row in choices.items()
        } == codes
        assert {
            path: row["value_decisions"]["1"]["class_name"]
            for path, row in choices.items()
        } == {path: Path(path).parent.name for path in paths}
        for raw, name in zip(recordings, ("left", "right"), strict=True):
            other = "right" if name == "left" else "left"
            assert raw.get_event_list()[1] == {name: 1, other: 2}
            assert raw.get_event_list()[0][:, 0].tolist() == [10, 20]


def test_generic_timestamp_apply_keeps_semantic_annotations_and_class_only_events(
    tmp_path: Path,
) -> None:
    eeg = tmp_path / "subject_raw.fif"
    labels = tmp_path / "subject_labels.csv"
    labels.write_text(
        "onset,label\n0.5,left\n1.0,button\n1.5,bad_segment\n2.0,ignored\n",
        encoding="utf-8",
    )
    plan = {
        "path": str(labels),
        "name": labels.name,
        "format": "CSV",
        "selected_target_file": str(eeg),
        "selected_label_field": "label",
        "selected_anchor": "onset",
        "selected_duration_field": "",
        "time_model": "seconds",
        "placement_method": "time_field",
        "granularity": "event",
        "placement_review": {"status": "ready"},
        "value_decisions": {
            "left": _decision("stimulus", True, "Left hand"),
            "button": _decision("response", False),
            "bad_segment": _decision("artifact", False),
            "ignored": _decision("annotation", False, keep_event=False),
        },
        "run_class_map": {"left": "Left hand"},
    }
    candidate = InterpretationCandidate(
        candidate_id="candidate-1",
        scan_id="scan-1",
        source_path=str(tmp_path),
        source_kind="folder",
        selected_eeg_files=[str(eeg)],
        label_carriers=[str(labels)],
        label_carrier_plan=[plan],
        class_map={"left": "legacy global", "bad_segment": "legacy artifact"},
    )
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    raw = Raw(
        str(eeg),
        mne.io.RawArray(np.zeros((1, 300)), info, verbose=False),
    )
    service = DataInterpretationApplyService(
        [raw],
        data_filepath=lambda item: item.get_filepath(),
        record_label_import=lambda **_kwargs: None,
    )

    label_resources = admit_label_resources(
        [
            LabelResourceSpec(
                path=str(labels),
                label_field="label",
                anchor="onset",
            )
        ],
        check_import_resource_preflight([str(labels)]),
    )

    result = service.apply_label_carriers(candidate, label_resources)

    assert result["status"] == "applied"
    events, event_id = raw.get_event_list()
    assert events[:, 0].tolist() == [50]
    assert event_id == {"Left hand": 1}
    raw_mne = raw.get_mne()
    assert raw_mne is not None
    annotations = raw_mne.annotations
    assert annotations is not None
    assert list(annotations.description) == [
        "Left hand",
        "response/button",
        "BAD_artifact/bad_segment",
    ]
    assert raw.is_labels_imported() is True


def test_numeric_bids_preview_decisions_apply_through_admitted_pandas_reader(
    tmp_path: Path,
) -> None:
    eeg = tmp_path / "sub-1_task-cvep_eeg.fif"
    events = tmp_path / "sub-1_task-cvep_events.tsv"
    events.write_text(
        "onset\tduration\ttrial_type\tvalue\n0.5\t0.3\t0.0\t1\n1.0\t0.3\t1.0\t2\n",
        encoding="utf-8",
    )
    carrier_choices = {
        "label_field": "trial_type",
        "anchor": "onset",
        "duration_field": "duration",
        "time_model": "seconds",
        "placement_method": "interval",
        "granularity": "event",
        "target_file": str(eeg),
    }
    (preview_plan,), _, _ = review_label_carriers(
        [str(events)],
        {str(events): carrier_choices},
    )
    observed_values = list(preview_plan["value_decisions"])
    assert observed_values == ["0.0", "1.0"]
    (reviewed_plan,), _, _ = review_label_carriers(
        [str(events)],
        {
            str(events): {
                **carrier_choices,
                "value_decisions": {
                    value: _decision("stimulus", True, f"Class {value}")
                    for value in observed_values
                },
            }
        },
    )
    assert reviewed_plan["run_class_map"] == {
        "0.0": "Class 0.0",
        "1.0": "Class 1.0",
    }
    reviewed_plan["placement_review"] = {"status": "ready"}
    candidate = InterpretationCandidate(
        candidate_id="candidate-numeric-bids",
        scan_id="scan-numeric-bids",
        source_path=str(tmp_path),
        source_kind="bids",
        selected_eeg_files=[str(eeg)],
        label_carriers=[str(events)],
        label_carrier_plan=[reviewed_plan],
        class_map=dict(reviewed_plan["run_class_map"]),
    )
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    raw = Raw(
        str(eeg),
        mne.io.RawArray(np.zeros((1, 300)), info, verbose=False),
    )
    service = DataInterpretationApplyService(
        [raw],
        data_filepath=lambda item: item.get_filepath(),
        record_label_import=lambda **_kwargs: None,
    )
    label_resources = admit_label_resources(
        [
            LabelResourceSpec(
                path=str(events),
                label_field="trial_type",
                anchor="onset",
                duration_field="duration",
            )
        ],
        check_import_resource_preflight([str(events)]),
    )

    result = service.apply_label_carriers(candidate, label_resources)

    assert result["status"] == "applied"
    assert result["success_count"] == 1
    applied_events, event_id = raw.get_event_list()
    assert applied_events[:, 0].tolist() == [50, 100]
    assert set(event_id) == {f"Class {value}" for value in observed_values}


def test_bids_apply_preserves_na_like_categories_and_excludes_canonical_na(
    tmp_path: Path,
) -> None:
    eeg = tmp_path / "sub-1_task-categories_eeg.fif"
    events = tmp_path / "sub-1_task-categories_events.tsv"
    events.write_text(
        "onset\tduration\ttrial_type\n0.5\t0.1\tNone\n1.0\t0.1\t#N/A\n1.5\t0.1\tn/a\n",
        encoding="utf-8",
    )
    carrier_choices = {
        "label_field": "trial_type",
        "anchor": "onset",
        "duration_field": "duration",
        "time_model": "seconds",
        "placement_method": "interval",
        "granularity": "event",
        "target_file": str(eeg),
    }
    (preview_plan,), _, _ = review_label_carriers(
        [str(events)],
        {str(events): carrier_choices},
    )
    assert set(preview_plan["value_decisions"]) == {"None", "#N/A"}
    (reviewed_plan,), _, _ = review_label_carriers(
        [str(events)],
        {
            str(events): {
                **carrier_choices,
                "value_decisions": {
                    "None": _decision("stimulus", True, "None category"),
                    "#N/A": _decision("stimulus", True, "Hash N/A category"),
                },
            }
        },
    )
    reviewed_plan["placement_review"] = {"status": "ready"}
    candidate = InterpretationCandidate(
        candidate_id="candidate-na-like",
        scan_id="scan-na-like",
        source_path=str(tmp_path),
        source_kind="bids",
        selected_eeg_files=[str(eeg)],
        label_carriers=[str(events)],
        label_carrier_plan=[reviewed_plan],
        class_map=dict(reviewed_plan["run_class_map"]),
    )
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    raw = Raw(
        str(eeg),
        mne.io.RawArray(np.zeros((1, 300)), info, verbose=False),
    )
    service = DataInterpretationApplyService(
        [raw],
        data_filepath=lambda item: item.get_filepath(),
        record_label_import=lambda **_kwargs: None,
    )
    label_resources = admit_label_resources(
        [
            LabelResourceSpec(
                path=str(events),
                label_field="trial_type",
                anchor="onset",
                duration_field="duration",
            )
        ],
        check_import_resource_preflight([str(events)]),
    )

    loaded_rows = label_resources.load(str(events))
    assert [row["label"] for row in loaded_rows] == ["None", "#N/A", "n/a"]

    result = service.apply_label_carriers(candidate, label_resources)

    assert result["status"] == "applied"
    assert result["success_count"] == 1
    applied_events, event_id = raw.get_event_list()
    assert applied_events[:, 0].tolist() == [50, 100]
    assert set(event_id) == {"None category", "Hash N/A category"}
    assert raw.is_labels_imported() is True


def test_bids_epoch_duration_stats_include_only_class_rows() -> None:
    plan = {
        "bids_event_review": {
            "row_evidence": [
                {
                    "row": 0,
                    "placement_status": "usable",
                    "duration_provenance": "known",
                    "raw_duration": 1.5,
                    "value_decision": {"use_as_class": True},
                },
                {
                    "row": 1,
                    "placement_status": "usable",
                    "duration_provenance": "known",
                    "raw_duration": 20.0,
                    "value_decision": {"use_as_class": False, "role": "artifact"},
                },
            ],
        },
    }

    evidence = DataInterpretationApplyService._bids_duration_epoch_evidence(plan)

    assert evidence == {
        "duration_stats": {
            "row_count": 1,
            "value_counts": {"1.5": 1},
            "numeric_count": 1,
            "min": 1.5,
            "max": 1.5,
        },
        "placement_event_count": 1,
        "unknown_duration_count": 0,
        "unknown_duration_rows": [],
    }


def test_bids_epoch_duration_evidence_counts_only_selected_class_rows() -> None:
    plan = {
        "bids_event_review": {
            "row_evidence": [
                {
                    "row": 0,
                    "placement_status": "usable",
                    "duration_provenance": "known",
                    "raw_duration": 0.0,
                    "value_decision": {"use_as_class": True},
                },
                {
                    "row": 1,
                    "placement_status": "usable",
                    "duration_provenance": "unknown",
                    "raw_duration": None,
                    "value_decision": {"use_as_class": True},
                },
                {
                    "row": 2,
                    "placement_status": "usable",
                    "duration_provenance": "known",
                    "raw_duration": 2.0,
                    "value_decision": {"use_as_class": False},
                },
            ],
        },
    }

    evidence = DataInterpretationApplyService._bids_duration_epoch_evidence(plan)

    assert evidence == {
        "duration_stats": {
            "row_count": 1,
            "value_counts": {"0": 1},
            "numeric_count": 1,
            "min": 0.0,
            "max": 0.0,
        },
        "placement_event_count": 2,
        "unknown_duration_count": 1,
        "unknown_duration_rows": [1],
    }


@pytest.mark.parametrize(
    "placement, codes, reason",
    [
        ("eeg_event", ["768"], "admitted bounded reader"),
        ("event_code", ["768"], "No reviewed label carrier"),
        ("eeg_event", [], "Label placement is not ready"),
    ],
)
def test_sequence_label_application_requires_eeg_event_placement_and_target(
    placement, codes, reason
) -> None:
    plan = {
        "format": "MAT labels",
        "placement_review": {"status": "ready"},
        "placement_method": placement,
        "selected_label_field": "classlabel",
        "selected_target_event_codes": codes,
        "time_model": "trial_order",
        "granularity": "trial",
    }
    candidate = InterpretationCandidate(
        candidate_id="candidate",
        scan_id="scan",
        source_path=".",
        source_kind="folder",
        label_carrier_plan=[plan],
        class_map={"1": "Left hand", "2": "Right hand"},
    )
    service = DataInterpretationApplyService(
        [],
        data_filepath=lambda row: row.get_filepath(),
        record_label_import=lambda **_kwargs: None,
    )
    # Only an admissible sequence may reach the reader, never an unresolved target.
    if placement == "eeg_event" and codes:
        with pytest.raises(ValueError, match=reason):
            service.apply_label_carriers(candidate)
    else:
        result = service.apply_label_carriers(candidate)
        assert result["status"] == "failed"
        assert reason in result["reason"]


def _decision(
    role: str,
    use_as_class: bool,
    class_name: str = "",
    *,
    keep_event: bool = True,
) -> dict[str, object]:
    result: dict[str, object] = {
        "role": role,
        "keep_event": keep_event,
        "use_as_class": use_as_class,
        "decision": "resolved",
        "decision_source": "user_choice",
        "provenance": "test",
        "suggested_name": class_name or role,
        "count": 1,
    }
    if use_as_class:
        result["class_name"] = class_name
    return result
