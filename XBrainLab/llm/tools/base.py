"""Prompt metadata shared by direct commands and GUI handoffs."""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from .result_contract import ToolCommandResult, UiRequest


@dataclass(frozen=True, eq=False)
class BaseTool:
    """Describe a tool. The application service executes direct commands."""

    name: str
    description: str
    _parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
    )
    requires_confirmation: bool = field(default=False, kw_only=True)

    @property
    def parameters(self) -> dict[str, Any]:
        """Give each verifier or prompt builder its own mutable schema."""
        return deepcopy(self._parameters)

    def execute(self, study: Any, **kwargs: Any) -> ToolCommandResult | UiRequest:
        """GUI tools override this to return a typed request to the host."""
        raise NotImplementedError
