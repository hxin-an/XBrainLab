"""Select how matched labels are placed in EEG recordings."""

import re

import pytest
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QLabel,
    QPushButton,
)

from XBrainLab.ui.dialogs.dataset.converted_label_table_dialog import (
    ConvertedLabelTableDialog,
)

from .controls import (
    _bids_events,
    _click_button,
    _event,
    _external_labels_dialog,
    _gdf_scan,
    _make_dialog,
    _mat_trials,
    _select_data,
    _show_step,
    _source_scan,
    _visible_step_text,
)

MAT_LABELS = "/tmp/labels/A01T.mat"
TIMED_LABELS = "/tmp/labels/sub-01_events.tsv"


def _classlabel_trials(**fields):
    return _mat_trials(
        MAT_LABELS,
        label_candidates=["classlabel"],
        anchor_candidates=["trial order"],
        role="external labels",
        **fields,
    )


def _timed_labels(
    rows, last_time, *, fields, anchors, placement_reviews=None, **details
):
    """A TSV with valid onset timing and the available alternative mappings."""
    carrier = {
        "path": TIMED_LABELS,
        "name": "sub-01_events.tsv",
        "format": "TSV",
        "target_file": "sub-01_task-mi_raw.fif",
        "label_candidates": fields,
        "anchor_candidates": anchors,
        "selected_label_field": "trial_type",
        "selected_anchor": "onset",
        "label_row_count": rows,
        "time_model": "seconds",
        "granularity": "event",
        "placement_method": "time_field",
        "role": "external labels",
        "placement_reviews": {
            "time_field": {
                "method": "time_field",
                "status": "ready",
                "time_field": "onset",
                "label_rows": rows,
                "numeric_rows": rows,
                "time_min": 0,
                "time_max": last_time,
                "time_model": "seconds",
                "summary": f"{rows}/{rows} numeric rows, range 0 to {last_time}.",
            },
            **(placement_reviews or {}),
        },
        **details,
    }
    return carrier


def test_match_labels_advanced_details_fit_at_752_and_explain_evidence(qtbot):
    dialog = _make_dialog(
        qtbot,
        _gdf_scan(),
        decision="needs_confirmation",
        internal_event_preview={
            "candidate_label_events": [
                _event("769", 48),
            ],
            "not_used_events": [
                _event("768", 48),
            ],
        },
    )
    dialog.resize(752, 720)
    _show_step(dialog, "Match Labels", qtbot, show=True)

    first_layer_text = _visible_step_text(dialog, "Match Labels")
    assert "Use as" in first_layer_text
    assert "Action" in first_layer_text
    assert (
        re.search(
            r"\b(?:role|evidence)\b",
            first_layer_text,
            re.IGNORECASE,
        )
        is None
    )
    assert dialog.match.match_advanced_toggle.isVisibleTo(dialog)
    assert (
        dialog.match.match_advanced_toggle.mapTo(
            dialog,
            dialog.match.match_advanced_toggle.rect().topRight(),
        ).x()
        <= dialog.contentsRect().right()
    )

    dialog.match.match_advanced_toggle.click()
    qtbot.wait(0)

    tables = [
        dialog.findChild(QFrame, "DataImportInternalLabelsTable"),
        dialog.findChild(QFrame, "DataImportInternalOtherEventsTable"),
    ]
    assert all(table is not None for table in tables)
    expected_headers = [
        [
            "Event",
            "Use as",
            "Occurrences",
            "Class name",
            "Action",
            "Source evidence",
        ],
        [
            "Event",
            "Use as",
            "Occurrences",
            "Action",
            "Source evidence",
        ],
    ]
    viewport = dialog.scroll_area.viewport()
    assert viewport is not None
    for table, headers in zip(tables, expected_headers, strict=True):
        assert table is not None
        visible_headers = [
            label.text()
            for label in table.findChildren(QLabel, "DataImportPairingHeaderLabel")
            if label.isVisibleTo(table)
        ]
        assert visible_headers == headers
        assert table.mapTo(viewport, table.rect().topLeft()).x() >= (
            viewport.contentsRect().left()
        )
        assert (
            table.mapTo(viewport, table.rect().topRight()).x()
            <= viewport.contentsRect().right()
        )

    other_table = tables[1]
    assert other_table is not None
    other_text = "\n".join(
        label.text()
        for label in other_table.findChildren(QLabel)
        if label.text().strip() and label.isVisibleTo(other_table)
    )
    assert "No source evidence was provided by the import preview." in other_text
    assert "Suggested by event pattern" not in other_text


