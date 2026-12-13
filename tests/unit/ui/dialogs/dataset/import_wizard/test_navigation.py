"""Wizard navigation, metadata editing and cross-page layout."""

from pathlib import Path

import pytest
from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QWidget,
)

from .controls import (
    _bids_events,
    _gdf_scan,
    _group_text,
    _label_text,
    _make_dialog,
    _metadata,
    _mi_metadata,
    _onset_table,
    _review_action,
    _show_step,
    _show_wizard,
    _single_issue,
    _source_scan,
    _three_selected_recordings,
    _validation_decision,
    _visible_class_editors,
    _visible_group_titles,
    _visible_step_text,
    _widget_left,
)

_STEPS = (
    "Choose EEG Data",
    "Load Labels",
    "Review Metadata",
    "Match Labels",
    "Review and Import",
)


@pytest.mark.parametrize("decision", ["safe", "needs_confirmation", "blocked"])
@pytest.mark.parametrize("source_kind", ["files", "bids", "recipe"])
def test_wizard_controls_never_show_as_independent_windows(
    qapp, qtbot, decision, source_kind
):
    """Observe transient shows too: a final widget snapshot misses white flashes."""
    escaped_windows = []

    class WindowObserver(QObject):
        def eventFilter(self, obj, event):
            if (
                event.type() == QEvent.Type.Show
                and isinstance(obj, QWidget)
                and obj.isWindow()
                and not isinstance(obj, QDialog)
            ):
                escaped_windows.append((type(obj).__name__, obj.objectName()))
            return False

    observer = WindowObserver()
    qapp.installEventFilter(observer)
    try:
        # Initial construction and a rebuilt final review use the same renderer.
        for initial_step in ("Choose EEG Data", "Review and Import"):
            eeg_file = "/tmp/sub-01_task-mi.fif"
            preview = {
                "summary": "Found 1 EEG file(s).",
                "event_roles": {"1": "class label candidate"},
                "class_map": {"1": "left"},
            }
            if source_kind == "recipe":
                preview["recipe_reload_summary"] = {
                    "eeg_file_remap_options": [
                        {"saved": "/tmp/old.fif", "candidates": [{"path": eeg_file}]}
                    ],
                }
            dialog = _make_dialog(
                qtbot,
                scan_result={
                    "eeg_files": [eeg_file],
                    "source_kind": "bids" if source_kind == "bids" else "files",
                    "bids": {"is_bids": source_kind == "bids"},
                },
                preview=preview,
                validation_decision=_validation_decision(decision),
                initial_step=initial_step,
                choices={"skip_labels": initial_step == "Review and Import"},
            )
            dialog.show()
            _show_step(dialog, "Review and Import")
            qtbot.wait(0)
            dialog.save_recipe_check.click()
            qtbot.wait(0)
            dialog.close()
    finally:
        qapp.removeEventFilter(observer)

    assert escaped_windows == []


