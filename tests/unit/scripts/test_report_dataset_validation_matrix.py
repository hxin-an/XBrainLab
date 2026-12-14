from __future__ import annotations

import json
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from scripts.validation import report_dataset_validation_matrix as validation_matrix
from scripts.validation.report_data_interpretation_format_matrix import (
    GENERATED_CONTRACT_CASES,
    REAL_WORKFLOW_CASES,
    REQUIRED_REVIEWED_LABEL_CASE_IDS,
    REQUIRED_REVIEWED_LABEL_CASE_REQUIREMENTS,
    summarize_real_workflow_results,
    workflow_case_contract,
)
from scripts.validation.report_dataset_validation_matrix import build_snapshot
from scripts.validation.run_public_cross_source_training_smoke import (
    PUBLIC_EPOCH_ONLY_FIXTURES as RUNNER_EPOCH_ONLY_FIXTURES,
)
from scripts.validation.run_public_cross_source_training_smoke import (
    PUBLIC_TRAINING_FIXTURES as RUNNER_TRAINING_FIXTURES,
)


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("fixture", encoding="utf-8")


def _workflow_snapshot(*, passed: bool = True) -> dict[str, Any]:
    """Drop one format/internal review and one external contract in the failure case."""
    omitted = set() if passed else {"public_mne_cnt", "generated_txt_event_order"}
    rows = []
    for case in (*REAL_WORKFLOW_CASES, *GENERATED_CONTRACT_CASES):
        if case.case_id in omitted:
            continue
        requirement = REQUIRED_REVIEWED_LABEL_CASE_REQUIREMENTS.get(case.case_id)
        rows.append(
            {
                **workflow_case_contract(case),
                "status": "passed",
                "fixture_facts": {"status": "passed"},
                "reviewed_evidence_tier": requirement.evidence_tier
                if requirement
                else "not_required",
                "reviewed_choice_preserved": True,
            }
        )
    return {"summary": summarize_real_workflow_results(rows), "cases": rows}


def _rows(root: Path):
    workflow = _workflow_snapshot()
    workflow["cases"] = []
    return build_snapshot(root, workflow_snapshot=workflow)["rows"]


def _requirements(root: Path, workflow: dict[str, Any]):
    report = build_snapshot(root, workflow_snapshot=workflow)
    return {r["key"]: r for r in report["strict_validation"]["requirements"]}


@pytest.mark.parametrize(
    ("fixtures", "row", "formats", "expected"),
    [
        (
            RUNNER_TRAINING_FIXTURES,
            2,
            "EDF, GDF",
            {"physionet-eegmmidb-S008R04.edf", "bbci-competition-iii-O3VR.gdf"},
        ),
        (
            RUNNER_EPOCH_ONLY_FIXTURES,
            3,
            "EEGLAB .set, CNT",
            {"sccn-eeglab_data.set", "scan41_short.cnt"},
        ),
    ],
)
def test_matrix_protocol_matches_strict_cross_source_runner(
    tmp_path, monkeypatch, fixtures, row, formats, expected
):
    monkeypatch.setenv("XBRAINLAB_DATA_DIR", str(tmp_path))
    assert {fixture["filename"] for fixture in fixtures} == expected
    for name in expected:
        _touch(tmp_path / "datasets/public-fixtures" / name)
    assert _rows(validation_matrix.ROOT)[row]["representative_data"] == formats


def test_build_dataset_validation_rows_reports_checked_in_and_public_layers(
    tmp_path: Path,
):
    for filename in (
        "A01T.gdf",
        "label/A01T.mat",
        "multiformat/A01T-mini-real.edf",
        "public/physionet-eegmmidb-S008R01.edf",
        "public/physionet-eegmmidb-S008R04.edf",
        "public/bbci-competition-iii-O3VR.gdf",
        "public/sccn-eeglab_data.set",
        "public/scan41_short.cnt",
        "public/mne-bids-tiny-eeg/sub-01/ses-eeg/eeg/sub-01_ses-eeg_task-rest_eeg.vhdr",
    ):
        _touch(tmp_path / "tests/fixtures/data" / filename)

    rows = _rows(tmp_path)

    assert rows[0]["layer"] == "checked-in core GDF + MAT"
    assert rows[0]["representative_data"] == "A01T"
    assert rows[0]["import_facade"] == "workflow not run"
    assert rows[0]["training_smoke"] == "separate one-epoch runner"
    assert rows[1]["layer"] == "checked-in compact multiformat"
    assert rows[1]["representative_data"] == "1 derived files from A01T"
    assert rows[2]["layer"] == "public local-only event-rich fixtures"
    assert rows[2]["training_smoke"] == "separate strict cross-source runner"
    assert "BBCI" in rows[2]["source_families"]
    assert "PhysioNet" in rows[2]["source_families"]
    assert rows[3]["layer"] == "public local-only import/preprocess boundary fixtures"
    assert rows[3]["representative_data"] == "EEGLAB .set, CNT"
    assert rows[3]["dataset_generation"] == "no; epoch creation checked separately"
    assert rows[3]["training_smoke"] == "supervised epoch blocked by contract"
    assert rows[4]["layer"] == "public local-only import-only fixtures"
    assert "PhysioNet" in rows[4]["source_families"]
    assert rows[5]["layer"] == "public local-only BIDS EEG fixture"
    assert rows[5]["representative_data"] == "BIDS EEG"
    assert rows[5]["label_attach"] == "workflow not run"
    assert rows[2]["reproducibility_class"] == "local-only"
    assert rows[3]["reproducibility_class"] == "local-only"
    assert rows[4]["reproducibility_class"] == "local-only"
    assert rows[5]["reproducibility_class"] == "local-only downloaded"


