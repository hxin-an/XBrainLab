"""Reviewing saved choices and selecting replacement files."""

from itertools import pairwise
from pathlib import Path

import pytest
from PyQt6.QtCore import QEvent, QObject, QRect, Qt
from PyQt6.QtGui import QScreen
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QLabel,
    QPushButton,
)

from .controls import (
    _gdf_scan,
    _label_text,
    _left_hand_preview,
    _make_dialog,
    _mat_trials,
    _metadata,
    _open_review,
    _pending_preview_dialog,
    _review_action,
    _show_step,
    _show_wizard,
    _single_issue,
    _source_scan,
    _visible_step_text,
)


def test_review_and_import_describes_a_load_only_recipe(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "metadata_preview": [
                _metadata("A01T.gdf", subject="A01", session="T", task="mi", run="01"),
            ],
            "label_carrier_preview": [
                _mat_trials(
                    label_path,
                    label_candidates=["classlabel"],
                    anchor_candidates=["768", "769"],
                    selected_anchor="768",
                    selected_target_event_codes=["768"],
                    placement_method="eeg_event",
                    role="class cue labels",
                    label_row_count=288,
                ),
            ],
        },
        decision="safe",
    )
    _open_review(qtbot, dialog)

    review_text = _visible_step_text(dialog, "Review and Import")

    assert "Import review" in review_text
    assert "Import summary" not in review_text
    assert "EEG data" in review_text
    assert "1 EEG file" in review_text
    assert "A01T.gdf" in review_text
    assert "Label placement" in review_text
    assert "Classlabel" in review_text
    assert "target EEG events 768" in review_text
    assert "Recipe" in review_text
    assert "Not saved" in review_text
    assert "Reuse import settings" in review_text
    assert "Epoch setup" not in review_text
    assert dialog.review.save_recipe_check.text() == "Save recipe"
    assert dialog.review.save_recipe_check.isVisibleTo(dialog)
    assert "Ready to import" not in review_text
    assert "No blocking review items" not in review_text
    assert "Epoch setup will use" not in review_text


def _replacement_dialog(qtbot, kind, saved, current, recording, decision, **options):
    return _make_dialog(
        qtbot,
        scan_result={
            "eeg_files": current if kind == "eeg_file" else [recording],
            "label_carriers": current if kind == "label_carrier" else [],
        },
        preview={
            "recipe_reload_summary": {
                f"{kind}_remap_options": _remap_options(saved, current)
            }
        },
        validation_decision=decision,
        **options,
    )


def _remap_selectors(dialog):
    return [
        widget
        for widget in dialog.review.import_review_card.findChildren(QComboBox)
        if widget.isVisibleTo(dialog)
    ]


def _remap_options(saved, candidates):
    return [
        {
            "saved": path,
            "saved_name": Path(path).name,
            "candidates": [{"path": new, "name": Path(new).name} for new in candidates],
        }
        for path in saved
    ]


