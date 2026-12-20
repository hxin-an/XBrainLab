from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any, TypeVar, cast

import pytest
from PIL import Image, ImageDraw
from PyQt6.QtCore import QPoint
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QAbstractButton, QApplication, QLabel, QTableWidget, QWidget

from scripts.validation import capture_artifacts, capture_ui_polish_surfaces
from scripts.validation.app_polish_capture_contract import (
    APP_POLISH_SURFACES,
    MANIFEST_NAME,
    POLISH_MANIFEST,
    validate_app_polish_evidence,
)
from scripts.validation.capture_artifacts import (
    collect_source_identity,
    qt_pixel_bounds,
    qt_reference_image,
)
from scripts.validation.capture_ui_polish_surfaces import (
    BIDS_EPOCH_SCREENSHOT,
    INTERNAL_EPOCH_SCREENSHOT,
    _apply_capture_application_theme,
    _assert_capture_geometry,
    _assert_surface_pixels,
    _assistant_panel,
    _capture,
    _capture_factories,
    _control_is_fully_visible_in_capture,
    _data_splitting_dialog,
    _data_splitting_preview_semantics,
    _epoching_bids_interval_duration_dialog,
    _epoching_internal_events_dialog,
    _evaluation_controls_panel,
    _model_selection_dialog,
    _settle_capture_widget,
    _surface_contract,
    _training_history_few_rows,
    _training_history_many_rows,
    _training_history_matches,
    _training_history_semantics,
)
from scripts.validation.human_like_walkthrough.evidence import (
    assistant_composer_placeholder_evidence,
)
from scripts.validation.human_like_walkthrough.readiness import (
    assert_consecutive_complete_frames,
    assert_region_matches_reference,
    frame_readiness_payload,
)
from scripts.validation.training_evidence_fixture import (
    data_split_capture_dialog,
    data_split_capture_provider,
)
from XBrainLab.backend.model_base.model_catalog import BraindecodeProviderStatus
from XBrainLab.llm.agent.assistant_activity import (
    AssistantTurnActivity,
    AssistantTurnActivityPhase,
)
from XBrainLab.ui.chat.presentation import present_assistant_activity
from XBrainLab.ui.dialogs.training.model_selection_dialog import ModelSelectionDialog
from XBrainLab.ui.styles.stylesheets import Stylesheets

_Widget = TypeVar("_Widget", bound=QWidget)


def _show(qtbot, widget: _Widget, *, height: int | None = None) -> _Widget:
    qtbot.addWidget(widget)
    if height is not None:
        widget.resize(widget.width(), height)
    widget.show()
    return widget


@pytest.fixture
def capture_application_theme(qapp):
    """Install the capture's real theme only for tests of its rendered pixels."""
    previous_style = qapp.style().objectName()
    previous_stylesheet = qapp.styleSheet()
    previous_capture_style = qapp.property("xbrainlab_capture_qt_style")
    try:
        _apply_capture_application_theme(qapp)
        yield
    finally:
        qapp.setStyleSheet(previous_stylesheet)
        assert qapp.setStyle(previous_style) is not None
        assert qapp.style().objectName() == previous_style
        qapp.setProperty("xbrainlab_capture_qt_style", previous_capture_style)


@pytest.mark.parametrize("cross_validation", [False, True])
@pytest.mark.parametrize("validation", [False, True])
def test_split_capture_examples_match_visible_configuration(
    cross_validation, validation
):
    from XBrainLab.backend.application.dataset_split_preview import (
        DatasetSplitPreviewRequest,
    )
    from XBrainLab.backend.splitting.specification import (
        DatasetSplitRule,
        DatasetSplitSpecification,
    )

    request = DatasetSplitPreviewRequest(
        "example",
        1,
        DatasetSplitSpecification(
            train_type="Full Data",
            is_cross_validation=cross_validation,
            val_splitters=(DatasetSplitRule("By Trial", "Ratio", "0.2"),)
            if validation
            else (),
        ),
    )
    preview = data_split_capture_provider(request)
    assert len(preview.rows) == (5 if cross_validation else 1)
    for row in preview.rows:
        assert row.validation_count == (24 if validation else 0)
        assert row.train_count + row.validation_count + row.test_count == 120


def test_pixmap_image_preserves_rgb_pixels_and_dimensions(qapp):
    pixmap = QPixmap(7, 5)
    pixmap.fill(QColor(12, 34, 56))

    image = qt_reference_image(pixmap)

    assert image.mode == "RGB"
    assert image.size == (7, 5)
    assert image.getextrema() == ((12, 12), (34, 34), (56, 56))


def test_pixmap_image_rejects_null_reference(qapp):
    with pytest.raises(RuntimeError, match="live Qt capture reference"):
        qt_reference_image(QPixmap())


