from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from PyQt6 import sip
from PyQt6.QtCore import QPoint, QSize
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QLabel

import scripts.validation.capture_data_import_wizard_steps as capture_script
from scripts.validation.human_like_walkthrough.readiness import (
    assert_consecutive_complete_frames,
    assert_region_matches_reference,
    capture_stable_pair,
)


def test_default_data_import_evidence_uses_dev_artifact_namespace() -> None:
    expected = (
        capture_script.ROOT / "build" / "dev-artifacts" / "data-import-wizard-steps"
    )

    assert expected == capture_script.DEFAULT_OUTPUT_DIR


def test_compact_wizard_controls_preserve_step_names_and_next_action(qtbot, qapp):
    spec = next(
        spec
        for spec in capture_script.CANONICAL_SPECS
        if spec.filename == "01-choose-eeg-data-760px.png"
    )
    dialog = spec.dialog_factory()
    qtbot.addWidget(dialog)
    capture_script._prepare_capture(dialog, spec, qapp)
    # The same width can display either form depending on the native font.
    compact_steps = (
        ("1. EEG", "Choose EEG Data"),
        ("2. Labels", "Load Labels"),
        ("3. Details", "Review Metadata"),
        ("4. Match", "Match Labels"),
        ("5. Review", "Review and Import"),
    )
    for label, (text, title) in zip(dialog.step_labels, compact_steps, strict=True):
        label.setText(text)
        label.setToolTip(title)
    controls = capture_script._canonical_text_controls(dialog, spec)
    assert dialog.next_button in controls
    assert dialog.next_button.text() == "Next: Load Labels"

    dialog.apply_button.show()
    with pytest.raises(RuntimeError, match="Primary action"):
        capture_script._canonical_text_controls(dialog, spec)
    dialog.apply_button.hide()

    label = dialog.step_labels[2]
    label.setToolTip("")
    with pytest.raises(RuntimeError, match="lose their full names"):
        capture_script._canonical_text_controls(dialog, spec)
    label.setToolTip("Review Metadata")
    dialog.next_button.setText("Next: Match Labels")
    with pytest.raises(RuntimeError, match="Primary action"):
        capture_script._canonical_text_controls(dialog, spec)


def test_unstable_pair_restarts_both_frames_and_keeps_only_the_last_observation(
    tmp_path,
):
    output = tmp_path / "selected.png"
    frames = iter(("white", "black", "red", "red"))

    def capture(path, attempt):
        color = next(frames)
        Image.new("RGB", (16, 12), color).save(path)
        return path, attempt, color

    ratio, final = capture_stable_pair(output, capture)
    assert ratio == 0 and final == (output, 1, "red")
    assert list(tmp_path.iterdir()) == [output]


