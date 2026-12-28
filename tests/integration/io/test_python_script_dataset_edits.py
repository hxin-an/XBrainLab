"""Replay edits applied from the Import panel against real, reviewed EEG files."""

from contextlib import closing
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from scripts.validation.training_evidence_fixture import write_training_ready_raw_fif
from tests.integration import script_study as scripts
from tests.integration.data_interpretation_support import embedded_left_right_choices
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyMontageCommand,
    ApplySmartParseCommand,
    CreateEpochCommand,
    PreprocessCommand,
    RemoveFilesCommand,
    ResetPreprocessCommand,
    ScanSourceCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.errors import ApplicationError


@pytest.mark.parametrize("edit", ["subject", "session", "parse", "remove"])
def test_edited_recordings_still_epoch_and_replay(tmp_path, edit):
    for i in range(3):
        write_training_ready_raw_fif(tmp_path / f"subject-{i}_raw.fif", seed=i)
    with scripts.analysis() as (session, service):
        session.import_data(
            tmp_path, choices=embedded_left_right_choices(), confirmed=True
        )
        if edit == "remove":
            session.remove_recordings([1, 1])
            session.remove_recordings([0])
        elif edit == "parse":
            path = session.study.loaded_data_list[0].get_filepath()
            session.apply_filename_metadata({path: ["parsed", "visit"]})
        else:
            session.set_recording_metadata([{"index": 0, edit: "edited"}])

        review = service.get_state().interpretation
        assert not review.has_applied_interpretation
        assert not review.has_recipe
        service.get_epoch_dialog_context().require_usable()
        session.create_epochs(start_s=0, end_s=1)
        epochs = session.study.epoch_data
        assert epochs is not None
        assert len(epochs.label) == (12 if edit == "remove" else 36)
        assert set(epochs.label_map.values()) == {"left", "right"}
        assert service.wait_for_background_tasks(timeout=5)
        with scripts.analysis(scripts.export(service)) as (copy, _):
            replay = copy.study.epoch_data
            assert replay is not None
            for name in ("data", "label", "subject", "session"):
                np.testing.assert_array_equal(
                    getattr(replay, name), getattr(epochs, name)
                )


def test_only_non_bids_progress_can_intervene_between_edits(tmp_path, monkeypatch):
    for i in range(3):
        write_training_ready_raw_fif(tmp_path / f"subject-{i}_raw.fif", seed=i)
    with scripts.analysis() as (session, service):
        session.import_data(
            tmp_path, choices=embedded_left_right_choices(), confirmed=True
        )
        montage = service.bids_montage_preparation
        run = montage._run
        release = Event()

        def delayed(work):
            assert release.wait(5)
            return run(work)

        monkeypatch.setattr(montage, "_run", delayed)

        def capture_pending(command, generation):
            release.clear()
            try:
                result = service.execute(
                    command, expected_publication_generation=generation
                )
                assert result.ok, result.message
                pending = service.get_view_publication()
                assert (
                    pending.state.visualization.montage_preparation_state == "pending"
                )
            finally:
                release.set()
            assert montage.wait_for_idle(timeout=5)
            settled = service.get_view_publication()
            assert settled.generation == pending.generation + 1
            assert (
                settled.state.visualization.montage_preparation_state
                == "not_applicable"
            )
            return pending.generation

        first = capture_pending(
            RemoveFilesCommand([1, 1]), service.get_view_publication().generation
        )
        second = capture_pending(RemoveFilesCommand([0]), first)
        reset = ResetPreprocessCommand(confirmed=True)
        stale = service.execute(reset, expected_publication_generation=second)
        assert stale.failed and stale.diagnostics["stale_publication"]
        updated = service.execute(
            UpdateMetadataCommand(index=0, subject="edited"),
            expected_publication_generation=second,
        )
        assert updated.ok, updated.message
        generation = capture_pending(reset, service.get_view_publication().generation)
        settled = service.get_view_publication()
        result = service.execute(
            CreateEpochCommand(t_min=0, t_max=1),
            expected_publication_generation=generation,
        )
        assert result.ok, result.message
        assert len(session.study.epoch_data.label) == 12
        stale = service.execute(
            RemoveFilesCommand([0]), expected_publication_generation=settled.generation
        )
        assert stale.failed and stale.diagnostics["stale_publication"]
        assert len(session.study.loaded_data_list) == 1


