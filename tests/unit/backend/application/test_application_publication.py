"""Application boundary: publication behavior."""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
)
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from tests.unit.backend.training.plan_fixtures import tiny_cpu_plan
from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    ChangedState,
    CommandName,
    CommandResult,
    ErrorType,
    EvaluateCommand,
    NewSessionCommand,
    QueryStateCommand,
    ResetSessionCommand,
    SaliencyCommand,
    ScanSourceCommand,
    VisualizeCommand,
)
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
)
from XBrainLab.backend.application.view_publication import ApplicationViewStore
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.record import (
    RecordKey,
    TrainRecordKey,
)
from XBrainLab.backend.training.state import (
    TrainingLifecycleEvent,
    TrainingOutcomeState,
    TrainingReadBoundary,
    TrainingRunIdentity,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.utils.observer import ObserverDeliveryStatus


@pytest.fixture
def make_service(
    request: pytest.FixtureRequest,
) -> Callable[[Study], ApplicationService]:
    """Register cleanup immediately, including for two services on one Study."""

    def create(study: Study) -> ApplicationService:
        instance = ApplicationService(study)
        request.addfinalizer(instance.close)
        return instance

    return create


@pytest.fixture
def service(make_service) -> ApplicationService:
    return make_service(Study())


def test_shutdown_owner_exists_before_lifecycle_observers_can_publish(
    make_service,
    monkeypatch,
) -> None:
    study = Study()
    training_events = study.training_state_service
    original_subscribe = training_events.subscribe
    observed_callbacks: list[object] = []

    def subscribe_and_publish(event_name, callback) -> None:
        original_subscribe(event_name, callback)
        if event_name == "training_started":
            observed_callbacks.append(callback)
            callback()

    monkeypatch.setattr(
        training_events,
        "subscribe",
        subscribe_and_publish,
    )

    service = make_service(study)

    assert observed_callbacks
    assert service.is_closed is False


def test_nested_command_cannot_publish_an_unfinished_outer_change(service, monkeypatch):
    delivered = []
    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, delivered.append)
    original = service.dataset.clean_dataset
    observed = []

    def run_nested():
        monkeypatch.setattr(service.dataset, "clean_dataset", original)
        inner = service.execute(ResetSessionCommand(confirmed=True))
        assert inner.error_type is ErrorType.PRECONDITION
        observed.append(
            (
                inner.diagnostics["application_busy"],
                service.get_view_publication().usable,
                len(delivered),
            )
        )
        return original()

    monkeypatch.setattr(service.dataset, "clean_dataset", run_nested)
    result = service.execute(NewSessionCommand(confirmed=True))

    assert result.ok
    assert observed == [(True, False, 0)]
    final = service.get_view_publication()
    assert final.usable and final.state == result.state
    assert delivered == [final]


def test_application_services_share_one_study_mutation_boundary(
    make_service, monkeypatch
):
    study = Study()
    writer = make_service(study)
    reader = make_service(study)
    committed = writer.get_view_publication()
    reset = writer.dataset.clean_dataset
    entered, release = Event(), Event()

    def pause_mutation():
        entered.set()
        assert release.wait(5)
        return reset()

    monkeypatch.setattr(writer.dataset, "clean_dataset", pause_mutation)
    reset_command = NewSessionCommand(confirmed=True)
    with ThreadPoolExecutor(max_workers=2) as worker:
        pending = worker.submit(writer.execute, reset_command)
        try:
            assert entered.wait(5)
            for command in (
                QueryStateCommand(query="data_lists"),
                EvaluateCommand(),
                VisualizeCommand(),
                SaliencyCommand(),
                reset_command,
            ):
                conflict = worker.submit(reader.execute, command).result(timeout=1)
                assert conflict.error_type is ErrorType.PRECONDITION
                assert conflict.diagnostics["application_busy"]
            for service in (writer, reader):
                view = worker.submit(service.get_view_publication).result(timeout=1)
                assert view == committed
                query = worker.submit(service.execute, QueryStateCommand()).result(
                    timeout=1
                )
                assert query.ok and query.state == committed.state
                assert not query.diagnostics["view_stale"]
        finally:
            release.set()
        assert pending.result(timeout=5).ok
    assert reader.execute(reset_command).ok
    assert reader.execute(QueryStateCommand(query="data_lists")).ok


def _query_while_locked(service: ApplicationService, query: str) -> CommandResult:
    # Hold the lock in this thread until the other thread returns. Release it
    # before executor shutdown even on timeout so a regression cannot deadlock.
    with ThreadPoolExecutor(max_workers=1) as worker, service._command_lock:
        future = worker.submit(service.execute, QueryStateCommand(query=query))
        return future.result(timeout=0.2)


