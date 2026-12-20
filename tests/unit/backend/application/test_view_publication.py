"""Recovery contracts for the atomic application view publication."""

from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import replace
from threading import Event, Thread
from unittest.mock import MagicMock

import pytest

from tests.summary_data import raw_summary_row
from XBrainLab.backend.application.commands import CommandName, QueryStateCommand
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewCoordinator,
    ApplicationViewPublication,
)
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingReadBoundary,
    TrainingRunIdentity,
    TrainingStateToken,
)
from XBrainLab.backend.training.trainer import Trainer

THREAD_WATCHDOG_SECONDS = 2.0


def test_live_training_updates_do_not_starve_a_stable_publication_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real tracked update arriving mid-read waits for one coherent capture."""
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    service = ApplicationService(study)
    original_build = service.state_snapshot.build
    writers: list[Thread] = []
    updates: list[Event] = []

    def build_while_training_updates(**kwargs):
        state = original_build(**kwargs)
        started = Event()
        updated = Event()

        def update_progress():
            started.set()
            trainer.set_interrupt()
            updated.set()

        writer = Thread(target=update_progress)
        writers.append(writer)
        updates.append(updated)
        writer.start()
        assert started.wait(THREAD_WATCHDOG_SECONDS)
        # Before the repair this completes inside every optimistic capture,
        # exhausting all attempts. A protected read releases the writer after
        # its state, training history and boundary have been captured together.
        updated.wait(0.05)
        return state

    monkeypatch.setattr(service.state_snapshot, "build", build_while_training_updates)
    try:
        for _ in range(3):
            state = service.get_state()
            publication = service._view_coordinator.committed()
            assert state.state_reliable is True
            assert publication.usable is True
            assert publication.state == state
            for writer in writers:
                writer.join(THREAD_WATCHDOG_SECONDS)
            assert all(update.is_set() for update in updates)
    finally:
        for writer in writers:
            writer.join(THREAD_WATCHDOG_SECONDS)
        assert not any(writer.is_alive() for writer in writers)


def test_publication_during_active_training_mutation_still_fails_closed() -> None:
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    service = ApplicationService(study)
    mutating = Event()
    finish = Event()

    def unfinished_update():
        with trainer._state_tracker.mutation():
            trainer.progress_text = "partial update"
            mutating.set()
            assert finish.wait(THREAD_WATCHDOG_SECONDS)
            trainer.progress_text = "completed update"

    writer = Thread(target=unfinished_update)
    writer.start()
    try:
        assert mutating.wait(THREAD_WATCHDOG_SECONDS)
        before = time.monotonic()
        state = service.get_state()
        assert time.monotonic() - before < 1.0
        assert state.state_reliable is False
        assert service._view_coordinator.committed().usable is False
    finally:
        finish.set()
        writer.join(THREAD_WATCHDOG_SECONDS)
    assert not writer.is_alive()
    assert service.get_state().state_reliable is True
    assert service._view_coordinator.committed().usable is True


def test_publication_waits_for_an_already_active_short_training_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Busy-at-entry is different from an update starting inside a stable read."""
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    service = ApplicationService(study)
    # Enlarge only the test budget to distinguish notification from sleeping
    # until a timeout; production waits at most 50 ms per busy attempt.
    monkeypatch.setattr(
        "XBrainLab.backend.training.state_tracker._STABLE_READ_WAIT_SECONDS", 1.0
    )
    mutating = Event()
    finish_update = Event()
    reading = Event()
    read_done = Event()
    states = []

    def update():
        with trainer._state_tracker.mutation():
            trainer.progress_text = "partial update"
            mutating.set()
            assert finish_update.wait(THREAD_WATCHDOG_SECONDS)
            trainer.progress_text = "completed update"

    def read():
        reading.set()
        states.append(service.get_state())
        read_done.set()

    writer = Thread(target=update)
    reader = Thread(target=read)
    writer.start()
    try:
        assert mutating.wait(THREAD_WATCHDOG_SECONDS)
        reader.start()
        assert reading.wait(THREAD_WATCHDOG_SECONDS)
        # Tight optimistic retries used to return unavailable before this short
        # update could finish. A bounded wait must let the writer complete.
        assert not read_done.wait(0.02)
        finish_update.set()
        assert read_done.wait(0.2), "Mutation completion must notify, not sleep"
    finally:
        finish_update.set()
        writer.join(THREAD_WATCHDOG_SECONDS)
        if reader.ident is not None:
            reader.join(THREAD_WATCHDOG_SECONDS)
    assert not writer.is_alive()
    assert not reader.is_alive()
    assert len(states) == 1
    assert states[0].state_reliable is True
    assert service._view_coordinator.committed().usable is True


