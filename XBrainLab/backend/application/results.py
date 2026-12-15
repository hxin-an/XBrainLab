"""Result envelopes returned by the backend application service."""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from typing import Any

from XBrainLab.backend.utils.public_diagnostics import (
    PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER,
    public_diagnostic_text,
    public_diagnostic_value,
)

from .serialization import serialize_json_value
from .state import ApplicationStateSnapshot

HandlerResult = str | tuple[str, dict[str, Any]]


def unpack_handler_result(result: HandlerResult) -> tuple[str, dict[str, Any]]:
    """Unpack the optional diagnostics returned by application command handlers."""
    return result if isinstance(result, tuple) else (result, {})


_UNSAFE_VALUE = object()
_SAFE_PATH_TYPES = (PosixPath, WindowsPath, PurePosixPath, PureWindowsPath)


class CommandStatus(str, Enum):
    """Execution status for an application command."""

    OK = "ok"
    FAILED = "failed"


class ErrorType(str, Enum):
    """Serializable error categories for command failures."""

    NONE = "none"
    CANCELLED = "cancelled"
    PRECONDITION = "precondition"
    CONFIRMATION_REQUIRED = "confirmation_required"
    VALIDATION = "validation"
    UNSUPPORTED_FORMAT = "unsupported_format"
    FILE_CORRUPTED = "file_corrupted"
    DATA_MISMATCH = "data_mismatch"
    PREPROCESSING = "preprocessing"
    TRAINING = "training"
    EVALUATION = "evaluation"
    VISUALIZATION = "visualization"
    UNSUPPORTED_COMMAND = "unsupported_command"
    RUNTIME = "runtime"
    INTERNAL = "internal"


@dataclass(frozen=True)
class ChangedState:
    """Summary of state changes produced by a command."""

    raw_changed: bool = False
    preprocessed_changed: bool = False
    epoch_changed: bool = False
    datasets_changed: bool = False
    training_changed: bool = False
    evaluation_changed: bool = False
    visualization_changed: bool = False
    interpretation_changed: bool = False
    error_changed: bool = False
    state_unknown: bool = False

    @classmethod
    def between(
        cls,
        before: ApplicationStateSnapshot,
        after: ApplicationStateSnapshot,
    ) -> ChangedState:
        def changed(left: object, right: object) -> bool:
            # Paths, NumPy values and tuples compare as published JSON.
            return serialize_json_value(left) != serialize_json_value(right)

        return cls(
            raw_changed=changed(before.raw, after.raw),
            preprocessed_changed=changed(before.preprocessed, after.preprocessed),
            epoch_changed=changed(before.epoch, after.epoch),
            datasets_changed=changed(before.dataset, after.dataset),
            training_changed=changed(before.training, after.training),
            evaluation_changed=changed(before.evaluation, after.evaluation),
            visualization_changed=changed(before.visualization, after.visualization),
            interpretation_changed=changed(before.interpretation, after.interpretation),
            error_changed=changed(before.last_error, after.last_error),
        )

    def merged_with(self, other: ChangedState) -> ChangedState:
        """Keep every changed area from either phase of synchronous training."""
        return ChangedState(
            **{
                f.name: getattr(self, f.name) or getattr(other, f.name)
                for f in fields(self)
            }
        )

    def any_changed(self) -> bool:
        """Return whether any tracked state area changed."""
        return any(self.to_dict().values())

    def to_dict(self) -> dict[str, bool]:
        return asdict(self)


