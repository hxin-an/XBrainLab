from __future__ import annotations

import gc
import json
import os
import runpy
import sys
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image, ImageDraw
from PyQt6.QtCore import QObject, QPoint, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QAbstractSlider,
    QApplication,
    QComboBox,
    QDockWidget,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QStyle,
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
from scripts.validation.capture_config import isolated_capture_config
from scripts.validation.capture_human_like_product_walkthrough import (
    _required_command_payload,
    claim_boundary,
    dataset_page_geometry,
    finalize_walkthrough_after_close,
    publish_artifact_run,
    settle_window_geometry_for_capture,
)
from scripts.validation.human_like_walkthrough import rendering, report
from scripts.validation.human_like_walkthrough.capture import (
    isolated_assistant_settings,
)
from scripts.validation.human_like_walkthrough.contract import (
    ASSISTANT_BLOCKED_REQUEST,
    ASSISTANT_CLARIFICATION_REQUEST,
    ASSISTANT_CONFIRM_CONFIRMATION_REQUEST,
    ASSISTANT_CONFIRMED_TERMINAL_MESSAGE,
    ASSISTANT_EXISTING_UI_REQUEST,
    ASSISTANT_NORMAL_REQUEST,
    ASSISTANT_PROCESSING_REQUEST,
    ASSISTANT_STOPPED_MESSAGE,
    ASSISTANT_WORKFLOW_CLARIFICATION_MESSAGE,
    REQUIRED_PHASES,
    SCREENSHOT_NAMES,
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
    assistant_error_evidence,
    assistant_main_window_evidence,
    assistant_notice_evidence,
    assistant_runtime_evidence,
    assistant_text_evidence,
    chat_panel_geometry,
    evaluation_plot_readability_evidence,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_consecutive_complete_frames as _assert_consecutive_complete_frames,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_region_has_no_unpainted_block as _assert_region_has_no_unpainted_block,
)
from scripts.validation.human_like_walkthrough.readiness import (
    frame_readiness_payload,
    is_nearly_black,
    png_frame_is_nonblank,
)
from scripts.validation.human_like_walkthrough.rendering import (
    _assert_assistant_dock_rendered,
    _assert_main_navigation_rendered,
    _assert_right_panels_rendered,
    _assert_step_navigation_rendered,
    _grab_widget_to_path,
    _use_native_window_capture,
    capture_named,
    visible_widget_snapshot,
)
from scripts.validation.human_like_walkthrough.report import (
    _data_import_visual_evidence_failures,
    build_pass_fail_summary,
    build_ui_quality_review,
    build_workflow_contract_failures,
    forbidden_visible_text,
)
from scripts.validation.human_like_walkthrough.resources import (
    _ru_maxrss_kb,
    build_resource_smoke_summary,
    resource_snapshot,
)
from scripts.validation.human_like_walkthrough.validation import (
    _AssistantPhases,
    build_assistant_claim_contract_review,
    build_assistant_contract_reviews,
    build_assistant_runtime_contract_review,
    build_assistant_settings_recovery_review,
    build_assistant_stage_copy_review,
    build_chat_geometry_review,
)
from scripts.validation.ui_navigation import observe_window_close
from tests.summary_data import detached_summary_row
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
from XBrainLab.llm.agent.turn import AssistantTurnCorrelation, AssistantTurnRequest
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.model_catalog import PRIMARY_LOCAL_MODEL_ID
from XBrainLab.ui.chat.controller import ChatController
from XBrainLab.ui.chat.message_bubble import MessageBubble
from XBrainLab.ui.chat.panel import ChatPanel
from XBrainLab.ui.chat.presentation import (
    ChatTurnCancelability,
    ChatTurnPresentation,
    ChatTurnPresentationPhase,
)
from XBrainLab.ui.components.agent_manager import AgentManager
from XBrainLab.ui.components.info_panel import AggregateInfoPanel
from XBrainLab.ui.components.info_panel_service import summary_values
from XBrainLab.ui.panels.evaluation.panel import EvaluationPanel


@pytest.fixture
def capture_cli_style(qapp, restore_capture_application_style):
    """Use the real CLI's Fusion rendering for this test."""
    qapp.setStyle("Fusion")


@pytest.fixture(scope="module")
def source_identity_snapshot() -> Mapping[str, Any]:
    """Share one exact checkout snapshot across source-independent unit cases."""
    return collect_source_identity(walkthrough_module.ROOT, refresh=True)


@pytest.mark.parametrize("capture_fails", [False, True])
@pytest.mark.parametrize("nested", [False, True], ids=["standalone", "walkthrough"])
def test_assistant_settings_isolation_builds_a_complete_pinned_model_snapshot(
    monkeypatch, tmp_path_factory, capture_fails, nested
) -> None:
    # Leave room for the real repository/revision cache hierarchy on Windows.
    tmp_path = publication_io_path(tmp_path_factory.mktemp("as"))
    host_path = tmp_path / "host" / "settings.json"
    legacy_path = tmp_path / "legacy-settings.json"
    assert LLMConfig().save_to_file(str(host_path))
    host_bytes = host_path.read_bytes()
    legacy_path.write_bytes(b"untouched legacy settings")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("XBRAINLAB_CONFIG_DIR", str(host_path.parent))
    host_cache = os.environ.get("XBRAINLAB_MODEL_CACHE_DIR")
    monkeypatch.setattr(
        LLMConfig, "_legacy_settings_path", staticmethod(lambda: str(legacy_path))
    )
    protected = ("_default_settings_path", "_legacy_settings_path", "load_from_file")
    original_bindings = {name: vars(LLMConfig)[name] for name in protected}

    expected_exit = (
        pytest.raises(RuntimeError, match="capture failed")
        if capture_fails
        else nullcontext()
    )
    # The CLI has an outer temporary config. Check the original host bytes
    # independently of the Assistant's comparison against that outer directory.
    outer = isolated_capture_config() if nested else nullcontext()
    with expected_exit, outer as root, isolated_assistant_settings() as isolation:
        if nested:
            assert root is not None and root not in (
                host_path.parent,
                isolation.settings_path.parent,
            )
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
    if root is not None:
        assert not root.exists()
    assert not isolation.cache_root.exists()
    assert not isolation.settings_path.parent.exists()
    assert LLMConfig._default_settings_path() == str(host_path)
    assert os.environ.get("XBRAINLAB_MODEL_CACHE_DIR") == host_cache
    assert all(
        vars(LLMConfig)[name] is binding for name, binding in original_bindings.items()
    )
    if not capture_fails:
        assert isolation.evidence["host_config_unchanged"] is True


def test_assistant_capture_rejects_a_redirected_settings_path(monkeypatch, tmp_path):
    host = tmp_path / "host.json"
    host.write_bytes(b"untouched host preferences")
    monkeypatch.setattr(
        LLMConfig, "_default_settings_path", staticmethod(lambda: str(host))
    )
    with (
        pytest.raises(RuntimeError, match="paths are not isolated"),
        isolated_assistant_settings(),
    ):
        pytest.fail("Capture started with the host settings path")
    assert host.read_bytes() == b"untouched host preferences"


def _matrix_data(class_labels: dict[int, str]) -> EvaluationRenderData:
    count = len(class_labels)
    return EvaluationRenderData(
        labels=np.arange(count),
        outputs=np.eye(count),
        metrics={},
        class_labels=class_labels,
        summary_identity=None,
        evaluation_split="test",
    )


def _show_evaluation_readability_panel(qtbot, class_count):
    panel = EvaluationPanel()
    qtbot.addWidget(panel)
    panel.resize(1280, 920)
    panel.plot_stack.setCurrentIndex(0)
    panel.matrix_widget.update_plot(
        _matrix_data({i: f"Class {i}" for i in range(class_count)})
    )
    with qtbot.waitExposed(panel):
        panel.show()
    panel._update_responsive_layout()
    qtbot.wait(50)
    return panel


def _scrollbars(scroll: QScrollArea) -> tuple[QScrollBar, QScrollBar]:
    horizontal, vertical = scroll.horizontalScrollBar(), scroll.verticalScrollBar()
    assert horizontal is not None and vertical is not None
    return horizontal, vertical


def _matrix_scroll(
    panel: EvaluationPanel,
) -> tuple[QScrollArea, tuple[QScrollBar, QScrollBar]]:
    scroll = panel.matrix_widget.findChild(QScrollArea)
    assert scroll is not None
    return scroll, _scrollbars(scroll)


def _measure_preserving_scroll(window, horizontal: QScrollBar, vertical: QScrollBar):
    before = horizontal.value(), vertical.value()
    evidence = evaluation_plot_readability_evidence(window)
    assert (horizontal.value(), vertical.value()) == before
    return evidence


def test_narrow_evaluation_scroll_endpoint_survives_queued_control_reflow(qtbot):
    panel = _show_evaluation_readability_panel(qtbot, 2)
    panel.matrix_widget.update_plot(_matrix_data({0: "Left hand", 1: "Right hand"}))
    # The plot allocation left by the 760x520 window and its Assistant dock.
    panel.resize(440, 448)
    for _ in range(10):
        QApplication.processEvents()
    canvas = panel.matrix_widget.canvas
    assert canvas is not None
    _, bars = _matrix_scroll(panel)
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

    evidence = _measure_preserving_scroll(
        SimpleNamespace(evaluation_panel=panel), *bars
    )
    assert evidence["readable_reachable"]
    assert evidence["scroll_reachability"]["reachable"]


