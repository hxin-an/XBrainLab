"""Python exports follow committed Study data across the command boundary."""

import ast
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

import mne
import numpy as np
import pytest

from tests.integration.backend.test_application_service_workflow import (
    _write_synthetic_raw_fif,
)
from tests.integration.io.test_bids_epoch_duration_handoff import (
    _apply_duration_review_bids_run,
    _write_duration_review_bids_run,
)
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    ApplyMontageCommand,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    NewSessionCommand,
    PreprocessCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    ResetPreprocessCommand,
    ReviewInterpretationCommand,
    SaveDatasetSplitCommand,
    SaveInterpretationRecipeCommand,
    TrainCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.errors import ApplicationError, PreconditionError
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.training_snapshot import training_option_snapshot
from XBrainLab.backend.study import Study
from XBrainLab.scripting.execution import ScriptExecutionError, build_script_session


def _exported_source_path(script: str) -> Path:
    assignments = [
        statement.value
        for statement in ast.parse(script).body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id == "EEG_SOURCE" for t in statement.targets
        )
    ]
    (path,) = assignments
    return Path(ast.literal_eval(path))


def _write_eeg(path: Path) -> None:
    signal = np.sin(np.arange(2000) / 33)[None, :] * 1e-6
    mne.io.RawArray(
        np.vstack([signal, signal * 2, signal * 3]),
        mne.create_info(["C3", "Cz", "C4"], 200.0, ch_types="eeg"),
        verbose=False,
    ).save(path, verbose=False)


def test_preview_tracks_committed_data_through_review_failure_and_reset(tmp_path):
    study = Study()
    service = get_application_service(study)
    first = tmp_path / "one's-raw.fif"
    second = tmp_path / "two-raw.fif"
    _write_eeg(first)
    _write_eeg(second)

    def execute(command):
        result = service.execute(command)
        assert result.success, result.message

    try:
        assert service.get_python_script_preview()[1]
        assert "interpretation" not in vars(service)
        execute(ReviewInterpretationCommand(str(first), choices={"skip_labels": True}))
        assert service.get_python_script_preview()[1]
        execute(ApplyInterpretationCommand(confirmed=True))
        imported, blocker = service.get_python_script_preview()
        assert not blocker
        compile(imported, "<script preview>", "exec")
        assert _exported_source_path(imported) == first
        assert "sha256" not in imported

        execute(PreprocessCommand("bandpass", low_freq=1, high_freq=40))
        execute(PreprocessCommand("resample", rate=100))
        ready = service.get_python_script_preview()
        assert not ready[1]
        source = ready[0]
        assert source.count(first.name) == 1
        assert _exported_source_path(source) == first
        assert "selected_eeg_files" not in source
        assert "load_reviewed_recordings" not in source
        assert source.index("session.import_data(") < source.index(".filter(")
        assert source.index(".filter(") < source.index(".resample(")
        assert not service.execute(
            PreprocessCommand("bandpass", low_freq=1, high_freq=88)
        ).success
        cancelled = PreprocessCommand("resample", rate=80)
        operation = service.begin_owned_operation(cancelled)
        assert service.get_python_script_preview()[1]
        assert service.cancel_owned_operation(operation.operation_id)
        assert not service.execute(
            cancelled, operation_id=operation.operation_id
        ).success
        execute(QueryStateCommand())
        execute(ReviewInterpretationCommand(str(second), choices={"skip_labels": True}))
        assert service.get_python_script_preview() == ready

        execute(PreprocessCommand("normalize", method="zscore"))
        source, blocker = service.get_python_script_preview()
        assert not blocker and ".normalize(" in source
        execute(ResetPreprocessCommand(confirmed=True))
        assert service.wait_for_background_tasks(timeout=5)
        assert service.get_python_script_preview() == (imported, "")
        execute(ApplyInterpretationCommand(confirmed=True))
        replaced, blocker = service.get_python_script_preview()
        assert not blocker
        assert _exported_source_path(replaced) == second and first.name not in replaced
        recording = study.preprocessed_data_list[0]
        identity = recording.get_source_content_identity()
        assert identity is not None
        recording.set_source_content_identity({**identity, "sha256": "0" * 64})
        assert "source identity" in service.get_python_script_preview()[1]
        recording.set_source_content_identity(identity)
        execute(
            ApplyMontageCommand(
                channels=["C3", "Cz", "C4"],
                positions=[(-0.07, 0.0, 0.0), (0.0, 0.07, 0.0), (0.07, 0.0, 0.0)],
            )
        )
        assert "session.set_electrode_layout(" in service.get_python_script_preview()[0]
        assert not service.get_python_script_preview()[1]
        execute(UpdateMetadataCommand(index=0, subject="changed"))
        assert "set_recording_metadata(" in service.get_python_script_preview()[0]
        assert not service.get_python_script_preview()[1]
        execute(NewSessionCommand(confirmed=True))
        assert service.get_python_script_preview()[1]
    finally:
        service.close()


