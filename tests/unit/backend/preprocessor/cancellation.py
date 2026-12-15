"""Pause multi-recording work at a known boundary and verify cancellation."""

from threading import Event, Thread

from XBrainLab.backend.application.owned_work import (
    OwnedOperationCancelledError,
    OwnedWorkPhase,
    OwnedWorkRegistry,
)
from XBrainLab.backend.dataset.recording import Raw


def cancel_during_second_recording(kind, stage, source: Raw, process):
    """Pause after the second real transform, before its progress checkpoint."""
    entered, release = Event(), Event()
    processed: list[str] = []

    class ObservedRecording(Raw):
        def add_preprocess(self, desc: str) -> None:
            super().add_preprocess(desc)
            processed.append(self.get_subject_name())
            if len(processed) == 2:
                entered.set()
                assert release.wait(timeout=2.0)

    events, labels = source.get_event_list()
    rows: list[Raw] = []
    for index in range(3):
        row = ObservedRecording(source.get_filepath(), source.get_mne().copy())
        row.set_subject_name(str(index))
        if labels:
            row.set_event(events.copy(), labels.copy())
        rows.append(row)

    registry = OwnedWorkRegistry()
    operation = registry.begin(kind, cancellable=True)
    cancellation_errors = []
    thread_errors = []

    def run():
        try:
            with registry.bind(operation.operation_id):
                registry.claim_start(operation.operation_id)
                process(rows)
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
    assert processed == ["0", "1"]
    assert all(row.get_preprocess_history() == [] for row in rows)
