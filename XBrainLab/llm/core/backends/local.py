"""HuggingFace Transformers local inference backend."""

import gc
import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, cast
from uuid import uuid4

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import (
    check_model_load_resource_preflight,
    enforce_model_load_resource_preflight,
    release_cuda_cache,
)
from XBrainLab.backend.utils.cuda_errors import is_cuda_oom_error
from XBrainLab.chat_contract import LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.generation import ResolvedGenerationOptions
from XBrainLab.llm.core.model_catalog import (
    BYTES_PER_GB,
    local_model_policy_error,
    local_model_spec,
)

logger = logging.getLogger("XBrainLab.LLM.Local")

_PROMPT_CAPTURE_DIRECTORY_ENV = "XBRAINLAB_ASSISTANT_PROMPT_CAPTURE_DIR"


@dataclass(slots=True)
class _GenerationLease:
    """Own one model generation until its native generation thread exits."""

    cancel_event: Event
    model: Any
    tokenizer: Any
    streamer: Any = None
    thread: Thread | None = None


class LocalBackend:
    """HuggingFace Transformers backend for local inference.

    Loads a causal language model with optional 4-bit quantization and
    streams generated text using ``TextIteratorStreamer``.

    Attributes:
        config: The ``LLMConfig`` instance with model name and generation
            parameters.
        model: The loaded ``AutoModelForCausalLM`` instance (``None``
            until ``load`` is called).
        tokenizer: The loaded ``AutoTokenizer`` instance.
        is_loaded: Whether the model has been successfully loaded.

    """

    def __init__(self, config: LLMConfig):
        """Initializes the LocalBackend.

        Args:
            config: LLM configuration containing model name, device,
                quantization, and generation settings.

        """
        self.config = config
        self.model: Any = None
        self.tokenizer: Any = None
        self.is_loaded = False
        self._generation_lock = Lock()
        self._active_generation: _GenerationLease | None = None
        self._unloading = False
        self._prompt_capture_session_id = uuid4().hex
        self._prompt_capture_sequence = 0

    @staticmethod
    def _write_capture_file(path: Path, content: str) -> None:
        path.write_bytes(content.encode("utf-8"))

    def _start_prompt_capture(
        self,
        prompt: str,
        options: ResolvedGenerationOptions,
        model_id: str,
        revision: str,
    ) -> dict[str, Any] | None:
        """Persist prepared exact input only when a developer opts in by env."""
        configured = os.environ.get(_PROMPT_CAPTURE_DIRECTORY_ENV, "").strip()
        if not configured:
            return None
        self._prompt_capture_sequence += 1
        root = Path(configured).expanduser()
        if not root.is_absolute():
            logger.warning("Assistant prompt capture needs an absolute directory.")
            return None
        try:
            root.mkdir(parents=True, exist_ok=True)
            root = root.resolve(strict=True)
            directory = (
                root
                / self._prompt_capture_session_id
                / str(self._prompt_capture_sequence)
            )
            directory.mkdir(parents=True, exist_ok=False)
            directory.chmod(0o700)
            prompt_bytes = prompt.encode("utf-8")
            metadata = {
                "model": {"id": model_id, "revision": revision},
                "options": asdict(options),
                "session_id": self._prompt_capture_session_id,
                "sequence": self._prompt_capture_sequence,
                "prompt_bytes": len(prompt_bytes),
                "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
                "raw_output_bytes": 0,
                "raw_output_sha256": hashlib.sha256(b"").hexdigest(),
                "status": "prepared",
            }
            self._write_capture_file(directory / "prompt.txt", prompt)
            self._write_capture_file(directory / "raw-output.txt", "")
            self._write_capture_file(
                directory / "metadata.json",
                json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2)
                + "\n",
            )
        except Exception:
            logger.warning(
                "Assistant prompt capture preparation failed; inference continues."
            )
            return None
        else:
            return {"directory": directory, "metadata": metadata}

    def _finish_prompt_capture(
        self,
        capture: dict[str, Any],
        raw_output: str,
        status: str,
    ) -> None:
        try:
            metadata = dict(capture["metadata"])
            raw_bytes = raw_output.encode("utf-8")
            metadata.update(
                raw_output_bytes=len(raw_bytes),
                raw_output_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                status=status,
            )
            directory = capture["directory"]
            self._write_capture_file(directory / "raw-output.txt", raw_output)
            self._write_capture_file(
                directory / "metadata.json",
                json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2)
                + "\n",
            )
        except Exception:
            logger.warning(
                "Assistant prompt capture finalization failed; inference continues."
            )

    def _normalize_runtime_device(self, torch_module) -> None:
        """Fail visibly if the pre-resolved CUDA device became unavailable."""
        device = str(getattr(self.config, "device", "cpu"))
        if not device.startswith("cuda"):
            return

        reason = None
        if not torch_module.cuda.is_available():
            reason = "CUDA is not available"
        else:
            try:
                probe = torch_module.zeros(1, device=device)
                del probe
            except Exception as exc:  # pragma: no cover - hardware/runtime specific
                reason = str(exc)
            else:
                return

        raise PreconditionError(
            (
                "The selected GPU became unavailable before the local model could "
                "load. Retry the assistant or choose a CPU-compatible setup in "
                "Assistant Settings."
            ),
            diagnostics={
                "code": "local_runtime_cuda_became_unavailable",
                "operation": "local_model_load",
                "requested_device": device,
                "reason": str(reason or "unknown"),
                "retryable": True,
            },
        )

    def _load_tokenizer(self, revision: str) -> Any:
        from transformers import AutoTokenizer

        return AutoTokenizer.from_pretrained(
            self.config.model_name,
            cache_dir=self.config.cache_dir,
            revision=revision,
            trust_remote_code=False,
            local_files_only=True,
        )

    def load(self):
        """Loads the configured local model and tokenizer.

        Uses 4-bit quantization when ``config.load_in_4bit`` is enabled,
        otherwise falls back to float16 on CUDA or full precision on CPU.

        Raises:
            Exception: If model loading fails for any reason.

        """
        if self.is_loaded:
            return

        policy_error = local_model_policy_error(self.config.model_name)
        if policy_error is not None:
            raise RuntimeError(policy_error)
        spec = local_model_spec(self.config.model_name)
        if spec is None:
            raise RuntimeError(
                "Configured local model has no runtime specification: "
                f"{self.config.model_name}."
            )

        import torch
        from transformers import (
            AutoModelForCausalLM,
            BitsAndBytesConfig,
        )

        self._normalize_runtime_device(torch)

        logger.info(
            "Loading local model: %s on %s",
            self.config.model_name,
            self.config.device,
        )
        estimated_vram_gb = spec.estimated_vram_gb
        if self.config.load_in_4bit and spec.estimated_4bit_vram_gb is not None:
            estimated_vram_gb = spec.estimated_4bit_vram_gb
        resource_preflight = check_model_load_resource_preflight(
            required_memory_bytes=int(estimated_vram_gb * BYTES_PER_GB),
            device=str(self.config.device),
        )
        enforce_model_load_resource_preflight(resource_preflight)
        try:
            self.tokenizer = self._load_tokenizer(spec.revision)

            # Load model with optional quantization
            model_kwargs = {
                "cache_dir": self.config.cache_dir,
                "revision": spec.revision,
                "trust_remote_code": False,
                "local_files_only": True,
            }
            if spec.attn_implementation:
                model_kwargs["attn_implementation"] = spec.attn_implementation

            if self.config.load_in_4bit:
                model_kwargs["device_map"] = "auto"
                model_kwargs["quantization_config"] = BitsAndBytesConfig(
                    load_in_4bit=True
                )
            elif str(self.config.device).startswith("cuda"):
                model_kwargs["dtype"] = getattr(
                    cast(Any, torch),
                    spec.preferred_cuda_dtype,
                )

            self.model = AutoModelForCausalLM.from_pretrained(
                self.config.model_name,
                **model_kwargs,
            )
            if (
                not self.config.load_in_4bit
                and str(self.config.device).startswith("cuda")
                and hasattr(self.model, "to")
            ):
                self.model = self.model.to(self.config.device)

            self.is_loaded = True
            logger.info("Model loaded successfully.")

        except Exception as e:
            if is_cuda_oom_error(e):
                self._release_materialized_resources()
                raise PreconditionError(
                    (
                        "Local model loading ran out of GPU memory. Partial model "
                        "resources and the CUDA cache were released. Close other "
                        "GPU applications and retry."
                    ),
                    diagnostics={
                        "code": "local_model_load_cuda_oom",
                        "operation": "local_model_load",
                        "resource": "cuda_memory",
                        "retryable": True,
                        "runtime_state": "unloaded",
                    },
                ) from e
            logger.error("Failed to load model: %s", e)
            raise

    def _release_materialized_resources(self) -> None:
        """Release only references and cache owned by this backend."""
        with self._generation_lock:
            self.model = None
            self.tokenizer = None
            self.is_loaded = False
        gc.collect()
        try:
            release_cuda_cache()
        except Exception:  # pragma: no cover - defensive cleanup path
            logger.debug("CUDA cache cleanup failed during local model release.")

    def unload(self) -> bool:
        """Release model resources only after active generation has stopped."""
        with self._generation_lock:
            if self._unloading:
                return False
            self._unloading = True

        try:
            if not self.cancel_generation():
                logger.warning(
                    "Local model unload deferred because generation is still running."
                )
                return False

            with self._generation_lock:
                if self._active_generation is not None:
                    return False
            self._release_materialized_resources()
            return True
        finally:
            with self._generation_lock:
                self._unloading = False

    def _process_messages_for_template(self, messages: list) -> list:
        """Merge adjacent roles while preserving the context/request boundary."""
        spec = local_model_spec(self.config.model_name)
        separate_context = spec is not None and spec.supports_consecutive_user_roles
        result: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if (
                not result
                or role != result[-1].get("role")
                or (
                    separate_context
                    and role == "user"
                    and self._context_payload(result[-1])
                )
            ):
                result.append(dict(message))
            else:
                previous = result[-1].get("content", "")
                result[-1] = {
                    "role": role,
                    "content": f"{previous}\n\n{message.get('content', '')}",
                }
        return result

    @staticmethod
    def _context_payload(message: dict[str, Any]) -> dict[str, Any] | None:
        content = message.get("content")
        if type(content) is not str or len(content.encode("utf-8")) > 8_192:
            return None
        try:
            payload = json.loads(content)
        except ValueError:
            return None
        if (
            type(payload) is dict
            and payload.get("schema") == "xbrainlab.untrusted_context.v1"
            and payload.get("trust") == "untrusted"
            and type(payload.get("items")) is list
        ):
            return payload
        return None

    @staticmethod
    def _is_ranked_example(item: Any) -> bool:
        return (
            type(item) is dict
            and item.get("type") == "rag_example"
            and type(item.get("source")) is dict
            and type(item["source"].get("kind")) is str
            and "data" in item
        )

    def _render_chat_template_with_token_count(
        self,
        tokenizer: Any,
        messages: list[dict[str, Any]],
    ) -> tuple[str, int]:
        """Render and count one exact chat template without truncation."""
        token_ids = tokenizer.apply_chat_template(
            messages,
            tokenize=True,
            add_generation_prompt=True,
        )
        token_count = len(token_ids)
        prompt = tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
        )
        if type(prompt) is not str:
            raise RuntimeError("Local tokenizer did not render a text chat template.")
        return prompt, token_count

    def _fit_prompt_to_runtime_context(
        self,
        tokenizer: Any,
        messages: list[dict[str, Any]],
        *,
        max_input_tokens: int,
    ) -> str:
        """Pack whole ranked examples after required context, without truncation."""

        def render(candidate: list[dict[str, Any]]) -> str | None:
            prompt, count = self._render_chat_template_with_token_count(
                tokenizer, self._process_messages_for_template(candidate)
            )
            return prompt if count <= max_input_tokens else None

        full = render(messages)
        if full is not None:
            return full

        # Always reserve host policy and the exact last request before any examples.
        packed = [m for m in messages if m.get("role") == "system"]
        for message in reversed(messages):
            if message.get("role") == "user":
                packed.append(message)
                break
        prompt = render(packed)
        if prompt is None:
            raise PreconditionError(LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE)

        # Pack each block of examples into at most one message.
        for message in messages[:-1]:
            if message.get("role") != "user":
                continue
            payload = self._context_payload(message)
            if payload is None:
                continue
            selected = []
            prefix = packed[:-1]
            for item in filter(self._is_ranked_example, payload["items"]):
                candidate = {**payload, "items": [*selected, item], "truncated": True}
                context = {
                    "role": "user",
                    "content": json.dumps(
                        candidate, ensure_ascii=False, separators=(",", ":")
                    ),
                }
                trial = [*prefix, context, packed[-1]]
                fitted = render(trial)
                if fitted is not None:
                    selected.append(item)
                    prompt, packed = fitted, trial
        return prompt

    def _acquire_generation_lease(self) -> _GenerationLease:
        """Reserve the loaded model for exactly one generation."""
        with self._generation_lock:
            if self._unloading:
                raise RuntimeError("Local model unload is in progress.")
            if self._active_generation is not None:
                raise RuntimeError("A local generation is still running.")
            if not self.is_loaded or self.tokenizer is None or self.model is None:
                raise RuntimeError("Model/Tokenizer not loaded")
            lease = _GenerationLease(
                cancel_event=Event(),
                model=self.model,
                tokenizer=self.tokenizer,
            )
            self._active_generation = lease
            return lease

    def _release_generation_lease(self, lease: _GenerationLease) -> None:
        """Release only the exact generation lease owned by the caller."""
        with self._generation_lock:
            if self._active_generation is lease:
                self._active_generation = None

    @staticmethod
    def _generation_inputs(
        lease: _GenerationLease, prompt: str, options: ResolvedGenerationOptions
    ) -> dict[str, Any]:
        import transformers

        cancel_event = lease.cancel_event

        class CancelOnRequest(transformers.StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                return cancel_event.is_set()

        tensors = lease.tokenizer(
            prompt, return_tensors="pt", add_special_tokens=False
        ).to(lease.model.device)
        inputs = dict(
            tensors,
            streamer=transformers.TextIteratorStreamer(
                lease.tokenizer, skip_prompt=True, skip_special_tokens=True
            ),
            max_new_tokens=options.max_new_tokens,
            do_sample=options.do_sample,
            stopping_criteria=transformers.StoppingCriteriaList([CancelOnRequest()]),
        )
        if options.do_sample:
            inputs.update(temperature=options.temperature, top_p=options.top_p)
        return inputs

    def generate_stream(self, messages: list, *, options: ResolvedGenerationOptions):
        """Stream one request. Closing the consumer also stops the model thread."""
        if type(options) is not ResolvedGenerationOptions:
            raise TypeError("options must be ResolvedGenerationOptions")
        ResolvedGenerationOptions.validate(options)
        if not self.is_loaded:
            self.load()
        lease = self._acquire_generation_lease()
        thread_started = False
        capture: dict[str, Any] | None = None
        raw_chunks: list[str] = []
        terminal_status = "failed"
        try:
            spec = local_model_spec(self.config.model_name)
            if spec is None:
                raise RuntimeError(
                    "Configured local model has no runtime specification: "
                    f"{self.config.model_name}."
                )
            max_input_tokens = spec.runtime_context_tokens - options.max_new_tokens
            if max_input_tokens <= 0:
                raise RuntimeError(
                    "Generation output budget exceeds the local model runtime "
                    "context limit."
                )
            prompt = self._fit_prompt_to_runtime_context(
                lease.tokenizer,
                messages,
                max_input_tokens=max_input_tokens,
            )
            capture = self._start_prompt_capture(
                prompt, options, spec.repo_id, spec.revision
            )
            generation_kwargs = self._generation_inputs(lease, prompt, options)
            streamer = generation_kwargs["streamer"]

            errors: list[BaseException] = []

            def _generate() -> None:
                try:
                    if not lease.cancel_event.is_set():
                        lease.model.generate(**generation_kwargs)
                except BaseException as exc:  # pragma: no cover - runtime path
                    logger.error("Local generation failed: %s", exc, exc_info=True)
                    errors.append(exc)
                    try:
                        streamer.end()
                    except Exception:
                        # Incomplete tokens can also fail decoding during end().
                        streamer.on_finalized_text("", stream_end=True)
                finally:
                    self._release_generation_lease(lease)

            thread = Thread(target=_generate, daemon=True)
            with self._generation_lock:
                if self._active_generation is not lease:
                    raise RuntimeError("Local generation lease was lost.")
                if lease.cancel_event.is_set():
                    terminal_status = "cancelled"
                    return
                lease.streamer = streamer
                lease.thread = thread
            thread.start()
            thread_started = True
            try:
                for chunk in streamer:
                    if lease.cancel_event.is_set():
                        break
                    text = str(chunk)
                    if capture is not None:
                        raw_chunks.append(text)
                    yield text
            except GeneratorExit:
                lease.cancel_event.set()
                terminal_status = "cancelled"
                raise
            finally:
                thread.join()
            if lease.cancel_event.is_set():
                terminal_status = "cancelled"
            elif errors:
                raise RuntimeError(f"Local generation failed: {errors[0]}")
            else:
                terminal_status = "completed"
        finally:
            if capture is not None:
                self._finish_prompt_capture(
                    capture, "".join(raw_chunks), terminal_status
                )
            if not thread_started:
                self._release_generation_lease(lease)

    def cancel_generation(self, wait_timeout: float = 0.25) -> bool:
        """Request cancellation without releasing a live generation lease."""
        with self._generation_lock:
            lease = self._active_generation
            if lease is None:
                return True
            lease.cancel_event.set()
            streamer = lease.streamer
            thread = lease.thread

        if streamer is not None:
            # Wake the consumer without decoding the producer's partial token buffer.
            streamer.on_finalized_text("", stream_end=True)

        if thread is None:
            return False
        if thread.is_alive():
            thread.join(timeout=max(0.0, float(wait_timeout)))
        # A published thread may not have started yet. Only its owner can
        # release this lease, including when start() itself fails.
        with self._generation_lock:
            if self._active_generation is lease:
                return False
        return not thread.is_alive()
