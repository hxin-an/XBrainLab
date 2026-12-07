"""Resource review, confirmation and saved recipe replay."""

from itertools import pairwise
from pathlib import Path

import pytest
from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QScreen
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QLabel,
    QPushButton,
)

from .controls import (
    _click_button,
    _gdf_scan,
    _make_dialog,
    _review_action,
    _show_step,
    _validation_decision,
    _visible_class_editors,
    _visible_step_text,
)


def test_review_and_import_renders_structured_resource_preflight(qtbot):
    resource_preflight = {
        "risk_level": "safe",
        "requires_confirmation": False,
        "issues": [],
        "warnings": [],
        "unknowns": [],
        "message": "Resource check: Safe",
        "required_memory_bytes": 2 * 1024**3,
        "available_memory_bytes": 8 * 1024**3,
        "total_memory_bytes": 16 * 1024**3,
        "used_memory_bytes": 8 * 1024**3,
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "", "decision": "safe"},
                },
            ],
            "label_carrier_preview": [
                {
                    "path": "/tmp/source/A01T_events.tsv",
                    "name": "A01T_events.tsv",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                },
            ],
            "resource_preflight": resource_preflight,
        },
        validation_decision={"decision": "safe"},
    )

    _show_step(dialog, "Review and Import")
    review_text = _visible_step_text(dialog, "Review and Import")

    assert "Resource check" in review_text
    assert "Safe" in review_text
    assert "Estimated RAM 2.0 GB / Available RAM 8.0 GB" in review_text


def test_review_resource_check_replaces_status_from_changed_preview_result(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "metadata_preview": [],
            "resource_preflight": {
                "risk_level": "safe",
                "required_memory_bytes": 1 * 1024**3,
                "available_memory_bytes": 8 * 1024**3,
                "message": "Resource check: Safe",
            },
        },
        validation_decision={"decision": "safe"},
    )
    _show_step(dialog, "Review and Import")
    assert "Safe" in _visible_step_text(dialog, "Review and Import")

    changed_command_result = {
        "preview": {
            **dialog.preview,
            "resource_preflight": {
                "risk_level": "blocking",
                "required_memory_bytes": 12 * 1024**3,
                "available_memory_bytes": 8 * 1024**3,
                "message": "Dataset is too large to load safely.",
            },
        }
    }
    dialog.preview = changed_command_result["preview"]
    dialog._refresh_review_import_summary()
    dialog._sync_apply_state()
    qtbot.wait(0)

    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Blocking" in review_text
    assert "Estimated RAM 12.0 GB / Available RAM 8.0 GB" in review_text
    assert "Estimated RAM 1.0 GB" not in review_text
    assert dialog.apply_button.isEnabled() is False
    assert dialog.can_submit_for_backend_review() is False
    assert dialog.get_result()["confirmed"] is False
    go_to_data = next(
        button
        for button in dialog.findChildren(QPushButton)
        if button.text() == "Go to EEG Data" and button.isVisibleTo(dialog)
    )
    go_to_data.click()
    assert dialog.step_stack.currentIndex() == dialog._step_titles.index(
        "Choose EEG Data"
    )


def test_edited_draft_cannot_recheck_legacy_blocker_without_typed_actions(qtbot):
    legacy_action = _review_action(
        target_step="Review Metadata",
        issue="Subject metadata is missing.",
        severity="blocked",
    )
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "", "decision": "blocked"},
                    "session": {"value": "", "decision": "optional"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "01", "decision": "safe"},
                }
            ],
            "class_map": {"769": "left hand"},
            "event_roles": {"internal_events": "class cue"},
            "action_items": [legacy_action],
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": ["Subject metadata is missing."],
        },
    )

    metadata_item = dialog.file_tree.topLevelItem(0)
    assert metadata_item is not None
    metadata_item.setText(1, "A01")
    dialog._sync_apply_state()

    assert dialog._has_unresolved_required_decisions() is False
    assert dialog._validation_review_contract().is_valid is False
    assert dialog._edited_choices_can_resolve_blocker() is False
    assert dialog.can_submit_for_backend_review() is False
    assert dialog.apply_button.isEnabled() is False
    _show_step(dialog, "Review and Import")
    assert "Subject metadata is missing." not in _visible_step_text(
        dialog, "Review and Import"
    )


def test_review_resource_check_uses_contract_risk_language(qtbot):
    dialog = _make_dialog(
        qtbot,
        validation_decision={"decision": "safe"},
    )

    expected = {
        "safe": ("Safe", ""),
        "warning": ("Warning", ""),
        "blocking": ("Blocking", "Go to EEG Data"),
        "unknown": ("Unknown", ""),
    }
    for risk_level, (status, action) in expected.items():
        dialog.preview = {
            "resource_preflight": {
                "risk_level": risk_level,
                "message": f"Backend resource status: {risk_level}",
            }
        }

        row = dialog._resource_check_status_row()

        assert row["status"] == status
        assert row["summary"] == f"Backend resource status: {risk_level}"
        assert row["action"] == action


def test_import_review_refresh_detaches_previous_rows_before_rebuild(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        validation_decision=_validation_decision("safe"),
    )
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(10)

    previous_rows = [
        widget
        for widget in dialog.findChildren(QLabel)
        if widget.objectName().startswith("DataImportReview")
        and widget.isVisibleTo(dialog)
    ]
    assert previous_rows

    dialog._refresh_review_import_summary()

    assert all(widget.parent() is None for widget in previous_rows)
    assert all(not widget.isVisibleTo(dialog) for widget in previous_rows)


