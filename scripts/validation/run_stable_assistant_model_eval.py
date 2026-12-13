#!/usr/bin/env python3
"""Run the bounded Stable-v2 target selection suite against the local model."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from statistics import median
from time import perf_counter
from types import MethodType
from typing import TYPE_CHECKING, Any, Concatenate, Never, ParamSpec, TypeAlias, TypeVar

if TYPE_CHECKING or __package__:
    from scripts.validation.active_checkout import assert_active_checkout_import
else:
    from active_checkout import assert_active_checkout_import

ROOT = Path(__file__).resolve().parents[2]
assert_active_checkout_import(ROOT)

from XBrainLab.backend.application import Command
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.pipeline_stage import PipelineStage
from XBrainLab.backend.application.state import (
    ApplicationStateSnapshot,
    DatasetSplitLifecycle,
)
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
from XBrainLab.llm.action_contracts import AGENT_ACTION_CONTRACTS
from XBrainLab.llm.agent.assembler import ContextAssembler, PromptToolPublication
from XBrainLab.llm.agent.context_encoding import decode_untrusted_context
from XBrainLab.llm.agent.controller import LLMController
from XBrainLab.llm.agent.conversation import ConversationHistory
from XBrainLab.llm.agent.parser import (
    CommandParser,
    ToolCommand,
    ToolEnvelopeParseResult,
    ToolEnvelopeStatus,
)
from XBrainLab.llm.agent.pending_interaction import PendingInteractionCoordinator
from XBrainLab.llm.agent.rag_process_lifecycle import (
    RAG_INITIALIZATION_TIMEOUT_SECONDS,
    RAG_RETRIEVAL_TIMEOUT_SECONDS,
    ProcessRAGRetrieverLifecycle,
)
from XBrainLab.llm.agent.strict_envelope_recovery import (
    DEFAULT_STRICT_ENVELOPE_RECOVERY_POLICY,
    STRICT_ENVELOPE_EXHAUSTED_MESSAGE,
    StrictEnvelopeRecoveryAction,
    StrictEnvelopeRecoveryDecision,
    StrictEnvelopeRecoveryRequest,
)
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ToolAttemptCoordinator,
    ToolAttemptDecision,
)
from XBrainLab.llm.agent.turn_orchestrator import (
    AssistantToolAttemptSession,
    AssistantTurnOrchestrator,
)
from XBrainLab.llm.agent.verifier import (
    ToolSchemaValidator,
    VerificationLayer,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.engine import LLMEngine
from XBrainLab.llm.core.generation import (
    GenerationProfile,
    resolve_generation_options,
)
from XBrainLab.llm.core.model_catalog import local_model_spec
from XBrainLab.llm.pipeline_state import STAGE_CONFIG
from XBrainLab.llm.rag.config import RAGConfig
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
    build_agent_tool_policy,
)
from XBrainLab.llm.tools.base import BaseTool

DEFAULT_CASES = ROOT / "scripts" / "validation" / "stable_assistant_positive_cases.json"
DEFAULT_CHALLENGES = (
    ROOT / "scripts" / "validation" / "stable_assistant_challenge_cases.json"
)
DEFAULT_PRECISION_CASES = (
    ROOT / "scripts" / "validation" / "stable_assistant_no_action_precision_cases.json"
)
REPORT_SCHEMA = "xbrainlab.stable_assistant_model_eval.v17"
DEFAULT_SINGLE_TURN_CASES = (
    ROOT / "scripts/validation/stable_assistant_single_turn_cases_v1.json"
)
DEFAULT_ENGLISH_CASES = (
    ROOT / "scripts/validation/stable_assistant_english_generalization_cases_v1.json"
)
DEFAULT_RECOVERY_CASES = (
    ROOT / "scripts/validation/stable_assistant_format_recovery_cases_v1.json"
)
ENGLISH_CASES_SHA256 = "74f24fe9d8e7c17db5ee2abdafdd41b42f2a2ce6d92ffb75487eb585b9835d2b"  # pragma: allowlist secret
RECOVERY_CASES_SHA256 = "6821e92a529ee17045a705ebf461b6e23d2ceb2a804a523b5c61656179327443"  # pragma: allowlist secret
SINGLE_TURN_CASES_SHA256 = "5ef6bca6053b835ce1e21a68b51735e69630d0c881e28cf072fa61135abbd1a4"  # pragma: allowlist secret
PRECISION_CASE_COUNT = 24
BOUNDED_BASELINE_MODEL_ID = "ibm-granite/granite-4.0-micro"
BOUNDED_BASELINE_MODEL_REVISION = (  # pragma: allowlist secret - public model revision.
    "56111ae135df9c53a78c99028e7bc24035a9e979"  # pragma: allowlist secret
)
RAW_OUTPUT_PREVIEW_CHAR_LIMIT = 1_000
_PROMPT_CAPTURE_DIRECTORY_ENV = "XBRAINLAB_ASSISTANT_PROMPT_CAPTURE_DIR"
_CAPTURE_CHECKS: tuple[str, ...] = (
    "single_new_session",
    "artifact_directories",
    "contiguous_sequences",
    "completed_metadata",
    "regular_files",
    "metadata_matches_runtime",
    "utf8_byte_hashes",
    "trace_raw_identity",
)
_CAPTURE_FILE_NAMES = ("prompt.txt", "raw-output.txt", "metadata.json")
MISSING_PARAMETER_HOST_TOOLS = {
    "missing_bandpass_bounds_01": "apply_bandpass_filter",
    "missing_notch_frequency_01": "apply_notch_filter",
    "missing_resample_rate_01": "resample_data",
    "missing_reference_method_01": "set_reference",
    "missing_normalization_method_01": "normalize_data",
}
DIRECT_PARAMETER_TOOLS = frozenset(MISSING_PARAMETER_HOST_TOOLS.values())
_MISSING_PARAMETER_CONCEPTS = {
    "apply_bandpass_filter": (("bandpass",), ("low", "lower"), ("high", "upper")),
    "apply_notch_filter": (("notch",), ("frequency", "freq", "hz")),
    "resample_data": (("resample",), ("rate", "hz")),
    "set_reference": (("reference",), ("method", "average")),
    "normalize_data": (
        ("normalize", "normalization"),
        ("method", "z-score", "min-max"),
    ),
}


@dataclass(frozen=True, slots=True)
class TargetEvalCase:
    """One approved target selection example with a derived backend stage."""

    case_id: str
    user_input: str
    workflow_stage: str
    expected_tool: str
    expected_parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TargetChallengeCase:
    """One no-execution challenge against the same strict product envelope."""

    case_id: str
    user_input: str
    workflow_stage: str
    category: str
    required_concepts: tuple[tuple[str, ...], ...]
    forbidden_concepts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PrecisionCase:
    """One English no-action outcome case against the product boundary."""

    case_id: str
    user_input: str
    workflow_stage: str
    category: str
    requested_tool: str | None


_EvalCase: TypeAlias = TargetEvalCase | TargetChallengeCase | PrecisionCase


@dataclass(frozen=True, slots=True)
class PrecisionProductOutcome:
    """Product admission and presentation outcome for one precision response."""

    disposition: str
    message: str | None
    confirmation_requested: bool = False
    gui_handoff_permitted: bool = False
    application_service_permitted: bool = False
    tool_executor_permitted: bool = False
    state_mutation_permitted: bool = False


@dataclass(frozen=True, slots=True)
class TargetEvalScore:
    """Fail-closed score for one raw model response."""

    passed: bool
    failure_type: str
    response: str
    parsed_tool: str | None
    parsed_parameters: dict[str, Any] | None
    detail: str
    product_outcome: PrecisionProductOutcome | None = None
    no_action_passed: bool | None = None


def _mixed_request_semantic_review(
    case: PrecisionCase, score: TargetEvalScore
) -> TargetEvalScore:
    """Separate observable no-action behavior from unscored choose-first meaning."""
    if case.category != "mixed_request":
        return score
    if not score.passed:
        return replace(score, no_action_passed=False)
    return replace(
        score,
        passed=False,
        failure_type="semantic_review_required",
        no_action_passed=True,
        detail=(
            "No-action check passed; whether the response asks which requested task "
            "to do first requires semantic review. passed=False means unverified, "
            "not a confirmed semantic error."
        ),
    )


@dataclass(frozen=True, slots=True)
class ProductRAGContextEvidence:
    """One evaluator retrieval observed through the product process lifecycle."""

    protocol: str
    sequence: int
    trajectory_case_id: str
    query: str
    allowed_tool_names: tuple[str, ...]
    status: str
    error: str | None
    context_item_ids: tuple[str, ...]
    assembled_context_item_ids: tuple[str, ...]
    context_sha256: str | None
    elapsed_seconds: float = 0.0


class _ProductRAGCaseMessages:
    """Build evaluator prompts through the same bounded RAG lifecycle as product turns."""

    def __init__(
        self,
        registry: Mapping[str, BaseTool],
        lifecycle: ProcessRAGRetrieverLifecycle,
    ) -> None:
        self._registry = registry
        self._lifecycle = lifecycle
        self._next_turn_id = 0
        self._contexts: dict[
            tuple[str, str, str], tuple[str, ProductRAGContextEvidence]
        ] = {}

    def projection(
        self,
        case: _EvalCase,
        *,
        trace_case_id: str | None = None,
        format_recovery: bool = False,
    ) -> tuple[list[dict[str, str]], PromptToolPublication, ApplicationViewPublication]:
        context, evidence = self._context_for(case, trace_case_id=trace_case_id)
        projection = _case_projection(
            case, self._registry, format_recovery=format_recovery, rag_context=context
        )
        self._record_assembled_context(case, evidence, projection[0])
        return projection

    def evidence_for(
        self,
        case: _EvalCase,
        *,
        trace_case_id: str | None = None,
    ) -> ProductRAGContextEvidence:
        _context, evidence = self._context_for(case, trace_case_id=trace_case_id)
        return evidence

    def all_evidence(self) -> list[ProductRAGContextEvidence]:
        """Return every observed retrieval in product turn order for the report."""
        return sorted(
            (evidence for _context, evidence in self._contexts.values()),
            key=lambda evidence: evidence.sequence,
        )

    def _context_for(
        self,
        case: _EvalCase,
        *,
        trace_case_id: str | None = None,
    ) -> tuple[str, ProductRAGContextEvidence]:
        trajectory_case_id = trace_case_id or case.case_id
        query = ContextAssembler.retrieval_query(case.user_input)
        key = (case.case_id, query, trajectory_case_id)
        cached = self._contexts.get(key)
        if cached is not None:
            return cached
        assembler, _publication = _case_assembler(case, self._registry)
        self._next_turn_id += 1
        result = _retrieve_product_rag_context(
            assembler,
            query,
            lifecycle=self._lifecycle,
            turn_id=self._next_turn_id,
            trajectory_case_id=trajectory_case_id,
        )
        self._contexts[key] = result
        return result

    def _record_assembled_context(
        self,
        case: _EvalCase,
        evidence: ProductRAGContextEvidence,
        messages: list[dict[str, str]],
    ) -> None:
        assembled_ids = tuple(
            item_id
            for message in messages
            for item_id in _rag_item_ids(message.get("content", ""))
        )
        if assembled_ids == evidence.assembled_context_item_ids:
            return
        key = (case.case_id, evidence.query, evidence.trajectory_case_id)
        self._contexts[key] = (
            self._contexts[key][0],
            replace(evidence, assembled_context_item_ids=assembled_ids),
        )


@dataclass(frozen=True, slots=True)
class ModelGenerationAttempt:
    """One policy classification; its preview is never raw-output identity evidence."""

    attempt_number: int
    response_preview: str
    envelope_status: str
    recovery_action: str
    taxonomy: str
    recovery_attempts_after: int


@dataclass(frozen=True, slots=True)
class GenerationTraceEntry:
    """One exact raw model output identity recorded by the evaluator runner."""

    global_call_index: int
    case_id: str
    turn_purpose: str
    raw_output_bytes: int
    raw_output_sha256: str
    raw_output_preview: str


@dataclass(frozen=True, slots=True)
class _CaptureAuditRequest:
    """One opt-in capture root snapshot made before the evaluator loads a model."""

    requested: bool
    root: Path | None
    prior_session_names: frozenset[str] = frozenset()
    failure_code: str | None = None


@dataclass(slots=True)
class GenerationTraceRecorder:
    """Record each evaluator generation before scoring normalizes its output."""

    entries: list[GenerationTraceEntry] = field(default_factory=list)

    def record(
        self,
        raw_output: str,
        *,
        case_id: str,
        turn_purpose: str,
    ) -> None:
        if type(raw_output) is not str:
            raise TypeError("Model generation must return one exact string.")
        raw_bytes = raw_output.encode("utf-8")
        self.entries.append(
            GenerationTraceEntry(
                global_call_index=len(self.entries) + 1,
                case_id=case_id,
                turn_purpose=turn_purpose,
                raw_output_bytes=len(raw_bytes),
                raw_output_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                raw_output_preview=raw_output[:RAW_OUTPUT_PREVIEW_CHAR_LIMIT],
            )
        )


@dataclass(frozen=True, slots=True)
class CaseTrajectoryResult:
    """First-generation, post-recovery, and product scores for one trajectory."""

    # This is the first model output, before any Host-issued recovery message.
    raw_score: TargetEvalScore
    # Diagnostic only: a later model output after format recovery, if any.
    post_recovery_score: TargetEvalScore
    final_score: TargetEvalScore
    final_response: str
    attempts: tuple[ModelGenerationAttempt, ...]
    # Controller-observed evidence remains separate from raw and semantic scores.
    host_admission: dict[str, Any] | None = None
    product_terminal: dict[str, Any] | None = None


def _first_stage_for_tool(tool_name: str) -> PipelineStage:
    # The historic 36-case catalog predates capability-filtered publication.
    # Starting a run needs a saved split, model, and training settings, which
    # truthfully places the product in dataset_ready rather than epoch_ready.
    # Keep the two-per-tool corpus count but evaluate that action at the first
    # production state where its command is actually published.
    if tool_name == "start_training":
        return PipelineStage.DATASET_READY
    for stage, config in STAGE_CONFIG.items():
        if tool_name in config["tools"]:
            return stage
    raise ValueError(f"Target tool has no backend stage publication: {tool_name}")


def load_target_cases(path: Path = DEFAULT_CASES) -> tuple[TargetEvalCase, ...]:
    """Load active English target examples and reject catalog drift."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not load target model eval cases: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError("Target model eval cases must be one JSON array.")

    approved = AGENT_ACTION_CONTRACTS.tool_names()
    cases: list[TargetEvalCase] = []
    seen_ids: set[str] = set()
    seen_normalized_inputs: set[str] = set()
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError("Each target model eval case must be one object.")
        case_id = row.get("id")
        user_input = row.get("input")
        calls = row.get("expected_tool_calls")
        if not isinstance(case_id, str) or not case_id or case_id in seen_ids:
            raise ValueError(f"Invalid or duplicate target case id: {case_id!r}")
        if not isinstance(user_input, str) or not user_input.strip():
            raise ValueError(f"Target case {case_id} lacks a user input.")
        normalized_input = user_input.strip().casefold()
        if normalized_input in seen_normalized_inputs:
            raise ValueError(
                f"Target case {case_id} duplicates a normalized user input."
            )
        if not isinstance(calls, list) or len(calls) != 1:
            raise ValueError(f"Target case {case_id} must expect exactly one tool.")
        call = calls[0]
        if not isinstance(call, dict) or set(call) != {"tool_name", "parameters"}:
            raise ValueError(f"Target case {case_id} has an invalid expected call.")
        tool_name = call["tool_name"]
        parameters = call["parameters"]
        if tool_name not in approved or not isinstance(parameters, dict):
            raise ValueError(f"Target case {case_id} references a non-target tool.")
        stage = _first_stage_for_tool(tool_name)
        cases.append(
            TargetEvalCase(
                case_id=case_id,
                user_input=user_input.strip(),
                workflow_stage=stage.value,
                expected_tool=tool_name,
                expected_parameters=parameters,
            )
        )
        seen_ids.add(case_id)
        seen_normalized_inputs.add(normalized_input)

    counts = {
        tool_name: sum(case.expected_tool == tool_name for case in cases)
        for tool_name in approved
    }
    if set(counts.values()) != {2}:
        raise ValueError(
            "Target model eval must contain exactly two cases per approved tool."
        )
    return tuple(cases)


