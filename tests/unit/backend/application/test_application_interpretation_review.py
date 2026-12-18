"""Review commands, metadata, admission and recipe replay in the application."""

from __future__ import annotations

import numpy as np

from tests.unit.backend.application.application_test_support import (
    _recording_service,
    _review_rest_recording,
    _use_test_raw_factory,
)
from tests.unit.backend.application.interpretation_test_support import (
    _apply_preview,
    _sample_preview,
    _source,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
)
from tests.unit.backend.recording_fixtures import stub_internal_event_counts
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CommandName,
    ErrorType,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.workflow_projection import build_workflow_projection
from XBrainLab.backend.study import Study


def test_data_interpretation_unresolved_sequence_target_cannot_be_confirmed(tmp_path):
    source_dir, eeg_path = _source(tmp_path, "gdf_with_external_labels")
    label_path = source_dir / "A01T.mat"
    label_path.write_bytes(b"not loaded during scan")
    service, load = _recording_service()

    scan = service.execute(ScanSourceCommand(source_path=str(source_dir)))
    preview = service.execute(PreviewInterpretationCommand())
    validation = service.execute(ValidateInterpretationCommand())
    unconfirmed_apply = service.execute(ApplyInterpretationCommand())
    confirmed_apply = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert scan.ok is True
    assert scan.command_name == CommandName.SCAN_SOURCE.value
    assert scan.changed_state.interpretation_changed is True
    assert scan.state.raw.loaded is False
    assert scan.diagnostics["scan_result"]["source_kind"] == "folder"
    assert scan.diagnostics["scan_result"]["eeg_files"] == [str(eeg_path)]
    assert scan.diagnostics["scan_result"]["label_carriers"] == [str(label_path)]

    assert preview.ok is True
    assert preview.diagnostics["preview"]["label_carrier_count"] == 1
    confirmation_text = " ".join(
        preview.diagnostics["preview"]["confirmation_items"]
    ).lower()
    assert "label placement" in confirmation_text
    assert "explicit target eeg event" in confirmation_text
    assert "trial anchors" not in confirmation_text
    assert validation.ok is True
    [carrier] = preview.diagnostics["candidate"]["label_carrier_plan"]
    assert carrier["placement_review"]["status"] == "blocked"
    assert validation.diagnostics["validation_decision"]["decision"] == "blocked"
    assert validation.state.interpretation.validation_decision == "blocked"

    assert unconfirmed_apply.failed is True
    assert unconfirmed_apply.error_type == ErrorType.PRECONDITION
    assert confirmed_apply.failed is True
    assert confirmed_apply.error_type == ErrorType.PRECONDITION
    assert "explicit target EEG event" in confirmed_apply.message
    load.assert_not_called()
    assert confirmed_apply.state.interpretation.has_applied_interpretation is False


def test_data_interpretation_review_command_scans_previews_and_validates(tmp_path):
    source_dir, eeg_path = _source(tmp_path, "review_command")
    label_path = source_dir / "A01T.mat"
    label_path.write_bytes(b"not loaded during review")
    service = ApplicationService(Study())

    review = service.execute(
        ReviewInterpretationCommand(source_path=str(source_dir)),
    )

    assert review.ok is True
    assert review.command_name == CommandName.REVIEW_INTERPRETATION.value
    assert review.changed_state.interpretation_changed is True
    assert review.state.raw.loaded is False
    assert review.diagnostics["payload_type"] == "interpretation_review"
    assert review.diagnostics["scan_result"]["eeg_files"] == [str(eeg_path)]
    assert review.diagnostics["preview"]["label_carrier_count"] == 1
    assert review.diagnostics["candidate"]["candidate_id"]
    assert review.diagnostics["validation_decision"]["decision"] in {
        "safe",
        "needs_confirmation",
        "blocked",
    }


def test_data_interpretation_choices_flow_into_recipe(tmp_path):
    source_dir, _eeg_path = _source(tmp_path, "reviewed_source", "subject01_run1.fif")
    recipe_path = tmp_path / "reviewed_recipe.json"
    service, _ = _recording_service()

    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    preview = service.execute(
        PreviewInterpretationCommand(
            choices={
                "metadata_overrides": {
                    "subject01_run1.fif": {
                        "session": "session-01",
                        "task": "motor-imagery",
                    }
                },
                "label_carrier": "embedded_events",
                "class_map": {"1": "left hand", "2": "right hand"},
            }
        )
    )
    assert service.execute(ValidateInterpretationCommand()).ok
    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))
    save_result = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    metadata_preview = preview.diagnostics["preview"]["metadata_preview"][0]
    assert metadata_preview["session"]["value"] == "session-01"
    assert metadata_preview["session"]["source"] == "user_override"
    assert metadata_preview["task"]["value"] == "motor-imagery"
    assert preview.diagnostics["preview"]["class_map"] == {
        "1": "left hand",
        "2": "right hand",
    }
    applied = apply_result.diagnostics["applied_interpretation"]
    assert applied["class_map"] == {"1": "left hand", "2": "right hand"}
    recipe = save_result.diagnostics["recipe"]
    assert recipe["metadata"][0]["session"]["override"] == "session-01"
    assert recipe["metadata"][0]["task"]["override"] == "motor-imagery"
    assert recipe["class_map"] == {"1": "left hand", "2": "right hand"}
    assert "choices:metadata_overrides" in recipe["recipe_trace"]
    assert "choices:class_map" in recipe["recipe_trace"]


