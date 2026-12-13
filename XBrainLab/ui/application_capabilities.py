"""UI helpers for reading backend ApplicationService capabilities."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from inspect import getattr_static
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
from XBrainLab.backend.application.owned_work import OwnedWorkKind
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
        DatasetSplitContext,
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
    from XBrainLab.backend.application.view_publication import (
        InterpretationReviewIdentity,
    )
    from XBrainLab.backend.splitting.specification import DatasetSplitSpecification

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


class DatasetSplitQueryPort(Protocol):
    """Narrow detached read/cancellation port used by dataset splitting."""

    def get_dataset_split_context(
        self,
        request: DatasetSplitContextRequest,
    ) -> DatasetSplitContextPublication:
        """Return detached split choices for one application generation."""
        ...

    def get_dataset_split_preview(
        self,
        request: DatasetSplitPreviewRequest,
    ) -> DatasetSplitPreviewPublication:
        """Return detached speculative split rows."""
        ...

    def cancel_dataset_split_preview(self, request_id: str) -> bool:
        """Cancel one application-owned speculative preview."""
        ...


class _PublicationReader(Protocol):
    def get_view_publication(self) -> ApplicationViewPublication:
        """Return one committed state/capability publication."""
        ...


class EvaluationQueryPort(_PublicationReader, Protocol):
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


class ApplicationCommandPort(Protocol):
    """Narrow command dispatch port for desktop panels."""

    def execute(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
    ) -> CommandResult:
        """Execute one generation-bound command through ApplicationService."""
        ...


class PreprocessQueryPort(_PublicationReader, Protocol):
    """Narrow detached read port used by the Preprocess panel."""

    def get_preprocess_render(
        self,
        request: PreprocessRenderRequest,
    ) -> PreprocessRenderPublication:
        """Return one bounded detached signal publication."""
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

    def training_resource_preview_background_work_snapshot(
        self,
    ) -> dict[str, int | bool]:
        """Return exact backend-owned preview worker counts."""
        ...

    def begin_training_resource_preview_shutdown(self) -> None:
        """Fence new preview work during a desktop close attempt."""
        ...

    def cancel_training_resource_preview_shutdown(self) -> bool:
        """Reopen preview admission after a cancelled close attempt."""
        ...


class TrainingTransientProgressPort(Protocol):
    """Notification-only port for non-authoritative live Training progress."""

    def subscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        """Subscribe to the sole transient progress event."""
        ...

    def unsubscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        """Unsubscribe from the sole transient progress event."""
        ...


class VisualizationQueryPort(_PublicationReader, Protocol):
    """Narrow read port used by the Visualization panel."""

    def get_saliency_render(
        self,
        request: SaliencyRenderRequest,
    ) -> SaliencyRenderPublication:
        """Return one detached saliency render publication."""
        ...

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


@dataclass(frozen=True)
class DatasetSplitDialogBinding:
    """Detached context and application callbacks required by the split dialog."""

    split_context: DatasetSplitContext
    publication_generation: int
    preview_provider: Callable[
        [DatasetSplitPreviewRequest],
        DatasetSplitPreviewPublication,
    ]
    preview_canceller: Callable[[str], bool]
    initial_specification: DatasetSplitSpecification | None = None


class ApplicationUiRuntime(
    DatasetSplitQueryPort,
    EvaluationQueryPort,
    PreprocessQueryPort,
    TrainingQueryPort,
    ApplicationViewPublicationPort,
    VisualizationQueryPort,
    Protocol,
):
    """Application command boundary used by UI capability helpers."""

    def execute(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
        operation_id: str | None = None,
    ) -> CommandResult:
        """Execute a command, optionally bound to scheduled operation identity."""
        ...

    def begin_owned_operation(self, command: Command) -> OwnedOperationSnapshot:
        """Allocate identity before asynchronous product work is scheduled."""
        ...

    def cancel_owned_operation(self, operation_id: str) -> bool:
        """Request cooperative cancellation without waiting for command admission."""
        ...

    def get_owned_operation(self, operation_id: str) -> OwnedOperationSnapshot:
        """Return immutable progress for one scheduled operation."""
        ...

    def get_active_owned_operation(
        self,
        kind: OwnedWorkKind,
    ) -> OwnedOperationSnapshot | None:
        """Return the oldest active operation of one product work kind."""
        ...

    def fail_owned_operation(
        self,
        operation_id: str,
        *,
        message: str,
    ) -> OwnedOperationSnapshot:
        """Terminate identity when its UI worker could not be scheduled."""
        ...

    def get_interpretation_review(
        self,
        *,
        expected_identity: InterpretationReviewIdentity | None = None,
    ) -> dict[str, Any]:
        """Return the exact pending Data Import review payload."""
        ...

    def get_epoch_dialog_context(self) -> EpochDialogContext:
        """Return one detached epoch setup bound to application truth."""
        ...

    def request_shutdown_fence(self) -> None:
        """Close command admission before application shutdown."""
        ...

    def release_shutdown_fence(self) -> bool:
        """Reopen command admission after a cancelled shutdown."""
        ...

    def wait_for_background_tasks(self, timeout: float | None = None) -> bool:
        """Wait for application-owned background work at lifecycle boundaries."""
        ...

    def close(self) -> bool:
        """Release the initialized application runtime after workers are idle."""
        ...


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _service_call(
    select: Callable[[ApplicationService], Callable[_P, _R]],
) -> Callable[Concatenate[_StudyApplicationUiRuntime, _P], _R]:
    """Resolve the current service at invocation, even for saved preview callbacks."""

    def invoke(
        runtime: _StudyApplicationUiRuntime, /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        return select(runtime._service())(*args, **kwargs)

    return invoke


@dataclass(frozen=True)
class _StudyApplicationUiRuntime:
    """Production adapter from a genuine Study to ApplicationService."""

    study: Study
    desktop_host_ref: ReferenceType[Any] | None = None

    def _service(self) -> ApplicationService:
        host = self.desktop_host_ref() if self.desktop_host_ref is not None else None
        ensure_renderer = getattr(
            host,
            "_ensure_application_publication_renderer",
            None,
        )
        if callable(ensure_renderer):
            renderer = ensure_renderer()
            service = getattr(renderer, "service", None)
            if service is not None:
                return service
        if bool(getattr(host, "_closing_in_progress", False)):
            from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
                get_initialized_application_service,
            )

            service = get_initialized_application_service(self.study)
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
    get_saliency_render = _service_call(lambda service: service.get_saliency_render)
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
    training_resource_preview_background_work_snapshot = _service_call(
        lambda service: service.training_resource_preview_background_work_snapshot
    )
    begin_training_resource_preview_shutdown = _service_call(
        lambda service: service.begin_training_resource_preview_shutdown
    )
    cancel_training_resource_preview_shutdown = _service_call(
        lambda service: service.cancel_training_resource_preview_shutdown
    )
    request_shutdown_fence = _service_call(
        lambda service: service.request_shutdown_fence
    )
    release_shutdown_fence = _service_call(
        lambda service: service.release_shutdown_fence
    )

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

    def subscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        from XBrainLab.backend.application.view_publication import (  # noqa: PLC0415
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        )

        if event_name != APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT:
            raise ValueError("UI runtime exposes only application publications.")
        host = self.desktop_host_ref() if self.desktop_host_ref is not None else None
        defer_subscription = getattr(
            host,
            "_defer_application_runtime_subscription",
            None,
        )
        if callable(defer_subscription) and defer_subscription(event_name, callback):
            return
        self._service().subscribe(event_name, callback)

    def unsubscribe(self, event_name: str, callback: Callable[..., Any]) -> None:
        from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
            get_initialized_application_service,
        )
        from XBrainLab.backend.application.view_publication import (  # noqa: PLC0415
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
        )

        if event_name != APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT:
            raise ValueError("UI runtime exposes only application publications.")
        host = self.desktop_host_ref() if self.desktop_host_ref is not None else None
        cancel_deferred = getattr(
            host,
            "_cancel_deferred_application_runtime_subscription",
            None,
        )
        if callable(cancel_deferred) and cancel_deferred(event_name, callback):
            return
        service = get_initialized_application_service(self.study)
        if service is not None:
            service.unsubscribe(event_name, callback)

    def wait_for_background_tasks(self, timeout: float | None = None) -> bool:
        host = self.desktop_host_ref() if self.desktop_host_ref is not None else None
        if bool(getattr(host, "_closing_in_progress", False)):
            from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
                get_initialized_application_service,
            )

            service = get_initialized_application_service(self.study)
            if service is None:
                return True
            return service.wait_for_background_tasks(timeout=timeout)
        return self._service().wait_for_background_tasks(timeout=timeout)

    def close(self) -> bool:
        from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
            get_initialized_application_service,
        )

        service = get_initialized_application_service(self.study)
        if service is None:
            return True
        service.close()
        return bool(service.is_closed)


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


def _declared_context_attribute(context: Any, name: str) -> Any | None:
    """Read only attributes genuinely declared by a context or its type.

    Dynamic proxies such as ``MagicMock`` manufacture arbitrary attributes and
    parent chains on access. Treating those values as product ownership can
    loop forever or silently bind the wrong runtime.
    """
    if context is None:
        return None
    try:
        getattr_static(context, name)
    except AttributeError:
        return None
    try:
        return getattr(context, name)
    except Exception:
        return None


def _declared_parent(context: Any) -> Any | None:
    parent = _declared_context_attribute(context, "parent")
    if not callable(parent):
        return None
    try:
        return parent()
    except Exception:
        return None


def _context_owners(context: Any) -> Iterator[Any]:
    """Visit each widget and its declared desktop before climbing to its parent."""
    visited: set[int] = set()
    while context is not None and id(context) not in visited:
        visited.add(id(context))
        yield context
        main_window = _declared_context_attribute(context, "main_window")
        if main_window is not None:
            yield main_window
        context = _declared_parent(context)


def find_study(context: Any) -> Any | None:
    """Find the nearest Study object from a widget/panel/manager context."""
    for owner in _context_owners(context):
        study = _declared_context_attribute(owner, "study")
        if study is not None:
            return study
    return None


def application_ui_runtime(context: Any) -> ApplicationUiRuntime | None:
    """Resolve the production UI runtime from a genuine Study context."""
    study = find_study(context)
    if not issubclass(type(study), Study):
        return None
    desktop_host = _find_desktop_runtime_host(context)
    return _StudyApplicationUiRuntime(
        cast(Study, study),
        ref(desktop_host) if desktop_host is not None else None,
    )


def _find_desktop_runtime_host(context: Any) -> Any | None:
    """Find the MainWindow-like owner that binds visible publication delivery."""
    for owner in _context_owners(context):
        if callable(
            getattr_static(owner, "_ensure_application_publication_renderer", None)
        ):
            return owner
    return None


def training_transient_ui_port(
    context: Any,
) -> TrainingTransientProgressPort | None:
    """Resolve the notification-only Training progress adapter."""
    study = find_study(context)
    if not issubclass(type(study), Study):
        return None
    return _StudyTrainingTransientUiPort(cast(Study, study))


def _resolve_application_ui_runtime(
    context: Any,
    runtime: ApplicationUiRuntime | None,
) -> ApplicationUiRuntime | None:
    return runtime if runtime is not None else application_ui_runtime(context)


def has_real_application_context(
    context: Any,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Return whether a UI context has an explicit application runtime."""
    return _resolve_application_ui_runtime(context, runtime) is not None


