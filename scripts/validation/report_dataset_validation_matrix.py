#!/usr/bin/env python3
"""Report the dataset validation matrix used by CI and handoff validation."""

from __future__ import annotations

import argparse
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, cast

if __package__:
    from scripts.validation.active_checkout import assert_active_checkout_import
else:
    from active_checkout import assert_active_checkout_import

ROOT = Path(__file__).resolve().parents[2]
assert_active_checkout_import(ROOT)

from scripts.validation.fetch_public_eeg_fixtures import (
    REPO_PUBLIC_FIXTURE_DIR,
    resolve_public_fixture_dir,
)
from scripts.validation.report_data_interpretation_format_matrix import (
    PUBLIC_FIXTURE_FACT_CONTRACTS,
    REQUIRED_EXTERNAL_LABEL_CONTRACTS,
    REQUIRED_INTERNAL_EVENT_PROFILES,
    REQUIRED_PUBLIC_SOURCE_FAMILIES,
    REQUIRED_PUBLIC_SOURCE_FAMILY_COUNT,
    REQUIRED_REVIEWED_LABEL_CASE_IDS,
    REQUIRED_TIER_FORMATS,
    build_data_interpretation_validation_snapshot,
    build_real_workflow_snapshot,
)

CHECKED_IN_GDF_STEMS = ("A01T", "A02T", "A03T")
MULTIFORMAT_FILES = (
    "A01T-mini-real_raw.fif",
    "A01T-mini-real_raw.fif.gz",
    "A01T-mini-real-epo.fif",
    "A01T-mini-real.edf",
    "A01T-mini-real.bdf",
    "A01T-mini-real.vhdr",
    "A01T-mini-real.eeg",
    "A01T-mini-real.vmrk",
    "A01T-mini-real.set",
)


def _public_fixture(case_id: str, family: str, display_format: str) -> dict[str, str]:
    # Inventory checks the pinned file, including the header inside the BIDS folder.
    source = Path(PUBLIC_FIXTURE_FACT_CONTRACTS[case_id]["source_entry"])
    return {
        "case_id": case_id,
        "filename": source.relative_to(REPO_PUBLIC_FIXTURE_DIR).as_posix(),
        "source_family": family,
        "format": display_format,
    }


PUBLIC_EVENT_RICH_TRAINING_FIXTURES = (
    _public_fixture("public_physionet_motor_edf", "PhysioNet", "EDF"),
    _public_fixture("public_bbci_gdf", "BBCI", "GDF"),
)
PUBLIC_EPOCH_ONLY_FIXTURES = (
    _public_fixture("public_sccn_eeglab", "SCCN / EEGLAB", "EEGLAB .set"),
    _public_fixture("public_mne_cnt", "MNE testing-data", "CNT"),
)
PUBLIC_IMPORT_ONLY_FIXTURES = (
    _public_fixture("public_physionet_rest_edf", "PhysioNet", "EDF"),
    _public_fixture("public_mne_brainvision", "MNE testing-data", "BrainVision .vhdr"),
)
PUBLIC_BIDS_FIXTURES = (_public_fixture("public_mne_bids_eeg", "MNE-BIDS", "BIDS EEG"),)


class DatasetLayerRow(NamedTuple):
    """One row in the current dataset validation matrix."""

    layer: str
    representative_data: str
    reproducibility_class: str
    source_families: str
    import_facade: str
    label_attach: str
    dataset_generation: str
    training_smoke: str
    notes: str


class DatasetMatrixRequirement(NamedTuple):
    """One required dataset breadth check for hand-test/release preflight."""

    key: str
    label: str
    ok: bool
    observed: str
    required: str


