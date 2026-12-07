"""Loaded-data table command handlers for the application command spine."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from XBrainLab.backend.dataset.state import DatasetTablePort

from .commands import (
    ApplySmartParseCommand,
    Command,
    MetadataUpdate,
    RemoveFilesCommand,
    TableEdit,
    UpdateMetadataCommand,
)
from .errors import ApplicationError, PreconditionError
from .results import ErrorType

HandlerResult = str | tuple[str, dict[str, Any]]


class DataTableCommandService:
    """Handle metadata, smart-parse, and row-removal commands for loaded data."""

    def __init__(
        self,
        *,
        dataset: DatasetTablePort,
    ) -> None:
        self.dataset = dataset

    def handle_update_metadata(self, command: Command) -> HandlerResult:
        if not isinstance(command, UpdateMetadataCommand):
            raise TypeError("Invalid command for update_metadata")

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
            {"success_count": updated, "skipped_indices": skipped},
        )

    def handle_apply_smart_parse(self, command: Command) -> HandlerResult:
        if not isinstance(command, ApplySmartParseCommand):
            raise TypeError("Invalid command for apply_smart_parse")
        if not command.results:
            raise PreconditionError("smart parse results cannot be empty.")
        normalized = self.normalize_smart_parse_results(command.results)
        count = self.dataset.apply_smart_parse(normalized)
        return (
            f"Smart parse updated {count} file(s).",
            {"success_count": count},
        )

    def handle_remove_files(self, command: Command) -> HandlerResult:
        if not isinstance(command, RemoveFilesCommand):
            raise TypeError("Invalid command for remove_files")
        if not command.indices:
            raise PreconditionError("indices list cannot be empty.")
        before = len(self.dataset.get_loaded_data_list())
        self.dataset.remove_files([int(index) for index in command.indices])
        after = len(self.dataset.get_loaded_data_list())
        removed = before - after
        if removed <= 0:
            raise PreconditionError("No valid files were selected for removal.")
        return (
            f"Removed {removed} file(s).",
            {"success_count": removed, "requested_indices": command.indices},
        )

    def record_edit(
        self,
        command: TableEdit,
        diagnostics: dict[str, Any],
        *,
        invalidate: Callable[[TableEdit | None], bool],
    ) -> dict[str, Any]:
        """Keep reviewed EEG and replay choices in sync with committed table edits."""
        count = diagnostics.get("success_count")
        if type(count) is not int:
            raise RuntimeError(
                "Legacy raw mutation handlers must report an integer success_count."
            )
        if count < 0:
            raise RuntimeError(
                "Legacy raw mutation handlers cannot report a negative success_count."
            )
        if not count:
            return diagnostics
        empty = (
            isinstance(command, RemoveFilesCommand)
            and not self.dataset.get_loaded_data_list()
        )
        return {
            **diagnostics,
            "interpretation_lifecycle": {
                "invalidated": invalidate(None if empty else command),
                "reason": "legacy_raw_mutation",
            },
        }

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
