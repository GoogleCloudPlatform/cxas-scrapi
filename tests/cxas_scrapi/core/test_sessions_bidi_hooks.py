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

"""Adversarial & unit tests for BidiSessionHandler streaming lifecycle hooks."""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import ipaddress
import json
import queue
import socket
import ssl
import struct
import threading
import time
import typing
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import websocket

from cxas_scrapi.core.sessions import (
    AUDIO_CHUNK_SIZE,
    BIDI_SESSION_URI,
    BidiInteractiveSession,
    BidiSessionError,
    BidiSessionHandler,
    ScrapiRunSessionResponse,
    Sessions,
)

if typing.TYPE_CHECKING:
    import pathlib

APP = "projects/p/locations/eu/apps/a"
SESSION_CFG = {
    "session": f"{APP}/sessions/s1",
    "input_audio_config": {
        "audio_encoding": "LINEAR16",
        "sample_rate_hertz": 16000,
    },
    "output_audio_config": {
        "audio_encoding": "LINEAR16",
        "sample_rate_hertz": 16000,
    },
}


class ScriptedFakeWS:
    """Thread-safe fake WebSocketApp that drives BidiSessionHandler callbacks."""

    def __init__(
        self,
        url: str,
        header: dict[str, typing.Any] | None = None,
        on_open: typing.Callable[..., typing.Any] | None = None,
        on_message: typing.Callable[..., typing.Any] | None = None,
        on_error: typing.Callable[..., typing.Any] | None = None,
        on_close: typing.Callable[..., typing.Any] | None = None,
        *,
        on_frame: typing.Callable[[ScriptedFakeWS, dict[str, typing.Any]], None]
        | None = None,
        close_code_on_client_close: int | None = 1005,
        error_on_client_close: BaseException | None = None,
    ) -> None:
        self.url = url
        self.header = header or {}
        self.on_open = on_open
        self.on_message = on_message
        self.on_error = on_error
        self.on_close = on_close
        self._on_frame = on_frame
        self._close_code_on_client_close = close_code_on_client_close
        self._error_on_client_close = error_on_client_close

        self.sock = SimpleNamespace(connected=True)
        self.sent_frames: list[dict[str, typing.Any]] = []
        self._lock = threading.Lock()
        self.closed = threading.Event()
        self._close_code: int | None = 1000
        self._close_reason: str | None = ""

    def run_forever(self, **kwargs: typing.Any) -> None:
        if self.on_open:
            self.on_open(self)
        self.closed.wait(timeout=10.0)
        self.sock.connected = False
        if self.on_close:
            self.on_close(self, self._close_code, self._close_reason)

    def send(self, raw: str) -> None:
        frame = json.loads(raw)
        with self._lock:
            self.sent_frames.append(frame)
        if self._on_frame is not None and not self.closed.is_set():
            self._on_frame(self, frame)

    def emit(self, payload: dict[str, typing.Any]) -> None:
        if self.on_message and not self.closed.is_set():
            self.on_message(self, json.dumps(payload))

    def fail_from_server(
        self,
        *,
        code: int | None = None,
        reason: str | None = None,
        error: typing.Any = None,
    ) -> None:
        self.sock.connected = False
        if error is not None and self.on_error:
            self.on_error(self, error)
        self._close_code = code
        self._close_reason = reason
        self.closed.set()

    def close(self) -> None:
        if self.closed.is_set():
            return
        self.sock.connected = False
        if self._error_on_client_close is not None and self.on_error:
            self.on_error(self, self._error_on_client_close)
        self._close_code = self._close_code_on_client_close
        self._close_reason = ""
        self.closed.set()


def _pcm_chunks_from_frames(
    frames: list[dict[str, typing.Any]],
) -> list[bytes]:
    out: list[bytes] = []
    for f in frames:
        audio_b64 = f.get("realtimeInput", {}).get("audio")
        if audio_b64:
            out.append(base64.b64decode(audio_b64))
    return out


def test_ws_host_validation_and_plumbing() -> None:
    default_h = BidiSessionHandler(
        location="eu", token="t", config=SESSION_CFG, inputs=[]
    )
    assert default_h.uri == BIDI_SESSION_URI + "eu"

    custom_h = BidiSessionHandler(
        location="eu",
        token="t",
        config=SESSION_CFG,
        inputs=[],
        ws_host="https://eu-ces.googleapis.com/",
    )
    assert custom_h.uri == (
        "wss://eu-ces.googleapis.com/ws/"
        "google.cloud.ces.v1.SessionService/BidiRunSession/locations/eu"
    )

    port_h = BidiSessionHandler(
        location="us",
        token="t",
        config=SESSION_CFG,
        inputs=[],
        ws_host="wss://localhost:8443",
    )
    assert port_h.uri.startswith("wss://localhost:8443/ws/")

    for bad_host in (
        "",
        "evil.com/path",
        "user@host",
        "a..b",
        "bad-.com",
        "-bad.com",
        "a.-b.com",
        "host:99999",
    ):
        with pytest.raises(ValueError, match="Invalid WebSocket"):
            BidiSessionHandler(
                location="us",
                token="t",
                config=SESSION_CFG,
                inputs=[],
                ws_host=bad_host,
            )

    with pytest.raises(ValueError, match="run_timeout_s"):
        BidiSessionHandler(
            location="us", token="t", config=SESSION_CFG, run_timeout_s=0
        )
    with pytest.raises(ValueError, match="required_audio_sends"):
        BidiSessionHandler(
            location="us",
            token="t",
            config=SESSION_CFG,
            required_audio_sends=-1,
        )

    with (
        patch("cxas_scrapi.core.sessions.SessionServiceClient"),
        patch("cxas_scrapi.core.sessions.Sessions._check_audio_requirements"),
    ):
        sessions = Sessions(
            app_name=APP,
            creds=MagicMock(token="tok"),
            ws_host="eu-ces.googleapis.com",
        )
        interactive = sessions.create_interactive_session("s1")
        assert interactive.handler.uri == (
            "wss://eu-ces.googleapis.com/ws/"
            "google.cloud.ces.v1.SessionService/BidiRunSession/locations/eu"
        )


def test_run_timeout_raises_even_when_earlier_turn_produced_outputs() -> None:
    """Timeout on turn 2 must raise BidiSessionError despite turn 1 outputs."""
    turn1_done = False

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        nonlocal turn1_done
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if (
            audio_b64
            and any(b != 0 for b in base64.b64decode(audio_b64))
            and not turn1_done
        ):
            turn1_done = True
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "Turn 1 reply",
                        "turnCompleted": True,
                    }
                }
            )
            # Turn 2 intentionally never receives turnCompleted (server stalls).

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x10\x00" * 1600}},
            {"audio": {"audio": b"\x20\x00" * 1600}},
        ],
        skip_playback_wait=True,
        run_timeout_s=0.15,
    )

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: ScriptedFakeWS(
                *a, on_frame=on_frame, **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        pytest.raises(BidiSessionError, match="timed out"),
    ):
        handler.run()

    assert len(handler.outputs) == 1


