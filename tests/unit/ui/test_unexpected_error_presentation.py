"""Public UI behavior for unexpected product failures."""

from __future__ import annotations

import ast
import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6 import QtWidgets

from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from tests.unit.ui.panel_support import StudyWindow, training_sidebar
from XBrainLab.backend.application import (
    ChangedState,
    CommandCapability,
    CommandName,
    CommandResult,
    ErrorType,
    PreprocessCommand,
    PreprocessOperation,
    ReloadInterpretationRecipeCommand,
    TrainCommand,
)
from XBrainLab.backend.application.view_publication import (
    InterpretationReviewIdentity,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.application_capabilities import CommandReviewContext
from XBrainLab.ui.components import user_error_presentation
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.components.user_error_presentation import (
    UnexpectedErrorContext,
    present_unexpected_error,
)
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.dataset import sidebar as dataset_sidebar
from XBrainLab.ui.panels.dataset.actions import DatasetActionHandler
from XBrainLab.ui.panels.dataset.panel import DatasetPanel
from XBrainLab.ui.panels.preprocess import sidebar as preprocess_sidebar
from XBrainLab.ui.panels.preprocess.sidebar import PreprocessSidebar
from XBrainLab.ui.panels.training import sidebar as training

_SENTINEL_TOKEN = "SEC07_PRIVATE_TOKEN"  # noqa: S105 - redaction test sentinel
_PRIVATE_SENTINEL_PATH = "/private/eeg/subject-01.edf"
_SENTINEL = f"token={_SENTINEL_TOKEN}; source={_PRIVATE_SENTINEL_PATH}"
_TRAINING_MESSAGE = (
    "XBrainLab could not start training because of an unexpected problem. "
    "Review the training settings and try again."
)
_IMPORT_MESSAGE = (
    "XBrainLab could not continue the data import because of an unexpected problem. "
    "Reopen the source and try again."
)
_REVIEW_MESSAGE = (
    "The current Data Import review could not be opened safely. "
    "Start a new import review and try again."
)
_RECIPE_MESSAGE = (
    "XBrainLab could not reload the import recipe. "
    "Check that the recipe is still available, then try again."
)
_PREPROCESS_MESSAGE = (
    "XBrainLab could not apply preprocessing because of an unexpected problem. "
    "Review the preprocessing settings and try again."
)


_RESET_PREPROCESS_MESSAGE = (
    "XBrainLab could not reset preprocessing because of an unexpected problem. "
    "Review the current workflow state and try again."
)
_TRAINING_SETTINGS_MESSAGE = (
    "XBrainLab could not apply the training settings because of an unexpected "
    "problem. Review the training configuration and try again."
)
_SALIENCY_SETTINGS_MESSAGE = (
    "XBrainLab could not apply the saliency settings because of an unexpected "
    "problem. Review the selected methods and parameters, then try again."
)
_MONTAGE_SETUP_MESSAGE = (
    "XBrainLab could not apply the montage setup because of an unexpected problem. "
    "Reopen the channel mapping and try again."
)
_PREPROCESS_TITLE = "Preprocessing could not be applied"

_REPO_ROOT = Path(__file__).resolve().parents[3]
_UI_ROOT = _REPO_ROOT / "XBrainLab" / "ui"


@pytest.fixture
def private_alert(qapp, modal_alerts, capture_product_logs):
    """Check both the rendered alert and the public error records for one action."""

    @contextmanager
    def expect(parent, title, message, severity=AlertSeverity.CRITICAL):
        with capture_product_logs(logging.ERROR) as caplog:
            caplog.clear()
            yield
        assert modal_alerts == [(parent, severity, title, message)]
        _assert_logged_exception(caplog)

    return expect


def _raise_unexpected(*_args, **_kwargs):
    raise RuntimeError(_SENTINEL)


@pytest.fixture
def study_window(qtbot):
    window = StudyWindow(Study())
    qtbot.addWidget(window)
    try:
        yield window
    finally:
        window.close_service()


@pytest.fixture
def handler(study_window):
    return DatasetActionHandler(study_window)


@pytest.fixture
def preprocess(study_window):
    panel = SimpleNamespace(main_window=study_window, import_is_finishing=lambda: False)
    return PreprocessSidebar(panel, parent=study_window)


@pytest.fixture
def trainer_sidebar(qtbot):
    with training_sidebar(qtbot, Study()) as sidebar:
        yield sidebar


def _assert_logged_exception(caplog) -> None:
    records = [
        record
        for record in caplog.records
        if record.name == "XBrainLab" and record.levelno >= logging.ERROR
    ]
    assert records
    serialized = "\n".join(record.getMessage() for record in records)
    assert _SENTINEL not in serialized
    assert _SENTINEL_TOKEN not in serialized
    assert _PRIVATE_SENTINEL_PATH not in serialized
    assert "subject-01" not in serialized
    assert all(record.exc_info is None for record in records)


@pytest.fixture
def worker_failure():
    """Deliver the worker payload synchronously and retain the command for inspection."""
    commands = []

    def dispatch(_context, command, *, on_error, **_kwargs):
        commands.append(command)
        on_error(
            (
                RuntimeError,
                RuntimeError(_SENTINEL),
                f"Traceback (worker):\nRuntimeError: {_SENTINEL}",
            )
        )
        return True

    return dispatch, commands


@pytest.mark.parametrize("stage", ["review", "worker"])
def test_training_start_failure_is_private_and_actionable(
    trainer_sidebar, monkeypatch, private_alert, worker_failure, stage
):
    sidebar = trainer_sidebar
    dispatch, commands = worker_failure
    monkeypatch.setattr(training, "execute_application_command_async", dispatch)
    if stage == "review":
        monkeypatch.setattr(sidebar, "_command_review_context", _raise_unexpected)
    else:
        review = CommandReviewContext(
            CommandCapability(CommandName.TRAIN.value, True), 1
        )
        monkeypatch.setattr(sidebar, "_command_review_context", lambda command: review)

    with private_alert(sidebar, "Training could not start", _TRAINING_MESSAGE):
        assert sidebar.start_training_ui_action() is None

    if stage == "worker":
        [command] = commands
        assert isinstance(command, TrainCommand)
    else:
        assert not commands


def test_data_import_unexpected_exception_keeps_failed_outcome_without_leaking(
    handler, choose_eeg_file, monkeypatch, private_alert
):
    choose_eeg_file("/selected/source.edf")
    monkeypatch.setattr(
        handler._data_interpretation,
        "_run_data_interpretation_import",
        _raise_unexpected,
    )

    with private_alert(
        handler.panel, "Data import could not continue", _IMPORT_MESSAGE
    ):
        outcome = handler.import_data()

    assert outcome.status is InteractionStatus.FAILED
    assert outcome.message == _IMPORT_MESSAGE


def test_data_import_review_payload_failure_is_private_and_stays_failed(
    handler, monkeypatch, private_alert
):
    class BrokenReview(dict):
        def __getitem__(self, _key):
            raise ValueError(_SENTINEL)

    monkeypatch.setattr(
        handler._data_interpretation,
        "_read_interpretation_review",
        lambda _identity: (
            BrokenReview(),
            InterpretationReviewIdentity(
                publication_generation=1,
                scan_id="scan-1",
                candidate_id="candidate-1",
            ),
        ),
    )

    with private_alert(handler.panel, "Import review unavailable", _REVIEW_MESSAGE):
        outcome = handler.review_current_import()

    assert outcome.status is InteractionStatus.FAILED
    assert outcome.message == _REVIEW_MESSAGE


def test_recipe_reload_worker_failure_is_private_and_logged(
    handler, monkeypatch, private_alert, worker_failure
):
    dispatch, commands = worker_failure
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getOpenFileName",
        lambda *_args: ("/selected/import-recipe.json", ""),
    )
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", dispatch
    )

    with private_alert(handler.panel, "Recipe reload failed", _RECIPE_MESSAGE):
        assert handler.reload_interpretation_recipe() is None
    [command] = commands
    assert isinstance(command, ReloadInterpretationRecipeCommand)
    assert command.recipe_path == "/selected/import-recipe.json"


