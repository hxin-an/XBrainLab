from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import time
from unittest.mock import call, create_autospec

import psutil
import pytest

from scripts.dev import owned_process_bootstrap, owned_process_group

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "killpg") or not hasattr(signal, "SIGKILL"),
    reason="requires the POSIX process-group signal contract",
)


class _FakeProcess:
    def __init__(self, *, running: bool = True) -> None:
        self.pid = 4321
        self.stdin: io.StringIO | None = None
        self.running = running
        self.signals: list[int] = []
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return None if self.running else 0

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.running = False
        return 0


@pytest.fixture
def windows_process(monkeypatch) -> _FakeProcess:
    monkeypatch.setattr(owned_process_group, "_platform_name", lambda: "nt")
    return _FakeProcess()


@pytest.mark.parametrize("force", [False, True], ids=["graceful", "forced"])
def test_windows_taskkill_targets_only_the_owned_pid_tree(
    monkeypatch, windows_process, force
) -> None:
    calls: list[list[str]] = []

    def taskkill(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(
        owned_process_group.shutil, "which", lambda name: "taskkill.exe"
    )
    monkeypatch.setattr(subprocess, "run", taskkill)
    assert owned_process_group.creation_kwargs() == {
        "creationflags": owned_process_group.WINDOWS_NEW_PROCESS_GROUP,
        "start_new_session": False,
    }

    owned_process_group.signal_owned_group(windows_process, force=force)

    expected = ["taskkill.exe", "/PID", "4321", "/T"]
    if force:
        expected.append("/F")
    assert calls == [expected]
    assert "/IM" not in calls[0]
    assert windows_process.signals == []
    assert not windows_process.terminated
    assert not windows_process.killed


@pytest.mark.parametrize("force", [False, True], ids=["graceful", "forced"])
def test_windows_fallback_without_taskkill(monkeypatch, windows_process, force) -> None:
    monkeypatch.setattr(owned_process_group.shutil, "which", lambda name: None)

    owned_process_group.signal_owned_group(windows_process, force=force)

    expected = [] if force else [owned_process_group.WINDOWS_CTRL_BREAK_EVENT]
    assert windows_process.signals == expected
    assert not windows_process.terminated
    assert windows_process.killed is force


@pytest.fixture
def posix_group_signals(monkeypatch):
    monkeypatch.setattr(owned_process_group, "_platform_name", lambda: "posix")
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        owned_process_group.os,
        "killpg",
        lambda pid, sig: calls.append((pid, sig)),
        raising=False,
    )
    return calls


@pytest.mark.platform_contract
@POSIX_ONLY
@pytest.mark.parametrize("running", [True, False], ids=["live-leader", "exited-leader"])
def test_posix_force_targets_only_the_owned_session(
    posix_group_signals, running
) -> None:
    process = _FakeProcess(running=running)

    owned_process_group.signal_owned_group(process, force=True)

    assert owned_process_group.creation_kwargs() == {
        "creationflags": 0,
        "start_new_session": True,
    }
    assert posix_group_signals == [(4321, signal.SIGKILL)]


@pytest.mark.platform_contract
@POSIX_ONLY
def test_posix_orphaned_group_permission_error_does_not_escape_or_widen_cleanup(
    monkeypatch,
) -> None:
    monkeypatch.setattr(owned_process_group, "_platform_name", lambda: "posix")
    process = _FakeProcess(running=False)
    monkeypatch.setattr(
        owned_process_group.os,
        "killpg",
        lambda _pid, _sig: (_ for _ in ()).throw(PermissionError("orphaned group")),
        raising=False,
    )

    owned_process_group.signal_owned_group(process, force=True)

    assert process.killed is False
    assert process.terminated is False


@pytest.fixture
def exited_windows_owner(monkeypatch, windows_process):
    calls: list[str] = []

    class FakeJob:
        def __init__(self, process) -> None:
            assert process is windows_process
            assert process.pid == 4321

        def has_active_processes(self) -> bool:
            calls.append("inspect")
            return False

        def terminate(self) -> None:
            calls.append("terminate")

        def close(self) -> None:
            calls.append("close")

    windows_process.running = False
    monkeypatch.setattr(owned_process_group, "_WindowsJobHandle", FakeJob)
    return owned_process_group.own_process_group(windows_process), calls


