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

"""Hermetic fake-WebSocket tests for single-stream live audio redaction."""

from __future__ import annotations

import base64
import json
import threading
import typing
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pydantic
import pytest
import yaml
from google.cloud.ces_v1beta import types as ces_types
from google.protobuf import json_format

from cxas_scrapi.cli import redaction_cli
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.sessions import Modality, Sessions
from cxas_scrapi.redaction.checker import FindingKind
from cxas_scrapi.redaction.live import (
    LiveRedactionCheck,
    LiveScriptConversation,
    LiveScriptTurn,
    LiveSessionCapture,
    load_live_script,
    response_to_turns_messages,
    split_outputs_by_turn,
)
from cxas_scrapi.redaction.policy import RedactionPolicy
from cxas_scrapi.redaction.script import compile_audio_turns

if typing.TYPE_CHECKING:
    import pathlib

APP = "projects/test-proj/locations/us/apps/test-app"

POLICY = RedactionPolicy.model_validate(
    {
        "version": 1,
        "categories": [
            {
                "id": "pin",
                "action": "must_redact",
                "match": "digits",
                "values": ["4829"],
            }
        ],
    }
)


class FakeBidiWebSocketApp:
    """In-process fake WebSocketApp driving real BidiSessionHandler callbacks."""

    def __init__(
        self,
        url: str,
        header: dict[str, str] | None = None,
        on_open: typing.Callable[..., typing.Any] | None = None,
        on_message: typing.Callable[..., typing.Any] | None = None,
        on_error: typing.Callable[..., typing.Any] | None = None,
        on_close: typing.Callable[..., typing.Any] | None = None,
        *,
        on_client_frame: typing.Callable[
            [FakeBidiWebSocketApp, dict[str, typing.Any]], None
        ]
        | None = None,
    ) -> None:
        self.url = url
        self.header = header or {}
        self.on_open = on_open
        self.on_message = on_message
        self.on_error = on_error
        self.on_close = on_close
        self._on_client_frame = on_client_frame

        self.sock = SimpleNamespace(connected=True)
        self.sent_frames: list[dict[str, typing.Any]] = []
        self.closed = threading.Event()
        self.close_calls = 0
        self._close_code: int | None = 1000
        self._close_reason: str = ""
        self._send_lock = threading.Lock()

    def run_forever(self, **kwargs: typing.Any) -> None:
        if self.on_open:
            self.on_open(self)
        self.closed.wait(timeout=10.0)
        self.sock.connected = False
        if self.on_close:
            self.on_close(self, self._close_code, self._close_reason)

    def send(self, data: str) -> None:
        frame = json.loads(data)
        with self._send_lock:
            self.sent_frames.append(frame)
        if self._on_client_frame is not None and not self.closed.is_set():
            self._on_client_frame(self, frame)

    def emit_server_message(self, payload: dict[str, typing.Any]) -> None:
        if self.on_message and not self.closed.is_set():
            self.on_message(self, json.dumps(payload))

    def close(self) -> None:
        self.close_calls += 1
        self._close_code = 1005
        self._close_reason = ""
        self.sock.connected = False
        self.closed.set()


def _non_silent_pcm(tag: int, num_samples: int = 1600) -> bytes:
    sample = (tag * 300 + 500) & 0x7FFF
    return sample.to_bytes(2, "little", signed=True) * num_samples


def _is_non_silent_audio_frame(frame: dict[str, typing.Any]) -> bool:
    audio_b64 = frame.get("realtimeInput", {}).get("audio")
    if not audio_b64:
        return False
    raw = base64.b64decode(audio_b64)
    return any(b != 0 for b in raw)


def _turn_completed_server_frame(
    turn_index: int, user_text: str, agent_text: str
) -> dict[str, typing.Any]:
    return {
        "sessionOutput": {
            "turnIndex": turn_index,
            "text": agent_text,
            "turnCompleted": True,
            "diagnosticInfo": {
                "messages": [
                    {"role": "user", "chunks": [{"transcript": user_text}]},
                    {"role": "Agent", "chunks": [{"text": agent_text}]},
                ]
            },
        }
    }


def _make_sessions(
    *, deployment_id: str | None = None, ws_host: str | None = None
) -> Sessions:
    creds = MagicMock(token="fake-oauth-token")
    with patch("cxas_scrapi.core.sessions.SessionServiceClient"):
        return Sessions(
            app_name=APP,
            deployment_id=deployment_id,
            creds=creds,
            ws_host=ws_host,
        )


