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

"""ITU-T Q.23 DTMF waveform synthesis and mono 16-bit PCM audio helpers."""

from __future__ import annotations

import math
import pathlib
import types
import wave
from typing import TYPE_CHECKING

import numpy as np

from cxas_scrapi.core.audio_transformer import AUDIO_SAMPLE_RATE_HZ

if TYPE_CHECKING:
    from collections.abc import Mapping

DTMF_ROW_FREQS_HZ: tuple[int, ...] = (697, 770, 852, 941)
DTMF_COL_FREQS_HZ: tuple[int, ...] = (1209, 1336, 1477, 1633)

DTMF_KEY_TO_FREQS: Mapping[str, tuple[int, int]] = types.MappingProxyType(
    {
        "1": (697, 1209),
        "2": (697, 1336),
        "3": (697, 1477),
        "A": (697, 1633),
        "4": (770, 1209),
        "5": (770, 1336),
        "6": (770, 1477),
        "B": (770, 1633),
        "7": (852, 1209),
        "8": (852, 1336),
        "9": (852, 1477),
        "C": (852, 1633),
        "*": (941, 1209),
        "0": (941, 1336),
        "#": (941, 1477),
        "D": (941, 1633),
    }
)


def validate_dtmf_digits(digits: str) -> str:
    """Normalizes and validates a DTMF keypad sequence.

    Accepts ITU-T Q.23 symbols ``0-9``, ``*``, ``#``, and ``A-D``
    (case-insensitive) after stripping surrounding whitespace.
    """
    normalized = digits.strip().upper()
    if not normalized:
        raise ValueError("DTMF digits must not be empty.")
    invalid = [ch for ch in normalized if ch not in DTMF_KEY_TO_FREQS]
    if invalid:
        raise ValueError(
            f"Unsupported DTMF symbol(s): {''.join(invalid)!r}. "
            "Expected characters from 0-9, *, #, A-D."
        )
    return normalized


def _alaw_roundtrip(pcm: np.ndarray, sample_rate_hz: int) -> np.ndarray:
    """Applies G.711 A-law companding (8 kHz telephony bandwidth when >=16k)."""
    if pcm.size == 0:
        return pcm
    step = sample_rate_hz // 8000 if sample_rate_hz >= 16000 else 1
    sampled = pcm[::step].astype(np.float64) / 32768.0
    a_param = 87.6
    log_a = 1.0 + math.log(a_param)
    abs_x = np.abs(sampled)
    compressed = np.where(
        abs_x < 1.0 / a_param,
        a_param * abs_x / log_a,
        (1.0 + np.log(np.maximum(a_param * abs_x, 1e-12))) / log_a,
    )
    quantized = np.sign(sampled) * np.round(compressed * 127.0) / 127.0
    abs_y = np.abs(quantized)
    expanded = np.where(
        abs_y < 1.0 / log_a,
        abs_y * log_a / a_param,
        np.exp(abs_y * log_a - 1.0) / a_param,
    )
    out = np.clip(np.sign(quantized) * expanded * 32767.0, -32768, 32767)
    if step > 1:
        out = np.repeat(out, step)[: pcm.size]
    return out.astype("<i2")


def synthesize_dtmf_pcm(
    digits: str,
    *,
    tone_ms: int = 80,
    gap_ms: int = 60,
    pad_ms: int = 150,
    sample_rate_hz: int = AUDIO_SAMPLE_RATE_HZ,
    amplitude: float = 0.35,
    alaw: bool = False,
) -> bytes:
    """Synthesizes mono 16-bit little-endian LINEAR16 DTMF PCM bytes."""
    normalized = validate_dtmf_digits(digits)
    if tone_ms <= 0:
        raise ValueError(f"tone_ms must be positive, got {tone_ms}")
    if gap_ms < 0:
        raise ValueError(f"gap_ms must be non-negative, got {gap_ms}")
    if pad_ms < 0:
        raise ValueError(f"pad_ms must be non-negative, got {pad_ms}")
    if sample_rate_hz <= 0:
        raise ValueError(
            f"sample_rate_hz must be positive, got {sample_rate_hz}"
        )
    if not (0.0 < amplitude <= 0.5):
        raise ValueError(
            "amplitude must be in (0.0, 0.5] to avoid clipping, "
            f"got {amplitude}"
        )

    pad = np.zeros(int(sample_rate_hz * pad_ms / 1000), dtype="<i2")
    tone_samples = max(1, int(sample_rate_hz * tone_ms / 1000))
    gap_samples = int(sample_rate_hz * gap_ms / 1000)
    time_axis = np.arange(tone_samples, dtype=np.float64) / sample_rate_hz

    parts: list[np.ndarray] = [pad]
    for key in normalized:
        low_hz, high_hz = DTMF_KEY_TO_FREQS[key]
        waveform = amplitude * (
            np.sin(2.0 * math.pi * low_hz * time_axis)
            + np.sin(2.0 * math.pi * high_hz * time_axis)
        )
        parts.append(np.clip(waveform * 32767.0, -32768, 32767).astype("<i2"))
        if gap_samples > 0:
            parts.append(np.zeros(gap_samples, dtype="<i2"))
    parts.append(pad)

    pcm = np.concatenate(parts)
    if alaw:
        pcm = _alaw_roundtrip(pcm, sample_rate_hz)
    return pcm.astype("<i2").tobytes()


def overlay_pcm(first: bytes, second: bytes, *, headroom: float = 0.7) -> bytes:
    """Mixes two mono 16-bit little-endian PCM byte streams with clipping."""
    if len(first) % 2 != 0 or len(second) % 2 != 0:
        raise ValueError("16-bit PCM byte length must be even.")
    if (
        isinstance(headroom, bool)
        or not math.isfinite(headroom)
        or headroom < 0.0
    ):
        raise ValueError(
            f"headroom must be a non-negative finite number, got {headroom}"
        )
    if not first:
        return second
    if not second:
        return first
    arr1 = np.frombuffer(first, dtype="<i2").astype(np.float64)
    arr2 = np.frombuffer(second, dtype="<i2").astype(np.float64)
    length = max(arr1.size, arr2.size)
    mixed = np.zeros(length, dtype=np.float64)
    mixed[: arr1.size] += arr1 * headroom
    mixed[: arr2.size] += arr2 * headroom
    return np.clip(mixed, -32768, 32767).astype("<i2").tobytes()


def read_mono_pcm_file(
    path: str | pathlib.Path,
    *,
    expected_sample_rate_hz: int = AUDIO_SAMPLE_RATE_HZ,
) -> bytes:
    """Loads mono 16-bit LINEAR16 PCM bytes from a ``.wav`` or raw ``.pcm``."""
    file_path = pathlib.Path(path)
    raw = file_path.read_bytes()
    if file_path.suffix.lower() == ".wav" or raw.startswith(b"RIFF"):
        with wave.open(str(file_path), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if sample_width != 2:
            raise ValueError(
                f"{file_path}: expected 16-bit PCM WAV (sample_width=2), "
                f"got {sample_width}"
            )
        if channels != 1:
            raise ValueError(
                f"{file_path}: expected mono WAV (1 channel), got {channels}"
            )
        if sample_rate != expected_sample_rate_hz:
            raise ValueError(
                f"{file_path}: expected {expected_sample_rate_hz} Hz WAV, "
                f"got {sample_rate} Hz"
            )
        return frames
    if len(raw) % 2 != 0:
        raise ValueError(
            f"{file_path}: raw 16-bit PCM file must have an even byte length"
        )
    return raw
