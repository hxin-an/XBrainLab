"""Run a real import or EEG transform across a controlled worker pause."""

import time
from contextlib import contextmanager

import pytest

from tests.unit.backend.application.interpretation_test_support import (
    _pause_import_step,
    _paused_import,
)
from XBrainLab.backend.application import ChangedState, ErrorType
from XBrainLab.backend.application.owned_work import OwnedWorkPhase


@contextmanager
def paused_at(service, command, owner, method):
    with pytest.MonkeyPatch.context() as patcher:
        events = _pause_import_step(patcher, method, owner=owner)
        with _paused_import(service, command, *events) as work:
            yield work


def assert_unlocked(service):
    assert service._command_lock.acquire(blocking=False)
    service._command_lock.release()


def cancel_promptly(service, operation):
    assert_unlocked(service)
    started = time.monotonic()
    assert service.cancel_owned_operation(operation.operation_id) is True
    assert time.monotonic() - started < 0.1


def assert_cancelled(service, operation, results, before):
    (result,) = results
    assert result.failed
    assert result.error_type is ErrorType.CANCELLED
    assert result.changed_state == ChangedState()
    assert result.state == before.state
    assert result.diagnostics["state_preserved"] is True
    assert (
        service.get_owned_operation(operation.operation_id).phase
        is OwnedWorkPhase.CANCELLED
    )
    assert service.get_view_publication() == before
    assert service.get_state().last_error is None
    return result


def retry_after_cancel(service, command):
    retry = service.begin_owned_operation(command)
    result = service.execute(command, operation_id=retry.operation_id)
    assert result.ok
    assert (
        service.get_owned_operation(retry.operation_id).phase
        is OwnedWorkPhase.COMPLETED
    )
    return result