@pytest.mark.parametrize(
    "filename,bandpass,notch",
    [
        ("preprocess-filtering-default.png", True, False),
        ("preprocess-filtering-notch-only.png", False, True),
    ],
)
@pytest.mark.parametrize("hidden_control", ["bandpass_check", "ok_button"])
def test_filter_capture_inventory_and_visible_states(
    qtbot, tmp_path, filename, bandpass, notch, hidden_control
):
    assert filename in APP_POLISH_SURFACES
    dialog = dict(_capture_factories())[filename]()
    assert isinstance(dialog, capture_ui_polish_surfaces.FilteringDialog)
    _show(qtbot, dialog)
    _assert_capture_geometry(filename, dialog)
    assert dialog.bandpass_check.isChecked() is bandpass
    assert dialog.notch_check.isChecked() is notch
    frame = _capture(dialog, tmp_path / filename)
    assert isinstance(frame["required_regions"], list)
    assert "Filter action OK" in frame["required_regions"]
    assert "Filter action Cancel" in frame["required_regions"]
    getattr(dialog, hidden_control).hide()
    with pytest.raises(RuntimeError, match="Filter"):
        _assert_capture_geometry(filename, dialog)


def test_model_selection_capture_uses_compact_product_geometry(qtbot) -> None:
    dialog = _model_selection_dialog()
    qtbot.addWidget(dialog)

    banner = dialog.findChild(QLabel, "ModelProviderBanner")
    assert banner is not None
    assert banner.isHidden()
    assert dialog.findChild(QTableWidget) is None
    product_dialog = ModelSelectionDialog(
        None, provider_status=BraindecodeProviderStatus(True, "1.6.1", "", True)
    )
    qtbot.addWidget(product_dialog)
    dialog.show()
    product_dialog.show()
    qtbot.wait(20)
    assert dialog.size() == product_dialog.size()


def test_data_splitting_capture_rejects_core_control_beyond_horizontal_viewport(
    qtbot,
) -> None:
    dialog = _show(qtbot, _data_splitting_dialog())
    qtbot.wait(20)

    scroll = dialog.content_scroll
    control = dialog.test_combo
    assert scroll is not None
    assert control is not None
    assert control.isVisibleTo(dialog)
    _assert_capture_geometry("data-splitting-dialog.png", dialog)
    viewport = scroll.viewport()
    assert viewport is not None
    control.move(viewport.width() + 8, control.y())
    assert control.isVisibleTo(dialog)
    control_left = control.mapTo(viewport, QPoint(0, 0)).x()
    assert control_left + control.width() > viewport.width()

    with pytest.raises(RuntimeError, match="horizontally"):
        _assert_capture_geometry("data-splitting-dialog.png", dialog)


@pytest.mark.parametrize("unused_height", [12, 13])
def test_split_preview_capture_counts_pixels_after_inclusive_last_row(
    qtbot,
    unused_height,
) -> None:
    dialog = _show(qtbot, data_split_capture_dialog())
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    _settle_capture_widget(app, dialog)
    tree = dialog.tree
    assert tree is not None
    last = tree.topLevelItem(tree.topLevelItemCount() - 1)
    assert last is not None
    viewport = tree.viewport()
    assert viewport is not None
    rows_end = tree.visualItemRect(last).y() + tree.visualItemRect(last).height()
    current_unused = viewport.height() - rows_end
    tree.setFixedHeight(tree.height() + unused_height - current_unused)
    app.processEvents()
    rows_end = tree.visualItemRect(last).y() + tree.visualItemRect(last).height()
    assert viewport.height() - rows_end == unused_height
    if unused_height == 12:
        _assert_capture_geometry("data-splitting-preview-dialog.png", dialog)
    else:
        with pytest.raises(RuntimeError, match="empty results viewport"):
            _assert_capture_geometry("data-splitting-preview-dialog.png", dialog)


def test_data_splitting_preview_capture_uses_current_worker_lifecycle(qtbot) -> None:
    dialog = dict(_capture_factories())["data-splitting-preview-dialog.png"]()
    assert isinstance(dialog, capture_ui_polish_surfaces.DataSplittingPreviewDialog)
    qtbot.addWidget(dialog)

    assert dialog.preview_worker is not None
    assert not dialog.preview_worker.is_alive()
    assert dialog.tree is not None
    assert dialog.tree.topLevelItemCount() == 5
    dialog.show()
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    _settle_capture_widget(app, dialog)
    _assert_capture_geometry("data-splitting-preview-dialog.png", dialog)
    semantics = _data_splitting_preview_semantics(dialog)
    assert semantics["split_unit"] == "K Fold"
    assert semantics["k_fold_count"] == 5
    assert [row["name"] for row in semantics["dataset_rows"]] == [
        "Fold 1",
        "Fold 2",
        "Fold 3",
        "Fold 4",
        "Fold 5",
    ]


def test_data_splitting_preview_rejects_k_fold_row_mismatch(qtbot) -> None:
    dialog = data_split_capture_dialog()
    qtbot.addWidget(dialog)
    _combo, entry = dialog.test_widgets[0]
    entry.blockSignals(True)
    entry.setText("2")

    with pytest.raises(RuntimeError, match="count and result rows disagree"):
        _data_splitting_preview_semantics(dialog)


