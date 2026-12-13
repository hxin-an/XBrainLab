"""Handoff gate for continuous workflows across distinct real EEG sources."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from tests.integration.data_interpretation_support import (
    bandpass_for_training,
    execute_ok,
    save_trial_split,
)
from tests.interpretation_choices import class_value_decisions
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CommandName,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ScanSourceCommand,
    TrainCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.training.record import RecordKey

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "data"
PUBLIC_FIXTURE_ROOT = resolve_public_fixture_dir()
GRAZ_GDF = (FIXTURE_ROOT / "A01T.gdf").resolve()
GRAZ_LABELS = (FIXTURE_ROOT / "label" / "A01T.mat").resolve()
OTHER_GRAZ_LABELS = [
    (FIXTURE_ROOT / "label" / f"{stem}.mat").resolve() for stem in ("A02T", "A03T")
]
PUBLIC_BIDS_ROOT = (PUBLIC_FIXTURE_ROOT / "mne-bids-tiny-eeg").resolve()
PUBLIC_BIDS_EEG = (
    PUBLIC_BIDS_ROOT
    / "sub-01"
    / "ses-eeg"
    / "eeg"
    / "sub-01_ses-eeg_task-rest_eeg.vhdr"
)
PUBLIC_BIDS_EVENTS = PUBLIC_BIDS_EEG.with_name("sub-01_ses-eeg_task-rest_events.tsv")
PHYSIONET_MOTOR_EDF = (PUBLIC_FIXTURE_ROOT / "physionet-eegmmidb-S008R04.edf").resolve()

GRAZ_CLASS_NAMES = {
    "1": "left hand",
    "2": "right hand",
    "3": "feet",
    "4": "tongue",
}
GRAZ_TARGET_EVENTS = ["769", "770", "771", "772"]


def test_real_data_handoff_gate_uses_canonical_public_fixture_root() -> None:
    expected_root = resolve_public_fixture_dir().resolve()

    assert expected_root / "mne-bids-tiny-eeg" == PUBLIC_BIDS_ROOT
    assert expected_root / "physionet-eegmmidb-S008R04.edf" == PHYSIONET_MOTOR_EDF


def _close_service(service: ApplicationService) -> None:
    try:
        assert service.wait_for_background_tasks(timeout=30.0)
    finally:
        service.close()


@pytest.mark.parametrize("wait_raises", [False, True])
def test_handoff_cleanup_closes_service_after_background_wait_failure(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    wait_raises: bool,
) -> None:
    service = ApplicationService()
    request.addfinalizer(service.close)

    def failed_wait(*, timeout: float) -> bool:
        assert timeout == 30.0
        if wait_raises:
            raise RuntimeError("background wait failed")
        return False

    monkeypatch.setattr(service, "wait_for_background_tasks", failed_wait)
    expected_error = RuntimeError if wait_raises else AssertionError
    with pytest.raises(expected_error) as failure:
        _close_service(service)
    if wait_raises:
        assert str(failure.value) == "background wait failed"
    assert service.is_closed


def _train_from_review(service, epoch_command, count, output_dir, batch_size):
    bandpass_for_training(service)
    epoch = execute_ok(service, epoch_command)
    generated = save_trial_split(service)

    assert epoch.state.epoch.epoch_count == count
    assert generated.diagnostics["materialized"] is False
    assert generated.state.dataset.available is False
    assert generated.state.dataset.split_spec_saved is True
    assert generated.state.dataset.split_materialized is False

    execute_ok(service, ConfigureTrainingCommand(model_name="EEGNet"))
    execute_ok(
        service,
        ConfigureTrainingCommand(
            output_dir=str(output_dir),
            device="cpu",
            epoch=1,
            batch_size=batch_size,
            learning_rate=0.001,
            save_checkpoints_every=0,
            evaluation_option="val_acc",
        ),
    )
    train_capability = service.get_capabilities().get(CommandName.TRAIN)

    assert train_capability.available is True

    trained = execute_ok(service, TrainCommand(confirmed=True, interactive=False))
    history = execute_ok(service, QueryStateCommand(query="training_history"))

    assert trained.diagnostics["split_preparation"]["materialized"] is True
    assert trained.diagnostics["split_preparation"]["split_audit"]["ok"] is True
    assert trained.state.dataset.available is True
    assert trained.state.dataset.split_materialized is True
    assert trained.state.training.run_count == 1
    assert trained.state.training.finished_run_count == 1
    assert history.diagnostics["row_count"] == 1
    train_metrics = history.diagnostics["rows"][0]["metrics"]["train"]
    assert RecordKey.LOSS in train_metrics
    assert RecordKey.ACC in train_metrics
    return epoch.state.epoch


def test_graz_external_labels_reach_real_training_through_interpretation_spine(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """GDF plus external MAT labels must reach a real one-epoch EEGNet run."""
    if not GRAZ_GDF.exists() or not GRAZ_LABELS.exists():
        pytest.skip("Checked-in Graz GDF/MAT fixtures are unavailable.")

    service = ApplicationService()
    request.addfinalizer(lambda: _close_service(service))
    choices = {
        "selected_eeg_files": [str(GRAZ_GDF)],
        "excluded_label_carriers": [str(path) for path in OTHER_GRAZ_LABELS],
        "label_carrier_choices": {
            str(GRAZ_LABELS): {
                "label_field": "classlabel",
                "target_event_codes": GRAZ_TARGET_EVENTS,
                "placement_method": "eeg_event",
                "time_model": "trial_order",
                "granularity": "trial",
                "value_decisions": class_value_decisions(GRAZ_CLASS_NAMES),
            }
        },
    }

    scan = execute_ok(
        service,
        ScanSourceCommand(
            source_path=str(FIXTURE_ROOT),
            source_hint="folder",
            label_sources=[str(GRAZ_LABELS)],
        ),
    )
    preview = execute_ok(service, PreviewInterpretationCommand(choices=choices))
    validation = execute_ok(service, ValidateInterpretationCommand())
    applied = execute_ok(service, ApplyInterpretationCommand(confirmed=True))

    scan_payload = scan.diagnostics["scan_result"]
    assert scan_payload["source_path"] == str(FIXTURE_ROOT.resolve())
    assert len(scan_payload["eeg_files"]) > len(choices["selected_eeg_files"])
    candidate = preview.diagnostics["candidate"]
    assert candidate["selected_eeg_files"] == [str(GRAZ_GDF)]
    assert [
        carrier["path"]
        for carrier in preview.diagnostics["preview"]["label_carrier_preview"]
    ] == [str(GRAZ_LABELS)]
    validation_decision = validation.diagnostics["validation_decision"]
    assert validation_decision["decision"] == "needs_confirmation"
    assert validation_decision["blocked_reasons"] == []
    assert validation_decision["required_confirmations"]
    assert applied.diagnostics["label_apply"]["mode"] == "sequence"
    assert applied.state.raw.files == [GRAZ_GDF.name]
    assert applied.state.interpretation.label_sources == [str(GRAZ_LABELS)]
    assert applied.state.interpretation.class_map == GRAZ_CLASS_NAMES
    handoff = applied.state.interpretation.epoch_handoff
    assert handoff["label_source"] == "loaded_label_files"
    assert handoff["default_epoch_events"] == sorted(
        GRAZ_CLASS_NAMES.values(),
        key=str.casefold,
    )

    _train_from_review(
        service,
        CreateEpochCommand(
            t_min=-0.2, t_max=1.0, event_ids=list(GRAZ_CLASS_NAMES.values())
        ),
        273,
        tmp_path / "graz-handoff-training",
        64,
    )


@pytest.mark.optional_public_fixture
def test_public_bids_reaches_epoch_and_split_configuration_readiness(
    request: pytest.FixtureRequest,
) -> None:
    """A different public source must materialize BIDS timing into real epochs."""
    if not PUBLIC_BIDS_EEG.exists() or not PUBLIC_BIDS_EVENTS.exists():
        pytest.skip(
            "Public MNE-BIDS fixture is unavailable; run the fixture fetcher first."
        )

    service = ApplicationService()
    request.addfinalizer(lambda: _close_service(service))
    choices = {
        "selected_eeg_files": [str(PUBLIC_BIDS_EEG)],
        "label_carrier_choices": {
            str(PUBLIC_BIDS_EVENTS): {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
                "value_decisions": class_value_decisions(
                    {
                        "show_stimulus": "show_stimulus",
                        "start_experiment": "start_experiment",
                    }
                ),
            }
        },
    }

    scan = execute_ok(
        service,
        ScanSourceCommand(
            source_path=str(PUBLIC_BIDS_ROOT),
            source_hint="bids",
        ),
    )
    preview = execute_ok(service, PreviewInterpretationCommand(choices=choices))
    validation = execute_ok(service, ValidateInterpretationCommand())
    applied = execute_ok(service, ApplyInterpretationCommand(confirmed=True))

    scan_payload = scan.diagnostics["scan_result"]
    assert scan_payload["source_path"] == str(PUBLIC_BIDS_ROOT)
    candidate = preview.diagnostics["candidate"]
    assert candidate["selected_eeg_files"] == [str(PUBLIC_BIDS_EEG)]
    assert preview.diagnostics["preview"]["bids"]["scan_location"] == str(
        PUBLIC_BIDS_ROOT
    )
    assert preview.diagnostics["preview"]["bids"]["selected_scope"]["eeg_files"] == [
        str(PUBLIC_BIDS_EEG)
    ]
    assert validation.diagnostics["validation_decision"]["decision"] == "safe"

    handoff = applied.state.interpretation.epoch_handoff
    assert handoff["label_source"] == "bids_events"
    assert handoff["label_carrier_plan"][0]["selected_anchor"] == "onset"
    assert handoff["label_carrier_plan"][0]["selected_duration_field"] == ("duration")
    assert handoff["label_carrier_plan"][0]["selected_target_file"] == str(
        PUBLIC_BIDS_EEG
    )

    execute_ok(
        service,
        PreprocessCommand(
            operation=PreprocessOperation.NORMALIZE,
            method="z-score",
        ),
    )
    epoch = execute_ok(
        service,
        CreateEpochCommand(
            t_min=0.0,
            t_max=0.3,
        ),
    )

    assert epoch.state.epoch.available is True
    assert epoch.state.epoch.epoch_count == 2
    assert set(epoch.state.epoch.event_ids) == {
        "show_stimulus",
        "start_experiment",
    }
    dataset_capability = service.get_capabilities().get(
        CommandName.CONFIGURE_DATASET_SPLIT
    )
    train_capability = service.get_capabilities().get(CommandName.TRAIN)
    assert dataset_capability.available is True
    assert train_capability.available is False
    assert (
        "Save a valid data splitting specification before training."
        in train_capability.reasons
    )


@pytest.mark.optional_public_fixture
def test_physionet_internal_events_reach_real_training_through_interpretation_spine(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """A second public source must reach training through reviewed internal events."""
    if not PHYSIONET_MOTOR_EDF.exists():
        pytest.skip(
            "Public PhysioNet EEGMMI fixture is unavailable; run the fixture fetcher "
            "first."
        )

    class_map = {"T1": "left fist", "T2": "right fist"}
    service = ApplicationService()
    request.addfinalizer(lambda: _close_service(service))
    choices = {
        "selected_eeg_files": [str(PHYSIONET_MOTOR_EDF)],
        "label_carrier": "embedded_events",
        "class_map": class_map,
        "internal_event_selection": {
            "label_event_codes": list(class_map),
            "class_map": class_map,
        },
        "run_event_mappings": {
            PHYSIONET_MOTOR_EDF.name: class_map,
        },
    }

    scan = execute_ok(
        service,
        ScanSourceCommand(
            source_path=str(PHYSIONET_MOTOR_EDF),
            source_hint="file",
        ),
    )
    preview = execute_ok(service, PreviewInterpretationCommand(choices=choices))
    validation = execute_ok(service, ValidateInterpretationCommand())
    applied = execute_ok(service, ApplyInterpretationCommand(confirmed=True))

    scan_payload = scan.diagnostics["scan_result"]
    assert scan_payload["source_path"] == str(PHYSIONET_MOTOR_EDF)
    assert scan_payload["eeg_files"] == [str(PHYSIONET_MOTOR_EDF)]
    candidate = preview.diagnostics["candidate"]
    assert candidate["selected_eeg_files"] == [str(PHYSIONET_MOTOR_EDF)]
    validation_decision = validation.diagnostics["validation_decision"]
    assert validation_decision["blocked_reasons"] == []
    assert applied.state.raw.files == [PHYSIONET_MOTOR_EDF.name]
    assert applied.state.interpretation.label_sources == []
    assert applied.state.interpretation.class_map == class_map
    assert applied.state.interpretation.run_event_mappings == {
        PHYSIONET_MOTOR_EDF.name: class_map,
    }
    assert applied.state.interpretation.epoch_handoff["label_source"] == (
        "internal_events"
    )

    epoch = _train_from_review(
        service,
        CreateEpochCommand(t_min=0.0, t_max=2.0, event_ids=list(class_map)),
        15,
        tmp_path / "physionet-handoff-training",
        4,
    )
    assert set(epoch.event_ids) == set(class_map.values())
    assert set(service.study.datasets[0].get_epoch_data().label_map.values()) == set(
        class_map.values()
    )
    training_record = service.training_runtime.training_plan_holders()[0].get_plans()[0]
    assert set(training_record.dataset.get_epoch_data().label_map.values()) == set(
        class_map.values()
    )
