import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QGroupBox,
    QLabel,
    QMainWindow,
    QPushButton,
)

from tests.unit.backend.application.application_test_support import _positive_epoch_data
from tests.unit.ui.panel_support import forbid_calls, training_sidebar
from tests.unit.ui.publication_support import PublicationPort
from tests.unit.ui.training.recommendations import (
    preview_request,
    preview_result,
)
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
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import (
    RISK_BLOCKING,
    RISK_SAFE,
    RISK_UNKNOWN,
    RISK_WARNING,
    TrainingResourcePreviewReceipt,
    TrainingResourcePreviewResult,
)
from XBrainLab.backend.application.resource_preflight import (
    ResourceConfirmationChallenge,
    ResourcePreflightView,
)
from XBrainLab.backend.application.runtime import get_application_service
from XBrainLab.backend.application.training_recommendation import (
    TrainingRecommendationField,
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
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingTerminalOutcome,
)
from XBrainLab.ui.application_capabilities import (
    CommandReviewContext,
)
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.training import sidebar as sidebar_module
from XBrainLab.ui.panels.training.sidebar import TrainingSidebar
from XBrainLab.ui.styles.stylesheets import Stylesheets


@pytest.fixture
def sidebar(qtbot):
    with training_sidebar(qtbot, Study()) as controls:
        yield controls


@pytest.fixture
def epoch_sidebar(qtbot):
    study = Study()
    study.data_manager.epoch_data = _positive_epoch_data()
    with training_sidebar(qtbot, study) as controls:
        yield controls


def _training_preflight(
    risk: str = RISK_SAFE, token: str | None = None, **details
) -> ResourcePreflightView:
    """Exercise the wire contract with the memory figures shown in the prompt."""
    challenge = None
    if token:
        challenge = ResourceConfirmationChallenge(
            challenge_id=token,
            command_name="start_training",
            scope_fingerprint="scope-1",
            ttl_seconds=120,
            configuration_fingerprint="configuration-1",
            preflight_fingerprint="preflight-1",
        )
    blocked = risk == RISK_BLOCKING
    message = {
        RISK_SAFE: "Training RAM check: Safe",
        RISK_WARNING: "Training configuration is close to available GPU memory.",
        RISK_BLOCKING: "Training dataset is too large for available RAM.",
        RISK_UNKNOWN: "Unable to estimate GPU memory.",
    }[risk]
    memory = {
        "required_memory_bytes": 7 * 1024**3,
        "available_memory_bytes": 8 * 1024**3,
    }
    return ResourcePreflightView.create(
        risk_level=risk,
        message=message,
        requires_confirmation=risk in (RISK_WARNING, RISK_UNKNOWN),
        issues=(message,) if blocked else (),
        warnings=(message,) if risk == RISK_WARNING else (),
        unknowns=(message,) if risk == RISK_UNKNOWN else (),
        challenge=challenge,
        suggestions=("use a smaller dataset split",),
        details={
            **details,
            **memory,
            "dataset_ram_risk_level": risk if blocked else RISK_SAFE,
            "vram_risk_level": RISK_SAFE if blocked else risk,
            "vram": {
                **memory,
                "batch_size": 256,
                "gpu_name": "NVIDIA Test GPU",
                "suggestions": ["reduce batch size"],
            },
        },
    )


@pytest.fixture
def preview_runtime(epoch_sidebar):
    runtime = get_application_service(epoch_sidebar.panel._query_port.study)
    generation = runtime.get_view_publication().generation
    drafts = [preview_request(generation, generation=index) for index in (1, 2, 3)]
    try:
        yield runtime, drafts
    finally:
        assert runtime.training_resource_preview.close(timeout=2.0)


@pytest.fixture
def blocked_preview(preview_runtime, monkeypatch):
    runtime, drafts = preview_runtime
    started = threading.Event()
    release = threading.Event()
    requests = []

    def preview(request, _context):
        requests.append(request.request_generation)
        started.set()
        assert release.wait(timeout=2)
        return preview_result(
            request,
            publication=drafts[0].publication_generation,
            warning="Batch size was reduced for available GPU memory.",
        )

    monkeypatch.setattr(runtime.training_commands, "get_resource_preview", preview)
    try:
        yield runtime, drafts, started, release, requests
    finally:
        release.set()


