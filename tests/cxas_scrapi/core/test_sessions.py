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

import base64
import json
import queue
import sys
import threading
import time
import typing
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from google.cloud.ces_v1beta import types
from google.protobuf import json_format

from cxas_scrapi.core.response_parser import ParsedSessionResponse
from cxas_scrapi.core.sessions import (
    AgentTurnManager,
    BidiInteractiveSession,
    BidiSessionHandler,
    Modality,
    Sessions,
)


class FakeRunSessionResponse:
    __hash__ = None

    def __init__(
        self, outputs: typing.Any = None, **kwargs: typing.Any
    ) -> None:
        self.outputs = outputs or []

    def __eq__(self, other: typing.Any) -> typing.Any:
        return self.outputs == other.outputs


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_sessions_init(mock_client_cls: typing.Any) -> None:
    """Test Sessions initialization."""
    sessions = Sessions(
        app_name="projects/p/locations/l/apps/a",
        deployment_id="d1",
    )
    assert sessions.app_name == "projects/p/locations/l/apps/a"
    assert sessions.deployment_id == "d1"


def test_get_file_data(tmp_path: typing.Any) -> None:
    """Test static method get_file_data."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("hello world")

    res = Sessions.get_file_data(str(test_file))
    assert res["mime_type"] == "text/plain"
    assert res["data"] == b"hello world"

    with pytest.raises(FileNotFoundError):
        Sessions.get_file_data("non_existent_file.txt")


@patch("cxas_scrapi.core.sessions.types")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_run_session_basic(
    mock_client_cls: typing.Any, mock_types: typing.Any
) -> None:
    """Test Sessions.run basic functionality."""
    mock_client = mock_client_cls.return_value
    # Use FakeRunSessionResponse for mock response
    mock_types.RunSessionResponse.side_effect = FakeRunSessionResponse

    mock_response = FakeRunSessionResponse(outputs=[{"text": "response"}])
    mock_client.run_session.return_value = mock_response

    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    res = sessions.run(session_id="s1", text="hello")

    # verify contents match
    assert res.outputs == mock_response.outputs
    mock_client.run_session.assert_called_once()

    # Verify the request args
    call_args = mock_client.run_session.call_args[1]["request"]
    assert (
        getattr(call_args, "config", getattr(call_args, "_config", None))
        is not None
    )
    # We just ensure it was called since proto-plus
    # handles the object construction


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_run_session_advanced(mock_client_cls: typing.Any) -> None:
    """Test Sessions.run with multiple parameters."""
    mock_client = mock_client_cls.return_value
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    sessions.run(
        session_id="s1",
        event="custom_event",
        event_vars={"key": "val"},
        blob=b"image_data",
        blob_mime_type="image/jpeg",
        variables={"var1": "value1"},
        deployment_id="dep1",
    )

    mock_client.run_session.assert_called_once()


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_send_event(mock_client_cls: typing.Any) -> None:
    """Test Sessions.send_event."""
    mock_client = mock_client_cls.return_value
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    sessions.send_event("unique_id", "my_event", {"var1": "val1"})

    mock_client.run_session.assert_called_once()

    call_kwargs = mock_client.run_session.call_args.kwargs
    args = mock_client.run_session.call_args.args
    request = call_kwargs.get("request") or args[0]

    assert dict(request.inputs[0].variables) == {"var1": "val1"}
    assert request.inputs[1].event.event == "my_event"


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_parse_result_with_diagnostic_info(mock_client_cls: typing.Any) -> None:
    """Test parse_result with a full diagnostic trace ensures no crash."""
    mock_display = MagicMock()
    mock_html = MagicMock(side_effect=lambda x: x)
    sys.modules["IPython"] = MagicMock()
    sys.modules["IPython.display"] = MagicMock(
        display=mock_display, HTML=mock_html
    )

    session = Sessions(app_name="projects/p/locations/l/apps/a")

    response = types.RunSessionResponse(
        outputs=[
            {
                "diagnostic_info": {
                    "messages": [
                        {"role": "user", "chunks": [{"text": "Hello user"}]},
                        {
                            "role": "agent",
                            "chunks": [
                                {"text": "Hi back"},
                                {
                                    "tool_call": {
                                        "tool": "my_tool",
                                        "args": {"k": "v"},
                                    }
                                },
                            ],
                        },
                    ]
                }
            }
        ]
    )

    session.parse_result(response)

    # Cleanup
    del sys.modules["IPython"]
    del sys.modules["IPython.display"]


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_parse_result_fallback(mock_client_cls: typing.Any) -> None:
    """Test parse_result without diagnostic info but
    with basic and tool responses ensures no crash."""
    mock_display = MagicMock()
    mock_html = MagicMock(side_effect=lambda x: x)
    sys.modules["IPython"] = MagicMock()
    sys.modules["IPython.display"] = MagicMock(
        display=mock_display, HTML=mock_html
    )

    session = Sessions(app_name="projects/p/locations/l/apps/a")

    response = types.RunSessionResponse(
        outputs=[
            {
                "text": "Fallback text",
                "tool_calls": {
                    "tool_calls": [
                        {"tool": "basic_tool", "args": {"foo": "bar"}}
                    ]
                },
            }
        ]
    )

    session.parse_result(response)

    # Cleanup
    del sys.modules["IPython"]
    del sys.modules["IPython.display"]


@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
@patch("cxas_scrapi.core.sessions.Sessions.async_bidi_run_session")
def test_run_session_audio_modality_text_inputs(
    mock_async_run: typing.Any,
    mock_client_cls: typing.Any,
    mock_check_reqs: typing.Any,
) -> None:
    """Test Sessions.run handles text inputs for audio modality (TTS)."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    # Mock text_to_speech_bytes internally or just rely on
    # AudioTransformer mock if we had one
    # But AudioTransformer is instantiated inside run,
    # so we need to patch it.
    with patch("cxas_scrapi.core.sessions.AudioTransformer") as MockTransformer:
        mock_transformer = MockTransformer.return_value
        mock_transformer.text_to_speech_bytes.side_effect = (
            lambda text, **kwargs: {
                "audio_bytes": b"tts_" + text.encode(),
                "text": text,
            }
        )

        sessions.run(
            session_id="s1", text=["Hello", "World"], modality=Modality.AUDIO
        )

        mock_async_run.assert_called_once()
        call_kwargs = mock_async_run.call_args[1]

        # Verify inputs are transformed
        inputs = call_kwargs["inputs"]
        assert len(inputs) == 2
        assert inputs[0]["audio"]["audio"] == b"tts_Hello"
        assert inputs[1]["audio"]["audio"] == b"tts_World"


@patch("cxas_scrapi.core.sessions.types")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_run_session_text_multi_inputs_aggregation(
    mock_client_cls: typing.Any, mock_types: typing.Any
) -> None:
    """Test Sessions.run aggregates outputs from multiple text inputs."""
    mock_client = mock_client_cls.return_value
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    # Setup mock types
    mock_types.RunSessionResponse.side_effect = FakeRunSessionResponse

    # Mock responses for each input
    # Use SimpleNamespace to support attribute access like real proto objects

    response1 = FakeRunSessionResponse(
        outputs=[SimpleNamespace(text="Response 1")]
    )
    response2 = FakeRunSessionResponse(
        outputs=[SimpleNamespace(text="Response 2")]
    )

    # side_effect to return different responses for consecutive calls
    mock_client.run_session.side_effect = [response1, response2]

    res = sessions.run(
        session_id="s1", text=["Input 1", "Input 2"], modality=Modality.TEXT
    )

    # Verify run_session was called twice
    assert mock_client.run_session.call_count == 2

    # Verify the result contains outputs from both responses
    assert len(res.outputs) == 2
    assert res.outputs[0].text == "Response 1"
    assert res.outputs[1].text == "Response 2"


