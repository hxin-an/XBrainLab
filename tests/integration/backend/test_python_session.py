"""Python scripts use the same reviewed import and preprocessing as the desktop."""

import runpy
from contextlib import closing
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from tests.interpretation_choices import class_value_decisions
from XBrainLab import Session
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    ApplyMontageCommand,
    ReloadInterpretationRecipeCommand,
    ResetPreprocessCommand,
    SaveInterpretationRecipeCommand,
)
from XBrainLab.backend.application.errors import ApplicationError
from XBrainLab.backend.application.results import ErrorType
from XBrainLab.backend.application.runtime import get_application_service

EEG = (
    Path(__file__).resolve().parents[2]
    / "fixtures/data/multiformat/A01T-mini-real_raw.fif"
)


def test_python_session_processes_reviewed_raw_and_preserves_rejected_state(tmp_path):
    session = Session()
    other = Session()
    assert other.study is not session.study
    try:
        session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
        raw = session.study.loaded_data_list[0]
        assert Path(raw.get_filepath()) == EEG
        with pytest.raises(ApplicationError) as replace_error:
            session.import_data(EEG, choices={"skip_labels": True})
        assert replace_error.value.error_type == ErrorType.CONFIRMATION_REQUIRED
        assert session.study.loaded_data_list[0] is raw
        session.filter(1, 40)
        filtered = session.study.preprocessed_data_list[0]
        assert filtered.get_sfreq() == raw.get_sfreq()
        assert not np.array_equal(raw.mne_data.get_data(), filtered.mne_data.get_data())
        with pytest.raises(ApplicationError, match="Nyquist"):
            session.filter(1, raw.get_sfreq())
        assert session.study.preprocessed_data_list[0] is filtered
        session.resample(100)
        processed = session.study.preprocessed_data_list[0]
        assert processed.get_sfreq() == 100
        assert len(processed.get_preprocess_history()) == 2

        with pytest.raises(ApplicationError, match="Reset preprocessing"):
            session.import_data(EEG, choices={"skip_labels": True}, confirmed=True)
        assert session.study.preprocessed_data_list[0] is processed
        assert other.study.loaded_data_list == []

        recipe = tmp_path / "import.json"
        saved = get_application_service(session.study).execute(
            SaveInterpretationRecipeCommand(str(recipe))
        )
        assert saved.ok, saved.message
        other.load_recipe(recipe, confirmed=True)
        np.testing.assert_array_equal(
            raw.mne_data.get_data(), other.study.loaded_data_list[0].mne_data.get_data()
        )
    finally:
        get_application_service(session.study).close()
        get_application_service(other.study).close()


def test_reset_approval_cannot_cross_service_replacement(tmp_path):
    """Repeat identical operations on a different recording in the same Study."""
    with closing(Session()) as session:

        def load_and_resample(name):
            path = tmp_path / f"{name}-raw.fif"
            path.write_bytes(EEG.read_bytes())
            session.import_data(path, choices={"skip_labels": True}, confirmed=True)
            session.resample(100)
            return get_application_service(session.study)

        original = load_and_resample("first")
        reviewed = original.get_view_publication().generation
        session.reset_preprocess(confirmed=True)
        last_generation = original.get_view_publication().generation
        session.close()

        replacement = load_and_resample("second")
        current = replacement.get_view_publication()
        processed = session.study.preprocessed_data_list[0]
        result = replacement.execute(
            ResetPreprocessCommand(confirmed=True),
            expected_publication_generation=reviewed,
        )

        assert not result.ok
        assert result.diagnostics["stale_publication"] is True
        assert current.generation > last_generation > reviewed
        assert replacement.get_view_publication().generation == current.generation
        assert session.study.preprocessed_data_list[0] is processed
        assert processed.get_sfreq() == 100


def _bids_import(tmp_path):
    from tests.integration.backend.test_application_service_workflow import (
        _write_bids_eeg_motor_imagery_fixture,
    )

    root, eeg, events, _ = _write_bids_eeg_motor_imagery_fixture(tmp_path)
    eeg_json = eeg.with_suffix(".json")
    eeg_json.write_text('{"TaskName": "mi", "SamplingFrequency": 128}')
    choices = {
        "selected_eeg_files": [str(eeg)],
        "label_carrier_choices": {
            str(events): {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
                "value_decisions": class_value_decisions(
                    {"left": "Left hand", "right": "Right hand"}
                ),
            }
        },
    }
    return root, eeg, eeg_json, choices


