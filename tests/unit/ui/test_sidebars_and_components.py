"""Sidebar command, capability, publication, and interaction contracts."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QBoxLayout, QDialog, QGroupBox

from tests.integration.ui.modal_helpers import answer_dialogs
from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _SlowCancellationPlan,
)
from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from tests.unit.ui.data_split_test_support import split_config_payload
from tests.unit.ui.panel_support import StudyWindow, forbid_calls, training_sidebar
from tests.unit.ui.publication_support import PublicationPort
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
    get_application_service,
)
from XBrainLab.backend.application.capabilities import CapabilityPolicy
from XBrainLab.backend.application.commands import PreprocessOperation
from XBrainLab.backend.application.epoch_context import (
    EpochContextAvailability,
    EpochDialogContext,
    EpochWindowMode,
    build_epoch_confirmation_requirement,
)
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.ui.application_capabilities import (
    CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE,
    execute_application_command,
)
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.core.base_panel import BasePanel
from XBrainLab.ui.dialogs.dataset import channel_selection_dialog
from XBrainLab.ui.dialogs.dataset.channel_selection_dialog import ChannelSelectionDialog
from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import DataSplittingDialog
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.dataset import sidebar as dataset
from XBrainLab.ui.panels.dataset.panel import DatasetPanel
from XBrainLab.ui.panels.preprocess import sidebar as preprocess
from XBrainLab.ui.panels.preprocess.panel import PreprocessPanel
from XBrainLab.ui.panels.training import sidebar as training
from XBrainLab.ui.panels.training.panel import TrainingPanel


@contextmanager
def _pending_actions(module, sidebar, *, accepted=True):
    """Hold the GUI command until its test supplies a terminal result."""
    actions = []

    def submit(context, command, **callbacks):
        assert context is sidebar
        assert callable(callbacks["on_result"])
        actions.append((command, callbacks))
        return accepted

    with patch.object(module, "execute_application_command_async", submit):
        yield actions


@contextmanager
def _command_result_for(module, sidebar, result):
    commands = []

    def execute(context, command, **options):
        assert context is sidebar
        commands.append((command, options))
        return result

    with patch.object(module, "execute_application_command", execute):
        yield commands


def _command_result(**diagnostics):
    return CommandResult.success_result(
        "sidebar", "ok", None, ChangedState(), diagnostics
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


def _usable_epoch_dialog_context(generation):
    return EpochDialogContext(
        capability=CommandCapability(command_name="create_epoch", enabled=True),
        epoch_handoff={},
        epoch_setup={
            "available_events": [
                {"name": name, "count": 2} for name in ("left", "right")
            ],
            "recommended_events": ["left"],
            "suggested_t_min": -0.5,
            "suggested_t_max": 1.0,
            "suggested_baseline": (-0.5, 0.0),
            "window_mode": "event_locked",
            "context_availability": EpochContextAvailability.ready(
                window_mode=EpochWindowMode.EVENT_LOCKED,
                window_explanation="Fixed event window.",
            ).to_payload(),
            "confirmation_context_fingerprint": "sidebar",
            "window_confirmation_message": "Check event durations.",
        },
        publication_generation=generation,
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


@contextmanager
def _standalone_sidebar(qtbot, panel_type):
    window = StudyWindow(Study())
    qtbot.addWidget(window)
    try:
        with closing(panel_type(parent=window)) as panel:
            yield panel.sidebar
    finally:
        window.close_service()


@pytest.fixture
def loaded_publication(sidebar):
    import mne
    import numpy as np

    from XBrainLab.backend.dataset.recording import Raw

    study = sidebar.panel.main_window.study
    info = mne.create_info(["Cz", "Fz", "Pz"], sfreq=128, ch_types="eeg")
    recording = Raw(
        "sub-01_task-mi_raw.fif",
        mne.io.RawArray(np.zeros((3, 128)), info, verbose=False),
    )
    service = get_application_service(study)
    study.data_manager.loaded_data_list = [recording]
    service.get_state()
    return service.get_view_publication()


class TestPreprocessSidebar:
    @pytest.fixture
    def sidebar(self, qtbot):
        with _standalone_sidebar(qtbot, PreprocessPanel) as controls:
            yield controls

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
        for panel_type in (DatasetPanel, PreprocessPanel, TrainingPanel):
            panel = panel_type()
            qtbot.addWidget(panel)
            sidebars.append(panel.sidebar)
        host = BasePanel()
        qtbot.addWidget(host)
        controls = ControlSidebar(host)
        qtbot.addWidget(controls)
        sidebars.append(controls)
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
        service = get_application_service(sidebar.panel.main_window.study)
        with patch.object(
            service, "get_view_publication", wraps=service.get_view_publication
        ) as read:
            sidebar.update_sidebar()
        read.assert_called_once_with()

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
            _pending_actions(preprocess, sidebar) as actions,
            forbid_calls(preprocess, "execute_application_command"),
        ):
            sidebar.open_filtering()

        [(command, callbacks)] = actions
        assert command == PreprocessCommand(
            operation=PreprocessOperation.BANDPASS,
            low_freq=2.5,
            high_freq=38.0,
            notch_freq=60.0,
        )
        assert (
            callbacks["expected_publication_generation"]
            == loaded_publication.generation
        )

    def test_open_rereference_binds_query_and_apply_to_reviewed_publication(
        self,
        sidebar,
        loaded_publication,
        allow_real_modals,
    ):
        generation = loaded_publication.generation

        def select_reference(dialog):
            assert dialog.channel_names == ["Cz"]
            dialog.selected_channels_radio.click()
            dialog.chan_list.item(0).setSelected(True)
            dialog.ok_button.click()
            return dialog.result()

        with (
            answer_dialogs((preprocess.RereferenceDialog, select_reference)),
            _pending_actions(preprocess, sidebar) as actions,
            _command_result_for(
                preprocess,
                sidebar,
                _command_result(preprocessed_rows=[{"channels": ["Cz"]}]),
            ) as queries,
        ):
            sidebar.open_rereference()
            [(command, callbacks)] = actions
            callbacks["on_result"](_command_result())

        assert queries == [
            (
                QueryStateCommand(query="data_lists"),
                {"expected_publication_generation": generation},
            )
        ]
        assert command == PreprocessCommand(
            PreprocessOperation.REREFERENCE, channels=["Cz"]
        )
        assert callbacks["expected_publication_generation"] == generation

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
            forbid_calls(preprocess, "EpochingDialog", "execute_application_command"),
        ):
            outcome = sidebar.open_epoching()

        assert outcome.status is InteractionStatus.BLOCKED
        [alert] = modal_alerts
        assert alert[:3] == (
            sidebar,
            AlertSeverity.WARNING,
            "Create EEG Epochs Blocked",
        )

    def test_cancelled_filter_reports_status_without_modal_error(
        self, sidebar, modal_alerts
    ):
        with _pending_actions(preprocess, sidebar) as actions:
            sidebar._execute_preprocess_command(
                PreprocessCommand(
                    PreprocessOperation.BANDPASS, low_freq=2, high_freq=40
                ),
                blocked_title="Filtering Blocked",
            )
        [(_, callbacks)] = actions
        cancelled = CommandResult.failure_result(
            command_name=CommandName.PREPROCESS.value,
            message="The operation was cancelled.",
            state=None,
            changed_state=ChangedState(),
            error_type=ErrorType.CANCELLED,
            recoverable=True,
        )
        outcome = callbacks["on_result"](cancelled)
        assert not modal_alerts
        assert outcome.status is InteractionStatus.CANCELLED
        assert (
            sidebar.panel.main_window.statusBar().currentMessage() == cancelled.message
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
        context = _usable_epoch_dialog_context(19)
        parents = []

        def cancel(dialog):
            parents.append(dialog.parentWidget())
            assert dialog.epoch_context == context.epoch_setup
            dialog.reject()
            return dialog.result()

        service = get_application_service(sidebar.panel.main_window.study)
        with (
            patch.object(
                service, "get_epoch_dialog_context", return_value=context
            ) as read,
            forbid_calls(service, "execute"),
            patch.object(preprocess.EpochingDialog, "exec", cancel),
            forbid_calls(preprocess, "execute_application_command_async"),
        ):
            outcome = sidebar.open_epoching()

        assert outcome.status is InteractionStatus.CANCELLED
        assert parents == [sidebar]
        read.assert_called_once_with()

    @pytest.mark.parametrize(
        ("generation", "baseline", "events", "result", "expected"),
        [
            (
                1,
                (-0.5, 0),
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
        context = _usable_epoch_dialog_context(generation)
        parents = []
        requirement = build_epoch_confirmation_requirement(
            context.epoch_setup, t_min=-0.5, t_max=1.0, event_ids=events
        )
        assert requirement

        def confirm(dialog):
            parents.append(dialog.parentWidget())
            assert dialog.epoch_context == context.epoch_setup
            if "right" in events:
                assert dialog.event_list.item(1, 1).text() == "right"
                item = dialog.event_list.item(1, 0)
                assert item.checkState() == Qt.CheckState.Unchecked
                item.setCheckState(Qt.CheckState.Checked)
            dialog.baseline_check.setChecked(baseline is not None)
            dialog.confirmation_check.setChecked(True)
            dialog.accept()
            return dialog.result()

        with (
            patch.object(preprocess, "get_epoch_dialog_context", return_value=context),
            patch.object(preprocess.EpochingDialog, "exec", confirm),
            _pending_actions(preprocess, sidebar) as actions,
        ):
            messages = []
            sidebar.panel.main_window.statusBar().messageChanged.connect(
                messages.append
            )
            outcome = sidebar.open_epoching()
            assert parents == [sidebar]
            assert outcome.status is InteractionStatus.ACCEPTED
            [(command, dispatch)] = actions
            assert command == CreateEpochCommand(
                t_min=-0.5,
                t_max=1.0,
                baseline=baseline,
                event_ids=events,
                confirmation_receipt=requirement["receipt"],
            )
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
            forbid_calls(preprocess, "execute_application_command"),
            forbid_calls(preprocess, "EpochingDialog"),
        ):
            outcome = sidebar.open_epoching()

        assert outcome.status is InteractionStatus.BLOCKED
        read_dialog_context.assert_called_once_with(sidebar)
        [alert] = modal_alerts
        assert alert[1] is AlertSeverity.WARNING
        assert "temporarily unavailable" in alert[3]

    def test_reset_preprocess(self, sidebar, modal_alerts):
        sidebar.reset_preprocess()
        [alert] = modal_alerts
        assert alert[:3] == (sidebar, AlertSeverity.WARNING, "Reset Blocked")

    @pytest.fixture
    def reset_study(self, sidebar):
        study = sidebar.panel.main_window.study
        raw = _minimal_raw(Path("sub-01_task-mi_raw.fif"))
        study.data_manager.loaded_data_list = [raw]
        study.data_manager.preprocessed_data_list = [raw]
        get_application_service(study).get_state()
        return study

    def test_reset_preprocess_binds_generation_and_stale_result_requires_review(
        self,
        sidebar,
        modal_alerts,
        reset_study,
    ):
        publication = get_application_service(reset_study).get_view_publication()
        stale_result = _stale_publication_result(
            CommandName.RESET_PREPROCESS, state=publication.state
        )

        with (
            patch.object(
                preprocess,
                "ask_confirmation",
                return_value=True,
            ),
            _command_result_for(preprocess, sidebar, stale_result) as commands,
            forbid_calls(sidebar, "_show_status"),
        ):
            sidebar.reset_preprocess()

        [(command, options)] = commands
        assert isinstance(command, ResetPreprocessCommand)
        assert options["expected_publication_generation"] == (publication.generation)
        assert modal_alerts == [
            (
                sidebar,
                AlertSeverity.WARNING,
                "Review Reset Preprocessing Again",
                stale_result.message,
            )
        ]

    def test_reset_preprocess_uses_reset_capability_when_preprocess_locked(
        self,
        sidebar,
        reset_study,
        modal_alerts,
    ):
        from tests.split_data import split_epochs

        reset_study.data_manager.epoch_data = split_epochs(stride=64)
        get_application_service(reset_study).get_state()
        with (
            patch.object(
                preprocess,
                "ask_confirmation",
                return_value=True,
            ) as mock_question,
            forbid_calls(sidebar.panel, "update_panel"),
            _command_result_for(preprocess, sidebar, _command_result()) as commands,
        ):
            sidebar.reset_preprocess()

        mock_question.assert_called_once()
        assert not modal_alerts

        [(command, _)] = commands
        assert isinstance(command, ResetPreprocessCommand)

    def test_reset_preprocess_blocked_by_reset_capability_before_confirm(
        self,
        sidebar,
        modal_alerts,
    ):
        sidebar.reset_preprocess()
        assert modal_alerts == [
            (
                sidebar,
                AlertSeverity.WARNING,
                "Reset Blocked",
                "Load raw data before resetting preprocessing.",
            )
        ]


class TestTrainingSidebar:
    @pytest.fixture
    def sidebar(self, qtbot):
        with training_sidebar(qtbot, Study()) as controls:
            yield controls

    @pytest.fixture
    def status_messages(self, sidebar):
        messages = []
        sidebar.panel.main_window.statusBar().messageChanged.connect(messages.append)
        return messages

    @pytest.fixture
    def model_dialog(self):
        from XBrainLab.backend.model_base.model_catalog import BraindecodeProviderStatus

        return partial(
            training.ModelSelectionDialog,
            provider_status=BraindecodeProviderStatus(True, "1.6.1", "", True),
        )

    @pytest.fixture
    def select_sccnet(self, monkeypatch, model_dialog):
        def select(dialog):
            dialog.pretrained_weight_path = "/tmp/sccnet.pt"
            dialog.accept()
            assert dialog.get_result().model_id == "xbrainlab.sccnet"
            return dialog.result()

        monkeypatch.setattr(training.ModelSelectionDialog, "exec", select)
        monkeypatch.setattr(training, "ModelSelectionDialog", model_dialog)

    @pytest.mark.parametrize(
        ("suggestion", "model_id"),
        [("sccnet", "xbrainlab.sccnet"), ("not-a-real-model", "braindecode.eegnet")],
    )
    def test_model_selection_confirms_a_catalog_model(
        self, qtbot, suggestion, model_id, model_dialog
    ):
        dialog = model_dialog(None, initial_model_name=suggestion)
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

        @contextmanager
        def review(*, accepted=True, preview=True):
            generation = split_service.get_view_publication().generation
            config = split_config_payload()
            observed = []

            def decide(dialog):
                observed.append(dialog)
                if not accepted:
                    dialog.reject()
                    return dialog.result()
                dialog.split_result = config
                if preview:
                    request = DatasetSplitPreviewRequest(
                        "sidebar",
                        generation,
                        DatasetSplitSpecification.from_payload(config),
                    )
                    dialog.split_preview_receipt = dialog.preview_provider(
                        request
                    ).receipt
                    assert dialog.split_preview_receipt is not None
                dialog.accept()
                return dialog.result()

            expected = (
                QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected
            )
            with answer_dialogs(
                (DataSplittingDialog, decide), expected_result=expected
            ):
                yield observed

        return review

    @pytest.mark.parametrize(
        ("accepted", "status"),
        [(False, InteractionStatus.CANCELLED), (True, InteractionStatus.BLOCKED)],
        ids=["rejected", "missing-preview-receipt"],
    )
    def test_split_data_requires_confirmation_and_preview(
        self, sidebar, split_service, accepted, status, review_split
    ):
        suggestions = {"training_mode": "individual", "split_strategy": "subject"}
        with (
            review_split(accepted=accepted, preview=False) as observed,
            forbid_calls(training, "execute_application_command_async"),
        ):
            outcome = sidebar.split_data(suggested_values=suggestions)

        assert outcome.status is status
        [dialog] = observed
        assert dialog.initial_values == suggestions
        assert not split_service.get_state().dataset.split_spec_saved

    def test_split_data_saves_reviewed_preview_without_replacing_training_data(
        self, status_messages, sidebar, modal_alerts, split_service, review_split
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
        with (
            review_split() as observed,
            patch.object(
                training,
                "get_application_view_publication",
                wraps=training.get_application_view_publication,
            ) as read_publication,
            forbid_calls(training, "execute_application_command"),
            _pending_actions(training, sidebar) as actions,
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
        [(command, callbacks)] = actions
        assert not modal_alerts
        read_publication.assert_called_once_with(
            sidebar, runtime=sidebar.panel._publication_port
        )
        assert isinstance(command, SaveDatasetSplitCommand)
        assert command.split_config == config
        assert command.preview_receipt is receipt and receipt is not None
        assert callbacks["expected_publication_generation"] == generation
        assert callbacks["runtime"] is sidebar.panel._action_port
        assert callbacks["busy_target"] is sidebar
        sidebar.set_busy(True)
        assert not sidebar.btn_start.isEnabled()
        assert sidebar.btn_model.isEnabled()
        assert sidebar.btn_setting.isEnabled()
        sidebar.set_busy(False)
        assert not status_messages
        result = callbacks["runtime"].execute(
            command, expected_publication_generation=generation
        )
        assert result.ok, result.message
        assert callbacks["on_result"](result).status is InteractionStatus.COMPLETED
        assert status_messages == ["Data splitting configuration saved"]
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
        self,
        status_messages,
        sidebar,
        modal_alerts,
        split_service,
        failure,
        review_split,
    ):
        generation = split_service.get_view_publication().generation
        with (
            review_split() as observed,
            _pending_actions(
                training, sidebar, accepted=failure != "not-started"
            ) as actions,
            forbid_calls(training, "execute_application_command"),
        ):
            outcome = sidebar.split_data()
            [(command, callbacks)] = actions
            [dialog] = observed
            assert command.preview_receipt is dialog.split_preview_receipt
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
        assert not status_messages

    @staticmethod
    def _assert_split_blocked(sidebar, modal_alerts, message):
        with forbid_calls(training, "DataSplittingDialog"):
            outcome = sidebar.split_data()
        assert outcome.status is InteractionStatus.BLOCKED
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
        with patch.object(
            split_service, "get_dataset_split_context", return_value=None
        ):
            self._assert_split_blocked(
                sidebar, modal_alerts, CONTROLLER_COMPATIBILITY_UNAVAILABLE_MESSAGE
            )

    @pytest.mark.parametrize("entry", ["suggested", "button", "direct"])
    def test_model_dialog_rejection_uses_only_the_explicit_suggestion(
        self, sidebar, entry, model_dialog
    ):
        suggestion = "sccnet" if entry == "suggested" else None
        assert sidebar.panel._query_port is not None

        def cancel(dialog):
            dialog.reject()
            return dialog.result()

        with (
            patch.object(training.ModelSelectionDialog, "exec", cancel),
            patch.object(
                training, "ModelSelectionDialog", wraps=model_dialog
            ) as dialog,
            forbid_calls(training, "execute_application_command"),
        ):
            if entry == "button":
                sidebar.btn_model.click()
            else:
                select = (
                    sidebar.select_model
                    if suggestion
                    else sidebar._collect_model_selection
                )
                assert select(suggestion).status is InteractionStatus.CANCELLED
        dialog.assert_called_once_with(
            sidebar, initial_model_name=suggestion, query_port=sidebar.panel._query_port
        )

    @pytest.fixture
    def training_option(self):
        from tests.unit.backend.training.option_inputs import cpu_option_args
        from XBrainLab.backend.training.option import TrainingOption

        options = cpu_option_args("./snapshot-output", bs=16)
        options.update(epoch=7, lr=0.002, checkpoint_epoch=2, repeat_num=3)
        return TrainingOption(**options)

    def test_configure_training_handoff_cancel_preserves_real_study_state(
        self, sidebar, training_option, select_sccnet
    ):
        import torch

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

        def cancel(dialog):
            assert dialog.initial_option["epoch"] == 7
            assert dialog.bs_entry.text() == "32"
            dialog.reject()
            return dialog.result()

        with (
            patch.object(training.TrainingSettingDialog, "exec", cancel),
            forbid_calls(training, "execute_application_command"),
        ):
            outcome = sidebar.configure_training(
                suggested_model="sccnet", suggested_values={"batch_size": "32"}
            )

        assert outcome.status is InteractionStatus.CANCELLED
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
        self, sidebar, select_sccnet
    ):
        from XBrainLab.backend.training import option
        from XBrainLab.backend.training.option import TrainingEvaluation

        def configure(dialog):
            dialog.epoch_entry.setText("12")
            dialog.repeat_entry.setText("2")
            dialog.checkpoint_entry.setText("3")
            dialog.output_dir = "./atomic-output"
            dialog.optim_params = {"weight_decay": 0.01}
            dialog.evaluation_combo.setCurrentIndex(
                dialog.evaluation_combo.findData(TrainingEvaluation.VAL_ACC)
            )
            dialog.accept()
            assert dialog.get_result().use_cpu
            return dialog.result()

        with (
            patch.object(training.TrainingSettingDialog, "exec", configure),
            patch.object(
                option, "is_cuda_device_usable", return_value=(False, "offline")
            ),
            _command_result_for(training, sidebar, _command_result()) as commands,
        ):
            outcome = sidebar.configure_training(
                suggested_model="sccnet",
                suggested_values={
                    "batch_size": "32",
                    "learning_rate": "0.001",
                    "device": "cuda:1",
                    "optimizer": "Adam",
                },
            )

        assert outcome.status is InteractionStatus.COMPLETED
        [(command, _)] = commands
        assert isinstance(command, ConfigureTrainingCommand)
        assert command.model_name == "xbrainlab.sccnet"
        assert command.model_params == {"ns": 22}
        assert command.pretrained_weight_path == "/tmp/sccnet.pt"
        assert command.epoch == 12
        assert command.batch_size == 32
        assert command.learning_rate == 0.001
        assert command.repeat == 2
        assert command.device == "cuda:1"
        assert command.optimizer == "Adam"
        assert command.optimizer_params == {"weight_decay": 0.01}
        assert command.save_checkpoints_every == 3
        assert command.output_dir == "./atomic-output"
        assert command.evaluation_option == TrainingEvaluation.VAL_ACC.value

    @pytest.mark.parametrize(
        ("action", "title", "success"),
        [
            (
                "select_model",
                "Model Selection",
                "Model selected: xbrainlab.sccnet.",
            ),
            (
                "training_setting",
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
        status_messages,
        sidebar,
        modal_alerts,
        training_option,
        action,
        select_sccnet,
        title,
        success,
        status,
    ):
        study = sidebar.panel.main_window.study
        service = get_application_service(study)
        if action == "training_setting":
            study.training_manager.apply_configuration(training_option=training_option)
            service.get_state()
        publication = service.get_view_publication()

        def edit(dialog):
            assert dialog.initial_option["epoch"] == 7
            assert dialog.initial_option["batch_size"] == 16
            dialog.bs_entry.setText("16")
            dialog.epoch_entry.setText("12")
            dialog.accept()
            return dialog.result()

        with (
            patch.object(training.TrainingSettingDialog, "exec", edit),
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
            outcome = (
                sidebar.select_model("sccnet")
                if action == "select_model"
                else sidebar.training_setting()
            )

        [submission] = execute.call_args_list
        command = submission.args[1]
        assert isinstance(command, ConfigureTrainingCommand)
        assert submission.kwargs["runtime"] is sidebar.panel._action_port
        assert (
            submission.kwargs["expected_publication_generation"]
            == publication.generation
        )
        if action == "select_model":
            assert command.model_name == "xbrainlab.sccnet"
            assert command.model_params == {"ns": 22}
        else:
            assert command.epoch == 12
            assert command.batch_size == 16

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
            assert status_messages == [success]
        if status is not InteractionStatus.COMPLETED:
            assert not status_messages
            assert service.get_state().training == publication.state.training
        elif action == "training_setting":
            assert study.training_manager.training_option.epoch == 12
        else:
            assert study.training_manager.model_holder.model_params_map["ns"] == 22

    @pytest.fixture
    def active_plan(self, sidebar):
        """Keep the real worker alive until the UI observes its stop request."""
        study = sidebar.panel.main_window.study
        plan = _SlowCancellationPlan()
        trainer = Trainer([plan])
        study.training_manager.trainer = trainer
        trainer.run(interact=True)
        try:
            assert plan.started.wait(timeout=THREAD_WATCHDOG_SECONDS)
            assert get_application_service(study).get_state().active_training.is_running
            yield plan
        finally:
            plan.release.set()
            assert trainer.wait_for_completion(timeout=THREAD_WATCHDOG_SECONDS)

    @pytest.mark.parametrize(
        ("action", "dialog_name"),
        [
            ("select_model", "ModelSelectionDialog"),
            ("training_setting", "TrainingSettingDialog"),
            ("configure_training", "ModelSelectionDialog"),
        ],
    )
    def test_running_study_blocks_configuration_before_dialog(
        self, sidebar, action, dialog_name, modal_alerts, active_plan
    ):
        with forbid_calls(training, dialog_name):
            outcome = getattr(sidebar, action)()

        assert outcome.status is InteractionStatus.BLOCKED
        assert not active_plan.interrupt_requested.is_set()
        assert modal_alerts == [
            (
                sidebar,
                AlertSeverity.WARNING,
                "Training Configuration Blocked",
                "Stop training before changing training configuration.",
            )
        ]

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
            forbid_calls(
                training,
                dialog_name,
                "execute_application_command",
                "execute_application_command_async",
            ),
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

    @pytest.mark.parametrize("button", [True, False], ids=["button", "direct"])
    def test_stop_training_uses_backend_capability(
        self, status_messages, sidebar, button, active_plan
    ):
        service = get_application_service(sidebar.panel.main_window.study)
        sidebar.on_training_started()
        assert sidebar.btn_stop.isEnabled()
        with patch.object(service, "execute", wraps=service.execute) as execute:
            if button:
                sidebar.btn_stop.click()
            else:
                sidebar.stop_training()

        [request] = execute.call_args_list
        assert request.args == (StopTrainingCommand(),)
        assert active_plan.interrupt_requested.is_set()
        assert sidebar.btn_stop.isEnabled()
        assert status_messages == ["Training stop requested"]
        active_plan.release.set()
        trainer = service.study.training_manager.trainer
        assert trainer.wait_for_completion(timeout=THREAD_WATCHDOG_SECONDS)
        assert trainer.get_terminal_outcome().state.value == "cancelled"
        sidebar.on_training_stopped(refresh_ready=button)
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
        self, sidebar, action, title, reason, modal_alerts
    ):
        with forbid_calls(training, "execute_application_command"):
            getattr(sidebar, action)()
        assert modal_alerts == [(sidebar, AlertSeverity.WARNING, title, reason)]

    @pytest.mark.parametrize("response", ["cancelled", "stale", "cleared"])
    def test_clear_history_requires_confirmation_for_reviewed_generation(
        self, status_messages, sidebar, response, modal_alerts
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
        sidebar.panel._publication_port = PublicationPort(publication)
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
            _command_result_for(training, sidebar, result) as commands,
        ):
            sidebar.clear_history()

        [prompt] = confirm.call_args_list
        assert prompt.kwargs["destructive"]
        if response == "cancelled":
            assert not commands
        else:
            [(command, options)] = commands
            assert command == ClearTrainingHistoryCommand(confirmed=True)
            assert options["expected_publication_generation"] == publication.generation
        if response == "stale":
            assert modal_alerts == [
                (
                    sidebar,
                    AlertSeverity.WARNING,
                    "Review Clear History Again",
                    result.message,
                )
            ]
        else:
            assert not modal_alerts
        if response == "cleared":
            assert status_messages == ["Training history cleared"]
        else:
            assert not status_messages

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
            failure = CommandResult.failure_result(
                CommandName.QUERY_STATE.value,
                expected_message,
                None,
                ChangedState(),
                ErrorType.RUNTIME,
                recoverable,
            )
        service = get_application_service(sidebar.panel.main_window.study)
        with (
            patch.object(service, "execute", return_value=failure) as query,
            forbid_calls(training, "TrainingSettingDialog"),
            forbid_calls(training, "execute_application_command"),
        ):
            outcome = sidebar.training_setting(suggestions)

        query.assert_called_once()
        assert outcome.status is expected_status
        assert outcome.message == expected_message
        assert modal_alerts == [
            (sidebar, AlertSeverity.WARNING, expected_title, expected_message)
        ]

    def test_training_setting_merges_snapshot_with_allowed_suggestions(
        self, sidebar, training_option
    ):
        from XBrainLab.backend.training.option import TrainingEvaluation

        study = sidebar.panel.main_window.study
        training_option.output_dir = "./saved-output"
        training_option.evaluation_option = TrainingEvaluation.VAL_LOSS
        study.training_manager.apply_configuration(training_option=training_option)
        service = get_application_service(study)
        saved = service.get_state().training.training_option
        allowed = {
            "epoch": "12",
            "batch_size": "64",
            "learning_rate": "0.0005",
            "repeat": "4",
            "optimizer": "SGD",
            "device": "cuda:0",
        }
        suggestions = {
            **allowed,
            "output_dir": "./suggested-output",
            "training_algorithm": "replacement",
        }

        def inspect_draft(dialog):
            assert dialog.initial_option == {
                **saved,
                **allowed,
                "validation_samples_available": False,
            }
            assert dialog.output_dir == "./saved-output"
            assert dialog.epoch_entry.text() == "12"
            assert dialog.bs_entry.text() == "64"
            return QDialog.DialogCode.Rejected

        execute = service.execute
        snapshots = []

        def observe_query(command, **kwargs):
            result = execute(command, **kwargs)
            snapshots.append(result.diagnostics["state"]["training"]["training_option"])
            return result

        with (
            patch.object(service, "execute", observe_query),
            patch.object(training.TrainingSettingDialog, "exec", inspect_draft),
        ):
            outcome = sidebar.training_setting(suggestions)

        assert outcome.status is InteractionStatus.CANCELLED
        assert snapshots == [saved]
        assert service.get_state().training.training_option == saved

    def test_start_training_reports_real_empty_study_blocker_before_dispatch(
        self, sidebar, modal_alerts
    ):
        with forbid_calls(training, "execute_application_command_async"):
            sidebar.start_training_ui_action()
        [alert] = modal_alerts
        assert alert[:3] == (sidebar, AlertSeverity.WARNING, "Training Not Ready")
        assert "Load raw data before training" in alert[3]


# ============ DatasetSidebar ============


class TestDatasetSidebar:
    @pytest.fixture
    def sidebar(self, qtbot):
        with _standalone_sidebar(qtbot, DatasetPanel) as controls:
            yield controls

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
        if missing_port:
            sidebar.application_runtime = None
        with (
            forbid_calls(channel_selection_dialog, "ChannelSelectionDialog"),
            forbid_calls(dataset, "execute_application_command"),
        ):
            outcome = sidebar.open_channel_selection()

        assert outcome.status is InteractionStatus.BLOCKED
        assert outcome.message == message
        assert modal_alerts == [
            (sidebar, AlertSeverity.WARNING, "Channel Selection Blocked", message)
        ]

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
            forbid_calls(sidebar.panel, "update_panel"),
            patch.object(
                dataset,
                "execute_application_command",
                wraps=execute_application_command,
            ) as execute,
        ):
            if not available:
                execute.return_value = None
            outcome = sidebar.open_channel_selection()

        [submission] = execute.call_args_list
        command = submission.args[1]
        assert isinstance(command, PreprocessCommand)
        assert command.operation is PreprocessOperation.SELECT_CHANNELS
        assert command.channels == ["Cz", "Pz"]
        kwargs = submission.kwargs
        assert (
            kwargs["expected_publication_generation"] == loaded_publication.generation
        )
        boundary = kwargs["reviewed_preprocess_boundary"]
        assert boundary.publication_generation == loaded_publication.generation
        assert boundary.publication_revision == loaded_publication.revision
        assert boundary.state == loaded_publication.state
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
