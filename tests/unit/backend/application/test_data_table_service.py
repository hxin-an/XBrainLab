"""Loaded-data edits through the application command and publication boundary."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from tests.unit.backend.application.application_test_support import _review_replacement
from tests.unit.backend.application.preprocess_test_support import (
    _apply_reviewed_epoch_fixture,
    _write_reviewed_epoch_fixture,
)
from XBrainLab.backend.application import ApplicationService
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    ApplySmartParseCommand,
    CommandName,
    CreateEpochCommand,
    MetadataUpdate,
    ReloadInterpretationRecipeCommand,
    RemoveFilesCommand,
    SaveInterpretationRecipeCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.application.results import ErrorType


@pytest.fixture
def service(tmp_path: Path, request) -> Iterator[ApplicationService]:
    count = getattr(request, "param", 3)
    paths = [tmp_path / f"subject-{index:02d}_raw.fif" for index in range(1, count + 1)]
    for path in paths:
        _write_reviewed_epoch_fixture(path)
    with closing(ApplicationService()) as app:
        _apply_reviewed_epoch_fixture(app, paths[0], tuple(paths[1:]))
        saved = app.execute(
            SaveInterpretationRecipeCommand(recipe_path=str(tmp_path / "recipe.json"))
        )
        assert saved.ok
        assert saved.state.interpretation.has_applied_interpretation
        assert saved.state.interpretation.has_recipe
        assert saved.state.interpretation.epoch_handoff
        yield app


def _assert_review_invalidated(result):
    assert result.diagnostics["interpretation_lifecycle"] == {
        "invalidated": True,
        "reason": "legacy_raw_mutation",
    }
    interpretation = result.state.interpretation
    assert interpretation.has_scan_result is False
    assert interpretation.has_candidate is False
    assert interpretation.has_preview is False
    assert interpretation.has_validation_decision is False
    assert interpretation.has_applied_interpretation is False
    assert interpretation.has_recipe is False
    assert interpretation.latest_interpretation_id is None
    assert interpretation.latest_recipe_id is None
    assert interpretation.recipe_path is None
    assert interpretation.epoch_handoff["ready"] is True
    assert interpretation.epoch_handoff["default_epoch_events"] == ["left", "right"]


def test_in_memory_recipe_does_not_claim_the_previous_saved_file(service):
    saved = service.get_state().interpretation
    assert saved.recipe_path
    generated = service.execute(SaveInterpretationRecipeCommand())
    assert generated.ok, generated.message
    latest = generated.state.interpretation
    assert latest.has_recipe and latest.latest_recipe_id != saved.latest_recipe_id
    assert latest.recipe_path is None
    reopened = service.execute(ReloadInterpretationRecipeCommand(saved.recipe_path))
    assert reopened.ok, reopened.message
    assert reopened.state.interpretation.latest_recipe_id == saved.latest_recipe_id
    assert reopened.state.interpretation.recipe_path == saved.recipe_path


@pytest.mark.parametrize(
    ("command", "skipped"),
    [
        (UpdateMetadataCommand(index=0, subject="S01"), []),
        (
            UpdateMetadataCommand(
                updates=[
                    MetadataUpdate(index=0, subject="S01"),
                    MetadataUpdate(index=5, session="session-02"),
                ]
            ),
            [5],
        ),
    ],
)
def test_metadata_preserves_unselected_fields_and_reports_skips(
    service, command, skipped
):
    rows = service.dataset.get_loaded_data_list()
    sessions = [row.get_session_name() for row in rows]
    other_subjects = [row.get_subject_name() for row in rows[1:]]
    result = service.execute(command)
    assert result.ok and result.message == "Updated metadata for 1 file(s)."
    assert result.command_name == CommandName.UPDATE_METADATA.value
    assert result.diagnostics["success_count"] == 1
    _assert_review_invalidated(result)
    assert result.diagnostics["skipped_indices"] == skipped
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
    _assert_review_invalidated(result)
    assert {
        row.get_filepath(): (row.get_subject_name(), row.get_session_name())
        for row in service.dataset.get_loaded_data_list()
    } == {a: ("S01", "run-01"), b: ("S02", "run-02"), c: ("S03", "run-03")}


def test_removal_reports_actual_count_and_requested_indices(service):
    keep = service.dataset.get_loaded_data_list()[1]
    result = service.execute(RemoveFilesCommand(indices=[0, 2, 2, 99]))
    assert result.ok and result.message == "Removed 2 file(s)."
    assert result.diagnostics["success_count"] == 2
    _assert_review_invalidated(result)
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


@pytest.mark.parametrize("service", [1], indirect=True)
def test_partial_metadata_failure_invalidates_review_and_recipe(service):
    update = service.dataset.update_metadata_batch

    def update_then_fail(rows):
        update(rows)
        raise RuntimeError("metadata outcome is unknown")

    service.dataset.update_metadata_batch = update_then_fail
    result = service.execute(UpdateMetadataCommand(index=0, subject="changed"))

    assert result.failed
    assert service.dataset.get_loaded_data_list()[0].get_subject_name() == "changed"
    assert result.state.interpretation.has_applied_interpretation is False
    assert result.state.interpretation.has_recipe is False
    assert result.state.interpretation.epoch_handoff == {}
    assert service.interpretation.state.import_replay_source() is None


@pytest.mark.parametrize("service", [1], indirect=True)
def test_invalid_removal_preserves_review_and_recipe(service):
    result = service.execute(RemoveFilesCommand(indices=[99]))

    assert result.failed
    assert result.state.interpretation.has_applied_interpretation is True
    assert result.state.interpretation.has_recipe is True
    assert result.state.interpretation.epoch_handoff
    assert service.interpretation.state.import_replay_source() is not None


@pytest.mark.parametrize("service", [1], indirect=True)
def test_epoch_blocks_removal_and_reviewed_replacement(service, tmp_path, monkeypatch):
    target = tmp_path / "replacement_raw.fif"
    _write_reviewed_epoch_fixture(target)
    candidate = _review_replacement(service, target)
    epoch = service.execute(
        CreateEpochCommand(t_min=0, t_max=1, event_ids=["left", "right"])
    )
    assert epoch.ok, epoch.message
    previous = service.dataset.get_loaded_data_list()
    epoch_data = service.dataset.get_epoch_data()
    policy = service.get_capabilities()

    def forbidden(*_args):
        pytest.fail("Blocked commands must not read or remove recordings")

    monkeypatch.setattr(service.dataset, "_read_recording", forbidden)
    monkeypatch.setattr(service.dataset, "remove_files", forbidden)
    for command in (
        RemoveFilesCommand(indices=[0]),
        ApplyInterpretationCommand(candidate_id=candidate, confirmed=True),
    ):
        capability = policy.get(command.name)
        assert not capability.available
        assert "Reset the session" in " ".join(capability.reasons)
        result = service.execute(command)
        assert result.error_type is ErrorType.PRECONDITION
        assert "Reset the session" in result.message
        assert service.dataset.get_loaded_data_list() == previous
        assert service.dataset.get_epoch_data() is epoch_data