def test_agent_turn_manager_basic() -> None:
    manager = AgentTurnManager(sample_rate=16000, sample_width=2)
    assert not manager.is_agent_done_talking()

    # 1 second of audio (16000 * 2 = 32000 bytes)
    manager.add_audio(b"\x01" * 32000)
    manager.mark_turn_completed()

    # Just completed, current time is roughly 0 seconds since start
    assert not manager.is_agent_done_talking()

    # Force the start time to be 2 seconds ago
    manager.first_audio_received_time = time.time() - 2.0
    assert manager.is_agent_done_talking()


def test_agent_turn_manager_no_audio() -> None:
    manager = AgentTurnManager()
    manager.mark_turn_completed()
    # If no audio was ever received, it should be done immediately
    assert manager.is_agent_done_talking()


def test_agent_turn_manager_multi_stream_keeps_all_audio() -> None:
    manager = AgentTurnManager(sample_rate=16000, sample_width=2)

    # Multi-stream (default) mode performs no RMS/VAD filtering, so even
    # all-zero audio counts toward playback time.
    manager.add_audio(b"\x00" * 32000)
    assert manager.len_audio_bytes_received == 32000


def test_bidi_session_handler_mode_selection() -> None:
    config = {"session": "s"}
    handler = BidiSessionHandler(
        location="us", token="fake", config=config, inputs=[]
    )
    assert handler.interactive is False
    assert handler.agent_turn_manager.interactive is False

    interactive_handler = BidiSessionHandler(
        location="us",
        token="fake",
        config=config,
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
    )
    assert interactive_handler.interactive is True
    assert interactive_handler.agent_turn_manager.interactive is True


def test_agent_turn_manager_silence_filtering() -> None:
    manager = AgentTurnManager(
        sample_rate=16000, sample_width=2, interactive=True
    )

    # Add low energy silence / comfort noise (all zeroes)
    manager.add_audio(b"\x00" * 32000)
    assert manager.len_audio_bytes_received == 0  # Discarded due to low RMS

    # Add high energy speech (value 4095)
    manager.add_audio(b"\xff\x0f" * 16000)
    assert manager.len_audio_bytes_received == 32000  # Kept

    # Mark turn completed and try to add more speech
    manager.mark_turn_completed()
    manager.add_audio(b"\xff\x0f" * 16000)
    # Ignored because turn completed
    assert manager.len_audio_bytes_received == 32000


@patch("cxas_scrapi.core.sessions.websocket.WebSocketApp")
@patch("cxas_scrapi.core.sessions.threading.Thread")
def test_bidi_session_handler_run(
    mock_thread: typing.Any, mock_ws_app: typing.Any
) -> None:
    # Configure mock thread so is_alive() returns False (no timeout)
    mock_thread.return_value.is_alive.return_value = False

    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    inputs = [{"text": "Hello"}]
    handler = BidiSessionHandler(
        location="us", token="fake_token", config=config, inputs=inputs
    )

    handler.run()

    mock_ws_app.assert_called_once()
    mock_thread.assert_called_once()

    assert handler.outputs == []


def test_bidi_session_handler_on_message() -> None:
    config = {"session": "s"}
    handler = BidiSessionHandler(
        location="us", token="fake", config=config, inputs=[]
    )

    # Construct a valid JSON representing BidiSessionServerMessage
    # with a session_output containing turn_completed

    mock_response = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(turn_completed=True)
    )
    json_data = json_format.MessageToJson(
        mock_response._pb, preserving_proto_field_name=False
    )

    mock_ws = MagicMock()
    handler._on_message(mock_ws, json_data)

    assert len(handler.outputs) == 1
    assert handler.agent_turn_manager.turn_completed_flag is True


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_send_inputs(mock_sleep: typing.Any) -> None:
    config = {"session": "session_123"}
    audio_msg = {"audio": b"fake_audio", "text": "Hello"}
    inputs = [{"audio": audio_msg}]
    handler = BidiSessionHandler(
        location="us", token="fake", config=config, inputs=inputs
    )

    handler.ws_app = MagicMock()
    handler.agent_turn_manager.is_agent_done_talking = MagicMock(
        return_value=True
    )

    handler._send_inputs()

    assert handler.ws_app.send.call_count > 0
    # First send should be config
    first_call_arg = handler.ws_app.send.call_args_list[0][0][0]
    assert isinstance(first_call_arg, str)


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_create_session_id(mock_client_cls: typing.Any) -> None:
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sess_id = sessions.create_session_id()
    assert sess_id is not None
    assert "/" not in sess_id


@patch("cxas_scrapi.core.sessions.json_format.MessageToJson")
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_send_audio_message_with_variables(
    mock_sleep: typing.Any, mock_to_json: typing.Any
) -> None:
    mock_to_json.return_value = "{}"
    config = {"session": "session_123"}
    audio_msg = {
        "audio": b"fake_audio",
        "text": "Hello",
        "variables": {"var": "val"},
    }
    inputs = [{"audio": audio_msg}]
    handler = BidiSessionHandler(
        location="us", token="fake", config=config, inputs=inputs
    )

    handler.ws_app = MagicMock()
    handler.agent_turn_manager.is_agent_done_talking = MagicMock(
        return_value=True
    )

    handler._send_inputs()

    # Verify that MessageToJson was called with variables in SessionInput
    calls = mock_to_json.call_args_list
    found_vars = False
    for call in calls:
        args = call.args
        if args:
            msg_pb = args[0]
            try:
                msg_dict = json_format.MessageToDict(msg_pb)
                ri = msg_dict.get("realtimeInput", {})
                if ri.get("variables") == {"var": "val"}:
                    found_vars = True
                    break
            except Exception:
                pass
    assert found_vars is True


@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
@patch("cxas_scrapi.core.sessions.Sessions.async_bidi_run_session")
def test_run_session_audio_modality_variables_all_turns(
    mock_async_run: typing.Any,
    mock_client_cls: typing.Any,
    mock_check_reqs: typing.Any,
) -> None:
    """Test Sessions.run attaches variables to all turns in audio modality."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    with patch("cxas_scrapi.core.sessions.AudioTransformer") as MockTransformer:
        mock_transformer = MockTransformer.return_value
        mock_transformer.text_to_speech_bytes.side_effect = (
            lambda text, **kwargs: {
                "audio_bytes": b"tts_" + text.encode(),
                "text": text,
            }
        )

        sessions.run(
            session_id="s1",
            text=["Hello", "World"],
            modality=Modality.AUDIO,
            variables={"v": "1"},
        )

        mock_async_run.assert_called_once()
        call_kwargs = mock_async_run.call_args[1]

        inputs = call_kwargs["inputs"]
        assert len(inputs) == 2
        assert inputs[0]["audio"]["variables"] == {"v": "1"}
        assert inputs[1]["audio"]["variables"] == {"v": "1"}


@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
@patch("cxas_scrapi.core.sessions.Sessions.async_bidi_run_session")
def test_run_session_audio_modality_voice_config(
    mock_async_run: typing.Any,
    mock_client_cls: typing.Any,
    mock_check_reqs: typing.Any,
) -> None:
    """Test Sessions.run propagates voice_config to AudioTransformer."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    with patch("cxas_scrapi.core.sessions.AudioTransformer") as MockTransformer:
        mock_transformer = MockTransformer.return_value
        mock_transformer.text_to_speech_bytes.side_effect = (
            lambda text, **kwargs: {
                "audio_bytes": b"tts_" + text.encode(),
                "text": text,
            }
        )

        custom_voice = {
            "language_code": "fr-FR",
            "voice_name": "fr-FR-Standard-G",
        }
        sessions.run(
            session_id="s1",
            text=["Bonjour"],
            modality=Modality.AUDIO,
            voice_config=custom_voice,
        )

        mock_async_run.assert_called_once()

        # Verify AudioTransformer was called with correct voice_config
        mock_transformer.text_to_speech_bytes.assert_called_once_with(
            text="Bonjour",
            credentials=sessions.creds,
            project_id=sessions.project_id,
            voice_config=custom_voice,
            background_noise_file=None,
            bg_noise_snr=15.0,
            burst_noise_files=None,
            burst_noise_snr=5.0,
        )


