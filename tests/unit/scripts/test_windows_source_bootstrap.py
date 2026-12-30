from __future__ import annotations

import io
import json
import signal
import subprocess
from pathlib import Path

import pytest

from scripts import windows_setup
from scripts.windows_setup import (
    CUDA_MINIMUM_DRIVER_MAJOR,
    MAXIMUM_INSTALLER_BYTES,
    POETRY_INSTALLER_COMMIT,
    POETRY_INSTALLER_SHA256,
    POETRY_INSTALLER_URL,
    POETRY_VERSION,
    ComputePlan,
    EnvironmentState,
    SetupError,
    _install_poetry,
    _recover_invalid_environment,
    _setup_environment,
    choose_compute_plan,
    poetry_sync_argv,
    run_model_download,
    select_model_id,
)
from XBrainLab.llm.core.model_catalog import (
    LOWER_MEMORY_LOCAL_MODEL_ID,
    PRIMARY_LOCAL_MODEL_ID,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("output", "expected_extra"),
    [
        ("", "cpu"),
        ("579.99, NVIDIA Test GPU", "cpu"),
        ("580.10, NVIDIA Test GPU", "cuda"),
        ("600.1, NVIDIA Test GPU", "cuda"),
    ],
)
def test_compute_plan_uses_cuda_13_driver_boundary(
    output: str,
    expected_extra: str,
) -> None:
    plan = choose_compute_plan(output, force_cpu=False)

    assert CUDA_MINIMUM_DRIVER_MAJOR == 580
    assert plan.extra == expected_extra


def test_explicit_cpu_wins_over_compatible_nvidia_driver() -> None:
    plan = choose_compute_plan(
        "600.1, NVIDIA Test GPU",
        force_cpu=True,
    )

    assert plan.extra == "cpu"
    assert plan.forced is True


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            json.dumps(
                {"local": {"model_name": LOWER_MEMORY_LOCAL_MODEL_ID, "enabled": True}}
            ),
            LOWER_MEMORY_LOCAL_MODEL_ID,
        ),
        *(
            (value, PRIMARY_LOCAL_MODEL_ID)
            for value in (
                None,
                "not json",
                "null",
                "[]",
                json.dumps({"local": None}),
                json.dumps({"local": []}),
                json.dumps({"local": {"model_name": "microsoft/Phi-4-mini-instruct"}}),
            )
        ),
    ],
)
def test_model_selection_preserves_settings(tmp_path, payload, expected):
    settings = tmp_path / "settings.json"
    if payload is not None:
        settings.write_text(payload, encoding="utf-8")
    assert select_model_id(settings) == expected
    if payload is None:
        assert not settings.exists()
    else:
        assert settings.read_bytes() == payload.encode("utf-8")


def test_poetry_sync_uses_one_explicit_windows_variant() -> None:
    executable = Path(r"C:\Tools\Poetry\poetry.exe")

    assert poetry_sync_argv(executable, "cuda") == [
        str(executable),
        "sync",
        "--with",
        "llm",
        "-E",
        "cuda",
        "--no-interaction",
    ]
    with pytest.raises(ValueError, match="cpu or cuda"):
        poetry_sync_argv(executable, "cpu,cuda")


