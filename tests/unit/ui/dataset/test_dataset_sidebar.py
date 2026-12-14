from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtWidgets import QLabel, QPushButton, QWidget

from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    settle_montage_after_capture,
)
from XBrainLab.backend.application import (
    ApplyMontageCommand,
    ChangedState,
    CommandCapability,
    CommandName,
    CommandResult,
    ErrorType,
    PreprocessCommand,
    QueryStateCommand,
    get_application_service,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.visualization.montage_picker_dialog import PickMontageDialog
from XBrainLab.ui.interaction_outcome import InteractionStatus
from XBrainLab.ui.panels.dataset.sidebar import (
    _ACTION_TEXT_HORIZONTAL_PADDING,
    _DATASET_SIDEBAR_BUTTON_STYLE,
    DatasetSidebar,
)
from XBrainLab.ui.styles.stylesheets import Stylesheets


@pytest.fixture
def sidebar(qtbot):
    panel_mock = MagicMock()
    # Mock action handler on panel
    panel_mock.action_handler = MagicMock()
    panel_mock.action_handler._data_interpretation.is_busy = False
    # Mock main_window
    panel_mock.main_window = None

    widget = DatasetSidebar(panel_mock, parent=None)
    qtbot.addWidget(widget)
    return widget


def test_init_ui(sidebar):
    assert isinstance(sidebar.import_btn, QPushButton)
    assert sidebar.import_btn.text() == "Import Data"
    assert not hasattr(sidebar, "import_folder_btn")
    assert not hasattr(sidebar, "import_bids_btn")
    assert isinstance(sidebar.reload_recipe_btn, QPushButton)
    assert isinstance(sidebar.chan_select_btn, QPushButton)
    assert isinstance(sidebar.electrode_layout_btn, QPushButton)
    assert not hasattr(sidebar, "electrode_layout_status")
    assert sidebar.electrode_layout_btn.toolTip() == (
        "No electrode layout configured. Load EEG data to review positions."
    )
    assert sidebar.electrode_layout_btn.accessibleDescription() == (
        "No electrode layout configured. Load EEG data to review positions."
    )
    assert not hasattr(sidebar, "clear_btn")
    assert not sidebar.findChildren(QPushButton, "ResetSessionButton")
    assert all(
        button.text() != "Reset Session" for button in sidebar.findChildren(QPushButton)
    )


def _record_bids_layout_commands(monkeypatch, layout, channels):
    state = {
        "electrode_layout": layout,
        "interpretation": {"source_kind": "bids"},
        "raw": {"channels": channels},
        "active_training": {"has_trainer": False},
    }
    dispatched = []

    def execute(_widget, command, **_kwargs):
        dispatched.append(command)
        return CommandResult.success_result(
            command_name=command.name.value,
            message="Layout available",
            state=None,
            changed_state=ChangedState(),
            diagnostics={"state": state},
        )

    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.get_command_capability",
        lambda *_: CommandCapability(CommandName.APPLY_MONTAGE.value, True),
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.execute_application_command", execute
    )
    return dispatched


@pytest.mark.parametrize("status", ["ready", "limited"])
def test_bids_layout_opens_the_same_dialog_summary_without_dispatching_apply(
    sidebar, monkeypatch, status
):
    dispatched = _record_bids_layout_commands(
        monkeypatch,
        {
            "source": "bids",
            "status": status,
            "positioned_channel_count": 3,
            "channel_count": 4,
            "coordinate_summary": "head",
            "channel_names": ["C3"],
            "electrode_names": ["C3"],
        },
        ["C3", "C4", "P3", "P4"],
    )
    opened = []

    class SummaryDialog:
        def __init__(self, *_args, **kwargs):
            opened.append(kwargs)

        @staticmethod
        def exec():
            return False

    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.visualization.montage_picker_dialog.PickMontageDialog",
        SummaryDialog,
    )

    outcome = sidebar.open_electrode_layout()

    assert outcome.status.value == "cancelled"
    assert opened == [
        {
            "current_layout": {
                "source": "bids",
                "status": status,
                "positioned_channel_count": 3,
                "channel_count": 4,
                "coordinate_summary": "head",
                "name": None,
                "bids_restore_available": False,
                "channel_names": ["C3"],
                "electrode_names": ["C3"],
                "preparation_state": None,
                "preparation_reason": None,
            },
            "is_bids_source": True,
            "layout_changes_allowed": True,
        }
    ]
    assert len(dispatched) == 1
    assert isinstance(dispatched[0], QueryStateCommand)
    assert sidebar._active_electrode_layout_dialog is None


