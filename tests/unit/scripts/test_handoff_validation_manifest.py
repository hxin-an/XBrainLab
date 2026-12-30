from __future__ import annotations

import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.dev.handoff_gate_spec import (
    EVIDENCE_ROOT_TOKEN,
    HANDOFF_GATE_SPECS,
    HANDOFF_RELEASE_PROFILES,
    MODEL_CACHE_DIR_TOKEN,
    RAG_CACHE_DIR_TOKEN,
    GateSpec,
    OutcomePolicy,
)
from scripts.dev.run_handoff_validation_manifest import _schedule
from XBrainLab.llm.core.model_catalog import PRIMARY_LOCAL_MODEL_ID

ROOT = Path(__file__).resolve().parents[3]
VALIDATION_DOC = ROOT / "docs" / "validation" / "README.md"
RUNNER_PATH = ROOT / "scripts" / "dev" / "run_handoff_validation_manifest.py"
EXPECTED_HANDOFF_CHECK_IDS = (
    "git-status",
    "git-head",
    "git-upstream",
    "git-divergence",
    "git-worktrees",
    "git-diff-check",
    "ruff-check",
    "ruff-format-check",
    "basedpyright",
    "mkdocs-strict",
    "architecture-compliance",
    "complete-regression",
    "command-spine",
    "assistant-security-suite",
    "assistant-frontend-contract",
    "granite-runtime",
    "stable-assistant-model-eval",
    "rag-offline",
    "human-like-product",
    "ui-reviewer-fixes",
    "visualization-render",
    "chatpanel-dpi",
    "data-import-wizard-capture",
    "data-import-wizard-validate",
    "native-lifecycle-tests",
    "preprocess-native-stress",
    "ui-native-render-stress",
    "fetch-required-ci",
    "verify-required-ci",
    "dataset-validation-matrix",
    "real-data-interpretation-training",
    "moabb-import-conformance",
    "wizard-format-matrix",
    "required-public-io",
    "public-cross-source-training",
    "resource-calibration",
    "startup-smoke",
    "ui-visual-baseline",
    "handoff-dashboard",
)
NATIVE_PYTHON = ("prlimit", "--core=0", "--", "poetry", "run", "--", "python")
LOCAL_RUNTIME_CHECK_IDS = (
    "granite-runtime",
    "stable-assistant-model-eval",
    "rag-offline",
)


def test_checked_in_registry_is_nonempty_exact_and_complete() -> None:
    assert set(HANDOFF_GATE_SPECS) == {
        *EXPECTED_HANDOFF_CHECK_IDS,
        "bounded-assistant-model-eval",
        "desktop-source-handoff-dashboard",
    }
    assert HANDOFF_RELEASE_PROFILES["handoff"] == EXPECTED_HANDOFF_CHECK_IDS
    assert HANDOFF_RELEASE_PROFILES["desktop-source"] == tuple(
        "bounded-assistant-model-eval"
        if check_id == "stable-assistant-model-eval"
        else "desktop-source-handoff-dashboard"
        if check_id == "handoff-dashboard"
        else check_id
        for check_id in EXPECTED_HANDOFF_CHECK_IDS
    )
    assert {spec.section for spec in HANDOFF_GATE_SPECS.values()} == {
        str(number) for number in range(1, 9)
    }
    for spec in HANDOFF_GATE_SPECS.values():
        assert "/bin/true" not in spec.argv
        assert spec.argv[0] != "true"
    sections = tuple(int(spec.section) for spec in HANDOFF_GATE_SPECS.values())
    assert sections == tuple(sorted(sections))
    for profile, ids in HANDOFF_RELEASE_PROFILES.items():
        required, groups = _schedule(profile)
        assert required == ids
        assert groups["serial"] == list(EXPECTED_HANDOFF_CHECK_IDS[:12])
        assert groups["prepare"] == ["fetch-required-ci", "verify-required-ci"]
        assert groups["desktop"] == [
            "data-import-wizard-capture",
            "data-import-wizard-validate",
            "startup-smoke",
            "ui-visual-baseline",
        ]
        assert groups["models"] == [
            "granite-runtime",
            "stable-assistant-model-eval"
            if profile == "handoff"
            else "bounded-assistant-model-eval",
            "rag-offline",
            "resource-calibration",
        ]
        assert groups["data"] == [
            "dataset-validation-matrix",
            "moabb-import-conformance",
            "public-cross-source-training",
        ]
        assert groups["final"] == [ids[-1]]
        assert sorted(key for group in groups.values() for key in group) == sorted(ids)