def test_training_resource_preview_is_single_flight_and_delivers_only_latest(
    epoch_sidebar, qtbot, blocked_preview
):
    _, drafts, started, release, requests = blocked_preview
    dispatch = epoch_sidebar._dispatch_training_resource_preview
    superseded, delivered = [], []
    assert dispatch(drafts[0], superseded.append)
    qtbot.waitUntil(started.is_set, timeout=1000)
    assert dispatch(drafts[1], superseded.append)
    assert dispatch(drafts[2], delivered.append)
    assert requests == [1]
    release.set()
    qtbot.waitUntil(lambda: bool(delivered), timeout=2000)
    assert requests == [1, 3]
    assert not superseded
    assert [result.request_generation for result in delivered] == [3]


def test_failed_resource_preview_replacement_drops_completed_older_draft(
    epoch_sidebar,
    qtbot,
    preview_runtime,
    monkeypatch,
):
    sidebar = epoch_sidebar
    port, drafts = preview_runtime
    monkeypatch.setattr(
        port.training_commands,
        "get_resource_preview",
        lambda request, _context: preview_result(
            request, publication=drafts[0].publication_generation
        ),
    )
    coordinator = port.training_resource_preview
    delivered: list[TrainingResourcePreviewResult] = []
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
    qtbot, blocked_preview
):
    runtime, drafts, worker_started, release_worker, _ = blocked_preview
    coordinator = runtime.training_resource_preview

    # A plain host keeps ownership of close handling with the sidebar event filter.
    class PreviewHost(QMainWindow):
        def __init__(self):
            super().__init__()
            self.main_window = None
            self._query_port = runtime
            self._publication_port = self._action_port = None

    panel = PreviewHost()
    qtbot.addWidget(panel)
    sidebar = TrainingSidebar(panel, parent=None)
    qtbot.addWidget(sidebar)
    delivered: list[TrainingResourcePreviewResult] = []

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
    qtbot.waitUntil(
        lambda: bool(coordinator.background_work_snapshot()["idle"]),
        timeout=1000,
    )
    assert coordinator.background_work_snapshot()["remaining_workers"] == 0
    assert not worker.is_alive()
    assert delivered == []


def test_desktop_fences_preview_once_and_reopens_after_cancel(
    make_main_window, preview_runtime, qtbot
):
    service, drafts = preview_runtime
    window = make_main_window(service.study)
    panel = window._materialize_panel(2)
    assert panel is window.training_panel
    preview = service.training_resource_preview
    before = service.shutdown_lifecycle.snapshot()
    with (
        patch.object(preview, "begin_close", wraps=preview.begin_close) as begin,
        patch.object(preview, "cancel_close", wraps=preview.cancel_close) as cancel,
    ):
        window._begin_close_attempt()
        assert window._ensure_shutdown_fence_for_close()
        fenced = service.shutdown_lifecycle.snapshot()
        assert fenced.fenced and fenced.fence_generation == before.fence_generation + 1
        assert panel.sidebar._training_resource_preview_shutdown_requested
        window._cancel_close_attempt()
        assert not service.shutdown_lifecycle.snapshot().fenced
        assert not panel.sidebar._training_resource_preview_shutdown_requested
    begin.assert_called_once_with()
    cancel.assert_called_once_with()
    retried: list[TrainingResourcePreviewResult] = []
    draft = replace(drafts[1], device="cpu")
    assert panel.sidebar._dispatch_training_resource_preview(draft, retried.append)
    qtbot.waitUntil(lambda: len(retried) == 1, timeout=5000)
    assert retried[0].request_generation == 2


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
    current = sidebar._application_publication()
    epoch = replace(current.state.epoch, event_ids={"right": 1, "left": 0})
    sidebar.panel._publication_port = PublicationPort(
        replace(current, state=replace(current.state, epoch=epoch))
    )
    with patch.object(
        sidebar,
        "_training_option_snapshot",
        return_value={
            "class_weight_mode": "custom",
            "custom_class_weights": {"left": 2.0, "right": 1.0},
            "class_map_fingerprint": "stale",
        },
    ):
        initial = sidebar._training_setting_initial_option(None)

    assert initial["class_map"] == {0: "left", 1: "right"}
    assert initial["class_map_fingerprint"] == class_map_fingerprint(
        {0: "left", 1: "right"}
    )


