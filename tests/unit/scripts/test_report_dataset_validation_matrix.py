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

# Independent filenames for the runner, the partial inventory and the full gate.
_TRAINING = ("physionet-eegmmidb-S008R04.edf", "bbci-competition-iii-O3VR.gdf")
_EPOCH_ONLY = ("sccn-eeglab_data.set", "scan41_short.cnt")
_BIDS = "mne-bids-tiny-eeg/sub-01/ses-eeg/eeg/sub-01_ses-eeg_task-rest_eeg.vhdr"


def _write_files(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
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
    # A successful summary cannot substitute for the underlying cases.
    workflow = _workflow_snapshot()
    workflow["cases"] = []
    return build_snapshot(root, workflow_snapshot=workflow)["rows"]


def _requirements(report):
    return {r["key"]: r for r in report["strict_validation"]["requirements"]}


@pytest.mark.parametrize(
    ("fixtures", "row", "formats", "expected"),
    [
        (RUNNER_TRAINING_FIXTURES, 2, "EDF, GDF", _TRAINING),
        (RUNNER_EPOCH_ONLY_FIXTURES, 3, "EEGLAB .set, CNT", _EPOCH_ONLY),
    ],
)
def test_matrix_protocol_matches_strict_cross_source_runner(
    tmp_path, monkeypatch, fixtures, row, formats, expected
):
    monkeypatch.setenv("XBRAINLAB_DATA_DIR", str(tmp_path))
    assert {fixture["filename"] for fixture in fixtures} == set(expected)
    _write_files(tmp_path / "datasets/public-fixtures", *expected)
    assert _rows(validation_matrix.ROOT)[row]["representative_data"] == formats


def test_build_dataset_validation_rows_reports_checked_in_and_public_layers(
    tmp_path: Path,
):
    data = tmp_path / "tests/fixtures/data"
    _write_files(data, "A01T.gdf", "label/A01T.mat", "multiformat/A01T-mini-real.edf")
    _write_files(
        data / "public",
        "physionet-eegmmidb-S008R01.edf",
        *_TRAINING,
        *_EPOCH_ONLY,
        _BIDS,
    )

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
    for row in rows[2:5]:
        assert row["reproducibility_class"] == "local-only"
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
    _write_files(tmp_path / "tests/fixtures/data/public", "scan41_short.cnt")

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
    _write_files(data, "label/A01T.mat", "A02T.gdf")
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
    requirements = _requirements(snapshot)
    assert not requirements["checked_in_gdf_mat"]["ok"]
    assert not requirements["compact_multiformat"]["ok"]


def _write_required_inventory(root: Path) -> None:
    data = root / "tests/fixtures/data"
    for stem in ("A01T", "A02T", "A03T"):
        _write_files(data, f"{stem}.gdf", f"label/{stem}.mat")
    suffixes = (
        "_raw.fif",
        "_raw.fif.gz",
        "-epo.fif",
        ".edf",
        ".bdf",
        ".vhdr",
        ".eeg",
        ".vmrk",
        ".set",
    )
    _write_files(
        data / "multiformat", *(f"A01T-mini-real{suffix}" for suffix in suffixes)
    )
    _write_files(data / "public", *_TRAINING, *_EPOCH_ONLY, _BIDS)


_INVENTORY_KEYS = [
    "checked_in_gdf_mat",
    "compact_multiformat",
    "public_event_rich_sources",
    "public_epoch_only_sources",
    "public_bids_eeg",
]
_WORKFLOW_KEYS = [
    "real_data_interpretation_lifecycle",
    "real_public_source_diversity",
    "tier_format_apply_coverage",
    "external_label_placement_contracts",
    "reviewed_internal_event_contracts",
    "reviewed_label_apply_coverage",
]


@pytest.mark.parametrize(
    ("full_inventory", "complete_workflow"),
    [(True, True), (False, False), (True, False)],
    ids=["all-required", "single-source", "inventory-cannot-override-workflow"],
)
def test_required_dataset_matrix_checks_inventory_and_workflow_separately(
    tmp_path: Path, full_inventory: bool, complete_workflow: bool
):
    if full_inventory:
        _write_required_inventory(tmp_path)
    else:
        _write_files(
            tmp_path / "tests/fixtures/data",
            "A01T.gdf",
            "label/A01T.mat",
            f"public/{_TRAINING[0]}",
        )

    workflow = _workflow_snapshot(passed=complete_workflow)
    report = build_snapshot(tmp_path, workflow_snapshot=workflow)
    assert report["strict_validation"]["ok"] is (full_inventory and complete_workflow)
    by_key = _requirements(report)
    assert list(by_key) == _INVENTORY_KEYS + _WORKFLOW_KEYS
    for key in _INVENTORY_KEYS:
        assert by_key[key]["ok"] is full_inventory, key
    for key in _WORKFLOW_KEYS:
        # The other MNE recording still represents its source family without CNT.
        assert by_key[key]["ok"] is (
            complete_workflow or key == "real_public_source_diversity"
        ), key
    assert "--profile required-ci" in by_key["public_event_rich_sources"]["required"]


def test_required_dataset_matrix_rejects_reviewed_case_denominator_shrink(
    tmp_path: Path,
):
    workflow_snapshot = _workflow_snapshot()
    summary = workflow_snapshot["summary"]
    assert isinstance(summary, dict)
    remaining = sorted(REQUIRED_REVIEWED_LABEL_CASE_IDS - {"public_mne_cnt"})
    assert len(remaining) == 10
    for prefix in ("required", "passed_required"):
        summary[f"{prefix}_reviewed_label_case_count"] = 10
        summary[f"{prefix}_reviewed_label_case_ids"] = remaining.copy()
    summary["missing_required_reviewed_label_case_ids"] = []

    by_key = _requirements(
        build_snapshot(tmp_path, workflow_snapshot=workflow_snapshot)
    )
    assert by_key["reviewed_label_apply_coverage"]["ok"] is False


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
