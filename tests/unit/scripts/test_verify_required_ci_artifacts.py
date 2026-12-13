from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from scripts.dev import verify_required_ci_artifacts as verifier
from scripts.validation import capture_manifest
from scripts.validation import run_app_polish_ui_dpi_gate as dpi
from scripts.validation.app_polish_capture_contract import (
    APP_POLISH_SURFACES,
    build_app_polish_evidence,
)
from scripts.validation.run_native_platform_product_smoke import isolated_paths
from tests.unit.scripts.app_polish_evidence import stable_frame_readiness
from tests.unit.scripts.handoff_checkout import make_handoff_checkout


@pytest.fixture
def source_provenance():
    return {
        "schema": "xbrainlab.ci-source-provenance.v1",
        "job_key": "public-dataset-gate",
        "event_name": "pull_request",
        "repository": "example/XBrainLab",
        "workflow": "CI",
        "run_id": "1",
        "run_attempt": "1",
        "github_sha": "a" * 40,
        "expected_head_sha": "b" * 40,
        "pull_request_head_sha": "b" * 40,
        "pull_request_base_sha": "c" * 40,
        "checked_out_head_sha": "b" * 40,
        "checked_out_tree_sha": "d" * 40,
        "github_job": "public-dataset-gate",
        "runner_os": "Linux",
        "runner_arch": "X64",
    }


@pytest.fixture
def verify(tmp_path, source_provenance):
    provenance = tmp_path / "provenance.json"
    provenance.write_text(json.dumps(source_provenance), encoding="utf-8")

    def verify_files(files, **expected):
        arguments: dict[str, Any] = {
            "expected_job_key": "public-dataset-gate",
            "expected_github_job": "public-dataset-gate",
            "expected_runner_os": "Linux",
        }
        return verifier.verify_required_ci_artifacts(
            required_artifacts=files,
            provenance_path=provenance,
            **(arguments | expected),
        )

    return verify_files


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "absent",
        "empty",
        "duplicate",
        "failed",
        "missing",
        "protocol",
        "reload",
        "summary",
        "false-missing",
        "boundary-datasets",
        "boundary-reload",
        "malformed-row",
        "malformed-config",
        "invalid-status",
        "no-datasets",
        "malformed-reload",
        "unconfigured",
        "extra-result",
        "swapped-source",
        "missing-source",
    ],
)
def test_public_ci_consumer_checks_actual_cases(
    public_runner_rows, tmp_path, verify, damage
):
    from scripts.validation.run_public_cross_source_training_smoke import build_snapshot

    payload = build_snapshot()
    result_path = tmp_path / "public.json"
    if damage == "absent":
        payload.pop("results")
    elif damage == "empty":
        payload["results"] = []
    elif damage == "duplicate":
        payload["results"].append(dict(payload["results"][0]))
    elif damage in {"failed", "missing", "invalid-status"}:
        payload["results"][0]["status"] = damage
    elif damage == "protocol":
        payload["results"][0]["protocol"] = "import-preprocess-only"
    elif damage == "reload":
        payload["results"][0]["artifacts_reloaded"] = False
    elif damage == "summary":
        payload["summary"]["passed_required_case_count"] = 999
    elif damage == "false-missing":
        payload["summary"]["missing"] = False
    elif damage == "boundary-datasets":
        payload["results"][-1]["dataset_count"] = 1
    elif damage == "boundary-reload":
        payload["results"][-1]["artifacts_reloaded"] = True
    elif damage == "malformed-row":
        payload["results"][0] = None
    elif damage == "malformed-config":
        payload["summary"]["configured_case_ids"] = None
    elif damage == "no-datasets":
        payload["results"][0]["dataset_count"] = 0
    elif damage == "malformed-reload":
        payload["results"][0]["artifacts_reloaded"] = "yes"
    elif damage == "unconfigured":
        payload["summary"]["configured_case_ids"] = []
    elif damage == "swapped-source":
        for key in ("filename", "source_family"):
            payload["results"][1][key] = payload["results"][0][key]
    elif damage == "missing-source":
        del payload["results"][1]["source_family"]
    elif damage == "extra-result":
        payload["results"].append({**payload["results"][0], "name": "unregistered"})
    result_path.write_text(json.dumps(payload), encoding="utf-8")

    failures = verify([("public-cross-source", result_path)])

    if damage is None:
        assert failures == ()
    else:
        assert len(failures) == 1
        assert "failed 'public-cross-source'" in failures[0]


