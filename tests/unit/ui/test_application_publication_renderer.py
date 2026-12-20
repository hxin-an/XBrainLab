"""Desktop publication ownership across cancellable shutdown attempts."""

from __future__ import annotations

from dataclasses import replace
from threading import Thread
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QCoreApplication, QObject

from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.study import Study
from XBrainLab.backend.utils.observer import ObserverDeliveryStatus
from XBrainLab.ui.application_publication_renderer import (
    DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS,
    PANEL_PUBLICATION_RENDER_RECOVERY_INTERVAL_MS,
    ApplicationPublicationRenderLedger,
    DesktopApplicationPublicationRenderer,
)
from XBrainLab.ui.components.info_panel_service import InfoPanelService


@pytest.fixture
def service(qtbot):
    service = ApplicationService(Study())
    try:
        yield service
    finally:
        service.close()


@pytest.fixture
def desktop(service):
    owner = QObject()

    def make_renderer(render):
        return DesktopApplicationPublicationRenderer(
            service=service, render_publication=render, parent=owner
        )

    yield make_renderer
    for renderer in owner.findChildren(DesktopApplicationPublicationRenderer):
        renderer.cleanup()


@pytest.fixture
def aggregate_render():
    info = InfoPanelService()
    rendered = []

    def render(publication):
        rendered.append(publication)
        return info.render_publication(publication)

    return render, rendered


def test_initial_revision_requires_visible_renderer_acknowledgement(
    qtbot, service, desktop, aggregate_render
) -> None:
    initial = service.get_view_publication()
    render, rendered = aggregate_render

    assert (
        service._view_event_publisher.has_delivered_revision(initial.revision) is False
    )

    renderer = desktop(render)

    assert renderer.render_initial_publication(initial) is True
    assert (
        service._view_event_publisher.has_delivered_revision(initial.revision) is True
    )
    assert rendered == [initial]


@pytest.mark.parametrize("success", [True, None])
def test_panel_ledger_retries_deferred_render_without_logging_failure(
    qtbot,
    caplog,
    service,
    success,
) -> None:
    initial = service.get_view_publication()
    publication = replace(initial, revision=initial.revision + 1)
    attempted = []
    committed = []

    def render(candidate):
        attempted.append(candidate)
        return False if len(attempted) == 1 else success

    owner = QObject()
    ledger = ApplicationPublicationRenderLedger(
        panel_name="Dataset",
        render_publication=render,
        commit_publication=committed.append,
        parent=owner,
    )

    ledger.queue(publication)
    ledger.timer.stop()
    ledger._attempt_render()

    assert committed == []
    assert ledger.pending_publication == publication
    assert ledger.timer.isActive() is True
    assert "application publication render failed" not in caplog.text

    ledger.timer.stop()
    ledger._attempt_render()

    assert ledger.pending_publication is None
    assert ledger.last_rendered_revision == publication.revision
    assert attempted == [publication, publication]
    assert committed == [publication]
    ledger.cleanup()


def test_false_acknowledgements_retain_revision_through_recovery_until_success(
    qtbot,
    service,
    desktop,
    aggregate_render,
    monkeypatch,
) -> None:
    publication = service.get_view_publication()
    render, rendered = aggregate_render
    acknowledge = service.acknowledge_view_publication_delivery
    acknowledgement_attempts = 0

    def fail_until_recovery(revision: int, *, owner: object | None = None) -> bool:
        nonlocal acknowledgement_attempts
        acknowledgement_attempts += 1
        if acknowledgement_attempts <= DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS:
            return False
        return acknowledge(revision, owner=owner)

    monkeypatch.setattr(
        service, "acknowledge_view_publication_delivery", fail_until_recovery
    )
    renderer = desktop(render)

    assert renderer.render_initial_publication(publication) is False
    for _ in range(DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS - 1):
        assert renderer.pending_publication == publication
        assert renderer.retry_timer.isActive() is True
        assert renderer._attempt_pending_render() is False

    assert renderer.pending_publication == publication
    assert renderer.retry_timer.isActive() is True
    assert (
        renderer.retry_timer.interval() == PANEL_PUBLICATION_RENDER_RECOVERY_INTERVAL_MS
    )
    assert (
        service._view_event_publisher.has_delivered_revision(publication.revision)
        is False
    )

    assert renderer._attempt_pending_render() is True
    assert renderer.pending_publication is None
    assert renderer.retry_timer.isActive() is False
    assert service._view_event_publisher.has_delivered_revision(publication.revision)
    assert rendered == [publication] * (DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS + 1)


