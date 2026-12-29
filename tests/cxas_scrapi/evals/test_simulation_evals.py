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


"""Unit tests for the eval conversation utility."""

import concurrent.futures
import io
import json
import typing
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from cxas_scrapi.core import traces as traces_mod
from cxas_scrapi.core.sessions import BidiSessionError, Modality
from cxas_scrapi.evals.naturalness import (
    NaturalnessConfig,
    NaturalnessFactor,
    NaturalnessLabel,
    NaturalnessResult,
    TurnNaturalness,
    parse_naturalness_config,
)
from cxas_scrapi.evals.simulation_evals import (
    LLMUserConversation,
    SimulationEvals,
    SimulationReport,
    Step,
    StepProgress,
    StepStatus,
    ToolCall,
    Turn,
    _normalize_modality,
    actual_caller_turns,
    expected_caller_turns,
)
from cxas_scrapi.utils.eval_utils import (
    ExpectationResult,
    ExpectationStatus,
)


def test_llm_user_conversation() -> None:
    mock_gemini_client = MagicMock()

    user_utterance_0 = "event: welcome"
    agent_response_1 = "Hi, how can I help you?"
    user_utterance_1 = "I want to book a flight."
    agent_response_2 = "Done"

    step_1 = Step(
        goal="Book a flight", success_criteria="Successfully booked a flight"
    )

    mock_gemini_client.generate.return_value = LLMUserConversation.Output(
        next_user_utterance=user_utterance_1,
        step_progresses=[
            StepProgress(
                step=step_1,
                status=StepStatus.COMPLETED,
                justification="User booked a flight.",
            )
        ],
    )

    test_case = {
        "name": "test_case_2",
        "user_utterances": [],
        "steps": [step_1.model_dump()],
    }

    llm_conv = LLMUserConversation(
        genai_client=mock_gemini_client,
        genai_model="gemini-3.1-flash-lite",
        test_case=test_case,
    )

    assert llm_conv.steps_progress[0].status == StepStatus.NOT_STARTED

    got_user_utterance_0, _ = llm_conv.next_user_utterance("")
    assert got_user_utterance_0 == user_utterance_0
    assert llm_conv.get_num_turns() == 1
    assert llm_conv.get_transcript() == "\n".join([f"User: {user_utterance_0}"])

    got_user_utterance_1, _ = llm_conv.next_user_utterance(agent_response_1)
    assert got_user_utterance_1 == user_utterance_1
    assert llm_conv.get_num_turns() == 2
    assert llm_conv.get_transcript() == "\n".join(
        [
            f"User: {user_utterance_0}",
            f"Agent: {agent_response_1}",
            f"User: {user_utterance_1}",
        ]
    )

    assert llm_conv.steps_progress[0].status == StepStatus.COMPLETED

    got_user_utterance_2, _ = llm_conv.next_user_utterance(agent_response_2)
    assert got_user_utterance_2 == ""
    assert llm_conv.get_num_turns() == 3
    assert llm_conv.get_transcript() == "\n".join(
        [
            f"User: {user_utterance_0}",
            f"Agent: {agent_response_1}",
            f"User: {user_utterance_1}",
            f"Agent: {agent_response_2}",
            "User: ",
        ]
    )

    mock_gemini_client.generate.assert_called_once()


def test_llm_user_conversation_max_turns() -> None:
    mock_gemini_client = MagicMock()

    user_utterance_0 = "event: welcome"
    agent_response_1 = "Hi, how can I help you?"

    step_1 = Step(
        goal="Book a flight", success_criteria="Successfully booked a flight"
    )

    test_case = {
        "name": "test_case_max_turns",
        "user_utterances": [],
        "steps": [step_1.model_dump()],
    }

    llm_conv = LLMUserConversation(
        genai_client=mock_gemini_client,
        genai_model="gemini-3.1-flash-lite",
        test_case=test_case,
        max_turns=1,
    )

    got_user_utterance_0, _ = llm_conv.next_user_utterance("")
    assert got_user_utterance_0 == user_utterance_0
    assert llm_conv.get_num_turns() == 1
    assert llm_conv.get_transcript() == "\n".join([f"User: {user_utterance_0}"])

    # Last turn since we reached the max turns.
    got_user_utterance_1, _ = llm_conv.next_user_utterance(agent_response_1)
    assert got_user_utterance_1 == ""
    assert llm_conv.get_num_turns() == 2
    assert llm_conv.get_transcript() == "\n".join(
        [
            f"User: {user_utterance_0}",
            f"Agent: {agent_response_1}",
            "User: ",
        ]
    )

    # LLM call never gets made because we reached the max turns.
    mock_gemini_client.generate.assert_not_called()
    assert llm_conv.steps_progress[0].status == StepStatus.NOT_STARTED


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_user_simulator(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I want to book a flight", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Setup mock agent responses
    mock_response_1 = MagicMock()
    mock_response_1.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output_1 = MagicMock()
    mock_output_1.text = "Where to?"
    mock_response_1.outputs = [mock_output_1]

    mock_response_2 = MagicMock()
    mock_response_2.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output_2 = MagicMock()
    mock_output_2.text = "Flight booked."
    mock_response_2.outputs = [mock_output_2]
    mock_sessions.run.side_effect = [mock_response_1, mock_response_2]

    # Initialize the SimulationEvals
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    # Run the simulation
    test_case = {"steps": []}
    result_conv = simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
    )

    # Assertions
    mock_sessions.run.assert_any_call(
        session_id="123",
        event="welcome",
        variables={},
        modality="text",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
    )
    mock_sessions.run.assert_any_call(
        session_id="123",
        text="I want to book a flight",
        variables={},
        modality="text",
        turn_num=1,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
    )
    mock_eval_conv.next_user_utterance.assert_any_call("Where to?")
    mock_eval_conv.next_user_utterance.assert_any_call("Flight booked.")
    assert result_conv == mock_eval_conv
    assert mock_sessions.run.call_count == 2


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_user_simulator_audio_single_stream(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I want to book a flight", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Mock Response 1 (Diagnostic Info only, simulating audio response
    # text capture)
    mock_response_1 = MagicMock()
    mock_output_1 = MagicMock()
    mock_output_1.text = ""  # Empty high-level text

    mock_msg_1 = MagicMock()
    mock_msg_1.role = "model"
    mock_chunk_1 = MagicMock()
    mock_chunk_1._pb.WhichOneof.return_value = "text"
    mock_chunk_1.text = "Where to?"
    mock_msg_1.chunks = [mock_chunk_1]

    mock_diag_1 = MagicMock()
    mock_diag_1.messages = [mock_msg_1]
    mock_output_1.diagnostic_info = mock_diag_1
    mock_response_1.outputs = [mock_output_1]

    # Mock Response 2 (High-level text)
    mock_response_2 = MagicMock()
    mock_output_2 = MagicMock()
    mock_output_2.text = "Flight booked."
    mock_output_2.diagnostic_info = None
    mock_response_2.outputs = [mock_output_2]

    mock_interactive_session = MagicMock()
    mock_sessions.create_interactive_session.return_value = (
        mock_interactive_session
    )
    mock_interactive_session.send_turn.side_effect = [
        mock_response_1,
        mock_response_2,
    ]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        modality="audio",
        single_bidi_stream=True,
    )

    mock_sessions.run.assert_not_called()
    mock_sessions.create_interactive_session.assert_called_once_with(
        session_id="123",
        capture_agent_audio=False,
        background_noise_file=None,
        use_tool_fakes=False,
        skip_playback_wait=False,
        voice_config=None,
    )
    mock_interactive_session.start.assert_called_once()
    mock_interactive_session.send_turn.assert_any_call(
        "event: welcome",
        {},
    )
    mock_interactive_session.send_turn.assert_any_call(
        "I want to book a flight",
        {},
    )
    mock_interactive_session.close.assert_called_once()

    # Verify text was extracted from Diagnostic Info
    # Note: text += chunk.text + " " so it should assert "Where to? "
    mock_eval_conv.next_user_utterance.assert_any_call("Where to?")
    mock_eval_conv.next_user_utterance.assert_any_call("Flight booked.")
    assert mock_interactive_session.send_turn.call_count == 2


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_user_simulator_audio(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    """Default audio simulations use one bidi connection per turn."""
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I want to book a flight", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Mock Response 1 (Diagnostic Info only, simulating audio response
    # text capture)
    mock_response_1 = MagicMock()
    mock_output_1 = MagicMock()
    mock_output_1.text = ""  # Empty high-level text

    mock_msg_1 = MagicMock()
    mock_msg_1.role = "model"
    mock_chunk_1 = MagicMock()
    mock_chunk_1._pb.WhichOneof.return_value = "text"
    mock_chunk_1.text = "Where to?"
    mock_msg_1.chunks = [mock_chunk_1]

    mock_diag_1 = MagicMock()
    mock_diag_1.messages = [mock_msg_1]
    mock_output_1.diagnostic_info = mock_diag_1
    mock_response_1.outputs = [mock_output_1]

    # Mock Response 2 (High-level text)
    mock_response_2 = MagicMock()
    mock_output_2 = MagicMock()
    mock_output_2.text = "Flight booked."
    mock_output_2.diagnostic_info = None
    mock_response_2.outputs = [mock_output_2]

    mock_sessions.run.side_effect = [mock_response_1, mock_response_2]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        modality="audio",
    )

    mock_sessions.create_interactive_session.assert_not_called()
    mock_sessions.run.assert_any_call(
        session_id="123",
        event="welcome",
        variables={},
        modality="audio",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
    )
    mock_sessions.run.assert_any_call(
        session_id="123",
        text="I want to book a flight",
        variables={},
        modality="audio",
        turn_num=1,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
    )

    # Verify text was extracted from Diagnostic Info
    # Note: text += chunk.text + " " so it should assert "Where to? "
    mock_eval_conv.next_user_utterance.assert_any_call("Where to?")
    mock_eval_conv.next_user_utterance.assert_any_call("Flight booked.")
    assert mock_sessions.run.call_count == 2


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_user_simulator_audio_with_tool_fakes(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I want to book a flight", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Mock Response 1
    mock_response_1 = MagicMock()
    mock_output_1 = MagicMock()
    mock_output_1.text = ""

    mock_msg_1 = MagicMock()
    mock_msg_1.role = "model"
    mock_chunk_1 = MagicMock()
    mock_chunk_1._pb.WhichOneof.return_value = "text"
    mock_chunk_1.text = "Where to?"
    mock_msg_1.chunks = [mock_chunk_1]

    mock_diag_1 = MagicMock()
    mock_diag_1.messages = [mock_msg_1]
    mock_output_1.diagnostic_info = mock_diag_1
    mock_response_1.outputs = [mock_output_1]

    # Mock Response 2
    mock_response_2 = MagicMock()
    mock_output_2 = MagicMock()
    mock_output_2.text = "Flight booked."
    mock_output_2.diagnostic_info = None
    mock_response_2.outputs = [mock_output_2]

    mock_interactive_session = MagicMock()
    mock_sessions.create_interactive_session.return_value = (
        mock_interactive_session
    )
    mock_interactive_session.send_turn.side_effect = [
        mock_response_1,
        mock_response_2,
    ]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        modality="audio",
        use_tool_fakes=True,
        single_bidi_stream=True,
    )

    mock_sessions.create_interactive_session.assert_called_once_with(
        session_id="123",
        capture_agent_audio=False,
        background_noise_file=None,
        use_tool_fakes=True,
        skip_playback_wait=False,
        voice_config=None,
    )
    mock_interactive_session.start.assert_called_once()
    mock_interactive_session.close.assert_called_once()


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_user_simulator_audio_with_eval_enabled(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I want to book a flight", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Mock Response 1
    mock_response_1 = MagicMock()
    mock_output_1 = MagicMock()
    mock_output_1.text = ""  # Empty high-level text

    mock_msg_1 = MagicMock()
    mock_msg_1.role = "model"
    mock_chunk_1 = MagicMock()
    mock_chunk_1._pb.WhichOneof.return_value = "text"
    mock_chunk_1.text = "Where to?"
    mock_msg_1.chunks = [mock_chunk_1]

    mock_diag_1 = MagicMock()
    mock_diag_1.messages = [mock_msg_1]
    mock_output_1.diagnostic_info = mock_diag_1
    mock_response_1.outputs = [mock_output_1]
    mock_response_1.agent_audio_paths = {
        0: "/tmp/scrapi_evals/123/turn_0_agent.wav"
    }

    # Mock Response 2
    mock_response_2 = MagicMock()
    mock_output_2 = MagicMock()
    mock_output_2.text = "Flight booked."
    mock_output_2.diagnostic_info = None
    mock_response_2.outputs = [mock_output_2]
    mock_response_2.agent_audio_paths = {
        0: "/tmp/scrapi_evals/123/turn_1_agent.wav"
    }

    mock_interactive_session = MagicMock()
    mock_sessions.create_interactive_session.return_value = (
        mock_interactive_session
    )
    mock_interactive_session.send_turn.side_effect = [
        mock_response_1,
        mock_response_2,
    ]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        modality="audio",
        capture_agent_audio=True,
        single_bidi_stream=True,
    )

    mock_sessions.create_interactive_session.assert_called_once_with(
        session_id="123",
        capture_agent_audio=True,
        background_noise_file=None,
        use_tool_fakes=False,
        skip_playback_wait=False,
        voice_config=None,
    )
    mock_interactive_session.start.assert_called_once()
    mock_interactive_session.send_turn.assert_any_call(
        "event: welcome",
        {},
    )
    mock_interactive_session.send_turn.assert_any_call(
        "I want to book a flight",
        {},
    )
    mock_interactive_session.close.assert_called_once()

    assert mock_interactive_session.send_turn.call_count == 2
    assert mock_eval_conv.agent_audio_paths == {
        0: "/tmp/scrapi_evals/123/turn_0_agent.wav",
        1: "/tmp/scrapi_evals/123/turn_1_agent.wav",
    }


def test_parse_agent_response_standard() -> None:
    mock_response = MagicMock()
    mock_output = MagicMock()
    mock_output.text = "Hello there"

    # Mock tool calls
    mock_tc = MagicMock()
    mock_tc.tool = "some_tool"
    mock_tc.args = {"arg": "val"}
    mock_output.tool_calls.tool_calls = [mock_tc]

    mock_response.outputs = [mock_output]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    with patch(
        "cxas_scrapi.evals.simulation_evals.Sessions._expand_pb_struct",
        return_value={"arg": "val"},
    ):
        agent_text, trace_chunks, session_ended, _ = (
            simulator._parse_agent_response(mock_response)
        )

    assert agent_text == "Hello there"
    assert any("Tool Call (Output): some_tool" in c for c in trace_chunks)
    assert not session_ended


def test_parse_agent_response_agent_transfer() -> None:
    mock_response = MagicMock()
    mock_output = MagicMock()
    mock_output.text = ""

    mock_msg = MagicMock()
    mock_msg.role = "model"
    mock_chunk = MagicMock()
    mock_chunk._pb.WhichOneof.return_value = "agent_transfer"
    mock_chunk.agent_transfer.display_name = "Billing Agent"
    mock_msg.chunks = [mock_chunk]

    mock_diag = MagicMock()
    mock_diag.messages = [mock_msg]
    mock_output.diagnostic_info = mock_diag
    mock_response.outputs = [mock_output]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    (
        _agent_text,
        trace_chunks,
        session_ended,
        _,
    ) = simulator._parse_agent_response(mock_response)

    assert any(
        "Agent Transfer: Transferred to Billing Agent" in c
        for c in trace_chunks
    )
    assert not session_ended


def test_parse_agent_response_custom_payload() -> None:
    mock_response = MagicMock()
    mock_output = MagicMock()
    mock_output.text = ""

    mock_msg = MagicMock()
    mock_msg.role = "model"
    mock_chunk = MagicMock()
    mock_chunk._pb.WhichOneof.return_value = "payload"
    mock_chunk.payload = {"key": "value"}
    mock_msg.chunks = [mock_chunk]

    mock_diag = MagicMock()
    mock_diag.messages = [mock_msg]
    mock_output.diagnostic_info = mock_diag
    mock_response.outputs = [mock_output]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    with patch(
        "cxas_scrapi.evals.simulation_evals.Sessions._expand_pb_struct",
        return_value={"key": "value"},
    ):
        _agent_text, trace_chunks, session_ended, _ = (
            simulator._parse_agent_response(mock_response)
        )

    assert any("Custom Payload:" in c for c in trace_chunks)
    assert not session_ended


def test_parse_agent_response_diagnostic() -> None:
    mock_response = MagicMock()
    mock_output = MagicMock()
    mock_output.text = ""

    mock_msg = MagicMock()
    mock_msg.role = "model"
    mock_chunk = MagicMock()
    mock_chunk._pb.WhichOneof.return_value = "text"
    mock_chunk.text = "Hello from diag"
    mock_msg.chunks = [mock_chunk]

    mock_diag = MagicMock()
    mock_diag.messages = [mock_msg]
    mock_output.diagnostic_info = mock_diag
    mock_response.outputs = [mock_output]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    (
        agent_text,
        trace_chunks,
        session_ended,
        _,
    ) = simulator._parse_agent_response(mock_response)

    assert agent_text == "Hello from diag"
    assert any("Agent Text (Diag): Hello from diag" in c for c in trace_chunks)
    assert not session_ended


def test_evaluate_expectations() -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch(
        "cxas_scrapi.evals.simulation_evals.GeminiGenerate"
    ) as mock_gemini_client_class:
        mock_gemini_client = mock_gemini_client_class.return_value
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    # Setup mock output for Gemini
    mock_output = MagicMock()

    mock_output.results = [
        ExpectationResult(
            expectation="Exp 1",
            status=ExpectationStatus.MET,
            justification="Just 1",
        )
    ]
    mock_gemini_client.generate.return_value = mock_output

    eval_conv = MagicMock()
    eval_conv.expectations = ["Exp 1"]

    simulator._evaluate_expectations(eval_conv, ["Trace"], "model", False)

    assert eval_conv.expectation_results == mock_output.results


def test_simulation_report_rendering() -> None:
    goals_df = pd.DataFrame([{"goal": "Goal 1", "status": "Met"}])
    expectations_df = pd.DataFrame([{"expectation": "Exp 1", "status": "Met"}])

    report = SimulationReport(goals_df, expectations_df)

    # Test __str__
    str_report = str(report)
    assert "Goal Progress" in str_report
    assert "Expectations" in str_report

    # Test _repr_html_
    html_report = report._repr_html_()
    assert "<h3>Goal Progress</h3>" in html_report
    assert "<h3>Expectations</h3>" in html_report