def test_data_interpretation_preview_dialog_renders_payload(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(["/tmp/source/sub-01_task-mi.fif"]),
        preview={
            "summary": "Found 1 EEG file(s).",
            "source_selection": "Single file",
            "metadata_preview": [_mi_metadata()],
            "warnings": ["Review metadata."],
            "confirmation_items": ["Confirm session metadata."],
            "event_roles": {
                "cue": "class label candidate",
                "onset": "time anchor",
            },
            "class_map": {"1": "left", "2": "right"},
            "downstream_impacts": ["Training uses this recipe trace."],
        },
        validation_decision=_single_issue(
            "needs_confirmation", "Match Labels", "Confirm event role mapping."
        ),
    )

    assert dialog.windowTitle() == "Import EEG Data"
    assert dialog.decision == "needs_confirmation"
    assert dialog.file_tree.topLevelItemCount() == 1
    assert len(_visible_class_editors(dialog)) == 2
    panel_titles = set(_panel_titles(dialog))
    assert "Choose EEG Data" in panel_titles
    assert "Load Labels" in panel_titles
    assert "Review Metadata" in panel_titles
    assert "Match Labels" in panel_titles
    assert "Review and Import" in panel_titles
    advanced_header = dialog.match_advanced_toggle.parentWidget()
    assert advanced_header is not None
    assert advanced_header.objectName() == "DataImportPanelHeader"
    assert dialog.event_group.title() == ""
    event_group_text = _label_text(dialog.event_group)
    assert "Labels inside EEG files" in event_group_text
    assert dialog.findChild(QLabel, "InterpretationSummary") is None
    scope_text = _group_text(dialog, "Choose EEG Data")
    assert "Selected scope" in scope_text
    assert "Single file" in scope_text
    assert "Scan location" in scope_text
    assert "Type" not in scope_text
    assert dialog.confirmation_label.text() == ""
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)
    review_text = _visible_step_text(dialog, "Review and Import")
    assert [
        label.text()
        for label in dialog.import_review_card.findChildren(
            QLabel, "DataImportReviewItem"
        )
        if label.isVisibleTo(dialog)
    ] == [
        "EEG data",
        "Metadata",
        "Label source",
        "Label placement",
        "Resource check",
        "Recipe",
    ]
    assert not any(
        "import report" in button.text().lower()
        for button in dialog.findChildren(QPushButton)
    )
    assert "Confirm session metadata." not in review_text
    assert "After import" not in review_text
    assert "Training uses this recipe trace." not in review_text
    assert not dialog.findChildren(QPlainTextEdit)
    assert dialog.apply_button.text() == "Confirm and Import"
    assert dialog.next_button.objectName() == "DataImportNextButton"
    assert dialog.apply_button.objectName() == "DataImportConfirmButton"
    assert dialog.get_result() == {
        "confirmed": True,
        "save_recipe": False,
        "choices": {"label_carrier": "embedded_events"},
    }


def test_data_interpretation_preview_dialog_uses_one_panel_per_step(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/sub-01_task-mi_raw.fif"], ["/tmp/source/events.tsv"]
        ),
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                _metadata(
                    "sub-01_task-mi_raw.fif",
                    subject="01",
                    session="01",
                    task="mi",
                    run="1",
                ),
            ],
            "label_carrier_preview": [
                _onset_table(
                    "/tmp/source/events.tsv",
                    "TSV",
                    target_file="sub-01_task-mi_raw.fif",
                    role="class cue labels",
                ),
            ],
            "event_roles": {"trial_type": "class cue"},
        },
        decision="safe",
    )
    _show_wizard(qtbot, dialog, 960, 640)

    ok_button = dialog.apply_button
    cancel_button = dialog.cancel_button

    assert _widget_left(cancel_button, dialog) < _widget_left(
        dialog.back_button, dialog
    )
    for index, title in enumerate(_STEPS):
        assert dialog.step_stack.currentIndex() == index
        assert _visible_group_titles(dialog) == [title]
        assert dialog.back_button.isEnabled() == (index > 0)
        if index + 1 < len(_STEPS):
            assert dialog.next_button.isVisible()
            assert dialog.next_button.text() == f"Next: {_STEPS[index + 1]}"
            assert not ok_button.isVisible()
            dialog.next_button.click()
            qtbot.wait(0)

    assert not dialog.next_button.isVisible()
    assert ok_button.isVisible()
    assert ok_button.text() == "Confirm and Import"
    assert not dialog.confirmation_label.isVisible()
    assert dialog.save_recipe_check.isVisible()


def test_data_interpretation_preview_dialog_shows_selected_files_not_scan_type(qtbot):
    dialog = _three_selected_recordings(qtbot)

    scope_text = _group_text(dialog, "Choose EEG Data")

    assert "3 selected file(s)" in scope_text
    assert "A01T.gdf, A02T.gdf, A03T.gdf" in scope_text
    assert "+13 more" not in scope_text
    assert "Scan location" in scope_text
    assert "folder" not in scope_text.lower()