def test_hangup_captures_partial_turn_and_stops_remaining_turns() -> None:
    """Mid-turn hangup preserves partial outputs and skips later turns."""
    sent_ws: list[ScriptedFakeWS] = []
    audio_turns_seen = 0

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        nonlocal audio_turns_seen
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if not audio_b64:
            return
        raw = base64.b64decode(audio_b64)
        if not any(b != 0 for b in raw):
            return
        audio_turns_seen += 1
        if audio_turns_seen == 1:
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "Enter PIN",
                        "turnCompleted": True,
                    }
                }
            )
        elif audio_turns_seen == 2:
            # Emit partial turn WITHOUT turnCompleted during hangup window.
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 2,
                        "text": "Partial reply",
                        "diagnosticInfo": {
                            "messages": [
                                {
                                    "role": "user",
                                    "chunks": [{"transcript": "4829"}],
                                }
                            ]
                        },
                    }
                }
            )

    def make_ws(*a: typing.Any, **kw: typing.Any) -> ScriptedFakeWS:
        ws = ScriptedFakeWS(
            *a,
            on_frame=on_frame,
            close_code_on_client_close=1006,
            error_on_client_close=websocket.WebSocketConnectionClosedException(
                "client closed"
            ),
            **kw,
        )
        sent_ws.append(ws)
        return ws

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x11\x00" * 1600}},
            {"audio": {"audio": b"\x22\x00" * 1600}, "hangup_after_ms": 25},
            {"audio": {"audio": b"\x33\x00" * 1600}},  # Must never be sent
        ],
        skip_playback_wait=True,
    )

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        resp = handler.run()

    assert len(resp.outputs) == 2
    assert resp.outputs[0].turn_index == 1
    assert resp.outputs[1].turn_index == 2
    assert resp.outputs[1].turn_completed is False
    # Turn 3 marker bytes (0x33) must never appear on the wire.
    chunks = _pcm_chunks_from_frames(sent_ws[0].sent_frames)
    assert all(b"\x33\x00" not in chunk for chunk in chunks)


def test_server_crash_before_hangup_is_not_masked_as_client_close() -> None:
    """A 1011 server crash during hangup delay must still raise BidiSessionError."""

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and any(b != 0 for b in base64.b64decode(audio_b64)):
            # Crash before the 500ms hangup delay elapses.
            threading.Timer(
                0.02,
                lambda: ws.fail_from_server(
                    code=1011,
                    reason="[ORIGINAL ERROR] generic::internal: backend crash",
                ),
            ).start()

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x11\x00" * 1600}, "hangup_after_ms": 500}
        ],
        skip_playback_wait=True,
    )

    start = time.monotonic()
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: ScriptedFakeWS(
                *a, on_frame=on_frame, **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        pytest.raises(BidiSessionError, match="1011") as exc_info,
    ):
        handler.run()

    elapsed = time.monotonic() - start
    assert exc_info.value.close_status_code == 1011
    assert exc_info.value.server_error_kind == "internal"
    # Must wake immediately on server crash rather than sleeping the full 500ms.
    assert elapsed < 0.35


def test_abnf_close_frame_in_on_error_decodes_status_and_reason() -> None:
    """websocket-client 1.9.0 delivers ABNF.OPCODE_CLOSE to on_error before on_close(None, None)."""
    abnf_1011 = websocket.ABNF(
        opcode=websocket.ABNF.OPCODE_CLOSE,
        data=struct.pack("!H", 1011)
        + b"[ORIGINAL ERROR] generic::resource_exhausted: quota trace_id=tr-42",
    )

    def on_frame_crash(
        ws: ScriptedFakeWS, frame: dict[str, typing.Any]
    ) -> None:
        if "config" in frame:
            ws.fail_from_server(code=None, reason=None, error=abnf_1011)

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"audio": {"audio": b"\x11\x00" * 1600}}],
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: ScriptedFakeWS(
                *a, on_frame=on_frame_crash, **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        pytest.raises(BidiSessionError) as exc_info,
    ):
        handler.run()

    assert exc_info.value.close_status_code == 1011
    assert exc_info.value.server_error_kind == "resource_exhausted"
    assert exc_info.value.server_trace_id == "tr-42"

    # Clean 1000 ABNF close frame must not be misclassified as connection_error.
    abnf_1000 = websocket.ABNF(
        opcode=websocket.ABNF.OPCODE_CLOSE,
        data=struct.pack("!H", 1000) + b"normal closure",
    )

    def on_frame_clean(
        ws: ScriptedFakeWS, frame: dict[str, typing.Any]
    ) -> None:
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and any(b != 0 for b in base64.b64decode(audio_b64)):
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "Done",
                        "turnCompleted": True,
                    }
                }
            )
            ws.fail_from_server(code=None, reason=None, error=abnf_1000)

    clean_handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"audio": {"audio": b"\x11\x00" * 1600}}],
        skip_playback_wait=True,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: ScriptedFakeWS(
                *a, on_frame=on_frame_clean, **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        res = clean_handler.run()
    assert len(res.outputs) == 1
    assert res.outputs[0].text == "Done"


def test_audio_chunk_order_variables_before_concurrent_dtmf_and_pause() -> None:
    """Verifies strict chunk ordering, variables before 0s OOB DTMF, and pause silence."""
    sent_ws: list[ScriptedFakeWS] = []
    # Multi-chunk PCM payload (2.5 chunks = 8000 bytes) with unique ramp values.
    pcm_turn1 = b"".join(struct.pack("<H", i + 1) for i in range(4000))
    assert len(pcm_turn1) > 2 * AUDIO_CHUNK_SIZE

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        if frame.get("realtimeInput", {}).get("dtmf") == "4829":
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "Verified",
                        "turnCompleted": True,
                    }
                }
            )

    def make_ws(*a: typing.Any, **kw: typing.Any) -> ScriptedFakeWS:
        ws = ScriptedFakeWS(*a, on_frame=on_frame, **kw)
        sent_ws.append(ws)
        return ws

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {
                "audio": {"audio": pcm_turn1, "variables": {"k": "v"}},
                "concurrent_dtmf": "4829",
                "oob_dtmf_delay_s": 0.0,
            },
            {"pause_s": 0.4},
            {
                "audio": {"audio": b"\x44\x00" * 800},
                "close_after_silence_s": 0.3,
            },
        ],
        skip_playback_wait=True,
        required_audio_sends=2,
    )

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        handler.run()

    frames = sent_ws[0].sent_frames
    assert "config" in frames[0]
    var_idx = next(
        i
        for i, f in enumerate(frames)
        if "variables" in f.get("realtimeInput", {})
    )
    dtmf_idx = next(
        i
        for i, f in enumerate(frames)
        if f.get("realtimeInput", {}).get("dtmf") == "4829"
    )
    assert var_idx < dtmf_idx

    # Reconstruct non-silent audio bytes from Turn 1 and verify exact byte order.
    non_silent = [
        chunk
        for chunk in _pcm_chunks_from_frames(frames)
        if any(b != 0 for b in chunk)
    ]
    assert b"".join(non_silent[:3]) == pcm_turn1
    assert non_silent[3] == b"\x44\x00" * 800


def test_required_audio_sends_and_early_end_session_halts_later_turns() -> None:
    """Server endSession stops later turns and enforces required_audio_sends."""
    sent_ws: list[ScriptedFakeWS] = []

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and any(b != 0 for b in base64.b64decode(audio_b64)):
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "Goodbye",
                        "turnCompleted": True,
                    }
                }
            )
            ws.emit({"endSession": {}})

    def make_ws(*a: typing.Any, **kw: typing.Any) -> ScriptedFakeWS:
        ws = ScriptedFakeWS(*a, on_frame=on_frame, **kw)
        sent_ws.append(ws)
        return ws

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x11\x00" * 800}},
            {"audio": {"audio": b"\x22\x00" * 800}},
        ],
        skip_playback_wait=True,
        required_audio_sends=2,
    )

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        pytest.raises(BidiSessionError, match="sent=1, required=2"),
    ):
        handler.run()

    # Turn 2 audio (0x22) must never have been streamed after endSession.
    chunks = _pcm_chunks_from_frames(sent_ws[0].sent_frames)
    assert all(b"\x22\x00" not in chunk for chunk in chunks)