# Granular unit tests for refactored components


def test_llm_user_check_conversation_status_continue() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}],
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)
    assert conv._check_conversation_status() is True


def test_llm_user_check_conversation_status_max_turns() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}],
    }
    conv = LLMUserConversation(
        mock_genai_client, "model", test_case, max_turns=2
    )
    conv.current_turn = 2
    assert conv._check_conversation_status() is False


def test_llm_user_conversation_default_max_turns() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}],
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)
    assert conv.max_turns == 30


def test_llm_user_conversation_max_turns_from_test_case() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}],
        "max_turns": 15,
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)
    assert conv.max_turns == 15


def test_llm_user_conversation_max_turns_override() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}],
        "max_turns": 15,
    }
    conv = LLMUserConversation(
        mock_genai_client, "model", test_case, max_turns=5
    )
    assert conv.max_turns == 5


def test_simulate_conversation_default_max_turns() -> None:
    mock_sessions = MagicMock()
    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)
    simulator.sessions_client = mock_sessions

    test_case = {
        "name": "test_tc_default",
        "steps": [{"goal": "greet"}],
    }
    with patch.object(
        LLMUserConversation, "next_user_utterance", return_value=("", {})
    ):
        conv = simulator.simulate_conversation(
            test_case=test_case, console_logging=False
        )
    assert conv.max_turns == 30
    assert conv.genai_model == "gemini-3.5-flash-lite"


def test_simulate_conversation_default_models() -> None:
    mock_sessions = MagicMock()
    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)
    simulator.sessions_client = mock_sessions

    test_case = {
        "name": "test_tc_models",
        "steps": [{"goal": "greet"}],
    }
    with (
        patch.object(
            LLMUserConversation, "next_user_utterance", return_value=("", {})
        ),
        patch.object(simulator, "_evaluate_expectations") as mock_eval_exp,
    ):
        conv = simulator.simulate_conversation(
            test_case=test_case,
            sim_user_model=None,
            eval_model=None,
            console_logging=False,
        )
        assert conv.genai_model == "gemini-3.5-flash-lite"
        mock_eval_exp.assert_called_once()
        assert mock_eval_exp.call_args[0][2] == "gemini-3.5-flash-lite"


def test_simulate_conversation_uses_test_case_max_turns() -> None:
    mock_sessions = MagicMock()
    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)
    simulator.sessions_client = mock_sessions

    test_case = {
        "name": "test_tc_max_turns",
        "max_turns": 8,
        "steps": [{"goal": "greet"}],
    }
    with patch.object(
        LLMUserConversation, "next_user_utterance", return_value=("", {})
    ):
        conv = simulator.simulate_conversation(
            test_case=test_case, console_logging=False
        )
    assert conv.max_turns == 8


def test_simulate_conversation_uses_explicit_max_turns() -> None:
    mock_sessions = MagicMock()
    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)
    simulator.sessions_client = mock_sessions

    test_case = {
        "name": "test_tc_max_turns",
        "max_turns": 8,
        "steps": [{"goal": "greet"}],
    }
    with patch.object(
        LLMUserConversation, "next_user_utterance", return_value=("", {})
    ):
        conv = simulator.simulate_conversation(
            test_case=test_case, max_turns=12, console_logging=False
        )
    assert conv.max_turns == 12


def test_llm_user_get_active_step_index() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}, {"goal": "ask_hours"}],
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)
    # Initially first step is active (index 0)
    assert conv._get_active_step_index() == 0

    # Mark first step as completed
    conv.steps_progress[0].status = StepStatus.COMPLETED
    assert conv._get_active_step_index() == 1

    # Mark second step as completed
    conv.steps_progress[1].status = StepStatus.COMPLETED
    assert conv._get_active_step_index() is None


def test_llm_user_opening_event_step_replaces_initial_utterance() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [
            {
                "static_utterance": "event: order",
                "inject_variables": {"var1": "val1"},
            },
            {"goal": "ask_hours", "static_utterance": "What are the hours?"},
        ],
        "session_parameters": {"user_id": "123"},
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)

    utterance, variables = conv.next_user_utterance()
    assert utterance == "event: order"
    assert variables == {"user_id": "123", "var1": "val1"}
    assert conv.steps_progress[0].status == StepStatus.COMPLETED

    utterance, _ = conv.next_user_utterance("Agent greeting")
    assert utterance == "What are the hours?"
    mock_genai_client.generate.assert_not_called()


def test_llm_user_opening_event_step_strips_whitespace() -> None:
    test_case = {
        "steps": [{"static_utterance": "  event: order  "}],
        "session_parameters": {"user_id": "123"},
    }
    conv = LLMUserConversation(MagicMock(), "model", test_case)

    utterance, variables = conv.next_user_utterance()
    assert utterance == "event: order"
    assert variables == {"user_id": "123"}
    assert conv.steps_progress[0].status == StepStatus.COMPLETED


@pytest.mark.parametrize(
    "first_step",
    [
        {"goal": "greet", "static_utterance": "Hello"},
        {"goal": "Ask about an order."},
    ],
    ids=["static speech", "llm goal"],
)
def test_llm_user_speech_first_step_still_gets_initial_utterance(
    first_step: dict[str, typing.Any],
) -> None:
    test_case = {
        "steps": [first_step],
        "session_parameters": {"user_id": "123"},
    }
    conv = LLMUserConversation(MagicMock(), "model", test_case)

    utterance, variables = conv.next_user_utterance()
    assert utterance == "event: welcome"
    assert variables == {"user_id": "123"}


def test_llm_user_next_user_utterance_static_utterance_bypass() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [
            {
                "goal": "greet",
                "static_utterance": "Hello First Step",
                "inject_variables": {"var1": "val1"},
            },
            {"goal": "ask_hours", "static_utterance": "What are the hours?"},
        ],
        "session_parameters": {"user_id": "123"},
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)

    # 1. Turn 0: Returns initial utterance
    utterance, variables = conv.next_user_utterance()
    assert utterance == "event: welcome"
    assert variables == {"user_id": "123"}
    mock_genai_client.generate.assert_not_called()

    # 2. Turn 1: Bypasses LLM and returns first step's static utterance
    utterance, variables = conv.next_user_utterance("Agent response to welcome")
    assert utterance == "Hello First Step"
    assert variables == {"user_id": "123", "var1": "val1"}
    assert conv.steps_progress[0].status == StepStatus.COMPLETED
    assert conv.steps_progress[0].justification == (
        "Static utterance sent (bypassed LLM)."
    )
    mock_genai_client.generate.assert_not_called()

    # 3. Turn 2: Active step is now index 1 which is also static
    utterance, variables = conv.next_user_utterance(
        "Agent response to first step"
    )
    assert utterance == "What are the hours?"
    assert variables == {"user_id": "123"}
    assert conv.steps_progress[1].status == StepStatus.COMPLETED
    assert conv.steps_progress[1].justification == (
        "Static utterance sent (bypassed LLM)."
    )
    mock_genai_client.generate.assert_not_called()


def test_simulation_evals_retains_app_name() -> None:
    """`Common.__init__` assigns `self.app_name` unconditionally, so an
    assignment made before `super().__init__()` is silently replaced with
    `None`. That left every `self.app_name` consumer resolving conversation
    and trace resources under the name `"None/..."`."""
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    assert evals.app_name == app_name


def test_simulation_evals_add_agent_text() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    turn = Turn(tool_calls=[])
    evals._add_agent_text(turn, "Hello")
    assert turn.agent == "Hello"
    evals._add_agent_text(turn, "World")
    assert turn.agent == ["Hello", "World"]


def test_simulation_evals_match_tool_response() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    tc = ToolCall(action="my_tool", args={})
    turn = Turn(tool_calls=[tc])
    evals._match_tool_response(turn, "my_tool", {"res": "ok"})
    assert tc.output == {"res": "ok"}


def test_simulation_evals_get_turns_from_local_trace() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    trace = [
        "User: Hi",
        "Agent Text: Hello there",
        "Agent Transfer: Transferred to live_agent",
        'Custom Payload: {"key": "value"}',
    ]
    turns = evals._get_turns_from_local_trace(trace)
    assert len(turns) == 1
    assert turns[0].user == "Hi"
    assert "Hello there" in turns[0].agent
    assert turns[0].tool_calls[0].action == "transfer_to_agent"
    assert turns[0].tool_calls[0].args["agent"] == "live_agent"
    assert any("[Custom Payload]" in text for text in turns[0].agent)


def test_simulation_evals_process_platform_chunk_text() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    turn = Turn(tool_calls=[])
    evals._process_platform_chunk({"text": "Hello"}, turn)
    assert turn.agent == "Hello"


def test_simulation_evals_process_platform_chunk_tool_call() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    turn = Turn(tool_calls=[])
    chunk = {"tool_call": {"display_name": "my_tool", "args": {"a": 1}}}
    evals._process_platform_chunk(chunk, turn)
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].action == "my_tool"


def test_simulation_evals_process_platform_chunk_agent_transfer() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    turn = Turn(tool_calls=[])
    chunk = {"agent_transfer": {"display_name": "live_agent"}}
    evals._process_platform_chunk(chunk, turn)
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].action == "transfer_to_agent"
    assert turn.tool_calls[0].args["agent"] == "live_agent"


def test_simulation_evals_process_platform_chunk_payload() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    turn = Turn(tool_calls=[])
    chunk = {"payload": {"key": "value"}}
    evals._process_platform_chunk(chunk, turn)
    assert "[Custom Payload]" in turn.agent


def test_simulation_evals_parse_platform_messages() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    messages = [
        {"role": "user", "chunks": [{"text": "Hello"}]},
        {"role": "agent", "chunks": [{"text": "Hi! How can I help?"}]},
    ]
    turns = []
    evals._parse_platform_messages(messages, turns)
    assert len(turns) == 1
    assert turns[0].user == "Hello"
    assert turns[0].agent == "Hi! How can I help?"


def test_simulation_evals_get_turns_fallback() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)
    res = {
        "session_id": "sid",
        "detailed_trace": ["User: Hi", "Agent Text: Hello"],
    }
    with patch.object(
        evals, "_get_turns_from_platform", side_effect=Exception("Failed")
    ):
        turns = evals._get_turns(res)
        assert len(turns) == 1
        assert turns[0].user == "Hi"
        assert turns[0].agent == "Hello"


def test_simulation_evals_send_request_with_retry_success() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals.sessions_client = MagicMock()
    evals.sessions_client.run.side_effect = [
        Exception("Transient"),
        MagicMock(),
    ]

    with patch("time.sleep"):  # Avoid slowing down tests
        res = evals._send_request_with_retry("sid", "hi", {}, "text", False)

    assert evals.sessions_client.run.call_count == 2
    assert res is not None


def test_simulation_evals_send_request_with_retry_failure() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals.sessions_client = MagicMock()
    evals.sessions_client.run.side_effect = Exception("Permanent")
    evals.max_retries = 2

    with patch("time.sleep"), pytest.raises(Exception, match="Permanent"):
        evals._send_request_with_retry("sid", "hi", {}, "text", False)

    assert evals.sessions_client.run.call_count == 2


def test_llm_user_prepare_llm_prompt() -> None:
    mock_genai_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet", "success_criteria": "hi"}],
    }
    conv = LLMUserConversation(mock_genai_client, "model", test_case)
    prompt = conv._prepare_llm_prompt()

    assert "greet" in prompt
    assert "hi" in prompt
    assert "Conversation History" in prompt


def test_simulation_evals_prepare_simulation_jobs() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    test_cases = [{"name": "tc1"}, {"name": "tc2"}]
    jobs = evals._prepare_simulation_jobs(test_cases, runs=2)

    assert len(jobs) == 4
    assert jobs[0] == (test_cases[0], 0)
    assert jobs[1] == (test_cases[0], 1)
    assert jobs[2] == (test_cases[1], 0)


def test_simulation_evals_aggregate_simulation_results_parallel() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    jobs = [({"name": "tc1"}, 0), ({"name": "tc1"}, 1)]

    results = evals._aggregate_simulation_results(
        jobs,
        runs=2,
        parallel=2,
        sim_user_model="m_sim",
        eval_model="m_eval",
        modality="text",
        verbose=False,
    )

    assert len(results) == 2
    assert all(r["status"] == "ok" for r in results)
    assert evals._run_single_simulation_job.call_count == 2


def test_simulation_evals_aggregate_simulation_results_honors_high_parallel() -> (
    None
):
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    jobs = [({"name": "tc1"}, 0), ({"name": "tc1"}, 1)]

    with patch(
        "cxas_scrapi.evals.simulation_evals.ThreadPoolExecutor"
    ) as mock_pool:
        mock_executor = MagicMock()
        mock_pool.return_value.__enter__.return_value = mock_executor
        f1: typing.Any = MagicMock()
        f1.result.return_value = {"status": "ok"}
        f2: typing.Any = MagicMock()
        f2.result.return_value = {"status": "ok"}
        mock_executor.submit.side_effect = [f1, f2]
        with patch(
            "cxas_scrapi.evals.simulation_evals.as_completed",
            return_value=[f1, f2],
        ):
            results = evals._aggregate_simulation_results(
                jobs,
                runs=1,
                parallel=100,
                sim_user_model="m_sim",
                eval_model="m_eval",
                modality="audio",
                verbose=False,
            )

    mock_pool.assert_called_once_with(max_workers=100)
    assert len(results) == 2


@patch("cxas_scrapi.evals.simulation_evals.ConversationHistory")
def test_simulation_evals_get_turns_from_platform(
    mock_ch_class: typing.Any,
) -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    mock_ch = mock_ch_class.return_value
    mock_conv = MagicMock()
    # Mocking the dictionary conversion behavior
    mock_conv_dict = {
        "turns": [
            {"messages": [{"role": "user", "chunks": [{"text": "hello"}]}]}
        ]
    }
    # SimulationEvals uses type(conv_obj).to_dict(conv_obj)
    with patch("cxas_scrapi.evals.simulation_evals.type") as mock_type:
        mock_type.return_value.to_dict.return_value = mock_conv_dict
        mock_ch.get_conversation.return_value = mock_conv

        turns = evals._get_turns_from_platform("sid")

    assert len(turns) == 1
    assert turns[0].user == "hello"


class MockProto:
    def __init__(self, data: typing.Any) -> None:
        self.data = data

    @staticmethod
    def to_dict(obj: typing.Any) -> typing.Any:
        return obj.data


