"""Reviewing embedded and BIDS event codes, roles and class names."""

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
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


def test_match_labels_internal_source_hides_loaded_label_setup(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "event_roles": {"internal_events": "class cue"},
            "class_map": {"769": "left", "770": "right"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert dialog.label_source_mode_combo.currentData() == "internal_events"
    assert dialog.label_source_mode_combo.width() == 225
    assert dialog.label_source_mode_combo.maximumWidth() == 225
    assert "Use labels from" not in _visible_step_text(dialog, "Match Labels")
    assert "Source" in _visible_step_text(dialog, "Match Labels")
    assert "Use events inside the EEG files" not in _visible_step_text(
        dialog,
        "Match Labels",
    )
    assert not dialog.internal_event_card.isVisible()
    assert dialog.event_group.isVisible()
    assert dialog.event_group.title() == ""
    event_group_text = "\n".join(
        label.text()
        for label in dialog.event_group.findChildren(QLabel)
        if label.text().strip()
    )
    assert "Labels inside EEG files" in event_group_text
    assert not dialog.pairing_card.isVisible()
    assert not dialog.label_values_card.isVisible()
    assert not dialog.placement_card.isVisible()
    assert dialog.get_result()["choices"]["label_carrier"] == "embedded_events"


def test_match_labels_internal_source_does_not_return_label_file_choices(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "label_candidates": ["classlabel"],
                    "anchor_candidates": ["trial order"],
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "placement_method": "eeg_event",
                    "role": "class cue labels",
                },
            ],
            "event_roles": {"internal_events": "event role candidates"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    _show_step(dialog, "Match Labels")

    internal_index = dialog.label_source_mode_combo.findData("internal_events")
    dialog.label_source_mode_combo.setCurrentIndex(internal_index)
    dialog.label_source_mode_combo.activated.emit(internal_index)
    result = dialog.get_result()

    assert result["choices"]["label_carrier"] == "embedded_events"
    assert "label_carrier_choices" not in result["choices"]


@pytest.mark.parametrize("preview_loaded", [False, True])
def test_internal_source_refresh_distinguishes_unread_from_empty_events(
    qtbot, preview_loaded
):
    """A read with zero events must block, not offer an endless refresh loop."""
    label_path = "/tmp/source/sub-01_task-rest_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/sub-01_task-rest_eeg.vhdr"],
            "label_carriers": [label_path],
            "bids": {"is_bids": True},
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "format": "BIDS events",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                }
            ],
            "internal_event_preview": (
                {"candidate_label_events": [], "not_used_events": [], "total_files": 1}
                if preview_loaded
                else {}
            ),
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    dialog.label_source_mode_combo.setCurrentIndex(
        dialog.label_source_mode_combo.findData("internal_events")
    )
    assert dialog.next_button.isEnabled() is (not preview_loaded)
    assert (dialog.next_button.text() == "Refresh label preview") is (
        not preview_loaded
    )
    assert not _visible_class_editors(dialog)
    if not preview_loaded:
        # Switching back before submitting must not retain an internal refresh action.
        dialog.label_source_mode_combo.setCurrentIndex(
            dialog.label_source_mode_combo.findData("loaded_label_files")
        )
        assert dialog.next_button.text() != "Refresh label preview"
        dialog.label_source_mode_combo.setCurrentIndex(
            dialog.label_source_mode_combo.findData("internal_events")
        )
        dialog.next_button.click()
        assert dialog.get_result()["resume_step"] == "Match Labels"
        assert dialog.get_result()["choices"]["label_carrier"] == "embedded_events"
        assert "internal_event_selection" not in dialog.get_result()["choices"]