@pytest.mark.parametrize(("saved", "active_count"), [(True, 0), (False, 3)])
def test_only_saved_preview_can_enable_validation_before_materialization(
    sidebar, saved, active_count
):
    current = sidebar._application_publication()
    dataset = replace(
        current.state.dataset,
        split_spec_saved=saved,
        split_materialized=False,
        split_preview_summary={"validation_count": 3},
        active_split_summary={"val_count": active_count},
    )
    sidebar.panel._publication_port = PublicationPort(
        replace(current, state=replace(current.state, dataset=dataset))
    )
    initial = sidebar._training_setting_initial_option(None)
    assert initial["validation_samples_available"] is saved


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
def test_resource_confirmation_message_preserves_risk_labels(risk, label):
    view = ResourcePreflightView.create(
        risk_level=risk,
        requires_confirmation=risk in {RISK_WARNING, RISK_UNKNOWN},
        message="Resource preflight",
        details={"dataset_ram_risk_level": risk, "vram_risk_level": risk},
    )

    message = sidebar_module.training_resource_message(view)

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


@pytest.mark.parametrize(
    ("action", "title"),
    [
        ("start_training_ui_action", "Training Not Ready"),
        ("stop_training", "Stop Training Blocked"),
    ],
)
def test_training_action_requires_typed_context(sidebar, action, title, modal_alerts):
    getattr(sidebar, action)()
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    assert alert[2] == title