def test_review_and_import_describes_a_load_only_recipe(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": "T", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "01", "decision": "safe"},
                },
            ],
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "label_candidates": ["classlabel"],
                    "anchor_candidates": ["768", "769"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "768",
                    "selected_target_event_codes": ["768"],
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "placement_method": "eeg_event",
                    "role": "class cue labels",
                    "label_row_count": 288,
                },
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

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
    assert dialog.save_recipe_check.text() == "Save recipe"
    assert dialog.save_recipe_check.isVisibleTo(dialog)
    assert "Ready to import" not in review_text
    assert "No blocking review items" not in review_text
    assert "Epoch setup will use" not in review_text


def test_review_and_import_metadata_summary_uses_manual_edits(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "", "decision": "needs_confirmation"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "01", "decision": "safe"},
                },
            ],
        },
        validation_decision=_validation_decision("safe"),
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review Metadata")
    qtbot.wait(0)

    item = dialog.file_tree.topLevelItem(0)
    assert item is not None
    item.setText(1, "A01")
    item.setText(2, "T")

    _show_step(dialog, "Review and Import")
    qtbot.wait(0)
    review_text = _visible_step_text(dialog, "Review and Import")

    assert "Import review" in review_text
    assert "Metadata" in review_text
    assert "Ready" in review_text
    assert "Missing subject" not in review_text
    assert "Missing session" not in review_text


def test_save_recipe_and_import_do_not_require_optional_task_or_epoch_setup(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "", "decision": "needs_confirmation"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "", "decision": "needs_confirmation"},
                    "run": {"value": "", "decision": "needs_confirmation"},
                },
            ],
            "class_map": {"769": "left hand"},
            "event_roles": {"internal_events": "event role candidates"},
            "epoch_handoff": {
                "ready": False,
                "supervised_ready": False,
                "supervised_blockers": ["Epoch setup is incomplete."],
            },
        },
        validation_decision=_validation_decision("safe"),
    )

    assert not dialog.apply_button.isEnabled()
    assert not dialog.save_recipe_check.isEnabled()
    assert not dialog.save_recipe_check.isChecked()

    item = dialog.file_tree.topLevelItem(0)
    assert item is not None
    item.setText(1, "A01")
    dialog._sync_apply_state()

    assert dialog.apply_button.isEnabled()
    assert dialog.save_recipe_check.isEnabled()
    assert not dialog.save_recipe_check.isChecked()
    review_rows = {row["item"]: row for row in dialog._review_import_status_rows()}
    assert review_rows["Metadata"]["status"] == "Ready with notes"
    assert review_rows["Recipe"]["status"] == "Not saved"
    assert "Epoch" not in review_rows["Recipe"]["summary"]

    dialog.save_recipe_check.click()
    assert dialog.save_recipe_check.isChecked()
    item.setText(2, "T")
    dialog._sync_apply_state()
    assert dialog.save_recipe_check.isChecked()


def test_bids_optional_task_and_run_do_not_block_import_or_recipe(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/bids",
            "source_kind": "bids",
            "bids": {"is_bids": True},
            "eeg_files": ["/tmp/bids/sub-01_eeg.edf"],
        },
        preview={
            "summary": "Found 1 EEG file(s).",
            "selected_eeg_files": ["/tmp/bids/sub-01_eeg.edf"],
            "metadata_preview": [
                {
                    "file": "sub-01_eeg.edf",
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "", "decision": "needs_confirmation"},
                    "run": {"value": "", "decision": "needs_confirmation"},
                }
            ],
            "class_map": {"1": "class 1"},
            "event_roles": {"internal_events": "event role candidates"},
            "internal_event_preview": {
                "names_reliable": True,
                "candidate_label_events": [
                    {"event_code": "1", "class_name": "class 1", "event_count": 1},
                ],
                "not_used_events": [],
            },
            "epoch_handoff": {
                "ready": False,
                "supervised_ready": False,
                "supervised_blockers": ["Epoch setup is incomplete."],
            },
        },
        validation_decision=_validation_decision("safe"),
    )

    rows = {row["item"]: row for row in dialog._review_import_status_rows()}
    assert dialog.apply_button.isEnabled()
    assert rows["Metadata"]["status"] == "Ready with notes"
    assert "task, run" in rows["Metadata"]["summary"]
    assert rows["Recipe"]["status"] == "Not saved"
    assert "Epoch" not in rows["Recipe"]["summary"]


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
        preview={
            "summary": "Found 1 EEG file(s).",
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "", "decision": "needs_confirmation"},
                    "run": {"value": "", "decision": "needs_confirmation"},
                }
            ],
            "class_map": {"769": "left hand"},
            "event_roles": {"internal_events": "event role candidates"},
        },
        validation_decision=_validation_decision(
            "safe",
            [
                _review_action(
                    target_step="Review Metadata",
                    issue="Optional session values were inferred from the selected EEG files.",
                    severity="warning",
                )
            ],
        ),
    )
    dialog.resize(width, 640)
    dialog.show()
    _show_step(dialog, "Review and Import")
    dialog.resize(width, dialog.height())
    qtbot.wait(20)
    assert dialog.width() == width

    assert isinstance(dialog.save_recipe_check, QPushButton)
    assert dialog.save_recipe_check.isCheckable()
    assert dialog.save_recipe_check.text() == "Save recipe"
    assert dialog.apply_button.isEnabled()

    def row_positions():
        return {
            item: label.geometry()
            for item, label in dialog._review_summary_value_labels.items()
        }

    before = row_positions()
    for saving in (True, False, True, False):
        qtbot.mouseClick(dialog.save_recipe_check, Qt.MouseButton.LeftButton)
        assert dialog.width() == width
        assert dialog.get_result()["save_recipe"] is saving
        assert dialog.save_recipe_check.text() == (
            "Cancel save" if saving else "Save recipe"
        )
        recipe = dialog._review_summary_value_labels["Recipe"]
        assert recipe.text() == (
            "After successful import" if saving else "Reuse import settings"
        )
        assert dialog.apply_button.isEnabled()
        assert any(
            badge.isVisibleTo(dialog)
            and badge.text() == ("Will save" if saving else "Not saved")
            for badge in dialog.import_review_card.findChildren(
                QLabel, "DataImportReviewStatusNeutral"
            )
        )
        positions = row_positions()
        for item in before.keys() - {"Recipe"}:
            assert positions[item] == before[item], item
        assert all(a.bottom() < b.top() for a, b in pairwise(positions.values()))


