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


import io
import json
import struct
import typing
import wave

import yaml

from cxas_scrapi.utils import scorecard_template_manager
from cxas_scrapi.utils.tracing import audio_analysis as aa

SAMPLE_FILES = [
    "gs://b/p/conv-1/METADATA.json",
    "gs://b/p/conv-1/full-session.wav",
    "gs://b/p/conv-1/agent-turn-1.wav",
    "gs://b/p/conv-1/agent-turn-2.wav",
    "gs://b/p/conv-1/user-turn-1.wav",
]


def test_registry_contains_five_named_analyses() -> None:
    expected = {
        "agent_voice_consistency",
        "no_long_pauses",
        "agent_having_trouble",
        "agent_looping",
        "agent_cutoff",
    }
    assert set(aa.ANALYSIS_REGISTRY.keys()) == expected


def test_analysis_type_enum_values_match_registry() -> None:
    assert {t.value for t in aa.AnalysisType} == set(
        aa.ANALYSIS_REGISTRY.keys()
    )


def test_voice_consistency_filters_to_agent_turns_only() -> None:
    a = aa.ANALYSIS_REGISTRY["agent_voice_consistency"]
    out = a.filter_files(SAMPLE_FILES)
    assert all("agent-turn" in f for f in out)
    assert len(out) == 2


def test_no_long_pauses_filters_to_full_session_only() -> None:
    a = aa.ANALYSIS_REGISTRY["no_long_pauses"]
    out = a.filter_files(SAMPLE_FILES)
    assert out == [f for f in SAMPLE_FILES if "full-session" in f]


def test_agent_having_trouble_filters_to_agent_turns() -> None:
    a = aa.ANALYSIS_REGISTRY["agent_having_trouble"]
    assert all("agent-turn" in f for f in a.filter_files(SAMPLE_FILES))


def test_agent_looping_filters_to_agent_turns() -> None:
    a = aa.ANALYSIS_REGISTRY["agent_looping"]
    assert all("agent-turn" in f for f in a.filter_files(SAMPLE_FILES))


def test_agent_cutoff_filters_to_agent_turns() -> None:
    a = aa.ANALYSIS_REGISTRY["agent_cutoff"]
    assert all("agent-turn" in f for f in a.filter_files(SAMPLE_FILES))


def test_each_analysis_has_pass_fail_in_prompt() -> None:
    """Every prompt must direct Gemini to report PASS or FAIL."""
    for name, analysis in aa.ANALYSIS_REGISTRY.items():
        text = analysis.prompt.upper()
        assert "PASS" in text, f"{name} missing PASS instruction"
        assert "FAIL" in text, f"{name} missing FAIL instruction"


def test_filter_files_handles_empty_list() -> None:
    for analysis in aa.ANALYSIS_REGISTRY.values():
        assert analysis.filter_files([]) == []


def test_name_property_returns_enum_member() -> None:
    for key, analysis in aa.ANALYSIS_REGISTRY.items():
        assert isinstance(analysis.name, aa.AnalysisType)
        assert str(analysis.name) == key


def test_default_json_is_valid_scorecard_template() -> None:
    scorecard, questions = scorecard_template_manager.load_scorecard_template(
        aa.DEFAULT_QUESTIONS_PATH
    )
    assert scorecard.get("displayName")
    assert len(questions) == 5
    abbrevs = [q["abbreviation"] for q in questions]
    assert abbrevs == [
        "agent_voice_consistency",
        "no_long_pauses",
        "agent_having_trouble",
        "agent_looping",
        "agent_cutoff",
    ]


def test_custom_question_from_scorecard_dict() -> None:
    custom_q = {
        "abbreviation": "background_music_check",
        "questionBody": "Determine if loud background music is audible during user turns.",
        "answerInstructions": "Listen carefully to all user turn recordings.",
        "answerChoices": [
            {
                "key": "PASS",
                "strValue": "PASS",
                "body": "no loud background music is audible",
                "score": 1.0,
            },
            {
                "key": "FAIL",
                "strValue": "FAIL",
                "body": "loud background music is audible",
                "score": 0.0,
            },
        ],
        "fileFilter": "user-turn",
    }
    analysis = aa.AudioAnalysis.from_question(custom_q)
    assert analysis.name == "background_music_check"
    assert not isinstance(analysis.name, aa.AnalysisType)
    assert "Determine if loud background music is audible" in analysis.prompt
    assert "Listen carefully to all user turn recordings." in analysis.prompt
    assert (
        "Report PASS if no loud background music is audible" in analysis.prompt
    )
    assert "Report FAIL if loud background music is audible" in analysis.prompt
    assert analysis.filter_files(SAMPLE_FILES) == [
        "gs://b/p/conv-1/user-turn-1.wav"
    ]


def test_custom_question_default_choices_and_wildcard_filter() -> None:
    custom_q = {
        "name": "projects/p/locations/l/qaScorecards/s/revisions/r/qaQuestions/politeness_check",
        "questionBody": "Was the agent polite throughout the call?",
        "fileFilter": "*",
    }
    analysis = aa.ScorecardAudioAnalysis.from_question(custom_q)
    assert analysis.name == "politeness_check"
    assert "PASS" in analysis.prompt
    assert "FAIL" in analysis.prompt
    wavs = analysis.filter_files(SAMPLE_FILES)
    assert len(wavs) == 4
    assert all(f.endswith(".wav") for f in wavs)


