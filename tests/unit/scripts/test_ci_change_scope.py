from __future__ import annotations

from io import StringIO

import pytest

from scripts.dev.ci_change_scope import ChangeScope, classify_changed_paths, main

PRODUCT = ChangeScope(product=True, ui_visual=False, agent_guidance=False)
VISUAL = ChangeScope(product=True, ui_visual=True, agent_guidance=False)
GUIDANCE = ChangeScope(product=False, ui_visual=False, agent_guidance=True)
DOCS = ChangeScope(product=False, ui_visual=False, agent_guidance=False)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (
            (
                ".agents/README.md",
                ".codex/config.toml",
                "docs/planning/now.md",
                "scripts/dev/audit_agent_guidance.py",
                "tests/unit/scripts/test_audit_agent_guidance.py",
            ),
            GUIDANCE,
        ),
        (
            (
                ".agents/README.md",
                "docs/validation/README.md",
                "docs/decisions/README.md",
            ),
            GUIDANCE,
        ),
        (("tests/unit/test_agent_guidance_contract.py",), PRODUCT),
        (("docs/planning/now.md",), DOCS),
        ((".github/workflows/docs-pages.yml",), DOCS),
        ((), VISUAL),
    ],
)
def test_change_scope(paths, expected):
    assert classify_changed_paths(paths) == expected


def test_general_scripts_tests_and_unknown_paths_fail_closed_to_product_ci() -> None:
    for path in (
        "scripts/dev/run_tests.py",
        "tests/unit/scripts/test_ci_change_scope_extra.py",
        "run.py",
    ):
        assert classify_changed_paths((path,)).product is True


def test_mixed_guidance_and_product_paths_run_product_ci() -> None:
    for product_path in (
        "XBrainLab/backend/application_service.py",
        "tests/unit/test_architecture.py",
        "scripts/dev/ci_change_scope.py",
        "unknown.file",
    ):
        scope = classify_changed_paths(
            (".agents/README.md", "docs/validation/README.md", product_path)
        )

        assert scope.product is True
        assert scope.agent_guidance is False


def test_visual_inputs_individually_select_visual_regression() -> None:
    for path in (
        "XBrainLab/ui/main_window.py",
        "XBrainLab/resources/icons/settings.svg",
        "XBrainLab/config.py",
        "scripts/dev/evidence_io.py",
        "scripts/validation/capture_artifacts.py",
        "scripts/validation/capture_manifest.py",
        "scripts/validation/capture_config.py",
        "scripts/validation/training_evidence_fixture.py",
        "scripts/validation/run_native_platform_product_smoke.py",
        "scripts/validation/human_like_walkthrough/readiness.py",
        "scripts/validation/ui_navigation.py",
    ):
        assert classify_changed_paths((path,)) == VISUAL


def test_cli_emits_github_output_for_empty_stdin(monkeypatch, capsys) -> None:
    monkeypatch.setattr("sys.stdin", StringIO(""))

    assert main() == 0
    assert capsys.readouterr().out.splitlines() == [
        "product=true",
        "ui_visual=true",
        "agent_guidance=false",
    ]
