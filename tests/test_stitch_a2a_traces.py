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
"""Unit tests for the cxas-a2a-agent offline trace stitcher."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / ".agents"
    / "skills"
    / "cxas-a2a-agent"
    / "scripts"
    / "stitch_a2a_traces.py"
)
_SPEC = importlib.util.spec_from_file_location(
    "stitch_a2a_traces", _SCRIPT_PATH
)
assert _SPEC is not None
assert _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["stitch_a2a_traces"] = _MOD
_SPEC.loader.exec_module(_MOD)


def _spec_trace(
    conv_id: str,
    *,
    nonce_in: str = "n1",
    nonce_out: str = "n1",
    start_time: str = "2026-12-09T15:00:01Z",
    end_time: str = "2026-12-09T15:00:02Z",
) -> dict:
    return {
        "conversation_id": conv_id,
        "entries": [
            {"kind": "user", "turn": 0, "text": "Pay $60 today"},
            {
                "kind": "tool_call",
                "turn": 0,
                "name": "record_amount",
                "args": {"a2a_in": {"nonce": nonce_in}},
            },
            {
                "kind": "tool_response",
                "turn": 0,
                "name": "record_amount",
                "response": {"a2a_out": {"nonce": nonce_out}},
            },
            {"kind": "agent", "turn": 0, "text": "Got it, $60 today."},
        ],
        "turn_metrics": [
            {
                "turn": 0,
                "start_time": start_time,
                "end_time": end_time,
                "duration_ms": 840.0,
            }
        ],
    }


def test_adk_orchestrator_clean_stitch(tmp_path: Path) -> None:
    orch = {
        "orchestrator_session_id": "adk-sess-001",
        "hops": [
            {
                "turn": 1,
                "specialist": "payment",
                "context_id": "adk-pay-aaaa1111",
                "nonce": "n1",
                "echoed_nonce": "n1",
                "task": "Pay $60 today",
                "spoken_response": "Got it, $60 today.",
                "outcome": "in_progress",
                "t_send": "2026-12-09T15:00:00Z",
                "t_recv": "2026-12-09T15:00:02Z",
            }
        ],
    }
    spec = _spec_trace("adk-pay-aaaa1111", nonce_in="n1", nonce_out="n1")

    orch_file = tmp_path / "orch.json"
    spec_file = tmp_path / "pay.json"
    orch_file.write_text(json.dumps(orch), encoding="utf-8")
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    result = _MOD.stitch(orch, {"payment": spec})
    assert result["anomalies"] == []
    assert len(result["hops"]) == 1
    assert result["hops"][0]["matched_specialist_turn"]["turn"] == 0
    assert (
        _MOD.main(
            [
                "--orchestrator",
                str(orch_file),
                "--specialist",
                f"payment={spec_file}",
                "--format",
                "md",
            ]
        )
        == 0
    )


def test_detects_session_collision_nonce_mismatch_and_turn_drift() -> None:
    # Two specialists sharing the same context_id AND orchestrator sharing it.
    orch = {
        "orchestrator_session_id": "shared-sess-99",
        "hops": [
            {
                "turn": 1,
                "specialist": "payment",
                "context_id": "shared-sess-99",
                "nonce": "n-expected",
                "echoed_nonce": "n-stale",
                "task": "Pay $60",
            },
            {
                "turn": 2,
                "specialist": "payment",
                "context_id": "shared-sess-99",
                "nonce": "n-2",
                "task": "Confirm",
            },
        ],
    }
    pay_spec = _spec_trace(
        "shared-sess-99", nonce_in="n-expected", nonce_out="n-stale"
    )
    ptp_spec = _spec_trace(
        "shared-sess-99", nonce_in="n-ptp", nonce_out="n-ptp"
    )

    result = _MOD.stitch(orch, {"payment": pay_spec, "ptp": ptp_spec})
    codes = {a["code"] for a in result["anomalies"]}
    assert "COLLISION_SHARED_ID" in codes
    assert "NONCE_MISMATCH" in codes
    assert "TURN_COUNT_MISMATCH" in codes
    assert "UNMATCHED_HOP" in codes


def test_ces_orchestrator_trace_extracts_hops_by_tool_name() -> None:
    orch = {
        "conversation_id": "ces-orch-123",
        "entries": [
            {
                "kind": "tool_call",
                "turn": 1,
                "name": "call_payment_specialist",
                "args": {
                    "task": "Pay $60 today",
                    "contextId": "ces-pay-456",
                    "a2a_in": {"nonce": "n99"},
                },
            },
            {
                "kind": "tool_response",
                "turn": 1,
                "name": "call_payment_specialist",
                "response": {
                    "message": {
                        "context_id": "ces-pay-456",
                        "parts": [{"text": "Got it, $60 today."}],
                    },
                    "a2a_out": {"nonce": "n99"},
                },
            },
        ],
        "turn_metrics": [
            {
                "turn": 1,
                "start_time": "2026-12-09T15:00:00Z",
                "end_time": "2026-12-09T15:00:02Z",
                "duration_ms": 1200.0,
            }
        ],
    }
    pay_spec = _spec_trace("ces-pay-456", nonce_in="n99", nonce_out="n99")

    result = _MOD.stitch(orch, {"payment": pay_spec})
    assert result["anomalies"] == []
    assert len(result["hops"]) == 1
    matched = result["hops"][0]["matched_specialist_turn"]
    assert matched["conversation_id"] == "ces-pay-456"


def _ces_shared_orch(turns: int) -> dict:
    """A CES orchestrator trace whose specialist hops reuse its session ID."""
    entries = []
    for t in range(1, turns + 1):
        entries += [
            {
                "kind": "tool_call",
                "turn": t,
                "name": "call_payment_specialist",
                "args": {"task": f"turn {t}", "a2a_in": {"nonce": f"n{t}"}},
            },
            {
                "kind": "tool_response",
                "turn": t,
                "name": "call_payment_specialist",
                "response": {
                    "message": {
                        "context_id": "ces-shared-1",
                        "parts": [{"text": "ok"}],
                    },
                    "a2a_out": {"nonce": f"n{t}"},
                },
            },
        ]
    return {
        "conversation_id": "ces-shared-1",
        "entries": entries,
        "turn_metrics": [],
    }


def test_ces_to_ces_shared_session_id_alone_is_info() -> None:
    # CES remoteAgentTool hands the specialist the orchestrator's session ID.
    result = _MOD.stitch(
        _ces_shared_orch(1),
        {"payment": _spec_trace("ces-shared-1", nonce_in="n1", nonce_out="n1")},
    )
    shared = [
        a for a in result["anomalies"] if a["code"] == "COLLISION_SHARED_ID"
    ]
    assert [a["severity"] for a in shared] == ["INFO"]
    assert not any(
        a["severity"] in ("ERROR", "WARNING") for a in result["anomalies"]
    )


def test_ces_to_ces_shared_session_id_with_missing_turns_is_warning() -> None:
    # Two hops dispatched, one specialist turn stored: a lost turn.
    result = _MOD.stitch(
        _ces_shared_orch(2),
        {"payment": _spec_trace("ces-shared-1", nonce_in="n1", nonce_out="n1")},
    )
    shared = [
        a for a in result["anomalies"] if a["code"] == "COLLISION_SHARED_ID"
    ]
    assert [a["severity"] for a in shared] == ["WARNING"]
    assert any(a["code"] == "TURN_COUNT_MISMATCH" for a in result["anomalies"])


def _ces_orch(entries: list[dict]) -> dict:
    return {
        "conversation_id": "ces-orch-777",
        "entries": entries,
        "turn_metrics": [],
    }


def _a2a_call(turn: int, tool: str, task: str) -> list[dict]:
    """One CES remote-tool call and its reply, keyed `tool` as `cxas trace get`
    writes it."""
    return [
        {
            "kind": "tool_call",
            "turn": turn,
            "tool": tool,
            "args": {"task": task},
        },
        {
            "kind": "tool_response",
            "turn": turn,
            "tool": tool,
            "response": {"message": {"parts": [{"text": f"re: {task}"}]}},
        },
    ]


def test_cloud_logs_from_trace_get_with_logs_are_matched() -> None:
    # `cxas trace get --with-logs` puts the rows under extras["Cloud Logs"].
    spec = _spec_trace("pay-ctx-1")
    spec["extras"] = {
        "Cloud Logs": [
            {"timestamp": "2026-12-09T15:00:01.500Z", "message": "in turn"},
            {"timestamp": "2026-12-09T16:00:00Z", "message": "later"},
        ]
    }
    _, turns = _MOD._extract_specialist_turns("payment", spec)
    assert [row["message"] for row in turns[0].logs] == ["in turn"]


def test_non_a2a_tool_containing_the_label_is_not_a_hop() -> None:
    orch = _ces_orch(
        [
            {
                "kind": "tool_call",
                "turn": 0,
                "tool": "lookup_payment_status",
                "args": {},
            },
            {
                "kind": "tool_response",
                "turn": 0,
                "tool": "lookup_payment_status",
                "response": {"status": "ok"},
            },
            *_a2a_call(1, "call_payment_specialist", "Pay $60 today"),
        ]
    )
    result = _MOD.stitch(orch, {"payment": _spec_trace("pay-ctx-1")})
    assert [h["task"] for h in result["hops"]] == ["Pay $60 today"]
    assert result["anomalies"] == []


def test_tool_named_explicitly_when_it_lacks_the_label() -> None:
    orch = _ces_orch(_a2a_call(1, "call_billing", "Pay $60 today"))
    spec = {"payment": _spec_trace("pay-ctx-1")}
    assert _MOD.stitch(orch, spec)["hops"] == []
    result = _MOD.stitch(orch, spec, {"call_billing": "payment"})
    assert [h["specialist"] for h in result["hops"]] == ["payment"]
    assert _MOD._parse_tool_arg(["payment=call_billing"]) == {
        "call_billing": "payment"
    }


def test_overlapping_calls_to_one_tool_keep_their_own_replies() -> None:
    first, second = (
        _a2a_call(1, "call_payment_specialist", "first"),
        _a2a_call(1, "call_payment_specialist", "second"),
    )
    orch = _ces_orch([first[0], second[0], first[1], second[1]])
    result = _MOD.stitch(orch, {"payment": _spec_trace("pay-ctx-1")})
    assert [(h["task"], h["spoken_response"]) for h in result["hops"]] == [
        ("first", "re: first"),
        ("second", "re: second"),
    ]


def test_null_turn_numbers_do_not_crash_and_joins_are_reported() -> None:
    orch = _ces_orch(_a2a_call(1, "call_payment_specialist", "Pay $60 today"))
    orch["entries"][0]["turn"] = None
    spec = _spec_trace("pay-ctx-1")
    spec["entries"][0]["turn"] = None
    result = _MOD.stitch(orch, {"payment": spec})
    assert [h["join"] for h in result["hops"]] == ["sequence"]
    assert "joined by: sequence" in _MOD.render_markdown(result)
