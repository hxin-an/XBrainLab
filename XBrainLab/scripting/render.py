"""Format reviewed session steps as standalone, executable Python."""

from __future__ import annotations

import json
import math
import os
from pprint import pformat
from textwrap import indent
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from XBrainLab.backend.application.data_interpretation_candidate import (
        InterpretationCandidate,
    )


def render_session(
    steps: list[str], assignment: str = "", import_details: str = ""
) -> str:
    workflow = indent(
        "\n".join(["session = Session()", *steps, "return session"]), "    "
    )
    preamble = "from XBrainLab import Session"
    if assignment:
        preamble += f"\n\n{assignment}"
    return (
        f"{preamble}\n\n\ndef build_session():\n{workflow}\n\n\n"
        f"{import_details}"
        'if __name__ == "__main__":\n'
        "    build_session().show_ui()\n"
    )


EMPTY_SESSION_SCRIPT = render_session([])


def _file_list_literal(paths: list[str]) -> str:
    if len(paths) < 3:
        return pformat(paths)
    return "[\n" + "".join(f"    {path!r},\n" for path in paths) + "]"


def render_import_call(
    candidate: InterpretationCandidate,
    source_kind: str,
    source_hint: str,
    confirmed: bool,
) -> tuple[str, str]:
    single_file = source_kind == "file" and candidate.selected_eeg_files == [
        candidate.source_path
    ]
    choices = dict(candidate.choices)
    if single_file:
        choices.pop("selected_eeg_files", None)
    else:
        choices["selected_eeg_files"] = candidate.selected_eeg_files
    # Only plain review inputs may appear as Python literals in executable output.
    choices = json.loads(json.dumps(choices, allow_nan=False))

    arguments = ["EEG_SOURCE"]
    if source_hint != "auto" and not (single_file and source_hint == "file"):
        arguments.append(f"source_hint={source_hint!r}")
    if candidate.label_sources:
        arguments.append(f"label_sources={_file_list_literal(candidate.label_sources)}")
    simple_import = (
        single_file
        and not candidate.label_sources
        and choices.keys() <= {"skip_labels"}
    )
    if choices:
        if simple_import:
            arguments.append(f"choices={choices!r}")
        else:
            fields = []
            for key, value in choices.items():
                if (
                    key == "label_carrier_choices"
                    and isinstance(value, dict)
                    and len(value) >= 3
                ):
                    entries = [
                        f"{path!r}: {pformat(settings, sort_dicts=False, width=72)},"
                        for path, settings in value.items()
                    ]
                    literal = "{\n" + indent("\n".join(entries), "    ") + "\n}"
                elif (
                    key
                    in (
                        "selected_eeg_files",
                        "eeg_files",
                        "label_sources",
                        "required_label_carriers",
                        "excluded_label_carriers",
                    )
                    and isinstance(value, list)
                    and all(isinstance(item, str) for item in value)
                ):
                    literal = _file_list_literal(value)
                else:
                    literal = pformat(value, sort_dicts=False, width=72)
                fields.append(f"{key!r}: {literal},")
            arguments.append("choices={\n" + indent("\n".join(fields), "    ") + "\n}")
    if confirmed:
        arguments.append("confirmed=True")

    import_details = ""
    if simple_import:
        step = f"session.import_data({', '.join(arguments)})"
    else:
        step = "load_reviewed_recordings(session)"
        import_arguments = indent(",\n".join(arguments), "        ")
        import_details = (
            "def load_reviewed_recordings(session):\n"
            f"    session.import_data(\n{import_arguments},\n    )\n\n\n"
        )
    return step, import_details


def source_assignment(name: str, path: str) -> str:
    """Keep a long source filename visible without changing the path literal."""
    assignment = f"{name} = {path!r}"
    directory, separator, filename = path.rpartition(os.sep)
    if len(assignment) <= 79 or not (separator and filename):
        return assignment
    return f"{name} = (\n    {directory + separator!r}\n    {filename!r}\n)"


def _validate_script_literal(value: Any) -> None:
    """Reject objects with custom repr and preserve native tuple and key types."""
    kind = type(value)
    if value is None or kind in {str, int, bool}:
        return
    if kind is float and math.isfinite(value):
        return
    if kind in {tuple, list}:
        for item in value:
            _validate_script_literal(item)
        return
    if kind is dict:
        for key, item in value.items():
            _validate_script_literal(key)
            _validate_script_literal(item)
        return
    raise ValueError("A setting is not a finite Python literal.")


def session_call(method: str, arguments: dict[str, Any]) -> str:
    _validate_script_literal(arguments)
    fields = [f"{key}={value!r}" for key, value in arguments.items()]
    compact = f"session.{method}({', '.join(fields)})"
    if len(compact) <= 78:
        return compact
    return f"session.{method}(\n" + "".join(f"    {field},\n" for field in fields) + ")"