def test_skipped_labels_review_keeps_metadata_notes_and_resource_estimate(qtbot):
    events = "/tmp/source/A01T_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "bids": {"is_bids": True, "events_files": [events]},
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": [events],
        },
        preview={
            "selected_eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carrier_preview": [
                {"path": events, "name": Path(events).name, "format": "BIDS events"}
            ],
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "", "decision": "needs_confirmation"},
                    "run": {"value": "", "decision": "needs_confirmation"},
                }
            ],
            "class_map": {"769": "left hand"},
            "event_roles": {"internal_events": "event role candidates"},
            "resource_preflight": {
                "risk_level": "safe",
                "required_memory_bytes": 128 * 1024 * 1024,
                "available_memory_bytes": 8 * 1024 * 1024 * 1024,
            },
            "action_items": [
                {
                    "target_step": "Load Labels",
                    "issue": "Labels skipped for now.",
                    "impact": "Supervised workflows remain limited.",
                    "next_action": "Load labels later if needed.",
                    "severity": "limited",
                }
            ],
        },
        validation_decision=_validation_decision(
            "safe",
            [
                _review_action(
                    target_step="Load Labels",
                    issue="Labels skipped for now.",
                    impact="Supervised workflows remain limited.",
                    next_action="Load labels later if needed.",
                    severity="limited",
                )
            ],
        ),
        choices={"skip_labels": True},
    )
    _show_step(dialog, "Review and Import")
    assert "A01T.gdf" in dialog._review_summary_value_labels["EEG data"].text()
    assert (
        "skipped" in dialog._review_summary_value_labels["Label source"].text().lower()
    )
    assert Path(events).name not in _visible_step_text(dialog, "Review and Import")
    assert not any(
        button.text() == "Go to Match Labels"
        for button in dialog.import_review_card.findChildren(QPushButton)
        if button.isVisibleTo(dialog.import_review_card)
    )
    visible_review = _visible_step_text(dialog, "Review and Import")
    assert "Optional fields missing: session, task, run" in visible_review
    assert "Estimated RAM" in visible_review


