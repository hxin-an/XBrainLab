import pytest

from XBrainLab.llm.core.generation import (
    STRUCTURED_DECISION_MAX_NEW_TOKENS,
    GenerationProfile,
    ResolvedGenerationOptions,
    resolve_generation_options,
)


@pytest.mark.parametrize("sample,temperature", [(False, 0.7), (True, 0.0), (True, 0.4)])
def test_informational_sampling(sample, temperature):
    options = resolve_generation_options(
        profile=GenerationProfile.INFORMATIONAL_TEXT,
        max_new_tokens=768,
        do_sample=sample,
        temperature=temperature,
        top_p=0.85,
    )
    if temperature == 0.4:
        assert options == ResolvedGenerationOptions(
            max_new_tokens=768, do_sample=True, temperature=0.4, top_p=0.85
        )
    else:
        assert options == ResolvedGenerationOptions(max_new_tokens=768, do_sample=False)


def test_structured_decision_is_greedy_and_code_capped():
    options = resolve_generation_options(
        profile=GenerationProfile.STRUCTURED_DECISION,
        max_new_tokens=8192,
        do_sample=True,
        temperature=0.7,
        top_p=0.9,
    )
    assert options == ResolvedGenerationOptions(
        max_new_tokens=STRUCTURED_DECISION_MAX_NEW_TOKENS, do_sample=False
    )


@pytest.mark.parametrize(
    "invalid", [True, 1.0, float("nan"), float("inf"), float("-inf"), "128"]
)
def test_resolved_options_require_exact_positive_integer_output_budget(invalid):
    with pytest.raises(ValueError, match="positive integer"):
        ResolvedGenerationOptions(max_new_tokens=invalid, do_sample=False)


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("temperature", 0.0),
        *(
            (key, value)
            for key in ("temperature", "top_p")
            for value in (True, float("nan"), float("inf"))
        ),
    ],
)
def test_invalid_sampling(field, invalid):
    values = {"temperature": 0.7, "top_p": 0.9, field: invalid}
    with pytest.raises(
        ValueError, match="positive temperature" if invalid == 0.0 else None
    ):
        ResolvedGenerationOptions(max_new_tokens=128, do_sample=True, **values)


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("max_new_tokens", True),
        ("max_new_tokens", 128.0),
        ("max_new_tokens", "128"),
        ("do_sample", 1),
        ("do_sample", "false"),
        ("temperature", "0.7"),
        ("top_p", "0.9"),
    ],
)
def test_reject_coercible_wrong_types(field, invalid):
    values = {
        "max_new_tokens": 128,
        "do_sample": True,
        "temperature": 0.7,
        "top_p": 0.9,
    }
    values[field] = invalid
    with pytest.raises(ValueError):
        resolve_generation_options(
            profile=GenerationProfile.INFORMATIONAL_TEXT, **values
        )
