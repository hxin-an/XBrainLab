"""Focused contracts for application publication identity and delivery."""

from dataclasses import replace
from threading import Thread

import pytest

from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_event_publisher import (
    ApplicationViewEventPublisher,
    UnobservedDeliveryPolicy,
)
from XBrainLab.backend.application.view_publication import (
    ApplicationViewStore,
)
from XBrainLab.backend.training.state import TrainingReadBoundary
from XBrainLab.backend.utils.observer import Observable, ObserverDeliveryStatus


def test_view_store_revisions_include_stale_and_recovery_transitions() -> None:
    state = ApplicationStateSnapshot.empty()
    store = ApplicationViewStore(state, TrainingReadBoundary.no_trainer())
    initial = store.read()

    store.mark_stale("background read failed")
    stale = store.read()
    store.mark_stale("background read failed")
    duplicate_stale = store.read()
    store.restore_verified(initial)
    recovered = store.read()

    assert stale.generation == initial.generation
    assert stale.revision == initial.revision + 1
    assert duplicate_stale == stale
    assert recovered.generation == initial.generation
    assert recovered.revision == stale.revision + 1
    assert recovered.usable is True


@pytest.fixture
def publications():
    return _successive_publications()[:2]


def test_view_event_publisher_requires_explicit_no_render_policy(publications):
    initial, changed = publications
    observable = Observable()

    def render(publication):
        return observable.notify_delivery("view_publication_changed", publication)

    desktop = ApplicationViewEventPublisher(
        initial_revision=initial.revision, deliver=render
    )
    headless = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=render,
        unobserved_delivery_policy=UnobservedDeliveryPolicy.ACKNOWLEDGE_WITHOUT_RENDER,
    )
    for publisher, accepted in ((desktop, False), (headless, True)):
        assert publisher.publish(changed) is accepted
        assert publisher.has_delivered_revision(changed.revision) is accepted


@pytest.mark.parametrize("response", ["success", "failure", "exception", "deferred"])
def test_revision_is_delivered_once_after_retry_or_late_ack(publications, response):
    initial, changed = publications
    # A new publisher may need to retry its initial revision as well.
    target = initial if response == "exception" else changed
    deliveries = []

    def render(publication):
        deliveries.append(publication)
        if len(deliveries) > 1 or response == "success":
            return True
        if response == "exception":
            raise RuntimeError("render failed")
        if response == "deferred":
            return ObserverDeliveryStatus.DEFERRED
        return False

    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision, deliver=render
    )
    if response == "exception":
        with pytest.raises(RuntimeError, match="render failed"):
            publisher.publish(target)
    else:
        assert publisher.publish(target) is (response == "success")
    assert publisher.has_delivered_revision(target.revision) is (response == "success")

    if response == "deferred":
        assert publisher.publish(target) is False
        assert deliveries == [target]
        assert publisher.acknowledge(target.revision) is True

    assert publisher.publish(target) is True
    assert publisher.publish(target) is True
    assert deliveries == [target] * (2 if response in {"exception", "failure"} else 1)


def test_visible_owner_mode_rejects_non_owner_success_while_owner_is_deferred(
    publications,
) -> None:
    initial, changed = publications
    observable = Observable()
    non_owner_attempts: list[int] = []
    owner_attempts: list[int] = []
    observable.subscribe(
        "view_publication_changed",
        lambda publication: non_owner_attempts.append(publication.revision) or True,
    )
    observable.subscribe(
        "view_publication_changed",
        lambda publication: (
            owner_attempts.append(publication.revision)
            or ObserverDeliveryStatus.DEFERRED
        ),
    )
    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=lambda publication: observable.notify_delivery(
            "view_publication_changed",
            publication,
        ),
    )
    visible_owner = object()
    publisher.require_acknowledging_subscriber(visible_owner)

    assert publisher.publish(changed) is False
    assert publisher.has_delivered_revision(changed.revision) is False
    assert publisher.acknowledge(changed.revision, owner=object()) is False
    assert publisher.has_delivered_revision(changed.revision) is False
    assert publisher.acknowledge(changed.revision, owner=visible_owner) is True
    assert publisher.has_delivered_revision(changed.revision) is True

    assert non_owner_attempts == [changed.revision]
    assert owner_attempts == [changed.revision]


def test_visible_owner_mode_never_promotes_aggregate_observer_success(
    publications,
) -> None:
    initial, changed = publications
    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=lambda _publication: ObserverDeliveryStatus.DELIVERED,
    )
    visible_owner = object()
    publisher.require_acknowledging_subscriber(visible_owner)

    assert publisher.publish(changed) is False
    assert publisher.has_delivered_revision(changed.revision) is False

    assert publisher.acknowledge(changed.revision, owner=visible_owner) is True