@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
@patch("cxas_scrapi.core.sessions.Sessions.async_bidi_run_session")
def test_run_session_audio_modality_variables_with_event(
    mock_async_run: typing.Any,
    mock_client_cls: typing.Any,
    mock_check_reqs: typing.Any,
) -> None:
    """Test Sessions.run attaches variables to inputs on event turns
    in audio modality.
    """
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    sessions.run(
        session_id="s1",
        event="WELCOME",
        modality=Modality.AUDIO,
        variables={"disable_disclaimer": True},
    )

    mock_async_run.assert_called_once()
    call_kwargs = mock_async_run.call_args[1]

    inputs = call_kwargs["inputs"]
    assert len(inputs) == 2
    assert inputs[0]["variables"] == {"disable_disclaimer": True}
    assert inputs[1]["event"]["event"] == "WELCOME"


@patch("cxas_scrapi.core.sessions.time.sleep")
@patch("cxas_scrapi.core.sessions.json_format.MessageToJson")
def test_bidi_session_handler_send_inputs_with_historical_contexts(
    mock_message_to_json: typing.Any, mock_sleep: typing.Any
) -> None:
    mock_message_to_json.return_value = '{"mocked": "json"}'

    config = {
        "session": "session_123",
        "historical_contexts": [{"role": "user", "chunks": [{"text": "hi"}]}],
    }
    audio_msg = {"audio": b"fake_audio", "text": "Hello"}
    inputs = [{"audio": audio_msg}]
    handler = BidiSessionHandler(
        location="us", token="fake", config=config, inputs=inputs
    )

    handler.ws_app = MagicMock()
    handler.agent_turn_manager.is_agent_done_talking = MagicMock(
        return_value=True
    )

    handler._send_inputs()

    assert mock_message_to_json.call_count >= 1
    first_call = mock_message_to_json.call_args_list[0]
    args = first_call.args
    assert len(args) > 0
    msg_pb = args[0]
    msg_dict = json_format.MessageToDict(msg_pb)

    config = msg_dict.get("config", {})
    assert config.get("session") == "session_123"
    assert "historicalContexts" in config
    hc = config["historicalContexts"]
    assert len(hc) == 1
    assert hc[0].get("role") == "user"
    assert hc[0].get("chunks")[0].get("text") == "hi"

    assert handler.ws_app.send.call_count > 0
    # First send should be the mocked JSON
    first_call_arg = handler.ws_app.send.call_args_list[0][0][0]
    assert first_call_arg == '{"mocked": "json"}'


@patch("cxas_scrapi.core.sessions.types.RunSessionRequest")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_run_session_use_tool_fakes(
    mock_client_cls: typing.Any, mock_run_session_request: typing.Any
) -> None:
    """Test Sessions.run with use_tool_fakes=True."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    sessions.run(
        session_id="s1",
        text="hello",
        use_tool_fakes=True,
    )

    mock_run_session_request.assert_called_once()
    kwargs = mock_run_session_request.call_args[1]
    assert kwargs["config"]["use_tool_fakes"] is True


@patch("cxas_scrapi.core.sessions.time.sleep")
@patch("cxas_scrapi.core.sessions.json_format.MessageToJson")
def test_bidi_session_handler_send_inputs_use_tool_fakes(
    mock_message_to_json: typing.Any, mock_sleep: typing.Any
) -> None:
    """Test BidiSessionHandler sends use_tool_fakes in config."""
    mock_message_to_json.return_value = "{}"

    config = {"session": "session_123", "use_tool_fakes": True}
    handler = BidiSessionHandler(
        location="us", token="fake", config=config, inputs=[]
    )

    handler.ws_app = MagicMock()

    handler._send_inputs()

    assert mock_message_to_json.call_count >= 1
    first_call = mock_message_to_json.call_args_list[0]
    args = first_call.args
    assert len(args) > 0
    msg_pb = args[0]
    msg_dict = json_format.MessageToDict(msg_pb)

    config = msg_dict.get("config", {})
    assert config.get("useToolFakes") is True


@pytest.fixture(autouse=True)
def _reset_audio_preflight_cache() -> typing.Generator[None, None, None]:
    Sessions.reset_audio_preflight_cache()
    yield
    Sessions.reset_audio_preflight_cache()


@patch("cxas_scrapi.core.sessions.requests.get")
def test_check_audio_requirements_success(mock_get: typing.Any) -> None:
    """Test _check_audio_requirements success case."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sessions.project_id = "test-project"
    sessions.creds = MagicMock()

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"state": "ENABLED"}
    mock_get.return_value = mock_response

    sessions._check_audio_requirements()
    assert mock_get.call_count == 2
    sessions._check_audio_requirements()
    assert mock_get.call_count == 2


@patch("cxas_scrapi.core.sessions.requests.get")
def test_check_audio_requirements_api_disabled(mock_get: typing.Any) -> None:
    """Test _check_audio_requirements when an API is disabled."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sessions.project_id = "test-project"
    sessions.creds = MagicMock()

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"state": "DISABLED"}
    mock_get.return_value = mock_response

    with pytest.raises(RuntimeError) as exc_info:
        sessions._check_audio_requirements()
    assert "is not enabled" in str(exc_info.value)
    assert mock_get.call_count == 1

    with pytest.raises(RuntimeError):
        sessions._check_audio_requirements()
    assert mock_get.call_count == 1


@patch("cxas_scrapi.core.sessions.requests.get")
def test_check_audio_requirements_permission_denied(
    mock_get: typing.Any,
) -> None:
    """Test _check_audio_requirements when permission is denied (403)."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sessions.project_id = "test-project"
    sessions.creds = MagicMock()

    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_get.return_value = mock_response

    with pytest.raises(PermissionError) as exc_info:
        sessions._check_audio_requirements()
    assert "Permission denied" in str(exc_info.value)
    assert mock_get.call_count == 1

    with pytest.raises(PermissionError):
        sessions._check_audio_requirements()
    assert mock_get.call_count == 1


@patch("cxas_scrapi.core.sessions.time.sleep")
@patch("cxas_scrapi.core.sessions.requests.get")
def test_check_audio_requirements_api_check_failed(
    mock_get: typing.Any, mock_sleep: typing.Any
) -> None:
    """Test _check_audio_requirements when API check fails (e.g., 500)."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sessions.project_id = "test-project"
    sessions.creds = MagicMock()

    mock_response = MagicMock()
    mock_response.status_code = 500
    mock_get.return_value = mock_response

    with pytest.raises(RuntimeError) as exc_info:
        sessions._check_audio_requirements()
    assert "Failed to check service" in str(exc_info.value)
    assert mock_get.call_count == 6
    assert [c.args[0] for c in mock_sleep.call_args_list] == [1, 2, 4, 8, 16]
    assert "test-project" not in Sessions._audio_preflight_failed


@patch("cxas_scrapi.core.sessions.time.sleep")
@patch("cxas_scrapi.core.sessions.requests.get")
def test_check_audio_requirements_retries_429_then_succeeds(
    mock_get: typing.Any, mock_sleep: typing.Any
) -> None:
    """Test _check_audio_requirements retries transient 429 and caches success."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sessions.project_id = "test-project-429"
    sessions.creds = MagicMock()

    resp_429 = MagicMock(status_code=429)
    resp_ok = MagicMock(status_code=200)
    resp_ok.json.return_value = {"state": "ENABLED"}
    mock_get.side_effect = [resp_429, resp_ok, resp_ok]

    sessions._check_audio_requirements()
    assert mock_get.call_count == 3
    mock_sleep.assert_called_once_with(1)
    assert "test-project-429" in Sessions._audio_preflight_passed


