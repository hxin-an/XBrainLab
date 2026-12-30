"""Single policy owner for Assistant runtime launch selection."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum

from XBrainLab.chat_contract import WORKSTATION_UNAVAILABLE_MESSAGE
from XBrainLab.llm.core.backends.workstation import normalize_url, validate_model_id
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.model_catalog import local_model_policy_error


class AssistantRuntimeBackend(str, Enum):
    """Backends supported by the product Assistant runtime."""

    LOCAL = "local"
    WORKSTATION = "workstation"


class AssistantRuntimeSelectionOutcome(str, Enum):
    """How the concrete launch model relates to the requested model."""

    EXACT = "exact"


class AssistantRuntimeSelectionFailureCode(str, Enum):
    """Typed reasons why a launch request cannot produce a launch spec."""

    UNKNOWN_BACKEND = "unknown_backend"
    UNKNOWN_MODEL = "unknown_model"
    RUNTIME_DISABLED = "runtime_disabled"
    RUNTIME_UNAVAILABLE = "runtime_unavailable"


@dataclass(frozen=True)
class AssistantRuntimeSelectionFailure:
    """Fail-closed result for an invalid or unavailable launch request."""

    code: AssistantRuntimeSelectionFailureCode
    message: str
    requested_backend_id: str
    requested_model_id: str


@dataclass(frozen=True)
class AssistantRuntimeSettingsSnapshot:
    """Immutable model-independent settings captured at resolution time."""

    device: str
    max_new_tokens: int
    timeout: int
    temperature: float
    top_p: float
    do_sample: bool
    load_in_4bit: bool
    cache_dir: str
    local_model_enabled: bool
    workstation_url: str = ""
    workstation_api_key: str = field(default="", repr=False)

    @classmethod
    def from_config(cls, config: LLMConfig) -> AssistantRuntimeSettingsSnapshot:
        """Freeze settings needed to construct the selected runtime."""
        return cls(
            device="workstation"
            if config.inference_mode == "workstation"
            else str(config.device),
            max_new_tokens=int(config.max_new_tokens),
            timeout=int(config.timeout),
            temperature=float(config.temperature),
            top_p=float(config.top_p),
            do_sample=bool(config.do_sample),
            load_in_4bit=bool(config.load_in_4bit),
            cache_dir=str(config.cache_dir),
            local_model_enabled=bool(config.local_model_enabled),
            workstation_url=config.workstation_url
            if config.inference_mode == "workstation"
            else "",
            workstation_api_key=config.workstation_api_key
            if config.inference_mode == "workstation"
            else "",
        )

    def build_config(self, model_id: str) -> LLMConfig:
        """Build an isolated mutable engine config for one exact model."""
        return LLMConfig(
            model_name=model_id,
            device=self.device,
            max_new_tokens=self.max_new_tokens,
            timeout=self.timeout,
            temperature=self.temperature,
            top_p=self.top_p,
            do_sample=self.do_sample,
            load_in_4bit=self.load_in_4bit,
            cache_dir=self.cache_dir,
            inference_mode="workstation" if self.workstation_url else "local",
            workstation_url=self.workstation_url,
            workstation_api_key=self.workstation_api_key,
            local_model_enabled=self.local_model_enabled,
        )


@dataclass(frozen=True)
class AssistantRuntimeLaunchSpec:
    """Exact immutable input consumed by controller and worker startup."""

    backend: AssistantRuntimeBackend
    requested_backend_id: str
    requested_model_id: str
    model_id: str
    outcome: AssistantRuntimeSelectionOutcome
    selection_detail: str
    settings: AssistantRuntimeSettingsSnapshot
    device_fallback_reason: str = field(default="", kw_only=True)
    # Zero means untagged. The lifecycle tags the copy it dispatches.
    activation_id: int = field(default=0, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.activation_id) is not int or self.activation_id < 0:
            raise ValueError("activation id must be a non-negative integer")

    @property
    def backend_mode(self) -> str:
        return self.backend.value

    @property
    def execution_device(self) -> str:
        """Return the effective device frozen into this exact launch."""
        return self.settings.device

    def build_config(self) -> LLMConfig:
        """Build an engine config fixed to this resolved model selection."""
        return self.settings.build_config(self.model_id)


@dataclass(frozen=True)
class AssistantRuntimeLaunchResolution:
    """Exactly one launch spec or typed failure from the resolver."""

    launch_spec: AssistantRuntimeLaunchSpec | None = None
    failure: AssistantRuntimeSelectionFailure | None = None

    def __post_init__(self) -> None:
        if (self.launch_spec is None) == (self.failure is None):
            raise ValueError("Runtime resolution requires one spec or one failure.")

    @property
    def available(self) -> bool:
        return self.launch_spec is not None


class AssistantRuntimeLaunchResolver:
    """Resolve one exact backend/model request without catalog fallback."""

    def resolve(
        self,
        config: LLMConfig,
        *,
        requested_backend_id: str | None = None,
        requested_model_id: str | None = None,
    ) -> AssistantRuntimeLaunchResolution:
        """Return an immutable launch spec or a typed fail-closed result."""
        backend_id = str(
            config.inference_mode
            if requested_backend_id is None
            else requested_backend_id
        ).strip()
        model_id = str(
            config.model_name if requested_model_id is None else requested_model_id
        ).strip()

        if backend_id == "workstation" and config.inference_mode == "workstation":
            try:
                normalize_url(config.workstation_url)
                validate_model_id(model_id)
            except ValueError:
                return self._failure(
                    AssistantRuntimeSelectionFailureCode.RUNTIME_UNAVAILABLE,
                    WORKSTATION_UNAVAILABLE_MESSAGE,
                    backend_id=backend_id,
                    model_id="",
                )
            if not config.local_model_enabled:
                return self._failure(
                    AssistantRuntimeSelectionFailureCode.RUNTIME_DISABLED,
                    "Assistant is disabled. Enable it in Assistant Settings.",
                    backend_id=backend_id,
                    model_id=model_id,
                )
            return AssistantRuntimeLaunchResolution(
                launch_spec=AssistantRuntimeLaunchSpec(
                    backend=AssistantRuntimeBackend.WORKSTATION,
                    requested_backend_id=backend_id,
                    requested_model_id=model_id,
                    model_id=model_id,
                    outcome=AssistantRuntimeSelectionOutcome.EXACT,
                    selection_detail="Workstation",
                    settings=AssistantRuntimeSettingsSnapshot.from_config(config),
                )
            )

        if (
            backend_id.lower() != AssistantRuntimeBackend.LOCAL.value
            or config.inference_mode == "workstation"
        ):
            return self._failure(
                AssistantRuntimeSelectionFailureCode.UNKNOWN_BACKEND,
                (
                    f"Unknown assistant backend {backend_id!r}. "
                    "Choose Local or Workstation in Assistant Settings."
                ),
                backend_id=backend_id,
                model_id=model_id,
            )

        policy_error = local_model_policy_error(model_id)
        if policy_error is not None:
            return self._failure(
                AssistantRuntimeSelectionFailureCode.UNKNOWN_MODEL,
                policy_error,
                backend_id=backend_id,
                model_id=model_id,
            )

        if not config.local_model_enabled:
            return self._failure(
                AssistantRuntimeSelectionFailureCode.RUNTIME_DISABLED,
                (
                    "Local assistant runtime is disabled. Enable it in assistant "
                    "settings when you want to use the local model."
                ),
                backend_id=backend_id,
                model_id=model_id,
            )

        try:
            status = config.inspect_local_backend(model_id)
        except Exception as exc:
            return self._failure(
                AssistantRuntimeSelectionFailureCode.RUNTIME_UNAVAILABLE,
                (
                    "Local runtime readiness check failed for requested model "
                    f"{model_id}: {exc!s}"
                ),
                backend_id=backend_id,
                model_id=model_id,
            )

        if not status.ready:
            unavailable_detail = " ".join(str(status.message or "").split())
            message = f"Requested local model {model_id} is unavailable."
            if unavailable_detail:
                message = f"{message} {unavailable_detail}"
            return self._failure(
                AssistantRuntimeSelectionFailureCode.RUNTIME_UNAVAILABLE,
                message,
                backend_id=backend_id,
                model_id=model_id,
            )

        settings = AssistantRuntimeSettingsSnapshot.from_config(config)
        normalized_fallback_reason = " ".join(
            str(status.cpu_fallback_reason or "").split()
        )
        if normalized_fallback_reason:
            settings = replace(
                settings,
                device="cpu",
                load_in_4bit=False,
            )

        return AssistantRuntimeLaunchResolution(
            launch_spec=AssistantRuntimeLaunchSpec(
                backend=AssistantRuntimeBackend.LOCAL,
                requested_backend_id=backend_id,
                requested_model_id=model_id,
                model_id=model_id,
                outcome=AssistantRuntimeSelectionOutcome.EXACT,
                selection_detail=" ".join(str(status.message or "").split()),
                settings=settings,
                device_fallback_reason=normalized_fallback_reason,
            )
        )

    @staticmethod
    def _failure(
        code: AssistantRuntimeSelectionFailureCode,
        message: str,
        *,
        backend_id: str,
        model_id: str,
    ) -> AssistantRuntimeLaunchResolution:
        return AssistantRuntimeLaunchResolution(
            failure=AssistantRuntimeSelectionFailure(
                code=code,
                message=" ".join(str(message or "").split()),
                requested_backend_id=backend_id,
                requested_model_id=model_id,
            )
        )
