---
name: architecture-reviewer
description: "Use for XBrainLab current-versus-target boundaries across UI, backend, data, Assistant, validation, and docs. Do not use for line-level code review or read-only current-status and roadmap summaries."
---

# Architecture Reviewer

Trace each affected entry through admission, mutation, publication, errors and cleanup to its
consumers. Check the implemented path against current evidence and the approved target. Identify
where UI, application, domain or persistence code repeats a decision or owns a second copy of state.
Check how multiple readers observe a consistent revision.

## Cleanup decisions

Before reading past retention arguments, sketch the smallest design meeting the user contract.
Identify necessary inputs, outputs, mutable state and failure boundaries. Compare the actual design
against this alternative, including the cost of changing one policy across entries.
If this layer disappeared, which behavior, data guarantee, caller or engineering task would break?
If none depends on it, recommend removal. Compare a realistic change with and without the layer. Which
places would need edits, and who would own error handling, state or compatibility afterward?
Apply the same question to substantial layers proposed for retention. Keep boundaries that localize
a real change or protect a contract, lifecycle or data invariant.

Trace supported public entries, including documented external callers, separately from engineering
tools used by operators or CI. Follow registry references through to their consuming operation.
A registry and tests that only enumerate one another provide no independent usage evidence.
For scripts, identify the recurring task and who runs it. A completed one-time probe or migration
can be removed after checking remaining migration users, required evidence and unique outputs.

Use the [architecture review workflow](../../workflows/architecture-review.md) to scope the decision.
