from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import pytest
from PyQt6.QtWidgets import (
    QComboBox,
    QGroupBox,
    QMainWindow,
    QPushButton,
    QTabWidget,
    QWidget,
)

from tests.unit.ui.visualization.render_view_spy import publish_panel_state
from XBrainLab.backend.application import (
    ChangedState,
    CommandResult,
    ErrorType,
    SaliencyCommand,
)
from XBrainLab.backend.application.capabilities import CommandCapability
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    SaliencyRunCoverageSnapshot,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.application_capabilities import CommandReviewContext
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.visualization import control_sidebar
from XBrainLab.ui.panels.visualization.control_sidebar import ControlSidebar


@pytest.fixture
def mock_panel(qtbot):
    window = QMainWindow()
    qtbot.addWidget(window)

    def unexpected_refresh(*_args, **_kwargs):
        pytest.fail("Staging settings must not refresh results or start computation")

    staged = []

    def stage(params, *, reviewed_generation):
        staged.append((params, reviewed_generation))
        return True

    panel = SimpleNamespace(
        staged=staged,
        main_window=window,
        pending_saliency_params=None,
        saliency_combo=QComboBox(window),
        saliency_settings_generation=lambda: None,
        stage_saliency_params=stage,
        on_update=unexpected_refresh,
        update_info=unexpected_refresh,
        mark_refresh_dirty=unexpected_refresh,
    )
    return panel


@pytest.fixture
def sidebar(qtbot, mock_panel):
    widget = ControlSidebar(mock_panel)
    qtbot.addWidget(widget)
    return widget


def _study_sidebar(window):
    panel = window._materialize_panel(4)
    assert panel is window.visualization_panel
    assert panel.sidebar.application_runtime is window.application_runtime
    return panel.sidebar


@pytest.fixture
def study_sidebar(make_main_window):
    return _study_sidebar(make_main_window())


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
    make_main_window, modal_alerts, has_epochs, reason
):
    from tests.unit.backend.application.application_test_support import (
        _positive_epoch_data,
    )
    from XBrainLab.backend.application import get_application_service
    from XBrainLab.ui.dialogs.visualization import SaliencySettingDialog

    study = Study()
    if has_epochs:
        study.data_manager.epoch_data = _positive_epoch_data()
    sidebar = _study_sidebar(make_main_window(study))
    service = get_application_service(study)
    capability = service.get_view_publication().capabilities.get("saliency")
    assert capability.enabled is has_epochs

    outcome = sidebar.set_saliency()

    assert outcome.status is InteractionStatus.BLOCKED
    assert outcome.message == reason
    assert not sidebar.findChildren(SaliencySettingDialog)
    assert modal_alerts == [
        (sidebar, AlertSeverity.WARNING, "Saliency blocked", reason)
    ]


def _summary(params):
    return CommandResult.success_result(
        command_name="saliency",
        message="Ready",
        state={},
        changed_state=ChangedState(),
        diagnostics={"payload_type": "saliency_summary", "params": params},
    )


@pytest.fixture
def settings_io(monkeypatch, modal_alerts):
    io = SimpleNamespace(
        opened=[],
        on_open=None,
        choice={"SmoothGrad": {"nt_samples": 5}},
        execute=Mock(return_value=_summary({"SmoothGrad": {"nt_samples": 4}})),
        alerts=modal_alerts,
    )

    def choose(dialog):
        io.opened.append((dialog.parentWidget(), dialog.saliency_params))
        if io.on_open is not None:
            io.on_open()
        if io.choice is None:
            return dialog.DialogCode.Rejected
        dialog.saliency_params = io.choice
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(control_sidebar.SaliencySettingDialog, "exec", choose)
    monkeypatch.setattr(control_sidebar, "execute_application_command", io.execute)
    return io


def _review(monkeypatch, context, *, fallback=True):
    capability = (
        CommandCapability(command_name="saliency", enabled=True) if fallback else None
    )
    monkeypatch.setattr(
        control_sidebar, "get_command_review_context", lambda *_: context
    )
    monkeypatch.setattr(
        control_sidebar, "get_command_capability", lambda *_: capability
    )


def _review_generation(monkeypatch, generation):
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
    settings_io.choice = None

    assert sidebar.set_saliency().status is InteractionStatus.CANCELLED
    assert settings_io.opened == [(sidebar, {})]
    assert not sidebar.panel.staged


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
    assert not settings_io.opened
    [alert] = settings_io.alerts
    assert alert[1] is AlertSeverity.WARNING