def test_match_labels_internal_source_hides_label_file_class_map(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                },
            ],
            "class_map": {"1": "1", "2": "2", "3": "3", "4": "4"},
            "class_map_source": "label_carriers",
            "event_roles": {"internal_events": "event role candidates"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    _show_step(dialog, "Match Labels")

    assert list(_visible_class_editors(dialog)) == ["1", "2", "3", "4"]

    internal_index = dialog.label_source_mode_combo.findData("internal_events")
    dialog.label_source_mode_combo.setCurrentIndex(internal_index)
    dialog.label_source_mode_combo.activated.emit(internal_index)
    result = dialog.get_result()

    assert not _visible_class_editors(dialog)
    assert "class_map" not in result["choices"]
    assert result["choices"]["label_carrier"] == "embedded_events"
    assert "Internal EEG events" in _tree_text(dialog.event_tree)


def test_match_labels_can_toggle_source_after_class_map_widget_rebuild(qtbot):
    label_path = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": label_path,
                    "name": "A01T.mat",
                    "format": "MAT",
                    "selected_label_field": "classlabel",
                    "selected_anchor": "trial order",
                },
            ],
            "class_map": {"1": "1", "2": "2"},
            "class_map_source": "label_carriers",
            "event_roles": {"internal_events": "event role candidates"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    dialog.label_source_mode_combo.setCurrentIndex(
        dialog.label_source_mode_combo.findData("internal_events")
    )
    qtbot.wait(0)
    dialog.label_source_mode_combo.setCurrentIndex(
        dialog.label_source_mode_combo.findData("loaded_label_files")
    )
    qtbot.wait(0)
    dialog.label_source_mode_combo.setCurrentIndex(
        dialog.label_source_mode_combo.findData("internal_events")
    )
    qtbot.wait(0)

    assert not _visible_class_editors(dialog)
    assert "class_map" not in dialog.get_result()["choices"]


def test_match_labels_internal_source_uses_task_panel_for_suggested_events(qtbot):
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
            "internal_event_preview": {
                "pattern_status": "Shared event pattern detected",
                "names_reliable": False,
                "candidate_label_events": [
                    {
                        "code": "1",
                        "event_code": "769",
                        "use_as": "Class label",
                        "coverage": "3/3 files",
                        "event_count": 288,
                        "evidence": "Repeats once per trial",
                    },
                    {
                        "code": "2",
                        "event_code": "770",
                        "use_as": "Class label",
                        "coverage": "3/3 files",
                        "event_count": 288,
                        "evidence": "Repeats once per trial",
                    },
                ],
                "not_used_events": [
                    {
                        "code": "768",
                        "use_as": "Epoch anchor",
                        "reason": "Trial start event",
                        "event_count": 288,
                    },
                    {
                        "code": "1023",
                        "use_as": "Exclude",
                        "reason": "Rejected trial / artifact",
                        "event_count": 6,
                    },
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "Suggested training labels" in visible_text
    assert "Source evidence" not in visible_text
    assert "Use this when class labels are stored as EEG events." not in visible_text
    assert "Other EEG events" in visible_text
    assert "can be added as training labels" in visible_text
    assert "Selection preview: train on 769, 770" in visible_text
    assert "other events: 768, 1023" in visible_text
    assert "Event names need review" in visible_text
    assert "769" in visible_text
    assert "770" in visible_text
    assert "Training class" in visible_text
    assert "Repeats once per trial" not in visible_text
    assert "288 events · 3/3 files" in visible_text
    assert "6 events · 3/3 files" in visible_text
    assert "768" in visible_text
    assert "EEG event only" in visible_text
    assert "Not used for training" not in visible_text
    assert dialog.event_group.title() == ""
    assert dialog.event_group.maximumHeight() > 1000

    assert list(_visible_class_editors(dialog)) == ["769", "770"]
    class_selector = _visible_class_editors(dialog)["769"]
    assert class_selector.currentText() == ""

    class_selector.setCurrentText("Left hand")
    second_selector = _visible_class_editors(dialog)["770"]
    second_selector.setCurrentText("Right hand")
    assert dialog.get_result()["choices"]["class_map"] == {
        "769": "left hand",
        "770": "right hand",
    }
    assert dialog.get_result()["choices"]["internal_event_selection"] == {
        "label_event_codes": ["769", "770"],
        "not_label_event_codes": ["768", "1023"],
        "class_map": {"769": "left hand", "770": "right hand"},
    }
    assert dialog.get_result()["choices"]["event_roles"] == {
        "769": "class label",
        "770": "class label",
        "768": "not a label",
        "1023": "not a label",
    }


def test_match_labels_internal_source_requires_complete_named_selection(qtbot):
    """An embedded-event draft cannot bypass review on a partial local choice."""
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "", "decision": "needs_confirmation"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "", "decision": "safe"},
                    "run": {"value": "", "decision": "safe"},
                }
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {"event_code": "769", "event_count": 72},
                    {"event_code": "770", "event_count": 72},
                ],
                "not_used_events": [{"event_code": "768", "event_count": 72}],
            },
        },
        validation_decision=_validation_decision(
            "needs_confirmation",
            [
                _review_action(
                    target_step="Review Metadata",
                    issue="Confirm subject metadata for A01T.gdf.",
                    severity="needs_confirmation",
                ),
                _review_action(
                    target_step="Match Labels",
                    issue="Confirm which EEG events become training labels.",
                    severity="needs_confirmation",
                ),
            ],
        ),
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert dialog._label_placement_needs_review() is True
    assert dialog.can_submit_for_backend_review() is False
    assert not dialog.next_button.isEnabled()

    first_selector = _visible_class_editors(dialog)["769"]
    first_selector.setCurrentText("Left hand")
    metadata_item = dialog.file_tree.topLevelItem(0)
    metadata_item.setText(1, "01")
    qtbot.wait(0)

    assert dialog._label_placement_needs_review() is True
    assert dialog.can_submit_for_backend_review() is False
    assert not dialog.next_button.isEnabled()

    second_selector = _visible_class_editors(dialog)["770"]
    second_selector.setCurrentText("Right hand")
    qtbot.wait(0)

    assert dialog._label_placement_needs_review() is False
    assert dialog._match_labels_need_fresh_review() is True
    assert dialog.next_button.isEnabled()


def _embedded_event_dialog(qtbot, *, mapped=True):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "class_map": {"769": "left", "770": "right"} if mapped else {},
            "class_map_source": "internal_events",
            "metadata_preview": [
                {
                    "file": "A01T.gdf",
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "", "decision": "safe"},
                    "run": {"value": "", "decision": "safe"},
                }
            ],
            "internal_event_preview": {
                "candidate_label_events": [
                    {"event_code": "769", "event_count": 72},
                    {"event_code": "770", "event_count": 72},
                ],
                "not_used_events": [{"event_code": "768", "event_count": 72}],
            },
        },
        validation_decision=_validation_decision(
            "needs_confirmation",
            [
                _review_action(
                    target_step="Match Labels",
                    issue="Confirm which EEG events become training labels.",
                    severity="needs_confirmation",
                )
            ],
        ),
        choices={
            "label_carrier": "embedded_events",
            "internal_event_selection": {
                "label_event_codes": ["769", "770"],
                "not_label_event_codes": ["768"],
                "class_map": {"769": "left", "770": "right"},
            },
            "event_roles": {
                "769": "class label",
                "770": "class label",
                "768": "not a label",
            },
            "class_map": {"769": "left", "770": "right"},
        },
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert dialog.next_button.isEnabled()
    return dialog


@pytest.mark.parametrize("mapped", [False, True])
def test_internal_event_role_transition_immediately_disables_match_next(qtbot, mapped):
    dialog = _embedded_event_dialog(qtbot, mapped=mapped)
    _click_button(dialog, "Use for training", event_code="768")
    assert not dialog.next_button.isEnabled()

    editors = _visible_class_editors(dialog)
    assert list(editors) == ["768", "769", "770"]
    editors["768"].setCurrentText("New cue")
    assert dialog.next_button.isEnabled()
    choices = dialog.get_result()["choices"]
    assert choices["internal_event_selection"] == {
        "label_event_codes": ["768", "769", "770"],
        "not_label_event_codes": [],
        "class_map": {"768": "New cue", "769": "left", "770": "right"},
    }
    assert choices["class_map"] == choices["internal_event_selection"]["class_map"]