@pytest.mark.parametrize(
    ("factory", "filename", "scenario"),
    [
        (
            _epoching_internal_events_dialog,
            INTERNAL_EPOCH_SCREENSHOT,
            "internal_events",
        ),
        (
            _epoching_bids_interval_duration_dialog,
            BIDS_EPOCH_SCREENSHOT,
            "bids_interval_duration",
        ),
    ],
)
def test_epoch_capture_contract_requires_complete_visible_controls(
    qtbot,
    factory,
    filename,
    scenario,
) -> None:
    dialog = _show(qtbot, factory())
    qtbot.wait(20)

    _assert_capture_geometry(filename, dialog)
    contract = _surface_contract(filename, dialog)

    assert contract["scenario"] == scenario
    assert contract["selected_event_count"] > 0
    assert contract["primary_action"] == "Confirm"
    assert contract["cancel_action"] == "Cancel"
    assert contract["window_mode_valid"] is True
    assert contract["primary_action_enabled"] is True
    assert contract["baseline_toggle_state"] == (
        "On" if scenario == "internal_events" else "Off"
    )
    assert "Create EEG Epochs" in contract["verified_controls"]
    assert "Confirm" in contract["verified_controls"]
    assert "Cancel" in contract["verified_controls"]
    if scenario == "internal_events":
        assert contract["placement_method"] == "internal_events"
        assert contract["window_mode"] == "event_locked"
    else:
        assert contract["placement_method"] == "interval"
        assert contract["label_field"] == "trial_type"
        assert contract["window_mode"] == "duration"


def test_epoch_capture_accepts_controls_reachable_through_the_owned_outer_scroll(
    qtbot,
    tmp_path,
) -> None:
    dialog = _show(qtbot, _epoching_internal_events_dialog(), height=560)
    qtbot.wait(20)

    assert dialog.content_scroll is not None
    scroll_bar = dialog.content_scroll.verticalScrollBar()
    assert scroll_bar is not None and scroll_bar.maximum() > 0
    assert dialog.b_min_spin is not None
    assert not dialog.b_min_spin.visibleRegion().contains(dialog.b_min_spin.rect())

    _assert_capture_geometry(INTERNAL_EPOCH_SCREENSHOT, dialog)
    frame = _capture(dialog, tmp_path / INTERNAL_EPOCH_SCREENSHOT)
    assert isinstance(frame["required_regions"], list)

    assert not any(
        "When enabled, the average signal" in name for name in frame["required_regions"]
    )


def test_bids_epoch_capture_rejects_missing_primary_action(qtbot) -> None:
    dialog = _show(qtbot, _epoching_bids_interval_duration_dialog())
    primary = dialog.findChild(QAbstractButton, "EpochPrimaryButton")
    assert primary is not None
    primary.hide()

    with pytest.raises(RuntimeError, match="Confirm"):
        _assert_capture_geometry(BIDS_EPOCH_SCREENSHOT, dialog)


def test_assistant_setup_capture_is_a_valid_320px_state(qapp, qtbot) -> None:
    panel = _show(qtbot, _assistant_panel("assistant-setup-required-narrow.png"))
    _settle_capture_widget(qapp, panel)

    _assert_capture_geometry("assistant-setup-required-narrow.png", panel)

    assert panel.width() == 320
    assert panel._runtime_phase.value == "idle"
    assert panel.is_processing is False
    assert not hasattr(panel, "mode_selector_widget")
    assert panel.setup_btn.isVisible()
    assert panel.send_btn.text() == "Send"
    assert panel.send_btn.isEnabled() is False


def test_assistant_setup_pixel_gate_accepts_transparent_composer_input(
    qtbot,
    tmp_path,
) -> None:
    panel = _show(qtbot, _assistant_panel("assistant-setup-required-narrow.png"))

    evidence = _capture(panel, tmp_path / "assistant-setup.png")

    assert evidence["capture_method"] == "QWidget.grab"
    assert evidence["reference_validated"] is True
    assert isinstance(evidence["required_regions"], list)
    assert "Assistant input" in evidence["required_regions"]
    assert "Assistant runtime title" in evidence["required_regions"]
    assert "Assistant runtime detail" in evidence["required_regions"]
    assert any(
        str(region).endswith("Open Assistant Settings")
        for region in evidence["required_regions"]
    )
    assert "Assistant runtime feedback" not in evidence["required_regions"]


def test_assistant_active_turn_capture_is_ready_before_processing(qtbot) -> None:
    panel = _show(qtbot, _assistant_panel("assistant-active-turn-narrow.png"))

    assert panel.width() == 420
    assert panel._runtime_phase.value == "ready"
    assert panel.is_processing is True
    assert not hasattr(panel, "mode_selector_widget")
    assert panel._turn_presentation.phase.value == "working"
    assert panel._turn_presentation.cancelability.value == "cancellable"
    assert not panel.turn_activity_widget.isHidden()
    assert panel.turn_activity_title.text() == "Preparing your request"
    assert panel.send_btn.text() == "Stop"
    assert panel.send_btn.isEnabled() is True
    assert panel.input_field.isEnabled() is False
    assert panel.setup_btn.isHidden()
    assert panel.transcript_view is not None
    scrollbar = panel.transcript_view.horizontalScrollBar()
    assert scrollbar is not None
    assert scrollbar.maximum() == 0
    placeholder = assistant_composer_placeholder_evidence(panel)
    assert placeholder["visible"] is True
    assert placeholder["text"] == "Ask about EEG..."
    assert placeholder["available_width"] > 0
    assert placeholder["available_height"] > 0