def test_failed_snapshot_releases_training_and_saliency_publication_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    service = ApplicationService(study)
    original_build = service.state_snapshot.build

    def broken_build(**_kwargs):
        # The status read is reentrant inside the coherent publication scope.
        assert study.training_manager.get_post_training_saliency_status().phase is (
            PostTrainingSaliencyPhase.IDLE
        )
        raise RuntimeError("read failed inside snapshot")

    monkeypatch.setattr(service.state_snapshot, "build", broken_build)
    with pytest.raises(RuntimeError, match="read failed inside snapshot"):
        service.get_state()
    assert service._view_coordinator.committed().usable is False

    completed = Event()

    def next_update():
        study.training_manager.capture_training_read_boundary()
        trainer.set_interrupt()
        study.training_manager.get_post_training_saliency_status()
        completed.set()

    writer = Thread(target=next_update)
    writer.start()
    writer.join(THREAD_WATCHDOG_SECONDS)
    assert not writer.is_alive()
    assert completed.is_set()
    monkeypatch.setattr(service.state_snapshot, "build", original_build)
    assert service.get_state().state_reliable is True


def _boundary(
    identity: str | None = None,
    *,
    generation: int = 0,
    stable: bool = True,
) -> TrainingReadBoundary:
    return TrainingReadBoundary(
        trainer_identity=identity,
        token=TrainingStateToken(generation=generation, stable=stable),
    )


@pytest.mark.parametrize("drift", [None, "generation", "trainer"])
def test_refresh_samples_one_boundary_per_attempt(monkeypatch, drift):
    service = ApplicationService(Study())
    count = 0

    def boundary():
        nonlocal count
        count += 1
        return _boundary(
            str(count) if drift == "trainer" else None,
            generation=count if drift == "generation" else 0,
        )

    monkeypatch.setattr(service.training_runtime, "capture_read_boundary", boundary)
    try:
        state = service.get_state()
        assert state.state_reliable is (drift is None)
        assert count == (6 if drift else 2)
    finally:
        service.close()


def test_opportunistic_failure_fails_closed_then_publishes_a_new_generation() -> None:
    initial = ApplicationStateSnapshot.empty()
    build_state = MagicMock(
        side_effect=[
            (initial, ()),
            RuntimeError("transient snapshot failure"),
            (initial, ()),
        ]
    )
    boundary = _boundary()
    coordinator = ApplicationViewCoordinator(
        build_state=build_state,
        capture_training_boundary=lambda: boundary,
    )

    coordinator.refresh_opportunistic()
    failed = coordinator.committed()

    assert failed.usable is False
    assert failed.state.state_reliable is False
    assert failed.generation == 1
    assert failed.refresh_error == "transient snapshot failure"

    coordinator.refresh_opportunistic()
    recovered = coordinator.committed()

    assert recovered.usable is True
    assert recovered.state == initial
    assert recovered.generation > failed.generation
    assert recovered.refresh_error is None


def test_strict_failure_self_heals_on_the_next_safe_publication_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ApplicationService(Study())
    delivered: list[ApplicationViewPublication] = []
    service.subscribe(
        APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        delivered.append,
    )
    initial = service._view_coordinator.committed()
    recovered_state = replace(initial.state, pipeline_stage="data_loaded")
    build_state = MagicMock(
        side_effect=[
            RuntimeError("transient strict read failure"),
            (recovered_state, ()),
        ]
    )
    monkeypatch.setattr(service.state_snapshot, "build", build_state)

    with pytest.raises(RuntimeError, match="transient strict read failure"):
        service.get_state()

    failed = service._view_coordinator.committed()
    assert failed.usable is False
    assert failed.generation == initial.generation

    recovered = service.get_view_publication()

    assert recovered.usable is True
    assert recovered.state == recovered_state
    assert recovered.generation > failed.generation
    assert build_state.call_count == 2
    assert delivered == [recovered]


