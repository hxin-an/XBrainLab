from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import mne
import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QComboBox, QFileDialog, QLabel, QLineEdit

from tests.integration.data_interpretation_support import execute_ok
from tests.integration.ui.data_import_wizard_harness import (
    build_dataset_panel,
    open_review_dialog,
    replace_line_edit_text,
    select_combo_data,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    CreateEpochCommand,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    get_application_service,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)
from XBrainLab.ui.panels.dataset.data_interpretation_ui_payload import (
    merge_interpretation_choices,
)


def _show_step(dialog: DataInterpretationPreviewDialog, title: str) -> None:
    dialog._go_to_step(dialog._step_titles.index(title))


def _start_dialog(qtbot, service, eeg_file, *, label_sources=None):
    scan = execute_ok(
        service,
        ScanSourceCommand(
            source_path=str(eeg_file),
            source_hint="file",
            label_sources=list(label_sources or []),
        ),
    )
    dialog = open_review_dialog(
        qtbot,
        service,
        scan.diagnostics["scan_result"],
        size=(1040, 760),
        validate_candidate=True,
    )
    qtbot.wait(0)
    return dialog


@pytest.mark.parametrize(
    ("base", "origin", "start", "end", "model", "expected"),
    [
        ("zero_based", "recording_relative", 50, 150, "sample_index", [550, 650]),
        ("one_based", "absolute", 551, 651, "sample_index", [550, 650]),
        ("zero_based", "recording_relative", 1, 2, "seconds", [600, 700]),
    ],
)
def test_sample_index_csv_requires_coordinates_and_replays_positions(
    qtbot, tmp_path, base, origin, start, end, model, expected
):
    eeg = tmp_path / "sub-01_task-mi_raw.fif"
    labels = tmp_path / "sub-01_task-mi_labels.csv"
    raw = mne.io.RawArray(
        np.zeros((2, 400)), mne.create_info(["C3", "C4"], 100, "eeg"), first_samp=500
    )
    raw.save(eeg, verbose=False)
    labels.write_text(f"sample,label\n{start},left\n{end},right\n", encoding="utf-8")
    with closing(ApplicationService()) as service:
        dialog = _start_dialog(qtbot, service, eeg, label_sources=[str(labels)])
        _show_step(dialog, "Match Labels")
        dialog.resize(752, 680)
        qtbot.wait(0)
        placement = dialog.match.placement
        select_combo_data(placement.rule_label_field_combo, "label")
        placement.placement_method_buttons["time_field"].click()
        select_combo_data(placement.rule_time_model_combo, "sample_index")
        dialog.scroll_area.ensureWidgetVisible(placement.sample_index_origin_combo)
        qtbot.wait(0)
        viewport = dialog.scroll_area.viewport()
        for combo in (
            placement.sample_index_base_combo,
            placement.sample_index_origin_combo,
        ):
            assert combo.isVisible() and not combo.currentData()
            assert viewport.rect().contains(
                combo.mapTo(viewport, combo.rect().center())
            )
        assert placement.incomplete()
        select_combo_data(placement.sample_index_base_combo, base)
        assert placement.incomplete()
        select_combo_data(placement.sample_index_origin_combo, origin)
        assert not placement.incomplete()

        prior = dialog.get_result()["choices"]
        refreshed = open_review_dialog(
            qtbot,
            service,
            dialog.scan_result,
            choices=prior,
            initial_step="Match Labels",
        )
        placement = refreshed.match.placement
        assert placement.sample_index_base_combo.currentData() == base
        assert placement.sample_index_origin_combo.currentData() == origin
        editor = refreshed.match.event_value_editor
        for role, use in zip(
            editor.findChildren(QComboBox, "EventValueRoleSelector"),
            editor.findChildren(QComboBox, "EventValueUseSelector"),
            strict=True,
        ):
            select_combo_data(role, "stimulus")
            select_combo_data(use, "class")
        assert refreshed.next_button.isEnabled()
        select_combo_data(placement.sample_index_origin_combo, "")
        assert not refreshed.next_button.isEnabled()
        select_combo_data(placement.sample_index_origin_combo, origin)
        assert refreshed.next_button.isEnabled()
        if model == "seconds":
            select_combo_data(placement.rule_time_model_combo, model)
        choices = merge_interpretation_choices(prior, refreshed.get_result()["choices"])
        recipe = tmp_path / "sample.json"
        execute_ok(
            service,
            PreviewInterpretationCommand(choices=choices),
            ValidateInterpretationCommand(),
            ApplyInterpretationCommand(confirmed=True),
            SaveInterpretationRecipeCommand(str(recipe)),
        )
        (plan,) = json.loads(recipe.read_text(encoding="utf-8"))["label_carrier_plan"]
        assert plan["time_model"] == model
        assert plan.get("sample_index_base", "") == (
            base if model == "sample_index" else ""
        )
        assert plan.get("sample_index_origin", "") == (
            origin if model == "sample_index" else ""
        )
        with closing(ApplicationService()) as replay:
            execute_ok(
                replay,
                ReloadInterpretationRecipeCommand(str(recipe)),
                ValidateInterpretationCommand(),
                ApplyInterpretationCommand(confirmed=True),
            )
            for imported in (service, replay):
                events, _ = imported.study.preprocessed_data_list[0].get_event_list()
                np.testing.assert_array_equal(events[:, 0], expected)
                execute_ok(imported, CreateEpochCommand(t_min=0.0, t_max=0.25))
                epochs = imported.study.preprocessed_data_list[0].get_mne()
                np.testing.assert_array_equal(epochs.events[:, 0], expected)


