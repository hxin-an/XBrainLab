from __future__ import annotations

from dataclasses import dataclass, field, replace
from threading import Event
from time import monotonic

import pytest

from XBrainLab.backend.application import (
    training_resource_preview_coordinator as preview_coordinator_module,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.owned_work import (
    OwnedWorkKind,
    OwnedWorkPhase,
    OwnedWorkRegistry,
    owned_work_checkpoint,
)
from XBrainLab.backend.application.resource_guard import (
    RISK_SAFE,
    TrainingResourcePreviewContext,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
)
from XBrainLab.backend.application.training_resource_preview_coordinator import (
    TrainingResourcePreviewCoordinator,
)


def _request(generation: int) -> TrainingResourcePreviewRequest:
    return TrainingResourcePreviewRequest(
        request_generation=generation,
        publication_generation=7,
        model_name="EEGNet",
        model_params={},
        device="cuda:0",
        batch_size=16,
        optimizer="Adam",
    )


def _context() -> TrainingResourcePreviewContext:
    return TrainingResourcePreviewContext(
        input_shape=(2, 64),
        sample_count=8,
        class_count=2,
        sampling_frequency=128.0,
    )


def _result(request: TrainingResourcePreviewRequest) -> TrainingResourcePreviewResult:
    return TrainingResourcePreviewResult(
        request_generation=request.request_generation,
        publication_generation=request.publication_generation,
        requested_batch_size=request.batch_size,
        suggested_batch_size=request.batch_size,
        estimated_vram_bytes=1024,
        available_vram_bytes=1024**3,
        risk_level=RISK_SAFE,
        vram_known=True,
    )


def _assert_idle(coordinator: TrainingResourcePreviewCoordinator) -> None:
    assert coordinator.background_work_snapshot() == {
        "idle": True,
        "remaining_workers": 0,
        "alive_workers": 0,
        "active_jobs": 0,
        "pending_jobs": 0,
    }


@dataclass
class _HeldEstimate:
    """Block the first request so callers can queue, cancel or invalidate it."""

    checkpoints: bool = False
    generation: int = 7
    request: TrainingResourcePreviewRequest = field(default_factory=lambda: _request(1))
    started: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)
    calls: list[int] = field(default_factory=list)

    def estimate(
        self,
        request: TrainingResourcePreviewRequest,
        _context: TrainingResourcePreviewContext,
    ) -> TrainingResourcePreviewResult:
        self.calls.append(request.request_generation)
        if self.checkpoints:
            owned_work_checkpoint("Estimating training preview resources")
        if request.request_generation == 1:
            self.started.set()
            assert self.release.wait(timeout=2.0)
            if self.checkpoints:
                owned_work_checkpoint("Verifying training preview resources")
        return _result(request)


def test_close_cancels_active_and_pending_owned_preview_then_retry_succeeds() -> None:
    registry = OwnedWorkRegistry()
    held = _HeldEstimate(checkpoints=True)
    coordinator = TrainingResourcePreviewCoordinator(
        estimate=held.estimate,
        generation_is_current=lambda _generation: True,
        registry=registry,
    )
    active = coordinator.submit(held.request, _context())
    assert held.started.wait(timeout=2.0)
    pending = coordinator.submit(_request(2), _context())

    assert active.operation_id != pending.operation_id
    assert registry.snapshot(active.operation_id).kind is (
        OwnedWorkKind.TRAINING_RESOURCE_PREVIEW
    )
    assert registry.snapshot(active.operation_id).phase is OwnedWorkPhase.RUNNING
    assert registry.snapshot(pending.operation_id).phase is OwnedWorkPhase.PENDING

    started_at = monotonic()
    coordinator.begin_close()
    cancel_elapsed = monotonic() - started_at

    assert cancel_elapsed < 0.1
    assert registry.snapshot(active.operation_id).phase is OwnedWorkPhase.CANCELLING
    assert registry.snapshot(pending.operation_id).phase is OwnedWorkPhase.CANCELLED
    with pytest.raises(PreconditionError, match="closing"):
        pending.result(timeout=0.1)

    held.release.set()
    with pytest.raises(PreconditionError, match="closing"):
        active.result(timeout=2.0)
    assert coordinator.close(timeout=2.0)
    assert registry.snapshot(active.operation_id).phase is OwnedWorkPhase.CANCELLED
    assert registry.wait_for_idle(timeout=0.0)
    _assert_idle(coordinator)

    assert coordinator.cancel_close()
    retried = coordinator.submit(_request(3), _context())
    assert retried.result(timeout=2.0).request_generation == 3
    assert registry.snapshot(retried.operation_id).phase is OwnedWorkPhase.COMPLETED
    assert coordinator.close(timeout=2.0)
    assert held.calls == [1, 3]


