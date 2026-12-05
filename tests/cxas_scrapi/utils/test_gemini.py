# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import typing
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cxas_scrapi.utils.gemini import GeminiGenerate


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_with_parts_text_response(mock_genai: typing.Any) -> None:
    mock_genai.types.Part.from_text = lambda text: f"text:{text}"
    mock_genai.types.GenerateContentConfig = MagicMock()
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text="reply"
    )

    gen = GeminiGenerate(project_id="p", credentials=None)
    out = gen.generate_with_parts(
        parts=["a prompt", SimpleNamespace(name="audio_part")],
        system_prompt="sys",
        temperature=0.5,
    )
    assert out == "reply"
    _args, kwargs = fake_client.models.generate_content.call_args
    contents = kwargs["contents"]
    assert contents[0] == "text:a prompt"
    assert hasattr(contents[1], "name")


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_with_parts_returns_parsed_for_json_schema(
    mock_genai: typing.Any,
) -> None:
    mock_genai.types.Part.from_text = lambda text: f"t:{text}"
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        parsed={"k": "v"}, text=None
    )

    gen = GeminiGenerate(project_id="p")
    out = gen.generate_with_parts(
        parts=["x"],
        response_mime_type="application/json",
        response_schema=object,
        model_name="custom-model",
    )
    assert out == {"k": "v"}


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_with_parts_returns_none_on_failure(
    mock_genai: typing.Any,
) -> None:
    mock_genai.types.Part.from_text = lambda text: text
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.side_effect = RuntimeError("boom")

    gen = GeminiGenerate(project_id="p")
    assert gen.generate_with_parts(parts=["x"]) is None


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_with_parts_no_config_when_no_args(
    mock_genai: typing.Any,
) -> None:
    mock_genai.types.Part.from_text = lambda text: text
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text="ok"
    )
    gen = GeminiGenerate(project_id="p")
    out = gen.generate_with_parts(parts=["q"], temperature=None)
    assert out == "ok"
    _, kwargs = fake_client.models.generate_content.call_args
    assert kwargs["config"] is None


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_text_response(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text="hi"
    )
    gen = GeminiGenerate(project_id="p")
    assert gen.generate(prompt="p", system_prompt="s") == "hi"


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_returns_parsed_for_json_schema(
    mock_genai: typing.Any,
) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        parsed={"k": "v"}, text=None
    )
    gen = GeminiGenerate(project_id="p")
    out = gen.generate(
        prompt="p",
        response_mime_type="application/json",
        response_schema=object,
        model_name="custom",
    )
    assert out == {"k": "v"}


@patch("cxas_scrapi.utils.gemini.genai")
@patch("cxas_scrapi.utils.gemini.time.sleep")
def test_generate_returns_none_on_failure(
    mock_sleep: typing.Any, mock_genai: typing.Any
) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.side_effect = RuntimeError("boom")
    gen = GeminiGenerate(project_id="p")
    assert gen.generate(prompt="p") is None
    assert fake_client.models.generate_content.call_count == 5