def test_view_event_publisher_allows_synchronous_observer_reentry(publications) -> None:
    initial, changed = publications
    delivered = []
    nested_results = []
    publisher: ApplicationViewEventPublisher

    def deliver(publication):
        delivered.append(publication)
        nested_results.append(publisher.publish(publication))
        return True

    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=deliver,
    )
    results = []
    worker = Thread(
        target=lambda: results.append(publisher.publish(changed)),
        daemon=True,
    )

    worker.start()
    worker.join(timeout=1)

    assert worker.is_alive() is False
    assert results == [True]
    assert nested_results == [True]
    assert delivered == [changed]


def _successive_publications():
    state = ApplicationStateSnapshot.empty()
    store = ApplicationViewStore(state, TrainingReadBoundary.no_trainer())
    initial = store.read()
    store.publish(
        replace(state, pipeline_stage="data_loaded"),
        TrainingReadBoundary.no_trainer(),
    )
    first = store.read()
    store.publish(
        replace(state, pipeline_stage="preprocessed"),
        TrainingReadBoundary.no_trainer(),
    )
    second = store.read()
    return initial, first, second


@pytest.mark.parametrize(
    "owner", [None, object()], ids=["deferred", "synchronous-owner"]
)
def test_reentrant_delivery_drains_in_revision_order_without_duplicates(owner):
    initial, first, second = _successive_publications()
    delivered = []
    acknowledged = []
    nested_results = []
    delivering = False

    def deliver(publication):
        nonlocal delivering
        assert not delivering, "subscriber was recursively entered"
        delivering = True
        try:
            delivered.append(publication.revision)
            if publication.revision == first.revision:
                nested_results.append(publisher.publish(second))
            if owner is None:
                return ObserverDeliveryStatus.DEFERRED
            acknowledged.append(publication.revision)
            assert publisher.acknowledge(publication.revision, owner=owner) is True
            return ObserverDeliveryStatus.DELIVERED
        finally:
            delivering = False

    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision, deliver=deliver
    )
    if owner is not None:
        publisher.require_acknowledging_subscriber(owner)
    assert publisher.publish(first) is (owner is not None)
    assert nested_results == [True]
    assert delivered == [first.revision, second.revision]
    assert acknowledged == ([] if owner is None else delivered)
    if owner is None:
        for publication in (first, second):
            assert publisher.has_delivered_revision(publication.revision) is False
            assert publisher.acknowledge(publication.revision) is True
            assert publisher.has_delivered_revision(publication.revision) is True
    assert publisher.has_delivered_revision(second.revision) is True
    assert publisher.publish(second) is True
    assert delivered == [first.revision, second.revision]


@pytest.mark.parametrize(
    "response",
    [
        True,
        ObserverDeliveryStatus.DEFERRED,
        False,
        RuntimeError("failed"),
        ObserverDeliveryStatus.DELIVERED,
    ],
)
def test_concurrent_publication_returns_before_observer_finishes(response) -> None:
    initial, first, second = _successive_publications()
    deliveries = []
    results = []

    def deliver(publication):
        deliveries.append(publication.revision)
        if publication == first:
            worker = Thread(target=lambda: results.append(publisher.publish(second)))
            worker.start()
            worker.join(timeout=1)
            assert not worker.is_alive()
            assert results == [False]
            assert deliveries == [first.revision]
            assert not publisher.has_delivered_revision(second.revision)
            if isinstance(response, RuntimeError):
                raise response
            return response
        assert not publisher.has_delivered_revision(second.revision)
        return True

    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision, deliver=deliver
    )
    if response is ObserverDeliveryStatus.DELIVERED:
        owner = object()
        publisher.require_acknowledging_subscriber(owner)
        assert not publisher.publish(first)
        assert publisher.acknowledge(first.revision, owner=owner)
        assert not publisher.acknowledge(second.revision, owner=object())
        assert not publisher.has_delivered_revision(second.revision)
        assert not publisher.publish(second)
        assert publisher.acknowledge(second.revision, owner=owner)
    elif isinstance(response, RuntimeError):
        with pytest.raises(RuntimeError, match="failed"):
            publisher.publish(first)
    else:
        assert publisher.publish(first) is (response is not False)
    assert deliveries == [first.revision, second.revision]
    assert publisher.has_delivered_revision(second.revision)
