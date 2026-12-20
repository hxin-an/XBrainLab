---
name: refactor-slicer
description: "Use for behavior-preserving replacements and cleanup of XBrainLab product code and engineering tools. Scope by observable outcome and rollback boundary."
---

# Refactor Slicer

Size commits for rollback. Keep the original design goal open across prerequisite repairs.
Identify the owning command, publication and visible invariants. Use the
[architecture criteria](../architecture-reviewer/SKILL.md#cleanup-decisions) for disputed boundaries.

For substantial replacements, try removing the old path in an isolated candidate first.
Trace each break to a required behavior or an implementation dependency. Resolve only necessary
prerequisites and retry the replacement. Discard only your own experimental edits. Remove redundant
callers, dedicated tests and config with the retired path. Follow the
[refactor workflow](../../workflows/refactor-slice.md) for comparison and adoption.