@pytest.mark.parametrize(
    ("failure", "success"),
    [
        (RuntimeError("transient"), True),
        (ObserverDeliveryStatus.FAILED, ObserverDeliveryStatus.DELIVERED),
    ],
    ids=["exception", "failed-status"],
)
def test_render_failure_is_observable_and_recovers(service, desktop, failure, success):
    initial = service.get_view_publication()
    publication = replace(initial, revision=initial.revision + 1)
    attempts = []

    def render(candidate):
        attempts.append(candidate)
        if len(attempts) == 1:
            if isinstance(failure, RuntimeError):
                raise failure
            return failure
        return success

    renderer = desktop(render)
    delivered = service._view_event_publisher.has_delivered_revision
    with patch("XBrainLab.ui.application_publication_renderer.logger.error") as error:
        assert (
            renderer._render_and_acknowledge(publication)
            is ObserverDeliveryStatus.DEFERRED
        )
        if failure is ObserverDeliveryStatus.FAILED:
            error.assert_called_once()
            assert error.call_args.args[1] == publication.revision
        assert renderer.pending_publication == publication
        assert renderer.retry_timer.isActive()
        assert delivered(publication.revision) is False
        assert renderer._attempt_pending_render() is True

    assert renderer.pending_publication is None
    assert not renderer.retry_timer.isActive()
    assert delivered(publication.revision)
    assert attempts == [publication, publication]


def test_aggregate_render_runtime_error_does_not_acknowledge_revision(
    qtbot, service, desktop
) -> None:
    class BrokenAggregatePanel(QObject):
        def render_summary(self, _summary) -> None:
            raise RuntimeError("aggregate renderer failed")

    info_service = InfoPanelService()
    panel = BrokenAggregatePanel()
    info_service._listeners.add(panel)
    initial = service.get_view_publication()
    publication = replace(initial, revision=initial.revision + 1)
    renderer = desktop(info_service.render_publication)

    result = renderer._render_and_acknowledge(publication)

    assert result is ObserverDeliveryStatus.DEFERRED
    assert renderer.pending_publication == publication
    assert renderer.retry_timer.isActive() is True
    assert (
        service._view_event_publisher.has_delivered_revision(publication.revision)
        is False
    )


@pytest.mark.parametrize("deferred", [False, None])
def test_retry_budget_never_abandons_unacknowledged_revision(
    qtbot, service, desktop, deferred
) -> None:
    initial = service.get_view_publication()
    publication = replace(initial, revision=initial.revision + 1)
    outcome = deferred
    renderer = desktop(lambda _publication: outcome)

    assert renderer._render_and_acknowledge(publication) is not True
    for _ in range(DESKTOP_PUBLICATION_RENDER_MAX_ATTEMPTS + 2):
        assert renderer._attempt_pending_render() is False

    assert renderer.pending_publication == publication
    assert renderer.retry_timer.isActive() is True
    assert (
        service._view_event_publisher.has_delivered_revision(publication.revision)
        is False
    )

    outcome = True
    assert renderer._attempt_pending_render() is True
    assert (
        service._view_event_publisher.has_delivered_revision(publication.revision)
        is True
    )


@pytest.mark.parametrize("other_observer", [False, True])
def test_shutdown_pause_blocks_render_and_acknowledgement(
    qtbot, service, desktop, other_observer, aggregate_render
):
    observed = []

    def non_owner(candidate):
        observed.append(candidate)
        return True

    if other_observer:
        service.subscribe("view_publication_changed", non_owner)
    render, rendered = aggregate_render
    renderer = desktop(render)
    publication = _next_publication(service.get_view_publication())
    renderer.pause_for_shutdown()

    assert service._view_event_publisher.publish(publication) is False
    if other_observer:
        assert observed == [publication]
        assert (
            service.acknowledge_view_publication_delivery(publication.revision) is False
        )
    qtbot.wait(50)
    assert (
        service._view_event_publisher.has_delivered_revision(publication.revision)
        is False
    )
    assert rendered == []
    assert renderer.pending_publication == publication
    assert not renderer.retry_timer.isActive()