def test_witness_audio_conversation_uses_single_websocket() -> None:
    """Audio conversations must run all turns over one persistent WebSocket."""
    connections: list[FakeBidiWebSocketApp] = []
    replies = [
        ("Hello", "Please tell me your PIN."),
        ("My PIN is 4829", "Thank you, verified."),
        ("What is my balance?", "Your balance is 100."),
    ]

    def on_frame(
        ws: FakeBidiWebSocketApp, frame: dict[str, typing.Any]
    ) -> None:
        if not _is_non_silent_audio_frame(frame):
            return
        state = getattr(ws, "_turn_state", 0)
        if state < len(replies):
            user_t, agent_t = replies[state]
            ws._turn_state = state + 1  # type: ignore[attr-defined]
            ws.emit_server_message(
                _turn_completed_server_frame(state + 1, user_t, agent_t)
            )

    def make_ws(
        *args: typing.Any, **kwargs: typing.Any
    ) -> FakeBidiWebSocketApp:
        ws = FakeBidiWebSocketApp(*args, on_client_frame=on_frame, **kwargs)
        connections.append(ws)
        return ws

    check = LiveRedactionCheck(
        APP, POLICY, poll_interval_s=0, skip_playback_wait=True
    )
    check._sessions = _make_sessions()

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.AudioTransformer") as mock_tts_cls,
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        mock_tts_cls.return_value.text_to_speech_bytes.side_effect = (
            lambda text, **kw: {
                "audio_bytes": _non_silent_pcm(len(text)),
                "text": text,
            }
        )
        capture = check.run_conversation(
            ["Hello", "My PIN is 4829", "What is my balance?"],
            variables={"caller_id": "c-1"},
            modality="audio",
            session_id="sess-single-ws",
        )

    assert len(connections) == 1
    assert len(capture.turn_messages) == 3
    assert capture.turn_messages[0][0]["chunks"][0]["transcript"] == "Hello"
    assert (
        capture.turn_messages[1][0]["chunks"][0]["transcript"]
        == "My PIN is 4829"
    )
    assert (
        capture.turn_messages[2][0]["chunks"][0]["transcript"]
        == "What is my balance?"
    )
    # Conversation variables sent only once (on turn 0).
    var_frames = [
        f
        for f in connections[0].sent_frames
        if "variables" in f.get("realtimeInput", {})
    ]
    assert len(var_frames) == 1
    assert var_frames[0]["realtimeInput"]["variables"] == {"caller_id": "c-1"}


def test_witness_script_supports_dtmf_pause_and_hangup_turns() -> None:
    """LiveScriptConversation must preserve DTMF, pause, and hangup turns."""
    conv = LiveScriptConversation.model_validate(
        {
            "name": "dtmf_and_hangup",
            "turns": [
                "Hello",
                {"pause_s": 0.2},
                {"dtmf": "4829", "dtmf_mode": "oob"},
                {
                    "dtmf": "4829",
                    "dtmf_mode": "inband",
                    "close_after_silence_s": 0.2,
                },
                {"text": "My PIN is 4829", "hangup_after_ms": 20},
            ],
        }
    )

    assert conv.turns[0] == "Hello"
    assert isinstance(conv.turns[1], LiveScriptTurn)
    assert conv.turns[1].pause_s == pytest.approx(0.2)
    assert isinstance(conv.turns[2], LiveScriptTurn)
    assert conv.turns[2].dtmf == "4829"
    assert conv.turns[2].dtmf_mode == "oob"
    assert isinstance(conv.turns[3], LiveScriptTurn)
    assert conv.turns[3].dtmf_mode == "inband"
    assert isinstance(conv.turns[4], LiveScriptTurn)
    assert conv.turns[4].hangup_after_ms == 20


def test_audio_script_dtmf_oob_inband_both_pause_and_hangup(
    tmp_path: pathlib.Path,
) -> None:
    """Executes audio_file, pause, OOB DTMF, both DTMF, and hangup on 1 WS."""
    wav_path = tmp_path / "greeting.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(_non_silent_pcm(1, num_samples=1600))

    connections: list[FakeBidiWebSocketApp] = []
    seen_turn = 0

    def on_frame(
        ws: FakeBidiWebSocketApp, frame: dict[str, typing.Any]
    ) -> None:
        nonlocal seen_turn
        ri = frame.get("realtimeInput", {})
        if ri.get("dtmf") == "12":
            seen_turn += 1
            ws.emit_server_message(
                _turn_completed_server_frame(
                    seen_turn, "DTMF 12", "Now enter PIN"
                )
            )
            return
        if ri.get("dtmf") == "4829":
            # Realistic mid-turn hangup: server emits no diagnosticInfo before
            # the client closes the socket, yet persisted history still records
            # the partial turn.
            return
        if _is_non_silent_audio_frame(frame) and seen_turn == 0:
            seen_turn += 1
            ws.emit_server_message(
                _turn_completed_server_frame(seen_turn, "Hello", "Press 12")
            )

    def make_ws(
        *args: typing.Any, **kwargs: typing.Any
    ) -> FakeBidiWebSocketApp:
        ws = FakeBidiWebSocketApp(*args, on_client_frame=on_frame, **kwargs)
        connections.append(ws)
        return ws

    script_path = tmp_path / "voice_script.yaml"
    script_path.write_text(
        yaml.safe_dump(
            {
                "conversations": [
                    {
                        "name": "voice_pin_flow",
                        "turns": [
                            {"audio_file": "greeting.wav"},
                            {"pause_s": 0.2},
                            {"dtmf": "12", "dtmf_mode": "oob"},
                            {
                                "dtmf": "4829",
                                "dtmf_mode": "both",
                                "oob_dtmf_delay_s": 0.0,
                                "hangup_after_ms": 40,
                            },
                        ],
                    }
                ]
            }
        )
    )
    convs = load_live_script(script_path)

    persisted_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {"role": "user", "chunks": [{"transcript": "Hello"}]},
                        {"role": "Agent", "chunks": [{"text": "Press 12"}]},
                    ]
                },
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"transcript": "DTMF 12"}],
                        },
                        {
                            "role": "Agent",
                            "chunks": [{"text": "Now enter PIN"}],
                        },
                    ]
                },
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"transcript": "PIN [REDACTED]"}],
                        }
                    ]
                },
            ]
        },
        persisted_pb,
    )

    check = LiveRedactionCheck(
        APP,
        POLICY,
        poll_interval_s=0,
        ws_host="eu-ces.googleapis.com",
        run_timeout_s=30.0,
        skip_playback_wait=True,
    )
    check._sessions = _make_sessions(ws_host="eu-ces.googleapis.com")
    history = MagicMock()
    history.get_conversation.return_value = MagicMock(_pb=persisted_pb)
    check._history = history

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        report = check.run_script(
            convs, modality=Modality.AUDIO, base_dir=tmp_path
        )

    assert len(connections) == 1
    assert connections[0].url.startswith("wss://eu-ces.googleapis.com/ws/")
    assert report.passed is True
    assert report.count(FindingKind.LEAK) == 0
    assert report.leaves_checked == 5

    # Verify a leak in the persisted partial hangup turn fails the report.
    leaked_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {"role": "user", "chunks": [{"transcript": "Hello"}]},
                        {"role": "Agent", "chunks": [{"text": "Press 12"}]},
                    ]
                },
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"transcript": "DTMF 12"}],
                        },
                        {
                            "role": "Agent",
                            "chunks": [{"text": "Now enter PIN"}],
                        },
                    ]
                },
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"transcript": "PIN 4829"}],
                        }
                    ]
                },
            ]
        },
        leaked_pb,
    )
    history.get_conversation.return_value = MagicMock(_pb=leaked_pb)
    seen_turn = 0
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        leak_report = check.run_script(
            convs, modality=Modality.AUDIO, base_dir=tmp_path
        )
    assert leak_report.passed is False
    assert leak_report.count(FindingKind.LEAK) == 1

    # Verify both OOB DTMF frames and in-band DTMF PCM audio were transmitted.
    oob_dtmfs = [
        f["realtimeInput"]["dtmf"]
        for f in connections[0].sent_frames
        if "dtmf" in f.get("realtimeInput", {})
    ]
    assert oob_dtmfs == ["12", "4829"]

    # Confirm non-silent PCM after OOB "12" carries synthesized DTMF energy.
    dtmf12_idx = next(
        i
        for i, f in enumerate(connections[0].sent_frames)
        if f.get("realtimeInput", {}).get("dtmf") == "12"
    )
    later_audio = b"".join(
        base64.b64decode(f["realtimeInput"]["audio"])
        for f in connections[0].sent_frames[dtmf12_idx + 1 :]
        if f.get("realtimeInput", {}).get("audio")
    )
    samples = np.frombuffer(later_audio, dtype="<i2").astype(np.float64)
    assert np.max(np.abs(samples)) > 5000.0