def test_bids_row_removal_scopes_epoch_defaults_even_during_new_review(tmp_path):
    root, first = scripts.bids_layout_files(tmp_path)
    second = first.with_name("sub-01_task-other_eeg.fif")
    scripts.write_eeg(second)
    carriers = {}
    for path, names in ((first, ("left", "right")), (second, ("feet", "hands"))):
        events = path.with_name(path.name.replace("_eeg.fif", "_events.tsv"))
        events.write_text(
            f"onset\tduration\ttrial_type\n1\t1\t{names[0]}\n3\t1\t{names[1]}\n",
            encoding="utf-8",
        )
        choices = scripts.bids_interval_choices(path, events, {k: k for k in names})
        carriers.update(choices["label_carrier_choices"])
    with scripts.analysis() as (session, service):
        session.import_data(
            root,
            choices={"label_carrier_choices": carriers},
            source_hint="bids",
            confirmed=True,
        )
        assert service.wait_for_background_tasks(timeout=5)
        rows = [Path(raw.get_filepath()) for raw in session.study.loaded_data_list]
        session.remove_recordings([rows.index(second)])
        scripts.execute(service, ScanSourceCommand(str(second), source_hint="file"))
        handoff = service.get_epoch_dialog_context().require_usable().epoch_handoff
        assert handoff is not None
        assert handoff["default_epoch_events"] == ["left", "right"]
        [plan] = handoff["label_carrier_plan"]
        assert Path(plan["selected_target_file"]) == first
        session.create_epochs(start_s=0, end_s=0.5)
        assert session.study.epoch_data is not None
        assert len(session.study.epoch_data.label) == 2


def test_table_edits_and_removed_recordings_survive_python_replay(tmp_path):
    paths = [tmp_path / f"{number}-raw.fif" for number in range(4)]
    for path in paths:
        scripts.write_eeg(path)
    with scripts.analysis() as (original, service):
        original.import_data(tmp_path, choices={"skip_labels": True}, confirmed=True)
        first = original.study.loaded_data_list[0].get_filepath()
        assert service.execute(ApplySmartParseCommand({first: ("Parsed", "-")})).ok
        assert service.execute(RemoveFilesCommand(indices=[1, 3, 1, -1, 99])).ok
        expected = [r.get_filepath() for r in original.study.loaded_data_list]
        assert [Path(p).resolve() for p in expected] == [
            paths[0].resolve(),
            paths[2].resolve(),
        ]
        assert service.execute(
            UpdateMetadataCommand(index=1, subject="P.02", session="Visit B")
        ).ok
        assert service.wait_for_background_tasks(timeout=5)
        source = scripts.export(service)
        with (
            scripts.analysis(source) as (replay, rebuilt),
            scripts.analysis() as (desktop, target),
        ):
            assert not rebuilt.get_state().interpretation.epoch_handoff
            actual = replay.study.loaded_data_list
            assert [r.get_filepath() for r in actual] == expected
            assert actual[0].get_subject_name() == "Parsed"
            assert actual[1].get_subject_name() == "P.02"
            assert actual[1].get_session_name() == "Visit B"
            assert rebuilt.wait_for_background_tasks(timeout=10)
            scripts.apply_script(
                target, replay, target.get_view_publication().generation, confirmed=True
            )
            replay.close()
            assert target.get_python_script_preview() == (source, "")
            assert not target.get_state().interpretation.has_applied_interpretation
            assert desktop.study.loaded_data_list[1].get_subject_name() == "P.02"
            desktop.remove_recordings([0, 1])
            assert target.interpretation.state.import_replay_source() is None
            assert target.get_python_script_preview()[1]
            desktop.import_data(paths[0], choices={"skip_labels": True}, confirmed=True)
            assert target.wait_for_background_tasks(timeout=5)
            fresh = scripts.export(target)
            assert "remove_recordings" not in fresh
            assert "P.02" not in fresh and "Parsed" not in fresh