def test_excluding_last_event_does_not_restore_the_original_class_map(qtbot):
    dialog = _embedded_event_dialog(qtbot)
    for code in ("769", "770"):
        _click_button(dialog, "Exclude from training", event_code=code)

    assert not _visible_class_editors(dialog)
    choices = dialog.get_result()["choices"]
    assert "class_map" not in choices
    assert choices["internal_event_selection"] == {
        "label_event_codes": [],
        "not_label_event_codes": ["768", "769", "770"],
        "class_map": {},
    }
    assert set(choices["event_roles"].values()) == {"not a label"}
    _click_button(dialog, "Use for training", event_code="770")
    qtbot.waitUntil(lambda: _assert_internal_tables_fit(dialog))
    assert list(_visible_class_editors(dialog)) == ["770"]
    assert dialog.get_result()["choices"]["class_map"] == {"770": "right"}


def test_exclusions_from_map_only_preview_reach_review(qtbot):
    from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
        merge_interpretation_choices,
    )

    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={"class_map": {"769": "left", "770": "right"}},
        choices={"label_carrier": "embedded_events"},
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    _click_button(dialog, "Exclude from training", event_code="769")
    choices = dialog.get_result()["choices"]
    assert choices["class_map"] == {"770": "right"}
    assert choices["event_roles"] == {"769": "not a label", "770": "class label"}
    _click_button(dialog, "Exclude from training", event_code="770")
    choices = dialog.get_result()["choices"]
    assert "class_map" not in choices
    merged = merge_interpretation_choices(
        {
            "class_map": {"770": "right"},
            "internal_event_selection": {"label_event_codes": ["770"]},
        },
        choices,
    )
    assert "class_map" not in merged
    assert merged["internal_event_selection"] == {
        "label_event_codes": [],
        "not_label_event_codes": ["769", "770"],
        "class_map": {},
    }


def _assert_internal_tables_fit(dialog):
    group = dialog.event_group
    training = group.findChild(QWidget, "DataImportInternalLabelsTable")
    other = group.findChild(QWidget, "DataImportInternalOtherEventsTable")
    title = next(
        label
        for label in group.findChildren(QLabel, "DataImportSourceTitle")
        if label.text() == "Other EEG events"
    )
    assert training.geometry().bottom() < title.y() < other.y()
    area = dialog.scroll_area
    if (
        dialog.step_stack.currentWidget().minimumSizeHint().height()
        > area.viewport().height()
    ):
        assert area.verticalScrollBar().maximum() > 0


def test_switching_label_sources_keeps_internal_edits_private(qtbot):
    dialog = _embedded_event_dialog(qtbot)
    combo = dialog.label_source_mode_combo
    qtbot.waitUntil(lambda: _assert_internal_tables_fit(dialog))
    editors = _visible_class_editors(dialog)
    editors["769"].setCurrentText("Revised")
    editors["770"].setCurrentText("")
    combo.setCurrentIndex(combo.findData("loaded_label_files"))
    external = dialog.get_result()["choices"]
    assert "internal_event_selection" not in external
    assert "Revised" not in external.get("class_map", {}).values()

    combo.setCurrentIndex(combo.findData("internal_events"))
    qtbot.waitUntil(lambda: _assert_internal_tables_fit(dialog))
    restored = _visible_class_editors(dialog)
    assert restored["769"].currentText() == "Revised"
    assert restored["770"].currentText() == ""
    assert not dialog.next_button.isEnabled()
    restored["770"].setCurrentText("Right hand")
    assert dialog.next_button.isEnabled()
    assert dialog.get_result()["choices"]["class_map"]["769"] == "Revised"


def test_cancelled_physionet_revalidation_restores_staged_event_draft(qtbot):
    """A cancelled recheck must render the exact T1/T2 draft over its baseline."""
    source = "/tmp/physionet-eegmmidb-S008R04.edf"
    class_map = {"T1": "left fist", "T2": "right fist"}
    staged_choices = {
        "label_carrier": "embedded_events",
        "class_map": class_map,
        "internal_event_selection": {
            "label_event_codes": ["T1", "T2"],
            "class_map": class_map,
        },
        "run_event_mappings": {
            Path(source).name: class_map,
        },
    }
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": source,
            "eeg_files": [source],
        },
        preview={
            "summary": "Found 1 EEG file(s).",
            "metadata_preview": [
                {
                    "file": Path(source).name,
                    "subject": {"value": "S008", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "motor imagery", "decision": "safe"},
                    "run": {"value": "04", "decision": "safe"},
                }
            ],
            "internal_event_preview": {
                "pattern_status": "Run-dependent event names need review",
                "names_reliable": False,
                "candidate_label_events": [],
                "not_used_events": [
                    {"event_code": "T0", "event_count": 15},
                    {"event_code": "T1", "event_count": 7},
                    {"event_code": "T2", "event_count": 8},
                ],
            },
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Match Labels",
                    issue="Confirm run-dependent T1/T2 event mapping.",
                    severity="blocked",
                )
            ],
        ),
        initial_step="Review and Import",
        choices=staged_choices,
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)

    assert dialog.step_stack.currentIndex() == dialog._step_titles.index(
        "Review and Import"
    )
    action_text = "\n".join(
        label.text()
        for label in dialog.review_actions_panel.findChildren(QLabel)
        if label.text().strip()
    )
    assert "Cannot import yet" not in action_text
    assert not dialog.review_actions_panel.isVisibleTo(dialog)
    assert dialog.apply_button.isEnabled()

    _show_step(dialog, "Match Labels")
    assert {
        code: selector.currentText()
        for code, selector in _visible_class_editors(dialog).items()
    } == {"T1": "Left fist", "T2": "Right fist"}
    assert dialog.get_result()["choices"] == {
        **staged_choices,
        "internal_event_selection": {
            "label_event_codes": ["T1", "T2"],
            "not_label_event_codes": ["T0"],
            "class_map": class_map,
        },
        "event_roles": {
            "T0": "not a label",
            "T1": "class label",
            "T2": "class label",
        },
    }


