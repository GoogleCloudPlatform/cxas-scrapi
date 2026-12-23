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

import json
import pathlib
import subprocess
import sys
import typing
from unittest.mock import MagicMock, patch

import pytest
import yaml
from google.protobuf import json_format

from cxas_scrapi.redaction.checker import FindingKind
from cxas_scrapi.redaction.live import (
    LiveRedactionCheck,
    LiveSessionCapture,
    load_live_script,
    response_to_outputs,
    response_to_turn_messages,
)

APP = "projects/p/locations/l/apps/a"
_REAL_MESSAGE_TO_DICT = json_format.MessageToDict


def _check(policy: typing.Any, conversation: dict) -> LiveRedactionCheck:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    history = MagicMock()
    history.get_conversation.return_value = MagicMock(_pb=conversation)
    check._history = history
    return check


@pytest.fixture(autouse=True)
def _identity_message_to_dict() -> typing.Iterator[None]:
    with patch(
        "google.protobuf.json_format.MessageToDict", side_effect=lambda pb: pb
    ):
        yield


def test_check_capture_compares_live_and_persisted(
    policy: typing.Any,
    raw_turns: list,
    persisted_conversation: dict[str, typing.Any],
) -> None:
    check = _check(policy, persisted_conversation)
    capture = LiveSessionCapture("s1", turn_messages=raw_turns)
    report = check.check_capture(capture, require=["payment_card"])
    assert report.mode == "live"
    assert report.metadata == {
        "session_id": "s1",
        "turns": 2,
        "unmatched_leaves": 0,
    }
    assert report.count(FindingKind.OVER_REDACTION) == 3
    assert report.count(FindingKind.NOT_EXERCISED) == 0
    check.history.get_conversation.assert_called_with("s1")


def test_fetch_persisted_times_out(policy: typing.Any) -> None:
    check = LiveRedactionCheck(
        APP, policy, persist_timeout_s=0, poll_interval_s=0
    )
    history = MagicMock()
    history.get_conversation.side_effect = RuntimeError("not found")
    check._history = history
    with pytest.raises(TimeoutError, match="not persisted"):
        check.fetch_persisted("s1")


def test_fetch_persisted_returns_partial_after_deadline(
    policy: typing.Any, persisted_conversation: dict[str, typing.Any]
) -> None:
    check = LiveRedactionCheck(
        APP, policy, persist_timeout_s=0, poll_interval_s=0
    )
    check._history = MagicMock()
    check._history.get_conversation.return_value = MagicMock(
        _pb=persisted_conversation
    )
    conv = check.fetch_persisted("s1", min_turns=5)
    assert len(conv["turns"]) == 2


def test_run_script(
    tmp_path: pathlib.Path,
    policy: typing.Any,
    raw_turns: list,
    persisted_conversation: dict[str, typing.Any],
) -> None:
    script = tmp_path / "script.yaml"
    script.write_text(
        yaml.safe_dump(
            {
                "common_redaction_expectations": {"require": ["percent"]},
                "conversations": [
                    {
                        "name": "pay",
                        "variables": {"ani": "1"},
                        "turns": [{"user": "a"}, "b"],
                    }
                ],
            }
        )
    )
    convs = load_live_script(script)
    assert convs[0].turns == ["a", "b"]
    assert convs[0].redaction_expectations == {"require": ["percent"]}

    check = _check(policy, persisted_conversation)
    sessions = MagicMock()
    sessions.run.side_effect = [
        {"outputs": [{"diagnosticInfo": {"messages": t}}]} for t in raw_turns
    ]
    check._sessions = sessions
    report = check.run_script(convs, modality="text", base_dir=tmp_path)

    first, second = sessions.run.call_args_list
    assert first.kwargs["variables"] == {"ani": "1"}
    assert "variables" not in second.kwargs
    assert report.sources[0].startswith("pay (redaction-")
    assert report.count(FindingKind.NOT_EXERCISED) == 0


def test_load_live_script_errors(tmp_path: pathlib.Path) -> None:
    script = tmp_path / "s.yaml"
    script.write_text(yaml.safe_dump({"conversations": "nope"}))
    with pytest.raises(ValueError, match="conversations"):
        load_live_script(script)


