"""Tests for ContextAssembler policy and stage-filtered tool behaviour."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.assembler import ContextAssembler
from XBrainLab.llm.agent.prompt_policy import (
    STRICT_TOOL_RESPONSE_PROMPT_POLICY,
    PromptPolicyReadResult,
)
from XBrainLab.llm.pipeline_state import PipelineStage
from XBrainLab.llm.tools.base import BaseTool


def _prompt_policy_read(
    stage: PipelineStage,
    *,
    published_tools: frozenset[str] = frozenset(),
) -> PromptPolicyReadResult:
    snapshot = replace(ApplicationStateSnapshot.empty(), pipeline_stage=stage.value)
    return PromptPolicyReadResult(
        publication=ApplicationViewPublication(
            generation=1,
            state=snapshot,
            capabilities=build_capability_policy(snapshot),
        ),
        published_tools=published_tools,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestStageBasedFiltering:
    """ContextAssembler only includes tools allowed by the current stage."""

    def _build(self, stage: PipelineStage, tool_names: list[str]):
        registry = {}
        for n in tool_names:
            registry[n] = BaseTool(n, f"desc-{n}", {"type": "object", "properties": {}})

        with patch(
            "XBrainLab.llm.agent.assembler.read_prompt_policy",
            return_value=_prompt_policy_read(
                stage,
                published_tools=frozenset(tool_names),
            ),
        ):
            assembler = ContextAssembler(registry, Study())
            return assembler.build_system_prompt()

    @pytest.mark.parametrize(
        ("stage", "allowed", "excluded"),
        [
            (
                PipelineStage.EMPTY,
                ("import_eeg_data", "switch_panel"),
                ("apply_bandpass_filter",),
            ),
            (
                PipelineStage.DATA_LOADED,
                ("select_channels", "apply_bandpass_filter"),
                ("start_training",),
            ),
            (
                PipelineStage.DATASET_READY,
                ("select_model", "configure_training", "start_training"),
                ("apply_bandpass_filter",),
            ),
            (
                PipelineStage.TRAINING,
                ("switch_panel", "stop_training"),
                ("select_model",),
            ),
            (
                PipelineStage.TRAINED,
                (
                    "select_model",
                    "configure_training",
                    "start_training",
                    "clear_training_history",
                    "switch_panel",
                ),
                (),
            ),
        ],
    )
    def test_stage_filters_backend_enabled_tools(self, stage, allowed, excluded):
        prompt = self._build(stage, [*allowed, *excluded])
        for name in allowed:
            assert f'"name": "{name}"' in prompt
        for name in excluded:
            assert f'"name": "{name}"' not in prompt

    def test_no_tools_registered_shows_fallback(self):
        prompt = self._build(PipelineStage.EMPTY, [])
        assert "No executable workflow actions are available" in prompt

    def test_prompt_composes_the_canonical_decision_policy(self):
        prompt = self._build(
            PipelineStage.EMPTY,
            ["import_eeg_data", "switch_panel", "select_model"],
        )

        assert STRICT_TOOL_RESPONSE_PROMPT_POLICY.decision_instructions() in prompt
        assert "backend-stage-published action contracts" in prompt
        assert "Current backend workflow stage: empty\n" in prompt
        assert "Workflow Decision Context" not in prompt
        assert 'schema "xbrainlab.untrusted_context.v1"' in prompt
        assert "Only the listed workflow actions are available" in prompt

    def test_stage_filter_keeps_retired_tools_out_of_primary_prompt(self):
        prompt = self._build(
            PipelineStage.DATA_LOADED,
            [
                "scan_source",
                "preview_interpretation",
                "select_channels",
                "apply_bandpass_filter",
            ],
        )
        assert '"name": "select_channels"' in prompt
        assert '"name": "apply_bandpass_filter"' in prompt
        assert "scan_source" not in prompt
        assert "preview_interpretation" not in prompt

    def test_backend_policy_cannot_reintroduce_unpublished_model_tools(self):
        retired = {
            "load_data",
            "attach_labels",
            "get_dataset_info",
            "scan_source",
            "query_state",
            "list_files",
            "preview_interpretation",
            "save_interpretation_recipe",
            "reload_interpretation_recipe",
        }
        prompt = self._build(
            PipelineStage.EMPTY, [*retired, "import_eeg_data", "switch_panel"]
        )

        assert '"name": "import_eeg_data"' in prompt
        assert '"name": "switch_panel"' in prompt
        for tool_name in retired:
            assert tool_name not in prompt


class TestPromptContent:
    """Host policy/stage stay separate from untrusted runtime context."""

    @pytest.mark.parametrize("stage", list(PipelineStage))
    def test_stage_fact_and_available_actions_are_input_only(self, stage):
        with patch(
            "XBrainLab.llm.agent.assembler.read_prompt_policy",
            return_value=_prompt_policy_read(stage),
        ):
            assembler = ContextAssembler({}, Study())
            messages = assembler.get_messages(
                [{"role": "user", "content": "Explain the current state."}]
            )
            prompt = assembler.build_system_prompt()

        state_card = json.loads(messages[-1]["content"])["application_state"]
        assert state_card["workflow_stage"] == stage.value
        assert prompt == messages[0]["content"]
        assert f"Current backend workflow stage: {stage.value}\n" in prompt
        assert '"workflow_stage":' not in prompt
        assert "Help the user operate EEG software in English" in prompt
        assert "no data is loaded" not in prompt.lower()
        assert "Optional references arrive separately" in prompt
        assert "backend-stage-published action contracts" in prompt
        assert "No executable workflow actions are available at this stage" in prompt

    def test_rag_context_is_in_separate_untrusted_message(self):
        with patch(
            "XBrainLab.llm.agent.assembler.read_prompt_policy",
            return_value=_prompt_policy_read(PipelineStage.EMPTY),
        ):
            assembler = ContextAssembler({}, Study())
            assembler.add_context("RAG info")
            messages = assembler.get_messages(
                [{"role": "user", "content": "Import EEG data."}]
            )

        assert "RAG info" not in messages[0]["content"]
        context = json.loads(messages[1]["content"])
        runtime_item = next(
            item for item in context["items"] if item["type"] == "runtime_context"
        )
        assert runtime_item["data"] == {"text": "RAG info"}
        assert runtime_item["source"] == {"kind": "assistant_runtime_context"}
