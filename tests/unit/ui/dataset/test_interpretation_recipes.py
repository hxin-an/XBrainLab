"""Saving, reloading and remapping recipes across worker boundaries."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import call

import mne
import numpy as np
import pytest
from PyQt6 import QtWidgets

from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    ChangedState,
    CommandName,
    CommandResult,
    ErrorType,
    ReloadInterpretationRecipeCommand,
    SaveInterpretationRecipeCommand,
)
from XBrainLab.backend.application.capabilities import (
    CapabilityPolicy,
    CommandCapability,
)
from XBrainLab.backend.load_data.metadata import (
    file_metadata_from_dict,
    metadata_for_file,
)
from XBrainLab.backend.load_data.recipe import (
    ImportRecipe,
    choices_from_import_recipe,
    load_import_recipe,
)
from XBrainLab.ui import application_capabilities
from XBrainLab.ui.async_command_runner import application_command_registry
from XBrainLab.ui.components.modal_presentation import AlertSeverity
from XBrainLab.ui.dialogs.dataset import (
    data_interpretation_preview_dialog,
)
from XBrainLab.ui.interaction_outcome import (
    InteractionCompletionStatus,
    InteractionStatus,
)

from .interpretation_support import (
    _answer_resource_question,
    _apply_review,
    _command_replies,
    _confirmed_retry,
    _publish_review,
    _record_handoff,
    _resource_confirmation_result,
    _review_publication,
    _save_reviewed_recipe,
    _success_result,
    _use_preview_dialog,
)


@pytest.mark.parametrize(
    (
        "completion_point",
        "identity_changes",
        "retry_stales",
        "expected_offsets",
    ),
    [
        pytest.param(
            "before-chooser", True, False, [], id="replacement-before-chooser"
        ),
        pytest.param("chooser", False, False, [0, 1], id="completion-during-chooser"),
        pytest.param(
            "admission", False, False, [0, 1], id="completion-before-admission"
        ),
        pytest.param("admission", True, False, [0], id="interpretation-change-blocks"),
        pytest.param("admission", False, True, [0, 1], id="second-stale-stops"),
    ],
)
@pytest.mark.parametrize("handoff", [False, True])
def test_chained_recipe_save_retries_only_same_interpretation_after_stale(
    handler,
    qtbot,
    modal_alerts,
    monkeypatch,
    handoff,
    completion_point,
    identity_changes,
    retry_stales,
    expected_offsets,
):
    """The chooser and worker may both race a BIDS montage update."""
    current = _publish_review(
        handler,
        candidate_id="candidate-1",
        interpretation_id="interpretation-1",
        montage_preparation_state="pending",
    )
    initial = current.generation

    def finish_montage():
        return _publish_review(
            handler,
            scan_id="scan-2" if identity_changes else "scan-1",
            candidate_id="candidate-2" if identity_changes else "candidate-1",
            interpretation_id="interpretation-2"
            if identity_changes
            else "interpretation-1",
            montage_preparation_state="ready",
        )

    save_generations = []
    saved_paths = []
    recipe = "/tmp/import_recipe.json"

    chooser_calls = 0

    def choose(*_args, **_kwargs):
        nonlocal chooser_calls
        chooser_calls += 1
        if completion_point == "chooser":
            finish_montage()
        return recipe, ""

    def execute(command, *, expected_publication_generation, **_kwargs):
        if isinstance(command, ApplyInterpretationCommand):
            assert expected_publication_generation == initial
            if completion_point == "before-chooser":
                finish_montage()
            return _success_result(
                "apply_interpretation",
                applied_interpretation={"interpretation_id": "interpretation-1"},
            )
        assert isinstance(command, SaveInterpretationRecipeCommand)
        assert command.recipe_path == recipe
        save_generations.append(expected_publication_generation)
        if completion_point == "admission":
            finish_montage()
        current = service.get_view_publication()
        if expected_publication_generation != current.generation or retry_stales:
            return CommandResult.failure_result(
                command_name="save_interpretation_recipe",
                message="Workflow state changed while this confirmed action was pending.",
                state=current.state,
                changed_state=ChangedState(),
                error_type=ErrorType.PRECONDITION,
                recoverable=True,
                diagnostics={"stale_publication": True},
            )
        saved_paths.append(command.recipe_path)
        return _success_result("save_interpretation_recipe")

    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", choose)
    service = handler.panel.application_runtime.existing_service()
    monkeypatch.setattr(service, "_execute_command", execute)
    with _record_handoff(
        "bids-recipe-save-retry", "apply_interpretation", enabled=handoff
    ) as terminal:
        outcome = _apply_review(handler, initial, save_recipe=True)

    assert outcome.status is InteractionStatus.ACCEPTED
    qtbot.waitUntil(
        lambda: (bool(modal_alerts) or bool(saved_paths))
        and application_command_registry().active_count(handler.panel) == 0
    )
    assert len(terminal) == int(handoff)
    assert chooser_calls == int(completion_point != "before-chooser")
    assert save_generations == [initial + offset for offset in expected_offsets]
    if identity_changes or retry_stales:
        assert not saved_paths
        [alert] = modal_alerts
        assert alert[1:3] == (AlertSeverity.WARNING, "Review Recipe Save Again")
    else:
        assert saved_paths == [recipe]
        if handoff:
            assert terminal[0].status is InteractionCompletionStatus.COMPLETED
        assert not modal_alerts


def test_save_recipe_keeps_gui_responsive_until_worker_finishes(
    handler,
    qtbot,
    monkeypatch,
    paused_worker,
):
    hold_worker, resume_after_heartbeat = paused_worker

    recipe = "/tmp/import_recipe.json"
    generation = _publish_review(handler, interpretation_id="applied").generation
    commands = _command_replies(
        monkeypatch,
        handler,
        _success_result("save_interpretation_recipe"),
        pause_last=hold_worker,
    )
    monkeypatch.setattr(
        QtWidgets.QFileDialog,
        "getSaveFileName",
        lambda *_args: (recipe, ""),
    )

    _save_reviewed_recipe(handler)
    registry = application_command_registry()
    resume_after_heartbeat(lambda: registry.active_count(handler.panel) == 0)
    qtbot.waitUntil(lambda: registry.active_count(handler.panel) == 0)
    assert commands == [
        call(
            SaveInterpretationRecipeCommand(recipe),
            expected_publication_generation=generation,
        )
    ]


@pytest.mark.parametrize("warning", [False, True], ids=["slow", "confirmed-retry"])
def test_reload_recipe_resumes_once_after_worker_finishes(
    handler,
    qtbot,
    monkeypatch,
    paused_worker,
    warning,
    dismissed_previews,
):
    resource_questions = _answer_resource_question(monkeypatch)
    recipe = "/tmp/import_recipe.json"
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: (recipe, "")
    )
    hold, resume_after_heartbeat = paused_worker
    initial = ReloadInterpretationRecipeCommand(recipe)
    receipt = "reload-receipt-1"
    scan = {
        "scan_id": "scan-1",
        "source_path": "/tmp/rest.fif",
        "source_hint": "file",
        "label_sources": [],
    }
    choices = {"skip_labels": True}
    decision = {"candidate_id": "candidate-1", "decision": "safe"}
    success = _success_result(
        initial.name.value,
        scan_result=scan,
        preview={"summary": "rest"},
        candidate={"candidate_id": "candidate-1", "choices": choices},
        validation_decision=decision,
    )
    replies = [success]
    if warning:
        replies.insert(
            0, _resource_confirmation_result(receipt, command_name=initial.name.value)
        )
    generation = _publish_review(handler, candidate_id="candidate-1").generation
    commands = _command_replies(
        monkeypatch,
        handler,
        *replies,
        pause_last=hold,
    )
    handler.reload_interpretation_recipe()
    resume_after_heartbeat(lambda: bool(dismissed_previews))
    qtbot.waitUntil(lambda: bool(dismissed_previews))
    qtbot.waitUntil(
        lambda: application_command_registry().active_count(handler.panel) == 0
    )
    assert dismissed_previews == [(scan, {"summary": "rest"}, decision, choices, "")]
    expected = [call(initial, expected_publication_generation=generation)]
    if warning:
        assert resource_questions == [("Dataset Resource Check", "Continue")]
        confirmed = _confirmed_retry(initial, receipt)
        expected.append(call(confirmed, expected_publication_generation=generation))
    else:
        assert not resource_questions
    assert commands == expected


@contextmanager
def _reloaded_recipe(qtbot, monkeypatch, path, dialog_type):
    """Load a recipe in the real dataset panel, closing its runtime on every exit."""
    from tests.integration.ui.data_import_wizard_harness import build_dataset_panel

    host, panel, runtime = build_dataset_panel(qtbot)
    with closing(runtime):
        _use_preview_dialog(monkeypatch, dialog_type)
        monkeypatch.setattr(
            QtWidgets.QFileDialog, "getOpenFileName", lambda *_: (str(path), "")
        )
        panel.action_handler.reload_interpretation_recipe()
        yield host, runtime


def test_restore_labels_in_skipped_recipe_reopens_original_source_before_apply(
    qtbot, monkeypatch, tmp_path: Path, rest_eeg
) -> None:
    eeg = rest_eeg
    source = eeg.parent
    events = source / "sub-01_task-rest_events.tsv"
    events.write_text("onset\ttrial_type\n0.25\tleft\n", encoding="utf-8")
    recipe_path = tmp_path / "skipped.json"
    ImportRecipe(
        recipe_id="rest-recipe",
        interpretation_id="previous-import",
        source_path=str(source),
        source_kind="folder",
        selected_eeg_files=[str(eeg)],
        metadata=[
            file_metadata_from_dict({"file": str(eeg), "run": {"override": "7"}})
        ],
        skip_labels=True,
    ).write_json(str(recipe_path))
    reviews = []

    class Review(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self) -> int:
            step = self._step_titles[self.step_stack.currentIndex()]
            reviews.append((step, self.scan_result))
            if len(reviews) == 1:
                self._go_to_step(self._step_titles.index("Load Labels"))
                self.labels.skip_labels_btn.click()
            else:
                self.reject()
            return self.result()

    with _reloaded_recipe(qtbot, monkeypatch, recipe_path, Review) as (host, runtime):
        qtbot.waitUntil(lambda: len(reviews) == 2, timeout=5000)

        assert len(reviews) == 2
        (_, skipped_scan), (step, restored_scan) = reviews
        assert skipped_scan["label_carriers"] == []
        assert restored_scan["scan_id"] != skipped_scan["scan_id"]
        assert step == "Load Labels"
        restored = runtime.get_interpretation_review()
        assert restored["choices"]["recipe_id"] == "rest-recipe"
        assert restored["choices"]["selected_eeg_files"] == [str(eeg)]
        assert restored["choices"]["metadata_overrides"][eeg.name]["run"] == "7"
        assert not restored["choices"].get("skip_labels")
        assert Path(restored["source_path"]) == source
        assert str(events) in restored["scan_result"]["label_carriers"]
        assert not host.study.loaded_data_list


def test_same_named_recordings_keep_independent_subjects_through_review_and_recipe(
    qtbot, monkeypatch, tmp_path
):
    from XBrainLab import Session

    source = tmp_path / "recordings"
    raw = mne.io.RawArray(
        np.zeros((1, 128)), mne.create_info(["Cz"], 128, "eeg"), verbose=False
    )
    metadata = []
    for name in ("first", "second"):
        file = source / name / "rest_raw.fif"
        file.parent.mkdir(parents=True)
        raw.save(file, verbose=False)
        row = metadata_for_file(file, source, "folder")
        metadata.append(
            replace(
                row,
                subject=replace(
                    row.subject, value=name, override=name, source="user_override"
                ),
                session=replace(
                    row.session,
                    value="visit-1",
                    override="visit-1",
                    source="user_override",
                ),
            )
        )
    recipe = tmp_path / "same-name.json"
    ImportRecipe(
        recipe_id="same-name",
        interpretation_id="previous",
        source_path=str(source),
        source_kind="folder",
        selected_eeg_files=[row.file for row in metadata],
        skip_labels=True,
        metadata=metadata,
    ).write_json(str(recipe))

    observed = []

    class Review(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self):
            self._go_to_step(self._step_titles.index("Review Metadata"))
            subjects = []
            for i in range(self.file_tree.topLevelItemCount()):
                row = self.file_tree.topLevelItem(i)
                assert row is not None
                assert row.text(0) == "rest_raw.fif"
                subjects.append(row.text(1))
                if row.text(1) == "second":
                    row.setText(1, "updated")
            observed.append(subjects)
            self._go_to_step(self._step_titles.index("Review and Import"))
            self.review.save_recipe_check.setChecked(False)
            self.apply_button.click()
            return self.result()

    with _reloaded_recipe(qtbot, monkeypatch, recipe, Review) as (host, runtime):
        qtbot.waitUntil(
            lambda: len(host.study.loaded_data_list) == 2
            and application_command_registry().active_count(host.dataset_panel) == 0,
            timeout=7000,
        )
        assert sorted(observed[0]) == ["first", "second"]
        assert {raw.get_subject_name() for raw in host.study.loaded_data_list} == {
            "first",
            "updated",
        }
        output = tmp_path / "edited.json"
        assert runtime.execute(
            SaveInterpretationRecipeCommand(recipe_path=str(output))
        ).ok
        assert [raw.get_session_name() for raw in host.study.loaded_data_list] == [
            "visit-1",
            "visit-1",
        ]
        with closing(Session()) as replay:
            replay.load_recipe(output, confirmed=True)
            assert {
                (raw.get_subject_name(), raw.get_session_name())
                for raw in replay.study.loaded_data_list
            } == {("first", "visit-1"), ("updated", "visit-1")}
        choices = choices_from_import_recipe(load_import_recipe(output))
        assert {
            key: fields["subject"]
            for key, fields in choices["metadata_overrides"].items()
        } == {metadata[0].file: "first", metadata[1].file: "updated"}


@pytest.mark.parametrize("accept_replacement", [False, True])
def test_recipe_remap_requires_review_of_replacement_before_import(
    qtbot, monkeypatch, tmp_path, rest_eeg, accept_replacement
):
    eeg = rest_eeg
    source = eeg.parent
    previous_eeg = str(source / "missing_raw.fif")
    recipe = tmp_path / "remap.json"
    ImportRecipe(
        recipe_id="moved",
        interpretation_id="previous",
        source_path=str(source),
        source_kind="folder",
        selected_eeg_files=[previous_eeg],
        skip_labels=True,
    ).write_json(str(recipe))

    reviews = []

    class Review(data_interpretation_preview_dialog.DataInterpretationPreviewDialog):
        def exec(self):
            reviews.append(self.decision)
            if len(reviews) == 1:
                self._go_to_step(self._step_titles.index("Review and Import"))
                selector = next(iter(self.review._eeg_file_remap_widgets.values()))
                assert Path(selector.currentData()) == eeg
                assert self.apply_button.text() == "Apply Remap"
                assert self.apply_button.isEnabled()
                self.apply_button.click()
            else:
                assert (
                    self._step_titles[self.step_stack.currentIndex()]
                    == "Review and Import"
                )
                assert not host.study.loaded_data_list
                assert self.preview["selected_eeg_files"] == [str(eeg)]
                if accept_replacement:
                    assert self.apply_button.isEnabled()
                    self.apply_button.click()
                else:
                    self.reject()
            return self.result()

    with _reloaded_recipe(qtbot, monkeypatch, recipe, Review) as (host, runtime):
        qtbot.waitUntil(
            lambda: len(reviews) >= 2 or bool(host.study.loaded_data_list), timeout=5000
        )
        assert len(reviews) == 2
        assert reviews[0] == "blocked"
        assert reviews[1] in {"safe", "needs_confirmation"}
        if accept_replacement:
            qtbot.waitUntil(lambda: bool(host.study.loaded_data_list), timeout=5000)
            assert [
                Path(raw.get_filepath()) for raw in host.study.loaded_data_list
            ] == [eeg]
        else:
            assert not host.study.loaded_data_list
            assert runtime.get_interpretation_review()["choices"]["eeg_file_remap"] == {
                previous_eeg: str(eeg)
            }


@pytest.mark.parametrize("action", ["save", "reload", "blocked_reload"])
def test_recipe_requires_review_before_chooser_and_dispatch(
    handler, review_service, modal_alerts, monkeypatch, action
):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Missing review must block both chooser and dispatch")

    # Save has an applied interpretation but no capability. Reload loses
    # the entire publication before it can read a review context.
    publication = None
    if action == "save":
        publication = replace(
            _review_publication(interpretation_id="applied"),
            capabilities=CapabilityPolicy({}),
        )
    elif action == "blocked_reload":
        name = CommandName.RELOAD_INTERPRETATION_RECIPE
        capability = CommandCapability(
            name, enabled=False, reasons=["Recipe reload is unavailable."]
        )
        publication = replace(
            _review_publication(),
            capabilities=CapabilityPolicy({name.value: capability}),
        )
    monkeypatch.setattr(review_service, "get_view_publication", lambda: publication)
    method = "getSaveFileName" if action == "save" else "getOpenFileName"
    monkeypatch.setattr(QtWidgets.QFileDialog, method, unexpected)
    monkeypatch.setattr(
        application_capabilities, "execute_application_command_async", unexpected
    )

    if action == "save":
        _save_reviewed_recipe(handler)
    else:
        handler.reload_interpretation_recipe()
    [alert] = modal_alerts
    assert alert[1] is AlertSeverity.WARNING
    if action != "save":
        assert alert[2] == "Recipe Reload Blocked"
        assert alert[3] == (
            "Recipe reload is unavailable."
            if publication is not None
            else "Data interpretation availability is unavailable right now."
        )
