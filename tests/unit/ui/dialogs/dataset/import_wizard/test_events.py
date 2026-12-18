"""Embedded event selection and class mapping in Match Labels."""

from pathlib import Path

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QLabel,
    QWidget,
)

from tests.interpretation_choices import embedded_run_choices
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)

from .controls import (
    _click_button,
    _embedded_choices,
    _event,
    _external_labels_dialog,
    _gdf_scan,
    _label_text,
    _make_dialog,
    _mat_trials,
    _metadata,
    _metadata_row,
    _pending_preview_dialog,
    _review_action,
    _show_step,
    _show_wizard,
    _single_issue,
    _source_scan,
    _validation_decision,
    _visible_class_editors,
    _visible_step_text,
)


def test_match_labels_internal_source_hides_loaded_label_setup(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "event_roles": {"internal_events": "class cue"},
            "class_map": {"769": "left", "770": "right"},
        },
        decision="needs_confirmation",
    )
    _show_wizard(qtbot, dialog)
    _show_step(dialog, "Match Labels", qtbot)

    assert dialog.match.label_source_mode_combo.currentData() == "internal_events"
    assert dialog.match.label_source_mode_combo.width() == 225
    assert dialog.match.label_source_mode_combo.maximumWidth() == 225
    text = _visible_step_text(dialog, "Match Labels")
    assert "Use labels from" not in text
    assert "Source" in text
    assert "Use events inside the EEG files" not in text
    assert not dialog.match.internal_event_card.isVisible()
    assert dialog.match.internal.event_group.isVisible()
    assert dialog.match.internal.event_group.title() == ""
    event_group_text = _label_text(dialog.match.internal.event_group)
    assert "Labels inside EEG files" in event_group_text
    assert not dialog.match.pairing_card.isVisible()
    assert not dialog.match.label_values_card.isVisible()
    assert not dialog.match.placement.placement_card.isVisible()
    assert dialog.get_result()["choices"]["label_carrier"] == "embedded_events"


def test_match_labels_internal_source_does_not_return_label_file_choices(qtbot):
    dialog = _external_labels_dialog(
        qtbot,
        _mat_trials(
            "/tmp/labels/A01T.mat",
            label_candidates=["classlabel"],
            anchor_candidates=["trial order"],
            placement_method="eeg_event",
            role="class cue labels",
        ),
        event_roles={"internal_events": "event role candidates"},
    )
    _show_step(dialog, "Match Labels")

    internal_index = dialog.match.label_source_mode_combo.findData("internal_events")
    dialog.match.label_source_mode_combo.setCurrentIndex(internal_index)
    editor = dialog.match.internal.event_tree.itemWidget(
        dialog.match.internal.event_tree.topLevelItem(0), 2
    )
    assert isinstance(editor, QComboBox)
    dialog.match.label_source_mode_combo.activated.emit(internal_index)
    assert (
        dialog.match.internal.event_tree.itemWidget(
            dialog.match.internal.event_tree.topLevelItem(0), 2
        )
        is editor
    )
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
        decision="needs_confirmation",
    )
    _show_step(dialog, "Match Labels", show=True)
    dialog.match.label_source_mode_combo.setCurrentIndex(
        dialog.match.label_source_mode_combo.findData("internal_events")
    )
    assert dialog.next_button.isEnabled() is (not preview_loaded)
    assert (dialog.next_button.text() == "Refresh label preview") is (
        not preview_loaded
    )
    assert not _visible_class_editors(dialog)
    if not preview_loaded:
        # Switching back before submitting must not retain an internal refresh action.
        dialog.match.label_source_mode_combo.setCurrentIndex(
            dialog.match.label_source_mode_combo.findData("loaded_label_files")
        )
        assert dialog.next_button.text() != "Refresh label preview"
        dialog.match.label_source_mode_combo.setCurrentIndex(
            dialog.match.label_source_mode_combo.findData("internal_events")
        )
        dialog.next_button.click()
        assert dialog.get_result()["resume_step"] == "Match Labels"
        assert dialog.get_result()["choices"]["label_carrier"] == "embedded_events"
        assert "internal_event_selection" not in dialog.get_result()["choices"]


def _external_class_map(qtbot, codes):
    return _external_labels_dialog(
        qtbot,
        {
            "path": "/tmp/labels/A01T.mat",
            "name": "A01T.mat",
            "format": "MAT",
            "selected_label_field": "classlabel",
            "selected_anchor": "trial order",
        },
        class_map={code: code for code in codes},
        class_map_source="label_carriers",
        event_roles={"internal_events": "event role candidates"},
    )