def test_query_state_reads_the_committed_publication_without_mutation_lock(
    service: ApplicationService,
) -> None:
    initial = service.get_view_publication()
    result = _query_while_locked(service, "state")
    assert result.ok is True
    assert result.state == initial.state
    assert result.diagnostics["publication_generation"] == initial.generation
    assert result.diagnostics["publication_revision"] == initial.revision
    assert result.diagnostics["view_stale"] is False


def test_state_query_flags_do_not_mix_publication_generations(
    service: ApplicationService, monkeypatch
) -> None:
    monkeypatch.setattr(service.state_snapshot, "build", _forbidden_build)

    result = service.execute(
        QueryStateCommand(
            query="state",
            params={"unused": True},
        )
    )

    assert result.ok is True
    assert result.state.pipeline_stage == result.diagnostics["state"]["pipeline_stage"]


def _forbidden_build(*args, **kwargs):
    pytest.fail("read unexpectedly rebuilt committed state")


def test_published_state_query_returns_actionable_readiness_summary(
    service: ApplicationService,
) -> None:
    result = service.execute(QueryStateCommand(query="state"))

    assert result.ok is True
    assert result.message == "No data loaded. Next: Scan data source."


@pytest.mark.parametrize(
    "query", ["data_lists", "label_import_targets", "training_history"]
)
def test_detached_data_query_fails_fast_while_mutation_lock_is_busy(
    service: ApplicationService, query
) -> None:
    result = _query_while_locked(service, query)
    assert result.failed is True
    assert result.error_type == ErrorType.PRECONDITION
    assert result.diagnostics["application_busy"] is True


def test_data_summary_query_uses_committed_publication_while_command_lock_is_busy(
    service: ApplicationService,
    monkeypatch,
) -> None:
    raw = _minimal_raw(Path("sample.fif"))
    service.study.data_manager.loaded_data_list = [raw]
    service.study.data_manager.preprocessed_data_list = [raw]
    service.get_state()

    def live_read(*args, **kwargs):
        pytest.fail("published summary read mutable EEG objects")

    monkeypatch.setattr(service.dataset, "get_loaded_data_list", live_read)
    result = _query_while_locked(service, "data_summary")
    assert result.ok is True
    assert result.message == "Dataset summary ready."
    assert result.diagnostics["count"] == 1
    assert result.diagnostics["files"] == [raw.get_filename()]


def test_published_data_summary_prefers_preprocessed_then_falls_back_to_loaded_rows(
    service: ApplicationService,
) -> None:
    """A published summary selects processed data without leaking mutable Raw."""
    loaded_path = Path("data/loaded.fif")
    processed_path = Path("data/preprocessed.fif")
    loaded = _minimal_raw(loaded_path)
    preprocessed = _minimal_raw(processed_path)
    service.study.data_manager.loaded_data_list = [loaded]
    service.study.data_manager.preprocessed_data_list = [preprocessed]

    service.get_state()
    publication = service.get_view_publication()

    assert publication.data_summary_rows is not None
    assert publication.data_summary_rows[0]["filepath"] == str(processed_path)
    preprocessed.filepath = "changed-after-publication.fif"
    assert publication.data_summary_rows[0]["filepath"] == str(processed_path)

    service.study.data_manager.preprocessed_data_list = []
    service.get_state()
    loaded_publication = service.get_view_publication()
    assert loaded_publication.data_summary_rows is not None
    assert loaded_publication.data_summary_rows[0]["filepath"] == str(loaded_path)


def test_published_data_summary_is_empty_when_real_dataset_lists_are_empty(
    service: ApplicationService,
) -> None:
    service.get_state()
    publication = service.get_view_publication()

    assert publication.data_summary_rows == ()


def test_data_summary_query_rejects_stale_expected_publication_generation(
    service: ApplicationService,
) -> None:
    publication = service.get_view_publication()

    result = service.execute(
        QueryStateCommand(query="data_summary"),
        expected_publication_generation=publication.generation + 1,
    )

    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.diagnostics["stale_publication"] is True
    assert result.diagnostics["expected_publication_generation"] == (
        publication.generation + 1
    )
    assert result.diagnostics["current_publication_generation"] == (
        publication.generation
    )


def test_data_summary_query_fails_closed_for_unusable_publication(
    service: ApplicationService,
) -> None:
    service._view_coordinator.mark_stale("forced summary publication failure")

    result = service.execute(QueryStateCommand(query="data_summary"))

    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.recoverable is True
    assert result.diagnostics["view_stale"] is True
    assert result.diagnostics["view_verified"] is False


def test_view_publication_keeps_state_and_capabilities_on_one_generation(
    service: ApplicationService,
) -> None:
    before = service.get_view_publication()
    result = service.execute(ScanSourceCommand(source_path="missing.fif"))
    after = service.get_view_publication()

    assert result.failed is True
    assert after.generation > before.generation
    assert after.state == result.state
    assert after.capabilities == build_capability_policy(after.state)