def test_dataset_validation_rows_ignore_empty_public_fixture(tmp_path: Path):
    public_dir = tmp_path / "tests" / "fixtures" / "data" / "public"
    public_dir.mkdir(parents=True)
    (public_dir / "physionet-eegmmidb-S008R04.edf").write_bytes(b"")

    rows = _rows(tmp_path)

    assert rows[2]["layer"] == "public local-only event-rich fixtures"
    assert rows[2]["representative_data"] == "not downloaded"
    assert rows[2]["training_smoke"] == "separate strict cross-source runner"


def test_cnt_fixture_is_reported_as_import_preprocess_boundary_not_training(
    tmp_path: Path,
):
    _touch(tmp_path / "tests" / "fixtures" / "data" / "public" / "scan41_short.cnt")

    rows = _rows(tmp_path)

    assert rows[2]["representative_data"] == "not downloaded"
    assert rows[2]["training_smoke"] == "separate strict cross-source runner"
    assert rows[3]["layer"] == "public local-only import/preprocess boundary fixtures"
    assert rows[3]["representative_data"] == "CNT"
    assert rows[3]["dataset_generation"] == "no; epoch creation checked separately"
    assert rows[3]["training_smoke"] == "supervised epoch blocked by contract"
    assert "too small for class-balanced training" in rows[3]["notes"]


@pytest.mark.parametrize("entry_kind", ["empty", "directory"])
def test_checked_in_matrix_requires_nonempty_recordings_and_paired_labels(
    tmp_path, entry_kind
):
    data = tmp_path / "tests/fixtures/data"
    _touch(data / "label/A01T.mat")
    _touch(data / "A02T.gdf")
    bad = [data / "A01T.gdf", data / "multiformat/A01T-mini-real_raw.fif"]
    for path in bad:
        path.parent.mkdir(parents=True, exist_ok=True)
        if entry_kind == "empty":
            path.touch()
        else:
            path.mkdir()
    snapshot = build_snapshot(tmp_path, workflow_snapshot=_workflow_snapshot())
    assert snapshot["tests_data_dir"] == str(data)
    truth = snapshot["current_truth"]
    assert isinstance(truth, dict)
    assert "public cases from" in truth["cross_source_breadth"]
    assert "generated CSV/TSV/TXT cases prove parser" in truth["main_limit"]
    assert isinstance(snapshot["rows"], list)
    assert isinstance(snapshot["strict_validation"], dict)
    assert snapshot["rows"][0]["representative_data"] == "missing"
    assert snapshot["rows"][1]["representative_data"] == "missing"
    requirements = {
        row["key"]: row for row in snapshot["strict_validation"]["requirements"]
    }
    assert not requirements["checked_in_gdf_mat"]["ok"]
    assert not requirements["compact_multiformat"]["ok"]


def _write_required_inventory(root: Path) -> None:
    data = root / "tests/fixtures/data"
    for stem in ("A01T", "A02T", "A03T"):
        _touch(data / f"{stem}.gdf")
        _touch(data / "label" / f"{stem}.mat")
    for extension in (
        "_raw.fif",
        "_raw.fif.gz",
        "-epo.fif",
        ".edf",
        ".bdf",
        ".vhdr",
        ".eeg",
        ".vmrk",
        ".set",
    ):
        _touch(data / "multiformat" / f"A01T-mini-real{extension}")
    for filename in (
        "physionet-eegmmidb-S008R04.edf",
        "bbci-competition-iii-O3VR.gdf",
        "sccn-eeglab_data.set",
        "scan41_short.cnt",
        "mne-bids-tiny-eeg/sub-01/ses-eeg/eeg/sub-01_ses-eeg_task-rest_eeg.vhdr",
    ):
        _touch(data / "public" / filename)


