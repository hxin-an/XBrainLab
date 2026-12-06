# Workflow: Refactor Slice

1. Update the active plan under the root Plan-first rules. Identify the entry, affected consumers,
   responsibility to change, rollback and observable baseline using [refactor-slicer](../skills/refactor-slicer/SKILL.md).
2. Run the passing baseline, make the change, then exercise the same behavior through the supported
   entry. Apply root complexity review when triggered. Continue through the authorized outcome.
3. For a deep cleanup, reconcile each originally scoped area with its consumers, removal or
   retention decision, and evidence. Disclose unread or unverified areas. Resolve in-scope gaps.
4. Review the integrated behavior, retained responsibilities and tests. Apply independent review
   to high-risk boundaries and the handoff gates to delivery.
