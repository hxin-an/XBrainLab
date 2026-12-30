"""Shared Qt wizard fixtures and observable control queries."""

from pathlib import Path

from PyQt6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QLabel,
    QPushButton,
    QWidget,
)

from XBrainLab.backend.load_data.review import ValidationDecision
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)


def _visible_class_editors(dialog):
    """Find editable cells by the event code printed beside each one."""
    for name, column in (
        ("DataImportInternalLabelsTable", 3),
        ("DataImportClassMapTable", 1),
    ):
        table = dialog.match.internal.event_group.findChild(QWidget, name)
        if table is not None:
            grid = table.layout()
            return {
                grid.itemAtPosition(row, 0).widget().text(): editor.widget()
                for row in range(1, grid.rowCount())
                if (editor := grid.itemAtPosition(row, column))
                and isinstance(editor.widget(), QComboBox)
            }
    return {}


_Field = str | None | tuple[str | None, str]


def _metadata(
    file, *, subject: _Field, session: _Field = "", task: _Field = "", run: _Field = ""
):
    """Plain values have a safe decision. Pass a pair to model another decision."""

    def field(item):
        value, decision = item if isinstance(item, tuple) else (item, "safe")
        return {"value": value, "decision": decision}

    return {
        "file": file,
        "subject": field(subject),
        "session": field(session),
        "task": field(task),
        "run": field(run),
    }


def _unconfirmed_metadata(file, *, subject):
    pending = ("", "needs_confirmation")
    return _metadata(file, subject=subject, session=pending, task=pending, run=pending)


def _show_wizard(qtbot, dialog, width=1040, height=760):
    dialog.resize(width, height)
    dialog.show()
    qtbot.wait(0)


def _make_dialog(
    qtbot,
    scan,
    *,
    decision=None,
    validation_decision=None,
    choices=None,
    initial_step=None,
    **preview,
):
    """Build one real wizard from a source scan and its preview fields."""
    if decision is not None:
        assert validation_decision is None
        validation_decision = {"decision": decision}
    dialog = DataInterpretationPreviewDialog(
        scan_result=scan,
        preview=preview,
        validation_decision=validation_decision,
        choices=choices,
        initial_step=initial_step,
    )
    qtbot.addWidget(dialog)
    return dialog


def _pending_preview_dialog(qtbot, **preview):
    return _make_dialog(
        qtbot, {"source_path": "/tmp/source"}, decision="needs_confirmation", **preview
    )


def _source_scan(eeg_files, labels=None, *, source="/tmp/source", source_kind=None):
    scan = {"source_path": source, "eeg_files": eeg_files}
    if source_kind is not None:
        scan["source_kind"] = source_kind
    if labels is not None:
        scan["label_carriers"] = labels
    return scan


def _bids_scan(eeg_files, events, **metadata):
    return {
        "source_path": "/tmp/source",
        "source_kind": "bids",
        "eeg_files": eeg_files,
        "label_carriers": events,
        "bids": {"is_bids": True, **metadata, "events_files": events},
    }


def _single_run_bids_scan(events_path, **metadata):
    return _bids_scan(
        ["/tmp/source/sub-01_task-mi_run-01_raw.fif"],
        [events_path],
        subjects=["01"],
        tasks=["mi"],
        runs=["01"],
        **metadata,
    )


def _bids_events(path, **fields):
    """A BIDS trial table with onset times."""
    return _onset_table(path, "BIDS events", **fields)


def _onset_table(path, table_format, **fields):
    return {
        "path": path,
        "name": Path(path).name,
        "format": table_format,
        "selected_label_field": "trial_type",
        "selected_anchor": "onset",
        "time_model": "seconds",
        "granularity": "trial",
        **fields,
    }


def _mat_trials(path, **fields):
    return {
        "path": path,
        "name": Path(path).name,
        "format": "MAT",
        "selected_label_field": "classlabel",
        "selected_anchor": "trial order",
        "time_model": "trial_order",
        "granularity": "trial",
        **fields,
    }