@pytest.mark.parametrize(
    ("synchronous", "outcome", "expected", "messages"),
    [
        *((sync, "success", 0, ["25% Downloading", "done"]) for sync in (True, False)),
        *(
            (sync, "failure", 1, ["25% Downloading", "failed"])
            for sync in (True, False)
        ),
        (False, "cancel", 1, ["Cancelling model download...", "cancelled"]),
        (
            False,
            "no-terminal",
            3,
            ["Model download stopped without a terminal result."],
        ),
        (
            False,
            "busy",
            2,
            ["Model download could not start because the lifecycle is busy."],
        ),
    ],
)
def test_model_adapter_observes_terminal_and_restores_sigint(
    qapp, synchronous, outcome, expected, messages
):
    from PyQt6.QtCore import QEventLoop, QTimer

    from XBrainLab.llm.core.model_download_lifecycle import ModelDownloadLifecycle

    # Cache hits can publish a terminal before exec. For the same outcomes
    # also deliver through the actual Qt loop without contacting a model host.
    calls = []
    progress = []
    previous = signal.getsignal(signal.SIGINT)

    class Loop(QEventLoop):
        def exec(self):
            calls.append("exec")
            return super().exec()

        def quit(self):
            calls.append("quit")
            super().quit()

    class Download(ModelDownloadLifecycle):
        def ensure_download(self, repo_id, cache_dir):
            calls.append((repo_id, cache_dir))
            if outcome == "busy":
                return False
            if synchronous:
                self.finish()
            else:
                QTimer.singleShot(0, self.finish)
            return True

        def finish(self):
            if outcome == "cancel":
                handler = signal.getsignal(signal.SIGINT)
                assert callable(handler)
                handler(signal.SIGINT, None)
            elif outcome == "no-terminal":
                loop.exit()
            else:
                self.progress.emit(25, "Downloading")
                self.terminal.emit(
                    outcome == "success", "done" if outcome == "success" else "failed"
                )

        def request_cancel(self):
            calls.append("cancel")
            self.terminal.emit(False, "cancelled")
            return True

    loop = Loop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.exit)
    timer.start(5000)
    result = run_model_download(
        PRIMARY_LOCAL_MODEL_ID,
        r"C:\cache\models",
        lifecycle_factory=Download,
        application=loop,
        emit=progress.append,
    )
    assert timer.isActive()
    timer.stop()
    assert signal.getsignal(signal.SIGINT) == previous
    assert result == expected
    assert progress == messages
    actions: list[object] = [(PRIMARY_LOCAL_MODEL_ID, r"C:\cache\models")]
    if not synchronous and outcome != "busy":
        actions.append("exec")
    if outcome == "cancel":
        actions.append("cancel")
    if outcome not in {"busy", "no-terminal"}:
        actions.append("quit")
    assert calls == actions