def _dpi_payload(identity):
    return dpi.build_dpi_gate_manifest(
        captures=[
            {
                "requested_scale_factor": scale,
                "observed_device_pixel_ratio": scale,
                "platform_system": "Windows",
                "qt_platform": "windows",
                "evidence_valid": True,
                "selected_surfaces": list(dpi.DPI_APP_POLISH_SURFACES),
                "evidence_path": (
                    f"scale-{round(scale * 100):03d}/app-polish-evidence.json"
                ),
            }
            for scale in dpi.REQUIRED_SCALE_FACTORS
        ],
        source_identity=identity,
    )


@pytest.fixture
def dpi_checkout(tmp_path, monkeypatch, isolated_handoff_git_environment):
    repo, _, _ = make_handoff_checkout(tmp_path)
    monkeypatch.setattr(dpi, "ROOT", repo)
    monkeypatch.setattr(capture_manifest, "ROOT", repo)
    return repo


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("nonfinite", "must be finite"),
        ("missing-scale", "exactly 1.0"),
        ("offscreen", "native Qt platform"),
    ],
)
def test_ci_dpi_consumer_rejects_invalid_matrix_file(
    verify, tmp_path, dpi_checkout, damage, reason
):
    payload = _dpi_payload(dpi.collect_source_identity(dpi_checkout))
    captures = payload["captures"]
    assert isinstance(captures, list)
    if damage == "nonfinite":
        captures[0]["observed_device_pixel_ratio"] = "NaN"
    elif damage == "missing-scale":
        captures.pop()
    else:
        captures[0]["qt_platform"] = "offscreen"
    result = tmp_path / "dpi-gate.json"
    result.write_text(json.dumps(payload), encoding="utf-8")
    failures = verify([("windows-dpi", result)])

    assert len(failures) == 1
    assert reason in failures[0]


@pytest.mark.parametrize(
    ("contents", "message"),
    [(None, "missing"), ("not-json", "malformed")],
)
def test_required_ci_rejects_unreadable_artifact(verify, tmp_path, contents, message):
    path = tmp_path / "public-bids-visible-ui.json"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    assert verify([("required-pytest", path)]) == (
        f"Required CI JSON is {message}: {path.as_posix()}",
    )


def _pytest_result(outcome="passed"):
    return {
        "schema_version": 2,
        "runner": verifier.REQUIRED_PYTEST_RUNNER_ID,
        "completed": True,
        "exit_code": 0,
        "command_args": [
            "--capture=sys",
            "tests/integration/ui/test_data_import_wizard_format_matrix.py",
            "-q",
        ],
        "counts": {
            "collected": 1,
            "executed": 1,
            "passed": 1,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "xfailed": 0,
            "xpassed": 0,
            "deselected": 0,
        },
        "outcomes": {
            "tests/integration/ui/test_data_import_wizard_format_matrix.py::test_example": outcome
        },
    }


@pytest.mark.parametrize(
    "override",
    [
        {},
        {"expected_job_key": "other"},
        {"expected_github_job": "other"},
        {"expected_runner_os": "Windows"},
    ],
)
def test_required_ci_binds_each_producer_field(verify, tmp_path, override):
    path = tmp_path / "public-bids-visible-ui.json"
    path.write_text(json.dumps(_pytest_result()), encoding="utf-8")
    failures = verify([("required-pytest", path)], **override)
    assert bool(failures) == bool(override)


