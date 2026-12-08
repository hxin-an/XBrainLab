from __future__ import annotations

import tempfile
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image, ImageDraw
from PyQt6.QtCore import QObject, QPoint, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QAbstractSlider,
    QApplication,
    QComboBox,
    QDockWidget,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QStyle,
    QTableWidget,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import scripts.validation.capture_human_like_product_walkthrough as walkthrough_module
import scripts.validation.human_like_walkthrough.capture as walkthrough_capture
from scripts.validation.capture_artifacts import (
    collect_source_identity,
    publication_io_path,
)
from scripts.validation.capture_human_like_product_walkthrough import (
    DEFAULT_OUTPUT_DIR,
    NARROW_WINDOW_SIZE,
    REQUIRED_PHASES,
    SCREENSHOT_NAMES,
    _assert_assistant_dock_rendered,
    _assert_main_navigation_rendered,
    _assert_right_panels_rendered,
    _assert_step_navigation_rendered,
    _data_import_visual_evidence_failures,
    _grab_widget_to_path,
    _required_command_payload,
    _ru_maxrss_kb,
    _use_native_window_capture,
    build_pass_fail_summary,
    build_resource_smoke_summary,
    build_ui_quality_review,
    build_workflow_contract_failures,
    capture_named,
    claim_boundary,
    dataset_page_geometry,
    finalize_walkthrough_after_close,
    forbidden_visible_text,
    is_nearly_black,
    publish_artifact_run,
    render_markdown,
    resource_snapshot,
    settle_window_close_for_capture,
    settle_window_geometry_for_capture,
    visible_text_snapshot,
)
from scripts.validation.human_like_walkthrough.capture import (
    isolated_assistant_settings,
)
from scripts.validation.human_like_walkthrough.contract import (
    ASSISTANT_BLOCKED_REQUEST,
    ASSISTANT_CLARIFICATION_REQUEST,
    ASSISTANT_CONFIRM_CONFIRMATION_REQUEST,
    ASSISTANT_CONFIRMED_TERMINAL_MESSAGE,
    ASSISTANT_EVIDENCE_CONTRACT_VERSION,
    ASSISTANT_EXISTING_UI_REQUEST,
    ASSISTANT_NORMAL_REQUEST,
    ASSISTANT_PROCESSING_REQUEST,
    ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS,
    ASSISTANT_REQUIRED_SCREENSHOTS,
    ASSISTANT_STOPPED_MESSAGE,
    ASSISTANT_WORKFLOW_CLARIFICATION_MESSAGE,
    build_artifact_contract,
)
from scripts.validation.human_like_walkthrough.data_interpretation import (
    apply_review_choices,
    pairing_rows,
    source_event_field_matches,
    tree_rows,
)
from scripts.validation.human_like_walkthrough.driver import (
    WalkthroughAssistantController,
    build_state_backed_assistant_response,
    drive_assistant_request,
    install_walkthrough_assistant,
)
from scripts.validation.human_like_walkthrough.evidence import (
    _evaluation_scroll_reachability,
    _overlapping_x_tick_labels,
    aggregate_info_readability_evidence,
    assistant_main_window_evidence,
    assistant_runtime_evidence,
    chat_panel_geometry,
    evaluation_plot_readability_evidence,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_consecutive_complete_frames as _assert_consecutive_complete_frames,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_region_has_no_unpainted_block as _assert_region_has_no_unpainted_block,
)
from scripts.validation.human_like_walkthrough.validation import (
    build_assistant_claim_contract_review,
    build_assistant_runtime_contract_review,
    build_assistant_settings_recovery_review,
    build_assistant_stage_copy_review,
    build_chat_geometry_review,
)
from XBrainLab.backend.application import EvaluationRenderData
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationResolution,
    AgentConfirmationResolutionStatus,
)
from XBrainLab.llm.agent.response_presentation import (
    AssistantPanelNavigationRequest,
    AssistantPanelTarget,
    AssistantResponsePresentation,
)
from XBrainLab.llm.agent.turn import (
    AssistantTurnCorrelation,
    AssistantTurnRequest,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.model_catalog import PRIMARY_LOCAL_MODEL_ID
from XBrainLab.ui.chat.message_bubble import MessageBubble
from XBrainLab.ui.chat.presentation import (
    ChatTurnCancelability,
    ChatTurnPresentation,
    ChatTurnPresentationPhase,
)
from XBrainLab.ui.components.agent_manager import AgentManager
from XBrainLab.ui.components.info_panel import AggregateInfoPanel
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel


@pytest.fixture
def capture_cli_style(qapp):
    """Use the real CLI's Fusion rendering without leaking into other tests."""
    previous_style = qapp.style().objectName()
    try:
        qapp.setStyle("Fusion")
        yield
    finally:
        assert qapp.setStyle(previous_style) is not None
        assert qapp.style().objectName() == previous_style


@pytest.fixture(scope="module")
def source_identity_snapshot() -> Mapping[str, Any]:
    """Share one exact checkout snapshot across source-independent unit cases."""
    return collect_source_identity(walkthrough_module.ROOT, refresh=True)


def _admit_walkthrough_turn(
    controller: WalkthroughAssistantController,
    text: str,
) -> AssistantTurnRequest:
    request = AssistantTurnRequest(
        correlation=AssistantTurnCorrelation(generation=1, turn_id=1),
        text=text,
    )
    controller.handle_user_turn(request)
    return request


@pytest.mark.parametrize("capture_fails", [False, True])
def test_assistant_settings_isolation_builds_a_complete_pinned_model_snapshot(
    monkeypatch, tmp_path_factory, capture_fails
) -> None:
    # Leave room for the real repository/revision cache hierarchy on Windows.
    tmp_path = tmp_path_factory.mktemp("as")
    host_path = tmp_path / "host" / "settings.json"
    legacy_path = tmp_path / "legacy-settings.json"
    assert LLMConfig().save_to_file(str(host_path))
    host_bytes = host_path.read_bytes()
    legacy_path.write_bytes(b"untouched legacy settings")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        LLMConfig, "_default_settings_path", staticmethod(lambda: str(host_path))
    )
    monkeypatch.setattr(
        LLMConfig, "_legacy_settings_path", staticmethod(lambda: str(legacy_path))
    )
    original_bindings = {
        name: LLMConfig.__dict__[name]
        for name in (
            "_default_settings_path",
            "_legacy_settings_path",
            "load_from_file",
        )
    }

    expected_exit = (
        pytest.raises(RuntimeError, match="capture failed")
        if capture_fails
        else nullcontext()
    )
    with expected_exit, isolated_assistant_settings() as isolation:
        config = LLMConfig.load_from_file()

        assert config is not None
        assert config.cache_dir == str(isolation.cache_root)
        assert config.has_local_model_cache(PRIMARY_LOCAL_MODEL_ID) is True
        assert LLMConfig._default_settings_path() == str(isolation.settings_path)
        assert isolation.settings_path.is_file()
        assert isolation.settings_path.is_relative_to(tmp_path)
        assert config.save_to_file()
        assert host_path.read_bytes() == host_bytes
        if capture_fails:
            raise RuntimeError("capture failed")

    assert host_path.read_bytes() == host_bytes
    assert legacy_path.read_bytes() == b"untouched legacy settings"
    assert not isolation.cache_root.exists()
    assert not isolation.settings_path.parent.exists()
    assert LLMConfig._default_settings_path() == str(host_path)
    assert all(
        LLMConfig.__dict__[name] is binding
        for name, binding in original_bindings.items()
    )
    if not capture_fails:
        assert isolation.evidence["host_config_unchanged"] is True


def _show_evaluation_readability_panel(qtbot, class_count):
    panel = EvaluationPanel()
    qtbot.addWidget(panel)
    panel.resize(1280, 920)
    panel.plot_stack.setCurrentIndex(0)
    panel.matrix_widget.update_plot(
        EvaluationRenderData(
            labels=np.arange(class_count),
            outputs=np.eye(class_count),
            metrics={},
            class_labels={i: f"Class {i}" for i in range(class_count)},
            summary_identity=None,
            evaluation_split="test",
        )
    )
    with qtbot.waitExposed(panel):
        panel.show()
    panel._update_responsive_layout()
    qtbot.wait(50)
    return panel


def test_narrow_evaluation_scroll_endpoint_survives_queued_control_reflow(qtbot):
    panel = _show_evaluation_readability_panel(qtbot, 2)
    panel.matrix_widget.update_plot(
        EvaluationRenderData(
            labels=np.array([0, 1]),
            outputs=np.eye(2),
            metrics={},
            class_labels={0: "Left hand", 1: "Right hand"},
            summary_identity=None,
            evaluation_split="test",
        )
    )
    # The plot allocation left by the 760x520 window and its Assistant dock.
    panel.resize(440, 448)
    for _ in range(10):
        QApplication.processEvents()
    canvas = panel.matrix_widget.canvas
    scroll = panel.matrix_widget.findChild(QScrollArea)
    bars = (scroll.horizontalScrollBar(), scroll.verticalScrollBar())
    assert all(bar.maximum() > 0 for bar in bars)
    assert panel._charts_are_tabbed
    assert panel._details_in_chart_tabs

    # A user reaching the bottom must remain there after deferred layout work,
    # not be clamped by a transiently taller viewport on every event-loop turn.
    for _ in range(3):
        for bar in bars:
            bar.triggerAction(QAbstractSlider.SliderAction.SliderToMaximum)
        QApplication.processEvents()
        assert all(bar.value() == bar.maximum() for bar in bars)
        assert canvas.visibleRegion().contains(
            QPoint(canvas.width() - 1, canvas.height() - 1)
        )

    original = tuple(bar.value() for bar in bars)
    evidence = evaluation_plot_readability_evidence(
        SimpleNamespace(evaluation_panel=panel)
    )
    assert evidence["readable_reachable"]
    assert evidence["scroll_reachability"]["reachable"]
    assert tuple(bar.value() for bar in bars) == original


