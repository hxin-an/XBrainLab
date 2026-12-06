"""Exercise trusted script execution using real Sessions and runtime ownership."""

import sys
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType

import pytest

from XBrainLab import Session
from XBrainLab.backend.application.runtime import get_initialized_application_service
from XBrainLab.scripting.execution import ScriptExecutionError, build_script_session


def test_builder_runs_helpers_in_fresh_module_and_returns_only_owned_session(tmp_path):
    filename = tmp_path / "my analysis.py"
    source = """from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from XBrainLab import Session
from XBrainLab.backend.application.runtime import get_application_service

@dataclass
class Options:
    path: Path

def new_session():
    session = Session()
    get_application_service(session.study)
    return session

def build_session():
    unused = new_session()
    result = new_session()
    result.unused = unused
    result.options = Options(Path(__file__))
    return result

if __name__ == "__main__":
    raise SystemExit("CLI only")
"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        built = pool.submit(build_script_session, source, filename).result(timeout=20)
    try:
        assert built.options.path == filename
        assert built.options.__class__.__module__ not in sys.modules
        assert get_initialized_application_service(built.study) is not None
        assert get_initialized_application_service(built.unused.study) is None
    finally:
        built.close()
    assert get_initialized_application_service(built.study) is None


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("raise SystemExit(17)", "SystemExit"),
        ("staged.show_ui()", "main Python thread"),
        ("return existing", "created"),
        ("raise ValueError('bad band')", "bad band"),
    ],
)
def test_failed_worker_reports_script_line_and_releases_only_its_sessions(
    monkeypatch, statement, message
):
    observer = ModuleType("script_test_observer")
    observer.sessions = []
    observer.existing = Session()
    monkeypatch.setitem(sys.modules, observer.__name__, observer)
    source = f"""from XBrainLab import Session
from XBrainLab.backend.application.runtime import get_application_service
from script_test_observer import existing, sessions
def build_session():
    staged = Session()
    sessions.append(get_application_service(staged.study))
    {statement}
"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(build_script_session, source, "analysis.py")
        with pytest.raises(ScriptExecutionError, match=message) as caught:
            future.result(timeout=20)
    assert observer.sessions[0].is_closed
    if statement.startswith("return"):
        assert caught.value.lineno in {4, 7}
    else:
        assert caught.value.lineno == 7
    assert "analysis.py" in str(caught.value)


def test_syntax_error_uses_draft_line_number():
    with pytest.raises(ScriptExecutionError) as caught:
        build_script_session("# draft\ndef build_session(:\n")
    assert caught.value.lineno == 2
    assert "SyntaxError" in str(caught.value)