def test_oob_dtmf_does_not_leak_from_completed_turn_into_next_turn() -> None:
    """A delayed concurrent_dtmf on turn 0 is cancelled once turn 0 finishes."""
    sent_ws: list[ScriptedFakeWS] = []
    seen_turns = 0

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        nonlocal seen_turns
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and any(b != 0 for b in base64.b64decode(audio_b64)):
            seen_turns += 1
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": seen_turns,
                        "text": f"reply {seen_turns}",
                        "turnCompleted": True,
                    }
                }
            )

    def make_ws(*a: typing.Any, **kw: typing.Any) -> ScriptedFakeWS:
        ws = ScriptedFakeWS(*a, on_frame=on_frame, **kw)
        sent_ws.append(ws)
        return ws

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {
                "audio": {"audio": b"\x11\x00" * 800},
                "concurrent_dtmf": "9999",
                "oob_dtmf_delay_s": 2.0,
            },
            {"audio": {"audio": b"\x22\x00" * 800}},
        ],
        skip_playback_wait=True,
    )

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        handler.run()

    dtmf_frames = [
        f
        for f in sent_ws[0].sent_frames
        if "dtmf" in f.get("realtimeInput", {})
    ]
    assert dtmf_frames == []


def test_interactive_session_decodes_abnf_1011_and_allows_client_close() -> (
    None
):
    """Interactive mode surfaces ABNF 1011 errors and flushes client closes."""
    mock_client = MagicMock(
        location="eu",
        token="tok",
        rate_limiter=None,
        creds=MagicMock(),
        project_id="p",
        ws_host=None,
    )
    session = BidiInteractiveSession(
        sessions_client=mock_client,
        session_id="s1",
        config=SESSION_CFG,
    )
    abnf_1011 = websocket.ABNF(
        opcode=websocket.ABNF.OPCODE_CLOSE,
        data=struct.pack("!H", 1011) + b"server fault",
    )
    session.handler._on_error(MagicMock(), abnf_1011)
    session.handler._on_close(MagicMock(), None, None)

    with pytest.raises(BidiSessionError) as exc_info:
        session.send_turn("hello", audio_bytes=b"\x01\x00" * 160)
    assert exc_info.value.close_status_code == 1011
    assert exc_info.value.close_msg == "server fault"

    # Client-initiated close flushes buffered partial outputs cleanly.
    resp_q: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        input_queue=queue.Queue(),
        response_queue=resp_q,
    )
    handler._on_message(
        MagicMock(),
        json.dumps({"sessionOutput": {"turnIndex": 1, "text": "Partial"}}),
    )
    handler._client_initiated_close = True
    handler._on_close(MagicMock(), 1006, "")

    flushed = resp_q.get_nowait()
    closed = resp_q.get_nowait()
    assert flushed.outputs[0].text == "Partial"
    assert closed["connection_closed"] is True


def test_mid_session_connection_reset_after_prior_outputs_raises() -> None:
    """An unexpected ConnectionResetError on turn 2 must raise despite turn 1 outputs."""
    turn_count = 0

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        nonlocal turn_count
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and any(b != 0 for b in base64.b64decode(audio_b64)):
            turn_count += 1
            if turn_count == 1:
                ws.emit(
                    {
                        "sessionOutput": {
                            "turnIndex": 1,
                            "text": "Turn 1 OK",
                            "turnCompleted": True,
                        }
                    }
                )
            else:
                ws.fail_from_server(
                    code=None,
                    reason=None,
                    error=ConnectionResetError("peer reset"),
                )

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x11\x00" * 800}},
            {"audio": {"audio": b"\x22\x00" * 800}},
        ],
        skip_playback_wait=True,
    )

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: ScriptedFakeWS(
                *a, on_frame=on_frame, **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        pytest.raises(BidiSessionError, match="peer reset"),
    ):
        handler.run()


def test_oob_dtmf_with_hangup_strips_control_keys_before_proto_parse() -> None:
    """OOB DTMF + hangup_after_ms sends valid SessionInput.dtmf then closes cleanly."""
    sent_ws: list[ScriptedFakeWS] = []

    def make_ws(*a: typing.Any, **kw: typing.Any) -> ScriptedFakeWS:
        ws = ScriptedFakeWS(*a, **kw)
        sent_ws.append(ws)
        return ws

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"dtmf": "4829", "hangup_after_ms": 10}],
        skip_playback_wait=True,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=make_ws,
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
    ):
        handler.run()

    dtmf_frames = [
        f["realtimeInput"]["dtmf"]
        for f in sent_ws[0].sent_frames
        if "dtmf" in f.get("realtimeInput", {})
    ]
    assert dtmf_frames == ["4829"]


def test_close_after_silence_sends_non_audio_dtmf_and_event_payloads() -> None:
    """close_after_silence_s transmits OOB DTMF and event payloads before closing."""
    sent_ws: list[ScriptedFakeWS] = []

    def make_ws(*a: typing.Any, **kw: typing.Any) -> ScriptedFakeWS:
        ws = ScriptedFakeWS(*a, **kw)
        sent_ws.append(ws)
        return ws

    for payload, expected_key, expected_val in (
        ({"dtmf": "4829", "close_after_silence_s": 0.2}, "dtmf", "4829"),
        (
            {"event": {"event": "WELCOME"}, "close_after_silence_s": 0.2},
            "event",
            {"event": "WELCOME"},
        ),
    ):
        handler = BidiSessionHandler(
            location="eu",
            token="tok",
            config=SESSION_CFG,
            inputs=[payload],
            skip_playback_wait=True,
        )
        with (
            patch(
                "cxas_scrapi.core.sessions.websocket.WebSocketApp",
                side_effect=make_ws,
            ),
            patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
            patch("cxas_scrapi.core.sessions.time.sleep"),
        ):
            handler.run()

        frames = sent_ws[-1].sent_frames
        matched = [
            f["realtimeInput"][expected_key]
            for f in frames
            if expected_key in f.get("realtimeInput", {})
        ]
        assert matched == [expected_val]
        silence_frames = [
            f for f in frames if "audio" in f.get("realtimeInput", {})
        ]
        assert len(silence_frames) == 2


def test_session_output_end_session_without_turn_completed_closes_cleanly() -> (
    None
):
    """sessionOutput.endSession without turnCompleted unblocks audio and DTMF turns."""
    for turn_input in (
        {"audio": {"audio": b"\x11\x00" * 800}},
        {"dtmf": "4829"},
    ):

        def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
            ri = frame.get("realtimeInput", {})
            audio_b64 = ri.get("audio")
            is_speech = bool(
                audio_b64 and any(b != 0 for b in base64.b64decode(audio_b64))
            )
            if is_speech or ri.get("dtmf") == "4829":
                ws.emit({"sessionOutput": {"turnIndex": 1, "endSession": {}}})

        handler = BidiSessionHandler(
            location="eu",
            token="tok",
            config=SESSION_CFG,
            inputs=[turn_input, {"audio": {"audio": b"\x22\x00" * 800}}],
            skip_playback_wait=True,
            run_timeout_s=0.35,
        )
        with (
            patch(
                "cxas_scrapi.core.sessions.websocket.WebSocketApp",
                side_effect=lambda *a, **kw: ScriptedFakeWS(
                    *a, on_frame=on_frame, **kw
                ),
            ),
            patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        ):
            res = handler.run()
        assert handler._server_ended_session is True
        assert len(res.outputs) == 1