@patch("cxas_scrapi.utils.gemini.genai")
@patch("cxas_scrapi.utils.gemini.time.sleep")
def test_generate_retries_transient_then_succeeds(
    mock_sleep: typing.Any, mock_genai: typing.Any
) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.side_effect = [
        RuntimeError("429 RESOURCE_EXHAUSTED"),
        SimpleNamespace(text="ok"),
    ]
    gen = GeminiGenerate(project_id="p")
    assert gen.generate(prompt="p") == "ok"
    assert fake_client.models.generate_content.call_count == 2
    assert mock_sleep.call_count == 1


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_no_config_when_no_args(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text="ok"
    )
    gen = GeminiGenerate(project_id="p")
    assert gen.generate(prompt="p", temperature=None) == "ok"
    _, kwargs = fake_client.models.generate_content.call_args
    assert kwargs["config"] is None


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_passes_thinking_level(mock_genai: typing.Any) -> None:
    """thinking_level='low' wraps a ThinkingConfig and forwards it."""
    sentinel_thinking = MagicMock(name="ThinkingConfig")
    mock_genai.types.ThinkingConfig.return_value = sentinel_thinking
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text="ok"
    )
    gen = GeminiGenerate(project_id="p")
    gen.generate(prompt="p", thinking_level="low")
    mock_genai.types.ThinkingConfig.assert_called_once_with(
        thinking_level="low"
    )
    _, kwargs = mock_genai.types.GenerateContentConfig.call_args
    assert kwargs["thinking_config"] is sentinel_thinking


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_with_parts_passes_thinking_level(
    mock_genai: typing.Any,
) -> None:
    sentinel_thinking = MagicMock(name="ThinkingConfig")
    mock_genai.types.ThinkingConfig.return_value = sentinel_thinking
    mock_genai.types.Part.from_text = lambda text: text
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text="ok"
    )
    gen = GeminiGenerate(project_id="p")
    gen.generate_with_parts(parts=["q"], thinking_level="medium")
    mock_genai.types.ThinkingConfig.assert_called_once_with(
        thinking_level="medium"
    )
    _, kwargs = mock_genai.types.GenerateContentConfig.call_args
    assert kwargs["thinking_config"] is sentinel_thinking