def test_windows_owner_closes_job_after_parent_already_exited(exited_windows_owner):
    owner, calls = exited_windows_owner
    owner.close()
    assert calls == ["terminate", "close"]


def test_windows_owner_observes_job_quiescence_without_terminating(
    exited_windows_owner,
):
    owner, calls = exited_windows_owner
    assert owner.wait_for_exit(0) is True
    assert calls == ["inspect"]


@pytest.mark.platform_contract
@POSIX_ONLY
def test_posix_owner_reports_surviving_group_without_signalling(monkeypatch) -> None:
    monkeypatch.setattr(owned_process_group, "_platform_name", lambda: "posix")
    monkeypatch.setattr(
        owned_process_group,
        "_posix_group_exists",
        lambda _pid: True,
    )
    process = _FakeProcess(running=False)
    owner = owned_process_group.own_process_group(process)

    assert owner.wait_for_exit(0) is False
    assert process.signals == []
    assert process.terminated is False
    assert process.killed is False


@pytest.mark.parametrize("assigned", [True, False], ids=["owned", "assignment-failed"])
def test_windows_spawn_releases_target_only_after_job_ownership(
    monkeypatch, windows_process, assigned
) -> None:
    events: list[str] = []

    class Handshake(io.StringIO):
        def write(self, value: str, /) -> int:
            assert value == "1"
            events.append("release")
            return super().write(value)

        def flush(self) -> None:
            events.append("flush")
            super().flush()

        def close(self) -> None:
            events.append("close-stdin")
            super().close()

    command = ["target.exe", "--value"] if assigned else ["target.exe"]
    windows_process.stdin = Handshake()

    def fake_popen(argv, **kwargs):
        events.append("spawn-bootstrap")
        assert argv[2:] == ["--", *command]
        assert kwargs["stdin"] is subprocess.PIPE
        return windows_process

    def assign_job(candidate):
        assert candidate is windows_process
        events.append("own-job")
        if not assigned:
            raise OSError("job assignment failed")
        return job

    job = object()
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(owned_process_group, "_WindowsJobHandle", assign_job)
    if assigned:
        spawned, owner = owned_process_group.spawn_owned_process(
            command.copy(), text=True
        )
        assert spawned is windows_process
        assert owner.process is spawned
        assert owner._windows_job is job
        assert events == [
            "spawn-bootstrap",
            "own-job",
            "release",
            "flush",
            "close-stdin",
        ]
    else:
        with pytest.raises(OSError, match="job assignment failed"):
            owned_process_group.spawn_owned_process(command.copy(), text=True)
        assert events == ["spawn-bootstrap", "own-job", "close-stdin"]
        assert windows_process.terminated or windows_process.killed
        assert not windows_process.running
    assert windows_process.stdin is None


@pytest.mark.parametrize(
    ("token", "command", "expected"),
    [
        (b"", ["target.exe"], owned_process_bootstrap.HANDSHAKE_FAILURE_EXIT_CODE),
        (b"1", ["target.exe", "--value"], 7),
    ],
)
def test_windows_bootstrap_requires_parent_handshake(
    monkeypatch, token, command, expected
):
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 7)

    monkeypatch.setattr(subprocess, "run", run)
    result = owned_process_bootstrap.run_after_handshake(
        command.copy(), io.BytesIO(token)
    )
    assert result == expected
    assert calls == ([command] if token else [])


