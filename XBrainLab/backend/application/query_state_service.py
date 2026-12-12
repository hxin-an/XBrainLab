"""Read-only query command handling for the application command spine."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from XBrainLab.backend.dataset.state import DatasetDetachedReadPort

from .commands import Command, QueryStateCommand
from .errors import PreconditionError
from .pipeline_stage import pipeline_stage_readiness_summary
from .results import ChangedState, CommandResult, ErrorType, HandlerResult
from .state import ApplicationStateSnapshot

if TYPE_CHECKING:
    from .state_service import StateSnapshotService
    from .view_publication import ApplicationViewPublication


class QueryStateCommandService:
    """Handle read-only query_state commands through the command spine."""

    def __init__(
        self,
        *,
        dataset: DatasetDetachedReadPort,
        state_builder: StateSnapshotService,
    ) -> None:
        self.dataset = dataset
        self.state_builder = state_builder

    def published_result(
        self, command: QueryStateCommand, publication: ApplicationViewPublication
    ) -> CommandResult:
        """Project an admitted revision without reading mutable study data."""
        state = publication.state
        # The public serializer spends a shared node budget in insertion order.
        # Keep the state and capabilities ahead of publication metadata.
        if command.query == "state":
            diagnostics: dict[str, Any] = {
                "state": state.to_dict(),
                "capabilities": publication.effective_capabilities.to_dict(),
                "publication_generation": publication.generation,
                "publication_revision": publication.revision,
                "state_reliable": state.state_reliable,
                "view_verified": publication.verified,
                "view_stale": publication.stale,
            }
            if publication.refresh_error is not None:
                diagnostics["view_refresh_error"] = publication.refresh_error
            unavailable = "Application state could not be verified. Retry shortly."
        elif command.query == "data_summary":
            diagnostics = {
                "query": command.query,
                "publication_generation": publication.generation,
                "publication_revision": publication.revision,
                "view_verified": publication.verified,
                "view_stale": publication.stale,
            }
            unavailable = "Dataset summary is temporarily unavailable. Retry shortly."
        else:
            raise ValueError(f"Unknown published query: {command.query}")

        if not publication.usable:
            message = publication.unavailable_reason or unavailable
            return CommandResult.failure_result(
                command_name=command.name.value,
                message=message,
                state=state,
                changed_state=ChangedState(state_unknown=True),
                error_type=ErrorType.PRECONDITION,
                recoverable=True,
                error_message=message,
                diagnostics=diagnostics,
            )

        if command.query == "data_summary":
            message = "Dataset summary ready."
            diagnostics = self.state_builder.data_summary_from_published_state(state)
        else:
            message = pipeline_stage_readiness_summary(state)
        return CommandResult.success_result(
            command_name=command.name.value,
            message=message,
            state=state,
            changed_state=ChangedState(),
            diagnostics=diagnostics,
        )

    def handle_query_state(
        self,
        command: Command,
        *,
        state: ApplicationStateSnapshot,
    ) -> HandlerResult:
        if not isinstance(command, QueryStateCommand):
            raise TypeError("Invalid command for query_state")

        query = str(command.query or "state").lower()
        if query in {"state", "data_summary"}:
            raise PreconditionError(
                "Published queries must use ApplicationService publication routing.",
            )
        if query == "data_lists":
            loaded_rows = self.dataset.get_loaded_data_rows()
            preprocessed_rows = self.dataset.get_preprocessed_data_rows()
            diagnostics: dict[str, Any] = {
                "raw_count": len(loaded_rows),
                "preprocessed_count": len(preprocessed_rows),
                "raw_files": [str(row.get("filepath", "")) for row in loaded_rows],
                "preprocessed_files": [
                    str(row.get("filepath", "")) for row in preprocessed_rows
                ],
                "raw_rows": loaded_rows,
                "preprocessed_rows": preprocessed_rows,
            }
            return "Data list query ready.", diagnostics
        if query == "label_import_targets":
            target_indices = command.params.get("target_indices")
            target_count = command.params.get("target_count", 0)
            if not isinstance(target_indices, list):
                raise PreconditionError("target_indices must be a list.")
            if (
                isinstance(target_count, bool)
                or not isinstance(target_count, int)
                or target_count < 0
            ):
                raise PreconditionError(
                    "target_count must be a non-negative integer.",
                )
            rows = self.dataset.get_label_import_target_rows(
                target_indices,
                target_count=target_count,
            )
            return (
                "Label import targets ready.",
                {
                    "payload_type": "label_import_targets",
                    "target_count": len(rows),
                    "targets": rows,
                },
            )
        if query == "preprocess_diagnostics":
            return (
                "Preprocess diagnostics ready.",
                dict(state.preprocessed.diagnostics),
            )
        if query == "smart_filter_suggestions":
            suggestions = self.state_builder.smart_filter_suggestions(command.params)
            return (
                "Smart filter suggestions ready.",
                {"suggestions": suggestions},
            )
        if query == "training_history":
            rows = self.state_builder.training_history()
            return (
                "Training history query ready.",
                {
                    "payload_type": "training_history",
                    "row_count": len(rows),
                    "rows": rows,
                },
            )
        raise ValueError(f"Unknown query_state request: {command.query}")


__all__ = ["HandlerResult", "QueryStateCommandService"]
