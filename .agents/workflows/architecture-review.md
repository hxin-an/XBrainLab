# Workflow: Architecture Review

1. Identify the decision, supported consumers and relevant current and target contracts.
2. Use the [architecture criteria](../skills/architecture-reviewer/SKILL.md). Rank options by
   correctness, change locality and total cost. State what observation would reverse the choice.
   Consult [EEG](../skills/data-interpretation-reviewer/SKILL.md),
   [resources](../skills/performance-resource-reviewer/SKILL.md) or
   [trust](../skills/security-privacy-reviewer/SKILL.md) only at the affected boundary.
3. Return the recommended change, rollback boundary, distinguishing check and remaining unknowns.
   Read-only reviews end here. Authorized replacements use the [refactor workflow](refactor-slice.md).
