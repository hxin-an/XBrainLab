from unittest.mock import MagicMock, patch

import pytest

from XBrainLab.llm.core.backends.local import LocalBackend
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.engine import LLMEngine
from XBrainLab.llm.core.generation import GenerationProfile


@pytest.mark.parametrize("mode", ["local", "api"])
def test_engine_lazily_loads_once_and_can_reload_after_release(materialization, mode):
    config = LLMConfig(device="cpu", load_in_4bit=False)
    config.inference_mode = mode
    engine = LLMEngine(config)
    assert engine.active_backend is None
    assert not materialization.loads
    previous = None
    for attempt in (1, 2):
        engine.load_model()
        backend = engine.active_backend
        assert isinstance(backend, LocalBackend)
        assert backend.config is config and backend is not previous
        assert backend.is_loaded
        assert backend.model is materialization.model
        assert backend.tokenizer is materialization.tokenizer
        engine.load_model()
        assert engine.active_backend is backend
        assert [kind for kind, *_ in materialization.loads] == [
            "tokenizer",
            "model",
        ] * attempt
        assert engine.close() and engine.close()
        assert engine.active_backend is None
        assert not backend.is_loaded
        assert backend.model is backend.tokenizer is None
        previous = backend


def _assert_inactive(engine):
    assert engine.active_backend is None
    with pytest.raises(RuntimeError, match="No active backend"):
        list(engine.generate_stream([], profile=GenerationProfile.STRUCTURED_DECISION))


@pytest.mark.parametrize("first_cleanup", [False, OSError("cleanup failed")])
@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("partial", [True, False])
def test_cleanup_retains_exact_backend_until_success(
    first_cleanup, injected, partial, monkeypatch
):
    backend = MagicMock()
    if partial:
        backend.load.side_effect = RuntimeError("partial load failed")
    backend.unload.side_effect = [first_cleanup] + ([False] if partial else []) + [True]
    factory = MagicMock(return_value=backend)
    if not injected:
        monkeypatch.setattr("XBrainLab.llm.core.backends.local.LocalBackend", factory)
    engine = LLMEngine(backend_factory=factory if injected else None)
    if partial:
        with pytest.raises(RuntimeError, match="partial load failed"):
            engine.load_model()
        _assert_inactive(engine)
    else:
        engine.load_model()
        assert engine.active_backend is backend
    assert backend.unload.call_count == int(partial)
    assert engine.close() is False
    assert backend.unload.call_count == 1 + int(partial)
    _assert_inactive(engine)
    with pytest.raises(RuntimeError, match="cleanup"):
        engine.load_model()
    engine.cancel_generation(wait_timeout=0.01)
    backend.cancel_generation.assert_called_once_with(wait_timeout=0.01)
    assert engine.close() and engine.close()
    assert backend.unload.call_count == 2 + int(partial)
    factory.assert_called_once_with(engine.config)
    backend.load.assert_called_once()


def test_engine_cleans_real_local_backend_after_partial_model_load(materialization):
    engine = LLMEngine(LLMConfig(device="cpu", load_in_4bit=False))
    with (
        patch(
            "transformers.AutoModelForCausalLM.from_pretrained",
            side_effect=RuntimeError("model load failed"),
        ),
        patch.object(
            LocalBackend, "unload", autospec=True, side_effect=LocalBackend.unload
        ) as unload,
    ):
        with pytest.raises(RuntimeError, match="model load failed"):
            engine.load_model()
        assert engine.active_backend is None
        assert unload.call_count == 1
        assert engine.close()
    assert [kind for kind, *_ in materialization.loads] == ["tokenizer"]
    unload.assert_called_once()
    backend = unload.call_args.args[0]
    assert backend.tokenizer is backend.model is None
    assert not backend.is_loaded


def test_remote_backend_modules_removed():
    import importlib.util

    assert importlib.util.find_spec("XBrainLab.llm.core.backends.api") is None
    assert importlib.util.find_spec("XBrainLab.llm.core.backends.gemini") is None


@pytest.mark.parametrize("retired_mode", ("api", "gemini"))
def test_retired_remote_mode_migrates_to_local_runtime(retired_mode: str) -> None:
    config = LLMConfig(inference_mode=retired_mode)

    assert config.inference_mode == "local"
    assert config.active_mode == "local"