def test_check_audio_requirements_no_project_id_raises_error() -> None:
    """Test _check_audio_requirements raises error when no project_id."""
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    sessions.project_id = None

    with pytest.raises(ValueError) as exc_info:  # noqa: PT011
        sessions._check_audio_requirements()
    assert "Project ID could not be determined" in str(exc_info.value)


@patch("cxas_scrapi.core.sessions.wave.open")
@patch("cxas_scrapi.core.sessions.os.makedirs")
def test_bidi_session_handler_audio_writing_enabled(
    mock_makedirs: typing.Any, mock_wave_open: typing.Any
) -> None:
    """Test BidiSessionHandler writes audio WAV.

    Triggered when capture_agent_audio is True.
    """
    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config=config,
        inputs=[],
        capture_agent_audio=True,
    )

    # Receive some audio bytes first
    msg_audio = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(audio=b"audio_bytes")
    )
    json_audio = json_format.MessageToJson(
        msg_audio._pb, preserving_proto_field_name=False
    )
    handler._on_message(MagicMock(), json_audio)

    # Now trigger turn completed
    msg_complete = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(turn_completed=True)
    )
    json_complete = json_format.MessageToJson(
        msg_complete._pb, preserving_proto_field_name=False
    )

    handler._on_message(MagicMock(), json_complete)
    handler._save_and_increment_agent_audio()

    # Verify audio file was written
    mock_makedirs.assert_called_once_with("/tmp/scrapi_evals/s1", exist_ok=True)
    mock_wave_open.assert_called_once_with(
        "/tmp/scrapi_evals/s1/turn_0_agent.wav", "wb"
    )

    # Verify turn_audio_paths was populated
    assert handler.turn_audio_paths == {
        0: "/tmp/scrapi_evals/s1/turn_0_agent.wav"
    }


@patch("cxas_scrapi.core.sessions.wave.open")
@patch("cxas_scrapi.core.sessions.os.makedirs")
def test_bidi_session_handler_multipart_turn_writes_single_wav(
    mock_makedirs: typing.Any, mock_wave_open: typing.Any
) -> None:
    """Test that a multi-part agent turn produces a single WAV file.

    Intermediate turn_completed signals (e.g. around a mid-turn tool
    call) must not split the turn's audio across multiple files.
    """
    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config=config,
        inputs=[],
        capture_agent_audio=True,
    )

    def receive(session_output: typing.Any) -> None:
        msg = types.BidiSessionServerMessage(session_output=session_output)
        handler._on_message(
            MagicMock(),
            json_format.MessageToJson(
                msg._pb, preserving_proto_field_name=False
            ),
        )

    # Part 1 audio, then a premature turn_completed (mid-turn tool call)
    receive(types.SessionOutput(audio=b"part_one"))
    receive(types.SessionOutput(turn_completed=True))
    # Part 2 audio, then the final turn_completed
    receive(types.SessionOutput(audio=b"part_two"))
    receive(types.SessionOutput(turn_completed=True))

    # No file is written until the sender thread saves the finished turn
    mock_wave_open.assert_not_called()

    handler._save_and_increment_agent_audio()

    # Exactly one WAV containing the full turn audio
    mock_wave_open.assert_called_once_with(
        "/tmp/scrapi_evals/s1/turn_0_agent.wav", "wb"
    )
    wav_file = mock_wave_open.return_value.__enter__.return_value
    wav_file.writeframes.assert_called_once_with(b"part_onepart_two")
    assert handler.turn_audio_paths == {
        0: "/tmp/scrapi_evals/s1/turn_0_agent.wav"
    }
    assert handler.current_agent_turn_idx == 1


@patch("cxas_scrapi.core.sessions.wave.open")
@patch("cxas_scrapi.core.sessions.os.makedirs")
def test_bidi_session_handler_audio_writing_disabled(
    mock_makedirs: typing.Any, mock_wave_open: typing.Any
) -> None:
    """Test BidiSessionHandler skips audio WAV.

    Triggered when capture_agent_audio is False.
    """
    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config=config,
        inputs=[],
        capture_agent_audio=False,
    )

    # Receive some audio bytes first
    msg_audio = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(audio=b"audio_bytes")
    )
    json_audio = json_format.MessageToJson(
        msg_audio._pb, preserving_proto_field_name=False
    )
    handler._on_message(MagicMock(), json_audio)

    # Now trigger turn completed
    msg_complete = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(turn_completed=True)
    )
    json_complete = json_format.MessageToJson(
        msg_complete._pb, preserving_proto_field_name=False
    )

    handler._on_message(MagicMock(), json_complete)

    # Verify audio file was NOT written
    mock_makedirs.assert_not_called()
    mock_wave_open.assert_not_called()
    assert handler.turn_audio_paths == {}


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_sessions_rate_limiting(mock_client_cls: typing.Any) -> None:
    """Test Sessions.run with rate limiting."""
    mock_rate_limiter = MagicMock()

    sessions = Sessions(
        app_name="projects/p/locations/l/apps/a",
        rate_limiter=mock_rate_limiter,
    )

    sessions.run(session_id="s1", text="hello")

    # Verify rate limiter was called
    mock_rate_limiter.wait_and_consume.assert_called_once()


@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_sessions_rate_limiting_multi_turn(mock_client_cls: typing.Any) -> None:
    """Test Sessions.run with rate limiting for multiple turns."""
    mock_rate_limiter = MagicMock()

    sessions = Sessions(
        app_name="projects/p/locations/l/apps/a",
        rate_limiter=mock_rate_limiter,
    )

    sessions.run(session_id="s1", text=["hello", "world"])

    # Verify rate limiter was called twice
    assert mock_rate_limiter.wait_and_consume.call_count == 2


def test_bidi_session_handler_pydub_missing_raises_error() -> None:
    """Test BidiSessionHandler raises ImportError when pydub is missing."""
    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}

    with patch("cxas_scrapi.core.sessions.AudioSegment", None):
        with pytest.raises(ImportError) as exc_info:
            BidiSessionHandler(
                location="us",
                token="fake_token",
                config=config,
                inputs=[],
                background_noise_file="mock_noise.wav",
            )
        assert "pydub is not installed or failed to import" in str(
            exc_info.value
        )


def test_bidi_session_handler_with_preset_background_noise() -> None:
    """Test BidiSessionHandler synthesizes preset noise and extracts chunks."""
    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    handler = BidiSessionHandler(
        location="us",
        token="fake_token",
        config=config,
        inputs=[],
        background_noise_file="call_center",
        bg_noise_snr=12.0,
    )
    assert handler.bg_noise_segment is not None
    assert len(handler.bg_noise_segment) > 0
    chunk = handler._get_next_noise_chunk(100)
    assert len(chunk) == int(16000 * 2 * 0.1)
    assert chunk != b"\x00" * len(chunk)


@patch("cxas_scrapi.core.sessions.websocket.WebSocketApp")
@patch("cxas_scrapi.core.sessions.threading.Thread")
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_interactive_session_start_and_close(
    mock_sleep: typing.Any, mock_thread: typing.Any, mock_ws_app: typing.Any
) -> None:
    """Test starting and closing a BidiInteractiveSession hermetically."""
    mock_sessions_client = MagicMock()
    mock_sessions_client.location = "us"
    mock_sessions_client.token = "fake_token"

    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    session = BidiInteractiveSession(
        sessions_client=mock_sessions_client,
        session_id="s1",
        config=config,
    )

    session.start()
    assert session.wst is not None
    mock_thread.assert_called_once()

    session.close()
    assert session.input_queue.get() is None