def test_duration_review_epochs_export_with_live_confirmation_and_imported_epochs_replay(
    tmp_path,
):
    root = tmp_path / "bids"
    eeg, events = _write_duration_review_bids_run(root)
    session = Session()
    study = session.study
    service = get_application_service(study)
    try:
        _, command = _apply_duration_review_bids_run(
            service, bids_root=root, eeg_path=eeg, events_path=events
        )
        assert service.wait_for_background_tasks(timeout=5)
        kwargs = {
            "event_names": command.event_ids,
            "start_s": command.t_min,
            "end_s": command.t_max,
        }
        with pytest.raises(ApplicationError) as challenged:
            session.create_epochs(**kwargs)
        requirement = challenged.value.diagnostics["confirmation_requirement"]
        assert requirement["code"] == "bids_duration_review"
        session.create_epochs(**kwargs, confirmation_receipt=requirement["receipt"])
        session.configure_training(model="EEGNet")
        assert not service.execute(PreprocessCommand("resample", rate=80)).ok
        source, blocker = service.get_python_script_preview()
        assert not blocker, blocker
        assert (
            requirement["receipt"] not in source
            and "confirmation_receipt=" not in source
        )
        assert source.index(".create_epochs(") < source.index(".configure_training(")
        with pytest.raises(ScriptExecutionError) as unreviewed:
            build_script_session(source)
        assert requirement["message"] in str(unreviewed.value)
        path = tmp_path / "pre-epoched-epo.fif"
        study.preprocessed_data_list[0].get_mne().save(path, verbose=False)
        with closing(Session()) as live:
            receiver = get_application_service(live.study)
            receiver.apply_python_script_study(
                study,
                expected_publication_generation=receiver.get_view_publication().generation,
            )
            assert receiver.get_state().epoch.epoch_count == 2
            assert receiver.get_python_script_preview() == (source, "")

        assert service.execute(NewSessionCommand(confirmed=True)).ok
        assert service.execute(
            ReviewInterpretationCommand(str(path), choices={"skip_labels": True})
        ).ok
        result = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert result.ok, result.message
        assert result.state.epoch.exists
        source, blocker = service.get_python_script_preview()
        assert not blocker
        assert _exported_source_path(source) == path
    finally:
        service.close()