def test_bids_layout_restore_dispatches_only_the_restore_command(sidebar, monkeypatch):
    dispatched = _record_bids_layout_commands(
        monkeypatch,
        {
            "source": "manual",
            "status": "ready",
            "bids_restore_available": True,
        },
        ["C3"],
    )

    class RestoreDialog:
        def __init__(self, *_args, **_kwargs):
            pass

        @staticmethod
        def exec():
            return True

        @staticmethod
        def restore_bids_requested():
            return True

    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.visualization.montage_picker_dialog.PickMontageDialog",
        RestoreDialog,
    )

    outcome = sidebar.open_electrode_layout()

    assert outcome.status is InteractionStatus.COMPLETED
    assert isinstance(dispatched[0], QueryStateCommand)
    assert dispatched[1].restore_bids is True
    assert dispatched[1].channels == []
    assert dispatched[1].positions == []


@pytest.mark.parametrize("restore_bids", [False, True])
def test_electrode_layout_review_is_generation_fenced_before_replace_or_restore(
    sidebar, monkeypatch, restore_bids, modal_alerts
):
    """A changed dataset rejects either reviewed layout submission for re-review."""
    reviewed_generation = 41
    state = {
        "electrode_layout": {},
        "interpretation": {"source_kind": "bids"},
        "raw": {"channels": ["C3"]},
        "active_training": {"has_trainer": False},
    }
    calls = []
    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.get_application_view_publication",
        lambda *_: SimpleNamespace(generation=reviewed_generation),
    )

    def execute(_widget, command, **kwargs):
        calls.append((command, kwargs))
        if isinstance(command, QueryStateCommand):
            return SimpleNamespace(failed=False, diagnostics={"state": state})
        return SimpleNamespace(
            failed=True,
            message="Nothing was applied. Review the latest dataset and try again.",
            diagnostics={"stale_publication": True},
        )

    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.execute_application_command", execute
    )

    class ReviewedDialog:
        def __init__(self, *_args, **_kwargs):
            self.montage_combo = None

        @staticmethod
        def exec():
            return True

        @staticmethod
        def restore_bids_requested():
            return restore_bids

        @staticmethod
        def get_result():
            return ["C3"], [(0.0, 0.0, 0.08)]

        @staticmethod
        def get_electrode_names():
            return ["C3"]

    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.visualization.montage_picker_dialog.PickMontageDialog",
        ReviewedDialog,
    )

    outcome = sidebar.open_electrode_layout()

    assert outcome.status.value == "blocked"
    assert [
        kwargs["expected_publication_generation"] for _command, kwargs in calls
    ] == [reviewed_generation, reviewed_generation]
    assert isinstance(calls[0][0], QueryStateCommand)
    assert isinstance(calls[1][0], ApplyMontageCommand)
    assert calls[1][0].restore_bids is restore_bids
    assert modal_alerts == [
        (
            sidebar,
            AlertSeverity.WARNING,
            "Review Electrode Layout Again",
            "Nothing was applied. Review the latest dataset and try again.",
        )
    ]


def test_replace_layout_accepts_numpy_positions_from_the_real_picker(
    sidebar, monkeypatch, choose_standard_montage
):
    """A reviewed picker result reaches the command spine instead of truth-testing ndarray."""

    montage_positions = {
        "C3": (0.0, 0.0, 0.08),
        "C4": (0.04, 0.0, 0.08),
        "Cz": (0.0, 0.04, 0.08),
    }
    monkeypatch.setattr(
        "XBrainLab.ui.dialogs.visualization.montage_picker_dialog.get_montage_positions",
        lambda _name: {"ch_pos": montage_positions},
    )
    dispatched = []
    state = {
        "electrode_layout": {},
        "interpretation": {"source_kind": "bids"},
        "raw": {"channels": ["C3", "C4", "Cz"]},
        "active_training": {"has_trainer": False},
    }

    def execute(_widget, command, **_kwargs):
        dispatched.append(command)
        if isinstance(command, QueryStateCommand):
            return SimpleNamespace(failed=False, diagnostics={"state": state})
        return SimpleNamespace(failed=False)

    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.execute_application_command", execute
    )

    outcome = sidebar.open_electrode_layout(default_montage="standard_1020")

    assert outcome.status is InteractionStatus.COMPLETED
    assert isinstance(dispatched[0], QueryStateCommand)
    applied = dispatched[1]
    assert isinstance(applied, ApplyMontageCommand)
    assert applied.channels == ["C3", "C4", "Cz"]
    assert applied.positions == [
        (0.0, 0.0, 0.08),
        (0.04, 0.0, 0.08),
        (0.0, 0.04, 0.08),
    ]