def test_review_and_import_optional_task_uses_compact_note_row(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [
                "/tmp/source/A01T.gdf",
                "/tmp/source/A02T.gdf",
                "/tmp/source/A03T.gdf",
            ],
        },
        preview={
            "summary": "Found 3 EEG file(s).",
            "metadata_preview": [
                {
                    "file": f"A0{index}T.gdf",
                    "subject": {"value": f"A0{index}", "decision": "safe"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "", "decision": "needs_confirmation"},
                    "run": {"value": "", "decision": "needs_confirmation"},
                }
                for index in range(1, 4)
            ],
            "action_items": [
                {
                    "target_step": "Review Metadata",
                    "issue": "Review metadata",
                    "impact": "Task metadata is missing.",
                    "next_action": "Review the metadata table.",
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    review_text = _visible_step_text(dialog, "Review and Import")
    action_text = "\n".join(
        label.text()
        for label in dialog.review_actions_panel.findChildren(QLabel)
        if label.text().strip()
    )

    assert "Import review" in review_text
    assert "Metadata" in review_text
    assert "Ready with notes" in review_text
    assert "Optional fields missing: session, task, run" in review_text
    assert "3 files affected" in review_text
    assert "Review before import" not in review_text
    assert "Review metadata" not in action_text
    assert any(
        button.text() == "Edit Metadata" for button in dialog.findChildren(QPushButton)
    )

    _click_button(dialog, "Edit Metadata")

    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Review Metadata"


def test_review_and_import_status_badges_share_geometry(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "", "decision": "needs_confirmation"},
                    "run": {"value": "", "decision": "needs_confirmation"},
                }
            ],
            "class_map": {"769": "left hand"},
            "event_roles": {"internal_events": "event role candidates"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    badges = [
        label
        for label in dialog.findChildren(QLabel)
        if label.objectName().startswith("DataImportReviewStatus")
        and label.isVisibleTo(dialog)
    ]

    assert len(badges) == 6
    assert len({badge.height() for badge in badges}) == 1
    assert len({badge.width() for badge in badges}) == 1
    assert all(
        badge.alignment()
        == (Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        for badge in badges
    )
    assert all(badge.height() >= badge.fontMetrics().height() + 8 for badge in badges)


def test_review_and_import_drops_stale_metadata_action_after_manual_edits(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "", "decision": "needs_confirmation"},
                    "session": {"value": "", "decision": "needs_confirmation"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "01", "decision": "safe"},
                },
            ],
            "action_items": [
                {
                    "target_step": "Review Metadata",
                    "issue": "Review metadata",
                    "impact": "Subject metadata is missing.",
                    "next_action": "Review the metadata table.",
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review Metadata")
    qtbot.wait(0)

    item = dialog.file_tree.topLevelItem(0)
    assert item is not None
    item.setText(1, "A01")
    item.setText(2, "T")

    _show_step(dialog, "Review and Import")
    qtbot.wait(0)
    review_text = _visible_step_text(dialog, "Review and Import")

    assert "Import review" in review_text
    assert "Metadata" in review_text
    assert "Ready" in review_text
    assert "Review metadata" not in review_text
    assert "Subject metadata is missing" not in review_text


@pytest.mark.parametrize(
    ("issue", "impact"),
    [
        ("Review subject metadata.", "Subject ID inferred from {name}."),
        ("Review the subject ID inferred from {name}.", "Confirm the parsed subject."),
    ],
)
def test_metadata_row_groups_file_scoped_warnings(qtbot, issue, impact):
    files = [f"/tmp/source/A0{index}T.gdf" for index in range(1, 4)]
    actions = [
        _review_action(
            target_step="Review Metadata",
            issue=issue.format(name=Path(path).name),
            impact=impact.format(name=Path(path).name),
            next_action="Review the subject in Review Metadata.",
            severity="warning",
        )
        for path in files
    ]
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source", "eeg_files": files},
        validation_decision=_validation_decision("safe", actions),
        initial_step="Review and Import",
    )
    dialog.show()

    assert not dialog.review_actions_panel.isVisibleTo(dialog)
    summary = dialog._review_summary_value_labels["Metadata"]
    assert summary.isVisibleTo(dialog)
    assert "3 files affected" in summary.text()
    for path in files:
        assert Path(path).name not in summary.text()
        assert Path(path).name in summary.toolTip()


def test_actionable_label_warning_is_visible_in_label_source_row(qtbot):
    warning = "Review the label file encoding before supervised training."
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": ["/tmp/source/A01T.csv"],
        },
        preview={
            "label_carrier_preview": [
                {"path": "/tmp/source/A01T.csv", "name": "A01T.csv", "format": "CSV"}
            ],
        },
        validation_decision=_validation_decision(
            "safe",
            [
                _review_action(
                    target_step="Load Labels",
                    issue=warning,
                    impact="The imported class names may be incomplete.",
                    next_action="Review the encoding.",
                    severity="warning",
                )
            ],
        ),
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    assert not dialog.review_actions_panel.isVisibleTo(dialog)
    summaries = dialog._review_summary_value_labels
    assert warning in summaries["Label source"].text()
    assert summaries["Label source"].isVisibleTo(dialog)
    assert all(
        warning not in label.text()
        for key, label in summaries.items()
        if key != "Label source"
    )
    assert dialog.apply_button.isVisibleTo(dialog)
    apply_bottom_right = dialog.apply_button.mapTo(
        dialog,
        dialog.apply_button.rect().bottomRight(),
    )
    assert dialog.rect().contains(apply_bottom_right)


@pytest.mark.parametrize("count", [1, 40])
def test_source_and_metadata_fit_content_and_keep_footer_reachable(qtbot, count):
    files = [f"/tmp/sub-{i:02d}_eeg.fif" for i in range(count)]
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp", "eeg_files": files},
        preview={"metadata_preview": [{"file": path} for path in files]},
        validation_decision={"decision": "safe"},
    )
    dialog.show()
    qtbot.wait(0)
    chooser_height = dialog.height()
    _show_step(dialog, "Match Labels")
    working_height = dialog.height()
    assert chooser_height < working_height

    _show_step(dialog, "Review Metadata")
    qtbot.wait(0)
    assert dialog.file_tree.topLevelItemCount() == count
    scroll = dialog.scroll_area.verticalScrollBar()
    if count == 1:
        assert dialog.height() < working_height
        assert scroll.maximum() == 0
    else:
        assert dialog.height() <= working_height
        assert scroll.maximum() > 0
        scroll.setValue(scroll.maximum())
        last = dialog.file_tree.topLevelItem(count - 1)
        rect = dialog.file_tree.visualItemRect(last)
        viewport = dialog.scroll_area.viewport()
        assert viewport.rect().contains(
            dialog.file_tree.viewport().mapTo(viewport, rect.center())
        )
    assert dialog.rect().contains(
        dialog.next_button.mapTo(dialog, dialog.next_button.rect().center())
    )
    _show_step(dialog, "Match Labels")
    assert dialog.height() == working_height


def test_review_step_compacts_and_restores_the_wizard_height(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source/A01T.gdf",
            "eeg_files": ["/tmp/source/A01T.gdf"],
        },
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": None, "decision": "safe"},
                    "task": {"value": None, "decision": "safe"},
                    "run": {"value": None, "decision": "safe"},
                },
            ],
            "class_map": {"769": "left", "770": "right"},
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(700, max(900, dialog.minimumSizeHint().height() + 160))
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Match Labels")
    working_height = dialog.height()
    working_center = dialog.geometry().center()

    _show_step(dialog, "Review and Import")
    assert dialog.height() < working_height
    review_center = dialog.geometry().center()
    assert abs(review_center.x() - working_center.x()) <= 2
    assert abs(review_center.y() - working_center.y()) <= 2

    _show_step(dialog, "Match Labels")
    assert dialog.height() == working_height
    restored_center = dialog.geometry().center()
    assert abs(restored_center.x() - working_center.x()) <= 2
    assert abs(restored_center.y() - working_center.y()) <= 2