def test_match_labels_preserves_placement_and_duration_for_epoch_handoff(qtbot):
    events_path = "/tmp/labels/sub-01_task-mi_events.tsv"
    dialog = _external_labels_dialog(
        qtbot,
        _bids_events(
            events_path,
            label_candidates=["trial_type", "value"],
            anchor_candidates=["onset"],
            duration_candidates=["duration", "end"],
            selected_duration_field="duration",
            granularity="event",
            placement_method="interval",
            role="external labels",
        ),
        recording="/tmp/source/sub-01_task-mi_raw.fif",
    )
    _show_step(dialog, "Match Labels")

    assert dialog.match.label_source_mode_combo.currentData() == "loaded_label_files"
    assert dialog.match.placement.placement_method_buttons["interval"].isChecked()
    assert dialog.match.placement.interval_duration_combo.currentData() == "duration"

    _select_data(dialog.match.placement.interval_duration_combo, "end")
    result = dialog.get_result()

    assert result["choices"]["label_carrier_choices"] == {
        events_path: {
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "placement_method": "interval",
            "duration_field": "end",
            "granularity": "event",
            "role": "external labels",
        }
    }
    assert "Label interval" in dialog.match.placement.placement_status_label.text()
    assert (
        "duration/end field End" in dialog.match.placement.placement_status_label.text()
    )


def test_match_labels_loaded_label_files_use_discussed_rule_wording(qtbot):
    dialog = _external_labels_dialog(qtbot, _classlabel_trials(target_file="A01T.gdf"))
    _show_step(dialog, "Match Labels", qtbot, show=True)

    visible_text = _visible_step_text(dialog, "Match Labels")

    assert "File pairing" in visible_text
    assert "Label values and placement" in visible_text
    assert "Read labels from" in visible_text
    assert "Place labels by" in visible_text
    assert "Target EEG events" in visible_text
    assert "Use as" in visible_text
    assert "Label field" not in visible_text
    assert "Align to" not in visible_text
    assert "Label unit" not in visible_text
    assert "<-" not in visible_text
    assert "Target event / time" not in visible_text
    assert "Placement method" not in visible_text


def _target_checkboxes(dialog):
    return {
        check.property("event_code"): check
        for check in dialog.findChildren(QCheckBox, "DataImportTargetEventCheckbox")
    }


