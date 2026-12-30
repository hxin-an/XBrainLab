"""Failure-atomic contracts for post-command saliency notifications."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from threading import Barrier, Event

import pytest

from XBrainLab.backend.application.post_training_saliency import (
    PostCommandSaliencyNotificationBoundary,
    SaliencyTerminalNotification,
)
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingLifecycleEvent,
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingStateToken,
    TrainingTerminalOutcome,
)


def _notification(generation: int) -> SaliencyTerminalNotification:
    run = TrainingRunIdentity(trainer_id="boundary-test", run_id=generation)
    return SaliencyTerminalNotification(
        status=PostTrainingSaliencyStatus(
            phase=PostTrainingSaliencyPhase.SUCCEEDED,
            generation=generation,
            run=run,
            training_generation=generation,
            methods=("Gradient",),
            message="Automatic saliency completed.",
        ),
        analysis_event=TrainingLifecycleEvent(
            token=TrainingStateToken(generation=generation, stable=True),
            outcome=TrainingTerminalOutcome(
                state=TrainingOutcomeState.COMPLETED,
                run=run,
            ),
            publication_generation=generation,
        ),
    )


def test_immediate_handoff_failure_can_retry_same_generation_once(monkeypatch):
    delivered = []
    boundary = PostCommandSaliencyNotificationBoundary(delivered.append)
    notification = _notification(1)

    def fail(_batch):
        raise RuntimeError("queue unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(boundary, "_enqueue_deliveries", fail)
        with pytest.raises(RuntimeError, match="queue unavailable"):
            boundary.stage(notification)
    assert not delivered
    assert boundary.stage(notification)
    assert not boundary.stage(notification)
    assert delivered == [notification]


def test_capture_exit_queue_failure_keeps_nested_generation_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivered: list[SaliencyTerminalNotification] = []
    boundary = PostCommandSaliencyNotificationBoundary(delivered.append)
    first, second = _notification(1), _notification(2)
    original_enqueue = boundary._enqueue_deliveries
    enqueue_attempts = 0

    def fail_first_enqueue(
        notifications: list[SaliencyTerminalNotification],
    ) -> None:
        nonlocal enqueue_attempts
        enqueue_attempts += 1
        if enqueue_attempts == 1:
            raise RuntimeError("transient queue handoff failure")
        original_enqueue(notifications)

    monkeypatch.setattr(boundary, "_enqueue_deliveries", fail_first_enqueue)

    with (
        pytest.raises(RuntimeError, match="transient queue handoff failure"),
        boundary.capture(),
        boundary.capture(),
    ):
        assert boundary.stage(first)
        assert boundary.stage(second)

    assert delivered == []

    with boundary.capture():
        assert boundary.stage(first)
        with boundary.capture():
            assert boundary.stage(second)
        assert delivered == []

    assert delivered == [first, second]
    assert not boundary.stage(first)
    assert not boundary.stage(second)
    assert enqueue_attempts == 2
    assert boundary._reservations == {}


@pytest.mark.parametrize("recover", [False, True])
def test_concurrent_capture_has_one_owner_even_after_rollback(monkeypatch, recover):
    delivered = []
    boundary = PostCommandSaliencyNotificationBoundary(delivered.append)
    notification = _notification(1)
    barrier = Barrier(8, timeout=2)

    def compete(_index):
        barrier.wait()
        with boundary.capture():
            staged = boundary.stage(notification)
            barrier.wait()  # All claims compete before any capture commits.
            return staged

    if recover:

        def fail(_batch):
            raise RuntimeError("transient queue handoff failure")

        with monkeypatch.context() as fault:
            fault.setattr(boundary, "_enqueue_deliveries", fail)
            with pytest.raises(RuntimeError, match="transient"), boundary.capture():
                assert boundary.stage(notification)
        assert not delivered

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(compete, range(8)))
    assert sorted(results) == [False] * 7 + [True]
    assert delivered == [notification]


@pytest.mark.parametrize("fail_old", [False, True])
def test_newer_capture_can_commit_before_old_exits(monkeypatch, fail_old):
    delivered = []
    boundary = PostCommandSaliencyNotificationBoundary(delivered.append)
    old, new = _notification(1), _notification(2)

    def fail(_batch):
        raise RuntimeError("old capture failed")

    def commit():
        with boundary.capture():
            assert boundary.stage(old)
            assert Context().run(boundary.stage, new)
            assert delivered == [new]
            if fail_old:
                monkeypatch.setattr(boundary, "_enqueue_deliveries", fail)

    if fail_old:
        with pytest.raises(RuntimeError, match="old capture failed"):
            commit()
    else:
        commit()
    assert not boundary.stage(old)
    assert delivered == [new]
    assert boundary._reservations == {}


def test_reentrant_delivery_and_callback_failure_do_not_stall_newer_event() -> None:
    delivered: list[SaliencyTerminalNotification] = []
    attempts: list[SaliencyTerminalNotification] = []
    first = _notification(1)
    second = _notification(2)
    boundary: PostCommandSaliencyNotificationBoundary

    def deliver(notification: SaliencyTerminalNotification) -> None:
        attempts.append(notification)
        if notification == first and attempts.count(first) == 1:
            assert boundary.stage(second) is True
            raise RuntimeError("observer failure")
        delivered.append(notification)

    boundary = PostCommandSaliencyNotificationBoundary(deliver)

    assert boundary.stage(first) is True
    assert boundary.wait_for_idle(timeout=2.0)

    assert delivered == [first, second]
    assert attempts == [first, first, second]
    assert boundary.stage(first) is False
    assert boundary.stage(second) is False
    assert boundary._reservations == {}


def test_timer_constructor_failure_uses_autonomous_thread_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notification = _notification(1)
    attempts: list[SaliencyTerminalNotification] = []
    delivered = Event()

    def fail_once(item: SaliencyTerminalNotification) -> bool:
        attempts.append(item)
        if len(attempts) == 1:
            return False
        delivered.set()
        return True

    class _TimerConstructorFailure:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("timer constructor failed")

    boundary = PostCommandSaliencyNotificationBoundary(fail_once)
    monkeypatch.setattr(
        "XBrainLab.backend.training.lifecycle.Timer",
        _TimerConstructorFailure,
    )

    assert boundary.stage(notification) is True
    assert delivered.wait(timeout=2.0)
    assert boundary.wait_for_idle(timeout=0.1)
    assert attempts == [notification, notification]


@pytest.mark.parametrize("timer_failure", ["construct", "start"])
@pytest.mark.parametrize("thread_failure", ["construct", "start"])
def test_retry_owner_constructor_matrix_fails_closed_without_losing_queue(
    monkeypatch: pytest.MonkeyPatch,
    timer_failure: str,
    thread_failure: str,
) -> None:
    notification = _notification(1)
    attempts: list[SaliencyTerminalNotification] = []

    def fail_once(item: SaliencyTerminalNotification) -> bool:
        attempts.append(item)
        return len(attempts) > 1

    class _TimerFailure:
        daemon = False

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            if timer_failure == "construct":
                raise RuntimeError("timer constructor failed")

        def start(self) -> None:
            raise RuntimeError("timer start failed")

    class _ThreadFailure:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            if thread_failure == "construct":
                raise RuntimeError("thread constructor failed")

        def start(self) -> None:
            raise RuntimeError("thread start failed")

    boundary = PostCommandSaliencyNotificationBoundary(fail_once)
    with monkeypatch.context() as retry_faults:
        retry_faults.setattr(
            "XBrainLab.backend.training.lifecycle.Timer",
            _TimerFailure,
        )
        retry_faults.setattr(
            "XBrainLab.backend.training.lifecycle.Thread",
            _ThreadFailure,
        )

        assert boundary.stage(notification) is True

        state = boundary.delivery_state()
        assert state.pending_generations == (notification.status.generation,)
        assert state.active_generation is None
        assert state.delivered_generation == -1
        assert state.retry_owner_active is False
        assert state.retry_unavailable is True
        assert boundary.wait_for_idle(timeout=0.01) is False

    boundary.retry_pending()

    assert attempts == [notification, notification]
    assert boundary.wait_for_idle(timeout=0.1)
    state = boundary.delivery_state()
    assert state.pending_generations == ()
    assert state.delivered_generation == notification.status.generation
    assert state.retry_unavailable is False