def test_same_named_recordings_and_labels_restore_only_their_own_edits(qtbot):
    eeg = ["/data/one/test_raw.fif", "/data/two/test_raw.fif"]
    labels = ["/data/one/events.tsv", "/data/two/events.tsv"]
    source_row = {
        "role": "stimulus",
        "keep_event": True,
        "use_as_class": True,
        "class_name": "left",
        "decision": "resolved",
        "count": 2,
    }
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/data",
            "eeg_files": eeg,
            "label_carriers": labels,
        },
        preview={
            "selected_eeg_files": eeg,
            "metadata_preview": [{"file": path} for path in eeg],
            "label_carrier_preview": [
                {"path": path, "value_decisions": {"left": source_row}}
                for path in labels
            ],
        },
        choices={
            "metadata_overrides": {eeg[0]: {"subject": "first"}},
            "label_carrier_choices": {
                labels[0]: {
                    "value_decisions": {
                        "left": {"class_name": "reviewed", "count": 900}
                    }
                }
            },
        },
        validation_decision={"decision": "safe"},
    )
    assert [dialog.file_tree.topLevelItem(i).text(0) for i in range(2)] == [
        "test_raw.fif"
    ] * 2
    assert [dialog.file_tree.topLevelItem(i).text(1) for i in range(2)] == ["first", ""]
    dialog.file_tree.apply_parsed_values({eeg[1]: ("second", "-", "-", "-")})
    assert dialog.get_result()["choices"]["metadata_overrides"] == {
        eeg[0]: {"subject": "first"},
        eeg[1]: {"subject": "second"},
    }
    decisions = dialog.event_value_editor.changed_decisions_by_carrier()
    assert set(decisions) == {labels[0]}
    assert decisions[labels[0]]["left"]["class_name"] == "reviewed"
    counts = dialog.event_value_editor.findChildren(
        QLabel, "DataImportValueDecisionCoverage"
    )
    assert all("2 occurrences" in label.toolTip() for label in counts)


def test_class_name_suggestions_do_not_mix_in_non_class_event_uses() -> None:
    choices = dict(DataInterpretationPreviewDialog._class_label_choices(""))

    assert "Artifact" not in choices
    assert "Ignored" not in choices


def test_match_labels_internal_source_moves_events_between_sections(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": ["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf"],
        },
        preview={
            "summary": "Found 2 EEG file(s).",
            "internal_event_preview": {
                "pattern_status": "Shared event pattern detected",
                "candidate_label_events": [
                    {"code": "1", "event_code": "769", "coverage": "2/2 files"},
                    {"code": "2", "event_code": "770", "coverage": "2/2 files"},
                ],
                "not_used_events": [
                    {
                        "code": "768",
                        "use_as": "Trial timing",
                        "reason": "Trial start marker",
                        "coverage": "2/2 files",
                    },
                ],
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.show()
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert list(_visible_class_editors(dialog)) == ["769", "770"]

    _visible_class_editors(dialog)["769"].setCurrentText("Left hand")
    _click_button(dialog, "Exclude from training", event_code="769")
    qtbot.wait(0)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "Changed by user" not in visible_text
    assert list(_visible_class_editors(dialog)) == ["770"]
    assert dialog.get_result()["choices"]["event_roles"] == {
        "768": "not a label",
        "769": "not a label",
        "770": "class label",
    }

    _click_button(dialog, "Use for training", event_code="769")
    qtbot.wait(0)

    assert _visible_class_editors(dialog)["769"].currentText() == "Left hand"
    assert list(_visible_class_editors(dialog)) == ["769", "770"]
    assert dialog.get_result()["choices"]["event_roles"] == {
        "768": "not a label",
        "769": "class label",
        "770": "class label",
    }


def test_match_labels_class_names_are_sorted_by_code(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "summary": "Found 1 EEG file(s).",
            "class_map": {"770": "right", "769": "left", "771": "feet"},
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    assert list(_visible_class_editors(dialog)) == ["769", "770", "771"]


def test_match_labels_step_keeps_bids_decisions_without_duplicate_event_card(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_run-01_raw.fif"],
            "label_carriers": [events_path],
            "bids": {
                "is_bids": True,
                "subjects": ["01"],
                "sessions": [],
                "tasks": ["mi"],
                "runs": ["01"],
                "events_files": [events_path],
            },
        },
        preview={
            "class_map": {"left": "Left hand", "right": "Right hand"},
            "class_map_source": "label_carriers",
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_run-01_events.tsv",
                    "format": "BIDS events",
                    "bids_event_columns": ["onset", "duration", "trial_type"],
                    "label_candidates": ["trial_type"],
                    "anchor_candidates": ["onset"],
                    "time_field_candidates": ["onset"],
                    "duration_candidates": ["duration"],
                    "selected_label_field": "trial_type",
                    "label_field_recommendation": {
                        "field": "trial_type",
                        "source": "bids_multi_run_evidence",
                        "reason_code": "trial_type_has_task_labels",
                        "facts": {"selected_run_count": 1},
                        "reason": (
                            "trial_type uses a generic event-role taxonomy and the "
                            "semantic-refinement evaluator kept untouched runs."
                        ),
                    },
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "label_value_counts": {"left": 3, "right": 3},
                    "value_decisions": {
                        "left": {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": "Left hand",
                            "decision": "unresolved",
                            "count": 3,
                        },
                        "right": {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": "Right hand",
                            "decision": "unresolved",
                            "count": 3,
                        },
                    },
                    "time_model": "seconds",
                    "placement_method": "time_field",
                    "granularity": "trial",
                    "events_json_sidecar_present": True,
                    "warnings": [
                        "sub-01_task-mi_run-01_events.tsv events.json sidecar is "
                        "missing; class names and event semantics need confirmation."
                    ],
                },
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 820)
    dialog.show()
    qtbot.wait(0)

    _show_step(dialog, "Match Labels")
    qtbot.wait(0)
    text = _visible_step_text(dialog, "Match Labels")

    assert not hasattr(dialog, "bids_event_review_card")
    assert "events.tsv columns" not in text
    assert "EEG/event pairing" not in text
    assert "Timing fields" not in text
    assert "Read labels from" in text
    assert dialog.rule_label_field_combo.currentText() == "Trial type"
    assert (
        "Trial type contains the task labels."
        in dialog.rule_label_field_combo.toolTip()
    )
    assert dialog.label_values_status_label.isHidden()
    assert "generic event-role taxonomy" not in text
    assert "semantic-refinement" not in text
    assert "untouched runs" not in text
    assert "Event value decisions" in text
    assert dialog.event_value_editor is not None
    assert any(
        editor.text() == "Left hand"
        for editor in dialog.event_value_editor.findChildren(QLineEdit)
    )
    assert "3 · 1/1" in text
    assert "events.json sidecar is missing" not in text
    assert "Choose which values are training classes" not in text
    assert "BIDS label values" in text
    assert "File pairing" not in text
    assert "Place labels by" not in text
    assert dialog.label_values_card.isVisibleTo(dialog)
    assert not dialog.pairing_card.isVisibleTo(dialog)
    assert not dialog.placement_card.isVisibleTo(dialog)


def test_bids_value_recommendation_uses_short_product_copy() -> None:
    text = DataInterpretationPreviewDialog._bids_label_field_recommendation_text(
        {
            "field": "value",
            "source": "bids_multi_run_evidence",
            "reason_code": "value_has_described_classes",
            "facts": {"selected_run_count": 3},
            "reason": (
                "generic event-role taxonomy; semantic-refinement across untouched runs"
            ),
        }
    )

    assert text == "Recommended from class descriptions across 3 selected runs."
    assert "taxonomy" not in text
    assert "refinement" not in text
    assert "untouched" not in text


def test_bids_mixed_explicit_label_fields_require_common_field_review(qtbot):
    carriers = []
    eeg_files = []
    events_files = []
    for run, field in ((1, "trial_type"), (2, "value")):
        eeg = f"/tmp/source/sub-01_task-P300_run-{run}_eeg.set"
        events = f"/tmp/source/sub-01_task-P300_run-{run}_events.tsv"
        eeg_files.append(eeg)
        events_files.append(events)
        carriers.append(
            {
                "path": events,
                "name": Path(events).name,
                "format": "BIDS events",
                "selected_target_file": eeg,
                "label_candidates": ["trial_type", "value"],
                "selected_label_field": field,
                "selected_anchor": "onset",
                "selected_duration_field": "duration",
                "label_field_recommendation": {
                    "field": field,
                    "source": "explicit_selection",
                    "reason": "Kept the explicit user or recipe selection.",
                },
                "value_decisions": {},
            }
        )

    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": eeg_files,
            "label_carriers": events_files,
            "bids": {"is_bids": True, "events_files": events_files},
        },
        preview={"label_carrier_preview": carriers},
        validation_decision={"decision": "needs_confirmation"},
    )

    _show_step(dialog, "Match Labels")

    assert dialog.rule_label_field_combo.currentData() == ""
    assert "Choose the field that contains the label values" in (
        dialog.label_values_status_label.text()
    )


