# Workflow: Architecture Review

1. Define the decision, affected workflows and consumers. Read the relevant current and target
   architecture sections.
2. Apply the tracing and cleanup criteria in [architecture-reviewer](../skills/architecture-reviewer/SKILL.md).
   Rank gaps by observable impact and name the supporting evidence or unresolved assumption.
   For a disputed boundary, consult only the relevant criteria for
   [EEG semantics](../skills/data-interpretation-reviewer/SKILL.md),
   [resource costs](../skills/performance-resource-reviewer/SKILL.md) or
   [trust and privacy](../skills/security-privacy-reviewer/SKILL.md).
3. Propose a bounded slice with the ownership change, baseline, rollback and focused validation.

A review-only request ends with findings. Update canonical guidance only within an authorized change.
