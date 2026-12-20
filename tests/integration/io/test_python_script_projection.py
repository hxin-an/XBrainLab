"""Python exports follow committed Study data across the command boundary."""

import ast
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import mne
import numpy as np
import pytest

from tests.integration import script_study as scripts
from tests.integration.backend.training_inputs import (
    write_synthetic_raw_fif,
)
from tests.integration.io.test_bids_epoch_duration_handoff import (
    _apply_duration_review_bids_run,
)
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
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
from XBrainLab.backend.application.training_snapshot import training_option_snapshot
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


def test_preview_tracks_committed_data_through_review_failure_and_reset(tmp_path):
    first = tmp_path / "one's-raw.fif"
    second = tmp_path / "two-raw.fif"
    scripts.write_eeg(first)
    scripts.write_eeg(second)

    with scripts.analysis() as (session, service):
        study = session.study
        assert service.get_python_script_preview()[1]
        assert service._recordings.interpretation is None
        scripts.execute(
            service,
            ReviewInterpretationCommand(str(first), choices={"skip_labels": True}),
        )
        assert service.get_python_script_preview()[1]
        scripts.execute(service, ApplyInterpretationCommand(confirmed=True))
        imported = scripts.export(service)
        compile(imported, "<script preview>", "exec")
        assert _exported_source_path(imported) == first
        assert "sha256" not in imported

        scripts.execute(
            service, PreprocessCommand("bandpass", low_freq=1, high_freq=40)
        )
        scripts.execute(service, PreprocessCommand("resample", rate=100))
        source = scripts.export(service)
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
        scripts.execute(service, QueryStateCommand())
        scripts.execute(
            service,
            ReviewInterpretationCommand(str(second), choices={"skip_labels": True}),
        )
        assert scripts.export(service) == source

        scripts.execute(service, PreprocessCommand("normalize", method="zscore"))
        source = scripts.export(service)
        assert ".normalize(" in source
        scripts.execute(service, ResetPreprocessCommand(confirmed=True))
        assert service.wait_for_background_tasks(timeout=5)
        assert service.get_python_script_preview() == (imported, "")
        scripts.execute(service, ApplyInterpretationCommand(confirmed=True))
        replaced = scripts.export(service)
        assert _exported_source_path(replaced) == second and first.name not in replaced
        recording = study.preprocessed_data_list[0]
        identity = recording.get_source_content_identity()
        assert identity is not None
        recording.set_source_content_identity({**identity, "sha256": "0" * 64})
        assert "source identity" in service.get_python_script_preview()[1]
        recording.set_source_content_identity(identity)
        scripts.execute(service, scripts.manual_montage())
        assert "session.set_electrode_layout(" in scripts.export(service)
        scripts.execute(service, UpdateMetadataCommand(index=0, subject="changed"))
        assert "set_recording_metadata(" in scripts.export(service)
        scripts.execute(service, NewSessionCommand(confirmed=True))
        assert service.get_python_script_preview()[1]


def test_duration_review_epochs_export_with_live_confirmation_and_imported_epochs_replay(
    tmp_path,
):
    root = tmp_path / "bids"
    with scripts.analysis() as (session, service):
        study = session.study
        _, command = _apply_duration_review_bids_run(service, root)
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
        source = scripts.export(service)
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
        with scripts.analysis() as (_, receiver):
            receiver.apply_python_script_study(
                study,
                expected_publication_generation=receiver.get_view_publication().generation,
            )
            assert receiver.get_state().epoch.epoch_count == 2
            assert receiver.get_python_script_preview() == (source, "")

        scripts.execute(service, NewSessionCommand(confirmed=True))
        assert service.execute(
            ReviewInterpretationCommand(str(path), choices={"skip_labels": True})
        ).ok
        result = scripts.execute(service, ApplyInterpretationCommand(confirmed=True))
        assert result.state.epoch.exists
        source = scripts.export(service)
        assert _exported_source_path(source) == path


