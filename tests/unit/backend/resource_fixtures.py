"""Memory inputs and read observations for resource preflight tests."""

from __future__ import annotations

from typing import Any

from XBrainLab.backend.application.resource_guard import ResourceChecker


def stub_system_ram(
    monkeypatch, *, available: int | None = 10**12, total: int | None = 10**12
) -> None:
    """Provide ample free memory by default, or a specific memory pressure scenario."""

    def status():
        return {
            "available_bytes": available,
            "total_bytes": total,
            "used_bytes": None
            if total is None or available is None
            else total - available,
        }

    monkeypatch.setattr(ResourceChecker, "get_system_ram_status", staticmethod(status))


class ObservedReader:
    """Observe requested sizes and actual reads without changing file ownership."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self.requested: list[int] = []
        self.bytes_read = 0

    def __enter__(self) -> ObservedReader:
        self._handle.__enter__()
        return self

    def __exit__(self, *args: object) -> object:
        return self._handle.__exit__(*args)

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        self.requested.append(size)
        self.bytes_read += len(data)
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)
