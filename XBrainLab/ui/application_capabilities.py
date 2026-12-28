"""UI helpers for reading backend ApplicationService capabilities."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, Protocol, TypeVar, cast
from weakref import ReferenceType, ref

from PyQt6.QtCore import QCoreApplication, QThread

from XBrainLab.backend.application.capabilities import CommandCapability
from XBrainLab.backend.application.commands import (
    Command,
    CommandName,
    QueryStateCommand,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.results import CommandResult
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.async_command_runner import (
    QtApplicationCommandRunner,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionOutcome,
    prepare_interaction_command_callbacks,
)

if TYPE_CHECKING:
    from XBrainLab.backend.application.dataset_split_preview import (
        DatasetSplitContextPublication,
        DatasetSplitContextRequest,
        DatasetSplitPreviewPublication,
        DatasetSplitPreviewRequest,
    )
    from XBrainLab.backend.application.epoch_context import EpochDialogContext
    from XBrainLab.backend.application.evaluation_render import (
        EvaluationRenderPublication,
        EvaluationRenderRequest,
    )
    from XBrainLab.backend.application.owned_work import OwnedOperationSnapshot
    from XBrainLab.backend.application.preprocess_render import (
        PreprocessRenderPublication,
        PreprocessRenderRequest,
    )
    from XBrainLab.backend.application.resource_guard import (
        TrainingResourcePreviewRequest,
    )
    from XBrainLab.backend.application.saliency_render import (
        SaliencyRenderPublication,
        SaliencyRenderRequest,
    )
    from XBrainLab.backend.application.service import ApplicationService
    from XBrainLab.backend.application.state import PreparedCommandBoundary
    from XBrainLab.backend.application.training_recommendation import (
        TrainingRecommendation,
    )
    from XBrainLab.backend.application.training_resource_preview_coordinator import (
        TrainingResourcePreviewTicket,
    )
    from XBrainLab.ui.main_window import MainWindow

CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE = (
    "XBrainLab could not safely complete this action from the current window "
    "state. Refresh the workflow and try again."
)
TRAINING_PROGRESS_UPDATED_EVENT = "training_updated"
_PYTHON_OWNED_COMMAND_THREADS: dict[CommandName, str] = {
    CommandName.PREPROCESS: "XBrainLab-preprocess",
    CommandName.TRAIN: "XBrainLab-training-start",
}


class ControllerCompatibilityUnavailableError(RuntimeError):
    """Raised when an application review context cannot be resolved safely."""


class _PublicationReader(Protocol):
    def get_view_publication(self) -> ApplicationViewPublication:
        """Return one committed state/capability publication."""
        ...


class _OperationPort(Protocol):
    """Every scheduled command and render can be released before completion."""

    def cancel_owned_operation(self, operation_id: str) -> bool: ...

    def fail_owned_operation(
        self, operation_id: str, *, message: str
    ) -> OwnedOperationSnapshot: ...


class EvaluationQueryPort(_PublicationReader, _OperationPort, Protocol):
    """Narrow read port used by the Evaluation panel."""

    def begin_evaluation_render(
        self,
        request: EvaluationRenderRequest,
    ) -> OwnedOperationSnapshot:
        """Reserve backend ownership for one exact Evaluation request."""
        ...

    def run_evaluation_render(
        self,
        operation_id: str,
        request: EvaluationRenderRequest,
    ) -> EvaluationRenderPublication:
        """Run the request using its unified backend operation identity."""
        ...


class ApplicationCommandPort(_OperationPort, Protocol):
    """Dispatch commands and own asynchronous work before scheduling."""

    def begin_owned_operation(self, command: Command) -> OwnedOperationSnapshot: ...

    def get_owned_operation(self, operation_id: str) -> OwnedOperationSnapshot: ...

    def execute(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
        operation_id: str | None = None,
    ) -> CommandResult:
        """Execute one generation-bound command through ApplicationService."""
        ...


class ApplicationPublicationSubscriptionPort(Protocol):
    """Narrow subscription port for revisioned application publications."""

    def subscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        """Subscribe to the typed application publication event."""
        ...

    def unsubscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        """Unsubscribe from the typed application publication event."""
        ...


class ApplicationViewPublicationPort(
    _PublicationReader,
    ApplicationPublicationSubscriptionPort,
    Protocol,
):
    """Narrow query/subscription port for committed application publications."""


class TrainingQueryPort(_PublicationReader, Protocol):
    """Narrow detached query port used by the Training panel."""

    def query_training_history(
        self,
        *,
        expected_publication_generation: int,
    ) -> CommandResult:
        """Return detached Training history bound to one publication."""
        ...

    def query_training_state(
        self,
        *,
        expected_publication_generation: int | None = None,
    ) -> CommandResult:
        """Return detached Training configuration state."""
        ...

    def get_training_model_signal_context(self) -> dict[str, Any] | None:
        """Return detached epoch metadata used for model admission."""
        ...

    def get_training_recommendation(
        self,
        *,
        expected_publication_generation: int | None = None,
        prospective_model_name: str | None = None,
        prospective_model_params: dict[str, Any] | None = None,
        prospective_device: str | None = None,
    ) -> TrainingRecommendation:
        """Return the backend-owned starting point for Training Setting."""
        ...

    def begin_training_resource_preview(
        self,
        request: TrainingResourcePreviewRequest,
    ) -> TrainingResourcePreviewTicket:
        """Submit one advisory estimate without transferring worker ownership."""
        ...

    def begin_training_resource_preview_shutdown(self) -> None:
        """Fence new preview work when a standalone panel closes."""
        ...

    def get_dataset_split_context(
        self, request: DatasetSplitContextRequest
    ) -> DatasetSplitContextPublication: ...

    def get_dataset_split_preview(
        self, request: DatasetSplitPreviewRequest
    ) -> DatasetSplitPreviewPublication: ...

    def cancel_dataset_split_preview(self, request_id: str) -> bool: ...


class VisualizationQueryPort(_PublicationReader, _OperationPort, Protocol):
    """Narrow read port used by the Visualization panel."""

    def begin_saliency_render(
        self,
        request: SaliencyRenderRequest,
    ) -> OwnedOperationSnapshot:
        """Reserve unified ownership for one native saliency render."""
        ...

    def prepare_saliency_render_variants(
        self,
        operation_id: str,
        request: SaliencyRenderRequest,
        *,
        include_normalized: bool,
    ) -> tuple[SaliencyRenderPublication, SaliencyRenderPublication | None]:
        """Prepare raw/normalized data within one owned render lifecycle."""
        ...

    def finish_saliency_render(
        self,
        operation_id: str,
        phase: str,
        *,
        message: str = "",
    ) -> None:
        """Finish ownership after a generation-bound native terminal."""
        ...

    def enter_saliency_render_commit(self, operation_id: str) -> bool:
        """Atomically admit a generation-bound native canvas commit."""
        ...


@dataclass(frozen=True)
class CommandReviewContext:
    """One command capability and the publication generation it came from."""

    capability: CommandCapability
    publication_generation: int


_P = ParamSpec("_P")
_R = TypeVar("_R")
_Port = TypeVar("_Port")


def _service_call(
    select: Callable[[ApplicationService], Callable[_P, _R]],
) -> Callable[Concatenate[ApplicationUiRuntime, _P], _R]:
    """Resolve the current service at invocation, even for saved preview callbacks."""

    def invoke(
        runtime: ApplicationUiRuntime, /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        return select(runtime._service())(*args, **kwargs)

    return invoke


@dataclass(frozen=True)
class ApplicationUiRuntime:
    """Production adapter from a genuine Study to ApplicationService."""

    study: Study
    desktop_host_ref: ReferenceType[MainWindow] | None = None

    @classmethod
    def for_study(
        cls, study: object, host: MainWindow | None = None
    ) -> ApplicationUiRuntime | None:
        """Bind once at construction, without starting a backend service."""
        if not issubclass(type(study), Study):
            return None
        return cls(cast(Study, study), ref(host) if host is not None else None)

    @property
    def training_progress(self) -> ApplicationPublicationSubscriptionPort:
        return _StudyTrainingTransientUiPort(self.study)

    @property
    def deferred(self) -> bool:
        host = self._desktop_host()
        return (
            host is not None
            and host._defer_initial_application_runtime
            and self.existing_service() is None
        )

    def _desktop_host(self) -> MainWindow | None:
        return self.desktop_host_ref() if self.desktop_host_ref is not None else None

    def existing_service(self) -> ApplicationService | None:
        from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
            get_initialized_application_service,
        )

        return get_initialized_application_service(self.study)

    def _service(self) -> ApplicationService:
        host = self._desktop_host()
        if host is not None:
            renderer = host._ensure_application_publication_renderer()
            if renderer is not None:
                return renderer.service
            if host._closing_in_progress:
                service = self.existing_service()
                if service is not None:
                    return service
                raise RuntimeError(
                    "Application runtime is unavailable while the desktop is closing."
                )
        from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
            get_application_service,
        )

        return get_application_service(self.study)

    get_view_publication = _service_call(lambda service: service.get_view_publication)
    execute = _service_call(lambda service: service.execute)
    begin_owned_operation = _service_call(lambda service: service.begin_owned_operation)
    cancel_owned_operation = _service_call(
        lambda service: service.cancel_owned_operation
    )
    get_owned_operation = _service_call(lambda service: service.get_owned_operation)
    get_active_owned_operation = _service_call(
        lambda service: service.get_active_owned_operation
    )
    fail_owned_operation = _service_call(lambda service: service.fail_owned_operation)
    get_interpretation_review = _service_call(
        lambda service: service.get_interpretation_review
    )
    get_epoch_dialog_context = _service_call(
        lambda service: service.get_epoch_dialog_context
    )
    get_training_model_signal_context = _service_call(
        lambda service: service.get_training_model_signal_context
    )
    get_dataset_split_context = _service_call(
        lambda service: service.get_dataset_split_context
    )
    get_dataset_split_preview = _service_call(
        lambda service: service.get_dataset_split_preview
    )
    cancel_dataset_split_preview = _service_call(
        lambda service: service.cancel_dataset_split_preview
    )
    begin_saliency_render = _service_call(lambda service: service.begin_saliency_render)
    prepare_saliency_render_variants = _service_call(
        lambda service: service.prepare_saliency_render_variants
    )
    finish_saliency_render = _service_call(
        lambda service: service.finish_saliency_render
    )
    enter_saliency_render_commit = _service_call(
        lambda service: service.enter_saliency_render_commit
    )
    begin_evaluation_render = _service_call(
        lambda service: service.begin_evaluation_render
    )
    run_evaluation_render = _service_call(lambda service: service.run_evaluation_render)
    get_preprocess_render = _service_call(lambda service: service.get_preprocess_render)
    get_training_recommendation = _service_call(
        lambda service: service.get_training_recommendation
    )
    begin_training_resource_preview = _service_call(
        lambda service: service.begin_training_resource_preview
    )

    def begin_training_resource_preview_shutdown(self) -> None:
        service = self.existing_service()
        if service is not None:
            service.begin_training_resource_preview_shutdown()

    def query_training_history(
        self,
        *,
        expected_publication_generation: int,
    ) -> CommandResult:
        return self.execute(
            QueryStateCommand(query="training_history"),
            expected_publication_generation=expected_publication_generation,
        )

    def query_training_state(
        self,
        *,
        expected_publication_generation: int | None = None,
    ) -> CommandResult:
        return self.execute(
            QueryStateCommand(query="state"),
            expected_publication_generation=expected_publication_generation,
        )

    @staticmethod
    def _validate_publication_event(event_name: str) -> None:
        from XBrainLab.backend.application.view_publication import (  # noqa: PLC0415
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        )

        if event_name != APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT:
            raise ValueError("UI runtime exposes only application publications.")

    def subscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        self._validate_publication_event(event_name)
        self._service().subscribe(event_name, callback)

    def unsubscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        self._validate_publication_event(event_name)
        service = self.existing_service()
        if service is not None:
            service.unsubscribe(event_name, callback)

    def wait_for_background_tasks(self, timeout: float | None = None) -> bool:
        """Observe owned work without starting a service or binding a renderer."""
        service = self.existing_service()
        try:
            return service is None or service.wait_for_background_tasks(timeout=timeout)
        except Exception:
            logger.exception("Could not verify application background task shutdown")
            return False

    def close(self) -> bool:
        service = self.existing_service()
        if service is None:
            return True
        try:
            service.close()
            return bool(service.is_closed)
        except Exception:
            logger.exception("Could not finalize the application runtime")
            return False


@dataclass(frozen=True)
class _StudyTrainingTransientUiPort:
    """Production adapter exposing only Training's transient progress tick."""

    study: Study

    def subscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        if event_name != TRAINING_PROGRESS_UPDATED_EVENT:
            raise ValueError("Training transient port exposes only progress updates.")
        self.study.training_state_service.subscribe(event_name, callback)

    def unsubscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        if event_name != TRAINING_PROGRESS_UPDATED_EVENT:
            raise ValueError("Training transient port exposes only progress updates.")
        self.study.training_state_service.unsubscribe(event_name, callback)


