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
import binascii
import errno
import json
import logging
import math
import mimetypes
import os
import queue
import re
import socket
import ssl
import struct
import sys
import threading
import time
import typing
import uuid
import wave
from dataclasses import dataclass
from enum import Enum
from typing import Any

import certifi
import numpy as np
import requests
import websocket
from google.auth.transport.requests import Request
from google.cloud.ces_v1beta import SessionServiceClient, types
from google.protobuf import json_format

from cxas_scrapi.utils.rate_limiter import RateLimiter

try:
    from IPython.display import HTML, display

    HAS_IPYTHON = True
except ImportError:
    HAS_IPYTHON = False

from cxas_scrapi.core.audio_transformer import (
    AUDIO_CHANNELS,
    AUDIO_SAMPLE_RATE_HZ,
    AUDIO_SAMPLE_WIDTH,
    AudioTransformer,
    load_background_noise_segment,
)

try:
    from pydub import AudioSegment
except ImportError:
    AudioSegment = None
import contextlib

from cxas_scrapi.core.common import DEFAULT_API_ENDPOINT, Common
from cxas_scrapi.core.conversation_history import ConversationHistory
from cxas_scrapi.core.response_parser import (
    ParsedSessionResponse,
    expand_pb_struct,
    payload_ends_session,
)

logger = logging.getLogger(__name__)


