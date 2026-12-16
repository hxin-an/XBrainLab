"""Tests for UI reads of ApplicationService command capabilities."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from weakref import ref

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QThread, QTimer
from PyQt6.QtWidgets import QWidget

from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _reviewed_boundary,
    settle_montage_after_capture,
)
from XBrainLab.backend.application import (
    ChangedState,
    Command,
    CommandCapability,
    CommandName,
    CommandResult,
    EvaluateCommand,
    PreprocessCommand,
    PreprocessOperation,
    QueryStateCommand,
    ResetSessionCommand,
    TrainCommand,
    get_application_service,
)
from XBrainLab.backend.application.epoch_context import EpochDialogContext
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.owned_work import OwnedWorkPhase
from XBrainLab.backend.application.runtime import get_initialized_application_service
from XBrainLab.backend.application.view_publication import (
    APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT,
    PUBLIC_VIEW_UNAVAILABLE_MESSAGE,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui import (
    application_capabilities,
    async_command_runner,
)
from XBrainLab.ui.application_capabilities import (
    ApplicationUiRuntime,
    application_background_tasks_idle,
    cancel_application_operation,
    execute_application_command,
    execute_application_command_async,
    get_command_capability,
    get_command_review_context,
    get_epoch_dialog_context,
    get_interpretation_review,
    get_training_model_signal_context,
    release_application_shutdown_fence,
    request_application_shutdown_fence,
)
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionSession,
    InteractionCompletionStatus,
    bind_interaction_completion,
)


@pytest.fixture
def runtime():
    """Exercise the production UI adapter and operation registry for each study."""
    runtime = ApplicationUiRuntime(Study())
    service = get_application_service(runtime.study)
    yield runtime
    # A held worker or injected result skips the normal execute() terminal.
    for operation in service.owned_work.active_snapshots():
        service.fail_owned_operation(operation.operation_id, message="Test teardown")
    service.close()


@pytest.fixture
def execute(runtime, monkeypatch):
    """Control command timing or outcomes without simulating UI ownership."""
    command = Mock()
    monkeypatch.setattr(get_application_service(runtime.study), "execute", command)
    return command


class _StudyWidget(QWidget):
    def __init__(self, study):
        super().__init__()
        self.main_window = SimpleNamespace(study=study, _closing_in_progress=False)
        self.busy_states: list[bool] = []

    def set_busy(self, busy: bool):
        self.busy_states.append(bool(busy))


def _study_widget(qtbot, study):
    widget = _StudyWidget(study)
    qtbot.addWidget(widget)
    return widget


def _busy_widget(qtbot):
    widget = _study_widget(qtbot, Study())
    return widget, widget.busy_states


def _query_result(*, raw_changed=False):
    return CommandResult.success_result(
        command_name="query_state",
        message="ok",
        state=None,
        changed_state=ChangedState(raw_changed=raw_changed),
    )


def _capture_queued_workers(monkeypatch):
    """Hold the actual workers until the test delivers a result or terminal."""
    workers = []
    pool = SimpleNamespace(start=workers.append)
    monkeypatch.setattr(
        async_command_runner.QThreadPool, "globalInstance", lambda: pool
    )
    return workers


def test_saved_preview_callback_resolves_current_desktop_service():
    renderer = SimpleNamespace(service=None)

    class Host:
        def _ensure_application_publication_renderer(self):
            return renderer

    host = Host()
    runtime = ApplicationUiRuntime(Study(), ref(host))
    cancel = runtime.cancel_dataset_split_preview
    calls = []
    for name in ("first", "replacement"):
        renderer.service = SimpleNamespace(
            cancel_dataset_split_preview=lambda request, source=name: calls.append(
                (source, request)
            )
            or True
        )
        assert cancel("preview") is True
    assert calls == [("first", "preview"), ("replacement", "preview")]


def test_ui_capability_helper_returns_application_policy(qtbot):
    study = Study()
    widget = _study_widget(qtbot, study)
    ui_capability = get_command_capability(widget, CommandName.TRAIN)
    backend_capability = (
        get_application_service(study).get_capabilities().get(CommandName.TRAIN)
    )

    assert ui_capability is not None
    assert ui_capability.enabled == backend_capability.enabled
    assert ui_capability.reasons == backend_capability.reasons


def test_application_runtime_does_not_follow_dynamic_mock_parent_chain():
    context = MagicMock()
    context.study = Study()

    runtime = application_capabilities.application_ui_runtime(context)

    assert runtime is not None
    context.parent.assert_not_called()


@pytest.mark.parametrize("previously_open", (False, True))
def test_unsubscribe_after_desktop_destruction_leaves_service_closed(
    qapp,
    previously_open: bool,
) -> None:
    study = Study()
    host = QWidget()
    host_ref = ref(host)
    runtime = ApplicationUiRuntime(study, host_ref)
    if previously_open:
        get_application_service(study).close()
    del host
    assert host_ref() is None

    runtime.unsubscribe(APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT, lambda: None)

    assert get_initialized_application_service(study) is None


def test_unsubscribe_removes_callback_from_live_service_after_desktop_destruction(
    qapp,
) -> None:
    study = Study()
    host = QWidget()
    runtime = ApplicationUiRuntime(study, ref(host))
    service = get_application_service(study)
    received: list[str] = []
    callback = received.append
    event = APPLICATION_VIEW_PUBLICATION_CHANGED_EVENT
    try:
        runtime.subscribe(event, callback)
        service.notify(event, "before")
        del host
        runtime.unsubscribe(event, callback)
        service.notify(event, "after")

        assert received == ["before"]
    finally:
        service.close()


@pytest.mark.parametrize("device", ("cpu", " "))
def test_study_runtime_accepts_prospective_training_device(device: str) -> None:
    study = Study()
    service = get_application_service(study)
    runtime = ApplicationUiRuntime(study)
    try:
        if device.strip():
            recommendation = runtime.get_training_recommendation(
                prospective_device=device,
            )
            assert recommendation == service.get_training_recommendation(
                prospective_device=device,
            )
        else:
            with pytest.raises(
                PreconditionError,
                match="Prospective training device is invalid",
            ):
                runtime.get_training_recommendation(prospective_device=device)
    finally:
        service.close()


@pytest.fixture
def publications(runtime, monkeypatch):
    service = get_application_service(runtime.study)
    read = service.get_view_publication
    observed = []

    def record_publication():
        publication = read()
        observed.append(publication)
        return publication

    monkeypatch.setattr(service, "get_view_publication", record_publication)
    return observed


def test_ui_publication_helper_returns_one_full_application_publication(
    qtbot, runtime, publications
):
    widget = QWidget()
    qtbot.addWidget(widget)
    observed = application_capabilities.get_application_view_publication(
        widget,
        runtime=runtime,
    )
    [publication] = publications
    assert observed is publication


def test_command_review_context_binds_capability_to_one_publication(
    qtbot, runtime, publications
):
    widget = QWidget()
    qtbot.addWidget(widget)
    context = get_command_review_context(
        widget,
        CommandName.REMOVE_FILES,
        runtime=runtime,
    )

    [publication] = publications
    assert context is not None
    assert context.publication_generation == publication.generation
    assert context.capability == publication.effective_capabilities.get(
        CommandName.REMOVE_FILES
    )


@pytest.mark.parametrize("read", [get_command_capability, get_command_review_context])
def test_missing_published_decision_never_uses_a_later_generation(qtbot, read, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    service = get_application_service(runtime.study)
    publication = service.get_view_publication()
    partial = replace(publication.capabilities, capabilities={})
    with (
        patch.object(
            service,
            "get_view_publication",
            return_value=replace(publication, capabilities=partial),
        ) as publication_read,
        patch.object(service, "execute") as command,
    ):
        assert read(widget, CommandName.CONFIGURE_TRAINING, runtime=runtime) is None
    publication_read.assert_called_once_with()
    command.assert_not_called()


def test_interpretation_review_helper_reads_application_runtime(qtbot, runtime) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    expected = {
        "candidate": {"candidate_id": "candidate-1"},
        "validation_decision": {"decision": "needs_confirmation"},
    }

    with patch.object(
        get_application_service(runtime.study),
        "get_interpretation_review",
        return_value=expected,
    ):
        assert get_interpretation_review(widget, runtime=runtime) == expected


def test_background_task_idle_helper_uses_runtime_lifecycle_boundary(qtbot, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    service = get_application_service(runtime.study)
    operation = service.begin_owned_operation(QueryStateCommand())
    with patch.object(
        service, "wait_for_background_tasks", wraps=service.wait_for_background_tasks
    ) as wait:
        assert (
            application_background_tasks_idle(widget, runtime=runtime, timeout=0.0)
            is False
        )
    wait.assert_called_once_with(timeout=0.0)
    service.fail_owned_operation(operation.operation_id, message="Worker did not run")
    assert application_background_tasks_idle(widget, runtime=runtime, timeout=0.0)


def test_ui_capability_helper_fails_closed_for_stale_publication(qtbot, runtime):
    study = Study()
    widget = _study_widget(qtbot, study)
    publication = get_application_service(study).get_view_publication()
    stale_publication = replace(
        publication,
        stale=True,
        refresh_error="backend refresh failed",
    )
    with patch.object(
        get_application_service(runtime.study),
        "get_view_publication",
        return_value=stale_publication,
    ):
        capability = get_command_capability(widget, CommandName.TRAIN, runtime=runtime)

    assert capability is not None
    assert capability.enabled is False
    assert capability.can_auto_execute is False
    assert capability.reasons == [PUBLIC_VIEW_UNAVAILABLE_MESSAGE]
    assert "backend refresh failed" not in capability.reasons


def test_ui_capability_helper_ignores_non_product_study(qtbot):
    widget = _study_widget(qtbot, object())

    assert get_command_capability(widget, CommandName.TRAIN) is None


def test_application_publication_read_failure_fails_closed(qtbot, monkeypatch):
    study = Study()
    widget = _study_widget(qtbot, study)
    service = get_application_service(study)

    def unavailable():
        raise RuntimeError("authoritative publication unavailable")

    monkeypatch.setattr(service, "get_view_publication", unavailable)

    publication = application_capabilities.get_application_view_publication(
        widget,
    )
    capability = get_command_capability(
        widget,
        CommandName.TRAIN,
    )

    assert publication is None
    assert capability is None


def test_invalid_application_publication_shape_fails_closed(qtbot, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    with patch.object(
        get_application_service(runtime.study),
        "get_view_publication",
        return_value={"verified": True},
    ) as read:
        publication = application_capabilities.get_application_view_publication(
            widget, runtime=runtime
        )

    assert publication is None
    read.assert_called_once_with()


def test_epoch_dialog_context_delegates_one_typed_runtime_read(qtbot, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    expected = EpochDialogContext(
        capability=CommandCapability(CommandName.CREATE_EPOCH.value, True),
        epoch_handoff={"ready": True},
        epoch_setup={"available_events": [{"name": "Left hand", "count": 2}]},
        publication_generation=7,
        usable=True,
        unavailable_reason=None,
    )
    service = get_application_service(runtime.study)
    with (
        patch.object(
            service, "get_epoch_dialog_context", return_value=expected
        ) as read,
        patch.object(service, "get_view_publication") as publication,
        patch.object(service, "execute") as command,
    ):
        context = get_epoch_dialog_context(widget, runtime=runtime)

    assert context is expected
    read.assert_called_once_with()
    publication.assert_not_called()
    command.assert_not_called()


def test_training_model_signal_context_delegates_detached_runtime_read(qtbot, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    source = {
        "n_classes": 4,
        "channels": 22,
        "samples": 256,
        "sfreq": 128.0,
        "chs_info": [],
    }
    service = get_application_service(runtime.study)
    with (
        patch.object(
            service, "get_training_model_signal_context", return_value=source
        ) as read,
        patch.object(service, "get_view_publication") as publication,
        patch.object(service, "execute") as command,
    ):
        context = get_training_model_signal_context(widget, runtime=runtime)

    assert context == source
    assert context is not source
    read.assert_called_once_with()
    publication.assert_not_called()
    command.assert_not_called()


def test_epoch_dialog_context_returns_typed_unavailable_on_runtime_error(
    qtbot, monkeypatch
):
    study = Study()
    widget = _study_widget(qtbot, study)
    service = get_application_service(study)
    reads = []

    def unavailable():
        reads.append(True)
        raise RuntimeError("authoritative context read failed")

    monkeypatch.setattr(service, "get_epoch_dialog_context", unavailable)

    context = get_epoch_dialog_context(widget)

    assert isinstance(context, EpochDialogContext)
    assert context.usable is False
    assert context.epoch_handoff is None
    assert context.epoch_setup is None
    assert context.publication_generation is None
    assert context.unavailable_reason == PUBLIC_VIEW_UNAVAILABLE_MESSAGE
    with pytest.raises(PreconditionError, match=PUBLIC_VIEW_UNAVAILABLE_MESSAGE):
        context.require_usable()
    assert reads == [True]


def test_epoch_dialog_context_rejects_invalid_runtime_value(qtbot, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    with patch.object(
        get_application_service(runtime.study),
        "get_epoch_dialog_context",
        return_value={"usable": True},
    ) as read:
        context = get_epoch_dialog_context(widget, runtime=runtime)

    assert context.usable is False
    read.assert_called_once_with()


def test_epoch_dialog_context_resolves_runtime_before_service_is_cached(
    qtbot,
    monkeypatch,
):
    from XBrainLab.backend.application import runtime as application_runtime

    study = Study()
    widget = _study_widget(qtbot, study)
    expected = EpochDialogContext(
        capability=CommandCapability(CommandName.CREATE_EPOCH.value, True),
        epoch_handoff={"ready": True, "label_source": "bids_events"},
        epoch_setup={"available_events": []},
        publication_generation=9,
        usable=True,
        unavailable_reason=None,
    )
    service = SimpleNamespace(get_epoch_dialog_context=Mock(return_value=expected))
    requests = []

    def locate_service(owner, /):
        requests.append(owner)
        return service

    assert get_initialized_application_service(study) is None
    monkeypatch.setattr(application_runtime, "get_application_service", locate_service)

    context = get_epoch_dialog_context(widget)

    assert context is expected
    assert requests == [study]
    service.get_epoch_dialog_context.assert_called_once_with()


def test_execute_application_command_forwards_expected_publication_generation(
    qtbot,
    monkeypatch,
):
    from XBrainLab.backend.application import runtime as application_runtime

    study = Study()
    widget = _study_widget(qtbot, study)
    command = QueryStateCommand()
    result = _query_result()
    calls = []

    def execute(received, /, *, expected_publication_generation):
        calls.append((received, expected_publication_generation))
        return result

    service = SimpleNamespace(execute=execute)
    monkeypatch.setattr(
        application_runtime, "get_application_service", lambda _study: service
    )

    observed = execute_application_command(
        widget,
        command,
        expected_publication_generation=37,
    )

    assert observed is result
    assert calls == [(command, 37)]


def test_execute_application_command_preserves_reviewed_preprocess_boundary(qtbot):
    study = Study()
    raw = _minimal_raw(Path("channels.fif"), channel_names=("C3", "C4"))
    study.set_loaded_data_list([raw], force_update=True)
    widget = _study_widget(qtbot, study)
    service = get_application_service(study)
    reviewed_boundary = _reviewed_boundary(settle_montage_after_capture(service))

    result = execute_application_command(
        widget,
        PreprocessCommand(
            operation=PreprocessOperation.SELECT_CHANNELS,
            channels=["C3"],
        ),
        expected_publication_generation=reviewed_boundary.publication_generation,
        reviewed_preprocess_boundary=reviewed_boundary,
    )

    assert result is not None
    assert result.ok
    assert study.loaded_data_list[0].get_mne().ch_names == ["C3"]
    assert study.data_manager.backup_loaded_data_list is not None
    assert study.data_manager.backup_loaded_data_list[0].get_mne().ch_names == [
        "C3",
        "C4",
    ]


def test_ui_stale_publication_rejection_does_not_execute_handler(qtbot):
    study = Study()
    widget = _study_widget(qtbot, study)
    service = get_application_service(study)
    reviewed_publication = service.get_view_publication()
    raw = _minimal_raw(Path("stale.fif"), channel_names=("C3", "C4"))
    study.set_loaded_data_list([raw], force_update=True)
    service.get_state()
    current_publication = service.get_view_publication()

    result = execute_application_command(
        widget,
        ResetSessionCommand(confirmed=True),
        expected_publication_generation=reviewed_publication.generation,
    )

    assert result is not None
    assert result.failed is True
    assert result.diagnostics["stale_publication"] is True
    assert result.diagnostics["expected_publication_generation"] == (
        reviewed_publication.generation
    )
    assert result.diagnostics["current_publication_generation"] == (
        current_publication.generation
    )
    assert service.get_view_publication() == current_publication
    assert study.loaded_data_list == [raw]


def test_ui_state_query_uses_unified_application_command_surface(
    qtbot, runtime, execute
):
    study = Study()
    widget = _study_widget(qtbot, study)
    result = CommandResult.success_result(
        command_name="query_state",
        message="published",
        state=None,
        changed_state=ChangedState(),
    )

    execute.return_value = result

    command_result = execute_application_command(
        widget,
        QueryStateCommand(query="state"),
        runtime=runtime,
    )

    assert command_result is result
    execute.assert_called_once_with(QueryStateCommand(query="state"))


@pytest.mark.parametrize("deleted", [False, True])
def test_execute_application_command_async_runs_service_off_gui_call_stack(
    qtbot, deleted, monkeypatch, runtime, execute, publications
):
    if deleted:
        widget = _StudyWidget(Study())
        busy_states = widget.busy_states
    else:
        widget, busy_states = _busy_widget(qtbot)
    result = _query_result(raw_changed=True)
    callbacks: list[CommandResult] = []
    started_workers = _capture_queued_workers(monkeypatch)

    execute.return_value = result
    service = get_application_service(runtime.study)
    with patch.object(
        service, "begin_owned_operation", wraps=service.begin_owned_operation
    ) as begin:
        started = execute_application_command_async(
            widget,
            QueryStateCommand(),
            on_result=callbacks.append,
            runtime=runtime,
        )
    begin.assert_called_once_with(QueryStateCommand())

    assert started is True
    assert busy_states == [True]
    execute.assert_not_called()
    assert len(started_workers) == 1
    assert application_command_registry().active_count(widget) == 1
    [operation] = service.owned_work.active_snapshots()

    if deleted:
        widget.deleteLater()
        qtbot.waitUntil(lambda: sip.isdeleted(widget), timeout=1000)
    started_workers[0].run()

    assert callbacks == ([] if deleted else [result])
    execute.assert_called_once_with(
        QueryStateCommand(),
        expected_publication_generation=None,
        operation_id=operation.operation_id,
    )
    assert publications == []
    assert busy_states == ([True] if deleted else [True, False])
    assert application_command_registry().active_count(widget) == 0


@pytest.mark.parametrize(
    "command, cancellable", [(QueryStateCommand(), False), (EvaluateCommand(), True)]
)
def test_async_operation_identity_is_visible_and_cancel_uses_runtime(
    qtbot, monkeypatch, runtime, command, cancellable
):
    widget = QWidget()
    qtbot.addWidget(widget)
    service = get_application_service(runtime.study)
    workers = _capture_queued_workers(monkeypatch)
    started_operations: list[str] = []

    assert execute_application_command_async(
        widget,
        command,
        on_result=lambda _result: None,
        on_operation_started=started_operations.append,
        runtime=runtime,
    )
    [operation] = service.owned_work.active_snapshots()
    assert started_operations == [operation.operation_id]
    assert (
        cancel_application_operation(widget, operation.operation_id, runtime=runtime)
        is cancellable
    )
    assert (
        service.get_owned_operation(operation.operation_id).cancel_requested
        is cancellable
    )
    with patch.object(service, "execute", wraps=service.execute) as dispatch:
        workers[0].run()
    dispatch.assert_called_once_with(
        command,
        expected_publication_generation=None,
        operation_id=operation.operation_id,
    )
    assert service.get_owned_operation(operation.operation_id).phase.terminal


def _check_python_worker(
    qtbot, monkeypatch, runtime, command, result, thread_name, *, check_heartbeat=False
):
    widget, busy = _busy_widget(qtbot)

    def unexpected_pool():
        pytest.fail(f"{thread_name} used the Qt thread pool")

    monkeypatch.setattr(
        async_command_runner.QThreadPool, "globalInstance", unexpected_pool
    )
    release = threading.Event()
    threads: list[threading.Thread] = []
    callbacks: list[CommandResult] = []

    def execute(received_command: Command, **kwargs) -> CommandResult:
        assert received_command is command
        threads.append(threading.current_thread())
        if check_heartbeat and not release.wait(timeout=1.0):
            raise TimeoutError("training admission was not released")
        return result

    monkeypatch.setattr(get_application_service(runtime.study), "execute", execute)
    try:
        assert (
            execute_application_command_async(
                widget,
                command,
                on_result=callbacks.append,
                runtime=runtime,
            )
            is True
        )
        if check_heartbeat:
            qtbot.waitUntil(lambda: len(threads) == 1, timeout=1_000)
            QCoreApplication.processEvents()
            heartbeat: list[bool] = []
            QTimer.singleShot(0, lambda: heartbeat.append(True))
            qtbot.waitUntil(lambda: heartbeat == [True], timeout=1_000)
            assert callbacks == []
    finally:
        release.set()
    qtbot.waitUntil(lambda: callbacks == [result], timeout=2_000)
    [worker] = threads
    assert worker is not threading.main_thread()
    assert worker.name == thread_name
    assert busy == [True, False]
    assert application_command_registry().active_count(widget) == 0


def test_async_preprocess_uses_python_owned_worker_instead_of_qt_pool(
    qtbot, monkeypatch, runtime
):
    command = PreprocessCommand(
        operation=PreprocessOperation.BANDPASS,
        low_freq=1.0,
        high_freq=40.0,
    )
    result = CommandResult.success_result(
        command_name=command.name.value,
        message="filtered",
        state=None,
        changed_state=ChangedState(preprocessed_changed=True),
    )
    _check_python_worker(
        qtbot, monkeypatch, runtime, command, result, "XBrainLab-preprocess"
    )


def test_async_training_uses_python_owned_worker_and_keeps_gui_responsive(
    qtbot, monkeypatch, runtime
):
    command = TrainCommand(confirmed=True, append=False)
    result = CommandResult.success_result(
        command_name=command.name.value,
        message="Training started.",
        state=None,
        changed_state=ChangedState(training_changed=True),
    )
    _check_python_worker(
        qtbot,
        monkeypatch,
        runtime,
        command,
        result,
        "XBrainLab-training-start",
        check_heartbeat=True,
    )


def test_execute_application_command_async_forwards_expected_publication_generation(
    qtbot,
    monkeypatch,
):
    widget = QWidget()
    qtbot.addWidget(widget)
    command = QueryStateCommand()
    result = _query_result()
    received_generations: list[int | None] = []
    started_workers = _capture_queued_workers(monkeypatch)

    submitted = command

    class _Runtime:
        def execute(
            self,
            command: Command,
            *,
            expected_publication_generation: int | None = None,
            **options,
        ) -> CommandResult:
            assert command is submitted
            assert not options
            received_generations.append(expected_publication_generation)
            return result

    started = execute_application_command_async(
        widget,
        command,
        expected_publication_generation=41,
        on_result=lambda _result: None,
        runtime=_Runtime(),
    )

    assert started is True
    assert received_generations == []
    started_workers[0].run()
    assert received_generations == [41]


def _schedule_handoff_query(widget, runtime, request_id, terminal):
    completion = InteractionCompletionSession(
        request_id=request_id,
        command_name="query_state",
        on_terminal=terminal.append,
    )

    with bind_interaction_completion(completion):
        started = execute_application_command_async(
            widget,
            QueryStateCommand(),
            on_result=lambda _result: None,
            runtime=runtime,
        )

    assert started is True
    assert completion.has_scheduled_command is True
    assert terminal == []


def test_async_application_command_reports_correlated_handoff_terminal_callback(
    qtbot, monkeypatch, runtime
):
    widget = QWidget()
    qtbot.addWidget(widget)
    workers = _capture_queued_workers(monkeypatch)
    terminal = []
    _schedule_handoff_query(widget, runtime, "handoff-1", terminal)

    workers[0].run()

    assert len(terminal) == 1
    assert terminal[0].request_id == "handoff-1"
    assert terminal[0].status is InteractionCompletionStatus.COMPLETED


def test_async_application_command_finished_without_outcome_fails_handoff(
    qtbot, monkeypatch, runtime, execute
):
    widget = QWidget()
    qtbot.addWidget(widget)
    workers = _capture_queued_workers(monkeypatch)
    terminal = []

    _schedule_handoff_query(widget, runtime, "handoff-finished-only", terminal)

    workers[0].signals.finished.emit()
    execute.assert_not_called()

    assert len(terminal) == 1
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert terminal[0].message == (
        "The asynchronous UI command finished without returning a result."
    )


def test_real_worker_command_mismatch_fails_handoff_once(
    qtbot, runtime, execute
) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    terminal = []
    screen_results = []
    mismatched = CommandResult.success_result(
        command_name="configure_dataset_split",
        message="Unexpected dataset result.",
        state={},
        changed_state=ChangedState(datasets_changed=True),
    )
    execute.return_value = mismatched
    completion = InteractionCompletionSession(
        request_id="handoff-mismatch",
        command_name="query_state",
        on_terminal=terminal.append,
    )

    with bind_interaction_completion(completion):
        started = execute_application_command_async(
            widget,
            QueryStateCommand(),
            on_result=screen_results.append,
            runtime=runtime,
        )

    assert started is True
    qtbot.waitUntil(lambda: bool(terminal), timeout=2_000)
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(widget) == 0,
        timeout=2_000,
    )

    assert len(terminal) == 1
    assert terminal[0].status is InteractionCompletionStatus.FAILED
    assert screen_results == []


def test_async_worker_ownership_is_released_only_after_finished(
    qtbot, monkeypatch, runtime
):
    widget, busy_states = _busy_widget(qtbot)
    callbacks: list[CommandResult] = []
    workers = _capture_queued_workers(monkeypatch)
    result = _query_result()

    assert execute_application_command_async(
        widget,
        QueryStateCommand(),
        on_result=callbacks.append,
        runtime=runtime,
    )
    worker = workers[0]

    worker.signals.result.emit(result)

    assert callbacks == [result]
    assert application_command_registry().active_count(widget) == 1
    assert busy_states == [True]

    worker.signals.finished.emit()

    assert application_command_registry().active_count(widget) == 0
    assert busy_states == [True, False]


def test_async_command_refuses_non_gui_thread_without_side_effects(
    qtbot, monkeypatch, runtime, execute
):
    widget, busy_states = _busy_widget(qtbot)
    results: list[bool] = []

    monkeypatch.setattr(
        async_command_runner.QThreadPool, "globalInstance", lambda: None
    )
    caller = threading.Thread(
        target=lambda: results.append(
            execute_application_command_async(
                widget,
                QueryStateCommand(),
                on_result=lambda _result: None,
                runtime=runtime,
            )
        )
    )
    caller.start()
    caller.join(timeout=1.0)

    assert not caller.is_alive()
    assert results == [False]
    assert busy_states == []
    execute.assert_not_called()
    assert application_command_registry().active_count(widget) == 0


def test_async_terminal_cleanup_survives_busy_callback_failure(
    qtbot, monkeypatch, runtime, execute
):
    study = Study()
    widget = _study_widget(qtbot, study)
    workers = _capture_queued_workers(monkeypatch)
    busy_states: list[bool] = []

    def set_busy(busy: bool) -> None:
        busy_states.append(bool(busy))
        if not busy:
            raise RuntimeError("busy target was already torn down")

    monkeypatch.setattr(widget, "set_busy", set_busy)

    assert execute_application_command_async(
        widget,
        QueryStateCommand(),
        on_result=lambda _result: None,
        runtime=runtime,
    )
    worker = workers[0]

    worker.signals.finished.emit()
    execute.assert_not_called()

    assert application_command_registry().active_count(widget) == 0
    assert busy_states == [True, False]


@pytest.mark.parametrize("command", [QueryStateCommand(), EvaluateCommand()])
def test_rejected_operation_callback_leaves_no_queued_work(
    qtbot, monkeypatch, runtime, command
):
    widget, busy = _busy_widget(qtbot)
    workers = _capture_queued_workers(monkeypatch)
    operations = []

    def reject(operation_id):
        operations.append(operation_id)
        raise RuntimeError("callback failed before scheduling")

    assert not execute_application_command_async(
        widget,
        command,
        on_result=lambda _result: None,
        runtime=runtime,
        on_operation_started=reject,
    )
    assert not workers and not busy
    (operation_id,) = operations
    assert runtime.get_owned_operation(operation_id).phase is OwnedWorkPhase.FAILED
    assert get_application_service(runtime.study).owned_work.wait_for_idle(timeout=0)


@pytest.mark.parametrize("failure", ["missing", "lookup", "start"])
def test_async_pool_failure_releases_all_ui_ownership(
    qtbot, monkeypatch, failure, runtime, execute
):
    widget, busy_states = _busy_widget(qtbot)

    def reject_worker(worker):
        raise RuntimeError("thread pool rejected worker")

    def lookup():
        if failure == "lookup":
            raise RuntimeError("Qt pool is unavailable")
        if failure == "missing":
            return None
        return SimpleNamespace(start=reject_worker)

    monkeypatch.setattr(async_command_runner.QThreadPool, "globalInstance", lookup)
    started_operations = []

    started = execute_application_command_async(
        widget,
        QueryStateCommand(),
        on_result=lambda _result: None,
        runtime=runtime,
        on_operation_started=started_operations.append,
    )

    assert started is False
    assert busy_states == [True, False]
    assert application_command_registry().active_count(widget) == 0
    execute.assert_not_called()
    [operation_id] = started_operations
    operation = runtime.get_owned_operation(operation_id)
    assert operation.phase is OwnedWorkPhase.FAILED
    assert operation.message == "The interface worker could not be scheduled."


@pytest.mark.parametrize("teardown", ["delete", "window_closing"])
def test_real_threadpool_suppresses_callbacks_during_teardown(
    qtbot, teardown, runtime, execute
):
    widget = _StudyWidget(Study())
    main_window = widget.main_window
    if teardown == "window_closing":
        qtbot.addWidget(widget)
    worker_started = threading.Event()
    worker_release = threading.Event()
    callbacks = []
    result = _query_result(raw_changed=True)

    def run_command(_command, **kwargs):
        worker_started.set()
        assert worker_release.wait(timeout=2.0)
        return result

    execute.side_effect = run_command

    assert execute_application_command_async(
        widget,
        QueryStateCommand(),
        on_result=callbacks.append,
        runtime=runtime,
    )
    try:
        assert worker_started.wait(timeout=1.0)
        assert application_command_registry().active_count(widget) == 1
        if teardown == "delete":
            widget.deleteLater()
            qtbot.waitUntil(lambda: sip.isdeleted(widget), timeout=1_000)
        else:
            main_window._closing_in_progress = True
    finally:
        worker_release.set()
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(widget) == 0,
        timeout=1_000,
    )

    assert callbacks == []


@pytest.mark.parametrize("outcome", ["success", "error"])
def test_real_threadpool_delivers_terminal_callback_on_gui_thread(
    qtbot, monkeypatch, outcome, runtime, execute
):
    widget, busy_states = _busy_widget(qtbot)
    worker_started = threading.Event()
    worker_release = threading.Event()
    callback_threads: list[bool] = []
    results: list[CommandResult] = []
    errors: list[tuple] = []
    result = _query_result()

    def run_command(_command, **kwargs):
        worker_started.set()
        assert worker_release.wait(timeout=2.0)
        if outcome == "error":
            raise RuntimeError("worker failed")
        return result

    def on_result(value: CommandResult) -> None:
        application = QCoreApplication.instance()
        callback_threads.append(
            application is not None and QThread.currentThread() == application.thread()
        )
        results.append(value)

    def on_error(value: tuple) -> None:
        application = QCoreApplication.instance()
        callback_threads.append(
            application is not None and QThread.currentThread() == application.thread()
        )
        errors.append(value)

    execute.side_effect = run_command

    assert execute_application_command_async(
        widget,
        QueryStateCommand(),
        on_result=on_result,
        on_error=on_error,
        runtime=runtime,
    )
    try:
        assert worker_started.wait(timeout=1.0)
        assert application_command_registry().active_count(widget) == 1
    finally:
        worker_release.set()
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(widget) == 0,
        timeout=2_000,
    )

    assert callback_threads == [True]
    assert (results == [result]) is (outcome == "success")
    assert (len(errors) == 1) is (outcome == "error")
    assert busy_states == [True, False]


def test_execute_application_command_async_returns_false_for_non_product_study(
    qtbot,
    monkeypatch,
):
    widget = _study_widget(qtbot, object())
    started_workers = _capture_queued_workers(monkeypatch)

    started = execute_application_command_async(
        widget,
        QueryStateCommand(),
        on_result=lambda _result: None,
    )

    assert started is False
    assert started_workers == []


def test_shutdown_fence_request_uses_immediate_service_admission(qtbot, runtime):
    widget = _study_widget(qtbot, Study())
    service = get_application_service(runtime.study)
    before = service.shutdown_lifecycle.snapshot()
    assert not before.fenced
    assert request_application_shutdown_fence(widget, runtime=runtime)
    fenced = service.shutdown_lifecycle.snapshot()
    assert fenced.fenced and fenced.fence_generation == before.fence_generation + 1
    assert release_application_shutdown_fence(widget, runtime=runtime)
    assert not service.shutdown_lifecycle.snapshot().fenced


def test_shutdown_fence_release_propagates_runtime_retry_state(qtbot, runtime):
    widget = QWidget()
    qtbot.addWidget(widget)
    with patch.object(
        get_application_service(runtime.study),
        "release_shutdown_fence",
        return_value=False,
    ) as release:
        assert release_application_shutdown_fence(widget, runtime=runtime) is False
    release.assert_called_once_with()


def test_parent_context_uses_application_service(qtbot):
    class Parent(QWidget):
        study = Study()

    parent = Parent()
    qtbot.addWidget(parent)
    widget = QWidget(parent)

    ui_capability = get_command_capability(widget, CommandName.TRAIN)

    assert ui_capability is not None
    assert ui_capability.enabled is False


@pytest.mark.parametrize("attribute", ["controller", "preprocess_controller"])
def test_controller_only_context_cannot_dispatch_commands(qtbot, attribute):
    study = Study()
    widget = QWidget()
    setattr(widget, attribute, SimpleNamespace(study=study))
    qtbot.addWidget(widget)

    ui_capability = get_command_capability(widget, CommandName.TRAIN)

    assert ui_capability is None
    assert execute_application_command(widget, QueryStateCommand()) is None