@pytest.mark.parametrize("saliency_before_append", [True, False])
def test_complete_script_replays_epochs_split_training_and_saliency(
    tmp_path, saliency_before_append
):
    session = Session()
    service = get_application_service(session.study)
    try:
        session.import_data(
            _write_synthetic_raw_fif(tmp_path),
            choices={
                "label_carrier": "embedded_events",
                "event_roles": {"internal_events": "class cue"},
                "class_map": {"1": "left", "2": "right"},
            },
            confirmed=True,
        )
        session.create_epochs(event_names=["left", "right"], start_s=0.0, end_s=1.3)
        # Preserve a desktop count-based split before replacing it with a ratio.
        assert service.execute(
            SaveDatasetSplitCommand(
                split_config={
                    "train_type": "Full Data",
                    "is_cross_validation": False,
                    "test_splitters": [
                        {"split_type": "By Trial", "split_unit": "Number", "value": "2"}
                    ],
                }
            )
        ).ok
        prefix, blocker = service.get_python_script_preview()
        assert not blocker and "test_count=2" in prefix
        session.split_data(
            training_mode="full_data",
            test_by="trial",
            test_ratio=0.25,
            validation_by="trial",
            validation_ratio=0.25,
            seed=123,
        )
        before_training, blocker = service.get_python_script_preview()
        assert not blocker and ".train(" not in before_training
        session.train(
            model="EEGNet (XBrainLab)",
            epochs=1,
            batch_size=2,
            learning_rate=0.001,
            seed=7,
            device="cpu",
            output_dir=tmp_path / "training",
        )
        methods = ["Gradient", "Gradient * Input"]
        if saliency_before_append:
            session.compute_saliency(methods=methods)
        else:
            # The next round has two repeats and its own seeds and optimizer.
            configured = service.execute(
                ConfigureTrainingCommand(
                    epoch=1,
                    batch_size=4,
                    learning_rate=0.002,
                    optimizer="SGD",
                    seed=42,
                    repeat=2,
                    device="cpu",
                    output_dir=str(tmp_path / "next"),
                )
            )
            assert configured.ok, configured.message
        # Start Training in the desktop appends a round with the saved settings.
        started = service.execute(TrainCommand(confirmed=True))
        assert started.ok, started.message
        assert service.wait_for_background_tasks(
            timeout=60,
            training_handoff_generation=started.diagnostics[
                "training_handoff_generation"
            ],
        )
        if not saliency_before_append:
            before_saliency, blocker = service.get_python_script_preview()
            assert not blocker and ".compute_saliency(" not in before_saliency
            session.compute_saliency(methods=methods)
        original = service.get_state()
        run_count = 2 if saliency_before_append else 3
        assert original.training.finished_run_count == run_count
        exported, blocker = service.get_python_script_preview()
        assert not blocker, blocker
        assert exported.count("session.train(") == 2
        saliency_call = exported.index("session.compute_saliency(")
        assert exported.index("session.train(") < saliency_call
        assert (
            saliency_call < exported.rindex("session.train(")
        ) == saliency_before_append
        assert ".evaluation_metrics(" not in exported
        assert "EEGNet (XBrainLab)" in exported
        replay = build_script_session(exported)
        try:
            again, blocker = get_application_service(
                replay.study
            ).get_python_script_preview()
            assert not blocker and again == exported
            assert session.study.epoch_data is not None
            assert replay.study.epoch_data is not None
            np.testing.assert_array_equal(
                session.study.epoch_data.get_data(), replay.study.epoch_data.get_data()
            )
            for split in ("train_mask", "val_mask", "test_mask"):
                np.testing.assert_array_equal(
                    getattr(replay.study.datasets[0], split),
                    getattr(session.study.datasets[0], split),
                )
            replay_service = get_application_service(replay.study)
            for fold, (actual, expected) in enumerate(
                zip(
                    replay_service.training_runtime.training_plan_holders(),
                    service.training_runtime.training_plan_holders(),
                    strict=True,
                ),
                start=1,
            ):
                assert training_option_snapshot(
                    actual.option
                ) == training_option_snapshot(expected.option)
                for run in range(1, expected.option.repeat_num + 1):
                    assert replay.evaluation_metrics(
                        fold=fold, run=run
                    ) == session.evaluation_metrics(fold=fold, run=run)
            repeated = replay_service.get_state()
            assert repeated.training.terminal_outcome.successful
            assert repeated.training.finished_run_count == run_count
            assert (
                repeated.visualization.post_training_saliency.phase
                == original.visualization.post_training_saliency.phase
            )
            assert repeated.visualization.post_training_saliency.methods == (
                () if saliency_before_append else tuple(methods)
            )
            assert (
                repeated.visualization.saliency_coverage
                == original.visualization.saliency_coverage
            )
            assert [
                [item.method for item in run.methods if item.available]
                for run in repeated.visualization.saliency_coverage
            ] == ([methods, []] if saliency_before_append else [methods] * run_count)
        finally:
            replay.close()
        # A later draft is restored after the completed rounds.
        assert service.execute(ConfigureTrainingCommand(model_name="SCCNet")).ok
        changed, blocker = service.get_python_script_preview()
        assert (
            not blocker and "SCCNet" in changed.split("session.configure_training(")[-1]
        )
    finally:
        session.close()


