"""Warnings, metadata edits and resource preflight at final review."""

import sys
from pathlib import Path

import pytest
from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QPushButton,
)

from .controls import (
    _bids_scan,
    _event,
    _gdf_scan,
    _label_text,
    _left_hand_preview,
    _make_dialog,
    _metadata,
    _metadata_row,
    _mi_metadata,
    _open_review,
    _pending_preview_dialog,
    _review_action,
    _show_step,
    _show_wizard,
    _single_issue,
    _source_scan,
    _unconfirmed_metadata,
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
        _gdf_scan(),
        decision="safe",
        selected_eeg_files=["/tmp/source/A01T.gdf"],
        metadata_preview=[
            _metadata("A01T.gdf", subject="A01", task="mi"),
        ],
        label_carrier_preview=[
            {
                "path": "/tmp/source/A01T_events.tsv",
                "name": "A01T_events.tsv",
                "selected_label_field": "trial_type",
                "selected_anchor": "onset",
            },
        ],
        resource_preflight=resource_preflight,
    )

    _show_step(dialog, "Review and Import")
    review_text = _visible_step_text(dialog, "Review and Import")

    assert "Resource check" in review_text
    assert "Safe" in review_text
    assert "Estimated RAM 2.0 GB / Available RAM 8.0 GB" in review_text


def test_review_resource_check_replaces_status_from_changed_preview_result(qtbot):
    dialog = _make_dialog(
        qtbot,
        _gdf_scan(),
        decision="safe",
        **_left_hand_preview(
            selected_eeg_files=["/tmp/source/A01T.gdf"],
            resource_preflight={
                "risk_level": "safe",
                "required_memory_bytes": 1 * 1024**3,
                "available_memory_bytes": 8 * 1024**3,
                "message": "Resource check: Safe",
            },
        ),
    )
    _show_step(dialog, "Review and Import")
    assert "Safe" in _visible_step_text(dialog, "Review and Import")
    assert dialog.apply_button.isEnabled()
    assert dialog.get_result()["confirmed"] is True

    dialog.preview["resource_preflight"] = {
        "risk_level": "blocking",
        "required_memory_bytes": 12 * 1024**3,
        "available_memory_bytes": 8 * 1024**3,
        "message": "Dataset is too large to load safely.",
    }
    dialog._sync_apply_state(refresh_review=True)
    qtbot.wait(0)

    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Blocking" in review_text
    assert "Estimated RAM 12.0 GB / Available RAM 8.0 GB" in review_text
    assert "Estimated RAM 1.0 GB" not in review_text
    assert dialog.apply_button.isEnabled() is False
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
        _gdf_scan(),
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": ["Subject metadata is missing."],
        },
        metadata_preview=[
            _metadata(
                "A01T.gdf",
                subject=("", "blocked"),
                session=("", "optional"),
                task="mi",
                run="01",
            )
        ],
        class_map={"769": "left hand"},
        event_roles={"internal_events": "class cue"},
        action_items=[legacy_action],
    )

    metadata_item = _metadata_row(dialog)
    metadata_item.setText(1, "A01")
    dialog._sync_apply_state()

    assert not dialog.file_tree.has_missing_subject()
    assert not dialog.match.review().needs_review
    assert dialog.review._validation_review.is_valid is False
    assert dialog.get_result()["confirmed"] is False
    assert dialog.apply_button.isEnabled() is False
    _show_step(dialog, "Review and Import")
    assert "Subject metadata is missing." not in _visible_step_text(
        dialog, "Review and Import"
    )


def test_review_refresh_replaces_stale_status_and_actions_without_duplicate_rows(qtbot):
    dialog = _make_dialog(
        qtbot, _gdf_scan(), validation_decision=_validation_decision("safe")
    )
    dialog.resize(1040, 760)
    _show_step(dialog, "Review and Import", show=True)
    qtbot.wait(10)

    def visible_labels():
        return {
            widget
            for widget in dialog.findChildren(QLabel)
            if widget.objectName().startswith("DataImportReview")
            and widget.isVisibleTo(dialog)
        }

    previous = visible_labels()
    assert previous
    for risk, status, tone, action in (
        ("safe", "Safe", "Ready", ""),
        ("warning", "Warning", "NeedsReview", ""),
        ("blocking", "Blocking", "Missing", "Go to EEG Data"),
        ("unknown", "Unknown", "NeedsReview", ""),
    ):
        message = f"Backend resource status: {risk}"
        dialog.preview["resource_preflight"] = {"risk_level": risk, "message": message}
        dialog.review.refresh_summary()
        labels = visible_labels()
        assert labels == previous
        assert [
            label.text()
            for label in labels
            if label.text().startswith("Backend resource status:")
        ] == [message]
        badge, _, button = dialog.review.review_grid.cells["Resource check"]
        assert badge in labels
        assert badge.text() == status
        assert badge.objectName() == f"DataImportReviewStatus{tone}"
        assert button is not None
        assert button.text() == action
        assert button.isVisibleTo(dialog) is bool(action)


