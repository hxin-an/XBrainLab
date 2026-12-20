"""Application service coordinating backend commands, policy, and state."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from threading import current_thread
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeGuard
from weakref import ReferenceType, ref

from XBrainLab.backend.application.saliency_state import (
    VisualizationProductPort,
)
from XBrainLab.backend.preprocessor.state import PreprocessProductPort
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.lifecycle import TrainingProductPort
from XBrainLab.backend.training.manager import (
    PostTrainingSaliencyTarget,
    current_post_training_saliency_target,
    post_training_saliency_target,
)
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingReadBoundary,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.backend.utils.public_diagnostics import (
    public_exception_message,
    safe_exception_type_name,
)
from XBrainLab.scripting.projection import check_script_recipe, project_python_script

from . import synchronous_training_lifecycle as synchronous
from .application_publication_lifecycle import ApplicationPublicationLifecycle
from .application_shutdown_lifecycle import (
    ApplicationShutdownLifecycleCoordinator,
)
from .bids_montage_coordinator import BidsMontagePreparationCoordinator
from .bids_montage_preparation import MontagePreparationSnapshot
from .capabilities import (
    CapabilityPolicy,
    active_work_blocker,
)
from .command_gate import (
    CommandAccess,
    command_access,
    ensure_command_allowed,
    validated_command_name,
)
from .commands import (
    ApplyInterpretationCommand,
    ApplyMontageCommand,
    ClearDatasetsCommand,
    ClearTrainingHistoryCommand,
    Command,
    CommandName,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    DiscardTrainingPreparationCommand,
    EvaluateCommand,
    NewSessionCommand,
    PreprocessCommand,
    QueryStateCommand,
    ReloadInterpretationRecipeCommand,
    ResetPreprocessCommand,
    ResetSessionCommand,
    ReviewInterpretationCommand,
    SaliencyCommand,
    SaveDatasetSplitCommand,
    SaveInterpretationRecipeCommand,
    StopTrainingCommand,
    TableEdit,
    TrainCommand,
    VisualizeCommand,
    command_name,
)
from .data_interpretation_discovery_preparation import (
    DiscoveryCommand,
    InterpretationDiscoveryPlan,
)
from .data_table_service import DataTableCommandService
from .dataset_split_preview import (
    DatasetSplitContextPublication,
    DatasetSplitContextRequest,
    DatasetSplitPreviewPublication,
    DatasetSplitPreviewPublisher,
    DatasetSplitPreviewRequest,
)
from .epoch_context import (
    EpochDialogContext,
)
from .errors import (
    ApplicationError,
    ConfirmationRequiredError,
    PreconditionError,
    map_exception,
)
from .evaluation_render import (
    EvaluationRenderPublication,
    EvaluationRenderPublisher,
    EvaluationRenderRequest,
)
from .evaluation_work import EvaluationWorkController
from .montage_preparation_lifecycle import MontagePreparationWork
from .owned_work import (
    OwnedOperationCancelledError,
    OwnedOperationClaimError,
    OwnedOperationSnapshot,
    OwnedWorkKind,
    OwnedWorkPhase,
    OwnedWorkRegistry,
    current_owned_operation_id,
    owned_operation_diagnostics,
    owned_work_checkpoint,
)
from .pipeline_transaction import PipelineStateTransaction
from .preprocess_preparation import (
    PreprocessMutationPlan,
    reviewed_channel_selection_matches,
    uses_prepared_preprocess,
)
from .preprocess_render import (
    PreprocessRenderPublication,
    PreprocessRenderPublisher,
    PreprocessRenderRequest,
)
from .preprocess_service import PreprocessCommandService
from .query_state_service import QueryStateCommandService
from .resource_guard import (
    TrainingResourcePreviewContext,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
)
from .results import (
    ChangedState,
    CommandResult,
    ErrorType,
    HandlerResult,
    copy_json_diagnostic_fields,
    rejected_precondition,
    unpack_handler_result,
)
from .saliency_coverage import SaliencyCoverageProjector
from .saliency_render import (
    SaliencyRenderPublication,
    SaliencyRenderPublisher,
    SaliencyRenderRequest,
)
from .saliency_render_work import SaliencyRenderWorkController
from .state import (
    ApplicationStateSnapshot,
    DatasetStateSnapshot,
    ErrorSnapshot,
    InterpretationStateSnapshot,
    PreparedCommandBoundary,
    only_montage_preparation_status_changed,
)
from .state_service import StateSnapshotService
from .training_operation_monitor import TrainingOperationMonitor
from .training_recommendation import (
    TrainingRecommendation,
    TrainingRecommendationService,
)
from .training_resource_preview_coordinator import (
    TrainingResourcePreviewCoordinator,
    TrainingResourcePreviewTicket,
)
from .training_runtime import (
    StudyTrainingRuntime,
)
from .training_snapshot import (
    model_signal_context_snapshot as build_model_signal_context_snapshot,
)
from .view_event_publisher import (
    ApplicationViewEventPublisher,
    UnobservedDeliveryPolicy,
)
from .view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewCoordinator,
    ApplicationViewPublication,
    InterpretationReviewIdentity,
    training_change_diagnostics,
    training_read_diagnostics,
)

if TYPE_CHECKING:
    from XBrainLab.backend.evaluation.results import EvaluationSummaryIdentity

    from .analysis_service import AnalysisCommandService
    from .data_interpretation_apply_preparation import InterpretationApplyPlan
    from .data_interpretation_service import DataInterpretationCommandService
    from .data_interpretation_state import ImportReplaySource
    from .dataset_generation_service import DatasetGenerationCommandService
    from .training_service import TrainingCommandService

    _Preparation = (
        InterpretationDiscoveryPlan | InterpretationApplyPlan | PreprocessMutationPlan
    )
    _PreparedCommand = (
        DiscoveryCommand
        | ApplyInterpretationCommand
        | PreprocessCommand
        | CreateEpochCommand
    )

_BUSY_MESSAGE = "Wait for the active operation to finish."
_CLOSING_MESSAGE = (
    "XBrainLab is closing. Wait for shutdown to finish or cancel closing."
)
_CLOSED_SERVICE_MESSAGE = (
    "This XBrainLab application service is closed. Use the current application "
    "service instance."
)
_UNRECOGNIZED_COMMAND_NAME = "unsupported_command"
_TRAINING_RESTART_SAFETY_WAIT_SECONDS = 2.0
_SYNCHRONOUS_BACKGROUND_WAIT_SECONDS = 300.0
_CONTEXT_READ_LOCK_WAIT_SECONDS = 0.1


def _uses_preparation(command: object) -> TypeGuard[_PreparedCommand]:
    return uses_prepared_preprocess(command) or isinstance(
        command, (DiscoveryCommand, ApplyInterpretationCommand)
    )


def _preparation_stages(command: _PreparedCommand) -> tuple[str, str, str]:
    """Progress at admission, revalidation, and publication for each workflow."""
    if isinstance(command, DiscoveryCommand):
        return (
            "Preparing selected EEG data",
            "Checking selected EEG data",
            "Application state is changing while Data Import discovery commits.",
        )
    if isinstance(command, ApplyInterpretationCommand):
        return (
            "Preparing reviewed EEG import",
            "Admitting prepared interpretation apply",
            "Application state is changing while prepared data commits.",
        )
    return (
        "Admitting EEG preprocessing",
        "Admitting prepared EEG preprocessing",
        "Application state is changing while prepared EEG data commits.",
    )


@dataclass
class _RecordingState:
    """Inputs shared by services that rebuild the same Study publication."""

    interpretation: DataInterpretationCommandService | None = None
    split: DatasetGenerationCommandService | None = None
    last_error: ErrorSnapshot | None = None
    montage_only_revision: int | None = None
    last_writer: ReferenceType[ApplicationService] | None = None
    recommendation: TrainingRecommendationService = field(
        default_factory=TrainingRecommendationService
    )
    members: tuple[ReferenceType[ApplicationService], ...] = ()

    def peers(self) -> tuple[ApplicationService, ...]:
        """A stable snapshot without taking the runtime lock during delivery."""
        return tuple(
            peer
            for member in self.members
            if (peer := member()) is not None and not peer.is_closed
        )

    def commit_montage(
        self, work: MontagePreparationWork, snapshot: MontagePreparationSnapshot
    ) -> None:
        """A background projection may outlive the service that started it."""
        for peer in self.peers():
            if not peer.shutdown_lifecycle.snapshot().stopping:
                peer._commit_bids_montage_publication(work, snapshot)
                return


@dataclass(frozen=True, slots=True)
class _Admission:
    """One locked execution. A reentrant read may see newer state than the view."""

    name: CommandName
    access: CommandAccess
    before: ApplicationStateSnapshot
    publication: ApplicationViewPublication


class ApplicationService(Observable):
    """Command spine composed from Study-owned domain ports."""

    def __init__(self, study: Study | None = None) -> None:
        super().__init__()
        self.study = study if study is not None else Study()
        self._command_lock = self.study._application_command_lock
        self.training_runtime = StudyTrainingRuntime(self.study)
        self.dataset = self.study.dataset_state_service
        self.preprocess: PreprocessProductPort = self.study.preprocess_state_service
        self.training: TrainingProductPort = self.study.training_state_service
        self.visualization: VisualizationProductPort = (
            self.study.visualization_state_service
        )
        self.owned_work = OwnedWorkRegistry()
        with self.study._application_service_lock:
            current = self.study._application_recordings
            recordings = current() if current else None
            peers = recordings.peers() if recordings else ()
            peer = peers[0] if peers else None
            self._recordings = peer._recordings if peer else _RecordingState()
            if peer is None:
                self.bids_montage_preparation = BidsMontagePreparationCoordinator(
                    commit_publication=self._recordings.commit_montage,
                )
            else:
                self.bids_montage_preparation = peer.bids_montage_preparation
                # A direct Study change may predate attachment. Never sample a
                # writer's staged data or wait on it with the runtime cache locked.
                with self._try_study_lock() as acquired:
                    if (
                        acquired
                        and not self.study._publication_deferred
                        and not self.study._application_writer.locked()
                    ):
                        peer._view_coordinator.refresh_opportunistic()
            self._configure_commands()
            self._configure_views(peer)
            self._configure_lifecycles()
            # Subscription can synchronously publish. All callbacks must be ready.
            self._recordings.members = tuple(ref(other) for other in (*peers, self))
            try:
                self.publication_lifecycle.start()
            except BaseException:
                self._recordings.members = tuple(ref(other) for other in peers)
                raise
            self.study._application_recordings = ref(self._recordings)

    @property
    def _peers(self) -> tuple[ApplicationService, ...]:
        return self._recordings.peers()

    @property
    def _last_error(self) -> ErrorSnapshot | None:
        return self._recordings.last_error

    @_last_error.setter
    def _last_error(self, value: ErrorSnapshot | None) -> None:
        self._recordings.last_error = value

    def _configure_commands(self) -> None:
        self.pipeline_transaction = PipelineStateTransaction(
            self.study,
            training_runtime=self.training_runtime,
        )
        self.data_table = DataTableCommandService(dataset=self.dataset)
        self.preprocess_commands = PreprocessCommandService(
            preprocess=self.preprocess,
            dataset=self.dataset,
            pipeline_transaction=self.pipeline_transaction,
            project_epoch=lambda: self.bids_montage_preparation.project_to_epoch(
                self.study.epoch_data
            ),
        )
        self.training_recommendation = self._recordings.recommendation
        self.training_resource_preview = TrainingResourcePreviewCoordinator(
            estimate=lambda request,
            context: self.training_commands.get_resource_preview(request, context),
            generation_is_current=self._training_preview_generation_is_current,
            registry=self.owned_work,
        )

    def _configure_views(self, peer: ApplicationService | None) -> None:
        montage = self.bids_montage_preparation
        self.state_snapshot = StateSnapshotService(
            study=self.study,
            dataset=self.dataset,
            preprocess=self.preprocess,
            training_runtime=self.training_runtime,
            dataset_split_state=self._dataset_split_state,
            interpretation_snapshot=lambda: (
                self.interpretation.snapshot()
                if self._recordings.interpretation is not None
                else InterpretationStateSnapshot()
            ),
            saliency_coverage_projector=SaliencyCoverageProjector(),
            training_recommendation=self.training_recommendation,
            montage_snapshot_provider=montage.snapshot,
            effective_montage_provider=montage.effective_montage,
            bids_restore_available_provider=montage.can_restore_bids,
        )
        boundary = self.state_snapshot.capture_training_read_boundary
        self._view_coordinator = ApplicationViewCoordinator(
            build_state=lambda boundary: self.state_snapshot.build(
                boundary=boundary, last_error=self._last_error
            ),
            build_data_summary_rows=self.dataset.get_active_data_rows,
            capture_training_boundary=boundary,
            generations=self.study._application_view_generations,
            peer=peer._view_coordinator if peer else None,
            training_snapshot_read=self.training_runtime.snapshot_read,
        )
        summary = self._view_coordinator.committed_summary
        self.query_state_commands = QueryStateCommandService(
            dataset=self.dataset, state_builder=self.state_snapshot
        )
        self.saliency_render = SaliencyRenderPublisher(
            training_runtime=self.training_runtime,
            get_publication=summary,
            capture_training_boundary=boundary,
            effective_montage_provider=montage.effective_montage,
        )
        self.saliency_render_work = SaliencyRenderWorkController(
            registry=self.owned_work, publish=self.saliency_render.publish
        )
        self.evaluation_render = EvaluationRenderPublisher(
            training_runtime=self.training_runtime,
            get_publication=summary,
            capture_training_boundary=boundary,
        )
        self.evaluation_work = EvaluationWorkController(
            registry=self.owned_work, render=self.evaluation_render.publish
        )
        self.preprocess_render = PreprocessRenderPublisher(
            dataset=self.dataset, get_publication=summary
        )
        self.dataset_split_preview = DatasetSplitPreviewPublisher(
            get_epoch_data=self.dataset.get_epoch_data,
            generator_factory=self.study.get_datasets_generator,
            get_publication=summary,
        )

    def _configure_lifecycles(self) -> None:
        self._view_event_publisher = ApplicationViewEventPublisher(
            initial_revision=self._view_coordinator.revision,
            deliver=lambda publication: self.notify_delivery(
                APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
                publication,
            ),
            unobserved_delivery_policy=(
                UnobservedDeliveryPolicy.ACKNOWLEDGE_WITHOUT_RENDER
            ),
        )
        peers = self._recordings.peers
        self.shutdown_lifecycle = ApplicationShutdownLifecycleCoordinator(
            study=self.study,
            training_runtime=self.training_runtime,
            dataset_split_preview=self.dataset_split_preview,
            views=self._view_coordinator,
            has_active_service=lambda: any(
                not peer.shutdown_lifecycle.snapshot().stopping for peer in peers()
            ),
        )

        def lifecycles() -> tuple[ApplicationPublicationLifecycle, ...]:
            return tuple(peer.publication_lifecycle for peer in peers())

        self.publication_lifecycle = ApplicationPublicationLifecycle(
            study=self.study,
            training_runtime=self.training_runtime,
            state_snapshot=self.state_snapshot,
            shutdown=self.shutdown_lifecycle,
            views=self._view_coordinator,
            events=self._view_event_publisher,
            peers=lifecycles,
            deliver_view=self._deliver_committed_view,
        )
        self.training_publications = self.publication_lifecycle.coordinator
        self.training_operation_monitor = TrainingOperationMonitor(
            training_runtime=self.training_runtime,
            registry=self.owned_work,
            shutdown_snapshot=self.shutdown_lifecycle.snapshot,
        )

    @property
    def interpretation(self) -> DataInterpretationCommandService:
        """Construct the real interpretation owner only when a workflow needs it."""
        from .data_interpretation_service import (  # noqa: PLC0415
            DataInterpretationCommandService,
        )

        if self._recordings.interpretation is None:
            self._recordings.interpretation = DataInterpretationCommandService(
                self.dataset,
                data_filepath=StateSnapshotService.data_filepath,
                pipeline_transaction=self.pipeline_transaction,
            )
        return self._recordings.interpretation

    @property
    def dataset_generation(self) -> DatasetGenerationCommandService:
        """Construct the split owner on first command, not on state reads."""
        from .dataset_generation_service import (  # noqa: PLC0415
            DatasetGenerationCommandService,
        )

        if self._recordings.split is None:
            self._recordings.split = DatasetGenerationCommandService(
                study=self.study,
                training=self.training,
                has_trainer=self.training_runtime.has_trainer,
                pipeline_transaction=self.pipeline_transaction,
                get_publication_generation=self._view_coordinator._store.current_generation,
            )
        return self._recordings.split

    @cached_property
    def training_commands(self) -> TrainingCommandService:
        """Construct the real training owner after its dependencies are composed."""
        from .training_service import TrainingCommandService  # noqa: PLC0415

        return TrainingCommandService(
            training=self.training,
            training_runtime=self.training_runtime,
            dataset_generation=lambda: self.dataset_generation,
            recommendation=self.training_recommendation,
            resource_refinement_provider=self.training_resource_preview.refinements_for_configuration,
        )

    def _dataset_split_state(self, datasets: list[Any]) -> DatasetStateSnapshot:
        service = self._recordings.split
        if service is None:
            return DatasetStateSnapshot()
        return service.dataset_split_state(datasets)

    @cached_property
    def analysis(self) -> AnalysisCommandService:
        """Create the real analysis owner only when an analysis route is used."""
        from .analysis_service import AnalysisCommandService  # noqa: PLC0415

        return AnalysisCommandService(
            training_runtime=self.training_runtime,
            visualization=self.visualization,
        )

    def close(self) -> None:
        """Idempotently detach lifecycle observers and release runtime ownership."""
        from .runtime import release_application_service  # noqa: PLC0415

        self.training_resource_preview.begin_close()
        if not self.training_resource_preview.close(timeout=2.0):
            logger.warning(
                "Training resource preview did not quiesce within the close timeout."
            )
            return
        if not self.shutdown_lifecycle.begin_close():
            return
        release_application_service(self)
        with self.study._application_service_lock:
            last = not self._peers
        if last and not self.bids_montage_preparation.close(timeout=2.0):
            logger.warning(
                "BIDS montage preparation did not quiesce within the close timeout."
            )
        self.publication_lifecycle.close()

    @property
    def is_closed(self) -> bool:
        """Return whether this service instance has released runtime ownership."""
        return self.shutdown_lifecycle.is_closed

    def _closed_command_result(self, command: Command) -> CommandResult:
        """Return a stable rejection without rebuilding closed backend state."""
        publication = self._view_coordinator.committed_summary()
        name = self._command_identity(command)
        return rejected_precondition(
            command_name=name,
            message=_CLOSED_SERVICE_MESSAGE,
            state=publication.state,
            diagnostics={
                "application_service_closed": True,
                "publication_generation": publication.generation,
                "publication_revision": publication.revision,
            },
        )

    def _shutdown_rejection(
        self, command: Command, *, mutation: bool = False
    ) -> CommandResult | None:
        """Only the permanent close blocks queries and lock-independent controls."""
        admission = self.shutdown_lifecycle.snapshot()
        if admission.closed:
            return self._closed_command_result(command)
        if mutation and admission.fenced:
            return self._shutdown_fence_rejection(command)
        return None

    def _ensure_open(self) -> None:
        """Reject direct API reads after this service released ownership."""
        if self.shutdown_lifecycle.snapshot().closed:
            raise RuntimeError(_CLOSED_SERVICE_MESSAGE)

    def get_state(self) -> ApplicationStateSnapshot:
        """Return a fresh serializable snapshot of backend state."""
        with self.training_publications.capture_saliency_notifications():
            with self._command_lock:
                self._ensure_open()
                publish = not self.study._application_mutating
                state = self._view_coordinator.refresh_strict(publish=publish)
            if publish:
                self.publication_lifecycle.reconcile_pending_saliency_terminal()
            return state

    @contextmanager
    def _try_study_lock(self, timeout: float = 0) -> Iterator[bool]:
        """Bound the wait for live data. Callers choose their busy response."""
        lock = self._command_lock
        acquired = (
            lock.acquire(timeout=timeout) if timeout else lock.acquire(blocking=False)
        )
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()

    def get_capabilities(self) -> CapabilityPolicy:
        """Return capabilities from one committed application publication."""
        return self.get_view_publication().effective_capabilities

    def get_view_publication(self) -> ApplicationViewPublication:
        """Return committed truth, recovering a stale view only when reads are safe."""
        self._ensure_open()
        publication = self._view_coordinator.committed()
        if (
            publication.usable
            and publication.state.visualization.montage_preparation_state != "pending"
        ):
            return publication
        with self._try_study_lock() as acquired:
            if not acquired:
                return publication
            self._ensure_open()
            publication = self._view_coordinator.committed()
            if self.study._application_mutating:
                return publication
            montage = self.bids_montage_preparation
            if montage.has_pending_promotion:
                montage.retry_promotion(
                    refresh_candidate=self._refresh_montage_candidate
                )
            elif publication.usable:
                return publication
            else:
                self._view_coordinator.refresh_opportunistic()
        # Deliver recovery after releasing the lock, even for the same generation.
        publication = self._view_coordinator.committed()
        self._publish_committed_view()
        return publication

    def get_saliency_render(
        self,
        request: SaliencyRenderRequest,
    ) -> SaliencyRenderPublication:
        """Return one detached render DTO guarded by publication/training identity."""
        self._ensure_open()
        return self.saliency_render.publish(request)

    def begin_saliency_render(
        self,
        request: SaliencyRenderRequest,
    ) -> OwnedOperationSnapshot:
        """Reserve unified ownership for one native saliency render."""
        self._ensure_open()
        return self.saliency_render_work.begin(request)

    def prepare_saliency_render_variants(
        self,
        operation_id: str,
        request: SaliencyRenderRequest,
        *,
        include_normalized: bool,
    ) -> tuple[SaliencyRenderPublication, SaliencyRenderPublication | None]:
        """Prepare raw/normalized render DTOs in the same owned operation."""
        self._ensure_open()
        return self.saliency_render_work.prepare_variants(
            operation_id,
            request,
            include_normalized=include_normalized,
        )

    def finish_saliency_render(
        self,
        operation_id: str,
        phase: str,
        *,
        message: str = "",
    ) -> None:
        """Finish the exact native render operation."""
        self.saliency_render_work.finish(operation_id, phase, message=message)

    def enter_saliency_render_commit(self, operation_id: str) -> bool:
        """Atomically admit the exact native canvas publication."""
        return self.saliency_render_work.enter_commit(operation_id)

    def get_evaluation_render(
        self,
        request: EvaluationRenderRequest,
    ) -> EvaluationRenderPublication:
        """Return detached Evaluation data guarded by publication/training identity."""
        self._ensure_open()
        return self.evaluation_render.publish(request)

    def begin_evaluation_render(
        self,
        request: EvaluationRenderRequest,
    ) -> OwnedOperationSnapshot:
        """Reserve a request-bound Evaluation operation without the command lock."""
        self._ensure_open()
        return self.evaluation_work.begin(request)

    def run_evaluation_render(
        self,
        operation_id: str,
        request: EvaluationRenderRequest,
    ) -> EvaluationRenderPublication:
        """Run an Evaluation publication under unified backend ownership."""
        self._ensure_open()
        return self.evaluation_work.run(operation_id, request)

    _SCRIPT_CHANGED = "The study changed. Review it before running the script."

    @contextmanager
    def _idle_script_boundary(
        self, writers: ExitStack
    ) -> Iterator[ApplicationViewPublication]:
        if not self._reserve_writer(writers):
            raise PreconditionError(_BUSY_MESSAGE)
        with self._try_study_lock() as acquired:
            if not acquired:
                raise PreconditionError(_BUSY_MESSAGE)
            admission = self.shutdown_lifecycle.snapshot()
            if admission.fenced:
                raise PreconditionError("The application is closing.")
            if (
                self.study._publication_deferred
                or any(peer.owned_work.active_snapshots() for peer in self._peers)
                or not self.bids_montage_preparation.wait_for_idle(timeout=0)
                or self.bids_montage_preparation.has_pending_promotion
                or not self.training_operation_monitor.wait_until_idle(timeout=0)
                or not self.training.wait_until_restart_safe(timeout=0)
                or not self.training_publications.wait_for_training_delivery(timeout=0)
                or not self.training_runtime.wait_for_saliency_delivery(timeout=0)
                or not self.training_publications.wait_for_saliency_delivery(timeout=0)
                or not self.training_resource_preview.wait_for_idle(timeout=0)
            ):
                raise PreconditionError(_BUSY_MESSAGE)
            publication = self._view_coordinator.committed_summary()
            if not publication.usable:
                raise PreconditionError(
                    "The current study has no verified publication."
                )
            review = publication.state.interpretation
            if review.has_pending_candidate or (
                review.has_scan_result and not review.has_candidate
            ):
                raise PreconditionError(
                    "Apply or discard the pending import review before running."
                )
            yield publication

    def check_python_script_run(
        self, *, expected_publication_generation: int, confirmed: bool = False
    ) -> None:
        """Check the current destination without blocking a desktop action."""
        with (
            ExitStack() as writers,
            self._script_destination(
                writers, expected_publication_generation, confirmed
            ),
        ):
            return

    @contextmanager
    def _script_destination(
        self, writers: ExitStack, expected_generation: int, confirmed: bool
    ) -> Iterator[None]:
        """Hold the checked destination for preflight or the entire final transfer."""
        with self._idle_script_boundary(writers) as publication:
            if type(confirmed) is not bool or type(expected_generation) is not int:
                raise PreconditionError(
                    "Run requires a valid study generation and confirmation."
                )
            if publication.generation != expected_generation:
                raise PreconditionError(self._SCRIPT_CHANGED)
            self.pipeline_transaction.begin_downstream_replacement()
            state = publication.state
            if not confirmed and (
                state.epoch.exists
                or state.dataset.count
                or state.dataset.split_spec_saved
                or state.training.has_trainer
                or state.training.has_model
                or state.training.has_training_option
                or state.visualization.saliency_configured
                or state.electrode_layout.source == "manual"
            ):
                raise ConfirmationRequiredError(
                    "When the script finishes, it will replace the current "
                    "recordings and analysis results."
                )
            yield

    def apply_python_script_study(
        self,
        prepared: Study,
        *,
        expected_publication_generation: int,
        confirmed: bool = False,
    ) -> None:
        """Consume a completed working session and publish it to this same Study."""
        from .runtime import get_initialized_application_service  # noqa: PLC0415

        if not isinstance(prepared, Study) or prepared is self.study:
            raise PreconditionError("Run must return a separate working Session.")
        source = get_initialized_application_service(prepared)
        if source is None:
            raise PreconditionError(
                "The script returned a session without an active import."
            )
        with (
            ExitStack() as preflight,
            source._idle_script_boundary(preflight) as prepared_publication,
        ):
            self.check_python_script_run(
                expected_publication_generation=expected_publication_generation,
                confirmed=confirmed,
            )
            # A peer may have edited the working session after the script ran.
            # Reading, closing or collecting that peer cannot approve its edits.
            writer = source._recordings.last_writer
            if writer is not None and writer() is not source:
                raise PreconditionError(self._SCRIPT_CHANGED)
            _, blocker, recipe = source._project_script(prepared_publication)
        # Read saved recipes off both locks. Recheck both studies before transfer.
        if recipe is not None:
            blocker = check_script_recipe(recipe) or blocker
        # Release both data locks before notifying observers, but keep each
        # Study reserved until they have seen the result of this transfer.
        with ExitStack() as writers:
            with (
                source._idle_script_boundary(writers) as current_source,
                self._script_destination(
                    writers, expected_publication_generation, confirmed
                ),
            ):
                if current_source.revision != prepared_publication.revision:
                    raise PreconditionError(self._SCRIPT_CHANGED)
                if blocker:
                    raise PreconditionError(blocker)
                # The verified preview already requires an origin for any recordings.
                if (
                    not prepared.loaded_data_list
                    and self.study.loaded_data_list
                    and not confirmed
                ):
                    raise ConfirmationRequiredError(
                        "Open a new study to run this settings-only script without "
                        "removing the current recordings."
                    )
                with ExitStack() as idle:
                    for peer in (*source._peers, *self._peers):
                        idle.enter_context(peer.owned_work.reserve_idle_study())
                    self._commit_python_study(source)
            self._publish_committed_view()

    def _discard_resource_receipts(self) -> None:
        """Local training and saliency approvals expire on study transfer."""
        for peer in self._peers:
            vars(peer).pop("training_commands", None)
            vars(peer).pop("analysis", None)

    def _transfer_recordings(self, source: ApplicationService) -> None:
        """Keep both pipelines recoverable until the incoming study is verified."""
        review = source._recordings.interpretation
        with (
            source.training_runtime.replace_study_training() as completed,
            self.training_runtime.replace_study_training(completed),
            self.training_recommendation.adopt_for_new_session(
                source.training_recommendation
            ),
            (
                review.state.transfer_session_state()
                if review is not None
                else nullcontext()
            ) as incoming,
            ExitStack() as rollback,
        ):
            state = self._recordings
            rollback.callback(setattr, state, "interpretation", state.interpretation)
            rollback.callback(setattr, state, "split", state.split)
            state.interpretation = state.split = None
            if incoming is not None:
                self.interpretation.state.publish_staged_session_state(incoming)

            exchange = self.bids_montage_preparation.exchange_completed_layout
            exchange(source.bids_montage_preparation)
            rollback.callback(exchange, source.bids_montage_preparation)

            split = source._recordings.split
            with self.pipeline_transaction.transfer_from(
                source.pipeline_transaction,
                adopt_split=partial(self.dataset_generation.adopt_study_split, split)
                if split is not None
                else None,
            ):
                self._last_error = None
                source._view_coordinator.mark_stale(
                    "The working session was transferred."
                )
                if not self._view_coordinator.refresh_strict().state_reliable:
                    raise PreconditionError(
                        "The completed Python study could not be verified."
                    )
            rollback.pop_all()
        source._recordings.interpretation = source._recordings.split = None
        self._recordings.last_writer = ref(self)
        self._discard_resource_receipts()
        source._discard_resource_receipts()

    def _commit_python_study(self, source: ApplicationService) -> None:
        destination = self._view_coordinator
        origin = source._view_coordinator
        prior, incoming = destination.committed(), origin.committed()
        # Verify both live pipelines before transferring their contents.
        for views, publication in ((destination, prior), (origin, incoming)):
            _, matches = views.verify_unchanged(publication)
            if not matches:
                views.mark_stale(self._SCRIPT_CHANGED)
                raise PreconditionError(self._SCRIPT_CHANGED)
        prior_error = self._last_error
        with (
            self.study._defer_publication(mutating=True),
            source.study._defer_publication(mutating=True),
            destination.mutation("Publishing the completed Python study."),
        ):
            try:
                self._transfer_recordings(source)
            except BaseException:
                self._last_error = prior_error
                try:
                    _, restored = destination.restore_control_flow_if_unchanged(prior)
                    if not restored:
                        destination.refresh_opportunistic()
                finally:
                    # A second destination failure must not strand the source.
                    origin.restore_control_flow_if_unchanged(incoming)
                raise

    def _project_script(
        self, publication: ApplicationViewPublication
    ) -> tuple[str, str, ImportReplaySource | None]:
        """Project a locked study and retain only a recipe requiring external I/O."""
        loaded = self.study.loaded_data_list
        interpretation = self._recordings.interpretation
        origin = (
            interpretation.state.import_replay_source()
            if loaded and interpretation is not None
            else None
        )
        script, blocker = project_python_script(
            loaded,
            self.study.preprocessed_data_list,
            origin,
            publication.state,
            self.training_runtime,
            self.bids_montage_preparation.effective_montage(),
        )
        needs_recipe = script and origin and origin.candidate.choices.get("recipe_id")
        return script, blocker, origin if needs_recipe else None

    @contextmanager
    def _script_preview_publication(
        self, busy: str
    ) -> Iterator[ApplicationViewPublication]:
        with self._idle_query(busy=busy, changing=busy):
            if self.owned_work.active_snapshots():
                raise PreconditionError(busy)
            publication = self._view_coordinator.committed_summary()
            if not publication.usable:
                raise PreconditionError(
                    "The study has no verified publication available for export."
                )
            yield publication

    def get_python_script_preview(self) -> tuple[str, str]:
        """Render one committed study; verify any external recipe outside its lock."""
        busy = "Updating study. Reopen Python Script in a moment."
        try:
            with self._script_preview_publication(busy) as publication:
                script, blocker, recipe = self._project_script(publication)
            if recipe is None:
                return script, blocker
            error = check_script_recipe(recipe)
            with self._script_preview_publication(busy) as current:
                if current.revision != publication.revision:
                    return "", busy
        except PreconditionError as exc:
            return "", exc.message
        return ("", error) if error else (script, blocker)

    @contextmanager
    def _idle_query(
        self, *, busy: str, changing: str, unavailable: str | None = None
    ) -> Iterator[None]:
        """Read one consistent application result without queuing behind a mutation."""
        with self._try_study_lock() as acquired:
            if acquired:
                self._ensure_open()
                if not self.study._application_mutating:
                    yield
                    return
            diagnostics = {unavailable: True, "retryable": True} if unavailable else {}
            raise PreconditionError(
                changing if acquired else busy, diagnostics=diagnostics
            )

    def get_preprocess_render(
        self,
        request: PreprocessRenderRequest,
    ) -> PreprocessRenderPublication:
        """Return one bounded signal DTO without transferring mutable EEG objects."""
        with self._idle_query(
            busy="Signal preview is busy. Wait for the current action and retry.",
            changing="Signal preview is changing. Wait for the action to finish.",
            unavailable="preprocess_render_unavailable",
        ):
            return self.preprocess_render.publish(request)

    def get_epoch_dialog_context(self) -> EpochDialogContext:
        """Return one detached epoch setup bound to a committed publication."""
        # A click can coincide with a brief background publication commit.
        with self._try_study_lock(_CONTEXT_READ_LOCK_WAIT_SECONDS) as acquired:
            if not acquired:
                return EpochDialogContext.unavailable(
                    reason=(
                        "EEG epoch setup is busy. Wait for the current "
                        "action and retry."
                    )
                )
            views = self._view_coordinator
            try:
                self._ensure_open()
                return self.preprocess_commands.epoch_dialog_context(
                    views.committed_summary(), changing=self.study._application_mutating
                )
            except PreconditionError as exc:
                publication = views.committed_summary()
                return EpochDialogContext.unavailable(
                    reason=str(exc),
                    capability=publication.effective_capabilities.get(
                        CommandName.CREATE_EPOCH
                    ),
                    publication_generation=publication.generation,
                )
            except (TypeError, ValueError):
                logger.exception("Failed to build detached EEG epoch setup.")
                return EpochDialogContext.unavailable(
                    publication_generation=views.generation
                )

    def get_training_model_signal_context(self) -> dict[str, Any] | None:
        """Return detached epoch metadata used to admit model selections."""
        with self._try_study_lock(_CONTEXT_READ_LOCK_WAIT_SECONDS) as acquired:
            if not acquired:
                return None
            try:
                self._ensure_open()
                if self.study._application_mutating:
                    return None
                return build_model_signal_context_snapshot(self.training)
            except (AttributeError, TypeError, ValueError):
                logger.exception("Failed to read model signal context.")
                return None

    def _training_publication(
        self, expected_generation: int | None, unavailable: str
    ) -> ApplicationViewPublication:
        """Read settings against one verified revision under the caller's lock."""
        publication = self._view_coordinator.committed_summary()
        if (
            expected_generation is not None
            and publication.generation != expected_generation
        ):
            raise PreconditionError(
                "Training context changed. Review the settings again."
            )
        if not publication.usable:
            raise PreconditionError(
                publication.public_unavailable_reason or unavailable
            )
        return publication

    def get_training_recommendation(
        self,
        *,
        expected_publication_generation: int | None = None,
        prospective_model_name: str | None = None,
        prospective_model_params: dict[str, Any] | None = None,
        prospective_device: str | None = None,
    ) -> TrainingRecommendation:
        """Return a metadata-only recommendation at the dialog boundary."""
        with self._idle_query(
            busy="Training recommendation is busy. Wait and retry.",
            changing="Training context is changing. Wait and retry.",
        ):
            publication = self._training_publication(
                expected_publication_generation,
                "Training recommendation is unavailable.",
            )
            return self.state_snapshot.refresh_training_recommendation(
                publication.state,
                prospective_model_name=prospective_model_name,
                prospective_model_params=prospective_model_params,
                prospective_device=prospective_device,
            )

    def get_training_resource_preview(
        self,
        request: TrainingResourcePreviewRequest,
    ) -> TrainingResourcePreviewResult:
        """Return a generation-bound advisory estimate for unsaved draft settings."""
        return self.begin_training_resource_preview(request).result()

    def begin_training_resource_preview(
        self,
        request: TrainingResourcePreviewRequest,
    ) -> TrainingResourcePreviewTicket:
        """Submit a draft estimate and return its backend-owned completion ticket."""
        if not isinstance(request, TrainingResourcePreviewRequest):
            raise TypeError("request must be a TrainingResourcePreviewRequest")
        with self._command_lock, self.shutdown_lifecycle.admission_lock:
            if self.shutdown_lifecycle.is_shutdown_fenced:
                raise PreconditionError(
                    "Training resource preview is unavailable while XBrainLab "
                    "is closing."
                )
            if self.study._application_mutating:
                raise PreconditionError("Training context is changing. Wait and retry.")
            publication = self._training_publication(
                request.publication_generation,
                "Training resource preview is unavailable.",
            )
            signal_context = (
                build_model_signal_context_snapshot(self.training)
                if request.model_name and request.device != "cpu"
                else None
            )
            context = TrainingResourcePreviewContext.from_epochs(
                publication.state.epoch,
                channel_info=signal_context.get("chs_info") if signal_context else None,
            )
            return self.training_resource_preview.submit(request, context)

    def training_resource_preview_background_work_snapshot(
        self,
    ) -> dict[str, int | bool]:
        """Expose exact backend preview ownership without taking the command lock."""
        return self.training_resource_preview.background_work_snapshot()

    def begin_training_resource_preview_shutdown(self) -> None:
        """Fence new preview work and cancel work that has not started."""
        self.training_resource_preview.begin_close()

    def _training_preview_generation_is_current(self, generation: int) -> bool:
        """Revalidate application identity after native estimate completion."""
        with self._command_lock:
            admission = self.shutdown_lifecycle.snapshot()
            publication = self._view_coordinator.committed_summary()
            return bool(
                not admission.fenced
                and publication.generation == generation
                and (publication.usable or self.study._application_mutating)
            )

    def get_dataset_split_context(
        self,
        request: DatasetSplitContextRequest,
    ) -> DatasetSplitContextPublication:
        """Return detached split choices without transferring live Epochs."""
        with self._idle_query(
            busy="Dataset splitting is busy. Wait for the current action and retry.",
            changing="Dataset splitting is changing. Wait for the action to finish.",
            unavailable="dataset_split_context_unavailable",
        ):
            return self.dataset_split_preview.publish_context(request)

    def get_dataset_split_preview(
        self,
        request: DatasetSplitPreviewRequest,
    ) -> DatasetSplitPreviewPublication:
        """Return detached speculative split rows under the command lock."""
        with self._idle_query(
            busy="Dataset split preview is busy. Wait and retry.",
            changing="Dataset splitting is changing. Wait for the action to finish.",
            unavailable="dataset_split_preview_unavailable",
        ):
            return self.dataset_split_preview.publish_preview(request)

    def cancel_dataset_split_preview(self, request_id: str) -> bool:
        """Cancel one preview without waiting on the command lock it occupies."""
        if self.shutdown_lifecycle.is_closed:
            return False
        return self.dataset_split_preview.cancel_preview(request_id)

    def get_interpretation_review(
        self,
        *,
        expected_identity: InterpretationReviewIdentity | None = None,
    ) -> dict[str, Any]:
        """Return the exact pending Data Import review without blocking the UI."""
        if expected_identity is not None and not isinstance(
            expected_identity,
            InterpretationReviewIdentity,
        ):
            raise TypeError("Expected interpretation review identity must be typed.")
        with self._idle_query(
            busy="Data Import review is busy. Wait for the current action and retry.",
            changing="Data Import review is changing. Wait for the action to finish.",
        ):
            if expected_identity is not None:
                expected_identity.require_publication(
                    self._view_coordinator.committed_summary()
                )
            review = self.interpretation.current_review()
            if expected_identity is not None:
                expected_identity.require_payload(review)
            return review

    def wait_for_background_tasks(
        self,
        timeout: float | None = None,
        *,
        training_handoff_generation: int | None = None,
    ) -> bool:
        """Wait within one timeout for headless reads or shutdown, never on the UI."""
        deadline = None if timeout is None else monotonic() + max(0.0, timeout)

        def remaining() -> float | None:
            return None if deadline is None else max(0.0, deadline - monotonic())

        montage = self.bids_montage_preparation
        if not (
            self.owned_work.wait_for_idle(
                timeout=remaining(),
                excluding_operation_id=current_owned_operation_id(),
            )
            and self.training_operation_monitor.wait_until_idle(timeout=remaining())
            and montage.wait_for_idle(timeout=remaining())
        ):
            return False
        if montage.has_pending_promotion:
            if self.shutdown_lifecycle.is_closed:
                return False
            self.get_view_publication()
            if montage.has_pending_promotion:
                return False

        if not (
            self.training_resource_preview.wait_for_idle(timeout=remaining())
            and self.training.wait_for_terminal_notification(
                training_handoff_generation, timeout=remaining()
            )
        ):
            return False
        # Terminal publication can itself schedule saliency. Drain both deliveries
        # before retrying an unsuccessful reconciliation, even with an empty ledger.
        publications = self.training_publications
        runtime = self.training_runtime
        reconciled = self.publication_lifecycle.publish_training_terminal_state()
        if not (
            publications.wait_for_training_delivery(timeout=remaining())
            and runtime.wait_for_saliency_job(timeout=remaining())
        ):
            return False
        shutdown = self.shutdown_lifecycle.snapshot()
        if not shutdown.fenced and not (
            runtime.wait_for_saliency_delivery(timeout=remaining())
            and publications.wait_for_saliency_delivery(timeout=remaining())
        ):
            return False
        return (
            reconciled or self.publication_lifecycle.publish_training_terminal_state()
        )

    def _execute_query(
        self, command: QueryStateCommand, expected_generation: int | None
    ) -> CommandResult:
        """Snapshot queries stay lock-free. Live reads must never queue behind work."""
        queries = self.query_state_commands
        query = str(command.query or "state").lower()
        published = queries.is_published(query)
        read = nullcontext(True) if published else self._try_study_lock()
        with read as ready:
            if not ready or (not published and self.study._application_mutating):
                return queries.rejected_read(
                    command, self._view_coordinator.committed_summary()
                )
            closed = self._shutdown_rejection(command)
            if closed is not None:
                return closed
            publication = self._view_coordinator.committed_summary()
            admission = _Admission(
                CommandName.QUERY_STATE, "query", publication.state, publication
            )
            if published:
                try:
                    validated_command_name(command)
                except Exception as exc:
                    return self._handler_failure_result(admission, exc)
            if (
                query == "state"
                and not publication.usable
                and self.publication_lifecycle.pending_saliency_terminal() is not None
            ):
                self.publication_lifecycle.reconcile_pending_saliency_terminal(
                    blocking=False
                )
                publication = self._view_coordinator.committed_summary()
            rejection = self._expected_publication_rejection(
                command, expected_generation, publication
            )
            if rejection is not None:
                return rejection
            if published:
                return queries.published_result(query, publication)
            try:
                training_boundary = queries.verify_read(query, publication)
            except Exception as exc:
                return queries.rejected_read(command, publication, exc)
            return self._run_admitted(
                command,
                admission,
                partial(
                    queries.handle_query_state, query, command, state=publication.state
                ),
                training_boundary=training_boundary,
            )

    def execute(
        self,
        command: Command | Any,
        *,
        expected_publication_generation: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
        operation_id: str | None = None,
    ) -> CommandResult:
        """Execute one command inside the typed notification boundary."""

        run = partial(
            self._execute_command,
            command,
            expected_publication_generation=expected_publication_generation,
            reviewed_preprocess_boundary=reviewed_preprocess_boundary,
            operation_id=operation_id,
        )
        if operation_id is None:
            return run()
        kind, _ = self._owned_work_policy(command)
        claim = self.owned_work.claim(
            operation_id, kind=kind, command_identity=self._command_identity(command)
        )
        try:
            with ExitStack() as work:
                # Only a rejection on entry belongs to this claim. Failures raised
                # by an admitted handler must unwind through the registry.
                try:
                    work.enter_context(claim)
                except OwnedOperationClaimError as exc:
                    return self._owned_rejection(command, exc)
                owned_work_checkpoint("Waiting for product command admission")
                return self._finish_owned_command(command, operation_id, run())
        except OwnedOperationCancelledError:
            return self._owned_rejection(
                command, self.owned_work.snapshot(operation_id)
            )

    def review_and_apply_interpretation(
        self,
        command: ReviewInterpretationCommand | ReloadInterpretationRecipeCommand,
        *,
        confirmed: bool,
        expected_content_sha256: str | None = None,
    ) -> tuple[CommandResult, CommandResult]:
        """Return the review and final outcome of one headless import on this study."""
        review = self.execute(command)
        if review.failed:
            return review, review
        candidate = review.diagnostics["candidate"]
        if (
            expected_content_sha256 is not None
            and candidate["content_identity"].get("scope_sha256")
            != expected_content_sha256
        ):
            raise PreconditionError(
                "Reviewed import content changed. Review the source again."
            )
        preview = review.diagnostics["preview"]
        if preview.get("recipe_reload_summary", {}).get("status") == "needs_review":
            raise PreconditionError(
                "Saved recipe inputs changed. Review the recipe in the desktop."
            )
        candidate_id = candidate["candidate_id"]
        if review.state.interpretation.latest_candidate_id != candidate_id:
            raise PreconditionError("The import review changed. Run the import again.")
        applied = self._execute_command(
            ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=confirmed),
            expected_publication_generation=review.diagnostics[
                "review_publication_generation"
            ],
            reviewed_interpretation_revision=review.diagnostics[
                "review_publication_revision"
            ],
        )
        return review, applied

    def _finish_owned_command(
        self, command: Command, operation_id: str, result: CommandResult
    ) -> CommandResult:
        """Complete immediate work or hand the exact job to its monitor."""
        details = result.diagnostics
        training = command if isinstance(command, TrainCommand) else None
        if result.error_type is ErrorType.CANCELLED or (
            training is not None
            and result.error_type is ErrorType.TRAINING
            and details.get("terminal_outcome") == TrainingOutcomeState.CANCELLED.value
        ):
            snapshot = self.owned_work.finish_cancelled(operation_id)
        elif not result.ok:
            snapshot = self.owned_work.fail(operation_id, message=result.message)
        elif (
            training is not None
            and training.interactive
            and details.get("training_trainer_identity")
        ):
            snapshot = self.training_operation_monitor.start_training(
                operation_id,
                result.state.training.terminal_outcome.run,
                details.get("training_handoff_generation"),
            )
        elif (
            isinstance(command, SaliencyCommand) and details.get("action") == "schedule"
        ):
            schedule = details.get("post_training_saliency_schedule")
            status = schedule.get("status") if isinstance(schedule, dict) else None
            generation = status.get("generation") if isinstance(status, dict) else None
            snapshot = self.training_operation_monitor.start_saliency(
                operation_id, generation
            )
        else:
            snapshot = self.owned_work.complete(operation_id)
            if snapshot.phase is OwnedWorkPhase.CANCELLED:
                return self._owned_rejection(command, snapshot)
        # The result is detached and still private to execute(). Validate only
        # the receipt before handing off the potentially large import evidence.
        receipt = owned_operation_diagnostics(snapshot)
        for key in receipt:
            details.pop(key, None)
        details.update(copy_json_diagnostic_fields(receipt))
        return result

    def _execute_command(
        self,
        command: Command,
        *,
        expected_publication_generation: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
        reviewed_interpretation_revision: int | None = None,
        operation_id: str | None = None,
    ) -> CommandResult:
        """Execute one command after any async operation ownership is bound."""
        closed = self._shutdown_rejection(command)
        if closed is not None:
            return closed
        if isinstance(command, StopTrainingCommand):
            return self._execute_stop_training_control(command)
        if isinstance(command, QueryStateCommand):
            result = self._execute_query(command, expected_publication_generation)
            self._publish_committed_view()
            return result
        try:
            name = command_name(command)
        except Exception as exc:
            return self._unsupported_command_result(exc)
        access = command_access(command, name)
        # Keep the write until delivery finishes, including synchronous training.
        with ExitStack() as completion, ExitStack() as startup:
            if isinstance(command, TrainCommand):
                if self.study._application_writer.locked():
                    return self._busy_result(name)
                # Only a previously fenced train may queue for a close verdict.
                lock = self.study._training_startup_lock
                closing = self.shutdown_lifecycle.snapshot().closing
                timeout = _TRAINING_RESTART_SAFETY_WAIT_SECONDS if closing else 0
                if not lock.acquire(timeout=timeout):
                    return self._busy_result(name)
                startup.callback(lock.release)
                if self.is_closed:
                    return self._closed_command_result(command)
            if access == "mutation" and not self._reserve_writer(completion):
                return self._busy_result(name)
            with self._command_notifications(command) as generation:
                if _uses_preparation(command):
                    result = self._execute_prepared_command(
                        command,
                        name,
                        access,
                        expected_publication_generation,
                        reviewed_interpretation_revision,
                        reviewed_preprocess_boundary,
                    )
                elif (
                    isinstance(command, EvaluateCommand)
                    and command.summary_identity is not None
                ):
                    result = self._execute_evaluation_summary_two_phase(
                        command,
                        name,
                        command.summary_identity,
                        expected_publication_generation,
                    )
                elif isinstance(command, TrainCommand):
                    result = self._execute_training(
                        command,
                        name,
                        expected_publication_generation,
                        startup,
                        operation_id,
                    )
                else:
                    result = self._execute_serialized(
                        command, name, access, expected_publication_generation
                    )
                    self._retry_training_delivery()
            if generation is not None:
                result = self._retry_failed_manual_saliency_delivery(result, generation)
            self._publish_committed_view()
            return result

    def _reserve_writer(self, lifetime: ExitStack) -> bool:
        """Never wait behind a writer or hold the data lock for detached work."""
        writer = self.study._application_writer
        if not writer.acquire(blocking=False):
            return False
        self.study._application_writer_thread = current_thread()
        lifetime.callback(writer.release)
        lifetime.callback(setattr, self.study, "_application_writer_thread", None)
        return True

    def _enter_command_boundary(self, scope: ExitStack, access: CommandAccess) -> bool:
        """Only a reserved writer may wait for an in-flight reader."""
        if access == "query":
            if not scope.enter_context(self._try_study_lock()):
                return False
        else:
            scope.enter_context(self._command_lock)
        scope.enter_context(self.study._defer_publication())
        return True

    def _background_blocker(
        self, name: CommandName, state: ApplicationStateSnapshot
    ) -> str | None:
        if not state.state_reliable:
            return None  # Recovery verifies the live training boundary separately.
        return active_work_blocker(
            name, state, saliency_busy=self.training_runtime.has_active_saliency_work()
        )

    def _busy_result(
        self,
        name: CommandName,
        message: str = _BUSY_MESSAGE,
        state: ApplicationStateSnapshot | None = None,
    ) -> CommandResult:
        diagnostics: dict[str, Any] = {
            "application_busy": True,
            "state_preserved": True,
        }
        if state is not None:
            diagnostics["code"] = (
                "training_pipeline_active"
                if state.active_training.is_running
                else "training_pipeline_saliency_active"
            )
        return rejected_precondition(
            command_name=name.value,
            message=message,
            state=state or self._view_coordinator.committed_state(),
            diagnostics=diagnostics,
        )

    @contextmanager
    def _command_notifications(self, command: Command) -> Iterator[int | None]:
        """Flush terminal updates before the visualization batch, outside the lock."""
        saliency = isinstance(command, SaliencyCommand)
        with (
            self.training_publications.capture_saliency_notifications(),
            self.visualization.batch_notifications() if saliency else nullcontext(),
            self.training_runtime.defer_saliency_terminal(
                self.publication_lifecycle.commit_post_training_saliency_terminal_state
            ),
        ):
            yield (
                self.publication_lifecycle.visualization_batch_generation()
                if saliency
                else None
            )

    def begin_owned_operation(
        self,
        command: Command | Any,
    ) -> OwnedOperationSnapshot:
        """Allocate lock-independent identity before scheduling product work."""
        name = command_name(command)
        if (
            name is not CommandName.STOP_TRAINING
            and command_access(command, name) == "mutation"
        ):
            # A saturated UI worker pool must not defer a known conflict to a
            # later, idle Study. Actual execution still repeats admission.
            if self.study._application_writer.locked():
                raise PreconditionError(_BUSY_MESSAGE)
            if reason := self._background_blocker(
                name, self._view_coordinator.committed_state()
            ):
                raise PreconditionError(reason)
        kind, cancellable = self._owned_work_policy(command)
        return self.owned_work.begin(
            kind,
            cancellable=cancellable,
            command_identity=name.value,
        )

    def cancel_owned_operation(self, operation_id: str) -> bool:
        """Request cooperative cancellation without acquiring the command lock."""
        return self.owned_work.cancel(operation_id)

    def get_owned_operation(self, operation_id: str) -> OwnedOperationSnapshot:
        """Return immutable operation truth without acquiring the command lock."""
        return self.owned_work.snapshot(operation_id)

    def get_active_owned_operation(
        self,
        kind: OwnedWorkKind,
    ) -> OwnedOperationSnapshot | None:
        """Return the oldest active operation of one product work kind."""
        return self.owned_work.first_active(kind)

    def fail_owned_operation(
        self,
        operation_id: str,
        *,
        message: str,
    ) -> OwnedOperationSnapshot:
        """Terminate work that could not be scheduled by its UI owner."""
        return self.owned_work.fail(operation_id, message=message)

    def cancel_all_owned_operations(self) -> tuple[str, ...]:
        """Cancel every cooperative operation without taking the command lock."""
        return self.owned_work.cancel_all()

    def _execute_stop_training_control(
        self,
        command: StopTrainingCommand,
    ) -> CommandResult:
        """Request training cancellation without queueing behind product work."""
        # Use the runtime directly so a cold stop never waits for Torch imports.
        # Only the terminal observer publishes state or changes command errors.
        before = self._view_coordinator.committed_state()
        name = CommandName.STOP_TRAINING.value
        try:
            validated_command_name(command)
            stopped = self.training_runtime.stop_training(
                wait_timeout=command.wait_timeout, expected_run=command.expected_run
            )
            if command.expected_run is not None and stopped is None:
                return rejected_precondition(
                    command_name=name,
                    message=(
                        "The confirmed training run is no longer running "
                        "or already has a stop request."
                    ),
                    state=before,
                    diagnostics={
                        "stale_confirmation": True,
                        "expected_training_run": command.expected_run.to_dict(),
                        "control_path": "lock_independent",
                        "state_preserved": True,
                    },
                )
            outcome = self.training_runtime.terminal_outcome()
            run = command.expected_run or outcome.run
            state = (
                outcome.state if outcome.run == run else TrainingOutcomeState.UNKNOWN
            )
            message = "Training stopped." if stopped else "Training stop requested."
            diagnostics = {
                "stopped": bool(stopped),
                "wait_timeout": command.wait_timeout,
                "terminal_outcome": state.value,
                "training_run": run.to_dict() if run is not None else None,
                "control_path": "lock_independent",
                "state_publication_deferred": True,
            }
        except Exception as exc:
            error = map_exception(exc)
            error.diagnostics.update(
                control_path="lock_independent",
                exception_type=safe_exception_type_name(exc),
                state_preserved=True,
            )
            return error.to_result(name, before, ChangedState())

        return CommandResult.success_result(
            command_name=name,
            message=message,
            state=before,
            changed_state=ChangedState(),
            diagnostics=diagnostics,
        )

    def _owned_rejection(
        self,
        command: Command,
        outcome: OwnedOperationClaimError | OwnedOperationSnapshot,
    ) -> CommandResult:
        """A rejected claim or cooperative cancellation preserves committed state."""
        if isinstance(outcome, OwnedOperationClaimError):
            message = "The scheduled operation could not be admitted."
            error_type = ErrorType.PRECONDITION
            details: dict[str, object] = {
                "operation_id": outcome.operation_id,
                "operation_claim_rejected": True,
                "operation_claim_reason": outcome.reason,
                "state_preserved": True,
            }
            if outcome.snapshot is not None:
                details.update(owned_operation_diagnostics(outcome.snapshot))
        else:
            message = "The operation was cancelled."
            error_type = ErrorType.CANCELLED
            details = {
                **owned_operation_diagnostics(outcome),
                "operation_cancelled": True,
                "state_preserved": True,
            }
        return CommandResult.failure_result(
            command_name=self._command_identity(command),
            message=message,
            state=self._view_coordinator.committed_state(),
            changed_state=ChangedState(),
            error_type=error_type,
            recoverable=True,
            diagnostics=details,
        )

    @staticmethod
    def _command_identity(command: Command) -> str:
        try:
            return command_name(command).value
        except Exception:
            return _UNRECOGNIZED_COMMAND_NAME

    @staticmethod
    def _owned_work_policy(command: Command) -> tuple[OwnedWorkKind, bool]:
        """Return the task category and whether a pending operation can be cancelled."""
        if isinstance(command, DiscoveryCommand):
            return OwnedWorkKind.IMPORT_REVIEW, True
        if isinstance(command, ApplyInterpretationCommand):
            return OwnedWorkKind.IMPORT_APPLY, True
        if isinstance(command, PreprocessCommand):
            return OwnedWorkKind.PREPROCESS, True
        if isinstance(command, CreateEpochCommand):
            return OwnedWorkKind.EPOCH, True
        if isinstance(command, (TrainCommand, StopTrainingCommand)):
            return OwnedWorkKind.TRAINING, not isinstance(command, StopTrainingCommand)
        if isinstance(command, EvaluateCommand):
            return OwnedWorkKind.EVALUATION, True
        if isinstance(command, SaliencyCommand):
            return OwnedWorkKind.SALIENCY, True
        if isinstance(command, VisualizeCommand):
            return OwnedWorkKind.RENDER, True
        return OwnedWorkKind.COMMAND, False

    def _publish_committed_view(self) -> bool:
        """Deliver unseen committed truth and retry unacknowledged revisions."""
        for peer in self._peers:
            if peer is not self:
                peer._deliver_committed_view()
        return self._deliver_committed_view()

    def _deliver_committed_view(self) -> bool:
        shutdown = self.shutdown_lifecycle.snapshot()
        if shutdown.stopping or self.study._publication_deferred:
            return False
        publisher = self._view_event_publisher
        return publisher.has_delivered_revision(
            self._view_coordinator.revision
        ) or publisher.publish(self._view_coordinator.committed())

    def acknowledge_view_publication_delivery(
        self,
        revision: int,
        *,
        owner: object | None = None,
    ) -> bool:
        """Acknowledge that a product consumer rendered one publication revision."""
        acknowledged = self._view_event_publisher.acknowledge(revision, owner=owner)
        if acknowledged:
            self.training_publications.retry_training_terminal_delivery()
        return acknowledged

    def require_visible_view_publication_acknowledgement(self, owner: object) -> None:
        """Claim desktop-visible acknowledgement ownership from now on."""
        self._view_event_publisher.require_acknowledging_subscriber(owner)

    def _retry_failed_manual_saliency_delivery(
        self,
        result: CommandResult,
        batch_generation: int,
    ) -> CommandResult:
        """Retry one failed manual saliency observer delivery after batch flush."""
        if not result.ok or result.diagnostics.get("action") != "configure":
            return result
        if (
            self.visualization.consume_batched_delivery(
                "saliency_changed", batch_generation
            )
            is not False
        ):
            return result
        retry_delivered = self.visualization.notify("saliency_changed") is not False
        diagnostics = {
            **result.diagnostics,
            "view_notification_retry_attempted": True,
            "view_notification_delivered": retry_delivered,
        }
        if not retry_delivered:
            diagnostics["view_refresh_error"] = (
                "Saliency changed, but the visualization observer rejected both "
                "delivery attempts."
            )
            logger.error(diagnostics["view_refresh_error"])
        return replace(result, diagnostics=diagnostics)

    def _execute_training(
        self,
        command: TrainCommand,
        name: CommandName,
        expected_generation: int | None,
        startup: ExitStack,
        operation_id: str | None,
    ) -> CommandResult:
        """Serialize startup but wait for worker completion outside both locks."""
        with startup:
            if (
                not self.training.is_training()
                and not self.training.wait_until_restart_safe(
                    timeout=_TRAINING_RESTART_SAFETY_WAIT_SECONDS,
                )
            ):
                return self._training_restart_pending_result()
            result = self._execute_serialized(
                command, name, "mutation", expected_generation
            )
            deferred = (
                not command.interactive
                and result.ok
                and result.diagnostics.get("synchronous_completion_deferred") is True
            )

        if operation_id is not None and result.ok:
            run = result.state.training.terminal_outcome.run
            if run is not None:
                self.owned_work.on_cancel(
                    operation_id,
                    lambda: self.training_runtime.stop_training(
                        wait_timeout=0.0, expected_run=run
                    ),
                )
        if deferred:
            result = self._complete_deferred_training(result)
        self._retry_training_delivery()
        if command.interactive or not result.ok:
            return result
        return synchronous.verify_delivery(
            result,
            lambda generation: self.wait_for_background_tasks(
                timeout=_SYNCHRONOUS_BACKGROUND_WAIT_SECONDS,
                training_handoff_generation=generation,
            ),
        )

    def _retry_training_delivery(self) -> None:
        if self.shutdown_lifecycle.is_closed:
            return
        try:
            self.training_publications.retry_training_terminal_delivery()
        except Exception:
            logger.exception("Could not retry retained terminal training publication")

    def _execute_evaluation_summary_two_phase(
        self,
        command: EvaluateCommand,
        name: CommandName,
        identity: EvaluationSummaryIdentity,
        expected_publication_generation: int | None,
    ) -> CommandResult:
        """Capture a summary target, inspect its model unlocked, then verify."""
        with ExitStack() as scope:
            admission = self._admit(
                scope,
                command,
                name,
                "query",
                expected_publication_generation,
                stage="Admitting Evaluation model summary",
            )
            if isinstance(admission, CommandResult):
                return admission
            before_publication = admission.publication
            try:
                self._ensure_command_allowed(command, admission)
                training_boundary = self.state_snapshot.verified_training_read(
                    before_publication.training_boundary
                )
                preparation = self.analysis.prepare_evaluate(identity)
                self.state_snapshot.verified_training_read(training_boundary)
            except Exception as exc:
                return self._handler_failure_result(admission, exc)

        owned_work_checkpoint("Preparing Evaluation model summary")
        inspection = self.analysis.build_prepared_model_summary(preparation)
        owned_work_checkpoint("Evaluation model summary prepared")

        owned_work_checkpoint("Admitting Evaluation model summary publication")
        with ExitStack() as scope:
            if not self._enter_command_boundary(scope, "query"):
                return self._busy_result(name)
            rejection = self._shutdown_rejection(command, mutation=True)
            if rejection is not None:
                return rejection
            publication = self._view_coordinator.committed_summary()
            try:
                boundary = self.state_snapshot.capture_training_read_boundary()
                result = None
                if (
                    publication.usable
                    and boundary.stable
                    and boundary.trainer_identity == training_boundary.trainer_identity
                ):
                    result = self.analysis.revalidate_prepared_evaluate(
                        command, preparation, inspection
                    )
                if result is None:
                    return self._stale_evaluation_summary_result(
                        before_publication=before_publication,
                        current_publication=publication,
                        before_boundary=training_boundary,
                        current_boundary=boundary,
                    )
                # Updates during detached inspection may be unrelated. The final
                # catalog itself must come from one stable training generation.
                self.state_snapshot.verified_training_read(boundary)
            except OwnedOperationCancelledError:
                raise
            except Exception as exc:
                return self._handler_failure_result(
                    replace(
                        admission, before=publication.state, publication=publication
                    ),
                    exc,
                )
            message, diagnostics = result
            return CommandResult.success_result(
                command_name=name.value,
                message=message,
                state=publication.state,
                changed_state=ChangedState(),
                diagnostics={
                    **diagnostics,
                    **training_read_diagnostics(boundary),
                    "evaluation_publication_generation": publication.generation,
                    "evaluation_publication_revision": publication.revision,
                },
            )

    def _stale_evaluation_summary_result(
        self,
        *,
        before_publication: ApplicationViewPublication,
        current_publication: ApplicationViewPublication,
        before_boundary: TrainingReadBoundary,
        current_boundary: TrainingReadBoundary,
    ) -> CommandResult:
        """Reject detached model text after its application identity changed."""
        message = (
            "Evaluation results changed while the model summary was prepared. "
            "Refresh Evaluation and try again."
        )
        return rejected_precondition(
            command_name=CommandName.EVALUATE.value,
            message=message,
            state=current_publication.state,
            diagnostics={
                "stale_evaluation_summary": True,
                "state_preserved": True,
                "retryable": True,
                "expected_publication_generation": before_publication.generation,
                "current_publication_generation": current_publication.generation,
                "expected_publication_revision": before_publication.revision,
                "current_publication_revision": current_publication.revision,
                "publication_usable": current_publication.usable,
                "training_state_changed": (
                    current_boundary != before_boundary or not current_boundary.stable
                ),
                **training_change_diagnostics(before_boundary, current_boundary),
            },
        )

    def _command_publication(self, access: CommandAccess) -> ApplicationViewPublication:
        """Writes may need the full publication to verify a rollback."""
        if access == "query":
            return self._view_coordinator.committed_summary()
        return self._view_coordinator.committed()

    def _admit(
        self,
        scope: ExitStack,
        command: Command,
        name: CommandName,
        access: CommandAccess,
        expected_generation: int | None,
        *,
        stage: str = "Product command admitted",
        preparing: bool = False,
        reviewed_revision: int | None = None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None = None,
    ) -> _Admission | CommandResult:
        """Hold admission through the caller's locked phase only."""
        if not self._enter_command_boundary(scope, access):
            return self._busy_result(name)
        owned_work_checkpoint(stage)
        rejection = self._shutdown_rejection(command, mutation=True)
        if rejection is not None:
            return rejection
        # Detached EEG work must retain the exact original publication for
        # _begin_preparation's state comparison and its later commit check.
        reviewed = self._command_publication(access) if preparing else None
        rejection = self._expected_publication_rejection(
            command, expected_generation, reviewed
        )
        if rejection is not None and not (
            reviewed is not None
            and self._reviewed_transition(
                command,
                reviewed,
                expected_generation,
                reviewed_revision,
                reviewed_preprocess_boundary,
            )
        ):
            return rejection
        before = self._state_before_command(name, access)
        if isinstance(before, CommandResult):
            return before
        if reviewed is None:
            reviewed = self._command_publication(access)
            rejection = self._expected_publication_rejection(
                command, expected_generation, reviewed
            )
            if rejection is not None:
                return rejection
        if access == "mutation" and (blocker := self._background_blocker(name, before)):
            return self._busy_result(name, blocker, before)
        return _Admission(name, access, before, reviewed)

    def _reviewed_transition(
        self,
        command: Command,
        publication: ApplicationViewPublication,
        expected_generation: int | None,
        reviewed_revision: int | None,
        reviewed_boundary: PreparedCommandBoundary | None,
    ) -> bool:
        if isinstance(command, ApplyInterpretationCommand):
            return self._is_reviewed_montage_transition(
                publication, expected_generation, reviewed_revision
            )
        return (
            expected_generation is not None
            and isinstance(command, (PreprocessCommand, CreateEpochCommand))
            and reviewed_channel_selection_matches(
                command,
                expected_generation=expected_generation,
                reviewed_boundary=reviewed_boundary,
                publication=publication,
            )
        )

    def _begin_preparation(
        self, command: _PreparedCommand, call: _Admission
    ) -> _Preparation | CommandResult:
        """Capture the verified inputs before detached EEG work."""
        before, publication = call.before, call.publication
        if not publication.usable or publication.state != before:
            return self._stale_prepared_result(command, publication)
        try:
            self._ensure_command_allowed(command, call)
            boundary = PreparedCommandBoundary(
                publication_generation=publication.generation,
                publication_revision=publication.revision,
                state=before,
            )
            if isinstance(command, DiscoveryCommand):
                return self.interpretation.begin_interpretation_discovery(
                    command, application_boundary=boundary
                )
            if isinstance(command, ApplyInterpretationCommand):
                return self.interpretation.begin_apply_interpretation(
                    command, application_boundary=boundary
                )
            return self.preprocess_commands.begin_prepared_command(
                command, application_boundary=boundary
            )
        except Exception as exc:
            return self._handler_failure_result(call, exc)

    def _execute_prepared_command(
        self,
        command: _PreparedCommand,
        name: CommandName,
        access: CommandAccess,
        expected_generation: int | None,
        reviewed_revision: int | None,
        reviewed_preprocess_boundary: PreparedCommandBoundary | None,
    ) -> CommandResult:
        """Admit and publish under lock, preparing EEG data outside it."""
        admission, checking, committing = _preparation_stages(command)
        with ExitStack() as scope:
            admitted = self._admit(
                scope,
                command,
                name,
                access,
                expected_generation,
                stage=admission,
                preparing=True,
                reviewed_revision=reviewed_revision,
                reviewed_preprocess_boundary=reviewed_preprocess_boundary,
            )
            if isinstance(admitted, CommandResult):
                return admitted
            plan = self._begin_preparation(command, admitted)
            if isinstance(plan, CommandResult):
                return plan

        commit = self._prepare_commit(plan)

        with ExitStack() as scope:
            if not self._enter_command_boundary(scope, access):
                return self._busy_result(name)
            if not isinstance(commit, Exception):
                owned_work_checkpoint(checking)
                rejection = self._shutdown_rejection(command, mutation=True)
                if rejection is not None:
                    return rejection
            state = self._state_before_command(name, access)
            if isinstance(state, CommandResult):
                return state
            publication = self._command_publication(access)
            current = self._preparation_is_current(plan, state, publication)
            admitted = replace(admitted, before=state, publication=publication)
            if isinstance(commit, Exception):
                return self._handler_failure_result(
                    admitted, commit, superseded=not current
                )
            # Only a successful, reviewed import may cross this montage update.
            if not current and not (
                isinstance(command, ApplyInterpretationCommand)
                and state == publication.state
                and self._is_reviewed_montage_transition(
                    publication, expected_generation, reviewed_revision
                )
            ):
                return self._stale_prepared_result(
                    command, publication, plan.application
                )
            # Catalog discovery is a read. It must not invalidate an open review.
            return self._run_admitted(
                command,
                admitted,
                commit,
                stale_reason=committing,
            )

    def _prepare_commit(
        self, plan: _Preparation
    ) -> Callable[[], HandlerResult] | Exception:
        """Check freshness before committing or reporting a preparation failure."""
        try:
            if isinstance(plan, InterpretationDiscoveryPlan):
                discovery = self.interpretation.prepare_interpretation_discovery(plan)

                def commit_discovery() -> HandlerResult:
                    return self.interpretation.commit_prepared_interpretation_discovery(
                        discovery
                    )

                return commit_discovery
            if isinstance(plan, PreprocessMutationPlan):
                transform = self.preprocess_commands.prepare_command(plan)
                return lambda: self.preprocess_commands.commit_prepared_command(
                    transform
                )
            recordings = self.interpretation.prepare_apply_interpretation(plan)
            return lambda: self.interpretation.commit_prepared_apply_interpretation(
                recordings
            )
        except Exception as exc:
            return exc

    @staticmethod
    def _stale_prepared_result(
        command: _PreparedCommand,
        publication: ApplicationViewPublication,
        prepared: PreparedCommandBoundary | None = None,
    ) -> CommandResult:
        """Report a stale admission or commit against the current publication."""
        if isinstance(command, ApplyInterpretationCommand):
            diagnostic = "stale_prepared_interpretation_apply"
            message = (
                "Application state changed before Data Import could start. "
                "Review the current interpretation and retry."
                if prepared is None
                else "Application state changed while EEG recordings were prepared. "
                "Review the current Data Import choices and retry."
            )
        elif isinstance(command, DiscoveryCommand):
            diagnostic = "stale_prepared_interpretation_discovery"
            message = (
                "Application state changed before Data Import discovery could start. "
                "Review the current workflow and retry."
                if prepared is None
                else "Application state changed while Data Import discovery "
                "was prepared. "
                "Review the current workflow and retry."
            )
        else:
            diagnostic = "stale_prepared_preprocess"
            message = (
                "Application state changed before EEG preprocessing could start. "
                "Review the current data and retry."
                if prepared is None
                else "Application state changed while EEG preprocessing was prepared. "
                "Review the current data and retry."
            )
        diagnostics: dict[str, Any] = {diagnostic: True, "state_preserved": True}
        if prepared is not None or not isinstance(command, ApplyInterpretationCommand):
            diagnostics.update(
                expected_publication_generation=(
                    prepared.publication_generation
                    if prepared
                    else publication.generation
                ),
                current_publication_generation=publication.generation,
                expected_publication_revision=(
                    prepared.publication_revision if prepared else publication.revision
                ),
                current_publication_revision=publication.revision,
                publication_usable=publication.usable,
            )
        return rejected_precondition(
            command_name=command_name(command).value,
            message=message,
            state=publication.state,
            diagnostics=diagnostics,
        )

    def _preparation_is_current(
        self,
        plan: _Preparation,
        state: ApplicationStateSnapshot,
        publication: ApplicationViewPublication,
    ) -> bool:
        if not publication.usable or publication.state != state:
            return False
        if isinstance(plan, InterpretationDiscoveryPlan):
            return self.interpretation.discovery_plan_is_current(plan)
        return publication.matches_boundary(plan.application) or (
            isinstance(plan, PreprocessMutationPlan)
            and only_montage_preparation_status_changed(plan.application.state, state)
        )

    def _is_reviewed_montage_transition(
        self,
        publication: ApplicationViewPublication,
        expected_generation: int | None,
        reviewed_revision: int | None,
    ) -> bool:
        """Recognize only the verified worker publication directly after this review."""
        return (
            publication.usable
            and expected_generation is not None
            and reviewed_revision is not None
            and publication.generation == expected_generation + 1
            and publication.revision == reviewed_revision + 1
            and publication.revision == self._recordings.montage_only_revision
        )

    def _complete_deferred_training(self, started: CommandResult) -> CommandResult:
        """Wait unlocked, then verify the terminal result under the Study lock."""
        if self.is_closed:
            return synchronous.closed_completion_result(started)
        outcome = synchronous.wait_for_completion(
            started,
            self.training_runtime,
            self.training,
            self.training_publications.retry_training_terminal_delivery,
        )
        with self._command_lock:
            if self.is_closed:
                return synchronous.closed_completion_result(started)
            completed = self._complete_synchronous_training(outcome, started.state)
        return synchronous.merge_result_envelopes(started, completed)

    def _complete_synchronous_training(
        self, outcome: str | Exception, before: ApplicationStateSnapshot
    ) -> CommandResult:
        # Compare to the run that started, but verify rollback against the view
        # committed when the worker handed back control.
        call = _Admission(
            CommandName.TRAIN, "mutation", before, self._view_coordinator.committed()
        )
        if isinstance(outcome, Exception):
            return self._handler_failure_result(call, outcome)
        try:
            result = self.training_commands.complete_synchronous_training(
                outcome, expected_run=before.training.terminal_outcome.run
            )
            return self._finish_mutation(call, result)
        except Exception as exc:
            return self._handler_failure_result(call, exc)

    def _training_restart_pending_result(self) -> CommandResult:
        """Return a retryable result when terminal monitor cleanup is incomplete."""
        state = self._view_coordinator.committed_state()
        message = (
            "The previous training run is still finalizing. Retry after its final "
            "status is published."
        )
        return rejected_precondition(
            command_name=CommandName.TRAIN.value,
            message=message,
            state=state,
            diagnostics={"training_restart_pending": True},
        )

    def _execute_serialized(
        self,
        command: Command,
        name: CommandName,
        access: CommandAccess,
        expected_generation: int | None,
    ) -> CommandResult:
        """Check the reviewed publication before refreshing mutable Study state."""
        # Release a scheduled saliency worker only after leaving the command lock.
        with ExitStack() as worker, ExitStack() as scope:
            admission = self._admit(scope, command, name, access, expected_generation)
            if isinstance(admission, CommandResult):
                return admission
            if (
                isinstance(command, SaliencyCommand)
                and access == "mutation"
                and admission.publication.usable
            ):
                self._bind_saliency_run(
                    worker, admission.before.evaluation.finished_runs
                )
            return self._run_admitted(command, admission)

    def _bind_saliency_run(self, worker: ExitStack, finished_runs: int) -> None:
        """Bind the run that was current at admission, preserving automatic targets."""
        if finished_runs <= 0 or current_post_training_saliency_target() is not None:
            return
        outcome = self.training_runtime.terminal_outcome()
        if outcome.state is TrainingOutcomeState.COMPLETED and outcome.run is not None:
            target = PostTrainingSaliencyTarget(
                run=outcome.run, finished_runs_after=finished_runs
            )
            worker.enter_context(post_training_saliency_target(target))

    def _expected_publication_rejection(
        self,
        command: Command,
        expected_generation: int | None,
        publication: ApplicationViewPublication | None = None,
    ) -> CommandResult | None:
        """Check generation-bound commands against the committed view they consume."""
        if expected_generation is None:
            return None
        if publication is None:
            publication = self._view_coordinator.committed_summary()
        if (
            isinstance(expected_generation, bool)
            or not isinstance(expected_generation, int)
            or expected_generation < 0
        ):
            raise ValueError(
                "Expected publication generation must be a non-negative integer."
            )
        if publication.usable and publication.generation == expected_generation:
            return None
        name = self._command_identity(command)
        message = (
            "Workflow state changed while this confirmed action was pending. "
            "Review the action again before continuing."
            if publication.usable
            else (
                "Workflow state is unavailable. Review the action again after "
                "it recovers."
            )
        )
        return rejected_precondition(
            command_name=name,
            message=message,
            state=publication.state,
            diagnostics={
                "stale_publication": True,
                "publication_usable": publication.usable,
                "expected_publication_generation": expected_generation,
                "current_publication_generation": publication.generation,
                "view_verified": publication.verified,
                "view_stale": publication.stale,
            },
        )

    def request_shutdown_fence(self) -> None:
        """Atomically reject new mutations without waiting for command execution."""
        self.shutdown_lifecycle.request_fence(self.publication_lifecycle)
        self.training_resource_preview.begin_close()
        self.cancel_all_owned_operations()

    def release_shutdown_fence(self) -> bool:
        """Reopen admission and reconcile state hidden by the shutdown fence."""
        released = self.shutdown_lifecycle.release_fence(self.publication_lifecycle)
        if released:
            self.training_resource_preview.cancel_close()
        return released

    def _shutdown_fence_rejection(self, command: Command) -> CommandResult:
        """Return a structured rejection for commands denied at admission time."""
        name = self._command_identity(command)
        state, _ = self._read_state_or_fallback()
        return rejected_precondition(
            command_name=name,
            message=_CLOSING_MESSAGE,
            state=state,
            diagnostics={"shutdown_fenced": True},
        )

    def _invalidate_import_review(self, edit: TableEdit | None) -> bool:
        review = self._recordings.interpretation
        return bool(review and review.invalidate_for_legacy_raw_mutation(edit))

    def _run_admitted(
        self,
        command: Command,
        call: _Admission,
        prepared: Callable[[], HandlerResult] | None = None,
        *,
        training_boundary: TrainingReadBoundary | None = None,
        stale_reason: str = "Application state is changing while a command is running.",
    ) -> CommandResult:
        """Run policy and execution against the same admitted state and publication."""
        with ExitStack() as publication:
            try:
                self._ensure_command_allowed(command, call)
                if call.access == "query":
                    message, diagnostics = self._read_command(
                        command, call, training_boundary, prepared
                    )
                    return CommandResult.success_result(
                        call.name.value,
                        message,
                        call.before,
                        ChangedState(),
                        diagnostics,
                    )

                publication.enter_context(self._view_coordinator.mutation(stale_reason))
                with self.study._defer_publication(mutating=True):
                    result = (
                        prepared()
                        if prepared is not None
                        else self._dispatch_mutation(command, call)
                    )
                    message, diagnostics = unpack_handler_result(result)
                    diagnostics = self.bids_montage_preparation.after_command(
                        loaded_recordings=self.dataset.get_loaded_data_list,
                        name=call.name,
                        diagnostics=diagnostics,
                    )
                return self._finish_mutation(call, (message, diagnostics))
            except Exception as exc:
                return self._handler_failure_result(call, exc)

    def _read_command(
        self,
        command: Command,
        call: _Admission,
        training_boundary: TrainingReadBoundary | None,
        prepared: Callable[[], HandlerResult] | None,
    ) -> tuple[str, dict[str, Any]]:
        name = call.name
        before, publication = call.before, call.publication
        # Policy runs between admission and the handler. A training update at
        # either end of a live catalog read must invalidate the whole result.
        if name in {CommandName.EVALUATE, CommandName.VISUALIZE}:
            training_boundary = publication.training_boundary
        if training_boundary is not None:
            self.state_snapshot.verified_training_read(training_boundary)
        if prepared is not None:
            handler_result = prepared()
        elif isinstance(command, VisualizeCommand):
            handler_result = self.analysis.handle_visualize(command, before)
        elif isinstance(command, SaliencyCommand):
            handler_result = self.analysis.saliency_summary(
                before, saliency_busy=self.training_runtime.has_active_saliency_work()
            )
        else:
            handler_result = self.analysis.handle_evaluate(command)
        message, diagnostics = unpack_handler_result(handler_result)
        if training_boundary is not None:
            after = self.state_snapshot.verified_training_read(training_boundary)
            diagnostics = {**diagnostics, **training_read_diagnostics(after)}
        if name is CommandName.EVALUATE:
            diagnostics["evaluation_publication_generation"] = publication.generation
        elif name is CommandName.VISUALIZE:
            diagnostics["visualization_publication_generation"] = publication.generation
        return message, diagnostics

    def _refresh_montage_candidate(self) -> None:
        """Project the staged candidate on initial promotion and recovery."""
        epoch = self.study.epoch_data
        with ExitStack() as rollback:
            if epoch is not None:
                rollback.callback(
                    setattr, epoch, "channel_position", epoch.channel_position
                )
            try:
                self.bids_montage_preparation.project_to_epoch(epoch)
            except Exception:
                self._view_coordinator.mark_stale(
                    "Electrode layout verification failed."
                )
                raise
            if not self._view_coordinator.refresh_strict().state_reliable:
                raise RuntimeError(
                    "The projected electrode layout could not be verified."
                )
            rollback.pop_all()

    def _commit_bids_montage_publication(
        self,
        work: MontagePreparationWork,
        snapshot: MontagePreparationSnapshot,
    ) -> None:
        """Commit optional geometry atomically with its application publication."""
        with self._command_lock:
            if self.shutdown_lifecycle.snapshot().closing:
                return
            before = self._view_coordinator.committed()
            promoted = self.bids_montage_preparation.promote_result(
                work,
                snapshot,
                refresh_candidate=self._refresh_montage_candidate,
            )
            if not promoted:
                return
            publication = self._view_coordinator.committed()
            if (
                before.usable
                and publication.usable
                and before.training_boundary == publication.training_boundary
                and before.training_history == publication.training_history
                and before.data_summary_rows == publication.data_summary_rows
                and only_montage_preparation_status_changed(
                    before.state, publication.state
                )
            ):
                self._recordings.montage_only_revision = publication.revision
        self._publish_committed_view()

    @staticmethod
    def _is_control_flow_failure(name: CommandName, error: ApplicationError) -> bool:
        """Only these outcomes may restore a verified, unchanged publication."""
        schedule = error.diagnostics.get("post_training_saliency_schedule")
        stale = (
            name is CommandName.SALIENCY
            and isinstance(schedule, dict)
            and schedule.get("disposition") == "stale"
        )
        return (
            error.error_type in {ErrorType.CONFIRMATION_REQUIRED, ErrorType.CANCELLED}
            or stale
        )

    def _handler_failure_result(
        self, call: _Admission, exc: Exception, *, superseded: bool = False
    ) -> CommandResult:
        """Map one handler failure and fail closed when post-state is uncertain."""
        name, before_publication = call.name, call.publication
        before = before_publication.state if superseded else call.before
        error = map_exception(exc)
        if not superseded and error.error_type is ErrorType.INTERNAL:
            logger.error("%s command failed unexpectedly", name.value, exc_info=exc)
        diagnostics = error.diagnostics
        diagnostics.update(
            exception_type=safe_exception_type_name(exc),
            handler_error_type=error.error_type.value,
            handler_error_message=str(error),
            handler_error_recoverable=error.recoverable,
        )

        if superseded:
            diagnostics["detached_prepare_failed_after_concurrent_change"] = True
        elif call.access == "query":
            diagnostics["read_only_query"] = True
        elif not self._is_control_flow_failure(name, error):
            return self._finish_mutation(call, error)
        else:
            # Cancellation alone does not prove rollback. Only a verified
            # restoration can confirm the state-preserved claim.
            diagnostics["state_preserved"] = False
            try:
                restored, unchanged = (
                    self._view_coordinator.restore_control_flow_if_unchanged(
                        before_publication
                    )
                )
            except Exception as refresh_error:
                return self._post_state_verification_failure_result(
                    name=name,
                    state=self._state_fallback(refresh_error),
                    diagnostics=diagnostics,
                    error=refresh_error,
                )
            if not unchanged:
                return self._finish_mutation(call, error)
            before = restored
            diagnostics["control_flow_outcome"] = True

        diagnostics.update(
            state_preserved=True,
            publication_generation=before_publication.generation,
            publication_revision=before_publication.revision,
        )
        if superseded and error.error_type is ErrorType.CANCELLED:
            diagnostics["control_flow_outcome"] = True
        return error.to_result(name.value, before, ChangedState())

    def _finish_mutation(
        self,
        call: _Admission,
        outcome: tuple[str, dict[str, Any]] | ApplicationError,
    ) -> CommandResult:
        """Verify once after every possible write, including partial failures."""
        name, before = call.name, call.before
        if isinstance(outcome, ApplicationError):
            self._last_error = outcome.snapshot()
            diagnostics = outcome.diagnostics
        else:
            self._last_error = None
            diagnostics = outcome[1]
        after = self._verified_post_state(name, diagnostics)
        if isinstance(after, CommandResult):
            return after
        changed = ChangedState.between(before, after)
        # Reading or reporting an error cannot authorize another service's edits.
        if replace(changed, error_changed=False).any_changed():
            self._recordings.last_writer = ref(self)
        if isinstance(outcome, ApplicationError):
            if diagnostics.get("state_unknown"):
                read_errors = list(after.read_errors)
                if str(outcome) not in read_errors:
                    read_errors.append(str(outcome))
                after = replace(after, state_reliable=False, read_errors=read_errors)
                changed = replace(changed, state_unknown=True)
            return outcome.to_result(name.value, after, changed)

        if name in {
            CommandName.REVIEW_INTERPRETATION,
            CommandName.RELOAD_INTERPRETATION_RECIPE,
        }:
            publication = self._view_coordinator.committed_summary()
            diagnostics = {
                **diagnostics,
                "review_publication_generation": publication.generation,
                "review_publication_revision": publication.revision,
            }
        return CommandResult.success_result(
            name.value, outcome[0], after, changed, diagnostics
        )

    def _verified_post_state(
        self, name: CommandName, diagnostics: dict[str, Any]
    ) -> ApplicationStateSnapshot | CommandResult:
        """Require the same post-state proof after a handler succeeds or fails."""
        state, error = self._read_state_or_fallback()
        if (
            name is CommandName.SALIENCY
            and diagnostics.get("payload_type") == "saliency_configuration"
        ):
            diagnostics["saliency_available"] = (
                error is None
                and state.state_reliable
                and state.visualization.saliency_available
            )
        if error is None and state.state_reliable:
            return state
        return self._post_state_verification_failure_result(
            name=name, state=state, diagnostics=diagnostics, error=error
        )

    def _read_state_or_fallback(
        self,
    ) -> tuple[ApplicationStateSnapshot, Exception | None]:
        try:
            return self.get_state(), None
        except Exception as exc:
            return self._state_fallback(exc), exc

    def _post_state_verification_failure_result(
        self,
        *,
        name: CommandName,
        state: ApplicationStateSnapshot,
        diagnostics: dict[str, Any],
        error: Exception | None,
    ) -> CommandResult:
        error = error or RuntimeError(
            "; ".join(state.read_errors) or "updated application state is unreliable"
        )
        message = (
            "The action finished, but XBrainLab could not verify the updated state. "
            "Do not retry automatically; refresh or reset the session."
        )
        return self._unverified_state_result(
            name.value,
            state,
            message,
            {
                **diagnostics,
                "state_refresh_failed": True,
                "state_refresh_error": public_exception_message(error),
                "state_refresh_exception_type": safe_exception_type_name(error),
                "command_effect_may_have_applied": True,
            },
        )

    def _state_fallback(self, exc: Exception) -> ApplicationStateSnapshot:
        message = f"state snapshot unavailable: {public_exception_message(exc)}"
        return self._view_coordinator.committed_state().unavailable(message)

    def _state_before_command(
        self, name: CommandName, access: CommandAccess
    ) -> ApplicationStateSnapshot | CommandResult:
        """Only serialized recovery commands can proceed with an unknown state."""
        state, error = self._read_state_or_fallback()
        if not state.state_reliable and name in (
            CommandName.RESET_SESSION,
            CommandName.NEW_SESSION,
        ):
            # A broken EEG snapshot must not prevent recovery or authorize
            # interrupting an active training or saliency worker.
            try:
                self.training_runtime.begin_downstream_replacement()
            except PreconditionError as exc:
                return exc.to_result(name.value, state, ChangedState())
            except Exception as exc:
                error = exc
            else:
                return state
        if error is None:
            return state
        return self._unverified_state_result(
            name.value,
            state,
            f"Unable to verify application state: {map_exception(error)}",
            {
                "exception_type": safe_exception_type_name(error),
                "state_read_failed": True,
            },
            read_only=access == "query",
        )

    def _unverified_state_result(
        self,
        name: str,
        state: ApplicationStateSnapshot,
        message: str,
        diagnostics: dict[str, Any],
        *,
        read_only: bool = False,
    ) -> CommandResult:
        error = ApplicationError(
            message, ErrorType.INTERNAL, recoverable=False, diagnostics=diagnostics
        )
        if read_only:
            error.diagnostics["read_only_query"] = True
        else:
            self._last_error = error.snapshot()
        return error.to_result(
            name,
            replace(state, last_error=self._last_error, state_reliable=False),
            ChangedState(error_changed=not read_only, state_unknown=True),
        )

    def _dispatch_mutation(self, command: Command, call: _Admission) -> HandlerResult:
        """Only resolve a lazy handler after policy checks have succeeded."""
        name, before = call.name, call.before
        if isinstance(command, TableEdit):
            return self.data_table.apply(command, self._invalidate_import_review)
        if isinstance(command, ApplyMontageCommand):
            return self.bids_montage_preparation.apply_layout(
                command,
                epoch_data=self.study.epoch_data,
                raw_channels=before.raw.channels,
                has_trainer=self.training_runtime.has_trainer,
            )
        if isinstance(command, ResetPreprocessCommand):
            return self.preprocess_commands.reset_preprocess(before)
        if isinstance(command, (NewSessionCommand, ResetSessionCommand)):
            self.dataset.clean_dataset()
            self.training_runtime.clear_configuration()
            self.training_recommendation.clear()
            if review := self._recordings.interpretation:
                review.clear()
            if isinstance(command, NewSessionCommand):
                return "New session started.", {"single_session_backend": True}
            return "Session reset."
        if isinstance(command, SaveInterpretationRecipeCommand):
            return self.interpretation.handle_save_interpretation_recipe(command)
        if isinstance(command, ReloadInterpretationRecipeCommand):
            return self.interpretation.handle_reload_interpretation_recipe(command)
        if isinstance(command, PreprocessCommand):
            return self.preprocess_commands.handle_preprocess(command)
        if isinstance(command, SaveDatasetSplitCommand):
            return self.dataset_generation.handle_save_dataset_split(command)
        if isinstance(command, ClearDatasetsCommand):
            return self.dataset_generation.handle_clear_datasets(command)
        if isinstance(command, ConfigureTrainingCommand):
            return self.training_commands.handle_configure_training(command, before)
        if isinstance(command, TrainCommand):
            return self.training_commands.handle_train(command)
        if isinstance(command, DiscardTrainingPreparationCommand):
            return self.training_commands.handle_discard_training_preparation(command)
        if isinstance(command, ClearTrainingHistoryCommand):
            return self.training_commands.handle_clear_training_history(command, before)
        if isinstance(command, SaliencyCommand):
            return self.analysis.handle_saliency(command, before)
        raise ApplicationError(
            message=(
                f"{name.value} is reserved in the command contract but is "
                "not implemented by ApplicationService yet."
            ),
            error_type=ErrorType.UNSUPPORTED_COMMAND,
            recoverable=True,
        )

    def _ensure_command_allowed(self, command: Command, call: _Admission) -> None:
        # A close can race admission while the command lock is held.
        shutdown_fenced = self.shutdown_lifecycle.snapshot().fenced
        if shutdown_fenced and not isinstance(
            command,
            (QueryStateCommand, StopTrainingCommand),
        ):
            raise PreconditionError(_CLOSING_MESSAGE)
        ensure_command_allowed(
            command, call.before, call.publication, admitted_name=call.name
        )

    def _unsupported_command_result(self, exc: Exception) -> CommandResult:
        """An unrecognized input has no authority to mutate or refresh the Study."""
        error = ApplicationError(
            public_exception_message(exc),
            error_type=ErrorType.UNSUPPORTED_COMMAND,
            diagnostics={"exception_type": safe_exception_type_name(exc)},
        )
        return error.to_result(
            error.error_type.value,
            self._view_coordinator.committed_state(),
            ChangedState(),
        )