@pytest.mark.parametrize("source_hint", ["bids", "auto"])
def test_bids_catalog_only_scan_preserves_application_publication(
    service: ApplicationService, tmp_path: Path, source_hint: str
) -> None:
    eeg_dir = tmp_path / "sub-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    (tmp_path / "dataset_description.json").write_text("{}", encoding="utf-8")
    (eeg_dir / "sub-01_task-P300_eeg.set").write_bytes(b"catalog only")
    delivered = []
    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, delivered.append)
    before = service.get_view_publication()
    command = ScanSourceCommand(
        source_path=str(tmp_path), source_hint=source_hint, catalog_only=True
    )
    session = service.interpretation.state.session_identity()
    for attempt in range(2):
        result = service.execute(command)
        assert result.ok is True
        if source_hint == "auto":
            assert result.diagnostics["payload_type"] == "source_classification"
            assert result.diagnostics["source_kind"] == "bids"
        assert result.diagnostics["bids_subject_catalog"]["subject_count"] == 1
        assert service.interpretation.state.session_identity_is_current(session)
        assert result.state == before.state
        assert service.get_view_publication() == before
        assert delivered == [before]
        if attempt == 0:
            assert service.acknowledge_view_publication_delivery(before.revision)


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_auto_catalog_classifies_without_publication(
    service: ApplicationService, tmp_path: Path, kind: str
) -> None:
    source = tmp_path
    if kind == "file":
        source = tmp_path / "recording.vhdr"
        source.write_text(
            "Brain Vision Data Exchange Header File Version 1.0", encoding="utf-8"
        )
    else:
        (source / "recording.edf").write_bytes(b"header only")
    before = service.get_view_publication()
    result = service.execute(
        ScanSourceCommand(
            source_path=str(source), source_hint="auto", catalog_only=True
        )
    )
    assert result.ok is True
    assert result.diagnostics == {
        "payload_type": "source_classification",
        "source_kind": kind,
    }
    assert service.get_view_publication() == before


def test_auto_catalog_only_scan_missing_path_fails_without_partial_interpretation(
    service: ApplicationService,
    tmp_path: Path,
) -> None:
    before = service.get_view_publication()

    result = service.execute(
        ScanSourceCommand(
            source_path=str(tmp_path / "missing"),
            source_hint="auto",
            catalog_only=True,
        )
    )

    assert result.failed is True
    after = service.get_view_publication()
    assert result.diagnostics["read_only_query"] is True
    assert result.diagnostics["state_preserved"] is True
    assert after == before


def test_view_publication_consumers_cannot_mutate_committed_state_or_policy(
    service: ApplicationService,
) -> None:
    lock_acquired = Event()
    release_lock = Event()

    def hold_mutation_lock() -> None:
        with service._command_lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    holder = Thread(target=hold_mutation_lock)
    holder.start()
    try:
        assert lock_acquired.wait(timeout=1.0)

        exposed = service.get_view_publication()
        exposed.state.raw.files.append("tampered.gdf")
        train = exposed.capabilities.get(CommandName.TRAIN)
        exposed.capabilities.capabilities[CommandName.TRAIN.value] = replace(
            train,
            enabled=True,
        )
        committed = service.get_view_publication()
    finally:
        release_lock.set()
        holder.join(timeout=1.0)
    assert not holder.is_alive()
    assert "tampered.gdf" not in committed.state.raw.files
    assert committed.capabilities.get(CommandName.TRAIN).enabled is False


def test_view_publication_read_never_rebuilds_backend_state(
    service: ApplicationService,
    monkeypatch,
) -> None:
    before = service.get_view_publication()
    monkeypatch.setattr(service.state_snapshot, "build", _forbidden_build)

    after = service.get_view_publication()

    assert after == before


def test_training_stopped_event_publishes_a_fresh_backend_generation(
    service: ApplicationService,
    monkeypatch,
) -> None:
    before = service.get_view_publication()
    updated_state = replace(before.state, pipeline_stage="trained")
    build = MagicMock(return_value=(updated_state, ()))
    monkeypatch.setattr(service.state_snapshot, "build", build)

    service.training.notify("training_stopped")
    after = service.get_view_publication()

    assert build.call_count == 1
    assert after.generation > before.generation
    assert after.state.pipeline_stage == "trained"


def _complete_training(service: ApplicationService) -> Trainer:
    trainer = Trainer([])
    service.study.training_manager.trainer = trainer
    trainer.run(interact=False)
    return trainer


def test_training_terminal_event_is_emitted_once_after_its_publication(
    service: ApplicationService,
) -> None:
    trainer = _complete_training(service)
    terminal_events = []
    service.training.subscribe("training_terminal_published", terminal_events.append)

    service.training.notify("training_stopped")
    service.training.notify("training_stopped")

    assert len(terminal_events) == 1
    event = terminal_events[0]
    publication = service.get_view_publication()
    assert event.publication_generation == publication.generation
    assert event.token == trainer.get_state_snapshot_token()
    assert event.outcome.state is TrainingOutcomeState.COMPLETED


