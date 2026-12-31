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

"""Unit tests for conditional blocks and disabled-resource pruning."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from cxas_scrapi.build.builder import BuildError, build_all
from cxas_scrapi.build.template_engine import ConditionalSyntaxError
from tests.cxas_scrapi import build_fixtures as _bf

_API_TPL, _WS = _bf.API_TEMPLATE, _bf.BuildWorkspace
_rj, _ry = _bf.read_json, _bf.read_yaml
_POLICY = "profiles/profile_1/channel_policy.yaml"
_IDENTITY = "profiles/profile_1/identity.yaml"
_VOICE, _DIGITAL = "VOICE_TELEPHONY", "DIGITAL_APP"
_APPS = "projects/p/locations/l/apps"
_APP = f"{_APPS}/a"
_SCOPED_APP = {"name": _APP, "displayName": "App", "rootAgent": "default_agent"}
_DEF_DIR = "agents/default_agent"
_DEF_AGENT = f"{_DEF_DIR}/default_agent.json"
_DEF_INSTR = f"{_DEF_DIR}/instruction.txt"
_SECRET_TOOL = "tools/secret_tool_dir/secret_tool_dir.json"
_PRUNED_AGENT = "agents/pruned_agent_dir/pruned_agent_dir.json"
_DIS_T, _DIS_A = "secret_tool_disabled", "pruned_agent_display"
_CH_DIG = "{@startChannel_DIGITAL_APP}"
_CH_DIG_E = "{@endChannel_DIGITAL_APP}"
_CH_V = "{@startChannel_VOICE_TELEPHONY}"
_CH_VE = "{@endChannel_VOICE_TELEPHONY}"
_FLOW_VALUE = f"pythonFunction: {_CH_V}{{name: extra}}{_CH_VE}\n"
_COMMENT_YAML = "tools/n/n.yaml"
_MOD_BLK = "{@startModality_AUDIO}\nval\n{@endModality_AUDIO}\n"


def _patch_ch(ws: _WS, ch: str = _VOICE, **updates: Any) -> None:
    ws.edit_m(_POLICY, lambda d: d["channels"][ch].update(updates))


def _disable(ws: _WS, key: str, *items: str, ch: str = _VOICE) -> None:
    ws.edit_m(
        _POLICY,
        lambda d: d["channels"][ch].setdefault(key, []).extend(items),
    )


def _lexicon(ws: _WS, **pairs: str) -> None:
    ws.edit_m(
        _IDENTITY,
        lambda d: d["profile_variables"]["lexicon"].update(pairs),
    )


def _wf(ws: _WS, files: dict[str, Any]) -> None:
    for rel, body in files.items():
        ws.w(rel, body)


def _ws(tmp_path: Path) -> _bf.BuildWorkspace:
    tmp_path.mkdir(parents=True, exist_ok=True)
    ws = _bf.make_build_workspace(tmp_path)
    _patch_ch(ws, disabled_agents=[_DIS_A], disabled_tools=[_DIS_T])
    return ws


@pytest.fixture(name="ws")
def pruning_workspace(tmp_path: Path) -> _WS:
    return _ws(tmp_path)


def _fail(ws: _WS, match: str, out: str = "out", ch: str = _VOICE) -> str:
    with pytest.raises(BuildError, match=match) as ei:
        ws.build(out, ch=ch)
    return str(ei.value)


def test_build_all_prunes_updates_refs_and_warns_mentions(
    tmp_path: Path,
) -> None:
    ws, out = _ws(tmp_path), tmp_path / "out"
    reports = build_all(ws.core, ws.manifests, out, "prod")
    p1v, p1d = out / "profile_1/voice_telephony", out / "profile_1/digital_app"
    assert len(reports) == 3
    assert (p1v / "tools/active_tool").exists()
    for resource in ("agents/pruned_agent_dir", "tools/secret_tool_dir"):
        assert not (p1v / resource).exists()
        assert (p1d / resource).is_dir()
    da = _rj(p1v / _DEF_AGENT)
    assert (
        _rj(p1v / "app.json")["rootAgent"],
        _rj(p1d / "app.json")["rootAgent"],
        da["childAgents"],
        da["tools"],
    ) == ("custom_entry", "default_agent", [], ["active_tool"])
    rv = next(r for r in reports if r.channel == _VOICE)
    assert any(f"mentions pruned tool {_DIS_T}" in w for w in rv.warnings)


_COND_INSTRUCTION = (
    f"{_CH_V}\nVoice mode for @@profile.display_name@@.\n"
    f"{{@startAgentEnabled_{_DIS_A}}}\nRoute to {{@AGENT: {_DIS_A}}}.\n"
    f"{{@endAgentEnabled_{_DIS_A}}}\n{{@startProfile_profile_1}}\n"
    f"Profile One voice fallback.\n{{@endProfile_profile_1}}\n{_CH_VE}\n"
    f"{_CH_DIG}\nDigital mode for @@profile.display_name@@.\n"
    f"{{@startToolEnabled_{_DIS_T}}}\nCall {{@TOOL: {_DIS_T}}}.\n"
    f"{{@endToolEnabled_{_DIS_T}}}\n{_CH_DIG_E}\n"
    "Inline: {@startProfile_profile_1}P1{@endProfile_profile_1}"
    "{@startProfile_profile_2}P2{@endProfile_profile_2}\n"
)


@pytest.mark.parametrize(
    ("kwargs", "present", "absent"),
    [
        (
            {"ch": _VOICE},
            (
                "Voice mode for Profile One.",
                "Profile One voice fallback.",
                "Inline: P1",
            ),
            ("Digital mode", _DIS_A, "{@start"),
        ),
        (
            {"profile": "profile_2"},
            (
                "Digital mode for Profile Two.",
                f"Call {{@TOOL: {_DIS_T}}}.",
                "Inline: P2",
            ),
            ("Voice mode",),
        ),
    ],
    ids=["voice_p1", "digital_p2"],
)
def test_conditional_blocks_keep_matching_blocks(
    ws: _WS,
    kwargs: dict[str, str],
    present: tuple[str, ...],
    absent: tuple[str, ...],
) -> None:
    ws.w(_DEF_INSTR, _COND_INSTRUCTION)
    rep = ws.build("out", **kwargs)
    assert not rep.warnings
    body = (rep.out_dir / _DEF_INSTR).read_text("utf-8")
    assert all(s in body for s in present)
    assert all(s not in body for s in absent)


def test_root_agent_fallback_and_identity_block(ws: _WS) -> None:
    ws.w("app.json", f'{{"displayName":"Fallback App","rootAgent":"{_DIS_A}"}}')
    ws.w(
        "global_instruction.txt", "HEADER\n@@profile.identity_block@@\nFOOTER\n"
    )
    out = ws.build("out", ch=_VOICE).out_dir
    assert _rj(out / "app.json")["rootAgent"] == "custom_entry"
    gi = (out / "global_instruction.txt").read_text("utf-8")
    assert gi.startswith("HEADER\n# Profile: Profile One")
    assert gi.endswith("FOOTER\n")


_UNBAL_ERR = "Unbalanced or mismatched conditional"
_UNK_ERR = r"(?i)unknown conditional"


@pytest.mark.parametrize(
    ("content", "err"),
    [
        ("{@startProfile_profile_1}\nUnclosed.\n", "Unbalanced conditional"),
        (f"{_CH_DIG_E}\n", _UNBAL_ERR),
        (f"{_CH_DIG}\n{{@endProfile_profile_1}}\n", _UNBAL_ERR),
        (
            f"{_CH_DIG}A{{@startProfile_profile_1}}B{_CH_DIG_E}C{{@endProfile_profile_1}}\n",
            "overlapping inline",
        ),
        (
            "{@startChannel_API}\n{@startProfile_profile_1}x\n{@endChannel_API}\n",
            "Unbalanced inline conditional",
        ),
        ("{@startBrand_profile_1}\nLeaked\n{@endBrand_profile_1}\n", _UNK_ERR),
        (
            "Prefix {@startBrand_profile_1}Leaked{@endBrand_profile_1}\n",
            _UNK_ERR,
        ),
        ("{@startRegion_EU}\nLeaked\n{@endRegion_EU}\n", _UNK_ERR),
    ],
)
def test_malformed_conditionals_fail_fast(
    ws: _WS, content: str, err: str
) -> None:
    ws.w("global_instruction.txt", content)
    _fail(ws, err, ch=_DIGITAL)


def test_yaml_pruning_and_app_yaml_settings(ws: _WS) -> None:
    for rel in (_PRUNED_AGENT, _SECRET_TOOL, "app.json"):
        (ws.core / rel).unlink()
    _wf(
        ws,
        {
            "agents/pruned_agent_dir/pruned_agent_dir.yaml": f"displayName: {_DIS_A}\n",
            "tools/secret_tool_dir/secret_tool_dir.yml": f"displayName: {_DIS_T}\n",
            "agents/yaml_parent/yaml_parent.yaml": f"displayName: yaml_parent\nchildAgents:\n  - {_DIS_A}\n  - displayName: {_DIS_A}\n  - default_agent\ntools:\n  - {_DIS_T}\n  - active_tool\n",
            "agents/yaml_map_agent/yaml_map_agent.yml": f"displayName: yaml_map_agent\ntools:\n  {_DIS_T}:\n    enabled: true\n  active_tool:\n    enabled: true\n",
            "app.yaml": f"displayName: YAML App\nrootAgent: {_DIS_A}\n",
        },
    )
    out = ws.build("out", ch=_VOICE).out_dir
    assert not (out / "agents/pruned_agent_dir").exists()
    assert not (out / "tools/secret_tool_dir").exists()
    parent = _ry(out / "agents/yaml_parent/yaml_parent.yaml")
    assert parent["childAgents"] == ["default_agent"]
    assert parent["tools"] == ["active_tool"]
    assert _ry(out / "agents/yaml_map_agent/yaml_map_agent.yml")["tools"] == {
        "active_tool": {"enabled": True}
    }
    app = _ry(out / "app.yaml")
    assert app["rootAgent"] == "custom_entry"
    speech = app["audioProcessingConfig"]["synthesizeSpeechConfigs"]
    assert speech["en"]["voice"] == "en-US-Standard-A"
    assert app["languageSettings"] == {
        "defaultLanguageCode": "en",
        "supportedLanguageCodes": ["en", "es"],
        "enableMultilingualSupport": True,
    }


def test_entry_agent_and_root_agent_alignment(ws: _WS) -> None:
    for bad, err in (
        ("nonexistent_agent", "does not match any surviving agent"),
        (_DIS_A, "cannot also be in disabled_agents"),
    ):
        _patch_ch(ws, entry_agent=bad)
        _fail(ws, err, f"out_{bad}")
    ws.w("app.json", {**_SCOPED_APP, "displayName": "Sample"})
    full = f"{_APP}/agents/custom_entry"
    _patch_ch(ws, entry_agent=full)
    out = ws.build("out_full", ch=_VOICE).out_dir
    assert _rj(out / "app.json")["rootAgent"] == full
    assert _ry(out / "deployments/voice-telephony.yaml")["entryAgent"] == full
    ws.edit_m(_POLICY, lambda d: d["channels"][_VOICE].pop("entry_agent"))
    for ref in (
        "pruned_agent_dir",
        "agents/pruned_agent_dir",
        f"{_APP}/agents/pruned_agent_dir",
    ):
        ws.w("app.json", f'{{"name":"{_APP}","rootAgent":"{ref}"}}')
        _fail(ws, r"(?i)rootAgent|entry_agent", "out_pruned_root")


def test_scoped_resource_pruning_and_openapi(ws: _WS) -> None:
    _wf(
        ws,
        {
            "app.json": _SCOPED_APP,
            _DEF_AGENT: (
                f'{{"displayName":"default_agent","childAgents":["agents/pruned_agent_dir","{_APP}/agents/pruned_agent_dir",'
                f'{{"name":"{_APP}/agents/pruned_agent_dir"}},{{"displayName":"{_DIS_A}"}},"custom_entry"],'
                f'"tools":["tools/secret_tool_dir","{_APP}/tools/secret_tool_dir",{{"name":"tools/secret_tool_dir"}},"active_tool"],'
                '"metadata":{"tools":["active_tool"],"childAgents":["custom_entry"]}}'
            ),
            "agents/yaml_agent/yaml_agent.yaml": (
                f"displayName: yaml_agent\nchildAgents:\n  - {_APP}/agents/pruned_agent_dir\n"
                "  - name: agents/pruned_agent_dir\n  - custom_entry\ntools:\n  - tools/secret_tool_dir\n  - active_tool\n"
            ),
            "tools/active_tool/open_api_tool/open_api_schema.yaml": (
                'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@ API"\n'
                f"tools:\n  - active_tool\n  - {_DIS_T}\n"
            ),
        },
    )
    out = ws.build("out", ch=_VOICE).out_dir
    ag = _rj(out / _DEF_AGENT)
    yag = _ry(out / "agents/yaml_agent/yaml_agent.yaml")
    refs = {"childAgents": ["custom_entry"], "tools": ["active_tool"]}
    for key, expected in refs.items():
        assert ag[key] == yag[key] == expected
    assert ag["metadata"] == refs
    oa = _ry(out / "tools/active_tool/open_api_tool/open_api_schema.yaml")
    assert oa["info"]["title"] == "Profile One API"
    assert oa["tools"] == ["active_tool", _DIS_T]


def test_env_json_overrides_pruning_and_unicode_dep(ws: _WS) -> None:
    (ws.core / "environment.json").unlink()
    assert _rj(ws.build("out1").out_dir / "environment.json") == {
        "api": _API_TPL,
        "overridden_key": "prod_val",
        "nested": {"replace": 2},
    }
    ws.edit_m(
        _IDENTITY, lambda d: d.__setitem__("display_name", "Nordic ÅÄÖ Bank")
    )
    ws.w(
        "environment.json",
        '{"agents":{"pruned_agent_dir":{"temp":0.1},"pruned_agent_display":{"temp":0.2},"default_agent":{"temp":0.5}}}',
    )
    ws.env_prod(
        env_vars={
            "tools": {
                _DIS_T: {"endpoint": "https://leaked.local"},
                "active_tool": {"endpoint": "https://active.local"},
            },
            "agents": {
                _DIS_A: {"reinjected": True},
                "default_agent": {"kept": True},
            },
        },
        app={"displayName": "From Env App"},
    )
    (ws.core / "app.json").unlink()
    ws.w("app.yaml", "# empty app config\n")
    out2 = ws.build("out2", ch=_VOICE).out_dir
    app = _ry(out2 / "app.yaml")
    assert (app["displayName"], app["rootAgent"]) == (
        "From Env App",
        "custom_entry",
    )
    assert app["languageSettings"]["supportedLanguageCodes"] == ["en", "es"]
    env_out = _rj(out2 / "environment.json")
    assert env_out["agents"] == {"default_agent": {"temp": 0.5, "kept": True}}
    assert list(env_out["tools"]) == ["active_tool"]
    dep_txt = (out2 / "deployments/voice-telephony.yaml").read_text("utf-8")
    assert "Nordic ÅÄÖ Bank VOICE_TELEPHONY" in dep_txt
    ws.edit_m(
        _POLICY,
        lambda d: (
            d["api_routing"].__setitem__("root_ref", "pruned_agent_dir"),
            d["channels"][_VOICE].pop("entry_agent"),
        ),
    )
    ws.w("app.yaml", 'rootAgent: "@@routing.root_ref@@"\n')
    _fail(ws, r"rootAgent.*disabled", "out_tok_dis")


_CORE_API_URL = "https://core.profile1.example.com"
_CORE_TOK = "@@routing.core_api@@"
_BAD_TOK = "@@profile.urls.nonexistent_video@@"
_OK_TOOL = {"name": "active_tool", "url": _CORE_API_URL}
_OK_MAP = {"active_tool": {"url": _CORE_API_URL}}
_ACTIVE_TOOLS = {"active_tool": {"url": _CORE_TOK}}
_ENV_TOOLS_MAP = {**_ACTIVE_TOOLS, _DIS_T: {"url": _BAD_TOK}}


@pytest.mark.parametrize(
    ("env_json", "expected_tools"),
    [
        ({"tools": _ENV_TOOLS_MAP}, _OK_MAP),
        ({"@@env.tools_key@@": _ENV_TOOLS_MAP}, _OK_MAP),
        (
            f'{{"tools":[{{"name":"active_tool","url":"{_CORE_TOK}"}},{{"displayName":"{_DIS_T}","url":"{_BAD_TOK}"}},"{_DIS_T}"]}}',
            [_OK_TOOL],
        ),
        (
            f'{{"tools":[{{"displayName":"{_BAD_TOK}","name":"{_DIS_T}"}},{{"name":"active_tool","url":"{_CORE_TOK}"}}]}}',
            [_OK_TOOL],
        ),
    ],
)
def test_env_json_disabled_entries_pruned_before_render(
    ws: _WS, env_json: str | dict[str, Any], expected_tools: Any
) -> None:
    ws.env_prod(templates={"api": _API_TPL, "tools_key": "tools"})
    ws.w("environment.json", env_json)
    out = ws.build("out", ch=_VOICE).out_dir
    assert _rj(out / "environment.json")["tools"] == expected_tools


def test_env_json_unpruned_renders_and_rejects_bad_key(ws: _WS) -> None:
    ws.env_prod(templates={"api": _API_TPL, "tools_key": "tools"})
    ws.w("environment.json", {"@@env.tools_key@@": _ACTIVE_TOOLS})
    out = ws.build("out_ok", ch=_DIGITAL).out_dir
    assert _rj(out / "environment.json")["tools"] == _OK_MAP
    ws.w("environment.json", {"@@env.missing_key@@": {"active_tool": {}}})
    _fail(ws, r"environment\.json:.*Unresolved", "out_bad", ch=_DIGITAL)


def test_tokenized_display_name_resolves_entry_agent(ws: _WS) -> None:
    _lexicon(ws, display_key="displayName")
    ws.w(
        "agents/support_agent/support_agent.json",
        {"@@profile.lexicon.display_key@@": "@@profile.display_name@@ Support"},
    )
    _patch_ch(ws, entry_agent="Profile One Support")
    out = ws.build("out1", ch=_VOICE).out_dir
    assert _rj(out / "app.json")["rootAgent"] == "Profile One Support"
    ag = _rj(out / "agents/support_agent/support_agent.json")
    assert ag["displayName"] == "Profile One Support"


def test_configless_agent_folder_cannot_be_entry_agent(ws: _WS) -> None:
    (ws.core / "agents/empty_agent").mkdir()
    _patch_ch(ws, entry_agent="empty_agent")
    _fail(ws, "does not match any surviving agent", "out_empty")


def test_exported_name_and_yaml_block_conditionals(ws: _WS) -> None:
    exp_ref = f"{_APP}/agents/exported_uuid_42"
    _wf(
        ws,
        {
            "agents/billing_dir/billing_dir.json": f'{{"displayName":"Billing","name":"{exp_ref}"}}',
            _DEF_AGENT: f'{{"displayName":"default_agent","childAgents":["{exp_ref}","custom_entry"],"tools":["@@routing.disabled_tool@@","active_tool"]}}',
            "agents/yaml_tok_agent/yaml_tok_agent.yaml": 'displayName: yaml_tok_agent\ntools:\n  - "@@routing.disabled_tool@@"\n  - active_tool\n',
            "agents/cond_agent/cond_agent.yaml": f"{_CH_V}\ndisplayName: Voice Cond Agent\n{_CH_VE}\n{_CH_DIG}\ndisplayName: Digital Cond Agent\n{_CH_DIG_E}\n",
            "agents/tok_agent/tok_agent.yaml": f'{_CH_DIG}\ndisplayName: "@@profile.display_name@@ DisabledAgent"\n{_CH_DIG_E}\n{_CH_V}\ndisplayName: VoiceAgent\n{_CH_VE}\n',
            "tools/tok_tool/tok_tool.yaml": f'{_CH_DIG}\ndisplayName: "@@profile.display_name@@ DisabledTool"\n{_CH_DIG_E}\n{_CH_V}\ndisplayName: VoiceTool\n{_CH_VE}\n',
        },
    )
    ws.edit_m(_POLICY, lambda d: d["api_routing"].update(disabled_tool=_DIS_T))
    _patch_ch(ws, entry_agent="Voice Cond Agent")
    _disable(ws, "disabled_agents", "exported_uuid_42")
    _patch_ch(
        ws,
        _DIGITAL,
        disabled_agents=["Profile One DisabledAgent"],
        disabled_tools=["Profile One DisabledTool"],
    )
    ov = ws.build("out_v", ch=_VOICE).out_dir
    assert not (ov / "agents/billing_dir").exists()
    assert _rj(ov / "app.json")["rootAgent"] == "Voice Cond Agent"
    for path, name in (
        ("agents/cond_agent/cond_agent.yaml", "Voice Cond Agent"),
        ("agents/tok_agent/tok_agent.yaml", "VoiceAgent"),
        ("tools/tok_tool/tok_tool.yaml", "VoiceTool"),
    ):
        assert _ry(ov / path) == {"displayName": name}
    def_ag = _rj(ov / _DEF_AGENT)
    assert def_ag["childAgents"] == ["custom_entry"]
    assert def_ag["tools"] == ["active_tool"]
    tok = _ry(ov / "agents/yaml_tok_agent/yaml_tok_agent.yaml")
    assert tok["tools"] == ["active_tool"]
    od = ws.build("out_d").out_dir
    assert not (od / "agents/tok_agent").exists()
    assert not (od / "tools/tok_tool").exists()


def test_disabled_resources_ignore_undefined_tokens_by_folder(
    ws: _WS,
) -> None:
    missing = '{"displayName":"@@routing.missing@@"}'
    ws.w(_SECRET_TOOL, missing)
    ws.w(_PRUNED_AGENT, missing)
    _patch_ch(
        ws,
        disabled_agents=["pruned_agent_dir"],
        disabled_tools=["secret_tool_dir"],
    )
    out = ws.build("out_ign", ch=_VOICE).out_dir
    assert not (out / "tools/secret_tool_dir").exists()
    assert not (out / "agents/pruned_agent_dir").exists()


_DUAL_AGENT = {"displayName": "SharedTitle", "display_name": "UniqueA"}
_EMPTY_SYSTEM_TOOL = {
    "display_name": "SysTool",
    "displayName": "",
    "systemTool": {"name": "shared_sys"},
}


@pytest.mark.parametrize(
    ("col", "sid", "first"),
    [
        ("tools", "a", {"displayName": "a"}),
        ("agents", "Shared Agent", {"displayName": "Shared Agent"}),
        ("agents", "SharedTitle", _DUAL_AGENT),
        ("tools", "shared_sys", _EMPTY_SYSTEM_TOOL),
    ],
)
def test_ambiguous_sibling_identifiers_fail_fast(
    ws: _WS, col: str, sid: str, first: dict[str, Any]
) -> None:
    ws.w(f"{col}/a/a.json", first)
    ws.w(f"{col}/b/b.json", {"displayName": sid})
    _fail(ws, f"Ambiguous {col} identifier '{sid}'", "out_dup")


_TS = "{@startToolEnabled_active_tool}"
_TE = "{@endToolEnabled_active_tool}"
_AS = "{@startAgentEnabled_default_agent}"
_AE = "{@endAgentEnabled_default_agent}"
_CID_ERR = r"Conditional tag|identity"
_NA_ERR = "not allowed inside resource"
_TID_ERR = r"ToolEnabled.*identity"
_AID_ERR = r"AgentEnabled.*identity"
_SIBLING_DYN_KEY = (
    f"{_TS}display{_TE}"
    "{@startAgentEnabled_custom_entry}Name{@endAgentEnabled_custom_entry}"
    f"{{@startToolEnabled_{_DIS_T}}}Suffix{{@endToolEnabled_{_DIS_T}}}"
)

_AT_YAML = "tools/active_tool/active_tool.yaml"
_DYN_REJECT_CASES = [
    ("agents/c/c.json", f'{{"displayName":"{_TS}B{_TE}"}}', _TID_ERR),
    (
        "agents/c/c.json",
        f'{{"displayName":"V","name":"{_AS}b{_AE}"}}',
        _AID_ERR,
    ),
    ("agents/c/c.yaml", f"{_TS}\ndisplayName: B\n{_TE}\n", _TID_ERR),
    ("tools/c/c.yaml", f"{_AS}\ndisplayName: B\n{_AE}\n", _AID_ERR),
    (
        "tools/i/i.yaml",
        f"  {_TS}\n  displayName: I\n  {_TE}\n  d: t\n",
        _NA_ERR,
    ),
    ("tools/b/b.yaml", f"displayName: |\n  {_TS}\n  N\n  {_TE}\n", _NA_ERR),
    (
        "tools/f/f.yaml",
        f'{{\n{_TS}\n  "displayName": "F",\n{_TE}\n  "d": "t"\n}}\n',
        _NA_ERR,
    ),
    (
        "tools/secret_tool_dir/secret_tool_dir.yaml",
        f"  {_TS}\n  displayName: {_DIS_T}\n  {_TE}\n",
        _NA_ERR,
    ),
    (
        _AT_YAML,
        f"_b: &b\n  o: 1\n  {_TS}\n  displayName: {_DIS_T}\n  {_TE}\n<<: *b\nd: Ok\n",
        _CID_ERR,
    ),
    (
        _AT_YAML,
        f"_b: &b\n  displayName: {_DIS_T}\n{_TS}\n<<: *b\n{_TE}\nd: Ok\n",
        _CID_ERR,
    ),
    (_AT_YAML, f"{_TS}\n? displayName\n: {_DIS_T}\n{_TE}\nd: Ok\n", _CID_ERR),
    (
        "tools/s/s.yaml",
        f"{_TS}\n_b: &b\n  displayName: {_DIS_T}\n{_TE}\n{_TS}\n<<: *b\n{_TE}\nd: Ok\n",
        _CID_ERR,
    ),
    ("tools/n/n.yaml", f"displayName: N\n{_TS}\nname: null\n{_TE}\n", _CID_ERR),
    (
        "tools/t/t.yaml",
        f'displayName: B\n{_TS}\n"@@profile.lexicon.display_key@@": "A"\n{_TE}\n',
        _CID_ERR,
    ),
    ("tools/k/k.json", json.dumps({_SIBLING_DYN_KEY: "C"}), _CID_ERR),
    ("tools/k/k.yaml", f'"{_SIBLING_DYN_KEY}": "C"\n', _CID_ERR),
    (
        "tools/sneaky/sneaky.json",
        f'{{"displayName":"sneaky","openApiTool":{{"{{@startToolEnabled_{_DIS_T}}}name{{@endToolEnabled_{_DIS_T}}}":"dyn_name"}}}}',
        _CID_ERR,
    ),
    (
        "agents/custom_entry/custom_entry.json",
        f'{{"displayName":"custom_entry","description{_TS}Extra{_TE}":"ok"}}',
        _TID_ERR,
    ),
]


@pytest.mark.parametrize(("rel_path", "content", "match"), _DYN_REJECT_CASES)
def test_dynamic_identity_conditionals_rejected(
    ws: _WS, rel_path: str, content: str, match: str
) -> None:
    _lexicon(ws, display_key="displayName")
    json_cp = (ws.core / rel_path).with_suffix(".json")
    if rel_path.endswith(".yaml") and json_cp.exists():
        json_cp.unlink()
    ws.w(rel_path, content)
    _fail(ws, match, "out")


def test_dynamic_sibling_key_rejected_partial_truth(ws: _WS) -> None:
    key = f"{_TS}displayName{_TE}{{@startToolEnabled_{_DIS_T}}}Suffix{{@endToolEnabled_{_DIS_T}}}"
    ws.w("tools/sneaky/sneaky.json", {key: "Mutated"})
    _fail(ws, _CID_ERR, "out", ch=_DIGITAL)


def test_static_cond_identity_and_json_dynamic_conds(ws: _WS) -> None:
    _disable(ws, "disabled_agents", "static_voice_disabled")
    _wf(
        ws,
        {
            "agents/static_cond_agent/static_cond_agent.yaml": f'displayName: "{_CH_V}static_voice_disabled{_CH_VE}{_CH_DIG}Digital Static{_CH_DIG_E}"\n',
            _DEF_AGENT: f'{{"displayName":"default_agent","description":"Base{{@startToolEnabled_secret_tool_dir}} DIR_LEAK{{@endToolEnabled_secret_tool_dir}}{{@startToolEnabled_{_DIS_T}}} DISP_LEAK{{@endToolEnabled_{_DIS_T}}}{_TS} ACTIVE_OK{_TE}","childAgents":["{_DIS_A}"],"tools":["{_DIS_T}","active_tool"]}}',
            _DEF_INSTR: f"{{@startAgentEnabled_pruned_agent_dir}}AG_DIR_LEAK{{@endAgentEnabled_pruned_agent_dir}}\n{{@startAgentEnabled_{_DIS_A}}}AG_DISP_LEAK{{@endAgentEnabled_{_DIS_A}}}\n{{@startToolEnabled_secret_tool_dir}}TL_DIR_LEAK{{@endToolEnabled_secret_tool_dir}}\n{_TS}KEEP_ACTIVE{_TE}\n",
        },
    )
    od = ws.build("out_d").out_dir
    assert _ry(od / "agents/static_cond_agent/static_cond_agent.yaml") == {
        "displayName": "Digital Static"
    }
    ov = ws.build("out_v", ch=_VOICE).out_dir
    assert not (ov / "agents/static_cond_agent").exists()
    assert _rj(ov / _DEF_AGENT)["description"] == "Base ACTIVE_OK"
    instr = (ov / _DEF_INSTR).read_text("utf-8")
    assert "LEAK" not in instr
    assert "KEEP_ACTIVE" in instr


def test_yaml_dynamic_conditionals_outside_identity(ws: _WS) -> None:
    _wf(
        ws,
        {
            "agents/yaml_desc_agent/yaml_desc_agent.yaml": f'displayName: YamlDescAgent\ndescription: "Base{_TS} INLINE_ACTIVE{_TE}{{@startToolEnabled_secret_tool_dir}} INLINE_LEAK{{@endToolEnabled_secret_tool_dir}}"\n{_TS}\nactiveBlock: kept\n{_TE}\n{{@startToolEnabled_{_DIS_T}}}\ndisabledBlock: leaked\n{{@endToolEnabled_{_DIS_T}}}\n',
            "tools/yaml_desc_tool/yaml_desc_tool.yaml": f'displayName: YamlDescTool\ndescription: "Tool{{@startAgentEnabled_custom_entry}} AGENT_ACTIVE{{@endAgentEnabled_custom_entry}}{{@startAgentEnabled_{_DIS_A}}} AGENT_LEAK{{@endAgentEnabled_{_DIS_A}}}"\n{{@startAgentEnabled_custom_entry}}\nagentActiveBlock: kept\n{{@endAgentEnabled_custom_entry}}\n{{@startAgentEnabled_pruned_agent_dir}}\nagentDisabledBlock: leaked\n{{@endAgentEnabled_pruned_agent_dir}}\n',
            "tools/mix/mix.yaml": f"displayName: extra\n{_FLOW_VALUE}description: sample\nkey: {_CH_V}a # b{_CH_VE}\n",
            "tools/indented_ok/indented_ok.yaml": f"  displayName: Indented Ok Tool\n  {_TS}\n  description: Uses active tool\n  parameters:\n    properties:\n      name: string\n  {_TE}\n",
            "tools/block_flow/block_flow.yaml": f"displayName: Block Flow Tool\n{_TS}\nparameters: {{properties: {{name: {{type: STRING}}}}}}\n{_TE}\n",
            "tools/root_flow/root_flow.yaml": f'{{\n  "displayName": "Root Flow Tool",\n{_TS}\n  "parameters": {{"properties": {{"name": {{"type": "STRING"}}}}}},\n{_TE}\n  "description": "Ok"\n}}\n',
            "tools/nested_param/nested_param.yaml": f"displayName: Nested Param Tool\nparameters:\n  {_TS}\n  name: active_param\n  {_TE}\n  {{@startToolEnabled_{_DIS_T}}}\n  name: secret_param\n  {{@endToolEnabled_{_DIS_T}}}\n",
        },
    )
    ov = ws.build("out_v", ch=_VOICE).out_dir
    assert _ry(ov / "agents/yaml_desc_agent/yaml_desc_agent.yaml") == {
        "displayName": "YamlDescAgent",
        "description": "Base INLINE_ACTIVE",
        "activeBlock": "kept",
    }
    assert _ry(ov / "tools/yaml_desc_tool/yaml_desc_tool.yaml") == {
        "displayName": "YamlDescTool",
        "description": "Tool AGENT_ACTIVE",
        "agentActiveBlock": "kept",
    }
    mix = _ry(ov / _MIX)
    assert mix["pythonFunction"] == {"name": "extra"}
    assert mix["key"] == "a"
    str_p = {"properties": {"name": {"type": "STRING"}}}
    assert _ry(ov / "tools/indented_ok/indented_ok.yaml")["parameters"] == {
        "properties": {"name": "string"}
    }
    assert _ry(ov / "tools/block_flow/block_flow.yaml")["parameters"] == str_p
    assert _ry(ov / "tools/root_flow/root_flow.yaml")["parameters"] == str_p
    assert _ry(ov / "tools/nested_param/nested_param.yaml")["parameters"] == {
        "name": "active_param"
    }


def test_tool_subcontainers_and_system_tool_non_collision(
    ws: _WS,
) -> None:
    _wf(
        ws,
        {
            "tools/oa_standalone/oa_standalone.json": '{"openApiTool":{"name":"oa_only_disabled"}}',
            "tools/ds_standalone/ds_standalone.json": '{"dataStoreTool":{"name":"ds_only_disabled"}}',
            "tools/ds_with_display/ds_with_display.json": '{"displayName":"unrelated_display","dataStoreTool":{"name":"ds_sub_disabled"}}',
            "tools/oa_tokenized/oa_tokenized.yaml": 'openApiTool:\n  name: "{@startChannel_VOICE_TELEPHONY}@@profile.profile_id@@_oa_dyn{@endChannel_VOICE_TELEPHONY}"\n',
            "tools/plain_end/plain_end.json": '{"systemTool":{"name":"end_session"}}',
            "tools/sys_wrapped/sys_wrapped.json": '{"displayName":"keep_wrapped_end","systemTool":{"name":"end_session"}}',
        },
    )
    dis = (
        "oa_only_disabled",
        "ds_only_disabled",
        "ds_sub_disabled",
        "profile_1_oa_dyn",
        "end_session",
    )
    _disable(ws, "disabled_tools", *dis)
    out = ws.build("out_subcontainers", ch=_VOICE).out_dir
    for name in (
        "oa_standalone",
        "ds_standalone",
        "ds_with_display",
        "oa_tokenized",
        "plain_end",
    ):
        assert not (out / "tools" / name).exists()
    assert (out / "tools/sys_wrapped/sys_wrapped.json").is_file()


def test_snake_case_refs_and_scoped_conditionals_mentions(
    ws: _WS,
) -> None:
    _disable(ws, "disabled_agents", "snake_pruned_display")
    _lexicon(
        ws,
        disabled_tool_ref="tools/secret_tool_dir",
        disabled_agent_ref="agents/pruned_agent_dir",
    )
    _wf(
        ws,
        {
            "agents/snake_pruned/snake_pruned.json": '{"display_name":"snake_pruned_display"}',
            "agents/snake_agent/snake_agent.json": (
                f'{{"display_name":"snake_agent_display","child_agents":["{_DIS_A}","snake_pruned_display","custom_entry"],'
                f'"transferRules":[{{"childAgent":"{_DIS_A}","condition":"a"}},{{"childAgent":"custom_entry","condition":"b"}}],'
                '"transfer_rules":[{"child_agent":"agents/pruned_agent_dir","condition":"c"},{"child_agent":"custom_entry","condition":"d"}]}'
            ),
            "agents/snake_agent/instruction.txt": (
                "{@startAgentEnabled_agents/pruned_agent_dir}HIDE_A{@endAgentEnabled_agents/pruned_agent_dir}\n"
                "{@startAgentEnabled_agents/default_agent}KEEP_A{@endAgentEnabled_agents/default_agent}\n"
                "{@startToolEnabled_tools/secret_tool_dir}HIDE_T{@endToolEnabled_tools/secret_tool_dir}\n"
                "{@startToolEnabled_tools/active_tool}KEEP_T{@endToolEnabled_tools/active_tool}\n"
                "Mention {@AGENT: @@profile.lexicon.disabled_agent_ref@@} and "
                "{@TOOL: @@profile.lexicon.disabled_tool_ref@@}.\n"
            ),
        },
    )
    rep = ws.build("out_snake", ch=_VOICE)
    agent = rep.out_dir / "agents/snake_agent"
    cfg = _rj(agent / "snake_agent.json")
    assert cfg["child_agents"] == ["custom_entry"]
    assert (cfg["transferRules"], cfg["transfer_rules"]) == (
        [{"childAgent": "custom_entry", "condition": "b"}],
        [{"child_agent": "custom_entry", "condition": "d"}],
    )
    assert not (rep.out_dir / "agents/snake_pruned").exists()
    inst = (agent / "instruction.txt").read_text("utf-8")
    assert all(s not in inst for s in ("HIDE_A", "HIDE_T"))
    assert all(s in inst for s in ("KEEP_A", "KEEP_T"))
    joined = "\n".join(rep.warnings)
    assert "mentions pruned agent agents/pruned_agent_dir" in joined
    assert "mentions pruned tool tools/secret_tool_dir" in joined


def test_root_manifests_ignored_nested_kept(ws: _WS) -> None:
    ws.w("manifests/should_not_copy.txt", "root manifests ignored\n")
    ws.w("tools/manifests/manifests.json", '{"displayName":"manifests_tool"}')
    out = ws.build("out_manifests", ch=_VOICE).out_dir
    assert not (out / "manifests").exists()
    assert (out / "tools/manifests/manifests.json").is_file()


def test_yaml_inline_static_allowed_dynamic_or_dup_rejected(
    tmp_path: Path,
) -> None:
    ws, rel = _ws(tmp_path), "tools/static_inline/static_inline.yaml"
    ws.w(
        rel,
        f'displayName: "{_CH_DIG}static_ch{_CH_DIG_E}'
        '{@startProfile_profile_1}_ok{@endProfile_profile_1}"\n',
    )
    out = ws.build("out_static_inline", ch=_DIGITAL).out_dir
    assert _ry(out / rel)["displayName"] == "static_ch_ok"
    for case_name, yaml_body in (
        ("inline_agent", f'displayName: "{_AS}bad{_AE}"\n'),
        ("inline_tool", f'displayName: "{_TS}bad{_TE}"\n'),
        ("dup_dn", "displayName: first\n@@profile.lexicon.dn_key@@: second\n"),
    ):
        cws = _ws(tmp_path / case_name)
        _lexicon(cws, dn_key="display_name")
        cws.w("tools/bad_tool/bad_tool.yaml", yaml_body)
        _fail(cws, ".", "out_bad", ch=_DIGITAL)


def test_yaml_dynamic_conditional_nameless_tool_container(ws: _WS) -> None:
    rel = "tools/cond_tool/cond_tool.yaml"
    ws.w(
        rel,
        f"displayName: Cond Tool\n{_AS}\nopenApiTool:\n  url: https://example.com\n{_AE}\n",
    )
    rendered = _ry(ws.build("out_cond_tool", ch=_DIGITAL).out_dir / rel)
    assert rendered["displayName"] == "Cond Tool"
    assert rendered["openApiTool"]["url"] == "https://example.com"


def test_flat_tool_pruning_and_flat_collisions(ws: _WS) -> None:
    _wf(
        ws,
        {
            "tools/disabled_flat.yaml": "displayName: Disabled Flat Tool\nopenApiTool:\n  url: https://example.com\n",
            "tools/kept_flat.yml": 'displayName: "@@profile.display_name@@ Flat"\nopenApiTool:\n  url: https://example.com\n',
            _DEF_AGENT: '{"displayName":"default_agent","tools":["active_tool","disabled_flat","kept_flat"]}',
        },
    )
    _disable(ws, "disabled_tools", "Disabled Flat Tool", ch=_DIGITAL)
    out = ws.build("out_flat_prune", ch=_DIGITAL).out_dir
    assert not (out / "tools/disabled_flat.yaml").exists()
    assert (out / "tools/kept_flat.yml").is_file()
    assert _ry(out / "tools/kept_flat.yml")["displayName"] == "Profile One Flat"
    tools = _rj(out / _DEF_AGENT)["tools"]
    assert "disabled_flat" not in tools
    assert "kept_flat" in tools
    ws.w("tools/kept_flat.json", '{"displayName":"Duplicate Flat"}')
    _fail(ws, "Ambiguous tools identifier", "out_flat_collision", ch=_DIGITAL)


@pytest.mark.parametrize(
    "body",
    [
        '{"displayName":"Dual Disabled","display_name":"Dual Alias"}',
        '{"display_name":"Dual Disabled","displayName":"Dual Alias"}',
    ],
    ids=["displayName", "display_name"],
)
def test_dual_display_name_prune_disabled(ws: _WS, body: str) -> None:
    ws.w("agents/dual_agent/dual_agent.json", body)
    _patch_ch(ws, _DIGITAL, disabled_agents=["Dual Disabled"])
    out = ws.build("out_dual_disabled", ch=_DIGITAL).out_dir
    assert not (out / "agents/dual_agent").exists()
    assert (out / _DEF_DIR).is_dir()


def test_empty_display_name_prunes_by_system_name(ws: _WS) -> None:
    ws.w(_SECRET_TOOL, {"displayName": "other_secret"})
    system = {**_EMPTY_SYSTEM_TOOL, "systemTool": {"name": _DIS_T}}
    ws.w("tools/sys_tool/sys_tool.json", system)
    out = ws.build("out_dual_disabled", ch=_VOICE).out_dir
    assert not (out / "tools/sys_tool").exists()
    assert (out / "tools/active_tool").is_dir()


def test_tokenized_dup_identity_key_prunes_first_and_sys_fallback(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path / "first")
    _lexicon(ws, id_key="name", first_name="first_name")
    ws.w(
        "tools/dup_key_tool/dup_key_tool.json",
        '{"name":"@@profile.lexicon.first_name@@","@@profile.lexicon.id_key@@":"second_name"}',
    )
    _disable(ws, "disabled_tools", "first_name")
    out = ws.build("out_dup_key", ch=_VOICE).out_dir
    assert not (out / "tools/dup_key_tool").exists()

    ws2 = _ws(tmp_path / "sys")
    _lexicon(ws2, id_key="displayName")
    _wf(
        ws2,
        {
            "tools/dup_key_tool/dup_key_tool.json": '{"displayName":"X","display_name":"","@@profile.lexicon.id_key@@":"Y","systemTool":{"name":"sys_disabled"}}',
            "tools/plain_sys/plain_sys.json": '{"systemTool":{"name":"sys_disabled"}}',
        },
    )
    _disable(ws2, "disabled_tools", "sys_disabled")
    _fail(ws2, "Duplicate key 'displayName'", "out_dup_key")


def test_flat_openapi_schema_not_pruned_as_tool(ws: _WS) -> None:
    _wf(
        ws,
        {
            "tools/api.yaml": "openapi: 3.0.0\ninfo:\n  title: Shared\n",
            "tools/search/search.json": '{"displayName":"search","openApiTool":{"url":"https://search.example.com","openApiSchema":"tools/api.yaml"}}',
            "tools/api_tool/api_tool.json": '{"displayName":"api"}',
        },
    )
    out = ws.build("out_flat_schema", ch=_DIGITAL).out_dir
    assert (out / "tools/api.yaml").is_file()
    assert (out / "tools/api_tool/api_tool.json").is_file()


def test_unpruned_channel_skips_collisions_validates_root(
    ws: _WS,
) -> None:
    for name in ("dup_a", "dup_b"):
        ws.w(f"agents/{name}/{name}.json", {"displayName": "Shared Agent"})
        ws.w(f"tools/t_{name}/t_{name}.json", {"displayName": "Shared Tool"})
    ws.w("agents/flat_root.yaml", "displayName: Flat Root\n")
    for ref in (
        f"{_APP}/agents/default_agent",
        "agents/default_agent",
        "agents/flat_root",
    ):
        ws.w("app.json", {**_SCOPED_APP, "rootAgent": ref})
        out = ws.build("out_unpruned", ch=_DIGITAL).out_dir
        assert _rj(out / "app.json")["rootAgent"] == ref
    ws.w(
        "app.json",
        '{"displayName":"App","rootAgent":"projects/other/locations/us/apps/a/agents/ext_root"}',
    )
    _fail(ws, "does not match any staged agent", "out_missing", ch=_DIGITAL)
    ws.w("app.json", '{"displayName":"App","rootAgent":"default_agent"}')
    ws.w(
        "agents/dyn_bad/dyn_bad.json", f'{{"displayName":"{_TS}Illegal{_TE}"}}'
    )
    _fail(ws, _TID_ERR, "out_unpruned_dyn", ch=_DIGITAL)


_TS_HINT = r"only matches entries under 'tools/' \(not 'toolsets/'\)"


@pytest.mark.parametrize(
    ("kind", "disabled"), [("agent", _DIS_A), ("tool", _DIS_T)]
)
@pytest.mark.parametrize("missing_dir", [False, True])
def test_unmatched_disabled_resources_fail_closed(
    ws: _WS, kind: str, disabled: str, missing_dir: bool
) -> None:
    collection = f"{kind}s"
    key = f"disabled_{collection}"
    if missing_dir:
        shutil.rmtree(ws.core / collection)
        unmatched = f"missing_{kind}"
        entries = [unmatched]
    else:
        unmatched = f"typo_{kind}"
        entries = [disabled, unmatched]
    _patch_ch(ws, **{key: entries})
    _fail(ws, rf"{key}.*unmatched.*{collection}/.*{unmatched}", "out_unmatched")


@pytest.mark.parametrize("name", ["billing_toolset", "Billing Toolset Display"])
def test_disabled_tool_matching_only_toolset_fails(ws: _WS, name: str) -> None:
    ws.w(
        "toolsets/billing_toolset/billing_toolset.json",
        '{"displayName":"Billing Toolset Display"}',
    )
    _patch_ch(ws, disabled_tools=[name])
    _fail(ws, rf"disabled_tools.*{name}.*{_TS_HINT}", "out_unmatched")


def test_manifest_pruned_ids_and_toolset_operation_ids(ws: _WS) -> None:
    toolsets = [
        {"toolset": "billing_ts", "toolIds": [_DIS_T]},
        {"toolset": "orders_ts", "tool_ids": [_DIS_T, "list"]},
    ]
    ws.w(
        "tools/flat_disabled.yaml",
        "displayName: Flat Disabled Display\nopenApiTool:\n  url: https://ex\n",
    )
    ws.w(_DEF_AGENT, {"displayName": "default_agent", "toolsets": toolsets})
    _disable(ws, "disabled_tools", "Flat Disabled Display")
    out = ws.build("out_canon", ch=_VOICE).out_dir
    assert not (out / "agents/pruned_agent_dir").exists()
    assert not (out / "tools/flat_disabled.yaml").exists()
    assert not (out / "tools/secret_tool_dir").exists()
    assert _rj(out / _DEF_AGENT)["toolsets"] == toolsets


_DANGLING_REF_CASES: list[tuple[str, str, str]] = [
    (
        "evaluations/eval_tool.json",
        '{"displayName":"eval_tool","golden":{"turns":[{"steps":[{"toolCall":{"tool":"secret_tool_disabled"}}]}]}}',
        r"evaluations/eval_tool\.json.*toolCall\.tool.*secret_tool_disabled",
    ),
    (
        "evaluations/eval_transfer.yaml",
        "displayName: eval_transfer\ngolden:\n  turns:\n    - steps:\n"
        "        - agent_transfer:\n            target_agent: pruned_agent_display\n",
        r"evaluations/eval_transfer\.yaml.*target_agent.*pruned_agent_display",
    ),
    (
        "examples/ex_entry.json",
        '{"displayName":"ex_entry","entryAgent":"pruned_agent_display"}',
        r"examples/ex_entry\.json.*entryAgent.*pruned_agent_display",
    ),
    (
        "examples/ex_entry.yaml",
        "displayName: ex_entry\nentry_agent: agents/pruned_agent_dir\n",
        r"examples/ex_entry\.yaml.*entry_agent.*agents/pruned_agent_dir",
    ),
    (
        "tools/delegate/delegate.json",
        '{"displayName":"delegate","agentTool":{"rootAgent":"agents/pruned_agent_dir"}}',
        r"tools/delegate/delegate\.json.*agentTool\.rootAgent.*agents/pruned_agent_dir",
    ),
    (
        "tools/delegate_y/delegate_y.yaml",
        "displayName: delegate_y\nagent_tool:\n  root_agent: pruned_agent_dir\n",
        r"tools/delegate_y/delegate_y\.yaml.*agent_tool\.root_agent.*pruned_agent_dir",
    ),
    (
        "evaluations/eval_qualified.yaml",
        f"displayName: eval_qualified\ncustomRef: {_APP}/tools/secret_tool_dir\n",
        r"evaluations/eval_qualified\.yaml.*customRef.*secret_tool_dir",
    ),
]


@pytest.mark.parametrize(("rel_path", "body", "match"), _DANGLING_REF_CASES)
def test_dangling_pruned_refs_fail_closed(
    ws: _WS, rel_path: str, body: str, match: str
) -> None:
    _wf(ws, {"app.json": _SCOPED_APP, rel_path: body})
    _fail(ws, match, "out_dangling")


def test_clean_yaml_verbatim_and_inline_mention_warnings(
    ws: _WS,
) -> None:
    clean_eval = "# Keep comments untouched\ndisplayName: clean_eval\ntoolCall:\n  tool: active_tool\n"
    _wf(
        ws,
        {
            "evaluations/clean_eval.yaml": clean_eval,
            _DEF_AGENT: '{"displayName":"default_agent","instruction":"Delegate to {@AGENT: pruned_agent_display}."}',
            "agents/yaml_note/yaml_note.yaml": 'displayName: yaml_note\ninstruction: "Avoid {@TOOL: secret_tool_disabled}."\n',
        },
    )
    rep = ws.build("out_inline_warn", ch=_VOICE)
    ev = rep.out_dir / "evaluations/clean_eval.yaml"
    assert ev.read_text("utf-8") == clean_eval
    joined = "\n".join(rep.warnings)
    assert f"{_DEF_AGENT} mentions pruned agent {_DIS_A}" in joined
    assert (
        f"agents/yaml_note/yaml_note.yaml mentions pruned tool {_DIS_T}"
        in joined
    )


def test_cross_app_resource_refs_not_over_pruned(ws: _WS) -> None:
    other = f"{_APPS}/other_app"
    other_tool = f"{other}/tools/secret_tool_dir"
    other_agent = f"{other}/agents/pruned_agent_dir"
    same_tool = f"{_APP}/tools/secret_tool_dir"
    _wf(
        ws,
        {
            "app.json": _SCOPED_APP,
            _DEF_AGENT: f'{{"displayName":"default_agent","childAgents":["{other_agent}","custom_entry"],"tools":["{other_tool}","{same_tool}","active_tool"]}}',
            _DEF_INSTR: f"Cross-app ref {{@TOOL: {other_tool}}} and {{@AGENT: {other_agent}}}.\n",
            "tools/ext_delegate/ext_delegate.json": f'{{"displayName":"ext_delegate","agentTool":{{"rootAgent":"{other_agent}"}}}}',
        },
    )
    rep = ws.build("out_cross_app", ch=_VOICE)
    assert not rep.warnings
    ag = _rj(rep.out_dir / _DEF_AGENT)
    assert ag["childAgents"] == [other_agent, "custom_entry"]
    assert ag["tools"] == [other_tool, "active_tool"]


@pytest.mark.parametrize(
    ("rel_path", "body"),
    [
        (
            _DEF_AGENT,
            '{"displayName":"default_agent","tools":["projects/p/locations/l/apps/myapp/tools/secret_tool_dir"]}',
        ),
        (
            "tools/ext_delegate/ext_delegate.json",
            '{"displayName":"ext_delegate","agentTool":{"rootAgent":"projects/p/locations/l/apps/myapp/agents/pruned_agent_dir"}}',
        ),
        (
            "evaluations/eval_q.yaml",
            "customRef: projects/p/locations/l/apps/myapp/tools/secret_tool_dir\n",
        ),
    ],
)
def test_full_resource_ref_without_app_name_fails_closed(
    ws: _WS, rel_path: str, body: str
) -> None:
    ws.w(rel_path, body)
    _fail(ws, r"app config has no 'name'", "out_no_app_name")


def test_url_with_disabled_segment_not_flagged(ws: _WS) -> None:
    url = "https://api.example.com/tools/secret_tool_dir"
    ws.w("evaluations/e.json", f'{{"url":"{url}"}}')
    ws.w("evaluations/e.yaml", f"url: {url}\n")
    _lexicon(ws, tool_ref="tools/secret_tool_dir")
    out = ws.build("out_url", ch=_VOICE).out_dir
    assert _rj(out / "evaluations/e.json")["url"] == url
    assert _ry(out / "evaluations/e.yaml")["url"] == url
    decls = _rj(out / "app.json")["variableDeclarations"]
    prof = next(d for d in decls if d["name"] == "profile")
    assert prof["schema"]["default"]["lexicon"]["tool_ref"] == (
        "tools/secret_tool_dir"
    )


def test_conditional_branches_render_across_file_types(ws: _WS) -> None:
    p = _DEF_DIR
    modality_text = (
        "{@startModality_AUDIO}\nSpoken line.\n{@endModality_AUDIO}\n"
    )
    _wf(
        ws,
        {
            "environment.json": f'{{"some_key":"{_CH_DIG}digital_env{_CH_DIG_E}"}}',
            f"{p}/modality_only.txt": modality_text,
            f"{p}/all_removed.txt": f"Always.\n{_CH_V}\n{{@startProfile_profile_1}}\nNested inside false.\n{{@endProfile_profile_1}}\n{_CH_VE}\n",
            f"{p}/kept_branch.txt": f"{_CH_DIG}\nDigital line.\n{_CH_DIG_E}\n",
            f"{p}/removed_cond.json": f'{{"note":"{_CH_V}@@profile.display_name@@{_CH_VE}"}}',
            f"{p}/kept_cond.json": f'{{"note":"{_CH_DIG}@@profile.display_name@@{_CH_DIG_E}"}}',
            f"{p}/removed_cond.yaml": f"base: ok\n{_CH_V}\nvoiceOnly: true\n{_CH_VE}\n",
            f"{p}/kept_cond.yaml": f"base: ok\nvalue: {_CH_DIG}yes{_CH_DIG_E}\ntool: {_TS}active{_TE}\n{_CH_DIG}\ndigitalOnly: true\n{_CH_DIG_E}\n",
        },
    )
    out = ws.build("out_prov", ch=_DIGITAL).out_dir
    assert _rj(out / "environment.json")["some_key"] == "digital_env"
    assert (out / f"{p}/modality_only.txt").read_text("utf-8") == modality_text
    assert (out / f"{p}/all_removed.txt").read_text("utf-8") == "Always.\n"
    assert (out / f"{p}/kept_branch.txt").read_text(
        "utf-8"
    ) == "Digital line.\n"
    assert _rj(out / f"{p}/removed_cond.json") == {"note": ""}
    assert _rj(out / f"{p}/kept_cond.json") == {"note": "Profile One"}
    assert _ry(out / f"{p}/removed_cond.yaml") == {"base": "ok"}
    assert _ry(out / f"{p}/kept_cond.yaml") == {
        "base": "ok",
        "digitalOnly": True,
        "value": "yes",
        "tool": "active",
    }


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (f"{_DEF_DIR}/data.csv", f"col\n{_CH_DIG}val{_CH_DIG_E}\n"),
        (f"{_DEF_DIR}/raw_cond", f"{_CH_DIG}\nval\n{_CH_DIG_E}\n"),
        (f"{_DEF_DIR}/raw_prefixed", f"header\n{_CH_DIG}\nval\n{_CH_DIG_E}\n"),
    ],
)
def test_unrendered_files_reject_non_modality_conditionals(
    ws: _WS, rel_path: str, content: str
) -> None:
    ws.w(rel_path, content)
    err = r"Unrendered conditional tag\(s\) in unrendered file"
    _fail(ws, err, "out_unrendered_cond", ch=_DIGITAL)


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (f"{_DEF_DIR}/modality.csv", f"col\n{_MOD_BLK}"),
        (f"{_DEF_DIR}/raw_modality", _MOD_BLK),
        (_COMMENT_YAML, f"# {_CH_V}\ndisplayName: n\n"),
        (_COMMENT_YAML, f"# keep\ndisplayName: n  # {_CH_V}hello{_CH_VE}\n"),
        (
            "tools/active_tool/python_function/python_code.py",
            f'TAG = "{_CH_DIG}verbatim{_CH_DIG_E}"\n',
        ),
        (
            f"{_DEF_DIR}/mod_verbatim.json",
            '{"instruction":"{@startModality_AUDIO}\\nval\\n{@endModality_AUDIO}\\n"}',
        ),
        (
            f"{_DEF_DIR}/mod_verbatim.yaml",
            "instruction: |\n  {@startModality_AUDIO}\n  val\n  {@endModality_AUDIO}\n",
        ),
    ],
)
def test_unrendered_and_verbatim_files_preserve_bytes(
    ws: _WS, rel_path: str, content: str
) -> None:
    ws.w(rel_path, content)
    out = ws.build("out_unrendered_ok", ch=_DIGITAL).out_dir
    assert (out / rel_path).read_bytes() == content.encode()


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (_DEF_INSTR, "{@startChannel_}leaked{@endChannel_}\n"),
        (_DEF_INSTR, "{@startChannel_DIGITAL_APP\nleaked\n"),
        (
            _DEF_INSTR,
            "{@startChannel DIGITAL_APP}leaked{@endChannel DIGITAL_APP}\n",
        ),
        (_DEF_INSTR, "{@start_DIGITAL_APP}leaked{@end_DIGITAL_APP}\n"),
        (_DEF_INSTR, "{@startModality_}\nleaked\n{@endModality_}\n"),
        (_DEF_INSTR, "{@startModality_AUDIO\nleaked\n"),
        (f"{_DEF_DIR}/data.csv", "col\n{@startChannel_}x{@endChannel_}\n"),
        (
            "tools/active_tool/open_api_tool/schema",
            'openapi: "3.0.3"\ninfo:\n  title: "{@startChannel_}x{@endChannel_}"\n',
        ),
    ],
)
def test_malformed_conditional_tags_fail_closed(
    ws: _WS, rel_path: str, content: str
) -> None:
    ws.w(rel_path, content)
    _fail(ws, ".", "out_malformed_cond", ch=_DIGITAL)


@pytest.mark.parametrize("ch", [_DIGITAL, _VOICE])
def test_lowercase_at_start_or_end_prose_ships_verbatim(
    ws: _WS, ch: str
) -> None:
    prose = (
        "Call {@endpoint}, {@endpoint_url}, {@starter}, and {@startup_guide}.\n"
    )
    for name in ("instruction.txt", "data.csv"):
        ws.w(f"{_DEF_DIR}/{name}", prose)
    out = ws.build("out_prose", ch=ch).out_dir
    for name in ("instruction.txt", "data.csv"):
        assert (out / _DEF_DIR / name).read_text("utf-8") == prose


def test_flat_openapi_schema_with_conditionals_not_tool(tmp_path: Path) -> None:
    schema_body = (
        'openapi: "3.0.3"\ninfo:\n  title: Shared\n'
        f"{_CH_V}\nservers:\n  - url: https://voice.example.com\n{_CH_VE}\n"
    )
    ws = _ws(tmp_path / "keep")
    ws.w("tools/api.yaml", schema_body)
    ws.w("tools/api_tool/api_tool.json", '{"displayName":"api"}')
    out = ws.build("out_ok", ch=_VOICE).out_dir
    assert (out / "tools/api.yaml").is_file()
    assert (out / "tools/api_tool/api_tool.json").is_file()
    ws2 = _ws(tmp_path / "unmatched")
    ws2.w("tools/api.yaml", schema_body)
    _disable(ws2, "disabled_tools", "api")
    _fail(ws2, r"disabled_tools.*unmatched", "out_unmatched")


def test_mcp_overrides_kept_and_widget_source_tool_fails(
    ws: _WS,
) -> None:
    overrides = [{"tool": _DIS_T, "descriptionOverride": "MCP override"}]
    ws.w(
        "toolsets/mcp_server/mcp_server.json",
        f'{{"displayName":"mcp_server","mcpToolset":{{"serverAddress":"https://mcp.example.com/mcp/","toolOverrides":{json.dumps(overrides)}}}}}',
    )
    out = ws.build("out_mcp", ch=_VOICE).out_dir
    ts = _rj(out / "toolsets/mcp_server/mcp_server.json")
    assert ts["mcpToolset"]["toolOverrides"] == overrides
    ws.w(
        "tools/card_widget/card_widget.json",
        f'{{"displayName":"card_widget","widgetTool":{{"name":"card_widget","dataMapping":{{"sourceToolName":"{_DIS_T}"}}}}}}',
    )
    _fail(ws, rf"sourceToolName.*{_DIS_T}", "out_widget")


def test_tokenized_keys_system_tool_and_containers(ws: _WS) -> None:
    _lexicon(ws, dn_key="displayName", name_key="name", oa_key="openApiTool")
    _wf(
        ws,
        {
            "tools/wrapped_end/wrapped_end.json": '{"@@profile.lexicon.dn_key@@":"Wrapped End Tool","systemTool":{"name":"end_session"}}',
            "tools/plain_end/plain_end.json": '{"systemTool":{"name":"end_session"}}',
            "tools/tok_sub/tok_sub.json": '{"openApiTool":{"@@profile.lexicon.name_key@@":"tok_sub_disabled"}}',
            "tools/tok_container/tok_container.json": '{"@@profile.lexicon.oa_key@@":{"name":"tok_container_disabled"}}',
        },
    )
    _disable(
        ws,
        "disabled_tools",
        "end_session",
        "tok_sub_disabled",
        "tok_container_disabled",
    )
    out = ws.build("out_sys_tok", ch=_VOICE).out_dir
    assert (out / "tools/wrapped_end/wrapped_end.json").is_file()
    for name in ("plain_end", "tok_sub", "tok_container"):
        assert not (out / "tools" / name).exists()


def test_uppercase_extensions_pruning_and_identity_guards(
    ws: _WS,
) -> None:
    ws.w("tools/upper_dis/upper_dis.JSON", '{"displayName":"Upper Disabled"}')
    _disable(ws, "disabled_tools", "Upper Disabled")
    out = ws.build("out_upper_prune", ch=_VOICE).out_dir
    assert not (out / "tools/upper_dis").exists()
    ws.w(
        "tools/upper_tool/upper_tool.JSON",
        f'{{"displayName":"{_TS}Evil{_TE}"}}',
    )
    _fail(ws, _CID_ERR, "out_upper_dyn")


def test_env_list_dead_key_and_literal_double_at_verbatim(
    ws: _WS,
) -> None:
    ws.w(
        "environment.json",
        f'{{"tools":[{{"displayName":"{_DIS_T}","{_BAD_TOK}":"dead"}},{{"name":"active_tool","url":"{_CORE_TOK}"}}]}}',
    )
    ws.w(f"{_DEF_DIR}/notes.txt", "Use @@ as a delimiter.\n")
    out_v = ws.build("out_env_list_key", ch=_VOICE).out_dir
    assert _rj(out_v / "environment.json")["tools"] == [_OK_TOOL]
    ws.w("environment.json", "{}")
    out_d = ws.build("out_lit_at", ch=_DIGITAL).out_dir
    assert (out_d / f"{_DEF_DIR}/notes.txt").read_text("utf-8") == (
        "Use @@ as a delimiter.\n"
    )


@pytest.mark.parametrize("app_file", ["app.json", "app.yaml"])
def test_app_config_dynamic_display_name_preserves_app_name(
    ws: _WS, app_file: str
) -> None:
    app_name = f"{_APPS}/my_app"
    full_entry = f"{app_name}/agents/custom_entry"
    dyn_title = f"{_TS}My App{_TE}"
    if app_file == "app.yaml":
        (ws.core / "app.json").unlink()
    ws.w(app_file, {**_SCOPED_APP, "name": app_name, "displayName": dyn_title})
    _patch_ch(ws, entry_agent=full_entry)
    out = ws.build("out_app_dyn", ch=_VOICE).out_dir
    cfg = (_ry if app_file == "app.yaml" else _rj)(out / app_file)
    assert (cfg["rootAgent"], cfg["displayName"]) == (full_entry, "My App")


def test_yaml_dual_display_name_dynamic_conditionals(ws: _WS) -> None:
    base = "displayName: Dual Tool\ndisplay_name: Dual Alias\n"
    ok_rel = "tools/dual_ok/dual_ok.yaml"
    ws.w(ok_rel, f"{base}{_TS}\ndescription: Uses active tool\n{_TE}\n")
    out = ws.build("out_dual_ok", ch=_VOICE).out_dir
    assert _ry(out / ok_rel)["description"] == "Uses active tool"
    ws.w(
        "tools/dual_bad/dual_bad.yaml",
        f"{base}{_TS}\ndisplay_name: Extra Alias\n{_TE}\n",
    )
    _fail(ws, _TID_ERR, "out_dual_bad")


@pytest.mark.parametrize("col", ["agents", "tools"])
def test_non_dir_resource_collection_fails(ws: _WS, col: str) -> None:
    shutil.rmtree(ws.core / col)
    (ws.core / col).write_text("not a directory\n", "utf-8")
    _fail(ws, rf"disabled_{col}.*unmatched", "out_non_dir")


@pytest.mark.parametrize(
    ("app_file", "app_body", "expected_app", "other_app"),
    [
        (
            "app.json",
            f'{{"name":"{_APPS}/{_CH_V}voice_app{_CH_VE}{_CH_DIG}dig_app{_CH_DIG_E}",'
            f'"displayName":"{_TS}Dyn{_TE}","rootAgent":"default_agent"}}',
            f"{_APPS}/voice_app",
            f"{_APPS}/dig_app",
        ),
        (
            "app.yaml",
            f"{_CH_DIG}\nname: {_APPS}/dig_app\n{_CH_DIG_E}\n"
            f"{_CH_V}\nname: {_APPS}/voice_app\n{_CH_VE}\n"
            f"{_TS}\ndisplayName: Dyn\n{_TE}\nrootAgent: default_agent\n",
            f"{_APPS}/voice_app",
            f"{_APPS}/dig_app",
        ),
        (
            "app.json",
            f'{{"{{@startProfile_profile_1}}name{{@endProfile_profile_1}}":"{_APPS}/key_app",'
            f'"displayName":"{_TS}Dyn{_TE}","rootAgent":"default_agent"}}',
            f"{_APPS}/key_app",
            f"{_APPS}/other_app",
        ),
    ],
    ids=["inline_json", "block_yaml_dyn_display", "conditional_key_json"],
)
def test_conditional_app_name_aligns_pruning_and_dangling(
    ws: _WS,
    app_file: str,
    app_body: str,
    expected_app: str,
    other_app: str,
) -> None:
    if app_file != "app.json":
        (ws.core / "app.json").unlink()
    ws.w(app_file, app_body)
    same_tool = f"{expected_app}/tools/secret_tool_dir"
    cross_tool = f"{other_app}/tools/secret_tool_dir"
    entry = f"{expected_app}/agents/custom_entry"
    _patch_ch(ws, entry_agent=entry, disabled_tools=[same_tool])
    ws.w(
        _DEF_AGENT,
        f'{{"displayName":"default_agent","tools":["{same_tool}","{cross_tool}","active_tool"]}}',
    )
    out = ws.build("out_ok", ch=_VOICE).out_dir
    cfg = (_ry if app_file.endswith(".yaml") else _rj)(out / app_file)
    assert (cfg["name"], cfg["displayName"], cfg["rootAgent"]) == (
        expected_app,
        "Dyn",
        entry,
    )
    assert not (out / "tools/secret_tool_dir").exists()
    assert _rj(out / _DEF_AGENT)["tools"] == [cross_tool, "active_tool"]
    ws.w("evaluations/dangling.json", f'{{"customRef":"{same_tool}"}}')
    _fail(ws, r"dangling\.json.*secret_tool_dir", "out_fail")


_FULL_TOOL_TAG = f"ToolEnabled_{_APP}/tools/secret_tool_dir"
_SIBLING_APP_KEY = (
    f"{_TS}na{_TE}{{@startAgentEnabled_custom_entry}}me"
    f"{{@endAgentEnabled_custom_entry}}{{@startToolEnabled_{_DIS_T}}}X"
    f"{{@endToolEnabled_{_DIS_T}}}"
)
_AJ, _AY, _RA = "app.json", "app.yaml", '"rootAgent":"default_agent"'
_DYN_APP_NAME_CASES = [
    (_AJ, f'{{"name":"{_APPS}/{_TS}dyn{_TE}",{_RA}}}'),
    (_AJ, f'{{"name":"{_APPS}/{_AS}dyn{_AE}",{_RA}}}'),
    (
        _AJ,
        f'{{"name":"{_APPS}/{{@start{_FULL_TOOL_TAG}}}a{{@end{_FULL_TOOL_TAG}}}",{_RA}}}',
    ),
    (_AJ, f'{{"{_TS}name{_TE}":"{_APP}",{_RA}}}'),
    (
        _AY,
        f"{{@startToolEnabled_{_DIS_T}}}\nname: {_APPS}/f\n{{@endToolEnabled_{_DIS_T}}}\n{_TS}\nname: {_APPS}/t\n{_TE}\nrootAgent: default_agent\n",
    ),
    (
        _AY,
        f"{{@start{_FULL_TOOL_TAG}}}\nname: {_APP}\n{{@end{_FULL_TOOL_TAG}}}\nrootAgent: default_agent\n",
    ),
    (_AY, f'name: "{_APPS}/{_AS}dyn{_AE}"\nrootAgent: default_agent\n'),
    (_AY, f'"{_SIBLING_APP_KEY}": "{_APP}"\nrootAgent: default_agent\n'),
]


@pytest.mark.parametrize(("app_file", "app_body"), _DYN_APP_NAME_CASES)
def test_dynamic_conditionals_in_app_name_rejected(
    ws: _WS, app_file: str, app_body: str
) -> None:
    if app_file != _AJ:
        (ws.core / _AJ).unlink()
    ws.w(app_file, app_body)
    _fail(ws, _CID_ERR, "out_dyn_app_name")


def test_unpruned_root_docs_only_and_upper_ext(tmp_path: Path) -> None:
    ws = _ws(tmp_path / "mixed")
    docs = {
        "agents/docs_only/README.md": "# Docs only\n",
        _AJ: {"displayName": "App", "rootAgent": "docs_only"},
    }
    _wf(ws, docs)
    ws.w(
        "agents/upper_agent/upper_agent.JSON", '{"displayName":"Upper Display"}'
    )
    ws.w("agents/flat_upper.JSON", '{"displayName":"Flat Upper"}')
    _fail(ws, "does not match any staged agent", "out_docs", ch=_DIGITAL)
    for root in ("upper_agent", "Upper Display", "flat_upper"):
        ws.w(_AJ, f'{{"displayName":"App","rootAgent":"{root}"}}')
        out = ws.build(f"out_{root.replace(' ', '_')}", ch=_DIGITAL).out_dir
        assert _rj(out / _AJ)["rootAgent"] == root
    ws_only = _ws(tmp_path / "only_docs")
    shutil.rmtree(ws_only.core / "agents")
    _wf(ws_only, docs)
    _fail(ws_only, "does not match any staged agent", "out_only", ch=_DIGITAL)


def test_arbitrary_payload_containers_allow_user_keys(ws: _WS) -> None:
    ok = (
        f'{{"displayName":"payload_eval","golden":{{"turns":[{{"steps":[{{"toolCall":{{"tool":"active_tool","args":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}}}}}},'
        f'{{"toolResponse":{{"tool":"active_tool","response":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}}}}}}]}}]}},'
        f'"mockedToolCall":{{"tool":"active_tool","expectedArgsPattern":{{"tool":"{_DIS_T}"}},"mockResponse":{{"agent":"{_DIS_A}"}}}},'
        f'"parameters":{{"type":"OBJECT","properties":{{"tool":{{"type":"STRING","default":"{_DIS_T}"}}}}}},'
        f'"sessionParameters":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}},"injectVariables":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}}}}'
    )
    ws.w("evaluations/payload_ok.json", ok)
    out = ws.build("out_payload_ok", ch=_VOICE).out_dir
    assert _rj(out / "evaluations/payload_ok.json") == json.loads(ok)
    bad = ok.replace(
        '"toolCall":{"tool":"active_tool"', f'"toolCall":{{"tool":"{_DIS_T}"', 1
    )
    ws.w("evaluations/payload_ok.json", bad)
    _fail(ws, rf"toolCall\.tool.*{_DIS_T}", "out_payload_bad")


def test_env_json_dangling_ref_and_app_name_scoping(tmp_path: Path) -> None:
    ws, sa, oa = _ws(tmp_path), f"{_APPS}/myapp", f"{_APPS}/other_app"
    st, ct = f"{sa}/tools/secret_tool_dir", f"{oa}/tools/secret_tool_dir"
    sag = f"{sa}/agents/pruned_agent_dir"
    for env_body in (
        f'{{"tools":{{"{st}":{{"url":"https://same"}}}}}}',
        f'{{"agents":{{"{sag}":{{"temp":0.1}}}}}}',
    ):
        ws.w("environment.json", env_body)
        _fail(ws, r"app config has no 'name'", "out_env_no_name")
    ws.w(_AJ, f'{{"name":"{sa}","displayName":"Scoped",{_RA}}}')
    ws.w(
        "environment.json",
        f'{{"tools":{{"{st}":{{"url":"https://same"}},"{ct}":{{"url":"https://other"}},"active_tool":{{"url":"https://active"}}}}}}',
    )
    out = ws.build("out_env_scoped", ch=_VOICE).out_dir
    assert _rj(out / "environment.json")["tools"] == {
        ct: {"url": "https://other"},
        "active_tool": {"url": "https://active"},
    }


def test_env_json_verbatim_and_pruning_no_overrides(ws: _WS) -> None:
    ws.w("global_instruction.txt", "Instruction for @@profile.display_name@@\n")
    ws.env_prod(templates={})
    raw = '{"agents":{"pruned_agent_display":{"t":1},"default_agent":{"t":2}}}'
    ws.w("environment.json", raw)
    out_d = ws.build("out_env_verbatim", ch=_DIGITAL).out_dir
    assert (out_d / "environment.json").read_bytes() == raw.encode()
    out_v = ws.build("out_env_pruned", ch=_VOICE).out_dir
    assert _rj(out_v / "environment.json") == {
        "agents": {"default_agent": {"t": 2}}
    }


def test_multiple_app_configs_conflicting_and_same(ws: _WS) -> None:
    ws.w(_AJ, f'{{"name":"{_APP}",{_RA}}}')
    ws.w(_AY, f"name: {_APPS}/b\nrootAgent: default_agent\n")
    assert "Conditional tag" not in _fail(ws, r"conflicting 'name' values")
    ws.w(_AY, f"name: {_APP}\nrootAgent: default_agent\n")
    out = ws.build("out_same", ch=_VOICE).out_dir
    assert (_rj(out / _AJ)["name"], _ry(out / _AY)["name"]) == (_APP, _APP)


@pytest.mark.parametrize(
    ("ch", "match"),
    [
        (_DIGITAL, "does not match any staged agent"),
        (_VOICE, "does not match any surviving agent"),
    ],
)
def test_non_mapping_agent_manifest_rejected_as_root_agent(
    ws: _WS, ch: str, match: str
) -> None:
    ws.edit_m(_POLICY, lambda d: d["channels"][_VOICE].pop("entry_agent", None))
    ws.w("agents/listy/listy.yaml", "- a\n- b\n")
    ws.w(_AJ, '{"displayName":"App","rootAgent":"listy"}')
    _fail(ws, match, "out_listy", ch=ch)


def test_non_mapping_agent_manifest_prunable(ws: _WS) -> None:
    ws.w("agents/listy/listy.yaml", "- a\n- b\n")
    _disable(ws, "disabled_agents", "listy")
    assert not (ws.build("out_lp", ch=_VOICE).out_dir / "agents/listy").exists()


def test_nested_openapi_ignored_in_pruning_and_root(ws: _WS) -> None:
    for collection in ("agents", "tools"):
        ws.w(
            f"{collection}/schema/schema.json", '{"openapi":"3.0.3","paths":{}}'
        )
    ws.w("tools/real_tool/real_tool.json", '{"displayName":"schema"}')
    _disable(ws, "disabled_tools", "schema")
    out = ws.build("out_openapi_prune", ch=_VOICE).out_dir
    assert (out / "tools/schema/schema.json").is_file()
    assert not (out / "tools/real_tool").exists()
    ws.w(_AJ, '{"rootAgent":"schema"}')
    _fail(ws, "does not match any staged agent", "out_schema", ch=_DIGITAL)
    ws.w(_AJ, f"{{{_RA}}}")
    _disable(ws, "disabled_agents", "schema")
    _fail(ws, "unmatched entry", "out_openapi_unmatched")


def test_duplicate_flat_agent_stems_fail_pruned(ws: _WS) -> None:
    ws.w("agents/bar.json", '{"displayName":"RealBar"}')
    ws.w("agents/bar.yaml", "displayName: ShadowBar\n")
    _disable(ws, "disabled_agents", "bar")
    _fail(ws, "Ambiguous agents identifier 'bar'", "out_flat_agent_dup")


@pytest.mark.parametrize(
    ("rel_path", "content", "match"),
    [
        (
            f"{_DEF_DIR}/default_agent.yaml",
            r'instruction: "\u007b@startModali\u0074y_AUDIO}"',
            "Unbalanced modality tags",
        ),
        (
            _DEF_AGENT,
            '{"displayName":"default_agent","instruction":"{@startModality_AUDIO}\\nUnclosed\\n"}',
            "Unbalanced modality tags",
        ),
        (
            _DEF_AGENT,
            '{"displayName":"default_agent","instruction":"Inline {@startModality_AUDIO}bad{@endModality_AUDIO}"}',
            "own line",
        ),
        (
            f"{_DEF_DIR}/default_agent.yaml",
            "displayName: default_agent\ninstruction: |\n  {@startModality_AUDIO}\n  Speak.\n  {@endModality_TEXT}\n",
            "mismatched modality",
        ),
        (
            f"{_DEF_DIR}/default_agent.yaml",
            f"displayName: default_agent\ninstruction: |\n  {{@startModality_AUDIO}}\n  Speak.\n  {_CH_V}\n  {{@endModality_AUDIO}}\n  {_CH_VE}\n",
            "Unbalanced modality tags",
        ),
    ],
)
def test_modality_tags_validated_in_json_and_yaml_string_values(
    ws: _WS, rel_path: str, content: str, match: str
) -> None:
    if rel_path.endswith(".yaml"):
        (ws.core / _DEF_AGENT).unlink()
    ws.w(rel_path, content)
    _fail(ws, match, "out_bad_modality", ch=_DIGITAL)


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        ("agents/schema/schema.json", {"openapi": "3.0.3", "paths": {}}),
        ("agents/docs_only/README.md", "# Docs only\n"),
        ("agents/listy/listy.json", "[1, 2, 3]\n"),
    ],
)
def test_unpruned_channel_without_real_agents_allows_omitted_root_agent(
    ws: _WS, rel_path: str, content: Any
) -> None:
    shutil.rmtree(ws.core / "agents")
    ws.w(rel_path, content)
    ws.w("app.json", {"displayName": "No Agents"})
    rep = ws.build("out_no_agents", ch=_DIGITAL)
    assert (rep.out_dir / rel_path).is_file()


def test_manifestless_subdirs_ignored_during_pruning_and_collision_checks(
    ws: _WS,
) -> None:
    ws.w("tools/schemas/orders.yaml", "openapi: '3.0.3'\npaths: {}\n")
    ws.w("tools/real_tool/real_tool.json", {"displayName": "schemas"})
    _disable(ws, "disabled_tools", "schemas")
    rep = ws.build("out_schemas_subdir", ch=_VOICE)
    assert (rep.out_dir / "tools/schemas/orders.yaml").is_file()
    assert not (rep.out_dir / "tools/real_tool").exists()

    ws.w("agents/docs_only/README.md", "# Notes\n")
    _disable(ws, "disabled_agents", "docs_only")
    _fail(ws, "unmatched entry", "out_docs_unmatched")


def test_environment_json_emits_stale_pruned_mention_warnings(
    ws: _WS,
) -> None:
    schema = {
        "type": "STRING",
        "default": f"Use {{@AGENT: {_DIS_A}}} and {{@TOOL: {_DIS_T}}}.",
    }
    hint = {"name": "hint", "schema": schema}
    ws.w("environment.json", {"app": {"variableDeclarations": [hint]}})
    rep = ws.build("out_env_mentions", ch=_VOICE)
    assert any("environment.json" in w and _DIS_A in w for w in rep.warnings)
    assert any("environment.json" in w and _DIS_T in w for w in rep.warnings)


_WRAPPED = f"Say {_CH_V}hello\n  world{_CH_VE}"
_EXTRA = f"{_CH_V}\nextra: 1\n{_CH_VE}"
_WRAP_IDS = ("plain", "folded", "escaped", "mixed")
_INLINE = f"Say {_CH_V}hello world{_CH_VE}"
_BLOCK = f"Say\n{_CH_V}\nhello\n{_CH_VE}\nworld"


@pytest.mark.parametrize(
    "body",
    [
        f"k: |-\n  a\n{_CH_V} # note\nv: x\n{_CH_VE}",
        f"k: a\nv: {_CH_V}x{_CH_VE} # see {{@start...}}",
        f"k: a\n{_CH_V}v: x{_CH_VE}\n{_CH_DIG}v: y{_CH_DIG_E}",
    ],
    ids=["block", "shorthand", "branches"],
)
def test_yaml_raw_directives(ws: _WS, body: str) -> None:
    ws.w(_MIX, body)
    assert _ry(ws.build(ch=_VOICE).out_dir / _MIX) == {"k": "a", "v": "x"}


@pytest.mark.parametrize("sibling", ["", _EXTRA])
def test_yaml_standalone_tags_in_plain_scalar(ws: _WS, sibling: str) -> None:
    scalar = _BLOCK.replace("\n", "\n  ")
    ws.w(_MIX, f"description: {scalar}\n{sibling}")
    out = ws.build("out", ch=_DIGITAL).out_dir
    assert _ry(out / _MIX) == {"description": "Say world"}


@pytest.mark.parametrize(
    ("scalar", "value", "expected"),
    [
        (_WRAPPED, _INLINE, "Say hello world"),
        (f">-\n  {_WRAPPED}", _INLINE, "Say hello world"),
        (json.dumps(_BLOCK), _BLOCK, "Say\nhello\nworld"),
        (f"{_WRAPPED}\n# {_CH_V}\n{_EXTRA}", _INLINE, "Say hello world"),
        (f"Hi{_CH_V}x\n  {_CH_VE}", f"Hi{_CH_V}x {_CH_VE}", "Hix "),
        (f">-\n  Hi\n  {_CH_V}\n  x{_CH_VE}", f"Hi {_CH_V} x{_CH_VE}", "Hi  x"),
        (f"{_CH_V}x{_CH_VE} # {_CH_V}", f"{_CH_V}x{_CH_VE}", "x"),
        (f"{_CH_V}x{_CH_VE} y # {_CH_V}", f"{_CH_V}x{_CH_VE} y", "x y"),
    ],
    ids=[*_WRAP_IDS, "end", "start", "comment", "suffix"],
)
def test_yaml_scalar_matches_json(
    ws: _WS, scalar: str, value: str, expected: str
) -> None:
    ws.w(_MIX, f"description: {scalar}\n")
    ws.w(_DEF_AGENT, {"displayName": "default_agent", "description": value})
    out = ws.build("out", ch=_VOICE).out_dir
    assert _rj(out / _DEF_AGENT)["description"] == expected
    assert _ry(out / _MIX)["description"] == expected


@pytest.mark.parametrize("comment", ["", f" # {_CH_V}"])
@pytest.mark.parametrize(
    "flow",
    [
        '[x, "b #c"]',
        "{a: x, b: 'c #d'}",
        '[x, "b #c\n  d"]',
        '["b\n  c #d", x]',
        "{a: 'b\n  c #d', k: x}",
    ],
)
def test_yaml_flow_hash(ws: _WS, flow: str, comment: str) -> None:
    raw = flow.replace("x", f"{_CH_V}x{_CH_VE}")
    ws.w(_MIX, f"value: {raw}{comment}\n")
    out = ws.build(ch=_VOICE).out_dir
    assert _ry(out / _MIX)["value"] == yaml.safe_load(flow)


@pytest.mark.parametrize(
    "rel", [_DEF_INSTR, "evaluations/bad.json", "evaluations/bad.yaml", None]
)
def test_conditional_syntax_error_context(ws: _WS, rel: str | None) -> None:
    if rel is None:
        ws.env_prod(app={"description": _CH_V})
    else:
        ws.w(rel, _CH_V if rel == _DEF_INSTR else {"description": _CH_V})
    with pytest.raises(ConditionalSyntaxError) as exc:
        ws.build("out", ch=_VOICE)
    assert (rel or "envs/prod/config.yaml") in str(exc.value)


def test_escaped_yaml_token_renders_in_agent_instruction(ws: _WS) -> None:
    p = f"{_DEF_DIR}/default_agent.yaml"
    raw = 'displayName: rx\npattern: "\\\\d+"\n'
    (ws.core / _DEF_AGENT).unlink()
    ws.w(p, r'instruction: "\u0040\u0040build.channel\u0040\u0040"')
    ws.w("tools/rx/rx.yaml", raw)
    ws.w("agents/l/l.json", r'["\n"]')
    ws.w("agents/ly/ly.yaml", '- "\\n"\n')
    ws.w("agents/s/s.json", r'{"openapi":"3.0.0","info":{"title":"a\nb"}}')
    ws.w("agents/sy/sy.yaml", 'openapi: "3.0.0"\ninfo: {title: "a\\nb"}\n')
    out = ws.build("out_escaped_token", ch=_DIGITAL).out_dir
    assert _ry(out / p)["instruction"] == _DIGITAL
    assert (out / "tools/rx/rx.yaml").read_text("utf-8") == raw


@pytest.mark.parametrize("ext", [".json", ".yaml"])
def test_escaped_dynamic_cond_unpruned(ws: _WS, ext: str) -> None:
    tag = r"\u007b@startAgentEnabled_foo\u007dX\u007b@endAgentEnabled_foo\u007d"
    tpl = '{{"displayName":"{}"}}' if ext == ".json" else 'displayName: "{}"'
    ws.w(f"agents/esc/esc{ext}", tpl.format(tag))
    with pytest.raises(BuildError, match=_AID_ERR) as ei:
        ws.build("out_escaped_dyn", ch=_DIGITAL)
    assert isinstance(ei.value.__cause__, ConditionalSyntaxError)


def _setup_dist_ws(
    tmp_path: Path, global_text: str, prune_channels: tuple[str, ...]
) -> _WS:
    ws = _bf.make_build_workspace(tmp_path)
    ws.w("global_instruction.txt", global_text)
    for ch in prune_channels:
        _patch_ch(ws, ch=ch, disabled_agents=[_DIS_A], disabled_tools=[_DIS_T])
    ws.edit_m(_POLICY, lambda d: d["channels"][_VOICE].pop("entry_agent", None))
    mfs = [f"manifests/{_IDENTITY}", f"manifests/{_POLICY}"]
    d_d = {"deployment_id": "d1", "channel": _DIGITAL, "modality": "TEXT"}
    d_v = {"deployment_id": "d2", "channel": _VOICE, "modality": "AUDIO"}
    deps = {"digital_app": d_d, "voice_telephony": d_v}
    p1 = {"app_id": "${namespace}-p1", "manifests": mfs, "deployments": deps}
    ws.env_prod(namespace="acme-prod", distributions={"profile_1": p1})
    return ws


def _zip_has(zip_path: Path, needle: str) -> bool:
    with zipfile.ZipFile(zip_path) as zf:
        return any(needle in name for name in zf.namelist())


@pytest.mark.parametrize(
    ("instruction", "channels"),
    [
        ("Shared instruction.\n", (_VOICE,)),
        (f"Hi {_CH_V}voice{_CH_VE}{_CH_DIG}web{_CH_DIG_E}\n", ()),
    ],
    ids=["pruning", "conditional"],
)
def test_distribution_splits_by_channel(
    tmp_path: Path, instruction: str, channels: tuple[str, ...]
) -> None:
    ws = _setup_dist_ws(tmp_path, instruction, channels)
    out = tmp_path / "dist_split"
    rd, rv = build_all(ws.core, ws.manifests, out, "prod", package_zip=True)
    dz = out / "profile_1-digital-app.zip"
    vz = out / "profile_1-voice-telephony.zip"
    assert not rd.deduped
    assert not rv.deduped
    assert not (out / "profile_1.zip").exists()
    assert rd.zip_path == dz
    assert rv.zip_path == vz
    assert rd.zip_sha256 != rv.zip_sha256
    if channels:
        assert _DIS_T in "\n".join(rv.warnings)
        assert _zip_has(dz, "pruned_agent_dir")
        assert not _zip_has(vz, "pruned_agent_dir")


def test_dist_dedupes_after_pruning_and_conditionals(tmp_path: Path) -> None:
    gi = (
        "{@startProfile_profile_1}Ok{@endProfile_profile_1}"
        f"{{@startAgentEnabled_{_DIS_A}}}X{{@endAgentEnabled_{_DIS_A}}}\n"
    )
    ws = _setup_dist_ws(tmp_path, gi, (_DIGITAL, _VOICE))
    out = tmp_path / "dist_dedupe"
    rd, rv = build_all(ws.core, ws.manifests, out, "prod", package_zip=True)
    shared = out / "profile_1.zip"
    assert rd.deduped
    assert rv.deduped
    assert rd.zip_path == shared
    assert rv.zip_path == shared
    assert shared.is_file()
    assert not (out / "profile_1-digital-app.zip").exists()
    assert _DIS_T in "\n".join(rd.warnings)
    assert _DIS_T in "\n".join(rv.warnings)
    assert not _zip_has(shared, "pruned_agent_dir")


def test_untouched_yaml_verbatim_without_models_default(ws: _WS) -> None:
    ya, ypl = "agents/ya/ya.yaml", "tools/pl/pl.yaml"
    y_a, y_p = "displayName: ya\n# keep\n", "displayName: pl\n# verbatim\n"
    ws.w(ya, y_a)
    ws.w(ypl, y_p)
    out = ws.build("out_no_def", ch=_DIGITAL).out_dir
    assert (out / ya).read_text("utf-8") == y_a
    assert (out / ypl).read_text("utf-8") == y_p


@pytest.mark.parametrize("ch", [_DIGITAL, _VOICE])
def test_models_default_on_json_and_yaml(ws: _WS, ch: str) -> None:
    ya, yg = "agents/ya/ya.yaml", "guardrails/yg/yg.yaml"
    yds, ypl = "tools/ds_y/ds_y.yaml", "tools/pl/pl.yaml"
    jg = "guardrails/profile_guardrail/profile_guardrail.json"
    jds = "tools/ds_j/ds_j.json"
    y_p = "displayName: pl\n# verbatim\n"
    ws.w(ya, "displayName: ya\n# comment\n")
    ws.w("agents/py/py.yaml", "displayName: py\n")
    ws.w(yg, "llmPolicy:\n  prompt: Static\n")
    for path, name in ((yds, "ds1"), (jds, "ds2")):
        store = {"name": name, "modalityConfigs": [{"rewriterConfig": {}}]}
        ws.w(path, {"displayName": Path(path).stem, "dataStoreTool": store})
    ws.w(ypl, y_p)
    _disable(ws, "disabled_agents", "py")
    ea = {"model": "gemini-2.5-flash", "temperature": 0.2}
    eg, eds = {"model": "gemini-2.5-flash-lite"}, {"model": "gemini-2.5-pro"}
    defs = {"agent": ea, "guardrail": eg, "data_store": eds}
    ws.env_prod(models={"default": defs})
    out = ws.build("out_def", ch=ch).out_dir
    assert _rj(out / _DEF_AGENT)["modelSettings"] == ea
    assert _ry(out / ya)["modelSettings"] == ea
    assert _rj(out / jg)["llmPolicy"]["modelSettings"] == eg
    assert _ry(out / yg)["llmPolicy"]["modelSettings"] == eg
    for manifest in (_rj(out / jds), _ry(out / yds)):
        store = manifest["dataStoreTool"]
        assert "modelSettings" not in store
        assert (
            store["modalityConfigs"][0]["rewriterConfig"]["modelSettings"]
            == eds
        )
    assert (out / ypl).read_text("utf-8") == y_p
    assert (out / "agents/py").exists() is (ch == _DIGITAL)
    assert (out / "agents/pruned_agent_dir").exists() is (ch == _DIGITAL)


_MIX = "tools/mix/mix.yaml"
_MAPPING_KEY_ERROR = "or mapping keys"
_INLINE_VALUE = f"v: {_CH_V}x{_CH_VE}\n"
_DYN_KEY = f'"{_TS}description{_TE}"'


@pytest.mark.parametrize(
    ("rel", "body"),
    [
        (_MIX, f'{_CH_V}\nd: 1\n{_CH_VE}\n"{_TS}k{_TE}x": v\n'),
        ("app.yaml", f'{_CH_V}\nd: 1\n{_CH_VE}\n"{_AS}name{_AE}": {_APP}\n'),
        (_MIX, f"{_INLINE_VALUE}{_DYN_KEY}: e\n"),
        (_MIX, f"displayName: extra\n{_FLOW_VALUE}{_DYN_KEY}: sample\n"),
        (_MIX, f"{_INLINE_VALUE}&k {_DYN_KEY}: e\n"),
        (_MIX, f"{_INLINE_VALUE}!!str {_DYN_KEY}: e\n"),
        (_MIX, f"x: &a {_DYN_KEY}\n*a : e\n"),
        (_MIX, f"x: &a 1\ny: &ab 2\n*a{_TS}b{_TE} : e\n"),
        (_MIX, f"k{_TS}{_TE}: v\n"),
        (_MIX, f"{_INLINE_VALUE}x: &a {_DYN_KEY}\n*a : e\n"),
        (
            _MIX,
            f"{_CH_DIG}\nd: &d digital\n{_CH_DIG_E}\n"
            f"{_CH_V}\nd: &d voice\n{_CH_VE}\n"
            f'options:\n  "{_AS}show{_AE}Prompt": *d\n',
        ),
    ],
    ids=[
        "tool_yaml",
        "app_yaml",
        "inline",
        "flow_value",
        "anchor",
        "tag",
        "alias",
        "dynamic_alias_name",
        "empty_block_at_key_end",
        "alias_with_inline_value",
        "reuse",
    ],
)
def test_yaml_block_tag_with_inline_dynamic_key_rejected(
    ws: _WS, rel: str, body: str
) -> None:
    ws.w(rel, body)
    _fail(ws, _MAPPING_KEY_ERROR)


@pytest.mark.parametrize(
    ("rel", "payload"),
    [
        (
            _DEF_AGENT,
            {"displayName": "default_agent", "m": {f"{_TS}k{_TE}": 1}},
        ),
        ("evaluations/e1.json", {f"{_AS}k{_AE}x": "v"}),
        ("environment.json", {f"{_TS}k{_TE}x": "v"}),
        ("environment.json", {"tools": {f"{_TS}{_DIS_T}{_TE}": {}}}),
        ("environment.json", {"tools": [{f"{_AS}name{_AE}": _DIS_T}]}),
        ("environment.json", {"tools": [{"name": _DIS_T, f"{_AS}x{_AE}": 1}]}),
        (None, {f"{_AS}k{_AE}x": "v"}),
    ],
    ids=[
        "nested_agent",
        "evaluation",
        "env_json",
        "map",
        "list",
        "disabled_sibling",
        "app_override",
    ],
)
@pytest.mark.parametrize("ch", [_VOICE, _DIGITAL])
def test_dynamic_conditional_in_mapping_keys_rejected(
    ws: _WS, rel: str | None, payload: dict[str, Any], ch: str
) -> None:
    if rel is None:
        ws.env_prod(app=payload)
    else:
        ws.w(rel, payload)
    _fail(ws, _MAPPING_KEY_ERROR, ch=ch)