def test_bids_present_sidecar_without_selected_field_levels_requests_class_review(
    qtbot,
):
    events = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_eeg.vhdr"],
            "label_carriers": [events],
            "bids": {"is_bids": True, "events_files": [events]},
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": events,
                    "name": Path(events).name,
                    "format": "BIDS events",
                    "selected_target_file": "/tmp/source/sub-01_task-mi_eeg.vhdr",
                    "label_candidates": ["trial_type"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "events_json_sidecar_present": True,
                    "selected_label_field_levels_available": False,
                    "value_decisions": {
                        "left": {
                            "decision": "unresolved",
                            "suggested_name": "left",
                        },
                        "right": {
                            "decision": "unresolved",
                            "suggested_name": "right",
                        },
                    },
                }
            ]
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    _show_step(dialog, "Match Labels")

    assert (
        "Choose which values are training classes"
        in dialog.label_values_status_label.text()
    )


def test_bids_value_decisions_are_returned_to_backend_choices(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_eeg.vhdr"],
            "label_carriers": [events_path],
            "bids": {"is_bids": True, "events_files": [events_path]},
        },
        preview={
            "metadata_preview": [
                {
                    "file": "sub-01_task-mi_eeg.vhdr",
                    "subject": {"value": "01", "decision": "resolved"},
                    "session": {"value": "", "decision": "optional"},
                    "task": {"value": "mi", "decision": "resolved"},
                    "run": {"value": "", "decision": "optional"},
                }
            ],
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_events.tsv",
                    "format": "BIDS events",
                    "selected_target_file": "/tmp/source/sub-01_task-mi_eeg.vhdr",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "event",
                    "role": "external labels",
                    "value_decisions": {
                        "left": {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": "Left hand",
                            "decision": "unresolved",
                            "count": 3,
                        },
                        "button_press": {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": "Button press",
                            "decision": "unresolved",
                            "count": 3,
                        },
                    },
                }
            ],
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Match Labels",
                    issue="Event values are unresolved.",
                    severity="blocked",
                )
            ],
        ),
    )
    dialog.resize(752, 752)
    dialog.show()
    qtbot.wait(0)

    assert dialog.rule_use_as_combo.currentData() == "external labels"
    for step_title in ("Review Metadata", "Match Labels", "Review and Import"):
        _show_step(dialog, step_title)
        qtbot.wait(0)
        assert not dialog.rule_use_as_combo.isVisibleTo(dialog)

    assert dialog.event_value_editor is not None
    dialog.event_value_editor.set_value_decision(
        "left",
        role="stimulus",
        use="class",
        class_name="Left hand",
    )
    dialog.event_value_editor.set_value_decision(
        "button_press",
        role="response",
        use="ignore",
    )

    result = dialog.get_result()
    choices = result["choices"]["label_carrier_choices"][events_path]
    assert choices["role"] == "external labels"
    assert choices["value_decisions"]["left"]["use_as_class"] is True
    assert choices["value_decisions"]["button_press"] == {
        "role": "response",
        "keep_event": True,
        "use_as_class": False,
        "suggested_name": "Button press",
        "decision_source": "user_choice",
        "provenance": "ui_event_value_editor",
    }
    assert dialog._has_unresolved_required_decisions() is False
    assert dialog.can_submit_for_backend_review() is True
    assert result["confirmed"] is True

    _show_step(dialog, "Review and Import")
    qtbot.wait(0)
    review_rows = {row["item"]: row for row in dialog._review_import_status_rows()}
    assert review_rows["Label placement"]["status"] == "Ready"
    assert review_rows["Label placement"]["action"] == ""
    assert "2 event values reviewed" in review_rows["Label placement"]["summary"]
    assert "Needs review" not in _visible_step_text(dialog, "Review and Import")
    assert dialog.apply_button.isEnabled() is True


