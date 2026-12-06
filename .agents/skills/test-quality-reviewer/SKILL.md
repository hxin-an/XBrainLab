---
name: test-quality-reviewer
description: "Use for judging whether XBrainLab tests detect real failures, including mock-heavy tests, detail assertions, weak fixtures, and overstated evidence. Do not use merely to run tests."
---

# Test Quality Reviewer

For each disputed test, name a realistic defect and the assertion that would fail. Trace fixture
data, mocks and setup back to the supported entry and its preconditions. For important side
effects, look for a workflow that observes the result with the real owner in place.

Delete checks that only pin private structure or a retired contract. Remove redundant tests
when another assertion catches the same failure. Replace a weak test only when a live behavior
loses meaningful protection or a required claim still lacks evidence. Choose the smallest check
that actually observes the failure.

Use the [test audit workflow](../../workflows/test-audit.md) for a suite-level review.
