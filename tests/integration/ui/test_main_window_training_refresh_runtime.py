"""Low-mock runtime coverage for terminal training UI publication."""

from __future__ import annotations

import sys
from copy import copy
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread, get_ident
from typing import Any, cast

import mne
import numpy as np
import pytest
import torch
import torchinfo
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QDialogButtonBox, QWidget
from pytestqt.exceptions import TimeoutError as QtWaitTimeoutError

from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    ChangedState,
    ClearTrainingHistoryCommand,
    CommandResult,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    EvaluateCommand,
    PreprocessCommand,
    PreprocessOperation,
    PreviewInterpretationCommand,
    QueryStateCommand,
    ResetPreprocessCommand,
    SaliencyCommand,
    SaveDatasetSplitCommand,
    ScanSourceCommand,
    TrainCommand,
    ValidateInterpretationCommand,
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
from XBrainLab.backend.application.saliency_policy import (
    selected_saliency_methods_from_params,
)
from XBrainLab.backend.application.training_recommendation import (
    TrainingSettingProvenance,
)
from XBrainLab.backend.saliency_methods import all_saliency_methods
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.training_plan import TrainingPlanHolder
from XBrainLab.backend.training_state_contract import (
    PostTrainingSaliencyPhase,
    TrainingLifecycleEvent,
    TrainingOutcomeState,
    TrainingStateToken,
    TrainingTerminalOutcome,
)
from XBrainLab.ui.application_capabilities import get_application_view_publication
from XBrainLab.ui.async_command_runner import (
    AsyncCommandRegistry,
    QtApplicationCommandRunner,
    application_command_registry,
)
from XBrainLab.ui.dialogs.training import TrainingSettingDialog
from XBrainLab.ui.dialogs.visualization import SaliencySettingDialog
from XBrainLab.ui.main_window import MainWindow


def _write_synthetic_raw_fif(tmp_path: Path) -> Path:
    """Write the canonical deterministic four-channel, twelve-event fixture."""
    sfreq = 128
    n_channels = 4
    duration = 26
    ch_names = [f"EEG{i}" for i in range(n_channels)]
    info = mne.create_info(ch_names=ch_names, sfreq=sfreq, ch_types="eeg")
    data = np.random.default_rng(42).normal(
        size=(n_channels, sfreq * duration),
    )
    raw = mne.io.RawArray(data, info)
    events = np.array(
        [
            [second * sfreq, 0, 1 if index % 2 == 0 else 2]
            for index, second in enumerate(range(1, 25, 2))
        ],
    )
    raw.set_annotations(
        mne.annotations_from_events(
            events,
            sfreq=sfreq,
            event_desc={1: "left", 2: "right"},
        )
    )

    path = tmp_path / "synthetic_raw.fif"
    raw.save(path, overwrite=True)
    return path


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
    fif_path = _write_synthetic_raw_fif(tmp_path)
    commands = (
        ScanSourceCommand(source_path=str(fif_path), source_hint="file"),
        PreviewInterpretationCommand(
            choices={
                "selected_eeg_files": [str(fif_path)],
                "label_carrier": "embedded_events",
                "class_map": {"left": "left", "right": "right"},
                "internal_event_selection": {
                    "label_event_codes": ["left", "right"],
                    "class_map": {"left": "left", "right": "right"},
                },
            },
        ),
        ValidateInterpretationCommand(),
        ApplyInterpretationCommand(confirmed=True),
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
    window = MainWindow(study)
    qtbot.addWidget(window)
    runtime_lifecycle(window, service)
    window.show()
    ready = []
    window.switch_page(2, on_ready=ready.append)
    qtbot.waitUntil(lambda: bool(ready), timeout=5000)

    def expect(message):
        def check():
            assert window.statusBar().currentMessage() == message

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
        cancel_buttons = cancelled.findChild(QDialogButtonBox)
        cancel_buttons.button(QDialogButtonBox.StandardButton.Cancel).click()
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
        buttons = dialog.findChild(QDialogButtonBox)
        assert buttons is not None
        buttons.button(QDialogButtonBox.StandardButton.Ok).click()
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
    qtbot, tmp_path, monkeypatch, runtime_lifecycle, preview_overrides
):
    """The ordinary settings entry must carry its accepted backend preview."""
    study, service = _prepare_training_runtime(tmp_path)
    window = MainWindow(study)
    qtbot.addWidget(window)
    runtime_lifecycle(window, service)
    window.show()
    ready = []
    window.switch_page(2, on_ready=ready.append)
    qtbot.waitUntil(lambda: bool(ready), timeout=5000)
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
        return dialog.result()

    monkeypatch.setattr(service.training_resource_preview, "_estimate", estimate)
    monkeypatch.setattr(TrainingSettingDialog, "exec", accept_adjustment)
    outcome = window.training_panel.sidebar.training_setting()
    assert outcome.status.value == "completed", outcome
    assert accepted_batches == [1]
    saved_holder = service.training_runtime.resource_context().model_holder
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
) -> None:
    """A saved split remains editable until training actually starts.

    This drives both modal steps and their real asynchronous preview through the
    Training sidebar.  It deliberately includes a Step 2 Back path because a
    cancelled preview must not poison a later reopen.
    """
    from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import (
        DataSplittingDialog,
    )
    from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
        PREVIEW_STATUS_SUCCEEDED,
        DataSplittingPreviewDialog,
    )

    study, service = _prepare_epoch_runtime(tmp_path)
    window = cast(Any, MainWindow(study))
    qtbot.addWidget(window)
    window.resize(1220, 820)
    window.show()
    qtbot.waitExposed(window)
    ready_panels: list[object] = []
    window.switch_page(2, on_ready=ready_panels.append)
    qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=5_000)
    sidebar = window.training_panel.sidebar

    def _drive_split(
        *,
        action: str,
        edit_value: str | None = None,
        screenshot_dir: Path | None = None,
    ) -> dict[str, object]:
        phase = "open-step-one"
        changed_entry = False
        screenshot_written = False
        observed: dict[str, object] = {}
        deadline = 0

        def _visible_dialog(dialog_type):
            return next(
                (
                    widget
                    for widget in QApplication.allWidgets()
                    if isinstance(widget, dialog_type) and widget.isVisible()
                ),
                None,
            )

        def _advance() -> None:
            nonlocal changed_entry, deadline, phase, screenshot_written
            deadline += 1
            if deadline > 800:
                raise AssertionError(f"Timed out driving split dialog at {phase}.")
            step_one = _visible_dialog(DataSplittingDialog)
            step_two = _visible_dialog(DataSplittingPreviewDialog)
            if phase == "open-step-one" and step_one is not None:
                assert (
                    step_one.btn_confirm is not None
                    and step_one.btn_confirm.isEnabled()
                )
                observed["step_one"] = (
                    step_one.train_type_combo.currentText(),
                    step_one.cv_check.isChecked(),
                    step_one.val_combo.currentText(),
                    step_one.test_combo.currentText(),
                )
                if screenshot_dir is not None:
                    assert step_one.grab().save(
                        str(screenshot_dir / "split-reopened-step1.png")
                    )
                phase = "wait-step-two"
                # ``confirm`` opens the second modal synchronously. Queue its
                # driver before entering that nested Qt event loop.
                QTimer.singleShot(10, _advance)
                step_one.btn_confirm.click()
                return
            elif phase == "wait-step-two" and step_two is not None:
                phase = "wait-preview"
            elif (
                phase == "wait-preview"
                and step_two is not None
                and step_two._preview_status == PREVIEW_STATUS_SUCCEEDED
                and step_two.btn_confirm is not None
                and step_two.btn_confirm.isEnabled()
            ):
                assert step_two.test_widgets
                observed.setdefault(
                    "step_two",
                    (
                        step_two.test_widgets[0][0].currentText(),
                        step_two.test_widgets[0][1].text(),
                    ),
                )
                if screenshot_dir is not None and not screenshot_written:
                    assert step_two.grab().save(
                        str(screenshot_dir / "split-reopened-step2.png")
                    )
                    screenshot_written = True
                if action == "back":
                    assert step_two.btn_back is not None
                    phase = "close-step-one"
                    QTimer.singleShot(10, _advance)
                    step_two.btn_back.click()
                    return
                elif action == "save":
                    phase = "complete"
                    step_two.btn_confirm.click()
                elif action == "edit-save" and not changed_entry:
                    assert edit_value is not None
                    changed_entry = True
                    step_two.test_widgets[0][1].setText(edit_value)
                elif action == "edit-save":
                    phase = "complete"
                    step_two.btn_confirm.click()
                else:  # pragma: no cover - test driver misuse
                    raise AssertionError(f"Unexpected split action: {action}")
            elif phase == "close-step-one" and step_one is not None:
                phase = "complete"
                step_one.reject()
            if phase != "complete":
                QTimer.singleShot(10, _advance)

        QTimer.singleShot(0, _advance)
        outcome = sidebar.split_data()
        if action == "back":
            assert outcome.status.value == "cancelled"
        else:
            assert outcome.status.value == "accepted"
        return observed

    try:
        _drive_split(action="back")
        _drive_split(action="edit-save", edit_value="0.25")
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
        reopened_then_cancelled = _drive_split(action="back")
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
            action="edit-save",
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
    finally:
        if not sip.isdeleted(window):
            window.close()
        service.wait_for_background_tasks(timeout=10.0)
        service.close()


