from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image
from PyQt6 import sip
from PyQt6.QtCore import QPoint, QSize
from PyQt6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QLabel,
    QProxyStyle,
    QStyle,
    QWidget,
)

import scripts.validation.capture_ui_reviewer_fixes as capture_script
from scripts.validation.capture_artifacts import dispose_capture_widget
from scripts.validation.training_evidence_fixture import saliency_setting_dialog
from XBrainLab.backend.application.preprocess_render import (
    PreprocessRenderPublication,
    PreprocessSignalState,
)

FIXTURE = Path("tests/fixtures/data/A01T.gdf").resolve()


def _settle(qapp: QApplication, widget) -> None:
    widget.show()
    for _ in range(3):
        layout = widget.layout()
        if layout is not None:
            layout.activate()
        qapp.processEvents()


def _dispose(qapp: QApplication, widget) -> None:
    prepare_for_shutdown = getattr(widget, "prepare_for_shutdown", None)
    if callable(prepare_for_shutdown):
        prepare_for_shutdown()
    widget.close()
    widget.deleteLater()
    qapp.processEvents()


def test_dispose_widget_deletes_a_real_widget_and_allows_repeat_cleanup(qapp) -> None:
    widget = QWidget()
    assert not sip.isdeleted(widget)
    dispose_capture_widget(qapp, widget)
    assert sip.isdeleted(widget)
    dispose_capture_widget(qapp, widget)


def test_dispose_widget_propagates_errors_from_a_live_widget(qapp) -> None:
    class FailedClose(QWidget):
        def close(self) -> bool:
            raise RuntimeError("a different widget has been deleted")

    widget = FailedClose()
    try:
        with pytest.raises(RuntimeError, match="different widget"):
            dispose_capture_widget(qapp, widget)
    finally:
        sip.delete(widget)


def test_focused_capture_rejects_first_repaint_even_if_next_pair_would_settle(
    qapp, tmp_path, monkeypatch
):
    label = QLabel("Training")
    label.resize(200, 70)
    save = capture_script._save_capture
    colors = iter(("white", "orange", "orange", "orange"))

    def repaint(widget, frame):
        widget.setStyleSheet(f"background-color: {next(colors)}; color: black;")
        save(widget, frame)

    monkeypatch.setattr(capture_script, "_save_capture", repaint)
    with pytest.raises(RuntimeError, match="consecutive complete frames"):
        capture_script._capture(qapp, label, "label.png", output_dir=tmp_path)
    assert sip.isdeleted(label)
    assert list(tmp_path.iterdir()) == [tmp_path / "label.png"]


def test_surface_capture_can_skip_scroll_clipped_child_references(
    qapp,
    tmp_path,
) -> None:
    surface = QWidget()
    surface.resize(200, 100)
    QLabel("Training Settings", surface).move(12, 12)
    clipped_child = QLabel("Patience", surface)
    clipped_child.setGeometry(12, 90, 100, 24)
    screenshot = tmp_path / "surface.png"
    try:
        _settle(qapp, surface)
        capture_script._save_capture(surface, screenshot)

        with Image.open(screenshot) as captured:
            with pytest.raises(RuntimeError, match="clipped outside"):
                capture_script._assert_reviewer_surface_pixels(surface, captured)
            capture_script._assert_reviewer_surface_pixels(
                surface, captured, compare_child_references=False
            )
    finally:
        _dispose(qapp, surface)


@pytest.mark.parametrize(
    ("selected_methods", "expected_title", "ok_enabled"),
    [
        ((), "Method parameters", False),
        (("SmoothGrad",), "SmoothGrad parameters", True),
        (
            ("SmoothGrad", "SmoothGrad_Squared", "VarGrad"),
            "Method parameters",
            True,
        ),
    ],
)
def test_saliency_capture_factory_builds_requested_full_content_state(
    qapp,
    selected_methods,
    expected_title,
    ok_enabled,
) -> None:
    dialog = saliency_setting_dialog(selected_methods)
    try:
        _settle(qapp, dialog)
        selected = {
            method
            for method, checkbox in dialog.method_checks.items()
            if checkbox.isChecked()
        }
        buttons = dialog.findChild(QDialogButtonBox)
        assert buttons is not None
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        assert ok_button is not None
        assert selected == set(selected_methods)
        assert dialog.params_title.text() == expected_title
        assert ok_button.isEnabled() is ok_enabled
        assert dialog.rect().contains(
            buttons.mapTo(dialog, buttons.rect().bottomRight())
        )
    finally:
        _dispose(qapp, dialog)


