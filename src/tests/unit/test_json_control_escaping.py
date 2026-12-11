import json

import pytest

from src.llms.litellm_provider import _escape_json_controls


@pytest.mark.parametrize("control", ["\n", "\r", "\t", "\x00", "\x1f"])
def test_escaping_preserves_string_contents(control):
    text = f"before{control}after"
    written = '{"text":"' + text + '"}'
    escaped = _escape_json_controls(written)
    assert json.loads(escaped) == {"text": text}


def test_valid_json_is_unchanged():
    written = '{ "text": "é\\nline", "number": 3 }'
    assert _escape_json_controls(written) == written


@pytest.mark.parametrize(
    "written",
    ['{"text":"unfinished', '{"text": missing}', '{"text":"raw\nline",}'],
)
def test_other_syntax_errors_are_rejected(written):
    with pytest.raises(json.JSONDecodeError):
        _escape_json_controls(written)


def test_a_reply_fenced_by_a_subscription_proxy_is_read():
    from pathlib import Path
    from unittest.mock import patch

    from litellm import ModelResponse

    from src.core.flowspec.drafting import DraftOutput
    from src.llms.litellm_provider import LiteLLMProvider

    fenced = (
        Path(__file__).parents[1] / "fixtures/cliproxy/fenced-draft.txt"
    ).read_text()
    reply = ModelResponse(
        choices=[{"message": {"role": "assistant", "content": fenced}}]
    )
    provider = LiteLLMProvider("openai/claude-sonnet-4-5-20250929", 131072)
    with patch(
        "src.llms.litellm_provider.litellm.completion", return_value=reply
    ) as completion:
        written = provider.generate_structured(
            "Draft", DraftOutput, purpose="spec-draft"
        )
    assert completion.call_count == 1
    assert DraftOutput.model_validate_json(written).source.startswith(
        "# Neighbourhood Tool Library"
    )
