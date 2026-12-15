from unittest.mock import patch

import pytest

from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.engine import LLMEngine
from XBrainLab.llm.core.generation import (
    GenerationProfile,
    ResolvedGenerationOptions,
)


@pytest.mark.parametrize(
    "profile,chunks",
    [
        (GenerationProfile.INFORMATIONAL_TEXT, ["chunk1", "chunk2"]),
        (GenerationProfile.STRUCTURED_DECISION, ["chunk"]),
    ],
)
def test_active_backend_receives_resolved_generation_profile(profile, chunks):
    config = LLMConfig(inference_mode="local")
    engine = LLMEngine(config)
    assert engine.config.inference_mode == "local"
    assert engine.active_backend is None
    with patch("XBrainLab.llm.core.backends.local.LocalBackend") as factory:
        backend = factory.return_value
        backend.generate_stream.return_value = iter(chunks)
        engine.load_model()
        assert list(engine.generate_stream(["msg"], profile=profile)) == chunks
    expected = (
        ResolvedGenerationOptions(
            max_new_tokens=config.max_new_tokens,
            do_sample=True,
            temperature=config.temperature,
            top_p=config.top_p,
        )
        if profile is GenerationProfile.INFORMATIONAL_TEXT
        else ResolvedGenerationOptions(max_new_tokens=512, do_sample=False)
    )
    backend.generate_stream.assert_called_once_with(["msg"], options=expected)