def test_strict_pytest_outcome_requires_a_recognized_pytest_entrypoint() -> None:
    with pytest.raises(ValueError, match="pytest entrypoint"):
        GateSpec(
            check_id="spoofed-pytest",
            section="2",
            argv=(sys.executable, "-c", "print('2 passed in 0.01s')"),
            timeout_seconds=30,
            outcome=OutcomePolicy.pytest_strict(),
        )


def test_required_pytest_selectors_require_attested_evidence() -> None:
    with pytest.raises(ValueError, match="selectors without evidence"):
        GateSpec(
            check_id="unattested-subset",
            section="2",
            argv=(sys.executable, "-c", "raise SystemExit(0)"),
            timeout_seconds=30,
            required_pytest_selectors=("tests/unit/test_example.py",),
        )


@pytest.mark.parametrize(
    ("required", "preserved", "reason"),
    [
        (("a", "a"), ("b", "b"), "repeats an artifact path"),
        (("a",), ("b", "b"), "repeats a preserved input"),
        (("../a",), ("b",), "preserved inputs must also be required"),
        (("../a",), (), "unsafe artifact path"),
        ((), (), "stdout artifact must also be required"),
    ],
)
def test_artifact_contract_rejects_first_violation(required, preserved, reason):
    with pytest.raises(ValueError, match=reason):
        replace(
            HANDOFF_GATE_SPECS["startup-smoke"],
            required_artifact_paths=required,
            preserved_input_artifact_paths=preserved,
        )


def test_complete_regression_uses_the_bounded_fail_closed_full_runner() -> None:
    spec = HANDOFF_GATE_SPECS["complete-regression"]

    assert spec.section == "2"
    assert spec.argv == (
        *NATIVE_PYTHON,
        "scripts/dev/run_tests.py",
        "all",
        "--evidence-dir",
        f"{EVIDENCE_ROOT_TOKEN}/complete-regression-shards",
        "--result-json",
        f"{EVIDENCE_ROOT_TOKEN}/pytest-attestations/complete-regression.json",
    )
    assert spec.timeout_seconds == 7200
    assert spec.environment.as_dict() == {
        "QT_QPA_PLATFORM": "offscreen",
        "MNE_DONTWRITE_HOME": "true",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "XBRAINLAB_MODEL_CACHE_DIR": MODEL_CACHE_DIR_TOKEN,
        "XBRAINLAB_RAG_CACHE_DIR": RAG_CACHE_DIR_TOKEN,
    }
    assert spec.environment.redacted_path_names == (
        "XBRAINLAB_MODEL_CACHE_DIR",
        "XBRAINLAB_RAG_CACHE_DIR",
    )
    assert spec.outcome.allowed_return_codes == (0,)
    assert spec.outcome.require_pytest_attestation is True
    assert spec.outcome.forbidden_pytest_outcomes == (
        "failed",
        "errors",
        "xfailed",
        "xpassed",
        "deselected",
    )
    assert spec.pytest_attestation_path == (
        "pytest-attestations/complete-regression.json"
    )
    assert spec.required_artifact_paths == (
        "pytest-attestations/complete-regression.json",
        "complete-regression-shards",
    )


def test_stable_assistant_frontend_and_model_gates_are_exact() -> None:
    frontend = HANDOFF_GATE_SPECS["assistant-frontend-contract"]
    assert frontend.section == "4"
    assert frontend.argv == (
        *NATIVE_PYTHON,
        "-m",
        "scripts.dev.run_required_pytest_gate",
        "--result-json",
        (f"{EVIDENCE_ROOT_TOKEN}/pytest-attestations/assistant-frontend-contract.json"),
        "--",
        "--capture=sys",
        "tests/unit/scripts/test_agent_walkthrough_profiles.py",
        (
            "tests/integration/debug/test_debug_script_execution.py::"
            "test_contract_failure_profile_advances_only_on_real_terminals"
        ),
        "-q",
    )
    assert frontend.timeout_seconds == 600
    assert frontend.outcome == OutcomePolicy.pytest_strict()
    assert frontend.required_artifact_paths == (
        "pytest-attestations/assistant-frontend-contract.json",
    )
    assert frontend.pytest_attestation_path == (
        "pytest-attestations/assistant-frontend-contract.json"
    )

    model_eval = HANDOFF_GATE_SPECS["stable-assistant-model-eval"]
    assert model_eval.section == "4"
    assert model_eval.argv == (
        *NATIVE_PYTHON,
        "scripts/validation/run_stable_assistant_model_eval.py",
        "--device",
        "cuda",
        "--strict",
        "--json-out",
        f"{EVIDENCE_ROOT_TOKEN}/stable-assistant-model-eval.json",
    )
    assert model_eval.timeout_seconds == 1800
    assert model_eval.required_artifact_paths == ("stable-assistant-model-eval.json",)
    assert model_eval.preserved_input_artifact_paths == ()

    bounded = HANDOFF_GATE_SPECS["bounded-assistant-model-eval"]
    assert bounded.argv[-2:] == (
        "--json-out",
        f"{EVIDENCE_ROOT_TOKEN}/bounded-assistant-model-eval.json",
    )
    assert "--strict" in bounded.argv
    assert "--require-bounded-baseline" not in bounded.argv