def test_load_label_folder_rescan_selects_loaded_labels_for_matching(
    qtbot,
    monkeypatch,
    tmp_path: Path,
    request,
) -> None:
    eeg_file = tmp_path / "sub-01_task-mi_raw.fif"
    label_folder = tmp_path / "external-labels"
    label_file = label_folder / "sub-01_task-mi_labels.tsv"
    eeg_file.write_bytes(b"not loaded during interpretation scan")
    label_folder.mkdir()
    label_file.write_text(
        "onset\ttrial_type\n0.0\tleft\n1.0\tright\n",
        encoding="utf-8",
    )
    service = ApplicationService()
    request.addfinalizer(service.close)
    dialog = _start_dialog(qtbot, service, eeg_file)
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: str(label_folder),
    )

    _show_step(dialog, "Load Labels")
    dialog.labels.add_label_folder_btn.click()
    qtbot.wait(0)
    dialog.next_button.click()
    qtbot.wait(0)

    result = dialog.get_result()
    assert result["label_sources_changed"] is True
    assert result["resume_step"] == "Review Metadata"

    dialog = _start_dialog(
        qtbot,
        service,
        eeg_file,
        label_sources=[str(label_folder)],
    )
    assert str(label_file.resolve()) in dialog.scan_result.get("label_carriers", [])

    _show_step(dialog, "Match Labels")
    qtbot.wait(0)

    assert dialog.match.label_source_mode_combo.currentData() == "loaded_label_files"
    assert dialog.match.pairing_card.isVisibleTo(dialog)
    assert "1/1 EEG files paired" in dialog.match.pairing.summary.text()
    assert label_file.name in "\n".join(
        combo.currentText() for combo in dialog.match.pairing.selectors.values()
    )