@patch("cxas_scrapi.utils.gemini.asyncio.sleep", new=AsyncMock())
@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_async_success_with_schema(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.aio.models.generate_content = AsyncMock(
        return_value=SimpleNamespace(parsed={"k": "v"}, text=None)
    )
    gen = GeminiGenerate(project_id="p", max_concurrent_requests=1)
    res = asyncio.run(
        gen.generate_async(
            prompt="x",
            system_prompt="s",
            response_mime_type="application/json",
            response_schema=object,
        )
    )
    assert res == {"k": "v"}


@patch("cxas_scrapi.utils.gemini.asyncio.sleep", new=AsyncMock())
@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_async_returns_text(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.aio.models.generate_content = AsyncMock(
        return_value=SimpleNamespace(text="resp")
    )
    gen = GeminiGenerate(project_id="p", max_concurrent_requests=1)
    res = asyncio.run(gen.generate_async(prompt="x", temperature=None))
    assert res == "resp"


@patch("cxas_scrapi.utils.gemini.asyncio.sleep", new=AsyncMock())
@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_async_quota_then_success(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    quota = RuntimeError("RESOURCE_EXHAUSTED 429")
    fake_client.aio.models.generate_content = AsyncMock(
        side_effect=[quota, SimpleNamespace(text="ok")]
    )
    gen = GeminiGenerate(project_id="p", max_concurrent_requests=1)
    res = asyncio.run(
        gen.generate_async(prompt="x", max_retries=3, base_delay_seconds=0)
    )
    assert res == "ok"


@patch("cxas_scrapi.utils.gemini.asyncio.sleep", new=AsyncMock())
@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_async_all_retries_fail(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    fake_client.aio.models.generate_content = AsyncMock(
        side_effect=RuntimeError("boom")
    )
    gen = GeminiGenerate(project_id="p", max_concurrent_requests=1)
    res = asyncio.run(
        gen.generate_async(prompt="x", max_retries=2, base_delay_seconds=0)
    )
    assert res is None


@patch("cxas_scrapi.utils.gemini.genai")
def test_generate_async_zero_retries_returns_none(
    mock_genai: typing.Any,
) -> None:
    """`max_retries=0` skips the loop entirely — falls through to None."""
    fake_client = MagicMock()
    mock_genai.Client.return_value = fake_client
    gen = GeminiGenerate(project_id="p", max_concurrent_requests=1)
    res = asyncio.run(gen.generate_async(prompt="x", max_retries=0))
    assert res is None


@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_sdk_success(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    fake_client.decisions.create.return_value = SimpleNamespace(
        prompt_feedback=None,
        answers={
            "q0": SimpleNamespace(noul=0.94, confidence=0.94),
            "q1": SimpleNamespace(noul=0.12, confidence=0.88),
        },
    )
    mock_genai.Client.return_value = fake_client

    gen = GeminiGenerate(project_id="p", location="global")
    res = gen.create_decision(
        input_text="User: hi\nAgent: hello",
        questions={
            "q0": {"type": "noul", "instructions": "Did the agent greet?"},
            "q1": {"type": "noul", "instructions": "Did the agent transfer?"},
        },
    )
    assert res == {
        "q0": {"noul": 0.94, "confidence": 0.94},
        "q1": {"noul": 0.12, "confidence": 0.88},
    }
    fake_client.decisions.create.assert_called_once_with(
        model="gemini-decision-exp",
        input="User: hi\nAgent: hello",
        questions={
            "q0": {"type": "noul", "instructions": "Did the agent greet?"},
            "q1": {"type": "noul", "instructions": "Did the agent transfer?"},
        },
    )


@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_forces_global_location(
    mock_genai: typing.Any,
) -> None:
    fake_client = MagicMock()
    fake_client.decisions.create.return_value = SimpleNamespace(
        prompt_feedback=None,
        answers={"q0": SimpleNamespace(noul=0.9, confidence=0.9)},
    )
    mock_genai.Client.return_value = fake_client

    gen = GeminiGenerate(project_id="p", location="us-central1")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
    )
    assert res == {"q0": {"noul": 0.9, "confidence": 0.9}}
    mock_genai.Client.assert_called_once_with(
        vertexai=True,
        project="p",
        location="global",
        credentials=None,
    )


@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_safety_block_returns_none(
    mock_genai: typing.Any,
) -> None:
    fake_client = MagicMock()
    fake_client.decisions.create.return_value = SimpleNamespace(
        prompt_feedback=SimpleNamespace(block_reason="SAFETY"),
        answers={},
    )
    mock_genai.Client.return_value = fake_client

    gen = GeminiGenerate(project_id="p")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
    )
    assert res is None
    assert fake_client.decisions.create.call_count == 1


@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_non_retryable_404_fails_fast(
    mock_genai: typing.Any,
) -> None:
    class _NotFoundError(Exception):
        status_code = 404

    fake_client = MagicMock()
    fake_client.decisions.create.side_effect = _NotFoundError("NOT_FOUND")
    mock_genai.Client.return_value = fake_client

    gen = GeminiGenerate(project_id="p")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
    )
    assert res is None
    assert fake_client.decisions.create.call_count == 1


@patch("requests.post")
@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_rest_fallback_when_sdk_lacks_decisions(
    mock_genai: typing.Any, mock_post: typing.Any
) -> None:
    # Simulate an older google-genai Client without a `.decisions` attribute.
    mock_genai.Client.return_value = SimpleNamespace()
    fake_creds = SimpleNamespace(valid=True, expired=False, token="tok-123")
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "answers": {"q0": {"type": "noul", "noul": 0.87, "confidence": 0.87}}
    }
    mock_post.return_value = fake_resp

    gen = GeminiGenerate(project_id="my-proj", credentials=fake_creds)
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
        model_name="gemini-decision-exp",
    )
    assert res == {"q0": {"noul": 0.87, "confidence": 0.87}}
    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert (
        args[0]
        == "https://aiplatform.googleapis.com/v1beta1/projects/my-proj/locations/global/decisions"
    )
    assert kwargs["headers"]["Authorization"] == "Bearer tok-123"
    assert kwargs["json"]["model"] == "gemini-decision-exp"


@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_project_and_endpoint_override(
    mock_genai: typing.Any,
) -> None:
    fake_client = MagicMock()
    fake_client.decisions.create.return_value = SimpleNamespace(
        prompt_feedback=None,
        answers={"q0": SimpleNamespace(noul=0.91, confidence=0.91)},
    )
    mock_genai.Client.return_value = fake_client

    gen = GeminiGenerate(project_id="app-project", location="global")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
        project_id="decisions-project",
        endpoint="https://custom-aiplatform.example.com/",
    )
    assert res == {"q0": {"noul": 0.91, "confidence": 0.91}}
    mock_genai.Client.assert_called_once_with(
        vertexai=True,
        project="decisions-project",
        location="global",
        credentials=None,
        http_options={
            "base_url": "https://custom-aiplatform.example.com"
        },
    )