def test_python_bids_workflow_reads_current_sources_and_recipe_checks_drift(
    tmp_path,
):
    root, _, eeg_json, choices = _bids_import(tmp_path)
    session = Session()
    service = get_application_service(session.study)
    try:
        session.import_data(root, source_hint="bids", choices=choices, confirmed=True)
        raw = session.study.loaded_data_list[0]
        assert raw.get_subject_name() == "01"
        codes, labels = raw.get_event_list()
        assert len(codes) == 6
        assert set(labels) == {"Left hand", "Right hand"}
        recipe = tmp_path / "reviewed.json"
        assert service.execute(SaveInterpretationRecipeCommand(str(recipe))).ok
        assert service.wait_for_background_tasks(timeout=5)
        script, blocker = service.get_python_script_preview()
        assert not blocker, blocker
        assert "sha256" not in script
        assert "def load_reviewed_recordings(session):" in script
        script_path = tmp_path / "replay_bids.py"
        script_path.write_text(script, encoding="utf-8")
        build_session = runpy.run_path(str(script_path))["build_session"]
        replayed = build_session()
        try:
            replayed_raw = replayed.study.loaded_data_list[0]
            replayed_codes, replayed_labels = replayed_raw.get_event_list()
            np.testing.assert_array_equal(replayed_codes, codes)
            assert replayed_labels == labels
            assert replayed_raw.get_subject_name() == raw.get_subject_name()
            assert replayed_raw.get_session_name() == raw.get_session_name()
            np.testing.assert_array_equal(
                replayed_raw.mne_data.get_data(), raw.mne_data.get_data()
            )
        finally:
            get_application_service(replayed.study).close()

        eeg_json.write_text('{"TaskName": "changed", "SamplingFrequency": 128}')
        updated = build_session()
        try:
            np.testing.assert_array_equal(
                updated.study.loaded_data_list[0].get_event_list()[0], codes
            )
        finally:
            get_application_service(updated.study).close()
        with pytest.raises(ApplicationError, match="recipe inputs changed"):
            session.load_recipe(recipe, confirmed=True)
        assert session.study.loaded_data_list[0] is raw
    finally:
        service.close()


@pytest.fixture
def pending_bids_reload(tmp_path, monkeypatch):
    from tests.unit.backend.application.test_bids_montage_preparation import (
        _write_geometry,
    )

    root, eeg, _, choices = _bids_import(tmp_path)
    _write_geometry(
        eeg.parent,
        "sub-01_ses-01_",
        rows=(
            ("C3", "-0.07", "0", "0.05"),
            ("C4", "0.07", "0", "0.05"),
            ("Cz", "0", "0", "0.09"),
            ("Pz", "0", "-0.05", "0.06"),
        ),
    )
    with closing(Session()) as session:
        service = get_application_service(session.study)
        montage = service.bids_montage_preparation
        commit = montage._commit_publication
        release = Event()

        def delayed_commit(work, snapshot):
            assert release.wait(10)
            commit(work, snapshot)

        def publish_geometry():
            release.set()
            assert montage.wait_for_idle(timeout=5)
            assert (
                service.get_view_publication().state.electrode_layout.source == "bids"
            )

        monkeypatch.setattr(montage, "_commit_publication", delayed_commit)
        try:
            session.import_data(
                root, source_hint="bids", choices=choices, confirmed=True
            )
            recipe = tmp_path / "review.json"
            assert service.execute(SaveInterpretationRecipeCommand(str(recipe))).ok
            assert (
                service.get_view_publication().state.electrode_layout.status
                == "pending"
            )
            yield session, recipe, publish_geometry
        finally:
            release.set()