def test_match_labels_internal_source_hides_label_file_class_map(qtbot):
    dialog = _external_class_map(qtbot, ["1", "2", "3", "4"])
    _show_step(dialog, "Match Labels")

    assert list(_visible_class_editors(dialog)) == ["1", "2", "3", "4"]

    internal_index = dialog.match.label_source_mode_combo.findData("internal_events")
    dialog.match.label_source_mode_combo.setCurrentIndex(internal_index)
    dialog.match.label_source_mode_combo.activated.emit(internal_index)
    result = dialog.get_result()

    assert not _visible_class_editors(dialog)
    assert "class_map" not in result["choices"]
    assert result["choices"]["label_carrier"] == "embedded_events"
    assert dialog.match.internal.event_tree.findItems(
        "Internal EEG events", Qt.MatchFlag.MatchExactly
    )


def test_match_labels_can_toggle_source_after_class_map_widget_rebuild(qtbot):
    dialog = _external_class_map(qtbot, ["1", "2"])
    _show_step(dialog, "Match Labels", qtbot, show=True)

    selector = dialog.match.label_source_mode_combo
    for mode in ("internal_events", "loaded_label_files", "internal_events"):
        selector.setCurrentIndex(selector.findData(mode))
        qtbot.wait(0)

    assert not _visible_class_editors(dialog)
    assert "class_map" not in dialog.get_result()["choices"]


def test_match_labels_internal_source_uses_task_panel_for_suggested_events(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf", "/tmp/source/A03T.gdf"]
        ),
        preview={
            "internal_event_preview": {
                "pattern_status": "Shared event pattern detected",
                "names_reliable": False,
                "candidate_label_events": [
                    _event(
                        "769",
                        288,
                        code="1",
                        use_as="Class label",
                        coverage="3/3 files",
                        evidence="Repeats once per trial",
                    ),
                    _event(
                        "770",
                        288,
                        code="2",
                        use_as="Class label",
                        coverage="3/3 files",
                        evidence="Repeats once per trial",
                    ),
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
        decision="needs_confirmation",
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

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
    assert dialog.match.internal.event_group.title() == ""
    assert dialog.match.internal.event_group.maximumHeight() > 1000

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


def test_overlapping_event_codes_keep_table_order_and_training_priority(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "internal_event_preview": {
                "candidate_events": [_event(code, 1) for code in ("T", "10", "2")],
                "excluded_events": [_event(code, 1) for code in ("9", "2", "3", "9")],
            }
        },
        decision="needs_confirmation",
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)
    assert list(_visible_class_editors(dialog)) == ["2", "10", "T"]
    selection = dialog.get_result()["choices"]["internal_event_selection"]
    assert selection["label_event_codes"] == ["2", "10", "T"]
    assert selection["not_label_event_codes"] == ["3", "9"]


def _left_right_events():
    return {
        "candidate_label_events": [_event("769", 72), _event("770", 72)],
        "not_used_events": [_event("768", 72)],
    }


def test_match_labels_internal_source_requires_complete_named_selection(qtbot):
    """An embedded-event draft cannot bypass review on a partial local choice."""
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "metadata_preview": [
                _metadata("A01T.gdf", subject=("", "needs_confirmation"))
            ],
            "internal_event_preview": _left_right_events(),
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
    _show_step(dialog, "Match Labels", qtbot, show=True)
    dialog._step_titles[dialog.step_stack.currentIndex()] = "Assign classes"

    assert dialog.match.needs_review() is True
    assert dialog.get_result()["confirmed"] is False
    assert not dialog.next_button.isEnabled()

    first_selector = _visible_class_editors(dialog)["769"]
    first_selector.setCurrentText("Left hand")
    metadata_item = _metadata_row(dialog)
    metadata_item.setText(1, "01")
    qtbot.wait(0)

    assert dialog.match.needs_review() is True
    assert dialog.get_result()["confirmed"] is False
    assert not dialog.next_button.isEnabled()

    second_selector = _visible_class_editors(dialog)["770"]
    second_selector.setCurrentText("Right hand")
    qtbot.wait(0)

    assert dialog.match.needs_review() is False
    assert dialog.next_button.isEnabled()
    with qtbot.waitSignal(dialog.accepted):
        dialog.next_button.click()
    assert dialog.get_result()["resume_step"] == "Review and Import"


def _embedded_event_dialog(qtbot, *, mapped=True):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "class_map": {"769": "left", "770": "right"} if mapped else {},
            "class_map_source": "internal_events",
            "metadata_preview": [_metadata("A01T.gdf", subject="01")],
            "internal_event_preview": _left_right_events(),
        },
        validation_decision=_single_issue(
            "needs_confirmation",
            "Match Labels",
            "Confirm which EEG events become training labels.",
        ),
        choices=_embedded_choices(),
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

    assert dialog.next_button.isEnabled()
    return dialog


def test_closing_wizard_after_event_edit_cancels_pending_layout(qtbot):
    """The owner may delete the wizard before the next Qt layout pass."""
    dialog = DataInterpretationPreviewDialog(
        scan_result=_gdf_scan(),
        preview={"internal_event_preview": _left_right_events()},
        validation_decision={"decision": "safe"},
        initial_step="Match Labels",
    )
    dialog.show()
    qtbot.wait(0)
    _click_button(dialog, "Exclude from training", event_code="769")
    assert list(_visible_class_editors(dialog)) == ["770"]

    dialog.reject()
    dialog.deleteLater()
    QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    assert sip.isdeleted(dialog)
    with qtbot.captureExceptions() as errors:
        QCoreApplication.processEvents()
    assert not errors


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
        decision="needs_confirmation",
    )
    _show_step(dialog, "Match Labels", show=True)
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
    group = dialog.match.internal.event_group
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
    combo = dialog.match.label_source_mode_combo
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
    staged_choices = embedded_run_choices(Path(source).name, class_map)
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([source], source=source),
        preview={
            "metadata_preview": [
                _metadata(
                    Path(source).name,
                    subject="S008",
                    task="motor imagery",
                    run="04",
                )
            ],
            "internal_event_preview": {
                "pattern_status": "Run-dependent event names need review",
                "names_reliable": False,
                "candidate_label_events": [],
                "not_used_events": [
                    _event("T0", 15),
                    _event("T1", 7),
                    _event("T2", 8),
                ],
            },
        },
        validation_decision=_single_issue(
            "blocked", "Match Labels", "Confirm run-dependent T1/T2 event mapping."
        ),
        initial_step="Review and Import",
        choices=staged_choices,
    )
    _show_wizard(qtbot, dialog)

    assert dialog.step_stack.currentIndex() == dialog._step_titles.index(
        "Review and Import"
    )
    action_text = _label_text(dialog.review.review_actions_panel)
    assert "Cannot import yet" not in action_text
    assert not dialog.review.review_actions_panel.isVisibleTo(dialog)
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