def _filter(sidebar: PreprocessSidebar):
    return sidebar._execute_preprocess_command(
        PreprocessCommand(PreprocessOperation.BANDPASS, low_freq=1.0, high_freq=40.0),
        blocked_title="Filtering Blocked",
    )


def test_preprocess_async_exception_is_private_and_logged(
    preprocess, monkeypatch, private_alert, worker_failure
):
    dispatch, commands = worker_failure
    monkeypatch.setattr(
        preprocess_sidebar, "execute_application_command_async", dispatch
    )

    with private_alert(preprocess, _PREPROCESS_TITLE, _PREPROCESS_MESSAGE):
        outcome = _filter(preprocess)

    [command] = commands
    assert isinstance(command, PreprocessCommand)
    assert outcome.status is InteractionStatus.ACCEPTED


def test_preprocess_unscheduled_product_command_returns_stable_blocked_outcome(
    preprocess, monkeypatch, modal_alerts
):
    monkeypatch.setattr(
        preprocess_sidebar,
        "execute_application_command_async",
        lambda *_args, **_kwargs: False,
    )

    outcome = _filter(preprocess)

    message = (
        "XBrainLab could not safely complete this action from the current window "
        "state. Refresh the workflow and try again."
    )
    assert outcome.status is InteractionStatus.BLOCKED
    assert outcome.message == message
    assert modal_alerts == [
        (preprocess, AlertSeverity.WARNING, "Filtering Blocked", message)
    ]


