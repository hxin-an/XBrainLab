"""Behavior tests for the Study-owned dataset state application port."""

from __future__ import annotations

from pathlib import Path

import mne
import pytest

from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from XBrainLab.backend.application import (
    ApplicationService,
    QueryStateCommand,
    ResetSessionCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.study import Study


@pytest.mark.parametrize("smart_parse", [False, True])
def test_metadata_edits_publish_together_on_original_recordings(
    smart_parse, tmp_path
) -> None:
    study = Study()
    paths = [tmp_path / name for name in ("one.fif", "two.fif")]
    originals = [_minimal_raw(path) for path in paths]
    study.set_loaded_data_list(originals)
    state = study.dataset_state_service
    if smart_parse:
        updated = state.apply_smart_parse(
            {str(paths[0]): ("new", "-"), str(paths[1]): ("-", "run")}
        )
    else:
        updated = state.update_metadata_batch([(0, "new", None), (1, None, "run")])
    assert updated == 2
    assert [(row.subject, row.session) for row in study.loaded_data_list] == [
        ("new", "0"),
        ("0", "run"),
    ]
    assert all(row.subject == row.session == "0" for row in originals)
    assert all(
        old.get_mne() is edited.get_mne()
        for old, edited in zip(originals, study.loaded_data_list, strict=True)
    )
    assert study.preprocessed_data_list == study.loaded_data_list
    state.remove_files([0])
    assert [(row.get_filepath(), row.session) for row in study.loaded_data_list] == [
        (str(paths[1]), "run")
    ]


def test_rejected_metadata_batch_preserves_both_live_lists(tmp_path) -> None:
    study = Study()
    original = [_minimal_raw(tmp_path / "one.fif")]
    study.set_loaded_data_list(original)
    processed = study.preprocessed_data_list
    with pytest.raises(IndexError, match="out of range"):
        study.dataset_state_service.update_metadata_batch(
            [(0, "new", None), (1, "missing", None)]
        )
    assert study.loaded_data_list is original
    assert study.preprocessed_data_list is processed
    assert original[0].subject == "0"


def test_dataset_state_service_owns_import_and_reset_mutations(tmp_path: Path) -> None:
    path = tmp_path / "new_raw.fif"
    _write_reviewed_epoch_fixture(path, channel_names=("C3",))
    study = Study()
    state = study.dataset_state_service

    prepared = state.prepare_replacement_import([str(path)])
    assert (prepared.success_count, prepared.errors) == (1, ())
    assert study.loaded_data_list == []
    state.commit_prepared_import(prepared)
    assert study.loaded_data_list[0].get_mne().ch_names == ["C3"]

    study.set_preprocessed_data_list(
        [_minimal_raw(tmp_path / "other.fif")], force_update=True
    )
    assert study.preprocessed_data_list != study.loaded_data_list
    state.reset_preprocess()
    assert study.preprocessed_data_list == study.loaded_data_list
    state.clean_dataset()
    assert study.loaded_data_list == []
    assert study.preprocessed_data_list == []


@pytest.mark.parametrize(("count", "suggested"), [(1, "768"), (2, "769")])
def test_dataset_state_projects_label_targets_without_exposing_live_raw_objects(
    tmp_path: Path, count: int, suggested: str
) -> None:
    path = tmp_path / "sub-01_task-mi_raw.fif"
    target = _minimal_raw(path)
    target.get_mne().set_annotations(
        mne.Annotations([0.1, 0.2, 0.3], [0, 0, 0], ["768", "769", "769"])
    )
    study = Study()
    study.set_loaded_data_list([target])
    state = study.dataset_state_service

    rows = state.get_label_import_target_rows([0], target_count=count)

    assert rows == [
        {
            "index": 0,
            "filepath": str(path),
            "filename": path.name,
            "is_raw": True,
            "event_names": ["768", "769"],
            "suggested_event_names": [suggested],
            "event_read_error": None,
        }
    ]


def test_dataset_state_projects_invalid_raw_event_shape_as_detached_error(
    tmp_path: Path, monkeypatch
) -> None:
    target = _minimal_raw(tmp_path / "invalid-events.fif")
    study = Study()
    study.set_loaded_data_list([target])
    monkeypatch.setattr(target, "get_raw_event_list", lambda: {"768": 7})

    rows = study.dataset_state_service.get_label_import_target_rows([0], target_count=1)

    assert rows[0]["event_names"] == []
    assert rows[0]["suggested_event_names"] == []
    assert rows[0]["event_read_error"] == "raw event metadata has an invalid shape"


def test_table_edit_updates_query_rows_without_changing_recording_samples(
    tmp_path: Path,
) -> None:
    study = Study()
    path = tmp_path / "sample.fif"
    raw = _minimal_raw(path)
    study.set_loaded_data_list([raw])
    service = ApplicationService(study)
    before = service.execute(QueryStateCommand(query="data_lists"))
    assert before.ok
    row = before.diagnostics["raw_rows"][0]
    assert (row["filepath"], row["subject"], row["channels"]) == (
        str(path),
        "0",
        ["Cz"],
    )
    assert service.execute(UpdateMetadataCommand(index=0, subject="S01")).ok
    after = service.execute(QueryStateCommand(query="data_lists"))
    assert after.ok
    assert after.diagnostics["raw_rows"] == [{**row, "subject": "S01"}]
    assert study.loaded_data_list[0].get_mne() is raw.get_mne()


def test_real_application_reset_uses_dataset_state_service() -> None:
    study = Study()
    service = ApplicationService(study)

    result = service.execute(ResetSessionCommand())

    assert result.ok is True
    assert result.message == "Session reset."