@pytest.mark.parametrize("width", [752, 1040])
def test_review_recipe_action_is_optional_and_reports_pending_selection(
    qtbot, monkeypatch, width
):
    # Give both requested widget widths room inside the dialog's screen margins.
    monkeypatch.setattr(
        QScreen, "availableGeometry", lambda self: QRect(0, 0, 1440, 900)
    )
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview=_left_hand_preview(selected_eeg_files=["/tmp/source/A01T.gdf"]),
        validation_decision=_single_issue(
            "safe",
            "Review Metadata",
            "Optional session values were inferred from the selected EEG files.",
            severity="warning",
        ),
    )
    dialog.resize(width, 640)
    _show_step(dialog, "Review and Import", show=True)
    dialog.resize(width, dialog.height())
    qtbot.wait(20)
    assert dialog.width() == width

    assert isinstance(dialog.review.save_recipe_check, QPushButton)
    assert dialog.review.save_recipe_check.isCheckable()
    assert dialog.review.save_recipe_check.text() == "Save recipe"
    assert dialog.apply_button.isEnabled()

    def row_positions():
        return {
            item: cell.summary.geometry()
            for item, cell in dialog.review.review_grid.cells.items()
        }

    before = row_positions()
    for saving in (True, False, True, False):
        qtbot.mouseClick(dialog.review.save_recipe_check, Qt.MouseButton.LeftButton)
        assert dialog.width() == width
        assert dialog.get_result()["save_recipe"] is saving
        assert dialog.review.save_recipe_check.text() == (
            "Cancel save" if saving else "Save recipe"
        )
        recipe = dialog.review.review_grid.cells["Recipe"].summary
        assert recipe.text() == (
            "After successful import" if saving else "Reuse import settings"
        )
        assert dialog.apply_button.isEnabled()
        assert any(
            badge.isVisibleTo(dialog)
            and badge.text() == ("Will save" if saving else "Not saved")
            for badge in dialog.review.import_review_card.findChildren(
                QLabel, "DataImportReviewStatusNeutral"
            )
        )
        positions = row_positions()
        for item in before.keys() - {"Recipe"}:
            assert positions[item] == before[item], item
        assert all(a.bottom() < b.top() for a, b in pairwise(positions.values()))


_REAPPLIED_RECIPE = "Saved recipe choices were reapplied before validation: metadata overrides, event roles."


def test_data_interpretation_preview_dialog_shows_recipe_reload_summary(qtbot):
    dialog = _pending_preview_dialog(
        qtbot,
        recipe_reload_summary={"message": _REAPPLIED_RECIPE},
    )

    _show_step(dialog, "Review and Import")
    rows = {row["item"]: row for row in dialog.review.status_rows()}
    assert rows["Recipe"] == {
        "item": "Recipe",
        "status": "Loaded",
        "summary": "Saved settings applied",
        "action": "Save recipe",
    }


def test_review_keeps_wrapped_recipe_summary_fully_visible(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "recipe_reload_summary": {"message": _REAPPLIED_RECIPE},
        },
        decision="safe",
    )
    dialog.resize(700, 700)
    _show_step(dialog, "Review and Import", show=True)
    qtbot.wait(20)

    summary = dialog.review.review_grid.cells["Recipe"].summary
    required_height = summary.heightForWidth(summary.width())
    summary_bottom = summary.mapTo(
        dialog.review.import_review_card,
        summary.rect().bottomLeft(),
    ).y()

    assert required_height > 0
    assert summary.height() >= required_height
    assert summary_bottom <= dialog.review.import_review_card.contentsRect().bottom()


def test_data_interpretation_preview_dialog_keeps_recipe_trace_out_of_review_actions(
    qtbot,
):
    dialog = _pending_preview_dialog(
        qtbot,
        recipe_trace=[
            "scan:scan-1",
            "candidate:candidate-1",
            "metadata:subject",
            "metadata_override:session",
            "choices:metadata_overrides",
            "choices:event_roles",
            "choices:label_carriers",
        ],
    )

    _show_step(dialog, "Review and Import")
    details = _visible_step_text(dialog, "Review and Import")

    assert "Source scan" not in details
    assert "Interpretation candidate" not in details
    assert "Metadata decision" not in details
    assert "Metadata override" not in details
    assert "Metadata choices" not in details
    assert "Event use choices" not in details
    assert "Label carrier choices" not in details
    assert "saved in the import recipe" not in details
    assert "scan:scan-1" not in details
    assert "candidate:candidate-1" not in details
    assert "metadata:subject" not in details
    assert "choices:metadata_overrides" not in details