def test_reset_preprocess_sync_exception_is_private(
    preprocess, study_window, monkeypatch, private_alert
):
    raw = _minimal_raw(Path("sub-01_task-mi_raw.fif"))
    study_window.study.data_manager.loaded_data_list = [raw]
    study_window.study.data_manager.preprocessed_data_list = [raw]
    monkeypatch.setattr(
        preprocess_sidebar, "ask_confirmation", lambda *_args, **_kwargs: True
    )
    monkeypatch.setattr(
        preprocess_sidebar, "execute_application_command", _raise_unexpected
    )

    with private_alert(
        preprocess, "Preprocessing could not be reset", _RESET_PREPROCESS_MESSAGE
    ):
        preprocess.reset_preprocess()


class _HostileTuple(tuple):
    def __bool__(self):
        raise RuntimeError("tuple truthiness must not run")

    def __getitem__(self, _index):
        raise RuntimeError("tuple indexing must not run")

    def __iter__(self):
        raise RuntimeError("tuple iteration must not run")

    def __len__(self):
        raise RuntimeError("tuple length must not run")


class _HostileText:
    def __str__(self) -> str:
        raise RuntimeError("text rendering must not run")


class _HostileString(str):
    def __str__(self) -> str:
        raise RuntimeError("string subclass rendering must not run")


class _HostileException(RuntimeError):
    def __str__(self) -> str:
        raise RuntimeError("exception rendering must not run")


class _HostileNameMeta(type):
    def __getattribute__(self, name: str):
        if name == "__name__":
            raise RuntimeError("type name rendering must not run")
        return super().__getattribute__(name)


class _HostileErrorType(metaclass=_HostileNameMeta):
    pass