def test_script_replays_validation_saliency_without_replacing_test_metrics(tmp_path):
    with scripts.analysis() as (session, service):
        scripts.import_motor(session, write_synthetic_raw_fif(tmp_path))
        session.create_epochs(event_names=["left", "right"], start_s=0.0, end_s=1.3)
        session.split_data(
            training_mode="full_data",
            test_by="trial",
            test_count=1,
            validation_by="trial",
            validation_count=3,
            seed=123,
        )
        scripts.train_eegnet(session, tmp_path / "training", seed=7)
        session.compute_saliency(methods=["Gradient"])
        exported = scripts.export(service)
        assert "session.compute_saliency(" in exported
        with scripts.analysis(exported) as (replayed, _):
            for current in (session, replayed):
                assert current.evaluation_metrics()["macro_avg"]["support"] == 1
                trainer = current.study.trainer
                assert trainer is not None
                (plan,) = trainer.get_training_plan_holders()
                (record,) = plan.get_plans()
                saliency = record.get_saliency_eval_record()
                assert (
                    saliency is not None and saliency.evaluation_split == "validation"
                )


@pytest.mark.parametrize("saliency_before_append", [True, False])
def test_complete_script_replays_epochs_split_training_and_saliency(
    tmp_path, monkeypatch, saliency_before_append
):
    with scripts.analysis() as (session, service):
        scripts.import_motor(session, write_synthetic_raw_fif(tmp_path))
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
        assert "test_count=2" in scripts.export(service)
        scripts.split_trials(session, seed=123)
        assert ".train(" not in scripts.export(service)
        scripts.train_eegnet(session, tmp_path / "training", seed=7)
        methods = ["Gradient", "Gradient * Input"]
        if saliency_before_append:
            session.compute_saliency(methods=methods)
        else:
            # The next round has two repeats and its own seeds and optimizer.
            scripts.execute(
                service,
                ConfigureTrainingCommand(
                    epoch=1,
                    batch_size=4,
                    learning_rate=0.002,
                    optimizer="SGD",
                    seed=42,
                    repeat=2,
                    device="cpu",
                    output_dir=str(tmp_path / "next"),
                ),
            )
        # Start Training in the desktop appends a round with the saved settings.
        started = scripts.execute(service, TrainCommand(confirmed=True))
        assert service.wait_for_background_tasks(
            timeout=60,
            training_handoff_generation=started.diagnostics[
                "training_handoff_generation"
            ],
        )
        if not saliency_before_append:
            assert ".compute_saliency(" not in scripts.export(service)
            session.compute_saliency(methods=methods)
        original = service.get_state()
        run_count = 2 if saliency_before_append else 3
        assert original.training.finished_run_count == run_count
        exported = scripts.export(service)
        assert exported.count("session.train(") == 2
        saliency_call = exported.index("session.compute_saliency(")
        assert exported.index("session.train(") < saliency_call
        assert (
            saliency_call < exported.rindex("session.train(")
        ) == saliency_before_append
        assert ".evaluation_metrics(" not in exported
        assert "EEGNet (XBrainLab)" in exported
        with scripts.analysis(exported) as (replay, replay_service):
            assert scripts.export(replay_service) == exported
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
            view = repeated.visualization
            saliency = view.post_training_saliency
            assert saliency.phase == original.visualization.post_training_saliency.phase
            assert saliency.methods == (
                () if saliency_before_append else tuple(methods)
            )
            assert view.saliency_coverage == original.visualization.saliency_coverage
            assert [
                [item.method for item in run.methods if item.available]
                for run in view.saliency_coverage
            ] == ([methods, []] if saliency_before_append else [methods] * run_count)
        if not saliency_before_append:
            # The projection must match every repeat by identity, even out of order.
            publication = service.get_view_publication()
            runs = publication.state.visualization.saliency_coverage
            with monkeypatch.context() as patch:
                patch.setattr(
                    service._view_coordinator, "committed_summary", lambda: publication
                )
                runs.reverse()
                assert scripts.export(service) == exported
                last, middle, first = runs
                runs[1] = last
                assert "cannot be replayed" in service.get_python_script_preview()[1]
                runs[1] = middle
                for incomplete in (first, middle, last):
                    methods_before = incomplete.methods.copy()
                    incomplete.methods.clear()
                    assert (
                        "cannot be replayed" in service.get_python_script_preview()[1]
                    )
                    incomplete.methods.extend(methods_before)
                runs.reverse()
        # A later draft is restored after the completed rounds.
        scripts.execute(service, ConfigureTrainingCommand(model_name="SCCNet"))
        assert (
            "SCCNet" in scripts.export(service).split("session.configure_training(")[-1]
        )


