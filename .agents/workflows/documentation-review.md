# Workflow: Documentation Review

Use [docs-curator](../skills/docs-curator/SKILL.md) for content and
[validation-runner](../skills/validation-runner/SKILL.md) for build and claim evidence.

1. Define the disputed topic and list every place that claims authority over it.
2. Verify current facts from Git, source, runtime evidence, and canonical docs.
3. Classify content as current, architecture, target, planning, decision, validation, or record.
4. Merge useful material into its one authority and delete superseded control surfaces.
5. Remove historical records from active/dispatch labels and repair links/navigation.
6. Run the guidance audit and `git diff --check`. Build affected MkDocs sites in strict mode.
7. Add at most one implementation record only when the decision or long-lived provenance changed.

Done means no unnecessary new top-level document, no current/target/history mixing, no broken links,
and no reusable guidance containing mutable branch/gate truth.
