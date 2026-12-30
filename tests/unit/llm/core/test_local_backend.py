"""Tests for LocalBackend (HuggingFace Transformers local inference)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from threading import Event, Thread, current_thread
from time import monotonic
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import torch
from transformers import StoppingCriteriaList, TextIteratorStreamer

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import ResourceChecker
from XBrainLab.llm.core.backends.local import LocalBackend
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.generation import GenerationProfile, ResolvedGenerationOptions
from XBrainLab.llm.core.model_catalog import (
    LOWER_MEMORY_LOCAL_MODEL_ID,
    PRIMARY_LOCAL_MODEL_ID,
)

CONFIGURED_TEST_OPTIONS = ResolvedGenerationOptions(
    max_new_tokens=128,
    do_sample=True,
    temperature=0.7,
    top_p=0.9,
)
GRANITE_MODEL_ID = "ibm-granite/granite-4.0-micro"
GRANITE_MODEL_REVISION = (
    "56111ae135df9c53a78c99028e7bc24035a9e979"  # pragma: allowlist secret
)


class _EmptyStreamer:
    def __iter__(self) -> Iterator[str]:
        return iter(())

    def on_finalized_text(self, text: str, *, stream_end: bool) -> None:
        assert stream_end and not text


def _tokenizer(prompt="prompt text"):
    tokenizer = MagicMock()
    tokenizer.apply_chat_template.return_value = prompt
    tokenizer.return_value.to.return_value = {}
    return tokenizer


@contextmanager
def _blocked_generation(backend):
    """Keep a real model thread alive after the token stream ends."""
    tokenizer = _tokenizer()

    release = Event()
    started = Event()
    calls = []

    def block_generation(**_kwargs: Any) -> None:
        calls.append(_kwargs)
        started.set()
        release.wait(timeout=3)

    model = SimpleNamespace(device="cpu", generate=block_generation, calls=calls)
    backend.is_loaded = True
    backend.tokenizer = tokenizer
    backend.model = model

    threads: list[Thread] = []
    joining = Event()

    class ModelThread(Thread):
        def join(self, timeout: float | None = None) -> None:
            joining.set()
            super().join(timeout)

    def thread_factory(*args: Any, **kwargs: Any) -> Thread:
        thread = ModelThread(*args, **kwargs)
        threads.append(thread)
        return thread

    errors: list[BaseException] = []

    def consume() -> None:
        try:
            list(
                backend.generate_stream(
                    [{"role": "user", "content": "first"}],
                    options=CONFIGURED_TEST_OPTIONS,
                )
            )
        except BaseException as error:
            errors.append(error)

    consumer = Thread(target=consume)
    with (
        patch("transformers.TextIteratorStreamer", return_value=_EmptyStreamer()),
        patch("XBrainLab.llm.core.backends.local.Thread", side_effect=thread_factory),
    ):
        consumer.start()
        try:
            assert started.wait(timeout=1)
            # The consumer must exhaust the streamer before we probe the lease.
            assert joining.wait(timeout=1)
            assert consumer.is_alive()
            yield release, consumer
        finally:
            release.set()
            consumer.join(timeout=1)
            for thread in threads:
                thread.join(timeout=1)
    assert not consumer.is_alive()
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []


def _make_config(**overrides):
    defaults = {
        "model_name": GRANITE_MODEL_ID,
        "device": "cpu",
        "load_in_4bit": False,
        "cache_dir": "/tmp/cache",
        "max_new_tokens": 128,
        "temperature": 0.7,
        "top_p": 0.9,
        "do_sample": True,
    }
    defaults.update(overrides)
    return LLMConfig(**defaults)


def _safe_gpu_status(gpu_index: int | None = None) -> dict[str, object]:
    return {
        "gpu_name": "Test GPU",
        "available_bytes": 20_000_000_000,
        "total_bytes": 24_000_000_000,
        "used_bytes": 4_000_000_000,
        "allocated_bytes": 0,
        "reserved_bytes": 0,
        "gpu_index": 0 if gpu_index is None else gpu_index,
        "device_count": 1,
        "reason": None,
        "query_error_type": None,
    }


class TestLocalBackendInit:
    def test_init_defaults(self):
        cfg = _make_config()
        backend = LocalBackend(cfg)
        assert backend.config is cfg
        assert backend.model is None
        assert backend.tokenizer is None
        assert backend.is_loaded is False


class TestGenerationProfiles:
    @pytest.mark.parametrize(
        ("options", "expected_sampling"),
        [
            (
                ResolvedGenerationOptions(
                    max_new_tokens=128,
                    do_sample=True,
                    temperature=0.7,
                    top_p=0.9,
                ),
                True,
            ),
            (ResolvedGenerationOptions(max_new_tokens=128, do_sample=False), False),
        ],
    )
    def test_profile_controls_sampling_without_truncating_input_or_mutating_config(
        self,
        options,
        expected_sampling,
    ):
        config = _make_config(do_sample=True)
        backend = LocalBackend(config)
        backend.is_loaded = True
        tokenizer = _tokenizer()
        generations = []

        def generate(**kwargs):
            generations.append(kwargs)
            kwargs["streamer"].on_finalized_text("generated", stream_end=True)

        backend.tokenizer = tokenizer
        backend.model = SimpleNamespace(device="cpu", generate=generate)
        assert list(
            backend.generate_stream(
                [{"role": "user", "content": "hi"}], options=options
            )
        ) == ["generated"]
        (generation_kwargs,) = generations
        assert generation_kwargs["do_sample"] is expected_sampling
        assert config.do_sample is True
        if expected_sampling:
            assert generation_kwargs["temperature"] == 0.7
            assert generation_kwargs["top_p"] == 0.9
        else:
            assert "temperature" not in generation_kwargs
            assert "top_p" not in generation_kwargs

        tokenizer.assert_called_once_with(
            "prompt text",
            return_tensors="pt",
            add_special_tokens=False,
        )


class TestLocalBackendLoad:
    @pytest.mark.parametrize(
        ("device", "quantized"), [("cpu", False), ("cuda", True), ("cuda:0", False)]
    )
    def test_load_pinned_local_model(self, materialization, device, quantized):
        config = _make_config(device=device, load_in_4bit=quantized)
        # Simulate an extra, untrusted field outside the supported config schema.
        vars(config)["trust_remote_code"] = True
        backend = LocalBackend(config)
        with patch.object(
            ResourceChecker, "get_gpu_vram_status", side_effect=_safe_gpu_status
        ):
            backend.load()

        assert backend.is_loaded is True
        backend.load()
        assert backend.tokenizer is materialization.tokenizer
        assert [kind for kind, *_ in materialization.loads] == ["tokenizer", "model"]
        for _, model_id, options in materialization.loads:
            assert model_id == GRANITE_MODEL_ID
            assert options["local_files_only"] is True
            assert options["revision"] == GRANITE_MODEL_REVISION
            assert options["trust_remote_code"] is False
        kwargs = materialization.loads[-1][2]
        model = materialization.model
        if quantized:
            materialization.quantization.assert_called_once_with(load_in_4bit=True)
            assert (
                kwargs["quantization_config"]
                is materialization.quantization.return_value
            )
            assert kwargs["device_map"] == "auto"
        else:
            assert not materialization.quantization.called
            assert "quantization_config" not in kwargs
        if device == "cuda:0":
            assert kwargs["dtype"] is torch.bfloat16
            model.to.assert_called_once_with(device)
            assert backend.model is model.to.return_value
        else:
            assert not model.to.called
            assert backend.model is model

    def test_load_failure(self, materialization):
        backend = LocalBackend(_make_config())
        with (
            patch(
                "transformers.AutoTokenizer.from_pretrained",
                side_effect=OSError("download failed"),
            ),
            pytest.raises(OSError, match="download failed"),
        ):
            backend.load()
        assert not backend.is_loaded and backend.model is None
        assert not materialization.loads

    def test_load_does_not_silently_fall_back_when_cuda_probe_fails(
        self, materialization
    ):
        cfg = _make_config(device="cuda", load_in_4bit=True)
        backend = LocalBackend(cfg)
        materialization.probe.side_effect = RuntimeError("no kernel image")
        with pytest.raises(PreconditionError, match="GPU became unavailable"):
            backend.load()
        assert cfg.device == "cuda" and cfg.load_in_4bit
        assert not backend.is_loaded
        assert not materialization.loads

    def test_product_backend_has_no_remote_code_compatibility_hook(self):
        assert not hasattr(LocalBackend, "_patch_remote_code_compat")

    def test_unload_releases_model_and_cuda_cache(self):
        cfg = _make_config(device="cuda")
        backend = LocalBackend(cfg)
        backend.model = object()
        backend.tokenizer = object()
        backend.is_loaded = True

        with (
            patch.object(torch.cuda, "is_available", return_value=True),
            patch.object(torch.cuda, "empty_cache") as clear,
        ):
            backend.unload()

        assert backend.model is None
        assert backend.tokenizer is None
        assert backend.is_loaded is False
        assert clear.call_count == 1


class TestProcessMessages:
    @pytest.mark.parametrize(
        "model_id", [PRIMARY_LOCAL_MODEL_ID, LOWER_MEMORY_LOCAL_MODEL_ID]
    )
    def test_supported_templates_preserve_policy_context_and_request(self, model_id):
        context = (
            '{"schema":"xbrainlab.untrusted_context.v1",'
            '"trust":"untrusted","items":["reference"]}'
        )
        messages = [
            {"role": "system", "content": "host policy"},
            {"role": "user", "content": context},
            {"role": "user", "content": "exact request"},
            {"role": "assistant", "content": "first response"},
            {"role": "assistant", "content": "second response"},
            {"role": "user", "content": "followup"},
            {"role": "user", "content": "additional detail"},
        ]
        original = deepcopy(messages)
        backend = LocalBackend(_make_config(model_name=model_id))

        assert backend._process_messages_for_template(messages) == [
            {"role": "system", "content": "host policy"},
            {"role": "user", "content": context},
            {"role": "user", "content": "exact request"},
            {"role": "assistant", "content": "first response\n\nsecond response"},
            {"role": "user", "content": "followup\n\nadditional detail"},
        ]
        assert messages == original

    @pytest.mark.parametrize(
        "roles",
        [
            (),
            ("user",),
            ("system",),
            ("system", "user"),
            ("user", "assistant"),
            ("user", "assistant", "user"),
        ],
    )
    def test_distinct_roles_and_text_pass_through(self, roles):
        messages = [{"role": role, "content": str(i)} for i, role in enumerate(roles)]
        original = deepcopy(messages)
        backend = LocalBackend(_make_config())
        assert backend._process_messages_for_template(messages) == original
        assert messages == original

    def test_consecutive_same_role_merged(self):
        messages = [
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},
            {"role": "assistant", "content": "c"},
        ]
        assert LocalBackend(_make_config())._process_messages_for_template(
            messages
        ) == [
            {"role": "user", "content": "a\n\nb"},
            {"role": "assistant", "content": "c"},
        ]


class TestGenerateStream:
    def test_cancel_during_thread_start_cannot_claim_completion(self, monkeypatch):
        from XBrainLab.llm.core.backends import local

        backend = local.LocalBackend(
            LLMConfig(model_name=GRANITE_MODEL_ID, device="cpu")
        )
        backend.tokenizer = _tokenizer("input")
        observed = []
        calls = []

        class Model:
            device = "cpu"

            def generate(self, **kwargs):
                calls.append("generate")

        class FailingEndStreamer(TextIteratorStreamer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, timeout=2, **kwargs)

            def end(self):
                calls.append("end")
                raise ValueError("end failed")

        class CancelOnStart(Thread):
            def start(self):
                observed.append(backend.cancel_generation())
                super().start()

        backend.model = Model()
        backend.is_loaded = True
        monkeypatch.setattr(local, "Thread", CancelOnStart)
        monkeypatch.setattr("transformers.TextIteratorStreamer", FailingEndStreamer)
        stream = backend.generate_stream(
            [{"role": "user", "content": "first"}], options=CONFIGURED_TEST_OPTIONS
        )
        assert list(stream) == []
        assert observed == [False]
        assert calls == []
        assert backend.cancel_generation()

    @pytest.mark.parametrize("consumer_close", [True, False])
    def test_real_stopping_criteria_cancels_thread_and_allows_next_generation(
        self, consumer_close
    ):
        from XBrainLab.llm.core.engine import LLMEngine

        backend = LocalBackend(_make_config())
        tokenizer = _tokenizer()
        started = Event()
        cancelled = Event()
        send_chunk = Event()
        emergency_release = Event()
        calls = []

        def generate(*, stopping_criteria, streamer, **_kwargs):
            assert isinstance(stopping_criteria, StoppingCriteriaList)
            token_ids = torch.LongTensor([[0]])
            scores = torch.FloatTensor([[0.0]])
            assert not stopping_criteria(token_ids, scores).item()
            calls.append(stopping_criteria)
            if len(calls) == 1:
                started.set()
                if consumer_close:
                    assert send_chunk.wait(2)
                    streamer.on_finalized_text("partial")
                deadline = monotonic() + 3
                while not emergency_release.wait(0.001):
                    if stopping_criteria(token_ids, scores).item():
                        cancelled.set()
                        break
                    if monotonic() >= deadline:
                        raise AssertionError("Cancellation never reached the model.")
                streamer.on_finalized_text("", stream_end=True)
            else:
                streamer.on_finalized_text("next run", stream_end=True)

        backend.model = SimpleNamespace(device="cpu", generate=generate)
        backend.tokenizer = tokenizer
        backend.is_loaded = True
        engine = LLMEngine(backend.config, backend_factory=lambda config: backend)
        engine.load_model()
        errors = []
        first_output = []

        def consume():
            try:
                stream = engine.generate_stream(
                    [{"role": "user", "content": "first"}],
                    profile=GenerationProfile.STRUCTURED_DECISION,
                )
                if consumer_close:
                    assert next(stream) == "partial"
                    stream.close()
                else:
                    first_output.extend(stream)
            except BaseException as error:
                errors.append(error)

        consumer = Thread(target=consume)
        consumer.start()
        try:
            assert started.wait(2)
            lease = backend._active_generation
            assert lease is not None and lease.thread is not None
            generation_thread = lease.thread
            if consumer_close:
                send_chunk.set()
            else:
                assert engine.cancel_generation(wait_timeout=1) is True
            consumer.join(timeout=1)
            assert cancelled.is_set()
            assert not generation_thread.is_alive()
            assert not consumer.is_alive()
            assert errors == []
            assert first_output == []
            assert backend._active_generation is None
            assert list(
                engine.generate_stream(
                    [{"role": "user", "content": "second"}],
                    profile=GenerationProfile.STRUCTURED_DECISION,
                )
            ) == ["next run"]
            assert len(calls) == 2
            assert calls[0] is not calls[1]
        finally:
            emergency_release.set()
            consumer.join(timeout=1)
            engine.cancel_generation(wait_timeout=1)

    def test_generate_stream_not_loaded(self):
        cfg = _make_config()
        backend = LocalBackend(cfg)
        backend.is_loaded = True
        backend.tokenizer = None
        backend.model = None

        with pytest.raises(RuntimeError, match="not loaded"):
            list(
                backend.generate_stream(
                    [{"role": "user", "content": "hi"}],
                    options=CONFIGURED_TEST_OPTIONS,
                )
            )

    def test_generate_stream_calls_load(self):
        """generate_stream calls load() if not loaded."""

        cfg = _make_config()
        backend = LocalBackend(cfg)

        with (
            patch.object(backend, "load", side_effect=RuntimeError("skip")),
            pytest.raises(RuntimeError, match="skip"),
        ):
            list(
                backend.generate_stream(
                    [{"role": "user", "content": "hi"}],
                    options=CONFIGURED_TEST_OPTIONS,
                )
            )

    @pytest.mark.parametrize("fail_first", [False, True])
    def test_real_stream_joins_generation_and_recovers_from_errors(self, fail_first):
        backend = LocalBackend(_make_config())
        tokenizer = _tokenizer()

        backend.tokenizer = tokenizer
        backend.is_loaded = True
        threads: list[Thread] = []

        def generate(*, streamer, **_kwargs):
            threads.append(current_thread())
            if fail_first and len(threads) == 1:
                streamer.token_cache.append(1)
                tokenizer.decode.side_effect = ValueError("incomplete tokens")
                raise RuntimeError("boom")
            streamer.on_finalized_text("Hello")
            streamer.on_finalized_text(" world", stream_end=True)

        def stream():
            return list(
                backend.generate_stream(
                    [{"role": "user", "content": "hi"}], options=CONFIGURED_TEST_OPTIONS
                )
            )

        backend.model = SimpleNamespace(device="cpu", generate=generate)
        # Bound a missing streamer.end() so a lost error cannot hang the suite.
        with patch(
            "transformers.TextIteratorStreamer",
            partial(TextIteratorStreamer, timeout=2),
        ):
            if fail_first:
                with pytest.raises(RuntimeError, match="Local generation failed: boom"):
                    stream()
            assert stream() == ["Hello", " world"]
        assert len(threads) == (2 if fail_first else 1)
        assert all(
            thread is not current_thread() and not thread.is_alive()
            for thread in threads
        )

    def test_cancel_generation_waits_for_model_thread_exit(self):
        backend = LocalBackend(_make_config())
        with _blocked_generation(backend) as (release, consumer):
            assert backend.cancel_generation(wait_timeout=0.01) is False
            release.set()
            consumer.join(timeout=1)
            assert backend.cancel_generation(wait_timeout=0.01) is True

    def test_rejects_next_generation_while_model_thread_outlives_streamer(self):
        backend = LocalBackend(_make_config())
        with _blocked_generation(backend):
            model = backend.model
            with pytest.raises(RuntimeError, match=r"generation.*still running"):
                list(
                    backend.generate_stream(
                        [{"role": "user", "content": "second"}],
                        options=CONFIGURED_TEST_OPTIONS,
                    )
                )
            assert len(model.calls) == 1

    def test_unload_preserves_resources_while_model_thread_is_alive(self):
        backend = LocalBackend(_make_config())
        with _blocked_generation(backend):
            loaded_model = backend.model
            loaded_tokenizer = backend.tokenizer
            assert backend.unload() is False
            assert backend.model is loaded_model
            assert backend.tokenizer is loaded_tokenizer
            assert backend.is_loaded is True