@pytest.mark.parametrize("class_count", [4, 20])
def test_evaluation_readability_measures_visible_viewport(qtbot, class_count):
    panel = _show_evaluation_readability_panel(qtbot, class_count)
    window = SimpleNamespace(evaluation_panel=panel)
    scroll, (hbar, vbar) = _matrix_scroll(panel)
    hbar.setValue(hbar.maximum() // 2)
    evidence = _measure_preserving_scroll(window, hbar, vbar)

    if class_count == 20:
        assert hbar.maximum() > 0
        assert not evidence["fully_visible"]
        assert evidence["content_readable"]
        assert evidence["requires_scrolling"]
        hbar.setValue(hbar.maximum())
        vbar.setValue(vbar.maximum())
        QApplication.processEvents()
        content, viewport = scroll.widget(), scroll.viewport()
        assert content is not None and viewport is not None
        assert content.geometry().right() <= viewport.width()
        assert content.geometry().bottom() <= viewport.height()
        assert not evaluation_plot_readability_evidence(window)["fully_visible"]
    else:
        assert hbar.maximum() == 0
        assert vbar.maximum() == 0
        assert evidence["fully_visible"]
        assert not evidence["requires_scrolling"]
    assert evidence["readable_reachable"]
    assert evidence["scroll_reachability"]["reachable"]
    panel.matrix_widget.hide()
    QApplication.processEvents()
    hidden = evaluation_plot_readability_evidence(window)
    assert not hidden["fully_visible"] and not hidden["readable_reachable"]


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
    hbar, vbar = _scrollbars(scroll)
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
    assert canvas is not None
    scroll, (hbar, vbar) = _matrix_scroll(panel)
    assert hbar.maximum() > 0
    cover = None
    if fault in {"covered", "covered_bar"}:
        if fault == "covered":
            cover = QWidget(scroll.viewport())
            cover.setGeometry(5, 5, 40, 40)
        else:
            cover = QWidget(hbar.parentWidget())
            cover.setGeometry(hbar.geometry())
        cover.setStyleSheet("background: red")
        cover.show()
        cover.raise_()
    elif fault == "disabled_bar":
        hbar.setEnabled(False)
    elif fault == "hidden_bar":
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    elif fault == "short_range":
        hbar.setMaximum(1)
    else:
        axis = canvas.figure.axes[0]
        axis.set_title("Outside the figure", y=100)
    QApplication.processEvents()
    if fault == "covered_bar":
        assert cover is not None
        parent = hbar.parentWidget()
        assert parent is not None and parent.childAt(hbar.geometry().center()) is cover
    evidence = _measure_preserving_scroll(
        SimpleNamespace(evaluation_panel=panel), hbar, vbar
    )
    assert not evidence["readable_reachable"]


def _tick(text, x0, x1, anchor, rotation):
    return {"text": text, "x0": x0, "x1": x1, "anchor_x": anchor, "rotation": rotation}


def test_rotated_x_tick_overlap_uses_anchor_spacing_not_axis_aligned_bounds():
    rows = [
        _tick("Left hand", 100, 160, 130, 45),
        _tick("Right hand", 145, 215, 180, 45),
    ]
    assert _overlapping_x_tick_labels(rows) == []
    rows[1]["anchor_x"] = 142
    assert _overlapping_x_tick_labels(rows) == ["Left hand / Right hand"]


def test_horizontal_x_ticks_require_visible_spacing():
    rows = [_tick("Left hand", 100, 150, 125, 0), _tick("Right hand", 154, 214, 184, 0)]
    assert _overlapping_x_tick_labels(rows) == ["Left hand / Right hand"]


@pytest.fixture
def chat_panel(qtbot):
    with patch("XBrainLab.ui.chat.panel.ToolDebugMode", return_value=None):
        panel = ChatPanel()
    qtbot.addWidget(panel)
    return panel


@pytest.mark.parametrize(
    "text",
    [
        "A plain EEG explanation.",
        "First explanation.\n\n```python\nx = 1\n```\n\nFinal explanation.",
        "```python\nx = 1\n```",
    ],
)
def test_assistant_overflow_checks_every_rendered_prose_block(
    qtbot, text, chat_panel
) -> None:
    panel = chat_panel
    history = ChatController()
    panel.connect_controller(history)
    panel.resize(420, 780)
    panel.show()
    history.add_agent_message(text)
    qtbot.wait(30)
    bubble = panel.findChild(MessageBubble)
    assert bubble is not None
    assert bubble.isVisible()
    overflow, _ = assistant_text_evidence(panel)
    assert not any(name.startswith("message_bubble_") for name in overflow)

    if bubble.content_view.text_views:
        # A clipped later prose block must fail even when the first still fits.
        bubble.content_view.text_views[-1].setFixedHeight(1)
        overflow, _ = assistant_text_evidence(panel)
        assert "message_bubble_0" in overflow
    else:
        assert len(bubble.code_blocks) == 1


def test_inline_runtime_state_is_recorded_as_runtime_owned(chat_panel) -> None:
    panel = chat_panel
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
    chat_panel,
) -> None:
    panel = chat_panel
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
    info_panel.render_summary(summary_values([detached_summary_row()]))
    evaluation_panel.resize(260, 380)
    evaluation_panel.show()
    qtbot.wait(0)

    info_panel.table.setColumnWidth(0, 24)
    evidence = aggregate_info_readability_evidence(evaluation_panel)

    assert evidence["visible"] is True
    assert evidence["fully_readable"] is False
    assert "Epoch length" in evidence["clipped_labels"]


def test_assistant_main_window_evidence_measures_visible_product_geometry(
    qtbot,
    test_app,
) -> None:
    with _walkthrough_manager(qtbot, test_app) as (_, manager, controller):
        test_app.resize(1500, 800)
        controller.publish_runtime("ready")
        qtbot.wait(20)
        for button in test_app.nav_btns[1:]:
            button.hide()
        assert manager.chat_dock is not None
        evidence = assistant_main_window_evidence(
            test_app,
            manager.chat_dock,
            manager.chat_panel,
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


def test_full_window_capture_checks_the_dock_after_the_last_frame(qtbot, test_app):
    with _walkthrough_manager(qtbot, test_app) as (_, manager, controller):
        controller.publish_runtime("ready")
        qtbot.wait(20)

        def capture(widget, key):
            if widget is test_app:
                title = widget.findChild(QLabel, "AssistantDockTitle")
                assert title is not None
                title.setText("Clipped title")
            return key

        notes = walkthrough_capture._capture_phase(
            "assistant_runtime_ready",
            {"assistant_runtime": {"phase": "ready"}},
            manager=manager,
            controller=controller,
            capture_screenshot=capture,
            record_phase=lambda phase, target, observations: observations,
        )
        assert notes["assistant_dock"]["title_text"] == "Clipped title"
        assert not notes["assistant_main_window"]["geometry_passed"]


def _analysis_state(*, visualization=False):
    return {
        "training": {"finished_run_count": 1},
        "evaluation": {"available": True},
        "visualization": {"available": visualization},
    }


def test_state_backed_assistant_response_only_claims_observed_backend_truth():
    response = build_state_backed_assistant_response(
        SimpleNamespace(ok=True), _analysis_state()
    )

    assert response.command_ok is True
    assert response.claims == ("training_complete", "evaluation_available")
    assert "training has finished" in response.text.lower()
    assert "evaluation results are available" in response.text.lower()
    assert "visualization" not in response.text.lower()


def test_failed_state_query_never_renders_success_language() -> None:
    response = build_state_backed_assistant_response(
        SimpleNamespace(ok=False), _analysis_state(visualization=True)
    )

    assert response.command_ok is False
    assert response.claims == ()
    lowered = response.text.lower()
    for forbidden in ("complete", "finished", "available", "ready", "success"):
        assert forbidden not in lowered


def _claim_phase(state, *, ok, text, claims):
    evidence = {
        "command_result": {"ok": ok, "command": "query_state"},
        "claims": claims,
        "response_text": text,
    }
    return {
        "phase": "assistant_successful_tool_result",
        "visible_text": [text],
        "workflow_state": state,
        "notes": {"assistant_claims": evidence},
    }


def test_assistant_claim_review_compares_claims_with_recorded_backend_state():
    state = _analysis_state()
    response = build_state_backed_assistant_response(SimpleNamespace(ok=True), state)
    phase = _claim_phase(
        state, ok=response.command_ok, text=response.text, claims=list(response.claims)
    )
    assert (
        build_assistant_claim_contract_review(_AssistantPhases([phase]))["passed"]
        is True
    )

    phase["workflow_state"]["evaluation"]["available"] = False
    review = build_assistant_claim_contract_review(_AssistantPhases([phase]))

    assert review["passed"] is False
    assert "evaluation_available" in "; ".join(review["findings"])


def test_assistant_claim_review_rejects_failed_command_with_success_copy():
    phase = _claim_phase(
        {},
        ok=False,
        text="Training is complete. Evaluation is ready.",
        claims=["training_complete"],
    )
    review = build_assistant_claim_contract_review(_AssistantPhases([phase]))

    assert review["passed"] is False
    findings = "; ".join(review["findings"]).lower()
    assert "failed" in findings
    assert "success language" in findings


@pytest.mark.parametrize(
    ("field", "damage", "expected"),
    [
        ("save_observed", False, "settings save"),
        ("selected_model", "microsoft/Phi-4-mini-instruct", PRIMARY_LOCAL_MODEL_ID),
        ("runtime_sequence", ["failed", "ready"], "failed -> loading -> ready"),
    ],
)
def test_settings_recovery_requires_real_save_and_runtime_sequence(
    field, damage, expected
):
    recovery = {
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
    phase = {
        "phase": "assistant_runtime_ready",
        "notes": {"assistant_settings_recovery": recovery},
    }
    assert (
        build_assistant_settings_recovery_review(_AssistantPhases([phase]))["passed"]
        is True
    )
    recovery[field] = damage
    review = build_assistant_settings_recovery_review(_AssistantPhases([phase]))
    assert review["passed"] is False
    assert expected in "; ".join(review["findings"])


def test_duplicate_runtime_phases_fail_and_preserve_signal_evidence_order():
    names = [
        "assistant_runtime_ready",
        "assistant_runtime_idle",
        "assistant_runtime_ready",
    ]
    rows = [{"phase": name, "notes": {}} for name in names]
    reviews = build_assistant_contract_reviews([{"phase": "app_startup"}, *rows])
    runtime = reviews["assistant_runtime_contract_review"]
    assert not runtime["passed"]
    assert "assistant runtime contract requires one ready phase" in runtime["findings"]
    assert runtime["checked_phases"] == 1
    signals = reviews["assistant_signal_path_review"]
    assert signals["checked_phases"] == len(names)
    assert [issue.split()[0] for issue in signals["findings"]] == names


@contextmanager
def _walkthrough_manager(qtbot, window=None):
    """Close the runtime before pytest-qt starts tearing down its window."""
    if window is None:
        window = QMainWindow()
        qtbot.addWidget(window)
        manager = AgentManager(window, Study())
        manager.init_ui()
    else:
        window.init_agent()
        manager = window.agent_manager
        assert manager is not None
        assert manager.chat_dock is not None
        manager.chat_dock.show()
    try:
        yield window, manager, install_walkthrough_assistant(manager)
    finally:
        manager.close()
        qtbot.waitUntil(lambda: manager.assistant_runtime.state.value == "closed")


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (
            ASSISTANT_NORMAL_REQUEST,
            "I can help interpret EEG data and prepare a training-ready dataset.",
        ),
        (ASSISTANT_CLARIFICATION_REQUEST, ASSISTANT_WORKFLOW_CLARIFICATION_MESSAGE),
        (
            ASSISTANT_BLOCKED_REQUEST,
            "Start a new session before importing another dataset into this completed workflow.",
        ),
    ],
)
def test_walkthrough_request_traverses_real_agent_manager_and_qt_signals(
    qtbot, prompt, expected
):
    with _walkthrough_manager(qtbot) as (_, manager, controller):
        replies = []
        controller.response_presentation_ready.connect(replies.append)
        controller.publish_runtime("ready")
        drive_assistant_request(manager, prompt)
        assert manager.chat_controller.messages == [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": expected},
        ]
        (response,) = replies
        assert isinstance(response, AssistantResponsePresentation)
        assert not hasattr(response, "actions")


