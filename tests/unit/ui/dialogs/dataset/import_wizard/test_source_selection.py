"""Changing, skipping and restoring active label selections."""

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QLabel,
    QPushButton,
)

from XBrainLab.ui.dialogs.dataset.converted_label_table_dialog import (
    ConvertedLabelTableDialog,
)

from .controls import (
    _bids_events,
    _choose_file,
    _click_source_row_button,
    _event,
    _gdf_scan,
    _group_text,
    _interval_preview,
    _make_dialog,
    _metadata,
    _metadata_row,
    _nearby_labels,
    _onset_table,
    _open_labels,
    _pairing_label_names,
    _show_step,
    _single_issue,
    _single_run_bids_scan,
    _source_scan,
    _unlabelled_recording,
    _visible_group_titles,
    _visible_group_titles_after_show,
    _visible_step_text,
)


def test_cancelled_revalidation_restores_staged_external_label_draft(qtbot):
    eeg = "/tmp/A01T.gdf"
    label = "/tmp/A01T.csv"
    carrier_choices = {
        "target_file": Path(eeg).name,
        "label_field": "classlabel",
        "anchor": "event_id",
        "granularity": "trial",
        "role": "class cue labels",
        "placement_method": "event_code",
    }
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan([eeg], [label], source=eeg),
        preview={
            "metadata_preview": [_metadata(Path(eeg).name, subject="A01", task="mi")],
            "label_carrier_preview": [
                {
                    "path": label,
                    "name": Path(label).name,
                    "format": "CSV",
                    "label_candidates": ["classlabel"],
                    "event_code_candidates": ["event_id"],
                }
            ],
        },
        validation_decision=_single_issue(
            "blocked", "Match Labels", "Label placement needs review."
        ),
        initial_step="Review and Import",
        choices={"label_carrier_choices": {label: carrier_choices}},
    )
    dialog.show()
    qtbot.wait(0)

    assert dialog.match.pairing.selectors[Path(eeg).name].currentData() == label
    assert dialog.match.placement.placement_method_buttons["event_code"].isChecked()
    restored = dialog.get_result()["choices"]["label_carrier_choices"][label]
    for key, value in carrier_choices.items():
        if key == "target_file":
            continue
        assert restored[key] == value
    assert dialog.apply_button.isEnabled()
    assert not dialog.review.review_actions_panel.isVisibleTo(dialog)


def test_load_labels_step_keeps_custom_fallback_out_of_first_layer(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        decision="safe",
    )
    _open_labels(qtbot, dialog)

    visible_text = _visible_step_text(dialog, "Load Labels")
    assert "Load label file" not in visible_text
    assert "Custom label format?" not in visible_text
    assert "XBrainLab label table" not in visible_text
    assert "Required: label" not in visible_text
    assert "event_code" not in visible_text
    assert "Python file" not in visible_text
    assert "custom parser" not in visible_text


def test_load_labels_does_not_show_missing_external_source_for_internal_events(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(["/tmp/source/A01T.gdf"], []),
        preview={
            "event_roles": {"internal_events": "event role candidates"},
            "internal_event_preview": {
                "candidate_label_events": [
                    _event("769", 12),
                ],
            },
        },
        decision="needs_confirmation",
    )
    _open_labels(qtbot, dialog)

    assert "No nearby label/event source detected." not in _visible_step_text(
        dialog,
        "Load Labels",
    )