@pytest.mark.parametrize(
    ("cross_validation", "expected_split_labels", "expected_test_unit"),
    [
        (False, ["Holdout"], "Ratio"),
        (True, [f"Fold {index}" for index in range(1, 6)], "K Fold"),
    ],
)
def test_data_splitting_step_two_capture_factory_builds_representative_states(
    qapp,
    cross_validation,
    expected_split_labels,
    expected_test_unit,
) -> None:
    dialog = capture_script.data_split_capture_dialog(cross_validation=cross_validation)
    try:
        _settle(qapp, dialog)
        assert dialog.tree is not None
        labels = []
        for row in range(dialog.tree.topLevelItemCount()):
            item = dialog.tree.topLevelItem(row)
            assert item is not None
            labels.append(item.text(0))
        assert labels == expected_split_labels
        assert dialog.test_widgets[0][0].currentText() == expected_test_unit
        assert dialog.btn_confirm is not None and dialog.btn_confirm.isEnabled()
        assert dialog.rect().contains(
            dialog.btn_confirm.mapTo(
                dialog,
                dialog.btn_confirm.rect().bottomRight(),
            )
        )
    finally:
        _dispose(qapp, dialog)


def test_split_capture_factory_disposes_dialog_after_settle_failure(
    qapp, qtbot, monkeypatch
):
    dialog_type = capture_script.DataSplittingPreviewDialog
    initialize = dialog_type.__init__
    created = []

    def track_dialog(dialog, *args, **kwargs):
        initialize(dialog, *args, **kwargs)
        created.append(dialog)

    def fail_table_update(_dialog):
        raise RuntimeError("capture table failed")

    monkeypatch.setattr(dialog_type, "__init__", track_dialog)
    monkeypatch.setattr(dialog_type, "update_table", fail_table_update)
    try:
        with pytest.raises(RuntimeError, match="capture table failed"):
            capture_script.data_split_capture_dialog(cross_validation=True)
        assert len(created) == 1
        dialog = created[0]
        assert not dialog.timer.isActive()
        assert not dialog.preview_worker.is_alive()
        qtbot.waitUntil(lambda: sip.isdeleted(dialog), timeout=1000)
    finally:
        for dialog in created:
            if not sip.isdeleted(dialog):
                _dispose(qapp, dialog)


def test_split_capture_timeout_waits_for_real_worker_before_deleting_dialog(
    qapp, qtbot, monkeypatch
):
    from threading import Event

    from scripts.validation import training_evidence_fixture as fixture

    dialog_type = capture_script.DataSplittingPreviewDialog
    initialize = dialog_type.__init__
    provider = fixture.data_split_capture_provider
    release = Event()
    created = []

    def track_dialog(dialog, *args, **kwargs):
        initialize(dialog, *args, **kwargs)
        created.append(dialog)

    def delayed_provider(request):
        assert release.wait(5)
        return provider(request)

    monkeypatch.setattr(dialog_type, "__init__", track_dialog)
    monkeypatch.setattr(fixture, "data_split_capture_provider", delayed_provider)
    try:
        with pytest.raises(RuntimeError, match="preview did not finish"):
            fixture.data_split_capture_dialog()
        dialog = created[0]
        worker = dialog.preview_worker
        assert worker.is_alive()
        assert not sip.isdeleted(dialog)
        assert not dialog.timer.isActive()
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        qtbot.waitUntil(lambda: sip.isdeleted(dialog), timeout=1000)
    finally:
        release.set()
        for dialog in created:
            if not sip.isdeleted(dialog):
                dialog.preview_worker.join(timeout=2)
                _dispose(qapp, dialog)


def test_real_fixture_preview_publication_and_curve_integrity(qapp, monkeypatch):
    publications = []
    render = capture_script.PreprocessPlotter.plot_sample_data

    def observe(plotter, publication):
        publications.append((plotter, publication))
        return render(plotter, publication)

    monkeypatch.setattr(capture_script.PreprocessPlotter, "plot_sample_data", observe)
    preview, evidence = capture_script._real_fixture_preview(FIXTURE)
    try:
        _check_fixture_render(preview, evidence, publications)
        preview.freq_current_curve.setData([], [])
        with pytest.raises(RuntimeError, match=r"blank plot.*psd_current"):
            capture_script._observe_loaded_preview_plots(preview)
    finally:
        dispose_capture_widget(qapp, preview)