def _pending_subject_and_session():
    pending = ("", "needs_confirmation")
    return _metadata("A01T.gdf", subject=pending, session=pending, task="mi", run="01")


@pytest.mark.parametrize("stale_action", [False, True])
def test_review_and_import_metadata_summary_uses_manual_edits(qtbot, stale_action):
    preview = {"metadata_preview": [_pending_subject_and_session()]}
    if stale_action:
        preview["action_items"] = [
            {
                "target_step": "Review Metadata",
                "issue": "Review metadata",
                "impact": "Subject metadata is missing.",
                "next_action": "Review the metadata table.",
            }
        ]
    dialog = _make_dialog(
        qtbot,
        _gdf_scan(),
        validation_decision={"decision": "needs_confirmation"}
        if stale_action
        else _validation_decision("safe"),
        **preview,
    )
    _show_wizard(qtbot, dialog)
    _show_step(dialog, "Review Metadata", qtbot)

    item = _metadata_row(dialog)
    item.setText(1, "A01")
    item.setText(2, "T")

    _show_step(dialog, "Review and Import", qtbot)
    review_text = _visible_step_text(dialog, "Review and Import")

    assert "Import review" in review_text
    assert "Metadata" in review_text
    assert "Ready" in review_text
    assert "Missing subject" not in review_text
    assert "Missing session" not in review_text
    assert "Review metadata" not in review_text
    assert "Subject metadata is missing" not in review_text


def test_save_recipe_and_import_do_not_require_optional_task_or_epoch_setup(qtbot):
    dialog = _make_dialog(
        qtbot,
        _gdf_scan(),
        validation_decision=_validation_decision("safe"),
        **_left_hand_preview(
            subject=("", "needs_confirmation"),
            epoch_handoff={
                "ready": False,
                "supervised_ready": False,
                "supervised_blockers": ["Epoch setup is incomplete."],
            },
        ),
    )

    assert not dialog.apply_button.isEnabled()
    assert not dialog.review.save_recipe_check.isEnabled()
    assert not dialog.review.save_recipe_check.isChecked()

    item = _metadata_row(dialog)
    item.setText(1, "A01")
    dialog._sync_apply_state()

    assert dialog.apply_button.isEnabled()
    assert dialog.review.save_recipe_check.isEnabled()
    assert not dialog.review.save_recipe_check.isChecked()
    _assert_import_ready_without_epoch(dialog)

    dialog.review.save_recipe_check.click()
    assert dialog.review.save_recipe_check.isChecked()
    item.setText(2, "T")
    dialog._sync_apply_state()
    assert dialog.review.save_recipe_check.isChecked()


def test_bids_optional_task_and_run_do_not_block_import_or_recipe(qtbot):
    dialog = _make_dialog(
        qtbot,
        {
            "source_path": "/tmp/bids",
            "source_kind": "bids",
            "bids": {"is_bids": True},
            "eeg_files": ["/tmp/bids/sub-01_eeg.edf"],
        },
        validation_decision=_validation_decision("safe"),
        selected_eeg_files=["/tmp/bids/sub-01_eeg.edf"],
        metadata_preview=[_unconfirmed_metadata("sub-01_eeg.edf", subject="01")],
        class_map={"1": "class 1"},
        event_roles={"internal_events": "event role candidates"},
        internal_event_preview={
            "names_reliable": True,
            "candidate_label_events": [
                _event("1", 1, class_name="class 1"),
            ],
            "not_used_events": [],
        },
        epoch_handoff={
            "ready": False,
            "supervised_ready": False,
            "supervised_blockers": ["Epoch setup is incomplete."],
        },
    )

    metadata = _assert_import_ready_without_epoch(dialog)
    assert "task, run" in metadata["summary"]


def _assert_import_ready_without_epoch(dialog):
    rows = {row["item"]: row for row in dialog.review.status_rows()}
    assert dialog.apply_button.isEnabled()
    assert rows["Metadata"]["status"] == "Ready with notes"
    assert rows["Recipe"]["status"] == "Not saved"
    assert "Epoch" not in rows["Recipe"]["summary"]
    return rows["Metadata"]