@pytest.mark.parametrize(
    "error_info",
    (
        pytest.param(
            _HostileTuple(
                (
                    RuntimeError,
                    RuntimeError(_SENTINEL),
                    f"Traceback: {_SENTINEL}",
                )
            ),
            id="tuple-subclass",
        ),
        pytest.param(
            (_HostileErrorType, _HostileText(), _HostileText()),
            id="non-exception-and-hostile-name",
        ),
        pytest.param(
            (
                RuntimeError,
                _HostileException(_SENTINEL),
                _HostileString(f"Traceback: {_SENTINEL}"),
            ),
            id="hostile-exception-and-string-subclass",
        ),
    ),
)
def test_worker_error_presentation_fails_closed_for_hostile_payloads(
    error_info, private_alert
):
    with private_alert(None, _PREPROCESS_TITLE, _PREPROCESS_MESSAGE):
        message = present_unexpected_error(
            None, UnexpectedErrorContext.PREPROCESS_EXECUTION, error_info=error_info
        )
    assert message == _PREPROCESS_MESSAGE


def test_worker_logging_failure_does_not_hide_stable_message(
    qapp, monkeypatch, modal_alerts
):
    errors = []

    def broken_logger(*args, **_kwargs):
        errors.append(args)
        raise RuntimeError("logger failed")

    monkeypatch.setattr(user_error_presentation.logger, "error", broken_logger)
    message = present_unexpected_error(
        None,
        UnexpectedErrorContext.PREPROCESS_EXECUTION,
        error_info=(RuntimeError, RuntimeError(_SENTINEL), _SENTINEL),
    )

    assert errors
    assert message == _PREPROCESS_MESSAGE
    assert modal_alerts == [
        (None, AlertSeverity.CRITICAL, _PREPROCESS_TITLE, _PREPROCESS_MESSAGE)
    ]


@pytest.mark.parametrize(
    ("setting", "title", "message"),
    [
        (
            "training",
            "Training settings could not be applied",
            _TRAINING_SETTINGS_MESSAGE,
        ),
        (
            "saliency",
            "Saliency settings could not be applied",
            _SALIENCY_SETTINGS_MESSAGE,
        ),
    ],
)
def test_settings_unexpected_exception_uses_stable_warning(
    qtbot, monkeypatch, private_alert, setting, title, message
):
    if setting == "training":
        from XBrainLab.ui.dialogs.training import training_setting_dialog

        monkeypatch.setattr(training_setting_dialog, "get_optimizer_classes", dict)
        dialog = training_setting_dialog.TrainingSettingDialog(None)
        monkeypatch.setattr(
            training_setting_dialog, "TrainingOption", _raise_unexpected
        )
    else:
        from XBrainLab.ui.dialogs.visualization.saliency_setting_dialog import (
            SaliencySettingDialog,
        )

        dialog = SaliencySettingDialog(None)
        monkeypatch.setattr(dialog, "_editor_value", _raise_unexpected)
    qtbot.addWidget(dialog)

    with private_alert(dialog, title, message, AlertSeverity.WARNING):
        dialog.accept()


def test_dataset_sidebar_electrode_layout_exception_returns_stable_outcome(
    qtbot, choose_standard_montage, monkeypatch, private_alert
):
    panel = DatasetPanel()
    qtbot.addWidget(panel)
    sidebar = panel.sidebar
    state = {"raw": {"channels": ["C3", "C4", "Fz"]}}
    query_result = CommandResult.success_result(
        CommandName.QUERY_STATE.value, "ok", None, ChangedState(), {"state": state}
    )
    monkeypatch.setattr(
        dataset_sidebar,
        "execute_application_command",
        lambda *_args, **_kwargs: query_result,
    )
    monkeypatch.setattr(
        dataset_sidebar, "normalize_montage_positions", _raise_unexpected
    )

    with private_alert(
        sidebar, "Montage setup could not be applied", _MONTAGE_SETUP_MESSAGE
    ):
        outcome = sidebar.open_electrode_layout(default_montage="standard_1020")

    assert outcome.status is InteractionStatus.FAILED
    assert outcome.message == "Electrode layout could not be applied."