@dataclass(frozen=True)
class CommandResult:
    """Detached JSON-safe command result with before/after state details."""

    status: CommandStatus
    command_name: str
    message: str
    state: Any
    changed_state: ChangedState
    error_type: ErrorType = ErrorType.NONE
    recoverable: bool = True
    error_message: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.status) is not CommandStatus:
            object.__setattr__(self, "status", CommandStatus.FAILED)
        if type(self.command_name) is not str:
            object.__setattr__(
                self,
                "command_name",
                PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER,
            )
        object.__setattr__(self, "message", public_diagnostic_text(self.message))
        if self.error_message is not None:
            object.__setattr__(
                self,
                "error_message",
                public_diagnostic_text(self.error_message),
            )
        if type(self.changed_state) is not ChangedState:
            object.__setattr__(
                self,
                "changed_state",
                ChangedState(error_changed=True, state_unknown=True),
            )
        if type(self.error_type) is not ErrorType:
            object.__setattr__(self, "error_type", ErrorType.INTERNAL)
        if type(self.recoverable) is not bool:
            object.__setattr__(self, "recoverable", False)
        object.__setattr__(self, "state", _copy_result_state(self.state))
        object.__setattr__(
            self,
            "diagnostics",
            _copy_json_diagnostic_fields(self.diagnostics),
        )

    @property
    def success(self) -> bool:
        return self.status == CommandStatus.OK

    @property
    def ok(self) -> bool:
        return self.success

    @property
    def failed(self) -> bool:
        return self.status == CommandStatus.FAILED

    @classmethod
    def success_result(
        cls,
        command_name: str,
        message: str,
        state: Any,
        changed_state: ChangedState,
        diagnostics: dict[str, Any] | None = None,
    ) -> CommandResult:
        return cls(
            status=CommandStatus.OK,
            command_name=command_name,
            message=message,
            state=state,
            changed_state=changed_state,
            diagnostics=diagnostics if type(diagnostics) is dict else {},
        )

    @classmethod
    def failure_result(
        cls,
        command_name: str,
        message: str,
        state: Any,
        changed_state: ChangedState,
        error_type: ErrorType,
        recoverable: bool,
        error_message: str | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> CommandResult:
        return cls(
            status=CommandStatus.FAILED,
            command_name=command_name,
            message=message,
            state=state,
            changed_state=changed_state,
            error_type=error_type,
            recoverable=recoverable,
            error_message=error_message if type(error_message) is str else message,
            diagnostics=diagnostics if type(diagnostics) is dict else {},
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the public-safe JSON contract for compatibility callers."""
        return self.to_public_dict()

    def to_internal_dict(self) -> dict[str, Any]:
        """Return the unredacted, detached JSON-safe result projection."""
        return {
            "status": self.status.value,
            "command_name": self.command_name,
            "message": self.message,
            "state": _copy_result_state(self.state, serialize=True),
            "changed_state": self.changed_state.to_dict(),
            "error_type": self.error_type.value,
            "recoverable": self.recoverable,
            "error_message": self.error_message,
            "diagnostics": _clone_exact_json_value(self.diagnostics),
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize the fixed public-safe command-result projection."""
        projected = public_diagnostic_value(self.to_internal_dict())
        if type(projected) is dict and "status" in projected:
            return projected
        return {
            "status": self.status.value,
            "command_name": self.command_name,
            "message": PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER,
            "state": {},
            "changed_state": ChangedState(
                error_changed=True,
                state_unknown=True,
            ).to_dict(),
            "error_type": ErrorType.INTERNAL.value,
            "recoverable": False,
            "error_message": PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER,
            "diagnostics": {"truncated": True},
        }


def rejected_precondition(
    *,
    command_name: str,
    message: str,
    state: ApplicationStateSnapshot,
    diagnostics: dict[str, Any],
) -> CommandResult:
    """A recoverable rejection against an unchanged state snapshot."""
    return CommandResult.failure_result(
        command_name=command_name,
        message=message,
        state=state,
        changed_state=ChangedState(),
        error_type=ErrorType.PRECONDITION,
        recoverable=True,
        diagnostics=diagnostics,
    )


def _copy_result_state(value: Any, *, serialize: bool = False) -> Any:
    if type(value) is ApplicationStateSnapshot:
        return value.to_dict() if serialize else deepcopy(value)
    cloned = _clone_exact_json_value(value)
    return cloned if cloned is not _UNSAFE_VALUE else {}


def _copy_json_diagnostic_fields(values: Any) -> dict[str, Any]:
    if type(values) is not dict:
        return {}
    diagnostics: dict[str, Any] = {}
    for key, value in dict.items(values):
        public_key = _exact_mapping_key(key)
        if public_key is None:
            continue
        cloned = _clone_exact_json_value(value)
        if cloned is not _UNSAFE_VALUE:
            diagnostics[public_key] = cloned
    return diagnostics


def _clone_exact_json_value(value: Any, ancestors: tuple[int, ...] = ()) -> Any:
    """Clone only known types without invoking user-defined conversion protocols."""
    value_type = type(value)
    if value_type is float:
        return value if math.isfinite(value) else _UNSAFE_VALUE
    if value is None or value_type is str or value_type is bool or value_type is int:
        return value
    if any(value_type is path_type for path_type in _SAFE_PATH_TYPES):
        return str(value)
    if value_type is not dict and value_type is not list and value_type is not tuple:
        return _UNSAFE_VALUE
    if len(ancestors) >= 32 or id(value) in ancestors:
        return _UNSAFE_VALUE

    ancestors = (*ancestors, id(value))
    if value_type is dict:
        mapping: dict[str, Any] = {}
        for key, item in value.items():
            public_key = _exact_mapping_key(key)
            if public_key is None:
                return _UNSAFE_VALUE
            cloned = _clone_exact_json_value(item, ancestors)
            if cloned is _UNSAFE_VALUE:
                return _UNSAFE_VALUE
            mapping[public_key] = cloned
        return mapping

    items: list[Any] = []
    for item in value:
        cloned = _clone_exact_json_value(item, ancestors)
        if cloned is _UNSAFE_VALUE:
            return _UNSAFE_VALUE
        items.append(cloned)
    return items


def _exact_mapping_key(value: Any) -> str | None:
    if type(value) is str:
        return value
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int or type(value) is float:
        try:
            rendered = str(value)
        except (OverflowError, ValueError):
            return None
        return rendered if len(rendered) <= 4096 else None
    return None
