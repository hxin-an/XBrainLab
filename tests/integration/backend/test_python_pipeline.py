"""The public Python workflow uses reviewed labels and the verified split plan."""

from contextlib import closing

import numpy as np
import pytest

from tests.integration.backend.test_application_service_workflow import (
    _write_synthetic_raw_fif,
)
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyMontageCommand,
    PreprocessCommand,
    PreprocessOperation,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.runtime import get_application_service


@pytest.fixture
def labeled_session(tmp_path):
    path = _write_synthetic_raw_fif(tmp_path)
    session = Session()
    try:
        session.import_data(
            path,
            choices={
                "internal_event_selection": {
                    "label_event_codes": ["left", "right"],
                    "class_map": {"left": "left", "right": "right"},
                },
                "label_carrier": "embedded_events",
                "event_roles": {"internal_events": "class cue"},
                "class_map": {"1": "left", "2": "right"},
            },
            confirmed=True,
        )
        yield session
    finally:
        session.close()


def test_training_preview_measures_the_model_with_the_recordings_channel_info(
    labeled_session,
):
    import torch

    from XBrainLab.backend.application.resource_guard import (
        TrainingResourcePreviewRequest,
    )

    service = get_application_service(labeled_session.study)
    result = service.execute(
        ApplyMontageCommand(
            channels=["EEG0", "EEG1", "EEG2", "EEG3"],
            positions=[
                (0.03, 0, 0.08),
                (-0.03, 0, 0.08),
                (0, 0.03, 0.08),
                (0, -0.03, 0.08),
            ],
        )
    )
    assert result.success, result.message
    labeled_session.create_epochs(event_names=["left", "right"], start_s=0, end_s=1)
    model_name = "legacy.braindecode.dgcnn"
    inputs = service.get_training_model_signal_context()
    assert inputs is not None
    model = service.training_commands.build_model_holder(
        model_name, {}, signal_context=inputs
    ).get_model(inputs)
    with torch.no_grad():
        assert model(torch.zeros(2, inputs["channels"], inputs["samples"])).shape == (
            2,
            2,
        )

    preview = service.get_training_resource_preview(
        TrainingResourcePreviewRequest(
            request_generation=1,
            publication_generation=service.get_view_publication().generation,
            model_name=model_name,
            model_params={},
            device="cuda",
            batch_size=2,
            optimizer="Adam",
        )
    )
    assert preview.model_parameter_estimate_source == "instantiated"
    assert preview.model_parameter_estimate_reliable


def test_epoch_and_split_use_reviewed_names_and_backend_rules(labeled_session):
    session = labeled_session
    service = get_application_service(session.study)
    with pytest.raises(ValueError, match="event_names"):
        session.create_epochs(event_names="left", start_s=0, end_s=1)
    with pytest.raises(ApplicationError, match="reviewed import labels"):
        session.create_epochs(event_names=["wrong"], start_s=0, end_s=1)
    assert not service.get_state().epoch.exists
    session.create_epochs(event_names=["left", "right"], start_s=0, end_s=1)
    assert service.get_state().epoch.epoch_count == 12

    with pytest.raises(ValueError, match="together"):
        session.split_data(
            training_mode="full_data",
            test_by="trial",
            test_ratio=0.2,
            validation_ratio=0.1,
        )
    with pytest.raises((ApplicationError, ValueError), match="Individual"):
        session.split_data(
            training_mode="individual", test_by="subject", test_ratio=0.2
        )
    assert not service.get_state().dataset.split_spec_saved
    session.split_data(
        training_mode="full_data",
        test_by="trial",
        test_ratio=0.25,
        validation_by="trial",
        validation_ratio=0.25,
    )
    state = service.get_state().dataset
    assert state.split_spec_saved
    assert not state.split_materialized


def test_completed_script_updates_evaluation_and_saliency_in_the_same_window(
    labeled_session, qtbot, tmp_path
):
    from tests.integration.ui.test_saliency_label_mapping_runtime import (
        _render_evidence,
    )
    from XBrainLab.ui.main_window import MainWindow

    session = labeled_session
    service = get_application_service(session.study)
    window = MainWindow(session.study)
    qtbot.addWidget(window)
    window.show()
    window.script_btn.click()
    qtbot.waitUntil(lambda: window._python_script_run.dialog is not None)
    dialog = window._python_script_run.dialog
    workflow = [
        'session.create_epochs(event_names=["left", "right"], start_s=0, end_s=1.5)',
        'session.split_data(training_mode="full_data", test_by="trial", test_ratio=0.25, '
        'validation_by="trial", validation_ratio=0.25)',
        'session.train(model="EEGNet (XBrainLab)", epochs=1, batch_size=3, '
        f'learning_rate=0.001, device="cpu", seed=42, output_dir={str(tmp_path / "results")!r})',
        'assert session.evaluation_metrics(fold=1, run=1, split="test")["macro_avg"]["support"] == 3',
        'session.compute_saliency(methods=["Gradient", "Gradient * Input"])',
        "return session",
    ]
    source = dialog.preview.toPlainText().replace(
        "    return session", "\n".join("    " + step for step in workflow)
    )
    dialog.preview.setPlainText(source)
    dialog.run_button.click()
    qtbot.waitUntil(
        lambda: window._python_script_run is None or dialog.open_error.isVisible(),
        timeout=90_000,
    )
    assert window._python_script_run is None, dialog.open_error.text()
    assert get_application_service(window.study) is service
    assert session.evaluation_metrics()["macro_avg"]["support"] == 3
    visible = []
    window.switch_page(4, on_ready=visible.append)
    qtbot.waitUntil(lambda: bool(visible), timeout=15_000)
    panel = visible[0]
    qtbot.waitUntil(
        lambda: panel.run_combo.currentText() == "Run 1"
        and _render_evidence(panel.tabs.currentWidget())["image_count"] > 0,
        timeout=15_000,
    )
    assert set(_render_evidence(panel.tabs.currentWidget())["titles"]) == {
        "left",
        "right",
    }

    def verify_export_after_render():
        replay, blocker = service.get_python_script_preview()
        assert not blocker, blocker
        assert "session.create_epochs(" in replay
        assert "session.compute_saliency(" in replay

    qtbot.waitUntil(verify_export_after_render, timeout=15_000)
    window.close()


