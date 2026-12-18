from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from scripts.validation.capture_human_like_product_walkthrough import (
    RECIPE_ARTIFACT,
    _redact_capture_source,
    sanitize_path,
    walkthrough_recipe_source,
)
from scripts.validation.human_like_walkthrough.data_interpretation import (
    _select_trial_type_role,
    apply_review_choices,
    pairing_rows,
    review_summary_rows,
    table_state,
    tree_rows,
    write_synthetic_raw_fif,
)
from XBrainLab.ui.dialogs.dataset.data_interpretation_preview_dialog import (
    DataInterpretationPreviewDialog,
)


def test_overlapping_captures_preserve_only_the_saved_recipes_inputs(tmp_path):
    ready = Barrier(2, timeout=30)

    def capture(label, keep_recipe):
        with walkthrough_recipe_source(tmp_path / "capture") as source_dir:
            eeg = write_synthetic_raw_fif(source_dir, (f"0.1\t0.2\t{label}",))
            ready.wait()
            assert (
                (source_dir / "events.tsv").read_text().splitlines()[-1].endswith(label)
            )
            if keep_recipe:
                (source_dir.parent / RECIPE_ARTIFACT).write_text(
                    json.dumps({"source_path": str(eeg)})
                )
            return eeg

    with ThreadPoolExecutor(max_workers=2) as pool:
        kept = pool.submit(capture, "left", True)
        transient = pool.submit(capture, "right", False)
        left, right = kept.result(), transient.result()
    assert left.parent != right.parent
    assert not right.parent.parent.exists()
    recipe = json.loads((left.parent.parent / RECIPE_ARTIFACT).read_text())
    assert Path(recipe["source_path"]).is_file()
    assert (left.parent / "events.tsv").read_text().splitlines()[-1].endswith("left")


def test_source_projection_preserves_artifact_paths_and_scrubs_nested_fixture_keys(
    tmp_path,
):
    with walkthrough_recipe_source(tmp_path / "capture") as source_dir:
        eeg = source_dir / "one_raw.fif"
        screenshot = str(tmp_path / "capture" / "screen.png")
        payload = {
            "screenshots": {"screen": screenshot},
            "review": {sanitize_path(str(eeg)): eeg.as_posix()},
            "failure_reason": f"failed copying {source_dir.parent / 'recipe.tmp'} for {eeg}",
        }
        clean = _redact_capture_source(payload, source_dir)
        assert clean["screenshots"]["screen"] == screenshot
        assert source_dir.parent.name not in json.dumps(clean)
        assert list(clean["review"].values()) == ["<walkthrough_source>/one_raw.fif"]
        assert "<walkthrough_source>" in clean["failure_reason"]
        assert "<walkthrough_recipe_bundle>" in clean["failure_reason"]


_LABEL_PATH = "/tmp/source/events.tsv"
_RUN_1 = "/tmp/source/sub-01_task-mi_run-1_raw.fif"
_RUN_2 = "/tmp/source/sub-01_task-mi_run-2_raw.fif"


def _review_dialog(
    qtbot, files, preview, *, label=_LABEL_PATH, decision="blocked", actions=None
):
    dialog = DataInterpretationPreviewDialog(
        parent=None,
        scan_result={
            "source_path": "/tmp/source",
            "eeg_files": files,
            "label_carriers": [label],
        },
        preview=preview,
        validation_decision={
            "decision": decision,
            **({"action_items": actions} if actions else {}),
        },
    )
    qtbot.addWidget(dialog)
    return dialog


