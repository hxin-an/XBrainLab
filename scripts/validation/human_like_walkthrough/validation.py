"""Assistant and GUI-with-Agent walkthrough contract validation."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from scripts.validation.human_like_walkthrough.contract import (
    ASSISTANT_CONFIRMED_TERMINAL_MESSAGE,
    ASSISTANT_CONVERSATION_SCREENSHOTS,
    ASSISTANT_NARROW_DOCK_WIDTH,
    ASSISTANT_PHASE_SCREENSHOTS,
    ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS,
    ASSISTANT_STANDARD_DOCK_WIDTH,
    ASSISTANT_STOPPED_MESSAGE,
    MIN_CHAT_COMPOSER_CLEARANCE_PX,
    build_artifact_contract,
)
from XBrainLab.llm.core.model_catalog import PRIMARY_LOCAL_MODEL_ID

_Row = dict[str, Any]


class _AssistantPhases:
    """Preserve duplicates and capture order for the per-phase reviews."""

    def __init__(self, phases: list[_Row]) -> None:
        self.ordered: list[tuple[str, _Row]] = []
        self.by_name: dict[str, list[_Row]] = {}
        for phase in phases:
            name = phase.get("phase")
            if isinstance(name, str) and name.startswith("assistant_"):
                self.ordered.append((name, _record(phase, "notes")))
                self.by_name.setdefault(name, []).append(phase)


_Phases = list[_Row] | _AssistantPhases


def _index(phases: _Phases) -> _AssistantPhases:
    return phases if isinstance(phases, _AssistantPhases) else _AssistantPhases(phases)


def build_assistant_contract_reviews(phases: list[_Row]) -> dict[str, _Row]:
    """Build every assistant-specific review from one phase collection."""
    index = _AssistantPhases(phases)
    return {
        "assistant_stage_copy_review": build_assistant_stage_copy_review(index),
        **{key: check(index) for key, check in _ASSISTANT_CHECKS.items()},
    }


def assistant_contract_findings(reviews: dict[str, _Row]) -> list[str]:
    """Flatten findings from the required assistant behavior contracts."""
    return [
        str(item)
        for key in _ASSISTANT_CHECKS
        for item in reviews[key].get("findings", [])
    ]


def validate_assistant_artifact_contract(
    payload: dict[str, Any],
    *,
    forbidden_visible_text: Callable[[list[str]], list[str]],
) -> tuple[bool, str]:
    """Verify the declared Assistant capture contract and user-facing transcript."""
    expected_contract = build_artifact_contract()
    contract = payload.get("artifact_contract", {})
    if not isinstance(contract, dict):
        return False, "walkthrough artifact contract is missing"
    if contract.get("version") != expected_contract["version"]:
        return False, "walkthrough JSON uses a stale evidence contract version"
    if any(
        contract.get(key) != value
        for key, value in expected_contract.items()
        if key.startswith("assistant_")
    ):
        return False, "walkthrough assistant evidence bypasses the product contract"

    transcript_text = [
        str(item.get("text") or "")
        for item in payload.get("user_facing_message_transcript", [])
        if isinstance(item, dict)
    ]
    visible_internal = forbidden_visible_text(transcript_text)
    if visible_internal:
        return False, f"assistant artifact exposes internal text: {visible_internal}"
    return True, ""


def _record(row: _Row, key: str) -> _Row:
    """Treat a missing or malformed nested observation as absent evidence."""
    value = row.get(key)
    return value if isinstance(value, dict) else {}


def _observation(phase: _Row, key: str) -> _Row:
    return _record(_record(phase, "notes"), key)


def _phase_review(
    findings: list[str], count: int, evidence: _Row | None = None
) -> _Row:
    review: _Row = {
        "passed": not findings,
        "checked_phases": count,
        "findings": findings,
    }
    if evidence is not None:
        review["evidence"] = evidence
    return review


def build_assistant_processing_contract_review(phases: _Phases) -> _Row:
    """Validate processing controls, readable status, and idle restoration."""
    grouped = _index(phases).by_name
    matches = grouped.get("assistant_processing_state", [])
    findings: list[str] = []
    if len(matches) != 1:
        findings.append(
            "assistant processing contract requires exactly one processing phase"
        )
    if not matches:
        return _phase_review(findings, 0, {})
    idle_matches = grouped.get("assistant_idle_after_stop", [])
    if len(idle_matches) != 1:
        findings.append(
            "assistant processing contract requires one idle-after-Stop phase"
        )

    phase = matches[0]
    notes = _record(phase, "notes")
    processing = _record(notes, "assistant_processing")
    restored = _record(notes, "restored_state")
    stop_button = _record(processing, "stop_button")
    turn_activity = _record(processing, "turn_activity")
    findings.extend(_active_request(phase, processing, stop_button, turn_activity))

    stopping = _record(notes, "stopping_state")
    stopping_activity = _record(stopping, "turn_activity")
    stopping_button = _record(stopping, "stop_button")
    if (
        not stopping.get("controller_processing")
        or not stopping.get("panel_processing")
        or stopping_activity.get("phase") != "stopping"
        or stopping_activity.get("cancelability") != "stopping"
        or stopping_button.get("text") != "Stopping"
        or not stopping_button.get("visible")
        or stopping_button.get("enabled")
    ):
        findings.append("assistant Stop did not expose a valid Stopping state")

    idle = idle_matches[0] if idle_matches else {}
    idle_evidence = _observation(idle, "assistant_idle")
    restored_ok = (
        not restored.get("manual_mode_selector_present")
        and not restored.get("controller_processing", True)
        and not restored.get("panel_processing", True)
        and restored.get("composer_input_enabled")
        and restored.get("send_button_text") == "Send"
        and not restored.get("workflow_status_visible", True)
        and idle_evidence == restored
    )
    if not restored_ok:
        findings.append("assistant processing did not restore the idle state")

    cancelled_turn = _observation(idle, "assistant_cancelled_turn")
    terminal_messages = [
        " ".join(str(item).split())
        for item in cancelled_turn.get("terminal_messages", [])
    ]
    idle_visible_text = {
        " ".join(str(item).split()) for item in idle.get("visible_text", [])
    }
    if terminal_messages != [ASSISTANT_STOPPED_MESSAGE] or (
        ASSISTANT_STOPPED_MESSAGE not in idle_visible_text
    ):
        findings.append("assistant terminal cancellation result is missing")

    return _phase_review(
        findings,
        len(matches),
        {
            "turn_activity": dict(turn_activity),
            "stopping_state": dict(stopping),
            "stop_button": dict(stop_button),
            "composer_input_enabled": processing.get("composer_input_enabled"),
            "restored_state": dict(restored),
            "idle_after_stop": dict(idle_evidence),
            "cancelled_turn": dict(cancelled_turn),
        },
    )


def _active_request(
    phase: _Row,
    processing: _Row,
    stop_button: _Row,
    turn_activity: _Row,
) -> Iterator[str]:
    visible_text = {
        " ".join(str(item).split()) for item in phase.get("visible_text", [])
    }
    has_stop = any(
        isinstance(item, dict) and item.get("text") == "Stop"
        for item in phase.get("button_state", [])
    )

    if not processing.get("controller_processing") or not processing.get(
        "panel_processing"
    ):
        yield "assistant processing did not capture active request state"
    if processing.get("runtime_phase") != "ready":
        yield "assistant processing occurred before runtime was ready"
    if processing.get("composer_input_enabled", True):
        yield "assistant processing composer input is not disabled"

    if processing.get("manual_mode_selector_present"):
        yield "assistant processing still exposes a manual mode selector"

    if (
        stop_button.get("text") != "Stop"
        or not stop_button.get("visible")
        or not stop_button.get("enabled")
        or int(stop_button.get("width", 0) or 0) <= 0
        or int(stop_button.get("height", 0) or 0) <= 0
        or not has_stop
        or "Stop" not in visible_text
    ):
        yield "assistant processing visible Stop button evidence is missing"

    primary_status = _record(turn_activity, "primary_status")
    step = _record(turn_activity, "step")
    if (
        not turn_activity.get("visible")
        or turn_activity.get("phase") != "working"
        or turn_activity.get("cancelability") != "cancellable"
        or primary_status.get("text") != "Preparing your request"
        or not primary_status.get("visible")
        or step.get("text") != "Current step: Checking the current EEG workflow"
        or not step.get("visible")
        or "Preparing your request" not in visible_text
    ):
        yield "assistant processing typed turn activity is not visible"
    if any(
        not label.get("fits_height") or int(label.get("available_width") or 0) <= 0
        for label in (primary_status, step)
    ):
        yield "assistant processing turn activity text overflows its bounds"


def build_assistant_runtime_contract_review(phases: _Phases) -> _Row:
    """Validate setup, loading, recovery, ready, and failed runtime semantics."""
    findings: list[str] = []
    observed: dict[str, _Row] = {}
    expected = {
        "idle": "assistant_runtime_idle",
        "loading": "assistant_runtime_loading",
        "recovery": "assistant_runtime_recovery_loading",
        "ready": "assistant_runtime_ready",
        "failed": "assistant_runtime_failed",
    }
    grouped = _index(phases).by_name
    for runtime_phase, phase_name in expected.items():
        matches = grouped.get(phase_name, [])
        if len(matches) != 1:
            findings.append(
                f"assistant runtime contract requires one {runtime_phase} phase"
            )
            continue
        observed[runtime_phase] = _observation(matches[0], "assistant_runtime")

    findings.extend(_runtime_visibility(observed))
    findings.extend(_setup_actions(observed))
    if observed.get("idle", {}).get("phase") != "idle":
        findings.append("assistant runtime idle phase was not published")
    findings.extend(_locked_composer("loading", observed.get("loading", {})))
    findings.extend(_retrying_runtime(observed.get("recovery", {})))
    findings.extend(_ready_runtime(observed.get("ready", {})))
    findings.extend(_locked_composer("failed", observed.get("failed", {})))
    return {"passed": not findings, "findings": findings, "evidence": observed}


def _runtime_visibility(observed: dict[str, _Row]) -> Iterator[str]:
    for name, evidence in observed.items():
        if name == "ready":
            continue
        if evidence.get("panel_processing"):
            yield f"assistant processing is invalid during {name} runtime state"
        if evidence.get("send_button_text") == "Stop":
            label = "setup-required" if name in {"idle", "failed"} else name
            yield f"assistant {label} state incorrectly presented Stop"

    for name in ("idle", "loading", "recovery", "failed"):
        evidence = observed.get(name, {})
        if not evidence.get("inline_state_visible"):
            yield f"assistant {name} state has no visible inline runtime state"
        if evidence.get("inline_state_location") != "content":
            yield f"assistant {name} runtime state is not in conversation content"
        if not evidence.get("composer_visible"):
            yield f"assistant {name} hides the disabled composer"


def _setup_actions(observed: dict[str, _Row]) -> Iterator[str]:
    for name, title in (
        ("idle", "Assistant setup required"),
        ("failed", "Assistant unavailable"),
    ):
        evidence = observed.get(name, {})
        if evidence.get("inline_state_title") != title:
            yield f"assistant {name} state uses incorrect recovery copy"
        if not _runtime_action_matches(
            evidence,
            "setup",
            "Open Assistant Settings",
            compact_aliases=("Settings",) if name == "failed" else (),
        ):
            yield f"assistant {name} state has an incorrect settings action"
        retry_label = "Retry local assistant" if name == "failed" else None
        if not _runtime_action_matches(evidence, "retry", retry_label):
            yield f"assistant {name} state has incorrect runtime retry action"
        if evidence.get("composer_input_enabled") or evidence.get(
            "send_button_enabled"
        ):
            yield f"assistant {name} composer is enabled before recovery"


def _locked_composer(name: str, state: _Row) -> Iterator[str]:
    when = "while loading" if name == "loading" else "after runtime failure"
    if state.get("phase") != name:
        yield f"assistant runtime {name} phase was not published"
    if state.get("composer_input_enabled"):
        yield f"assistant composer remained enabled {when}"
    if state.get("send_button_enabled"):
        yield f"assistant Send remained enabled {when}"
    if state.get("send_button_text") != "Send":
        yield f"assistant {name} state incorrectly presented Stop"
    if name == "loading":
        if state.get("inline_state_title") != "Loading local assistant":
            yield "assistant loading state has no visible loading cue"
        if state.get("status_visible"):
            yield "assistant loading state duplicated runtime copy in the footer"
        if state.get("setup_action_visible"):
            yield "assistant loading state exposes a stale setup action"


def _retrying_runtime(recovery: _Row) -> Iterator[str]:
    if recovery.get("phase") != "loading":
        yield "assistant runtime recovery loading phase was not published"
    recovery_title = str(recovery.get("inline_state_title") or "")
    recovery_detail = str(recovery.get("inline_state_detail") or "")
    stale_recovery_text = f"{recovery_title} {recovery_detail}".lower()
    if "retry" not in recovery_title.lower():
        yield "assistant recovery does not clearly show retrying"
    if any(
        marker in stale_recovery_text for marker in ("unavailable", "setup required")
    ):
        yield "assistant recovery leaves stale unavailable or setup copy visible"
    if recovery.get("setup_action_visible"):
        yield "assistant recovery leaves a stale setup action visible"
    if recovery.get("status_visible"):
        yield "assistant recovery duplicated runtime copy in the footer"
    if recovery.get("composer_input_enabled") or recovery.get("send_button_enabled"):
        yield "assistant recovery enabled the composer before runtime ready"


def _ready_runtime(ready: _Row) -> Iterator[str]:
    if ready.get("phase") != "ready":
        yield "assistant runtime ready phase was not published"
    if not ready.get("composer_input_enabled"):
        yield "assistant composer did not enable when runtime became ready"
    if bool(ready.get("send_button_enabled")) != bool(ready.get("composer_has_text")):
        yield "assistant Send state does not match whether the ready composer has input"
    if ready.get("send_button_text") != "Send":
        yield "assistant ready state did not present Send"
    if ready.get("inline_state_visible"):
        yield "assistant ready state left stale runtime copy visible"
    if ready.get("setup_action_visible"):
        yield "assistant ready state left Open Assistant Settings visible"


def _runtime_action_matches(
    evidence: dict[str, Any],
    action: str,
    semantic: str | None,
    *,
    compact_aliases: tuple[str, ...] = (),
) -> bool:
    """Accept full, intentional compact, or native prefix-elided action text."""
    visible = bool(evidence.get(f"{action}_action_visible"))
    enabled = bool(evidence.get(f"{action}_action_enabled"))
    if semantic is None:
        return not visible and not enabled
    rendered = evidence.get(f"{action}_action_text")
    if not visible or not enabled:
        return False
    if evidence.get(f"{action}_action_semantic_text", rendered) != semantic:
        return False
    normalized = " ".join(str(rendered or "").split())
    if normalized == semantic or normalized in compact_aliases:
        return True
    if normalized.endswith("..."):
        prefix = normalized[:-3].rstrip()
    elif normalized.endswith("…"):
        prefix = normalized[:-1].rstrip()
    else:
        return False
    return len(prefix) >= 4 and semantic.startswith(prefix)


def build_assistant_signal_path_review(phases: _Phases) -> _Row:
    """Reject evidence that bypassed AgentManager or Qt signals."""
    findings: list[str] = []
    rows = _index(phases).ordered
    for phase_name, notes in rows:
        path = _record(notes, "assistant_signal_path")
        if (
            notes.get("evidence_scope") != "agent_manager_qt_signal_product_evidence"
            or not path.get("manager_path")
            or not path.get("qt_signal_path")
            or path.get("direct_chat_controller_injection", True)
        ):
            findings.append(
                f"{phase_name} used direct or unverified chat injection instead of "
                "AgentManager Qt signals"
            )
    if not rows:
        findings.append("assistant signal-path review found no assistant phases")
    return _phase_review(findings, len(rows))


def build_assistant_notice_contract_review(phases: _Phases) -> _Row:
    """Require runtime failure notice ownership and clear terminal UI states."""
    findings: list[str] = []
    checked = 0
    notice_free_phases = {
        "assistant_runtime_recovery_loading",
        "assistant_runtime_ready",
        "assistant_idle_after_stop",
        "assistant_blocked_command",
        "assistant_successful_tool_result",
        "assistant_sanitized_error",
    }
    for phase_name, notes in _index(phases).ordered:
        notice = notes.get("assistant_notice", {})
        if not isinstance(notice, dict):
            findings.append(f"{phase_name} is missing assistant notice evidence")
            continue
        checked += 1
        if notice.get("duplicate_with_transcript"):
            findings.append(f"{phase_name} duplicates a transcript message in a notice")
        if phase_name == "assistant_runtime_failed":
            if not notice.get("visible"):
                findings.append(
                    "assistant_runtime_failed is missing its runtime-owned notice"
                )
            elif notice.get("owner") != "runtime":
                findings.append(
                    "assistant_runtime_failed notice is not owned by the runtime"
                )
        elif phase_name in notice_free_phases and notice.get("visible"):
            findings.append(f"{phase_name} leaves a stale notice visible")
    if checked == 0:
        findings.append("assistant notice review found no assistant phases")
    return _phase_review(findings, checked)


def _dock_action_fits(action: dict[str, Any], label: str | None) -> bool:
    if label is None:
        return not action.get("visible") and not action.get("enabled")
    return action.get("text") == label and all(
        action.get(key)
        for key in (
            "visible",
            "enabled",
            "inside_runtime_actions",
            "inside_bounds",
            "fits_width",
        )
    )


def build_assistant_dock_contract_review(phases: _Phases) -> _Row:
    """Require every assistant phase to show a complete, non-overflowing dock."""
    findings: list[str] = []
    evidence: dict[str, Any] = {"phases": {}}
    rows = _index(phases).ordered
    for phase_name, notes in rows:
        dock = _record(notes, "assistant_dock")
        evidence["phases"][phase_name] = dock
        findings.extend(_dock_bounds(phase_name, dock))
        transcript_message_count = int(dock.get("transcript_message_count", 0) or 0)
        empty_state_visible = bool(dock.get("empty_state_visible"))
        if transcript_message_count > 0 and empty_state_visible:
            findings.append(
                f"{phase_name} shows the assistant empty state beside an active transcript"
            )
        if phase_name == "assistant_empty_state" and (
            not empty_state_visible or transcript_message_count != 0
        ):
            findings.append(
                "assistant_empty_state does not exclusively show the empty-state surface"
            )
        if phase_name == "assistant_empty_state":
            states = notes.get("open_close")
            expected = (
                ("open-1", True),
                ("close-1", False),
                ("open-2", True),
                ("close-2", False),
            )
            if (
                not isinstance(states, list)
                or len(states) != len(expected)
                or any(
                    not isinstance(state, dict)
                    or state.get("step") != step
                    or state.get("visible") is not visible
                    for state, (step, visible) in zip(states, expected, strict=True)
                )
            ):
                findings.append("Assistant dock did not show and hide in both cycles")
        findings.extend(_dock_runtime(phase_name, dock, notes))
    if not rows:
        findings.append("assistant dock review found no assistant phases")
    by_name = evidence["phases"]
    evidence["standard"] = by_name.get("assistant_empty_state", {})
    evidence["narrow"] = by_name.get("assistant_narrow_panel", {})
    return _phase_review(findings, len(rows), evidence)


def _dock_bounds(phase_name: str, dock: _Row) -> Iterator[str]:
    if dock.get("capture_target") != "full_dock":
        yield f"{phase_name} did not capture the full dock"
    width = geometry_int(dock, "dock_width")
    narrow = phase_name == "assistant_narrow_panel"
    target = ASSISTANT_NARROW_DOCK_WIDTH if narrow else ASSISTANT_STANDARD_DOCK_WIDTH
    if width != target:
        kind = "narrow" if narrow else "standard"
        yield f"{phase_name} is not a {target}px {kind} dock: {width}px"
    if not dock.get("title_bar_visible"):
        yield f"{phase_name} does not include the visible dock title bar"
    if dock.get("title_text") != "XBrainLab Assistant" or not dock.get(
        "title_text_fits"
    ):
        yield f"{phase_name} dock title text does not fit"
    if not dock.get("title_bar_inside_bounds") or not dock.get("panel_inside_bounds"):
        yield f"{phase_name} dock content overflows its outer bounds"
    maximum = dock.get("horizontal_scrollbar_max")
    if type(maximum) is not int or maximum != 0:
        yield f"{phase_name} lacks verified zero horizontal assistant scrolling"
    overflowing = list(dock.get("overflowing_widgets", []) or [])
    if overflowing:
        yield f"{phase_name} has overflowing widgets: {', '.join(map(str, overflowing))}"


def _dock_runtime(phase_name: str, dock: _Row, notes: _Row) -> Iterator[str]:
    runtime = _record(notes, "assistant_runtime")
    runtime_phase = str(runtime.get("phase") or "")
    runtime_geometry = _record(dock, "runtime_state")
    if (
        runtime_phase
        and runtime_phase != "ready"
        and not all(
            runtime_geometry.get(key)
            for key in ("visible", "inside_content", "inside_bounds")
        )
    ):
        yield f"{phase_name} inline runtime state is outside conversation content"
    if runtime_phase in {"idle", "failed"}:
        setup_label = (
            "Settings" if runtime_phase == "failed" else "Open Assistant Settings"
        )
        if not _dock_action_fits(_record(dock, "setup_action"), setup_label):
            yield f"{phase_name} settings action does not fit its dock"
        retry_label = "Retry local assistant" if runtime_phase == "failed" else None
        if not _dock_action_fits(_record(dock, "retry_action"), retry_label):
            yield f"{phase_name} retry action does not fit its dock"


def build_assistant_full_window_contract_review(phases: _Phases) -> _Row:
    """Require full-product-window evidence for every critical assistant state."""
    expected_status = {
        "assistant_runtime_idle": "unavailable",
        "assistant_runtime_loading": "loading",
        "assistant_runtime_failed": "failed",
        "assistant_runtime_ready": "ready",
        "assistant_blocked_command": "blocked",
        "assistant_narrow_panel": "ready",
        "assistant_existing_ui_handoff": "ready",
    }
    findings: list[str] = []
    evidence: dict[str, Any] = {}
    grouped = _index(phases).by_name
    for (
        phase_name,
        screenshot_key,
    ) in ASSISTANT_REQUIRED_FULL_WINDOW_SCREENSHOTS.items():
        matches = grouped.get(phase_name, [])
        if len(matches) != 1:
            findings.append(f"{phase_name} requires one full-window assistant phase")
            continue
        state = _observation(matches[0], "assistant_main_window")
        evidence[phase_name] = state
        if (
            state.get("capture_target") != "full_main_window"
            or state.get("screenshot_key") != screenshot_key
            or not str(state.get("screenshot") or "")
        ):
            findings.append(
                f"{phase_name} is missing its full-window screenshot evidence"
            )
        if state.get("state") != phase_name:
            findings.append(f"{phase_name} records the wrong full-window state")
        if state.get("workflow_status") != expected_status[phase_name]:
            findings.append(
                f"{phase_name} records the wrong workflow status: "
                f"{state.get('workflow_status')!r}"
            )
        findings.extend(_window_geometry(phase_name, state))
        if phase_name == "assistant_narrow_panel":
            plot = _record(state, "evaluation_plot_readability")
            if not plot.get("available") or not plot.get("readable_reachable"):
                overlap = ", ".join(
                    str(item) for item in plot.get("overlapping_x_ticks", []) or []
                )
                clipped = ", ".join(
                    str(item) for item in plot.get("clipped_labels", []) or []
                )
                detail = overlap or clipped
                findings.append(
                    f"{phase_name} narrow Evaluation plot is unreadable"
                    + (f": {detail}" if detail else "")
                )
    return _phase_review(findings, len(evidence), evidence)


def _inside_dock_and_window(state: _Row, control: str) -> bool:
    return all(
        state.get(f"{control}_{key}")
        for key in ("visible", "inside_window", "inside_dock")
    )


def _window_geometry(phase_name: str, state: _Row) -> Iterator[str]:
    if (
        not state.get("main_window_visible")
        or int(state.get("window_width", 0) or 0) <= 0
        or int(state.get("window_height", 0) or 0) <= 0
        or not state.get("dock_visible")
        or state.get("dock_floating")
        or not state.get("dock_inside_window")
    ):
        yield f"{phase_name} assistant dock is outside the main window"
    if state.get("title_text") != "XBrainLab Assistant" or not state.get(
        "title_text_fits"
    ):
        yield f"{phase_name} full-window assistant title does not fit"
    if not _inside_dock_and_window(state, "composer"):
        yield f"{phase_name} full-window composer is not readable"
    if state.get("primary_action_text") not in {
        "Send",
        "Stop",
    } or not _inside_dock_and_window(state, "primary_action"):
        yield f"{phase_name} full-window primary action is not readable"
    if (
        not state.get("main_content_visible")
        or not state.get("main_content_inside_window")
        or (
            int(state.get("main_navigation_visible_count", 0) or 0) <= 0
            and not state.get("compact_navigation_visible")
        )
    ):
        yield f"{phase_name} does not show the complete main product UI"

    def report(key: str, problem: str) -> Iterator[str]:
        items = list(state.get(key) or [])
        if items:
            yield f"{phase_name} has {problem}: {', '.join(map(str, items))}"

    yield from report(
        "main_navigation_outside_window", "navigation outside the full window"
    )
    yield from report("main_navigation_text_overflow", "clipped main navigation text")
    if state.get("compact_navigation_visible") and (
        not state.get("compact_navigation_inside_window")
        or not state.get("compact_navigation_text_fits")
        or not str(state.get("compact_navigation_text") or "").strip()
    ):
        yield f"{phase_name} has an unreadable compact navigation selector"
    yield from report("out_of_window_widgets", "widgets outside the full window")
    yield from report("overlapping_widgets", "overlapping full-window widgets")
    if not state.get("geometry_passed"):
        yield f"{phase_name} full-window geometry did not pass"


def build_assistant_error_contract_review(phases: _Phases) -> _Row:
    """Require a raw-error injection whose visible result is sanitized."""
    matches = _index(phases).by_name.get("assistant_sanitized_error", [])
    findings: list[str] = []
    if len(matches) != 1:
        findings.append("assistant error contract requires one sanitized-error phase")
        return {"passed": False, "findings": findings, "evidence": {}}
    evidence = _observation(matches[0], "assistant_error")
    if not evidence.get("raw_error_injected"):
        findings.append("assistant sanitized-error phase did not inject a raw error")
    if evidence.get("raw_error_visible"):
        findings.append("assistant sanitized-error phase exposed a raw traceback")
    if not evidence.get("sanitized_message_visible"):
        findings.append("assistant sanitized-error phase lacks an actionable message")
    return {"passed": not findings, "findings": findings, "evidence": evidence}


def build_assistant_claim_contract_review(phases: _Phases) -> _Row:
    """Compare visible assistant success claims with the recorded backend state."""
    matches = _index(phases).by_name.get("assistant_successful_tool_result", [])
    findings: list[str] = []
    if len(matches) != 1:
        findings.append("assistant claim contract requires one state-result phase")
        return {"passed": False, "findings": findings, "evidence": {}}

    phase = matches[0]
    evidence = _observation(phase, "assistant_claims")
    command = _record(evidence, "command_result")
    claims = [str(item) for item in evidence.get("claims", [])]
    response_text = str(evidence.get("response_text") or "")
    lowered = response_text.lower()
    success_markers = ("complete", "finished", "available", "ready", "success")

    if not command.get("ok"):
        findings.append("assistant state query failed; success phase cannot pass")
        if claims or any(marker in lowered for marker in success_markers):
            findings.append("failed assistant command rendered success language")

    state = _record(phase, "workflow_state")
    training = _record(state, "training")
    visualization = _record(state, "visualization")
    supported = {
        "training_complete": int(training.get("finished_run_count", 0) or 0) > 0,
        "evaluation_available": bool(_record(state, "evaluation").get("available")),
        "visualization_available": any(
            visualization.get(key)
            for key in ("available", "saliency_available", "montage_available")
        ),
    }
    for claim in claims:
        if claim not in supported:
            findings.append(f"assistant recorded unknown claim: {claim}")
        elif not supported[claim]:
            findings.append(
                f"assistant claim is not supported by backend state: {claim}"
            )

    copy_claims = {
        "training_complete": "training" in lowered
        and ("finished" in lowered or "complete" in lowered),
        "evaluation_available": "evaluation" in lowered
        and ("available" in lowered or "ready" in lowered),
        "visualization_available": "visualization" in lowered
        and ("available" in lowered or "ready" in lowered),
    }
    for claim, present in copy_claims.items():
        if present and claim not in claims:
            findings.append(f"assistant copy lacks structured claim evidence: {claim}")

    return {
        "passed": not findings,
        "findings": findings,
        "evidence": {
            "command_result": dict(command),
            "claims": claims,
            "supported": supported,
            "response_text": response_text,
        },
    }


def build_assistant_interaction_contract_review(phases: _Phases) -> _Row:
    """Require isolated confirmation and typed main-window handoff evidence."""
    findings: list[str] = []
    evidence: dict[str, Any] = {}
    grouped = _index(phases).by_name
    confirmation = "production_confirmation_card"
    navigation = "correlated_panel_navigation"
    for phase_name, request_kind, decision, execution_count in (
        ("assistant_confirmation_cancelled", confirmation, "cancelled", 0),
        ("assistant_confirmation_confirmed", confirmation, "confirmed", 1),
        ("assistant_existing_ui_handoff", navigation, "ready_in_main_window", 0),
    ):
        matches = grouped.get(phase_name, [])
        if len(matches) != 1:
            findings.append(f"assistant interaction contract requires one {phase_name}")
            continue
        interaction = _observation(matches[0], "assistant_interaction")
        evidence[phase_name] = interaction
        if interaction.get("request_kind") != request_kind:
            findings.append(f"{phase_name} did not use {request_kind} routing")
        if interaction.get("decision") != decision:
            findings.append(f"{phase_name} did not record {decision}")
        if request_kind == confirmation:
            findings.extend(_confirmation_card(phase_name, interaction))
        else:
            findings.extend(_navigation_handoff(phase_name, interaction))
        findings.extend(_terminal_result(phase_name, interaction, execution_count))

    return _phase_review(findings, len(evidence), evidence)


def _confirmation_card(phase_name: str, interaction: _Row) -> Iterator[str]:
    if (
        not interaction.get("card_opened")
        or interaction.get("card_title") != "High-risk confirmation"
        or not interaction.get("request_correlated")
        or not str(interaction.get("card_request_id") or "")
    ):
        yield f"{phase_name} did not use one correlated inline confirmation card"
    if not interaction.get("destructive"):
        yield f"{phase_name} did not mark the reset as destructive"
    if (
        interaction.get("command_name") != "reset_preprocessing"
        or interaction.get("execution_evidence") != "scripted_presentation_only"
    ):
        yield f"{phase_name} must identify scripted preprocessing confirmation"
    waiting = _record(interaction, "waiting_surface")
    waiting_activity = _record(waiting, "turn_activity")
    waiting_button = _record(waiting, "stop_button")
    cancelability = _record(waiting_activity, "cancelability_text")
    if (
        waiting.get("header_status") != "Local · Waiting"
        or waiting_activity.get("phase") != "waiting"
        or waiting_button.get("text") != "Waiting"
        or waiting_button.get("enabled")
        or waiting.get("composer_input_enabled", True)
        or cancelability.get("text")
        != "Use the confirmation card to continue or cancel."
    ):
        yield f"{phase_name} presents a pending decision as active work"


def _navigation_handoff(phase_name: str, interaction: _Row) -> Iterator[str]:
    correlation = interaction.get("correlation")
    resolved = interaction.get("resolution_correlation")
    if (
        interaction.get("target") != "evaluation"
        or interaction.get("resolution_target") != "evaluation"
        or not interaction.get("typed_navigation_emitted")
        or interaction.get("navigation_success") is not True
        or interaction.get("terminal_count") != 1
    ):
        yield f"{phase_name} did not finish one typed Evaluation navigation"
    if (
        not isinstance(correlation, dict)
        or set(correlation) != {"generation", "turn_id"}
        or any(type(value) is not int for value in correlation.values())
        or correlation["generation"] < 0
        or correlation["turn_id"] <= 0
        or resolved != correlation
        or not interaction.get("request_resolution_correlated")
    ):
        yield f"{phase_name} did not preserve navigation request/resolution correlation"
    handoff = _record(interaction, "main_window_handoff")
    if (
        handoff.get("capture_target") != "full_main_window"
        or not handoff.get("main_window_visible")
        or handoff.get("active_panel") != "Evaluation"
        or int(handoff.get("active_index", -1))
        != int(handoff.get("evaluation_index", -2))
        or not handoff.get("evaluation_nav_checked")
        or not handoff.get("active_page_visible")
        or not handoff.get("assistant_dock_visible")
    ):
        yield f"{phase_name} does not prove a full-window active Evaluation view"
    plot = _record(handoff, "evaluation_plot_readability")
    if not plot.get("available") or not plot.get("readable_reachable"):
        clipped = ", ".join(str(item) for item in plot.get("clipped_labels", []))
        yield (
            "assistant_existing_ui_handoff hard gate: Evaluation "
            "confusion-matrix labels or responsive layout are unreadable"
            + (f" ({clipped})" if clipped else "")
        )


def _terminal_result(
    phase_name: str, interaction: _Row, execution_count: int
) -> Iterator[str]:
    terminal = [str(item) for item in interaction.get("terminal_messages", [])]
    if len(terminal) != 1:
        yield f"{phase_name} must have one terminal message"
    if interaction.get("duplicate_terminal_message"):
        yield f"{phase_name} contains a duplicate terminal message"
    if int(interaction.get("confirmed_execution_count", -1) or 0) != execution_count:
        yield f"{phase_name} recorded the wrong confirmed execution count"
    if (
        int(interaction.get("scenario_start_message_count", -1)) != 0
        or int(interaction.get("scenario_message_count", -1)) != 2
        or not interaction.get("scenario_isolated")
    ):
        yield f"{phase_name} is not an isolated assistant scenario"
    if phase_name == "assistant_confirmation_cancelled":
        cancel_text = " ".join(terminal)
        if cancel_text != (
            "Preprocessing reset cancelled. Your current workflow is unchanged."
        ):
            yield "cancelled confirmation lacks the preprocessing reset result"
        if any(
            marker in cancel_text
            for marker in ("background action completed", "success", "ready")
        ):
            yield "cancelled confirmation rendered later success language"
    if phase_name == "assistant_confirmation_confirmed" and terminal != [
        ASSISTANT_CONFIRMED_TERMINAL_MESSAGE
    ]:
        yield "confirmed reset lacks one clear terminal result"
    if phase_name == "assistant_existing_ui_handoff" and terminal != [
        "Opened Evaluation panel."
    ]:
        yield "Evaluation handoff lacks main-window guidance"


def build_assistant_settings_recovery_review(phases: _Phases) -> _Row:
    """Require a real settings save between failed and ready runtime states."""
    ready = _index(phases).by_name.get("assistant_runtime_ready", [])
    findings: list[str] = []
    if len(ready) != 1:
        findings.append("assistant settings recovery requires one ready phase")
        return {"passed": False, "findings": findings, "evidence": {}}
    evidence = _observation(ready[0], "assistant_settings_recovery")
    for key, label in (
        ("open_settings_clicked", "Open Assistant Settings click"),
        ("dialog_opened", "real settings dialog open"),
        ("activate_clicked", "settings Activate click"),
        ("save_observed", "settings save"),
        ("isolated_config", "isolated settings config"),
        ("host_config_unchanged", "host config restoration"),
    ):
        if not bool(evidence.get(key)):
            findings.append(f"assistant recovery lacks {label} evidence")
    if evidence.get("dialog_title") != "Assistant Settings":
        findings.append("assistant recovery did not open the real settings dialog")
    if evidence.get("selected_model") != PRIMARY_LOCAL_MODEL_ID:
        findings.append(
            "assistant recovery did not capture the primary local model "
            f"{PRIMARY_LOCAL_MODEL_ID}"
        )
    if list(evidence.get("runtime_sequence", [])) != [
        "failed",
        "loading",
        "ready",
    ]:
        findings.append("assistant recovery did not observe failed -> loading -> ready")
    if not str(evidence.get("settings_screenshot") or ""):
        findings.append("assistant recovery is missing the settings dialog screenshot")
    return {"passed": not findings, "findings": findings, "evidence": evidence}


def build_assistant_stage_copy_review(phases: _Phases) -> _Row:
    """Require the stable onboarding copy approved for an empty transcript."""
    rows = _index(phases).by_name.get("assistant_empty_state", [])
    heading = "Get started with XBrainLab"
    intro = "Choose a prompt or ask your own question."
    findings = [
        {
            "phase": row["phase"],
            "expected_heading": heading,
            "expected_intro": intro,
            "matched": False,
        }
        for row in rows
        if not {heading, intro} <= set(map(str, row.get("visible_text", [])))
    ]
    return {
        "passed": bool(rows) and not findings,
        "checked_states": len(rows),
        "findings": findings,
    }


def build_chat_geometry_review(phases: list[dict[str, Any]]) -> dict[str, Any]:
    """Check ChatPanel evidence for latest-message clipping near the composer."""
    checked_widgets = 0
    findings: list[dict[str, str]] = []
    for phase in phases:
        phase_name = str(phase.get("phase", ""))
        if phase_name not in ASSISTANT_PHASE_SCREENSHOTS:
            continue
        notes = _record(phase, "notes")
        dock = _record(notes, "assistant_dock")
        geometry = notes.get("chat_geometry")
        visible = dock.get("visible_message_count")
        total = dock.get("transcript_message_count")
        if (
            type(visible) is not int
            or type(total) is not int
            or not 0 <= visible <= total
        ):
            reason = "Missing or inconsistent dock message counts."
        elif visible == 0 and phase_name in ASSISTANT_CONVERSATION_SCREENSHOTS:
            reason = "The conversation phase has no visible messages."
        elif geometry is None and visible == 0:
            continue
        elif not isinstance(geometry, dict):
            reason = "Missing geometry for visible chat messages."
        else:
            checked_widgets += 1
            reason = _bubble_geometry_issue(geometry, visible, total)
            if not reason:
                continue
        findings.append({"phase": phase_name, "reason": reason})
    return {
        "passed": not findings,
        "checked_widgets": checked_widgets,
        "findings": findings,
        "boundary": (
            "Automated ChatPanel geometry checks whether the latest visible bubble "
            "is clear of the composer. Human review still checks typography and "
            "visual comfort."
        ),
    }


def _bubble_geometry_issue(geometry: _Row, visible: int, total: int) -> str:
    bubbles = geometry.get("visible_bubble_count")
    bottom = geometry.get("latest_message_bottom_y")
    composer = geometry.get("composer_top_y")
    clearance = geometry.get("bottom_clearance_px")
    panel_height = geometry.get("panel_height")
    if type(bubbles) is not int or bubbles <= 0 or not visible <= bubbles <= total:
        return "Measured bubble count disagrees with the visible conversation."
    if (
        type(bottom) is not int
        or type(composer) is not int
        or type(clearance) is not int
    ):
        return "Missing or invalid measured chat coordinates."
    # Earlier captures recorded both positions but not the panel height.
    if "panel_height" in geometry and (
        type(panel_height) is not int or not 0 <= composer < panel_height
    ):
        return "The composer position is outside the measured panel."
    if clearance != composer - bottom:
        return "Recorded clearance disagrees with the measured positions."
    if (
        clearance < MIN_CHAT_COMPOSER_CLEARANCE_PX
        or geometry.get("latest_message_clear_of_composer") is not True
    ):
        return "The latest bubble lacks verified clearance from the composer."
    return ""


def geometry_int(state: dict[str, Any], key: str) -> int:
    """Read an integer geometry field from an artifact row."""
    try:
        return int(state.get(key, 0))
    except (TypeError, ValueError):
        return 0


_ASSISTANT_CHECKS = {
    "assistant_processing_contract_review": build_assistant_processing_contract_review,
    "assistant_runtime_contract_review": build_assistant_runtime_contract_review,
    "assistant_dock_contract_review": build_assistant_dock_contract_review,
    "assistant_full_window_contract_review": build_assistant_full_window_contract_review,
    "assistant_notice_contract_review": build_assistant_notice_contract_review,
    "assistant_signal_path_review": build_assistant_signal_path_review,
    "assistant_error_contract_review": build_assistant_error_contract_review,
    "assistant_claim_contract_review": build_assistant_claim_contract_review,
    "assistant_interaction_contract_review": build_assistant_interaction_contract_review,
    "assistant_settings_recovery_review": build_assistant_settings_recovery_review,
}
