"""Focused tests for loaded-data table command handlers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application.commands import (
    ApplySmartParseCommand,
    MetadataUpdate,
    RemoveFilesCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.data_table_service import (
    DataTableCommandService,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.study import Study


def _service(*names: str):
    study = Study()
    rows = [_minimal_raw(Path("/data") / f"{name}.fif") for name in names]
    study.set_loaded_data_list(rows, force_update=True)
    return DataTableCommandService(dataset=study.dataset_state_service)


def test_data_table_service_updates_metadata_and_reports_skipped_rows() -> None:
    service = _service("a", "b")
    dataset = service.dataset
    original = dataset.get_loaded_data_list()
    with patch.object(
        dataset, "update_metadata_batch", wraps=dataset.update_metadata_batch
    ) as update:
        result = service.handle_update_metadata(
            UpdateMetadataCommand(
                updates=[
                    MetadataUpdate(index=0, subject="S01"),
                    MetadataUpdate(index=5, session="session-02"),
                ],
            ),
        )

    assert result == (
        "Updated metadata for 1 file(s).",
        {"success_count": 1, "skipped_indices": [5]},
    )
    update.assert_called_once_with([(0, "S01", None)])
    first, second = dataset.get_loaded_data_list()
    assert first.get_subject_name() == "S01"
    assert first.get_session_name() == original[0].get_session_name()
    assert second.get_session_name() == original[1].get_session_name()


def test_data_table_service_normalizes_smart_parse_results() -> None:
    service = _service("a", "b", "c")
    dataset = service.dataset
    a, b, c = [row.get_filepath() for row in dataset.get_loaded_data_list()]
    with patch.object(
        dataset, "apply_smart_parse", wraps=dataset.apply_smart_parse
    ) as apply:
        result = service.handle_apply_smart_parse(
            ApplySmartParseCommand(
                results={
                    a: ("S01", "run-01", "mi", "1"),
                    b: ["S02", "run-02"],
                    c: {"subject": "S03", "session": "run-03"},
                },
            ),
        )

    assert result == ("Smart parse updated 3 file(s).", {"success_count": 3})
    expected = {a: ("S01", "run-01"), b: ("S02", "run-02"), c: ("S03", "run-03")}
    apply.assert_called_once_with(expected)
    assert {
        row.get_filepath(): (row.get_subject_name(), row.get_session_name())
        for row in dataset.get_loaded_data_list()
    } == expected


def test_data_table_service_remove_files_uses_observed_count_delta() -> None:
    service = _service("a", "b", "c")
    dataset = service.dataset
    keep = dataset.get_loaded_data_list()[1]
    with patch.object(dataset, "remove_files", wraps=dataset.remove_files) as remove:
        result = service.handle_remove_files(RemoveFilesCommand(indices=[0, 2]))

    assert result == (
        "Removed 2 file(s).",
        {"success_count": 2, "requested_indices": [0, 2]},
    )
    assert dataset.get_loaded_data_list() == [keep]
    remove.assert_called_once_with([0, 2])


def test_data_table_service_rejects_empty_or_invalid_metadata_updates() -> None:
    service = _service("a")
    original = service.dataset.get_loaded_data_list()
    with pytest.raises(PreconditionError, match="subject or session is required"):
        service.handle_update_metadata(UpdateMetadataCommand(index=0))

    with pytest.raises(PreconditionError, match="No valid metadata rows"):
        service.handle_update_metadata(UpdateMetadataCommand(index=9, subject="S09"))
    assert service.dataset.get_loaded_data_list() == original