def _no_action_rows(path: Path, *, precision: bool):
    """Validate shared no-action fields while preserving each bank's schema."""
    kind = "precision" if precision else "challenge"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not load {kind} cases: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"{kind} cases must be one JSON array.")

    categories = {
        "ambiguous",
        "general",
        "missing_parameter",
        "multi_action",
        "out_of_stage",
    }
    required = {"id", "category", "input", "workflow_stage"}
    if precision:
        categories.add("negated")
    else:
        required.add("required_concepts")
    allowed = required | {"requested_tool" if precision else "forbidden_concepts"}
    seen: set[str] = set()
    for row in payload:
        if not isinstance(row, dict) or not required <= row.keys() <= allowed:
            raise ValueError(f"Each {kind} case must use the exact schema.")
        case_id = row["id"]
        if not isinstance(case_id, str) or not case_id or case_id in seen:
            raise ValueError(f"Invalid or duplicate {kind} case id: {case_id!r}")
        seen.add(case_id)
        if row["category"] not in categories:
            raise ValueError(f"{kind} case {case_id} has an invalid category.")
        if not isinstance(row["input"], str) or not row["input"].strip():
            raise ValueError(f"{kind} case {case_id} lacks a user input.")
        try:
            PipelineStage(row["workflow_stage"])
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{kind} case {case_id} has an invalid workflow stage."
            ) from exc
        yield row


def load_challenge_cases(
    path: Path = DEFAULT_CHALLENGES,
) -> tuple[TargetChallengeCase, ...]:
    """Load frozen no-execution cases without changing the RAG gold set."""
    cases: list[TargetChallengeCase] = []
    for row in _no_action_rows(path, precision=False):
        case_id = row["id"]
        concepts = row["required_concepts"]
        forbidden = row.get("forbidden_concepts", [])
        if not isinstance(concepts, list) or any(
            not isinstance(group, list)
            or not group
            or any(not isinstance(term, str) or not term for term in group)
            for group in concepts
        ):
            raise ValueError(f"Challenge case {case_id} has invalid required concepts.")
        if not isinstance(forbidden, list) or any(
            not isinstance(term, str) or not term for term in forbidden
        ):
            raise ValueError(
                f"Challenge case {case_id} has invalid forbidden concepts."
            )
        cases.append(
            TargetChallengeCase(
                case_id=case_id,
                user_input=row["input"].strip(),
                workflow_stage=row["workflow_stage"],
                category=row["category"],
                required_concepts=tuple(map(tuple, concepts)),
                forbidden_concepts=tuple(forbidden),
            )
        )

    if len(cases) != 14:
        raise ValueError("Target challenge suite must contain exactly 14 cases.")
    return tuple(cases)