def test_sidebar_set_saliency_refuses_missing_product_review(
    study_sidebar, settings_io, monkeypatch
):
    sidebar = study_sidebar
    _review(monkeypatch, None, fallback=False)
    settings_io.execute.return_value = None

    assert sidebar.set_saliency().status is InteractionStatus.BLOCKED
    settings_io.execute.assert_not_called()
    assert not settings_io.opened
    [alert] = settings_io.alerts
    assert alert[1] is AlertSeverity.WARNING
    assert "could not safely complete" in alert[3]


@pytest.mark.parametrize(
    "republish", [False, True], ids=["current", "changed-during-dialog"]
)
def test_sidebar_stages_only_for_the_reviewed_publication(
    study_sidebar, settings_io, monkeypatch, republish
):
    panel = study_sidebar.panel
    state = ApplicationStateSnapshot.empty()
    run = SaliencyRunCoverageSnapshot(plan_index=0, run_index=0, model_name="EEGNet")
    result = CommandResult.success_result(
        command_name="visualize",
        message="Ready",
        state=replace(
            state, visualization=replace(state.visualization, saliency_coverage=[run])
        ),
        changed_state=ChangedState(),
        diagnostics={"payload_type": "visualization_summary", "available": True},
    )
    reviewed = publish_panel_state(panel, result)
    assert panel.saliency_settings_generation() == reviewed.generation
    _review_generation(monkeypatch, reviewed.generation)

    def publish_newer_result():
        newer = replace(
            reviewed, generation=reviewed.generation + 1, revision=reviewed.revision + 1
        )
        publish_panel_state(panel, result, publication=newer)
        assert panel.saliency_settings_generation() == newer.generation

    if republish:
        settings_io.on_open = publish_newer_result
    outcome = study_sidebar.set_saliency()

    _assert_query_only(settings_io.execute)
    assert (
        settings_io.execute.call_args.kwargs["expected_publication_generation"]
        == reviewed.generation
    )
    assert len(settings_io.opened) == 1
    if republish:
        assert outcome.status is InteractionStatus.BLOCKED
        assert panel.pending_saliency_params is None
        [alert] = settings_io.alerts
        assert alert[1] is AlertSeverity.WARNING
        assert alert[2] == "Review Saliency Settings Again"
        assert "selected run changed" in alert[3]
    else:
        assert outcome.status is InteractionStatus.ACCEPTED
        assert panel.pending_saliency_params == settings_io.choice
        assert not settings_io.alerts


def test_sidebar_set_saliency_stages_params_without_starting_compute(
    sidebar, settings_io
):
    settings_io.execute.return_value = _summary(None)
    settings_io.choice = {"method": "gradient"}

    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    _assert_query_only(settings_io.execute)
    assert sidebar.panel.staged == [({"method": "gradient"}, None)]


def test_sidebar_set_saliency_uses_query_defaults(sidebar, settings_io):
    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    assert settings_io.opened == [(sidebar, {"SmoothGrad": {"nt_samples": 4}})]
    _assert_query_only(settings_io.execute)
    assert sidebar.panel.staged == [({"SmoothGrad": {"nt_samples": 5}}, None)]


@pytest.mark.parametrize("query_available", [True, False])
def test_sidebar_preserves_pending_settings_before_query_defaults(
    sidebar, settings_io, query_available
):
    pending = {"SmoothGrad": {"nt_samples": 8}}
    sidebar.panel.pending_saliency_params = pending
    settings_io.execute.return_value = _summary({}) if query_available else None
    settings_io.choice = None

    assert sidebar.set_saliency().status is InteractionStatus.CANCELLED
    assert settings_io.opened == [(sidebar, pending)]
    assert not sidebar.panel.staged


def test_sidebar_missing_query_and_pending_settings_fails_closed(sidebar, settings_io):
    settings_io.execute.return_value = None

    outcome = sidebar.set_saliency()
    assert outcome.status is InteractionStatus.BLOCKED
    assert not settings_io.opened
    assert not sidebar.panel.staged
    assert settings_io.alerts == [
        (sidebar, AlertSeverity.WARNING, "Saliency blocked", outcome.message)
    ]


def test_sidebar_set_saliency_binds_reviewed_generation_and_selected_run(
    sidebar, settings_io, monkeypatch
):
    sidebar.panel.saliency_settings_generation = lambda: 41
    _review_generation(monkeypatch, 41)

    assert sidebar.set_saliency().status is InteractionStatus.ACCEPTED
    _assert_query_only(settings_io.execute)
    assert settings_io.execute.call_args.kwargs["expected_publication_generation"] == 41
    assert sidebar.panel.staged == [({"SmoothGrad": {"nt_samples": 5}}, 41)]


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
    assert not settings_io.opened
    [alert] = settings_io.alerts
    assert alert[1] is AlertSeverity.WARNING