@pytest.mark.parametrize(
    ("filename", "title"),
    [
        ("assistant-loading.png", "Loading local assistant"),
        ("assistant-failed.png", "Assistant unavailable"),
        ("assistant-recovery-loading.png", "Retrying local assistant"),
    ],
)
def test_assistant_standard_runtime_captures_are_semantically_valid(
    qapp, qtbot, filename, title
):
    panel = _show(qtbot, _assistant_panel(filename))
    _settle_capture_widget(qapp, panel)

    _assert_capture_geometry(filename, panel)

    assert panel.width() == 420
    assert panel.runtime_state_title.text() == title


def test_assistant_capture_rejects_setup_required_with_stop(qtbot) -> None:
    panel = _assistant_panel("assistant-setup-required-narrow.png")
    qtbot.addWidget(panel)
    panel.set_turn_activity(
        present_assistant_activity(
            AssistantTurnActivity(
                AssistantTurnActivityPhase.PREPARING, turn_id=1, generation=1
            )
        )
    )
    assert panel.is_processing and panel.send_btn.text() == "Stop"

    with pytest.raises(RuntimeError, match=r"setup-required.*Stop"):
        _assert_capture_geometry("assistant-impossible.png", panel)


def test_assistant_capture_rejects_missing_setup_action(qtbot) -> None:
    panel = _show(qtbot, _assistant_panel("assistant-setup-required-narrow.png"))
    panel.setup_btn.hide()

    with pytest.raises(RuntimeError, match="Open Assistant Settings"):
        _assert_capture_geometry("assistant-missing-action.png", panel)


@pytest.mark.usefixtures("capture_application_theme")
@pytest.mark.parametrize("erased", ["turn_activity_widget", "send_btn"])
def test_assistant_pixel_gate_rejects_same_theme_erased_activity_and_stop(
    qtbot, tmp_path, erased
) -> None:
    panel = _show(qtbot, _assistant_panel("assistant-active-turn-narrow.png"))
    screenshot = tmp_path / "assistant-erased.png"
    evidence = _capture(panel, screenshot)
    assert isinstance(evidence["required_regions"], list)
    assert "Assistant activity feedback" in evidence["required_regions"]
    with Image.open(screenshot) as captured:
        damaged = captured.convert("RGB")
    control = getattr(panel, erased)
    bounds = control.rect().translated(control.mapTo(panel, QPoint(0, 0)))
    ImageDraw.Draw(damaged).rectangle(bounds.getCoords(), fill="#1e1e1e")
    damaged.save(screenshot)

    with pytest.raises(RuntimeError, match="reference render"):
        _assert_surface_pixels(panel, screenshot)


@pytest.mark.usefixtures("capture_application_theme")
@pytest.mark.parametrize("covered", ["turn_activity_widget", "input_field"])
def test_assistant_rejects_sibling_covering_transparent_control(
    qapp, qtbot, tmp_path, covered
):
    panel = _show(qtbot, _assistant_panel("assistant-active-turn-narrow.png"))
    screenshot = tmp_path / "assistant-overlay.png"
    _capture(panel, screenshot)
    control = getattr(panel, covered)
    overlay = QLabel("OVERLAP ERROR   " * 20, panel)
    overlay.setGeometry(control.rect().translated(control.mapTo(panel, QPoint())))
    overlay.setStyleSheet("background:#143aa0; color:white; font-size:14px;")
    overlay.show()
    overlay.raise_()
    _settle_capture_widget(qapp, panel)
    assert panel.grab().save(str(screenshot))
    _assert_capture_geometry(screenshot.name, panel)
    with pytest.raises(RuntimeError, match="reference render"):
        _assert_surface_pixels(panel, screenshot)


def test_evaluation_controls_capture_can_render_its_model_summary(qtbot) -> None:
    panel = _show(qtbot, _evaluation_controls_panel())
    qtbot.waitUntil(panel.isVisible)

    assert isinstance(cast(Any, panel).summary_text.toPlainText(), str)


def test_evaluation_controls_cleanup_quiesces_matplotlib_canvases(qtbot) -> None:
    panel = _evaluation_controls_panel()
    qtbot.addWidget(panel)
    assert panel.matrix_widget.canvas is not None
    assert panel.bar_chart.canvas is not None

    panel.cleanup()
    panel.cleanup()

    assert panel.matrix_widget.canvas is None
    assert panel.matrix_widget.fig is None
    assert panel.bar_chart.canvas is None
    assert panel.bar_chart.fig is None


