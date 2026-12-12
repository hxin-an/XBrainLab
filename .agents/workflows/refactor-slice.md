# Workflow: Refactor Slice

1. Update the active plan under the root Plan-first rules. Identify the entry, affected consumers,
   responsibility to change, rollback and observable baseline using [refactor-slicer](../skills/refactor-slicer/SKILL.md).
2. Run the passing baseline, make the change, then exercise the same behavior through the supported
   entry. Apply root complexity review when triggered. Continue through the authorized outcome.
3. For deep cleanup, reconcile each original area with its consumers, removal or retention decision
   and evidence. Include untouched files. An unread area, unsupported retention or outstanding
   in-scope fix keeps the overall cleanup open even when a slice passes.
4. Check integrated behavior and [cleanup completeness](../skills/code-reviewer/SKILL.md#cleanup-completeness)
   separately. Apply the [review rules](../README.md#delegation-and-review). Verify findings against
   source, resolve gaps and recheck the affected boundaries before delivery.