def test_skipped_labels_review_keeps_metadata_notes_and_resource_estimate(qtbot):
    events = "/tmp/source/A01T_events.tsv"
    dialog = _make_dialog(
        qtbot,
        _bids_scan(["/tmp/source/A01T.gdf"], [events]),
        validation_decision=_single_issue(
            "safe",
            "Load Labels",
            "Labels skipped for now.",
            impact="Supervised workflows remain limited.",
            next_action="Load labels later if needed.",
            severity="limited",
        ),
        choices={"skip_labels": True},
        selected_eeg_files=["/tmp/source/A01T.gdf"],
        label_carrier_preview=[
            {"path": events, "name": Path(events).name, "format": "BIDS events"}
        ],
        metadata_preview=[_unconfirmed_metadata("A01T.gdf", subject="A01")],
        class_map={"769": "left hand"},
        event_roles={"internal_events": "event role candidates"},
        resource_preflight={
            "risk_level": "safe",
            "required_memory_bytes": 128 * 1024 * 1024,
            "available_memory_bytes": 8 * 1024 * 1024 * 1024,
        },
        action_items=[
            {
                "target_step": "Load Labels",
                "issue": "Labels skipped for now.",
                "impact": "Supervised workflows remain limited.",
                "next_action": "Load labels later if needed.",
                "severity": "limited",
            }
        ],
    )
    _show_step(dialog, "Review and Import")
    assert "A01T.gdf" in dialog.review.review_grid.cells["EEG data"].summary.text()
    assert (
        "skipped"
        in dialog.review.review_grid.cells["Label source"].summary.text().lower()
    )
    assert Path(events).name not in _visible_step_text(dialog, "Review and Import")
    assert not any(
        button.text() == "Go to Match Labels"
        for button in dialog.review.import_review_card.findChildren(QPushButton)
        if button.isVisibleTo(dialog.review.import_review_card)
    )
    visible_review = _visible_step_text(dialog, "Review and Import")
    assert "Optional fields missing: session, task, run" in visible_review
    assert "Estimated RAM" in visible_review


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
        _source_scan(files),
        validation_decision=_validation_decision("safe", actions),
        initial_step="Review and Import",
    )
    dialog.show()

    assert not dialog.review.review_actions_panel.isVisibleTo(dialog)
    summary = dialog.review.review_grid.cells["Metadata"].summary
    assert summary.isVisibleTo(dialog)
    assert "3 files affected" in summary.text()
    for path in files:
        assert Path(path).name not in summary.text()
        assert Path(path).name in summary.toolTip()


def test_actionable_label_warning_is_visible_in_label_source_row(qtbot):
    warning = "Review the label file encoding before supervised training."
    dialog = _make_dialog(
        qtbot,
        {
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": ["/tmp/source/A01T.csv"],
        },
        validation_decision=_single_issue(
            "safe",
            "Load Labels",
            warning,
            impact="The imported class names may be incomplete.",
            next_action="Review the encoding.",
            severity="warning",
        ),
        label_carrier_preview=[
            {"path": "/tmp/source/A01T.csv", "name": "A01T.csv", "format": "CSV"}
        ],
    )
    _open_review(qtbot, dialog)

    assert not dialog.review.review_actions_panel.isVisibleTo(dialog)
    summaries = {
        item: cell.summary for item, cell in dialog.review.review_grid.cells.items()
    }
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


def test_review_and_import_primary_actions_exclude_informational_notes(qtbot):
    actions = [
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
    ]
    dialog = _make_dialog(
        qtbot,
        {"source_path": "/tmp/source"},
        validation_decision=_validation_decision("needs_confirmation", actions),
        summary="Found 1 EEG file(s).",
        action_items=actions,
    )
    _open_review(qtbot, dialog)

    action_cards = dialog.review.review_actions_panel.findChildren(
        QFrame,
        "DataImportActionCard",
    )
    action_text = _label_text(dialog.review.review_actions_panel)

    assert len(action_cards) == 2
    assert "Cannot import yet" not in action_text
    assert "Needs your decision" in action_text
    assert "Label source is incomplete" in action_text
    assert "Confirm label placement." not in action_text
    assert "Label placement is ambiguous" in action_text
    assert "Saved recipe choices were reapplied." not in action_text
    action_bottom = dialog.review.review_actions_panel.mapTo(
        dialog,
        dialog.review.review_actions_panel.rect().bottomLeft(),
    ).y()
    review_top = dialog.review.import_review_card.mapTo(
        dialog,
        dialog.review.import_review_card.rect().topLeft(),
    ).y()
    assert action_bottom < review_top
    for summary_label in dialog.review.import_review_card.findChildren(
        QLabel,
        "DataImportReviewSummary",
    ):
        assert summary_label.height() >= summary_label.heightForWidth(
            max(1, summary_label.width())
        )
    assert not any(
        button.text() == "Fix Match Labels"
        for button in dialog.review.review_actions_panel.findChildren(QPushButton)
    )
    labels_button = next(
        button
        for button in dialog.review.review_actions_panel.findChildren(QPushButton)
        if button.text() == "Go to Labels"
    )
    labels_button.click()
    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Load Labels"
    _open_review(qtbot, dialog)
    match_button = next(
        button
        for button in dialog.review.review_actions_panel.findChildren(QPushButton)
        if button.text() == "Go to Match Labels"
    )
    match_button.click()
    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Match Labels"
    review_rows = {row["item"]: row for row in dialog.review.status_rows()}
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
        {"eeg_files": ["/data/run-01.vhdr"]},
        validation_decision=_single_issue(
            decision, "Match Labels", issue, impact=impact, next_action=next_action
        ),
        initial_step="Review and Import",
    )
    dialog.show()

    if decision == "blocked":
        assert not dialog.apply_button.isEnabled()
    assert detail in _visible_step_text(dialog, "Review and Import")


