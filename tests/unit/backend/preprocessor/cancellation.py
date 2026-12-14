"""Pause multi-recording work at a known boundary and verify cancellation."""

from threading import Thread

from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkPhase,
    OwnedWorkRegistry,
)


def cancel_during_second_recording(kind, stage, entered, release, process):
    registry = OwnedWorkRegistry()
    operation = registry.begin(kind, cancellable=True)
    cancellation_errors = []
    thread_errors = []

    def run():
        try:
            with registry.bind(operation.operation_id):
                registry.claim_start(operation.operation_id)
                process()
        except OwnedOperationCancelledError as exc:
            cancellation_errors.append(exc)
        except BaseException as exc:
            thread_errors.append(exc)

    worker = Thread(target=run, daemon=True)
    worker.start()
    try:
        assert entered.wait(timeout=2.0)
        active = registry.snapshot(operation.operation_id)
        assert active.stage == stage
        assert active.completed == 1
        assert active.total == 3
        assert active.indeterminate is False
        assert registry.cancel(operation.operation_id) is True
    finally:
        release.set()
        worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert thread_errors == []
    assert len(cancellation_errors) == 1
    assert registry.snapshot(operation.operation_id).phase is OwnedWorkPhase.CANCELLED