def test_review_geometry_is_stable_when_reopened(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [
                "/tmp/source/A01T.gdf",
                "/tmp/source/A02T.gdf",
                "/tmp/source/A03T.gdf",
            ],
        },
        preview={
            "summary": "Found 3 EEG files.",
            "metadata_preview": [
                {
                    "file": f"A0{index}T.gdf",
                    "subject": {"value": f"A0{index}", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "", "decision": "safe"},
                    "run": {"value": "", "decision": "safe"},
                }
                for index in range(1, 4)
            ],
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    initial_size = dialog.size()
    initial_rows = {
        label.text(): label.size()
        for label in dialog.findChildren(QLabel, "DataImportReviewSummary")
        if label.isVisibleTo(dialog)
    }

    _show_step(dialog, "Match Labels")
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    assert dialog.size() == initial_size
    assert {
        label.text(): label.size()
        for label in dialog.findChildren(QLabel, "DataImportReviewSummary")
        if label.isVisibleTo(dialog)
    } == initial_rows


def test_review_opened_before_show_fits_card_and_footer(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source/A01T.gdf",
            "eeg_files": ["/tmp/source/A01T.gdf"],
        },
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "A01", "decision": "safe"},
                    "session": {"value": None, "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": None, "decision": "safe"},
                },
            ],
            "class_map": {"769": "left", "770": "right"},
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(1100, 800)
    _show_step(dialog, "Review and Import")
    dialog.save_recipe_check.setChecked(True)

    dialog.show()
    qtbot.wait(0)

    separator = dialog.findChild(QFrame, "DataImportFooterSeparator")
    assert separator is not None
    card_bottom = dialog.import_review_card.mapTo(
        dialog,
        dialog.import_review_card.rect().bottomRight(),
    ).y()
    separator_top = separator.mapTo(dialog, separator.rect().topLeft()).y()
    scrollbar = dialog.scroll_area.verticalScrollBar()
    assert scrollbar is not None
    assert separator_top - card_bottom <= 96
    if scrollbar.maximum() == 0:
        assert (
            dialog.scroll_area.verticalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert not scrollbar.isVisibleTo(dialog)
    else:
        assert (
            dialog.scroll_area.verticalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
    assert dialog.apply_button.isVisibleTo(dialog)
    assert dialog.rect().contains(
        dialog.apply_button.mapTo(
            dialog,
            dialog.apply_button.rect().bottomRight(),
        )
    )


def test_review_and_import_primary_actions_exclude_informational_notes(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "summary": "Found 1 EEG file(s).",
            "action_items": [
                {
                    "target_step": "Load Labels",
                    "issue": "Label file is missing.",
                    "impact": "Label source selection needs confirmation.",
                    "next_action": "Load the missing label file.",
                    "severity": "needs_confirmation",
                },
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm label placement.",
                    "impact": "This choice affects training readiness.",
                    "next_action": "Review Match Labels.",
                    "severity": "needs_confirmation",
                },
                {
                    "target_step": "Review and Import",
                    "issue": "Saved recipe choices were reapplied.",
                    "impact": "No action needed.",
                    "next_action": "No action needed.",
                    "severity": "warning",
                },
            ],
        },
        validation_decision=_validation_decision(
            "needs_confirmation",
            [
                _review_action(
                    target_step="Load Labels",
                    issue="Label file is missing.",
                    impact="Label source selection needs confirmation.",
                    next_action="Load the missing label file.",
                    severity="needs_confirmation",
                ),
                _review_action(
                    target_step="Match Labels",
                    issue="Confirm label placement.",
                    impact="This choice affects training readiness.",
                    next_action="Review Match Labels.",
                    severity="needs_confirmation",
                ),
                _review_action(
                    target_step="Review and Import",
                    issue="Saved recipe choices were reapplied.",
                    impact="No action needed.",
                    next_action="No action needed.",
                    severity="warning",
                ),
            ],
        ),
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    action_cards = dialog.review_actions_panel.findChildren(
        QFrame,
        "DataImportActionCard",
    )
    action_text = "\n".join(
        label.text()
        for label in dialog.review_actions_panel.findChildren(QLabel)
        if label.text().strip()
    )

    assert len(action_cards) == 2
    assert "Cannot import yet" not in action_text
    assert "Needs your decision" in action_text
    assert "Label source is incomplete" in action_text
    assert "Confirm label placement." not in action_text
    assert "Label placement is ambiguous" in action_text
    assert "Saved recipe choices were reapplied." not in action_text
    action_bottom = dialog.review_actions_panel.mapTo(
        dialog,
        dialog.review_actions_panel.rect().bottomLeft(),
    ).y()
    review_top = dialog.import_review_card.mapTo(
        dialog,
        dialog.import_review_card.rect().topLeft(),
    ).y()
    assert action_bottom < review_top
    for summary_label in dialog.import_review_card.findChildren(
        QLabel,
        "DataImportReviewSummary",
    ):
        assert summary_label.height() >= summary_label.heightForWidth(
            max(1, summary_label.width())
        )
    assert not any(
        button.text() == "Fix Match Labels"
        for button in dialog.review_actions_panel.findChildren(QPushButton)
    )
    match_button = next(
        button
        for button in dialog.review_actions_panel.findChildren(QPushButton)
        if button.text() == "Go to Match Labels"
    )
    match_button.click()
    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Match Labels"
    review_rows = {row["item"]: row for row in dialog._review_import_status_rows()}
    assert review_rows["Label placement"]["status"] == "Needs review"
    assert review_rows["Label placement"]["action"] == "Go to Match Labels"


@pytest.mark.parametrize(
    ("decision", "issue", "detail", "impact", "next_action"),
    [
        (
            "blocked",
            "BIDS events field value review for run-01.vhdr is blocked: "
            "row 4 (known duration is negative)",
            "run-01.vhdr is blocked: row 4 (known duration is negative)",
            "This import cannot be applied until the issue is fixed.",
            "Fix this item before importing.",
        ),
        (
            "needs_confirmation",
            "Confirm label placement for labels.tsv: Interval placement needs a duration or end field.",
            "labels.tsv: Interval placement needs a duration or end field.",
            "Labels could be paired with the wrong EEG recording or event sequence.",
            "Review EEG-to-label pairing and alignment in Match Labels.",
        ),
    ],
)
def test_review_preserves_actionable_event_or_label_issue(
    qtbot, decision, issue, detail, impact, next_action
):
    dialog = _make_dialog(
        qtbot,
        scan_result={"eeg_files": ["/data/run-01.vhdr"]},
        validation_decision=_validation_decision(
            decision,
            [
                _review_action(
                    target_step="Match Labels",
                    issue=issue,
                    impact=impact,
                    next_action=next_action,
                    severity=decision,
                )
            ],
        ),
        initial_step="Review and Import",
    )
    dialog.show()

    if decision == "blocked":
        assert not dialog.apply_button.isEnabled()
    assert detail in _visible_step_text(dialog, "Review and Import")


def test_blocked_import_only_promotes_true_blockers_to_first_layer(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "action_items": [
                {
                    "target_step": "Load Labels",
                    "issue": "Label source is missing.",
                    "impact": "Labels are required before import.",
                    "next_action": "Load labels.",
                    "severity": "blocked",
                },
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm label placement.",
                    "impact": "Review the suggested placement.",
                    "next_action": "Review Match Labels.",
                    "severity": "needs_confirmation",
                },
            ]
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Load Labels",
                    issue="Label source is missing.",
                    impact="Labels are required before import.",
                    next_action="Load labels.",
                    severity="blocked",
                ),
                _review_action(
                    target_step="Match Labels",
                    issue="Confirm label placement.",
                    impact="Review the suggested placement.",
                    next_action="Review Match Labels.",
                    severity="needs_confirmation",
                ),
            ],
        ),
    )
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(10)

    action_cards = dialog.review_actions_panel.findChildren(
        QFrame,
        "DataImportActionCard",
    )
    action_text = "\n".join(
        label.text()
        for label in dialog.review_actions_panel.findChildren(QLabel)
        if label.isVisibleTo(dialog) and label.text().strip()
    )

    assert len([card for card in action_cards if card.isVisibleTo(dialog)]) == 1
    assert "Label source is incomplete" in action_text
    assert "Label placement is ambiguous" not in action_text


