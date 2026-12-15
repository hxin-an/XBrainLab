import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_ci_routes_ui_changes_to_default_and_windows_dpi_gates():
    jobs = yaml.safe_load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )["jobs"]
    assert (
        jobs["changes"]["outputs"]["ui_visual"]
        == "${{ steps.scope.outputs.ui_visual }}"
    )
    scope = next(step for step in jobs["changes"]["steps"] if step.get("id") == "scope")
    assert 'python scripts/dev/ci_change_scope.py >> "$GITHUB_OUTPUT"' in scope["run"]
    for job_name, platform, runner in (
        ("ui-default-visual", "ubuntu", "capture_ui_baseline.py"),
        ("ui-windows-dpi", "windows", "run_app_polish_ui_dpi_gate.py"),
    ):
        job = jobs[job_name]
        assert "changes" in job["needs"]
        assert job["if"] == "needs.changes.outputs.ui_visual == 'true'"
        assert job["runs-on"].startswith(platform)
        script = f"scripts/validation/{runner}"
        commands = [
            shlex.split(step["run"].replace("\\\n", " "), comments=True)
            for step in job["steps"]
            if script in step.get("run", "")
        ]
        assert len(commands) == 1
        command = commands[0]
        assert command[:5] == ["poetry", "run", "--", "python", script]
        if job_name == "ui-windows-dpi":
            assert [
                command[i + 1] for i, arg in enumerate(command) if arg == "--scale"
            ] == ["1.0", "1.25", "1.5"]


def test_ci_routes_agent_guidance_to_a_focused_contract_job() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(workflow)["jobs"]

    assert "agent_guidance: ${{ steps.scope.outputs.agent_guidance }}" in workflow
    assert "python scripts/dev/ci_change_scope.py" in workflow
    assert jobs["agent-guidance"]["needs"] == "changes"
    assert jobs["agent-guidance"]["if"] == (
        "needs.changes.outputs.agent_guidance == 'true'"
    )
    guidance_job = str(jobs["agent-guidance"])
    assert "tests/unit/test_agent_guidance_contract.py" not in guidance_job
    assert "tests/unit/scripts/test_audit_agent_guidance.py" in guidance_job
    assert "--confcutdir=tests/unit/scripts" in guidance_job
    assert jobs["docs-only"]["if"] == (
        "needs.changes.outputs.product != 'true' && "
        "needs.changes.outputs.agent_guidance != 'true'"
    )
    for job_name in ("lint", "linux-shard", "platform-test", "public-dataset-gate"):
        assert jobs[job_name]["if"] == "needs.changes.outputs.product == 'true'"