@patch("cxas_scrapi.core.sessions.AudioTransformer")
@patch("cxas_scrapi.core.sessions.websocket.WebSocketApp")
@patch("cxas_scrapi.core.sessions.threading.Thread")
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_interactive_session_send_turn(
    mock_sleep: typing.Any,
    mock_thread: typing.Any,
    mock_ws_app: typing.Any,
    mock_audio_transformer_cls: typing.Any,
) -> None:
    """Test send_turn on BidiInteractiveSession."""
    mock_transformer = mock_audio_transformer_cls.return_value
    mock_transformer.text_to_speech_bytes.return_value = {
        "audio_bytes": b"fake_audio",
        "text": "Hello",
    }

    mock_sessions_client = MagicMock()
    mock_sessions_client.location = "us"
    mock_sessions_client.token = "fake_token"
    mock_sessions_client.rate_limiter = None
    mock_sessions_client.creds = MagicMock()
    mock_sessions_client.project_id = "p"

    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    session = BidiInteractiveSession(
        sessions_client=mock_sessions_client,
        session_id="s1",
        config=config,
    )

    mock_response = MagicMock()
    session.response_queue.put(mock_response)

    res = session.send_turn("Hello")
    assert res == mock_response

    item = session.input_queue.get()
    assert item["audio"]["text"] == "Hello"


@patch("cxas_scrapi.core.sessions.AudioTransformer")
@patch("cxas_scrapi.core.sessions.websocket.WebSocketApp")
@patch("cxas_scrapi.core.sessions.threading.Thread")
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_interactive_session_send_turn_event(
    mock_sleep: typing.Any,
    mock_thread: typing.Any,
    mock_ws_app: typing.Any,
    mock_audio_transformer_cls: typing.Any,
) -> None:
    """Test send_turn with event on BidiInteractiveSession."""
    mock_sessions_client = MagicMock()
    mock_sessions_client.location = "us"
    mock_sessions_client.token = "fake_token"
    mock_sessions_client.rate_limiter = None

    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    session = BidiInteractiveSession(
        sessions_client=mock_sessions_client,
        session_id="s1",
        config=config,
    )

    mock_response = MagicMock()
    session.response_queue.put(mock_response)

    res = session.send_turn("event:WELCOME", variables={"var1": "val1"})
    assert res == mock_response

    var_item = session.input_queue.get()
    assert var_item == {"variables": {"var1": "val1"}}

    event_item = session.input_queue.get()
    assert event_item == {"event": {"event": "WELCOME"}}


@patch("cxas_scrapi.core.sessions.AudioTransformer")
@patch("cxas_scrapi.core.sessions.websocket.WebSocketApp")
@patch("cxas_scrapi.core.sessions.threading.Thread")
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_timeout(
    mock_sleep: typing.Any,
    mock_thread: typing.Any,
    mock_ws_app: typing.Any,
    mock_audio_transformer_cls: typing.Any,
) -> None:
    """Test TimeoutError when response_queue times out in
    BidiInteractiveSession.
    """
    mock_transformer = mock_audio_transformer_cls.return_value
    mock_transformer.text_to_speech_bytes.return_value = {
        "audio_bytes": b"fake_audio",
        "text": "Hello",
    }

    mock_sessions_client = MagicMock()
    mock_sessions_client.location = "us"
    mock_sessions_client.token = "fake_token"
    mock_sessions_client.rate_limiter = None
    mock_sessions_client.creds = MagicMock()
    mock_sessions_client.project_id = "p"

    config = {"session": "projects/p/locations/us/apps/a/sessions/s1"}
    session = BidiInteractiveSession(
        sessions_client=mock_sessions_client,
        session_id="s1",
        config=config,
    )

    with patch.object(session.response_queue, "get", side_effect=queue.Empty):
        with pytest.raises(TimeoutError) as exc_info:
            session.send_turn("Hello")
        assert "Timeout waiting for agent response via WebSocket" in str(
            exc_info.value
        )


@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_create_interactive_session(
    mock_client_cls: typing.Any, mock_check_reqs: typing.Any
) -> None:
    """Test Sessions.create_interactive_session."""
    sessions = Sessions(
        app_name="projects/p/locations/l/apps/a", deployment_id="d1"
    )
    interactive_session = sessions.create_interactive_session(
        session_id="s1",
        capture_agent_audio=True,
    )
    assert isinstance(interactive_session, BidiInteractiveSession)
    assert interactive_session.session_id == "s1"
    assert interactive_session.capture_agent_audio is True
    assert (
        interactive_session.config["deployment"]
        == "projects/p/locations/l/apps/a/deployments/d1"
    )


@patch("cxas_scrapi.core.sessions.time.sleep")
@patch("cxas_scrapi.core.sessions.json_format.MessageToJson")
def test_bidi_session_handler_with_proto_session_config(
    mock_message_to_json: typing.Any, mock_sleep: typing.Any
) -> None:
    """Test BidiSessionHandler when config is a types.SessionConfig proto
    instance.
    """
    mock_message_to_json.return_value = "{}"

    proto_config = types.SessionConfig(
        session="projects/p/locations/us/apps/a/sessions/s1",
        use_tool_fakes=True,
    )

    handler = BidiSessionHandler(
        location="us", token="fake", config=proto_config, inputs=[]
    )
    handler.ws_app = MagicMock()

    handler._send_inputs()

    assert mock_message_to_json.call_count >= 1


def test_output_ends_session_recognizes_self_terminating_transfer() -> None:
    """_output_ends_session is True only for a self-terminating transfer payload."""
    transfer = types.SessionOutput()
    json_format.ParseDict(
        {"payload": {"transferToNga": "projects/p/locations/us/apps/a"}},
        transfer._pb,
        ignore_unknown_fields=True,
    )
    assert BidiSessionHandler._output_ends_session(transfer) is True

    plain_payload = types.SessionOutput()
    json_format.ParseDict(
        {"payload": {"custom_field": "custom_value"}},
        plain_payload._pb,
        ignore_unknown_fields=True,
    )
    assert BidiSessionHandler._output_ends_session(plain_payload) is False

    text_only = types.SessionOutput(text="hello")
    assert BidiSessionHandler._output_ends_session(text_only) is False


def test_bidi_session_handler_transfer_ends_session() -> None:
    """A self-terminating transfer payload ends an interactive session.

    Since flows >= 0.42.0 a transfer (transferToNga / transferToDialogflow)
    hands off with the payload alone and no paired end_session. An interactive
    bidi handler must treat it as the end of the session and enqueue the turn,
    or a caller waiting for end_session would hang until the socket close.
    """
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "s"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
    )

    message = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(turn_completed=True)
    )
    json_format.ParseDict(
        {
            "sessionOutput": {
                "payload": {"transferToNga": "projects/p/locations/us/apps/a"}
            }
        },
        message._pb,
        ignore_unknown_fields=True,
    )
    json_data = json_format.MessageToJson(
        message._pb, preserving_proto_field_name=False
    )

    handler._on_message(MagicMock(), json_data)

    assert handler._self_terminated_transfer is True
    drained = []
    while not handler.response_queue.empty():
        drained.append(handler.response_queue.get_nowait())
    assert {"session_ended": True} in drained


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_dtmf_waits_for_turn_completion(
    mock_sleep: typing.Any,
) -> None:
    """DTMF inputs in BidiSessionHandler must prepare the turn manager, wait
    for the agent to finish speaking, and save/increment agent audio.
    """
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        inputs=[{"dtmf": "5550199999"}],
    )
    handler.ws_app = MagicMock()
    handler.max_server_turn_idx = 1
    handler.agent_turn_manager.prepare_for_turn = MagicMock()
    handler.agent_turn_manager.is_agent_done_talking = MagicMock(
        side_effect=[False, True]
    )
    handler._save_and_increment_agent_audio = MagicMock()

    handler._send_single_input({"dtmf": "5550199999"}, idx=0)

    handler.agent_turn_manager.prepare_for_turn.assert_called_once_with(
        expected_turn_index=2
    )
    assert handler.agent_turn_manager.is_agent_done_talking.call_count == 2
    handler._save_and_increment_agent_audio.assert_called_once()