@pytest.mark.parametrize("entrypoint", ["gui", "assistant"])
def test_first_split_save_after_cancelling_training_recommendation(
    qtbot,
    tmp_path: Path,
    allow_real_modals,
    entrypoint: str,
) -> None:
    """Reading draft recommendations must not stale the next real split receipt."""
    from PyQt6.QtWidgets import QMessageBox

    from XBrainLab.llm.agent.ui_handoff import (
        WorkflowUiHandoffRequest,
        WorkflowUiHandoffResolutionStatus,
    )
    from XBrainLab.ui.components.workflow_ui_handoff_host import WorkflowUiHandoffHost
    from XBrainLab.ui.dialogs.dataset.data_splitting_dialog import DataSplittingDialog
    from XBrainLab.ui.dialogs.dataset.data_splitting_preview_dialog import (
        DataSplittingPreviewDialog,
    )

    study, service = _prepare_epoch_runtime(tmp_path)
    window = cast(Any, MainWindow(study))
    qtbot.addWidget(window)
    window.show()
    ready_panels: list[object] = []
    window.switch_page(2, on_ready=ready_panels.append)
    qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=10_000)
    sidebar = window.training_panel.sidebar
    alerts: list[str] = []
    driver_errors: list[Exception] = []
    observed: list[str] = []
    phase = "cancel-settings"
    attempts = 0

    def advance() -> None:
        nonlocal phase, attempts
        attempts += 1
        dialog = QApplication.activeModalWidget()
        try:
            assert attempts <= 1_000, f"Modal driver timed out at {phase}."
            if phase == "cancel-settings" and isinstance(dialog, TrainingSettingDialog):
                buttons = dialog.findChild(QDialogButtonBox)
                assert buttons is not None
                observed.append("settings-cancelled")
                phase = "settings-closed"
                buttons.button(QDialogButtonBox.StandardButton.Cancel).click()
                return
            if phase == "split-step-one" and isinstance(dialog, DataSplittingDialog):
                assert dialog.btn_confirm is not None and dialog.btn_confirm.isEnabled()
                observed.append("split-opened")
                phase = "split-preview"
                QTimer.singleShot(10, advance)
                dialog.btn_confirm.click()
                return
            if (
                phase == "split-preview"
                and isinstance(dialog, DataSplittingPreviewDialog)
                and dialog.btn_confirm is not None
                and dialog.btn_confirm.isEnabled()
            ):
                assert dialog.get_preview_receipt() is not None
                observed.append("preview-confirmed")
                phase = "split-closed"
                dialog.btn_confirm.click()
                return
        except Exception as exc:
            driver_errors.append(exc)
            phase = "failed"
            for widget in QApplication.topLevelWidgets():
                if (
                    isinstance(
                        widget,
                        (
                            TrainingSettingDialog,
                            DataSplittingDialog,
                            DataSplittingPreviewDialog,
                        ),
                    )
                    and widget.isVisible()
                ):
                    widget.reject()
            return
        QTimer.singleShot(10, advance)

    def acknowledge_error() -> None:
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, QMessageBox):
            alerts.append(dialog.text())
            dialog.accept()

    alert_timer = QTimer(window)
    alert_timer.timeout.connect(acknowledge_error)
    alert_timer.start(10)
    try:
        QTimer.singleShot(0, advance)
        cancelled = sidebar.training_setting()
        assert not driver_errors, driver_errors
        assert cancelled.status.value == "cancelled"
        assert observed == ["settings-cancelled"]

        # Do not refresh backend state here: that would hide the first-save bug.
        phase = "split-step-one"
        QTimer.singleShot(0, advance)
        terminal_resolutions = []
        if entrypoint == "assistant":
            host = WorkflowUiHandoffHost(window)
            initial = host.open(
                WorkflowUiHandoffRequest.for_decision(
                    "configure_dataset_split",
                    tool_name="configure_dataset_split",
                ),
                on_terminal=lambda result: terminal_resolutions.append(result) or True,
            )
            assert initial.status is WorkflowUiHandoffResolutionStatus.COMMAND_PENDING
            qtbot.waitUntil(lambda: bool(terminal_resolutions), timeout=15_000)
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
        assert not driver_errors, driver_errors
        assert not alerts, alerts
        assert observed == ["settings-cancelled", "split-opened", "preview-confirmed"]
        state = service.get_view_publication().state
        assert state.dataset.split_spec_saved
        assert state.dataset.split_preview_summary["dataset_count"] > 0
        assert not state.dataset.split_materialized
        assert not state.training.has_training_option
        assert window.grab().save(str(tmp_path / f"first-split-{entrypoint}-saved.png"))
    finally:
        alert_timer.stop()
        if not sip.isdeleted(window):
            window.close()
        service.wait_for_background_tasks(timeout=10.0)
        service.close()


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