def test_nonterminal_training_reconciliation_does_not_republish_application_view(
    service: ApplicationService,
) -> None:
    publications = []
    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, publications.append)
    assert service.publication_lifecycle.publish_training_terminal_state() is True
    assert publications == []


def test_deferred_view_ack_releases_retained_training_terminal_event(
    service: ApplicationService,
) -> None:
    _complete_training(service)
    deferred_revisions: list[int] = []
    terminal_events: list[TrainingLifecycleEvent] = []

    def defer_view(publication) -> ObserverDeliveryStatus:
        deferred_revisions.append(publication.revision)
        return ObserverDeliveryStatus.DEFERRED

    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, defer_view)
    service.training.subscribe(
        "training_terminal_published",
        terminal_events.append,
    )

    assert service.publication_lifecycle.publish_training_terminal_state() is False
    publication = service.get_view_publication()
    delivery = service.training_publications.training_delivery_state()

    assert deferred_revisions == [publication.revision]
    assert terminal_events == []
    assert delivery.pending_count == 1

    assert service.acknowledge_view_publication_delivery(publication.revision) is True

    delivery = service.training_publications.training_delivery_state()
    assert len(terminal_events) == 1
    assert delivery.pending_count == 0
    assert delivery.delivered_count == 1


@pytest.mark.parametrize("stale", [False, True], ids=["unacknowledged", "stale"])
def test_saliency_delivery_requires_a_current_acknowledged_view(
    service: ApplicationService, stale, make_service
):
    views = []
    changes = []

    def render(publication):
        views.append(publication)
        return ObserverDeliveryStatus.DEFERRED

    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, render)
    service.visualization.subscribe(
        "saliency_changed", lambda *args: changes.append(args)
    )
    peer = make_service(service.study)
    notify = peer.publication_lifecycle.notify_saliency_publication_changed
    if stale:
        with service._command_lock, service.study._defer_publication(mutating=True):
            service._view_coordinator.mark_stale("mutation in progress")
            assert notify() is False
        assert views == []
    else:
        _complete_training(service)
        service.get_state()
        assert notify() is False
        assert views == [service.get_view_publication()]
    assert changes == []


@pytest.mark.parametrize("mismatch", ["trainer", "publication"])
def test_invalid_terminal_identity_prevents_view_and_terminal_delivery(
    service: ApplicationService, monkeypatch, mismatch
) -> None:
    _complete_training(service)
    state = service.get_state()
    assert state.training.terminal_outcome.is_terminal
    publication = service.get_view_publication()
    assert publication.usable and publication.state == state
    if mismatch == "trainer":
        publication = replace(
            publication,
            training_boundary=replace(
                publication.training_boundary, trainer_identity="different-trainer"
            ),
        )
    else:
        publication = replace(
            publication,
            state=replace(
                state, training=replace(state.training, progress_message="older")
            ),
        )
    lifecycle = service.publication_lifecycle
    monkeypatch.setattr(service._view_coordinator, "committed", lambda: publication)
    publications = []

    def forbidden_publish(*args, **kwargs):
        pytest.fail("invalid identity reached the publication boundary")

    monkeypatch.setattr(service._view_event_publisher, "publish", forbidden_publish)
    service.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, publications.append)
    terminal_events = []
    service.training.subscribe("training_terminal_published", terminal_events.append)
    assert lifecycle.publish_training_terminal_state() is False
    assert publications == []
    assert terminal_events == []
    assert service.training_publications.training_delivery_state().pending_count == 0


def test_training_terminal_publication_ledger_accepts_each_new_generation_once(
    service: ApplicationService,
) -> None:
    def terminal(run: int, token: int, state: TrainingOutcomeState, publication: int):
        return TrainingLifecycleEvent(
            token=TrainingStateToken(generation=token, stable=True),
            outcome=TrainingTerminalOutcome(
                state=state,
                run=TrainingRunIdentity(trainer_id="terminal-ledger", run_id=run),
            ),
            publication_generation=publication,
        )

    first = terminal(1, 11, TrainingOutcomeState.COMPLETED, 21)
    second = terminal(2, 12, TrainingOutcomeState.COMPLETED, 22)
    stale = terminal(3, 10, TrainingOutcomeState.FAILED, 20)
    terminal_events: list[TrainingLifecycleEvent] = []

    service.training.subscribe("training_terminal_published", terminal_events.append)
    for event in (first, first, second, second, stale):
        assert service.training_publications.publish_training_terminal(event)

    assert terminal_events == [first, second]
    delivery_state = service.training_publications.training_delivery_state()
    assert delivery_state.active_count == 0
    assert delivery_state.delivered_count == 2
    assert delivery_state.latest_publication_generation == 22