def _nonempty_file(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


@dataclass
class _FixtureInventory:
    checked_in_stems: list[str]
    multiformat_files: list[str]
    event_rich: list[dict[str, str]]
    epoch_only: list[dict[str, str]]
    import_only: list[dict[str, str]]
    bids: list[dict[str, str]]


def expected_complete_matrix(workflow_snapshot: dict[str, Any]) -> dict[str, Any]:
    """A pass requires every fixed fixture class, including both public import-only cases."""
    complete = _FixtureInventory(
        list(CHECKED_IN_GDF_STEMS),
        list(MULTIFORMAT_FILES),
        list(PUBLIC_EVENT_RICH_TRAINING_FIXTURES),
        list(PUBLIC_EPOCH_ONLY_FIXTURES),
        list(PUBLIC_IMPORT_ONLY_FIXTURES),
        list(PUBLIC_BIDS_FIXTURES),
    )
    return _matrix_details(complete, workflow_snapshot)


def _fixture_inventory(repo_root: Path) -> _FixtureInventory:
    data = repo_root / "tests" / "fixtures" / "data"
    public = resolve_public_fixture_dir(repo_root)

    def available(entries: tuple[dict[str, str], ...]):
        return [
            entry for entry in entries if _nonempty_file(public / entry["filename"])
        ]

    return _FixtureInventory(
        checked_in_stems=[
            stem
            for stem in CHECKED_IN_GDF_STEMS
            if _nonempty_file(data / f"{stem}.gdf")
            and _nonempty_file(data / "label" / f"{stem}.mat")
        ],
        multiformat_files=[
            name
            for name in MULTIFORMAT_FILES
            if _nonempty_file(data / "multiformat" / name)
        ],
        event_rich=available(PUBLIC_EVENT_RICH_TRAINING_FIXTURES),
        epoch_only=available(PUBLIC_EPOCH_ONLY_FIXTURES),
        import_only=available(PUBLIC_IMPORT_ONLY_FIXTURES),
        bids=available(PUBLIC_BIDS_FIXTURES),
    )


def _public_sources(fixtures: list[dict[str, str]]) -> list[str]:
    return sorted({fixture["source_family"] for fixture in fixtures})


def _dataset_rows(
    inventory: _FixtureInventory,
    workflow_snapshot: dict[str, Any] | None,
) -> list[DatasetLayerRow]:
    cases = {
        str(case["case_id"]): case
        for case in (workflow_snapshot or {}).get("cases", [])
        if isinstance(case, dict) and case.get("case_id")
    }

    def status(*case_ids: str) -> str:
        if not cases:
            return "workflow not run"
        passed = sum(cases.get(key, {}).get("status") == "passed" for key in case_ids)
        return f"scan/preview/validate/apply: {passed}/{len(case_ids)} passed"

    def label_status(case_id: str) -> str:
        if not cases:
            return "workflow not run"
        observations = cases.get(case_id, {}).get("observations", {})
        return str(observations.get("label_apply_status", "not run"))

    def public_row(
        layer: str,
        required: tuple[dict[str, str], ...],
        available: list[dict[str, str]],
        *,
        notes: str,
        label_attach: str = "no",
        dataset_generation: str = "no",
        training_smoke: str = "no",
        bids: bool = False,
    ) -> DatasetLayerRow:
        sources = _public_sources(available)
        families = ", ".join(sources)
        if sources and not bids:
            families = f"{len(sources)} ({families})"
        return DatasetLayerRow(
            layer=f"public local-only {layer}",
            representative_data=", ".join(item["format"] for item in available)
            or "not downloaded",
            reproducibility_class="local-only downloaded" if bids else "local-only",
            source_families=families or "not downloaded",
            import_facade=status(*(item["case_id"] for item in required)),
            label_attach=label_attach,
            dataset_generation=dataset_generation,
            training_smoke=training_smoke,
            notes=notes,
        )

    return [
        DatasetLayerRow(
            layer="checked-in core GDF + MAT",
            representative_data=", ".join(inventory.checked_in_stems) or "missing",
            reproducibility_class="checked-in",
            source_families="1 (Graz / BCI Competition IV 2a)",
            import_facade=status("checked_in_graz_gdf_mat"),
            label_attach=label_status("checked_in_graz_gdf_mat"),
            dataset_generation="separate pipeline integration gate",
            training_smoke="separate one-epoch runner",
            notes=(
                "Deepest current baseline, but still concentrated in one source family."
            ),
        ),
        DatasetLayerRow(
            layer="checked-in compact multiformat",
            representative_data=(
                f"{len(inventory.multiformat_files)} derived files from A01T"
                if inventory.multiformat_files
                else "missing"
            ),
            reproducibility_class="checked-in",
            source_families="1 derived source",
            import_facade=status(
                "derived_fif_raw",
                "derived_fif_gz_raw",
                "derived_fif_epochs",
                "derived_edf",
                "derived_bdf",
                "derived_brainvision",
                "derived_eeglab",
            ),
            label_attach="no",
            dataset_generation="no",
            training_smoke="no",
            notes="Improves format coverage, not source diversity.",
        ),
        public_row(
            "event-rich fixtures",
            PUBLIC_EVENT_RICH_TRAINING_FIXTURES,
            inventory.event_rich,
            label_attach="reviewed internal events",
            dataset_generation="separate cross-source integration gate",
            training_smoke="separate strict cross-source runner",
            notes=(
                "Extends training smoke into non-Graz sources with public protocol "
                "class semantics, but remains local-only."
            ),
        ),
        public_row(
            "import/preprocess boundary fixtures",
            PUBLIC_EPOCH_ONLY_FIXTURES,
            inventory.epoch_only,
            label_attach="reviewed events; no supervised class claim",
            dataset_generation="no; epoch creation checked separately",
            training_smoke="supervised epoch blocked by contract",
            notes=(
                "SCCN rt/square lacks public protocol class ground truth; CNT is too "
                "small for class-balanced training. Both prove load, preprocess, "
                "reviewed event selection, and epoch creation only."
            ),
        ),
        public_row(
            "import-only fixtures",
            PUBLIC_IMPORT_ONLY_FIXTURES,
            inventory.import_only,
            notes=(
                "Still useful for source/format breadth, but these fixtures do not"
                " currently provide a training-smoke path."
            ),
        ),
        public_row(
            "BIDS EEG fixture",
            PUBLIC_BIDS_FIXTURES,
            inventory.bids,
            bids=True,
            label_attach=label_status("public_mne_bids_eeg"),
            dataset_generation="epoch handoff; creation checked separately",
            notes=(
                "Protects folder-level BIDS-EEG scan, events.tsv placement, "
                "events sidecars, recipe replay, and epoch handoff; not a full "
                "BIDS validator claim."
            ),
        ),
    ]


def _dataset_requirements(
    inventory: _FixtureInventory,
    workflow_snapshot: dict[str, Any],
) -> list[DatasetMatrixRequirement]:
    workflow_summary = workflow_snapshot["summary"]
    public_training_source_families = _public_sources(inventory.event_rich)
    return [
        DatasetMatrixRequirement(
            key="checked_in_gdf_mat",
            label="Checked-in GDF recordings with external MAT labels",
            ok=len(inventory.checked_in_stems) >= len(CHECKED_IN_GDF_STEMS),
            observed=", ".join(inventory.checked_in_stems) or "none",
            required=("A01T, A02T, and A03T GDF files with matching label/*.mat files"),
        ),
        DatasetMatrixRequirement(
            key="compact_multiformat",
            label="Compact multi-format import fixtures",
            ok=len(inventory.multiformat_files) >= len(MULTIFORMAT_FILES),
            observed=f"{len(inventory.multiformat_files)} / {len(MULTIFORMAT_FILES)} files",
            required=(
                "FIF, FIF.GZ, epoched FIF, EDF, BDF, BrainVision, and EEGLAB SET"
            ),
        ),
        DatasetMatrixRequirement(
            key="public_event_rich_sources",
            label="Public class-grounded training source diversity",
            ok=len(inventory.event_rich) == len(PUBLIC_EVENT_RICH_TRAINING_FIXTURES)
            and len(public_training_source_families)
            == len(PUBLIC_EVENT_RICH_TRAINING_FIXTURES),
            observed=(
                f"{len(inventory.event_rich)} fixtures from "
                f"{len(public_training_source_families)} source families"
                if inventory.event_rich
                else "none"
            ),
            required=(
                "the fixed PhysioNet EDF and BBCI GDF training fixtures; "
                "run scripts/validation/fetch_public_eeg_fixtures.py "
                "--profile required-ci when missing"
            ),
        ),
        DatasetMatrixRequirement(
            key="public_epoch_only_sources",
            label="Public import/preprocess source diversity",
            ok=len(inventory.epoch_only) == len(PUBLIC_EPOCH_ONLY_FIXTURES),
            observed=", ".join(item["filename"] for item in inventory.epoch_only)
            or "none",
            required=(
                "the fixed SCCN EEGLAB and MNE CNT load/preprocess/epoch fixtures; "
                "neither is supervised training evidence"
            ),
        ),
        DatasetMatrixRequirement(
            key="public_bids_eeg",
            label="Public BIDS EEG folder fixture",
            ok=bool(inventory.bids),
            observed=", ".join(item["source_family"] for item in inventory.bids)
            or "none",
            required=("downloaded MNE-BIDS tiny EEG root with events.tsv and sidecars"),
        ),
        DatasetMatrixRequirement(
            key="real_data_interpretation_lifecycle",
            label="Real Data Interpretation command lifecycle",
            ok=bool(workflow_summary["all_required_passed"]),
            observed=(
                f"{workflow_summary['passed_required_case_count']} / "
                f"{workflow_summary['required_case_count']} required cases passed"
            ),
            required=(
                "every required checked-in, derived-format, and hash-pinned public "
                "case must complete scan -> preview -> validate -> apply"
            ),
        ),
        DatasetMatrixRequirement(
            key="real_public_source_diversity",
            label="Real public source diversity through apply",
            ok=not workflow_summary["missing_public_source_families"],
            observed=(
                f"{workflow_summary['public_source_family_count']} source families: "
                + ", ".join(workflow_summary["public_source_families"])
            ),
            required=(
                f"at least {REQUIRED_PUBLIC_SOURCE_FAMILY_COUNT} distinct public "
                "source families ("
                + ", ".join(sorted(REQUIRED_PUBLIC_SOURCE_FAMILIES))
                + ") must complete the real lifecycle; converted files from one "
                "source do not count"
            ),
        ),
        DatasetMatrixRequirement(
            key="tier_format_apply_coverage",
            label="Tier 1/2 format apply coverage",
            ok=not workflow_summary["missing_required_formats"],
            observed=(
                f"{workflow_summary['passed_required_format_count']} / "
                f"{workflow_summary['required_format_count']} formats passed"
            ),
            required=(
                "the fixed required set must reach apply: "
                + ", ".join(sorted(REQUIRED_TIER_FORMATS))
                + "; shell/header recognition is insufficient"
            ),
        ),
        DatasetMatrixRequirement(
            key="external_label_placement_contracts",
            label="External label carrier placement contracts",
            ok=not workflow_summary["missing_external_label_contracts"],
            observed=(
                f"{workflow_summary['passed_external_label_contract_count']} / "
                f"{workflow_summary['required_external_label_contract_count']} "
                "contracts passed"
            ),
            required=(
                "the fixed external-label set must preserve reviewed placement "
                "choices and reach its declared evidence tier: "
                + ", ".join(sorted(REQUIRED_EXTERNAL_LABEL_CONTRACTS))
            ),
        ),
        DatasetMatrixRequirement(
            key="reviewed_internal_event_contracts",
            label="Reviewed public internal-event contracts",
            ok=not workflow_summary["missing_internal_event_profiles"],
            observed=(
                f"{workflow_summary['passed_internal_event_profile_count']} / "
                f"{workflow_summary['required_internal_event_profile_count']} "
                "profiles passed"
            ),
            required=(
                "the fixed reviewed-event profiles must preserve selections into "
                "epoch handoff: " + ", ".join(sorted(REQUIRED_INTERNAL_EVENT_PROFILES))
            ),
        ),
        DatasetMatrixRequirement(
            key="reviewed_label_apply_coverage",
            label="Reviewed label and event choice apply coverage",
            ok=(
                int(workflow_summary["required_reviewed_label_case_count"])
                == len(REQUIRED_REVIEWED_LABEL_CASE_IDS)
                and workflow_summary["required_reviewed_label_case_ids"]
                == sorted(REQUIRED_REVIEWED_LABEL_CASE_IDS)
                and workflow_summary["passed_required_reviewed_label_case_count"]
                == len(REQUIRED_REVIEWED_LABEL_CASE_IDS)
                and not workflow_summary["missing_required_reviewed_label_case_ids"]
                and not workflow_summary["downgraded_required_reviewed_label_case_ids"]
                and not workflow_summary["choice_preservation_failure_case_ids"]
            ),
            observed=(
                f"{workflow_summary['passed_required_reviewed_label_case_count']} / "
                f"{workflow_summary['required_reviewed_label_case_count']} fixed "
                "reviewed-label/event cases passed"
            ),
            required=(
                "all 11 fixed external-label/reviewed-event case IDs, including CNT, "
                "must preserve explicit choices at their required evidence tier; "
                "missing, downgrade, or choice mismatch is a strict failure"
            ),
        ),
    ]


def _matrix_details(
    inventory: _FixtureInventory, workflows: dict[str, Any]
) -> dict[str, Any]:
    requirements = _dataset_requirements(inventory, workflows)
    return {
        "rows": [row._asdict() for row in _dataset_rows(inventory, workflows)],
        "strict_validation": {
            "ok": all(requirement.ok for requirement in requirements),
            "requirements": [requirement._asdict() for requirement in requirements],
        },
    }


def build_snapshot(
    repo_root: Path = ROOT,
    *,
    workflow_snapshot: dict[str, Any] | None = None,
) -> dict[str, object]:
    """Return the current machine-readable dataset validation snapshot."""
    if workflow_snapshot is None:
        workflow_snapshot = build_real_workflow_snapshot(repo_root)
    return {
        "repo_root": str(repo_root),
        "tests_data_dir": str(repo_root / "tests" / "fixtures" / "data"),
        **_matrix_details(_fixture_inventory(repo_root), workflow_snapshot),
        "data_interpretation_workflows": workflow_snapshot,
        "current_truth": {
            "checked_in_depth": (
                "the matrix directly proves checked-in Graz scan, preview, validate, "
                "apply, and reviewed MAT label application; dataset generation and "
                "training remain separate integration evidence"
            ),
            "cross_source_breadth": (
                f"{workflow_snapshot['summary']['passed_public_case_count']} public "
                "cases from "
                f"{workflow_snapshot['summary']['public_source_family_count']} source "
                "families completed scan, preview, validate, and apply"
            ),
            "main_limit": (
                "public fixtures remain local-only downloads; generated CSV/TSV/TXT "
                "cases prove parser and placement contracts but are deliberately "
                "excluded from public dataset-source diversity"
            ),
        },
    }


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--format", choices=("json",), default="json")
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Fail unless the required multi-dataset matrix is present. "
            "Used by required CI and before manual handoff."
        ),
    )
    parser.add_argument(
        "--interpretation-json",
        type=Path,
        help="Write the full format matrix from the same real workflow run.",
    )
    args = parser.parse_args()

    interpretation_ok = True
    if args.interpretation_json is None:
        snapshot = build_snapshot()
    else:
        interpretation = build_data_interpretation_validation_snapshot()
        snapshot = build_snapshot(workflow_snapshot=interpretation["real_workflows"])
        args.interpretation_json.write_text(
            json.dumps(interpretation, indent=2, ensure_ascii=False, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        interpretation_ok = interpretation["strict_validation"]["ok"]
    print(json.dumps(snapshot, indent=2, ensure_ascii=False))
    strict_validation = cast(dict[str, object], snapshot["strict_validation"])
    return (
        0 if not args.strict or (strict_validation["ok"] and interpretation_ok) else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
