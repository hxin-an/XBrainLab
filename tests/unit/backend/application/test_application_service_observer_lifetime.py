"""ApplicationService observer ownership and disposal regressions."""

from __future__ import annotations

import gc
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import MagicMock
from weakref import ref

import pytest

from XBrainLab.backend.application import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationService,
    get_application_service,
)
from XBrainLab.backend.application.commands import QueryStateCommand
from XBrainLab.backend.application.runtime import application_service_initialized
from XBrainLab.backend.study import Study

_SALIENCY_TERMINAL_EVENT = "post_training_saliency_terminal"


def _observer_count(observable, event: str) -> int:
    return len(observable._observers.get(event, ()))


def test_cached_service_owns_exactly_one_set_of_observers() -> None:
    study = Study()
    first = get_application_service(study)
    second = get_application_service(study)
    training_events = study.training_state_service
    saliency_events = study.training_manager._saliency_lifecycle_events

    assert second is first
    assert _observer_count(training_events, "training_started") == 1
    assert _observer_count(training_events, "training_updated") == 1
    assert _observer_count(training_events, "training_stopped") == 1
    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 1

    first.publication_lifecycle.publish_training_live_state = MagicMock()
    first.close()
    first.close()
    training_events.notify("training_started")

    first.publication_lifecycle.publish_training_live_state.assert_not_called()
    assert _observer_count(training_events, "training_started") == 0
    assert _observer_count(training_events, "training_updated") == 0
    assert _observer_count(training_events, "training_stopped") == 0
    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 0


def test_runtime_service_cache_releases_only_after_explicit_close() -> None:
    study = Study()
    training_events = study.training_state_service
    saliency_events = study.training_manager._saliency_lifecycle_events
    service = get_application_service(study)
    service_ref = ref(service)

    del service
    gc.collect()

    cached = service_ref()
    assert cached is study._application_service
    assert cached is not None
    cached.close()
    del cached
    gc.collect()

    assert service_ref() is None
    assert _observer_count(training_events, "training_started") == 0
    assert _observer_count(training_events, "training_updated") == 0
    assert _observer_count(training_events, "training_stopped") == 0
    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 0


def test_dropping_study_detaches_service_from_a_surviving_saliency_source() -> None:
    study = Study()
    saliency_events = study.training_manager._saliency_lifecycle_events
    service = get_application_service(study)
    study_ref, service_ref = ref(study), ref(service)
    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 1

    del study, service
    gc.collect()

    assert study_ref() is None
    assert service_ref() is None
    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 0


def test_failed_saliency_subscription_rolls_back_all_registered_callbacks(monkeypatch):
    study = Study()
    saliency_events = study.training_manager._saliency_lifecycle_events
    subscribe = saliency_events.subscribe

    def fail_after_registration(event_name, callback):
        subscribe(event_name, callback)
        raise RuntimeError("registration interrupted")

    with monkeypatch.context() as failure:
        failure.setattr(saliency_events, "subscribe", fail_after_registration)
        with pytest.raises(RuntimeError, match="registration interrupted"):
            get_application_service(study)

    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 0
    for event in ("training_started", "training_updated", "training_stopped"):
        assert _observer_count(study.training_state_service, event) == 0
    assert not application_service_initialized(study)
    assert study._application_service is None
    replacement = get_application_service(study)
    assert get_application_service(study) is replacement
    assert _observer_count(saliency_events, _SALIENCY_TERMINAL_EVENT) == 1
    replacement.close()


def test_closed_handle_does_not_pin_the_last_active_subscription():
    study = Study()
    closed = ApplicationService(study)
    active = ApplicationService(study)
    closed.close()
    events = study.training_state_service
    assert _observer_count(events, "training_stopped") == 1
    del active
    gc.collect()
    assert closed.is_closed
    assert _observer_count(events, "training_stopped") == 0
    reopened = ApplicationService(study)
    try:
        assert not reopened.execute(QueryStateCommand(query="state")).failed
        assert _observer_count(events, "training_stopped") == 1
    finally:
        reopened.close()


def test_close_during_peer_attachment_keeps_one_terminal_delivery_owner(monkeypatch):
    study = Study()
    first = ApplicationService(study)
    deliveries = first.training_publications
    attaching, closed = Event(), Event()
    configure = ApplicationService._configure_handle
    begin_close = first.shutdown_lifecycle.begin_close

    def pause_attachment(service, session):
        # The peer has joined this session but has yet to bind its observers.
        attaching.set()
        assert closed.wait(2)
        configure(service, session)

    def signal_close():
        result = begin_close()
        closed.set()
        return result

    monkeypatch.setattr(ApplicationService, "_configure_handle", pause_attachment)
    monkeypatch.setattr(first.shutdown_lifecycle, "begin_close", signal_close)
    with ThreadPoolExecutor(max_workers=1) as worker:
        opening = worker.submit(ApplicationService, study)
        assert attaching.wait(2)
        first.close()
        peer = opening.result(timeout=2)
    try:
        assert first.is_closed
        assert not deliveries.training_delivery_state().closed
        assert peer.training_publications is deliveries
        assert _observer_count(study.training_state_service, "training_stopped") == 1
    finally:
        peer.close()
    assert deliveries.training_delivery_state().closed
    assert _observer_count(study.training_state_service, "training_stopped") == 0


def test_closed_service_rejects_commands_and_public_reads() -> None:
    study = Study()
    service = get_application_service(study)
    service.close()

    result = service.execute(QueryStateCommand(query="state"))

    assert result.failed is True
    assert result.diagnostics["application_service_closed"] is True
    assert "closed" in result.message.lower()
    with pytest.raises(RuntimeError, match="closed"):
        service.get_state()
    with pytest.raises(RuntimeError, match="closed"):
        service.get_view_publication()
    with pytest.raises(RuntimeError, match="closed"):
        service.get_capabilities()


@pytest.mark.parametrize("close_first", [True, False])
def test_shared_observers_follow_surviving_service(monkeypatch, close_first):
    study = Study()
    first = ApplicationService(study)
    second = ApplicationService(study)
    training = study.training_state_service
    saliency = study.training_manager._saliency_lifecycle_events
    assert _observer_count(saliency, _SALIENCY_TERMINAL_EVENT) == 1
    views = []
    second.subscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, views.append)
    builds = []
    snapshots = type(first.state_snapshot)
    original = snapshots.build

    def build(snapshot, **kwargs):
        builds.append(1)
        return original(snapshot, **kwargs)

    monkeypatch.setattr(snapshots, "build", build)
    training.notify("training_updated")
    assert len(builds) == 1
    assert len(views) == 1
    if close_first:
        first.close()
    first_ref = ref(first)
    del first
    gc.collect()
    assert first_ref() is None
    assert _observer_count(training, "training_stopped") == 1
    assert _observer_count(saliency, _SALIENCY_TERMINAL_EVENT) == 1
    training.notify("training_stopped")
    assert len(builds) == 2
    second_ref = ref(second)
    del second
    gc.collect()
    assert second_ref() is None
    assert _observer_count(training, "training_stopped") == 0
    assert _observer_count(saliency, _SALIENCY_TERMINAL_EVENT) == 0