def test_agent_turn_manager_skip_playback_wait_waits_for_turn_completed() -> (
    None
):
    """When skip_playback_wait=True, is_agent_done_talking must return False
    until turn_completed_flag is set, then return True immediately without
    waiting for audio duration playback.
    """
    manager = AgentTurnManager(
        sample_rate=16000, sample_width=2, skip_playback_wait=True
    )
    assert manager.is_agent_done_talking() is False

    # 10 seconds of audio received, but turn_completed has not arrived yet
    manager.add_audio(b"\x01" * 320000)
    assert manager.is_agent_done_talking() is False

    # Once turn_completed arrives, returns True immediately without waiting 10s
    manager.mark_turn_completed()
    assert manager.is_agent_done_talking() is True


@patch("cxas_scrapi.core.sessions.BidiSessionHandler")
@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_run_session_audio_plumbs_skip_playback_wait(
    mock_client_cls: typing.Any,
    mock_check_reqs: typing.Any,
    mock_handler_cls: typing.Any,
) -> None:
    """Sessions.run plumbs skip_playback_wait through async_bidi_run_session
    to BidiSessionHandler.
    """
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")

    with patch("cxas_scrapi.core.sessions.AudioTransformer") as MockTransformer:
        mock_transformer = MockTransformer.return_value
        mock_transformer.text_to_speech_bytes.return_value = {
            "audio_bytes": b"tts_hi",
            "text": "hi",
        }

        sessions.run(
            session_id="s1",
            text="hi",
            modality=Modality.AUDIO,
            skip_playback_wait=True,
        )

    mock_handler_cls.assert_called_once()
    assert mock_handler_cls.call_args.kwargs["skip_playback_wait"] is True


@patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements")
@patch("cxas_scrapi.core.sessions.SessionServiceClient")
def test_bidi_run_session_raises_on_tts_failure(
    mock_client_cls: typing.Any,
    mock_check_reqs: typing.Any,
) -> None:
    sessions = Sessions(app_name="projects/p/locations/l/apps/a")
    with patch(
        "cxas_scrapi.core.sessions.AudioTransformer"
    ) as mock_transformer_cls:
        mock_transformer = mock_transformer_cls.return_value
        mock_transformer.text_to_speech_bytes.return_value = {
            "audio_bytes": None,
            "text": "hello",
        }
        with pytest.raises(RuntimeError, match="TTS produced no audio"):
            sessions.run(
                session_id="s1",
                text="hello",
                modality=Modality.AUDIO,
            )


def test_bidi_session_handler_on_close_unblocks_send_audio_message() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        inputs=[{"audio": {"audio": b"\x00\x00" * 160}}],
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True
    handler._save_and_increment_agent_audio = MagicMock()

    worker = threading.Thread(
        target=handler._send_audio_message,
        args=({"audio": b"\x00\x00" * 160}, 0),
        daemon=True,
    )
    worker.start()

    time.sleep(0.05)
    handler._on_close(MagicMock(), 1011, "internal server error")
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    assert handler._ws_closed is True
    handler._save_and_increment_agent_audio.assert_not_called()


def test_bidi_session_handler_on_error_aborts_remaining_inputs() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        inputs=[{"text": "turn 0"}, {"text": "turn 1"}],
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    sent_indices: list[int] = []

    def fake_send_single(item: dict[str, typing.Any], idx: int) -> None:
        sent_indices.append(idx)
        handler._on_error(MagicMock(), RuntimeError("socket dropped"))

    handler._send_single_input = fake_send_single  # type: ignore[method-assign]
    handler._send_inputs()

    assert sent_indices == [0]
    handler.ws_app.close.assert_not_called()


def _event_turn_handler(
    interactive: bool, config: typing.Any
) -> BidiSessionHandler:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config=config,
        inputs=[{"event": {"event": "order"}}],
    )
    handler.interactive = interactive
    handler.ws_app = MagicMock()
    handler.agent_turn_manager.prepare_for_turn = MagicMock()
    handler.agent_turn_manager.is_agent_done_talking = MagicMock(
        side_effect=[False, False, False, True]
    )
    handler._save_and_increment_agent_audio = MagicMock()
    handler._send_silence = MagicMock()  # type: ignore[method-assign]
    return handler


@pytest.mark.parametrize(
    "turn_input",
    [{"event": {"event": "order"}}, {"dtmf": "1"}],
    ids=["event", "dtmf"],
)
@pytest.mark.parametrize(
    "config",
    [
        {
            "session": "projects/p/locations/us/apps/a/sessions/s1",
            "input_audio_config": types.InputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
            ),
        },
        types.SessionConfig(
            session="projects/p/locations/us/apps/a/sessions/s1",
            input_audio_config=types.InputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
            ),
        ),
    ],
    ids=["dict_config", "proto_config"],
)
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_streams_silence_while_agent_answers_non_audio_turn(
    mock_sleep: typing.Any,
    config: typing.Any,
    turn_input: dict[str, typing.Any],
) -> None:
    handler = _event_turn_handler(interactive=False, config=config)

    handler._send_single_input(turn_input, idx=0)

    assert handler._send_silence.call_args_list == [((1,),)] * 3
    handler._save_and_increment_agent_audio.assert_called_once()


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_interactive_leaves_silence_to_its_loop(
    mock_sleep: typing.Any,
) -> None:
    handler = _event_turn_handler(
        interactive=True,
        config={
            "session": "projects/p/locations/us/apps/a/sessions/s1",
            "input_audio_config": types.InputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
            ),
        },
    )

    handler._send_single_input({"event": {"event": "order"}}, idx=0)

    handler._send_silence.assert_not_called()


@pytest.mark.parametrize(
    "config",
    [
        {"session": "projects/p/locations/us/apps/a/sessions/s1"},
        types.SessionConfig(
            session="projects/p/locations/us/apps/a/sessions/s1"
        ),
    ],
    ids=["dict_no_audio", "proto_no_audio"],
)
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_text_only_bidi_sleeps_without_silence(
    mock_sleep: typing.Any, config: typing.Any
) -> None:
    handler = _event_turn_handler(interactive=False, config=config)

    handler._send_single_input({"text": "Hello"}, idx=0)

    handler._send_silence.assert_not_called()
    assert mock_sleep.call_args_list[:3] == [((1,),)] * 3
    handler._save_and_increment_agent_audio.assert_called_once()


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_bidi_session_handler_send_inputs_forwards_all_config_fields(
    mock_sleep: typing.Any,
) -> None:
    """Dict configs should forward deployment, entry_agent, and other fields."""
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={
            "session": "projects/p/locations/us/apps/a/sessions/s1",
            "deployment": "projects/p/locations/us/apps/a/deployments/d1",
            "entry_agent": "projects/p/locations/us/apps/a/agents/ag1",
            "time_zone": "America/New_York",
            "input_audio_config": types.InputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
            ),
            "historical_contexts": None,
        },
        inputs=[],
    )
    handler.ws_app = MagicMock()
    handler._send_inputs()

    wire_cfg = json.loads(handler.ws_app.send.call_args.args[0])["config"]
    assert wire_cfg["session"] == "projects/p/locations/us/apps/a/sessions/s1"
    assert (
        wire_cfg["deployment"]
        == "projects/p/locations/us/apps/a/deployments/d1"
    )
    assert wire_cfg["entryAgent"] == "projects/p/locations/us/apps/a/agents/ag1"
    assert wire_cfg["timeZone"] == "America/New_York"
    assert wire_cfg["inputAudioConfig"]["sampleRateHertz"] == 16000
    assert "historicalContexts" not in wire_cfg