def test_required_dataset_matrix_passes_only_with_source_diverse_fixtures(
    tmp_path: Path,
):
    _write_required_inventory(tmp_path)
    by_key = _requirements(tmp_path, _workflow_snapshot())

    assert list(by_key) == [
        "checked_in_gdf_mat",
        "compact_multiformat",
        "public_event_rich_sources",
        "public_epoch_only_sources",
        "public_bids_eeg",
        "real_data_interpretation_lifecycle",
        "real_public_source_diversity",
        "tier_format_apply_coverage",
        "external_label_placement_contracts",
        "reviewed_internal_event_contracts",
        "reviewed_label_apply_coverage",
    ]
    assert all(r["ok"] for r in by_key.values())


def test_required_dataset_matrix_rejects_single_source_only(tmp_path: Path):
    data = tmp_path / "tests/fixtures/data"
    _touch(data / "A01T.gdf")
    _touch(data / "label/A01T.mat")
    _touch(data / "public/physionet-eegmmidb-S008R04.edf")

    by_key = _requirements(tmp_path, _workflow_snapshot(passed=False))

    assert by_key["real_public_source_diversity"]["ok"] is True
    assert len(by_key) == 11
    assert all(
        item["ok"] is False
        for key, item in by_key.items()
        if key != "real_public_source_diversity"
    )
    assert "--profile required-ci" in by_key["public_event_rich_sources"]["required"]


def test_required_dataset_matrix_rejects_reviewed_case_denominator_shrink(
    tmp_path: Path,
):
    workflow_snapshot = _workflow_snapshot()
    summary = workflow_snapshot["summary"]
    assert isinstance(summary, dict)
    summary["required_reviewed_label_case_count"] = 10
    summary["required_reviewed_label_case_ids"] = sorted(
        REQUIRED_REVIEWED_LABEL_CASE_IDS - {"public_mne_cnt"}
    )
    summary["passed_required_reviewed_label_case_count"] = 10
    summary["passed_required_reviewed_label_case_ids"] = sorted(
        REQUIRED_REVIEWED_LABEL_CASE_IDS - {"public_mne_cnt"}
    )
    summary["missing_required_reviewed_label_case_ids"] = []

    by_key = _requirements(tmp_path, workflow_snapshot)

    assert by_key["reviewed_label_apply_coverage"]["ok"] is False


def test_inventory_presence_cannot_override_failed_real_workflow(tmp_path: Path):
    _write_required_inventory(tmp_path)
    by_key = _requirements(tmp_path, _workflow_snapshot(passed=False))

    assert by_key["checked_in_gdf_mat"]["ok"] is True
    assert by_key["compact_multiformat"]["ok"] is True
    assert by_key["public_event_rich_sources"]["ok"] is True
    assert by_key["real_data_interpretation_lifecycle"]["ok"] is False


@pytest.mark.parametrize(
    ("dataset_ok", "interpretation_ok", "exit_code"),
    [
        (True, None, 0),
        (False, None, 1),
        (True, True, 0),
        (False, True, 1),
        (True, False, 1),
    ],
)
def test_strict_matrix_checks_each_requested_report_in_one_workflow_run(
    tmp_path, monkeypatch, capsys, dataset_ok, interpretation_ok, exit_code
):
    combined = interpretation_ok is not None
    workflows = _workflow_snapshot()
    calls = []

    def run_workflows(*args):
        calls.append("workflows")
        return workflows

    from scripts.validation import report_data_interpretation_format_matrix as formats

    monkeypatch.setattr(formats, "build_real_workflow_snapshot", run_workflows)
    if combined:
        # Scan a real fixture. One deliberately impossible expectation must
        # fail strict validation even when every workflow passed.
        case = formats.FORMAT_CASES[0]
        if not interpretation_ok:
            first, *rest = case.expected_capabilities
            case = replace(
                case,
                expected_capabilities=(replace(first, status="unreachable"), *rest),
            )
        monkeypatch.setattr(formats, "FORMAT_CASES", (case,))
    if dataset_ok:
        _write_required_inventory(tmp_path)
    monkeypatch.setattr(
        validation_matrix,
        "build_snapshot",
        partial(validation_matrix.build_snapshot, tmp_path),
    )
    target = tmp_path / "format-matrix.json"
    argv = ["--strict"]
    if combined:
        argv.extend(["--format", "json", "--interpretation-json", str(target)])
    assert validation_matrix.main(argv) == exit_code
    assert json.loads(capsys.readouterr().out)["strict_validation"]["ok"] is dataset_ok
    assert calls == ["workflows"]
    if combined:
        report = json.loads(target.read_text(encoding="utf-8"))
        assert report["strict_validation"]["ok"] is interpretation_ok
        assert report["real_workflows"] == workflows
        assert report["summary"]["all_expected_capabilities_observed"]
        assert report["rows"][0]["matches_expected"] is interpretation_ok