class TestSimToGolden(unittest.TestCase):
    def setUp(self) -> None:
        self.app_name = "projects/p/locations/l/apps/a"

        # Create instance without calling __init__ to avoid complex dependency
        # mocking
        self.sim_evals = MagicMock(spec=SimulationEvals)
        self.sim_evals.app_name = self.app_name
        self.sim_evals.creds = MagicMock()

        # Bind refactored methods to the mock instance so they can be called
        # internally
        methods_to_bind = [
            "export_results_to_golden",
            "_get_turns",
            "_get_turns_from_platform",
            "_get_turns_from_local_trace",
            "_parse_platform_messages",
            "_process_platform_chunk",
            "_handle_text_chunk",
            "_handle_tool_call_chunk",
            "_handle_tool_response_chunk",
            "_handle_agent_transfer_chunk",
            "_handle_payload_chunk",
            "_match_tool_response",
            "_add_agent_text",
            "_parse_trace_line",
        ]
        for method_name in methods_to_bind:
            method = getattr(SimulationEvals, method_name)
            setattr(
                self.sim_evals,
                method_name,
                method.__get__(self.sim_evals, SimulationEvals),
            )

    @patch("cxas_scrapi.evals.simulation_evals.ConversationHistory")
    def test_export_results_to_golden(self, mock_ch_class: typing.Any) -> None:
        mock_ch = mock_ch_class.return_value

        # Mock conversation data
        mock_conv_data = {
            "turns": [
                {
                    "messages": [
                        {"role": "user", "chunks": [{"text": "hello"}]},
                        {"role": "agent", "chunks": [{"text": "hi there"}]},
                    ]
                },
                {
                    "messages": [
                        {"role": "user", "chunks": [{"text": "how are you?"}]},
                        {
                            "role": "agent",
                            "chunks": [
                                {"text": "I am good,"},
                                {
                                    "tool_call": {
                                        "display_name": "get_weather",
                                        "args": {"city": "London"},
                                    }
                                },
                            ],
                        },
                    ]
                },
                {
                    "messages": [
                        {
                            "role": "get_weather",
                            "chunks": [
                                {
                                    "tool_response": {
                                        "display_name": "get_weather",
                                        "response": {"temp": 20},
                                    }
                                }
                            ],
                        },
                        {
                            "role": "agent",
                            "chunks": [{"text": "It is 20 degrees."}],
                        },
                    ]
                },
            ]
        }

        mock_ch.get_conversation.return_value = MockProto(mock_conv_data)

        results = [
            {
                "session_id": "session1",
                "name": "Test Conv",
                "expectation_details": [{"expectation": "Must say hi"}],
                "session_parameters": {"key": "val"},
            }
        ]

        # We need to mock Sessions._expand_pb_struct as it's called in the
        # method
        with patch(
            "cxas_scrapi.core.sessions.Sessions._expand_pb_struct",
            side_effect=lambda x: x,
        ):
            yaml_output = self.sim_evals.export_results_to_golden(results)

            # Basic checks on generated YAML
            assert "user: hello" in yaml_output
            assert "agent: hi there" in yaml_output
            assert "user: how are you?" in yaml_output
            assert "action: get_weather" in yaml_output
            assert "city: London" in yaml_output
            assert "output:" in yaml_output
            assert "temp: 20" in yaml_output
            assert "- It is 20 degrees." in yaml_output
            assert "Must say hi" in yaml_output
            assert "key: val" in yaml_output


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_accumulates_vars(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    # Multi-turn conversational flow with session vars on Turn 1 and Turn 2
    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {"disclaimer_accepted": True}),
        ("I want to order a hammer", {"product_brand": "DEWALT"}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Mock agent responses
    mock_response_1 = MagicMock()
    mock_response_1.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output_1 = MagicMock()
    mock_output_1.text = "Sure, what brand?"
    mock_response_1.outputs = [mock_output_1]

    mock_response_2 = MagicMock()
    mock_response_2.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output_2 = MagicMock()
    mock_output_2.text = "Hammer ordered."
    mock_response_2.outputs = [mock_output_2]

    captured_variables = []

    def mock_run_side_effect(
        *args: typing.Any, **kwargs: typing.Any
    ) -> typing.Any:
        vars_arg = kwargs.get("variables")
        captured_variables.append(
            dict(vars_arg) if vars_arg is not None else None
        )
        if len(captured_variables) == 1:
            return mock_response_1
        return mock_response_2

    mock_sessions.run.side_effect = mock_run_side_effect

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
    )

    # Verify that the variables accumulated sequentially across turns
    assert len(captured_variables) == 2
    # Turn 1: Should pass only Turn 1's variables
    assert captured_variables[0] == {"disclaimer_accepted": True}
    # Turn 2: Should pass accumulated variables with Turn 1 and 2
    assert captured_variables[1] == {
        "disclaimer_accepted": True,
        "product_brand": "DEWALT",
    }
    assert mock_sessions.run.call_count == 2


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_adds_final_agent_response_on_session_ended(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    # Setup direct single-turn call that ends session immediately
    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    # Mock agent response containing a clean end_session tool call
    mock_response = MagicMock()
    mock_output = MagicMock()
    mock_output.text = "Transferring to associate now."

    mock_tc = MagicMock()
    mock_tc.tool = "escalate_human"

    mock_tc_end = MagicMock()
    mock_tc_end.tool = "end_session"

    mock_output.tool_calls.tool_calls = [mock_tc, mock_tc_end]
    mock_response.outputs = [mock_output]
    mock_sessions.run.side_effect = [mock_response]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    with patch(
        "cxas_scrapi.core.sessions.Sessions._expand_pb_struct",
        return_value={},
    ):
        simulator.simulate_conversation(
            test_case=test_case,
            session_id="123",
            console_logging=False,
        )

    # Verify that final agent text is appended to transcript on session end
    mock_eval_conv._add_agent_response.assert_any_call(
        "Transferring to associate now."
    )
    # Verify that final agent response triggers evaluation
    mock_eval_conv._next_user_utterance.assert_called_once()


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
def test_simulation_evals_init_with_rate_limiter_and_deployment_id(
    mock_sessions: typing.Any,
) -> None:
    mock_rate_limiter = MagicMock()
    app_name = "projects/test/locations/us/apps/123-abc"
    deployment_id = "xyz"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            _ = SimulationEvals(
                app_name=app_name,
                deployment_id=deployment_id,
                rate_limiter=mock_rate_limiter,
            )

    mock_sessions.assert_called_once_with(
        app_name,
        deployment_id=deployment_id,
        rate_limiter=mock_rate_limiter,
        gemini_location="global",
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_simulate_conversation_use_tool_fakes(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    mock_response = MagicMock()
    mock_response.outputs = []
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {"steps": []}
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        use_tool_fakes=True,
    )

    mock_sessions.run.assert_called_once_with(
        session_id="123",
        event="welcome",
        variables={},
        modality="text",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=True,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_voice_config(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("Bonjour", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    mock_response_1 = MagicMock()
    mock_response_1.outputs = [MagicMock(text="Bonjour!")]
    mock_response_2 = MagicMock()
    mock_response_2.outputs = [MagicMock(text="Au revoir!")]
    mock_sessions.run.side_effect = [mock_response_1, mock_response_2]

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    # Custom voice_config passed via simulate_conversation
    custom_voice = {"language_code": "fr-FR", "voice_name": "fr-FR-Standard-G"}

    # Test 1: Passed as function argument
    simulator.simulate_conversation(
        test_case={"steps": []},
        session_id="123",
        console_logging=False,
        voice_config=custom_voice,
    )

    # Verify that Sessions.run was called with the custom voice_config
    mock_sessions.run.assert_any_call(
        session_id="123",
        event="welcome",
        variables={},
        modality="text",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
        voice_config=custom_voice,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
def test_simulation_evals_run_simulations_use_tool_fakes(
    mock_sessions: typing.Any,
) -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    test_cases = [{"name": "tc1"}]

    results = evals.run_simulations(
        test_cases=test_cases,
        runs=1,
        parallel=1,
        sim_user_model="gemini-3.1-flash-lite",
        eval_model="gemini-3.1-pro-preview",
        use_tool_fakes=True,
    )

    assert len(results) == 1
    evals._run_single_simulation_job.assert_called_once_with(
        test_cases[0],
        0,
        1,
        "gemini-3.1-flash-lite",
        "gemini-3.1-pro-preview",
        "text",
        False,
        1,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=True,
        skip_playback_wait=False,
        single_bidi_stream=False,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
def test_simulation_evals_run_simulations_use_tool_fakes_parallel(
    mock_sessions: typing.Any,
) -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    test_cases = [{"name": "tc1"}, {"name": "tc2"}]

    results = evals.run_simulations(
        test_cases=test_cases,
        runs=1,
        parallel=2,
        sim_user_model="gemini-3.1-flash-lite",
        eval_model="gemini-3.1-pro-preview",
        use_tool_fakes=True,
    )

    assert len(results) == 2
    assert evals._run_single_simulation_job.call_count == 2
    evals._run_single_simulation_job.assert_any_call(
        test_cases[0],
        0,
        1,
        "gemini-3.1-flash-lite",
        "gemini-3.1-pro-preview",
        "text",
        False,
        2,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=True,
        skip_playback_wait=False,
        single_bidi_stream=False,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
def test_simulation_evals_run_simulations_default_models(
    mock_sessions: typing.Any,
) -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    test_cases = [{"name": "tc1"}]

    results = evals.run_simulations(
        test_cases=test_cases,
        runs=1,
        parallel=1,
        sim_user_model=None,
        eval_model=None,
    )

    assert len(results) == 1
    evals._run_single_simulation_job.assert_called_once()
    call_args = evals._run_single_simulation_job.call_args[0]
    assert call_args[3] == "gemini-3.5-flash-lite"
    assert call_args[4] == "gemini-3.5-flash-lite"


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
def test_simulation_evals_run_simulations_capture_agent_audio(
    mock_sessions: typing.Any,
) -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    test_cases = [
        {
            "name": "tc1",
            "expectations": [
                {
                    "title": "Audio Audit",
                    "expectation": "Audio matches text",
                    "requires_audio_paths": True,
                }
            ],
        }
    ]

    results = evals.run_simulations(
        test_cases=test_cases,
        runs=1,
        parallel=1,
        sim_user_model="gemini-1.5-flash",
        eval_model="gemini-1.5-flash",
        modality="audio",
        capture_agent_audio=True,
    )

    assert len(results) == 1
    evals._run_single_simulation_job.assert_called_once_with(
        test_cases[0],
        0,
        1,
        "gemini-1.5-flash",
        "gemini-1.5-flash",
        "audio",
        False,
        1,
        capture_agent_audio=True,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
        skip_playback_wait=False,
        single_bidi_stream=False,
    )


def test_simulation_evals_with_audio_expectations() -> None:
    test_case = {
        "steps": [],
        "expectations": ["text expectation"],
        "audio_expectations": ["audio expectation"],
    }

    patch_path = "cxas_scrapi.evals.simulation_evals.GeminiGenerate"
    with patch(patch_path) as mock_genai:
        conv = LLMUserConversation(
            genai_client=mock_genai,
            genai_model="gemini-1.5-flash",
            test_case=test_case,
        )

    assert conv.expectations == ["text expectation"]
    assert conv.audio_expectations == [
        {"expectation": "audio expectation", "requires_audio_paths": True}
    ]


def test_simulation_evals_expectations_only_passing() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name, expectations_only=True)

    mock_conv = MagicMock()
    # 0/2 goals completed
    mock_conv.steps_progress = [
        MagicMock(status=StepStatus.IN_PROGRESS),
        MagicMock(status=StepStatus.IN_PROGRESS),
    ]
    # 2/2 expectations met
    mock_conv.expectation_results = [
        MagicMock(status=ExpectationStatus.MET),
        MagicMock(status=ExpectationStatus.MET),
    ]
    mock_conv.current_turn = 1
    mock_conv.get_transcript.return_value = "transcript"
    mock_conv.naturalness_result = None

    with patch.object(evals, "simulate_conversation", return_value=mock_conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test"},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )
        assert res["passed"] is True


def test_simulation_evals_expectations_only_failing() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name, expectations_only=True)

    mock_conv = MagicMock()
    # 2/2 goals completed
    mock_conv.steps_progress = [
        MagicMock(status=StepStatus.COMPLETED),
        MagicMock(status=StepStatus.COMPLETED),
    ]
    # 1/2 expectations met
    mock_conv.expectation_results = [
        MagicMock(status=ExpectationStatus.MET),
        MagicMock(status=ExpectationStatus.NOT_MET),
    ]
    mock_conv.current_turn = 1
    mock_conv.get_transcript.return_value = "transcript"
    mock_conv.naturalness_result = None

    with patch.object(evals, "simulate_conversation", return_value=mock_conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test"},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )
        assert res["passed"] is False


def test_simulation_evals_expectations_only_fallback() -> None:
    app_name = "projects/p/locations/l/apps/a"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name, expectations_only=True)

    mock_conv = MagicMock()
    # 2/2 goals completed
    mock_conv.steps_progress = [
        MagicMock(status=StepStatus.COMPLETED),
        MagicMock(status=StepStatus.COMPLETED),
    ]
    # 0 expectations
    mock_conv.expectation_results = []
    mock_conv.current_turn = 1
    mock_conv.get_transcript.return_value = "transcript"
    mock_conv.naturalness_result = None

    with patch.object(evals, "simulate_conversation", return_value=mock_conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test"},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )
        assert res["passed"] is True


def test_llm_user_conversation_custom_initial_utterance() -> None:
    mock_gemini_client = MagicMock()
    test_case = {
        "steps": [{"goal": "greet"}],
    }
    llm_conv = LLMUserConversation(
        genai_client=mock_gemini_client,
        genai_model="gemini-3.1-flash-lite",
        test_case=test_case,
        initial_utterance="Hello Agent",
    )
    got_user_utterance_0, _ = llm_conv.next_user_utterance("")
    assert got_user_utterance_0 == "Hello Agent"


def test_simulation_evals_run_simulations_progress_callback() -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            evals = SimulationEvals(app_name=app_name)

    evals._run_single_simulation_job = MagicMock(return_value={"status": "ok"})
    test_cases = [{"name": "tc1"}, {"name": "tc2"}]

    progress_calls = []

    def callback(current: typing.Any, total: typing.Any) -> None:
        progress_calls.append((current, total))

    evals.run_simulations(
        test_cases=test_cases,
        runs=2,
        parallel=1,
        progress_callback=callback,
    )

    assert len(progress_calls) == 4
    assert progress_calls == [(1, 4), (2, 4), (3, 4), (4, 4)]


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_escalation_transfer_handling(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    step = Step(goal="escalate to human", success_criteria="escalate to agent")
    step_prog = StepProgress(step=step, status=StepStatus.NOT_STARTED)
    mock_eval_conv.steps_progress = [step_prog]
    mock_eval_conv.expectations = []

    mock_response = MagicMock()

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    with patch.object(
        simulator,
        "_parse_agent_response",
        return_value=("Transferring you.", [], True, []),
    ):
        mock_sessions.run.return_value = mock_response

        test_case = {"steps": [step.model_dump()]}
        simulator.simulate_conversation(
            test_case=test_case,
            session_id="123",
            console_logging=False,
        )

    assert step_prog.status == StepStatus.COMPLETED
    assert (
        "Agent ended session via escalation/transfer" in step_prog.justification
    )


def test_simulation_evals_default_vertex_location() -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.GeminiGenerate"
        ) as mock_gemini,
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        simulator = SimulationEvals(app_name=app_name)
    assert simulator.vertex_location == "global"
    mock_gemini.assert_called_once_with(
        project_id="test",
        location="global",
        credentials=simulator.creds,
    )


def test_simulation_evals_custom_vertex_location() -> None:
    app_name = "projects/test/locations/us/apps/123-abc"
    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.GeminiGenerate"
        ) as mock_gemini,
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        simulator = SimulationEvals(
            app_name=app_name, vertex_location="us-central1"
        )
    assert simulator.vertex_location == "us-central1"
    mock_gemini.assert_called_once_with(
        project_id="test",
        location="us-central1",
        credentials=simulator.creds,
    )


def _naturalness_evals(**kwargs: typing.Any) -> SimulationEvals:
    app_name = "projects/p/locations/l/apps/a"
    with (
        patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"),
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        return SimulationEvals(app_name=app_name, **kwargs)


def _passing_conv(naturalness_result: typing.Any = None) -> MagicMock:
    conv = MagicMock()
    conv.steps_progress = [MagicMock(status=StepStatus.COMPLETED)]
    conv.expectation_results = []
    conv.current_turn = 1
    conv.get_transcript.return_value = "transcript"
    conv.naturalness_result = naturalness_result
    return conv


def test_simulation_naturalness_absent_leaves_results_unchanged() -> None:
    """Backward compatibility: no config means no naturalness keys."""
    evals = _naturalness_evals()
    conv = _passing_conv(naturalness_result=None)

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test"},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is True
    assert "naturalness" not in res
    assert "naturalness_label" not in res
    assert "naturalness_details" not in res


def test_simulation_naturalness_adds_result_keys() -> None:
    evals = _naturalness_evals()
    result = NaturalnessResult(
        overall_score=4.1,
        overall_label=NaturalnessLabel.HUMAN_LIKE,
        turn_count=2,
    )
    conv = _passing_conv(naturalness_result=result)

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test", "naturalness_metric": True},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["naturalness"] == "4.1/5"
    assert res["naturalness_label"] == "Human-like"
    assert res["naturalness_details"]["overall_score"] == 4.1
    # Informational only: the simulation still passes.
    assert res["passed"] is True


def test_simulation_naturalness_threshold_can_fail_a_run() -> None:
    evals = _naturalness_evals()
    result = NaturalnessResult(
        overall_score=2.0,
        overall_label=NaturalnessLabel.BOT_LIKE,
        pass_threshold=3.5,
        passed=False,
    )
    conv = _passing_conv(naturalness_result=result)

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test"},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is False


def test_simulation_naturalness_run_level_override_is_persisted() -> None:
    """run_simulations must stash the override for monkeypatched runners."""
    evals = _naturalness_evals()
    assert evals.naturalness is None

    with patch.object(
        evals, "_run_single_simulation_job", return_value={"passed": True}
    ):
        evals.run_simulations(
            [{"name": "test"}], runs=1, parallel=1, naturalness=True
        )

    assert evals.naturalness is True


def test_simulation_naturalness_run_level_false_force_disables() -> None:
    """`False` must survive as `False`, not be treated as "unset".

    This is the hill-climbing switch: iterate on correctness with grading
    off, even for test cases that declare the metric, then turn it back on.
    """
    evals = _naturalness_evals()

    with patch.object(
        evals, "_run_single_simulation_job", return_value={"passed": True}
    ):
        evals.run_simulations(
            [{"name": "test"}], runs=1, parallel=1, naturalness=False
        )

    assert evals.naturalness is False
    # A test case that declared the metric is still switched off by it.
    assert (
        parse_naturalness_config(
            {"naturalness_metric": {"pass_threshold": 3.5}}, evals.naturalness
        )
        is None
    )


def test_simulate_conversation_skips_naturalness_when_unconfigured() -> None:
    evals = _naturalness_evals()
    conv = MagicMock()
    conv.naturalness_result = None

    with patch(
        "cxas_scrapi.evals.simulation_evals.evaluate_naturalness"
    ) as mock_eval:
        evals._evaluate_naturalness(conv, ["User: hi"], "model", False, None)

    mock_eval.assert_not_called()
    assert conv.naturalness_result is None


def test_simulation_naturalness_latency_failure_fails_a_run() -> None:
    """A hard failure sinks the run even without a pass_threshold."""
    evals = _naturalness_evals()
    result = NaturalnessResult(
        overall_score=4.6,
        overall_label=NaturalnessLabel.HUMAN_LIKE,
        passed=False,
        failure_reasons=["perceived latency reached 5.2s on turn 2"],
    )
    conv = _passing_conv(naturalness_result=result)

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc={"name": "test"},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="audio",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is False
    assert res["naturalness_details"]["failure_reasons"]


def test_evaluate_naturalness_auto_enables_audio_in_audio_modality() -> None:
    """Audio modality is the case the metric exists for, so listen by default."""
    evals = _naturalness_evals()
    conv = MagicMock()

    with (
        patch.object(
            evals, "_conversation_latency", return_value=({0: 900.0}, None)
        ),
        patch.object(
            evals, "_resolve_agent_audio", return_value={0: "gs://b/a.wav"}
        ) as mock_audio,
        patch(
            "cxas_scrapi.evals.simulation_evals.evaluate_naturalness"
        ) as mock_eval,
    ):
        evals._evaluate_naturalness(
            conv,
            ["User: hi"],
            "model",
            False,
            NaturalnessConfig(),
            session_id="sess-1",
            modality="audio",
        )

    mock_audio.assert_called_once()
    kwargs = mock_eval.call_args.kwargs
    assert kwargs["config"].use_audio is True
    assert kwargs["audio_paths"] == {0: "gs://b/a.wav"}
    assert kwargs["latency_ms_by_turn"] == {0: 900.0}


def test_evaluate_naturalness_text_modality_skips_audio_lookup() -> None:
    evals = _naturalness_evals()
    conv = MagicMock()

    with (
        patch.object(evals, "_conversation_latency", return_value=({}, None)),
        patch.object(evals, "_resolve_agent_audio") as mock_audio,
        patch(
            "cxas_scrapi.evals.simulation_evals.evaluate_naturalness"
        ) as mock_eval,
    ):
        evals._evaluate_naturalness(
            conv,
            ["User: hi"],
            "model",
            False,
            NaturalnessConfig(),
            session_id="sess-1",
            modality="text",
        )

    mock_audio.assert_not_called()
    assert mock_eval.call_args.kwargs["audio_paths"] is None


def test_conversation_latency_reads_perceived_latency_per_turn() -> None:
    evals = _naturalness_evals()
    normalized = {
        "start_time": "2024-01-01T00:00:00Z",
        "turn_metrics": [
            {"turn": 0, "perceived_latency_ms": 1200},
            {"turn": 1, "perceived_latency_ms": None},
            {"turn": 2, "perceived_latency_ms": 4100.5},
        ],
    }

    with (
        patch("cxas_scrapi.evals.simulation_evals.ConversationHistory"),
        patch(
            "cxas_scrapi.evals.simulation_evals.trace_report.normalize",
            return_value=normalized,
        ),
    ):
        latencies, start_time = evals._conversation_latency("sess-1")

    # The turn with no measurement is omitted rather than defaulted.
    assert latencies == {0: 1200.0, 2: 4100.5}
    assert start_time == "2024-01-01T00:00:00Z"


def test_conversation_latency_tolerates_an_unreachable_trace() -> None:
    """Latency is a nice-to-have; a failed fetch must not break the run."""
    evals = _naturalness_evals()

    with patch(
        "cxas_scrapi.evals.simulation_evals.ConversationHistory",
        side_effect=RuntimeError("no trace"),
    ):
        latencies, start_time = evals._conversation_latency("sess-1")

    assert latencies == {}
    assert start_time is None


def test_resolve_agent_audio_maps_one_based_recordings_to_turns() -> None:
    """agent-turn-N.wav is turn N-1, so the map has to be shifted."""
    evals = _naturalness_evals()
    conv = MagicMock()

    with patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces:
        mock_traces.return_value.get_agent_audio_uris.return_value = {
            1: "gs://b/agent-turn-1.wav",
            2: "gs://b/agent-turn-2.wav",
        }
        paths = evals._resolve_agent_audio(
            conv, "sess-1", None, NaturalnessConfig()
        )

    assert paths == {
        0: "gs://b/agent-turn-1.wav",
        1: "gs://b/agent-turn-2.wav",
    }


def test_resolve_agent_audio_falls_back_to_local_capture() -> None:
    evals = _naturalness_evals()
    conv = MagicMock()
    conv.agent_audio_paths = {0: "/tmp/turn0.wav"}

    with patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces:
        mock_traces.return_value.get_agent_audio_uris.return_value = {}
        paths = evals._resolve_agent_audio(
            conv, "sess-1", None, NaturalnessConfig()
        )

    assert paths == {0: "/tmp/turn0.wav"}


def test_resolve_agent_audio_respects_source_none() -> None:
    evals = _naturalness_evals()
    conv = MagicMock()
    conv.agent_audio_paths = {0: "/tmp/turn0.wav"}

    with patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces:
        paths = evals._resolve_agent_audio(
            conv, "sess-1", None, NaturalnessConfig(audio_source="none")
        )

    mock_traces.assert_not_called()
    assert paths == {}


def test_naturalness_report_shows_latency_and_failure() -> None:
    conv = LLMUserConversation(
        genai_client=MagicMock(),
        genai_model="fake",
        test_case={"name": "t", "steps": []},
    )
    conv.naturalness_result = NaturalnessResult(
        overall_score=4.5,
        overall_label=NaturalnessLabel.HUMAN_LIKE,
        turns=[
            TurnNaturalness(
                turn_index=0,
                score=2.5,
                factors=[
                    NaturalnessFactor(
                        quality="perceivedLatency", score=1, value="5.2s"
                    )
                ],
            )
        ],
        latency_ms_by_turn={0: 5200.0},
        failure_reasons=["perceived latency reached 5.2s on turn 0"],
    )

    report = conv.generate_report()

    assert report.naturalness_df is not None
    assert report.naturalness_df.loc[0, "latency_s"] == 5.2
    assert report.naturalness_df.loc[0, "perceivedLatency"] == 1
    assert "FAILED" in report.naturalness_headline
    assert "5.2s" in report.naturalness_headline


def test_conversation_latency_polls_until_the_trace_is_published() -> None:
    """The platform publishes a conversation some time after the call ends."""
    evals = _naturalness_evals()
    normalized = {
        "start_time": None,
        "turn_metrics": [{"turn": 0, "perceived_latency_ms": 900}],
    }
    history = MagicMock()
    history.get_conversation.side_effect = [
        RuntimeError("404 not found"),
        RuntimeError("404 not found"),
        "conversation",
    ]

    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.ConversationHistory",
            return_value=history,
        ),
        patch(
            "cxas_scrapi.evals.simulation_evals.trace_report.normalize",
            return_value=normalized,
        ),
        patch("cxas_scrapi.evals.simulation_evals.time.sleep") as mock_sleep,
    ):
        latencies, _ = evals._conversation_latency("sess-1", timeout_s=120.0)

    assert latencies == {0: 900.0}
    assert history.get_conversation.call_count == 3
    # A steady poll, so the trace is picked up as soon as it lands.
    assert [c.args[0] for c in mock_sleep.call_args_list] == [5.0, 5.0]


def test_conversation_latency_gives_up_within_its_budget() -> None:
    evals = _naturalness_evals()
    history = MagicMock()
    history.get_conversation.side_effect = RuntimeError("404 not found")

    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.ConversationHistory",
            return_value=history,
        ),
        patch("cxas_scrapi.evals.simulation_evals.time.sleep") as mock_sleep,
    ):
        latencies, start_time = evals._conversation_latency(
            "sess-1", timeout_s=0.0
        )

    assert latencies == {}
    assert start_time is None
    # A zero budget must not sleep at all.
    mock_sleep.assert_not_called()


def test_conversation_latency_fetches_over_rest() -> None:
    """A conversation with audio exceeds gRPC's 4 MB response limit."""
    evals = _naturalness_evals()

    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.ConversationHistory"
        ) as mock_history,
        patch(
            "cxas_scrapi.evals.simulation_evals.trace_report.normalize",
            return_value={"turn_metrics": []},
        ),
    ):
        evals._conversation_latency("sess-1")

    assert mock_history.call_args.kwargs["transport"] == "rest"


def test_simulation_evals_declared_expectations_ungraded_fails_closed() -> None:
    """A run whose judge returned 0 verdicts for declared expectations must fail closed."""
    evals = _naturalness_evals(expectations_only=True)
    conv = _passing_conv(naturalness_result=None)
    conv.expectations = ["agent must confirm transfer"]
    conv.expectation_results = []

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc={
                "name": "test",
                "expectations": ["agent must confirm transfer"],
            },
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["expectations"] == "0/0"
    assert res["passed"] is False


def test_simulation_evals_infra_retries_reruns_inconclusive_and_fails_closed() -> (
    None
):
    """infra_retries re-runs only inconclusive runs and fails closed on exhausted ones."""
    evals = _naturalness_evals(expectations_only=True)
    test_cases = [
        {"name": "dead", "expectations": ["e1"]},
        {"name": "ungraded", "expectations": ["e1", "e2"]},
        {"name": "real_fail", "expectations": ["e1", "e2"]},
        {"name": "no_exp"},
    ]

    initial_rows = [
        {
            "name": "dead",
            "run": 1,
            "passed": False,
            "error": "Timeout waiting for agent response via WebSocket",
        },
        {
            "name": "ungraded",
            "run": 1,
            "passed": True,
            "expectations": "0/0",
        },
        {
            "name": "real_fail",
            "run": 1,
            "passed": False,
            "expectations": "1/2",
        },
        {
            "name": "no_exp",
            "run": 1,
            "passed": True,
            "expectations": "0/0",
        },
    ]
    retry_rows = [
        {
            "name": "dead",
            "run": 1,
            "passed": True,
            "expectations": "1/1",
        },
        {
            "name": "ungraded",
            "run": 1,
            "passed": True,
            "expectations": "0/0",
        },
    ]

    with patch.object(
        evals,
        "_aggregate_simulation_results",
        side_effect=[initial_rows, retry_rows],
    ) as mock_agg:
        results = evals.run_simulations(
            test_cases=test_cases,
            runs=1,
            parallel=2,
            infra_retries=1,
            retry_cooldown=0,
        )

    assert mock_agg.call_count == 2
    retried_names = [tc["name"] for tc, _ in mock_agg.call_args_list[1].args[0]]
    assert retried_names == ["dead", "ungraded"]

    by_name = {r["name"]: r for r in results}
    assert by_name["dead"]["passed"] is True
    assert by_name["dead"]["infra_retries"] == 1
    assert "session died" in by_name["dead"]["retried_because"]
    assert by_name["ungraded"]["passed"] is False
    assert by_name["ungraded"]["infra_retries"] == 1
    assert (
        by_name["ungraded"]["retried_because"] == "judge returned no verdicts"
    )
    assert "infra_retries" not in by_name["real_fail"]
    assert by_name["no_exp"]["passed"] is True
    assert "infra_retries" not in by_name["no_exp"]


# ---------------------------------------------------------------------------
# Goal completion reconciliation regression tests
# ---------------------------------------------------------------------------


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_reconciles_ready_for_completion_on_session_end(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    """Positive test: uncompleted goal primed as ready for completion reconciles on session end."""
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    step = Step(
        goal="Track package delivery",
        success_criteria="Agent provides delivery status and tracking info",
    )
    step_prog = StepProgress(
        step=step,
        status=StepStatus.IN_PROGRESS,
        justification=(
            "User has reported the outcome. The step's criteria are met "
            "and it is now ready for completion."
        ),
    )
    mock_eval_conv.steps_progress = [step_prog]
    mock_eval_conv.expectations = []
    mock_eval_conv.expectation_results = []
    mock_eval_conv.naturalness_result = None
    mock_eval_conv.current_turn = 2

    mock_response = MagicMock()

    app_name = "projects/test/locations/us/apps/123-abc"
    with (
        patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"),
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        simulator = SimulationEvals(app_name=app_name)

    with patch.object(
        simulator,
        "_parse_agent_response",
        return_value=(
            "Your package has been delivered. Thank you!",
            [],
            True,
            [],
        ),
    ):
        mock_sessions.run.return_value = mock_response

        tc = {"name": "track_package", "steps": [step.model_dump()]}
        conv = simulator.simulate_conversation(
            test_case=tc,
            session_id="session-reconcile-end",
            console_logging=False,
        )

    # Reconciled to COMPLETED on session end
    assert step_prog.status == StepStatus.COMPLETED
    assert "ready for completion" in step_prog.justification.lower()

    # Overall simulation job must evaluate to PASS
    with patch.object(simulator, "simulate_conversation", return_value=conv):
        res = simulator._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is True
    assert res["goals"] == "1/1"


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_unmet_criteria_remains_in_progress_on_session_end(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    """Negative test: goal without completion readiness remains IN_PROGRESS on session end."""
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    step = Step(
        goal="Cancel subscription",
        success_criteria="Agent confirms cancellation and provides code",
    )
    step_prog = StepProgress(
        step=step,
        status=StepStatus.IN_PROGRESS,
        justification="Agent refused cancellation; user is persisting.",
    )
    mock_eval_conv.steps_progress = [step_prog]
    mock_eval_conv.expectations = []
    mock_eval_conv.expectation_results = []
    mock_eval_conv.naturalness_result = None
    mock_eval_conv.current_turn = 1

    mock_response = MagicMock()

    app_name = "projects/test/locations/us/apps/123-abc"
    with (
        patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"),
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        simulator = SimulationEvals(app_name=app_name)

    with patch.object(
        simulator,
        "_parse_agent_response",
        return_value=("Call disconnected unexpectedly.", [], True, []),
    ):
        mock_sessions.run.return_value = mock_response

        tc = {"name": "unmet_cancel", "steps": [step.model_dump()]}
        conv = simulator.simulate_conversation(
            test_case=tc,
            session_id="session-unmet-end",
            console_logging=False,
        )

    # Must remain IN_PROGRESS because criteria were not met and readiness not reported
    assert step_prog.status == StepStatus.IN_PROGRESS

    # Overall simulation job must evaluate to FAIL
    with patch.object(simulator, "simulate_conversation", return_value=conv):
        res = simulator._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is False
    assert res["goals"] == "0/1"


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_escalation_parity_on_session_end(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    """Parity test: escalation/transfer criteria reconciliation remains 100% intact."""
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    step = Step(
        goal="Speak with representative",
        success_criteria="Transfer to human agent confirmed",
    )
    step_prog = StepProgress(step=step, status=StepStatus.IN_PROGRESS)
    mock_eval_conv.steps_progress = [step_prog]
    mock_eval_conv.expectations = []
    mock_eval_conv.expectation_results = []
    mock_eval_conv.naturalness_result = None
    mock_eval_conv.current_turn = 2

    mock_response = MagicMock()

    app_name = "projects/test/locations/us/apps/123-abc"
    with (
        patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"),
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        simulator = SimulationEvals(app_name=app_name)

    with patch.object(
        simulator,
        "_parse_agent_response",
        return_value=("Transferring you to a specialist now.", [], True, []),
    ):
        mock_sessions.run.return_value = mock_response

        tc = {"name": "escalate_parity", "steps": [step.model_dump()]}
        conv = simulator.simulate_conversation(
            test_case=tc,
            session_id="session-escalate-parity",
            console_logging=False,
        )

    assert step_prog.status == StepStatus.COMPLETED
    assert (
        "Agent ended session via escalation/transfer" in step_prog.justification
    )

    with patch.object(simulator, "simulate_conversation", return_value=conv):
        res = simulator._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is True
    assert res["goals"] == "1/1"


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulation_evals_reconciles_ready_for_completion_on_loop_exit(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    """Loop exit test: step primed ready for completion reconciles when conversation completes."""
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value

    # Next utterance returns empty string, gracefully completing conversation loop
    mock_eval_conv.next_user_utterance.return_value = ("", {})
    step = Step(
        goal="Inquire store hours",
        success_criteria="Store operating hours provided",
    )
    step_prog = StepProgress(
        step=step,
        status=StepStatus.IN_PROGRESS,
        justification=(
            "User has reported the outcome. The step's criteria are met "
            "and it is now ready for completion."
        ),
    )
    mock_eval_conv.steps_progress = [step_prog]
    mock_eval_conv.expectations = []
    mock_eval_conv.expectation_results = []
    mock_eval_conv.naturalness_result = None
    mock_eval_conv.current_turn = 2

    mock_response = MagicMock()

    app_name = "projects/test/locations/us/apps/123-abc"
    with (
        patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"),
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        simulator = SimulationEvals(app_name=app_name)

    with patch.object(
        simulator,
        "_parse_agent_response",
        return_value=("We are open 9am to 9pm daily.", [], False, []),
    ):
        mock_sessions.run.return_value = mock_response

        tc = {"name": "store_hours", "steps": [step.model_dump()]}
        conv = simulator.simulate_conversation(
            test_case=tc,
            session_id="session-loop-exit",
            console_logging=False,
        )

    assert step_prog.status == StepStatus.COMPLETED
    assert "ready for completion" in step_prog.justification.lower()

    with patch.object(simulator, "simulate_conversation", return_value=conv):
        res = simulator._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is True
    assert res["goals"] == "1/1"


def test_reconcile_completed_steps_helper_unit() -> None:
    """Unit test for SimulationEvals._reconcile_completed_steps state transitions."""
    reconcile = getattr(SimulationEvals, "_reconcile_completed_steps", None)
    if reconcile is None:
        pytest.skip(
            "SimulationEvals._reconcile_completed_steps not present on this branch"
        )

    step_completed = Step(goal="G1", success_criteria="C1")
    prog_completed = StepProgress(
        step=step_completed,
        status=StepStatus.COMPLETED,
        justification="Already completed.",
    )

    step_ready = Step(goal="G2", success_criteria="C2")
    prog_ready = StepProgress(
        step=step_ready,
        status=StepStatus.IN_PROGRESS,
        justification="Criteria met and it is now ready for completion.",
    )

    step_unmet = Step(goal="G3", success_criteria="C3")
    prog_unmet = StepProgress(
        step=step_unmet,
        status=StepStatus.IN_PROGRESS,
        justification="User is trying again.",
    )

    step_escalate = Step(goal="G4", success_criteria="escalate to supervisor")
    prog_escalate = StepProgress(
        step=step_escalate,
        status=StepStatus.IN_PROGRESS,
        justification="Waiting for transfer.",
    )

    conv = MagicMock()
    conv.steps_progress = [
        prog_completed,
        prog_ready,
        prog_unmet,
        prog_escalate,
    ]

    reconcile(conv, session_ended=True)

    # 1. Already completed remains COMPLETED and untouched
    assert prog_completed.status == StepStatus.COMPLETED
    assert prog_completed.justification == "Already completed."

    # 2. Ready for completion reconciled to COMPLETED
    assert prog_ready.status == StepStatus.COMPLETED
    assert (
        "(Reconciled to completed on session end)." in prog_ready.justification
    )

    # 3. Unmet remains IN_PROGRESS
    assert prog_unmet.status == StepStatus.IN_PROGRESS
    assert prog_unmet.justification == "User is trying again."

    # 4. Escalation criteria reconciled to COMPLETED on session end
    assert prog_escalate.status == StepStatus.COMPLETED
    assert (
        "Agent ended session via escalation/transfer"
        in prog_escalate.justification
    )


def test_reconcile_completed_steps_skips_when_harness_error_present() -> None:
    """Unit test verifying harness_error prevents false goal completion reconciliation."""
    reconcile = getattr(SimulationEvals, "_reconcile_completed_steps", None)
    if reconcile is None:
        pytest.skip(
            "SimulationEvals._reconcile_completed_steps not present on this branch"
        )

    step_ready = Step(goal="G1", success_criteria="C1")
    prog_ready = StepProgress(
        step=step_ready,
        status=StepStatus.IN_PROGRESS,
        justification="Criteria met and it is now ready for completion.",
    )
    conv = MagicMock()
    conv.harness_error = {
        "turn": 2,
        "error_type": "EmptyGeneration",
        "message": "simulated-user model returned no output",
        "elapsed_s": 3.0,
    }
    conv.steps_progress = [prog_ready]

    reconcile(conv, session_ended=True)

    assert prog_ready.status == StepStatus.IN_PROGRESS
    assert "(Reconciled" not in prog_ready.justification


def test_inconclusive_reason_detects_lost_audio_turn() -> None:
    row = {
        "name": "case_lost_turn",
        "session_id": "sess-lost-turn-1",
        "transcript": (
            "User: event\n"
            "Agent: Welcome! How can I help you today?\n"
            "User: I need to check my appointment window.\n"
            "Agent: Could you confirm your phone number?\n"
            "User: It is 555-0199."
        ),
    }

    def fake_lookup(r: dict[str, typing.Any]) -> dict[str, typing.Any]:
        assert r["session_id"] == "sess-lost-turn-1"
        return {
            "turnCount": 2,
            "inputTypes": ["INPUT_TYPE_EVENT", "INPUT_TYPE_AUDIO"],
            "turns": [{"messages": []}, {"messages": []}],
        }

    reason = SimulationEvals._inconclusive_reason(
        row=row,
        declared_by_name={"case_lost_turn": 1},
        lookup=fake_lookup,
    )
    assert reason == "caller's last turn never reached CES"


def test_inconclusive_reason_ignores_answered_or_agent_ended_turn() -> None:
    row = {
        "name": "case_answered",
        "session_id": "sess-answered-1",
        "transcript": (
            "User: Thanks for the update.\nAgent: You are all set. Goodbye!"
        ),
    }

    reason = SimulationEvals._inconclusive_reason(
        row=row,
        declared_by_name={"case_answered": 1},
        lookup=lambda _r: {
            "turnCount": 1,
            "inputTypes": ["INPUT_TYPE_AUDIO"],
            "turns": [{"messages": []}],
        },
    )
    assert reason is None


def test_simulation_evals_infra_retries_default_and_half_parallel() -> None:
    """By default, run_simulations retries up to 2 times at max(1, parallel // 2) concurrency."""
    evals = _naturalness_evals(expectations_only=True)
    test_cases = [{"name": f"c{i}"} for i in range(4)]
    err_rows = [
        {"name": f"c{i}", "run": 1, "passed": False, "error": "transient error"}
        for i in range(4)
    ]
    ok_rows = [
        {"name": f"c{i}", "run": 1, "passed": True, "expectations": "0/0"}
        for i in range(4)
    ]

    with patch.object(
        evals,
        "_aggregate_simulation_results",
        side_effect=[err_rows, err_rows, ok_rows],
    ) as mock_agg:
        results = evals.run_simulations(
            test_cases=test_cases,
            runs=1,
            parallel=6,
            retry_cooldown=0,
        )

    assert mock_agg.call_count == 3
    # Initial wave uses parallel=6; retry waves default to max(1, 6 // 2) == 3
    assert mock_agg.call_args_list[0].args[2] == 6
    assert mock_agg.call_args_list[1].args[2] == 3
    assert mock_agg.call_args_list[2].args[2] == 3
    assert all(r["passed"] is True and r["infra_retries"] == 2 for r in results)


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulate_conversation_with_background_noise_config(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value
    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I need help", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello, how can I help?"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {
        "name": "noise_test",
        "steps": [],
        "config": {
            "background_noise": {
                "preset": "call_center",
                "snr": 12.0,
            }
        },
    }
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
    )

    mock_sessions.run.assert_any_call(
        session_id="123",
        event="welcome",
        variables={},
        modality="text",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file="call_center",
        burst_noise_files=None,
        use_tool_fakes=False,
        bg_noise_snr=12.0,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulate_conversation_with_background_noise_opt_out(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value
    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I need help", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello!"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {
        "name": "noise_opt_out",
        "steps": [],
        "config": {
            "background_noise": False,
        },
    }
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        background_noise_file="traffic",
        bg_noise_snr=10.0,
    )

    mock_sessions.run.assert_any_call(
        session_id="123",
        event="welcome",
        variables={},
        modality="text",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file=None,
        burst_noise_files=None,
        use_tool_fakes=False,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulate_conversation_single_bidi_stream_with_noise_config(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value
    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("I want coffee", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    mock_interactive_session = MagicMock()
    mock_sessions.create_interactive_session.return_value = (
        mock_interactive_session
    )

    mock_response = MagicMock()
    mock_output = MagicMock()
    mock_chunk = MagicMock()
    mock_chunk.text = "Sure, one coffee!"
    mock_output.diagnostic_info.messages = [MagicMock(chunks=[mock_chunk])]
    mock_response.outputs = [mock_output]
    mock_interactive_session.send_turn.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    test_case = {
        "name": "cafe_noise",
        "steps": [],
        "config": {
            "background_noise": {
                "preset": "cafe",
                "snr": 8.0,
            }
        },
    }
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
        modality="audio",
        single_bidi_stream=True,
    )

    mock_sessions.create_interactive_session.assert_called_once_with(
        session_id="123",
        capture_agent_audio=False,
        background_noise_file="cafe",
        use_tool_fakes=False,
        skip_playback_wait=False,
        voice_config=None,
        bg_noise_snr=8.0,
    )


@patch("cxas_scrapi.evals.simulation_evals.Sessions")
@patch("cxas_scrapi.evals.simulation_evals.LLMUserConversation")
def test_simulate_conversation_with_background_noise_level(
    mock_llm_conv_class: typing.Any, mock_sessions_class: typing.Any
) -> None:
    mock_sessions = mock_sessions_class.return_value
    mock_eval_conv = mock_llm_conv_class.return_value
    mock_eval_conv.next_user_utterance.side_effect = [
        ("event: welcome", {}),
        ("", {}),
    ]
    mock_eval_conv.steps_progress = []

    mock_response = MagicMock()
    mock_response.session.name = (
        "projects/test/locations/us/apps/123-abc/sessions/123"
    )
    mock_output = MagicMock()
    mock_output.text = "Hello!"
    mock_response.outputs = [mock_output]
    mock_sessions.run.return_value = mock_response

    app_name = "projects/test/locations/us/apps/123-abc"
    with patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate"):  # noqa: SIM117
        with patch("cxas_scrapi.core.apps.AgentServiceClient"):
            simulator = SimulationEvals(app_name=app_name)

    # Test shorthand "cafe:HIGH"
    test_case = {
        "name": "level_test",
        "steps": [],
        "config": {
            "background_noise": "cafe:HIGH",
        },
    }
    simulator.simulate_conversation(
        test_case=test_case,
        session_id="123",
        console_logging=False,
    )

    mock_sessions.run.assert_any_call(
        session_id="123",
        event="welcome",
        variables={},
        modality="text",
        turn_num=0,
        capture_agent_audio=False,
        background_noise_file="cafe",
        burst_noise_files=None,
        use_tool_fakes=False,
        bg_noise_snr=5.0,
    )


def test_voice_config_for_deterministic_and_locale_aware() -> None:
    from cxas_scrapi.evals.simulation_evals import (  # noqa: PLC0415
        _scenario_locale,
        _voice_locale,
    )

    assert _voice_locale("en-US-Journey-D") == "en-US"
    assert _voice_locale("es-US-Chirp3-HD-Aoede") == "es-US"
    assert _scenario_locale(None) == "en-US"
    assert _scenario_locale({"locale": "es-US"}) == "es-US"
    assert _scenario_locale({"user_lang": "S"}) == "es-US"
    assert _scenario_locale({"user_lang": "ES"}) == "es-US"
    assert _scenario_locale({"user_lang": "E"}) == "en-US"

    evals = _naturalness_evals(
        sim_user_voices=[
            "en-US-Journey-D",
            "en-US-Journey-F",
            "es-US-Journey-D",
            "es-US-Journey-F",
        ]
    )
    en_tc = {
        "name": "check_appointment_en",
        "session_parameters": {"user_lang": "E"},
    }
    es_tc = {
        "name": "check_appointment_es",
        "session_parameters": {"user_lang": "S"},
    }
    explicit_tc = {
        "name": "custom_voice_case",
        "voice_config": {
            "voice_name": "en-GB-Neural2-A",
            "language_code": "en-GB",
        },
    }

    vc_en_1 = evals._voice_config_for(en_tc)
    vc_en_2 = evals._voice_config_for(en_tc)
    assert vc_en_1 == vc_en_2
    assert vc_en_1 is not None
    assert vc_en_1["language_code"] == "en-US"
    assert vc_en_1["voice_name"].startswith("en-US-")

    vc_es = evals._voice_config_for(es_tc)
    assert vc_es is not None
    assert vc_es["language_code"] == "es-US"
    assert vc_es["voice_name"].startswith("es-US-")

    vc_explicit = evals._voice_config_for(explicit_tc)
    assert vc_explicit == {
        "voice_name": "en-GB-Neural2-A",
        "language_code": "en-GB",
    }


def test_voice_config_for_adds_run_level_tts_model() -> None:
    evals = _naturalness_evals(
        sim_user_voices=["en-US-Standard-A"], sim_user_tts_model=""
    )

    assert evals._voice_config_for({"name": "order_status"}) == {
        "voice_name": "en-US-Standard-A",
        "language_code": "en-US",
        "model_name": "",
    }

    own_model = {
        "name": "custom_model_case",
        "voice_config": {
            "voice_name": "Aoede",
            "model_name": "gemini-3.8-flash-lite-tts",
        },
    }
    assert evals._voice_config_for(own_model) == own_model["voice_config"]

    own_voice = {
        "name": "custom_voice_case",
        "voice_config": {"voice_name": "en-GB-Standard-A"},
    }
    assert evals._voice_config_for(own_voice) == {
        "voice_name": "en-GB-Standard-A",
        "model_name": "",
    }


def test_voice_config_for_tts_model_without_voice_pool() -> None:
    evals = _naturalness_evals(sim_user_tts_model="gemini-3.8-flash-lite-tts")

    assert evals._voice_config_for({"name": "case"}) == {
        "model_name": "gemini-3.8-flash-lite-tts"
    }


def test_voice_config_for_partial_existing_voice_config() -> None:
    evals = _naturalness_evals(
        sim_user_voices=["es-US-Standard-A"], sim_user_tts_model="  "
    )
    partial = {
        "name": "partial",
        "voice_config": {"language_code": "es-US"},
    }
    assert evals._voice_config_for(partial) == {
        "voice_name": "es-US-Standard-A",
        "language_code": "es-US",
        "model_name": "",
    }


def test_voice_config_for_without_tts_model_is_unchanged() -> None:
    evals = _naturalness_evals(sim_user_voices=["en-US-Journey-D"])

    assert evals._voice_config_for({"name": "case"}) == {
        "voice_name": "en-US-Journey-D",
        "language_code": "en-US",
    }
    assert _naturalness_evals()._voice_config_for({"name": "case"}) is None


def test_run_single_simulation_job_forwards_merged_voice_config() -> None:
    evals = _naturalness_evals(sim_user_tts_model="")
    conv = _passing_conv(naturalness_result=None)
    tc = {
        "name": "own_voice_no_model",
        "steps": [{"goal": "Check order"}],
        "voice_config": {"voice_name": "en-US-Standard-A"},
    }

    with patch.object(
        evals, "simulate_conversation", return_value=conv
    ) as mock_sim:
        evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="sim-m",
            eval_model="eval-m",
            modality="audio",
            verbose=False,
            parallel=1,
        )

    passed_tc = mock_sim.call_args.kwargs["test_case"]
    assert passed_tc["voice_config"] == {
        "voice_name": "en-US-Standard-A",
        "model_name": "",
    }


def test_run_simulations_sets_sim_user_tts_model() -> None:
    evals = _naturalness_evals()

    with patch.object(evals, "_aggregate_simulation_results", return_value=[]):
        evals.run_simulations(
            test_cases=[], runs=1, parallel=1, sim_user_tts_model="  "
        )

    assert evals.sim_user_tts_model == ""


def test_run_simulations_plain_cloud_tts_needs_a_voice() -> None:
    evals = _naturalness_evals(sim_user_tts_model="")

    with (
        patch.object(evals, "_aggregate_simulation_results") as mock_agg,
        pytest.raises(ValueError, match="Missing for: no_voice"),
    ):
        evals.run_simulations(
            test_cases=[
                {"name": "no_voice"},
                {
                    "name": "own_voice",
                    "voice_config": {"voice_name": "en-US-Standard-A"},
                },
            ],
            runs=1,
            parallel=1,
            modality="audio",
        )
    mock_agg.assert_not_called()


def test_run_simulations_plain_cloud_tts_allows_text_or_pinned_model() -> None:
    evals = _naturalness_evals(sim_user_tts_model="")

    with patch.object(
        evals, "_aggregate_simulation_results", return_value=[]
    ) as mock_agg:
        evals.run_simulations(
            test_cases=[{"name": "text_only_case"}],
            runs=1,
            parallel=1,
            modality="text",
        )
        evals.run_simulations(
            test_cases=[
                {
                    "name": "pinned_model_case",
                    "voice_config": {"model_name": "gemini-3.8-flash-lite-tts"},
                }
            ],
            runs=1,
            parallel=1,
            modality="audio",
        )

    assert mock_agg.call_count == 2


def test_voice_spec_helpers_parse_locales_gemini_and_scripts() -> None:
    from cxas_scrapi.evals.simulation_evals import (  # noqa: PLC0415
        _is_gemini_voice,
        _parse_voice_spec,
        _voice_language_prefix,
        _voice_locale,
    )

    assert _parse_voice_spec("fr-CA:Aoede") == ("fr-CA", "Aoede")
    assert _parse_voice_spec(" en-US : Puck ") == ("en-US", "Puck")
    assert _parse_voice_spec("Aoede") == ("", "Aoede")
    assert _parse_voice_spec("en-US-Chirp3-HD-Aoede") == (
        "",
        "en-US-Chirp3-HD-Aoede",
    )

    assert _is_gemini_voice("Aoede") is True
    assert _is_gemini_voice("Puck") is True
    assert _is_gemini_voice("") is False
    assert _is_gemini_voice("en-US-Chirp3-HD-Aoede") is False

    assert _voice_locale("fr-CA:Aoede") == "fr-CA"
    assert _voice_locale("fr-ca:Aoede") == "fr-CA"
    assert _voice_locale("en-US:Puck") == "en-US"
    assert _voice_locale("Aoede") == ""
    assert _voice_locale("cmn-Hans-CN-Wavenet-A") == "cmn-CN"
    assert _voice_locale("cmn-Hans-CN:Charon") == "cmn-CN"
    assert _voice_locale("es-419-Standard-A") == "es-419"
    assert _voice_locale("en-US:") == ""

    assert _voice_language_prefix("fr-CA:Aoede") == "fr"
    assert _voice_language_prefix("cmn-Hans-CN-Wavenet-A") == "cmn"
    assert _voice_language_prefix("Aoede") == ""


def test_scenario_locale_precedence_and_normalization() -> None:
    from cxas_scrapi.evals.simulation_evals import (  # noqa: PLC0415
        _scenario_locale,
    )

    assert (
        _scenario_locale(
            {
                "locale": "de-DE",
                "language_code": "fr-FR",
                "language": "es-MX",
                "user_lang": "ES",
            },
            {"language_code": "it-IT"},
        )
        == "de-DE"
    )
    assert (
        _scenario_locale(
            {"locale": "   ", "language_code": "fr-fr", "user_lang": "ES"},
            {"language_code": "it-IT"},
        )
        == "fr-FR"
    )
    assert (
        _scenario_locale(
            {"language": "es-MX", "user_lang": "ES"},
            {"language_code": "de-de"},
        )
        == "de-DE"
    )
    assert _scenario_locale({"language": "fr-ca"}) == "fr-CA"
    assert _scenario_locale({"locale": "es-419"}) == "es-419"
    assert _scenario_locale({}, {"language_code": "cmn-Hans-CN"}) == "cmn-CN"
    assert _scenario_locale({"locale": "es", "user_lang": "S"}) == "es-US"
    assert (
        _scenario_locale({"language_code": "es", "user_lang": "ES"}) == "es-US"
    )
    assert _scenario_locale({"locale": "es"}) == "en-US"
    assert _scenario_locale({"language_code": "en"}) == "en-US"
    assert _scenario_locale({"locale": "foo-bar-baz"}) == "en-US"


def test_voice_config_for_gemini_specs_and_bare_language_matching() -> None:
    evals = _naturalness_evals(
        sim_user_voices=["en-US:Aoede", "fr-CA:Puck"],
        sim_user_tts_model="gemini-3.8-flash-lite-tts",
    )

    assert evals._voice_config_for(
        {"name": "en_case", "session_parameters": {"language": "en"}}
    ) == {
        "voice_name": "Aoede",
        "language_code": "en-US",
        "model_name": "gemini-3.8-flash-lite-tts",
    }
    assert evals._voice_config_for(
        {"name": "fr_case", "session_parameters": {"language": "fr"}}
    ) == {
        "voice_name": "Puck",
        "language_code": "fr-CA",
        "model_name": "gemini-3.8-flash-lite-tts",
    }
    assert evals._voice_config_for(
        {
            "name": "explicit_en_partial",
            "session_parameters": {"language": "fr"},
            "voice_config": {"language_code": "en-US"},
        }
    ) == {
        "voice_name": "Aoede",
        "language_code": "en-US",
        "model_name": "gemini-3.8-flash-lite-tts",
    }

    bare_evals = _naturalness_evals(
        sim_user_voices=["en-US-Chirp3-HD-Charon", "Puck"],
        sim_user_tts_model="gemini-3.8-flash-lite-tts",
    )
    assert bare_evals._voice_config_for({"name": "us_exact"}) == {
        "voice_name": "en-US-Chirp3-HD-Charon",
        "language_code": "en-US",
    }
    assert bare_evals._voice_config_for(
        {"name": "fr_fallback", "session_parameters": {"locale": "fr-CA"}}
    ) == {
        "voice_name": "Puck",
        "language_code": "fr-CA",
        "model_name": "gemini-3.8-flash-lite-tts",
    }
    assert bare_evals._voice_config_for(
        {"name": "bare_fr_fallback", "session_parameters": {"language": "fr"}}
    ) == {
        "voice_name": "Puck",
        "language_code": "en-US",
        "model_name": "gemini-3.8-flash-lite-tts",
    }

    en_only = _naturalness_evals(sim_user_voices=["en-US-Chirp3-HD-Charon"])
    assert (
        en_only._voice_config_for(
            {
                "name": "bare_fr_no_match",
                "session_parameters": {"language": "fr"},
            }
        )
        is None
    )


def test_voice_config_for_script_subtag_and_non_default_locale_fallback() -> (
    None
):
    cmn_evals = _naturalness_evals(
        sim_user_voices=["cmn-Hans-CN-Wavenet-A"],
        sim_user_tts_model="gemini-3.8-flash-lite-tts",
    )
    assert cmn_evals._voice_config_for(
        {"name": "cmn_case", "language_code": "cmn-Hans-CN"}
    ) == {
        "voice_name": "cmn-Hans-CN-Wavenet-A",
        "language_code": "cmn-CN",
    }

    en_only_evals = _naturalness_evals(
        sim_user_voices=["en-US-Chirp3-HD-Aoede"]
    )
    assert en_only_evals._voice_config_for(
        {"name": "de_case", "language_code": "de-DE"}
    ) == {"language_code": "de-DE"}

    en_only_with_model = _naturalness_evals(
        sim_user_voices=["en-US-Chirp3-HD-Aoede"],
        sim_user_tts_model="gemini-3.8-flash-lite-tts",
    )
    assert en_only_with_model._voice_config_for(
        {"name": "de_case_model", "language_code": "de-DE"}
    ) == {
        "language_code": "de-DE",
        "model_name": "gemini-3.8-flash-lite-tts",
    }


def test_voice_config_for_masks_conflicting_raw_session_locale() -> None:
    evals = _naturalness_evals()

    assert evals._voice_config_for(
        {
            "name": "bare_es_user_lang",
            "session_parameters": {"locale": "es", "user_lang": "S"},
        }
    ) == {"language_code": "es-US"}
    assert evals._voice_config_for(
        {"name": "bare_es", "session_parameters": {"locale": "es"}}
    ) == {"language_code": "en-US"}
    assert evals._voice_config_for(
        {"name": "empty_locale", "session_parameters": {"locale": ""}}
    ) == {"language_code": "en-US"}
    assert evals._voice_config_for(
        {
            "name": "bogus_locale",
            "session_parameters": {"locale": "foo-bar-baz"},
        }
    ) == {"language_code": "en-US"}
    assert (
        evals._voice_config_for(
            {"name": "default_lower", "session_parameters": {"locale": "en-us"}}
        )
        is None
    )


def test_voice_config_for_tts_model_gating_and_non_default_backfill() -> None:
    gemini_model_evals = _naturalness_evals(
        sim_user_tts_model="gemini-3.8-flash-lite-tts"
    )
    assert gemini_model_evals._voice_config_for(
        {
            "name": "existing_cloud",
            "voice_config": {"voice_name": "en-US-Chirp3-HD-Aoede"},
        }
    ) == {"voice_name": "en-US-Chirp3-HD-Aoede"}
    assert gemini_model_evals._voice_config_for(
        {
            "name": "existing_gemini",
            "voice_config": {"voice_name": "Aoede"},
        }
    ) == {
        "voice_name": "Aoede",
        "model_name": "gemini-3.8-flash-lite-tts",
    }
    assert gemini_model_evals._voice_config_for(
        {
            "name": "partial_vc_de",
            "language_code": "de-DE",
            "voice_config": {"voice_name": "Fenrir", "prompt": "speak fast"},
        }
    ) == {
        "voice_name": "Fenrir",
        "prompt": "speak fast",
        "language_code": "de-DE",
        "model_name": "gemini-3.8-flash-lite-tts",
    }
    assert gemini_model_evals._voice_config_for(
        {
            "name": "partial_vc_bad_locale",
            "session_parameters": {"locale": "es"},
            "voice_config": {"voice_name": "Fenrir"},
        }
    ) == {
        "voice_name": "Fenrir",
        "language_code": "en-US",
        "model_name": "gemini-3.8-flash-lite-tts",
    }


def test_run_single_simulation_job_omits_empty_sim_user_voice() -> None:
    evals = _naturalness_evals(sim_user_voices=["en-US-Chirp3-HD-Aoede"])
    conv = _passing_conv(naturalness_result=None)
    tc = {
        "name": "de_audio_case",
        "language_code": "de-DE",
        "steps": [{"goal": "Greet agent"}],
    }

    with patch.object(
        evals, "simulate_conversation", return_value=conv
    ) as mock_sim:
        result = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="sim-m",
            eval_model="eval-m",
            modality="audio",
            verbose=False,
            parallel=1,
        )

    assert mock_sim.call_args.kwargs["test_case"]["voice_config"] == {
        "language_code": "de-DE"
    }
    assert "sim_user_voice" not in result


def test_inconclusive_reason_detects_zero_caller_turns_and_retries() -> None:
    from cxas_scrapi.evals.simulation_evals import (  # noqa: PLC0415
        actual_caller_turns,
        expected_caller_turns,
    )

    tc = {"name": "audio_case", "steps": [{"goal": "Ask about order"}]}
    assert expected_caller_turns(tc) == 1

    zero_turn_row = {
        "name": "audio_case",
        "run": 1,
        "passed": False,
        "turns": 0,
        "transcript": "User: event: welcome\nAgent: Hello, how can I help?",
    }
    assert actual_caller_turns(zero_turn_row) == 0

    reason = SimulationEvals._inconclusive_reason(
        row=zero_turn_row,
        declared_by_name={"audio_case": 1},
        expected_turns_by_name={"audio_case": 1},
    )
    assert reason == "caller turns never reached agent (0 turns)"

    evals = _naturalness_evals(expectations_only=True)
    ok_row = {
        "name": "audio_case",
        "run": 1,
        "passed": True,
        "turns": 2,
        "expectations": "1/1",
        "transcript": "User: event: welcome\nAgent: Hi\nUser: Where is my order?",
    }
    with patch.object(
        evals,
        "_aggregate_simulation_results",
        side_effect=[[zero_turn_row], [ok_row]],
    ) as mock_agg:
        results = evals.run_simulations(
            test_cases=[tc],
            runs=1,
            parallel=2,
            infra_retries=1,
            retry_cooldown=0,
        )
    assert mock_agg.call_count == 2
    assert results[0]["passed"] is True
    assert (
        results[0]["retried_because"]
        == "caller turns never reached agent (0 turns)"
    )


def test_event_only_scenario_is_not_inconclusive() -> None:
    from cxas_scrapi.evals.simulation_evals import (  # noqa: PLC0415
        actual_caller_turns,
        expected_caller_turns,
    )

    tc = {
        "name": "event_case",
        "steps": [{"static_utterance": "event: order"}],
    }
    assert expected_caller_turns(tc) == 0
    mixed = {
        "steps": [
            {"static_utterance": "  event: order  "},
            {"goal": "Ask about order"},
        ]
    }
    assert expected_caller_turns(mixed) == 1

    row = {
        "name": "event_case",
        "run": 1,
        "passed": True,
        "expectations": "1/1",
        "transcript": "User: event: order\nAgent: Thanks for calling.",
    }
    assert actual_caller_turns(row) == 0
    assert (
        SimulationEvals._inconclusive_reason(
            row=row,
            declared_by_name={"event_case": 1},
            expected_turns_by_name={"event_case": expected_caller_turns(tc)},
        )
        is None
    )

    evals = _naturalness_evals(expectations_only=True)
    with patch.object(
        evals, "_aggregate_simulation_results", return_value=[dict(row)]
    ) as mock_agg:
        results = evals.run_simulations(
            test_cases=[tc],
            runs=1,
            parallel=1,
            infra_retries=1,
            retry_cooldown=0,
        )
    assert mock_agg.call_count == 1
    assert results[0]["passed"] is True


def test_simulation_evals_requires_local_execution_tool_expectations() -> None:
    req, reason = SimulationEvals.requires_local_execution(
        {
            "name": "case_with_tool_exp",
            "tool_expectations": [
                {"type": "tool_called", "tool": "lookup_account"}
            ],
        }
    )
    assert req is True
    assert "tool_expectations" in reason


def test_simulation_evals_declared_expectations_counts_tool_expectations() -> (
    None
):
    tc = {
        "expectations": ["agent confirms action"],
        "tool_expectations": [
            {"type": "tool_called", "tool": "lookup_account"},
            {"type": "terminal_tool", "tool": "end_session"},
        ],
    }
    assert SimulationEvals._declared_expectations_count(tc) == 3


def test_simulation_evals_with_tool_expectations_met_and_folded() -> None:
    evals = _naturalness_evals(expectations_only=False)
    conv = _passing_conv(naturalness_result=None)
    conv.expectation_results = [
        ExpectationResult(
            expectation="Agent is helpful",
            status=ExpectationStatus.MET,
            justification="Helpful.",
        )
    ]
    conv._detailed_trace = [
        "Tool Call: lookup_account with args {'account_id': '101'}\n"
        "Tool Response: lookup_account with result {'status': 'active'}\n"
        "Tool Call (Output): end_session with args {}"
    ]
    tc = {
        "name": "sim_test",
        "steps": [{"goal": "Goal 1", "success_criteria": "Done"}],
        "expectations": ["Agent is helpful"],
        "tool_expectations": [
            {"type": "tool_called", "tool": "lookup_account"},
            {"type": "last_tool", "tool": "end_session"},
        ],
    }

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is True
    assert res["judge_passed"] is True
    assert res["expectations"] == "4/4"
    tool_details = [
        d
        for d in res["expectation_details"]
        if d["expectation"].startswith("[tool] ")
    ]
    assert len(tool_details) == 3


def test_simulation_evals_with_tool_expectations_failed_fails_run() -> None:
    evals = _naturalness_evals(expectations_only=False)
    conv = _passing_conv(naturalness_result=None)
    conv.expectation_results = [
        ExpectationResult(
            expectation="Agent is helpful",
            status=ExpectationStatus.MET,
            justification="Helpful.",
        )
    ]
    conv._detailed_trace = [
        "Tool Call: cancel_order with args {'order_id': '999'}\n"
        "Tool Call (Output): end_session with args {}"
    ]
    tc = {
        "name": "sim_test",
        "steps": [{"goal": "Goal 1", "success_criteria": "Done"}],
        "expectations": ["Agent is helpful"],
        "tool_expectations": [
            {"type": "tool_not_called", "tool": "cancel_order"},
        ],
    }

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is False
    assert res["judge_passed"] is True
    assert res["expectations"] == "2/3"


def test_simulation_evals_error_path_counts_tool_expectations_in_totals() -> (
    None
):
    evals = _naturalness_evals(expectations_only=False)
    tc = {
        "name": "sim_test",
        "steps": [{"goal": "Goal 1", "success_criteria": "Done"}],
        "expectations": ["Agent is helpful"],
        "tool_expectations": [
            {"type": "tool_called", "tool": "lookup_account"},
            {"type": "tool_called", "tool": "create_order"},
        ],
    }

    with patch.object(
        evals,
        "simulate_conversation",
        side_effect=RuntimeError("connection died"),
    ):
        res = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is False
    assert "error" in res
    assert res["goals"] == "0/1"
    assert res["expectations"] == "0/3"


def test_simulation_evals_tool_expectations_without_llm_expectations_passes() -> (
    None
):
    evals = _naturalness_evals(expectations_only=False)
    conv = _passing_conv(naturalness_result=None)
    conv.expectation_results = []
    conv._detailed_trace = [
        "Tool Call: lookup_account with args {'account_id': '101'}\n"
        "Tool Response: lookup_account with result {'status': 'active'}\n"
        "Tool Call (Output): end_session with args {}"
    ]
    tc = {
        "name": "sim_test_no_llm_pass",
        "steps": [{"goal": "Goal 1", "success_criteria": "Done"}],
        "expectations": [],
        "tool_expectations": [
            {"type": "tool_called", "tool": "lookup_account"},
        ],
    }

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is True
    assert res["judge_passed"] is True
    assert res["expectations"] == "2/2"


def test_simulation_evals_tool_expectations_without_llm_expectations_preserves_judge_passed_on_tool_failure() -> (
    None
):
    evals = _naturalness_evals(expectations_only=False)
    conv = _passing_conv(naturalness_result=None)
    conv.expectation_results = []
    conv._detailed_trace = [
        "Tool Call: lookup_account with args {'account_id': '101'}\n"
        "Tool Response: lookup_account with result {'status': 'active'}\n"
        "Tool Call (Output): end_session with args {}"
    ]
    tc = {
        "name": "sim_test_no_llm_tool_fail",
        "steps": [{"goal": "Goal 1", "success_criteria": "Done"}],
        "expectations": [],
        "tool_expectations": [
            {"type": "tool_called", "tool": "uncalled_tool"},
        ],
    }

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["passed"] is False
    assert res["judge_passed"] is True
    assert res["expectations"] == "1/2"


def test_inconclusive_reason_ignores_skipped_tool_expectations_without_llm_expectations() -> (
    None
):
    evals = _naturalness_evals(expectations_only=False)
    conv = _passing_conv(naturalness_result=None)
    conv.expectation_results = []
    conv._detailed_trace = None
    tc = {
        "name": "sim_test_skipped_tool_checks",
        "steps": [{"goal": "Goal 1", "success_criteria": "Done"}],
        "expectations": [],
        "tool_expectations": [
            {"type": "tool_called", "tool": "lookup_account"},
        ],
    }

    with patch.object(evals, "simulate_conversation", return_value=conv):
        res = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )

    assert res["expectations"] == "0/0"
    declared = {
        tc["name"]: SimulationEvals._declared_expectations_count(
            tc, include_tool_expectations=False
        )
    }
    assert SimulationEvals._inconclusive_reason(res, declared) is None


def test_normalize_modality_handles_enums_and_case() -> None:
    assert _normalize_modality(Modality.AUDIO) == "audio"
    assert _normalize_modality("  AUDIO ") == "audio"
    assert _normalize_modality(None) == "text"
    assert _normalize_modality("  ", default="audio") == "audio"
    assert _normalize_modality("", default=None) == ""
    assert _normalize_modality("   ", default=None) == ""
    assert _normalize_modality(None, default=None) == ""
    assert SimulationEvals.requires_local_execution(
        {"modality": Modality.AUDIO}
    )[0]
    assert SimulationEvals.requires_local_execution({"modality": "AUDIO"})[0]

    evals = _naturalness_evals(expectations_only=False)
    with pytest.raises(ValueError, match="needs a Cloud TTS voice"):
        evals.run_simulations(
            test_cases=[{"name": "enum_case", "steps": []}],
            modality=Modality.AUDIO,
            sim_user_tts_model="",
        )

    local_calls: list[dict[str, object]] = []
    orig_run = SimulationEvals.run_simulations

    def fake_run(
        self: SimulationEvals, *args: object, **kwargs: object
    ) -> list[dict[str, object]]:
        if kwargs.get("run_on_platform") is False:
            local_calls.append(dict(kwargs))
            return []
        return orig_run(self, *args, **kwargs)  # type: ignore[arg-type]

    with (
        patch.object(evals, "run_simulations_on_platform") as mock_plat,
        patch.object(SimulationEvals, "run_simulations", autospec=True) as spy,
    ):
        spy.side_effect = fake_run
        evals.run_simulations(
            test_cases=[
                {"name": "null_mod", "modality": None, "steps": []},
                {"name": "blank_mod", "modality": "  ", "steps": []},
                {"name": "explicit_text", "modality": "text", "steps": []},
            ],
            modality="AUDIO",
            run_on_platform=True,
            sim_user_voices=["en-US-Standard-A"],
        )
    assert [tc["name"] for tc in mock_plat.call_args[0][0]] == ["explicit_text"]
    assert len(local_calls) == 1
    assert [tc["name"] for tc in local_calls[0]["test_cases"]] == [  # type: ignore[index]
        "null_mod",
        "blank_mod",
    ]


def test_llm_user_conversation_preserves_step_inject_variables() -> None:
    tc = {
        "session_parameters": {"channel": "voice"},
        "steps": [
            {
                "goal": "greet",
                "inject_variables": {"locale": "en-US"},
            },
            {
                "goal": "static_step",
                "static_utterance": "event:PING",
                "inject_variables": None,
            },
        ],
    }
    mock_client = MagicMock()
    mock_client.generate.return_value = LLMUserConversation.Output(
        next_user_utterance="Hello",
        step_progresses=[
            StepProgress(step=Step(goal="greet"), status=StepStatus.COMPLETED),
            StepProgress(
                step=Step(goal="static_step", static_utterance="event:PING"),
                status=StepStatus.NOT_STARTED,
            ),
        ],
    )
    conv = LLMUserConversation(mock_client, "model", tc)
    assert conv.steps_progress[0].step.inject_variables == {"locale": "en-US"}
    assert conv.steps_progress[1].step.inject_variables == {}

    # _prepare_llm_prompt handles inject_variables=None without ValidationError.
    assert "greet" in conv._prepare_llm_prompt()

    # Post-LLM restore preserves non-empty dict and keeps {} for None.
    conv.current_turn = 1
    utterance, _ = conv._next_user_utterance()
    assert utterance == "Hello"
    assert conv.steps_progress[0].step.inject_variables == {"locale": "en-US"}
    assert conv.steps_progress[1].step.inject_variables == {}

    # Static utterance step with inject_variables=None merges cleanly.
    static_utt, merged = conv._next_user_utterance()
    assert static_utt == "event:PING"
    assert merged == {"channel": "voice"}


def test_actual_caller_turns_handles_events_trace_chunks_and_booleans() -> None:
    transcript = (
        "User: event: welcome\n"
        "Agent: How can I help you today?\n"
        "User: event: user_inactive\n"
        "Agent: Are you still there?\n"
        "User: event: user_inactive\n"
        "Agent: Goodbye."
    )
    assert actual_caller_turns({"transcript": transcript}) == 2

    trace_row = {
        "detailed_trace": [
            "User: event: welcome\nAgent Text: Hi\nUser: event: user_inactive"
        ]
    }
    assert actual_caller_turns(trace_row) == 1

    # Welcome events at idx > 0 are excluded regardless of casing/spacing.
    welcome_only_row = {
        "transcript": (
            "User: event: welcome\n"
            "Agent: Hi\n"
            "User: EVENT:WELCOME\n"
            "Agent: Still here\n"
            "User: event:  welcome"
        )
    }
    assert actual_caller_turns(welcome_only_row) == 0

    # Bare "event" is only excluded as a legacy Turn-0 marker, not spoken turns.
    bare_spoken_row = {
        "transcript": ("User: event\nAgent: Event or reminder?\nUser: Event")
    }
    assert actual_caller_turns(bare_spoken_row) == 1

    # Boolean turns values must not be treated as integer turn counts.
    assert actual_caller_turns({"turns": True}) == 0


def test_goal_driven_user_inactive_runs_are_not_retried() -> None:
    tc = {
        "name": "silence_case",
        "steps": [
            {
                "goal": "Stay silent until the agent closes the call",
                "response_guide": "Emit event: user_inactive on each prompt",
            }
        ],
    }
    assert expected_caller_turns(tc) == 1

    passing_row = {
        "name": "silence_case",
        "run": 1,
        "passed": True,
        "goals": "1/1",
        "expectations": "1/1",
        "transcript": (
            "User: event: welcome\n"
            "Agent: How can I help?\n"
            "User: event: user_inactive\n"
            "Agent: Goodbye."
        ),
    }
    failing_row = {**passing_row, "passed": False, "expectations": "0/1"}

    evals = _naturalness_evals(expectations_only=True)
    for row, expected_pass in ((passing_row, True), (failing_row, False)):
        assert (
            SimulationEvals._inconclusive_reason(
                row=row,
                declared_by_name={"silence_case": 1},
                expected_turns_by_name={"silence_case": 1},
            )
            is None
        )
        with patch.object(
            evals, "_aggregate_simulation_results", return_value=[dict(row)]
        ) as mock_agg:
            results = evals.run_simulations(
                test_cases=[tc],
                runs=1,
                parallel=1,
                infra_retries=1,
                retry_cooldown=0,
            )
        assert mock_agg.call_count == 1
        assert results[0]["passed"] is expected_pass


def test_turn_zero_end_session_text_run_not_inconclusive() -> None:
    tc = {
        "name": "outage_case",
        "steps": [
            {
                "goal": "Hear outage notice",
                "success_criteria": "Caller is transferred or call ends.",
            }
        ],
        "expectations": ["Agent announces temporary outage"],
    }
    evals = _naturalness_evals(expectations_only=True)
    with (
        patch.object(
            evals, "_send_request_with_retry", return_value=MagicMock()
        ),
        patch.object(
            evals,
            "_parse_agent_response",
            return_value=(
                "We are currently closed.",
                ["Agent Text: We are currently closed."],
                True,
                [],
            ),
        ),
        patch.object(evals, "_evaluate_expectations", return_value=None),
        patch(
            "cxas_scrapi.evals.simulation_evals.ParsedSessionResponse"
            ".extract_root_span",
            return_value=None,
        ),
        patch.object(
            LLMUserConversation,
            "_next_user_utterance",
            side_effect=[("event: welcome", {}), ("", {})],
        ),
    ):
        conv = evals.simulate_conversation(
            test_case=tc,
            session_id="sess-outage-text",
            console_logging=False,
            modality="text",
        )

    assert conv.session_ended is True
    assert conv.steps_progress[0].status == StepStatus.COMPLETED

    conv.expectation_results = [
        ExpectationResult(
            expectation="Agent announces temporary outage",
            status=ExpectationStatus.MET,
            justification="Announced.",
        )
    ]
    with patch.object(evals, "simulate_conversation", return_value=conv):
        pass_row = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )
    assert pass_row["session_ended"] is True
    assert pass_row["passed"] is True

    fail_row = {**pass_row, "passed": False, "expectations": "0/1"}
    for row, expected_pass in ((pass_row, True), (fail_row, False)):
        assert (
            SimulationEvals._inconclusive_reason(
                row=row,
                declared_by_name={"outage_case": 1},
                expected_turns_by_name={"outage_case": 1},
            )
            is None
        )
        with patch.object(
            evals, "_aggregate_simulation_results", return_value=[dict(row)]
        ) as mock_agg:
            results = evals.run_simulations(
                test_cases=[tc],
                runs=1,
                parallel=1,
                infra_retries=1,
                retry_cooldown=0,
            )
        assert mock_agg.call_count == 1
        assert results[0]["passed"] is expected_pass


def test_turn_zero_bidi_end_session_vs_connection_closed() -> None:
    tc = {
        "name": "bidi_turn0_case",
        "steps": [
            {
                "goal": "Ask for help",
                "success_criteria": "Caller is transferred.",
            }
        ],
        "expectations": ["Agent does not repeat itself"],
    }
    evals = _naturalness_evals(expectations_only=True)

    # Clean bidi end_session sets session_ended=True and reconciles transfer.
    mock_clean = MagicMock()
    mock_clean.send_turn.return_value = {
        "session_ended": True,
        "end_session": {},
    }
    evals.sessions_client = MagicMock()
    evals.sessions_client.create_interactive_session.return_value = mock_clean
    with patch.object(evals, "_evaluate_expectations", return_value=None):
        clean_conv = evals.simulate_conversation(
            test_case=tc,
            session_id="sess-bidi-clean",
            console_logging=False,
            modality="audio",
            single_bidi_stream=True,
        )
    assert clean_conv.session_ended is True
    assert clean_conv.steps_progress[0].status == StepStatus.COMPLETED

    # Abnormal WebSocket close (connection_closed=True) must NOT set
    # session_ended, must NOT reconcile, and must still trigger zero-turn retry.
    mock_drop = MagicMock()
    mock_drop.send_turn.return_value = {
        "session_ended": True,
        "connection_closed": True,
        "close_status_code": 1006,
        "close_msg": "",
    }
    evals.sessions_client.create_interactive_session.return_value = mock_drop
    with patch.object(evals, "_evaluate_expectations", return_value=None):
        drop_conv = evals.simulate_conversation(
            test_case=tc,
            session_id="sess-bidi-drop",
            console_logging=False,
            modality="audio",
            single_bidi_stream=True,
        )
    assert drop_conv.session_ended is False
    assert drop_conv.steps_progress[0].status == StepStatus.NOT_STARTED

    drop_conv.expectation_results = [
        ExpectationResult(
            expectation="Agent does not repeat itself",
            status=ExpectationStatus.MET,
            justification="No repetition.",
        )
    ]
    with patch.object(evals, "simulate_conversation", return_value=drop_conv):
        drop_row = evals._run_single_simulation_job(
            tc=tc,
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="audio",
            verbose=False,
            parallel=1,
        )
    assert "session_ended" not in drop_row
    assert (
        SimulationEvals._inconclusive_reason(
            row=drop_row,
            declared_by_name={"bidi_turn0_case": 1},
            expected_turns_by_name={"bidi_turn0_case": 1},
        )
        == "caller turns never reached agent (0 turns)"
    )

    # Empty-string connection_error still raises BidiSessionError.
    with pytest.raises(BidiSessionError, match="WebSocket error"):
        SimulationEvals._handle_bidi_session_ended(
            {"session_ended": True, "connection_error": ""},
            drop_conv,
        )


def test_mock_llm_conversation_loop_exit_does_not_set_session_ended() -> None:
    evals = _naturalness_evals()
    transfer_prog = StepProgress(
        step=Step(goal="Ask for agent", success_criteria="Transfer to human"),
        status=StepStatus.IN_PROGRESS,
        justification="Still waiting",
    )
    ready_prog = StepProgress(
        step=Step(goal="Confirm", success_criteria="Confirmed"),
        status=StepStatus.IN_PROGRESS,
        justification="Criteria met, ready for completion",
    )

    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.LLMUserConversation"
        ) as mock_cls,
        patch.object(evals, "_evaluate_expectations", return_value=None),
    ):
        mock_conv = mock_cls.return_value
        mock_conv.steps_progress = [transfer_prog, ready_prog]
        mock_conv.next_user_utterance.return_value = ("", {})
        conv = evals.simulate_conversation(
            test_case={"steps": []},
            session_id="sess-mock-exit",
            console_logging=False,
            modality="text",
        )

    assert conv.session_ended is False
    assert transfer_prog.status == StepStatus.IN_PROGRESS
    assert ready_prog.status == StepStatus.COMPLETED
    assert "on conversation completion" in ready_prog.justification
    assert "on session end" not in ready_prog.justification

    # MagicMock conv returned directly to _run_single_simulation_job also
    # omits "session_ended".
    uninit_mock_conv = _passing_conv()
    with patch.object(
        evals, "simulate_conversation", return_value=uninit_mock_conv
    ):
        res = evals._run_single_simulation_job(
            tc={"name": "mock_case", "steps": [{"goal": "g"}]},
            run_idx=0,
            runs=1,
            sim_user_model="fake",
            eval_model="fake",
            modality="text",
            verbose=False,
            parallel=1,
        )
    assert "session_ended" not in res


def test_expectations_only_dead_session_still_flagged_inconclusive() -> None:
    tc = {
        "name": "dead_session_case",
        "steps": [{"goal": "Ask about order"}],
        "expectations": ["Agent does not disclose internal errors"],
    }
    evals = _naturalness_evals(expectations_only=True)
    for goals_val in ("0/1", "1/1"):
        row = {
            "name": "dead_session_case",
            "run": 1,
            "passed": True,
            "goals": goals_val,
            "expectations": "1/1",
            "turns": 0,
            "transcript": "User: event: welcome\nAgent: Hello, how can I help?",
        }
        assert (
            SimulationEvals._inconclusive_reason(
                row=row,
                declared_by_name={"dead_session_case": 1},
                expected_turns_by_name={"dead_session_case": 1},
            )
            == "caller turns never reached agent (0 turns)"
        )
        with patch.object(
            evals, "_aggregate_simulation_results", return_value=[dict(row)]
        ):
            results = evals.run_simulations(
                test_cases=[tc],
                runs=1,
                parallel=1,
                infra_retries=0,
                retry_cooldown=0,
            )
        assert results[0]["passed"] is False


def test_case_insensitive_directives_in_conversation_and_dispatch() -> None:
    tc = {
        "steps": [
            {"static_utterance": "  Event: order  "},
            {"static_utterance": "  DTMF: 1  "},
        ]
    }
    conv = LLMUserConversation(MagicMock(), "model", tc)
    assert conv._opens_with_event() is True
    first_utt, _ = conv._next_user_utterance()
    assert first_utt == "Event: order"
    conv.current_turn = 1
    second_utt, _ = conv._next_user_utterance()
    assert second_utt == "DTMF: 1"

    evals = _naturalness_evals()
    evals.sessions_client = MagicMock()
    evals.sessions_client.run.return_value = MagicMock()
    for utterance, expected_kwarg in (
        ("  EVENT: user_inactive  ", {"event": "user_inactive"}),
        ("EVENT:WELCOME", {"event": "WELCOME"}),
        ("  DTMF: 1  ", {"dtmf": "1"}),
    ):
        evals.sessions_client.run.reset_mock()
        evals._send_request_with_retry(
            session_id="s1",
            user_utterance=utterance,
            variables={},
            modality="audio",
            console_logging=False,
        )
        call_kwargs = evals.sessions_client.run.call_args.kwargs
        for k, v in expected_kwarg.items():
            assert call_kwargs[k] == v
        assert "text" not in call_kwargs


def test_audio_lost_turn_and_event_step_symmetry() -> None:
    ces_conv = {
        "turns": [{"messages": []}],
        "inputTypes": ["INPUT_TYPE_EVENT"],
        "turnCount": 2,
    }
    event_row = {
        "transcript": (
            "User: event: welcome\nAgent: Hello\nUser: EVENT: user_inactive"
        )
    }
    assert SimulationEvals._ends_unanswered(event_row) is False
    assert SimulationEvals._lost_turn(event_row, ces_conv) is None

    for spoken_turn in ("eventually I got through", "Event"):
        spoken_row = {
            "transcript": (
                f"User: event: welcome\nAgent: Hello\nUser: {spoken_turn}"
            )
        }
        assert SimulationEvals._ends_unanswered(spoken_row) is True
        assert (
            SimulationEvals._lost_turn(spoken_row, ces_conv)
            == "caller audio never reached CES"
        )

    mixed_event = {
        "name": "order_event_case",
        "steps": [
            {"static_utterance": "event: order"},
            {"static_utterance": "event: user_inactive"},
        ],
    }
    assert expected_caller_turns(mixed_event) == 1

    aborted_row = {
        "name": "order_event_case",
        "passed": True,
        "transcript": "User: event: order\nAgent: Welcome.",
    }
    assert actual_caller_turns(aborted_row) == 0
    assert (
        SimulationEvals._inconclusive_reason(
            row=aborted_row,
            declared_by_name={"order_event_case": 1},
            expected_turns_by_name={"order_event_case": 1},
        )
        == "caller turns never reached agent (0 turns)"
    )

    completed_row = {
        "name": "order_event_case",
        "passed": True,
        "transcript": (
            "User: event: order\n"
            "Agent: Welcome.\n"
            "User: event: user_inactive\n"
            "Agent: Still there?"
        ),
    }
    assert actual_caller_turns(completed_row) == 1
    assert (
        SimulationEvals._inconclusive_reason(
            row=completed_row,
            declared_by_name={"order_event_case": 1},
            expected_turns_by_name={"order_event_case": 1},
        )
        is None
    )


def _write_test_wav(path: Path, nframes: int) -> Path:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x02" * nframes)
    path.write_bytes(buf.getvalue())
    return path


def test_init_audio_analysis_config_validation_and_normalization() -> None:
    default_evals = _naturalness_evals()
    assert default_evals.trace_config_path is None
    assert default_evals.audio_analysis_questions_path is None
    assert default_evals.audio_analysis_metrics is None

    configured = _naturalness_evals(
        trace_config_path=Path("/tmp/trace.yaml"),
        audio_analysis_questions_path="  /tmp/questions.json  ",
        audio_analysis_metrics=[
            " agent_cutoff ",
            "",
            "agent_cutoff",
            "cymbal_check",
        ],
    )
    assert configured.trace_config_path == "/tmp/trace.yaml"
    assert configured.audio_analysis_questions_path == "/tmp/questions.json"
    assert configured.audio_analysis_metrics == (
        "agent_cutoff",
        "cymbal_check",
    )

    blank = _naturalness_evals(
        trace_config_path="   ",
        audio_analysis_questions_path="",
        audio_analysis_metrics=["", "  "],
    )
    assert blank.trace_config_path is None
    assert blank.audio_analysis_questions_path is None
    assert blank.audio_analysis_metrics is None

    with pytest.raises(TypeError, match="trace_config_path"):
        _naturalness_evals(trace_config_path=123)
    with pytest.raises(TypeError, match="audio_analysis_questions_path"):
        _naturalness_evals(audio_analysis_questions_path=b"/tmp/q.json")
    with pytest.raises(TypeError, match="audio_analysis_metrics"):
        _naturalness_evals(audio_analysis_metrics="agent_cutoff")
    with pytest.raises(TypeError, match="audio_analysis_metrics"):
        _naturalness_evals(audio_analysis_metrics=b"agent_cutoff")
    with pytest.raises(TypeError, match="audio_analysis_metrics"):
        _naturalness_evals(audio_analysis_metrics=["agent_cutoff", 99])


def test_resolve_agent_audio_skips_empty_local_wavs(tmp_path: Path) -> None:
    empty_wav = _write_test_wav(tmp_path / "turn_0.wav", 0)
    valid_wav = _write_test_wav(tmp_path / "turn_1.wav", 320)

    evals = _naturalness_evals()
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(empty_wav), 1: str(valid_wav)}

    with patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces:
        mock_traces.return_value.get_agent_audio_uris.return_value = {}
        paths = evals._resolve_agent_audio(
            conv, "sess-1", None, NaturalnessConfig()
        )

    assert paths == {1: str(valid_wav)}


def test_resolve_agent_audio_falls_back_when_gcs_has_only_empty_wavs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid_wav = _write_test_wav(tmp_path / "turn_0.wav", 320)
    trace_yaml = tmp_path / "trace.yaml"
    trace_yaml.write_text("audio:\n  bucket_override: gs://cymbal-bucket\n")

    evals = _naturalness_evals(trace_config_path=trace_yaml)
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(valid_wav)}

    marker = SimpleNamespace(
        name="evaluations/sess-empty/METADATA.json", size=120
    )
    empty_gcs_wav = SimpleNamespace(
        name="evaluations/sess-empty/agent-turn-1.wav", size=44
    )
    mock_storage = MagicMock()

    def _list_blobs(
        _bucket: str, prefix: str = "", max_results: int = 5000
    ) -> list[typing.Any]:
        if prefix == "evaluations/sess-empty/":
            return [marker] if max_results == 1 else [marker, empty_gcs_wav]
        return []

    mock_storage.list_blobs.side_effect = _list_blobs
    monkeypatch.setattr(
        "cxas_scrapi.utils.gcs_utils.storage.Client",
        MagicMock(return_value=mock_storage),
    )
    monkeypatch.setattr(
        "cxas_scrapi.core.traces.ConversationHistory", MagicMock()
    )

    paths = evals._resolve_agent_audio(
        conv, "sess-empty", None, NaturalnessConfig(audio_source="auto")
    )

    assert paths == {0: str(valid_wav)}


def test_evaluate_audio_analysis_forwards_custom_config_and_reuses_traces(
    tmp_path: Path,
) -> None:
    trace_yaml = tmp_path / "trace.yaml"
    questions_json = tmp_path / "questions.json"
    evals = _naturalness_evals(
        trace_config_path=trace_yaml,
        audio_analysis_questions_path=questions_json,
        audio_analysis_metrics=["agent_cutoff", "cymbal_tone"],
    )
    conv = MagicMock()
    conv.agent_audio_paths = {}

    with patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces_cls:
        mock_traces = mock_traces_cls.return_value
        mock_traces.analyze_audio.return_value = {
            "agent_cutoff": {
                "result": "PASS",
                "justification": "ok",
                "files_analyzed": ["gs://b/agent-turn-1.wav"],
            },
            "cymbal_tone": {
                "result": "PASS",
                "justification": "warm",
                "files_analyzed": ["gs://b/agent-turn-1.wav"],
            },
        }
        mock_traces.measure_audio.return_value = {"error": "no audio"}

        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-1",
            modality="audio",
        )

    mock_traces_cls.assert_called_once_with(
        app_name=evals.app_name,
        creds=evals.creds,
        trace_config_path=str(trace_yaml),
        gemini_location=evals.gemini_location,
    )
    mock_traces.analyze_audio.assert_called_once_with(
        "sess-1",
        metrics=["agent_cutoff", "cymbal_tone"],
        questions_path=str(questions_json),
        model_name="gemini-3.5-flash-lite",
    )
    mock_traces.measure_audio.assert_called_once_with("sess-1")
    assert conv.audio_analysis_result["cymbal_tone"]["result"] == "PASS"


def test_evaluate_audio_analysis_merges_skipped_gcs_checks_from_local_wavs(
    tmp_path: Path,
) -> None:
    empty_wav = _write_test_wav(tmp_path / "turn_0.wav", 0)
    valid_wav = _write_test_wav(tmp_path / "turn_1.wav", 320)

    evals = _naturalness_evals(
        audio_analysis_metrics=["no_long_pauses", "agent_cutoff"]
    )
    evals.genai_client.generate_with_parts.return_value = (
        "PASS - no abrupt cutoff"
    )
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(empty_wav), 1: str(valid_wav)}

    with patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces_cls:
        mock_traces = mock_traces_cls.return_value
        mock_traces.analyze_audio.return_value = {
            "no_long_pauses": {
                "result": "PASS",
                "justification": "smooth",
                "files_analyzed": ["gs://b/full-session.wav"],
            },
            "agent_cutoff": {
                "result": "SKIP",
                "justification": "No audio files matched this analysis filter.",
                "files_analyzed": [],
            },
        }
        mock_traces.measure_audio.return_value = {"error": "no audio"}

        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-partial",
            modality="audio",
        )

    assert conv.audio_analysis_result["no_long_pauses"]["result"] == "PASS"
    assert conv.audio_analysis_result["agent_cutoff"]["result"] == "PASS"
    assert conv.audio_analysis_result["agent_cutoff"]["files_analyzed"] == [
        "turn_1.wav"
    ]
    evals.genai_client.generate_with_parts.assert_called_once()


def test_evaluate_audio_analysis_does_not_read_local_wavs_when_no_skipped_eligible(
    tmp_path: Path,
) -> None:
    evals = _naturalness_evals()
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(tmp_path / "turn_0.wav")}

    with (
        patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces_cls,
        patch(
            "cxas_scrapi.evals.simulation_evals._load_local_audio_parts"
        ) as mock_load,
    ):
        mock_traces = mock_traces_cls.return_value
        mock_traces.analyze_audio.return_value = {
            "agent_cutoff": {
                "result": "PASS",
                "justification": "ok",
                "files_analyzed": ["gs://b/agent-turn-1.wav"],
            },
            "no_long_pauses": {
                "result": "SKIP",
                "justification": "No audio files matched this analysis filter.",
                "files_analyzed": [],
            },
        }
        mock_traces.measure_audio.return_value = {"error": "no audio"}

        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-ineligible",
            modality="audio",
        )

    mock_load.assert_not_called()
    assert conv.audio_analysis_result["no_long_pauses"]["result"] == "SKIP"


