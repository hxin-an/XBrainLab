"""Measure process resources and check their lifetime across a desktop walkthrough."""

from __future__ import annotations

import os
import re
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QThreadPool

from XBrainLab.llm.core.model_download_lifecycle import (
    MODEL_STATUS_PROBE_THREAD_NAME,
)

try:
    import resource
except ModuleNotFoundError:  # pragma: no cover - exercised on Windows CI
    resource = None

try:
    import psutil
except ModuleNotFoundError:  # pragma: no cover - psutil is optional in script envs
    psutil = None

RESOURCE_THREAD_TOLERANCE = 1
RESOURCE_RSS_SMOKE_LIMIT_KB = 1_200_000
# The product caps Qt's global pool at 16 workers. Linux exposes enough native
# identity and wait-channel evidence to distinguish those dormant workers from
# active or unrelated threads, so use the product ceiling rather than a
# machine-specific count observed in one CI run.
MAX_LINUX_DORMANT_QT_THREADS = 16
MAX_DARWIN_UNINSPECTABLE_IDLE_THREADS = 12
MAX_PERSISTENT_CUDA_RUNTIME_THREADS = 32
LINUX_DORMANT_QT_WAIT_CHANNELS = frozenset(
    {"futex_do_wait", "futex_wait", "futex_wait_queue"}
)
LINUX_PYTHON_THREAD_NAME_PATTERN = re.compile(r"python(?:\d+(?:\.\d+)*)?")


def resource_snapshot(label: str) -> dict[str, Any]:
    """Return lightweight process/thread notes."""
    pool = QThreadPool.globalInstance()
    enumerated_threads = list(threading.enumerate())
    process = psutil.Process(os.getpid()) if psutil is not None else None
    os_thread_ids = (
        {int(item.id) for item in process.threads()} if process is not None else set()
    )
    thread_records = [
        {
            "name": thread.name,
            "kind": type(thread).__name__,
            "ident": thread.ident,
            "native_id": thread.native_id,
            "backed_by_os_thread": (
                isinstance(thread.native_id, int) and thread.native_id in os_thread_ids
            ),
        }
        for thread in enumerated_threads
    ]
    live_threads = [
        record
        for record in thread_records
        if record["backed_by_os_thread"] or record["name"] == "MainThread"
    ]
    stale_foreign_threads = [
        record
        for record in thread_records
        if record["kind"] == "_DummyThread" and not record["backed_by_os_thread"]
    ]
    max_rss_kb = _ru_maxrss_kb(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if resource is not None
        else 0,
        platform_name=sys.platform,
    )
    current_rss_kb = (
        int(process.memory_info().rss / 1024) if process is not None else max_rss_kb
    )
    os_thread_records = [
        _linux_thread_record(native_id) for native_id in sorted(os_thread_ids)
    ]
    torch_module = sys.modules.get("torch")
    cuda_module = getattr(torch_module, "cuda", None)
    is_cuda_initialized = getattr(cuda_module, "is_initialized", None)
    try:
        cuda_runtime_initialized = bool(
            callable(is_cuda_initialized) and is_cuda_initialized()
        )
    except Exception:
        cuda_runtime_initialized = False
    return {
        "label": label,
        "platform_name": sys.platform,
        "pid": os.getpid(),
        "python_threads": len(thread_records),
        "thread_names": [str(record["name"]) for record in thread_records[:12]],
        "python_thread_records": thread_records[:24],
        "live_python_threads": len(live_threads),
        "live_python_thread_native_ids": [
            int(record["native_id"])
            for record in live_threads
            if isinstance(record["native_id"], int)
        ],
        "stale_foreign_thread_names": [
            str(record["name"]) for record in stale_foreign_threads[:12]
        ],
        "os_threads": len(os_thread_ids),
        "os_thread_ids": sorted(os_thread_ids),
        "os_thread_records": os_thread_records,
        "qt_active_threads": pool.activeThreadCount() if pool is not None else 0,
        "qt_max_threads": pool.maxThreadCount() if pool is not None else 0,
        "cuda_runtime_initialized": cuda_runtime_initialized,
        "max_rss_kb": max_rss_kb,
        "current_rss_kb": current_rss_kb,
    }