def test_failed_reentrant_live_reads_leave_committed_view_unchanged(monkeypatch):
    study = Study()
    writer = ApplicationService(study)
    reader = ApplicationService(study)
    initial = reader.get_view_publication()

    def fail(**kwargs):
        raise RuntimeError("incomplete live state")

    with writer._command_lock, study._defer_publication(mutating=True):
        monkeypatch.setattr(reader.state_snapshot, "build", fail)
        with pytest.raises(RuntimeError, match="incomplete live state"):
            reader.get_state()
        assert reader.get_view_publication() == initial

        unreliable = initial.state.with_unreliable_training("incomplete live state")
        monkeypatch.setattr(
            reader.state_snapshot, "build", lambda **kw: (unreliable, ())
        )
        assert not reader.get_state().state_reliable
        assert reader.get_view_publication() == initial


def test_safe_read_does_not_recover_publication_during_a_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ApplicationService(Study())
    initial = service._view_coordinator.committed()
    recovered_state = replace(initial.state, pipeline_stage="data_loaded")
    build_state = MagicMock(return_value=(recovered_state, ()))
    monkeypatch.setattr(service.state_snapshot, "build", build_state)
    service._view_coordinator.mark_stale("mutation in progress")

    with service._command_lock, service.study._defer_publication(mutating=True):
        during_mutation = service.get_view_publication()
    assert during_mutation.usable is False
    assert during_mutation.generation == initial.generation
    build_state.assert_not_called()

    recovered = service.get_view_publication()

    assert recovered.usable is True
    assert recovered.state == recovered_state
    assert recovered.generation > during_mutation.generation
    assert build_state.call_count == 1


def test_stale_publication_read_does_not_wait_for_the_command_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ApplicationService(Study())
    monkeypatch.setattr(service.state_snapshot, "build", _forbidden_build)
    service._view_coordinator.mark_stale("mutation owns the command lock")
    lock_acquired = Event()
    release_lock = Event()
    holder_timed_out = Event()
    query_completed = Event()
    publications = []

    def hold_command_lock() -> None:
        with service._command_lock:
            lock_acquired.set()
            if not release_lock.wait(timeout=THREAD_WATCHDOG_SECONDS):
                holder_timed_out.set()

    def read_publication() -> None:
        publications.append(service.get_view_publication())
        query_completed.set()

    holder = Thread(target=hold_command_lock)
    holder.start()
    assert lock_acquired.wait(timeout=THREAD_WATCHDOG_SECONDS)

    reader = Thread(target=read_publication)
    started_at = time.perf_counter()
    reader.start()
    completed_while_locked = query_completed.wait(timeout=0.2)
    elapsed = time.perf_counter() - started_at
    holder_owned_lock = (
        holder.is_alive()
        and not holder_timed_out.is_set()
        and not release_lock.is_set()
    )

    release_lock.set()
    holder.join(timeout=THREAD_WATCHDOG_SECONDS)
    reader.join(timeout=THREAD_WATCHDOG_SECONDS)
    assert completed_while_locked is True
    assert elapsed < 0.2
    assert holder_owned_lock is True
    assert holder.is_alive() is False
    assert reader.is_alive() is False
    publication = publications[0]
    assert publication.usable is False


def _cancelled_saliency() -> PostTrainingSaliencyStatus:
    return PostTrainingSaliencyStatus(
        phase=PostTrainingSaliencyPhase.CANCELLED,
        generation=1,
        run=TrainingRunIdentity(trainer_id="trainer-1", run_id=1),
        training_generation=None,
        methods=("Gradient",),
        message="Automatic saliency was cancelled.",
    )


def test_rejected_query_preserves_pending_saliency_until_a_valid_read() -> None:
    class MisnamedQuery(QueryStateCommand):
        _name = CommandName.RESET_SESSION

    service = ApplicationService(Study())
    service._view_coordinator.mark_stale("pending saliency delivery")
    pending = _cancelled_saliency()
    service.training_publications.remember_saliency_terminal(pending)
    try:
        assert service.execute(MisnamedQuery()).failed
        assert service.training_publications.pending_saliency_terminal() == pending
        service.execute(QueryStateCommand())
        assert service.training_publications.pending_saliency_terminal() is None
    finally:
        service.close()