def test_safe_data_interpretation_cannot_be_applied_twice(tmp_path):
    _source_dir, eeg_path = _source(tmp_path, "safe_source", "subject01_run1.fif")
    service, load_raw = _recording_service()

    validation = _review_rest_recording(service, eeg_path)
    first_apply = service.execute(ApplyInterpretationCommand(confirmed=True))
    apply_capability = service.get_capabilities().get(CommandName.APPLY_INTERPRETATION)
    second_apply = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert validation.ok is True
    assert validation.state.interpretation.validation_decision == "safe"
    assert first_apply.ok is True
    assert first_apply.state.interpretation.has_applied_interpretation is True
    assert apply_capability.available is False
    assert "Interpretation has already been applied." in apply_capability.reasons
    assert second_apply.failed is True
    assert second_apply.error_type == ErrorType.PRECONDITION
    assert load_raw.call_count == 1


def test_safe_recipe_reload_replaces_the_applied_candidate_in_same_service(tmp_path):
    _source_dir, eeg_path = _source(
        tmp_path, "safe_reload_source", "subject01_run1.fif"
    )
    recipe_path = tmp_path / "safe_reload_recipe.json"
    service, load_raw = _recording_service()

    _review_rest_recording(service, eeg_path)
    first_apply = service.execute(ApplyInterpretationCommand(confirmed=True))
    assert first_apply.ok
    assert service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path))
    ).ok

    reload_result = service.execute(
        ReloadInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )
    reloaded_state = reload_result.state
    reloaded_capabilities = service.get_capabilities()
    reloaded_projection = build_workflow_projection(
        reloaded_state,
        reloaded_capabilities,
    )
    retry_without_confirmation = service.execute(ApplyInterpretationCommand())
    replacement_apply = service.execute(ApplyInterpretationCommand(confirmed=True))
    duplicate_apply = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert reload_result.ok
    assert reloaded_state.interpretation.validation_decision == "safe"
    assert reloaded_state.interpretation.has_applied_interpretation is True
    assert reloaded_state.interpretation.has_pending_candidate is True
    assert reloaded_capabilities.get(CommandName.APPLY_INTERPRETATION).available is True
    assert (
        reloaded_capabilities.get(
            CommandName.APPLY_INTERPRETATION
        ).confirmation_required
        is True
    )
    assert reloaded_projection.recommended_command == CommandName.APPLY_INTERPRETATION
    assert retry_without_confirmation.failed
    assert retry_without_confirmation.error_type is ErrorType.CONFIRMATION_REQUIRED
    assert replacement_apply.ok
    assert replacement_apply.state.interpretation.has_pending_candidate is False
    assert duplicate_apply.failed
    assert duplicate_apply.error_type is ErrorType.PRECONDITION
    assert load_raw.call_count == 2


def test_data_interpretation_preview_exposes_internal_event_evidence(
    tmp_path,
    monkeypatch,
):
    source_dir, _eeg_path = _source(tmp_path, "source")
    stub_internal_event_counts(
        monkeypatch, {"768": 288, "769": 72, "770": 72, "1023": 15}
    )
    service = ApplicationService(Study())

    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    result = service.execute(
        PreviewInterpretationCommand(
            choices={"label_carrier": "embedded_events"},
        )
    )

    preview_payload = result.diagnostics["preview"]["internal_event_preview"]
    candidate_payload = result.diagnostics["candidate"]["internal_event_preview"]

    assert preview_payload == candidate_payload
    assert preview_payload["source"] == "mne_internal_events"
    assert [row["event_code"] for row in preview_payload["candidate_label_events"]] == [
        "769",
        "770",
    ]
    assert preview_payload["candidate_label_events"][0]["event_count"] == 72
    assert [row["event_code"] for row in preview_payload["not_used_events"]] == [
        "768",
        "1023",
    ]