def test_terminate_and_collect_never_uses_unbounded_communicate(monkeypatch) -> None:
    # Isolate OS signals while the real owner escalates after the first stalled read.
    signals: list[bool] = []
    monkeypatch.setattr(owned_process_group, "_platform_name", lambda: "posix")
    monkeypatch.setattr(
        owned_process_group,
        "signal_owned_group",
        lambda process, *, force: signals.append(force),
    )
    process = create_autospec(subprocess.Popen, instance=True)
    process.stdout = io.StringIO()
    process.stderr = io.StringIO()
    process.communicate.side_effect = subprocess.TimeoutExpired(
        cmd=["owned-check"],
        timeout=0.01,
        output="partial stdout",
        stderr="partial stderr",
    )
    owner = owned_process_group.own_process_group(process)

    stdout, stderr = owned_process_group.terminate_and_collect(
        process, owner, grace_seconds=0.01
    )

    assert process.communicate.call_args_list == [
        call(timeout=0.01),
        call(timeout=0.01),
    ]
    assert signals == [False, True]
    process.wait.assert_called_once_with(timeout=0.01)
    assert process.stdout.closed and process.stderr.closed
    assert stdout == "partial stdout"
    assert stderr == "partial stderr"


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "nt", reason="requires native Windows Job Objects")
@pytest.mark.parametrize("parent_exits", [False, True])
def test_native_windows_owner_reaps_descendant_after_parent_lifecycle(
    tmp_path, parent_exits
) -> None:
    child_pid_path = tmp_path / "owned-child.pid"
    source = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "print('child started', flush=True); "
        "ready = pathlib.Path(sys.argv[1]); "
        "ready.with_suffix('.tmp').write_text(str(child.pid)); "
        "ready.with_suffix('.tmp').replace(ready); "
        + ("" if parent_exits else "time.sleep(30)")
    )
    process, owner = owned_process_group.spawn_owned_process(
        [sys.executable, "-c", source, str(child_pid_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not child_pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child_pid_path.exists(), "Owned child did not report startup"
        child = psutil.Process(int(child_pid_path.read_text(encoding="utf-8")))
        assert child.is_running()
        if parent_exits:
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 0
            assert owner.wait_for_exit(0) is False
            owner.close()
        else:
            assert process.poll() is None
            stdout, stderr = owned_process_group.terminate_and_collect(
                process, owner, grace_seconds=2
            )
        child.wait(timeout=5)
        assert not child.is_running()
        assert owner.wait_for_exit(2) is True
        assert stdout.strip() == "child started"
        assert not stderr
    finally:
        owner.close()
        process.wait(timeout=5)


@pytest.mark.platform_contract
@POSIX_ONLY
def test_nested_shard_cannot_outlive_terminated_runner(tmp_path):
    """Terminate only the test-owned outer session. The stand-in shard self-expires."""
    import fcntl

    ready = tmp_path / "ready"
    leaf = """
import fcntl, os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], "w") as ready:
    fcntl.flock(ready, fcntl.LOCK_EX)
    print(os.getpid(), file=ready, flush=True)
    time.sleep(8)
"""
    runner = """
import sys
from pathlib import Path
from scripts.dev import run_tests
run_tests.ROOT = Path(sys.argv[2]).parent
run_tests._required_pytest_command = lambda *args, **kwargs: [sys.executable, "-c", *sys.argv[1:]]
run_tests.run_pytest_attested(["--basetemp=unused"])
"""
    local = """
import sys
from pathlib import Path
from scripts.dev import owned_process_group, run_local_handoff_regression as regression
regression.GROUP_TIMEOUT_SECONDS = 10
regression.spawn_owned_process = lambda argv, **kw: owned_process_group.spawn_owned_process(
    [sys.executable, "-c", *sys.argv[1:]], **kw
)
regression._execute_group("fixture", evidence_dir=Path(sys.argv[-1]).parent)
"""
    command = [sys.executable, "-c", local, runner, leaf, str(ready)]
    outer, owner = owned_process_group.spawn_owned_process(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={
            **os.environ,
            "XBRAINLAB_TEST_TMPDIR": str(tmp_path),
            "XBL_TEST_SHARD_TIMEOUT_SECONDS": "10",
        },
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and outer.poll() is None:
            if ready.exists() and ready.stat().st_size:
                break
            time.sleep(0.01)
        else:
            pytest.fail("stand-in shard failed to start")
        with ready.open() as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owned_process_group.terminate_and_collect(outer, owner, grace_seconds=0.25)
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    assert time.monotonic() < deadline, f"shard {lock.read()} survived"
                    time.sleep(0.01)
    finally:
        owner.close(grace_seconds=0.25)
        outer.wait(timeout=2)


@pytest.mark.platform_contract
@POSIX_ONLY
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("raise SystemExit(0)", 0),
        ("raise SystemExit(37)", 37),
        ("import signal; signal.raise_signal(signal.SIGTERM)", -signal.SIGTERM),
    ],
)
def test_nested_exit_status(command, expected):
    process, owner = owned_process_group.spawn_owned_process(
        [sys.executable, "-c", command], nested=True
    )
    try:
        assert process.wait(timeout=5) == expected
    finally:
        owner.close(grace_seconds=0.25)
        process.wait(timeout=2)