@pytest.mark.parametrize("stale", [False, True])
def test_published_state_query_does_not_wait_to_reconcile_pending_saliency(
    stale,
) -> None:
    service = ApplicationService(Study())
    if stale:
        service._view_coordinator.mark_stale("pending saliency delivery")
    publication = service._view_coordinator.committed()
    results = []
    service.training_publications.remember_saliency_terminal(_cancelled_saliency())
    lock_acquired = Event()
    release_lock = Event()
    query_finished = Event()

    def hold_command_lock() -> None:
        with service._command_lock:
            lock_acquired.set()
            release_lock.wait(timeout=THREAD_WATCHDOG_SECONDS)

    def read_state() -> None:
        results.append(
            service.execute(
                QueryStateCommand(query="state"),
                expected_publication_generation=None
                if stale
                else publication.generation,
            )
        )
        query_finished.set()

    holder = Thread(target=hold_command_lock)
    query = Thread(target=read_state)
    holder.start()
    assert lock_acquired.wait(timeout=THREAD_WATCHDOG_SECONDS)
    query.start()

    completed_without_unlock = query_finished.wait(timeout=0.2)
    release_lock.set()
    holder.join(timeout=THREAD_WATCHDOG_SECONDS)
    query.join(timeout=THREAD_WATCHDOG_SECONDS)

    assert completed_without_unlock is True
    assert holder.is_alive() is False
    assert query.is_alive() is False
    (result,) = results
    assert result.failed is stale
    assert result.state == publication.state
    assert result.diagnostics["publication_revision"] == publication.revision
    assert result.diagnostics["view_stale"] is stale
    service.close()


def test_unreliable_recovery_snapshot_remains_fail_closed() -> None:
    initial = ApplicationStateSnapshot.empty()
    unreliable = replace(
        initial,
        pipeline_stage="data_loaded",
        state_reliable=False,
        read_errors=["training snapshot changed"],
    )
    coordinator = ApplicationViewCoordinator(
        build_state=MagicMock(side_effect=[(initial, ()), (unreliable, ())]),
        capture_training_boundary=lambda: _boundary(),
    )

    coordinator.refresh_opportunistic()
    publication = coordinator.committed()

    assert publication.usable is False
    assert publication.verified is False
    assert publication.stale is True
    assert publication.state.state_reliable is False
    assert publication.state.pipeline_stage == "unavailable"
    assert publication.generation == 1
    assert publication.refresh_error == "training snapshot changed"


@pytest.mark.parametrize("query", ["state", "data_summary"])
def test_published_state_query_reads_only_the_committed_fail_closed_view(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
) -> None:
    service = ApplicationService(Study())
    initial = service._view_coordinator.committed()
    monkeypatch.setattr(service.state_snapshot, "build", _forbidden_build)
    service._view_coordinator.mark_stale("transient query read failure")

    result = service.execute(QueryStateCommand(query=query))

    assert result.failed is True
    assert result.state.state_reliable is False
    assert result.diagnostics["view_verified"] is False
    assert result.diagnostics["view_stale"] is True
    assert result.diagnostics["publication_generation"] == initial.generation
    if query == "state":
        assert result.diagnostics["state_reliable"] is False
        # Larger studies exhaust the serializer budget in this order.
        assert list(result.to_public_dict()["diagnostics"])[:2] == [
            "state",
            "capabilities",
        ]
    else:
        assert result.diagnostics["query"] == "data_summary"
        assert "state" not in result.diagnostics


def _forbidden_build(*args, **kwargs):
    pytest.fail("publication read rebuilt stale state")


def test_publication_generation_changes_when_only_training_identity_changes() -> None:
    state = ApplicationStateSnapshot.empty()
    first = _boundary("trainer-a", generation=2)
    second = _boundary("trainer-b", generation=2)
    boundaries = iter((first, first, second, second))
    coordinator = ApplicationViewCoordinator(
        build_state=lambda _: (state, ()),
        capture_training_boundary=lambda: next(boundaries),
    )

    initial = coordinator.committed()
    refreshed = coordinator.refresh_strict()
    publication = coordinator.committed()

    assert refreshed == state
    assert publication.state == state
    assert publication.training_boundary == second
    assert publication.generation > initial.generation


