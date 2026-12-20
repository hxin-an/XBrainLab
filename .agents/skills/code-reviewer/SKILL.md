---
name: code-reviewer
description: "Review XBrainLab changes for regressions and check cleanup completeness across the requested scope, including unchanged code. Excludes architecture-only planning."
---

# Code Reviewer

Follow the [delegation criteria](../../README.md#delegation-and-review). For independent cleanup review, give the reviewer
the original requirement, source revision and risk question first. Have them identify gaps before
showing the author's list, then reconcile both lists against the diff and evidence.

## Review order

1. Start with the contract and actual consumers. Form an alternative, then inspect diff and tests.
2. Trace each changed state transition, callback, async boundary, and error path.
3. Check EEG/data semantics, persistence, cancellation, cleanup, and UI refresh where applicable.
4. For a defect, search the owner and directly coupled call sites for the same failure.
5. Inspect tests for observable outcomes rather than mock choreography.
6. Assess responsibility, naming, duplication, fallback creep, and module size.
7. Compare the change with relevant architecture boundaries and validation claims.

## Cleanup completeness

Give separate verdicts on behavior and simplification. Inspect unchanged paths and trace
whether the retired decision still exists under other names, in callers or in test setup.
For contested replacements, apply the withheld scenario to both designs and report the
edits or lost guarantees. Reject a win from moving lines or weakening assertions. Identify
unexamined areas and any mismatch between the winning design and the actual diff.

## Findings

Apply root scope rules. Report every demonstrated acceptance gap with its location and evidence.
Show a reachable failure for a defect. For redundant work, show which responsibility or check
is duplicated or obsolete and how you verified that. Mark unresolved assumptions explicitly.
A finding grants no permission to edit.

## Maintainability guard

- Flag god objects, mixed UI/application/domain responsibilities, repeated workflow truth, hidden
  compatibility branches, and unbounded caches.
- Check production LOC, files, owner delta, and root complexity triggers without treating raw size
  as a correctness verdict.
- Do not demand abstractions for one-off code without demonstrated reuse or coupling reduction.
- Judge necessary structure by clear responsibilities and reliability, not minimum files or LOC.
- Do not weaken assertions or preserve obsolete paths merely to keep tests green.
- If no defect is found, state residual risks and validation not examined.