def _open_runtime_panels(
    qtbot,
    study: Study,
    service: Any,
    own_runtime: Any,
) -> Any:
    window = cast(Any, MainWindow(study))
    qtbot.addWidget(window)
    own_runtime(window, service)
    window.resize(1220, 820)
    window.show()
    qtbot.waitExposed(window)

    for page_index in (2, 3, 4, 2):
        ready_panels = []
        window.switch_page(page_index, on_ready=ready_panels.append)
        qtbot.waitUntil(
            lambda panels=ready_panels: len(panels) == 1,
            timeout=5_000,
        )

    assert window.training_panel.sidebar.btn_start.isEnabled()
    assert window.evaluation_panel._application_generation is not None
    qtbot.waitUntil(
        lambda: (
            window.visualization_panel.last_application_query is not None
            and window.visualization_panel.last_saliency_query is not None
        ),
        timeout=5_000,
    )
    return window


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
    from time import monotonic

    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    from scripts.dev.chatpanel_training_fixture import write_training_ready_raw_fif
    from tests.integration.ui.data_import_wizard_harness import (
        SuggestedLabelWizardDriver,
        replace_line_edit_text,
    )
    from tests.integration.ui.modal_helpers import visible_modal_dialog
    from tests.integration.ui.test_saliency_compute_entrypoints import (
        _wait_for_visible_finite_saliency,
    )
    from XBrainLab.backend.training.record import EvalRecord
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
    from XBrainLab.ui.dialogs.training.model_selection_dialog import (
        ModelSelectionDialog,
    )
    from XBrainLab.ui.dialogs.visualization.montage_picker_dialog import (
        PickMontageDialog,
    )

    record_property("qt_platform", QApplication.platformName())
    sources = [write_training_ready_raw_fif(tmp_path / "subject-1_raw.fif")]
    template = mne.io.read_raw_fif(sources[0], preload=True, verbose=False)
    for subject in (2, 3):
        # Distinct recordings, not renamed byte-identical copies: the genuine
        # leakage guard intentionally recognizes the latter as one recording.
        raw = mne.io.RawArray(
            np.random.default_rng(43 + subject).normal(size=template.get_data().shape),
            template.info.copy(),
            verbose=False,
        )
        raw.set_annotations(template.annotations.copy())
        source = tmp_path / f"subject-{subject}_raw.fif"
        raw.save(source, overwrite=True, verbose=False)
        sources.append(source)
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
    window = cast(Any, MainWindow(study))
    qtbot.addWidget(window)
    runtime_lifecycle(window, service)
    window.resize(1280, 920)
    window.show()
    qtbot.waitExposed(window)

    wizard = SuggestedLabelWizardDriver(visible_modal_dialog)
    wizard_watchdog = QTimer(window)
    wizard_watchdog.setSingleShot(True)

    def expire_wizard() -> None:
        modal = visible_modal_dialog()
        wizard.errors.append(
            f"Wizard timed out at phase {wizard.phase}: {type(modal).__name__}"
        )
        wizard.stop()
        if modal is not None:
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
            publication = service._committed_view_publication()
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

    # One bounded driver handles the real nested modal event loops. Unexpected
    # warning/error dialogs fail the test instead of being silently accepted.
    pending: list[tuple[type, Any, Any]] = []
    visited: list[str] = []
    failures: list[str] = []
    deadline = monotonic() + 10
    timer = QTimer(window)

    def poll_dialogs() -> None:
        nonlocal deadline
        dialog = visible_modal_dialog()
        try:
            assert not isinstance(dialog, ModalAlertDialog), (
                f"{dialog.windowTitle()}: {dialog.message_label.text()}"
            )
            assert not isinstance(dialog, QMessageBox), (
                f"{dialog.windowTitle()}: {dialog.text()}"
            )
            if pending:
                # The parent split dialog can remain active according to Qt
                # while its child preview is visibly open. Follow that exact
                # expected surface, as the existing two-step split test does.
                dialog = next(
                    (
                        widget
                        for widget in QApplication.allWidgets()
                        if isinstance(widget, pending[0][0]) and widget.isVisible()
                    ),
                    dialog,
                )
            if pending:
                assert monotonic() <= deadline, (
                    f"Modal timed out: {pending[0][0].__name__}; visible={type(dialog).__name__}; visited={visited}; preview={getattr(dialog, '_preview_status', None)!r}; error={getattr(dialog, '_preview_error', None)!r}"
                )
            if pending and isinstance(dialog, pending[0][0]) and pending[0][1](dialog):
                _, _, complete = pending.pop(0)
                deadline = monotonic() + 10
                visited.append(type(dialog).__name__)
                # A callback can open the next nested modal. Rearm before it
                # enters that loop, just like the existing split-dialog driver.
                timer.stop()
                timer.start(10)
                complete(dialog)
        except Exception as exc:
            failures.append(f"{type(exc).__name__}: {exc}")
            timer.stop()
            if dialog is not None:
                dialog.reject()

    def ok(dialog) -> None:
        button = dialog.findChild(QDialogButtonBox).button(
            QDialogButtonBox.StandardButton.Ok
        )
        assert button is not None and button.isEnabled()
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)

    def click(button) -> None:
        assert button.isEnabled()
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
        assert not failures, failures

    def open_page(index: int) -> None:
        click(window.nav_btns[index])
        qtbot.waitUntil(
            lambda: index in window._loaded_panel_indices
            and window.stack.currentIndex() == index,
            timeout=10_000,
        )

    timer.timeout.connect(poll_dialogs)
    timer.start(10)
    try:

        def select_channels(dialog) -> None:
            assert dialog.list_widget.count() == 4
            dialog.list_widget.item(3).setCheckState(Qt.CheckState.Unchecked)
            ok(dialog)

        pending.append((ChannelSelectionDialog, lambda _d: True, select_channels))
        click(window.dataset_panel.sidebar.chan_select_btn)
        qtbot.waitUntil(
            lambda: service.get_state().preprocessed.channel_names
            == ["C3", "C4", "Cz"],
            timeout=10_000,
        )

        def choose_montage(dialog) -> None:
            dialog.montage_combo.setCurrentText("standard_1020")
            assert dialog.apply_button.isEnabled()
            click(dialog.apply_button)

        pending.append((PickMontageDialog, lambda _d: True, choose_montage))
        click(window.dataset_panel.sidebar.electrode_layout_btn)
        qtbot.waitUntil(
            lambda: service.get_state().electrode_layout.positioned_channel_count == 3,
            timeout=10_000,
        )
        open_page(1)

        def resample(dialog) -> None:
            dialog.sfreq_spin.setValue(64)
            ok(dialog)

        pending.append((ResampleDialog, lambda _d: True, resample))
        click(window.preprocess_panel.sidebar.btn_resample)
        qtbot.waitUntil(
            lambda: all(
                raw.get_mne().info["sfreq"] == 64
                for raw in study.preprocessed_data_list
            ),
            timeout=10_000,
        )
        qtbot.waitUntil(
            lambda: window.preprocess_panel.sidebar.btn_epoch.isEnabled(),
            timeout=10_000,
        )

        def epoch(dialog) -> None:
            dialog.tmin_spin.setValue(0)
            dialog.tmax_spin.setValue(1.5)
            dialog.baseline_check.setChecked(False)
            if dialog.confirmation_check.isVisible():
                dialog.confirmation_check.setChecked(True)
            click(dialog.create_button)

        pending.append((EpochingDialog, lambda _d: True, epoch))
        click(window.preprocess_panel.sidebar.btn_epoch)
        qtbot.waitUntil(
            lambda: bool(failures) or service.get_state().preprocessed.is_epoched,
            timeout=10_000,
        )
        assert not failures, failures
        assert all(
            isinstance(raw.get_mne(), mne.BaseEpochs)
            for raw in study.preprocessed_data_list
        )
        assert sum(len(raw.get_mne()) for raw in study.preprocessed_data_list) == 36
        open_page(2)
        sidebar = window.training_panel.sidebar

        def split_strategy(dialog) -> None:
            dialog.train_type_combo.setCurrentText("Full Data")
            dialog.test_combo.setCurrentText("By Subject")
            dialog.val_combo.setCurrentText("Disable")
            dialog.cv_check.setChecked(True)
            click(dialog.btn_confirm)

        def split_preview(dialog) -> None:
            combo, entry = dialog.test_widgets[0][:2]
            assert combo.currentText() == "K Fold"
            entry.setText("3")
            # Editing the real field invalidates the prior preview. Wait for
            # the newly generated receipt before clicking Save.
            pending.insert(
                0,
                (
                    DataSplittingPreviewDialog,
                    preview_ready,
                    lambda d: click(d.btn_confirm),
                ),
            )

        def preview_ready(dialog) -> bool:
            assert dialog._preview_status != "failed", dialog._preview_error
            return (
                dialog._preview_status == PREVIEW_STATUS_SUCCEEDED
                and dialog.btn_confirm.isEnabled()
            )

        pending.extend(
            [
                (DataSplittingDialog, lambda _d: True, split_strategy),
                (
                    DataSplittingPreviewDialog,
                    lambda d: bool(d.test_widgets),
                    split_preview,
                ),
            ]
        )
        click(sidebar.btn_split)
        qtbot.waitUntil(
            lambda: service.get_state().dataset.split_spec_saved, timeout=10_000
        )
        specification = service.get_state().dataset.split_specification
        assert service.get_state().dataset.split_preview_summary["total_count"] == 3
        assert specification["test_splitters"][0] == {
            "split_type": "By Subject",
            "split_unit": "K Fold",
            "value": "3",
            "is_option": True,
        }

        def model(dialog) -> None:
            item = next(
                dialog.model_results.item(i)
                for i in range(dialog.model_results.count())
                if dialog.model_results.item(i).data(Qt.ItemDataRole.UserRole)
                == "braindecode.eegnet"
            )
            dialog.model_results.setCurrentItem(item)
            click(dialog.confirm_btn)

        pending.append(
            (ModelSelectionDialog, lambda d: not d._provider_check_pending, model)
        )
        click(sidebar.btn_model)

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
            click(dialog.out_btn)
            assert (dialog.epoch_entry.text(), dialog.bs_entry.text()) == ("1", "2")
            ok(dialog)

        pending.extend(
            [
                (TrainingSettingDialog, lambda _d: True, settings),
            ]
        )
        click(sidebar.btn_setting)
        qtbot.waitUntil(
            lambda: bool(failures) or sidebar.btn_start.isEnabled(), timeout=10_000
        )
        assert not failures, failures
        options = service.get_state().training.training_option
        assert options["epoch"] == 1
        assert options["batch_size"] == 2
        assert options["device"] == "cpu"
        click(sidebar.btn_start)
        qtbot.waitUntil(
            lambda: bool(failures)
            or service.get_state().training.terminal_outcome.is_terminal,
            timeout=60_000,
        )
        assert not failures, failures
        state = service.get_state().training
        assert state.terminal_outcome.state is TrainingOutcomeState.COMPLETED
        assert state.finished_run_count == 3
        plans = service.training_runtime.training_plan_holders()
        assert len(plans) == 3
        saved = [EvalRecord.load(plan.get_plans()[0].target_path) for plan in plans]
        assert all(
            record is not None and np.isfinite(record.output).all() for record in saved
        )
        open_page(3)
        evaluation = window.evaluation_panel
        qtbot.waitUntil(
            lambda: evaluation._evaluation_render is not None
            and evaluation.evaluation_background_work_idle(),
            timeout=10_000,
        )
        np.testing.assert_array_equal(
            evaluation._evaluation_render.data.labels, saved[0].label
        )
        np.testing.assert_array_equal(
            evaluation._evaluation_render.data.outputs, saved[0].output
        )
        assert evaluation.matrix_widget.fig.axes[0].images
        open_page(4)
        panel = window.visualization_panel
        panel.tabs.setCurrentWidget(panel.tab_map)
        qtbot.waitUntil(lambda: panel.compute_saliency_btn.isEnabled(), timeout=10_000)
        click(panel.compute_saliency_btn)
        _wait_for_visible_finite_saliency(qtbot, panel)
        selection = evaluation._evaluation_render.request.selection
        open_page(3)
        qtbot.waitUntil(
            lambda: evaluation.evaluation_background_work_idle(), timeout=10_000
        )
        assert evaluation._evaluation_render.request.selection == selection
        np.testing.assert_array_equal(
            evaluation._evaluation_render.data.outputs, saved[0].output
        )
        open_page(4)
        _wait_for_visible_finite_saliency(qtbot, panel)
        assert not pending and not failures, (pending, failures)
        assert visited.count("DataSplittingPreviewDialog") == 2
        assert {
            "ChannelSelectionDialog",
            "PickMontageDialog",
            "EpochingDialog",
            "TrainingSettingDialog",
        } <= set(visited)
    finally:
        timer.stop()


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