def test_converted_label_table_dialog_shows_required_format(qtbot):
    dialog = ConvertedLabelTableDialog(parent=None)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(0)

    visible_text = "\n".join(
        label.text()
        for label in dialog.findChildren(QLabel)
        if label.text().strip() and label.isVisibleTo(dialog)
    )
    assert "XBrainLab label table" in visible_text
    assert "which values are labels" in visible_text
    assert "One row per label" in visible_text
    assert "Column named label" in visible_text
    assert "One placement column" in visible_text
    assert "Choose the placement that matches your file" in visible_text
    assert "event_code,label" in visible_text
    assert "onset_seconds,label" in visible_text
    assert "sample,label" in visible_text
    assert "onset_seconds,duration_seconds,label" in visible_text
    assert "Example: labels follow EEG event codes" in visible_text
    assert "769,left_hand" in visible_text
    assert "Example: labels have timestamps" in visible_text
    assert "12.50,left_hand" in visible_text
    button_texts = [button.text() for button in dialog.findChildren(QPushButton)]
    assert "Close" in button_texts
    assert "Choose CSV/TSV table" not in button_texts


@pytest.mark.parametrize("skip_labels", [False, True])
def test_data_interpretation_preview_dialog_add_label_folder_requests_rescan(
    qtbot,
    monkeypatch,
    skip_labels,
):
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/sub-01_task-mi_raw.fif"],
            ["/tmp/labels/sub-01_task-mi_events.tsv"],
        ),
        preview={
            "metadata_preview": [
                _metadata(
                    "sub-01_task-mi_raw.fif",
                    subject="01",
                    session=("", "needs_confirmation"),
                    task="mi",
                    run="1",
                ),
            ],
            "label_carrier_preview": [
                _onset_table(
                    "/tmp/labels/sub-01_task-mi_events.tsv",
                    "TSV",
                    role="class cue labels",
                    source_kind="user_added",
                    source_location="/tmp/labels",
                ),
            ],
            "action_items": [
                {
                    "target_step": "Review Metadata",
                    "issue": "Confirm session metadata.",
                    "impact": "Session labels affect split and traceability.",
                    "next_action": "Review Metadata",
                    "severity": "needs_confirmation",
                }
            ],
        },
        decision="needs_confirmation",
    )
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: "/tmp/external-labels",
    )

    assert _visible_group_titles_after_show(qtbot, dialog) == ["Choose EEG Data"]
    dialog.next_button.click()
    qtbot.wait(0)
    assert _visible_group_titles(dialog) == ["Load Labels"]

    dialog.labels.add_label_folder_btn.click()
    assert "external-labels" in _group_text(dialog, "Load Labels")

    dialog._step_titles[dialog.step_stack.currentIndex()] = "Choose label sources"
    button = dialog.labels.skip_labels_btn if skip_labels else dialog.next_button
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    qtbot.wait(0)
    assert dialog.result() == QDialog.DialogCode.Accepted

    result = dialog.get_result()
    assert result["label_sources"] == ["/tmp/external-labels"]
    assert result["label_sources_changed"] is True
    assert result["resume_step"] == "Review Metadata"
    assert result["choices"].get("skip_labels", False) is skip_labels


def test_data_interpretation_preview_dialog_skip_labels_marks_choice(qtbot):
    dialog = _unlabelled_recording(qtbot)

    dialog.show()
    dialog.next_button.click()
    assert _visible_group_titles(dialog) == ["Load Labels"]
    qtbot.mouseClick(dialog.labels.skip_labels_btn, Qt.MouseButton.LeftButton)
    assert _visible_group_titles(dialog) == ["Review Metadata"]
    qtbot.mouseClick(dialog.back_button, Qt.MouseButton.LeftButton)
    assert _visible_group_titles(dialog) == ["Load Labels"]

    result = dialog.get_result()
    assert result["choices"]["skip_labels"] is True
    assert "label_carrier" not in result["choices"]
    assert "label_carrier_choices" not in result["choices"]
    assert "Skipped" in dialog.labels.label_sources_label.text()
    assert dialog.match.source_text() == "Labels explicitly skipped"
    assert (
        "Supervised epoching and training are unavailable"
        in dialog.match.placement_text()
    )

    assert dialog.labels.skip_labels_btn.text() == "Use labels"
    qtbot.mouseClick(dialog.labels.skip_labels_btn, Qt.MouseButton.LeftButton)
    assert _visible_group_titles(dialog) == ["Load Labels"]
    assert not dialog.get_result()["choices"].get("skip_labels")
    assert not dialog.labels.label_sources_label.isVisible()
    assert dialog.labels.skip_labels_btn.text() == "Continue without labels"


