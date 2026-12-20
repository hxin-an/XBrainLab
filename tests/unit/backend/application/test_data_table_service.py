"""Loaded-data edits through the application command and publication boundary."""

from pathlib import Path

import pytest

from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application import ApplicationService
from XBrainLab.backend.application.commands import (
    ApplySmartParseCommand,
    MetadataUpdate,
    RemoveFilesCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.results import ErrorType
from XBrainLab.backend.study import Study


@pytest.fixture
def service():
    study = Study()
    rows = [_minimal_raw(Path("/data") / f"{name}.fif") for name in "abc"]
    study.set_loaded_data_list(rows, force_update=True)
    app = ApplicationService(study)
    try:
        yield app
    finally:
        app.close()


def test_metadata_preserves_unselected_fields_and_reports_skips(service):
    rows = service.dataset.get_loaded_data_list()
    sessions = [row.get_session_name() for row in rows]
    other_subjects = [row.get_subject_name() for row in rows[1:]]
    result = service.execute(
        UpdateMetadataCommand(
            updates=[
                MetadataUpdate(index=0, subject="S01"),
                MetadataUpdate(index=5, session="session-02"),
            ]
        )
    )
    assert result.ok and result.message == "Updated metadata for 1 file(s)."
    assert result.diagnostics["success_count"] == 1
    assert result.diagnostics["skipped_indices"] == [5]
    updated = service.dataset.get_loaded_data_list()
    assert [row.get_subject_name() for row in updated] == ["S01", *other_subjects]
    assert [row.get_session_name() for row in updated] == sessions


def test_smart_parse_applies_the_first_two_fields_in_each_format(service):
    a, b, c = [row.get_filepath() for row in service.dataset.get_loaded_data_list()]
    result = service.execute(
        ApplySmartParseCommand(
            results={
                a: ("S01", "run-01", "mi", "1"),
                b: ["S02", "run-02"],
                c: {"subject": "S03", "session": "run-03"},
            }
        )
    )
    assert result.ok and result.message == "Smart parse updated 3 file(s)."
    assert result.diagnostics["success_count"] == 3
    assert {
        row.get_filepath(): (row.get_subject_name(), row.get_session_name())
        for row in service.dataset.get_loaded_data_list()
    } == {a: ("S01", "run-01"), b: ("S02", "run-02"), c: ("S03", "run-03")}


def test_removal_reports_actual_count_and_requested_indices(service):
    keep = service.dataset.get_loaded_data_list()[1]
    result = service.execute(RemoveFilesCommand(indices=[0, 2, 2, 99]))
    assert result.ok and result.message == "Removed 2 file(s)."
    assert result.diagnostics["success_count"] == 2
    assert result.diagnostics["requested_indices"] == [0, 2, 2, 99]
    assert service.dataset.get_loaded_data_list() == [keep]


@pytest.mark.parametrize(
    ("command", "message"),
    [
        (UpdateMetadataCommand(index=0), "subject or session is required"),
        (UpdateMetadataCommand(index=9, subject="S09"), "No valid metadata rows"),
    ],
)
def test_invalid_metadata_preserves_rows(service, command, message):
    original = service.dataset.get_loaded_data_rows()
    result = service.execute(command)
    assert result.error_type is ErrorType.PRECONDITION and message in result.message
    assert service.dataset.get_loaded_data_rows() == original


def test_unrecognised_edit_with_indices_cannot_delete_rows(service):
    class OtherEdit:
        indices = (0,)

    before = service.dataset.get_loaded_data_list()
    with pytest.raises(TypeError, match="Unsupported table edit"):
        service.data_table.apply(OtherEdit(), lambda _: pytest.fail("No edit was made"))
    assert service.dataset.get_loaded_data_list() == before