def test_choose_eeg_data_cards_stay_compact_for_small_selection(qtbot):
    dialog = _three_selected_recordings(
        qtbot,
        [
            "/tmp/source/events.tsv",
            "/tmp/source/events.json",
            "/tmp/source/markers.csv",
        ],
    )
    dialog.resize(1040, 760)
    dialog.show()
    _show_step(dialog, "Choose EEG Data")
    qtbot.wait(0)

    metric_cards = [
        card
        for card in dialog.findChildren(QFrame)
        if card.objectName() == "DataImportMetricCard"
    ]
    assert metric_cards
    assert max(card.height() for card in metric_cards) <= 150
    vertical_scrollbar = dialog.scroll_area.verticalScrollBar()
    assert vertical_scrollbar is not None
    assert vertical_scrollbar.maximum() == 0
    assert (
        dialog.scroll_area.verticalScrollBarPolicy()
        == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )


def test_cancelled_revalidation_restores_staged_metadata_draft(qtbot):
    source = "/tmp/sub-08_task-mi_run-04.edf"
    staged_choices = {
        "metadata_overrides": {
            Path(source).name: {
                "subject": "S008",
                "task": "motor imagery",
            }
        }
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([source], source=source),
        preview={
            "metadata_preview": [
                _metadata(
                    Path(source).name,
                    subject=("", "missing"),
                    task=("", "missing"),
                    run="04",
                )
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {"event_code": "T1", "class_name": "left fist"},
                ]
            },
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Review Metadata",
                    issue="Subject metadata is missing.",
                    severity="blocked",
                )
            ],
        ),
        initial_step="Review and Import",
        choices=staged_choices,
    )
    dialog.show()
    qtbot.wait(0)

    item = dialog.file_tree.topLevelItem(0)
    assert item is not None
    assert item.text(1) == "S008"
    assert item.text(3) == "motor imagery"
    assert (
        dialog.get_result()["choices"]["metadata_overrides"]
        == (staged_choices["metadata_overrides"])
    )
    assert dialog.apply_button.isEnabled()
    assert not dialog.review_actions_panel.isVisibleTo(dialog)


def test_data_interpretation_preview_dialog_can_open_at_resume_step(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={"summary": "Found 1 EEG file(s)."},
        decision="safe",
        initial_step="Review Metadata",
    )
    dialog.show()
    qtbot.wait(0)

    assert dialog.step_stack.currentIndex() == 2
    assert _visible_group_titles(dialog) == ["Review Metadata"]
    assert dialog.next_button.text() == "Next: Match Labels"


def test_data_interpretation_preview_dialog_prefers_preview_counts(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            [f"/tmp/source/sub-{subject}.fif" for subject in ("01", "02", "03")],
            ["/tmp/source/events.tsv"],
        ),
        preview={
            "summary": "Found 2 EEG file(s).",
            "file_count": 2,
            "label_carrier_count": 0,
            "metadata_preview": [
                _metadata(
                    f"sub-{subject}.fif",
                    subject=subject,
                    session=None,
                    task=None,
                    run=None,
                )
                for subject in ("01", "03")
            ],
        },
        decision="safe",
    )

    assert dialog._file_count() == 2
    assert dialog._label_carrier_count() == 0
    assert dialog.file_tree.topLevelItemCount() == 2


def test_data_interpretation_preview_dialog_keeps_apply_actions_visible(qtbot):
    metadata_preview = [
        _metadata(
            f"sub-{index:02d}_task-mi_raw.fif",
            subject=f"{index:02d}",
            session="01",
            task="mi",
            run="1",
        )
        for index in range(1, 18)
    ]
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            [f"/tmp/source/sub-{index:02d}_task-mi_raw.fif" for index in range(1, 18)]
        ),
        preview={
            "summary": "Found 17 EEG file(s).",
            "file_count": 17,
            "metadata_preview": metadata_preview,
            "event_roles": {
                f"event_{index}": "class label candidate" for index in range(1, 16)
            },
            "confirmation_items": [
                f"Confirm event_{index} role." for index in range(1, 16)
            ],
        },
        validation_decision={
            "decision": "needs_confirmation",
            "required_confirmations": [
                f"Confirm event_{index} role." for index in range(1, 16)
            ],
        },
    )
    _show_wizard(qtbot, dialog, 1040, 520)

    scroll_areas = dialog.findChildren(QScrollArea)
    assert scroll_areas
    assert scroll_areas[0].widget() is not None
    ok_button = dialog.apply_button
    cancel_button = dialog.cancel_button
    assert cancel_button.isVisible()
    assert _widget_left(cancel_button, dialog) < _widget_left(
        dialog.back_button, dialog
    )
    assert cancel_button.geometry().bottom() <= dialog.contentsRect().bottom()