def _publish_layout(monkeypatch, layout, **state):
    publication = SimpleNamespace(
        effective_capabilities={},
        state=SimpleNamespace(electrode_layout=layout, **state),
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.get_application_view_publication",
        lambda *_: publication,
    )
    monkeypatch.setattr(
        "XBrainLab.ui.panels.dataset.sidebar.has_real_application_context",
        lambda *_: False,
    )


def test_bids_layout_publication_keeps_tooltip_and_notifies_once(sidebar, monkeypatch):
    layout = SimpleNamespace(
        status="ready",
        source="bids",
        positioned_channel_count=4,
        channel_count=4,
    )
    _publish_layout(monkeypatch, layout)
    status = MagicMock()
    monkeypatch.setattr(sidebar, "_show_status", status)

    sidebar.update_sidebar()
    sidebar.update_sidebar()

    assert sidebar.electrode_layout_btn.toolTip() == (
        "BIDS layout ready · 4 of 4 EEG channels positioned"
    )
    assert sidebar.electrode_layout_btn.accessibleDescription() == (
        "BIDS layout ready · 4 of 4 EEG channels positioned"
    )
    status.assert_called_once()


def test_layout_status_projects_loading_and_manual_partial_states(sidebar, monkeypatch):
    layout = SimpleNamespace(
        status="pending",
        source=None,
        positioned_channel_count=0,
        channel_count=22,
    )
    _publish_layout(monkeypatch, layout)

    sidebar.update_sidebar()
    assert sidebar.electrode_layout_btn.toolTip() == "Preparing BIDS electrode layout"

    layout.status = "limited"
    layout.source = "manual"
    layout.positioned_channel_count = 18
    sidebar.update_sidebar()
    assert sidebar.electrode_layout_btn.toolTip() == (
        "Manual layout limited · 18 of 22 EEG channels positioned"
    )

    layout.status = "failed"
    layout.source = "bids"
    sidebar.update_sidebar()
    assert sidebar.electrode_layout_btn.toolTip() == "BIDS electrode layout unavailable"


def test_publication_refreshes_only_an_active_pending_electrode_summary(
    sidebar, qtbot, monkeypatch
):
    positions = {"C3": (0.0, 0.0, 0.08), "C4": (0.04, 0.0, 0.08)}
    with (
        patch(
            "XBrainLab.ui.dialogs.visualization.montage_picker_dialog.get_builtin_montages",
            return_value=["standard_1020"],
        ),
        patch(
            "XBrainLab.ui.dialogs.visualization.montage_picker_dialog.get_montage_positions",
            return_value={"ch_pos": positions},
        ),
    ):
        dialog = PickMontageDialog(
            None,
            ["C3", "C4"],
            is_bids_source=True,
            current_layout={"source": None, "status": "pending"},
        )
    qtbot.addWidget(dialog)
    sidebar._active_electrode_layout_dialog = dialog
    layout = SimpleNamespace(
        status="ready",
        source="bids",
        positioned_channel_count=4,
        channel_count=4,
        name=None,
    )
    _publish_layout(
        monkeypatch,
        layout,
        visualization=SimpleNamespace(
            montage_preparation_state="ready", montage_preparation_reason=None
        ),
    )

    sidebar.update_sidebar()

    title = dialog.findChild(QLabel, "ElectrodeLayoutSummaryTitle")
    assert title is not None
    assert title.text() == "Dataset electrode coordinates"
    dialog.show_mapping_page()
    sidebar.update_sidebar()
    assert dialog.mapping_page is not None
    assert dialog.mapping_page.isHidden() is False


