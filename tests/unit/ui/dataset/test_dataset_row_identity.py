"""Dataset-table actions remain bound to the rendered file identities."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QPoint, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QMainWindow, QMenu

from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application import get_application_service
from XBrainLab.backend.application.commands import (
    RemoveFilesCommand,
    UpdateMetadataCommand,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.panels.dataset import actions
from XBrainLab.ui.panels.dataset import panel as panel_module
from XBrainLab.ui.panels.dataset.panel import DatasetPanel


@pytest.fixture
def rendered_dataset(qtbot, monkeypatch):
    window = QMainWindow()
    qtbot.addWidget(window)
    study = Study()
    cast(Any, window).study = study
    study.set_loaded_data_list(
        [
            _minimal_raw(
                Path(f"sub-01_task-mi_run-{run}_raw.fif"), channel_names=("C3", "C4")
            )
            for run in ("01", "02")
        ],
        force_update=True,
    )
    service = get_application_service(study)
    mutations = []
    execute = service.execute

    def record(command, **kwargs):
        if isinstance(command, (UpdateMetadataCommand, RemoveFilesCommand)):
            mutations.append((command, kwargs.get("expected_publication_generation")))
        return execute(command, **kwargs)

    monkeypatch.setattr(service, "execute", record)
    panel = DatasetPanel(parent=window)
    qtbot.addWidget(panel)
    try:
        panel.update_panel()
        yield panel, study, mutations
    finally:
        panel.cleanup()
        service.close()


def _reverse_files(study):
    study.set_loaded_data_list(
        list(reversed(study.loaded_data_list)), force_update=True
    )
    get_application_service(study).get_state()


def test_dataset_table_stores_detached_identity_not_live_raw(rendered_dataset) -> None:
    panel, current, _mutations = rendered_dataset
    name_item = panel.table.item(0, 0)

    assert name_item is not None
    assert name_item.data(Qt.ItemDataRole.UserRole) is None
    identity = name_item.data(panel._ROW_IDENTITY_ROLE)
    assert isinstance(identity, str)
    assert identity.endswith("sub-01_task-mi_run-01_raw.fif")
    assert current.loaded_data_list[0] is not identity


def test_inline_metadata_edit_rejects_replaced_rendered_row(
    rendered_dataset,
    monkeypatch,
):
    panel, current, mutations = rendered_dataset
    warnings: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        panel_module,
        "show_warning",
        lambda *args: warnings.append(args),
    )
    subject_item = panel.table.item(0, 1)
    assert subject_item is not None

    _reverse_files(current)
    subject_item.setText("S99")

    assert mutations == []
    assert warnings
    assert warnings[0][1] == "Refresh Dataset and Edit Again"


def test_batch_metadata_update_uses_product_runtime(
    rendered_dataset,
    monkeypatch,
) -> None:
    panel, study, mutations = rendered_dataset
    selection = panel.capture_table_selection([0])
    assert selection is not None
    monkeypatch.setattr(
        actions.QInputDialog,
        "getText",
        lambda *_args, **_kwargs: ("participant-07", True),
    )

    panel.action_handler._batch_set(selection, "Subject")

    assert len(mutations) == 1
    command, expected_generation = mutations[0]
    assert isinstance(command, UpdateMetadataCommand)
    assert command.updates[0].index == 0
    assert command.updates[0].subject == "participant-07"
    assert expected_generation == selection.publication_generation
    assert study.loaded_data_list[0].get_subject_name() == "participant-07"


@pytest.mark.parametrize(
    ("selected_action", "expected_title"),
    [
        ("Set Subject", "Review Metadata Again"),
        ("Set Session", "Review Metadata Again"),
        ("Remove Files", "Review File Removal Again"),
    ],
)
def test_context_menu_rejects_rows_reordered_while_menu_is_open(
    rendered_dataset,
    qtbot,
    modal_alerts,
    selected_action,
    expected_title,
):
    panel, current, mutations = rendered_dataset
    panel.table.selectRow(0)
    selection = panel.capture_table_selection([0])
    assert selection is not None

    def choose_after_reorder():
        menu = QApplication.activePopupWidget() or panel.findChild(QMenu)
        assert isinstance(menu, QMenu)
        try:
            assert menu.isVisible()
            _reverse_files(current)
            [action] = [a for a in menu.actions() if a.text() == selected_action]
            menu.setActiveAction(action)
            qtbot.keyClick(menu, Qt.Key.Key_Return)
        finally:
            menu.close()

    QTimer.singleShot(0, choose_after_reorder)
    answer = (
        patch.object(actions, "ask_confirmation", return_value=True)
        if selected_action == "Remove Files"
        else patch.object(actions.QInputDialog, "getText", return_value=("S99", True))
    )
    with (
        answer as prompt,
        patch.object(
            panel, "resolve_table_selection", wraps=panel.resolve_table_selection
        ) as resolve,
    ):
        panel.action_handler.show_context_menu(QPoint(0, 0))

    prompt.assert_called_once()
    resolve.assert_called_once()
    assert resolve.call_args.args == (selection,)
    assert mutations == []
    (stale,) = modal_alerts
    assert stale[2] == expected_title
    assert "Workflow state changed" in stale[3]
    assert "Refresh the Dataset table" in stale[3]
    first = panel.table.item(0, 0).data(panel._ROW_IDENTITY_ROLE)
    assert first.endswith("sub-01_task-mi_run-02_raw.fif")


@pytest.mark.parametrize("action_name", ["metadata", "remove"])
def test_table_mutations_fail_before_prompt_without_product_review(
    qtbot,
    modal_alerts,
    monkeypatch,
    action_name,
):
    panel = QMainWindow()
    qtbot.addWidget(panel)
    cast(Any, panel).study = Study()
    handler = actions.DatasetActionHandler(panel)
    selection = actions.DatasetTableSelection(
        publication_generation=17,
        canonical_paths=("/data/sub-01_raw.fif",),
    )
    monkeypatch.setattr(actions, "get_command_review_context", lambda *_args: None)
    with (
        patch.object(actions.QInputDialog, "getText") as input_dialog,
    ):
        if action_name == "metadata":
            handler._batch_set(selection, "Subject")
        else:
            handler._remove_files(selection)
    input_dialog.assert_not_called()
    [alert] = modal_alerts
    assert alert[2] == (
        "Metadata Update Blocked"
        if action_name == "metadata"
        else "Remove Files Blocked"
    )
