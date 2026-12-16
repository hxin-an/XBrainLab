"""Capability and confirmation gate for application commands."""

from __future__ import annotations

from typing import Literal

from .capabilities import (
    SALIENCY_TRAINING_ACTIVE_REASON,
    build_capability_policy,
)
from .commands import (
    Command,
    CommandName,
    SaliencyCommand,
    ScanSourceCommand,
    command_name,
)
from .errors import ApplicationError, ConfirmationRequiredError, PreconditionError
from .results import ErrorType
from .state import ApplicationStateSnapshot

CommandAccess = Literal["query", "mutation"]


def command_access(command: Command, name: CommandName) -> CommandAccess:
    """Use one classification for admission, detached work and completion."""
    if name in {
        CommandName.QUERY_STATE,
        CommandName.EVALUATE,
        CommandName.VISUALIZE,
    }:
        return "query"
    if isinstance(command, ScanSourceCommand) and command.catalog_only:
        return "query"
    if (
        isinstance(command, SaliencyCommand)
        and not command.method
        and not command.params
    ):
        return "query"
    return "mutation"


def ensure_command_allowed(
    command: Command,
    state: ApplicationStateSnapshot,
) -> None:
    """Validate backend capability and confirmation policy before execution."""
    name = command_name(command)
    _validate_confirmation_fields(command, name.value)
    capability = build_capability_policy(state).get(name)
    if not capability.enabled:
        reasons = capability.reasons
        if (
            isinstance(command, SaliencyCommand)
            and command.method is None
            and command.params is None
        ):
            reasons = [
                reason
                for reason in reasons
                if reason != SALIENCY_TRAINING_ACTIVE_REASON
            ]
        if reasons:
            raise PreconditionError("; ".join(reasons))
    if (
        capability.requires_confirmation
        and getattr(command, "confirmed", False) is not True
    ):
        raise ConfirmationRequiredError(f"{name.value} requires confirmation.")


def _validate_confirmation_fields(command: Command, command_name: str) -> None:
    for field_name, value in vars(command).items():
        if type(value) is bool or (
            field_name != "confirmed" and not field_name.endswith("_confirmed")
        ):
            continue
        received_type = type(value).__name__
        raise ApplicationError(
            message=(
                f"{command_name} argument {field_name} must be a boolean; "
                f"received {received_type}."
            ),
            error_type=ErrorType.VALIDATION,
            recoverable=True,
            diagnostics={
                "confirmation_field": field_name,
                "expected_type": "boolean",
                "received_type": received_type,
            },
        )