def test_bids_staged_value_decisions_keep_baseline_evidence_and_recheck(qtbot):
    """A reopened BIDS review retains facts but returns its saved semantics."""
    events_path = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_eeg.vhdr"],
            "label_carriers": [events_path],
            "bids": {"is_bids": True, "events_files": [events_path]},
        },
        preview={
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_events.tsv",
                    "format": "BIDS events",
                    "selected_target_file": "/tmp/source/sub-01_task-mi_eeg.vhdr",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "event",
                    "role": "external labels",
                    "value_decisions": {
                        "left": {
                            "role": "stimulus",
                            "keep_event": True,
                            "use_as_class": True,
                            "class_name": "Suggested left",
                            "suggested_name": "Left hand",
                            "decision": "resolved",
                            "decision_source": "dataset_evidence",
                            "count": 7,
                            "provenance": "BIDS trial_type",
                        },
                    },
                }
            ],
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Match Labels",
                    issue="Event values are unresolved.",
                    severity="blocked",
                )
            ],
        ),
        choices={
            "label_carrier_choices": {
                events_path: {
                    "value_decisions": {
                        "left": {
                            "role": "stimulus",
                            "keep_event": True,
                            "use_as_class": True,
                            "class_name": "Left hand",
                            "decision_source": "user_choice",
                            "provenance": "ui_event_value_editor",
                        }
                    }
                }
            }
        },
    )

    assert dialog.event_value_editor is not None
    coverage = dialog.event_value_editor.findChild(
        QLabel, "DataImportValueDecisionCoverage"
    )
    assert "7 occurrences" in coverage.toolTip()
    evidence = dialog.event_value_editor.findChild(
        QLabel,
        "DataImportValueDecisionEvidence",
    )
    assert evidence is not None
    assert evidence.text() == "BIDS trial_type"
    assert dialog.event_value_editor.is_complete() is True
    assert dialog._event_value_decisions_ready_for_recheck() is True
    assert dialog._label_carrier_choices()[events_path]["value_decisions"]["left"] == {
        "role": "stimulus",
        "keep_event": True,
        "use_as_class": True,
        "class_name": "Left hand",
        "suggested_name": "Left hand",
        "decision_source": "user_choice",
        "provenance": "ui_event_value_editor",
    }


def test_event_value_edits_defer_hidden_review_rebuilds(qtbot, monkeypatch):
    dialog = _make_dialog(
        qtbot,
        validation_decision={"decision": "needs_confirmation"},
    )
    _show_step(dialog, "Match Labels")
    calls: list[str] = []
    monkeypatch.setattr(
        dialog,
        "_sync_apply_state",
        lambda: calls.append("apply"),
    )
    monkeypatch.setattr(
        dialog,
        "_sync_review_status_copy",
        lambda: calls.append("status"),
    )
    monkeypatch.setattr(
        dialog,
        "_refresh_review_action_cards",
        lambda: calls.append("actions"),
    )
    monkeypatch.setattr(
        dialog,
        "_refresh_review_import_summary",
        lambda: calls.append("summary"),
    )

    dialog._handle_event_value_decisions_changed()

    assert calls == ["apply"]


def test_completed_event_values_can_recheck_with_only_optional_metadata_missing(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_eeg.vhdr"],
            "label_carriers": [events_path],
            "bids": {"is_bids": True, "events_files": [events_path]},
        },
        preview={
            "metadata_preview": [
                {
                    "file": "sub-01_task-mi_eeg.vhdr",
                    "subject": {"value": "01", "decision": "resolved"},
                    "session": {"value": "", "decision": "optional"},
                    "task": {"value": "", "decision": "blocked"},
                    "run": {"value": "", "decision": "optional"},
                }
            ],
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_events.tsv",
                    "format": "BIDS events",
                    "selected_target_file": "/tmp/source/sub-01_task-mi_eeg.vhdr",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "event",
                    "role": "external labels",
                    "value_decisions": {
                        "left": {
                            "role": "unknown",
                            "keep_event": None,
                            "use_as_class": None,
                            "suggested_name": "Left hand",
                            "decision": "unresolved",
                            "count": 3,
                        },
                    },
                }
            ],
        },
        validation_decision=_validation_decision(
            "blocked",
            [
                _review_action(
                    target_step="Match Labels",
                    issue="Event values are unresolved.",
                    severity="blocked",
                )
            ],
        ),
    )

    assert dialog.event_value_editor is not None
    dialog.event_value_editor.set_value_decision(
        "left",
        role="stimulus",
        use="class",
        class_name="Left hand",
    )

    assert dialog._event_value_decisions_ready_for_recheck() is True
    assert dialog._has_unresolved_required_decisions() is False
    assert dialog.can_submit_for_backend_review() is True
    assert dialog._review_ready_for_recheck() is True
    assert dialog.apply_button.isEnabled() is True
    assert dialog.get_result()["confirmed"] is True


def test_regular_folder_events_tsv_uses_general_label_flow(qtbot):
    events_path = "/tmp/source/events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "folder",
            "eeg_files": ["/tmp/source/A01T.gdf"],
            "label_carriers": [events_path],
            "bids": {
                "is_bids": False,
                "looks_like_bids": False,
                "events_files": [events_path],
            },
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "events.tsv",
                    "format": "BIDS events",
                    "bids_event_columns": ["onset", "duration", "trial_type"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "trial",
                },
            ],
        },
        validation_decision=_validation_decision("safe"),
    )
    dialog.resize(1040, 820)
    dialog.show()
    qtbot.wait(0)

    _show_step(dialog, "Choose EEG Data")
    choose_text = _visible_step_text(dialog, "Choose EEG Data")
    assert "BIDS folder import" not in choose_text

    _show_step(dialog, "Load Labels")
    load_text = _visible_step_text(dialog, "Load Labels")
    assert "Label files" in load_text
    assert "BIDS events.tsv" not in load_text
    assert dialog.add_label_file_btn.isVisibleTo(dialog)
    assert dialog.add_label_folder_btn.isVisibleTo(dialog)
    assert dialog.skip_labels_btn.isVisibleTo(dialog)

    _show_step(dialog, "Match Labels")
    qtbot.wait(0)
    assert not hasattr(dialog, "bids_event_review_card")
    assert dialog.pairing_card.isVisibleTo(dialog)
    assert dialog.placement_card.isVisibleTo(dialog)
    assert dialog.label_source_mode_combo.currentText() == "Loaded label files"