@pytest.fixture
def same_name_recipes(tmp_path: Path) -> list[Path]:
    fixtures = Path(__file__).resolve().parents[2] / "fixtures/data/multiformat"
    paths = []
    for name in ["A01T-mini-real_raw.fif", "A01T-mini-real-epo.fif"]:
        folder = tmp_path / name
        folder.mkdir()
        path = folder / "review.json"
        with closing(Session()) as writer:
            writer.import_data(
                fixtures / name, choices={"skip_labels": True}, confirmed=True
            )
            result = get_application_service(writer.study).execute(
                SaveInterpretationRecipeCommand(str(path))
            )
            assert result.ok, result.message
        paths.append(path)
    return paths


def test_relative_recipe_replays_original_eeg_after_chdir(
    same_name_recipes, monkeypatch
):
    original, other = same_name_recipes
    with closing(Session()) as session:
        monkeypatch.chdir(original.parent)
        session.load_recipe(original.name, confirmed=True)
        exported, blocker = get_application_service(
            session.study
        ).get_python_script_preview()
        assert not blocker, blocker
        monkeypatch.chdir(other.parent)
        with closing(build_script_session(exported)) as replay:
            expected = session.study.loaded_data_list[0]
            actual = replay.study.loaded_data_list[0]
            assert actual.get_filepath() == expected.get_filepath()
            np.testing.assert_array_equal(
                actual.get_mne().get_data(), expected.get_mne().get_data()
            )
        assert get_application_service(session.study).get_python_script_preview() == (
            exported,
            "",
        )


def test_recipe_export_survives_saving_copies_and_reviewing_another_recipe(
    same_name_recipes,
):
    original, other = same_name_recipes
    with closing(Session()) as session:
        session.load_recipe(original, confirmed=True)
        service = get_application_service(session.study)
        exported, blocker = service.get_python_script_preview()
        assert not blocker, blocker
        for name in ["copy-1.json", "copy-2.json"]:
            saved = service.execute(
                SaveInterpretationRecipeCommand(str(original.with_name(name)))
            )
            assert saved.ok, saved.message
        assert service.get_python_script_preview() == (exported, "")
        pending = service.execute(ReloadInterpretationRecipeCommand(str(other)))
        assert pending.ok, pending.message
        assert service.get_python_script_preview() == (exported, "")
        original.unlink()
        assert "unavailable" in service.get_python_script_preview()[1]
        applied = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert applied.ok, applied.message
        replacement, blocker = service.get_python_script_preview()
        assert not blocker and replacement != exported
        with closing(build_script_session(replacement)) as replay:
            assert get_application_service(replay.study).get_state().epoch.exists


@pytest.mark.parametrize("action", ["preview", "replace"])
def test_edit_during_recipe_read_discards_stale_script(
    same_name_recipes, monkeypatch, action
):
    original, _ = same_name_recipes
    reading, resume = Event(), Event()
    open_file = Path.open

    def delayed_open(path, *args, **kwargs):
        if path == original and args == ("rb",):
            reading.set()
            assert resume.wait(timeout=10)
        return open_file(path, *args, **kwargs)

    with closing(Session()) as staged, closing(Session()) as live:
        staged.load_recipe(original, confirmed=True)
        source = get_application_service(staged.study)
        destination = get_application_service(live.study)
        assert source.wait_for_background_tasks(timeout=5)
        generation = destination.get_view_publication().generation
        monkeypatch.setattr(Path, "open", delayed_open)
        with ThreadPoolExecutor(max_workers=1) as worker:
            if action == "replace":
                future = worker.submit(
                    destination.apply_python_script_study,
                    staged.study,
                    expected_publication_generation=generation,
                )
            else:
                future = worker.submit(source.get_python_script_preview)
            try:
                assert reading.wait(timeout=10)
                for service in (source, destination):
                    service.check_python_script_run(
                        expected_publication_generation=service.get_view_publication().generation,
                        confirmed=True,
                    )
                assert source.execute(NewSessionCommand(confirmed=True)).ok
            finally:
                resume.set()
            if action == "replace":
                with pytest.raises(PreconditionError):
                    future.result(timeout=5)
                assert destination.get_view_publication().generation == generation
            else:
                script, blocker = future.result(timeout=5)
                assert not script and blocker
            assert not staged.study.loaded_data_list and not live.study.loaded_data_list


