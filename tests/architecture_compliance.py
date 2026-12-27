"""Check product source boundaries without importing Qt, MNE, or the model stack."""

from __future__ import annotations

import ast
import sys
import tomllib
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

APPLICATION = "XBrainLab.backend.application"
RUNTIME = f"{APPLICATION}.runtime"
STUDY = "XBrainLab.backend.study"
DIAGNOSTIC_TEXT = "XBrainLab.backend.utils.diagnostic_text"
DESKTOP_DEPENDENCIES = ("XBrainLab.ui", "XBrainLab.llm", "PyQt6", "PySide6")
LABEL_READER = "XBrainLab.backend.load_data.label_resource_reader"
REMOTE_RUNTIME_TOKENS = {
    "APIBackend",
    "GeminiBackend",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "XBRAINLAB_SHOW_LEGACY_REMOTE_LLM",
}
PANELS_AND_DIALOGS = ("XBrainLab.ui.panels", "XBrainLab.ui.dialogs")
LIVE_PAYLOAD_FIELDS = {"local_payload", "local_result_payload", "include_objects"}


def _under(module: str, *roots: str) -> bool:
    return any(module == root or module.startswith(root + ".") for root in roots)


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _literal(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _imports(node: ast.AST, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = resolve_name("." * node.level + (node.module or ""), package)
        return [f"{module}.{alias.name}" for alias in node.names]
    if (
        isinstance(node, ast.Call)
        and _name(node.func)
        in {
            "import_module",
            "__import__",
        }
        and node.args
        and (module := _literal(node.args[0]))
    ):
        return [resolve_name(module, package)]
    return []


def _bypasses_application_port(module: str, name: str) -> bool:
    if name not in {
        "get_application_service",
        "get_initialized_application_service",
        "ApplicationService",
    }:
        return False
    if name == "get_application_service" and module in {
        "XBrainLab.llm.tools.application_surface",
        "XBrainLab.llm.agent.tool_execution_coordinator",
    }:
        return False
    return _under(module, *PANELS_AND_DIALOGS, "XBrainLab.llm")


def _import_violation(
    module: str, dependency: str, *, at_startup: bool = False
) -> str | None:
    if _under(dependency, "tests", "pytest", "unittest.mock"):
        return "product runtime imports test code"
    if _under(dependency, "openai", "google.genai"):
        return "product Assistant requires a local model"
    if _under(dependency, *DESKTOP_DEPENDENCIES) and (
        at_startup or _under(module, "XBrainLab.backend", "XBrainLab.scripting")
    ):
        return "headless code imports a desktop or Assistant dependency"
    if _under(dependency, "XBrainLab.backend.facade", "XBrainLab.backend.controller"):
        return "workflow access must go through application commands and queries"
    if module == STUDY and _under(
        dependency, RUNTIME, f"{APPLICATION}.get_application_service"
    ):
        return "Study cannot depend on its service lifecycle owner"
    if _under(module, "XBrainLab.ui", "XBrainLab.llm") and _under(
        dependency,
        "XBrainLab.backend.load_data.label_loader",
        f"{APPLICATION}.label_resource_admission",
        LABEL_READER,
        f"{APPLICATION}.saliency_coverage",
    ):
        return "clients cannot own label materialization or saliency projection"
    name = dependency.rsplit(".", 1)[-1]
    if _bypasses_application_port(module, name):
        return "use the injected application port"
    if (
        _under(
            module,
            "XBrainLab.ui.panels.evaluation",
            "XBrainLab.ui.panels.visualization",
        )
        and dependency.startswith("XBrainLab.backend.")
        and name
        in {"Trainer", "TrainingPlanHolder", "Dataset", "EvalRecord", "TrainRecord"}
    ):
        return "panels must render detached application publications"
    if _under(
        dependency, "XBrainLab.backend.saliency.artifact_integrity"
    ) and module not in {
        "XBrainLab.backend.saliency.attribution",
        "XBrainLab.backend.training.record.eval",
    }:
        return "only saliency persistence verifies artifact manifests"
    if (
        dependency == "XBrainLab.backend.load_data.label_loader.load_label_file"
        and module != LABEL_READER
    ):
        return "external labels must use the admitted reader"
    return None


def _attribute_access(node: ast.AST, call: str) -> tuple[str, str]:
    """Treat study.field and getattr(study, "field") as the same access."""
    if isinstance(node, ast.Attribute):
        return _name(node.value), node.attr
    if (
        isinstance(node, ast.Call)
        and call in {"getattr", "setattr", "delattr", "hasattr"}
        and len(node.args) >= 2
    ):
        return _name(node.args[0]), _literal(node.args[1])
    return "", ""


def _access_violation(module: str, node: ast.AST) -> str | None:
    """Check direct use of stable APIs. Runtime tests cover returned data and lifecycle."""
    call = _name(node.func) if isinstance(node, ast.Call) else ""
    receiver, field = _attribute_access(node, call)
    if module != RUNTIME:
        if call == "ApplicationService":
            return "construct the shared service through its runtime owner"
        if field == "_application_service":
            return "only the runtime owner may access the service cache"
    if _under(
        module,
        "XBrainLab.ui.panels.dataset",
        "XBrainLab.ui.dialogs.dataset",
        f"{APPLICATION}.data_interpretation_apply",
    ) and call in {"open", "read_text", "read_bytes"}:
        return "data import preview and apply must read files through the admitted backend reader"
    if call == "load_label_file" and module != LABEL_READER:
        return "external labels must use the admitted reader"
    if _under(
        module, APPLICATION, "XBrainLab.ui", "XBrainLab.llm", "XBrainLab.session"
    ):
        if field == "get_controller" or call == "get_controller":
            return "workflow access must go through application commands and queries"
        if (
            field in LIVE_PAYLOAD_FIELDS
            or _literal(node) in LIVE_PAYLOAD_FIELDS
            or (isinstance(node, ast.keyword) and node.arg in LIVE_PAYLOAD_FIELDS)
        ):
            return "queries and results must publish detached data"
    if not _under(
        module,
        "XBrainLab.ui",
        "XBrainLab.llm",
        "XBrainLab.session",
        "XBrainLab.scripting",
    ):
        return None
    return _client_access_violation(module, node, receiver, field, call)


def _client_access_violation(
    module: str, node: ast.AST, receiver: str, field: str, call: str
) -> str | None:
    if (
        receiver.lstrip("_") == "study"
        and field  # Clients pass the Study handle without dereferencing it.
        and (
            module != "XBrainLab.ui.application_capabilities"
            or field != "training_state_service"
        )
    ):
        return f"access {field} through a command or publication"
    if _under(module, "XBrainLab.ui") and (
        (receiver == "worker" and field in {"engine", "generation_thread"})
        or (receiver == "agent_controller" and field == "worker")
        or field == "_rag_lifecycle"
    ):
        return "use the Assistant runtime snapshot"
    if _bypasses_application_port(module, field or call):
        return "use the injected application port"
    if _under(module, *PANELS_AND_DIALOGS):
        if receiver in {
            "controller",
            "training_controller",
            "dataset_controller",
            "preprocess_controller",
            "visualization_controller",
        }:
            return "product panels and dialogs must use application ports"
        if (
            isinstance(node, ast.Attribute)
            and field == "execute"
            and receiver.strip("_")
            in {"service", "application_service", "backend_facade"}
        ):
            return "use the injected application port"
        if field in {
            "get_trainers",
            "get_plans",
            "get_eval_record",
            "get_dataset",
            "get_trainer",
            "get_datasets",
            "get_epoch_data",
            "get_training_plan_holders",
            "get_dataset_generator",
        }:
            return "use the detached application query"
    return None


def _startup_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Walk code evaluated on import, including class bodies and function defaults."""
    yield node
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        children = [*node.decorator_list, node.args]
    elif isinstance(node, ast.If) and _name(node.test) == "TYPE_CHECKING":
        children = node.orelse
    else:
        children = ast.iter_child_nodes(node)
    for child in children:
        yield from _startup_nodes(child)


def _check_file(root: Path, path: Path) -> list[str]:
    relative = path.relative_to(root)
    module = ".".join(relative.with_suffix("").parts)
    package = ".".join(relative.parent.parts)
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(relative))
    except SyntaxError as exc:
        return [f"{relative.as_posix()}:{exc.lineno} {exc.msg}"]

    # Only the redaction regex may name this key. Scan the rest of the same
    # module too, including any actual environment lookup.
    runtime_source = source
    if module == DIAGNOSTIC_TEXT:
        runtime_source = source.replace("|OPENAI_API_KEY)", ")", 1)
    violations = [
        f"{relative.as_posix()} contains local-only runtime violation {token}"
        for token in sorted(REMOTE_RUNTIME_TOKENS)
        if token in runtime_source
    ]
    # Study declares empty storage. Only the runtime may populate or inspect it.
    declarations = {
        node.target
        for node in (ast.walk(tree) if module == STUDY else ())
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Attribute)
        and _name(node.target.value) == "self"
        and node.target.attr == "_application_service"
        and isinstance(node.value, ast.Constant)
        and node.value.value is None
    }
    startup_nodes = (
        set(_startup_nodes(tree)) if module == "XBrainLab.session" else set()
    )
    for node in ast.walk(tree):
        if not isinstance(node, (ast.stmt, ast.expr, ast.keyword)):
            continue
        location = f"{relative.as_posix()}:{node.lineno}"
        try:
            dependencies = _imports(node, package)
        except ImportError as exc:
            violations.append(f"{location} {exc}")
            continue
        for dependency in dependencies:
            reason = _import_violation(
                module, dependency, at_startup=node in startup_nodes
            )
            if reason:
                violations.append(f"{location} {dependency}: {reason}")
        if node not in declarations and (reason := _access_violation(module, node)):
            violations.append(f"{location} {reason}")
    return violations


def check_architecture(root: Path) -> int:
    pyproject = root / "pyproject.toml"
    product = root / "XBrainLab"
    for required in (
        pyproject,
        product / "backend" / "study.py",
        product / "ui" / "main_window.py",
    ):
        if not required.is_file():
            print(f"Missing architecture gate input: {required}")
            return 1
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    violations = [
        f"pyproject.toml: remote SDK {dependency} in default dependencies"
        for dependency in dependencies
        if canonicalize_name(Requirement(dependency).name) in {"openai", "google-genai"}
    ]
    for path in sorted(product.rglob("*.py")):
        violations.extend(_check_file(root, path))
    if violations:
        print("\n".join(violations))
        return 1
    print("Architecture compliant!")
    return 0


if __name__ == "__main__":
    sys.exit(check_architecture(Path.cwd()))