@pytest.mark.parametrize(
    ("targets", "label_counts", "event_count"),
    [
        pytest.param(
            ["768"], {"1": 72, "2": 70, "3": 70, "4": 70}, 288, id="extra-trials"
        ),
        pytest.param(["769", "770"], {"1": 2, "2": 2}, 4, id="two-classes"),
    ],
)
def test_eeg_event_order_checks_coverage_and_returns_selected_targets(
    qtbot, targets, label_counts, event_count
):
    if targets == ["768"]:
        candidates = [_event("769", 72, use_as="Class label")]
        others = [
            _event(
                "768",
                288,
                use_as="Trial timing",
                reason="Count matches candidate label group",
            ),
            _event("1023", 6, use_as="Artifact"),
        ]
        initial = {}
    else:
        candidates = [
            _event(
                code, 2, use_as="Class label", evidence="Balanced candidate label event"
            )
            for code in ("769", "770")
        ]
        others = [_event("768", 4, use_as="Trial timing")]
        initial = {"selected_target_event_codes": []}
    rows = sum(label_counts.values())
    dialog = _external_labels_dialog(
        qtbot,
        _classlabel_trials(
            target_file="A01T.gdf",
            label_row_count=rows,
            label_value_counts=label_counts,
            placement_method="eeg_event",
            **initial,
        ),
        internal_event_preview={
            "candidate_label_events": candidates,
            "not_used_events": others,
        },
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

    assert dialog.match.placement.placement_method_buttons["eeg_event"].isChecked()
    checks = _target_checkboxes(dialog)
    assert "768" in checks
    assert set(targets) <= checks.keys()
    assert "checkmark.svg" in dialog.styleSheet()
    for code, check in checks.items():
        check.setChecked(code in targets)
    qtbot.wait(0)

    text = _visible_step_text(dialog, "Match Labels")
    assert "EEG event order" in text
    assert "Target EEG events" in text
    assert "Target" in text
    assert "Event" in text
    assert "Source evidence" not in text
    assert "Use" in text
    assert "768" in text
    assert f"{event_count} selected EEG events" in text
    assert f"{rows} label rows" in text
    if event_count > rows:
        assert "6 selected EEG events have no label" in text
        assert "Uncheck extra target events or choose another label field" in text
        assert "6 EEG events excluded" in text
    assert "Label file needs conversion" not in text
    assert text.count("Check:") == 1

    choices = dialog.get_result()["choices"]["label_carrier_choices"][MAT_LABELS]
    assert choices["anchor"] == targets[0]
    assert choices["target_event_codes"] == targets
    assert choices["placement_method"] == "eeg_event"


def test_match_labels_placement_methods_use_mode_specific_panels(qtbot):
    carrier = _timed_labels(
        rows=12,
        last_time=11,
        fields=["trial_type", "value"],
        anchors=["onset", "event_code"],
        time_field_candidates=["onset"],
        interval_start_candidates=["onset"],
        event_code_candidates=["event_code"],
        duration_candidates=["duration", "end"],
        selected_duration_field="duration",
        label_value_counts={"left": 6, "right": 6},
        time_label_preview=[
            {"time": "0", "label": "left"},
            {"time": "5.5", "label": "right"},
            {"time": "11", "label": "left"},
        ],
        placement_reviews={
            "interval": {
                "method": "interval",
                "status": "ready",
                "time_field": "onset",
                "duration_field": "duration",
                "summary": "12 interval rows using onset and duration.",
            },
            "event_code": {
                "method": "event_code",
                "status": "needs_review",
                "event_code_field": "event_code",
                "label_code_count": 2,
                "matched_code_count": 1,
                "matched_codes": ["11"],
                "missing_codes": ["13"],
                "code_mappings": [
                    {
                        "event_code": "11",
                        "label_values": ["left"],
                        "label_rows": 6,
                        "eeg_event_count": 6,
                        "status": "ready",
                        "review": "Ready.",
                    },
                    {
                        "event_code": "13",
                        "label_values": ["right"],
                        "label_rows": 6,
                        "eeg_event_count": None,
                        "status": "needs_review",
                        "review": "Not found in EEG events.",
                    },
                ],
                "unlabeled_eeg_events": [_event("768", 12, use_as="Trial timing")],
                "summary": "1/2 label event codes were found in EEG events.",
            },
        },
    )
    dialog = _external_labels_dialog(
        qtbot,
        carrier,
        recording="/tmp/source/sub-01_task-mi_raw.fif",
        internal_event_preview={
            "not_used_events": [_event("768", 12, use_as="Trial timing")]
        },
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

    expectations = {
        "eeg_event": ("Target EEG events", "Time column"),
        "time_field": ("Time column", "Target EEG events"),
        "interval": ("Start field", "Label event code field"),
        "event_code": ("Label event code field", "Start field"),
    }
    for method, (included, excluded) in expectations.items():
        dialog.match.placement.placement_method_buttons[method].click()
        qtbot.wait(0)
        visible_text = _visible_step_text(dialog, "Match Labels")
        assert dialog.match.placement.placement_method_buttons[method].isChecked()
        assert included in visible_text
        assert excluded not in visible_text
        assert "Align to" not in visible_text
        if method == "time_field":
            assert (
                "If rows simply follow EEG events, use EEG event order" in visible_text
            )
            assert "Time numbers mean" in visible_text
            time_model_values = [
                dialog.match.placement.rule_time_model_combo.itemData(index)
                for index in range(dialog.match.placement.rule_time_model_combo.count())
            ]
            assert "trial_order" not in time_model_values
            assert "Preview rows" in visible_text
            assert "Time in EEG" in visible_text
            assert "Label value" in visible_text
            assert "Showing first 3 rows from trial_type using onset" in visible_text
            assert [
                (time.text(), label.text())
                for time, label in dialog.match.placement.panels.time_rows[:2]
            ] == [("0", "left"), ("5.5", "right")]
            assert "Check" in visible_text
            assert "12/12 rows have usable time values" in visible_text
            assert "Range: 0 to 11 seconds" in visible_text
            assert "The EEG epoch window will be set later" in visible_text
        if method == "event_code":
            assert "Code mapping review" in visible_text
            assert "Label code" in visible_text
            assert "Label value" in visible_text
            assert "11" in visible_text
            assert "left" in visible_text
            assert "13" in visible_text
            assert "Not found in EEG events" in visible_text
            assert "EEG events not labeled" in visible_text
            assert "Trial timing" in visible_text
            assert "1/2 label event codes were found" in (
                dialog.match.placement.placement_status_label.text()
            )

    _select_data(dialog.match.placement.event_code_combo, "event_code")
    dialog.match.placement.placement_method_buttons["interval"].click()
    _select_data(dialog.match.placement.interval_duration_combo, "end")
    rule = dialog.get_result()["choices"]["label_carrier_choices"][TIMED_LABELS]
    assert (rule["placement_method"], rule["anchor"], rule["duration_field"]) == (
        "interval",
        "onset",
        "end",
    )
    dialog.match.placement.placement_method_buttons["event_code"].click()
    rule = dialog.get_result()["choices"]["label_carrier_choices"][TIMED_LABELS]
    assert (rule["placement_method"], rule["anchor"]) == ("event_code", "event_code")

    assert _target_checkboxes(dialog)


def test_match_labels_label_time_records_time_base_choice(qtbot):
    carrier = _timed_labels(
        rows=2,
        last_time=1,
        fields=["trial_type"],
        anchors=["onset", "sample"],
        time_field_candidates=["onset", "sample"],
    )
    dialog = _external_labels_dialog(
        qtbot, carrier, recording="/tmp/source/sub-01_task-mi_raw.fif"
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

    assert dialog.match.placement.rule_time_model_combo.currentData() == "seconds"
    _select_data(dialog.match.placement.rule_time_model_combo, "sample_index")
    qtbot.wait(0)

    choices = dialog.get_result()["choices"]["label_carrier_choices"][TIMED_LABELS]
    assert choices["time_model"] == "sample_index"
    assert choices["placement_method"] == "time_field"
    assert choices["anchor"] == "onset"
    placement = dialog.match.placement
    assert placement.sample_index_origin_combo.isVisible()
    _select_data(placement.sample_index_origin_combo, "absolute")
    assert placement.incomplete()
    _select_data(placement.sample_index_base_combo, "one_based")
    _select_data(placement.rule_time_model_combo, "seconds")
    assert not placement.sample_index_origin_combo.isVisible()
    assert not placement.incomplete()
    # Returning to the original seconds rule leaves no pending override.
    assert "label_carrier_choices" not in dialog.get_result()["choices"]
    _select_data(placement.rule_time_model_combo, "sample_index")
    assert placement.sample_index_base_combo.currentData() == "one_based"
    assert placement.sample_index_origin_combo.currentData() == "absolute"


def test_match_labels_shows_conversion_fallback_when_label_field_is_missing(
    qtbot,
    monkeypatch,
):
    label_path = "/tmp/labels/custom_labels.mat"
    opened = {"value": False}
    monkeypatch.setattr(
        ConvertedLabelTableDialog,
        "exec",
        lambda _dialog: opened.__setitem__("value", True),
    )
    dialog = _external_labels_dialog(
        qtbot,
        {
            "path": label_path,
            "name": "custom_labels.mat",
            "format": "MAT",
            "target_file": "A01T.gdf",
            "label_candidates": [],
            "anchor_candidates": [],
            "selected_label_field": "",
            "selected_anchor": "",
            "placement_method": "eeg_event",
        },
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "label format needs conversion" in visible_text
    assert "ready to place on EEG" not in visible_text
    assert "Needs setup" in visible_text
    assert "Matched" not in visible_text
    assert "XBrainLab cannot match this label file yet" in visible_text
    assert "cannot tell which column or variable contains the labels" in visible_text
    current_widget = dialog.step_stack.currentWidget()
    assert current_widget is not None
    visible_buttons = [
        button.text()
        for button in current_widget.findChildren(QPushButton)
        if button.isVisibleTo(current_widget)
    ]
    assert "View required format" in visible_buttons
    assert "Go to Load Labels" in visible_buttons
    assert dialog.next_button.isEnabled() is False
    assert "Resolve label matching" in dialog.next_button.toolTip()
    assert "One row per label" not in visible_text
    assert "One placement column" not in visible_text
    assert "event_code,label" not in visible_text
    assert "769,left_hand" not in visible_text
    assert "Label values and placement" not in visible_text
    assert "Read labels from" not in visible_text
    assert "Place labels by" not in visible_text
    assert "Check" not in visible_text
    assert "converted CSV/TSV" not in visible_text

    _click_button(dialog, "View required format")
    qtbot.wait(0)

    assert opened["value"] is True

    _click_button(dialog, "Go to Load Labels")
    qtbot.wait(0)

    assert dialog._step_titles[dialog.step_stack.currentIndex()] == "Load Labels"


def test_match_labels_keeps_controls_visible_when_target_events_need_selection(
    qtbot,
):
    blocked = {
        "method": "eeg_event",
        "status": "blocked",
        "decision_code": "sequence_target_events_required",
        "summary": "Select one or more target EEG events.",
    }
    carrier = _classlabel_trials(
        selected_target_event_codes=[],
        label_row_count=4,
        label_value_counts={"1": 2, "2": 2},
        value_decisions={
            code: {"role": "", "use_as": "", "class_name": ""} for code in ("1", "2")
        },
        placement_method="eeg_event",
        placement_reviews={"eeg_event": blocked},
        placement_review=blocked.copy(),
    )
    dialog = _external_labels_dialog(
        qtbot,
        carrier,
        internal_event_preview={
            "candidate_label_events": [
                _event(code, 2, use_as="Class label") for code in ("769", "770")
            ],
        },
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)

    current = dialog.step_stack.currentWidget()
    assert current is not None
    assert dialog.match.label_table_fallback_card.isVisibleTo(current) is False
    assert dialog.match.label_values_card.isVisibleTo(current) is True
    assert dialog.match.placement.placement_card.isVisibleTo(current) is True
    assert dialog.match.event_value_editor is not None
    assert dialog.match.event_value_editor.isVisibleTo(current) is True
    visible_text = _visible_step_text(dialog, "Match Labels")
    assert "Event value decisions" in visible_text
    assert "Target EEG events" in visible_text


@pytest.mark.parametrize("saved", [False, True])
def test_eeg_event_targets_remain_per_recording_until_checkbox_edit(qtbot, saved):
    codes = {"a": "769", "b": "770"}
    paths = {name: f"/tmp/source/{name}.mat" for name in codes}
    dialog = _make_dialog(
        qtbot,
        _source_scan(
            [f"/tmp/source/{name}.gdf" for name in codes], list(paths.values())
        ),
        choices={
            "label_carrier_choices": {
                paths[name]: {"anchor": code, "target_event_codes": [code]}
                for name, code in codes.items()
            }
        }
        if saved
        else {},
        decision="needs_confirmation",
        label_carrier_preview=[
            _mat_trials(
                paths[name],
                target_file=f"{name}.gdf",
                label_candidates=["classlabel", "category"],
                selected_anchor="trial order" if saved else code,
                selected_target_event_codes=[] if saved else [code],
                label_row_count=2,
                placement_method="eeg_event",
                role="external labels",
            )
            for name, code in codes.items()
        ],
        internal_event_preview={
            "candidate_label_events": [
                _event(code, 2, use_as="Class label") for code in codes.values()
            ],
        },
    )
    choices = dialog.get_result()["choices"].get("label_carrier_choices", {})
    for name, code in codes.items():
        carrier = choices.get(paths[name], {})
        if saved or carrier:
            assert carrier["target_event_codes"] == [code]
            assert carrier["anchor"] == code

    field = dialog.match.placement.rule_label_field_combo
    _select_data(field, "category")
    choices = dialog.get_result()["choices"]["label_carrier_choices"]
    for name, code in codes.items():
        carrier = choices[paths[name]]
        assert carrier["label_field"] == "category"
        assert carrier["anchor"] == code
        assert carrier["target_event_codes"] == [code]

    for targets in (["770"], ["769", "770"]):
        dialog.match.placement.target_event_buttons["769"].click()
        choices = dialog.get_result()["choices"]["label_carrier_choices"]
        for path in paths.values():
            assert choices[path]["target_event_codes"] == targets
            assert choices[path]["anchor"] == targets[0]


def test_repeated_event_code_keeps_first_evidence_before_display_sort(qtbot):
    path = "/tmp/source/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        _gdf_scan(path),
        label_carrier_preview=[
            {
                "path": path,
                "selected_label_field": "classlabel",
                "selected_anchor": "769",
                "placement_method": "eeg_event",
                "label_row_count": 3,
            }
        ],
        internal_event_preview={
            "not_used_events": [{"code": "769", "event_count": 3}],
            "candidate_label_events": [
                _event("769", 55, use_as="Class label"),
                {"event_code": "770", "use_as": "Class label"},
            ],
        },
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)
    assert (
        "3 selected EEG events" in dialog.match.placement.placement_status_label.text()
    )
    dialog.match.placement.target_event_buttons["770"].click()
    assert "unknown count" in dialog.match.placement.target_event_status_label.text()
    assert (
        "selected EEG events"
        not in dialog.match.placement.placement_status_label.text()
    )
    assert dialog.get_result()["choices"]["label_carrier_choices"][path][
        "target_event_codes"
    ] == ["769", "770"]
    repeated = [
        check
        for check in dialog.findChildren(QCheckBox, "DataImportTargetEventCheckbox")
        if check.property("event_code") == "769" and check.isVisible()
    ]
    repeated[0].click()
    assert dialog.get_result()["choices"]["label_carrier_choices"][path][
        "target_event_codes"
    ] == ["770"]
    assert len(repeated) == 1


def test_removing_carrier_updates_inferred_targets_and_label_row_count(qtbot):
    paths = ["/tmp/source/A01T.mat", "/tmp/source/A02T.mat"]
    dialog = _make_dialog(
        qtbot,
        _source_scan([path.replace(".mat", ".gdf") for path in paths], paths),
        label_carrier_preview=[
            {
                "path": path,
                "selected_label_field": "classlabel",
                "selected_anchor": "trial order",
                "label_row_count": "2",
                "placement_method": "eeg_event",
            }
            for path in paths
        ],
        internal_event_preview={
            "candidate_label_events": [
                {"code": code, "event_count": 2, "use_as": "Class label"}
                for code in ("769", "770")
            ]
        },
    )
    _show_step(dialog, "Load Labels")
    assert "4 label rows" in dialog.match.placement.placement_status_label.text()
    assert all(
        button.isChecked()
        for button in dialog.match.placement.target_event_buttons.values()
    )
    _click_button(dialog, "Remove file")
    _show_step(dialog, "Match Labels")
    assert "2 label rows" in dialog.match.placement.placement_status_label.text()
    assert dialog.match.placement.target_event_buttons["769"].isChecked()
    assert not dialog.match.placement.target_event_buttons["770"].isChecked()
    assert len(dialog.get_result()["choices"]["excluded_label_carriers"]) == 1


@pytest.mark.parametrize("model", ["seconds", "sample_index"])
def test_editing_sample_coordinates_preserves_per_file_rules(qtbot, model):
    paths = [TIMED_LABELS, TIMED_LABELS.replace("01", "02")]
    recordings = [path.replace("_events.tsv", "_raw.fif") for path in paths]
    carriers = [
        _timed_labels(
            2,
            1,
            fields=[field],
            anchors=[anchor],
            selected_label_field=field,
            selected_anchor=anchor,
            path=path,
            target_file=recording,
            role=role,
            time_model=model,
            sample_index_base=base,
        )
        for path, recording, field, anchor, role, base in zip(
            paths,
            recordings,
            ["trial_type", "value"],
            ["onset", "sample"],
            ["external labels", "ignored markers"],
            ["zero_based", ""],
            strict=True,
        )
    ]
    dialog = _make_dialog(
        qtbot,
        _source_scan(recordings, paths),
        label_carrier_preview=carriers,
    )
    _show_step(dialog, "Match Labels", qtbot, show=True)
    placement = dialog.match.placement
    _select_data(placement.rule_time_model_combo, "sample_index")
    assert not placement.sample_index_base_combo.currentData()
    _select_data(placement.sample_index_base_combo, "one_based")
    _select_data(placement.sample_index_origin_combo, "absolute")
    choices = dialog.get_result()["choices"]["label_carrier_choices"]
    for carrier in carriers:
        rule = choices[carrier["path"]]
        assert rule["role"] == carrier["role"]
        assert rule["anchor"] == carrier["selected_anchor"]
        assert rule["label_field"] == carrier["selected_label_field"]
        assert rule["sample_index_base"] == "one_based"
        assert rule["sample_index_origin"] == "absolute"