def _event(event_code, count, **fields):
    return {"event_code": event_code, "event_count": count, **fields}


def _three_selected_recordings(qtbot, labels=None, *, carriers=None):
    """Three of sixteen recordings selected, with optional label files to match."""
    scanned = [f"/tmp/source/A{index:02d}T.gdf" for index in range(1, 17)]
    preview = {
        "source_selection": "3 selected file(s)",
        "selected_eeg_files": scanned[:3],
        "file_count": 3,
    }
    if labels:
        preview.update(
            summary=f"Found 3 EEG file(s) and {len(labels)} label/event carrier(s).",
            label_carrier_count=len(labels),
        )
    if carriers:
        preview["label_carrier_preview"] = carriers
    return _make_dialog(
        qtbot,
        _source_scan(scanned, labels, source_kind="folder"),
        validation_decision={"decision": "needs_confirmation"}
        if carriers
        else _validation_decision("safe"),
        **preview,
    )


def _gdf_scan(label_path=None):
    return _source_scan(
        ["/tmp/source/A01T.gdf"], [label_path] if label_path is not None else None
    )


def _external_labels_dialog(
    qtbot, carrier, *, recording="/tmp/source/A01T.gdf", **preview
):
    """One EEG recording and a single external label file awaiting confirmation."""
    return _make_dialog(
        qtbot,
        _source_scan([recording], [carrier["path"]]),
        decision="needs_confirmation",
        label_carrier_preview=[carrier],
        **preview,
    )


def _mi_metadata():
    """Task and subject parsed from the filename, session and run still pending."""
    pending = (None, "needs_confirmation")
    return _metadata(
        "sub-01_task-mi.fif", subject="01", session=pending, task="mi", run=pending
    )


def _review_action(
    *,
    target_step: str,
    issue: str,
    severity: str,
    impact: str = "This choice affects the imported interpretation.",
    next_action: str = "Review this choice before importing.",
) -> dict[str, str]:
    return {
        "target_step": target_step,
        "issue": issue,
        "impact": impact,
        "next_action": next_action,
        "severity": severity,
    }


