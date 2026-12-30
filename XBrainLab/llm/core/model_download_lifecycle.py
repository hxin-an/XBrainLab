"""Application-owned lifecycle for model downloads and cache cleanup."""

from __future__ import annotations

import contextlib
import shutil
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Protocol

from PyQt6 import sip
from PyQt6.QtCore import QObject, QThread, pyqtSignal

from XBrainLab.backend.utils.logger import logger
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.downloader import (
    ModelDownloader,
    ModelDownloadOutcome,
    ModelDownloadStatus,
    ModelDownloadTarget,
)
from XBrainLab.llm.core.model_catalog import (
    cache_io_path,
    model_snapshot_path,
    plan_model_download,
)

MODEL_STATUS_PROBE_THREAD_NAME = "ModelStatusProbe"


class _Downloader(Protocol):
    @property
    def progress(self) -> Any: ...

    @property
    def terminal(self) -> Any: ...

    @property
    def cleanup_state_changed(self) -> Any: ...

    @property
    def active_target(self) -> ModelDownloadTarget | None: ...

    def start_download(self, repo_id: str, cache_dir: str) -> bool: ...

    def cancel_download(self) -> None: ...

    def shutdown(self) -> bool: ...

    def is_idle(self) -> bool: ...


class ModelCacheCleanupReason(str, Enum):
    """Why one model cache target is being removed."""

    USER_DELETE = "user_delete"


@dataclass(frozen=True)
class ModelCacheCleanupRequest:
    """Immutable cache cleanup request."""

    target: ModelDownloadTarget
    reason: ModelCacheCleanupReason


@dataclass(frozen=True)
class ModelCacheCleanupResult:
    """Terminal result of one app-owned recursive cache cleanup."""

    request: ModelCacheCleanupRequest
    removed_paths: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def target(self) -> ModelDownloadTarget:
        return self.request.target

    @property
    def reason(self) -> ModelCacheCleanupReason:
        return self.request.reason

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def diagnostic_errors(self) -> tuple[str, ...]:
        """Return technical details that must remain out of user dialogs."""
        return self.errors

    @property
    def public_message(self) -> str:
        """Return stable recovery guidance without paths or raw exceptions."""
        if self.errors:
            return (
                "Model files could not be removed. Close other programs that may "
                "be using the model, then try again."
            )
        if self.removed_paths:
            return "Model files were removed."
        return "No model files needed removal."


@dataclass(frozen=True)
class ModelStatusInspectionRequest:
    """Immutable inputs for one background model-cache/runtime inspection."""

    request_id: int
    model_name: str
    cache_dir: str
    device: str
    load_in_4bit: bool
    load_persisted_config: bool = False


@dataclass(frozen=True)
class ModelStatusInspectionResult:
    """One coherent model status snapshot produced outside the GUI thread."""

    request: ModelStatusInspectionRequest
    installed: bool
    runtime_ready: bool
    runtime_message: str
    estimated_download_bytes: int
    current_cache_bytes: int
    projected_cache_bytes: int
    available_disk_bytes: int
    preflight_ok: bool
    preflight_message: str
    cleanup_candidates: tuple[str, ...] = ()
    diagnostic_message: str = ""
    resolved_config: LLMConfig | None = field(
        default=None,
        compare=False,
        repr=False,
    )

    @classmethod
    def unavailable(
        cls,
        request: ModelStatusInspectionRequest,
        message: str,
        *,
        diagnostic_message: str = "",
    ) -> ModelStatusInspectionResult:
        """Build a fail-closed result with product-safe visible language."""
        return cls(
            request=request,
            installed=False,
            runtime_ready=False,
            runtime_message=message,
            estimated_download_bytes=0,
            current_cache_bytes=0,
            projected_cache_bytes=0,
            available_disk_bytes=0,
            preflight_ok=False,
            preflight_message=message,
            diagnostic_message=diagnostic_message,
        )