def test_resource_calibration_is_generated_then_preserved_for_dashboard() -> None:
    calibration = HANDOFF_GATE_SPECS["resource-calibration"]
    dashboard = HANDOFF_GATE_SPECS["handoff-dashboard"]

    assert calibration.section == "8"
    assert calibration.argv == (
        *NATIVE_PYTHON,
        "scripts/validation/calibrate_resource_guard.py",
        "--strict",
        "--output",
        f"{EVIDENCE_ROOT_TOKEN}/resource-calibration.json",
    )
    assert calibration.required_artifact_paths == ("resource-calibration.json",)
    calibration_index = dashboard.argv.index("--resource-calibration-path")
    assert dashboard.argv[calibration_index : calibration_index + 2] == (
        "--resource-calibration-path",
        f"{EVIDENCE_ROOT_TOKEN}/resource-calibration.json",
    )
    assert dashboard.required_artifact_paths == (
        "resource-calibration.json",
        "dashboard/history.jsonl",
        "dashboard/latest.json",
        "dashboard/latest.md",
    )
    assert dashboard.preserved_input_artifact_paths == (
        "resource-calibration.json",
        "dashboard/history.jsonl",
    )


def test_startup_and_visual_baseline_are_explicit_pre_dashboard_gates() -> None:
    startup = HANDOFF_GATE_SPECS["startup-smoke"]
    baseline = HANDOFF_GATE_SPECS["ui-visual-baseline"]
    dashboard = HANDOFF_GATE_SPECS["handoff-dashboard"]

    assert startup.argv[-2:] == (
        "scripts/validation/run_native_platform_product_smoke.py",
        "--startup",
    )
    assert startup.required_artifact_paths == ("startup-smoke.json",)
    assert startup.stdout_artifact_path == "startup-smoke.json"
    assert baseline.argv[-2:] == (
        "--output-dir",
        f"{EVIDENCE_ROOT_TOKEN}/ui/visual-baseline",
    )
    assert baseline.required_artifact_paths == ("ui/visual-baseline",)
    assert dashboard.argv[-2:] == (
        "--handoff-evidence-path",
        f"{EVIDENCE_ROOT_TOKEN}/handoff-evidence.json",
    )
    capture = HANDOFF_GATE_SPECS["data-import-wizard-capture"]
    assert "xvfb-run" not in capture.argv


def test_local_runtime_gates_bind_both_redacted_d_drive_cache_paths() -> None:
    for check_id in LOCAL_RUNTIME_CHECK_IDS:
        policy = HANDOFF_GATE_SPECS[check_id].environment
        offline_cache_environment = (
            ("MNE_DONTWRITE_HOME", "true"),
            ("HF_HUB_OFFLINE", "1"),
            ("TRANSFORMERS_OFFLINE", "1"),
            ("XBRAINLAB_MODEL_CACHE_DIR", MODEL_CACHE_DIR_TOKEN),
            ("XBRAINLAB_RAG_CACHE_DIR", RAG_CACHE_DIR_TOKEN),
        )
        assert policy.required == offline_cache_environment
        assert policy.redacted_path_names == (
            "XBRAINLAB_MODEL_CACHE_DIR",
            "XBRAINLAB_RAG_CACHE_DIR",
        )