def test_split_outputs_by_turn_edge_cases() -> None:
    """Preserves turn-0 messages, partial trailing turns, and drops endSession-only noise."""
    outputs = [
        {
            "diagnosticInfo": {
                "messages": [{"role": "user", "chunks": [{"text": "t0"}]}]
            }
        },
        {
            "turnIndex": 1,
            "diagnosticInfo": {
                "messages": [{"role": "user", "chunks": [{"text": "t1-a"}]}]
            },
        },
        {
            "turnIndex": 1,
            "turnCompleted": True,
            "diagnosticInfo": {
                "messages": [{"role": "user", "chunks": [{"text": "t1-final"}]}]
            },
        },
        {"turnIndex": 1, "audio": "AAAA"},
        {
            "turnIndex": 2,
            "diagnosticInfo": {
                "messages": [{"role": "user", "chunks": [{"text": "t2-part"}]}]
            },
        },
        {"endSession": {}},
    ]
    groups = split_outputs_by_turn(outputs)
    assert len(groups) == 3
    turns = response_to_turns_messages({"outputs": outputs})
    assert [t[0]["chunks"][0]["text"] for t in turns] == [
        "t0",
        "t1-final",
        "t2-part",
    ]


def test_split_outputs_merges_post_completed_same_turn_index() -> None:
    """Post-turnCompleted diagnosticInfo with same turnIndex stays in turn 1."""
    outputs = [
        {
            "turnIndex": 1,
            "diagnosticInfo": {
                "messages": [
                    {"role": "user", "chunks": [{"transcript": "PIN 4829"}]}
                ]
            },
        },
        {"turnIndex": 1, "text": "Thanks", "turnCompleted": True},
        {
            "turnIndex": 1,
            "diagnosticInfo": {
                "messages": [
                    {"role": "user", "chunks": [{"transcript": "PIN 4829"}]},
                    {"role": "Agent", "chunks": [{"text": "Thanks"}]},
                ]
            },
        },
        {
            "turnIndex": 2,
            "text": "Done",
            "turnCompleted": True,
            "diagnosticInfo": {
                "messages": [
                    {"role": "user", "chunks": [{"transcript": "Balance?"}]},
                    {"role": "Agent", "chunks": [{"text": "Done"}]},
                ]
            },
        },
    ]
    groups = split_outputs_by_turn(outputs)
    assert len(groups) == 2
    turns = response_to_turns_messages({"outputs": outputs})
    assert len(turns) == 2
    assert len(turns[0]) == 2
    assert turns[0][1]["chunks"][0]["text"] == "Thanks"
    assert turns[1][0]["chunks"][0]["transcript"] == "Balance?"

    # Unindexed turns delimited only by turnCompleted still split cleanly.
    unindexed = [
        {
            "turnCompleted": True,
            "diagnosticInfo": {
                "messages": [{"role": "user", "chunks": [{"text": "a"}]}]
            },
        },
        {
            "turnCompleted": True,
            "diagnosticInfo": {
                "messages": [{"role": "user", "chunks": [{"text": "b"}]}]
            },
        },
    ]
    assert len(response_to_turns_messages({"outputs": unindexed})) == 2


