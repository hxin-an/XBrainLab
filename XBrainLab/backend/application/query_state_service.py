"""Read-only query command handling for the application command spine."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from XBrainLab.backend.dataset.state import DatasetDetachedReadPort
from XBrainLab.backend.utils.public_diagnostics import safe_exception_type_name

from .commands import Command, CommandName, QueryStateCommand
from .errors import PreconditionError, map_exception
from .pipeline_stage import pipeline_stage_readiness_summary
from .results import (
    ChangedState,
    CommandResult,
    ErrorType,
    HandlerResult,
    rejected_precondition,
)
from .state import ApplicationStateSnapshot

if TYPE_CHECKING:
    from XBrainLab.backend.training.state import TrainingReadBoundary

    from .state_service import StateSnapshotService
    from .view_publication import ApplicationViewPublication


_QUERY_BUSY_MESSAGE = "Application state is changing. Retry this query shortly."
_PUBLISHED_QUERIES = {"state", "data_summary"}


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

    @staticmethod
    def published_query(command: QueryStateCommand) -> str | None:
        """Select the queries served entirely by one immutable publication."""
        query = str(command.query or "state").lower()
        return query if query in _PUBLISHED_QUERIES else None

    def verify_read(
        self, command: QueryStateCommand, publication: ApplicationViewPublication
    ) -> TrainingReadBoundary | None:
        if not publication.usable:
            raise PreconditionError(
                publication.unavailable_reason
                or "Application state could not be verified. Retry shortly."
            )
        if str(command.query or "").lower() != "training_history":
            return None
        self.state_builder.verified_training_read(publication.training_boundary)
        return publication.training_boundary

    @staticmethod
    def rejected_read(
        command: QueryStateCommand,
        publication: ApplicationViewPublication,
        error: Exception | None = None,
    ) -> CommandResult:
        """Reject an unavailable live read without refreshing the study."""
        message = _QUERY_BUSY_MESSAGE
        diagnostics: dict[str, Any] = {"application_busy": True}
        if error is not None:
            mapped = map_exception(error)
            message = str(mapped) or message
            diagnostics = {**mapped.diagnostics, "read_only_query": True}
        diagnostics.update(
            query=command.query,
            publication_generation=publication.generation,
            publication_revision=publication.revision,
        )
        if error is not None:
            diagnostics.update(
                publication_usable=publication.usable,
                exception_type=safe_exception_type_name(error),
            )
        return rejected_precondition(
            command_name=CommandName.QUERY_STATE.value,
            message=message,
            state=publication.state,
            diagnostics=diagnostics,
        )

    def published_result(
        self, query: str, publication: ApplicationViewPublication
    ) -> CommandResult:
        """Project an admitted revision without reading mutable study data."""
        state = publication.state
        # The public serializer spends a shared node budget in insertion order.
        # Keep the state and capabilities ahead of publication metadata.
        if query not in _PUBLISHED_QUERIES:
            raise ValueError(f"Unknown published query: {query}")
        message = publication.public_unavailable_reason
        diagnostics: dict[str, Any]
        if query == "data_summary" and message is None:
            diagnostics = self.state_builder.data_summary_from_published_state(state)
        else:
            diagnostics = (
                {
                    "state": state.to_dict(),
                    "capabilities": publication.effective_capabilities.to_dict(),
                }
                if query == "state"
                else {"query": query}
            )
            diagnostics.update(
                publication_generation=publication.generation,
                publication_revision=publication.revision,
            )
            if query == "state":
                diagnostics["state_reliable"] = state.state_reliable
            diagnostics.update(
                view_verified=publication.verified, view_stale=publication.stale
            )
            if query == "state" and publication.refresh_error is not None:
                diagnostics["view_refresh_error"] = publication.refresh_error

        if message is not None:
            return CommandResult.failure_result(
                command_name=CommandName.QUERY_STATE.value,
                message=message,
                state=state,
                changed_state=ChangedState(state_unknown=True),
                error_type=ErrorType.PRECONDITION,
                recoverable=True,
                error_message=message,
                diagnostics=diagnostics,
            )

        return CommandResult.success_result(
            command_name=CommandName.QUERY_STATE.value,
            message=(
                pipeline_stage_readiness_summary(state)
                if query == "state"
                else "Dataset summary ready."
            ),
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
        if query in _PUBLISHED_QUERIES:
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