@pytest.mark.parametrize(
    ("target", "already_skipped", "can_recheck"),
    [
        ("Load Labels", False, True),
        ("Match Labels", False, True),
        ("Review Metadata", False, False),
        ("Choose EEG Data", False, False),
        ("Match Labels", True, False),
    ],
)
def test_skip_labels_only_rechecks_new_label_edits(
    qtbot, target, already_skipped, can_recheck
):
    """Skipping labels cannot bypass unrelated or already-revalidated blockers."""
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "source_path": "/tmp/source",
            "source_kind": "bids",
            "bids": {"is_bids": True},
            "eeg_files": ["/tmp/source/sub-01_task-mi_eeg.vhdr"],
        },
        preview={
            "metadata_preview": [_metadata("sub-01_task-mi_eeg.vhdr", subject="01")]
        },
        validation_decision=_single_issue("blocked", target, "Needs review."),
        choices={"skip_labels": True} if already_skipped else {},
    )
    _show_step(dialog, "Load Labels")
    if already_skipped:
        assert dialog.labels.skip_labels_btn.text() == "Use labels"
        dialog.next_button.click()
    else:
        dialog.labels.skip_labels_btn.click()
    assert dialog.get_result()["choices"]["skip_labels"] is True
    assert dialog.decision == "blocked"
    assert dialog.get_result()["confirmed"] is can_recheck
    # A missing recording identity still blocks an otherwise eligible recheck.
    _metadata_row(dialog).setText(1, "")
    assert not dialog.get_result()["confirmed"]
    if already_skipped:
        dialog.back_button.click()
        dialog.labels.skip_labels_btn.click()
        assert dialog.get_result()["choices"]["skip_labels"] is False


def _embedded_event_preview():
    return {
        "candidate_label_events": [
            _event(
                "769",
                72,
                use_as="Class label",
                coverage="1/1 files",
                evidence="Repeated count",
            )
        ],
        "not_used_events": [],
    }


def test_match_labels_selecting_source_after_skip_clears_skip_choice(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(),
        preview={
            "internal_event_preview": {
                "pattern_status": "Shared event pattern detected",
                **_embedded_event_preview(),
            },
        },
        decision="safe",
    )
    _open_labels(qtbot, dialog)

    dialog.labels.skip_labels_btn.click()
    qtbot.wait(0)
    assert dialog.get_result()["choices"]["skip_labels"] is True

    _show_step(dialog, "Match Labels", qtbot)
    internal_index = dialog.match.label_source_mode_combo.findData("internal_events")
    dialog.match.label_source_mode_combo.setCurrentIndex(internal_index)
    dialog.match.label_source_mode_combo.activated.emit(internal_index)
    qtbot.wait(0)

    result = dialog.get_result()
    assert "skip_labels" not in result["choices"]
    assert result["choices"]["label_carrier"] == "embedded_events"


def test_dialog_rehydrates_skip_exclusions_and_embedded_source_choices(qtbot):
    label_path = "/tmp/source/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan(label_path),
        preview={
            "label_carrier_preview": [],
            "internal_event_preview": _embedded_event_preview(),
        },
        decision="safe",
        choices={
            "skip_labels": True,
            "excluded_label_carriers": [label_path],
            "label_carrier": "embedded_events",
        },
    )

    assert dialog._label_sources.skip_labels is True
    assert dialog._label_sources.excluded_carriers == [label_path]
    assert dialog.match.label_source_mode_combo.currentData() == "internal_events"
    assert not _pairing_label_names(dialog)


