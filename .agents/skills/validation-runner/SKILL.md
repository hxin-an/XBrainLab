---
name: validation-runner
description: "Use for selecting and interpreting XBrainLab tests, source guards, dashboards, MkDocs, real-data, UI, and handoff gates. Do not invent commands or overstate results."
---

# Validation Runner

Select evidence proportional to the declared scope and claim.

## Authority

Read the [validation contract](../../../docs/validation/README.md). Reuse same-head CI evidence before
running equivalent local work. Explicit full dossiers use the [registry](../../../scripts/dev/handoff_gate_spec.py) through
the canonical manifest runner; do not invent a reduced full-dossier profile.

## Workflow

1. Define changed areas, expected behavior, environment, and intended claim.
2. Select the smallest focused test that directly protects the change.
3. Add a source guard or adjacent regression only when it directly protects the declared contract.
4. Use deterministic tools for source identity, check conclusions, counts and artifact state. Review
   changed UI design/anomalies visually; unchanged screenshots do not require another model pass.
5. Distinguish scope-complete work from checkpoint and handoff-ready; do not escalate one into the
   next evidence tier automatically. A checkpoint does not end authorized work; follow
   [the handoff workflow](../../workflows/handoff-candidate.md) for CI, blockers and pre-merge notification.

## Comparing implementations

Use the same inputs, runtime and checks on isolated state. Compare published results and side
effects, preserving order and logical identity when paths or generated IDs differ. Identify
changed tests and skips. Report elapsed time and token use only where measured. A successful
behavior comparison alone cannot establish lower maintenance cost.

## Interpretation

- Dashboard PASS is engineering evidence, not product, thesis, scientific, or human acceptance.
- Mock-heavy unit tests are a regression floor, not a real workflow claim.
- Different formats from one dataset are not dataset diversity.
- Offscreen UI evidence does not replace native Windows acceptance.
- Evidence from a different SHA, dirty source, stale branch, or reduced denominator cannot certify
  the candidate.

Report the minimum relevant command/result, supported and unsupported claims, completion label, and
advisory follow-up. Persist a receipt only when the evidence contract requires one.