@pytest.mark.parametrize(
    ("factory", "filename", "row_count", "running"),
    [
        (
            _training_history_few_rows,
            "training-history-few-rows.png",
            2,
            False,
        ),
        (
            _training_history_many_rows,
            "training-history-many-rows.png",
            9,
            True,
        ),
    ],
)
def test_training_history_capture_contract_is_coherent_and_readable(
    qtbot,
    factory,
    filename,
    row_count,
    running,
) -> None:
    assert filename in APP_POLISH_SURFACES
    panel = _show(qtbot, factory())
    qtbot.wait(20)

    _assert_capture_geometry(filename, panel)
    semantics = _training_history_semantics(panel)

    assert semantics["row_count"] == row_count
    assert semantics["running"] is running
    assert semantics["start_enabled"] is (not running)
    assert semantics["stop_enabled"] is running
    assert semantics["summary_has_data"] is True
    if running:
        assert "Running" in semantics["statuses"]
    else:
        assert set(semantics["statuses"]) == {"Completed"}
    assert semantics["key_columns_fit"] is True


def test_training_history_settle_reveals_execution_actions_in_short_viewport(
    qtbot,
) -> None:
    panel = _show(qtbot, _training_history_few_rows(), height=520)
    app = QApplication.instance()
    assert isinstance(app, QApplication)

    _settle_capture_widget(app, panel)

    assert _control_is_fully_visible_in_capture(panel, panel.sidebar.btn_start)
    assert _control_is_fully_visible_in_capture(panel, panel.sidebar.btn_stop)
    scroll_bar = panel.sidebar.scroll_area.verticalScrollBar()
    assert scroll_bar is not None and scroll_bar.value() > 0


def test_training_history_capture_releases_its_study_runtime_on_destroy(
    qtbot,
) -> None:
    from XBrainLab.backend.application.runtime import (
        get_initialized_application_service,
    )
    from XBrainLab.ui.application_capabilities import ApplicationUiRuntime

    panel = _training_history_few_rows()
    assert isinstance(panel._query_port, ApplicationUiRuntime)
    study = panel._query_port.study
    assert get_initialized_application_service(study) is not None
    panel.deleteLater()
    qtbot.waitUntil(
        lambda: get_initialized_application_service(study) is None, timeout=1_000
    )


def test_reference_crop_scales_logical_widget_bounds_to_capture_pixels(qtbot) -> None:
    owner = QWidget()
    qtbot.addWidget(owner)
    owner.resize(100, 50)
    rendered = Image.new("RGB", (200, 100), "#202020")

    from PyQt6.QtCore import QRect

    cropped = rendered.crop(qt_pixel_bounds(rendered, owner, QRect(10, 5, 20, 10)))

    assert cropped.size == (40, 20)


@pytest.mark.usefixtures("capture_application_theme")
@pytest.mark.parametrize("surface", ["plots", "history", "tab", "cell"])
def test_training_history_pixel_gate_rejects_each_erased_surface(
    qtbot, tmp_path, surface
):
    panel = _show(qtbot, _training_history_many_rows())
    qtbot.wait(20)
    screenshot = tmp_path / "training-history-many-rows-erased.png"
    assert panel.grab().save(str(screenshot))
    with Image.open(screenshot) as captured:
        assert list(_training_history_matches(panel, captured))
        damaged = captured.convert("RGB")

    if surface == "cell":
        table = panel.history_table
        owner = table.viewport()
        model = table.model()
        assert model is not None
        rect = table.visualRect(model.index(0, 0))
        expected = "cell row 1:"
    elif surface == "tab":
        owner = panel.tabs.tabBar()
        assert owner is not None
        rect = owner.tabRect(0)
        expected = "chrome tab:"
    else:
        owner = panel.plots_group if surface == "plots" else panel.history_title
        rect = owner.rect()
        expected = "chrome title:"
    assert owner is not None
    top_left = owner.mapTo(panel, rect.topLeft())
    scale_x = damaged.width / panel.width()
    scale_y = damaged.height / panel.height()
    damaged.paste(
        "#1e1e1e",
        (
            round(top_left.x() * scale_x),
            round(top_left.y() * scale_y),
            round((top_left.x() + rect.width()) * scale_x),
            round((top_left.y() + rect.height()) * scale_y),
        ),
    )
    damaged.save(screenshot)
    second_screenshot = tmp_path / "training-history-many-rows-erased-2.png"
    damaged.save(second_screenshot)

    assert assert_consecutive_complete_frames(screenshot, second_screenshot) == 0.0
    with (
        Image.open(screenshot) as captured,
        pytest.raises(RuntimeError, match=f"Training History {expected}"),
    ):
        list(_training_history_matches(panel, captured))


@pytest.fixture(scope="module")
def polish_capture(offscreen_capture):
    directory = offscreen_capture(capture_ui_polish_surfaces)
    for name in ("training-history-few-rows.png", "training-history-many-rows.png"):
        with Image.open(directory / name) as captured:
            assert captured.mode == "RGB"
            assert "dpi" not in captured.info
    return directory


