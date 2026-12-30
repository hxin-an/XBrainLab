"""A completed Python working session replaces data through the existing application."""

import pytest

from tests.integration import script_study as scripts
from tests.integration.backend.training_inputs import (
    one_epoch,
    write_synthetic_raw_fif,
)
from XBrainLab.backend.application import APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT
from XBrainLab.backend.application import service as application
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    ConfigureTrainingCommand,
    EvaluateCommand,
    NewSessionCommand,
    PreprocessCommand,
    PreviewInterpretationCommand,
    QueryStateCommand,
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
from XBrainLab.backend.application.resource_guard import (
    ResourceConfirmationRequiredError,
    ResourcePreflightResult,
)


@pytest.fixture
def studies(tmp_path):
    with scripts.analysis() as (first, live), scripts.analysis() as (second, staged):
        for index, session in enumerate((first, second)):
            path = tmp_path / f"run-{index}-raw.fif"
            scripts.write_eeg(path)
            session.import_data(
                str(path), choices={"skip_labels": True}, confirmed=True
            )
        second.resample(rate=80)
        yield live, staged


def _configure_training(session, tmp_path):
    session.configure_training(
        model="EEGNet",
        epochs=3,
        batch_size=2,
        learning_rate=0.002,
        seed=42,
        device="cpu",
        output_dir=tmp_path / "training",
    )


@pytest.mark.parametrize("target", ["live", "staged"])
def test_script_transfer_rejects_a_write_on_either_study(studies, monkeypatch, target):
    live, staged = studies
    service = live if target == "live" else staged
    prepare = service.interpretation.prepare_interpretation_discovery
    prior = live.study.loaded_data_list[0]
    incoming = staged.study.loaded_data_list[0]

    def try_transfer(plan):
        with pytest.raises(PreconditionError, match="active operation"):
            scripts.apply_script(live, staged, live.get_view_publication().generation)
        return prepare(plan)

    monkeypatch.setattr(
        service.interpretation, "prepare_interpretation_discovery", try_transfer
    )
    result = service.execute(ScanSourceCommand(str(prior.get_filepath())))
    assert result.ok, result.message
    assert live.study.loaded_data_list[0] is prior
    assert staged.study.loaded_data_list[0] is incoming


@pytest.mark.parametrize("target", ["live", "staged"])
@pytest.mark.parametrize("failed", [False, True])
def test_catalog_scan_from_before_script_transfer_cannot_publish_afterwards(
    tmp_path, monkeypatch, target, failed
):
    path = tmp_path / "previous-raw.fif"
    scripts.write_eeg(path)
    with scripts.analysis() as (_, live), scripts.analysis() as (working, staged):
        _configure_training(working, tmp_path)
        service = live if target == "live" else staged
        prepare = service.interpretation.prepare_interpretation_discovery

        def transfer_before_commit(plan):
            result = prepare(plan)
            scripts.apply_script(live, staged, live.get_view_publication().generation)
            if failed:
                raise OSError("Superseded scan failed")
            return result

        monkeypatch.setattr(
            service.interpretation,
            "prepare_interpretation_discovery",
            transfer_before_commit,
        )
        result = service.execute(ScanSourceCommand(str(path), catalog_only=True))
        diagnostic = (
            "detached_prepare_failed_after_concurrent_change"
            if failed
            else "stale_prepared_interpretation_discovery"
        )
        assert result.failed and result.diagnostics.get(diagnostic), result.message
        assert service.get_state().interpretation.latest_scan_id is None
        scripts.execute(service, ScanSourceCommand(str(path)))


def test_saliency_warning_survives_rollback_but_expires_on_transfer(
    studies, monkeypatch
):
    live, staged = studies
    generation = live.get_view_publication().generation
    warning = ResourcePreflightResult(
        issues=(), warnings=("Low memory",), diagnostics={}
    )

    def pending_token(service):
        # Hold the request and resource estimate constant across recording changes.
        with pytest.raises(ResourceConfirmationRequiredError) as raised:
            service.analysis._saliency_resource_admission.authorize(
                SaliencyCommand(method="Gradient"), {"Gradient": {}}, warning
            )
        preflight = raised.value.diagnostics["resource_preflight"]
        return preflight["confirmation_challenge"]["challenge_id"]

    before = pending_token(live), pending_token(staged)
    assert before[0] != before[1]
    scripts.fail_transfer(monkeypatch, live, staged, generation)
    assert (pending_token(live), pending_token(staged)) == before
    scripts.apply_script(live, staged, generation)
    assert pending_token(live) not in before
    assert pending_token(staged) not in before


