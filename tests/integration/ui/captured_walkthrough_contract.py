"""Exercise the published product walkthrough from the same CI job."""

from __future__ import annotations

import hashlib
import json
import shutil
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from scripts.validation.capture_human_like_product_walkthrough import (
    DEFAULT_OUTPUT_DIR,
    _relocate_artifact_payload,
    build_table_geometry_review,
    build_workflow_contract_failures,
    publish_artifact_run,
    validate_walkthrough_payload,
)
from scripts.validation.human_like_walkthrough import validation as reviews


@pytest.fixture(scope="module")
def captured_run() -> dict:
    path = DEFAULT_OUTPUT_DIR / "human-like-walkthrough.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_published_walkthrough_validates_against_observed_files(captured_run):
    ok, reason = validate_walkthrough_payload(
        captured_run, artifact_dir=DEFAULT_OUTPUT_DIR
    )
    assert ok, reason


@pytest.mark.parametrize(
    "field", ["pre_close_application_idle", "pre_close_remaining_workers"]
)
def test_published_walkthrough_requires_clean_shutdown_evidence(captured_run, field):
    run = deepcopy(captured_run)
    run["shutdown_snapshot"][field] = (
        False if field == "pre_close_application_idle" else 1
    )
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and "terminal shutdown" in reason


def test_capture_rejects_edited_observations_even_when_the_verdict_is_unchanged(
    captured_run,
):
    run = deepcopy(captured_run)
    assert "command_results" not in run and run["tool_transcript"]
    phase = next(
        row for row in run["phases"] if row["phase"] == "assistant_runtime_ready"
    )
    phase["notes"]["assistant_dock"]["dock_height"] += 1
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and "observations changed" in reason


@pytest.mark.parametrize("edited", [False, True])
def test_verified_capture_atomically_replaces_previous_directory(
    captured_run, tmp_path, edited
):
    staging = tmp_path / "staging"
    latest = tmp_path / "latest"
    shutil.copytree(DEFAULT_OUTPUT_DIR, latest)
    (latest / "obsolete.png").write_bytes(b"previous run")
    shutil.copytree(DEFAULT_OUTPUT_DIR, staging)
    recorded_directory = Path(next(iter(captured_run["screenshots"].values()))).parent
    record = _relocate_artifact_payload(captured_run, recorded_directory, staging)
    if edited:
        phase = next(
            row for row in record["phases"] if row["phase"] == "assistant_runtime_ready"
        )
        phase["notes"]["assistant_dock"]["dock_height"] += 1
    run = captured_run["artifact_run"]
    published = publish_artifact_run(
        staging_dir=staging,
        output_dir=latest,
        payload=record,
        run_id="republication",
        source_identity_at_start=run["source_identity"],
        source_identity_at_completion=run["source_identity"],
        capture_started_at=datetime.fromisoformat(
            run["capture_session"]["started_at_utc"]
        ),
    )
    if edited:
        assert (
            published != latest and "observations changed" in record["failure_reason"]
        )
        assert (latest / "obsolete.png").read_bytes() == b"previous run"
        return
    assert published == latest, record.get("failure_reason")
    assert not (latest / "obsolete.png").exists()
    (previous,) = tmp_path.glob(".latest-backup-*/previous/obsolete.png")
    assert previous.read_bytes() == b"previous run"
    saved = json.loads(
        (latest / "human-like-walkthrough.json").read_text(encoding="utf-8")
    )
    valid, reason = validate_walkthrough_payload(saved, artifact_dir=latest)
    assert valid, reason

    first = next(iter(saved["screenshots"]))
    saved["screenshots"][first] = captured_run["screenshots"][first]
    valid, reason = validate_walkthrough_payload(saved, artifact_dir=latest)
    assert not valid and "outside the published run" in reason


