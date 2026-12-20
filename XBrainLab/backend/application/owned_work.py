"""Lock-independent ownership and cooperative cancellation for product work."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from threading import Condition, RLock
from time import monotonic
from uuid import uuid4

from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.public_diagnostics import (
    public_diagnostic_text,
    public_exception_message,
)

_MAX_RETAINED_TERMINAL_OPERATIONS = 256


class OwnedWorkKind(str, Enum):
    """Product work categories included in close and cancellation accounting."""

    IMPORT_REVIEW = "import_review"
    IMPORT_APPLY = "import_apply"
    PREPROCESS = "preprocess"
    EPOCH = "epoch"
    TRAINING = "training"
    EVALUATION = "evaluation"
    SALIENCY = "saliency"
    RENDER = "render"
    TRAINING_RESOURCE_PREVIEW = "training_resource_preview"
    COMMAND = "command"


class OwnedWorkPhase(str, Enum):
    """Lifecycle phase for one owned operation."""

    PENDING = "pending"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        return self in {
            OwnedWorkPhase.COMPLETED,
            OwnedWorkPhase.CANCELLED,
            OwnedWorkPhase.FAILED,
        }


@dataclass(frozen=True, slots=True)
class OwnedOperationSnapshot:
    """Immutable product-facing state for one background operation."""

    operation_id: str
    generation: int
    kind: OwnedWorkKind
    phase: OwnedWorkPhase
    cancellable: bool
    stage: str
    completed: int | None
    total: int | None
    indeterminate: bool
    cancel_requested: bool
    started_at_monotonic: float | None
    updated_at_monotonic: float
    message: str = ""


@dataclass(slots=True)
class _OwnedOperation:
    snapshot: OwnedOperationSnapshot
    command_identity: str
    cancel_worker: Callable[[], object] | None = None


class OwnedOperationCancelledError(RuntimeError):
    """Raised at a cooperative checkpoint after cancellation was requested."""

    def __init__(self, operation_id: str, stage: str) -> None:
        self.operation_id = operation_id
        self.stage = stage
        super().__init__("The operation was cancelled.")


class OwnedOperationClaimError(RuntimeError):
    """Raised when an operation ID cannot admit one command execution."""

    def __init__(
        self,
        operation_id: str,
        reason: str,
        *,
        snapshot: OwnedOperationSnapshot | None = None,
    ) -> None:
        self.operation_id = str(operation_id)
        self.reason = reason
        self.snapshot = snapshot
        super().__init__("The owned operation could not be admitted.")


def wait_for_work_idle(
    condition: Condition,
    is_idle: Callable[[], bool],
    timeout: float | None,
) -> bool:
    """Check ownership under its lock and include lock contention in the timeout."""
    deadline = None if timeout is None else monotonic() + max(0.0, timeout)
    with condition:
        remaining = None if deadline is None else max(0.0, deadline - monotonic())
        return condition.wait_for(is_idle, timeout=remaining)


class OwnedWorkRegistry:
    """Own operation identity without depending on the shared command lock."""

    def __init__(self) -> None:
        self._condition = Condition(RLock())
        self._operations: dict[str, _OwnedOperation] = {}
        self._generation = 0
        self._replacing_study = False

    def _require_admission(self, *, require_idle: bool = False) -> None:
        if self._replacing_study or (require_idle and self.active_snapshots()):
            from .errors import PreconditionError  # noqa: PLC0415

            raise PreconditionError("Wait for the active operation to finish.")

    @contextmanager
    def reserve_idle_study(self) -> Iterator[None]:
        """Exclude new work from a Study transfer without blocking a scheduler."""
        with self._condition:
            self._require_admission(require_idle=True)
            self._replacing_study = True
        try:
            yield
        finally:
            with self._condition:
                self._replacing_study = False

    def begin(
        self,
        kind: OwnedWorkKind,
        *,
        cancellable: bool,
        stage: str = "Queued",
        command_identity: str = "",
    ) -> OwnedOperationSnapshot:
        if not isinstance(kind, OwnedWorkKind):
            raise TypeError("Owned work kind must be typed.")
        now = monotonic()
        with self._condition:
            self._require_admission()
            self._generation += 1
            operation_id = uuid4().hex
            snapshot = OwnedOperationSnapshot(
                operation_id=operation_id,
                generation=self._generation,
                kind=kind,
                phase=OwnedWorkPhase.PENDING,
                cancellable=bool(cancellable),
                stage=public_diagnostic_text(stage),
                completed=None,
                total=None,
                indeterminate=True,
                cancel_requested=False,
                started_at_monotonic=None,
                updated_at_monotonic=now,
            )
            self._operations[operation_id] = _OwnedOperation(
                snapshot,
                public_diagnostic_text(command_identity),
            )
            self._condition.notify_all()
            return snapshot

    def claim_start(
        self,
        operation_id: str,
        *,
        kind: OwnedWorkKind | None = None,
        command_identity: str | None = None,
    ) -> OwnedOperationSnapshot:
        """Atomically admit the single command allowed to execute this ID."""
        with self._condition:
            operation = self._operations.get(str(operation_id))
            if operation is None:
                raise OwnedOperationClaimError(operation_id, "unknown_operation")
            snapshot = operation.snapshot
            if snapshot.phase.terminal:
                raise OwnedOperationClaimError(
                    operation_id,
                    "terminal_replay",
                    snapshot=snapshot,
                )
            if snapshot.started_at_monotonic is not None:
                raise OwnedOperationClaimError(
                    operation_id,
                    "already_claimed",
                    snapshot=snapshot,
                )
            if kind is not None and kind is not snapshot.kind:
                rejected = self._finish(
                    operation,
                    OwnedWorkPhase.FAILED,
                    message="The operation kind did not match the scheduled command.",
                )
                raise OwnedOperationClaimError(
                    operation_id,
                    "kind_mismatch",
                    snapshot=rejected,
                )
            if (
                command_identity is not None
                and public_diagnostic_text(command_identity)
                != operation.command_identity
            ):
                rejected = self._finish(
                    operation,
                    OwnedWorkPhase.FAILED,
                    message=(
                        "The operation command did not match the scheduled command."
                    ),
                )
                raise OwnedOperationClaimError(
                    operation_id,
                    "command_mismatch",
                    snapshot=rejected,
                )
            phase = (
                OwnedWorkPhase.CANCELLING
                if operation.snapshot.cancel_requested
                else OwnedWorkPhase.RUNNING
            )
            now = monotonic()
            operation.snapshot = replace(
                snapshot,
                phase=phase,
                started_at_monotonic=now,
                updated_at_monotonic=now,
            )
            self._condition.notify_all()
            return operation.snapshot

    def update(
        self,
        operation_id: str,
        *,
        stage: str,
        completed: int | None = None,
        total: int | None = None,
        message: str = "",
    ) -> OwnedOperationSnapshot:
        if completed is not None and (type(completed) is not int or completed < 0):
            raise ValueError("Completed work must be a non-negative integer.")
        if total is not None and (type(total) is not int or total <= 0):
            raise ValueError("Total work must be a positive integer.")
        if completed is not None and total is not None and completed > total:
            raise ValueError("Completed work cannot exceed total work.")
        with self._condition:
            operation = self._require(operation_id)
            snapshot = operation.snapshot
            if snapshot.phase.terminal:
                return snapshot
            operation.snapshot = replace(
                snapshot,
                stage=public_diagnostic_text(stage),
                completed=completed,
                total=total,
                indeterminate=completed is None or total is None,
                updated_at_monotonic=monotonic(),
                message=public_diagnostic_text(message),
            )
            self._condition.notify_all()
            return operation.snapshot

    @staticmethod
    def _forward_cancel(cancel_worker: Callable[[], object] | None) -> None:
        if cancel_worker is not None:
            try:
                cancel_worker()
            except Exception:
                logger.warning(
                    "Could not forward owned worker cancellation.", exc_info=True
                )

    def on_cancel(self, operation_id: str, cancel_worker: Callable[[], object]) -> None:
        """Bind the exact worker, including cancellation during startup."""
        with self._condition:
            operation = self._require(operation_id)
            if operation.snapshot.phase.terminal:
                return
            operation.cancel_worker = cancel_worker
            if not operation.snapshot.cancel_requested:
                return
        self._forward_cancel(cancel_worker)

    def cancel(self, operation_id: str) -> bool:
        return bool(self._request_cancel((operation_id,)))

    def cancel_all(self) -> tuple[str, ...]:
        return self._request_cancel(None)

    def _request_cancel(self, ids: tuple[str, ...] | None) -> tuple[str, ...]:
        """Mark the whole batch before invoking any worker outside the lock."""
        pending: dict[str, Callable[[], object] | None] = {}
        with self._condition:
            for identity in self._operations if ids is None else ids:
                operation = self._operations.get(identity)
                if operation is None:
                    continue
                snapshot = operation.snapshot
                if snapshot.phase.terminal or not snapshot.cancellable:
                    continue
                operation.snapshot = replace(
                    snapshot,
                    phase=OwnedWorkPhase.CANCELLING,
                    cancel_requested=True,
                    updated_at_monotonic=monotonic(),
                )
                # Keep the binding until termination so a failed stop can be retried.
                pending[identity] = operation.cancel_worker
            if pending:
                self._condition.notify_all()
        for cancel_worker in pending.values():
            self._forward_cancel(cancel_worker)
        return tuple(pending)

    def checkpoint(
        self,
        operation_id: str,
        stage: str,
        *,
        completed: int | None = None,
        total: int | None = None,
    ) -> OwnedOperationSnapshot:
        self.update(operation_id, stage=stage, completed=completed, total=total)
        # Publishing progress can itself trigger cancellation.
        snapshot = self.snapshot(operation_id)
        if snapshot.cancel_requested:
            raise OwnedOperationCancelledError(operation_id, snapshot.stage)
        return snapshot

    def enter_commit(
        self,
        operation_id: str,
        stage: str,
        *,
        completed: int | None = None,
        total: int | None = None,
    ) -> OwnedOperationSnapshot:
        """Atomically reject prior cancellation or close cancel admission."""
        with self._condition:
            snapshot = self.checkpoint(
                operation_id, stage, completed=completed, total=total
            )
            operation = self._require(operation_id)
            if snapshot.phase.terminal:
                return snapshot
            operation.snapshot = replace(
                snapshot,
                cancellable=False,
                updated_at_monotonic=monotonic(),
            )
            self._condition.notify_all()
            return operation.snapshot

    def complete(self, operation_id: str) -> OwnedOperationSnapshot:
        """Finish successful work unless an accepted cancellation won first."""
        with self._condition:
            operation = self._require(operation_id)
            phase = (
                OwnedWorkPhase.CANCELLED
                if operation.snapshot.cancel_requested
                else OwnedWorkPhase.COMPLETED
            )
            return self._finish(operation, phase)

    def finish_cancelled(self, operation_id: str) -> OwnedOperationSnapshot:
        with self._condition:
            return self._finish(
                self._require(operation_id),
                OwnedWorkPhase.CANCELLED,
            )

    def fail(self, operation_id: str, *, message: str) -> OwnedOperationSnapshot:
        with self._condition:
            return self._finish(
                self._require(operation_id),
                OwnedWorkPhase.FAILED,
                message=message,
            )

    def snapshot(self, operation_id: str) -> OwnedOperationSnapshot:
        with self._condition:
            return self._require(operation_id).snapshot

    def active_snapshots(self) -> tuple[OwnedOperationSnapshot, ...]:
        with self._condition:
            return tuple(
                operation.snapshot
                for operation in self._operations.values()
                if not operation.snapshot.phase.terminal
            )

    def first_active(self, kind: OwnedWorkKind) -> OwnedOperationSnapshot | None:
        """Return the oldest active operation of one kind, if present."""
        with self._condition:
            return next(
                (
                    operation.snapshot
                    for operation in self._operations.values()
                    if operation.snapshot.kind is kind
                    and not operation.snapshot.phase.terminal
                ),
                None,
            )

    def wait_for_idle(
        self,
        timeout: float | None = None,
        *,
        excluding_operation_id: str | None = None,
    ) -> bool:
        def idle() -> bool:
            return all(
                operation.snapshot.phase.terminal
                or operation.snapshot.operation_id == excluding_operation_id
                for operation in self._operations.values()
            )

        return wait_for_work_idle(self._condition, idle, timeout)

    @contextmanager
    def claim(
        self,
        operation_id: str,
        *,
        kind: OwnedWorkKind,
        command_identity: str,
        failure_message: str | None = None,
    ) -> Iterator[None]:
        """Protect startup and execution. Success belongs to the publisher."""
        claimed = False
        try:
            self.claim_start(operation_id, kind=kind, command_identity=command_identity)
            claimed = True
            with self.bind(operation_id):
                yield
        except OwnedOperationCancelledError:
            raise  # bind has already finalized cooperative cancellation
        except BaseException as exc:
            # A rejected second caller must never fail the first caller's work.
            if claimed or not isinstance(exc, OwnedOperationClaimError):
                self.fail(
                    operation_id,
                    message=failure_message or public_exception_message(exc),
                )
            raise

    @contextmanager
    def bind(self, operation_id: str) -> Iterator[OwnedOperationSnapshot]:
        """Scope an existing operation and finalize cooperative cancellation."""
        with bind_captured_owned_work(
            CapturedOwnedWork(registry=self, operation_id=operation_id)
        ):
            try:
                yield self.snapshot(operation_id)
            except OwnedOperationCancelledError:
                self.finish_cancelled(operation_id)
                raise

    def _finish(
        self,
        operation: _OwnedOperation,
        phase: OwnedWorkPhase,
        *,
        message: str = "",
    ) -> OwnedOperationSnapshot:
        snapshot = operation.snapshot
        if snapshot.phase.terminal:
            return snapshot
        operation.cancel_worker = None
        operation.snapshot = replace(
            snapshot,
            phase=phase,
            updated_at_monotonic=monotonic(),
            message=public_diagnostic_text(message),
        )
        self._prune_terminal_operations_locked(
            excluding=operation.snapshot.operation_id,
        )
        self._condition.notify_all()
        return operation.snapshot

    def _prune_terminal_operations_locked(self, *, excluding: str) -> None:
        """Bound receipt history without ever discarding active or newest truth."""
        if len(self._operations) <= _MAX_RETAINED_TERMINAL_OPERATIONS:
            return
        older = [
            key
            for key, item in self._operations.items()
            if key != excluding and item.snapshot.phase.terminal
        ]
        for key in older[: max(0, len(older) + 1 - _MAX_RETAINED_TERMINAL_OPERATIONS)]:
            del self._operations[key]

    def _require(self, operation_id: str) -> _OwnedOperation:
        operation = self._operations.get(str(operation_id))
        if operation is None:
            raise KeyError(f"Unknown owned operation: {operation_id}")
        return operation


_CURRENT_OWNED_WORK: ContextVar[tuple[OwnedWorkRegistry, str] | None] = ContextVar(
    "xbrainlab_current_owned_work",
    default=None,
)


@dataclass(frozen=True, slots=True)
class CapturedOwnedWork:
    """The only execution context explicitly admitted into a child worker."""

    registry: OwnedWorkRegistry
    operation_id: str


def capture_owned_work() -> CapturedOwnedWork | None:
    """Capture only owned-work identity, never the caller's other ContextVars."""
    current = _CURRENT_OWNED_WORK.get()
    if current is None:
        return None
    registry, operation_id = current
    return CapturedOwnedWork(registry=registry, operation_id=operation_id)


