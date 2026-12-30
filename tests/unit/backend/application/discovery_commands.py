"""Drive discovery tests through the detached preparation and guarded publication path."""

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