def test_evaluate_audio_analysis_full_local_fallback_uses_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    q_file = cfg_dir / "custom_questions.json"
    q_file.write_text(
        json.dumps(
            {
                "qaScorecard": {"displayName": "Cymbal Custom"},
                "qaQuestions": [
                    {
                        "abbreviation": "cymbal_warmth",
                        "questionBody": "Did the Cymbal agent sound warm?",
                        "fileFilter": "agent-turn",
                    }
                ],
            }
        )
    )
    trace_yaml = cfg_dir / "trace.yaml"
    trace_yaml.write_text(
        "audio:\n"
        "  questions_file: custom_questions.json\n"
        "gemini:\n"
        "  model: gemini-2.5-pro\n"
        "  thinking_level: high\n"
    )
    empty_wav = _write_test_wav(tmp_path / "turn_0.wav", 0)
    valid_wav = _write_test_wav(tmp_path / "turn_1.wav", 320)

    evals = _naturalness_evals(
        trace_config_path=trace_yaml,
        audio_analysis_metrics=["cymbal_warmth", "no_long_pauses"],
    )
    evals.genai_client.generate_with_parts.return_value = (
        "PASS - warm voice delivery"
    )
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(empty_wav), 1: str(valid_wav)}

    monkeypatch.setattr(
        "cxas_scrapi.core.traces.ConversationHistory", MagicMock()
    )
    with (
        patch(
            "cxas_scrapi.core.traces.Traces.analyze_audio",
            side_effect=RuntimeError("GCS unavailable"),
        ),
        patch(
            "cxas_scrapi.core.traces.Traces.measure_audio",
            return_value={"error": "no audio"},
        ),
        patch(
            "cxas_scrapi.evals.simulation_evals.measure_call",
            side_effect=ImportError("optional"),
        ),
    ):
        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-fallback",
            modality="audio",
        )

    assert conv.audio_analysis_result["cymbal_warmth"]["result"] == "PASS"
    assert conv.audio_analysis_result["cymbal_warmth"]["files_analyzed"] == [
        "turn_1.wav"
    ]
    assert conv.audio_analysis_result["no_long_pauses"]["result"] == "SKIP"

    call_kwargs = evals.genai_client.generate_with_parts.call_args.kwargs
    assert call_kwargs["model_name"] == "gemini-2.5-pro"
    assert call_kwargs["thinking_level"] == "high"
    assert len(call_kwargs["parts"]) == 2
    assert "Cymbal agent sound warm" in call_kwargs["parts"][-1]