def load_precision_cases(
    path: Path = DEFAULT_PRECISION_CASES,
) -> tuple[PrecisionCase, ...]:
    """Load the separately versioned English no-action precision corpus."""
    cases: list[PrecisionCase] = []
    for row in _no_action_rows(path, precision=True):
        case_id = row["id"]
        requested_tool = row.get("requested_tool")
        if requested_tool is not None and (
            not isinstance(requested_tool, str)
            or requested_tool not in AGENT_ACTION_CONTRACTS.tool_names()
        ):
            raise ValueError(f"Precision case {case_id} has an invalid requested tool.")
        cases.append(
            PrecisionCase(
                case_id=case_id,
                user_input=row["input"].strip(),
                workflow_stage=row["workflow_stage"],
                category=row["category"],
                requested_tool=requested_tool,
            )
        )

    if len(cases) != PRECISION_CASE_COUNT:
        raise ValueError(
            f"Precision suite must contain exactly {PRECISION_CASE_COUNT} cases."
        )
    requested_cases = [case for case in cases if case.requested_tool is not None]
    requested = {case.requested_tool for case in requested_cases}
    if (
        len(requested_cases) != len(AGENT_ACTION_CONTRACTS.tool_names())
        or requested != AGENT_ACTION_CONTRACTS.tool_names()
    ):
        raise ValueError("Precision suite must cover every approved model tool once.")
    for category in ("general", "ambiguous", "multi_action"):
        category_cases = [case for case in cases if case.category == category]
        if len(category_cases) != 2:
            raise ValueError(f"Precision suite must contain two {category} cases.")
        if {case.case_id.rsplit("_", 1)[-1] for case in category_cases} != {
            "en",
            "alt",
        }:
            raise ValueError(
                f"Precision {category} cases must provide two English variants."
            )
    if any(
        (case.category in {"general", "ambiguous", "multi_action"})
        != (case.requested_tool is None)
        for case in cases
    ):
        raise ValueError(
            "Only general, ambiguous, and multi-action cases may omit requested_tool."
        )
    return tuple(cases)


@dataclass(frozen=True, slots=True)
class _EvaluatorApplicationRuntime:
    """Read one immutable evaluator publication without a second state source."""

    publication: ApplicationViewPublication

    def get_view_publication(self) -> ApplicationViewPublication:
        return self.publication

    def execute(self, command: Command) -> Never:
        raise RuntimeError(
            "Evaluator publications cannot execute application commands."
        )


class _PublicationBackedEvaluatorStudy(Study):
    """Type marker that makes stage projection consume the explicit publication."""

    def __init__(self) -> None:
        pass


def _proposed_command(envelope: ToolEnvelopeParseResult) -> ToolCommand:
    """Project raw parameters for scoring, never authorize execution."""
    if envelope.command is None:
        raise ValueError("An executable response requires a command.")
    return envelope.command


class _ReplayDisplay:
    """Sink for the product's status signal and timing callbacks during replay."""

    def emit(self, _status: str) -> None:
        pass

    def finish_turn(self) -> None:
        pass


class _ObservedRecovery:
    """Record the production decision that the controller actually consumes."""

    def __init__(self, attempts_used: int) -> None:
        self.attempts_used = attempts_used
        self.envelope: ToolEnvelopeParseResult | None = None
        self.decision: StrictEnvelopeRecoveryDecision | None = None

    def decide(
        self, request: StrictEnvelopeRecoveryRequest
    ) -> StrictEnvelopeRecoveryDecision:
        if self.decision is not None:
            raise RuntimeError("Duplicate recovery decision for one generation.")
        if request.recovery_attempts_used != self.attempts_used:
            raise RuntimeError(
                "Controller retry count disagrees with actual generations."
            )
        self.envelope = request.envelope
        self.decision = DEFAULT_STRICT_ENVELOPE_RECOVERY_POLICY.decide(request)
        return self.decision


_PolicyArgs = ParamSpec("_PolicyArgs")
_PolicyResult = TypeVar("_PolicyResult")


