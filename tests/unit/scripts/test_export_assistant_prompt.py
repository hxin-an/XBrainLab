"""Developer prompt-export contract tests."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts.validation.export_assistant_prompt import (
    _source_identity,
    export_prompt_dossier,
)
from scripts.validation.run_stable_assistant_model_eval import ProductRAGContextEvidence
from XBrainLab.llm.core.backends.local import LocalBackend


@pytest.mark.parametrize("product_rag", [False, True])
def test_continuation_export_requires_real_capture_before_retrieval_or_tokenizer(
    tmp_path, product_rag
):
    import json

    from scripts.validation.run_stable_assistant_model_eval import ROOT

    cases = json.loads(
        (
            ROOT / "scripts/validation/stable_assistant_clarification_cases.json"
        ).read_text()
    )
    output = tmp_path / "continuation.md"
    with (
        patch(
            "scripts.validation.export_assistant_prompt.ProcessRAGRetrieverLifecycle"
        ) as rag,
        patch(
            "scripts.validation.export_assistant_prompt._load_pinned_tokenizer"
        ) as tokenizer,
    ):
        for case in cases:
            with pytest.raises(ValueError, match="is retired"):
                export_prompt_dossier(case["id"], output, product_rag=product_rag)
    rag.assert_not_called()
    tokenizer.assert_not_called()
    assert not output.exists()


def test_exporter_writes_exact_processed_and_rendered_prompt_without_model_load(
    tmp_path: Path,
) -> None:
    tokenizer = MagicMock()
    tokenizer.apply_chat_template.side_effect = (
        lambda messages, *, tokenize, add_generation_prompt: (
            [101, 102, 103]
            if tokenize
            else "<rendered>" + "|".join(item["role"] for item in messages)
        )
    )
    tokenizer.encode.return_value = [101, 102, 103]
    output = tmp_path / "missing-bandpass.md"

    with (
        patch(
            "scripts.validation.export_assistant_prompt._load_pinned_tokenizer",
            return_value=tokenizer,
        ) as load_tokenizer,
        patch(
            "XBrainLab.llm.core.backends.local.LocalBackend.load",
            autospec=True,
        ) as load_model,
        patch.object(
            LocalBackend,
            "_fit_prompt_to_runtime_context",
            autospec=True,
            return_value="<fitted>system|user|assistant|user",
        ) as fit_prompt,
    ):
        dossier = export_prompt_dossier("missing_bandpass_en", output)

    rendered = output.read_text(encoding="utf-8")
    assert load_tokenizer.call_count == 1
    load_model.assert_not_called()
    assert dossier["case_id"] == "missing_bandpass_en"
    assert dossier["model"]["id"] == "ibm-granite/granite-4.0-micro"
    assert dossier["final_prompt"]["token_count"] == 3
    assert dossier["final_prompt"]["content"] == "<fitted>system|user|assistant|user"
    assert fit_prompt.call_args.kwargs["max_input_tokens"] == 7_680
    assert "## Raw messages" in rendered
    assert "## Processed messages" in rendered
    assert "## Final rendered prompt" in rendered
    assert "<fitted>system|user|assistant|user" in rendered


def test_source_identity_marks_uncommitted_prompt_changes_as_dirty() -> None:
    with (
        patch(
            "scripts.validation.export_assistant_prompt.shutil.which",
            return_value="/usr/bin/git",
        ),
        patch(
            "scripts.validation.export_assistant_prompt.subprocess.check_output",
            side_effect=[
                "abc123\n",
                " M scripts/validation/export_assistant_prompt.py\n",
            ],
        ),
    ):
        identity = _source_identity()

    assert identity == {
        "head_sha": "abc123",
        "clean_except_protected_settings": False,
        "changes_excluding_protected_settings": [
            " M scripts/validation/export_assistant_prompt.py"
        ],
    }


def test_exporter_marks_product_rag_context_when_requested(tmp_path: Path) -> None:
    tokenizer = MagicMock()
    tokenizer.apply_chat_template.side_effect = (
        lambda _messages, *, tokenize, add_generation_prompt: (
            [101] if tokenize else "<rendered>"
        )
    )
    tokenizer.encode.return_value = [101]
    output = tmp_path / "product-rag.md"
    evidence = ProductRAGContextEvidence(
        protocol="product_process_rag.v1",
        sequence=1,
        trajectory_case_id="case",
        query="load data",
        allowed_tool_names=("import_eeg_data",),
        status="retrieved",
        error=None,
        context_item_ids=("gold-1",),
        assembled_context_item_ids=("gold-1",),
        context_sha256="abc",
    )
    with (
        patch(
            "scripts.validation.export_assistant_prompt.build_product_rag_case_messages",
            return_value=(
                {"case_id": "case", "user_input": "load data"},
                [{"role": "user", "content": "load data"}],
                evidence,
            ),
        ) as build_rag,
        patch(
            "scripts.validation.export_assistant_prompt._load_pinned_tokenizer",
            return_value=tokenizer,
        ),
        patch.object(
            LocalBackend,
            "_fit_prompt_to_runtime_context",
            autospec=True,
            return_value="<fitted>",
        ),
    ):
        dossier = export_prompt_dossier("case", output, product_rag=True)

    assert build_rag.call_count == 1
    assert dossier["rag_context"]["protocol"] == "product_process_rag.v1"
    assert dossier["rag_context"]["context_item_ids"] == ["gold-1"]
    assert "Prompt context protocol: `product_process_rag.v1`" in output.read_text(
        encoding="utf-8"
    )