def test_data_interpretation_preview_dialog_returns_review_edits(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "metadata_preview": [
                {
                    "file": "sub-01_task-mi.fif",
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": None, "decision": "needs_confirmation"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": None, "decision": "needs_confirmation"},
                },
            ],
            "class_map": {"1": "left", "2": "right"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    metadata_item = dialog.file_tree.topLevelItem(0)
    assert metadata_item is not None
    metadata_item.setText(2, "session-01")

    _visible_class_editors(dialog)["1"].setCurrentText("Left hand")

    result = dialog.get_result()

    assert result["choices"]["metadata_overrides"] == {
        "sub-01_task-mi.fif": {"session": "session-01"}
    }
    assert result["choices"]["class_map"] == {
        "1": "left hand",
        "2": "right",
    }


def test_review_hides_format_warnings_for_inactive_sources(qtbot):
    eeg = "/data/selected.fif"
    unused_eeg = "/data/unselected.cnt"
    unused_labels = "/data/labels.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result={"eeg_files": [eeg, unused_eeg], "label_carriers": [unused_labels]},
        preview={
            "file_count": 1,
            "selected_eeg_files": [eeg],
            "class_map": {"1": "left"},
            "event_roles": {"1": "class label candidate"},
            "format_capabilities": [
                {
                    "path": unused_eeg,
                    "format": "Neuroscan CNT",
                    "role": "eeg",
                    "status": "needs_review",
                    "message": "Review CNT channel metadata.",
                },
                {
                    "path": unused_labels,
                    "format": "MAT labels",
                    "role": "external_labels",
                    "status": "needs_review",
                    "message": "Review MAT label variable selection.",
                },
            ],
        },
        choices={"selected_eeg_files": [eeg], "label_carrier": "embedded_events"},
        validation_decision=_validation_decision("safe"),
        initial_step="Review and Import",
    )
    dialog.show()

    eeg_text = dialog._review_summary_value_labels["EEG data"].text()
    assert "selected.fif" in eeg_text
    assert "Neuroscan CNT" not in eeg_text
    source_text = dialog._review_summary_value_labels["Label source"].text()
    assert "Labels inside EEG files" in source_text
    assert "MAT labels" not in source_text


