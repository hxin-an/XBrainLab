"""A completed Python working session replaces data through the existing application."""

import pytest

from tests.integration.backend.test_application_service_workflow import (
    _write_synthetic_raw_fif,
)
from tests.integration.io.test_python_script_projection import _write_eeg
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    ApplyMontageCommand,
    ConfigureTrainingCommand,
    EvaluateCommand,
    PreprocessCommand,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    SaliencyCommand,
    ScanSourceCommand,
    TrainCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.errors import (
    ConfirmationRequiredError,
    PreconditionError,
)
from XBrainLab.backend.application.runtime import get_application_service


@pytest.fixture
def studies(tmp_path):
    first, second = Session(), Session()
    for index, session in enumerate([first, second]):
        path = tmp_path / f"run-{index}-raw.fif"
        _write_eeg(path)
        session.import_data(str(path), choices={"skip_labels": True}, confirmed=True)
    second.resample(rate=80)
    try:
        yield (
            get_application_service(first.study),
            get_application_service(second.study),
        )
    finally:
        get_application_service(first.study).close()
        get_application_service(second.study).close()


def test_run_replaces_recordings_in_existing_service_and_fences_old_actions(studies):
    live, staged = studies
    generation = live.get_view_publication().generation
    before = staged.get_python_script_preview()
    prepared = staged.study.preprocessed_data_list[0]
    live.apply_python_script_study(
        staged.study, expected_publication_generation=generation
    )
    assert get_application_service(live.study) is live
    assert live.study.preprocessed_data_list[0] is prepared
    assert live.get_python_script_preview() == before
    assert live.get_view_publication().generation > generation
    assert not staged.study.loaded_data_list
    with pytest.raises(PreconditionError):
        live.check_python_script_run(expected_publication_generation=generation)

    equivalent = Session()
    try:
        equivalent.import_data(
            prepared.get_filepath(), choices={"skip_labels": True}, confirmed=True
        )
        equivalent.resample(rate=80)
        current = live.get_view_publication().generation
        live.apply_python_script_study(
            equivalent.study, expected_publication_generation=current
        )
        assert live.get_view_publication().generation > current
        assert live.get_python_script_preview() == before
    finally:
        get_application_service(equivalent.study).close()


