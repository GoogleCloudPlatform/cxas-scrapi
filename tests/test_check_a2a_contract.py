# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for the cxas-a2a-agent offline cross-app contract validator."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / ".agents"
    / "skills"
    / "cxas-a2a-agent"
    / "scripts"
    / "check_a2a_contract.py"
)
_SPEC = importlib.util.spec_from_file_location(
    "check_a2a_contract", _SCRIPT_PATH
)
assert _SPEC is not None
assert _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["check_a2a_contract"] = _MOD
_SPEC.loader.exec_module(_MOD)


def _agent_card(url: str) -> dict[str, Any]:
    return {
        "name": "specialist",
        "description": "Handles domain requests.",
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": url,
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": "1.0",
            }
        ],
        "skills": [
            {
                "id": "handle",
                "name": "handle",
                "description": "Process one turn.",
                "tags": ["domain"],
            }
        ],
    }


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _build_valid_apps(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A valid orchestrator + payment + schedule system (shared by tests)."""
    orch = tmp_path / "orchestrator"
    pay = tmp_path / "payment_app"
    sched = tmp_path / "schedule_app"

    _write_json(
        orch / "app.json",
        {
            "variableDeclarations": [
                {"name": "a2a_in", "schema": {"type": "OBJECT"}},
                {"name": "a2a_out_pay", "schema": {"type": "OBJECT"}},
                {"name": "a2a_out_sched", "schema": {"type": "OBJECT"}},
            ]
        },
    )
    _write_json(
        orch / "agents" / "root" / "root.json",
        {"tools": ["call_pay", "call_pay_async", "call_sched"]},
    )
    pay_url = (
        "https://ces.googleapis.com/v1/projects/p/locations/us/apps/payment_app"
    )
    sched_url = (
        "https://ces.googleapis.com/v1/projects/p/locations/us/apps/sched_alias"
    )
    _write_json(
        orch / "tools" / "call_pay" / "call_pay.json",
        {
            "name": "call_pay",
            "executionType": "SYNCHRONOUS",
            "remoteAgentTool": {
                "name": "call_pay",
                "description": "Payment specialist.",
                "agentCard": _agent_card(pay_url),
                "inputVariableMapping": {"a2a_in": "a2a_in"},
                "outputVariableMapping": {"a2a_out": "a2a_out_pay"},
            },
        },
    )
    _write_json(
        orch / "tools" / "call_pay_async" / "call_pay_async.json",
        {
            "name": "call_pay_async",
            "executionType": "ASYNCHRONOUS",
            "remoteAgentTool": {
                "name": "call_pay_async",
                "description": "Async payment specialist.",
                "agentCard": _agent_card(pay_url),
                "inputVariableMapping": {"a2a_in": "a2a_in"},
                "outputVariableMapping": {"a2a_out": "a2a_out_pay"},
            },
        },
    )
    _write_json(
        orch / "tools" / "call_sched" / "call_sched.json",
        {
            "name": "call_sched",
            "executionType": "SYNCHRONOUS",
            "remoteAgentTool": {
                "name": "call_sched",
                "description": "Schedule specialist.",
                "agentCard": _agent_card(sched_url),
                "inputVariableMapping": {"a2a_in": "a2a_in"},
                "outputVariableMapping": {"a2a_out": "a2a_out_sched"},
            },
        },
    )
    for spec_dir in (pay, sched):
        _write_json(
            spec_dir / "app.json",
            {
                "variableDeclarations": [
                    {"name": "a2a_in", "schema": {"type": "OBJECT"}},
                    {"name": "a2a_out", "schema": {"type": "OBJECT"}},
                ]
            },
        )

    return orch, pay, sched


def test_valid_orchestrator_and_specialists_pass(tmp_path: Path) -> None:
    orch, pay, sched = _build_valid_apps(tmp_path)
    findings = _MOD.validate(orch, [pay], {"call_sched": sched})
    assert findings == []


def test_detects_contract_errors_and_warnings(tmp_path: Path) -> None:
    orch = tmp_path / "orch"
    spec_a = tmp_path / "spec_a"
    spec_b = tmp_path / "spec_b"

    _write_json(
        orch / "app.json",
        {
            "variableDeclarations": [
                {"name": "a2a_in", "schema": {"type": "OBJECT"}},
                {"name": "shared_out", "schema": {"type": "OBJECT"}},
                {"name": "current_date", "schema": {"type": "STRING"}},
            ]
        },
    )
    _write_json(
        orch / "agents" / "root" / "root.json",
        {"tools": ["t_a", "t_a_async"]},
    )
    _write_json(
        spec_a / "app.json",
        {
            "variableDeclarations": [
                {"name": "a2a_in", "schema": {"type": "OBJECT"}}
            ]
        },
    )
    _write_json(
        spec_b / "app.json",
        {
            "variableDeclarations": [
                {"name": "a2a_in", "schema": {"type": "OBJECT"}},
                {"name": "a2a_out", "schema": {"type": "OBJECT"}},
            ]
        },
    )
    url_a = "https://ces.googleapis.com/v1/projects/p/locations/us/apps/spec_a"
    url_b = "https://ces.googleapis.com/v1/projects/p/locations/us/apps/spec_b"
    _write_json(
        orch / "tools" / "t_a" / "t_a.json",
        {
            "name": "t_a",
            "remoteAgentTool": {
                "agentCard": _agent_card(url_a),
                "inputVariableMapping": {
                    "a2a_in": "a2a_in",
                    "bearer_token": "missing_token",
                },
                "outputVariableMapping": {"a2a_out": "shared_out"},
            },
        },
    )
    _write_json(
        orch / "tools" / "t_a_async" / "t_a_async.json",
        {
            "name": "t_a_async",
            "executionType": "ASYNCHRONOUS",
            "remoteAgentTool": {
                "agentCard": _agent_card(url_a),
                "outputVariableMapping": {"a2a_out": "other_var"},
            },
        },
    )
    _write_json(
        orch / "tools" / "t_b" / "t_b.json",
        {
            "name": "t_b",
            "remoteAgentTool": {
                "agentCard": _agent_card(url_b),
                "outputVariableMapping": {"a2a_out": "shared_out"},
            },
        },
    )

    codes = {f.code for f in _MOD.validate(orch, [spec_a, spec_b], {})}
    assert {
        "A2A006",  # unregistered tool t_b
        "A2A007",  # undeclared orchestrator variables
        "A2A008",  # undeclared specialist variables
        "A2A009",  # colliding outputVariableMapping target shared_out
        "A2A010",  # credential-like inputVariableMapping key
        "A2A012",  # reserved current_date declared
        "A2A013",  # stateless tool without inputVariableMapping
        "A2A014",  # async twin outputVariableMapping drift
    }.issubset(codes)


def _edit(path: Path, change: Callable[[dict[str, Any]], Any]) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def _drop_var(name: str) -> Callable[[dict[str, Any]], Any]:
    return lambda d: d.update(
        variableDeclarations=[
            v for v in d["variableDeclarations"] if v["name"] != name
        ]
    )


def _tool(orch: Path, name: str) -> Path:
    return orch / "tools" / name / f"{name}.json"


# One break at a time on the valid system; each must be caught, and only by
# its own code.
_BREAKS = {
    "orchestrator output variable undeclared": (
        lambda o, p, s: _edit(o / "app.json", _drop_var("a2a_out_pay")),
        {"A2A007"},
    ),
    "specialist input variable undeclared": (
        lambda o, p, s: _edit(p / "app.json", _drop_var("a2a_in")),
        {"A2A008"},
    ),
    "two specialists share one output variable": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"),
            lambda d: d["remoteAgentTool"].update(
                outputVariableMapping={"a2a_out": "a2a_out_pay"}
            ),
        ),
        {"A2A009"},
    ),
    "remote tool not registered on any agent": (
        lambda o, p, s: _edit(
            o / "agents" / "root" / "root.json",
            lambda d: d.update(tools=["call_pay_async", "call_sched"]),
        ),
        {"A2A006"},
    ),
    "agent card missing": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"),
            lambda d: d["remoteAgentTool"].pop("agentCard"),
        ),
        {"A2A003"},
    ),
    "agent card without skills": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"),
            lambda d: d["remoteAgentTool"]["agentCard"].update(skills=[]),
        ),
        {"A2A005"},
    ),
    "plain-HTTP specialist URL": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"),
            lambda d: d["remoteAgentTool"]["agentCard"]["supportedInterfaces"][
                0
            ].update(url="http://example.com/apps/sched"),
        ),
        {"A2A011"},
    ),
    "tool JSON with a second tool-type field": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"), lambda d: d.update(pythonFunction={})
        ),
        {"A2A002"},
    ),
    "interface without protocolVersion": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"),
            lambda d: d["remoteAgentTool"]["agentCard"]["supportedInterfaces"][
                0
            ].pop("protocolVersion"),
        ),
        {"A2A004"},
    ),
    "input mapping that is not an object": (
        lambda o, p, s: _edit(
            _tool(o, "call_sched"),
            lambda d: d["remoteAgentTool"].update(
                inputVariableMapping=["a2a_in"]
            ),
        ),
        # The tool is then stateless with no usable input mapping (A2A013).
        {"A2A015", "A2A013"},
    ),
    "credential mapped back to the orchestrator": (
        lambda o, p, s: (
            _edit(
                o / "app.json",
                lambda d: d["variableDeclarations"].append(
                    {"name": "pay_token", "schema": {"type": "STRING"}}
                ),
            ),
            _edit(
                p / "app.json",
                lambda d: d["variableDeclarations"].append(
                    {"name": "access_token", "schema": {"type": "STRING"}}
                ),
            ),
            *(
                _edit(
                    _tool(o, name),
                    lambda d: d["remoteAgentTool"][
                        "outputVariableMapping"
                    ].update(access_token="pay_token"),
                )
                # Both twins, or their output mappings differ (A2A014).
                for name in ("call_pay", "call_pay_async")
            ),
        ),
        {"A2A010"},
    ),
}


@pytest.mark.parametrize("label", sorted(_BREAKS))
def test_each_break_is_caught_on_its_own(tmp_path: Path, label: str) -> None:
    orch, pay, sched = _build_valid_apps(tmp_path)
    breaker, expected = _BREAKS[label]
    breaker(orch, pay, sched)
    codes = {f.code for f in _MOD.validate(orch, [pay], {"call_sched": sched})}
    assert codes == expected, (label, codes)


def test_relative_map_path_checks_the_specialist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A --map path is checked whatever form it is given in (here relative).
    orch, pay, _ = _build_valid_apps(tmp_path)
    _edit(tmp_path / "schedule_app" / "app.json", _drop_var("a2a_in"))
    monkeypatch.chdir(tmp_path)
    findings = _MOD.validate(orch, [pay], {"call_sched": Path("schedule_app")})
    assert {(f.code, f.subject) for f in findings} == {("A2A008", "call_sched")}


def test_no_tools_listed_on_any_agent_is_caught(tmp_path: Path) -> None:
    orch, pay, sched = _build_valid_apps(tmp_path)
    _edit(orch / "agents" / "root" / "root.json", lambda d: d.update(tools=[]))
    findings = _MOD.validate(orch, [pay], {"call_sched": sched})
    assert {f.code for f in findings} == {"A2A006"}
    assert {f.subject for f in findings} == {
        "call_pay",
        "call_pay_async",
        "call_sched",
    }


def test_specialist_never_matched_is_reported(tmp_path: Path) -> None:
    # Without --map, the schedule app (URL app ID `sched_alias`) never matches
    # its directory, so its variables would go unchecked without a warning.
    orch, pay, sched = _build_valid_apps(tmp_path)
    findings = _MOD.validate(orch, [pay, sched], {})
    assert [(f.severity, f.code, f.app) for f in findings] == [
        ("WARNING", "A2A016", "schedule_app")
    ]


def test_no_remote_tools_is_a_warning(tmp_path: Path) -> None:
    orch, _, _ = _build_valid_apps(tmp_path)
    for name in ("call_pay", "call_pay_async", "call_sched"):
        _tool(orch, name).unlink()
    findings = _MOD.validate(orch, [], {})
    assert [(f.severity, f.code) for f in findings] == [("WARNING", "A2A000")]


def test_missing_specialist_app_json(tmp_path: Path) -> None:
    orch, pay, sched = _build_valid_apps(tmp_path)
    (pay / "app.json").unlink()
    codes = {f.code for f in _MOD.validate(orch, [pay], {"call_sched": sched})}
    # The app is unreadable, and so every variable mapped into it is unknown.
    assert codes == {"A2A001", "A2A008"}