@pytest.mark.parametrize(
    ("bad_config", "expected_key"),
    [
        ({"session": "s1", "unknown_key": "x"}, "unknown_key"),
        ({"session": "s1", "unknown_key": None}, "unknown_key"),
        (
            {"session": "s1", "ignore_unknown_fields": True, "extra": "x"},
            "ignore_unknown_fields",
        ),
        ({"mapping": {"session": "s1"}}, "mapping"),
    ],
    ids=[
        "unknown_key",
        "unknown_key_none",
        "reserved_ignore_unknown_fields",
        "reserved_mapping",
    ],
)
@patch("cxas_scrapi.core.sessions.threading.Thread")
def test_bidi_session_handler_run_rejects_invalid_config(
    mock_thread: typing.Any,
    bad_config: dict[str, typing.Any],
    expected_key: str,
) -> None:
    """run() and start() raise ValueError before creating a socket."""
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config=bad_config,
        inputs=[],
    )
    with pytest.raises(ValueError, match=expected_key):
        handler.run()
    assert handler.ws_app is None

    mock_client = MagicMock(location="us", token="fake", rate_limiter=None)
    session = BidiInteractiveSession(
        sessions_client=mock_client,
        session_id="s1",
        config=bad_config,
    )
    with pytest.raises(ValueError, match=expected_key):
        session.start()
    assert session.handler.ws_app is None
    assert session.wst is None
    mock_thread.assert_not_called()


@pytest.mark.parametrize(
    ("raw_text", "expected_item"),
    [
        ("EVENT:WELCOME", {"event": {"event": "WELCOME"}}),
        ("  Event: Custom_Event  ", {"event": {"event": "Custom_Event"}}),
        ("DTMF:1", {"dtmf": "1"}),
        ("  Dtmf: 12#* ", {"dtmf": "12#*"}),
    ],
    ids=[
        "upper_event",
        "mixed_event_whitespace",
        "upper_dtmf",
        "mixed_dtmf_whitespace",
    ],
)
@patch("cxas_scrapi.core.sessions.AudioTransformer")
def test_prepare_turn_input_directive_casing_and_whitespace(
    mock_audio_transformer_cls: typing.Any,
    raw_text: str,
    expected_item: dict[str, typing.Any],
) -> None:
    """event:/dtmf: prefixes match case-insensitively with whitespace trimmed."""
    mock_client = MagicMock(location="us", token="fake", rate_limiter=None)
    session = BidiInteractiveSession(
        sessions_client=mock_client,
        session_id="s1",
        config={"session": "s1"},
    )

    items = session._prepare_turn_input(raw_text, variables={"k": "v"})

    assert items == [{"variables": {"k": "v"}}, expected_item]
    mock_audio_transformer_cls.assert_not_called()


@patch("cxas_scrapi.core.sessions.AudioTransformer")
def test_prepare_turn_input_preserves_spoken_text_for_tts(
    mock_audio_transformer_cls: typing.Any,
) -> None:
    """Non-directive utterances still pass unmodified text to TTS."""
    mock_transformer = mock_audio_transformer_cls.return_value
    mock_transformer.text_to_speech_bytes.return_value = {
        "audio_bytes": b"pcm",
        "text": "  hello there  ",
    }
    mock_client = MagicMock(
        location="us", token="fake", rate_limiter=None, project_id="p"
    )
    session = BidiInteractiveSession(
        sessions_client=mock_client,
        session_id="s1",
        config={"session": "s1"},
    )

    items = session._prepare_turn_input("  hello there  ")

    assert items == [{"audio": {"audio": b"pcm", "text": "  hello there  "}}]
    assert (
        mock_transformer.text_to_speech_bytes.call_args.kwargs["text"]
        == "  hello there  "
    )


def _make_interactive_handler(
    session_id: str = "s1",
    response_queue: queue.Queue[typing.Any] | None = None,
) -> BidiSessionHandler:
    """Creates a real interactive BidiSessionHandler for duration tests."""
    return BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": session_id},
        input_queue=queue.Queue(),
        response_queue=(
            response_queue if response_queue is not None else queue.Queue()
        ),
    )


def test_update_estimated_duration_skips_audio_frames() -> None:
    """Pure-audio PCM chunks and streamed text accumulate without re-parsing."""
    handler = _make_interactive_handler()
    pcm_chunk = b"\x00\x04" * 320

    with (
        patch(
            "cxas_scrapi.core.sessions.ParsedSessionResponse",
            wraps=ParsedSessionResponse,
        ) as parse_spy,
        patch.object(
            handler,
            "_extract_top_level_text",
            wraps=handler._extract_top_level_text,
        ) as extract_spy,
    ):
        handler.current_turn_outputs.append(
            types.SessionOutput(text="Hello how can I help you today")
        )
        handler._update_estimated_duration()

        for _ in range(2000):
            handler.current_turn_outputs.append(
                types.SessionOutput(audio=pcm_chunk)
            )
            handler._update_estimated_duration()

        # Appending a second text frame across separate calls accumulates
        # words incrementally rather than replacing with only the new frame.
        handler.current_turn_outputs.append(
            types.SessionOutput(text="with your account")
        )
        handler._update_estimated_duration()

        # Re-calling with no new outputs is also a no-op (zero extra scans).
        handler._update_estimated_duration()

    assert parse_spy.call_count == 0
    assert extract_spy.call_count == 2002
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((10 / 2.33) + 1.5)
    )


def test_on_message_incremental_duration_across_turns() -> None:
    """Real _on_message skips turn_completed diagnostics and resets per turn."""
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = _make_interactive_handler(response_queue=resp_q)
    loud_audio_b64 = base64.b64encode(b"\x00\x04" * 320).decode("ascii")

    with (
        patch(
            "cxas_scrapi.core.sessions.ParsedSessionResponse",
            wraps=ParsedSessionResponse,
        ) as parse_spy,
        patch.object(
            handler,
            "_update_estimated_duration",
            wraps=handler._update_estimated_duration,
        ) as update_spy,
    ):
        handler._on_message(
            None,
            json.dumps({"sessionOutput": {"turnIndex": 1, "text": "Hi there"}}),
        )
        for _ in range(10):
            handler._on_message(
                None,
                json.dumps(
                    {"sessionOutput": {"turnIndex": 1, "audio": loud_audio_b64}}
                ),
            )
        calls_before_complete = update_spy.call_count
        # Final turnCompleted frame with diagnostic_info and root_span must not
        # invoke _update_estimated_duration() before mark_turn_completed().
        handler._on_message(
            None,
            json.dumps(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "turnCompleted": True,
                        "diagnosticInfo": {
                            "messages": [
                                {
                                    "role": "agent",
                                    "chunks": [
                                        {
                                            "text": (
                                                "One two three four five six"
                                            )
                                        }
                                    ],
                                }
                            ],
                            "rootSpan": {"name": "turn_1"},
                        },
                    }
                }
            ),
        )

        assert update_spy.call_count == calls_before_complete
        assert parse_spy.call_count == 0
        assert (
            handler.agent_turn_manager.expected_duration_seconds
            == pytest.approx((2 / 2.33) + 1.5)
        )
        turn_1_resp = resp_q.get_nowait()
        assert len(turn_1_resp.outputs) == 12

        handler.agent_turn_manager.prepare_for_turn(expected_turn_index=2)
        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 2, "text": "one two three"}}
            ),
        )
        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 2, "turnCompleted": True}}
            ),
        )

    assert parse_spy.call_count == 0
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((3 / 2.33) + 1.5)
    )
    assert not resp_q.empty()