def _check_fixture_render(preview, fixture_evidence, publications):
    checks = capture_script._observe_loaded_preview_plots(preview)
    assert fixture_evidence["path"] == "tests/fixtures/data/A01T.gdf"
    assert (
        fixture_evidence["sha256"]
        == "74d900ce83a115509f663c0ac45bd36d56f05be528064743c49b0c2efb5088a3"
    )
    assert fixture_evidence["byte_size"] == FIXTURE.stat().st_size
    assert fixture_evidence["sampling_rate_hz"] == 250.0
    assert fixture_evidence["channel_count"] == 25
    assert fixture_evidence["selected_channel"] == "EEG-C3"
    assert {check["curve"] for check in checks} == {
        "time_original",
        "time_current",
        "psd_original",
        "psd_current",
    }
    assert all(check["passed"] for check in checks)
    assert all(check["point_count"] > 2 for check in checks)
    assert all(check["y_range"] > 0 for check in checks)
    json.dumps({"fixture": fixture_evidence, "plot_checks": checks})

    ((plotter, publication),) = publications
    assert plotter.widget is preview
    assert isinstance(publication, PreprocessRenderPublication)
    assert publication.generation == publication.request.publication_generation
    data = publication.data
    assert data.state is PreprocessSignalState.RAW
    assert data.selected_channel_name == "EEG-C3"
    assert data.selected_channel_index == data.channels.index("EEG-C3")
    assert data.sampling_frequency == 250.0
    for series in (data.current, data.original):
        assert series is not None
        assert series.values_volts.flags.writeable is False


def test_loaded_capture_rejects_missing_fixture_without_publishing_plots(
    qapp, tmp_path
):
    with pytest.raises(RuntimeError, match="fixture is missing"):
        capture_script._capture_preprocess_states(
            qapp, tmp_path, tmp_path / "missing.gdf"
        )
    assert not list(tmp_path.glob("preprocess-loaded*.png"))


@pytest.mark.parametrize("font_scale", capture_script.TRAINING_FONT_SCALES)
def test_training_setting_geometry_is_observed_at_supported_font_scales(
    qapp,
    font_scale: float,
) -> None:
    app = qapp
    original_stylesheet = app.styleSheet()
    dialog = None
    try:
        app.setStyleSheet(capture_script.Stylesheets.MAIN_WINDOW)
        dialog = capture_script._training_setting_dialog()
        assert dialog.bs_entry is not None
        assert dialog.resource_preview_note is not None
        assert dialog.bs_entry.text() == "32"
        assert dialog.resource_preview_note.isHidden()
        capture_script._apply_training_setting_font_scale(dialog, font_scale)
        _settle(app, dialog)

        check = capture_script._observe_training_setting_geometry(
            dialog,
            font_scale=font_scale,
        )
    finally:
        if dialog is not None:
            _dispose(app, dialog)
        app.setStyleSheet(original_stylesheet)

    assert check["font_scale_percent"] == round(font_scale * 100)
    assert check["passed"] is True
    assert check["dialog_size"][0] >= 664
    assert check["overlap_count"] == 0
    assert check["clipped_text_count"] == 0
    assert len(check["rows"]) == 12
    assert any(row["label"] == "Class loss weighting" for row in check["rows"])
    assert {row["label"] for row in check["rows"]} >= {
        "Patience",
        "Minimum improvement",
    }
    assert check["set_button_count"] == 2
    assert check["footer"]["passed"] is True
    assert check["scrollbar"]["right_gap_px"] <= 1
    assert all(gap >= 20 for gap in check["scrollbar"]["set_horizontal_gaps_px"])
    assert check["scrollbar"]["passed"] is True
    assert check["resource_preview"]["passed"] is True
    assert check["resource_preview"]["visible"] is True
    assert check["resource_preview"]["contained_in_viewport"] is True
    assert check["resource_preview"]["text_complete"] is True
    assert check["resource_preview"]["batch_visible_with_note"] is True
    assert check["early_stopping"]["passed"] is True
    assert check["early_stopping"]["visible"] is True
    assert check["early_stopping"]["contained_in_content"] is True
    assert "adjusted to 8" in check["resource_preview"]["text"]
    assert check["font_point_size"] == pytest.approx(
        check["base_font_point_size"] * font_scale
    )
    assert all(row["horizontal_gap_px"] >= 0 for row in check["rows"])
    assert all(row["label_text_clipped"] is False for row in check["rows"])
    assert all(row["overlap"] is False for row in check["rows"])
    assert all(
        row.get("set_button", {}).get("passed", True) is True for row in check["rows"]
    )


