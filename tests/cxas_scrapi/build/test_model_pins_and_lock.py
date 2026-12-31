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

"""Tests for env model pins and manifest lock_policy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.build import model_pins as mp
from cxas_scrapi.build.builder import BuildError, build_app
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME, BuildManifest
from cxas_scrapi.utils import linter as _lint
from cxas_scrapi.utils.envs import ResolvedEnv
from tests.cxas_scrapi import build_fixtures as _bf

if TYPE_CHECKING:
    from pathlib import Path

_ID1 = "profiles/profile_1/identity.yaml"
_POL1 = "profiles/profile_1/channel_policy.yaml"
_AGENT_PIN = "gemini-2.5-flash"
_GR_PIN = "gemini-2.5-flash-lite"
_DS_PIN = "gemini-2.5-pro"
_ALL_PINS = {"agent": _AGENT_PIN, "guardrail": _GR_PIN, "data_store": _DS_PIN}


def _lint_errors(
    app_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    manifests_dir: Path | None = None,
) -> list[Any]:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    cfg = _lint.LintConfig.load(app_dir)
    disc = _lint.Discovery(app_dir / cfg.app_dir, app_dir / cfg.evals_dir)
    ctx = _lint.build_context(app_dir, cfg, disc)
    ctx.manifests_dir = manifests_dir
    rep = _lint.LintReport()
    _lint.run_rules(_lint.build_registry(), cfg, ctx, disc, rep)
    return [r for r in rep.results if r.severity == _lint.Severity.ERROR]


def _make_lintable_ws(tmp_path: Path) -> _bf.BuildWorkspace:
    """Create a minimal workspace whose built output passes full cxas lint."""
    ws = _bf.make_build_workspace(tmp_path)
    for rel, body in {
        "app.json": '{"name":"projects/p/locations/us/apps/a","displayName":"@@profile.display_name@@","rootAgent":"default_agent","globalInstruction":"global_instruction.txt"}',
        "agents/default_agent/default_agent.json": '{"displayName":"default_agent","instruction":"agents/default_agent/instruction.txt","childAgents":["custom_entry"],"tools":["end_session","kb_search"]}',
        "agents/default_agent/instruction.txt": "Transfer to {@AGENT: custom_entry} or call {@TOOL: kb_search} and {@TOOL: end_session}.\n",
        "agents/custom_entry/custom_entry.json": '{"displayName":"custom_entry","instruction":"agents/custom_entry/instruction.txt","modelSettings":{"model":"gemini-2.5-pro"},"tools":["end_session"]}',
        "agents/custom_entry/instruction.txt": "Finish with {@TOOL: end_session}.\n",
        "agents/pruned_agent_dir/pruned_agent_dir.json": '{"displayName":"pruned_agent_display","instruction":"agents/pruned_agent_dir/instruction.txt"}',
        "agents/pruned_agent_dir/instruction.txt": "Unused.\n",
        "tools/end_session/end_session.json": '{"displayName":"end_session","systemTool":{"name":"end_session","description":"Ends session."}}',
        "tools/kb_search/kb_search.json": '{"displayName":"kb_search","dataStoreTool":{"name":"kb_search","description":"Search knowledge base.","modalityConfigs":[{"modalityType":"TEXT","rewriterConfig":{"disabled":false},"summarizationConfig":{"disabled":false}},{"modalityType":"AUDIO","rewriterConfig":{"disabled":true,"modelSettings":{}},"summarizationConfig":{"disabled":true}}]}}',
        "guardrails/profile_guardrail/profile_guardrail.json": '{"displayName":"profile_guardrail","enabled":true,"llmPolicy":{"prompt":"Guard @@profile.display_name@@."},"action":{"respondImmediately":{"responses":[{"text":"Blocked."}]}}}',
        "guardrails/sec_guard/sec_guard.json": '{"displayName":"sec_guard","enabled":true,"llmPromptSecurity":{"customPolicy":{"prompt":"Security check."}},"action":{"respondImmediately":{"responses":[{"text":"Blocked."}]}}}',
        "guardrails/filter_guard/filter_guard.json": '{"displayName":"filter_guard","enabled":true,"contentFilter":{"bannedContents":["badword"],"matchType":"SIMPLE_STRING_MATCH"},"action":{"respondImmediately":{"responses":[{"text":"Blocked."}]}}}',
        "tools/active_tool/active_tool.json": '{"displayName":"active_tool","pythonFunction":{"name":"active_tool","pythonCode":"tools/active_tool/python_function/python_code.py","description":"Active helper tool."}}',
        "tools/active_tool/python_function/python_code.py": 'def active_tool() -> dict:\n    """Active helper."""\n    return {}\n',
        "tools/secret_tool_dir/secret_tool_dir.json": '{"displayName":"secret_tool_disabled","systemTool":{"name":"secret_tool_disabled","description":"Channel-gated tool."}}',
        "environment.json": "{}\n",
    }.items():
        ws.w(rel, body)
    return ws


@pytest.mark.parametrize("app_file", ["app.json", "app.yaml"])
def test_model_pins_apply_to_app_guardrails_and_active_data_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app_file: str
) -> None:
    ws = _make_lintable_ws(tmp_path)
    if app_file == "app.yaml":
        (ws.core / "app.json").unlink()
        ws.w(
            "app.yaml",
            'name: projects/p/locations/us/apps/a\ndisplayName: "@@profile.display_name@@"\nrootAgent: default_agent\nglobalInstruction: global_instruction.txt\n',
        )
    ws.env_prod(
        env_vars={"agent_pin": _AGENT_PIN},
        models={**_ALL_PINS, "agent": "@@env.agent_pin@@"},
        app={"modelSettings": {"temperature": 0.2}},
    )
    out = ws.build("out_pins").out_dir
    reader = _bf.read_json if app_file.endswith(".json") else _bf.read_yaml
    assert reader(out / app_file)["modelSettings"] == {
        "model": _AGENT_PIN,
        "temperature": 0.2,
    }

    def rj(rel: str) -> Any:
        return _bf.read_json(out / rel)

    # models.agent pins app config ONLY; explicit agent overrides stay intact.
    assert "modelSettings" not in rj("agents/default_agent/default_agent.json")
    assert rj("agents/custom_entry/custom_entry.json")["modelSettings"] == {
        "model": "gemini-2.5-pro"
    }
    # Guardrails: llmPolicy & llmPromptSecurity.customPolicy pinned, contentFilter untouched.
    gr1 = rj("guardrails/profile_guardrail/profile_guardrail.json")
    gr2 = rj("guardrails/sec_guard/sec_guard.json")
    assert gr1["llmPolicy"]["modelSettings"]["model"] == _GR_PIN
    assert (
        gr2["llmPromptSecurity"]["customPolicy"]["modelSettings"]["model"]
        == _GR_PIN
    )
    assert "modelSettings" not in rj(
        "guardrails/filter_guard/filter_guard.json"
    )
    # Data store: active modality subconfigs pinned, disabled ones skipped.
    mods = rj("tools/kb_search/kb_search.json")["dataStoreTool"][
        "modalityConfigs"
    ]
    assert mods[0]["rewriterConfig"]["modelSettings"]["model"] == _DS_PIN
    assert mods[0]["summarizationConfig"]["modelSettings"]["model"] == _DS_PIN
    assert mods[1]["rewriterConfig"]["modelSettings"] == {}
    assert "modelSettings" not in mods[1]["summarizationConfig"]

    assert not [
        r for r in _lint_errors(out, monkeypatch) if r.rule_id == "P005"
    ]
    bm = BuildManifest.load_json(out / BUILD_MANIFEST_FILENAME)
    assert bm.model_pins == _ALL_PINS
    assert bm.lock_policy is None


def test_model_pin_deployments_and_override_conflicts(tmp_path: Path) -> None:
    ws = _make_lintable_ws(tmp_path)
    ws.w("global_instruction.txt", "Hello @@profile.display_name@@\n")

    def _dep(did: str, ch: str, mod: str, ms: dict[str, Any]) -> dict[str, Any]:
        return {
            "deployment_id": did,
            "channel": ch,
            "modality": mod,
            "model_settings": ms,
        }

    deps = {
        "voice": _dep("dv", "VOICE_TELEPHONY", "AUDIO", {"model": "g-live"}),
        "digital": _dep("dd", "DIGITAL_APP", "TEXT", {"temperature": 0.3}),
    }
    dist = {
        "app_id": "${namespace}-p1",
        "manifests": [f"manifests/{_ID1}", f"manifests/{_POL1}"],
        "deployments": deps,
    }
    ws.env_prod(
        namespace="acme",
        models={"agent": _AGENT_PIN},
        distributions={"profile_1": dist},
    )
    for dep, ch, want in (
        ("voice", "VOICE_TELEPHONY", {"model": "g-live"}),
        ("digital", "DIGITAL_APP", {"model": _AGENT_PIN, "temperature": 0.3}),
    ):
        out = build_app(
            ws.core,
            ws.manifests,
            "profile_1",
            ch,
            "prod",
            tmp_path / f"out_{dep}",
            deployment=dep,
        ).out_dir
        assert _bf.read_json(out / "app.json")["modelSettings"] == want

    for app_ov in (
        {"modelSettings": {"model": _DS_PIN}},
        {"modelSettings": None},
    ):
        ws.env_prod(models={"agent": _AGENT_PIN}, app=app_ov)
        with pytest.raises(BuildError, match=r"Conflicting key.*models\.agent"):
            ws.build("out_conflict")


def test_model_pins_unit_extraction_utf8_pin_app_false_and_guards(
    tmp_path: Path,
) -> None:
    pins = mp.ModelPins(agent=_DS_PIN, guardrail=_AGENT_PIN)
    assert pins.to_dict() == {"agent": _DS_PIN, "guardrail": _AGENT_PIN}

    cfg_p = tmp_path / "envs/prod/config.yaml"
    env_d = {"default": {"agent": {"temperature": 0.2}}}
    raw_m = {"agent": " @@env.m@@ ", "data_store": None, **env_d}
    got = mp.extract_model_pins(
        ResolvedEnv("prod", cfg_p, tmp_path, models=raw_m),
        render_text=lambda s: s.replace("@@env.m@@", "gemini-3-flash"),
    )
    assert got == mp.ModelPins(agent="gemini-3-flash")
    assert (
        mp.extract_model_pins(
            ResolvedEnv("prod", cfg_p, tmp_path, models=env_d)
        )
        is None
    )
    with pytest.raises(BuildError, match="non-empty string"):
        mp.extract_model_pins(
            ResolvedEnv("prod", cfg_p, tmp_path, models={"agent": 123})
        )
    with pytest.raises(BuildError, match="blank"):
        mp.extract_model_pins(
            ResolvedEnv("prod", cfg_p, tmp_path, models={"agent": "   "})
        )

    mp.validate_app_model_pin_conflict({"modelSettings": {"temperature": 0.1}})
    for mapping, pat in (
        ({"modelSettings": {"model": _AGENT_PIN}}, r"modelSettings\.model"),
        ({"model_settings": None}, r"model_settings: null"),
        ({"modelSettings": "bad"}, r"Expected .*modelSettings.*mapping"),
    ):
        with pytest.raises(ValueError, match=pat):
            mp.validate_app_model_pin_conflict(mapping)

    app_p = _bf.write_file(
        tmp_path / "app.json",
        '{"displayName":"Müller App","modelSettings":{"temperature":0.2}}\n',
    )
    gr_p = _bf.write_file(
        tmp_path / "guardrails/s/s.json",
        '{"displayName":"s","llmPolicy":{"prompt":"ok"}}',
    )
    mp.apply_model_pins(tmp_path, mp.ModelPins(agent="g-app", guardrail="g-1"))
    assert "Müller App" in app_p.read_text(encoding="utf-8")
    assert _bf.read_json(app_p)["modelSettings"] == {
        "temperature": 0.2,
        "model": "g-app",
    }

    mp.apply_model_pins(
        tmp_path, mp.ModelPins(agent="g-skip", guardrail="g-2"), pin_app=False
    )
    assert _bf.read_json(app_p)["modelSettings"]["model"] == "g-app"
    assert _bf.read_json(gr_p)["llmPolicy"]["modelSettings"]["model"] == "g-2"

    for payload, pat in (
        ('{"displayName":"A","modelSettings":"bad"}\n', "object/mapping"),
        ('{"displayName":"A","displayName":"B"}\n', "Duplicate JSON key"),
    ):
        app_p.write_text(payload, encoding="utf-8")
        with pytest.raises(BuildError, match=pat):
            mp.apply_model_pins(tmp_path, mp.ModelPins(agent=_DS_PIN))


def test_build_manifest_records_lock_policy_and_omits_when_absent(
    tmp_path: Path,
) -> None:
    ws = _bf.make_build_workspace(tmp_path)
    cases: list[tuple[str, bool | None]] = [
        ("locked: true\n", True),
        ("locked: false\n", False),
        ("", None),
    ]
    for i, (raw_locked, want) in enumerate(cases):
        ws.env_prod(raw=f"{raw_locked}env_vars:\n  api: {_bf.API_TEMPLATE}\n")
        mf = ws.build(f"out_lock_{i}").out_dir / BUILD_MANIFEST_FILENAME
        raw = _bf.read_json(mf)
        assert BuildManifest.load_json(mf).lock_policy is want
        if want is None:
            assert "lock_policy" not in raw
        else:
            assert raw["lock_policy"] == {"locked": want}
        assert "model_pins" not in raw


def test_model_pin_applies_when_deployment_model_template_renders_blank(
    tmp_path: Path,
) -> None:
    ws = _make_lintable_ws(tmp_path)
    ws.w("global_instruction.txt", "Hello @@profile.display_name@@\n")
    ms = {"model": "@@env.live_model@@", "temperature": 0.3}
    dep = {
        "deployment_id": "dv",
        "channel": "VOICE_TELEPHONY",
        "modality": "AUDIO",
        "model_settings": ms,
    }
    mf = [f"manifests/{_ID1}", f"manifests/{_POL1}"]
    dist = {
        "app_id": "${namespace}-p1",
        "manifests": mf,
        "deployments": {"voice": dep},
    }
    ws.env_prod(
        namespace="acme",
        env_vars={"live_model": "   "},
        models={"agent": _AGENT_PIN},
        distributions={"profile_1": dist},
    )
    out = build_app(
        ws.core,
        ws.manifests,
        "profile_1",
        "VOICE_TELEPHONY",
        "prod",
        tmp_path / "out_blank_tpl",
        deployment="voice",
    ).out_dir
    assert _bf.read_json(out / "app.json")["modelSettings"] == {
        "model": _AGENT_PIN,
        "temperature": 0.3,
    }
