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
import contextlib
import hashlib
import json
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import typing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import websocket
from google.cloud.ces_v1beta import types
from google.protobuf import json_format

from cxas_scrapi.core.response_parser import ParsedSessionResponse
from cxas_scrapi.core.sessions import (
    _CLEAN_WS_CLOSE_CODES,
    AgentTurnManager,
    BidiInteractiveSession,
    BidiSessionError,
    BidiSessionHandler,
    Modality,
    ScrapiRunSessionResponse,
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
    assert var_item == {"variables": {"var1": "val1"}, "will_continue": True}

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


def test_bidi_session_handler_transfer_waits_for_turn_completed() -> None:
    """Self-terminating transfer payloads arriving before turn_completed must
    wait for turn_completed so TTS audio and diagnostic_info are preserved."""
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "s"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
        capture_agent_audio=True,
    )
    handler._save_agent_audio_for_index = MagicMock(
        return_value={0: "/tmp/turn-0.wav"}
    )

    transfer_msg = types.BidiSessionServerMessage()
    json_format.ParseDict(
        {
            "sessionOutput": {
                "turnIndex": 1,
                "payload": {
                    "transferToDialogflow": "projects/p/locations/us/agents/a"
                },
            }
        },
        transfer_msg._pb,
        ignore_unknown_fields=True,
    )
    handler._on_message(
        MagicMock(),
        json_format.MessageToJson(
            transfer_msg._pb, preserving_proto_field_name=False
        ),
    )

    assert handler._self_terminated_transfer is True
    assert handler.response_queue.empty()

    audio_msg = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(
            turn_index=1, audio=b"\x01\x7f" * 160
        )
    )
    handler._on_message(
        MagicMock(),
        json_format.MessageToJson(
            audio_msg._pb, preserving_proto_field_name=False
        ),
    )
    assert handler.response_queue.empty()

    completed_msg = types.BidiSessionServerMessage()
    json_format.ParseDict(
        {
            "sessionOutput": {
                "turnIndex": 1,
                "turnCompleted": True,
                "diagnosticInfo": {
                    "messages": [
                        {"role": "agent", "chunks": [{"text": "Transferring"}]}
                    ]
                },
            }
        },
        completed_msg._pb,
        ignore_unknown_fields=True,
    )
    handler._on_message(
        MagicMock(),
        json_format.MessageToJson(
            completed_msg._pb, preserving_proto_field_name=False
        ),
    )

    turn_resp = handler.response_queue.get_nowait()
    end_marker = handler.response_queue.get_nowait()
    assert handler.response_queue.empty()
    assert isinstance(turn_resp, ScrapiRunSessionResponse)
    assert turn_resp.agent_audio_paths == {0: "/tmp/turn-0.wav"}
    assert len(turn_resp.outputs) == 3
    assert turn_resp.outputs[-1].diagnostic_info.messages
    assert end_marker == {"session_ended": True}


def test_bidi_session_handler_transfer_flushes_on_error_without_turn_completed() -> (
    None
):
    """If the server closes after transferToDialogflow without turn_completed,
    _on_error must flush the buffered turn and captured audio cleanly."""
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "s"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
        capture_agent_audio=True,
    )
    handler._save_agent_audio_for_index = MagicMock(
        return_value={0: "/tmp/turn-0.wav"}
    )

    transfer_msg = types.BidiSessionServerMessage()
    json_format.ParseDict(
        {
            "sessionOutput": {
                "turnIndex": 1,
                "payload": {
                    "transferToDialogflow": "projects/p/locations/us/agents/a"
                },
            }
        },
        transfer_msg._pb,
        ignore_unknown_fields=True,
    )
    handler._on_message(
        MagicMock(),
        json_format.MessageToJson(
            transfer_msg._pb, preserving_proto_field_name=False
        ),
    )
    assert handler.response_queue.empty()

    handler._on_error(MagicMock(), RuntimeError("failed_precondition goodbye"))

    turn_resp = handler.response_queue.get_nowait()
    end_marker = handler.response_queue.get_nowait()
    assert handler.response_queue.empty()
    assert isinstance(turn_resp, ScrapiRunSessionResponse)
    assert turn_resp.agent_audio_paths == {0: "/tmp/turn-0.wav"}
    assert len(turn_resp.outputs) == 1
    assert end_marker == {"session_ended": True}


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

    assert items == [
        {"variables": {"k": "v"}, "will_continue": True},
        expected_item,
    ]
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


def _make_interactive_session() -> BidiInteractiveSession:
    mock_client = MagicMock(
        location="us",
        token="fake_token",
        rate_limiter=None,
        creds=MagicMock(),
        project_id="p",
    )
    return BidiInteractiveSession(
        sessions_client=mock_client,
        session_id="s1",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
    )


def test_clean_ws_close_codes_constant() -> None:
    assert isinstance(_CLEAN_WS_CLOSE_CODES, frozenset)
    assert set(_CLEAN_WS_CLOSE_CODES) == {1000, 1001}


