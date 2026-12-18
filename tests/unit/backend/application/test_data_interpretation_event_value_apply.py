from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path

import numpy as np
import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.load_data.interpretation_fixtures import (
    csv_timestamp_plan,
    eeg_signal,
    reviewed_decision,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
)
from XBrainLab.backend.application.data_interpretation_apply import (
    DataInterpretationApplyService,
)
from XBrainLab.backend.application.data_interpretation_state import (
    DataInterpretationSessionState,
)
from XBrainLab.backend.application.epoch_handoff import (
    bids_duration_epoch_evidence,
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

_decision = partial(reviewed_decision, provenance="test")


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
    signals = eeg_signal(16)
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
        raw = Raw(path, eeg_signal(100))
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


def test_apply_and_recipe_preserve_disjoint_run_classes(tmp_path: Path) -> None:
    choices = {}
    expected = {}
    for run, side in enumerate(("left", "right"), start=1):
        stem = f"sub-01_task-mi_run-{run}"
        eeg = tmp_path / f"{stem}_raw.fif"
        eeg_signal(200).save(eeg, verbose=False)
        labels = tmp_path / f"{stem}_events.tsv"
        labels.write_text(
            f"onset\tduration\ttrial_type\n0.5\t0.1\t{side}\n", encoding="utf-8"
        )
        expected[str(eeg)] = {side: f"{side} hand"}
        choices[str(labels)] = {
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "granularity": "trial",
            "value_decisions": class_value_decisions(expected[str(eeg)]),
        }

    recipe = str(tmp_path / "reviewed.json")
    with closing(ApplicationService()) as service:
        review = service.execute(
            ReviewInterpretationCommand(
                source_path=str(tmp_path), choices={"label_carrier_choices": choices}
            )
        )
        assert review.ok, review.message
        applied = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert applied.ok, applied.message
        saved = service.execute(SaveInterpretationRecipeCommand(recipe_path=recipe))
        assert saved.ok, saved.message

    assert applied.state.interpretation.epoch_handoff["run_class_maps"] == expected
    replay = choices_from_import_recipe(load_import_recipe(recipe))
    carriers = replay["label_carrier_choices"]
    assert carriers.keys() == choices.keys()
    for path, fields in carriers.items():
        assert set(fields["value_decisions"]) == set(choices[path]["value_decisions"])


def _timestamp_apply_service(eeg: Path, spec: LabelResourceSpec):
    raw = Raw(str(eeg), eeg_signal(300))
    service = DataInterpretationApplyService(
        [raw],
        data_filepath=lambda item: item.get_filepath(),
        record_label_import=lambda **_kwargs: None,
    )
    resources = admit_label_resources(
        [spec], check_import_resource_preflight([spec.path])
    )
    return raw, service, resources


def test_generic_timestamp_apply_keeps_semantic_annotations_and_class_only_events(
    tmp_path: Path,
) -> None:
    eeg = tmp_path / "subject_raw.fif"
    labels = tmp_path / "subject_labels.csv"
    labels.write_text(
        "onset,label\n0.5,left\n1.0,button\n1.5,bad_segment\n2.0,ignored\n",
        encoding="utf-8",
    )
    plan = csv_timestamp_plan(
        labels,
        eeg,
        decisions={
            "left": _decision("stimulus", True, "Left hand"),
            "button": _decision("response", False),
            "bad_segment": _decision("artifact", False),
            "ignored": _decision("annotation", False, keep_event=False),
        },
        run_class_map={"left": "Left hand"},
    )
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
    raw, service, label_resources = _timestamp_apply_service(
        eeg, LabelResourceSpec(path=str(labels), label_field="label", anchor="onset")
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


@pytest.mark.parametrize(
    "task,rows,class_names,expected_labels",
    [
        pytest.param(
            "cvep",
            "onset\tduration\ttrial_type\tvalue\n0.5\t0.3\t0.0\t1\n1.0\t0.3\t1.0\t2\n",
            {"0.0": "Class 0.0", "1.0": "Class 1.0"},
            None,
            id="numeric-bids",
        ),
        pytest.param(
            "categories",
            "onset\tduration\ttrial_type\n0.5\t0.1\tNone\n1.0\t0.1\t#N/A\n1.5\t0.1\tn/a\n",
            {"None": "None category", "#N/A": "Hash N/A category"},
            ["None", "#N/A", "n/a"],
            id="na-like",
        ),
    ],
)
def test_bids_preview_decisions_apply_through_admitted_pandas_reader(
    tmp_path: Path, task, rows, class_names, expected_labels
):
    eeg = tmp_path / f"sub-1_task-{task}_eeg.fif"
    events = tmp_path / f"sub-1_task-{task}_events.tsv"
    events.write_text(rows, encoding="utf-8")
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
    if expected_labels is None:
        assert observed_values == list(class_names)
    else:
        assert set(observed_values) == set(class_names)
    (reviewed_plan,), _, _ = review_label_carriers(
        [str(events)],
        {
            str(events): {
                **carrier_choices,
                "value_decisions": {
                    value: _decision("stimulus", True, name)
                    for value, name in class_names.items()
                },
            }
        },
    )
    assert reviewed_plan["run_class_map"] == class_names
    reviewed_plan["placement_review"] = {"status": "ready"}
    candidate = InterpretationCandidate(
        candidate_id=f"candidate-{task}",
        scan_id=f"scan-{task}",
        source_path=str(tmp_path),
        source_kind="bids",
        selected_eeg_files=[str(eeg)],
        label_carriers=[str(events)],
        label_carrier_plan=[reviewed_plan],
        class_map=dict(reviewed_plan["run_class_map"]),
    )
    raw, service, label_resources = _timestamp_apply_service(
        eeg,
        LabelResourceSpec(
            path=str(events),
            label_field="trial_type",
            anchor="onset",
            duration_field="duration",
        ),
    )

    if expected_labels is not None:
        loaded_rows = label_resources.load(str(events))
        assert [row["label"] for row in loaded_rows] == expected_labels
    result = service.apply_label_carriers(candidate, label_resources)

    assert result["status"] == "applied"
    assert result["success_count"] == 1
    applied_events, event_id = raw.get_event_list()
    assert applied_events[:, 0].tolist() == [50, 100]
    assert set(event_id) == set(class_names.values())
    assert raw.is_labels_imported() is True


@pytest.mark.parametrize(
    ("duration", "excluded", "unknown"), [(1.5, 20.0, False), (0.0, 2.0, True)]
)
def test_bids_epoch_duration_evidence_counts_only_selected_class_rows(
    duration, excluded, unknown
):
    def row(index, seconds, **decision):
        return {
            "row": index,
            "placement_status": "usable",
            "duration_provenance": "unknown" if seconds is None else "known",
            "raw_duration": seconds,
            "value_decision": decision,
        }

    rows = [row(0, duration, use_as_class=True)]
    if unknown:
        rows.extend(
            [row(1, None, use_as_class=True), row(2, excluded, use_as_class=False)]
        )
    else:
        rows.append(row(1, excluded, use_as_class=False, role="artifact"))

    plan = {"bids_event_review": {"row_evidence": rows}}
    evidence = bids_duration_epoch_evidence(plan)
    assert evidence == {
        "duration_stats": {
            "row_count": 1,
            "value_counts": {"0" if unknown else "1.5": 1},
            "numeric_count": 1,
            "min": duration,
            "max": duration,
        },
        "placement_event_count": 2 if unknown else 1,
        "unknown_duration_count": 1 if unknown else 0,
        "unknown_duration_rows": [1] if unknown else [],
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