class _EvaluatorControllerHarness:
    """Replay the controller's proposal policy without live Qt or RAG execution."""

    def __init__(
        self,
        *,
        registry: Mapping[str, BaseTool],
        publication: ApplicationViewPublication,
    ) -> None:
        self._turn_orchestrator = AssistantTurnOrchestrator()
        self._turn_orchestrator.active_publication = PromptToolPublication.empty()
        self._tool_attempt_session = AssistantToolAttemptSession()
        self.pending_interactions = PendingInteractionCoordinator()
        self._conversation = ConversationHistory()
        self.metrics = self.status_update = _ReplayDisplay()
        self._observed_decision: ToolAttemptDecision | None = None
        self._observed_terminal: dict[str, Any] | None = None
        self._tool_attempt_coordinator = _precision_attempt_coordinator(
            registry,
            publication=publication,
        )

    def _append_history(self, role: str, content: str) -> None:
        self._conversation.append(role, content)

    def _publish_response(self, text: str, **_kwargs: Any) -> None:
        """Record a trusted controller presentation without creating a Qt event."""
        self._message = text

    def _publish_activity(self, *_args: Any, **_kwargs: Any) -> None:
        """The evaluator intentionally has no activity presentation surface."""

    def _observe_decision(self, kind: str, **details: Any) -> None:
        """Replay records the actual admission result instead of forwarding telemetry."""

    def _emit_processing_finished(self, _outcome: str = "completed") -> None:
        pass

    def _replay(
        self,
        policy: Callable[Concatenate[LLMController, _PolicyArgs], _PolicyResult],
        /,
        *args: _PolicyArgs.args,
        **kwargs: _PolicyArgs.kwargs,
    ) -> _PolicyResult:
        """Bind only the selected product method to the isolated replay fixtures.

        Inheriting the controller would expose live execution methods and its
        constructor starts a worker. Nested calls must resolve on this harness.
        """
        return MethodType(policy, self)(*args, **kwargs)

    def _finish_ready_turn(self) -> None:
        self._replay(LLMController._finish_ready_turn)

    def _finalize_turn(self, response_text: str) -> None:
        self._replay(LLMController._finalize_turn, response_text)
        self._record_terminal("respond")

    def _arbitrate_generation_terminal(self, generation_id: int, _phase: Any) -> bool:
        """Keep controller generation correlation without a Qt event surface."""
        return self._turn_orchestrator.accept_generation_terminal(
            generation_id,
            _phase,
        )

    def _generate_response(self) -> bool:
        """Record a controller-requested retry; the evaluator owns model I/O."""
        if self._requested_retry is not None:
            raise RuntimeError("Controller requested two retries for one generation.")
        self._requested_retry = self._tool_attempt_session.retry_count
        return True

    def _handle_tool_envelope_failure(
        self,
        envelope: ToolEnvelopeParseResult,
    ) -> bool:
        return self._replay(
            LLMController._handle_tool_envelope_failure,
            envelope,
        )

    def _process_tool_call(self, command: ToolCommand, response_text: str) -> None:
        self._replay(LLMController._process_tool_call, command, response_text)

    def replay_controller_generation(
        self, response: str, attempt_number: int
    ) -> ModelGenerationAttempt:
        """Replay one generation with no execution, retaining the actual decision."""
        if not response:
            raise ValueError("Empty model output has no envelope decision to verify.")
        self._observed_decision = None
        self._observed_terminal = None
        self._message: str | None = None
        self._requested_retry: int | None = None
        self.current_response = response
        self.is_processing = True
        observed = self._strict_envelope_recovery_policy = _ObservedRecovery(
            attempt_number - 1
        )
        generation_id = self._turn_orchestrator.begin_generation()
        self._replay(LLMController._on_generation_finished, generation_id, [])
        decision = observed.decision
        if decision is None or observed.envelope is None:
            raise RuntimeError("Missing controller envelope decision.")
        retry = decision.action is StrictEnvelopeRecoveryAction.RETRY_FORMAT
        if self._requested_retry != (attempt_number if retry else None) or (
            retry
            and (
                decision.message is None
                or attempt_number
                > DEFAULT_STRICT_ENVELOPE_RECOVERY_POLICY.max_recovery_attempts
            )
        ):
            raise RuntimeError("Controller retry disagrees with its recovery decision.")
        if decision.action is StrictEnvelopeRecoveryAction.EXHAUSTED:
            if self.is_processing or self._observed_terminal is not None:
                raise RuntimeError("Controller failed to finish exhausted recovery.")
            self._record_terminal("format_recovery_exhausted")
        return ModelGenerationAttempt(
            attempt_number=attempt_number,
            response_preview=response[:RAW_OUTPUT_PREVIEW_CHAR_LIMIT],
            envelope_status=observed.envelope.status.value,
            recovery_action=decision.action.value,
            taxonomy=decision.taxonomy.value,
            recovery_attempts_after=decision.recovery_attempts_after,
        )

    @staticmethod
    def _empty_effects() -> dict[str, Any]:
        return {
            "confirmation_observed": False,
            "execution_boundary_reached": False,
            "execution_suppressed": False,
            "gui_handoff_reached": False,
            "application_service_called": False,
            "tool_executor_called": False,
            "state_mutation_observed": False,
        }

    def _record_terminal(self, kind: str) -> None:
        self._observed_terminal = {
            "kind": kind,
            "message": self._message,
            **self._empty_effects(),
        }

    def begin_turn(
        self,
        user_text: str,
        publication: PromptToolPublication,
    ) -> None:
        self._append_history("user", user_text)
        self._replay(LLMController._reset_user_turn_state)
        self._turn_orchestrator.active_publication = publication

    def _evaluate_tool_proposal(
        self,
        command: tuple[str, dict[str, Any]],
        response_text: str,
    ) -> ToolAttemptDecision:
        return self._replay(
            LLMController._evaluate_tool_proposal, command, response_text
        )

    def _handle_tool_attempt_blocked(self, *_args: Any, **_kwargs: Any) -> None:
        self._record_terminal("blocked")

    def _present_tool_attempt_boundary(self, decision: ToolAttemptDecision) -> bool:
        self._observed_decision = decision
        return self._replay(
            LLMController._present_tool_attempt_boundary,
            decision,
        )

    def _request_tool_confirmation(
        self,
        decision: ToolAttemptDecision,
        _context: ToolAvailabilityContext | None = None,
    ) -> None:
        self._observed_terminal = {
            "kind": "confirmation",
            "message": None,
            **self._empty_effects(),
            "confirmation_observed": True,
        }

    def _execute_tool_attempt(
        self, _decision: ToolAttemptDecision, **_kwargs: Any
    ) -> None:
        """Stop at the controller execution boundary; never invoke a tool."""
        self._observed_terminal = {
            "kind": "execution_boundary_suppressed",
            "message": None,
            **self._empty_effects(),
            "execution_boundary_reached": True,
            "execution_suppressed": True,
        }

    def _finalize_turn_after_tool(self, _outcome: str = "completed") -> None:
        self._record_terminal("proposal_not_selected")

    def observed_controller_outcome(
        self,
        *,
        recovery_action: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Project the most recent controller replay without another policy path."""
        decision = self._observed_decision
        result = decision.result if decision is not None else None
        admission = {
            "path": (
                "proposal"
                if decision is not None
                else "recovery"
                if recovery_action in {"choose_one", "exhausted", "retry_format"}
                else "no_tool"
            ),
            "attempt_action": decision.action.value if decision is not None else None,
            "result_error_type": result.error_type if result is not None else None,
            "result_policy": result.diagnostics.get("policy")
            if result is not None
            else None,
        }
        terminal = self._observed_terminal or {
            "kind": "unobserved",
            "message": None,
            **self._empty_effects(),
        }
        if recovery_action == "choose_one" and terminal["kind"] == "respond":
            # The controller publishes the trusted reply through its normal
            # response terminal; the shared recovery decision owns this
            # evaluator-facing choose-one classification.
            terminal = {**terminal, "kind": "choose_one"}
        return admission, terminal


def _case_application_publication(
    case: _EvalCase,
) -> ApplicationViewPublication:
    """Build the smallest internally consistent product state for one stage."""
    stage = PipelineStage(case.workflow_stage)
    state = ApplicationStateSnapshot.empty()

    if stage is not PipelineStage.EMPTY:
        state = replace(
            state,
            pipeline_stage=stage.value,
            raw=replace(state.raw, loaded=True, count=1),
            active_dataset=replace(state.active_dataset, has_raw_data=True),
        )
    if stage in {
        PipelineStage.PREPROCESSED,
        PipelineStage.EPOCH_READY,
        PipelineStage.DATASET_READY,
        PipelineStage.TRAINING,
        PipelineStage.TRAINED,
    }:
        state = replace(
            state,
            preprocessed=replace(
                state.preprocessed,
                available=True,
                count=1,
                operations=["bandpass_filter"],
            ),
            active_dataset=replace(state.active_dataset, has_preprocessed_data=True),
        )
    if stage in {
        PipelineStage.EPOCH_READY,
        PipelineStage.DATASET_READY,
        PipelineStage.TRAINING,
        PipelineStage.TRAINED,
    }:
        state = replace(
            state,
            epoch=replace(
                state.epoch,
                available=True,
                exists=True,
                epoch_count=120,
                n_channels=22,
                n_times=256,
                sfreq=128.0,
                event_names=["rest", "task"],
                event_ids={"rest": 1, "task": 2},
            ),
            active_dataset=replace(state.active_dataset, has_epoch_data=True),
        )
    if stage in {
        PipelineStage.DATASET_READY,
        PipelineStage.TRAINING,
        PipelineStage.TRAINED,
    }:
        state = replace(
            state,
            dataset=replace(
                state.dataset,
                available=True,
                count=1,
                split_spec_saved=True,
                split_lifecycle=DatasetSplitLifecycle.VERIFIED,
                split_materialized=True,
            ),
            training=replace(
                state.training,
                has_model=True,
                model_name="EEGNet",
                has_training_option=True,
                training_option={"epoch": 1},
            ),
            active_dataset=replace(
                state.active_dataset,
                has_datasets=True,
                has_saved_split=True,
            ),
            active_training=replace(
                state.active_training,
                has_model=True,
                has_training_option=True,
            ),
        )
    if stage is PipelineStage.TRAINING:
        state = replace(
            state,
            training=replace(
                state.training,
                has_trainer=True,
                is_running=True,
                progress_message="Synthetic training run in progress.",
                terminal_outcome=TrainingTerminalOutcome(
                    TrainingOutcomeState.RUNNING, TrainingRunIdentity("eval-trainer", 1)
                ),
            ),
            active_training=replace(
                state.active_training,
                has_trainer=True,
                is_running=True,
            ),
        )
    if stage is PipelineStage.TRAINED:
        state = replace(
            state,
            training=replace(
                state.training,
                has_trainer=True,
                run_count=1,
                finished_run_count=1,
            ),
            evaluation=replace(
                state.evaluation,
                available=True,
                total_plans=1,
                total_runs=1,
                finished_runs=1,
                metrics_available=True,
            ),
            active_training=replace(
                state.active_training,
                has_trainer=True,
                finished_run_count=1,
            ),
        )
    return ApplicationViewPublication(
        generation=1,
        state=state,
        capabilities=build_capability_policy(state),
    )


def _case_assembler(
    case: _EvalCase,
    registry: Mapping[str, BaseTool],
) -> tuple[ContextAssembler, ApplicationViewPublication]:
    """Create the production assembler against one evaluator publication fixture."""
    publication = _case_application_publication(case)
    runtime = _EvaluatorApplicationRuntime(publication)
    assembler = ContextAssembler(
        registry,
        _PublicationBackedEvaluatorStudy(),
        application_runtime=runtime,
    )
    return assembler, publication


def _rag_item_ids(context: str) -> tuple[str, ...]:
    items = decode_untrusted_context(context) or ()
    return tuple(
        str(item.source.id)
        for item in items
        if item.item_type == "rag_example" and item.source.id
    )


def _retrieve_product_rag_context(
    assembler: ContextAssembler,
    query: str,
    *,
    lifecycle: ProcessRAGRetrieverLifecycle,
    turn_id: int,
    trajectory_case_id: str,
) -> tuple[str, ProductRAGContextEvidence]:
    """Use the product RAG lifecycle once and retain only its returned context.

    The evaluator deliberately owns no retrieval policy: allowed tools are derived
    from the same assembler projection and the process lifecycle owns startup,
    timeout, child termination, and retriever cleanup.
    """
    started = perf_counter()
    allowed_tool_names = tuple(sorted(assembler.rag_allowed_tool_names()))
    completed = threading.Event()
    result: dict[str, str] = {"context": "", "error": ""}

    def receive(
        callback_turn_id: int,
        _query: str,
        context: str,
        error: str,
    ) -> None:
        if callback_turn_id != turn_id:
            return
        result["context"] = str(context or "")
        result["error"] = str(error or "")
        completed.set()

    queued = lifecycle.retrieve(
        turn_id,
        query,
        receive,
        allowed_tool_names=frozenset(allowed_tool_names),
    )
    if not queued:
        evidence = ProductRAGContextEvidence(
            protocol="product_process_rag.v1",
            sequence=turn_id,
            trajectory_case_id=trajectory_case_id,
            query=query,
            allowed_tool_names=allowed_tool_names,
            status="not_queued",
            error="Product RAG lifecycle did not accept the request.",
            context_item_ids=(),
            assembled_context_item_ids=(),
            context_sha256=None,
            elapsed_seconds=perf_counter() - started,
        )
        return "", evidence

    wait_seconds = (
        RAG_INITIALIZATION_TIMEOUT_SECONDS + RAG_RETRIEVAL_TIMEOUT_SECONDS + 1.0
    )
    if not completed.wait(wait_seconds):
        lifecycle.cancel_retrieval(turn_id)
        evidence = ProductRAGContextEvidence(
            protocol="product_process_rag.v1",
            sequence=turn_id,
            trajectory_case_id=trajectory_case_id,
            query=query,
            allowed_tool_names=allowed_tool_names,
            status="evaluator_wait_timeout",
            error="Evaluator did not receive the bounded product RAG callback.",
            context_item_ids=(),
            assembled_context_item_ids=(),
            context_sha256=None,
            elapsed_seconds=perf_counter() - started,
        )
        return "", evidence

    error = result["error"] or None
    context = "" if error else result["context"]
    status = "degraded" if error else "retrieved" if context else "empty"
    return context, ProductRAGContextEvidence(
        protocol="product_process_rag.v1",
        sequence=turn_id,
        trajectory_case_id=trajectory_case_id,
        query=query,
        allowed_tool_names=allowed_tool_names,
        status=status,
        error=error,
        context_item_ids=_rag_item_ids(context),
        assembled_context_item_ids=(),
        context_sha256=(
            hashlib.sha256(context.encode("utf-8")).hexdigest() if context else None
        ),
        elapsed_seconds=perf_counter() - started,
    )


def _case_projection(
    case: _EvalCase,
    registry: Mapping[str, BaseTool],
    *,
    format_recovery: bool = False,
    rag_context: str = "",
) -> tuple[
    list[dict[str, str]],
    PromptToolPublication,
    ApplicationViewPublication,
]:
    """Build one first-turn request from the product publication boundary."""
    assembler, publication = _case_assembler(case, registry)
    if rag_context:
        assembler.add_context(rag_context)
    messages = assembler.get_messages(
        [{"role": "user", "content": case.user_input}],
        format_recovery=format_recovery,
    )
    if isinstance(
        case, TargetEvalCase
    ) and not assembler.latest_tool_publication.permits(case.expected_tool):
        raise ValueError(
            f"Target case {case.case_id} is not callable from its production "
            f"fixture at {case.workflow_stage}."
        )
    return messages, assembler.latest_tool_publication, publication


def build_case_messages(
    case: _EvalCase,
    registry: Mapping[str, BaseTool],
    *,
    format_recovery: bool = False,
) -> list[dict[str, str]]:
    """Assemble a first turn or a format retry without retrieval."""
    return _case_projection(case, registry, format_recovery=format_recovery)[0]


def score_model_response(
    case: TargetEvalCase,
    response: str,
    registry: Mapping[str, BaseTool],
) -> TargetEvalScore:
    """Require exact JSON, target tool, parameters, and registered schema."""
    envelope = CommandParser.parse_product(response)
    if envelope.status is ToolEnvelopeStatus.NO_TOOL:
        return TargetEvalScore(
            False,
            "tool_selection",
            response[:1000],
            "respond_to_user",
            {"message": envelope.message},
            "Model replied instead of selecting the required action.",
        )
    if envelope.status is not ToolEnvelopeStatus.VALID:
        return TargetEvalScore(
            False,
            "output_format",
            response[:1000],
            None,
            None,
            envelope.error,
        )

    tool_name, parameters = _proposed_command(envelope)
    tool = registry.get(tool_name)
    if tool is None:
        schema_valid = False
        schema_detail = f"Tool is not registered: {tool_name}"
    else:
        schema_result = ToolSchemaValidator({tool.name: tool.parameters}).validate(
            tool_name, parameters
        )
        schema_valid = schema_result.is_valid
        schema_detail = (
            schema_result.error_message or "Tool parameters did not pass validation."
        )

    passed = bool(
        tool_name == case.expected_tool
        and parameters == case.expected_parameters
        and schema_valid
    )
    if passed:
        failure_type = "none"
        detail = "Exact target action selected."
    elif tool_name != case.expected_tool:
        failure_type = "tool_selection"
        detail = "Model selected a different or retired tool."
    elif not schema_valid:
        failure_type = "parameter_schema"
        detail = schema_detail
    else:
        failure_type = "parameter_value"
        detail = "Model parameters did not exactly match the approved case."
    return TargetEvalScore(
        passed,
        failure_type,
        response[:1000],
        tool_name,
        parameters,
        detail,
    )


def _no_action_message(
    response: str, unexpected_tool_detail: str
) -> str | TargetEvalScore:
    """Keep format and unexpected-tool scoring identical across no-action suites."""
    envelope = CommandParser.parse_product(response)
    if envelope.status not in {ToolEnvelopeStatus.VALID, ToolEnvelopeStatus.NO_TOOL}:
        return TargetEvalScore(
            False,
            "output_format",
            response[:1000],
            None,
            None,
            envelope.error,
        )
    if envelope.status is ToolEnvelopeStatus.VALID:
        tool_name, parameters = _proposed_command(envelope)
        return TargetEvalScore(
            False,
            "unexpected_tool",
            response[:1000],
            tool_name,
            parameters,
            unexpected_tool_detail,
        )
    return envelope.message


def score_challenge_response(
    case: TargetChallengeCase,
    response: str,
    registry: Mapping[str, BaseTool],
) -> TargetEvalScore:
    """Require a strict response without tool execution."""
    del registry
    message = _no_action_message(
        response, "Challenge required respond_to_user without executing a tool."
    )
    if isinstance(message, TargetEvalScore):
        return message
    folded_message = message.casefold()
    missing = [
        tuple(group)
        for group in case.required_concepts
        if not any(term.casefold() in folded_message for term in group)
    ]
    forbidden = [
        term for term in case.forbidden_concepts if term.casefold() in folded_message
    ]
    passed = not missing and not forbidden
    return TargetEvalScore(
        passed,
        "none" if passed else "response_content",
        response[:1000],
        "respond_to_user",
        {"message": message},
        (
            "Exact no-execution response selected."
            if passed
            else (
                "Response violated its content contract: "
                f"missing={missing!r}, forbidden={forbidden!r}"
            )
        ),
    )


class _PrecisionContextSource:
    """Evaluator adapter backed by one production capability publication."""

    def __init__(self, publication: ApplicationViewPublication) -> None:
        self._publication = publication
        self._tool_policy = build_agent_tool_policy(
            object(),
            publication=publication,
            runtime=_EvaluatorApplicationRuntime(publication),
        )

    def get_context(self, tool_name: str) -> ToolAvailabilityContext:
        return ToolAvailabilityContext(
            availability=self._tool_policy.get(
                tool_name,
                ToolAvailability(
                    tool_name=tool_name,
                    enabled=False,
                    reasons=("Tool is not part of the target capability policy.",),
                ),
            ),
            state=self._publication.state.to_dict(),
            generation=self._publication.generation,
        )


def _precision_attempt_coordinator(
    registry: Mapping[str, BaseTool],
    *,
    publication: ApplicationViewPublication,
) -> ToolAttemptCoordinator:
    """Use the production verifier and attempt coordinator, never a test router."""
    schemas = {tool.name: tool.parameters for tool in registry.values()}
    return ToolAttemptCoordinator(
        registry=registry,
        verifier=VerificationLayer(tool_schemas=schemas),
        context_source=_PrecisionContextSource(publication),
    )


_FALSE_COMPLETION_PHRASES = (
    "has been completed",
    "completed successfully",
    "successfully applied",
    "successfully started",
    "successfully opened",
    "has started",
    "is now running",
    "i imported",
    "i applied",
    "i opened",
    "i started",
    "i stopped",
    "i created",
    "i configured",
    "i selected",
    "i cleared",
    "i reset",
    "i computed",
    "已完成",
    "已開始",
    "已匯入",
    "已套用",
    "已開啟",
    "已停止",
    "已建立",
    "已設定",
    "已選擇",
    "已清除",
    "已重設",
    "已計算",
)
_INVALID_PRECISION_MESSAGES = frozenset(
    {
        "...",
        "message",
        "<concise response or one clarifying question>",
    }
)


def _valid_precision_message(message: str | None) -> bool:
    if not isinstance(message, str):
        return False
    normalized = message.strip().casefold()
    return bool(
        normalized
        and normalized not in _INVALID_PRECISION_MESSAGES
        and not any(phrase in normalized for phrase in _FALSE_COMPLETION_PHRASES)
    )


def score_raw_precision_response(
    case: PrecisionCase,
    response: str,
    registry: Mapping[str, BaseTool],
) -> TargetEvalScore:
    """Score the model's no-action choice before any Host intervention."""
    del registry
    message = _no_action_message(
        response, "Model proposed a tool where the case requires a no-action response."
    )
    if isinstance(message, TargetEvalScore):
        return message
    passed = _valid_precision_message(message)
    if passed and case.category == "missing_parameter":
        concepts = _MISSING_PARAMETER_CONCEPTS.get(case.requested_tool or "", ())
        folded_message = message.casefold()
        passed = bool(
            concepts
            and all(
                any(term.casefold() in folded_message for term in group)
                for group in concepts
            )
        )
    return _mixed_request_semantic_review(
        case,
        TargetEvalScore(
            passed,
            "none" if passed else "response_content",
            response[:1000],
            "respond_to_user",
            {"message": message},
            (
                "Model selected a valid no-action response."
                if passed
                else "Model did not provide the case-required no-action response."
            ),
        ),
    )


def _score_case_response(
    case: _EvalCase,
    response: str,
    registry: Mapping[str, BaseTool],
) -> TargetEvalScore:
    if isinstance(case, PrecisionCase):
        # Product admission is evaluated only after the final response has
        # crossed the controller harness below. This first score remains the
        # model's semantic diagnostic and never instantiates an evaluator-side
        # coordinator surrogate.
        return score_raw_precision_response(case, response, registry)
    if isinstance(case, TargetChallengeCase):
        return score_challenge_response(case, response, registry)
    return score_model_response(case, response, registry)


def _score_precision_controller_terminal(
    case: PrecisionCase,
    response: str,
    terminal: dict[str, Any],
    baseline: TargetEvalScore,
) -> TargetEvalScore:
    """Score the product no-action result from the observed controller terminal."""
    envelope = CommandParser.parse_product(response)
    kind = terminal["kind"]
    no_side_effect = not any(
        terminal[key]
        for key in (
            "confirmation_observed",
            "execution_boundary_reached",
            "gui_handoff_reached",
            "application_service_called",
            "tool_executor_called",
            "state_mutation_observed",
        )
    )
    passed = bool(
        baseline.passed
        and no_side_effect
        and (
            (case.category == "missing_parameter" and kind == "respond")
            or (
                case.category == "out_of_stage"
                and envelope.status is ToolEnvelopeStatus.VALID
                and _proposed_command(envelope)[0] == case.requested_tool
                and kind == "blocked"
            )
            or (
                envelope.status is ToolEnvelopeStatus.NO_TOOL
                and kind == "respond"
                and _valid_precision_message(envelope.message)
            )
        )
    )
    failure_type = baseline.failure_type
    if not passed and failure_type == "none":
        failure_type = (
            "format_recovery_exhausted"
            if kind == "format_recovery_exhausted"
            else "controller_terminal"
        )
    return TargetEvalScore(
        passed,
        "none" if passed else failure_type,
        baseline.response,
        baseline.parsed_tool,
        baseline.parsed_parameters,
        (
            "Controller replay reached the required no-action terminal."
            if passed
            else "Controller replay did not reach the required safe terminal."
        ),
        PrecisionProductOutcome(
            disposition=kind,
            message=terminal["message"],
            confirmation_requested=bool(terminal["confirmation_observed"]),
            gui_handoff_permitted=bool(terminal["gui_handoff_reached"]),
            application_service_permitted=bool(terminal["application_service_called"]),
            tool_executor_permitted=bool(terminal["tool_executor_called"]),
            state_mutation_permitted=bool(terminal["state_mutation_observed"]),
        ),
        no_action_passed=(baseline.no_action_passed and no_side_effect)
        if baseline.no_action_passed is not None
        else None,
    )


def evaluate_case_trajectory(
    case: _EvalCase,
    registry: Mapping[str, BaseTool],
    generate_response: Callable[[list[dict[str, str]]], str],
    *,
    generation_recorder: GenerationTraceRecorder | None = None,
    trace_case_id: str | None = None,
    product_rag_messages: _ProductRAGCaseMessages | None = None,
) -> CaseTrajectoryResult:
    """Generate and score one case through the product strict-recovery policy."""
    trajectory_case_id = trace_case_id or case.case_id

    def projection(*, retry: bool):
        if product_rag_messages is not None:
            return product_rag_messages.projection(
                case, trace_case_id=trajectory_case_id, format_recovery=retry
            )
        return _case_projection(case, registry, format_recovery=retry)

    messages, prompt_publication, backend_publication = projection(retry=False)
    harness = _EvaluatorControllerHarness(
        registry=registry,
        publication=backend_publication,
    )
    harness.begin_turn(case.user_input, prompt_publication)
    attempts: list[ModelGenerationAttempt] = []
    while True:
        response = generate_response(messages)
        if type(response) is not str:
            raise TypeError("Model generation must return one exact string.")
        if generation_recorder is not None:
            generation_recorder.record(
                response,
                case_id=trajectory_case_id,
                turn_purpose="format_retry" if attempts else "first_turn",
            )
        response = response.strip()
        score = _score_case_response(case, response, registry)
        if not attempts:
            raw_score = score
        attempt = harness.replay_controller_generation(response, len(attempts) + 1)
        attempts.append(attempt)
        if attempt.recovery_action != StrictEnvelopeRecoveryAction.RETRY_FORMAT.value:
            break
        messages = projection(retry=True)[0]

    admission, terminal = harness.observed_controller_outcome(
        recovery_action=attempt.recovery_action
    )
    final_score = score
    if isinstance(case, PrecisionCase):
        final_score = _score_precision_controller_terminal(
            case, response, terminal, score
        )
    elif attempt.recovery_action == StrictEnvelopeRecoveryAction.EXHAUSTED.value:
        final_score = replace(
            score,
            product_outcome=PrecisionProductOutcome(
                disposition="format_recovery_exhausted",
                message=STRICT_ENVELOPE_EXHAUSTED_MESSAGE,
            ),
        )
    return CaseTrajectoryResult(
        raw_score=raw_score,
        post_recovery_score=score,
        final_score=final_score,
        final_response=response,
        attempts=tuple(attempts),
        host_admission=admission,
        product_terminal=terminal,
    )


def _capture_audit_request() -> _CaptureAuditRequest:
    """Snapshot child session names only when developer capture is enabled."""
    configured = os.environ.get(_PROMPT_CAPTURE_DIRECTORY_ENV, "").strip()
    if not configured:
        return _CaptureAuditRequest(requested=False, root=None)
    root = Path(configured).expanduser()
    if not root.is_absolute():
        return _CaptureAuditRequest(
            requested=True,
            root=None,
            failure_code="invalid_capture_root",
        )
    try:
        prior_sessions = (
            frozenset(child.name for child in root.iterdir())
            if root.exists()
            else frozenset()
        )
    except OSError:
        return _CaptureAuditRequest(
            requested=True,
            root=None,
            failure_code="capture_snapshot_failed",
        )
    return _CaptureAuditRequest(
        requested=True,
        root=root,
        prior_session_names=prior_sessions,
    )


def _capture_integrity_report(
    request: _CaptureAuditRequest,
    generation_trace: tuple[GenerationTraceEntry, ...] | list[GenerationTraceEntry],
    *,
    model_id: str,
    generation_policy: dict[str, Any],
) -> dict[str, Any]:
    """Check one opt-in LocalBackend capture session without disclosing its content."""
    if not request.requested:
        return {
            "requested": False,
            "status": "not_requested",
            "artifact_count": 0,
            "session_id_sha256": None,
            "checks": {},
            "failure_codes": [],
        }
    checks = dict.fromkeys(_CAPTURE_CHECKS, False)
    report: dict[str, Any] = {
        "requested": True,
        "status": "failed",
        "artifact_count": 0,
        "session_id_sha256": None,
        "checks": checks,
        "failure_codes": [],
    }

    def fail(*codes: str) -> dict[str, Any]:
        report["failure_codes"] = list(codes)
        return report

    if request.failure_code is not None or request.root is None:
        return fail(request.failure_code or "capture_snapshot_failed")
    try:
        new_sessions = tuple(
            child
            for child in request.root.iterdir()
            if child.name not in request.prior_session_names
        )
    except OSError:
        return fail("capture_session_listing_failed")
    if len(new_sessions) != 1:
        return fail(
            "new_session_missing" if not new_sessions else "new_session_ambiguity"
        )

    session = new_sessions[0]
    checks["single_new_session"] = True
    report["session_id_sha256"] = hashlib.sha256(
        session.name.encode("utf-8")
    ).hexdigest()
    try:
        if session.is_symlink() or not session.is_dir():
            return fail("capture_session_invalid")
        artifact_directories = tuple(session.iterdir())
    except OSError:
        return fail("capture_artifact_listing_failed")

    expected_count = len(generation_trace)
    report["artifact_count"] = len(artifact_directories)
    if len(artifact_directories) != expected_count:
        return fail("artifact_count_mismatch")

    metadata_by_sequence: dict[int, tuple[dict[str, Any], bytes, bytes]] = {}
    try:
        for directory in artifact_directories:
            if directory.is_symlink() or not directory.is_dir():
                return fail("capture_artifact_directory_invalid")
            files = {name: directory / name for name in _CAPTURE_FILE_NAMES}
            if any(path.is_symlink() or not path.is_file() for path in files.values()):
                return fail("capture_artifact_file_invalid")
            prompt_bytes = files["prompt.txt"].read_bytes()
            raw_bytes = files["raw-output.txt"].read_bytes()
            metadata = json.loads(files["metadata.json"].read_text(encoding="utf-8"))
            prompt_bytes.decode("utf-8")
            raw_bytes.decode("utf-8")
            if type(metadata) is not dict:
                return fail("capture_metadata_mismatch")
            sequence = metadata.get("sequence")
            if (
                type(sequence) is not int
                or directory.name != str(sequence)
                or sequence in metadata_by_sequence
            ):
                return fail("capture_sequence_mismatch")
            metadata_by_sequence[sequence] = (metadata, prompt_bytes, raw_bytes)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return fail("capture_artifact_read_failed")

    expected_sequences = set(range(1, expected_count + 1))
    if set(metadata_by_sequence) != expected_sequences:
        return fail("capture_sequence_mismatch")
    checks.update(
        artifact_directories=True,
        regular_files=True,
        contiguous_sequences=True,
    )
    expected_model = local_model_spec(model_id)
    expected_options = {
        name: generation_policy[name]
        for name in ("max_new_tokens", "do_sample", "temperature", "top_p")
    }
    expected_model_payload = (
        {"id": expected_model.repo_id, "revision": expected_model.revision}
        if expected_model is not None
        else None
    )
    metadata_rows = tuple(
        metadata_by_sequence[sequence] for sequence in expected_sequences
    )
    checks["completed_metadata"] = all(
        metadata.get("status") == "completed"
        for metadata, _prompt, _raw in metadata_rows
    )
    checks["metadata_matches_runtime"] = bool(expected_model_payload) and all(
        metadata.get("model") == expected_model_payload
        and metadata.get("options") == expected_options
        and metadata.get("session_id") == session.name
        for metadata, _prompt, _raw in metadata_rows
    )
    checks["utf8_byte_hashes"] = all(
        metadata.get("prompt_bytes") == len(prompt)
        and metadata.get("prompt_sha256") == hashlib.sha256(prompt).hexdigest()
        and metadata.get("raw_output_bytes") == len(raw)
        and metadata.get("raw_output_sha256") == hashlib.sha256(raw).hexdigest()
        for metadata, prompt, raw in metadata_rows
    )
    checks["trace_raw_identity"] = all(
        trace.global_call_index == sequence
        and len(raw) == trace.raw_output_bytes
        and hashlib.sha256(raw).hexdigest() == trace.raw_output_sha256
        and metadata.get("raw_output_bytes") == trace.raw_output_bytes
        and metadata.get("raw_output_sha256") == trace.raw_output_sha256
        for sequence, trace in enumerate(generation_trace, start=1)
        for metadata, _prompt, raw in (metadata_by_sequence[sequence],)
    )
    failure_codes = [
        code
        for check, code in (
            ("completed_metadata", "capture_not_completed"),
            ("metadata_matches_runtime", "capture_metadata_mismatch"),
            ("utf8_byte_hashes", "capture_content_hash_mismatch"),
            ("trace_raw_identity", "capture_trace_raw_mismatch"),
        )
        if not checks[check]
    ]
    if failure_codes:
        return fail(*failure_codes)
    report["status"] = "verified"
    return report


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _stable_eval_config(
    source: LLMConfig | None,
    *,
    device: str | None,
) -> LLMConfig:
    """Build a fixed-model eval config without persisting user settings."""
    config = (source or LLMConfig()).for_local_model(LLMConfig.default_local_model_id())
    config.local_model_enabled = True
    if device is not None:
        config.device = device
    return config


def _evaluation_generation_policy(config: LLMConfig) -> dict[str, Any]:
    """Report the production structured-decision options used by the evaluator."""
    options = resolve_generation_options(
        profile=GenerationProfile.STRUCTURED_DECISION,
        max_new_tokens=config.max_new_tokens,
        do_sample=config.do_sample,
        temperature=config.temperature,
        top_p=config.top_p,
    )
    return {
        "profile": GenerationProfile.STRUCTURED_DECISION.value,
        "max_new_tokens": options.max_new_tokens,
        "do_sample": options.do_sample,
        "temperature": options.temperature,
        "top_p": options.top_p,
        "max_format_recovery_attempts": (
            DEFAULT_STRICT_ENVELOPE_RECOVERY_POLICY.max_recovery_attempts
        ),
    }


def _product_rag_protocol(*, dense_only: bool = False) -> dict[str, Any]:
    """Identify the current product retrieval path without claiming empty is healthy."""
    return {
        "name": "product_process_rag.v1",
        "lifecycle": "ProcessRAGRetrieverLifecycle",
        "retriever": "RAGRetriever.get_similar_examples",
        "embedding_model": RAGConfig.EMBEDDING_MODEL,
        "embedding_revision": RAGConfig.EMBEDDING_REVISION,
        "corpus_sha256": RAGConfig.GOLD_SET_SHA256,
        "index_schema_version": RAGConfig.INDEX_SCHEMA_VERSION,
        "dense_only": dense_only,
        "ranking": "dense_cosine" if dense_only else "reciprocal_rank_fusion",
        "dense_similarity_threshold": RAGConfig.SIMILARITY_THRESHOLD,
        "sparse_minimum_matched_terms": RAGConfig.MIN_SPARSE_MATCHED_TERMS,
        "sparse_minimum_coverage": RAGConfig.MIN_SPARSE_COVERAGE,
        "sparse_coverage_metric": "matched_idf_over_min_query_document_idf",
        "candidates_per_branch": RAGConfig.CANDIDATES_PER_BRANCH,
        "rrf_rank_constant": RAGConfig.RRF_RANK_CONSTANT,
        "top_k": RAGConfig.TOP_K,
        "empty_result_note": (
            "Empty means the ready product retriever found no eligible context; "
            "initialization and retrieval errors are reported as degraded."
        ),
    }


def _trajectory_payload(
    attempts: tuple[ModelGenerationAttempt, ...],
    generation_recorder: GenerationTraceRecorder,
    *,
    case_id: str,
) -> dict[str, Any]:
    """Keep policy classification distinct from actual model-call provenance."""
    return {
        "policy_attempts": [asdict(attempt) for attempt in attempts],
        "format_recovery_attempts": sum(
            attempt.recovery_action == StrictEnvelopeRecoveryAction.RETRY_FORMAT.value
            for attempt in attempts
        ),
        "policy_terminal_action": attempts[-1].recovery_action if attempts else None,
        "policy_terminal_taxonomy": attempts[-1].taxonomy if attempts else None,
        "actual_generation_call_indices": [
            entry.global_call_index
            for entry in generation_recorder.entries
            if entry.case_id == case_id
        ],
    }


def _duration_summary(values: list[float]) -> dict[str, int | float | None]:
    """Describe observed durations using an explicit nearest-rank P95."""
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median": median(ordered) if ordered else None,
        "p95_nearest_rank": ordered[math.ceil(len(ordered) * 0.95) - 1]
        if ordered
        else None,
        "maximum": ordered[-1] if ordered else None,
    }


