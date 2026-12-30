"""Shared recording, split and projection dependencies of one live Study."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any
from weakref import ReferenceType

from XBrainLab.scripting.projection import project_python_script

from .bids_montage_coordinator import BidsMontagePreparationCoordinator
from .bids_montage_preparation import MontagePreparationSnapshot
from .data_table_service import DataTableCommandService
from .errors import PreconditionError
from .montage_preparation_lifecycle import MontagePreparationWork
from .pipeline_transaction import PipelineStateTransaction
from .preprocess_service import PreprocessCommandService
from .saliency_coverage import SaliencyCoverageProjector
from .state import DatasetStateSnapshot, ErrorSnapshot, InterpretationStateSnapshot
from .state_service import StateSnapshotService
from .training_recommendation import TrainingRecommendationService
from .training_runtime import StudyTrainingRuntime
from .view_publication import ApplicationViewCoordinator

if TYPE_CHECKING:
    from XBrainLab.backend.study import Study

    from .data_interpretation_service import DataInterpretationCommandService
    from .data_interpretation_state import ImportReplaySource
    from .dataset_generation_service import DatasetGenerationCommandService
    from .service import ApplicationService
    from .state import ApplicationStateSnapshot


SCRIPT_CHANGED = "The study changed. Review it before running the script."


class _StudySession:
    """One live Study's projections and command dependencies, independent of handles."""

    def __init__(self, study: Study) -> None:
        self.study = study
        self.members: tuple[ReferenceType[ApplicationService], ...] = ()
        self.last_writer: ReferenceType[ApplicationService] | None = None
        self.last_error: ErrorSnapshot | None = None
        self.montage_only_revision: int | None = None
        self.interpretation: DataInterpretationCommandService | None = None
        self.split: DatasetGenerationCommandService | None = None
        self.recommendation = TrainingRecommendationService()
        self.training_runtime = StudyTrainingRuntime(study)
        self.bids_montage_preparation = BidsMontagePreparationCoordinator(
            commit_publication=self.commit_montage,
        )
        dataset = study.dataset_state_service
        self.pipeline_transaction = PipelineStateTransaction(
            study,
            training_runtime=self.training_runtime,
        )
        self.data_table = DataTableCommandService(dataset=dataset)
        self.preprocess_commands = PreprocessCommandService(
            preprocess=study.preprocess_state_service,
            dataset=dataset,
            pipeline_transaction=self.pipeline_transaction,
            project_epoch=lambda: self.bids_montage_preparation.project_to_epoch(
                study.epoch_data
            ),
        )
        montage = self.bids_montage_preparation
        self.state_snapshot = StateSnapshotService(
            study=study,
            dataset=dataset,
            preprocess=study.preprocess_state_service,
            training_runtime=self.training_runtime,
            dataset_split_state=self._dataset_split_state,
            interpretation_snapshot=lambda: (
                self.interpretation.snapshot()
                if self.interpretation is not None
                else InterpretationStateSnapshot()
            ),
            saliency_coverage_projector=SaliencyCoverageProjector(),
            training_recommendation=self.recommendation,
            montage_snapshot_provider=montage.snapshot,
            effective_montage_provider=montage.effective_montage,
            bids_restore_available_provider=montage.can_restore_bids,
        )
        boundary = self.state_snapshot.capture_training_read_boundary
        self.views = ApplicationViewCoordinator(
            build_state=lambda boundary: self.state_snapshot.build(
                boundary=boundary, last_error=self.last_error
            ),
            build_data_summary_rows=dataset.get_active_data_rows,
            capture_training_boundary=boundary,
            generations=study._application_view_generations,
            training_snapshot_read=self.training_runtime.snapshot_read,
        )

    def _dataset_split_state(self, datasets: list[Any]) -> DatasetStateSnapshot:
        service = self.split
        if service is None:
            return DatasetStateSnapshot()
        return service.dataset_split_state(datasets)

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

    def review_commands(self) -> DataInterpretationCommandService:
        """Construct the real interpretation owner only when a workflow needs it."""
        from .data_interpretation_service import (  # noqa: PLC0415
            DataInterpretationCommandService,
        )

        if self.interpretation is None:
            self.interpretation = DataInterpretationCommandService(
                self.study.dataset_state_service,
                data_filepath=StateSnapshotService.data_filepath,
                pipeline_transaction=self.pipeline_transaction,
            )
        return self.interpretation

    def split_commands(self) -> DatasetGenerationCommandService:
        """Construct the split owner on first command, not on state reads."""
        from .dataset_generation_service import (  # noqa: PLC0415
            DatasetGenerationCommandService,
        )

        if self.split is None:
            self.split = DatasetGenerationCommandService(
                study=self.study,
                training=self.study.training_state_service,
                has_trainer=self.training_runtime.has_trainer,
                pipeline_transaction=self.pipeline_transaction,
                get_publication_generation=self.views._store.current_generation,
            )
        return self.split

    def project_script(
        self, state: ApplicationStateSnapshot
    ) -> tuple[str, str, ImportReplaySource | None]:
        """Project a locked study and retain only a recipe requiring external I/O."""
        loaded = self.study.loaded_data_list
        interpretation = self.interpretation
        origin = (
            interpretation.state.import_replay_source()
            if loaded and interpretation is not None
            else None
        )
        script, blocker = project_python_script(
            loaded,
            self.study.preprocessed_data_list,
            origin,
            state,
            self.training_runtime,
            self.bids_montage_preparation.effective_montage(),
        )
        needs_recipe = script and origin and origin.candidate.choices.get("recipe_id")
        return script, blocker, origin if needs_recipe else None

    def transfer_from(
        self,
        source: _StudySession,
        *,
        origin: ApplicationViewCoordinator,
        destination: ApplicationViewCoordinator,
    ) -> None:
        """Replace both live sessions or restore both publications on failure."""
        prior, incoming = destination.committed(), origin.committed()
        # Verify both live pipelines before transferring their contents.
        for views, publication in ((destination, prior), (origin, incoming)):
            _, matches = views.verify_unchanged(publication)
            if not matches:
                views.mark_stale(SCRIPT_CHANGED)
                raise PreconditionError(SCRIPT_CHANGED)
        prior_error = self.last_error
        with (
            self.study._defer_publication(mutating=True),
            source.study._defer_publication(mutating=True),
            destination.mutation("Publishing the completed Python study."),
        ):
            try:
                self._replace_pipeline(source, origin, destination)
            except BaseException:
                self.last_error = prior_error
                try:
                    _, restored = destination.restore_control_flow_if_unchanged(prior)
                    if not restored:
                        destination.refresh_opportunistic()
                finally:
                    # A second destination failure must not strand the source.
                    origin.restore_control_flow_if_unchanged(incoming)
                raise

    def _replace_pipeline(
        self,
        source: _StudySession,
        origin: ApplicationViewCoordinator,
        destination: ApplicationViewCoordinator,
    ) -> None:
        """Transfer the working pipeline while both studies defer notifications."""
        review = source.interpretation
        with (
            source.training_runtime.replace_study_training() as completed,
            self.training_runtime.replace_study_training(completed),
            self.recommendation.adopt_for_new_session(source.recommendation),
            (
                review.state.transfer_session_state()
                if review is not None
                else nullcontext()
            ) as incoming,
            ExitStack() as rollback,
        ):
            rollback.callback(setattr, self, "interpretation", self.interpretation)
            rollback.callback(setattr, self, "split", self.split)
            self.interpretation = self.split = None
            if incoming is not None:
                self.review_commands().state.publish_staged_session_state(incoming)

            exchange = self.bids_montage_preparation.exchange_completed_layout
            exchange(source.bids_montage_preparation)
            rollback.callback(exchange, source.bids_montage_preparation)

            split = source.split
            with self.pipeline_transaction.transfer_from(
                source.pipeline_transaction,
                adopt_split=partial(self.split_commands().adopt_study_split, split)
                if split is not None
                else None,
            ):
                self.last_error = None
                origin.mark_stale("The working session was transferred.")
                if not destination.refresh_strict().state_reliable:
                    raise PreconditionError(
                        "The completed Python study could not be verified."
                    )
            rollback.pop_all()
        source.interpretation = source.split = None