@pytest.mark.parametrize("only_second_selected", [False, True])
def test_apply_review_choices_only_changes_visible_matching_controls(
    qtbot, only_second_selected
):
    preview: dict[str, object] = {
        "event_roles": {"trial_type": "class label candidate"}
    }
    if only_second_selected:
        preview["selected_eeg_files"] = [_RUN_2]
    dialog = _review_dialog(
        qtbot, [_RUN_1, _RUN_2], preview, decision="needs_confirmation"
    )
    tree = dialog.match.internal.event_tree
    assert tree.topLevelItemCount() == 1
    role_item = tree.topLevelItem(0)
    assert role_item is not None
    assert role_item.toolTip(0) == "Source event field: trial_type"
    assert role_item.text(0) == "Trial type"
    role_selector = dialog.match.internal.event_tree.itemWidget(role_item, 2)
    assert isinstance(role_selector, QComboBox)
    assert role_selector.currentData() == "class label candidate"

    apply_review_choices(dialog)

    visible_selector = dialog.match.pairing.selectors[Path(_RUN_2).name]
    assert isinstance(visible_selector, QComboBox)
    assert visible_selector.currentData() == _LABEL_PATH
    expected_rows = [["sub-01_task-mi_run-2_raw.fif", "events.tsv", "Needs setup"]]
    if not only_second_selected:
        expected_rows.insert(
            0, ["sub-01_task-mi_run-1_raw.fif", "Choose label file", "Needs label"]
        )
    assert pairing_rows(dialog) == expected_rows
    choices = dialog.get_result()["choices"]
    label_choice = choices["label_carrier_choices"][_LABEL_PATH]
    if only_second_selected:
        assert "target_file" not in label_choice
    else:
        assert Path(label_choice["target_file"]).name == Path(_RUN_2).name
    assert choices.get("selected_eeg_files") is None
    # Reapplying the fixture preserves the actual selection and submitted choices.
    apply_review_choices(dialog)
    assert dialog.get_result()["choices"] == choices
    assert pairing_rows(dialog) == expected_rows
    if only_second_selected:
        assert dialog.preview["selected_eeg_files"] == [_RUN_2]
    assert role_selector.currentData() == "class label candidate"
    assert ["Trial type", "event use", "Class label candidate"] in tree_rows(
        dialog.match.internal.event_tree
    )
    assert dialog.get_result()["choices"].get("event_roles", {}) == {}


def test_trial_type_role_uses_source_identity_over_display_text(qtbot):
    dialog = _review_dialog(
        qtbot,
        [_RUN_2],
        {"event_roles": {"trial_type": "ignored", "response": "ignored"}},
    )
    tree = dialog.match.internal.event_tree
    source, other = tree.topLevelItem(0), tree.topLevelItem(1)
    assert source is not None and other is not None
    other.setText(0, "trial_type")
    _select_trial_type_role(tree)
    assert tree_rows(tree) == [
        ["Trial type", "event use", "Class cue"],
        ["trial_type", "event use", "Ignored"],
    ]


_CLASS_NAMES = {"left": "Left hand", "right": "Right hand"}


def _event_review(qtbot, suggestions, *, count, raw_file, carrier, selected=False):
    decisions = {
        value: {
            "role": "unknown",
            "keep_event": None,
            "use_as_class": None,
            "suggested_name": name,
            "decision": "unresolved",
            "count": count,
        }
        for value, name in suggestions.items()
    }
    label = {
        "path": _LABEL_PATH,
        "name": "events.tsv",
        "selected_label_field": "trial_type",
        "value_decisions": decisions,
        **carrier,
    }
    preview = {"label_carrier_preview": [label]}
    if selected:
        preview["selected_eeg_files"] = [raw_file]
    return _review_dialog(qtbot, [raw_file], preview)


def _assert_resolved_classes(choices):
    resolved = choices["label_carrier_choices"][_LABEL_PATH]["value_decisions"]
    assert set(resolved) == set(_CLASS_NAMES)
    for raw_value, class_name in _CLASS_NAMES.items():
        decision = resolved[raw_value]
        assert decision["role"] == "stimulus"
        assert decision["keep_event"] is True
        assert decision["use_as_class"] is True
        assert decision["class_name"] == class_name
        assert decision["provenance"] == "ui_event_value_editor"


def test_walkthrough_does_not_substitute_an_unrelated_label_file(qtbot):
    dialog = _event_review(qtbot, _CLASS_NAMES, count=3, raw_file=_RUN_2, carrier={})
    selector = dialog.match.pairing.selectors[Path(_RUN_2).name]
    selector.setItemData(selector.findData(_LABEL_PATH), "/tmp/source/other.tsv")
    with pytest.raises(RuntimeError, match=r"events\.tsv"):
        apply_review_choices(dialog)


def test_apply_review_choices_completes_observed_label_values(qtbot):
    dialog = _event_review(
        qtbot,
        _CLASS_NAMES,
        count=3,
        raw_file=_RUN_2,
        selected=True,
        carrier={
            "format": "TSV",
            "role": "class cue labels",
            "unresolved_values": ["left", "right"],
        },
    )
    apply_review_choices(dialog)
    _assert_resolved_classes(dialog.get_result()["choices"])