@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_gemini_api_key_sdk(mock_genai: typing.Any) -> None:
    fake_client = MagicMock()
    fake_client.decisions.create.return_value = SimpleNamespace(
        prompt_feedback=None,
        answers={"q0": SimpleNamespace(noul=0.93, confidence=0.93)},
    )
    mock_genai.Client.return_value = fake_client

    gen = GeminiGenerate(project_id="app-project", location="global")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
        api_key="test-api-key",
    )
    assert res == {"q0": {"noul": 0.93, "confidence": 0.93}}
    mock_genai.Client.assert_called_once_with(
        vertexai=False,
        api_key="test-api-key",
        http_options={"api_version": "v1beta"},
    )
    # Plaintext api_key must not appear in thread-local cache keys.
    cache_keys = list(gen._thread_local.decisions_clients.keys())
    assert all("test-api-key" not in str(k) for k in cache_keys)
    fake_client.decisions.create.assert_called_once_with(
        model="gemini-decision-1",
        input="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
    )


@patch("requests.post")
@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_rest_includes_quota_project_and_filters_nan(
    mock_genai: typing.Any, mock_post: typing.Any
) -> None:
    mock_genai.Client.return_value = SimpleNamespace()
    fake_creds = SimpleNamespace(
        valid=True,
        expired=False,
        token="tok-456",
        quota_project_id="my-quota-proj",
    )
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "answers": {
            "q0": {"type": "noul", "noul": 0.91, "confidence": 0.91},
            "q1": {"type": "noul", "noul": float("nan"), "confidence": 0.5},
        }
    }
    mock_post.return_value = fake_resp

    gen = GeminiGenerate(project_id="app-project", credentials=fake_creds)
    res = gen.create_decision(
        input_text="trace",
        questions={
            "q0": {"type": "noul", "instructions": "Q0?"},
            "q1": {"type": "noul", "instructions": "Q1?"},
        },
    )
    assert res == {"q0": {"noul": 0.91, "confidence": 0.91}}
    _, kwargs = mock_post.call_args
    assert kwargs["headers"]["x-goog-user-project"] == "my-quota-proj"


@patch("requests.post")
@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_rest_safety_block_camel_case(
    mock_genai: typing.Any, mock_post: typing.Any
) -> None:
    mock_genai.Client.return_value = SimpleNamespace()
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "promptFeedback": {"blockReason": "SAFETY"},
    }
    mock_post.return_value = fake_resp

    gen = GeminiGenerate(project_id="app-project")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
        api_key="secret-key-xyz",
    )
    assert res is None
    assert mock_post.call_count == 1


@patch("requests.post")
@patch("cxas_scrapi.utils.gemini.genai")
def test_create_decision_gemini_api_key_rest_fallback(
    mock_genai: typing.Any, mock_post: typing.Any
) -> None:
    mock_genai.Client.return_value = SimpleNamespace()
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "answers": {"q0": {"type": "noul", "noul": 0.82, "confidence": 0.82}}
    }
    mock_post.return_value = fake_resp

    gen = GeminiGenerate(project_id="app-project")
    res = gen.create_decision(
        input_text="trace",
        questions={"q0": {"type": "noul", "instructions": "Q?"}},
        api_key="test-api-key",
    )
    assert res == {"q0": {"noul": 0.82, "confidence": 0.82}}
    args, kwargs = mock_post.call_args
    assert (
        args[0]
        == "https://generativelanguage.googleapis.com/v1beta/decisions"
    )
    assert kwargs["headers"]["x-goog-api-key"] == "test-api-key"
    assert kwargs["json"]["model"] == "gemini-decision-1"