def test_training_updated_event_publishes_live_progress_and_policy(
    service: ApplicationService, monkeypatch
) -> None:
    before = service.get_view_publication()
    trainer = Trainer([])
    service.study.training_manager.trainer = trainer
    trainer.progress_text = "Epoch 2/5"
    build = MagicMock(wraps=service.state_snapshot.build)
    monkeypatch.setattr(service.state_snapshot, "build", build)

    service.training.notify("training_updated")
    after = service.get_view_publication()
    query = service.execute(QueryStateCommand(query="state"))
    history = service.execute(QueryStateCommand(query="training_history"))

    assert history.ok and history.state == after.state
    assert history.changed_state == ChangedState()
    assert service.get_view_publication() == after
    assert build.call_count == 1
    assert after.generation > before.generation
    assert after.state.training.has_trainer
    assert after.state.training.progress_message == "Epoch 2/5"
    assert after.capabilities == build_capability_policy(after.state)
    assert query.ok is True
    assert query.state == after.state
    assert query.diagnostics["publication_generation"] == after.generation
    assert query.diagnostics["publication_revision"] == after.revision
    assert query.diagnostics["state"]["training"]["progress_message"] == "Epoch 2/5"


def test_training_updated_does_not_wait_for_the_command_lock(
    service: ApplicationService, monkeypatch
) -> None:
    before = service.get_view_publication()
    monkeypatch.setattr(service.state_snapshot, "build", _forbidden_build)
    with ThreadPoolExecutor(max_workers=1) as worker, service._command_lock:
        worker.submit(service.training.notify, "training_updated").result(
            timeout=THREAD_WATCHDOG_SECONDS
        )
        assert service._view_coordinator.committed() == before


def test_training_updated_recovers_after_a_transient_unstable_snapshot(
    service: ApplicationService,
    monkeypatch,
) -> None:
    before = service.get_view_publication()
    trainer = Trainer([])
    service.study.training_manager.trainer = trainer
    trainer.progress_text = "Epoch 3/5"
    build = service.state_snapshot.build
    attempts = []

    def capture(**kwargs):
        state, history = build(**kwargs)
        attempts.append(state)
        if len(attempts) == 1:
            return state.with_unreliable_training(
                "training state changed during snapshot"
            ), ()
        return state, history

    monkeypatch.setattr(service.state_snapshot, "build", capture)

    service.training.notify("training_updated")
    transient = service._view_coordinator.committed()
    service.training.notify("training_updated")
    recovered = service._view_coordinator.committed()

    assert transient.usable is False
    assert transient.generation == before.generation
    assert recovered.usable is True
    assert recovered.generation > before.generation
    assert recovered.state.training.progress_message == "Epoch 3/5"
    assert len(attempts) == 2


@pytest.mark.parametrize("advance", ["before_admission", "after_admission"])
def test_training_history_query_rejects_when_training_token_outgrows_publication(
    make_service, monkeypatch, advance
) -> None:
    study = Study()
    trainer = Trainer([])
    study.training_manager.trainer = trainer
    service = make_service(study)
    published = service.get_view_publication()
    monkeypatch.setattr(
        service.state_snapshot,
        "build",
        lambda **_: pytest.fail("stale history must not refresh the view"),
    )

    if advance == "before_admission":
        trainer.add_training_plan_holders([])
        result = service.execute(QueryStateCommand(query="training_history"))
        assert result.diagnostics["query"] == "training_history"
    else:
        initial_generation = trainer.get_state_generation()
        capture = service.state_snapshot.capture_training_read_boundary

        def advance_after_capture():
            boundary = capture()
            if trainer.get_state_generation() == initial_generation:
                trainer.add_training_plan_holders([])
            return boundary

        monkeypatch.setattr(
            service.state_snapshot,
            "capture_training_read_boundary",
            advance_after_capture,
        )
        result = service.execute(
            QueryStateCommand(query="training_history"),
            expected_publication_generation=published.generation,
        )

    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.recoverable is True
    assert result.diagnostics["read_only_query"] is True
    assert result.diagnostics["training_state_changed"]
    assert result.state == published.state
    assert result.changed_state == ChangedState()
    assert service.get_view_publication() == published