@pytest.mark.parametrize("extension,delimiter", [("tsv", "\t"), ("csv", ",")])
def test_changing_label_field_requests_backend_repreview_at_match_labels(
    qtbot,
    tmp_path: Path,
    extension: str,
    delimiter: str,
) -> None:
    """Visible timestamp/field choices must survive real apply, epoch and replay.

    This drives the real widget and Commands, not the outer async coordinator.
    """
    eeg_file = tmp_path / "sub-01_task-mi_raw.fif"
    label_file = tmp_path / f"sub-01_task-mi_events.{extension}"
    raw = mne.io.RawArray(
        np.zeros((2, 400)), mne.create_info(["C3", "C4"], 100, "eeg"), first_samp=500
    )
    raw.save(eeg_file, overwrite=True, verbose=False)
    label_file.write_text(
        "\n".join(
            delimiter.join(row)
            for row in (
                ("onset", "trial_type", "value"),
                ("0.5", "stimulus", "left"),
                ("1.5", "stimulus", "right"),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    source_bytes = {path: path.read_bytes() for path in (eeg_file, label_file)}
    service = ApplicationService()
    dialog = _start_dialog(
        qtbot,
        service,
        eeg_file,
        label_sources=[str(label_file)],
    )

    _show_step(dialog, "Match Labels")
    # Editing a display title must preserve the backend refresh and resume target.
    dialog._step_titles[dialog.step_stack.currentIndex()] = "Assign classes"
    dialog.scroll_area.ensureWidgetVisible(
        dialog.match.placement.rule_label_field_combo
    )
    select_combo_data(dialog.match.placement.rule_label_field_combo, "value")
    qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)
    qtbot.wait(0)

    result = dialog.get_result()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert result["resume_step"] == "Match Labels"
    assert {
        choice["label_field"]
        for choice in result["choices"]["label_carrier_choices"].values()
    } == {"value"}
    try:
        refreshed = open_review_dialog(
            qtbot,
            service,
            dialog.scan_result,
            choices=result["choices"],
            initial_step="Match Labels",
            size=None,
        )
        qtbot.wait(0)
        editor = refreshed.match.event_value_editor
        assert editor is not None and editor.isVisibleTo(refreshed)
        values = [
            label.text()
            for label in editor.findChildren(QLabel, "DataImportValueDecisionValue")
        ]
        assert values == ["left", "right"]
        for role, use, name, expected in zip(
            editor.findChildren(QComboBox, "EventValueRoleSelector"),
            editor.findChildren(QComboBox, "EventValueUseSelector"),
            editor.findChildren(QLineEdit, "EventValueClassNameEditor"),
            ("A", "B"),
            strict=True,
        ):
            refreshed.scroll_area.ensureWidgetVisible(role)
            select_combo_data(role, "stimulus")
            select_combo_data(use, "class")
            replace_line_edit_text(name, expected)
            qtbot.keyClick(name, Qt.Key.Key_Tab)
        assert editor.is_complete()
        assert not service.study.loaded_data_list
        choices = refreshed.get_result()["choices"]
        recipe = tmp_path / "timestamp-recipe.json"
        execute_ok(
            service,
            PreviewInterpretationCommand(choices=choices),
            ValidateInterpretationCommand(),
            ApplyInterpretationCommand(confirmed=True),
            SaveInterpretationRecipeCommand(str(recipe)),
        )
        with closing(ApplicationService()) as replay:
            execute_ok(
                replay,
                ReloadInterpretationRecipeCommand(str(recipe)),
                ValidateInterpretationCommand(),
                ApplyInterpretationCommand(confirmed=True),
            )
            for imported in (service, replay):
                outcome = imported.execute(CreateEpochCommand(t_min=0.0, t_max=0.25))
                assert outcome.ok, outcome.message
                epochs = imported.study.preprocessed_data_list[0].get_mne()
                assert isinstance(epochs, mne.BaseEpochs)
                np.testing.assert_array_equal(epochs.events[:, 0], [550, 650])
                names = {value: key for key, value in epochs.event_id.items()}
                assert [names[row[2]] for row in epochs.events] == ["A", "B"]
        assert {path: path.read_bytes() for path in source_bytes} == source_bytes
    finally:
        service.close()


def test_import_busy_tracks_new_publication_without_disabling_cancel(
    qtbot, tmp_path: Path
) -> None:
    """Render the imported capability before releasing the original busy lease."""
    from tests.integration.data_interpretation_support import (
        import_recording_through_interpretation,
    )

    host, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(host.study)
    coordinator = panel.action_handler._data_interpretation
    sidebar = panel.sidebar
    assert not sidebar.chan_select_btn.isEnabled()
    sidebar.import_cancel_btn.setEnabled(True)
    source_path = tmp_path / "busy-render_raw.fif"
    mne.io.RawArray(
        np.zeros((2, 256)),
        mne.create_info(["C3", "C4"], sfreq=128, ch_types="eeg"),
        verbose=False,
    ).save(source_path, overwrite=True, verbose=False)

    coordinator.surface.set_busy(True)
    try:
        assert sidebar.import_cancel_btn.isEnabled()
        assert not sidebar.import_btn.isEnabled()
        assert not panel.table.isEnabled()
        assert import_recording_through_interpretation(service, source_path).ok
        publication = service.get_view_publication()
        assert publication.effective_capabilities.get("preprocess").enabled
        qtbot.waitUntil(
            lambda: panel._last_application_revision == publication.revision,
            timeout=3_000,
        )
        assert sidebar.import_cancel_btn.isEnabled()
        assert all(
            not button.isEnabled()
            for button in sidebar._action_buttons
            if button is not sidebar.import_cancel_btn
        )
        assert not panel.table.isEnabled()
    finally:
        coordinator.surface.set_busy(False)
        runtime.close()

    assert sidebar.chan_select_btn.isEnabled()
    assert sidebar.import_btn.isEnabled()
    assert panel.table.isEnabled()
    assert sidebar.import_cancel_btn.isEnabled()


@pytest.mark.parametrize("save", [False, True], ids=["cancel", "save-reload"])
def test_import_recipe_picker_preserves_actual_import(
    qtbot, tmp_path, monkeypatch, allow_real_modals, save
):
    from scripts.validation.training_evidence_fixture import (
        write_training_ready_raw_fif,
    )
    from tests.integration.ui.data_import_wizard_harness import (
        SuggestedLabelWizardDriver,
        install_file_chooser,
    )
    from tests.integration.ui.modal_helpers import answer_dialogs, visible_modal_dialog
    from XBrainLab.ui.async_command_runner import application_command_registry

    source = write_training_ready_raw_fif(tmp_path / "subject-1_raw.fif")
    path = tmp_path / "實驗 1.json"
    install_file_chooser(monkeypatch, source)
    picks = []

    def choose_recipe(*_):
        picks.append(True)
        return (str(path) if save else ""), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_recipe)
    host, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(host.study)

    def review():
        modal = visible_modal_dialog()
        if (
            isinstance(modal, DataInterpretationPreviewDialog)
            and modal.apply_button.isVisible()
            and not modal.review.save_recipe_check.isChecked()
        ):
            modal.review.save_recipe_check.click()
        return modal

    with closing(runtime):
        driver = SuggestedLabelWizardDriver(review)
        driver.start()
        try:
            panel.sidebar.import_btn.click()
            qtbot.waitUntil(
                lambda: bool(driver.errors)
                or (
                    bool(picks)
                    and application_command_registry().active_count(panel) == 0
                ),
                timeout=10000,
            )
            assert not driver.errors
        finally:
            driver.stop()
        assert picks == [True]
        assert service.get_state().raw.count == 1
        assert path.is_file() if save else not path.exists()
        assert service.get_state().interpretation.has_recipe is save
        execute_ok(service, CreateEpochCommand(t_min=0, t_max=1))
        expected = host.study.epoch_data
        assert expected is not None
    if not save:
        return

    def confirm(dialog):
        while dialog.step_stack.currentIndex() < dialog.step_stack.count() - 1:
            index = dialog.step_stack.currentIndex()
            dialog.next_button.click()
            assert dialog.step_stack.currentIndex() == index + 1
        dialog.review.save_recipe_check.setChecked(False)
        assert dialog.apply_button.isEnabled()
        dialog.apply_button.click()

    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    restored, panel, runtime = build_dataset_panel(qtbot)
    service = get_application_service(restored.study)
    with closing(runtime):
        # Reload opens the wizard, then shows the revalidated choices for approval.
        with answer_dialogs(
            (DataInterpretationPreviewDialog, confirm),
            (DataInterpretationPreviewDialog, confirm),
            expected_result=None,
        ):
            panel.sidebar.reload_recipe_btn.click()
            qtbot.waitUntil(
                lambda: service.get_state().raw.count == 1
                and application_command_registry().active_count(panel) == 0,
                timeout=10000,
            )
        execute_ok(service, CreateEpochCommand(t_min=0, t_max=1))
        replay = restored.study.epoch_data
        assert replay.label_map == expected.label_map
        for field in ("data", "label", "subject", "session"):
            np.testing.assert_array_equal(
                getattr(replay, field), getattr(expected, field)
            )
