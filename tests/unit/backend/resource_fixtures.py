"""Deterministic memory inputs for import, training and saliency preflight."""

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
