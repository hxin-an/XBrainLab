from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import pytest
from PyQt6.QtWidgets import (
    QGroupBox,
    QMainWindow,
    QPushButton,
    QTabWidget,
    QWidget,
)

from XBrainLab.backend.application import (
    ChangedState,
    CommandResult,
    ErrorType,
    SaliencyCommand,
)
from XBrainLab.backend.application.capabilities import CommandCapability
from XBrainLab.backend.study import Study
from XBrainLab.ui.application_capabilities import CommandReviewContext
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.visualization import control_sidebar
from XBrainLab.ui.panels.visualization.control_sidebar import ControlSidebar


@pytest.fixture
def mock_panel(qtbot):
    window = QMainWindow()
    qtbot.addWidget(window)
    return SimpleNamespace(
        main_window=window,
        pending_saliency_params=None,
        saliency_combo=Mock(),
        saliency_settings_generation=Mock(return_value=None),
        stage_saliency_params=Mock(return_value=True),
        on_update=Mock(),
        update_info=Mock(),
        mark_refresh_dirty=Mock(),
    )


@pytest.fixture
def sidebar(qtbot, mock_panel):
    widget = ControlSidebar(mock_panel)
    qtbot.addWidget(widget)
    return widget


@pytest.fixture
def study_sidebar(mock_panel, qtbot, monkeypatch):
    monkeypatch.setattr(mock_panel.main_window, "study", Study(), raising=False)
    widget = ControlSidebar(mock_panel)
    qtbot.addWidget(widget)
    return widget


def test_sidebar_init(sidebar):
    assert isinstance(sidebar.btn_saliency, QPushButton)
    assert sidebar.btn_saliency.text() == "Saliency Settings"
    assert "Electrode Layout" not in {
        button.text() for button in sidebar.findChildren(QPushButton)
    }


def test_3d_controls_are_grouped_and_hidden_until_the_ready_3d_tab(mock_panel, qtbot):
    from XBrainLab.ui.panels.visualization.saliency_views.plot_3d_view import (
        Saliency3DPlotWidget,
    )

    tabs = QTabWidget()
    qtbot.addWidget(tabs)
    regular = QWidget()
    three_d = Saliency3DPlotWidget(parent=None)
    tabs.addTab(regular, "Map")
    tabs.addTab(three_d, "3D Plot")
    mock_panel.tabs = tabs
    mock_panel.tab_3d = three_d
    mock_panel.saliency_combo.currentData.return_value = None
    sidebar = ControlSidebar(mock_panel)
    qtbot.addWidget(sidebar)
    sidebar.show()

    group = sidebar.findChild(QGroupBox, "Visualization3DControls")
    assert group is not None
    assert group.title() == "3D PLOT"
    assert group.isHidden()
    assert sidebar.btn_reset_view.parentWidget() is not group
    assert sidebar.btn_3d_electrodes.parentWidget() is group
    assert sidebar.btn_3d_head_surface.parentWidget() is group

    tabs.setCurrentWidget(three_d)
    sidebar.refresh_view_controls()
    assert group.isHidden()

    with patch.object(
        Saliency3DPlotWidget, "scene_ready", PropertyMock(return_value=True)
    ):
        sidebar.refresh_view_controls()
        assert group.isVisible()
        assert sidebar.btn_3d_electrodes.isVisible()
        assert sidebar.btn_3d_head_surface.isVisible()

        tabs.setCurrentWidget(regular)
        sidebar.refresh_view_controls()
        assert group.isHidden()


@pytest.mark.parametrize(
    ("has_epochs", "reason"),
    [
        pytest.param(
            False,
            "Create EEG epochs, build the training dataset, or select a model "
            "and training settings before querying saliency readiness.",
            id="query-unavailable",
        ),
        pytest.param(
            True,
            "Select a model and training settings before configuring saliency.",
            id="configuration-unavailable",
        ),
    ],
)
def test_sidebar_set_saliency_uses_query_configuration_readiness(
    qtbot, monkeypatch, has_epochs, reason
):
    from tests.unit.backend.application.application_test_support import (
        _positive_epoch_data,
    )
    from XBrainLab.backend.application import get_application_service
    from XBrainLab.ui.dialogs.visualization import SaliencySettingDialog

    study = Study()
    if has_epochs:
        study.data_manager.epoch_data = _positive_epoch_data()
    window = QMainWindow()
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "study", study, raising=False)
    sidebar = ControlSidebar(
        SimpleNamespace(main_window=window, pending_saliency_params=None)
    )
    qtbot.addWidget(sidebar)

    service = get_application_service(study)
    try:
        capability = service.get_view_publication().capabilities.get("saliency")
        assert capability.enabled is has_epochs
        with patch(
            "XBrainLab.ui.panels.visualization.control_sidebar.show_warning"
        ) as warning:
            outcome = sidebar.set_saliency()

        assert outcome.status is InteractionStatus.BLOCKED
        assert outcome.message == reason
        assert not sidebar.findChildren(SaliencySettingDialog)
        warning.assert_called_once_with(sidebar, "Saliency blocked", reason)
    finally:
        service.close()