@pytest.mark.parametrize(
    ("close_code", "close_msg", "expected_kind"),
    [
        (1005, "", None),
        (1006, "", None),
        (
            1008,
            "[ORIGINAL ERROR] generic::failed_precondition: closed",
            "failed_precondition",
        ),
        (1011, "internal server error", None),
        (None, "unexpected EOF", None),
    ],
    ids=["1005", "1006", "1008", "1011", "none"],
)
def test_bidi_interactive_send_turn_raises_on_abnormal_close(
    close_code: int | None,
    close_msg: str,
    expected_kind: str | None,
) -> None:
    session = _make_interactive_session()
    session.response_queue.put(
        {
            "session_ended": True,
            "connection_closed": True,
            "close_status_code": close_code,
            "close_msg": close_msg,
        }
    )

    with pytest.raises(BidiSessionError, match="closed abnormally") as exc_info:
        session.send_turn("Hello", audio_bytes=b"\x01\x00" * 160)

    assert exc_info.value.close_status_code == close_code
    assert exc_info.value.close_msg == close_msg
    assert exc_info.value.server_error_kind == expected_kind


@pytest.mark.parametrize(
    ("close_payload", "handler_flag"),
    [
        (
            {
                "session_ended": True,
                "connection_closed": True,
                "close_status_code": 1000,
                "close_msg": "",
            },
            None,
        ),
        (
            {
                "session_ended": True,
                "connection_closed": True,
                "close_status_code": 1001,
                "close_msg": "going away",
            },
            None,
        ),
        (
            {
                "session_ended": True,
                "connection_closed": True,
                "close_status_code": 1008,
                "close_msg": "goodbye",
                "end_session": types.EndSession(),
            },
            None,
        ),
        (
            {
                "session_ended": True,
                "connection_closed": True,
                "close_status_code": 1008,
                "close_msg": "goodbye",
            },
            "_server_ended_session",
        ),
        (
            {
                "session_ended": True,
                "connection_closed": True,
                "close_status_code": 1006,
                "close_msg": "",
            },
            "_self_terminated_transfer",
        ),
    ],
    ids=[
        "code_1000",
        "code_1001",
        "response_end_session",
        "handler_server_ended",
        "handler_self_terminated_transfer",
    ],
)
def test_bidi_interactive_send_turn_allows_clean_close(
    close_payload: dict[str, typing.Any],
    handler_flag: str | None,
) -> None:
    session = _make_interactive_session()
    if handler_flag is not None:
        setattr(session.handler, handler_flag, True)
    session.response_queue.put(close_payload)

    res = session.send_turn("Hello", audio_bytes=b"\x01\x00" * 160)
    assert res == close_payload


@pytest.mark.parametrize(
    "end_session_dict",
    [
        {"endSession": {}},
        {"endSession": {"metadata": {"reason": "done"}}},
    ],
    ids=["empty_end_session", "metadata_end_session"],
)
@patch("cxas_scrapi.core.sessions.wave.open")
@patch("cxas_scrapi.core.sessions.os.makedirs")
def test_bidi_handler_on_message_flushes_outputs_and_audio_on_end_session(
    mock_makedirs: typing.Any,
    mock_wave_open: typing.Any,
    end_session_dict: dict[str, typing.Any],
) -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
        capture_agent_audio=True,
    )

    loud_audio = b"\xff\x0f" * 1600
    text_msg = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(turn_index=1, text="Goodbye now")
    )
    audio_msg = types.BidiSessionServerMessage(
        session_output=types.SessionOutput(turn_index=1, audio=loud_audio)
    )
    handler._on_message(
        MagicMock(),
        json_format.MessageToJson(
            text_msg._pb, preserving_proto_field_name=False
        ),
    )
    handler._on_message(
        MagicMock(),
        json_format.MessageToJson(
            audio_msg._pb, preserving_proto_field_name=False
        ),
    )
    assert resp_q.empty()

    handler._on_message(MagicMock(), json.dumps(end_session_dict))

    assert handler._server_ended_session is True
    assert handler.agent_turn_manager.turn_completed_flag is True
    assert handler.current_turn_outputs == []
    assert handler.current_agent_turn_idx == 1

    flushed = resp_q.get_nowait()
    sentinel = resp_q.get_nowait()
    assert resp_q.empty()

    assert isinstance(flushed, ScrapiRunSessionResponse)
    parsed = ParsedSessionResponse(flushed)
    assert parsed.consolidated_agent_text == "Goodbye now"
    assert parsed.session_ended is True
    assert flushed.agent_audio_paths == {
        0: "/tmp/scrapi_evals/s1/turn_0_agent.wav"
    }
    mock_makedirs.assert_called_once_with("/tmp/scrapi_evals/s1", exist_ok=True)
    mock_wave_open.assert_called_once_with(
        "/tmp/scrapi_evals/s1/turn_0_agent.wav", "wb"
    )

    assert sentinel["session_ended"] is True
    assert sentinel["end_session"] is not None


