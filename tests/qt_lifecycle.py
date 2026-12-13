"""Shared Qt lifecycle assertions for integration tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from XBrainLab.ui.chat.message_bubble import MessageBubble
    from XBrainLab.ui.chat.transcript_view import ChatTranscriptView


def run_native_child(*arguments: str, timeout: int, **environment: str) -> str:
    """Fail on crashes and allocator corruption even when the child exits zero."""
    completed = subprocess.run(  # noqa: S603
        [sys.executable, *arguments],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "MPLBACKEND": "Agg", **environment},
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    combined = f"{completed.stdout}\n{completed.stderr}".casefold()
    assert completed.returncode == 0, combined
    for symptom in (
        "double free",
        "corruption (out)",
        "segmentation fault",
        "core dumped",
    ):
        assert symptom not in combined, combined
    return completed.stdout


def run_native_stress(script: str, marker: str, **environment: str) -> dict[str, Any]:
    """Require one successful native child report without interpreter aborts."""
    root = Path(__file__).resolve().parents[1]
    output = run_native_child(
        str(root / "scripts" / "validation" / script),
        "--cycles",
        "8",
        timeout=120,
        **environment,
    )
    (report,) = [
        line.removeprefix(marker)
        for line in output.splitlines()
        if line.startswith(marker)
    ]
    result = json.loads(report)
    assert result["core_dump_limit_supported"] is (os.name == "posix")
    assert result["core_dumps_disabled"] is (os.name == "posix")
    return result


def latest_visible_bubble(view: ChatTranscriptView) -> MessageBubble | None:
    """Observe the last visible bubble without relying on layout internals."""
    return next((b for b in reversed(view.message_bubbles()) if b.isVisible()), None)


def close_controller_and_wait(
    controller: Any,
    qtbot: Any,
    *,
    timeout_ms: int = 2_000,
) -> None:
    """Await one typed terminal when controller shutdown is asynchronous."""
    terminals: list[tuple[bool, str]] = []
    controller.shutdown_finished.connect(
        lambda ok, message: terminals.append((bool(ok), str(message or "")))
    )
    closed = bool(controller.close())
    if not closed:
        qtbot.waitUntil(lambda: bool(terminals), timeout=timeout_ms)
    assert controller.close() is True
    assert not terminals or terminals == [(True, "")]


class EmptyRagLifecycle:
    """Complete retrieval immediately without loading an embedding model."""

    def start(self) -> bool:
        return True

    def retrieve(
        self,
        turn_id: int,
        query: str,
        callback: Callable[[int, str, str, str], None],
        *,
        allowed_tool_names: frozenset[str] | None = None,
    ) -> bool:
        callback(turn_id, query, "", "")
        return True

    def cancel_retrieval(self, turn_id: int) -> bool:
        return False

    def close(self) -> bool:
        return True