def test_bids_preset_uses_compact_actionable_first_layer(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": ["/tmp/source/sub-01_task-mi_run-01_raw.fif"],
            "label_carriers": [events_path],
            "bids": {
                "is_bids": True,
                "subjects": ["01"],
                "tasks": ["mi"],
                "runs": ["01"],
                "events_files": [events_path],
                "has_participants_tsv": False,
            },
        },
        preview={
            "summary": "Found 1 EEG file(s) and 1 label/event carrier(s).",
            "source_selection": "BIDS folder",
            "metadata_preview": [
                {
                    "file": "sub-01_task-mi_run-01_raw.fif",
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": "01", "decision": "safe"},
                }
            ],
            "label_carrier_preview": [
                {
                    "path": events_path,
                    "name": "sub-01_task-mi_run-01_events.tsv",
                    "format": "BIDS events",
                    "selected_target_file": (
                        "/tmp/source/sub-01_task-mi_run-01_raw.fif"
                    ),
                    "bids_event_columns": ["onset", "duration", "trial_type"],
                    "label_candidates": ["trial_type", "value"],
                    "anchor_candidates": ["onset"],
                    "duration_candidates": ["duration"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "trial",
                    "events_json_sidecar_present": False,
                    "value_decisions": {
                        "left": {
                            "decision": "unresolved",
                            "suggested_name": "left",
                        }
                    },
                    "warnings": ["events.json sidecar is missing."],
                },
            ],
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": "Confirm BIDS class names.",
                    "impact": "events.json was not found.",
                    "next_action": "Confirm class names in Match Labels.",
                }
            ],
        },
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 820)
    dialog.show()
    qtbot.wait(0)

    _show_step(dialog, "Choose EEG Data")
    choose_text = _visible_step_text(dialog, "Choose EEG Data")
    assert "BIDS folder import" in choose_text
    assert "1 subject" in choose_text
    assert "1 task" in choose_text
    assert "1 events.tsv file" in choose_text
    assert "Not a full BIDS validator" not in choose_text
    assert "Boundary" not in choose_text

    _show_step(dialog, "Load Labels")
    load_text = _visible_step_text(dialog, "Load Labels")
    assert "BIDS events.tsv" in load_text
    assert dialog.label_detection_label.isHidden()
    assert "Paired with sub-01_task-mi_run-01_raw.fif" in load_text
    assert "Detected nearby" not in load_text
    assert "events.json" not in load_text
    assert dialog.skip_labels_btn.isVisibleTo(dialog)
    assert not dialog.add_label_file_btn.isVisibleTo(dialog)
    assert not dialog.add_label_folder_btn.isVisibleTo(dialog)

    _show_step(dialog, "Review Metadata")
    metadata_text = _visible_step_text(dialog, "Review Metadata")
    assert "Review subject, session, task, and run." not in metadata_text
    assert "BIDS metadata" not in metadata_text
    assert "participants.tsv" not in metadata_text
    assert "Metadata" in metadata_text
    assert dialog.smart_parse_btn.text() == "Adjust parsing"

    _show_step(dialog, "Match Labels")
    match_text = _visible_step_text(dialog, "Match Labels")
    assert not hasattr(dialog, "bids_event_review_card")
    assert "events.tsv columns" not in match_text
    assert "Choose which values are training classes" in match_text

    _show_step(dialog, "Review and Import")
    qtbot.wait(0)
    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Optional field missing: session" in review_text
    assert "BIDS events.tsv" in review_text
    assert "event value" in review_text
    placement = dialog._review_summary_value_labels["Label placement"].text()
    assert placement.count("events.json sidecar is missing.") == 1
    assert "Recipe" in review_text
    action_text = "\n".join(
        label.text()
        for label in dialog.review_actions_panel.findChildren(QLabel)
        if label.text().strip()
    )
    assert "Import review" in review_text
    assert "Review before import" not in review_text
    assert "Needs your decision" not in action_text
    assert "Confirm class names in Match Labels." not in action_text
    assert not any(
        button.text() == "Fix Match Labels"
        for button in dialog.review_actions_panel.findChildren(QPushButton)
    )


def test_shared_bids_events_display_both_reviewed_recordings(qtbot):
    from tests.integration.ui.data_import_wizard_harness import capture_teacher_ui

    eeg_files = [
        f"/tmp/source/sub-01_task-mi_run-{run}_eeg.vhdr" for run in ("01", "02")
    ]
    events = "/tmp/source/task-mi_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": eeg_files,
            "label_carriers": [events],
            "bids": {"is_bids": True, "events_files": [events]},
        },
        preview={
            "selected_eeg_files": eeg_files,
            "metadata_preview": [
                {
                    "file": Path(eeg).name,
                    "subject": {"value": "01", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": str(index), "decision": "safe"},
                }
                for index, eeg in enumerate(eeg_files, start=1)
            ],
            "label_carrier_preview": [
                {
                    "path": events,
                    "name": Path(events).name,
                    "format": "BIDS events",
                    "selected_target_files": eeg_files,
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "placement_method": "time_field",
                    "granularity": "trial",
                }
            ],
        },
        validation_decision=_validation_decision("safe"),
    )
    dialog.show()
    _show_step(dialog, "Load Labels")
    load_text = _visible_step_text(dialog, "Load Labels")
    assert "Pairing needs review" not in load_text
    for eeg in eeg_files:
        assert Path(eeg).name in load_text
    capture_teacher_ui(dialog, "bids-shared-events-load-labels.png")
    _show_step(dialog, "Review and Import")
    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Seconds from EEG start" in review_text
    assert "need label" not in review_text
    assert dialog.apply_button.isEnabled()
    capture_teacher_ui(dialog, "bids-shared-events-review.png")


