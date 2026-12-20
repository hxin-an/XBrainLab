"""Prompt-facing tool schema helpers for local tool-call planning."""

from __future__ import annotations

from typing import Any

from XBrainLab.llm.action_contracts import AGENT_ACTION_CONTRACTS
from XBrainLab.llm.tools.base import BaseTool

TOOL_TAXONOMY: dict[str, str] = AGENT_ACTION_CONTRACTS.taxonomy()


def tool_contract_for_llm(
    tool: BaseTool,
) -> dict[str, Any]:
    """Return a compact, schema-constrained tool definition for the LLM."""
    # BaseTool.parameters returns a detached schema for each caller.
    parameters = tool.parameters
    if parameters.get("type") == "object":
        _normalize_schema(parameters)
    return {
        "name": tool.name,
        "taxonomy": TOOL_TAXONOMY.get(tool.name, "Workflow"),
        "description": tool.description,
        "parameters": parameters,
    }


def _normalize_schema(schema: dict[str, Any]) -> None:
    """Close object schemas, including nested properties and array members."""
    if schema.get("type") == "object":
        schema.setdefault("additionalProperties", False)
        properties = schema.setdefault("properties", {})
        if isinstance(properties, dict):
            for child in properties.values():
                if isinstance(child, dict):
                    _normalize_schema(child)
    elif schema.get("type") == "array":
        items = schema.get("items")
        if isinstance(items, dict):
            _normalize_schema(items)