def _terminal_ui_has_refreshed(
    window: Any,
    *,
    initial_evaluation_query: object,
    initial_visualization_query: object,
    initial_saliency_query: object,
) -> bool:
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    return bool(
        training.history_table.rowCount() == 1
        and training.history_table.item(0, 3) is not None
        and evaluation._application_generation != initial_evaluation_query
        and visualization.last_application_query is not initial_visualization_query
        and visualization.last_saliency_query is not initial_saliency_query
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


def _install_panel_update_probes(monkeypatch, window: Any) -> dict[str, int]:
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
            **kwargs,
        ):
            counts[_name] += 1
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


@pytest.mark.parametrize("select_run", [False, True], ids=["plan", "run"])
@pytest.mark.parametrize("replace_training", [False, True], ids=["other-fold", "clear"])
def test_completed_model_summary_tracks_selected_result_during_training(
    tmp_path: Path,
    monkeypatch,
    select_run,
    replace_training,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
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
        assert service.execute(TrainCommand(interactive=False, confirmed=True)).ok
        plan_identity = EvaluationPlanIdentity(plan_index=0)
        command = EvaluateCommand(
            summary_identity=EvaluationSummaryIdentity(
                plan=plan_identity,
                run=EvaluationRunIdentity(plan=plan_identity, run_index=0)
                if select_run
                else None,
            )
        )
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
            holders = study.training_manager.trainer.get_training_plan_holders()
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
        service.wait_for_background_tasks(timeout=10.0)
        service.close()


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
    tmp_path: Path,
    monkeypatch,
    changed_target: str,
    select_run: bool,
) -> None:
    """A changed target cannot publish old model text, even without a new trainer."""
    study, service = _prepare_training_runtime(tmp_path)
    try:
        assert service.execute(TrainCommand(interactive=False, confirmed=True)).ok
        trainer = study.training_manager.trainer
        assert trainer is not None
        holder = trainer.get_training_plan_holders()[0]
        run = holder.get_plans()[0]
        plan_identity = EvaluationPlanIdentity(plan_index=0)
        command = EvaluateCommand(
            summary_identity=EvaluationSummaryIdentity(
                plan=plan_identity,
                run=EvaluationRunIdentity(plan=plan_identity, run_index=0)
                if select_run
                else None,
            )
        )
        inspect_model = service.analysis.build_prepared_model_summary
        inspections = []

        def inspect_then_replace(preparation):
            summary = inspect_model(preparation)
            assert summary.status == "ready"
            inspections.append(summary)
            # Inject one same-trainer target substitution at the unlocked
            # inspection seam. Actual command admission and revalidation run.
            if changed_target == "plan":
                target_patch.setattr(trainer, "training_plan_holders", [copy(holder)])
            elif changed_target == "run":
                target_patch.setattr(holder, "train_record_list", [copy(run)])
            elif changed_target == "dataset":
                target = run if select_run else holder
                target_patch.setattr(target, "dataset", copy(target.dataset))
            elif changed_target == "model":
                target_patch.setattr(run, "model", copy(run.model))
            elif changed_target == "model_holder":
                target_patch.setattr(holder, "model_holder", copy(holder.model_holder))
            else:
                target_patch.setattr(run, "model", None)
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
    finally:
        service.wait_for_background_tasks(timeout=10.0)
        service.close()