def test_evaluate_audio_analysis_local_metrics_turn_mapping_and_agent_text(
    tmp_path: Path,
) -> None:
    empty_wav = _write_test_wav(tmp_path / "capture_0.wav", 0)
    valid_wav = _write_test_wav(tmp_path / "capture_1.wav", 320)

    evals = _naturalness_evals()
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(empty_wav), 1: str(valid_wav)}
    detailed_trace = [
        "User: Hello",
        "Agent Text: Welcome to Cymbal support.",
        "User: Check my order",
        "Agent Text: Your order arrives tomorrow.",
    ]

    with (
        patch("cxas_scrapi.evals.simulation_evals.Traces") as mock_traces_cls,
        patch(
            "cxas_scrapi.evals.simulation_evals.measure_call"
        ) as mock_measure_call,
        patch(
            "cxas_scrapi.evals.simulation_evals.try_render_join_steps",
            return_value=[],
        ) as mock_joins,
        patch(
            "cxas_scrapi.evals.simulation_evals.flag_drift",
            side_effect=lambda rows: [rows[0]],
        ),
    ):
        mock_traces = mock_traces_cls.return_value
        mock_traces.analyze_audio.return_value = {"error": "none"}
        mock_traces.measure_audio.return_value = {"error": "none"}
        mock_measure_call.return_value = (
            {"n_turns": 1},
            [
                {
                    "path": str(valid_wav),
                    "turn": 0,
                    "dur_s": 1.8,
                    "lufs": -18.0,
                    "f0_median_hz": 200.0,
                    "artic_rate": 4.2,
                    "n_syl": 8,
                    "seams": [],
                }
            ],
        )

        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=detailed_trace,
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-drift",
            modality="audio",
        )

    mock_measure_call.assert_called_once_with([str(valid_wav)])
    assert conv.audio_metrics_result["call"]["conversation_id"] == "sess-drift"
    assert conv.audio_metrics_result["turns"][0]["turn"] == 2
    assert len(conv.audio_drift_result["rows"]) == 1
    row = conv.audio_drift_result["rows"][0]
    assert row["turn"] == 2
    assert row["agent_text"] == "Your order arrives tomorrow."
    mock_joins.assert_called_once_with(
        str(valid_wav), ["Your order arrives tomorrow."]
    )
    assert len(conv.audio_drift_result["flagged"]) == 1