def test_bids_review_blocks_when_one_selected_run_has_no_events_tsv(qtbot):
    eeg_1 = "/tmp/source/sub-01_task-mi_run-01_raw.fif"
    eeg_2 = "/tmp/source/sub-01_task-mi_run-02_raw.fif"
    events_1 = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    blocker = (
        "Label carrier pairing is incomplete: 1/2 selected EEG files are paired; "
        "unpaired EEG files: sub-01_task-mi_run-02_raw.fif."
    )
    action_item = {
        "target_step": "Match Labels",
        "issue": blocker,
        "impact": "Every selected EEG file needs a label carrier.",
        "next_action": "Go to Label Alignment.",
        "severity": "blocked",
    }
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "eeg_files": [eeg_1, eeg_2],
            "label_carriers": [events_1],
            "bids": {"is_bids": True, "events_files": [events_1]},
        },
        preview={
            "summary": "Found 2 EEG file(s) and 1 label/event carrier(s).",
            "source_selection": "BIDS folder",
            "selected_eeg_files": [eeg_1, eeg_2],
            "metadata_preview": [
                {
                    "file": eeg.rsplit("/", 1)[-1],
                    "subject": {"value": "01", "decision": "safe"},
                    "session": {"value": "", "decision": "safe"},
                    "task": {"value": "mi", "decision": "safe"},
                    "run": {"value": run, "decision": "safe"},
                }
                for eeg, run in ((eeg_1, "01"), (eeg_2, "02"))
            ],
            "label_carrier_preview": [
                {
                    "path": events_1,
                    "name": "sub-01_task-mi_run-01_events.tsv",
                    "format": "BIDS events",
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "selected_duration_field": "duration",
                    "time_model": "seconds",
                    "placement_method": "interval",
                    "granularity": "trial",
                }
            ],
            "blocked_reasons": [blocker],
            "action_items": [action_item],
        },
        validation_decision={
            "decision": "blocked",
            "blocked_reasons": [blocker],
            "action_items": [action_item],
        },
    )
    dialog.show()
    _show_step(dialog, "Review and Import")
    qtbot.wait(0)

    review_text = _visible_step_text(dialog, "Review and Import")
    assert "1/2 EEG files paired" in review_text
    assert "1 need label" in review_text
    assert "Needs review" in review_text
    assert not dialog.apply_button.isEnabled()

    metadata_item = dialog.file_tree.topLevelItem(0)
    metadata_item.setText(3, "updated-task")
    dialog._sync_apply_state()

    assert not dialog.apply_button.isEnabled()


def test_data_interpretation_preview_dialog_class_map_editor_has_bci_suggestions(
    qtbot,
):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={"class_map": {"769": "left", "770": "right"}},
        validation_decision={"decision": "needs_confirmation"},
    )

    selector = _visible_class_editors(dialog)["769"]
    assert selector.isEditable()
    assert [selector.itemText(index) for index in range(selector.count())][:6] == [
        "Left",
        "Left hand",
        "Right hand",
        "Feet",
        "Tongue",
        "Rest",
    ]

    selector.setCurrentText("Feet")

    assert dialog.get_result()["choices"]["class_map"] == {
        "769": "feet",
        "770": "right",
    }


def test_data_interpretation_preview_dialog_class_map_preserves_custom_label(
    qtbot,
):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={"class_map": {"custom": "custom"}},
        validation_decision={"decision": "needs_confirmation"},
    )

    selector = _visible_class_editors(dialog)["custom"]

    selector.setCurrentText("MI_A")

    assert dialog.get_result()["choices"]["class_map"] == {
        "custom": "MI A",
    }


def test_data_interpretation_preview_dialog_keeps_unchanged_sidecar_class_label(
    qtbot,
):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={"class_map": {"left": "Left hand", "right": "Right hand"}},
        validation_decision={"decision": "needs_confirmation"},
    )

    assert dialog.get_result()["choices"] == {}


def test_data_interpretation_preview_dialog_event_rows_fit_after_class_map_preview(
    qtbot,
):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={"class_map": {"left": "left", "right": "right"}},
        validation_decision={"decision": "needs_confirmation"},
    )
    dialog.resize(1040, 760)
    dialog.show()
    qtbot.wait(0)
    _show_step(dialog, "Match Labels")
    qtbot.wait(0)
    editors = _visible_class_editors(dialog)
    assert list(editors) == ["left", "right"]
    table = editors["left"].parentWidget()
    for editor in editors.values():
        assert editor.isVisibleTo(dialog)
        assert table.rect().contains(editor.geometry())


def test_data_interpretation_preview_dialog_returns_event_role_review(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "event_roles": {
                "cue": "class label candidate",
                "onset": "time anchor",
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    for index in range(dialog.event_tree.topLevelItemCount()):
        item = dialog.event_tree.topLevelItem(index)
        if item is not None and item.text(0) == "Cue":
            role_selector = dialog.event_tree.itemWidget(item, 2)
            assert isinstance(role_selector, QComboBox)
            assert not (item.flags() & Qt.ItemFlag.ItemIsEditable)
            assert role_selector.currentData() == "class label candidate"
            role_selector.setCurrentText("Class cue")

    result = dialog.get_result()

    assert result["choices"]["event_roles"] == {
        "cue": "class cue",
        "onset": "time anchor",
    }


def test_data_interpretation_preview_dialog_humanizes_event_role_names(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result={"source_path": "/tmp/source"},
        preview={
            "event_roles": {
                "label_carrier": "external label or event source",
                "trial_type": "class cue",
            },
        },
        validation_decision={"decision": "needs_confirmation"},
    )

    visible_names = []
    for index in range(dialog.event_tree.topLevelItemCount()):
        item = dialog.event_tree.topLevelItem(index)
        if item is not None:
            visible_names.append(item.text(0))

    assert "External label source" in visible_names
    assert "Trial type" in visible_names
    assert "label_carrier" not in visible_names

    for index in range(dialog.event_tree.topLevelItemCount()):
        item = dialog.event_tree.topLevelItem(index)
        if item is not None and item.text(0) == "External label source":
            selector = dialog.event_tree.itemWidget(item, 2)
            assert isinstance(selector, QComboBox)
            selector.setCurrentText("Ignored")

    result = dialog.get_result()

    assert result["choices"]["event_roles"] == {
        "label_carrier": "ignored",
        "trial_type": "class cue",
    }


def _tree_text(tree) -> str:
    values: list[str] = []
    for row in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(row)
        if item is None:
            continue
        for column in range(tree.columnCount()):
            text = item.text(column).strip()
            if text:
                values.append(text)
    return "\n".join(values)
