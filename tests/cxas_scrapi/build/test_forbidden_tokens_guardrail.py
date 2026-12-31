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

"""Tests for the opt-in runtime forbidden-tokens contentFilter guardrail."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.build import forbidden_tokens_guardrail as ftg
from cxas_scrapi.build.builder import BuildError
from cxas_scrapi.build.manifests import ManifestError
from cxas_scrapi.utils import linter as _lint
from tests.cxas_scrapi import build_fixtures as _bf

if TYPE_CHECKING:
    from pathlib import Path

_ID1 = "profiles/profile_1/identity.yaml"
_ALL_PINS = {
    "agent": "gemini-2.5-flash",
    "guardrail": "gemini-2.5-flash-lite",
    "data_store": "gemini-2.5-pro",
}


def _set_lint(ws: _bf.BuildWorkspace, tokens: list[str], enforce: Any) -> None:
    cfg = {"forbidden_tokens": tokens, "enforce_runtime_guardrail": enforce}
    ws.edit_m(_ID1, lambda d: d.__setitem__("lint", cfg))


def _make_lintable_guardrail_ws(tmp_path: Path) -> _bf.BuildWorkspace:
    ws = _bf.make_build_workspace(tmp_path)
    for rel, body in {
        "app.json": '{"name":"projects/p/locations/us/apps/a","displayName":"@@profile.display_name@@","rootAgent":"default_agent","globalInstruction":"global_instruction.txt"}',
        "agents/default_agent/default_agent.json": '{"displayName":"default_agent","instruction":"agents/default_agent/instruction.txt","childAgents":["custom_entry"],"tools":["end_session"]}',
        "agents/default_agent/instruction.txt": "Transfer to {@AGENT: custom_entry} or call {@TOOL: end_session}.\n",
        "agents/custom_entry/custom_entry.json": '{"displayName":"custom_entry","instruction":"agents/custom_entry/instruction.txt","tools":["end_session"]}',
        "agents/custom_entry/instruction.txt": "Finish with {@TOOL: end_session}.\n",
        "agents/pruned_agent_dir/pruned_agent_dir.json": '{"displayName":"pruned_agent_display","instruction":"agents/pruned_agent_dir/instruction.txt"}',
        "agents/pruned_agent_dir/instruction.txt": "Unused.\n",
        "tools/end_session/end_session.json": '{"displayName":"end_session","systemTool":{"name":"end_session","description":"Ends session."}}',
        "tools/active_tool/active_tool.json": '{"displayName":"active_tool","pythonFunction":{"name":"active_tool","pythonCode":"tools/active_tool/python_function/python_code.py","description":"Active helper tool."}}',
        "tools/active_tool/python_function/python_code.py": 'def active_tool() -> dict:\n    """Active helper."""\n    return {}\n',
        "tools/secret_tool_dir/secret_tool_dir.json": '{"displayName":"secret_tool_disabled","systemTool":{"name":"secret_tool_disabled","description":"Channel-gated tool."}}',
        "guardrails/profile_guardrail/profile_guardrail.json": '{"displayName":"profile_guardrail","enabled":true,"llmPolicy":{"prompt":"Guard @@profile.display_name@@."},"action":{"respondImmediately":{"responses":[{"text":"Blocked."}]}}}',
        "environment.json": "{}\n",
    }.items():
        ws.w(rel, body)
    return ws


def test_forbidden_tokens_guardrail_inactive_and_errors(tmp_path: Path) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    for i, (tokens, enforce) in enumerate(
        ((["Profile Two"], False), (["   ", ""], True), ([], True))
    ):
        _set_lint(ws, tokens, enforce)
        out = ws.build(f"out_no_gr_{i}").out_dir
        grs = _bf.read_json(out / "app.json").get("guardrails") or []
        assert not (out / ftg.FORBIDDEN_TOKENS_GUARDRAIL_REL).exists()
        assert ftg.FORBIDDEN_TOKENS_GUARDRAIL_ID not in grs

    _set_lint(ws, ["Rival Corp"], True)
    flat = f"guardrails/{ftg.FORBIDDEN_TOKENS_GUARDRAIL_ID}.json"
    for rel, out_name in (
        (flat, "out_collide_flat"),
        (ftg.FORBIDDEN_TOKENS_GUARDRAIL_REL.as_posix(), "out_collide"),
    ):
        ws.w(rel, {"displayName": ftg.FORBIDDEN_TOKENS_GUARDRAIL_ID})
        with pytest.raises(BuildError, match="already exists"):
            ws.build(out_name)
        (ws.core / rel).unlink()

    _set_lint(ws, ["Rival Corp"], "true")
    with pytest.raises(ManifestError, match="enforce_runtime_guardrail"):
        ws.build("out_bad_bool")


def test_forbidden_tokens_guardrail_synthesized_and_passes_full_lint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_lintable_guardrail_ws(tmp_path)
    _set_lint(ws, [" Profile Two ", "Rival Corp", "Profile Two", "  "], True)
    ws.env_prod(models=_ALL_PINS, app={"guardrails": ["profile_guardrail"]})
    out = ws.build("out_gr").out_dir
    gr = _bf.read_json(out / ftg.FORBIDDEN_TOKENS_GUARDRAIL_REL)
    assert (gr["displayName"], gr["enabled"], "modelSettings" in gr) == (
        ftg.FORBIDDEN_TOKENS_GUARDRAIL_ID,
        True,
        False,
    )
    assert gr["contentFilter"] == {
        "bannedContentsInAgentResponse": ["Profile Two", "Rival Corp"],
        "matchType": ftg.MATCH_TYPE_WORD_BOUNDARY,
    }
    assert gr["action"]["respondImmediately"]["responses"][0]["text"]
    assert _bf.read_json(out / "app.json")["guardrails"] == [
        "profile_guardrail",
        ftg.FORBIDDEN_TOKENS_GUARDRAIL_ID,
    ]
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    cfg = _lint.LintConfig.load(out)
    disc = _lint.Discovery(out / cfg.app_dir, out / cfg.evals_dir)
    ctx, rep = _lint.build_context(out, cfg, disc), _lint.LintReport()
    ctx.manifests_dir = ws.manifests
    _lint.run_rules(_lint.build_registry(), cfg, ctx, disc, rep)
    assert [r for r in rep.results if r.severity == _lint.Severity.ERROR] == []


@pytest.mark.parametrize("tokens", [[], ["   "]], ids=["empty", "blank_only"])
def test_handwritten_guardrail_not_exempt_from_leak_scan_without_active_tokens(
    tmp_path: Path, tokens: list[str]
) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    _set_lint(ws, tokens, True)
    cf = {
        "bannedContentsInAgentResponse": ["Profile Two"],
        "matchType": ftg.MATCH_TYPE_WORD_BOUNDARY,
    }
    ws.w(
        ftg.FORBIDDEN_TOKENS_GUARDRAIL_REL.as_posix(),
        {"displayName": ftg.FORBIDDEN_TOKENS_GUARDRAIL_ID, "contentFilter": cf},
    )
    pat = r"profile_forbidden_tokens\.json: leaked identity value 'Profile Two' from profile 'profile_2'"
    with pytest.raises(BuildError, match=pat):
        ws.build("out_leak")
