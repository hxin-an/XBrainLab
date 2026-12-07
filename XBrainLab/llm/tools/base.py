"""Prompt metadata shared by direct commands and GUI handoffs."""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any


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
