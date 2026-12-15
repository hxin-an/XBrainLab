"""Tests for AgentMetricsTracker and TurnMetrics."""

from __future__ import annotations

import gc
import time
import weakref
from unittest import TestCase

from XBrainLab.llm.agent.metrics import AgentMetricsTracker, TurnMetrics


class TestTurnMetrics:
    def test_defaults(self):
        m = TurnMetrics()
        assert m.input_chars == 0
        assert m.output_chars == 0
        assert m.llm_calls == 0
        assert m.tool_count == 0
        assert m.duration_ms == 0.0

    def test_token_estimation(self):
        m = TurnMetrics(input_chars=400, output_chars=200)
        assert m.estimated_input_tokens == 100
        assert m.estimated_output_tokens == 50

    def test_record_tool(self):
        m = TurnMetrics()
        m.record_tool("import_eeg_data", True, 150.0)
        m.record_tool("preprocess", False, 50.0, "file not found")
        assert m.tool_count == 2
        assert m.tool_success_count == 1
        assert m.tool_executions[1].error == "file not found"

    def test_finalize(self):
        m = TurnMetrics()
        # Override start_time to ensure measurable duration
        m.start_time = time.monotonic() - 0.1  # 100ms ago
        m.finalize()
        assert m.end_time > 0
        assert m.duration_ms >= 50  # at least 50ms

    def test_duration_before_finalize(self):
        m = TurnMetrics()
        assert m.duration_ms == 0.0


class TestAgentMetricsTracker:
    def test_init(self):
        t = AgentMetricsTracker()
        assert len(t.conversation_id) == 12
        assert t.current_turn is None

    def test_start_turn(self):
        t = AgentMetricsTracker()
        turn = t.start_turn()
        assert turn.conversation_id == t.conversation_id
        assert t.current_turn is turn

    def test_finished_turn_is_returned_and_released(self):
        t = AgentMetricsTracker()
        turn = t.start_turn()
        reference = weakref.ref(turn)
        assert t.finish_turn() is turn
        assert turn.end_time >= turn.start_time
        assert t.current_turn is None
        assert t.finish_turn() is None
        del turn
        gc.collect()
        assert reference() is None

    def test_successive_turns_emit_completed_metrics_in_order(self):
        t = AgentMetricsTracker()
        with TestCase().assertLogs("XBrainLab.LLM.Metrics", level="INFO") as logs:
            first = t.start_turn()
            first.record_tool("import_eeg_data", True, 150.0)
            second = t.start_turn()
            assert first.end_time <= second.start_time
            assert t.current_turn is second
            second.llm_calls = 2
            assert t.finish_turn() is second
        summaries = [
            entry.getMessage()
            for entry in logs.records
            if entry.getMessage().startswith("turn_complete | ")
        ]
        assert len(summaries) == 2
        assert f"turn={first.turn_id} conv={t.conversation_id}" in summaries[0]
        assert "tools=1/1" in summaries[0]
        assert f"turn={second.turn_id} conv={t.conversation_id}" in summaries[1]
        assert "llm_calls=2 " in summaries[1]
        assert "tools=0/0" in summaries[1]

    def test_reset(self):
        t = AgentMetricsTracker()
        old_id = t.conversation_id
        t.start_turn()
        t.finish_turn()
        t.reset()
        assert t.conversation_id != old_id
        assert t.current_turn is None
