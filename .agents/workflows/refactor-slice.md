# Workflow: Refactor Slice

Use the active plan for scope and dependencies. Resume outstanding outcomes across phases.
For disjoint work apply the [delegation criteria](../README.md#delegation-and-review).
For a project-wide cleanup, estimate deletions less replacement
cost across the whole scope before implementation, counting shared work once. Separate behavior
verification from the challenge to simplify the remaining implementation, including unchanged
paths. Keep acceptance until the whole scope is ready.

1. Describe the outcome, consumers, data invariants and credible failures. Use the
   [architecture criteria](../skills/architecture-reviewer/SKILL.md#cleanup-decisions) to compare
   deletion, consolidation and replacement before relying on historical retention decisions.
2. Trace the supported entries to their outputs, then independently trace implementations back to
   consumers. Include dynamic registrations, short helpers, tests, tooling and untouched files.
   A caller demonstrates reachability. Justify each layer by a responsibility the simpler design
   cannot meet, or remove it. Check language and library alternatives.
3. Run a passing observable baseline. Implement in reversible commits, including any replacement
   tests. Follow root complexity review. Rerun the same entry and check [test sensitivity](test-audit.md).
4. Recompute the phase's candidates, including additions and renames. Compare both directions.
   For each retained difference identify a distinguishing input, failure or consumer. Check
   [cleanup completeness](../skills/code-reviewer/SKILL.md#cleanup-completeness) separately from
   regressions. A file-level purpose cannot justify every function.
5. For project-wide cleanup and other work requiring independent review, have a non-author
   challenge the simplest alternative and scope before reading the author's conclusions.
   Inspect the actual diff and evidence. Resolve gaps and recheck similar sites, including
   previously reviewed phases. Leave a phase open while anything is unread, unresolved or untested.
6. For project-wide cleanup, record the decision and a discriminating check in the plan with
   separate tracked file:line references, author and reviewer. Reject placeholders, self-review
   and unrelated citations on inspection. Examples cannot substitute for full coverage.
   At final review bind the record to the last commit excluding the plan and use the
   [handoff workflow](handoff-candidate.md).