def test_batch_mode_self_terminating_transfer_closes_cleanly() -> None:
    """Batch mode stops after transferToDialogflow and preserves trailing frames."""

    # Case 1: Immediate server close (1008) after transfer payload.
    def on_frame_close(
        ws: ScriptedFakeWS, frame: dict[str, typing.Any]
    ) -> None:
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and base64.b64decode(audio_b64).startswith(b"\x11\x00"):
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "payload": {
                            "transferToDialogflow": (
                                "projects/p/locations/eu/agents/b"
                            )
                        },
                        "turnCompleted": True,
                    }
                }
            )
            ws.fail_from_server(
                code=1008, reason="failed_precondition - goodbye"
            )

    ws_list: list[ScriptedFakeWS] = []
    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x11\x00" * 800}},
            {"audio": {"audio": b"\x22\x00" * 800}},
        ],
        skip_playback_wait=True,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: (
                ws_list.append(
                    ScriptedFakeWS(*a, on_frame=on_frame_close, **kw)
                )
                or ws_list[-1]
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        res = handler.run()

    assert handler._self_terminated_transfer is True
    assert len(res.outputs) == 1
    assert all(
        b"\x22\x00" not in chunk
        for chunk in _pcm_chunks_from_frames(ws_list[0].sent_frames)
    )

    # Case 2: Transfer payload arrives before final diagnosticInfo + turnCompleted.
    def on_frame_delayed_complete(
        ws: ScriptedFakeWS, frame: dict[str, typing.Any]
    ) -> None:
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and base64.b64decode(audio_b64).startswith(b"\x11\x00"):
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "payload": {
                            "transferToNga": "projects/p/locations/eu/apps/b"
                        },
                    }
                }
            )
            threading.Timer(
                0.02,
                lambda: ws.emit(
                    {
                        "sessionOutput": {
                            "turnIndex": 1,
                            "text": "Transferring now",
                            "turnCompleted": True,
                        }
                    }
                ),
            ).start()

    handler2 = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"audio": {"audio": b"\x11\x00" * 800}},
            {"audio": {"audio": b"\x22\x00" * 800}},
        ],
        skip_playback_wait=True,
        run_timeout_s=1.0,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: ScriptedFakeWS(
                *a, on_frame=on_frame_delayed_complete, **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
    ):
        res2 = handler2.run()

    assert handler2._self_terminated_transfer is True
    assert [o.text for o in res2.outputs] == ["", "Transferring now"]


def test_will_continue_event_does_not_block_subsequent_turn_input() -> None:
    """An event with will_continue=True proceeds immediately to the next input."""
    sent_ws: list[ScriptedFakeWS] = []

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        if frame.get("realtimeInput", {}).get("dtmf") == "4829":
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "OK",
                        "turnCompleted": True,
                    }
                }
            )

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {"event": {"event": "PIN_READY"}, "will_continue": True},
            {"dtmf": "4829"},
        ],
        skip_playback_wait=True,
        run_timeout_s=1.0,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: (
                sent_ws.append(ScriptedFakeWS(*a, on_frame=on_frame, **kw))
                or sent_ws[-1]
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        res = handler.run()

    assert len(res.outputs) == 1
    ri_frames = [
        f["realtimeInput"]
        for f in sent_ws[0].sent_frames
        if "realtimeInput" in f
    ]
    assert ri_frames[0] == {
        "event": {"event": "PIN_READY"},
        "willContinue": True,
    }
    assert ri_frames[1] == {"dtmf": "4829"}


def test_non_finite_validation_and_empty_audio_accounting_guards() -> None:
    """Rejects NaN/Inf/bool bounds and avoids counting empty audio after end."""
    for bad_timeout in (float("nan"), float("inf"), float("-inf"), -1.0, True):
        with pytest.raises(ValueError, match="run_timeout_s"):
            BidiSessionHandler(
                location="eu",
                token="t",
                config=SESSION_CFG,
                inputs=[],
                run_timeout_s=bad_timeout,  # type: ignore[arg-type]
            )
    with pytest.raises(ValueError, match="required_audio_sends"):
        BidiSessionHandler(
            location="eu",
            token="t",
            config=SESSION_CFG,
            inputs=[],
            required_audio_sends=True,  # type: ignore[arg-type]
        )

    for bad_input in (
        {"pause_s": float("nan")},
        {"pause_s": float("inf")},
        {"dtmf": "1", "close_after_silence_s": float("inf")},
        {"dtmf": "1", "hangup_after_ms": float("nan")},
    ):
        handler = BidiSessionHandler(
            location="eu",
            token="tok",
            config=SESSION_CFG,
            inputs=[bad_input],
            skip_playback_wait=True,
        )
        with (
            patch(
                "cxas_scrapi.core.sessions.websocket.WebSocketApp",
                side_effect=ScriptedFakeWS,
            ),
            pytest.raises(BidiSessionError, match="finite"),
        ):
            handler.run()

    h = BidiSessionHandler(
        location="eu", token="tok", config=SESSION_CFG, inputs=[]
    )
    h.ws_app = ScriptedFakeWS("wss://example.com")  # type: ignore[assignment]
    h._server_ended_session = True
    h._stream_input_payload(
        {"audio": b""}, 0, leading_silence=False, trailing_silence=False
    )
    assert h._completed_audio_sends == 0


def test_send_transport_error_fails_promptly_in_batch_and_interactive() -> None:
    """Send transport errors abort promptly without hanging or deadlocking."""

    class FailingSendWS(ScriptedFakeWS):
        def __init__(
            self,
            *args: typing.Any,
            fail_from: int,
            exc: BaseException,
            **kwargs: typing.Any,
        ) -> None:
            super().__init__(*args, **kwargs)
            self._fail_from = fail_from
            self._exc = exc

        def send(self, raw: str) -> None:
            with self._lock:
                idx = len(self.sent_frames)
            if idx >= self._fail_from:
                raise self._exc
            super().send(raw)

    # Batch mode: write timeout must fail well below run_timeout_s even if the
    # client-forced close echoes status 1000.
    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"audio": {"audio": b"\x11\x00" * 800}}],
        skip_playback_wait=True,
        run_timeout_s=2.0,
    )
    t0 = time.monotonic()
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: FailingSendWS(
                *a,
                fail_from=1,
                exc=websocket.WebSocketTimeoutException("write timed out"),
                close_code_on_client_close=1000,
                **kw,
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        pytest.raises(BidiSessionError, match="write timed out"),
    ):
        handler.run()
    assert time.monotonic() - t0 < 0.8

    # Interactive mode: send OSError must close socket and notify response_queue.
    iq: queue.Queue[typing.Any] = queue.Queue()
    rq: queue.Queue[typing.Any] = queue.Queue()
    ihandler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        input_queue=iq,
        response_queue=rq,
        skip_playback_wait=True,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: FailingSendWS(
                *a,
                fail_from=1,
                exc=OSError("Broken pipe"),
                **kw,
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
    ):
        wst = ihandler.run()
        iq.put({"audio": {"audio": b"\x11\x00" * 800}})
        msg = rq.get(timeout=0.8)
        iq.put(None)
        wst.join(timeout=1.0)
    assert not wst.is_alive()
    assert msg["session_ended"] is True
    assert isinstance(msg["connection_error"], OSError)


