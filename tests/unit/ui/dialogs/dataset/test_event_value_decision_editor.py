"""Product behavior for external label/event value decisions."""

from __future__ import annotations

import pytest
from PyQt6.QtWidgets import QComboBox, QFrame, QLabel, QLineEdit, QScrollArea

from XBrainLab.ui.dialogs.dataset.event_value_decision_editor import (
    EventValueDecisionEditor,
)
from XBrainLab.ui.dialogs.dataset.label_placement_draft import reviewed_placements
from XBrainLab.ui.dialogs.dataset.wizard_state import LabelSourceState


def _unresolved(value: str, *, count: int = 1) -> dict[str, object]:
    return {
        "role": "unknown",
        "keep_event": None,
        "use_as_class": None,
        "suggested_name": value.replace("_", " ").title(),
        "decision": "unresolved",
        "decision_source": "unresolved",
        "provenance": "observed:BIDS events:trial_type",
        "count": count,
    }


def _carrier(path: str, decisions: dict[str, dict[str, object]]) -> dict[str, object]:
    return {
        "path": path,
        "name": path.rsplit("/", 1)[-1],
        "format": "BIDS events",
        "selected_label_field": "trial_type",
        "value_decisions": decisions,
    }


def _editor(qtbot, *values, count=1):
    path = "/data/run-01_events.tsv"
    decisions = {value: _unresolved(value, count=count) for value in values}
    editor = EventValueDecisionEditor([_carrier(path, decisions)])
    qtbot.addWidget(editor)
    return editor


@pytest.mark.parametrize(
    ("value", "role", "suggestion", "label"),
    [
        ("left_hand", "stimulus", "Left Hand", "Left hand"),
        ("button_press", "response", "Button Press", None),
    ],
)
def test_reviewed_values_preserve_events_and_only_serialize_training_classes(
    qtbot, value, role, suggestion, label
):
    editor = _editor(qtbot, value)
    assert editor.has_rows()
    assert not editor.is_complete()
    assert editor.unresolved_values() == [value]
    expected = {
        "role": role,
        "keep_event": True,
        "use_as_class": bool(label),
        "suggested_name": suggestion,
        "decision_source": "user_choice",
        "provenance": "ui_event_value_editor",
    }
    if label:
        editor.set_value_decision(value, role=role, use="class", class_name=label)
        expected["class_name"] = label
    else:
        editor.set_value_decision(value, role=role, use="ignore")
    assert editor.is_complete()
    assert not editor.unresolved_values()
    assert editor.changed_decisions_by_carrier() == {
        "/data/run-01_events.tsv": {value: expected}
    }


def test_use_as_only_offers_training_class_and_do_not_use(qtbot) -> None:
    editor = _editor(qtbot, "left")

    use_selector = editor.findChildren(QComboBox, "EventValueUseSelector")[0]

    assert [
        (use_selector.itemText(index), use_selector.itemData(index))
        for index in range(use_selector.count())
    ] == [
        ("Choose use", ""),
        ("Training class", "class"),
        ("Do not use", "ignore"),
    ]


def test_class_name_editor_hides_without_retaining_space_and_restores_text(
    qtbot,
) -> None:
    editor = _editor(qtbot, "left")
    editor.show()
    class_editor = editor.findChildren(QLineEdit, "EventValueClassNameEditor")[0]

    assert class_editor.isHidden()
    assert class_editor.sizePolicy().retainSizeWhenHidden() is False

    editor.set_value_decision(
        "left",
        role="stimulus",
        use="class",
        class_name="Left hand",
    )

    assert class_editor.isHidden() is False
    assert class_editor.text() == "Left hand"

    editor.set_value_decision("left", role="stimulus", use="ignore")

    assert class_editor.isHidden()
    assert (
        "class_name"
        not in editor.changed_decisions_by_carrier()["/data/run-01_events.tsv"]["left"]
    )

    editor.set_value_decision("left", role="stimulus", use="class")

    assert class_editor.isHidden() is False
    assert class_editor.text() == "Left hand"


def test_legacy_discarded_event_is_displayed_without_being_rewritten(qtbot) -> None:
    legacy_decision = {
        "role": "artifact",
        "keep_event": False,
        "use_as_class": False,
        "suggested_name": "Noise",
        "decision": "resolved",
        "decision_source": "user_choice",
        "count": 2,
    }
    editor = EventValueDecisionEditor(
        [_carrier("/data/run-01_events.tsv", {"noise": legacy_decision})]
    )
    qtbot.addWidget(editor)

    use_selector = editor.findChildren(QComboBox, "EventValueUseSelector")[0]
    class_editor = editor.findChildren(QLineEdit, "EventValueClassNameEditor")[0]

    assert use_selector.currentText() == "Do not use"
    assert class_editor.isHidden()
    assert editor.changed_decisions_by_carrier() == {}


