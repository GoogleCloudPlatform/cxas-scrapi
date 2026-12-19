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

"""Unit tests for ITU-T Q.23 DTMF synthesis and mono PCM audio helpers."""

from __future__ import annotations

import wave
from typing import TYPE_CHECKING

import numpy as np
import pytest

from cxas_scrapi.core.dtmf import (
    DTMF_KEY_TO_FREQS,
    overlay_pcm,
    read_mono_pcm_file,
    synthesize_dtmf_pcm,
    validate_dtmf_digits,
)

if TYPE_CHECKING:
    import pathlib


def _dominant_dtmf_pair(
    pcm_bytes: bytes, sample_rate_hz: int = 16000
) -> tuple[float, float]:
    samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float64)
    spectrum = np.abs(np.fft.rfft(samples))
    freqs = np.fft.rfftfreq(samples.size, d=1.0 / sample_rate_hz)
    low_mask = (freqs >= 600) & (freqs <= 1050)
    high_mask = (freqs >= 1150) & (freqs <= 1750)
    low_peak = float(freqs[low_mask][np.argmax(spectrum[low_mask])])
    high_peak = float(freqs[high_mask][np.argmax(spectrum[high_mask])])
    return low_peak, high_peak


@pytest.mark.parametrize("digit", ["0", "5", "*", "#", "d"])
def test_synthesize_dtmf_pcm_matches_itu_frequencies(digit: str) -> None:
    pcm = synthesize_dtmf_pcm(digit, tone_ms=120, gap_ms=0, pad_ms=0)
    assert len(pcm) == int(16000 * 0.12) * 2
    low_hz, high_hz = _dominant_dtmf_pair(pcm)
    expected_low, expected_high = DTMF_KEY_TO_FREQS[digit.upper()]
    assert abs(low_hz - expected_low) <= 15.0
    assert abs(high_hz - expected_high) <= 15.0


def test_synthesize_dtmf_pcm_alaw_roundtrip_preserves_length_and_peaks() -> (
    None
):
    linear = synthesize_dtmf_pcm("9", tone_ms=120, gap_ms=0, pad_ms=0)
    alaw = synthesize_dtmf_pcm("9", tone_ms=120, gap_ms=0, pad_ms=0, alaw=True)
    assert len(alaw) == len(linear)
    assert alaw != linear
    low_hz, high_hz = _dominant_dtmf_pair(alaw)
    assert abs(low_hz - 852) <= 15.0
    assert abs(high_hz - 1477) <= 15.0


def test_validate_dtmf_digits_and_parameter_bounds() -> None:
    assert validate_dtmf_digits(" 12*#abcd ") == "12*#ABCD"
    with pytest.raises(ValueError, match="must not be empty"):
        validate_dtmf_digits("   ")
    with pytest.raises(ValueError, match="Unsupported DTMF"):
        validate_dtmf_digits("12X4")
    with pytest.raises(ValueError, match="tone_ms"):
        synthesize_dtmf_pcm("1", tone_ms=0)
    with pytest.raises(ValueError, match="gap_ms"):
        synthesize_dtmf_pcm("1", gap_ms=-1)
    with pytest.raises(ValueError, match="pad_ms"):
        synthesize_dtmf_pcm("1", pad_ms=-5)
    with pytest.raises(ValueError, match="amplitude"):
        synthesize_dtmf_pcm("1", amplitude=0.9)
    with pytest.raises(ValueError, match="amplitude"):
        synthesize_dtmf_pcm("1", amplitude=float("nan"))
    with pytest.raises(ValueError, match="amplitude"):
        synthesize_dtmf_pcm("1", amplitude=float("inf"))


def test_overlay_pcm_mixes_and_clips() -> None:
    first = np.array([10000, 30000], dtype="<i2").tobytes()
    second = np.array([10000, 30000, -10000], dtype="<i2").tobytes()
    mixed = np.frombuffer(overlay_pcm(first, second), dtype="<i2")
    assert mixed.tolist() == [14000, 32767, -7000]
    assert overlay_pcm(b"", second) == second
    assert overlay_pcm(first, b"") == first
    with pytest.raises(ValueError, match="even"):
        overlay_pcm(b"\x00", b"\x00\x00")
    with pytest.raises(ValueError, match="even"):
        overlay_pcm(b"", b"\x01\x02\x03")
    with pytest.raises(ValueError, match="even"):
        overlay_pcm(b"\x01\x02\x03", b"")
    with pytest.raises(ValueError, match="headroom"):
        overlay_pcm(first, second, headroom=float("nan"))
    with pytest.raises(ValueError, match="headroom"):
        overlay_pcm(first, second, headroom=-0.1)


def test_read_mono_pcm_file_wav_and_raw(tmp_path: pathlib.Path) -> None:
    samples = np.array([100, -200, 300, -400], dtype="<i2").tobytes()
    wav_path = tmp_path / "sample.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(samples)
    assert read_mono_pcm_file(wav_path) == samples

    raw_path = tmp_path / "sample.pcm"
    raw_path.write_bytes(samples)
    assert read_mono_pcm_file(raw_path) == samples

    bad_rate = tmp_path / "8k.wav"
    with wave.open(str(bad_rate), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(samples)
    with pytest.raises(ValueError, match="16000 Hz"):
        read_mono_pcm_file(bad_rate)

    stereo = tmp_path / "stereo.wav"
    with wave.open(str(stereo), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(samples)
    with pytest.raises(ValueError, match="mono WAV"):
        read_mono_pcm_file(stereo)

    odd_pcm = tmp_path / "odd.pcm"
    odd_pcm.write_bytes(b"\x01\x02\x03")
    with pytest.raises(ValueError, match="even byte length"):
        read_mono_pcm_file(odd_pcm)