def test_data_interpretation_preview_dialog_shows_recipe_reload_diff(qtbot):
    dialog = _pending_preview_dialog(
        qtbot,
        recipe_reload_summary={
            "message": "Saved recipe choices were reapplied before validation.",
            "diff_rows": [
                {
                    "item": "EEG files",
                    "status": "Changed",
                    "detail": (
                        "Matched 1 saved file(s). Missing from scan: "
                        "missing.fif. New in scan: sub-02.fif."
                    ),
                },
                {
                    "item": "Saved choices",
                    "status": "Reapplied",
                    "detail": "metadata overrides, event roles.",
                },
            ],
        },
    )

    _show_step(dialog, "Review and Import")
    recipe = dialog.review.review_grid.cells["Recipe"].summary
    assert "EEG files changed" in recipe.text()
    assert "missing.fif" not in recipe.text()
    details = recipe.toolTip()
    assert "missing.fif" in details
    assert "sub-02.fif" in details
    assert "metadata overrides, event roles" not in details


@pytest.mark.parametrize(
    ("kind", "name", "target", "description"),
    [
        ("eeg_file", "raw.fif", "Choose EEG Data", "EEG file"),
        ("label_carrier", "events.tsv", "Load Labels", "label/event carrier"),
    ],
)
def test_single_recipe_replacement_can_be_applied(
    qtbot, kind, name, target, description
):
    saved = f"/old/old_{name}"
    current = f"/new/renamed_{name}"
    dialog = _replacement_dialog(
        qtbot,
        kind,
        [saved],
        [current],
        "/new/raw.fif",
        _single_issue("blocked", target, f"Missing {description}."),
    )
    dialog.show()
    assert dialog.apply_button.isEnabled()
    assert dialog.apply_button.text() == "Apply Remap"
    assert f"replacement {description}" in dialog.review.confirmation_label.text()
    assert "cannot be applied" not in dialog.review.confirmation_label.text()
    _show_step(dialog, "Review and Import")
    assert dialog.review.confirmation_label.isVisibleTo(dialog)
    assert "Replacement files selected" in dialog.review.confirmation_label.text()
    assert Path(saved).name in _visible_step_text(dialog, "Review and Import")
    [selector] = _remap_selectors(dialog)
    assert selector.currentData() == current
    result = dialog.get_result()
    assert result["confirmed"]
    assert result["choices"][f"{kind}_remap"] == {saved: current}


@pytest.mark.parametrize(
    ("kind", "name", "target"),
    [
        ("eeg_file", "long_recording_name_" * 9 + "eeg.fif", "Choose EEG Data"),
        ("label_carrier", "events.tsv", "Load Labels"),
    ],
)
def test_recipe_replacements_disambiguate_same_named_files(qtbot, kind, name, target):
    saved = [f"/old/{subject}/{name}" for subject in ("sub-01", "sub-02")]
    current = [f"/new/{subject}/{name}" for subject in ("sub-01", "sub-02")]
    dialog = _replacement_dialog(
        qtbot,
        kind,
        saved,
        current,
        "/data/raw.fif",
        _single_issue("blocked", target, "Choose a replacement."),
        initial_step="Review and Import",
    )
    _show_wizard(qtbot, dialog, 752, 700)
    horizontal = dialog.scroll_area.horizontalScrollBar()
    assert horizontal is not None and horizontal.maximum() == 0
    selectors = _remap_selectors(dialog)
    assert len(selectors) == 2
    for old, new in zip(saved, reversed(current), strict=True):
        assert not dialog.apply_button.isEnabled()
        assert not dialog.get_result()["confirmed"]
        selector = next(
            box for box in selectors if Path(old).parent.name in box.accessibleName()
        )
        texts = {selector.itemText(selector.findData(path)) for path in current}
        assert len(texts) == 2
        for path in current:
            assert Path(path).parent.name in selector.itemText(selector.findData(path))
        selector.setCurrentIndex(selector.findData(new))
    assert dialog.apply_button.isEnabled()
    assert dialog.get_result()["choices"][f"{kind}_remap"] == dict(
        zip(saved, reversed(current), strict=True)
    )