def test_non_audio_send_error_not_swallowed_or_masked_by_abnormal_close() -> (
    None
):
    """OOB DTMF/non-audio transport errors raise and never mask 1011 closes."""

    class FailOnSecondSendWS(ScriptedFakeWS):
        def __init__(
            self, *args: typing.Any, exc: BaseException, **kwargs: typing.Any
        ) -> None:
            super().__init__(*args, **kwargs)
            self._exc = exc

        def send(self, raw: str) -> None:
            with self._lock:
                idx = len(self.sent_frames)
            if idx >= 1:
                raise self._exc
            super().send(raw)

    # OSError during OOB DTMF must raise BidiSessionError.
    h1 = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"dtmf": "4829"}],
        skip_playback_wait=True,
        run_timeout_s=2.0,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: FailOnSecondSendWS(
                *a, exc=OSError("Broken pipe"), **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        pytest.raises(BidiSessionError, match="Broken pipe"),
    ):
        h1.run()
    assert h1._client_initiated_close is False

    # WebSocketConnectionClosedException + 1011 close must surface 1011.
    h2 = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"dtmf": "4829"}],
        skip_playback_wait=True,
        run_timeout_s=2.0,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: FailOnSecondSendWS(
                *a,
                exc=websocket.WebSocketConnectionClosedException(
                    "socket closed"
                ),
                close_code_on_client_close=1011,
                **kw,
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        pytest.raises(BidiSessionError) as exc_info,
    ):
        h2.run()
    assert exc_info.value.close_status_code == 1011
    assert h2._client_initiated_close is False

    # List-valued audio containing a failing non-audio sub-item must also raise.
    h3 = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {
                "audio": [
                    {"variables": {"k": "v"}, "will_continue": True},
                    {"audio": b"\x11\x00" * 400},
                ]
            }
        ],
        skip_playback_wait=True,
        run_timeout_s=2.0,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: FailOnSecondSendWS(
                *a, exc=OSError("sub-item pipe broken"), **kw
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        pytest.raises(BidiSessionError, match="sub-item pipe broken"),
    ):
        h3.run()


def test_list_valued_audio_payload_backwards_compat() -> None:
    """List-valued audio inputs stream all sub-items and trigger OOB DTMF."""
    ws_list: list[ScriptedFakeWS] = []

    def on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        audio_b64 = frame.get("realtimeInput", {}).get("audio")
        if audio_b64 and base64.b64decode(audio_b64).startswith(b"\x22\x00"):
            ws.emit(
                {
                    "sessionOutput": {
                        "turnIndex": 1,
                        "text": "ok",
                        "turnCompleted": True,
                    }
                }
            )

    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {
                "audio": [
                    {"variables": {"step": "1"}, "will_continue": True},
                    {"audio": b"\x11\x00" * 800},
                    {"audio": b"\x22\x00" * 800},
                ],
                "concurrent_dtmf": "7",
                "oob_dtmf_delay_s": 0.0,
            }
        ],
        skip_playback_wait=True,
        run_timeout_s=2.0,
    )
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda *a, **kw: (
                ws_list.append(ScriptedFakeWS(*a, on_frame=on_frame, **kw))
                or ws_list[-1]
            ),
        ),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
    ):
        res = handler.run()

    assert len(res.outputs) == 1
    chunks = _pcm_chunks_from_frames(ws_list[0].sent_frames)
    assert any(c.startswith(b"\x11\x00") for c in chunks)
    assert any(c.startswith(b"\x22\x00") for c in chunks)
    dtmfs = [
        f["realtimeInput"]["dtmf"]
        for f in ws_list[0].sent_frames
        if "dtmf" in f.get("realtimeInput", {})
    ]
    assert dtmfs == ["7"]


def test_interactive_end_session_flushes_same_frame_diagnostic_info() -> None:
    """Interactive mode flushes diagnosticInfo attached to an endSession frame."""
    rq: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        input_queue=queue.Queue(),
        response_queue=rq,
        skip_playback_wait=True,
    )
    handler.agent_turn_manager.prepare_for_turn(expected_turn_index=1)
    handler._on_message(
        None,
        json.dumps(
            {
                "sessionOutput": {
                    "turnIndex": 1,
                    "endSession": {},
                    "diagnosticInfo": {
                        "messages": [
                            {"role": "Agent", "chunks": [{"text": "Goodbye!"}]}
                        ]
                    },
                }
            }
        ),
    )
    flushed = rq.get_nowait()
    sentinel = rq.get_nowait()
    assert rq.empty()
    assert isinstance(flushed, ScrapiRunSessionResponse)
    assert len(flushed.outputs) == 1
    assert flushed.outputs[0].diagnostic_info.messages[0].chunks[0].text == (
        "Goodbye!"
    )
    assert sentinel["session_ended"] is True
    assert sentinel["end_session"] is not None

    # Bare endSession with no diagnosticInfo and no prior outputs only queues
    # the session_ended sentinel.
    rq2: queue.Queue[typing.Any] = queue.Queue()
    handler2 = BidiSessionHandler(
        location="eu",
        token="tok",
        config=SESSION_CFG,
        input_queue=queue.Queue(),
        response_queue=rq2,
        skip_playback_wait=True,
    )
    handler2._on_message(
        None,
        json.dumps({"sessionOutput": {"turnIndex": 1, "endSession": {}}}),
    )
    only_item = rq2.get_nowait()
    assert rq2.empty()
    assert isinstance(only_item, dict)
    assert only_item["session_ended"] is True


def _start_silent_ws_loopback_server() -> tuple[
    int, threading.Event, list[socket.socket], threading.Thread
]:
    """Starts a minimal RFC 6455 loopback server that never echoes Close."""
    ws_magic = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    stop_event = threading.Event()
    conns: list[socket.socket] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(8)
    srv.settimeout(0.1)

    def _serve() -> None:
        try:
            while not stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                conns.append(conn)
                conn.settimeout(2.0)
                try:
                    req = b""
                    while b"\r\n\r\n" not in req:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        req += chunk
                    key = ""
                    for line in req.decode("latin1").splitlines():
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                            break
                    accept = base64.b64encode(
                        hashlib.sha1((key + ws_magic).encode("ascii")).digest()
                    ).decode("ascii")
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii")
                    )
                    stop_event.wait(timeout=10.0)
                except OSError:
                    pass
        finally:
            srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, stop_event, conns, thread


