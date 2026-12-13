"""Replay edits applied from the Import panel against real, reviewed EEG files."""

from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from tests.integration import script_study as scripts
from tests.interpretation_choices import class_value_decisions
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyMontageCommand,
    ApplySmartParseCommand,
    PreprocessCommand,
    RemoveFilesCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.scripting.execution import build_script_session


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

    from tests.integration.backend.test_application_service_workflow import (
        _write_synthetic_raw_fif,
    )

    root, path = scripts.bids_layout_files(tmp_path)
    eeg = mne.io.read_raw_fif(
        _write_synthetic_raw_fif(tmp_path), preload=True, verbose=False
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
    choices = {
        "selected_eeg_files": [str(path)],
        "label_carrier_choices": {
            str(events): {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
                "value_decisions": class_value_decisions(
                    {"left": "left", "right": "right"}
                ),
            }
        },
    }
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
        with closing(build_script_session(source)) as replay:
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
        before = manager.loaded_data_list[0].get_mne().get_data().copy()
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