@pytest.mark.parametrize("class_count", [4, 20])
def test_evaluation_readability_measures_visible_viewport(qtbot, class_count):
    panel = _show_evaluation_readability_panel(qtbot, class_count)
    window = SimpleNamespace(evaluation_panel=panel)
    scroll = panel.matrix_widget.findChild(QScrollArea)
    scroll.horizontalScrollBar().setValue(scroll.horizontalScrollBar().maximum() // 2)
    original = (
        scroll.horizontalScrollBar().value(),
        scroll.verticalScrollBar().value(),
    )
    evidence = evaluation_plot_readability_evidence(window)
    assert (
        scroll.horizontalScrollBar().value(),
        scroll.verticalScrollBar().value(),
    ) == original
    assert evidence["readable_reachable"]
    scroll = panel.matrix_widget.findChild(QScrollArea)
    if class_count == 20:
        assert scroll.horizontalScrollBar().maximum() > 0
        assert not evidence["fully_visible"]
        assert evidence["content_readable"]
        assert evidence["requires_scrolling"]
        scroll.horizontalScrollBar().setValue(scroll.horizontalScrollBar().maximum())
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        QApplication.processEvents()
        assert scroll.widget().geometry().right() <= scroll.viewport().width()
        assert scroll.widget().geometry().bottom() <= scroll.viewport().height()
        assert not evaluation_plot_readability_evidence(window)["fully_visible"]
    else:
        assert scroll.horizontalScrollBar().maximum() == 0
        assert scroll.verticalScrollBar().maximum() == 0
        assert evidence["fully_visible"]
        assert not evidence["requires_scrolling"]
    assert evidence["readable_reachable"]
    assert evidence["scroll_reachability"]["reachable"]
    panel.matrix_widget.hide()
    QApplication.processEvents()
    assert not evaluation_plot_readability_evidence(window)["fully_visible"]
    assert not evaluation_plot_readability_evidence(window)["readable_reachable"]


@pytest.mark.parametrize("fault", ["initial_layout", "covered_at_one_endpoint"])
def test_scrollbar_evidence_matches_the_canvas_at_each_endpoint(qtbot, fault) -> None:
    scroll = QScrollArea()
    qtbot.addWidget(scroll)
    scroll.resize(200, 200)
    canvas = QWidget()
    canvas.setFixedSize(400, 400)
    scroll.setWidget(canvas)
    with qtbot.waitExposed(scroll):
        scroll.show()
    hbar, vbar = scroll.horizontalScrollBar(), scroll.verticalScrollBar()
    assert hbar.maximum() > 0 and vbar.maximum() > 0

    if fault == "initial_layout":
        hbar.setEnabled(False)
        QTimer.singleShot(0, lambda: hbar.setEnabled(True))
    else:
        cover = QWidget(hbar.parentWidget())
        cover.setGeometry(hbar.geometry())
        cover.raise_()

        def place_cover():
            cover.setVisible(
                hbar.value() == hbar.maximum() and vbar.value() == vbar.minimum()
            )

        hbar.valueChanged.connect(place_cover)
        vbar.valueChanged.connect(place_cover)
        place_cover()

    result = _evaluation_scroll_reachability(canvas, scroll)

    assert result["reachable"] is (fault == "initial_layout")
    assert result["initial_controls"]["horizontal"]["enabled"] is (
        fault != "initial_layout"
    )
    observed = [e["controls"]["horizontal"]["unobscured"] for e in result["endpoints"]]
    assert observed == [True, fault != "covered_at_one_endpoint", True, True]
    assert all(
        e["corner_visible"] and e["viewport_unobscured"] for e in result["endpoints"]
    )
    assert result["original_position"] == result["restored_position"]


@pytest.mark.parametrize(
    "fault",
    [
        "covered",
        "covered_bar",
        "disabled_bar",
        "hidden_bar",
        "short_range",
        "clipped_label",
    ],
)
def test_evaluation_scroll_readability_rejects_unreachable_or_clipped_content(
    qtbot, fault
):
    panel = _show_evaluation_readability_panel(qtbot, 20)
    canvas = panel.matrix_widget.canvas
    scroll = panel.matrix_widget.findChild(QScrollArea)
    assert scroll.horizontalScrollBar().maximum() > 0
    if fault == "covered":
        cover = QWidget(scroll.viewport())
        cover.setGeometry(5, 5, 40, 40)
        cover.setStyleSheet("background: red")
        cover.show()
        cover.raise_()
    elif fault == "covered_bar":
        bar = scroll.horizontalScrollBar()
        cover = QWidget(bar.parentWidget())
        cover.setGeometry(bar.geometry())
        cover.setStyleSheet("background: red")
        cover.show()
        cover.raise_()
    elif fault == "disabled_bar":
        scroll.horizontalScrollBar().setEnabled(False)
    elif fault == "hidden_bar":
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    elif fault == "short_range":
        scroll.horizontalScrollBar().setMaximum(1)
    else:
        axis = canvas.figure.axes[0]
        axis.set_title("Outside the figure", y=100)
    QApplication.processEvents()
    if fault == "covered_bar":
        assert bar.parentWidget().childAt(bar.geometry().center()) is cover
    before = (scroll.horizontalScrollBar().value(), scroll.verticalScrollBar().value())
    evidence = evaluation_plot_readability_evidence(
        SimpleNamespace(evaluation_panel=panel)
    )
    assert not evidence["readable_reachable"]
    assert (
        scroll.horizontalScrollBar().value(),
        scroll.verticalScrollBar().value(),
    ) == before


def test_rotated_x_tick_overlap_uses_anchor_spacing_not_axis_aligned_bounds() -> None:
    rows = [
        {
            "text": "Left hand",
            "x0": 100.0,
            "x1": 160.0,
            "anchor_x": 130.0,
            "rotation": 45.0,
        },
        {
            "text": "Right hand",
            "x0": 145.0,
            "x1": 215.0,
            "anchor_x": 180.0,
            "rotation": 45.0,
        },
    ]

    assert _overlapping_x_tick_labels(rows) == []

    rows[1]["anchor_x"] = 142.0
    assert _overlapping_x_tick_labels(rows) == ["Left hand / Right hand"]


def test_horizontal_x_ticks_require_visible_spacing() -> None:
    rows = [
        {
            "text": "Left hand",
            "x0": 100.0,
            "x1": 150.0,
            "anchor_x": 125.0,
            "rotation": 0.0,
        },
        {
            "text": "Right hand",
            "x0": 154.0,
            "x1": 214.0,
            "anchor_x": 184.0,
            "rotation": 0.0,
        },
    ]

    assert _overlapping_x_tick_labels(rows) == ["Left hand / Right hand"]


class _SidebarStub(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.info_panel = AggregateInfoPanel(None)


class _DatasetPanelStub(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.table = QTableWidget(1, 1, self)
        self.sidebar = _SidebarStub(self)


class _WindowStub:
    def __init__(self) -> None:
        self.dataset_panel = _DatasetPanelStub()


@pytest.mark.parametrize(
    "text",
    [
        "A plain EEG explanation.",
        "First explanation.\n\n```python\nx = 1\n```\n\nFinal explanation.",
        "```python\nx = 1\n```",
    ],
)
def test_assistant_overflow_checks_every_rendered_prose_block(qtbot, text) -> None:
    from scripts.validation.human_like_walkthrough.evidence import (
        _assistant_text_overflow,
    )
    from XBrainLab.ui.chat.controller import ChatController
    from XBrainLab.ui.chat.panel import ChatPanel

    with patch("XBrainLab.ui.chat.panel.ToolDebugMode", return_value=None):
        panel = ChatPanel()
    qtbot.addWidget(panel)
    history = ChatController()
    panel.connect_controller(history)
    panel.resize(420, 780)
    panel.show()
    history.add_agent_message(text)
    qtbot.wait(30)
    bubble = panel.findChild(MessageBubble)
    assert bubble is not None
    assert bubble.isVisible()
    assert not any(
        name.startswith("message_bubble_") for name in _assistant_text_overflow(panel)
    )

    if bubble.content_view.text_views:
        # A clipped later prose block must fail even when the first still fits.
        bubble.content_view.text_views[-1].setFixedHeight(1)
        assert "message_bubble_0" in _assistant_text_overflow(panel)
    else:
        assert len(bubble.code_blocks) == 1


def test_inline_runtime_state_is_recorded_as_runtime_owned(qtbot) -> None:
    from unittest.mock import patch

    from scripts.validation.human_like_walkthrough.evidence import (
        assistant_notice_evidence,
    )
    from XBrainLab.ui.chat.panel import ChatPanel

    with patch("XBrainLab.ui.chat.panel.ToolDebugMode", return_value=None):
        panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.show()
    panel.set_runtime_state(
        "failed",
        "The local model could not start. Open assistant settings.",
    )

    evidence = assistant_notice_evidence(panel)

    assert evidence["visible"] is True
    assert evidence["source"] == "inline_runtime"
    assert evidence["owner"] == "runtime"


def test_assistant_error_evidence_accepts_actionable_case_insensitive_copy(
    qtbot,
) -> None:
    from unittest.mock import patch

    from scripts.validation.human_like_walkthrough.evidence import (
        assistant_error_evidence,
    )
    from XBrainLab.ui.chat.controller import ChatController
    from XBrainLab.ui.chat.panel import ChatPanel

    with patch("XBrainLab.ui.chat.panel.ToolDebugMode", return_value=None):
        panel = ChatPanel()
    qtbot.addWidget(panel)
    controller = ChatController()
    panel.connect_controller(controller)
    panel.show()
    controller.add_agent_message(
        "The assistant could not complete the request. Try again."
    )
    qtbot.wait(1)

    evidence = assistant_error_evidence(panel)

    assert evidence["raw_error_visible"] is False
    assert evidence["sanitized_message_visible"] is True


def test_aggregate_info_readability_gate_rejects_collapsed_key_column(qtbot) -> None:
    evaluation_panel = QWidget()
    layout = QVBoxLayout(evaluation_panel)
    info_panel = AggregateInfoPanel(evaluation_panel)
    cast(Any, evaluation_panel).info_panel = info_panel
    layout.addWidget(info_panel)
    qtbot.addWidget(evaluation_panel)
    data = {
        "subject": "S01",
        "session": "session-01",
        "epochs_length": 120,
        "is_raw": False,
        "event": {"labels": ["left", "right"], "count": 120},
        "n_channels": 64,
        "sampling_frequency": 250.0,
        "epoch_duration_samples": 250,
        "tmin": -0.2,
        "highpass": 0.5,
        "lowpass": 40.0,
    }
    info_panel.update_info(preprocessed_data_list=[data])
    evaluation_panel.resize(260, 380)
    evaluation_panel.show()
    qtbot.wait(0)

    info_panel.table.setColumnWidth(0, 24)
    evidence = aggregate_info_readability_evidence(evaluation_panel)

    assert evidence["visible"] is True
    assert evidence["fully_readable"] is False
    assert "Epoch length" in evidence["clipped_labels"]


def test_assistant_artifact_contract_names_manager_signal_evidence() -> None:
    contract = build_artifact_contract()

    assert contract["version"] == ASSISTANT_EVIDENCE_CONTRACT_VERSION
    assert contract["assistant_driver"] == "agent_manager_qt_signals"
    assert contract["assistant_capture_target"] == "full_dock"
    assert contract["assistant_state_capture_target"] == (
        "full_dock_and_full_main_window"
    )
    assert contract["assistant_handoff_capture_target"] == "full_main_window"
    assert contract["assistant_full_window_phases"] == list(
        ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS
    )
    assert contract["assistant_full_window_screenshots"] == dict(
        ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS
    )
    assert len(ASSISTANT_REQUIRED_SCREENSHOTS) == len(
        set(ASSISTANT_REQUIRED_SCREENSHOTS)
    )


def test_assistant_main_window_evidence_measures_visible_product_geometry(
    qtbot,
) -> None:
    from XBrainLab.ui.chat.panel import ChatPanel

    window = QMainWindow()
    window.resize(900, 700)
    central = QWidget(window)
    central_layout = QVBoxLayout(central)
    nav_button = QPushButton("Dataset", central)
    page = QWidget(central)
    central_layout.addWidget(nav_button)
    central_layout.addWidget(page, 1)
    window.setCentralWidget(central)
    window_state = cast(Any, window)
    window_state.nav_btns = [nav_button]
    window_state.stack = page
    dock = QDockWidget(window)
    title_bar = QWidget(dock)
    title_layout = QHBoxLayout(title_bar)
    title = QLabel("XBrainLab Assistant", title_bar)
    title.setObjectName("AssistantDockTitle")
    title_layout.addWidget(title)
    dock.setTitleBarWidget(title_bar)
    panel = ChatPanel()
    panel.set_runtime_state("ready")
    dock.setWidget(panel)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(0)

    evidence = assistant_main_window_evidence(
        window,
        dock,
        panel,
        state="assistant_runtime_ready",
        workflow_status="ready",
    )

    assert evidence["geometry_passed"] is True
    assert evidence["title_text"] == "XBrainLab Assistant"
    assert evidence["title_text_fits"] is True
    assert evidence["composer_visible"] is True
    assert evidence["primary_action_text"] == "Send"
    assert evidence["main_content_visible"] is True
    assert evidence["main_navigation_visible_count"] == 1
    assert evidence["out_of_window_widgets"] == []
    assert evidence["overlapping_widgets"] == []


def test_narrow_walkthrough_uses_the_product_minimum_window_size() -> None:
    assert QSize(760, 520) == NARROW_WINDOW_SIZE


def test_state_backed_assistant_response_only_claims_observed_backend_truth() -> None:
    response = build_state_backed_assistant_response(
        SimpleNamespace(ok=True),
        {
            "training": {"finished_run_count": 1},
            "evaluation": {"available": True},
            "visualization": {"available": False},
        },
    )

    assert response.command_ok is True
    assert response.claims == ("training_complete", "evaluation_available")
    assert "training has finished" in response.text.lower()
    assert "evaluation results are available" in response.text.lower()
    assert "visualization" not in response.text.lower()


def test_failed_state_query_never_renders_success_language() -> None:
    response = build_state_backed_assistant_response(
        SimpleNamespace(ok=False),
        {
            "training": {"finished_run_count": 1},
            "evaluation": {"available": True},
            "visualization": {"available": True},
        },
    )

    assert response.command_ok is False
    assert response.claims == ()
    lowered = response.text.lower()
    for forbidden in ("complete", "finished", "available", "ready", "success"):
        assert forbidden not in lowered


def test_assistant_claim_review_compares_claims_with_recorded_backend_state() -> None:
    phase = {
        "phase": "assistant_successful_tool_result",
        "visible_text": [
            "Verified from the current workflow: training has finished; "
            "evaluation results are available."
        ],
        "workflow_state": {
            "training": {"finished_run_count": 1},
            "evaluation": {"available": True},
            "visualization": {"available": False},
        },
        "notes": {
            "assistant_claims": {
                "command_result": {"ok": True, "command": "query_state"},
                "claims": ["training_complete", "evaluation_available"],
                "response_text": (
                    "Verified from the current workflow: training has finished; "
                    "evaluation results are available."
                ),
            }
        },
    }

    assert build_assistant_claim_contract_review([phase])["passed"] is True

    phase["workflow_state"]["evaluation"]["available"] = False
    review = build_assistant_claim_contract_review([phase])

    assert review["passed"] is False
    assert "evaluation_available" in "; ".join(review["findings"])


def test_assistant_claim_review_rejects_failed_command_with_success_copy() -> None:
    phase = {
        "phase": "assistant_successful_tool_result",
        "visible_text": ["Training is complete. Evaluation is ready."],
        "workflow_state": {},
        "notes": {
            "assistant_claims": {
                "command_result": {"ok": False, "command": "query_state"},
                "claims": ["training_complete"],
                "response_text": "Training is complete. Evaluation is ready.",
            }
        },
    }

    review = build_assistant_claim_contract_review([phase])

    assert review["passed"] is False
    findings = "; ".join(review["findings"]).lower()
    assert "failed" in findings
    assert "success language" in findings


def test_settings_recovery_review_requires_real_dialog_save_and_runtime_sequence() -> (
    None
):
    phase = {
        "phase": "assistant_runtime_ready",
        "notes": {
            "assistant_settings_recovery": {
                "open_settings_clicked": True,
                "dialog_opened": True,
                "dialog_title": "Assistant Settings",
                "activate_clicked": True,
                "save_observed": True,
                "isolated_config": True,
                "host_config_unchanged": True,
                "runtime_sequence": ["failed", "loading", "ready"],
                "settings_screenshot": "assistant-settings.png",
                "selected_model": PRIMARY_LOCAL_MODEL_ID,
            }
        },
    }

    assert build_assistant_settings_recovery_review([phase])["passed"] is True

    phase["notes"]["assistant_settings_recovery"]["save_observed"] = False
    review = build_assistant_settings_recovery_review([phase])

    assert review["passed"] is False
    assert "save" in "; ".join(review["findings"]).lower()


def test_settings_recovery_review_rejects_non_primary_model_evidence() -> None:
    phase = {
        "phase": "assistant_runtime_ready",
        "notes": {
            "assistant_settings_recovery": {
                "open_settings_clicked": True,
                "dialog_opened": True,
                "dialog_title": "Assistant Settings",
                "activate_clicked": True,
                "save_observed": True,
                "isolated_config": True,
                "host_config_unchanged": True,
                "runtime_sequence": ["failed", "loading", "ready"],
                "settings_screenshot": "assistant-settings.png",
                "selected_model": "microsoft/Phi-4-mini-instruct",
            }
        },
    }

    review = build_assistant_settings_recovery_review([phase])

    assert review["passed"] is False
    assert PRIMARY_LOCAL_MODEL_ID in "; ".join(review["findings"])


def test_walkthrough_request_traverses_real_agent_manager_and_qt_signals(qtbot) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    manager = AgentManager(window, Study())
    manager.init_ui()
    try:
        controller = install_walkthrough_assistant(manager)
        controller.publish_runtime("ready")

        drive_assistant_request(
            manager,
            ASSISTANT_NORMAL_REQUEST,
        )

        assert manager.chat_controller.messages == [
            {"role": "user", "content": ASSISTANT_NORMAL_REQUEST},
            {
                "role": "assistant",
                "content": (
                    "I can help interpret EEG data and prepare a training-ready "
                    "dataset."
                ),
            },
        ]
        assert f"request:{ASSISTANT_NORMAL_REQUEST}" in controller.events
        assert "response:ready" in controller.events
    finally:
        manager.close()
        qtbot.waitUntil(lambda: manager.assistant_runtime.state.value == "closed")


def test_walkthrough_navigation_reaches_real_main_window_once(qtbot, test_app):
    test_app.init_agent()
    manager = test_app.agent_manager
    assert manager is not None
    terminals = []
    controller = install_walkthrough_assistant(manager)
    controller.turn_finished.connect(terminals.append)
    try:
        controller.publish_runtime("ready")
        test_app.show()
        assert manager.chat_dock is not None
        manager.chat_dock.show()
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        drive_assistant_request(manager, ASSISTANT_EXISTING_UI_REQUEST)
        qtbot.waitUntil(lambda: len(terminals) == 1)

        request = controller.last_panel_navigation
        assert request is not None
        assert test_app.stack.currentWidget() is test_app.evaluation_panel
        assert test_app.evaluation_panel.isVisible()
        assert controller.last_navigation_resolution == (request, True)
        assert terminals[0].correlation == request.correlation
        assert terminals[0].outcome == "completed"
        assert (
            manager.chat_controller.messages[-1]["content"]
            == "Opened Evaluation panel."
        )
        assert not manager.assistant_runtime.resolve_panel_navigation(
            request, success=True
        ).accepted
        app.processEvents()
        assert len(terminals) == 1
    finally:
        manager.close()
        qtbot.waitUntil(lambda: manager.assistant_runtime.state.value == "closed")


def test_walkthrough_capture_records_actual_navigation_and_scripted_confirmation(
    qtbot, test_app, monkeypatch, tmp_path
):
    test_app.init_agent()
    manager = test_app.agent_manager
    assert manager is not None
    controller = install_walkthrough_assistant(manager)

    # Deliver the typed acknowledgement on a later GUI event than the idle
    # presentation. Both normally arrive over the real controller transport.
    class DelayedTerminal(QObject):
        received = pyqtSignal(object)

    relay = DelayedTerminal()
    release_turn = controller.turn_finished.emit
    idle_before_release = []

    def queue_release(terminal):
        idle_before_release.append(
            not manager.chat_controller.is_processing
            and manager.assistant_runtime.turn_in_flight
        )
        QTimer.singleShot(0, lambda: release_turn(terminal))

    relay.received.connect(queue_release, Qt.ConnectionType.QueuedConnection)
    monkeypatch.setattr(controller, "turn_finished", relay.received)
    captured = {}

    def record_phase(name, _key, notes, **_kwargs):
        captured[name] = notes["assistant_interaction"]

    # Isolate artifact IO, not the real card, desktop, or terminal routing.
    monkeypatch.setattr(walkthrough_capture, "_capture_phase", record_phase)
    dependencies = SimpleNamespace(capture_named=lambda *_args: "card.png")
    try:
        controller.publish_runtime("ready")
        assert manager.chat_dock is not None
        manager.chat_dock.show()
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        walkthrough_capture._capture_confirmation_interactions(
            app,
            manager,
            controller,
            manager.chat_dock,
            manager.chat_panel,
            None,
            {},
            [],
            tmp_path,
            dependencies,
        )

        for name in (
            "assistant_confirmation_cancelled",
            "assistant_confirmation_confirmed",
        ):
            confirmation = captured[name]
            assert confirmation["command_name"] == "reset_preprocessing"
            assert confirmation["execution_evidence"] == "scripted_presentation_only"
            assert len(confirmation["terminal_messages"]) == 1
        assert idle_before_release == [True, True, True]
        navigation = captured["assistant_existing_ui_handoff"]
        assert navigation["request_kind"] == "correlated_panel_navigation"
        assert navigation["correlation"] == navigation["resolution_correlation"]
        assert navigation["navigation_success"] is True
        assert navigation["terminal_count"] == 1
        assert navigation["request_resolution_correlated"] is True
        assert navigation["main_window_handoff"]["active_panel"] == "Evaluation"
        assert navigation["main_window_handoff"]["active_page_visible"] is True
        assert navigation["terminal_messages"] == ["Opened Evaluation panel."]
        assert "product_copy" not in navigation
    finally:
        manager.close()
        qtbot.waitUntil(lambda: manager.assistant_runtime.state.value == "closed")


def test_runtime_semantics_traverse_agent_manager_qt_signals(qtbot) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    manager = AgentManager(window, Study())
    manager.init_ui()
    try:
        controller = install_walkthrough_assistant(manager)
        panel = manager.chat_panel
        assert panel is not None
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        window.show()
        assert manager.chat_dock is not None
        manager.chat_dock.show()
        app.processEvents()
        phases: list[dict[str, Any]] = []

        def record(phase_name: str) -> None:
            app.processEvents()
            phases.append(
                {
                    "phase": phase_name,
                    "notes": {
                        "assistant_runtime": assistant_runtime_evidence(panel),
                    },
                }
            )

        controller.publish_runtime("idle")
        record("assistant_runtime_idle")
        controller.publish_runtime("loading")
        record("assistant_runtime_loading")
        controller.publish_runtime_failure()
        record("assistant_runtime_failed")
        controller.publish_runtime("loading", activation_id=0)
        controller.publish_runtime("loading", activation_id=0)
        record("assistant_runtime_recovery_loading")
        controller.publish_runtime("ready", activation_id=0)
        record("assistant_runtime_ready")

        review = build_assistant_runtime_contract_review(phases)

        assert review["passed"] is True, review["findings"]
        recovery = review["evidence"]["recovery"]
        assert recovery["inline_state_title"] == "Retrying local assistant"
        assert recovery["setup_action_visible"] is False
        assert recovery["panel_processing"] is False
    finally:
        manager.close()
        qtbot.waitUntil(lambda: manager.assistant_runtime.state.value == "closed")


def test_walkthrough_processing_request_shows_workflow_feedback(qtbot) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    manager = AgentManager(window, Study())
    manager.init_ui()
    try:
        controller = install_walkthrough_assistant(manager)
        controller.publish_runtime("ready")
        panel = manager.chat_panel
        assert panel is not None

        drive_assistant_request(
            manager,
            ASSISTANT_PROCESSING_REQUEST,
            expect_processing=True,
        )

        assert not panel.turn_activity_widget.isHidden()
        assert panel.turn_activity_title.text() == "Preparing your request"
        assert panel.turn_activity_step.text() == (
            "Current step: Checking the current EEG workflow"
        )
        assert (
            panel.turn_activity_widget.property("assistantCancelability")
            == "cancellable"
        )
        assert panel.workflow_run_status_label.isHidden()
        assert panel.send_btn.text() == "Stop"
        qtbot.mouseClick(panel.send_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: "processing:stop" in controller.events)
        controller.complete_stop()
        qtbot.waitUntil(lambda: not manager.chat_controller.is_processing)
        assert (
            manager.chat_controller.messages[-1]["content"] == ASSISTANT_STOPPED_MESSAGE
        )
    finally:
        manager.close()
        qtbot.waitUntil(lambda: manager.assistant_runtime.state.value == "closed")


def test_capture_named_settles_layout_before_recording(qtbot, tmp_path) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(420, 760)
    widget.show()
    calls: list[str] = []

    with (
        patch(
            "scripts.validation.capture_human_like_product_walkthrough."
            "settle_widget_for_capture",
            side_effect=lambda *_args, **_kwargs: calls.append("settle"),
        ),
        patch(
            "scripts.validation.capture_human_like_product_walkthrough.capture_widget",
            side_effect=lambda *_args, **_kwargs: calls.append("capture"),
        ),
    ):
        result = capture_named(widget, tmp_path, "assistant_failed", frame_readiness={})

    assert calls == ["settle", "capture"]
    assert result.endswith(SCREENSHOT_NAMES["assistant_failed"])


def test_only_current_run_captures_supply_frame_readiness(
    qapp, qtbot, tmp_path, monkeypatch
):
    caller_window = QWidget()
    qtbot.addWidget(caller_window)
    caller_window.show()
    measured_keys = iter(("main_initial", "dataset_page", "main_initial"))
    captured_widgets = []

    def capture_one_widget(_app, output_dir, _source_dir, frame_readiness):
        widget = QLabel("Walkthrough screenshot")
        captured_widgets.append(widget)
        widget.resize(300, 100)
        widget.show()
        key = next(measured_keys)
        path = capture_named(widget, output_dir, key, frame_readiness=frame_readiness)
        # Include the startup screenshot even when only its previous file exists.
        return {
            "screenshots": {
                "main_initial": str(output_dir / SCREENSHOT_NAMES["main_initial"]),
                key: path,
            }
        }

    monkeypatch.setattr(
        walkthrough_module, "_run_walkthrough_steps", capture_one_widget
    )
    first = walkthrough_module.capture_walkthrough(qapp, tmp_path)["ui_quality_review"]
    assert first["frame_readiness_coverage"]
    assert first["screenshot_review"][0]["frame_readiness"]["stable"]

    second = walkthrough_module.capture_walkthrough(qapp, tmp_path)["ui_quality_review"]
    previous, current = second["screenshot_review"]
    assert previous["nonblank"] and previous["frame_readiness"] == {}
    assert current["frame_readiness"]["consecutive_complete_frames"] == 2
    assert not second["frame_readiness_coverage"]

    # The same filename qualifies again once this run measures its two frames.
    third = walkthrough_module.capture_walkthrough(qapp, tmp_path)["ui_quality_review"]
    assert third["frame_readiness_coverage"]
    assert caller_window.isVisible()
    assert all(not widget.isVisible() for widget in captured_widgets)

    # The caller still owns a working Qt event loop after the final capture.
    timer = QTimer()
    timer.setSingleShot(True)
    with qtbot.waitSignal(timer.timeout, timeout=500):
        timer.start(0)


def test_capture_frame_readiness_rejects_large_local_unpainted_region(tmp_path) -> None:
    screenshot = tmp_path / "partial-main-window.png"
    image = Image.new("RGB", (760, 520), "#252a30")
    ImageDraw.Draw(image).rectangle((500, 30, 759, 500), fill="#000000")
    image.save(screenshot)

    with pytest.raises(RuntimeError, match="unpainted block"):
        _assert_region_has_no_unpainted_block(
            screenshot,
            (480, 0, 760, 520),
            surface_name="Workflow sidebar",
        )


@pytest.mark.parametrize("black_tile", [False, True])
def test_capture_readiness_preserves_dark_theme_and_small_black_tile_rejection(
    tmp_path, black_tile
) -> None:
    screenshot = tmp_path / "dark-theme.png"
    image = Image.new("RGB", (192, 192), "#252a30")
    if black_tile:
        # Only 1/64 of the image is black: below the global ratio threshold.
        ImageDraw.Draw(image).rectangle((0, 0, 23, 23), fill="#000000")
    image.save(screenshot)

    expectation = (
        pytest.raises(RuntimeError, match="unpainted block")
        if black_tile
        else nullcontext()
    )
    with expectation:
        _assert_region_has_no_unpainted_block(
            screenshot, (0, 0, 192, 192), surface_name="Dark theme"
        )


def test_frame_change_uses_the_largest_channel_difference(tmp_path) -> None:
    first, second = tmp_path / "before.png", tmp_path / "after.png"
    Image.new("RGB", (3, 1)).save(first)
    image = Image.new("RGB", (3, 1))
    image.putdata([(0, 0, 18), (0, 0, 19), (19, 0, 0)])
    image.save(second)
    assert _assert_consecutive_complete_frames(
        first, second, difference_threshold=18, max_changed_pixel_ratio=1
    ) == pytest.approx(2 / 3, abs=1e-6)


def test_capture_frame_readiness_requires_stable_consecutive_frames(tmp_path) -> None:
    first = tmp_path / "frame-one.png"
    second = tmp_path / "frame-two.png"
    Image.new("RGB", (420, 650), "#27313a").save(first)
    changed = Image.new("RGB", (420, 650), "#27313a")
    ImageDraw.Draw(changed).rectangle((0, 300, 419, 649), fill="#000000")
    changed.save(second)

    with pytest.raises(RuntimeError, match="consecutive complete frames"):
        _assert_consecutive_complete_frames(first, second)


def test_docked_widget_capture_crops_composed_main_window_with_dpr(
    qtbot, tmp_path, monkeypatch
) -> None:
    # Exercise the composed QWidget-grab path on every host. A native Windows
    # screen grab would bypass the deliberately synthetic 2x-DPR pixmap below.
    monkeypatch.setattr(
        "scripts.validation.capture_human_like_product_walkthrough._use_native_window_capture",
        lambda **_kwargs: False,
    )

    class BlackBackingStoreDock(QDockWidget):
        def grab(self, rectangle: QRect | None = None) -> QPixmap:
            del rectangle
            pixmap = QPixmap(self.size())
            pixmap.fill(QColor("#000000"))
            return pixmap

    class ComposedMainWindow(QMainWindow):
        dock: QDockWidget

        def grab(self, rectangle: QRect | None = None) -> QPixmap:
            del rectangle
            dpr = 2.0
            pixmap = QPixmap(
                round(self.width() * dpr),
                round(self.height() * dpr),
            )
            pixmap.fill(QColor("#101418"))
            dock_position = self.dock.mapTo(self, QPoint(0, 0))
            painter = QPainter(pixmap)
            painter.fillRect(
                QRect(
                    round(dock_position.x() * dpr),
                    round(dock_position.y() * dpr),
                    round(self.dock.width() * dpr),
                    round(self.dock.height() * dpr),
                ),
                QColor("#2ac780"),
            )
            painter.end()
            pixmap.setDevicePixelRatio(dpr)
            return pixmap

    window = ComposedMainWindow()
    qtbot.addWidget(window)
    window.resize(640, 420)
    window.setCentralWidget(QWidget(window))
    dock = BlackBackingStoreDock("Assistant", window)
    dock.setWidget(QWidget(dock))
    dock.setMinimumWidth(180)
    window.dock = dock
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    window.show()
    qtbot.wait(0)

    direct = dock.grab()
    assert direct.toImage().pixelColor(0, 0) == QColor("#000000")

    output_path = tmp_path / "composed-dock.png"
    _grab_widget_to_path(dock, output_path)

    with Image.open(output_path) as image:
        assert image.size == (dock.width() * 2, dock.height() * 2)
        center = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
    assert center == QColor("#2ac780").getRgb()[:3]


def test_docked_widget_capture_falls_back_when_composed_grab_is_null(
    qtbot, tmp_path, monkeypatch
) -> None:
    # This fixture represents a failed QWidget grab, not a native screen grab.
    monkeypatch.setattr(
        "scripts.validation.capture_human_like_product_walkthrough._use_native_window_capture",
        lambda **_kwargs: False,
    )

    class NullComposedMainWindow(QMainWindow):
        def grab(self, rectangle: QRect | None = None) -> QPixmap:
            del rectangle
            return QPixmap()

    class FallbackDock(QDockWidget):
        def grab(self, rectangle: QRect | None = None) -> QPixmap:
            del rectangle
            pixmap = QPixmap(self.size())
            pixmap.fill(QColor("#d34dba"))
            return pixmap

    window = NullComposedMainWindow()
    qtbot.addWidget(window)
    window.resize(640, 420)
    window.setCentralWidget(QWidget(window))
    dock = FallbackDock("Assistant", window)
    dock.setWidget(QWidget(dock))
    dock.setMinimumWidth(180)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    window.show()
    qtbot.wait(0)

    output_path = tmp_path / "fallback-dock.png"
    _grab_widget_to_path(dock, output_path)

    with Image.open(output_path) as image:
        assert image.size == (dock.width(), dock.height())
        center = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
    assert center == QColor("#d34dba").getRgb()[:3]


def test_walkthrough_confirmation_publishes_a_terminal_result() -> None:
    controller = WalkthroughAssistantController()
    presentations: list[object] = []
    controller.response_presentation_ready.connect(presentations.append)

    _admit_walkthrough_turn(controller, ASSISTANT_CONFIRM_CONFIRMATION_REQUEST)
    request = controller.last_confirmation_request
    assert isinstance(request, AgentConfirmationRequest)
    controller.on_user_confirmation_resolved(
        AgentConfirmationResolution.for_request(
            request,
            status=AgentConfirmationResolutionStatus.APPROVED,
        )
    )

    assert len(presentations) == 1
    presentation = presentations[0]
    assert isinstance(presentation, AssistantResponsePresentation)
    assert presentation.text == ASSISTANT_CONFIRMED_TERMINAL_MESSAGE
    assert controller.preprocessing_reset_count == 1


def test_walkthrough_stop_publishes_a_terminal_cancellation() -> None:
    controller = WalkthroughAssistantController()
    presentations: list[object] = []
    controller.response_presentation_ready.connect(presentations.append)

    _admit_walkthrough_turn(controller, ASSISTANT_PROCESSING_REQUEST)
    controller.stop_generation()

    assert presentations == []
    assert controller.is_processing is True
    controller.complete_stop()

    assert len(presentations) == 1
    presentation = presentations[0]
    assert isinstance(presentation, AssistantResponsePresentation)
    assert presentation.text == ASSISTANT_STOPPED_MESSAGE
    assert controller.is_processing is False


def test_walkthrough_clarification_is_plain_transcript_copy() -> None:
    controller = WalkthroughAssistantController()
    presentations: list[object] = []
    controller.response_presentation_ready.connect(presentations.append)

    _admit_walkthrough_turn(controller, ASSISTANT_CLARIFICATION_REQUEST)

    assert len(presentations) == 1
    presentation = cast(AssistantResponsePresentation, presentations[0])
    assert presentation.text == ASSISTANT_WORKFLOW_CLARIFICATION_MESSAGE
    assert not hasattr(presentation, "actions")


def test_walkthrough_blocked_copy_does_not_attach_actions() -> None:
    controller = WalkthroughAssistantController()
    presentations: list[object] = []
    controller.response_presentation_ready.connect(presentations.append)

    _admit_walkthrough_turn(controller, ASSISTANT_BLOCKED_REQUEST)

    assert len(presentations) == 1
    presentation = cast(AssistantResponsePresentation, presentations[0])
    assert "Start a new session" in presentation.text
    assert not hasattr(presentation, "actions")


def test_walkthrough_confirmation_marks_preprocessing_reset_as_destructive() -> None:
    controller = WalkthroughAssistantController()
    requests: list[object] = []
    controller.confirmation_requested.connect(requests.append)

    _admit_walkthrough_turn(controller, ASSISTANT_CONFIRM_CONFIRMATION_REQUEST)

    assert len(requests) == 1
    request = requests[0]
    assert isinstance(request, AgentConfirmationRequest)
    assert request.command_name == "reset_preprocessing"
    assert request.parameter_rows == ()
    assert request.description == "Reset preprocessing to the loaded raw data."
    assert request.destructive is True


def test_walkthrough_evaluation_uses_correlated_navigation_not_workflow_handoff() -> (
    None
):
    controller = WalkthroughAssistantController()
    handoffs = []
    panel_requests = []
    controller.workflow_ui_handoff_requested.connect(handoffs.append)
    controller.panel_navigation_requested.connect(panel_requests.append)

    _admit_walkthrough_turn(controller, ASSISTANT_EXISTING_UI_REQUEST)

    assert handoffs == []
    assert len(panel_requests) == 1
    request = panel_requests[0]
    assert isinstance(request, AssistantPanelNavigationRequest)
    assert request.target is AssistantPanelTarget.EVALUATION
    assert request.correlation == controller._active_turn
    assert request.correlation is not None
    assert controller.is_processing


@pytest.mark.parametrize("success", [True, False])
def test_walkthrough_navigation_accepts_one_current_terminal_only(success):
    controller = WalkthroughAssistantController()
    presentations = []
    terminals = []
    controller.response_presentation_ready.connect(presentations.append)
    controller.turn_finished.connect(terminals.append)
    _admit_walkthrough_turn(controller, ASSISTANT_EXISTING_UI_REQUEST)
    request = controller.last_panel_navigation
    assert request is not None and request.correlation is not None
    stale = AssistantPanelNavigationRequest(
        AssistantPanelTarget.EVALUATION,
        correlation=AssistantTurnCorrelation(
            generation=request.correlation.generation,
            turn_id=request.correlation.turn_id + 1,
        ),
    )
    controller.on_panel_navigation_resolved(stale, success)
    assert presentations == []
    assert terminals == []
    assert controller.is_processing

    controller.on_panel_navigation_resolved(request, success)
    controller.on_panel_navigation_resolved(request, success)

    assert len(presentations) == len(terminals) == 1
    assert presentations[0].text == (
        "Opened Evaluation panel."
        if success
        else "The Evaluation view could not be opened."
    )
    assert terminals[0].correlation == request.correlation
    assert terminals[0].outcome == (
        "completed" if success else "panel_navigation_failed"
    )
    assert controller.last_navigation_resolution == (request, success)
    assert controller.navigation_terminal_count == 1
    assert not controller.is_processing


def test_walkthrough_handoff_does_not_restore_legacy_callback_surface() -> None:
    controller = WalkthroughAssistantController()

    for callback_name in (
        "on_user_deferred_to_ui",
        "on_user_completed_in_ui",
        "on_user_cancelled_in_ui",
        "on_existing_ui_unavailable",
    ):
        assert not hasattr(controller, callback_name)


def test_data_import_visual_evidence_requires_distinct_expected_steps(tmp_path) -> None:
    expected = {
        "data_source_selection": "Choose EEG Data",
        "data_interpretation_scan_result": "Load Labels",
        "data_interpretation_preview": "Review Metadata",
        "data_interpretation_confirm_metadata_labels": "Match Labels",
        "data_interpretation_review_and_import": "Review and Import",
    }
    phases = []
    for index, (phase, active_step) in enumerate(expected.items()):
        screenshot = tmp_path / f"step-{index}.png"
        screenshot.write_bytes(f"distinct-{index}".encode())
        phases.append(
            {
                "phase": phase,
                "screenshot": str(screenshot),
                "notes": {"active_step": active_step},
            }
        )

    assert _data_import_visual_evidence_failures(phases) == []


def test_data_import_visual_evidence_rejects_duplicate_or_wrong_step(tmp_path) -> None:
    preview = tmp_path / "preview.png"
    review = tmp_path / "review.png"
    preview.write_bytes(b"same-image")
    review.write_bytes(b"same-image")
    phases = [
        {
            "phase": "data_source_selection",
            "screenshot": str(preview),
            "notes": {"active_step": "Choose EEG Data"},
        },
        {
            "phase": "data_interpretation_review_and_import",
            "screenshot": str(review),
            "notes": {"active_step": "Match Labels"},
        },
    ]

    failures = _data_import_visual_evidence_failures(phases)

    assert any("expected Review and Import" in failure for failure in failures)
    assert "Data Import walkthrough step screenshots are duplicated" in failures


def test_step_navigation_pixel_guard_rejects_unpainted_label(qtbot, tmp_path) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    full_titles = (
        "Choose EEG Data",
        "Load Labels",
        "Review Metadata",
        "Match Labels",
        "Review and Import",
    )
    labels: list[QLabel] = []
    label_left = 10
    for index, title in enumerate(full_titles, start=1):
        label = QLabel(f"{index}. {title}", widget)
        label_width = label.fontMetrics().horizontalAdvance(label.text()) + 20
        label.setGeometry(label_left, 8, label_width, 34)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        labels.append(label)
        label_left += label_width + 10
    widget.resize(max(label_left + 220, 1160), 110)
    cancel = QPushButton("Cancel", widget)
    cancel.setGeometry(10, 60, 90, 34)
    next_button = QPushButton("Next: Load Labels", widget)
    next_button.setObjectName("DataImportNextButton")
    primary_left = widget.width() - 220
    next_button.setGeometry(primary_left, 60, 200, 34)
    apply_button = QPushButton("Confirm and Import", widget)
    apply_button.setObjectName("DataImportConfirmButton")
    apply_button.setGeometry(primary_left, 60, 200, 34)
    apply_button.hide()
    title = QLabel("Choose EEG Data", widget)
    title.setObjectName("DataImportPanelTitle")
    title.setGeometry(300, 44, 150, 24)
    state = cast(Any, widget)
    state.step_labels = labels
    state.cancel_button = cancel
    state.next_button = next_button
    state.apply_button = apply_button
    widget.show()
    qtbot.wait(20)

    empty = tmp_path / "empty.png"
    Image.new("RGB", (widget.width(), widget.height()), "#1e1e1e").save(empty)
    with pytest.raises(RuntimeError, match="not fully rendered"):
        _assert_step_navigation_rendered(widget, empty)

    painted = tmp_path / "painted.png"
    image = Image.new("RGB", (widget.width(), widget.height()), "#1e1e1e")
    first = labels[0].geometry()
    ImageDraw.Draw(image).rectangle(
        (first.left(), first.top(), first.right(), first.bottom()),
        fill="#23303a",
    )
    image.save(painted)
    with pytest.raises(RuntimeError, match="not fully rendered"):
        _assert_step_navigation_rendered(widget, painted)

    styled_blank = tmp_path / "styled-blank.png"
    image = Image.new("RGB", (widget.width(), widget.height()), "#1e1e1e")
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (first.left(), first.top(), first.right(), first.bottom()),
        fill="#23303a",
        outline="#5b7db1",
        width=1,
    )
    image.save(styled_blank)
    with pytest.raises(RuntimeError, match="not fully rendered"):
        _assert_step_navigation_rendered(widget, styled_blank)

    text_painted = tmp_path / "text-painted.png"
    assert widget.grab().save(str(text_painted))
    _assert_step_navigation_rendered(widget, text_painted)


@pytest.mark.parametrize("missing", ["step", "title", "cancel", "primary"])
def test_step_navigation_contract_rejects_missing_expected_controls(
    qtbot,
    tmp_path,
    missing: str,
) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(980, 110)
    labels = [
        QLabel(f"{index}. {title}", widget)
        for index, title in enumerate(
            (
                "Choose EEG Data",
                "Load Labels",
                "Review Metadata",
                "Match Labels",
                "Review and Import",
            ),
            start=1,
        )
    ]
    for index, label in enumerate(labels):
        label.setGeometry(10 + index * 190, 8, 180, 34)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    cancel = QPushButton("Cancel", widget)
    cancel.setGeometry(10, 60, 90, 34)
    primary = QPushButton("Next: Load Labels", widget)
    primary.setObjectName("DataImportNextButton")
    primary.setGeometry(770, 60, 190, 34)
    hidden_apply = QPushButton("Confirm and Import", widget)
    hidden_apply.setObjectName("DataImportConfirmButton")
    hidden_apply.hide()
    title = QLabel("Choose EEG Data", widget)
    title.setObjectName("DataImportPanelTitle")
    title.setGeometry(300, 44, 150, 24)
    state = cast(Any, widget)
    state.step_labels = labels[:-1] if missing == "step" else labels
    state.cancel_button = cancel
    state.next_button = primary
    state.apply_button = hidden_apply
    widget.show()
    qtbot.wait(20)
    if missing == "title":
        title.hide()
    elif missing == "cancel":
        cancel.hide()
    elif missing == "primary":
        primary.hide()
    screenshot = tmp_path / f"missing-{missing}.png"
    assert widget.grab().save(str(screenshot))

    with pytest.raises(RuntimeError):
        _assert_step_navigation_rendered(widget, screenshot)


def test_import_review_rejects_missing_step_navigation_owner(qtbot, tmp_path) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.setObjectName("DataImportWizardDialog")
    widget.resize(400, 200)
    widget.show()
    screenshot = tmp_path / "missing-import-navigation.png"
    assert widget.grab().save(str(screenshot))

    with pytest.raises(RuntimeError, match="step navigation owner"):
        _assert_step_navigation_rendered(widget, screenshot)


def test_main_navigation_guard_uses_text_span_not_whole_button_area(
    qtbot, tmp_path
) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(560, 70)
    buttons: list[QPushButton] = []
    for index, text in enumerate(
        ("Dataset", "Preprocess", "Training", "Evaluation", "Visualization")
    ):
        button = QPushButton(text, widget)
        button.setObjectName("NavButton")
        button.setGeometry(index * 105, 8, 105, 48)
        button.setStyleSheet(
            "background: #2d2d2d; color: #d0d0d0; border: none; font-weight: bold;"
        )
        buttons.append(button)
    cast(Any, widget).nav_btns = buttons
    widget.show()
    qtbot.wait(20)

    complete = tmp_path / "complete-navigation.png"
    assert widget.grab().save(str(complete))
    _assert_main_navigation_rendered(widget, complete)

    partial = tmp_path / "partial-navigation.png"
    image = Image.open(complete).convert("RGB")
    target = buttons[1]
    metrics = target.fontMetrics()
    expected_width = metrics.horizontalAdvance(target.text())
    expected_height = metrics.height()
    left = target.x() + (target.width() - expected_width) // 2 - 3
    top = target.y() + (target.height() - expected_height) // 2 - 3
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (left, top, left + expected_width + 6, top + expected_height + 6),
        fill="#2d2d2d",
    )
    draw.rectangle((left, top + 3, left + 5, top + expected_height), fill="#d0d0d0")
    image.save(partial)

    with pytest.raises(RuntimeError, match="text width painted"):
        _assert_main_navigation_rendered(widget, partial)


@pytest.mark.parametrize(
    "alignment",
    [
        Qt.AlignmentFlag.AlignLeft,
        Qt.AlignmentFlag.AlignHCenter,
        Qt.AlignmentFlag.AlignRight,
    ],
    ids=["left", "center", "right"],
)
def test_text_paint_guard_honors_label_alignment_and_contents_margins(
    qtbot,
    tmp_path,
    alignment: Qt.AlignmentFlag,
) -> None:
    root = QWidget()
    qtbot.addWidget(root)
    root.setStyleSheet("background: #202020;")
    label = QLabel("Interpretation summary is ready for review.", root)
    label.setContentsMargins(32, 4, 24, 4)
    label_width = label.fontMetrics().horizontalAdvance(label.text()) + 56 + 16
    label.setGeometry(30, 30, label_width, 44)
    root.resize(label_width + 60, 120)
    label.setAlignment(alignment | Qt.AlignmentFlag.AlignVCenter)
    label.setStyleSheet("color: #f2f2f2; background: #303030;")
    root.show()
    qtbot.wait(20)

    screenshot = tmp_path / f"aligned-{alignment.name}.png"
    assert root.grab().save(str(screenshot))

    walkthrough_module._assert_text_controls_rendered(
        root,
        screenshot,
        [label],
        surface_name="Aligned interpretation summary",
    )


def test_unwrapped_label_probe_uses_widget_logical_font_metrics(
    qtbot,
    monkeypatch,
) -> None:
    label = QLabel("Interpretation summary is ready for review.")
    qtbot.addWidget(label)
    label.setContentsMargins(32, 4, 24, 4)
    label.resize(label.fontMetrics().horizontalAdvance(label.text()) + 56 + 16, 44)
    label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def reject_device_independent_layout(*_args, **_kwargs):
        raise AssertionError("unwrapped labels must use the widget's logical metrics")

    monkeypatch.setattr(
        walkthrough_module, "QTextLayout", reject_device_independent_layout
    )

    probes = walkthrough_module._label_text_line_probes(
        label,
        label.text(),
        surface_name="Aligned interpretation summary",
    )

    assert len(probes) == 1
    _probe, expected_width = probes[0]
    assert expected_width == label.fontMetrics().horizontalAdvance(label.text())


def test_text_paint_guard_honors_word_wrap_and_rejects_real_label_clipping(
    qtbot,
    tmp_path,
) -> None:
    root = QWidget()
    qtbot.addWidget(root)
    root.resize(460, 230)
    root.setStyleSheet("background: #202020;")
    wrapped = QLabel(
        "Interpretation summary remains visible across wrapped evidence lines.",
        root,
    )
    wrapped.setGeometry(20, 20, 410, 100)
    wrapped.setContentsMargins(28, 8, 20, 8)
    wrapped.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
    wrapped.setWordWrap(True)
    wrapped.setStyleSheet("color: #f2f2f2; background: #303030;")
    clipped = QLabel("This interpretation summary is genuinely clipped.", root)
    clipped.setGeometry(20, 145, 140, 32)
    clipped.setContentsMargins(12, 2, 12, 2)
    clipped.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    clipped.setStyleSheet("color: #f2f2f2; background: #303030;")
    root.show()
    qtbot.wait(20)

    screenshot = tmp_path / "word-wrap-and-clipped.png"
    assert root.grab().save(str(screenshot))
    walkthrough_module._assert_text_controls_rendered(
        root,
        screenshot,
        [wrapped],
        surface_name="Wrapped interpretation summary",
    )

    with pytest.raises(RuntimeError, match=r"clipped|text width painted"):
        walkthrough_module._assert_text_controls_rendered(
            root,
            screenshot,
            [clipped],
            surface_name="Clipped interpretation summary",
        )


@pytest.mark.usefixtures("capture_cli_style")
def test_text_paint_guard_validates_icon_only_controls_by_icon_and_accessible_name(
    qtbot,
    tmp_path,
) -> None:
    root = QWidget()
    qtbot.addWidget(root)
    root.resize(100, 80)
    root.setStyleSheet("background: #202020;")
    button = QToolButton(root)
    button.setObjectName("AssistantSendButton")
    button.setText("Send")
    button.setAccessibleName("Send")
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
    style = root.style()
    assert style is not None
    button.setIcon(style.standardIcon(QStyle.StandardPixmap.SP_ArrowForward))
    button.setGeometry(30, 20, 38, 38)
    root.show()
    qtbot.wait(20)
    screenshot = tmp_path / "icon-only-control.png"
    assert root.grab().save(str(screenshot))

    walkthrough_module._assert_text_controls_rendered(
        root,
        screenshot,
        [button],
        surface_name="Assistant primary action",
    )

    button.setIcon(QIcon())
    with pytest.raises(RuntimeError, match="not perceivable"):
        walkthrough_module._assert_text_controls_rendered(
            root,
            screenshot,
            [button],
            surface_name="Assistant primary action",
        )

    transparent = QPixmap(18, 18)
    transparent.fill(Qt.GlobalColor.transparent)
    button.setIcon(QIcon(transparent))
    qtbot.wait(20)
    transparent_screenshot = tmp_path / "transparent-icon-only-control.png"
    assert root.grab().save(str(transparent_screenshot))
    with pytest.raises(RuntimeError, match="not visibly painted"):
        walkthrough_module._assert_text_controls_rendered(
            root,
            transparent_screenshot,
            [button],
            surface_name="Assistant primary action",
        )


def test_main_window_rejects_missing_navigation_owner(qtbot, tmp_path) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    window.resize(400, 200)
    window.show()
    screenshot = tmp_path / "missing-main-navigation.png"
    assert window.grab().save(str(screenshot))

    with pytest.raises(RuntimeError, match="missing navigation"):
        _assert_main_navigation_rendered(window, screenshot)


def test_workflow_sidebar_guard_requires_visible_painted_action(
    qtbot, tmp_path
) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(420, 260)
    sidebar = QWidget(widget)
    sidebar.setObjectName("RightPanel")
    sidebar.setGeometry(150, 10, 250, 230)
    layout = QVBoxLayout(sidebar)
    action = QPushButton("Import Data", sidebar)
    action.setStyleSheet(
        "background: #3a3a3a; color: #d8d8d8; border: none; "
        "padding-left: 12px; text-align: left;"
    )
    layout.addWidget(action)
    layout.addStretch()
    widget.show()
    qtbot.wait(20)

    complete = tmp_path / "sidebar-complete.png"
    assert widget.grab().save(str(complete))
    _assert_right_panels_rendered(widget, complete)

    blank = tmp_path / "sidebar-blank.png"
    Image.new("RGB", (420, 260), "#1e1e1e").save(blank)
    with pytest.raises(RuntimeError, match="does not match"):
        _assert_right_panels_rendered(widget, blank)

    action.hide()
    with pytest.raises(RuntimeError, match="no visible action"):
        _assert_right_panels_rendered(widget, complete)


def test_right_panel_guard_accepts_declared_read_only_information(
    qtbot,
    tmp_path,
) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(420, 260)
    sidebar = QWidget(widget)
    sidebar.setObjectName("RightPanel")
    sidebar.setGeometry(150, 10, 250, 230)
    layout = QVBoxLayout(sidebar)
    layout.addWidget(QLabel("Aggregate Information", sidebar))
    layout.addWidget(QLabel("Total Files    3", sidebar))
    layout.addStretch()
    widget.show()
    qtbot.wait(20)

    screenshot = tmp_path / "read-only-right-panel.png"
    assert widget.grab().save(str(screenshot))

    _assert_right_panels_rendered(widget, screenshot)


def test_right_panel_guard_accepts_compact_main_window_layout(
    qtbot,
    tmp_path,
) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    window.resize(760, 520)
    central = QWidget(window)
    window.setCentralWidget(central)
    compact_navigation = QComboBox(central)
    compact_navigation.addItems(["Dataset", "Evaluation"])
    compact_navigation.setGeometry(10, 10, 170, 32)
    window_state = cast(Any, window)
    window_state.nav_btns = [QPushButton("Dataset", central)]
    window_state.stack = object()
    window_state.compact_nav_combo = compact_navigation
    window.show()
    qtbot.wait(20)

    screenshot = tmp_path / "compact-main-window.png"
    assert window.grab().save(str(screenshot))

    _assert_right_panels_rendered(window, screenshot)


@pytest.mark.usefixtures("capture_cli_style")
def test_assistant_loading_guard_requires_composer_and_send_to_be_painted(
    qtbot,
    tmp_path,
) -> None:
    from XBrainLab.ui.chat.panel import ChatPanel

    panel = ChatPanel()
    qtbot.addWidget(panel)
    panel.set_runtime_state("ready")
    panel.resize(440, 680)
    panel.show()
    qtbot.wait(20)

    complete = tmp_path / SCREENSHOT_NAMES["assistant_empty"]
    assert panel.grab().save(str(complete))
    _assert_assistant_dock_rendered(panel, complete)

    blank = tmp_path / "assistant-loading-controls-blank.png"
    Image.new("RGB", (panel.width(), panel.height()), "#1e1e1e").save(blank)
    with pytest.raises(
        RuntimeError,
        match=r"foreground coverage|text width painted",
    ):
        _assert_assistant_dock_rendered(panel, blank)

    panel.input_field.hide()
    with pytest.raises(RuntimeError, match="visible composer input"):
        _assert_assistant_dock_rendered(panel, complete)

    panel.input_field.show()
    panel.suggestion_prompt_buttons[0].setAccessibleName("stale action")
    with pytest.raises(RuntimeError, match="current action copy"):
        _assert_assistant_dock_rendered(panel, complete)


@pytest.mark.usefixtures("capture_cli_style")
def test_assistant_processing_guard_rejects_send_for_non_cancelable_work(
    qtbot,
    tmp_path,
) -> None:
    root = QWidget()
    qtbot.addWidget(root)
    root.resize(420, 180)
    panel = QWidget(root)
    panel.setObjectName("AssistantPanel")
    panel.setGeometry(0, 0, 420, 180)
    input_field = QLineEdit(panel)
    input_field.setGeometry(10, 70, 290, 40)
    send = QPushButton("Send", panel)
    send.setGeometry(310, 120, 90, 34)
    panel_state = cast(Any, panel)
    panel_state.input_field = input_field
    panel_state.send_btn = send
    panel_state.is_processing = True
    root.show()
    qtbot.wait(20)
    screenshot = tmp_path / "assistant-processing-stale-send.png"
    assert root.grab().save(str(screenshot))

    with pytest.raises(RuntimeError, match="expected Working"):
        _assert_assistant_dock_rendered(root, screenshot)


def test_assistant_processing_guard_accepts_typed_waiting_action(
    qtbot,
    tmp_path,
) -> None:
    root = QWidget()
    qtbot.addWidget(root)
    root.resize(420, 180)
    panel = QWidget(root)
    panel.setObjectName("AssistantPanel")
    panel.setGeometry(0, 0, 420, 180)
    input_field = QLineEdit(panel)
    input_field.setGeometry(10, 70, 290, 40)
    activity = QLabel("Waiting for your decision", panel)
    activity.setGeometry(10, 10, 260, 40)
    send = QPushButton("Waiting", panel)
    send.setGeometry(310, 120, 90, 34)
    panel_state = cast(Any, panel)
    panel_state.input_field = input_field
    panel_state.send_btn = send
    panel_state.turn_activity_widget = activity
    panel_state.is_processing = True
    panel_state._turn_presentation = ChatTurnPresentation(
        phase=ChatTurnPresentationPhase.WAITING,
        primary_status="Waiting for your decision",
        step="Use the open confirmation to continue or cancel",
        cancelability=ChatTurnCancelability.NOT_CANCELLABLE,
        cancelability_text="Use the open confirmation to continue or cancel.",
    )
    root.show()
    qtbot.wait(20)
    screenshot = tmp_path / "assistant-processing-waiting.png"
    assert root.grab().save(str(screenshot))

    _assert_assistant_dock_rendered(root, screenshot)


@pytest.mark.usefixtures("capture_cli_style")
def test_assistant_empty_capture_requires_visible_suggestions(
    qtbot,
    tmp_path,
) -> None:
    dock = QDockWidget()
    qtbot.addWidget(dock)
    panel = QWidget(dock)
    panel.setObjectName("AssistantPanel")
    layout = QVBoxLayout(panel)
    input_field = QLineEdit(panel)
    send = QPushButton("Send", panel)
    for control in (input_field, send):
        layout.addWidget(control)
    state = cast(Any, panel)
    state.input_field = input_field
    state.send_btn = send
    state.is_processing = False
    dock.setWidget(panel)
    dock.resize(420, 240)
    dock.show()
    screenshot = tmp_path / SCREENSHOT_NAMES["assistant_empty"]
    assert dock.grab().save(str(screenshot))

    with pytest.raises(RuntimeError, match="visible suggestion cards"):
        _assert_assistant_dock_rendered(dock, screenshot)


def test_publishing_preserves_references_to_a_sibling_capture(tmp_path):
    staging = tmp_path / "run"
    destination = tmp_path / "current"
    sibling = str(tmp_path / "run-original" / "source.fif")
    result = walkthrough_module._relocate_artifact_payload(
        {"directory": str(staging), "paths": [str(staging / "frame.png"), sibling]},
        staging,
        destination,
    )
    assert result == {
        "directory": str(destination),
        "paths": [str(destination / "frame.png"), sibling],
    }


def test_failed_artifact_run_does_not_mix_with_latest_success(
    tmp_path,
    source_identity_snapshot: Mapping[str, Any],
) -> None:
    latest = tmp_path / "walkthrough"
    latest.mkdir()
    (latest / "old.png").write_bytes(b"old-screenshot")
    (latest / "human-like-walkthrough.md").write_text("old report", encoding="utf-8")
    staging = tmp_path / ".walkthrough-staging-run-failed"
    staging.mkdir()
    new_image = staging / "new.png"
    new_image.write_bytes(b"new-screenshot")
    payload = {
        "status": "failed",
        "screenshots": {"new": str(new_image)},
        "phases": [],
        "pass_fail_summary": {"passed": False},
    }

    published = publish_artifact_run(
        staging_dir=staging,
        output_dir=latest,
        payload=payload,
        run_id="run-failed",
        source_identity_at_start=source_identity_snapshot,
        source_identity_at_completion=source_identity_snapshot,
    )

    assert published == tmp_path / "walkthrough-runs" / "run-failed"
    assert (latest / "old.png").read_bytes() == b"old-screenshot"
    assert (latest / "human-like-walkthrough.md").read_text(encoding="utf-8") == (
        "old report"
    )
    assert (published / "new.png").read_bytes() == b"new-screenshot"
    assert not (published / "old.png").exists()
    assert payload["screenshots"]["new"] == str(published / "new.png")
    assert payload["artifact_run"]["screenshot_sha256"]["new"]


def test_required_command_payload_reads_serializable_diagnostics() -> None:
    result = SimpleNamespace(
        success=True,
        command_name="scan_source",
        message="Scan ready.",
        error_type=SimpleNamespace(value="none"),
        diagnostics={
            "payload_type": "scan_result",
            "scan_result": {"scan_id": "scan:1", "eeg_files": ["a.fif"]},
        },
    )

    payload = _required_command_payload(
        result,
        expected_payload_type="scan_result",
        required_fields=("scan_result",),
    )

    assert payload["scan_result"]["scan_id"] == "scan:1"


def test_required_command_payload_rejects_runtime_only_legacy_payload() -> None:
    result = SimpleNamespace(
        success=True,
        command_name="scan_source",
        message="Scan ready.",
        error_type=SimpleNamespace(value="none"),
        diagnostics={"payload_type": "scan_result"},
        runtime={"scan_result": {"scan_id": "scan:1", "eeg_files": ["a.fif"]}},
    )

    with pytest.raises(
        RuntimeError,
        match=r"missing required field\(s\): scan_result",
    ):
        _required_command_payload(
            result,
            expected_payload_type="scan_result",
            required_fields=("scan_result",),
        )


def test_required_command_payload_reports_contract_mismatch_without_key_error() -> None:
    result = SimpleNamespace(
        success=True,
        command_name="scan_source",
        message="Scan ready.",
        error_type=SimpleNamespace(value="none"),
        diagnostics={"payload_type": "state_snapshot"},
        runtime={},
    )

    with pytest.raises(
        RuntimeError,
        match=r"scan_source.*expected payload_type 'scan_result'.*state_snapshot",
    ):
        _required_command_payload(
            result,
            expected_payload_type="scan_result",
            required_fields=("scan_result",),
        )


def test_main_returns_nonzero_when_walkthrough_artifact_fails(
    monkeypatch,
    tmp_path,
    source_identity_snapshot: Mapping[str, Any],
) -> None:
    class FakeApplication:
        def setStyle(self, _style: str) -> None:
            return None

    failed_payload = {
        "status": "failed",
        "failure_reason": "walkthrough failed",
        "screenshots": {},
        "phases": [],
        "pass_fail_summary": {"passed": False},
    }
    output_dir = tmp_path / "walkthrough-runs" / "current"
    monkeypatch.setattr(
        walkthrough_module, "QApplication", lambda _argv: FakeApplication()
    )
    monkeypatch.setattr(
        walkthrough_module,
        "capture_walkthrough",
        lambda _app, _staging: failed_payload,
    )
    monkeypatch.setattr(
        walkthrough_module,
        "publish_artifact_run",
        lambda **_kwargs: output_dir,
    )
    monkeypatch.setattr(
        walkthrough_module,
        "collect_source_identity",
        lambda *_args, **_kwargs: source_identity_snapshot,
    )
    monkeypatch.setattr(
        walkthrough_module.sys,
        "argv",
        ["capture_human_like_product_walkthrough.py", "--output-dir", str(output_dir)],
    )

    assert walkthrough_module.main() == 1


def test_failed_markdown_surfaces_manifest_fingerprint_and_dirty_evidence() -> None:
    payload = {
        "status": "failed",
        "failure_reason": "scan contract failed",
        "claim_boundary": claim_boundary(),
        "artifact_run": {
            "run_id": "run-failed",
            "generated_at_utc": "2026-07-16T00:00:00+00:00",
            "source_identity": {
                "commit_sha": "abc123",
                "dirty": True,
                "source_digest": "source-sha256",
            },
            "screenshot_sha256": {},
        },
        "phases": [],
        "screenshots": {},
        "pass_fail_summary": {"passed": False},
    }

    rendered = render_markdown(payload)

    assert "working tree dirty: `True`" in rendered
    assert "source fingerprint: `source-sha256`" in rendered


def test_default_artifact_entry_uses_dev_artifact_namespace() -> None:
    assert (
        walkthrough_module.ROOT / "build" / "dev-artifacts" / "human-like-product"
    ) == DEFAULT_OUTPUT_DIR


def test_failed_current_artifact_run_is_saved_beside_current(
    tmp_path,
    source_identity_snapshot: Mapping[str, Any],
) -> None:
    latest = tmp_path / "human-like-walkthrough-runs" / "current"
    latest.mkdir(parents=True)
    (latest / "old.png").write_bytes(b"old-screenshot")
    staging = tmp_path / ".walkthrough-staging-run-failed"
    staging.mkdir()
    new_image = staging / "new.png"
    new_image.write_bytes(b"new-screenshot")
    payload = {
        "status": "failed",
        "screenshots": {"new": str(new_image)},
        "phases": [],
        "pass_fail_summary": {"passed": False},
    }

    published = publish_artifact_run(
        staging_dir=staging,
        output_dir=latest,
        payload=payload,
        run_id="run-failed",
        source_identity_at_start=source_identity_snapshot,
        source_identity_at_completion=source_identity_snapshot,
    )

    assert published == latest.parent / "run-failed"
    assert (latest / "old.png").read_bytes() == b"old-screenshot"
    assert (published / "new.png").read_bytes() == b"new-screenshot"


def test_publication_keeps_nested_training_artifacts(
    tmp_path, source_identity_snapshot: Mapping[str, Any]
) -> None:
    with tempfile.TemporaryDirectory(dir=publication_io_path(tmp_path)) as directory:
        root = tmp_path / Path(directory).name
        staging = root / "staging"
        # Real training output contains one directory per subject, model and repeat.
        relative = Path(*(["recording" * 7] * 4), "Repeat-0", "eval-training.npz")
        data = publication_io_path(staging / relative)
        data.parent.mkdir(parents=True)
        data.write_bytes(b"training-result")
        published = publish_artifact_run(
            staging_dir=staging,
            output_dir=root / "current",
            run_id="deep-training",
            payload={"status": "failed", "screenshots": {}, "phases": []},
            source_identity_at_start=source_identity_snapshot,
            source_identity_at_completion=source_identity_snapshot,
        )
        assert (
            publication_io_path(published / relative).read_bytes() == b"training-result"
        )
        assert not staging.exists()


def test_self_reported_success_cannot_replace_verified_latest(
    tmp_path,
    source_identity_snapshot: Mapping[str, Any],
) -> None:
    latest = tmp_path / "walkthrough"
    latest.mkdir()
    (latest / "stale.png").write_bytes(b"stale")
    staging = tmp_path / ".walkthrough-staging-run-passed"
    staging.mkdir()
    current = staging / "current.png"
    current.write_bytes(b"current")
    payload = {
        "status": "passed",
        "screenshots": {"current": str(current)},
        "phases": [],
        "pass_fail_summary": {"passed": True, "failed_checks": []},
    }

    published = publish_artifact_run(
        staging_dir=staging,
        output_dir=latest,
        payload=payload,
        run_id="run-passed",
        source_identity_at_start=source_identity_snapshot,
        source_identity_at_completion=source_identity_snapshot,
    )

    assert published != latest
    assert (latest / "stale.png").read_bytes() == b"stale"
    assert (published / "current.png").read_bytes() == b"current"
    assert payload["artifact_run"]["status"] == payload["status"] == "failed"
    assert "phase sequence" in payload["failure_reason"]


@pytest.mark.parametrize("status", ["passed", "failed"])
def test_artifact_publication_does_not_rename_live_staging_directory(
    monkeypatch,
    tmp_path,
    status,
    source_identity_snapshot: Mapping[str, Any],
) -> None:
    output_dir = tmp_path / "walkthrough"
    staging = tmp_path / f".walkthrough-staging-{status}"
    staging.mkdir()
    screenshot = staging / "screen.png"
    screenshot.write_bytes(b"screen")
    payload = {
        "status": status,
        "screenshots": {"screen": str(screenshot)},
        "phases": [],
        "pass_fail_summary": {"passed": status == "passed"},
    }
    original_replace = Path.replace

    def reject_live_staging_rename(path: Path, target: Path) -> Path:
        if path == staging:
            raise PermissionError("live staging directory is still open")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", reject_live_staging_rename)

    published = publish_artifact_run(
        staging_dir=staging,
        output_dir=output_dir,
        payload=payload,
        run_id=f"run-{status}",
        source_identity_at_start=source_identity_snapshot,
        source_identity_at_completion=source_identity_snapshot,
    )

    assert published.is_dir()
    assert (published / "screen.png").read_bytes() == b"screen"
    assert not staging.exists()


def test_settle_window_geometry_reapplies_target_after_startup_timer(qtbot) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(QSize(420, 360))
    widget.show()
    QTimer.singleShot(0, lambda: widget.resize(QSize(640, 480)))

    target = QSize(900, 760)
    settle_window_geometry_for_capture(
        app,
        widget,
        target,
        recovery_wait_ms=20,
    )

    assert widget.size() == target


def test_forbidden_visible_text_flags_raw_tool_syntax() -> None:
    offenders = forbidden_visible_text(
        [
            "The dataset is ready.",
            '{"tool_name": "scan_source"}',
            "Traceback:",
            "configure_training is blocked.",
            "legacy load_data fallback",
            "Recipe trace saved scan:scan-1",
            "Saved choices:metadata_overrides",
        ],
    )

    assert '{"tool_name": "scan_source"}' in offenders
    assert "Traceback:" in offenders
    assert "configure_training is blocked." in offenders
    assert "legacy load_data fallback" in offenders
    assert "Recipe trace saved scan:scan-1" in offenders
    assert "Saved choices:metadata_overrides" in offenders


def test_visible_text_snapshot_includes_chat_bubble_text(qtbot) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    layout = QVBoxLayout(widget)
    bubble_text = QTextBrowser()
    bubble_text.setMarkdown(
        "Choose a file, folder, BIDS root, or saved recipe before I can scan it."
    )
    layout.addWidget(bubble_text)
    widget.show()

    texts = visible_text_snapshot(widget)

    assert (
        "Choose a file, folder, BIDS root, or saved recipe before I can scan it."
        in texts
    )


def test_build_pass_fail_summary_requires_all_phases() -> None:
    phases = [
        {
            "phase": REQUIRED_PHASES[0],
            "visible_text": [],
        }
    ]

    summary = build_pass_fail_summary(
        phases, {}, build_ui_quality_review(phases, {}, {})
    )

    assert summary["passed"] is False
    assert "missing phase" in "; ".join(summary["failed_checks"])


def test_workflow_contract_rejects_failed_happy_path_command() -> None:
    phases = [
        {
            "phase": "epoch_creation",
            "workflow_state": {
                "epoch": {"exists": False},
                "dataset": {"available": False},
            },
            "notes": {
                "epoch": {
                    "command": "create_epoch",
                    "ok": False,
                    "error_type": "precondition",
                },
                "dataset": {
                    "command": "configure_dataset_split",
                    "ok": False,
                    "error_type": "precondition",
                },
            },
        },
    ]

    failures = build_workflow_contract_failures(phases)

    assert "epoch_creation command create_epoch did not succeed" in failures
    assert "epoch_creation did not produce epochs" in failures


def test_workflow_contract_requires_reapply_after_recipe_reload() -> None:
    phases = [
        {
            "phase": "data_interpretation_reapply_recipe",
            "workflow_state": {},
            "notes": {
                "reapply": {"command": "apply_interpretation", "ok": False},
            },
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert (
        "data_interpretation_reapply_recipe command apply_interpretation did not succeed"
        in failures
    )


@pytest.mark.parametrize(
    "fresh_session",
    [
        None,
        {
            "raw_loaded": True,
            "preprocessed_available": False,
            "epoch_exists": False,
            "dataset_available": False,
            "has_applied_interpretation": False,
            "has_recipe": False,
        },
        {
            "raw_loaded": False,
            "preprocessed_available": False,
            "epoch_exists": False,
            "dataset_available": False,
            "has_applied_interpretation": True,
            "has_recipe": False,
        },
    ],
)
def test_workflow_contract_rejects_recipe_replay_without_a_cleared_session_boundary(
    fresh_session: dict[str, bool] | None,
) -> None:
    notes: dict[str, Any] = {
        "session_reset": {"command": "new_session", "ok": True},
        "reload": {"command": "reload_interpretation_recipe", "ok": True},
        "validation": {"command": "validate_interpretation", "ok": True},
        "reapply": {"command": "apply_interpretation", "ok": True},
    }
    if fresh_session is not None:
        notes["fresh_session"] = fresh_session
    phases = [
        {
            "phase": "data_interpretation_reload_recipe",
            "workflow_state": {},
            "notes": notes,
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert any("fresh session" in failure for failure in failures)


def test_workflow_contract_accepts_recipe_replay_with_a_cleared_session_boundary() -> (
    None
):
    phases = [
        {
            "phase": "data_interpretation_reload_recipe",
            "workflow_state": {},
            "notes": {
                "session_reset": {"command": "new_session", "ok": True},
                "fresh_session": {
                    "raw_loaded": False,
                    "preprocessed_available": False,
                    "epoch_exists": False,
                    "dataset_available": False,
                    "has_applied_interpretation": False,
                    "has_recipe": False,
                },
                "reload": {"command": "reload_interpretation_recipe", "ok": True},
                "validation": {"command": "validate_interpretation", "ok": True},
                "reapply": {"command": "apply_interpretation", "ok": True},
            },
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert not any("fresh session" in failure for failure in failures)


def test_workflow_contract_accepts_safe_review_with_skipped_unconfirmed_apply() -> None:
    phases = [
        {
            "phase": "data_interpretation_apply",
            "workflow_state": {},
            "notes": {
                "reviewed_validation": {"decision": "safe"},
                "unconfirmed_apply": {
                    "executed": False,
                    "status": "not_applicable",
                },
            },
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert not any("unconfirmed Apply" in failure for failure in failures)


@pytest.mark.parametrize(
    "unconfirmed_apply",
    [
        None,
        {
            "executed": True,
            "command": "apply_interpretation",
            "ok": False,
            "status": "failed",
            "error_type": "confirmation_required",
        },
    ],
)
def test_workflow_contract_rejects_safe_review_without_a_skipped_probe_marker(
    unconfirmed_apply: dict[str, Any] | None,
) -> None:
    notes: dict[str, Any] = {"reviewed_validation": {"decision": "safe"}}
    if unconfirmed_apply is not None:
        notes["unconfirmed_apply"] = unconfirmed_apply
    phases = [
        {
            "phase": "data_interpretation_apply",
            "workflow_state": {},
            "notes": notes,
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert any("safe review" in failure for failure in failures)


def test_workflow_contract_accepts_rejected_unconfirmed_apply_for_review_needing_confirmation() -> (
    None
):
    phases = [
        {
            "phase": "data_interpretation_apply",
            "workflow_state": {},
            "notes": {
                "reviewed_validation": {"decision": "needs_confirmation"},
                "unconfirmed_apply": {
                    "executed": True,
                    "command": "apply_interpretation",
                    "ok": False,
                    "status": "failed",
                    "error_type": "confirmation_required",
                },
            },
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert not any("confirmation_required Apply" in failure for failure in failures)


def test_workflow_contract_requires_observed_training_completion() -> None:
    phases = [
        {
            "phase": "training_readiness",
            "workflow_state": {"training": {"finished_run_count": 1}},
            "notes": {
                "training": {"command": "configure_training", "ok": True},
                "train": {"command": "train", "ok": True},
                "training_wait": {"completed": False},
            },
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert "training_readiness did not observe training completion" in failures


def test_workflow_contract_requires_recovery_preview_after_source_scan() -> None:
    phases = [
        {
            "phase": "error_recovery",
            "workflow_state": {},
            "notes": {
                "blocked_preview": {
                    "command": "preview_interpretation",
                    "ok": False,
                    "error_type": "precondition",
                },
                "recovery_scan": {"command": "scan_source", "ok": True},
                "recovery_preview": {
                    "command": "preview_interpretation",
                    "ok": False,
                },
            },
        }
    ]

    failures = build_workflow_contract_failures(phases)

    assert "error_recovery command preview_interpretation did not succeed" in failures


def test_walkthrough_claim_marks_deterministic_manager_signal_boundary() -> None:
    boundary = claim_boundary()

    assert "AgentManager and Qt signals" in boundary
    assert "not direct ChatController injection" in boundary
    assert "not local-model or tool-call correctness evidence" in boundary


def test_processing_phase_is_required_and_has_a_named_screenshot() -> None:
    assert "assistant_processing_state" in REQUIRED_PHASES
    assert SCREENSHOT_NAMES["assistant_processing"].endswith("assistant-processing.png")


def test_visualization_has_its_own_visible_walkthrough_phase() -> None:
    assert "visualization_readiness" in REQUIRED_PHASES
    assert SCREENSHOT_NAMES["visualization_readiness"].endswith(
        "visualization-readiness.png"
    )


@pytest.mark.parametrize(
    ("background", "foreground", "count", "nonblank"),
    [
        (45, 45, 0, False),
        (0, 255, 1, False),
        (0, 89, 2, False),
        (0, 90, 2, True),
        (88, 91, 1000, False),
        (88, 92, 1000, True),
    ],
)
def test_frame_visibility_at_capture_and_artifact_readback(
    tmp_path, background, foreground, count, nonblank
) -> None:
    path = tmp_path / "frame.png"
    frame = Image.new("L", (2000, 1), background)
    frame.paste(foreground, (0, 0, count, 1))
    frame.save(path)

    assert is_nearly_black(path) is (not nonblank)
    assert walkthrough_module.inspect_png_artifact(path)["nonblank"] is nonblank


def test_region_content_gate_rejects_ninety_nine_percent_blank_two_line_frame(
    tmp_path,
) -> None:
    path = tmp_path / "two-lines.png"
    image = Image.new("RGB", (640, 480), "#1e1e1e")
    draw = ImageDraw.Draw(image)
    draw.line((0, 160, 639, 160), fill="#f5f5f5", width=1)
    draw.line((0, 320, 639, 320), fill="#f5f5f5", width=1)
    image.save(path)

    with pytest.raises(RuntimeError, match="foreground coverage"):
        walkthrough_module._assert_region_foreground_content(
            path,
            (0, 0, 640, 480),
            surface_name="Assistant content",
        )


def test_assistant_stage_copy_review_rejects_retired_stage_specific_copy() -> None:
    review = build_assistant_stage_copy_review(
        [
            {
                "phase": "assistant_empty_state",
                "visible_text": [
                    "How can I help with your EEG workflow?",
                    "Current workflow stage: Dataset ready.",
                ],
                "workflow_state": {
                    "raw": {"loaded": True},
                    "training": {"is_running": False},
                    "evaluation": {"finished_runs": 1, "metrics_available": True},
                },
            }
        ]
    )

    assert review["passed"] is False
    assert review["findings"][0]["expected_heading"] == "Get started with XBrainLab"
    assert review["findings"][0]["expected_intro"] == (
        "Choose a prompt or ask your own question."
    )


def test_assistant_stage_copy_review_accepts_stable_onboarding_copy() -> None:
    review = build_assistant_stage_copy_review(
        [
            {
                "phase": "assistant_empty_state",
                "visible_text": [
                    "Get started with XBrainLab",
                    "Choose a prompt or ask your own question.",
                ],
                "workflow_state": {
                    "raw": {"loaded": True},
                    "training": {"is_running": False},
                    "evaluation": {"finished_runs": 1, "metrics_available": True},
                },
            }
        ]
    )

    assert review == {"passed": True, "checked_states": 1, "findings": []}


def test_resource_snapshot_distinguishes_stale_dummy_wrapper_from_live_thread() -> None:
    class ManagedThread:
        name = "MainThread"
        ident = 1
        native_id = 1

    class _DummyThread:
        name = "Dummy-7"
        ident = 999_999
        native_id = 999_999

    with patch(
        "scripts.validation.capture_human_like_product_walkthrough.threading.enumerate",
        return_value=[ManagedThread(), _DummyThread()],
    ):
        snapshot = resource_snapshot("after_close")

    assert snapshot["python_threads"] == 2
    assert snapshot["thread_names"] == ["MainThread", "Dummy-7"]
    assert snapshot["live_python_threads"] == 1
    assert snapshot["stale_foreign_thread_names"] == ["Dummy-7"]


@pytest.mark.parametrize(
    "platform_name",
    ["offscreen", "minimal", "xcb", " OFFSCREEN "],
)
def test_virtual_qt_platform_uses_widget_backing_store(platform_name: str) -> None:
    assert not _use_native_window_capture(
        is_window=True,
        platform_name=platform_name,
        screen_available=True,
    )


def test_real_qt_window_platform_uses_native_capture() -> None:
    assert _use_native_window_capture(
        is_window=True,
        platform_name="windows",
        screen_available=True,
    )


def test_child_widget_or_missing_screen_uses_widget_capture() -> None:
    assert not _use_native_window_capture(
        is_window=False,
        platform_name="windows",
        screen_available=True,
    )
    assert not _use_native_window_capture(
        is_window=True,
        platform_name="windows",
        screen_available=False,
    )


def _resource_sample(
    label: str, *, live_ids=(10,), os_ids=(10, 11), **observations
) -> dict:
    """Set thread counts from their identities unless testing a divergent observation."""
    return {
        "label": label,
        "live_python_threads": len(live_ids),
        "live_python_thread_native_ids": list(live_ids),
        "os_threads": len(os_ids),
        "os_thread_ids": list(os_ids),
        "qt_active_threads": 0,
        "current_rss_kb": 100,
        "max_rss_kb": 100,
        **observations,
    }


def test_build_pass_fail_summary_flags_unsettled_threads() -> None:
    phases = [
        {
            "phase": phase,
            "visible_text": [],
            "button_state": [],
            "workflow_state": {},
            "screenshot": "",
        }
        for phase in REQUIRED_PHASES
    ]

    summary = build_pass_fail_summary(
        phases,
        {},
        build_ui_quality_review(phases, {}, {}),
        resource_notes=[
            _resource_sample("start", python_threads=1),
            _resource_sample(
                "after_close",
                live_ids=[10, 12, 13, 14],
                os_ids=[10, 11, 12, 13, 14],
                python_threads=4,
                qt_active_threads=2,
                max_rss_kb=900000,
                current_rss_kb=1_300_100,
            ),
        ],
    )

    assert summary["passed"] is False
    failed = "; ".join(summary["failed_checks"])
    assert "Python threads did not settle" in failed
    assert "Qt thread pool still active" in failed
    assert "RSS smoke delta exceeded" in failed


def test_resource_smoke_records_max_rss_without_failing_high_water_only() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample("start", python_threads=1),
            _resource_sample(
                "after_close", python_threads=1, max_rss_kb=900000, current_rss_kb=200
            ),
        ],
    )

    assert summary["passed"] is True
    assert summary["rss_growth_kb"] == 100
    assert summary["max_rss_growth_kb"] == 899900


@pytest.mark.parametrize(
    ("platform_name", "reported_value", "expected_kb"),
    [
        ("linux", 912_490, 912_490),
        ("darwin", 912_490_496, 891_104),
    ],
)
def test_ru_maxrss_is_normalized_to_kb_for_platform_contract(
    platform_name: str,
    reported_value: int,
    expected_kb: int,
) -> None:
    assert _ru_maxrss_kb(reported_value, platform_name=platform_name) == expected_kb


def test_resource_smoke_fails_closed_without_snapshots() -> None:
    summary = build_resource_smoke_summary(None)

    assert summary["checked"] is False
    assert summary["passed"] is False
    assert summary["failed_checks"] == ["resource evidence was not collected"]


def test_resource_smoke_rejects_live_foreign_thread_growth() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample("start", platform_name="linux"),
            _resource_sample(
                "after_close",
                live_ids=[10, 21, 22],
                os_ids=[10, 11, 21, 22],
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["extra_live_python_thread_native_ids"] == [21, 22]
    assert summary["extra_os_thread_ids"] == [21, 22]


def test_resource_smoke_accepts_idle_qt_and_explicit_cuda_runtime_threads() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                platform_name="linux",
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    {
                        "native_id": 11,
                        "name": "python",
                        "wait_channel": "futex_wait_queue",
                    },
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                live_ids=[10, 21],
                os_ids=[10, 11, 21, 22, 23, 24],
                platform_name="linux",
                python_thread_records=[
                    {
                        "native_id": 21,
                        "kind": "_DummyThread",
                        "backed_by_os_thread": True,
                    }
                ],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    {
                        "native_id": 11,
                        "name": "python",
                        "wait_channel": "futex_wait_queue",
                    },
                    {
                        "native_id": 21,
                        "name": "Thread (pooled)",
                        "wait_channel": "futex_wait_queue",
                    },
                    {
                        "native_id": 22,
                        "name": "cuda00004800013",
                        "wait_channel": "do_sys_poll",
                    },
                    {
                        "native_id": 23,
                        "name": "pt_autograd_0",
                        "wait_channel": "futex_wait_queue",
                    },
                    {
                        "native_id": 24,
                        "name": "cuda-EvtHandlr",
                        "wait_channel": "do_sys_poll",
                    },
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=True,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is True
    assert summary["unexpected_extra_os_thread_ids"] == []
    assert summary["persistent_runtime_os_thread_ids"] == [21, 22, 23, 24]
    assert summary["extra_live_python_thread_native_ids"] == [21]


def test_resource_smoke_accepts_bounded_idle_qt_pool_after_concurrency_drop() -> None:
    idle_records = [
        {
            "native_id": native_id,
            "name": "Thread (pooled)",
            "wait_channel": "futex_wait_queue",
        }
        for native_id in range(21, 27)
    ]
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                platform_name="linux",
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=2,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21, 22, 23, 24, 25, 26],
                platform_name="linux",
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    *idle_records,
                ],
                qt_max_threads=2,
                cuda_runtime_initialized=False,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == [21, 22, 23, 24, 25, 26]


def _linux_dormant_qt_resource_notes(
    *,
    extra_count: int = 6,
    wait_channel: str = "futex_do_wait",
    qt_active_threads: int = 0,
    thread_name: str = "Thread (pooled)",
) -> list[dict[str, Any]]:
    start_ids = list(range(10, 17))
    extra_ids = list(range(21, 21 + extra_count))
    return [
        _resource_sample(
            "start",
            os_ids=start_ids,
            platform_name="linux",
            os_thread_records=[],
            qt_max_threads=4,
        ),
        _resource_sample(
            "after_close",
            os_ids=[*start_ids, *extra_ids],
            platform_name="linux",
            os_threads=len(start_ids) + len(extra_ids),
            os_thread_records=[
                {
                    "native_id": native_id,
                    "name": thread_name,
                    "wait_channel": wait_channel,
                }
                for native_id in extra_ids
            ],
            qt_active_threads=qt_active_threads,
            qt_max_threads=4,
            max_rss_kb=120,
            current_rss_kb=120,
        ),
    ]


def test_resource_smoke_accepts_ci_observed_linux_dormant_qt_pool() -> None:
    summary = build_resource_smoke_summary(_linux_dormant_qt_resource_notes())

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == [21, 22, 23, 24, 25, 26]
    assert summary["unexpected_extra_os_thread_ids"] == []
    assert summary["linux_dormant_qt_thread_limit"] == 16


def test_resource_smoke_accepts_product_sized_dormant_qt_pool_with_dummy_wrapper() -> (
    None
):
    notes = _linux_dormant_qt_resource_notes(extra_count=9)
    notes[-1]["live_python_threads"] = 2
    notes[-1]["live_python_thread_native_ids"] = [10, 29]
    notes[-1]["python_thread_records"] = [
        {"native_id": 29, "kind": "_DummyThread", "backed_by_os_thread": True}
    ]

    summary = build_resource_smoke_summary(notes)

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == list(range(21, 30))
    assert summary["unexpected_extra_os_thread_ids"] == []


@pytest.mark.parametrize("os_thread_name", ["python3.11", "Thread (pooled)"])
def test_resource_smoke_rejects_real_python_worker_with_qt_like_os_record(
    qapp, os_thread_name
) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()

    def unfinished_worker():
        started.set()
        release.wait(10)

    before = resource_snapshot("start")
    worker = threading.Thread(target=unfinished_worker, name="unfinished-training")
    worker.start()
    try:
        assert started.wait(2)
        after = resource_snapshot("after_close")
        assert worker.native_id in after["live_python_thread_native_ids"]
        # Exercise Linux's ambiguous OS-name seam on every CI platform; the
        # Python lifetime and kind evidence above come from the actual worker.
        after["platform_name"] = "linux"
        for record in after["os_thread_records"]:
            if record["native_id"] == worker.native_id:
                record.update(name=os_thread_name, wait_channel="futex_do_wait")

        summary = build_resource_smoke_summary([before, after])

        assert summary["passed"] is False
        assert worker.native_id in summary["unexpected_extra_os_thread_ids"]
        assert any(
            "Live Python thread identities" in item for item in summary["failed_checks"]
        )
    finally:
        release.set()
        worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize(
    ("wait_channel", "qt_active_threads", "thread_name"),
    [
        ("do_sys_poll", 0, "Thread (pooled)"),
        ("futex_do_wait", 1, "Thread (pooled)"),
        ("futex_do_wait", 0, "native-worker"),
        ("futex_do_wait", 0, "python-worker"),
    ],
)
def test_resource_smoke_rejects_unproven_linux_qt_pool_threads(
    wait_channel: str,
    qt_active_threads: int,
    thread_name: str,
) -> None:
    summary = build_resource_smoke_summary(
        _linux_dormant_qt_resource_notes(
            wait_channel=wait_channel,
            qt_active_threads=qt_active_threads,
            thread_name=thread_name,
        )
    )

    assert summary["passed"] is False
    assert summary["persistent_runtime_os_thread_ids"] == []
    assert summary["unexpected_extra_os_thread_ids"] == [21, 22, 23, 24, 25, 26]


def test_resource_smoke_rejects_linux_dormant_qt_pool_above_cap() -> None:
    summary = build_resource_smoke_summary(
        _linux_dormant_qt_resource_notes(extra_count=17)
    )

    assert summary["passed"] is False
    assert summary["persistent_runtime_os_thread_ids"] == []
    assert summary["unexpected_extra_os_thread_ids"] == list(range(21, 38))


def test_resource_smoke_accepts_bounded_linux_pool_with_process_thread_name() -> None:
    idle_records = [
        {
            "native_id": native_id,
            "name": "python3.11",
            "wait_channel": "futex_wait_queue",
        }
        for native_id in range(21, 27)
    ]
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                platform_name="linux",
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21, 22, 23, 24, 25, 26],
                platform_name="linux",
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    *idle_records,
                ],
                qt_max_threads=8,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == [21, 22, 23, 24, 25, 26]


def test_resource_smoke_rejects_running_linux_process_named_threads() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                platform_name="linux",
                os_thread_records=[],
                qt_max_threads=8,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21],
                platform_name="linux",
                os_thread_records=[
                    {"native_id": 21, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["unexpected_extra_os_thread_ids"] == [21]


def test_resource_smoke_accepts_bounded_anonymous_qt_pool_on_darwin() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                platform_name="darwin",
                os_thread_records=[],
                qt_max_threads=8,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21, 22, 23, 24, 25, 26, 27, 28],
                platform_name="darwin",
                os_thread_records=[],
                qt_max_threads=8,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == [
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
    ]


def test_resource_smoke_accepts_ci_observed_blank_records_on_darwin() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10, 11, 12],
                platform_name="darwin",
                os_thread_records=[
                    {"native_id": native_id, "name": "", "wait_channel": ""}
                    for native_id in [10, 11, 12]
                ],
                qt_max_threads=4,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 11, 12, 21, 22, 23, 24, 25, 26, 27, 28],
                platform_name="darwin",
                os_thread_records=[
                    {"native_id": native_id, "name": "", "wait_channel": ""}
                    for native_id in [10, 11, 12, 21, 22, 23, 24, 25, 26, 27, 28]
                ],
                qt_max_threads=4,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == [
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
    ]
    assert summary["limited_introspection_os_thread_ids"] == [
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
    ]
    assert summary["limited_introspection_os_thread_limit"] == 12
    assert "reported as limited-introspection evidence" in summary["boundary"]


@pytest.mark.parametrize(
    ("platform_name", "qt_active_threads", "extra_live_ids", "record_name"),
    [
        ("linux", 0, [], ""),
        ("win32", 0, [], ""),
        ("darwin", 1, [], ""),
        ("darwin", 0, [21], ""),
        ("darwin", 0, [], "QThread"),
    ],
)
def test_resource_smoke_rejects_unproven_anonymous_runtime_threads(
    platform_name: str,
    qt_active_threads: int,
    extra_live_ids: list[int],
    record_name: str,
) -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                platform_name=platform_name,
                os_thread_records=[],
                qt_max_threads=4,
            ),
            _resource_sample(
                "after_close",
                live_ids=[10, *extra_live_ids],
                os_ids=[10, 21, 22, 23, 24, 25, 26],
                platform_name=platform_name,
                live_python_threads=1 + len(extra_live_ids),
                os_thread_records=[
                    {
                        "native_id": native_id,
                        "name": record_name,
                        "wait_channel": "",
                    }
                    for native_id in [21, 22, 23, 24, 25, 26]
                ],
                qt_active_threads=qt_active_threads,
                qt_max_threads=4,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["limited_introspection_os_thread_ids"] == []
    if extra_live_ids:
        assert summary["extra_live_python_thread_native_ids"] == extra_live_ids
    assert summary["unexpected_extra_os_thread_ids"] == [21, 22, 23, 24, 25, 26]


def test_resource_smoke_rejects_darwin_anonymous_threads_above_cap() -> None:
    extra_ids = list(range(21, 34))
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                platform_name="darwin",
                os_thread_records=[],
                qt_max_threads=16,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, *extra_ids],
                platform_name="darwin",
                os_threads=1 + len(extra_ids),
                os_thread_records=[
                    {"native_id": native_id, "name": "", "wait_channel": ""}
                    for native_id in extra_ids
                ],
                qt_max_threads=16,
                max_rss_kb=120,
                current_rss_kb=120,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["limited_introspection_os_thread_ids"] == []
    assert summary["unexpected_extra_os_thread_ids"] == extra_ids


def test_resource_smoke_limited_introspection_is_visible_in_markdown() -> None:
    payload = {"pass_fail_summary": {}}
    payload["pass_fail_summary"]["resource_smoke"] = {
        "checked": True,
        "passed": True,
        "limited_introspection_os_thread_ids": [
            21,
            22,
            23,
            24,
            25,
            26,
            27,
            28,
            29,
        ],
        "limited_introspection_os_thread_limit": 12,
        "boundary": "macOS limited native-thread introspection",
    }

    rendered = render_markdown(payload)

    assert (
        "limited-introspection OS threads: `[21, 22, 23, 24, 25, 26, 27, 28, 29]` "
        "/ cap `12`" in rendered
    )


def test_resource_smoke_rejects_unattributed_qthread() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    {
                        "native_id": 21,
                        "name": "QThread",
                        "wait_channel": "do_sys_poll",
                    },
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=True,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["unexpected_extra_os_thread_ids"] == [21]


def test_resource_smoke_rejects_qthread_even_when_cuda_markers_exist() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21, 22],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    {
                        "native_id": 21,
                        "name": "cuda-EvtHandlr",
                        "wait_channel": "do_sys_poll",
                    },
                    {
                        "native_id": 22,
                        "name": "QThread",
                        "wait_channel": "do_sys_poll",
                    },
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=True,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["persistent_runtime_os_thread_ids"] == [21]
    assert summary["unexpected_extra_os_thread_ids"] == [22]


def test_resource_smoke_accepts_explicit_model_probe_cuda_descendant() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    {
                        "native_id": 21,
                        "name": "ModelStatusProb",
                        "wait_channel": "do_sys_poll",
                    },
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=True,
            ),
        ]
    )

    assert summary["passed"] is True
    assert summary["persistent_runtime_os_thread_ids"] == [21]
    assert summary["unexpected_extra_os_thread_ids"] == []


def test_resource_smoke_rejects_ambiguous_python_poll_thread() -> None:
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, 21, 22],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    {
                        "native_id": 21,
                        "name": "python",
                        "wait_channel": "do_sys_poll",
                    },
                    {
                        "native_id": 22,
                        "name": "cuda-EvtHandlr",
                        "wait_channel": "do_sys_poll",
                    },
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=True,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["unexpected_extra_os_thread_ids"] == [21]
    assert summary["persistent_runtime_os_thread_ids"] == [22]


def test_resource_smoke_rejects_unbounded_cuda_runtime_thread_pool() -> None:
    extra_ids = list(range(21, 54))
    summary = build_resource_smoke_summary(
        [
            _resource_sample(
                "start",
                os_ids=[10],
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"}
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=False,
            ),
            _resource_sample(
                "after_close",
                os_ids=[10, *extra_ids],
                os_threads=1 + len(extra_ids),
                os_thread_records=[
                    {"native_id": 10, "name": "python", "wait_channel": "0"},
                    *[
                        {
                            "native_id": native_id,
                            "name": (
                                "cuda-EvtHandlr"
                                if native_id == extra_ids[0]
                                else f"pt_autograd_{native_id}"
                            ),
                            "wait_channel": "do_sys_poll",
                        }
                        for native_id in extra_ids
                    ],
                ],
                qt_max_threads=8,
                cuda_runtime_initialized=True,
            ),
        ]
    )

    assert summary["passed"] is False
    assert summary["unexpected_extra_os_thread_ids"] == extra_ids
    assert summary["persistent_runtime_os_thread_ids"] == []


def test_walkthrough_resource_finalization_samples_after_qt_cleanup(qapp) -> None:
    payload = {}
    payload["resource_notes"] = [
        _resource_sample("start", python_threads=1),
        _resource_sample(
            "before_close", python_threads=1, max_rss_kb=150, current_rss_kb=150
        ),
    ]
    sampled = _resource_sample(
        "after_close", python_threads=1, max_rss_kb=160, current_rss_kb=120
    )

    with (
        patch.object(qapp, "sendPostedEvents") as send_posted,
        patch.object(qapp, "processEvents") as process_events,
        patch(
            "scripts.validation.capture_human_like_product_walkthrough.gc.collect"
        ) as collect,
        patch(
            "scripts.validation.capture_human_like_product_walkthrough.resource_snapshot",
            return_value=sampled,
        ),
    ):
        finalized = finalize_walkthrough_after_close(
            qapp,
            payload,
            frame_readiness={},
            started_at=0.0,
        )

    assert send_posted.call_count == 3
    assert process_events.call_count == 3
    assert collect.call_count == 3
    after_close = finalized["resource_notes"][-1]
    assert after_close["label"] == "after_close"
    assert after_close["measurement_boundary"] == (
        "after_walkthrough_return_and_qt_cleanup"
    )
    assert finalized["pass_fail_summary"]["resource_smoke"]["rss_growth_kb"] == 20


def test_settle_window_close_pumps_events_until_deferred_close_finishes() -> None:
    class _DeferredWindow:
        visible = True

        def close(self) -> bool:
            return False

        def isVisible(self) -> bool:
            return self.visible

    window = _DeferredWindow()
    app = SimpleNamespace()
    process_calls = 0

    def _process_events() -> None:
        nonlocal process_calls
        process_calls += 1
        if process_calls == 2:
            window.visible = False

    app.sendPostedEvents = lambda: None
    app.processEvents = _process_events

    assert (
        settle_window_close_for_capture(
            cast(Any, app),
            cast(Any, window),
            timeout_seconds=0.25,
            poll_interval_seconds=0.001,
        )
        is True
    )
    assert process_calls == 2


def test_walkthrough_finalization_preserves_the_root_capture_failure(qapp) -> None:
    payload = {
        "status": "failed",
        "failure_reason": "Screenshot is nearly black: 01-main-initial.png.",
        "claim_boundary": "Automated replay only.",
        "phases": [],
        "screenshots": {},
        "pass_fail_summary": {"passed": False, "failed_checks": []},
    }

    with patch(
        "scripts.validation.capture_human_like_product_walkthrough.resource_snapshot",
        return_value={
            "label": "after_close",
            "python_threads": 1,
            "qt_active_threads": 0,
            "max_rss_kb": 100,
            "current_rss_kb": 100,
        },
    ):
        finalized = finalize_walkthrough_after_close(
            qapp,
            payload,
            frame_readiness={},
            started_at=0.0,
        )

    assert finalized["failure_reason"] == payload["failure_reason"]
    assert (
        finalized["pass_fail_summary"]["failed_checks"][0] == payload["failure_reason"]
    )


def test_build_ui_quality_review_flags_forbidden_visible_text() -> None:
    phases = [
        {
            "phase": "assistant",
            "screenshot": "",
            "visible_text": ["Traceback: hidden"],
            "button_state": [],
            "workflow_state": {},
        }
    ]

    review = build_ui_quality_review(phases, screenshots={}, frame_readiness={})

    assert review["automated_checks_passed"] is False
    assert review["forbidden_visible_text"][0]["phase"] == "assistant"


def test_build_ui_quality_review_does_not_treat_zero_phases_as_coverage() -> None:
    review = build_ui_quality_review([], screenshots={}, frame_readiness={})

    assert review["phase_snapshot_coverage"] is False
    assert review["automated_checks_passed"] is False


def test_build_ui_quality_review_flags_overflowing_table_geometry() -> None:
    phases = [
        {
            "phase": "data_interpretation_preview",
            "screenshot": "",
            "visible_text": ["Interpretation Preview"],
            "button_state": [],
            "workflow_state": {},
            "notes": {
                "ui_geometry": {
                    "metadata": {
                        "header_length": 1200,
                        "viewport_width": 900,
                        "horizontal_scrollbar_max": 40,
                        "headers": ["File", "Subject", "Session"],
                    }
                }
            },
        }
    ]

    review = build_ui_quality_review(phases, screenshots={}, frame_readiness={})

    assert review["automated_checks_passed"] is False
    assert review["table_geometry_review"]["passed"] is False
    assert review["table_geometry_review"]["findings"][0]["phase"] == (
        "data_interpretation_preview"
    )


def test_build_ui_quality_review_flags_table_gap_to_sidebar() -> None:
    phases = [
        {
            "phase": "dataset_loaded",
            "screenshot": "",
            "visible_text": ["Dataset"],
            "button_state": [],
            "workflow_state": {},
            "notes": {
                "ui_geometry": {
                    "dataset_table": {
                        "header_length": 640,
                        "viewport_width": 640,
                        "horizontal_scrollbar_max": 0,
                        "right_gap_to_boundary": 220,
                        "headers": ["File", "Subject", "Events"],
                    }
                }
            },
        }
    ]

    review = build_ui_quality_review(phases, screenshots={}, frame_readiness={})

    assert review["automated_checks_passed"] is False
    finding = review["table_geometry_review"]["findings"][0]
    assert finding["phase"] == "dataset_loaded"
    assert finding["right_gap_to_boundary"] == 220
    assert finding["fills_content_boundary"] is False


def test_build_ui_quality_review_flags_clipped_table_rows() -> None:
    phases = [
        {
            "phase": "data_interpretation_preview",
            "screenshot": "",
            "visible_text": ["Interpretation Preview"],
            "button_state": [],
            "workflow_state": {},
            "notes": {
                "ui_geometry": {
                    "metadata": {
                        "header_length": 900,
                        "viewport_width": 900,
                        "horizontal_scrollbar_max": 0,
                        "vertical_scrollbar_max": 4,
                        "partial_visible_rows": [5],
                        "headers": ["File", "Subject", "Session"],
                    }
                }
            },
        }
    ]

    review = build_ui_quality_review(phases, screenshots={}, frame_readiness={})

    assert review["automated_checks_passed"] is False
    finding = review["table_geometry_review"]["findings"][0]
    assert finding["phase"] == "data_interpretation_preview"
    assert finding["partial_visible_rows"] == [5]
    assert finding["shows_only_complete_rows"] is False


@pytest.mark.parametrize(
    "changed",
    [
        {"latest_message_clear_of_composer": "true"},
        {"latest_message_bottom_y": None},
        {"visible_bubble_count": True},
        {"visible_bubble_count": 1},
        {"visible_bubble_count": 3},
        {"bottom_clearance_px": 5},
        {"latest_message_bottom_y": 4096, "composer_top_y": 4100},
        {"latest_message_bottom_y": 97, "bottom_clearance_px": 3},
        {
            "latest_message_bottom_y": 102,
            "bottom_clearance_px": -2,
            "latest_message_clear_of_composer": False,
        },
    ],
)
def test_chat_geometry_measures_clearance_for_each_visible_conversation(
    changed,
) -> None:
    empty = {"visible_message_count": 0, "transcript_message_count": 0}
    dock = {
        "visible_message_count": 2,
        "transcript_message_count": 2,
    }
    geometry = {
        "visible_bubble_count": 2,
        "panel_height": 200,
        "latest_message_bottom_y": 96,
        "composer_top_y": 100,
        "bottom_clearance_px": 4,
        "latest_message_clear_of_composer": True,
    }
    phases = [
        {"phase": "assistant_empty_state", "notes": {"assistant_dock": empty}},
        {
            "phase": "assistant_normal_message",
            "notes": {"assistant_dock": dock, "chat_geometry": geometry},
        },
    ]
    assert build_chat_geometry_review(phases)["passed"]
    phases.append(
        {"phase": "assistant_narrow_panel", "notes": {"assistant_dock": dock}}
    )

    def check_failure(expected_measurements):
        review = build_chat_geometry_review(phases)
        assert not review["passed"]
        assert review["checked_widgets"] == expected_measurements
        assert [finding["phase"] for finding in review["findings"]] == [
            "assistant_narrow_panel"
        ]

    check_failure(1)
    phases[-1]["notes"]["assistant_dock"] = dict(dock, visible_message_count=0)
    check_failure(1)
    phases[-1]["notes"]["assistant_dock"] = dock
    phases[-1]["notes"]["chat_geometry"] = dict(geometry, **changed)
    check_failure(2)


def test_chat_panel_geometry_reports_latest_bubble_clearance(qtbot) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    layout = QVBoxLayout(widget)
    bubble = MessageBubble("Assistant response ready.", is_user=False)
    layout.addWidget(bubble)
    composer = QWidget()
    composer.setObjectName("ControlPanel")
    layout.addWidget(composer)
    chat_widget = cast(Any, widget)
    chat_widget.transcript_view = type(
        "ScrollAreaStub",
        (),
        {"verticalScrollBar": lambda self: None},
    )()
    chat_widget.control_panel = composer
    widget.resize(320, 160)
    widget.show()
    bubble.adjust_width(300)
    qtbot.wait(0)

    geometry = chat_panel_geometry(chat_widget)

    assert geometry["visible_bubble_count"] == 1
    assert geometry["latest_message_clear_of_composer"] is True
    assert geometry["panel_height"] == widget.height()
    notes = {
        "assistant_dock": {"visible_message_count": 1, "transcript_message_count": 1},
        "chat_geometry": geometry,
    }
    phases = [{"phase": "assistant_normal_message", "notes": notes}]
    assert build_chat_geometry_review(phases)["passed"]
    composer.move(composer.x(), bubble.y())
    notes["chat_geometry"] = chat_panel_geometry(chat_widget)
    assert not build_chat_geometry_review(phases)["passed"]


def test_dataset_page_geometry_includes_aggregate_info_table(qtbot) -> None:
    window = _WindowStub()
    qtbot.addWidget(window.dataset_panel)
    qtbot.addWidget(window.dataset_panel.sidebar.info_panel)

    geometry = dataset_page_geometry(cast(Any, window))

    assert "dataset_table" in geometry
    assert "aggregate_info" in geometry
    assert len(geometry["aggregate_info"]["rows"]) == 13
    assert geometry["aggregate_info"]["partial_visible_rows"] == []


def test_apply_review_choices_uses_visible_file_pairing_controls(qtbot) -> None:
    dialog = DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [
                "/tmp/source/sub-01_task-mi_run-1_raw.fif",
                "/tmp/source/sub-01_task-mi_run-2_raw.fif",
            ],
            "label_carriers": ["/tmp/source/events.tsv"],
        },
        preview={"event_roles": {"trial_type": "class label candidate"}},
        validation_decision={"decision": "needs_confirmation"},
    )
    qtbot.addWidget(dialog)

    role_item = None
    for index in range(dialog.event_tree.topLevelItemCount()):
        item = dialog.event_tree.topLevelItem(index)
        if item is not None and source_event_field_matches(item, "trial_type"):
            role_item = item
            break
    assert role_item is not None
    assert role_item.text(0) == "Trial type"
    role_selector = dialog.event_tree.itemWidget(role_item, 2)
    assert isinstance(role_selector, QComboBox)

    apply_review_choices(dialog)

    assert pairing_rows(dialog) == [
        ["sub-01_task-mi_run-1_raw.fif", "Choose label file", "Needs label"],
        ["sub-01_task-mi_run-2_raw.fif", "events.tsv", "Needs setup"],
    ]
    assert role_selector.currentData() == "class label candidate"
    assert ["Trial type", "event use", "Class label candidate"] in tree_rows(
        dialog.event_tree
    )