def test_real_socket_client_teardown_wakes_selector_promptly() -> None:
    """Real-socket hangup, timeout, and interactive close must not stall epoll."""
    port, stop_event, conns, srv_thread = _start_silent_ws_loopback_server()
    try:
        # 1. hangup_after_ms against a non-echoing peer exits promptly without
        # triggering run_timeout_s or leaking the underlying FD.
        pcm = b"\x00\x00" * 1600
        h_hangup = BidiSessionHandler(
            location="us",
            token="tok",
            config=SESSION_CFG,
            inputs=[{"audio": {"audio": pcm}, "hangup_after_ms": 50}],
            run_timeout_s=2.0,
        )
        h_hangup.uri = f"ws://127.0.0.1:{port}/ws"
        captured_raw: list[socket.socket] = []
        orig_on_open = h_hangup._on_open

        def _capture_open(ws: typing.Any) -> None:
            if ws.sock and isinstance(ws.sock.sock, socket.socket):
                captured_raw.append(ws.sock.sock)
            orig_on_open(ws)

        h_hangup._on_open = _capture_open  # type: ignore[method-assign]
        t0 = time.monotonic()
        h_hangup.run()
        assert time.monotonic() - t0 < 1.5
        assert captured_raw
        assert captured_raw[0].fileno() == -1

        # 2. run_timeout_s wakes selector immediately without 5s join stall.
        h_timeout = BidiSessionHandler(
            location="us",
            token="tok",
            config=SESSION_CFG,
            inputs=[{"text": "hello"}],
            run_timeout_s=0.25,
        )
        h_timeout.uri = f"ws://127.0.0.1:{port}/ws"
        t1 = time.monotonic()
        with pytest.raises(BidiSessionError, match="timed out"):
            h_timeout.run()
        assert time.monotonic() - t1 < 1.2

        # 3. Interactive close terminates run_forever thread promptly.
        iq: queue.Queue[typing.Any] = queue.Queue()
        rq: queue.Queue[typing.Any] = queue.Queue()
        h_inter = BidiSessionHandler(
            location="us",
            token="tok",
            config=SESSION_CFG,
            input_queue=iq,
            response_queue=rq,
            run_timeout_s=5.0,
        )
        h_inter.uri = f"ws://127.0.0.1:{port}/ws"
        wst = h_inter.run()
        sess = BidiInteractiveSession.__new__(BidiInteractiveSession)
        sess.handler = h_inter
        sess.input_queue = iq
        sess.response_queue = rq
        sess.wst = wst
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (
            h_inter.ws_app
            and h_inter.ws_app.sock
            and h_inter.ws_app.sock.connected
        ):
            time.sleep(0.02)
        t2 = time.monotonic()
        sess.close()
        assert time.monotonic() - t2 < 1.0
        assert not wst.is_alive()
    finally:
        stop_event.set()
        for c in conns:
            with contextlib.suppress(OSError):
                c.close()
        srv_thread.join(timeout=2.0)


def _create_loopback_tls_contexts(
    tmp_path: pathlib.Path,
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Builds ephemeral self-signed server and client SSLContexts for 127.0.0.1."""
    cryptography = pytest.importorskip("cryptography")
    _ = cryptography
    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import (  # noqa: PLC0415
        hashes,
        serialization,
    )
    from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: PLC0415
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "loopback.crt"
    key_path = tmp_path / "loopback.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    client_ctx = ssl.create_default_context(cafile=str(cert_path))
    return server_ctx, client_ctx


def _start_tls_ws_loopback_server(
    server_ctx: ssl.SSLContext, *, echo_close: bool = False
) -> tuple[int, threading.Event, list[socket.socket], threading.Thread]:
    """Starts a real TLS RFC 6455 loopback server (non-echoing or echoing)."""
    ws_magic = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    stop_event = threading.Event()
    conns: list[socket.socket] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(8)
    srv.settimeout(0.1)

    def _handle_conn(raw_conn: socket.socket) -> None:
        conn: socket.socket = raw_conn
        try:
            conn = server_ctx.wrap_socket(raw_conn, server_side=True)
            conns.append(conn)
            conn.settimeout(2.0)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            key = ""
            for line in req.decode("latin1").splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
                    break
            accept = base64.b64encode(
                hashlib.sha1((key + ws_magic).encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            if echo_close:
                conn.settimeout(0.2)
                while not stop_event.is_set():
                    try:
                        hdr = conn.recv(2)
                    except TimeoutError:
                        continue
                    if len(hdr) < 2:
                        break
                    opcode = hdr[0] & 0x0F
                    masked = bool(hdr[1] & 0x80)
                    length = hdr[1] & 0x7F
                    if length == 126:
                        length = struct.unpack("!H", conn.recv(2))[0]
                    elif length == 127:
                        length = struct.unpack("!Q", conn.recv(8))[0]
                    if masked:
                        conn.recv(4)
                    remaining = length
                    while remaining > 0:
                        part = conn.recv(min(remaining, 4096))
                        if not part:
                            break
                        remaining -= len(part)
                    if opcode == websocket.ABNF.OPCODE_CLOSE:
                        payload = struct.pack("!H", websocket.STATUS_NORMAL)
                        conn.sendall(bytes([0x88, len(payload)]) + payload)
                        break
            else:
                stop_event.wait(timeout=10.0)
        except OSError:
            pass

    def _serve() -> None:
        workers: list[threading.Thread] = []
        try:
            while not stop_event.is_set():
                try:
                    raw_conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                t = threading.Thread(
                    target=_handle_conn, args=(raw_conn,), daemon=True
                )
                workers.append(t)
                t.start()
        finally:
            srv.close()
            for t in workers:
                t.join(timeout=1.0)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, stop_event, conns, thread


def test_real_tls_wss_teardown_exercises_ssl_dispatcher(
    tmp_path: pathlib.Path,
) -> None:
    """Real wss:// (SSLDispatcher) teardown completes cleanly without stalls."""
    server_ctx, client_ctx = _create_loopback_tls_contexts(tmp_path)
    port_silent, stop_silent, conns_silent, srv_silent = (
        _start_tls_ws_loopback_server(server_ctx, echo_close=False)
    )
    port_echo, stop_echo, conns_echo, srv_echo = _start_tls_ws_loopback_server(
        server_ctx, echo_close=True
    )
    try:
        pcm = b"\x00\x00" * 1600
        with patch.object(
            BidiSessionHandler,
            "_get_ws_ssl_context",
            return_value=client_ctx,
        ):
            # 1. Non-echoing wss:// mid-turn hangup_after_ms.
            h_hangup = BidiSessionHandler(
                location="us",
                token="tok",
                config=SESSION_CFG,
                inputs=[{"audio": {"audio": pcm}, "hangup_after_ms": 50}],
                run_timeout_s=2.0,
            )
            h_hangup.uri = f"wss://127.0.0.1:{port_silent}/ws"
            tls_socks: list[ssl.SSLSocket] = []
            orig_open = h_hangup._on_open

            def _record_tls_open(ws: typing.Any) -> None:
                if ws.sock and isinstance(ws.sock.sock, ssl.SSLSocket):
                    tls_socks.append(ws.sock.sock)
                orig_open(ws)

            h_hangup._on_open = _record_tls_open  # type: ignore[method-assign]
            t0 = time.monotonic()
            h_hangup.run()
            assert time.monotonic() - t0 < 1.5
            assert tls_socks, "Expected real ssl.SSLSocket via SSLDispatcher"
            assert tls_socks[0].fileno() == -1
            assert h_hangup._connection_error is None

            # 2. Echoing-peer wss:// mid-turn hangup_after_ms.
            h_echo = BidiSessionHandler(
                location="us",
                token="tok",
                config=SESSION_CFG,
                inputs=[{"audio": {"audio": pcm}, "hangup_after_ms": 50}],
                run_timeout_s=2.0,
            )
            h_echo.uri = f"wss://127.0.0.1:{port_echo}/ws"
            t1 = time.monotonic()
            h_echo.run()
            assert time.monotonic() - t1 < 1.5
            assert h_echo._connection_error is None

            # 3. Non-echoing wss:// close_after_silence_s.
            h_sil = BidiSessionHandler(
                location="us",
                token="tok",
                config=SESSION_CFG,
                inputs=[
                    {"audio": {"audio": pcm}, "close_after_silence_s": 0.1}
                ],
                run_timeout_s=2.0,
            )
            h_sil.uri = f"wss://127.0.0.1:{port_silent}/ws"
            t2 = time.monotonic()
            h_sil.run()
            assert time.monotonic() - t2 < 1.5

            # 4. Non-echoing wss:// run_timeout_s abort.
            h_timeout = BidiSessionHandler(
                location="us",
                token="tok",
                config=SESSION_CFG,
                inputs=[{"text": "hello"}],
                run_timeout_s=0.25,
            )
            h_timeout.uri = f"wss://127.0.0.1:{port_silent}/ws"
            t3 = time.monotonic()
            with pytest.raises(BidiSessionError, match="timed out"):
                h_timeout.run()
            assert time.monotonic() - t3 < 1.2

            # 5. Interactive wss:// BidiInteractiveSession.close().
            iq: queue.Queue[typing.Any] = queue.Queue()
            rq: queue.Queue[typing.Any] = queue.Queue()
            h_inter = BidiSessionHandler(
                location="us",
                token="tok",
                config=SESSION_CFG,
                input_queue=iq,
                response_queue=rq,
                run_timeout_s=5.0,
            )
            h_inter.uri = f"wss://127.0.0.1:{port_silent}/ws"
            wst = h_inter.run()
            sess = BidiInteractiveSession.__new__(BidiInteractiveSession)
            sess.handler = h_inter
            sess.input_queue = iq
            sess.response_queue = rq
            sess.wst = wst
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not (
                h_inter.ws_app
                and h_inter.ws_app.sock
                and h_inter.ws_app.sock.connected
            ):
                time.sleep(0.02)
            t4 = time.monotonic()
            sess.close()
            assert time.monotonic() - t4 < 1.0
            assert not wst.is_alive()
    finally:
        stop_silent.set()
        stop_echo.set()
        for c in conns_silent + conns_echo:
            with contextlib.suppress(OSError):
                c.close()
        srv_silent.join(timeout=2.0)
        srv_echo.join(timeout=2.0)


def test_close_socket_abort_does_not_deadlock_on_blocked_send() -> None:
    """run_timeout_s aborts promptly even when a sender is stuck in ws.send."""
    send_started = threading.Event()
    unblock_send = threading.Event()

    class BlockingSendWS(ScriptedFakeWS):
        def send(self, data: str) -> None:
            parsed = json.loads(data)
            if "realtimeInput" in parsed:
                send_started.set()
                unblock_send.wait(timeout=5.0)
                raise OSError("socket shut down")
            super().send(data)

        def close(self) -> None:
            unblock_send.set()
            super().close()

    handler = BidiSessionHandler(
        location="us",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"text": "hello"}],
        run_timeout_s=0.2,
    )
    t0 = time.monotonic()
    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda uri, **kw: BlockingSendWS(uri, **kw),
        ),
        pytest.raises(BidiSessionError, match="timed out"),
    ):
        handler.run()
    assert send_started.is_set()
    assert time.monotonic() - t0 < 1.2