def _summary(params):
    return CommandResult.success_result(
        command_name="saliency",
        message="Ready",
        state={},
        changed_state=ChangedState(),
        diagnostics={"payload_type": "saliency_summary", "params": params},
    )


@pytest.fixture
def settings_io(monkeypatch):
    dialog = Mock()
    dialog.return_value.exec.return_value = True
    dialog.return_value.get_result.return_value = {"SmoothGrad": {"nt_samples": 5}}
    execute = Mock(return_value=_summary({"SmoothGrad": {"nt_samples": 4}}))
    warning = Mock()
    monkeypatch.setattr(control_sidebar, "SaliencySettingDialog", dialog)
    monkeypatch.setattr(control_sidebar, "execute_application_command", execute)
    monkeypatch.setattr(control_sidebar, "show_warning", warning)
    return SimpleNamespace(dialog=dialog, execute=execute, warning=warning)


def _review(monkeypatch, context, *, fallback=True):
    capability = (
        CommandCapability(command_name="saliency", enabled=True) if fallback else None
    )
    monkeypatch.setattr(
        control_sidebar, "get_command_review_context", Mock(return_value=context)
    )
    monkeypatch.setattr(
        control_sidebar, "get_command_capability", Mock(return_value=capability)
    )


def _review_generation(monkeypatch, panel, generation):
    panel.saliency_settings_generation.return_value = generation
    _review(
        monkeypatch,
        CommandReviewContext(
            capability=CommandCapability(command_name="saliency", enabled=True),
            publication_generation=generation,
        ),
        fallback=False,
    )


def _assert_query_only(execute):
    assert execute.call_count == 1
    command = execute.call_args.args[1]
    assert isinstance(command, SaliencyCommand)
    assert command.params is None


def test_sidebar_set_saliency_dialog_rejection_returns_cancelled(
    sidebar, settings_io, monkeypatch
):
    _review(monkeypatch, None)
    settings_io.execute.return_value = _summary({})
    settings_io.dialog.return_value.exec.return_value = False

    assert sidebar.set_saliency().status is InteractionStatus.CANCELLED
    settings_io.dialog.assert_called_once_with(sidebar, {})
    sidebar.panel.stage_saliency_params.assert_not_called()


def test_sidebar_set_saliency_nonrecoverable_query_failure_returns_failed(
    sidebar, settings_io, monkeypatch
):
    _review(monkeypatch, None)
    settings_io.execute.return_value = CommandResult.failure_result(
        command_name="saliency",
        message="saliency query failed",
        state={},
        changed_state=ChangedState(),
        error_type=ErrorType.VISUALIZATION,
        recoverable=False,
    )

    assert sidebar.set_saliency().status is InteractionStatus.FAILED
    settings_io.dialog.assert_not_called()
    settings_io.warning.assert_called_once()


def test_sidebar_set_saliency_refuses_missing_product_review(
    study_sidebar, settings_io, monkeypatch
):
    sidebar = study_sidebar
    _review(monkeypatch, None, fallback=False)
    settings_io.execute.return_value = None
    settings_io.dialog.return_value.get_result.return_value = {
        "SmoothGrad": {"nt_samples": 1}
    }

    assert sidebar.set_saliency().status is InteractionStatus.BLOCKED
    settings_io.execute.assert_not_called()
    settings_io.dialog.assert_not_called()
    settings_io.warning.assert_called_once()
    assert "could not safely complete" in settings_io.warning.call_args.args[2]