def test_text_modality_backwards_compat_and_audio_only_guards() -> None:
    """Text modality preserves per-turn Sessions.run and rejects audio-only directives."""
    check = LiveRedactionCheck(APP, POLICY, poll_interval_s=0)
    sessions = MagicMock()
    sessions.run.side_effect = [
        {
            "outputs": [
                {
                    "diagnosticInfo": {
                        "messages": [
                            {"role": "user", "chunks": [{"text": "hi"}]}
                        ]
                    }
                }
            ]
        },
        {
            "outputs": [
                {
                    "diagnosticInfo": {
                        "messages": [
                            {"role": "user", "chunks": [{"text": "4829"}]}
                        ]
                    }
                }
            ]
        },
    ]
    check._sessions = sessions

    capture = check.run_conversation(
        [
            {"user": "hi"},
            {"pause_s": 0.0},
            {"dtmf": "4829", "dtmf_mode": "oob"},
        ],
        variables={"caller": "1"},
        modality=Modality.TEXT,
        session_id="s-text",
    )
    assert len(capture.turn_messages) == 2
    first, second = sessions.run.call_args_list
    assert first.kwargs == {
        "session_id": "s-text",
        "modality": "text",
        "variables": {"caller": "1"},
        "text": "hi",
    }
    assert second.kwargs == {
        "session_id": "s-text",
        "modality": "text",
        "dtmf": "4829",
    }

    for audio_only_turn in (
        {"dtmf": "4829", "dtmf_mode": "inband"},
        {"dtmf": "4829", "dtmf_mode": "both"},
        {"text": "bye", "hangup_after_ms": 100},
        {"hangup": True},
        {"audio": b"\x00\x00"},
        {"text": "bye", "close_after_silence_s": 1.0},
    ):
        with pytest.raises(ValueError, match="modality='audio'"):
            check.run_conversation([audio_only_turn], modality="text")


@pytest.mark.parametrize(
    "bad_turn",
    [
        {},
        {"unknown_key": "x"},
        {"user": "a", "text": "b"},
        {"pause_s": 1.0, "text": "a"},
        {"pause_s": -1.0},
        {"dtmf": "12Z4"},
        {"text": "hi", "hangup": True, "close_after_silence_s": 2.0},
        {"audio": b"\x00\x00", "audio_file": "x.wav"},
        {"audio": b"\x01\x02\x03"},
        {"pause_s": float("nan")},
        {"pause_s": float("inf")},
        {"text": "hi", "hangup_after_ms": float("nan")},
        {"text": "hi", "close_after_silence_s": float("inf")},
        {"text": "hi", "dtmf": "1", "oob_dtmf_delay_s": float("nan")},
    ],
)
def test_live_script_turn_validation_rejects_invalid_inputs(
    bad_turn: dict[str, typing.Any],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        LiveScriptConversation.model_validate(
            {"name": "bad", "turns": [bad_turn]}
        )


def test_script_compiler_preserves_event_locale_and_pause_variables() -> None:
    """Preserves event on audio/DTMF turns, per-turn locale in TTS, and pause vars."""
    connections: list[FakeBidiWebSocketApp] = []
    seen_voice_configs: list[dict[str, typing.Any] | None] = []

    def on_frame(
        ws: FakeBidiWebSocketApp, frame: dict[str, typing.Any]
    ) -> None:
        ri = frame.get("realtimeInput", {})
        if ri.get("dtmf") == "4829":
            ws.emit_server_message(
                _turn_completed_server_frame(2, "4829", "Verified")
            )
        elif _is_non_silent_audio_frame(frame):
            ws.emit_server_message(
                _turn_completed_server_frame(1, "Hallo", "Bitte PIN")
            )

    check = LiveRedactionCheck(
        APP, POLICY, poll_interval_s=0, skip_playback_wait=True
    )
    check._sessions = _make_sessions()

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: (
                connections.append(
                    FakeBidiWebSocketApp(*a, on_client_frame=on_frame, **kw)
                )
                or connections[-1]
            ),
        ),
        patch("cxas_scrapi.core.sessions.AudioTransformer") as mock_tts_cls,
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        mock_tts_cls.return_value.text_to_speech_bytes.side_effect = (
            lambda text, **kw: (
                seen_voice_configs.append(kw.get("voice_config"))
                or {"audio_bytes": _non_silent_pcm(1), "text": text}
            )
        )
        capture = check.run_conversation(
            [
                {
                    "text": "Hallo",
                    "event": "WELCOME",
                    "variables": {"locale": "de-DE"},
                },
                {"dtmf": "4829", "dtmf_mode": "oob", "event": "PIN_READY"},
            ],
            modality="audio",
            session_id="s-ev-loc",
        )

    assert len(connections) == 1
    assert len(capture.turn_messages) == 2
    assert seen_voice_configs == [{"language_code": "de-DE"}]
    events_sent = [
        f["realtimeInput"]["event"]
        for f in connections[0].sent_frames
        if "event" in f.get("realtimeInput", {})
    ]
    assert events_sent == [{"event": "WELCOME"}, {"event": "PIN_READY"}]

    # Text mode carries pause_s variables onto the next turn (and flushes trailing).
    text_check = LiveRedactionCheck(APP, POLICY, poll_interval_s=0)
    sessions = MagicMock()
    sessions.run.return_value = {
        "outputs": [
            {
                "diagnosticInfo": {
                    "messages": [{"role": "user", "chunks": [{"text": "hi"}]}]
                }
            }
        ]
    }
    text_check._sessions = sessions
    text_check.run_conversation(
        [
            {"pause_s": 0.0, "variables": {"from_pause": "yes"}},
            "Hello",
            {"pause_s": 0.0, "variables": {"trailing": "1"}},
        ],
        variables={"conv_var": "1"},
        modality="text",
        session_id="s-pause-vars",
    )
    assert sessions.run.call_count == 2
    assert sessions.run.call_args_list[0].kwargs["variables"] == {
        "conv_var": "1",
        "from_pause": "yes",
    }
    assert sessions.run.call_args_list[1].kwargs["variables"] == {
        "trailing": "1"
    }

    # Conversation-level and LiveRedactionCheck non-finite timeout guards.
    with pytest.raises(pydantic.ValidationError):
        LiveScriptConversation.model_validate(
            {"name": "bad", "turns": ["hi"], "run_timeout_s": float("nan")}
        )
    with pytest.raises(ValueError, match="run_timeout_s"):
        LiveRedactionCheck(APP, POLICY, run_timeout_s=float("inf"))