def test_active_saliency_protects_formal_pipeline_and_current_training_inputs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    started = Event()
    release = Event()
    compute = TrainingPlanHolder.compute_saliency_update

    def held_compute(holder, plan, **kwargs):
        started.set()
        assert release.wait(timeout=20.0)
        return compute(holder, plan, **kwargs)

    try:
        trained = service.execute(TrainCommand(interactive=False, confirmed=True))
        assert trained.ok, trained.message
        holder = study.training_manager.trainer.get_training_plan_holders()[0]
        record = holder.get_plans()[0]
        epoch_data = holder.dataset.get_epoch_data()
        original_data = epoch_data.data.copy()
        original_mask = holder.dataset.test_mask.copy()
        original_model = holder.model_holder
        original_option = holder.option
        evaluation_split = record.get_saliency_eval_record().evaluation_split
        producer = holder.build_saliency_producer_identity(
            record, evaluation_split=evaluation_split
        )
        monkeypatch.setattr(TrainingPlanHolder, "compute_saliency_update", held_compute)
        scheduled = service.execute(
            SaliencyCommand(method="Gradient", params={"profile": "recommended"})
        )
        assert scheduled.ok, scheduled.message
        assert started.wait(timeout=5.0)
        assert service.training_runtime.wait_for_saliency_delivery(timeout=5.0)
        assert service.execute(QueryStateCommand()).ok
        # These commands configure future runs; retained finished records keep
        # their original model/options/split while the active job reads them.
        configuration_commands = (
            ConfigureTrainingCommand(model_name="EEGNet", model_params={"f1": 4}),
            ConfigureTrainingCommand(
                epoch=2, batch_size=3, learning_rate=0.002, device="cpu"
            ),
            SaveDatasetSplitCommand(test_ratio=0.3, val_ratio=0.2),
        )
        for command in configuration_commands:
            configured = service.execute(command)
            assert configured.ok, configured.message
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
        assert (
            record.get_saliency_eval_record().saliency_context.producer_identity
            == producer
        )
        methods = {
            method.method: method.complete
            for coverage in published.state.visualization.saliency_coverage
            for method in coverage.methods
        }
        assert methods["Gradient"] is True
        assert methods["Gradient * Input"] is True
    finally:
        release.set()
        service.wait_for_background_tasks(timeout=10.0)
        service.close()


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
    window.switch_page(4)
    panel = window.visualization_panel
    qtbot.waitUntil(
        lambda: panel.compute_saliency_btn.isVisible()
        and panel.compute_saliency_btn.isEnabled(),
        timeout=10_000,
    )
    failures = []
    finish_failure = panel._finish_saliency_compute_failure

    def record_failure(**kwargs):
        failures.append(kwargs["message"])
        return finish_failure(**kwargs)

    monkeypatch.setattr(panel, "_finish_saliency_compute_failure", record_failure)
    held = Event()
    release = Event()
    fail_compute = Event()
    fail_render = Event()
    original_compute = TrainingPlanHolder.compute_saliency_update

    def controlled_compute(holder, plan, **kwargs):
        held.set()
        assert release.wait(timeout=15.0)
        if fail_compute.is_set():
            raise RuntimeError("test attribution failure")
        return original_compute(holder, plan, **kwargs)

    monkeypatch.setattr(
        TrainingPlanHolder, "compute_saliency_update", controlled_compute
    )
    render_figure = panel.tab_map._render_figure_async

    def controlled_render(render_fn, **kwargs):
        if fail_render.is_set():
            fail_render.clear()

            def render_fn():
                raise RuntimeError("test canvas failure")

        return render_figure(render_fn, **kwargs)

    monkeypatch.setattr(panel.tab_map, "_render_figure_async", controlled_render)
    expected_results = {"Gradient", "Gradient * Input"}
    selected_run = panel.run_combo.currentData()
    settings_sequence = (
        (None, None, None),
        ("SmoothGrad", 2, 0.1),
        ("SmoothGrad_Squared", 2, 0.1),
        ("VarGrad", 2, 0.1),
        ("SmoothGrad", 3, 0.2),
    )
    for method, nt_samples, stdevs in settings_sequence:
        interruption_case = method == "SmoothGrad" and nt_samples == 2
        if method is not None:

            def accept_settings(
                method=method,
                nt_samples=nt_samples,
                stdevs=stdevs,
            ):
                dialog = QApplication.activeModalWidget()
                assert isinstance(dialog, SaliencySettingDialog)
                for name, checkbox in dialog.method_checks.items():
                    checkbox.setChecked(name == method)
                dialog.param_editors[method]["nt_samples"].setValue(nt_samples)
                dialog.param_editors[method]["stdevs"].setValue(stdevs)
                qtbot.mouseClick(
                    dialog.button_box.button(QDialogButtonBox.StandardButton.Ok),
                    Qt.MouseButton.LeftButton,
                )

            QTimer.singleShot(0, accept_settings)
            panel.sidebar.set_saliency()
            assert panel.compute_saliency_btn.text() == "Recompute Saliency"
            assert {
                panel.method_combo.itemText(i)
                for i in range(panel.method_combo.count())
            } == expected_results
            staged = dict(panel._pending_saliency_params)

            def cancel_settings(method=method, nt_samples=nt_samples):
                dialog = QApplication.activeModalWidget()
                assert isinstance(dialog, SaliencySettingDialog)
                try:
                    assert dialog.method_checks[method].isChecked()
                    assert (
                        dialog.param_editors[method]["nt_samples"].value() == nt_samples
                    )
                finally:
                    dialog.reject()

            QTimer.singleShot(0, cancel_settings)
            panel.sidebar.set_saliency()
            assert panel._pending_saliency_params == staged
            panel.on_update()
            assert panel.saliency_action_bar.isVisible()
            if interruption is None and interruption_case:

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
                assert panel.grab().save(str(tmp_path / "saliency-settings-staged.png"))
            expected_results.add(method)
        previous_generation = (
            study.training_manager.get_post_training_saliency_status().generation
        )
        held.clear()
        release.clear()
        try:
            qtbot.mouseClick(panel.compute_saliency_btn, Qt.MouseButton.LeftButton)
            qtbot.waitUntil(held.is_set, timeout=10_000)
            assert not panel.compute_saliency_btn.isEnabled()
            expected_job_methods = (
                {"Gradient", "Gradient * Input"} if method is None else {method}
            )
            running_status = study.training_manager.get_post_training_saliency_status()
            assert set(running_status.methods) == expected_job_methods
            progress_detail = panel.saliency_action_detail.text()
            expected_progress = (
                "Computing "
                + ", ".join(
                    selected_method
                    for selected_method in all_saliency_methods
                    if selected_method in expected_job_methods
                )
                + " in the background."
            )
            assert progress_detail == expected_progress
            if interruption is None and interruption_case:
                qtbot.waitUntil(assert_action_text_fits, timeout=2_000)
                assert panel.grab().save(
                    str(tmp_path / "saliency-settings-computing.png")
                )
            if interruption_case and interruption:
                if interruption == "failure":
                    fail_compute.set()
                elif interruption == "cancel":
                    qtbot.mouseClick(
                        panel.cancel_saliency_btn, Qt.MouseButton.LeftButton
                    )
                else:
                    fail_render.set()
        finally:
            release.set()

        if interruption_case and interruption == "render_failure":
            qtbot.waitUntil(
                lambda: not panel._saliency_compute_in_progress
                and "could not be rendered" in panel.tab_map.error_label.text(),
                timeout=10_000,
            )
            assert not failures, failures
            assert "could not be rendered" in panel.tab_map.error_label.text()
            records = tuple(
                record.get_saliency_eval_record()
                for holder in study.training_manager.trainer.get_training_plan_holders()
                for record in holder.get_plans()
            )
            panel.on_update()
            assert records == tuple(
                record.get_saliency_eval_record()
                for holder in study.training_manager.trainer.get_training_plan_holders()
                for record in holder.get_plans()
            )
        elif interruption_case and interruption:
            qtbot.waitUntil(
                lambda: not panel._saliency_compute_in_progress, timeout=10_000
            )
            assert panel._pending_saliency_params["methods"] == [method]
            assert panel.saliency_action_bar.isVisible()
            assert {
                panel.method_combo.itemText(i)
                for i in range(panel.method_combo.count())
            } == expected_results - {method}
            assert bool(failures) == (interruption == "failure")
            failures.clear()
            fail_compute.clear()
            held.clear()
            release.clear()
            try:
                qtbot.mouseClick(panel.compute_saliency_btn, Qt.MouseButton.LeftButton)
                qtbot.waitUntil(held.is_set, timeout=10_000)
            finally:
                release.set()

        expected_job_methods = (
            {"Gradient", "Gradient * Input"} if method is None else {method}
        )

        def assert_current_result(
            previous_generation=previous_generation,
            expected_job_methods=expected_job_methods,
        ):
            assert not failures, failures
            status = study.training_manager.get_post_training_saliency_status()
            assert status.generation > previous_generation
            assert status.phase is PostTrainingSaliencyPhase.SUCCEEDED
            assert set(status.methods) == expected_job_methods
            assert {
                panel.method_combo.itemText(i)
                for i in range(panel.method_combo.count())
            } == expected_results
            assert panel.tab_map.property("renderStatus") == "completed"
            assert not panel._saliency_compute_in_progress
            assert not panel.saliency_action_bar.isVisible()

        qtbot.waitUntil(assert_current_result, timeout=20_000)
        assert panel.method_combo.currentText() == "Gradient"
        assert panel.run_combo.currentData() == selected_run
        if interruption is None and interruption_case:
            # Gradient remains the displayed retained result, but a later
            # Recompute action must still derive compute intent from the
            # applied SmoothGrad settings.
            assert panel.pending_saliency_params is None
            assert panel._saliency_compute_method_name() == "SmoothGrad"
            assert selected_saliency_methods_from_params(
                panel._effective_saliency_params()
            ) == {"SmoothGrad"}
            repeated_generation = (
                study.training_manager.get_post_training_saliency_status().generation
            )
            held.clear()
            release.clear()
            try:
                outcome = panel.compute_saliency()
                assert outcome.status.value == "accepted"
                qtbot.waitUntil(held.is_set, timeout=10_000)
                running_status = (
                    study.training_manager.get_post_training_saliency_status()
                )
                assert set(running_status.methods) == {"SmoothGrad"}
                assert "SmoothGrad" in panel.saliency_action_detail.text()
                assert "Gradient * Input" not in panel.saliency_action_detail.text()
            finally:
                release.set()

            def assert_recomputed_applied_settings(
                repeated_generation=repeated_generation,
            ):
                status = study.training_manager.get_post_training_saliency_status()
                assert status.generation > repeated_generation
                assert status.phase is PostTrainingSaliencyPhase.SUCCEEDED
                assert set(status.methods) == {"SmoothGrad"}
                assert {
                    panel.method_combo.itemText(i)
                    for i in range(panel.method_combo.count())
                } == expected_results
                assert panel.tab_map.property("renderStatus") == "completed"
                assert not panel._saliency_compute_in_progress

            qtbot.waitUntil(assert_recomputed_applied_settings, timeout=20_000)
            assert panel.grab().save(
                str(tmp_path / "saliency-smoothgrad-recompute.png")
            )
        assert panel.grab().save(str(tmp_path / f"saliency-{method or 'baseline'}.png"))