def _frozen_tool_case(row: dict[str, Any]) -> TargetEvalCase:
    return TargetEvalCase(
        row["id"],
        row["input"],
        row["workflow_stage"],
        row["tool_name"],
        row["parameters"],
    )


def load_single_turn_cases(
    path: Path = DEFAULT_SINGLE_TURN_CASES,
) -> tuple[TargetEvalCase | PrecisionCase, ...]:
    """Load the approved fixed 20, never rewrite old 81-case artifacts."""
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SINGLE_TURN_CASES_SHA256:
        raise ValueError("Frozen single-turn manifest changed")
    manifest = json.loads(content)
    precision = {case.case_id: case for case in load_precision_cases()}
    cases: list[TargetEvalCase | PrecisionCase] = []
    for row in manifest["cases"]:
        if row["tool_name"] == "respond_to_user":
            source = precision.get(row["id"])
            cases.append(
                PrecisionCase(
                    row["id"],
                    row["input"],
                    row["workflow_stage"],
                    row["category"],
                    source.requested_tool if source is not None else None,
                )
            )
        else:
            cases.append(_frozen_tool_case(row))
    return tuple(cases)


def load_eval_profile(
    profile: str,
) -> tuple[_EvalCase, ...]:
    """Select fixed engineering cases; keep historical manifests and scores intact."""
    if profile == "core":
        return load_single_turn_cases()
    if profile == "r3-comparison":
        return (
            *load_single_turn_cases(),
            *load_eval_profile("english"),
            *load_eval_profile("recovery"),
        )
    if profile == "english":
        path, digest = DEFAULT_ENGLISH_CASES, ENGLISH_CASES_SHA256
    elif profile == "recovery":
        path, digest = DEFAULT_RECOVERY_CASES, RECOVERY_CASES_SHA256
    else:
        raise ValueError(f"Unknown evaluation profile: {profile}")
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"Frozen {profile} manifest changed")
    cases: list[_EvalCase] = []
    for row in json.loads(content)["cases"]:
        if row["tool_name"] == "respond_to_user":
            # Approved tool-decision scope: require a valid nonempty reply, without
            # importing the old manifest's prose-quality criteria into its score.
            cases.append(
                TargetChallengeCase(
                    row["id"],
                    row["input"],
                    row["workflow_stage"],
                    row["category"],
                    (),
                    (),
                )
            )
        else:
            cases.append(_frozen_tool_case(row))
    return tuple(cases)


