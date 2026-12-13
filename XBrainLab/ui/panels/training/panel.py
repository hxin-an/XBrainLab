"""Training panel for configuring, running, and monitoring model training."""

from copy import deepcopy
from dataclasses import dataclass
from typing import cast

from PyQt6.QtWidgets import (
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from XBrainLab.backend.application import (
    ActiveDatasetSnapshot,
    ActiveTrainingSnapshot,
    CommandCapability,
    CommandName,
)
from XBrainLab.backend.application.results import CommandResult
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    ApplicationViewPublication,
)
from XBrainLab.backend.training.record.key import RecordKey, TrainRecordKey
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.utils.logger import logger
from XBrainLab.backend.utils.observer import Observable
from XBrainLab.ui.application_capabilities import (
    TRAINING_PROGRESS_UPDATED_EVENT,
    ApplicationCommandPort,
    ApplicationViewPublicationPort,
    TrainingQueryPort,
    TrainingTransientProgressPort,
    application_ui_runtime,
    published_capability,
    training_transient_ui_port,
)
from XBrainLab.ui.application_publication_renderer import (
    ApplicationPublicationRenderLedger,
    is_valid_application_view_publication,
)
from XBrainLab.ui.core.base_panel import BasePanel
from XBrainLab.ui.status import show_status_message
from XBrainLab.ui.styles.stylesheets import Stylesheets
from XBrainLab.ui.styles.theme import Theme

from .components import MetricTab
from .history_table import TrainingHistoryTable, history_metrics, metric_value
from .sidebar import TrainingSidebar


@dataclass(frozen=True, slots=True)
class _TrainingPublicationSignature:
    """Application fields that can change Training's rendered state."""

    usable: bool
    state_reliable: bool
    training_liveness_reliable: bool
    trainer_identity: str | None
    training_boundary_stable: bool
    active_dataset: ActiveDatasetSnapshot
    active_training: ActiveTrainingSnapshot
    training_model_name: str | None
    training_is_running: bool
    training_plan_count: int
    training_run_count: int
    training_finished_run_count: int
    training_terminal_outcome: TrainingTerminalOutcome
    training_missing_requirements: tuple[str, ...]
    training_history_signature: tuple[tuple[object, ...], ...] | None
    train_capability: CommandCapability | None
    clear_capability: CommandCapability | None