def test_copying_history_does_not_block_a_new_publication():
    copying, resume = Event(), Event()

    class SlowRow(dict):
        def __deepcopy__(self, memo):
            copying.set()
            assert resume.wait(timeout=3)
            return dict(self)

    before = ApplicationStateSnapshot.empty()
    after = replace(before, pipeline_stage="data_loaded")
    boundary = TrainingReadBoundary.no_trainer()
    store = ApplicationViewStore(
        before, boundary, owned_training_history=(SlowRow(epoch=1),)
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        read = pool.submit(store.read)
        try:
            assert copying.wait(timeout=1)
            write = pool.submit(store.publish, after, boundary)
            assert write.result(timeout=1) == after
            assert store.read_state() == after
        finally:
            resume.set()
        old = read.result(timeout=1)
        assert old.state == before
        assert old.training_history == ({"epoch": 1},)


def test_view_publication_health_and_policy_are_atomic_under_concurrent_reads() -> None:
    initial = ApplicationStateSnapshot.empty()
    store = ApplicationViewStore(initial, TrainingReadBoundary.no_trainer())
    before = store.read()
    updates = 80
    start = Event()

    def publish_updates() -> None:
        start.wait(timeout=1.0)
        for index in range(updates):
            state = replace(initial, pipeline_stage=f"stage-{index}")
            store.publish(state, TrainingReadBoundary.no_trainer())
            store.mark_stale(f"refresh-{index}")

    def read_and_validate() -> None:
        start.wait(timeout=1.0)
        for _ in range(240):
            publication = store.read()
            assert publication.capabilities == build_capability_policy(
                publication.state
            )
            assert publication.verified is publication.state.state_reliable
            if publication.stale:
                assert publication.refresh_error
            else:
                assert publication.refresh_error is None

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(publish_updates)]
        futures.extend(executor.submit(read_and_validate) for _ in range(4))
        start.set()
        for future in futures:
            future.result(timeout=5.0)

    final = store.read()
    assert final.generation == before.generation + updates
    assert final.revision == before.revision + 2 * updates
    assert final.stale and not final.usable
    assert final.refresh_error == f"refresh-{updates - 1}"


def test_view_store_restores_only_the_same_verified_generation() -> None:
    initial = ApplicationStateSnapshot.empty()
    store = ApplicationViewStore(initial, TrainingReadBoundary.no_trainer())
    expected = store.read()
    store.mark_stale("command is awaiting confirmation")

    store.restore_verified(expected)
    restored = store.read()

    assert restored.generation == expected.generation
    assert restored.revision == expected.revision + 2
    assert restored.state == expected.state
    assert restored.capabilities == expected.capabilities
    assert restored.training_boundary == expected.training_boundary
    assert restored.usable is True


def test_view_store_refuses_to_restore_over_a_newer_domain_generation() -> None:
    initial = ApplicationStateSnapshot.empty()
    store = ApplicationViewStore(initial, TrainingReadBoundary.no_trainer())
    old = store.read()
    updated = replace(initial, pipeline_stage="data_loaded")
    store.publish(updated, TrainingReadBoundary.no_trainer())
    current = store.read()

    with pytest.raises(RuntimeError, match="changed during control-flow recovery"):
        store.restore_verified(old)

    assert store.read() == current


def test_stale_committed_view_exposes_fail_closed_consumer_capabilities(
    service: ApplicationService,
) -> None:
    service._view_coordinator.mark_stale("background state unavailable")

    publication = service._view_coordinator.committed()

    assert publication.usable is False
    assert publication.public_unavailable_code == "application_state_unavailable"
    assert (
        publication.unavailable_reason == "Workflow state is temporarily unavailable."
    )
    assert publication.diagnostic_error == "background state unavailable"
    effective = publication.effective_capabilities
    assert effective.get(CommandName.QUERY_STATE).enabled is True
    assert effective.get(CommandName.STOP_TRAINING).enabled is True
    assert effective.get(CommandName.RESET_SESSION).enabled is True
    assert effective.get(CommandName.NEW_SESSION).enabled is True
    assert effective.get(CommandName.RESET_SESSION).requires_confirmation is True
    assert effective.get(CommandName.NEW_SESSION).requires_confirmation is True
    assert effective.get(CommandName.SCAN_SOURCE).enabled is False
    assert any(
        "Workflow state is temporarily unavailable." in reason
        for reason in publication.effective_capabilities.get(
            CommandName.SCAN_SOURCE
        ).reasons
    )


def test_query_state_fails_closed_when_publication_recovery_still_fails(
    service: ApplicationService,
    monkeypatch,
) -> None:
    before = service.get_view_publication()
    service._view_coordinator.mark_stale("background state unavailable")
    monkeypatch.setattr(
        service.state_snapshot,
        "build",
        MagicMock(side_effect=RuntimeError("background state unavailable")),
    )

    result = service.execute(QueryStateCommand(query="state"))

    assert result.failed is True
    assert result.error_type is ErrorType.PRECONDITION
    assert result.state.state_reliable is False
    assert result.state.active_training.is_running is True
    assert result.state.training.terminal_outcome.state is TrainingOutcomeState.UNKNOWN
    assert result.diagnostics["publication_generation"] == before.generation
    assert result.diagnostics["view_stale"] is True
    assert result.diagnostics["view_refresh_error"] == "background state unavailable"
    assert (
        result.diagnostics["capabilities"][CommandName.SCAN_SOURCE.value]["enabled"]
        is False
    )


