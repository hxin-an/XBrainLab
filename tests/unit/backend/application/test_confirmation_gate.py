"""Strict confirmation typing at public application boundaries."""

from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _configured_training_service,
    _review_replacement,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CommandName,
    ConfigureTrainingCommand,
    ErrorType,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    ResetSessionCommand,
    TrainCommand,
)


@pytest.mark.parametrize("confirmation", [False, "false", 1])
def test_command_gate_enforces_confirmation_before_training(confirmation: object):
    service = _configured_training_service()
    before = service.pipeline_transaction.capture()
    start = MagicMock()
    service.training.start_training = start

    result = service.execute(TrainCommand(confirmed=cast(Any, confirmation)))

    assert result.failed
    start.assert_not_called()
    assert service.study.trainer is None
    assert service.pipeline_transaction.capture() == before
    if confirmation is False:
        assert result.error_type is ErrorType.CONFIRMATION_REQUIRED
    else:
        assert result.error_type is ErrorType.VALIDATION
        assert result.recoverable
        assert "confirmed must be a boolean" in result.message
        assert result.diagnostics["confirmation_field"] == "confirmed"
        assert result.diagnostics["expected_type"] == "boolean"
        assert result.diagnostics["received_type"] == type(confirmation).__name__


@pytest.mark.parametrize("invalid_confirmation", ["false", 1])
def test_command_gate_rejects_non_boolean_resource_preflight_confirmation(
    invalid_confirmation: object,
    tmp_path: Path,
) -> None:
    service = ApplicationService()
    path = tmp_path / "confirmed_raw.fif"
    _write_reviewed_epoch_fixture(path)
    candidate = _review_replacement(service, path)
    load = MagicMock()
    service.dataset._read_recording = load

    result = service.execute(
        ApplyInterpretationCommand(
            candidate_id=candidate,
            confirmed=True,
            resource_preflight_confirmed=cast(Any, invalid_confirmation),
        ),
    )

    assert result.failed is True
    assert result.error_type is ErrorType.VALIDATION
    assert result.recoverable is True
    assert "resource_preflight_confirmed must be a boolean" in result.message
    assert result.diagnostics["confirmation_field"] == "resource_preflight_confirmed"
    assert result.diagnostics["expected_type"] == "boolean"
    assert result.diagnostics["received_type"] == type(invalid_confirmation).__name__
    load.assert_not_called()
    assert not service.study.loaded_data_list


def _load_recording(service: ApplicationService):
    recording = _minimal_raw(Path("confirmed_raw.fif"))
    service.study.set_loaded_data_list([recording], force_update=True)
    service.get_state()
    return recording


def test_expected_publication_is_checked_after_command_lock_acquisition(
    monkeypatch,
) -> None:
    """A queued destructive command cannot execute after publication A becomes B."""
    service = ApplicationService()
    publication_a = service.get_view_publication()
    queued = Event()
    results = []
    lock = service._command_lock

    @contextmanager
    def signal_lock_attempt():
        queued.set()
        with lock:
            yield

    def _execute_confirmed_reset() -> None:
        results.append(
            service.execute(
                ResetSessionCommand(confirmed=True),
                expected_publication_generation=publication_a.generation,
            )
        )

    with lock:
        with monkeypatch.context() as patch:
            patch.setattr(service, "_command_lock", signal_lock_attempt())
            thread = Thread(target=_execute_confirmed_reset, daemon=True)
            thread.start()
            assert queued.wait(timeout=THREAD_WATCHDOG_SECONDS)
        recording = _load_recording(service)
        publication_b = service.get_view_publication()
        assert publication_b.generation > publication_a.generation

    thread.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert thread.is_alive() is False
    assert len(results) == 1
    result = results[0]
    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.changed_state.any_changed() is False
    assert result.diagnostics["stale_publication"] is True
    assert result.diagnostics["expected_publication_generation"] == (
        publication_a.generation
    )
    assert result.diagnostics["current_publication_generation"] == (
        publication_b.generation
    )
    assert service.study.loaded_data_list == [recording]


def test_expected_publication_rejects_an_unusable_committed_view() -> None:
    service = ApplicationService()
    recording = _load_recording(service)
    publication = service.get_view_publication()
    service._view_coordinator.mark_stale("state refresh failed")

    result = service.execute(
        ResetSessionCommand(confirmed=True),
        expected_publication_generation=publication.generation,
    )

    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.diagnostics["stale_publication"] is True
    assert result.diagnostics["publication_usable"] is False
    assert service.study.loaded_data_list == [recording]