@contextmanager
def bind_captured_owned_work(
    captured: CapturedOwnedWork | None,
) -> Iterator[None]:
    """Bind one captured operation to a child worker and restore its prior state."""
    if captured is None:
        yield
        return
    binding = (captured.registry, captured.operation_id)
    current = _CURRENT_OWNED_WORK.get()
    if current is not None and current != binding:
        raise RuntimeError("A worker is already bound to a different owned operation.")
    if current == binding:
        yield
        return
    captured.registry.snapshot(captured.operation_id)
    token = _CURRENT_OWNED_WORK.set(binding)
    try:
        yield
    finally:
        _CURRENT_OWNED_WORK.reset(token)


def owned_work_checkpoint(
    stage: str,
    *,
    completed: int | None = None,
    total: int | None = None,
) -> OwnedOperationSnapshot | None:
    """Update and cooperatively cancel the operation bound to this thread."""
    current = _CURRENT_OWNED_WORK.get()
    if current is None:
        return None
    registry, operation_id = current
    return registry.checkpoint(
        operation_id,
        stage,
        completed=completed,
        total=total,
    )


def owned_work_commit_boundary(
    stage: str,
    *,
    completed: int | None = None,
    total: int | None = None,
) -> OwnedOperationSnapshot | None:
    """Admit an irreversible commit or reject a prior cancellation request."""
    current = _CURRENT_OWNED_WORK.get()
    if current is None:
        return None
    registry, operation_id = current
    return registry.enter_commit(
        operation_id,
        stage,
        completed=completed,
        total=total,
    )


def current_owned_operation_id() -> str | None:
    """Return the operation bound to this execution thread, if any."""
    current = _CURRENT_OWNED_WORK.get()
    return current[1] if current is not None else None


def owned_operation_diagnostics(
    snapshot: OwnedOperationSnapshot,
) -> dict[str, object]:
    """Return the stable JSON-safe projection used by command receipts."""
    return {
        "operation_id": snapshot.operation_id,
        "operation_generation": snapshot.generation,
        "operation_kind": snapshot.kind.value,
        "operation_phase": snapshot.phase.value,
        "operation_stage": snapshot.stage,
        "operation_cancel_requested": snapshot.cancel_requested,
        "operation_completed": snapshot.completed,
        "operation_total": snapshot.total,
        "operation_indeterminate": snapshot.indeterminate,
    }