def test_close_socket_clears_connected_before_sending_close_frame() -> None:
    """ws_sock.connected must become False before keep_running and send(CLOSE)."""
    events: list[tuple[str, bool, bool, float | None]] = []

    class SpyRawSocket(socket.socket):
        def __init__(self) -> None:
            super().__init__(socket.AF_INET, socket.SOCK_STREAM)
            self.recorded_timeout: float | None = None
            self.shutdown_called = False

        def settimeout(self, value: float | None) -> None:
            self.recorded_timeout = value

        def shutdown(self, how: int) -> None:
            self.shutdown_called = True

    raw_sock = SpyRawSocket()
    try:
        handler = BidiSessionHandler(
            location="us", token="tok", config=SESSION_CFG, inputs=[]
        )

        class SpyWsSock:
            connected = True
            sock = raw_sock

            def send(self, payload: bytes, opcode: int) -> None:
                events.append(
                    (
                        "send",
                        self.connected,
                        bool(handler.ws_app.keep_running),
                        raw_sock.recorded_timeout,
                    )
                )
                assert opcode == websocket.ABNF.OPCODE_CLOSE

            def shutdown(self) -> None:
                raw_sock.close()

        handler.ws_app = SimpleNamespace(keep_running=True, sock=SpyWsSock())
        handler._close_socket(send_close_frame=True)
        assert events == [("send", False, False, 1.0)]
        assert raw_sock.shutdown_called
        handler.stop_background_tasks()
    finally:
        with contextlib.suppress(OSError):
            raw_sock.close()


def test_required_audio_sends_survives_fast_end_session_without_patching_chunk_delay() -> (
    None
):
    """Fast server endSession within CHUNK_DELAY must not race required_audio_sends."""
    pcm = b"\x01\x00" * (AUDIO_CHUNK_SIZE // 2)
    handler = BidiSessionHandler(
        location="us",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"audio": {"audio": pcm}}],
        required_audio_sends=1,
        skip_playback_wait=True,
    )

    def _on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        ri = frame.get("realtimeInput", {})
        if "audio" in ri:
            # First real audio chunk (skip leading silence frames).
            raw = base64.b64decode(ri["audio"])
            if any(b != 0 for b in raw):
                ws.emit({"endSession": {}})
                ws.fail_from_server(code=1000, reason="done")

    with patch(
        "cxas_scrapi.core.sessions.websocket.WebSocketApp",
        side_effect=lambda uri, **kw: ScriptedFakeWS(
            uri, **kw, on_frame=_on_frame
        ),
    ):
        resp = handler.run()
    assert isinstance(resp, ScrapiRunSessionResponse)
    assert handler._completed_audio_sends == 1
    assert handler._send_inputs_thread is not None
    assert not handler._send_inputs_thread.is_alive()


@pytest.mark.parametrize("close_kind", ["1008_goodbye", "eof"])
def test_post_completion_routine_server_close_returns_response(
    close_kind: str,
) -> None:
    """Routine 1008 goodbye or EOF after all batch turns finish must not raise."""
    handler = BidiSessionHandler(
        location="us",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"text": "hello"}],
    )

    def _on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        ri = frame.get("realtimeInput", {})
        if ri.get("text") == "hello":
            ws.emit(
                {
                    "sessionOutput": {
                        "text": "hi",
                        "turnIndex": 1,
                        "turnCompleted": True,
                    }
                }
            )

            def _delayed_close() -> None:
                time.sleep(0.15)
                if close_kind == "1008_goodbye":
                    frame_abnf = websocket.ABNF.create_frame(
                        struct.pack("!H", 1008)
                        + b"failed_precondition - goodbye",
                        websocket.ABNF.OPCODE_CLOSE,
                    )
                    ws.fail_from_server(
                        code=None, reason=None, error=frame_abnf
                    )
                else:
                    ws.fail_from_server(
                        code=None,
                        reason=None,
                        error=websocket.WebSocketConnectionClosedException(
                            "Connection is already closed."
                        ),
                    )

            threading.Thread(target=_delayed_close, daemon=True).start()

    with patch(
        "cxas_scrapi.core.sessions.websocket.WebSocketApp",
        side_effect=lambda uri, **kw: ScriptedFakeWS(
            uri, **kw, on_frame=_on_frame
        ),
    ):
        resp = handler.run()
    assert isinstance(resp, ScrapiRunSessionResponse)
    assert len(resp.outputs) == 1