@pytest.mark.parametrize(
    ("test_unit", "test_value", "val_unit", "val_value", "expected"),
    [
        ("Number", "3", "Ratio", "0.25", "test_count=3"),
        ("Ratio", "0.25", "Number", "2", "validation_count=2"),
        ("K Fold", "3", "Number", "1", "test_folds=3"),
        ("K Fold", "2", None, None, "test_folds=2"),
    ],
)
def test_desktop_split_script_recreates_verified_membership(
    labeled_session, test_unit, test_value, val_unit, val_value, expected
):
    from XBrainLab.backend.application.commands import SaveDatasetSplitCommand
    from XBrainLab.backend.application.dataset_split_preview import (
        DatasetSplitPreviewRequest,
    )
    from XBrainLab.backend.splitting.specification import (
        DatasetSplitRule,
        DatasetSplitSpecification,
    )
    from XBrainLab.scripting.execution import build_script_session

    session = labeled_session
    session.create_epochs(event_names=["left", "right"], start_s=0, end_s=1)
    service = get_application_service(session.study)
    spec = DatasetSplitSpecification(
        train_type="Full Data",
        is_cross_validation=test_unit == "K Fold",
        test_splitters=(DatasetSplitRule("By Trial", test_unit, test_value),),
        val_splitters=(DatasetSplitRule("By Trial", val_unit, val_value),)
        if val_unit
        else (),
        seed=11,
    )

    def preview(service, spec):
        generation = service.get_view_publication().generation
        return service.get_dataset_split_preview(
            DatasetSplitPreviewRequest("replay-test", generation, spec)
        )

    original = preview(service, spec)
    result = service.execute(
        SaveDatasetSplitCommand(
            split_config=spec.to_payload(), preview_receipt=original.receipt
        )
    )
    assert result.success, result.message
    source, blocker = service.get_python_script_preview()
    assert not blocker, blocker
    assert expected in source
    replay = build_script_session(source)
    try:
        other = get_application_service(replay.study)
        restored = DatasetSplitSpecification.from_payload(
            other.get_state().dataset.split_specification
        )
        assert restored == spec
        assert (
            preview(other, restored).materialization_digest
            == original.materialization_digest
        )
    finally:
        replay.close()


@pytest.mark.parametrize("operation", list(PreprocessOperation))
def test_every_preprocess_operation_has_a_replay_path(labeled_session, operation):
    """Exercise each backend operation, including the desktop's montage approval path."""
    from XBrainLab.scripting.execution import build_script_session

    service = get_application_service(labeled_session.study)
    if operation is PreprocessOperation.SET_MONTAGE:
        # A montage name alone opens the desktop review. Only its accepted XYZs apply.
        command = ApplyMontageCommand(
            channels=["EEG0", "EEG1", "EEG2", "EEG3"],
            positions=[
                (0.04, 0.04, 0.06),
                (-0.04, 0.04, 0.06),
                (0.04, -0.04, 0.06),
                (-0.04, -0.04, 0.06),
            ],
            montage_name="Reviewed",
        )
    else:
        settings = {
            PreprocessOperation.BANDPASS: {"low_freq": 2, "high_freq": 40},
            PreprocessOperation.NOTCH: {"notch_freq": 50},
            PreprocessOperation.RESAMPLE: {"rate": 100},
            PreprocessOperation.NORMALIZE: {"method": "zscore"},
            PreprocessOperation.REREFERENCE: {"method": "EEG1"},
            PreprocessOperation.SELECT_CHANNELS: {"channels": ["EEG2", "EEG1"]},
            PreprocessOperation.CHANNEL_SELECTION: {"channels": ["EEG1", "EEG3"]},
            PreprocessOperation.STANDARD: {"low_freq": 2, "high_freq": 40, "rate": 100},
        }
        command = PreprocessCommand(operation, **settings[operation])
    result = service.execute(command)
    assert result.ok, result.message
    source, reason = service.get_python_script_preview()
    assert not reason, reason
    with closing(build_script_session(source)) as replay:
        other = get_application_service(replay.study)
        assert other.get_python_script_preview() == (source, "")
        original = labeled_session.study.preprocessed_data_list[0]
        restored = replay.study.preprocessed_data_list[0]
        assert restored.get_preprocess_history() == original.get_preprocess_history()
        assert restored.get_mne().ch_names == original.get_mne().ch_names
        np.testing.assert_array_equal(
            restored.get_mne().get_data(), original.get_mne().get_data()
        )
        assert (
            other.get_state().electrode_layout == service.get_state().electrode_layout
        )
