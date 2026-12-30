"""Exercise the standalone workstation launcher with a harmless local executable."""

# Fixed local CLI and generated fixture executable only.
# ruff: noqa: S603
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux workstation CLI")


def test_workstation_uses_exact_cache_and_private_port(tmp_path):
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
    failed = subprocess.run(args, check=False, env=env, capture_output=True, timeout=5)
    assert failed.returncode and b"serve" not in failed.stdout
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").touch()
    (snapshot / "model.safetensors").touch()
    result = subprocess.check_output(args, env=env, text=True, timeout=5).splitlines()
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