def _validation_decision(
    decision: str,
    action_items: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return ValidationDecision(
        candidate_id="ui-test-candidate",
        decision=decision,
        action_items=action_items or [],
    ).to_dict()


def _single_issue(decision, step, issue, *, severity=None, **details):
    action = _review_action(
        target_step=step, issue=issue, severity=severity or decision, **details
    )
    return _validation_decision(decision, [action])


def _label_text(widget, *, visible_to=None):
    return "\n".join(
        label.text()
        for label in widget.findChildren(QLabel)
        if label.text().strip()
        and (visible_to is None or label.isVisibleTo(visible_to))
    )


def _group_text(dialog, title: str) -> str:
    return _label_text(dialog.step_stack.widget(dialog._step_titles.index(title)))


def _visible_step_text(dialog, title: str) -> str:
    panel = dialog.step_stack.widget(dialog._step_titles.index(title))
    return _label_text(panel, visible_to=panel)


def _click_button(dialog, text: str, *, event_code: str | None = None) -> None:
    panel = dialog.step_stack.currentWidget()
    fallback: QPushButton | None = None
    for button in panel.findChildren(QPushButton):
        if button.text() == text:
            if event_code is not None and button.property("event_code") != event_code:
                continue
            if button.isVisibleTo(panel):
                button.click()
                return
            fallback = button
    if fallback is not None:
        fallback.click()
        return
    raise AssertionError(f"No visible button with text {text!r}")


def _visible_group_titles(dialog) -> list[str]:
    panel_titles = [
        label.text()
        for label in dialog.findChildren(QLabel)
        if (
            label.objectName() == "DataImportPanelTitle"
            and label.text().strip()
            and label.isVisible()
        )
    ]
    group_titles = [
        group.title()
        for group in dialog.findChildren(QGroupBox)
        if group.title() and group.isVisible()
    ]
    return [*panel_titles, *group_titles]


def _metadata_row(dialog: DataInterpretationPreviewDialog, index: int = 0):
    item = dialog.file_tree.topLevelItem(index)
    assert item is not None, f"Missing metadata row {index}"
    return item


def _select_data(combo: QComboBox, value) -> int:
    """Select a real option, failing here if the expected option disappeared."""
    index = combo.findData(value)
    assert index >= 0, f"Missing option {value!r} in {combo.objectName()}"
    combo.setCurrentIndex(index)
    return index


def _show_step(dialog, title: str, qtbot=None, *, show=False) -> None:
    if show:
        dialog.show()
    index = dialog._step_titles.index(title)
    dialog._go_to_step(index)
    if qtbot is not None:
        qtbot.wait(0)


def _widget_left(widget, dialog) -> int:
    return widget.mapTo(dialog, widget.rect().topLeft()).x()


def _embedded_choices():
    return {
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
    }


def _interval_preview(events_path):
    return {
        "label_carrier_preview": [
            _bids_events(
                events_path,
                bids_event_columns=["onset", "duration", "trial_type"],
                selected_duration_field="duration",
                placement_method="interval",
            ),
        ],
    }


def _open_review(qtbot, dialog):
    _show_wizard(qtbot, dialog)
    _show_step(dialog, "Review and Import", qtbot)


def _left_hand_preview(*, subject: _Field = "A01", **details):
    return {
        "metadata_preview": [_unconfirmed_metadata("A01T.gdf", subject=subject)],
        "class_map": {"769": "left hand"},
        "event_roles": {"internal_events": "event role candidates"},
        **details,
    }


def _unlabelled_recording(qtbot):
    return _make_dialog(
        qtbot, _source_scan(["/tmp/source/sub-01_task-mi_raw.fif"]), decision="safe"
    )


def _open_labels(qtbot, dialog):
    _show_step(dialog, "Load Labels", qtbot, show=True)


def _choose_folder(monkeypatch, path="/tmp/external-labels"):
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *_args, **_kwargs: path
    )


def _choose_file(monkeypatch, path):
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", lambda *_args, **_kwargs: ([path], "")
    )


def _pairing_label_names(dialog):
    return {
        combo.itemText(index)
        for combo in dialog.match.pairing.rows.findChildren(QComboBox)
        for index in range(combo.count())
        if combo.itemData(index)
    }


def _nearby_labels(qtbot, count=1, *, summary=True, **fields):
    folder = "/tmp/source/labels"
    paths = [f"{folder}/A{index:02}T.mat" for index in range(1, count + 1)]
    preview: dict[str, object] = {
        "label_carrier_preview": [
            {
                "path": path,
                "name": Path(path).name,
                "source_kind": "auto",
                "source_location": folder,
                **fields,
            }
            for path in paths
        ]
    }
    if summary:
        preview["summary"] = f"Found 1 EEG file(s) and {count} label/event carrier(s)."
    return _make_dialog(
        qtbot, _source_scan(["/tmp/source/A01T.gdf"], paths), decision="safe", **preview
    )


def _click_source_row_button(
    dialog, title: str, button_text: str, *, scope=False
) -> None:
    for row in _visible_source_rows(dialog, scope=scope):
        if title in [label.text() for label in row.findChildren(QLabel)]:
            [button] = row.findChildren(QPushButton)
            assert button.text() == button_text
            button.click()
            return
    raise AssertionError(f"No {button_text!r} button found for source row {title!r}")


def _visible_group_titles_after_show(qtbot, dialog) -> list[str]:
    _show_wizard(qtbot, dialog, 960, 640)
    return _visible_group_titles(dialog)


def _visible_source_rows(dialog, *, scope=False) -> list[QFrame]:
    panel = dialog.step_stack.widget(dialog._step_titles.index("Load Labels"))
    name = "DataImportSourceScopeRow" if scope else "DataImportSourceRow"
    return [
        row
        for row in dialog.labels.label_source_rows_widget.findChildren(QFrame, name)
        if row.isVisibleTo(panel)
    ]