def test_channel_selection_and_manual_electrodes_replay_together(tmp_path):
    path = tmp_path / "sub-01-raw.fif"
    scripts.write_eeg(path)
    with scripts.analysis() as (original, service):
        original.import_data(path, choices={"skip_labels": True}, confirmed=True)
        assert service.execute(
            PreprocessCommand("select_channels", channels=["C4", "Cz", "C3"])
        ).ok
        assert service.execute(
            ApplyMontageCommand(
                channels=["C4", "Cz", "C3"],
                positions=[(0.07, 0.0, 0.03), (0.0, 0.07, 0.08), (-0.07, 0.0, 0.03)],
                montage_name="Reviewed coordinates",
                electrode_names=["R", "Z", "L"],
            )
        ).ok
        original.resample(100)
        assert service.wait_for_background_tasks(timeout=5)
        source = scripts.export(service)
        reference = service.bids_montage_preparation.effective_montage()
        with scripts.analysis(source) as (replay, rebuilt):
            raw = replay.study.preprocessed_data_list[0].get_mne()
            np.testing.assert_array_equal(
                raw.get_data(),
                original.study.preprocessed_data_list[0].get_mne().get_data(),
            )
            assert raw.ch_names == ["C4", "Cz", "C3"]
            assert rebuilt.bids_montage_preparation.effective_montage() == reference
            assert rebuilt.wait_for_background_tasks(timeout=5)
            assert rebuilt.get_python_script_preview() == (source, "")


def test_replay_uses_ready_bids_positions_for_epoch_and_training_input(tmp_path):
    import mne

    from tests.integration.backend.training_inputs import (
        write_synthetic_raw_fif,
    )

    root, path = scripts.bids_layout_files(tmp_path)
    eeg = mne.io.read_raw_fif(
        write_synthetic_raw_fif(tmp_path), preload=True, verbose=False
    )
    eeg.pick(["EEG0", "EEG1", "EEG2"]).rename_channels(
        {"EEG0": "C3", "EEG1": "Cz", "EEG2": "C4"}
    )
    eeg.set_annotations(None)
    eeg.save(path, overwrite=True, verbose=False)
    events = path.with_name(path.name.replace("_eeg.fif", "_events.tsv"))
    events.write_text(
        "onset\tduration\ttrial_type\n"
        + "".join(
            f"{second}\t1.5\t{['left', 'right'][index % 2]}\n"
            for index, second in enumerate(range(1, 25, 2))
        ),
        encoding="utf-8",
    )
    choices = scripts.bids_interval_choices(
        path, events, {"left": "left", "right": "right"}
    )
    with scripts.analysis() as (original, service):
        original.import_data(root, choices=choices, source_hint="bids", confirmed=True)
        assert service.wait_for_background_tasks(timeout=5)
        assert service.get_state().electrode_layout.source == "bids"
        original.create_epochs(start_s=0, end_s=1.3, event_names=["left", "right"])
        original.split_data(
            training_mode="full_data", test_by="trial", test_ratio=0.25, seed=123
        )
        scripts.train_eegnet(original, tmp_path / "training", seed=7)
        source = scripts.export(service)
        assert (
            source.index("wait_for_bids_layout()")
            < source.index("create_epochs(")
            < source.index("session.train(")
        )
        with scripts.analysis(source) as (replay, _):
            expected = (
                original.study.datasets[0].get_epoch_data().get_montage_position()
            )
            actual = replay.study.datasets[0].get_epoch_data().get_montage_position()
            assert expected is not None
            np.testing.assert_array_equal(actual, expected)


def test_channel_selection_undo_and_replacement_use_the_current_recording(tmp_path):
    paths = [tmp_path / f"sub-{number}-raw.fif" for number in ("01", "02")]
    for path in paths:
        scripts.write_eeg(path)
    with closing(Session()) as session:
        session.import_data(paths[0], choices={"skip_labels": True}, confirmed=True)
        manager = session.study.data_manager
        before = np.copy(manager.loaded_data_list[0].get_mne().get_data())
        session.select_channels(["C4", "C3"])
        assert manager.loaded_data_list[0].get_mne().ch_names == ["C4", "C3"]
        session.reset_preprocess(confirmed=True)
        restored = manager.loaded_data_list[0].get_mne()
        assert restored.ch_names == ["C3", "Cz", "C4"]
        np.testing.assert_array_equal(restored.get_data(), before)
        session.select_channels(["C3"])
        with pytest.raises(ApplicationError, match="Reset preprocessing"):
            session.import_data(paths[1], choices={"skip_labels": True}, confirmed=True)
        assert manager.loaded_data_list[0].get_mne().ch_names == ["C3"]
        session.reset_preprocess(confirmed=True)
        session.import_data(paths[1], choices={"skip_labels": True}, confirmed=True)
        session.reset_preprocess(confirmed=True)
        assert [row.get_filepath() for row in manager.loaded_data_list] == [
            str(paths[1])
        ]
        assert manager.loaded_data_list[0].get_mne().ch_names == ["C3", "Cz", "C4"]