def test_channel_selection_uses_neutral_action_style(sidebar):
    style = sidebar.chan_select_btn.styleSheet()

    assert style == _DATASET_SIDEBAR_BUTTON_STYLE
    assert Stylesheets.SIDEBAR_BTN in style
    assert f"padding-left: {_ACTION_TEXT_HORIZONTAL_PADDING // 2}px" in style
    assert f"padding-right: {_ACTION_TEXT_HORIZONTAL_PADDING // 2}px" in style
    assert sidebar.chan_select_btn.styleSheet() != Stylesheets.BTN_SUCCESS


def test_update_sidebar_reads_one_atomic_capability_publication(qtbot):
    panel = MagicMock()
    panel.action_handler = MagicMock()
    panel.action_handler._data_interpretation.is_busy = False
    panel.main_window = QWidget()
    panel.main_window.study = Study()
    publication = get_application_service(
        panel.main_window.study,
    ).get_view_publication()

    class Runtime:
        def __init__(self) -> None:
            self.publication_reads = 0

        def get_view_publication(self):
            self.publication_reads += 1
            return publication

    runtime = Runtime()
    widget = DatasetSidebar(panel, parent=None)
    qtbot.addWidget(widget)

    with patch(
        "XBrainLab.ui.application_capabilities.application_ui_runtime",
        return_value=runtime,
    ):
        widget.update_sidebar()

    assert runtime.publication_reads == 1


def _study_sidebar(qtbot, study):
    panel = MagicMock()
    panel.action_handler._data_interpretation.is_busy = False
    panel.main_window = QWidget()
    panel.main_window.study = study
    widget = DatasetSidebar(panel, parent=None)
    qtbot.addWidget(widget)
    return widget


def test_update_sidebar_refuses_real_study_no_capability_lock_data_fallback(qtbot):
    widget = _study_sidebar(qtbot, Study())

    def execute_for(_, command, refresh=True):
        if isinstance(command, QueryStateCommand):
            return SimpleNamespace(failed=False, diagnostics={"state": {}})
        return None

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "XBrainLab.ui.panels.dataset.sidebar.get_command_capability",
            lambda *_: None,
        )
        monkeypatch.setattr(
            "XBrainLab.ui.panels.dataset.sidebar.get_application_view_publication",
            lambda *_: None,
        )
        monkeypatch.setattr(
            "XBrainLab.ui.panels.dataset.sidebar.execute_application_command",
            execute_for,
        )
        widget.update_sidebar()

    assert widget.import_btn.isEnabled() is False
    assert "unavailable" in widget.import_btn.toolTip()


@pytest.mark.parametrize("deferred_startup", [True, False])
def test_update_sidebar_missing_publication_fails_closed(qtbot, deferred_startup):
    widget = _study_sidebar(qtbot, Study())
    unavailable = (
        patch.object(widget, "_uses_startup_bootstrap_state", return_value=True)
        if deferred_startup
        else patch(
            "XBrainLab.ui.panels.dataset.sidebar.get_application_view_publication",
            return_value=None,
        )
    )
    with unavailable:
        widget.update_sidebar()
    expected = {
        widget.import_btn: "Data interpretation availability is unavailable right now.",
        widget.reload_recipe_btn: (
            "Recipe reload availability is unavailable right now."
        ),
        widget.chan_select_btn: (
            "Channel selection availability is unavailable right now."
        ),
    }
    for button, tooltip in expected.items():
        assert button.isEnabled() is False
        assert button.toolTip() == tooltip


def test_open_channel_selection_refuses_real_study_preflight_fallback(qtbot):
    widget = _study_sidebar(qtbot, Study())
    warning_calls = []
    with (
        patch(
            "XBrainLab.ui.panels.dataset.sidebar.get_command_capability",
            return_value=None,
        ),
        patch(
            "XBrainLab.ui.panels.dataset.sidebar.get_application_view_publication",
            return_value=None,
        ),
        patch(
            "XBrainLab.ui.panels.dataset.sidebar.show_warning",
            side_effect=lambda *args: warning_calls.append(args),
        ),
    ):
        widget.open_channel_selection()

    assert len(warning_calls) == 1
    assert warning_calls[0][1] == "Channel Selection Blocked"
    assert warning_calls[0][2] == (
        "Channel selection availability is unavailable right now."
    )


@pytest.fixture
def reviewed_channels(qtbot):
    study = Study()
    raw = _minimal_raw(Path("sub-01_task-mi_raw.fif"), channel_names=("C3", "C4"))
    study.set_loaded_data_list([raw], force_update=True)
    widget = _study_sidebar(qtbot, study)
    publication = get_application_service(study).get_view_publication()
    yield widget, publication
    get_application_service(study).close()