@pytest.mark.parametrize("font_scale", capture_script.TRAINING_FONT_SCALES)
@pytest.mark.parametrize("scrollbar_width", [None, 28])
def test_training_setting_scrollbar_clearance_survives_wide_native_scrollbar(
    qapp,
    font_scale: float,
    scrollbar_width: int | None,
) -> None:
    dialog = capture_script._training_setting_dialog()
    try:
        assert dialog.content_scroll is not None
        scroll_bar = dialog.content_scroll.verticalScrollBar()
        assert scroll_bar is not None
        if scrollbar_width is not None:
            scroll_bar.setFixedWidth(scrollbar_width)
        capture_script._apply_training_setting_font_scale(dialog, font_scale)
        _settle(qapp, dialog)
        if scrollbar_width is not None:
            assert scroll_bar.width() == scrollbar_width

        check = capture_script._observe_training_setting_geometry(
            dialog,
            font_scale=font_scale,
        )

        if scrollbar_width is None:
            dialog_layout = dialog.layout()
            assert dialog_layout is not None
            dialog_layout.setContentsMargins(18, 16, 18, 14)
            dialog._fit_dialog_to_content()
            _settle(qapp, dialog)
            with pytest.raises(RuntimeError, match="scrollbar clearance"):
                capture_script._observe_training_setting_geometry(
                    dialog,
                    font_scale=font_scale,
                )
    finally:
        _dispose(qapp, dialog)

    assert check["scrollbar"]["right_gap_px"] <= 1
    assert all(gap >= 20 for gap in check["scrollbar"]["set_horizontal_gaps_px"])
    if scrollbar_width is not None:
        assert check["scrollbar"]["geometry"][2] == scrollbar_width


def test_training_setting_bounds_inflated_native_combo_size_hint(
    qapp, monkeypatch
) -> None:
    dialog = capture_script._training_setting_dialog()
    try:
        assert dialog.evaluation_combo is not None
        monkeypatch.setattr(
            dialog.evaluation_combo, "sizeHint", lambda: QSize(1200, 36)
        )
        dialog._fit_dialog_to_content()
        _settle(qapp, dialog)
        dialog.resize(dialog.width() + 32, dialog.height())
        qapp.processEvents()

        check = capture_script._observe_training_setting_geometry(
            dialog,
            font_scale=1.5,
        )
    finally:
        _dispose(qapp, dialog)

    evaluation = next(row for row in check["rows"] if row["label"] == "Evaluation")
    assert evaluation["contained_in_dialog"] is True
    assert evaluation["input_text_clipped"] is False


def test_training_setting_reserves_native_combo_edit_field_chrome(qapp) -> None:
    class NarrowEditFieldStyle(QProxyStyle):
        def subControlRect(self, control, option, sub_control, widget=None):
            rect = super().subControlRect(control, option, sub_control, widget)
            if (
                control == QStyle.ComplexControl.CC_ComboBox
                and sub_control == QStyle.SubControl.SC_ComboBoxEditField
            ):
                rect.setWidth(max(rect.width() - 190, 0))
            return rect

    dialog = capture_script._training_setting_dialog()
    try:
        assert dialog.evaluation_combo is not None
        native_style = NarrowEditFieldStyle()
        native_style.setParent(dialog.evaluation_combo)
        dialog.evaluation_combo.setStyle(native_style)
        dialog._fit_dialog_to_content()
        _settle(qapp, dialog)

        check = capture_script._observe_training_setting_geometry(
            dialog,
            font_scale=1.5,
        )
    finally:
        _dispose(qapp, dialog)

    evaluation = next(row for row in check["rows"] if row["label"] == "Evaluation")
    assert evaluation["input_text_clipped"] is False