def test_explicit_empty_label_carrier_preview_does_not_restore_scan_carriers(qtbot):
    dialog = _make_dialog(
        qtbot,
        scan_result=_gdf_scan("/tmp/source/labels/A01T.mat"),
        preview={"label_carrier_preview": []},
        decision="safe",
    )
    assert not _pairing_label_names(dialog)
    assert dialog.match.label_source_mode_combo.currentData() == "internal_events"


def test_load_labels_duplicate_source_after_skip_reenables_existing_labels(
    qtbot,
    monkeypatch,
):
    auto_label = "/tmp/source/labels/A01T.mat"
    dialog = _nearby_labels(
        qtbot,
        summary=False,
        selected_label_field="classlabel",
        selected_anchor="768",
        placement_method="eeg_event",
    )
    _open_labels(qtbot, dialog)

    dialog.labels.skip_labels_btn.click()
    qtbot.wait(0)
    assert dialog.get_result()["choices"]["skip_labels"] is True

    dialog.back_button.click()
    assert _visible_group_titles(dialog) == ["Load Labels"]
    _choose_file(monkeypatch, auto_label)
    dialog.labels.add_label_file_btn.click()
    qtbot.wait(0)

    result = dialog.get_result()
    assert "skip_labels" not in result["choices"]
    assert "Already included" in dialog.labels.label_sources_label.text()
    qtbot.waitUntil(
        lambda: _visible_step_text(dialog, "Load Labels").splitlines().count("A01T.mat")
        == 1,
        timeout=1000,
    )
    assert _visible_step_text(dialog, "Load Labels").splitlines().count("A01T.mat") == 1
    _show_step(dialog, "Match Labels")
    assert dialog.match.label_source_mode_combo.currentData() == "loaded_label_files"
    assert "A01T.mat" in _pairing_label_names(dialog)


def test_reselect_external_file_after_validated_skip_reopens_label_review(
    qtbot, monkeypatch
):
    source = "/tmp/labels/A01T.mat"
    dialog = _make_dialog(
        qtbot,
        scan_result={
            "eeg_files": ["/tmp/data/A01T.gdf"],
            "label_sources": [source],
            "label_carriers": [],
        },
        preview={"label_carrier_preview": []},
        decision="safe",
        choices={"skip_labels": True},
        initial_step="Load Labels",
    )
    dialog.show()
    _choose_file(monkeypatch, source)
    qtbot.mouseClick(dialog.labels.add_label_file_btn, Qt.MouseButton.LeftButton)
    assert dialog.result() == QDialog.DialogCode.Accepted
    result = dialog.get_result()
    assert result.get("resume_step") == "Load Labels"
    assert result["choices"] == {"skip_labels": False}
    assert "label_sources_changed" not in result


def test_attach_labels_buttons_use_clear_action_hierarchy(qtbot):
    dialog = _unlabelled_recording(qtbot)

    assert dialog.labels.add_label_file_btn.objectName() == "DataImportToolButton"
    assert dialog.labels.add_label_folder_btn.objectName() == "DataImportToolButton"
    assert dialog.labels.skip_labels_btn.objectName() == "DataImportTertiaryButton"
    assert "supervised workflows" in dialog.labels.skip_labels_btn.toolTip()


