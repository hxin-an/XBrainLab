# Workflow: Documentation Site Redesign

Use [docs-site-product-designer](../skills/docs-site-product-designer/SKILL.md) for site design.
Consult [docs-curator](../skills/docs-curator/SKILL.md) for content authority and
[ui-product-reviewer](../skills/ui-product-reviewer/SKILL.md) for visual review when needed.

## Brief

1. Confirm the UI/docs-site mutation authorization required by root `AGENTS.md`.
2. Inspect `mkdocs.yml`, the landing page, current status page, theme overrides, and only verified
   artifacts proposed for display.
3. Define audiences, top tasks, first-screen questions, navigation hierarchy, and non-goals.

## Implement

- Prefer existing pages, Material primitives, and bounded CSS.
- Do not edit generated `site/`, add a mirrored documentation source directory, or promote
  worklogs/records to primary navigation.
- Verify every artifact path and identity before linking it.
- Do not create product claims to fill a visual component.

## Validate

1. Run `poetry run -- mkdocs build --strict`.
2. Capture desktop and narrow screenshots when layout/CSS changes.
3. Inspect hierarchy, contrast, wrap/overflow, cards/tables, focus, scroll, broken media, and claims.
4. Report source files, build result, visual evidence, and unresolved browser/aesthetic decisions.