def test_audio_close_after_silence_preserves_oob_dtmf_and_event() -> None:
    """Audio redaction turns with close_after_silence_s emit OOB DTMF/events."""
    connections: list[FakeBidiWebSocketApp] = []
    check = LiveRedactionCheck(
        APP, POLICY, poll_interval_s=0, skip_playback_wait=True
    )
    check._sessions = _make_sessions()

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: (
                connections.append(FakeBidiWebSocketApp(*a, **kw))
                or connections[-1]
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        check.run_conversation(
            [
                {
                    "dtmf": "4829",
                    "dtmf_mode": "oob",
                    "close_after_silence_s": 0.2,
                }
            ],
            modality="audio",
            session_id="s-oob-sil",
        )
        check.run_conversation(
            [{"event": "WELCOME", "close_after_silence_s": 0.2}],
            modality="audio",
            session_id="s-ev-sil",
        )

    dtmfs = [
        f["realtimeInput"]["dtmf"]
        for f in connections[0].sent_frames
        if "dtmf" in f.get("realtimeInput", {})
    ]
    events = [
        f["realtimeInput"]["event"]
        for f in connections[1].sent_frames
        if "event" in f.get("realtimeInput", {})
    ]
    assert dtmfs == ["4829"]
    assert events == [{"event": "WELCOME"}]


def test_cli_live_plumbs_ws_host_and_run_timeout(
    tmp_path: pathlib.Path,
) -> None:
    args = get_parser().parse_args(
        [
            "redaction",
            "live",
            "--app-name",
            APP,
            "--script",
            "s.yaml",
            "--modality",
            "audio",
            "--ws-host",
            "eu-ces.googleapis.com",
            "--run-timeout",
            "180",
        ]
    )
    assert args.ws_host == "eu-ces.googleapis.com"
    assert args.run_timeout == 180.0

    policy_file = tmp_path / "redaction_policy.yaml"
    policy_file.write_text(yaml.safe_dump(POLICY.model_dump(mode="json")))
    script_file = tmp_path / "s.yaml"
    script_file.write_text(
        yaml.safe_dump({"conversations": [{"name": "c1", "turns": ["hi"]}]})
    )
    args.policy = str(policy_file)
    args.script = str(script_file)

    with patch("cxas_scrapi.redaction.LiveRedactionCheck") as check_cls:
        check_cls.return_value.run_script.return_value = MagicMock(
            passed=True,
            mode="live",
            sources=["c1"],
            findings=[],
            stats={},
            metadata={},
            policy=POLICY,
        )
        with patch("cxas_scrapi.redaction.report.print_report"):
            redaction_cli.redaction_live(args)

    assert check_cls.call_args.kwargs["ws_host"] == "eu-ces.googleapis.com"
    assert check_cls.call_args.kwargs["run_timeout_s"] == 180.0


def test_speech_plus_inband_dtmf_overlay_streams_combined_audio() -> None:
    """Combining text + dtmf (inband) overlays synthesized DTMF onto TTS PCM."""
    connections: list[FakeBidiWebSocketApp] = []

    def make_ws(
        *args: typing.Any, **kwargs: typing.Any
    ) -> FakeBidiWebSocketApp:
        ws = FakeBidiWebSocketApp(*args, **kwargs)
        connections.append(ws)
        return ws

    speech_pcm = _non_silent_pcm(2, num_samples=1600)
    check = LiveRedactionCheck(
        APP, POLICY, poll_interval_s=0, skip_playback_wait=True
    )
    check._sessions = _make_sessions()

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.AudioTransformer") as mock_tts_cls,
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        mock_tts_cls.return_value.text_to_speech_bytes.return_value = {
            "audio_bytes": speech_pcm,
            "text": "My PIN is 4829",
        }
        check.run_conversation(
            [
                {
                    "text": "My PIN is 4829",
                    "dtmf": "4829",
                    "dtmf_mode": "inband",
                    "close_after_silence_s": 0.1,
                }
            ],
            modality="audio",
            session_id="sess-overlay",
        )

    assert len(connections) == 1
    sent_audio = b"".join(
        base64.b64decode(f["realtimeInput"]["audio"])
        for f in connections[0].sent_frames
        if f.get("realtimeInput", {}).get("audio")
    )
    # Overlaid PCM must differ from raw speech alone and be at least as long as
    # the synthesized 4-digit DTMF waveform.
    assert speech_pcm not in sent_audio
    assert len(sent_audio) > len(speech_pcm)


def test_compile_audio_turns_persists_turn_and_pause_locale_over_conv_vc() -> (
    None
):
    """Turn and pause locale updates override conv voice_config and persist."""
    # Case 1: pause_s turn updates locale over conversation voice_config.
    seen_pause: list[tuple[str, dict[str, typing.Any] | None]] = []
    compile_audio_turns(
        [
            LiveScriptTurn.model_validate(
                {"pause_s": 0.1, "variables": {"locale": "de-DE"}}
            ),
            LiveScriptTurn.model_validate({"text": "Hallo Welt"}),
        ],
        tts_fn=lambda text, vc: (
            seen_pause.append((text, vc)) or _non_silent_pcm(1, 160)
        ),
        voice_config={"language_code": "en-US"},
    )
    assert seen_pause == [("Hallo Welt", {"language_code": "de-DE"})]

    # Case 2: turn 1 switches locale, turn 2 retains it, turn 3 explicit
    # voice_config overrides only turn 3, turn 4 resumes the turn locale.
    seen_switch: list[tuple[str, dict[str, typing.Any] | None]] = []
    compile_audio_turns(
        [
            LiveScriptTurn.model_validate(
                {"text": "Hallo", "variables": {"locale": "de-DE"}}
            ),
            LiveScriptTurn.model_validate({"text": "Kontostand bitte"}),
            LiveScriptTurn.model_validate(
                {"text": "Hola", "voice_config": {"language_code": "es-ES"}}
            ),
            LiveScriptTurn.model_validate({"text": "Danke"}),
        ],
        tts_fn=lambda text, vc: (
            seen_switch.append((text, vc)) or _non_silent_pcm(1, 160)
        ),
        voice_config={"language_code": "en-US"},
    )
    assert [vc["language_code"] for _, vc in seen_switch if vc] == [
        "de-DE",
        "de-DE",
        "es-ES",
        "de-DE",
    ]

    # Case 3: conversation voice_config still beats conversation variables
    # when no turn overrides locale.
    seen_conv: list[tuple[str, dict[str, typing.Any] | None]] = []
    compile_audio_turns(
        [LiveScriptTurn.model_validate({"text": "Hello"})],
        tts_fn=lambda text, vc: (
            seen_conv.append((text, vc)) or _non_silent_pcm(1, 160)
        ),
        variables={"locale": "de-DE"},
        voice_config={"language_code": "en-US"},
    )
    assert seen_conv == [("Hello", {"language_code": "en-US"})]


def test_single_turn_hangup_waits_for_persisted_turn_and_catches_leaks() -> (
    None
):
    """Single-turn hangup with zero live diagnosticInfo still scans persisted turns."""
    check = LiveRedactionCheck(APP, POLICY, poll_interval_s=0)
    check._sessions = _make_sessions()
    history = MagicMock()
    check._history = history

    # 1. Server sends zero diagnosticInfo before immediate hangup.
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: FakeBidiWebSocketApp(*a, **kw),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        capture = check.run_conversation(
            [{"dtmf": "4829", "dtmf_mode": "inband", "hangup": True}],
            modality="audio",
            session_id="s-hangup-only",
        )
    assert capture.turn_messages == []
    assert capture.expected_turns == 1

    # Persisted history arrives on the 2nd poll with an unredacted PIN leak.
    empty_pb = ces_types.Conversation()._pb
    leaked_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {"role": "user", "chunks": [{"transcript": "PIN 4829"}]}
                    ]
                }
            ]
        },
        leaked_pb,
    )
    history.get_conversation.side_effect = [
        MagicMock(_pb=empty_pb),
        MagicMock(_pb=leaked_pb),
    ]
    report = check.check_capture(capture)
    assert history.get_conversation.call_count == 2
    assert report.passed is False
    assert report.count(FindingKind.LEAK) == 1

    # Partial digit leak on a persisted-only aborted turn is also caught.
    card_policy = RedactionPolicy.model_validate(
        {
            "version": 1,
            "categories": [
                {
                    "id": "card",
                    "action": "must_redact",
                    "match": "digits",
                    "values": ["4111222233334444"],
                }
            ],
        }
    )
    partial_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"transcript": "Card [X] 41112222"}],
                        }
                    ]
                }
            ]
        },
        partial_pb,
    )
    history.get_conversation.side_effect = None
    history.get_conversation.return_value = MagicMock(_pb=partial_pb)
    partial_report = check.check_capture(capture, policy=card_policy)
    assert partial_report.passed is False
    assert partial_report.count(FindingKind.PARTIAL_LEAK) == 1

    # Verify benign unmarked digits, allowed trailing digits, and key+value
    # dedup do not false-positive or double-count on persisted-only leaves.
    benign_policy = RedactionPolicy.model_validate(
        {
            "version": 1,
            "categories": [
                {
                    "id": "routing",
                    "action": "must_redact",
                    "match": "digits",
                    "values": ["021000021"],
                },
                {
                    "id": "card",
                    "action": "must_redact",
                    "match": "digits",
                    "keys": ["card_number"],
                    "values": ["4111 1111 1111 1111"],
                    "allow_last": 4,
                },
            ],
        }
    )
    benign_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {
                            "role": "Agent",
                            "chunks": [
                                {"text": "Your limit is $1000"},
                                {"updatedVariables": {"card_number": "1111"}},
                            ],
                        }
                    ]
                }
            ]
        },
        benign_pb,
    )
    history.get_conversation.return_value = MagicMock(_pb=benign_pb)
    benign_report = check.check_capture(capture, policy=benign_policy)
    assert benign_report.passed is True
    assert benign_report.count(FindingKind.LEAK) == 0
    assert benign_report.count(FindingKind.PARTIAL_LEAK) == 0

    # Key-matched unmarked partial card must report once (not LEAK + PARTIAL).
    key_partial_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [
                                {
                                    "updatedVariables": {
                                        "card_number": "4111 1111 1111"
                                    }
                                }
                            ],
                        }
                    ]
                }
            ]
        },
        key_partial_pb,
    )
    history.get_conversation.return_value = MagicMock(_pb=key_partial_pb)
    kp_report = check.check_capture(capture, policy=benign_policy)
    assert kp_report.passed is False
    assert kp_report.count(FindingKind.LEAK) == 1
    assert kp_report.count(FindingKind.PARTIAL_LEAK) == 0

    # Redacted persisted turn (including masked key-matched variable) passes.
    clean_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [
                                {"transcript": "PIN [REDACTED]"},
                                {"updatedVariables": {"pin": "[REDACTED]"}},
                            ],
                        }
                    ]
                }
            ]
        },
        clean_pb,
    )
    history.get_conversation.return_value = MagicMock(_pb=clean_pb)
    clean_report = check.check_capture(capture)
    assert clean_report.passed is True
    assert clean_report.count(FindingKind.LEAK) == 0