def _select_reviewed_channels(reviewed_channels, result):
    widget, publication = reviewed_channels

    def execute(_context, command, **kwargs):
        assert isinstance(command, PreprocessCommand)
        assert kwargs["expected_publication_generation"] == publication.generation
        boundary = kwargs["reviewed_preprocess_boundary"]
        assert boundary.publication_generation == publication.generation
        assert boundary.publication_revision == publication.revision
        assert boundary.state == publication.state
        return result

    with (
        patch(
            "XBrainLab.ui.dialogs.dataset.channel_selection_dialog.ChannelSelectionDialog",
        ) as dialog,
        patch(
            "XBrainLab.ui.panels.dataset.sidebar.execute_application_command",
            side_effect=execute,
        ),
        patch.object(widget, "_show_status") as show_status,
    ):
        dialog.return_value.exec.return_value = True
        dialog.return_value.get_result.return_value = ["C3", "C4"]
        widget.open_channel_selection()

    return show_status


def test_channel_selection_binds_reviewed_publication_without_false_warning(
    reviewed_channels, modal_alerts
):
    widget, _ = reviewed_channels
    show_status = _select_reviewed_channels(
        reviewed_channels,
        CommandResult.success_result(
            command_name="preprocess",
            message="done",
            state=None,
            changed_state=ChangedState(),
        ),
    )
    assert not modal_alerts
    show_status.assert_called_once_with("Channel selection applied")
    widget.panel.update_panel.assert_not_called()


def test_channel_selection_uses_captured_channels_when_montage_settles(
    qtbot,
):
    study = Study()
    raw = _minimal_raw(Path("channels.fif"), channel_names=("C3", "C4"))
    study.set_loaded_data_list([raw], force_update=True)
    widget = _study_sidebar(qtbot, study)
    service = get_application_service(study)
    reviewed = settle_montage_after_capture(service)

    with (
        patch(
            "XBrainLab.ui.panels.dataset.sidebar.get_application_view_publication",
            return_value=reviewed,
        ),
        patch(
            "XBrainLab.ui.dialogs.dataset.channel_selection_dialog.ChannelSelectionDialog",
        ) as dialog,
        patch("XBrainLab.ui.panels.dataset.sidebar.show_warning") as warning,
    ):
        dialog.return_value.exec.return_value = False
        widget.open_channel_selection()

    dialog.assert_called_once_with(widget, ["C3", "C4"])
    warning.assert_not_called()


@pytest.mark.parametrize(
    ("stale_diagnostic", "raw_change", "warning_subject"),
    [
        ("stale_publication", {}, "Dataset"),
        ("stale_prepared_preprocess", {}, "Dataset"),
        ("stale_publication", {"channels": ["C3"]}, "Channels"),
        ("stale_publication", {"files": ["sub-02_task-mi_raw.fif"]}, "Channels"),
    ],
    ids=["metadata", "prepared-preprocess", "channels", "source"],
)
def test_channel_selection_warns_about_changed_review(
    reviewed_channels, modal_alerts, stale_diagnostic, raw_change, warning_subject
):
    widget, publication = reviewed_channels
    state = publication.state
    if raw_change:
        state = replace(state, raw=replace(state.raw, **raw_change))
    stale_result = CommandResult.failure_result(
        command_name=CommandName.PREPROCESS.value,
        message="generic backend stale message",
        state=state,
        changed_state=ChangedState(),
        error_type=ErrorType.PRECONDITION,
        recoverable=True,
        diagnostics={stale_diagnostic: True},
    )

    show_status = _select_reviewed_channels(reviewed_channels, stale_result)
    assert modal_alerts == [
        (
            widget,
            AlertSeverity.WARNING,
            f"{warning_subject} Changed",
            f"Nothing was applied. Review the latest {warning_subject.lower()} and try again.",
        )
    ]
    show_status.assert_not_called()


def test_button_connections(sidebar):
    # Verify connections call action handler
    sidebar.import_btn.setEnabled(True)
    sidebar.reload_recipe_btn.setEnabled(True)
    sidebar.import_btn.click()
    sidebar.panel.action_handler.import_data.assert_called_once()

    sidebar.reload_recipe_btn.click()
    sidebar.panel.action_handler.reload_interpretation_recipe.assert_called_once()