def test_run_admission_and_verification_preserve_live_data(studies, monkeypatch):
    live, staged = studies
    assert live.execute(
        ApplyMontageCommand(
            channels=["C3", "Cz", "C4"],
            positions=[(-0.07, 0, 0), (0, 0.07, 0), (0.07, 0, 0)],
        )
    ).ok
    generation = live.get_view_publication().generation

    def apply(confirmed=False):
        live.apply_python_script_study(
            staged.study,
            expected_publication_generation=generation,
            confirmed=confirmed,
        )

    previous = live.study.loaded_data_list[0]
    pending = staged.study.loaded_data_list[0]
    with pytest.raises(ConfirmationRequiredError):
        apply()
    with pytest.raises(PreconditionError):
        apply(confirmed="false")

    def fail(*args, **kwargs):
        raise RuntimeError("forced publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(live._view_coordinator, "refresh_strict", fail)
        with pytest.raises(RuntimeError, match="forced publication failure"):
            apply(confirmed=True)
    assert live.study.loaded_data_list[0] is previous
    assert staged.study.loaded_data_list[0] is pending
    assert live.get_view_publication().state.electrode_layout.source == "manual"
    script, blocker = live.get_python_script_preview()
    assert not blocker and "set_electrode_layout(" in script
    assert live.get_view_publication().generation == generation
    apply(confirmed=True)
    assert not live.get_python_script_preview()[1]


def test_run_rejects_pending_review_or_busy_destination(studies):
    live, staged = studies
    generation = live.get_view_publication().generation
    original = live.study.loaded_data_list[0]
    command = PreprocessCommand("resample", rate=60)
    op = live.begin_owned_operation(command)
    with pytest.raises(PreconditionError, match="active operation"):
        live.check_python_script_run(expected_publication_generation=generation)
    assert live.cancel_owned_operation(op.operation_id)
    cancelled = live.execute(command, operation_id=op.operation_id)
    assert cancelled.diagnostics["operation_cancelled"]
    path = staged.study.loaded_data_list[0].get_filepath()
    assert staged.execute(
        ReviewInterpretationCommand(path, choices={"skip_labels": True})
    ).ok
    with pytest.raises(PreconditionError, match="pending import review"):
        live.apply_python_script_study(
            staged.study, expected_publication_generation=generation
        )
    assert live.study.loaded_data_list[0] is original


@pytest.mark.parametrize("scheduled_on", ["destination", "source"])
def test_work_queued_during_script_preview_stays_with_original_recordings(
    studies, monkeypatch, scheduled_on
):
    live, staged = studies
    target = live if scheduled_on == "destination" else staged
    original = target.study.preprocessed_data_list[0].get_filepath()
    generation = live.get_view_publication().generation
    preview = staged.get_python_script_preview
    command = PreprocessCommand("resample", rate=60)

    def schedule_after_preview():
        result = preview()
        target.begin_owned_operation(command)
        return result

    monkeypatch.setattr(staged, "get_python_script_preview", schedule_after_preview)
    with pytest.raises(PreconditionError, match="active operation"):
        live.apply_python_script_study(
            staged.study, expected_publication_generation=generation
        )
    (pending,) = target.owned_work.active_snapshots()
    assert target.execute(command, operation_id=pending.operation_id).ok
    recording = target.study.preprocessed_data_list[0]
    assert recording.get_filepath() == original
    assert recording.get_mne().info["sfreq"] == 60


def test_work_cannot_queue_against_either_study_during_script_publication(
    studies, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor

    live, staged = studies
    command = PreprocessCommand("resample", rate=60)
    verify = live._verify_script_replacement

    def check_admission():
        for service in (live, staged):
            with pytest.raises(PreconditionError, match="active operation"):
                service.begin_owned_operation(command)

    with ThreadPoolExecutor(max_workers=1) as worker:

        def verify_while_scheduling():
            worker.submit(check_admission).result(timeout=2)
            verify()

        monkeypatch.setattr(live, "_verify_script_replacement", verify_while_scheduling)
        live.apply_python_script_study(
            staged.study,
            expected_publication_generation=live.get_view_publication().generation,
        )
    assert not staged.study.loaded_data_list
    for service in (live, staged):
        assert not service.owned_work.active_snapshots()
    # A fresh command after publication can target the new recordings normally.
    op = live.begin_owned_operation(command)
    assert live.execute(command, operation_id=op.operation_id).ok


def test_script_preserves_and_allows_completion_of_pending_desktop_import(studies):
    live, staged = studies
    original = live.study.loaded_data_list[0]
    path = staged.study.loaded_data_list[0].get_filepath()
    scan = live.execute(ScanSourceCommand(path))
    assert scan.ok, scan.message
    scan_id = scan.state.interpretation.latest_scan_id
    assert scan_id is not None

    def assert_script_rejected():
        publication = live.get_view_publication()
        with pytest.raises(PreconditionError, match="pending import review"):
            live.check_python_script_run(
                expected_publication_generation=publication.generation,
            )
        with pytest.raises(PreconditionError, match="pending import review"):
            live.apply_python_script_study(
                staged.study,
                expected_publication_generation=publication.generation,
                confirmed=True,
            )
        assert live.get_view_publication() == publication
        assert live.study.loaded_data_list[0] is original

    assert_script_rejected()
    preview = live.execute(
        PreviewInterpretationCommand(scan_id=scan_id, choices={"skip_labels": True})
    )
    assert preview.ok, preview.message
    candidate_id = preview.state.interpretation.latest_candidate_id
    assert candidate_id is not None
    validated = live.execute(ValidateInterpretationCommand(candidate_id))
    assert validated.ok, validated.message
    assert_script_rejected()

    applied = live.execute(ApplyInterpretationCommand(candidate_id, confirmed=True))
    assert applied.ok, applied.message
    assert live.study.loaded_data_list[0].get_filepath() == path


def test_completed_pipeline_rollback_retry_and_read_after_source_closes(
    tmp_path, monkeypatch
):
    path = _write_synthetic_raw_fif(tmp_path)
    live_session, staged_session = Session(), Session()
    live = get_application_service(live_session.study)
    staged = get_application_service(staged_session.study)
    try:
        live_session.import_data(path, choices={"skip_labels": True}, confirmed=True)
        staged_session.import_data(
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
        staged_session.create_epochs(
            event_names=["left", "right"], start_s=0, end_s=1.3
        )
        staged_session.split_data(
            training_mode="full_data",
            test_by="trial",
            test_ratio=0.25,
            validation_by="trial",
            validation_ratio=0.25,
        )
        for command in (
            ConfigureTrainingCommand(
                model_name="EEGNet",
                epoch=1,
                batch_size=2,
                learning_rate=0.001,
                seed=42,
                device="cpu",
                output_dir=str(tmp_path / "weights"),
                evaluation_option="val_acc",
            ),
            TrainCommand(confirmed=True, interactive=False),
            SaliencyCommand(method="Gradient", params={"profile": "recommended"}),
        ):
            result = staged.execute(command)
            assert result.ok, result.message
        assert staged.wait_for_background_tasks(timeout=30)
        trainer = staged.study.trainer
        status = staged.training_runtime.saliency_status()
        assert status.phase.value == "succeeded"
        record = trainer.get_training_plan_holders()[0].get_plans()[0].get_eval_record()
        assert set(record.gradient) == {0, 1}
        epoch, dataset = staged.study.epoch_data, staged.study.datasets[0]
        split = staged.get_state().dataset
        assert split.split_materialized
        review_identity = staged.interpretation.state.session_identity()
        receipt = staged.training_runtime.capture_read_boundary()
        original = live.study.loaded_data_list[0]
        generation = live.get_view_publication().generation

        def apply():
            live.apply_python_script_study(
                staged.study, expected_publication_generation=generation
            )

        def fail_verification():
            raise RuntimeError("forced training publication failure")

        with monkeypatch.context() as patch:
            patch.setattr(live, "_verify_script_replacement", fail_verification)
            with pytest.raises(
                RuntimeError, match="forced training publication failure"
            ):
                apply()
        assert live.study.loaded_data_list[0] is original
        assert not live.study.datasets and live.study.trainer is None
        assert live.get_view_publication().generation == generation
        assert staged.study.trainer is trainer and staged.study.epoch_data is epoch
        assert staged.interpretation.state.session_identity_is_current(review_identity)
        assert staged.training_runtime.saliency_status() == status
        assert staged.get_state().dataset == split

        apply()
        assert staged.study.trainer is None
        assert staged.study.epoch_data is None and not staged.study.datasets
        staged_session.close()
        assert live.study.epoch_data is epoch and live.study.datasets[0] is dataset
        assert live.study.trainer is trainer
        assert live.training_runtime.capture_read_boundary() == receipt
        assert live.training_runtime.saliency_status().run == status.run
        assert live.get_state().dataset == split
        evaluated = live.execute(EvaluateCommand())
        assert evaluated.ok and evaluated.diagnostics["finished_run_count"] == 1
        assert set(record.gradient) == {0, 1}
        assert live.wait_for_background_tasks(timeout=5)
    finally:
        staged_session.close()
        live_session.close()


def test_configured_study_before_import_roundtrips_and_cannot_silently_clear_eeg(
    tmp_path,
):
    from contextlib import closing

    from XBrainLab.scripting.execution import build_script_session

    with closing(Session()) as configured:
        configured.configure_training(
            model="EEGNet",
            epochs=3,
            batch_size=2,
            learning_rate=0.002,
            seed=42,
            device="cpu",
            output_dir=tmp_path / "training",
        )
        configured.configure_saliency(
            methods=["SmoothGrad"], method_params={"SmoothGrad": {"nt_samples": 2}}
        )
        origin = get_application_service(configured.study)
        source, blocker = origin.get_python_script_preview()
        assert not blocker, blocker
        assert "session.import_data(" not in source and "EEG_SOURCE" not in source
        assert ".configure_training(" in source and ".configure_saliency(" in source
        assert ".train(" not in source and ".compute_saliency(" not in source
        with (
            closing(build_script_session(source)) as staged,
            closing(Session()) as destination,
        ):
            live = get_application_service(destination.study)
            path = tmp_path / "active-raw.fif"
            _write_eeg(path)
            destination.import_data(path, choices={"skip_labels": True}, confirmed=True)
            generation = live.get_view_publication().generation
            with pytest.raises(ConfirmationRequiredError):
                live.apply_python_script_study(
                    staged.study, expected_publication_generation=generation
                )
            assert destination.study.loaded_data_list[0].get_filepath() == str(path)
            live.apply_python_script_study(
                staged.study, expected_publication_generation=generation, confirmed=True
            )
            assert (
                not destination.study.loaded_data_list
                and live.get_state().training.has_model
            )
            assert (
                live.get_state().visualization.saliency_params
                == origin.get_state().visualization.saliency_params
            )
            assert live.get_python_script_preview() == (source, "")
        pending = origin.execute(
            ReviewInterpretationCommand(str(path), choices={"skip_labels": True})
        )
        assert pending.ok
        assert origin.get_python_script_preview()[1]
        with closing(Session()) as destination:
            dest = get_application_service(destination.study)
            with pytest.raises(PreconditionError):
                dest.apply_python_script_study(
                    configured.study,
                    expected_publication_generation=dest.get_view_publication().generation,
                )
