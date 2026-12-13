from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QTreeWidget

from scripts.validation.fetch_public_eeg_fixtures import resolve_public_fixture_dir
from scripts.validation.report_data_interpretation_format_matrix import (
    FORMAT_CASES,
    FormatCase,
    _write_case_fixture,
)
from tests.integration.data_interpretation_support import execute_ok
from tests.integration.ui.data_import_wizard_harness import (
    PUBLIC_BIDS_EEG,
    PUBLIC_BIDS_EVENTS,
    PUBLIC_BIDS_ROOT,
    STEP_TITLES,
    open_review_dialog,
    visible_step_text,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ScanSourceCommand,
)
from XBrainLab.backend.study import Study
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)


@pytest.mark.parametrize(
    ("source", "expected_format"),
    [
        pytest.param(
            resolve_public_fixture_dir() / "scan41_short.cnt",
            "Neuroscan CNT",
            marks=pytest.mark.optional_public_fixture,
        ),
        (
            Path(__file__).resolve().parents[2]
            / "fixtures/data/multiformat/A01T-mini-real.bdf",
            "BDF",
        ),
    ],
)
def test_real_recording_format_warning_reaches_eeg_review_row(
    qtbot, source: Path, expected_format: str
) -> None:
    if not source.is_file():
        pytest.skip(f"Required local recording fixture is unavailable: {source.name}")
    service = ApplicationService()
    try:
        scan = execute_ok(service, ScanSourceCommand(str(source), source_hint="file"))
        dialog = open_review_dialog(
            qtbot,
            service,
            scan.diagnostics["scan_result"],
            choices={"skip_labels": True},
        )
        dialog._go_to_step(dialog._step_titles.index("Review and Import"))
        summary = dialog._review_summary_value_labels["EEG data"]
        qtbot.waitUntil(summary.isVisible)
        scroll = dialog.scroll_area
        scroll.ensureWidgetVisible(summary)
        viewport = scroll.viewport()
        assert viewport.rect().contains(
            summary.mapTo(viewport, summary.rect().center())
        )
        assert source.name in summary.text()
        assert expected_format in summary.toolTip()
        assert summary.accessibleDescription() == summary.toolTip()
        if expected_format == "Neuroscan CNT":
            assert "ANT Neuro CNT is not supported" in summary.toolTip()
        else:
            assert "review annotation roles" in " ".join(summary.toolTip().split())
        assert service.get_view_publication().state.raw.count == 0
        dialog.close()
    finally:
        service.close()


@pytest.mark.parametrize("case", FORMAT_CASES, ids=lambda case: case.case_id)
def test_data_import_wizard_opens_all_steps_for_format_matrix(
    qtbot,
    tmp_path: Path,
    case: FormatCase,
    request,
) -> None:
    """Every supported format-boundary case should survive the real wizard shell."""

    case_dir = tmp_path / case.case_id
    _write_case_fixture(case_dir, case)
    source_path = case_dir / case.source_entry
    service = ApplicationService(Study())

    request.addfinalizer(service.close)
    scan = execute_ok(
        service, ScanSourceCommand(str(source_path), source_hint=case.source_hint)
    )
    dialog = open_review_dialog(
        qtbot,
        service,
        scan.diagnostics["scan_result"],
        expected_decision=case.expected_validation,
    )
    qtbot.wait(0)

    for step_title in STEP_TITLES:
        dialog._go_to_step(dialog._step_titles.index(step_title))
        qtbot.wait(0)

        assert dialog.cancel_button.isVisibleTo(dialog)
        assert dialog.back_button.isVisibleTo(dialog)
        assert visible_step_text(dialog).strip()
        assert _nested_tree_scrollbars_are_disabled(dialog)

        if step_title == "Review and Import":
            assert dialog.apply_button.isVisibleTo(dialog)
            assert not dialog.next_button.isVisibleTo(dialog)
        else:
            assert dialog.next_button.isVisibleTo(dialog)
            assert step_title in dialog._step_titles

    assert "Found" in str(dialog.preview.get("summary", ""))


