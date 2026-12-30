"""Check the visible controls on each rendered Qt frame before recording it."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from math import ceil
from pathlib import Path
from typing import Any, TypeVar, cast

import numpy as np
from PIL import Image
from PIL.ImageFile import ImageFile
from PyQt6.QtCore import (
    QPoint,
    QRect,
    Qt,
)
from PyQt6.QtGui import QPixmap, QTextLayout, QTextOption
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QDockWidget,
    QLabel,
    QLineEdit,
    QMainWindow,
    QTextBrowser,
    QToolButton,
    QWidget,
)
from scipy import ndimage

from scripts.validation.capture_artifacts import (
    qt_control_bounds,
    qt_control_text,
    qt_pixel_bounds,
    qt_reference_image,
    qt_widget_rect,
)
from scripts.validation.data_import_capture_contract import (
    DATA_IMPORT_STEP_TITLES,
    WIZARD_COMPACT_STEP_TEXT,
    WIZARD_STEP_TEXT,
    next_step_action,
)
from scripts.validation.human_like_walkthrough.capture import (
    settle_widget_for_capture,
)
from scripts.validation.human_like_walkthrough.contract import SCREENSHOT_NAMES
from scripts.validation.human_like_walkthrough.evidence import (
    has_manual_mode_selector,
    icon_only_control_contrast_evidence,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_region_has_no_unpainted_block as _assert_region_has_no_unpainted_block,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_region_matches_reference as _assert_region_matches_reference,
)
from scripts.validation.human_like_walkthrough.readiness import (
    capture_stable_pair,
    frame_readiness_payload,
    is_nearly_black,
    open_frame,
)
from XBrainLab.ui.chat.message_bubble import MessageBubble
from XBrainLab.ui.chat.presentation import (
    ChatTurnCancelability,
    ChatTurnPresentationPhase,
)
from XBrainLab.ui.chat.suggestion_card import AssistantSuggestionCard

MAIN_NAVIGATION_TITLES = (
    "Dataset",
    "Preprocess",
    "Training",
    "Evaluation",
    "Visualization",
)


def capture_named(
    window: QWidget,
    output_dir: Path,
    key: str,
    *,
    frame_readiness: dict[Path, dict[str, object]],
) -> str:
    """Capture a named screenshot and return its path."""
    path = output_dir / SCREENSHOT_NAMES[key]
    app = QApplication.instance()
    if isinstance(app, QApplication):
        settle_widget_for_capture(app, window)
    frame_readiness[path] = capture_widget(window, path)
    return str(path)


def capture_widget(widget: QWidget, output_path: Path) -> dict[str, object]:
    """Capture a stable pair of complete widget frames and publish the second."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance()

    def capture(frame: Path, attempt: int) -> list[str]:
        if isinstance(app, QApplication):
            delay = 80 if frame == output_path else (180 if attempt else 100)
            settle_widget_for_capture(app, widget, wait_ms=delay)
        _grab_widget_to_path(widget, frame)
        return _assert_capture_frame_rendered(
            widget, frame, logical_name=output_path.name
        )

    changed_ratio, regions = capture_stable_pair(output_path, capture)
    return frame_readiness_payload(
        changed_pixel_ratio=changed_ratio,
        required_regions=regions,
    )


def _assert_capture_frame_rendered(
    widget: QWidget, output_path: Path, *, logical_name: str | None = None
) -> list[str]:
    """Require one complete frame before it can count toward the two-frame gate."""
    with Image.open(output_path) as frame:
        if is_nearly_black(frame):
            raise RuntimeError(f"Screenshot is nearly black: {output_path}.")
        regions = [
            *_assert_step_navigation_rendered(widget, frame),
            *_assert_main_navigation_rendered(widget, frame),
            *_assert_right_panels_rendered(widget, frame),
            *_assert_assistant_dock_rendered(widget, frame, logical_name=logical_name),
        ]
    return regions or ["Complete widget"]


def _assistant_panel(widget: QWidget) -> QWidget | None:
    if widget.objectName() == "AssistantPanel":
        return widget
    return widget.findChild(QWidget, "AssistantPanel")