def test_run_replaces_recordings_in_existing_service_and_fences_old_actions(studies):
    live, staged = studies
    generation = live.get_view_publication().generation
    before = staged.get_python_script_preview()
    prepared = staged.study.preprocessed_data_list[0]
    scripts.apply_script(live, staged, generation)
    assert scripts.backend(live) is live
    assert live.study.preprocessed_data_list[0] is prepared
    assert live.get_python_script_preview() == before
    assert live.get_view_publication().generation > generation
    assert not staged.study.loaded_data_list
    with pytest.raises(PreconditionError):
        live.check_python_script_run(expected_publication_generation=generation)

    with scripts.analysis() as (equivalent, _):
        equivalent.import_data(
            prepared.get_filepath(), choices={"skip_labels": True}, confirmed=True
        )
        equivalent.resample(rate=80)
        current = live.get_view_publication().generation
        scripts.apply_script(live, equivalent, current)
        assert live.get_view_publication().generation > current
        assert live.get_python_script_preview() == before


def test_run_admission_and_verification_preserve_live_data(studies, monkeypatch):
    live, staged = studies
    assert live.execute(scripts.manual_montage()).ok
    assert live.execute(ConfigureTrainingCommand(model_name="missing")).failed
    before = live.get_view_publication()
    assert before.state.last_error is not None
    generation = before.generation

    previous = live.study.loaded_data_list[0]
    pending = staged.study.loaded_data_list[0]
    with pytest.raises(ConfirmationRequiredError):
        scripts.apply_script(live, staged, generation)
    with pytest.raises(PreconditionError):
        scripts.apply_script(live, staged, generation, confirmed="false")

    def fail(*args, **kwargs):
        raise RuntimeError("forced publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(live._view_coordinator, "refresh_strict", fail)
        with pytest.raises(RuntimeError, match="forced publication failure"):
            scripts.apply_script(live, staged, generation, confirmed=True)
    assert live.study.loaded_data_list[0] is previous
    assert staged.study.loaded_data_list[0] is pending
    assert live.get_view_publication().state.electrode_layout.source == "manual"
    assert live.get_state().last_error == before.state.last_error
    script = scripts.export(live)
    assert "set_electrode_layout(" in script
    assert live.get_view_publication().generation == generation
    scripts.apply_script(live, staged, generation, confirmed=True)
    assert live.get_state().last_error is None
    assert not live.get_python_script_preview()[1]


def test_failed_destination_recovery_does_not_strand_working_session(
    studies, monkeypatch
):
    live, staged = studies
    generation = live.get_view_publication().generation
    prepared = staged.get_view_publication().generation
    original = live.study.loaded_data_list[0]
    incoming = staged.study.preprocessed_data_list[0]

    def unavailable(**kwargs):
        raise RuntimeError("destination unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(live.state_snapshot, "build", unavailable)
        with pytest.raises(RuntimeError, match="destination unavailable"):
            scripts.apply_script(live, staged, generation)
        assert not live.get_view_publication().usable

    # Check admission directly. A view refresh could silently repair a stale source.
    staged.check_python_script_run(expected_publication_generation=prepared)
    assert live.study.loaded_data_list[0] is original
    assert staged.study.preprocessed_data_list[0] is incoming
    recovered = live.get_view_publication()
    assert recovered.usable
    scripts.apply_script(live, staged, recovered.generation)
    assert live.study.preprocessed_data_list[0] is incoming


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
        scripts.apply_script(live, staged, generation)
    assert live.study.loaded_data_list[0] is original


@pytest.mark.parametrize("scheduled_on", ["destination", "source"])
@pytest.mark.parametrize("peer", [False, True])
def test_queued_work_stays_with_original_recordings(
    studies, scheduled_on, peer, request
):
    live, staged = studies
    target = live if scheduled_on == "destination" else staged
    if peer:
        target = application.ApplicationService(target.study)
        request.addfinalizer(target.close)
    original = target.study.preprocessed_data_list[0].get_filepath()
    generation = live.get_view_publication().generation
    command = PreprocessCommand("resample", rate=60)
    target.begin_owned_operation(command)
    with pytest.raises(PreconditionError, match="active operation"):
        scripts.apply_script(live, staged, generation)
    (pending,) = target.owned_work.active_snapshots()
    assert target.execute(command, operation_id=pending.operation_id).ok
    recording = target.study.preprocessed_data_list[0]
    assert recording.get_filepath() == original
    assert recording.get_mne().info["sfreq"] == 60


def test_script_observer_can_read_but_cannot_replace_either_study(studies):
    live, staged = studies
    incoming = staged.study.preprocessed_data_list[0]
    observed, conflicts = [], []

    def during_delivery(publication):
        if observed:
            return
        observed.append(live.get_view_publication())
        conflicts.extend(
            service.execute(NewSessionCommand(confirmed=True))
            for service in (live, staged)
        )

    live.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, during_delivery)
    scripts.apply_script(live, staged, live.get_view_publication().generation)

    assert observed == [live.get_view_publication()]
    assert len(conflicts) == 2
    assert all(result.diagnostics.get("application_busy") for result in conflicts)
    assert live.study.preprocessed_data_list[0] is incoming
    assert not staged.study.loaded_data_list
    assert live.execute(NewSessionCommand(confirmed=True)).ok


def test_work_cannot_queue_against_either_study_during_script_publication(
    studies, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor

    live, staged = studies
    command = PreprocessCommand("resample", rate=60)
    verify = live._view_coordinator.refresh_strict

    def check_admission():
        for service in (live, staged):
            with pytest.raises(PreconditionError, match="active operation"):
                service.begin_owned_operation(command)

    with ThreadPoolExecutor(max_workers=1) as worker, monkeypatch.context() as patch:

        def verify_while_scheduling():
            worker.submit(check_admission).result(timeout=2)
            return verify()

        patch.setattr(live._view_coordinator, "refresh_strict", verify_while_scheduling)
        scripts.apply_script(live, staged, live.get_view_publication().generation)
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
    scan = scripts.execute(live, ScanSourceCommand(path))
    scan_id = scan.state.interpretation.latest_scan_id
    assert scan_id is not None

    def assert_script_rejected():
        publication = live.get_view_publication()
        with pytest.raises(PreconditionError, match="pending import review"):
            live.check_python_script_run(
                expected_publication_generation=publication.generation,
            )
        with pytest.raises(PreconditionError, match="pending import review"):
            scripts.apply_script(live, staged, publication.generation, confirmed=True)
        assert live.get_view_publication() == publication
        assert live.study.loaded_data_list[0] is original

    assert_script_rejected()
    preview = scripts.execute(
        live,
        PreviewInterpretationCommand(scan_id=scan_id, choices={"skip_labels": True}),
    )
    candidate_id = preview.state.interpretation.latest_candidate_id
    assert candidate_id is not None
    scripts.execute(live, ValidateInterpretationCommand(candidate_id))
    assert_script_rejected()

    scripts.execute(live, ApplyInterpretationCommand(candidate_id, confirmed=True))
    assert live.study.loaded_data_list[0].get_filepath() == path


def test_completed_pipeline_rollback_retry_and_read_after_source_closes(
    tmp_path, monkeypatch
):
    path = write_synthetic_raw_fif(tmp_path)
    with (
        scripts.analysis() as (live_session, live),
        scripts.analysis() as (staged_session, staged),
    ):
        live_session.import_data(path, choices={"skip_labels": True}, confirmed=True)
        scripts.import_motor(staged_session, path, select_events=True)
        staged_session.create_epochs(
            event_names=["left", "right"], start_s=0, end_s=1.3
        )
        scripts.split_trials(staged_session)
        for command in (
            one_epoch(
                tmp_path / "weights",
                model_name="EEGNet",
                seed=42,
                device="cpu",
                evaluation_option="val_acc",
            ),
            TrainCommand(confirmed=True, interactive=False),
            SaliencyCommand(method="Gradient", params={"profile": "recommended"}),
        ):
            scripts.execute(staged, command)
        assert staged.wait_for_background_tasks(timeout=30)
        trainer = staged.study.trainer
        status = staged.training_runtime.saliency_status()
        assert status.phase.value == "succeeded"
        assert trainer is not None
        record = trainer.get_training_plan_holders()[0].get_plans()[0].get_eval_record()
        assert record is not None and set(record.gradient) == {0, 1}
        epoch, dataset = staged.study.epoch_data, staged.study.datasets[0]
        split = staged.get_state().dataset
        assert split.split_materialized
        review_identity = staged.interpretation.state.session_identity()
        receipt = staged.training_runtime.capture_read_boundary()
        original = live.study.loaded_data_list[0]
        generation = live.get_view_publication().generation

        scripts.fail_transfer(monkeypatch, live, staged, generation)
        assert live.study.loaded_data_list[0] is original
        assert not live.study.datasets and live.study.trainer is None
        assert live.get_view_publication().generation == generation
        assert staged.study.trainer is trainer and staged.study.epoch_data is epoch
        assert staged.interpretation.state.session_identity_is_current(review_identity)
        assert staged.training_runtime.saliency_status() == status
        assert staged.get_state().dataset == split

        scripts.apply_script(live, staged, generation)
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


def test_configured_study_before_import_roundtrips_and_cannot_silently_clear_eeg(
    tmp_path,
):
    with scripts.analysis() as (configured, origin):
        _configure_training(configured, tmp_path)
        configured.configure_saliency(
            methods=["SmoothGrad"], method_params={"SmoothGrad": {"nt_samples": 2}}
        )
        source = scripts.export(origin)
        assert "session.import_data(" not in source and "EEG_SOURCE" not in source
        assert ".configure_training(" in source and ".configure_saliency(" in source
        assert ".train(" not in source and ".compute_saliency(" not in source
        with (
            scripts.analysis(source) as (staged, _),
            scripts.analysis() as (destination, live),
        ):
            path = tmp_path / "active-raw.fif"
            scripts.write_eeg(path)
            destination.import_data(path, choices={"skip_labels": True}, confirmed=True)
            generation = live.get_view_publication().generation
            with pytest.raises(ConfirmationRequiredError):
                scripts.apply_script(live, staged, generation)
            assert destination.study.loaded_data_list[0].get_filepath() == str(path)
            scripts.apply_script(live, staged, generation, confirmed=True)
            assert (
                not destination.study.loaded_data_list
                and live.get_state().training.has_model
            )
            assert (
                live.get_state().visualization.saliency_params
                == origin.get_state().visualization.saliency_params
            )
            assert live.get_python_script_preview() == (source, "")
        scripts.execute(
            origin,
            ReviewInterpretationCommand(str(path), choices={"skip_labels": True}),
        )
        assert origin.get_python_script_preview()[1]
        with scripts.analysis() as (_, dest), pytest.raises(PreconditionError):
            scripts.apply_script(
                dest, configured, dest.get_view_publication().generation
            )


@pytest.mark.parametrize("changed", ["source", "destination"])
@pytest.mark.parametrize("closed", [False, True])
def test_script_transfer_rechecks_shared_study_before_replacement(changed, closed):
    with scripts.analysis() as (_, live), scripts.analysis() as (_, staged):
        scripts.execute(
            staged,
            ConfigureTrainingCommand(
                epoch=2, batch_size=4, learning_rate=0.001, device="cpu"
            ),
        )
        generation = live.get_view_publication().generation
        target = staged if changed == "source" else live
        other = application.ApplicationService(target.study)
        try:
            scripts.execute(other, ConfigureTrainingCommand(model_name="EEGNet"))
            if closed:
                other.close()
                assert target.get_state().training.has_model
                assert target.execute(
                    ConfigureTrainingCommand(model_name="missing")
                ).failed
            with pytest.raises(PreconditionError):
                scripts.apply_script(live, staged, generation)
            assert target.get_state().training.has_model
            assert not live.get_state().training.has_training_option
        finally:
            other.close()


def test_script_transfer_allows_a_peer_read_of_the_staged_session(studies):
    live, staged = studies
    peer = application.ApplicationService(staged.study)
    try:
        assert peer.execute(QueryStateCommand()).ok
        expected = staged.study.loaded_data_list[0]
        scripts.apply_script(
            live, staged, live.get_view_publication().generation, confirmed=True
        )
        assert live.study.loaded_data_list[0] is expected
    finally:
        peer.close()
