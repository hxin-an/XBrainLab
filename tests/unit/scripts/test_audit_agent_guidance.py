from __future__ import annotations

from pathlib import Path

import pytest

from scripts.dev.audit_agent_guidance import (
    AGENTS_MAX_BYTES,
    RETIRED_EVAL_FILES,
    audit_cleanup,
    audit_guidance,
    build_parser,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_cleanup_command_refuses_missing_plan(tmp_path: Path, capsys) -> None:
    assert main(["check", "--root", str(tmp_path), "--cleanup"]) == 1
    assert "Cannot establish cleanup scope" in capsys.readouterr().out


@pytest.fixture
def reviewed_plan() -> str:
    rows = [
        f"| {key} | 0 | AGENTS.md:1 核對第{key}項的故障輸入 | 通過 reviewer |"
        for key in (*range(1, 8), "全局")
    ]
    return "\n".join(
        [
            "## 清理結案核對",
            "目前為 **已核對**",
            "| 工作包 | 未決數 | 證據 | 非作者覆核 |",
            "| --- | ---: | --- | --- |",
            *rows,
            "覆核版本 " + "a" * 40,
            "## 七個工作包",
        ]
    )


def test_review_is_bound_to_source_and_scope(reviewed_plan: str) -> None:
    """Check record structure only. Reviewers must still challenge the findings."""
    tracked = {"AGENTS.md"}
    assert audit_cleanup(REPO_ROOT, reviewed_plan, "a" * 40, tracked) == []
    assert audit_cleanup(REPO_ROOT, reviewed_plan, "a" * 40, set())
    assert audit_cleanup(REPO_ROOT, reviewed_plan, "b" * 40, tracked)
    assert audit_cleanup(REPO_ROOT, "24 checks passed", "a" * 40, tracked)


@pytest.mark.parametrize(
    ("original", "broken"),
    [
        ("| 2 | 0", "| 2 | ?"),
        ("| 4 | 0", "| 4 | 2"),
        ("| 7 |", "| 6 |"),
        ("| 全局 |", "全局"),
        ("通過 reviewer", "退回"),
        ("通過 reviewer", "通過"),
        ("AGENTS.md:1", "CI PASS"),
        ("AGENTS.md:1", "absent.py:1"),
        ("AGENTS.md:1", "AGENTS.md:999999"),
        ("AGENTS.md:1", "../AGENTS.md:1"),
        ("覆核版本 ", "覆核版本 待核\n覆核版本 "),
        ("已核對", "checkpoint"),
    ],
)
def test_incomplete_cleanup_cannot_be_delivered(
    reviewed_plan: str, original: str, broken: str
) -> None:
    assert audit_cleanup(
        REPO_ROOT, reviewed_plan.replace(original, broken, 1), "a" * 40, {"AGENTS.md"}
    )


def test_current_repository_guidance_passes_the_public_audit() -> None:
    """Keep one real-tree check alongside the isolated audit failure cases."""
    assert audit_guidance(REPO_ROOT) == []


def test_workflow_detects_missing_linked_skill(tmp_path: Path) -> None:
    workflow = tmp_path / ".agents/workflows/review.md"
    skill = tmp_path / ".agents/skills/reviewer/SKILL.md"
    workflow.parent.mkdir(parents=True)
    skill.parent.mkdir(parents=True)
    workflow.write_text(
        "[review](../skills/reviewer/SKILL.md#criteria) "
        "[section](#review) [external](https://example.org/doc.md)",
        encoding="utf-8",
    )
    skill.write_text("---\nname: reviewer\ndescription: Review\n---\n# Criteria\n")

    assert not any("review.md" in error for error in audit_guidance(tmp_path))
    skill.unlink()
    assert any(
        "review.md" in error and "../skills/reviewer/SKILL.md" in error
        for error in audit_guidance(tmp_path)
    )


@pytest.mark.parametrize(
    "agents", ["", "[agents]\n", "[agents]\nmax_concurrent_threads_per_session = 3\n"]
)
def test_dispatch_allows_session_reasoning_and_parent_worker_inheritance(
    tmp_path, agents
):
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text(
        'model = "gpt-6-astra"\n' + agents,
        encoding="utf-8",
    )

    assert not any("config.toml" in error for error in audit_guidance(tmp_path))


def test_dispatch_rejects_repo_defaults_that_override_session_or_parent(tmp_path):
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text(
        'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n'
        "[agents]\n"
        'default_subagent_model = "gpt-6-astra"\n'
        'default_subagent_reasoning_effort = "medium"\n',
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)
    for key in (
        "model_reasoning_effort",
        "default_subagent_model",
        "default_subagent_reasoning_effort",
    ):
        assert any(key in error and "inherit" in error for error in errors)


def test_public_audit_rejects_invalid_model_dispatch_settings(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text(
        """\
model = "gpt-5.6-sol"
model_reasoning_effort = "medium"
service_tier = "fast"

[agents]
default_subagent_model = "gpt-5.6-terra"
default_subagent_reasoning_effort = "medium"
""",
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)

    assert ".codex/config.toml must set model='gpt-6-astra'" in errors
    assert (
        ".codex/config.toml must not persist service_tier; Fast is foreground-only"
        in errors
    )


def test_public_audit_rejects_malformed_agents_table(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text(
        """\
model = "gpt-6-astra"
agents = 3
""",
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)

    assert ".codex/config.toml agents must be a table when present" in errors


def test_agents_size_contract_has_no_minimum(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("short\n", encoding="utf-8")

    errors = audit_guidance(tmp_path)

    assert not any("minimum" in error or "expected range" in error for error in errors)
    assert not any("AGENTS.md is" in error and "bytes" in error for error in errors)


def test_agents_size_contract_rejects_only_oversized_content(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text(
        "x" * (AGENTS_MAX_BYTES + 1),
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)

    assert any("AGENTS.md is" in error and "maximum" in error for error in errors)


def test_static_audit_rejects_unbounded_milestone_language(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text(
        "Milestone 是最低門檻。\n",
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)

    assert any("unbounded delivery token" in error for error in errors)


def test_skill_inventory_accepts_optional_metadata_and_neutral_description(
    tmp_path: Path,
) -> None:
    skill = tmp_path / ".agents" / "skills" / "new-reviewer" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\n"
        "name: new-reviewer\n"
        'description: "Bounded review of one production concern."\n'
        "license: Apache-2.0\n"
        'allowed-tools: "Read, Grep"\n'
        "metadata:\n"
        "  display_name: New Reviewer\n"
        "---\n\n"
        "# New Reviewer\n",
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)

    assert not any(str(skill) in error for error in errors)


@pytest.mark.parametrize(
    ("frontmatter", "expected_error"),
    [
        ('description: ""\n', "description must be a non-empty string"),
        ("unknown_metadata: true\n", "unsupported frontmatter keys"),
        ("description: [\n", "invalid YAML frontmatter"),
    ],
)
def test_skill_frontmatter_rejects_invalid_required_or_optional_metadata(
    tmp_path: Path,
    frontmatter: str,
    expected_error: str,
) -> None:
    skill = tmp_path / ".agents" / "skills" / "new-reviewer" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        f"---\nname: new-reviewer\n{frontmatter}---\n",
        encoding="utf-8",
    )

    errors = audit_guidance(tmp_path)

    assert any(expected_error in error and str(skill) in error for error in errors)


def test_empty_skill_inventory_is_reported(tmp_path):
    (tmp_path / ".agents" / "skills").mkdir(parents=True)
    assert "no SKILL.md found in .agents/skills" in audit_guidance(tmp_path)


def test_retired_external_eval_corpus_is_rejected(tmp_path: Path) -> None:
    eval_root = tmp_path / ".agents" / "evals"
    eval_root.mkdir(parents=True)
    retired = RETIRED_EVAL_FILES[0]
    (eval_root / retired).write_text("cases: []\n", encoding="utf-8")

    errors = audit_guidance(tmp_path)

    assert any(f"retired external eval remains: {retired}" in error for error in errors)


@pytest.mark.parametrize("command", ["ab", "score-human"])
def test_parser_exposes_only_static_check(command: str) -> None:
    parser = build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args([command])