class TrainingPanel(BasePanel):
    """Panel for managing the model-training workflow.

    Provides real-time accuracy/loss plots, a training-history table,
    log output, and a sidebar for configuration and execution controls.
    Subscribes to application publication and transient-progress events.

    Attributes:
        current_plotting_identity: Stable plan/run identity displayed in
            the metric plots.
        tabs: ``QTabWidget`` holding accuracy, loss, and log tabs.
        tab_acc: ``MetricTab`` for accuracy plotting.
        tab_loss: ``MetricTab`` for loss plotting.
        log_text: ``QTextEdit`` for training log messages.
        history_table: ``TrainingHistoryTable`` for run status.
        sidebar: ``TrainingSidebar`` with configuration and execution buttons.

    """

    _MIN_PLOTS_GROUP_HEIGHT = 180

    def __init__(
        self,
        parent=None,
        *,
        query_port: TrainingQueryPort | None = None,
        publication_port: ApplicationViewPublicationPort | None = None,
        action_port: ApplicationCommandPort | None = None,
        transient_port: TrainingTransientProgressPort | None = None,
    ):
        """Initialize the training panel.

        Args:
            parent: Parent widget (typically the main window).

        """
        runtime = application_ui_runtime(parent)
        # 2. Base Init
        super().__init__(parent=parent)
        if any(
            port is not None
            for port in (query_port, publication_port, action_port, transient_port)
        ):
            self._query_port = query_port
            self._publication_port = publication_port
            self._action_port = action_port
            self._transient_port = transient_port
        else:
            self._query_port = runtime
            self._publication_port = runtime
            self._action_port = runtime
            self._transient_port = (
                training_transient_ui_port(self) if runtime is not None else None
            )
        self._application_view_publication: ApplicationViewPublication | None = None
        self._last_application_revision = 0
        self._last_training_publication_signature: (
            _TrainingPublicationSignature | None
        ) = None
        self._application_render_ledger = ApplicationPublicationRenderLedger(
            panel_name="Training",
            render_publication=self._render_application_publication,
            commit_publication=self._commit_application_publication,
            parent=self,
        )
        self._application_refresh_timer = self._application_render_ledger.timer
        self._rendered_training_running: bool | None = None
        self._rendered_terminal_outcome: TrainingTerminalOutcome | None = None

        self.current_plotting_identity: tuple[int, int] | None = None
        self.current_plotting_row: dict | None = None
        self._last_plot_signature = None
        self._last_log_signature: tuple | None = None
        self._selection_pinned_by_user = False
        self._history_query_unavailable_shown = False
        self._has_verified_history_render = False
        self._last_verified_history_rows: list[dict] = []
        self._rendered_history_rows: list[dict] = []
        self._latest_terminal_outcome: TrainingTerminalOutcome | None = None

        # 3. Setup bridges & UI
        self._setup_bridges()
        self.init_ui()

        self.training_completed_shown = False
        self._training_outcome_unverified_shown = False

    def _setup_bridges(self):
        """Register Qt observer bridges for training and dataset events."""
        self._create_bridge(
            cast("Observable | None", self._publication_port),
            APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
            self._on_application_view_publication_changed,
        )
        self._create_bridge(
            cast("Observable | None", self._transient_port),
            TRAINING_PROGRESS_UPDATED_EVENT,
            self.update_loop,
        )

    def _on_application_view_publication_changed(
        self,
        publication: object,
    ) -> bool:
        """Queue one Training render for each monotonic application revision."""
        if not is_valid_application_view_publication(publication):
            logger.error("Ignored malformed Training application publication.")
            return False
        typed_publication = cast(ApplicationViewPublication, publication)
        if typed_publication.revision <= self._last_application_revision:
            return True
        self._application_view_publication = typed_publication
        signature = self._training_publication_signature(typed_publication)
        if signature == self._last_training_publication_signature:
            return self._application_render_ledger.record_rendered(typed_publication)
        return self._application_render_ledger.queue(typed_publication)

    def _render_application_publication(
        self,
        publication: ApplicationViewPublication,
    ) -> None:
        self._application_view_publication = publication
        self.update_panel()

    def _commit_application_publication(
        self,
        publication: ApplicationViewPublication,
    ) -> None:
        self._last_application_revision = max(
            self._last_application_revision,
            publication.revision,
        )
        self._last_training_publication_signature = (
            self._training_publication_signature(publication)
        )

    @staticmethod
    def _training_publication_signature(
        publication: ApplicationViewPublication,
    ) -> _TrainingPublicationSignature:
        """Project one publication onto state that Training actually renders."""
        state = publication.state
        training = state.training
        boundary = publication.training_boundary
        return _TrainingPublicationSignature(
            usable=publication.usable,
            state_reliable=state.state_reliable,
            training_liveness_reliable=state.training_liveness_reliable,
            trainer_identity=boundary.trainer_identity,
            training_boundary_stable=boundary.stable,
            active_dataset=state.active_dataset,
            active_training=state.active_training,
            training_model_name=training.model_name,
            training_is_running=training.is_running,
            training_plan_count=training.plan_count,
            training_run_count=training.run_count,
            training_finished_run_count=training.finished_run_count,
            training_terminal_outcome=training.terminal_outcome,
            training_missing_requirements=tuple(training.missing_requirements),
            training_history_signature=TrainingPanel._training_history_signature(
                publication.training_history
            ),
            train_capability=published_capability(publication, CommandName.TRAIN),
            clear_capability=published_capability(
                publication, CommandName.CLEAR_TRAINING_HISTORY
            ),
        )

    @classmethod
    def _training_history_signature(
        cls,
        rows: tuple[dict, ...] | None,
    ) -> tuple[tuple[object, ...], ...] | None:
        """Project publication rows onto values rendered by the Training panel."""
        if rows is None:
            return None
        signatures: list[tuple[object, ...]] = []
        for row in rows:
            train_metrics, validation_metrics, test_metrics = history_metrics(row)
            signatures.append(
                (
                    cls._history_identity(row),
                    row.get("group_name"),
                    row.get("run_name"),
                    row.get("model_name"),
                    row.get("status"),
                    row.get("status_detail"),
                    row.get("epoch"),
                    row.get("max_epochs"),
                    row.get("is_active"),
                    row.get("is_current_run"),
                    row.get("start_timestamp"),
                    row.get("end_timestamp"),
                    cls._series_signature(train_metrics, TrainRecordKey.ACC),
                    cls._series_signature(train_metrics, TrainRecordKey.LOSS),
                    cls._series_signature(train_metrics, TrainRecordKey.AUC),
                    cls._series_signature(train_metrics, TrainRecordKey.LR),
                    cls._series_signature(train_metrics, TrainRecordKey.TIME),
                    cls._series_signature(validation_metrics, RecordKey.ACC),
                    cls._series_signature(validation_metrics, RecordKey.LOSS),
                    cls._series_signature(validation_metrics, RecordKey.AUC),
                    cls._series_signature(test_metrics, RecordKey.ACC),
                )
            )
        return tuple(signatures)

    def _render_training_publication(
        self,
        publication: ApplicationViewPublication,
    ) -> None:
        training = publication.state.training
        if training.is_running:
            if self._rendered_training_running is not True:
                self._render_training_started()
        else:
            outcome = training.terminal_outcome
            if outcome.is_terminal and outcome != self._rendered_terminal_outcome:
                # Clicking the active row is still following this run, not
                # selecting older history that must exclude its terminal log.
                if self.current_plotting_row and self.current_plotting_row.get(
                    "is_current_run"
                ):
                    self._selection_pinned_by_user = False
                self.training_completed_shown = False
                self._latest_terminal_outcome = outcome
                self.training_finished(
                    refresh_ready=False,
                    report_unverified=False,
                    outcome=outcome,
                )
            if hasattr(self, "sidebar"):
                self.sidebar.on_training_stopped(refresh_ready=False)
            self._rendered_terminal_outcome = outcome
        self._rendered_training_running = training.is_running

    def init_ui(self):
        """Build the panel layout with metric plots, history table, log, and sidebar."""
        # Main Layout: Horizontal (Left: Content, Right: Controls)
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)  # Full width
        main_layout.setSpacing(0)

        # --- Left Column: Training Status (Main Content) ---
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(20, 8, 20, 8)
        left_layout.setSpacing(0)

        # Training Plots Group
        self.plots_group = QGroupBox("TRAINING PLOTS")
        plots_layout = QVBoxLayout(self.plots_group)
        plots_layout.setContentsMargins(10, 20, 10, 10)

        # Tabs
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet(Stylesheets.TAB_WIDGET_CLEAN)

        # Tab 1: Accuracy
        # 2. Metric Tabs
        self.tab_acc = MetricTab("Accuracy", color=Theme.ACCENT_SUCCESS)
        self.tab_loss = MetricTab("Loss", color=Theme.ACCENT_ERROR)

        self.tabs.addTab(self.tab_acc, "Accuracy")
        self.tabs.addTab(self.tab_loss, "Loss")

        # 4. Logs
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setPlaceholderText("Training logs will appear here...")
        self.log_text.setStyleSheet(Stylesheets.LOG_TEXT)
        self.tabs.addTab(self.log_text, "Log")

        plots_layout.addWidget(self.tabs)
        left_layout.addWidget(self.plots_group, stretch=1)

        # Training history is already visually framed by its table. Keep the
        # section title, but avoid a redundant outer group-box border.
        self.history_group = QWidget()
        self.history_group.setObjectName("TrainingHistorySection")
        history_layout = QVBoxLayout(self.history_group)
        history_layout.setContentsMargins(0, 6, 0, 0)
        history_layout.setSpacing(6)

        self.history_title = QLabel("TRAINING HISTORY")
        self.history_title.setObjectName("TrainingHistoryTitle")
        self.history_title.setStyleSheet(
            f"background: transparent; color: {Theme.TEXT_MUTED}; "
            "font-size: 13px; font-weight: bold;"
        )
        history_layout.addWidget(self.history_title)

        # History Table
        self.history_table = TrainingHistoryTable()
        self.history_table.selection_changed_identity.connect(
            self.on_history_selection_changed,
        )

        history_layout.addWidget(self.history_table)

        self.history_group.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.history_group.setFixedHeight(self.history_group.sizeHint().height())
        left_layout.addWidget(self.history_group, stretch=0)
        main_layout.addWidget(left_widget, stretch=1)

        # --- Right Side: Sidebar ---
        self.sidebar = TrainingSidebar(self, self)
        main_layout.addWidget(self.sidebar, stretch=0)

        # Initial Check
        # Sidebar does its own check on init

    # --- Event Handlers ---

    # Removed action methods (now in Sidebar)

    def _render_training_started(self) -> None:
        """Render one accepted running generation."""
        self.training_completed_shown = False
        self._training_outcome_unverified_shown = False
        self._latest_terminal_outcome = None
        self.show_status_message("Training started")
        if hasattr(self, "sidebar"):
            self.sidebar.on_training_started(refresh_ready=False)

    def _clear_training_display(self):
        """Clear plot selection state when no valid training history remains."""
        self.tab_acc.clear(redraw=False)
        self.tab_loss.clear(redraw=False)
        self.current_plotting_identity = None
        self.current_plotting_row = None
        self._last_plot_signature = None
        self._selection_pinned_by_user = False
        self._last_log_signature = None
        self._last_verified_history_rows = []
        self._rendered_history_rows = []
        self.history_table.clear_history()

    def _select_preferred_plot_row(self, rows):
        """Prefer pinned history, then the current run, then the last selection."""
        selected = None
        if self.current_plotting_identity is not None:
            selected = self._history_row_for_identity(
                rows, self.current_plotting_identity
            )
            if selected is not None and self._selection_pinned_by_user:
                return selected
        return next(
            (row for row in rows if row.get("is_current_run")), selected or rows[-1]
        )

    def on_history_selection_changed(self, identity):
        """Handle history-table selection change.

        Args:
            identity: The selected primitive plan/run identity, or ``None``.

        """
        selected_identity = self._history_identity(identity)
        if selected_identity is None:
            self._selection_pinned_by_user = False
            return
        row = self._history_row_for_identity(
            self._rendered_history_rows,
            selected_identity,
        )
        if row is None:
            self._selection_pinned_by_user = False
            return
        self.current_plotting_identity = selected_identity
        self.current_plotting_row = row
        self._selection_pinned_by_user = True
        self._last_plot_signature = None
        self.refresh_plot(row)
        self._render_epoch_logs_for_row(row, force=True)

    def refresh_plot(self, row):
        """Re-draw accuracy and loss plots from one detached history row.

        Args:
            row: Detached history row whose copied series should be plotted.

        """
        self.tab_acc.clear()
        self.tab_loss.clear()
        train, validation, test = history_metrics(row)
        count = len(train.get(TrainRecordKey.ACC, []))
        epochs = list(range(1, count + 1))

        def series(source, key, length=count):
            return [metric_value(source, key, i) for i in range(length)]

        self.tab_acc.set_series(
            epochs,
            series(train, TrainRecordKey.ACC),
            series(validation, RecordKey.ACC),
            series(test, RecordKey.ACC, len(test.get(RecordKey.ACC, []))),
        )
        self.tab_loss.set_series(
            epochs,
            series(train, TrainRecordKey.LOSS),
            series(validation, RecordKey.LOSS),
        )

    def training_finished(
        self,
        *,
        refresh_ready: bool = True,
        report_unverified: bool = True,
        outcome: TrainingTerminalOutcome | None = None,
    ) -> bool:
        """Report one verified backend terminal outcome.

        A controller stop notification can reach Qt while the asynchronous
        ``TrainCommand`` is still publishing its result.  In that window the
        state query is intentionally non-authoritative.  Do not latch that
        transient read as completion; callers can reconcile after command
        delivery without losing the eventual typed failure.
        """
        if refresh_ready and hasattr(self, "sidebar"):
            self.sidebar.check_ready_to_train()

        if self.training_completed_shown:
            return True

        if outcome is None:
            terminal_state, terminal_detail = self._training_terminal_outcome()
        else:
            terminal_state, terminal_detail = outcome.state, outcome.detail
        messages = {
            TrainingOutcomeState.FAILED: "Training failed · Adjust settings",
            TrainingOutcomeState.CANCELLED: "Training stopped",
            TrainingOutcomeState.COMPLETED: "Training complete · Review results",
        }
        if terminal_state is None or terminal_state not in messages:
            if report_unverified and not self._training_outcome_unverified_shown:
                self._training_outcome_unverified_shown = True
                self.log_text.append(
                    "Training outcome could not be verified. Refresh the workflow "
                    "status before using the results."
                )
                self.show_status_message(
                    "Training outcome could not be verified · Refresh status"
                )
            return False

        self.training_completed_shown = True
        self._ensure_terminal_log_visible(terminal_state, terminal_detail)
        self.show_status_message(messages[terminal_state])
        return True

    def _ensure_terminal_log_visible(
        self,
        terminal_state: TrainingOutcomeState,
        terminal_detail: str | None,
    ) -> None:
        """Keep one terminal line visible after history-log reconstruction."""
        if self._selection_pinned_by_user:
            return
        if terminal_state is TrainingOutcomeState.FAILED:
            detail = terminal_detail or "Training stopped unexpectedly."
            message = f"Training failed: {detail}"
        elif terminal_state is TrainingOutcomeState.CANCELLED:
            message = "Training stopped before completion."
        elif terminal_state is TrainingOutcomeState.COMPLETED:
            message = "All training jobs finished."
        else:
            return
        if message not in self.log_text.toPlainText():
            self.log_text.append(message)

    def _training_terminal_outcome(
        self,
    ) -> tuple[TrainingOutcomeState | None, str | None]:
        """Read the backend's typed terminal outcome without inferring from copy."""
        publication = self._read_panel_publication(self._publication_port)
        if publication is None or not publication.usable:
            return None, None
        outcome = publication.state.training.terminal_outcome
        return outcome.state, outcome.detail

    def show_status_message(self, message: str, timeout_ms: int = 7000) -> bool:
        """Show a non-modal status message on the application status bar."""
        return show_status_message(self, message, timeout_ms)

    def update_panel(self, *args):
        """Refresh Training and commit a direct render only after success."""
        self._update_panel_content(*args)
        self._application_render_ledger.finish_direct_render(
            self._application_view_publication
        )

    def _update_panel_content(self, *args):
        """Update state-changing content from committed application truth."""
        publication = self._read_panel_publication(self._publication_port)
        if publication is not None and publication.usable:
            self._render_training_publication(publication)
        if hasattr(self, "sidebar"):
            self.sidebar.check_ready_to_train(publication=publication)
        if self._publication_port is None or (
            publication is not None and publication.usable
        ):
            self.update_loop()

    def update_loop(self):
        """Handle real-time training updates."""
        # 1. Update History Table
        rows = self._history_for_render()
        if rows is None:
            if self.training_completed_shown and self._last_verified_history_rows:
                rows = self._rows_with_terminal_status(
                    self._last_verified_history_rows,
                )
                self._history_query_unavailable_shown = False
            else:
                self._report_history_query_unavailable()
                return
        self._history_query_unavailable_shown = False
        if not rows:
            self._has_verified_history_render = False
            self._clear_training_display()
            return
        self._rendered_history_rows = list(rows)
        self.history_table.update_history(rows)
        row = self._select_preferred_plot_row(rows)
        identity = self._history_identity(row)
        changed = identity != self.current_plotting_identity
        self.current_plotting_identity = identity
        self.current_plotting_row = row
        if changed:
            self._last_plot_signature = None
            self._selection_pinned_by_user = False
        self._render_epoch_logs_for_row(row, force=changed)
        try:
            signature = self._row_plot_signature(row)
            if self._last_plot_signature != signature:
                self._last_plot_signature = signature
                self.refresh_plot(row)
        except Exception:
            logger.warning(
                "Error reading training epoch data, refreshing plot", exc_info=True
            )
            self.refresh_plot(row)

    def _rows_with_terminal_status(self, rows):
        """Apply an accepted terminal event to a detached busy-query fallback."""
        outcome = self._latest_terminal_outcome
        status_by_outcome = {
            TrainingOutcomeState.COMPLETED: "Completed",
            TrainingOutcomeState.FAILED: "Failed",
            TrainingOutcomeState.CANCELLED: "Stopped",
        }
        status = status_by_outcome.get(outcome.state) if outcome is not None else None
        copied_rows = [dict(row) for row in rows]
        if status is None or not copied_rows:
            return copied_rows
        for row in copied_rows:
            if row.get("is_current_run") and row.get("status") in {
                "Running",
                "Pending",
            }:
                row.update(status=status, is_active=False, is_current_run=False)
                if outcome is not None and outcome.state is TrainingOutcomeState.FAILED:
                    row["status_detail"] = outcome.detail
                break
        return copied_rows

    def _row_plot_signature(self, row):
        """Return a compact signature for every series rendered in the plots."""
        train_metrics, validation_metrics, test_metrics = history_metrics(row)
        return (
            self._series_signature(train_metrics, TrainRecordKey.ACC),
            self._series_signature(train_metrics, TrainRecordKey.LOSS),
            self._series_signature(validation_metrics, RecordKey.ACC),
            self._series_signature(validation_metrics, RecordKey.LOSS),
            self._series_signature(test_metrics, RecordKey.ACC),
        )

    @staticmethod
    def _series_signature(source, key):
        values = source.get(key, []) if hasattr(source, "get") else []
        return tuple(repr(value) for value in values)

    def _render_epoch_logs_for_row(self, row, *, force: bool) -> None:
        """Cache only the displayed log. Rebuild it on selection or metric changes."""
        if self._history_identity(row) is None:
            if force or self._last_log_signature is not None:
                self.log_text.clear()
                self._last_log_signature = None
            return
        train, validation, _ = history_metrics(row)
        keys = (RecordKey.LOSS, RecordKey.ACC, RecordKey.AUC)
        series = (
            *(train.get(key, []) for key in keys),
            *(validation.get(key, []) for key in keys),
            train.get(TrainRecordKey.LR, []),
            train.get(TrainRecordKey.TIME, []),
        )
        epochs = tuple(
            tuple(values[i] if i < len(values) else None for values in series)
            for i in range(self._completed_epoch_count(row))
        )
        signature = (row.get("status"), row.get("status_detail"), epochs)
        if not force and self._last_log_signature == signature:
            return
        self.log_text.clear()
        if not epochs:
            self.log_text.setPlaceholderText(
                "No training epoch logs for the selected run yet."
            )
        for index, values in enumerate(epochs, start=1):
            loss, acc, auc, val_loss, val_acc, val_auc, lr, elapsed = map(
                self._format_metric, values
            )
            self.log_text.append(
                f"Training epoch {index}: train loss={loss} acc={acc} auc={auc}; "
                f"val loss={val_loss} acc={val_acc} auc={val_auc}; "
                f"lr={lr} time={elapsed}"
            )
        self._append_history_terminal_log(row)
        self._last_log_signature = signature

    def _append_history_terminal_log(self, row) -> None:
        """Render terminal copy owned by the selected detached history row."""
        if not isinstance(row, dict):
            return
        status = row.get("status")
        detail = row.get("status_detail")
        if status == "Failed":
            message = (
                str(detail).strip()
                if isinstance(detail, str) and detail.strip()
                else "Training stopped unexpectedly."
            )
            self.log_text.append(f"Training failed: {message}")
        elif status == "Stopped":
            self.log_text.append("Training stopped before completion.")
        elif status in {"Completed", "Completed early"}:
            self.log_text.append(
                str(detail).strip()
                if status == "Completed early"
                and isinstance(detail, str)
                and detail.strip()
                else "All training jobs finished."
            )
        elif status in {"Pending", "Running"} and self.training_completed_shown:
            # A zero-epoch cancellation can leave the authoritative row Pending.
            # Preserve the accepted run outcome without relabelling that row.
            outcome = self._latest_terminal_outcome
            if outcome is not None:
                self._ensure_terminal_log_visible(outcome.state, outcome.detail)

    @staticmethod
    def _completed_epoch_count(row) -> int:
        train_metrics, _, _ = history_metrics(row)
        train_values = train_metrics.get(TrainRecordKey.ACC, [])
        if not train_values:
            train_values = train_metrics.get(TrainRecordKey.LOSS, [])
        train_count = len(train_values)
        try:
            value = row.get("epoch", train_count)
            if not isinstance(value, (int, str)):
                return train_count
            row_epoch = int(value)
        except (TypeError, ValueError):
            return train_count
        if row_epoch <= 0:
            return train_count
        return min(train_count, row_epoch)

    @staticmethod
    def _format_metric(value) -> str:
        if value is None:
            return "N/A"
        try:
            return f"{float(value):.4g}"
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _history_identity(row_or_identity) -> tuple[int, int] | None:
        if not isinstance(row_or_identity, dict):
            return None
        identity = row_or_identity.get("identity", row_or_identity)
        if not isinstance(identity, dict):
            return None
        plan_index = identity.get("plan_index")
        run_index = identity.get("run_index")
        if (
            isinstance(plan_index, bool)
            or not isinstance(plan_index, int)
            or plan_index < 0
            or isinstance(run_index, bool)
            or not isinstance(run_index, int)
            or run_index < 0
        ):
            return None
        return plan_index, run_index

    @classmethod
    def _history_row_for_identity(cls, rows, identity):
        return next(
            (row for row in rows if cls._history_identity(row) == identity),
            None,
        )

    def _history_for_render(self):
        result: CommandResult | None
        publication = self._read_panel_publication(self._publication_port)
        if publication is None or not publication.usable:
            self._has_verified_history_render = False
            return None
        if publication.training_history is not None:
            rows = deepcopy(list(publication.training_history))
            self._has_verified_history_render = bool(rows)
            self._last_verified_history_rows = rows
            return deepcopy(rows)
        query_port = self._query_port
        if query_port is None:
            self._has_verified_history_render = False
            return None
        try:
            result = query_port.query_training_history(
                expected_publication_generation=publication.generation,
            )
        except Exception:
            logger.error(
                "Training history publication is unavailable.",
                exc_info=True,
            )
            self._has_verified_history_render = False
            return None
        if result is None:
            self._has_verified_history_render = False
            return None
        if result.failed:
            return None
        diagnostics = getattr(result, "diagnostics", {}) or {}
        if diagnostics.get("payload_type") != "training_history":
            return None
        diagnostic_rows = diagnostics.get("rows")
        if not isinstance(diagnostic_rows, list):
            return None
        self._has_verified_history_render = bool(diagnostic_rows)
        self._last_verified_history_rows = list(diagnostic_rows)
        return list(self._last_verified_history_rows)

    def _report_history_query_unavailable(self) -> None:
        """Keep the last verified render while a history query is unstable."""
        if (
            self._history_query_unavailable_shown
            or not self._has_verified_history_render
        ):
            return
        self._history_query_unavailable_shown = True
        self.show_status_message(
            "Training view is updating · Keeping the last verified results"
        )

    # check_ready_to_train moved to Sidebar

    def closeEvent(self, event):  # noqa: N802
        """Handle panel close, delegating to base cleanup.

        Args:
            event: The ``QCloseEvent``.

        """
        for attribute_name in ("tab_acc", "tab_loss"):
            metric_tab = getattr(self, attribute_name, None)
            if metric_tab is not None:
                metric_tab.close()
        self.cleanup()
        super().closeEvent(event)

    def begin_training_resource_preview_shutdown(self) -> None:
        """Fence advisory preview work without blocking the GUI thread."""
        sidebar = getattr(self, "sidebar", None)
        shutdown = getattr(sidebar, "_shutdown_training_resource_previews", None)
        if callable(shutdown):
            shutdown()

    def cancel_training_resource_preview_shutdown(self) -> None:
        """Reopen advisory previews after a cancelled desktop close attempt."""
        sidebar = getattr(self, "sidebar", None)
        cancel_shutdown = getattr(
            sidebar,
            "_cancel_training_resource_preview_shutdown",
            None,
        )
        if callable(cancel_shutdown):
            cancel_shutdown()

    def training_resource_preview_background_work_snapshot(
        self,
    ) -> dict[str, int | bool]:
        """Return exact backend preview ownership for desktop close accounting."""
        if self._query_port is None:
            return {"idle": True, "remaining_workers": 0, "alive_workers": 0}
        return self._query_port.training_resource_preview_background_work_snapshot()

    def cleanup(self) -> None:
        """Cancel queued publication work and release observer bridges."""
        self.begin_training_resource_preview_shutdown()
        self._application_render_ledger.cleanup()
        super().cleanup()
