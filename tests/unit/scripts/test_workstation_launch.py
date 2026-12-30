"""Exercise the standalone workstation launcher with a harmless local executable."""

# Fixed local CLI and generated fixture executable only.
# ruff: noqa: S603
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux workstation CLI")


@pytest.fixture
def launcher(tmp_path):
    script = tmp_path / "start_server.sh"
    shutil.copy(
        Path(__file__).resolve().parents[3] / "workstation" / script.name, script
    )
    command = tmp_path / ".venv/bin/vllm"
    command.parent.mkdir(parents=True)
    command.write_text(
        '#!/bin/bash\necho "$CUDA_VISIBLE_DEVICES $HF_HUB_OFFLINE"\nprintf "%s\\n" "$@"\n'
    )
    command.chmod(0o700)
    model = "ibm-granite/granite-3.3-2b-instruct"
    version = "707f574c62054322f6b5b04b6d075f0a8f05e0f0"  # pragma: allowlist secret
    snapshot = (
        tmp_path
        / "shared models"
        / ("models--" + model.replace("/", "--"))
        / "snapshots"
        / version
    )
    env = dict(os.environ, XBRAINLAB_MODEL_CACHE_DIR=str(tmp_path / "shared models"))
    env.pop("CUDA_VISIBLE_DEVICES", None)
    args = [
        "bash",
        str(script),
        "--model",
        "granite-3.3-2b",
        "--gpu",
        "2",
        "--port",
        "8822",
    ]
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").touch()
    (snapshot / "model.safetensors").touch()
    return command, args, env, snapshot


def test_workstation_uses_exact_cache_and_private_port(launcher):
    _, args, env, snapshot = launcher
    model = "ibm-granite/granite-3.3-2b-instruct"
    result = subprocess.check_output(
        [*args, "--verbose"], env=env, text=True, timeout=5
    ).splitlines()
    assert "2 1" in result
    assert result[result.index("serve") + 1] == str(snapshot)
    for key, value in (
        ("--host", "127.0.0.1"),
        ("--port", "8822"),
        ("--served-model-name", model),
        ("--max-model-len", "8192"),
    ):
        assert result[result.index(key) + 1] == value
    assert subprocess.run(
        [*args, "--port", "99999"], check=False, env=env, timeout=5
    ).returncode


def test_missing_model_does_not_start_server(launcher):
    _, args, env, snapshot = launcher
    (snapshot / "config.json").unlink()
    failed = subprocess.run(args, check=False, env=env, capture_output=True, timeout=5)
    assert failed.returncode and b"serve" not in failed.stdout
    assert b"Missing" in failed.stderr


def test_quiet_progress_preserves_diagnostics(launcher, tmp_path):
    command, args, env, _ = launcher
    command.write_text("""#!/bin/bash
echo 'internal path and low-level warnings' >&2
echo 'Loading model from scratch...'
echo 'INFO:     Application startup complete.' >&2
echo 'INFO:     127.0.0.1 POST /v1/chat/completions 200 OK'
echo 'INFO:     Shutting down' >&2
echo 'INFO:     Application shutdown complete.' >&2
echo 'resource_tracker: cleanup details' >&2
""")
    output = subprocess.check_output(
        args, env=env, text=True, stderr=subprocess.STDOUT, timeout=5
    )
    assert "Granite 3.3 2B" in output and "GPU 2" in output
    assert output.index("Loading") < output.index("Ready") < output.index("Stopped")
    assert "http://127.0.0.1:8822/v1" in output and "Ctrl+C" in output
    assert len(output.splitlines()) <= 9
    [log] = (tmp_path / "logs").glob("*.log")
    assert log.stat().st_mode & 0o077 == 0
    for detail in ("internal path", "POST", "resource_tracker"):
        assert detail not in output
        assert detail in log.read_text()


@pytest.mark.parametrize(
    ("detail", "hint"),
    [
        ("OSError: [Errno 98] Address already in use", "Port 8822"),
        ("CUDA out of memory", "GPU 2"),
        ("Traceback: unexpected failure", "failed"),
    ],
)
def test_startup_failure_returns_original_status_and_log(
    launcher, tmp_path, detail, hint
):
    command, args, env, _ = launcher
    command.write_text(f"#!/bin/bash\necho '{detail}' >&2\nexit 17\n")
    for _attempt in range(2):
        result = subprocess.run(
            args, env=env, check=False, text=True, capture_output=True, timeout=5
        )
        assert result.returncode == 17
        output = result.stdout + result.stderr
        assert hint in output and "Ready" not in output and detail not in output
        assert "logs/" in output
    logs = list((tmp_path / "logs").glob("*.log"))
    assert len(logs) == 2 and all(detail in path.read_text() for path in logs)


def test_terminal_keeps_failure_after_server_cleanup(launcher):
    command, args, env, _ = launcher
    command.write_text("""#!/bin/bash
echo 'OSError: Address already in use' >&2
echo 'INFO:     Application shutdown complete.' >&2
exit 17
""")
    # The SSH session ends with the foreground process. A pipe without a
    # terminal can hide a race where an asynchronous reporter loses its output.
    terminal = shutil.which("script")
    assert terminal, "The PTY test needs util-linux script"
    result = subprocess.run(
        [terminal, "-qec", shlex.join(args), "/dev/null"],
        check=False,
        env=env,
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 17
    assert "Port 8822" in result.stdout and "Details" in result.stdout
    assert "Stopped" not in result.stdout


def test_gpu_selection_respects_existing_allocation(launcher):
    _, args, env, _ = launcher
    # Exercise the default independently of the explicit --gpu in the fixture.
    index = args.index("--gpu")
    default = args[:index] + args[index + 2 :] + ["--verbose"]
    env["CUDA_VISIBLE_DEVICES"] = "3,2"
    assert (
        "3 1"
        in subprocess.check_output(default, env=env, text=True, timeout=5).splitlines()
    )
    assert (
        "2 1"
        in subprocess.check_output(
            [*args, "--verbose"], env=env, text=True, timeout=5
        ).splitlines()
    )
    for mask in ("3", "", "-1", "-1,2", "3,,2"):
        env["CUDA_VISIBLE_DEVICES"] = mask
        result = subprocess.run(
            [*args, "--verbose"], env=env, capture_output=True, timeout=5, check=False
        )
        assert result.returncode != 0 and b"serve" not in result.stdout
