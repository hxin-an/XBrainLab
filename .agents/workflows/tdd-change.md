# Workflow: TDD Change

For a bug or new behavior, follow the root Plan-first rules. Use [tdd-guard](../skills/tdd-guard/SKILL.md)
to reproduce the observable failure with an existing or new test. Confirm the intended failure,
implement the smallest coherent change, and rerun the test and directly related checks.
Preserve the assertions that protect the contract.

For a behavior-preserving change, use the passing baseline in the [refactor workflow](refactor-slice.md).
