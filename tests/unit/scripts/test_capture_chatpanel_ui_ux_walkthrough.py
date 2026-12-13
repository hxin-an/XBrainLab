from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel, QPushButton, QToolButton

from scripts.validation import capture_chatpanel_ui_ux_walkthrough as walkthrough_module
from scripts.validation import run_chatpanel_ui_dpi_gate as dpi_gate
from scripts.validation.capture_chatpanel_ui_ux_walkthrough import (
    ASSISTANT_SETTINGS_SCREEN_FILES,
    DEFAULT_OUTPUT_DIR,
    EXPECTED_SCREEN_FILES,
    README_ARTIFACT,
    SCENARIOS,
    capture_walkthrough,
)
from scripts.validation.chatpanel_capture_contract import (
    capture_passed,
    image_content_evidence,
    render_content_passed,
)
from scripts.validation.human_like_walkthrough import evidence as human_evidence
from XBrainLab.ui.chat.panel import ChatPanel


@pytest.fixture
def restore_capture_application_style(qapp):
    """Keep the capture CLI's Fusion choice out of neighboring widget tests."""
    previous_style = qapp.style().objectName()
    try:
        yield
    finally:
        assert qapp.setStyle(previous_style) is not None
        assert qapp.style().objectName() == previous_style


def test_scenario_contract_covers_required_surfaces_once() -> None:
    assert tuple(spec.filename for spec in SCENARIOS) == EXPECTED_SCREEN_FILES[:-4]
    assert EXPECTED_SCREEN_FILES[-4:] == (
        "main-window-dock-420-response-visible.png",
        "main-window-dock-420-navigation.png",
        "main-window-dock-420-stopping.png",
        "main-window-dock-420-command-running.png",
    )
    assert len({spec.name for spec in SCENARIOS}) == len(SCENARIOS)
    assert len({spec.filename for spec in SCENARIOS}) == len(SCENARIOS)
    responsive_states = {
        (spec.logical_width, spec.review_state)
        for spec in SCENARIOS
        if spec.review_state
    }
    assert {
        (width, state)
        for width in (320, 760, 1280)
        for state in (
            "idle",
            "long_clarification_action",
            "processing_stop",
            "runtime_unavailable",
        )
    }.issubset(responsive_states)
    assert {
        spec.logical_height
        for spec in SCENARIOS
        if spec.logical_width == 320
        and spec.review_state == "long_clarification_action"
    } == {520, 650}
    message_boundaries = next(
        spec for spec in SCENARIOS if spec.review_state == "message_content_boundaries"
    )
    assert message_boundaries.logical_width == 320
    assert message_boundaries.scroll_to_bottom is True
    assert message_boundaries.required_kinds == ("user", "assistant")
    assert DEFAULT_OUTPUT_DIR == (
        walkthrough_module.ROOT / "build" / "dev-artifacts" / "chatpanel-ui-ux"
    )
    assert ASSISTANT_SETTINGS_SCREEN_FILES == (
        "assistant-settings-not-installed.png",
        "assistant-settings-installing.png",
        "assistant-settings-failed.png",
        "assistant-settings-ready.png",
        "assistant-settings-runtime-loading.png",
        "assistant-settings-advanced.png",
        "assistant-settings-disabled.png",
    )


@pytest.mark.parametrize(
    ("available_width", "expected_width"),
    [
        (800, 520),
        (640, 520),
        (533, 485),
    ],
)
def test_assistant_settings_width_respects_the_available_screen_margin(
    available_width,
    expected_width,
) -> None:
    assert walkthrough_module.assistant_settings_capture_width(available_width) == (
        expected_width
    )


