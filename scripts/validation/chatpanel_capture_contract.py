"""ChatPanel evidence shared by the Qt capture and the headless DPI reader."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from typing import Any, TypeGuard, cast

from PIL import Image

from scripts.dev.evidence_io import same_json
from scripts.validation.capture_artifacts import dpi_scale, qt_physical_dimension

RESPONSE_SCREEN = "main-window-dock-420-response-visible.png"
DPI_CONTENT_REGIONS = {"message_content", "warning_or_error", "confirmation_card"}
DPI_CONTENT_WIDTHS = (320, 420, 760)
DPI_CONTENT_SCREENSHOTS = tuple(
    f"dpi-{width}-message-error-confirmation.png" for width in DPI_CONTENT_WIDTHS
)
_DOCK_SCREEN_FILES = (
    RESPONSE_SCREEN,
    "main-window-dock-420-navigation.png",
    "main-window-dock-420-stopping.png",
    "main-window-dock-420-command-running.png",
)
EXPECTED_SCREEN_FILES = (
    "desktop-conversation-states.png",
    "narrow-conversation-states.png",
    "narrow-message-content-boundaries.png",
    "desktop-runtime-loading.png",
    "narrow-runtime-unavailable.png",
    "narrow-history-restored-audit.png",
    "narrow-cancellable-progress.png",
    "narrow-stopping-progress.png",
    "narrow-command-progress.png",
    "narrow-error-action.png",
    *DPI_CONTENT_SCREENSHOTS,
    *(f"ordinary-confirmation-{width}.png" for width in DPI_CONTENT_WIDTHS),
    "responsive-320-idle.png",
    "responsive-320-multiline-composer.png",
    "responsive-320-long-clarification-action-520.png",
    "responsive-320-long-clarification-action-650.png",
    "responsive-320-processing-stop.png",
    "responsive-320-runtime-unavailable.png",
    "responsive-760-idle.png",
    "responsive-760-long-clarification-action.png",
    "responsive-760-processing-stop.png",
    "responsive-760-runtime-unavailable.png",
    "responsive-1280-idle.png",
    "responsive-1280-long-clarification-action.png",
    "responsive-1280-processing-stop.png",
    "responsive-1280-runtime-unavailable.png",
    *_DOCK_SCREEN_FILES,
)
FIRST_PAINT_SCREEN_FILES = (
    "first-paint-320-standalone.png",
    "first-paint-320-real-dock.png",
)
METRIC_TAB_SCREEN_FILES = (
    "training-metric-pre-first-epoch.png",
    "training-metric-first-data.png",
)
ASSISTANT_SETTINGS_SCREEN_FILES = (
    "assistant-settings-not-installed.png",
    "assistant-settings-installing.png",
    "assistant-settings-failed.png",
    "assistant-settings-ready.png",
    "assistant-settings-runtime-loading.png",
    "assistant-settings-advanced.png",
    "assistant-settings-disabled.png",
)
FULL_WINDOW_DOCK_SCREENSHOTS = (FIRST_PAINT_SCREEN_FILES[1], RESPONSE_SCREEN)
FULL_WINDOW_CHECKS = {
    "real_main_window_visible",
    "real_qdockwidget_visible",
    "dock_is_not_floating",
    "render_content_ready",
}


def positive_dimensions(
    value: object, *, width: int | None = None
) -> TypeGuard[list[int]]:
    return bool(
        isinstance(value, list)
        and len(value) == 2
        and (width is None or value[0] == width)
        and all(type(item) is int and 0 < item <= 2**31 - 1 for item in value)
    )


def matches_scale(value: object, expected: object, tolerance: float) -> bool:
    try:
        return math.isclose(
            dpi_scale(value), dpi_scale(expected), rel_tol=0, abs_tol=tolerance
        )
    except ValueError:
        return False


def matches_pixel_size(record: Mapping[str, Any], ratio: object) -> bool:
    """Only complete, positive Qt sizes and a numeric DPR can prove scaling."""
    logical = record.get("logical_size")
    pixels = record.get("pixel_size")
    if not positive_dimensions(logical) or not positive_dimensions(pixels):
        return False
    if type(ratio) not in (int, float):
        return False
    try:
        scale = dpi_scale(ratio)
        return pixels == [qt_physical_dimension(n, scale) for n in logical]
    except (ValueError, OverflowError):
        return False


def capture_passed(payload: Mapping[str, Any]) -> bool:
    """Only a finalized report with no recorded failures can be replayed."""
    return payload.get("status") == "passed" and payload.get("failures") == []


def painted_region(
    pixel_count: int,
    color_count: int,
    minimum_color_count: int,
    channel_range: int,
    dominant_ratio: float,
) -> bool:
    return (
        pixel_count >= 64
        and color_count >= minimum_color_count
        and channel_range >= 16
        and dominant_ratio < 0.995
    )


def _region_content_evidence(
    image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    minimum_color_count: int = 8,
) -> dict[str, Any]:
    """Measure whether one required image region contains painted UI detail."""
    x, y, width, height = box
    left = max(0, x)
    top = max(0, y)
    right = min(image.width, x + max(0, width))
    bottom = min(image.height, y + max(0, height))
    pixel_count = color_count = channel_range = 0
    dominant_ratio = 1.0
    if right > left and bottom > top:
        bounds = (left, top, right, bottom)
        crop = image if bounds == (0, 0, *image.size) else image.crop(bounds)
        pixel_count = crop.width * crop.height
        colors = crop.getcolors(maxcolors=pixel_count) or []
        color_count = len(colors)
        dominant = max((count for count, _color in colors), default=pixel_count)
        extrema = cast(tuple[tuple[int, int], ...], crop.getextrema())
        channel_range = max(high - low for low, high in extrema)
        dominant_ratio = dominant / pixel_count
    passed = painted_region(
        pixel_count, color_count, minimum_color_count, channel_range, dominant_ratio
    )
    return {
        "passed": passed,
        "box": [left, top, right, bottom],
        "pixel_count": pixel_count,
        "color_count": color_count,
        "minimum_color_count": minimum_color_count,
        "dominant_color_ratio": dominant_ratio,
        "channel_range": channel_range,
    }


def image_content_evidence(
    image: Image.Image,
    *,
    required_regions: Mapping[str, tuple[int, int, int, int]] | None = None,
    text_region_names: Collection[str] = (),
) -> dict[str, Any]:
    """Reject blank frames and blank required shell/transcript/action regions."""
    full_frame = _region_content_evidence(
        image,
        (0, 0, image.width, image.height),
        minimum_color_count=2 if text_region_names else 8,
    )
    regions = {
        name: _region_content_evidence(
            image,
            box,
            minimum_color_count=2 if name in text_region_names else 8,
        )
        for name, box in (required_regions or {}).items()
    }
    return {
        "passed": bool(
            full_frame["passed"]
            and all(region["passed"] for region in regions.values())
        ),
        "full_frame": full_frame,
        "regions": regions,
    }


def widget_content(
    image: Image.Image, regions: Mapping[str, tuple[int, int, int, int]]
) -> dict[str, Any]:
    """Only the known text controls can use the two-color threshold."""
    return image_content_evidence(
        image,
        required_regions=regions,
        text_region_names=regions.keys()
        & {"assistant_activity", "empty_state", "heading"},
    )


def content_matches_pixels(content: object, image: Image.Image) -> bool:
    """Replay clipped region edges against the retained PNG, including its thresholds."""
    if image.mode != "RGB" or not isinstance(content, dict):
        return False
    regions = {}
    try:
        for name, region in content["regions"].items():
            left, top, right, bottom = region["box"]
            if not all(type(n) is int for n in (left, top, right, bottom)):
                return False
            regions[name] = (left, top, right - left, bottom - top)
        observed = widget_content(image, regions)
        return observed["passed"] and same_json(content, observed)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _region_passed(region: object) -> bool:
    if not isinstance(region, dict) or region.get("passed") is not True:
        return False
    try:
        left, top, right, bottom = region["box"]
        return (
            region["pixel_count"] == (right - left) * (bottom - top)
            and region["minimum_color_count"] in (2, 8)
            and painted_region(
                region["pixel_count"],
                region["color_count"],
                region["minimum_color_count"],
                region["channel_range"],
                region["dominant_color_ratio"],
            )
        )
    except (KeyError, TypeError, ValueError):
        return False


# Require the named observations for each surface even if every supplied
# flag is true. Missing controls cannot prove that a capture passed.
_SETTINGS_CHECKS = {
    "advanced_fields_inside_viewport",
    "advanced_groups_match",
    "advanced_visibility_matches",
    "buttons_text_only",
    "dialog_title_complete",
    "footer_inside_dialog",
    "heading_complete",
    "horizontal_scroll_absent",
    "local_only_primary_action",
    "model_action_inside_dialog",
    "model_status_matches",
    "primary_content_inside_viewport",
    "primary_controls_selected",
    "raw_download_detail_absent",
    "render_content_ready",
    "responsive_width_preserved",
    "runtime_detail_visibility_matches",
    "save_state_matches",
    "segment_text_fits",
    "spinbox_strips_absent",
    "status_text_fits",
}
_PANEL_LIVE_CHECKS = {
    "render_content_ready",
    "expected_runtime_title_present",
    "expected_runtime_visibility_present",
    "legacy_muted_status_hidden",
    "prose_has_no_horizontal_scroll",
    "send_accessible_name_present",
    "send_visual_present",
}
_FRAME_WIDGETS = ("runtime_surface", "composer", "send")
_DOCK_REGIONS = frozenset(
    {"main_shell", "assistant_transcript", "assistant_primary_action"}
)
_REQUIRED_REGIONS: dict[str, frozenset[str] | set[str]] = {
    FIRST_PAINT_SCREEN_FILES[0]: {"runtime_state", "composer"},
    FIRST_PAINT_SCREEN_FILES[1]: {"assistant_runtime_state", "assistant_composer"},
    METRIC_TAB_SCREEN_FILES[0]: {"empty_state"},
    METRIC_TAB_SCREEN_FILES[1]: {"metric_canvas"},
    **dict.fromkeys(DPI_CONTENT_SCREENSHOTS, DPI_CONTENT_REGIONS),
    **dict.fromkeys(_DOCK_SCREEN_FILES, _DOCK_REGIONS),
    **dict.fromkeys(
        ASSISTANT_SETTINGS_SCREEN_FILES,
        frozenset({"footer", "heading", "model", "response_style"}),
    ),
}
_REQUIRED_REGIONS["assistant-settings-advanced.png"] = {"footer", "advanced_fields"}
for _name in (
    "main-window-dock-420-stopping.png",
    "main-window-dock-420-command-running.png",
):
    _REQUIRED_REGIONS[_name] = _DOCK_REGIONS | {"assistant_activity"}


def render_content_passed(record: dict[str, Any]) -> bool:
    content = record.get("render_content")
    if not isinstance(content, dict) or content.get("passed") is not True:
        return False
    full_frame = content.get("full_frame")
    regions = content.get("regions")
    filename = record.get("file")
    return (
        isinstance(filename, str)
        and _region_passed(full_frame)
        and isinstance(regions, dict)
        and _REQUIRED_REGIONS.get(filename, set()) <= regions.keys()
        and all(map(_region_passed, regions.values()))
    )


def machine_checks_passed(value: object, required: Collection[str] = ()) -> bool:
    return bool(
        isinstance(value, dict)
        and value
        and value.keys() >= set(required)
        and all(passed is True for passed in value.values())
    )


def first_paint_dock_checks(evidence: dict[str, Any]) -> dict[str, bool]:
    """Recompute the dock and the central toolbar entry from Qt measurements."""
    entry = evidence.get("assistant_entry")
    if not isinstance(entry, dict):
        entry = {}
    width = entry.get("width")
    required = entry.get("required_text_width")
    left = entry.get("left")
    right = entry.get("right")
    dock_left = entry.get("dock_left")
    return {
        "real_main_window": evidence.get("real_main_window") is True,
        "real_qdockwidget": evidence.get("real_qdockwidget") is True,
        "dock_visible": evidence.get("dock_visible") is True,
        "dock_not_floating": evidence.get("dock_floating") is False,
        "panel_owned_by_dock": evidence.get("panel_is_dock_widget") is True,
        "assistant_entry_text_fits": (
            type(width) is int and type(required) is int and width >= required > 0
        ),
        "assistant_entry_inside_visible_central_area": (
            type(left) is int
            and type(right) is int
            and type(width) is int
            and type(dock_left) is int
            and left >= 0
            and left + width == right <= dock_left
        ),
    }


def first_paint_panel_checks(evidence: dict[str, Any]) -> dict[str, bool]:
    """Recompute pre-handler observations independently of the later grab."""
    width = evidence.get("assistant_usable_width")
    geometry = evidence.get("panel_relative_geometry")
    return {
        "assistant_usable_width_at_least_320": type(width) is int and width >= 320,
        "runtime_not_ready": evidence.get("runtime_phase") == "idle",
        "manual_mode_selector_absent": evidence.get("manual_mode_selector_present")
        is False,
        "composer_visible": _visible(geometry, "composer"),
        "composer_disabled": evidence.get("composer_enabled") is False,
        "send_visible": _visible(geometry, "send"),
        "send_disabled": evidence.get("send_enabled") is False,
        "visible_text_fits": evidence.get("text_overflow") == [],
        **frame_geometry_checks(geometry),
    }


def _visible(geometry: object, name: str) -> bool:
    return (
        isinstance(geometry, dict)
        and isinstance(geometry.get(name), dict)
        and geometry[name].get("visible") is True
    )


def _first_paint_size_matches(evidence: dict[str, Any]) -> bool:
    # Only compare pre-handler sizes after validating the recorded geometry.
    width = evidence.get("assistant_usable_width")
    height = evidence.get("assistant_height")
    return (
        type(height) is int
        and height > 0
        and all(
            evidence["panel_relative_geometry"][name]["panel_size"] == [width, height]
            for name in _FRAME_WIDGETS
        )
    )


def first_paint_contract_failures(payload: dict[str, Any]) -> list[str]:
    contract = payload.get("first_paint_320_contract")
    if not isinstance(contract, dict):
        return ["320px first-paint contract is missing"]
    failures: list[str] = []
    if contract.get("target_width") != 320 or contract.get("passed") is not True:
        failures.append("320px first-paint contract did not pass")
    for surface, expected_file in zip(
        ("standalone", "real_dock"),
        FIRST_PAINT_SCREEN_FILES,
        strict=True,
    ):
        evidence = contract.get(surface)
        label = f"{surface.replace('_', ' ')} first-paint"
        if not isinstance(evidence, dict):
            failures.append(f"{label} evidence is missing")
            continue
        initial = first_paint_panel_checks(evidence)
        if surface == "real_dock":
            initial.update(first_paint_dock_checks(evidence))
        captured = frame_geometry_checks(evidence.get("captured_frame_geometry"))
        paint_count = evidence.get("paint_events_observed_before_capture")
        required = bool(
            evidence.get("file") == expected_file
            and evidence.get("surface") == surface
            and type(paint_count) is int
            and paint_count >= 1
            and evidence.get("captured_frame_geometry_observation")
            == "after_widget_grab"
            and evidence.get("observed_during_first_paint_event") is True
            and type(evidence.get("paint_event_index")) is int
            and evidence.get("paint_event_index") == 1
            and evidence.get("settle_layout_called_before_observation") is False
            and evidence.get("passed") is True
            and machine_checks_passed(
                evidence.get("checks"),
                {
                    *initial,
                    "first_paint_event_is_first",
                    "no_horizontal_scroll",
                    "observation_captured_first_paint",
                    "post_grab_render_content_ready",
                    "captured_frame_geometry_ready",
                },
            )
            and all(initial.values())
            and _first_paint_size_matches(evidence)
            and machine_checks_passed(
                evidence.get("captured_frame_checks"),
                {*captured, "no_horizontal_scroll"},
            )
            and all(captured.values())
            and render_content_passed(evidence)
        )
        if not required:
            checks = evidence.get("checks")
            if not isinstance(checks, dict):
                checks = {"checks_missing": False}
            failed_checks = [
                name for name, passed in checks.items() if passed is not True
            ]
            failed_checks.extend(
                name
                for name, passed in initial.items()
                if not passed and name not in failed_checks
            )
            failures.append(
                f"{label} contract failed "
                f"(width={evidence.get('assistant_usable_width')}, "
                f"paint_events={evidence.get('paint_events_observed_before_capture')}, "
                f"failed_checks={failed_checks})"
            )
    return failures


def widget_geometry(
    bounds: list[int], panel_size: list[int], *, visible: bool
) -> dict[str, Any]:
    left, top, width, height = bounds
    panel_width, panel_height = panel_size
    right = left + width
    bottom = top + height
    sides = {
        "left": left >= 0,
        "top": top >= 0,
        "right": right <= panel_width,
        "bottom": bottom <= panel_height,
    }
    return {
        "visible": visible,
        "bounds": [left, top, width, height],
        "edges": {
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
        },
        "panel_size": [panel_width, panel_height],
        "sides": sides,
        "inside_panel_on_all_sides": (
            type(visible) is bool
            and all(type(value) is int for value in (*bounds, *panel_size))
            and panel_width > 0
            and panel_height > 0
            and min(width, height) >= (1 if visible else 0)
            and all(sides.values())
        ),
    }


def _geometry_inside(record: object) -> bool:
    if (
        not isinstance(record, dict)
        or record.get("inside_panel_on_all_sides") is not True
    ):
        return False
    try:
        observed = widget_geometry(
            record["bounds"], record["panel_size"], visible=record["visible"]
        )
        return same_json(record, observed)
    except (KeyError, TypeError, ValueError):
        return False


def frame_geometry_checks(geometry: object) -> dict[str, bool]:
    return {
        f"{name}_inside_panel": isinstance(geometry, dict)
        and _geometry_inside(geometry.get(name))
        for name in _FRAME_WIDGETS
    }


def panel_layout_checks(record: dict[str, Any]) -> dict[str, bool]:
    """Compute the checks backed by saved widget measurements on both passes."""
    geometry = record["panel_relative_geometry"]
    common = {
        "composer_placeholder_fits": record["composer_placeholder"]["fits"] is True,
        "composer_inside_panel_on_all_sides": _geometry_inside(geometry["composer"]),
        "send_inside_panel_on_all_sides": _geometry_inside(geometry["send"]),
    }
    if record["file"] in _DOCK_SCREEN_FILES:
        dock = record["dock"]
        summary = record["data_summary_empty_copy"]
        return {
            **common,
            "assistant_panel_fills_dock_width": dock["panel_fills_dock_width"] is True,
            "panel_inside_dock": dock["panel_inside_bounds"] is True,
            "no_horizontal_scroll": dock["horizontal_scrollbar_max"] == 0,
            "visible_text_fits": dock["overflowing_widgets"] == [],
            "visible_data_summary_empty_copy_fits": (
                summary["visible"] is False or summary["fits"] is True
            ),
        }
    bubbles = record["bubble_bounds"]
    return {
        **common,
        "composer_visible": geometry["composer"]["visible"] is True,
        "send_button_visible": geometry["send"]["visible"] is True,
        "no_horizontal_scroll": record["horizontal_scroll_max"] == 0,
        "visible_text_fits": record["text_overflow"] == [],
        "visible_buttons_inside_panel": record["outside_buttons"] == [],
        "visible_button_text_fits": all(
            button["text_fits"] is True for button in record["visible_buttons"]
        ),
        "message_bubbles_inside_viewport": (
            len(bubbles) == len(record["message_kinds"])
            and all(
                bubble["inside_viewport_horizontally"] is True for bubble in bubbles
            )
        ),
        "message_bubble_widths_are_bounded": all(
            bubble["width"] <= int(record["viewport_width"] * 0.84) + 2
            for bubble in bubbles
        ),
    }


def screen_observation_failures(
    record: dict[str, Any],
    label: str,
    *,
    settings: bool = False,
    scenario: Mapping[str, bool] | None = None,
) -> list[str]:
    checks = record.get("checks")
    is_dock = record.get("file") in _DOCK_SCREEN_FILES
    required = (
        _SETTINGS_CHECKS
        if settings
        else (
            FULL_WINDOW_CHECKS | {"assistant_uses_product_standard_width"}
            if is_dock
            else _PANEL_LIVE_CHECKS
        )
    )
    if not isinstance(checks, dict):
        return [
            f"{label}: checks are missing"
            if settings
            else f"{label}: machine checks are missing"
        ]
    failures = [
        f"{label}: {key}" for key, passed in checks.items() if passed is not True
    ]
    if not settings:
        if not is_dock and not scenario:
            failures.append(f"{label}: scenario observations are missing or invalid")
        try:
            layout = panel_layout_checks(record)
            layout.update(scenario or {})
        except (KeyError, TypeError, AttributeError, ValueError):
            failures.append(f"{label}: panel measurements are missing or invalid")
        else:
            required = required.union(layout)
            failures.extend(
                f"{label}: {key}"
                for key, passed in layout.items()
                if not passed and checks.get(key) is True
            )
    if missing := required.difference(checks):
        failures.append(f"{label}: missing checks: {', '.join(sorted(missing))}")
    if record.get("failures") != []:
        failures.append(f"{label}: recorded failures are not empty")
    if not render_content_passed(record):
        failures.append(f"{label}: rendered UI content is blank or incomplete")
    if not settings and not is_dock:
        contrast = record.get("send_icon_contrast")
        if not isinstance(contrast, dict) or contrast.get("passed") is not True:
            failures.append(f"{label}: send_visual_present")
    return failures
