"""Assistant inference configuration.

Defines the ``LLMConfig`` dataclass used by the product assistant runtime.
Legacy remote selections from old settings are accepted only as migration
input and are normalized back to the local runtime.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import tempfile
import warnings
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, cast

from XBrainLab.llm.core.model_catalog import (
    allowed_local_model_ids,
    default_local_model_id,
    local_model_policy_error,
    model_cache_candidates,
    model_cache_complete,
)
from XBrainLab.platform_paths import (
    SETTINGS_FILENAME,
    UserPaths,
)


class ActionConfirmation(str, Enum):
    """Local user preference for assistant actions, independent of model settings."""

    ALWAYS = "always"
    STANDARD = "standard"
    NEVER = "never"


def _cuda_available() -> bool:
    """Check CUDA availability cross-platform via PyTorch."""
    try:
        import torch  # conditional import

        return torch.cuda.is_available()
    except ImportError:
        return False


@dataclass(frozen=True)
class _LocalBackendStatus:
    ready: bool
    message: str
    cpu_fallback_reason: str | None = None


@dataclass
class LLMConfig:
    """Configuration for the LLM engine.

    Attributes:
        model_name: Active model identifier for the selected provider.
        device: Compute device (``'cuda'`` or ``'cpu'``).
        max_new_tokens: Maximum number of tokens to generate.
        timeout: Generation timeout in seconds.
        temperature: Sampling temperature.
        top_p: Nucleus sampling probability.
        do_sample: Whether to use sampling (vs. greedy decoding).
        load_in_4bit: Enable 4-bit quantization for local models.
        cache_dir: Directory for caching downloaded model files.
        inference_mode: Local or workstation.
        active_mode: Mirror of inference_mode for saved settings.
        local_model_enabled: Whether local model features are enabled.

    """

    # Session credentials never follow a different settings file or URL.
    _session_key: ClassVar[tuple[Path, str, str] | None] = None

    model_name: str = field(default_factory=default_local_model_id)
    # Powerful model for instruction following
    device: str = field(default_factory=lambda: "cuda" if _cuda_available() else "cpu")
    max_new_tokens: int = 512
    timeout: int = 60  # Default timeout in seconds for generation
    temperature: float = 0.7
    top_p: float = 0.9
    do_sample: bool = True
    load_in_4bit: bool = False

    # Paths
    cache_dir: str = field(default_factory=lambda: str(UserPaths().models))

    # Persisted mode fields also accept old settings at construction.
    inference_mode: str = "local"
    active_mode: str = "local"

    local_model_enabled: bool = True  # Whether local model features are enabled
    local_runtime_notice_acknowledged: bool = False
    action_confirmation: ActionConfirmation = ActionConfirmation.STANDARD
    workstation_url: str = "http://localhost:8000/v1"
    workstation_api_key: str = field(default="", repr=False)
    _local_selection: str = field(default_factory=default_local_model_id)
    _remote_selection: str = ""

    @property
    def local_model_name(self) -> str:
        return (
            self._local_selection
            if self.inference_mode == "workstation"
            else self.model_name
        )

    @property
    def workstation_model(self) -> str:
        return (
            self.model_name
            if self.inference_mode == "workstation"
            else self._remote_selection
        )

    def for_workstation(self, url: str, model_id: str, api_key: str = "") -> LLMConfig:
        """Keep the last local selection separate from a validated server model."""
        from .backends.workstation import normalize_url, validate_model_id

        return replace(
            self,
            inference_mode="workstation",
            model_name=validate_model_id(model_id),
            _local_selection=self.local_model_name,
            workstation_url=normalize_url(url),
            workstation_api_key=api_key,
        )

    def __post_init__(self) -> None:
        """Migrate unsupported legacy providers to the local runtime."""
        self.normalize_local_runtime()

    def normalize_local_runtime(self) -> None:
        """Accept only the two product modes, never legacy cloud credentials."""
        if self.inference_mode != "workstation":
            self.inference_mode = "local"
            self.workstation_api_key = ""
        self.active_mode = self.inference_mode
        for legacy_attr in (
            "api_key",
            "base_url",
            "api_model_name",
            "gemini_api_key",
            "gemini_model_name",
            "gemini_enabled",
        ):
            if hasattr(self, legacy_attr):
                delattr(self, legacy_attr)

    def for_local_model(self, model_id: str) -> LLMConfig:
        """Validate a new model without changing the current settings."""
        error = local_model_policy_error(model_id)
        if error is not None:
            raise ValueError(error)
        return replace(
            self,
            model_name=model_id,
            inference_mode="local",
            _remote_selection=self.workstation_model,
            workstation_api_key="",
        )

    def missing_local_runtime_packages(self) -> list[str]:
        """Return optional local-backend packages missing in this environment.

        The local backend always needs ``transformers``. The default product
        path uses small BF16 models under the download limit; 4-bit loading is
        optional and requires ``accelerate`` plus ``bitsandbytes``.
        """
        required = ["transformers"]
        if self.load_in_4bit:
            required.extend(["accelerate", "bitsandbytes"])

        return [
            package for package in required if importlib.util.find_spec(package) is None
        ]

    def local_cache_candidates(self, model_name: str | None = None) -> list[str]:
        """Return the supported cache layouts for a local Hugging Face model."""
        return model_cache_candidates(
            self.cache_dir, model_name or self.local_model_name
        )

    def has_local_model_cache(self, model_name: str | None = None) -> bool:
        """Return ``True`` only for a complete startup-usable model cache."""
        repo_id = model_name or self.local_model_name
        return model_cache_complete(self.cache_dir, repo_id)

    def local_backend_cpu_fallback_reason(self) -> str | None:
        """Return a reason when local startup must fall back from CUDA to CPU."""
        device = str(getattr(self, "device", "cpu"))
        if not device.startswith("cuda"):
            return None

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                import torch  # conditional import
        except ImportError:
            return None

        torch_module = cast(Any, torch)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if not torch_module.cuda.is_available():
                return "CUDA is not available"

            try:
                probe = torch_module.zeros(1, device=device)
                del probe
            except Exception as exc:  # pragma: no cover - hardware/runtime specific
                return str(exc)

        return None

    def _local_backend_problem(
        self, repo_id: str, installed: bool | None
    ) -> str | None:
        policy_error = local_model_policy_error(repo_id)
        if policy_error is not None:
            return f"Local runtime unavailable. {policy_error}"

        missing = self.missing_local_runtime_packages()
        if missing:
            packages = ", ".join(missing)
            return (
                "Local runtime unavailable. Missing optional packages: "
                f"{packages}. Install the Poetry llm group to enable local startup."
            )

        if installed is None:
            installed = self.has_local_model_cache(repo_id)
        if not installed:
            return (
                "Local runtime unavailable. Model cache not found for "
                f"{repo_id}. Install the model in Settings to enable local startup."
            )
        return None

    def inspect_local_backend(
        self, model_name: str | None = None, *, installed: bool | None = None
    ) -> _LocalBackendStatus:
        """Describe one inspection, reusing the cache observation if already made."""
        problem = self._local_backend_problem(
            model_name or self.local_model_name, installed
        )
        if problem is not None:
            return _LocalBackendStatus(False, problem)

        reason = self.local_backend_cpu_fallback_reason()
        if reason is None:
            return _LocalBackendStatus(True, "Local runtime ready.")
        suffix = " and disable 4-bit loading" if self.load_in_4bit else ""
        return _LocalBackendStatus(
            True,
            "Local runtime ready. GPU execution is unavailable in this "
            f"environment, so startup will fall back to CPU{suffix}.",
            reason,
        )

    def configured_model_unavailable_message(self) -> str | None:
        """Return migration guidance for an unsupported persisted model.

        Explicit-path and injected configs remain read-only. Product-default
        loads normalize retired selections before those configs reach callers.
        """
        return local_model_policy_error(self.local_model_name)

    def _normalize_unsupported_product_model(self) -> bool:
        """Select the product default when a persisted model was retired."""
        if local_model_policy_error(self.local_model_name) is None:
            return False
        if self.inference_mode == "workstation":
            self._local_selection = self.default_local_model_id()
        else:
            self.model_name = self.default_local_model_id()
        return True

    @staticmethod
    def allowed_local_model_ids() -> list[str]:
        """Return supported local model IDs for product UI surfaces."""
        return allowed_local_model_ids()

    @staticmethod
    def default_local_model_id() -> str:
        """Return the primary supported local model ID."""
        return default_local_model_id()

    @staticmethod
    def _default_settings_path() -> str:
        """Return the OS per-user path for mutable assistant settings."""
        return str(UserPaths().settings)

    @staticmethod
    def _legacy_settings_path() -> str:
        """Return the old repo path used only for one-time migration."""
        return str(Path(__file__).resolve().parents[3] / SETTINGS_FILENAME)

    def save_to_file(self, filepath: str | None = None) -> bool:
        """Saves non-sensitive configuration to a JSON file.

        Persists the local model, enabled flag, the active mode, and
        generation parameters (temperature, top_p, max_new_tokens).
        Legacy remote settings are intentionally not persisted.

        Args:
            filepath: Path to the output JSON file.  Defaults to
                the current OS user's XBrainLab config directory.

        Returns:
            ``True`` when the settings were persisted, otherwise ``False``.

        """
        if filepath is None:
            filepath = self._default_settings_path()
        target_path = Path(filepath)
        mode = "workstation" if self.inference_mode == "workstation" else "local"
        data: dict[str, object] = {
            "action_confirmation": self.action_confirmation.value,
            "local": {
                "model_name": self.local_model_name,
                "enabled": self.local_model_enabled,
                "runtime_notice_acknowledged": (self.local_runtime_notice_acknowledged),
            },
            "active_mode": mode,
            "inference_mode": mode,
            "generation": {
                "temperature": self.temperature,
                "top_p": self.top_p,
                "max_new_tokens": self.max_new_tokens,
            },
        }
        if self.workstation_model:
            from .backends.workstation import normalize_url, validate_model_id

            try:
                data["workstation"] = {
                    "url": normalize_url(self.workstation_url),
                    "model": validate_model_id(self.workstation_model),
                }
            except ValueError:
                if mode == "workstation":
                    return False
        temporary_path: Path | None = None
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_path.parent,
                prefix=f".{target_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                json.dump(data, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, target_path)
            type(self)._session_key = (
                (target_path, self.workstation_url, self.workstation_api_key)
                if mode == "workstation"
                and self.local_model_enabled
                and self.workstation_api_key
                else None
            )
        except Exception as e:
            logging.getLogger(__name__).error("Error saving settings: %s", e)
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).warning(
                        "Could not remove incomplete settings file %s",
                        temporary_path,
                    )
            return False
        return True

    @classmethod
    def _load_existing_file(cls, filepath: Path) -> LLMConfig | None:
        """Parse one existing settings file without applying path fallback."""
        try:
            with open(filepath, encoding="utf-8") as f:
                data = json.load(f)

            if not isinstance(data, dict):
                return None
            config = cls()
            try:
                config.action_confirmation = ActionConfirmation(
                    data.get("action_confirmation")
                )
            except ValueError:
                config.action_confirmation = ActionConfirmation.STANDARD
            if "local" in data:
                config.model_name = data["local"].get("model_name", config.model_name)
                config.local_model_enabled = data["local"].get("enabled", True)
                config.local_runtime_notice_acknowledged = data["local"].get(
                    "runtime_notice_acknowledged",
                    False,
                )
            # Only the per-user profile can authorize a network destination.
            if filepath != Path(cls._legacy_settings_path()):
                server = data.get("workstation")
                if isinstance(server, dict):
                    config.workstation_url = str(server.get("url") or "")
                    config._remote_selection = str(server.get("model") or "")
                if data.get("inference_mode") == "workstation":
                    config._local_selection = config.model_name
                    config.model_name = config._remote_selection
                    config.active_mode = config.inference_mode = "workstation"
                    key = cls._session_key
                    if key and key[:2] == (filepath, config.workstation_url):
                        config.workstation_api_key = key[2]

            if "generation" in data:
                gen = data["generation"]
                config.temperature = float(gen.get("temperature", config.temperature))
                config.top_p = float(gen.get("top_p", config.top_p))
                config.max_new_tokens = int(
                    gen.get("max_new_tokens", config.max_new_tokens)
                )
        except Exception as e:
            logging.getLogger(__name__).error(
                "Error loading settings from %s: %s",
                filepath,
                e,
            )
            return None

        return config

    @classmethod
    def load_from_file(cls, filepath: str | None = None) -> LLMConfig | None:
        """Loads configuration from a JSON file.

        Creates a new ``LLMConfig`` instance populated with values from the
        file and normalizes legacy remote-runtime fields to the local runtime.

        Args:
            filepath: Path to the JSON settings file.  Defaults to
                the current OS user's XBrainLab config directory. Explicit
                paths never participate in legacy migration.

        Returns:
            A loaded or first-run default ``LLMConfig``. Returns ``None`` for
            an explicitly selected missing file or any selected file that
            cannot be parsed.

        """
        using_default_path = filepath is None
        target_path = Path(filepath or cls._default_settings_path())
        if target_path.exists():
            loaded_config = cls._load_existing_file(target_path)
            if loaded_config is None or not using_default_path:
                return loaded_config
            if loaded_config._normalize_unsupported_product_model():
                if loaded_config.save_to_file(str(target_path)):
                    logging.getLogger(__name__).info(
                        "Updated retired local model selection to the product default"
                    )
                else:
                    logging.getLogger(__name__).error(
                        "Retired local model selection could not be updated; "
                        "using the product default for this session"
                    )
            return loaded_config

        if not using_default_path:
            return None

        legacy_path = Path(cls._legacy_settings_path())
        if legacy_path != target_path and legacy_path.is_file():
            migrated_config = cls._load_existing_file(legacy_path)
            if migrated_config is not None:
                # Repository settings predate per-user permission to skip approvals.
                migrated_config.action_confirmation = ActionConfirmation.STANDARD
                migrated_config._normalize_unsupported_product_model()
                if migrated_config.save_to_file(str(target_path)):
                    logging.getLogger(__name__).info(
                        "Migrated local LLM settings from %s to %s",
                        legacy_path,
                        target_path,
                    )
                    return migrated_config

                logging.getLogger(__name__).error(
                    "Legacy local LLM settings were readable but could not be "
                    "persisted to %s; legacy values will not be used",
                    target_path,
                )
                return cls()

            logging.getLogger(__name__).warning(
                "Legacy local LLM settings at %s were invalid; creating per-user "
                "defaults instead",
                legacy_path,
            )

        default_config = cls()
        if default_config.save_to_file(str(target_path)):
            logging.getLogger(__name__).info(
                "Created default local LLM settings at %s",
                target_path,
            )
        else:
            logging.getLogger(__name__).warning(
                "Default local LLM settings could not be persisted to %s; using "
                "in-memory defaults for this session",
                target_path,
            )
        return default_config