@pytest.mark.usefixtures("restore_capture_application_style")
def test_capture_walkthrough_replays_real_widget_and_writes_gate(
    qapp, tmp_path
) -> None:
    payload = capture_walkthrough(qapp, tmp_path)
    current_fingerprint = payload["source_identity"]["source_digest"]

    failed_screens = [
        {
            "name": screen["name"],
            "failures": screen["failures"],
            "failed_buttons": [
                button
                for button in screen["visible_buttons"]
                if not button["text_fits"]
            ],
        }
        for screen in payload["screens"]
        if screen["failures"]
    ]
    if payload["status"] != "passed":
        pytest.fail(
            json.dumps(
                {
                    "failures": payload["failures"],
                    "failed_screens": failed_screens,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    assert payload["failures"] == []
    assert payload["source_fingerprint"] == current_fingerprint
    assert payload["capture_source"] == {
        "fingerprint_at_start": current_fingerprint,
        "fingerprint_at_completion": current_fingerprint,
        "stable": True,
    }
    provenance = payload["runtime_import_provenance"]
    assert provenance["root_matches_capture"] is True
    assert provenance["all_sources_under_root"] is True
    assert all(record["under_root"] for record in provenance["modules"])
    assert payload["native_display_scaling_observed"] is False
    assert payload["render_scale_evidence"] == ("observed_widget_device_pixel_ratio")
    assert payload["render_readiness"] == {
        "required_consecutive_content_frames": 2,
        "normalized_png_color_mode": "RGB",
        "real_widget_capture_method": "QWidget.grab",
        "full_frame_content_check": True,
        "main_window_required_regions": [
            "main_shell",
            "assistant_transcript",
            "assistant_primary_action",
            "assistant_activity_when_visible",
        ],
        "plain_history_restore_check": True,
        "typed_navigation_check": True,
    }
    collapsed_settings = payload["assistant_settings"]["screens"][0]
    assert (
        collapsed_settings["render_content"]["regions"]["heading"][
            "minimum_color_count"
        ]
        == 2
    )
    assert tuple(screen["file"] for screen in payload["screens"]) == (
        EXPECTED_SCREEN_FILES
    )
    screens = {screen["file"]: screen for screen in payload["screens"]}
    multiline = screens["responsive-320-multiline-composer.png"]
    assert multiline["logical_size"][0] == 320
    assert multiline["send_enabled"] is True
    assert multiline["composer_text"].count("\n") == 2
    assert multiline["composer_height"] >= 68
    for width in (320, 420, 760):
        dpi = screens[f"dpi-{width}-message-error-confirmation.png"]
        ordinary = screens[f"ordinary-confirmation-{width}.png"]
        assert dpi["logical_size"][0] == ordinary["logical_size"][0] == width
        assert dpi["message_kinds"] == ["user", "error"]
        for screen, title, primary in (
            (dpi, "Start training", "Confirm"),
            (ordinary, "Compute saliency", "Compute saliency"),
        ):
            assert screen["confirmation"]["visible"] is True
            assert screen["confirmation"]["title"] == title
            assert screen["confirmation"]["actions"] == ("Cancel", primary)
    for screen in [*payload["screens"], *payload["assistant_settings"]["screens"]]:
        assert all(screen["checks"].values()), screen
        path = tmp_path / screen["file"]
        assert path.is_file()
        with Image.open(path) as captured:
            assert list(captured.size) == screen["pixel_size"]
            assert captured.mode == screen["png_color_mode"] == "RGB"
    for screen in payload["screens"]:
        geometry = screen["panel_relative_geometry"]
        for required_control in ("composer", "send"):
            assert geometry[required_control]["inside_panel_on_all_sides"] is True
            assert all(geometry[required_control]["sides"].values()), geometry[
                required_control
            ]

    dock = payload["main_window_dock_walkthrough"]
    assert dock["real_main_window"] is True
    assert dock["real_qdockwidget"] is True
    response_navigation = dock["response_and_navigation"]
    assert response_navigation["before_panel_materialized"] is True
    assert response_navigation["after_panel_materialized"] is True

    first_paint = payload["first_paint_320_contract"]
    for surface in ("standalone", "real_dock"):
        evidence = first_paint[surface]
        assert evidence["paint_events_observed_before_capture"] >= 1
        assert evidence["checks"]["observation_captured_first_paint"] is True

    stored = json.loads((tmp_path / "walkthrough.json").read_text(encoding="utf-8"))
    assert stored["source_fingerprint"] == payload["source_fingerprint"]
    assert stored["capture_source"] == payload["capture_source"]
    assert (
        walkthrough_module._validate_observations(
            stored, current_source_identity=payload["source_identity"]
        )
        == []
    )
    assert capture_passed(stored)
    scale = float(stored["observed_screen_device_pixel_ratio"])
    record = dpi_gate._scale_record(stored, scale, 0)
    assert not record["failures"]
    for content in record["dpi_content"]:
        assert (
            content["image_sha256"] == screens[content["source_file"]]["image_sha256"]
        )
    for key, value in (
        ("status", "failed"),
        ("status", "pending"),
        ("failures", ["damaged"]),
    ):
        assert not capture_passed({**stored, key: value})
    _assert_mutations_fail(stored, tmp_path, payload["source_identity"])
    readme = (tmp_path / README_ARTIFACT).read_text(encoding="utf-8")
    assert "[walkthrough.json](walkthrough.json)" in readme
    for screen in payload["assistant_settings"]["screens"]:
        assert (tmp_path / screen["file"]).is_file()
        assert f"({screen['file']})" in readme


def _assert_mutations_fail(report, tmp_path, source_identity):
    def rejected(expected, *context):
        failures = walkthrough_module._validate_observations(
            report, current_source_identity=source_identity
        )
        assert any(expected.lower() in reason.lower() for reason in failures), (
            *context,
            failures,
        )

    screen = report["screens"][0]
    dock = report["screens"][-1]
    first_paint = report["first_paint_320_contract"]["standalone"]
    dock_paint = report["first_paint_320_contract"]["real_dock"]
    entry = dock_paint["assistant_entry"]
    teardown = report["teardown"]
    metric = report["metric_tab_transition"]
    settings = report["assistant_settings"]["screens"][0]

    navigation = report["main_window_dock_walkthrough"]["response_and_navigation"]
    response = navigation["response_render_content"]

    with pytest.MonkeyPatch.context() as patch:
        patch.delitem(dock_paint, "assistant_entry")
        rejected("real dock first-paint")

    # Forge self-consistent edges while preserving the recorded pass flags.
    for stage, width in (
        ("panel_relative_geometry", -10),
        ("captured_frame_geometry", 0),
    ):
        send = dock_paint[stage]["send"]
        left, top, _, height = send["bounds"]
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(send, "bounds", [left, top, width, height])
            patch.setitem(send["edges"], "right", left + width)
            rejected("real dock first-paint")

    # Change one observation at a time while leaving the saved pass flags intact.
    dock_failure = "real dock first-paint"
    first_failure = "standalone first-paint"
    desktop = "desktop_conversation_states"
    prefs = "Assistant Settings"
    before_geometry = first_paint["panel_relative_geometry"]
    after_geometry = first_paint["captured_frame_geometry"]
    full_frame = screen["render_content"]["full_frame"]
    for owner, key, bad_value, expected in (
        (entry, "right", 100000, "assistant_entry_inside_visible_central_area"),
        (entry, "width", 0, "assistant_entry_text_fits"),
        (entry, "left", -1, "assistant_entry_inside_visible_central_area"),
        (entry, "required_text_width", 10000, "assistant_entry_text_fits"),
        (entry, "dock_left", 0, "assistant_entry_inside_visible_central_area"),
        (entry, "required_text_width", False, "assistant_entry_text_fits"),
        (
            entry,
            "right",
            entry["right"] - 1,
            "assistant_entry_inside_visible_central_area",
        ),
        (dock_paint, "assistant_usable_width", 1234, dock_failure),
        (dock_paint, "assistant_height", -1, dock_failure),
        (dock_paint, "paint_event_index", True, dock_failure),
        (dock_paint, "surface", "standalone", dock_failure),
        (dock_paint, "paint_events_observed_before_capture", 0, dock_failure),
        (
            dock_paint,
            "captured_frame_geometry_observation",
            "before_widget_grab",
            dock_failure,
        ),
        (
            report["runtime_import_provenance"]["modules"][0],
            "under_root",
            False,
            "different source root",
        ),
        (first_paint, "text_overflow", ["lost line"], first_failure),
        (
            screen["state_labels"],
            "tool_result",
            "Needs attention",
            "state label 'tool_result'",
        ),
        (screen, "state_labels", {}, "state label 'attention'"),
        (screen, "text_overflow", ["lost line"], "visible_text_fits"),
        (screen, "outside_buttons", ["Stop"], "visible_buttons_inside_panel"),
        (screen["composer_placeholder"], "fits", False, "composer_placeholder_fits"),
        (navigation, "before_panel_materialized", False, "navigation was not observed"),
        (response["regions"]["assistant_transcript"], "passed", False, "live response"),
        (screen, "horizontal_scroll_max", 32, "no_horizontal_scroll"),
        (dock["dock"], "horizontal_scrollbar_max", 32, "no_horizontal_scroll"),
        (full_frame, "pixel_count", 0, "rendered UI content"),
        (response["full_frame"], "color_count", 8, "live response"),
        (
            screen["checks"],
            "no_horizontal_scroll",
            False,
            "desktop_conversation_states: no_horizontal_scroll",
        ),
        (
            screen["render_content"],
            "passed",
            False,
            "rendered UI content is blank or incomplete",
        ),
        (
            report["capture_source"],
            "fingerprint_at_completion",
            "changed",
            "source changed during capture",
        ),
        (report, "source_fingerprint", "stale", "stale for the current source"),
        (
            report["source_identity"],
            "source_content_digest",
            "0" * 64,
            "source identity",
        ),
        (first_paint["checks"], "manual_mode_selector_absent", False, first_failure),
        (
            before_geometry["composer"],
            "inside_panel_on_all_sides",
            False,
            first_failure,
        ),
        (after_geometry["composer"], "inside_panel_on_all_sides", False, first_failure),
        (after_geometry["send"]["sides"], "left", False, first_failure),
        (before_geometry["composer"], "visible", False, first_failure),
        (
            screen["panel_relative_geometry"]["send"],
            "visible",
            False,
            "send_button_visible",
        ),
        (teardown["runtime_cleanup_finished"], "observed", False, "teardown"),
        (teardown, "manager_close_final_result", False, "teardown"),
        (teardown, "checks", {"dedicated_qthread_was_running": True}, "teardown"),
        (teardown, "initial_close_call_duration_ms", False, "teardown"),
        (teardown["gui_heartbeat"], "max_gap_ms", -1, "teardown"),
        (teardown["gui_heartbeat"], "max_gap_ms", float("nan"), "teardown"),
        (teardown, "dedicated_qthread", "closed", "teardown"),
        (report, "metric_tab_transition", [], "MetricTab"),
        (metric["pre_first_epoch"], "empty_state_text", "", "MetricTab"),
        (metric["first_data"], "empty_state_visible", True, "MetricTab"),
        (metric["first_data"], "epochs", [True], "MetricTab"),
        (settings, "checks", {}, prefs),
        (settings, "checks", {"render_content_ready": True}, prefs),
        (settings, "failures", ["buttons_text_only"], prefs),
        (settings["render_content"], "passed", False, prefs),
        (settings["render_content"]["regions"]["footer"], "passed", False, prefs),
        (screen, "checks", {}, desktop),
        (screen, "checks", {"render_content_ready": True}, desktop),
        (screen, "failures", ["no_horizontal_scroll"], desktop),
        (full_frame, "passed", False, desktop),
        (screen["send_icon_contrast"], "passed", False, desktop),
        (dock, "checks", {"real_main_window_visible": True}, dock["name"]),
        (dock["render_content"], "regions", {}, dock["name"]),
        (first_paint, "checks", {"composer_disabled": True}, first_failure),
        (
            first_paint["captured_frame_checks"],
            "send_inside_panel",
            False,
            first_failure,
        ),
        (
            metric["first_data"]["render_content"]["regions"]["metric_canvas"],
            "passed",
            False,
            "MetricTab",
        ),
        (settings["checks"], "buttons_text_only", False, prefs),
        (settings, "image_sha256", "0" * 64, "screenshot hash is stale"),
        (
            first_paint,
            "image_sha256",
            "0" * 64,
            "standalone first-paint: screenshot hash",
        ),
        (
            metric["first_data"],
            "image_sha256",
            "0" * 64,
            "metric first-data: screenshot hash",
        ),
    ):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(owner, key, bad_value)
            rejected(expected, key, bad_value)

    # A matching digest alone cannot establish the PNG dimensions or encoding.
    screenshot = tmp_path / screen["file"]
    for image_format, size in (("PNG", (1, 2)), ("BMP", tuple(screen["pixel_size"]))):
        Image.new("RGB", size).save(screenshot, format=image_format)
        screen["image_sha256"] = hashlib.sha256(screenshot.read_bytes()).hexdigest()
        rejected("PNG", image_format)
    screenshot.write_bytes(b"tampered screenshot")
    rejected("screenshot hash does not match")


def test_painted_content_survives_replay_just_below_dominant_color_limit():
    image = Image.new("RGB", (321, 547), "white")
    for i in range(878):
        image.putpixel((i % image.width, i // image.width), (i % 128, 0, 0))
    content = image_content_evidence(image)
    assert content["passed"] is True
    assert render_content_passed(
        {"file": "desktop-conversation-states.png", "render_content": content}
    )


def test_image_content_gate_rejects_blank_canvas_and_required_regions() -> None:
    evidence = image_content_evidence(
        Image.new("RGB", (240, 180), "#202020"),
        required_regions={
            "shell": (0, 0, 240, 180),
            "transcript": (120, 0, 120, 130),
            "action": (120, 130, 120, 50),
        },
    )

    assert evidence["passed"] is False
    assert evidence["full_frame"]["passed"] is False
    assert all(region["passed"] is False for region in evidence["regions"].values())


def test_image_content_gate_uses_font_tolerant_profile_only_for_text_regions() -> None:
    image = Image.new("RGB", (240, 180), "#202020")
    draw = ImageDraw.Draw(image)
    for index, color in enumerate(
        ("#303030", "#404040", "#505050", "#606060", "#707070", "#808080", "#909090")
    ):
        draw.rectangle((index * 20, 80, index * 20 + 19, 179), fill=color)
    text_bounds = (20, 20, 180, 40)
    draw.rectangle((20, 20, 199, 59), fill="#202020")
    for left in range(28, 192, 24):
        draw.rectangle((left, 30, left + 11, 45), fill="#eeeeee")

    generic = image_content_evidence(
        image,
        required_regions={"empty_state": text_bounds},
    )
    text_profile = image_content_evidence(
        image,
        required_regions={"empty_state": text_bounds},
        text_region_names=("empty_state",),
    )

    assert generic["regions"]["empty_state"]["passed"] is False
    assert text_profile["passed"] is True
    assert text_profile["regions"]["empty_state"] == {
        **generic["regions"]["empty_state"],
        "minimum_color_count": 2,
        "passed": True,
    }


def test_image_content_gate_accepts_semantic_text_only_empty_state() -> None:
    image = Image.new("RGB", (240, 180), "#202020")
    ImageDraw.Draw(image).rectangle((40, 82, 199, 97), fill="#eeeeee")

    evidence = image_content_evidence(
        image,
        required_regions={"empty_state": (0, 0, 240, 180)},
        text_region_names=("empty_state",),
    )

    assert evidence["passed"] is True
    assert evidence["full_frame"]["color_count"] == 2
    assert evidence["regions"]["empty_state"]["passed"] is True


@pytest.fixture
def panel(qapp):
    widget = ChatPanel()
    widget.resize(320, 520)
    yield widget
    widget.close()
    widget.deleteLater()
    qapp.processEvents()


@pytest.mark.parametrize(
    ("name", "check"),
    [
        ("narrow_cancellable_progress", "expected_activity_visibility_present"),
        ("responsive_760_runtime_unavailable", "expected_runtime_visibility_present"),
        ("ordinary_confirmation_420", "expected_confirmation_visibility_present"),
    ],
)
def test_capture_rejects_missing_expected_surface(qapp, panel, name, check):
    spec = next(spec for spec in SCENARIOS if spec.name == name)
    panel.resize(spec.logical_width, spec.logical_height)
    spec.prepare(panel)
    panel.show()
    qapp.processEvents()
    bubbles = walkthrough_module._layout_bubbles(panel)
    assert walkthrough_module._screen_evidence(panel, spec, bubbles)["checks"][check]

    panel.turn_activity_widget.hide()
    panel.runtime_state_widget.hide()
    panel.confirmation_card_widget.hide()
    assert not walkthrough_module._screen_evidence(panel, spec, bubbles)["checks"][
        check
    ]


def test_scaled_child_regions_maps_logical_geometry_to_physical_pixels(
    qapp,
    panel,
) -> None:
    panel.show()
    qapp.processEvents()

    child = panel.input_field
    origin = child.mapTo(panel, child.rect().topLeft())
    regions = walkthrough_module._scaled_child_regions(
        panel,
        {"composer": child},
        pixel_width=400,
        pixel_height=650,
    )

    assert regions["composer"] == (
        round(origin.x() * 1.25),
        round(origin.y() * 1.25),
        round(child.width() * 1.25),
        round(child.height() * 1.25),
    )


def test_real_widget_capture_requires_consecutive_painted_frames_at_observed_dpr(
    qapp, panel, tmp_path, monkeypatch
) -> None:
    panel.set_runtime_state("ready")
    panel.show()
    qapp.processEvents()

    grab = panel.grab
    frame_index = 0

    def grab_with_interrupted_repaint():
        nonlocal frame_index
        frame_index += 1
        frame = grab()
        if frame_index == 2:
            frame.fill(Qt.GlobalColor.black)
        return frame

    monkeypatch.setattr(panel, "grab", grab_with_interrupted_repaint)
    evidence = walkthrough_module._capture_widget(
        panel,
        tmp_path / "observed-dpr.png",
    )

    assert evidence["render_attempts"] == frame_index == 4
    observed_dpr = panel.devicePixelRatioF()
    assert evidence["capture_method"] == "widget_grab"
    assert evidence["capture_device_pixel_ratio"] == observed_dpr
    assert evidence["render_pixel_ratio"] == observed_dpr
    assert evidence["pixel_size"] == [
        int(panel.width() * observed_dpr + 0.5),
        int(panel.height() * observed_dpr + 0.5),
    ]


def test_first_paint_contract_requires_runtime_surface_containment(qapp, panel) -> None:
    panel.show()
    qapp.processEvents()

    evidence = walkthrough_module._first_paint_panel_state(
        panel,
        surface="standalone",
    )

    runtime_geometry = evidence["panel_relative_geometry"]["runtime_surface"]
    assert evidence["checks"]["runtime_surface_inside_panel"] is True
    assert runtime_geometry["inside_panel_on_all_sides"] is True

    horizontal = panel.transcript_view.horizontalScrollBar()
    assert horizontal.maximum() == 0
    panel.runtime_state_widget.move(panel.width() + 1, 12)

    overflow = walkthrough_module._first_paint_panel_state(
        panel,
        surface="standalone",
    )

    assert horizontal.maximum() == 0
    assert overflow["checks"]["runtime_surface_inside_panel"] is False
    assert (
        overflow["panel_relative_geometry"]["runtime_surface"][
            "inside_panel_on_all_sides"
        ]
        is False
    )


def test_first_paint_capture_records_its_own_geometry_boundary(
    qapp, panel, tmp_path, monkeypatch
) -> None:
    grab = panel.grab

    def capture_after_geometry_change():
        panel.runtime_state_widget.move(panel.width() + 1, 12)
        return grab()

    monkeypatch.setattr(panel, "grab", capture_after_geometry_change)

    evidence = walkthrough_module._observe_first_paint(
        qapp,
        panel,
        panel,
        tmp_path / "first-paint-boundary.png",
        surface="standalone",
        show=panel.show,
        required_content_widgets={"composer": panel.input_widget},
    )

    assert evidence["captured_frame_geometry_observation"] == "after_widget_grab"
    assert evidence["checks"]["runtime_surface_inside_panel"] is True
    assert evidence["captured_frame_checks"]["no_horizontal_scroll"] is True
    assert evidence["captured_frame_checks"]["runtime_surface_inside_panel"] is False
    assert evidence["checks"]["captured_frame_geometry_ready"] is False
    assert evidence["passed"] is False


def test_send_button_renders_its_visible_command_text(qapp, panel) -> None:
    panel.set_runtime_state("ready")
    panel.show()
    qapp.processEvents()

    assert panel.send_btn.text() == "Send"
    assert panel.send_btn.accessibleName() == "Send request"
    assert panel.send_btn.icon().isNull() is True
    assert human_evidence._button_renders_text(panel.send_btn) is True
    assert "send_btn" not in human_evidence._assistant_text_overflow(panel)
    send_record = next(
        record
        for record in walkthrough_module._button_evidence(panel)[0]
        if record["name"] == "AssistantSendButton"
    )
    assert send_record["text_rendered"] is True
    assert send_record["text_fits"] is True


def test_custom_suggestion_card_is_measured_through_its_child_labels(
    qapp, panel
) -> None:
    panel.resize(320, 650)
    panel.set_runtime_state("ready")
    panel.show()
    qapp.processEvents()

    card = panel.suggestion_prompt_buttons[0]
    assert card.property("assistantCustomContent") is True
    assert human_evidence._button_renders_text(card) is False
    assert human_evidence.button_visible_text_fits(card) is True
    assert human_evidence._label_text_exceeds_bounds(card.title_label) is False
    assert human_evidence._label_text_exceeds_bounds(card.subtitle_label) is False


@pytest.mark.parametrize("button_type", (QPushButton, QToolButton))
def test_visible_button_fit_uses_live_content_rect(qapp, button_type) -> None:
    button = button_type()
    if isinstance(button, QToolButton):
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        button.setText("Review before continuing")
    else:
        button.setText("Working")
    button.show()
    qapp.processEvents()

    button.setFixedWidth(
        max(button.fontMetrics().tightBoundingRect(button.text()).width() - 4, 1)
    )
    assert human_evidence.button_visible_text_fits(button) is False

    button.setFixedWidth(button.sizeHint().width())
    assert human_evidence.button_visible_text_fits(button) is True

    button.close()
    button.deleteLater()
    qapp.processEvents()


@pytest.mark.parametrize("label", ["Send", "Waiting", "Stopping", "Working"])
def test_composer_action_reserves_current_state_label(qapp, panel, label: str) -> None:
    panel.send_btn.setText(label)
    panel._fit_composer_action_width()

    required = panel.send_btn.fontMetrics().horizontalAdvance(label) + 24
    assert panel.send_btn.width() >= required
    assert panel.composer_actions.width() == panel.send_btn.width()


def test_confirmation_card_labels_participate_in_overflow_evidence(qapp, panel) -> None:
    from XBrainLab.llm.agent.confirmation import AgentConfirmationRequest

    panel.resize(320, 680)
    panel.set_runtime_state("ready")
    panel.show_confirmation_request(
        AgentConfirmationRequest.for_action(
            command_name="compute_saliency",
            params={"batch_size": 16},
            action_label="Apply change",
            description="Reduce GPU memory pressure before training.",
            destructive=False,
            publication_generation=7,
        ),
    )
    panel.show()
    qapp.processEvents()
    panel.confirmation_card_widget.reason_label.setFixedHeight(1)
    qapp.processEvents()

    overflow = human_evidence._assistant_text_overflow(panel)

    assert "confirmation_card/reason_label" in overflow


def test_wordwrapped_label_reports_unbreakable_token_overflow(qapp) -> None:
    label = QLabel("W" * 160)
    label.setWordWrap(True)
    label.resize(230, 200)
    label.show()
    qapp.processEvents()

    assert human_evidence._label_text_exceeds_bounds(label) is True
    label.close()
    label.deleteLater()
    qapp.processEvents()


def test_product_assistant_teardown_owners_have_no_blocking_wait_call() -> None:
    root = Path(walkthrough_module.__file__).resolve().parents[2]
    source_paths = (
        root / "XBrainLab/ui/components/agent_manager.py",
        root / "XBrainLab/ui/components/assistant_runtime_lifecycle.py",
        root / "XBrainLab/ui/components/assistant_command_dispatcher.py",
        root / "XBrainLab/ui/components/assistant_runtime_coordinator.py",
    )
    blocking_calls: list[str] = []
    for source_path in source_paths:
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        blocking_calls.extend(
            f"{source_path.name}:{node.lineno}:{node.func.attr}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"wait", "sleep", "msleep", "usleep"}
        )

    assert blocking_calls == []