@pytest.mark.parametrize(
    "text", [ASSISTANT_CONFIRM_CONFIRMATION_REQUEST, ASSISTANT_EXISTING_UI_REQUEST]
)
def test_walkthrough_controller_rejects_stale_and_duplicate_resolutions(text):
    # Bypass the runtime's own stale-request filter to exercise the receiver.
    controller = WalkthroughAssistantController()
    requests, replies, terminals = [], [], []
    controller.confirmation_requested.connect(requests.append)
    controller.panel_navigation_requested.connect(requests.append)
    controller.response_presentation_ready.connect(replies.append)
    controller.turn_finished.connect(terminals.append)
    turn = AssistantTurnCorrelation(generation=1, turn_id=1)
    controller.handle_user_turn(AssistantTurnRequest(correlation=turn, text=text))
    (request,) = requests
    if text == ASSISTANT_CONFIRM_CONFIRMATION_REQUEST:
        approved = AgentConfirmationResolution.for_request(
            request, status=AgentConfirmationResolutionStatus.APPROVED
        )
        controller.on_user_confirmation_resolved(replace(approved, request_id="stale"))
        assert not replies and not terminals
        for _ in range(2):
            controller.on_user_confirmation_resolved(approved)
    else:
        stale = replace(request, correlation=replace(turn, turn_id=2))
        controller.on_panel_navigation_resolved(stale, True)
        assert not replies and not terminals
        for _ in range(2):
            controller.on_panel_navigation_resolved(request, True)
    assert len(replies) == len(terminals) == 1
    assert terminals[0].correlation == turn


@pytest.mark.parametrize("accepted", [True, False])
def test_walkthrough_navigation_reaches_real_main_window_once(
    qtbot, test_app, qapp, monkeypatch, accepted
):
    with _walkthrough_manager(qtbot, test_app) as (_, manager, controller):
        terminals, requests, handoffs = [], [], []
        controller.turn_finished.connect(terminals.append)
        controller.panel_navigation_requested.connect(requests.append)
        controller.workflow_ui_handoff_requested.connect(handoffs.append)
        runtime = manager.assistant_runtime
        resolve = runtime.resolve_panel_navigation

        def acknowledge(request, *, success):
            return resolve(request, success=success and accepted)

        monkeypatch.setattr(runtime, "resolve_panel_navigation", acknowledge)
        controller.publish_runtime("ready")
        drive_assistant_request(manager, ASSISTANT_EXISTING_UI_REQUEST)
        qtbot.waitUntil(lambda: len(terminals) == 1)
        assert not handoffs
        (request,) = requests
        assert isinstance(request, AssistantPanelNavigationRequest)
        assert request.target is AssistantPanelTarget.EVALUATION
        assert test_app.stack.currentWidget() is test_app.evaluation_panel
        assert test_app.evaluation_panel.isVisible()
        assert terminals[0].correlation == request.correlation
        assert terminals[0].outcome == (
            "completed" if accepted else "panel_navigation_failed"
        )
        assert manager.chat_controller.messages[-1]["content"] == (
            "Opened Evaluation panel."
            if accepted
            else "The Evaluation view could not be opened."
        )
        assert not resolve(request, success=True).accepted
        qapp.processEvents()
        assert len(terminals) == 1


def test_walkthrough_capture_records_actual_navigation_and_scripted_confirmation(
    qtbot, test_app, qapp, monkeypatch
):
    with _walkthrough_manager(qtbot, test_app) as (_, manager, controller):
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

        # PyQt6 stubs omit the connection type. Queued delivery is what this case exercises.
        relay.received.connect(queue_release, Qt.ConnectionType.QueuedConnection)  # pyright: ignore[reportCallIssue]
        monkeypatch.setattr(controller, "turn_finished", relay.received)
        confirmations = []
        controller.confirmation_requested.connect(confirmations.append)
        captured = {}

        def record_phase(name: str, notes: walkthrough_capture.PhaseNotes):
            phase_notes = notes() if callable(notes) else notes
            captured[name] = phase_notes["assistant_interaction"]
            return {"phase": name, "notes": phase_notes}

        controller.publish_runtime("ready")
        walkthrough_capture._capture_confirmation_interactions(
            qapp,
            manager,
            controller,
            record_phase,
            lambda _target, _key: "card.png",
        )

        assert len(confirmations) == 2
        for count, decision in enumerate(("cancelled", "confirmed")):
            request = confirmations[count]
            assert isinstance(request, AgentConfirmationRequest)
            assert request.parameter_rows == ()
            assert request.description == "Reset preprocessing to the loaded raw data."
            assert request.destructive
            confirmation = captured[f"assistant_confirmation_{decision}"]
            assert confirmation["card_request_id"] == request.request_id
            assert confirmation["command_name"] == "reset_preprocessing"
            assert confirmation["execution_evidence"] == "scripted_presentation_only"
            assert confirmation["confirmed_execution_count"] == count
            assert len(confirmation["terminal_messages"]) == 1
        assert captured["assistant_confirmation_confirmed"]["terminal_messages"] == [
            ASSISTANT_CONFIRMED_TERMINAL_MESSAGE
        ]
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


def test_runtime_semantics_traverse_agent_manager_qt_signals(qtbot):
    with _walkthrough_manager(qtbot) as (window, manager, controller):
        panel = manager.chat_panel
        assert panel is not None
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        window.show()
        assert manager.chat_dock is not None
        manager.chat_dock.show()
        app.processEvents()
        phases: list[dict[str, Any]] = []

        def record(phase_name: str) -> dict[str, Any]:
            app.processEvents()
            runtime = assistant_runtime_evidence(panel)
            phases.append(
                {"phase": phase_name, "notes": {"assistant_runtime": runtime}}
            )
            return runtime

        controller.publish_runtime("idle")
        record("assistant_runtime_idle")
        controller.publish_runtime("loading")
        record("assistant_runtime_loading")
        controller.publish_runtime_failure()
        record("assistant_runtime_failed")
        controller.publish_runtime("loading", activation_id=0)
        controller.publish_runtime("loading", activation_id=0)
        recovery = record("assistant_runtime_recovery_loading")
        controller.publish_runtime("ready", activation_id=0)
        record("assistant_runtime_ready")

        review = build_assistant_runtime_contract_review(_AssistantPhases(phases))

        assert review["passed"] is True, review["findings"]
        assert recovery["inline_state_title"] == "Retrying local assistant"
        assert recovery["setup_action_visible"] is False
        assert recovery["panel_processing"] is False


def test_walkthrough_processing_request_shows_workflow_feedback(qtbot):
    with _walkthrough_manager(qtbot) as (_, manager, controller):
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
        assert manager.assistant_runtime.turn_in_flight
        assert len(manager.chat_controller.messages) == 1
        controller.complete_stop()
        qtbot.waitUntil(lambda: not manager.assistant_runtime.turn_in_flight)
        assert not manager.chat_controller.is_processing
        assert len(manager.chat_controller.messages) == 2
        assert (
            manager.chat_controller.messages[-1]["content"] == ASSISTANT_STOPPED_MESSAGE
        )


def test_capture_named_settles_layout_before_recording(
    qtbot, tmp_path, monkeypatch
) -> None:
    widget = QLabel("Pending")
    qtbot.addWidget(widget)
    widget.resize(420, 760)
    widget.show()
    capture = rendering.capture_widget
    calls: list[str] = []

    def relayout():
        widget.setText("Walkthrough screenshot")
        calls.append("settle")

    def record(target, path):
        calls.append("capture")
        assert target is widget
        assert widget.text() == "Walkthrough screenshot"
        return capture(target, path)

    monkeypatch.setattr(rendering, "capture_widget", record)
    QTimer.singleShot(0, relayout)
    readiness = {}
    result = capture_named(
        widget, tmp_path, "assistant_failed", frame_readiness=readiness
    )
    assert calls == ["settle", "capture"]
    assert result.endswith(SCREENSHOT_NAMES["assistant_failed"])
    assert readiness[Path(result)]["stable"]
    assert not is_nearly_black(Path(result))


@pytest.mark.parametrize("raises", [True, False])
def test_shutdown_during_walkthrough_failure_preserves_both_causes(
    qapp, tmp_path, monkeypatch, raises
):
    close = walkthrough_module.observe_window_close

    def fail_capture(*args):
        raise RuntimeError("first paint failed")

    def report_close_failure(*args, **kwargs):
        close(*args, **kwargs)
        if raises:
            raise RuntimeError("close hook failed")
        return {"ok": False}

    monkeypatch.setattr(
        walkthrough_module, "settle_window_geometry_for_capture", fail_capture
    )
    monkeypatch.setattr(
        walkthrough_module, "observe_window_close", report_close_failure
    )
    payload = walkthrough_module.capture_walkthrough(qapp, tmp_path)
    assert payload["status"] == "failed"
    assert "first paint failed" in payload["failure_reason"]
    assert ("close hook failed" if raises else "shutdown") in payload["failure_reason"]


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

    def capture_review():
        payload = walkthrough_module.capture_walkthrough(qapp, tmp_path)
        return payload["ui_quality_review"]

    first = capture_review()
    assert first["frame_readiness_coverage"]
    readiness = first["screenshot_review"][0]["frame_readiness"]
    assert readiness["stable"]
    assert readiness["required_regions"] == ["Complete widget"]

    second = capture_review()
    previous, current = second["screenshot_review"]
    assert previous["nonblank"] and previous["frame_readiness"] == {}
    assert current["frame_readiness"]["consecutive_complete_frames"] == 2
    assert not second["frame_readiness_coverage"]

    # The same filename qualifies again once this run measures its two frames.
    third = capture_review()
    assert third["frame_readiness_coverage"]
    assert caller_window.isVisible()
    assert all(not widget.isVisible() for widget in captured_widgets)

    # The caller still owns a working Qt event loop after the final capture.
    timer = QTimer()
    timer.setSingleShot(True)
    with qtbot.waitSignal(timer.timeout, timeout=500):
        timer.start(0)


