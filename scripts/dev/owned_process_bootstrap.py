#!/usr/bin/env python3
"""Keep validation commands inside their owning gate lifetime."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from collections.abc import Sequence
from typing import BinaryIO

HANDSHAKE_TOKEN = b"1"
HANDSHAKE_FAILURE_EXIT_CODE = 125


def run_after_handshake(argv: Sequence[str], handshake: BinaryIO) -> int:
    """Run an exact argv only after the parent releases the one-byte barrier."""
    command = [str(part) for part in argv]
    if not command or handshake.read(1) != HANDSHAKE_TOKEN:
        return HANDSHAKE_FAILURE_EXIT_CODE
    completed = subprocess.run(command, check=False)  # noqa: S603
    return int(completed.returncode)


def _run_nested_session(reader: int, command: Sequence[str]) -> int:
    """Contain a nested gate even if its owning runner exits without cleanup."""
    session = os.getpid()
    if os.getsid(0) != session or os.getpgrp() != session:
        return HANDSHAKE_FAILURE_EXIT_CODE

    def watch_parent() -> None:
        # No polling or PID discovery. Only this newly created session is ours.
        if not os.read(reader, 1):
            os.killpg(session, signal.SIGKILL)

    threading.Thread(target=watch_parent, daemon=True).start()
    with subprocess.Popen(command) as child:  # noqa: S603 - exact gate argv
        # The target receives group TERM directly. Keep watching through its
        # grace period even if the owner is itself cancelled before escalation.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        code = child.wait()
    if code < 0:
        # Relay a crash without producing a second core file in this supervisor.
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        sig = -code
        if sig != signal.SIGKILL:
            signal.signal(sig, signal.SIG_DFL)
        signal.raise_signal(sig)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the separator and inherit target stdio from this bootstrap."""
    args = list(sys.argv[1:] if argv is None else argv)
    if os.name == "posix" and args[:1] == ["--parent-pipe"]:
        return _run_nested_session(int(args[1]), args[2:])
    if args[:1] == ["--"]:
        args = args[1:]
    return run_after_handshake(args, sys.stdin.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