def test_blocked_import_only_promotes_true_blockers_to_first_layer(qtbot):
    actions = [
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
    ]
    dialog = _make_dialog(
        qtbot,
        {"source_path": "/tmp/source"},
        validation_decision=_validation_decision("blocked", actions),
        action_items=actions,
    )
    dialog.resize(1040, 760)
    _show_step(dialog, "Review and Import", show=True)
    qtbot.wait(10)

    action_cards = dialog.review.review_actions_panel.findChildren(
        QFrame,
        "DataImportActionCard",
    )
    action_text = _label_text(dialog.review.review_actions_panel, visible_to=dialog)

    assert len([card for card in action_cards if card.isVisibleTo(dialog)]) == 1
    assert "Label source is incomplete" in action_text
    assert "Label placement is ambiguous" not in action_text


def test_data_interpretation_preview_dialog_returns_review_edits(qtbot):
    dialog = _pending_preview_dialog(
        qtbot,
        metadata_preview=[_mi_metadata()],
        class_map={"1": "left", "2": "right"},
    )

    metadata_item = _metadata_row(dialog)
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
        {"eeg_files": [eeg, unused_eeg], "label_carriers": [unused_labels]},
        choices={"selected_eeg_files": [eeg], "label_carrier": "embedded_events"},
        validation_decision=_validation_decision("safe"),
        initial_step="Review and Import",
        file_count=1,
        selected_eeg_files=[eeg],
        class_map={"1": "left"},
        event_roles={"1": "class label candidate"},
        format_capabilities=[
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
    )
    dialog.show()

    eeg_text = dialog.review.review_grid.cells["EEG data"].summary.text()
    assert "selected.fif" in eeg_text
    assert "Neuroscan CNT" not in eeg_text
    source_text = dialog.review.review_grid.cells["Label source"].summary.text()
    assert "Labels inside EEG files" in source_text
    assert "MAT labels" not in source_text


def test_data_interpretation_preview_dialog_blocks_apply(qtbot):
    dialog = _make_dialog(
        qtbot,
        {
            "source_path": "/tmp/source",
            "source_kind": "folder",
            "eeg_files": [],
            "label_carriers": [],
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": ["No supported EEG data files were found."],
        },
        summary="No supported EEG files were found.",
        metadata_preview=[],
        blocked_reasons=["No supported EEG data files were found."],
    )

    ok_button = dialog.apply_button
    assert not ok_button.isEnabled()
    assert not dialog.review.save_recipe_check.isEnabled()
    empty_event_item = dialog.match.internal.event_tree.topLevelItem(0)
    assert empty_event_item is not None
    assert empty_event_item.text(0) == "No label/event carrier detected"


def test_recording_file_is_read_only_while_subject_remains_editable(qtbot, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QLineEdit

    from XBrainLab.ui.dialogs.dataset.recording_metadata_table import (
        RecordingMetadataTable,
    )

    source = tmp_path / "original_raw.fif"
    table = RecordingMetadataTable([], [str(source)], {})
    qtbot.addWidget(table)
    table.show()
    item = table.topLevelItem(0)
    # QAbstractItemView uses Return for EditKeyPressed on macOS.
    edit_key = Qt.Key.Key_Return if sys.platform == "darwin" else Qt.Key.Key_F2
    table.setCurrentItem(item, 0)
    qtbot.keyClick(table, edit_key)
    assert table.findChild(QLineEdit) is None
    table.setCurrentItem(item, 1)
    qtbot.keyClick(table, edit_key)
    editor = table.findChild(QLineEdit)
    assert editor is not None
    editor.setText("S01")
    qtbot.keyClick(editor, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: item.text(1) == "S01")
    assert item.text(0) == source.name
    assert table.recording_paths() == [str(source)]
    assert list(table.edited_fields().values()) == [{"subject": "S01"}]
