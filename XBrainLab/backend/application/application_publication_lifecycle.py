"""Application-owned observer and training publication lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol, cast
from weakref import ReferenceType, finalize, ref

from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingLifecycleEvent,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.waiting import try_lock, wait_budget

from .application_shutdown_lifecycle import ApplicationShutdownLifecycleCoordinator
from .post_training_saliency import (
    SaliencyTerminalNotification,
)
from .state import ApplicationStateSnapshot
from .state_service import StateSnapshotService
from .training_publication_lifecycle import (
    SaliencyTerminalDeliveryDisposition as Disposition,
)
from .training_publication_lifecycle import (
    SaliencyTerminalDeliveryPlan,
    TrainingPublicationLifecycleCoordinator,
)
from .training_runtime import TrainingRuntimePort
from .view_event_publisher import ApplicationViewEventPublisher
from .view_publication import ApplicationViewCoordinator, ApplicationViewPublication

if TYPE_CHECKING:
    from XBrainLab.backend.study import Study

_ObserverCleanup = Callable[[], None]


class _FinalizerWithAtexit(Protocol):
    atexit: bool


def _active(
    peers: Callable[[], tuple[ApplicationPublicationLifecycle, ...]],
) -> ApplicationPublicationLifecycle | None:
    return next(
        (peer for peer in peers() if not peer._shutdown.snapshot().stopping), None
    )


class ApplicationPublicationLifecycle:
    """Own observer subscriptions and application publication delivery.

    ``ApplicationService`` remains the command boundary. This component owns the
    asynchronous training/saliency observer lifecycle and translates those events
    into verified application publications.
    """

    def __init__(
        self,
        *,
        study: Study,
        training_runtime: TrainingRuntimePort,
        state_snapshot: StateSnapshotService,
        shutdown: ApplicationShutdownLifecycleCoordinator,
        views: ApplicationViewCoordinator,
        events: ApplicationViewEventPublisher,
        peers: Callable[[], tuple[ApplicationPublicationLifecycle, ...]],
        existing: ApplicationPublicationLifecycle | None,
        deliver_view: Callable[[], bool],
    ) -> None:
        self._study = study
        self._training_events = study.training_state_service
        self._training_runtime = training_runtime
        self._visualization = study.visualization_state_service
        self._state_snapshot = state_snapshot
        self._command_lock = study._application_command_lock
        self._shutdown = shutdown
        self._views = views
        self._events = events

        self._peers = peers
        self._deliver_view = deliver_view
        self._observer_owner: (
            Callable[[], ApplicationPublicationLifecycle | None] | None
        )
        self._observer_finalizer: Callable[[], Any] | None
        if existing is not None:
            self.coordinator = existing.coordinator
            self._observer_owner = existing._observer_owner
            self._observer_finalizer = existing._observer_finalizer
        else:
            self.coordinator = self._study_coordinator()
            self._observer_owner = partial(_active, peers)
            self._observer_finalizer = None

    def _study_coordinator(self) -> TrainingPublicationLifecycleCoordinator:
        """Share one retry ledger without retaining the first service."""
        peers = self._peers
        training = self._training_events
        blocker: ReferenceType[ApplicationPublicationLifecycle] | None = None

        def publish_terminal(event: TrainingLifecycleEvent) -> object:
            nonlocal blocker
            subscribers = peers()
            blocker = None
            revision = event.publication_revision
            if not subscribers:
                return False
            if revision is not None:
                for peer in subscribers:
                    if not peer._events.has_delivered_revision(revision):
                        # A renderer may have joined while another was pending.
                        peer._deliver_view()
                        if not peer._events.has_delivered_revision(revision):
                            # Only the renderer blocking this drain can wake a
                            # spent retry budget by disappearing without close.
                            blocker = ref(
                                peer, peer.coordinator.resume_training_delivery
                            )
                            return False
            return training.publish_training_terminal(event)

        def plan(
            notification: SaliencyTerminalNotification,
        ) -> SaliencyTerminalDeliveryPlan:
            if peer := _active(peers):
                return peer.plan_saliency_terminal_delivery(notification)
            return SaliencyTerminalDeliveryPlan(Disposition.RETRY)

        def publish_saliency(notification: SaliencyTerminalNotification) -> bool:
            peer = _active(peers)
            return peer is not None and peer.notify_saliency_publication_changed(
                notification
            )

        return TrainingPublicationLifecycleCoordinator(
            publish_training_terminal=publish_terminal,
            plan_saliency_delivery=plan,
            publish_training_analysis=training.publish_training_analysis,
            publish_saliency_changed=publish_saliency,
        )

    def start(self) -> None:
        """Subscribe only after the owning ApplicationService is fully composed."""
        if self._observer_finalizer is None:
            self._observer_finalizer = self._subscribe_lifecycle_observers()

    def _subscribe_lifecycle_observers(self) -> Callable[[], Any]:
        """Bind callbacks without letting controller observers retain this owner."""
        owner = self._observer_owner
        if owner is None:
            raise RuntimeError("Cannot subscribe a closed publication lifecycle")
        owner_ref = ref(owner)
        cleanups: list[_ObserverCleanup] = []

        def weak_callback(method_name: str) -> Callable[..., object]:
            def callback(*args: Any, **kwargs: Any) -> object:
                select = owner_ref()
                lifecycle = select() if select is not None else None
                if lifecycle is None:
                    return True
                method = getattr(lifecycle, method_name)
                return method(*args, **kwargs)

            return callback

        try:
            subscribe = self._training_events.subscribe_with_cleanup
            live = weak_callback("publish_training_live_state")
            cleanups.append(subscribe("training_started", live))
            cleanups.append(subscribe("training_updated", live))
            cleanups.append(
                subscribe(
                    "training_stopped", weak_callback("publish_training_terminal_state")
                )
            )
            cleanups.append(
                self._training_runtime.subscribe_saliency_terminal(
                    weak_callback("publish_post_training_saliency_terminal_state")
                )
            )
        except BaseException:
            self._unsubscribe_lifecycle_observers(tuple(cleanups))
            raise
        observer_finalizer = finalize(
            owner,
            ApplicationPublicationLifecycle._unsubscribe_lifecycle_observers,
            tuple(cleanups),
        )
        cast(_FinalizerWithAtexit, observer_finalizer).atexit = False
        return observer_finalizer

    @staticmethod
    def _unsubscribe_lifecycle_observers(
        cleanups: tuple[_ObserverCleanup, ...],
    ) -> None:
        """Release subscriptions in reverse registration order."""
        for unsubscribe in reversed(cleanups):
            try:
                unsubscribe()
            except Exception:
                logger.debug(
                    "Could not remove an application publication observer",
                    exc_info=True,
                )

    def close(self) -> None:
        """Idempotently release observers and retained delivery obligations."""
        if self._observer_owner is None:
            return
        self._observer_owner = None
        if self._peers():
            self.coordinator.resume_training_delivery()
        else:
            if self._observer_finalizer is not None:
                self._observer_finalizer()
            self.coordinator.close()

    def publish_training_live_state(
        self,
        *_args: Any,
        **_kwargs: Any,
    ) -> None:
        """Publish one stable live-training view without delaying the monitor."""
        if self._study._publication_deferred:
            return
        acquired = self._command_lock.acquire(blocking=False)
        if not acquired:
            return
        publication: ApplicationViewPublication | None = None
        try:
            if self._study._publication_deferred:
                return
            boundary = self._state_snapshot.capture_training_read_boundary()
            if not boundary.stable:
                return
            state = self._views.refresh_strict()
            if not state.state_reliable:
                logger.debug(
                    "Skipped an unstable live training publication; a later "
                    "training event will retry."
                )
            else:
                publication = self._views.committed()
        except Exception:
            logger.debug(
                "Could not publish live training state; keeping the last verified "
                "UI view until the next training event.",
                exc_info=True,
            )
        finally:
            self._command_lock.release()
        if publication is not None:
            self._publish_views(publication)

    def _publish_views(self, publication: ApplicationViewPublication) -> bool:
        delivered = True
        for peer in self._peers():
            if not peer._events.publish(publication):
                delivered = False
        return delivered

    def publish_training_terminal_state(
        self,
        *_args: Any,
        timeout: float | None = None,
        **_kwargs: Any,
    ) -> bool:
        """Commit terminal training truth from the backend monitor thread."""
        remaining = wait_budget(timeout)
        try:
            with try_lock(self._command_lock, remaining()) as acquired:
                if not acquired or self._study._application_mutating:
                    return False
                with self._training_events.try_pipeline_read(remaining()) as ready:
                    if not ready:
                        return False
                    state = self._views.refresh_strict()
                    publication = self._views.committed()
                    event = self._terminal_event(publication, state)
        except Exception:
            logger.exception("Could not publish terminal training state")
            return False
        if event is None:
            return not state.training.terminal_outcome.is_terminal
        view_delivered = self._publish_views(publication)
        # Retain the terminal event even when the renderer has not acknowledged.
        terminal_delivered = self.coordinator.publish_training_terminal(event)
        return view_delivered and terminal_delivered

    @staticmethod
    def _terminal_event(
        publication: ApplicationViewPublication,
        state: ApplicationStateSnapshot,
    ) -> TrainingLifecycleEvent | None:
        """Use the exact publication that will be sent to the renderer."""
        boundary = publication.training_boundary
        outcome = state.training.terminal_outcome
        run = outcome.run
        if (
            not boundary.stable
            or not publication.usable
            or publication.state != state
            or not outcome.is_terminal
            or run is None
            or run.trainer_id != boundary.trainer_identity
        ):
            return None
        return TrainingLifecycleEvent(
            token=boundary.token,
            outcome=outcome,
            publication_generation=publication.generation,
            publication_revision=publication.revision,
        )

    def publish_post_training_saliency_terminal_state(
        self,
        status: PostTrainingSaliencyStatus,
    ) -> bool:
        """Publish a terminal saliency status through the coordinator."""
        return self.coordinator.publish_saliency_terminal(
            status,
            reconcile=self.reconcile_pending_saliency_terminal,
        )

    def commit_post_training_saliency_terminal_state(
        self,
        status: PostTrainingSaliencyStatus,
    ) -> bool:
        """Commit a manager-deferred status through the coordinator ledger."""
        return self.coordinator.commit_saliency_terminal(
            status,
            reconcile=self.reconcile_pending_saliency_terminal,
        )

    def remember_pending_saliency_terminal(
        self,
        status: PostTrainingSaliencyStatus,
    ) -> None:
        """Retain one terminal status until delivery can be reconciled."""
        self.coordinator.remember_saliency_terminal(status)

    def pending_saliency_terminal(self) -> PostTrainingSaliencyStatus | None:
        """Return the terminal identity awaiting delivery."""
        return self.coordinator.pending_saliency_terminal()

    def reconcile_pending_saliency_terminal(
        self,
        *,
        allow_shutdown_fenced: bool = False,
        blocking: bool = True,
    ) -> bool:
        """Reserve and stage retryable terminal delivery outside observers."""
        if self._shutdown.is_shutdown_fenced and not allow_shutdown_fenced:
            return False
        status = self.pending_saliency_terminal()
        if status is None:
            return True
        if not self._command_lock.acquire(blocking=blocking):
            return False
        admission_acquired = False
        try:
            admission_acquired = self._shutdown.admission_lock.acquire(
                blocking=blocking
            )
            if not admission_acquired:
                return False
            plan = self._prepare_saliency_terminal(status, allow_shutdown_fenced)
            notification = (
                SaliencyTerminalNotification(
                    status=status,
                    analysis_event=plan.analysis_event,
                    visualization_batch_generation=self.visualization_batch_generation(),
                )
                if plan.analysis_event is not None
                else None
            )
        except Exception:
            logger.exception("Could not publish terminal saliency state")
            return False
        finally:
            if admission_acquired:
                self._shutdown.admission_lock.release()
            self._command_lock.release()

        if plan.disposition is Disposition.DISCARD:
            self.coordinator.discard_saliency_terminal(status)
            return True
        if notification is None:
            return False
        return self.coordinator.stage_saliency_notification(notification)

    def _prepare_saliency_terminal(
        self, status: PostTrainingSaliencyStatus, allow_shutdown_fenced: bool
    ) -> SaliencyTerminalDeliveryPlan:
        """Check the pending identity under both locks before staging delivery."""
        if self._shutdown.snapshot().stopping:
            return SaliencyTerminalDeliveryPlan(Disposition.DISCARD)
        if self._study._application_mutating or (
            self._shutdown.is_shutdown_fenced and not allow_shutdown_fenced
        ):
            return SaliencyTerminalDeliveryPlan(Disposition.RETRY)
        if self._training_runtime.saliency_status() != status:
            return SaliencyTerminalDeliveryPlan(Disposition.DISCARD)

        publication = self._views.committed_summary()
        state = publication.state
        event = None
        if state.visualization.post_training_saliency == status:
            event = self._terminal_event(publication, state)
        if event is None:
            state = self._views.refresh_strict()
            if state.visualization.post_training_saliency != status:
                return SaliencyTerminalDeliveryPlan(Disposition.DISCARD)
            event = self._terminal_event(self._views.committed_summary(), state)
        if event is None:
            return SaliencyTerminalDeliveryPlan(Disposition.RETRY)
        return SaliencyTerminalDeliveryPlan(Disposition.DELIVER, event)

    def plan_saliency_terminal_delivery(
        self,
        notification: SaliencyTerminalNotification,
    ) -> SaliencyTerminalDeliveryPlan:
        """Resolve current backend truth without owning delivery progress."""
        if self._shutdown.snapshot().stopping:
            return SaliencyTerminalDeliveryPlan(Disposition.DISCARD)
        current = self._training_runtime.saliency_status()
        publication = self._views.committed_summary()
        retired_cancellation = (
            notification.status.phase is PostTrainingSaliencyPhase.CANCELLED
            and current.phase is PostTrainingSaliencyPhase.IDLE
            and current.generation > notification.status.generation
        )
        if current != notification.status and not retired_cancellation:
            return SaliencyTerminalDeliveryPlan(Disposition.DISCARD)
        if not retired_cancellation and (
            not publication.usable
            or publication.state.visualization.post_training_saliency
            != notification.status
        ):
            return SaliencyTerminalDeliveryPlan(Disposition.RETRY)

        analysis_event = notification.analysis_event
        if not retired_cancellation:
            latest_event = self._terminal_event(publication, publication.state)
            if latest_event is not None:
                analysis_event = latest_event
        return SaliencyTerminalDeliveryPlan(
            disposition=Disposition.DELIVER,
            analysis_event=analysis_event,
        )

    def notify_saliency_publication_changed(
        self,
        notification: SaliencyTerminalNotification | None = None,
    ) -> bool:
        """Deliver a visualization refresh after publication locks are released."""
        if self._shutdown.snapshot().stopping:
            return True
        if self._study._publication_deferred:
            return False
        if not self._publish_views(self._views.committed()):
            return False
        if notification is not None:
            generation = notification.visualization_batch_generation
            if generation is not None:
                batched_result = self._visualization.consume_batched_delivery(
                    "saliency_changed",
                    generation,
                )
                if batched_result is True:
                    return True
                if self._visualization.is_notification_batch_active(generation):
                    return False
        if self._visualization.notifications_deferred:
            return False
        try:
            return self._visualization.publish_saliency_changed() is not False
        except Exception:
            logger.exception("Could not deliver terminal saliency publication")
            return False

    def visualization_batch_generation(self) -> int | None:
        """Return the controller batch owning the current command, if any."""
        generation = self._visualization.notification_batch_generation
        return generation if isinstance(generation, int) else None
