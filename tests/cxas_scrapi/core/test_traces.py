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

import concurrent.futures
import datetime
import json
import os
import threading
import typing
import zipfile
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import MagicMock, patch

import pytest

from cxas_scrapi.core import traces as traces_mod
from cxas_scrapi.core.traces import Traces
from cxas_scrapi.utils.tracing.audio_analysis import ANALYSIS_REGISTRY
from cxas_scrapi.utils.tracing.trace_config import GeminiMetric

APP = "projects/p/locations/l/apps/a"


def _conv(
    cid: typing.Any = "c1",
    source: typing.Any = "LIVE",
    input_types: typing.Any = ("INPUT_TYPE_TEXT",),
    start: typing.Any = "2026-05-01T00:00:00",
    end: typing.Any = "2026-05-01T00:01:00",
    turns: typing.Any = None,
) -> typing.Any:
    """Builds a fake CES Conversation-like object."""
    return SimpleNamespace(
        name=f"{APP}/conversations/{cid}",
        source=SimpleNamespace(name=source),
        input_types=list(input_types),
        start_time=(datetime.datetime.fromisoformat(start) if start else None),
        end_time=datetime.datetime.fromisoformat(end) if end else None,
        turns=turns or [],
    )


def _conv_dict(
    cid: typing.Any = "c1",
    source: typing.Any = "LIVE",
    input_types: typing.Any = ("INPUT_TYPE_TEXT",),
    start: typing.Any = "2026-05-01T00:00:00",
    end: typing.Any = "2026-05-01T00:01:00",
    turns: typing.Any = None,
) -> typing.Any:
    return {
        "name": f"{APP}/conversations/{cid}",
        "source": source,
        "input_types": list(input_types),
        "start_time": start,
        "end_time": end,
        "turns": turns
        or [
            {
                "messages": [
                    {"role": "user", "chunks": [{"text": "hi"}]},
                    {
                        "role": "agent_x",
                        "chunks": [
                            {"text": "hello"},
                            {
                                "tool_call": {
                                    "display_name": "lookup",
                                    "args": {"q": 1},
                                }
                            },
                            {
                                "tool_response": {
                                    "display_name": "lookup",
                                    "response": {"r": 2},
                                }
                            },
                            {"agent_transfer": {"target_agent": "agent_b"}},
                        ],
                    },
                ]
            }
        ],
    }


