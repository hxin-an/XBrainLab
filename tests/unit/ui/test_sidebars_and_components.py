"""Sidebar command, capability, publication, and interaction contracts."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, Mock, patch

import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication, QBoxLayout, QDialog, QGroupBox, QMainWindow

from tests.integration.ui.modal_helpers import answer_dialogs
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from tests.unit.ui.data_split_test_support import split_config_payload
from XBrainLab.backend.application import (
    ChangedState,
    ClearTrainingHistoryCommand,
    CommandCapability,
    CommandName,
    CommandResult,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    ErrorType,
    PreprocessCommand,
    QueryStateCommand,
    ResetPreprocessCommand,
    SaveDatasetSplitCommand,
    StopTrainingCommand,
    TrainCommand,
    get_application_service,
)
from XBrainLab.backend.application.capabilities import CapabilityPolicy
from XBrainLab.backend.application.commands import PreprocessOperation
from XBrainLab.backend.application.epoch_context import EpochDialogContext
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    CommandReviewContext,
    application_ui_runtime,
    execute_application_command,
)
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset.channel_selection_dialog import ChannelSelectionDialog
from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import DataSplittingDialog
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.dataset import sidebar as dataset
from XBrainLab.ui.panels.dataset.sidebar import DatasetSidebar
from XBrainLab.ui.panels.preprocess import sidebar as preprocess
from XBrainLab.ui.panels.preprocess.sidebar import PreprocessSidebar
from XBrainLab.ui.panels.training import sidebar as training
from XBrainLab.ui.panels.training.sidebar import TrainingSidebar
from XBrainLab.ui.status import show_status_message


def _command_result(**diagnostics):
    return SimpleNamespace(
        ok=True,
        failed=False,
        message="ok",
        diagnostics=diagnostics,
    )


def _stale_publication_result(command: CommandName, *, state=None):
    return CommandResult.failure_result(
        command_name=command.value,
        message=(
            "Workflow state changed while this confirmed action was pending. "
            "Review the action again before continuing."
        ),
        state=state,
        changed_state=ChangedState(),
        error_type=ErrorType.PRECONDITION,
        recoverable=True,
        diagnostics={"stale_publication": True},
    )


def _usable_epoch_dialog_context():
    return EpochDialogContext(
        capability=CommandCapability(command_name="create_epoch", enabled=True),
        epoch_handoff={},
        epoch_setup={
            "available_events": [{"name": "left", "count": 2}],
            "recommended_events": ["left"],
        },
        publication_generation=1,
        usable=True,
        unavailable_reason=None,
    )


def _command_failure(command: CommandName, message: str):
    return CommandResult.failure_result(
        command_name=command.value,
        message=message,
        state=None,
        changed_state=ChangedState(),
        error_type=ErrorType.RUNTIME,
        recoverable=False,
    )


def _sidebar_host(qtbot):
    """Only the panel callbacks used by the standalone controls exist here."""

    def unexpected_import():
        pytest.fail("Sidebar unexpectedly started an import")

    window = QMainWindow()
    qtbot.addWidget(window)
    return SimpleNamespace(
        main_window=window,
        update_panel=Mock(),
        import_is_finishing=lambda: False,
        action_handler=SimpleNamespace(
            import_data=unexpected_import,
            reload_interpretation_recipe=unexpected_import,
            _data_interpretation=SimpleNamespace(is_busy=False),
        ),
    )


def _running_trainer():
    """Return a contract-valid trainer whose liveness reads as active."""

    trainer = Trainer([])
    cast(Any, trainer).is_running = MagicMock(return_value=True)
    return trainer


@pytest.fixture
def loaded_publication(sidebar):
    import mne
    import numpy as np

    from XBrainLab.backend.dataset.recording import Raw

    study = Study()
    sidebar.panel.main_window.study = study
    info = mne.create_info(["Cz", "Fz", "Pz"], sfreq=128, ch_types="eeg")
    recording = Raw(
        "sub-01_task-mi_raw.fif",
        mne.io.RawArray(np.zeros((3, 128)), info, verbose=False),
    )
    service = get_application_service(study)
    study.data_manager.loaded_data_list = [recording]
    service.get_state()
    yield service.get_view_publication()
    service.close()


class TestPreprocessSidebar:
    @pytest.fixture
    def sidebar(self, qtbot):
        panel = _sidebar_host(qtbot)
        sb = PreprocessSidebar(panel)
        qtbot.addWidget(sb)
        return sb

    def test_import_pending_disables_preprocess_actions_without_a_warning_modal(
        self,
        sidebar,
        modal_alerts,
    ) -> None:
        sidebar.panel.import_is_finishing = lambda: True
        sidebar.update_sidebar()

        assert not sidebar.import_finishing_label.isHidden()
        assert sidebar.import_finishing_label.text() == "Import is still finishing..."
        assert not sidebar.btn_filter.isEnabled()
        assert not sidebar.btn_epoch.isEnabled()
        assert not sidebar.btn_reset.isEnabled()

        sidebar.open_filtering()

        assert not modal_alerts

    def test_right_sidebars_keep_operation_area_at_consistent_y(self, qtbot):
        from XBrainLab.ui.panels.visualization.control_sidebar import ControlSidebar
        from XBrainLab.ui.styles.stylesheets import Stylesheets

        sidebars = []
        for sidebar_class in (
            DatasetSidebar,
            PreprocessSidebar,
            TrainingSidebar,
            ControlSidebar,
        ):
            panel = _sidebar_host(qtbot)
            sidebar = sidebar_class(panel)
            qtbot.addWidget(sidebar)
            sidebars.append(sidebar)

        for sidebar in sidebars:
            layout = sidebar.layout()
            assert isinstance(layout, QBoxLayout)
            assert layout.stretch(0) == 0
            groups = sidebar.findChildren(QGroupBox)
            primary_group = next(
                group
                for group in groups
                if group.title() in {"IMPORT", "OPERATIONS", "CONFIGURATION"}
            )
            assert (
                primary_group.minimumHeight()
                == Stylesheets.SIDEBAR_PRIMARY_GROUP_MIN_HEIGHT
            )

    def test_update_sidebar_reads_one_atomic_capability_publication(self, sidebar):
        publication = get_application_service(Study()).get_view_publication()

        runtime = SimpleNamespace(get_view_publication=Mock(return_value=publication))
        with patch(
            "XBrainLab.ui.application_capabilities.application_ui_runtime",
            return_value=runtime,
        ):
            sidebar.update_sidebar()

        runtime.get_view_publication.assert_called_once_with()

    def test_open_filtering_dispatches_reviewed_parameters_asynchronously(
        self, sidebar, loaded_publication, allow_real_modals
    ):
        def configure(dialog):
            dialog.l_freq_spin.setValue(2.5)
            dialog.h_freq_spin.setValue(38.0)
            dialog.notch_check.setChecked(True)
            dialog.notch_mode_combo.setCurrentText("60 Hz")
            assert dialog.ok_button.isEnabled()
            dialog.ok_button.click()
            return dialog.result()

        with (
            answer_dialogs((preprocess.FilteringDialog, configure)),
            patch.object(
                preprocess,
                "execute_application_command_async",
                return_value=True,
            ) as dispatch,
            patch.object(
                preprocess,
                "execute_application_command",
            ) as sync_execute,
        ):
            sidebar.open_filtering()

        dispatch.assert_called_once()
        assert dispatch.call_args.args[1] == PreprocessCommand(
            operation=PreprocessOperation.BANDPASS,
            low_freq=2.5,
            high_freq=38.0,
            notch_freq=60.0,
        )
        assert (
            dispatch.call_args.kwargs["expected_publication_generation"]
            == loaded_publication.generation
        )
        sync_execute.assert_not_called()

    def test_open_rereference_binds_query_and_apply_to_reviewed_publication(
        self,
        sidebar,
        loaded_publication,
    ):
        generation = loaded_publication.generation
        with (
            patch.object(
                preprocess,
                "RereferenceDialog",
            ) as dialog,
            patch.object(
                preprocess,
                "execute_application_command_async",
                side_effect=lambda *_args, **kwargs: (
                    kwargs["on_result"](_command_result()) or True
                ),
            ) as execute_async,
            patch.object(
                preprocess,
                "execute_application_command",
                autospec=True,
                return_value=_command_result(preprocessed_rows=[{"channels": ["Cz"]}]),
            ) as query,
        ):
            dialog.return_value.exec.return_value = True
            dialog.return_value.get_result.return_value = ["Cz"]

            sidebar.open_rereference()

        query.assert_called_once_with(
            sidebar,
            QueryStateCommand(query="data_lists"),
            expected_publication_generation=generation,
        )
        execute_async.assert_called_once()
        assert execute_async.call_args.args[1] == PreprocessCommand(
            PreprocessOperation.REREFERENCE, channels=["Cz"]
        )
        assert (
            execute_async.call_args.kwargs["expected_publication_generation"]
            == generation
        )

    def test_open_epoching_without_command_service_fails_closed(
        self, sidebar, modal_alerts
    ):
        window = sidebar.panel.main_window

        def unexpected_refresh(*_args, **_kwargs):
            pytest.fail("Unavailable epoching must not refresh unrelated services")

        window.info_service = SimpleNamespace(render_publication=unexpected_refresh)
        window.agent_manager = SimpleNamespace(
            refresh_backend_status=unexpected_refresh
        )
        with (
            patch.object(preprocess, "EpochingDialog") as dialog,
            patch.object(preprocess, "execute_application_command") as execute,
        ):
            outcome = sidebar.open_epoching()

        assert outcome.status is InteractionStatus.BLOCKED
        execute.assert_not_called()
        dialog.assert_not_called()
        [alert] = modal_alerts
        assert alert[:3] == (
            sidebar,
            AlertSeverity.WARNING,
            "Create EEG Epochs Blocked",
        )

    def test_preprocess_busy_surface_keeps_visible_cancel_enabled(self, sidebar):
        protected_controls = (
            sidebar.btn_filter,
            sidebar.btn_resample,
            sidebar.btn_rereference,
            sidebar.btn_normalize,
            sidebar.btn_epoch,
            sidebar.btn_reset,
        )
        for control in protected_controls:
            control.setEnabled(True)
        sidebar.btn_cancel_operation.setEnabled(True)

        sidebar.set_busy(True)

        assert sidebar.btn_cancel_operation.isEnabled() is True
        assert all(control.isEnabled() is False for control in protected_controls)

    def test_open_epoching_reads_one_context_and_cancels_without_dispatch(
        self, sidebar
    ):
        context = replace(_usable_epoch_dialog_context(), publication_generation=19)
        requests = []

        def read_context():
            requests.append("read")
            return context

        def unexpected_command(*_args, **_kwargs):
            pytest.fail("Cancelled setup must not synchronously execute a command")

        runtime = SimpleNamespace(
            get_epoch_dialog_context=read_context, execute=unexpected_command
        )
        with (
            patch(
                "XBrainLab.ui.application_capabilities.application_ui_runtime",
                return_value=runtime,
            ),
            patch.object(preprocess, "EpochingDialog") as dialog,
            patch.object(preprocess, "execute_application_command_async") as schedule,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            outcome = sidebar.open_epoching()

        assert outcome.status is InteractionStatus.CANCELLED
        assert requests == ["read"]
        schedule.assert_not_called()
        dialog.assert_called_once_with(sidebar, epoch_context=context.epoch_setup)

    @pytest.mark.parametrize(
        ("generation", "baseline", "events", "result", "expected"),
        [
            (
                1,
                (None, 0),
                ["left", "right"],
                _command_result(),
                InteractionStatus.COMPLETED,
            ),
            (
                1,
                None,
                ["left"],
                _command_failure(CommandName.CREATE_EPOCH, "epoch command failed"),
                InteractionStatus.FAILED,
            ),
            (
                23,
                None,
                ["left"],
                _stale_publication_result(CommandName.CREATE_EPOCH),
                InteractionStatus.BLOCKED,
            ),
        ],
    )
    def test_epoch_confirmation_binds_generation_and_reports_terminal_outcome(
        self, sidebar, modal_alerts, generation, baseline, events, result, expected
    ):
        context = replace(
            _usable_epoch_dialog_context(), publication_generation=generation
        )
        with (
            patch.object(preprocess, "get_epoch_dialog_context", return_value=context),
            patch.object(preprocess, "EpochingDialog") as dialog,
            patch.object(
                preprocess, "execute_application_command_async", return_value=True
            ) as schedule,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.get_result.return_value = (
                baseline,
                events.copy(),
                -0.5,
                1.0,
            )
            dialog.return_value.get_confirmation_receipt.return_value = "epoch-receipt"
            messages = []
            sidebar.panel.main_window.statusBar().messageChanged.connect(
                messages.append
            )
            outcome = sidebar.open_epoching()
            assert outcome.status is InteractionStatus.ACCEPTED
            dialog.assert_called_once_with(
                sidebar,
                epoch_context={
                    "available_events": [{"name": "left", "count": 2}],
                    "recommended_events": ["left"],
                },
            )
            schedule.assert_called_once()
            assert schedule.call_args.args[1] == CreateEpochCommand(
                t_min=-0.5,
                t_max=1.0,
                baseline=baseline,
                event_ids=events,
                confirmation_receipt="epoch-receipt",
            )
            dispatch = schedule.call_args.kwargs
            assert dispatch["busy_target"] is sidebar
            assert dispatch["expected_publication_generation"] == generation
            terminal = dispatch["on_result"](result)

        assert terminal.status is expected
        if expected is InteractionStatus.COMPLETED:
            assert messages == ["EEG epochs created. Preprocessing is now locked."]
            assert not modal_alerts
        else:
            severity, title = (
                (AlertSeverity.CRITICAL, "Error")
                if expected is InteractionStatus.FAILED
                else (AlertSeverity.WARNING, "Review EEG Epoch Setup Again")
            )
            assert modal_alerts == [(sidebar, severity, title, result.message)]
            assert not messages

    def test_open_epoching_blocks_typed_unavailable_context_without_defaults(
        self,
        sidebar,
        modal_alerts,
    ):
        unavailable = EpochDialogContext(
            capability=None,
            epoch_handoff=None,
            epoch_setup=None,
            publication_generation=11,
            usable=False,
            unavailable_reason="Workflow state is temporarily unavailable.",
        )

        with (
            patch.object(
                preprocess,
                "get_epoch_dialog_context",
                return_value=unavailable,
            ) as read_dialog_context,
            patch.object(preprocess, "execute_application_command") as execute_command,
            patch.object(preprocess, "EpochingDialog") as epoch_dialog,
        ):
            outcome = sidebar.open_epoching()

        assert outcome.status is InteractionStatus.BLOCKED
        read_dialog_context.assert_called_once_with(sidebar)
        execute_command.assert_not_called()
        epoch_dialog.assert_not_called()
        [alert] = modal_alerts
        assert alert[1] is AlertSeverity.WARNING
        assert "temporarily unavailable" in alert[3]

    def test_reset_preprocess(self, sidebar):
        with (
            patch.object(
                preprocess,
                "ask_confirmation",
                return_value=True,
            ),
            patch.object(preprocess, "show_warning") as mock_warning,
        ):
            sidebar.reset_preprocess()

        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Reset Blocked"

    def test_reset_preprocess_binds_generation_and_stale_result_requires_review(
        self,
        sidebar,
        modal_alerts,
    ):
        study = Study()
        raw = _minimal_raw(Path("sub-01_task-mi_raw.fif"))
        study.data_manager.loaded_data_list = [raw]
        study.data_manager.preprocessed_data_list = [raw]
        sidebar.panel.main_window.study = study
        publication = get_application_service(study).get_view_publication()
        stale_result = _stale_publication_result(
            CommandName.RESET_PREPROCESS, state=publication.state
        )

        with (
            patch.object(
                preprocess,
                "ask_confirmation",
                return_value=True,
            ),
            patch.object(
                preprocess,
                "execute_application_command",
                return_value=stale_result,
            ) as execute,
            patch.object(sidebar, "_show_status") as show_status,
        ):
            sidebar.reset_preprocess()

        assert execute.call_args.kwargs["expected_publication_generation"] == (
            publication.generation
        )
        assert modal_alerts == [
            (
                sidebar,
                AlertSeverity.WARNING,
                "Review Reset Preprocessing Again",
                stale_result.message,
            )
        ]
        show_status.assert_not_called()

    def test_reset_preprocess_uses_reset_capability_when_preprocess_locked(
        self,
        sidebar,
    ):
        study = Study()
        from tests.split_data import split_epochs

        raw_data = _minimal_raw(Path("sub-01_task-mi_raw.fif"))
        study.data_manager.loaded_data_list = [raw_data]
        study.data_manager.preprocessed_data_list = [raw_data]
        study.data_manager.epoch_data = split_epochs(stride=64)
        sidebar.panel.main_window.study = study
        with (
            patch.object(
                preprocess,
                "ask_confirmation",
                return_value=True,
            ) as mock_question,
            patch.object(preprocess, "show_warning") as mock_warning,
            patch.object(
                preprocess,
                "execute_application_command",
                return_value=_command_result(),
            ) as mock_execute,
        ):
            sidebar.reset_preprocess()

        mock_question.assert_called_once()
        mock_warning.assert_not_called()

        assert isinstance(mock_execute.call_args.args[1], ResetPreprocessCommand)
        sidebar.panel.update_panel.assert_not_called()

    def test_reset_preprocess_blocked_by_reset_capability_before_confirm(
        self,
        sidebar,
    ):
        sidebar.panel.main_window.study = Study()
        with (
            patch.object(preprocess, "ask_confirmation") as mock_question,
            patch.object(preprocess, "show_warning") as mock_warning,
        ):
            sidebar.reset_preprocess()

        mock_question.assert_not_called()
        mock_warning.assert_called_once_with(
            sidebar,
            "Reset Blocked",
            "Load raw data before resetting preprocessing.",
        )


# ============ TrainingSidebar ============


class TestTrainingSidebar:
    @pytest.fixture
    def sidebar(self, qtbot):
        panel = _sidebar_host(qtbot)
        # Explicit ports keep these component tests on the same publication/query/action boundary
        # as MainWindow's production wiring; individual tests patch only the
        # port-facing query or command seam they exercise.
        study = Study()
        panel.main_window.study = study
        runtime = application_ui_runtime(panel.main_window)
        assert runtime is not None
        panel._publication_port = runtime
        panel._action_port = runtime
        panel._query_port = runtime
        panel.show_status_message = Mock(
            wraps=lambda message: show_status_message(panel, message)
        )
        sb = TrainingSidebar(panel)
        qtbot.addWidget(sb)
        return sb

    @pytest.mark.parametrize(
        ("suggestion", "model_id"),
        [("sccnet", "xbrainlab.sccnet"), ("not-a-real-model", "braindecode.eegnet")],
    )
    def test_model_selection_confirms_a_catalog_model(
        self, qtbot, suggestion, model_id
    ):
        from XBrainLab.backend.model_base.model_catalog import BraindecodeProviderStatus
        from XBrainLab.ui.dialogs.training import ModelSelectionDialog

        dialog = ModelSelectionDialog(
            None,
            initial_model_name=suggestion,
            provider_status=BraindecodeProviderStatus(True, "1.6.1", "", True),
        )
        qtbot.addWidget(dialog)
        dialog.accept()
        selected = dialog.get_result()
        assert selected is not None
        assert selected.model_id == model_id
        assert "not-a-real-model" not in {spec.model_id for spec in dialog.model_specs}

    def test_check_ready_to_train_uses_published_blockers(self, sidebar):
        sidebar.btn_start.setEnabled(True)
        sidebar.btn_start.setToolTip("Start Training")
        sidebar.check_ready_to_train()

        assert not sidebar.btn_start.isEnabled()
        assert "Load raw data before training" in sidebar.btn_start.toolTip()
        assert "state is unavailable" not in sidebar.btn_start.toolTip()

    @pytest.fixture
    def split_service(self, sidebar):
        from tests.split_data import split_epochs

        study = sidebar.panel.main_window.study
        service = get_application_service(study)
        study.data_manager.epoch_data = split_epochs(stride=64)
        service.get_state()
        return service

    @pytest.fixture
    def review_split(self, allow_real_modals, split_service):
        """Drive step one with the detached preview normally returned by step two."""
        from XBrainLab.backend.application.dataset_split_preview import (
            DatasetSplitPreviewRequest,
        )
        from XBrainLab.backend.splitting.specification import DatasetSplitSpecification

        timer = QTimer()
        timer.setSingleShot(True)

        def schedule(*, accepted=True, preview=True):
            generation = split_service.get_view_publication().generation
            config = split_config_payload()
            spec = DatasetSplitSpecification.from_payload(config)
            observed = []

            def decide():
                dialog = QApplication.activeModalWidget()
                try:
                    assert isinstance(dialog, DataSplittingDialog)
                    observed.append(dialog)
                    if accepted:
                        dialog.split_result = config
                        if preview:
                            request = DatasetSplitPreviewRequest(
                                "sidebar", generation, spec
                            )
                            assert dialog.preview_provider is not None
                            dialog.split_preview_receipt = dialog.preview_provider(
                                request
                            ).receipt
                            assert dialog.split_preview_receipt is not None
                        dialog.accept()
                finally:
                    if dialog is not None and dialog.isVisible():
                        dialog.close()

            timer.timeout.connect(decide)
            timer.start(0)
            return observed

        yield schedule
        timer.stop()

    @pytest.mark.parametrize(
        ("accepted", "status"),
        [(False, InteractionStatus.CANCELLED), (True, InteractionStatus.BLOCKED)],
        ids=["rejected", "missing-preview-receipt"],
    )
    def test_split_data_requires_confirmation_and_preview(
        self, sidebar, split_service, accepted, status, review_split
    ):
        suggestions = {"training_mode": "individual", "split_strategy": "subject"}
        observed = review_split(accepted=accepted, preview=False)
        with patch.object(training, "execute_application_command_async") as dispatch:
            outcome = sidebar.split_data(suggested_values=suggestions)

        assert outcome.status is status
        [dialog] = observed
        assert dialog.initial_values == suggestions
        dispatch.assert_not_called()
        assert not split_service.get_state().dataset.split_spec_saved

    def test_split_data_saves_reviewed_preview_without_replacing_training_data(
        self, sidebar, modal_alerts, split_service, review_split
    ):
        from tests.split_data import materialized_dataset
        from XBrainLab.backend.application.dataset_split_preview import (
            DatasetSplitContext,
        )
        from XBrainLab.backend.splitting.specification import DatasetSplitSpecification

        study = split_service.study
        dataset = materialized_dataset(study.data_manager.epoch_data)
        generator = study.get_datasets_generator(dataset.config)
        trainer = Trainer([])
        study.data_manager.datasets = [dataset]
        study.data_manager.dataset_generator = generator
        study.training_manager.trainer = trainer
        split_service.get_state()
        generation = split_service.get_view_publication().generation
        config = split_config_payload()
        spec = DatasetSplitSpecification.from_payload(config)
        observed = review_split()
        with (
            patch.object(
                training,
                "get_application_view_publication",
                wraps=training.get_application_view_publication,
            ) as read_publication,
            patch.object(training, "execute_application_command") as sync,
            patch.object(
                training,
                "execute_application_command_async",
                return_value=True,
            ) as dispatch,
        ):
            outcome = sidebar.split_data()

        assert outcome.status is InteractionStatus.ACCEPTED
        [dialog] = observed
        context = dialog.split_context
        assert isinstance(context, DatasetSplitContext)
        assert context.epoch_available and context.trial_count == 12
        assert dialog.publication_generation == generation
        assert dialog.initial_specification is None
        assert dialog.initial_values == {}
        assert (
            dialog.preview_canceller
            == sidebar.panel._query_port.cancel_dataset_split_preview
        )
        receipt = dialog.split_preview_receipt
        dispatch.assert_called_once()
        assert not modal_alerts
        read_publication.assert_called_once_with(
            sidebar, runtime=sidebar.panel._publication_port
        )
        sync.assert_not_called()
        command = dispatch.call_args.args[1]
        callbacks = dispatch.call_args.kwargs
        assert isinstance(command, SaveDatasetSplitCommand)
        assert command.split_config == config
        assert command.preview_receipt is receipt and receipt is not None
        assert callbacks["expected_publication_generation"] == generation
        assert callbacks["runtime"] is sidebar.panel._action_port
        sidebar.panel.show_status_message.assert_not_called()
        result = callbacks["runtime"].execute(
            command, expected_publication_generation=generation
        )
        assert result.ok, result.message
        assert callbacks["on_result"](result).status is InteractionStatus.COMPLETED
        sidebar.panel.show_status_message.assert_called_once_with(
            "Data splitting configuration saved"
        )
        assert (
            sidebar.panel.main_window.statusBar().currentMessage()
            == "Data splitting configuration saved"
        )
        saved = split_service.get_state().dataset
        assert saved.split_specification == spec.to_payload()
        assert (
            saved.split_preview_summary["materialization_digest"]
            == receipt.materialization_digest
        )
        assert study.data_manager.datasets == [dataset]
        assert study.data_manager.dataset_generator is generator
        assert study.training_manager.trainer is trainer

    @pytest.mark.parametrize("failure", ["not-started", "stale", "failed"])
    def test_split_data_reports_dispatch_and_terminal_failures(
        self, sidebar, modal_alerts, split_service, failure, review_split
    ):
        generation = split_service.get_view_publication().generation
        observed = review_split()
        with (
            patch.object(
                training,
                "execute_application_command_async",
                return_value=failure != "not-started",
            ) as dispatch,
            patch.object(training, "execute_application_command") as sync,
        ):
            outcome = sidebar.split_data()
            dispatch.assert_called_once()
            [dialog] = observed
            assert (
                dispatch.call_args.args[1].preview_receipt
                is dialog.split_preview_receipt
            )
            callbacks = dispatch.call_args.kwargs
            assert callbacks["expected_publication_generation"] == generation
            if failure == "not-started":
                assert outcome.status is InteractionStatus.BLOCKED
                assert modal_alerts == [
                    (
                        sidebar,
                        AlertSeverity.WARNING,
                        "Data Splitting Blocked",
                        CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                    )
                ]
            else:
                assert outcome.status is InteractionStatus.ACCEPTED
                if failure == "stale":
                    result = _stale_publication_result(
                        CommandName.CONFIGURE_DATASET_SPLIT
                    )
                    status = InteractionStatus.BLOCKED
                    severity, title = (
                        AlertSeverity.WARNING,
                        "Review Data Splitting Again",
                    )
                else:
                    result = _command_failure(
                        CommandName.CONFIGURE_DATASET_SPLIT, "generation failed"
                    )
                    status = InteractionStatus.FAILED
                    severity, title = AlertSeverity.CRITICAL, "Data Splitting Failed"
                terminal = callbacks["on_result"](result)
                assert terminal.status is status
                assert modal_alerts == [(sidebar, severity, title, result.message)]
        sync.assert_not_called()
        sidebar.panel.show_status_message.assert_not_called()

    @staticmethod
    def _assert_split_blocked(sidebar, modal_alerts, message):
        with patch.object(training, "DataSplittingDialog") as dialog:
            outcome = sidebar.split_data()
        assert outcome.status is InteractionStatus.BLOCKED
        dialog.assert_not_called()
        assert modal_alerts == [
            (sidebar, AlertSeverity.WARNING, "Data Splitting Blocked", message)
        ]

    def test_split_data_requires_epochs_before_dialog(self, sidebar, modal_alerts):
        self._assert_split_blocked(
            sidebar,
            modal_alerts,
            "Create EEG epochs before building the training dataset.",
        )

    def test_split_data_refuses_missing_dialog_binding(
        self, sidebar, split_service, modal_alerts
    ):
        generation = split_service.get_view_publication().generation
        with patch.object(
            training, "get_dataset_split_dialog_binding", return_value=None
        ) as get_binding:
            self._assert_split_blocked(
                sidebar, modal_alerts, CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
            )
        get_binding.assert_called_once_with(
            sidebar,
            runtime=sidebar.panel._query_port,
            publication_generation=generation,
        )

    def test_select_model_dialog_rejection_returns_cancelled_and_passes_suggestion(
        self,
        sidebar,
    ):
        with (
            patch.object(training, "ModelSelectionDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            outcome = sidebar.select_model("sccnet")

        assert outcome.status is InteractionStatus.CANCELLED
        dialog.assert_called_once_with(
            sidebar,
            initial_model_name="sccnet",
            query_port=sidebar.panel._query_port,
        )

    @pytest.fixture
    def training_option(self):
        import torch

        from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption

        return TrainingOption(
            output_dir="./snapshot-output",
            optim=torch.optim.Adam,
            optim_params={},
            use_cpu=True,
            gpu_idx=None,
            epoch=7,
            bs=16,
            lr=0.002,
            checkpoint_epoch=2,
            evaluation_option=TrainingEvaluation.LAST_EPOCH,
            repeat_num=3,
        )

    def test_configure_training_handoff_cancel_preserves_real_study_state(
        self, sidebar, training_option
    ):
        import torch

        from XBrainLab.backend.model_base.EEGNet import EEGNet

        study = sidebar.panel.main_window.study
        existing_model = ModelHolder(
            torch.nn.Linear,
            {"in_features": 2, "out_features": 2},
        )
        study.training_manager.apply_configuration(
            model_holder=existing_model, training_option=training_option
        )
        service = get_application_service(study)
        before = service.get_state().training
        with (
            patch.object(training, "ModelSelectionDialog") as model_dialog,
            patch.object(training, "TrainingSettingDialog") as setting_dialog,
            patch.object(training, "execute_application_command") as execute,
        ):
            model_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            model_dialog.return_value.get_result.return_value = ModelHolder(EEGNet, {})
            setting_dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            outcome = sidebar.configure_training(
                suggested_model="EEGNet", suggested_values={"batch_size": "32"}
            )

        assert outcome.status is InteractionStatus.CANCELLED
        execute.assert_not_called()
        assert setting_dialog.call_args.kwargs["initial_option"]["epoch"] == 7
        assert service.get_state().training == before
        assert (
            study.training_manager.model_holder.target_model
            is existing_model.target_model
        )
        assert (
            study.training_manager.model_holder.model_params_map
            == existing_model.model_params_map
        )

    def test_configure_training_handoff_commits_both_choices_once(
        self, sidebar, training_option
    ):
        from XBrainLab.backend.model_base.EEGNet import EEGNet

        model_holder = ModelHolder(EEGNet, {"dropout": 0.25}, "/tmp/eegnet.pt")
        option = training_option
        option.epoch, option.bs, option.lr = 12, 32, 0.001
        option.repeat_num, option.checkpoint_epoch = 2, 3
        option.optim_params = {"weight_decay": 0.01}
        option.output_dir = "./atomic-output"
        option.evaluation_option = SimpleNamespace(value="val_acc")

        with (
            patch.object(training, "ModelSelectionDialog") as model_dialog,
            patch.object(training, "TrainingSettingDialog") as setting_dialog,
            patch.object(
                training,
                "execute_application_command",
                return_value=_command_result(),
            ) as execute_command,
        ):
            model_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            model_dialog.return_value.get_result.return_value = model_holder
            setting_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            setting_dialog.return_value.get_result.return_value = option
            setting_dialog.return_value.get_device_value.return_value = "cuda:1"
            setting_dialog.return_value.get_applied_resource_preview_receipt.return_value = None

            outcome = sidebar.configure_training(
                suggested_model="EEGNet",
                suggested_values={"batch_size": "32", "learning_rate": "0.001"},
            )

        assert outcome.status is InteractionStatus.COMPLETED
        execute_command.assert_called_once()
        command = execute_command.call_args.args[1]
        assert isinstance(command, ConfigureTrainingCommand)
        assert command.model_name == "EEGNet"
        assert command.model_params == {"dropout": 0.25}
        assert command.pretrained_weight_path == "/tmp/eegnet.pt"
        assert command.epoch == 12
        assert command.batch_size == 32
        assert command.learning_rate == 0.001
        assert command.repeat == 2
        assert command.device == "cuda:1"
        assert command.optimizer == "Adam"
        assert command.optimizer_params == {"weight_decay": 0.01}
        assert command.save_checkpoints_every == 3
        assert command.output_dir == "./atomic-output"
        assert command.evaluation_option == "val_acc"

    def test_select_model_button_click_does_not_forward_checked_state(
        self,
        sidebar,
    ):
        with (
            patch.object(training, "ModelSelectionDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            sidebar.btn_model.click()

        dialog.assert_called_once_with(
            sidebar,
            initial_model_name=None,
            query_port=sidebar.panel._query_port,
        )

    @pytest.mark.parametrize(
        ("action", "dialog_name", "title", "success"),
        [
            (
                "select_model",
                "ModelSelectionDialog",
                "Model Selection",
                "Model selected: EEGNet.",
            ),
            (
                "training_setting",
                "TrainingSettingDialog",
                "Training Settings",
                "Training settings saved",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "status",
        [
            InteractionStatus.COMPLETED,
            InteractionStatus.BLOCKED,
            InteractionStatus.FAILED,
        ],
    )
    def test_configuration_dispatch_and_result(
        self,
        sidebar,
        modal_alerts,
        training_option,
        action,
        dialog_name,
        title,
        success,
        status,
    ):
        from copy import copy

        from XBrainLab.backend.model_base.EEGNet import EEGNet

        study = sidebar.panel.main_window.study
        service = get_application_service(study)
        if action == "training_setting":
            study.training_manager.apply_configuration(training_option=training_option)
            service.get_state()
            selection = copy(training_option)
            selection.epoch = 12
        else:
            selection = ModelHolder(EEGNet, {"f1": 8})
        publication = service.get_view_publication()
        with (
            patch.object(training, dialog_name) as dialog,
            patch.object(
                training,
                "execute_application_command",
                wraps=execute_application_command,
            ) as execute,
        ):
            if status is InteractionStatus.BLOCKED:
                execute.return_value = None
            elif status is InteractionStatus.FAILED:
                execute.return_value = _command_failure(
                    CommandName.CONFIGURE_TRAINING, "configuration failed"
                )
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.get_result.return_value = selection
            if action == "training_setting":
                dialog.return_value.get_device_value.return_value = "cpu"
                dialog.return_value.get_edited_recommendation_fields.return_value = ()
                dialog.return_value.get_applied_resource_preview_receipt.return_value = None
            outcome = getattr(sidebar, action)()

        execute.assert_called_once()
        command = execute.call_args.args[1]
        assert isinstance(command, ConfigureTrainingCommand)
        assert execute.call_args.kwargs["runtime"] is sidebar.panel._action_port
        assert (
            execute.call_args.kwargs["expected_publication_generation"]
            == publication.generation
        )
        if action == "select_model":
            assert command.model_name == "EEGNet"
            assert command.model_params == {"f1": 8}
        else:
            initial = dialog.call_args.kwargs["initial_option"]
            assert initial["epoch"] == 7
            assert command.epoch == 12
            assert initial["batch_size"] == command.batch_size == 16

        assert outcome.status is status, outcome.message
        if status is InteractionStatus.BLOCKED:
            assert modal_alerts == [
                (
                    sidebar,
                    AlertSeverity.WARNING,
                    f"{title} Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
            ]
        elif status is InteractionStatus.FAILED:
            assert modal_alerts == [
                (
                    sidebar,
                    AlertSeverity.CRITICAL,
                    f"{title} Failed",
                    "configuration failed",
                )
            ]
        else:
            assert not modal_alerts
            assert outcome.message == success
            sidebar.panel.show_status_message.assert_called_once_with(success)
        if status is not InteractionStatus.COMPLETED:
            sidebar.panel.show_status_message.assert_not_called()
            assert service.get_state().training == publication.state.training
        elif action == "training_setting":
            assert study.training_manager.training_option.epoch == 12
        else:
            assert study.training_manager.model_holder.model_params_map["f1"] == 8

    @pytest.mark.parametrize(
        ("action", "dialog_name"),
        [
            ("select_model", "ModelSelectionDialog"),
            ("training_setting", "TrainingSettingDialog"),
            ("configure_training", "ModelSelectionDialog"),
        ],
    )
    def test_running_study_blocks_configuration_before_dialog(
        self, sidebar, action, dialog_name
    ):
        study = sidebar.panel.main_window.study
        study.training_manager.trainer = _running_trainer()
        assert get_application_service(study).get_state().active_training.is_running
        with (
            patch.object(training, dialog_name) as dialog,
            patch.object(training, "show_warning") as warning,
        ):
            outcome = getattr(sidebar, action)()

        assert outcome.status is InteractionStatus.BLOCKED
        dialog.assert_not_called()
        warning.assert_called_once_with(
            sidebar,
            "Training Configuration Blocked",
            "Stop training before changing training configuration.",
        )

    @pytest.mark.parametrize(
        ("action", "dialog_name", "title"),
        [
            ("split_data", "DataSplittingDialog", "Data Splitting Blocked"),
            ("select_model", "ModelSelectionDialog", "Training Configuration Blocked"),
            (
                "training_setting",
                "TrainingSettingDialog",
                "Training Configuration Blocked",
            ),
            ("stop_training", "ask_confirmation", "Stop Training Blocked"),
            ("clear_history", "ask_confirmation", "Clear History Blocked"),
        ],
    )
    @pytest.mark.parametrize(
        "partial", [False, True], ids=["missing-publication", "missing-key"]
    )
    def test_training_actions_require_published_capability(
        self, sidebar, modal_alerts, action, dialog_name, title, partial
    ):
        publication = None
        if partial:
            publication = replace(
                sidebar.panel._publication_port.get_view_publication(),
                capabilities=CapabilityPolicy({}),
            )
        sidebar.panel._publication_port = SimpleNamespace(
            get_view_publication=lambda: publication
        )
        with (
            patch.object(training, dialog_name) as dialog,
            patch.object(training, "execute_application_command") as sync,
            patch.object(training, "execute_application_command_async") as dispatch,
        ):
            outcome = getattr(sidebar, action)()

        if dialog_name != "ask_confirmation":
            assert outcome.status is InteractionStatus.BLOCKED
        assert modal_alerts == [
            (
                sidebar,
                AlertSeverity.WARNING,
                title,
                CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
            )
        ]
        dialog.assert_not_called()
        sync.assert_not_called()
        dispatch.assert_not_called()

    def test_stop_training_uses_backend_capability(self, sidebar):
        study = sidebar.panel.main_window.study
        study.training_manager.trainer = _running_trainer()
        assert get_application_service(study).get_state().active_training.is_running
        sidebar.on_training_started()
        assert sidebar.btn_stop.isEnabled()
        with patch.object(
            training,
            "execute_application_command",
            return_value=_command_result(),
        ) as execute:
            sidebar.btn_stop.click()

        execute.assert_called_once()
        assert isinstance(execute.call_args.args[1], StopTrainingCommand)
        sidebar.panel.show_status_message.assert_called_once_with(
            "Training stop requested"
        )
        sidebar.on_training_stopped()
        assert not sidebar.btn_stop.isEnabled()

    @pytest.mark.parametrize(
        ("action", "title", "reason"),
        [
            ("stop_training", "Stop Training Blocked", "No training run is active."),
            (
                "clear_history",
                "Clear History Blocked",
                "No training history is available to clear.",
            ),
        ],
    )
    def test_empty_study_blocks_training_controls_before_confirmation(
        self, sidebar, action, title, reason
    ):
        with (
            patch.object(training, "ask_confirmation") as confirm,
            patch.object(training, "execute_application_command") as execute,
            patch.object(training, "show_warning") as warning,
        ):
            getattr(sidebar, action)()

        confirm.assert_not_called()
        execute.assert_not_called()
        warning.assert_called_once_with(sidebar, title, reason)

    @pytest.mark.parametrize("response", ["cancelled", "stale", "cleared"])
    def test_clear_history_requires_confirmation_for_reviewed_generation(
        self, sidebar, response
    ):
        command_name = CommandName.CLEAR_TRAINING_HISTORY
        capability = CommandCapability(
            command_name=command_name.value,
            enabled=True,
            destructive=True,
            confirmation_required=True,
        )
        publication = replace(
            sidebar.panel._publication_port.get_view_publication(),
            generation=43,
            capabilities=CapabilityPolicy({command_name: capability}),
        )
        sidebar.panel._publication_port = SimpleNamespace(
            get_view_publication=lambda: publication
        )
        result = (
            _stale_publication_result(command_name)
            if response == "stale"
            else _command_result()
        )
        with (
            patch.object(
                training,
                "ask_confirmation",
                return_value=response != "cancelled",
            ) as confirm,
            patch.object(
                training,
                "execute_application_command",
                return_value=result,
            ) as execute,
            patch.object(training, "show_warning") as warning,
        ):
            sidebar.clear_history()

        confirm.assert_called_once()
        assert confirm.call_args.kwargs["destructive"]
        if response == "cancelled":
            execute.assert_not_called()
        else:
            execute.assert_called_once()
            assert execute.call_args.args[1] == ClearTrainingHistoryCommand(
                confirmed=True
            )
            assert (
                execute.call_args.kwargs["expected_publication_generation"]
                == publication.generation
            )
        if response == "stale":
            warning.assert_called_once_with(
                sidebar, "Review Clear History Again", result.message
            )
        else:
            warning.assert_not_called()
        if response == "cleared":
            sidebar.panel.show_status_message.assert_called_once_with(
                "Training history cleared"
            )
        else:
            sidebar.panel.show_status_message.assert_not_called()

    @pytest.mark.parametrize(
        ("recoverable", "expected_status", "expected_title"),
        [
            (None, InteractionStatus.BLOCKED, "Training Settings Blocked"),
            (True, InteractionStatus.BLOCKED, "Training Settings Blocked"),
            (False, InteractionStatus.FAILED, "Training Settings Failed"),
        ],
        ids=["missing-snapshot", "recoverable", "nonrecoverable"],
    )
    def test_training_setting_stops_when_state_snapshot_query_fails(
        self,
        sidebar,
        modal_alerts,
        recoverable,
        expected_status,
        expected_title,
    ):
        failure = None
        expected_message = CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
        suggestions = {"batch_size": "32"} if recoverable is None else None
        if recoverable is not None:
            expected_message = "Training state is unavailable."
            failure = SimpleNamespace(
                failed=True,
                recoverable=recoverable,
                message=expected_message,
                diagnostics={},
            )
        query = MagicMock(return_value=failure)
        sidebar.panel._query_port = SimpleNamespace(query_training_state=query)
        with (
            patch.object(training, "TrainingSettingDialog") as dialog,
            patch.object(training, "execute_application_command") as execute,
        ):
            outcome = sidebar.training_setting(suggestions)

        query.assert_called_once()
        execute.assert_not_called()
        assert outcome.status is expected_status
        assert outcome.message == expected_message
        dialog.assert_not_called()
        assert modal_alerts == [
            (sidebar, AlertSeverity.WARNING, expected_title, expected_message)
        ]

    def test_training_setting_merges_snapshot_with_allowed_suggestions(
        self,
        sidebar,
    ):
        snapshot = {
            "epoch": 7,
            "batch_size": 16,
            "learning_rate": 0.002,
            "repeat": 3,
            "optimizer": "Adam",
            "device": "cpu",
            "checkpoint_epoch": 2,
            "output_dir": "./saved-output",
            "evaluation_option": "val_loss",
            "validation_samples_available": False,
            "validation_sample_count": 0,
        }
        suggestions = {
            "epoch": "12",
            "batch_size": "64",
            "learning_rate": "0.0005",
            "repeat": "4",
            "optimizer": "SGD",
            "device": "cuda:0",
            "output_dir": "./suggested-output",
            "training_algorithm": "replacement",
        }
        sidebar.panel._query_port = SimpleNamespace(
            query_training_state=lambda **_: _command_result(
                state={"training": {"training_option": snapshot}}
            )
        )
        with patch.object(training, "TrainingSettingDialog") as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            outcome = sidebar.training_setting(suggestions)

        assert outcome.status is InteractionStatus.CANCELLED
        initial_option = dialog.call_args.kwargs["initial_option"]
        assert initial_option == {
            "epoch": "12",
            "batch_size": "64",
            "learning_rate": "0.0005",
            "repeat": "4",
            "optimizer": "SGD",
            "device": "cuda:0",
            "checkpoint_epoch": 2,
            "output_dir": "./saved-output",
            "evaluation_option": "val_loss",
            "validation_samples_available": False,
            "validation_sample_count": 0,
        }
        assert snapshot["epoch"] == 7

    def test_start_training_reports_real_empty_study_blocker_before_dispatch(
        self, sidebar
    ):
        with (
            patch.object(training, "show_warning") as warning,
            patch.object(training, "show_error") as error,
            patch.object(training, "execute_application_command_async") as execute,
        ):
            sidebar.start_training_ui_action()

        warning.assert_called_once()
        assert warning.call_args.args[1] == "Training Not Ready"
        assert "Load raw data before training" in warning.call_args.args[2]
        error.assert_not_called()
        execute.assert_not_called()

    @pytest.mark.parametrize("scheduled", [True, False])
    def test_reviewed_start_dispatches_exactly_once_without_second_prompt(
        self, sidebar, modal_alerts, scheduled
    ):
        review = CommandReviewContext(
            capability=CommandCapability(
                command_name=CommandName.TRAIN.value,
                enabled=True,
                requires_confirmation=True,
            ),
            publication_generation=17,
        )

        def dispatch(*args, on_result, **kwargs):
            if scheduled:
                on_result(_command_result())
            return scheduled

        with (
            patch.object(
                training,
                "get_command_review_context",
                return_value=review,
            ),
            patch.object(
                training,
                "execute_application_command_async",
                side_effect=dispatch,
            ) as execute,
            patch.object(sidebar, "check_ready_to_train") as check_ready,
        ):
            sidebar.start_training_ui_action()

        execute.assert_called_once()
        command = execute.call_args.args[1]
        assert isinstance(command, TrainCommand)
        assert command.confirmed is True
        assert execute.call_args.kwargs["expected_publication_generation"] == 17
        check_ready.assert_not_called()
        if scheduled:
            assert not modal_alerts
        else:
            [alert] = modal_alerts
            assert alert[:3] == (
                sidebar,
                AlertSeverity.WARNING,
                "Start Training Blocked",
            )
            assert "could not safely complete" in alert[3]


# ============ DatasetSidebar ============


class TestDatasetSidebar:
    @pytest.fixture
    def sidebar(self, qtbot):
        panel = _sidebar_host(qtbot)
        sidebar = DatasetSidebar(panel)
        qtbot.addWidget(sidebar)
        return sidebar

    def test_update_sidebar_restores_published_import_actions(
        self, sidebar, loaded_publication
    ):
        sidebar.import_btn.setToolTip("Unavailable")
        sidebar.reload_recipe_btn.setToolTip("Unavailable")
        sidebar.update_sidebar()

        assert sidebar.import_btn.toolTip() == (
            "Choose EEG files or a folder, review metadata and labels, then import"
        )
        assert sidebar.reload_recipe_btn.toolTip() == (
            "Review a saved import recipe before applying it"
        )

    @pytest.mark.parametrize(
        ("missing_port", "message"),
        [
            (False, "Load raw data before preprocessing."),
            (True, "Channel selection availability is unavailable right now."),
        ],
    )
    def test_channel_selection_blocks_before_dialog(
        self, sidebar, missing_port, message, modal_alerts
    ):
        if not missing_port:
            sidebar.panel.main_window.study = Study()
        with (
            patch(
                "XBrainLab.ui.dialogs.dataset.channel_selection_dialog.ChannelSelectionDialog"
            ) as dialog,
            patch.object(dataset, "execute_application_command") as execute,
        ):
            outcome = sidebar.open_channel_selection()

        assert outcome.status is InteractionStatus.BLOCKED
        assert outcome.message == message
        assert modal_alerts == [
            (sidebar, AlertSeverity.WARNING, "Channel Selection Blocked", message)
        ]
        dialog.assert_not_called()
        execute.assert_not_called()

    @pytest.mark.parametrize(
        "available", [True, False], ids=["saved", "missing-action-port"]
    )
    def test_channel_selection_dispatches_only_reviewed_channels(
        self, sidebar, modal_alerts, loaded_publication, available, allow_real_modals
    ):
        def deselect_fz(dialog):
            assert dialog.parentWidget() is sidebar
            assert sidebar.findChildren(ChannelSelectionDialog) == [dialog]
            channels = dialog.list_widget
            assert [channels.item(i).text() for i in range(channels.count())] == [
                "Cz",
                "Fz",
                "Pz",
            ]
            channels.item(1).setCheckState(Qt.CheckState.Unchecked)
            dialog.accept()
            return dialog.result()

        with (
            answer_dialogs((ChannelSelectionDialog, deselect_fz)),
            patch.object(
                dataset,
                "execute_application_command",
                wraps=execute_application_command,
            ) as execute,
        ):
            if not available:
                execute.return_value = None
            outcome = sidebar.open_channel_selection()

        execute.assert_called_once()
        command = execute.call_args.args[1]
        assert isinstance(command, PreprocessCommand)
        assert command.operation is PreprocessOperation.SELECT_CHANNELS
        assert command.channels == ["Cz", "Pz"]
        kwargs = execute.call_args.kwargs
        assert (
            kwargs["expected_publication_generation"] == loaded_publication.generation
        )
        boundary = kwargs["reviewed_preprocess_boundary"]
        assert boundary.publication_generation == loaded_publication.generation
        assert boundary.publication_revision == loaded_publication.revision
        assert boundary.state == loaded_publication.state
        sidebar.panel.update_panel.assert_not_called()
        study = sidebar.panel.main_window.study
        if available:
            assert outcome.status is InteractionStatus.COMPLETED, outcome.message
            assert study.loaded_data_list[0].get_mne().ch_names == ["Cz", "Pz"]
            assert study.preprocessed_data_list[0].get_mne().ch_names == ["Cz", "Pz"]
            backup = study.data_manager.backup_loaded_data_list
            assert backup[0].get_mne().ch_names == ["Cz", "Fz", "Pz"]
            assert not modal_alerts
        else:
            assert outcome.status is InteractionStatus.FAILED
            assert study.loaded_data_list[0].get_mne().ch_names == ["Cz", "Fz", "Pz"]
            assert not study.preprocessed_data_list
            assert modal_alerts == [
                (
                    sidebar,
                    AlertSeverity.WARNING,
                    "Channel Selection Blocked",
                    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
                )
            ]