def test_data_interpretation_apply_updates_loaded_metadata(tmp_path):
    source_dir, eeg_path = _source(tmp_path, "reviewed_source", "subject01_run1.fif")
    service = ApplicationService(Study())

    loaded = _minimal_raw(eeg_path)
    _use_test_raw_factory(service, loaded)

    apply_result = _apply_preview(
        service,
        source_dir,
        PreviewInterpretationCommand(
            choices={
                "metadata_overrides": {
                    "subject01_run1.fif": {
                        "subject": "S01",
                        "session": "session-01",
                        "task": "motor-imagery",
                        "run": "1",
                    }
                }
            }
        ),
    )

    committed = service.study.data_manager.loaded_data_list[0]
    assert committed.get_subject_name() == "S01"
    assert committed.get_session_name() == "session-01"
    assert committed.get_runtime_detail("data_interpretation_metadata") == {
        "subject": "S01",
        "session": "session-01",
        "task": "motor-imagery",
        "run": "1",
    }
    assert apply_result.diagnostics["metadata_apply"] == [
        {
            "file": "subject01_run1.fif",
            "subject": "S01",
            "session": "session-01",
            "task": "motor-imagery",
            "run": "1",
        }
    ]


def test_data_interpretation_state_snapshot_preserves_import_review_truth(tmp_path):
    from scipy.io import savemat

    source_dir, _eeg_path = _source(tmp_path, "reviewed_state_truth")
    label_path = source_dir / "A01T.mat"
    savemat(label_path, {"classlabel": [1, 2], "cue_onset": [100, 200]})
    service, _ = _recording_service()

    apply_result = _apply_preview(
        service, source_dir, _sample_preview(label_path, role="class labels")
    )
    query_result = service.execute(QueryStateCommand(query="state"))

    interpretation = apply_result.state.interpretation
    assert interpretation.label_carrier_plan[0]["path"] == str(label_path)
    assert interpretation.label_carrier_plan[0]["selected_label_field"] == "classlabel"
    assert interpretation.label_carrier_plan[0]["selected_anchor"] == "cue_onset"
    assert interpretation.class_map == {"1": "left hand", "2": "right hand"}
    assert (
        interpretation.event_roles["label_carrier"] == "external label or event source"
    )
    capabilities = {item["name"]: item for item in interpretation.format_capabilities}
    assert capabilities["A01T.gdf"]["status"] == "needs_review"
    assert capabilities["A01T.mat"]["format"] == "MAT labels"

    state_payload = query_result.diagnostics["state"]["interpretation"]
    assert state_payload["label_carrier_plan"] == interpretation.label_carrier_plan
    assert state_payload["format_capabilities"] == interpretation.format_capabilities
    assert state_payload["class_map"] == interpretation.class_map
    assert state_payload["event_roles"] == interpretation.event_roles


def test_data_interpretation_scan_reports_format_capability_boundaries(tmp_path):
    source_dir = tmp_path / "mixed_format_source"
    source_dir.mkdir()
    files = {
        "A01T.gdf": b"gdf placeholder",
        "physionet.edf": b"edf placeholder",
        "brainvision.vhdr": b"vhdr placeholder",
        "brainvision.vmrk": b"vmrk placeholder",
        "labels.mat": b"mat placeholder",
        "events.tsv": b"onset\ttrial_type\n0.0\tleft\n",
        "lsl_recording.xdf": b"xdf placeholder",
    }
    for name, content in files.items():
        (source_dir / name).write_bytes(content)
    from scipy.io import savemat

    savemat(
        source_dir / "eeglab.set",
        {
            "EEG": {
                "data": np.zeros((2, 16), dtype=np.float32),
                "nbchan": 2.0,
                "pnts": 16.0,
                "trials": 1.0,
                "srate": 128.0,
            }
        },
        do_compression=True,
    )
    service = ApplicationService(Study())

    scan = service.execute(ScanSourceCommand(source_path=str(source_dir)))
    preview = service.execute(PreviewInterpretationCommand())

    capabilities = {
        item["name"]: item
        for item in scan.diagnostics["scan_result"]["format_capabilities"]
    }

    assert capabilities["A01T.gdf"]["format"] == "GDF"
    assert capabilities["A01T.gdf"]["status"] == "needs_review"
    assert "trial anchor" in capabilities["A01T.gdf"]["message"]
    assert capabilities["physionet.edf"]["format"] == "EDF"
    assert "annotations" in capabilities["physionet.edf"]["message"]
    assert capabilities["eeglab.set"]["format"] == "EEGLAB"
    assert "boundary" in capabilities["eeglab.set"]["message"]
    assert capabilities["brainvision.vhdr"]["format"] == "BrainVision"
    assert "stimulus" in capabilities["brainvision.vhdr"]["message"]
    assert capabilities["brainvision.vmrk"]["format"] == "BrainVision markers"
    assert capabilities["brainvision.vmrk"]["role"] == "sidecar"
    assert capabilities["labels.mat"]["format"] == "MAT labels"
    assert capabilities["events.tsv"]["format"] == "BIDS events"
    assert capabilities["lsl_recording.xdf"]["status"] == "blocked"
    assert (
        "XDF / LSL stream selection is not available"
        in capabilities["lsl_recording.xdf"]["message"]
    )
    preview_capabilities = {
        item["name"]: item
        for item in preview.diagnostics["preview"]["format_capabilities"]
    }
    assert "brainvision.vmrk" not in preview_capabilities
    assert "lsl_recording.xdf" not in preview_capabilities
    assert set(preview_capabilities) == {
        "A01T.gdf",
        "brainvision.vhdr",
        "eeglab.set",
        "events.tsv",
        "labels.mat",
        "physionet.edf",
    }