def _training_result(
    *,
    preflight: ResourcePreflightView | None = None,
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

    with forbid_calls(sidebar, "check_ready_to_train"):
        _deliver_start_ack(sidebar)
    assert sidebar.btn_stop.isEnabled() is True


def test_duplicate_late_train_results_cannot_overwrite_terminal_publication(sidebar):
    sidebar.on_training_started(refresh_ready=False)
    sidebar.on_training_stopped(refresh_ready=False)

    for _ in range(2):
        _deliver_start_ack(sidebar)
    assert sidebar.btn_stop.isEnabled() is False


@pytest.mark.parametrize(
    ("usable", "state", "expected"),
    [
        (True, TrainingOutcomeState.COMPLETED, ""),
        (True, TrainingOutcomeState.FAILED, ""),
        (True, TrainingOutcomeState.CANCELLED, ""),
        (True, TrainingOutcomeState.RUNNING, "Training started"),
        (False, TrainingOutcomeState.RUNNING, ""),
        (True, None, ""),
    ],
)
def test_train_ack_only_reports_started_for_nonterminal_publication(
    sidebar, usable, state, expected
):
    publication = sidebar._application_publication()
    if state is None:
        sidebar.panel._publication_port = None
    else:
        training = replace(
            publication.state.training, terminal_outcome=TrainingTerminalOutcome(state)
        )
        current = replace(
            publication,
            verified=usable,
            state=replace(publication.state, training=training),
        )
        sidebar.panel._publication_port = SimpleNamespace(
            get_view_publication=lambda: current
        )

    bar = sidebar.panel.window().statusBar()
    bar.clearMessage()
    with forbid_calls(sidebar, "check_ready_to_train"):
        _deliver_start_ack(sidebar)

    assert bar.currentMessage() == expected


@pytest.mark.parametrize(
    "with_details", [True, False], ids=["detailed", "no-option-snapshot"]
)
def test_start_training_warning_is_confirmed_on_gui_then_redispatched(
    sidebar, train_dispatch, with_details, monkeypatch
):
    receipt = "training-receipt-1" if with_details else "training-receipt-2"
    details = (
        {"model_name": "EEGNet", "training_batch_size": 256} if with_details else {}
    )
    warning = _training_preflight(RISK_WARNING, receipt, **details)
    if not with_details:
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
        assert message.count("reduce batch size") == 1
        assert message.count("use a smaller dataset split") == 1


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
    inspected = not timer.isActive()
    timer.stop()
    assert inspected, "The settings decision must pass through the visible dialog"
    assert not modal_alerts


def _commit_settings(sidebar, service, generation, **suggestions):
    """Observe the actual command pair and return the committed draft."""
    with patch.object(service, "execute", wraps=service.execute) as execute:
        outcome = sidebar.training_setting(suggested_values=suggestions)
    assert outcome.status is InteractionStatus.COMPLETED
    snapshot, commit = execute.call_args_list
    assert isinstance(snapshot.args[0], QueryStateCommand)
    assert isinstance(commit.args[0], ConfigureTrainingCommand)
    assert snapshot.kwargs["expected_publication_generation"] == generation
    assert commit.kwargs["expected_publication_generation"] == generation
    saved = service.get_view_publication()
    assert saved.generation > generation
    submitted = commit.args[0]
    assert saved.state.training.training_option["batch_size"] == submitted.batch_size
    return submitted


def test_training_settings_bind_snapshot_and_apply_to_one_reviewed_generation(
    sidebar, review_settings
):
    service = get_application_service(sidebar.panel._query_port.study)
    generation = service.get_view_publication().generation

    def check_draft(dialog):
        assert dialog.bs_entry.text() == "8"

    review_settings(check_draft, accept=True)
    assert (
        _commit_settings(sidebar, service, generation, batch_size="8").batch_size == 8
    )


def _assert_displayed_settings(dialog, *, epoch, batch, rate):
    assert dialog.epoch_entry.text() == epoch
    assert dialog.bs_entry.text() == batch
    assert dialog.lr_entry.text() == rate
    assert dialog.optim.__name__ == "AdamW"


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

    def check_draft(dialog):
        _assert_displayed_settings(dialog, epoch="61", batch="12", rate="0.002")
        assert dialog.evaluation_combo.currentData().value == "Best validation loss"
        assert dialog.repeat_entry.text() == "3"
        assert dialog.use_cpu
        assert dialog.get_recommendation().manual_fields == (
            TrainingRecommendationField.EPOCHS,
            TrainingRecommendationField.BATCH_SIZE,
            TrainingRecommendationField.LEARNING_RATE,
        )

    review_settings(check_draft, accept=True)
    with patch.object(
        service, "get_training_recommendation", return_value=recommendation
    ) as recommend:
        submitted = _commit_settings(
            sidebar, service, generation, epoch="61", learning_rate="0.002"
        )

    recommend.assert_called_once_with(expected_publication_generation=generation)
    assert (submitted.epoch, submitted.batch_size, submitted.learning_rate) == (
        61,
        12,
        0.002,
    )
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
    requests = []

    def unavailable(**context):
        requests.append(context)
        raise PreconditionError("Recommendation context is changing.")

    with patch.object(service, "get_training_recommendation", unavailable):
        outcome = sidebar.training_setting()
    assert outcome.status is InteractionStatus.CANCELLED
    assert len(requests) == 1
    assert recommendations == [None]


def test_device_recommendation_uses_same_detached_publication_context(sidebar):
    cpu = _recommended_settings(
        "cpu", epochs=40, optimizer="AdamW", learning_rate=0.0005
    )
    gpu = _recommended_settings(
        "gpu", epochs=40, optimizer="AdamW", learning_rate=0.0005, batch_size=8
    )
    requests = []

    def recommend(*, expected_publication_generation, prospective_device):
        requests.append((expected_publication_generation, prospective_device))
        return {"cpu": cpu, "cuda:0": gpu}[prospective_device]

    with patch.object(
        type(sidebar.panel._query_port),
        "get_training_recommendation",
        staticmethod(recommend),
    ):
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
    assert requests == [(74, "cpu"), (74, "cuda:0")]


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

    def check_draft(dialog):
        assert service.get_view_publication().generation == before.generation
        assert not service.get_view_publication().state.training.has_model
        _assert_displayed_settings(dialog, epoch="75", batch="16", rate="0.0003")

    review_settings(check_draft, accept=True)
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
    assert (
        service.get_state().training.training_option
        == publication.state.training.training_option
    )


def test_start_training_blocking_result_opens_adjust_settings_without_retry(
    sidebar, train_dispatch
):
    blocking_result = _training_preflight(RISK_BLOCKING)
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


@pytest.mark.parametrize("missing_receipt", [True, False])
def test_training_start_failure_does_not_retry(
    sidebar, train_dispatch, missing_receipt, modal_alerts
):
    result = (
        _training_result(
            preflight=_training_preflight(RISK_WARNING),
            error_type=ErrorType.CONFIRMATION_REQUIRED,
        )
        if missing_receipt
        else _training_result(error_type=ErrorType.TRAINING)
    )
    sidebar.start_training_ui_action()
    with patch.object(sidebar_module, "ask_confirmation", return_value=True):
        _deliver_training_result(train_dispatch[0], result)
    assert len(train_dispatch) == 1
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.CRITICAL
    if missing_receipt:
        assert "could not verify" in alert[3]


def test_start_training_unknown_retries_once_before_prompt(sidebar, train_dispatch):
    receipt = "unknown-receipt"
    unknown = _training_preflight(RISK_UNKNOWN, receipt)
    service = get_application_service(sidebar.panel._action_port.study)
    with (
        patch.object(
            sidebar_module, "ask_confirmation", return_value=False
        ) as question,
        patch.object(service, "execute", wraps=service.execute) as dispatch,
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
    dispatch.assert_called_once_with(
        sidebar_module.DiscardTrainingPreparationCommand(
            resource_preflight_token=receipt
        ),
        expected_publication_generation=61,
    )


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
    commands = []

    def execute(command):
        commands.append(command)
        return result

    with patch.object(sidebar, "_execute_action", execute):
        sidebar.stop_training()
    assert commands == [StopTrainingCommand()]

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
        forbid_calls(sidebar_module, "execute_application_command"),
    ):
        outcome = getattr(sidebar, action_name)()

    assert outcome.status.value == "blocked"
    assert not sidebar.findChildren(sidebar_module.ModelSelectionDialog)
    assert not sidebar.findChildren(sidebar_module.TrainingSettingDialog)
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
        forbid_calls(
            get_application_service(sidebar.panel._action_port.study), "execute"
        ),
    ):
        getattr(sidebar, action)()

    assert sidebar._training_operation_presenter.active_operation_id is None
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING


def _open_saved_split(sidebar, payload, suggestions=None):
    # Change only persisted metadata. Let the real runtime validate the generation.
    current = sidebar._application_publication()
    dataset = replace(current.state.dataset, split_specification=payload)
    review = replace(current, state=replace(current.state, dataset=dataset))
    opened = []

    def reject(dialog):
        opened.append(dialog)
        return QDialog.DialogCode.Rejected

    with (
        patch.object(sidebar, "_application_publication", return_value=review),
        patch.object(sidebar_module.DataSplittingDialog, "exec", reject),
    ):
        outcome = sidebar.split_data(suggested_values=suggestions)

    assert outcome.status is InteractionStatus.CANCELLED
    [dialog] = opened
    assert dialog.publication_generation == current.generation
    assert dialog.split_context.epoch_available
    return dialog


def _saved_split(test, *validation, mode="Full Data"):
    return {
        "train_type": mode,
        "is_cross_validation": False,
        "val_splitters": list(validation),
        "test_splitters": [test],
    }


def _ratio(split_type, value="0.2"):
    return {
        "split_type": split_type,
        "split_unit": "Ratio",
        "value": value,
        "is_option": True,
    }


def test_split_data_restores_reviewed_specification_and_suggestions(epoch_sidebar):
    saved = DatasetSplitSpecification.from_payload(
        _saved_split(_ratio("By Trial", "0.3"))
    )
    suggestions = {"training_mode": "individual", "split_strategy": "subject"}
    dialog = _open_saved_split(epoch_sidebar, saved.to_payload(), suggestions)
    assert dialog.initial_specification == saved
    assert dialog.initial_values == suggestions


@pytest.mark.parametrize(
    "saved_payload",
    [
        _saved_split(_ratio("By Trial (Independent)"), mode="Individual"),
        _saved_split(_ratio("By Trial"), _ratio("By Trial"), _ratio("By Session")),
        _saved_split({"split_type": "By Trial", "split_unit": "Manual", "value": "0"}),
        _saved_split(
            {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"},
            {"split_type": "By Subject", "split_unit": "Ratio", "value": "0.2"},
        ),
    ],
    ids=(
        "retired-strategy",
        "multiple-validation-rules",
        "removed-manual",
        "coarser-validation",
    ),
)
def test_split_data_warns_and_allows_reconfigure_for_invalid_saved_specification(
    epoch_sidebar,
    modal_alerts,
    saved_payload,
):
    sidebar = epoch_sidebar
    dialog = _open_saved_split(sidebar, saved_payload)
    assert modal_alerts == [
        (
            sidebar,
            AlertSeverity.WARNING,
            "Reconfigure Data Splitting",
            "The saved split configuration is no longer supported. Choose a new split configuration.",
        )
    ]
    assert dialog.initial_specification is None


def test_data_splitting_context_stale_publication_requires_review(
    epoch_sidebar, modal_alerts
):
    sidebar = epoch_sidebar
    current = sidebar._application_publication()
    stale = replace(current, generation=current.generation + 1)
    with patch.object(sidebar, "_application_publication", return_value=stale):
        outcome = sidebar.split_data()
    assert outcome.status is InteractionStatus.BLOCKED
    [alert] = modal_alerts
    assert alert[:3] == (sidebar, AlertSeverity.WARNING, "Review Data Splitting Again")
    assert alert[3]
    assert not sidebar.findChildren(sidebar_module.DataSplittingDialog)


def test_on_training_stopped(sidebar):
    sidebar.on_training_stopped()
    # Button should revert to "Start Training" (primary color)
    # Checking text might differ based on UI implementation details,
    # but we can check if it's enabled and set to primary/success style logic if verified.
    assert sidebar.btn_start.text() == "Start Training"
    # Stop settles the stop control; readiness remains owned by the next
    # committed publication rather than a stale local snapshot.
    assert sidebar.btn_start.isEnabled() is False