def _grab_widget_to_path(widget: QWidget, output_path: Path) -> None:
    """Write one widget frame without weakening the post-capture checks."""
    pixmap = _grab_docked_widget_from_composed_window(widget)
    if pixmap is None:
        pixmap = _grab_capture_surface(widget)
    if pixmap.isNull():
        raise RuntimeError(f"Could not grab screenshot for {output_path.name}.")
    if not pixmap.save(str(output_path)):
        raise RuntimeError(f"Could not save screenshot {output_path}.")


def _grab_docked_widget_from_composed_window(widget: QWidget) -> QPixmap | None:
    """Crop a dock from its composed main-window frame when one is available.

    On Linux and offscreen Qt platforms, ``QDockWidget.grab()`` can expose an
    incomplete native backing store even though the owning ``QMainWindow`` is
    fully composed. Floating docks and invalid crop geometry deliberately fall
    back to the regular widget capture path.
    """
    if (
        not isinstance(widget, QDockWidget)
        or widget.isFloating()
        or not widget.isVisible()
    ):
        return None
    main_window = _owning_visible_main_window(widget)
    if main_window is None:
        return None
    try:
        composed = _grab_capture_surface(main_window)
    except RuntimeError:
        return None
    if composed.isNull():
        return None
    return _crop_composed_pixmap(
        composed,
        surface=main_window,
        target=widget,
    )


def _owning_visible_main_window(dock: QDockWidget) -> QMainWindow | None:
    candidate = dock.window()
    if isinstance(candidate, QMainWindow) and candidate.isVisible():
        return candidate
    parent = dock.parentWidget()
    while parent is not None:
        if isinstance(parent, QMainWindow) and parent.isVisible():
            return parent
        parent = parent.parentWidget()
    return None


def _grab_capture_surface(widget: QWidget) -> QPixmap:
    screen = widget.screen() or QApplication.primaryScreen()
    if _use_native_window_capture(
        is_window=widget.isWindow(),
        platform_name=QApplication.platformName(),
        screen_available=screen is not None,
    ):
        if screen is None:
            return QPixmap()
        return screen.grabWindow(
            widget.winId(),
            0,
            0,
            widget.width(),
            widget.height(),
        )
    return widget.grab()


def _crop_composed_pixmap(
    pixmap: QPixmap,
    *,
    surface: QWidget,
    target: QWidget,
) -> QPixmap | None:
    """Map a logical child rect into the composed pixmap's physical pixels."""
    if (
        pixmap.isNull()
        or surface.width() <= 0
        or surface.height() <= 0
        or target.width() <= 0
        or target.height() <= 0
    ):
        return None
    top_left = target.mapTo(surface, QPoint(0, 0))
    logical_rect = QRect(top_left, target.size())
    if not surface.rect().contains(logical_rect):
        return None

    # QPixmap dimensions are physical pixels. Deriving each scale from the
    # captured surface handles both high-DPI devicePixelRatio and platform
    # plugins that return a backing store with a backend-specific pixel size.
    scale_x = pixmap.width() / surface.width()
    scale_y = pixmap.height() / surface.height()
    left, top, right, bottom = qt_control_bounds(top_left, target, scale_x, scale_y)
    physical_rect = QRect(left, top, right - left, bottom - top)
    if (
        physical_rect.width() <= 0
        or physical_rect.height() <= 0
        or not pixmap.rect().contains(physical_rect)
    ):
        return None
    cropped = pixmap.copy(physical_rect)
    return None if cropped.isNull() else cropped


def _use_native_window_capture(
    *,
    is_window: bool,
    platform_name: str,
    screen_available: bool,
) -> bool:
    """Use native capture only on desktop platforms with reliable composition."""
    if not is_window or not screen_available:
        return False
    # X11/Xvfb native grabs can let a native plotting child overpaint the
    # surrounding Qt backing store, producing a black or partially rendered
    # false-positive artifact. QWidget.grab() is deterministic for the Linux
    # product walkthrough while Windows/macOS benefit from native composition.
    return platform_name.strip().lower() in {"windows", "cocoa"}


def _frame_name(frame: Path | ImageFile) -> str:
    return frame.name if isinstance(frame, Path) else Path(str(frame.filename)).name