def test_update_estimated_duration_ignores_empty_and_user_only_diagnostics() -> (
    None
):
    """root_span-only, user-only diagnostic, and blank text leave duration None."""
    handler = _make_interactive_handler()

    with patch(
        "cxas_scrapi.core.sessions.ParsedSessionResponse",
        wraps=ParsedSessionResponse,
    ) as parse_spy:
        handler.current_turn_outputs.append(
            types.SessionOutput(
                diagnostic_info=types.SessionOutput.DiagnosticInfo(
                    root_span=types.Span(name="turn_1")
                )
            )
        )
        handler._update_estimated_duration()
        assert parse_spy.call_count == 0
        assert handler.agent_turn_manager.expected_duration_seconds is None

        handler.current_turn_outputs.append(
            types.SessionOutput(
                diagnostic_info=types.SessionOutput.DiagnosticInfo(
                    messages=[
                        types.Message(
                            role="user",
                            chunks=[types.Chunk(text="Hello")],
                        )
                    ]
                )
            )
        )
        handler._update_estimated_duration()
        handler.current_turn_outputs.append(types.SessionOutput(text="   "))
        handler._update_estimated_duration()

    assert parse_spy.call_count == 0
    assert handler.agent_turn_manager.expected_duration_seconds is None


def test_update_estimated_duration_diagnostic_fallback_and_precedence() -> None:
    """Diagnostic messages fall back cleanly and match ParsedSessionResponse."""
    # Empty top-level text does not suppress fallback diagnostic text.
    diag_handler = _make_interactive_handler("s-diag")
    diag_handler.current_turn_outputs.append(types.SessionOutput(text=""))
    diag_handler._update_estimated_duration()
    diag_handler.current_turn_outputs.append(
        types.SessionOutput(
            diagnostic_info=types.SessionOutput.DiagnosticInfo(
                messages=[
                    types.Message(
                        role="agent",
                        chunks=[
                            types.Chunk(text="Please hold on"),
                            types.Chunk(transcript="just a second"),
                        ],
                    )
                ]
            )
        )
    )
    diag_handler._update_estimated_duration()
    expected_diag_words = len(
        ParsedSessionResponse(
            diag_handler.current_turn_outputs
        ).consolidated_agent_text.split()
    )
    assert expected_diag_words == 6
    assert (
        diag_handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((6 / 2.33) + 1.5)
    )

    # Top-level text suppresses subsequent diagnostic_info text (distinct word
    # counts verify diagnostic text neither adds to nor overrides top-level).
    prec_handler = _make_interactive_handler("s-prec")
    prec_handler.current_turn_outputs.append(
        types.SessionOutput(text="Hello world")
    )
    prec_handler._update_estimated_duration()
    prec_handler.current_turn_outputs.append(
        types.SessionOutput(
            diagnostic_info=types.SessionOutput.DiagnosticInfo(
                messages=[
                    types.Message(
                        role="agent",
                        chunks=[types.Chunk(text="One two three four five")],
                    )
                ]
            )
        )
    )
    prec_handler._update_estimated_duration()
    expected_prec_words = len(
        ParsedSessionResponse(
            prec_handler.current_turn_outputs
        ).consolidated_agent_text.split()
    )
    assert expected_prec_words == 2
    assert (
        prec_handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((2 / 2.33) + 1.5)
    )

    # Diagnostic text arriving before top-level text matches
    # ParsedSessionResponse ordering (pre-text diagnostic kept, post-text
    # diagnostic suppressed).
    mixed_handler = _make_interactive_handler("s-mixed")
    mixed_handler.current_turn_outputs.append(
        types.SessionOutput(
            diagnostic_info=types.SessionOutput.DiagnosticInfo(
                messages=[
                    types.Message(
                        role="agent",
                        chunks=[types.Chunk(text="early fallback")],
                    )
                ]
            )
        )
    )
    mixed_handler._update_estimated_duration()
    mixed_handler.current_turn_outputs.append(
        types.SessionOutput(text="top level reply")
    )
    mixed_handler._update_estimated_duration()
    mixed_handler.current_turn_outputs.append(
        types.SessionOutput(
            diagnostic_info=types.SessionOutput.DiagnosticInfo(
                messages=[
                    types.Message(
                        role="agent",
                        chunks=[types.Chunk(text="late ignored diagnostic")],
                    )
                ]
            )
        )
    )
    mixed_handler._update_estimated_duration()
    expected_mixed_words = len(
        ParsedSessionResponse(
            mixed_handler.current_turn_outputs
        ).consolidated_agent_text.split()
    )
    assert expected_mixed_words == 5
    assert (
        mixed_handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((5 / 2.33) + 1.5)
    )


def test_update_estimated_duration_resets_on_reassignment_shrink_and_clear() -> (
    None
):
    """Turn text state resets on list replacement, shrink, and clear+refill."""
    handler = _make_interactive_handler()
    handler.current_turn_outputs.append(types.SessionOutput(text="first turn"))
    handler._update_estimated_duration()

    # Reassignment to a new list (4 words total).
    handler.current_turn_outputs = [
        types.SessionOutput(text="second new turn"),
        types.SessionOutput(text="extra"),
    ]
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((4 / 2.33) + 1.5)
    )

    # In-place shrink preserving element 0 identity exercises the length guard.
    handler.current_turn_outputs.pop()
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((3 / 2.33) + 1.5)
    )

    # In-place clear + same-length replacement (1 -> 1) resets via element id.
    handler.current_turn_outputs.clear()
    handler.current_turn_outputs.append(
        types.SessionOutput(text="a brand new fourth turn")
    )
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((5 / 2.33) + 1.5)
    )


def test_update_estimated_duration_handles_dict_namespace_and_mocks() -> None:
    """Dict, SimpleNamespace, MappingProxyType, and spec mocks match parser."""
    handler = _make_interactive_handler()
    handler.current_turn_outputs.append({"audio": b"\x00\x04"})
    handler._update_estimated_duration()
    assert handler.agent_turn_manager.expected_duration_seconds is None

    # Non-dict Mapping and null dict containers match parser cleanly.
    handler.current_turn_outputs.append(
        MappingProxyType({"text": "ignored mapping"})
    )
    handler.current_turn_outputs.append({"diagnostic_info": {"messages": None}})
    handler.current_turn_outputs.append(
        {"diagnostic_info": {"messages": [{"role": "agent", "chunks": None}]}}
    )
    handler._update_estimated_duration()
    assert handler.agent_turn_manager.expected_duration_seconds is None

    # Dict diagnostic_info filters user messages, ignores tool_call chunks,
    # and counts both text and transcript chunks; dict top-level text adds too.
    handler.current_turn_outputs.append(
        {
            "diagnosticInfo": {
                "messages": [
                    {"role": "user", "chunks": [{"text": "ignored user"}]},
                    {
                        "role": "agent",
                        "chunks": [
                            {"tool_call": {"name": "lookup"}},
                            {"text": "one two"},
                            {"transcript": "three"},
                        ],
                    },
                ]
            }
        }
    )
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((3 / 2.33) + 1.5)
    )

    handler.current_turn_outputs = [{"text": "direct dict top level reply"}]
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((5 / 2.33) + 1.5)
    )

    handler.current_turn_outputs = [
        SimpleNamespace(
            diagnostic_info=SimpleNamespace(
                messages=[
                    SimpleNamespace(
                        role="agent",
                        chunks=[types.Chunk(text="a b c d")],
                    )
                ]
            )
        )
    ]
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((4 / 2.33) + 1.5)
    )

    # Class-specced, autospecced, and instance-specced SessionOutput mocks
    # must not crash or drop text when falling back from _pb.
    spec_mock = MagicMock(spec=types.SessionOutput)
    spec_mock.text = "mocked reply text"
    autospec_mock = create_autospec(types.SessionOutput, instance=True)
    autospec_mock.text = "extra"
    inst_mock = MagicMock(spec=types.SessionOutput())
    inst_mock.text = "final"
    no_text_mock = MagicMock(spec=types.SessionOutput)
    no_text_mock.text = None
    no_text_mock.diagnostic_info = None
    handler.current_turn_outputs = [
        no_text_mock,
        spec_mock,
        autospec_mock,
        inst_mock,
    ]
    handler._update_estimated_duration()
    assert (
        handler.agent_turn_manager.expected_duration_seconds
        == pytest.approx((5 / 2.33) + 1.5)
    )
