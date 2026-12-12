# Workflow: Refactor Slice

1. Update the active plan under the root Plan-first rules. Identify the entry, affected consumers,
   responsibility to change, rollback and observable baseline using [refactor-slicer](../skills/refactor-slicer/SKILL.md).
2. Run the passing baseline, make the change, then exercise the same behavior through the supported
   entry. Apply root complexity review when triggered. Continue through the authorized outcome.
3. For deep cleanup, follow each decision across all callers, including unchanged code. Start from
   both the supported outcome and the implementations. Check short helpers, equivalent logic under
   different names, fixtures and script entry points. Compare against the existing owner, language
   and library primitives before adding a shared abstraction.
4. Reconcile each candidate with deletion, consolidation or a concrete reason to keep it. A reason
   for keeping a file cannot justify every complex function in it. Name a distinguishing input,
   failure or consumer for each difference retained. Follow tools through the output reader and
   ask what fails if the tool and its dedicated tests disappear together.
5. Check [test sensitivity](test-audit.md) and [cleanup completeness](../skills/code-reviewer/SKILL.md#cleanup-completeness)
   separately from regressions. Revisit similar sites if a review exposes a missed class of issues.
   Unread areas, unresolved decisions or unverified fixes keep the original scope open.
6. Recompute candidates on the current source. Reconcile both directions with the prior list,
   including additions, renamed and removed items. A passing run cannot prove fault sensitivity
   or necessity. Have a non-author challenge coverage of the original scope and retention reasons
   against actual evidence, including unchanged areas. Reopen all affected groups on a missed class.
7. For handoff, give the revision, supported commands, expected observations, actual results and
   limits. Another maintainer must be able to check the claim without chat history or local logs.