@pytest.mark.parametrize("other_value", ["right", "movement-artifact"])
def test_apply_review_choices_checks_walkthrough_event_values(
    qtbot, other_value
) -> None:
    label_path = "/tmp/source/events.tsv"
    dialog = DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-mi_run-1_raw.fif"],
            "label_carriers": [label_path],
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "events.tsv",
                    "label_candidates": ["trial_type"],
                    "anchor_candidates": ["onset"],
                    "time_field_candidates": ["onset"],
                    "duration_candidates": ["duration"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "placement_method": "interval",
                    "time_model": "seconds",
                    "granularity": "event",
                    "value_decisions": {
                        "left": {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": "left",
                            "decision": "unresolved",
                            "count": 5,
                        },
                        other_value: {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": other_value,
                            "decision": "unresolved",
                            "count": 5,
                        },
                    },
                }
            ],
        },
        validation_decision={"decision": "blocked"},
    )
    qtbot.addWidget(dialog)
    assert dialog.event_value_editor is not None
    assert dialog.event_value_editor.unresolved_values() == ["left", other_value]
    if other_value != "right":
        with pytest.raises(RuntimeError, match=other_value):
            apply_review_choices(dialog)
        assert dialog.event_value_editor.unresolved_values() == ["left", other_value]
        return

    apply_review_choices(dialog)

    assert dialog.event_value_editor.unresolved_values() == []
    choices = dialog.get_result()["choices"]["label_carrier_choices"][label_path]
    decisions = choices["value_decisions"]
    assert set(decisions) == {"left", "right"}
    expected_class_names = {"left": "Left hand", "right": "Right hand"}
    for raw_value, class_name in expected_class_names.items():
        assert decisions[raw_value]["class_name"] == class_name
        assert decisions[raw_value]["role"] == "stimulus"
        assert decisions[raw_value]["keep_event"] is True
        assert decisions[raw_value]["use_as_class"] is True
        assert decisions[raw_value]["provenance"] == "ui_event_value_editor"