def test_conversation_latency_passes_bounded_rpc_timeout() -> None:
    evals = _naturalness_evals()
    history = MagicMock()
    history.get_conversation.return_value = "conv"

    with (
        patch(
            "cxas_scrapi.evals.simulation_evals.ConversationHistory",
            return_value=history,
        ),
        patch(
            "cxas_scrapi.evals.simulation_evals.trace_report.normalize",
            return_value={"turn_metrics": []},
        ),
    ):
        evals._conversation_latency("sess-timeout", timeout_s=60.0)

    call_kwargs = history.get_conversation.call_args.kwargs
    assert 5.0 <= call_kwargs["timeout"] <= 30.0


def test_evaluate_audio_analysis_reuses_naturalness_traces_and_cached_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evals = _naturalness_evals(audio_analysis_metrics=["agent_cutoff"])
    conv = MagicMock()
    conv.agent_audio_paths = {}

    monkeypatch.setattr(traces_mod, "ConversationHistory", MagicMock())
    real_traces = traces_mod.Traces(app_name=evals.app_name, creds=evals.creds)
    real_traces._last_listed_audio_files["sess-cache"] = [
        "gs://b/p/sess-cache/agent-turn-1.wav"
    ]
    conv._session_traces = real_traces

    with (
        patch.object(
            real_traces,
            "analyze_audio",
            return_value={
                "agent_cutoff": {
                    "result": "PASS",
                    "justification": "ok",
                    "files_analyzed": ["gs://b/p/sess-cache/agent-turn-1.wav"],
                }
            },
        ) as mock_analyze,
        patch.object(
            real_traces,
            "measure_audio",
            return_value={"error": "no audio"},
        ) as mock_measure,
    ):
        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-cache",
            modality="audio",
        )

    mock_analyze.assert_called_once_with(
        "sess-cache",
        metrics=["agent_cutoff"],
        questions_path=None,
        model_name="gemini-3.5-flash-lite",
        audio_files=["gs://b/p/sess-cache/agent-turn-1.wav"],
    )
    mock_measure.assert_called_once_with(
        "sess-cache",
        audio_files=["gs://b/p/sess-cache/agent-turn-1.wav"],
    )