@pytest.mark.optional_public_fixture
def test_public_bids_wizard_completes_through_visible_next_and_apply_buttons(
    qtbot,
    request,
) -> None:
    """A downloaded public BIDS source must survive the user-facing click path."""
    if not PUBLIC_BIDS_EEG.exists():
        pytest.skip(
            "MNE-BIDS tiny fixture not downloaded; run "
            "scripts/validation/fetch_public_eeg_fixtures.py first."
        )

    choices = {
        "selected_eeg_files": [str(PUBLIC_BIDS_EEG)],
        "label_carrier_choices": {
            str(PUBLIC_BIDS_EVENTS): {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
                "time_model": "seconds",
                "placement_method": "interval",
            }
        },
    }
    service = ApplicationService(Study())
    request.addfinalizer(service.close)
    scan = execute_ok(
        service, ScanSourceCommand(str(PUBLIC_BIDS_ROOT), source_hint="bids")
    )
    dialog = open_review_dialog(
        qtbot,
        service,
        scan.diagnostics["scan_result"],
        choices=choices,
        expected_decision="blocked",
    )
    qtbot.wait(0)

    assert dialog.step_stack.currentIndex() == 0
    for expected_index, expected_title in enumerate(STEP_TITLES[1:4], start=1):
        assert dialog.next_button.isVisibleTo(dialog)
        qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)
        qtbot.wait(0)
        assert dialog.step_stack.currentIndex() == expected_index
        assert dialog._step_titles[expected_index] == expected_title
        assert visible_step_text(dialog).strip()
        assert _nested_tree_scrollbars_are_disabled(dialog)
        if expected_title == "Match Labels":
            editor = dialog.event_value_editor
            assert editor is not None
            assert editor.unresolved_values() == [
                "show_stimulus",
                "start_experiment",
            ]
            editor.set_value_decision(
                "show_stimulus",
                role="stimulus",
                use="class",
                class_name="Stimulus",
            )
            editor.set_value_decision(
                "start_experiment",
                role="system",
                use="ignore",
            )
            assert editor.is_complete()

    # Match Labels changed the blocked draft.  The production coordinator
    # receives this accepted handoff, re-previews/validates it, and opens a
    # fresh Review rather than advancing the stale dialog directly to Apply.
    assert dialog.next_button.isEnabled()
    qtbot.mouseClick(dialog.next_button, Qt.MouseButton.LeftButton)
    qtbot.wait(0)
    assert dialog.result() == QDialog.DialogCode.Accepted

    dialog_result = dialog.get_result()
    # ``confirmed`` reflects the dialog's semantic projection; the coordinator
    # must use the explicit resume step to prevent that stale confirmation from
    # applying the changed draft.
    assert dialog_result["resume_step"] == "Review and Import"
    reviewed_choices = {
        **choices,
        **dict(dialog_result.get("choices") or {}),
    }
    fresh_dialog = open_review_dialog(
        qtbot,
        service,
        scan.diagnostics["scan_result"],
        choices=reviewed_choices,
        expected_decision="safe",
        initial_step="Review and Import",
    )
    qtbot.wait(0)
    assert fresh_dialog.step_stack.currentIndex() == 4
    assert fresh_dialog.decision == "safe"
    assert fresh_dialog.apply_button.isEnabled()
    qtbot.mouseClick(fresh_dialog.apply_button, Qt.MouseButton.LeftButton)
    qtbot.wait(0)
    assert fresh_dialog.result() == QDialog.DialogCode.Accepted
    applied = service.execute(ApplyInterpretationCommand(confirmed=True))
    assert applied.ok, applied.message
    assert applied.state.raw.files == [PUBLIC_BIDS_EEG.name]
    assert applied.state.interpretation.epoch_handoff["label_source"] == ("bids_events")


def _nested_tree_scrollbars_are_disabled(
    dialog: DataInterpretationPreviewDialog,
) -> bool:
    return all(
        tree.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        for tree in dialog.findChildren(QTreeWidget)
    )