@pytest.mark.parametrize(
    "refresh", [False, True], ids=["initial-drift", "refresh-drift"]
)
def test_publication_keeps_history_and_state_inside_one_boundary(refresh: bool) -> None:
    first = _boundary("trainer-a", generation=1)
    second = _boundary("trainer-a", generation=2)
    boundaries = iter(
        ([first, first] if refresh else []) + [first, second, second, second]
    )
    sequence = ([-1] if refresh else []) + [0, 1]
    epochs = iter(sequence)
    states = iter(sequence)
    empty = ApplicationStateSnapshot.empty()

    def build_state(_boundary):
        row = {"identity": {"plan_index": 0, "run_index": 0}, "epoch": next(epochs)}
        return replace(
            empty, training=replace(empty.training, run_count=next(states))
        ), (row,)

    coordinator = ApplicationViewCoordinator(
        build_state=build_state,
        capture_training_boundary=lambda: next(boundaries),
    )
    initial = coordinator.committed()
    assert initial.usable is refresh
    if not refresh:
        assert (
            initial.refresh_error
            == "Training state changed during application initialization."
        )
    assert coordinator.refresh_strict().training.run_count == 1
    publication = coordinator.committed()
    assert publication.usable
    assert publication.training_boundary == second
    assert publication.training_history == (
        {"identity": {"plan_index": 0, "run_index": 0}, "epoch": 1},
    )


def test_initial_unstable_training_does_not_read_live_history() -> None:
    service = ApplicationService(Study())
    service.state_snapshot._history_rows = MagicMock(
        side_effect=AssertionError("unverified history")
    )
    coordinator = ApplicationViewCoordinator(
        build_state=service.state_snapshot.build,
        capture_training_boundary=lambda: _boundary(stable=False),
    )
    initial = coordinator.committed()
    assert not initial.usable
    assert initial.training_history == ()
    assert initial.data_summary_rows is None


def test_publication_detaches_rows_before_unlock_and_isolates_each_reader():
    values = [1]

    @contextmanager
    def snapshot_read():
        yield
        values.clear()

    def build_state(_):
        return ApplicationStateSnapshot.empty(), ({"epochs": list(values)},)

    coordinator = ApplicationViewCoordinator(
        build_state=build_state,
        capture_training_boundary=lambda: _boundary(),
        training_snapshot_read=snapshot_read,
        build_data_summary_rows=lambda: [{"event": {"labels": values}}],
    )
    for epoch in (1, 2):
        if epoch == 1:
            publication = coordinator.committed()
        else:
            values.append(epoch)
            coordinator.refresh_opportunistic()
            publication = coordinator.committed()
        assert not values
        assert publication.training_history is not None
        assert publication.data_summary_rows is not None
        assert publication.training_history == ({"epochs": [epoch]},)
        assert publication.data_summary_rows == ({"event": {"labels": [epoch]}},)
        publication.training_history[0]["epochs"].clear()
        publication.data_summary_rows[0]["event"]["labels"].clear()
        committed = coordinator.committed()
        assert committed.training_history == ({"epochs": [epoch]},)
        assert committed.data_summary_rows == ({"event": {"labels": [epoch]}},)


def test_application_service_publication_captures_detached_data_summary_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visible aggregate summaries must share the committed view revision."""
    service = ApplicationService(Study())
    raw_rows = [raw_summary_row()]
    monkeypatch.setattr(service.dataset, "get_loaded_data_rows", lambda: raw_rows)
    monkeypatch.setattr(service.dataset, "get_preprocessed_data_rows", list)

    try:
        service.get_state()
        publication = service.get_view_publication()

        assert publication.data_summary_rows is not None
        assert publication.data_summary_rows == tuple(raw_rows)
        raw_rows[0]["event"]["labels"].append("unexpected")
        assert publication.data_summary_rows[0]["event"]["labels"] == ["left", "right"]
        assert publication.usable is True
    finally:
        service.close()


def test_state_only_refresh_does_not_copy_history_for_an_unused_view():
    copies = []

    class HistoryRow(dict):
        def __deepcopy__(self, memo):
            copies.append(self["epoch"])
            return HistoryRow(self)

    epochs = iter((1, 2))

    def build_state(_):
        return ApplicationStateSnapshot.empty(), (HistoryRow(epoch=next(epochs)),)

    coordinator = ApplicationViewCoordinator(
        build_state=build_state,
        capture_training_boundary=lambda: _boundary(),
    )
    assert copies == []
    coordinator.mark_stale("loading")
    state = coordinator.refresh_strict()
    assert coordinator.generation == 2
    assert copies == []
    state.read_errors.append("reader")
    committed = coordinator.committed()
    assert committed.training_history == ({"epoch": 2},)
    assert committed.state.read_errors == []
    assert copies == [2]