def test_response_to_turns_messages_preserves_empty_turn_alignment() -> None:
    """Empty turn without diagnosticInfo must not shift Turn 2 onto Turn 1."""
    outputs = [
        {"turnIndex": 1, "text": "Greeting", "turnCompleted": True},
        {
            "turnIndex": 2,
            "turnCompleted": True,
            "diagnosticInfo": {
                "messages": [
                    {"role": "user", "chunks": [{"transcript": "PIN 4829"}]}
                ]
            },
        },
        {"endSession": {}},
    ]
    turns = response_to_turns_messages({"outputs": outputs})
    assert len(turns) == 2
    assert turns[0] == []
    assert turns[1][0]["chunks"][0]["transcript"] == "PIN 4829"

    persisted_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {
                    "messages": [
                        {"role": "Agent", "chunks": [{"text": "Greeting"}]}
                    ]
                },
                {
                    "messages": [
                        {"role": "user", "chunks": [{"transcript": "PIN 4829"}]}
                    ]
                },
            ]
        },
        persisted_pb,
    )
    check = LiveRedactionCheck(APP, POLICY, poll_interval_s=0)
    history = MagicMock()
    history.get_conversation.return_value = MagicMock(_pb=persisted_pb)
    check._history = history
    report = check.check_capture(
        LiveSessionCapture("s-align", turn_messages=turns)
    )
    assert report.passed is False
    assert report.count(FindingKind.LEAK) == 1