def _next_publication(previous):
    return replace(
        previous, generation=previous.generation + 1, revision=previous.revision + 1
    )


def test_cancelled_shutdown_resumes_and_acknowledges_latest_publication(
    qtbot, service, desktop, aggregate_render
) -> None:
    render, rendered = aggregate_render
    renderer = desktop(render)
    first = _next_publication(service.get_view_publication())
    latest = _next_publication(first)

    renderer.pause_for_shutdown()
    assert service._view_event_publisher.publish(first) is False
    assert service._view_event_publisher.publish(latest) is False

    renderer.resume_after_cancelled_shutdown()

    assert rendered == [latest]
    assert service._view_event_publisher.has_delivered_revision(latest.revision)
    assert renderer.pending_publication is None


def test_render_exception_after_cleanup_does_not_restart_retry(service, desktop):
    def render(publication):
        renderer.cleanup()
        raise RuntimeError("window closed during render")

    renderer = desktop(render)
    assert not renderer.render_initial_publication(service.get_view_publication())
    assert renderer.pending_publication is None
    assert not renderer.retry_timer.isActive()


def test_reentrant_publication_finishes_the_newest_render_last(service, desktop, qtbot):
    first = _next_publication(service.get_view_publication())
    latest = _next_publication(first)
    finished = []

    def render(publication):
        if publication is first:
            renderer._render_and_acknowledge(latest)
        finished.append(publication.revision)
        return True

    renderer = desktop(render)
    renderer._render_and_acknowledge(first)
    qtbot.waitUntil(lambda: renderer.pending_publication is None)
    assert finished == [first.revision, latest.revision]
    assert service._view_event_publisher.has_delivered_revision(latest.revision)


def test_delayed_worker_publication_does_not_rewind_desktop(
    service, desktop, aggregate_render
):
    render, rendered = aggregate_render
    renderer = desktop(render)
    queued = _next_publication(service.get_view_publication())
    latest = _next_publication(queued)
    publisher = service._view_event_publisher

    worker = Thread(target=publisher.publish, args=(queued,))
    worker.start()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert not rendered and not publisher.has_delivered_revision(queued.revision)

    publisher.publish(latest)
    assert rendered == [latest]
    QCoreApplication.processEvents()
    assert rendered == [latest]
    assert publisher.has_delivered_revision(latest.revision)
    assert renderer.pending_publication is None


@pytest.mark.parametrize(
    "during_apply", ["newer", "cleanup", "raise", "commit_failure"]
)
def test_inline_panel_update_preserves_reentrant_work(service, during_apply):
    first = service.get_view_publication()
    latest = _next_publication(first)
    owner = QObject()
    committed = []
    inline = True

    def commit(publication):
        if inline and during_apply == "commit_failure":
            raise RuntimeError("inline commit failed")
        committed.append(publication)

    ledger = ApplicationPublicationRenderLedger(
        panel_name="Training",
        render_publication=lambda _: True,
        commit_publication=commit,
        parent=owner,
    )

    def apply(publication):
        if during_apply == "raise":
            raise RuntimeError("inline update failed")
        if during_apply == "cleanup":
            ledger.cleanup()
        elif during_apply == "newer":
            ledger.queue(latest)
        return during_apply == "commit_failure"

    if during_apply == "raise":
        with pytest.raises(RuntimeError, match="inline update failed"):
            ledger.queue(first, apply_inline=apply)
    else:
        ledger.queue(first, apply_inline=apply)
    inline = False
    assert ledger.timer.isActive() == (during_apply != "cleanup")
    ledger._attempt_render()
    expected = latest if during_apply == "newer" else first
    assert committed == ([] if during_apply == "cleanup" else [expected])