def test_post_completion_1011_internal_still_raises() -> None:
    """Internal server 1011 errors must still raise even after outputs exist."""
    handler = BidiSessionHandler(
        location="us",
        token="tok",
        config=SESSION_CFG,
        inputs=[{"text": "hello"}],
    )

    def _on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        ri = frame.get("realtimeInput", {})
        if ri.get("text") == "hello":
            ws.emit(
                {
                    "sessionOutput": {
                        "text": "hi",
                        "turnIndex": 1,
                        "turnCompleted": True,
                    }
                }
            )

            def _delayed_1011() -> None:
                time.sleep(0.15)
                ws.fail_from_server(code=1011, reason="internal failure")

            threading.Thread(target=_delayed_1011, daemon=True).start()

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda uri, **kw: ScriptedFakeWS(
                uri, **kw, on_frame=_on_frame
            ),
        ),
        pytest.raises(BidiSessionError, match="code=1011"),
    ):
        handler.run()


def test_explicit_none_oob_dtmf_delay_uses_default_and_prunes_threads() -> None:
    """Explicit oob_dtmf_delay_s=None falls back to default and prunes state."""
    pcm = b"\x01\x00" * 1600
    sent_dtmf: list[str] = []
    handler = BidiSessionHandler(
        location="us",
        token="tok",
        config=SESSION_CFG,
        inputs=[
            {
                "audio": {"audio": pcm},
                "concurrent_dtmf": "4829",
                "oob_dtmf_delay_s": None,
            }
        ],
        skip_playback_wait=True,
    )

    def _on_frame(ws: ScriptedFakeWS, frame: dict[str, typing.Any]) -> None:
        ri = frame.get("realtimeInput", {})
        if "dtmf" in ri:
            sent_dtmf.append(ri["dtmf"])
            ws.emit({"sessionOutput": {"turnIndex": 1, "turnCompleted": True}})

    with (
        patch("cxas_scrapi.core.sessions.DEFAULT_OOB_DTMF_DELAY_S", 0.01),
        patch("cxas_scrapi.core.sessions.CHUNK_DELAY", 0.0),
        patch("cxas_scrapi.core.sessions.time.sleep"),
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda uri, **kw: ScriptedFakeWS(
                uri, **kw, on_frame=_on_frame
            ),
        ),
    ):
        handler.run()
    assert sent_dtmf == ["4829"]
    assert handler._oob_threads == []
    assert handler._oob_cancel_events == []


def test_on_error_skips_duplicate_queue_notification_after_send_error() -> None:
    """_on_error must not enqueue a second error after _abort_after_send_error."""
    rq: queue.Queue[typing.Any] = queue.Queue()
    handler = BidiSessionHandler(
        location="us",
        token="tok",
        config=SESSION_CFG,
        input_queue=queue.Queue(),
        response_queue=rq,
    )
    handler._abort_after_send_error(OSError("broken pipe"), check_closed=False)
    handler._on_error(MagicMock(), OSError("subsequent recv error"))
    items = []
    while not rq.empty():
        items.append(rq.get_nowait())
    assert len(items) == 1
    assert isinstance(items[0]["connection_error"], OSError)


def test_sessions_validates_ws_host_eagerly_and_warns_on_text_bidi_args(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sessions validates ws_host in __init__ and warns on TEXT-mode Bidi args."""
    with (
        patch("cxas_scrapi.core.sessions.SessionServiceClient"),
        patch.object(Sessions, "get_grpc_transport", return_value=MagicMock()),
        patch("cxas_scrapi.core.common.Common.__init__", return_value=None),
    ):
        with pytest.raises(ValueError, match="Invalid WebSocket host"):
            Sessions(app_name=APP, ws_host="bad://host")

        sess = Sessions.__new__(Sessions)
        sess.app_name = APP
        sess.deployment_id = None
        sess.rate_limiter = None
        sess.ws_host = None
        sess._creds_lock = threading.Lock()
        sess.make_text_request = MagicMock(
            return_value=SimpleNamespace(outputs=[])
        )
        with caplog.at_level("WARNING"):
            sess.run(
                session_id="s1",
                text="hello",
                modality="text",
                run_timeout_s=15.0,
                ws_host="eu-ces.googleapis.com",
            )
    assert "Ignoring audio-only Bidi parameter(s)" in caplog.text
    assert "run_timeout_s" in caplog.text
    assert "ws_host" in caplog.text


def test_async_goodbye_during_turn_wait_succeeds_and_non_goodbye_1008_raises() -> (
    None
):
    """Async 1008 goodbye during turn wait succeeds; non-goodbye 1008 raises."""
    # 1. Server delivers turnCompleted asynchronously (15ms), then 1008 goodbye
    # (30ms) while _send_single_input is still inside its turn-wait sleep.
    h_ok = BidiSessionHandler(
        location="us", token="tok", config=SESSION_CFG, inputs=[{"text": "hi"}]
    )

    def _on_frame_goodbye(
        ws: ScriptedFakeWS, frame: dict[str, typing.Any]
    ) -> None:
        if frame.get("realtimeInput", {}).get("text") == "hi":

            def _async_reply_and_goodbye() -> None:
                time.sleep(0.015)
                ws.emit(
                    {
                        "sessionOutput": {
                            "text": "hello",
                            "turnIndex": 1,
                            "turnCompleted": True,
                        }
                    }
                )
                time.sleep(0.015)
                frame_abnf = websocket.ABNF.create_frame(
                    struct.pack("!H", 1008) + b"failed_precondition - goodbye",
                    websocket.ABNF.OPCODE_CLOSE,
                )
                ws.fail_from_server(code=None, reason=None, error=frame_abnf)

            threading.Thread(
                target=_async_reply_and_goodbye, daemon=True
            ).start()

    with patch(
        "cxas_scrapi.core.sessions.websocket.WebSocketApp",
        side_effect=lambda uri, **kw: ScriptedFakeWS(
            uri, **kw, on_frame=_on_frame_goodbye
        ),
    ):
        resp = h_ok.run()
    assert len(resp.outputs) == 1

    # 2. Genuine non-goodbye 1008 policy error must still raise BidiSessionError.
    h_err = BidiSessionHandler(
        location="us", token="tok", config=SESSION_CFG, inputs=[{"text": "hi"}]
    )

    def _on_frame_policy_err(
        ws: ScriptedFakeWS, frame: dict[str, typing.Any]
    ) -> None:
        if frame.get("realtimeInput", {}).get("text") == "hi":
            ws.emit(
                {
                    "sessionOutput": {
                        "text": "hello",
                        "turnIndex": 1,
                        "turnCompleted": True,
                    }
                }
            )

            def _delayed_1008_err() -> None:
                time.sleep(0.15)
                ws.fail_from_server(code=1008, reason="policy_violation")

            threading.Thread(target=_delayed_1008_err, daemon=True).start()

    with (
        patch(
            "cxas_scrapi.core.sessions.websocket.WebSocketApp",
            side_effect=lambda uri, **kw: ScriptedFakeWS(
                uri, **kw, on_frame=_on_frame_policy_err
            ),
        ),
        pytest.raises(BidiSessionError, match="code=1008"),
    ):
        h_err.run()
