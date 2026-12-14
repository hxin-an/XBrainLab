import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, call, patch

import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication, QGroupBox, QLabel, QMainWindow, QPushButton

from tests.unit.backend.application.application_test_support import _positive_epoch_data
from tests.unit.ui.training.recommendations import (
    recommendation as _recommended_settings,
)
from XBrainLab.backend.application import (
    ChangedState,
    CommandName,
    CommandResult,
    ConfigureTrainingCommand,
    ErrorType,
    QueryStateCommand,
    StopTrainingCommand,
)
from XBrainLab.backend.application.capabilities import (
    CapabilityPolicy,
    CommandCapability,
)
from XBrainLab.backend.application.dataset_split_preview import (
    DatasetSplitContext,
    DatasetSplitContextPublication,
    DatasetSplitContextRequest,
    DatasetSplitPreviewPublication,
    DatasetSplitPreviewRequest,
    DatasetSplitPreviewRow,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import (
    RISK_BLOCKING,
    RISK_SAFE,
    RISK_UNKNOWN,
    RISK_WARNING,
    ResourcePreflightResult,
    TrainingResourcePreviewReceipt,
    TrainingResourcePreviewRequest,
    TrainingResourcePreviewResult,
)
from XBrainLab.backend.application.resource_preflight import ResourcePreflightView
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.training_recommendation import (
    TrainingRecommendation,
    TrainingRecommendationField,
    TrainingRecommendationValues,
)
from XBrainLab.backend.application.training_submission import (
    _HostConfigureTrainingCommand,
    model_configuration,
    training_configuration,
    training_submission_edited_fields,
    training_submission_resource_preview_receipt,
)
from XBrainLab.backend.model_base.model_catalog import (
    braindecode_provider_status,
    get_model_spec,
)
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import (
    TrainingEvaluation,
    TrainingOption,
    class_map_fingerprint,
)
from XBrainLab.ui.application_capabilities import (
    CommandReviewContext,
    DatasetSplitDialogBinding,
    get_dataset_split_dialog_binding,
)
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.training import sidebar as sidebar_module
from XBrainLab.ui.panels.training.panel import TrainingPanel
from XBrainLab.ui.panels.training.sidebar import TrainingSidebar
from XBrainLab.ui.styles.stylesheets import Stylesheets


@pytest.fixture
def sidebar(qtbot):
    yield from _study_sidebar(qtbot, Study())


@pytest.fixture
def epoch_sidebar(qtbot):
    study = Study()
    study.data_manager.epoch_data = _positive_epoch_data()
    yield from _study_sidebar(qtbot, study)


def _study_sidebar(qtbot, study):
    window = QMainWindow()
    qtbot.addWidget(window)
    cast(Any, window).study = study
    service = get_application_service(study)
    panel = TrainingPanel(window)
    window.setCentralWidget(panel)
    try:
        yield panel.sidebar
    finally:
        panel.close()
        service.close()


def _training_preflight(
    *,
    ram_risk: str = RISK_SAFE,
    vram_risk: str = RISK_SAFE,
    confirmation_token: str | None = None,
) -> ResourcePreflightResult:
    ram_message = {
        RISK_SAFE: "Training RAM check: Safe",
        RISK_WARNING: "Training dataset is close to available RAM.",
        RISK_BLOCKING: "Training dataset is too large for available RAM.",
        RISK_UNKNOWN: "Unable to estimate available RAM.",
    }[ram_risk]
    vram_message = {
        RISK_SAFE: "GPU resource check: Safe",
        RISK_WARNING: "Training configuration is close to available GPU memory.",
        RISK_BLOCKING: "Training may exceed available GPU memory.",
        RISK_UNKNOWN: "Unable to estimate GPU memory.",
    }[vram_risk]
    messages = (ram_message, vram_message)
    risks = (ram_risk, vram_risk)
    diagnostics = {
        "dataset_ram_risk_level": ram_risk,
        "required_memory_bytes": 7 * 1024**3,
        "available_memory_bytes": 8 * 1024**3,
        "message": ram_message,
        "suggestions": ["use a smaller dataset split"],
        "vram_risk_level": vram_risk,
        "vram": {
            "risk_level": vram_risk,
            "required_memory_bytes": 7 * 1024**3,
            "available_memory_bytes": 8 * 1024**3,
            "message": vram_message,
            "suggestions": ["reduce batch size"],
            "batch_size": 256,
            "gpu_name": "NVIDIA Test GPU",
        },
    }
    if confirmation_token is not None:
        diagnostics.update(
            {
                "payload_type": "training_resource_preflight",
                "confirmation_token": confirmation_token,
                "confirmation_command": "start_training",
                "confirmation_ttl_seconds": 120.0,
                "configuration_fingerprint": "configuration-1",
                "preflight_fingerprint": "preflight-1",
                "scope_fingerprint": "scope-1",
            }
        )
    return ResourcePreflightResult(
        issues=tuple(
            message
            for risk, message in zip(risks, messages, strict=True)
            if risk == RISK_BLOCKING
        ),
        warnings=tuple(
            message
            for risk, message in zip(risks, messages, strict=True)
            if risk == RISK_WARNING
        ),
        diagnostics=diagnostics,
    )


@pytest.fixture
def preview_runtime():
    study = Study()
    study.data_manager.epoch_data = _positive_epoch_data()
    runtime = get_application_service(study)
    generation = runtime.get_view_publication().generation
    drafts = [
        TrainingResourcePreviewRequest(
            request_generation=index,
            publication_generation=generation,
            model_name="EEGNet",
            model_params={},
            device="cuda:0",
            batch_size=32,
            optimizer="Adam",
        )
        for index in (1, 2, 3)
    ]
    try:
        yield runtime, drafts
    finally:
        assert runtime.training_resource_preview.close(timeout=2.0)
        runtime.close()


def _resource_preview_result(
    request: TrainingResourcePreviewRequest,
) -> TrainingResourcePreviewResult:
    return TrainingResourcePreviewResult(
        request_generation=request.request_generation,
        publication_generation=request.publication_generation,
        requested_batch_size=request.batch_size,
        suggested_batch_size=8,
        estimated_vram_bytes=128 * 1024**2,
        available_vram_bytes=512 * 1024**2,
        risk_level=RISK_WARNING,
        vram_known=True,
        warning="Batch size was reduced for available GPU memory.",
    )


def test_training_resource_preview_is_single_flight_and_delivers_only_latest(
    sidebar,
    qtbot,
    preview_runtime,
    monkeypatch,
):
    first_started = threading.Event()
    release_first = threading.Event()
    requests: list[TrainingResourcePreviewRequest] = []

    def get_preview(request, _context):
        requests.append(request)
        if len(requests) == 1:
            first_started.set()
            assert release_first.wait(timeout=2.0)
        return _resource_preview_result(request)

    runtime, drafts = preview_runtime
    monkeypatch.setattr(sidebar.panel, "_query_port", runtime)
    monkeypatch.setattr(runtime.training_commands, "get_resource_preview", get_preview)
    delivered: list[list[TrainingResourcePreviewResult]] = [[], [], []]

    try:
        assert sidebar._dispatch_training_resource_preview(
            drafts[0], delivered[0].append
        )
        qtbot.waitUntil(first_started.is_set, timeout=1000)
        assert sidebar._dispatch_training_resource_preview(
            drafts[1], delivered[1].append
        )
        assert sidebar._dispatch_training_resource_preview(
            drafts[2], delivered[2].append
        )
        assert [request.request_generation for request in requests] == [1]

        release_first.set()
        qtbot.waitUntil(lambda: len(delivered[2]) == 1, timeout=2000)

        assert [request.request_generation for request in requests] == [1, 3]
        assert delivered[0] == []
        assert delivered[1] == []
        assert delivered[2][0].request_generation == 3
    finally:
        release_first.set()


def test_failed_resource_preview_replacement_drops_completed_older_draft(
    sidebar,
    qtbot,
    preview_runtime,
    monkeypatch,
):
    port, drafts = preview_runtime
    monkeypatch.setattr(sidebar.panel, "_query_port", port)
    monkeypatch.setattr(
        port.training_commands,
        "get_resource_preview",
        lambda request, _context: _resource_preview_result(request),
    )
    coordinator = port.training_resource_preview
    delivered = []
    assert sidebar._dispatch_training_resource_preview(drafts[0], delivered.append)
    with patch.object(
        port, "begin_training_resource_preview", side_effect=RuntimeError
    ):
        assert not sidebar._dispatch_training_resource_preview(
            drafts[1], delivered.append
        )
    qtbot.waitUntil(lambda: bool(coordinator.background_work_snapshot()["idle"]))
    assert not sidebar._training_resource_preview_timer.isActive()
    # A timeout already queued before the failed submission must be harmless.
    sidebar._poll_training_resource_preview()
    assert delivered == []
    assert sidebar._dispatch_training_resource_preview(drafts[2], delivered.append)
    qtbot.waitUntil(lambda: bool(delivered))
    assert [result.request_generation for result in delivered] == [3]


def test_panel_close_abandons_preview_without_waiting_or_late_delivery(
    qtbot, preview_runtime, monkeypatch
):
    panel = QMainWindow()
    cast(Any, panel).main_window = None
    qtbot.addWidget(panel)

    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_finished = threading.Event()

    def get_preview(request, _context):
        worker_started.set()
        try:
            assert release_worker.wait(timeout=2.0)
            return _resource_preview_result(request)
        finally:
            worker_finished.set()

    runtime, drafts = preview_runtime
    coordinator = runtime.training_resource_preview
    monkeypatch.setattr(runtime.training_commands, "get_resource_preview", get_preview)
    cast(Any, panel)._query_port = runtime
    sidebar = TrainingSidebar(panel, parent=None)
    qtbot.addWidget(sidebar)
    delivered: list[TrainingResourcePreviewResult] = []

    try:
        assert sidebar._dispatch_training_resource_preview(
            drafts[0],
            delivered.append,
        )
        qtbot.waitUntil(worker_started.is_set, timeout=1000)
        worker = coordinator.worker_thread
        assert worker is not None
        assert worker.daemon is False

        panel.show()
        assert panel.close() is True
        assert worker.is_alive() is True
        assert (
            sidebar._dispatch_training_resource_preview(
                drafts[1],
                delivered.append,
            )
            is False
        )

        release_worker.set()
        qtbot.waitUntil(worker_finished.is_set, timeout=1000)
        qtbot.waitUntil(
            lambda: bool(coordinator.background_work_snapshot()["idle"]),
            timeout=1000,
        )

        assert coordinator.background_work_snapshot()["remaining_workers"] == 0
        assert delivered == []

        sidebar._cancel_training_resource_preview_shutdown()
        retried: list[TrainingResourcePreviewResult] = []
        assert sidebar._dispatch_training_resource_preview(
            drafts[1],
            retried.append,
        )
        qtbot.waitUntil(lambda: len(retried) == 1, timeout=1000)
        assert retried[0].request_generation == 2
    finally:
        release_worker.set()


def test_configure_training_command_preserves_catalog_model_id() -> None:
    spec = get_model_spec("braindecode.eegnet")
    holder = ModelHolder(
        spec.factory,
        {},
        model_id=spec.model_id,
        display_name=spec.display_name,
    )

    command = model_configuration(holder)

    assert command.model_name == "braindecode.eegnet"


@pytest.fixture
def selected_option():
    import torch

    return TrainingOption(
        output_dir="./output",
        optim=torch.optim.Adam,
        optim_params={"weight_decay": 0.01},
        use_cpu=True,
        gpu_idx=None,
        epoch=50,
        bs=8,
        lr=0.001,
        checkpoint_epoch=0,
        evaluation_option=TrainingEvaluation.VAL_LOSS,
        repeat_num=1,
    )


def test_configure_training_command_preserves_auto_and_exact_edited_fields(
    selected_option,
):
    command = training_configuration(
        selected_option,
        device="auto",
        edited_fields=frozenset(
            {
                TrainingRecommendationField.EPOCHS,
                TrainingRecommendationField.OPTIMIZER,
            }
        ),
    )

    assert command.device == "auto"
    assert command.optimizer_params == {"weight_decay": 0.01}
    assert isinstance(command, _HostConfigureTrainingCommand)
    assert training_submission_edited_fields(command) == frozenset(
        {
            TrainingRecommendationField.EPOCHS,
            TrainingRecommendationField.OPTIMIZER,
        }
    )


def test_training_settings_snapshot_uses_the_current_reviewed_class_map(sidebar):
    publication = SimpleNamespace(
        state=SimpleNamespace(epoch=SimpleNamespace(event_ids={"right": 1, "left": 0}))
    )
    with (
        patch.object(
            sidebar,
            "_training_option_snapshot",
            return_value={
                "class_weight_mode": "custom",
                "custom_class_weights": {"left": 2.0, "right": 1.0},
                "class_map_fingerprint": "stale",
            },
        ),
        patch.object(
            sidebar_module,
            "get_application_view_publication",
            return_value=publication,
        ),
    ):
        initial = sidebar._training_setting_initial_option(None)

    assert initial["class_map"] == {0: "left", 1: "right"}
    assert initial["class_map_fingerprint"] == class_map_fingerprint(
        {0: "left", 1: "right"}
    )


def _split_preview_settings(sidebar, *, saved, active_count):
    publication = SimpleNamespace(
        state=SimpleNamespace(
            dataset=SimpleNamespace(
                split_spec_saved=saved,
                split_materialized=False,
                split_preview_summary={"validation_count": 3},
                active_split_summary={"val_count": active_count},
            ),
            epoch=SimpleNamespace(event_ids={}),
        )
    )
    with (
        patch.object(sidebar, "_training_option_snapshot", return_value={}),
        patch.object(
            sidebar_module,
            "get_application_view_publication",
            return_value=publication,
        ),
    ):
        return sidebar._training_setting_initial_option(None)


def test_training_settings_use_saved_preview_before_split_materializes(sidebar):
    initial = _split_preview_settings(sidebar, saved=True, active_count=0)
    assert initial["validation_samples_available"] is True
    assert initial["validation_sample_count"] == 3


def test_training_settings_fail_closed_for_an_unsaved_split_preview(sidebar):
    initial = _split_preview_settings(sidebar, saved=False, active_count=3)
    assert initial["validation_samples_available"] is False
    assert initial["validation_sample_count"] == 0


def test_configure_training_command_carries_exact_applied_preview_receipt(
    selected_option,
):
    receipt = TrainingResourcePreviewReceipt(
        token="accepted-preview",  # noqa: S106 - opaque test receipt, not a secret
        request_generation=3,
        publication_generation=22,
        requested_batch_size=32,
        suggested_batch_size=8,
    )

    command = training_configuration(
        selected_option,
        device="cuda:0",
        resource_preview_receipt=receipt,
    )

    assert training_submission_resource_preview_receipt(command) == receipt


def test_init_ui(sidebar):
    assert isinstance(sidebar.btn_split, QPushButton)
    assert isinstance(sidebar.btn_model, QPushButton)
    assert isinstance(sidebar.btn_setting, QPushButton)
    assert isinstance(sidebar.btn_start, QPushButton)
    assert sidebar.btn_start.styleSheet() == Stylesheets.BTN_PRIMARY
    assert sidebar.findChild(QLabel, "TrainingResourceCheck") is None
    assert sidebar.findChild(QGroupBox, "TrainingReadiness") is None
    assert sidebar.scroll_area.content_layout.itemAt(0).widget() is sidebar.info_panel


def test_model_selection_receives_typed_training_query_port(sidebar):
    query_port = sidebar.panel._query_port
    assert query_port is not None

    with patch.object(
        sidebar_module,
        "ModelSelectionDialog",
    ) as dialog:
        dialog.return_value.exec.return_value = False
        outcome = sidebar._collect_model_selection(None)

    assert outcome.status.value == "cancelled"
    dialog.assert_called_once_with(
        sidebar,
        initial_model_name=None,
        query_port=query_port,
    )


@pytest.mark.parametrize(
    ("risk", "label"),
    [
        (RISK_SAFE, "Safe"),
        (RISK_WARNING, "Warning"),
        (RISK_BLOCKING, "Too large"),
        (RISK_UNKNOWN, "Unknown"),
    ],
)
def test_resource_confirmation_message_preserves_risk_labels(sidebar, risk, label):
    view = ResourcePreflightView.create(
        risk_level=risk,
        requires_confirmation=risk in {RISK_WARNING, RISK_UNKNOWN},
        message="Resource preflight",
        details={"dataset_ram_risk_level": risk, "vram_risk_level": risk},
    )

    message = sidebar._training_resource_dialog_message(view)

    assert f"Risk level: {label}" in message
    assert f"RAM risk level: {label}" in message
    assert f"VRAM risk level: {label}" in message


def test_execution_section_does_not_show_persistent_resource_status(sidebar, qtbot):
    sidebar.window().show()
    qtbot.waitUntil(sidebar.isVisible)
    visible_text = " ".join(
        label.text() for label in sidebar.findChildren(QLabel) if label.isVisible()
    )

    assert sidebar.btn_start.isVisible()
    assert "Resource check" not in visible_text
    assert "GPU memory unavailable" not in visible_text


def test_on_start_clicked(sidebar):
    # A missing typed review context must fail closed.
    with patch.object(sidebar_module, "show_warning") as warning:
        sidebar.start_training_ui_action()
    warning.assert_called_once()
    assert warning.call_args.args[1] == "Training Not Ready"


def _training_result(
    *,
    preflight: ResourcePreflightResult | None = None,
    error_type: ErrorType | None = None,
) -> CommandResult:
    diagnostics = {
        "resource_preflight": preflight.to_diagnostics()
        if preflight is not None
        else {}
    }
    if error_type is None:
        return CommandResult.success_result(
            command_name="train",
            message="Training started.",
            state=None,
            changed_state=ChangedState(training_changed=True),
            diagnostics=diagnostics,
        )
    return CommandResult.failure_result(
        command_name="train",
        message=(preflight.message if preflight is not None else "Training failed."),
        state=None,
        changed_state=ChangedState(),
        error_type=error_type,
        recoverable=True,
        diagnostics=diagnostics,
    )


@pytest.fixture
def train_dispatch(sidebar):
    with (
        patch.object(
            sidebar_module,
            "get_command_review_context",
            return_value=_enabled_review(CommandName.TRAIN, 61),
        ),
        patch.object(
            sidebar_module,
            "execute_application_command_async",
            autospec=True,
            return_value=True,
        ) as dispatch,
    ):
        yield dispatch.call_args_list
        for attempt in dispatch.call_args_list:
            assert callable(attempt.kwargs.get("on_error"))


def _deliver_training_result(call, result):
    call.kwargs["on_result"](result)


def _deliver_start_ack(sidebar):
    sidebar._handle_start_training_result(
        _training_result(preflight=_training_preflight()), unknown_retried=False
    )


def _enabled_review(command: CommandName, generation: int) -> CommandReviewContext:
    return CommandReviewContext(
        capability=CommandCapability(command.value, enabled=True),
        publication_generation=generation,
    )


def test_train_result_before_publication_leaves_state_controls_unchanged(
    sidebar, train_dispatch
):
    sidebar.start_training_ui_action()

    assert len(train_dispatch) == 1
    assert train_dispatch[0].args[1].resource_preflight_confirmed is False

    sidebar.btn_stop.setEnabled(False)
    _deliver_training_result(
        train_dispatch[0], _training_result(preflight=_training_preflight())
    )
    assert sidebar.btn_stop.isEnabled() is False

    sidebar.on_training_started(refresh_ready=False)

    assert sidebar.btn_stop.isEnabled() is True


def test_start_training_busy_scope_does_not_disable_entire_panel(
    sidebar, train_dispatch
):
    sidebar.start_training_ui_action()
    assert len(train_dispatch) == 1
    target = train_dispatch[0].kwargs["busy_target"]
    assert target is sidebar
    assert target is not sidebar.panel


def test_training_start_publishes_preparing_data_split_before_dispatch(sidebar):
    with (
        patch.object(sidebar, "_execute_action_async", return_value=True),
        patch.object(sidebar, "_show_status") as show_status,
    ):
        assert sidebar._dispatch_start_training() is True

    assert show_status.call_args_list[0].args == ("Preparing data split",)


def test_train_result_after_running_publication_does_not_reapply_state(sidebar):
    sidebar.on_training_started(refresh_ready=False)

    with patch.object(sidebar, "check_ready_to_train") as check_ready:
        _deliver_start_ack(sidebar)
    check_ready.assert_not_called()
    assert sidebar.btn_stop.isEnabled() is True


def test_duplicate_late_train_results_cannot_overwrite_terminal_publication(sidebar):
    sidebar.on_training_started(refresh_ready=False)
    sidebar.on_training_stopped(refresh_ready=False)

    for _ in range(2):
        _deliver_start_ack(sidebar)
    assert sidebar.btn_stop.isEnabled() is False


@pytest.mark.parametrize(
    ("usable", "is_terminal", "expected"),
    [
        (True, True, []),
        (True, False, [call("Training started")]),
        (False, False, []),
        (True, None, []),
    ],
    ids=["terminal", "running", "unusable", "missing"],
)
def test_train_ack_only_reports_started_for_nonterminal_publication(
    sidebar, usable, is_terminal, expected
):
    publication = SimpleNamespace(
        usable=usable,
        state=SimpleNamespace(
            training=SimpleNamespace(
                terminal_outcome=SimpleNamespace(is_terminal=is_terminal),
            ),
        ),
    )

    with (
        patch.object(
            sidebar,
            "_application_publication",
            return_value=publication if is_terminal is not None else None,
        ),
        patch.object(sidebar, "_show_status") as show_status,
        patch.object(sidebar, "check_ready_to_train") as check_ready,
    ):
        _deliver_start_ack(sidebar)

    assert show_status.call_args_list == expected
    check_ready.assert_not_called()


@pytest.mark.parametrize(
    "with_details", [True, False], ids=["detailed", "no-option-snapshot"]
)
def test_start_training_warning_is_confirmed_on_gui_then_redispatched(
    sidebar, train_dispatch, with_details, monkeypatch
):
    receipt = "training-receipt-1" if with_details else "training-receipt-2"
    warning = _training_preflight(vram_risk=RISK_WARNING, confirmation_token=receipt)
    if with_details:
        warning = replace(
            warning,
            diagnostics={
                **warning.diagnostics,
                "model_name": "EEGNet",
                "training_batch_size": 256,
            },
        )
    else:
        monkeypatch.setattr(
            sidebar, "_training_option_snapshot", lambda *args, **kwargs: {}
        )
    with patch.object(
        sidebar_module, "ask_confirmation", return_value=True
    ) as question:
        sidebar.start_training_ui_action()
        _deliver_training_result(
            train_dispatch[0],
            _training_result(
                preflight=warning, error_type=ErrorType.CONFIRMATION_REQUIRED
            ),
        )

    question.assert_called_once()
    assert [
        item.kwargs["expected_publication_generation"] for item in train_dispatch
    ] == [61, 61]
    assert train_dispatch[1].args[1].resource_preflight_confirmed is True
    assert train_dispatch[1].args[1].resource_preflight_token == receipt
    if with_details:
        message = question.call_args.kwargs["message"]
        assert "Model: EEGNet" in message
        assert "Batch size: 256" in message
        assert "Estimated VRAM required: 7.0 GB" in message
        assert "Available VRAM: 8.0 GB" in message


@pytest.fixture
def review_settings(allow_real_modals, modal_alerts):
    """Inspect the visible settings before the sidebar receives the decision."""
    timer = QTimer()
    timer.setSingleShot(True)

    def schedule(inspect, *, accept=False):
        def decide():
            dialog = QApplication.activeModalWidget()
            try:
                assert isinstance(dialog, sidebar_module.TrainingSettingDialog)
                inspect(dialog)
                if accept:
                    dialog.accept()
            finally:
                if dialog is not None and dialog.isVisible():
                    dialog.close()

        timer.timeout.connect(decide)
        timer.start(0)

    yield schedule
    timer.stop()
    assert not modal_alerts


def test_training_settings_bind_snapshot_and_apply_to_one_reviewed_generation(
    sidebar, review_settings
):
    service = get_application_service(sidebar.panel._query_port.study)
    generation = service.get_view_publication().generation

    def check_draft(dialog):
        assert dialog.bs_entry.text() == "8"

    review_settings(check_draft, accept=True)
    with patch.object(service, "execute", wraps=service.execute) as execute:
        outcome = sidebar.training_setting(suggested_values={"batch_size": "8"})

    assert outcome.status is InteractionStatus.COMPLETED
    [snapshot, commit] = execute.call_args_list
    assert isinstance(snapshot.args[0], QueryStateCommand)
    assert snapshot.kwargs["expected_publication_generation"] == generation
    assert isinstance(commit.args[0], ConfigureTrainingCommand)
    assert commit.kwargs["expected_publication_generation"] == generation
    assert (
        service.get_view_publication().state.training.training_option["batch_size"] == 8
    )


def _displayed_settings(dialog):
    return {
        "epoch": dialog.epoch_entry.text(),
        "batch_size": dialog.bs_entry.text(),
        "learning_rate": dialog.lr_entry.text(),
        "optimizer": dialog.optim.__name__,
    }


def test_training_setting_prefills_backend_recommendation_then_explicit_proposal(
    sidebar,
    review_settings,
):
    recommendation = _recommended_settings(
        "sidebar-context",
        optimizer="AdamW",
        warnings=(),
        epochs=50,
        batch_size=8,
        learning_rate=0.001,
    ).with_user_values({TrainingRecommendationField.BATCH_SIZE: 12})
    service = get_application_service(sidebar.panel._query_port.study)
    saved = service.execute(
        ConfigureTrainingCommand(
            epoch=7,
            batch_size=9,
            learning_rate=0.9,
            optimizer="Adam",
            evaluation_option="Last Epoch",
            repeat=3,
            device="cpu",
        )
    )
    assert saved.ok, saved.message
    generation = service.get_view_publication().generation
    captured: dict[str, Any] = {}
    completed = SimpleNamespace(status="completed")

    def _capture_visible_fields(dialog):
        captured.update(
            **_displayed_settings(dialog),
            evaluation=dialog.evaluation_combo.currentData().value,
            repeat=dialog.repeat_entry.text(),
            use_cpu=dialog.use_cpu,
            manual_fields=dialog.get_recommendation().manual_fields,
        )

    review_settings(_capture_visible_fields, accept=True)
    with (
        patch.object(
            service, "get_training_recommendation", return_value=recommendation
        ) as recommend,
        patch.object(
            sidebar, "_apply_training_configuration", return_value=completed
        ) as apply_configuration,
    ):
        outcome = sidebar.training_setting(
            suggested_values={"epoch": "61", "learning_rate": "0.002"}
        )

    assert outcome is completed
    recommend.assert_called_once_with(expected_publication_generation=generation)
    assert captured == {
        "epoch": "61",
        "batch_size": "12",
        "learning_rate": "0.002",
        "optimizer": "AdamW",
        "evaluation": "Best validation loss",
        "repeat": "3",
        "use_cpu": True,
        "manual_fields": (
            TrainingRecommendationField.EPOCHS,
            TrainingRecommendationField.BATCH_SIZE,
            TrainingRecommendationField.LEARNING_RATE,
        ),
    }
    submitted = apply_configuration.call_args.args[0]
    assert training_submission_edited_fields(submitted) == frozenset(
        {
            TrainingRecommendationField.EPOCHS,
            TrainingRecommendationField.LEARNING_RATE,
        }
    )


def test_training_setting_recommendation_unavailable_still_opens_dialog(
    sidebar, review_settings
):
    service = get_application_service(sidebar.panel._query_port.study)
    recommendations = []
    review_settings(lambda dialog: recommendations.append(dialog.get_recommendation()))
    with patch.object(
        service,
        "get_training_recommendation",
        side_effect=PreconditionError("Recommendation context is changing."),
    ) as recommend:
        outcome = sidebar.training_setting()

    assert outcome.status is InteractionStatus.CANCELLED
    recommend.assert_called_once()
    assert recommendations == [None]


def test_device_recommendation_uses_same_detached_publication_context(sidebar):
    cpu_values = TrainingRecommendationValues(
        epochs=40,
        batch_size=32,
        learning_rate=0.0005,
        optimizer="AdamW",
        evaluation_strategy="Best validation loss",
    )
    gpu_values = replace(cpu_values, batch_size=8)
    cpu = TrainingRecommendation(
        context_fingerprint="cpu",
        recommended_values=cpu_values,
        values=cpu_values,
        provenance={},
        reasons=(),
        warnings=(),
    )
    gpu = replace(
        cpu,
        context_fingerprint="gpu",
        recommended_values=gpu_values,
        values=gpu_values,
    )
    query_port = MagicMock()
    query_port.get_training_recommendation.side_effect = [cpu, gpu]
    sidebar.panel._query_port = query_port

    cpu_result = sidebar._training_setting_recommendation(
        prospective_device="cpu",
        expected_publication_generation=74,
    )
    gpu_result = sidebar._training_setting_recommendation(
        prospective_device="cuda:0",
        expected_publication_generation=74,
    )

    assert cpu_result is cpu
    assert gpu_result is gpu
    assert query_port.get_training_recommendation.call_args_list == [
        call(
            expected_publication_generation=74,
            prospective_device="cpu",
        ),
        call(
            expected_publication_generation=74,
            prospective_device="cuda:0",
        ),
    ]


class _ChooseConformer(sidebar_module.ModelSelectionDialog):
    """Drive the actual catalog without opening a nested modal event loop."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, provider_status=braindecode_provider_status(), **kwargs)

    def exec(self):
        self.search_input.setText("eegconformer")
        [item] = [
            item
            for index in range(self.model_results.count())
            if (item := self.model_results.item(index)) is not None
            and not item.isHidden()
        ]
        assert item.data(Qt.ItemDataRole.UserRole) == "braindecode.eegconformer"
        self.model_results.setCurrentItem(item)
        assert self.confirm_btn.isEnabled()
        self.confirm_btn.click()
        return self.result()


def test_configure_training_previews_selected_model_recommendation_before_commit(
    sidebar,
    review_settings,
):
    service = get_application_service(sidebar.panel._query_port.study)
    before = service.get_view_publication()
    attention_recommendation = _recommended_settings(
        "prospective-attention",
        optimizer="AdamW",
        warnings=(),
        epochs=75,
        batch_size=16,
        learning_rate=0.0003,
    )
    captured: dict[str, str] = {}

    def _capture_visible_fields(dialog):
        assert service.get_view_publication().generation == before.generation
        assert not service.get_view_publication().state.training.has_model
        captured.update(_displayed_settings(dialog))

    review_settings(_capture_visible_fields, accept=True)
    with (
        patch.object(
            service,
            "get_training_recommendation",
            return_value=attention_recommendation,
        ) as recommend,
        patch.object(sidebar_module, "ModelSelectionDialog", _ChooseConformer),
        patch.object(service, "execute", wraps=service.execute) as execute,
    ):
        outcome = sidebar.configure_training()

    assert outcome.status is InteractionStatus.COMPLETED
    params = get_model_spec("braindecode.eegconformer").default_parameters()
    assert params["n_filters_time"] == 40
    recommend.assert_called_once_with(
        expected_publication_generation=before.generation,
        prospective_model_name="braindecode.eegconformer",
        prospective_model_params=params,
    )
    assert captured == {
        "epoch": "75",
        "batch_size": "16",
        "learning_rate": "0.0003",
        "optimizer": "AdamW",
    }
    [commit] = [
        entry
        for entry in execute.call_args_list
        if isinstance(entry.args[0], ConfigureTrainingCommand)
    ]
    assert commit.kwargs["expected_publication_generation"] == before.generation
    submitted = commit.args[0]
    assert submitted.model_params == params
    saved = service.get_view_publication()
    assert saved.generation > before.generation
    assert saved.state.training.model_params == params
    assert saved.state.training.training_option["batch_size"] == 16
    assert submitted.model_name == "braindecode.eegconformer"
    assert isinstance(submitted, _HostConfigureTrainingCommand)
    assert (submitted.epoch, submitted.batch_size, submitted.learning_rate) == (
        75,
        16,
        0.0003,
    )
    assert training_submission_edited_fields(submitted) == frozenset()


@pytest.mark.parametrize("combined", [False, True])
def test_training_dialog_queries_keep_one_model_and_publication_draft(
    epoch_sidebar, combined, review_settings
):
    sidebar = epoch_sidebar
    service = get_application_service(sidebar.panel._query_port.study)
    result = service.execute(
        ConfigureTrainingCommand(
            model_name="EEGNet",
            device="cpu",
            epoch=10,
            batch_size=8,
            learning_rate=0.001,
        )
    )
    assert result.ok, result.message
    publication = service.get_view_publication()
    assert publication.state.training.training_option["batch_size"] == 8
    expected_name = "braindecode.eegconformer" if combined else "EEGNet (XBrainLab)"
    expected_params = (
        get_model_spec(expected_name).default_parameters() if combined else {}
    )
    if combined:
        assert expected_params["n_filters_time"] == 40
    observed_requests = []

    def inspect_dialog(dialog):
        request = dialog._resource_preview_request_template
        assert request is not None
        observed_requests.append(request)
        assert request.publication_generation == publication.generation
        assert request.model_name == expected_name
        assert request.model_params == expected_params
        assert request.batch_size == 11
        dialog._device_recommendation_provider("cuda:0")

    review_settings(inspect_dialog)
    with (
        patch.object(
            service, "get_training_recommendation", return_value=None
        ) as recommend,
        patch.object(sidebar_module, "ModelSelectionDialog", _ChooseConformer),
        patch.object(
            sidebar,
            "_apply_training_configuration",
            wraps=sidebar._apply_training_configuration,
        ) as apply_configuration,
    ):
        open_dialog = (
            sidebar.configure_training if combined else sidebar.training_setting
        )
        outcome = open_dialog(suggested_values={"batch_size": "11"})

    assert len(sidebar.findChildren(_ChooseConformer)) == int(combined)
    assert service.get_view_publication().generation == publication.generation
    context: dict[str, object] = {
        "expected_publication_generation": publication.generation
    }
    if combined:
        context.update(
            prospective_model_name=expected_name,
            prospective_model_params=expected_params,
        )
    assert recommend.call_args_list == [
        call(**context),
        call(**context, prospective_device="cuda:0"),
    ]
    assert len(observed_requests) == 1
    assert outcome.status.value == "cancelled"
    apply_configuration.assert_not_called()


def test_start_training_blocking_result_opens_adjust_settings_without_retry(
    sidebar, train_dispatch
):
    blocking_result = _training_preflight(ram_risk=RISK_BLOCKING)
    with (
        patch.object(sidebar, "_show_training_resource_blocking_dialog") as blocking,
    ):
        sidebar.start_training_ui_action()
        _deliver_training_result(
            train_dispatch[0],
            _training_result(
                preflight=blocking_result,
                error_type=ErrorType.PRECONDITION,
            ),
        )

    assert len(train_dispatch) == 1
    blocking.assert_called_once()


def test_start_training_warning_without_receipt_fails_closed(sidebar, train_dispatch):
    warning = _training_preflight(vram_risk=RISK_WARNING)
    with (
        patch.object(sidebar_module, "ask_confirmation", return_value=True),
        patch.object(sidebar_module, "show_error") as critical,
    ):
        sidebar.start_training_ui_action()
        _deliver_training_result(
            train_dispatch[0],
            _training_result(
                preflight=warning,
                error_type=ErrorType.CONFIRMATION_REQUIRED,
            ),
        )

    assert len(train_dispatch) == 1
    critical.assert_called_once()
    assert "could not verify" in critical.call_args.args[2]


def test_start_training_unknown_retries_once_before_prompt(sidebar, train_dispatch):
    unknown = _training_preflight(vram_risk=RISK_UNKNOWN)
    with (
        patch.object(
            sidebar_module, "ask_confirmation", return_value=False
        ) as question,
    ):
        sidebar.start_training_ui_action()
        first_unknown = _training_result(
            preflight=unknown,
            error_type=ErrorType.CONFIRMATION_REQUIRED,
        )
        _deliver_training_result(train_dispatch[0], first_unknown)
        _deliver_training_result(train_dispatch[1], first_unknown)

    assert len(train_dispatch) == 2
    assert all(not item.args[1].resource_preflight_confirmed for item in train_dispatch)
    question.assert_called_once()


def test_start_training_async_failure_uses_existing_error_surface(
    sidebar, train_dispatch
):
    with (
        patch.object(sidebar_module, "show_error") as critical,
    ):
        sidebar.start_training_ui_action()
        _deliver_training_result(
            train_dispatch[0], _training_result(error_type=ErrorType.TRAINING)
        )

    assert len(train_dispatch) == 1
    critical.assert_called_once()


def test_stop_training(sidebar):
    with patch.object(sidebar_module, "show_warning") as warning:
        sidebar.stop_training()
    warning.assert_called_once()
    assert warning.call_args.args[1] == "Stop Training Blocked"


def test_stop_result_waits_for_stopped_publication_to_disable_control(sidebar):
    result = CommandResult.success_result(
        command_name="stop_training",
        message="Training stop requested.",
        state=None,
        changed_state=ChangedState(training_changed=True),
    )
    sidebar.btn_stop.setEnabled(True)

    published = _availability(
        sidebar, CommandCapability(CommandName.STOP_TRAINING.value, True)
    )
    sidebar.panel._publication_port = SimpleNamespace(
        get_view_publication=lambda: published
    )
    with patch.object(sidebar, "_execute_action", return_value=result) as execute:
        sidebar.stop_training()
    execute.assert_called_once_with(StopTrainingCommand())

    assert sidebar.btn_stop.isEnabled() is True

    sidebar.on_training_stopped(refresh_ready=False)

    assert sidebar.btn_stop.isEnabled() is False


def _availability(sidebar, *capabilities):
    publication = sidebar.panel._publication_port.get_view_publication()
    policy = CapabilityPolicy({item.command_name: item for item in capabilities})
    return replace(publication, capabilities=policy)


@pytest.mark.parametrize(
    "reason",
    [
        "Import EEG data before training.",
        "Preprocess the imported EEG data before training.",
        "Create EEG epochs before configuring training datasets.",
        "Generate datasets before training.",
        "Select a model before training.",
        "Set training options before training.",
        "",
    ],
)
def test_training_start_uses_all_blockers_from_one_publication(sidebar, reason):
    reasons = [reason, "Unrelated later blocker"] if reason else []
    publication = _availability(
        sidebar, CommandCapability("train", not reason, reasons)
    )
    reads = []

    def read():
        reads.append(publication)
        return publication

    sidebar.panel._publication_port = SimpleNamespace(get_view_publication=read)
    sidebar.check_ready_to_train()

    assert len(reads) == 1
    assert sidebar.btn_start.isEnabled() is (not reason)
    assert sidebar.btn_start.toolTip() == ("\n".join(reasons) or "Start Training")
    assert sidebar.findChild(QGroupBox, "TrainingReadiness") is None


def test_start_and_clear_follow_committed_policy_even_after_ack(sidebar):
    clear = CommandCapability(
        CommandName.CLEAR_TRAINING_HISTORY.value,
        False,
        ["Stop training before clearing history."],
    )
    train = CommandCapability("train", False, ["Select a model before training."])
    blocked = _availability(sidebar, train, clear)
    sidebar.check_ready_to_train(publication=blocked)
    assert not sidebar.btn_clear.isEnabled()
    assert sidebar.btn_clear.toolTip() == "Stop training before clearing history."
    assert not sidebar.btn_start.isEnabled()
    _deliver_start_ack(sidebar)
    assert not sidebar.btn_start.isEnabled()
    assert not sidebar.btn_clear.isEnabled()

    can_clear = replace(clear, enabled=True, reasons=[])
    sidebar.check_ready_to_train(publication=_availability(sidebar, train, can_clear))
    assert not sidebar.btn_start.isEnabled()
    assert sidebar.btn_clear.isEnabled()
    assert sidebar.btn_clear.toolTip() == "Clear training history"

    ready = _availability(sidebar, replace(train, enabled=True, reasons=[]), can_clear)
    sidebar.check_ready_to_train(publication=ready)
    assert sidebar.btn_start.isEnabled()
    assert sidebar.btn_start.toolTip() == "Start Training"
    assert sidebar.btn_clear.isEnabled()
    assert sidebar.btn_clear.toolTip() == "Clear training history"


def test_unavailable_or_malformed_publication_disables_previously_enabled_buttons(
    sidebar,
):
    ready = _availability(
        sidebar,
        CommandCapability("train", True),
        CommandCapability(CommandName.CLEAR_TRAINING_HISTORY.value, True),
    )
    for unavailable in (
        None,
        replace(ready, stale=True),
        replace(ready, verified=False),
        SimpleNamespace(usable=False, effective_capabilities=ready.capabilities),
        SimpleNamespace(
            usable=True, effective_capabilities={CommandName.TRAIN: object()}
        ),
    ):
        sidebar.check_ready_to_train(publication=ready)
        assert sidebar.btn_start.isEnabled() and sidebar.btn_clear.isEnabled()
        sidebar.check_ready_to_train(publication=unavailable)
        assert not sidebar.btn_start.isEnabled()
        assert not sidebar.btn_clear.isEnabled()
        assert sidebar.btn_start.toolTip() == "Training state is unavailable right now."
        assert sidebar.findChild(QGroupBox, "TrainingReadiness") is None


@pytest.mark.parametrize(
    "action_name",
    ["select_model", "configure_training", "training_setting"],
)
@pytest.mark.parametrize(
    "review_context",
    [
        pytest.param(None, id="missing-review"),
        pytest.param(
            SimpleNamespace(capability=None, publication_generation=81),
            id="missing-capability",
        ),
    ],
)
def test_training_configuration_fails_before_dialog_without_product_review(
    sidebar,
    modal_alerts,
    action_name,
    review_context,
):
    with (
        patch.object(
            sidebar_module,
            "get_command_review_context",
            return_value=review_context,
        ),
        patch.object(
            sidebar_module,
            "execute_application_command",
        ) as execute,
    ):
        outcome = getattr(sidebar, action_name)()

    assert outcome.status.value == "blocked"
    assert not sidebar.findChildren(sidebar_module.ModelSelectionDialog)
    assert not sidebar.findChildren(sidebar_module.TrainingSettingDialog)
    execute.assert_not_called()
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING


@pytest.mark.parametrize(
    ("action", "command", "missing"),
    [
        ("start_training_ui_action", CommandName.TRAIN, "get_command_review_context"),
        (
            "clear_history",
            CommandName.CLEAR_TRAINING_HISTORY,
            "get_application_view_publication",
        ),
    ],
)
def test_missing_review_blocks_even_an_enabled_action(
    sidebar, modal_alerts, action, command, missing
):
    enabled = CommandCapability(command.value, True)
    published = _availability(sidebar, enabled)
    sidebar.panel._publication_port = SimpleNamespace(
        get_view_publication=lambda: published
    )
    assert published.effective_capabilities.get(command) == enabled
    with (
        patch.object(sidebar_module, missing, return_value=None),
        patch.object(sidebar, "_dispatch_start_training") as dispatch,
        patch.object(sidebar_module, "execute_application_command") as execute,
    ):
        getattr(sidebar, action)()

    execute.assert_not_called()
    dispatch.assert_not_called()
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING


def test_dataset_split_dialog_binding_uses_typed_runtime_callbacks():
    generation = 91
    context_request = DatasetSplitContextRequest(
        publication_generation=generation,
    )
    context_publication = DatasetSplitContextPublication(
        request=context_request,
        generation=generation,
        context=DatasetSplitContext(
            epoch_available=True,
            subject_count=2,
            session_count=1,
            label_count=2,
            trial_count=12,
        ),
    )
    preview_request = DatasetSplitPreviewRequest(
        request_id="preview-91",
        publication_generation=generation,
        specification=DatasetSplitSpecification(
            train_type="Individual",
            is_cross_validation=False,
        ),
    )
    preview_publication = DatasetSplitPreviewPublication(
        request=preview_request,
        generation=generation,
        epoch_token=1,
        rows=(
            DatasetSplitPreviewRow(
                name="Subject 1",
                train_count=8,
                validation_count=2,
                test_count=2,
            ),
        ),
    )

    class Runtime:
        def __init__(self):
            self.context_requests = []
            self.preview_requests = []
            self.cancelled_request_ids = []

        def get_dataset_split_context(self, request):
            self.context_requests.append(request)
            return context_publication

        def get_dataset_split_preview(self, request):
            self.preview_requests.append(request)
            return preview_publication

        def cancel_dataset_split_preview(self, request_id):
            self.cancelled_request_ids.append(request_id)
            return True

    runtime = Runtime()

    binding = get_dataset_split_dialog_binding(
        object(),
        publication_generation=generation,
        runtime=cast(Any, runtime),
    )

    assert binding is not None
    assert runtime.context_requests == [context_request]
    assert binding.split_context is context_publication.context
    assert binding.publication_generation == generation
    assert binding.preview_provider(preview_request) is preview_publication
    assert binding.preview_canceller("preview-91") is True
    assert runtime.preview_requests == [preview_request]
    assert runtime.cancelled_request_ids == ["preview-91"]


def _split_publication(generation):
    command = CommandName.CONFIGURE_DATASET_SPLIT
    return SimpleNamespace(
        generation=generation,
        effective_capabilities={command: CommandCapability(command.value, True)},
    )


def test_split_data_passes_typed_detached_binding_to_dialog(
    sidebar,
):
    from PyQt6.QtWidgets import QDialog

    generation = 92
    publication = _split_publication(generation)
    split_context = DatasetSplitContext(
        epoch_available=True,
        subject_count=2,
        session_count=1,
        label_count=2,
        trial_count=12,
    )
    preview_provider = sidebar.panel._query_port.get_dataset_split_preview
    preview_canceller = sidebar.panel._query_port.cancel_dataset_split_preview
    saved_specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.3",
                    "is_option": True,
                }
            ],
        }
    )
    publication.state = SimpleNamespace(
        dataset=SimpleNamespace(
            split_specification=saved_specification.to_payload(),
        ),
    )
    binding = DatasetSplitDialogBinding(
        split_context=split_context,
        publication_generation=generation,
        preview_provider=preview_provider,
        preview_canceller=preview_canceller,
        initial_specification=saved_specification,
    )
    initial_values = {
        "training_mode": "individual",
        "split_strategy": "subject",
    }

    with (
        patch.object(
            sidebar_module,
            "get_application_view_publication",
            return_value=publication,
        ),
        patch.object(
            sidebar_module,
            "get_dataset_split_dialog_binding",
            return_value=binding,
        ) as get_binding,
        patch.object(
            sidebar_module,
            "DataSplittingDialog",
        ) as dialog,
    ):
        dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
        outcome = sidebar.split_data(suggested_values=initial_values)

    assert outcome.status is InteractionStatus.CANCELLED
    get_binding.assert_called_once_with(
        sidebar,
        runtime=sidebar.panel._query_port,
        publication_generation=generation,
        initial_specification=saved_specification,
    )
    dialog.assert_called_once_with(
        sidebar,
        split_context=split_context,
        publication_generation=generation,
        preview_provider=preview_provider,
        preview_canceller=preview_canceller,
        initial_values=initial_values,
        initial_specification=saved_specification,
    )


@pytest.mark.parametrize(
    "saved_payload",
    [
        {
            "train_type": "Individual",
            "is_cross_validation": False,
            "val_splitters": [],
            "test_splitters": [
                {
                    "split_type": "By Trial (Independent)",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
        },
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                },
                {
                    "split_type": "By Session",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                },
            ],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
        },
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [],
            "test_splitters": [
                {"split_type": "By Trial", "split_unit": "Manual", "value": "0"}
            ],
        },
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [
                {"split_type": "By Subject", "split_unit": "Ratio", "value": "0.2"}
            ],
            "test_splitters": [
                {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"}
            ],
        },
    ],
    ids=(
        "retired-strategy",
        "multiple-validation-rules",
        "removed-manual",
        "coarser-validation",
    ),
)
def test_split_data_warns_and_allows_reconfigure_for_invalid_saved_specification(
    sidebar,
    modal_alerts,
    saved_payload,
):
    from PyQt6.QtWidgets import QDialog

    generation = 94
    publication = _split_publication(generation)
    publication.state = SimpleNamespace(
        dataset=SimpleNamespace(split_specification=saved_payload)
    )
    binding = DatasetSplitDialogBinding(
        split_context=DatasetSplitContext(epoch_available=True, trial_count=12),
        publication_generation=generation,
        preview_provider=sidebar.panel._query_port.get_dataset_split_preview,
        preview_canceller=sidebar.panel._query_port.cancel_dataset_split_preview,
    )

    with (
        patch.object(sidebar, "_application_publication", return_value=publication),
        patch.object(sidebar, "_data_splitting_dialog_context", return_value=binding),
        patch.object(sidebar_module, "DataSplittingDialog") as dialog,
    ):
        dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
        outcome = sidebar.split_data()

    assert outcome.status is InteractionStatus.CANCELLED
    assert modal_alerts == [
        (
            sidebar,
            AlertSeverity.WARNING,
            "Reconfigure Data Splitting",
            "The saved split configuration is no longer supported. Choose a new split configuration.",
        )
    ]
    assert dialog.call_args.kwargs["initial_specification"] is None


def test_split_confirmation_keeps_model_and_training_settings_responsive(epoch_sidebar):
    sidebar = epoch_sidebar
    generation = sidebar._application_publication().generation
    specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Individual",
            "is_cross_validation": False,
            "val_splitters": [],
            "test_splitters": [],
        }
    )
    preview_request = DatasetSplitPreviewRequest(
        request_id="preview-93",
        publication_generation=generation,
        specification=specification,
    )
    receipt = DatasetSplitPreviewPublication(
        request=preview_request,
        generation=generation,
        epoch_token=1,
        rows=(
            DatasetSplitPreviewRow(
                name="S01",
                train_count=8,
                validation_count=2,
                test_count=2,
            ),
        ),
    ).receipt

    def accept_preview(dialog):
        assert dialog.split_context.epoch_available
        assert dialog.publication_generation == generation
        dialog.split_result = specification.to_payload()
        dialog.split_preview_receipt = receipt
        dialog.accept()
        return dialog.result()

    dispatched: list[tuple[Any, dict[str, Any]]] = []

    def dispatch(command, **kwargs):
        dispatched.append((command, kwargs))
        kwargs["busy_target"].set_busy(True)
        return True

    with (
        patch.object(sidebar_module.DataSplittingDialog, "exec", accept_preview),
        patch.object(sidebar, "_execute_action_async", side_effect=dispatch),
    ):
        outcome = sidebar.split_data()

    assert len(dispatched) == 1
    assert outcome.message == "Data splitting settings will be saved."
    command, kwargs = dispatched[0]
    assert command.preview_receipt is receipt
    assert kwargs["expected_publication_generation"] == generation
    assert kwargs["busy_target"] is sidebar
    assert sidebar.btn_start.isEnabled() is False
    assert sidebar.btn_model.isEnabled() is True
    assert sidebar.btn_setting.isEnabled() is True


def test_data_splitting_context_fails_closed_when_product_binding_disappears(
    sidebar,
):
    with (
        patch.object(
            sidebar_module,
            "get_dataset_split_dialog_binding",
            return_value=None,
        ) as get_binding,
        patch.object(sidebar_module, "show_warning") as warning,
    ):
        context = sidebar._data_splitting_dialog_context(
            expected_publication_generation=91,
        )

    assert context is None
    get_binding.assert_called_once_with(
        sidebar,
        runtime=sidebar.panel._query_port,
        publication_generation=91,
    )
    warning.assert_called_once_with(
        sidebar,
        "Data Splitting Blocked",
        (
            "XBrainLab could not safely complete this action from the current "
            "window state. Refresh the workflow and try again."
        ),
    )


def test_data_splitting_context_stale_publication_requires_review(sidebar):
    error = PreconditionError(
        "The application data changed before dataset splitting could begin.",
        diagnostics={
            "requested_generation": 92,
            "current_generation": 93,
        },
    )

    with (
        patch.object(
            sidebar_module, "get_dataset_split_dialog_binding", side_effect=error
        ),
        patch.object(sidebar_module, "show_warning") as warning,
    ):
        binding = sidebar._data_splitting_dialog_context(
            expected_publication_generation=92,
        )

    assert binding is None
    warning.assert_called_once_with(
        sidebar,
        "Review Data Splitting Again",
        str(error),
    )


def test_on_training_stopped(sidebar):
    sidebar.on_training_stopped()
    # Button should revert to "Start Training" (primary color)
    # Checking text might differ based on UI implementation details,
    # but we can check if it's enabled and set to primary/success style logic if verified.
    assert sidebar.btn_start.text() == "Start Training"
    # Stop settles the stop control; readiness remains owned by the next
    # committed publication rather than a stale local snapshot.
    assert sidebar.btn_start.isEnabled() is False
