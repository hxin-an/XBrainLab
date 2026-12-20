"""ApplicationService observer ownership and disposal regressions."""

from __future__ import annotations

import gc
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