def _assert_step_navigation_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> list[str]:
    """Require the complete Import Review stepper and footer to be painted."""
    step_labels = getattr(widget, "step_labels", [])
    if not isinstance(step_labels, list) or not step_labels:
        if widget.objectName() == "DataImportWizardDialog":
            raise RuntimeError(
                "Import Review capture is missing its step navigation owner."
            )
        return []
    if len(step_labels) != len(DATA_IMPORT_STEP_TITLES):
        raise RuntimeError(
            "Wizard step navigation contract requires all five Import Review labels."
        )
    for index, (label, full_title, full_text, compact_text) in enumerate(
        zip(
            step_labels,
            DATA_IMPORT_STEP_TITLES,
            WIZARD_STEP_TEXT,
            WIZARD_COMPACT_STEP_TEXT,
            strict=True,
        ),
        start=1,
    ):
        if not isinstance(label, QLabel) or not label.isVisibleTo(widget):
            raise RuntimeError(
                f"Wizard step navigation is missing visible step {index}: {full_title}."
            )
        actual_label = qt_control_text(label)
        if actual_label not in {full_text, compact_text}:
            raise RuntimeError(
                f"Wizard step navigation has stale label {index}: {label.text()!r}."
            )
        if actual_label != full_text and label.toolTip() != full_title:
            raise RuntimeError(
                f"Wizard compact step {index} does not preserve {full_title!r}."
            )

    _assert_text_controls_rendered(
        widget,
        screenshot,
        [*step_labels, *_wizard_footer(widget)],
        surface_name="Import Review controls",
    )
    return ["Import Review stepper", "Import Review summary", "Import footer"]


_Control = TypeVar("_Control", bound=QWidget)


def _control(owner: QWidget, name: str, kind: type[_Control]) -> _Control | None:
    value: object = getattr(owner, name, None)
    return value if isinstance(value, kind) else None


def _wizard_footer(widget: QWidget) -> tuple[QLabel, QAbstractButton, QAbstractButton]:
    cancel = _control(widget, "cancel_button", QAbstractButton)
    if cancel is None or not cancel.isVisibleTo(widget) or cancel.text() != "Cancel":
        raise RuntimeError(
            "Import Review capture is missing the visible Cancel action."
        )
    primary_actions = [
        control
        for name in ("next_button", "apply_button")
        if (control := _control(widget, name, QAbstractButton)) is not None
        and control.isVisibleTo(widget)
    ]
    if len(primary_actions) != 1:
        raise RuntimeError(
            "Import Review capture must show exactly one visible primary action."
        )
    primary = primary_actions[0]
    titles = [
        label
        for label in widget.findChildren(QLabel, "DataImportPanelTitle")
        if label.isVisibleTo(widget)
    ]
    if len(titles) != 1 or titles[0].text() not in DATA_IMPORT_STEP_TITLES:
        raise RuntimeError("Import Review capture is missing its active page title.")
    next_action = next_step_action(titles[0].text())
    if next_action is None:
        allowed_primary = primary.text() in {
            "Import EEG Data",
            "Confirm and Import",
            "Apply Remap",
        }
        expected_primary_name = "DataImportConfirmButton"
    else:
        allowed_primary = primary.text() == next_action
        expected_primary_name = "DataImportNextButton"
    if not allowed_primary or primary.objectName() != expected_primary_name:
        raise RuntimeError(
            "Import Review capture has an invalid or stale primary action."
        )
    return titles[0], cancel, primary


def _visible_compact_selector(widget: QWidget) -> QComboBox | None:
    combo = _control(widget, "compact_nav_combo", QComboBox)
    return combo if combo is not None and combo.isVisibleTo(widget) else None