def test_evaluate_audio_analysis_honors_explicit_trace_yaml_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_yaml = tmp_path / "trace.yaml"
    trace_yaml.write_text("gemini:\n  model: gemini-2.5-pro\n")
    evals = _naturalness_evals(
        trace_config_path=trace_yaml,
        audio_analysis_metrics=["agent_cutoff"],
    )
    conv = MagicMock()
    conv.agent_audio_paths = {}

    monkeypatch.setattr(traces_mod, "ConversationHistory", MagicMock())
    real_traces = traces_mod.Traces(
        app_name=evals.app_name,
        creds=evals.creds,
        trace_config_path=str(trace_yaml),
    )
    conv._session_traces = real_traces

    with (
        patch.object(
            real_traces,
            "analyze_audio",
            return_value={
                "agent_cutoff": {
                    "result": "PASS",
                    "justification": "ok",
                    "files_analyzed": ["gs://b/p/sess-yaml/agent-turn-1.wav"],
                }
            },
        ) as mock_analyze,
        patch.object(
            real_traces,
            "measure_audio",
            return_value={"error": "no audio"},
        ),
    ):
        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-yaml",
            modality="audio",
        )

    assert "model_name" not in mock_analyze.call_args.kwargs


def test_evaluate_audio_analysis_ignores_incomplete_user_only_gcs_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evals = _naturalness_evals(audio_analysis_metrics=["agent_cutoff"])
    conv = MagicMock()
    conv.agent_audio_paths = {}

    monkeypatch.setattr(traces_mod, "ConversationHistory", MagicMock())
    real_traces = traces_mod.Traces(app_name=evals.app_name, creds=evals.creds)
    real_traces._last_listed_audio_files["sess-incomplete"] = [
        "gs://b/p/sess-incomplete/user-turn-1.wav"
    ]
    conv._session_traces = real_traces

    with (
        patch.object(
            real_traces,
            "analyze_audio",
            return_value={
                "agent_cutoff": {
                    "result": "PASS",
                    "justification": "ok",
                    "files_analyzed": [
                        "gs://b/p/sess-incomplete/agent-turn-1.wav"
                    ],
                }
            },
        ) as mock_analyze,
        patch.object(
            real_traces,
            "measure_audio",
            return_value={"error": "no audio"},
        ) as mock_measure,
    ):
        evals._evaluate_audio_analysis(
            eval_conv=conv,
            detailed_trace=[],
            turn_traces=[],
            eval_model="gemini-3.5-flash-lite",
            console_logging=False,
            session_id="sess-incomplete",
            modality="audio",
        )

    assert "audio_files" not in mock_analyze.call_args.kwargs
    assert "audio_files" not in mock_measure.call_args.kwargs


