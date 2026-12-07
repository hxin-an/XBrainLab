"""Behavior tests for the Study-owned dataset state application port."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application import (
    ApplicationService,
    QueryStateCommand,
    ResetSessionCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.dataset.state import DatasetStateService
from XBrainLab.backend.study import Study


class _DatasetRaw:
    def __init__(self, filepath: str) -> None:
        self.filepath = filepath

    def get_filepath(self) -> str:
        return self.filepath

    def copy(self) -> _DatasetRaw:
        return _DatasetRaw(self.filepath)


class _LabelTargetRaw(_DatasetRaw):
    def get_filename(self) -> str:
        return self.filepath.rsplit("/", 1)[-1]

    def is_raw(self) -> bool:
        return True

    def get_raw_event_list(self):
        return [[0, 0, 7], [10, 0, 8]], {"768": 7, "769": 8}


class _DatasetStudy:
    def __init__(self) -> None:
        self.loaded_data_list: list[object] = []
        self.preprocessed_data_list: list[object] = []
        self.reset_count = 0
        self.cleaned = False

    def set_loaded_data_list(
        self,
        rows: list[object],
        *,
        force_update: bool,
    ) -> None:
        assert force_update is True
        self.loaded_data_list = list(rows)
        self.preprocessed_data_list = list(rows)

    def reset_preprocess(self, *, force_update: bool) -> None:
        assert force_update is True
        self.reset_count += 1

    def clean_raw_data(self, *, force_update: bool) -> None:
        assert force_update is True
        self.cleaned = True
        self.loaded_data_list = []


class _RawLoader(list[object]):
    def apply(self, study: _DatasetStudy, *, force_update: bool) -> None:
        study.set_loaded_data_list(list(self), force_update=force_update)


class _RawFactory:
    loaded = _DatasetRaw("/data/new.fif")

    @classmethod
    def load(cls, path: str) -> _DatasetRaw:
        assert path == "/data/new.fif"
        return cls.loaded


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


def test_dataset_state_service_owns_import_and_reset_mutations(
    monkeypatch,
) -> None:
    study = _DatasetStudy()
    monkeypatch.setattr(
        "XBrainLab.backend.load_data.data_loader.RawDataLoader", _RawLoader
    )
    state = DatasetStateService(study, recording_reader=_RawFactory.load)

    prepared = state.prepare_replacement_import(["/data/new.fif"])
    assert study.loaded_data_list == []
    state.commit_prepared_import(prepared)
    state.reset_preprocess()
    state.clean_dataset()

    assert (prepared.success_count, prepared.errors) == (1, ())
    assert study.reset_count == 1
    assert study.cleaned is True


def test_dataset_state_projects_label_targets_without_exposing_live_raw_objects() -> (
    None
):
    study = _DatasetStudy()
    target = _LabelTargetRaw("/data/sub-01_task-mi_raw.fif")
    study.loaded_data_list = [target]
    state = DatasetStateService(study)
    state.get_smart_filter_suggestions = MagicMock(return_value=[8])

    rows = state.get_label_import_target_rows([0], target_count=288)

    assert rows == [
        {
            "index": 0,
            "filepath": "/data/sub-01_task-mi_raw.fif",
            "filename": "sub-01_task-mi_raw.fif",
            "is_raw": True,
            "event_names": ["768", "769"],
            "suggested_event_names": ["769"],
            "event_read_error": None,
        }
    ]
    assert all(value is not target for value in rows[0].values())
    state.get_smart_filter_suggestions.assert_called_once_with(target, 288)


def test_dataset_state_projects_invalid_raw_event_shape_as_detached_error() -> None:
    class InvalidEventTarget(_LabelTargetRaw):
        def get_raw_event_list(self):
            return {"768": 7}

    study = _DatasetStudy()
    study.loaded_data_list = [InvalidEventTarget("/data/invalid-events.fif")]
    state = DatasetStateService(study)

    rows = state.get_label_import_target_rows([0], target_count=1)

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
