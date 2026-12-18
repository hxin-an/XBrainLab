"""Sidebar widget for the training panel with configuration and execution controls."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QEvent, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QWidget,
)

from XBrainLab.backend.application import (
    ApplicationError,
    ClearTrainingHistoryCommand,
    CommandCapability,
    CommandName,
    ConfigureTrainingCommand,
    DiscardTrainingPreparationCommand,
    ErrorType,
    SaveDatasetSplitCommand,
    StopTrainingCommand,
    TrainCommand,
)
from XBrainLab.backend.application.resource_guard import (
    RISK_BLOCKING,
    RISK_UNKNOWN,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
)
from XBrainLab.backend.application.resource_preflight import (
    ResourcePreflightContractError,
    ResourcePreflightView,
)
from XBrainLab.backend.application.state import has_validation_samples
from XBrainLab.backend.application.training_recommendation import (
    TrainingRecommendation,
)
from XBrainLab.backend.application.training_resource_preview_coordinator import (
    TrainingResourcePreviewTicket,
)
from XBrainLab.backend.application.training_submission import (
    model_configuration,
    training_configuration,
)
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.backend.training.option import class_map_fingerprint
from XBrainLab.backend.utils.logger import logger
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    DatasetSplitDialogBinding,
    blocked_reason,
    execute_application_command,
    execute_application_command_async,
    get_application_view_publication,
    get_command_review_context,
    get_dataset_split_dialog_binding,
    is_stale_publication_result,
    published_capability,
)
from XBrainLab.ui.components.info_panel import (
    PanelSidebar,
    add_sidebar_button,
    sidebar_group,
)
from XBrainLab.ui.components.modal_presentation import (
    AlertSeverity,
    ask_confirmation,
    show_alert,
    show_error,
    show_warning,
)
from XBrainLab.ui.components.user_error_presentation import (
    UnexpectedErrorContext,
    present_unexpected_error,
)
from XBrainLab.ui.dialogs.dataset import DataSplittingDialog
from XBrainLab.ui.dialogs.training import ModelSelectionDialog, TrainingSettingDialog
from XBrainLab.ui.interaction_outcome import InteractionOutcome
from XBrainLab.ui.owned_operation_presenter import OwnedOperationPresenter
from XBrainLab.ui.status import show_status_message
from XBrainLab.ui.styles.stylesheets import Stylesheets

from .resource_message import training_resource_message

_TRAINING_SETTING_SUGGESTION_KEYS = frozenset(
    {
        "epoch",
        "batch_size",
        "learning_rate",
        "repeat",
        "optimizer",
        "evaluation_option",
        "evaluation_strategy",
        "device",
    }
)
_PUBLICATION_UNSET = object()


@dataclass(frozen=True, slots=True)
class _TrainingResourcePreviewTask:
    ticket: TrainingResourcePreviewTicket
    callback: Callable[[TrainingResourcePreviewResult], object]


class TrainingSidebar(PanelSidebar):
    """Collect configuration drafts and dispatch reviewed training commands."""

    def __init__(self, panel, parent=None):
        super().__init__(panel)
        self._training_resource_preview_active_task: (
            _TrainingResourcePreviewTask | None
        ) = None
        self._training_resource_preview_timer = QTimer(self)
        self._training_resource_preview_timer.setInterval(25)
        self._training_resource_preview_timer.timeout.connect(
            self._poll_training_resource_preview
        )
        self._training_resource_preview_token = 0
        self._training_resource_preview_shutdown_requested = False
        if isinstance(panel, QWidget):
            panel.installEventFilter(self)
        application = QApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(
                self._shutdown_training_resource_previews,
            )
        self.init_ui()

    def eventFilter(self, watched, event):  # noqa: N802
        """Stop advisory preview delivery when the owning panel closes."""
        if (
            watched is getattr(self, "panel", None)
            and event is not None
            and event.type() == QEvent.Type.Close
        ):
            self._shutdown_training_resource_previews()
        return super().eventFilter(watched, event)

    def closeEvent(self, event):  # noqa: N802
        """Abandon advisory preview work without delaying widget close."""
        self._shutdown_training_resource_previews()
        super().closeEvent(event)

    def _panel_port(self, name: str):
        panel_state = getattr(self.panel, "__dict__", {})
        return panel_state.get(name) if isinstance(panel_state, dict) else None

    def _application_publication(self):
        publication_port = self._panel_port("_publication_port")
        if publication_port is None:
            return None
        return get_application_view_publication(
            self,
            runtime=publication_port,
        )

    def _command_review_context(self, command_name: CommandName | str):
        publication_port = self._panel_port("_publication_port")
        if publication_port is None:
            return None
        return get_command_review_context(
            self,
            command_name,
            runtime=publication_port,
        )

    def _execute_action(self, command, **kwargs):
        action_port = self._panel_port("_action_port")
        if action_port is None:
            return None
        return execute_application_command(
            self,
            command,
            runtime=action_port,
            **kwargs,
        )

    def _execute_action_async(self, command, **kwargs) -> bool:
        action_port = self._panel_port("_action_port")
        if action_port is None:
            return False
        return execute_application_command_async(
            self,
            command,
            runtime=action_port,
            **kwargs,
        )

    def init_ui(self):
        """Build the sidebar layout with info, configuration, and execution groups."""
        layout = self.scroll_area.content_layout

        self.scroll_area.add_separator()

        # Group 1: Configuration
        config_group, config_layout = sidebar_group("CONFIGURATION", primary=True)

        self.btn_split = add_sidebar_button(
            config_layout, "Dataset Splitting", self.split_data
        )
        self.btn_model = add_sidebar_button(
            config_layout, "Model Selection", self.select_model
        )
        self.btn_setting = add_sidebar_button(
            config_layout, "Training Settings", self.training_setting
        )

        layout.addWidget(config_group)
        layout.addSpacing(Stylesheets.SIDEBAR_GROUP_GAP)

        # Group 2: Execution
        exec_group, exec_layout = sidebar_group("EXECUTION")

        self.btn_start = add_sidebar_button(
            exec_layout,
            "Start Training",
            self.start_training_ui_action,
            Stylesheets.BTN_PRIMARY,
        )
        self.btn_start.setObjectName("TrainingStartButton")
        self.btn_start.setEnabled(False)
        self.btn_stop = add_sidebar_button(
            exec_layout, "Stop Training", self.stop_training, Stylesheets.BTN_WARNING
        )
        self.btn_stop.setObjectName("TrainingStopButton")
        self.btn_stop.setEnabled(False)

        self._training_operation_presenter = OwnedOperationPresenter(
            self,
            cancel_button=self.btn_stop,
            connect_button=False,
            hide_when_idle=False,
        )

        self.btn_clear = add_sidebar_button(
            exec_layout, "Clear History", self.clear_history, Stylesheets.BTN_DANGER
        )

        layout.addWidget(exec_group)
        layout.addStretch()

        # Initial check
        self.check_ready_to_train()

    def set_busy(self, busy: bool) -> None:
        """Prevent duplicate starts without disabling the whole Training page."""
        if busy:
            self.btn_start.setEnabled(False)
            self.btn_start.setToolTip("Training is being prepared.")
            return
        self.check_ready_to_train()

    def check_ready_to_train(
        self,
        *args,
        publication: Any = _PUBLICATION_UNSET,
    ):
        """Check if all configurations are set and enable/disable start button."""
        if publication is _PUBLICATION_UNSET:
            publication = self._application_publication()
        unavailable = "Training state is unavailable right now."
        if not getattr(publication, "usable", False):
            for button in (self.btn_clear, self.btn_start):
                button.setEnabled(False)
                button.setToolTip(unavailable)
            return

        clear = published_capability(publication, CommandName.CLEAR_TRAINING_HISTORY)
        self.btn_clear.setEnabled(clear is not None and clear.enabled)
        if clear is None:
            self.btn_clear.setToolTip("Training history state is unavailable.")
        elif clear.enabled:
            self.btn_clear.setToolTip("Clear training history")
        else:
            self.btn_clear.setToolTip(
                blocked_reason(clear, "Training history cannot be cleared right now.")
            )

        train = published_capability(publication, CommandName.TRAIN)
        self.btn_start.setEnabled(train is not None and train.enabled)
        if train is None:
            self.btn_start.setToolTip(unavailable)
        elif train.enabled:
            self.btn_start.setToolTip("Start Training")
        else:
            self.btn_start.setToolTip(
                blocked_reason(
                    train, "Training is not ready. Check dataset, model, and settings."
                )
            )

    @staticmethod
    def _resource_preflight_from_command_result(
        result: Any,
    ) -> ResourcePreflightView | None:
        """Read the sole typed UI view from backend-owned diagnostics."""
        diagnostics = getattr(result, "diagnostics", {}) or {}
        try:
            return ResourcePreflightView.from_diagnostics(diagnostics)
        except ResourcePreflightContractError:
            return None

    def _show_training_resource_blocking_dialog(self, message: str) -> None:
        if ask_confirmation(
            self,
            severity=AlertSeverity.CRITICAL,
            title="Training Resource Check",
            message=f"Training cannot start safely.\n\n{message}",
            confirm_text="Adjust Settings",
            cancel_text="Cancel",
        ):
            self.training_setting()

    def _show_status(self, message: str) -> None:
        panel_status = getattr(self.panel, "show_status_message", None)
        if callable(panel_status) and panel_status(message):
            return
        show_status_message(self, message)

    # --- Actions ---

    def _configuration_generation(self, target: str) -> int | InteractionOutcome:
        """Capture one reviewed generation before opening any configuration dialog."""
        context = self._command_review_context(CommandName.CONFIGURE_TRAINING)
        capability = getattr(context, "capability", None)
        if context is not None and capability is not None and capability.enabled:
            return context.publication_generation
        message = (
            CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
            if capability is None
            else blocked_reason(
                capability, f"Cannot change {target} while training is running."
            )
        )
        show_warning(self, "Training Configuration Blocked", message)
        subject = "The model" if target == "model" else target.capitalize()
        return InteractionOutcome.blocked(
            f"{subject} cannot be changed while training is running."
        )

    def split_data(
        self,
        *,
        suggested_values: dict[str, str] | None = None,
    ) -> InteractionOutcome:
        """Open the data-splitting dialog and apply the configuration.

        Validates that epoched data exists and training is not running.
        Saves the reviewed specification; datasets are built when training starts.
        """
        publication = self._application_publication()
        generate_capability = published_capability(
            publication, CommandName.CONFIGURE_DATASET_SPLIT
        )
        if self._data_splitting_blocked(generate_capability):
            return InteractionOutcome.blocked("Data splitting is not available.")

        dialog_binding = self._data_splitting_dialog_context(
            expected_publication_generation=getattr(publication, "generation", None),
        )
        if dialog_binding is None:
            return InteractionOutcome.blocked(
                "EEG epochs are unavailable for data splitting."
            )
        saved_specification, requires_reconfigure = self._saved_split_specification(
            publication
        )
        if requires_reconfigure:
            show_warning(
                self,
                "Reconfigure Data Splitting",
                (
                    "The saved split configuration is no longer supported. "
                    "Choose a new split configuration."
                ),
            )

        win = DataSplittingDialog(
            self,
            split_context=dialog_binding.split_context,
            publication_generation=dialog_binding.publication_generation,
            preview_provider=dialog_binding.preview_provider,
            preview_canceller=dialog_binding.preview_canceller,
            initial_values=dict(suggested_values or {}),
            initial_specification=saved_specification,
        )
        if not win.exec():
            return InteractionOutcome.cancelled("Data splitting was cancelled.")

        split_config = win.get_result()
        preview_receipt = win.get_preview_receipt()
        if not split_config or preview_receipt is None:
            return InteractionOutcome.blocked(
                "The accepted data split no longer matches its preview."
            )
        command = SaveDatasetSplitCommand(
            split_config=dict(split_config),
            preview_receipt=preview_receipt,
        )

        if self._execute_action_async(
            command,
            on_result=self._split_saved,
            on_error=self._split_failed,
            busy_target=self,
            expected_publication_generation=dialog_binding.publication_generation,
        ):
            return InteractionOutcome.accepted("Data splitting settings will be saved.")

        show_warning(
            self,
            "Data Splitting Blocked",
            CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
        )
        return InteractionOutcome.blocked(CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE)

    def _split_saved(self, result) -> InteractionOutcome:
        if is_stale_publication_result(result):
            self._show_message_box(
                AlertSeverity.WARNING,
                "Review Data Splitting Again",
                result.message,
            )
            return InteractionOutcome.blocked(result.message)
        if result.failed:
            self._show_message_box(
                AlertSeverity.CRITICAL,
                "Data Splitting Failed",
                result.message,
            )
            return self._interaction_failure_outcome(result)
        self._show_status("Data splitting configuration saved")
        return InteractionOutcome.completed(result.message)

    def _split_failed(self, error: tuple) -> None:
        present_unexpected_error(
            self,
            UnexpectedErrorContext.TRAINING_DATA_SPLITTING,
            error_info=error,
        )

    def _show_message_box(
        self,
        severity: AlertSeverity,
        title: str,
        text: str,
    ) -> None:
        show_alert(self, severity=severity, title=title, message=text)

    def _data_splitting_blocked(
        self,
        generate_capability: CommandCapability | None,
    ) -> bool:
        if generate_capability is None:
            show_warning(
                self,
                "Data Splitting Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return True
        if generate_capability.enabled:
            return False

        show_warning(
            self,
            "Data Splitting Blocked",
            blocked_reason(
                generate_capability,
                "Create EEG epochs before generating training datasets.",
            ),
        )
        return True

    def _data_splitting_dialog_context(
        self,
        *,
        expected_publication_generation: int | None = None,
    ) -> DatasetSplitDialogBinding | None:
        query_port = self._panel_port("_query_port")
        if query_port is None and expected_publication_generation is not None:
            return None
        try:
            if expected_publication_generation is not None:
                binding = get_dataset_split_dialog_binding(
                    self,
                    runtime=query_port,
                    publication_generation=expected_publication_generation,
                )
                if binding is not None and binding.split_context.epoch_available:
                    return binding
        except ApplicationError as exc:
            diagnostics = getattr(exc, "diagnostics", {}) or {}
            stale_context = "requested_generation" in diagnostics and any(
                key in diagnostics
                for key in (
                    "current_generation",
                    "before_generation",
                    "after_generation",
                )
            )
            show_warning(
                self,
                (
                    "Review Data Splitting Again"
                    if stale_context
                    else "Data Splitting Blocked"
                ),
                str(exc),
            )
            return None
        except (TypeError, ValueError):
            pass
        show_warning(
            self, "Data Splitting Blocked", CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
        )
        return None

    @staticmethod
    def _saved_split_specification(
        publication: Any,
    ) -> tuple[DatasetSplitSpecification | None, bool]:
        state = getattr(publication, "state", None)
        dataset = getattr(state, "dataset", None)
        raw_specification = getattr(dataset, "split_specification", None)
        if not isinstance(raw_specification, dict) or not raw_specification:
            return None, False
        try:
            specification = DatasetSplitSpecification.from_payload(raw_specification)
            # Reject old split rules before filling controls with an invalid draft.
            specification.to_config()
        except (TypeError, ValueError):
            return None, True
        return specification, False

    def select_model(
        self,
        suggested_model: str | None = None,
    ) -> InteractionOutcome:
        """Open the model-selection dialog and store the chosen model.

        Blocked while training is running.
        """
        generation = self._configuration_generation("model")
        if isinstance(generation, InteractionOutcome):
            return generation
        model_holder = self._collect_model_selection(suggested_model)
        if isinstance(model_holder, InteractionOutcome):
            return model_holder
        command = model_configuration(model_holder)
        return self._apply_training_configuration(
            command,
            blocked_title="Model Selection Blocked",
            failed_title="Model Selection Failed",
            success_status=f"Model selected: {command.model_name}.",
            expected_publication_generation=generation,
        )

    def configure_training(
        self,
        *,
        suggested_model: str | None = None,
        suggested_values: dict[str, str] | None = None,
    ) -> InteractionOutcome:
        """Collect model and option choices, then commit one atomic command."""
        return self._edit_training(
            suggested_values, select_model=True, suggested_model=suggested_model
        )

    def training_setting(
        self, suggested_values: dict[str, str] | None = None
    ) -> InteractionOutcome:
        return self._edit_training(suggested_values, select_model=False)

    def _edit_training(
        self, suggested_values, *, select_model: bool, suggested_model=None
    ) -> InteractionOutcome:
        target = "training configuration" if select_model else "training settings"
        generation = self._configuration_generation(target)
        if isinstance(generation, InteractionOutcome):
            return generation
        if isinstance(suggested_values, dict):
            suggested_values = {
                key: value
                for key, value in suggested_values.items()
                if key in _TRAINING_SETTING_SUGGESTION_KEYS and isinstance(value, str)
            } or None
        else:
            suggested_values = None
        initial_option = self._training_setting_initial_option(
            suggested_values, expected_publication_generation=generation
        )
        if isinstance(initial_option, InteractionOutcome):
            return initial_option
        model = None
        if select_model:
            holder = self._collect_model_selection(suggested_model)
            if isinstance(holder, InteractionOutcome):
                return holder
            model = model_configuration(holder)
        command = self._collect_training_draft(
            initial_option,
            suggested_values=suggested_values,
            expected_publication_generation=generation,
            model=model,
        )
        if isinstance(command, InteractionOutcome):
            return command
        return self._apply_training_configuration(
            command,
            blocked_title=f"{target.title()} Blocked",
            failed_title=f"{target.title()} Failed",
            success_status=f"{target.capitalize()} saved",
            expected_publication_generation=generation,
        )

    def _collect_model_selection(
        self,
        suggested_model: str | None,
    ) -> Any | InteractionOutcome:
        query_port = self._panel_port("_query_port")
        dialog_kwargs: dict[str, Any] = {
            "initial_model_name": suggested_model
            if isinstance(suggested_model, str)
            else None,
        }
        if query_port is not None:
            dialog_kwargs["query_port"] = query_port
        win = ModelSelectionDialog(
            self,
            **dialog_kwargs,
        )
        if not win.exec():
            return InteractionOutcome.cancelled("Model selection was cancelled.")

        model_holder = win.get_result()
        if model_holder is None:
            message = "No model was selected."
            show_warning(self, "Model Selection", message)
            return InteractionOutcome.failed(message)
        return model_holder

    def _collect_training_draft(
        self,
        initial_option: dict[str, Any],
        *,
        suggested_values: dict[str, str] | None,
        expected_publication_generation: int | None,
        model: ConfigureTrainingCommand | None = None,
    ) -> ConfigureTrainingCommand | InteractionOutcome:
        """Use the same model for preview, recommendations and final submission."""

        def recommend(device: str | None = None) -> TrainingRecommendation | None:
            return self._training_setting_recommendation(
                expected_publication_generation=expected_publication_generation,
                model=model,
                prospective_device=device,
            )

        recommendation = recommend()
        resource_preview_request = self._training_resource_preview_request(
            initial_option,
            recommendation=recommendation,
            proposed_values=suggested_values,
            expected_publication_generation=expected_publication_generation,
            model=model,
        )
        win = TrainingSettingDialog(
            self,
            initial_option=initial_option,
            recommendation=recommendation,
            proposed_values=suggested_values,
            device_recommendation_provider=recommend,
            resource_preview_request=resource_preview_request,
            resource_preview_dispatcher=(
                self._dispatch_training_resource_preview
                if resource_preview_request is not None
                else None
            ),
        )
        if not win.exec():
            return InteractionOutcome.cancelled("Training settings were cancelled.")
        option = win.get_result()
        if option is None:
            message = "No training settings were selected."
            show_warning(self, "Training Settings", message)
            return InteractionOutcome.failed(message)
        return training_configuration(
            option,
            model=model,
            device=win.get_device_value(),
            edited_fields=win.get_edited_recommendation_fields(),
            resource_preview_receipt=win.get_applied_resource_preview_receipt(),
        )

    def _training_setting_initial_option(
        self,
        suggested_values: dict[str, str] | None,
        *,
        expected_publication_generation: int | None = None,
    ) -> dict[str, Any] | InteractionOutcome:
        snapshot = self._training_option_snapshot(
            expected_publication_generation=expected_publication_generation,
        )
        if isinstance(snapshot, InteractionOutcome):
            return snapshot
        initial_option = snapshot
        publication = self._application_publication()
        state = getattr(publication, "state", None)
        dataset = getattr(state, "dataset", None)
        if dataset is not None:
            initial_option["validation_samples_available"] = has_validation_samples(
                dataset
            )
        epoch = getattr(state, "epoch", None)
        event_ids = getattr(epoch, "event_ids", None)
        if isinstance(event_ids, dict):
            class_map = {
                int(index): str(name).strip()
                for name, index in event_ids.items()
                if type(index) is int and isinstance(name, str) and name.strip()
            }
            if class_map and len(class_map) == len(event_ids):
                initial_option["class_map"] = class_map
                initial_option["class_map_fingerprint"] = class_map_fingerprint(
                    class_map
                )
        if suggested_values:
            initial_option.update(suggested_values)
        return initial_option

    def _training_setting_recommendation(
        self,
        *,
        expected_publication_generation: int | None,
        model: ConfigureTrainingCommand | None = None,
        prospective_device: str | None = None,
    ) -> TrainingRecommendation | None:
        """Query the backend starting point only at the dialog-open boundary."""
        query_port = self._panel_port("_query_port")
        if query_port is None:
            return None
        getter = getattr(query_port, "get_training_recommendation", None)
        if not callable(getter):
            return None
        try:
            query_args: dict[str, Any] = {
                "expected_publication_generation": (expected_publication_generation),
            }
            if model is not None and model.model_name is not None:
                query_args.update(
                    prospective_model_name=model.model_name,
                    prospective_model_params=dict(model.model_params),
                )
            if prospective_device is not None:
                query_args["prospective_device"] = prospective_device
            recommendation = getter(**query_args)
        except ApplicationError as exc:
            logger.info("Training recommendation unavailable: %s", exc)
            return None
        if not isinstance(recommendation, TrainingRecommendation):
            logger.info("Training recommendation returned an invalid contract.")
            return None
        return recommendation

    def _training_resource_preview_request(
        self,
        initial_option: dict[str, Any],
        *,
        recommendation: TrainingRecommendation | None,
        proposed_values: dict[str, str] | None,
        expected_publication_generation: int | None,
        model: ConfigureTrainingCommand | None = None,
    ) -> TrainingResourcePreviewRequest | None:
        """Bind visible draft fields to one detached publication input shape."""
        publication = self._application_publication()
        if (
            publication is None
            or expected_publication_generation is None
            or publication.generation != expected_publication_generation
        ):
            return None
        state = publication.state
        epoch = state.epoch
        training = state.training
        if not epoch.available:
            return None

        recommended = recommendation.values if recommendation is not None else None
        batch_value: Any = (
            recommended.batch_size
            if recommended is not None
            else initial_option.get("batch_size")
        )
        optimizer_value: Any = (
            recommended.optimizer
            if recommended is not None
            else initial_option.get("optimizer") or "Adam"
        )
        device_value: Any = initial_option.get("device") or "auto"
        if proposed_values:
            batch_value = proposed_values.get("batch_size", batch_value)
            optimizer_value = proposed_values.get("optimizer", optimizer_value)
            device_value = proposed_values.get("device", device_value)
        try:
            batch_size = int(batch_value)
        except (TypeError, ValueError):
            return None
        if batch_size <= 0:
            return None

        selected = (
            model if model is not None and model.model_name is not None else training
        )
        return TrainingResourcePreviewRequest(
            request_generation=0,
            publication_generation=expected_publication_generation,
            model_name=selected.model_name or training.model_name,
            model_params=dict(selected.model_params or {}),
            device=str(device_value),
            batch_size=batch_size,
            optimizer=str(optimizer_value),
        )

    def _dispatch_training_resource_preview(
        self,
        request: TrainingResourcePreviewRequest,
        callback: Callable[[TrainingResourcePreviewResult], object],
    ) -> bool:
        """Coalesce draft previews while one backend query is in flight."""
        query_port = self._panel_port("_query_port")
        if query_port is None or self._training_resource_preview_shutdown_requested:
            return False

        # Supersede the prior draft even if submitting this one fails.
        self._training_resource_preview_timer.stop()
        self._training_resource_preview_active_task = None
        self._training_resource_preview_token += 1
        token = self._training_resource_preview_token
        submit = getattr(query_port, "begin_training_resource_preview", None)
        if not callable(submit):
            logger.info("Training resource preview query is unavailable.")
            return False
        try:
            ticket = submit(request)
        except Exception as exc:
            logger.info("Training resource preview could not start: %s", exc)
            return False
        if not isinstance(ticket, TrainingResourcePreviewTicket):
            logger.info("Training resource preview returned an invalid ticket.")
            return False
        if token != self._training_resource_preview_token:
            return False
        self._training_resource_preview_active_task = _TrainingResourcePreviewTask(
            ticket, callback
        )
        self._training_resource_preview_timer.start()
        return True

    def _poll_training_resource_preview(self) -> None:
        """Deliver only the latest backend ticket on the GUI thread."""
        task = self._training_resource_preview_active_task
        if task is None or not task.ticket.done:
            return
        self._training_resource_preview_timer.stop()
        self._training_resource_preview_active_task = None
        token = self._training_resource_preview_token
        try:
            result = task.ticket.result(timeout=0.0)
        except Exception as exc:
            if token == self._training_resource_preview_token:
                logger.info("Training resource preview unavailable: %s", exc)
            return
        if token != self._training_resource_preview_token:
            return
        try:
            task.callback(result)
        except RuntimeError:
            logger.info("Training resource preview receiver is no longer available.")

    def _shutdown_training_resource_previews(self, *_args: Any) -> None:
        """Fence backend previews and invalidate callback delivery during close."""
        if self._training_resource_preview_shutdown_requested:
            return
        self._training_resource_preview_shutdown_requested = True
        self._training_resource_preview_token += 1
        self._training_resource_preview_timer.stop()
        self._training_resource_preview_active_task = None
        query_port = self._panel_port("_query_port")
        begin_shutdown = getattr(
            query_port,
            "begin_training_resource_preview_shutdown",
            None,
        )
        if callable(begin_shutdown):
            begin_shutdown()

    def _cancel_training_resource_preview_shutdown(self) -> None:
        """Reopen backend preview admission after a cancelled close attempt."""
        if not self._training_resource_preview_shutdown_requested:
            return
        query_port = self._panel_port("_query_port")
        cancel_shutdown = getattr(
            query_port,
            "cancel_training_resource_preview_shutdown",
            None,
        )
        if callable(cancel_shutdown) and cancel_shutdown():
            self._training_resource_preview_shutdown_requested = False

    def _configuration_blocker(
        self, result, title: str, *, submission_error: str | None = None
    ) -> InteractionOutcome | None:
        """Use one publication check on opening settings and on submitting them."""
        if result is None:
            message = CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
        elif is_stale_publication_result(result):
            title = "Review Training Configuration Again"
            message = result.message
        elif result.failed:
            if submission_error is not None:
                show_error(self, submission_error, result.message)
            else:
                show_warning(
                    self,
                    title if result.recoverable else "Training Settings Failed",
                    result.message,
                )
            return self._interaction_failure_outcome(result)
        else:
            return None
        show_warning(self, title, message)
        return InteractionOutcome.blocked(message)

    def _apply_training_configuration(
        self,
        command: ConfigureTrainingCommand,
        *,
        blocked_title: str,
        failed_title: str,
        success_status: str,
        expected_publication_generation: int | None = None,
    ) -> InteractionOutcome:
        result = self._execute_action(
            command, expected_publication_generation=expected_publication_generation
        )
        blocked = self._configuration_blocker(
            result, blocked_title, submission_error=failed_title
        )
        if blocked is not None:
            return blocked
        self._show_status(success_status)
        return InteractionOutcome.completed(success_status)

    @staticmethod
    def _interaction_failure_outcome(result) -> InteractionOutcome:
        if bool(getattr(result, "recoverable", False)):
            return InteractionOutcome.blocked(result.message)
        return InteractionOutcome.failed(result.message)

    def _training_option_snapshot(
        self,
        *,
        expected_publication_generation: int | None = None,
    ) -> dict | InteractionOutcome:
        query_port = self._panel_port("_query_port")
        if query_port is None:
            result = None
        else:
            result = query_port.query_training_state(
                expected_publication_generation=expected_publication_generation,
            )
        blocked = self._configuration_blocker(result, "Training Settings Blocked")
        if blocked is not None:
            return blocked
        diagnostics = getattr(result, "diagnostics", {}) or {}
        state = diagnostics.get("state")
        training = state.get("training") if isinstance(state, dict) else {}
        option = training.get("training_option") if isinstance(training, dict) else None
        return dict(option) if isinstance(option, dict) else {}

    def start_training_ui_action(self):
        """Schedule resource validation and plan construction off the GUI thread."""
        try:
            review_context = self._command_review_context(CommandName.TRAIN)
            train_capability = getattr(review_context, "capability", None)
            if review_context is None or train_capability is None:
                show_warning(
                    self,
                    "Start Training Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
                return
            if not train_capability.enabled:
                show_warning(
                    self,
                    "Training Not Ready",
                    blocked_reason(
                        train_capability,
                        "Training is not ready.",
                    ),
                )
                return
            self._dispatch_start_training(
                expected_publication_generation=review_context.publication_generation,
            )
        except Exception:
            present_unexpected_error(
                self,
                UnexpectedErrorContext.TRAINING_START,
            )

    def _dispatch_start_training(
        self,
        *,
        resource_preflight_confirmed: bool = False,
        resource_preflight_token: str | None = None,
        unknown_retried: bool = False,
        expected_publication_generation: int | None = None,
    ) -> bool:
        """Dispatch one backend-owned training attempt outside the GUI thread."""
        command = TrainCommand(
            confirmed=True,
            resource_preflight_confirmed=resource_preflight_confirmed,
            resource_preflight_token=resource_preflight_token,
        )

        def _handle_result(result) -> None:
            self._handle_start_training_result(
                result,
                unknown_retried=unknown_retried,
                expected_publication_generation=(expected_publication_generation),
            )

        def _handle_error(error: tuple) -> None:
            self._show_status("Training could not start · Check settings")
            present_unexpected_error(
                self,
                UnexpectedErrorContext.TRAINING_START,
                error_info=error,
            )

        self._show_status("Preparing data split")

        def operation_callback(operation_id: str) -> None:
            self._training_operation_presenter.bind(
                operation_id,
                stage="Preparing training",
            )

        started = self._execute_action_async(
            command,
            on_result=_handle_result,
            on_error=_handle_error,
            busy_target=self,
            expected_publication_generation=expected_publication_generation,
            on_operation_started=operation_callback,
        )
        if started:
            return True
        show_warning(
            self,
            "Start Training Blocked",
            CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
        )
        return False

    def _handle_start_training_result(
        self,
        result: Any,
        *,
        unknown_retried: bool,
        expected_publication_generation: int | None = None,
    ) -> None:
        """Resolve backend resource outcomes on the GUI thread."""
        if not result.failed:
            if self._training_start_ack_is_current():
                self._show_status("Training started")
            return

        if is_stale_publication_result(result):
            self._show_status("Training start changed · Review settings again")
            show_warning(
                self,
                "Review Training Again",
                result.message,
            )
            return

        preflight = self._resource_preflight_from_command_result(result)
        risk_level = preflight.risk_level if preflight is not None else None
        confirmation_required = result.error_type is ErrorType.CONFIRMATION_REQUIRED

        if confirmation_required and preflight is not None:
            if risk_level == RISK_UNKNOWN and not unknown_retried:
                self._show_status("Rechecking training resources...")
                self._dispatch_start_training(
                    unknown_retried=True,
                    expected_publication_generation=(expected_publication_generation),
                )
                return
            if ask_confirmation(
                self,
                severity=AlertSeverity.WARNING,
                title="Training Resource Check",
                message=(
                    training_resource_message(preflight)
                    + "\n\nContinue starting training?"
                ),
                confirm_text="Continue",
                cancel_text="Cancel",
            ):
                challenge = preflight.challenge
                if challenge is None:
                    self._show_status("Training could not start · Recheck resources")
                    show_error(
                        self,
                        "Training Resource Check",
                        "XBrainLab could not verify this resource warning. "
                        "Run the training check again before continuing.",
                    )
                    return
                self._dispatch_start_training(
                    resource_preflight_confirmed=True,
                    resource_preflight_token=challenge.challenge_id,
                    unknown_retried=True,
                    expected_publication_generation=(expected_publication_generation),
                )
            else:
                discard = self._execute_action(
                    DiscardTrainingPreparationCommand(
                        resource_preflight_token=(
                            preflight.challenge.challenge_id
                            if preflight.challenge is not None
                            else None
                        ),
                    ),
                    **(
                        {
                            "expected_publication_generation": (
                                expected_publication_generation
                            )
                        }
                        if expected_publication_generation is not None
                        else {}
                    ),
                )
                if discard is not None and not discard.failed:
                    self._show_status("Training start cancelled")
                else:
                    self._show_status("Training cancellation could not be verified")
            return

        if risk_level == RISK_BLOCKING and preflight is not None:
            self._show_training_resource_blocking_dialog(
                training_resource_message(preflight),
            )
            self._show_status("Training blocked · Adjust settings")
            return

        self._show_status("Training could not start · Check settings")
        show_error(
            self,
            "Error",
            f"Failed to start training: {result.message}",
        )

    def _training_start_ack_is_current(self) -> bool:
        """Reject a command acknowledgement superseded by typed terminal truth."""
        publication = self._application_publication()
        if publication is None:
            return False
        if not bool(getattr(publication, "usable", False)):
            return False
        training = getattr(getattr(publication, "state", None), "training", None)
        outcome = getattr(training, "terminal_outcome", None)
        return outcome is not None and not bool(getattr(outcome, "is_terminal", True))

    def stop_training(self):
        """Request ApplicationService to stop the current training run."""
        if (
            self._training_operation_presenter.active_operation_id is not None
            and self._training_operation_presenter.request_cancel()
        ):
            self._show_status("Training stop requested")
            return
        stop_capability = published_capability(
            self._application_publication(), CommandName.STOP_TRAINING
        )
        if stop_capability is not None and not stop_capability.enabled:
            show_warning(
                self,
                "Stop Training Blocked",
                blocked_reason(stop_capability, "No training run is active."),
            )
            return

        result = (
            self._execute_action(StopTrainingCommand())
            if stop_capability is not None
            else None
        )
        if result is None:
            show_warning(
                self,
                "Stop Training Blocked",
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
            return
        if result.failed:
            show_warning(
                self,
                "Warning",
                f"Failed to stop training: {result.message}",
            )
            return
        self._show_status("Training stop requested")

    def clear_history(self):
        """Clear all training history records.

        Blocked while training is running.
        """
        try:
            publication = self._application_publication()
            if publication is None:
                show_warning(
                    self,
                    "Clear History Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
                return
            clear_capability = published_capability(
                publication,
                CommandName.CLEAR_TRAINING_HISTORY,
            )
            if clear_capability is None:
                show_warning(
                    self,
                    "Clear History Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
                return
            if not clear_capability.enabled:
                show_warning(
                    self,
                    "Clear History Blocked",
                    blocked_reason(
                        clear_capability,
                        "No training history is available to clear.",
                    ),
                )
                return
            if not ask_confirmation(
                self,
                severity=AlertSeverity.WARNING,
                title="Clear Training History",
                message="Clear all training history records? This cannot be undone.",
                confirm_text="Clear history",
                cancel_text="Cancel",
                destructive=True,
            ):
                return
            result = self._execute_action(
                ClearTrainingHistoryCommand(confirmed=True),
                expected_publication_generation=publication.generation,
            )
            if result is None:
                show_warning(
                    self,
                    "Clear History Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
                return
            elif is_stale_publication_result(result):
                show_warning(
                    self,
                    "Review Clear History Again",
                    result.message,
                )
                return
            elif result.failed:
                show_warning(self, "Warning", result.message)
                return

            self._show_status("Training history cleared")
        except Exception:
            present_unexpected_error(
                self,
                UnexpectedErrorContext.TRAINING_HISTORY_CLEAR,
            )

    def on_training_started(self, *, refresh_ready: bool = True):
        """Update button states when training begins."""
        self.btn_stop.setEnabled(True)
        if refresh_ready:
            self.check_ready_to_train()

    def on_training_stopped(self, *, refresh_ready: bool = True):
        """Update button states when training ends."""
        self.btn_stop.setEnabled(False)
        if refresh_ready:
            self.check_ready_to_train()