def test_bidi_handler_on_message_end_session_without_buffered_outputs() -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )

    handler._on_message(MagicMock(), json.dumps({"endSession": {}}))

    assert handler._server_ended_session is True
    sentinel = resp_q.get_nowait()
    assert resp_q.empty()
    assert sentinel["session_ended"] is True
    assert sentinel["end_session"] is not None


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_send_barge_in_pair_post_end_session_teardown_does_not_race_queue(
    mock_sleep: typing.Any,
) -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    def fake_stream(
        input_item: dict[str, typing.Any],
        turn_index: int,
        leading_silence: bool = True,
        trailing_silence: bool = True,
    ) -> None:
        if turn_index == 0:
            handler.current_turn_outputs.append(
                types.SessionOutput(turn_index=1, text="Goodbye forever")
            )
            handler._on_message(MagicMock(), json.dumps({"endSession": {}}))
            handler._on_error(
                MagicMock(), RuntimeError("failed_precondition - goodbye")
            )
            handler._on_close(
                MagicMock(), 1008, "failed_precondition - goodbye"
            )

    handler._stream_input_payload = MagicMock(side_effect=fake_stream)  # type: ignore[method-assign]
    handler._send_silence = MagicMock()  # type: ignore[method-assign]

    handler._send_barge_in_pair(
        {
            "turn": {"audio": b"turn_n"},
            "barge_in_next": {"audio": b"turn_n1"},
            "barge_in_after_ms": 1500,
        },
        idx=0,
    )

    resp_n = resp_q.get_nowait()
    resp_end = resp_q.get_nowait()
    assert resp_q.empty()
    assert isinstance(resp_n, ScrapiRunSessionResponse)
    parsed = ParsedSessionResponse(resp_n)
    assert parsed.consolidated_agent_text == "Goodbye forever"
    assert parsed.session_ended is True
    assert resp_end == {"session_ended": True}


@pytest.mark.parametrize("phase", ["turn_n", "turn_n1"])
def test_bidi_handler_on_message_deferred_end_session_in_barge_in(
    phase: str,
) -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler._defer_turn_flush = True
    handler._barge_in_pair_active = True
    handler._barge_in_phase = phase
    handler.current_turn_outputs.append(
        types.SessionOutput(turn_index=1, text="Turn N")
    )
    handler.next_turn_outputs.append(
        types.SessionOutput(turn_index=2, text="Turn N+1")
    )

    handler._on_message(MagicMock(), json.dumps({"endSession": {}}))

    assert handler._server_ended_session is True
    assert handler.agent_turn_manager.turn_completed_flag is True
    assert resp_q.empty()

    if phase == "turn_n":
        assert ParsedSessionResponse(handler.current_turn_outputs).session_ended
        assert not ParsedSessionResponse(
            handler.next_turn_outputs
        ).session_ended
        assert handler.next_turn_completed_flag is False
    else:
        assert ParsedSessionResponse(handler.next_turn_outputs).session_ended
        assert not ParsedSessionResponse(
            handler.current_turn_outputs
        ).session_ended
        assert handler.next_turn_completed_flag is True

    # A duplicate endSession frame should not append a second EndSession output.
    before_len = len(
        handler.next_turn_outputs
        if phase == "turn_n1"
        else handler.current_turn_outputs
    )
    handler._on_message(MagicMock(), json.dumps({"endSession": {}}))
    after_len = len(
        handler.next_turn_outputs
        if phase == "turn_n1"
        else handler.current_turn_outputs
    )
    assert after_len == before_len


@pytest.mark.parametrize(
    ("close_code", "flag_name"),
    [
        (1000, None),
        (1001, None),
        (1008, "_server_ended_session"),
        (1006, "_self_terminated_transfer"),
    ],
    ids=[
        "code_1000",
        "code_1001",
        "server_ended_session",
        "self_terminated_transfer",
    ],
)
@patch("cxas_scrapi.core.sessions.wave.open")
@patch("cxas_scrapi.core.sessions.os.makedirs")
def test_bidi_handler_on_close_flushes_buffered_outputs_on_clean_close(
    mock_makedirs: typing.Any,
    mock_wave_open: typing.Any,
    close_code: int,
    flag_name: str | None,
) -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
        capture_agent_audio=True,
    )
    handler.current_turn_outputs.append(
        types.SessionOutput(turn_index=1, text="Final farewell")
    )
    handler.turn_audio_buffers[0] = bytearray(b"\xff\x0f" * 800)
    if flag_name is not None:
        setattr(handler, flag_name, True)

    handler._on_close(MagicMock(), close_code, "done")

    flushed = resp_q.get_nowait()
    closed = resp_q.get_nowait()
    assert resp_q.empty()

    assert isinstance(flushed, ScrapiRunSessionResponse)
    assert (
        ParsedSessionResponse(flushed).consolidated_agent_text
        == "Final farewell"
    )
    assert flushed.agent_audio_paths == {
        0: "/tmp/scrapi_evals/s1/turn_0_agent.wav"
    }
    assert handler.current_turn_outputs == []
    assert handler.current_agent_turn_idx == 1
    assert closed == {
        "session_ended": True,
        "connection_closed": True,
        "close_status_code": close_code,
        "close_msg": "done",
    }


def test_bidi_handler_on_close_does_not_flush_on_abnormal_close() -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler.current_turn_outputs.append(
        types.SessionOutput(turn_index=1, text="Truncated reply")
    )

    handler._on_close(MagicMock(), 1006, "")

    closed = resp_q.get_nowait()
    assert resp_q.empty()
    assert closed["connection_closed"] is True
    assert closed["close_status_code"] == 1006
    assert len(handler.current_turn_outputs) == 1


def test_bidi_handler_on_error_treats_post_end_session_teardown_cleanly() -> (
    None
):
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler._server_ended_session = True

    handler._on_error(MagicMock(), RuntimeError("failed_precondition goodbye"))

    item = resp_q.get_nowait()
    assert item == {"session_ended": True}
    assert "connection_error" not in item


def test_bidi_handler_on_error_reports_unexpected_connection_error() -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    err = RuntimeError("socket reset")

    handler._on_error(MagicMock(), err)

    item = resp_q.get_nowait()
    assert item == {"session_ended": True, "connection_error": err}