def is_application_runtime_deferred(context: Any) -> bool:
    """Return whether first paint intentionally precedes command-runtime startup."""
    study = find_study(context)
    if not issubclass(type(study), Study):
        return False
    main_window = getattr(context, "main_window", None)
    host = main_window if main_window is not None else context
    return bool(
        getattr(host, "_defer_initial_application_runtime", False)
        and not application_runtime_initialized(context)
    )


def application_runtime_initialized(context: Any) -> bool:
    """Read command-runtime readiness without constructing the service."""
    study = find_study(context)
    if not issubclass(type(study), Study):
        return False
    from XBrainLab.backend.application.runtime import (  # noqa: PLC0415
        application_service_initialized,
    )

    return application_service_initialized(cast(Study, study))


def get_application_view_publication(
    context: Any,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> ApplicationViewPublication | None:
    """Read one full state/capability publication for an atomic UI render."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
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
    runtime: ApplicationUiRuntime | None = None,
) -> CommandCapability | None:
    """Read one command capability from the shared ApplicationService policy."""
    publication = get_application_view_publication(context, runtime=runtime)
    return published_capability(publication, command_name)


def get_command_review_context(
    context: Any,
    command_name: CommandName | str,
    *,
    runtime: ApplicationUiRuntime | None = None,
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


def get_interpretation_review(
    context: Any,
    *,
    expected_identity: InterpretationReviewIdentity | None = None,
    runtime: ApplicationUiRuntime | None = None,
) -> dict[str, Any]:
    """Return the current review through the production ApplicationService."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        raise ControllerCompatibilityUnavailableError(
            CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
        )
    return application_runtime.get_interpretation_review(
        expected_identity=expected_identity,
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

    application_runtime = _resolve_application_ui_runtime(context, runtime)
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
    query_port = runtime if runtime is not None else application_ui_runtime(context)
    if query_port is None:
        return None
    try:
        value = query_port.get_training_model_signal_context()
    except Exception:
        logger.error("Failed to read model signal context.", exc_info=True)
        return None
    return dict(value) if isinstance(value, dict) else None


def begin_saliency_render_operation(
    context: Any,
    request: SaliencyRenderRequest,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> OwnedOperationSnapshot | None:
    """Allocate a backend RENDER operation before scheduling publication work."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return None
    try:
        snapshot = application_runtime.begin_saliency_render(request)
    except PreconditionError:
        return None
    operation_id = getattr(snapshot, "operation_id", None)
    if not isinstance(operation_id, str) or not operation_id:
        raise TypeError("Application runtime returned invalid saliency ownership")
    return snapshot


def prepare_saliency_render_variants_operation(
    context: Any,
    operation_id: str,
    request: SaliencyRenderRequest,
    *,
    include_normalized: bool,
    runtime: ApplicationUiRuntime | None = None,
) -> tuple[SaliencyRenderPublication, SaliencyRenderPublication | None] | None:
    """Prepare raw/normalized saliency DTOs inside one owned lifecycle."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return None
    return application_runtime.prepare_saliency_render_variants(
        operation_id,
        request,
        include_normalized=include_normalized,
    )


def finish_saliency_render_operation(
    context: Any,
    operation_id: str,
    phase: str,
    *,
    message: str = "",
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Commit the native renderer's exact terminal outcome."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return False
    application_runtime.finish_saliency_render(
        operation_id,
        phase,
        message=message,
    )
    return True


def enter_saliency_render_commit_operation(
    context: Any,
    operation_id: str,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Atomically admit one native canvas replacement."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return False
    return bool(application_runtime.enter_saliency_render_commit(operation_id))


def begin_evaluation_render_operation(
    context: Any,
    request: EvaluationRenderRequest,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> OwnedOperationSnapshot | None:
    """Allocate unified backend ownership before scheduling Evaluation work."""
    from XBrainLab.backend.application.evaluation_render import (  # noqa: PLC0415
        EvaluationRenderRequest,
    )

    if not isinstance(request, EvaluationRenderRequest):
        raise TypeError("request must be an EvaluationRenderRequest")
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    begin = getattr(application_runtime, "begin_evaluation_render", None)
    if not callable(begin):
        return None
    try:
        snapshot = begin(request)
    except PreconditionError:
        return None
    operation_id = getattr(snapshot, "operation_id", None)
    if not isinstance(operation_id, str) or not operation_id:
        raise TypeError("Application runtime returned invalid Evaluation ownership")
    return cast("OwnedOperationSnapshot", snapshot)


def run_evaluation_render_operation(
    context: Any,
    operation_id: str,
    request: EvaluationRenderRequest,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> EvaluationRenderPublication | None:
    """Execute one Evaluation request inside its backend-owned lifecycle."""
    from XBrainLab.backend.application.evaluation_render import (  # noqa: PLC0415
        EvaluationRenderPublication,
        EvaluationRenderRequest,
    )

    if not isinstance(request, EvaluationRenderRequest):
        raise TypeError("request must be an EvaluationRenderRequest")
    normalized_operation_id = str(operation_id or "").strip()
    if not normalized_operation_id:
        raise ValueError("operation_id must be non-empty")
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    runner = getattr(application_runtime, "run_evaluation_render", None)
    if not callable(runner):
        return None
    publication = runner(normalized_operation_id, request)
    if not isinstance(publication, EvaluationRenderPublication):
        raise TypeError("Application runtime returned an invalid Evaluation render")
    return publication


def get_preprocess_render_publication(
    context: Any,
    request: PreprocessRenderRequest,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> PreprocessRenderPublication | None:
    """Read one bounded detached signal payload through ApplicationService."""
    from XBrainLab.backend.application.preprocess_render import (  # noqa: PLC0415
        PreprocessRenderPublication,
        PreprocessRenderRequest,
    )

    if not isinstance(request, PreprocessRenderRequest):
        raise TypeError("request must be a PreprocessRenderRequest")
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return None
    publication = application_runtime.get_preprocess_render(request)
    if not isinstance(publication, PreprocessRenderPublication):
        raise TypeError("Application runtime returned an invalid Preprocess render")
    return publication


def get_dataset_split_dialog_binding(
    context: Any,
    *,
    publication_generation: int,
    runtime: ApplicationUiRuntime | None = None,
    initial_specification: DatasetSplitSpecification | None = None,
) -> DatasetSplitDialogBinding | None:
    """Bind detached split context and preview callbacks to one generation."""
    from XBrainLab.backend.application.dataset_split_preview import (  # noqa: PLC0415
        DatasetSplitContextPublication,
        DatasetSplitContextRequest,
    )

    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return None

    request = DatasetSplitContextRequest(
        publication_generation=publication_generation,
    )
    publication = application_runtime.get_dataset_split_context(request)
    if not isinstance(publication, DatasetSplitContextPublication):
        raise TypeError("Application runtime returned an invalid dataset split context")
    if (
        publication.request != request
        or publication.generation != publication_generation
    ):
        raise ValueError("Dataset split context does not match the reviewed generation")

    return DatasetSplitDialogBinding(
        split_context=publication.context,
        publication_generation=publication.generation,
        preview_provider=application_runtime.get_dataset_split_preview,
        preview_canceller=application_runtime.cancel_dataset_split_preview,
        initial_specification=initial_specification,
    )


def blocked_reason(capability: CommandCapability | None, fallback: str) -> str:
    """Format a capability block reason for UI warnings/tooltips."""
    if capability is None:
        return fallback
    if capability.reasons:
        return "\n".join(capability.reasons)
    return fallback


def is_stale_publication_result(result: Any) -> bool:
    """Return whether a command was rejected before its handler for stale review."""
    diagnostics = getattr(result, "diagnostics", None)
    return (
        isinstance(diagnostics, dict) and diagnostics.get("stale_publication") is True
    )


def _execute_runtime_command(
    runtime: ApplicationUiRuntime,
    command: Command,
    *,
    expected_publication_generation: int | None,
    reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
    operation_id: str | None = None,
) -> CommandResult:
    if operation_id is None:
        if reviewed_preprocess_boundary is not None:
            return runtime.execute(
                command,
                expected_publication_generation=expected_publication_generation,
                reviewed_preprocess_boundary=reviewed_preprocess_boundary,
            )
        if expected_publication_generation is None:
            return runtime.execute(command)
        return runtime.execute(
            command,
            expected_publication_generation=expected_publication_generation,
        )
    if reviewed_preprocess_boundary is None:
        return runtime.execute(
            command,
            expected_publication_generation=expected_publication_generation,
            operation_id=operation_id,
        )
    return runtime.execute(
        command,
        expected_publication_generation=expected_publication_generation,
        reviewed_preprocess_boundary=reviewed_preprocess_boundary,
        operation_id=operation_id,
    )


def cancel_application_operation(
    context: Any,
    operation_id: str,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Cancel one backend-owned operation without entering the command lock."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    canceller = getattr(application_runtime, "cancel_owned_operation", None)
    if not callable(canceller):
        return False
    try:
        return bool(canceller(operation_id))
    except Exception:
        logger.exception("Could not cancel application operation %s", operation_id)
        return False


def fail_application_operation(
    context: Any,
    operation_id: str,
    *,
    message: str,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Terminate ownership when a UI worker could not be scheduled."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    fail = getattr(application_runtime, "fail_owned_operation", None)
    if not callable(fail):
        return False
    try:
        fail(operation_id, message=message)
    except Exception:
        logger.exception("Could not fail application operation %s", operation_id)
        return False
    return True


def get_application_operation(
    context: Any,
    operation_id: str,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> OwnedOperationSnapshot | None:
    """Read lock-independent application progress for visible status surfaces."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    getter = getattr(application_runtime, "get_owned_operation", None)
    if not callable(getter):
        return None
    try:
        snapshot = getter(operation_id)
    except (KeyError, RuntimeError):
        return None
    return cast("OwnedOperationSnapshot", snapshot)


def _begin_runtime_operation(
    runtime: ApplicationUiRuntime,
    command: Command,
) -> str | None:
    """Allocate product ownership when the supplied runtime supports it."""
    begin = getattr(runtime, "begin_owned_operation", None)
    if not callable(begin):
        return None
    snapshot = begin(command)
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
    runtime: ApplicationUiRuntime | None = None,
) -> CommandResult | None:
    """Execute an ApplicationService command for real Study-backed UI paths.

    Returns ``None`` when the caller has no production or explicitly supplied
    application runtime. Product UI callers should treat that as blocked for
    state-changing commands; read-only compatibility adapters are separate.
    """
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return None
    return _execute_runtime_command(
        application_runtime,
        command,
        expected_publication_generation=expected_publication_generation,
        reviewed_preprocess_boundary=reviewed_preprocess_boundary,
    )


def request_application_shutdown_fence(
    context: Any,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Close command admission immediately without waiting for the command lock."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return False
    application_runtime.request_shutdown_fence()
    return True


def release_application_shutdown_fence(
    context: Any,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Reopen command admission immediately after a cancelled close attempt."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return False
    released = application_runtime.release_shutdown_fence()
    return released is not False


def application_background_tasks_idle(
    context: Any,
    *,
    timeout: float | None = 0.0,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Observe application-owned worker completion without blocking the GUI."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    waiter = getattr(application_runtime, "wait_for_background_tasks", None)
    if not callable(waiter):
        return True
    try:
        return bool(waiter(timeout=timeout))
    except Exception:
        logger.exception("Could not verify application background task shutdown")
        return False


def close_application_runtime(
    context: Any,
    *,
    runtime: ApplicationUiRuntime | None = None,
) -> bool:
    """Close the existing application runtime without constructing a new one."""
    application_runtime = _resolve_application_ui_runtime(context, runtime)
    closer = getattr(application_runtime, "close", None)
    if not callable(closer):
        return True
    try:
        return bool(closer())
    except Exception:
        logger.exception("Could not finalize the application runtime")
        return False


def execute_application_command_async(
    context: Any,
    command: Command,
    *,
    on_result: Callable[[CommandResult], InteractionOutcome | None],
    on_error: Callable[[tuple], None] | None = None,
    busy_target: Any | None = None,
    allow_during_shutdown: bool = False,
    expected_publication_generation: int | None = None,
    runtime: ApplicationUiRuntime | None = None,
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

    application_runtime = _resolve_application_ui_runtime(context, runtime)
    if application_runtime is None:
        return False

    try:
        operation_id = _begin_runtime_operation(application_runtime, command)
    except PreconditionError:
        return False
    except Exception:
        logger.exception("Could not allocate async application operation")
        return False

    completion_callbacks = prepare_interaction_command_callbacks(
        context=context,
        command_name=command.name.value,
        on_result=on_result,
        on_error=on_error,
    )
    if operation_id is not None and on_operation_started is not None:
        try:
            # Publish the backend-owned identity before worker scheduling.  A
            # cold Qt pool (or another slow scheduler boundary) must not leave
            # the visible product surface looking idle after the user action.
            on_operation_started(operation_id)
        except Exception:
            cancel_application_operation(
                context,
                operation_id,
                runtime=application_runtime,
            )
            logger.exception("Async operation-start callback failed")
            completion_callbacks.mark_started(False)
            return False
    started = QtApplicationCommandRunner(
        context=context,
        command=command,
        execute=lambda: _execute_runtime_command(
            application_runtime,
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
    if not started and operation_id is not None:
        fail_application_operation(
            context,
            operation_id,
            runtime=application_runtime,
            message="The interface worker could not be scheduled.",
        )
    completion_callbacks.mark_started(started)
    return started