@pytest.mark.parametrize("other_value", ["right", "movement-artifact"])
def test_apply_review_choices_checks_walkthrough_event_values(qtbot, other_value):
    dialog = _event_review(
        qtbot,
        {"left": "left", other_value: other_value},
        count=5,
        raw_file=_RUN_1,
        carrier={
            "label_candidates": ["trial_type"],
            "anchor_candidates": ["onset"],
            "time_field_candidates": ["onset"],
            "duration_candidates": ["duration"],
            "selected_anchor": "onset",
            "selected_duration_field": "duration",
            "placement_method": "interval",
            "time_model": "seconds",
            "granularity": "event",
        },
    )
    role = dialog.match.placement.rule_use_as_combo
    assert not role.isVisibleTo(dialog)
    original = role.currentData()
    advanced = dialog.match.match_advanced_toggle
    changes: list[bool] = []
    advanced.toggled.connect(changes.append)
    editor = dialog.match.event_value_editor
    assert editor is not None
    assert editor.unresolved_values() == ["left", other_value]
    if other_value != "right":
        with pytest.raises(RuntimeError, match=other_value):
            apply_review_choices(dialog)
        assert editor.unresolved_values() == ["left", other_value]
        return

    apply_review_choices(dialog)
    assert changes == [True, False]
    assert role.currentData() == original
    assert editor.unresolved_values() == []
    _assert_resolved_classes(dialog.get_result()["choices"])


def test_table_state_records_rows_and_resize_modes(qtbot) -> None:
    table = QTableWidget(2, 3)
    qtbot.addWidget(table)
    table.setHorizontalHeaderLabels(["File", "Subject", "Events"])
    header = table.horizontalHeader()
    assert header is not None
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
    rows = [
        ["sub-01.fif", "S01", "Events (6)"],
        ["sub-02.fif", "S02", "Labels (4)"],
    ]
    for row, cells in enumerate(rows):
        for col, text in enumerate(cells):
            table.setItem(row, col, QTableWidgetItem(text))

    state = table_state(table)
    assert state["headers"] == ["File", "Subject", "Events"]
    assert state["rows"] == rows
    assert state["resize_modes"] == [
        "Stretch",
        "ResizeToContents",
        "ResizeToContents",
    ]
    assert state["stretch_last_section"] is False
    assert state["header_length"] > 0
    assert state["viewport_width"] > 0


def test_table_state_records_main_panel_fill_gap(qtbot) -> None:
    panel = QWidget()
    qtbot.addWidget(panel)
    layout = QHBoxLayout(panel)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    table = QTableWidget(1, 2, panel)
    sidebar = QWidget(panel)
    sidebar.setFixedWidth(160)
    layout.addWidget(table, stretch=1)
    layout.addWidget(sidebar, stretch=0)
    panel.resize(760, 360)
    panel.show()
    qtbot.wait(0)

    state = table_state(table, panel=panel, right_boundary=sidebar)

    assert state["panel_width"] == panel.width()
    assert state["right_boundary_x"] == sidebar.x()
    assert abs(state["right_gap_to_boundary"]) <= 2
    assert state["widget_width"] > state["viewport_width"]


def test_replay_records_visible_six_row_import_review(qtbot) -> None:
    label = "/tmp/source/sub-01_task-mi_run-01_events.tsv"
    dialog = _review_dialog(
        qtbot,
        ["/tmp/source/sub-01_task-mi_run-01.fif"],
        label=label,
        preview={
            "label_carrier_preview": [
                {
                    "path": label,
                    "name": Path(label).name,
                    "format": "BIDS events",
                    "label_candidates": ["trial_type"],
                    "anchor_candidates": ["onset"],
                    "selected_label_field": "trial_type",
                    "selected_anchor": "onset",
                    "time_model": "seconds",
                    "granularity": "trial",
                    "role": "class cue labels",
                },
            ],
            "event_roles": {"trial_type": "class cue"},
            "recipe_trace": ["scan:scan-1", "candidate:candidate-1"],
        },
        decision="needs_confirmation",
        actions=[
            {
                "target_step": "Review and Import",
                "issue": "Import assumptions need review",
                "impact": "Check the inferred timing before applying.",
                "next_action": "Check the timing.",
                "severity": "needs_confirmation",
            }
        ],
    )
    dialog.resize(760, 720)
    dialog.show()
    qtbot.wait(0)
    dialog._go_to_step(dialog._step_titles.index("Review and Import"))
    qtbot.wait(0)
    rows = review_summary_rows(dialog)
    assert [row[0] for row in rows] == [
        "EEG data",
        "Metadata",
        "Label source",
        "Label placement",
        "Resource check",
        "Recipe",
    ]
    assert rows[-1][1] == "Not saved"
    flat_rows = " ".join(" ".join(row) for row in rows)
    assert "Source scan" not in flat_rows
    assert "Interpretation candidate" not in flat_rows
    assert "scan:scan-1" not in flat_rows
    assert "candidate:candidate-1" not in flat_rows