@pytest.mark.parametrize("phase", ["admission", "preparation", "unconfirmed"])
def test_reload_with_concurrent_electrode_publication(
    pending_bids_reload, monkeypatch, phase
):
    session, recipe, publish_geometry = pending_bids_reload
    service = get_application_service(session.study)
    old = session.study.loaded_data_list[0]
    if phase == "preparation":
        prepare = service.interpretation.prepare_apply_interpretation
        preparations = []

        def concurrent_prepare(plan):
            prepared = prepare(plan)
            preparations.append(prepared)
            publish_geometry()
            return prepared

        monkeypatch.setattr(
            service.interpretation, "prepare_apply_interpretation", concurrent_prepare
        )
    else:
        execute = service._execute_at_command_boundary

        def concurrent_apply(command, **kwargs):
            if isinstance(command, ApplyInterpretationCommand):
                publish_geometry()
            return execute(command, **kwargs)

        monkeypatch.setattr(service, "_execute_at_command_boundary", concurrent_apply)

    if phase == "unconfirmed":
        with pytest.raises(ApplicationError) as exc:
            session.load_recipe(recipe)
        assert exc.value.error_type == ErrorType.CONFIRMATION_REQUIRED
        assert session.study.loaded_data_list[0] is old
    else:
        session.load_recipe(recipe, confirmed=True)
        if phase == "preparation":
            assert len(preparations) == 1
        replacement = session.study.loaded_data_list[0]
        assert replacement is not old
        np.testing.assert_array_equal(
            replacement.mne_data.get_data(), old.mne_data.get_data()
        )


def test_reload_preserves_concurrent_manual_layout_after_review(
    pending_bids_reload, monkeypatch
):
    session, recipe, publish_geometry = pending_bids_reload
    service = get_application_service(session.study)
    old = session.study.loaded_data_list[0]
    execute = service.execute

    def edit_after_review(command, **kwargs):
        result = execute(command, **kwargs)
        if isinstance(command, ReloadInterpretationRecipeCommand):
            publish_geometry()
            manual = execute(
                ApplyMontageCommand(
                    channels=["C3", "C4", "Cz", "Pz"],
                    positions=[
                        (-0.07, 0, 0.05),
                        (0.07, 0, 0.05),
                        (0, 0, 0.09),
                        (0, -0.05, 0.06),
                    ],
                    montage_name="Reviewed layout",
                )
            )
            assert manual.ok, manual.message
        return result

    monkeypatch.setattr(service, "execute", edit_after_review)
    with pytest.raises(ApplicationError) as exc:
        session.load_recipe(recipe, confirmed=True)
    assert exc.value.diagnostics["stale_publication"] is True
    assert service.get_view_publication().state.electrode_layout.source == "manual"
    assert session.study.loaded_data_list[0] is old


def test_reload_preserves_new_eeg_mutation_after_advisory_publication(
    pending_bids_reload, monkeypatch
):
    session, recipe, publish_geometry = pending_bids_reload
    service = get_application_service(session.study)
    old = session.study.loaded_data_list[0]
    prepare = service.interpretation.prepare_apply_interpretation

    def mutate_during_prepare(plan):
        prepared = prepare(plan)
        publish_geometry()
        session.resample(64)
        return prepared

    monkeypatch.setattr(
        service.interpretation, "prepare_apply_interpretation", mutate_during_prepare
    )
    with pytest.raises(ApplicationError) as exc:
        session.load_recipe(recipe, confirmed=True)
    assert exc.value.diagnostics["stale_prepared_interpretation_apply"] is True
    assert session.study.loaded_data_list[0] is old
    assert session.study.preprocessed_data_list[0].get_sfreq() == 64


def test_generation_bound_apply_keeps_its_exact_publication(pending_bids_reload):
    session, recipe, publish_geometry = pending_bids_reload
    service = get_application_service(session.study)
    reviewed = service.execute(ReloadInterpretationRecipeCommand(str(recipe)))
    assert reviewed.ok, reviewed.message
    old = session.study.loaded_data_list[0]
    expected = service.get_view_publication().generation
    publish_geometry()
    result = service.execute(
        ApplyInterpretationCommand(
            candidate_id=reviewed.diagnostics["candidate"]["candidate_id"],
            confirmed=True,
        ),
        expected_publication_generation=expected,
    )
    assert result.diagnostics["stale_publication"] is True
    assert session.study.loaded_data_list[0] is old