@pytest.mark.parametrize(
    "turn_n_termination",
    ["tool_call", "session_output_end_session", "server_end_session_frame"],
)
@patch("cxas_scrapi.core.sessions.time.sleep")
def test_send_barge_in_pair_treats_turn_n_end_session_as_self_terminating(
    mock_sleep: typing.Any,
    turn_n_termination: str,
) -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    def fake_stream(
        input_item: dict[str, typing.Any],
        turn_index: int,
        leading_silence: bool = True,
        trailing_silence: bool = True,
    ) -> None:
        if turn_index != 0:
            return
        if turn_n_termination == "tool_call":
            out = types.SessionOutput(
                turn_index=1,
                tool_calls=types.ToolCalls(
                    tool_calls=[
                        types.ToolCall(
                            tool="projects/p/locations/us/apps/a/tools/end_session"
                        )
                    ]
                ),
                turn_completed=True,
            )
            handler.current_turn_outputs.append(out)
            handler.agent_turn_manager.mark_turn_completed()
        elif turn_n_termination == "session_output_end_session":
            handler.current_turn_outputs.append(
                types.SessionOutput(
                    turn_index=1, text="Bye", turn_completed=True
                )
            )
            handler.current_turn_outputs.append(
                types.SessionOutput(
                    turn_index=1, end_session=types.EndSession()
                )
            )
            handler.agent_turn_manager.mark_turn_completed()
        else:
            handler.current_turn_outputs.append(
                types.SessionOutput(turn_index=1, text="Farewell")
            )
            handler._on_message(MagicMock(), json.dumps({"endSession": {}}))

    handler._stream_input_payload = MagicMock(side_effect=fake_stream)  # type: ignore[method-assign]
    handler._send_silence = MagicMock()  # type: ignore[method-assign]

    handler._send_barge_in_pair(
        {
            "turn": {"audio": b"turn_n"},
            "barge_in_next": {"audio": b"turn_n1"},
            "barge_in_after_ms": 1500,
        },
        idx=0,
    )

    assert handler._server_ended_session is True
    assert handler.current_turn_outputs == []

    resp_n = resp_q.get_nowait()
    resp_end = resp_q.get_nowait()
    assert resp_q.empty()
    assert isinstance(resp_n, ScrapiRunSessionResponse)
    assert ParsedSessionResponse(resp_n).session_ended is True
    assert resp_end == {"session_ended": True}

    if turn_n_termination == "server_end_session_frame":
        assert handler._stream_input_payload.call_count == 1
        assert (
            ParsedSessionResponse(resp_n).consolidated_agent_text == "Farewell"
        )


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_send_barge_in_pair_marks_server_ended_when_turn_n1_ends_session(
    mock_sleep: typing.Any,
) -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    def fake_stream(
        input_item: dict[str, typing.Any],
        turn_index: int,
        leading_silence: bool = True,
        trailing_silence: bool = True,
    ) -> None:
        if turn_index == 0:
            handler.current_turn_outputs.append(
                types.SessionOutput(
                    turn_index=1, text="Hello", turn_completed=True
                )
            )
            handler.agent_turn_manager.mark_turn_completed()
        else:
            handler.next_turn_outputs.append(
                types.SessionOutput(
                    turn_index=2,
                    tool_calls=types.ToolCalls(
                        tool_calls=[
                            types.ToolCall(
                                tool="projects/p/locations/us/apps/a/tools/end_session"
                            )
                        ]
                    ),
                    turn_completed=True,
                )
            )
            handler.next_turn_completed_flag = True

    handler._stream_input_payload = MagicMock(side_effect=fake_stream)  # type: ignore[method-assign]
    handler._send_silence = MagicMock()  # type: ignore[method-assign]

    handler._send_barge_in_pair(
        {
            "turn": {"audio": b"turn_n"},
            "barge_in_next": {"audio": b"turn_n1"},
            "barge_in_after_ms": 1500,
        },
        idx=0,
    )

    resp_n = resp_q.get_nowait()
    resp_n1 = resp_q.get_nowait()
    assert isinstance(resp_n, ScrapiRunSessionResponse)
    assert isinstance(resp_n1, ScrapiRunSessionResponse)
    assert ParsedSessionResponse(resp_n1).session_ended is True
    assert handler._server_ended_session is True


def test_send_turn_with_barge_in_normalizes_post_end_session_close_on_n1() -> (
    None
):
    session = _make_interactive_session()
    resp_n_obj = ScrapiRunSessionResponse(
        original_response=types.RunSessionResponse(
            outputs=[
                types.SessionOutput(text="Goodbye"),
                types.SessionOutput(end_session=types.EndSession()),
            ]
        )
    )
    session.response_queue.put(resp_n_obj)
    session.response_queue.put(
        {
            "session_ended": True,
            "connection_closed": True,
            "close_status_code": 1008,
            "close_msg": "failed_precondition - goodbye",
        }
    )

    resp_n, resp_n1 = session.send_turn_with_barge_in(
        text="Hello",
        barge_in_text="Wait",
        barge_in_after_ms=300,
        audio_bytes=b"\x01\x00" * 160,
        barge_in_audio_bytes=b"\x01\x00" * 160,
    )
    assert resp_n is resp_n_obj
    assert resp_n1 == {"session_ended": True}