@pytest.fixture
def bootstrap_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("pyproject.toml", "poetry.lock", "run.py"):
        (tmp_path / name).touch()
    for kind in ("DATA", "CACHE", "CONFIG", "LOG", "MODEL_CACHE", "RAG_CACHE"):
        monkeypatch.setenv(f"XBRAINLAB_{kind}_DIR", str(tmp_path / kind))
    monkeypatch.setattr(windows_setup, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(windows_setup, "_validate_bootstrap_python", lambda: None)
    # Exercise both native executable searches with no host tools in scope.
    monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    usage = windows_setup.shutil.disk_usage(tmp_path)._replace(free=32 * 1024**3)
    monkeypatch.setattr(windows_setup.shutil, "disk_usage", lambda _path: usage)
    return tmp_path


def test_declining_plan_does_not_start_mutating_setup(
    bootstrap_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_path = bootstrap_source
    monkeypatch.setattr("sys.stdin", io.StringIO("no\n"))
    monkeypatch.setattr(
        windows_setup,
        "_setup_environment",
        lambda **_kwargs: pytest.fail("decline must not start setup"),
    )

    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert windows_setup.main([]) == 10
    output = capsys.readouterr().out
    assert "Continue with these changes?" in output
    assert "Setup cancelled" in output
    assert PRIMARY_LOCAL_MODEL_ID in output
    assert windows_setup.RAG_EMBEDDING_SPEC.repo_id in output
    assert set(tmp_path.rglob("*")) == before.keys()
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize(
    "rag_ready, no_launch", [(True, False), (True, True), (False, False)]
)
def test_workstation_prepares_only_rag_and_requires_verification_before_launch(
    bootstrap_source, monkeypatch, capsys, rag_ready, no_launch
):
    # Enough for the environment and embedding, insufficient for either Granite.
    usage = windows_setup.shutil.disk_usage(bootstrap_source)._replace(
        free=7_000_000_000
    )
    monkeypatch.setattr(windows_setup.shutil, "disk_usage", lambda _path: usage)
    assert windows_setup.main(["--workstation", "--plan-only"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["model"] is None
    assert plan["rag"]["id"] == windows_setup.RAG_EMBEDDING_SPEC.repo_id
    assert plan["rag"]["download_required"] is True
    assert not any(p.is_dir() for p in bootstrap_source.iterdir())

    commands = []

    def record_run(argv, **_kwargs):
        commands.append(argv)
        if "--prepare-rag" in argv and not rag_ready:
            raise SetupError("RAG verification failed")

    environment = EnvironmentState(bootstrap_source / ".venv", "valid", "reuse")
    monkeypatch.setattr(windows_setup, "_inspect_environment", lambda _: environment)
    monkeypatch.setattr(windows_setup, "_resolve_poetry", lambda *_: Path("poetry.exe"))
    monkeypatch.setattr(windows_setup, "_start_log", lambda path: path / "setup.log")
    monkeypatch.setattr(
        windows_setup,
        "_runtime_probe",
        lambda *_: {"torch": "2.11.0+cpu", "cuda_available": False},
    )
    monkeypatch.setattr(windows_setup, "_run", record_run)
    args = ["--workstation", "--yes"]
    if no_launch:
        args.append("--no-launch")
    assert windows_setup.main(args) == (0 if rag_ready else 1)
    output = capsys.readouterr()
    assert "Workstation" in output.out and PRIMARY_LOCAL_MODEL_ID not in output.out
    assert ("setup is complete" in output.out) == rag_ready
    if not rag_ready:
        assert "setup-windows.cmd -Workstation" in output.err
    assert not any("--download-model" in cmd for cmd in commands)
    assert sum("--prepare-rag" in cmd for cmd in commands) == 1
    launches = [cmd[1:] for cmd in commands if bootstrap_source / "run.py" in cmd]
    expected = [[bootstrap_source / "run.py"]] if rag_ready and not no_launch else []
    assert launches == expected
    if no_launch:
        assert "Launch later with:" in output.out and "--model" not in output.out
    assert not (bootstrap_source / "CONFIG" / "settings.json").exists()


def test_invalid_environment_is_preserved_by_rename(tmp_path: Path) -> None:
    environment = tmp_path / ".venv"
    environment.mkdir()
    marker = environment / "owned.txt"
    marker.write_text("keep", encoding="utf-8")

    _recover_invalid_environment(
        EnvironmentState(environment, "invalid", "rename"),
    )

    backups = list(tmp_path.glob(".venv.invalid-*"))
    assert not environment.exists()
    assert len(backups) == 1
    assert (backups[0] / "owned.txt").read_text(encoding="utf-8") == "keep"


class _InstallerResponse(io.BytesIO):
    def __init__(self, payload: bytes, url: str, timeout: int):
        super().__init__(payload)
        self.url = url
        self.timeout = timeout
        self.read_sizes: list[int] = []

    def geturl(self):
        return self.url

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


def _serve_installer(monkeypatch, payload, final_url):
    responses: list[_InstallerResponse] = []

    def urlopen(request, timeout):
        assert request.full_url == POETRY_INSTALLER_URL
        response = _InstallerResponse(payload, final_url, timeout)
        responses.append(response)
        return response

    monkeypatch.setattr(windows_setup.urllib.request, "urlopen", urlopen)
    return responses


@pytest.mark.parametrize(
    ("final_url", "payload", "error", "expected_read_sizes"),
    [
        (
            "http://example.invalid/install-poetry.py",
            b"not read when the redirect is insecure",
            "redirect was not HTTPS",
            [],
        ),
        (
            "https://example.invalid/install-poetry.py",
            b"x" * (MAXIMUM_INSTALLER_BYTES + 1),
            "exceeded the expected size limit",
            [MAXIMUM_INSTALLER_BYTES + 1],
        ),
        (
            "https://example.invalid/install-poetry.py",
            b"wrong checksum fixture",
            "checksum did not match",
            [MAXIMUM_INSTALLER_BYTES + 1],
        ),
    ],
    ids=["insecure-redirect", "oversized-body", "checksum-mismatch"],
)
def test_poetry_installer_rejection_never_writes_or_executes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    final_url: str,
    payload: bytes,
    error: str,
    expected_read_sizes: list[int],
) -> None:
    responses = _serve_installer(monkeypatch, payload, final_url)
    monkeypatch.setattr(
        windows_setup,
        "_run",
        lambda *_args, **_kwargs: pytest.fail("unverified installer was executed"),
    )
    destination = tmp_path / "install-poetry.py"

    with pytest.raises(SetupError, match=error):
        windows_setup._download_poetry_installer(destination)
    assert not destination.exists()

    with pytest.raises(SetupError, match=error):
        _install_poetry(
            Path("python.exe"),
            tmp_path / "poetry",
            tmp_path,
        )

    assert [response.timeout for response in responses] == [60, 60]
    assert all(response.closed for response in responses)
    assert [response.read_sizes for response in responses] == [
        expected_read_sizes,
        expected_read_sizes,
    ]


def test_verified_poetry_installer_fixture_writes_exact_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = b"verified installer fixture\n"
    fixture_digest = "c78518d18e57979ae32c87d35c08ee20eb388d98b488c568162e57734dcfab79"  # pragma: allowlist secret - SHA256 of public test bytes

    responses = _serve_installer(
        monkeypatch, fixture, "https://example.invalid/install-poetry.py"
    )
    monkeypatch.setattr(windows_setup, "POETRY_INSTALLER_SHA256", fixture_digest)
    destination = tmp_path / "install-poetry.py"

    windows_setup._download_poetry_installer(destination)

    [response] = responses
    assert response.timeout == 60 and response.closed
    assert response.read_sizes == [MAXIMUM_INSTALLER_BYTES + 1]
    assert destination.read_bytes() == fixture


def test_existing_environment_no_launch_prepares_both_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = tmp_path / ".venv"
    python = environment / "Scripts" / "python.exe"
    poetry = tmp_path / "poetry.exe"
    commands: list[list[str]] = []
    monkeypatch.setenv("XBRAINLAB_RAG_CACHE_DIR", str(tmp_path / "rag"))

    monkeypatch.setattr(
        windows_setup,
        "_inspect_environment",
        lambda _path: EnvironmentState(environment, "valid", "reuse"),
    )
    monkeypatch.setattr(
        windows_setup,
        "_runtime_probe",
        lambda *_args: {"torch": "2.11.0+cu130", "cuda_available": True},
    )

    def record_run(argv, **_kwargs):
        commands.append([str(item) for item in argv])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(windows_setup, "_run", record_run)
    _setup_environment(
        repo_root=tmp_path,
        bootstrap_python=Path("python.exe"),
        environment_state=EnvironmentState(environment, "valid", "reuse"),
        poetry=poetry,
        poetry_home=tmp_path / "poetry-home",
        poetry_cache=tmp_path / "poetry-cache",
        model_id=PRIMARY_LOCAL_MODEL_ID,
        model_cache=tmp_path / "models",
        compute=ComputePlan("cuda", False, "600.1", "GPU", "compatible"),
        no_launch=True,
    )

    assert any(command[:2] == [str(poetry), "sync"] for command in commands)
    [download] = [command for command in commands if "--download-model" in command]
    assert download[0] == str(python)
    assert download[-4:] == [
        "--download-model",
        PRIMARY_LOCAL_MODEL_ID,
        "--cache-dir",
        str(tmp_path / "models"),
    ]
    assert commands[-1][-1] == "--prepare-rag"
    assert not any(str(tmp_path / "run.py") in command for command in commands)
    assert commands[-1][0] == str(python)


def test_setup_plan_exposes_pinned_embedding_without_creating_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rag_root = tmp_path / "RAG 新機 cache"
    monkeypatch.setenv("XBRAINLAB_RAG_CACHE_DIR", str(rag_root))
    plan = windows_setup._build_plan(
        repo_root=tmp_path,
        compute=ComputePlan("cpu", True, None, None, "test"),
        environment=EnvironmentState(tmp_path / ".venv", "valid", "reuse"),
        poetry=None,
        poetry_home=tmp_path / "poetry",
        model_id=PRIMARY_LOCAL_MODEL_ID,
        model_cache=tmp_path / "models",
    )
    rag = plan["rag"]
    assert rag["revision"] == windows_setup.RAG_EMBEDDING_SPEC.revision
    assert rag["source"].startswith("https://huggingface.co/sentence-transformers/")
    assert rag["license"] == "Apache-2.0"
    assert rag["estimated_download_gb"] == 0.10
    assert rag["download_required"] is True
    assert rag["cache"] == str(rag_root / "models")
    assert not rag_root.exists()


def test_combined_cache_budget_rechecks_actual_growth_across_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rag_root = tmp_path / "rag"
    model_root = tmp_path / "generation"
    monkeypatch.setenv("XBRAINLAB_RAG_CACHE_DIR", str(rag_root))
    sizes = {
        str(model_root.resolve()): 19_950_000_000,
        str((rag_root / "models").resolve()): 90_000_000,
    }
    monkeypatch.setattr(windows_setup, "cache_usage_bytes", sizes.__getitem__)
    with pytest.raises(SetupError, match=r"Combined.*20 GB"):
        windows_setup._check_combined_cache_budget(model_root)
    sizes[str(model_root.resolve())] = 19_850_000_000
    windows_setup._check_combined_cache_budget(model_root)
    with pytest.raises(SetupError, match=r"Combined.*20 GB"):
        windows_setup._check_combined_cache_budget(
            model_root, pending_download_bytes=100_000_000
        )


@pytest.mark.parametrize("download_result", [0, 1, 2, 3, 130])
def test_rag_setup_verifies_only_after_download_success(
    tmp_path, monkeypatch, download_result
):
    requests = []
    verification = []
    monkeypatch.setenv("XBRAINLAB_RAG_CACHE_DIR", str(tmp_path / "RAG"))

    def download(model_id, cache):
        requests.append((model_id, cache))
        return download_result

    def run(argv, **kwargs):
        verification.append((argv, kwargs))

    monkeypatch.setattr(windows_setup, "run_model_download", download)
    monkeypatch.setattr(windows_setup, "_run", run)
    assert windows_setup.prepare_rag() == download_result
    assert requests == [
        ("sentence-transformers/all-MiniLM-L6-v2", str(tmp_path / "RAG" / "models"))
    ]
    if download_result:
        assert not verification
        return
    ((argv, options),) = verification
    assert argv[-1] == "--verify-rag-offline"
    assert Path(argv[-2]).name == "windows_setup.py"
    assert options["env"]["HF_HUB_OFFLINE"] == "1"
    assert options["env"]["TRANSFORMERS_OFFLINE"] == "1"
    assert options["env"]["CUDA_VISIBLE_DEVICES"] == ""
    assert options["timeout"] == 180


def test_rag_setup_propagates_offline_verification_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_setup, "run_model_download", lambda *_args: 0)

    def reject(*_args, **_kwargs):
        raise SetupError("Offline RAG verification failed")

    monkeypatch.setattr(windows_setup, "_run", reject)
    with pytest.raises(SetupError, match="Offline RAG"):
        windows_setup.prepare_rag()


def test_offline_install_probe_rejects_missing_cache_without_creating_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "empty RAG cache"
    monkeypatch.setenv("XBRAINLAB_RAG_CACHE_DIR", str(root))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    with pytest.raises(SetupError, match="Pinned RAG embedding"):
        windows_setup.verify_rag_offline()
    assert not root.exists()


def test_public_windows_bootstrap_is_repo_relative_and_policy_bounded() -> None:
    cmd = (REPO_ROOT / "setup-windows.cmd").read_text(encoding="utf-8")
    powershell = (
        REPO_ROOT / "scripts" / "launchers" / "xbrainlab_windows_setup.ps1"
    ).read_text(encoding="utf-8")
    python_source = (REPO_ROOT / "scripts" / "windows_setup.py").read_text(
        encoding="utf-8"
    )

    assert "%~dp0" in cmd
    assert "-ExecutionPolicy Bypass" in cmd
    assert '"%XBRAINLAB_SETUP_PS1%" %*' in cmd
    assert "D:\\workspace" not in cmd

    assert "Python.Python.3.12" in powershell
    assert "--scope user" in powershell
    assert "windows_setup.py" in powershell
    assert "git pull" not in powershell.lower()
    assert "nvidia" not in powershell.lower()
    assert "huggingface" not in powershell.lower()

    assert POETRY_VERSION == "2.3.4"
    assert len(POETRY_INSTALLER_SHA256) == 64
    assert POETRY_INSTALLER_COMMIT in POETRY_INSTALLER_URL
    assert "snapshot_download" not in python_source
    assert "ModelDownloadLifecycle" in python_source
    assert "ensure_download" in python_source
    assert "git pull" not in python_source.lower()
    assert "shell=True" not in python_source