@pytest.fixture
def polish_evidence(polish_capture):
    # Each test may corrupt its own deserialized manifest. PNGs remain read-only.
    payload = POLISH_MANIFEST.load(polish_capture)
    identity = deepcopy(payload["source_identity"])
    completed = datetime.fromisoformat(payload["generated_at_utc"])

    def validate(*, current=identity, now=completed, output=polish_capture):
        return validate_app_polish_evidence(
            payload,
            output_dir=output,
            now=now,
            refresh_source_identity=False,
            current_source_identity=current,
        )

    return payload, identity, validate


def _remove_matching_regions(contract, remove):
    frame = contract["frame_readiness"]
    frame.update(
        frame_readiness_payload(
            changed_pixel_ratio=frame["max_changed_pixel_ratio"],
            required_regions=[
                name for name in frame["required_regions"] if not remove(name)
            ],
            reference_matches=[
                item
                for item in frame["reference_regions"]
                if not remove(item["surface_name"])
            ],
        )
    )


def test_app_polish_validator_requires_many_row_cell_pixel_evidence(polish_evidence):
    payload, _, validate = polish_evidence
    contract = payload["surface_contracts"]["training-history-many-rows.png"]
    for field, invalid, expected in (
        ("row_count", 9.9, "row count"),
        ("visible_row_capacity", 1.5, "capacity"),
        ("statuses", ["Running", *["unknown"] * 8], "state contract"),
        (
            "fully_visible_rows",
            [False, *contract["fully_visible_rows"][1:]],
            "visible rows",
        ),
        ("summary_has_data", False, "empty Data Summary"),
        ("vertical_scroll_maximum", 0, "row scrolling"),
    ):
        original = contract[field]
        contract[field] = invalid
        ok, reason = validate()
        assert not ok and expected in reason
        contract[field] = original

    _remove_matching_regions(
        contract,
        lambda name: name.startswith(
            ("Training History cell row 1:", "Training History cell row 2:")
        ),
    )
    ok, reason = validate()
    assert not ok
    assert "cell evidence is incomplete" in reason


def test_app_polish_validator_accepts_cells_hidden_by_horizontal_scroll(
    polish_evidence,
):
    payload, _, validate = polish_evidence
    contract = payload["surface_contracts"]["training-history-few-rows.png"]
    contract["horizontal_scroll_maximum"] = 120
    contract["horizontal_scroll_visible"] = True
    contract["all_columns_visible_without_scroll"] = False
    _remove_matching_regions(contract, lambda name: name.endswith(": Test Acc"))
    ok, reason = validate()
    assert ok, reason


@pytest.mark.usefixtures("capture_application_theme")
def test_partial_capture_publishes_selected_pngs_before_manifest(monkeypatch, tmp_path):
    selected = [
        "preprocess-filtering-default.png",
        "preprocess-filtering-notch-only.png",
    ]
    sentinel = tmp_path / "another-batch.png"
    sentinel.write_bytes(b"unrelated")
    identity = collect_source_identity()
    for module in (capture_artifacts, capture_ui_polish_surfaces):
        monkeypatch.setattr(
            module, "collect_source_identity", lambda *a, **kw: identity
        )

    rename = type(tmp_path).replace
    published = []

    def track_publish(source, target):
        if target.parent == tmp_path:
            published.append(target)
        return rename(source, target)

    monkeypatch.setattr(type(tmp_path), "replace", track_publish)
    args = ["--output-dir", str(tmp_path), "--only", selected[0], "--only", selected[1]]
    assert capture_ui_polish_surfaces.main(args) == 0

    assert published == [tmp_path / name for name in (*selected, MANIFEST_NAME)]
    assert list(POLISH_MANIFEST.load(tmp_path)["screenshots"]) == selected
    assert sentinel.read_bytes() == b"unrelated"


@pytest.mark.usefixtures("capture_application_theme")
@pytest.mark.parametrize("missing_start", [True, False])
def test_app_polish_needs_a_stable_source_before_publication(
    monkeypatch, tmp_path, missing_start
):
    identity = collect_source_identity()
    initial = {} if missing_start else {**identity, "source_digest": "0" * 64}
    observations = iter([initial, identity])
    monkeypatch.setattr(
        capture_ui_polish_surfaces,
        "collect_source_identity",
        lambda *a, **kw: next(observations),
    )
    with pytest.raises(RuntimeError, match="source"):
        capture_ui_polish_surfaces.main(
            [
                "--output-dir",
                str(tmp_path),
                "--only",
                "preprocess-filtering-default.png",
            ]
        )
    assert not (tmp_path / MANIFEST_NAME).exists()


def test_capture_application_theme_matches_formal_main_window_theme(
    qapp, capture_application_theme
) -> None:
    assert qapp.property("xbrainlab_capture_qt_style") == "Fusion"
    assert qapp.styleSheet() == Stylesheets.MAIN_WINDOW