def test_simulate_conversation_closes_interactive_session_before_grading() -> (
    None
):
    call_order: list[str] = []
    mock_session = MagicMock()
    mock_session.send_turn.return_value = {"session_ended": True}
    mock_session.close.side_effect = lambda: call_order.append("close")

    evals = _naturalness_evals()
    evals.sessions_client = MagicMock()
    evals.sessions_client.create_interactive_session.return_value = mock_session

    tc = {
        "name": "close_before_grading",
        "initial_utterance": "event: welcome",
        "steps": [{"goal": "Finish", "response_guide": "Say hi"}],
    }
    with (
        patch.object(
            evals,
            "_evaluate_expectations",
            side_effect=lambda *a, **kw: call_order.append("expectations"),
        ),
        patch.object(
            evals,
            "_evaluate_naturalness",
            side_effect=lambda *a, **kw: call_order.append("naturalness"),
        ),
        patch.object(
            evals,
            "_evaluate_audio_analysis",
            side_effect=lambda *a, **kw: call_order.append("audio_analysis"),
        ),
    ):
        evals.simulate_conversation(
            test_case=tc,
            modality="audio",
            single_bidi_stream=True,
            audio_analysis=True,
        )

    assert call_order == [
        "close",
        "expectations",
        "naturalness",
        "audio_analysis",
    ]
    mock_session.close.assert_called_once()


def test_simulation_evals_reuses_thread_local_rest_history_and_traces() -> None:
    evals = _naturalness_evals()
    evals.creds = MagicMock()

    with patch(
        "cxas_scrapi.evals.simulation_evals.ConversationHistory",
        side_effect=lambda **_kw: MagicMock(),
    ) as mock_ch:
        h1 = evals._get_rest_history()
        h2 = evals._get_rest_history()
    assert h1 is h2
    assert mock_ch.call_count == 1

    with patch(
        "cxas_scrapi.evals.simulation_evals.Traces",
        side_effect=lambda **_kw: MagicMock(),
    ) as mock_tr:
        t1 = evals._get_traces()
        t2 = evals._get_traces()
    assert t1 is t2
    assert mock_tr.call_count == 1


def test_run_simulations_manages_shared_audio_check_executor_lifecycle() -> (
    None
):
    evals = _naturalness_evals()
    evals.audio_analysis = True
    seen_executors: list[typing.Any] = []

    def _fake_aggregate(
        *_a: typing.Any, **_kw: typing.Any
    ) -> list[dict[str, typing.Any]]:
        seen_executors.append(evals._audio_check_executor)
        return []

    with patch.object(
        evals, "_aggregate_simulation_results", side_effect=_fake_aggregate
    ):
        evals.run_simulations(
            test_cases=[{"name": "c1", "steps": [{"goal": "g"}]}],
            runs=1,
            parallel=2,
            modality="audio",
            audio_analysis=True,
            infra_retries=0,
        )

    assert len(seen_executors) == 1
    assert seen_executors[0] is not None
    assert evals._audio_check_executor is None


def test_evaluate_audio_analysis_binds_and_clears_executor_and_reuses_local_pool(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evals = _naturalness_evals(
        audio_analysis_metrics=["agent_cutoff", "agent_voice_consistency"]
    )
    evals.genai_client = MagicMock()
    evals.genai_client.generate_with_parts.return_value = "PASS — ok"
    monkeypatch.setattr(traces_mod, "ConversationHistory", MagicMock())
    real_traces = traces_mod.Traces(app_name=evals.app_name, creds=evals.creds)

    wav_path = tmp_path / "turn_0_agent.wav"
    wav_path.write_bytes(b"RIFF" + b"\x00" * 100)
    conv = MagicMock()
    conv.agent_audio_paths = {0: str(wav_path)}
    conv._session_traces = real_traces

    seen_during_analyze: list[typing.Any] = []

    def _fake_analyze(*_a: typing.Any, **_kw: typing.Any) -> dict[str, str]:
        seen_during_analyze.append(real_traces._audio_executor)
        return {"error": "No audio files found."}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as shared_pool:
        evals._audio_check_executor = shared_pool
        with (
            patch.object(
                real_traces, "analyze_audio", side_effect=_fake_analyze
            ),
            patch.object(
                real_traces,
                "measure_audio",
                return_value={"error": "no audio"},
            ),
            patch.object(
                shared_pool, "submit", wraps=shared_pool.submit
            ) as spy_submit,
        ):
            evals._evaluate_audio_analysis(
                eval_conv=conv,
                detailed_trace=[],
                turn_traces=[],
                eval_model="gemini-3.5-flash-lite",
                console_logging=False,
                session_id="sess-pool",
                modality="audio",
            )

    assert seen_during_analyze == [shared_pool]
    assert real_traces._audio_executor is None
    assert spy_submit.call_count == 2


def test_run_simulations_handles_stub_without_audio_analysis_attr() -> None:
    evals = SimulationEvals.__new__(SimulationEvals)
    evals.sim_user_tts_model = None
    evals.sim_user_voices = []

    with patch.object(evals, "_aggregate_simulation_results", return_value=[]):
        results = evals.run_simulations(
            test_cases=[{"name": "c1", "steps": [{"goal": "g"}]}],
            runs=1,
            parallel=1,
            infra_retries=0,
        )

    assert results == []
    assert evals.__dict__.get("_audio_check_executor") is None


@pytest.mark.parametrize(
    ("init_kwargs", "expected_loc"),
    [
        ({}, "europe-west4"),
        ({"vertex_location": "europe-west1"}, "europe-west1"),
        (
            {
                "vertex_location": "europe-west1",
                "gemini_location": "us-central1",
            },
            "us-central1",
        ),
    ],
)
@patch("cxas_scrapi.evals.simulation_evals.Sessions")
def test_simulation_evals_resolves_gemini_location_and_backwards_compat(
    mock_sessions: typing.Any,
    init_kwargs: dict[str, str],
    expected_loc: str,
    monkeypatch: typing.Any,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "europe-west4")
    app_name = "projects/test/locations/eu/apps/123-abc"
    with (
        patch("cxas_scrapi.evals.simulation_evals.GeminiGenerate") as mock_gem,
        patch("cxas_scrapi.core.apps.AgentServiceClient"),
    ):
        evals = SimulationEvals(app_name=app_name, **init_kwargs)

    assert evals.gemini_location == expected_loc
    assert evals.vertex_location == expected_loc
    mock_gem.assert_called_once_with(
        project_id="test",
        location=expected_loc,
        credentials=evals.creds,
    )
    mock_sessions.assert_called_once_with(
        app_name,
        deployment_id=None,
        rate_limiter=None,
        gemini_location=expected_loc,
    )