@pytest.mark.parametrize(
    ("field", "damage"),
    [
        ("max_changed_pixel_ratio", 0.13),
        ("required_regions", [None]),
        ("reference_validated", True),
        ("reference_comparison_count", False),
        ("consecutive_complete_frames", 2.0),
    ],
)
def test_live_review_rejects_invalid_frame_measurements(tmp_path, field, damage):
    screenshot = tmp_path / "frame.png"
    image = Image.new("RGB", (100, 40))
    ImageDraw.Draw(image).rectangle((20, 10, 80, 30), fill="white")
    image.save(screenshot)
    readiness = frame_readiness_payload(
        changed_pixel_ratio=0.01, required_regions=["main navigation"]
    )

    def review():
        return build_ui_quality_review(
            [], {"main": str(screenshot)}, {screenshot: readiness}
        )

    assert review()["frame_readiness_coverage"]
    readiness[field] = damage
    assert not review()["frame_readiness_coverage"]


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
        first, second, max_changed_pixel_ratio=1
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


@pytest.fixture
def capture_dock(qtbot, monkeypatch, tmp_path):
    window = QMainWindow()
    qtbot.addWidget(window)
    window.resize(640, 420)
    window.setCentralWidget(QWidget(window))
    dock = QDockWidget("Assistant", window)
    dock.setWidget(QWidget(dock))
    dock.setMinimumWidth(180)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    window.show()
    qtbot.wait(0)

    def capture(direct_color, *, composed_color=None, scale=1):
        direct = QPixmap(dock.size())
        direct.fill(QColor(direct_color))
        composed = QPixmap()
        if composed_color:
            composed = QPixmap(window.size() * scale)
            composed.setDevicePixelRatio(scale)
            composed.fill(QColor("#101418"))
            with QPainter(composed) as painter:
                painter.fillRect(dock.geometry(), QColor(composed_color))

        def read_surface(widget):
            assert widget in (window, dock)
            return composed if widget is window else direct

        monkeypatch.setattr(rendering, "_grab_capture_surface", read_surface)
        assert direct.toImage().pixelColor(0, 0) == QColor(direct_color)
        output = tmp_path / "dock.png"
        _grab_widget_to_path(dock, output)
        with Image.open(output) as image:
            assert image.size == (dock.width() * scale, dock.height() * scale)
            return image.convert("RGB").getpixel((image.width // 2, image.height // 2))

    return capture


def test_docked_widget_capture_crops_composed_main_window_with_dpr(capture_dock):
    center = capture_dock("#000000", composed_color="#2ac780", scale=2)
    assert center == QColor("#2ac780").getRgb()[:3]


def test_docked_widget_capture_falls_back_when_composed_grab_is_null(capture_dock):
    assert capture_dock("#d34dba") == QColor("#d34dba").getRgb()[:3]


@pytest.mark.parametrize(
    "duplicate,wrong_step", [(False, False), (False, True), (True, False), (True, True)]
)
def test_data_import_visual_evidence_checks_pixels_and_step_independently(
    tmp_path, duplicate, wrong_step
):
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

    # Keep distinct filenames even when an earlier frame was accidentally reused.
    if duplicate:
        Path(phases[-1]["screenshot"]).write_bytes(
            Path(phases[0]["screenshot"]).read_bytes()
        )
    if wrong_step:
        phases[-1]["notes"]["active_step"] = "Match Labels"
    if duplicate and wrong_step:
        phases = [phases[0], phases[-1]]

    failures = _data_import_visual_evidence_failures(phases)
    assert len(failures) == int(duplicate) + int(wrong_step)
    assert (
        any("expected Review and Import" in failure for failure in failures)
        == wrong_step
    )
    assert (
        "Data Import walkthrough step screenshots are duplicated" in failures
    ) == duplicate


def _save_grab(widget: QWidget, path: Path) -> Path:
    assert widget.grab().save(str(path))
    return path


def _show_and_grab(qtbot, widget: QWidget, path: Path) -> Path:
    widget.show()
    qtbot.wait(20)
    return _save_grab(widget, path)


@pytest.fixture
def import_wizard(qtbot):
    from scripts.validation.data_import_capture_fixtures import main_dialog

    wizard = main_dialog()
    qtbot.addWidget(wizard)
    with qtbot.waitExposed(wizard):
        wizard.show()
    return wizard


def test_step_navigation_pixel_guard_rejects_unpainted_label(import_wizard, tmp_path):
    wizard = import_wizard
    path = _save_grab(wizard, tmp_path / "stepper.png")
    assert _assert_step_navigation_rendered(wizard, path) == [
        "Import Review stepper",
        "Import Review summary",
        "Import footer",
    ]

    first = wizard.step_labels[0]
    origin = first.mapTo(wizard, QPoint())
    with Image.open(path) as frame:
        scale = frame.width / wizard.width()
        bounds = (
            int(origin.x() * scale),
            int(origin.y() * scale),
            int((origin.x() + first.width()) * scale),
            int((origin.y() + first.height()) * scale),
        )
        painted = frame.convert("RGB")
    for fill, outline in (("#1e1e1e", None), ("#23303a", None), ("#23303a", "#5b7db1")):
        damaged = painted.copy()
        ImageDraw.Draw(damaged).rectangle(bounds, fill=fill, outline=outline)
        damaged.save(path)
        with pytest.raises(RuntimeError, match="not fully rendered"):
            _assert_step_navigation_rendered(wizard, path)


def test_import_review_primary_must_match_active_step(import_wizard, qapp, tmp_path):
    wizard = import_wizard

    def check():
        path = _save_grab(wizard, tmp_path / "footer.png")
        _assert_step_navigation_rendered(wizard, path)

    wizard.next_button.setText("Next: Match Labels")
    with pytest.raises(RuntimeError, match="stale primary action"):
        check()
    wizard.next_button.hide()
    wizard.apply_button.show()
    with pytest.raises(RuntimeError, match="stale primary action"):
        check()

    walkthrough_module.show_dialog_step(wizard, "Review and Import")
    for action in ("Import EEG Data", "Confirm and Import", "Apply Remap"):
        wizard.apply_button.setText(action)
        check()


@pytest.mark.parametrize("missing", ["step", "title", "cancel", "primary"])
def test_step_navigation_contract_rejects_missing_expected_controls(
    import_wizard, tmp_path, missing
):
    wizard = import_wizard
    if missing == "step":
        wizard.step_labels = wizard.step_labels[:-1]
    elif missing == "title":
        (title,) = (
            label
            for label in wizard.findChildren(QLabel, "DataImportPanelTitle")
            if label.isVisibleTo(wizard)
        )
        title.hide()
    elif missing == "cancel":
        wizard.cancel_button.hide()
    else:
        wizard.next_button.hide()
    path = _save_grab(wizard, tmp_path / f"missing-{missing}.png")
    with pytest.raises(RuntimeError):
        _assert_step_navigation_rendered(wizard, path)


def test_import_review_rejects_missing_step_navigation_owner(qtbot, tmp_path) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.setObjectName("DataImportWizardDialog")
    widget.resize(400, 200)
    widget.show()
    screenshot = _save_grab(widget, tmp_path / "missing-import-navigation.png")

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
    complete = _show_and_grab(qtbot, widget, tmp_path / "complete-navigation.png")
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


def _paint_root(qtbot, *, size: tuple[int, int] | None = None) -> QWidget:
    root = QWidget()
    qtbot.addWidget(root)
    if size is not None:
        root.resize(*size)
    root.setStyleSheet("background: #202020;")
    return root


def _check_painted(root: QWidget, frame: Path, control: QWidget, name: str) -> None:
    rendering._assert_text_controls_rendered(root, frame, [control], surface_name=name)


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
    root = _paint_root(qtbot)
    label = QLabel("Interpretation summary is ready for review.", root)
    label.setContentsMargins(32, 4, 24, 4)
    label_width = label.fontMetrics().horizontalAdvance(label.text()) + 56 + 16
    label.setGeometry(30, 30, label_width, 44)
    root.resize(label_width + 60, 120)
    label.setAlignment(alignment | Qt.AlignmentFlag.AlignVCenter)
    label.setStyleSheet("color: #f2f2f2; background: #303030;")
    screenshot = _show_and_grab(qtbot, root, tmp_path / f"aligned-{alignment.name}.png")

    _check_painted(root, screenshot, label, "Aligned interpretation summary")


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

    monkeypatch.setattr(rendering, "QTextLayout", reject_device_independent_layout)

    probes = rendering._label_text_line_probes(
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
    root = _paint_root(qtbot, size=(460, 230))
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
    screenshot = _show_and_grab(qtbot, root, tmp_path / "word-wrap-and-clipped.png")
    _check_painted(root, screenshot, wrapped, "Wrapped interpretation summary")

    with pytest.raises(RuntimeError, match=r"clipped|text width painted"):
        _check_painted(root, screenshot, clipped, "Clipped interpretation summary")


@pytest.mark.usefixtures("capture_cli_style")
def test_text_paint_guard_validates_icon_only_controls_by_icon_and_accessible_name(
    qtbot,
    tmp_path,
) -> None:
    root = _paint_root(qtbot, size=(100, 80))
    button = QToolButton(root)
    button.setObjectName("AssistantSendButton")
    button.setText("Send")
    button.setAccessibleName("Send")
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
    style = root.style()
    assert style is not None
    button.setIcon(style.standardIcon(QStyle.StandardPixmap.SP_ArrowForward))
    button.setGeometry(30, 20, 38, 38)
    screenshot = _show_and_grab(qtbot, root, tmp_path / "icon-only-control.png")

    _check_painted(root, screenshot, button, "Assistant primary action")

    button.setIcon(QIcon())
    with pytest.raises(RuntimeError, match="not perceivable"):
        _check_painted(root, screenshot, button, "Assistant primary action")

    transparent = QPixmap(18, 18)
    transparent.fill(Qt.GlobalColor.transparent)
    button.setIcon(QIcon(transparent))
    qtbot.wait(20)
    transparent_screenshot = _save_grab(
        root, tmp_path / "transparent-icon-only-control.png"
    )
    with pytest.raises(RuntimeError, match="not visibly painted"):
        _check_painted(root, transparent_screenshot, button, "Assistant primary action")


def test_main_window_rejects_missing_navigation_owner(qtbot, tmp_path) -> None:
    window = QMainWindow()
    qtbot.addWidget(window)
    window.resize(400, 200)
    window.show()
    screenshot = _save_grab(window, tmp_path / "missing-main-navigation.png")

    with pytest.raises(RuntimeError, match="missing navigation"):
        _assert_main_navigation_rendered(window, screenshot)


def _show_right_panel(qtbot, *controls: QWidget) -> QWidget:
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.resize(420, 260)
    sidebar = QWidget(widget)
    sidebar.setObjectName("RightPanel")
    sidebar.setGeometry(150, 10, 250, 230)
    layout = QVBoxLayout(sidebar)
    for control in controls:
        layout.addWidget(control)
    layout.addStretch()
    widget.show()
    qtbot.wait(20)
    return widget


def test_workflow_sidebar_guard_requires_visible_painted_action(
    qtbot, tmp_path
) -> None:
    action = QPushButton("Import Data")
    action.setStyleSheet(
        "background: #3a3a3a; color: #d8d8d8; border: none; "
        "padding-left: 12px; text-align: left;"
    )
    widget = _show_right_panel(qtbot, action)

    complete = _save_grab(widget, tmp_path / "sidebar-complete.png")
    assert _assert_right_panels_rendered(widget, complete) == ["Workflow sidebar"]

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
    widget = _show_right_panel(
        qtbot, QLabel("Aggregate Information"), QLabel("Total Files    3")
    )

    screenshot = _save_grab(widget, tmp_path / "read-only-right-panel.png")

    _assert_right_panels_rendered(widget, screenshot)


@pytest.mark.parametrize("hidden_panel", [False, True])
def test_right_panel_guard_accepts_compact_main_window_layout(
    qtbot,
    tmp_path,
    hidden_panel,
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
    if hidden_panel:
        sidebar = QWidget(central)
        sidebar.setObjectName("RightPanel")
        sidebar.hide()
    screenshot = _show_and_grab(qtbot, window, tmp_path / "compact-main-window.png")

    assert _assert_right_panels_rendered(window, screenshot) == []
    compact_navigation.hide()
    with pytest.raises(RuntimeError, match="missing its workflow sidebar"):
        _assert_right_panels_rendered(window, screenshot)


@pytest.fixture
def ready_chat(qtbot, chat_panel):
    chat_panel.set_runtime_state("ready")
    chat_panel.resize(440, 680)
    chat_panel.show()
    qtbot.wait(20)
    return chat_panel


@pytest.mark.usefixtures("capture_cli_style")
def test_assistant_loading_guard_requires_composer_and_send_to_be_painted(
    ready_chat,
    tmp_path,
) -> None:
    panel = ready_chat
    complete = _save_grab(panel, tmp_path / SCREENSHOT_NAMES["assistant_empty"])
    with patch.object(Image, "open", wraps=Image.open) as decoded:
        regions = rendering._assert_capture_frame_rendered(panel, complete)
    assert regions == ["Assistant composer", "Assistant activity", "Assistant feedback"]
    decoded.assert_called_once_with(complete)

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
    qtbot, tmp_path, ready_chat
):
    ready_chat.set_turn_activity(
        ChatTurnPresentation(
            phase=ChatTurnPresentationPhase.WORKING,
            primary_status="Working",
            step="Preparing the dataset",
            cancelability=ChatTurnCancelability.NOT_CANCELLABLE,
        )
    )
    assert ready_chat.send_btn.text() == "Working"
    ready_chat.send_btn.setText("Send")
    qtbot.wait(20)
    screenshot = _save_grab(
        ready_chat, tmp_path / "assistant-processing-stale-send.png"
    )
    with pytest.raises(RuntimeError, match="expected Working"):
        _assert_assistant_dock_rendered(ready_chat, screenshot)


def test_assistant_processing_guard_accepts_typed_waiting_action(
    qtbot, tmp_path, ready_chat
):
    ready_chat.set_turn_activity(
        ChatTurnPresentation(
            phase=ChatTurnPresentationPhase.WAITING,
            primary_status="Waiting for your decision",
            step="Use the open confirmation to continue or cancel",
            cancelability=ChatTurnCancelability.NOT_CANCELLABLE,
            cancelability_text="Use the open confirmation to continue or cancel.",
        )
    )
    qtbot.wait(20)
    assert ready_chat.send_btn.text() == "Waiting"
    screenshot = _save_grab(ready_chat, tmp_path / "assistant-processing-waiting.png")
    _assert_assistant_dock_rendered(ready_chat, screenshot)


@pytest.mark.usefixtures("capture_cli_style")
def test_assistant_empty_capture_requires_visible_suggestions(qtbot, tmp_path):
    dock = QDockWidget()
    qtbot.addWidget(dock)
    panel = ChatPanel()
    dock.setWidget(panel)
    panel.set_runtime_state("ready")
    dock.resize(420, 680)
    dock.show()
    for card in panel.suggestion_prompt_buttons:
        card.hide()
    screenshot = _save_grab(dock, tmp_path / SCREENSHOT_NAMES["assistant_empty"])
    with pytest.raises(RuntimeError, match="visible suggestion cards"):
        _assert_assistant_dock_rendered(dock, screenshot)


def test_publishing_preserves_references_to_a_sibling_capture(tmp_path):
    staging = tmp_path / "run"
    destination = tmp_path / "current"
    sibling = str(tmp_path / "run-original" / "source.fif")
    result = report.relocate_artifact_payload(
        {"directory": str(staging), "paths": [str(staging / "frame.png"), sibling]},
        staging,
        destination,
    )
    assert result == {
        "directory": str(destination),
        "paths": [str(destination / "frame.png"), sibling],
    }


@pytest.mark.parametrize(
    ("latest_path", "retained_dir"),
    [
        ("walkthrough", "walkthrough-runs"),
        ("human-like-walkthrough-runs/current", "human-like-walkthrough-runs"),
    ],
)
@pytest.mark.parametrize("status", ["passed", "failed"])
def test_unverified_run_keeps_previous_success_and_publishes_failure(
    tmp_path, latest_path, retained_dir, status, source_identity_snapshot, monkeypatch
):
    latest = tmp_path / latest_path
    latest.mkdir(parents=True)
    (latest / "old.png").write_bytes(b"old-screenshot")
    (latest / "human-like-walkthrough.json").write_text("old report", encoding="utf-8")
    staging = tmp_path / ".walkthrough-staging"
    staging.mkdir()
    current = staging / "new.png"
    current.write_bytes(b"new-screenshot")
    payload = {
        "status": status,
        "screenshots": {"new": str(current)},
        "shutdown_snapshot": _shutdown_snapshot("test-close"),
        "phases": [],
        "pass_fail_summary": {"passed": status == "passed", "failed_checks": []},
    }
    rename = Path.replace

    def reject_live_staging_rename(path, target):
        if path == staging:
            raise PermissionError("live staging directory is still open")
        return rename(path, target)

    monkeypatch.setattr(Path, "replace", reject_live_staging_rename)
    published = publish_artifact_run(
        staging_dir=staging,
        output_dir=latest,
        payload=payload,
        run_id="run-failed",
        source_identity_at_start=source_identity_snapshot,
        source_identity_at_completion=source_identity_snapshot,
        capture_started_at=datetime.now(UTC),
    )

    assert published == tmp_path / retained_dir / "run-failed"
    assert not staging.exists()
    assert (latest / "old.png").read_bytes() == b"old-screenshot"
    assert (latest / "human-like-walkthrough.json").read_text(
        encoding="utf-8"
    ) == "old report"
    assert (published / "new.png").read_bytes() == b"new-screenshot"
    assert not (published / "old.png").exists()
    assert payload["screenshots"]["new"] == str(published / "new.png")
    assert payload["artifact_run"]["screenshot_sha256"]["new"]
    assert payload["artifact_run"]["status"] == payload["status"] == "failed"
    if status == "passed":
        assert "phase sequence" in payload["failure_reason"]


@pytest.fixture(scope="module")
def recorded_workflow(tmp_path_factory, qapp):
    """Capture a real scan, previewed split and confirmed reset once per process."""
    from scripts.validation.training_evidence_fixture import (
        write_training_ready_raw_fif,
    )
    from tests.integration.data_interpretation_support import (
        bandpass_for_training,
        embedded_fif_commands,
        execute_ok,
    )
    from XBrainLab.backend.application import (
        CreateEpochCommand,
        NewSessionCommand,
        get_application_service,
    )

    root = tmp_path_factory.mktemp("split")
    source = write_training_ready_raw_fif(root / "input_raw.fif")
    service = get_application_service(Study())
    try:
        first, *rest = embedded_fif_commands(source)
        scan = execute_ok(service, first)
        execute_ok(service, *rest)
        bandpass_for_training(service)
        execute_ok(service, CreateEpochCommand(t_min=0.0, t_max=0.51, event_ids=None))
        capture = walkthrough_module._Walkthrough(
            qapp, QMainWindow(), service, source, root, {}
        )
        _, handoff = capture._save_split()
        state = walkthrough_module.compact_state(service.get_state())
        reset = execute_ok(service, NewSessionCommand(confirmed=True))
        return {
            "source": source,
            "scan": scan,
            "state": state,
            "split": handoff,
            "fresh": walkthrough_module._fresh_session_after_reset(reset),
        }
    finally:
        service.close()


def test_required_command_payload_reads_serializable_diagnostics(recorded_workflow):
    scan = recorded_workflow["scan"]
    payload = _required_command_payload(scan, "scan_result")
    assert payload["scan_result"]["eeg_files"] == [str(recorded_workflow["source"])]
    assert payload["scan_result"]["scan_id"]
    assert payload["scan_result"]["scan_id"] == scan.state.interpretation.latest_scan_id


@pytest.mark.parametrize(
    ("payload_type", "error"),
    [
        ("scan_result", r"missing required field\(s\): scan_result"),
        (
            "state_snapshot",
            r"scan_source.*expected payload_type 'scan_result'.*state_snapshot",
        ),
    ],
)
def test_required_command_payload_rejects_missing_or_wrong_diagnostics(
    recorded_workflow, payload_type, error, monkeypatch
):
    scan = recorded_workflow["scan"]
    scan_command = replace(scan, diagnostics={"payload_type": payload_type})
    # Runtime-only fields cannot stand in for a missing serializable result.
    monkeypatch.setattr(type(scan), "runtime", scan.diagnostics, raising=False)
    with pytest.raises(RuntimeError, match=error):
        _required_command_payload(scan_command, "scan_result")


def test_failed_walkthrough_cli_publishes_diagnostic_and_source_fingerprint(
    monkeypatch, tmp_path, qapp, capture_cli_style, source_identity_snapshot
):
    output_dir = tmp_path / "walkthrough-runs" / "current"
    source = {**source_identity_snapshot, "dirty": True}
    from scripts.validation.capture_artifacts import source_identity_digest

    source["source_digest"] = source_identity_digest(source)
    failed = {
        "status": "failed",
        "failure_reason": "scan contract failed",
        "screenshots": {},
        "phases": [],
        "pass_fail_summary": {"passed": False},
    }
    monkeypatch.setattr(walkthrough_module, "capture_walkthrough", lambda *_: failed)
    monkeypatch.setattr(
        walkthrough_module, "collect_source_identity", lambda *_, **__: source
    )
    assert walkthrough_module.main(["--output-dir", str(output_dir)]) == 1
    assert not output_dir.exists()
    (report,) = output_dir.parent.glob("*/human-like-walkthrough.json")
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["failure_reason"] == "scan contract failed"
    assert payload["artifact_run"]["source_identity"] == source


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
            capture_started_at=datetime.now(UTC),
            payload={"status": "failed", "screenshots": {}, "phases": []},
            source_identity_at_start=source_identity_snapshot,
            source_identity_at_completion=source_identity_snapshot,
        )
        assert (
            publication_io_path(published / relative).read_bytes() == b"training-result"
        )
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


def test_visible_widget_snapshot_collects_chat_and_button_state(qtbot) -> None:
    widget = QWidget()
    qtbot.addWidget(widget)
    layout = QVBoxLayout(widget)
    bubble_text = QTextBrowser()
    bubble_text.setMarkdown(
        "Choose a file, folder, BIDS root, or saved recipe before I can scan it."
    )
    layout.addWidget(bubble_text)
    entry = QLineEdit()
    entry.setPlaceholderText("Type   a message")
    layout.addWidget(entry)
    layout.addWidget(QLabel("Review   data"))
    combo = QComboBox()
    combo.addItem("Review data")
    layout.addWidget(combo)
    action = QPushButton()
    action.setToolTip("Show   history")
    action.setCheckable(True)
    action.setChecked(True)
    layout.addWidget(action)
    widget.show()

    snapshot = visible_widget_snapshot(widget)
    assert snapshot["button_state"] == [
        {
            "text": "Show history",
            "enabled": True,
            "checked": True,
            "tooltip": "Show history",
        }
    ]
    texts = snapshot["visible_text"]
    assert "Show history" not in texts
    assert "Type a message" in texts
    assert texts.count("Review data") == 1

    assert (
        "Choose a file, folder, BIDS root, or saved recipe before I can scan it."
        in texts
    )


def test_build_pass_fail_summary_requires_all_phases() -> None:
    phases = [{"phase": REQUIRED_PHASES[0], "visible_text": []}]
    summary = build_pass_fail_summary(
        phases, {}, build_ui_quality_review(phases, {}, {})
    )

    assert summary["passed"] is False
    assert "missing phase" in "; ".join(summary["failed_checks"])


@pytest.mark.parametrize(
    ("phase", "key", "command"),
    [
        ("data_interpretation_reapply_recipe", "reapply", "apply_interpretation"),
        ("error_recovery", "recovery_preview", "preview_interpretation"),
    ],
)
def test_workflow_contract_requires_successful_replay_and_recovery(phase, key, command):
    notes = {
        key: {"command": command, "ok": False},
        "blocked_preview": {"ok": False, "error_type": "precondition"},
        "recovery_scan": {"ok": True},
    }
    failures = build_workflow_contract_failures([{"phase": phase, "notes": notes}])
    assert f"{phase} command {command} did not succeed" in failures


def _workflow_rejects(phase, reason):
    return any(reason in issue for issue in build_workflow_contract_failures([phase]))


@pytest.mark.parametrize(
    "retained",
    [
        None,
        {"raw_loaded": True},
        {"has_applied_interpretation": True},
        {"has_recipe": 0},
    ],
)
def test_recipe_replay_requires_a_measured_empty_session(recorded_workflow, retained):
    fresh = recorded_workflow["fresh"]
    assert set(fresh) == {
        "raw_loaded",
        "preprocessed_available",
        "epoch_exists",
        "dataset_available",
        "has_applied_interpretation",
        "has_recipe",
    }
    assert all(value is False for value in fresh.values())
    notes = {"fresh_session": fresh}
    phase = {"phase": "data_interpretation_reload_recipe", "notes": notes}
    assert not _workflow_rejects(phase, "fresh session")
    if retained is None:
        notes.clear()
    else:
        notes["fresh_session"] = fresh | retained
    assert _workflow_rejects(phase, "fresh session")


@pytest.mark.parametrize("decision", ["safe", "needs_confirmation"])
def test_review_decision_determines_whether_unconfirmed_apply_was_probed(decision):
    skipped = {"executed": False, "status": "not_applicable"}
    rejected = {"executed": True, "ok": False, "error_type": "confirmation_required"}
    notes = {"reviewed_validation": {"decision": decision}}
    phase = {"phase": "data_interpretation_apply", "notes": notes}

    def apply_failed():
        return any(
            "unconfirmed Apply" in issue or "confirmation_required Apply" in issue
            for issue in build_workflow_contract_failures([phase])
        )

    assert apply_failed()
    notes["unconfirmed_apply"] = skipped
    assert apply_failed() == (decision == "needs_confirmation")
    notes["unconfirmed_apply"] = {**skipped, "executed": 0}
    assert apply_failed()
    notes["unconfirmed_apply"] = rejected
    assert apply_failed() == (decision == "safe")


@pytest.mark.parametrize(
    ("field", "damage"),
    [
        ("split_specification_fingerprint", "different-preview"),
        ("split_epoch_revision", 8),
        ("generator_exists", 0),
        ("split_preview_summary", {"rows": []}),
        ("generator_exists", True),
    ],
)
def test_saved_split_evidence_matches_the_epoch_state(recorded_workflow, field, damage):
    state = recorded_workflow["state"]
    dataset = state["dataset"]
    assert dataset["split_lifecycle"] == "saved" and not dataset["count"]
    handoff = {
        key: dataset[key]
        for key in (
            "split_spec_saved",
            "split_materialized",
            "generator_exists",
            "split_specification_fingerprint",
            "split_epoch_revision",
            "split_preview_summary",
        )
    }
    handoff["dataset_available"] = dataset["available"]
    assert recorded_workflow["split"] == handoff
    phase = {
        "phase": "epoch_creation",
        "notes": {"split_handoff": handoff},
        "workflow_state": state,
    }
    assert not _workflow_rejects(phase, "split")
    handoff[field] = damage
    assert _workflow_rejects(phase, "split")


@pytest.mark.parametrize(
    "section,field,invalid,reason",
    [
        ("training_wait", "completed", False, "observe training completion"),
        ("training_wait", "completed", "false", "observe training completion"),
        ("training_wait", "finished_run_count", 2, "observe training completion"),
        ("training_wait", "finished_run_count", True, "observe training completion"),
        ("training", "finished_run_count", True, "finish a training run"),
        ("training", "finished_run_count", -1, "finish a training run"),
        ("training", "is_running", True, "finish a training run"),
        ("dataset", "available", "false", "materialize training datasets"),
        ("dataset", "split_materialized", 1, "publish the materialized split"),
    ],
)
def test_workflow_contract_requires_observed_training_completion(
    section, field, invalid, reason
):
    wait = {"completed": True, "finished_run_count": 1}
    state = {
        "dataset": {"available": True, "split_materialized": True},
        "training": {"finished_run_count": 1, "is_running": False},
    }
    phase = {
        "phase": "training_readiness",
        "workflow_state": state,
        "notes": {
            "training": {"command": "configure_training", "ok": True},
            "train": {"command": "train", "ok": True},
            "training_wait": wait,
        },
    }
    assert not _workflow_rejects(phase, "training_readiness")
    observed = wait if section == "training_wait" else state[section]
    observed[field] = invalid
    assert _workflow_rejects(phase, reason)


def test_cpu_isolation_applies_only_to_the_walkthrough_command(monkeypatch):
    script = walkthrough_module.__file__
    inherited = {
        "CUDA_VISIBLE_DEVICES": "0",
        "PYTORCH_NVML_BASED_CUDA_CHECK": "1",
        "OMP_NUM_THREADS": "4",
        "MKL_NUM_THREADS": "3",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    runpy.run_path(script)
    assert {key: os.environ[key] for key in inherited} == inherited

    monkeypatch.setattr(sys, "argv", [script, "--help"])
    with pytest.raises(SystemExit) as cli:
        runpy.run_path(script, run_name="__main__")
    assert cli.value.code == 0
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "-1"
    assert os.environ["PYTORCH_NVML_BASED_CUDA_CHECK"] == "0"
    assert os.environ["OMP_NUM_THREADS"] == os.environ["MKL_NUM_THREADS"] == "1"


def test_walkthrough_stops_before_capture_if_cuda_is_still_visible(
    monkeypatch, tmp_path
):
    import torch

    script = walkthrough_module.__file__
    output = tmp_path / "walkthrough"
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", [script, "--output-dir", str(output)])
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)

    with pytest.raises(RuntimeError, match="requires CPU isolation"):
        runpy.run_path(script, run_name="__main__")
    assert not output.exists()


def test_walkthrough_claim_marks_deterministic_manager_signal_boundary() -> None:
    boundary = claim_boundary()

    assert "CPU-only" in boundary
    assert "AgentManager and Qt signals" in boundary
    assert "not direct ChatController injection" in boundary
    assert "not local-model or tool-call correctness evidence" in boundary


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
    saved = walkthrough_module.inspect_screenshot_artifact(
        path, measure_nonblank=png_frame_is_nonblank
    )
    assert saved["nonblank"] is nonblank


def test_published_pixel_review_uses_the_same_bytes_as_the_digest(
    tmp_path, monkeypatch
):
    key = "main_initial"
    screenshot = tmp_path / SCREENSHOT_NAMES[key]
    blank = Image.new("RGB", (100, 40))
    blank.save(screenshot)
    blank_digest = walkthrough_module.inspect_screenshot_artifact(screenshot)["sha256"]
    painted = blank.copy()
    ImageDraw.Draw(painted).rectangle((20, 10, 80, 30), fill="white")
    read_bytes = Path.read_bytes

    def replace_after_read(path):
        data = read_bytes(path)
        if path == screenshot:
            painted.save(path)
        return data

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    row = {
        "screenshot": key,
        "path": str(screenshot),
        "exists": True,
        "nonblank": True,
        "automated_review": "nonblank",
    }
    payload = {
        "artifact_run": {"screenshot_sha256": {key: blank_digest}},
        "phases": [],
        "screenshots": {key: str(screenshot)},
        "ui_quality_review": {"screenshot_review": [row]},
    }
    valid, reason = report._validate_published_screenshots(payload)
    assert not valid
    assert "pixel evidence" in reason
    assert not is_nearly_black(screenshot)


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
        rendering._assert_region_foreground_content(
            path,
            (0, 0, 640, 480),
            surface_name="Assistant content",
        )


@pytest.mark.parametrize("bounds", [(0, 0, 24, 24), (-10, -10, 36, 36)])
@pytest.mark.parametrize("contrast", [17, 18, -18])
def test_diagonal_glyphs_remain_distinct_at_foreground_threshold(
    tmp_path, contrast, bounds
):
    path = tmp_path / "touching.png"
    image = Image.new("L", (24, 24), 128)
    draw = ImageDraw.Draw(image)
    for offset in (2, 4, 6):
        draw.rectangle((offset, offset, offset + 1, offset + 1), fill=128 + contrast)
    image.save(path)
    expectation = (
        pytest.raises(RuntimeError, match="foreground coverage")
        if contrast == 17
        else nullcontext()
    )
    with expectation:
        rendering._assert_region_foreground_content(path, bounds, surface_name="Glyphs")


@pytest.mark.parametrize("retired", [False, True])
def test_assistant_stage_copy_review_requires_stable_onboarding(retired):
    heading = "Get started with XBrainLab"
    intro = "Choose a prompt or ask your own question."
    old_copy = [
        "How can I help with your EEG workflow?",
        "Current workflow stage: Dataset ready.",
    ]
    phase = {
        "phase": "assistant_empty_state",
        "visible_text": old_copy if retired else [heading, intro],
        "workflow_state": {
            "raw": {"loaded": True},
            "training": {"is_running": False},
            "evaluation": {"finished_runs": 1, "metrics_available": True},
        },
    }
    review = build_assistant_stage_copy_review(_AssistantPhases([phase]))
    if retired:
        assert review["passed"] is False
        assert review["findings"][0]["expected_heading"] == heading
        assert review["findings"][0]["expected_intro"] == intro
    else:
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
        "scripts.validation.human_like_walkthrough.resources.threading.enumerate",
        return_value=[ManagedThread(), _DummyThread()],
    ):
        snapshot = resource_snapshot("after_close")

    assert snapshot["python_threads"] == 2
    assert snapshot["thread_names"] == ["MainThread", "Dummy-7"]
    assert snapshot["live_python_threads"] == 1
    assert snapshot["stale_foreign_thread_names"] == ["Dummy-7"]


@pytest.mark.parametrize(
    ("platform", "window", "screen", "native"),
    [
        ("offscreen", True, True, False),
        ("minimal", True, True, False),
        ("xcb", True, True, False),
        (" OFFSCREEN ", True, True, False),
        ("windows", True, True, True),
        ("windows", False, True, False),
        ("windows", True, False, False),
    ],
)
def test_capture_requires_native_window_and_screen(platform, window, screen, native):
    use_native = _use_native_window_capture(
        is_window=window, platform_name=platform, screen_available=screen
    )
    assert use_native is native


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
    phases = [{"phase": phase} for phase in REQUIRED_PHASES]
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


@pytest.mark.parametrize(
    ("snapshot", "metric", "invalid"),
    [
        (0, "current_rss_kb", False),
        (1, "current_rss_kb", None),
        (1, "qt_active_threads", "unavailable"),
        (1, "live_python_threads", -1),
    ],
)
def test_resource_smoke_rejects_unmeasured_counts(snapshot, metric, invalid):
    notes = [_resource_sample("start"), _resource_sample("after_close")]
    notes[snapshot][metric] = invalid

    summary = build_resource_smoke_summary(notes)

    assert not summary["passed"]
    assert metric in " ".join(summary["failed_checks"])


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


def _native_thread(native_id, name, wait_channel):
    return {"native_id": native_id, "name": name, "wait_channel": wait_channel}


def _cuda_sample(label, records, **observations):
    return _resource_sample(
        label,
        os_ids=[row["native_id"] for row in records],
        os_thread_records=records,
        qt_max_threads=8,
        cuda_runtime_initialized=label == "after_close",
        **observations,
    )


def test_cpu_walkthrough_rejects_new_native_cuda_worker() -> None:
    main = _native_thread(10, "python", "0")
    poller = _native_thread(22, "cuda00004c00014", "do_sys_poll")
    start = _cuda_sample("start", [main], platform_name="linux")
    end = _cuda_sample("after_close", [main, poller], platform_name="linux")
    end["cuda_runtime_initialized"] = False

    summary = build_resource_smoke_summary([start, end])

    assert not summary["passed"]
    assert summary["unexpected_extra_os_thread_ids"] == [22]


def test_resource_smoke_accepts_idle_qt_and_explicit_cuda_runtime_threads() -> None:
    base = [
        _native_thread(10, "python", "0"),
        _native_thread(11, "python", "futex_wait_queue"),
    ]
    extra = [
        _native_thread(21, "Thread (pooled)", "futex_wait_queue"),
        _native_thread(22, "cuda00004800013", "do_sys_poll"),
        _native_thread(23, "pt_autograd_0", "futex_wait_queue"),
        _native_thread(24, "cuda-EvtHandlr", "do_sys_poll"),
    ]
    start = _cuda_sample("start", base, platform_name="linux")
    end = _cuda_sample(
        "after_close",
        base + extra,
        live_ids=[10, 21],
        platform_name="linux",
        python_thread_records=[
            {"native_id": 21, "kind": "_DummyThread", "backed_by_os_thread": True}
        ],
        max_rss_kb=120,
        current_rss_kb=120,
    )
    summary = build_resource_smoke_summary([start, end])

    assert summary["passed"] is True
    assert summary["unexpected_extra_os_thread_ids"] == []
    assert summary["persistent_runtime_os_thread_ids"] == [21, 22, 23, 24]
    assert summary["extra_live_python_thread_native_ids"] == [21]


@pytest.mark.parametrize(
    ("initial", "settled", "wait"),
    [
        ({"os_ids": [10, 11]}, True, False),
        ({"qt_active_threads": 1}, False, False),
        ({"live_ids": [10, 21]}, False, False),
        ({"current_rss_kb": 1_300_100}, False, False),
        ({}, True, True),
        ({}, False, True),
    ],
)
def test_windows_after_close_waits_only_for_native_exit(initial, settled, wait):
    start = _resource_sample("start", platform_name="win32")
    pending = _resource_sample(
        "after_close", platform_name="win32", **{"os_ids": [10, 21], **initial}
    )
    final = (
        _resource_sample("after_close", platform_name="win32") if settled else pending
    )
    with (
        patch.object(
            walkthrough_module, "resource_snapshot", side_effect=[pending, final]
        ),
        patch.object(walkthrough_module, "time") as clock,
    ):
        clock.monotonic.side_effect = [0, 0, 40]
        sample = walkthrough_module._after_close_sample([start])
    assert clock.sleep.called is wait
    assert build_resource_smoke_summary([start, sample])["passed"] is settled


@pytest.mark.parametrize(
    ("options", "accepted"),
    [
        ({}, True),
        ({"wait": "futex_wait_queue"}, True),
        ({"name": "python3.11", "wait": "futex_wait_queue"}, True),
        ({"wait": "do_sys_poll"}, False),
        ({"name": "python", "wait": "0"}, False),
        ({"active": 1}, False),
        ({"name": "native-worker"}, False),
        ({"name": "python-worker"}, False),
        ({"count": 17}, False),
        ({"count": 9, "live": [29], "dummy": True}, True),
    ],
)
def test_linux_dormant_qt_pool_requires_recognized_idle_threads_within_cap(
    options, accepted
):
    summary, ids = _measure_pool(**options)
    assert summary["passed"] is accepted
    assert summary["persistent_runtime_os_thread_ids"] == (ids if accepted else [])
    assert summary["unexpected_extra_os_thread_ids"] == ([] if accepted else ids)
    assert summary["linux_dormant_qt_thread_limit"] == 16


@pytest.mark.parametrize(
    ("options", "accepted"),
    [
        ({"name": None, "count": 8}, True),
        ({"count": 8}, True),
        ({"platform": "linux"}, False),
        ({"platform": "win32"}, False),
        ({"active": 1}, False),
        ({"live": [21]}, False),
        ({"name": "QThread"}, False),
        ({"count": 13, "limit": 16}, False),
    ],
)
def test_only_bounded_anonymous_idle_pools_qualify_on_darwin(options, accepted):
    inputs = {
        "platform": "darwin",
        "name": "",
        "wait": "",
        "baseline": 3 if accepted else 1,
    }
    summary, ids = _measure_pool(**(inputs | options), include_baseline=accepted)
    assert summary["passed"] is accepted
    assert summary["persistent_runtime_os_thread_ids"] == (ids if accepted else [])
    assert summary["limited_introspection_os_thread_ids"] == (ids if accepted else [])
    assert summary["unexpected_extra_os_thread_ids"] == ([] if accepted else ids)
    assert summary["extra_live_python_thread_native_ids"] == options.get("live", [])
    assert summary["limited_introspection_os_thread_limit"] == 12
    assert "reported as limited-introspection evidence" in summary["boundary"]


def _measure_pool(
    *,
    count=6,
    platform="linux",
    name="Thread (pooled)",
    wait="futex_do_wait",
    active=0,
    live=(),
    dummy=False,
    limit=4,
    baseline=7,
    include_baseline=False,
):
    """Grow a known baseline by distinct native IDs. Some Qt workers have Python wrappers."""
    initial = list(range(10, 10 + baseline))
    extra = list(range(21, 21 + count))
    options = {"platform_name": platform, "qt_max_threads": limit}

    def records(ids):
        return [] if name is None else [_native_thread(i, name, wait) for i in ids]

    prior = records(initial) if include_baseline else []
    start = _resource_sample(
        "start", os_ids=initial, os_thread_records=prior, **options
    )
    end = _resource_sample(
        "after_close",
        os_ids=initial + extra,
        os_thread_records=prior + records(extra),
        live_ids=[10, *live],
        python_thread_records=[
            {"native_id": i, "kind": "_DummyThread", "backed_by_os_thread": True}
            for i in live
            if dummy
        ],
        qt_active_threads=active,
        max_rss_kb=120,
        current_rss_kb=120,
        **options,
    )
    return build_resource_smoke_summary([start, end]), extra


@pytest.mark.parametrize(
    "os_thread_name", ["python3.11", "Thread (pooled)", "pt_autograd_0"]
)
def test_resource_smoke_rejects_live_python_worker_with_runtime_name(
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
        after["cuda_runtime_initialized"] = os_thread_name == "pt_autograd_0"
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
    ("thread_names", "persistent_ids", "unexpected_ids"),
    [
        pytest.param(["QThread"], [], [21], id="unattributed-qthread"),
        pytest.param(
            ["cuda-EvtHandlr", "QThread"], [21], [22], id="qthread-with-cuda-marker"
        ),
        pytest.param(["ModelStatusProb"], [21], [], id="model-probe-descendant"),
        pytest.param(
            ["python", "cuda-EvtHandlr"], [22], [21], id="ambiguous-python-poller"
        ),
        pytest.param(
            ["cuda-EvtHandlr", *(f"pt_autograd_{i}" for i in range(22, 54))],
            [],
            list(range(21, 54)),
            id="unbounded-cuda-pool",
        ),
    ],
)
def test_cuda_runtime_does_not_hide_unattributed_or_unbounded_threads(
    thread_names, persistent_ids, unexpected_ids
):
    main = _native_thread(10, "python", "0")
    extra = [
        _native_thread(i, name, "do_sys_poll")
        for i, name in enumerate(thread_names, start=21)
    ]
    summary = build_resource_smoke_summary(
        [_cuda_sample("start", [main]), _cuda_sample("after_close", [main, *extra])]
    )
    assert summary["passed"] is (not unexpected_ids)
    assert summary["persistent_runtime_os_thread_ids"] == persistent_ids
    assert summary["unexpected_extra_os_thread_ids"] == unexpected_ids


def _shutdown_snapshot(attempt, workers=0):
    return {
        "application_closed": True,
        "pre_close_application_idle": True,
        "pre_close_remaining_workers": workers,
        "pre_close_remaining_subprocesses": 0,
        "close_attempt_id": attempt,
    }


def test_walkthrough_resource_finalization_samples_after_qt_cleanup(qapp) -> None:
    payload: dict[str, Any] = {"shutdown_snapshot": _shutdown_snapshot("completed")}
    payload["resource_notes"] = [
        _resource_sample("start", python_threads=1),
        _resource_sample(
            "before_close", python_threads=1, max_rss_kb=150, current_rss_kb=150
        ),
    ]
    sampled = _resource_sample(
        "after_close", python_threads=1, max_rss_kb=160, current_rss_kb=120
    )

    # Require all three actual cleanup passes before sampling, including queued work.
    completed = []
    QTimer.singleShot(0, lambda: completed.append("timer"))

    def sample(label):
        assert label == "after_close"
        assert completed == ["timer"]
        assert passes == ["send", "process", "collect"] * 3
        return sampled

    passes = []
    send_events = qapp.sendPostedEvents
    process_events = qapp.processEvents

    def send():
        send_events()
        passes.append("send")

    def process():
        process_events()
        passes.append("process")

    def observe_collection(phase, info):
        if phase == "stop" and info["generation"] == 2:
            passes.append("collect")

    with (
        patch.object(qapp, "sendPostedEvents", send),
        patch.object(qapp, "processEvents", process),
        patch.object(walkthrough_module, "resource_snapshot", side_effect=sample),
    ):
        gc.callbacks.append(observe_collection)
        try:
            finalized = finalize_walkthrough_after_close(
                qapp, payload, frame_readiness={}, started_at=0.0
            )
        finally:
            gc.callbacks.remove(observe_collection)

    after_close = finalized["resource_notes"][-1]
    assert after_close["label"] == "after_close"
    assert after_close["measurement_boundary"] == (
        "after_walkthrough_return_and_qt_cleanup"
    )
    assert finalized["pass_fail_summary"]["resource_smoke"]["rss_growth_kb"] == 20


@pytest.mark.parametrize("reported_workers", [None, 0, 1, False, 0.0])
def test_hidden_window_needs_its_terminal_shutdown_before_resource_sampling(
    qapp, reported_workers
):
    delivered = []

    class Window(QWidget):
        shutdown_completed = pyqtSignal(object)

        def closeEvent(self, event):
            event.accept()
            if reported_workers is not None:
                QTimer.singleShot(50, self.complete_shutdown)

        def complete_shutdown(self):
            delivered.append(True)
            self.shutdown_completed.emit(
                _shutdown_snapshot("delayed-close", reported_workers)
            )

    window = Window()
    window.show()
    try:
        clean = observe_window_close(qapp, window, timeout_ms=350)["ok"]
        assert clean == (type(reported_workers) is int and reported_workers == 0)
        assert bool(delivered) == (reported_workers is not None)
    finally:
        window.deleteLater()


def test_terminal_delivered_after_close_deadline_cannot_pass(qapp, monkeypatch):
    class Window(QWidget):
        shutdown_completed = pyqtSignal(object)

    window = Window()
    window.show()
    snapshot = _shutdown_snapshot("after-deadline")
    process_events = qapp.processEvents

    def deliver_late_signal():
        window.shutdown_completed.emit(snapshot)
        process_events()

    monkeypatch.setattr(qapp, "processEvents", deliver_late_signal)
    try:
        result = observe_window_close(qapp, window, timeout_ms=25)
        assert result["timed_out"] and not result["ok"]
    finally:
        window.deleteLater()


def test_walkthrough_finalization_preserves_the_root_capture_failure(qapp) -> None:
    payload = {
        "status": "failed",
        "failure_reason": "Screenshot is nearly black: 01-main-initial.png.",
        "claim_boundary": "Automated replay only.",
        "phases": [],
        "screenshots": {},
        "pass_fail_summary": {"passed": False, "failed_checks": []},
    }

    with patch.object(walkthrough_module, "resource_snapshot") as sample_after_close:
        finalized = finalize_walkthrough_after_close(
            qapp, payload, frame_readiness={}, started_at=0.0
        )

    sample_after_close.assert_not_called()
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


@pytest.mark.parametrize(
    ("table", "damage", "failed_check"),
    [
        (
            "metadata",
            {"header_length": 1200, "horizontal_scrollbar_max": 40},
            "fits_panel",
        ),
        (
            "dataset_table",
            {"right_boundary_x": 1120, "right_gap_to_boundary": 220},
            "fills_content_boundary",
        ),
        ("metadata", {"partial_visible_rows": [5]}, "shows_only_complete_rows"),
    ],
)
def test_table_geometry_rejects_each_damaged_measurement(table, damage, failed_check):
    observed = {
        "header_length": 900,
        "viewport_width": 900,
        "horizontal_scrollbar_max": 0,
        "partial_visible_rows": [],
        "table_right_x": 900,
        "right_boundary_x": 900,
        "right_gap_to_boundary": 0,
    }
    phase = {"phase": "dataset_loaded", "notes": {"ui_geometry": {table: observed}}}

    def review():
        return build_ui_quality_review([phase], screenshots={}, frame_readiness={})[
            "table_geometry_review"
        ]

    assert review()["passed"]
    observed.update(damage)
    result = review()
    assert not result["passed"]
    (finding,) = result["findings"]
    assert finding["phase"] == phase["phase"]
    assert finding[failed_check] is False
    assert damage.items() <= finding.items()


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


def test_chat_panel_geometry_reports_latest_bubble_clearance(qtbot, ready_chat) -> None:
    history = ChatController()
    ready_chat.connect_controller(history)
    history.add_agent_message("Assistant response ready.")
    qtbot.wait(30)
    bubble = ready_chat.findChild(MessageBubble)
    assert bubble is not None and bubble.isVisible()
    geometry = chat_panel_geometry(ready_chat)

    assert geometry["visible_bubble_count"] == 1
    assert geometry["latest_message_clear_of_composer"] is True
    assert geometry["panel_height"] == ready_chat.height()
    notes = {
        "assistant_dock": {"visible_message_count": 1, "transcript_message_count": 1},
        "chat_geometry": geometry,
    }
    phases = [{"phase": "assistant_normal_message", "notes": notes}]
    assert build_chat_geometry_review(phases)["passed"]
    composer = ready_chat.control_panel
    composer.move(composer.x(), bubble.mapTo(ready_chat, QPoint()).y())
    notes["chat_geometry"] = chat_panel_geometry(ready_chat)
    assert not build_chat_geometry_review(phases)["passed"]


def test_dataset_page_geometry_includes_aggregate_info_table(test_app) -> None:
    geometry = dataset_page_geometry(test_app)

    assert "dataset_table" in geometry
    assert "aggregate_info" in geometry
    assert len(geometry["aggregate_info"]["rows"]) == 13
    assert geometry["aggregate_info"]["partial_visible_rows"] == []