def test_audio_default_skip_playback_wait_and_scaled_timeout_and_cli_precedence() -> (
    None
):
    """Audio keeps playback pacing, scales multi-turn timeout, CLI wins over YAML."""
    default_check = LiveRedactionCheck(APP, POLICY, poll_interval_s=0)
    assert default_check.skip_playback_wait is False

    mock_sessions = MagicMock()
    mock_sessions.deployment_id = None
    mock_sessions.async_bidi_run_session.return_value = {"outputs": []}
    default_check._sessions = mock_sessions

    with patch.object(
        default_check, "_synthesize_speech", return_value=_non_silent_pcm(1)
    ):
        default_check.run_conversation(
            ["t1", "t2", "t3", "t4", "t5", "t6"],
            modality="audio",
            session_id="s-6turns",
        )
    kwargs = mock_sessions.async_bidi_run_session.call_args.kwargs
    assert kwargs["skip_playback_wait"] is False
    assert kwargs["run_timeout_s"] == 720.0

    # CLI/check run_timeout_s must override per-conversation YAML run_timeout_s.
    cli_check = LiveRedactionCheck(
        APP, POLICY, poll_interval_s=0, run_timeout_s=300.0
    )
    cli_check._sessions = mock_sessions
    history = MagicMock()
    persisted_pb = ces_types.Conversation()._pb
    json_format.ParseDict(
        {
            "turns": [
                {"messages": [{"role": "user", "chunks": [{"text": "hi"}]}]}
            ]
        },
        persisted_pb,
    )
    history.get_conversation.return_value = MagicMock(_pb=persisted_pb)
    cli_check._history = history

    conv = LiveScriptConversation.model_validate(
        {"name": "c1", "turns": ["hi"], "run_timeout_s": 45.0}
    )
    with patch.object(
        cli_check, "_synthesize_speech", return_value=_non_silent_pcm(1)
    ):
        cli_check.run_script([conv], modality="audio")
    assert (
        mock_sessions.async_bidi_run_session.call_args.kwargs["run_timeout_s"]
        == 300.0
    )

    # Without check-level run_timeout_s, conversation YAML timeout applies.
    default_check._history = history
    with patch.object(
        default_check, "_synthesize_speech", return_value=_non_silent_pcm(1)
    ):
        default_check.run_script([conv], modality="audio")
    assert (
        mock_sessions.async_bidi_run_session.call_args.kwargs["run_timeout_s"]
        == 45.0
    )