@pytest.mark.parametrize("failure", ["construct", "start"])
def test_worker_start_failure_terminalizes_owned_preview(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    registry = OwnedWorkRegistry()
    operation_ids: list[str] = []

    class UnstartableThread:
        def __init__(self, **_kwargs):
            operation_ids.extend(op.operation_id for op in registry.active_snapshots())
            if failure == "construct":
                raise RuntimeError("thread unavailable")

        def start(self):
            raise RuntimeError("thread unavailable")

    coordinator = TrainingResourcePreviewCoordinator(
        estimate=lambda request, _context: _result(request),
        generation_is_current=lambda _generation: True,
        registry=registry,
    )
    with monkeypatch.context() as patch:
        patch.setattr(preview_coordinator_module, "Thread", UnstartableThread)
        with pytest.raises(RuntimeError, match="thread unavailable"):
            coordinator.submit(_request(1), _context())

    assert len(operation_ids) == 1
    assert registry.snapshot(operation_ids[0]).phase is OwnedWorkPhase.FAILED
    assert registry.active_snapshots() == ()
    _assert_idle(coordinator)
    retry = coordinator.submit(_request(1), _context())
    assert retry.result(timeout=2.0).request_generation == 1
    assert coordinator.close(timeout=2.0)


@pytest.mark.parametrize("claimed", [False, True], ids=["pending", "running"])
def test_interrupted_preview_admission_releases_operation_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch, claimed: bool
) -> None:
    registry = OwnedWorkRegistry()
    coordinator = TrainingResourcePreviewCoordinator(
        estimate=lambda request, _context: _result(request),
        generation_is_current=lambda _generation: True,
        registry=registry,
    )
    claim = registry.claim_start

    def interrupt(operation_id, **kwargs):
        if claimed:
            claim(operation_id, **kwargs)
        raise KeyboardInterrupt("preview admission interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(registry, "claim_start", interrupt)
        ticket = coordinator.submit(_request(1), _context())
        with pytest.raises(KeyboardInterrupt, match="preview admission interrupted"):
            ticket.result(timeout=2.0)
        assert ticket.done
        assert coordinator.wait_for_idle(timeout=2.0)
    failed = registry.snapshot(ticket.operation_id)
    assert failed.phase is OwnedWorkPhase.FAILED
    assert failed.message == "Training resource preview failed."
    assert registry.wait_for_idle(timeout=0.0)

    retry = coordinator.submit(_request(1), _context())
    assert retry.operation_id != ticket.operation_id
    assert retry.result(timeout=2.0).request_generation == 1
    assert coordinator.close(timeout=2.0)
    assert registry.snapshot(retry.operation_id).phase is OwnedWorkPhase.COMPLETED
    assert registry.wait_for_idle(timeout=0.0)


@pytest.fixture
def active_preview():
    held = _HeldEstimate()
    coordinator = TrainingResourcePreviewCoordinator(
        estimate=held.estimate,
        generation_is_current=lambda value: value == held.generation,
        registry=OwnedWorkRegistry(),
    )
    try:
        active = coordinator.submit(held.request, _context())
        assert held.started.wait(timeout=2.0)
        yield coordinator, active, held
    finally:
        held.release.set()
        assert coordinator.close(timeout=2.0)


def test_two_clients_share_one_active_estimate(active_preview):
    coordinator, first, held = active_preview
    request = held.request
    second = coordinator.submit(request, _context())
    held.release.set()
    result = first.result(timeout=2.0)
    assert result == second.result(timeout=2.0)
    assert result.receipt is not None
    assert result.request_generation == request.request_generation
    assert result.suggested_batch_size == request.batch_size
    assert held.calls == [1]
    assert coordinator.wait_for_idle(timeout=2.0)


def test_latest_pending_request_replaces_obsolete_pending_work(active_preview):
    coordinator, first, held = active_preview
    obsolete = coordinator.submit(_request(2), _context())
    latest = coordinator.submit(_request(3), _context())
    held.release.set()
    assert first.result(timeout=2.0).request_generation == 1
    with pytest.raises(PreconditionError, match="newer training resource preview"):
        obsolete.result(timeout=2.0)
    assert latest.result(timeout=2.0).request_generation == 3
    assert held.calls == [1, 3]


def test_generation_is_rechecked_after_estimation(active_preview):
    _, ticket, held = active_preview
    held.generation = 8
    held.release.set()
    with pytest.raises(PreconditionError, match="Training context changed"):
        ticket.result(timeout=2.0)


def test_close_fences_new_work_and_joins_owned_non_daemon_worker(active_preview):
    coordinator, ticket, held = active_preview
    assert coordinator.background_work_snapshot() == {
        "idle": False,
        "remaining_workers": 1,
        "alive_workers": 1,
        "active_jobs": 1,
        "pending_jobs": 0,
    }
    assert ticket.done is False

    assert coordinator.close(timeout=0.0) is False
    with pytest.raises(PreconditionError, match="closing"):
        coordinator.submit(_request(2), _context())

    held.release.set()

    with pytest.raises(PreconditionError, match="closing"):
        ticket.result(timeout=2.0)
    assert coordinator.close(timeout=2.0)
    assert ticket.done is True
    _assert_idle(coordinator)
    worker = coordinator.worker_thread
    assert worker is None or not worker.is_alive()

    assert coordinator.cancel_close() is True
    retried = coordinator.submit(_request(2), _context())
    assert retried.result(timeout=2.0).request_generation == 2
    assert coordinator.close(timeout=2.0)


@pytest.mark.parametrize(
    "change",
    [
        {"request_generation": 2},
        {"publication_generation": 8},
        {"requested_batch_size": 32, "suggested_batch_size": 32},
    ],
)
def test_preview_cannot_issue_a_receipt_for_a_different_draft(change):
    registry = OwnedWorkRegistry()
    coordinator = TrainingResourcePreviewCoordinator(
        estimate=lambda request, _: replace(_result(request), **change),
        generation_is_current=lambda generation: generation == 7,
        registry=registry,
    )
    try:
        ticket = coordinator.submit(_request(1), _context())
        with pytest.raises(PreconditionError, match="Training context changed"):
            ticket.result(timeout=2)
        assert registry.snapshot(ticket.operation_id).phase is OwnedWorkPhase.FAILED
    finally:
        assert coordinator.close()


def test_worker_exits_after_queue_becomes_idle() -> None:
    coordinator = TrainingResourcePreviewCoordinator(
        estimate=lambda request, _context: _result(request),
        generation_is_current=lambda _generation: True,
        registry=OwnedWorkRegistry(),
    )

    result = coordinator.submit(_request(1), _context()).result(timeout=2.0)

    assert result.request_generation == 1
    assert coordinator.wait_for_idle(timeout=2.0)
    assert coordinator.worker_thread is None