def test_repeated_view_refresh_failure_does_not_churn_generation_or_errors(
    service: ApplicationService,
    monkeypatch,
) -> None:
    before = service.get_view_publication()
    service._view_coordinator.mark_stale("background state unavailable")
    build_state = MagicMock(side_effect=RuntimeError("background state unavailable"))
    monkeypatch.setattr(service.state_snapshot, "build", build_state)

    publications = [service.get_view_publication() for _ in range(5)]

    assert all(item.generation == before.generation for item in publications)
    assert all(item.usable is False for item in publications)
    assert all(item.state.state_reliable is False for item in publications)
    assert all(item.state.active_training.is_running is True for item in publications)
    assert all(
        item.state.read_errors == ["Workflow state is temporarily unavailable."]
        for item in publications
    )
    assert all(item.stale is True for item in publications)
    assert all(
        item.refresh_error == "background state unavailable" for item in publications
    )
    build_calls_before_query = build_state.call_count

    query_result = service.execute(QueryStateCommand(query="state"))

    assert query_result.failed is True
    assert query_result.error_type is ErrorType.PRECONDITION
    assert query_result.diagnostics["publication_generation"] == before.generation
    assert query_result.diagnostics["view_refresh_error"] == (
        "background state unavailable"
    )
    assert query_result.state.read_errors == [
        "Workflow state is temporarily unavailable."
    ]
    assert build_calls_before_query == 5
    assert build_state.call_count == build_calls_before_query


def test_object_query_uses_committed_generation_without_refresh_side_effects(
    service: ApplicationService,
    monkeypatch,
) -> None:
    service.study.data_manager.loaded_data_list = [
        _minimal_raw(Path("/tmp/sample.fif"), channel_names=("C3", "C4"))
    ]
    service.get_state()
    before = service.get_view_publication()

    service.study.data_manager.loaded_data_list = []

    monkeypatch.setattr(
        service.state_snapshot,
        "build",
        lambda **_: pytest.fail("read-only query rebuilt state"),
    )
    monkeypatch.setattr(
        service.publication_lifecycle,
        "reconcile_pending_saliency_terminal",
        lambda: pytest.fail("read-only query must not reconcile callbacks"),
    )

    result = service.execute(QueryStateCommand(query="data_summary"))

    assert result.ok is True
    assert service.get_view_publication() == before
    assert result.diagnostics["count"] == result.state.raw.count == 1


@pytest.mark.parametrize(
    "token_error_type",
    [RuntimeError, KeyError],
    ids=["runtime-error", "key-error"],
)
def test_explicit_throwing_trainer_token_fails_closed_without_breaking_service(
    make_service,
    token_error_type,
) -> None:
    class _ThrowingTokenTrainer:
        def get_state_snapshot_token(self):
            raise token_error_type("token backend broken")

    study = Study()
    study.training_manager.trainer = cast(Any, _ThrowingTokenTrainer())

    service = make_service(study)
    publication = service.get_view_publication()

    assert publication.state.state_reliable is False
    assert publication.state.pipeline_stage == "unavailable"
    assert publication.state.read_errors == [
        "Workflow state is temporarily unavailable."
    ]
    assert publication.verified is False
    assert publication.stale is True
    assert publication.refresh_error is not None
    assert "training state changed during snapshot" in publication.refresh_error
    assert publication.diagnostic_error == publication.refresh_error


def test_transient_real_training_mutation_keeps_last_verified_view_until_publish(
    service: ApplicationService, tmp_path: Path, monkeypatch
) -> None:
    holder = tiny_cpu_plan(tmp_path, "publication")
    record = holder.train_record_list[0]
    trainer = Trainer([holder])
    service.study.training_manager.trainer = trainer
    service.get_state()
    before = service.get_view_publication()

    mutation_entered = Event()
    release_mutation = Event()

    class _BlockingMetrics(dict):
        def items(self):
            mutation_entered.set()
            assert release_mutation.wait(timeout=2.0)
            return super().items()

    worker = Thread(
        target=lambda: record.update_train(_BlockingMetrics({RecordKey.LOSS: 1.0}))
    )
    worker.start()
    try:
        assert mutation_entered.wait(timeout=2.0)

        assert not trainer.get_state_snapshot_token().stable
        with monkeypatch.context() as patch:
            patch.setattr(service.state_snapshot, "build", _forbidden_build)
            service.training.notify("training_updated")
        during = service.get_view_publication()
    finally:
        release_mutation.set()
        worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert record.train[RecordKey.LOSS] == [1.0]
    after = service.get_view_publication()

    assert during.generation == before.generation
    assert during.usable is True
    assert during.state == before.state
    assert after == during

    service.training.notify("training_stopped")
    terminal = service.get_view_publication()

    assert terminal.usable is True
    assert terminal.generation >= before.generation


