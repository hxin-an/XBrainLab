"""Evaluation panel for viewing confusion matrices, metrics, and model summaries."""

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from PyQt6.QtCore import QSignalBlocker, Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.application import (
    EvaluateCommand,
    EvaluationCrossFoldIdentity,
    EvaluationPlanIdentity,
    EvaluationRenderPublication,
    EvaluationRenderRequest,
    EvaluationRunIdentity,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.errors import ApplicationError, PreconditionError
from XBrainLab.backend.application.owned_work import OwnedOperationCancelledError
from XBrainLab.backend.application.results import CommandResult
from XBrainLab.backend.application.serialization import serialize_json_value
from XBrainLab.backend.application.state import EvaluationStateSnapshot
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
)
from XBrainLab.backend.evaluation.results import EvaluationSelectionIdentity
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_capabilities import (
    ApplicationCommandPort,
    ApplicationPublicationSubscriptionPort,
    ApplicationUiRuntime,
    EvaluationQueryPort,
    application_ui_runtime,
    begin_evaluation_render_operation,
    cancel_application_operation,
    execute_application_command,
    execute_application_command_async,
    fail_application_operation,
    get_application_view_publication,
    run_evaluation_render_operation,
)
from XBrainLab.ui.application_publication_renderer import (
    ApplicationPublicationRenderLedger,
    is_valid_application_view_publication,
)
from XBrainLab.ui.components.info_panel import AggregateInfoPanel
from XBrainLab.ui.components.presentation import ElidingComboBox, ResponsiveControlsBar
from XBrainLab.ui.core.base_panel import BasePanel
from XBrainLab.ui.core.worker import PythonThreadWorker
from XBrainLab.ui.panels.evaluation.confusion_matrix import ConfusionMatrixWidget
from XBrainLab.ui.panels.evaluation.metrics_bar_chart import MetricsBarChartWidget
from XBrainLab.ui.panels.evaluation.metrics_table import MetricsTableWidget
from XBrainLab.ui.panels.evaluation.selection import (
    SPLIT_LABELS,
    EvaluationChoices,
    FoldGroup,
)
from XBrainLab.ui.styles.stylesheets import Stylesheets
from XBrainLab.ui.styles.theme import Theme

EVALUATION_LOAD_FAILED_TEXT = (
    "The Evaluation result could not be loaded. Refresh Evaluation and try again."
)
MODEL_SUMMARY_UNAVAILABLE_TEXT = (
    "Model summary unavailable for the selected run because its trained model "
    "artifact is not available. Train the run again or select another completed run."
)
MODEL_SUMMARY_DEFERRED_TEXT = "Open Model Summary to load model details."
MODEL_SUMMARY_PENDING_TEXT = "Model details are still being prepared..."
MODEL_SUMMARY_CROSS_FOLD_TEXT = (
    "Model details are available for an individual fold or run."
)
MODEL_SUMMARY_BACKGROUND_UNAVAILABLE_TEXT = (
    "Model summary could not start in the background. Try again after the current "
    "operation finishes."
)
MODEL_SUMMARY_LOAD_FAILED_TEXT = (
    "Model details could not be loaded. Select another completed run or "
    "reopen Evaluation to try again."
)
CHART_TABS_BREAKPOINT = 720
COMPACT_HEIGHT_BREAKPOINT = 600
INFO_SIDEBAR_WIDTH = 260
COMPACT_INFO_SIDEBAR_BREAKPOINT = 540
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _EvaluationPublicationSignature:
    """Application fields that can change Evaluation's rendered catalog."""

    usable: bool
    trainer_identity: str | None
    split_fingerprint: str | None
    split_revision: int | None
    training_boundary_stable: bool
    has_model: bool
    model_name: str | None
    model_params: str
    has_trainer: bool
    is_running: bool
    stable_catalog_generation: int | None
    plan_count: int
    run_count: int
    finished_run_count: int
    terminal_outcome: TrainingTerminalOutcome
    missing_requirements: tuple[str, ...]
    evaluation_state: EvaluationStateSnapshot


@dataclass(frozen=True, slots=True)
class _ModelSummaryRequest:
    sequence: int
    identity: EvaluationSummaryIdentity
    publication_generation: int | None