def test_editor_round_trips_boundary_and_system_as_distinct_roles(qtbot) -> None:
    editor = _editor(qtbot, "boundary", "start_experiment")
    role_selector = editor.findChildren(QComboBox, "EventValueRoleSelector")[0]
    role_choices = {
        role_selector.itemText(index): role_selector.itemData(index)
        for index in range(role_selector.count())
    }
    assert role_choices["Boundary"] == "boundary"
    assert role_choices["System"] == "system"
    assert role_choices["Stimulus"] == "stimulus"

    editor.set_value_decision("boundary", role="boundary", use="ignore")
    editor.set_value_decision("start_experiment", role="system", use="ignore")

    decisions = editor.changed_decisions_by_carrier()["/data/run-01_events.tsv"]
    assert decisions["boundary"]["role"] == "boundary"
    assert decisions["start_experiment"]["role"] == "system"
    assert editor.is_complete()


def test_class_editor_returns_to_the_start_after_editing_finishes(qtbot) -> None:
    editor = _editor(qtbot, "ignore")
    editor.show()
    class_editor = editor.findChildren(QLineEdit, "EventValueClassNameEditor")[0]
    assert class_editor.cursorPosition() == 0
    editor.set_value_decision(
        "ignore",
        role="system",
        use="class",
        class_name="Ignore - not a real event",
    )
    assert class_editor.cursorPosition() == 0
    assert class_editor.toolTip() == "Ignore - not a real event"
    class_editor.setCursorPosition(len(class_editor.text()))

    class_editor.editingFinished.emit()

    assert class_editor.cursorPosition() == 0


def test_editor_groups_identical_values_across_files_and_preserves_output(
    qtbot,
) -> None:
    editor = EventValueDecisionEditor(
        [
            _carrier("/data/run-01_events.tsv", {"left": _unresolved("left", count=3)}),
            _carrier("/data/run-02_events.tsv", {"left": _unresolved("left", count=4)}),
        ]
    )
    qtbot.addWidget(editor)

    assert editor.row_count() == 1
    coverage = editor.findChild(QLabel, "DataImportValueDecisionCoverage")
    assert coverage.toolTip() == "7 occurrences · 2/2 files"
    assert [
        label.text()
        for label in editor.findChildren(QLabel, "DataImportValueDecisionValue")
    ] == ["left"]
    assert not any(
        label.property("eventValueSource") is True
        for label in editor.findChildren(QLabel)
    )

    editor.set_value_decision(
        "left",
        role="stimulus",
        use="class",
        class_name="Left hand",
    )

    decisions = editor.changed_decisions_by_carrier()
    assert set(decisions) == {
        "/data/run-01_events.tsv",
        "/data/run-02_events.tsv",
    }
    assert (
        decisions["/data/run-01_events.tsv"]["left"]
        == decisions["/data/run-02_events.tsv"]["left"]
    )


def test_restored_decision_does_not_rewrite_other_files_in_a_shared_row(qtbot):
    first = "/run-01/events.tsv"
    other = "/run-02/events.tsv"
    decision = {
        "suggested_name": "Noise",
        "decision": "resolved",
        "role": "artifact",
        "keep_event": True,
        "use_as_class": False,
    }
    carriers = [
        _carrier(first, {"noise": _unresolved("noise")}),
        _carrier(other, {"noise": {**decision, "keep_event": False}}),
    ]
    sources = LabelSourceState.from_review({}, {"label_carrier_preview": carriers}, {})
    saved = {
        first: {
            "value_decisions": {"noise": {**decision, "decision_source": "user_choice"}}
        }
    }
    drafts = reviewed_placements(sources, {}, saved, {}, {})
    editor = EventValueDecisionEditor([draft.reviewed for draft in drafts.values()])
    qtbot.addWidget(editor)

    assert editor.row_count() == 1
    restored = editor.changed_decisions_by_carrier()
    assert set(restored) == {first}
    assert restored[first]["noise"]["keep_event"] is True

    # An explicit edit of the shared row still applies to both recordings.
    editor.set_value_decision("noise", role="response", use="ignore")
    edited = editor.changed_decisions_by_carrier()
    assert (
        edited[first]["noise"]["role"] == edited[other]["noise"]["role"] == "response"
    )