@pytest.mark.parametrize(
    "params",
    [
        {"target_indices": "0"},
        {"target_indices": [0], "target_count": False},
        {"target_indices": [0], "target_count": -1},
    ],
)
def test_invalid_label_target_query_preserves_committed_state(
    service: ApplicationService, params
) -> None:
    before = service.get_view_publication()
    result = service.execute(
        QueryStateCommand(query="label_import_targets", params=params)
    )
    assert result.error_type is ErrorType.PRECONDITION
    assert service.get_view_publication() == before


def test_training_history_query_returns_detached_json_rows(
    service: ApplicationService, tmp_path: Path, monkeypatch
):
    plan = tiny_cpu_plan(tmp_path, "history")
    plan.option.epoch = 3
    record = plan.train_record_list[0]
    record.epoch = 2
    record.train.update(
        {
            TrainRecordKey.LOSS: [0.5, 0.4],
            TrainRecordKey.ACC: [80.0, 82.0],
            TrainRecordKey.AUC: [0.7, 0.75],
            TrainRecordKey.LR: [0.001, 0.0005],
            TrainRecordKey.TIME: [1.2, 1.1],
        }
    )
    record.val.update(
        {
            RecordKey.LOSS: [0.6, 0.45],
            RecordKey.ACC: [75.0, 79.0],
            RecordKey.AUC: [0.65, 0.72],
        }
    )
    record.start_timestamp = 10.0
    record.end_timestamp = 70.0
    started = Event()
    release = Event()

    def wait_for_query():
        started.set()
        assert release.wait(THREAD_WATCHDOG_SECONDS)

    monkeypatch.setattr(plan, "train", wait_for_query)
    trainer = Trainer([plan])
    service.study.training_manager.trainer = trainer
    trainer.run(interact=True)
    try:
        assert started.wait(THREAD_WATCHDOG_SECONDS)
        service.training.notify("training_updated")
        published = service.get_view_publication()
        assert published.state.training.is_running
        assert published.capabilities == build_capability_policy(published.state)
        result = service.execute(QueryStateCommand(query="training_history"))
        assert result.state == published.state
    finally:
        release.set()
        assert trainer.job_thread is not None
        trainer.job_thread.join(THREAD_WATCHDOG_SECONDS)
        assert not trainer.job_thread.is_alive()

    assert result.ok is True
    json.dumps(result.diagnostics, allow_nan=False)
    returned_row = result.diagnostics["rows"][0]
    expected_row = {
        "identity": {"plan_index": 0, "run_index": 0},
        "group_name": "Group 1",
        "run_name": "1",
        "model_name": "TinyClassifier",
        "status": "Running",
        "status_detail": None,
        "epoch": 2,
        "max_epochs": 3,
        "is_active": True,
        "is_current_run": True,
        "start_timestamp": 10.0,
        "end_timestamp": 70.0,
        "metrics": {
            "train": {
                "loss": [0.5, 0.4],
                "accuracy": [80.0, 82.0],
                "auc": [0.7, 0.75],
                "lr": [0.001, 0.0005],
                "time": [1.2, 1.1],
            },
            "validation": {
                "loss": [0.6, 0.45],
                "accuracy": [75.0, 79.0],
                "auc": [0.65, 0.72],
            },
            "test": {"accuracy": []},
        },
        "runtime_device": "cpu",
        "class_weighting": deepcopy(record.class_weighting),
    }
    assert returned_row == expected_row

    record.train[TrainRecordKey.ACC].append(99.0)
    record.val[RecordKey.LOSS][0] = 9.9
    record.epoch = 3
    record.class_weighting.clear()

    assert result.diagnostics["rows"][0] == expected_row


@pytest.mark.parametrize("desktop_first", [True, False])
def test_training_terminal_waits_for_peer_renderer_once(
    service, make_service, desktop_first
):
    peer = make_service(service.study)
    desktop, headless = (service, peer) if desktop_first else (peer, service)
    owner = object()
    desktop.require_visible_view_publication_acknowledgement(owner)
    events = []
    service.training.subscribe("training_terminal_published", events.append)
    _complete_training(headless)

    headless.training.notify("training_stopped")
    revision = desktop.get_view_publication().revision
    assert events == []
    make_service(service.study)  # A new reader joins during the pending delivery.
    assert headless.acknowledge_view_publication_delivery(revision)
    assert events == []
    assert desktop.acknowledge_view_publication_delivery(revision, owner=owner)
    assert [event.publication_revision for event in events] == [revision]

    service.close()
    peer.training.notify("training_stopped")
    assert len(events) == 1
    _complete_training(peer)
    peer.training.notify("training_stopped")
    if peer is desktop:
        assert desktop.acknowledge_view_publication_delivery(
            desktop.get_view_publication().revision, owner=owner
        )
    assert len(events) == 2