def _assert_main_navigation_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> list[str]:
    """Require every workflow destination or the compact selector to be painted."""
    nav_buttons = getattr(widget, "nav_btns", [])
    if not isinstance(nav_buttons, list) or not nav_buttons:
        if isinstance(widget, QMainWindow):
            raise RuntimeError("Main product capture is missing navigation controls.")
        return []
    buttons = [button for button in nav_buttons if isinstance(button, QAbstractButton)]
    observed_titles = tuple(qt_control_text(button) for button in buttons)
    if observed_titles != MAIN_NAVIGATION_TITLES:
        raise RuntimeError(
            "Main navigation does not expose the five workflow destinations."
        )
    visible_buttons = [button for button in buttons if button.isVisibleTo(widget)]
    compact_combo = _visible_compact_selector(widget)
    if visible_buttons:
        if (
            len(visible_buttons) != len(MAIN_NAVIGATION_TITLES)
            or compact_combo is not None
        ):
            raise RuntimeError(
                "Main navigation mixes incomplete full and compact controls."
            )
        _assert_text_controls_rendered(
            widget,
            screenshot,
            visible_buttons,
            surface_name="Main navigation",
        )
        return ["Main navigation"]
    if compact_combo is None:
        raise RuntimeError("Main navigation has no visible workflow selector.")
    compact_items = tuple(
        compact_combo.itemText(index) for index in range(compact_combo.count())
    )
    if compact_items != MAIN_NAVIGATION_TITLES:
        raise RuntimeError("Compact navigation has a stale workflow destination list.")
    if compact_combo.currentText() not in MAIN_NAVIGATION_TITLES:
        raise RuntimeError("Compact navigation has no current workflow destination.")
    _assert_combo_text_rendered(
        widget,
        screenshot,
        compact_combo,
        surface_name="Compact main navigation",
    )
    return ["Main navigation"]


def _foreground_mask(region: Image.Image) -> Image.Image:
    """Select pixels at least 18 levels from the modal gray background."""
    histogram = region.histogram()
    background = max(range(256), key=histogram.__getitem__)
    return region.point(
        [255 if abs(value - background) >= 18 else 0 for value in range(256)]
    )


def _clipped_text_ratio(
    captured: Image.Image, bounds: tuple[int, int, int, int], expected_width: float
) -> float | None:
    """Return the painted fraction only when a text band fails the width gate."""
    ink = _foreground_mask(captured.crop(bounds).convert("L")).getbbox()
    span = ink[2] - ink[0] if ink else 0
    if span < max(int(expected_width * 0.55), 3):
        return span / max(expected_width, 1)
    return None


def _clipped_control_bounds(
    root: QWidget,
    control: QWidget,
    image: Image.Image,
    probe: QRect | None = None,
) -> tuple[int, int, int, int]:
    local = control.rect() if probe is None else probe
    rect = QRect(control.mapTo(root, local.topLeft()), local.size())
    left, top, right, bottom = qt_pixel_bounds(image, root, rect)
    return max(left, 0), max(top, 0), min(right, image.width), min(bottom, image.height)


def _assert_text_controls_rendered(
    root: QWidget,
    screenshot: Path | ImageFile,
    controls: Sequence[QWidget],
    *,
    surface_name: str,
) -> None:
    """Verify expected control text through geometry and glyph-pixel span."""
    if not controls:
        raise RuntimeError(f"{surface_name} has no expected visible controls.")
    with open_frame(screenshot) as captured:
        scale_x = captured.width / max(root.width(), 1)
        for control in controls:
            if not isinstance(control, (QAbstractButton, QLabel)):
                raise RuntimeError(
                    f"{surface_name} includes a non-text capture control."
                )
            if not control.isVisibleTo(root):
                name = control.objectName() or control.__class__.__name__
                raise RuntimeError(f"{surface_name} control is hidden: {name}.")
            if (
                isinstance(control, QToolButton)
                and control.toolButtonStyle() is Qt.ToolButtonStyle.ToolButtonIconOnly
            ):
                _check_icon(root, captured, control, surface_name)
                continue
            text = (
                control.text().replace("&&", "\0").replace("&", "").replace("\0", "&")
            )
            if not text:
                raise RuntimeError(f"{surface_name} includes an empty text control.")
            probes = (
                _button_text_probes(control, text)
                if isinstance(control, QAbstractButton)
                else _label_text_line_probes(control, text, surface_name=surface_name)
            )
            control_bounds = _clipped_control_bounds(root, control, captured)
            _assert_region_has_no_unpainted_block(
                captured,
                control_bounds,
                surface_name=surface_name,
            )
            for local_probe, expected_width in probes:
                bounds = _clipped_control_bounds(root, control, captured, local_probe)
                if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                    name = control.objectName() or control.__class__.__name__
                    raise RuntimeError(
                        f"{surface_name} control is outside {_frame_name(screenshot)}: {name}."
                    )
                ratio = _clipped_text_ratio(captured, bounds, expected_width * scale_x)
                if ratio is not None:
                    name = control.objectName() or (
                        f"{control.__class__.__name__}({text!r})"
                    )
                    raise RuntimeError(
                        f"{surface_name} was not fully rendered in "
                        f"{_frame_name(screenshot)}: {name} ({ratio:.1%} text width painted)"
                    )