def test_match_labels_internal_source_moves_events_between_sections(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(["/tmp/source/A01T.gdf", "/tmp/source/A02T.gdf"]),
        preview={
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
        decision="needs_confirmation",
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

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
            "class_map": {"770": "right", "769": "left", "771": "feet"},
        },
        decision="needs_confirmation",
    )

    assert list(_visible_class_editors(dialog)) == ["769", "770", "771"]


def test_data_interpretation_preview_dialog_class_map_editor_has_bci_suggestions(
    qtbot,
):
    dialog = _pending_preview_dialog(qtbot, class_map={"769": "left", "770": "right"})

    selector = _visible_class_editors(dialog)["769"]
    assert selector.isEditable()
    suggestions = [selector.itemText(index) for index in range(selector.count())]
    assert {"Ignored", "Artifact"}.isdisjoint(suggestions)
    assert suggestions[:6] == [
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
    dialog = _pending_preview_dialog(qtbot, class_map={"custom": "custom"})

    selector = _visible_class_editors(dialog)["custom"]

    selector.setCurrentText("MI_A")

    assert dialog.get_result()["choices"]["class_map"] == {
        "custom": "MI A",
    }


def test_data_interpretation_preview_dialog_keeps_unchanged_sidecar_class_label(
    qtbot,
):
    dialog = _pending_preview_dialog(
        qtbot, class_map={"left": "Left hand", "right": "Right hand"}
    )

    assert dialog.get_result()["choices"] == {}


def test_data_interpretation_preview_dialog_event_rows_fit_after_class_map_preview(
    qtbot,
):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={"class_map": {"left": "left", "right": "right"}},
        decision="needs_confirmation",
    )
    _show_wizard(qtbot, dialog)
    _show_step(dialog, "Match Labels", qtbot)
    editors = _visible_class_editors(dialog)
    assert list(editors) == ["left", "right"]
    table = editors["left"].parentWidget()
    for editor in editors.values():
        assert editor.isVisibleTo(dialog)
        assert table.rect().contains(editor.geometry())


def test_data_interpretation_preview_dialog_returns_event_role_review(qtbot):
    dialog = _pending_preview_dialog(
        qtbot,
        event_roles={
            "cue": "class label candidate",
            "onset": "time anchor",
        },
    )

    tree = dialog.match.internal.event_tree
    [item] = tree.findItems("Cue", Qt.MatchFlag.MatchExactly)
    role_selector = tree.itemWidget(item, 2)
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
    dialog = _pending_preview_dialog(
        qtbot,
        event_roles={
            "label_carrier": "external label or event source",
            "trial_type": "class cue",
        },
    )

    tree = dialog.match.internal.event_tree
    [item] = tree.findItems("External label source", Qt.MatchFlag.MatchExactly)
    assert tree.findItems("Trial type", Qt.MatchFlag.MatchExactly)
    assert not tree.findItems("label_carrier", Qt.MatchFlag.MatchExactly)
    selector = tree.itemWidget(item, 2)
    assert isinstance(selector, QComboBox)
    selector.setCurrentText("Ignored")

    result = dialog.get_result()

    assert result["choices"]["event_roles"] == {
        "label_carrier": "ignored",
        "trial_type": "class cue",
    }