class EvaluationPanel(BasePanel):
    """Panel for analysing trained-model performance.

    Displays confusion matrices, per-class metric tables and bar charts,
    and textual model summaries.  Supports plan/run selection and
    percentage-toggle options.

    Attributes:
        model_combo: ``QComboBox`` for selecting a training fold/plan.
        run_combo: ``QComboBox`` for selecting an individual run or
            average.
        chk_percentage: ``QCheckBox`` toggling percentage display.
        matrix_widget: ``ConfusionMatrixWidget`` for the matrix plot.
        bar_chart: ``MetricsBarChartWidget`` for per-class bar chart.
        metrics_table: ``MetricsTableWidget`` for the metrics table.
        summary_text: ``QTextEdit`` displaying the model summary string.
        info_panel: ``AggregateInfoPanel`` in the sidebar.

    """

    def __init__(
        self,
        parent=None,
        *,
        query_port: EvaluationQueryPort | None = None,
        publication_port: ApplicationPublicationSubscriptionPort | None = None,
        action_port: ApplicationCommandPort | None = None,
    ):
        """Initialize the evaluation panel.

        Args:
            parent: Parent widget (typically the main window).
            query_port: Typed application publication/render query port.
            publication_port: Typed application publication subscription port.
            action_port: Typed Evaluation command port.

        """
        self._evaluation_summary: EvaluationChoices | None = None
        self._evaluation_error: str | None = None
        self._application_generation: int | None = None
        self._application_view_publication: ApplicationViewPublication | None = None
        self._last_application_revision = 0
        self._last_evaluation_publication_signature: (
            _EvaluationPublicationSignature | None
        ) = None
        self._evaluation_render: EvaluationRenderPublication | None = None
        self._model_summary_identity: EvaluationSummaryIdentity | None = None
        self._model_summary_text = ""
        self._model_summary_status: str | None = None
        self._model_summary_request_sequence = 0
        self._active_model_summary_request: _ModelSummaryRequest | None = None
        self._application_summary_dirty = True
        self._evaluation_render_worker: PythonThreadWorker | None = None
        self._evaluation_render_active_request: EvaluationRenderRequest | None = None
        self._evaluation_render_active_operation_id: str | None = None
        self._evaluation_render_pending_request: EvaluationRenderRequest | None = None
        self._evaluation_render_result_seen = False
        self._evaluation_render_shutdown_requested = False
        self._evaluation_render_cleaned_up = False
        self._info_in_chart_tabs = False

        super().__init__(parent=parent)

        self._application_render_ledger = ApplicationPublicationRenderLedger(
            panel_name="Evaluation",
            render_publication=self._render_application_publication,
            commit_publication=self._record_application_revision,
            parent=self,
        )
        self._application_refresh_timer = self._application_render_ledger.timer
        runtime = application_ui_runtime(self)
        self._query_port = query_port if query_port is not None else runtime
        self._publication_port = (
            publication_port if publication_port is not None else runtime
        )
        self._action_port = action_port if action_port is not None else runtime
        self._create_bridge(
            cast("Observable | None", self._publication_port),
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            self._on_application_view_publication_changed,
        )
        self.init_ui()

    def _on_application_view_publication_changed(
        self,
        publication: object,
    ) -> bool:
        """Render each valid application publication revision at most once."""
        if not is_valid_application_view_publication(publication):
            logger.error("Ignored malformed Evaluation application publication.")
            return False
        typed_publication = cast(ApplicationViewPublication, publication)
        if typed_publication.revision <= self._last_application_revision:
            return True
        self._application_view_publication = typed_publication
        signature = self._evaluation_publication_signature(typed_publication)
        if signature == self._last_evaluation_publication_signature:
            self._application_generation = typed_publication.generation
            return self._application_render_ledger.record_rendered(typed_publication)
        self.mark_refresh_dirty()
        return self._application_render_ledger.queue(typed_publication)

    def _render_application_publication(
        self,
        publication: ApplicationViewPublication,
    ) -> bool:
        self._application_view_publication = publication
        # A newer publication can be queued re-entrantly while the previous
        # render is still resolving its Evaluation query.  Re-check the
        # render projection here, after the previous revision has committed,
        # so equivalent PENDING -> RUNNING saliency publications do not
        # rebuild the complete Evaluation surface twice.
        if (
            self._evaluation_publication_signature(publication)
            == self._last_evaluation_publication_signature
        ):
            self._application_generation = publication.generation
            return True
        self.update_panel()
        return True

    def update_panel(self):
        """Refresh Evaluation and commit a direct render only after success."""
        self._update_panel_content()
        self._application_render_ledger.finish_direct_render(
            self._application_view_publication
        )

    def _update_panel_content(self):
        """Update panel content when switched to."""
        previous_generation = self._application_generation
        previous_signature = self._last_evaluation_publication_signature
        previous_fold = self.model_combo.currentData()
        previous_run = self.run_combo.currentData()
        previous_split = self.split_combo.currentData()
        if self._application_summary_dirty or (
            self._evaluation_summary is None and self._evaluation_error is None
        ):
            refreshed = self._refresh_application_query()
            self._application_summary_dirty = (
                not refreshed
                and self._evaluation_error
                == "Evaluation results are temporarily unavailable."
            )

        summary = self._evaluation_summary
        if (
            self._evaluation_error is not None
            or summary is None
            or not summary.available
        ):
            self._show_no_data_available()
            return

        # Only an exact cohort in the same training round survives a new generation.
        publication = self._application_view_publication
        changed = previous_generation != self._application_generation
        preferred_indexes = None
        if (
            changed
            and isinstance(previous_fold, FoldGroup)
            and isinstance(previous_run, EvaluationCrossFoldIdentity)
            and previous_signature is not None
            and previous_signature.trainer_identity is not None
            and publication is not None
            and previous_signature.trainer_identity
            == publication.training_boundary.trainer_identity
        ):
            preferred_indexes = previous_fold.plan_indexes
        elif changed:
            previous_fold = previous_run = None

        with QSignalBlocker(self.model_combo):
            self.model_combo.clear()
            selected_index = 0
            for index, (label, fold) in enumerate(summary.fold_options()):
                self.model_combo.addItem(label, fold)
                if fold == previous_fold or (
                    isinstance(fold, FoldGroup)
                    and fold.plan_indexes == preferred_indexes
                ):
                    selected_index = index
            if not self.model_combo.count():
                self._show_no_data_available()
                return
            self._show_evaluation_controls_available()
            self.model_combo.setCurrentIndex(selected_index)
            self.on_model_changed(
                selected_index,
                preferred_run_identity=previous_run,
                preferred_split=previous_split,
            )

    def mark_refresh_dirty(self) -> None:
        """Invalidate the cached ApplicationService evaluation summary."""
        self._application_summary_dirty = True
        self._evaluation_render = None
        self._evaluation_render_pending_request = None
        self._model_summary_identity = None
        self._model_summary_text = ""
        self._model_summary_status = None
        self._invalidate_model_summary_request()

    def _refresh_application_query(self) -> bool:
        """Refresh the serializable Evaluation catalog."""
        if (
            self._query_port is None
            or self._publication_port is None
            or self._action_port is None
        ):
            self._fail_closed_application_query()
            return False
        before_publication = self._read_application_publication()
        if before_publication is None or not before_publication.usable:
            self._fail_closed_application_query()
            return False
        result = execute_application_command(
            self,
            EvaluateCommand(),
            expected_publication_generation=before_publication.generation,
            runtime=cast(ApplicationUiRuntime, self._action_port),
        )
        if not isinstance(result, CommandResult):
            self._evaluation_summary = None
            self._evaluation_error = "No evaluation results available yet."
            return False
        accepted = self._accept_application_summary(result)
        after_publication = self._read_application_publication()
        catalog_generation = result.diagnostics.get("evaluation_publication_generation")
        if (
            after_publication is None
            or not after_publication.usable
            or after_publication.revision < before_publication.revision
            or (
                accepted
                and (
                    isinstance(catalog_generation, bool)
                    or not isinstance(catalog_generation, int)
                    or catalog_generation < 1
                    or after_publication.generation != catalog_generation
                )
            )
        ):
            self._fail_closed_application_query()
            return False
        self._application_view_publication = after_publication
        self._application_generation = after_publication.generation
        return accepted

    def _read_application_publication(
        self,
    ) -> ApplicationViewPublication | None:
        query_port = self._query_port
        if query_port is None:
            return None
        try:
            publication = get_application_view_publication(
                self,
                runtime=cast(ApplicationUiRuntime, query_port),
            )
        except Exception:
            logger.error(
                "Evaluation application publication query failed.",
                exc_info=True,
            )
            return None
        if not is_valid_application_view_publication(publication):
            return None
        return cast(ApplicationViewPublication, publication)

    def _record_application_revision(
        self,
        publication: ApplicationViewPublication,
    ) -> None:
        self._last_application_revision = max(
            self._last_application_revision,
            publication.revision,
        )
        self._last_evaluation_publication_signature = (
            self._evaluation_publication_signature(publication)
        )

    @staticmethod
    def _evaluation_publication_signature(
        publication: ApplicationViewPublication,
    ) -> _EvaluationPublicationSignature:
        """Project one publication onto state that Evaluation actually renders."""
        training = publication.state.training
        boundary = publication.training_boundary
        saliency_phase = publication.state.visualization.post_training_saliency.phase
        saliency_is_mutating_evaluation = saliency_phase in {
            PostTrainingSaliencyPhase.PENDING,
            PostTrainingSaliencyPhase.RUNNING,
        }
        return _EvaluationPublicationSignature(
            usable=publication.usable,
            trainer_identity=boundary.trainer_identity,
            split_fingerprint=publication.state.dataset.split_specification_fingerprint,
            split_revision=publication.state.dataset.split_epoch_revision,
            training_boundary_stable=boundary.stable,
            has_model=training.has_model,
            model_name=training.model_name,
            model_params=json.dumps(
                serialize_json_value(training.model_params),
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
            has_trainer=training.has_trainer,
            is_running=training.is_running,
            stable_catalog_generation=(
                boundary.token.generation
                if not training.is_running and not saliency_is_mutating_evaluation
                else None
            ),
            plan_count=training.plan_count,
            run_count=training.run_count,
            finished_run_count=training.finished_run_count,
            terminal_outcome=training.terminal_outcome,
            missing_requirements=tuple(training.missing_requirements),
            evaluation_state=publication.state.evaluation,
        )

    def _fail_closed_application_query(self) -> None:
        self._evaluation_summary = None
        self._evaluation_error = "Evaluation results are temporarily unavailable."
        self._application_generation = None

    def _refresh_application_query_async(
        self,
        *,
        summary_identity: EvaluationSummaryIdentity,
        on_ready=None,
    ) -> bool:
        """Load one model summary off the UI thread."""
        self._model_summary_request_sequence += 1
        request = _ModelSummaryRequest(
            sequence=self._model_summary_request_sequence,
            identity=summary_identity,
            publication_generation=self._application_generation,
        )
        self._active_model_summary_request = request

        def _handle_result(result) -> None:
            if self._active_model_summary_request != request:
                return
            if not isinstance(result, CommandResult):
                logger.error(
                    "Evaluation background query returned an invalid result: %s",
                    type(result).__name__,
                )
                self._active_model_summary_request = None
                self._show_async_query_failure()
                return
            if result.failed:
                logger.error(
                    "Evaluation background query failed: %s",
                    getattr(result, "error_message", None)
                    or getattr(result, "message", "")
                    or "No diagnostic message was provided.",
                )
                self._active_model_summary_request = None
                self._show_async_query_failure()
                return
            if not self._accept_model_summary(result, summary_identity):
                self._active_model_summary_request = None
                self._show_async_query_failure()
                return
            self._active_model_summary_request = None
            if callable(on_ready):
                on_ready()

        def _handle_error(error: tuple) -> None:
            if self._active_model_summary_request != request:
                return
            value = error[1] if len(error) > 1 else error
            formatted_traceback = error[2] if len(error) > 2 else ""
            logger.error(
                "Evaluation background query raised: %s\n%s",
                value,
                formatted_traceback,
            )
            self._active_model_summary_request = None
            self._show_async_query_failure()

        started = execute_application_command_async(
            self,
            EvaluateCommand(summary_identity=summary_identity),
            on_result=_handle_result,
            on_error=_handle_error,
            busy_target=self,
            expected_publication_generation=request.publication_generation,
            runtime=cast(ApplicationUiRuntime, self._action_port),
        )
        if not started and self._active_model_summary_request == request:
            self._active_model_summary_request = None
        return started

    def _invalidate_model_summary_request(self) -> None:
        """Make every already-dispatched model-summary callback stale."""
        self._active_model_summary_request = None

    def _show_async_query_failure(self) -> None:
        """Publish a stable terminal state without exposing backend diagnostics."""
        self.summary_text.setText(MODEL_SUMMARY_LOAD_FAILED_TEXT)

    def _accept_application_summary(self, result: CommandResult) -> bool:
        if result.failed:
            error = (
                str(result.message).strip() or "No evaluation results available yet."
            )
        else:
            try:
                self._evaluation_summary = EvaluationChoices.from_payload(
                    result.diagnostics
                )
            except (TypeError, ValueError):
                logger.error("Evaluation summary is invalid.", exc_info=True)
                error = "Evaluation results are temporarily unavailable."
            else:
                self._evaluation_error = None
                self._evaluation_render = None
                return True
        self._evaluation_summary = None
        self._application_generation = None
        self._evaluation_error = error
        return False

    def _accept_model_summary(
        self,
        result: CommandResult,
        expected_identity: EvaluationSummaryIdentity,
    ) -> bool:
        diagnostics = result.diagnostics
        expected_generation = self._application_generation
        result_generation = diagnostics.get("evaluation_publication_generation")
        current_publication = self._read_application_publication()
        if (
            expected_generation is None
            or isinstance(result_generation, bool)
            or not isinstance(result_generation, int)
            or result_generation != expected_generation
            or current_publication is None
            or not current_publication.usable
            or current_publication.generation != expected_generation
        ):
            return False
        payload = (
            diagnostics.get("model_summary")
            if isinstance(diagnostics, Mapping)
            else None
        )
        if not isinstance(payload, Mapping):
            return False
        if payload.get("identity") != expected_identity.to_dict():
            return False
        text = payload.get("text")
        status = payload.get("status")
        if (
            status not in {"ready", "pending", "unavailable"}
            or not isinstance(text, str)
            or (status == "ready" and not text.strip())
            or (status != "ready" and bool(text))
        ):
            return False
        self._model_summary_identity = expected_identity
        self._model_summary_text = text
        self._model_summary_status = status
        return True

    def _show_no_data_available(self) -> None:
        message = self._evaluation_error or "No evaluation results available yet."
        self._invalidate_model_summary_request()
        for combo in (self.model_combo, self.run_combo, self.split_combo):
            with QSignalBlocker(combo):
                combo.clear()
                combo.setEnabled(False)
                combo.setToolTip(message)
        self.chk_percentage.setEnabled(False)
        self._clear_metric_views()
        self.summary_text.clear()
        self.no_data_label.setText(message)
        self.plot_stack.setCurrentIndex(1)
        self.bottom_tabs.setVisible(False)

    def _show_evaluation_controls_available(self) -> None:
        for combo in (self.model_combo, self.run_combo, self.split_combo):
            combo.setEnabled(True)
            combo.setToolTip("")
        self.chk_percentage.setEnabled(True)
        self.bottom_tabs.setVisible(True)

    def _clear_metric_views(self) -> None:
        self.matrix_widget.update_plot(None)
        self.bar_chart.update_plot({})
        self.metrics_table.update_data({})

    def on_model_changed(
        self,
        index,
        preferred_run_identity=None,
        preferred_split=None,
    ):
        """Handle model selection change."""
        if index < 0:
            return

        plan_identity = self.model_combo.currentData()
        if not isinstance(plan_identity, (EvaluationPlanIdentity, FoldGroup)):
            return
        summary = self._evaluation_summary
        options = summary.run_options(plan_identity) if summary else None
        if options is None:
            self._show_no_data_available()
            return
        with QSignalBlocker(self.run_combo):
            self.run_combo.clear()
            for i, (label, identity) in enumerate(options):
                self.run_combo.addItem(label, identity)
                if identity == preferred_run_identity:
                    self.run_combo.setCurrentIndex(i)
        self._sync_split_options(preferred_split=preferred_split)
        self.update_views()

    def _on_run_changed(self, _index: int) -> None:
        preferred_split = self.split_combo.currentData()
        self._sync_split_options(preferred_split=preferred_split)
        self.update_views()

    def _sync_split_options(self, *, preferred_split=None) -> None:
        summary = self._evaluation_summary
        splits = summary.splits_for(self.run_combo.currentData()) if summary else ()
        with QSignalBlocker(self.split_combo):
            self.split_combo.clear()
            for split in splits:
                self.split_combo.addItem(SPLIT_LABELS[split], split)
            if splits:
                preferred = preferred_split if preferred_split in splits else "test"
                self.split_combo.setCurrentIndex(
                    max(0, self.split_combo.findData(preferred))
                )
            self.split_combo.setEnabled(bool(splits))
            self.split_combo.setToolTip(
                ""
                if splits
                else "No saved predictions are available for this selection."
            )

    def update_views(self):
        """Update Matrix and Table based on current selection."""
        selection = self.run_combo.currentData()
        split = self.split_combo.currentData()
        if not isinstance(selection, EvaluationSelectionIdentity) or not isinstance(
            split, str
        ):
            self._evaluation_render = None
            self._clear_metric_views()
            return

        summary_identity = EvaluationSummaryIdentity.for_selection(selection)
        if isinstance(selection, EvaluationRunIdentity):
            summary = self._evaluation_summary
            if summary is None or split not in summary.splits_for(selection):
                self._evaluation_render = None
                self._clear_metric_views()
                self._update_summary_if_visible(summary_identity)
                return

        render = self._render_for_selection(selection, split=split)
        if render is None:
            self._evaluation_render = None
            self._update_summary_if_visible(summary_identity)
            return
        render_data = render.data
        if render_data.evaluation_split != split:
            self._show_evaluation_render_unavailable(
                "The selected split changed while Evaluation was updating."
            )
            return
        self.plot_stack.setCurrentIndex(0)
        self.bottom_tabs.setVisible(True)
        show_pct = self.chk_percentage.isChecked()
        self.matrix_widget.update_plot(render_data, show_percentage=show_pct)
        metrics = dict(render_data.metrics)
        class_names = dict(render_data.class_labels)
        self.metrics_table.update_data(metrics, class_names=class_names)
        self.bar_chart.update_plot(metrics, class_names=class_names)
        self._update_responsive_layout()
        self._update_summary_if_visible(render_data.summary_identity)

    def _render_for_selection(
        self,
        selection: EvaluationSelectionIdentity,
        *,
        split: str,
    ) -> EvaluationRenderPublication | None:
        request = self._build_evaluation_render_request(selection, split=split)
        if request is None:
            self._clear_metric_views()
            return None
        cached = self._evaluation_render
        if cached is not None and cached.request.same_target(request):
            return cached
        if self._request_evaluation_render(request):
            self._show_evaluation_render_loading()
        else:
            self._show_evaluation_render_unavailable(
                "The Evaluation result could not start in the background. "
                "Refresh Evaluation and try again."
            )
        return None

    def _request_evaluation_render(self, request: EvaluationRenderRequest) -> bool:
        """Serialize expensive cross-fold publication reads outside the GUI thread."""
        if self._evaluation_render_shutdown_requested:
            return False
        if self._evaluation_render_worker is not None:
            if request.same_target(self._evaluation_render_active_request):
                self._evaluation_render_pending_request = (
                    request if self._evaluation_render_result_seen else None
                )
            else:
                self._evaluation_render_pending_request = request
            return True
        runtime = self._query_port
        if runtime is None:
            return False
        operation = begin_evaluation_render_operation(
            self,
            request,
            runtime=cast(ApplicationUiRuntime, runtime),
        )
        if operation is None:
            return False
        operation_id = operation.operation_id
        worker = PythonThreadWorker(
            self._load_evaluation_render,
            runtime,
            operation_id,
            request,
            name=f"xbrainlab-evaluation-render-{operation_id[:8]}",
        )
        worker.signals.result.connect(
            lambda result, owned=worker, oid=operation_id: (
                self._on_evaluation_render_ready(owned, oid, result)
            )
        )
        worker.signals.error.connect(
            lambda error, owned=worker, oid=operation_id: (
                self._on_evaluation_render_error(owned, oid, error)
            )
        )
        worker.signals.finished.connect(
            lambda owned=worker, oid=operation_id: (
                self._on_evaluation_render_finished(owned, oid)
            )
        )
        self._evaluation_render_worker = worker
        self._evaluation_render_active_request = request
        self._evaluation_render_active_operation_id = operation_id
        self._evaluation_render_pending_request = None
        self._evaluation_render_result_seen = False
        try:
            worker.start()
        except Exception:
            fail_application_operation(
                self,
                operation_id,
                message="The Evaluation worker could not be scheduled.",
                runtime=cast(ApplicationUiRuntime, runtime),
            )
            self._evaluation_render_worker = None
            self._evaluation_render_active_request = None
            self._evaluation_render_active_operation_id = None
            logger.error(
                "Evaluation render publication worker could not start.",
                exc_info=True,
            )
            return False
        return True

    @staticmethod
    def _load_evaluation_render(
        runtime,
        operation_id: str,
        request: EvaluationRenderRequest,
    ) -> tuple[EvaluationRenderRequest, object]:
        try:
            publication = run_evaluation_render_operation(
                None,
                operation_id,
                request,
                runtime=runtime,
            )
        except ApplicationError as error:
            if (
                error.diagnostics.get("evaluation_render_stale") is True
                and error.diagnostics.get("retryable") is True
            ):
                # Expected unavailability belongs to the panel, not the worker log.
                return request, error
            raise
        if publication is None:
            raise RuntimeError("Evaluation render publication is unavailable")
        return request, publication

    def _accept_render_callback(
        self, worker: PythonThreadWorker, operation_id: str
    ) -> EvaluationRenderRequest | None:
        """Remember even discarded results so a reselected target can be retried."""
        request = self._evaluation_render_active_request
        if (
            worker is not self._evaluation_render_worker
            or operation_id != self._evaluation_render_active_operation_id
            or self._evaluation_render_shutdown_requested
            or request is None
        ):
            return None
        self._evaluation_render_result_seen = True
        return (
            request
            if request.same_target(self._current_evaluation_render_request())
            else None
        )

    def _on_evaluation_render_ready(
        self,
        worker: PythonThreadWorker,
        operation_id: str,
        result: object,
    ) -> None:
        request = self._accept_render_callback(worker, operation_id)
        if request is None:
            return
        if isinstance(result, tuple) and len(result) == 2 and result[0] == request:
            value = result[1]
            if isinstance(value, ApplicationError):
                self._show_render_error(value)
                return
            if (
                isinstance(value, EvaluationRenderPublication)
                and value.request == request
            ):
                self._evaluation_render = value
                self.update_views()
                return
        self._show_evaluation_render_unavailable(EVALUATION_LOAD_FAILED_TEXT)

    def _on_evaluation_render_error(
        self,
        worker: PythonThreadWorker,
        operation_id: str,
        error: tuple,
    ) -> None:
        if self._accept_render_callback(worker, operation_id) is None:
            return
        value: object = (
            error[1]
            if len(error) > 1
            else RuntimeError("Evaluation render worker returned an invalid error")
        )
        if not isinstance(value, OwnedOperationCancelledError):
            self._show_render_error(value)

    def _show_render_error(self, value: object) -> None:
        if isinstance(value, ApplicationError):
            diagnostics = value.diagnostics
            if (
                diagnostics.get("evaluation_final_unavailable") is True
                or diagnostics.get("evaluation_split_unavailable") is True
            ):
                self._show_evaluation_render_unavailable(str(value))
                return
            if (
                diagnostics.get("evaluation_render_stale") is True
                and diagnostics.get("retryable") is True
            ):
                self.mark_refresh_dirty()
                self._show_evaluation_render_unavailable(str(value))
                return
        logger.error("Evaluation render publication failed: %s", value)
        self.mark_refresh_dirty()
        self._show_evaluation_render_unavailable(EVALUATION_LOAD_FAILED_TEXT)

    def _on_evaluation_render_finished(
        self,
        worker: PythonThreadWorker,
        operation_id: str,
    ) -> None:
        if (
            worker is not self._evaluation_render_worker
            or operation_id != self._evaluation_render_active_operation_id
        ):
            return
        self._evaluation_render_worker = None
        self._evaluation_render_active_request = None
        self._evaluation_render_active_operation_id = None
        self._evaluation_render_result_seen = False
        pending = self._evaluation_render_pending_request
        self._evaluation_render_pending_request = None
        if (
            not self._evaluation_render_shutdown_requested
            and pending is not None
            and pending.same_target(self._current_evaluation_render_request())
        ):
            self._request_evaluation_render(pending)

    def _current_evaluation_render_request(self) -> EvaluationRenderRequest | None:
        try:
            selection = self.run_combo.currentData()
            split = self.split_combo.currentData()
        except RuntimeError:
            # A terminal worker callback can arrive after Qt has deleted the
            # panel during close; it is no longer eligible to publish.
            return None
        if not isinstance(selection, EvaluationSelectionIdentity) or not isinstance(
            split, str
        ):
            return None
        return self._build_evaluation_render_request(selection, split=split)

    def _build_evaluation_render_request(
        self,
        selection: EvaluationSelectionIdentity,
        *,
        split: str,
    ) -> EvaluationRenderRequest | None:
        publication = self._application_view_publication
        if (
            publication is None
            or self._application_generation != publication.generation
        ):
            return None
        try:
            return EvaluationRenderRequest.from_publication(
                publication, selection, split=split
            )
        except PreconditionError:
            return None

    def _show_evaluation_render_unavailable(self, message: str) -> None:
        """Show one stable, user-facing reason for inadmissible final metrics."""
        self._evaluation_render = None
        self._clear_metric_views()
        self.no_data_label.setText(message)
        self.plot_stack.setCurrentIndex(1)
        self.bottom_tabs.setVisible(False)

    def _show_evaluation_render_loading(self) -> None:
        """Replace prior metrics while one All Folds publication is prepared."""
        self._evaluation_render = None
        self._clear_metric_views()
        self.no_data_label.setText("Preparing the Evaluation result...")
        self.plot_stack.setCurrentIndex(1)
        self.bottom_tabs.setVisible(True)

    def _on_percentage_toggled(self, _checked: bool) -> None:
        """Redraw only the matrix; summary metrics remain raw values."""
        render = self._evaluation_render
        if render is None:
            return
        self.matrix_widget.update_plot(
            render.data,
            show_percentage=self.chk_percentage.isChecked(),
        )

    def cleanup(self) -> None:
        """Cancel queued renders and release the publication subscription."""
        self._evaluation_render_cleaned_up = True
        self.begin_evaluation_render_shutdown()
        self._invalidate_model_summary_request()
        self._application_render_ledger.cleanup()
        if hasattr(self, "matrix_widget"):
            self.matrix_widget.cleanup()
        if hasattr(self, "bar_chart"):
            self.bar_chart.cleanup()
        super().cleanup()

    def begin_evaluation_render_shutdown(self) -> None:
        """Reject new renders and request cancellation without blocking Qt."""
        self._evaluation_render_shutdown_requested = True
        self._evaluation_render_pending_request = None
        self.cancel_evaluation_render()

    def cancel_evaluation_render_shutdown(self) -> None:
        """Resume Evaluation after a desktop close attempt was cancelled."""
        if self._evaluation_render_cleaned_up:
            return
        was_shutdown = self._evaluation_render_shutdown_requested
        self._evaluation_render_shutdown_requested = False
        if not was_shutdown:
            return
        request = self._current_evaluation_render_request()
        if request is None:
            return
        if self._evaluation_render_worker is not None:
            self._evaluation_render_pending_request = request
            return
        QTimer.singleShot(0, self.update_views)

    def cancel_evaluation_render(self) -> bool:
        """Request active Evaluation cancellation without the command lock."""
        operation_id = self._evaluation_render_active_operation_id
        if operation_id is None:
            return False
        return cancel_application_operation(
            self,
            operation_id,
            runtime=cast(ApplicationUiRuntime, self._query_port),
        )

    def evaluation_background_work_snapshot(self) -> dict[str, int | bool | str]:
        """Expose exact, non-blocking worker ownership for close diagnostics."""
        worker = self._evaluation_render_worker
        alive = bool(worker is not None and worker.is_alive())
        return {
            "idle": worker is None,
            "remaining_workers": int(worker is not None),
            "alive_workers": int(alive),
            "operation_id": self._evaluation_render_active_operation_id or "",
        }

    def evaluation_background_work_idle(self) -> bool:
        """Return true only after the worker's terminal Qt callback releases it."""
        return self._evaluation_render_worker is None

    def closeEvent(self, event):  # noqa: N802
        """Release the application publication subscription on panel close."""
        self.cleanup()
        super().closeEvent(event)

    def update_model_summary(
        self,
        summary_identity: EvaluationSummaryIdentity,
    ) -> None:
        """Load and display one identity-bound model summary."""
        if not isinstance(summary_identity, EvaluationSummaryIdentity):
            self._invalidate_model_summary_request()
            self.summary_text.setText(MODEL_SUMMARY_UNAVAILABLE_TEXT)
            return
        if self._model_summary_identity == summary_identity:
            self._invalidate_model_summary_request()
            if self._model_summary_status == "ready":
                self.summary_text.setText(self._model_summary_text)
            elif self._model_summary_status == "pending":
                self.summary_text.setText(MODEL_SUMMARY_PENDING_TEXT)
            else:
                self.summary_text.setText(MODEL_SUMMARY_UNAVAILABLE_TEXT)
            return
        self.summary_text.setText("Loading model details...")
        if self._refresh_application_query_async(
            summary_identity=summary_identity,
            on_ready=lambda: self.update_model_summary(summary_identity),
        ):
            return
        self.summary_text.setText(MODEL_SUMMARY_BACKGROUND_UNAVAILABLE_TEXT)

    def _update_summary_if_visible(
        self,
        summary_identity: EvaluationSummaryIdentity | None,
    ) -> None:
        if summary_identity is None:
            self._invalidate_model_summary_request()
            self.summary_text.setText(MODEL_SUMMARY_CROSS_FOLD_TEXT)
            return
        if not self._summary_tab_visible():
            self._invalidate_model_summary_request()
            self.summary_text.setText(MODEL_SUMMARY_DEFERRED_TEXT)
            return
        self.update_model_summary(summary_identity)

    def _summary_tab_visible(self) -> bool:
        bottom_visible = (
            hasattr(self, "bottom_tabs")
            and hasattr(self, "summary_tab")
            and self.bottom_tabs.currentWidget() is self.summary_tab
        )
        compact_visible = (
            getattr(self, "_details_in_chart_tabs", False)
            and self.chart_tabs.currentWidget() is self.summary_tab
        )
        return bottom_visible or compact_visible

    def _on_bottom_tab_changed(self, _index: int) -> None:
        if not self._summary_tab_visible():
            return
        selection = self.run_combo.currentData()
        if not isinstance(selection, EvaluationSelectionIdentity):
            self._invalidate_model_summary_request()
            self.summary_text.clear()
            return
        self._update_summary_if_visible(
            EvaluationSummaryIdentity.for_selection(selection)
        )

    def _on_chart_tab_changed(self, _index: int) -> None:
        """Load deferred model details when compact mode owns the summary tab."""
        if (
            self._details_in_chart_tabs
            and self.chart_tabs.currentWidget() is self.summary_tab
        ):
            self._on_bottom_tab_changed(-1)

    def init_ui(self):
        """Build the evaluation panel layout with plots, toolbar, tabs, and sidebar."""
        self.setObjectName("EvaluationPanel")
        self.setStyleSheet(
            f"""
            QWidget#EvaluationPanel,
            QWidget#EvaluationLeft,
            QWidget#EvaluationControlsBar {{
                background-color: {Theme.BACKGROUND_DARK};
                color: {Theme.TEXT_SECONDARY};
            }}
            QGroupBox#EvaluationPlotsGroup {{
                background-color: {Theme.BACKGROUND_DARK};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                border-radius: 4px;
                margin-top: 18px;
                color: {Theme.TEXT_SECONDARY};
                font-weight: bold;
            }}
            QGroupBox#EvaluationPlotsGroup::title {{
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
                color: {Theme.TEXT_SECONDARY};
            }}
            QLabel {{
                background-color: transparent;
                color: {Theme.TEXT_SECONDARY};
            }}
            QTabWidget::pane {{
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                background-color: {Theme.BACKGROUND_DARK};
            }}
            QTabBar::tab {{
                background-color: {Theme.BACKGROUND_MID};
                color: {Theme.TEXT_MUTED};
                border: 1px solid {Theme.BACKGROUND_LIGHT};
                padding: 6px 12px;
            }}
            QTabBar::tab:selected {{
                background-color: {Theme.BACKGROUND_DARK};
                color: {Theme.TEXT_PRIMARY};
            }}
            """
        )
        main_layout = QHBoxLayout(self)
        # Native minimum hints must not prevent the tabbed compact mode.
        main_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # --- Left Side: Main Content ---
        left_widget = QWidget()
        left_widget.setObjectName("EvaluationLeft")
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(20, 20, 20, 20)
        left_layout.setSpacing(20)
        self.left_widget = left_widget
        self.left_layout = left_layout

        # 1. Plots Group (Top)
        plots_group = QGroupBox("EVALUATION PLOTS")
        plots_group.setObjectName("EvaluationPlotsGroup")
        self.plots_group = plots_group
        plots_layout = QVBoxLayout(plots_group)
        plots_layout.setContentsMargins(10, 20, 10, 10)
        self.plots_layout = plots_layout

        # Stacked Widget for Data vs No Data
        self.plot_stack = QStackedWidget()
        self.plot_stack.setStyleSheet(f"background-color: {Theme.BACKGROUND_DARK};")

        # Page 0: Charts View
        self.charts_container = QWidget()
        self.charts_container.setStyleSheet(
            f"background-color: {Theme.BACKGROUND_DARK};"
        )
        charts_layout = QHBoxLayout(self.charts_container)
        charts_layout.setContentsMargins(0, 0, 0, 0)
        charts_layout.setSpacing(6)
        self.charts_layout = charts_layout
        self._charts_are_tabbed = False
        self._details_in_chart_tabs = False

        # Matrix Widget
        self.matrix_widget = ConfusionMatrixWidget(self)
        charts_layout.addWidget(self.matrix_widget, stretch=1)

        # Bar Chart Widget
        self.bar_chart = MetricsBarChartWidget(self)
        charts_layout.addWidget(self.bar_chart, stretch=1)

        self.chart_tabs = QTabWidget(self.charts_container)
        self.chart_tabs.setObjectName("EvaluationChartTabs")
        self.chart_tabs.setDocumentMode(True)
        chart_tab_bar = self.chart_tabs.tabBar()
        if chart_tab_bar is not None:
            chart_tab_bar.setDrawBase(False)
        self.chart_tabs.currentChanged.connect(self._on_chart_tab_changed)
        self.chart_tabs.hide()

        self.plot_stack.addWidget(self.charts_container)

        # Page 1: No Data View
        self.no_data_label = QLabel("No Data Available")
        self.no_data_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_data_label.setStyleSheet(f"color: {Theme.TEXT_MUTED}; font-size: 11pt;")
        self.plot_stack.addWidget(self.no_data_label)

        # Model Selection
        self.model_combo = ElidingComboBox()
        self.model_combo.setMinimumWidth(110)
        self.model_combo.setMaximumWidth(240)
        self.model_combo.setMinimumContentsLength(20)
        self.model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self.model_combo.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.model_combo.setStyleSheet(
            f"{Stylesheets.COMBO_BOX}\nQComboBox {{ min-width: 100px; }}"
        )
        model_view = self.model_combo.view()
        if model_view is not None:
            model_view.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.model_combo.currentIndexChanged.connect(self.on_model_changed)

        # Run Selection
        self.run_combo = ElidingComboBox()
        self.run_combo.setMinimumWidth(140)
        self.run_combo.setMaximumWidth(240)
        self.run_combo.setMinimumContentsLength(18)
        self.run_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self.run_combo.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.run_combo.setStyleSheet(
            f"{Stylesheets.COMBO_BOX}\nQComboBox {{ min-width: 100px; }}"
        )
        run_view = self.run_combo.view()
        if run_view is not None:
            run_view.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.run_combo.currentIndexChanged.connect(self._on_run_changed)

        # Prediction split selection
        self.split_combo = ElidingComboBox()
        self.split_combo.setMinimumWidth(80)
        self.split_combo.setMaximumWidth(130)
        self.split_combo.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.split_combo.setStyleSheet(
            f"{Stylesheets.COMBO_BOX}\nQComboBox {{ min-width: 70px; }}"
        )
        self.split_combo.currentIndexChanged.connect(self.update_views)

        for combo in (self.model_combo, self.run_combo, self.split_combo):
            # The native popup margin is outside the styled item viewport.
            view = combo.view()
            popup = view.window() if view is not None else None
            if popup is not None:
                popup.setStyleSheet(f"background-color: {Theme.BACKGROUND_DARK};")

        # Options
        self.chk_percentage = QCheckBox("Show percentages")
        self.chk_percentage.setStyleSheet(Stylesheets.CHECKBOX_MUTED)
        self.chk_percentage.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        self.chk_percentage.setMinimumWidth(self.chk_percentage.sizeHint().width())
        self.chk_percentage.setToolTip(
            "Normalize each true-label row to 100%. Other evaluation metrics "
            "are unchanged."
        )
        self.chk_percentage.toggled.connect(self._on_percentage_toggled)

        self.evaluation_controls_bar = ResponsiveControlsBar(
            [
                ("Fold", self.model_combo),
                ("Run", self.run_combo),
                ("Split", self.split_combo),
            ],
            [self.chk_percentage],
            wrap_width=760,
            greedy_wrap=True,
        )
        self.evaluation_controls_bar.setObjectName("EvaluationControlsBar")
        plots_layout.addWidget(self.evaluation_controls_bar)
        plots_layout.addWidget(self.plot_stack, stretch=1)

        # 2. Bottom Section (Tabs: Metrics & Model Summary)
        self.bottom_tabs = QTabWidget()
        bottom_tab_bar = self.bottom_tabs.tabBar()
        if bottom_tab_bar is not None:
            bottom_tab_bar.setDrawBase(False)

        # Tab 1: Metrics
        self.metrics_tab = QWidget()
        metrics_layout = QVBoxLayout(self.metrics_tab)
        metrics_layout.setContentsMargins(10, 10, 10, 10)
        self.metrics_table = MetricsTableWidget(self)
        metrics_layout.addWidget(self.metrics_table)
        self.bottom_tabs.addTab(self.metrics_tab, "Metrics Summary")

        # Tab 2: Model Summary
        self.summary_tab = QWidget()
        summary_layout = QVBoxLayout(self.summary_tab)
        summary_layout.setContentsMargins(10, 10, 10, 10)
        self.summary_text = QTextEdit()
        self.summary_text.setReadOnly(True)
        self.summary_text.setFontFamily("Courier New")
        self.summary_text.setStyleSheet(Stylesheets.LOG_TEXT)
        summary_layout.addWidget(self.summary_text)
        self.bottom_tabs.addTab(self.summary_tab, "Model Summary")
        self.bottom_tabs.currentChanged.connect(self._on_bottom_tab_changed)

        # Add to left layout directly
        left_layout.addWidget(plots_group, stretch=3)
        left_layout.addWidget(self.bottom_tabs, stretch=1)

        # --- Right Side: Sidebar ---
        self.right_panel = QWidget()
        self.right_panel.setFixedWidth(INFO_SIDEBAR_WIDTH)
        self.right_panel.setObjectName("RightPanel")
        self.right_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.right_panel.setStyleSheet(Stylesheets.SIDEBAR_CONTAINER)

        self.right_layout = QVBoxLayout(self.right_panel)
        self.right_layout.setContentsMargins(10, 20, 10, 20)

        # Aggregate Info
        self.info_panel = AggregateInfoPanel(self.main_window)
        self.right_layout.addWidget(self.info_panel)

        self.right_layout.addStretch()

        # Add to main layout
        main_layout.addWidget(left_widget, stretch=1)
        main_layout.addWidget(self.right_panel, stretch=0)
        QTimer.singleShot(0, self._update_responsive_layout)

    def resizeEvent(self, event):  # noqa: N802
        """Use one full-width chart at a time when the content area narrows."""
        super().resizeEvent(event)
        if hasattr(self, "charts_container"):
            QTimer.singleShot(0, self._update_responsive_layout)

    def showEvent(self, event) -> None:  # noqa: N802
        """Apply responsive mode after the platform style is polished."""
        super().showEvent(event)
        self._update_responsive_layout()

    def _update_responsive_layout(self) -> None:
        if self._evaluation_render_cleaned_up:
            return
        compact_summary = self.contentsRect().width() < COMPACT_INFO_SIDEBAR_BREAKPOINT
        if compact_summary:
            self.right_panel.hide()
        else:
            self._restore_info_sidebar()
        layout = self.layout()
        if layout is not None:
            layout.activate()
        self._update_percentage_label()
        self.evaluation_controls_bar.refresh_layout()
        self._update_chart_layout()
        self._update_height_layout()
        if compact_summary:
            self._move_info_into_chart_tabs()

    def _update_percentage_label(self) -> None:
        """Use the documented compact label only at constrained widths."""
        if not hasattr(self, "evaluation_controls_bar"):
            return
        text = (
            "Show %"
            if self.evaluation_controls_bar.width() < 680
            else "Show percentages"
        )
        if self.chk_percentage.text() == text:
            return
        self.chk_percentage.setText(text)
        self.chk_percentage.setMinimumWidth(self.chk_percentage.sizeHint().width())

    def _move_info_into_chart_tabs(self) -> None:
        """Keep plots usable when the assistant leaves an extremely narrow page."""
        if self._info_in_chart_tabs:
            return
        self.right_layout.removeWidget(self.info_panel)
        self.chart_tabs.addTab(self.info_panel, "Data")
        self._info_in_chart_tabs = True

    def _restore_info_sidebar(self) -> None:
        """Return Data Summary to its accepted fixed sidebar at normal widths."""
        if self._info_in_chart_tabs:
            index = self.chart_tabs.indexOf(self.info_panel)
            if index >= 0:
                self.chart_tabs.removeTab(index)
            self.info_panel.setParent(self.right_panel)
            self.right_layout.insertWidget(0, self.info_panel)
            self.info_panel.show()
            self._info_in_chart_tabs = False
        self.right_panel.setFixedWidth(INFO_SIDEBAR_WIDTH)
        self.right_panel.show()

    def _update_height_layout(self) -> None:
        """Show one result surface at a time in the shortest supported window."""
        if not hasattr(self, "plots_group"):
            return
        compact_height = (
            self.contentsRect().height() < COMPACT_HEIGHT_BREAKPOINT
            and self._charts_are_tabbed
        )
        compact_margins = self._charts_are_tabbed or compact_height
        if compact_margins:
            self.left_layout.setContentsMargins(12, 12, 12, 12)
            self.left_layout.setSpacing(0 if compact_height else 12)
            self.plots_layout.setContentsMargins(6, 20, 6, 10)
        else:
            self.left_layout.setContentsMargins(20, 20, 20, 20)
            self.left_layout.setSpacing(20)
            self.plots_layout.setContentsMargins(10, 20, 10, 10)
        if compact_height:
            self._move_details_into_chart_tabs()
        else:
            self._restore_detail_tabs()

    def _move_details_into_chart_tabs(self) -> None:
        if self._details_in_chart_tabs:
            return
        for page in (self.metrics_tab, self.summary_tab):
            index = self.bottom_tabs.indexOf(page)
            if index >= 0:
                self.bottom_tabs.removeTab(index)
        if self.chart_tabs.count() >= 2:
            self.chart_tabs.setTabText(0, "Matrix")
            self.chart_tabs.setTabText(1, "Class")
        tab_bar = self.chart_tabs.tabBar()
        if tab_bar is not None:
            tab_bar.setStyleSheet("QTabBar::tab { padding: 4px 3px; min-width: 0; }")
        self.chart_tabs.addTab(self.metrics_tab, "Metrics")
        self.chart_tabs.addTab(self.summary_tab, "Model")
        self.bottom_tabs.hide()
        self._details_in_chart_tabs = True

    def _restore_detail_tabs(self) -> None:
        if not self._details_in_chart_tabs:
            return
        for page in (self.metrics_tab, self.summary_tab):
            index = self.chart_tabs.indexOf(page)
            if index >= 0:
                self.chart_tabs.removeTab(index)
        if self.chart_tabs.count() >= 2:
            self.chart_tabs.setTabText(0, "Confusion Matrix")
            self.chart_tabs.setTabText(1, "Per-Class Metrics")
        tab_bar = self.chart_tabs.tabBar()
        if tab_bar is not None:
            tab_bar.setStyleSheet("")
        self.bottom_tabs.addTab(self.metrics_tab, "Metrics Summary")
        self.bottom_tabs.addTab(self.summary_tab, "Model Summary")
        self.bottom_tabs.setVisible(self.plot_stack.currentIndex() == 0)
        self._details_in_chart_tabs = False

    def _update_chart_layout(self) -> None:
        if not hasattr(self, "chart_tabs"):
            return
        # Compare against content requirements, not the current (possibly tabbed)
        # allocation. Parallel charts have equal stretch, so each needs enough
        # room for the wider chart's labels and plot.
        required_width = self.charts_layout.spacing() + 2 * max(
            view.canvas.minimumWidth() if view.canvas is not None else 0
            for view in (self.matrix_widget, self.bar_chart)
        )
        use_tabs = self.charts_container.contentsRect().width() < max(
            CHART_TABS_BREAKPOINT, required_width
        )
        if use_tabs == self._charts_are_tabbed:
            return

        if use_tabs:
            self.charts_layout.removeWidget(self.matrix_widget)
            self.charts_layout.removeWidget(self.bar_chart)
            self.chart_tabs.addTab(self.matrix_widget, "Confusion Matrix")
            self.chart_tabs.addTab(self.bar_chart, "Per-Class Metrics")
            self.charts_layout.addWidget(self.chart_tabs, stretch=1)
            self.chart_tabs.show()
        else:
            self._restore_detail_tabs()
            self.charts_layout.removeWidget(self.chart_tabs)
            while self.chart_tabs.count():
                self.chart_tabs.removeTab(0)
            self.chart_tabs.hide()
            self.matrix_widget.setParent(self.charts_container)
            self.bar_chart.setParent(self.charts_container)
            self.charts_layout.addWidget(self.matrix_widget, stretch=1)
            self.charts_layout.addWidget(self.bar_chart, stretch=1)
            self.matrix_widget.show()
            self.bar_chart.show()
        self._charts_are_tabbed = use_tabs
        QTimer.singleShot(0, self.matrix_widget.fit_plot_to_canvas)
