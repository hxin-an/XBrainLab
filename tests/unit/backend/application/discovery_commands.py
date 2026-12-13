"""Drive discovery tests through the detached preparation and guarded publication path."""

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from XBrainLab.backend.application import data_interpretation_service as service_module
from XBrainLab.backend.application.commands import (
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.data_interpretation_service import (
    DataInterpretationCommandService,
    HandlerResult,
)
from XBrainLab.backend.application.resource_guard import ResourcePreflightResult
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    PreparedCommandBoundary,
)


def run_discovery(
    service: DataInterpretationCommandService,
    command: ScanSourceCommand
    | ReviewInterpretationCommand
    | PreviewInterpretationCommand
    | ValidateInterpretationCommand,
) -> HandlerResult:
    boundary = PreparedCommandBoundary(0, 0, ApplicationStateSnapshot.empty())
    plan = service.begin_interpretation_discovery(
        command, application_boundary=boundary
    )
    prepared = service.prepare_interpretation_discovery(plan)
    return service.commit_prepared_interpretation_discovery(prepared)


def resource_preflight(
    risk_level: str,
    paths: list[str] | None = None,
) -> ResourcePreflightResult:
    message = f"resource risk: {risk_level}"
    diagnostics: dict[str, Any] = {"risk_level": risk_level, "message": message}
    if paths is not None:
        diagnostics["files"] = [
            {
                "path": str(Path(path).resolve()),
                "file_bytes": Path(path).stat().st_size,
            }
            for path in paths
        ]
    return ResourcePreflightResult(
        issues=(message,) if risk_level == "blocking" else (),
        diagnostics=diagnostics,
        warnings=(message,) if risk_level == "warning" else (),
        unknowns=(message,) if risk_level == "unknown" else (),
    )


def track_preflight(
    monkeypatch: pytest.MonkeyPatch, *, risk: str | None = None
) -> Mock:
    check = Mock(wraps=service_module.check_import_resource_preflight)
    if risk is not None:
        check.side_effect = lambda paths: resource_preflight(risk, paths)
    monkeypatch.setattr(service_module, "check_import_resource_preflight", check)
    return check