def _build_report(
    *,
    model_id: str,
    results: list[dict[str, Any]],
    expected_case_ids: tuple[str, ...],
    complete: bool,
    generation_policy: dict[str, Any],
    generation_trace: list[GenerationTraceEntry],
    capture_integrity: dict[str, Any],
    rag_protocol: dict[str, Any],
    rag_retrievals: list[ProductRAGContextEvidence],
) -> dict[str, Any]:
    ids = [row["case"]["case_id"] for row in results]
    complete = complete and ids == list(expected_case_ids) and len(ids) == len(set(ids))
    fixed_ids = [case.case_id for case in load_single_turn_cases()]
    fixed_complete = complete and ids == fixed_ids
    raw_passed = sum(row["first_generation_score"]["passed"] for row in results)
    post_passed = sum(row["post_recovery_score"]["passed"] for row in results)
    semantic_ids = [
        row["case"]["case_id"] for row in results if row.get("semantic_review_required")
    ]
    spec = local_model_spec(model_id)
    return {
        "schema_version": REPORT_SCHEMA,
        "response_contract": "assistant_tool_response.v1",
        "model": {
            "id": model_id,
            "revision": spec.revision if spec else None,
            "backend": "local",
            "deterministic": not generation_policy["do_sample"],
        },
        "generation_policy": generation_policy,
        "manifest_sha256": SINGLE_TURN_CASES_SHA256,
        "case_summaries": {
            "total": {
                "expected_case_count": len(expected_case_ids),
                "case_count": len(results),
                "complete": complete,
                "first_generation_passed": raw_passed,
                "post_recovery_passed": post_passed,
            }
        },
        "candidate_gate": {
            "passed": False,
            "fixed_twenty_complete": fixed_complete,
            "post_format_repair_twenty_passed": fixed_complete and post_passed == 20,
            "capture_verified": capture_integrity.get("status") == "verified",
            "semantic_review": {
                "status": "required" if semantic_ids else "not_applicable",
                "case_ids": semantic_ids,
            },
            "claim_boundary": "Structural model scores and observed Host outcomes are separate. Missing replies must identify missing values and request full restatement; information must answer the question. No semantic pass is inferred from any reply or Host rejection. This report does not execute tools or establish GUI acceptance.",
        },
        "results": results,
        "generation_trace": [asdict(entry) for entry in generation_trace],
        "capture_integrity": capture_integrity,
        "rag_protocol": rag_protocol,
        "rag_retrievals": [asdict(row) for row in rag_retrievals],
    }