def inspect_model_status(
    request: ModelStatusInspectionRequest,
) -> ModelStatusInspectionResult:
    """Inspect cache and runtime readiness without touching the GUI thread."""
    try:
        if request.load_persisted_config:
            config = LLMConfig.load_from_file() or LLMConfig(device="cpu")
            effective_request = replace(
                request,
                model_name=config.local_model_name,
                cache_dir=config.cache_dir,
                device=str(config.device),
                load_in_4bit=bool(config.load_in_4bit),
                load_persisted_config=False,
            )
        else:
            config = LLMConfig(
                model_name=request.model_name,
                cache_dir=request.cache_dir,
                device=request.device,
                load_in_4bit=request.load_in_4bit,
            )
            effective_request = request
        preflight = plan_model_download(
            effective_request.model_name,
            effective_request.cache_dir,
        )
        installed = preflight.cache_complete
        if installed is None:
            installed = config.has_local_model_cache(effective_request.model_name)
        status = config.inspect_local_backend(
            effective_request.model_name, installed=installed
        )
    except Exception as exc:
        diagnostic = f"{type(exc).__name__}: {exc}"
        logger.error(
            "Local model status inspection failed for %s: %s",
            request.model_name,
            diagnostic,
        )
        return ModelStatusInspectionResult.unavailable(
            request,
            "Model status could not be checked. Try again.",
            diagnostic_message=diagnostic,
        )

    return ModelStatusInspectionResult(
        request=effective_request,
        installed=installed,
        runtime_ready=status.ready,
        runtime_message=status.message,
        estimated_download_bytes=preflight.estimated_download_bytes,
        current_cache_bytes=preflight.current_cache_bytes,
        projected_cache_bytes=preflight.projected_cache_bytes,
        available_disk_bytes=preflight.available_disk_bytes,
        preflight_ok=preflight.ok,
        preflight_message=preflight.message,
        cleanup_candidates=preflight.cleanup_candidates,
        resolved_config=config,
    )


class _ModelCacheCleanupThread(QThread):
    """One background removal. The owner reads the result only on finished."""

    def __init__(self, request: ModelCacheCleanupRequest, parent: QObject) -> None:
        super().__init__(parent)
        self.request = request
        self.result: ModelCacheCleanupResult | None = None

    def run(self) -> None:
        removed: list[str] = []
        errors: list[str] = []
        try:
            cache_root = cache_io_path(self.request.target.cache_dir).resolve(
                strict=False
            )
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        else:
            for raw_path in self.request.target.cache_candidates:
                try:
                    candidate = cache_io_path(raw_path)
                    candidate_parent = candidate.parent.resolve(strict=False)
                    if candidate_parent != cache_root:
                        errors.append(
                            f"Refused cache path outside target root: {candidate}"
                        )
                        continue
                    try:
                        candidate.lstat()
                    except FileNotFoundError:
                        continue
                    if candidate.is_symlink():
                        candidate.unlink()
                    else:
                        resolved = candidate.resolve(strict=False)
                        if resolved.parent != cache_root:
                            errors.append(
                                f"Refused cache path outside target root: {candidate}"
                            )
                            continue
                        shutil.rmtree(str(candidate))
                    removed.append(raw_path)
                except Exception as exc:
                    errors.append(f"{raw_path}: {type(exc).__name__}: {exc}")

        result = ModelCacheCleanupResult(
            request=self.request,
            removed_paths=tuple(removed),
            errors=tuple(errors),
        )
        if result.errors:
            logger.error(
                "Model cache cleanup failed for %s: %s",
                result.target.repo_id,
                "; ".join(result.errors),
            )
        self.result = result


class _ModelStatusInspectionThread(QThread):
    """One status snapshot, with no event loop or intermediate callbacks."""

    def __init__(self, request: ModelStatusInspectionRequest, parent: QObject) -> None:
        super().__init__(parent)
        self.setObjectName(MODEL_STATUS_PROBE_THREAD_NAME)
        self.request = request
        self.result: ModelStatusInspectionResult | None = None

    def run(self) -> None:
        self.result = inspect_model_status(self.request)


