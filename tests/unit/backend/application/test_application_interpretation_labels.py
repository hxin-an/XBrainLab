"""External label placement, pairing and annotation outcomes."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import mne
import numpy as np
import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.application.application_test_support import (
    _patch_internal_events,
    _recording_service,
    mixed_placement_sources,
    trial_order_label_choice,
)
from tests.unit.backend.application.interpretation_test_support import (
    _apply_preview,
    _sample_preview,
    _source,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from tests.unit.backend.load_data.interpretation_fixtures import eeg_with_triggers
from tests.unit.backend.recording_fixtures import stub_internal_event_counts
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    ErrorType,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.dataset.recording import Raw


def _raw_with_event_codes(filepath: Path, event_codes: list[int]) -> Raw:
    """Build a real Raw wrapper with deterministic reviewed EEG triggers."""
    raw = _minimal_raw(filepath)
    events = np.asarray(
        [[index * 100, 0, code] for index, code in enumerate(event_codes)],
        dtype=int,
    )
    raw.set_event(
        events,
        {str(code): code for code in dict.fromkeys(event_codes)},
    )
    return raw


def _sequence_preview(*paths: Path, target: Path | None = None):
    return PreviewInterpretationCommand(
        choices={
            "label_carrier_choices": {
                str(path): {
                    **({"target_file": str(target)} if target is not None else {}),
                    **trial_order_label_choice(),
                    "value_decisions": class_value_decisions(
                        {"1": "left hand", "2": "right hand"}
                    ),
                }
                for path in paths
            }
        }
    )


def test_data_interpretation_label_carrier_choices_flow_into_recipe(tmp_path):
    from scipy.io import savemat

    source_dir, eeg_path = _source(tmp_path, "gdf_with_mat_labels")
    label_path = source_dir / "A01T.mat"
    savemat(
        label_path,
        {
            "classlabel": [1, 2, 1, 2],
            "cue_onset": [100, 200, 300, 400],
            "artifact_flag": [0, 0, 1, 0],
        },
    )
    recipe_path = tmp_path / "mat_label_recipe.json"
    raw = _minimal_raw(eeg_path)
    service, _ = _recording_service(raw)

    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    initial_preview = service.execute(PreviewInterpretationCommand())
    reviewed_preview = service.execute(
        _sample_preview(
            label_path,
            role="class cue labels",
            event_roles={"cue_onset": "trial anchor"},
        ),
    )
    assert service.execute(ValidateInterpretationCommand()).ok
    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))
    save_result = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    initial_carriers = initial_preview.diagnostics["preview"]["label_carrier_preview"]
    assert initial_carriers[0]["format"] == "MAT"
    assert "classlabel" in initial_carriers[0]["label_candidates"]
    assert "cue_onset" in initial_carriers[0]["anchor_candidates"]

    reviewed_carrier = reviewed_preview.diagnostics["preview"]["label_carrier_preview"][
        0
    ]
    assert reviewed_carrier["selected_label_field"] == "classlabel"
    assert reviewed_carrier["selected_anchor"] == "cue_onset"
    assert reviewed_carrier["time_model"] == "sample_index"
    assert reviewed_carrier["granularity"] == "trial"
    assert reviewed_carrier["role"] == "class cue labels"

    applied = apply_result.diagnostics["applied_interpretation"]
    recipe = save_result.diagnostics["recipe"]
    assert recipe["label_carrier_plan"][0]["path"] == str(label_path)
    for projection in (applied, recipe):
        [carrier] = projection["label_carrier_plan"]
        assert carrier["selected_label_field"] == "classlabel"
        assert carrier["selected_anchor"] == "cue_onset"
        assert carrier["role"] == "class cue labels"
        assert projection["event_roles"]["cue_onset"] == "trial anchor"
    assert "choices:label_carriers" in recipe["recipe_trace"]
    assert "choices:event_roles" in recipe["recipe_trace"]


def _assert_annotations(raw, onsets, durations, names):
    mne_raw = raw.get_mne()
    assert mne_raw is not None
    annotations = mne_raw.annotations
    assert annotations is not None
    np.testing.assert_allclose(annotations.onset, onsets)
    np.testing.assert_allclose(annotations.duration, durations)
    assert list(annotations.description) == names


@pytest.mark.parametrize(
    "sample_index", [False, True], ids=["seconds-tsv", "samples-csv"]
)
def test_timestamp_labels_align_samples_seconds_and_durations(tmp_path, sample_index):
    if sample_index:
        path = tmp_path / "A01T_events.csv"
        path.write_text(
            "sample,duration,label\n128,64,left\n256,64,right\n", encoding="utf-8"
        )
        placement = {
            "label_field": "label",
            "anchor": "sample",
            "duration_field": "duration",
            "placement_method": "time_field",
            "time_model": "sample_index",
            "sample_index_base": "zero_based",
            "sample_index_origin": "recording_relative",
        }
        sfreq, samples, onsets, duration = 128.0, (128, 256), (1.0, 2.0), 0.5
    else:
        path = tmp_path / "events.tsv"
        path.write_text(
            "onset\tduration\ttrial_type\n0.5\t0.1\tleft\n1.5\t0.1\tright\n",
            encoding="utf-8",
        )
        placement = {
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
        }
        sfreq, samples, onsets, duration = 100.0, (50, 150), (0.5, 1.5), 0.1

    eeg = tmp_path / "sub-01_task-mi_raw.fif"
    _minimal_raw(eeg, sfreq=sfreq).get_mne().save(eeg, verbose=False)
    placement["granularity"] = "trial"
    placement["value_decisions"] = class_value_decisions(
        {"left": "left hand", "right": "right hand"}
    )
    preview = PreviewInterpretationCommand(
        choices={"label_carrier_choices": {str(path): placement}}
    )
    with closing(ApplicationService()) as service:
        applied = _apply_preview(service, tmp_path, preview)
        assert applied.ok, applied.message
        [raw] = service.study.data_manager.loaded_data_list
        events, event_id = raw.get_event_list()
        np.testing.assert_array_equal(events, [[samples[0], 0, 1], [samples[1], 0, 2]])
        assert event_id == {"left hand": 1, "right hand": 2}
        _assert_annotations(
            raw, onsets, [duration, duration], ["left hand", "right hand"]
        )
        assert raw.is_labels_imported()
    assert applied.diagnostics["label_apply"]["status"] == "applied"
    assert applied.state.interpretation.label_import_count == 1
    assert applied.state.interpretation.label_imports[0]["mode"] == "timestamp"
    assert (
        "label_import:timestamp:1"
        in applied.diagnostics["applied_interpretation"]["recipe_trace"]
    )


@pytest.mark.parametrize("carrier", ["csv", "tsv", "mat", "mat-with-distractors"])
def test_sequence_import_pairs_only_selected_trial_codes(
    tmp_path, monkeypatch, carrier
):
    source_dir, eeg_path = _source(tmp_path, "sequence")
    if carrier in {"csv", "tsv"}:
        path = source_dir / f"A01T_events.{carrier}"
        delimiter = "," if carrier == "csv" else "\t"
        path.write_text(
            "onset,duration,classlabel\n0.5,0.1,1\n1.5,0.1,2\n".replace(",", delimiter),
            encoding="utf-8",
        )
        codes = [768, 768]
        _patch_internal_events(
            monkeypatch,
            {"A01T.gdf": {"768": {"count": 2, "description": "trial start"}}},
        )
    else:
        from scipy.io import savemat

        path = source_dir / "A01T.mat"
        if carrier == "mat":
            codes = [768] * 4
            _patch_internal_events(
                monkeypatch, {"A01T.gdf": {"768": {"count": 4, "description": "768"}}}
            )
        else:
            codes = [768, 768, 769, 770]
            stub_internal_event_counts(monkeypatch, {"768": 2, "769": 1, "770": 1})
        savemat(
            path, {"classlabel": np.array([1, 2, 1, 2] if carrier == "mat" else [1, 2])}
        )
    service, _ = _recording_service(_raw_with_event_codes(eeg_path, codes))
    result = _apply_preview(service, source_dir, _sequence_preview(path))
    assert result.ok is True
    assert result.diagnostics["label_apply"]["status"] == "applied"
    assert result.diagnostics["label_apply"]["mode"] == "sequence"
    [record] = result.state.interpretation.label_imports
    assert record["mode"] == "sequence"
    assert record["selected_event_names"] == ["768"]
    assert (
        "label_import:sequence:1"
        in result.diagnostics["applied_interpretation"]["recipe_trace"]
    )


def test_apply_interpretation_applies_reviewed_timestamp_label_carriers_by_stem(
    tmp_path,
):
    source_dir = tmp_path / "reviewed_bids_multi_events"
    source_dir.mkdir()
    choices = {}
    paths = []
    for run, onset, side in [(1, 0.5, "left"), (2, 1.5, "right")]:
        stem = f"sub-01_task-mi_run-{run}"
        eeg = source_dir / f"{stem}_raw.fif"
        events = source_dir / f"{stem}_events.tsv"
        _minimal_raw(eeg).get_mne().save(eeg, verbose=False)
        events.write_text(
            f"onset\tduration\ttrial_type\n{onset}\t0.1\t{side}\n", encoding="utf-8"
        )
        choices[str(events)] = {
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "granularity": "trial",
            "value_decisions": class_value_decisions({side: f"{side} hand"}),
        }
        paths.append(str(eeg))
    service = ApplicationService()
    preview = PreviewInterpretationCommand(choices={"label_carrier_choices": choices})
    result = _apply_preview(service, source_dir, preview)
    assert result.ok is True
    assert result.diagnostics["label_apply"]["status"] == "applied"
    assert result.diagnostics["label_apply"]["success_count"] == 2
    for raw, sample, name in zip(
        service.study.data_manager.loaded_data_list,
        [50, 150],
        ["left hand", "right hand"],
        strict=True,
    ):
        events, event_id = raw.get_event_list()
        np.testing.assert_array_equal(events, [[sample, 0, 1]])
        assert event_id == {name: 1}
        assert raw.is_labels_imported() is True
    assert result.state.interpretation.label_import_count == 1
    assert result.state.interpretation.label_imports[0]["file_mapping"] == dict(
        zip(paths, choices, strict=True)
    )


def _assert_incomplete_pairing(source_dir, preview):
    service, load = _recording_service()

    apply_result = _apply_preview(service, source_dir, preview)

    assert apply_result.failed is True
    assert apply_result.error_type == ErrorType.PRECONDITION
    assert "Label carrier pairing is incomplete" in apply_result.message
    assert load == []
    assert apply_result.state.interpretation.has_applied_interpretation is False
    return apply_result.message


@pytest.mark.parametrize("manual", [False, True], ids=["ambiguous", "partial"])
def test_apply_blocks_incomplete_timestamp_label_pairing(tmp_path, manual):
    source_dir = tmp_path / "ambiguous_multi_events"
    source_dir.mkdir()
    eeg_1 = source_dir / "sub-01_task-mi_run-1_raw.fif"
    eeg_2 = source_dir / "sub-01_task-mi_run-2_raw.fif"
    events = source_dir / "events.tsv"
    eeg_1.write_bytes(b"not loaded during scan")
    eeg_2.write_bytes(b"not loaded during scan")
    events.write_text("onset\ttrial_type\n0.5\tleft\n", encoding="utf-8")
    preview = PreviewInterpretationCommand(
        choices={
            "label_carrier_choices": {
                str(events): {
                    **({"target_file": eeg_2.name} if manual else {}),
                    "label_field": "trial_type",
                    "anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                },
            },
            "class_map": {"left": "left hand"},
        },
    )
    message = _assert_incomplete_pairing(source_dir, preview)
    if manual:
        assert "task-mi_run-1_raw.fif" in message
        assert "sub-01" not in message
        assert "[SUBJECT_REF:" in message


def test_apply_interpretation_blocks_mixed_label_placement_modes(
    tmp_path,
    monkeypatch,
):
    eeg_path, second_eeg_path, choices = mixed_placement_sources(tmp_path, monkeypatch)
    source_dir = eeg_path.parent
    sentinel_path = tmp_path / "existing_interpretation.fif"
    sentinel_path.write_bytes(b"existing reviewed EEG identity")
    sentinel_raw = _minimal_raw(sentinel_path)
    raw = _raw_with_event_codes(eeg_path, [768, 768])
    second_raw = _minimal_raw(second_eeg_path)
    service, load_raw = _recording_service(
        {
            str(sentinel_path): sentinel_raw,
            str(eeg_path): raw,
            str(second_eeg_path): second_raw,
        },
    )

    baseline = _apply_preview(
        service,
        sentinel_path,
        PreviewInterpretationCommand(
            choices={"selected_eeg_files": [str(sentinel_path)], "skip_labels": True}
        ),
    )
    assert baseline.ok
    source_identity_before = dict(
        sentinel_raw.runtime_details["source_content_identity"]
    )

    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    service.execute(PreviewInterpretationCommand(choices=choices))
    assert service.execute(ValidateInterpretationCommand()).ok
    state_before = service.get_state()
    loaded_before = service.study.data_manager.loaded_data_list
    applied_before = service.interpretation.state.resolve_applied_interpretation()
    assert loaded_before == [sentinel_raw]
    assert state_before.interpretation.has_applied_interpretation is True
    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))
    state_after = service.get_state()
    loaded_after = service.study.data_manager.loaded_data_list
    applied_after = service.interpretation.state.resolve_applied_interpretation()

    assert apply_result.failed is True
    assert apply_result.error_type == ErrorType.VALIDATION
    assert apply_result.diagnostics["label_apply"]["status"] == "failed"
    assert apply_result.diagnostics["state_preserved"] is True
    assert "mixed placement modes" in apply_result.diagnostics["label_apply"]["reason"]
    assert apply_result.state.raw == state_before.raw
    assert apply_result.state.interpretation == state_before.interpretation
    assert state_after.raw == state_before.raw
    assert state_after.interpretation == state_before.interpretation
    assert loaded_after is loaded_before
    assert loaded_after == [sentinel_raw]
    assert loaded_after[0] is sentinel_raw
    assert applied_after is applied_before
    assert sentinel_raw.runtime_details["source_content_identity"] == (
        source_identity_before
    )
    assert len(load_raw) == 3


def test_apply_interpretation_blocks_sequence_label_apply_count_mismatch(
    tmp_path,
    monkeypatch,
):
    from scipy.io import savemat

    source_dir = tmp_path
    _write_trials(source_dir / "A01T_raw.fif")
    label_path = source_dir / "A01T.mat"
    savemat(label_path, {"classlabel": np.array([1, 2])})
    service = ApplicationService()
    monkeypatch.setattr(
        "XBrainLab.backend.load_data.label_import.LabelImportService.apply_labels_batch_checked",
        lambda *_args: 0,
    )

    apply_result = _apply_preview(
        service,
        source_dir,
        PreviewInterpretationCommand(
            choices={
                "label_carrier_choices": {str(label_path): trial_order_label_choice()},
                "class_map": {"1": "Left hand", "2": "Right hand"},
            },
        ),
    )

    assert apply_result.failed is True
    assert apply_result.error_type == ErrorType.VALIDATION
    assert apply_result.diagnostics["label_apply"]["status"] == "failed"
    assert apply_result.diagnostics["state_preserved"] is True
    assert "Applied labels to 0/1" in apply_result.diagnostics["label_apply"]["reason"]
    assert apply_result.state.interpretation.has_applied_interpretation is False


def test_apply_interpretation_applies_reviewed_mat_sample_anchor_label_carrier(
    tmp_path,
):
    from scipy.io import savemat

    source_dir, eeg_path = _source(tmp_path, "reviewed_mat_sample_anchor")
    label_path = source_dir / "A01T.mat"
    savemat(
        label_path,
        {
            "classlabel": np.array([1, 2, 1]),
            "cue_onset": np.array([100, 250, 400]),
            "cue_duration": np.array([50, 75, 25]),
        },
    )
    raw = _minimal_raw(eeg_path)
    service, _ = _recording_service(raw)

    apply_result = _apply_preview(
        service, source_dir, _sample_preview(label_path, duration_field="cue_duration")
    )

    assert apply_result.ok is True
    assert apply_result.diagnostics["label_apply"]["status"] == "applied"
    assert apply_result.diagnostics["label_apply"]["mode"] == "anchored"
    events, event_id = raw.get_event_list()
    np.testing.assert_array_equal(
        events,
        np.array([[100, 0, 1], [250, 0, 2], [400, 0, 1]]),
    )
    assert event_id == {"left hand": 1, "right hand": 2}
    _assert_annotations(
        raw,
        [1.0, 2.5, 4.0],
        [0.5, 0.75, 0.25],
        ["left hand", "right hand", "left hand"],
    )
    assert apply_result.state.interpretation.label_imports[0]["mode"] == "anchored"
    assert (
        "label_import:anchored:1"
        in apply_result.diagnostics["applied_interpretation"]["recipe_trace"]
    )


def _trial_preview(path, **placement):
    fields = {
        "time_model": "seconds",
        "granularity": "trial",
        "value_decisions": class_value_decisions(
            {"left": "Left hand", "right": "Right hand"}
        ),
        **placement,
    }
    return PreviewInterpretationCommand(
        choices={"label_carrier_choices": {str(path): fields}}
    )


@pytest.mark.parametrize("filename", ["events.tsv", "codebook.tsv"])
def test_apply_interpretation_applies_reviewed_event_code_label_carrier(
    tmp_path, filename
):
    # MNE assigns numeric IDs independently of the reviewed marker descriptions.
    # Matching stim codes occur at different samples and must not replace annotations.
    signal = eeg_with_triggers(800, {50: 1, 150: 10, 250: 2})
    signal.set_annotations(
        mne.Annotations(
            [1, 2, 3, 4, 5, 6, 7], 0, ["0", "1", "10", "2", "1e2", "10", "100.0"]
        )
    )
    signal.save(tmp_path / "session_raw.fif", verbose=False)
    label_path = tmp_path / filename
    label_path.write_text(
        "event_code\tcondition\n0\tleft\n1\tright\n10\tleft\n2\tright\n1e2\tright\n",
        encoding="utf-8",
    )
    # The file's default time model must not override event-code placement.
    fields = {
        "label_field": "condition",
        "anchor": "event_code",
        "placement_method": "event_code",
        "value_decisions": class_value_decisions(
            {"left": "Left hand", "right": "Right hand"}
        ),
    }
    preview = PreviewInterpretationCommand(
        choices={"label_carrier_choices": {str(label_path): fields}}
    )
    with closing(ApplicationService()) as service:
        apply_result = _apply_preview(service, tmp_path, preview)
        assert apply_result.ok, apply_result.message
        [raw] = service.study.preprocessed_data_list
        assert raw.is_labels_imported()
        events, event_id = raw.get_event_list()

    assert apply_result.diagnostics["label_apply"]["mode"] == "event_code"
    # The marker "1e2" is distinct from the unreviewed marker "100.0".
    np.testing.assert_array_equal(
        events,
        [
            [100, 0, 1],
            [200, 0, 2],
            [300, 0, 1],
            [400, 0, 2],
            [500, 0, 2],
            [600, 0, 1],
        ],
    )
    assert event_id == {"Left hand": 1, "Right hand": 2}
    assert apply_result.state.interpretation.label_imports[0]["mode"] == "event_code"


def test_apply_interpretation_honors_interval_end_field(
    tmp_path,
):
    eeg_path = tmp_path / "session_raw.fif"
    _minimal_raw(eeg_path).get_mne().save(eeg_path, verbose=False)
    label_path = tmp_path / "events.tsv"
    label_path.write_text(
        "onset\tend\tlabel\n0.1\t0.6\tleft\n1.0\t1.4\tright\n",
        encoding="utf-8",
    )
    service = ApplicationService()
    scan_result = service.execute(ScanSourceCommand(source_path=str(tmp_path)))
    preview = _trial_preview(
        label_path,
        label_field="label",
        anchor="onset",
        duration_field="end",
        placement_method="interval",
    )
    assert service.execute(preview).ok
    assert service.execute(ValidateInterpretationCommand()).ok
    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert scan_result.diagnostics["scan_result"]["source_kind"] == "folder"
    assert apply_result.ok, apply_result.message
    [raw] = service.study.data_manager.loaded_data_list
    events, event_id = raw.get_event_list()
    np.testing.assert_array_equal(
        events,
        np.array([[10, 0, 1], [100, 0, 2]]),
    )
    assert event_id == {"Left hand": 1, "Right hand": 2}
    _assert_annotations(raw, [0.1, 1.0], [0.5, 0.4], ["Left hand", "Right hand"])
    epoch_hint = raw.get_runtime_detail("data_interpretation_epoch_hint")
    assert isinstance(epoch_hint, dict)
    assert epoch_hint["source"] == "Loaded label file"
    assert epoch_hint["placement_method"] == "interval"
    assert epoch_hint["label_field"] == "label"
    assert epoch_hint["time_field"] == "onset"
    assert epoch_hint["duration_field"] == "end"
    assert epoch_hint["time_model"] == "seconds"
    assert epoch_hint["class_map"] == {"left": "Left hand", "right": "Right hand"}
    assert epoch_hint["recommended_events"] == ["Left hand", "Right hand"]
    assert epoch_hint["duration_stats"] == {
        "max": 0.5,
        "min": 0.4,
        "numeric_count": 2,
        "row_count": 2,
        "value_counts": {"0.4": 1, "0.5": 1},
    }


def _write_trials(path: Path) -> None:
    _write_reviewed_epoch_fixture(
        path,
        event_rows=np.array([[100, 0, 768], [200, 0, 768]]),
        event_desc={768: "768"},
    )


@pytest.fixture
def sequence_recordings(tmp_path):
    paths = tmp_path / "A01T_raw.fif", tmp_path / "B01T_raw.fif"
    for path in paths:
        _write_trials(path)
    return paths


def test_apply_interpretation_applies_reviewed_sequence_label_carriers_by_stem(
    sequence_recordings,
):
    from scipy.io import savemat

    eeg_1, eeg_2 = sequence_recordings
    source_dir = eeg_1.parent
    label_1, label_2 = eeg_1.with_suffix(".mat"), eeg_2.with_suffix(".mat")
    savemat(label_1, {"classlabel": np.array([1, 2])})
    savemat(label_2, {"classlabel": np.array([2, 1])})
    service = ApplicationService()
    apply_result = _apply_preview(
        service, source_dir, _sequence_preview(label_1, label_2)
    )

    assert apply_result.ok is True
    assert apply_result.diagnostics["label_apply"]["status"] == "applied"
    assert apply_result.diagnostics["label_apply"]["success_count"] == 2
    for recording, expected in zip(
        service.study.data_manager.loaded_data_list,
        [("left hand", "right hand"), ("right hand", "left hand")],
        strict=True,
    ):
        events, ids = recording.get_event_list()
        np.testing.assert_array_equal(events[:, 0], [100, 200])
        np.testing.assert_array_equal(events[:, 2], [ids[name] for name in expected])
        assert list(recording.get_mne().annotations.description) == ["768", "768"]
    assert apply_result.state.interpretation.label_imports[0]["file_mapping"] == {
        str(eeg_1): str(label_1),
        str(eeg_2): str(label_2),
    }


@pytest.mark.parametrize("manual", [False, True], ids=["ambiguous", "partial"])
def test_apply_blocks_incomplete_sequence_label_pairing(sequence_recordings, manual):
    from scipy.io import savemat

    eeg_1, eeg_2 = sequence_recordings
    source_dir = eeg_1.parent
    labels = source_dir / "labels.mat"
    savemat(labels, {"classlabel": np.array([1, 2] if manual else [1, 2, 1, 2])})
    preview = _sequence_preview(labels, target=eeg_1 if manual else None)
    message = _assert_incomplete_pairing(source_dir, preview)
    if manual:
        assert eeg_2.name in message


@pytest.mark.parametrize(
    ("field", "role", "overrides", "expected"),
    [
        ("labels", "ignored markers", {}, {}),
        ("label", "class cue labels", {}, {"left": 1, "right": 2}),
        ("labels", "ignored markers", {"left": "Left hand"}, {"Left hand": 1}),
    ],
    ids=["ignore", "singular-label", "override-ignore"],
)
def test_csv_carrier_role_controls_default_classes(
    tmp_path, field, role, overrides, expected
):
    eeg = tmp_path / "sub-01_task-mi_raw.fif"
    _minimal_raw(eeg).get_mne().save(eeg, verbose=False)
    path = tmp_path / "sub-01_task-mi_labels.csv"
    path.write_text(
        f"onset,trial_type,{field}\n0.5,,left\n1.5,,right\n", encoding="utf-8"
    )
    placement = {
        "label_field": field,
        "role": role,
        "anchor": "onset",
        "time_model": "seconds",
        "granularity": "trial",
    }
    if overrides:
        placement["value_decisions"] = class_value_decisions(overrides)
    with closing(ApplicationService()) as service:
        assert service.execute(ScanSourceCommand(source_path=str(tmp_path))).ok
        assert service.execute(PreviewInterpretationCommand()).ok
        refreshed = service.execute(
            PreviewInterpretationCommand(
                choices={"label_carrier_choices": {str(path): placement}}
            )
        )
        assert refreshed.ok, refreshed.message
        [carrier] = refreshed.diagnostics["preview"]["label_carrier_preview"]
        assert carrier["label_value_counts"] == {"left": 1, "right": 1}
        for value in ("left", "right"):
            decision = carrier["value_decisions"][value]
            assert decision["keep_event"] is True
            assert decision["use_as_class"] is (overrides.get(value, value) in expected)
        validated = service.execute(ValidateInterpretationCommand())
        assert validated.ok, validated.message
        applied = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert applied.ok, applied.message
        recipe = str(tmp_path / "reviewed.json")
        assert service.execute(SaveInterpretationRecipeCommand(recipe)).ok
        with closing(ApplicationService()) as replay:
            assert replay.execute(ReloadInterpretationRecipeCommand(recipe)).ok
            assert replay.execute(ValidateInterpretationCommand()).ok
            assert replay.execute(ApplyInterpretationCommand(confirmed=True)).ok
            for imported in (service, replay):
                [raw] = imported.study.preprocessed_data_list
                assert raw.get_event_list()[1] == expected
                if not expected:
                    _assert_annotations(
                        raw, [0.5, 1.5], [0, 0], ["annotation/left", "annotation/right"]
                    )
                    assert not imported.execute(CreateEpochCommand(0, 0.2)).ok
                    assert imported.study.epoch_data is None
