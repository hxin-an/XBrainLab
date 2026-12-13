"""Classify changed repository paths into CI validation scopes."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class ChangeScope:
    """The CI lanes required for one non-empty diff."""

    product: bool
    ui_visual: bool
    agent_guidance: bool


GUIDANCE_EXACT_PATHS = frozenset(
    {
        "AGENTS.md",
        ".codex/config.toml",
        "scripts/dev/audit_agent_guidance.py",
        "tests/unit/scripts/test_audit_agent_guidance.py",
    }
)
DOCUMENTATION_EXACT_PATHS = frozenset(
    {
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "artifacts/README.md",
        "mkdocs.yml",
        "mkdocs.user.yml",
        ".github/workflows/docs-pages.yml",
        "scripts/dev/build_docs_portal.py",
        "tests/unit/scripts/test_build_docs_portal.py",
    }
)
DOCUMENTATION_PREFIXES = ("docs/", "user_docs/", "artifacts/docs-site/")
UI_VISUAL_PREFIXES = (
    "XBrainLab/ui/",
    "XBrainLab/resources/icons/",
    "tests/baselines/ui/",
)
UI_VISUAL_EXACT_PATHS = frozenset(
    {
        "XBrainLab/config.py",
        "scripts/validation/capture_ui_baseline.py",
        "scripts/validation/capture_ui_polish_surfaces.py",
        "scripts/validation/app_polish_capture_contract.py",
        "scripts/dev/evidence_io.py",
        "scripts/validation/capture_artifacts.py",
        "scripts/validation/capture_manifest.py",
        "scripts/validation/capture_config.py",
        "scripts/validation/training_evidence_fixture.py",
        "scripts/validation/run_native_platform_product_smoke.py",
        "scripts/validation/human_like_walkthrough/readiness.py",
        "scripts/validation/run_app_polish_ui_dpi_gate.py",
        "scripts/validation/ui_navigation.py",
        "scripts/dev/update_quality_dashboard.py",
        ".github/workflows/ci.yml",
    }
)


def classify_changed_paths(paths: Iterable[str]) -> ChangeScope:
    """Unknown paths require product CI. An empty diff also runs visual CI."""
    product = guidance = visual = False
    seen = False
    for path in paths:
        seen = True
        if path in GUIDANCE_EXACT_PATHS or path.startswith(".agents/"):
            guidance = True
        elif path not in DOCUMENTATION_EXACT_PATHS and not path.startswith(
            DOCUMENTATION_PREFIXES
        ):
            product = True
        if path in UI_VISUAL_EXACT_PATHS or path.startswith(UI_VISUAL_PREFIXES):
            visual = True
    if not seen:
        return ChangeScope(product=True, ui_visual=True, agent_guidance=False)
    return ChangeScope(
        product=product, ui_visual=visual, agent_guidance=guidance and not product
    )


def main() -> int:
    """Write GitHub Actions output fields for newline-delimited stdin paths."""
    scope = classify_changed_paths(
        path for path in sys.stdin.read().splitlines() if path
    )
    print(f"product={str(scope.product).lower()}")
    print(f"ui_visual={str(scope.ui_visual).lower()}")
    print(f"agent_guidance={str(scope.agent_guidance).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