@pytest.mark.parametrize("query", ["state", "data_lists", "training_history"])
def test_query_rejects_stale_generation_before_domain_read(query: str) -> None:
    service = ApplicationService()
    reviewed = service.get_view_publication()
    _load_recording(service)
    current = service.get_view_publication()
    domain_read = MagicMock()
    service.query_state_commands.handle_query_state = domain_read

    result = service.execute(
        QueryStateCommand(query=query),
        expected_publication_generation=reviewed.generation,
    )

    assert current.generation > reviewed.generation
    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.diagnostics["stale_publication"] is True
    assert result.diagnostics["current_publication_generation"] == (current.generation)
    assert result.state == current.state
    assert result.diagnostics["expected_publication_generation"] == reviewed.generation
    domain_read.assert_not_called()


def test_generation_bound_state_query_returns_one_atomic_publication() -> None:
    service = ApplicationService()
    reviewed = service.get_view_publication()
    _load_recording(service)
    later = service.get_view_publication()
    assert later.generation > reviewed.generation
    committed_read = MagicMock(side_effect=[reviewed, later])
    service._view_coordinator.committed_summary = committed_read

    result = service.execute(
        QueryStateCommand(query="state"),
        expected_publication_generation=reviewed.generation,
    )

    assert result.ok is True
    assert result.state == reviewed.state
    assert result.diagnostics["state"] == reviewed.state.to_dict()
    assert result.diagnostics["publication_generation"] == reviewed.generation
    assert result.diagnostics["publication_revision"] == reviewed.revision
    assert committed_read.call_count == 1


@pytest.mark.parametrize("name", ["evaluate", "visualize", "query_state"])
def test_invalid_read_preserves_the_last_mutation_error(name: str) -> None:
    with closing(ApplicationService()) as service:
        failure = service.execute(ConfigureTrainingCommand(model_name="invalid-model"))
        assert failure.failed and failure.state.last_error is not None

        result = service.execute(SimpleNamespace(name=name))

        assert result.failed and result.error_type is ErrorType.VALIDATION
        assert result.diagnostics["read_only_query"] is True
        assert service.get_state().last_error == failure.state.last_error


@pytest.mark.parametrize("query", ["state", "data_summary", "data_lists"])
def test_misnamed_query_is_rejected_for_snapshot_and_live_reads(query: str) -> None:
    class MisnamedQuery(QueryStateCommand):
        _name = CommandName.RESET_SESSION

    with closing(ApplicationService()) as service:
        result = service.execute(MisnamedQuery(query=query))
        assert result.failed and result.error_type is ErrorType.VALIDATION
        assert not result.changed_state.any_changed()


def test_misnamed_reset_cannot_use_scan_permission():
    class MisnamedReset(ResetSessionCommand):
        _name = CommandName.SCAN_SOURCE

    class AmbiguousReset(ReloadInterpretationRecipeCommand, ResetSessionCommand):
        pass

    service = ApplicationService()
    recording = _load_recording(service)
    assert service.execute(MisnamedReset()).failed
    assert service.execute(AmbiguousReset("missing.json")).failed
    assert service.dataset.get_loaded_data_list() == [recording]


def test_changed_command_name_cannot_replace_the_admitted_handler():
    names = iter((CommandName.NEW_SESSION,))

    class ChangingReset(ResetSessionCommand):
        @property
        def name(self):
            return next(names, CommandName.RESET_SESSION)

    with closing(ApplicationService()) as service:
        recording = _load_recording(service)
        result = service.execute(ChangingReset(confirmed=True))
        assert result.failed and result.error_type is ErrorType.VALIDATION
        assert service.dataset.get_loaded_data_list() == [recording]


def test_confirmed_reset_rechecks_shared_study_after_refresh():
    service = ApplicationService()
    generation = service.get_view_publication().generation
    # Another entry may update the Study without refreshing this service's view.
    recording = _minimal_raw(Path("incoming_raw.fif"))
    service.study.set_loaded_data_list([recording], force_update=True)
    result = service.execute(
        ResetSessionCommand(confirmed=True),
        expected_publication_generation=generation,
    )
    assert result.failed and result.diagnostics["stale_publication"]
    assert service.dataset.get_loaded_data_list() == [recording]