class _BidiGoodbyeLogFilter(logging.Filter):
    """Demotes websocket-client's ERROR log for the server's routine
    `failed_precondition ... - goodbye` close frame to DEBUG.

    The BidiRunSession server closes each socket with that frame once a turn
    or session is done. websocket-client logs every close frame at ERROR, which
    reads like a failure on every run. Genuine connection problems are still
    reported through `_on_error` / `connection_error`.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "failed_precondition" in message and "goodbye" in message:
            logger.debug("Bidi socket closed by server: %s", message)
            return False
        return True


logging.getLogger("websocket").addFilter(_BidiGoodbyeLogFilter())


BIDI_SESSION_URI = (
    f"wss://{DEFAULT_API_ENDPOINT}/ws/"
    "google.cloud.ces.v1.SessionService/BidiRunSession/locations/"
)
AUDIO_CHUNK_SIZE = 3200
CHUNK_DELAY = 0.1
SILENCE_PADDING_CHUNKS = 3
SAMPLE_RATE = AUDIO_SAMPLE_RATE_HZ
SAMPLE_WIDTH = AUDIO_SAMPLE_WIDTH

# Minimum RMS energy for received audio to count as agent speech when
# VAD-style filtering is active (single-stream mode only).
VAD_RMS_THRESHOLD = 200.0


# Clean WebSocket close codes for interactive sessions (RFC 6455: 1000, 1001)
_CLEAN_WS_CLOSE_CODES = frozenset(
    {
        websocket.STATUS_NORMAL,
        websocket.STATUS_GOING_AWAY,
    }
)

# Clean WebSocket close codes for batch multi-stream runs, where
# client-initiated close() may yield 1005 (STATUS_STATUS_NOT_AVAILABLE).
_WS_CLEAN_CLOSE_CODES = _CLEAN_WS_CLOSE_CODES | frozenset(
    {websocket.STATUS_STATUS_NOT_AVAILABLE}
)

# Extract error kind from WS close reason payload
_BIDI_KIND_RE = re.compile(r"generic::(\w+)")

# Best-effort trace ID extraction from WS close reason
_BIDI_TRACE_RE = re.compile(
    r"(?:trace[_-]?id|trace)[\"'\s:=]+([a-zA-Z0-9_\-]+)", re.IGNORECASE
)

# Maximum timeout per WebSocket turn run
_BIDI_RUN_TIMEOUT_S = 120

# Brief grace window after a socket send error so run_forever() can decode an
# in-flight server RFC 6455 close frame (e.g., 1011) before forcing close().
_SEND_ERROR_CLOSE_GRACE_S = 0.1

# Default delay before emitting out-of-band SessionInput.dtmf concurrently
# with in-band audio (3 * 100 ms leading silence + 150 ms synthesis pad).
DEFAULT_OOB_DTMF_DELAY_S = 0.45

_PURE_AUDIO_OUTPUT_KEYS = frozenset({"audio", "turnIndex", "turn_index"})

_WS_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::\d+)?\Z"
)

# Client-side turn control keys that are not fields of SessionInput proto.
_CLIENT_TURN_CONTROL_KEYS = frozenset(
    {
        "pause_s",
        "close_after_silence_s",
        "hangup_after_ms",
        "hangup",
        "concurrent_dtmf",
        "oob_dtmf_delay_s",
    }
)


def _normalize_ws_host(ws_host: str) -> str:
    """Validates and normalizes a WebSocket hostname[:port]."""
    host = ws_host.strip()
    for prefix in ("wss://", "https://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix) :]
            break
    host = host.rstrip("/")
    if not host or ".." in host or not _WS_HOST_RE.match(host):
        raise ValueError(
            f"Invalid WebSocket host {ws_host!r}: expected 'host' or "
            "'host:port'."
        )
    if ":" in host:
        _, port_str = host.rsplit(":", 1)
        port = int(port_str)
        if not (1 <= port <= 65535):
            raise ValueError(f"Invalid WebSocket port in {ws_host!r}: {port}")
    return host


def _build_bidi_session_uri(location: str, ws_host: str | None = None) -> str:
    """Builds the BidiRunSession WebSocket URI for a location and host."""
    if ws_host is None:
        return BIDI_SESSION_URI + location
    host = _normalize_ws_host(ws_host)
    return (
        f"wss://{host}/ws/"
        f"google.cloud.ces.v1.SessionService/BidiRunSession/locations/"
        f"{location}"
    )


def _validate_positive_finite(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(
            f"{name} must be a positive finite number, got {value}"
        )
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(
            f"{name} must be a positive finite number, got {value}"
        )
    return val


def _validate_non_negative_finite(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(
            f"{name} must be a non-negative finite number, got {value}"
        )
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(
            f"{name} must be a non-negative finite number, got {value}"
        )
    return val


@dataclass
class BargeInMetadata:
    barge_in_attempted: bool = False
    barge_in_after_ms: int | None = None
    interrupted: bool = False
    barge_in_signal_received: bool = False
    barge_in_ignored: bool = False
    barge_in_window_missed: bool = False
    played_audio_duration_ms: float = 0.0
    total_audio_duration_ms: float = 0.0
    estimated_heard_text: str = ""


class ScrapiRunSessionResponse:
    """Wrapper around types.RunSessionResponse.

    Supports arbitrary attributes.
    """

    def __init__(
        self,
        original_response: Any,
        agent_audio_paths: dict[int, str] | None = None,
        barge_in_metadata: BargeInMetadata | None = None,
    ) -> None:
        self._original_response = original_response
        self.agent_audio_paths = agent_audio_paths or {}
        self.barge_in_metadata = barge_in_metadata

    def __getattr__(self, name: str) -> typing.Any:
        return getattr(self._original_response, name)


class BidiSessionError(Exception):
    """Raised when the bidi WebSocket terminates abnormally.

    Carries structured information about the close-frame or
    connection-level error so callers can branch on:
      - close_status_code: WS close code (e.g., 1007, 1011); None
        for connection-level errors that closed without a frame
      - server_error_kind: kind parsed from
        "[ORIGINAL ERROR] generic::<kind>:" -- e.g., "resource_exhausted"
      - server_trace_id: best-effort trace id extraction (often None)
      - close_msg: raw close-reason string for fallback inspection
    """

    def __init__(
        self,
        message: str,
        close_status_code: int | None = None,
        close_msg: str | None = None,
        server_error_kind: str | None = None,
        server_trace_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.close_status_code = close_status_code
        self.close_msg = close_msg
        self.server_error_kind = server_error_kind
        self.server_trace_id = server_trace_id


class AgentTurnManager:
    """Manages the agent's turn by simulating audio playback time.

    In multi-stream mode (interactive=False) the turn is over once the
    server marks it completed and the exact byte-based playback time has
    elapsed. In single-stream mode (interactive=True) low-energy audio is
    filtered out and a text-based duration estimate can end the turn while
    audio is still streaming.
    """

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        sample_width: int = SAMPLE_WIDTH,
        skip_playback_wait: bool = False,
        interactive: bool = False,
    ) -> None:
        self.sample_rate = sample_rate
        self.sample_width = sample_width
        self.bytes_per_second = sample_rate * sample_width
        self.skip_playback_wait = skip_playback_wait
        self.interactive = interactive

        self.len_audio_bytes_received = 0
        self.raw_audio_bytes_received = 0
        self.turn_completed_flag = False
        self.first_audio_received_time = None
        self.expected_duration_seconds = None
        self.is_welcome_turn = False
        self.current_turn_index = None
        self.lock = threading.Lock()

        self.barge_in_after_ms: int | None = None
        self.interrupted_flag: bool = False
        self.barge_in_signal_received: bool = False
        self.interrupted_time: float | None = None
        self.barge_in_triggered: bool = False
        self.barge_in_triggered_time: float | None = None
        self.barge_in_window_missed: bool = False

    def _calculate_rms(self, audio_bytes: bytes) -> float:
        count = len(audio_bytes) // 2
        if count == 0:
            return 0.0
        samples = np.frombuffer(audio_bytes[: count * 2], dtype="<i2").astype(
            np.float64
        )
        return math.sqrt(float(np.dot(samples, samples)) / count)

    def add_audio(self, audio_bytes: bytes, rms: float | None = None) -> None:
        with self.lock:
            self.raw_audio_bytes_received += len(audio_bytes)
            if self.interactive:
                if self.turn_completed_flag:
                    return
                if self.first_audio_received_time is None:
                    if rms is None:
                        rms = self._calculate_rms(audio_bytes)
                    if rms < VAD_RMS_THRESHOLD:
                        return
                    self.first_audio_received_time = time.time()
            elif self.first_audio_received_time is None:
                self.first_audio_received_time = time.time()
            self.len_audio_bytes_received += len(audio_bytes)

    def mark_turn_completed(self) -> None:
        with self.lock:
            self.turn_completed_flag = True

    def mark_interrupted(self, barge_in: bool = True) -> None:
        with self.lock:
            self.interrupted_flag = True
            self.barge_in_signal_received = barge_in
            if self.interrupted_time is None:
                self.interrupted_time = time.time()

    def reset(self) -> None:
        with self.lock:
            self.len_audio_bytes_received = 0
            self.raw_audio_bytes_received = 0
            self.turn_completed_flag = False
            self.first_audio_received_time = None
            self.expected_duration_seconds = None
            self.is_welcome_turn = False
            self.current_turn_index = None
            self.barge_in_after_ms = None
            self.interrupted_flag = False
            self.barge_in_signal_received = False
            self.interrupted_time = None
            self.barge_in_triggered = False
            self.barge_in_triggered_time = None
            self.barge_in_window_missed = False

    def prepare_for_turn(
        self, expected_turn_index: int, barge_in_after_ms: int | None = None
    ) -> None:
        with self.lock:
            logging.debug(
                "Preparing manager for turn index %d. Resetting state.",
                expected_turn_index,
            )
            self.len_audio_bytes_received = 0
            self.raw_audio_bytes_received = 0
            self.turn_completed_flag = False
            self.first_audio_received_time = None
            self.expected_duration_seconds = None
            self.is_welcome_turn = expected_turn_index <= 1
            self.current_turn_index = expected_turn_index
            self.barge_in_after_ms = barge_in_after_ms
            self.interrupted_flag = False
            self.barge_in_signal_received = False
            self.interrupted_time = None
            self.barge_in_triggered = False
            self.barge_in_triggered_time = None
            self.barge_in_window_missed = False

    def is_full_playback_done(self) -> bool:
        with self.lock:
            if self.interrupted_flag:
                return True
            if not self.turn_completed_flag:
                return False
            if self.first_audio_received_time is None:
                return True
            audio_duration_seconds = (
                self.len_audio_bytes_received / self.bytes_per_second
            )
            if self.interactive:
                audio_duration_seconds += 0.5
            current_playback_time = time.time() - self.first_audio_received_time
            return current_playback_time >= audio_duration_seconds

    def record_barge_in_triggered(self) -> None:
        with self.lock:
            self.barge_in_triggered = True
            if self.barge_in_triggered_time is None:
                self.barge_in_triggered_time = time.time()

    def is_barge_in_triggered(self) -> bool:
        with self.lock:
            return self.barge_in_triggered

    def is_barge_in_window_missed(self) -> bool:
        with self.lock:
            return self.barge_in_window_missed

    def has_received_audio(self) -> bool:
        with self.lock:
            return self.first_audio_received_time is not None

    def get_barge_in_metadata(
        self, agent_text: str = "", barge_in_ignored: bool = False
    ) -> BargeInMetadata:
        with self.lock:
            total_audio_duration_ms = (
                (self.raw_audio_bytes_received / self.bytes_per_second) * 1000.0
                if self.bytes_per_second > 0
                else 0.0
            )
            if self.first_audio_received_time is not None:
                if self.interrupted_flag:
                    end_t = (
                        self.interrupted_time
                        or self.barge_in_triggered_time
                        or time.time()
                    )
                    played_ms = max(
                        0.0, (end_t - self.first_audio_received_time) * 1000.0
                    )
                    if total_audio_duration_ms > 0:
                        played_ms = min(played_ms, total_audio_duration_ms)
                else:
                    played_ms = total_audio_duration_ms
            else:
                played_ms = 0.0

            if self.interrupted_flag and agent_text:
                clean_text = re.sub(r"<[^>]+>", " ", agent_text)
                words = clean_text.split()
                spoken_count = min(int(3.3 * played_ms / 1000.0), len(words))
                estimated_heard_text = " ".join(words[:spoken_count])
            else:
                estimated_heard_text = agent_text

            return BargeInMetadata(
                barge_in_attempted=self.barge_in_after_ms is not None,
                barge_in_after_ms=self.barge_in_after_ms,
                interrupted=self.interrupted_flag,
                barge_in_signal_received=self.barge_in_signal_received,
                barge_in_ignored=barge_in_ignored,
                barge_in_window_missed=self.barge_in_window_missed,
                played_audio_duration_ms=played_ms,
                total_audio_duration_ms=total_audio_duration_ms,
                estimated_heard_text=estimated_heard_text,
            )

    def update_turn_index(self, turn_idx: int) -> bool:
        with self.lock:
            if self.current_turn_index is None:
                self.current_turn_index = turn_idx
                return True
            return turn_idx == self.current_turn_index

    def is_agent_done_talking(self) -> bool:
        with self.lock:
            if self.interrupted_flag:
                return True

            if self.barge_in_after_ms is not None:
                if self.first_audio_received_time is not None:
                    elapsed_ms = (
                        time.time() - self.first_audio_received_time
                    ) * 1000.0
                    if elapsed_ms >= self.barge_in_after_ms:
                        self.barge_in_triggered = True
                        if self.barge_in_triggered_time is None:
                            self.barge_in_triggered_time = time.time()
                        return True
                    if self.turn_completed_flag:
                        audio_duration_ms = (
                            self.len_audio_bytes_received
                            / self.bytes_per_second
                        ) * 1000.0
                        if elapsed_ms >= audio_duration_ms:
                            self.barge_in_window_missed = True
                            return True
                    return False
                if self.turn_completed_flag:
                    self.barge_in_window_missed = True
                    return True
                return False

            if self.skip_playback_wait:
                return self.turn_completed_flag

            if not self.interactive:
                if not self.turn_completed_flag:
                    return False

                if self.first_audio_received_time is None:
                    return True  # Agent didn't send any audio

                audio_duration_seconds = (
                    self.len_audio_bytes_received / self.bytes_per_second
                )
                current_playback_time = (
                    time.time() - self.first_audio_received_time
                )
                return current_playback_time >= audio_duration_seconds

            if self.first_audio_received_time is None:
                if self.turn_completed_flag:  # noqa: SIM103
                    return True  # Agent didn't send any audio
                return False

            # If the network transfer is not completed, we cannot use exact
            # byte-based timing, so we use the text-based estimate if available.
            if not self.turn_completed_flag:
                if self.expected_duration_seconds is not None:
                    current_playback_time = (
                        time.time() - self.first_audio_received_time
                    )
                    return (
                        current_playback_time >= self.expected_duration_seconds
                    )
                return False

            # Once the network transfer is completed, we have all audio bytes.
            # We calculate the exact duration of the received audio.
            audio_duration_seconds = (
                self.len_audio_bytes_received / self.bytes_per_second
            )
            # Add a small buffer padding to allow local playback buffer to
            # finish
            audio_duration_seconds += 0.5

            current_playback_time = time.time() - self.first_audio_received_time
            res = current_playback_time >= audio_duration_seconds
            logging.debug(
                "is_agent_done_talking (exact byte-based): "
                "duration=%.2f, elapsed=%.2f -> %s",
                audio_duration_seconds,
                current_playback_time,
                res,
            )
            return res


class BidiSessionHandler:
    """Handles the Bidi WebSocket session with the session service.

    With ``inputs`` the handler runs in multi-stream mode: it sends the
    fixed input list over one connection and returns the collected outputs
    when the socket closes. With ``input_queue``/``response_queue`` it runs
    in single-stream (interactive) mode: the connection stays open, inputs
    are consumed from the queue, and each completed agent turn is delivered
    through the response queue.

    Args:
        location: GCP location (for example ``"us"`` or ``"eu"``).
        token: OAuth bearer token for the WebSocket Authorization header.
        config: ``SessionConfig`` or dict sent as the opening config frame.
        inputs: Ordered list of turn dicts for batch streaming mode. In
            addition to ``SessionInput`` proto fields (``audio``, ``text``,
            ``dtmf``, ``event``, ``variables``), turn dicts may include
            client-side lifecycle keys: ``pause_s`` (stream silence or wait
            without sending a turn), ``close_after_silence_s`` (stream
            silence tail then close), ``hangup`` / ``hangup_after_ms``
            (close mid-turn after delay), and ``concurrent_dtmf`` /
            ``oob_dtmf_delay_s`` (emit out-of-band ``SessionInput.dtmf``
            concurrently with an audio turn).
        input_queue: Queue supplying turn dicts in interactive mode.
        response_queue: Queue receiving completed turn dicts in interactive
            mode.
        user_agent: Optional User-Agent header value.
        turn_num: Optional starting turn index for saved agent audio files.
        capture_agent_audio: Persist agent audio chunks to WAV files.
        background_noise_file: Optional path or preset for continuous noise.
        bg_noise_snr: Signal-to-noise ratio (dB) for background noise.
        skip_playback_wait: Skip simulated agent playback pacing wait.
        run_timeout_s: Optional wall-clock timeout (seconds) for batch
            ``run()`` (defaults to ``_BIDI_RUN_TIMEOUT_S``).
        ws_host: Optional regional WebSocket host override (``host`` or
            ``host:port``).
        required_audio_sends: Optional minimum number of audio turns that
            must finish streaming before disconnect; raises
            ``BidiSessionError`` if fewer completed.

    Note:
        Interactive callers that invoke ``_close_socket()`` directly must
        call ``stop_background_tasks()`` once the ``run_forever()`` thread
        exits so shut-down socket descriptors are closed cleanly.
    """

    def __init__(
        self,
        location: str,
        token: str,
        config: dict[str, Any] | types.SessionConfig,
        inputs: list[dict[str, Any]] | None = None,
        input_queue: queue.Queue | None = None,
        response_queue: queue.Queue | None = None,
        user_agent: str | None = None,
        turn_num: int | None = None,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float = 15.0,
        skip_playback_wait: bool = False,
        run_timeout_s: float | None = None,
        ws_host: str | None = None,
        required_audio_sends: int | None = None,
    ) -> None:
        if run_timeout_s is not None:
            run_timeout_s = _validate_positive_finite(
                "run_timeout_s", run_timeout_s
            )
        if required_audio_sends is not None and (
            isinstance(required_audio_sends, bool)
            or not isinstance(required_audio_sends, int)
            or required_audio_sends < 0
        ):
            raise ValueError(
                "required_audio_sends must be a non-negative integer, "
                f"got {required_audio_sends}"
            )
        self.ws_host = ws_host
        self.uri = _build_bidi_session_uri(location, ws_host)
        self.token = token
        self.config = config
        self.inputs = inputs
        self.input_queue = input_queue
        self.response_queue = response_queue
        self.interactive = input_queue is not None
        self.user_agent = user_agent
        self.turn_num = turn_num
        self.capture_agent_audio = capture_agent_audio
        self.run_timeout_s = run_timeout_s
        self.required_audio_sends = required_audio_sends
        self.agent_turn_manager = AgentTurnManager(
            skip_playback_wait=skip_playback_wait,
            interactive=self.interactive,
        )
        self.ws_app: websocket.WebSocketApp | None = None
        self.outputs = []
        self.audio_lock = threading.Lock()
        self.current_turn_outputs = []
        self._current_turn_text_outputs = []
        self.current_agent_turn_idx = 0
        self.turn_audio_buffers = {}
        self.max_server_turn_idx = 0
        self.turn_audio_paths = {}
        self.is_sending_audio = False
        self.config_sent = False
        self.lock = threading.Lock()

        self._close_status_code: int | None = None
        self._close_msg: str | None = None
        self._connection_error: BaseException | None = None
        self._ws_closed = False
        # Set once a self-terminating transfer payload is seen: the session is
        # over, so the socket close that follows is the expected teardown.
        self._self_terminated_transfer = False
        # Set once the server ends the session (end_session frame or output):
        # subsequent socket closes/errors are expected teardown, not failures.
        self._server_ended_session = False
        # Set once the client intentionally closes the socket (hangup,
        # silence-tail close, or normal end of scripted inputs).
        self._client_initiated_close = False
        # Set once all scripted batch inputs finished cleanly before the
        # trailing post-completion disconnect pause.
        self._all_inputs_sent = False
        self._ws_close_event = threading.Event()
        self._on_close_started = False
        self._aborted_by_send_error = False
        self._send_error_notified = False
        self._error_notified_queue = False
        self._completed_audio_sends = 0
        self._send_inputs_thread: threading.Thread | None = None
        self._stop_oob_event = threading.Event()
        self._oob_threads: list[threading.Thread] = []
        self._oob_cancel_events: list[threading.Event] = []
        self._oob_threads_lock = threading.Lock()

        self._defer_turn_flush = False
        self._barge_in_pair_active = False
        self._barge_in_phase: str = "idle"
        self._barge_in_lock = threading.Lock()
        self._ws_send_lock = threading.Lock()
        self._shutdown_ws_sock: Any = None
        self._turn_n_server_idx: int | None = None
        self.next_turn_outputs: list[Any] = []
        self.next_turn_completed_flag = False

        # Setup continuous background noise segment if provided
        self.bg_noise_segment = None
        self.bg_noise_cursor = 0
        if background_noise_file and AudioSegment is None:
            raise ImportError(
                "background_noise_file was provided, but pydub is not "
                "installed or failed to import. Please install pydub "
                "(and audioop-lts on Python 3.13+) to enable background noise."
            )
        if AudioSegment and background_noise_file:
            try:
                # Load or synthesize and format to 16000Hz, 1ch, 16-bit PCM
                segment = load_background_noise_segment(
                    background_noise_file, sample_rate=SAMPLE_RATE
                )

                # Pre-scale the noise to match the target SNR relative to a
                # standard -20.0 dBFS speech level
                if segment.dBFS != float("-inf"):
                    target_noise_dbfs = -20.0 - bg_noise_snr
                    volume_change = target_noise_dbfs - segment.dBFS
                    self.bg_noise_segment = segment + volume_change
                    logging.debug(
                        "Pre-scaled continuous background noise: "
                        "target = %.2f dBFS, delta = %.2f dB",
                        target_noise_dbfs,
                        volume_change,
                    )
                else:
                    self.bg_noise_segment = segment - 15.0

            except Exception as ex:
                logging.warning(
                    f"Failed to load continuous background noise file: {ex}"
                )

    def _get_config_val(self, key: str, default: Any = None) -> Any:
        if isinstance(self.config, dict):
            return self.config.get(key, default)
        return getattr(self.config, key, default)

    def _has_input_audio_config(self) -> bool:
        if isinstance(self.config, dict):
            return self.config.get("input_audio_config") is not None
        if isinstance(self.config, types.SessionConfig):
            return bool(self.config._pb.HasField("input_audio_config"))
        return bool(getattr(self.config, "input_audio_config", None))

    def _get_next_noise_chunk(self, duration_ms: int) -> bytes:
        """Extracts the next chunk of continuous background noise PCM bytes."""
        chunk_bytes_len = int(SAMPLE_RATE * SAMPLE_WIDTH * (duration_ms / 1000))

        if self.bg_noise_segment is None:
            return b"\x00" * chunk_bytes_len

        with self._ws_send_lock:
            chunk_segment = self.bg_noise_segment[
                self.bg_noise_cursor : self.bg_noise_cursor + duration_ms
            ]
            self.bg_noise_cursor += duration_ms

            if self.bg_noise_cursor >= len(self.bg_noise_segment):
                self.bg_noise_cursor = 0

            if len(chunk_segment) < duration_ms:
                padding_len = duration_ms - len(chunk_segment)
                chunk_segment = (
                    chunk_segment + self.bg_noise_segment[:padding_len]
                )

            return chunk_segment.raw_data[:chunk_bytes_len]

    def _is_session_aborted(self) -> bool:
        return self._ws_closed or self._connection_error is not None

    def _is_socket_ready_locked(self) -> bool:
        """Returns True when the session is active and the socket connected."""
        return bool(
            not self._is_session_aborted()
            and not self._server_ended_session
            and not self._self_terminated_transfer
            and self.ws_app
            and self.ws_app.sock
            and self.ws_app.sock.connected
        )

    def _is_socket_ready(self) -> bool:
        with self.lock:
            return self._is_socket_ready_locked()

    def _signal_oob_stop(self) -> None:
        """Signals session-level and all active per-turn OOB cancel events."""
        self._stop_oob_event.set()
        with self._oob_threads_lock:
            for ev in self._oob_cancel_events:
                ev.set()

    def _close_socket(self, *, send_close_frame: bool = True) -> None:
        """Cancels pending OOB DTMF timers and closes the WebSocket safely.

        For real sockets (including TLS), shuts down the underlying socket
        without closing its file descriptor from the caller thread so
        ``epoll`` wakes ``run_forever()`` immediately and lets ``teardown()``
        fire ``_on_close`` without blocking in ``WebSocket.close()``'s 3s
        ``recv_frame()`` loop. Descriptors are closed in
        ``stop_background_tasks()`` once the ``run_forever()`` thread exits.

        When ``send_close_frame=False`` (timeout or send-error abort), this
        bypasses ``_ws_send_lock`` and shuts down the socket directly so a
        sender blocked in ``ws_app.send()`` is unblocked immediately.
        """
        self._signal_oob_stop()
        ws_app = self.ws_app
        if ws_app is None:
            return
        ws_sock = getattr(ws_app, "sock", None)
        raw_sock = getattr(ws_sock, "sock", None)
        if isinstance(raw_sock, socket.socket):
            with self.lock:
                already_shutting_down = self._shutdown_ws_sock is ws_sock
                self._shutdown_ws_sock = ws_sock
            was_connected = bool(getattr(ws_sock, "connected", False))
            if send_close_frame and was_connected:
                acquired = self._ws_send_lock.acquire(timeout=1.0)
                try:
                    was_connected = bool(getattr(ws_sock, "connected", False))
                    # Mark disconnected BEFORE keep_running=False and send()
                    # so run_forever()'s teardown() skips duplicate Close
                    # frames and the 3s recv_frame() drain loop.
                    ws_sock.connected = False
                    ws_app.keep_running = False
                    if acquired and was_connected:
                        with contextlib.suppress(
                            OSError,
                            RuntimeError,
                            AttributeError,
                            websocket.WebSocketException,
                        ):
                            raw_sock.settimeout(1.0)
                            ws_sock.send(
                                struct.pack("!H", websocket.STATUS_NORMAL),
                                websocket.ABNF.OPCODE_CLOSE,
                            )
                finally:
                    if acquired:
                        self._ws_send_lock.release()
            else:
                if ws_sock is not None:
                    ws_sock.connected = False
                ws_app.keep_running = False
            try:
                if isinstance(raw_sock, ssl.SSLSocket):
                    # Invoke base socket.shutdown so SSLSocket.shutdown() does
                    # not clear raw_sock._sslobj while run_forever() or a
                    # blocked sender thread still references it.
                    socket.socket.shutdown(raw_sock, socket.SHUT_RDWR)
                else:
                    raw_sock.shutdown(socket.SHUT_RDWR)
            except OSError as err:
                if (
                    err.errno == errno.ENOTCONN
                    and not was_connected
                    and not already_shutting_down
                ):
                    with contextlib.suppress(OSError):
                        raw_sock.close()
            return
        acquired = (
            self._ws_send_lock.acquire(timeout=1.0)
            if send_close_frame
            else False
        )
        try:
            with contextlib.suppress(
                OSError,
                RuntimeError,
                AttributeError,
                websocket.WebSocketException,
            ):
                ws_app.close()
        finally:
            if acquired:
                self._ws_send_lock.release()

    def _abort_after_send_error(
        self, error: BaseException, *, check_closed: bool
    ) -> None:
        """Marks session failed, notifies interactive callers, and closes."""
        with self.lock:
            if check_closed and (
                self._on_close_started or self._ws_close_event.is_set()
            ):
                return
            if self._connection_error is None:
                self._connection_error = error
            self._aborted_by_send_error = True
            self._ws_closed = True
            expected_teardown = (
                self._self_terminated_transfer
                or self._server_ended_session
                or self._client_initiated_close
            )
            notify_queue = (
                self.response_queue is not None
                and not expected_teardown
                and not self._send_error_notified
                and not self._error_notified_queue
            )
            if notify_queue:
                self._send_error_notified = True
            close_code = self._close_status_code
            close_msg = self._close_msg
        self.agent_turn_manager.mark_turn_completed()
        if notify_queue and self.response_queue is not None:
            payload: dict[str, Any] = {
                "session_ended": True,
                "connection_error": error,
            }
            if close_code is not None:
                payload["close_status_code"] = close_code
            if close_msg is not None:
                payload["close_msg"] = close_msg
            self.response_queue.put(payload)
        self._close_socket(send_close_frame=False)

    def _initiate_client_close(self) -> bool:
        """Initiates a clean client-side socket close if still connected.

        Returns True when this call transitioned the session into an expected
        client-initiated close, or False if the socket was already closed,
        errored, or ended by the server.
        """
        with self.lock:
            if not self._is_socket_ready_locked():
                return False
            self._client_initiated_close = True
            self._ws_closed = True
        self.agent_turn_manager.mark_turn_completed()
        self._close_socket()
        return True

    def stop_background_tasks(self, *, join_sender: bool = True) -> None:
        """Signals and joins background sender threads and closes sockets."""
        self._signal_oob_stop()
        with self._oob_threads_lock:
            threads = list(self._oob_threads)
            self._oob_threads.clear()
            self._oob_cancel_events.clear()
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
        send_thread = self._send_inputs_thread
        if (
            join_sender
            and send_thread is not None
            and send_thread is not threading.current_thread()
        ):
            send_thread.join(timeout=2.0)
        with self.lock:
            ws_sock = self._shutdown_ws_sock
            self._shutdown_ws_sock = None
        if ws_sock is not None:
            with contextlib.suppress(
                OSError,
                RuntimeError,
                AttributeError,
                websocket.WebSocketException,
            ):
                ws_sock.shutdown()

    @staticmethod
    def _serialize_session_input(proto_item: dict[str, Any]) -> str:
        """Serializes a ``SessionInput`` dict to a Bidi JSON client frame."""
        session_input_pb = types.SessionInput()._pb
        json_format.ParseDict(
            proto_item,
            session_input_pb,
            ignore_unknown_fields=False,
        )
        query_message = types.BidiSessionClientMessage(
            realtime_input=types.SessionInput(session_input_pb)
        )
        return json_format.MessageToJson(
            query_message._pb,
            preserving_proto_field_name=False,
            indent=None,
        )

    def _send_silence_chunks(self, chunks: int) -> None:
        """Streams up to ``chunks`` 100 ms silence frames while connected."""
        for _ in range(max(0, chunks)):
            if not self._is_socket_ready():
                return
            self._send_silence(1)

    def _send_oob_dtmf_delayed(
        self,
        digits: str,
        delay_s: float = DEFAULT_OOB_DTMF_DELAY_S,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Sends out-of-band SessionInput.dtmf after an interruptible delay."""
        wait_event = cancel_event or self._stop_oob_event
        if delay_s > 0.0 and wait_event.wait(timeout=delay_s):
            return
        if wait_event.is_set() or self._stop_oob_event.is_set():
            return
        msg = types.BidiSessionClientMessage(
            realtime_input=types.SessionInput(dtmf=digits)
        )
        raw = json_format.MessageToJson(
            msg._pb, preserving_proto_field_name=False, indent=None
        )
        try:
            with self._ws_send_lock:
                if (
                    not wait_event.is_set()
                    and self._is_socket_ready()
                    and self.ws_app is not None
                ):
                    self.ws_app.send(raw)
        except (OSError, AttributeError, websocket.WebSocketException) as err:
            logging.debug("OOB DTMF send skipped after socket close: %s", err)

    def _start_oob_dtmf(
        self,
        digits: str,
        delay_s: float = DEFAULT_OOB_DTMF_DELAY_S,
        cancel_event: threading.Event | None = None,
    ) -> threading.Thread:
        """Spawns a background timer thread to emit concurrent OOB DTMF."""
        turn_cancel = cancel_event or threading.Event()
        if self._stop_oob_event.is_set():
            turn_cancel.set()
        oob_thread = threading.Thread(
            target=self._send_oob_dtmf_delayed,
            args=(digits, delay_s, turn_cancel),
            daemon=True,
        )
        with self._oob_threads_lock:
            self._oob_cancel_events.append(turn_cancel)
            self._oob_threads.append(oob_thread)
        oob_thread.start()
        return oob_thread

    @staticmethod
    def _parse_close_frame(error: Any) -> tuple[int, str] | None:
        """Decodes RFC 6455 close code and reason from an ABNF close frame."""
        if not (
            isinstance(error, websocket.ABNF)
            and getattr(error, "opcode", None) == websocket.ABNF.OPCODE_CLOSE
        ):
            return None
        data = error.data
        if isinstance(data, str):
            raw = data.encode("utf-8", errors="replace")
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raw = b""
        if len(raw) >= 2:
            code = int.from_bytes(raw[:2], "big")
            reason = raw[2:].decode("utf-8", errors="replace")
            return code, reason
        return websocket.STATUS_STATUS_NOT_AVAILABLE, ""

    def _barge_in_wait_aborted(self) -> bool:
        return (
            self._connection_error is not None
            or self._server_ended_session
            or self._self_terminated_transfer
            or not (
                self.ws_app and self.ws_app.sock and self.ws_app.sock.connected
            )
        )

    _static_silence_100ms_json: str | None = None
    _ws_ssl_contexts: typing.ClassVar[
        dict[tuple[str, str | None], ssl.SSLContext]
    ] = {}
    _ws_ssl_context_lock: typing.ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def _get_ws_ssl_context(cls) -> ssl.SSLContext:
        ca_certs = certifi.where()
        key = (ca_certs, os.environ.get("SSLKEYLOGFILE"))
        ctx = cls._ws_ssl_contexts.get(key)
        if ctx is None:
            with cls._ws_ssl_context_lock:
                ctx = cls._ws_ssl_contexts.get(key)
                if ctx is None:
                    ctx = ssl.create_default_context(cafile=ca_certs)
                    cls._ws_ssl_contexts[key] = ctx
        return ctx

    @classmethod
    def _get_static_silence_100ms_json(cls) -> str:
        if cls._static_silence_100ms_json is None:
            chunk_bytes_len = int(SAMPLE_RATE * SAMPLE_WIDTH * 0.1)
            query_message = types.BidiSessionClientMessage(
                realtime_input=types.SessionInput(
                    audio=b"\x00" * chunk_bytes_len
                )
            )
            cls._static_silence_100ms_json = json_format.MessageToJson(
                query_message._pb,
                preserving_proto_field_name=False,
                indent=None,
            )
        return cls._static_silence_100ms_json

    def _send_silence(self, num_chunks: int) -> None:
        chunk_duration_ms = 100
        for _ in range(num_chunks):
            if self._is_session_aborted() or self._server_ended_session:
                break
            if self.bg_noise_segment is None:
                query_json = self._get_static_silence_100ms_json()
            else:
                noise_chunk = self._get_next_noise_chunk(chunk_duration_ms)
                query_message = types.BidiSessionClientMessage(
                    realtime_input=types.SessionInput(audio=noise_chunk)
                )
                query_json = json_format.MessageToJson(
                    query_message._pb,
                    preserving_proto_field_name=False,
                    indent=None,
                )
            with self._ws_send_lock:
                if self._is_socket_ready() and self.ws_app is not None:
                    self.ws_app.send(query_json)
                else:
                    break
            time.sleep(CHUNK_DELAY)

    def _stream_input_payload(
        self,
        input_item: dict[str, Any] | list[dict[str, Any]],
        turn_index: int,
        leading_silence: bool = True,
        trailing_silence: bool = True,
        on_before_audio: typing.Callable[[], None] | None = None,
    ) -> None:
        if isinstance(input_item, list):
            fired = False

            def _once() -> None:
                nonlocal fired
                if not fired and on_before_audio is not None:
                    fired = True
                    on_before_audio()

            for i, sub_item in enumerate(input_item):
                sub_kwargs: dict[str, Any] = {
                    "leading_silence": leading_silence and (i == 0),
                    "trailing_silence": trailing_silence
                    and (i == len(input_item) - 1),
                }
                if on_before_audio is not None and not fired:
                    sub_kwargs["on_before_audio"] = _once
                self._stream_input_payload(sub_item, turn_index, **sub_kwargs)
            return

        payload = (
            input_item["audio"]
            if isinstance(input_item.get("audio"), dict)
            else input_item
        )
        audio_bytes = payload.get("audio")

        if audio_bytes is not None:
            if not self._is_socket_ready():
                return
            variables = payload.get("variables")
            if variables:
                logging.debug(
                    "Sending variables before audio chunks: %s", variables
                )
                var_message = types.BidiSessionClientMessage(
                    realtime_input=types.SessionInput(
                        variables=variables, will_continue=True
                    )
                )
                var_json = json_format.MessageToJson(
                    var_message._pb,
                    preserving_proto_field_name=False,
                    indent=None,
                )
                with self._ws_send_lock:
                    if self._is_socket_ready() and self.ws_app is not None:
                        self.ws_app.send(var_json)
                    else:
                        return

            if on_before_audio is not None:
                on_before_audio()

            if leading_silence:
                logging.debug(
                    "Sending leading silence before turn %d...", turn_index
                )
                self._send_silence(SILENCE_PADDING_CHUNKS)

            logging.debug("Sending audio chunks for turn %d...", turn_index)
            num_chunks = (
                (len(audio_bytes) + AUDIO_CHUNK_SIZE - 1) // AUDIO_CHUNK_SIZE
                if audio_bytes
                else 0
            )
            for chunk_num, i in enumerate(
                range(0, len(audio_bytes), AUDIO_CHUNK_SIZE)
            ):
                if not self._is_socket_ready():
                    return
                chunk = audio_bytes[i : i + AUDIO_CHUNK_SIZE]

                if self.bg_noise_segment is not None:
                    try:
                        speech_seg = AudioSegment(
                            chunk,
                            frame_rate=SAMPLE_RATE,
                            sample_width=SAMPLE_WIDTH,
                            channels=AUDIO_CHANNELS,
                        )
                        noise_seg = self.bg_noise_segment[
                            self.bg_noise_cursor : self.bg_noise_cursor + 100
                        ]
                        self.bg_noise_cursor += 100
                        if self.bg_noise_cursor >= len(self.bg_noise_segment):
                            self.bg_noise_cursor = 0

                        mixed_seg = speech_seg.overlay(noise_seg)
                        chunk = mixed_seg.raw_data[: len(chunk)]
                    except Exception as ex:
                        logging.warning(
                            "Failed to overlay continuous noise chunk in "
                            f"real-time: {ex}"
                        )

                query_message = types.BidiSessionClientMessage(
                    realtime_input=types.SessionInput(audio=chunk)
                )
                query_json = json_format.MessageToJson(
                    query_message._pb,
                    preserving_proto_field_name=False,
                    indent=None,
                )
                with self._ws_send_lock:
                    if self._is_socket_ready() and self.ws_app is not None:
                        self.ws_app.send(query_json)
                    else:
                        return
                # Record completion immediately after the final chunk is
                # sent (before CHUNK_DELAY) so a fast server endSession
                # cannot race required_audio_sends.
                if chunk_num + 1 == num_chunks:
                    with self.lock:
                        self._completed_audio_sends += 1
                time.sleep(CHUNK_DELAY)

            if num_chunks == 0 and self._is_socket_ready():
                with self.lock:
                    self._completed_audio_sends += 1

            if trailing_silence and self._is_socket_ready():
                logging.debug(
                    "Sending trailing silence for turn %d to "
                    "trigger endpointing...",
                    turn_index,
                )
                self._send_silence(SILENCE_PADDING_CHUNKS)
        else:
            try:
                query_json = self._serialize_session_input(input_item)
                with self._ws_send_lock:
                    if self._is_socket_ready() and self.ws_app is not None:
                        self.ws_app.send(query_json)
                    else:
                        return
                if "variables" in input_item and not input_item.get(
                    "will_continue"
                ):
                    time.sleep(0.5)
            except (OSError, websocket.WebSocketException):
                raise
            except Exception as e:
                logging.debug(
                    "Failed to send generic input %s: %s", input_item, e
                )

    def _send_audio_message(
        self,
        audio_payload: dict[str, Any] | list[dict[str, Any]],
        turn_index: int,
        on_before_audio: typing.Callable[[], None] | None = None,
    ) -> None:
        with self.lock:
            self.is_sending_audio = True
        try:
            expected_idx = self.max_server_turn_idx + 1
            self.agent_turn_manager.prepare_for_turn(
                expected_turn_index=expected_idx
            )
            if on_before_audio is not None:
                self._stream_input_payload(
                    audio_payload,
                    turn_index,
                    leading_silence=True,
                    trailing_silence=True,
                    on_before_audio=on_before_audio,
                )
            else:
                self._stream_input_payload(
                    audio_payload,
                    turn_index,
                    leading_silence=True,
                    trailing_silence=True,
                )

            is_last_batch_turn = (
                not self.interactive
                and self.inputs is not None
                and turn_index == len(self.inputs) - 1
            )
            if is_last_batch_turn:
                with self.lock:
                    self._all_inputs_sent = True

            logging.debug("Waiting for agent to finish turn %d...", turn_index)
            while not self.agent_turn_manager.is_agent_done_talking():
                if self._is_session_aborted() or self._server_ended_session:
                    break
                if self._self_terminated_transfer:
                    self._stop_oob_event.wait(timeout=max(CHUNK_DELAY, 0.01))
                    continue
                self._send_silence(1)

            if self._is_session_aborted():
                return

            if not self.interactive:
                self._save_and_increment_agent_audio()

            if self._server_ended_session or self._self_terminated_transfer:
                return

            if not is_last_batch_turn:
                time.sleep(1)  # Small pause between turns
        finally:
            with self.lock:
                self.is_sending_audio = False

    def _send_barge_in_pair(self, input_item: dict[str, Any], idx: int) -> None:
        turn_n_input = input_item["turn"]
        turn_n1_input = input_item["barge_in_next"]
        barge_in_after_ms = input_item.get("barge_in_after_ms", 0)

        with self.lock:
            self.is_sending_audio = True
        self._barge_in_pair_active = True
        self._defer_turn_flush = True
        self._turn_n_server_idx = None
        self.next_turn_outputs = []
        self.next_turn_completed_flag = False
        with self._barge_in_lock:
            self._barge_in_phase = "turn_n"

        try:
            turn_n_local_idx = self.current_agent_turn_idx
            expected_idx = self.max_server_turn_idx + 1
            self.agent_turn_manager.prepare_for_turn(
                expected_turn_index=expected_idx,
                barge_in_after_ms=barge_in_after_ms,
            )

            self._stream_input_payload(
                turn_n_input,
                idx,
                leading_silence=True,
                trailing_silence=True,
            )

            while not self.agent_turn_manager.is_agent_done_talking():
                if self._barge_in_wait_aborted():
                    break
                self._send_silence(1)

            if (
                self._connection_error is not None
                and not self._self_terminated_transfer
                and not self._server_ended_session
            ):
                if self.response_queue is not None:
                    self.response_queue.put(
                        {
                            "session_ended": True,
                            "connection_error": self._connection_error,
                        }
                    )
                return

            if not (
                self._self_terminated_transfer or self._server_ended_session
            ):
                if (
                    not self.agent_turn_manager.is_barge_in_window_missed()
                    and not self._is_session_aborted()
                    and self.ws_app
                    and self.ws_app.sock
                    and self.ws_app.sock.connected
                ):
                    self.agent_turn_manager.record_barge_in_triggered()
                self._stream_input_payload(
                    turn_n1_input,
                    idx + 1,
                    leading_silence=False,
                    trailing_silence=True,
                )

                wait_start = time.time()
                while (
                    (time.time() - wait_start < 2.0)
                    and not self.agent_turn_manager.interrupted_flag
                    and not self.next_turn_outputs
                ):
                    if self._barge_in_wait_aborted():
                        break
                    self._send_silence(1)

                if (
                    self.agent_turn_manager.interrupted_flag
                    and not self.agent_turn_manager.turn_completed_flag
                ):
                    turn_n_wait_start = time.time()
                    while (
                        time.time() - turn_n_wait_start < 2.0
                    ) and not self.agent_turn_manager.turn_completed_flag:
                        if self._barge_in_wait_aborted():
                            break
                        self._send_silence(1)

                if (
                    not self.agent_turn_manager.interrupted_flag
                    and not self.agent_turn_manager.barge_in_window_missed
                ):
                    while not self.agent_turn_manager.is_full_playback_done():
                        if self._barge_in_wait_aborted():
                            break
                        self._send_silence(1)

                if (
                    not self.agent_turn_manager.interrupted_flag
                    and not self.agent_turn_manager.barge_in_window_missed
                    and not self.next_turn_outputs
                ):
                    grace_start = time.time()
                    while (
                        (time.time() - grace_start < 1.5)
                        and not self.next_turn_outputs
                        and not self.agent_turn_manager.interrupted_flag
                    ):
                        if self._barge_in_wait_aborted():
                            break
                        self._send_silence(1)

            barge_in_ignored = (
                not self.agent_turn_manager.interrupted_flag
                and not self.agent_turn_manager.barge_in_window_missed
                and not self.next_turn_outputs
                and not self._self_terminated_transfer
                and not self._server_ended_session
            )

            with self._barge_in_lock:
                turn_n_outputs_snapshot = list(self.current_turn_outputs)

            parsed_turn_n = ParsedSessionResponse(turn_n_outputs_snapshot)
            agent_text = parsed_turn_n.consolidated_agent_text
            metadata = self.agent_turn_manager.get_barge_in_metadata(
                agent_text=agent_text,
                barge_in_ignored=barge_in_ignored,
            )

            max_dur = (
                metadata.played_audio_duration_ms
                if self.agent_turn_manager.interrupted_flag
                else None
            )
            turn_n_audio = self._save_agent_audio_for_index(
                turn_n_local_idx, max_duration_ms=max_dur
            )
            turn_n_response = ScrapiRunSessionResponse(
                original_response=types.RunSessionResponse(
                    outputs=turn_n_outputs_snapshot
                ),
                agent_audio_paths=turn_n_audio,
                barge_in_metadata=metadata,
            )
            turn_n_ended = parsed_turn_n.session_ended or any(
                self._output_ends_session(out)
                for out in turn_n_outputs_snapshot
            )
            if (
                self._self_terminated_transfer
                or self._server_ended_session
                or turn_n_ended
            ):
                self._server_ended_session = True
                with self._barge_in_lock:
                    self.current_turn_outputs = []
                    self._current_turn_text_outputs = []
                    self.next_turn_outputs = []
                self.current_agent_turn_idx = turn_n_local_idx + 1
                if self.response_queue is not None:
                    self.response_queue.put(turn_n_response)
                    self.response_queue.put({"session_ended": True})
                return

            if self.response_queue is not None:
                self.response_queue.put(turn_n_response)

            if (
                self.agent_turn_manager.interrupted_flag
                or self.agent_turn_manager.barge_in_window_missed
                or self.next_turn_outputs
            ):
                turn_n1_server_idx = (self._turn_n_server_idx or 0) + 1
                with self._barge_in_lock:
                    self._barge_in_phase = "turn_n1"
                    self.agent_turn_manager.prepare_for_turn(
                        expected_turn_index=turn_n1_server_idx
                    )
                    for out in self.next_turn_outputs:
                        if getattr(out, "audio", None):
                            self.agent_turn_manager.add_audio(out.audio)
                        if getattr(out, "turn_completed", False):
                            self.agent_turn_manager.mark_turn_completed()

                if not self.next_turn_completed_flag:
                    n1_wait_start = time.time()
                    while not self.next_turn_completed_flag and (
                        time.time() - n1_wait_start < 85.0
                    ):
                        if self._barge_in_wait_aborted():
                            break
                        self._send_silence(1)

                if self.next_turn_completed_flag:
                    while not self.agent_turn_manager.is_agent_done_talking():
                        if self._barge_in_wait_aborted():
                            break
                        self._send_silence(1)

                with self._barge_in_lock:
                    turn_n1_outputs_snapshot = list(self.next_turn_outputs)

                parsed_turn_n1 = ParsedSessionResponse(turn_n1_outputs_snapshot)
                if parsed_turn_n1.session_ended or any(
                    self._output_ends_session(out)
                    for out in turn_n1_outputs_snapshot
                ):
                    self._server_ended_session = True

                turn_n1_audio = self._save_agent_audio_for_index(
                    turn_n_local_idx + 1
                )
                turn_n1_response = ScrapiRunSessionResponse(
                    original_response=types.RunSessionResponse(
                        outputs=turn_n1_outputs_snapshot
                    ),
                    agent_audio_paths=turn_n1_audio,
                )
                if self.response_queue is not None:
                    self.response_queue.put(turn_n1_response)
            else:
                time.sleep(1.0)
                turn_n1_response = ScrapiRunSessionResponse(
                    original_response=types.RunSessionResponse(outputs=[]),
                    agent_audio_paths={},
                )
                if self.response_queue is not None:
                    self.response_queue.put(turn_n1_response)

            self.current_agent_turn_idx = turn_n_local_idx + 2
            self.current_turn_outputs = []
            self._current_turn_text_outputs = []
            self.next_turn_outputs = []
            self._barge_in_pair_active = False
            self._defer_turn_flush = False
            self._turn_n_server_idx = None
            time.sleep(1)
        finally:
            with self._barge_in_lock:
                self._barge_in_phase = "idle"
            self._barge_in_pair_active = False
            self._defer_turn_flush = False
            self._turn_n_server_idx = None
            with self.lock:
                self.is_sending_audio = False

    def _build_session_config(self) -> types.SessionConfig:
        if isinstance(self.config, types.SessionConfig):
            return self.config
        # Pass via mapping= so keys named "mapping" or "ignore_unknown_fields"
        # are validated as SessionConfig fields instead of constructor kwargs.
        return types.SessionConfig(mapping=self.config)

    def _send_inputs(self) -> None:
        assert self.ws_app is not None
        try:
            logging.debug("Config dict: %s", self.config)
            config_message = types.BidiSessionClientMessage(
                config=self._build_session_config()
            )
            config_json = json_format.MessageToJson(
                config_message._pb,
                preserving_proto_field_name=False,
                indent=None,
            )
            logging.debug("Sending config: %s", config_json)
            with self._ws_send_lock:
                self.ws_app.send(config_json)
            with self.lock:
                self.config_sent = True

            if self.inputs is not None:
                for idx, input_item in enumerate(self.inputs):
                    if (
                        self._is_session_aborted()
                        or self._server_ended_session
                        or self._self_terminated_transfer
                    ):
                        break
                    self._send_single_input(input_item, idx)
            elif self.input_queue is not None:
                idx = 0
                while not self._is_session_aborted():
                    input_item = self.input_queue.get()
                    if input_item is None or self._is_session_aborted():
                        logging.debug("Received exit sentinel in input queue.")
                        break
                    self._send_single_input(input_item, idx)
                    idx += 1
            else:
                logging.debug("No inputs or input_queue provided.")
                self._initiate_client_close()
                return

            if not self._is_session_aborted():
                if self._server_ended_session or self._self_terminated_transfer:
                    logging.debug(
                        "Server already ended session; closing socket."
                    )
                    self._close_socket()
                else:
                    with self.lock:
                        self._all_inputs_sent = True
                    logging.debug("All inputs sent and turns completed.")
                    time.sleep(1)  # arbitrary short wait before disconnecting
                    self._initiate_client_close()

        except (OSError, websocket.WebSocketException) as e:
            logging.debug("Socket error during send_inputs: %s", e)
            with self.lock:
                if self._connection_error is None:
                    self._connection_error = e
            self._signal_oob_stop()
            grace_s = _SEND_ERROR_CLOSE_GRACE_S
            if self.run_timeout_s is not None:
                grace_s = min(grace_s, self.run_timeout_s / 2.0)
            if not self._ws_close_event.wait(timeout=grace_s):
                self._abort_after_send_error(e, check_closed=True)
        except Exception as e:
            logging.debug("Error during send_inputs: %s", e)
            self._abort_after_send_error(e, check_closed=False)

    def _stream_and_close_if_connected(
        self,
        audio_payload: dict[str, Any] | list[dict[str, Any]] | None,
        idx: int,
        wait_fn: typing.Callable[[], None],
        *,
        non_audio_item: dict[str, Any] | None = None,
        on_before_audio: typing.Callable[[], None] | None = None,
    ) -> None:
        """Streams a turn payload, waits, and initiates a clean client close."""
        with self.lock:
            self.is_sending_audio = True
        try:
            expected_idx = self.max_server_turn_idx + 1
            self.agent_turn_manager.prepare_for_turn(
                expected_turn_index=expected_idx
            )
            if audio_payload is not None:
                if on_before_audio is not None:
                    self._stream_input_payload(
                        audio_payload,
                        idx,
                        leading_silence=True,
                        trailing_silence=False,
                        on_before_audio=on_before_audio,
                    )
                else:
                    self._stream_input_payload(
                        audio_payload,
                        idx,
                        leading_silence=True,
                        trailing_silence=False,
                    )
            elif non_audio_item:
                query_json = self._serialize_session_input(non_audio_item)
                with self._ws_send_lock:
                    if self._is_socket_ready() and self.ws_app is not None:
                        self.ws_app.send(query_json)
            if not self._is_socket_ready():
                return
            wait_fn()
            if not self._is_socket_ready():
                if not self.interactive and (
                    self._server_ended_session or self._self_terminated_transfer
                ):
                    self._save_and_increment_agent_audio()
                return
            if not self.interactive:
                self._save_and_increment_agent_audio()
            self._initiate_client_close()
        finally:
            with self.lock:
                self.is_sending_audio = False

    def _send_single_input(self, input_item: dict[str, Any], idx: int) -> None:
        if "barge_in_next" in input_item:
            self._send_barge_in_pair(input_item, idx)
            return

        pause_s = input_item.get("pause_s")
        if pause_s is not None:
            pause_sec = _validate_non_negative_finite("pause_s", pause_s)
            if self._has_input_audio_config():
                with self.lock:
                    self.is_sending_audio = True
                try:
                    self._send_silence_chunks(round(pause_sec * 10))
                finally:
                    with self.lock:
                        self.is_sending_audio = False
            elif pause_sec > 0.0:
                self._stop_oob_event.wait(timeout=pause_sec)
            return

        has_audio = "audio" in input_item and input_item["audio"] is not None
        audio_payload: dict[str, Any] | list[dict[str, Any]] | None = None
        if has_audio:
            raw_audio_val = input_item["audio"]
            audio_payload = (
                raw_audio_val
                if isinstance(raw_audio_val, (dict, list))
                else {"audio": raw_audio_val}
            )

        dtmf_oob = str(input_item.get("concurrent_dtmf") or "")
        turn_oob_cancel: threading.Event | None = None
        turn_oob_threads: list[threading.Thread] = []
        on_before_audio: typing.Callable[[], None] | None = None
        if dtmf_oob and audio_payload is not None:
            raw_oob_delay = input_item.get("oob_dtmf_delay_s")
            delay_s = _validate_non_negative_finite(
                "oob_dtmf_delay_s",
                DEFAULT_OOB_DTMF_DELAY_S
                if raw_oob_delay is None
                else raw_oob_delay,
            )
            turn_oob_cancel = threading.Event()

            def _spawn_turn_oob(
                digits: str = dtmf_oob,
                delay: float = delay_s,
                cancel: threading.Event = turn_oob_cancel,
            ) -> None:
                turn_oob_threads.append(
                    self._start_oob_dtmf(digits, delay, cancel)
                )

            on_before_audio = _spawn_turn_oob

        non_audio_item = (
            {
                k: v
                for k, v in input_item.items()
                if k not in _CLIENT_TURN_CONTROL_KEYS and k != "audio"
            }
            if audio_payload is None
            else None
        )

        try:
            close_after_silence_s = input_item.get("close_after_silence_s")
            if close_after_silence_s is not None:
                silence_sec = _validate_non_negative_finite(
                    "close_after_silence_s", close_after_silence_s
                )
                silence_chunks = round(silence_sec * 10)

                def _wait_silence() -> None:
                    if self._has_input_audio_config():
                        self._send_silence_chunks(silence_chunks)
                    elif silence_sec > 0.0:
                        self._stop_oob_event.wait(timeout=silence_sec)

                self._stream_and_close_if_connected(
                    audio_payload,
                    idx,
                    _wait_silence,
                    non_audio_item=non_audio_item,
                    on_before_audio=on_before_audio,
                )
                return

            hangup_after_ms = input_item.get("hangup_after_ms")
            if hangup_after_ms is None and input_item.get("hangup"):
                hangup_after_ms = 0
            if hangup_after_ms is not None:
                hangup_ms = _validate_non_negative_finite(
                    "hangup_after_ms", hangup_after_ms
                )
                hangup_delay_s = hangup_ms / 1000.0
                self._stream_and_close_if_connected(
                    audio_payload,
                    idx,
                    lambda: (
                        self._stop_oob_event.wait(timeout=hangup_delay_s)
                        if hangup_delay_s > 0.0
                        else None
                    ),
                    non_audio_item=non_audio_item,
                    on_before_audio=on_before_audio,
                )
                return

            if audio_payload is not None:
                self._send_audio_message(
                    audio_payload, idx, on_before_audio=on_before_audio
                )
                return
        finally:
            if turn_oob_cancel is not None:
                turn_oob_cancel.set()
            for oob_thread in turn_oob_threads:
                oob_thread.join(timeout=1.0)
            if turn_oob_cancel is not None or turn_oob_threads:
                with self._oob_threads_lock:
                    if (
                        turn_oob_cancel is not None
                        and turn_oob_cancel in self._oob_cancel_events
                    ):
                        self._oob_cancel_events.remove(turn_oob_cancel)
                    for oob_thread in turn_oob_threads:
                        if oob_thread in self._oob_threads:
                            self._oob_threads.remove(oob_thread)

        # Handle non-audio structured inputs (event, text, dtmf, variables)
        try:
            proto_item = {
                k: v
                for k, v in input_item.items()
                if k not in _CLIENT_TURN_CONTROL_KEYS
            }
            query_json = self._serialize_session_input(proto_item)
            # Prepare the turn manager before sending so a fast server
            # turn_completed cannot be wiped by the reset.
            will_continue = bool(
                proto_item.get("will_continue")
                or proto_item.get("willContinue")
            )
            is_turn_input = not will_continue and any(
                k in proto_item for k in ("text", "event", "dtmf")
            )
            if is_turn_input:
                expected_idx = self.max_server_turn_idx + 1
                self.agent_turn_manager.prepare_for_turn(
                    expected_turn_index=expected_idx
                )
            logging.debug("Sending non-audio input: %s", query_json)
            with self._ws_send_lock:
                if self._is_socket_ready() and self.ws_app is not None:
                    self.ws_app.send(query_json)
                else:
                    return

            if is_turn_input:
                is_last_batch_turn = (
                    not self.interactive
                    and self.inputs is not None
                    and idx == len(self.inputs) - 1
                )
                if is_last_batch_turn:
                    with self.lock:
                        self._all_inputs_sent = True
                logging.debug(
                    "Waiting for agent to finish processing turn %d...",
                    idx,
                )
                while not self.agent_turn_manager.is_agent_done_talking():
                    if self._is_session_aborted() or self._server_ended_session:
                        break
                    if self._self_terminated_transfer:
                        self._stop_oob_event.wait(
                            timeout=max(CHUNK_DELAY, 0.01)
                        )
                        continue
                    # Keep caller audio flowing so CES records audio replies.
                    if not self.interactive and self._has_input_audio_config():
                        self._send_silence(1)
                    elif self.interactive:
                        time.sleep(0.1)
                    else:
                        time.sleep(1)

                if self._is_session_aborted():
                    return

                if not self.interactive:
                    self._save_and_increment_agent_audio()

                if self._server_ended_session or self._self_terminated_transfer:
                    return

                if not is_last_batch_turn:
                    time.sleep(1)
            elif "variables" in proto_item and not will_continue:
                logging.debug(
                    "Sent variables, pausing to allow state update..."
                )
                time.sleep(0.5)

        except (OSError, websocket.WebSocketException):
            raise
        except Exception as e:
            logging.debug("Failed to send generic input %s: %s", input_item, e)

    def _save_agent_audio_for_index(
        self, turn_index: int, max_duration_ms: float | None = None
    ) -> dict[int, str]:
        with self.audio_lock:
            buffer = bytes(self.turn_audio_buffers.get(turn_index, b""))

        if max_duration_ms is not None and max_duration_ms >= 0:
            max_bytes = (
                int((max_duration_ms / 1000.0) * SAMPLE_RATE) * SAMPLE_WIDTH
            )
            buffer = buffer[:max_bytes]

        if buffer and self.capture_agent_audio:
            session_name = str(self._get_config_val("session", "") or "")
            session_id = Common._get_session_id(session_name) or str(
                uuid.uuid4()
            )
            current_turn = (self.turn_num or 0) + turn_index
            os.makedirs(f"/tmp/scrapi_evals/{session_id}", exist_ok=True)
            wav_filename = (
                f"/tmp/scrapi_evals/{session_id}/turn_{current_turn}_agent.wav"
            )
            try:
                with wave.open(wav_filename, "wb") as wav_file:
                    wav_file.setnchannels(1)
                    wav_file.setsampwidth(2)
                    wav_file.setframerate(16000)
                    wav_file.writeframes(buffer)
                self.turn_audio_paths[turn_index] = wav_filename
                logging.info(f"Wrote agent turn audio to {wav_filename}")
            except Exception as audio_err:
                logging.error(
                    f"Failed to write WAV file {wav_filename}: {audio_err}"
                )

        if turn_index in self.turn_audio_paths:
            return {0: self.turn_audio_paths[turn_index]}
        return {}

    def _save_and_increment_agent_audio(self) -> None:
        with self.audio_lock:
            turn_index = self.current_agent_turn_idx
            self.current_agent_turn_idx += 1
        self._save_agent_audio_for_index(turn_index)

    def _on_open(self, ws: typing.Any) -> None:
        logging.debug("WebSocket connection opened")
        self._send_inputs_thread = threading.Thread(
            target=self._send_inputs, daemon=True
        )
        self._send_inputs_thread.start()
        if self.interactive:
            threading.Thread(target=self._silence_loop, daemon=True).start()

    def _silence_loop(self) -> None:
        while True:
            if (
                self._is_session_aborted()
                or self._server_ended_session
                or self._self_terminated_transfer
                or not self.ws_app
                or not self.ws_app.sock
                or not self.ws_app.sock.connected
            ):
                break

            with self.lock:
                should_send = self.config_sent and not self.is_sending_audio

            if should_send:
                try:
                    self._send_silence(1)
                except Exception as ex:
                    logging.debug("Silence loop error: %s", ex)
                    break
            else:
                time.sleep(0.1)

    def _try_handle_pure_audio_output(self, raw_output: dict[str, Any]) -> bool:
        audio_b64 = raw_output.get("audio")
        if (
            not isinstance(audio_b64, str)
            or not audio_b64
            or not (raw_output.keys() <= _PURE_AUDIO_OUTPUT_KEYS)
            or ("turnIndex" in raw_output and "turn_index" in raw_output)
        ):
            return False

        raw_turn_idx = raw_output.get(
            "turnIndex", raw_output.get("turn_index", 0)
        )
        if not isinstance(raw_turn_idx, int) or isinstance(raw_turn_idx, bool):
            return False
        turn_idx = raw_turn_idx

        try:
            raw_audio = base64.b64decode(audio_b64, validate=True)
        except binascii.Error:
            return False
        if not raw_audio:
            return False

        audio_rms: float | None = None
        if self.interactive or self._barge_in_pair_active:
            speech_active = (
                self.agent_turn_manager.has_received_audio()
                and not self.agent_turn_manager.turn_completed_flag
            )
            if not speech_active:
                audio_rms = self.agent_turn_manager._calculate_rms(raw_audio)
                if audio_rms < VAD_RMS_THRESHOLD:
                    logging.debug(
                        "Ignoring empty/silent server response packet."
                    )
                    return True

        self.max_server_turn_idx = max(self.max_server_turn_idx, turn_idx)

        if (
            self._barge_in_pair_active
            and self._turn_n_server_idx is None
            and turn_idx >= (self.agent_turn_manager.current_turn_index or 1)
        ):
            self._turn_n_server_idx = turn_idx

        if (
            self._barge_in_pair_active
            and self._turn_n_server_idx is not None
            and turn_idx > self._turn_n_server_idx
        ):
            session_output = types.SessionOutput(
                turn_index=turn_idx, audio=raw_audio
            )
            with self._barge_in_lock:
                self.outputs.append(session_output)
                self.next_turn_outputs.append(session_output)
                with self.audio_lock:
                    next_idx = self.current_agent_turn_idx + 1
                    if next_idx not in self.turn_audio_buffers:
                        self.turn_audio_buffers[next_idx] = bytearray()
                    self.turn_audio_buffers[next_idx].extend(raw_audio)
                if self._barge_in_phase == "turn_n1":
                    self.agent_turn_manager.add_audio(raw_audio)
            return True

        if self.interactive and not self.agent_turn_manager.update_turn_index(
            turn_idx
        ):
            return True

        if self.interactive:
            self.agent_turn_manager.is_welcome_turn = turn_idx <= 1

        session_output = types.SessionOutput(
            turn_index=turn_idx, audio=raw_audio
        )
        self.outputs.append(session_output)
        self.current_turn_outputs.append(session_output)

        self.agent_turn_manager.add_audio(raw_audio, rms=audio_rms)
        with self.audio_lock:
            if self.current_agent_turn_idx not in self.turn_audio_buffers:
                self.turn_audio_buffers[self.current_agent_turn_idx] = (
                    bytearray()
                )
            self.turn_audio_buffers[self.current_agent_turn_idx].extend(
                raw_audio
            )
        return True

    def _on_message(self, ws: typing.Any, message: typing.Any) -> None:
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            logging.debug("===============")
            logging.debug("Received message: %s...", message[:100])
        try:
            message_dict = json.loads(message)
            if isinstance(message_dict, dict) and len(message_dict) == 1:
                raw_output = message_dict.get(
                    "sessionOutput"
                ) or message_dict.get("session_output")
                if isinstance(
                    raw_output, dict
                ) and self._try_handle_pure_audio_output(raw_output):
                    return

            response_pb = types.BidiSessionServerMessage()._pb
            if self.interactive:
                output = message_dict.get("sessionOutput") or message_dict.get(
                    "session_output"
                )
                if isinstance(output, dict):
                    diag = output.get("diagnosticInfo") or output.get(
                        "diagnostic_info"
                    )
                    if isinstance(diag, dict):
                        if logging.getLogger().isEnabledFor(logging.DEBUG):
                            logging.debug("DIAG DUMP: %s", json.dumps(diag))
                        root_span = diag.get("rootSpan") or diag.get(
                            "root_span"
                        )
                        if isinstance(root_span, dict):
                            root_span.pop("execution_steps", None)
                            root_span.pop("executionSteps", None)

            json_format.ParseDict(
                message_dict,
                response_pb,
                ignore_unknown_fields=True,
            )
            response = types.BidiSessionServerMessage(response_pb)

            has_interruption = False
            barge_in_val = False
            sig = getattr(response, "interruption_signal", None)
            if sig is not None and (
                (
                    getattr(response, "_pb", None)
                    and response._pb.HasField("interruption_signal")
                )
                or bool(sig)
            ):
                has_interruption = True
                barge_in_val = bool(getattr(sig, "barge_in", False))
            raw_sig = message_dict.get(
                "interruptionSignal"
            ) or message_dict.get("interruption_signal")
            if raw_sig is not None:
                has_interruption = True
                if isinstance(raw_sig, dict):
                    barge_in_val = bool(
                        raw_sig.get(
                            "bargeIn", raw_sig.get("barge_in", barge_in_val)
                        )
                    )
                elif isinstance(raw_sig, bool):
                    barge_in_val = raw_sig

            if has_interruption:
                if not barge_in_val:
                    logging.debug(
                        "Ignoring non-barge-in interruption_signal "
                        "(barge-in=False)."
                    )
                elif (
                    self._barge_in_pair_active
                    and not self.agent_turn_manager.is_barge_in_triggered()
                ):
                    if self.agent_turn_manager.has_received_audio():
                        logging.warning(
                            "Ignoring pre-trigger interruption_signal "
                            "(barge-in=True) received after Turn N audio "
                            "started but before barge_in_after_ms."
                        )
                    else:
                        logging.debug(
                            "Ignoring pre-barge-in interruption_signal "
                            "(barge-in=True) before Turn N barge-in trigger."
                        )
                else:
                    logging.info(
                        "Received server interruption_signal (barge-in=%s)",
                        barge_in_val,
                    )
                    self.agent_turn_manager.mark_interrupted(
                        barge_in=barge_in_val
                    )

            has_session_output = bool(response.session_output) or (
                hasattr(response, "_pb")
                and response._pb.HasField("session_output")
                and self._output_has_end_session(response.session_output)
            )
            if has_session_output:
                audio_rms: float | None = None
                if self.interactive or self._barge_in_pair_active:
                    speech_active = (
                        self.agent_turn_manager.has_received_audio()
                        and not self.agent_turn_manager.turn_completed_flag
                    )
                    chunk_audio = getattr(
                        response.session_output, "audio", None
                    )
                    if chunk_audio and not speech_active:
                        audio_rms = self.agent_turn_manager._calculate_rms(
                            chunk_audio
                        )
                    if self._is_empty_output(
                        response.session_output,
                        audio_rms=audio_rms,
                        speech_active=speech_active,
                    ):
                        logging.debug(
                            "Ignoring empty/silent server response packet."
                        )
                        return

                output_has_end_session = self._output_has_end_session(
                    response.session_output
                )
                if output_has_end_session:
                    self._server_ended_session = True
                    self._signal_oob_stop()

                turn_idx = response.session_output.turn_index
                self.max_server_turn_idx = max(
                    self.max_server_turn_idx, turn_idx
                )

                if (
                    self._barge_in_pair_active
                    and not self._self_terminated_transfer
                    and self._output_ends_session(response.session_output)
                ):
                    self._self_terminated_transfer = True
                    self.next_turn_completed_flag = True

                if (
                    self._barge_in_pair_active
                    and self._turn_n_server_idx is None
                    and turn_idx
                    >= (self.agent_turn_manager.current_turn_index or 1)
                ):
                    self._turn_n_server_idx = turn_idx

                if (
                    self._barge_in_pair_active
                    and self._turn_n_server_idx is not None
                    and turn_idx > self._turn_n_server_idx
                ):
                    with self._barge_in_lock:
                        self.outputs.append(response.session_output)
                        self.next_turn_outputs.append(response.session_output)
                        with self.audio_lock:
                            next_idx = self.current_agent_turn_idx + 1
                            if next_idx not in self.turn_audio_buffers:
                                self.turn_audio_buffers[next_idx] = bytearray()
                            if response.session_output.audio:
                                self.turn_audio_buffers[next_idx].extend(
                                    response.session_output.audio
                                )
                        if (
                            response.session_output.turn_completed
                            or output_has_end_session
                        ):
                            self.next_turn_completed_flag = True

                        if self._barge_in_phase == "turn_n1":
                            if response.session_output.audio:
                                self.agent_turn_manager.add_audio(
                                    response.session_output.audio
                                )
                            if (
                                response.session_output.turn_completed
                                or output_has_end_session
                            ):
                                self.agent_turn_manager.mark_turn_completed()
                    return

                if (
                    self.interactive
                    and not output_has_end_session
                    and not self.agent_turn_manager.update_turn_index(turn_idx)
                ):
                    return

                if self.interactive:
                    self.agent_turn_manager.is_welcome_turn = turn_idx <= 1

                self.outputs.append(response.session_output)
                self.current_turn_outputs.append(response.session_output)

                if response.session_output.audio:
                    self.agent_turn_manager.add_audio(
                        response.session_output.audio, rms=audio_rms
                    )
                    with self.audio_lock:
                        if (
                            self.current_agent_turn_idx
                            not in self.turn_audio_buffers
                        ):
                            self.turn_audio_buffers[
                                self.current_agent_turn_idx
                            ] = bytearray()
                        self.turn_audio_buffers[
                            self.current_agent_turn_idx
                        ].extend(response.session_output.audio)

                if self.interactive and (
                    getattr(response.session_output, "text", None)
                    or getattr(response.session_output, "diagnostic_info", None)
                ):
                    self._current_turn_text_outputs.append(
                        response.session_output
                    )
                    self._update_estimated_duration()

                # A self-terminating transfer payload hands off without
                # end_session; the server streams TTS and attaches
                # diagnostic_info (final-turn tool calls + root_span) on the
                # subsequent turn_completed frame before closing the socket.
                # Mark the transfer now and defer flushing until turn_completed
                # (or socket close/error if the server closes without one).
                if (
                    not self._self_terminated_transfer
                    and self._output_ends_session(response.session_output)
                ):
                    self._self_terminated_transfer = True

                if response.session_output.turn_completed:
                    logging.debug(
                        "Agent turn network payload completed. "
                        "Waiting for audio playback."
                    )
                    self.agent_turn_manager.mark_turn_completed()

                    if not self.interactive or self._defer_turn_flush:
                        return

                    if self.response_queue is not None:
                        self._flush_current_turn_to_queue()
                        if self._self_terminated_transfer:
                            self.response_queue.put({"session_ended": True})
                        elif output_has_end_session:
                            self.response_queue.put(
                                {
                                    "session_ended": True,
                                    "end_session": (
                                        response.session_output.end_session
                                    ),
                                }
                            )
                    else:
                        self._save_agent_audio_for_index(
                            self.current_agent_turn_idx
                        )
                        self.current_agent_turn_idx += 1
                elif output_has_end_session:
                    self.agent_turn_manager.mark_turn_completed()
                    if (
                        self.interactive
                        and not self._defer_turn_flush
                        and self.response_queue is not None
                    ):
                        if any(
                            not self._output_has_end_session(out)
                            or self._output_has_diagnostic_info(out)
                            for out in self.current_turn_outputs
                        ):
                            self._flush_current_turn_to_queue()
                        else:
                            self.current_turn_outputs = []
                            self._current_turn_text_outputs = []
                        self.response_queue.put(
                            {
                                "session_ended": True,
                                "end_session": (
                                    response.session_output.end_session
                                ),
                            }
                        )

            has_end_session = (
                response._pb.HasField("end_session")
                if hasattr(response, "_pb")
                else bool(getattr(response, "end_session", None))
            )
            if has_end_session:
                self._server_ended_session = True
                self._signal_oob_stop()
                if self._defer_turn_flush:
                    with self._barge_in_lock:
                        target_outputs = (
                            self.next_turn_outputs
                            if self._barge_in_phase == "turn_n1"
                            else self.current_turn_outputs
                        )
                        if not any(
                            self._output_has_end_session(out)
                            for out in target_outputs
                        ):
                            target_outputs.append(
                                types.SessionOutput(
                                    end_session=response.end_session
                                )
                            )
                        if self._barge_in_phase == "turn_n1":
                            self.next_turn_completed_flag = True
                    self.agent_turn_manager.mark_turn_completed()
                else:
                    self.agent_turn_manager.mark_turn_completed()
                    if self.response_queue is not None:
                        if self.current_turn_outputs:
                            turn_audio_path = self._save_agent_audio_for_index(
                                self.current_agent_turn_idx
                            )
                            outputs_copy = list(self.current_turn_outputs)
                            if not any(
                                self._output_has_end_session(out)
                                for out in outputs_copy
                            ):
                                outputs_copy.append(
                                    types.SessionOutput(
                                        end_session=response.end_session
                                    )
                                )
                            self.current_turn_outputs = []
                            self._current_turn_text_outputs = []
                            self.current_agent_turn_idx += 1
                            self.response_queue.put(
                                ScrapiRunSessionResponse(
                                    original_response=types.RunSessionResponse(
                                        outputs=outputs_copy
                                    ),
                                    agent_audio_paths=turn_audio_path,
                                )
                            )
                        self.response_queue.put(
                            {
                                "session_ended": True,
                                "end_session": response.end_session,
                            }
                        )

        except Exception as e:
            logging.debug("Failed to parse message: %s", e)

    def _flush_current_turn_to_queue(self) -> None:
        """Saves captured audio and enqueues buffered turn outputs once."""
        if self.response_queue is None or not self.current_turn_outputs:
            return
        turn_audio_path = self._save_agent_audio_for_index(
            self.current_agent_turn_idx
        )
        outputs_copy = list(self.current_turn_outputs)
        self.current_turn_outputs = []
        self._current_turn_text_outputs = []
        self.current_agent_turn_idx += 1
        self.response_queue.put(
            ScrapiRunSessionResponse(
                original_response=types.RunSessionResponse(
                    outputs=outputs_copy
                ),
                agent_audio_paths=turn_audio_path,
            )
        )

    @staticmethod
    def _output_ends_session(session_output: typing.Any) -> bool:
        """True if a session_output carries a self-terminating transfer."""
        payload = getattr(session_output, "payload", None)
        if not payload:
            return False
        return payload_ends_session(expand_pb_struct(payload))

    @staticmethod
    def _output_has_end_session(session_output: typing.Any) -> bool:
        """True if a session_output carries an end_session field."""
        if hasattr(session_output, "_pb"):
            return bool(session_output._pb.HasField("end_session"))
        if isinstance(session_output, dict):
            return (
                session_output.get("end_session") is not None
                or session_output.get("endSession") is not None
            )
        return getattr(session_output, "end_session", None) is not None

    @staticmethod
    def _output_has_diagnostic_info(session_output: typing.Any) -> bool:
        """True if a session_output carries non-empty diagnostic_info."""
        return bool(getattr(session_output, "diagnostic_info", None))

    def _is_empty_output(
        self,
        session_output: typing.Any,
        audio_rms: float | None = None,
        speech_active: bool = False,
    ) -> bool:
        """Checks if a session_output is an empty comfort-noise/ack packet."""
        if session_output is None:
            return True
        if self._output_has_end_session(session_output):
            return False
        if not session_output:
            return True
        if getattr(session_output, "turn_completed", False):
            return False
        if bool(getattr(session_output, "text", None)):
            return False
        if bool(getattr(session_output, "payload", None)):
            return False
        diag = getattr(session_output, "diagnostic_info", None)
        if diag and (
            getattr(diag, "messages", None)
            or (
                getattr(diag, "root_span", None)
                and getattr(diag.root_span, "child_spans", None)
            )
        ):
            return False
        audio = getattr(session_output, "audio", None)
        if audio:
            if speech_active:
                return False
            rms = (
                audio_rms
                if audio_rms is not None
                else self.agent_turn_manager._calculate_rms(audio)
            )
            if rms >= VAD_RMS_THRESHOLD:
                return False
        return True

    def _should_skip_output(self, response: typing.Any) -> bool:
        """Filters comfort-noise/ack packets and stale-turn output.

        Only used in single-stream mode, where the persistent connection
        also carries keepalive silence and out-of-turn packets.
        """
        if self._is_empty_output(response.session_output):
            logging.debug("Ignoring empty/silent server response packet.")
            return True

        turn_idx = response.session_output.turn_index
        self.max_server_turn_idx = max(self.max_server_turn_idx, turn_idx)
        if not self.agent_turn_manager.update_turn_index(turn_idx):
            return True

        self.agent_turn_manager.is_welcome_turn = turn_idx <= 1
        return False

    def _update_estimated_duration(self) -> None:
        """Updates the estimated speech duration from text received so far."""
        outputs = self._current_turn_text_outputs or self.current_turn_outputs
        parsed = ParsedSessionResponse(outputs)
        agent_text = parsed.consolidated_agent_text
        if agent_text:
            word_count = len(agent_text.split())
            # Heuristic: 140 WPM (2.33 words/sec) + 1.5s padding
            estimated_duration = (word_count / 2.33) + 1.5
            logging.debug(
                "Calculated text speech duration: %d words -> %.2f seconds",
                word_count,
                estimated_duration,
            )
            self.agent_turn_manager.expected_duration_seconds = (
                estimated_duration
            )

    def _on_error(self, ws: typing.Any, error: typing.Any) -> None:
        logging.debug("WebSocket error: %s", error)
        parsed_close = self._parse_close_frame(error)
        if parsed_close is not None:
            code, reason = parsed_close
            with self.lock:
                self._close_status_code = code
                self._close_msg = reason
                self._ws_closed = True
            self._signal_oob_stop()
            self.agent_turn_manager.mark_turn_completed()
            return

        # Stash connection-level errors without overwriting an earlier primary
        # error (for example a timeout followed by a teardown exception).
        with self.lock:
            if self._connection_error is None:
                self._connection_error = error
            self._ws_closed = True
            skip_queue = self._send_error_notified
            expected_teardown = (
                self._self_terminated_transfer
                or self._server_ended_session
                or self._client_initiated_close
            )
            if (
                self.response_queue is not None
                and not expected_teardown
                and not skip_queue
            ):
                self._error_notified_queue = True
        self._signal_oob_stop()
        self.agent_turn_manager.mark_turn_completed()
        if self.response_queue is not None and not skip_queue:
            if expected_teardown:
                # A self-terminating transfer, server end_session, or explicit
                # client hangup already ended the session; the socket close
                # that follows is expected teardown, not a connection failure.
                if not self._defer_turn_flush:
                    if self.interactive and self.current_turn_outputs:
                        self._flush_current_turn_to_queue()
                    self.response_queue.put({"session_ended": True})
            else:
                self.response_queue.put(
                    {
                        "session_ended": True,
                        "connection_error": error,
                    }
                )

    def _on_close(
        self,
        ws: typing.Any,
        close_status_code: typing.Any,
        close_msg: typing.Any,
    ) -> None:
        logging.debug(
            "WebSocket connection closed with code %s and reason: %s",
            close_status_code,
            close_msg,
        )
        # Stash close status without wiping a close frame already decoded from
        # an ABNF close frame in _on_error.
        with self.lock:
            if close_status_code is not None or self._close_status_code is None:
                self._close_status_code = close_status_code
            if close_msg is not None or self._close_msg is None:
                self._close_msg = close_msg
            effective_code = self._close_status_code
            effective_msg = self._close_msg
            self._ws_closed = True
            self._on_close_started = True
            aborted_by_send = self._aborted_by_send_error
            skip_queue = self._send_error_notified
            expected_teardown = (
                self._self_terminated_transfer
                or self._server_ended_session
                or self._client_initiated_close
            )
        self._signal_oob_stop()
        self.agent_turn_manager.mark_turn_completed()
        if self.response_queue is not None and not skip_queue:
            is_clean_close = (
                effective_code in _CLEAN_WS_CLOSE_CODES and not aborted_by_send
            ) or expected_teardown
            if (
                self.interactive
                and not self._defer_turn_flush
                and self.current_turn_outputs
                and is_clean_close
            ):
                self._flush_current_turn_to_queue()
            if not (
                self._defer_turn_flush
                and (
                    self._self_terminated_transfer or self._server_ended_session
                )
            ):
                self.response_queue.put(
                    {
                        "session_ended": True,
                        "connection_closed": True,
                        "close_status_code": effective_code,
                        "close_msg": effective_msg,
                    }
                )
        self._ws_close_event.set()

    def run(self) -> typing.Any:
        self._build_session_config()
        self._stop_oob_event.clear()
        self._ws_close_event.clear()
        with self.lock:
            self._client_initiated_close = False
            self._all_inputs_sent = False
            self._on_close_started = False
            self._aborted_by_send_error = False
            self._send_error_notified = False
            self._error_notified_queue = False
            self._completed_audio_sends = 0
            self._send_inputs_thread = None
            self._shutdown_ws_sock = None
        with self._oob_threads_lock:
            self._oob_threads.clear()
            self._oob_cancel_events.clear()
        logging.debug("Connecting to WebSocket: %s", self.uri)
        self.ws_app = websocket.WebSocketApp(
            self.uri,
            header={
                "Authorization": f"Bearer {self.token}",
                "User-Agent": self.user_agent,
            },
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )

        wst = threading.Thread(
            target=self.ws_app.run_forever,
            kwargs={
                "sslopt": {"context": self._get_ws_ssl_context()},
                "skip_utf8_validation": True,
            },
        )
        wst.daemon = True
        wst.start()

        if self.input_queue is not None:
            logging.debug("BidiSessionHandler started in non-blocking mode.")
            return wst

        timeout_s = (
            _BIDI_RUN_TIMEOUT_S
            if self.run_timeout_s is None
            else self.run_timeout_s
        )
        timed_out = False
        try:
            logging.debug("Waiting for session to complete...")
            wst.join(timeout=timeout_s)
            if wst.is_alive():
                timed_out = True
                logging.warning(
                    "Bidi session exceeded %ss without completing; "
                    "forcing close.",
                    timeout_s,
                )
                with self.lock:
                    if self._connection_error is None:
                        self._connection_error = TimeoutError(
                            f"bidi run timed out after {timeout_s}s "
                            "(no end-of-turn or close)"
                        )
                    self._ws_closed = True
                self.agent_turn_manager.mark_turn_completed()
                self._close_socket(send_close_frame=False)
                wst.join(timeout=5)
        finally:
            self.stop_background_tasks(join_sender=not timed_out)

        is_routine_goodbye = (
            self._close_status_code == 1008
            and "goodbye" in (self._close_msg or "").lower()
        )
        is_routine_eof = self._close_status_code is None and isinstance(
            self._connection_error,
            (
                websocket.WebSocketConnectionClosedException,
                ssl.SSLEOFError,
            ),
        )
        routine_post_completion_close = (
            not timed_out
            and not self._aborted_by_send_error
            and self._all_inputs_sent
            and bool(self.outputs)
            and (is_routine_goodbye or is_routine_eof)
        )
        expected_close = (
            self._server_ended_session
            or self._self_terminated_transfer
            or self._client_initiated_close
            or routine_post_completion_close
        )

        # Check for abnormal WebSocket closures
        if (
            self._close_status_code is not None
            and self._close_status_code not in _WS_CLEAN_CLOSE_CODES
            and not expected_close
        ):
            raw = self._close_msg or ""
            kind_match = _BIDI_KIND_RE.search(raw)
            trace_match = _BIDI_TRACE_RE.search(raw)
            kind = kind_match.group(1) if kind_match else None
            trace_id = trace_match.group(1) if trace_match else None
            summary = (
                f"CXAS bidi session closed by server "
                f"(code={self._close_status_code}"
                + (f", kind={kind}" if kind else "")
                + (f", trace_id={trace_id}" if trace_id else "")
                + ")"
            )
            raise BidiSessionError(
                summary,
                close_status_code=self._close_status_code,
                close_msg=raw,
                server_error_kind=kind,
                server_trace_id=trace_id,
            )

        # Handle timeouts and unexpected connection errors without close frames
        clean_server_close = (
            not self._aborted_by_send_error
            and self._close_status_code in _CLEAN_WS_CLOSE_CODES
            and isinstance(
                self._connection_error,
                (OSError, websocket.WebSocketException),
            )
        )
        unexpected_conn_err = (
            self._connection_error is not None
            and not expected_close
            and not clean_server_close
        )
        if timed_out or unexpected_conn_err:
            raise BidiSessionError(
                f"CXAS bidi connection error: {self._connection_error}",
                close_status_code=None,
                close_msg=str(self._connection_error),
            )

        if (
            self.required_audio_sends is not None
            and self._completed_audio_sends < self.required_audio_sends
        ):
            raise BidiSessionError(
                "CXAS bidi session ended before streaming required audio "
                f"(sent={self._completed_audio_sends}, "
                f"required={self.required_audio_sends})",
                close_status_code=self._close_status_code,
                close_msg=self._close_msg or "",
            )

        original_response = types.RunSessionResponse(outputs=self.outputs)
        return ScrapiRunSessionResponse(
            original_response=original_response,
            agent_audio_paths=self.turn_audio_paths,
        )


