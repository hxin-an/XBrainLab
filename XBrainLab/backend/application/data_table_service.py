"""Loaded-data table command handlers for the application command spine."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from XBrainLab.backend.dataset.state import DatasetTablePort

from .commands import (
    ApplySmartParseCommand,
    MetadataUpdate,
    RemoveFilesCommand,
    TableEdit,
    UpdateMetadataCommand,
)
from .errors import ApplicationError, PreconditionError
from .results import ErrorType


class DataTableCommandService:
    """Handle metadata, smart-parse, and row-removal commands for loaded data."""

    def __init__(self, *, dataset: DatasetTablePort) -> None:
        self.dataset = dataset

    def apply(
        self, command: TableEdit, invalidate: Callable[[TableEdit | None], bool]
    ) -> tuple[str, dict[str, Any]]:
        """Retain replay only for known changes to the recording table."""
        try:
            message, count, details = self._edit(command)
            self._validate_count(count)
            diagnostics: dict[str, Any] = {"success_count": count, **details}
            if count:
                empty = (
                    isinstance(command, RemoveFilesCommand)
                    and not self.dataset.get_loaded_data_list()
                )
                diagnostics["interpretation_lifecycle"] = {
                    "invalidated": invalidate(None if empty else command),
                    "reason": "legacy_raw_mutation",
                }
        except Exception as exc:
            if self.edit_may_have_applied(exc):
                invalidate(None)
            raise

        return message, diagnostics

    @staticmethod
    def _validate_count(count: int) -> None:
        if type(count) is not int:
            raise RuntimeError(
                "Legacy raw mutation handlers must report an integer success_count."
            )
        if count < 0:
            raise RuntimeError(
                "Legacy raw mutation handlers cannot report a negative success_count."
            )

    def _edit(self, command: TableEdit) -> tuple[str, int, dict[str, Any]]:
        if isinstance(command, UpdateMetadataCommand):
            return self._update_metadata(command)
        if isinstance(command, ApplySmartParseCommand):
            if not command.results:
                raise PreconditionError("smart parse results cannot be empty.")
            normalized = self.normalize_smart_parse_results(command.results)
            count = self.dataset.apply_smart_parse(normalized)
            return f"Smart parse updated {count} file(s).", count, {}

        if not isinstance(command, RemoveFilesCommand):
            raise TypeError("Unsupported table edit.")
        if not command.indices:
            raise PreconditionError("indices list cannot be empty.")
        before = len(self.dataset.get_loaded_data_list())
        self.dataset.remove_files([int(index) for index in command.indices])
        removed = before - len(self.dataset.get_loaded_data_list())
        if removed <= 0:
            raise PreconditionError("No valid files were selected for removal.")
        return (
            f"Removed {removed} file(s).",
            removed,
            {"requested_indices": command.indices},
        )

    def _update_metadata(
        self, command: UpdateMetadataCommand
    ) -> tuple[str, int, dict[str, Any]]:
        updates = self.metadata_updates(command)
        if not updates:
            raise PreconditionError("At least one metadata update is required.")
        if all(update.subject is None and update.session is None for update in updates):
            raise PreconditionError("subject or session is required.")

        loaded_count = len(self.dataset.get_loaded_data_list())
        selected: list[tuple[int, str | None, str | None]] = []
        skipped: list[int] = []
        for update in updates:
            if 0 <= update.index < loaded_count:
                selected.append(
                    (update.index, update.subject, update.session),
                )
            else:
                skipped.append(update.index)

        if not selected:
            raise PreconditionError("No valid metadata rows were selected.")
        updated = int(self.dataset.update_metadata_batch(selected))
        return (
            f"Updated metadata for {updated} file(s).",
            updated,
            {"skipped_indices": skipped},
        )

    @staticmethod
    def edit_may_have_applied(error: Exception) -> bool:
        """An uncertain write invalidates the reviewed data and its recipe."""
        diagnostics = getattr(error, "diagnostics", {})
        if isinstance(diagnostics, dict) and (
            diagnostics.get("rolled_back") is True
            or diagnostics.get("state_preserved") is True
        ):
            return False
        if isinstance(error, ApplicationError) and error.error_type in {
            ErrorType.CONFIRMATION_REQUIRED,
            ErrorType.PRECONDITION,
            ErrorType.VALIDATION,
        }:
            return False
        return not isinstance(error, (TypeError, ValueError))

    @staticmethod
    def metadata_updates(command: UpdateMetadataCommand) -> list[MetadataUpdate]:
        if command.updates:
            return command.updates
        if command.index is None:
            return []
        return [
            MetadataUpdate(
                index=command.index,
                subject=command.subject,
                session=command.session,
            ),
        ]

    @staticmethod
    def normalize_smart_parse_results(
        results: dict[str, tuple[str, str] | list[str] | Any],
    ) -> dict[str, tuple[str, str]]:
        normalized: dict[str, tuple[str, str]] = {}
        for path, value in results.items():
            if isinstance(value, dict):
                normalized[str(path)] = (
                    str(value.get("subject") or "-"),
                    str(value.get("session") or "-"),
                )
            elif isinstance(value, (tuple, list)) and len(value) >= 2:
                normalized[str(path)] = (str(value[0]), str(value[1]))
            else:
                raise ValueError(
                    "Smart parse results must map paths to metadata fields.",
                )
        return normalized
