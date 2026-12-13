from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml

from scripts.dev import ci_source_provenance, run_tests
from scripts.dev.pytest_completion_attestation import (
    REQUIRED_PYTEST_RUNNER_ID,
    SHARDED_PYTEST_RUNNER_ID,
    build_attestation,
    write_attestation,
)


@pytest.fixture(autouse=True)
def _isolate_ci_shard_evidence_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep runner unit tests independent from the outer CI shard settings."""
    monkeypatch.delenv("XBL_TEST_JUNIT_DIR", raising=False)
    monkeypatch.delenv("XBL_TEST_COVERAGE", raising=False)


def test_headless_runner_uses_one_wsl_safe_temp_namespace(monkeypatch) -> None:
    monkeypatch.delenv("XBRAINLAB_TEST_TMPDIR", raising=False)
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.delenv("MPLCONFIGDIR", raising=False)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-Test")
    monkeypatch.setattr(tempfile, "tempdir", None)

    run_tests.configure_headless_ui_env()

    temp_root = Path(os.environ["TMPDIR"]).resolve()
    matplotlib_root = Path(os.environ["MPLCONFIGDIR"]).resolve()
    if (
        sys.platform == "linux"
        and Path("/dev/shm").is_dir()
        and os.access("/dev/shm", os.W_OK)
    ):
        assert temp_root.is_relative_to("/dev/shm")
    else:
        repo_root = Path(run_tests.__file__).resolve().parents[2]
        assert temp_root == (repo_root / ".test-tmp").resolve()
    assert matplotlib_root.parent == temp_root
    assert matplotlib_root.name == f"matplotlib-{os.getpid()}"
    assert Path(tempfile.gettempdir()).resolve() == temp_root


@pytest.mark.parametrize("passes", [True, False])
def test_attested_runner_cleans_only_successful_owned_fake_weight_temp(
    monkeypatch: pytest.MonkeyPatch,
    child_test_project: Path,
    passes: bool,
) -> None:
    test_file = child_test_project / "test_fake_weight.py"
    test_file.write_text(
        "from pathlib import Path\n"
        "import os, sys\n"
        "def test_fake_weight(tmp_path):\n"
        "    if sys.platform == 'win32':\n"
        "        root = Path(os.environ['XBRAINLAB_TEST_TMPDIR'])\n"
        "        assert tmp_path.parent.parent == root\n"
        "    (tmp_path / 'fake-weight.bin').write_bytes(b'weight')\n"
        f"    assert {passes!r}\n",
        encoding="utf-8",
    )
    temp_root = child_test_project / "owned-temp"
    unrelated = temp_root / "unrelated.bin"
    temp_root.mkdir()
    unrelated.write_bytes(b"keep")
    monkeypatch.setenv("XBRAINLAB_TEST_TMPDIR", str(temp_root))
    execution = run_tests.run_pytest_attested((str(test_file), "-q"))
    owned = list(temp_root.glob("pytest-run-*"))
    assert unrelated.read_bytes() == b"keep"
    assert execution.return_code == (0 if passes else 1)
    if passes:
        assert owned == []
    else:
        assert len(owned) == 1
        assert next(iter(owned[0].rglob("fake-weight.bin"))).read_bytes() == b"weight"


def test_attested_runner_never_deletes_explicit_basetemp(
    monkeypatch: pytest.MonkeyPatch, child_test_project: Path
) -> None:
    test_file = child_test_project / "test_fake_weight.py"
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    explicit = child_test_project / "explicit-basetemp"
    explicit.mkdir()
    marker = explicit / "keep"
    marker.write_text("keep", encoding="utf-8")
    execution = run_tests.run_pytest_attested(
        (str(test_file), "-q", f"--basetemp={explicit}")
    )
    assert execution.return_code == 0
    assert marker.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    "script",
    [
        "run_tests.py",
        "run_local_handoff_regression.py",
        "verify_required_ci_artifacts.py",
        "verify_native_ci_evidence.py",
    ],
)
def test_ci_entrypoints_resolve_checkout_without_an_editable_install(script):
    completed = subprocess.run(  # noqa: S603 - fixed local runner
        [sys.executable, "-I", "-S", f"scripts/dev/{script}", "--help"],
        cwd=run_tests.ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_aggregate_ci_verifiers_have_stdlib_import_closure() -> None:
    completed = subprocess.run(  # noqa: S603 - fixed interpreter/import probe, no shell
        [
            sys.executable,
            "-S",
            "-c",
            ("import scripts.dev.run_tests; import scripts.dev.ci_source_provenance"),
        ],
        cwd=Path(run_tests.__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_poe_coverage_task_uses_the_verified_aggregate_runner() -> None:
    import tomllib

    root = Path(run_tests.__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    task = config["tool"]["poe"]["tasks"]["test-cov"]
    assert task["cmd"] == "python scripts/dev/run_tests.py all"
    assert task["env"]["XBL_TEST_COVERAGE"] == "1"


def test_repository_coverage_records_python_worker_thread_execution(
    tmp_path: Path,
) -> None:
    """Measure an actual worker using the repository's coverage configuration."""
    root = Path(run_tests.__file__).resolve().parents[2]
    worker = tmp_path / "worker_probe.py"
    worker.write_text(
        "def worker(results):\n    results.append('worker executed')\n",
        encoding="utf-8",
    )
    probe = (
        "import coverage, threading\n"
        "from worker_probe import worker\n"
        f"cov = coverage.Coverage(config_file={str(root / 'pyproject.toml')!r}, "
        f"data_file={str(tmp_path / '.coverage')!r}, source=[{str(tmp_path)!r}])\n"
        "results = []\n"
        "cov.start()\n"
        "thread = threading.Thread(target=worker, args=(results,))\n"
        "thread.start()\n"
        "thread.join(timeout=5)\n"
        "cov.stop()\n"
        "assert not thread.is_alive()\n"
        "assert results == ['worker executed']\n"
        f"assert 2 in (cov.get_data().lines({str(worker.resolve())!r}) or [])\n"
    )
    environment = os.environ.copy()
    environment.pop("COVERAGE_PROCESS_START", None)
    completed = subprocess.run(  # noqa: S603 - fixed coverage probe, no shell
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.fixture
def pytest_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def record(args: Sequence[str]):
        calls.append(tuple(args))
        return run_tests.AttestedPytestRun(0, None)

    monkeypatch.setattr(run_tests, "configure_headless_ui_env", lambda: None)
    monkeypatch.setattr(run_tests, "run_pytest_attested", record)
    return calls


def test_run_shards_executes_every_declared_domain(pytest_calls) -> None:
    run_tests._run_shards(
        gate_name="Example",
        shards=(
            ("backend", ("tests/backend",)),
            ("ui", ("tests/ui",)),
        ),
    )

    assert pytest_calls == [
        ("--capture=sys", "tests/backend", "-q"),
        ("--capture=sys", "tests/ui", "-q"),
    ]


def test_assistant_runtime_shard_disables_only_inner_forked_plugin(
    monkeypatch,
    tmp_path,
    pytest_calls,
) -> None:
    junit_dir = tmp_path / "junit"
    monkeypatch.setenv("XBL_TEST_JUNIT_DIR", str(junit_dir))
    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")

    run_tests._run_shards(
        gate_name="Linux CI linux-integration-rest",
        shards=(
            ("assistant-runtime", ("tests/integration/assistant_runtime",)),
            ("agent-contracts", ("tests/integration/agent",)),
        ),
    )

    assert pytest_calls == [
        (
            "--capture=sys",
            "tests/integration/assistant_runtime",
            "-q",
            "-p",
            "no:forked",
            f"--junitxml={junit_dir / 'linux-ci-linux-integration-rest-assistant-runtime.xml'}",
            "--cov=XBrainLab",
            "--cov-append",
            "--cov-report=",
            "--cov-fail-under=0",
        ),
        (
            "--capture=sys",
            "tests/integration/agent",
            "-q",
            f"--junitxml={junit_dir / 'linux-ci-linux-integration-rest-agent-contracts.xml'}",
            "--cov=XBrainLab",
            "--cov-append",
            "--cov-report=",
            "--cov-fail-under=0",
        ),
    ]


def test_generic_runner_explicitly_allows_only_optional_public_fixture_skips() -> None:
    result_path = Path("build/tmp/example-result.json")

    command = run_tests._required_pytest_command(
        result_path,
        ("tests/example.py", "-q"),
    )

    assert command == [
        sys.executable,
        "-m",
        "scripts.dev.run_required_pytest_gate",
        "--result-json",
        str(result_path),
        "--allow-skip-marker",
        "optional_public_fixture",
        "--",
        "tests/example.py",
        "-q",
    ]


def test_successful_shard_attests_logical_args_not_diagnostic_options(
    child_test_project: Path,
) -> None:
    """Runner-only pytest diagnostics cannot alter completion identity."""
    test_file = child_test_project / "test_success.py"
    test_file.write_text(
        "def test_passes():\n    assert True\n",
        encoding="utf-8",
    )
    args = ("-q", str(test_file))

    execution = run_tests.run_pytest_attested(args)

    assert execution.return_code == 0
    assert execution.attestation is not None
    assert execution.attestation["command_args"] == list(args)


def test_shard_timeout_emits_pre_timeout_python_stack(
    monkeypatch: pytest.MonkeyPatch,
    child_test_project: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """A hung shard leaves a useful Python stack before owned termination."""
    test_file = child_test_project / "test_stalled_shard.py"
    descendant_pid_path = child_test_project / "descendant.pid"
    test_file.write_text(
        "import subprocess\nimport sys\nimport time\nfrom pathlib import Path\n\n\n"
        "def test_stalls():\n"
        "    child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(10)'])\n"
        f"    Path({str(descendant_pid_path)!r}).write_text(str(child.pid))\n"
        "    time.sleep(10)\n",
        encoding="utf-8",
    )
    # A one-second outer bound can expire during pytest startup, before the
    # runner's intentionally half-time pre-timeout stack window is active.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("XBL_TEST_SHARD_TIMEOUT_SECONDS", "3")

    execution = run_tests.run_pytest_attested(("-q", str(test_file)))

    captured = capfd.readouterr()
    assert execution.return_code == 124
    assert execution.attestation is None
    assert "Timeout" in captured.err
    assert "test_stalled_shard.py" in captured.err
    if os.name == "posix":
        descendant_pid = int(descendant_pid_path.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(descendant_pid, 0)


def test_native_shard_exit_reports_signal_and_rejects_completion(
    child_test_project: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """A native abort cannot look like a completed pytest shard."""
    test_file = child_test_project / "test_native_abort.py"
    test_file.write_text(
        "import os\n\n\ndef test_aborts():\n    os.abort()\n",
        encoding="utf-8",
    )

    execution = run_tests.run_pytest_attested(("-q", str(test_file)))

    captured = capfd.readouterr()
    assert execution.return_code == 2
    assert execution.attestation is None
    if os.name == "posix":
        assert "Test shard exited from" in captured.err
        assert "SIGABRT" in captured.err
    else:
        assert "Fatal Python error: Aborted" in captured.err
    assert "completion attestation was not produced" in captured.err


def test_run_shards_reports_failures_after_running_remaining_domains(
    monkeypatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fail_first(args):
        calls.append(tuple(args))
        return run_tests.AttestedPytestRun(int("tests/backend" in args), None)

    monkeypatch.setattr(run_tests, "run_pytest_attested", fail_first)

    with pytest.raises(SystemExit, match="1"):
        run_tests._run_shards(
            gate_name="Example",
            shards=(
                ("backend", ("tests/backend",)),
                ("ui", ("tests/ui",)),
            ),
        )

    assert calls == [
        ("--capture=sys", "tests/backend", "-q"),
        ("--capture=sys", "tests/ui", "-q"),
    ]


def test_all_runs_each_test_file_once_in_family_order(pytest_calls):
    assert run_tests.main(["all"]) == 0
    files = [
        path
        for call in pytest_calls
        for path in _expand_test_paths(
            tuple(arg for arg in call if arg.startswith("tests/"))
        )
    ]
    roots = ("unit", "integration", "regression")
    assert Counter(files) == Counter(
        path for root in roots for path in Path("tests", root).rglob("test_*.py")
    )
    assert list(dict.fromkeys(path.parts[1] for path in files)) == list(roots)


def test_covered_all_gate_uses_the_reviewed_wall_clock_split(monkeypatch, pytest_calls):
    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")
    run_tests._dispatch("all", None)
    assert [(call[1], "--cov=XBrainLab" in call) for call in pytest_calls] == [
        (paths[0], command not in run_tests.LINUX_CI_UNCOVERED_COMMANDS)
        for command, shards in run_tests.LINUX_CI_GROUPS
        for _, paths in shards
        if paths
    ]
    assert os.environ["XBL_TEST_COVERAGE"] == "1"


def test_platform_gate_runs_only_explicit_cross_platform_regressions(
    pytest_calls,
) -> None:
    assert run_tests.main(["platform"]) == 0

    expected_calls = [
        ("--capture=sys", *paths, "-q") for _label, paths in run_tests.PLATFORM_SHARDS
    ]
    assert pytest_calls == expected_calls

    selected_paths = [
        path for _label, paths in run_tests.PLATFORM_SHARDS for path in paths
    ]
    assert selected_paths
    assert len(selected_paths) == len(set(selected_paths))
    selected_files = [Path(path.split("::", 1)[0]) for path in selected_paths]
    assert all(path.is_file() for path in selected_files)
    wizard = Path("tests/unit/ui/dialogs/dataset/import_wizard")
    assert set(wizard.glob("test_*.py")) <= set(selected_files)
    assert all(path.name.startswith("test_") for path in selected_files)
    assert "tests/unit" not in selected_paths
    assert "tests/integration" not in selected_paths
    assert "tests/regression" not in selected_paths


def test_platform_native_lifecycle_tests_keep_separate_process_boundaries() -> None:
    native_lifecycle_paths = {
        "tests/integration/ui/test_native_render_lifecycle.py",
        "tests/integration/ui/test_preprocess_async_filter_lifecycle.py",
        "tests/integration/ui/test_preprocess_native_lifecycle.py",
    }
    path_to_label = {
        path: label
        for label, paths in run_tests.PLATFORM_SHARDS
        for path in paths
        if path in native_lifecycle_paths
    }

    assert set(path_to_label) == native_lifecycle_paths
    assert len(set(path_to_label.values())) == len(native_lifecycle_paths)


def test_platform_product_gate_includes_braindecode_catalog_runtime() -> None:
    groups = dict(run_tests.PLATFORM_CI_GROUPS)
    product_shards = dict(groups["platform-product-lifecycle"])

    assert product_shards["braindecode-catalog-runtime"] == (
        "tests/integration/pipeline/test_braindecode_catalog_matrix.py",
    )


@pytest.mark.parametrize("windows", [True, False])
def test_platform_core_contracts_cover_cache_and_resource_identity(
    windows: bool,
) -> None:
    groups = run_tests.platform_ci_groups(windows=windows)
    core_shards = dict(groups["platform-core-contracts"])

    assert {
        "tests/unit/backend/application/test_application_interpretation_preparation.py",
        "tests/unit/backend/load_data/test_parsed_cache.py",
        "tests/unit/backend/load_data/test_resource_reader.py",
        "tests/unit/backend/utils/test_filesystem_identity.py",
    } <= set(core_shards["portability-contracts"])


def test_process_and_launcher_contracts_retain_manual_environment() -> None:
    groups = dict(run_tests.PLATFORM_CI_GROUPS)
    core_shards = dict(groups["platform-product-lifecycle"])

    assert (
        "tests/unit/scripts/test_manual_environment.py"
        in core_shards["process-and-launcher-contracts"]
    )


def test_daily_launcher_is_required_only_on_windows() -> None:
    paths = dict(run_tests.PLATFORM_SHARDS)["process-and-launcher-contracts"]
    assert ("tests/unit/scripts/test_windows_daily_launcher.py" in paths) == (
        sys.platform == "win32"
    )


def test_platform_ci_groups_partition_focused_platform_gate_exactly_once() -> None:
    grouped_shards = [
        shard for _command, shards in run_tests.PLATFORM_CI_GROUPS for shard in shards
    ]

    assert grouped_shards == list(run_tests.PLATFORM_SHARDS)
    assert len(grouped_shards) == len(set(grouped_shards))
    assert run_tests.PLATFORM_CI_COMMANDS == (
        "platform-core-contracts",
        "platform-product-lifecycle",
    )


def test_platform_gate_does_not_repeat_os_neutral_architecture_suite() -> None:
    selected_paths = {
        path for _label, paths in run_tests.PLATFORM_SHARDS for path in paths
    }

    assert "tests/unit/test_architecture_compliance.py" not in selected_paths


def _expand_test_paths(paths: tuple[str, ...]) -> list[Path]:
    expanded: list[Path] = []
    for value in paths:
        path = Path(value)
        if path.is_dir():
            expanded.extend(path.rglob("test_*.py"))
        else:
            expanded.append(path)
    return expanded


def test_linux_ci_groups_partition_the_authoritative_suite_exactly_once() -> None:
    grouped_files: list[Path] = []
    for _command, shards in run_tests.LINUX_CI_GROUPS:
        for _label, paths in shards:
            grouped_files.extend(sorted(_expand_test_paths(paths)))

    authoritative_files = {
        *Path("tests/unit").rglob("test_*.py"),
        *Path("tests/integration").rglob("test_*.py"),
        *Path("tests/regression").rglob("test_*.py"),
    }

    assert Counter(grouped_files) == Counter(authoritative_files)


def test_linux_ci_isolates_only_wall_clock_agent_timing_from_coverage() -> None:
    assert (
        frozenset({"linux-integration-agent-timing"})
        == run_tests.LINUX_CI_UNCOVERED_COMMANDS
    )
    groups = dict(run_tests.LINUX_CI_GROUPS)
    assert groups["linux-integration-agent-timing"] == (
        (
            "agent-wall-clock",
            ("tests/integration/agent/test_long_session_product_flow.py",),
        ),
    )


def test_linux_ci_isolates_qt_domains_in_separate_processes() -> None:
    groups = dict(run_tests.LINUX_CI_GROUPS)

    assert groups["linux-unit-ui"] == run_tests.UI_UNIT_SHARDS
    assert all(paths != ("tests/unit/ui",) for _label, paths in groups["linux-unit-ui"])
    assert dict(groups["linux-integration-rest"])["assistant-runtime"] == (
        "tests/integration/assistant_runtime",
    )
    unit_ui_files = {
        path
        for _label, paths in groups["linux-unit-ui"]
        for path in _expand_test_paths(paths)
    }
    assert (
        Path("tests/integration/assistant_runtime/test_lifecycle.py")
        not in unit_ui_files
    )


@pytest.mark.parametrize(
    ("command", "shards"), [*run_tests.LINUX_CI_GROUPS, *run_tests.PLATFORM_CI_GROUPS]
)
def test_ci_group_preserves_declared_process_boundaries(command, shards, pytest_calls):
    run_tests._dispatch(command, None)
    assert [
        tuple(arg for arg in call if arg.startswith("tests/")) for call in pytest_calls
    ] == [paths for _, paths in shards if paths]


def _write_linux_ci_evidence(
    root: Path, *, damage=None, windows=sys.platform == "win32"
) -> None:
    for command, shards in run_tests.LINUX_CI_GROUPS:
        outcomes = {
            f"{path.as_posix()}::test_example": "passed"
            for _, paths in shards
            for path in _expand_test_paths(paths)
            if windows or path.name != "test_windows_daily_launcher.py"
        }
        if command == "linux-unit-scripts":
            first = next(iter(outcomes))
            if damage == "empty":
                outcomes.clear()
            elif damage == "missing-file":
                del outcomes[first]
            elif damage == "unexpected":
                outcomes["tests/regression/test_test_temp_location.py::test_extra"] = (
                    "passed"
                )
            elif damage == "all-skipped":
                outcomes = dict.fromkeys(outcomes, "skipped")
            elif damage:
                outcomes[first] = damage
        counts = Counter(outcomes.values())
        counts.update(
            collected=len(outcomes), executed=len(outcomes) - counts["deselected"]
        )
        write_attestation(
            root / f"{command}.json",
            build_attestation(
                runner=SHARDED_PYTEST_RUNNER_ID,
                command_args=(command,),
                exit_code=0,
                counts=counts,
                outcomes=outcomes,
            ),
        )
        if command not in run_tests.LINUX_CI_UNCOVERED_COMMANDS:
            (root / f".coverage.{command}").write_bytes(b"coverage-data")


@pytest.mark.parametrize(
    "damage",
    [
        "empty",
        "missing-file",
        "unexpected",
        "all-skipped",
        "failed",
        "errors",
        "xfailed",
        "xpassed",
        "deselected",
    ],
)
def test_linux_group_rejects_incomplete_or_nonpassing_evidence_even_with_exit_zero(
    tmp_path, damage, capsys
):
    result = tmp_path / "all.json"
    _write_linux_ci_evidence(tmp_path, damage=damage)
    assert run_tests.verify_linux_ci_evidence(tmp_path, result) == 1
    assert "linux-unit-scripts" in capsys.readouterr().err
    assert json.loads(result.read_text(encoding="utf-8"))["exit_code"] == 1


def test_linux_ci_evidence_verifier_aggregates_every_required_group(tmp_path) -> None:
    result_path = tmp_path / "all-regression.json"
    _write_linux_ci_evidence(tmp_path, damage="skipped")
    assert run_tests.verify_linux_ci_evidence(tmp_path, result_path) == 0
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["runner"] == SHARDED_PYTEST_RUNNER_ID
    assert payload["command_args"] == ["all"]
    assert payload["exit_code"] == 0
    assert payload["counts"]["skipped"] == 1
    assert (
        payload["counts"]["passed"]
        == sum(
            1
            for root in ("unit", "integration", "regression")
            for path in Path("tests", root).rglob("test_*.py")
            if sys.platform == "win32" or path.name != "test_windows_daily_launcher.py"
        )
        - 1
    )
    assert not (tmp_path / "all-linux-source-provenance.json").exists()


def _write_remote_linux_provenance(
    root: Path,
    *,
    member_tree: str = "c" * 40,
) -> tuple[Path, Path]:
    provenance_root = root / "source-provenance"
    common = {
        "schema": ci_source_provenance.CI_SOURCE_PROVENANCE_SCHEMA,
        "event_name": "pull_request",
        "repository": "hxin-an/XBrainLab",
        "workflow": "CI",
        "run_id": "123",
        "run_attempt": "1",
        "runner_os": "Linux",
        "runner_arch": "X64",
        "github_sha": "e" * 40,
        "expected_head_sha": "a" * 40,
        "pull_request_head_sha": "a" * 40,
        "pull_request_base_sha": "b" * 40,
        "checked_out_head_sha": "a" * 40,
    }
    for command in run_tests.LINUX_CI_COMMANDS:
        artifact_dir = (
            provenance_root
            / f"{ci_source_provenance.LINUX_PROVENANCE_ARTIFACT_PREFIX}{command}"
        )
        artifact_dir.mkdir(parents=True)
        payload = {
            **common,
            "job_key": command,
            "github_job": "linux-shard",
            "checked_out_tree_sha": member_tree,
        }
        (artifact_dir / f"ci-source-provenance-{command}.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
    # The aggregate job writes its own provenance outside the downloaded
    # linux-*.json result set. Otherwise even valid evidence fails on filename.
    expected_path = root / "aggregate" / "linux-test-source-provenance.json"
    expected_path.parent.mkdir()
    expected_path.write_text(
        json.dumps(
            {
                **common,
                "job_key": "linux-test",
                "github_job": "linux-test",
                "checked_out_tree_sha": "c" * 40,
            }
        ),
        encoding="utf-8",
    )
    return provenance_root, expected_path


@pytest.mark.parametrize(
    ("tree", "windows", "expected"), [("c", False, 0), ("c", True, 1), ("d", False, 1)]
)
def test_linux_ci_evidence_requires_matching_remote_source_and_collection(
    tmp_path,
    tree,
    windows,
    expected,
) -> None:
    result_path = tmp_path / "all-regression.json"
    _write_linux_ci_evidence(tmp_path, windows=windows)
    provenance_root, expected_path = _write_remote_linux_provenance(
        tmp_path,
        member_tree=tree * 40,
    )

    assert (
        run_tests.verify_linux_ci_evidence(
            tmp_path,
            result_path,
            provenance_dir=provenance_root,
            expected_provenance_path=expected_path,
        )
        == expected
    )
    assert (tmp_path / "all-linux-source-provenance.json").exists() == (tree == "c")
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["exit_code"] == expected


def test_linux_ci_evidence_verifier_accepts_owned_parallel_coverage_fragments(
    tmp_path,
) -> None:
    result_path = tmp_path / "all-regression.json"
    _write_linux_ci_evidence(tmp_path)
    fragment = tmp_path / ".coverage.linux-unit-llm-agent.runner.pid123.random-fragment"
    fragment.write_bytes(b"parallel-coverage-data")

    assert run_tests.verify_linux_ci_evidence(tmp_path, result_path) == 0


def test_linux_ci_evidence_verifier_rejects_unknown_coverage_fragments(
    tmp_path,
) -> None:
    result_path = tmp_path / "all-regression.json"
    _write_linux_ci_evidence(tmp_path)
    (tmp_path / ".coverage.linux-unknown.pid123").write_bytes(b"unknown")

    assert run_tests.verify_linux_ci_evidence(tmp_path, result_path) == 1


def test_linux_ci_evidence_verifier_fails_closed_for_missing_coverage(
    tmp_path,
) -> None:
    result_path = tmp_path / "all-regression.json"
    _write_linux_ci_evidence(tmp_path)
    (tmp_path / ".coverage.linux-unit-backend").unlink()

    assert run_tests.verify_linux_ci_evidence(tmp_path, result_path) == 1

    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["exit_code"] == 1


def test_declared_integration_shards_cover_every_test_domain() -> None:
    declared_paths = {
        Path(path) for _label, paths in run_tests.INTEGRATION_SHARDS for path in paths
    }
    actual_domains = {
        path
        for path in Path("tests/integration").iterdir()
        if path.is_dir() and any(path.rglob("test_*.py"))
    }

    assert declared_paths == actual_domains


def test_ui_gate_runs_every_ui_domain_in_isolated_processes(
    pytest_calls,
) -> None:
    assert run_tests.main(["ui"]) == 0

    expected_paths = {
        Path(path).as_posix()
        for _label, paths in run_tests.UI_UNIT_SHARDS
        for path in paths
    }
    root_tests = {path.as_posix() for path in Path("tests/unit/ui").glob("test_*.py")}
    domain_paths = {
        path.as_posix()
        for path in Path("tests/unit/ui").iterdir()
        if path.is_dir() and any(path.rglob("test_*.py"))
    }

    assert expected_paths == root_tests | domain_paths
    assert pytest_calls == [
        ("--capture=sys", *paths, "-q") for _label, paths in run_tests.UI_UNIT_SHARDS
    ]


def test_ui_shard_paths_are_portable_posix_cli_arguments() -> None:
    assert all(
        "\\" not in path for _label, paths in run_tests.UI_UNIT_SHARDS for path in paths
    )


def test_llm_gate_runs_every_native_domain_in_isolated_processes(
    pytest_calls,
) -> None:
    assert run_tests.main(["llm"]) == 0

    root = Path("tests/unit/llm")
    root_tests = {path.as_posix() for path in root.glob("test_*.py")}
    domain_paths = {
        path.as_posix()
        for path in root.iterdir()
        if path.is_dir() and any(path.rglob("test_*.py"))
    }
    executed_paths = {
        path
        for call in pytest_calls
        for path in call
        if path.startswith("tests/unit/llm")
    }

    assert executed_paths == root_tests | domain_paths
    assert len(pytest_calls) == len(domain_paths) + 1
    assert all("tests/unit/llm" not in call for call in pytest_calls)


def test_default_unit_gate_uses_the_llm_native_process_boundaries(
    pytest_calls,
) -> None:
    assert run_tests.main(["unit"]) == 0

    llm_calls = [
        call
        for call in pytest_calls
        if any(path.startswith("tests/unit/llm") for path in call)
    ]
    assert len(llm_calls) == len(run_tests.LLM_UNIT_SHARDS)
    assert all("tests/unit/llm" not in call for call in llm_calls)


def test_default_unit_gate_uses_the_ui_native_process_boundaries(
    pytest_calls,
) -> None:
    assert run_tests.main(["unit"]) == 0

    ui_calls = [
        call
        for call in pytest_calls
        if any(path.startswith("tests/unit/ui") for path in call)
    ]
    assert len(ui_calls) == len(run_tests.UI_UNIT_SHARDS)
    assert all("tests/unit/ui" not in call for call in ui_calls)


def test_retired_mcp_gate_is_not_exposed_by_test_runner() -> None:
    parser = run_tests._parse_cli

    with pytest.raises(SystemExit):
        parser(["mcp-compatibility"])


def test_shard_runtime_args_keep_ci_evidence_isolated(
    monkeypatch,
    tmp_path,
) -> None:
    junit_dir = tmp_path / "junit"
    monkeypatch.setenv("XBL_TEST_JUNIT_DIR", str(junit_dir))
    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")

    args = run_tests._shard_runtime_args(
        gate_name="Integration",
        label="UI",
    )

    assert args == (
        f"--junitxml={junit_dir / 'integration-ui.xml'}",
        "--cov=XBrainLab",
        "--cov-append",
        "--cov-report=",
        "--cov-fail-under=0",
    )


def test_main_owns_one_complete_coverage_lifecycle(monkeypatch, tmp_path) -> None:
    calls: list[tuple[str, ...]] = []
    summary_path = tmp_path / "coverage.json"

    def record_command(args, **kwargs):
        assert kwargs == {"cwd": run_tests.ROOT, "check": False}
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0)

    def fake_dispatch(command, sink):
        assert command == "all"
        assert sink is None
        calls.append(("dispatch",))

    def verify_summary(path: Path) -> int:
        calls.append(("verify", str(path)))
        return 0

    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")
    monkeypatch.setattr(run_tests.subprocess, "run", record_command)
    monkeypatch.setattr(run_tests, "_dispatch", fake_dispatch)
    monkeypatch.setattr(run_tests, "LOCAL_COVERAGE_SUMMARY_PATH", summary_path)
    monkeypatch.setattr(run_tests, "verify_coverage_summary", verify_summary)

    assert run_tests.main(["all"]) == 0
    assert calls == [
        (sys.executable, "-m", "coverage", "erase"),
        ("dispatch",),
        (sys.executable, "-m", "coverage", "report", "--fail-under=0"),
        (sys.executable, "-m", "coverage", "json", "-o", str(summary_path)),
        ("verify", str(summary_path)),
    ]


def test_main_does_not_report_partial_coverage_after_shard_failure(
    monkeypatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def record_command(args, **kwargs):
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0)

    def fail_dispatch(command, sink):
        calls.append(("dispatch",))
        raise SystemExit(1)

    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")
    monkeypatch.setattr(run_tests.subprocess, "run", record_command)
    monkeypatch.setattr(run_tests, "_dispatch", fail_dispatch)

    assert run_tests.main(["all"]) == 1
    assert calls == [
        (sys.executable, "-m", "coverage", "erase"),
        ("dispatch",),
    ]


def test_linux_ci_covered_group_defers_coverage_report_until_aggregate(
    monkeypatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def record_command(args, **kwargs):
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.delenv("XBL_TEST_COVERAGE", raising=False)
    monkeypatch.setattr(run_tests.subprocess, "run", record_command)
    monkeypatch.setattr(
        run_tests,
        "_dispatch",
        lambda command, sink: calls.append(("dispatch", command)),
    )

    assert run_tests.main(["linux-unit-backend"]) == 0
    assert calls == [
        (sys.executable, "-m", "coverage", "erase"),
        ("dispatch", "linux-unit-backend"),
    ]


def test_linux_ci_wall_clock_group_disables_coverage_instrumentation(
    monkeypatch,
) -> None:
    observed: list[tuple[str, bool]] = []
    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")

    def capture_dispatch(command, sink):
        observed.append((command, "XBL_TEST_COVERAGE" in os.environ))

    monkeypatch.setattr(run_tests, "_dispatch", capture_dispatch)

    assert run_tests.main(["linux-integration-agent-timing"]) == 0
    assert observed == [("linux-integration-agent-timing", False)]


def _coverage_summary(
    *,
    statements: int = 100,
    covered_lines: int = 85,
    branches: int = 100,
    covered_branches: int = 0,
) -> dict[str, object]:
    return {
        "meta": {"branch_coverage": True},
        "totals": {
            "num_statements": statements,
            "covered_lines": covered_lines,
            "num_branches": branches,
            "covered_branches": covered_branches,
        },
    }


def test_coverage_verifier_enforces_line_floor_not_branch_baseline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(
        json.dumps(_coverage_summary(covered_branches=1)), encoding="utf-8"
    )

    assert run_tests.verify_coverage_summary(coverage_json) == 0
    assert "Line coverage: 85.00%" in capsys.readouterr().out


def test_coverage_verifier_rejects_low_line_coverage_even_with_full_branches(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(
        json.dumps(_coverage_summary(covered_lines=84, covered_branches=100)),
        encoding="utf-8",
    )

    assert run_tests.verify_coverage_summary(coverage_json) == 1
    assert "below the required 85%" in capsys.readouterr().err


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"totals": {}},
        {"meta": {"branch_coverage": False}, "totals": {}},
        _coverage_summary(statements=0, covered_lines=0),
        _coverage_summary(covered_lines=101),
        {"totals": {"num_statements": 100, "covered_lines": 100}},
    ],
)
def test_coverage_verifier_fails_closed_for_missing_or_invalid_evidence(
    tmp_path: Path,
    payload: dict,
) -> None:
    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text(json.dumps(payload), encoding="utf-8")

    assert run_tests.verify_coverage_summary(coverage_json) == 1


def test_coverage_verifier_fails_closed_for_missing_file(tmp_path: Path) -> None:
    assert run_tests.verify_coverage_summary(tmp_path / "coverage.json") == 1


def test_coverage_verifier_fails_closed_for_empty_file(tmp_path: Path) -> None:
    coverage_json = tmp_path / "coverage.json"
    coverage_json.write_text("", encoding="utf-8")

    assert run_tests.verify_coverage_summary(coverage_json) == 1


def test_coverage_verifier_requires_a_coverage_json_argument() -> None:
    assert run_tests.main(["verify-coverage"]) == 2


@pytest.mark.parametrize("failing_command", ["erase", "report", "json"])
def test_main_fails_closed_for_unusable_coverage_data(
    monkeypatch,
    tmp_path,
    failing_command,
) -> None:
    result_path = tmp_path / "all.json"
    dispatched = False

    def run_coverage(args, **kwargs):
        return_code = 1 if failing_command in args else 0
        return subprocess.CompletedProcess(args, return_code)

    def fake_dispatch(command, sink):
        nonlocal dispatched
        dispatched = True

    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")
    monkeypatch.setattr(run_tests.subprocess, "run", run_coverage)
    monkeypatch.setattr(run_tests, "_dispatch", fake_dispatch)
    monkeypatch.setattr(
        run_tests, "LOCAL_COVERAGE_SUMMARY_PATH", tmp_path / "coverage.json"
    )

    assert run_tests.main(["all", "--result-json", str(result_path)]) == 1
    assert dispatched is (failing_command in {"report", "json"})
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["exit_code"] == 1


def test_main_fails_closed_when_local_line_gate_rejects_aggregate(
    monkeypatch,
    tmp_path,
) -> None:
    result_path = tmp_path / "all.json"
    dispatched = False

    def fake_dispatch(command, sink):
        nonlocal dispatched
        dispatched = True

    monkeypatch.setenv("XBL_TEST_COVERAGE", "1")
    monkeypatch.setattr(run_tests, "_dispatch", fake_dispatch)
    monkeypatch.setattr(run_tests, "_run_coverage_command", lambda *_args: 0)
    monkeypatch.setattr(
        run_tests, "LOCAL_COVERAGE_SUMMARY_PATH", tmp_path / "coverage.json"
    )
    monkeypatch.setattr(run_tests, "verify_coverage_summary", lambda _path: 1)

    assert run_tests.main(["all", "--result-json", str(result_path)]) == 1
    assert dispatched is True
    assert json.loads(result_path.read_text(encoding="utf-8"))["exit_code"] == 1


def test_ci_uses_full_linux_and_focused_cross_platform_runners() -> None:
    workflow_text = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    jobs = workflow["jobs"]

    expected_checkout_ref = (
        "${{ github.event_name == 'pull_request' && "
        "github.event.pull_request.head.sha || github.sha }}"
    )
    checkout_steps = [
        step
        for job in jobs.values()
        for step in job.get("steps", ())
        if step.get("uses")
        == "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
    ]
    assert len(checkout_steps) == 12
    assert all(
        step.get("with") == {"ref": expected_checkout_ref} for step in checkout_steps
    )

    assert jobs["linux-shard"]["strategy"]["matrix"] == {
        "command": list(run_tests.LINUX_CI_COMMANDS),
    }
    assert jobs["platform-test"]["strategy"]["matrix"] == {
        "os": ["windows-latest", "macos-latest"],
        "command": list(run_tests.PLATFORM_CI_COMMANDS),
    }

    assert jobs["linux-shard"]["strategy"]["max-parallel"] == 8
    assert jobs["linux-shard"]["env"]["XBL_SHARED_CI_RUNNER"] == "1"
    assert jobs["platform-test"]["env"]["XBL_SHARED_CI_RUNNER"] == "1"
    linux_shard_steps = {
        step.get("name"): step for step in jobs["linux-shard"]["steps"]
    }
    assert linux_shard_steps["Record exact source provenance"]["if"] == "always()"
    sidecar_upload = linux_shard_steps["Upload source provenance sidecar"]
    assert sidecar_upload["with"]["name"] == (
        "linux-source-provenance-${{ matrix.command }}"
    )
    assert sidecar_upload["with"]["path"] == (
        "test-results/ci-source-provenance-${{ matrix.command }}.json"
    )
    linux_test_steps = {step.get("name"): step for step in jobs["linux-test"]["steps"]}
    assert linux_test_steps["Record aggregate checkout provenance"]["if"] == "always()"
    provenance_download = linux_test_steps["Download source provenance sidecars"]
    assert provenance_download["with"] == {
        "pattern": "linux-source-provenance-*",
        "path": "source-provenance",
    }
    assert workflow_text.count("scripts/dev/run_tests.py ${{ matrix.command }}") == 2
    assert "python -m scripts.dev.run_tests verify-linux-ci" in workflow_text
    assert "--provenance-dir source-provenance" in workflow_text
    assert "--expected-provenance linux-test-source-provenance.json" in workflow_text
    assert "python scripts/dev/run_tests.py verify-linux-ci" not in workflow_text
    assert "fetch-depth: 0" not in workflow_text
    assert "coverage combine test-results" in workflow_text
    assert "poetry run pytest tests/" not in workflow_text

    for job_name in (
        "human-like-product",
        "ui-default-visual",
        "ui-windows-dpi",
        "public-dataset-gate",
    ):
        steps = {step.get("name"): step for step in jobs[job_name]["steps"]}
        assert steps["Record exact source provenance"]["if"] == "always()"


def test_main_attests_aggregate_shard_completion(monkeypatch, tmp_path) -> None:
    result_path = tmp_path / "ui-suite.json"
    counts = {
        "collected": 3,
        "executed": 3,
        "passed": 3,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
        "deselected": 0,
    }

    def fake_dispatch(command, sink):
        assert command == "ui"
        assert sink is not None
        sink.append(
            build_attestation(
                runner=REQUIRED_PYTEST_RUNNER_ID,
                command_args=("tests/unit/ui", "-q"),
                exit_code=0,
                counts=counts,
                outcomes={
                    f"tests/unit/ui/test_example.py::test_{index}": "passed"
                    for index in range(3)
                },
            )
        )

    monkeypatch.setattr(run_tests, "_dispatch", fake_dispatch)

    assert run_tests.main(["ui", "--result-json", str(result_path)]) == 0
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["runner"] == "xbrainlab.sharded-test-runner"
    assert payload["command_args"] == ["ui"]
    assert payload["counts"] == counts