def test_data_interpretation_preview_dialog_tables_fit_product_layout(qtbot):
    events = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(["/tmp/source/sub-01_task-mi_run-01.fif"], [events]),
        preview={
            "class_map": {"left": "Left hand", "right": "Right hand"},
            "class_map_source": "label_carriers",
            "label_carrier_preview": [
                _onset_table(
                    events,
                    "TSV",
                    label_candidates=["trial_type", "value"],
                    anchor_candidates=["onset", "sample"],
                    granularity="event",
                    role="class cue labels",
                ),
            ],
            "warnings": ["Review label-event mapping before applying."],
        },
        decision="needs_confirmation",
    )
    _show_wizard(qtbot, dialog)
    dialog._fit_all_tree_columns_to_viewport()
    qtbot.wait(0)

    assert dialog.event_tree.textElideMode() == Qt.TextElideMode.ElideRight
    for tree in (
        dialog.file_tree,
        dialog.event_tree,
    ):
        header = tree.header()
        assert header is not None
        assert not header.stretchLastSection()
        for column in range(tree.columnCount()):
            assert (
                header.sectionResizeMode(column) == QHeaderView.ResizeMode.Interactive
            )
        viewport = tree.viewport()
        assert viewport is not None
        assert abs(header.length() - viewport.width()) <= 2
        assert tree.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert "alternate-background-color" in dialog.styleSheet()
    assert "#ffffff" not in dialog.styleSheet().lower()
    assert "#000000" not in dialog.styleSheet().lower()

    assert dialog.rule_label_field_combo.currentData() == "trial_type"


def test_data_interpretation_preview_dialog_tables_shrink_without_overflow(qtbot):
    events = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(["/tmp/source/sub-01_task-mi_run-01.fif"], [events]),
        preview={
            "metadata_preview": [
                _metadata(
                    "sub-01_task-mi_run-01.fif",
                    subject="01",
                    session="session-01",
                    task="motor-imagery",
                    run="01",
                ),
            ],
            "label_carrier_preview": [
                _bids_events(
                    events,
                    label_candidates=["trial_type"],
                    anchor_candidates=["onset"],
                    role="class cue labels",
                ),
            ],
            "event_roles": {"trial_type": "class cue"},
            "recipe_trace": ["scan:scan-1", "candidate:candidate-1"],
        },
        validation_decision=_validation_decision("safe"),
    )
    _show_wizard(qtbot, dialog, 760, 720)

    def assert_labels_fit():
        for label in dialog.step_labels:
            assert (
                label.fontMetrics().horizontalAdvance(label.text())
                <= label.contentsRect().width() + 1
            ), label.text()

    rendered_step_labels = [label.text() for label in dialog.step_labels]
    full_step_labels = [f"{i}. {title}" for i, title in enumerate(_STEPS, 1)]
    compact_step_labels = [
        "1. EEG",
        "2. Labels",
        "3. Details",
        "4. Match",
        "5. Review",
    ]
    assert rendered_step_labels in (full_step_labels, compact_step_labels)
    if rendered_step_labels == compact_step_labels:
        assert [label.toolTip() for label in dialog.step_labels] == list(_STEPS)
    assert_labels_fit()

    for step_title, tree in (
        ("Review Metadata", dialog.file_tree),
        ("Match Labels", dialog.event_tree),
    ):
        _show_step(dialog, step_title)
        qtbot.wait(0)
        dialog._fit_all_tree_columns_to_viewport()
        qtbot.wait(0)
        header = tree.header()
        assert header is not None
        viewport = tree.viewport()
        horizontal_scrollbar = tree.horizontalScrollBar()
        assert viewport is not None
        assert horizontal_scrollbar is not None
        assert abs(header.length() - viewport.width()) <= 2
        assert horizontal_scrollbar.maximum() == 0, step_title

    for label, full_text in zip(
        dialog.step_labels,
        full_step_labels,
        strict=True,
    ):
        label.setText(full_text)
        label.setFixedWidth(
            max(1, label.fontMetrics().horizontalAdvance(full_text) // 2),
        )
    dialog._compact_clipped_step_labels()

    assert [label.toolTip() for label in dialog.step_labels] == dialog._step_titles
    assert_labels_fit()

    for label, full_text, compact_text in zip(
        dialog.step_labels,
        full_step_labels,
        compact_step_labels,
        strict=True,
    ):
        label.setText(full_text)
        content_insets = label.width() - label.contentsRect().width()
        metrics = label.fontMetrics()
        compact_width = metrics.horizontalAdvance(compact_text)
        label.setFixedWidth(
            content_insets + compact_width - metrics.horizontalAdvance("m")
        )
    dialog._compact_clipped_step_labels()

    fitted_step_labels = [label.text() for label in dialog.step_labels]
    assert all(
        text.startswith(f"{index}. ")
        for index, text in enumerate(fitted_step_labels, start=1)
    )
    assert any(
        text != compact_text
        for text, compact_text in zip(
            fitted_step_labels,
            compact_step_labels,
            strict=True,
        )
    )
    assert [label.toolTip() for label in dialog.step_labels] == dialog._step_titles
    assert_labels_fit()


def test_data_interpretation_preview_dialog_skip_labels_keeps_metadata_edits(qtbot):
    recording = "/tmp/source/sub-01_task-mi.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([recording]),
        choices={"metadata_overrides": {recording: {"subject": "01"}}},
        preview={
            "metadata_preview": [_mi_metadata()],
            "class_map": {"1": "left", "2": "right"},
        },
        decision="needs_confirmation",
    )

    metadata_item = dialog.file_tree.topLevelItem(0)
    assert metadata_item is not None
    metadata_item.setText(2, "session-01")

    _show_step(dialog, "Load Labels")
    dialog.skip_labels_btn.click()

    result = dialog.get_result()

    assert result["choices"]["skip_labels"] is True
    assert result["choices"]["metadata_overrides"] == {
        recording: {"session": "session-01"}
    }
    assert "class_map" not in result["choices"]
    assert "label_carrier" not in result["choices"]