def application_ui_runtime(context: Any) -> ApplicationUiRuntime | None:
    """Read only the binding supplied to this surface. Qt ancestry is unrelated."""
    runtime = getattr(context, "application_runtime", None)
    return runtime if isinstance(runtime, ApplicationUiRuntime) else None


def resolve_application_port(
    context: Any, runtime: _Port | None
) -> _Port | ApplicationUiRuntime | None:
    return runtime if runtime is not None else application_ui_runtime(context)


def has_real_application_context(context: Any) -> bool:
    """Return whether a UI context has an explicit application runtime."""
    return application_ui_runtime(context) is not None


def is_application_runtime_deferred(context: Any) -> bool:
    """Return whether first paint intentionally precedes command-runtime startup."""
    runtime = context.application_runtime
    return runtime is not None and runtime.deferred


def get_application_view_publication(
    context: Any,
    *,
    runtime: _PublicationReader | None = None,
) -> ApplicationViewPublication | None:
    """Read one full state/capability publication for an atomic UI render."""
    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return None
    try:
        publication = application_runtime.get_view_publication()
    except Exception:
        logger.error("Application publication is unavailable.", exc_info=True)
        return None
    if not isinstance(publication, ApplicationViewPublication):
        logger.error("Application runtime returned an invalid view publication.")
        return None
    if (
        isinstance(publication.generation, bool)
        or not isinstance(publication.generation, int)
        or publication.generation < 1
        or isinstance(publication.revision, bool)
        or not isinstance(publication.revision, int)
        or publication.revision < 1
    ):
        logger.error("Application runtime returned an invalid publication identity.")
        return None
    return publication


