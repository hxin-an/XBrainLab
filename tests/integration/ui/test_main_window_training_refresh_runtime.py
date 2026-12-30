"""Low-mock runtime coverage for terminal training UI publication."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from copy import copy
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread, get_ident
from time import monotonic
from typing import Any, TypeVar, cast

import mne
import numpy as np
import pytest
import torch
import torchinfo
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QMessageBox,
    QWidget,
)
from pytestqt.exceptions import TimeoutError as QtWaitTimeoutError

from scripts.validation.training_evidence_fixture import write_training_ready_raw_fif
from tests.integration.backend.training_inputs import write_synthetic_raw_fif
from tests.integration.data_interpretation_support import (
    embedded_fif_commands,
)
from tests.integration.ui.data_import_wizard_harness import replace_line_edit_text
from tests.integration.ui.modal_helpers import visible_modal_dialog
from XBrainLab.backend.application import (
    ChangedState,
    ClearTrainingHistoryCommand,
    CommandResult,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    ErrorType,
    EvaluateCommand,
    PreprocessCommand,
    PreprocessOperation,
    QueryStateCommand,
    ResetPreprocessCommand,
    SaliencyCommand,
    SaveDatasetSplitCommand,
    TrainCommand,
)
from XBrainLab.backend.application.evaluation_render import (
    EvaluationPlanIdentity,
    EvaluationRunIdentity,
    EvaluationSummaryIdentity,
)
from XBrainLab.backend.application.resource_guard import (
    RISK_WARNING,
    TrainingResourcePreviewResult,
    TrainingResourceRefinement,
)
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.training_recommendation import (
    TrainingSettingProvenance,
)
from XBrainLab.backend.saliency.methods import ALL_SALIENCY_METHODS
from XBrainLab.backend.saliency.policy import selected_saliency_methods_from_params
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.record import EvalRecord
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    TrainingLifecycleEvent,
    TrainingOutcomeState,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.training_plan import TrainingPlanHolder
from XBrainLab.ui.application_capabilities import get_application_view_publication
from XBrainLab.ui.async_command_runner import (
    AsyncCommandRegistry,
    QtApplicationCommandRunner,
    application_command_registry,
)
from XBrainLab.ui.components.modal_presentation import ModalAlertDialog
from XBrainLab.ui.dialogs.dataset.channel_selection_dialog import (
    ChannelSelectionDialog,
)
from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import DataSplittingDialog
from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
    PREVIEW_STATUS_SUCCEEDED,
    DataSplittingPreviewDialog,
)
from XBrainLab.ui.dialogs.preprocess.epoching_dialog import EpochingDialog
from XBrainLab.ui.dialogs.preprocess.resampling_dialog import ResampleDialog
from XBrainLab.ui.dialogs.training import TrainingSettingDialog
from XBrainLab.ui.dialogs.training.model_selection_dialog import (
    ModelSelectionDialog,
)
from XBrainLab.ui.dialogs.visualization import SaliencySettingDialog
from XBrainLab.ui.dialogs.visualization.montage_picker_dialog import (
    PickMontageDialog,
)
from XBrainLab.ui.main_window import MainWindow
from XBrainLab.ui.panels.training.panel import TrainingPanel

_Dialog = TypeVar("_Dialog", bound=QDialog)


def _visible_dialog(dialog_type: type[_Dialog]) -> _Dialog | None:
    # Qt can report the parent as active while its nested preview is visible.
    return next(
        (
            w
            for w in QApplication.allWidgets()
            if isinstance(w, dialog_type) and w.isVisible()
        ),
        None,
    )


def _dialog_button(dialog: QDialog, role: QDialogButtonBox.StandardButton):
    buttons = dialog.findChild(QDialogButtonBox)
    assert buttons is not None
    button = buttons.button(role)
    assert button is not None and button.isEnabled()
    return button


def _switch_page(qtbot, window: MainWindow, index: int, timeout=5_000) -> QWidget:
    ready: list[QWidget] = []
    window.switch_page(index, on_ready=ready.append)
    qtbot.waitUntil(lambda: len(ready) == 1, timeout=timeout)
    return ready[0]


def _show_training(qtbot, study, service, own_runtime, *, size=None, timeout=5_000):
    window = _show_runtime_window(qtbot, study, service, own_runtime, size)
    panel = _switch_page(qtbot, window, 2, timeout)
    assert isinstance(panel, TrainingPanel)
    return window, panel


def _prepare_training_runtime(tmp_path: Path):
    study, service = _prepare_epoch_runtime(tmp_path)
    commands = (
        SaveDatasetSplitCommand(
            test_ratio=0.25,
            val_ratio=0.25,
            split_strategy="trial",
            training_mode="individual",
        ),
        ConfigureTrainingCommand(model_name="EEGNet"),
        ConfigureTrainingCommand(
            epoch=1,
            batch_size=2,
            learning_rate=0.001,
            device="cpu",
            output_dir=str(tmp_path / "training-output"),
            save_checkpoints_every=0,
            evaluation_option="val_acc",
        ),
    )
    for command in commands:
        result = service.execute(command)
        assert result.ok is True, result.message
    return study, service


def _prepare_epoch_runtime(tmp_path: Path):
    """Create real supervised epochs without saving a data split."""
    study = Study()
    service = get_application_service(study)
    assert service is get_application_service(study)
    fif_path = write_synthetic_raw_fif(tmp_path)
    commands = (
        *embedded_fif_commands(fif_path),
        PreprocessCommand(
            operation=PreprocessOperation.NORMALIZE,
            method="z-score",
        ),
        CreateEpochCommand(
            t_min=0.0,
            t_max=1.3,
            event_ids=["left", "right"],
        ),
    )
    for command in commands:
        result = service.execute(command)
        assert result.ok is True, result.message
    return study, service


def test_training_status_tracks_saved_commands_and_reset(
    qtbot, tmp_path, runtime_lifecycle
):
    study, service = _prepare_epoch_runtime(tmp_path)
    window, _ = _show_training(qtbot, study, service, runtime_lifecycle)
    status = window.statusBar()
    assert status is not None

    def expect(message):
        def check():
            assert status.currentMessage() == message

        qtbot.waitUntil(check, timeout=5000)

    expect("Split —  ·  Model —  ·  Training settings —")
    # Cancelling an opened settings dialog must not mark the setting as saved.
    dialog = TrainingSettingDialog(window)
    qtbot.addWidget(dialog)
    dialog.reject()
    expect("Split —  ·  Model —  ·  Training settings —")
    for command, message in (
        (
            SaveDatasetSplitCommand(test_ratio=0.25, val_ratio=0.25),
            "Split ✓  ·  Model —  ·  Training settings —",
        ),
        (
            ConfigureTrainingCommand(model_name="EEGNet"),
            "Split ✓  ·  Model ✓  ·  Training settings —",
        ),
        (
            ConfigureTrainingCommand(
                epoch=1,
                batch_size=2,
                learning_rate=0.001,
                device="cpu",
                output_dir=str(tmp_path / "output"),
            ),
            "Split ✓  ·  Model ✓  ·  Training settings ✓",
        ),
        (
            ResetPreprocessCommand(confirmed=True),
            "Split —  ·  Model ✓  ·  Training settings ✓",
        ),
    ):
        result = service.execute(command)
        assert result.ok, result.message
        expect(message)


def test_training_settings_reopen_and_edit_real_service_snapshot(qtbot, tmp_path):
    """Editing a settings proposal must not mutate the saved backend snapshot."""
    _study, service = _prepare_training_runtime(tmp_path)
    try:
        result = service.execute(QueryStateCommand())
        assert result.ok, result.message
        snapshot = result.state.training.training_option
        assert snapshot is not None
        cancelled = TrainingSettingDialog(None, initial_option=snapshot)
        qtbot.addWidget(cancelled)
        cancelled.device_combo.setCurrentIndex(cancelled.device_combo.findData("auto"))
        assert cancelled.get_device_value() == "auto"
        _dialog_button(cancelled, QDialogButtonBox.StandardButton.Cancel).click()
        assert cancelled.get_result() is None
        assert service.get_state().training.training_option == snapshot
        dialog = TrainingSettingDialog(None, initial_option=snapshot)
        qtbot.addWidget(dialog)
        assert dialog.epoch_entry is not None
        assert dialog.bs_entry is not None
        assert dialog.lr_entry is not None
        assert dialog.epoch_entry.text() == "1"
        assert dialog.bs_entry.text() == "2"
        assert dialog.lr_entry.text() == "0.001"
        assert dialog.get_device_value() == "cpu"
        assert dialog.output_dir == str(tmp_path / "training-output")
        dialog.epoch_entry.setText("7")
        dialog.bs_entry.setText("4")
        _dialog_button(dialog, QDialogButtonBox.StandardButton.Ok).click()
        proposal = dialog.get_result()
        assert proposal is not None
        assert (proposal.epoch, proposal.bs) == (7, 4)
        assert service.get_state().training.training_option == snapshot
        saved = service.execute(
            ConfigureTrainingCommand(
                epoch=proposal.epoch,
                batch_size=proposal.bs,
                learning_rate=proposal.lr,
                device=dialog.get_device_value(),
                output_dir=proposal.output_dir,
            )
        )
        assert saved.ok, saved.message
        reopened = TrainingSettingDialog(
            None,
            initial_option=saved.state.training.training_option,
        )
        qtbot.addWidget(reopened)
        assert reopened.epoch_entry is not None
        assert reopened.bs_entry is not None
        assert reopened.epoch_entry.text() == "7"
        assert reopened.bs_entry.text() == "4"
    finally:
        service.close()


@pytest.mark.parametrize(
    "preview_overrides",
    [{}, {"model_name": "SCCNet"}, {"model_params": {"f1": 16}}],
    ids=["current-model", "different-model", "different-parameters"],
)
def test_settings_only_save_retains_only_matching_resource_adjustment_on_reopen(
    qtbot,
    tmp_path,
    monkeypatch,
    runtime_lifecycle,
    preview_overrides,
    allow_real_modals,
):
    """The ordinary settings entry must carry its accepted backend preview."""
    study, service = _prepare_training_runtime(tmp_path)
    window, panel = _show_training(qtbot, study, service, runtime_lifecycle)
    original_holder = service.training_runtime.resource_context().model_holder
    accepted_batches = []

    def estimate(request, _context):
        return TrainingResourcePreviewResult(
            request_generation=request.request_generation,
            publication_generation=request.publication_generation,
            requested_batch_size=request.batch_size,
            suggested_batch_size=1,
            estimated_vram_bytes=4096,
            available_vram_bytes=2048,
            risk_level=RISK_WARNING,
            vram_known=True,
            refinement=TrainingResourceRefinement.batch_size(
                requested=request.batch_size, refined=1
            ),
        )

    def accept_adjustment(dialog):
        dialog._resource_preview_timer.stop()
        request = dialog.build_training_resource_preview_request()
        assert request is not None
        assert request.batch_size > 1
        request = replace(request, **preview_overrides)
        result = service.get_training_resource_preview(request)
        assert dialog.apply_training_resource_preview(result)
        accepted_batches.append(int(dialog.bs_entry.text()))
        dialog.accept()

    monkeypatch.setattr(service.training_resource_preview, "_estimate", estimate)
    with _TrainingDialogs(qtbot, window) as ui:
        ui.expect(TrainingSettingDialog, accept_adjustment)
        outcome = panel.sidebar.training_setting()
    assert outcome.status.value == "completed", outcome
    assert accepted_batches == [1]
    saved_holder = service.training_runtime.resource_context().model_holder
    assert original_holder is not None and saved_holder is not None
    assert saved_holder.catalog_identity == original_holder.catalog_identity
    assert saved_holder.model_params_map == original_holder.model_params_map
    assert saved_holder.pretrained_weight_path == original_holder.pretrained_weight_path
    assert service.get_state().training.training_option["batch_size"] == 1
    recommendation = service.get_training_recommendation()
    if preview_overrides:
        assert recommendation.values.batch_size > 1
        assert recommendation.provenance["batch_size"] is (
            TrainingSettingProvenance.RECOMMENDED
        )
    else:
        assert recommendation.values.batch_size == 1
        assert recommendation.provenance["batch_size"] is (
            TrainingSettingProvenance.RESOURCE_ADJUSTED
        )
    reopened = TrainingSettingDialog(
        None,
        initial_option=service.get_state().training.training_option,
        recommendation=recommendation,
    )
    qtbot.addWidget(reopened)
    assert reopened.bs_entry.text() == str(recommendation.values.batch_size)


def test_saved_split_reopens_for_real_preview_and_edit_before_training(
    qtbot,
    tmp_path: Path,
    allow_real_modals,
    runtime_lifecycle,
) -> None:
    """A saved split remains editable until training actually starts.

    This drives both modal steps and their real asynchronous preview through the
    Training sidebar.  It deliberately includes a Step 2 Back path because a
    cancelled preview must not poison a later reopen.
    """
    study, service = _prepare_epoch_runtime(tmp_path)
    window, panel = _show_training(
        qtbot, study, service, runtime_lifecycle, size=(1220, 820)
    )
    sidebar = panel.sidebar

    def _drive_split(*, edit_value=None, screenshot_dir=None):
        observed = {}

        def strategy(dialog):
            observed["step_one"] = (
                dialog.train_type_combo.currentText(),
                dialog.cv_check.isChecked(),
                dialog.val_combo.currentText(),
                dialog.test_combo.currentText(),
            )
            if screenshot_dir is not None:
                assert dialog.grab().save(
                    str(screenshot_dir / "split-reopened-step1.png")
                )
            assert dialog.btn_confirm.isEnabled()
            dialog.btn_confirm.click()

        def preview(dialog):
            unit, entry = dialog.test_widgets[0][:2]
            observed["step_two"] = (unit.currentText(), entry.text())
            if screenshot_dir is not None:
                assert dialog.grab().save(
                    str(screenshot_dir / "split-reopened-step2.png")
                )
            if edit_value is None:
                ui.expect(DataSplittingDialog, lambda step: step.reject())
                dialog.btn_back.click()
            else:
                entry.setText(edit_value)
                ui.expect(
                    DataSplittingPreviewDialog, _confirm_preview, ready=_preview_ready
                )

        with _TrainingDialogs(qtbot, window) as ui:
            ui.expect(DataSplittingDialog, strategy)
            ui.expect(DataSplittingPreviewDialog, preview, ready=_preview_ready)
            outcome = sidebar.split_data()
        assert outcome.status.value == (
            "cancelled" if edit_value is None else "accepted"
        )
        return observed

    _drive_split()
    _drive_split(edit_value="0.25")
    qtbot.waitUntil(
        lambda: service.get_view_publication().state.dataset.split_spec_saved,
        timeout=10_000,
    )
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(sidebar) == 0,
        timeout=10_000,
    )
    saved_before_reopen = (
        service.get_view_publication().state.dataset.split_specification
    )
    reopened_then_cancelled = _drive_split()
    expected_step_one = (
        saved_before_reopen["train_type"],
        saved_before_reopen["is_cross_validation"],
        (
            saved_before_reopen["val_splitters"][0]["split_type"]
            if saved_before_reopen["val_splitters"]
            else "Disable"
        ),
        saved_before_reopen["test_splitters"][0]["split_type"],
    )
    assert reopened_then_cancelled["step_one"] == expected_step_one
    assert reopened_then_cancelled["step_two"] == (
        saved_before_reopen["test_splitters"][0]["split_unit"],
        saved_before_reopen["test_splitters"][0]["value"],
    )
    assert (
        service.get_view_publication().state.dataset.split_specification
        == saved_before_reopen
    )
    reopened_then_edited = _drive_split(
        edit_value="0.4",
        screenshot_dir=tmp_path,
    )
    assert reopened_then_edited["step_one"] == expected_step_one
    assert reopened_then_edited["step_two"] == reopened_then_cancelled["step_two"]
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(sidebar) == 0,
        timeout=10_000,
    )
    saved = service.get_view_publication().state.dataset.split_specification
    assert saved["test_splitters"][0]["value"] == "0.4"
    training_state = service.get_view_publication().state.training
    assert training_state.has_trainer is False
    assert training_state.is_running is False


@pytest.mark.parametrize("entrypoint", ["gui", "assistant"])
def test_first_split_save_after_cancelling_training_recommendation(
    qtbot,
    tmp_path: Path,
    allow_real_modals,
    runtime_lifecycle,
    entrypoint: str,
) -> None:
    """Reading draft recommendations must not stale the next real split receipt."""
    from XBrainLab.llm.agent.ui_handoff import (
        WorkflowUiHandoffRequest,
        WorkflowUiHandoffResolutionStatus,
    )
    from XBrainLab.ui.components.workflow_ui_handoff_host import WorkflowUiHandoffHost

    study, service = _prepare_epoch_runtime(tmp_path)
    window, panel = _show_training(
        qtbot, study, service, runtime_lifecycle, timeout=10_000
    )
    sidebar = panel.sidebar

    def cancel(dialog):
        _dialog_button(dialog, QDialogButtonBox.StandardButton.Cancel).click()

    def confirm(dialog):
        assert dialog.btn_confirm.isEnabled()
        dialog.btn_confirm.click()

    with _TrainingDialogs(qtbot, window) as ui:
        ui.expect(TrainingSettingDialog, cancel)
        cancelled = sidebar.training_setting()
        assert cancelled.status.value == "cancelled"
        assert ui.visited == ["TrainingSettingDialog"]

        # Reading backend state between these clicks hides the first-save bug.
        ui.expect(DataSplittingDialog, confirm)
        ui.expect(DataSplittingPreviewDialog, _confirm_preview, ready=_preview_ready)
        terminal_resolutions = []
        if entrypoint == "assistant":
            host = WorkflowUiHandoffHost(window)

            def resolve(result):
                terminal_resolutions.append(result)
                return True

            initial = host.open(
                WorkflowUiHandoffRequest.for_decision(
                    "configure_dataset_split",
                    tool_name="configure_dataset_split",
                ),
                on_terminal=resolve,
            )
            assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
            ui.wait(lambda: bool(terminal_resolutions), timeout=15_000)
            assert (
                terminal_resolutions[-1].status
                is WorkflowUiHandoffResolutionStatus.COMPLETED
            ), terminal_resolutions[-1]
            assert host.active_request is None
        else:
            outcome = sidebar.split_data()
            assert outcome.status.value == "accepted"
        qtbot.waitUntil(
            lambda: application_command_registry().active_count(sidebar) == 0,
            timeout=15_000,
        )
        assert ui.visited == [
            "TrainingSettingDialog",
            "DataSplittingDialog",
            "DataSplittingPreviewDialog",
        ]
        state = service.get_view_publication().state
        assert state.dataset.split_spec_saved
        assert state.dataset.split_preview_summary["dataset_count"] > 0
        assert not state.dataset.split_materialized
        assert not state.training.has_training_option
        assert window.grab().save(str(tmp_path / f"first-split-{entrypoint}-saved.png"))


def _preview_ready(dialog):
    assert dialog._preview_status != "failed", dialog._preview_error
    return (
        dialog._preview_status == PREVIEW_STATUS_SUCCEEDED
        and dialog.btn_confirm.isEnabled()
    )


def _confirm_preview(dialog):
    assert dialog.get_preview_receipt() is not None
    dialog.btn_confirm.click()


@pytest.fixture
def runtime_lifecycle(request, qtbot):
    """Keep backend delivery owners alive until their Qt consumers are closed."""

    def own(window: Any, service: Any) -> None:
        def close_runtime() -> None:
            service.wait_for_background_tasks(timeout=10.0)
            if not sip.isdeleted(window):
                window.close()
                qtbot.waitUntil(
                    lambda: sip.isdeleted(window) or not window.isVisible(),
                    timeout=10_000,
                )
            service.close()
            assert service.is_closed

            def assert_delivery_owners_released() -> None:
                training = service.training_publications.training_delivery_state()
                application_saliency = (
                    service.training_publications.saliency_delivery_state()
                )
                runtime_saliency = service.training_runtime.saliency_delivery_state()
                assert (
                    training.active_count == 0
                    and training.pending_count == 0
                    and not training.retry_owner_active
                    and not application_saliency.pending_generations
                    and application_saliency.active_generation is None
                    and not application_saliency.retry_owner_active
                    and not runtime_saliency.pending_generations
                    and runtime_saliency.active_generation is None
                    and not runtime_saliency.retry_owner_active
                ), (
                    f"training={training!r}; "
                    f"application_saliency={application_saliency!r}; "
                    f"runtime_saliency={runtime_saliency!r}"
                )

            qtbot.waitUntil(assert_delivery_owners_released, timeout=10_000)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
            QCoreApplication.processEvents()

        request.addfinalizer(close_runtime)

    return own


def _show_runtime_window(qtbot, study, service, own_runtime, size):
    window = cast(Any, MainWindow(study))
    qtbot.addWidget(window)
    own_runtime(window, service)
    if size is not None:
        window.resize(*size)
    with qtbot.waitExposed(window):
        window.show()
    return window


def _open_runtime_panels(qtbot, study: Study, service: Any, own_runtime: Any) -> Any:
    window = _show_runtime_window(qtbot, study, service, own_runtime, (1220, 820))
    for page_index in (2, 3, 4, 2):
        _switch_page(qtbot, window, page_index)

    assert window.training_panel.sidebar.btn_start.isEnabled()
    assert window.evaluation_panel._application_generation is not None
    qtbot.waitUntil(
        lambda: (
            window.visualization_panel.last_application_query is not None
            and window.visualization_panel._application_view_publication is not None
        ),
        timeout=5_000,
    )
    return window


def _import_three_subjects(qtbot, window, service):
    from tests.integration.ui.data_import_wizard_harness import (
        SuggestedLabelWizardDriver,
    )

    wizard = SuggestedLabelWizardDriver(visible_modal_dialog)
    wizard_watchdog = QTimer(window)
    wizard_watchdog.setSingleShot(True)

    def expire_wizard() -> None:
        modal = visible_modal_dialog()
        wizard.errors.append(
            f"Wizard timed out at phase {wizard.phase}: {type(modal).__name__}"
        )
        wizard.stop()
        if modal is not None and isinstance(modal, QDialog):
            modal.reject()

    wizard_watchdog.timeout.connect(expire_wizard)
    wizard_watchdog.start(30_000)
    wizard.start()
    try:
        qtbot.mouseClick(
            window.dataset_panel.sidebar.import_btn, Qt.MouseButton.LeftButton
        )
        qtbot.waitUntil(
            lambda: bool(wizard.errors)
            or service.get_state().interpretation.has_applied_interpretation,
            timeout=20_000,
        )
        assert not wizard.errors
        assert wizard.phase == 5
        assert service.get_state().raw.count == 3
    finally:
        wizard.stop()
        wizard_watchdog.stop()
    try:
        qtbot.waitUntil(
            lambda: window.dataset_panel.sidebar.chan_select_btn.isEnabled(),
            timeout=10_000,
        )
    except QtWaitTimeoutError:
        try:
            # Public reads can recover stale publications. Inspect only already
            # committed/cached state so diagnostics cannot refresh the failure away.
            publication = service._view_coordinator.committed()
            capability = publication.effective_capabilities.get("preprocess")
            panel = window.dataset_panel
            button = panel.sidebar.chan_select_btn
            ledger = panel._application_render_ledger
            renderer = window._application_publication_renderer
            modal = visible_modal_dialog()
            print(
                "Channels wait timeout:",
                {
                    "capability": (capability.enabled, capability.reasons),
                    "active_dataset": publication.state.active_dataset,
                    "publication": (
                        publication.generation,
                        publication.revision,
                        publication.usable,
                    ),
                    "tooltip": button.toolTip(),
                    "enabled": {
                        "button": button.isEnabled(),
                        "to_sidebar": button.isEnabledTo(panel.sidebar),
                        "sidebar": panel.sidebar.isEnabled(),
                        "panel": panel.isEnabled(),
                        "window": window.isEnabled(),
                    },
                    "panel_rendered_revision": ledger.last_rendered_revision,
                    "panel_pending_revision": getattr(
                        ledger.pending_publication, "revision", None
                    ),
                    "desktop_pending_revision": getattr(
                        renderer.pending_publication if renderer else None,
                        "revision",
                        None,
                    ),
                    "visible_modal": (
                        (type(modal).__name__, modal.objectName(), modal.windowTitle())
                        if modal is not None
                        else None
                    ),
                },
            )
        except Exception as diagnostic_error:
            print("Channels timeout diagnostic failed:", repr(diagnostic_error))
        raise
    assert len({item["subject"] for item in service.get_state().raw.metadata}) == 3


class _TrainingDialogs:
    """A bounded driver for real modal dialogs, including nested split previews."""

    def __init__(self, qtbot, window):
        self.qtbot = qtbot
        self.window = window
        self.pending = []
        self.visited = []
        self.failures = []
        self.timer = QTimer(window)
        self.timer.timeout.connect(self.poll_dialogs)
        self.deadline = monotonic() + 10

    def __enter__(self):
        self.timer.start(10)
        return self

    def __exit__(self, exc_type, *_):
        self.timer.stop()
        self.timer.deleteLater()
        if exc_type is None:
            assert not self.pending and not self.failures, (self.pending, self.failures)

    def ok(self, dialog):
        self.click(_dialog_button(dialog, QDialogButtonBox.StandardButton.Ok))

    def open_page(self, index):
        self.click(self.window.nav_btns[index])
        self.wait(
            lambda: index in self.window._loaded_panel_indices
            and self.window.stack.currentIndex() == index,
        )

    def poll_dialogs(self) -> None:
        dialog = visible_modal_dialog()
        try:
            assert not isinstance(dialog, ModalAlertDialog), (
                f"{dialog.windowTitle()}: {dialog.message_label.text()}"
            )
            assert dialog is None or not isinstance(dialog, QMessageBox), (
                f"{dialog.windowTitle()}: {dialog.text()}"
            )
            if not self.pending:
                if dialog is None:
                    self.deadline = monotonic() + 10
                else:
                    assert monotonic() <= self.deadline, (
                        f"Unexpected modal: {type(dialog).__name__}"
                    )
                return
            kind, ready, complete = self.pending[0]
            dialog = _visible_dialog(kind) or dialog
            assert monotonic() <= self.deadline, (
                f"Modal timed out: {kind.__name__}; visible={type(dialog).__name__}; visited={self.visited}; preview={getattr(dialog, '_preview_status', None)!r}; error={getattr(dialog, '_preview_error', None)!r}"
            )
            if isinstance(dialog, kind) and (ready is None or ready(dialog)):
                self.pending.pop(0)
                self.deadline = monotonic() + 10
                self.visited.append(type(dialog).__name__)
                # A callback can open the next nested modal. Rearm before it
                # enters that loop, just like the existing split-dialog driver.
                self.timer.stop()
                self.timer.start(10)
                complete(dialog)
        except Exception as exc:
            self.failures.append(f"{type(exc).__name__}: {exc}")
            self.timer.stop()
            for widget in QApplication.topLevelWidgets():
                if (
                    isinstance(widget, QDialog)
                    and widget.isVisible()
                    and (widget is dialog or self.window.isAncestorOf(widget))
                ):
                    widget.reject()

    def click(self, button) -> None:
        assert button.isEnabled()
        self.qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
        assert not self.failures, self.failures

    def wait(self, condition, timeout=10_000):
        self.qtbot.waitUntil(
            lambda: bool(self.failures) or condition(), timeout=timeout
        )
        assert not self.failures, self.failures

    def expect(self, dialog_type, complete, *, ready=None):
        if not self.pending:
            self.deadline = monotonic() + 10
        self.pending.append((dialog_type, ready, complete))


def _configure_epoch(study, service, ui):
    window = ui.window

    def select_channels(dialog) -> None:
        assert dialog.list_widget.count() == 4
        dialog.list_widget.item(3).setCheckState(Qt.CheckState.Unchecked)
        ui.ok(dialog)

    ui.expect(ChannelSelectionDialog, select_channels)
    ui.click(window.dataset_panel.sidebar.chan_select_btn)
    ui.wait(
        lambda: service.get_state().preprocessed.channel_names == ["C3", "C4", "Cz"],
    )

    def choose_montage(dialog) -> None:
        dialog.montage_combo.setCurrentText("standard_1020")
        ui.click(dialog.apply_button)

    ui.expect(PickMontageDialog, choose_montage)
    ui.click(window.dataset_panel.sidebar.electrode_layout_btn)
    ui.wait(
        lambda: service.get_state().electrode_layout.positioned_channel_count == 3,
    )
    ui.open_page(1)

    def resample(dialog) -> None:
        dialog.sfreq_spin.setValue(64)
        ui.ok(dialog)

    ui.expect(ResampleDialog, resample)
    ui.click(window.preprocess_panel.sidebar.btn_resample)
    ui.wait(
        lambda: all(
            raw.get_mne().info["sfreq"] == 64 for raw in study.preprocessed_data_list
        ),
    )
    ui.wait(
        lambda: window.preprocess_panel.sidebar.btn_epoch.isEnabled(),
    )

    def epoch(dialog) -> None:
        dialog.tmin_spin.setValue(0)
        dialog.tmax_spin.setValue(1.5)
        dialog.baseline_check.setChecked(False)
        if dialog.confirmation_check.isVisible():
            dialog.confirmation_check.setChecked(True)
        ui.click(dialog.create_button)

    ui.expect(EpochingDialog, epoch)
    ui.click(window.preprocess_panel.sidebar.btn_epoch)
    ui.wait(
        lambda: service.get_state().preprocessed.is_epoched,
    )
    assert all(
        isinstance(raw.get_mne(), mne.BaseEpochs)
        for raw in study.preprocessed_data_list
    )
    assert sum(len(raw.get_mne()) for raw in study.preprocessed_data_list) == 36


def _configure_subject_split(service, sidebar, ui):
    def split_strategy(dialog) -> None:
        dialog.train_type_combo.setCurrentText("Full Data")
        dialog.test_combo.setCurrentText("By Subject")
        dialog.val_combo.setCurrentText("Disable")
        dialog.cv_check.setChecked(True)
        ui.click(dialog.btn_confirm)

    def split_preview(dialog) -> None:
        combo, entry = dialog.test_widgets[0][:2]
        assert combo.currentText() == "K Fold"
        entry.setText("3")
        # Editing the real field invalidates the prior preview. Wait for
        # the newly generated receipt before clicking Save.
        ui.expect(
            DataSplittingPreviewDialog,
            lambda d: ui.click(d.btn_confirm),
            ready=_preview_ready,
        )

    ui.expect(DataSplittingDialog, split_strategy)
    ui.expect(
        DataSplittingPreviewDialog,
        split_preview,
        ready=lambda d: bool(d.test_widgets),
    )
    ui.click(sidebar.btn_split)
    ui.wait(lambda: service.get_state().dataset.split_spec_saved)
    specification = service.get_state().dataset.split_specification
    assert service.get_state().dataset.split_preview_summary["total_count"] == 3
    assert specification["test_splitters"][0] == {
        "split_type": "By Subject",
        "split_unit": "K Fold",
        "value": "3",
        "is_option": True,
    }


def _configure_cpu_model(service, sidebar, ui):
    qtbot = ui.qtbot

    def model(dialog) -> None:
        item = next(
            dialog.model_results.item(i)
            for i in range(dialog.model_results.count())
            if dialog.model_results.item(i).data(Qt.ItemDataRole.UserRole)
            == "braindecode.eegnet"
        )
        dialog.model_results.setCurrentItem(item)
        ui.click(dialog.confirm_btn)

    ui.expect(
        ModelSelectionDialog, model, ready=lambda d: not d._provider_check_pending
    )
    ui.click(sidebar.btn_model)

    def settings(dialog) -> None:
        for editor, value in (
            (dialog.epoch_entry, "1"),
            (dialog.bs_entry, "2"),
            (dialog.repeat_entry, "1"),
            (dialog.checkpoint_entry, "0"),
        ):
            dialog.content_scroll.ensureWidgetVisible(editor)
            replace_line_edit_text(editor, value)
        dialog.content_scroll.ensureWidgetVisible(dialog.evaluation_combo)
        qtbot.mouseClick(dialog.evaluation_combo, Qt.MouseButton.LeftButton)
        qtbot.keyClick(dialog.evaluation_combo, Qt.Key.Key_End)
        qtbot.keyClick(dialog.evaluation_combo, Qt.Key.Key_Return)
        assert dialog.evaluation_combo.currentText() == "Last epoch"
        assert (dialog.epoch_entry.text(), dialog.bs_entry.text()) == ("1", "2")
        dialog.content_scroll.ensureWidgetVisible(dialog.device_combo)
        qtbot.mouseClick(dialog.device_combo, Qt.MouseButton.LeftButton)
        qtbot.keyClick(dialog.device_combo, Qt.Key.Key_Home)
        qtbot.keyClick(dialog.device_combo, Qt.Key.Key_Down)
        qtbot.keyClick(dialog.device_combo, Qt.Key.Key_Return)
        assert dialog.device == "cpu"
        assert (dialog.epoch_entry.text(), dialog.bs_entry.text()) == ("1", "2")
        dialog.content_scroll.ensureWidgetVisible(dialog.out_btn)
        ui.click(dialog.out_btn)
        assert (dialog.epoch_entry.text(), dialog.bs_entry.text()) == ("1", "2")
        ui.ok(dialog)

    ui.expect(TrainingSettingDialog, settings)
    ui.click(sidebar.btn_setting)
    ui.wait(lambda: sidebar.btn_start.isEnabled())
    options = service.get_state().training.training_option
    assert options["epoch"] == 1
    assert options["batch_size"] == 2
    assert options["device"] == "cpu"


def test_gui_import_to_subject_training_and_reopened_results(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    allow_real_modals,
    runtime_lifecycle,
    record_property,
) -> None:
    """Author the complete CPU workflow in real dialogs, without Command stubs.

    Three synthetic recordings test GUI routing and persisted-result identity,
    not EEG scientific validity or a fresh application's saved-result import.
    """
    from PyQt6.QtWidgets import QFileDialog

    from tests.integration.ui.test_saliency_compute_entrypoints import (
        _wait_for_visible_finite_saliency,
    )

    record_property("qt_platform", QApplication.platformName())
    # Independent signals keep the three subjects distinct under leakage checks.
    sources = [
        write_training_ready_raw_fif(tmp_path / f"subject-{subject}_raw.fif", seed=seed)
        for subject, seed in enumerate((43, 45, 46), start=1)
    ]
    output_dir = tmp_path / "gui-training"
    output_dir.mkdir()
    # Only the OS file pickers are substituted; each real dialog still reviews
    # and submits its own choices through the actual application boundary.
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        lambda *_a, **_k: ([str(p) for p in sources], ""),
    )
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *_a, **_k: str(output_dir)
    )
    study = Study()
    service = get_application_service(study)
    window = _show_runtime_window(qtbot, study, service, runtime_lifecycle, (1280, 920))
    _import_three_subjects(qtbot, window, service)

    with _TrainingDialogs(qtbot, window) as ui:
        _configure_epoch(study, service, ui)
        ui.open_page(2)
        sidebar = window.training_panel.sidebar

        _configure_subject_split(service, sidebar, ui)
        _configure_cpu_model(service, sidebar, ui)
        ui.click(sidebar.btn_start)
        ui.wait(
            lambda: service.get_state().training.terminal_outcome.is_terminal,
            timeout=60_000,
        )
        state = service.get_state().training
        assert state.terminal_outcome.state is TrainingOutcomeState.COMPLETED
        assert state.finished_run_count == 3
        plans = service.training_runtime.training_plan_holders()
        assert len(plans) == 3
        saved = []
        for plan in plans:
            record = EvalRecord.load(plan.get_plans()[0].target_path)
            assert record is not None and np.isfinite(record.output).all()
            saved.append(record)
        ui.open_page(3)
        evaluation = window.evaluation_panel
        ui.wait(
            lambda: evaluation._evaluation_render is not None
            and evaluation.evaluation_background_work_idle(),
        )
        np.testing.assert_array_equal(
            evaluation._evaluation_render.data.labels, saved[0].label
        )
        np.testing.assert_array_equal(
            evaluation._evaluation_render.data.outputs, saved[0].output
        )
        assert evaluation.matrix_widget.fig.axes[0].images
        ui.open_page(4)
        panel = window.visualization_panel
        panel.tabs.setCurrentWidget(panel.tab_map)
        ui.wait(lambda: panel.compute_saliency_btn.isEnabled())
        ui.click(panel.compute_saliency_btn)
        _wait_for_visible_finite_saliency(qtbot, panel)
        selection = evaluation._evaluation_render.request.selection
        ui.open_page(3)
        ui.wait(lambda: evaluation.evaluation_background_work_idle())
        assert evaluation._evaluation_render.request.selection == selection
        np.testing.assert_array_equal(
            evaluation._evaluation_render.data.outputs, saved[0].output
        )
        ui.open_page(4)
        _wait_for_visible_finite_saliency(qtbot, panel)
        assert ui.visited.count("DataSplittingPreviewDialog") == 2
        assert {
            "ChannelSelectionDialog",
            "PickMontageDialog",
            "EpochingDialog",
            "TrainingSettingDialog",
        } <= set(ui.visited)


def _cached_gradient_coverage(window: Any):
    publication = window.visualization_panel._application_view_publication
    if publication is None:
        return None
    runs = publication.state.visualization.saliency_coverage
    if len(runs) != 1:
        return None
    return next(
        (item for item in runs[0].methods if item.method == "Gradient"),
        None,
    )


def _terminal_ui_has_refreshed(window: Any, initial) -> bool:
    initial_evaluation_query, initial_visualization_query, initial_publication = initial
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    return bool(
        training.history_table.rowCount() == 1
        and training.history_table.item(0, 3) is not None
        and evaluation._application_generation != initial_evaluation_query
        and visualization.last_application_query is not initial_visualization_query
        and visualization._application_view_publication is not None
        and visualization._application_view_publication.revision
        > initial_publication.revision
        and application_command_registry().active_count(training.sidebar) == 0
    )


def _analysis_panels_show_training_state(
    window: Any,
    state: TrainingOutcomeState,
) -> bool:
    evaluation_publication = get_application_view_publication(
        window.evaluation_panel,
    )
    visualization_query = window.visualization_panel.last_application_query
    return bool(
        evaluation_publication is not None
        and window.evaluation_panel._application_generation
        == evaluation_publication.generation
        and visualization_query is not None
        and evaluation_publication.state.training.terminal_outcome.state is state
        and visualization_query.state.training.terminal_outcome.state is state
    )


def _install_panel_update_probes(
    monkeypatch,
    window: Any,
    *,
    saliency_phases: dict[str, list[PostTrainingSaliencyPhase]] | None = None,
) -> dict[str, int]:
    counts = {"training": 0, "evaluation": 0, "visualization": 0}
    for name, panel in (
        ("training", window.training_panel),
        ("evaluation", window.evaluation_panel),
        ("visualization", window.visualization_panel),
    ):
        original = panel.update_panel

        def counted_update(
            *args,
            _name=name,
            _original=original,
            _panel=panel,
            **kwargs,
        ):
            counts[_name] += 1
            if saliency_phases is not None and _name in saliency_phases:
                publication = _panel._application_view_publication
                if publication is not None:
                    saliency_phases[_name].append(
                        publication.state.visualization.post_training_saliency.phase
                    )
            return _original(*args, **kwargs)

        monkeypatch.setattr(panel, "update_panel", counted_update)
    return counts


def _deliver_pending_qt_events() -> None:
    QCoreApplication.sendPostedEvents()
    QCoreApplication.processEvents()


def _emit_lifecycle_events_from_distinct_threads(
    controller: Any,
    ordered_events: tuple[
        tuple[str, TrainingLifecycleEvent],
        tuple[str, TrainingLifecycleEvent],
    ],
) -> None:
    gates = (Event(), Event())
    ready = (Event(), Event())
    emitted = (Event(), Event())
    release_senders = Event()
    sender_ids: list[int] = []
    errors: list[BaseException] = []

    def sender(index: int) -> None:
        sender_ids.append(get_ident())
        ready[index].set()
        try:
            assert gates[index].wait(timeout=5.0)
            event_name, event = ordered_events[index]
            controller.notify(event_name, event)
        except BaseException as exc:  # pragma: no cover - asserted in caller
            errors.append(exc)
        finally:
            emitted[index].set()
            release_senders.wait(timeout=5.0)

    threads = (
        Thread(target=sender, args=(0,), name="training-started-sender"),
        Thread(target=sender, args=(1,), name="training-terminal-sender"),
    )
    for thread in threads:
        thread.start()
    try:
        assert ready[0].wait(timeout=5.0)
        assert ready[1].wait(timeout=5.0)
        gates[0].set()
        assert emitted[0].wait(timeout=5.0)
        gates[1].set()
        assert emitted[1].wait(timeout=5.0)
    finally:
        release_senders.set()
        for thread in threads:
            thread.join(timeout=5.0)

    assert all(not thread.is_alive() for thread in threads)
    assert len(set(sender_ids)) == 2
    assert errors == []


@pytest.fixture
def trained_runtime(tmp_path):
    """Keep the original completed plan alive across concurrent commands."""
    study, service = _prepare_training_runtime(tmp_path)
    try:
        result = service.execute(TrainCommand(interactive=False, confirmed=True))
        assert result.ok, result.message
        trainer = study.training_manager.trainer
        assert trainer is not None
        yield study, service, trainer
    finally:
        service.wait_for_background_tasks(timeout=10.0)
        service.close()


def _summary_command(*, select_run: bool) -> EvaluateCommand:
    plan_identity = EvaluationPlanIdentity(plan_index=0)
    return EvaluateCommand(
        summary_identity=EvaluationSummaryIdentity(
            plan=plan_identity,
            run=EvaluationRunIdentity(plan=plan_identity, run_index=0)
            if select_run
            else None,
        )
    )


@pytest.mark.parametrize("select_run", [False, True], ids=["plan", "run"])
@pytest.mark.parametrize("replace_training", [False, True], ids=["other-fold", "clear"])
def test_completed_model_summary_tracks_selected_result_during_training(
    trained_runtime,
    monkeypatch,
    select_run,
    replace_training,
) -> None:
    study, service, _ = trained_runtime
    summary_started = Event()
    release_summary = Event()
    real_summary = torchinfo.summary
    results = []
    worker = None

    def held_summary(*args, **kwargs):
        summary_started.set()
        assert release_summary.wait(timeout=15.0)
        return real_summary(*args, **kwargs)

    try:
        command = _summary_command(select_run=select_run)
        before = service.get_view_publication()
        monkeypatch.setattr(torchinfo, "summary", held_summary)
        worker = Thread(target=lambda: results.append(service.execute(command)))
        worker.start()
        assert summary_started.wait(timeout=5.0)
        changed = service.execute(
            ClearTrainingHistoryCommand(confirmed=True)
            if replace_training
            else TrainCommand(append=True, interactive=False, confirmed=True)
        )
        assert changed.ok, changed.message
        current = service.get_view_publication()
        assert current.generation > before.generation
        if not replace_training:
            trainer = study.training_manager.trainer
            assert trainer is not None
            holders = trainer.get_training_plan_holders()
            assert len(holders) == 2
            assert all(holder.get_plans()[0].is_finished() for holder in holders)
        release_summary.set()
        worker.join(timeout=10.0)
        assert not worker.is_alive()
        assert len(results) == 1
        result = results[0]
        if replace_training:
            assert not result.ok
            assert result.diagnostics["stale_evaluation_summary"] is True
            assert "model_summary" not in result.diagnostics
        else:
            assert result.ok, result.message
            assert len(result.diagnostics["plans"]) == 2
            assert result.diagnostics["model_summary"]["status"] == "ready"
            assert "EEGNet" in result.diagnostics["model_summary"]["text"]
            assert result.state == current.state
            assert (
                result.diagnostics["evaluation_publication_generation"]
                == current.generation
            )
    finally:
        release_summary.set()
        if worker is not None:
            worker.join(timeout=10.0)


@pytest.mark.parametrize(
    ("changed_target", "select_run"),
    (
        ("plan", False),
        ("run", True),
        ("dataset", False),
        ("dataset", True),
        ("model", True),
        ("model_holder", False),
        ("terminal", True),
    ),
)
def test_model_summary_revalidates_exact_target_after_detached_inspection(
    trained_runtime,
    monkeypatch,
    changed_target: str,
    select_run: bool,
) -> None:
    """A changed target cannot publish old model text, even without a new trainer."""
    _, service, trainer = trained_runtime
    holder = trainer.get_training_plan_holders()[0]
    run = holder.get_plans()[0]
    command = _summary_command(select_run=select_run)
    inspect_model = service.analysis.build_prepared_model_summary
    inspections = []

    def inspect_then_replace(preparation):
        summary = inspect_model(preparation)
        assert not isinstance(summary, Exception), summary
        assert summary.status == "ready"
        inspections.append(summary)
        # Inject one same-trainer target substitution at the unlocked
        # inspection seam. Actual command admission and revalidation run.
        # Replace one identity, retaining the original nested values.
        target, field = {
            "plan": (trainer, "training_plan_holders"),
            "run": (holder, "train_record_list"),
            "dataset": (run if select_run else holder, "dataset"),
            "model": (run, "model"),
            "model_holder": (holder, "model_holder"),
            "terminal": (run, "model"),
        }[changed_target]
        original = getattr(target, field)
        replacement: object
        if changed_target in ("plan", "run"):
            replacement = [copy(original[0])]
        else:
            replacement = None if changed_target == "terminal" else copy(original)
        assert replacement is not original
        target_patch.setattr(target, field, replacement)
        return summary

    with monkeypatch.context() as target_patch:
        target_patch.setattr(
            service.analysis, "build_prepared_model_summary", inspect_then_replace
        )
        result = service.execute(command)

    assert len(inspections) == 1
    assert not result.ok
    assert result.diagnostics["stale_evaluation_summary"] is True
    assert result.diagnostics["trainer_identity_changed"] is False
    assert result.diagnostics["state_preserved"] is True
    assert "model_summary" not in result.diagnostics


def test_active_saliency_protects_formal_pipeline_and_current_training_inputs(
    trained_runtime,
    monkeypatch,
) -> None:
    study, service, trainer = trained_runtime
    release = None
    try:
        holder = trainer.get_training_plan_holders()[0]
        record = holder.get_plans()[0]
        epoch_data = holder.dataset.get_epoch_data()
        original_data = epoch_data.data.copy()
        original_mask = holder.dataset.test_mask.copy()
        original_model = holder.model_holder
        original_option = holder.option
        evaluation = record.get_saliency_eval_record()
        assert evaluation is not None
        evaluation_split = evaluation.evaluation_split
        producer = holder.build_saliency_producer_identity(
            record, evaluation_split=evaluation_split
        )
        started, release = _pause_saliency_computation(monkeypatch, timeout=20.0)
        scheduled = service.execute(
            SaliencyCommand(method="Gradient", params={"profile": "recommended"})
        )
        assert scheduled.ok, scheduled.message
        assert started.wait(timeout=5.0)
        assert service.training_runtime.wait_for_saliency_delivery(timeout=5.0)
        assert service.execute(QueryStateCommand()).ok
        # Future settings and the split stay unchanged until this job releases them.
        before = service.get_view_publication().state
        configuration_commands = (
            ConfigureTrainingCommand(model_name="EEGNet", model_params={"f1": 4}),
            ConfigureTrainingCommand(
                epoch=2, batch_size=3, learning_rate=0.002, device="cpu"
            ),
            SaveDatasetSplitCommand(test_ratio=0.3, val_ratio=0.2),
        )
        for command in configuration_commands:
            rejected = service.execute(command)
            assert rejected.failed and rejected.recoverable
            assert rejected.error_type is ErrorType.PRECONDITION
            assert "saliency" in rejected.message.lower()
        after = service.get_view_publication().state
        assert after.training == before.training
        assert after.dataset == before.dataset
        rejected = service.execute(ResetPreprocessCommand(confirmed=True))
        assert not rejected.ok
        assert (
            rejected.diagnostics.get("code") == "training_pipeline_saliency_active"
        ), (rejected.message, rejected.diagnostics)
        assert holder.model_holder is original_model
        assert holder.option is original_option
        np.testing.assert_array_equal(holder.dataset.test_mask, original_mask)
        np.testing.assert_array_equal(epoch_data.data, original_data)
        assert (
            holder.build_saliency_producer_identity(
                record, evaluation_split=evaluation_split
            )
            == producer
        )
        release.set()
        assert study.training_manager.wait_for_saliency_job(timeout=10.0)
        assert service.training_runtime.wait_for_saliency_delivery(timeout=5.0)
        published = service.get_view_publication()
        assert published.state.visualization.post_training_saliency.phase is (
            PostTrainingSaliencyPhase.SUCCEEDED
        )
        updated = record.get_saliency_eval_record()
        assert updated is not None and updated.saliency_context is not None
        assert updated.saliency_context.producer_identity == producer
        methods = {
            method.method: method.complete
            for coverage in published.state.visualization.saliency_coverage
            for method in coverage.methods
        }
        assert methods["Gradient"] is True
        assert methods["Gradient * Input"] is True
        for command in configuration_commands:
            configured = service.execute(command)
            assert configured.ok, configured.message
        assert holder.model_holder is original_model
        assert holder.option is original_option
        np.testing.assert_array_equal(holder.dataset.test_mask, original_mask)
    finally:
        if release is not None:
            release.set()


def _visible_methods(panel) -> set[str]:
    combo = panel.method_combo
    return {combo.itemText(i) for i in range(combo.count())}


def _stage_saliency_settings(
    qtbot, panel, method: str, nt_samples: int, stdevs: float, expected_results
):
    """Accept new settings, then cancel a second edit without losing the draft."""

    assert nt_samples is not None and stdevs is not None

    def accept_settings(dialog):
        for name, checkbox in dialog.method_checks.items():
            checkbox.setChecked(name == method)
        dialog.param_editors[method]["nt_samples"].setValue(nt_samples)
        deviation = dialog.param_editors[method]["stdevs"]
        assert isinstance(deviation, QDoubleSpinBox)
        deviation.setValue(stdevs)
        ui.click(_dialog_button(dialog, QDialogButtonBox.StandardButton.Ok))

    def cancel_settings(dialog):
        assert dialog.method_checks[method].isChecked()
        assert dialog.param_editors[method]["nt_samples"].value() == nt_samples
        dialog.reject()

    with _TrainingDialogs(qtbot, panel) as ui:
        ui.expect(SaliencySettingDialog, accept_settings)
        panel.sidebar.set_saliency()
        assert panel.compute_saliency_btn.text() == "Recompute Saliency"
        assert _visible_methods(panel) == expected_results
        staged = panel.pending_saliency_params
        assert staged is not None
        ui.expect(SaliencySettingDialog, cancel_settings)
        panel.sidebar.set_saliency()
    assert panel.pending_saliency_params == staged
    panel.on_update()
    assert panel.saliency_action_bar.isVisible()


def _saliency_records(study: Study):
    trainer = study.training_manager.trainer
    assert trainer is not None
    return tuple(
        record.get_saliency_eval_record()
        for holder in trainer.get_training_plan_holders()
        for record in holder.get_plans()
    )


def _fail_next_saliency_render(monkeypatch, tab):
    render = tab._render_figure_async

    def broken_canvas():
        raise RuntimeError("test canvas failure")

    def fail_once(render_fn, **kwargs):
        monkeypatch.setattr(tab, "_render_figure_async", render)
        return render(broken_canvas, **kwargs)

    monkeypatch.setattr(tab, "_render_figure_async", fail_once)


def _capture_saliency_action(qtbot, panel, path):
    def assert_action_text_fits():
        title = panel.saliency_action_title
        detail = panel.saliency_action_detail
        assert title.wordWrap()
        assert title.height() >= title.heightForWidth(title.width())
        assert detail.height() >= detail.heightForWidth(detail.width())
        assert (
            panel.compute_saliency_btn.width()
            >= panel.compute_saliency_btn.sizeHint().width()
        )

    qtbot.waitUntil(assert_action_text_fits, timeout=2_000)
    assert panel.grab().save(str(path))


def _cancel_held_saliency(qtbot, service, panel, get_status):
    qtbot.mouseClick(panel.cancel_saliency_btn, Qt.MouseButton.LeftButton)
    # The worker can enter the barrier before its cancel monitor is bound.
    qtbot.waitUntil(
        lambda: get_status().phase is PostTrainingSaliencyPhase.CANCELLED,
        timeout=10_000,
    )
    cancelled = get_status()
    assert cancelled.phase is PostTrainingSaliencyPhase.CANCELLED
    assert service.training_runtime.has_active_saliency_work()
    retry = SaliencyCommand(method="SmoothGrad", params=panel.pending_saliency_params)
    rejected = service.execute(retry)
    assert rejected.error_type is ErrorType.PRECONDITION
    assert rejected.diagnostics["application_busy"]
    assert get_status() == cancelled


def _assert_computing(panel, get_status, methods):
    assert not panel.compute_saliency_btn.isEnabled()
    assert set(get_status().methods) == methods
    names = ", ".join(name for name in ALL_SALIENCY_METHODS if name in methods)
    assert (
        panel.saliency_action_detail.text() == f"Computing {names} in the background."
    )


def _check_interruption(qtbot, study, service, panel, interruption, expected_results):
    get_status = study.training_manager.get_post_training_saliency_status
    if interruption == "render_failure":
        qtbot.waitUntil(
            lambda: not panel._saliency_compute_in_progress
            and "could not be rendered" in panel.tab_map.error_label.text(),
            timeout=10_000,
        )
        assert panel.compute_saliency_btn.property("operationPhase") == "completed"
        assert "could not be rendered" in panel.tab_map.error_label.text()
        records = _saliency_records(study)
        panel.on_update()
        assert records == _saliency_records(study)
    elif interruption:
        qtbot.waitUntil(
            lambda: not panel._saliency_compute_in_progress
            and not service.training_runtime.has_active_saliency_work(),
            timeout=10_000,
        )
        pending = panel.pending_saliency_params
        assert pending is not None
        assert pending["methods"] == ["SmoothGrad"]
        assert panel.saliency_action_bar.isVisible()
        assert _visible_methods(panel) == expected_results
        expected_phase = "failed" if interruption == "failure" else "cancelled"
        assert panel.compute_saliency_btn.property("operationPhase") == expected_phase
        assert get_status().phase.value == expected_phase
        assert panel.compute_saliency_btn.isEnabled()


@pytest.mark.parametrize("interruption", [None, "failure", "cancel", "render_failure"])
def test_settings_recompute_keeps_completed_methods_and_reports_actual_work(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
    allow_real_modals,
    interruption,
) -> None:
    """Exercise real Settings, commands, attribution and rendering across repeats."""
    study, service = _prepare_training_runtime(tmp_path)
    trained = service.execute(TrainCommand(interactive=False, confirmed=True))
    assert trained.ok, trained.message
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    panel = window.visualization_panel
    _show_saliency_action(qtbot, window, panel)
    fail_compute = Event()
    held, release = _pause_saliency_computation(
        monkeypatch, timeout=15.0, failure=fail_compute
    )
    expected_results = {"Gradient", "Gradient * Input"}
    selected_run = panel.run_combo.currentData()
    get_status = study.training_manager.get_post_training_saliency_status

    @contextmanager
    def running_job(*, recompute=False):
        previous_generation = get_status().generation
        held.clear()
        release.clear()
        try:
            if recompute:
                outcome = panel.compute_saliency()
                assert outcome.status.value == "accepted"
            else:
                qtbot.mouseClick(panel.compute_saliency_btn, Qt.MouseButton.LeftButton)
            qtbot.waitUntil(held.is_set, timeout=10_000)
            yield previous_generation
        finally:
            release.set()

    def wait_for_result(previous_generation, expected_job_methods):
        def assert_current_result():
            assert panel.compute_saliency_btn.property("operationPhase") == "completed"
            status = get_status()
            assert status.generation > previous_generation
            assert status.phase is PostTrainingSaliencyPhase.SUCCEEDED
            assert set(status.methods) == expected_job_methods
            assert _visible_methods(panel) == expected_results
            assert panel.tab_map.property("renderStatus") == "completed"
            assert not panel._saliency_compute_in_progress
            assert not panel.saliency_action_bar.isVisible()

        qtbot.waitUntil(assert_current_result, timeout=20_000)

        assert panel.method_combo.currentText() == "Gradient"
        assert panel.run_combo.currentData() == selected_run

    with running_job() as previous:
        _assert_computing(panel, get_status, expected_results)
    wait_for_result(previous, expected_results)
    assert panel.grab().save(str(tmp_path / "saliency-baseline.png"))

    # Interrupt only the first SmoothGrad request. Later edits must retain
    # the already-computed methods, including after recovery.
    _stage_saliency_settings(qtbot, panel, "SmoothGrad", 2, 0.1, expected_results)
    if interruption is None:
        _capture_saliency_action(
            qtbot, panel, tmp_path / "saliency-settings-staged.png"
        )
    with running_job() as previous:
        _assert_computing(panel, get_status, {"SmoothGrad"})
        if interruption == "failure":
            fail_compute.set()
        elif interruption == "cancel":
            _cancel_held_saliency(qtbot, service, panel, get_status)
        elif interruption == "render_failure":
            _fail_next_saliency_render(monkeypatch, panel.tab_map)
        else:
            _capture_saliency_action(
                qtbot, panel, tmp_path / "saliency-settings-computing.png"
            )

    if interruption:
        _check_interruption(
            qtbot, study, service, panel, interruption, expected_results
        )
    if interruption in {"failure", "cancel"}:
        fail_compute.clear()
        with running_job():
            assert set(get_status().methods) == {"SmoothGrad"}
    expected_results.add("SmoothGrad")
    wait_for_result(previous, {"SmoothGrad"})
    if interruption is None:
        # Recompute follows the applied settings even while Gradient is displayed.
        assert panel.pending_saliency_params is None
        assert panel._saliency_compute_method_name() == "SmoothGrad"
        assert selected_saliency_methods_from_params(
            panel._effective_saliency_params()
        ) == {"SmoothGrad"}
        with running_job(recompute=True) as previous:
            assert set(get_status().methods) == {"SmoothGrad"}
            assert "SmoothGrad" in panel.saliency_action_detail.text()
            assert "Gradient * Input" not in panel.saliency_action_detail.text()
        wait_for_result(previous, {"SmoothGrad"})
        assert panel.grab().save(str(tmp_path / "saliency-smoothgrad-recompute.png"))
    assert panel.grab().save(str(tmp_path / "saliency-SmoothGrad.png"))

    for method, nt_samples, stdevs in (
        ("SmoothGrad_Squared", 2, 0.1),
        ("VarGrad", 2, 0.1),
        ("SmoothGrad", 3, 0.2),
    ):
        _stage_saliency_settings(
            qtbot, panel, method, nt_samples, stdevs, expected_results
        )
        expected_results.add(method)
        with running_job() as previous:
            _assert_computing(panel, get_status, {method})
        wait_for_result(previous, {method})
        assert panel.grab().save(str(tmp_path / f"saliency-{method}.png"))


def _pause_saliency_computation(monkeypatch, *, timeout=30.0, failure=None):
    saliency_started = Event()
    release_saliency = Event()
    compute_saliency_update = TrainingPlanHolder.compute_saliency_update

    def compute_behind_barrier(holder, plan, **kwargs):
        saliency_started.set()
        assert release_saliency.wait(timeout=timeout)
        if failure is not None and failure.is_set():
            raise RuntimeError("test attribution failure")
        return compute_saliency_update(holder, plan, **kwargs)

    monkeypatch.setattr(
        TrainingPlanHolder,
        "compute_saliency_update",
        compute_behind_barrier,
    )
    return saliency_started, release_saliency


@pytest.fixture
def training_publications(qtbot, tmp_path, runtime_lifecycle):
    """Observe both channels from first click through terminal UI delivery."""
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    terminal: list[TrainingLifecycleEvent] = []
    analysis: list[TrainingLifecycleEvent] = []
    service.training.subscribe("training_terminal_published", terminal.append)
    service.training.subscribe("training_analysis_published", analysis.append)
    return window, service, terminal, analysis


def _show_saliency_action(qtbot, window, visualization, *, expected_text=None):
    assert _switch_page(qtbot, window, 4) is visualization
    button = visualization.compute_saliency_btn
    qtbot.waitUntil(
        lambda: button.isVisible()
        and button.isEnabled()
        and (expected_text is None or button.text() == expected_text),
        timeout=10_000,
    )


def _initial_panel_readings(window):
    visualization = window.visualization_panel
    publication = visualization._application_view_publication
    assert publication is not None
    return (
        window.evaluation_panel._application_generation,
        visualization.last_application_query,
        publication,
    )


def _click_training_and_wait(qtbot, window, outcome):
    """Observe the actual terminal controls and both analysis publications."""
    training = window.training_panel
    failed = outcome is TrainingOutcomeState.FAILED
    status = "Failed" if failed else "Completed"
    message = "Training failed:" if failed else "All training jobs finished."
    qtbot.mouseClick(training.sidebar.btn_start, Qt.MouseButton.LeftButton)

    def rendered():
        item = training.history_table.item(0, 3)
        assert item is not None and item.text() == status
        assert message in training.log_text.toPlainText()
        assert training.sidebar.btn_start.isEnabled()
        assert not training.sidebar.btn_stop.isEnabled()
        assert application_command_registry().active_count(training.sidebar) == 0
        assert _analysis_panels_show_training_state(window, outcome)

    qtbot.waitUntil(rendered, timeout=15_000)


@pytest.fixture
def saliency_click(qtbot, training_publications, monkeypatch, request):
    window, service, _, analysis = training_publications
    started, release = _pause_saliency_computation(monkeypatch)
    request.addfinalizer(release.set)
    published = Event()
    service.visualization.subscribe("saliency_changed", published.set)
    initial = _initial_panel_readings(window)
    _click_training_and_wait(qtbot, window, TrainingOutcomeState.COMPLETED)
    assert not started.is_set()
    assert analysis == []
    _deliver_pending_qt_events()
    panel = window.visualization_panel
    publication = panel._application_view_publication
    assert publication is not None
    assert (
        publication.state.visualization.post_training_saliency.phase
        is PostTrainingSaliencyPhase.IDLE
    )
    coverage = _cached_gradient_coverage(window)
    assert coverage is not None and coverage.complete is False
    _show_saliency_action(qtbot, window, panel, expected_text="Compute Saliency")

    def click():
        qtbot.mouseClick(panel.compute_saliency_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(started.is_set, timeout=10_000)

    return initial, click, release, published


def _assert_completed_run(window):
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    history = training.history_table
    assert history.item(0, 3).text() == "Completed"
    assert history.item(0, 4).text() == "1/1", (
        f"verified={training._has_verified_history_render}; "
        f"last_verified={training._last_verified_history_rows!r}"
    )
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()
    for chart in (training.tab_acc, training.tab_loss):
        assert chart.epochs == [1]
        assert len(chart.train_vals) == 1
    visible_log = training.log_text.toPlainText()
    assert "All training jobs finished." in visible_log
    assert "Training stopped (event)." not in visible_log

    evaluation_publication = get_application_view_publication(evaluation)
    assert evaluation_publication is not None
    assert evaluation_publication.state.training.terminal_outcome.state is (
        TrainingOutcomeState.COMPLETED
    )
    assert evaluation._evaluation_summary is not None
    assert evaluation._evaluation_summary.available is True
    assert evaluation_publication.state.evaluation.finished_runs == 1
    assert evaluation.model_combo.count() == 1
    assert evaluation.run_combo.count() == 1
    assert evaluation.run_combo.currentData() == EvaluationRunIdentity(
        plan=EvaluationPlanIdentity(plan_index=0), run_index=0
    )
    assert evaluation.run_combo.currentText() == "Run 1"

    visualization_query = visualization.last_application_query
    assert visualization_query.diagnostics["trainer_count"] == 1
    assert visualization.plan_combo.currentText().startswith("Fold 1")
    assert visualization.run_combo.currentText() == "Run 1"


def test_training_refreshes_metrics_before_explicit_saliency_click(
    qtbot, tmp_path, monkeypatch, training_publications, saliency_click
) -> None:
    window, service, terminal_publications, analysis_publications = (
        training_publications
    )
    initial, click, release_saliency, _ = saliency_click
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    selected_run = visualization.run_combo.currentData()
    render_commit_states = []
    admit_render = service.enter_saliency_render_commit

    def observe_render_commit(*args):
        render_commit_states.append(
            (
                visualization.saliency_action_bar.isVisible(),
                visualization.compute_saliency_btn.isEnabled(),
            )
        )
        return admit_render(*args)

    monkeypatch.setattr(service, "enter_saliency_render_commit", observe_render_commit)

    terminal_evaluation_query = evaluation._application_generation
    terminal_visualization_query = visualization.last_application_query
    phases: dict[str, list[PostTrainingSaliencyPhase]] = {
        "evaluation": [],
        "visualization": [],
    }
    analysis_update_counts = _install_panel_update_probes(
        monkeypatch, window, saliency_phases=phases
    )
    try:
        click()
        qtbot.waitUntil(lambda: not training.sidebar.btn_start.isEnabled())
        assert not training.sidebar.btn_clear.isEnabled()
    finally:
        release_saliency.set()

    def assert_terminal_ui() -> None:
        assert _terminal_ui_has_refreshed(window, initial)
        status_item = training.history_table.item(0, 3)
        assert status_item is not None
        assert status_item.text() == "Completed"
        publication = visualization._application_view_publication
        assert publication is not None
        assert publication.state.visualization.post_training_saliency.phase is (
            PostTrainingSaliencyPhase.SUCCEEDED
        )
        coverage = _cached_gradient_coverage(window)
        assert coverage is not None
        assert coverage.complete
        # Application publication acceptance precedes the queued Qt render.
        # Wait for the terminal coverage to reach the active view as well.
        assert visualization.tab_map._saliency_coverage == coverage

    qtbot.waitUntil(assert_terminal_ui, timeout=20_000)
    qtbot.waitUntil(
        lambda: visualization.tab_map.property("renderStatus") == "completed",
        timeout=10_000,
    )
    assert render_commit_states == [(True, False)]
    assert visualization.run_combo.currentData() == selected_run
    assert visualization.compute_saliency_btn.isEnabled()
    assert visualization.grab().save(str(tmp_path / "completed-saliency.png"))
    assert not visualization.saliency_action_bar.isVisible()

    _assert_completed_run(window)
    terminal_publication = visualization._application_view_publication
    assert terminal_publication.generation > initial[2].generation
    terminal_status = terminal_publication.state.visualization.post_training_saliency
    assert terminal_status.phase is PostTrainingSaliencyPhase.SUCCEEDED
    assert set(terminal_status.methods) == {"Gradient", "Gradient * Input"}
    gradient = _cached_gradient_coverage(window)
    assert gradient is not None
    assert gradient.available is True
    assert gradient.complete is True
    assert gradient.classes
    assert all(item.available for item in gradient.classes)
    assert visualization.tab_map._saliency_coverage == gradient
    _deliver_pending_qt_events()
    assert analysis_update_counts["training"] == 0
    # Evaluation renders the pending and terminal publications. The RUNNING
    # publication has the same Evaluation projection as PENDING and must be
    # committed without rebuilding the metrics surface.
    assert phases["evaluation"] == [
        PostTrainingSaliencyPhase.PENDING,
        PostTrainingSaliencyPhase.SUCCEEDED,
    ]
    assert analysis_update_counts["evaluation"] == 2
    # Visualization first dispatches its background summary then renders the
    # accepted coherent result. This remains one saliency publication.
    assert phases["visualization"] == [
        PostTrainingSaliencyPhase.SUCCEEDED,
        PostTrainingSaliencyPhase.SUCCEEDED,
    ]
    assert analysis_update_counts["visualization"] == 2
    assert evaluation._application_generation != terminal_evaluation_query
    assert visualization.last_application_query is not terminal_visualization_query
    # Render completion is not delivery completion: the independent background
    # terminal notifier may still be returning from the acknowledged publication.
    qtbot.waitUntil(
        lambda: len(terminal_publications) == 1 and len(analysis_publications) == 1,
        timeout=5_000,
    )
    assert len(terminal_publications) == 1
    assert len(analysis_publications) == 1


def test_explicit_saliency_publishes_once_during_unrelated_nested_commands(
    qtbot,
    monkeypatch,
    training_publications,
    saliency_click,
) -> None:
    window, _, _, _ = training_publications
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    _, click, release_saliency, saliency_published = saliency_click
    click()
    qtbot.waitUntil(
        lambda: (
            visualization._application_view_publication is not None
            and visualization._application_view_publication.state.visualization.post_training_saliency.phase
            in {
                PostTrainingSaliencyPhase.PENDING,
                PostTrainingSaliencyPhase.RUNNING,
            }
        ),
        timeout=5_000,
    )
    _deliver_pending_qt_events()
    saliency_published.clear()

    pending_evaluation_query = evaluation._application_generation
    pending_visualization_query = visualization.last_application_query
    update_counts = _install_panel_update_probes(monkeypatch, window)
    registry = AsyncCommandRegistry()
    command_results: list[CommandResult] = []
    command_errors: list[tuple[Any, ...]] = []
    expected = {"training": 0, "evaluation": 1, "visualization": 2}

    with _held_query(
        evaluation, registry, command_results, command_errors, qtbot=qtbot
    ):
        with _held_query(
            visualization, registry, command_results, command_errors, qtbot=qtbot
        ):
            release_saliency.set()
            qtbot.waitUntil(saliency_published.is_set, timeout=5_000)
            qtbot.waitUntil(
                lambda: update_counts["evaluation"] == 1
                and update_counts["visualization"] == 2,
                timeout=5_000,
            )
            assert update_counts == expected
            assert (
                visualization.last_application_query is not pending_visualization_query
            )

        qtbot.waitUntil(
            lambda: registry.active_count(visualization) == 0, timeout=3_000
        )
        _deliver_pending_qt_events()
        assert update_counts == expected

    qtbot.waitUntil(lambda: registry.active_count() == 0, timeout=3_000)
    _deliver_pending_qt_events()
    assert update_counts == expected
    assert evaluation._application_generation != pending_evaluation_query
    assert visualization.last_application_query is not pending_visualization_query
    publication = visualization._application_view_publication
    assert publication is not None
    assert publication.state.visualization.post_training_saliency.phase is (
        PostTrainingSaliencyPhase.SUCCEEDED
    )
    coverage = _cached_gradient_coverage(window)
    assert coverage is not None
    assert coverage.complete
    assert len(command_results) == 2
    assert command_errors == []


@pytest.fixture
def failed_training(qtbot, monkeypatch, training_publications):
    window, _, terminal, analysis = training_publications
    initial = _initial_panel_readings(window)

    def raise_oom(_holder, _record):
        raise torch.cuda.OutOfMemoryError(
            "CUDA out of memory. Tried to allocate 1.00 GiB"
        )

    monkeypatch.setattr(TrainingPlanHolder, "train_one_repeat", raise_oom)
    _click_training_and_wait(qtbot, window, TrainingOutcomeState.FAILED)
    qtbot.waitUntil(lambda: _terminal_ui_has_refreshed(window, initial), timeout=15_000)
    qtbot.waitUntil(lambda: len(terminal) == 1, timeout=5_000)
    assert analysis == []
    return training_publications


def test_start_training_click_publishes_oom_failure_to_all_runtime_panels(
    failed_training,
) -> None:
    window, _, terminal_publications, analysis_publications = failed_training
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    evaluation_publication = get_application_view_publication(evaluation)
    assert evaluation_publication is not None
    outcome = evaluation_publication.state.training.terminal_outcome
    assert outcome.state is TrainingOutcomeState.FAILED
    assert outcome.detail is not None
    assert "CUDA out of memory during training" in outcome.detail
    assert evaluation_publication.state.evaluation.finished_runs == 0
    assert evaluation.run_combo.count() == 0

    assert training.history_table.item(0, 3).text() == "Failed"
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()
    visible_log = training.log_text.toPlainText()
    assert "Training failed:" in visible_log
    assert "batch size" in visible_log.lower()
    assert "input length" in visible_log.lower()

    publication = visualization._application_view_publication
    assert publication is not None
    assert publication.state.evaluation.finished_runs == 0
    assert publication.state.visualization.post_training_saliency.phase is (
        PostTrainingSaliencyPhase.IDLE
    )
    assert _cached_gradient_coverage(window) is None
    assert len(terminal_publications) == 1
    assert analysis_publications == []


def _request_stop_before_publication(qtbot, window, release_training, plan_finished):
    """Hold terminal delivery until the running history row has its end timestamp."""
    training = window.training_panel
    qtbot.mouseClick(training.sidebar.btn_stop, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: _analysis_panels_show_training_state(
            window, TrainingOutcomeState.STOP_REQUESTED
        ),
        timeout=10_000,
    )
    release_training.set()
    # The real monitor can publish the record's timestamps while stopping.
    # Hold the terminal transition until Training has rendered that history.
    qtbot.waitUntil(
        lambda: (
            plan_finished.is_set()
            and bool(training._rendered_history_rows)
            and training._rendered_history_rows[0]["end_timestamp"] is not None
            and _analysis_panels_show_training_state(
                window, TrainingOutcomeState.STOP_REQUESTED
            )
            and training._application_render_ledger.pending_publication is None
        ),
        timeout=10_000,
    )


@pytest.mark.parametrize(
    "outcome",
    [TrainingOutcomeState.FAILED, TrainingOutcomeState.CANCELLED],
    ids=["oom", "cancelled"],
)
def test_delayed_terminal_refreshes_each_preterminal_panel_once(
    qtbot, monkeypatch, training_publications, outcome
):
    window, service, terminal_publications, analysis_publications = (
        training_publications
    )
    training = window.training_panel
    entered_training = Event()
    release_training = Event()
    train_one_repeat = TrainingPlanHolder.train_one_repeat

    def delayed_training(holder, record) -> None:
        entered_training.set()
        assert release_training.wait(timeout=30.0)
        if outcome is TrainingOutcomeState.FAILED:
            raise torch.cuda.OutOfMemoryError(
                "CUDA out of memory. Tried to allocate 1.00 GiB"
            )
        train_one_repeat(holder, record)

    monkeypatch.setattr(TrainingPlanHolder, "train_one_repeat", delayed_training)
    release_terminal = Event()
    if outcome is TrainingOutcomeState.CANCELLED:
        plan_finished = Event()
        train_plan = TrainingPlanHolder.train

        def delay_terminal_after_plan_cleanup(holder) -> None:
            train_plan(holder)
            plan_finished.set()
            assert release_terminal.wait(timeout=30.0)

        monkeypatch.setattr(
            TrainingPlanHolder, "train", delay_terminal_after_plan_cleanup
        )

    try:
        qtbot.mouseClick(training.sidebar.btn_start, Qt.MouseButton.LeftButton)

        qtbot.waitUntil(entered_training.is_set, timeout=15_000)
        qtbot.waitUntil(
            lambda: (
                application_command_registry().active_count(training.sidebar) == 0
                and training.history_table.rowCount() == 1
                and training.history_table.item(0, 3) is not None
                and training.history_table.item(0, 3).text() == "Running"
                and _analysis_panels_show_training_state(
                    window,
                    TrainingOutcomeState.RUNNING,
                )
            ),
            timeout=10_000,
        )
        if outcome is TrainingOutcomeState.CANCELLED:
            _request_stop_before_publication(
                qtbot, window, release_training, plan_finished
            )
            assert terminal_publications == []

        previous_generation = window.evaluation_panel._application_generation
        previous_query = window.visualization_panel.last_application_query
        update_counts = _install_panel_update_probes(monkeypatch, window)
    finally:
        release_training.set()
        release_terminal.set()

    def assert_terminal_visible():
        status = training.history_table.item(0, 3)
        assert status is not None and status.text() != "Running"
        assert _analysis_panels_show_training_state(window, outcome)
        if outcome is TrainingOutcomeState.FAILED:
            assert status.text() == "Failed"
            assert "Training failed:" in training.log_text.toPlainText()

    qtbot.waitUntil(assert_terminal_visible, timeout=15_000)
    _deliver_pending_qt_events()

    publication = service.get_view_publication()
    assert publication.state.training.terminal_outcome.state is outcome
    assert publication.state.training.finished_run_count == 0
    assert training.history_table.item(0, 3).text() != "Running"
    if outcome is TrainingOutcomeState.CANCELLED:
        assert "Training stopped before completion." in training.log_text.toPlainText()
    assert window.evaluation_panel._application_generation != previous_generation
    assert window.visualization_panel.last_application_query is not previous_query
    # Visualization dispatches the async summary and renders its accepted result.
    assert update_counts == {"training": 1, "evaluation": 1, "visualization": 2}
    qtbot.waitUntil(lambda: len(terminal_publications) == 1, timeout=5_000)
    assert len(terminal_publications) == 1
    assert analysis_publications == []
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()


@pytest.mark.parametrize("terminal_first", [False, True])
def test_cross_sender_legacy_events_cannot_override_typed_terminal(
    failed_training,
    terminal_first: bool,
) -> None:
    window, service, terminal_publications, _ = failed_training
    training = window.training_panel
    published = terminal_publications[0]
    run = published.outcome.run
    assert run is not None
    assert published.publication_generation is not None
    started = TrainingLifecycleEvent(
        token=TrainingStateToken(
            generation=published.token.generation + 1,
            stable=True,
        ),
        outcome=TrainingTerminalOutcome(
            state=TrainingOutcomeState.RUNNING,
            run=run,
        ),
    )
    terminal = TrainingLifecycleEvent(
        token=TrainingStateToken(
            generation=published.token.generation + 2,
            stable=True,
        ),
        outcome=published.outcome,
        publication_generation=published.publication_generation + 1,
    )
    visible_log = training.log_text.toPlainText()
    events = (
        ("training_started_state", started),
        ("training_terminal_published", terminal),
    )
    _emit_lifecycle_events_from_distinct_threads(
        service.training, events[::-1] if terminal_first else events
    )
    _deliver_pending_qt_events()

    assert training.history_table.item(0, 3).text() == "Failed"
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()
    assert window.statusBar().currentMessage() == "Training failed · Adjust settings"
    assert training.log_text.toPlainText() == visible_log
    assert _analysis_panels_show_training_state(
        window,
        TrainingOutcomeState.FAILED,
    )


class _BusyTarget(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.busy_states: list[bool] = []

    def set_busy(self, busy: bool) -> None:
        self.busy_states.append(bool(busy))
        self.setEnabled(not busy)


@contextmanager
def _held_query(
    owner, registry, results, errors, *, qtbot=None, busy_target=None, fail=False
):
    """Hold a real runner until the enclosing UI action has finished."""
    started, release = Event(), Event()

    def execute() -> CommandResult:
        started.set()
        assert release.wait(timeout=3.0 if qtbot is None else 30.0)
        if fail:
            raise RuntimeError("barrier command failed")
        return CommandResult.success_result(
            command_name="query_state",
            message="ok",
            state=None,
            changed_state=ChangedState(training_changed=True),
        )

    runner = QtApplicationCommandRunner(
        context=owner,
        command=QueryStateCommand(),
        execute=execute,
        on_result=results.append,
        on_error=errors.append,
        busy_target=busy_target,
        allow_during_shutdown=False,
        registry=registry,
    )
    try:
        assert runner.start() is True
        if qtbot is None:
            # The deleted-owner case must retain the queued callbacks.
            assert started.wait(timeout=1.0)
        else:
            qtbot.waitUntil(started.is_set, timeout=3_000)
        yield
    finally:
        release.set()


@pytest.mark.parametrize("worker_outcome", ["success", "error"])
def test_deleted_async_owner_drops_callbacks_and_releases_runtime_ownership(
    qtbot,
    monkeypatch,
    worker_outcome: str,
) -> None:
    owner = QWidget()
    busy_target = _BusyTarget()
    cast(Any, owner).main_window = busy_target
    qtbot.addWidget(owner)
    qtbot.addWidget(busy_target)
    owner.show()
    busy_target.show()
    registry = AsyncCommandRegistry()
    results: list[CommandResult] = []
    errors: list[tuple[Any, ...]] = []
    uncaught: list[tuple[Any, ...]] = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: uncaught.append(args))

    with _held_query(
        owner,
        registry,
        results,
        errors,
        busy_target=busy_target,
        fail=worker_outcome == "error",
    ):
        assert registry.active_count(owner) == 1
        assert busy_target.busy_states == [True]
        assert not busy_target.isEnabled()

        owner.deleteLater()
        qtbot.waitUntil(lambda: sip.isdeleted(owner), timeout=1_000)
    qtbot.waitUntil(lambda: registry.active_count(owner) == 0, timeout=3_000)
    qtbot.waitUntil(busy_target.isEnabled, timeout=1_000)

    assert results == []
    assert errors == []
    assert registry.active_count(owner) == 0
    assert busy_target.busy_states == [True, False]
    assert uncaught == []