def test_send_turn_with_barge_in_raises_on_abnormal_close_when_not_ended() -> (
    None
):
    session = _make_interactive_session()
    session.response_queue.put(
        {
            "session_ended": True,
            "connection_closed": True,
            "close_status_code": 1006,
            "close_msg": "",
        }
    )
    with pytest.raises(BidiSessionError, match="closed abnormally"):
        session.send_turn_with_barge_in(
            text="Hello",
            barge_in_text="Wait",
            barge_in_after_ms=300,
            audio_bytes=b"\x01\x00" * 160,
            barge_in_audio_bytes=b"\x01\x00" * 160,
        )

    resp_n_obj = ScrapiRunSessionResponse(
        original_response=types.RunSessionResponse(
            outputs=[types.SessionOutput(text="Still active")]
        )
    )
    session.response_queue.put(resp_n_obj)
    session.response_queue.put(
        {
            "session_ended": True,
            "connection_closed": True,
            "close_status_code": 1011,
            "close_msg": "internal error",
        }
    )
    with pytest.raises(BidiSessionError, match="closed abnormally") as exc_info:
        session.send_turn_with_barge_in(
            text="Hello",
            barge_in_text="Wait",
            barge_in_after_ms=300,
            audio_bytes=b"\x01\x00" * 160,
            barge_in_audio_bytes=b"\x01\x00" * 160,
        )
    assert exc_info.value.close_status_code == 1011


def test_send_turn_with_barge_in_still_raises_connection_error_on_n1_after_end() -> (
    None
):
    session = _make_interactive_session()
    resp_n_obj = ScrapiRunSessionResponse(
        original_response=types.RunSessionResponse(
            outputs=[types.SessionOutput(end_session=types.EndSession())]
        )
    )
    session.response_queue.put(resp_n_obj)
    session.response_queue.put(
        {
            "session_ended": True,
            "connection_error": RuntimeError("transport error"),
        }
    )
    with pytest.raises(BidiSessionError, match="connection error"):
        session.send_turn_with_barge_in(
            text="Hello",
            barge_in_text="Wait",
            barge_in_after_ms=300,
            audio_bytes=b"\x01\x00" * 160,
            barge_in_audio_bytes=b"\x01\x00" * 160,
        )


def test_on_message_skips_duration_reparse_on_audio_only_chunks() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
        capture_agent_audio=False,
    )
    handler.agent_turn_manager.prepare_for_turn(expected_turn_index=1)
    pcm = b"\xff\x0f" * 800
    audio_msg = json.dumps(
        {
            "sessionOutput": {
                "turnIndex": 1,
                "audio": base64.b64encode(pcm).decode("ascii"),
            }
        }
    )
    text_msg = json.dumps(
        {
            "sessionOutput": {
                "turnIndex": 1,
                "text": "Hello there how can I help today",
            }
        }
    )

    with patch.object(
        handler,
        "_update_estimated_duration",
        wraps=handler._update_estimated_duration,
    ) as spy_update:
        handler._on_message(None, text_msg)
        for _ in range(20):
            handler._on_message(None, audio_msg)

    assert spy_update.call_count == 1
    assert len(handler._current_turn_text_outputs) == 1
    assert handler.agent_turn_manager.expected_duration_seconds is not None


def test_interactive_preserves_mid_turn_low_rms_pauses_after_speech_starts() -> (
    None
):
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
        capture_agent_audio=False,
    )
    handler.agent_turn_manager.prepare_for_turn(expected_turn_index=1)
    silence = base64.b64encode(b"\x00" * 3200).decode("ascii")
    speech = base64.b64encode(b"\xff\x0f" * 1600).decode("ascii")

    handler._on_message(
        None, json.dumps({"sessionOutput": {"turnIndex": 1, "audio": silence}})
    )
    assert handler.agent_turn_manager.len_audio_bytes_received == 0
    assert handler.agent_turn_manager.first_audio_received_time is None

    handler._on_message(
        None, json.dumps({"sessionOutput": {"turnIndex": 1, "audio": speech}})
    )
    assert handler.agent_turn_manager.len_audio_bytes_received == 3200

    handler._on_message(
        None, json.dumps({"sessionOutput": {"turnIndex": 1, "audio": silence}})
    )
    assert handler.agent_turn_manager.len_audio_bytes_received == 6400
    assert len(handler.turn_audio_buffers[0]) == 6400


def test_bidi_interactive_session_close_aborts_socket_and_silence_loop() -> (
    None
):
    session = _make_interactive_session()
    mock_ws = MagicMock()
    mock_ws.sock.connected = True
    session.handler.ws_app = mock_ws
    session.wst = MagicMock()

    session.close()

    assert session.handler._ws_closed is True
    assert session.handler.agent_turn_manager.turn_completed_flag is True
    mock_ws.close.assert_called_once()
    session.wst.join.assert_called_once_with(timeout=5)
    assert session.input_queue.get_nowait() is None


def test_send_single_input_skips_sleep_when_variables_will_continue() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    with patch("cxas_scrapi.core.sessions.time.sleep") as mock_sleep:
        handler._send_single_input(
            {"variables": {"k": "v"}, "will_continue": True}, idx=0
        )

    mock_sleep.assert_not_called()
    sent_payload = handler.ws_app.send.call_args[0][0]
    assert (
        '"willContinue": true' in sent_payload
        or '"willContinue":true' in sent_payload
    )