def test_load_labels_removing_bids_events_refreshes_active_bids_state(qtbot):
    events_path = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_single_run_bids_scan(events_path),
        preview=_interval_preview(events_path),
        decision="needs_confirmation",
    )
    _open_labels(qtbot, dialog)

    assert dialog.match.has_bids_events()
    assert dialog.labels.skip_labels_btn.isVisibleTo(dialog)
    assert not dialog.labels.add_label_file_btn.isVisibleTo(dialog)
    assert not dialog.labels.add_label_folder_btn.isVisibleTo(dialog)

    _click_source_row_button(
        dialog,
        "sub-01_task-mi_run-01_events.tsv",
        "Remove file",
    )
    qtbot.wait(0)

    assert not dialog.match.has_bids_events()
    assert _visible_group_titles(dialog) == ["Load Labels"]
    assert not dialog.get_result()["choices"].get("skip_labels")
    assert dialog.labels.skip_labels_btn.isVisibleTo(dialog)
    assert not dialog.labels.add_label_file_btn.isVisibleTo(dialog)
    assert not dialog.labels.add_label_folder_btn.isVisibleTo(dialog)
    assert "BIDS events.tsv" in _visible_step_text(dialog, "Load Labels")
    _show_step(dialog, "Match Labels", qtbot)
    assert not hasattr(dialog, "bids_event_review_card")
    assert dialog.get_result()["choices"]["excluded_label_carriers"] == [events_path]


def test_data_interpretation_preview_dialog_shows_label_carrier_matches(qtbot):
    events_1 = "/tmp/source/sub-01_task-mi_run-1_events.tsv"
    events_2 = "/tmp/source/sub-01_task-mi_run-2_events.tsv"
    generic_events = "/tmp/source/events.tsv"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            [
                "/tmp/source/sub-01_task-mi_run-1_raw.fif",
                "/tmp/source/sub-01_task-mi_run-2_raw.fif",
            ],
            [events_1, events_2, generic_events],
        ),
        preview={
            "label_carrier_preview": [
                _bids_events(events_1),
                _bids_events(events_2),
                _bids_events(generic_events),
            ],
        },
        decision="needs_confirmation",
    )

    assert {
        eeg: combo.currentData()
        for eeg, combo in dialog.match.pairing.selectors.items()
    } == {
        "sub-01_task-mi_run-1_raw.fif": events_1,
        "sub-01_task-mi_run-2_raw.fif": events_2,
    }
    assert "events.tsv" in _pairing_label_names(dialog)


def test_data_interpretation_preview_dialog_returns_manual_label_target_mapping(qtbot):
    generic_events = "/tmp/source/events.tsv"
    target_name = "sub-01_task-mi_run-2_raw.fif"
    dialog = _make_dialog(
        qtbot,
        scan_result=_source_scan(
            ["/tmp/source/sub-01_task-mi_run-1_raw.fif", f"/tmp/source/{target_name}"],
            [generic_events],
        ),
        preview={
            "label_carrier_preview": [
                _bids_events(generic_events),
            ],
            "action_items": [
                {
                    "target_step": "Match Labels",
                    "issue": (
                        "Label carrier pairing is incomplete: 0/2 selected EEG "
                        "files are paired."
                    ),
                    "impact": "Every selected EEG file needs a label carrier.",
                    "next_action": "Go to Label Alignment.",
                    "severity": "blocked",
                }
            ],
        },
        decision="needs_confirmation",
    )

    visible_selector = dialog.match.pairing.selectors[target_name]
    assert [
        visible_selector.itemText(index) for index in range(visible_selector.count())
    ] == [
        "Choose label file",
        "events.tsv",
    ]

    visible_selector.setCurrentIndex(visible_selector.findData(generic_events))
    assert "1/2 EEG files paired" in dialog.match.pairing.summary.text()

    _show_step(dialog, "Review and Import")
    review_text = _visible_step_text(dialog, "Review and Import")
    assert "Label placement" in review_text
    assert "Needs review" in review_text
    assert "1/2 EEG files paired" in review_text
    assert "1 need label" in review_text
    assert "0/2 selected EEG files are paired" not in review_text
    assert "0/2 EEG files paired" not in review_text
    assert not dialog.apply_button.isEnabled()

    result = dialog.get_result()

    assert result["choices"]["label_carrier_choices"] == {
        generic_events: {
            "target_file": target_name,
            "label_field": "trial_type",
            "anchor": "onset",
            "time_model": "seconds",
            "placement_method": "time_field",
            "granularity": "trial",
            "role": "external labels",
        }
    }