@pytest.fixture
def traces_obj(tmp_path: typing.Any, monkeypatch: typing.Any) -> typing.Any:
    """Traces with no app dir; audio config from trace.yaml only."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(traces_mod.TraceConfig, "_pick_path", lambda *_: None)
    return Traces(app_name=APP, app_dir=str(tmp_path / "missing"))


def test_init_with_missing_app_dir_logs_and_continues(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    monkeypatch.chdir(tmp_path)
    t = Traces(app_name=APP, app_dir=str(tmp_path / "no-app-dir"))
    assert t.app_config is None


def test_init_with_app_dir_loads_app_config(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "audioRecordingConfig": {"gcsBucket": "gs://from-app-json"}
                }
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    t = Traces(app_name=APP, app_dir=str(tmp_path))
    assert t.app_config is not None
    assert t.app_config.audio_bucket() == "gs://from-app-json"


def test_list_filters_by_channel(traces_obj: typing.Any) -> None:
    text_conv = _conv("c-text", input_types=["INPUT_TYPE_TEXT"])
    audio_conv = _conv("c-audio", input_types=["INPUT_TYPE_AUDIO"])
    multi_conv = _conv(
        "c-multi", input_types=["INPUT_TYPE_TEXT", "INPUT_TYPE_AUDIO"]
    )
    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.return_value = [
        text_conv,
        audio_conv,
        multi_conv,
    ]

    rows_audio = traces_obj.list(channel_filter="AUDIO")
    assert [r["id"] for r in rows_audio] == ["c-audio"]

    rows_text = traces_obj.list(channel_filter="TEXT")
    assert [r["id"] for r in rows_text] == ["c-text"]

    rows_multi = traces_obj.list(channel_filter="MULTIMODAL")
    assert [r["id"] for r in rows_multi] == ["c-multi"]

    rows_all = traces_obj.list()
    assert len(rows_all) == 3


def test_list_respects_limit(traces_obj: typing.Any) -> None:
    def lazy_convs() -> typing.Iterator[typing.Any]:
        yield _conv("a")
        yield _conv("b")
        raise AssertionError("Should not consume past limit=2")

    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.side_effect = lambda **kwargs: (
        lazy_convs()
    )
    rows = traces_obj.list(limit=2)
    assert [r["id"] for r in rows] == ["a", "b"]
    assert (
        traces_obj.history.iter_conversations.call_args.kwargs["max_items"] == 2
    )


def test_list_with_channel_filter_stops_lazily(traces_obj: typing.Any) -> None:
    def lazy_convs() -> typing.Iterator[typing.Any]:
        yield _conv("t1", input_types=["INPUT_TYPE_TEXT"])
        yield _conv("a1", input_types=["INPUT_TYPE_AUDIO"])
        raise AssertionError("Should not consume after matching channel limit")

    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.side_effect = lambda **kwargs: (
        lazy_convs()
    )
    rows = traces_obj.list(channel_filter="AUDIO", limit=1)
    assert [r["id"] for r in rows] == ["a1"]
    assert (
        traces_obj.history.iter_conversations.call_args.kwargs["max_items"]
        is None
    )


@pytest.mark.parametrize("limit", [0, -1])
def test_list_and_search_non_positive_limit_return_empty(
    traces_obj: typing.Any, limit: int
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.return_value = [_conv("should-skip")]

    assert traces_obj.list(limit=limit) == []
    assert (
        traces_obj.history.iter_conversations.call_args.kwargs["max_items"] == 0
    )

    assert traces_obj.list(channel_filter="AUDIO", limit=limit) == []
    assert (
        traces_obj.history.iter_conversations.call_args.kwargs["max_items"] == 0
    )

    assert traces_obj.search("crash", limit=limit) == []
    assert (
        traces_obj.history.iter_conversations.call_args.kwargs["max_items"] == 0
    )

    assert traces_obj._rows_from_convs([_conv("a")], limit=limit) == []


def test_get_normalized(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    n = traces_obj.get_normalized("c1")
    assert n["conversation_id"] == "c1"
    assert n["num_turns"] == 1


# ------------------------------- search ------------------------------------


def test_build_search_filter_phrase_with_id_match() -> None:
    f = traces_mod._build_search_filter("app crashing")
    assert f == (
        '(customer_conversation_id="app crashing" OR '
        'ces_transcript.search("app crashing"))'
    )


def test_build_search_filter_all_and_any() -> None:
    f_all = traces_mod._build_search_filter(
        "app crashing", match="all", id_match=False
    )
    assert f_all == (
        '(ces_transcript.search("app") AND ces_transcript.search("crashing"))'
    )
    f_any = traces_mod._build_search_filter(
        "app crashing", match="any", id_match=False
    )
    assert f_any == (
        '(ces_transcript.search("app") OR ces_transcript.search("crashing"))'
    )


def test_build_search_filter_single_word_no_parens() -> None:
    f = traces_mod._build_search_filter("crashing", match="all", id_match=False)
    assert f == 'ces_transcript.search("crashing")'


def test_build_search_filter_escapes_quotes_and_backslashes() -> None:
    f = traces_mod._build_search_filter('a "b" \\c', id_match=False)
    assert f == r'ces_transcript.search("a \"b\" \\c")'


def test_build_search_filter_rejects_empty_and_bad_mode() -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        traces_mod._build_search_filter("   ")
    with pytest.raises(ValueError):  # noqa: PT011
        traces_mod._build_search_filter("hi", match="fuzzy")


def test_search_passes_filter_and_sources(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.return_value = [_conv("c-match")]

    rows = traces_obj.search(
        "crashing", sources=["LIVE", "SIMULATOR"], time_filter="7d", limit=5
    )

    assert [r["id"] for r in rows] == ["c-match"]
    kwargs = traces_obj.history.iter_conversations.call_args.kwargs
    assert kwargs["extra_filter"] == (
        '(customer_conversation_id="crashing" OR '
        'ces_transcript.search("crashing"))'
    )
    assert kwargs["sources"] == ["LIVE", "SIMULATOR"]
    assert kwargs["time_filter"] == "7d"
    assert kwargs["max_items"] == 5


def test_search_with_snippets(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.return_value = [_conv("c1")]
    traces_obj.get_normalized = MagicMock(
        return_value={
            "entries": [
                {
                    "kind": "user",
                    "turn": 0,
                    "role": "user",
                    "text": "My app keeps crashing when I open it.",
                },
                {
                    "kind": "tool_call",
                    "turn": 0,
                    "tool": "lookup",
                    "args": {"q": "crashing"},
                },
            ]
        }
    )
    rows = traces_obj.search("crashing", with_snippets=True)
    assert len(rows) == 1
    snippets = rows[0]["snippets"]
    assert len(snippets) == 1
    assert snippets[0]["kind"] == "user"
    assert "crashing" in snippets[0]["text"]


def test_extract_snippets_scope_and_window() -> None:
    normalized = {
        "entries": [
            {
                "kind": "agent",
                "turn": 1,
                "role": "agent_x",
                "text": "x" * 200 + "needle" + "y" * 200,
            },
            {
                "kind": "tool_response",
                "turn": 1,
                "tool": "t",
                "response": {"v": "needle"},
            },
        ]
    }
    out = traces_mod._extract_snippets(normalized, ["needle"], window=10)
    # Only the agent entry is in scope (tool_response excluded).
    assert len(out) == 1
    assert "needle" in out[0]["text"]
    assert out[0]["text"].startswith("…")
    assert out[0]["text"].endswith("…")


def test_get_report_all_formats(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()

    j = traces_obj.get_report("c1", fmt="json")
    assert json.loads(j)["conversation_id"] == "c1"

    md = traces_obj.get_report("c1", fmt="md")
    assert "Conversation `c1`" in md
    assert "Raw turn JSON" not in md
    assert "Raw turn JSON" in traces_obj.get_report(
        "c1", fmt="md", include_raw=True
    )

    md2 = traces_obj.get_report("c1", fmt="markdown")
    assert md == md2

    text = traces_obj.get_report("c1", fmt="text")
    assert "USER:" in text

    html = traces_obj.get_report("c1", fmt="html")
    assert "<html" in html
    assert "Raw turn JSON" not in html
    assert "Raw turn JSON" in traces_obj.get_report(
        "c1", fmt="html", include_raw=True
    )


def test_get_report_unknown_format_raises(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    with pytest.raises(ValueError, match="Unknown format"):
        traces_obj.get_report("c1", fmt="xml")


def test_get_report_with_logs_audio_analysis_triage(
    traces_obj: typing.Any,
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.get_logs = MagicMock(return_value=[{"msg": "log"}])
    traces_obj.download_audio = MagicMock(return_value="/tmp/audio.wav")
    traces_obj.analyze_audio = MagicMock(
        return_value={"agent_cutoff": {"result": "PASS"}}
    )
    traces_obj.triage = MagicMock(return_value={"hallucination": "none"})

    out = traces_obj.get_report(
        "c1",
        fmt="json",
        with_logs=True,
        with_audio=True,
        with_analysis=True,
        with_triage=True,
    )
    payload = json.loads(out)
    assert "Cloud Logs" in payload["extras"]
    assert "Saved to" in payload["extras"]["Audio"]
    assert "Audio Analysis" in payload["extras"]
    assert "Transcript Triage" in payload["extras"]


def test_get_report_audio_download_failure(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.download_audio = MagicMock(side_effect=RuntimeError("fail"))
    out = traces_obj.get_report("c1", fmt="json", with_audio=True)
    payload = json.loads(out)
    assert "Download failed" in payload["extras"]["Audio"]


def test_get_report_no_audio_returns_message(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.download_audio = MagicMock(return_value=None)
    out = traces_obj.get_report("c1", fmt="json", with_audio=True)
    payload = json.loads(out)
    assert payload["extras"]["Audio"] == "No audio available."


def test_get_logs_when_app_disables_cloud_logging(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "cloudLoggingSettings": {"enableCloudLogging": False}
                }
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    t = Traces(app_name=APP, app_dir=str(tmp_path))
    msg = t.get_logs("c1", normalized={"start_time": None, "end_time": None})
    assert "not enabled" in msg


def test_get_logs_no_project_id(traces_obj: typing.Any) -> None:
    traces_obj.project_id = None
    msg = traces_obj.get_logs(
        "c1", normalized={"start_time": None, "end_time": None}
    )
    assert "project ID is unknown" in msg


def test_get_logs_invokes_cloud_logs_client(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    fake_client = MagicMock()
    fake_client.fetch.return_value = [{"timestamp": "t", "message": "m"}]
    monkeypatch.setattr(
        traces_mod, "CloudLogsClient", MagicMock(return_value=fake_client)
    )
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    rows = traces_obj.get_logs("c1")
    assert rows == [{"timestamp": "t", "message": "m"}]
    fake_client.fetch.assert_called_once()


def test_resolve_audio_uri_uses_payload_audio_uri(
    traces_obj: typing.Any,
) -> None:
    traces_obj.history = MagicMock()
    d = _conv_dict(
        turns=[
            {
                "messages": [
                    {
                        "role": "agent_x",
                        "chunks": [
                            {"payload": {"audioUri": "gs://from-payload/a.wav"}}
                        ],
                    }
                ]
            }
        ]
    )
    traces_obj.history.get_conversation.return_value = d
    assert traces_obj.resolve_audio_uri("c1") == "gs://from-payload/a.wav"


def test_resolve_audio_uri_no_bucket_returns_none(
    traces_obj: typing.Any,
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    assert traces_obj.resolve_audio_uri("c1") is None


def test_resolve_audio_uri_uses_trace_config_override(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.audio.bucket_override = "gs://override"
    traces_obj.trace_config.audio.search_bucket = False
    uri = traces_obj.resolve_audio_uri("c1")
    assert uri == "gs://override/c1.wav"


def test_resolve_audio_uri_search_bucket_finds_via_listing(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    traces_obj.trace_config.audio.search_bucket = True
    fake_gcs = MagicMock()
    fake_gcs.exists.return_value = False
    fake_gcs.find_first.return_value = (
        "gs://b/projnum/us/app-x/2026-05-01/c1/full-session.wav"
    )
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    uri = traces_obj.resolve_audio_uri("c1")
    assert uri.endswith("/c1/full-session.wav")
    fake_gcs.find_first.assert_called_once()


def test_resolve_audio_uri_search_bucket_returns_none_when_missing(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    traces_obj.trace_config.audio.search_bucket = True
    fake_gcs = MagicMock()
    fake_gcs.exists.side_effect = RuntimeError("nope")
    fake_gcs.find_first.return_value = None
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    assert traces_obj.resolve_audio_uri("c1") is None


def test_resolve_audio_uri_uses_app_config_bucket(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "audioRecordingConfig": {"gcsBucket": "gs://from-app"}
                }
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    t = Traces(app_name=APP, app_dir=str(tmp_path))
    t.history = MagicMock()
    t.history.get_conversation.return_value = _conv_dict()
    t.trace_config.audio.search_bucket = False
    assert t.resolve_audio_uri("c1") == "gs://from-app/c1.wav"


def test_download_audio_success(
    traces_obj: typing.Any, tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    traces_obj.trace_config.audio.search_bucket = False
    traces_obj.trace_config.audio.download_dir = str(tmp_path / "audio")

    fake_gcs = MagicMock()
    fake_gcs.download_to_file.return_value = str(tmp_path / "audio" / "c1.wav")
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    out = traces_obj.download_audio("c1")
    assert out.endswith("c1.wav")
    fake_gcs.download_to_file.assert_called_once()


def test_download_audio_no_uri_returns_none(traces_obj: typing.Any) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    assert traces_obj.download_audio("c1") is None


_FAKE_FILES = [
    "gs://b/p/conv-1/METADATA.json",
    "gs://b/p/conv-1/full-session.wav",
    "gs://b/p/conv-1/agent-turn-1.wav",
    "gs://b/p/conv-1/agent-turn-2.wav",
    "gs://b/p/conv-1/user-turn-1.wav",
]


def _patch_audio_files(
    traces_obj: typing.Any,
    monkeypatch: typing.Any,
    files: typing.Any = _FAKE_FILES,
) -> None:
    traces_obj.list_audio_files = MagicMock(return_value=files)
    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: "audio_part"
    )


def test_analyze_audio_no_files(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.list_audio_files = MagicMock(return_value=[])
    assert traces_obj.analyze_audio("c1") == {
        "error": "No audio files found for this conversation."
    }


def test_analyze_audio_runs_named_subset(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.side_effect = lambda parts, **_kw: (
        "PASS — voices match"
        if "same speaker" in parts[-1]
        else "FAIL — pause at 0:42"
    )
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio(
        "c1", metrics=["agent_voice_consistency", "no_long_pauses"]
    )
    assert set(out.keys()) == {"agent_voice_consistency", "no_long_pauses"}
    assert out["agent_voice_consistency"]["result"] == "PASS"
    assert out["no_long_pauses"]["result"] == "FAIL"
    # Voice consistency only sees agent-turn files
    assert all(
        "agent-turn" in f
        for f in out["agent_voice_consistency"]["files_analyzed"]
    )
    # No-long-pauses only sees full-session
    assert out["no_long_pauses"]["files_analyzed"] == [
        "gs://b/p/conv-1/full-session.wav"
    ]


def test_analyze_audio_runs_all_when_metrics_none(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS — looks fine"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio("c1")
    assert set(out.keys()) == set(ANALYSIS_REGISTRY.keys())


def test_analyze_audio_skips_unknown_metric(
    traces_obj: typing.Any, monkeypatch: typing.Any, caplog: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS — ok"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio(
        "c1", metrics=["agent_cutoff", "definitely_not_real"]
    )
    assert set(out.keys()) == {"agent_cutoff"}


def test_analyze_audio_skip_when_filter_returns_empty(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    """If a registered analysis sees no matching files, it returns SKIP."""
    _patch_audio_files(
        traces_obj,
        monkeypatch,
        # No agent-turn-*.wav files — voice consistency must skip.
        files=["gs://b/p/conv-1/full-session.wav"],
    )
    fake_gem = MagicMock()
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio("c1", metrics=["agent_voice_consistency"])
    assert out["agent_voice_consistency"]["result"] == "SKIP"
    fake_gem.generate_with_parts.assert_not_called()


def test_analyze_audio_uses_yaml_prompt_override(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    traces_obj.trace_config.gemini.audio_metrics = {
        "agent_cutoff": GeminiMetric(prompt="custom override prompt"),
    }
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    traces_obj.analyze_audio("c1", metrics=["agent_cutoff"])
    _args, kwargs = fake_gem.generate_with_parts.call_args
    parts = kwargs["parts"]
    # Last part is the prompt string; preceding ones are audio Parts.
    assert parts[-1] == "custom override prompt"


def test_analyze_audio_handles_gemini_none(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = None
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio("c1", metrics=["agent_cutoff"])
    assert out["agent_cutoff"]["result"] == "ERROR"


def test_analyze_audio_handles_unparseable_response(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "no verdict here"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio("c1", metrics=["agent_cutoff"])
    assert out["agent_cutoff"]["result"] == "UNKNOWN"
    assert out["agent_cutoff"]["justification"] == "no verdict here"


def test_analyze_audio_with_custom_questions_file(
    traces_obj: typing.Any, monkeypatch: typing.Any, tmp_path: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    q_file = tmp_path / "custom_questions.json"
    q_file.write_text(
        json.dumps(
            {
                "qaScorecard": {"displayName": "Custom"},
                "qaQuestions": [
                    {
                        "abbreviation": "custom_tone_check",
                        "questionBody": "Determine if the agent tone is empathetic.",
                        "answerInstructions": "Listen to the agent turns.",
                        "answerChoices": [
                            {
                                "key": "PASS",
                                "body": "tone is empathetic",
                                "score": 1.0,
                            },
                            {
                                "key": "FAIL",
                                "body": "tone is robotic",
                                "score": 0.0,
                            },
                        ],
                        "fileFilter": "agent-turn",
                    }
                ],
            }
        )
    )
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS — empathetic tone"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio(
        "c1",
        metrics=["custom_tone_check"],
        questions_path=str(q_file),
    )
    assert "custom_tone_check" in out
    assert out["custom_tone_check"]["result"] == "PASS"
    assert all(
        "agent-turn" in f for f in out["custom_tone_check"]["files_analyzed"]
    )


def test_analyze_audio_with_custom_metric_in_trace_yaml(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    traces_obj.trace_config.gemini.audio_metrics = {
        "custom_yaml_question": GeminiMetric(
            questionBody="Did the user sound frustrated?",
            answerInstructions="Check user audio files.",
            fileFilter="full-session",
        )
    }
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "FAIL — user sounded frustrated"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio("c1", metrics=["custom_yaml_question"])
    assert out["custom_yaml_question"]["result"] == "FAIL"
    assert out["custom_yaml_question"]["files_analyzed"] == [
        "gs://b/p/conv-1/full-session.wav"
    ]
    _args, kwargs = fake_gem.generate_with_parts.call_args
    prompt_sent = kwargs["parts"][-1]
    assert "Did the user sound frustrated?" in prompt_sent
    assert "Check user audio files." in prompt_sent


def test_analyze_audio_with_inline_questions_list(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS — clear audio"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.analyze_audio(
        "c1",
        metrics=["inline_clarity"],
        questions=[
            {
                "abbreviation": "inline_clarity",
                "questionBody": "Is the audio free of clipping?",
                "fileFilter": "full-session",
            }
        ],
    )
    assert out["inline_clarity"]["result"] == "PASS"
    assert out["inline_clarity"]["files_analyzed"] == [
        "gs://b/p/conv-1/full-session.wav"
    ]


def test_list_audio_files_uses_gcs_listing(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    fake_gcs = MagicMock()
    fake_gcs.find_dir_for_conversation.return_value = "p/d/conv-1/"
    fake_gcs.list_with_prefix.return_value = _FAKE_FILES
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    assert traces_obj.list_audio_files("conv-1") == _FAKE_FILES
    _, kwargs = fake_gcs.find_dir_for_conversation.call_args
    assert kwargs["conversation_id"] == "conv-1"
    # Hints are what keep discovery off the full-bucket scan path.
    assert kwargs["prefix_hints"][0] == "evaluations"
    assert len(kwargs["prefix_hints"]) == 4


def test_list_audio_files_returns_empty_when_no_bucket(
    traces_obj: typing.Any,
) -> None:
    assert traces_obj.list_audio_files("c1") == []


def test_list_audio_files_returns_empty_when_dir_not_found(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    fake_gcs = MagicMock()
    fake_gcs.find_dir_for_conversation.return_value = None
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    assert traces_obj.list_audio_files("c1") == []


def test_parse_pass_fail_branches() -> None:
    assert traces_mod._parse_pass_fail(None)["result"] == "ERROR"
    assert traces_mod._parse_pass_fail("PASS — all good")["result"] == "PASS"
    assert traces_mod._parse_pass_fail("FAIL — bad call")["result"] == "FAIL"
    # Sentence with PASS/FAIL embedded as a separate token.
    assert (
        traces_mod._parse_pass_fail("Result is PASS overall")["result"]
        == "PASS"
    )
    assert (
        traces_mod._parse_pass_fail("Final verdict: FAIL — bad")["result"]
        == "FAIL"
    )
    assert traces_mod._parse_pass_fail("nothing useful")["result"] == "UNKNOWN"


def test_triage_runs_metrics(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    fake_gem = MagicMock()
    fake_gem.generate.side_effect = lambda prompt, **_: f"resp:{prompt[:20]}"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.triage("c1", metrics=["hallucination"])
    assert list(out.keys()) == ["hallucination"]


def test_triage_runs_all_metrics_when_none_specified(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    fake_gem = MagicMock()
    fake_gem.generate.return_value = "x"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    out = traces_obj.triage("c1")
    assert set(out.keys()) == set(
        traces_obj.trace_config.gemini.triage_metrics.keys()
    )


def test_replay_with_diff(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()

    fake_sess = MagicMock()
    fake_sess.create_session_id.return_value = "sid"
    fake_sess.run.return_value = "raw"
    fake_sess.get_structured_response.return_value = {
        "agent_text": "different reply",
    }
    monkeypatch.setattr(
        traces_mod, "Sessions", MagicMock(return_value=fake_sess)
    )

    out = traces_obj.replay("c1")
    assert out["original"] == ["hello"]
    assert out["replay"] == ["different reply"]
    assert "+different reply" in out["diff"]


def test_replay_handles_session_run_failure(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    fake_sess = MagicMock()
    fake_sess.create_session_id.return_value = "sid"
    fake_sess.run.side_effect = RuntimeError("nope")
    monkeypatch.setattr(
        traces_mod, "Sessions", MagicMock(return_value=fake_sess)
    )
    out = traces_obj.replay("c1", diff=False)
    assert out["replay"] == ["<replay error: nope>"]
    assert "diff" not in out


def test_aggregate_stats(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    convs = [
        _conv("a", input_types=["INPUT_TYPE_TEXT"]),
        _conv("b", input_types=["INPUT_TYPE_AUDIO"]),
    ]
    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.return_value = convs

    def fake_get_normalized(cid: typing.Any) -> typing.Any:
        return {
            "conversation_id": cid,
            "source": "LIVE",
            "channel": "AUDIO" if cid == "b" else "TEXT",
            "start_time": "2026-05-01T00:00:00",
            "end_time": "2026-05-01T00:00:30",
            "entries": (
                [
                    {"kind": "tool_call", "tool": "lookup"},
                    {"kind": "agent_transfer", "target": "agent_b"},
                ]
                if cid == "a"
                else [{"kind": "tool_call", "tool": "calc"}]
            ),
        }

    traces_obj.get_normalized = fake_get_normalized
    stats = traces_obj.aggregate_stats(time_filter="7d")
    assert stats["total"] == 2
    assert stats["per_source"]["LIVE"] == 2
    assert stats["per_channel"]["TEXT"] == 1
    assert stats["per_channel"]["AUDIO"] == 1
    assert stats["success_rate_no_transfer"] == 0.5
    assert stats["duration_seconds"]["p50"] == 30.0
    tools = dict(stats["top_tools"])
    assert tools["lookup"] == 1
    assert tools["calc"] == 1


def test_aggregate_stats_handles_fetch_error(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.iter_conversations.return_value = [_conv("a")]
    traces_obj.get_normalized = MagicMock(side_effect=RuntimeError("err"))
    stats = traces_obj.aggregate_stats(time_filter="7d")
    assert stats["total"] == 0


def test_bundle_creates_zip(
    traces_obj: typing.Any, tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    traces_obj.trace_config.audio.search_bucket = False

    audio_local = tmp_path / "c1.wav"
    audio_local.write_bytes(b"audio")
    fake_gcs = MagicMock()
    fake_gcs.download_to_file.return_value = str(audio_local)
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )

    fake_logs_client = MagicMock()
    fake_logs_client.fetch.return_value = [{"msg": "x"}]
    monkeypatch.setattr(
        traces_mod,
        "CloudLogsClient",
        MagicMock(return_value=fake_logs_client),
    )

    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "audio finding"
    fake_gem.generate.return_value = "triage finding"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: "audio_part"
    )

    out = tmp_path / "out.zip"
    traces_obj.bundle(
        "c1",
        out_path=str(out),
        with_analysis=True,
        with_triage=True,
    )
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
    assert "transcript.json" in names
    assert "transcript.md" in names
    assert "report.html" in names
    assert "logs.json" in names
    assert "metadata.json" in names
    assert "gemini_analysis.json" in names
    assert "triage.json" in names
    assert "c1.wav" in names


def test_bundle_skips_failing_audio_download(
    traces_obj: typing.Any, tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.download_audio = MagicMock(side_effect=RuntimeError("nope"))
    out = tmp_path / "out.zip"
    traces_obj.bundle("c1", out_path=str(out), with_logs=False, with_audio=True)
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
    assert "transcript.json" in names
    assert "c1.wav" not in names


def test_report_bug_requires_bucket(traces_obj: typing.Any) -> None:
    with pytest.raises(ValueError, match=r"bug_report\.bucket"):
        traces_obj.report_bug("c1", reason="r")


def test_report_bug_uploads_artifacts(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.bug_report.bucket = "gs://bugs"
    traces_obj.trace_config.audio.bucket_override = "gs://b"
    traces_obj.trace_config.audio.search_bucket = False

    fake_gcs = MagicMock()
    fake_gcs.upload_string.side_effect = lambda uri, *_args, **_kw: uri
    fake_gcs.upload_file.side_effect = lambda uri, *_args, **_kw: uri
    fake_gcs.download_to_file.return_value = "/tmp/c1.wav"
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )

    # Pretend the audio file exists locally so upload_file is reached.
    monkeypatch.setattr(os.path, "exists", lambda p: p == "/tmp/c1.wav")

    fake_logs = MagicMock()
    fake_logs.fetch.return_value = [{"msg": "x"}]
    monkeypatch.setattr(
        traces_mod, "CloudLogsClient", MagicMock(return_value=fake_logs)
    )
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "ok"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: "p"
    )
    monkeypatch.setattr(traces_mod, "_gcloud_account", lambda: "u@x.com")

    info = traces_obj.report_bug("c1", reason="bug", severity="high")
    assert info["reason"] == "bug"
    assert info["severity"] == "high"
    assert "transcript.json" in info["uploaded"]
    assert "audio" in info["uploaded"]
    assert "logs.json" in info["uploaded"]
    assert "gemini_analysis.json" in info["uploaded"]
    assert "environment.json" in info["uploaded"]
    assert "bug_report.json" in info["uploaded"]


def test_report_bug_skips_failing_artifacts(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.history = MagicMock()
    traces_obj.history.get_conversation.return_value = _conv_dict()
    traces_obj.trace_config.bug_report.bucket = "gs://bugs"
    traces_obj.trace_config.bug_report.include = [
        "transcript",
        "logs",
        "audio",
        "gemini_analysis",
        "environment",
    ]

    fake_gcs = MagicMock()
    fake_gcs.upload_string.side_effect = lambda uri, *_a, **_k: uri
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    traces_obj.get_logs = MagicMock(side_effect=RuntimeError("logs fail"))
    traces_obj.download_audio = MagicMock(side_effect=RuntimeError("a fail"))
    traces_obj.analyze_audio = MagicMock(side_effect=RuntimeError("g fail"))
    info = traces_obj.report_bug("c1", reason="r")
    assert "audio" not in info["uploaded"]
    assert "gemini_analysis.json" not in info["uploaded"]


def test_console_url_format(traces_obj: typing.Any) -> None:
    # 1. Without source
    url = traces_obj.console_url("conv-1")
    assert url == (
        "https://ces.cloud.google.com/projects/p/locations/l/apps/a"
        "?panel=conversation_list&id=conv-1"
    )

    # 2. With source
    url_with_source = traces_obj.console_url("conv-1", source="LIVE")
    assert url_with_source == (
        "https://ces.cloud.google.com/projects/p/locations/l/apps/a"
        "?panel=conversation_list&id=conv-1&source=LIVE"
    )


def test_metadata_collects_fields(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    monkeypatch.setattr(traces_mod, "_gcloud_account", lambda: "kr@x")
    monkeypatch.setattr(traces_mod, "_git_sha", lambda: "abc123")
    md = traces_obj._metadata()
    assert md["app_name"] == APP
    assert md["gcloud_account"] == "kr@x"
    assert md["git_sha"] == "abc123"


def test_helpers_pure_logic() -> None:
    assert traces_mod._enum_name(None) is None
    assert traces_mod._enum_name(SimpleNamespace(name="X")) == "X"
    assert traces_mod._ts_iso(None) is None
    assert traces_mod._ts_iso("s") == "s"
    assert traces_mod._ts_iso(datetime.datetime(2026, 5, 1)).startswith(
        "2026-05-01"
    )
    assert traces_mod._parse_iso(None) is None
    assert traces_mod._parse_iso("not-a-date") is None
    assert traces_mod._parse_iso("2026-05-01T00:00:00Z") == datetime.datetime(
        2026, 5, 1, tzinfo=datetime.timezone.utc
    )
    assert traces_mod._duration_seconds(None, None) is None
    assert (
        traces_mod._duration_seconds(
            "2026-05-01T00:00:00", "2026-05-01T00:00:30"
        )
        == 30.0
    )
    assert traces_mod._percentile([], 50) is None
    assert traces_mod._percentile([1, 2, 3, 4], 50) == 3
    assert traces_mod._top_n({"a": 1, "b": 5, "c": 2}, 2) == [
        ("b", 5),
        ("c", 2),
    ]


def test_git_sha_and_gcloud_account_failures(monkeypatch: typing.Any) -> None:
    def boom(*_a: typing.Any, **_kw: typing.Any) -> NoReturn:
        raise FileNotFoundError("nope")

    monkeypatch.setattr(traces_mod.subprocess, "check_output", boom)
    assert traces_mod._git_sha() is None
    assert traces_mod._gcloud_account() is None


def test_git_sha_and_gcloud_account_success(monkeypatch: typing.Any) -> None:
    monkeypatch.setattr(
        traces_mod.subprocess, "check_output", lambda *a, **k: b"abc\n"
    )
    assert traces_mod._git_sha() == "abc"
    assert traces_mod._gcloud_account() == "abc"


def test_agent_text_per_turn() -> None:
    n = {
        "entries": [
            {"kind": "user", "turn": 0, "text": "hi"},
            {"kind": "agent", "turn": 0, "text": "hello"},
            {"kind": "agent", "turn": 1, "text": "second"},
            {"kind": "agent", "turn": 0, "text": "world"},
        ]
    }
    assert traces_mod._agent_text_per_turn(n) == ["hello world", "second"]


# ---------------------- audio transcription & reprocessing -------------------


def test_get_user_audio_uris(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    monkeypatch.setattr(
        traces_obj,
        "list_audio_files",
        lambda cid, start_time=None, *, prefer_eval=False: [
            "gs://bucket/dir/METADATA.json",
            "gs://bucket/dir/full-session.wav",
            "gs://bucket/dir/agent-turn-1.wav",
            "gs://bucket/dir/user-turn-1.wav",
            "gs://bucket/dir/agent-turn-2.wav",
            "gs://bucket/dir/user-turn-2.wav",
            "gs://bucket/dir/user-turn-5.wav",
        ],
    )
    user_audio_map = traces_obj.get_user_audio_uris("c1")
    assert user_audio_map == {
        1: "gs://bucket/dir/user-turn-1.wav",
        2: "gs://bucket/dir/user-turn-2.wav",
        5: "gs://bucket/dir/user-turn-5.wav",
    }


def test_get_agent_audio_uris(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    """Agent turns are picked up and user turns ignored, keyed 1-based."""
    monkeypatch.setattr(
        traces_obj,
        "list_audio_files",
        lambda cid, start_time=None, *, prefer_eval=False: [
            "gs://bucket/dir/METADATA.json",
            "gs://bucket/dir/full-session.wav",
            "gs://bucket/dir/agent-turn-2.wav",
            "gs://bucket/dir/agent-turn-1.wav",
            "gs://bucket/dir/user-turn-1.wav",
        ],
    )
    assert traces_obj.get_agent_audio_uris("c1") == {
        1: "gs://bucket/dir/agent-turn-1.wav",
        2: "gs://bucket/dir/agent-turn-2.wav",
    }


def test_get_agent_audio_uris_empty_without_recordings(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    monkeypatch.setattr(
        traces_obj,
        "list_audio_files",
        lambda cid, start_time=None, *, prefer_eval=False: [],
    )
    assert traces_obj.get_agent_audio_uris("c1") == {}


def test_recording_prefix_hints_brackets_the_date(
    traces_obj: typing.Any,
) -> None:
    """Recording dirs are partitioned by *local* date, so neighbouring days
    must be probed too — a conversation started just after midnight UTC is
    filed under the previous day.
    """
    hints = traces_obj._recording_prefix_hints("2026-09-18T06:12:00Z")
    assert hints[0] == "evaluations"
    dates = [h.split("/")[-1] for h in hints[1:]]
    assert dates == ["2026-09-18", "2026-09-17", "2026-09-19"]


def test_recording_prefix_hints_tolerates_bad_timestamp(
    traces_obj: typing.Any,
) -> None:
    """An unparseable timestamp degrades to today rather than raising."""
    hints = traces_obj._recording_prefix_hints("not-a-timestamp")
    assert hints[0] == "evaluations"
    assert len(hints) == 4


@patch("cxas_scrapi.core.traces.AudioTranscriber")
def test_transcribe_user_turns(
    mock_transcriber_cls: MagicMock,
    traces_obj: typing.Any,
    monkeypatch: typing.Any,
) -> None:
    mock_transcriber = MagicMock()

    def _mock_eval(
        reference_transcript: str,
        audio_source: str,
        turn_index: int | None = None,
        conversation_id: str | None = None,
        prompt: str | None = None,
    ) -> dict[str, typing.Any]:
        return {
            "conversation_id": conversation_id,
            "turn_index": turn_index,
            "audio_source": audio_source,
            "ces_transcript": reference_transcript,
            "gemini_transcript": "No",
            "wer": 0.0,
            "substitutions": 0,
            "deletions": 0,
            "insertions": 0,
            "hits": 1,
            "reference_words": 1,
            "hypothesis_words": 1,
            "contains_non_english": False,
        }

    mock_transcriber.evaluate_turn.side_effect = _mock_eval
    mock_transcriber_cls.return_value = mock_transcriber

    monkeypatch.setattr(
        traces_obj,
        "get_normalized",
        lambda cid: {
            "conversation_id": cid,
            "entries": [
                {
                    "kind": "user",
                    "turn": 0,
                    "text": "<event>session start</event>",
                },
                {
                    "kind": "user",
                    "turn": 1,
                    "text": "<context>agent speaking was interrupted. user did not hear the last agent response.</context>",
                },
                {"kind": "user", "turn": 1, "text": "No."},
                {"kind": "agent", "turn": 1, "text": "Okay."},
                {"kind": "user", "turn": 2, "text": "No."},
                {
                    "kind": "user",
                    "turn": 3,
                    "text": "<context>user pressed 1 on keypad.</context>",
                },
            ],
        },
    )
    monkeypatch.setattr(
        traces_obj,
        "get_user_audio_uris",
        lambda cid, start_time=None, *, prefer_eval=False: {
            1: "gs://bucket/dir/user-turn-1.wav",
            2: "gs://bucket/dir/user-turn-2.wav",
            3: "gs://bucket/dir/user-turn-3.wav",
        },
    )

    results = traces_obj.transcribe_user_turns("c1")
    assert len(results) == 2
    assert results[0]["turn_index"] == 1
    assert results[0]["ces_transcript"] == "No."
    assert results[0]["reprocessed"] is True
    assert results[0]["wer"] == 0.0
    assert results[1]["turn_index"] == 2
    assert results[1]["reprocessed"] is True


@patch("cxas_scrapi.core.traces.AudioTranscriber")
def test_transcribe_user_turns_only_non_english(
    mock_transcriber_cls: MagicMock,
    traces_obj: typing.Any,
    monkeypatch: typing.Any,
) -> None:
    mock_transcriber = MagicMock()
    mock_transcriber.evaluate_turn.return_value = {
        "conversation_id": "c1",
        "turn_index": 2,
        "ces_transcript": "Café",
        "gemini_transcript": "Cafe",
        "wer": 0.0,
        "substitutions": 0,
        "deletions": 0,
        "insertions": 0,
        "hits": 1,
        "reference_words": 1,
        "hypothesis_words": 1,
        "contains_non_english": True,
    }
    mock_transcriber_cls.return_value = mock_transcriber

    monkeypatch.setattr(
        traces_obj,
        "get_normalized",
        lambda cid: {
            "conversation_id": cid,
            "entries": [
                {"kind": "user", "turn": 1, "text": "Hello world"},
                {"kind": "user", "turn": 2, "text": "Café"},
            ],
        },
    )
    monkeypatch.setattr(
        traces_obj,
        "get_user_audio_uris",
        lambda cid, start_time=None, *, prefer_eval=False: {
            1: "gs://bucket/dir/user-turn-1.wav",
            2: "gs://bucket/dir/user-turn-2.wav",
        },
    )

    results = traces_obj.transcribe_user_turns("c1", only_non_english=True)
    assert len(results) == 2
    # Turn 1 is English -> skipped/not reprocessed
    assert results[0]["turn_index"] == 1
    assert results[0]["reprocessed"] is False
    assert results[0]["contains_non_english"] is False
    # Turn 2 is non-English -> reprocessed
    assert results[1]["turn_index"] == 2
    assert results[1]["reprocessed"] is True
    assert results[1]["contains_non_english"] is True


@patch("cxas_scrapi.core.traces.AudioTranscriber")
def test_reprocess_transcriptions_and_bq_append(
    mock_transcriber_cls: MagicMock,
    traces_obj: typing.Any,
    monkeypatch: typing.Any,
) -> None:
    mock_transcriber = MagicMock()
    mock_transcriber.transcribe.return_value = "Updated user speech"
    mock_transcriber_cls.return_value = mock_transcriber

    # Mock BigQuery Client
    mock_bq = MagicMock()
    mock_bq.insert_rows_json.return_value = []
    mock_row_1 = {
        "conversation_id": "c1",
        "turn_index": 1,
        "messages": [
            {
                "role": "user",
                "event_time": "2026-05-01T00:00:00Z",
                "chunks": [{"transcript": "Original speech"}],
            },
            {
                "role": "agent",
                "event_time": "2026-05-01T00:00:01Z",
                "chunks": [{"transcript": "Agent response"}],
            },
        ],
    }
    # Mock query returning row
    mock_query_job = MagicMock()
    mock_query_job.result.return_value = [mock_row_1]
    mock_bq.query.return_value = mock_query_job

    monkeypatch.setattr(
        traces_obj, "get_bigquery_client", lambda project_id: mock_bq
    )
    monkeypatch.setattr(
        traces_obj,
        "_get_remote_bigquery_export_settings",
        lambda: {
            "enabled": True,
            "project": "test-p",
            "dataset": "test_ds",
            "table": "test_app",
        },
    )
    monkeypatch.setattr(
        traces_obj,
        "get_user_audio_uris",
        lambda cid, start_time=None, *, prefer_eval=False: {
            1: "gs://bucket/dir/user-turn-1.wav"
        },
    )

    res = traces_obj.reprocess_transcriptions(
        conversation_id="c1",
        output_table="updates_table",
        dry_run=False,
    )

    assert res["source_table"] == "test-p.test_ds.a"
    assert res["output_table"] == "test-p.test_ds.updates_table"
    assert res["total_turns_reprocessed"] == 1
    assert res["turns"][0]["gemini_transcript"] == "Updated user speech"
    assert res["turns"][0]["appended_to_bq"] is True
    assert mock_bq.insert_rows_json.called


def test_resolve_and_list_audio_support_evaluation_audio_recording_config(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    # 1. App with ONLY evaluationAudioRecordingConfig in app.json
    eval_only_dir = tmp_path / "eval_only"
    eval_only_dir.mkdir()
    (eval_only_dir / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "evaluationAudioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-eval-audio"
                    }
                }
            }
        )
    )
    monkeypatch.chdir(eval_only_dir)
    t_eval_only = Traces(app_name=APP, app_dir=str(eval_only_dir))
    t_eval_only.history = MagicMock()
    t_eval_only.history.get_conversation.return_value = _conv_dict(
        cid="eval-c1", source="EVAL"
    )
    t_eval_only.trace_config.audio.search_bucket = False
    assert (
        t_eval_only.resolve_audio_uri("eval-c1")
        == "gs://cymbal-eval-audio/eval-c1.wav"
    )

    # 2. App with BOTH live and eval buckets prefers eval bucket for EVAL
    #    conversations and live bucket for LIVE conversations, while falling
    #    back across buckets during GCS discovery.
    dual_dir = tmp_path / "dual"
    dual_dir.mkdir()
    (dual_dir / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "audioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-live-audio"
                    },
                    "evaluationAudioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-eval-audio"
                    },
                }
            }
        )
    )
    t_dual = Traces(app_name=APP, app_dir=str(dual_dir))
    t_dual.trace_config.audio.search_bucket = False
    dual_apps = MagicMock()
    monkeypatch.setattr(traces_mod, "Apps", MagicMock(return_value=dual_apps))
    assert list(t_dual._iter_candidate_audio_buckets(prefer_eval=False)) == [
        "gs://cymbal-live-audio",
        "gs://cymbal-eval-audio",
    ]
    assert list(t_dual._iter_candidate_audio_buckets(prefer_eval=True)) == [
        "gs://cymbal-eval-audio",
        "gs://cymbal-live-audio",
    ]
    dual_apps.get_app.assert_not_called()
    assert (
        t_dual.resolve_audio_uri(
            "eval-c2", normalized=_conv_dict(cid="eval-c2", source="EVAL")
        )
        == "gs://cymbal-eval-audio/eval-c2.wav"
    )
    assert (
        t_dual.resolve_audio_uri(
            "live-c2", normalized=_conv_dict(cid="live-c2", source="LIVE")
        )
        == "gs://cymbal-live-audio/live-c2.wav"
    )

    # list_audio_files falls back from live bucket to eval bucket when called
    # without prefer_eval=True, and probes eval bucket first when prefer_eval=True.
    probed_buckets: list[str] = []
    fake_gcs = MagicMock()

    def _find_dir(
        bucket: str, conversation_id: str, prefix_hints: list[str]
    ) -> str | None:
        probed_buckets.append(bucket)
        if bucket == "gs://cymbal-eval-audio":
            return f"evaluations/{conversation_id}/"
        return None

    fake_gcs.find_dir_for_conversation.side_effect = _find_dir
    fake_gcs.list_with_prefix.return_value = [
        "gs://cymbal-eval-audio/evaluations/eval-c2/agent-turn-1.wav"
    ]
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )

    files_default = t_dual.list_audio_files("eval-c2")
    assert files_default == [
        "gs://cymbal-eval-audio/evaluations/eval-c2/agent-turn-1.wav"
    ]
    assert probed_buckets == [
        "gs://cymbal-live-audio",
        "gs://cymbal-eval-audio",
    ]

    probed_buckets.clear()
    files_prefer_eval = t_dual.list_audio_files("eval-c2", prefer_eval=True)
    assert files_prefer_eval == [
        "gs://cymbal-eval-audio/evaluations/eval-c2/agent-turn-1.wav"
    ]
    assert probed_buckets == ["gs://cymbal-eval-audio"]


def test_remote_evaluation_audio_bucket_fallback(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    fake_apps = MagicMock()
    fake_apps.get_app.return_value = SimpleNamespace(
        logging_settings=SimpleNamespace(
            audio_recording_config=None,
            evaluation_audio_recording_config=SimpleNamespace(
                gcs_bucket="gs://remote-eval-bucket"
            ),
        )
    )
    monkeypatch.setattr(traces_mod, "Apps", MagicMock(return_value=fake_apps))
    traces_obj.trace_config.audio.search_bucket = False
    uri = traces_obj.resolve_audio_uri(
        "eval-remote",
        normalized=_conv_dict(cid="eval-remote", source="EVAL"),
    )
    assert uri == "gs://remote-eval-bucket/eval-remote.wav"
    fake_apps.get_app.assert_called_once_with(APP)


def test_partial_local_config_merges_remote_eval_bucket_and_caches_failure(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    live_only_dir = tmp_path / "live_only"
    live_only_dir.mkdir()
    (live_only_dir / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "audioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-live-audio"
                    }
                }
            }
        )
    )
    monkeypatch.chdir(live_only_dir)
    fake_apps = MagicMock()
    fake_apps.get_app.return_value = SimpleNamespace(
        logging_settings=SimpleNamespace(
            audio_recording_config=SimpleNamespace(
                gcs_bucket="gs://cymbal-live-audio"
            ),
            evaluation_audio_recording_config=SimpleNamespace(
                gcs_bucket="gs://cymbal-remote-eval-audio"
            ),
        )
    )
    monkeypatch.setattr(traces_mod, "Apps", MagicMock(return_value=fake_apps))

    t = Traces(app_name=APP, app_dir=str(live_only_dir))
    t.trace_config.audio.search_bucket = False

    # Live lookup uses local audioRecordingConfig without calling remote Apps.
    assert t._get_audio_bucket() == "gs://cymbal-live-audio"
    fake_apps.get_app.assert_not_called()

    # EVAL conversation fetches remote evaluationAudioRecordingConfig even when
    # local app.json only defines audioRecordingConfig.
    assert t._get_audio_bucket(prefer_eval=True) == (
        "gs://cymbal-remote-eval-audio"
    )
    uri = t.resolve_audio_uri(
        "eval-c3",
        normalized=_conv_dict(cid="eval-c3", source="EVAL"),
    )
    assert uri == "gs://cymbal-remote-eval-audio/eval-c3.wav"
    fake_apps.get_app.assert_called_once_with(APP)

    # Offline / 403 remote Apps failure caches (None, None) so repeated lookups
    # never re-issue failing get_app RPCs.
    failing_apps = MagicMock()
    failing_apps.get_app.side_effect = PermissionError("403 Forbidden")
    monkeypatch.setattr(
        traces_mod, "Apps", MagicMock(return_value=failing_apps)
    )
    t_offline = Traces(app_name=APP, app_dir=str(live_only_dir))
    assert t_offline._get_audio_bucket(prefer_eval=True) == (
        "gs://cymbal-live-audio"
    )
    assert t_offline._get_audio_bucket(prefer_eval=True) == (
        "gs://cymbal-live-audio"
    )
    failing_apps.get_app.assert_called_once_with(APP)


def test_audio_bucket_fallback_survives_gcs_permission_error(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    dual_dir = tmp_path / "dual_err"
    dual_dir.mkdir()
    (dual_dir / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "audioRecordingConfig": {
                        "gcsBucket": "gs://restricted-prod-audio"
                    },
                    "evaluationAudioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-eval-audio"
                    },
                }
            }
        )
    )
    monkeypatch.chdir(dual_dir)
    t = Traces(app_name=APP, app_dir=str(dual_dir))
    t.trace_config.audio.search_bucket = True

    fake_gcs = MagicMock()
    fake_gcs.exists.side_effect = PermissionError("403 Forbidden")

    def _find_first(bucket: str, suffix: str) -> str | None:
        if bucket == "gs://restricted-prod-audio":
            raise PermissionError("403 Forbidden")
        return f"{bucket}/evaluations{suffix}"

    def _find_dir(
        bucket: str, conversation_id: str, prefix_hints: list[str]
    ) -> str | None:
        if bucket == "gs://restricted-prod-audio":
            raise PermissionError("403 Forbidden")
        return f"evaluations/{conversation_id}/"

    fake_gcs.find_first.side_effect = _find_first
    fake_gcs.find_dir_for_conversation.side_effect = _find_dir
    fake_gcs.list_with_prefix.return_value = [
        "gs://cymbal-eval-audio/evaluations/conv-9/full-session.wav"
    ]
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )

    resolved = t.resolve_audio_uri(
        "conv-9",
        normalized=_conv_dict(cid="conv-9", source="LIVE"),
    )
    assert (
        resolved == "gs://cymbal-eval-audio/evaluations/conv-9/full-session.wav"
    )

    listed = t.list_audio_files("conv-9", prefer_eval=False)
    assert listed == [
        "gs://cymbal-eval-audio/evaluations/conv-9/full-session.wav"
    ]


def test_direct_analyze_audio_and_transcribe_infer_eval_context(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    dual_dir = tmp_path / "dual_direct"
    dual_dir.mkdir()
    (dual_dir / "app.json").write_text(
        json.dumps(
            {
                "loggingSettings": {
                    "audioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-live-audio"
                    },
                    "evaluationAudioRecordingConfig": {
                        "gcsBucket": "gs://cymbal-eval-audio"
                    },
                }
            }
        )
    )
    monkeypatch.chdir(dual_dir)
    t = Traces(app_name=APP, app_dir=str(dual_dir))
    t.history = MagicMock()
    t.history.get_conversation.return_value = _conv_dict(
        cid="eval-direct",
        source="EVAL",
        start="2026-09-18T06:12:00",
        turns=[
            {"messages": [{"role": "agent", "chunks": [{"text": "hello"}]}]},
            {"messages": [{"role": "user", "chunks": [{"transcript": "hi"}]}]},
        ],
    )

    probed: list[tuple[str, list[str]]] = []
    fake_gcs = MagicMock()

    def _find_dir(
        bucket: str, conversation_id: str, prefix_hints: list[str]
    ) -> str | None:
        probed.append((bucket, list(prefix_hints)))
        if bucket == "gs://cymbal-eval-audio":
            return f"evaluations/{conversation_id}/"
        return None

    fake_gcs.find_dir_for_conversation.side_effect = _find_dir
    fake_gcs.list_with_prefix.return_value = [
        "gs://cymbal-eval-audio/evaluations/eval-direct/full-session.wav",
        "gs://cymbal-eval-audio/evaluations/eval-direct/user-turn-1.wav",
    ]
    monkeypatch.setattr(
        traces_mod, "GCSUtils", MagicMock(return_value=fake_gcs)
    )
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS - clean audio"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )
    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: "audio_part"
    )

    out = t.analyze_audio("eval-direct", metrics=["no_long_pauses"])
    assert out["no_long_pauses"]["result"] == "PASS"
    assert len(probed) == 1
    assert probed[0][0] == "gs://cymbal-eval-audio"
    assert "p/l/a/2026-09-18" in probed[0][1]

    probed.clear()
    fake_transcriber = MagicMock()
    fake_transcriber.evaluate_turn.return_value = {
        "conversation_id": "eval-direct",
        "turn_index": 1,
        "ces_transcript": "hi",
        "gemini_transcript": "hi",
        "wer": 0.0,
        "substitutions": 0,
        "deletions": 0,
        "insertions": 0,
        "hits": 1,
        "reference_words": 1,
        "hypothesis_words": 1,
        "contains_non_english": False,
    }
    monkeypatch.setattr(
        traces_mod,
        "AudioTranscriber",
        MagicMock(return_value=fake_transcriber),
    )
    turns = t.transcribe_user_turns("eval-direct")
    assert len(turns) == 1
    assert turns[0]["reprocessed"] is True
    fake_transcriber.evaluate_turn.assert_called_once()
    assert len(probed) == 1
    assert probed[0][0] == "gs://cymbal-eval-audio"
    assert "p/l/a/2026-09-18" in probed[0][1]


def test_list_audio_files_drops_empty_wavs_with_real_gcs_utils(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.trace_config.audio.bucket_override = "gs://cymbal-audio"
    marker = SimpleNamespace(name="evaluations/conv-1/METADATA.json", size=120)
    empty_wav = SimpleNamespace(
        name="evaluations/conv-1/agent-turn-1.wav", size=44
    )
    valid_wav = SimpleNamespace(
        name="evaluations/conv-1/agent-turn-2.wav", size=16044
    )

    mock_client = MagicMock()

    def _list_blobs(
        _bucket: str, prefix: str = "", max_results: int = 5000
    ) -> list[typing.Any]:
        if prefix == "evaluations/conv-1/":
            if max_results == 1:
                return [marker]
            return [marker, empty_wav, valid_wav]
        return []

    mock_client.list_blobs.side_effect = _list_blobs
    monkeypatch.setattr(
        "cxas_scrapi.utils.gcs_utils.storage.Client",
        MagicMock(return_value=mock_client),
    )

    assert traces_obj.list_audio_files("conv-1") == [
        "gs://cymbal-audio/evaluations/conv-1/METADATA.json",
        "gs://cymbal-audio/evaluations/conv-1/agent-turn-2.wav",
    ]


def test_list_audio_files_returns_empty_when_only_empty_wavs_remain(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.trace_config.audio.bucket_override = "gs://cymbal-audio"
    marker = SimpleNamespace(name="evaluations/conv-2/METADATA.json", size=120)
    empty_wav = SimpleNamespace(
        name="evaluations/conv-2/agent-turn-1.wav", size=44
    )
    zero_wav = SimpleNamespace(
        name="evaluations/conv-2/full-session.wav", size=0
    )

    mock_client = MagicMock()

    def _list_blobs(
        _bucket: str, prefix: str = "", max_results: int = 5000
    ) -> list[typing.Any]:
        if prefix == "evaluations/conv-2/":
            if max_results == 1:
                return [marker]
            return [marker, empty_wav, zero_wav]
        return []

    mock_client.list_blobs.side_effect = _list_blobs
    monkeypatch.setattr(
        "cxas_scrapi.utils.gcs_utils.storage.Client",
        MagicMock(return_value=mock_client),
    )

    assert traces_obj.list_audio_files("conv-2") == []


def test_resolve_audio_analyses_relative_questions_file_against_config_dir(
    tmp_path: typing.Any, monkeypatch: typing.Any
) -> None:
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir()
    other_dir = tmp_path / "other"
    other_dir.mkdir()

    q_file = cfg_dir / "cymbal_audio_questions.json"
    q_file.write_text(
        json.dumps(
            {
                "qaScorecard": {"displayName": "Cymbal Audio"},
                "qaQuestions": [
                    {
                        "abbreviation": "cymbal_clarity",
                        "questionBody": "Was the Cymbal agent audio clear?",
                        "fileFilter": "agent-turn",
                    }
                ],
            }
        )
    )
    trace_yaml = cfg_dir / "trace.yaml"
    trace_yaml.write_text(
        "audio:\n  questions_file: cymbal_audio_questions.json\n"
    )

    monkeypatch.chdir(other_dir)
    traces = Traces(
        app_name=APP,
        app_dir=str(tmp_path / "missing"),
        trace_config_path=str(trace_yaml),
    )
    resolved = traces._resolve_audio_analyses()
    assert "cymbal_clarity" in resolved
    assert "Cymbal agent audio clear" in resolved["cymbal_clarity"].prompt


def test_list_audio_files_honors_gcs_subclass_list_with_prefix_override(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.trace_config.audio.bucket_override = "gs://cymbal-audio"

    class _CustomGCS(traces_mod.GCSUtils):
        def __init__(self, **_kwargs: typing.Any) -> None:
            pass

        def find_dir_for_conversation(
            self, *_args: typing.Any, **_kwargs: typing.Any
        ) -> str:
            return "evaluations/conv-3/"

        def list_with_prefix(
            self, *_args: typing.Any, **_kwargs: typing.Any
        ) -> list[str]:
            return ["gs://cymbal-audio/evaluations/conv-3/agent-turn-1.wav"]

        def list_with_prefix_and_sizes(
            self, *_args: typing.Any, **_kwargs: typing.Any
        ) -> list[tuple[str, int | None]]:
            raise AssertionError("should call overridden list_with_prefix")

    monkeypatch.setattr(traces_mod, "GCSUtils", _CustomGCS)
    assert traces_obj.list_audio_files("conv-3") == [
        "gs://cymbal-audio/evaluations/conv-3/agent-turn-1.wav"
    ]


def test_analyze_audio_runs_checks_in_parallel_and_reuses_audio_files(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: kw["file_uri"]
    )
    traces_obj.list_audio_files = MagicMock(
        side_effect=AssertionError("should reuse supplied audio_files")
    )

    barrier = threading.Barrier(2, timeout=5.0)

    def _parallel_generate(parts: list[typing.Any], **kw: typing.Any) -> str:
        assert kw.get("thinking_level") == "low"
        barrier.wait()
        return "PASS — parallel ok"

    fake_gem = MagicMock()
    fake_gem.generate_with_parts.side_effect = _parallel_generate
    gem_cls = MagicMock(return_value=fake_gem)
    monkeypatch.setattr(traces_mod, "GeminiGenerate", gem_cls)

    out = traces_obj.analyze_audio(
        "c1",
        metrics=["agent_voice_consistency", "no_long_pauses"],
        model_name="gemini-3.5-flash-lite",
        audio_files=[
            "gs://b/p/conv-1/agent-turn-1.wav",
            "gs://b/p/conv-1/full-session.wav",
        ],
    )

    assert list(out.keys()) == ["agent_voice_consistency", "no_long_pauses"]
    assert all(entry["result"] == "PASS" for entry in out.values())
    assert gem_cls.call_args.kwargs["model_name"] == "gemini-3.5-flash-lite"
    traces_obj.list_audio_files.assert_not_called()

    fake_gem_g2 = MagicMock()
    fake_gem_g2.generate_with_parts.return_value = "PASS — ok"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem_g2)
    )
    traces_obj.analyze_audio(
        "c1",
        metrics=["agent_cutoff"],
        model_name="gemini-2.5-flash",
        audio_files=["gs://b/p/conv-1/agent-turn-1.wav"],
    )
    assert (
        fake_gem_g2.generate_with_parts.call_args.kwargs["thinking_level"]
        is None
    )


def test_analyze_audio_isolates_per_check_exception(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    _patch_audio_files(traces_obj, monkeypatch)

    def _flaky_generate(parts: list[typing.Any], **_kw: typing.Any) -> str:
        if "same speaker" in parts[-1]:
            raise RuntimeError("transient vertex error")
        return "PASS — no long pauses"

    fake_gem = MagicMock()
    fake_gem.generate_with_parts.side_effect = _flaky_generate
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )

    out = traces_obj.analyze_audio(
        "c1", metrics=["agent_voice_consistency", "no_long_pauses"]
    )

    assert out["agent_voice_consistency"]["result"] == "ERROR"
    assert (
        "transient vertex error"
        in out["agent_voice_consistency"]["justification"]
    )
    assert out["no_long_pauses"]["result"] == "PASS"


def test_measure_audio_checks_optional_deps_before_listing_gcs(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    traces_obj.list_audio_files = MagicMock(
        side_effect=AssertionError("should not list GCS when deps missing")
    )
    monkeypatch.setattr(
        traces_mod,
        "require_audio_metrics_deps",
        MagicMock(side_effect=ImportError("missing optional deps")),
    )

    with pytest.raises(ImportError, match="missing optional deps"):
        traces_obj.measure_audio("c1")

    traces_obj.list_audio_files.assert_not_called()


def test_traces_reuses_gcs_gemini_and_shared_audio_executor(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    gcs_ctor = MagicMock(side_effect=lambda **_kw: MagicMock())
    monkeypatch.setattr(traces_mod, "GCSUtils", gcs_ctor)
    first_gcs = traces_obj._get_gcs_utils()
    second_gcs = traces_obj._get_gcs_utils()
    assert first_gcs is second_gcs
    assert gcs_ctor.call_count == 1

    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: kw["file_uri"]
    )
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS — ok"
    gem_ctor = MagicMock(return_value=fake_gem)
    monkeypatch.setattr(traces_mod, "GeminiGenerate", gem_ctor)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as shared_pool:
        traces_obj._audio_executor = shared_pool
        with patch.object(
            shared_pool, "submit", wraps=shared_pool.submit
        ) as spy_submit:
            traces_obj.analyze_audio(
                "c1",
                metrics=["agent_voice_consistency", "no_long_pauses"],
                model_name="gemini-3.5-flash-lite",
                audio_files=[
                    "gs://b/p/c1/agent-turn-1.wav",
                    "gs://b/p/c1/full-session.wav",
                ],
            )
            traces_obj.analyze_audio(
                "c2",
                metrics=["agent_voice_consistency", "no_long_pauses"],
                model_name="gemini-3.5-flash-lite",
                audio_files=[
                    "gs://b/p/c2/agent-turn-1.wav",
                    "gs://b/p/c2/full-session.wav",
                ],
            )
    assert gem_ctor.call_count == 1
    assert spy_submit.call_count == 4


def test_remote_audio_buckets_transient_error_not_cached(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    app_resp = SimpleNamespace(
        logging_settings=SimpleNamespace(
            audio_recording_config=SimpleNamespace(gcs_bucket="gs://live-b"),
            evaluation_audio_recording_config=SimpleNamespace(
                gcs_bucket="gs://eval-b"
            ),
        )
    )
    fake_apps = MagicMock()
    fake_apps.get_app.side_effect = [TimeoutError("transient"), app_resp]
    monkeypatch.setattr(traces_mod, "Apps", MagicMock(return_value=fake_apps))

    assert traces_obj._get_remote_audio_buckets() == (None, None)
    assert traces_obj._remote_audio_buckets_cache is None

    assert traces_obj._get_remote_audio_buckets() == (
        "gs://live-b",
        "gs://eval-b",
    )
    assert traces_obj._get_remote_audio_buckets() == (
        "gs://live-b",
        "gs://eval-b",
    )
    assert fake_apps.get_app.call_count == 2


def test_traces_analyze_audio_falls_back_when_shared_executor_is_shutdown(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    monkeypatch.setattr(
        traces_mod.genai.types.Part, "from_uri", lambda **kw: kw["file_uri"]
    )
    fake_gem = MagicMock()
    fake_gem.generate_with_parts.return_value = "PASS — ok"
    monkeypatch.setattr(
        traces_mod, "GeminiGenerate", MagicMock(return_value=fake_gem)
    )

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    pool.shutdown(wait=True)
    traces_obj._audio_executor = pool

    out = traces_obj.analyze_audio(
        "c1",
        metrics=["agent_voice_consistency", "no_long_pauses"],
        model_name="gemini-3.5-flash-lite",
        audio_files=[
            "gs://b/p/c1/agent-turn-1.wav",
            "gs://b/p/c1/full-session.wav",
        ],
    )
    assert out["agent_voice_consistency"]["result"] == "PASS"
    assert out["no_long_pauses"]["result"] == "PASS"


def test_traces_cache_invalidates_on_creds_change(
    traces_obj: typing.Any, monkeypatch: typing.Any
) -> None:
    gcs_ctor = MagicMock(side_effect=lambda **_kw: MagicMock())
    gem_ctor = MagicMock(side_effect=lambda **_kw: MagicMock())
    monkeypatch.setattr(traces_mod, "GCSUtils", gcs_ctor)
    monkeypatch.setattr(traces_mod, "GeminiGenerate", gem_ctor)

    traces_obj.creds = object()
    g1 = traces_obj._get_gcs_utils()
    m1 = traces_obj._get_gemini_client("gemini-3.5-flash-lite")

    traces_obj.creds = object()
    g2 = traces_obj._get_gcs_utils()
    m2 = traces_obj._get_gemini_client("gemini-3.5-flash-lite")

    assert g1 is not g2
    assert m1 is not m2
    assert gcs_ctor.call_count == 2
    assert gem_ctor.call_count == 2