def test_apply_interpretation_records_internal_event_epoch_hint(
    tmp_path,
    monkeypatch,
):
    source_dir, eeg_path = _source(tmp_path, "internal_event_epoch_hint")
    stub_internal_event_counts(monkeypatch, {"769": 72, "770": 72, "768": 288})
    raw = _minimal_raw(eeg_path)
    service, _ = _recording_service(raw)

    apply_result = _apply_preview(
        service,
        source_dir,
        PreviewInterpretationCommand(
            choices={
                "label_carrier": "embedded_events",
                "class_map": {"769": "Left hand", "770": "Right hand"},
            },
        ),
    )

    assert apply_result.ok is True
    epoch_hint = raw.get_runtime_detail("data_interpretation_epoch_hint")
    assert isinstance(epoch_hint, dict)
    assert epoch_hint["source"] == "Labels inside EEG files"
    assert epoch_hint["placement_method"] == "internal_events"
    assert epoch_hint["class_map"] == {"769": "Left hand", "770": "Right hand"}
    assert epoch_hint["recommended_events"] == ["769", "770"]
    assert epoch_hint["event_label_aliases"] == {
        "769": "Left hand",
        "770": "Right hand",
    }


def test_data_interpretation_blocks_sources_without_eeg_files(tmp_path):
    source_dir = tmp_path / "labels_only"
    source_dir.mkdir()
    (source_dir / "labels.csv").write_text("label\n1\n2\n", encoding="utf-8")
    service, load_raw = _recording_service()

    scan = service.execute(ScanSourceCommand(source_path=str(source_dir)))
    preview = service.execute(PreviewInterpretationCommand())
    validation = service.execute(ValidateInterpretationCommand())
    apply_result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert scan.ok is True
    assert preview.ok is True
    assert validation.ok is True
    assert validation.diagnostics["validation_decision"]["decision"] == "blocked"
    assert apply_result.failed is True
    assert apply_result.error_type == ErrorType.PRECONDITION
    assert "blocked" in apply_result.message.lower()
    load_raw.assert_not_called()


def test_data_interpretation_recipe_save_and_reload_rescans_without_apply(tmp_path):
    source_dir, eeg_path = _source(tmp_path, "simple_source", "subject01_run1.fif")
    recipe_path = tmp_path / "recipe.json"
    service, _ = _recording_service()

    apply_result = _apply_preview(service, source_dir, PreviewInterpretationCommand())
    save_result = service.execute(
        SaveInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    assert apply_result.ok is True
    assert save_result.ok is True
    assert recipe_path.exists()
    assert save_result.state.interpretation.has_recipe is True

    fresh_service, fresh_load = _recording_service()
    reload_result = fresh_service.execute(
        ReloadInterpretationRecipeCommand(recipe_path=str(recipe_path)),
    )

    assert reload_result.ok is True
    assert reload_result.diagnostics["recipe"]["source_path"] == str(source_dir)
    assert reload_result.diagnostics["scan_result"]["eeg_files"] == [str(eeg_path)]
    assert reload_result.state.interpretation.has_recipe is True
    assert reload_result.state.interpretation.has_applied_interpretation is False
    fresh_load.assert_not_called()


def test_apply_interpretation_blocks_after_preprocessing_operations(tmp_path):
    service = ApplicationService(Study())
    source = tmp_path / "new_file.fif"
    source.write_bytes(b"not loaded during scan")
    assert service.execute(ScanSourceCommand(source_path=str(source))).ok
    assert service.execute(PreviewInterpretationCommand()).ok
    assert service.execute(ValidateInterpretationCommand()).ok
    raw = _minimal_raw(tmp_path / "previous.fif")
    raw.add_preprocess("bandpass")
    service.study.data_manager.loaded_data_list = [raw]
    service.study.data_manager.preprocessed_data_list = [raw]
    load = _use_test_raw_factory(service)
    service.get_state()

    policy = service.get_capabilities()
    result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert policy.get(CommandName.APPLY_INTERPRETATION).available is False
    assert "Reset preprocessing" in " ".join(
        policy.get(CommandName.APPLY_INTERPRETATION).reasons
    )
    assert result.failed is True
    assert result.error_type == ErrorType.PRECONDITION
    load.assert_not_called()