@pytest.mark.parametrize(
    ("review", "phase", "field", "invalid"),
    [
        (
            reviews.build_assistant_signal_path_review,
            "normal_message",
            "assistant_signal_path.direct_chat_controller_injection",
            True,
        ),
        (
            reviews.build_assistant_signal_path_review,
            "normal_message",
            "assistant_signal_path.qt_signal_path",
            False,
        ),
        (
            reviews.build_assistant_runtime_contract_review,
            "runtime_loading",
            "assistant_runtime.send_button_enabled",
            True,
        ),
        (
            reviews.build_assistant_runtime_contract_review,
            "runtime_failed",
            "assistant_runtime.panel_processing",
            True,
        ),
        (
            reviews.build_assistant_runtime_contract_review,
            "runtime_failed",
            "assistant_runtime.retry_action_visible",
            False,
        ),
        (
            reviews.build_assistant_runtime_contract_review,
            "runtime_idle",
            "assistant_runtime.setup_action_text",
            "Delete settings",
        ),
        (
            reviews.build_assistant_runtime_contract_review,
            "runtime_recovery_loading",
            "assistant_runtime.composer_input_enabled",
            True,
        ),
        (
            reviews.build_assistant_runtime_contract_review,
            "runtime_ready",
            "assistant_runtime.composer_input_enabled",
            False,
        ),
        (
            reviews.build_assistant_processing_contract_review,
            "processing_state",
            "assistant_processing.stop_button.enabled",
            False,
        ),
        (
            reviews.build_assistant_processing_contract_review,
            "processing_state",
            "assistant_processing.composer_input_enabled",
            True,
        ),
        (
            reviews.build_assistant_processing_contract_review,
            "processing_state",
            "assistant_processing.turn_activity.visible",
            False,
        ),
        (
            reviews.build_assistant_notice_contract_review,
            "runtime_failed",
            "assistant_notice.duplicate_with_transcript",
            True,
        ),
        (
            reviews.build_assistant_dock_contract_review,
            "narrow_panel",
            "assistant_dock.horizontal_scrollbar_max",
            "measurement failed",
        ),
        (
            reviews.build_assistant_dock_contract_review,
            "empty_state",
            "open_close",
            [
                {"step": "open-1", "visible": True},
                {"step": "close-1", "visible": True},
                {"step": "open-2", "visible": True},
                {"step": "close-2", "visible": False},
            ],
        ),
        (
            reviews.build_assistant_dock_contract_review,
            "empty_state",
            "assistant_dock.dock_width",
            35,
        ),
        (
            reviews.build_assistant_dock_contract_review,
            "narrow_panel",
            "assistant_dock.horizontal_scrollbar_max",
            50,
        ),
        (
            reviews.build_assistant_full_window_contract_review,
            "narrow_panel",
            "assistant_main_window.geometry_passed",
            False,
        ),
        (
            reviews.build_assistant_full_window_contract_review,
            "narrow_panel",
            "assistant_main_window.evaluation_plot_readability.readable_reachable",
            False,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "confirmation_cancelled",
            "assistant_interaction.confirmed_execution_count",
            1,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "confirmation_cancelled",
            "assistant_interaction.duplicate_terminal_message",
            True,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "confirmation_cancelled",
            "assistant_interaction.waiting_surface.stop_button.text",
            "Working",
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "confirmation_confirmed",
            "assistant_interaction.request_correlated",
            False,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "confirmation_confirmed",
            "assistant_interaction.scenario_start_message_count",
            12,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "existing_ui_handoff",
            "assistant_interaction.navigation_success",
            False,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "existing_ui_handoff",
            "assistant_interaction.typed_navigation_emitted",
            False,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "existing_ui_handoff",
            "assistant_interaction.terminal_count",
            2,
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "existing_ui_handoff",
            "assistant_interaction.main_window_handoff.active_panel",
            "Training",
        ),
        (
            reviews.build_assistant_interaction_contract_review,
            "existing_ui_handoff",
            "assistant_interaction.main_window_handoff.evaluation_plot_readability.readable_reachable",
            False,
        ),
    ],
)
def test_observed_assistant_phases_reject_mutated_evidence(
    captured_run, review, phase, field, invalid
):
    phases = deepcopy(captured_run["phases"])
    baseline = review(reviews._AssistantPhases(phases))
    assert baseline["passed"], baseline["findings"]
    notes = next(row["notes"] for row in phases if row["phase"] == f"assistant_{phase}")
    *parents, leaf = field.split(".")
    for key in parents:
        notes = notes[key]
    assert notes[leaf] != invalid
    notes[leaf] = invalid
    result = review(reviews._AssistantPhases(phases))
    assert not result["passed"] and result["findings"]


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("horizontal_scrollbar_max", "measurement failed"),
        ("horizontal_scrollbar_max", False),
        ("horizontal_scrollbar_max", None),
        ("partial_visible_rows", None),
        ("right_gap_to_boundary", "measurement failed"),
        ("right_gap_to_boundary", None),
        ("right_boundary_x", None),
        ("table_right_x", None),
        ("header_length", "measurement failed"),
    ],
)
def test_published_artifact_requires_measured_table_geometry(
    captured_run, field, invalid
):
    run = deepcopy(captured_run)
    phase = next(
        row for row in run["phases"] if row["phase"] == "main_window_initial_state"
    )
    geometry = phase["notes"]["ui_geometry"]["dataset_table"]
    if invalid is None:
        del geometry[field]
    else:
        geometry[field] = invalid
    run["ui_quality_review"]["table_geometry_review"] = build_table_geometry_review(
        run["phases"]
    )
    valid, reason = validate_walkthrough_payload(run)
    assert not valid and "table geometry" in reason


