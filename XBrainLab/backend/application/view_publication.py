"""Atomic read model published after verified application state transitions."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from itertools import count
from threading import Lock
from typing import Any, Literal

from XBrainLab.backend.training.state import (
    TrainingReadBoundary,
)

from .capabilities import (
    CapabilityPolicy,
    build_capability_policy,
    fail_closed_capability_policy,
)
from .errors import PreconditionError
from .state import ApplicationStateSnapshot, PreparedCommandBoundary

APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT = "view_publication_changed"
PUBLIC_VIEW_UNAVAILABLE_CODE = "application_state_unavailable"
PUBLIC_VIEW_UNAVAILABLE_MESSAGE = "Workflow state is temporarily unavailable."
_STABLE_CAPTURE_ATTEMPTS = 3


def training_read_diagnostics(boundary: TrainingReadBoundary) -> dict[str, Any]:
    return {
        "training_read_verified": True,
        "training_read_generation": boundary.token.generation,
        "training_read_trainer_identity": boundary.trainer_identity,
    }


def training_change_diagnostics(
    before: TrainingReadBoundary, after: TrainingReadBoundary | None
) -> dict[str, Any]:
    return {
        "training_generation_before": before.token.generation,
        "training_generation_after": (
            after.token.generation if after is not None else None
        ),
        "trainer_identity_changed": (
            after is not None and before.trainer_identity != after.trainer_identity
        ),
    }


def stale_render_error(
    surface: Literal["Evaluation", "Visualization"],
    requested_generation: int,
    before_publication: ApplicationViewPublication,
    after_publication: ApplicationViewPublication,
    before_boundary: TrainingReadBoundary,
    after_boundary: TrainingReadBoundary,
) -> PreconditionError:
    """Report identity changes without exposing training objects or identifiers."""
    stale_key = (
        "evaluation_render_stale"
        if surface == "Evaluation"
        else "saliency_render_stale"
    )
    return PreconditionError(
        f"{surface} results changed while render data was being read. "
        f"Refresh {surface} and try again.",
        diagnostics={
            stale_key: True,
            "training_state_changed": (
                before_boundary != after_boundary or not after_boundary.stable
            ),
            "retryable": True,
            "publication_generation_before": requested_generation,
            "publication_generation_after": after_publication.generation,
            "observed_publication_generation_before": before_publication.generation,
            **training_change_diagnostics(before_boundary, after_boundary),
        },
    )


def render_split_provenance(
    publication: ApplicationViewPublication,
) -> tuple[str | None, int | None]:
    """Extract valid split fields independently for older saliency publications."""
    state = getattr(publication, "state", None)
    dataset = getattr(state, "dataset", None)
    fingerprint = getattr(dataset, "split_specification_fingerprint", None)
    revision = getattr(dataset, "split_epoch_revision", None)
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        fingerprint = None
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        revision = None
    return fingerprint, revision


def validate_render_source(
    *,
    operation_id: str | None,
    split_specification_fingerprint: str | None,
    split_epoch_revision: int | None,
) -> None:
    """Check optional operation and split identity shared by both result views."""
    if operation_id is not None and (
        not isinstance(operation_id, str) or not operation_id.strip()
    ):
        raise TypeError("operation_id must be a non-empty string or None")
    if split_specification_fingerprint is not None and (
        not isinstance(split_specification_fingerprint, str)
        or not split_specification_fingerprint.strip()
    ):
        raise TypeError(
            "split_specification_fingerprint must be a non-empty string or None"
        )
    if split_epoch_revision is not None and (
        isinstance(split_epoch_revision, bool)
        or not isinstance(split_epoch_revision, int)
        or split_epoch_revision < 1
    ):
        raise TypeError("split_epoch_revision must be a positive integer or None")


@dataclass(frozen=True)
class InterpretationReviewIdentity:
    """Immutable domain identity for one published Data Import review."""

    publication_generation: int
    scan_id: str
    candidate_id: str

    def __post_init__(self) -> None:
        if (
            isinstance(self.publication_generation, bool)
            or not isinstance(self.publication_generation, int)
            or self.publication_generation < 0
        ):
            raise ValueError(
                "Interpretation review publication generation must be a "
                "non-negative integer."
            )
        for field_name in ("scan_id", "candidate_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str):
                raise TypeError(f"Interpretation review {field_name} must be a string.")
            normalized = value.strip()
            if not normalized:
                raise ValueError(f"Interpretation review {field_name} cannot be empty.")
            object.__setattr__(self, field_name, normalized)

    def require_publication(self, publication: object) -> None:
        """Fence both the read and delivery of the same pending review."""
        diagnostics: dict[str, Any] = {"stale_interpretation_review": True}
        if isinstance(publication, ApplicationViewPublication):
            current = publication.state.interpretation
            if (
                publication.usable
                and publication.generation == self.publication_generation
                and current.latest_scan_id == self.scan_id
                and current.latest_candidate_id == self.candidate_id
            ):
                return
            diagnostics.update(
                publication_usable=publication.usable,
                expected_publication_generation=self.publication_generation,
                current_publication_generation=publication.generation,
                expected_scan_id=self.scan_id,
                current_scan_id=current.latest_scan_id,
                expected_candidate_id=self.candidate_id,
                current_candidate_id=current.latest_candidate_id,
            )
        raise PreconditionError(
            "The Data Import review changed before it could be opened. "
            "Open the current review and try again.",
            diagnostics=diagnostics,
        )

    def require_payload(self, review: object) -> None:
        """Reject an older payload even if the visible publication is current."""
        diagnostics: dict[str, Any] = {"stale_interpretation_review": True}
        if isinstance(review, dict):
            scan = review.get("scan_result")
            candidate = review.get("candidate")
            scan_id = scan.get("scan_id") if isinstance(scan, dict) else None
            candidate_id = (
                candidate.get("candidate_id") if isinstance(candidate, dict) else None
            )
            if scan_id == self.scan_id and candidate_id == self.candidate_id:
                return
            diagnostics.update(
                review_payload_mismatch=True,
                expected_scan_id=self.scan_id,
                current_scan_id=scan_id,
                expected_candidate_id=self.candidate_id,
                current_candidate_id=candidate_id,
            )
        raise PreconditionError(
            "The Data Import review identity could not be verified.",
            diagnostics=diagnostics,
        )


@dataclass(frozen=True)
class ApplicationViewPublication:
    """One consistent generation of state and its capability policy."""

    generation: int
    state: ApplicationStateSnapshot
    capabilities: CapabilityPolicy
    revision: int = 1
    training_boundary: TrainingReadBoundary = field(
        default_factory=TrainingReadBoundary.no_trainer
    )
    training_history: tuple[dict[str, Any], ...] | None = None
    data_summary_rows: tuple[dict[str, Any], ...] | None = None
    verified: bool = True
    stale: bool = False
    refresh_error: str | None = None

    @property
    def usable(self) -> bool:
        """Return whether consumers may act on this publication."""
        return self.verified and not self.stale

    def matches_boundary(self, boundary: PreparedCommandBoundary) -> bool:
        """Check the captured generation, revision and study state."""
        return (
            self.generation == boundary.publication_generation
            and self.revision == boundary.publication_revision
            and self.state == boundary.state
        )

    @property
    def diagnostic_error(self) -> str | None:
        """Return the internal refresh diagnostic; never expose it to products."""
        return self.refresh_error

    @property
    def public_unavailable_code(self) -> str | None:
        """Return a stable code when consumers must fail closed."""
        return None if self.usable else PUBLIC_VIEW_UNAVAILABLE_CODE

    @property
    def public_unavailable_reason(self) -> str | None:
        """Return a safe product-facing reason without backend diagnostics."""
        return None if self.usable else PUBLIC_VIEW_UNAVAILABLE_MESSAGE

    @property
    def unavailable_reason(self) -> str | None:
        """Compatibility alias for the safe product-facing reason."""
        return self.public_unavailable_reason

    @property
    def effective_capabilities(self) -> CapabilityPolicy:
        """Return capabilities consumers may safely expose for this generation."""
        reason = self.public_unavailable_reason
        if reason is None:
            return self.capabilities
        failed_policy = fail_closed_capability_policy(self.capabilities, reason)
        return CapabilityPolicy(
            {
                name: replace(
                    capability,
                    reasons=[] if capability.enabled else [reason],
                )
                for name, capability in failed_policy.capabilities.items()
            }
        )


class ApplicationViewStore:
    """Own one atomic read model and isolate every reader.

    The coordinator transfers rows already detached under the training read lock.
    It retains no references to them. State and boundary remain borrowed inputs.
    """

    def __init__(
        self,
        initial_state: ApplicationStateSnapshot,
        initial_training_boundary: TrainingReadBoundary,
        *,
        generations: Iterator[int] | None = None,
        owned_training_history: tuple[dict[str, Any], ...] | None = None,
        owned_data_summary_rows: tuple[dict[str, Any], ...] | None = None,
    ) -> None:
        self._lock = Lock()
        self._generations = count(1) if generations is None else generations
        safe_state = deepcopy(initial_state)
        diagnostic_error = (
            None if safe_state.state_reliable else _unreliable_state_message(safe_state)
        )
        if not safe_state.state_reliable:
            safe_state = safe_state.unavailable(PUBLIC_VIEW_UNAVAILABLE_MESSAGE)
        self._publication = ApplicationViewPublication(
            generation=next(self._generations),
            state=safe_state,
            capabilities=build_capability_policy(safe_state),
            revision=1,
            training_boundary=deepcopy(initial_training_boundary),
            training_history=owned_training_history,
            data_summary_rows=owned_data_summary_rows,
            verified=safe_state.state_reliable,
            stale=not safe_state.state_reliable,
            refresh_error=diagnostic_error,
        )

    @property
    def generation(self) -> int:
        with self._lock:
            return self._publication.generation

    @property
    def revision(self) -> int:
        with self._lock:
            return self._publication.revision

    def read_state(self) -> ApplicationStateSnapshot:
        """Detach only the state needed for a control or cancellation result."""
        with self._lock:
            return deepcopy(self._publication.state)

    def read(self, *, include_rows: bool = True) -> ApplicationViewPublication:
        """Detach the requested fields from a single committed revision."""
        with self._lock:
            publication = self._publication
            if not include_rows:
                publication = replace(
                    publication, training_history=None, data_summary_rows=None
                )
            return deepcopy(publication)

    def publish(
        self,
        state: ApplicationStateSnapshot,
        training_boundary: TrainingReadBoundary,
        *,
        owned_training_history: tuple[dict[str, Any], ...] | None = None,
        owned_data_summary_rows: tuple[dict[str, Any], ...] | None = None,
    ) -> ApplicationStateSnapshot:
        """Commit atomically and detach only the state needed by the command."""
        safe_state = deepcopy(state)
        if not safe_state.state_reliable:
            raise ValueError("Only verified application state may be published")
        with self._lock:
            current = self._publication
            unchanged = (
                current.state == safe_state
                and current.training_boundary == training_boundary
                and current.training_history == owned_training_history
                and current.data_summary_rows == owned_data_summary_rows
            )
            if unchanged and current.usable and current.refresh_error is None:
                # Already detached from both the caller and the published copy.
                return safe_state
            self._publication = ApplicationViewPublication(
                generation=current.generation if unchanged else next(self._generations),
                state=safe_state,
                capabilities=build_capability_policy(safe_state),
                revision=current.revision + 1,
                training_boundary=deepcopy(training_boundary),
                training_history=owned_training_history,
                data_summary_rows=owned_data_summary_rows,
                verified=True,
                stale=False,
                refresh_error=None,
            )
            return deepcopy(self._publication.state)

    def mark_stale(self, error: Exception | str) -> None:
        """Publish a conservative state so stale data cannot look actionable."""
        message = str(error) or "application state could not be refreshed"
        with self._lock:
            current = self._publication
            fail_closed_state = current.state.unavailable(
                PUBLIC_VIEW_UNAVAILABLE_MESSAGE
            )
            if (
                current.stale
                and not current.verified
                and current.refresh_error == message
                and current.state == fail_closed_state
            ):
                return
            self._publication = replace(
                current,
                state=fail_closed_state,
                capabilities=build_capability_policy(fail_closed_state),
                revision=current.revision + 1,
                verified=False,
                stale=True,
                refresh_error=message,
            )

    def restore_verified(
        self,
        publication: ApplicationViewPublication,
    ) -> ApplicationStateSnapshot:
        """Restore one verified generation after a proven no-op control flow.

        The caller must rebuild backend state and prove that it still equals the
        supplied publication before using this method.  Generation matching keeps
        a concurrent or intervening domain transition from being hidden.
        """
        expected = deepcopy(publication)
        if not expected.usable or not expected.state.state_reliable:
            raise ValueError("Only a verified application publication may be restored")
        with self._lock:
            current = self._publication
            if current.generation != expected.generation:
                raise RuntimeError(
                    "Application publication changed during control-flow recovery"
                )
            if current == expected:
                return deepcopy(current.state)
            if current.usable:
                raise RuntimeError(
                    "A different verified application publication is already current"
                )
            self._publication = replace(
                expected,
                capabilities=build_capability_policy(expected.state),
                revision=current.revision + 1,
                verified=True,
                stale=False,
                refresh_error=None,
            )
            return deepcopy(self._publication.state)


def _unreliable_state_message(state: ApplicationStateSnapshot) -> str:
    detail = "; ".join(dict.fromkeys(state.read_errors))
    return detail or "application state snapshot is unreliable"


class ApplicationViewCoordinator:
    """Coordinate strict verification and fail-closed product read recovery.

    Strict and opportunistic refresh failures both make the publication
    unusable. A later reliable refresh publishes a new verified generation;
    stale state is never promoted back to usable without rebuilding it.
    """

    def __init__(
        self,
        *,
        build_state: Callable[[TrainingReadBoundary], ApplicationStateSnapshot],
        build_training_history: Callable[[], list[dict[str, Any]]] | None = None,
        build_data_summary_rows: Callable[[], list[dict[str, Any]]] | None = None,
        capture_training_boundary: Callable[[], TrainingReadBoundary],
        training_snapshot_read: Callable[[], AbstractContextManager[None]] = (
            nullcontext
        ),
        generations: Iterator[int] | None = None,
    ) -> None:
        self._build_state = build_state
        self._build_training_history = build_training_history
        self._build_data_summary_rows = build_data_summary_rows
        self._capture_training_boundary = capture_training_boundary
        self._training_snapshot_read = training_snapshot_read

        state, boundary, history, rows, stable = self._capture()
        if history is None and build_training_history is not None:
            history = ()
        self._store = ApplicationViewStore(
            state,
            boundary,
            generations=generations,
            owned_training_history=history,
            owned_data_summary_rows=rows,
        )
        if not stable:
            self._store.mark_stale(
                "Training state changed during application initialization."
            )

    @property
    def generation(self) -> int:
        """Read split admission identity without detaching training history."""
        return self._store.generation

    @property
    def revision(self) -> int:
        """Check for an unseen version without copying history or dataset rows."""
        return self._store.revision

    def committed_state(self) -> ApplicationStateSnapshot:
        """Read the stored state without copying history or data-table rows."""
        return self._store.read_state()

    def committed(self) -> ApplicationViewPublication:
        """Return a complete, isolated publication for delivery or recovery."""
        return self._store.read()

    def committed_summary(self) -> ApplicationViewPublication:
        """Read state and metadata atomically without copying either table."""
        return self._store.read(include_rows=False)

    def _refresh(self, *, publish: bool) -> ApplicationStateSnapshot:
        state, boundary, history, rows = self._build_with_stable_training_boundary()
        if not state.state_reliable:
            self._store.mark_stale(_unreliable_state_message(state))
        elif publish:
            return self._store.publish(
                state,
                boundary,
                owned_training_history=history,
                owned_data_summary_rows=rows,
            )
        return deepcopy(state)

    def refresh_strict(self, *, publish: bool = True) -> ApplicationStateSnapshot:
        """Read verified state, marking failures stale before propagating them."""
        try:
            return self._refresh(publish=publish)
        except Exception as exc:
            self._store.mark_stale(exc)
            raise

    def refresh_opportunistic(self) -> None:
        """Attempt recovery before the caller reads the latest committed view."""
        try:
            self._refresh(publish=True)
        except Exception as exc:
            self._store.mark_stale(exc)

    def _capture(
        self,
    ) -> tuple[
        ApplicationStateSnapshot,
        TrainingReadBoundary,
        tuple[dict[str, Any], ...] | None,
        tuple[dict[str, Any], ...] | None,
        bool,
    ]:
        """Read state and detach both sets of rows within one training boundary."""
        with self._training_snapshot_read():
            before = self._capture_training_boundary()
            state = self._build_state(before)
            history = rows = None
            if state.state_reliable and before.stable:
                if self._build_training_history is not None:
                    history = tuple(deepcopy(self._build_training_history()))
                if self._build_data_summary_rows is not None:
                    rows = tuple(deepcopy(self._build_data_summary_rows()))
            after = self._capture_training_boundary()
        return state, after, history, rows, before == after and after.stable

    def _build_with_stable_training_boundary(
        self,
    ) -> tuple[
        ApplicationStateSnapshot,
        TrainingReadBoundary,
        tuple[dict[str, Any], ...] | None,
        tuple[dict[str, Any], ...] | None,
    ]:
        """Only refresh may retry drift. Initialization and recovery observe once."""
        state, boundary, history, rows, stable = self._capture()
        for _ in range(1, _STABLE_CAPTURE_ATTEMPTS):
            if stable:
                break
            state, boundary, history, rows, stable = self._capture()
        if not stable:
            state = state.with_unreliable_training(
                "training state changed during snapshot"
            )
        return state, boundary, history, rows

    def mark_stale(self, reason: str) -> None:
        """Mark the committed generation stale while a command owns mutation."""
        self._store.mark_stale(reason)

    def restore_control_flow_if_unchanged(
        self,
        expected: ApplicationViewPublication,
    ) -> tuple[ApplicationStateSnapshot, bool]:
        """Restore a command's prior publication only after a strict state check."""
        state, matches = self.verify_unchanged(expected)
        if not matches:
            return state, False
        return self._store.restore_verified(expected), True

    def verify_unchanged(
        self, expected: ApplicationViewPublication
    ) -> tuple[ApplicationStateSnapshot, bool]:
        """Compare a complete publication with the locked Study without restoring it."""
        if not expected.usable:
            return deepcopy(expected.state), False
        try:
            state, after_boundary, training_history, data_summary_rows, stable = (
                self._capture()
            )
        except Exception as exc:
            self._store.mark_stale(exc)
            raise
        if not stable:
            state = state.with_unreliable_training(
                "training state changed during snapshot"
            )
        if not state.state_reliable:
            self._store.mark_stale(_unreliable_state_message(state))
            return deepcopy(state), False
        if (
            state != expected.state
            or after_boundary != expected.training_boundary
            or training_history != expected.training_history
            or data_summary_rows != expected.data_summary_rows
        ):
            return deepcopy(state), False
        return deepcopy(state), True
