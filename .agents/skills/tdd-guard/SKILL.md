---
name: tdd-guard
description: "Use for XBrainLab bug/core behavior test-first loops and passing characterization baselines for refactors. Do not require artificial red tests for pure refactors."
---

# TDD Guard

Select a check that observes the public result, state transition, recipe trace, UI state or real
side effect. Use mocks for expensive or external dependencies. If a fixture bypasses the behavior
or fails for an unrelated reason, repair the fixture or choose a check that exercises the requirement.

Use the [TDD workflow](../../workflows/tdd-change.md) to select and rerun the baseline.
