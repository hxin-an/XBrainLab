"""Application-owned background coordination for BIDS electrode geometry."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from threading import Condition, RLock, Thread, current_thread
from time import monotonic
from typing import Any, cast

from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.public_diagnostics import public_exception_message

from .bids_montage_preparation import (
    BidsMontageRecordingRequest,
    BidsMontageResourceReceipt,
    MontagePreparationSnapshot,
    RecordingMontagePreparation,
    admit_bids_montage_resources,
    prepare_bids_montage,
)
from .commands import ApplyMontageCommand, CommandName
from .montage_capability import montage_layout_issues
from .montage_preparation_lifecycle import (
    EffectiveMontage,
    ManualMontageOverride,
    MontagePreparationLifecycle,
    MontagePreparationWork,
    effective_montage_from_snapshot,
)


class BidsMontagePreparationCoordinator:
    """Prepare optional BIDS geometry without delaying the import command."""

    def __init__(
        self,
        *,
        on_publication: Callable[[MontagePreparationSnapshot], None] | None = None,
        commit_publication: (
            Callable[[MontagePreparationWork, MontagePreparationSnapshot], None] | None
        ) = None,
        prepare: Callable[..., MontagePreparationSnapshot] = prepare_bids_montage,
        admit: Callable[
            [Iterable[BidsMontageRecordingRequest]],
            BidsMontageResourceReceipt,
        ] = admit_bids_montage_resources,
    ) -> None:
        self._lifecycle = MontagePreparationLifecycle()
        self._on_publication = on_publication
        self._commit_publication = commit_publication
        self._prepare = prepare
        self._admit = admit
        self._lock = RLock()
        self._idle = Condition(self._lock)
        self._pending_work: MontagePreparationWork | None = None
        self._active_work: MontagePreparationWork | None = None
        self._closed = False
        self._worker: Thread | None = None
        self._validation_candidate: MontagePreparationSnapshot | None = None
        self._retry_candidate: (
            tuple[MontagePreparationWork, MontagePreparationSnapshot] | None
        ) = None

    def after_command(
        self,
        *,
        loaded_recordings: Callable[[], Sequence[Any] | None],
        name: CommandName,
        diagnostics: dict[str, Any],
    ) -> dict[str, Any]:
        """Advance advisory BIDS geometry without changing command success."""
        try:
            snapshot = None
            if name is CommandName.APPLY_INTERPRETATION:
                applied = diagnostics.get("applied_interpretation")
                source_kind = (
                    str(applied.get("source_kind") or "")
                    if isinstance(applied, dict)
                    else ""
                )
                snapshot = (
                    self.synchronize_loaded_recordings(loaded_recordings() or ())
                    if source_kind == "bids"
                    else self.reset()
                )
            elif name in {
                CommandName.REMOVE_FILES,
                CommandName.RESET_PREPROCESS,
            }:
                snapshot = self.synchronize_loaded_recordings(loaded_recordings() or ())
            elif name in {CommandName.RESET_SESSION, CommandName.NEW_SESSION}:
                snapshot = self.reset()
            if snapshot is None:
                return diagnostics
            return {
                **diagnostics,
                "montage_preparation": snapshot.command_diagnostics(),
            }
        except Exception as exc:
            logger.exception("Could not schedule optional BIDS montage preparation")
            return {
                **diagnostics,
                "montage_preparation": {
                    "state": "failed",
                    "reason": public_exception_message(exc),
                    "import_blocking": False,
                },
            }

    def apply_layout(
        self,
        command: ApplyMontageCommand,
        *,
        epoch_data: Any,
        raw_channels: Callable[[], Iterable[str]],
        has_trainer: Callable[[], bool],
    ) -> tuple[str, dict[str, Any]]:
        """Apply a reviewed manual or BIDS layout to the current channel axis."""
        if epoch_data is not None:
            epoch_names = tuple(epoch_data.get_channel_names())
            get_data = getattr(epoch_data, "get_data", None)
            channel_axis_matches = True
            if callable(get_data):
                epoch_array = get_data()
                shape = getattr(epoch_array, "shape", None)
                channel_axis_matches = (
                    isinstance(shape, tuple)
                    and len(shape) == 3
                    and shape[1] == len(epoch_names)
                )
            if len(set(epoch_names)) != len(epoch_names) or not channel_axis_matches:
                raise RuntimeError("Epoch channel identity is inconsistent.")
            current_channels = epoch_names
        else:
            current_channels = tuple(raw_channels())
        if command.restore_bids:
            if (
                command.channels
                or command.positions
                or command.montage_name is not None
                or command.electrode_names is not None
                or command.keep_bids_layout is not None
            ):
                raise ValueError(
                    "Restoring BIDS electrode layout cannot include a manual layout."
                )
            if has_trainer():
                raise ValueError(
                    "Clear training before replacing an electrode layout used "
                    "by model inputs."
                )
            snapshot = self.restore_bids(current_channels)
            self.project_to_epoch(epoch_data)
            effective = self.effective_montage()
            if effective is None:
                raise RuntimeError(
                    "Restored BIDS electrode layout was not available for projection."
                )
            return "Restored the BIDS electrode layout.", {
                "channel_count": len(effective.channel_names),
                "montage_preparation": snapshot.command_diagnostics(),
            }
        manual_override = self.build_manual_override(
            name=command.montage_name or "Manual montage",
            selected_channel_names=current_channels,
            channel_names=command.channels,
            positions=command.positions,
            electrode_names=command.electrode_names,
        )
        channels = manual_override.channel_names
        electrodes = manual_override.electrode_names
        positions = manual_override.positions_m
        if has_trainer():
            existing = self.effective_montage()
            requested = (
                channels,
                electrodes,
                positions,
            )
            current = (
                (
                    tuple(existing.channel_names),
                    tuple(existing.electrode_names),
                    tuple(existing.positions_m),
                )
                if existing is not None
                else None
            )
            if current is not None and current != requested:
                raise ValueError(
                    "Clear training before replacing an electrode layout used "
                    "by model inputs."
                )
            if current == requested:
                return (
                    "Electrode layout is already applied.",
                    {"channel_count": len(channels), "layout_noop": True},
                )
        snapshot = self.select_manual(
            manual_override, keep_bids_layout=command.keep_bids_layout
        )
        self.project_to_epoch(epoch_data)
        message = (
            f"Applied electrode layout '{command.montage_name}' to "
            f"{len(channels)} channel(s)."
            if command.montage_name
            else f"Applied electrode layout to {len(channels)} channel(s)."
        )
        return message, {
            "channel_count": len(channels),
            "montage_preparation": snapshot.command_diagnostics(),
        }

    def project_to_epoch(self, epoch_data: Any) -> None:
        """Project coordinator geometry without modifying Epoch identity."""
        effective = self.effective_montage()
        if epoch_data is None or effective is None:
            return
        set_channel_positions = getattr(epoch_data, "set_channel_positions", None)
        if not callable(set_channel_positions):
            return
        epoch_channels = set(epoch_data.get_channel_names())
        positions_by_channel = {
            channel: position
            for channel, position in zip(
                effective.channel_names,
                effective.positions_m,
                strict=True,
            )
            if channel in epoch_channels
        }
        set_channel_positions(positions_by_channel)

    def start(
        self,
        recordings: Iterable[BidsMontageRecordingRequest],
    ) -> MontagePreparationSnapshot:
        """Publish pending state immediately and prepare the latest request."""
        requested = tuple(recordings)
        scheduling_failure: MontagePreparationSnapshot | None = None
        with self._idle:
            if self._closed:
                return self._lifecycle.snapshot()
            work = self._lifecycle.begin(requested)
            pending = self._lifecycle.snapshot()
            # Coalesce queued requests. A currently running bounded read may
            # finish, but its generation will be rejected as stale.
            self._pending_work = work
            self._validation_candidate = None
            self._retry_candidate = None
            try:
                self._ensure_worker_locked()
            except Exception as exc:
                logger.exception("BIDS montage preparation worker could not start")
                if self._pending_work == work:
                    self._pending_work = None
                failure = self._failure_snapshot(
                    work,
                    reason=(
                        "BIDS electrode position preparation could not start: "
                        f"{type(exc).__name__}."
                    ),
                )
                publication = self._lifecycle.publish(work, failure)
                scheduling_failure = publication.snapshot
            self._idle.notify_all()
        if scheduling_failure is not None:
            self._notify_publication(scheduling_failure)
            return scheduling_failure
        return pending

    def exchange_completed_layout(
        self, other: BidsMontagePreparationCoordinator
    ) -> None:
        """Transfer completed geometry and preserve each publication callback."""
        with self._idle, other._idle:
            if not all(
                owner.wait_for_idle(timeout=0) and not owner.has_pending_promotion
                for owner in (self, other)
            ):
                raise RuntimeError("Electrode layout preparation is still active.")
            self._lifecycle, other._lifecycle = other._lifecycle, self._lifecycle

    def reset(self) -> MontagePreparationSnapshot:
        """Invalidate outstanding work and clear automatic/manual geometry."""
        with self._idle:
            snapshot = self._lifecycle.reset()
            self._pending_work = None
            self._validation_candidate = None
            self._retry_candidate = None
            self._idle.notify_all()
            return snapshot

    def select_manual(
        self,
        override: ManualMontageOverride,
        *,
        keep_bids_layout: bool | None = None,
    ) -> MontagePreparationSnapshot:
        """Make an explicit user montage authoritative over background work."""
        with self._idle:
            snapshot = self._lifecycle.select_manual(
                override, keep_bids_layout=keep_bids_layout
            )
            self._pending_work = None
            self._validation_candidate = None
            self._retry_candidate = None
            self._idle.notify_all()
            return snapshot

    def can_restore_bids(self) -> bool:
        """Return whether the manual layout can revert to retained BIDS geometry."""
        with self._idle:
            return self._lifecycle.can_restore_bids()

    def restore_bids(
        self,
        selected_channels: Iterable[str],
    ) -> MontagePreparationSnapshot:
        """Restore retained BIDS geometry without scheduling another sidecar read."""
        with self._idle:
            snapshot = self._lifecycle.restore_bids(selected_channels)
            self._pending_work = None
            self._validation_candidate = None
            self._retry_candidate = None
            self._idle.notify_all()
            return snapshot

    def snapshot(self) -> MontagePreparationSnapshot:
        with self._idle:
            return self._validation_candidate or self._lifecycle.snapshot()

    def effective_montage(self) -> EffectiveMontage | None:
        with self._idle:
            if self._validation_candidate is not None:
                return effective_montage_from_snapshot(self._validation_candidate)
            return self._lifecycle.effective_montage()

    @property
    def worker_thread(self) -> Thread | None:
        """Expose worker identity for lifecycle validation."""
        with self._idle:
            return self._worker

    def synchronize_loaded_recordings(
        self,
        recordings: Iterable[Any],
    ) -> MontagePreparationSnapshot:
        """Build typed preparation requests from application-owned loaded records."""
        loaded_recordings = tuple(recordings)
        # Invalidate geometry from the previous inventory before calling any
        # foreign recording accessor. Conversion is all-or-nothing: a partial
        # replacement must never become authoritative.
        reset_snapshot = self.reset()
        if not loaded_recordings:
            return reset_snapshot
        requests: list[BidsMontageRecordingRequest] = []
        for index, item in enumerate(loaded_recordings):
            filepath_getter = getattr(item, "get_filepath", None)
            mne_getter = getattr(item, "get_mne", None)
            if not callable(filepath_getter) or not callable(mne_getter):
                raise ValueError(
                    f"loaded recording {index + 1} is missing required accessors"
                )
            filepath = str(filepath_getter() or "").strip()
            mne_data = mne_getter()
            channel_names = tuple(
                str(name) for name in getattr(mne_data, "ch_names", ())
            )
            channel_types_getter = getattr(mne_data, "get_channel_types", None)
            if not callable(channel_types_getter):
                raise ValueError(
                    f"loaded recording {index + 1} has no channel type metadata"
                )
            channel_types = tuple(
                str(value) for value in cast(Iterable[object], channel_types_getter())
            )
            if not filepath or not channel_names:
                raise ValueError(
                    f"loaded recording {index + 1} has incomplete identity metadata"
                )
            if len(channel_types) != len(channel_names):
                raise ValueError(
                    f"loaded recording {index + 1} has inconsistent channel metadata"
                )
            requests.append(
                BidsMontageRecordingRequest(
                    recording_path=filepath,
                    channel_names=channel_names,
                    channel_types=channel_types,
                )
            )
        return self.start(requests)

    def build_manual_override(
        self,
        *,
        name: str,
        selected_channel_names: Iterable[str],
        channel_names: Iterable[str],
        positions: Sequence[Sequence[float]],
        electrode_names: Iterable[str] | None = None,
    ) -> ManualMontageOverride:
        """Build one validated manual layout before it becomes authoritative."""
        raw_positions = tuple(positions)
        normalized_channel_names = tuple(str(value) for value in channel_names)
        normalized_electrode_names = tuple(
            str(value)
            for value in (
                normalized_channel_names if electrode_names is None else electrode_names
            )
        )
        if any(
            value != value.strip()
            for value in (*normalized_channel_names, *normalized_electrode_names)
        ):
            raise ValueError(
                "Electrode layout names cannot have surrounding whitespace."
            )
        issues = montage_layout_issues(
            tuple(selected_channel_names),
            normalized_channel_names,
            normalized_electrode_names,
            raw_positions,
        )
        if issues:
            raise ValueError(
                "Electrode layout must cover every selected channel with unique "
                f"topographic geometry. {issues[0][1]}"
            )
        rows = tuple(
            (float(row[0]), float(row[1]), float(row[2])) for row in raw_positions
        )
        return ManualMontageOverride(
            name=name or "Manual montage",
            channel_names=normalized_channel_names,
            electrode_names=normalized_electrode_names,
            positions_m=rows,
            coordinate_frame="head",
        )

    def promote_result(
        self,
        work: MontagePreparationWork,
        result: MontagePreparationSnapshot,
        *,
        refresh_candidate: Callable[[], Any],
    ) -> bool:
        """Refresh against a validated candidate before making it authoritative."""
        with self._idle:
            return self._promote_locked(
                work,
                result,
                refresh_candidate=refresh_candidate,
            )

    def retry_promotion(
        self,
        *,
        refresh_candidate: Callable[[], Any],
    ) -> bool:
        """Retry a candidate retained after a transient application refresh failure."""
        with self._idle:
            if self._closed or self._retry_candidate is None:
                return False
            work, result = self._retry_candidate
            return self._promote_locked(
                work,
                result,
                refresh_candidate=refresh_candidate,
            )

    @property
    def has_pending_promotion(self) -> bool:
        """Return whether a validated result is waiting for view recovery."""
        with self._idle:
            return self._retry_candidate is not None

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        """Wait only at an explicit test, headless, or shutdown boundary."""
        deadline = None if timeout is None else monotonic() + max(0.0, timeout)
        with self._idle:
            while (
                self._active_work is not None
                or self._pending_work is not None
                or self._worker is not None
            ):
                remaining = (
                    None if deadline is None else max(0.0, deadline - monotonic())
                )
                if remaining == 0.0:
                    return False
                self._idle.wait(timeout=remaining)
            return True

    def close(self, timeout: float | None = 2.0) -> bool:
        """Fence and join the owned non-daemon parser worker within a bound."""
        deadline = None if timeout is None else monotonic() + max(0.0, timeout)
        with self._idle:
            if not self._closed:
                self._closed = True
                self._pending_work = None
                self._validation_candidate = None
                self._retry_candidate = None
                self._lifecycle.reset()
                self._idle.notify_all()
            worker = self._worker
        if worker is not None and worker is not current_thread() and worker.is_alive():
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            worker.join(timeout=remaining)
        with self._idle:
            worker = self._worker
            if worker is not None and not worker.is_alive():
                self._worker = None
                worker = None
            return worker is None and self._active_work is None

    def _ensure_worker_locked(self) -> None:
        """Start one worker only when preparation work actually exists."""
        if self._worker is not None and self._worker.is_alive():
            return
        worker = Thread(
            target=self._worker_loop,
            name="xbrainlab-bids-montage",
            daemon=False,
        )
        self._worker = worker
        try:
            worker.start()
        except BaseException:
            if self._worker is worker:
                self._worker = None
            self._idle.notify_all()
            raise

    def _run(
        self,
        work: MontagePreparationWork,
    ) -> MontagePreparationSnapshot | None:
        try:
            receipt = self._admit(work.recordings)
            if not self._lifecycle.is_current(work):
                return None
            return self._prepare(
                work.recordings,
                generation=work.generation,
                resource_reader=receipt.resource_reader,
                resource_receipt=receipt,
            )
        except Exception as exc:
            logger.exception("BIDS montage preparation failed unexpectedly")
            return self._failure_snapshot(
                work,
                reason=(
                    "BIDS electrode positions could not be prepared: "
                    f"{type(exc).__name__}."
                ),
            )

    @staticmethod
    def _failure_snapshot(
        work: MontagePreparationWork,
        *,
        reason: str,
    ) -> MontagePreparationSnapshot:
        return MontagePreparationSnapshot(
            state="failed",
            generation=work.generation,
            requested_recording_paths=tuple(
                item.recording_path for item in work.recordings
            ),
            recordings=tuple(
                RecordingMontagePreparation(
                    recording_path=item.recording_path,
                    state="failed",
                    recording_channel_names=item.channel_names,
                    reason=reason,
                )
                for item in work.recordings
            ),
            reason=reason,
        )

    def _worker_loop(self) -> None:
        while True:
            with self._idle:
                if self._pending_work is None:
                    self._worker = None
                    self._idle.notify_all()
                    return
                work = self._pending_work
                self._pending_work = None
                self._active_work = work
            if work is None:
                continue
            if not self._lifecycle.is_current(work):
                with self._idle:
                    if self._active_work == work:
                        self._active_work = None
                    self._idle.notify_all()
                continue
            result = self._run(work)
            with self._lock:
                closed = self._closed
            if not closed and result is not None:
                self._deliver(work, result)
            with self._idle:
                if self._active_work == work:
                    self._active_work = None
                self._idle.notify_all()

    def _promote_locked(
        self,
        work: MontagePreparationWork,
        result: MontagePreparationSnapshot,
        *,
        refresh_candidate: Callable[[], Any],
    ) -> bool:
        validation = self._lifecycle.validate_candidate(work, result)
        if not validation.accepted:
            if self._retry_candidate == (work, result):
                self._retry_candidate = None
            return False
        self._validation_candidate = result
        try:
            refresh_candidate()
        except Exception:
            self._retry_candidate = (work, result)
            return False
        finally:
            self._validation_candidate = None

        publication = self._lifecycle.publish(work, result)
        if publication.accepted:
            self._retry_candidate = None
            return True

        # This should be unreachable while the coordinator lock excludes begin,
        # reset, and manual selection. Rebuild without the staged candidate if a
        # future lifecycle change violates that invariant.
        self._retry_candidate = None
        try:
            refresh_candidate()
        except Exception:
            logger.exception("Could not roll back rejected montage candidate view")
        return False

    def _deliver(
        self,
        work: MontagePreparationWork,
        result: MontagePreparationSnapshot,
    ) -> None:
        if self._commit_publication is not None:
            try:
                self._commit_publication(work, result)
            except Exception:
                logger.exception("BIDS montage application commit failed")
            return
        publication = self._lifecycle.publish(work, result)
        if publication.accepted:
            self._notify_publication(publication.snapshot)

    def _notify_publication(self, snapshot: MontagePreparationSnapshot) -> None:
        if self._on_publication is None:
            return
        try:
            self._on_publication(snapshot)
        except Exception:
            logger.exception("BIDS montage publication callback failed")
