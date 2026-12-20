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


def test_view_event_publisher_suppresses_delivered_revision_duplicates(
    publications,
) -> None:
    initial, changed = publications
    delivered = []
    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=lambda publication: delivered.append(publication) is None,
    )

    assert publisher.publish(changed) is True
    assert publisher.publish(changed) is True

    assert delivered == [changed]


def test_view_event_publisher_requires_explicit_no_render_policy(publications) -> None:
    initial, changed = publications
    observable = Observable()
    desktop_publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=lambda publication: observable.notify_delivery(
            "view_publication_changed",
            publication,
        ),
    )
    headless_publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=lambda publication: observable.notify_delivery(
            "view_publication_changed",
            publication,
        ),
        unobserved_delivery_policy=(
            UnobservedDeliveryPolicy.ACKNOWLEDGE_WITHOUT_RENDER
        ),
    )

    assert desktop_publisher.publish(changed) is False
    assert desktop_publisher.has_delivered_revision(changed.revision) is False
    assert headless_publisher.publish(changed) is True
    assert headless_publisher.has_delivered_revision(changed.revision) is True


def test_failed_callback_leaves_the_same_revision_retryable() -> None:
    publication = ApplicationViewStore(
        ApplicationStateSnapshot.empty(), TrainingReadBoundary.no_trainer()
    ).read()
    attempts = []

    def deliver(target):
        attempts.append(target.revision)
        if len(attempts) == 1:
            raise RuntimeError("render failed")
        return True

    publisher = ApplicationViewEventPublisher(initial_revision=1, deliver=deliver)
    with pytest.raises(RuntimeError, match="render failed"):
        publisher.publish(publication)
    assert not publisher.has_delivered_revision(publication.revision)
    assert publisher.publish(publication)
    assert attempts == [publication.revision, publication.revision]


def test_view_event_publisher_retries_unacknowledged_revision(publications) -> None:
    initial, changed = publications
    attempts = []

    def deliver(publication):
        attempts.append(publication.revision)
        return len(attempts) > 1

    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=deliver,
    )

    assert publisher.publish(changed) is False
    assert publisher.publish(changed) is True
    assert publisher.publish(changed) is True

    assert attempts == [changed.revision, changed.revision]


def test_view_event_publisher_accepts_late_ui_acknowledgement(publications) -> None:
    initial, changed = publications
    attempts = []
    publisher = ApplicationViewEventPublisher(
        initial_revision=initial.revision,
        deliver=lambda publication: (
            attempts.append(publication.revision) or ObserverDeliveryStatus.DEFERRED
        ),
    )

    assert publisher.publish(changed) is False
    assert publisher.publish(changed) is False
    assert attempts == [changed.revision]
    assert publisher.acknowledge(changed.revision) is True
    assert publisher.publish(changed) is True

    assert attempts == [changed.revision]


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


def _publish_during_delivery(initial, first, second, *, owner=None):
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
    return publisher, delivered


def test_reentrant_deferred_publication_drains_in_revision_order() -> None:
    initial, first, second = _successive_publications()
    publisher, delivered_revisions = _publish_during_delivery(initial, first, second)
    assert publisher.has_delivered_revision(first.revision) is False
    assert publisher.acknowledge(first.revision) is True
    assert publisher.has_delivered_revision(first.revision) is True
    assert publisher.has_delivered_revision(second.revision) is False
    assert publisher.acknowledge(second.revision) is True
    assert publisher.publish(second) is True
    assert delivered_revisions == [first.revision, second.revision]


def test_owned_reentrant_publication_drains_after_synchronous_acknowledgement() -> None:
    initial, first, second = _successive_publications()
    publisher, delivered_revisions = _publish_during_delivery(
        initial, first, second, owner=object()
    )
    assert publisher.has_delivered_revision(second.revision) is True
    assert publisher.publish(second) is True
    assert delivered_revisions == [first.revision, second.revision]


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
