"""Capability and confirmation gate for application commands."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, get_args

from .capabilities import (
    READ_COMMANDS,
    active_work_blocker,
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

if TYPE_CHECKING:
    from .view_publication import ApplicationViewPublication

_COMMAND_NAMES = {cls: cls._name for cls in get_args(Command)}
CommandAccess = Literal["query", "mutation"]


def command_access(command: Command, name: CommandName) -> CommandAccess:
    """Use one classification for admission, detached work and completion."""
    if name in READ_COMMANDS:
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


def validated_command_name(
    command: Command, *, admitted_name: CommandName | None = None
) -> CommandName:
    """Require one matching command type even on lock-free reads and stops."""
    name = command_name(command)
    # A command cannot claim another operation's confirmation policy.
    names = [
        _COMMAND_NAMES[cls] for cls in type(command).__mro__ if cls in _COMMAND_NAMES
    ]
    if names != [name] or (admitted_name is not None and admitted_name is not name):
        raise ApplicationError(
            "Command type does not match its name.",
            error_type=ErrorType.VALIDATION,
            recoverable=True,
        )
    return name


def ensure_command_allowed(
    command: Command,
    state: ApplicationStateSnapshot,
    publication: ApplicationViewPublication,
    *,
    admitted_name: CommandName,
) -> None:
    """Validate backend capability and confirmation policy before execution."""
    name = validated_command_name(command, admitted_name=admitted_name)
    _validate_confirmation_fields(command, name.value)
    # During reentrant reads the Study can already be newer than its publication.
    policy = (
        publication.capabilities
        if publication.usable and publication.state == state
        else build_capability_policy(state)
    )
    capability = policy.get(name)
    if not capability.enabled:
        reasons = capability.reasons
        # Catalog-only scans and saliency summaries share a name with a write.
        if command_access(command, name) == "query":
            blocker = active_work_blocker(name, state)
            reasons = [reason for reason in reasons if reason != blocker]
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