def _check_icon(
    root: QWidget, screenshot: ImageFile, control: QToolButton, surface_name: str
) -> None:
    name = control.objectName() or control.__class__.__name__
    if control.icon().isNull() or not control.accessibleName().strip():
        raise RuntimeError(
            f"{surface_name} icon-only control is not perceivable: {name}."
        )
    contrast = icon_only_control_contrast_evidence(root, screenshot, control)
    if not contrast["passed"]:
        raise RuntimeError(
            f"{surface_name} icon-only control is not visibly painted: {name} ({contrast})."
        )


def _button_text_probes(control: QAbstractButton, text: str) -> list[tuple[QRect, int]]:
    # Sidebar actions may be left-aligned. Measure the full interior band.
    metrics = control.fontMetrics()
    height = max(metrics.height(), 1)
    y = max((control.height() - height) // 2 - 3, 0)
    band = QRect(4, y, max(control.width() - 8, 1), height + 6)
    return [(band, max(metrics.horizontalAdvance(text), 1))]


def _label_text_line_probes(
    label: QLabel,
    text: str,
    *,
    surface_name: str,
) -> list[tuple[QRect, int]]:
    """Return one content-margin and alignment-aware probe for each label line."""
    content_rect = label.contentsRect()
    if content_rect.width() <= 0 or content_rect.height() <= 0:
        raise RuntimeError(f"{surface_name} label has no usable contents rectangle.")

    metrics = label.fontMetrics()
    horizontal_alignment = label.alignment() & Qt.AlignmentFlag.AlignHorizontal_Mask
    vertical_alignment = label.alignment() & Qt.AlignmentFlag.AlignVertical_Mask
    line_sizes: list[tuple[int, int]] = []
    if label.wordWrap():
        layout = QTextLayout(text, label.font())
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(options)
        layout.beginLayout()
        try:
            while (line := layout.createLine()).isValid():
                line.setLineWidth(float(content_rect.width()))
                line_sizes.append(
                    (
                        max(ceil(line.naturalTextWidth()), 1),
                        max(ceil(line.height()), metrics.height()),
                    )
                )
        finally:
            layout.endLayout()
        if not line_sizes:
            raise RuntimeError(f"{surface_name} label has no text layout lines.")
    else:
        text_width = max(metrics.horizontalAdvance(text), 1)
        if text_width > content_rect.width():
            name = label.objectName() or f"QLabel({text!r})"
            raise RuntimeError(
                f"{surface_name} label text is horizontally clipped: {name} "
                f"needs {text_width}px, has {content_rect.width()}px."
            )
        line_sizes.append((text_width, max(metrics.height(), 1)))

    required_height = sum(height for _, height in line_sizes)
    if required_height > content_rect.height():
        name = label.objectName() or f"QLabel({text!r})"
        raise RuntimeError(
            f"{surface_name} label text is vertically clipped: {name} "
            f"needs {required_height}px, has {content_rect.height()}px."
        )

    vertical_space = content_rect.height() - required_height
    if vertical_alignment == Qt.AlignmentFlag.AlignTop:
        vertical_space = 0
    elif vertical_alignment != Qt.AlignmentFlag.AlignBottom:
        vertical_space //= 2
    local_y = content_rect.y() + vertical_space
    probes: list[tuple[QRect, int]] = []
    for text_width, line_height in line_sizes:
        horizontal_space = content_rect.width() - text_width
        offset = {
            Qt.AlignmentFlag.AlignRight: horizontal_space,
            Qt.AlignmentFlag.AlignHCenter: horizontal_space // 2,
        }.get(horizontal_alignment, 0)
        local_x = content_rect.x() + offset
        probe = QRect(local_x - 3, local_y - 3, text_width + 6, line_height + 6)
        probes.append((probe.intersected(content_rect), text_width))
        local_y += line_height
    return probes


def _assert_combo_text_rendered(
    root: QWidget,
    screenshot: Path | ImageFile,
    control: QComboBox,
    *,
    surface_name: str,
) -> None:
    """Verify a compact selector has nonuniform pixels across its current text."""
    if not control.isVisibleTo(root) or not control.currentText():
        raise RuntimeError(f"{surface_name} is hidden or empty.")
    with open_frame(screenshot) as captured:
        scale_x = captured.width / max(root.width(), 1)
        scale_y = captured.height / max(root.height(), 1)
        metrics = control.fontMetrics()
        expected_width = metrics.horizontalAdvance(control.currentText())
        top_left = control.mapTo(root, QPoint())
        center = top_left.y() + control.height() / 2
        radius = metrics.height() / 2 + 3
        bounds = (
            max(round((top_left.x() + 8) * scale_x), 0),
            max(round((center - radius) * scale_y), 0),
            min(round((top_left.x() + 14 + expected_width) * scale_x), captured.width),
            min(round((center + radius) * scale_y), captured.height),
        )
        if _clipped_text_ratio(captured, bounds, expected_width * scale_x) is not None:
            raise RuntimeError(
                f"{surface_name} was not fully rendered in {_frame_name(screenshot)}."
            )


def _assert_right_panels_rendered(
    widget: QWidget, screenshot: Path | ImageFile
) -> list[str]:
    """Require the current workflow sidebar and its visible actions to paint."""
    declared = widget.findChildren(QWidget, "RightPanel")
    right_panels = [panel for panel in declared if panel.isVisibleTo(widget)]
    is_main_window_capture = bool(
        getattr(widget, "nav_btns", None) and getattr(widget, "stack", None)
    )
    if (
        is_main_window_capture
        and not right_panels
        and _visible_compact_selector(widget) is None
    ):
        raise RuntimeError("Main product capture is missing its workflow sidebar.")
    if not right_panels:
        return []
    visible_actions: list[QWidget] = []
    for panel in right_panels:
        declared_actions = [
            action
            for action in panel.findChildren(QAbstractButton)
            if action.text().strip() and _widget_inside_capture(widget, action)
        ]
        # Evaluation and other read-only pages reuse RightPanel for aggregate
        # information and intentionally declare no workflow actions.
        if not declared_actions:
            continue
        panel_actions = [
            action for action in declared_actions if action.isVisibleTo(widget)
        ]
        if not panel_actions:
            raise RuntimeError("Workflow sidebar has no visible action contract.")
        visible_actions.extend(panel_actions)
    for panel in right_panels:
        bounds = qt_control_bounds(panel.mapTo(widget, QPoint()), panel, 1.0, 1.0)
        _assert_region_matches_reference(
            screenshot,
            bounds,
            qt_reference_image(panel.grab()),
            surface_name="Right panel",
            minimum_edge_recall=0.70,
            maximum_changed_pixel_ratio=0.55,
            content_inset=2,
        )
    if visible_actions:
        _assert_text_controls_rendered(
            widget,
            screenshot,
            visible_actions,
            surface_name="Workflow sidebar actions",
        )
    return ["Workflow sidebar"]


def _assert_assistant_dock_rendered(
    widget: QWidget,
    screenshot: Path | ImageFile,
    *,
    logical_name: str | None = None,
) -> list[str]:
    """Require the current assistant composer and Send/Stop action to be painted."""
    panel = _assistant_panel(widget)
    if panel is None:
        if isinstance(widget, QDockWidget):
            raise RuntimeError("Assistant dock capture is missing AssistantPanel.")
        return []
    with open_frame(screenshot) as captured:
        _check_assistant_controls(
            widget, panel, captured, logical_name or _frame_name(screenshot)
        )
    return ["Assistant composer", "Assistant activity", "Assistant feedback"]


def _check_assistant_controls(
    widget: QWidget, panel: QWidget, screenshot: ImageFile, logical_name: str
) -> None:
    panel_bounds = _clipped_control_bounds(widget, panel, screenshot)
    _assert_region_foreground_content(
        screenshot,
        panel_bounds,
        surface_name="Assistant content",
    )
    send_button = _control(panel, "send_btn", QAbstractButton)
    input_field = _control(panel, "input_field", QWidget)
    if send_button is None or input_field is None:
        raise RuntimeError(
            "Assistant capture is missing its composer or Send/Stop action."
        )
    if has_manual_mode_selector(panel):
        raise RuntimeError("Assistant capture still exposes the legacy mode selector.")
    expected_action = _assistant_action(panel)
    if send_button.text() != expected_action:
        raise RuntimeError(
            f"Assistant capture expected {expected_action}, got {send_button.text()!r}."
        )
    _assert_text_controls_rendered(
        widget,
        screenshot,
        [send_button, *_suggestion_labels(widget, panel, logical_name)],
        surface_name="Assistant primary controls",
    )
    for control, surface, brightness, ratio in (
        (widget.findChild(QWidget, "AssistantDockTitle"), "Assistant title", 80, 0.02),
        (panel.findChild(QWidget, "ControlPanel"), "Assistant composer", 20, 0.85),
        (send_button, "Assistant Send action", 60, 0.05),
        (input_field, "Assistant composer input", 20, 0.65),
    ):
        if control is input_field and not input_field.isVisibleTo(widget):
            raise RuntimeError(
                "Assistant capture is missing its visible composer input."
            )
        if control is not None:
            _assert_painted(widget, screenshot, control, surface, brightness, ratio)
    for feedback in _assistant_feedback(widget, panel, logical_name):
        _assert_painted(widget, screenshot, feedback, "Assistant feedback", 35, 0.015)


def _suggestion_labels(
    widget: QWidget, panel: QWidget, logical_name: str
) -> Iterator[QWidget]:
    suggestion_cards = [
        card
        for card in getattr(panel, "suggestion_prompt_buttons", ())
        if isinstance(card, AssistantSuggestionCard) and card.isVisibleTo(widget)
    ]
    if logical_name == SCREENSHOT_NAMES["assistant_empty"] and not suggestion_cards:
        raise RuntimeError(
            "Assistant empty-state capture is missing its visible suggestion cards."
        )
    for card in suggestion_cards:
        action_text = qt_control_text(card)
        if (
            not action_text
            or card.accessibleName() != action_text
            or not card.subtitle().strip()
        ):
            raise RuntimeError(
                "Assistant suggestion is visible without current action copy."
            )
        yield card.title_label
        yield card.subtitle_label


def _assistant_action(panel: QWidget) -> str:
    if not getattr(panel, "is_processing", False):
        return "Send"
    turn = getattr(panel, "_turn_presentation", None)
    if getattr(turn, "phase", None) is ChatTurnPresentationPhase.WAITING:
        return "Waiting"
    cancelability = getattr(turn, "cancelability", ChatTurnCancelability.NONE)
    if cancelability is ChatTurnCancelability.CANCELLABLE:
        return "Stop"
    if cancelability is ChatTurnCancelability.STOPPING:
        return "Stopping"
    return "Working"


def _assistant_feedback(
    root: QWidget, panel: QWidget, logical_name: str
) -> list[QWidget]:
    """Require the state-specific activity, runtime, error, or result feedback."""
    required_widgets: list[QWidget] = []
    if getattr(panel, "is_processing", False):
        for name in ("turn_activity_widget", "confirmation_card_widget"):
            widget = _control(panel, name, QWidget)
            if widget is not None and widget.isVisibleTo(root):
                required_widgets.append(widget)
                break
        else:
            raise RuntimeError(
                "Assistant processing capture is missing activity or decision feedback."
            )

    runtime_phase = getattr(getattr(panel, "_runtime_phase", None), "value", "")
    if runtime_phase in {"idle", "loading", "failed"}:
        runtime_state = _control(panel, "runtime_state_widget", QWidget)
        if runtime_state is None or not runtime_state.isVisibleTo(root):
            raise RuntimeError(
                f"Assistant {runtime_phase} capture is missing runtime feedback."
            )
        required_widgets.append(runtime_state)

    transcript_names = {
        SCREENSHOT_NAMES["assistant_success"],
        SCREENSHOT_NAMES["assistant_error"],
    }
    if logical_name in transcript_names:
        bubbles = [
            bubble
            for bubble in panel.findChildren(MessageBubble)
            if bubble.isVisibleTo(root) and not bubble.is_user
        ]
        if not bubbles:
            raise RuntimeError(
                "Assistant result/error capture is missing transcript feedback."
            )
        required_widgets.append(bubbles[-1])

    return required_widgets


def _widget_inside_capture(root: QWidget, control: QWidget) -> bool:
    rect = qt_widget_rect(root, control)
    return root.rect().contains(rect.topLeft()) and root.rect().contains(
        rect.bottomRight()
    )


def _assert_painted(
    root: QWidget,
    frame: ImageFile,
    control: QWidget,
    surface_name: str,
    brightness_threshold: int,
    minimum_ratio: float,
) -> None:
    if not control.isVisible():
        return
    bounds = _clipped_control_bounds(root, control, frame)
    _assert_region_has_no_unpainted_block(frame, bounds, surface_name=surface_name)
    histogram = frame.crop(bounds).convert("L").histogram()
    pixel_count = sum(histogram)
    painted = sum(histogram[brightness_threshold:])
    if not pixel_count or painted < pixel_count * minimum_ratio:
        name = control.objectName() or control.__class__.__name__
        ratio = painted / pixel_count if pixel_count else 0.0
        raise RuntimeError(
            f"{surface_name} was not fully rendered in "
            f"{_frame_name(frame)}: {name} ({ratio:.1%} painted)"
        )


def _assert_region_foreground_content(
    screenshot: Path | ImageFile,
    bounds: tuple[int, int, int, int],
    *,
    surface_name: str,
) -> None:
    """Reject sparse line noise that does not resemble painted UI content."""
    with open_frame(screenshot) as captured:
        _assert_region_has_no_unpainted_block(
            captured, bounds, surface_name=surface_name
        )
        left, top, right, bottom = bounds
        region = captured.crop(
            (
                max(left, 0),
                max(top, 0),
                min(right, captured.width),
                min(bottom, captured.height),
            )
        ).convert("L")

    foreground = np.asarray(_foreground_mask(region))
    foreground_ratio = np.count_nonzero(foreground) / foreground.size
    if foreground_ratio < 0.012:
        raise RuntimeError(
            f"{surface_name} foreground coverage is too sparse in "
            f"{_frame_name(screenshot)}: {foreground_ratio:.2%}."
        )
    row_ratio = foreground.any(axis=1).mean()
    column_ratio = foreground.any(axis=0).mean()
    if row_ratio < 0.08 or column_ratio < 0.12:
        raise RuntimeError(
            f"{surface_name} glyph paint span is incomplete in {_frame_name(screenshot)}: "
            f"rows={row_ratio:.1%}, columns={column_ratio:.1%}."
        )

    # The default 2D structure connects edge neighbours only. Diagonally
    # touching glyphs must remain separate components.
    # Without an output buffer, SciPy returns both the label array and its count.
    labels, count = cast(tuple[np.ndarray, int], ndimage.label(foreground))
    areas = np.bincount(labels.ravel())
    meaningful = [
        areas[index]
        for index, (rows, columns) in enumerate(ndimage.find_objects(labels, count), 1)
        if areas[index] >= 4
        and rows.stop - rows.start >= 2
        and columns.stop - columns.start >= 2
    ]
    meaningful_components = len(meaningful)
    component_ratio = sum(meaningful) / foreground.size
    if meaningful_components < 3 or component_ratio < 0.004:
        raise RuntimeError(
            f"{surface_name} component paint is incomplete in {_frame_name(screenshot)}: "
            f"components={meaningful_components}, coverage={component_ratio:.2%}."
        )


def visible_widget_snapshot(widget: QWidget) -> dict[str, Any]:
    """Collect transcript text and button states from the same visible widget tree."""
    texts: dict[str, None] = {}
    buttons: list[dict[str, Any]] = []
    for child in widget.findChildren(QWidget):
        if not child.isVisible():
            continue
        if isinstance(child, (QAbstractButton, QLabel)):
            text = child.text()
        elif isinstance(child, QLineEdit):
            text = child.text() or child.placeholderText()
        elif isinstance(child, QComboBox):
            text = child.currentText()
        elif isinstance(child, QTextBrowser):
            text = child.toPlainText()
        else:
            continue
        normalized = " ".join(text.split())
        if normalized:
            texts[normalized] = None
        if isinstance(child, QAbstractButton):
            tooltip = " ".join(child.toolTip().split())
            label = normalized if text else tooltip
            if label:
                buttons.append(
                    {
                        "text": label,
                        "enabled": child.isEnabled(),
                        "checked": child.isChecked() if child.isCheckable() else None,
                        "tooltip": tooltip,
                    }
                )
    return {"visible_text": list(texts)[:160], "button_state": buttons[:120]}