def test_training_setting_reserves_stylesheet_combo_chrome(qapp) -> None:
    dialog = capture_script._training_setting_dialog()
    try:
        assert dialog.evaluation_combo is not None
        capture_script._apply_training_setting_font_scale(dialog, 1.5)
        _settle(qapp, dialog)

        widest = max(
            dialog.evaluation_combo.fontMetrics().horizontalAdvance(
                dialog.evaluation_combo.itemText(index)
            )
            for index in range(dialog.evaluation_combo.count())
        )
        assert dialog.evaluation_combo.width() >= (
            widest + dialog._COMBO_HORIZONTAL_CHROME_FALLBACK
        )
        check = capture_script._observe_training_setting_geometry(
            dialog,
            font_scale=1.5,
        )
    finally:
        _dispose(qapp, dialog)

    evaluation = next(row for row in check["rows"] if row["label"] == "Evaluation")
    assert evaluation["input_text_clipped"] is False


@pytest.mark.parametrize(
    ("damage", "scale", "message"),
    [
        ("overlap", 1.5, r"overlap.*Checkpoint interval"),
        ("clip", 1.0, r"clipped text.*Checkpoint interval"),
        ("set", 1.5, "Set-button column"),
        ("footer", 1.5, "footer geometry"),
        ("early", 1.0, "Early stopping"),
    ],
)
def test_training_setting_geometry_rejects_damaged_controls(
    qapp, damage, scale, message
):
    dialog = capture_script._training_setting_dialog()
    try:
        if damage in {"set", "footer"}:
            capture_script._apply_training_setting_font_scale(dialog, scale)
        _settle(qapp, dialog)
        if damage in {"clip", "overlap"}:
            label = next(
                item
                for item in dialog.findChildren(QLabel, "TrainingSettingLabel")
                if item.text() == "Checkpoint interval (training epochs)"
            )
            if damage == "clip":
                label.setWordWrap(False)
                label.setFixedWidth(30)
            else:
                field = dialog.checkpoint_entry
                assert field is not None
                origin = field.mapTo(dialog, QPoint())
                label.setGeometry(origin.x() - 8, origin.y(), 24, field.height())
        elif damage == "set":
            assert dialog.opt_btn is not None and dialog.opt_label is not None
            dialog.opt_btn.setGeometry(dialog.opt_label.geometry())
        elif damage == "footer":
            box = dialog.findChild(QDialogButtonBox)
            assert box is not None
            box.hide()
        else:
            assert dialog.early_stopping_check is not None
            dialog.early_stopping_check.hide()
        with pytest.raises(RuntimeError, match=message):
            capture_script._observe_training_setting_geometry(dialog, font_scale=scale)
    finally:
        _dispose(qapp, dialog)


@pytest.fixture(scope="module")
def reviewer_capture(offscreen_capture):
    return offscreen_capture(capture_script)


@pytest.fixture
def report(reviewer_capture):
    return json.loads(
        (reviewer_capture / capture_script.EVIDENCE_FILENAME).read_bytes()
    )