def test_stream_input_payload_sets_will_continue_on_variables() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    with patch("cxas_scrapi.core.sessions.time.sleep") as mock_sleep:
        handler._stream_input_payload(
            {"audio": b"\x01\x00" * 160, "variables": {"k": "v"}},
            turn_index=0,
            leading_silence=False,
            trailing_silence=False,
        )

    first_sent = handler.ws_app.send.call_args_list[0][0][0]
    assert (
        '"willContinue": true' in first_sent
        or '"willContinue":true' in first_sent
    )
    assert all(call.args != (0.5,) for call in mock_sleep.call_args_list)


def test_bidi_handler_run_passes_skip_utf8_and_cached_ssl_context() -> None:
    captured_kwargs: dict[str, typing.Any] = {}

    def _fake_run_forever(**kwargs: typing.Any) -> None:
        captured_kwargs.update(kwargs)

    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
    )
    mock_ws_app = MagicMock()
    mock_ws_app.run_forever.side_effect = _fake_run_forever

    with patch(
        "cxas_scrapi.core.sessions.websocket.WebSocketApp",
        return_value=mock_ws_app,
    ):
        wst = handler.run()
        wst.join(timeout=5)

    assert captured_kwargs["skip_utf8_validation"] is True
    assert isinstance(captured_kwargs["sslopt"]["context"], ssl.SSLContext)
    assert (
        captured_kwargs["sslopt"]["context"]
        is BidiSessionHandler._get_ws_ssl_context()
    )


def test_on_message_pure_audio_fast_path_bytes_and_barge_in_parity() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
        capture_agent_audio=False,
    )
    handler.agent_turn_manager.prepare_for_turn(expected_turn_index=1)
    loud_pcm = b"\xff\x0f" * 400
    quiet_pcm = b"\x00\x00" * 400
    loud_b64 = base64.b64encode(loud_pcm).decode("ascii")
    quiet_b64 = base64.b64encode(quiet_pcm).decode("ascii")

    with patch(
        "cxas_scrapi.core.sessions.json_format.ParseDict",
        side_effect=AssertionError("pure audio frames should use fast path"),
    ):
        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 1, "audio": quiet_b64}}
            ).encode("utf-8"),
        )
        assert handler.outputs == []
        assert handler.agent_turn_manager.len_audio_bytes_received == 0

        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 1, "audio": loud_b64}}
            ).encode("utf-8"),
        )
        assert len(handler.outputs) == 1
        assert handler.outputs[0].turn_index == 1
        assert handler.outputs[0].audio == loud_pcm
        assert handler.turn_audio_buffers[0] == bytearray(loud_pcm)

        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 1, "audio": quiet_b64}}
            ).encode("utf-8"),
        )
        assert len(handler.outputs) == 2
        assert len(handler.turn_audio_buffers[0]) == len(loud_pcm) + len(
            quiet_pcm
        )

        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 2, "audio": loud_b64}}
            ).encode("utf-8"),
        )
        assert len(handler.outputs) == 2

        handler._barge_in_pair_active = True
        handler._turn_n_server_idx = 1
        handler._barge_in_phase = "turn_n1"
        handler._on_message(
            None,
            json.dumps(
                {"sessionOutput": {"turnIndex": 2, "audio": loud_b64}}
            ).encode("utf-8"),
        )
        assert len(handler.next_turn_outputs) == 1
        assert handler.next_turn_outputs[0].turn_index == 2
        assert handler.turn_audio_buffers[1] == bytearray(loud_pcm)

    handler._barge_in_pair_active = False
    handler._on_message(
        None,
        json.dumps(
            {
                "sessionOutput": {
                    "turnIndex": 1,
                    "text": "hello",
                }
            }
        ).encode("utf-8"),
    )
    assert handler.outputs[-1].text == "hello"

    handler._on_message(
        None,
        json.dumps(
            {
                "sessionOutput": {
                    "turnIndex": 1,
                    "audio": loud_b64,
                    "turnCompleted": True,
                }
            }
        ).encode("utf-8"),
    )
    assert handler.agent_turn_manager.turn_completed_flag is True


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_send_silence_uses_background_noise_chunk(
    mock_sleep: typing.Any,
) -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake_token",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        inputs=[],
        background_noise_file="call_center",
        bg_noise_snr=12.0,
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    handler._send_silence(1)

    handler.ws_app.send.assert_called_once()
    sent_json = handler.ws_app.send.call_args[0][0]
    assert sent_json != BidiSessionHandler._get_static_silence_100ms_json()
    assert "realtimeInput" in json.loads(sent_json)
    mock_sleep.assert_called_once()


@patch("cxas_scrapi.core.sessions.time.sleep")
def test_stream_input_payload_skips_variables_sleep_when_will_continue(
    mock_sleep: typing.Any,
) -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake_token",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        inputs=[],
    )
    handler.ws_app = MagicMock()
    handler.ws_app.sock.connected = True

    handler._stream_input_payload(
        {"variables": {"k": "v"}, "will_continue": True}, turn_index=0
    )
    mock_sleep.assert_not_called()

    handler._stream_input_payload({"variables": {"k": "v"}}, turn_index=0)
    mock_sleep.assert_called_once_with(0.5)


def test_pure_audio_fast_path_bails_out_on_dual_turn_index_keys() -> None:
    handler = BidiSessionHandler(
        location="us",
        token="fake",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=queue.Queue(),
    )
    loud_b64 = base64.b64encode(b"\xff\x0f" * 400).decode("ascii")
    assert (
        handler._try_handle_pure_audio_output(
            {"audio": loud_b64, "turnIndex": 1, "turn_index": 2}
        )
        is False
    )