def test_structured_training_failure_keeps_backend_recovery_message(
    trainer_sidebar, modal_alerts
):
    recovery_message = "Reduce the batch size to 16, then start training again."
    result = CommandResult.failure_result(
        command_name=CommandName.TRAIN.value,
        message=recovery_message,
        state=None,
        changed_state=ChangedState(),
        error_type=ErrorType.TRAINING,
        recoverable=True,
    )

    trainer_sidebar._handle_start_training_result(result, unknown_retried=False)

    assert modal_alerts == [
        (
            trainer_sidebar,
            AlertSeverity.CRITICAL,
            "Error",
            f"Failed to start training: {recovery_message}",
        )
    ]


@pytest.fixture(scope="module")
def ui_error_leaks():
    """Parse each file once, retaining separate evidence for each error source."""
    handlers = []
    callbacks = []
    for path in sorted(_UI_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative_path = path.relative_to(_REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ExceptHandler)
                and node.name
                and _is_catch_all_handler(node)
            ):
                roots = {node.name}
                leaks = handlers
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                roots = {
                    arg.arg
                    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
                    if arg.arg in {"error", "error_info", "worker_error"}
                }
                if not roots:
                    continue
                leaks = callbacks
            else:
                continue

            names = _derived_names(node, roots)
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and _is_user_error_sink(call)
                    and _references_any_name(call, names)
                ):
                    leaks.append(f"{relative_path}:{call.lineno}:{_call_name(call)}")
    return handlers, callbacks


def test_catch_all_exception_values_never_reach_ui_product_sinks(ui_error_leaks):
    handlers, _ = ui_error_leaks
    assert handlers == []


def test_worker_callback_error_values_never_reach_ui_product_sinks(ui_error_leaks):
    _, callbacks = ui_error_leaks
    assert callbacks == []


def _is_catch_all_handler(handler: ast.ExceptHandler) -> bool:
    caught = handler.type
    if caught is None:
        return True
    if isinstance(caught, ast.Name):
        return caught.id in {"BaseException", "Exception"}
    if isinstance(caught, ast.Tuple):
        return any(
            isinstance(element, ast.Name)
            and element.id in {"BaseException", "Exception"}
            for element in caught.elts
        )
    return False


def _derived_names(node: ast.AST, roots: set[str]) -> set[str]:
    tainted_names = set(roots)
    assignments = [
        candidate
        for candidate in ast.walk(node)
        if isinstance(candidate, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
    ]

    changed = True
    while changed:
        changed = False
        for assignment in assignments:
            value = assignment.value
            if value is None or not _references_any_name(value, tainted_names):
                continue
            targets = (
                assignment.targets
                if isinstance(assignment, ast.Assign)
                else [assignment.target]
            )
            for target in targets:
                for name in (
                    node.id for node in ast.walk(target) if isinstance(node, ast.Name)
                ):
                    if name not in tainted_names:
                        tainted_names.add(name)
                        changed = True
    return tainted_names


def _references_any_name(node: ast.AST, names: set[str]) -> bool:
    return any(
        isinstance(candidate, ast.Name) and candidate.id in names
        for candidate in ast.walk(node)
    )


def _is_message_box_call(call: ast.Call) -> bool:
    function = call.func
    return (
        isinstance(function, ast.Attribute)
        and function.attr in {"critical", "warning", "information"}
        and isinstance(function.value, ast.Name)
        and function.value.id == "QMessageBox"
    )


def _is_user_error_sink(call: ast.Call) -> bool:
    if _is_message_box_call(call):
        return True
    function = call.func
    if isinstance(function, ast.Name):
        return function.id == "show_status_message"
    return isinstance(function, ast.Attribute) and function.attr in {
        "_show_status",
        "showMessage",
    }


def _call_name(call: ast.Call) -> str:
    function = call.func
    if isinstance(function, ast.Name):
        return function.id
    if isinstance(function, ast.Attribute):
        return function.attr
    return "<call>"