def test_data_interpretation_preview_dialog_shows_recipe_reload_summary(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "recipe_reload_summary": {
                "message": (
                    "Saved recipe choices were reapplied before validation: "
                    "metadata overrides, event roles."
                ),
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    _show_step(dialog, "Review and Import")
    rows = {row["item"]: row for row in dialog._review_import_status_rows()}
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
            "recipe_reload_summary": {
                "message": (
                    "Saved recipe choices were reapplied before validation: "
                    "metadata overrides, event roles."
                ),
            },
        },
        validation_decision={"decision": "safe"},
    )
    dialog.resize(700, 700)
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(20)

    summary = dialog._review_summary_value_labels["Recipe"]
    required_height = summary.heightForWidth(summary.width())
    summary_bottom = summary.mapTo(
        dialog.import_review_card,
        summary.rect().bottomLeft(),
    ).y()

    assert required_height > 0
    assert summary.height() >= required_height
    assert summary_bottom <= dialog.import_review_card.contentsRect().bottom()


def test_data_interpretation_preview_dialog_keeps_recipe_trace_out_of_review_actions(
    qtbot,
):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "recipe_trace": [
                "scan:scan-1",
                "candidate:candidate-1",
                "metadata:subject",
                "metadata_override:session",
                "choices:metadata_overrides",
                "choices:event_roles",
                "choices:label_carriers",
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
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
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "recipe_reload_summary": {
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
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    _show_step(dialog, "Review and Import")
    recipe = dialog._review_summary_value_labels["Recipe"]
    assert "EEG files changed" in recipe.text()
    assert "missing.fif" not in recipe.text()
    details = recipe.toolTip()
    assert "missing.fif" in details
    assert "sub-02.fif" in details
    assert "metadata overrides, event roles" not in details


def test_data_interpretation_preview_dialog_returns_label_carrier_remap(qtbot):
    old_events = "/tmp/source/old_events.tsv"
    new_events = "/tmp/source/renamed_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_raw.fif"],
            "label_carriers": [new_events],
        },
        preview={
            "recipe_reload_summary": {
                "message": "Saved recipe choices were reapplied before validation.",
                "label_carrier_remap_options": [
                    {
                        "saved": old_events,
                        "saved_name": "old_events.tsv",
                        "candidates": [
                            {
                                "path": new_events,
                                "name": "renamed_events.tsv",
                            }
                        ],
                    }
                ],
            },
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": [
                "Saved label/event carrier(s) were not found in the current scan: old_events.tsv.",
            ],
            "action_items": [
                _review_action(
                    target_step="Load Labels",
                    issue="Saved label/event carrier is missing.",
                    severity="blocked",
                )
            ],
        },
    )

    ok_button = dialog.apply_button
    assert ok_button.isEnabled()
    assert ok_button.text() == "Apply Remap"
    assert (
        dialog.decision_label.text()
        == "Choose the replacement label/event carrier before applying."
    )
    assert "replacement label/event carrier" in dialog.confirmation_label.text()
    assert "cannot be applied" not in dialog.confirmation_label.text()
    assert dialog.confirmation_label.parentWidget() is not None
    assert dialog.isAncestorOf(dialog.confirmation_label)

    _show_step(dialog, "Review and Import")
    assert "old_events.tsv" in _visible_step_text(dialog, "Review and Import")

    selector = next(iter(dialog._label_carrier_remap_widgets.values()))
    assert isinstance(selector, QComboBox)
    assert selector.currentData() == new_events

    result = dialog.get_result()

    assert result["confirmed"] is True
    assert result["choices"]["label_carrier_remap"] == {
        old_events: new_events,
    }


def test_data_interpretation_preview_dialog_returns_eeg_file_remap(qtbot):
    old_file = "/tmp/source/old_raw.fif"
    new_file = "/tmp/source/renamed_raw.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [new_file],
            "label_carriers": [],
        },
        preview={
            "recipe_reload_summary": {
                "message": "Saved recipe choices were reapplied before validation.",
                "eeg_file_remap_options": [
                    {
                        "saved": old_file,
                        "saved_name": "old_raw.fif",
                        "candidates": [
                            {
                                "path": new_file,
                                "name": "renamed_raw.fif",
                            }
                        ],
                    }
                ],
            },
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": [
                "Selected EEG file(s) were not found in the current scan: old_raw.fif.",
            ],
            "action_items": [
                _review_action(
                    target_step="Choose EEG Data",
                    issue="Selected EEG file is missing.",
                    severity="blocked",
                )
            ],
        },
    )

    ok_button = dialog.apply_button
    assert ok_button.isEnabled()
    assert ok_button.text() == "Apply Remap"
    assert dialog.decision_label.text() == (
        "Choose the replacement EEG file before applying."
    )
    assert "replacement EEG file" in dialog.confirmation_label.text()

    _show_step(dialog, "Review and Import")
    assert "old_raw.fif" in _visible_step_text(dialog, "Review and Import")

    selector = next(iter(dialog._eeg_file_remap_widgets.values()))
    assert isinstance(selector, QComboBox)
    assert selector.currentData() == new_file

    result = dialog.get_result()

    assert result["confirmed"] is True
    assert result["choices"]["eeg_file_remap"] == {
        old_file: new_file,
    }