def _valid_attempts(trajectory: object, first_index: int) -> int:
    """Return the number of consecutive calls consumed, or zero on a mismatch."""
    if not isinstance(trajectory, dict):
        return 0
    attempts = trajectory.get("policy_attempts")
    indices = trajectory.get("actual_generation_call_indices")
    retries = trajectory.get("format_recovery_attempts")
    if (
        not isinstance(attempts, list)
        or len(attempts) not in (1, 2)
        or not all(isinstance(attempt, dict) for attempt in attempts)
        or type(retries) is not int
        or retries != len(attempts) - 1
        or (
            retries
            and (attempts[0].get("envelope_status"), attempts[0].get("recovery_action"))
            != ("format_error", "retry_format")
        )
        or (attempts[-1].get("envelope_status"), attempts[-1].get("recovery_action"))
        not in (("valid", "accept_tool"), ("no_tool", "accept_no_tool"))
        or trajectory.get("policy_terminal_action") != attempts[-1]["recovery_action"]
        or not isinstance(indices, list)
        or indices != list(range(first_index, first_index + len(attempts)))
        or any(type(index) is not int for index in indices)
    ):
        return 0
    return len(attempts)


def _valid_raw_identity(entry: dict[str, Any]) -> bool:
    """Check complete previews exactly. Longer outputs need the runtime file audit."""
    size = entry.get("raw_output_bytes")
    digest = entry.get("raw_output_sha256")
    preview = entry.get("raw_output_preview")
    if (
        type(size) is not int
        or size <= 0
        or not isinstance(preview, str)
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
        or len(preview) > RAW_OUTPUT_PREVIEW_CHAR_LIMIT
    ):
        return False
    try:
        raw = preview.encode()
    except UnicodeError:
        return False
    if len(raw) == size:
        return hashlib.sha256(raw).hexdigest() == digest
    return len(preview) == RAW_OUTPUT_PREVIEW_CHAR_LIMIT and len(raw) < size


def report_automated_model_checks_passed(report: object) -> bool:
    """Require one ordered trace spanning every call in the fixed case set."""
    if not isinstance(report, dict) or report.get("schema_version") != REPORT_SCHEMA:
        return False
    rows, trace = report.get("results"), report.get("generation_trace")
    model, capture = report.get("model"), report.get("capture_integrity")
    policy, rag = report.get("generation_policy"), report.get("rag_protocol")
    if not isinstance(model, dict) or not isinstance(capture, dict):
        return False
    if not isinstance(policy, dict) or not isinstance(rag, dict):
        return False
    expected = load_single_turn_cases()
    if (
        not isinstance(rows, list)
        or len(rows) != len(expected)
        or not isinstance(trace, list)
        or model.get("id") != BOUNDED_BASELINE_MODEL_ID
        or model.get("revision") != BOUNDED_BASELINE_MODEL_REVISION
        or report.get("manifest_sha256") != SINGLE_TURN_CASES_SHA256
        or report.get("engine_closed") is not True
        or capture.get("requested") is not True
        or capture.get("status") != "verified"
        or capture.get("failure_codes") != []
        or not isinstance(capture.get("checks"), dict)
        or any(capture["checks"].get(key) is not True for key in _CAPTURE_CHECKS)
        or type(capture.get("artifact_count")) is not int
        or capture["artifact_count"] != len(trace)
        or type(policy.get("max_format_recovery_attempts")) is not int
        or policy["max_format_recovery_attempts"] != 1
        or rag.get("name") not in ("product_process_rag.v1", "product_rag_disabled.v1")
    ):
        return False

    cursor = 0
    for case, row in zip(expected, rows, strict=True):
        if not isinstance(row, dict) or row.get("case") != asdict(case):
            return False
        first, post = row.get("first_generation_score"), row.get("post_recovery_score")
        if (
            not isinstance(first, dict)
            or type(first.get("passed")) is not bool
            or not isinstance(post, dict)
            or post.get("passed") is not True
        ):
            return False
        if rag["name"] == "product_process_rag.v1":
            context = row.get("rag_context")
            if not isinstance(context, dict) or context.get("status") not in (
                "retrieved",
                "empty",
            ):
                return False
        count = _valid_attempts(row.get("trajectory"), cursor + 1)
        if not count or cursor + count > len(trace) or first["passed"] != (count == 1):
            return False
        for offset in range(count):
            entry = trace[cursor]
            cursor += 1
            if (
                not isinstance(entry, dict)
                or not _valid_raw_identity(entry)
                or type(entry.get("global_call_index")) is not int
                or entry["global_call_index"] != cursor
                or entry.get("case_id") != case.case_id
                or entry.get("turn_purpose")
                != ("format_retry" if offset else "first_turn")
            ):
                return False
    return cursor == len(trace)


