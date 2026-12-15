---
name: refactor-slicer
description: "Use for behavior-preserving XBrainLab refactors and cleanup of product paths or engineering tools. Scope slices by callers, ownership, and verifiable behavior."
---

# Refactor Slicer

Choose a slice by its required outcome. A slice limits rollback cost, not the size of the solution.
Replace a complete implementation when simpler than keeping it and fixing individual symptoms.
Retire its unused callers, tests and configuration in the same change. For state changes, identify the owning command
and publication contract. For presentation work, identify widget/layout ownership and the visual
invariants. A slice may span both when the observable outcome depends on both.

For deep cleanup, compare deletion, consolidation in the existing owner and retention using the
[architecture cleanup criteria](../architecture-reviewer/SKILL.md#cleanup-decisions).
Extract a responsibility when it reduces concrete coupling or isolates a necessary boundary.
Follow the [refactor workflow](../../workflows/refactor-slice.md) for the baseline and review.
