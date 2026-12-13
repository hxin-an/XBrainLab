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
    _normalize_object_schema(parameters)
    return {
        "name": tool.name,
        "taxonomy": TOOL_TAXONOMY.get(tool.name, "Workflow"),
        "description": tool.description,
        "parameters": parameters,
    }


def _normalize_object_schema(schema: dict[str, Any]) -> None:
    if schema.get("type") != "object":
        return

    properties = schema.get("properties")
    if isinstance(properties, dict):
        schema.setdefault("additionalProperties", False)
        for property_schema in properties.values():
            if isinstance(property_schema, dict):
                _normalize_object_schema(property_schema)
                _normalize_array_schema(property_schema)
    else:
        schema.setdefault("properties", {})
        schema.setdefault("additionalProperties", False)


def _normalize_array_schema(schema: dict[str, Any]) -> None:
    if schema.get("type") != "array":
        return
    items = schema.get("items")
    if isinstance(items, dict):
        _normalize_object_schema(items)
        _normalize_array_schema(items)
