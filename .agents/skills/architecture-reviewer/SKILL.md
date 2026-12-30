---
name: architecture-reviewer
description: "Compare XBrainLab designs, data ownership and change costs across product and engineering boundaries. Excludes line reviews and status summaries."
---

# Architecture Reviewer

Identify callers, observable results, state owners and failure boundaries. Trace admission,
mutation, publication and cleanup through consumers, including readers of the same revision.
Separate requirements from choices made by the current implementation.

## Cleanup decisions

For a contested design, compare the current path, deletion or consolidation, and a design derived
from the contract alone. Start independently of the author's conclusions. Name the data each
interface must expose, who can change it and the old decision or dependency each option removes.
Include the cheapest safe option. Keep a boundary when a concrete input, failure or consumer
requires it. A caller proves reachability only.

Pick a plausible future change before choosing. Walk it through the options, counting independent
places to edit, including callers and tests. Check for knowledge moved into adapters, registries
or fixtures. For a high-risk replacement have the independent reviewer keep a second change
unseen until comparison. Distinguish estimates from edits actually tried. Recommend retaining
the baseline when no option earns its cost.

For tools, trace registrations to a recurring operator or CI task. Check external entry points,
migration users and unique outputs before deleting. Self-enumerating tests cannot establish use.

Use the [architecture review workflow](../../workflows/architecture-review.md) for scope and evidence.
