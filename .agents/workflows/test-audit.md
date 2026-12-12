# Workflow: Test Audit

1. Define the affected behavior, likely failures and intended claim. Identify which tests provide
   unit, integration, UI, real-data or evaluation evidence.
2. Look separately for mock density (including fixtures), interaction-only assertions and outcomes
   already true in setup. Follow checks in fixtures, helpers and child processes before classifying
   tests without a local assertion. Check that the real consumer sees a transition.
3. Apply [test-quality-reviewer](../skills/test-quality-reviewer/SKILL.md) to disputed coverage.
   For read-only review, identify the fault the assertion should catch. When authorized, disable
   the operation or return a stale result in isolation. Confirm the intended assertion fails and
   rerun unmodified. Import errors, timeouts and unrelated failures do not count.
4. Report what to keep, remove or replace and which live failures remain uncovered. Update the
   validation authority only when the evidence contract changes.