@pytest.fixture
def same_name_recipes(tmp_path: Path) -> list[Path]:
    fixtures = Path(__file__).resolve().parents[2] / "fixtures/data/multiformat"
    paths = []
    for name in ["A01T-mini-real_raw.fif", "A01T-mini-real-epo.fif"]:
        folder = tmp_path / name
        folder.mkdir()
        path = folder / "review.json"
        scripts.save_recipe(fixtures / name, path)
        paths.append(path)
    return paths


def test_relative_recipe_replays_original_eeg_after_chdir(
    same_name_recipes, monkeypatch
):
    original, other = same_name_recipes
    with scripts.analysis() as (session, service):
        monkeypatch.chdir(original.parent)
        session.load_recipe(original.name, confirmed=True)
        exported = scripts.export(service)
        monkeypatch.chdir(other.parent)
        with scripts.analysis(exported) as (replay, _):
            expected = session.study.loaded_data_list[0]
            actual = replay.study.loaded_data_list[0]
            assert actual.get_filepath() == expected.get_filepath()
            np.testing.assert_array_equal(
                actual.get_mne().get_data(), expected.get_mne().get_data()
            )
        assert scripts.export(service) == exported


def test_recipe_export_survives_saving_copies_and_reviewing_another_recipe(
    same_name_recipes,
):
    original, other = same_name_recipes
    with scripts.analysis() as (session, service):
        session.load_recipe(original, confirmed=True)
        exported = scripts.export(service)
        for name in ["copy-1.json", "copy-2.json"]:
            scripts.execute(
                service, SaveInterpretationRecipeCommand(str(original.with_name(name)))
            )
        assert service.get_python_script_preview() == (exported, "")
        scripts.execute(service, ReloadInterpretationRecipeCommand(str(other)))
        assert service.get_python_script_preview() == (exported, "")
        original.unlink()
        assert "unavailable" in service.get_python_script_preview()[1]
        scripts.execute(service, ApplyInterpretationCommand(confirmed=True))
        replacement = scripts.export(service)
        assert replacement != exported
        with scripts.analysis(replacement) as (_, replayed):
            assert replayed.get_state().epoch.exists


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

    with (
        scripts.analysis() as (staged, source),
        scripts.analysis() as (live, destination),
    ):
        staged.load_recipe(original, confirmed=True)
        assert source.wait_for_background_tasks(timeout=5)
        generation = destination.get_view_publication().generation
        monkeypatch.setattr(Path, "open", delayed_open)
        with ThreadPoolExecutor(max_workers=1) as worker:
            if action == "replace":
                future = worker.submit(
                    scripts.apply_script, destination, staged, generation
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
                preview = future.result(timeout=5)
                assert preview is not None
                script, blocker = preview
                assert not script and blocker
            assert not staged.study.loaded_data_list and not live.study.loaded_data_list


def test_recipe_exports_follow_script_replacement_rollback_retry_and_reset(
    same_name_recipes, monkeypatch
):
    first, second = same_name_recipes
    with scripts.analysis() as (live, service), scripts.analysis() as (staged, source):
        live.load_recipe(first, confirmed=True)
        staged.load_recipe(second, confirmed=True)
        assert service.wait_for_background_tasks(timeout=5)
        assert source.wait_for_background_tasks(timeout=5)
        generation = service.get_view_publication().generation
        before, pending = scripts.export(service), scripts.export(source)
        assert before != pending

        scripts.fail_transfer(monkeypatch, service, staged, generation)
        assert scripts.export(service) == before
        assert scripts.export(source) == pending
        scripts.apply_script(service, staged, generation)
        assert scripts.export(service) == pending
        assert not source.get_python_script_preview()[0]
        scripts.execute(service, NewSessionCommand(confirmed=True))
        assert not service.get_python_script_preview()[0]


def test_recipe_derived_bids_script_keeps_recipe_and_rechecks_sources(tmp_path):
    root = tmp_path / "bids"
    recipe = tmp_path / "import.json"
    with (
        scripts.analysis() as (_, service),
        scripts.analysis() as (restored, restored_service),
    ):
        _apply_duration_review_bids_run(service, root)
        scripts.execute(service, SaveInterpretationRecipeCommand(str(recipe)))
        restored.load_recipe(recipe, confirmed=True)
        assert restored_service.wait_for_background_tasks(timeout=5)
        exported = scripts.export(restored_service)
        assert "session.load_recipe(IMPORT_RECIPE" in exported
        assert "recipe_id" not in exported
        with scripts.analysis(exported) as (replay, rebuilt):
            assert rebuilt.wait_for_background_tasks(timeout=5)
            assert scripts.export(rebuilt) == exported
            original = restored.study.loaded_data_list[0]
            repeated = replay.study.loaded_data_list[0]
            np.testing.assert_array_equal(
                original.get_event_list()[0], repeated.get_event_list()[0]
            )
            assert original.get_event_list()[1] == repeated.get_event_list()[1]
        # The export still exercises the recipe owner's source-drift check on replay.
        (events,) = root.rglob("*_events.tsv")
        events.write_text(events.read_text() + "\n")
        with pytest.raises(ScriptExecutionError, match="recipe inputs changed"):
            build_script_session(exported)
        # A different valid recipe at the same path must not be exported as this one.
        changed = json.loads(recipe.read_text(encoding="utf-8"))
        changed["selected_eeg_files"] = [str(tmp_path / "other.edf")]
        recipe.write_text(json.dumps(changed), encoding="utf-8")
        assert "recipe has changed" in restored_service.get_python_script_preview()[1]
        changed["metadata"] = [None]
        recipe.write_text(json.dumps(changed), encoding="utf-8")
        assert "cannot be read" in restored_service.get_python_script_preview()[1]


@pytest.mark.parametrize("standard", [False, True])
def test_preprocess_history_replays_signals_events_and_deferred_normalization(
    tmp_path, standard
):
    with scripts.analysis() as (desktop, service):
        scripts.import_motor(desktop, write_synthetic_raw_fif(tmp_path))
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
            scripts.execute(service, command)
        raw = desktop.study.preprocessed_data_list[0]
        pending = raw.get_runtime_detail("normalization")
        assert pending and pending["status"] == "pending"
        event_codes = raw.get_event_list()[1]
        scripts.execute(service, CreateEpochCommand(0, 0.5, event_ids=event_codes))
        row = desktop.study.preprocessed_data_list[0]
        applied = row.get_runtime_detail("normalization")
        assert applied and applied["status"] == "applied"
        expected_epochs = row.get_mne()
        assert isinstance(expected_epochs, mne.BaseEpochs)
        values = expected_epochs.get_data()
        assert isinstance(values, np.ndarray)
        if standard:
            np.testing.assert_allclose(values.mean(axis=-1), 0, atol=1e-7)
            np.testing.assert_allclose(values.std(axis=-1), 1, atol=1e-6)
        else:
            np.testing.assert_allclose(values.min(axis=-1), 0, atol=1e-7)
            np.testing.assert_allclose(values.max(axis=-1), 1, atol=1e-6)
        source = scripts.export(service)
        with scripts.analysis(source) as (replay, _):
            actual = replay.study.preprocessed_data_list[0]
            replay_epochs = actual.get_mne()
            assert isinstance(replay_epochs, mne.BaseEpochs)
            np.testing.assert_array_equal(replay_epochs.get_data(), values)
            np.testing.assert_array_equal(replay_epochs.events, expected_epochs.events)
            assert replay_epochs.event_id == expected_epochs.event_id
            assert actual.get_preprocess_history() == row.get_preprocess_history()
            assert actual.get_runtime_detail("normalization") == applied

        # Raw processing not represented by a public command cannot be replayed.
        row.add_preprocess("untracked local edit")
        assert "additional preprocessing" in service.get_python_script_preview()[1]


def test_imported_epochs_keep_the_desktop_preprocessing_lock_in_python(tmp_path):
    path = tmp_path / "start-epo.fif"
    values = np.arange(60, dtype=float).reshape(3, 2, 10)
    mne.EpochsArray(
        values, mne.create_info(["C3", "C4"], 100, "eeg"), verbose=False
    ).save(path, verbose=False)
    with scripts.analysis() as (desktop, service):
        desktop.import_data(path, choices={"skip_labels": True}, confirmed=True)
        result = service.execute(PreprocessCommand("normalize", method="minmax"))
        assert result.failed
        with pytest.raises(ApplicationError, match="Reset the session") as blocked:
            desktop.normalize("minmax")
        assert str(blocked.value) == result.message
        source = scripts.export(service)
        assert ".normalize(" not in source
        with scripts.analysis(source) as (replay, _):
            np.testing.assert_array_equal(
                replay.study.preprocessed_data_list[0].get_mne().get_data(),
                values,
            )