def test_data_interpretation_preview_dialog_requires_each_remap_choice(qtbot):
    old_file = "/tmp/source/old_raw.fif"
    first_file = "/tmp/source/sub-01_raw.fif"
    second_file = "/tmp/source/sub-02_raw.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [first_file, second_file],
            "label_carriers": [],
        },
        preview={
            "recipe_reload_summary": {
                "message": "Saved recipe choices were reapplied before validation.",
                "eeg_file_remap_options": [
                    {
                        "saved": old_file,
                        "saved_name": "old_raw.fif",
                        "candidates": [
                            {"path": first_file, "name": "sub-01_raw.fif"},
                            {"path": second_file, "name": "sub-02_raw.fif"},
                        ],
                    }
                ],
            },
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": [
                "Selected EEG file(s) were not found in the current scan: old_raw.fif.",
            ],
            "action_items": [
                _review_action(
                    target_step="Choose EEG Data",
                    issue="Selected EEG file is missing.",
                    severity="blocked",
                )
            ],
        },
    )

    ok_button = dialog.apply_button
    selector = next(iter(dialog._eeg_file_remap_widgets.values()))
    assert isinstance(selector, QComboBox)
    assert not ok_button.isEnabled()
    assert dialog.get_result()["confirmed"] is False

    selector.setCurrentIndex(selector.findData(second_file))

    assert ok_button.isEnabled()
    assert dialog.get_result()["confirmed"] is True
    assert dialog.get_result()["choices"]["eeg_file_remap"] == {
        old_file: second_file,
    }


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
    options = [
        {
            "saved": old,
            "saved_name": name,
            "candidates": [{"path": path, "name": name} for path in current],
        }
        for old in saved
    ]
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "eeg_files": current if kind == "eeg_file" else ["/data/raw.fif"],
            "label_carriers": current if kind == "label_carrier" else [],
        },
        preview={"recipe_reload_summary": {f"{kind}_remap_options": options}},
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step=target,
                    issue="Choose a replacement.",
                    severity="blocked",
                )
            ],
        ),
        initial_step="Review and Import",
    )
    dialog.resize(752, 700)
    dialog.show()
    qtbot.wait(0)
    assert dialog.scroll_area.horizontalScrollBar().maximum() == 0
    summaries = dialog.import_review_card
    selectors = [
        widget
        for widget in summaries.findChildren(QComboBox)
        if widget.isVisibleTo(dialog)
    ]
    assert len(selectors) == 2
    for old, new in zip(saved, reversed(current), strict=True):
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
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": [first_eeg, second_eeg],
            "label_carriers": [new_events],
        },
        preview={
            "recipe_reload_summary": {
                "message": "Saved recipe choices require replacement files.",
                "eeg_file_remap_options": [
                    {
                        "saved": old_eeg,
                        "saved_name": "old_raw.fif",
                        "candidates": [
                            {"path": first_eeg, "name": "sub-01_raw.fif"},
                            {"path": second_eeg, "name": "sub-02_raw.fif"},
                        ],
                    }
                ],
                "label_carrier_remap_options": [
                    {
                        "saved": old_events,
                        "saved_name": "old_events.tsv",
                        "candidates": [
                            {"path": new_events, "name": "sub-01_events.tsv"}
                        ],
                    }
                ],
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
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(10)

    eeg_selector = dialog._eeg_file_remap_widgets[old_eeg]
    label_selector = dialog._label_carrier_remap_widgets[old_events]
    recipe_label = dialog._review_summary_value_labels["Recipe"]
    for selector in (eeg_selector, label_selector):
        assert selector.isVisibleTo(dialog)
        assert dialog.import_review_card.isAncestorOf(selector)
        assert recipe_label.mapTo(dialog, recipe_label.rect().bottomLeft()).y() < (
            selector.mapTo(dialog, selector.rect().topLeft()).y()
        )
    assert label_selector.currentData() == new_events
    assert not dialog.apply_button.isEnabled()

    eeg_selector.setCurrentIndex(eeg_selector.findData(second_eeg))
    qtbot.wait(20)

    review_rows = {row["item"]: row for row in dialog._review_import_status_rows()}
    action_text = "\n".join(
        label.text()
        for label in dialog.review_actions_panel.findChildren(QLabel)
        if label.text().strip()
    )

    assert dialog.apply_button.isEnabled()
    assert dialog.decision_label.text() == "Ready to apply remap."
    assert review_rows["Recipe"]["status"] == "Not saved"
    assert review_rows["Recipe"]["action"] == "Save recipe"
    assert "Resolve blocking items" not in review_rows["Recipe"]["summary"]
    assert "Cannot import yet" not in action_text
    assert not dialog.review_actions_panel.isVisibleTo(dialog)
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


def test_data_interpretation_preview_dialog_blocks_apply(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "folder",
            "eeg_files": [],
            "label_carriers": [],
        },
        preview={
            "summary": "No supported EEG files were found.",
            "metadata_preview": [],
            "blocked_reasons": ["No supported EEG data files were found."],
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": ["No supported EEG data files were found."],
        },
    )

    ok_button = dialog.apply_button
    assert not ok_button.isEnabled()
    assert not dialog.save_recipe_check.isEnabled()
    assert "blocked" in dialog.decision_label.text().lower()
    empty_event_item = dialog.event_tree.topLevelItem(0)
    assert empty_event_item is not None
    assert empty_event_item.text(0) == "No label/event carrier detected"
