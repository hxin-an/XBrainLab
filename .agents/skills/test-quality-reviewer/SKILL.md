---
name: test-quality-reviewer
description: "Use for judging whether XBrainLab tests detect real failures, including mock-heavy tests, detail assertions, weak fixtures, and overstated evidence. Do not use merely to run tests."
---

# Test Quality Reviewer

Start with the behavior and failure cases that need protection. Compare that set with the suite,
including shared setup, platform selection and gaps. Discard redundant scenarios only after showing
which surviving assertion detects the same failure under the same preconditions.
For each disputed test, name a realistic defect and the assertion that would fail. Trace fixture
data, mocks and setup back to the supported entry and its preconditions. For important side
effects, look for a workflow that observes the result with the real owner in place.

Recommend removing checks that only pin private structure or a retired contract. For a gap,
propose the smallest check that observes the failure. Explain what protection would be lost.

Use the [test audit workflow](../../workflows/test-audit.md) for a suite-level review.