def test_required_ci_artifacts_reject_forged_failed_pytest_outcome(verify, tmp_path):
    path = tmp_path / "public-bids-visible-ui.json"
    path.write_text(json.dumps(_pytest_result("failed")), encoding="utf-8")
    failures = verify([("required-pytest", path)])
    assert len(failures) == 1
    assert "outcomes do not match counts" in failures[0]


@pytest.mark.parametrize(
    ("runner", "outcome", "accepted"),
    [
        ("required-pytest", "skipped", False),
        ("sharded-pytest", "skipped", True),
        ("sharded-pytest", "xpassed", False),
        ("sharded-pytest", "xfailed", False),
        ("required-pytest", "deselected", False),
    ],
)
def test_attested_outcomes_must_satisfy_runner_policy(runner, outcome, accepted):
    result = _pytest_result()
    result["runner"] = (
        verifier.REQUIRED_PYTEST_RUNNER_ID
        if runner == "required-pytest"
        else verifier.SHARDED_PYTEST_RUNNER_ID
    )
    file = "tests/integration/ui/test_data_import_wizard_format_matrix.py"
    result["outcomes"][file + "::test_second"] = outcome
    result["counts"]["collected"] += 1
    result["counts"]["executed"] += int(outcome != "deselected")
    result["counts"][outcome] += 1
    failure = verifier._pytest_failure(
        result,
        expected_runner=result["runner"],
        expected_args=("--capture=sys", file, "-q"),
        selectors=(file,),
    )
    assert (failure is None) is accepted