def test_sidebar_set_saliency_stages_for_real_study(
    study_sidebar, settings_io, monkeypatch
):
    sidebar = study_sidebar
    _review_generation(monkeypatch, sidebar.panel, 29)

    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    sidebar.panel.stage_saliency_params.assert_called_once_with(
        {"SmoothGrad": {"nt_samples": 5}},
        reviewed_generation=29,
    )
    settings_io.warning.assert_not_called()


def test_sidebar_set_saliency_stages_params_without_starting_compute(
    sidebar, settings_io
):
    settings_io.execute.return_value = _summary(None)
    settings_io.dialog.return_value.get_result.return_value = {"method": "gradient"}

    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    _assert_query_only(settings_io.execute)
    sidebar.panel.stage_saliency_params.assert_called_once_with(
        {"method": "gradient"}, reviewed_generation=None
    )
    sidebar.panel.on_update.assert_not_called()
    sidebar.panel.update_info.assert_not_called()
    sidebar.panel.mark_refresh_dirty.assert_not_called()


def test_sidebar_set_saliency_uses_query_defaults(sidebar, settings_io):
    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    settings_io.dialog.assert_called_once_with(
        sidebar, {"SmoothGrad": {"nt_samples": 4}}
    )
    _assert_query_only(settings_io.execute)
    sidebar.panel.stage_saliency_params.assert_called_once_with(
        {"SmoothGrad": {"nt_samples": 5}}, reviewed_generation=None
    )


@pytest.mark.parametrize("query_available", [True, False])
def test_sidebar_preserves_pending_settings_before_query_defaults(
    sidebar, settings_io, query_available
):
    pending = {"SmoothGrad": {"nt_samples": 8}}
    sidebar.panel.pending_saliency_params = pending
    settings_io.execute.return_value = _summary({}) if query_available else None
    settings_io.dialog.return_value.exec.return_value = False

    assert sidebar.set_saliency().status is InteractionStatus.CANCELLED
    settings_io.dialog.assert_called_once_with(sidebar, pending)
    sidebar.panel.stage_saliency_params.assert_not_called()


def test_sidebar_missing_query_and_pending_settings_fails_closed(sidebar, settings_io):
    settings_io.execute.return_value = None

    outcome = sidebar.set_saliency()
    assert outcome.status is InteractionStatus.BLOCKED
    settings_io.dialog.assert_not_called()
    sidebar.panel.stage_saliency_params.assert_not_called()
    settings_io.warning.assert_called_once_with(
        sidebar, "Saliency blocked", outcome.message
    )


def test_sidebar_set_saliency_binds_reviewed_generation_and_selected_run(
    sidebar, settings_io, monkeypatch
):
    _review_generation(monkeypatch, sidebar.panel, 41)

    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    _assert_query_only(settings_io.execute)
    assert settings_io.execute.call_args.kwargs["expected_publication_generation"] == 41
    sidebar.panel.stage_saliency_params.assert_called_once_with(
        {"SmoothGrad": {"nt_samples": 5}},
        reviewed_generation=41,
    )


def test_sidebar_set_saliency_surfaces_selection_change_while_dialog_is_open(
    sidebar, settings_io, monkeypatch
):
    _review_generation(monkeypatch, sidebar.panel, 17)
    sidebar.panel.stage_saliency_params.return_value = False
    settings_io.execute.return_value = _summary({})

    assert sidebar.set_saliency().status is InteractionStatus.BLOCKED
    sidebar.panel.stage_saliency_params.assert_called_once_with(
        {"SmoothGrad": {"nt_samples": 5}},
        reviewed_generation=17,
    )
    assert settings_io.warning.call_args.args[1] == "Review Saliency Settings Again"
    assert "selected run changed" in settings_io.warning.call_args.args[2]


@pytest.mark.parametrize(
    "review_context",
    [
        pytest.param(None, id="saliency-missing-review"),
        pytest.param(
            SimpleNamespace(capability=None, publication_generation=52),
            id="saliency-missing-capability",
        ),
    ],
)
def test_visualization_actions_fail_before_command_or_dialog_without_product_review(
    study_sidebar, settings_io, monkeypatch, review_context
):
    sidebar = study_sidebar
    _review(monkeypatch, review_context)

    assert sidebar.set_saliency().status is InteractionStatus.BLOCKED
    settings_io.execute.assert_not_called()
    settings_io.dialog.assert_not_called()
    settings_io.warning.assert_called_once()