class BidiInteractiveSession:
    """Manages a persistent Bidi WebSocket session with GECX.

    Single-stream mode: the connection stays open across turns and
    supports dynamic multi-turn interactions.
    """

    def __init__(
        self,
        sessions_client: Any,
        session_id: str,
        config: dict[str, Any] | types.SessionConfig,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float = 15.0,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float = 5.0,
        skip_playback_wait: bool = True,
        voice_config: dict[str, Any] | None = None,
        ws_host: str | None = None,
    ) -> None:
        self.sessions_client = sessions_client
        self.session_id = session_id
        self.config = config
        self.capture_agent_audio = capture_agent_audio
        self.background_noise_file = background_noise_file
        self.bg_noise_snr = bg_noise_snr
        self.burst_noise_files = burst_noise_files
        self.burst_noise_snr = burst_noise_snr
        self.voice_config = voice_config

        self.input_queue = queue.Queue()
        self.response_queue = queue.Queue()

        resolved_ws_host = (
            ws_host
            if ws_host is not None
            else getattr(sessions_client, "ws_host", None)
        )
        if not isinstance(resolved_ws_host, str):
            resolved_ws_host = None

        self.handler = BidiSessionHandler(
            location=sessions_client.location,
            token=sessions_client.token,
            config=config,
            inputs=None,
            input_queue=self.input_queue,
            response_queue=self.response_queue,
            capture_agent_audio=capture_agent_audio,
            background_noise_file=background_noise_file,
            bg_noise_snr=bg_noise_snr,
            skip_playback_wait=skip_playback_wait,
            ws_host=resolved_ws_host,
        )
        self.wst = None

    def start(self) -> None:
        """Connects to the WebSocket gateway in the background."""
        self.wst = self.handler.run()
        # Wait a short moment to ensure thread has started and
        # websocket is opened.
        time.sleep(0.5)

    def _prepare_turn_input(
        self,
        text: str,
        variables: dict[str, Any] | None = None,
        audio_bytes: bytes | None = None,
    ) -> list[dict[str, Any]]:
        if self.sessions_client.rate_limiter:
            self.sessions_client.rate_limiter.wait_and_consume()

        if audio_bytes is not None:
            audio_payload: dict[str, Any] = {
                "audio": audio_bytes,
                "text": text,
            }
            if variables:
                audio_payload["variables"] = variables
            return [{"audio": audio_payload}]

        stripped = text.strip()
        lowered = stripped.lower()
        if lowered.startswith("event:"):
            event_name = stripped[len("event:") :].strip()
            items: list[dict[str, Any]] = []
            if variables:
                items.append({"variables": variables, "will_continue": True})
            items.append({"event": {"event": event_name}})
            return items
        elif lowered.startswith("dtmf:"):
            dtmf_digits = stripped[len("dtmf:") :].strip()
            items = []
            if variables:
                items.append({"variables": variables, "will_continue": True})
            items.append({"dtmf": dtmf_digits})
            return items
        else:
            audio_transformer = AudioTransformer()
            lang_code = "en-US"
            if variables and "locale" in variables:
                lang_code = variables["locale"]

            current_voice_config = (self.voice_config or {}).copy()
            if "language_code" not in current_voice_config:
                current_voice_config["language_code"] = lang_code

            input_data = audio_transformer.text_to_speech_bytes(
                text=text,
                credentials=self.sessions_client.creds,
                project_id=self.sessions_client.project_id,
                background_noise_file=self.background_noise_file,
                bg_noise_snr=self.bg_noise_snr,
                burst_noise_files=self.burst_noise_files,
                burst_noise_snr=self.burst_noise_snr,
                voice_config=current_voice_config,
            )
            if not input_data.get("audio_bytes"):
                raise RuntimeError(f"TTS produced no audio for {text!r}")

            audio_payload = {
                "audio": input_data["audio_bytes"],
                "text": input_data["text"],
            }
            if variables:
                audio_payload["variables"] = variables
            return [{"audio": audio_payload}]

    def _raise_if_connection_failed(
        self, response: Any, *, allow_closed: bool = False
    ) -> None:
        """Raises BidiSessionError on transport errors or abnormal closes."""
        if not isinstance(response, dict):
            return
        if response.get("connection_error") is not None:
            conn_err = response["connection_error"]
            raise BidiSessionError(
                f"CXAS bidi connection error: {conn_err}",
                close_status_code=response.get("close_status_code"),
                close_msg=response.get("close_msg"),
            )
        if response.get("connection_closed") and not allow_closed:
            close_code = response.get("close_status_code")
            close_msg = str(response.get("close_msg") or "")
            terminated_cleanly = (
                response.get("end_session") is not None
                or getattr(self.handler, "_self_terminated_transfer", False)
                is True
                or getattr(self.handler, "_server_ended_session", False) is True
                or getattr(self.handler, "_client_initiated_close", False)
                is True
            )
            if (
                not terminated_cleanly
                and close_code not in _CLEAN_WS_CLOSE_CODES
            ):
                kind_match = _BIDI_KIND_RE.search(close_msg)
                trace_match = _BIDI_TRACE_RE.search(close_msg)
                raise BidiSessionError(
                    "CXAS bidi session closed abnormally "
                    f"(code={close_code}, msg={close_msg!r})",
                    close_status_code=close_code,
                    close_msg=close_msg,
                    server_error_kind=(
                        kind_match.group(1) if kind_match else None
                    ),
                    server_trace_id=(
                        trace_match.group(1) if trace_match else None
                    ),
                )

    def send_turn(
        self,
        text: str,
        variables: dict[str, Any] | None = None,
        audio_bytes: bytes | None = None,
    ) -> Any:
        """Sends a user query (via raw audio bytes, event/dtmf, or TTS) and
        returns the agent's turn response.

        Raises:
            BidiSessionError: On WebSocket connection errors or abnormal close
                frames (codes outside ``{1000, 1001}`` unless preceded by
                server ``end_session`` or a self-terminating transfer).
            TimeoutError: If no response arrives within the queue timeout.
        """
        input_items = self._prepare_turn_input(
            text, variables=variables, audio_bytes=audio_bytes
        )
        for item in input_items:
            self.input_queue.put(item)

        try:
            response = self.response_queue.get(timeout=90)
            self._raise_if_connection_failed(response)
            return response
        except queue.Empty as err:
            logging.error(
                "Timeout waiting for agent turn response in "
                "BidiInteractiveSession"
            )
            raise TimeoutError(
                "Timeout waiting for agent response via WebSocket"
            ) from err

    def send_turn_with_barge_in(
        self,
        text: str,
        barge_in_text: str,
        barge_in_after_ms: int,
        variables: dict[str, Any] | None = None,
        barge_in_variables: dict[str, Any] | None = None,
        audio_bytes: bytes | None = None,
        barge_in_audio_bytes: bytes | None = None,
    ) -> tuple[Any, Any]:
        """Sends Turn N and schedules Turn N+1 to interrupt after
        barge_in_after_ms.

        Raises:
            BidiSessionError: On WebSocket connection errors or abnormal close
                frames during Turn N, or during Turn N+1 when Turn N did not
                already terminate the session.
            TimeoutError: If no response arrives within the queue timeout.
        """
        turn_n = self._prepare_turn_input(
            text, variables=variables, audio_bytes=audio_bytes
        )
        turn_n1 = self._prepare_turn_input(
            barge_in_text,
            variables=barge_in_variables,
            audio_bytes=barge_in_audio_bytes,
        )
        self.input_queue.put(
            {
                "turn": turn_n,
                "barge_in_next": turn_n1,
                "barge_in_after_ms": barge_in_after_ms,
            }
        )
        try:
            resp_n = self.response_queue.get(timeout=90)
            self._raise_if_connection_failed(resp_n)
            if isinstance(resp_n, dict) and resp_n.get("session_ended"):
                return resp_n, None

            turn_n_ended = (
                isinstance(resp_n, ScrapiRunSessionResponse)
                and ParsedSessionResponse(resp_n).session_ended
            )

            resp_n1 = self.response_queue.get(timeout=90)
            if turn_n_ended:
                self._raise_if_connection_failed(resp_n1, allow_closed=True)
                if isinstance(resp_n1, dict) and resp_n1.get(
                    "connection_closed"
                ):
                    resp_n1 = {"session_ended": True}
            else:
                self._raise_if_connection_failed(resp_n1)
            return resp_n, resp_n1
        except queue.Empty as err:
            logging.error(
                "Timeout waiting for barge-in responses in "
                "BidiInteractiveSession"
            )
            raise TimeoutError(
                "Timeout waiting for agent response via WebSocket"
            ) from err

    def close(self) -> None:
        """Closes the WebSocket connection cleanly."""
        with self.handler.lock:
            self.handler._client_initiated_close = True
            self.handler._ws_closed = True
        self.handler.agent_turn_manager.mark_turn_completed()
        self.input_queue.put(None)  # Sentinel to close sending loop
        self.handler._close_socket()
        if self.wst is not None:
            self.wst.join(timeout=5)
        self.handler.stop_background_tasks()