def test_training_history_disabled_start_must_differ_from_active(polish_evidence):
    payload, _, validate = polish_evidence
    contracts = payload["surface_contracts"]
    few = contracts["training-history-few-rows.png"]
    many = contracts["training-history-many-rows.png"]
    ok, reason = validate()
    assert ok, reason
    assert few["start_visual"] != many["start_visual"]
    many["start_visual"] = few["start_visual"]
    ok, reason = validate()
    assert not ok and "disabled Start is not visually distinct" in reason


@pytest.mark.parametrize(
    "fault", ["boolean_ratio", "non_string_region", "duplicate_region", "boolean_limit"]
)
def test_recheck_frame_measurements_even_when_marked_stable(polish_evidence, fault):
    payload, _, validate = polish_evidence
    frame = payload["surface_contracts"][APP_POLISH_SURFACES[0]]["frame_readiness"]
    assert frame["stable"] is True
    if fault == "boolean_ratio":
        frame["max_changed_pixel_ratio"] = False
    elif fault == "boolean_limit":
        frame["reference_regions"][0]["maximum_allowed_changed_pixel_ratio"] = True
    elif fault == "non_string_region":
        frame["required_regions"].append(None)
    else:
        frame["required_regions"] = [frame["required_regions"][0]] * 2
    ok, reason = validate()
    expected = (
        "reference region metrics" if fault == "boolean_limit" else "frame readiness"
    )
    assert not ok and expected in reason


def test_extreme_pixel_counts_reject_evidence_without_aborting(polish_evidence):
    payload, _, validate = polish_evidence
    frame = payload["surface_contracts"][APP_POLISH_SURFACES[0]]["frame_readiness"]
    frame["reference_regions"][0]["edge_recall"] = 10**400
    ok, reason = validate()
    assert not ok and "region metrics" in reason


def test_app_polish_validator_rejects_machine_pass_without_stable_frames(
    polish_evidence,
) -> None:
    payload, _, validate = polish_evidence
    payload["surface_contracts"][APP_POLISH_SURFACES[0]]["frame_readiness"] = {
        "consecutive_complete_frames": 1,
        "stable": False,
        "max_changed_pixel_ratio": 0.6,
        "required_regions": [],
    }

    ok, reason = validate()

    assert ok is False
    assert "frame readiness" in reason.lower()


@pytest.mark.parametrize(
    ("invalid", "expected"),
    [
        ("missing cancel", "visible-control contract is incomplete"),
        ("toggle", "baseline toggle"),
    ],
)
def test_app_polish_validator_rejects_incorrect_epoch_controls(
    polish_evidence, invalid, expected
):
    payload, _, validate = polish_evidence
    contract = payload["surface_contracts"][INTERNAL_EPOCH_SCREENSHOT]
    if invalid == "toggle":
        contract["baseline_toggle_state"] = "Off"
    else:
        contract["verified_controls"].remove("Cancel")
    ok, reason = validate()
    assert ok is False
    assert expected in reason.lower()


def test_app_polish_validator_checks_allocations_against_recorded_total(
    polish_evidence,
):
    payload, _, check = polish_evidence
    filename = "data-splitting-preview-dialog.png"
    original = payload["surface_contracts"][filename]

    def validate(contract):
        payload["surface_contracts"][filename] = contract
        return check()

    assert validate(original) == (True, "")
    for changes in (
        {"train": -1000, "validation": 999, "test": 888},
        {"train": -1, "validation": 97, "test": 24},
        {"train": 1},
        {"train": 96, "validation": 24, "test": 0},
        {"train": 0, "validation": 96, "test": 24},
        {"train": 73, "validation": 24, "test": 23},
        {"train": "72"},
        {"test": True},
        {"validation": 24.5},
        {"total": original["trial_count"] + 0.5},
    ):
        corrupted = deepcopy(original)
        corrupted["dataset_rows"][0].update(changes)
        ok, reason = validate(corrupted)
        assert not ok and "trial" in reason, changes

    no_counts = deepcopy(original)
    del no_counts["trial_count"]
    for row in no_counts["dataset_rows"]:
        for field in ("train", "validation", "test", "total"):
            del row[field]
    assert not validate(no_counts)[0]
    assert not validate({**original, "k_fold_count": 2})[0]

    without_validation = deepcopy(original)
    for row in without_validation["dataset_rows"]:
        row["train"] += row["validation"]
        row["validation"] = 0
    assert validate(without_validation) == (True, "")


def test_app_polish_manifest_records_current_source_and_screenshot_integrity(
    polish_evidence,
) -> None:
    payload, _, validate = polish_evidence

    ok, reason = validate()

    assert ok is True, reason
    assert datetime.fromisoformat(payload["generated_at_utc"]).utcoffset() == timedelta(
        0
    )
    assert len(payload["screenshots"]) == 25
    assert payload["source_identity"]["commit_sha"]
    assert payload["source_identity"]["head_tree_sha"]
    assert payload["capture_session"]["source_identity_stable"] is True
    assert (
        payload["capture_session"]["source_digest_at_completion"]
        == payload["source_identity"]["source_digest"]
    )
    for metadata in payload["screenshots"].values():
        assert metadata["dimensions"]
        assert metadata["byte_size"] > 0
        assert len(metadata["sha256"]) == 64