def test_gate_registry_tracks_security_and_artifact_policy() -> None:
    command_spine = HANDOFF_GATE_SPECS["command-spine"]
    assert command_spine.environment.as_dict() == {"MNE_DONTWRITE_HOME": "true"}
    assert command_spine.outcome.require_pytest_attestation is True
    assert (
        "tests/integration/pipeline/test_application_service_fif_visualization_smoke.py"
        in command_spine.argv
    )
    assert (
        "tests/integration/pipeline/test_deterministic_oracle_training_evidence.py"
        in command_spine.argv
    )

    complete = HANDOFF_GATE_SPECS["complete-regression"]
    assert "tests/unit/test_architecture_compliance.py" in (
        complete.required_pytest_selectors
    )
    assert "tests/unit/backend/training/record/test_safe_artifact_store.py" in (
        complete.required_pytest_selectors
    )
    assert (
        "tests/unit/backend/training/test_trainer_optimizer_step_stop_barrier.py"
        in complete.required_pytest_selectors
    )

    granite = HANDOFF_GATE_SPECS["granite-runtime"]
    assert granite.stdout_artifact_path == "granite-runtime.json"
    assert granite.required_artifact_paths == ("granite-runtime.json",)
    assert granite.argv[granite.argv.index("--model") + 1] == PRIMARY_LOCAL_MODEL_ID

    data_import_validation = HANDOFF_GATE_SPECS["data-import-wizard-validate"]
    assert data_import_validation.required_artifact_paths == (
        "ui/data-import-wizard-steps",
    )
    assert data_import_validation.preserved_input_artifact_paths == (
        "ui/data-import-wizard-steps",
    )


def test_registered_python_commands_preserve_argument_boundaries() -> None:
    for spec in HANDOFF_GATE_SPECS.values():
        if spec.outcome.require_pytest_attestation:
            assert spec.argv[: len(NATIVE_PYTHON)] == NATIVE_PYTHON, spec.check_id
        elif "poetry" in spec.argv:
            start = spec.argv.index("poetry")
            assert spec.argv[start : start + 3] == ("poetry", "run", "--"), (
                spec.check_id
            )


def test_required_public_io_gate_uses_exact_mandatory_nodes() -> None:
    argv = HANDOFF_GATE_SPECS["required-public-io"].argv
    declared_nodes = tuple(item for item in argv if item.startswith("tests/"))

    methods = (
        "test_load_gdf_file_success",
        "test_load_gdf_file_restores_known_graz_channel_names",
        "test_load_supported_real_formats",
        "test_application_service_import_supported_real_formats",
        "test_application_service_summary_excludes_resolved_gdf_channel_normalization",
        "test_load_public_real_formats",
        "test_application_service_import_public_real_formats",
        "test_load_non_existent_file",
        "test_load_invalid_extension",
    )
    assert declared_nodes == (
        *(
            f"tests/integration/io/test_io_integration.py::TestIOIntegration::{name}"
            for name in methods
        ),
        "tests/integration/io/test_public_bids_fixture.py",
        "tests/integration/pipeline/test_public_cross_source_training_smoke.py::test_verified_public_fixture_facts",
    )


def test_real_data_interpretation_training_gate_is_strict_and_continuous() -> None:
    spec = HANDOFF_GATE_SPECS["real-data-interpretation-training"]

    assert spec.section == "7"
    assert spec.outcome == OutcomePolicy.pytest_strict()
    assert "tests/integration/pipeline/test_real_data_handoff_gate.py" in spec.argv
    assert spec.pytest_attestation_path == (
        "pytest-attestations/real-data-interpretation-training.json"
    )


def test_registered_python_entrypoints_exist() -> None:
    for spec in HANDOFF_GATE_SPECS.values():
        for item in spec.argv:
            if item.endswith(".py"):
                assert (ROOT / item).is_file(), f"missing gate entrypoint: {item}"


def test_docs_name_the_runner_as_the_canonical_manifest() -> None:
    text = VALIDATION_DOC.read_text(encoding="utf-8")

    assert RUNNER_PATH.is_file()
    assert "scripts/dev/run_handoff_validation_manifest.py" in text
    assert "scripts/dev/handoff_gate_spec.py" in text
    assert "唯一 command manifest" not in text
    assert "--model-cache-dir" in text
    assert "--rag-cache-dir" in text
    assert "--allow-external-evidence-root" in text
    assert 'git check-ignore -q "$HANDOFF_EVIDENCE_ROOT/.gitignore-probe"' not in text


def test_docs_preserve_evidence_and_cache_claim_boundaries() -> None:
    text = VALIDATION_DOC.read_text(encoding="utf-8")

    assert "repo-contained" in text
    assert "external" in text
    assert "D-mounted" in text
    assert "redacted" in text
    assert "sections 3-6" in text
    assert "does not run or certify" in text
    assert re.search(r"Windows.*acceptance", text, flags=re.IGNORECASE | re.DOTALL)