def test_manifest_records_fixture_source_qt_and_observed_checks(report):
    payload = report
    assert datetime.fromisoformat(payload["generated_at"]).utcoffset() == timedelta(0)
    assert payload["qt_platform"] == "offscreen"
    source = payload["source_identity"]
    assert (
        source
        == payload["source_identity_at_start"]
        == payload["source_identity_at_end"]
    )
    assert payload["source_capture"] == {
        "source_digest_at_start": source["source_digest"],
        "source_digest_at_end": source["source_digest"],
        "commit_sha": source["commit_sha"],
        "head_tree_sha": source["head_tree_sha"],
    }
    assert (
        payload["fixture"]["sha256"] == hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    )
    geometry = payload["observed_geometry_checks"]["training_setting"]
    assert [row["font_scale_percent"] for row in geometry] == [100, 125, 150]
    assert all(row["passed"] and row["resource_preview"]["visible"] for row in geometry)
    plots = payload["observed_plot_checks"]
    assert [row["plot"] for row in plots] == ["time", "psd"]
    for row in plots:
        assert row["passed"] and row["curve_color_pixel_count"] > 0
        assert {curve["curve"] for curve in row["curve_checks"]} == {
            f"{row['plot']}_original",
            f"{row['plot']}_current",
        }
    assert payload["passed"] is True
    assert tuple(payload["required_surfaces"]) == (
        "preprocess-no-data.png",
        "preprocess-loaded.png",
        "preprocess-loaded-psd.png",
        "preprocess-locked.png",
        "preprocess-unavailable.png",
        "preprocessing-history-no-data.png",
        "preprocessing-history-locked.png",
        "preprocess-filtering-dialog.png",
        "preprocess-filtering-toggled.png",
        "preprocess-filtering-invalid.png",
        "preprocess-rereference-average.png",
        "preprocess-rereference-selected.png",
        "preprocess-rereference-selection-required.png",
        "preprocess-normalize-dialog.png",
        "preprocess-resample-dialog.png",
        "training-history-empty.png",
        "training-setting-100-percent.png",
        "training-setting-125-percent.png",
        "training-setting-150-percent.png",
        "training-setting-100-percent-resource-preview.png",
        "training-setting-125-percent-resource-preview.png",
        "training-setting-150-percent-resource-preview.png",
        "smart-parser-simple.png",
        "smart-parser-regex.png",
        "smart-parser-folder.png",
        "smart-parser-fixed.png",
        "import-review-ready.png",
        "import-review-will-save.png",
        "import-review-loaded-recipe.png",
        "saliency-setting-empty.png",
        "saliency-setting-single-method.png",
        "saliency-setting-multi-method.png",
        "data-splitting-step-2-ratio.png",
        "data-splitting-step-2-cross-validation.png",
    )


def test_published_screenshots_match_visible_states(reviewer_capture, report):
    files = {path.name for path in reviewer_capture.glob("*.png")}
    shots = report["screenshots"]
    assert files == set(shots) == set(report["required_surfaces"])
    for name, record in shots.items():
        path = reviewer_capture / name
        assert record["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        with Image.open(path) as image:
            assert image.getbbox() is not None
            if name.startswith(("saliency-setting-", "data-splitting-step-2-")):
                assert image.width >= 400 and image.height >= 200
    assert (
        shots["preprocess-filtering-dialog.png"]["sha256"]
        != shots["preprocess-filtering-toggled.png"]["sha256"]
    )


@pytest.fixture
def reviewer_evidence(report, tmp_path):
    return {
        "output_dir": tmp_path,
        "source_identity_at_start": report["source_identity_at_start"],
        "source_identity_at_end": report["source_identity_at_end"],
        "fixture_evidence": report["fixture"],
        "geometry_checks": report["observed_geometry_checks"]["training_setting"],
        "plot_checks": report["observed_plot_checks"],
        "generated_at": datetime.fromisoformat(report["generated_at"]),
        "qt_platform": report["qt_platform"],
    }


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("geometry", "geometry check failed"),
        ("plot", "plot check failed"),
        ("source", "source changed"),
        ("font scale", "font scales"),
        ("psd", "time and PSD"),
        ("screenshot", "missing or unreadable"),
        ("duplicate scale", "font scales"),
        ("wrong plot", "time and PSD"),
    ],
)
def test_incomplete_reviewer_evidence_cannot_publish(
    tmp_path, reviewer_capture, reviewer_evidence, damage, reason
):
    if damage == "geometry":
        reviewer_evidence["geometry_checks"][-1].update(passed=False, overlap_count=1)
    elif damage == "plot":
        reviewer_evidence["plot_checks"][0].update(
            passed=False, curve_color_pixel_count=0
        )
    elif damage == "source":
        reviewer_evidence["source_identity_at_end"]["source_digest"] = "f" * 64
    elif damage == "font scale":
        reviewer_evidence["geometry_checks"].pop()
    elif damage == "psd":
        reviewer_evidence["plot_checks"].pop()
    elif damage == "duplicate scale":
        reviewer_evidence["geometry_checks"].append(
            reviewer_evidence["geometry_checks"][0]
        )
    elif damage == "wrong plot":
        reviewer_evidence["plot_checks"][0]["plot"] = "psd"
    else:
        for path in reviewer_capture.glob("*.png"):
            if path.name != "import-review-ready.png":
                shutil.copyfile(path, tmp_path / path.name)

    with pytest.raises(RuntimeError, match=reason):
        capture_script._write_evidence_manifest(**reviewer_evidence)
    assert not (tmp_path / capture_script.EVIDENCE_FILENAME).exists()