def test_recipe_exports_follow_script_replacement_rollback_retry_and_reset(
    same_name_recipes, monkeypatch
):
    first, second = same_name_recipes
    with closing(Session()) as live, closing(Session()) as staged:
        live.load_recipe(first, confirmed=True)
        staged.load_recipe(second, confirmed=True)
        service = get_application_service(live.study)
        assert service.wait_for_background_tasks(timeout=5)
        assert get_application_service(staged.study).wait_for_background_tasks(
            timeout=5
        )
        generation = service.get_view_publication().generation
        before, pending = (
            service.get_python_script_preview(),
            get_application_service(staged.study).get_python_script_preview(),
        )
        assert not before[1] and not pending[1] and before != pending

        def fail_verification():
            raise RuntimeError("recipe transfer verification failed")

        with monkeypatch.context() as patch:
            patch.setattr(service, "_verify_script_replacement", fail_verification)
            with pytest.raises(
                RuntimeError, match="recipe transfer verification failed"
            ):
                service.apply_python_script_study(
                    staged.study, expected_publication_generation=generation
                )
        assert service.get_python_script_preview() == before
        assert (
            get_application_service(staged.study).get_python_script_preview() == pending
        )
        service.apply_python_script_study(
            staged.study, expected_publication_generation=generation
        )
        assert service.get_python_script_preview() == pending
        assert not get_application_service(staged.study).get_python_script_preview()[0]
        assert service.execute(NewSessionCommand(confirmed=True)).ok
        assert not service.get_python_script_preview()[0]


def test_recipe_derived_bids_script_keeps_recipe_and_rechecks_sources(tmp_path):
    root = tmp_path / "bids"
    eeg, events = _write_duration_review_bids_run(root)
    recipe = tmp_path / "import.json"
    with closing(Session()) as session, closing(Session()) as restored:
        service = get_application_service(session.study)
        _apply_duration_review_bids_run(
            service, bids_root=root, eeg_path=eeg, events_path=events
        )
        assert service.execute(SaveInterpretationRecipeCommand(str(recipe))).ok
        restored.load_recipe(recipe, confirmed=True)
        exported, blocker = get_application_service(
            restored.study
        ).get_python_script_preview()
        assert not blocker, blocker
        assert "session.load_recipe(IMPORT_RECIPE" in exported
        assert "recipe_id" not in exported
        with closing(build_script_session(exported)) as replay:
            assert get_application_service(
                replay.study
            ).get_python_script_preview() == (exported, "")
            original = restored.study.loaded_data_list[0]
            repeated = replay.study.loaded_data_list[0]
            np.testing.assert_array_equal(
                original.get_event_list()[0], repeated.get_event_list()[0]
            )
            assert original.get_event_list()[1] == repeated.get_event_list()[1]
        # The export still exercises the recipe owner's source-drift check on replay.
        events.write_text(events.read_text() + "\n")
        with pytest.raises(ScriptExecutionError, match="recipe inputs changed"):
            build_script_session(exported)
        # A different valid recipe at the same path must not be exported as this one.
        changed = json.loads(recipe.read_text(encoding="utf-8"))
        changed["selected_eeg_files"] = [str(tmp_path / "other.edf")]
        recipe.write_text(json.dumps(changed), encoding="utf-8")
        assert (
            "recipe has changed"
            in get_application_service(restored.study).get_python_script_preview()[1]
        )
        changed["metadata"] = [None]
        recipe.write_text(json.dumps(changed), encoding="utf-8")
        assert (
            "cannot be read"
            in get_application_service(restored.study).get_python_script_preview()[1]
        )