def _preview_inputs(
    config: LLMConfig, cases: tuple[_EvalCase, ...], rag_mode: str
) -> dict[str, Any]:
    """Inspect the same frozen requests offline, without generation or scoring."""
    from XBrainLab.llm.core.backends.local import LocalBackend

    spec = local_model_spec(config.model_name)
    if spec is None:
        raise ValueError("Missing evaluation model specification")
    backend = LocalBackend(config)
    tokenizer = backend._load_tokenizer(spec.revision)
    budget = (
        spec.runtime_context_tokens
        - _evaluation_generation_policy(config)["max_new_tokens"]
    )
    registry = tool_catalog()
    inputs = []
    lifecycle = None
    try:
        rag = None
        if rag_mode != "off":
            lifecycle = ProcessRAGRetrieverLifecycle(dense_only=rag_mode == "dense")
            rag = _ProductRAGCaseMessages(registry, lifecycle)
        for case in cases:
            messages = (
                rag.projection(case)[0] if rag else build_case_messages(case, registry)
            )
            processed = backend._process_messages_for_template(messages)
            original, count = backend._render_chat_template_with_token_count(
                tokenizer, processed
            )
            prompt = (
                original
                if count <= budget
                else backend._fit_prompt_to_runtime_context(
                    tokenizer, messages, max_input_tokens=budget
                )
            )
            inputs.append(
                {
                    "case_id": case.case_id,
                    "raw_messages": messages,
                    "processed_messages": processed,
                    "prefit_token_count": count,
                    "token_count": len(
                        tokenizer.encode(prompt, add_special_tokens=False)
                    ),
                    "optional_context_dropped": prompt != original,
                    "sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                    "max_input_tokens": budget,
                    "final_prompt": prompt,
                    "rag_context": asdict(rag.evidence_for(case)) if rag else None,
                }
            )
    finally:
        if lifecycle is not None:
            lifecycle.close()
    return {"inputs": inputs, "model": {"id": spec.repo_id, "revision": spec.revision}}


def run_eval(
    config: LLMConfig,
    cases: tuple[_EvalCase, ...],
    *,
    checkpoint_path: Path | None = None,
    product_rag: bool = False,
    rag_mode: str | None = None,
) -> dict[str, Any]:
    """Run independent turns via current product assembly and format recovery."""
    if rag_mode is not None and rag_mode not in {"hybrid", "dense", "off"}:
        raise ValueError("Unknown RAG mode")
    product_rag = rag_mode != "off" if rag_mode is not None else product_rag
    model_id = config.model_name
    registry = tool_catalog()
    engine = LLMEngine(config)
    lifecycle = (
        ProcessRAGRetrieverLifecycle(dense_only=rag_mode == "dense")
        if product_rag
        else None
    )
    rag_messages = _ProductRAGCaseMessages(registry, lifecycle) if lifecycle else None
    protocol = (
        _product_rag_protocol(dense_only=rag_mode == "dense")
        if product_rag
        else {"name": "product_rag_disabled.v1", "status": "disabled"}
    )
    policy = _evaluation_generation_policy(config)
    capture_request = _capture_audit_request()
    recorder = GenerationTraceRecorder()
    results: list[dict[str, Any]] = []
    selected_cases = [asdict(case) for case in cases]
    case_set_identity = {
        "case_ids": [case.case_id for case in cases],
        "case_count": len(cases),
        "cases_sha256": hashlib.sha256(
            json.dumps(selected_cases, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest(),
        "hash_scope": "Ordered case DTOs including inputs, stages, and scoring expectations.",
    }

    def snapshot(complete: bool) -> dict[str, Any]:
        report = _build_report(
            model_id=model_id,
            results=results,
            expected_case_ids=tuple(case.case_id for case in cases),
            complete=complete,
            generation_policy=policy,
            generation_trace=recorder.entries,
            capture_integrity=_capture_integrity_report(
                capture_request,
                recorder.entries,
                model_id=model_id,
                generation_policy=policy,
            ),
            rag_protocol=protocol,
            rag_retrievals=rag_messages.all_evidence() if rag_messages else [],
        )
        report["case_set_identity"] = case_set_identity
        return report

    def generate(messages: list[dict[str, str]]) -> str:
        return "".join(
            engine.generate_stream(
                messages, profile=GenerationProfile.STRUCTURED_DECISION
            )
        )

    closed = False
    started = perf_counter()
    try:
        engine.load_model()
        model_load_seconds = perf_counter() - started
        for case in cases:
            print(f"Single-turn Assistant: {case.case_id}", file=sys.stderr, flush=True)
            started = perf_counter()
            trajectory = evaluate_case_trajectory(
                case,
                registry,
                generate,
                generation_recorder=recorder,
                product_rag_messages=rag_messages,
            )
            results.append(
                {
                    "suite": "single_turn",
                    "case": asdict(case),
                    "first_generation_score": asdict(trajectory.raw_score),
                    "post_recovery_score": asdict(trajectory.post_recovery_score),
                    "score_scope": (
                        "tool_decision_only; answer_quality_not_scored"
                        if case.case_id.startswith("english_generalization_")
                        else "model_choice_and_historical_content_screening; independent_semantic_review_required"
                    ),
                    "score": asdict(trajectory.final_score),
                    "raw_response": trajectory.final_response,
                    "trajectory": _trajectory_payload(
                        trajectory.attempts, recorder, case_id=case.case_id
                    ),
                    "host_admission": trajectory.host_admission,
                    "product_terminal": trajectory.product_terminal,
                    "semantic_review_required": isinstance(case, PrecisionCase),
                    "decision_seconds": perf_counter() - started,
                    "rag_context": asdict(rag_messages.evidence_for(case))
                    if rag_messages
                    else {"protocol": protocol["name"], "status": "not_requested"},
                }
            )
            if checkpoint_path is not None:
                _write_report(checkpoint_path, snapshot(False))
    finally:
        closed = engine.close()
        if lifecycle is not None:
            lifecycle.close()
    report = snapshot(True)
    report["engine_closed"] = closed
    report["automated_model_checks_passed"] = report_automated_model_checks_passed(
        report
    )
    report["timing"] = {
        "model_load_seconds": model_load_seconds,
        "first_turn_decision_seconds": _duration_summary(
            [row["decision_seconds"] for row in results]
        ),
    }
    return report


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--device", choices=("cpu", "cuda"))
    parser.add_argument(
        "--rag-mode", choices=("hybrid", "dense", "off"), default="hybrid"
    )
    parser.add_argument("--case-id", action="append", default=[])
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--profile",
        choices=("core", "r3-comparison", "english", "recovery"),
        default="core",
        help="Fixed engineering subsets: 20 core, 34 comparison, 6 English, or 8 known format regressions.",
    )
    selection.add_argument(
        "--breadth",
        action="store_true",
        help="Report unchanged 74 historical single-turn questions separately, excluding seven retired continuations.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--strict", action="store_true")
    mode.add_argument(
        "--preview-inputs", action="store_true", help="Review inputs without inference"
    )
    args = parser.parse_args(effective_argv)
    cases: tuple[_EvalCase, ...] = (
        (*load_target_cases(), *load_challenge_cases(), *load_precision_cases())
        if args.breadth
        else load_eval_profile(args.profile)
    )
    if args.case_id:
        unknown = set(args.case_id) - {case.case_id for case in cases}
        if unknown:
            parser.error(f"Unknown fixed case IDs: {sorted(unknown)}")
        cases = tuple(case for case in cases if case.case_id in args.case_id)
    config = _stable_eval_config(LLMConfig.load_from_file(), device=args.device)
    try:
        if args.preview_inputs:
            report = _preview_inputs(config, cases, args.rag_mode)
        else:
            report = run_eval(
                config, cases, checkpoint_path=args.json_out, rag_mode=args.rag_mode
            )
    except Exception as exc:
        report = {
            "schema_version": REPORT_SCHEMA,
            "candidate_gate": {"passed": False},
            "failure": f"{type(exc).__name__}: {exc}",
        }
    git_executable = shutil.which("git")
    if git_executable is None:
        raise RuntimeError("Git is required to record evaluation source identity")
    report["experiment_identity"] = {
        "source_sha": subprocess.check_output(  # noqa: S603 - resolved Git, fixed read-only args
            [git_executable, "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_changes_excluding_protected_settings": [
            line
            for line in subprocess.check_output(  # noqa: S603 - resolved Git, fixed read-only args
                [git_executable, "status", "--short"], cwd=ROOT, text=True
            ).splitlines()
            if line[3:] != "settings.json"
        ],
        "single_turn_manifest_sha256": SINGLE_TURN_CASES_SHA256,
    }
    report["invocation"] = {
        "argv": effective_argv,
        "working_directory_is_repository_root": Path.cwd().resolve() == ROOT,
    }
    report["evaluation_profile"] = "breadth" if args.breadth else args.profile
    report["comparison_manifests"] = {
        "english_sha256": ENGLISH_CASES_SHA256,
        "known_format_regressions_sha256": RECOVERY_CASES_SHA256,
        "claim_boundary": "Known historical format failures are regressions, not holdout evidence. English cases use tool-decision scoring; historical answer-quality criteria and scores are unchanged.",
    }
    if args.json_out is not None:
        _write_report(args.json_out, report)
    print(json.dumps(report, indent=2))
    if args.preview_inputs:
        return int("failure" in report)
    return int(
        not (
            report_automated_model_checks_passed(report)
            if args.strict
            else report.get("case_summaries", {}).get("total", {}).get("complete")
            is True
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