def test_training_refreshes_metrics_before_explicit_saliency_click(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    initial_evaluation_query = evaluation._application_generation
    initial_visualization_query = visualization.last_application_query
    initial_saliency_query = visualization.last_saliency_query
    initial_publication = visualization._application_view_publication
    assert initial_publication is not None
    terminal_publications = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_publications.append,
    )
    analysis_publications = []
    service.training.subscribe(
        "training_analysis_published",
        analysis_publications.append,
    )
    saliency_started = Event()
    release_saliency = Event()
    compute_saliency_update = TrainingPlanHolder.compute_saliency_update

    def compute_after_terminal_publication(
        holder,
        plan,
        *,
        should_cancel=None,
        epoch_data_fingerprints=None,
    ):
        saliency_started.set()
        assert release_saliency.wait(timeout=30.0)
        return compute_saliency_update(
            holder,
            plan,
            should_cancel=should_cancel,
            epoch_data_fingerprints=epoch_data_fingerprints,
        )

    monkeypatch.setattr(
        TrainingPlanHolder,
        "compute_saliency_update",
        compute_after_terminal_publication,
    )

    qtbot.mouseClick(training.sidebar.btn_start, Qt.MouseButton.LeftButton)

    def training_terminal_rendered() -> bool:
        status_item = training.history_table.item(0, 3)
        return bool(
            status_item is not None
            and status_item.text() == "Completed"
            and training.sidebar.btn_start.isEnabled()
            and not training.sidebar.btn_stop.isEnabled()
            and "All training jobs finished." in training.log_text.toPlainText()
            and application_command_registry().active_count(training.sidebar) == 0
        )

    qtbot.waitUntil(training_terminal_rendered, timeout=15_000)
    assert saliency_started.is_set() is False
    assert analysis_publications == []
    qtbot.waitUntil(
        lambda: _analysis_panels_show_training_state(
            window,
            TrainingOutcomeState.COMPLETED,
        ),
        timeout=10_000,
    )
    _deliver_pending_qt_events()
    metric_publication = visualization._application_view_publication
    assert metric_publication is not None
    assert metric_publication.state.visualization.post_training_saliency.phase is (
        PostTrainingSaliencyPhase.IDLE
    )
    metric_coverage = _cached_gradient_coverage(window)
    assert metric_coverage is not None
    assert metric_coverage.complete is False

    ready_panels = []
    window.switch_page(4, on_ready=ready_panels.append)
    qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=5_000)
    assert ready_panels[0] is visualization
    qtbot.waitUntil(
        lambda: visualization.compute_saliency_btn.isVisible()
        and visualization.compute_saliency_btn.isEnabled()
        and visualization.compute_saliency_btn.text() == "Compute Saliency",
        timeout=5_000,
    )
    selected_run = visualization.run_combo.currentData()
    render_commit_states = []
    admit_render = visualization._admit_native_render_commit

    def observe_render_commit(*args):
        render_commit_states.append(
            (
                visualization.saliency_action_bar.isVisible(),
                visualization.compute_saliency_btn.isEnabled(),
            )
        )
        return admit_render(*args)

    monkeypatch.setattr(
        visualization, "_admit_native_render_commit", observe_render_commit
    )

    terminal_evaluation_query = evaluation._application_generation
    terminal_visualization_query = visualization.last_application_query
    analysis_update_counts = _install_panel_update_probes(monkeypatch, window)
    evaluation_rendered_saliency_phases: list[PostTrainingSaliencyPhase] = []
    counted_evaluation_update = evaluation.update_panel

    def record_evaluation_saliency_phase(*args, **kwargs):
        publication = evaluation._application_view_publication
        if publication is not None:
            evaluation_rendered_saliency_phases.append(
                publication.state.visualization.post_training_saliency.phase
            )
        return counted_evaluation_update(*args, **kwargs)

    monkeypatch.setattr(
        evaluation,
        "update_panel",
        record_evaluation_saliency_phase,
    )
    visualization_rendered_saliency_phases: list[PostTrainingSaliencyPhase] = []
    counted_visualization_update = visualization.update_panel

    def record_visualization_saliency_phase(*args, **kwargs):
        publication = visualization._application_view_publication
        if publication is not None:
            visualization_rendered_saliency_phases.append(
                publication.state.visualization.post_training_saliency.phase
            )
        return counted_visualization_update(*args, **kwargs)

    monkeypatch.setattr(
        visualization,
        "update_panel",
        record_visualization_saliency_phase,
    )
    try:
        qtbot.mouseClick(
            visualization.compute_saliency_btn,
            Qt.MouseButton.LeftButton,
        )
        qtbot.waitUntil(saliency_started.is_set, timeout=10_000)
    finally:
        release_saliency.set()

    def assert_terminal_ui() -> None:
        assert _terminal_ui_has_refreshed(
            window,
            initial_evaluation_query=initial_evaluation_query,
            initial_visualization_query=initial_visualization_query,
            initial_saliency_query=initial_saliency_query,
        )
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

    history = training.history_table
    assert history.item(0, 3).text() == "Completed"
    assert history.item(0, 4).text() == "1/1", (
        f"verified={training._has_verified_history_render}; "
        f"last_verified={training._last_verified_history_rows!r}"
    )
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()
    assert training.tab_acc.epochs == [1]
    assert training.tab_loss.epochs == [1]
    assert len(training.tab_acc.train_vals) == 1
    assert len(training.tab_loss.train_vals) == 1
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
    assert (
        sum(
            run.finished
            for plan in evaluation._evaluation_summary.plans
            for run in plan.runs
        )
        == 1
    )
    assert evaluation.model_combo.count() == 1
    assert evaluation.run_combo.currentText() == "Run 1"

    visualization_query = visualization.last_application_query
    assert visualization_query.diagnostics["trainer_count"] == 1
    assert visualization.plan_combo.currentText().startswith("Fold 1")
    assert visualization.run_combo.currentText() == "Run 1"
    terminal_publication = visualization._application_view_publication
    assert terminal_publication.generation > initial_publication.generation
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
    assert evaluation_rendered_saliency_phases == [
        PostTrainingSaliencyPhase.PENDING,
        PostTrainingSaliencyPhase.SUCCEEDED,
    ]
    assert analysis_update_counts["evaluation"] == 2
    # Visualization first dispatches its background summary then renders the
    # accepted coherent result. This remains one saliency publication.
    assert visualization_rendered_saliency_phases == [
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
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    saliency_started = Event()
    release_saliency = Event()
    saliency_published = Event()
    compute_saliency_update = TrainingPlanHolder.compute_saliency_update

    def compute_behind_barrier(
        holder,
        plan,
        *,
        should_cancel=None,
        epoch_data_fingerprints=None,
    ):
        saliency_started.set()
        assert release_saliency.wait(timeout=30.0)
        return compute_saliency_update(
            holder,
            plan,
            should_cancel=should_cancel,
            epoch_data_fingerprints=epoch_data_fingerprints,
        )

    monkeypatch.setattr(
        TrainingPlanHolder,
        "compute_saliency_update",
        compute_behind_barrier,
    )
    service.visualization.subscribe(
        "saliency_changed",
        saliency_published.set,
    )

    qtbot.mouseClick(training.sidebar.btn_start, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: (
            training.history_table.item(0, 3) is not None
            and training.history_table.item(0, 3).text() == "Completed"
            and _analysis_panels_show_training_state(
                window,
                TrainingOutcomeState.COMPLETED,
            )
            and application_command_registry().active_count(training.sidebar) == 0
        ),
        timeout=10_000,
    )
    assert saliency_started.is_set() is False
    _deliver_pending_qt_events()

    ready_panels = []
    window.switch_page(4, on_ready=ready_panels.append)
    qtbot.waitUntil(lambda: len(ready_panels) == 1, timeout=5_000)
    assert ready_panels[0] is visualization
    qtbot.waitUntil(
        lambda: visualization.compute_saliency_btn.isVisible()
        and visualization.compute_saliency_btn.isEnabled(),
        timeout=5_000,
    )
    qtbot.mouseClick(
        visualization.compute_saliency_btn,
        Qt.MouseButton.LeftButton,
    )
    qtbot.waitUntil(saliency_started.is_set, timeout=10_000)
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
    command_registry = AsyncCommandRegistry()
    command_results: list[CommandResult] = []
    command_errors: list[tuple[Any, ...]] = []
    outer_started = Event()
    inner_started = Event()
    release_outer = Event()
    release_inner = Event()

    def blocked_query(started: Event, release: Event) -> CommandResult:
        started.set()
        assert release.wait(timeout=30.0)
        return _query_result()

    outer_runner = QtApplicationCommandRunner(
        context=evaluation,
        command=QueryStateCommand(),
        execute=lambda: blocked_query(outer_started, release_outer),
        on_result=command_results.append,
        on_error=command_errors.append,
        busy_target=None,
        allow_during_shutdown=False,
        registry=command_registry,
    )
    inner_runner = QtApplicationCommandRunner(
        context=visualization,
        command=QueryStateCommand(),
        execute=lambda: blocked_query(inner_started, release_inner),
        on_result=command_results.append,
        on_error=command_errors.append,
        busy_target=None,
        allow_during_shutdown=False,
        registry=command_registry,
    )

    try:
        assert outer_runner.start() is True
        qtbot.waitUntil(outer_started.is_set, timeout=3_000)
        assert inner_runner.start() is True
        qtbot.waitUntil(inner_started.is_set, timeout=3_000)

        release_saliency.set()
        qtbot.waitUntil(saliency_published.is_set, timeout=5_000)
        qtbot.waitUntil(
            lambda: (
                update_counts["evaluation"] == 1 and update_counts["visualization"] == 2
            ),
            timeout=5_000,
        )
        assert update_counts == {
            "training": 0,
            "evaluation": 1,
            "visualization": 2,
        }
        assert visualization.last_application_query is not pending_visualization_query

        release_inner.set()
        qtbot.waitUntil(
            lambda: command_registry.active_count(visualization) == 0,
            timeout=3_000,
        )
        _deliver_pending_qt_events()
        assert update_counts == {
            "training": 0,
            "evaluation": 1,
            "visualization": 2,
        }

        release_outer.set()
        qtbot.waitUntil(lambda: command_registry.active_count() == 0, timeout=3_000)
        _deliver_pending_qt_events()
    finally:
        release_saliency.set()
        release_inner.set()
        release_outer.set()

    assert update_counts == {
        "training": 0,
        "evaluation": 1,
        "visualization": 2,
    }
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


def test_start_training_click_publishes_oom_failure_to_all_runtime_panels(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    training = window.training_panel
    evaluation = window.evaluation_panel
    visualization = window.visualization_panel
    initial_evaluation_query = evaluation._application_generation
    initial_visualization_query = visualization.last_application_query
    initial_saliency_query = visualization.last_saliency_query
    terminal_publications = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_publications.append,
    )
    analysis_publications = []
    service.training.subscribe(
        "training_analysis_published",
        analysis_publications.append,
    )

    def raise_oom(_holder, _record) -> None:
        raise torch.cuda.OutOfMemoryError(
            "CUDA out of memory. Tried to allocate 1.00 GiB"
        )

    monkeypatch.setattr(TrainingPlanHolder, "train_one_repeat", raise_oom)

    qtbot.mouseClick(training.sidebar.btn_start, Qt.MouseButton.LeftButton)

    def assert_terminal_ui() -> None:
        assert _terminal_ui_has_refreshed(
            window,
            initial_evaluation_query=initial_evaluation_query,
            initial_visualization_query=initial_visualization_query,
            initial_saliency_query=initial_saliency_query,
        )
        status_item = training.history_table.item(0, 3)
        assert status_item is not None
        assert status_item.text() == "Failed"
        evaluation_publication = get_application_view_publication(evaluation)
        assert evaluation_publication is not None
        assert evaluation_publication.state.training.terminal_outcome.state is (
            TrainingOutcomeState.FAILED
        )
        assert training.sidebar.btn_start.isEnabled()
        assert not training.sidebar.btn_stop.isEnabled()
        assert "Training failed:" in training.log_text.toPlainText()

    qtbot.waitUntil(assert_terminal_ui, timeout=15_000)
    qtbot.waitUntil(lambda: len(terminal_publications) == 1, timeout=5_000)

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

    saliency_query = visualization.last_saliency_query
    assert saliency_query.diagnostics["finished_run_count"] == 0
    publication = visualization._application_view_publication
    assert publication is not None
    assert publication.state.visualization.post_training_saliency.phase is (
        PostTrainingSaliencyPhase.IDLE
    )
    assert _cached_gradient_coverage(window) is None
    assert len(terminal_publications) == 1
    assert analysis_publications == []


def test_delayed_oom_refreshes_every_running_panel_once_at_terminal(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    training = window.training_panel
    entered_training = Event()
    release_training = Event()
    terminal_publications = []
    analysis_publications = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_publications.append,
    )
    service.training.subscribe(
        "training_analysis_published",
        analysis_publications.append,
    )

    def delayed_oom(_holder, _record) -> None:
        entered_training.set()
        assert release_training.wait(timeout=30.0)
        raise torch.cuda.OutOfMemoryError(
            "CUDA out of memory. Tried to allocate 1.00 GiB"
        )

    monkeypatch.setattr(TrainingPlanHolder, "train_one_repeat", delayed_oom)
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
    running_evaluation_query = window.evaluation_panel._application_generation
    running_visualization_query = window.visualization_panel.last_application_query
    update_counts = _install_panel_update_probes(monkeypatch, window)

    release_training.set()

    def assert_failed_terminal_visible() -> None:
        trainer = study.trainer
        status_item = training.history_table.item(0, 3)
        status = status_item.text() if status_item is not None else None
        outcome = trainer.get_terminal_outcome() if trainer is not None else None
        assert status == "Failed", (
            f"status={status!r}; outcome={outcome!r}; "
            f"is_training={study.is_training()}; "
            f"terminal_publications={len(terminal_publications)}"
        )
        assert _analysis_panels_show_training_state(
            window,
            TrainingOutcomeState.FAILED,
        ), (
            f"analysis panels did not render FAILED; outcome={outcome!r}; "
            f"terminal_publications={len(terminal_publications)}"
        )
        assert "Training failed:" in training.log_text.toPlainText(), (
            f"terminal failure log missing; log={training.log_text.toPlainText()!r}; "
            f"terminal_publications={len(terminal_publications)}"
        )

    qtbot.waitUntil(assert_failed_terminal_visible, timeout=15_000)
    _deliver_pending_qt_events()

    assert window.evaluation_panel._application_generation != running_evaluation_query
    assert window.visualization_panel.last_application_query is not (
        running_visualization_query
    )
    # One terminal publication causes an async summary dispatch and its accepted
    # render; the terminal publication itself remains exactly once below.
    assert update_counts == {
        "training": 1,
        "evaluation": 1,
        "visualization": 2,
    }
    qtbot.waitUntil(lambda: len(terminal_publications) == 1, timeout=5_000)
    assert len(terminal_publications) == 1
    assert analysis_publications == []
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()


def test_delayed_cancellation_refreshes_every_preterminal_panel_once(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    training = window.training_panel
    entered_training = Event()
    release_training = Event()
    release_terminal = Event()
    plan_finished = Event()
    train_plan = TrainingPlanHolder.train
    train_one_repeat = TrainingPlanHolder.train_one_repeat
    terminal_publications = []
    analysis_publications = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_publications.append,
    )
    service.training.subscribe(
        "training_analysis_published",
        analysis_publications.append,
    )

    def delayed_training(holder, record) -> None:
        entered_training.set()
        assert release_training.wait(timeout=30.0)
        train_one_repeat(holder, record)

    def delay_terminal_after_plan_cleanup(holder) -> None:
        train_plan(holder)
        plan_finished.set()
        assert release_terminal.wait(timeout=30.0)

    monkeypatch.setattr(TrainingPlanHolder, "train", delay_terminal_after_plan_cleanup)
    monkeypatch.setattr(
        TrainingPlanHolder,
        "train_one_repeat",
        delayed_training,
    )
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
    qtbot.mouseClick(training.sidebar.btn_stop, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: _analysis_panels_show_training_state(
            window, TrainingOutcomeState.STOP_REQUESTED
        ),
        timeout=10_000,
    )
    release_training.set()
    try:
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
        assert terminal_publications == []
        stop_requested_evaluation_query = (
            window.evaluation_panel._application_generation
        )
        stop_requested_visualization_query = (
            window.visualization_panel.last_application_query
        )
        update_counts = _install_panel_update_probes(monkeypatch, window)
    finally:
        release_terminal.set()

    qtbot.waitUntil(
        lambda: _analysis_panels_show_training_state(
            window,
            TrainingOutcomeState.CANCELLED,
        ),
        timeout=15_000,
    )
    _deliver_pending_qt_events()

    publication = service.get_view_publication()
    assert (
        publication.state.training.terminal_outcome.state
        is TrainingOutcomeState.CANCELLED
    )
    assert publication.state.training.finished_run_count == 0
    assert training.history_table.item(0, 3).text() != "Running"
    assert (
        window.evaluation_panel._application_generation
        != stop_requested_evaluation_query
    )
    assert window.visualization_panel.last_application_query is not (
        stop_requested_visualization_query
    )
    # As above, one terminal publication has two VisualizationPanel phases.
    assert update_counts == {
        "training": 1,
        "evaluation": 1,
        "visualization": 2,
    }
    qtbot.waitUntil(lambda: len(terminal_publications) == 1, timeout=5_000)
    assert len(terminal_publications) == 1
    assert analysis_publications == []
    assert training.sidebar.btn_start.isEnabled()
    assert not training.sidebar.btn_stop.isEnabled()
    assert "Training stopped before completion." in training.log_text.toPlainText()


@pytest.mark.parametrize("terminal_first", [False, True])
def test_cross_sender_legacy_events_cannot_override_typed_terminal(
    qtbot,
    tmp_path: Path,
    monkeypatch,
    runtime_lifecycle,
    terminal_first: bool,
) -> None:
    study, service = _prepare_training_runtime(tmp_path)
    window = _open_runtime_panels(qtbot, study, service, runtime_lifecycle)
    training = window.training_panel
    terminal_publications: list[TrainingLifecycleEvent] = []
    service.training.subscribe(
        "training_terminal_published",
        terminal_publications.append,
    )

    def raise_oom(_holder, _record) -> None:
        raise torch.cuda.OutOfMemoryError("CUDA out of memory")

    monkeypatch.setattr(TrainingPlanHolder, "train_one_repeat", raise_oom)
    qtbot.mouseClick(training.sidebar.btn_start, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: (
            len(terminal_publications) == 1
            and training.history_table.item(0, 3) is not None
            and training.history_table.item(0, 3).text() == "Failed"
            and _analysis_panels_show_training_state(
                window,
                TrainingOutcomeState.FAILED,
            )
            and "Training failed:" in training.log_text.toPlainText()
        ),
        timeout=15_000,
    )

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
    if terminal_first:
        ordered_events = (
            ("training_terminal_published", terminal),
            ("training_started_state", started),
        )
    else:
        ordered_events = (
            ("training_started_state", started),
            ("training_terminal_published", terminal),
        )

    _emit_lifecycle_events_from_distinct_threads(
        service.training,
        ordered_events,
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


def _query_result() -> CommandResult:
    return CommandResult.success_result(
        command_name="query_state",
        message="ok",
        state=None,
        changed_state=ChangedState(training_changed=True),
    )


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
    worker_started = Event()
    worker_release = Event()
    results: list[CommandResult] = []
    errors: list[tuple[Any, ...]] = []
    uncaught: list[tuple[Any, ...]] = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: uncaught.append(args))

    def execute() -> CommandResult:
        worker_started.set()
        assert worker_release.wait(timeout=3.0)
        if worker_outcome == "error":
            raise RuntimeError("barrier command failed")
        return _query_result()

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

    assert runner.start() is True
    assert worker_started.wait(timeout=1.0)
    assert registry.active_count(owner) == 1
    assert busy_target.busy_states == [True]
    assert not busy_target.isEnabled()

    owner.deleteLater()
    qtbot.waitUntil(lambda: sip.isdeleted(owner), timeout=1_000)
    worker_release.set()
    qtbot.waitUntil(lambda: registry.active_count(owner) == 0, timeout=3_000)
    qtbot.waitUntil(busy_target.isEnabled, timeout=1_000)

    assert results == []
    assert errors == []
    assert registry.active_count(owner) == 0
    assert busy_target.busy_states == [True, False]
    assert uncaught == []