def test_response_helpers() -> None:
    assert response_to_outputs(None) == []
    resp = {"outputs": [{"diagnosticInfo": {"messages": [{"role": "u"}]}}]}
    assert response_to_turn_messages(resp) == [{"role": "u"}]

    wrapped = MagicMock()
    wrapped.original_response._pb = {"outputs": [{"text": "hi"}]}
    assert response_to_outputs(wrapped) == [{"text": "hi"}]

    # ScrapiRunSessionResponse stores its proto on _original_response.
    class _PrivateWrapper:
        def __init__(self, orig: typing.Any) -> None:
            self._original_response = orig

    private_wrapped = _PrivateWrapper(
        MagicMock(_pb={"outputs": [{"text": "yo"}]})
    )
    assert response_to_outputs(private_wrapped) == [{"text": "yo"}]


def test_response_helpers_with_real_scrapi_response() -> None:
    from google.cloud.ces_v1beta import types  # noqa: PLC0415

    from cxas_scrapi.core.sessions import (  # noqa: PLC0415
        ScrapiRunSessionResponse,
    )

    proto_resp = types.RunSessionResponse(
        outputs=[
            types.SessionOutput(
                turn_index=1,
                turn_completed=True,
                diagnostic_info={
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"transcript": "my card is 4242"}],
                        }
                    ]
                },
            ),
            types.SessionOutput(end_session=types.EndSession()),
        ]
    )
    wrapped = ScrapiRunSessionResponse(original_response=proto_resp)

    with patch(
        "google.protobuf.json_format.MessageToDict", _REAL_MESSAGE_TO_DICT
    ):
        outputs = response_to_outputs(wrapped)
        messages = response_to_turn_messages(wrapped)

    assert len(outputs) == 2
    assert outputs[1].get("endSession") == {}
    assert messages == [
        {
            "role": "user",
            "chunks": [{"transcript": "my card is 4242"}],
        }
    ]


def test_redaction_import_stays_lazy() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, sys; import cxas_scrapi.redaction; "
                "print(json.dumps({"
                "'sessions': 'cxas_scrapi.core.sessions' in sys.modules, "
                "'history': 'cxas_scrapi.core.conversation_history' "
                "in sys.modules, "
                "'parser': 'cxas_scrapi.core.response_parser' in sys.modules"
                "}))"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    loaded = json.loads(proc.stdout.strip())
    assert loaded == {"sessions": False, "history": False, "parser": False}


def test_run_conversation_audio_uses_interactive_session(
    policy: typing.Any,
    raw_turns: list,
    persisted_conversation: dict[str, typing.Any],
) -> None:
    check = _check(policy, persisted_conversation)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {
            "outputs": [
                {
                    "turnIndex": 1,
                    "diagnosticInfo": {"messages": raw_turns[0]},
                    "turnCompleted": True,
                }
            ]
        },
        {
            "outputs": [
                {
                    "turnIndex": 2,
                    "diagnosticInfo": {"messages": raw_turns[1]},
                    "turnCompleted": True,
                }
            ]
        },
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    capture = check.run_conversation(
        ["turn one", "turn two"],
        variables={"locale": "de-DE", "account_id": "a1"},
        modality="audio",
        session_id="s-audio-1",
    )

    sessions.create_interactive_session.assert_called_once_with(
        session_id="s-audio-1",
        use_tool_fakes=False,
        voice_config={"language_code": "de-DE"},
    )
    sessions.run.assert_not_called()
    interactive.start.assert_called_once_with()
    assert interactive.send_turn.call_count == 2
    first, second = interactive.send_turn.call_args_list
    assert first.kwargs == {
        "text": "turn one",
        "variables": {"locale": "de-DE", "account_id": "a1"},
    }
    assert second.kwargs == {"text": "turn two", "variables": None}
    interactive.close.assert_called_once_with()
    assert capture.turn_messages == raw_turns

    report = check.check_capture(capture, require=["payment_card"])
    assert report.metadata == {
        "session_id": "s-audio-1",
        "turns": 2,
        "unmatched_leaves": 0,
    }
    assert report.count(FindingKind.OVER_REDACTION) == 3
    assert report.count(FindingKind.NOT_EXERCISED) == 0