def _ru_maxrss_kb(reported_value: int | float, *, platform_name: str) -> int:
    """Normalize getrusage's platform-specific high-water unit to KiB."""
    value = max(int(reported_value), 0)
    if platform_name == "darwin":
        return value // 1024
    return value


def _linux_thread_record(native_id: int) -> dict[str, Any]:
    """Return bounded Linux thread diagnostics without assuming thread ownership."""
    task_path = Path("/proc") / str(os.getpid()) / "task" / str(native_id)

    def _read(name: str) -> str:
        try:
            return (task_path / name).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    return {
        "native_id": native_id,
        "name": _read("comm"),
        "wait_channel": _read("wchan"),
    }


def build_resource_smoke_summary(
    resource_notes: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Check for obvious thread or RSS regressions in the automated replay."""
    boundary = (
        "Coarse process smoke only: current RSS catches large retained-memory "
        "regressions, while max RSS is recorded as a high-water diagnostic and "
        "does not prove the absence of leaks. On macOS, bounded anonymous OS "
        "threads are reported as limited-introspection evidence only when Qt "
        "and Python report no active work."
    )
    if resource_notes is None:
        return {
            "checked": False,
            "passed": False,
            "failed_checks": ["resource evidence was not collected"],
            "boundary": boundary,
        }

    start = _resource_note(resource_notes, "start")
    after_close = _resource_note(resource_notes, "after_close")
    failed: list[str] = []
    if start is None or after_close is None:
        failed.append("resource notes missing start/after_close snapshots")
        return {
            "checked": True,
            "passed": False,
            "failed_checks": failed,
            "boundary": boundary,
        }

    for note in (start, after_close):
        for key in (
            "live_python_threads",
            "os_threads",
            "qt_active_threads",
            "current_rss_kb",
            "max_rss_kb",
        ):
            value = note.get(key)
            if type(value) is not int or value < 0:
                failed.append(f"Invalid resource metric {key} at {note['label']}.")
    if failed:
        return {
            "checked": True,
            "passed": False,
            "failed_checks": failed,
            "boundary": boundary,
        }

    start_threads = start["live_python_threads"]
    after_threads = after_close["live_python_threads"]
    start_os_threads = start["os_threads"]
    after_os_threads = after_close["os_threads"]
    after_qt_threads = after_close["qt_active_threads"]
    start_live_ids = _resource_int_set(start, "live_python_thread_native_ids")
    after_live_ids = _resource_int_set(
        after_close,
        "live_python_thread_native_ids",
    )
    start_os_ids = _resource_int_set(start, "os_thread_ids")
    after_os_ids = _resource_int_set(after_close, "os_thread_ids")
    if not start_live_ids or not after_live_ids or not start_os_ids or not after_os_ids:
        failed.append("resource thread identity evidence is incomplete")
    extra_live_ids = after_live_ids - start_live_ids
    extra_os_ids = after_os_ids - start_os_ids
    persistent_runtime_ids, unexpected_extra_os_ids, limited_introspection_ids = (
        _classify_persistent_runtime_threads(
            after_close,
            extra_os_ids,
            qt_active_threads=after_qt_threads,
            known_live_python_ids=extra_live_ids,
        )
    )
    unexpected_extra_live_ids = extra_live_ids - persistent_runtime_ids
    current_rss_growth_kb = after_close["current_rss_kb"] - start["current_rss_kb"]
    max_rss_growth_kb = after_close["max_rss_kb"] - start["max_rss_kb"]

    if (
        after_threads > start_threads + RESOURCE_THREAD_TOLERANCE
        and unexpected_extra_live_ids
    ):
        failed.append(
            "Python threads did not settle: "
            f"start {start_threads}, after_close {after_threads}."
        )
    if unexpected_extra_live_ids:
        failed.append(
            "Live Python thread identities remained after close: "
            f"{sorted(unexpected_extra_live_ids)}."
        )
    if (
        after_os_threads > start_os_threads + RESOURCE_THREAD_TOLERANCE
        and unexpected_extra_os_ids
    ):
        failed.append(
            "OS threads did not settle: "
            f"start {start_os_threads}, after_close {after_os_threads}."
        )
    if unexpected_extra_os_ids:
        unexpected_records = [
            record
            for record in after_close.get("os_thread_records", [])
            if isinstance(record, Mapping)
            and record.get("native_id") in unexpected_extra_os_ids
        ]
        failed.append(
            "OS thread identities remained after close: "
            f"{sorted(unexpected_extra_os_ids)}; records={unexpected_records}."
        )
    if after_qt_threads > 0:
        failed.append(f"Qt thread pool still active after close: {after_qt_threads}.")
    if current_rss_growth_kb > RESOURCE_RSS_SMOKE_LIMIT_KB:
        failed.append(
            "RSS smoke delta exceeded "
            f"{RESOURCE_RSS_SMOKE_LIMIT_KB} KB: {current_rss_growth_kb} KB."
        )

    return {
        "checked": True,
        "passed": not failed,
        "failed_checks": failed,
        "start_python_threads": start_threads,
        "after_close_python_threads": after_threads,
        "start_os_threads": start_os_threads,
        "after_close_os_threads": after_os_threads,
        "extra_live_python_thread_native_ids": sorted(extra_live_ids),
        "extra_os_thread_ids": sorted(extra_os_ids),
        "persistent_runtime_os_thread_ids": sorted(persistent_runtime_ids),
        "unexpected_extra_os_thread_ids": sorted(unexpected_extra_os_ids),
        "limited_introspection_os_thread_ids": sorted(limited_introspection_ids),
        "limited_introspection_os_thread_limit": (
            MAX_DARWIN_UNINSPECTABLE_IDLE_THREADS
        ),
        "linux_dormant_qt_thread_limit": MAX_LINUX_DORMANT_QT_THREADS,
        "python_thread_tolerance": RESOURCE_THREAD_TOLERANCE,
        "after_close_qt_active_threads": after_qt_threads,
        "rss_growth_kb": current_rss_growth_kb,
        "rss_metric": "current_rss_kb",
        "max_rss_growth_kb": max_rss_growth_kb,
        "rss_limit_kb": RESOURCE_RSS_SMOKE_LIMIT_KB,
        "boundary": boundary,
    }


def _classify_persistent_runtime_threads(
    after_close: Mapping[str, Any],
    extra_os_ids: set[int],
    *,
    qt_active_threads: int,
    known_live_python_ids: set[int],
) -> tuple[set[int], set[int], set[int]]:
    """Separate bounded idle runtime pools from unknown post-close workers."""
    raw_records = after_close.get("os_thread_records", [])
    records = {
        int(record["native_id"]): record
        for record in raw_records
        if isinstance(record, Mapping) and isinstance(record.get("native_id"), int)
    }
    cuda_initialized = bool(after_close.get("cuda_runtime_initialized", False))
    platform_name = str(after_close.get("platform_name", "")).strip().lower()
    foreign_python_ids = {
        record.get("native_id")
        for record in after_close.get("python_thread_records", [])
        if isinstance(record, Mapping)
        and record.get("kind") == "_DummyThread"
        and record.get("backed_by_os_thread") is True
    }
    idle_qt_ids: set[int] = set()
    cuda_runtime_ids: set[int] = set()
    unexpected_ids: set[int] = set()

    # macOS does not expose Linux /proc thread names or wait channels. The
    # collector still emits one blank record per OS thread because /proc is
    # absent, so treat records with no identity evidence as anonymous. Qt's
    # global pool may retain a bounded inactive worker set after a burst. The
    # current maxThreadCount can be lower than the already-created worker set,
    # so use a narrow observed-platform cap while requiring zero active work
    # and rejecting any thread that Python can still prove is live.
    darwin_records_are_anonymous = platform_name == "darwin" and all(
        not str(records.get(native_id, {}).get("name", "")).strip()
        and not str(records.get(native_id, {}).get("wait_channel", "")).strip()
        for native_id in extra_os_ids
    )
    anonymous_idle_qt_ids = (
        set(extra_os_ids)
        if (
            darwin_records_are_anonymous
            and qt_active_threads == 0
            and not (extra_os_ids & known_live_python_ids)
            and len(extra_os_ids) <= MAX_DARWIN_UNINSPECTABLE_IDLE_THREADS
        )
        else set()
    )

    for native_id in extra_os_ids:
        if native_id in anonymous_idle_qt_ids:
            idle_qt_ids.add(native_id)
            continue
        record = records.get(native_id)
        if record is None:
            unexpected_ids.add(native_id)
            continue
        name = str(record.get("name", ""))
        wait_channel = str(record.get("wait_channel", ""))
        if (
            platform_name == "linux"
            and (
                name == "Thread (pooled)"
                or LINUX_PYTHON_THREAD_NAME_PATTERN.fullmatch(name) is not None
            )
            and qt_active_threads == 0
            and wait_channel in LINUX_DORMANT_QT_WAIT_CHANNELS
            and (
                native_id not in known_live_python_ids
                or native_id in foreign_python_ids
            )
        ):
            # Some Linux CI builds preserve Qt's native thread name, while
            # others expose the process name ("python") for the same inactive
            # QThreadPool workers. Identity records plus a futex wait prove the
            # worker is dormant; the product-level cap below still rejects an
            # unbounded retained pool.
            idle_qt_ids.add(native_id)
            continue
        if cuda_initialized and name.startswith(("cuda", "pt_autograd_")):
            cuda_runtime_ids.add(native_id)
            continue
        if (
            cuda_initialized
            and name
            in {
                MODEL_STATUS_PROBE_THREAD_NAME,
                MODEL_STATUS_PROBE_THREAD_NAME[:15],
            }
            and wait_channel == "do_sys_poll"
        ):
            cuda_runtime_ids.add(native_id)
            continue
        unexpected_ids.add(native_id)

    # QThreadPool may lower maxThreadCount after a burst without immediately
    # destroying already-created idle workers. Bound the retained pool by a
    # product-level ceiling instead of comparing it with the *current*
    # concurrency setting, while still requiring zero active workers above.
    if (
        not darwin_records_are_anonymous
        and len(idle_qt_ids) > MAX_LINUX_DORMANT_QT_THREADS
    ):
        unexpected_ids.update(idle_qt_ids)
        idle_qt_ids.clear()
    if len(cuda_runtime_ids) > MAX_PERSISTENT_CUDA_RUNTIME_THREADS:
        unexpected_ids.update(cuda_runtime_ids)
        cuda_runtime_ids.clear()
    persistent_ids = idle_qt_ids | cuda_runtime_ids
    limited_introspection_ids = idle_qt_ids if darwin_records_are_anonymous else set()
    return persistent_ids, unexpected_ids, limited_introspection_ids


def _resource_note(
    resource_notes: list[dict[str, Any]],
    label: str,
) -> dict[str, Any] | None:
    return next(
        (note for note in resource_notes if str(note.get("label", "")) == label),
        None,
    )


def _resource_int_set(note: Mapping[str, Any], key: str) -> set[int]:
    value = note.get(key)
    if not isinstance(value, list):
        return set()
    return {
        int(item)
        for item in value
        if isinstance(item, int) and not isinstance(item, bool)
    }