@pytest.mark.parametrize("mutation", ["remove_boundary", "disagree_with_coordinates"])
def test_dataset_sidebar_gap_must_match_its_observed_coordinates(
    captured_run, mutation
):
    run = deepcopy(captured_run)
    phase = next(
        row for row in run["phases"] if row["phase"] == "data_interpretation_apply"
    )
    table = phase["notes"]["ui_geometry"]["dataset_table"]
    if mutation == "remove_boundary":
        del table["right_boundary_x"], table["right_gap_to_boundary"]
    else:
        table["right_boundary_x"] += 1
    run["ui_quality_review"]["table_geometry_review"] = build_table_geometry_review(
        run["phases"]
    )
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and "table geometry" in reason, reason


@pytest.mark.parametrize(
    ("phase", "widget", "mutation"),
    [
        ("data_source_selection", "metadata", "remove"),
        ("data_interpretation_reload_recipe", "file_pairing", "zero-width"),
        ("main_window_initial_state", "aggregate_info", "remove"),
    ],
)
def test_required_table_cannot_disappear_from_phase_and_review(
    captured_run, phase, widget, mutation
):
    run = deepcopy(captured_run)
    tables = next(row for row in run["phases"] if row["phase"] == phase)["notes"][
        "ui_geometry"
    ]
    if mutation == "remove":
        del tables[widget]
    else:
        tables[widget]["header_length"] = 0
    # Rebuilding a superficially consistent report must still expose the missing observation.
    run["ui_quality_review"]["table_geometry_review"] = build_table_geometry_review(
        run["phases"]
    )
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and "table geometry" in reason, reason


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("passed", "false"),
        ("passed", 1),
        ("failed_checks", ["epoch failed"]),
        ("screenshot_count", 0),
        ("unobserved_claim", "passed"),
    ],
)
def test_published_walkthrough_requires_the_observed_summary(
    captured_run, field, invalid
):
    run = deepcopy(captured_run)
    run["pass_fail_summary"][field] = invalid
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and "summary" in reason


@pytest.mark.parametrize(
    "review_key",
    [
        "assistant_dock_contract_review",
        "assistant_stage_copy_review",
        "chat_geometry_review",
    ],
)
def test_saved_assistant_review_matches_observed_phases(captured_run, review_key):
    run = deepcopy(captured_run)
    run["ui_quality_review"][review_key] = {"passed": True}
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and review_key in reason, reason