def test_recipe_remap_selection_refreshes_every_visible_review_state(qtbot):
    old_eeg = "/tmp/source/old_raw.fif"
    old_events = "/tmp/source/old_events.tsv"
    first_eeg = "/tmp/source/sub-01_raw.fif"
    second_eeg = "/tmp/source/sub-02_raw.fif"
    new_events = "/tmp/source/sub-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([first_eeg, second_eeg], [new_events]),
        preview={
            "recipe_reload_summary": {
                "message": "Saved recipe choices require replacement files.",
                "eeg_file_remap_options": _remap_options(
                    [old_eeg], [first_eeg, second_eeg]
                ),
                "label_carrier_remap_options": _remap_options(
                    [old_events], [new_events]
                ),
            },
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": [
                "Selected EEG file(s) were not found in the current scan: old_raw.fif.",
                "Saved label/event carrier(s) were not found in the current scan: old_events.tsv.",
            ],
            "action_items": [
                _review_action(
                    target_step="Choose EEG Data",
                    issue="Selected EEG file is missing.",
                    severity="blocked",
                ),
                _review_action(
                    target_step="Load Labels",
                    issue="Saved label/event carrier is missing.",
                    severity="blocked",
                ),
            ],
        },
    )
    dialog.resize(1040, 820)
    _show_step(dialog, "Review and Import", show=True)
    qtbot.wait(10)

    eeg_selector = dialog.review._eeg_file_remap_widgets[old_eeg]
    label_selector = dialog.review._label_carrier_remap_widgets[old_events]
    recipe_label = dialog.review.review_grid.cells["Recipe"].summary
    for selector in (eeg_selector, label_selector):
        assert selector.isVisibleTo(dialog)
        assert dialog.review.import_review_card.isAncestorOf(selector)
        assert recipe_label.mapTo(dialog, recipe_label.rect().bottomLeft()).y() < (
            selector.mapTo(dialog, selector.rect().topLeft()).y()
        )
    assert label_selector.currentData() == new_events
    assert not dialog.apply_button.isEnabled()

    class ClearOnEnable(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.EnabledChange and watched.isEnabled():
                watched.removeEventFilter(self)
                eeg_selector.setCurrentIndex(0)
            return False

    observer = ClearOnEnable()
    for button in (dialog.apply_button, dialog.review.save_recipe_check):
        button.installEventFilter(observer)
        eeg_selector.setCurrentIndex(1)
        assert eeg_selector.currentIndex() == 0
        assert not dialog.apply_button.isEnabled()
        assert not dialog.review.save_recipe_check.isEnabled()
        assert not dialog.review.save_recipe_check.isChecked()
        assert (
            "Replacement files selected" not in dialog.review.confirmation_label.text()
        )
        assert dialog.review.review_actions_panel.isVisibleTo(dialog)
        assert not dialog.get_result()["confirmed"]

    eeg_selector.setCurrentIndex(eeg_selector.findData(second_eeg))
    qtbot.wait(20)

    review_rows = {row["item"]: row for row in dialog.review.status_rows()}
    action_text = _label_text(dialog.review.review_actions_panel)

    assert dialog.apply_button.isEnabled()
    assert dialog.review.confirmation_label.isVisibleTo(dialog)
    assert "Replacement files selected" in dialog.review.confirmation_label.text()
    assert review_rows["Recipe"]["status"] == "Not saved"
    assert review_rows["Recipe"]["action"] == "Save recipe"
    assert "Resolve blocking items" not in review_rows["Recipe"]["summary"]
    assert "Cannot import yet" not in action_text
    assert not dialog.review.review_actions_panel.isVisibleTo(dialog)
    _show_step(dialog, "Match Labels")
    _show_step(dialog, "Review and Import")
    assert eeg_selector.isVisibleTo(dialog)
    assert eeg_selector.currentData() == second_eeg
    assert label_selector.isVisibleTo(dialog)
    assert label_selector.currentData() == new_events
    assert dialog.apply_button.text() == "Apply Remap"
    qtbot.mouseClick(dialog.apply_button, Qt.MouseButton.LeftButton)
    assert dialog.result() == QDialog.DialogCode.Accepted
    choices = dialog.get_result()["choices"]
    assert choices["eeg_file_remap"] == {old_eeg: second_eeg}
    assert choices["label_carrier_remap"] == {old_events: new_events}