def test_ws_ssl_context_cache_keys_on_sslkeylogfile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(BidiSessionHandler, "_ws_ssl_contexts", {})
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    ctx_default = BidiSessionHandler._get_ws_ssl_context()
    assert BidiSessionHandler._get_ws_ssl_context() is ctx_default

    monkeypatch.setenv("SSLKEYLOGFILE", "/tmp/test_ssl_keylog.txt")
    ctx_keylog = BidiSessionHandler._get_ws_ssl_context()
    assert ctx_keylog is not ctx_default
    assert BidiSessionHandler._get_ws_ssl_context() is ctx_keylog


def _make_loopback_tls_contexts(
    tmp_path: Path,
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl binary not available for TLS loopback test")
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    client_ctx = ssl.create_default_context(cafile=str(cert))
    return server_ctx, client_ctx


def _start_ws_loopback_server(
    *,
    server_ssl_ctx: ssl.SSLContext | None = None,
    stall_reads: bool = False,
) -> tuple[str, list[int], threading.Event, threading.Thread]:
    """Starts a minimal RFC 6455 loopback peer that never echoes Close."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if stall_reads:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stop_event = threading.Event()
    received_opcodes: list[int] = []

    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return bytes(buf)
            buf.extend(chunk)
        return bytes(buf)

    def _serve() -> None:
        conn: socket.socket | None = None
        try:
            srv.settimeout(5.0)
            raw_conn, _ = srv.accept()
            conn = (
                server_ssl_ctx.wrap_socket(raw_conn, server_side=True)
                if server_ssl_ctx is not None
                else raw_conn
            )
            conn.settimeout(5.0)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            ws_key = ""
            for line in req.decode("latin1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    ws_key = line.split(":", 1)[1].strip()
                    break
            accept = base64.b64encode(
                hashlib.sha1(
                    (ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
                ).digest()
            ).decode()
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            if stall_reads:
                stop_event.wait(10.0)
                return
            conn.settimeout(0.2)
            while not stop_event.is_set():
                try:
                    hdr = _recv_exact(conn, 2)
                except TimeoutError:
                    continue
                if len(hdr) < 2:
                    break
                opcode = hdr[0] & 0x0F
                masked = bool(hdr[1] & 0x80)
                length = hdr[1] & 0x7F
                if length == 126:
                    length = int.from_bytes(_recv_exact(conn, 2), "big")
                elif length == 127:
                    length = int.from_bytes(_recv_exact(conn, 8), "big")
                if masked:
                    _recv_exact(conn, 4)
                if length:
                    _recv_exact(conn, length)
                received_opcodes.append(opcode)
                if opcode == 0x8:
                    # Intentionally never echo Close; hold socket open.
                    stop_event.wait(10.0)
                    break
        except OSError:
            pass
        finally:
            if conn is not None:
                with contextlib.suppress(OSError):
                    conn.close()
            srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    scheme = "wss" if server_ssl_ctx is not None else "ws"
    return f"{scheme}://127.0.0.1:{port}", received_opcodes, stop_event, thread


@pytest.mark.parametrize("use_tls", [False, True])
def test_bidi_shutdown_socket_wakes_non_echoing_peer(
    use_tls: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_ctx, client_ctx = (
        _make_loopback_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    uri, opcodes, stop_event, srv_thread = _start_ws_loopback_server(
        server_ssl_ctx=server_ctx
    )
    try:
        if client_ctx is not None:
            monkeypatch.setattr(
                BidiSessionHandler,
                "_get_ws_ssl_context",
                classmethod(lambda cls: client_ctx),
            )
        handler = BidiSessionHandler(
            location="us",
            token="fake-token",
            config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
            input_queue=queue.Queue(),
            response_queue=queue.Queue(),
        )
        handler.uri = uri
        wst = handler.run()
        deadline = time.monotonic() + 3.0
        while not handler.config_sent and time.monotonic() < deadline:
            time.sleep(0.02)
        assert handler.config_sent is True
        raw_sock = handler.ws_app.sock.sock

        t0 = time.monotonic()
        handler._shutdown_socket()
        wst.join(timeout=2.0)
        elapsed = time.monotonic() - t0

        assert elapsed < 1.5
        assert not wst.is_alive()
        assert raw_sock.fileno() == -1
        # Wait briefly for loopback thread to finish reading the Close frame.
        deadline = time.monotonic() + 1.0
        while 0x8 not in opcodes and time.monotonic() < deadline:
            time.sleep(0.02)
        assert 0x8 in opcodes
    finally:
        stop_event.set()
        srv_thread.join(timeout=2.0)


def test_bidi_interactive_close_prompt_without_close_echo() -> None:
    uri, opcodes, stop_event, srv_thread = _start_ws_loopback_server()
    try:
        session = _make_interactive_session()
        session.handler.uri = uri
        session.start()
        deadline = time.monotonic() + 3.0
        while not session.handler.config_sent and time.monotonic() < deadline:
            time.sleep(0.02)
        assert session.handler.config_sent is True

        t0 = time.monotonic()
        session.close()
        elapsed = time.monotonic() - t0

        assert elapsed < 1.5
        assert session.wst is not None
        assert not session.wst.is_alive()
        deadline = time.monotonic() + 1.0
        while 0x8 not in opcodes and time.monotonic() < deadline:
            time.sleep(0.02)
        assert 0x8 in opcodes
    finally:
        stop_event.set()
        srv_thread.join(timeout=2.0)


@pytest.mark.parametrize("use_tls", [False, True])
def test_bidi_run_timeout_unblocks_stalled_sender(
    use_tls: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_ctx, client_ctx = (
        _make_loopback_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    uri, _opcodes, stop_event, srv_thread = _start_ws_loopback_server(
        server_ssl_ctx=server_ctx,
        stall_reads=True,
    )
    try:
        if client_ctx is not None:
            monkeypatch.setattr(
                BidiSessionHandler,
                "_get_ws_ssl_context",
                classmethod(lambda cls: client_ctx),
            )
        monkeypatch.setattr(
            "cxas_scrapi.core.sessions._BIDI_RUN_TIMEOUT_S", 0.5
        )
        handler = BidiSessionHandler(
            location="us",
            token="fake-token",
            config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
            inputs=[{"text": "x" * (16 * 1024 * 1024)}],
        )
        handler.uri = uri

        t0 = time.monotonic()
        with pytest.raises(BidiSessionError, match="timed out"):
            handler.run()
        elapsed = time.monotonic() - t0

        assert elapsed < 3.0
    finally:
        stop_event.set()
        srv_thread.join(timeout=2.0)


def test_bidi_interactive_close_unblocks_when_ws_lock_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(BidiSessionHandler, "_silence_loop", lambda self: None)
    uri, _opcodes, stop_event, srv_thread = _start_ws_loopback_server(
        stall_reads=True
    )
    try:
        session = _make_interactive_session()
        session.handler.uri = uri
        session.start()
        deadline = time.monotonic() + 3.0
        while not session.handler.config_sent and time.monotonic() < deadline:
            time.sleep(0.02)
        assert session.handler.config_sent is True
        ws = session.handler.ws_app.sock
        raw_sock = ws.sock

        # Simulate the receiver thread holding ws.lock while blocked on a full
        # send buffer (e.g. replying to a server PING or Close frame), while
        # _ws_send_lock stays free so _shutdown_socket hits the ws.lock wait.
        lock_held = threading.Event()

        def _hold_ws_lock_on_stalled_send() -> None:
            with ws.lock:
                lock_held.set()
                with contextlib.suppress(OSError):
                    raw_sock.sendall(b"\x00" * (16 * 1024 * 1024))

        holder = threading.Thread(
            target=_hold_ws_lock_on_stalled_send, daemon=True
        )
        holder.start()
        assert lock_held.wait(timeout=2.0)
        assert not session.handler._ws_send_lock.locked()

        caller_tid = threading.get_ident()
        caller_created_frame = False
        orig_create_frame = websocket.ABNF.create_frame

        def _track_create_frame(
            *args: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            nonlocal caller_created_frame
            if threading.get_ident() == caller_tid:
                caller_created_frame = True
            return orig_create_frame(*args, **kwargs)

        with patch(
            "websocket.ABNF.create_frame", side_effect=_track_create_frame
        ):
            t0 = time.monotonic()
            session.close()
            elapsed = time.monotonic() - t0
        holder.join(timeout=2.0)

        assert elapsed < 3.0
        assert session.wst is not None
        assert not session.wst.is_alive()
        assert not holder.is_alive()
        assert raw_sock.fileno() == -1
        assert caller_created_frame is False
    finally:
        stop_event.set()
        srv_thread.join(timeout=2.0)


def test_bidi_send_inputs_error_records_connection_error() -> None:
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake-token",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    err = BrokenPipeError("peer reset during config send")
    handler.ws_app = MagicMock()
    handler.ws_app.send.side_effect = err
    handler.ws_app.sock = None

    handler._send_inputs()

    assert handler._connection_error is err
    assert handler._client_initiated_shutdown is True
    queued = resp_q.get_nowait()
    assert queued == {"session_ended": True, "connection_error": err}


def test_bidi_on_error_preserves_first_error_and_ignores_client_shutdown() -> (
    None
):
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="fake-token",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )

    first = TimeoutError("bidi run timed out")
    handler._on_error(None, first)
    handler._on_error(None, OSError("socket reset"))
    assert handler._connection_error is first

    # Client-initiated shutdown returns early from _on_error without setting
    # _connection_error or queuing a connection_error on a clean close.
    clean_q: queue.Queue[typing.Any] = queue.Queue()
    clean_handler = BidiSessionHandler(
        location="us",
        token="fake-token",
        config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        input_queue=queue.Queue(),
        response_queue=clean_q,
    )
    clean_handler._client_initiated_shutdown = True
    clean_handler._on_error(None, OSError("shutdown mid-frame"))
    assert clean_handler._connection_error is None
    assert clean_handler._ws_closed is True
    assert clean_q.empty()


def test_bidi_shutdown_socket_skips_close_frame_when_not_connected() -> None:
    s1, s2 = socket.socketpair()
    try:
        handler = BidiSessionHandler(
            location="us",
            token="fake-token",
            config={"session": "projects/p/locations/us/apps/a/sessions/s1"},
        )
        ws = MagicMock()
        ws.connected = False
        ws.sock = s1
        ws.lock = threading.Lock()
        ws_app = MagicMock()
        ws_app.sock = ws
        ws_app.keep_running = True
        handler.ws_app = ws_app

        handler._shutdown_socket(graceful=True)

        assert handler._client_initiated_shutdown is True
        assert ws_app.keep_running is False
        s2.settimeout(0.2)
        assert s2.recv(16) == b""
    finally:
        s1.close()
        s2.close()