def published_capability(
    publication: ApplicationViewPublication | None,
    command_name: CommandName | str,
) -> CommandCapability | None:
    """Read a single published decision without falling back to a newer generation."""
    if publication is None:
        return None
    try:
        capability = publication.effective_capabilities.get(command_name)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return capability if isinstance(capability, CommandCapability) else None


def get_command_capability(
    context: Any,
    command_name: CommandName | str,
    *,
    runtime: _PublicationReader | None = None,
) -> CommandCapability | None:
    """Read one command capability from the shared ApplicationService policy."""
    publication = get_application_view_publication(context, runtime=runtime)
    return published_capability(publication, command_name)


def get_command_review_context(
    context: Any,
    command_name: CommandName | str,
    *,
    runtime: _PublicationReader | None = None,
) -> CommandReviewContext | None:
    """Bind a reviewed command capability to one immutable publication."""
    publication = get_application_view_publication(context, runtime=runtime)
    capability = published_capability(publication, command_name)
    if publication is None or capability is None:
        return None
    return CommandReviewContext(
        capability=capability,
        publication_generation=publication.generation,
    )


def get_epoch_dialog_context(
    context: Any,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> EpochDialogContext:
    """Read one typed, detached epoch-dialog context through ApplicationService."""
    from XBrainLab.backend.application.epoch_context import (  # noqa: PLC0415
        EpochDialogContext,
    )

    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return EpochDialogContext.unavailable()
    try:
        dialog_context = application_runtime.get_epoch_dialog_context()
    except Exception:
        logger.error("Failed to read detached epoch dialog context.", exc_info=True)
        return EpochDialogContext.unavailable()
    if not isinstance(dialog_context, EpochDialogContext):
        logger.error("Application runtime returned an invalid epoch dialog context.")
        return EpochDialogContext.unavailable()
    return dialog_context


def get_training_model_signal_context(
    context: Any,
    *,
    runtime: TrainingQueryPort | None = None,
) -> dict[str, Any] | None:
    """Read detached model-admission metadata through ApplicationService."""
    query_port = resolve_application_port(context, runtime)
    if query_port is None:
        return None
    try:
        value = query_port.get_training_model_signal_context()
    except Exception:
        logger.error("Failed to read model signal context.", exc_info=True)
        return None
    return dict(value) if isinstance(value, dict) else None


def begin_render_operation(
    begin: Callable[[_R], OwnedOperationSnapshot],
    request: _R,
) -> str | None:
    """Require backend ownership before starting either panel's background work."""
    try:
        snapshot = begin(request)
    except PreconditionError:
        return None
    return _operation_id(snapshot)


def get_preprocess_render_publication(
    context: Any,
    request: PreprocessRenderRequest,
) -> PreprocessRenderPublication | None:
    """Read one bounded detached signal payload through ApplicationService."""
    from XBrainLab.backend.application.preprocess_render import (  # noqa: PLC0415
        PreprocessRenderPublication,
        PreprocessRenderRequest,
    )

    if not isinstance(request, PreprocessRenderRequest):
        raise TypeError("request must be a PreprocessRenderRequest")
    application_runtime = application_ui_runtime(context)
    if application_runtime is None:
        return None
    publication = application_runtime.get_preprocess_render(request)
    if not isinstance(publication, PreprocessRenderPublication):
        raise TypeError("Application runtime returned an invalid Preprocess render")
    return publication


def blocked_reason(capability: CommandCapability | None, fallback: str) -> str:
    """Format a capability block reason for UI warnings/tooltips."""
    if capability is None:
        return fallback
    if capability.reasons:
        return "\n".join(capability.reasons)
    return fallback


def is_read_contention(result: CommandResult | None) -> bool:
    """A read missed the Study lock, not a policy block on active work."""
    return (
        result is not None
        and result.failed
        and result.recoverable
        and result.diagnostics.get("application_busy") is True
        and result.diagnostics.get("state_preserved") is True
        and not result.diagnostics.get("code")
    )


def is_stale_publication_result(result: Any) -> bool:
    """Return whether a command was rejected before its handler for stale review."""
    diagnostics = getattr(result, "diagnostics", None)
    return (
        isinstance(diagnostics, dict) and diagnostics.get("stale_publication") is True
    )


def cancel_application_operation(
    context: Any,
    operation_id: str,
    *,
    runtime: _OperationPort | None = None,
) -> bool:
    """Cancel one backend-owned operation without entering the command lock."""
    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return False
    try:
        return application_runtime.cancel_owned_operation(operation_id)
    except Exception:
        logger.exception("Could not cancel application operation %s", operation_id)
        return False


def fail_application_operation(
    context: Any,
    operation_id: str,
    *,
    message: str,
    runtime: _OperationPort | None = None,
) -> bool:
    """Terminate ownership when a UI worker could not be scheduled."""
    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return False
    try:
        application_runtime.fail_owned_operation(operation_id, message=message)
    except Exception:
        logger.exception("Could not fail application operation %s", operation_id)
        return False
    return True


def get_application_operation(
    context: Any,
    operation_id: str,
    *,
    runtime: ApplicationCommandPort | None = None,
) -> OwnedOperationSnapshot | None:
    """Read lock-independent application progress for visible status surfaces."""
    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return None
    try:
        return application_runtime.get_owned_operation(operation_id)
    except (KeyError, RuntimeError):
        return None


def _operation_id(snapshot: object) -> str:
    operation_id = getattr(snapshot, "operation_id", None)
    if not isinstance(operation_id, str) or not operation_id:
        raise TypeError("Application runtime returned invalid operation identity")
    return operation_id


def execute_application_command(
    context: Any,
    command: Command,
    *,
    expected_publication_generation: int | None = None,
    reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
    runtime: ApplicationCommandPort | None = None,
) -> CommandResult | None:
    """Execute an ApplicationService command for real Study-backed UI paths.

    Returns ``None`` when the caller has no production or explicitly supplied
    application runtime. Product UI callers should treat that as blocked for
    state-changing commands; read-only compatibility adapters are separate.
    """
    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return None
    if reviewed_preprocess_boundary is not None:
        return application_runtime.execute(
            command,
            expected_publication_generation=expected_publication_generation,
            reviewed_preprocess_boundary=reviewed_preprocess_boundary,
        )
    if expected_publication_generation is None:
        return application_runtime.execute(command)
    return application_runtime.execute(
        command, expected_publication_generation=expected_publication_generation
    )


def execute_application_command_async(
    context: Any,
    command: Command,
    *,
    on_result: Callable[[CommandResult], InteractionOutcome | None],
    on_error: Callable[[tuple], None] | None = None,
    busy_target: Any | None = None,
    allow_during_shutdown: bool = False,
    expected_publication_generation: int | None = None,
    runtime: ApplicationCommandPort | None = None,
    on_operation_started: Callable[[str], None] | None = None,
) -> bool:
    """Execute an ApplicationService command outside the GUI thread.

    The backend command still runs through the same ApplicationService contract,
    but expensive work is offloaded from the GUI thread. Native-heavy preprocess
    and training-admission commands use a Python-owned thread; other commands
    retain the Qt worker pool.
    Result handling and UI refresh are delivered through Qt signals on the receiver
    thread.

    Returns ``False`` when no application runtime is available so callers can show
    an explicit blocked state or use an intentional read-only compatibility adapter.
    """
    application = QCoreApplication.instance()
    if application is None or QThread.currentThread() != application.thread():
        logger.error(
            "Async UI command %s must be dispatched from the GUI thread.",
            command.name,
        )
        return False

    application_runtime = resolve_application_port(context, runtime)
    if application_runtime is None:
        return False

    try:
        operation_id = _operation_id(application_runtime.begin_owned_operation(command))
    except PreconditionError:
        return False
    except Exception:
        logger.exception("Could not allocate async application operation")
        return False

    completion_callbacks = None
    try:
        completion_callbacks = prepare_interaction_command_callbacks(
            context=context,
            command_name=command.name.value,
            on_result=on_result,
            on_error=on_error,
        )
        if on_operation_started is not None:
            # Expose the identity before the scheduler may block or run the worker.
            on_operation_started(operation_id)
        started = QtApplicationCommandRunner(
            context=context,
            command=command,
            execute=lambda: application_runtime.execute(
                command,
                expected_publication_generation=expected_publication_generation,
                operation_id=operation_id,
            ),
            on_result=completion_callbacks.on_result,
            on_error=completion_callbacks.on_error,
            on_finished=completion_callbacks.on_finished,
            busy_target=busy_target,
            allow_during_shutdown=allow_during_shutdown,
            python_thread_name=_PYTHON_OWNED_COMMAND_THREADS.get(command.name),
        ).start()
    except Exception:
        logger.exception("Could not schedule async application command")
        started = False
    if not started:
        fail_application_operation(
            context,
            operation_id,
            runtime=application_runtime,
            message="The interface worker could not be scheduled.",
        )
    if completion_callbacks is not None:
        completion_callbacks.mark_started(started)
    return started