def test_editor_keeps_conflicting_existing_decisions_separate(qtbot) -> None:
    class_decision = {
        "role": "stimulus",
        "keep_event": True,
        "use_as_class": True,
        "class_name": "Left hand",
        "suggested_name": "Left hand",
        "decision": "resolved",
        "count": 3,
    }
    response_decision = {
        "role": "response",
        "keep_event": True,
        "use_as_class": False,
        "suggested_name": "Left hand",
        "decision": "resolved",
        "count": 2,
    }
    editor = EventValueDecisionEditor(
        [
            _carrier("/data/run-01_events.tsv", {"left": class_decision}),
            _carrier("/data/run-02_events.tsv", {"left": response_decision}),
            _carrier("/data/run-03_events.tsv", {"left": class_decision}),
        ]
    )
    qtbot.addWidget(editor)

    assert editor.row_count() == 2
    assert len(editor.findChildren(QComboBox, "EventValueRoleSelector")) == 2
    value_labels = editor.findChildren(QLabel, "DataImportValueDecisionValue")
    assert [label.text() for label in value_labels] == ["left", "left"]
    source_labels = [
        label
        for label in editor.findChildren(QLabel)
        if label.property("eventValueSource") is True
    ]
    source_texts = [label.text() for label in source_labels]
    assert len(set(source_texts)) == 2
    assert any("run-01_events.tsv" in text for text in source_texts)
    assert any("run-02_events.tsv" in text for text in source_texts)
    assert all(label.toolTip().startswith("Observed in:") for label in value_labels)


def test_editor_uses_editable_controls_without_nested_scroll(qtbot) -> None:
    editor = _editor(qtbot, "left")

    assert editor.findChildren(QComboBox, "EventValueRoleSelector")
    assert editor.findChildren(QComboBox, "EventValueUseSelector")
    assert editor.findChildren(QLineEdit, "EventValueClassNameEditor")
    assert editor.findChildren(QComboBox)
    assert editor.findChildren(QLineEdit)
    assert editor.findChildren(QScrollArea) == []


def test_editor_hides_internal_role_and_evidence_until_advanced(qtbot) -> None:
    editor = _editor(qtbot, "left")
    editor.show()
    qtbot.wait(0)

    visible_headers = {
        label.text()
        for label in editor.findChildren(QLabel, "DataImportPairingHeaderLabel")
        if not label.isHidden()
    }
    role_selector = editor.findChildren(QComboBox, "EventValueRoleSelector")[0]
    assert visible_headers == {
        "Label value",
        "Use as",
        "Class name",
        "Occurrences",
    }
    assert not role_selector.isVisibleTo(editor)
    assert "Role" not in visible_headers
    assert "Evidence" not in visible_headers

    editor.set_advanced_visible(True)

    visible_headers = {
        label.text()
        for label in editor.findChildren(QLabel, "DataImportPairingHeaderLabel")
        if not label.isHidden()
    }
    assert not role_selector.isHidden()
    assert "Event role" in visible_headers
    assert "Source evidence" in visible_headers


def test_editor_fits_a_narrow_wizard_viewport_without_horizontal_clipping(
    qtbot,
) -> None:
    values = (
        "ignore",
        "noise_with_reponse",
        "oddball_with_reponse",
        "response",
        "standard_with_reponse",
    )
    editor = _editor(qtbot, *values, count=100)
    editor.show()
    editor.adjustSize()
    editor.resize(650, editor.height())
    qtbot.wait(10)

    table = editor.findChild(QFrame, "DataImportValueDecisionTable")
    assert table is not None
    role_selector = editor.findChildren(QComboBox, "EventValueRoleSelector")[0]
    use_selector = editor.findChildren(QComboBox, "EventValueUseSelector")[0]
    class_name_editor = editor.findChildren(QLineEdit, "EventValueClassNameEditor")[0]
    assert (
        role_selector.minimumWidth()
        + use_selector.minimumWidth()
        + class_name_editor.minimumWidth()
        <= 325
    )
    assert editor.minimumSizeHint().width() <= 650
    assert editor.width() == 650
    assert all(
        control.geometry().right() <= table.contentsRect().right()
        for control in (
            *editor.findChildren(QComboBox),
            *editor.findChildren(QLineEdit),
        )
    )
    value_labels = editor.findChildren(QLabel, "DataImportValueDecisionValue")
    assert all(
        label.fontMetrics().horizontalAdvance(label.text())
        <= label.contentsRect().width()
        for label in value_labels
    )
    assert {label.accessibleName() for label in value_labels} == set(values)
    assert all("Value:" in label.toolTip() for label in value_labels)
    assert all(
        label.fontMetrics().horizontalAdvance(label.text()) <= label.width()
        for label in editor.findChildren(QLabel, "DataImportValueDecisionCoverage")
    )