def test_custom_question_list_file_filter() -> None:
    custom_q = {
        "abbreviation": "both_turns",
        "questionBody": "Check turn boundary overlap.",
        "fileFilter": ["agent-turn", "user-turn"],
    }
    analysis = aa.ScorecardAudioAnalysis.from_question(custom_q)
    matched = analysis.filter_files(SAMPLE_FILES)
    assert matched == [
        "gs://b/p/conv-1/agent-turn-1.wav",
        "gs://b/p/conv-1/agent-turn-2.wav",
        "gs://b/p/conv-1/user-turn-1.wav",
    ]


def test_load_audio_questions_from_custom_json_and_yaml(
    tmp_path: typing.Any,
) -> None:
    json_file = tmp_path / "custom_scorecard.json"
    payload = {
        "qaScorecard": {"displayName": "Custom Audio Scorecard"},
        "qaQuestions": [
            {
                "abbreviation": "custom_q1",
                "questionBody": "Did the agent speak clearly?",
                "fileFilter": "agent-turn",
                "order": 2,
            },
            {
                "abbreviation": "custom_q2",
                "questionBody": "Was there background static on the session?",
                "fileFilter": "full-session",
                "order": 1,
            },
        ],
    }
    json_file.write_text(json.dumps(payload))
    loaded = aa.load_audio_questions(str(json_file))
    assert list(loaded.keys()) == ["custom_q2", "custom_q1"]
    assert loaded["custom_q2"].filter_files(SAMPLE_FILES) == [
        "gs://b/p/conv-1/full-session.wav"
    ]

    yaml_file = tmp_path / "bare_list.yaml"
    yaml_file.write_text(
        yaml.safe_dump(
            [
                {
                    "abbreviation": "yaml_q",
                    "questionBody": "Is the greeting warm?",
                }
            ]
        )
    )
    loaded_yaml = aa.load_audio_questions(str(yaml_file))
    assert "yaml_q" in loaded_yaml


def _make_wav_bytes(nframes: int, *, extra_chunk: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x02" * nframes)
    raw = buf.getvalue()
    if not extra_chunk:
        return raw
    payload = raw[12:] + extra_chunk
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WAVE" + payload


def test_is_empty_wav_bytes() -> None:
    empty_44 = _make_wav_bytes(0)
    assert len(empty_44) == aa.MIN_NONEMPTY_WAV_BYTES
    assert aa.is_empty_wav_bytes(b"") is True
    assert aa.is_empty_wav_bytes(empty_44) is True

    padded_zero_frames = _make_wav_bytes(
        0, extra_chunk=b"JUNK" + struct.pack("<I", 8) + b"\x00" * 8
    )
    assert len(padded_zero_frames) > aa.MIN_NONEMPTY_WAV_BYTES
    assert aa.is_empty_wav_bytes(padded_zero_frames) is True

    assert aa.is_empty_wav_bytes(_make_wav_bytes(10)) is False
    corrupt_riff = b"RIFF" + struct.pack("<I", 60) + b"WAVE" + b"\x00" * 56
    assert aa.is_empty_wav_bytes(corrupt_riff) is False
    assert aa.is_empty_wav_bytes(b"OggS-not-a-wav") is False


def test_is_empty_local_wav(tmp_path: typing.Any) -> None:
    assert aa.is_empty_local_wav(str(tmp_path / "missing.wav")) is False

    zero_byte = tmp_path / "zero.wav"
    zero_byte.write_bytes(b"")
    assert aa.is_empty_local_wav(str(zero_byte)) is True

    header_only = tmp_path / "header.wav"
    header_only.write_bytes(_make_wav_bytes(0))
    assert aa.is_empty_local_wav(str(header_only)) is True

    padded_empty = tmp_path / "padded.wav"
    padded_empty.write_bytes(
        _make_wav_bytes(
            0, extra_chunk=b"JUNK" + struct.pack("<I", 8) + b"\x00" * 8
        )
    )
    assert aa.is_empty_local_wav(str(padded_empty)) is True

    nonempty = tmp_path / "speech.wav"
    nonempty.write_bytes(_make_wav_bytes(160))
    assert aa.is_empty_local_wav(str(nonempty)) is False

    non_wav = tmp_path / "notes.txt"
    non_wav.write_bytes(b"hello")
    assert aa.is_empty_local_wav(str(non_wav)) is False


def test_filter_nonempty_wav_entries() -> None:
    mixed = [
        ("gs://b/c1/METADATA.json", 120),
        ("gs://b/c1/agent-turn-1.wav", 44),
        ("gs://b/c1/agent-turn-2.WAV", 16044),
        ("gs://b/c1/full-session.wav", None),
    ]
    assert aa.filter_nonempty_wav_entries(mixed) == [
        "gs://b/c1/METADATA.json",
        "gs://b/c1/agent-turn-2.WAV",
        "gs://b/c1/full-session.wav",
    ]

    all_empty_wavs = [
        ("gs://b/c1/METADATA.json", 120),
        ("gs://b/c1/agent-turn-1.wav", 44),
        ("gs://b/c1/full-session.wav", 0),
    ]
    assert aa.filter_nonempty_wav_entries(all_empty_wavs) == []

    metadata_only = [("gs://b/c1/METADATA.json", 120)]
    assert aa.filter_nonempty_wav_entries(metadata_only) == [
        "gs://b/c1/METADATA.json"
    ]

    bool_size = [("gs://b/c1/agent-turn-1.wav", True)]
    assert aa.filter_nonempty_wav_entries(bool_size) == [
        "gs://b/c1/agent-turn-1.wav"
    ]