class ModelDownloadLifecycleContract(Protocol):
    """UI-facing contract for an application-owned download lifecycle."""

    @property
    def progress(self) -> Any: ...

    @property
    def finished(self) -> Any: ...

    @property
    def failed(self) -> Any: ...

    @property
    def terminal(self) -> Any: ...

    @property
    def cache_cleanup_finished(self) -> Any: ...

    @property
    def inspection_finished(self) -> Any: ...

    @property
    def active_target(self) -> ModelDownloadTarget | None: ...

    def start_download(self, repo_id: str, cache_dir: str) -> bool: ...

    def ensure_download(self, repo_id: str, cache_dir: str) -> bool: ...

    def request_cancel(self) -> bool: ...

    def request_shutdown(self) -> bool: ...

    def request_cache_removal(
        self,
        repo_id: str,
        cache_dir: str,
        *,
        reason: ModelCacheCleanupReason,
    ) -> bool: ...

    def request_model_inspection(
        self,
        request: ModelStatusInspectionRequest,
    ) -> bool: ...

    def is_idle(self) -> bool: ...


class ModelDownloadLifecycle(QObject):
    """Retain download and recursive-cleanup ownership at application scope."""

    progress = pyqtSignal(int, str)
    finished = pyqtSignal(object)
    failed = pyqtSignal(object)
    terminal = pyqtSignal(bool, str)
    cleanup_state_changed = pyqtSignal(object)
    cache_cleanup_finished = pyqtSignal(object)
    inspection_finished = pyqtSignal(object)

    def __init__(
        self,
        *,
        downloader: _Downloader | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._downloader = downloader or ModelDownloader(self)
        self._shutdown_requested = False
        self._active_target: ModelDownloadTarget | None = None
        self._cleanup_thread: _ModelCacheCleanupThread | None = None
        self._inspection_thread: _ModelStatusInspectionThread | None = None
        self._queued_inspection_request: ModelStatusInspectionRequest | None = None
        self._downloader.progress.connect(self.progress.emit)
        self._downloader.terminal.connect(self._on_download_terminal)
        self._downloader.cleanup_state_changed.connect(self.cleanup_state_changed.emit)

    @property
    def active_target(self) -> ModelDownloadTarget | None:
        """Return immutable identity for the currently owned operation."""
        return self._active_target

    def start_download(self, repo_id: str, cache_dir: str) -> bool:
        """Start one download unless cleanup or application shutdown is active."""
        if self._shutdown_requested or not self.is_idle():
            return False
        started = bool(self._downloader.start_download(repo_id, cache_dir))
        if started:
            self._active_target = self._downloader.active_target or (
                ModelDownloadTarget.create(repo_id, cache_dir)
            )
        return started

    def ensure_download(self, repo_id: str, cache_dir: str) -> bool:
        """Reuse a complete pinned snapshot or start the owned download path."""
        if self._shutdown_requested or not self.is_idle():
            return False
        target = ModelDownloadTarget.create(repo_id, cache_dir)
        if not target.complete_cache_at_start:
            return self.start_download(repo_id, cache_dir)
        snapshot = model_snapshot_path(cache_dir, repo_id)
        if snapshot is None:
            return False
        self._active_target = target
        self._publish_download_outcome(
            ModelDownloadOutcome(
                target=target,
                status=ModelDownloadStatus.SUCCEEDED,
                message="Model is already downloaded.",
                model_path=str(snapshot),
            )
        )
        return True

    def request_cancel(self) -> bool:
        """Request cancellation while retaining download and cleanup ownership."""
        self._downloader.cancel_download()
        return self.is_idle()

    def request_shutdown(self) -> bool:
        """Fence new work and request non-blocking terminal cleanup."""
        self._shutdown_requested = True
        self._queued_inspection_request = None
        self._downloader.shutdown()
        return self.is_idle()

    def request_cache_removal(
        self,
        repo_id: str,
        cache_dir: str,
        *,
        reason: ModelCacheCleanupReason,
    ) -> bool:
        """Start app-owned recursive cleanup for one immutable model target."""
        if self._shutdown_requested or not self.is_idle():
            return False
        request = ModelCacheCleanupRequest(
            target=ModelDownloadTarget.create(repo_id, cache_dir),
            reason=reason,
        )
        self._active_target = request.target
        return self._start_worker(request)

    def request_model_inspection(
        self,
        request: ModelStatusInspectionRequest,
    ) -> bool:
        """Run or coalesce one background cache/runtime status inspection."""
        if self._shutdown_requested:
            return False
        if self._inspection_thread is not None:
            self._queued_inspection_request = request
            return True
        return self._start_worker(request)

    def is_idle(self) -> bool:
        """Return true only after all download/cache inspection work is terminal."""
        return (
            self._downloader.is_idle()
            and self._cleanup_thread is None
            and self._inspection_thread is None
        )

    def _on_download_terminal(self, outcome: object) -> None:
        if not isinstance(outcome, ModelDownloadOutcome):
            return
        self._active_target = outcome.target
        self._publish_download_outcome(outcome)

    def _start_worker(
        self, request: ModelCacheCleanupRequest | ModelStatusInspectionRequest
    ) -> bool:
        thread: _ModelCacheCleanupThread | _ModelStatusInspectionThread
        if isinstance(request, ModelCacheCleanupRequest):
            thread = _ModelCacheCleanupThread(request, self)
            self._cleanup_thread = thread
            thread.finished.connect(self._on_cleanup_thread_finished)
        else:
            thread = _ModelStatusInspectionThread(request, self)
            self._inspection_thread = thread
            thread.finished.connect(self._on_inspection_thread_finished)
        thread.finished.connect(thread.deleteLater)
        try:
            thread.start()
        except Exception as exc:
            with contextlib.suppress(RuntimeError):
                sip.delete(thread)
            error = f"{type(exc).__name__}: {exc}"
            if isinstance(request, ModelCacheCleanupRequest):
                self._cleanup_thread = None
                self._active_target = None
                logger.error(
                    "Model cache cleanup thread start failed for %s: "
                    "Cache cleanup QThread could not start: %s",
                    request.target.repo_id,
                    error,
                )
                self.terminal.emit(
                    False,
                    "Model cleanup could not start. Check the application log "
                    "and try again.",
                )
            else:
                self._inspection_thread = None
                diagnostic = f"Model inspection QThread could not start: {error}"
                logger.error(
                    "Model status inspection thread start failed for %s: %s",
                    request.model_name,
                    diagnostic,
                )
                self.inspection_finished.emit(
                    ModelStatusInspectionResult.unavailable(
                        request,
                        "Model status could not be checked. Try again.",
                        diagnostic_message=diagnostic,
                    )
                )
            return False
        return True

    def _on_cleanup_thread_finished(self) -> None:
        thread = self._cleanup_thread
        if thread is None or self.sender() is not thread:
            return
        self._cleanup_thread = None
        # A direct slot can inspect the cache or start a different removal.
        self._active_target = None
        result = thread.result
        if not isinstance(result, ModelCacheCleanupResult):
            result = ModelCacheCleanupResult(
                request=thread.request,
                errors=("Cache cleanup worker stopped without a result.",),
            )
        self.cache_cleanup_finished.emit(result)
        self.terminal.emit(result.ok, result.public_message)

    def _on_inspection_thread_finished(self) -> None:
        thread = self._inspection_thread
        if thread is None or self.sender() is not thread:
            return
        result = thread.result
        if not isinstance(result, ModelStatusInspectionResult):
            result = ModelStatusInspectionResult.unavailable(
                thread.request,
                "Model status could not be checked. Try again.",
                diagnostic_message="Model status worker stopped without a result.",
            )
        # Direct Qt slots may replace the queued request or shut down during delivery.
        try:
            self.inspection_finished.emit(result)
        finally:
            self._inspection_thread = None

        queued = self._queued_inspection_request
        self._queued_inspection_request = None
        if queued is not None and not self._shutdown_requested:
            self._start_worker(queued)

    def _publish_download_outcome(self, outcome: ModelDownloadOutcome) -> None:
        self._active_target = None
        if outcome.ok:
            self.finished.emit(outcome)
        else:
            self.failed.emit(outcome)
        self.terminal.emit(outcome.ok, outcome.message)