@pytest.mark.parametrize("standard", [False, True])
def test_preprocess_history_replays_signals_events_and_deferred_normalization(
    tmp_path, standard
):
    with closing(Session()) as desktop:
        desktop.import_data(
            _write_synthetic_raw_fif(tmp_path),
            choices={
                "label_carrier": "embedded_events",
                "event_roles": {"internal_events": "class cue"},
                "class_map": {"1": "left", "2": "right"},
            },
            confirmed=True,
        )
        service = get_application_service(desktop.study)
        if standard:
            commands = [
                PreprocessCommand(
                    "standard",
                    low_freq=1,
                    high_freq=40,
                    notch_freq=50,
                    rate=100,
                    channels=["EEG0", "EEG2"],
                    method="zscore",
                )
            ]
        else:
            commands = [
                PreprocessCommand("notch", notch_freq=50),
                PreprocessCommand("bandpass", low_freq=2, high_freq=38, notch_freq=50),
                PreprocessCommand("rereference", method="average"),
                PreprocessCommand("rereference", channels=["EEG1", "EEG3"]),
                PreprocessCommand("normalize", method="minmax"),
            ]
        for command in commands:
            result = service.execute(command)
            assert result.ok, result.message
        raw = desktop.study.preprocessed_data_list[0]
        assert raw.get_runtime_detail("normalization")["status"] == "pending"
        event_codes = raw.get_event_list()[1]
        result = service.execute(CreateEpochCommand(0, 0.5, event_ids=event_codes))
        assert result.ok, result.message
        row = desktop.study.preprocessed_data_list[0]
        assert row.get_runtime_detail("normalization")["status"] == "applied"
        values = row.get_mne().get_data()
        if standard:
            np.testing.assert_allclose(values.mean(axis=-1), 0, atol=1e-7)
            np.testing.assert_allclose(values.std(axis=-1), 1, atol=1e-6)
        else:
            np.testing.assert_allclose(values.min(axis=-1), 0, atol=1e-7)
            np.testing.assert_allclose(values.max(axis=-1), 1, atol=1e-6)
        source, blocker = service.get_python_script_preview()
        assert not blocker, blocker
        with closing(build_script_session(source)) as replay:
            actual = replay.study.preprocessed_data_list[0]
            np.testing.assert_array_equal(
                actual.get_mne().get_data(), row.get_mne().get_data()
            )
            np.testing.assert_array_equal(actual.get_mne().events, row.get_mne().events)
            assert actual.get_mne().event_id == row.get_mne().event_id
            assert actual.get_preprocess_history() == row.get_preprocess_history()
            assert actual.get_runtime_detail("normalization") == row.get_runtime_detail(
                "normalization"
            )

        # Raw processing not represented by a public command cannot be replayed.
        row.add_preprocess("untracked local edit")
        assert "additional preprocessing" in service.get_python_script_preview()[1]


def test_imported_epochs_keep_the_desktop_preprocessing_lock_in_python(tmp_path):
    path = tmp_path / "start-epo.fif"
    values = np.arange(60, dtype=float).reshape(3, 2, 10)
    mne.EpochsArray(
        values, mne.create_info(["C3", "C4"], 100, "eeg"), verbose=False
    ).save(path, verbose=False)
    with closing(Session()) as desktop:
        desktop.import_data(path, choices={"skip_labels": True}, confirmed=True)
        service = get_application_service(desktop.study)
        result = service.execute(PreprocessCommand("normalize", method="minmax"))
        assert result.failed
        with pytest.raises(ApplicationError, match="Reset the session") as blocked:
            desktop.normalize("minmax")
        assert str(blocked.value) == result.message
        source, blocker = service.get_python_script_preview()
        assert not blocker and ".normalize(" not in source
        with closing(build_script_session(source)) as replay:
            np.testing.assert_array_equal(
                replay.study.preprocessed_data_list[0].get_mne().get_data(),
                values,
            )