def test_public_pytest_gate_rejects_a_renamed_receipt_and_borrowed_outcomes(
    verify, tmp_path
):
    workflow = yaml.safe_load(
        Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["public-dataset-gate"]["steps"]
    io_step = next(
        step["run"]
        for step in steps
        if step.get("name") == "Run required public dataset integration tests"
    )
    tokens = shlex.split(io_step.replace("\\\n", " "))
    producer_args = tokens[tokens.index("--", tokens.index("--result-json")) + 1 :]
    result = _pytest_result()
    path = tmp_path / "required-public-io.json"
    path.write_text(json.dumps(result), encoding="utf-8")
    assert "arguments do not match" in verify([("required-pytest", path)])[0]

    result["command_args"] = producer_args
    path.write_text(json.dumps(result), encoding="utf-8")
    assert "no terminal evidence" in verify([("required-pytest", path)])[0]

    nodes = {
        arg if "::" in arg else arg + "::test_example": "passed"
        for arg in producer_args
        if arg.startswith("tests/")
    }

    def check_nodes():
        result["outcomes"] = nodes
        for key in ("collected", "executed", "passed"):
            result["counts"][key] = len(nodes)
        path.write_text(json.dumps(result), encoding="utf-8")
        return verify([("required-pytest", path)])

    assert check_nodes() == ()

    del nodes["tests/unit/scripts/captured_public_matrices.py::test_example"]
    assert "captured_public_matrices.py" in check_nodes()[0]


def test_required_ci_collects_all_invalid_results(verify, tmp_path):
    required = []
    for index, payload in enumerate(({}, [], {"strict_validation": {"ok": False}})):
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        required.append(("dataset-validation", path))
    failures = verify(required)
    assert len(failures) == 3
    assert "failed 'dataset-validation'" in failures[0]
    assert "is not an object" in failures[1]
    assert "strict validation is missing or failed" in failures[2]


def test_required_ci_artifacts_reject_unknown_contract(verify, tmp_path):
    assert verify([("unknown", tmp_path / "unused.json")]) == (
        "Unknown required CI artifact contract: unknown",
    )


@pytest.mark.parametrize(
    ("contract", "payload"),
    [
        (
            "human-like",
            {
                "status": "passed",
                "pass_fail_summary": {"passed": True},
                "artifact_run": {"schema_version": 2},
            },
        ),
        (
            "ui-baseline",
            {
                "schema_version": 2,
                "artifact_type": "xbrainlab.ui_visual_baseline",
                "passed": True,
            },
        ),
    ],
)
def test_visual_artifacts_cannot_pass_with_only_success_flags(
    verify, tmp_path, contract, payload
):
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert verify([(contract, path)])


@pytest.fixture
def dpi_artifacts(tmp_path, monkeypatch, dpi_checkout):
    # Keep real PNG and app-polish validation with two generic surfaces per scale.
    surfaces = dpi.DPI_APP_POLISH_SURFACES[:2]
    monkeypatch.setattr(dpi, "DPI_APP_POLISH_SURFACES", surfaces)
    identity = dpi.collect_source_identity(dpi_checkout)
    payload = _dpi_payload(identity)
    captures = payload["captures"]
    assert isinstance(captures, list)
    for capture in captures:
        path = tmp_path / capture["evidence_path"]
        path.parent.mkdir()
        scale = capture["requested_scale_factor"]
        contracts = {}
        for filename in surfaces:
            Image.new("RGB", (20, 12), (40, 80, 120)).save(path.parent / filename)
            contracts[filename] = {
                "contract_version": 1,
                "passed": True,
                "verified_controls": ["Primary action"],
                "frame_readiness": stable_frame_readiness("Primary action"),
            }
        evidence = build_app_polish_evidence(
            path.parent,
            expected_surfaces=APP_POLISH_SURFACES,
            selected_surfaces=surfaces,
            surface_contracts=contracts,
            source_identity=identity,
            qt_platform="windows",
            platform_system="Windows",
            requested_scale_factor=scale,
            observed_device_pixel_ratio=scale,
        )
        path.write_text(json.dumps(evidence), encoding="utf-8")
    result = tmp_path / "dpi-gate.json"
    result.write_text(json.dumps(payload), encoding="utf-8")
    return result


@pytest.mark.parametrize(
    "field", ["requested_scale_factor", "observed_device_pixel_ratio"]
)
def test_windows_dpi_rejects_boolean_in_child_capture(verify, dpi_artifacts, field):
    manifest = dpi_artifacts.parent / "scale-100" / "app-polish-evidence.json"
    evidence = json.loads(manifest.read_bytes())
    evidence["capture_environment"][field] = True
    manifest.write_text(json.dumps(evidence), encoding="utf-8")

    failures = verify([("windows-dpi", dpi_artifacts)])
    assert len(failures) == 1 and "at 1x" in failures[0]


def test_windows_dpi_artifact_requires_current_source(
    verify, dpi_artifacts, dpi_checkout
):
    assert verify([("windows-dpi", dpi_artifacts)]) == ()
    (dpi_checkout / "module.py").write_text("VALUE = 2\n", encoding="utf-8")
    failures = verify([("windows-dpi", dpi_artifacts)])
    assert len(failures) == 1 and "stale" in failures[0]


@pytest.mark.parametrize("scale", ["100", "125", "150"])
@pytest.mark.parametrize("damage", ["missing-manifest", "tampered-png", "wrong-dpr"])
def test_windows_dpi_requires_matching_scale_files(
    verify, dpi_artifacts, scale, damage
):
    directory = dpi_artifacts.parent / f"scale-{scale}"
    manifest = directory / "app-polish-evidence.json"
    if damage == "missing-manifest":
        manifest.unlink()
    elif damage == "tampered-png":
        (directory / dpi.DPI_APP_POLISH_SURFACES[-1]).write_bytes(b"invalid")
    else:
        evidence = json.loads(manifest.read_text(encoding="utf-8"))
        evidence["capture_environment"]["observed_device_pixel_ratio"] += 0.01
        manifest.write_text(json.dumps(evidence), encoding="utf-8")

    failures = verify([("windows-dpi", dpi_artifacts)])
    assert len(failures) == 1 and f"at {int(scale) / 100:g}x" in failures[0]


@pytest.mark.parametrize(
    "contract", ["dataset-validation", "data-interpretation-format"]
)
def test_dataset_evidence_requires_rows_beyond_the_success_flag(contract):
    assert verifier._ARTIFACT_VALIDATORS[contract]({"strict_validation": {"ok": True}})


def _native_observations(mode: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if mode == "startup":
        startup = {
            "timed_out": False,
            "return_code": 0,
            "process_tree_quiescent": True,
            "saw_close_requested": True,
            "saw_main_window_initialized": True,
        }
        return startup, [
            {key: 1 if key == "return_code" else not value}
            for key, value in startup.items()
        ]

    panels = ("dataset", "preprocess", "training", "evaluation", "visualization")
    shutdown = {
        "close_attempt_id": "1",
        "application_closed": True,
        "pre_close_application_idle": True,
        "pre_close_remaining_workers": 0,
        "pre_close_remaining_subprocesses": 0,
    }
    return {
        "panels": [{"name": name, "index": str(i)} for i, name in enumerate(panels)],
        "initial_query_ok": True,
        "new_session_ok": True,
        "empty_session_confirmation_required": False,
        "initial_generation": 1,
        "final_generation": 2,
        "shutdown": shutdown,
    }, [
        {"artifact_type": "xbrainlab.startup_smoke"},
        {"panels": []},
        {"panels": [None] * len(panels)},
        {"initial_query_ok": False},
        {"new_session_ok": False},
        {"empty_session_confirmation_required": True},
        {"final_generation": 1},
        {"initial_generation": True},
        {"shutdown": shutdown | {"pre_close_remaining_workers": 1}},
    ]


@pytest.mark.parametrize("index", [0, 1, 2])
def test_native_ci_uses_real_workflow_and_rejects_inconsistent_evidence(
    index, source_provenance, tmp_path, monkeypatch, capsys
):
    job = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]["native-platform-source"]
    case = job["strategy"]["matrix"]["include"][index]
    step = next(
        item["run"]
        for item in job["steps"]
        if item.get("name") == "Verify required native evidence"
    )
    for key, value in case.items():
        step = step.replace("${{ matrix." + key + " }}", str(value))
    argv = shlex.split(step.replace("${{ runner.temp }}", "."))
    monkeypatch.setattr(
        "sys.argv", argv[argv.index("scripts/dev/verify_required_ci_artifacts.py") :]
    )
    monkeypatch.chdir(tmp_path)
    path = Path("test-results/native-platform-smoke.json")
    path.parent.mkdir()
    sidecar = path.parent / "ci-source-provenance.json"
    assert verifier.main() == 1
    missing = capsys.readouterr().out
    assert "missing" in missing and "provenance is unreadable" in missing
    identity = source_provenance | {
        "job_key": case["key"],
        "runner_os": case["runner_os"],
        "github_job": "native-platform-source",
    }
    sidecar.write_text(json.dumps(identity), encoding="utf-8")
    valid = {
        "artifact_type": case["artifact_type"],
        "qt_platform": case["qt_platform"],
        "passed": True,
        "isolated_root": str(Path("XBrainLab Native 測試").resolve()),
        "isolated_environment": isolated_paths(Path("XBrainLab Native 測試")),
    }
    details, damage = _native_observations(case["mode"])
    valid.update(details)
    path.write_text(json.dumps(valid), encoding="utf-8")
    assert verifier.main() == 0
    damage.extend(
        [
            {"qt_platform": "offscreen"},
            {"passed": False},
            {"isolated_root": "another root"},
            {"isolated_environment": {}},
            {
                "isolated_environment": valid["isolated_environment"]
                | {"TEMP": "outside"}
            },
        ]
    )
    for item in [None, [], "passed", 0] + [valid | change for change in damage]:
        path.write_text(json.dumps(item), encoding="utf-8")
        assert verifier.main() == 1, item
    path.write_text(json.dumps(valid), encoding="utf-8")
    sidecar.write_text(
        json.dumps(identity | {"github_job": "wrong-job"}), encoding="utf-8"
    )
    assert verifier.main() == 1
