# Workflow: Refactor Slice

Use the active plan for scope and dependencies. Resume outstanding outcomes across phases.
For disjoint work apply the [delegation criteria](../README.md#delegation-and-review).
For a project-wide cleanup, estimate deletions less replacement
cost across the whole scope before implementation, counting shared work once. Separate behavior
verification from the challenge to simplify the remaining implementation, including unchanged
paths. Keep acceptance until the whole scope is ready.

1. Fix the observable contract and [compare options](../skills/architecture-reviewer/SKILL.md#cleanup-decisions).
   For a replacement, specify what should disappear and how to detect its recurrence elsewhere.
2. Trace entries to consumers and implementations back to callers, including dynamic wiring,
   helpers, tests, tooling and unchanged files. Check language and library alternatives.
3. Establish a passing baseline. Try the strongest challenger in isolation. Use reversible
   commits and root complexity review. Compare the same inputs on separate state, including
   failures, cancellation, ordering and rollback where relevant. Never duplicate live writes.
   Resolve mismatches against the contract. Check [test sensitivity](test-audit.md).
4. For contested replacements, try the same change on both versions. Count independent edits,
   affected files and total additions/deletions across owners and tests. Remove trial changes.
   Inspect remaining and renamed paths for [cleanup completeness](../skills/code-reviewer/SKILL.md#cleanup-completeness).
   Keep the baseline if benefits disappear when counting new dependencies. Report rejected
   alternatives separately from achieved outcomes.
5. For project-wide cleanup and other work requiring independent review, have a non-author
   challenge the simplest alternative and scope before reading the author's conclusions.
   Inspect the actual diff and evidence. Resolve gaps and recheck similar sites, including
   previously reviewed phases. Leave a phase open while anything is unread, unresolved or untested.
6. For project-wide cleanup, record the decision and a discriminating check in the plan with
   separate tracked file:line references, author and reviewer. Reject placeholders, self-review
   and unrelated citations on inspection. Examples cannot substitute for full coverage.
   At final review bind the record to the last commit excluding the plan and use the
   [handoff workflow](handoff-candidate.md).