def test_data_interpretation_preview_dialog_applies_smart_parse_task_and_run(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "metadata_preview": [
                _metadata(
                    "sub-01_task-mi_run-02_raw.fif",
                    subject=(None, "needs_confirmation"),
                    session=(None, "needs_confirmation"),
                    task=(None, "needs_confirmation"),
                    run=(None, "needs_confirmation"),
                ),
            ],
        },
        decision="needs_confirmation",
    )

    dialog.file_tree.apply_parsed_values(
        {
            "sub-01_task-mi_run-02_raw.fif": (
                "01",
                "-",
                "mi",
                "02",
            )
        }
    )

    result = dialog.get_result()

    assert result["choices"]["metadata_overrides"] == {
        "sub-01_task-mi_run-02_raw.fif": {
            "subject": "01",
            "task": "mi",
            "run": "02",
        }
    }


def test_data_interpretation_preview_dialog_shows_format_boundaries(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "format_capabilities": [
                {
                    "name": "brainvision.vhdr",
                    "format": "BrainVision",
                    "status": "needs_review",
                    "message": "Review stimulus, response, sync, and segment markers.",
                },
                {
                    "name": "lsl_recording.xdf",
                    "format": "XDF / LSL",
                    "status": "blocked",
                    "message": (
                        "XDF / LSL stream selection is not available in this "
                        "import wizard yet."
                    ),
                },
            ],
        },
        decision="needs_confirmation",
    )

    _show_step(dialog, "Review and Import")
    label = dialog._review_summary_value_labels["EEG data"]
    assert "BrainVision" not in label.text()
    assert "XDF / LSL: blocked" in label.text()
    details = label.toolTip()
    assert "BrainVision" in details
    assert "Review stimulus, response, sync, and segment markers." in details
    assert "XDF / LSL" in details
    assert "stream selection is not available" in details


def _panel_titles(dialog) -> list[str]:
    return [
        label.text()
        for label in dialog.findChildren(QLabel)
        if label.objectName() == "DataImportPanelTitle" and label.text().strip()
    ]
