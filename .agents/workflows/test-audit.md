# Workflow: Test Audit

1. Define the affected behavior, likely failures and intended claim. Identify which tests provide
   unit, integration, UI, real-data or evaluation evidence.
2. Apply [test-quality-reviewer](../skills/test-quality-reviewer/SKILL.md) to disputed coverage.
   Where practical, introduce a bounded fault temporarily and check that the relevant assertion catches it.
3. Report what to keep, remove or replace and which live failures remain uncovered. Update the
   validation authority only when the evidence contract changes.