@pytest.mark.parametrize(
    ("field", "invalid", "message"),
    [
        ("minimum_reference_edge_recall", 1.0, "reference"),
        ("max_changed_pixel_ratio", False, "pixel ratio"),
        ("max_changed_pixel_ratio", "0", "pixel ratio"),
        ("required_regions", [None], "required regions"),
    ],
)
def test_walkthrough_rejects_unobserved_frame_measurements(
    captured_run, field, invalid, message
):
    run = deepcopy(captured_run)
    frame = run["ui_quality_review"]["screenshot_review"][0]["frame_readiness"]
    frame[field] = invalid
    ok, reason = validate_walkthrough_payload(run)
    assert not ok and message in reason, reason


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("phase-order", "phase sequence"),
        ("reused-frame", "reused a screenshot"),
        ("failed-epoch", "did not succeed"),
        ("active-after-close", "Qt thread pool still active"),
        ("capture-fingerprint", "not bound to one source identity"),
        ("contract-version", "stale evidence contract"),
        ("source-fingerprint", "source identity"),
        ("missing-screenshot", "screenshot"),
        ("raw-tool-transcript", "internal text"),
        ("forged-ui-pass", "ui quality review"),
        ("table-overflow", "table geometry"),
        ("invented-table-count", "table geometry"),
        ("clipped-pairing-selector", "table geometry"),
        ("human-acceptance", "human acceptance"),
        ("unstable-frame", "frame readiness"),
    ],
)
def test_published_artifact_rejects_forged_claims(captured_run, mutation, reason):
    run = deepcopy(captured_run)
    if mutation == "phase-order":
        run["phases"].reverse()
    elif mutation == "reused-frame":
        run["phases"][1]["screenshot"] = run["phases"][0]["screenshot"]
    elif mutation == "failed-epoch":
        phase = next(row for row in run["phases"] if row["phase"] == "epoch_creation")
        phase["notes"]["epoch"]["ok"] = False
    elif mutation == "active-after-close":
        note = next(
            row for row in run["resource_notes"] if row["label"] == "after_close"
        )
        note["qt_active_threads"] = 1
    elif mutation == "capture-fingerprint":
        run["artifact_run"]["capture_session"]["source_digest_at_start"] = "stale"
    elif mutation == "contract-version":
        run["artifact_contract"]["version"] = -1
    elif mutation == "source-fingerprint":
        run["artifact_run"]["source_identity"]["source_digest"] = "stale"
    elif mutation == "missing-screenshot":
        del run["screenshots"]["assistant_loading"]
    elif mutation == "raw-tool-transcript":
        run["user_facing_message_transcript"].append(
            {"text": "Traceback (most recent call last):"}
        )
    elif mutation == "table-overflow":
        phase = next(
            row for row in run["phases"] if row["phase"] == "main_window_initial_state"
        )
        phase["notes"]["ui_geometry"]["dataset_table"]["horizontal_scrollbar_max"] = 95
    elif mutation == "clipped-pairing-selector":
        phase = next(
            row for row in run["phases"] if row["phase"] == "data_source_selection"
        )
        phase["notes"]["ui_geometry"]["file_pairing"]["overflowing_controls"] = [
            "recording.fif"
        ]
    elif mutation == "invented-table-count":
        run["ui_quality_review"]["table_geometry_review"]["checked_widgets"] += 1
    elif mutation == "forged-ui-pass":
        run["ui_quality_review"]["automated_checks_passed"] = False
    elif mutation == "human-acceptance":
        run["claim_boundary"] = "manually certified"
    else:
        run["ui_quality_review"]["screenshot_review"][0]["frame_readiness"][
            "stable"
        ] = False
    ok, diagnostic = validate_walkthrough_payload(run)
    assert not ok and reason in diagnostic, diagnostic


def test_failed_epoch_and_split_report_both_commands_and_missing_epochs(captured_run):
    phases = deepcopy(captured_run["phases"])
    assert not build_workflow_contract_failures(phases)
    epoch = next(row for row in phases if row["phase"] == "epoch_creation")
    epoch["workflow_state"]["epoch"]["exists"] = False
    for key in ("epoch", "dataset"):
        epoch["notes"][key].update(ok=False, error_type="precondition")
    failures = build_workflow_contract_failures(phases)
    assert "epoch_creation command create_epoch did not succeed" in failures
    split = epoch["notes"]["dataset"]["command"]
    assert f"epoch_creation command {split} did not succeed" in failures
    assert "epoch_creation did not produce epochs" in failures


def test_published_phases_reject_exchanged_retained_screenshots(captured_run):
    run = deepcopy(captured_run)
    first, second = run["phases"][:2]
    assert first["screenshot"] == run["screenshots"]["main_initial"]
    assert second["screenshot"] == run["screenshots"]["dataset_page"]
    first["screenshot"], second["screenshot"] = (
        second["screenshot"],
        first["screenshot"],
    )

    valid, diagnostic = validate_walkthrough_payload(run)
    assert not valid
    assert len(diagnostic.split("; ")) == 2
    assert "app_startup screenshot does not match main_initial" in diagnostic
    assert (
        "main_window_initial_state screenshot does not match dataset_page" in diagnostic
    )


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("changed-bytes", "hash mismatch"),
        ("bad-png", "invalid PNG"),
        ("blank", "pixel evidence"),
    ],
)
def test_published_artifact_rejects_replaced_screenshot(
    captured_run, tmp_path, mutation, reason
):
    run = deepcopy(captured_run)
    key, original = next(iter(run["screenshots"].items()))
    replacement = tmp_path / Path(original).name
    run["screenshots"][key] = str(replacement)
    phase = next(phase for phase in run["phases"] if phase["screenshot"] == original)
    phase["screenshot"] = str(replacement)
    row = next(
        row
        for row in run["ui_quality_review"]["screenshot_review"]
        if row["screenshot"] == key
    )
    row["path"] = str(replacement)
    if mutation == "blank":
        Image.new("RGB", (64, 48), color="black").save(replacement)
    else:
        replacement.write_bytes(b"substituted")
    if mutation != "changed-bytes":
        run["artifact_run"]["screenshot_sha256"][key] = hashlib.sha256(
            replacement.read_bytes()
        ).hexdigest()
    ok, diagnostic = validate_walkthrough_payload(run)
    assert not ok and reason in diagnostic, diagnostic