class Modality(str, Enum):
    TEXT = "text"
    AUDIO = "audio"


class Sessions(Common):
    _audio_preflight_lock = threading.Lock()
    _audio_preflight_passed: typing.ClassVar[set[str]] = set()
    _audio_preflight_failed: typing.ClassVar[dict[str, Exception]] = {}
    _audio_preflight_max_attempts: int = 6

    @classmethod
    def reset_audio_preflight_cache(cls) -> None:
        with cls._audio_preflight_lock:
            cls._audio_preflight_passed.clear()
            cls._audio_preflight_failed.clear()

    def __init__(
        self,
        app_name: str,
        deployment_id: str | None = None,
        rate_limiter: RateLimiter | None = None,
        ws_host: str | None = None,
        **kwargs: typing.Any,
    ) -> None:
        """Initializes the Sessions client.

        Args:
            app_name: App resource name.
            deployment_id: Optional default deployment ID.
            rate_limiter: Optional rate limiter applied before session calls.
            ws_host: Optional WebSocket host override (``host`` or
                ``host:port``) used for Bidi audio sessions. Validated
                eagerly; gRPC ``self.client`` continues using the default
                API endpoint.
            **kwargs: Forwarded to ``Common.__init__``.
        """
        normalized_ws_host = (
            _normalize_ws_host(ws_host) if ws_host is not None else None
        )
        super().__init__(app_name=app_name, **kwargs)

        # Initialize Sessions Client
        self.client = SessionServiceClient(
            transport=self.get_grpc_transport(SessionServiceClient),
            client_info=self.client_info,
        )

        self.app_name = app_name
        self.deployment_id = deployment_id
        self.rate_limiter = rate_limiter
        self.ws_host = normalized_ws_host
        self._creds_lock = threading.Lock()

    def _check_audio_requirements(self) -> None:
        """Checks if the necessary APIs are enabled and user has permissions."""
        if not self.project_id:
            raise ValueError(
                "Project ID could not be determined from the app_name. "
                "Audio preflight checks cannot be performed without a "
                "project ID."
            )

        project = self.project_id
        if project in self._audio_preflight_passed:
            return
        if project in self._audio_preflight_failed:
            raise self._audio_preflight_failed[project]

        with self._audio_preflight_lock:
            if project in self._audio_preflight_passed:
                return
            if project in self._audio_preflight_failed:
                raise self._audio_preflight_failed[project]

            for attempt in range(self._audio_preflight_max_attempts):
                try:
                    self._check_audio_requirements_once()
                    self._audio_preflight_passed.add(project)
                    return
                except PermissionError as e:
                    self._audio_preflight_failed[project] = e
                    raise
                except RuntimeError as e:
                    if "is not enabled" in str(e):
                        self._audio_preflight_failed[project] = e
                        raise
                    if attempt < self._audio_preflight_max_attempts - 1:
                        time.sleep(2**attempt)
                        continue
                    raise

    def _check_audio_requirements_once(self) -> None:
        services = ["ces.googleapis.com", "texttospeech.googleapis.com"]

        with self._creds_lock:
            try:
                self.creds.refresh(Request())
            except Exception as e:
                logger.debug(f"Failed to refresh credentials: {e}")

        headers = {"Authorization": f"Bearer {self.creds.token}"}

        http_forbidden = 403
        http_ok = 200

        for service in services:
            url = (
                f"https://serviceusage.googleapis.com/v1/projects/"
                f"{self.project_id}/services/{service}"
            )
            try:
                response = requests.get(url, headers=headers)
                if response.status_code == http_forbidden:
                    raise PermissionError(
                        f"Permission denied when checking service {service}. "
                        "Make sure you have permissions like "
                        "roles/serviceusage.serviceUsageConsumer."
                    )
                elif response.status_code != http_ok:
                    raise RuntimeError(
                        f"Failed to check service {service}. "
                        f"Status code: {response.status_code}"
                    )

                data = response.json()
                if data.get("state") != "ENABLED":
                    raise RuntimeError(
                        f"Service {service} is not enabled in project "
                        f"{self.project_id}. "
                        "Please enable it in the Google Cloud Console."
                    )
            except requests.RequestException as e:
                raise RuntimeError(
                    f"Network error when checking service {service}: {e}"
                ) from e

    def create_session_id(self) -> str:
        """Create a unique uuid4 string to use as the session ID."""
        return str(uuid.uuid4())

    @staticmethod
    def get_file_data(file_path: str) -> dict[str, Any]:
        """
        Reads a local file, returns a blob dict.
        """
        if not os.path.exists(file_path):
            logger.error(f"File not found at path: {file_path}")
            raise FileNotFoundError(
                f"The file specified at {file_path} was not found."
            )

        mime_type, _ = mimetypes.guess_type(file_path)
        if mime_type is None:
            mime_type = "application/octet-stream"

        with open(file_path, "rb") as f:
            raw_bytes = f.read()

        return {"mime_type": mime_type, "data": raw_bytes}

    @staticmethod
    def _expand_pb_struct(pb_struct: typing.Any) -> typing.Any:
        try:
            return json.loads(json_format.MessageToJson(pb_struct))
        except Exception:
            pass

        if hasattr(pb_struct, "items"):
            res = {}
            for k, v in pb_struct.items():
                res[k] = Sessions._expand_pb_struct(v)
            return res
        elif hasattr(pb_struct, "__iter__") and not isinstance(pb_struct, str):
            return [Sessions._expand_pb_struct(item) for item in pb_struct]
        else:
            return pb_struct

    def parse_result(self, res: Any) -> None:
        """
        Parses the CX Agent Studio session response to extract and print
        turn-by-turn interactions including User Queries, Agent Responses,
        Tool Calls, Tool Results, and Agent Transfers.
        Requires Jupyter Notebook or IPython environment for HTML rendering.
        """

        is_notebook = "ipykernel" in sys.modules

        if not is_notebook:
            # ANSI escape codes for terminal
            tool_call_font = "\033[1;31mTOOL CALL:\033[0m"
            tool_res_font = "\033[1;33mTOOL RESULT:\033[0m"
            query_font = "\033[1;32mUSER QUERY:\033[0m"
            response_font = "\033[1;35mAGENT RESPONSE:\033[0m"
            transfer_font = "\033[1;36mAGENT TRANSFER:\033[0m"
            payload_font = "\033[1;94mCUSTOM PAYLOAD:\033[0m"

            render = print

            def render_html(text: typing.Any) -> typing.Any:
                return text  # Pass-through for terminal

        elif HAS_IPYTHON:
            tool_call_font = "<font color='darkred'><b>TOOL CALL:</b></font>"
            tool_res_font = "<font color='goldenrod'><b>TOOL RESULT:</b></font>"
            query_font = "<font color='darkgreen'><b>USER QUERY:</b></font>"
            response_font = "<font color='purple'><b>AGENT RESPONSE:</b></font>"
            transfer_font = (
                "<font color='darkorange'><b>AGENT TRANSFER:</b></font>"
            )
            payload_font = "<font color='brown'><b>CUSTOM PAYLOAD:</b></font>"

            render = display
            render_html = HTML
        else:
            tool_call_font = "TOOL CALL:"
            tool_res_font = "TOOL RESULT:"
            query_font = "USER QUERY:"
            response_font = "AGENT RESPONSE:"
            transfer_font = "AGENT TRANSFER:"
            payload_font = "CUSTOM PAYLOAD:"

            render = print

            def render_html(text: typing.Any) -> typing.Any:
                return re.sub(r"<[^>]*>", "", text).strip()

        outputs = getattr(res, "outputs", [])
        if not outputs:
            return

        for output in outputs:
            diagnostic_info = getattr(output, "diagnostic_info", None)

            # If diagnostic_info is available, use it for a rich
            # turn-by-turn trace
            if diagnostic_info and hasattr(diagnostic_info, "messages"):
                messages = getattr(diagnostic_info, "messages", [])
                for message in messages:
                    role = getattr(message, "role", "")
                    chunks = getattr(message, "chunks", [])

                    for chunk in chunks:
                        # Depending on the generated class, WhichOneof is
                        # available on the internal _pb message
                        chunk_type = (
                            chunk._pb.WhichOneof("data")
                            if hasattr(chunk, "_pb")
                            else None
                        )

                        if chunk_type == "text":
                            if role.lower() == "user":
                                logging.debug(f"USER QUERY: {chunk.text}")
                                render(
                                    render_html(f"{query_font} {chunk.text}")
                                )
                            else:
                                logging.debug(
                                    f"AGENT RESPONSE: [{role}] {chunk.text}"
                                )
                                render(
                                    render_html(
                                        f"{response_font} [{role}] {chunk.text}"
                                    )
                                )

                        elif chunk_type == "transcript":
                            if role.lower() == "user":
                                logging.debug(f"USER QUERY: {chunk.transcript}")
                                render(
                                    render_html(
                                        f"{query_font} {chunk.transcript}"
                                    )
                                )
                            else:
                                logging.debug(
                                    f"AGENT RESPONSE: [{role}] "
                                    f"{chunk.transcript}"
                                )
                                render(
                                    render_html(
                                        f"{response_font} [{role}] "
                                        f"{chunk.transcript}"
                                    )
                                )

                        elif chunk_type == "tool_call":
                            tc = chunk.tool_call
                            tool_name = tc.display_name or tc.tool
                            expanded_args = Sessions._expand_pb_struct(tc.args)
                            logging.debug(
                                f"TOOL CALL: [{role}] {tool_name} -- "
                                f"Args: {expanded_args}"
                            )
                            render(
                                render_html(
                                    f"{tool_call_font} [{role}] {tool_name} -- "
                                    f"Args: {expanded_args}"
                                )
                            )

                        elif chunk_type == "tool_response":
                            tr = chunk.tool_response
                            tool_name = tr.display_name or tr.tool
                            expanded_response = Sessions._expand_pb_struct(
                                tr.response
                            )
                            logging.debug(
                                f"TOOL RESULT: [{role}] {tool_name} -- "
                                f"Result: {expanded_response}"
                            )
                            render(
                                render_html(
                                    f"{tool_res_font} [{role}] {tool_name} -- "
                                    f"Result: {expanded_response}"
                                )
                            )

                        elif chunk_type == "agent_transfer":
                            at = chunk.agent_transfer
                            logging.debug(
                                f"AGENT TRANSFER: [{role}] "
                                f"Transferred to {at.display_name}"
                            )
                            render(
                                render_html(
                                    f"{transfer_font} [{role}] "
                                    f"Transferred to {at.display_name}"
                                )
                            )

                        elif chunk_type == "payload":
                            expanded_payload = Sessions._expand_pb_struct(
                                chunk.payload
                            )
                            logging.debug(
                                f"CUSTOM PAYLOAD: [{role}] {expanded_payload}"
                            )
                            render(
                                render_html(
                                    f"{payload_font} [{role}] "
                                    f"{expanded_payload}"
                                )
                            )

    def get_structured_response(self, response: typing.Any) -> dict[str, Any]:
        """Parse response, avoiding duplicate text from diagnostic info.

        Returns a dictionary with keys:
        - agent_text: Consolidated text response.
        - tool_calls: List of tool calls made by agent.
        - tool_responses: List of tool responses received.
        - agent_transfer: Target agent if a transfer occurred.
        - session_ended: Boolean indicating if session ended.
        - citations: List of citations used for response generation.
        - payload: Custom payload dict if present.
        """
        parsed = ParsedSessionResponse(response)
        return {
            "agent_text": parsed.consolidated_agent_text,
            "tool_calls": [
                {"action": tc.name, "args": tc.args} for tc in parsed.tool_calls
            ],
            "tool_responses": [
                {
                    "action": f"_response:{tr.name}",
                    "args": {},
                    "response": tr.response,
                }
                for tr in parsed.tool_responses
            ],
            "agent_transfer": parsed.agent_transfer,
            "session_ended": parsed.session_ended,
            "citations": parsed.citations,
            "payload": (
                parsed.custom_payloads[0] if parsed.custom_payloads else None
            ),
        }

    def async_bidi_run_session(
        self,
        config: dict,
        inputs: list[dict[str, Any]],
        turn_num: int | None = None,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float = 15.0,
        skip_playback_wait: bool = False,
        run_timeout_s: float | None = None,
        ws_host: str | None = None,
        required_audio_sends: int | None = None,
    ) -> typing.Any:
        """Runs a scripted multi-turn Bidi WebSocket session.

        Args:
            config: Opening ``SessionConfig`` dict for the WebSocket stream.
            inputs: List of turn dicts (``SessionInput`` proto fields plus
                optional client-side lifecycle keys documented on
                ``BidiSessionHandler``).
            turn_num: Optional starting turn index for saved agent audio.
            capture_agent_audio: Save received agent audio per turn.
            background_noise_file: Optional continuous background noise file.
            bg_noise_snr: Background noise SNR in dB.
            skip_playback_wait: Skip simulated agent playback wait.
            run_timeout_s: Optional wall-clock timeout (seconds) for the run.
            ws_host: Optional WebSocket host override (defaults to
                ``self.ws_host``).
            required_audio_sends: Optional minimum completed audio turns
                before disconnect.
        """
        if self.rate_limiter:
            self.rate_limiter.wait_and_consume()
        with self._creds_lock:
            try:
                if hasattr(self.creds, "refresh"):
                    self.creds.refresh(Request())
            except Exception as e:
                logger.debug(
                    f"Failed to refresh credentials before Bidi session: {e}"
                )

        handler_kwargs: dict[str, Any] = {
            "user_agent": self.user_agent,
            "turn_num": turn_num,
            "capture_agent_audio": capture_agent_audio,
            "background_noise_file": background_noise_file,
            "bg_noise_snr": bg_noise_snr,
            "skip_playback_wait": skip_playback_wait,
        }
        if run_timeout_s is not None:
            handler_kwargs["run_timeout_s"] = run_timeout_s
        resolved_ws_host = ws_host if ws_host is not None else self.ws_host
        if resolved_ws_host is not None:
            handler_kwargs["ws_host"] = resolved_ws_host
        if required_audio_sends is not None:
            handler_kwargs["required_audio_sends"] = required_audio_sends

        handler = BidiSessionHandler(
            self.location,
            self.token,
            config,
            inputs,
            **handler_kwargs,
        )
        return handler.run()

    def create_interactive_session(
        self,
        session_id: str,
        deployment_id: str | None = None,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float = 15.0,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float = 5.0,
        use_tool_fakes: bool = True,
        skip_playback_wait: bool = True,
        voice_config: dict[str, Any] | None = None,
        historical_contexts: Any | None = None,
        ws_host: str | None = None,
    ) -> BidiInteractiveSession:
        """Creates and returns a new BidiInteractiveSession instance."""
        if self.rate_limiter:
            self.rate_limiter.wait_and_consume()
        with self._creds_lock:
            try:
                if hasattr(self.creds, "refresh"):
                    self.creds.refresh(Request())
            except Exception as e:
                logger.debug(
                    "Failed to refresh credentials before interactive "
                    f"session: {e}"
                )
        self._check_audio_requirements()

        config = {
            "session": f"{self.app_name}/sessions/{session_id}",
            "use_tool_fakes": use_tool_fakes,
            "input_audio_config": types.InputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=SAMPLE_RATE,
            ),
            "output_audio_config": types.OutputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=SAMPLE_RATE,
            ),
        }
        if historical_contexts is not None:
            config["historical_contexts"] = historical_contexts
        dep_id = deployment_id or self.deployment_id
        if dep_id:
            config["deployment"] = f"{self.app_name}/deployments/{dep_id}"

        return BidiInteractiveSession(
            sessions_client=self,
            session_id=session_id,
            config=config,
            capture_agent_audio=capture_agent_audio,
            background_noise_file=background_noise_file,
            bg_noise_snr=bg_noise_snr,
            burst_noise_files=burst_noise_files,
            burst_noise_snr=burst_noise_snr,
            skip_playback_wait=skip_playback_wait,
            voice_config=voice_config,
            ws_host=ws_host if ws_host is not None else self.ws_host,
        )

    def make_text_request(
        self, config: dict, inputs: list[dict[str, Any]]
    ) -> typing.Any:
        if self.rate_limiter:
            self.rate_limiter.wait_and_consume()
        request = types.RunSessionRequest(config=config, inputs=inputs)
        return self.client.run_session(request=request)

    def run(
        self,
        session_id: str,
        text: str | list[str] | None = None,
        dtmf: str | None = None,
        event: str | None = None,
        event_vars: dict[str, Any] | None = None,
        blob: bytes | None = None,
        blob_mime_type: str = "application/octet-stream",
        variables: dict[str, Any] | None = None,
        tool_responses: list[dict[str, Any]] | None = None,
        audio: bytes | None = None,
        audio_config: dict[str, Any] | None = None,
        input_audio_config: dict[str, Any] | None = None,
        output_audio_config: dict[str, Any] | None = None,
        deployment_id: str | None = None,
        historical_contexts: list[dict[str, Any]] | str | None = None,
        turn_count: int | None = None,
        modality: Modality | str = Modality.TEXT,
        use_tool_fakes: bool = False,
        turn_num: int | None = None,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float = 15.0,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float = 5.0,
        voice_config: dict[str, Any] | None = None,
        skip_playback_wait: bool = False,
        run_timeout_s: float | None = None,
        ws_host: str | None = None,
        required_audio_sends: int | None = None,
    ) -> typing.Any:
        """Sends inputs to a Conversational Agents Session and returns the
        response.

        Args:
            session_id: Unique UUID string or identifying string (e.g. 'test1')
                for the session.
            text: Text input from the user. Can give a single string or list of
                strings.
            dtmf: DTMF input from the user.
            event: Name of a system event to trigger (e.g. 'WELCOME').
            event_vars: Key-value map of variables to inject alongside the
                event.
            blob: Raw binary content (image, pdf, etc.) for multimodal inputs.
            blob_mime_type: Mime type for the blob (defaults to
                'application/octet-stream').
            variables: Key-value state maps to inject for the session turn.
            tool_responses: Pre-computed tool run outputs if mocking tool
                execution.
            audio: Raw audio bytes to send as user input.
            audio_config: Custom turn-specific audio configurations.
            input_audio_config: Custom gRPC properties for input audio
                (defaults to 16kHz linear PCM).
            output_audio_config: Custom gRPC properties for output audio
                (defaults to 16kHz linear PCM).
            deployment_id: Overrides the default deployment ID setting for this
                turn run.

            historical_contexts: An existing conversation ID (string) or raw
                list of dictionaries to pre-set past history.
            turn_count: Truncates historical context limits when pulling from a
                saved conversation ID.
            modality: Running via text (synced) or audio (asynchronous
                bidirectional streaming). Defaults to Modality.TEXT.
            use_tool_fakes: Use fake tools for the session if available.
                Defaults to False.
            run_timeout_s: Optional wall-clock timeout (seconds) for audio
                Bidi sessions (ignored in text modality).
            ws_host: Optional regional WebSocket host override for audio
                Bidi sessions (ignored in text modality).
            required_audio_sends: Optional minimum completed audio turns
                before disconnect for audio Bidi sessions (ignored in text
                modality).
        """

        if isinstance(modality, str):
            try:
                modality = Modality(modality.lower())
            except ValueError as e:
                raise ValueError(
                    f"Invalid modality: {modality}. Must be 'text' or 'audio'."
                ) from e

        config = {
            "session": f"{self.app_name}/sessions/{session_id}",
            "use_tool_fakes": use_tool_fakes,
        }
        inputs = []

        if modality == Modality.AUDIO:
            self._check_audio_requirements()
            config["input_audio_config"] = (
                input_audio_config
                or types.InputAudioConfig(
                    audio_encoding=types.AudioEncoding.LINEAR16,
                    sample_rate_hertz=SAMPLE_RATE,
                )
            )
            config["output_audio_config"] = (
                output_audio_config
                or types.OutputAudioConfig(
                    audio_encoding=types.AudioEncoding.LINEAR16,
                    sample_rate_hertz=SAMPLE_RATE,
                )
            )

        # Determine deployment/version
        if deployment_id or self.deployment_id:
            config["deployment"] = (
                f"{self.app_name}/deployments/"
                f"{deployment_id or self.deployment_id}"
            )
        # app_version is not supported in SessionConfig, only deployment is.

        if historical_contexts:
            parsed_contexts = []
            if isinstance(historical_contexts, str):
                ch = ConversationHistory(
                    app_name=self.app_name, creds=self.creds
                )
                conv = ch.get_conversation(historical_contexts)
                d = type(conv).to_dict(conv)
                if d.get("turns"):
                    turns_to_process = d["turns"]
                    if turn_count is not None and turn_count > 0:
                        turns_to_process = turns_to_process[:turn_count]

                    for turn in turns_to_process:
                        msgs = turn.get("messages", [])
                        for m in msgs:
                            if "role" in m and "chunks" in m:
                                parsed_contexts.append(
                                    {"role": m["role"], "chunks": m["chunks"]}
                                )
            else:
                for ctx in historical_contexts:
                    if isinstance(ctx, dict):
                        if "role" in ctx and "chunks" in ctx:
                            parsed_contexts.append(ctx)
                        elif "user" in ctx:
                            parsed_contexts.append(
                                {
                                    "role": "user",
                                    "chunks": [{"text": str(ctx["user"])}],
                                }
                            )
                        elif "agent" in ctx or "model" in ctx:
                            role_name = ctx.get("name", "model")
                            text_val = ctx.get("text", "")

                            if not text_val:
                                val = ctx.get("agent") or ctx.get("model")
                                if isinstance(val, str):
                                    text_val = val

                            parsed_contexts.append(
                                {
                                    "role": role_name,
                                    "chunks": [{"text": str(text_val)}],
                                }
                            )
                        else:
                            parsed_contexts.append(ctx)
                    else:
                        raise ValueError(
                            f"historical_contexts must be a list of "
                            f"dictionaries. Received: {type(ctx)}"
                        )
            config["historical_contexts"] = parsed_contexts

        if variables and (
            modality == Modality.TEXT
            or (modality == Modality.AUDIO and text is None and audio is None)
        ):
            inputs.append({"variables": variables})

        if dtmf is not None:
            inputs.append({"dtmf": dtmf})

        if event is not None:
            if event_vars:
                inputs.append({"variables": event_vars})
            inputs.append({"event": {"event": event}})

        # Wrap blob input correctly
        if blob is not None:
            inputs.append({"blob": {"mime_type": blob_mime_type, "data": blob}})

        if audio is not None:
            audio_payload = {"audio": audio}
            if audio_config:
                audio_payload["config"] = audio_config
            if variables and modality == Modality.AUDIO:
                audio_payload["variables"] = variables
            inputs.append({"audio": audio_payload})

        # Wrap tool responses correctly
        if tool_responses is not None:
            inputs.append(
                {"tool_responses": {"tool_responses": tool_responses}}
            )

        if modality == Modality.AUDIO:
            if text is not None:
                if isinstance(text, str):
                    logger.warning(
                        "Single string input for audio modality introduces "
                        "minor latency before user utterances."
                    )
                    text = [text]
                audio_transformer = AudioTransformer()
                input_audio_bytes = []
                lang_code = "en-US"
                if variables and "locale" in variables:
                    lang_code = variables["locale"]

                for input in text:
                    current_voice_config = (voice_config or {}).copy()
                    if "language_code" not in current_voice_config:
                        current_voice_config["language_code"] = lang_code
                    input_audio_bytes.append(
                        audio_transformer.text_to_speech_bytes(
                            text=input,
                            credentials=self.creds,
                            project_id=self.project_id,
                            background_noise_file=background_noise_file,
                            bg_noise_snr=bg_noise_snr,
                            burst_noise_files=burst_noise_files,
                            burst_noise_snr=burst_noise_snr,
                            voice_config=current_voice_config,
                        )
                    )
                for input_data in input_audio_bytes:
                    if not input_data.get("audio_bytes"):
                        raise RuntimeError(
                            "TTS produced no audio for "
                            f"{input_data.get('text')!r}"
                        )
                    # Construct input payload matching sessions.py expectation
                    audio_payload = {
                        "audio": input_data["audio_bytes"],
                        "text": input_data["text"],
                    }
                    if variables:
                        audio_payload["variables"] = variables
                    inputs.append({"audio": audio_payload})
            if text is not None or inputs:
                bidi_kwargs: dict[str, Any] = {
                    "config": config,
                    "inputs": inputs,
                    "turn_num": turn_num,
                    "capture_agent_audio": capture_agent_audio,
                    "background_noise_file": background_noise_file,
                    "bg_noise_snr": bg_noise_snr,
                    "skip_playback_wait": skip_playback_wait,
                }
                if run_timeout_s is not None:
                    bidi_kwargs["run_timeout_s"] = run_timeout_s
                if ws_host is not None:
                    bidi_kwargs["ws_host"] = ws_host
                if required_audio_sends is not None:
                    bidi_kwargs["required_audio_sends"] = required_audio_sends
                return self.async_bidi_run_session(**bidi_kwargs)
            else:
                raise ValueError(
                    "Input payloads (text, audio, event, etc.) must be "
                    "provided for audio modality."
                )
        elif modality == Modality.TEXT:
            ignored_audio_args = [
                name
                for name, val in (
                    ("run_timeout_s", run_timeout_s),
                    ("ws_host", ws_host),
                    ("required_audio_sends", required_audio_sends),
                )
                if val is not None
            ]
            if ignored_audio_args:
                logger.warning(
                    "Ignoring audio-only Bidi parameter(s) %s in TEXT "
                    "modality.",
                    ", ".join(ignored_audio_args),
                )
            if text is not None and isinstance(text, str):
                text = [text]

            all_outputs = []
            final_response = None

            if text:
                for input in text:
                    inputs.append({"text": input})
                    response = self.make_text_request(config, inputs)
                    inputs.pop()

                    if response:
                        if hasattr(response, "outputs"):
                            all_outputs.extend(response.outputs)
                        final_response = response
            elif inputs:
                # Handle case where only event/blob/variables are provided
                # without text
                response = self.make_text_request(config, inputs)
                if response:
                    if hasattr(response, "outputs"):
                        all_outputs.extend(response.outputs)
                    final_response = response
            else:
                raise ValueError(
                    "Text or valid inputs (e.g. event) must be provided."
                )

            if final_response:
                return ScrapiRunSessionResponse(
                    original_response=types.RunSessionResponse(
                        outputs=all_outputs
                    ),
                    agent_audio_paths={},
                )
            return final_response
        else:
            if text is None and not inputs:
                raise ValueError("Text or inputs must be provided.")
            raise ValueError("Modality must be either 'text' or 'audio'.")

    def send_event(
        self, unique_id: str, event_name: str, event_vars: dict[str, Any]
    ) -> typing.Any:
        if self.rate_limiter:
            self.rate_limiter.wait_and_consume()
        config = {"session": f"{self.app_name}/sessions/{unique_id}"}
        inputs = [{"variables": event_vars}, {"event": {"event": event_name}}]

        request = types.RunSessionRequest(config=config, inputs=inputs)

        return self.client.run_session(request=request)