def test_nested_placement_capture_keeps_full_logical_artifact_name(
    qtbot,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spec = capture_script.PLACEMENT_SPECS[0]
    checked = []

    widget = QLabel("Placement mode")
    qtbot.addWidget(widget)
    widget.show()
    target = tmp_path / spec.filename
    target.parent.mkdir()
    grabs = []

    class Screen:
        def grabWindow(self, root, x, y, width, height):
            grabs.append((root, QPoint(x, y), QSize(width, height)))
            return widget.grab()

    monkeypatch.setattr(widget, "screen", Screen)
    monkeypatch.setattr(capture_script.QApplication, "platformName", lambda: "xcb")
    monkeypatch.setattr(
        capture_script,
        "_assert_complete_capture_frame",
        lambda _widget, path, spec: checked.append((path, spec.filename)),
    )
    with pytest.raises(RuntimeError, match="does not match"):
        capture_script._capture(widget, tmp_path / target.name, spec)
    capture_script._capture(widget, target, spec)

    assert list(target.parent.iterdir()) == [target]
    assert checked == [
        (target.with_name(f".{target.stem}-frame-1.png"), spec.filename),
        (target, spec.filename),
    ]
    assert grabs == [(0, widget.mapToGlobal(QPoint()), widget.size())] * 2


def test_canonical_capture_specs_define_unique_complete_inventory():
    specs = capture_script.CANONICAL_SPECS
    specified_names = {spec.filename for spec in specs}

    assert len(specs) == len(specified_names)
    assert len(specs) == 11
    assert [spec.filename for spec in specs if not spec.has_wizard_chrome] == [
        "04-match-labels-conversion-table-format-dialog.png"
    ]


def test_capture_specs_cover_responsive_and_semantic_review_evidence(qtbot):
    specs = capture_script.CANONICAL_SPECS
    wizard_specs = [spec for spec in specs if spec.has_wizard_chrome]

    assert {760, 1040, 1220} <= {spec.expected_size[0] for spec in wizard_specs}
    dialogs = {
        spec.filename: spec.dialog_factory()
        for spec in wizard_specs
        if "load-labels-many" in spec.filename or "bids-events" in spec.filename
    }
    for dialog in dialogs.values():
        qtbot.addWidget(dialog)
    for name in ("02-load-labels-many.png", "02-load-labels-many-1040px.png"):
        carriers = dialogs[name].preview["label_carrier_preview"]
        assert len(carriers) == 12
        assert sum(row["source_kind"] == "user_added" for row in carriers) == 6
    bids = dialogs["04-match-labels-bids-events.png"]
    assert bids.scan_result["bids"]["is_bids"]
    assert bids.preview["label_carrier_preview"][0]["format"] == "BIDS events"
    recording = bids.file_tree.topLevelItem(0)
    assert recording is not None
    assert [recording.text(column) for column in range(5)] == [
        "sub-01_task-mi_run-01_raw.fif",
        "01",
        "",
        "mi",
        "01",
    ]
    advanced = [spec for spec in wizard_specs if spec.expanded_advanced_details]
    assert [(spec.filename, spec.expected_size) for spec in advanced] == [
        ("04-match-labels-internal-advanced-760px.png", (760, 900))
    ]
    assert {
        spec.filename: spec.expected_size
        for spec in wizard_specs
        if spec.step_title == "Review and Import"
    } == {
        "05-review-and-import.png": capture_script.REVIEW_COMPACT_SIZE,
    }
    assert all(
        f"{spec.expected_size[0]}px" in spec.filename
        for spec in wizard_specs
        if spec.expected_size[0] != 1220
    )


def test_reference_crop_guard_rejects_two_identical_same_theme_damaged_frames(
    tmp_path,
):
    reference = Image.new("RGB", (260, 80), "#1e1e1e")
    draw = ImageDraw.Draw(reference)
    draw.rectangle((8, 8, 251, 71), outline="#5b7db1", width=2)
    for left, width in ((24, 18), (50, 30), (88, 22), (120, 34), (164, 20)):
        draw.rectangle((left, 30, left + width, 45), fill="#f2f2f2")
    screenshot = Image.new("RGB", (320, 140), "#1e1e1e")
    screenshot.paste(reference, (30, 30))
    first = tmp_path / "damaged-first.png"
    second = tmp_path / "damaged-second.png"
    damaged = screenshot.copy()
    ImageDraw.Draw(damaged).rectangle((30, 30, 289, 109), fill="#1e1e1e")
    damaged.save(first)
    damaged.save(second)

    assert assert_consecutive_complete_frames(first, second) == 0.0
    for frame in (first, second):
        with pytest.raises(RuntimeError, match="reference render"):
            assert_region_matches_reference(
                frame,
                (30, 30, 290, 110),
                reference,
                surface_name="Required action text",
            )


def test_data_import_capture_releases_dialog_before_next_spec(
    qapp, monkeypatch, tmp_path
):
    dialogs: list[QLabel] = []

    def create():
        assert all(sip.isdeleted(previous) for previous in dialogs)
        dialogs.append(QLabel("Next capture"))
        return dialogs[-1]

    spec = replace(capture_script.CANONICAL_SPECS[0], dialog_factory=create)
    monkeypatch.setattr(capture_script, "_prepare_capture", lambda *_: None)
    monkeypatch.setattr(capture_script, "_capture", lambda *_: None)
    capture_script._capture_specs_in_process([spec, spec], tmp_path)
    assert len(dialogs) == 2 and sip.isdeleted(dialogs[-1])


@pytest.mark.parametrize("placement_result", ["success", "missing", "failed"])
def test_complete_capture_isolates_four_scenario_families_and_one_placement_batch(
    monkeypatch, tmp_path, placement_result
):
    specs = capture_script.CANONICAL_SPECS
    placement = capture_script.PLACEMENT_SPECS
    batches: list[list[str]] = []

    def run(command, *, env, **_kwargs):
        assert command[:8] == [
            "/usr/bin/xvfb-run",
            "-a",
            "-s",
            "-screen 0 1600x1400x24",
            capture_script.sys.executable,
            str(Path(capture_script.__file__).resolve()),
            "--output-dir",
            str(tmp_path),
        ]
        assert env["QT_QPA_PLATFORM"] == "xcb"
        arguments = command[8:]
        assert arguments[0] == "--capture-family"
        assert env["XBRAINLAB_WIZARD_SOURCE_DIGEST"] == "a" * 64
        family = arguments[1]
        names = [spec.filename for spec in capture_script.CAPTURE_FAMILIES[family]]
        if family == "placement":
            assert names == [spec.filename for spec in placement]
            assert len(batches) == 4
            if placement_result == "failed":
                return subprocess.CompletedProcess(command, 3)
            if placement_result == "missing":
                return subprocess.CompletedProcess(command, 0)
        else:
            batches.append(names)
        for name in names:
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_bytes(b"png")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(capture_script.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(capture_script.subprocess, "run", run)

    def capture():
        capture_script._capture_specs_in_isolated_processes(tmp_path, "a" * 64)

    if placement_result == "success":
        capture()
    else:
        reason = "exit 3" if placement_result == "failed" else "did not publish"
        with pytest.raises(RuntimeError, match=reason):
            capture()

    assert [{name[:2] for name in batch} for batch in batches] == [
        {"01", "03"},
        {"02"},
        {"04"},
        {"05"},
    ]
    assert sorted(name for batch in batches for name in batch) == sorted(
        spec.filename for spec in specs
    )


def test_data_import_capture_rejects_non_xcb_platforms():
    capture_script._require_xcb_capture("xcb")

    with pytest.raises(RuntimeError, match="xcb"):
        capture_script._require_xcb_capture("offscreen")


def test_capture_png_normalization_writes_plain_rgb(qapp, tmp_path):
    screenshot = tmp_path / "qt-capture.png"
    pixmap = QPixmap(12, 8)
    pixmap.fill(QColor(12, 34, 56, 120))
    capture_script.save_capture_png(pixmap, screenshot, optimize=True)
    with Image.open(screenshot) as normalized:
        assert normalized.mode == "RGB"
        assert normalized.size == (12, 8)
        assert "dpi" not in normalized.info

    pixmap.fill(QColor("black"))
    with pytest.raises(RuntimeError, match="nearly black"):
        capture_script.save_capture_png(pixmap, screenshot, optimize=True)


def test_review_import_capture_has_no_unresolved_primary_decision(qtbot, tmp_path):
    dialog = capture_script.fixtures.review_import_dialog()
    qtbot.addWidget(dialog)
    dialog.resize(QSize(*capture_script.DEFAULT_SIZE))
    dialog.show()
    dialog.resize(QSize(*capture_script.DEFAULT_SIZE))
    dialog._go_to_step(dialog._step_titles.index("Review and Import"))
    qtbot.wait(1)

    review_specs = {
        spec.primary_action
        for spec in capture_script.CANONICAL_SPECS
        if spec.step_title == "Review and Import"
    }
    assert review_specs == {dialog.apply_button.text()} == {"Confirm and Import"}
    assert dialog.apply_button.isEnabled()
    assert dialog.apply_button.isVisibleTo(dialog)
    assert not dialog.review_actions_panel.isVisibleTo(dialog)
    vertical = dialog.scroll_area.verticalScrollBar()
    assert vertical is not None
    assert vertical.maximum() == 0
    assert vertical.isVisible() is False
    capture_script._assert_single_vertical_scroll_owner(
        dialog,
        tmp_path / "test-review.png",
    )
    assert (
        dialog._review_summary_value_labels["Resource check"].text()
        == "Estimated RAM 2.0 GB / Available RAM 24.0 GB"
    )
    assert "Optional session values were inferred" in (
        dialog._review_summary_value_labels["Metadata"].text()
    )


def test_review_import_releases_stale_conservative_summary_row_height(qtbot):
    dialog = capture_script.fixtures.review_import_dialog()
    qtbot.addWidget(dialog)
    dialog.resize(QSize(*capture_script.DEFAULT_SIZE))
    dialog.show()
    dialog._go_to_step(dialog._step_titles.index("Review and Import"))
    qtbot.wait(20)

    summary = dialog._review_summary_value_labels["Resource check"]
    layout = dialog._review_import_rows_layout
    index = layout.indexOf(summary)
    assert index >= 0
    row = layout.getItemPosition(index)[0]
    assert row is not None
    stale_height = summary.minimumHeight() + 40
    summary.setMinimumHeight(stale_height)
    layout.setRowMinimumHeight(row, stale_height)

    dialog._sync_review_import_row_heights()

    assert summary.minimumHeight() < stale_height
    assert layout.rowMinimumHeight(row) == summary.minimumHeight()


def test_capture_step_navigation_resets_hidden_horizontal_scroll(qtbot, tmp_path):
    dialog = capture_script.fixtures.review_import_dialog()
    qtbot.addWidget(dialog)
    dialog.resize(QSize(*capture_script.DEFAULT_SIZE))
    with qtbot.waitExposed(dialog):
        dialog.show()

    horizontal = dialog.scroll_area.horizontalScrollBar()
    assert horizontal is not None
    horizontal.setValue(horizontal.maximum())
    dialog._go_to_step(dialog._step_titles.index("Review and Import"))
    qtbot.wait(1)

    assert horizontal.value() == horizontal.minimum()
    capture_script._assert_step_navigation_visible(
        dialog,
        tmp_path / "test-review.png",
    )


def test_capture_pixel_guard_rejects_styled_but_unpainted_step_navigation(
    qtbot,
    tmp_path,
    qapp,
):
    spec = next(
        spec
        for spec in capture_script.CANONICAL_SPECS
        if spec.filename == "01-choose-eeg-data.png"
    )
    dialog = spec.dialog_factory()
    qtbot.addWidget(dialog)
    capture_script._prepare_capture(dialog, spec, qapp)
    screenshot = tmp_path / "missing-step-labels.png"
    image = capture_script.qt_reference_image(dialog.grab())
    controls = capture_script._canonical_text_controls(dialog, spec)
    image.save(screenshot)
    capture_script._assert_text_controls_rendered(
        dialog, screenshot, controls, surface_name="Wizard"
    )
    draw = ImageDraw.Draw(image)
    for label in dialog.step_labels:
        top_left = label.mapTo(dialog, QPoint(0, 0))
        draw.rectangle(
            (
                top_left.x(),
                top_left.y(),
                top_left.x() + label.width() - 1,
                top_left.y() + label.height() - 1,
            ),
            fill="#23303a",
            outline="#5b7db1",
        )
    image.save(screenshot)

    with pytest.raises(RuntimeError, match=r"reference render|not fully rendered"):
        capture_script._assert_text_controls_rendered(
            dialog, screenshot, controls, surface_name="Wizard"
        )


def test_required_region_guard_rejects_large_same_theme_content_erasure(
    qtbot,
    tmp_path,
):
    dialog = capture_script.fixtures.review_import_dialog()
    qtbot.addWidget(dialog)
    dialog.resize(QSize(*capture_script.DEFAULT_SIZE))
    dialog.show()
    dialog._go_to_step(dialog._step_titles.index("Review and Import"))
    qtbot.wait(20)
    screenshot = tmp_path / "erased-content.png"
    capture_script.save_capture_png(dialog.grab(), screenshot, optimize=True)
    with Image.open(screenshot) as captured:
        damaged = captured.convert("RGB")
    top_left = dialog.scroll_area.mapTo(dialog, QPoint(0, 0))
    ImageDraw.Draw(damaged).rectangle(
        (
            top_left.x(),
            top_left.y(),
            top_left.x() + dialog.scroll_area.width() - 1,
            top_left.y() + dialog.scroll_area.height() - 1,
        ),
        fill="#1e1e1e",
    )
    damaged.save(screenshot)

    with (
        Image.open(screenshot) as frame,
        pytest.raises(RuntimeError, match="reference render"),
    ):
        capture_script._assert_wizard_content(dialog, frame)


@pytest.mark.parametrize(
    "spec",
    (*capture_script.CANONICAL_SPECS, *capture_script.PLACEMENT_SPECS),
    ids=lambda spec: spec.filename,
)
def test_real_dialog_frame_meets_capture_contract(spec, qtbot, qapp, tmp_path):
    """Exercise all rendered controls and sizes without claiming native xcb capture."""
    dialog = spec.dialog_factory()
    qtbot.addWidget(dialog)
    capture_script._prepare_capture(dialog, spec, qapp)
    if spec.has_wizard_chrome:
        # The metadata editor must act on the same recordings as the scan.
        assert dialog.file_tree.recording_paths() == dialog.scan_result["eeg_files"]
    screen = dialog.screen()
    if (
        screen
        and screen.geometry().size().expandedTo(dialog.frameSize())
        == screen.geometry().size()
    ):
        assert screen.geometry().contains(dialog.frameGeometry())
    screenshot = tmp_path / Path(spec.filename).name
    capture_script.save_capture_png(dialog.grab(), screenshot, optimize=True)
    capture_script._assert_complete_capture_frame(dialog, screenshot, spec)


def test_review_guard_rejects_erased_recipe_summary(qtbot, tmp_path):
    dialog = capture_script.fixtures.review_import_dialog()
    qtbot.addWidget(dialog)
    dialog.resize(QSize(*capture_script.REVIEW_COMPACT_SIZE))
    dialog.show()
    dialog._go_to_step(dialog._step_titles.index("Review and Import"))
    qtbot.wait(1)

    screenshot = tmp_path / "erased-recipe.png"
    assert dialog.grab().save(str(screenshot))
    recipe = dialog._review_summary_value_labels["Recipe"]
    top_left = recipe.mapTo(dialog, QPoint(0, 0))
    with Image.open(screenshot) as captured:
        image = captured.convert("RGB")
    ImageDraw.Draw(image).rectangle(
        (
            top_left.x(),
            top_left.y(),
            top_left.x() + recipe.width() - 1,
            top_left.y() + recipe.height() - 1,
        ),
        fill="#242424",
    )
    image.save(screenshot)

    with pytest.raises(
        RuntimeError, match=r"Import review.*(reference render|not fully rendered)"
    ):
        capture_script._assert_review_surface_rendered(dialog, screenshot)


def test_review_artifact_guard_rejects_qt_dpi_metadata(tmp_path):
    spec = next(
        spec
        for spec in capture_script.CANONICAL_SPECS
        if spec.step_title == "Review and Import"
    )
    screenshot = tmp_path / spec.filename
    Image.new("RGB", spec.expected_size, "#eeeeee").save(screenshot, dpi=(96, 96))

    with pytest.raises(RuntimeError, match="DPI metadata"):
        capture_script._assert_canonical_png_artifact(screenshot, spec)