def test_run_conversation_audio_stops_when_agent_ends_session(
    policy: typing.Any,
    raw_turns: list,
    caplog: pytest.LogCaptureFixture,
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {
            "outputs": [
                {
                    "turnIndex": 1,
                    "diagnosticInfo": {"messages": raw_turns[0]},
                    "turnCompleted": True,
                },
                {"endSession": {}},
            ]
        },
        {"outputs": [{"diagnosticInfo": {"messages": raw_turns[1]}}]},
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    with caplog.at_level("WARNING"):
        capture = check.run_conversation(
            ["turn one", "turn two", "turn three"],
            modality="audio",
            session_id="s-ended-output",
        )

    sessions.create_interactive_session.assert_called_once_with(
        session_id="s-ended-output",
        use_tool_fakes=False,
    )
    assert interactive.send_turn.call_count == 1
    assert capture.turn_messages == [raw_turns[0]]
    assert "ended early after 1 of 3 scripted turns" in caplog.text
    interactive.close.assert_called_once_with()


def test_run_conversation_audio_stops_on_session_ended_sentinel(
    policy: typing.Any,
    raw_turns: list,
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {"outputs": [{"diagnosticInfo": {"messages": raw_turns[0]}}]},
        {"session_ended": True, "outputs": [{"endSession": {}}]},
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    capture = check.run_conversation(
        ["turn one", "turn two", "turn three"],
        modality="audio",
        session_id="s-ended-sentinel",
    )

    assert interactive.send_turn.call_count == 2
    assert capture.turn_messages == [raw_turns[0]]
    interactive.close.assert_called_once_with()


def test_run_conversation_audio_skips_empty_trailing_end_session_frame(
    policy: typing.Any,
    raw_turns: list,
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {"outputs": [{"diagnosticInfo": {"messages": raw_turns[0]}}]},
        {"outputs": [{"turnIndex": 1, "endSession": {}}]},
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    capture = check.run_conversation(
        ["turn one", "turn two", "turn three"],
        modality="audio",
        session_id="s-trailing-end",
    )

    assert interactive.send_turn.call_count == 2
    assert capture.turn_messages == [raw_turns[0]]
    interactive.close.assert_called_once_with()


@pytest.mark.parametrize(
    "ending_output",
    [
        {
            "toolCalls": {
                "toolCalls": [
                    {"tool": "projects/p/locations/l/apps/a/tools/end_session"}
                ]
            }
        },
        {"payload": {"transferToNga": {"target": "agent"}}},
    ],
)
def test_run_conversation_audio_stops_on_end_session_tool_or_transfer(
    policy: typing.Any,
    raw_turns: list,
    ending_output: dict[str, typing.Any],
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {
            "outputs": [
                {"diagnosticInfo": {"messages": raw_turns[0]}},
                ending_output,
            ]
        },
        {"outputs": [{"diagnosticInfo": {"messages": raw_turns[1]}}]},
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    capture = check.run_conversation(
        ["turn one", "turn two"],
        modality="audio",
        session_id="s-ended-signal",
    )

    assert interactive.send_turn.call_count == 1
    assert capture.turn_messages == [raw_turns[0]]
    interactive.close.assert_called_once_with()


def test_run_conversation_audio_does_not_stop_on_substring_tool_name(
    policy: typing.Any,
    raw_turns: list,
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {
            "outputs": [
                {"diagnosticInfo": {"messages": raw_turns[0]}},
                {
                    "toolCalls": {
                        "toolCalls": [
                            {
                                "tool": (
                                    "projects/p/locations/l/apps/a/tools/"
                                    "send_session_link"
                                )
                            }
                        ]
                    }
                },
            ]
        },
        {"outputs": [{"diagnosticInfo": {"messages": raw_turns[1]}}]},
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    capture = check.run_conversation(
        ["turn one", "turn two"],
        modality="audio",
        session_id="s-substring-tool",
    )

    assert interactive.send_turn.call_count == 2
    assert capture.turn_messages == raw_turns
    interactive.close.assert_called_once_with()


def test_run_conversation_audio_propagates_timeout_and_closes(
    policy: typing.Any,
    raw_turns: list,
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    interactive = MagicMock()
    interactive.send_turn.side_effect = [
        {"outputs": [{"diagnosticInfo": {"messages": raw_turns[0]}}]},
        TimeoutError("Timeout waiting for agent response via WebSocket"),
    ]
    sessions.create_interactive_session.return_value = interactive
    check._sessions = sessions

    with pytest.raises(TimeoutError, match="Timeout waiting"):
        check.run_conversation(
            ["turn one", "turn two"],
            modality="audio",
            session_id="s-timeout",
        )

    interactive.close.assert_called_once_with()


def test_run_conversation_audio_empty_turns_skips_session(
    policy: typing.Any,
) -> None:
    check = LiveRedactionCheck(APP, policy, poll_interval_s=0)
    sessions = MagicMock()
    check._sessions = sessions

    capture = check.run_conversation([], modality="audio", session_id="s-empty")

    assert capture.session_id == "s-empty"
    assert capture.turn_messages == []
    sessions.create_interactive_session.assert_not_called()
    sessions.run.assert_not_called()
