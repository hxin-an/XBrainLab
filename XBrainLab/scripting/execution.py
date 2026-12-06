"""Build an independent session by running trusted local Python source."""

from __future__ import annotations

import sys
from contextlib import ExitStack
from pathlib import Path
from types import FunctionType, ModuleType
from uuid import uuid4

from XBrainLab.session import Session, _script_sessions


class ScriptExecutionError(RuntimeError):
    """A script failure with an editor location when the source supplies one."""

    def __init__(self, message: str, filename: str, lineno: int | None = None):
        self.detail = message
        self.lineno = lineno
        location = f"{filename}:{lineno}" if lineno is not None else filename
        super().__init__(f"{location}: {message}")


def build_script_session(source: str, filename: str | Path | None = None) -> Session:
    """Run a trusted draft synchronously and return its staged Session.

    The desktop schedules this function on a worker. The caller closes the Session
    once it has applied or discarded the staged data.
    """
    label = str(filename) if filename is not None else "<current study>"
    try:
        return _run_builder(source, label, filename is not None)
    except ScriptExecutionError:
        raise
    except BaseException as error:
        # Worker frameworks generally catch Exception only. Preserve the worker
        # and its UI owner when a script calls sys.exit() or raises KeyboardInterrupt.
        lineno = None
        frame = error.__traceback__
        while frame is not None:
            if frame.tb_frame.f_code.co_filename == label:
                lineno = frame.tb_lineno
            frame = frame.tb_next
        if isinstance(error, SyntaxError) and error.filename == label:
            lineno = error.lineno
            detail = error.msg
        else:
            try:
                detail = str(error)
            except BaseException:
                detail = ""
        message = f"{type(error).__name__}: {detail}".rstrip(": ")
        raise ScriptExecutionError(message, label, lineno) from None


def _run_builder(source: str, label: str, local_file: bool) -> Session:
    # Register a temporary module so normal helpers (including @dataclass)
    # can resolve their defining module without changing sys.path or sys.argv.
    code = compile(source, label, "exec", dont_inherit=True)
    name = f"_xbrainlab_script_{uuid4().hex}"
    module = ModuleType(name)
    if local_file:
        module.__file__ = label
    owned: list[Session] = []
    staged = None
    context = _script_sessions.set(owned)
    sys.modules[name] = module
    try:
        exec(code, module.__dict__)  # noqa: S102 - explicit trusted local Python Run
        builder = module.__dict__.get("build_session")
        if not callable(builder):
            raise ScriptExecutionError("Define a callable build_session().", label)
        result = builder()
        staged = next((session for session in owned if session is result), None)
        if staged is None:
            line = (
                builder.__code__.co_firstlineno
                if isinstance(builder, FunctionType)
                else None
            )
            raise ScriptExecutionError(
                "Return a Session created by this script run from build_session().",
                label,
                line,
            )
        return staged
    finally:
        _script_sessions.reset(context)
        sys.modules.pop(name, None)
        try:
            with ExitStack() as cleanup:
                for session in owned:
                    if session is not staged:
                        cleanup.callback(session.close)
        except BaseException:
            if staged is not None:
                staged.close()
            raise