@pytest.mark.parametrize(
    ("narrow_inventory", "expected"),
    [(False, "partial capture"), (True, "canonical surface inventory")],
)
def test_app_polish_validator_rejects_missing_surface(
    polish_evidence, narrow_inventory, expected
):
    payload, _, validate = polish_evidence
    scope = payload["capture_scope"]
    scope["selected_surfaces"].pop()
    scope["complete"] = narrow_inventory
    if narrow_inventory:
        scope["expected_surfaces"].pop()
    payload["screenshots"].pop(APP_POLISH_SURFACES[-1])
    payload["surface_contracts"].pop(APP_POLISH_SURFACES[-1])

    ok, reason = validate()
    assert ok is False
    assert expected in reason.lower()


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ("missing-schema", "schema version"),
        ("float-dimensions", "dimensions"),
        ("changed-digest", "capture completion"),
        ("missing-sha256", "incomplete"),
        ("missing-tree", "missing fields"),
    ],
)
def test_app_polish_validator_rejects_inconsistent_contract(
    polish_evidence, damage, expected
):
    payload, _, validate = polish_evidence
    screenshot = payload["screenshots"][APP_POLISH_SURFACES[0]]
    match damage:
        case "missing-schema":
            del payload["schema_version"]
        case "float-dimensions":
            screenshot["dimensions"] = list(map(float, screenshot["dimensions"]))
        case "changed-digest":
            payload["capture_session"]["source_digest_at_completion"] = "0" * 64
        case "missing-sha256":
            del screenshot["sha256"]
        case "missing-tree":
            del payload["source_identity"]["head_tree_sha"]

    ok, reason = validate()
    assert ok is False
    assert expected in reason.lower()


@pytest.mark.parametrize("glyph_width", [4, 6, 7])
def test_sparse_glyph_reference_has_detail_and_rejects_erasure(
    tmp_path, glyph_width
) -> None:
    reference = Image.new("RGB", (75, 29), "#1e1e1e")
    ImageDraw.Draw(reference).line((30, 14, 30 + glyph_width - 1, 14), fill="white")
    screenshot = tmp_path / "sparse-glyph.png"
    reference.save(screenshot)
    result = assert_region_matches_reference(
        screenshot, (0, 0, 75, 29), reference, surface_name="Sparse glyph"
    )
    assert isinstance(result["reference_edge_pixels"], int)
    assert isinstance(result["detail_tile_count"], int)
    assert 4 <= result["reference_edge_pixels"] < 8
    assert result["detail_tile_count"] >= 1
    assert result["missing_detail_tile_ratio"] == 0

    Image.new("RGB", reference.size, "#1e1e1e").save(screenshot)
    with pytest.raises(RuntimeError, match="reference render"):
        assert_region_matches_reference(
            screenshot, (0, 0, 75, 29), reference, surface_name="Sparse glyph"
        )


def test_app_polish_validator_rejects_stale_timestamp(polish_evidence) -> None:
    payload, _, validate = polish_evidence
    completed = datetime.fromisoformat(payload["generated_at_utc"])
    ok, reason = validate(now=completed + timedelta(days=2))

    assert ok is False
    assert "timestamp is stale" in reason.lower()


def test_app_polish_validator_accepts_new_commit_with_identical_source_content(
    polish_evidence,
) -> None:
    _, identity, validate = polish_evidence
    current = deepcopy(identity)
    current["branch"] = f"{identity['branch']}-different"
    current["commit_sha"] = "a" * 40
    current["head_tree_sha"] = "b" * 40
    current["dirty"] = not bool(identity["dirty"])
    current["dirty_digest"] = "c" * 64
    current["source_digest"] = "d" * 64

    ok, reason = validate(current=current)

    assert ok is True, reason


def test_app_polish_validator_rejects_stale_source_content(polish_evidence) -> None:
    _, identity, validate = polish_evidence
    current = deepcopy(identity)
    current["source_content_digest"] = "0" * 64

    ok, reason = validate(current=current)

    assert ok is False
    assert "stale (source_content_digest)" in reason.lower()


@pytest.mark.parametrize(
    ("image_format", "color", "expected"),
    [
        ("JPEG", (40, 80, 120), "PNG"),
        ("PNG", (255, 0, 0), "metadata/hash mismatch"),
    ],
    ids=["non-png-matching-hash", "tampered-png"],
)
def test_app_polish_rejects_invalid_screenshot(
    tmp_path, polish_evidence, image_format, color, expected
):
    payload, _, validate = polish_evidence
    filename = APP_POLISH_SURFACES[0]
    path = tmp_path / filename
    Image.new("RGB", (20, 12), color).save(path, format=image_format)
    if image_format == "JPEG":
        payload["screenshots"][filename] = {
            **capture_artifacts.inspect_screenshot_artifact(path),
            "path": filename,
        }
    ok, reason = validate(output=tmp_path)
    assert ok is False
    assert expected in (reason if image_format == "JPEG" else reason.lower())