def test_script_rejects_string_audio_and_noop_directive_combinations() -> None:
    """LiveScriptTurn rejects str audio and directives dropped at compile time."""
    with pytest.raises(pydantic.ValidationError, match="audio_file"):
        LiveScriptTurn.model_validate({"audio": "greeting.wav"})

    with pytest.raises(pydantic.ValidationError, match="not both"):
        LiveScriptTurn.model_validate(
            {"text": "hi", "audio_file": "greeting.wav"}
        )

    with pytest.raises(pydantic.ValidationError, match="dtmf_mode"):
        LiveScriptTurn.model_validate({"dtmf": "4829", "dtmf_alaw": True})

    with pytest.raises(pydantic.ValidationError, match="dtmf_mode"):
        LiveScriptTurn.model_validate({"dtmf": "4829", "dtmf_tone_ms": 100})

    with pytest.raises(pydantic.ValidationError, match="oob_dtmf_delay_s"):
        LiveScriptTurn.model_validate(
            {"dtmf": "4829", "dtmf_mode": "oob", "oob_dtmf_delay_s": 0.2}
        )

    with pytest.raises(pydantic.ValidationError, match="dtmf_mode"):
        LiveScriptTurn.model_validate({"text": "hi", "dtmf_mode": "inband"})

    with pytest.raises(pydantic.ValidationError, match="dtmf_mode"):
        LiveScriptTurn.model_validate({"pause_s": 0.5, "dtmf_alaw": True})

    # Pydantic model_dump / model_dump_json round-tripping must work cleanly.
    conv = LiveScriptConversation.model_validate(
        {
            "name": "rt",
            "turns": [
                {"text": "hello"},
                {"pause_s": 0.2},
                {"dtmf": "12", "dtmf_mode": "oob"},
                {"dtmf": "4829", "dtmf_mode": "inband", "dtmf_alaw": True},
            ],
        }
    )
    assert LiveScriptConversation.model_validate(conv.model_dump()) == conv
    for turn in conv.turns:
        if isinstance(turn, LiveScriptTurn):
            assert (
                LiveScriptTurn.model_validate_json(turn.model_dump_json())
                == turn
            )

    # Trailing turns after hangup/close_after_silence_s must not invoke TTS.
    tts_calls: list[str] = []
    compiled = compile_audio_turns(
        [
            LiveScriptTurn.model_validate(
                {"text": "first", "hangup_after_ms": 50}
            ),
            LiveScriptTurn.model_validate({"text": "unreachable"}),
        ],
        tts_fn=lambda text, _vc: (
            tts_calls.append(text) or _non_silent_pcm(1, 160)
        ),
    )
    assert len(compiled) == 1
    assert tts_calls == ["first"]


def test_voice_config_merge_falsy_locale_and_dtmf_param_forwarding() -> None:
    """voice_config merges check+conv dicts, falsy locale falls back, DTMF forwards."""
    check = LiveRedactionCheck(
        APP,
        POLICY,
        poll_interval_s=0,
        voice_config={"voice_name": "en-US-Studio-O"},
    )
    mock_sessions = MagicMock()
    mock_sessions.deployment_id = None
    mock_sessions.creds = MagicMock()
    mock_sessions.project_id = "p"
    mock_sessions.async_bidi_run_session.return_value = {"outputs": []}
    check._sessions = mock_sessions

    captured_vcs: list[dict[str, typing.Any]] = []
    with patch("cxas_scrapi.core.sessions.AudioTransformer") as mock_tts_cls:
        mock_tts_cls.return_value.text_to_speech_bytes.side_effect = (
            lambda **kw: (
                captured_vcs.append(dict(kw["voice_config"]))
                or {"audio_bytes": _non_silent_pcm(1)}
            )
        )
        check.run_conversation(
            ["Hello"],
            variables={"locale": None},
            modality="audio",
            voice_config={"speaking_rate": 1.1},
            session_id="s-vc-merge",
        )
        check.run_conversation(
            ["Empty locale"],
            variables={"locale": ""},
            modality="audio",
            session_id="s-empty-locale",
        )

    assert captured_vcs[0] == {
        "voice_name": "en-US-Studio-O",
        "speaking_rate": 1.1,
        "language_code": "en-US",
    }
    assert captured_vcs[1] == {
        "voice_name": "en-US-Studio-O",
        "language_code": "en-US",
    }

    # Verify dtmf_alaw, dtmf_tone_ms, and dtmf_gap_ms forward to synthesize_dtmf_pcm.
    with patch(
        "cxas_scrapi.redaction.script.synthesize_dtmf_pcm",
        return_value=_non_silent_pcm(1, 160),
    ) as mock_synth:
        compile_audio_turns(
            [
                LiveScriptTurn.model_validate(
                    {
                        "dtmf": "4829",
                        "dtmf_mode": "inband",
                        "dtmf_tone_ms": 110,
                        "dtmf_gap_ms": 40,
                        "dtmf_alaw": True,
                    }
                )
            ],
            tts_fn=lambda _t, _vc: b"",
        )
    mock_synth.assert_called_once_with(
        "4829", tone_ms=110, gap_ms=40, alaw=True
    )
