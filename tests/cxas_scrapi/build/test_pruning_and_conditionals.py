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
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.build.builder import BuildError, build_all
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
    ProvenanceKind,
)
from tests.cxas_scrapi import build_fixtures as _bf

if TYPE_CHECKING:
    from pathlib import Path

_API_TPL, _WS = _bf.API_TEMPLATE, _bf.BuildWorkspace
_rj, _ry = _bf.read_json, _bf.read_yaml
_POLICY = "profiles/profile_1/channel_policy.yaml"
_IDENTITY = "profiles/profile_1/identity.yaml"
_VOICE, _DIGITAL = "VOICE_TELEPHONY", "DIGITAL_APP"
_APPS = "projects/p/locations/l/apps"
_APP = f"{_APPS}/a"
_DEF_DIR = "agents/default_agent"
_DEF_AGENT = f"{_DEF_DIR}/default_agent.json"
_DEF_INSTR = f"{_DEF_DIR}/instruction.txt"
_DIS_T, _DIS_A = "secret_tool_disabled", "pruned_agent_display"
_CH_DIG = "{@startChannel_DIGITAL_APP}"
_CH_DIG_E = "{@endChannel_DIGITAL_APP}"
_CH_V = "{@startChannel_VOICE_TELEPHONY}"
_CH_VE = "{@endChannel_VOICE_TELEPHONY}"
_MOD_BLK = "{@startModality_AUDIO}\nval\n{@endModality_AUDIO}\n"


def _patch_ch(ws: _WS, ch: str = _VOICE, **updates: Any) -> None:
    ws.edit_m(_POLICY, lambda d: d["channels"][ch].update(updates))


def _disable(ws: _WS, key: str, *items: str, ch: str = _VOICE) -> None:
    ws.edit_m(
        _POLICY,
        lambda d: d["channels"][ch].setdefault(key, []).extend(items),
    )


def _lexicon(ws: _WS, **pairs: str) -> None:
    ws.edit_m(_IDENTITY, lambda d: d["lexicon"].update(pairs))


def _wf(ws: _WS, files: dict[str, Any]) -> None:
    for rel, body in files.items():
        ws.w(rel, body)


def _ws(tmp_path: Path) -> _bf.BuildWorkspace:
    ws = _bf.make_build_workspace(tmp_path)
    _patch_ch(
        ws,
        disabled_agents=["pruned_agent_display"],
        disabled_tools=["secret_tool_disabled"],
    )
    return ws


def _assert_ambiguous_build(
    ws: _WS, collection: str, ident: str, out: str, ch: str
) -> None:
    with pytest.raises(
        BuildError, match=f"Ambiguous {collection} identifier '{ident}'"
    ):
        ws.build(out, ch=ch)


def test_build_all_prunes_disabled_resources(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    out = tmp_path / "out"
    reports = build_all(ws.core, ws.manifests, out, "prod")
    assert len(reports) == 3

    p1v = out / "profile_1/voice_telephony"
    p1d = out / "profile_1/digital_app"
    assert not (p1v / "agents/pruned_agent_dir").exists()
    assert not (p1v / "tools/secret_tool_dir").exists()
    assert (p1v / "tools/active_tool").exists()
    assert (p1d / "agents/pruned_agent_dir").is_dir()
    assert (p1d / "tools/secret_tool_dir").is_dir()


def test_build_all_updates_agent_refs_and_warns_mentions(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    out = tmp_path / "out"
    reports = build_all(ws.core, ws.manifests, out, "prod")

    p1v = out / "profile_1/voice_telephony"
    assert _rj(p1v / "app.json")["rootAgent"] == "custom_entry"
    assert _rj(out / "profile_1/digital_app/app.json")["rootAgent"] == (
        "default_agent"
    )
    default_agent = _rj(p1v / "agents/default_agent/default_agent.json")
    assert default_agent["childAgents"] == []
    assert default_agent["tools"] == ["active_tool"]

    rv = next(r for r in reports if r.channel == "VOICE_TELEPHONY")
    assert any(
        "mentions pruned tool secret_tool_disabled" in w for w in rv.warnings
    )


_COND_INSTRUCTION = (
    "{@startChannel_VOICE_TELEPHONY}\nVoice mode for @@profile.display_name@@.\n"
    "{@startAgentEnabled_pruned_agent_display}\nRoute to {@AGENT: pruned_agent_display}.\n"
    "{@endAgentEnabled_pruned_agent_display}\n{@startProfile_profile_1}\n"
    "Profile One voice fallback.\n{@endProfile_profile_1}\n{@endChannel_VOICE_TELEPHONY}\n"
    "{@startChannel_DIGITAL_APP}\nDigital mode for @@profile.display_name@@.\n"
    "{@startToolEnabled_secret_tool_disabled}\nCall {@TOOL: secret_tool_disabled}.\n"
    "{@endToolEnabled_secret_tool_disabled}\n{@endChannel_DIGITAL_APP}\n"
    "Inline: {@startProfile_profile_1}P1{@endProfile_profile_1}"
    "{@startProfile_profile_2}P2{@endProfile_profile_2}\n"
)


def test_conditional_blocks_voice_channel_keeps_matching_blocks(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(_DEF_INSTR, _COND_INSTRUCTION)
    rep_v = ws.build("out_v", ch=_VOICE)
    assert not rep_v.warnings
    bv = (rep_v.out_dir / _DEF_INSTR).read_text("utf-8")
    exp = (
        "Voice mode for Profile One.",
        "Profile One voice fallback.",
        "Inline: P1",
    )
    assert all(s in bv for s in exp)
    assert all(s not in bv for s in ("Digital mode", _DIS_A, "{@start"))


def test_conditional_blocks_digital_channel_keeps_matching_blocks(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(_DEF_INSTR, _COND_INSTRUCTION)
    rep_d = ws.build("out_d", profile="profile_2")
    assert not rep_d.warnings
    bd = (rep_d.out_dir / _DEF_INSTR).read_text("utf-8")
    exp = (
        "Digital mode for Profile Two.",
        f"Call {{@TOOL: {_DIS_T}}}.",
        "Inline: P2",
    )
    assert all(s in bd for s in exp)
    assert "Voice mode" not in bd


def test_root_agent_fallback_when_pruned_and_explicit_identity_block(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _wf(
        ws,
        {
            "app.json": f'{{"displayName":"Fallback App","rootAgent":"{_DIS_A}"}}',
            "global_instruction.txt": "HEADER\n@@profile.identity_block@@\nFOOTER\n",
        },
    )
    ws.build("out", ch=_VOICE)
    assert _rj(tmp_path / "out/app.json")["rootAgent"] == "custom_entry"
    gi = (tmp_path / "out/global_instruction.txt").read_text("utf-8")
    assert gi.startswith("HEADER\n# Profile: Profile One")
    assert gi.endswith("FOOTER\n")


_UNBAL_ERR = "Unbalanced or mismatched conditional"
_UNK_ERR = r"(?i)unknown conditional"


@pytest.mark.parametrize(
    ("content", "err"),
    [
        ("{@startProfile_profile_1}\nUnclosed.\n", "Unbalanced conditional"),
        ("{@endChannel_DIGITAL_APP}\n", _UNBAL_ERR),
        ("{@startChannel_DIGITAL_APP}\n{@endProfile_profile_1}\n", _UNBAL_ERR),
        (
            "{@startChannel_DIGITAL_APP}A{@startProfile_profile_1}B"
            "{@endChannel_DIGITAL_APP}C{@endProfile_profile_1}\n",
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
    tmp_path: Path, content: str, err: str
) -> None:
    ws = _ws(tmp_path)
    ws.w("global_instruction.txt", content)
    with pytest.raises(BuildError, match=err):
        ws.build()


def test_yaml_pruning_and_app_yaml_settings(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    for rel in (
        "agents/pruned_agent_dir/pruned_agent_dir.json",
        "tools/secret_tool_dir/secret_tool_dir.json",
        "app.json",
    ):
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
    ws.build("out", ch=_VOICE)
    out = tmp_path / "out"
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


def test_entry_agent_validation_and_root_agent_alignment(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    for bad, err in (
        ("nonexistent_agent", "does not match any surviving agent"),
        ("pruned_agent_display", "cannot also be in disabled_agents"),
    ):
        _patch_ch(ws, entry_agent=bad)
        with pytest.raises(BuildError, match=err):
            ws.build(f"out_{bad}", ch=_VOICE)

    ws.w(
        "app.json",
        f'{{"name":"{_APP}","displayName":"Sample App","rootAgent":"default_agent"}}',
    )
    full = f"{_APP}/agents/custom_entry"
    _patch_ch(ws, entry_agent=full)
    ws.build("out_full", ch=_VOICE)
    assert _rj(tmp_path / "out_full/app.json")["rootAgent"] == full
    dep = _ry(tmp_path / "out_full/deployments/voice-telephony.yaml")
    assert dep["entryAgent"] == full

    ws.edit_m(_POLICY, lambda d: d["channels"][_VOICE].pop("entry_agent"))
    for ref in (
        "pruned_agent_dir",
        "agents/pruned_agent_dir",
        f"{_APP}/agents/pruned_agent_dir",
    ):
        ws.w(
            "app.json",
            f'{{"name":"{_APP}","displayName":"App","rootAgent":"{ref}"}}',
        )
        with pytest.raises(BuildError, match=r"(?i)rootAgent|entry_agent"):
            ws.build("out_pruned_root", ch=_VOICE)


def test_scoped_resource_path_pruning_and_openapi_non_mutation(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _wf(
        ws,
        {
            "app.json": f'{{"name":"{_APP}","displayName":"App","rootAgent":"default_agent"}}',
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
    ws.build("out", ch=_VOICE)
    out = tmp_path / "out"
    ag = _rj(out / _DEF_AGENT)
    assert ag["childAgents"] == ["custom_entry"]
    assert ag["tools"] == ["active_tool"]
    assert ag["metadata"] == {
        "tools": ["active_tool"],
        "childAgents": ["custom_entry"],
    }
    yag = _ry(out / "agents/yaml_agent/yaml_agent.yaml")
    assert yag["childAgents"] == ["custom_entry"]
    assert yag["tools"] == ["active_tool"]
    oa = _ry(out / "tools/active_tool/open_api_tool/open_api_schema.yaml")
    assert oa["info"]["title"] == "Profile One API"
    assert oa["tools"] == ["active_tool", _DIS_T]


def test_env_json_overrides_without_base_agents_pruning_and_unicode_dep(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "environment.json").unlink()
    ws.build("out1")
    assert _rj(tmp_path / "out1/environment.json") == {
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
        overrides={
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

    ws.build("out2", ch=_VOICE)
    app = _ry(tmp_path / "out2/app.yaml")
    assert app["displayName"] == "From Env App"
    assert app["rootAgent"] == "custom_entry"
    assert app["languageSettings"]["supportedLanguageCodes"] == ["en", "es"]
    env_out = _rj(tmp_path / "out2/environment.json")
    assert env_out["agents"] == {"default_agent": {"temp": 0.5, "kept": True}}
    assert list(env_out["tools"]) == ["active_tool"]
    assert "Nordic ÅÄÖ Bank VOICE_TELEPHONY" in (
        tmp_path / "out2/deployments/voice-telephony.yaml"
    ).read_text("utf-8")

    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: (
            d["api_routing"].__setitem__("root_ref", "pruned_agent_dir"),
            d["channels"]["VOICE_TELEPHONY"].pop("entry_agent"),
        ),
    )
    ws.w("app.yaml", 'rootAgent: "@@routing.root_ref@@"\n')
    with pytest.raises(BuildError, match=r"rootAgent.*disabled"):
        ws.build("out_tok_dis", ch="VOICE_TELEPHONY")


_CORE_API_URL = "https://core.profile1.example.com"
_CORE_TOK = "@@routing.core_api@@"
_BAD_TOK = "@@profile.urls.nonexistent_video@@"
_OK_TOOL = {"name": "active_tool", "url": _CORE_API_URL}
_OK_MAP = {"active_tool": {"url": _CORE_API_URL}}
_ENV_TOOLS_MAP = {"active_tool": {"url": _CORE_TOK}, _DIS_T: {"url": _BAD_TOK}}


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
    tmp_path: Path, env_json: str | dict[str, Any], expected_tools: Any
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(templates={"api": _API_TPL, "tools_key": "tools"})
    ws.w("environment.json", env_json)
    ws.build("out", ch=_VOICE)
    assert _rj(tmp_path / "out/environment.json")["tools"] == expected_tools


def test_env_json_without_disabled_resources_renders_and_rejects_bad_key_token(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(templates={"api": _API_TPL, "tools_key": "tools"})
    ws.w(
        "environment.json",
        {"@@env.tools_key@@": {"active_tool": {"url": "@@routing.core_api@@"}}},
    )
    ws.build("out_ok", ch="DIGITAL_APP")
    assert _rj(tmp_path / "out_ok/environment.json")["tools"] == {
        "active_tool": {"url": _CORE_API_URL}
    }

    ws.w("environment.json", {"@@env.missing_key@@": {"active_tool": {}}})
    with pytest.raises(BuildError, match=r"environment\.json:.*Unresolved"):
        ws.build("out_bad", ch="DIGITAL_APP")


def test_tokenized_display_name_and_key_resolve_for_entry_agent(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _lexicon(ws, display_key="displayName")
    ws.w(
        "agents/support_agent/support_agent.json",
        {"@@profile.lexicon.display_key@@": "@@profile.display_name@@ Support"},
    )
    _patch_ch(ws, entry_agent="Profile One Support")
    ws.build("out1", ch=_VOICE)
    assert _rj(tmp_path / "out1/app.json")["rootAgent"] == "Profile One Support"
    ag = _rj(tmp_path / "out1/agents/support_agent/support_agent.json")
    assert ag["displayName"] == "Profile One Support"


def test_configless_agent_folder_cannot_be_entry_agent(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws.core / "agents/empty_agent").mkdir()
    _patch_ch(ws, entry_agent="empty_agent")
    with pytest.raises(BuildError, match="does not match any surviving agent"):
        ws.build("out_empty", ch=_VOICE)


def _setup_exported_and_conditional_resources(ws: _WS) -> None:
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
    ws.edit_m(
        _POLICY,
        lambda d: (
            d["api_routing"].__setitem__("disabled_tool", _DIS_T),
            d["channels"][_VOICE].update(
                entry_agent="Voice Cond Agent",
                disabled_agents=[_DIS_A, "exported_uuid_42"],
            ),
            d["channels"][_DIGITAL].update(
                disabled_agents=["Profile One DisabledAgent"],
                disabled_tools=["Profile One DisabledTool"],
            ),
        ),
    )


def test_exported_name_post_render_pruning_and_yaml_block_conditionals_voice(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _setup_exported_and_conditional_resources(ws)

    ws.build("out_v", ch="VOICE_TELEPHONY")
    ov = tmp_path / "out_v"
    assert not (ov / "agents/billing_dir").exists()
    assert _rj(ov / "app.json")["rootAgent"] == "Voice Cond Agent"
    assert _ry(ov / "agents/cond_agent/cond_agent.yaml") == {
        "displayName": "Voice Cond Agent"
    }
    assert _ry(ov / "agents/tok_agent/tok_agent.yaml") == {
        "displayName": "VoiceAgent"
    }
    assert _ry(ov / "tools/tok_tool/tok_tool.yaml") == {
        "displayName": "VoiceTool"
    }
    def_ag = _rj(ov / "agents/default_agent/default_agent.json")
    assert def_ag["childAgents"] == ["custom_entry"]
    assert def_ag["tools"] == ["active_tool"]
    assert _ry(ov / "agents/yaml_tok_agent/yaml_tok_agent.yaml")["tools"] == [
        "active_tool"
    ]


def test_tokenized_conditional_identity_pruned_on_digital_channel(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _setup_exported_and_conditional_resources(ws)

    ws.build("out_d")
    assert not (tmp_path / "out_d/agents/tok_agent").exists()
    assert not (tmp_path / "out_d/tools/tok_tool").exists()


def test_disabled_resources_ignore_undefined_tokens_when_matched_by_folder(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    missing = {"displayName": "@@routing.missing@@"}
    ws.w("tools/secret_tool_dir/secret_tool_dir.json", missing)
    ws.w("agents/pruned_agent_dir/pruned_agent_dir.json", missing)
    _patch_ch(
        ws,
        disabled_agents=["pruned_agent_dir"],
        disabled_tools=["secret_tool_dir"],
    )
    ws.build("out_ign", ch=_VOICE)
    assert not (tmp_path / "out_ign/tools/secret_tool_dir").exists()
    assert not (tmp_path / "out_ign/agents/pruned_agent_dir").exists()


@pytest.mark.parametrize(
    ("collection", "first_rel", "second_rel", "shared_id"),
    [
        (
            "tools",
            "tools/tool_a/tool_a.json",
            "tools/tool_b/tool_b.json",
            "tool_a",
        ),
        (
            "agents",
            "agents/ag_a/ag_a.json",
            "agents/ag_b/ag_b.json",
            "Shared Agent",
        ),
    ],
)
def test_ambiguous_duplicate_sibling_identifiers_fail_fast(
    tmp_path: Path,
    collection: str,
    first_rel: str,
    second_rel: str,
    shared_id: str,
) -> None:
    ws = _ws(tmp_path)
    ws.w(first_rel, {"displayName": shared_id})
    ws.w(second_rel, {"displayName": shared_id})
    _assert_ambiguous_build(ws, collection, shared_id, "out_dup", _VOICE)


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
    "{@startToolEnabled_secret_tool_disabled}Suffix{@endToolEnabled_secret_tool_disabled}"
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
        f"  {_TS}\n  displayName: I\n  {_TE}\n  description: t\n",
        _NA_ERR,
    ),
    ("tools/b/b.yaml", f"displayName: |\n  {_TS}\n  N\n  {_TE}\n", _NA_ERR),
    (
        "tools/f/f.yaml",
        f'{{\n{_TS}\n  "displayName": "F",\n{_TE}\n  "description": "t"\n}}\n',
        _NA_ERR,
    ),
    (
        "tools/secret_tool_dir/secret_tool_dir.yaml",
        f"  {_TS}\n  displayName: {_DIS_T}\n  {_TE}\n",
        _NA_ERR,
    ),
    (
        _AT_YAML,
        f"_b: &b\n  o: 1\n  {_TS}\n  displayName: {_DIS_T}\n  {_TE}\n<<: *b\ndescription: Ok\n",
        _CID_ERR,
    ),
    (
        _AT_YAML,
        f"_b: &b\n  displayName: {_DIS_T}\n{_TS}\n<<: *b\n{_TE}\ndescription: Ok\n",
        _CID_ERR,
    ),
    (
        _AT_YAML,
        f"{_TS}\n? displayName\n: {_DIS_T}\n{_TE}\ndescription: Ok\n",
        _CID_ERR,
    ),
    (
        "tools/s/s.yaml",
        f"{_TS}\n_b: &b\n  displayName: {_DIS_T}\n{_TE}\n{_TS}\n<<: *b\n{_TE}\ndescription: Ok\n",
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
]


@pytest.mark.parametrize(("rel_path", "content", "match"), _DYN_REJECT_CASES)
def test_dynamic_identity_conditionals_rejected(
    tmp_path: Path, rel_path: str, content: str, match: str
) -> None:
    ws = _ws(tmp_path)
    _lexicon(ws, display_key="displayName")
    json_cp = (ws.core / rel_path).with_suffix(".json")
    if rel_path.endswith(".yaml") and json_cp.exists():
        json_cp.unlink()
    ws.w(rel_path, content)
    with pytest.raises(BuildError, match=match):
        ws.build("out", ch=_VOICE)


def test_static_channel_conditional_identity_and_json_dynamic_conditionals(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _disable(ws, "disabled_agents", "static_voice_disabled")
    _wf(
        ws,
        {
            "agents/static_cond_agent/static_cond_agent.yaml": f'displayName: "{_CH_V}static_voice_disabled{_CH_VE}{_CH_DIG}Digital Static{_CH_DIG_E}"\n',
            _DEF_AGENT: f'{{"displayName":"default_agent","description":"Base{{@startToolEnabled_secret_tool_dir}} DIR_LEAK{{@endToolEnabled_secret_tool_dir}}{{@startToolEnabled_{_DIS_T}}} DISP_LEAK{{@endToolEnabled_{_DIS_T}}}{_TS} ACTIVE_OK{_TE}","childAgents":["{_DIS_A}"],"tools":["{_DIS_T}","active_tool"]}}',
            _DEF_INSTR: f"{{@startAgentEnabled_pruned_agent_dir}}AG_DIR_LEAK{{@endAgentEnabled_pruned_agent_dir}}\n{{@startAgentEnabled_{_DIS_A}}}AG_DISP_LEAK{{@endAgentEnabled_{_DIS_A}}}\n{{@startToolEnabled_secret_tool_dir}}TL_DIR_LEAK{{@endToolEnabled_secret_tool_dir}}\n{_TS}KEEP_ACTIVE{_TE}\n",
            "agents/custom_entry/custom_entry.json": f'{{"displayName":"custom_entry","description{_TS}Extra{_TE}":"ok"}}',
        },
    )
    ws.build("out_d")
    static_out = (
        tmp_path / "out_d/agents/static_cond_agent/static_cond_agent.yaml"
    )
    assert _ry(static_out) == {"displayName": "Digital Static"}

    ws.build("out_v", ch=_VOICE)
    ov = tmp_path / "out_v"
    assert not (ov / "agents/static_cond_agent").exists()
    assert _rj(ov / _DEF_AGENT)["description"] == "Base ACTIVE_OK"
    instr = (ov / _DEF_INSTR).read_text("utf-8")
    assert "LEAK" not in instr
    assert "KEEP_ACTIVE" in instr
    assert (
        _rj(ov / "agents/custom_entry/custom_entry.json")["descriptionExtra"]
        == "ok"
    )


def test_yaml_dynamic_conditionals_outside_identity_fields(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _wf(
        ws,
        {
            "agents/yaml_desc_agent/yaml_desc_agent.yaml": f'displayName: YamlDescAgent\ndescription: "Base{_TS} INLINE_ACTIVE{_TE}{{@startToolEnabled_secret_tool_dir}} INLINE_LEAK{{@endToolEnabled_secret_tool_dir}}"\n{_TS}\nactiveBlock: kept\n{_TE}\n{{@startToolEnabled_{_DIS_T}}}\ndisabledBlock: leaked\n{{@endToolEnabled_{_DIS_T}}}\n',
            "tools/yaml_desc_tool/yaml_desc_tool.yaml": f'displayName: YamlDescTool\ndescription: "Tool{{@startAgentEnabled_custom_entry}} AGENT_ACTIVE{{@endAgentEnabled_custom_entry}}{{@startAgentEnabled_{_DIS_A}}} AGENT_LEAK{{@endAgentEnabled_{_DIS_A}}}"\n{{@startAgentEnabled_custom_entry}}\nagentActiveBlock: kept\n{{@endAgentEnabled_custom_entry}}\n{{@startAgentEnabled_pruned_agent_dir}}\nagentDisabledBlock: leaked\n{{@endAgentEnabled_pruned_agent_dir}}\n',
            "tools/indented_ok/indented_ok.yaml": f"  displayName: Indented Ok Tool\n  {_TS}\n  description: Uses active tool\n  parameters:\n    properties:\n      name: string\n  {_TE}\n",
            "tools/block_flow/block_flow.yaml": f"displayName: Block Flow Tool\n{_TS}\nparameters: {{properties: {{name: {{type: STRING}}}}}}\n{_TE}\n",
            "tools/root_flow/root_flow.yaml": f'{{\n  "displayName": "Root Flow Tool",\n{_TS}\n  "parameters": {{"properties": {{"name": {{"type": "STRING"}}}}}},\n{_TE}\n  "description": "Ok"\n}}\n',
            "tools/nested_param/nested_param.yaml": f"displayName: Nested Param Tool\nparameters:\n  {_TS}\n  name: active_param\n  {_TE}\n  {{@startToolEnabled_{_DIS_T}}}\n  name: secret_param\n  {{@endToolEnabled_{_DIS_T}}}\n",
        },
    )
    ws.build("out_v", ch=_VOICE)
    ov = tmp_path / "out_v"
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
    assert _ry(ov / "tools/indented_ok/indented_ok.yaml")["parameters"] == {
        "properties": {"name": "string"}
    }
    assert _ry(ov / "tools/block_flow/block_flow.yaml")["parameters"] == {
        "properties": {"name": {"type": "STRING"}}
    }
    assert _ry(ov / "tools/root_flow/root_flow.yaml")["parameters"] == {
        "properties": {"name": {"type": "STRING"}}
    }
    assert _ry(ov / "tools/nested_param/nested_param.yaml")["parameters"] == {
        "name": "active_param"
    }


def test_tool_subcontainer_identities_and_system_tool_non_collision(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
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
    _disable(
        ws,
        "disabled_tools",
        "oa_only_disabled",
        "ds_only_disabled",
        "ds_sub_disabled",
        "profile_1_oa_dyn",
        "end_session",
    )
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


def test_snake_case_agent_refs_and_transfer_rules_pruned(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _disable(ws, "disabled_agents", "snake_pruned_display")
    _wf(
        ws,
        {
            "agents/snake_pruned/snake_pruned.json": '{"display_name":"snake_pruned_display"}',
            "agents/snake_agent/snake_agent.json": (
                f'{{"display_name":"snake_agent_display","child_agents":["{_DIS_A}","snake_pruned_display","custom_entry"],'
                f'"transferRules":[{{"childAgent":"{_DIS_A}","condition":"a"}},{{"childAgent":"custom_entry","condition":"b"}}],'
                '"transfer_rules":[{"child_agent":"agents/pruned_agent_dir","condition":"c"},{"child_agent":"custom_entry","condition":"d"}]}'
            ),
        },
    )
    out = ws.build("out_snake", ch=_VOICE).out_dir
    cfg = _rj(out / "agents/snake_agent/snake_agent.json")
    assert cfg["child_agents"] == ["custom_entry"]
    assert cfg["transferRules"] == [
        {"childAgent": "custom_entry", "condition": "b"}
    ]
    assert cfg["transfer_rules"] == [
        {"child_agent": "custom_entry", "condition": "d"}
    ]
    assert not (out / "agents/snake_pruned").exists()


def test_scoped_conditionals_and_pruned_mentions(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _lexicon(
        ws,
        disabled_tool_ref="tools/secret_tool_dir",
        disabled_agent_ref="agents/pruned_agent_dir",
    )
    _wf(
        ws,
        {
            "agents/snake_agent/snake_agent.json": '{"display_name":"snake_agent_display"}',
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
    rep = ws.build("out_scoped", ch=_VOICE)
    inst = (rep.out_dir / "agents/snake_agent/instruction.txt").read_text(
        "utf-8"
    )
    assert all(s not in inst for s in ("HIDE_A", "HIDE_T"))
    assert all(s in inst for s in ("KEEP_A", "KEEP_T"))
    joined = "\n".join(rep.warnings)
    assert "mentions pruned agent agents/pruned_agent_dir" in joined
    assert "mentions pruned tool tools/secret_tool_dir" in joined


def test_root_manifests_ignored_while_nested_tools_manifests_kept(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("manifests/should_not_copy.txt", "root manifests ignored\n")
    ws.w("tools/manifests/manifests.json", {"displayName": "manifests_tool"})
    out = ws.build("out_manifests", ch=_VOICE).out_dir
    assert not (out / "manifests").exists()
    assert (out / "tools/manifests/manifests.json").is_file()


def test_yaml_inline_static_conditionals_allowed_and_dynamic_or_duplicate_identity_rejected(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    rel = "tools/static_inline/static_inline.yaml"
    ws.w(
        rel,
        f'displayName: "{_CH_DIG}static_ch{_CH_DIG_E}'
        '{@startProfile_profile_1}_ok{@endProfile_profile_1}"\n',
    )
    out = ws.build("out_static_inline", ch=_DIGITAL).out_dir
    assert _ry(out / rel)["displayName"] == "static_ch_ok"

    for case_name, yaml_body in (
        ("inline_agent_enabled", f'displayName: "{_AS}bad{_AE}"\n'),
        ("inline_tool_enabled", f'displayName: "{_TS}bad{_TE}"\n'),
        (
            "dup_display_name",
            "displayName: first\n@@profile.lexicon.dn_key@@: second\n",
        ),
    ):
        case_ws = _ws(tmp_path / case_name)
        _lexicon(case_ws, dn_key="display_name")
        case_ws.w("tools/bad_tool/bad_tool.yaml", yaml_body)
        with pytest.raises(BuildError):
            case_ws.build("out_bad", ch=_DIGITAL)


def test_yaml_dynamic_conditional_around_nameless_tool_container_allowed(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    rel = "tools/cond_tool/cond_tool.yaml"
    ws.w(
        rel,
        f"displayName: Cond Tool\n{_AS}\nopenApiTool:\n  url: https://example.com\n{_AE}\n",
    )
    rendered = _ry(ws.build("out_cond_tool", ch=_DIGITAL).out_dir / rel)
    assert rendered["displayName"] == "Cond Tool"
    assert rendered["openApiTool"]["url"] == "https://example.com"


def test_build_prunes_flat_tool_manifests_and_detects_flat_collisions(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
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

    ws.w("tools/kept_flat.json", {"displayName": "Duplicate Flat"})
    with pytest.raises(BuildError, match="Ambiguous tools identifier"):
        ws.build("out_flat_collision", ch=_DIGITAL)


_DUAL_PRUNE_CASES = [
    (
        _DIGITAL,
        {"disabled_agents": ["Dual Disabled"]},
        {
            "agents/dual_agent/dual_agent.json": '{"displayName":"Dual Disabled","display_name":"Dual Alias"}'
        },
        "agents/dual_agent",
        _DEF_DIR,
    ),
    (
        _DIGITAL,
        {"disabled_agents": ["Dual Disabled"]},
        {
            "agents/dual_agent/dual_agent.json": '{"display_name":"Dual Disabled","displayName":"Dual Alias"}'
        },
        "agents/dual_agent",
        _DEF_DIR,
    ),
    (
        _VOICE,
        {},
        {
            "tools/secret_tool_dir/secret_tool_dir.json": '{"displayName":"other_secret"}',
            "tools/sys_tool/sys_tool.json": '{"display_name":"SysTool","displayName":"","systemTool":{"name":"secret_tool_disabled"}}',
        },
        "tools/sys_tool",
        "tools/active_tool",
    ),
]


@pytest.mark.parametrize(
    ("channel", "policy_patch", "files", "removed_rel", "kept_rel"),
    _DUAL_PRUNE_CASES,
    ids=[
        "displayName_disabled",
        "display_name_disabled",
        "empty_last_sys_tool",
    ],
)
def test_dual_display_name_spellings_prune_disabled_resource(
    tmp_path: Path,
    channel: str,
    policy_patch: dict[str, list[str]],
    files: dict[str, str],
    removed_rel: str,
    kept_rel: str,
) -> None:
    ws = _ws(tmp_path)
    _wf(ws, files)
    if policy_patch:
        _patch_ch(ws, channel, **policy_patch)
    rep = ws.build("out_dual_disabled", ch=channel)
    assert not (rep.out_dir / removed_rel).exists()
    assert (rep.out_dir / kept_rel).is_dir()


_DUAL_COLLISION_CASES: list[tuple[str, dict[str, str], str]] = [
    (
        "agents",
        {
            "agents/agent_a/agent_a.json": '{"displayName":"SharedTitle","display_name":"UniqueA"}',
            "agents/agent_b/agent_b.json": '{"displayName":"SharedTitle"}',
        },
        "SharedTitle",
    ),
    (
        "tools",
        {
            "tools/sys_a/sys_a.json": '{"display_name":"SysTool","displayName":"","systemTool":{"name":"shared_sys"}}',
            "tools/sys_b/sys_b.json": '{"displayName":"shared_sys"}',
        },
        "shared_sys",
    ),
]


@pytest.mark.parametrize(
    ("collection", "files", "shared_id"),
    _DUAL_COLLISION_CASES,
    ids=["dual_agent_display_name", "empty_last_displayName_system_tool"],
)
def test_dual_display_name_spellings_detect_collisions(
    tmp_path: Path, collection: str, files: dict[str, str], shared_id: str
) -> None:
    ws = _ws(tmp_path)
    _wf(ws, files)
    _assert_ambiguous_build(
        ws, collection, shared_id, "out_dual_collision", _VOICE
    )


def test_tokenized_identity_key_duplicating_literal_key_prunes_first_id(
    tmp_path: Path,
) -> None:
    """Every occurrence of a duplicated identity key contributes its rendered id."""
    ws = _ws(tmp_path)
    _lexicon(ws, id_key="name", first_name="first_name")
    ws.w(
        "tools/dup_key_tool/dup_key_tool.json",
        '{"name":"@@profile.lexicon.first_name@@","@@profile.lexicon.id_key@@":"second_name"}',
    )
    _disable(ws, "disabled_tools", "first_name")
    rep = ws.build("out_dup_key", ch=_VOICE)
    assert not (rep.out_dir / "tools/dup_key_tool").exists()


def test_tokenized_identity_key_last_display_name_wins_over_system_tool(
    tmp_path: Path,
) -> None:
    """The last displayName spelling in file order governs systemTool fallback."""
    ws = _ws(tmp_path)
    _lexicon(ws, id_key="displayName")
    _wf(
        ws,
        {
            "tools/dup_key_tool/dup_key_tool.json": '{"displayName":"X","display_name":"","@@profile.lexicon.id_key@@":"Y","systemTool":{"name":"sys_disabled"}}',
            "tools/plain_sys/plain_sys.json": '{"systemTool":{"name":"sys_disabled"}}',
        },
    )
    _disable(ws, "disabled_tools", "sys_disabled")
    with pytest.raises(BuildError, match="Duplicate key 'displayName'"):
        ws.build("out_dup_key", ch=_VOICE)


def test_build_does_not_prune_flat_openapi_schema_as_a_tool(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _wf(
        ws,
        {
            "tools/api.yaml": "openapi: 3.0.0\ninfo:\n  title: Shared\n",
            "tools/search/search.json": '{"displayName":"search","openApiTool":{"url":"https://search.example.com","openApiSchema":"tools/api.yaml"}}',
            "tools/api_tool/api_tool.json": '{"displayName":"api"}',
        },
    )
    rep = ws.build("out_flat_schema", ch=_DIGITAL)
    assert (rep.out_dir / "tools/api.yaml").is_file()
    assert (rep.out_dir / "tools/api_tool/api_tool.json").is_file()


def test_unpruned_channel_skips_collision_checks_and_validates_staged_root(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    # Duplicate displayNames across folders and full/flat staged rootAgent refs
    # succeed on channels without disabled_agents / disabled_tools.
    _wf(
        ws,
        {
            "agents/dup_a/dup_a.json": '{"displayName":"Shared Agent"}',
            "agents/dup_b/dup_b.json": '{"displayName":"Shared Agent"}',
            "agents/flat_root.yaml": "displayName: Flat Root\n",
            "tools/t_dup_a/t_dup_a.json": '{"displayName":"Shared Tool"}',
            "tools/t_dup_b/t_dup_b.json": '{"displayName":"Shared Tool"}',
            "app.json": f'{{"name":"{_APP}","displayName":"Unpruned App","rootAgent":"{_APP}/agents/default_agent"}}',
        },
    )
    rep = ws.build("out_unpruned", ch=_DIGITAL)
    assert (
        _rj(rep.out_dir / "app.json")["rootAgent"]
        == f"{_APP}/agents/default_agent"
    )
    ws.w(
        "app.json",
        '{"displayName":"Unpruned App","rootAgent":"agents/flat_root"}',
    )
    rep_flat = ws.build("out_unpruned_flat", ch=_DIGITAL)
    assert _rj(rep_flat.out_dir / "app.json")["rootAgent"] == "agents/flat_root"
    # Nonexistent rootAgent fails closed even on unpruned channels.
    ws.w(
        "app.json",
        '{"displayName":"Unpruned App","rootAgent":"projects/other/locations/us/apps/a/agents/ext_root"}',
    )
    with pytest.raises(BuildError, match=r"does not match any staged agent"):
        ws.build("out_unpruned_missing_root", ch=_DIGITAL)
    # Dynamic conditionals inside identity fields still fail closed even when
    # the channel has no disabled lists.
    ws.w(
        "app.json", '{"displayName":"Unpruned App","rootAgent":"default_agent"}'
    )
    ws.w(
        "agents/dyn_bad/dyn_bad.json", f'{{"displayName":"{_TS}Illegal{_TE}"}}'
    )
    with pytest.raises(BuildError, match=_TID_ERR):
        ws.build("out_unpruned_dyn", ch=_DIGITAL)


_TS_HINT = r"only matches entries under 'tools/' \(not 'toolsets/'\)"
_UNMATCHED_CASES = [
    (
        "existing",
        {"disabled_agents": [_DIS_A, "typo_agent"]},
        r"disabled_agents.*unmatched.*agents/.*typo_agent",
    ),
    (
        "existing",
        {"disabled_tools": [_DIS_T, "typo_tool"]},
        r"disabled_tools.*unmatched.*tools/.*typo_tool",
    ),
    (
        "missing_agents_dir",
        {"disabled_agents": ["missing_agent"]},
        r"disabled_agents.*unmatched.*agents/.*missing_agent",
    ),
    (
        "missing_tools_dir",
        {"disabled_tools": ["missing_tool"]},
        r"disabled_tools.*unmatched.*tools/.*missing_tool",
    ),
    (
        "toolset_folder",
        {"disabled_tools": ["billing_toolset"]},
        rf"disabled_tools.*billing_toolset.*{_TS_HINT}",
    ),
    (
        "toolset_display",
        {"disabled_tools": ["Billing Toolset Display"]},
        rf"disabled_tools.*Billing Toolset Display.*{_TS_HINT}",
    ),
]


@pytest.mark.parametrize(("setup_kind", "patch", "err_match"), _UNMATCHED_CASES)
def test_unmatched_disabled_resources_fail_closed(
    tmp_path: Path, setup_kind: str, patch: dict[str, list[str]], err_match: str
) -> None:
    ws = _ws(tmp_path)
    if setup_kind == "missing_agents_dir":
        shutil.rmtree(ws.core / "agents")
    elif setup_kind == "missing_tools_dir":
        shutil.rmtree(ws.core / "tools")
    elif setup_kind in ("toolset_folder", "toolset_display"):
        ws.w(
            "toolsets/billing_toolset/billing_toolset.json",
            '{"displayName":"Billing Toolset Display"}',
        )
    _patch_ch(ws, **patch)
    with pytest.raises(BuildError, match=err_match):
        ws.build("out_unmatched", ch=_VOICE)


def test_manifest_pruned_records_canonical_folder_and_flat_stem_ids(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/flat_disabled.yaml",
        "displayName: Flat Disabled Display\nopenApiTool:\n  url: https://ex\n",
    )
    _disable(ws, "disabled_tools", "Flat Disabled Display")
    rep = ws.build("out_canon", ch=_VOICE)
    manifest = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    assert manifest.pruned.agents == ("pruned_agent_dir",)
    assert manifest.pruned.tools == ("flat_disabled", "secret_tool_dir")


def test_agent_toolsets_openapi_operation_ids_are_preserved(
    tmp_path: Path,
) -> None:
    """toolsets[].toolIds hold OpenAPI operationIds, not tools/ resources."""
    ws = _ws(tmp_path)
    toolsets = [
        {"toolset": "billing_ts", "toolIds": [_DIS_T]},
        {"toolset": "orders_ts", "tool_ids": [_DIS_T, "list"]},
    ]
    ws.w(_DEF_AGENT, {"displayName": "default_agent", "toolsets": toolsets})
    rep = ws.build("out_toolsets", ch=_VOICE)
    assert _rj(rep.out_dir / _DEF_AGENT)["toolsets"] == toolsets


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
def test_dangling_pruned_refs_fail_closed_across_rendered_configs(
    tmp_path: Path, rel_path: str, body: str, match: str
) -> None:
    ws = _ws(tmp_path)
    app_json = (
        f'{{"name":"{_APP}","displayName":"App","rootAgent":"default_agent"}}'
    )
    _wf(ws, {"app.json": app_json, rel_path: body})
    with pytest.raises(BuildError, match=match):
        ws.build("out_dangling", ch=_VOICE)


def test_pruned_channel_keeps_clean_yaml_verbatim_and_warns_inline_mentions(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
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
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    kinds = {e.kind for e in bm.provenance["evaluations/clean_eval.yaml"]}
    assert kinds == {ProvenanceKind.VERBATIM}
    joined = "\n".join(rep.warnings)
    assert f"{_DEF_AGENT} mentions pruned agent {_DIS_A}" in joined
    assert (
        f"agents/yaml_note/yaml_note.yaml mentions pruned tool {_DIS_T}"
        in joined
    )


def test_cross_app_resource_refs_are_not_over_pruned(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    other = f"{_APPS}/other_app"
    other_tool, other_agent = (
        f"{other}/tools/secret_tool_dir",
        f"{other}/agents/pruned_agent_dir",
    )
    same_tool = f"{_APP}/tools/secret_tool_dir"
    _wf(
        ws,
        {
            "app.json": f'{{"name":"{_APP}","displayName":"App","rootAgent":"default_agent"}}',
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
            "agents/default_agent/default_agent.json",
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
    tmp_path: Path, rel_path: str, body: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, body)
    with pytest.raises(BuildError, match=r"app config has no 'name'"):
        ws.build("out_no_app_name", ch="VOICE_TELEPHONY")


def test_url_with_disabled_segment_not_flagged(tmp_path: Path) -> None:
    ws, url = _ws(tmp_path), "https://api.example.com/tools/secret_tool_dir"
    ws.w("evaluations/e.json", f'{{"url":"{url}"}}')
    ws.w("evaluations/e.yaml", f"url: {url}\n")
    rep = ws.build("out_url", ch="VOICE_TELEPHONY")
    assert _rj(rep.out_dir / "evaluations/e.json")["url"] == url
    assert _ry(rep.out_dir / "evaluations/e.yaml")["url"] == url


def test_conditional_kept_provenance_tracks_only_kept_non_modality_branches(
    tmp_path: Path,
) -> None:
    ws, p = _ws(tmp_path), _DEF_DIR
    _wf(
        ws,
        {
            "environment.json": f'{{"some_key":"{_CH_DIG}digital_env{_CH_DIG_E}"}}',
            f"{p}/modality_only.txt": "{@startModality_AUDIO}\nSpoken line.\n{@endModality_AUDIO}\n",
            f"{p}/all_removed.txt": f"Always.\n{_CH_V}\n{{@startProfile_profile_1}}\nNested inside false.\n{{@endProfile_profile_1}}\n{_CH_VE}\n",
            f"{p}/kept_branch.txt": f"{_CH_DIG}\nDigital line.\n{_CH_DIG_E}\n",
            f"{p}/removed_cond.json": f'{{"note":"{_CH_V}@@profile.display_name@@{_CH_VE}"}}',
            f"{p}/kept_cond.json": f'{{"note":"{_CH_DIG}@@profile.display_name@@{_CH_DIG_E}"}}',
            f"{p}/removed_cond.yaml": f"base: ok\n{_CH_V}\nvoiceOnly: true\n{_CH_VE}\n",
            f"{p}/kept_cond.yaml": f"base: ok\n{_CH_DIG}\ndigitalOnly: true\n{_CH_DIG_E}\n",
        },
    )
    rep = ws.build("out_prov", ch=_DIGITAL)
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    pk = {r: {e.kind for e in es} for r, es in bm.provenance.items()}
    exp = {
        "environment.json": True,
        f"{p}/modality_only.txt": False,
        f"{p}/all_removed.txt": False,
        f"{p}/kept_branch.txt": True,
        f"{p}/removed_cond.json": False,
        f"{p}/kept_cond.json": True,
        f"{p}/removed_cond.yaml": False,
        f"{p}/kept_cond.yaml": True,
    }
    for rel, expect_kept in exp.items():
        assert (ProvenanceKind.CONDITIONAL_KEPT in pk[rel]) is expect_kept, rel
    assert ProvenanceKind.ENV in pk["environment.json"]
    assert ProvenanceKind.TOKEN not in pk[f"{p}/removed_cond.json"]
    assert ProvenanceKind.TOKEN in pk[f"{p}/kept_cond.json"]


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (f"{_DEF_DIR}/data.csv", f"col\n{_CH_DIG}val{_CH_DIG_E}\n"),
        (f"{_DEF_DIR}/raw_cond", f"{_CH_DIG}\nval\n{_CH_DIG_E}\n"),
        (f"{_DEF_DIR}/raw_prefixed", f"header\n{_CH_DIG}\nval\n{_CH_DIG_E}\n"),
    ],
)
def test_unrendered_files_reject_non_modality_conditionals(
    tmp_path: Path, rel_path: str, content: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, content)
    err = r"Unrendered conditional tag\(s\) in unrendered file"
    with pytest.raises(BuildError, match=err):
        ws.build("out_unrendered_cond", ch=_DIGITAL)


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (f"{_DEF_DIR}/modality.csv", f"col\n{_MOD_BLK}"),
        (f"{_DEF_DIR}/raw_modality", _MOD_BLK),
        (
            "tools/active_tool/python_function/python_code.py",
            f'TAG = "{_CH_DIG}verbatim{_CH_DIG_E}"\n',
        ),
    ],
)
def test_unrendered_files_preserve_modality_tags_and_python_files(
    tmp_path: Path, rel_path: str, content: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, content)
    rep = ws.build("out_unrendered_ok", ch=_DIGITAL)
    assert (rep.out_dir / rel_path).read_text("utf-8") == content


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
    tmp_path: Path, rel_path: str, content: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, content)
    with pytest.raises(BuildError):
        ws.build("out_malformed_cond", ch=_DIGITAL)


@pytest.mark.parametrize("ch", ["DIGITAL_APP", "VOICE_TELEPHONY"])
def test_lowercase_at_start_or_end_prose_ships_verbatim(
    tmp_path: Path, ch: str
) -> None:
    ws, prose = _ws(tmp_path), "Call the {@endpoint} helper and {@starter}.\n"
    for name in ("instruction.txt", "data.csv"):
        ws.w(f"agents/default_agent/{name}", prose)
    rep = ws.build("out_prose", ch=ch)
    for name in ("instruction.txt", "data.csv"):
        p = rep.out_dir / "agents/default_agent" / name
        assert p.read_text("utf-8") == prose


def test_flat_openapi_schema_with_conditionals_not_treated_as_tool(
    tmp_path: Path,
) -> None:
    schema_body = (
        'openapi: "3.0.3"\ninfo:\n  title: Shared\n'
        "{@startChannel_VOICE_TELEPHONY}\n"
        "servers:\n  - url: https://voice.example.com\n"
        "{@endChannel_VOICE_TELEPHONY}\n"
    )
    ws = _ws(tmp_path / "keep")
    ws.w("tools/api.yaml", schema_body)
    ws.w("tools/api_tool/api_tool.json", {"displayName": "api"})
    rep = ws.build("out_ok", ch="VOICE_TELEPHONY")
    assert (rep.out_dir / "tools/api.yaml").is_file()
    assert (rep.out_dir / "tools/api_tool/api_tool.json").is_file()

    ws2 = _ws(tmp_path / "unmatched")
    ws2.w("tools/api.yaml", schema_body)
    _disable(ws2, "disabled_tools", "api")
    with pytest.raises(BuildError, match=r"disabled_tools.*unmatched"):
        ws2.build("out_unmatched", ch=_VOICE)


def test_mcp_toolset_tool_overrides_preserved_when_standalone_tool_disabled(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    overrides = [{"tool": _DIS_T, "descriptionOverride": "MCP override"}]
    ws.w(
        "toolsets/mcp_server/mcp_server.json",
        f'{{"displayName":"mcp_server","mcpToolset":{{"serverAddress":"https://mcp.example.com/mcp/","toolOverrides":{json.dumps(overrides)}}}}}',
    )
    rep = ws.build("out_mcp", ch=_VOICE)
    ts = _rj(rep.out_dir / "toolsets/mcp_server/mcp_server.json")
    assert ts["mcpToolset"]["toolOverrides"] == overrides


def test_widget_tool_source_tool_name_dangling_ref_fails_closed(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/card_widget/card_widget.json",
        f'{{"displayName":"card_widget","widgetTool":{{"name":"card_widget","dataMapping":{{"sourceToolName":"{_DIS_T}"}}}}}}',
    )
    with pytest.raises(BuildError, match=rf"sourceToolName.*{_DIS_T}"):
        ws.build("out_widget", ch=_VOICE)


def test_tokenized_display_name_key_prevents_system_tool_identity_collision(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _lexicon(ws, dn_key="displayName")
    _wf(
        ws,
        {
            "tools/wrapped_end/wrapped_end.json": '{"@@profile.lexicon.dn_key@@":"Wrapped End Tool","systemTool":{"name":"end_session"}}',
            "tools/plain_end/plain_end.json": '{"systemTool":{"name":"end_session"}}',
        },
    )
    _disable(ws, "disabled_tools", "end_session")
    rep = ws.build("out_sys_tok", ch=_VOICE)
    assert (rep.out_dir / "tools/wrapped_end/wrapped_end.json").is_file()
    assert not (rep.out_dir / "tools/plain_end").exists()


def test_dynamic_conditional_in_nested_tool_container_key_rejected_even_when_false(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/sneaky/sneaky.json",
        f'{{"displayName":"sneaky","openApiTool":{{"{{@startToolEnabled_{_DIS_T}}}name{{@endToolEnabled_{_DIS_T}}}":"dyn_name"}}}}',
    )
    with pytest.raises(BuildError, match=_CID_ERR):
        ws.build("out_dyn_nested", ch=_VOICE)


def test_dynamic_sibling_identity_key_rejected_across_partial_truth_assignments(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    key = f"{_TS}displayName{_TE}{{@startToolEnabled_{_DIS_T}}}Suffix{{@endToolEnabled_{_DIS_T}}}"
    ws.w("tools/sneaky/sneaky.json", {key: "Mutated"})
    with pytest.raises(BuildError, match=_CID_ERR):
        ws.build("out_dyn_sibling", ch=_DIGITAL)


def test_tokenized_tool_container_and_nested_name_keys_matched_during_pruning(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _lexicon(ws, name_key="name", oa_key="openApiTool")
    _wf(
        ws,
        {
            "tools/tok_sub/tok_sub.json": '{"openApiTool":{"@@profile.lexicon.name_key@@":"tok_sub_disabled"}}',
            "tools/tok_container/tok_container.json": '{"@@profile.lexicon.oa_key@@":{"name":"tok_container_disabled"}}',
        },
    )
    _disable(ws, "disabled_tools", "tok_sub_disabled", "tok_container_disabled")
    rep = ws.build("out_tok_container", ch=_VOICE)
    assert not (rep.out_dir / "tools/tok_sub").exists()
    assert not (rep.out_dir / "tools/tok_container").exists()


def test_uppercase_config_extensions_enforced_for_pruning_and_identity_guards(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("tools/upper_dis/upper_dis.JSON", '{"displayName":"Upper Disabled"}')
    _disable(ws, "disabled_tools", "Upper Disabled")
    rep = ws.build("out_upper_prune", ch=_VOICE)
    assert not (rep.out_dir / "tools/upper_dis").exists()
    ws.w(
        "tools/upper_tool/upper_tool.JSON",
        f'{{"displayName":"{_TS}Evil{_TE}"}}',
    )
    with pytest.raises(BuildError, match=_CID_ERR):
        ws.build("out_upper_dyn", ch=_VOICE)


def test_env_json_pruned_list_entry_ignores_dead_tokenized_non_identity_key(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "environment.json",
        f'{{"tools":[{{"displayName":"{_DIS_T}","{_BAD_TOK}":"dead"}},{{"name":"active_tool","url":"{_CORE_TOK}"}}]}}',
    )
    rep = ws.build("out_env_list_key", ch=_VOICE)
    assert _rj(rep.out_dir / "environment.json")["tools"] == [_OK_TOOL]


def test_literal_double_at_in_text_file_not_marked_as_token_provenance(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(f"{_DEF_DIR}/notes.txt", "Use @@ as a delimiter.\n")
    rep = ws.build("out_lit_at", ch=_DIGITAL)
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    kinds = {e.kind for e in bm.provenance[f"{_DEF_DIR}/notes.txt"]}
    assert ProvenanceKind.TOKEN not in kinds
    assert ProvenanceKind.VERBATIM in kinds


@pytest.mark.parametrize("app_file", ["app.json", "app.yaml"])
def test_app_config_dynamic_display_name_preserves_app_resource_name(
    tmp_path: Path, app_file: str
) -> None:
    ws = _ws(tmp_path)
    app_name = f"{_APPS}/my_app"
    full_entry, dyn_title = (
        f"{app_name}/agents/custom_entry",
        f"{_TS}My App{_TE}",
    )
    if app_file == "app.yaml":
        (ws.core / "app.json").unlink()
        body = f'name: {app_name}\ndisplayName: "{dyn_title}"\nrootAgent: default_agent\n'
    else:
        body = f'{{"name":"{app_name}","displayName":"{dyn_title}","rootAgent":"default_agent"}}'
    ws.w(app_file, body)
    _patch_ch(ws, entry_agent=full_entry)
    rep = ws.build("out_app_dyn", ch=_VOICE)
    cfg = (_ry if app_file == "app.yaml" else _rj)(rep.out_dir / app_file)
    assert cfg["rootAgent"] == full_entry
    assert cfg["displayName"] == "My App"


def test_yaml_dual_display_name_with_dynamic_conditionals(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    base = "displayName: Dual Tool\ndisplay_name: Dual Alias\n"
    ok_rel = "tools/dual_ok/dual_ok.yaml"
    ws.w(ok_rel, f"{base}{_TS}\ndescription: Uses active tool\n{_TE}\n")
    rep = ws.build("out_dual_ok", ch=_VOICE)
    assert _ry(rep.out_dir / ok_rel)["description"] == "Uses active tool"

    ws.w(
        "tools/dual_bad/dual_bad.yaml",
        f"{base}{_TS}\ndisplay_name: Extra Alias\n{_TE}\n",
    )
    with pytest.raises(BuildError, match=_TID_ERR):
        ws.build("out_dual_bad", ch=_VOICE)


@pytest.mark.parametrize("col", ["agents", "tools"])
def test_non_directory_resource_collection_fails_with_build_error(
    tmp_path: Path, col: str
) -> None:
    ws = _ws(tmp_path)
    shutil.rmtree(ws.core / col)
    (ws.core / col).write_text("not a directory\n", "utf-8")
    with pytest.raises(BuildError, match=rf"disabled_{col}.*unmatched"):
        ws.build("out_non_dir", ch=_VOICE)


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
def test_conditional_app_name_aligns_pruning_and_dangling_checks(
    tmp_path: Path,
    app_file: str,
    app_body: str,
    expected_app: str,
    other_app: str,
) -> None:
    ws = _ws(tmp_path)
    if app_file != "app.json":
        (ws.core / "app.json").unlink()
    ws.w(app_file, app_body)
    same_tool = f"{expected_app}/tools/secret_tool_dir"
    cross_tool = f"{other_app}/tools/secret_tool_dir"
    entry = f"{expected_app}/agents/custom_entry"
    _patch_ch(ws, entry_agent=entry, disabled_tools=[same_tool])
    ws.w(
        _DEF_AGENT,
        {
            "displayName": "default_agent",
            "tools": [same_tool, cross_tool, "active_tool"],
        },
    )
    rep = ws.build("out_ok", ch=_VOICE)
    cfg = (_ry if app_file.endswith(".yaml") else _rj)(rep.out_dir / app_file)
    assert cfg["name"] == expected_app
    assert cfg["displayName"] == "Dyn"
    assert cfg["rootAgent"] == entry
    assert not (rep.out_dir / "tools/secret_tool_dir").exists()
    assert _rj(rep.out_dir / _DEF_AGENT)["tools"] == [cross_tool, "active_tool"]

    ws.w("evaluations/dangling.json", {"customRef": same_tool})
    with pytest.raises(BuildError, match=r"dangling\.json.*secret_tool_dir"):
        ws.build("out_fail", ch=_VOICE)


_FULL_TOOL_TAG = f"ToolEnabled_{_APP}/tools/secret_tool_dir"
_SIBLING_APP_KEY = (
    f"{_TS}na{_TE}{{@startAgentEnabled_custom_entry}}me"
    f"{{@endAgentEnabled_custom_entry}}{{@startToolEnabled_{_DIS_T}}}X"
    f"{{@endToolEnabled_{_DIS_T}}}"
)
_DYN_APP_NAME_CASES = {
    "inline_tool_json": (
        "app.json",
        f'{{"name":"{_APPS}/{_TS}dyn{_TE}","rootAgent":"default_agent"}}',
    ),
    "inline_agent_json": (
        "app.json",
        f'{{"name":"{_APPS}/{_AS}dyn{_AE}","rootAgent":"default_agent"}}',
    ),
    "full_tool_path_json": (
        "app.json",
        f'{{"name":"{_APPS}/{{@start{_FULL_TOOL_TAG}}}a{{@end{_FULL_TOOL_TAG}}}","rootAgent":"default_agent"}}',
    ),
    "dyn_key_json": (
        "app.json",
        f'{{"{_TS}name{_TE}":"{_APP}","rootAgent":"default_agent"}}',
    ),
    "block_yaml": (
        "app.yaml",
        f"{{@startToolEnabled_{_DIS_T}}}\nname: {_APPS}/f\n{{@endToolEnabled_{_DIS_T}}}\n{_TS}\nname: {_APPS}/t\n{_TE}\nrootAgent: default_agent\n",
    ),
    "full_tool_path_yaml": (
        "app.yaml",
        f"{{@start{_FULL_TOOL_TAG}}}\nname: {_APP}\n{{@end{_FULL_TOOL_TAG}}}\nrootAgent: default_agent\n",
    ),
    "inline_agent_yaml": (
        "app.yaml",
        f'name: "{_APPS}/{_AS}dyn{_AE}"\nrootAgent: default_agent\n',
    ),
    "sibling_dyn_key_yaml": (
        "app.yaml",
        f'"{_SIBLING_APP_KEY}": "{_APP}"\nrootAgent: default_agent\n',
    ),
}


@pytest.mark.parametrize("case", _DYN_APP_NAME_CASES)
def test_dynamic_conditionals_in_app_name_rejected(
    tmp_path: Path, case: str
) -> None:
    app_file, app_body = _DYN_APP_NAME_CASES[case]
    ws = _ws(tmp_path)
    if app_file != "app.json":
        (ws.core / "app.json").unlink()
    ws.w(app_file, app_body)
    with pytest.raises(BuildError, match=_CID_ERR):
        ws.build("out_dyn_app_name", ch=_VOICE)


def test_unpruned_root_agent_rejects_docs_only_dir_and_accepts_uppercase_ext(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path / "mixed")
    ws.w("agents/docs_only/README.md", "# Docs only\n")
    ws.w(
        "agents/upper_agent/upper_agent.JSON", '{"displayName":"Upper Display"}'
    )
    ws.w("agents/flat_upper.JSON", '{"displayName":"Flat Upper"}')
    ws.w("app.json", '{"displayName":"App","rootAgent":"docs_only"}')
    with pytest.raises(BuildError, match="does not match any staged agent"):
        ws.build("out_docs", ch=_DIGITAL)
    for root in ("upper_agent", "Upper Display", "flat_upper"):
        ws.w("app.json", f'{{"displayName":"App","rootAgent":"{root}"}}')
        rep = ws.build(f"out_{root.replace(' ', '_')}", ch=_DIGITAL)
        assert _rj(rep.out_dir / "app.json")["rootAgent"] == root

    ws_only = _ws(tmp_path / "only_docs")
    shutil.rmtree(ws_only.core / "agents")
    ws_only.w("agents/docs_only/README.md", "# Docs only\n")
    ws_only.w("app.json", '{"displayName":"App","rootAgent":"docs_only"}')
    with pytest.raises(BuildError, match="does not match any staged agent"):
        ws_only.build("out_only_docs", ch=_DIGITAL)


def test_arbitrary_payload_containers_allow_user_tool_and_agent_keys(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ok = (
        f'{{"displayName":"payload_eval","golden":{{"turns":[{{"steps":[{{"toolCall":{{"tool":"active_tool","args":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}}}}}},'
        f'{{"toolResponse":{{"tool":"active_tool","response":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}}}}}}]}}]}},'
        f'"mockedToolCall":{{"tool":"active_tool","expectedArgsPattern":{{"tool":"{_DIS_T}"}},"mockResponse":{{"agent":"{_DIS_A}"}}}},'
        f'"parameters":{{"type":"OBJECT","properties":{{"tool":{{"type":"STRING","default":"{_DIS_T}"}}}}}},'
        f'"sessionParameters":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}},"injectVariables":{{"tool":"{_DIS_T}","agent":"{_DIS_A}"}}}}'
    )
    ws.w("evaluations/payload_ok.json", ok)
    rep = ws.build("out_payload_ok", ch=_VOICE)
    assert _rj(rep.out_dir / "evaluations/payload_ok.json") == json.loads(ok)

    bad = ok.replace(
        '"toolCall":{"tool":"active_tool"', f'"toolCall":{{"tool":"{_DIS_T}"', 1
    )
    ws.w("evaluations/payload_ok.json", bad)
    with pytest.raises(BuildError, match=rf"toolCall\.tool.*{_DIS_T}"):
        ws.build("out_payload_bad", ch=_VOICE)


def test_environment_json_enforces_dangling_ref_and_app_name_scoping(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    same_app, other_app = f"{_APPS}/myapp", f"{_APPS}/other_app"
    same_tool = f"{same_app}/tools/secret_tool_dir"
    cross_tool = f"{other_app}/tools/secret_tool_dir"
    same_agent = f"{same_app}/agents/pruned_agent_dir"
    for env_body in (
        f'{{"tools":{{"{same_tool}":{{"url":"https://same"}}}}}}',
        f'{{"agents":{{"{same_agent}":{{"temp":0.1}}}}}}',
    ):
        ws.w("environment.json", env_body)
        with pytest.raises(BuildError, match=r"app config has no 'name'"):
            ws.build("out_env_no_name", ch=_VOICE)

    ws.w(
        "app.json",
        f'{{"name":"{same_app}","displayName":"Scoped","rootAgent":"default_agent"}}',
    )
    ws.w(
        "environment.json",
        f'{{"tools":{{"{same_tool}":{{"url":"https://same"}},"{cross_tool}":{{"url":"https://other"}},"active_tool":{{"url":"https://active"}}}}}}',
    )
    rep = ws.build("out_env_scoped", ch=_VOICE)
    assert _rj(rep.out_dir / "environment.json")["tools"] == {
        cross_tool: {"url": "https://other"},
        "active_tool": {"url": "https://active"},
    }


def test_environment_json_verbatim_and_pruning_without_overrides(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod()
    compact = (
        '{"agents":{"pruned_agent_display":{"t":1},"default_agent":{"t":2}}}'
    )
    ws.w("environment.json", compact)
    rep_dig = ws.build("out_env_verbatim", ch=_DIGITAL)
    env_dig = rep_dig.out_dir / "environment.json"
    assert env_dig.read_bytes() == compact.encode()
    bm_dig = BuildManifest.load_json(rep_dig.out_dir / BUILD_MANIFEST_FILENAME)
    dig_kinds = {e.kind for e in bm_dig.provenance["environment.json"]}
    assert dig_kinds == {ProvenanceKind.VERBATIM}
    rep_voice = ws.build("out_env_pruned", ch=_VOICE)
    env_v = _rj(rep_voice.out_dir / "environment.json")
    assert env_v == {"agents": {"default_agent": {"t": 2}}}
    bm_v = BuildManifest.load_json(rep_voice.out_dir / BUILD_MANIFEST_FILENAME)
    v_kinds = {e.kind for e in bm_v.provenance["environment.json"]}
    assert v_kinds == {ProvenanceKind.ENV}


def test_multiple_app_configs_reject_conflicting_names_and_allow_identical(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("app.json", f'{{"name":"{_APP}","rootAgent":"default_agent"}}')
    ws.w("app.yaml", f"name: {_APPS}/b\nrootAgent: default_agent\n")
    with pytest.raises(BuildError, match=r"conflicting 'name' values") as ei:
        ws.build("out_conflict", ch=_VOICE)
    assert "Conditional tag" not in str(ei.value)

    ws.w("app.yaml", f"name: {_APP}\nrootAgent: default_agent\n")
    rep = ws.build("out_same", ch=_VOICE)
    assert _rj(rep.out_dir / "app.json")["name"] == _APP
    assert _ry(rep.out_dir / "app.yaml")["name"] == _APP


@pytest.mark.parametrize(
    ("ch", "match"),
    [
        (_DIGITAL, "does not match any staged agent"),
        (_VOICE, "does not match any surviving agent"),
    ],
)
def test_non_mapping_agent_manifest_rejected_as_root_agent(
    tmp_path: Path, ch: str, match: str
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(_POLICY, lambda d: d["channels"][_VOICE].pop("entry_agent", None))
    ws.w("agents/listy/listy.yaml", "- a\n- b\n")
    ws.w("app.json", '{"displayName":"App","rootAgent":"listy"}')
    with pytest.raises(BuildError, match=match):
        ws.build("out_listy", ch=ch)


def test_non_mapping_agent_manifest_still_prunable_by_folder_name(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/listy/listy.yaml", "- a\n- b\n")
    _disable(ws, "disabled_agents", "listy")
    rep = ws.build("out_listy_pruned", ch=_VOICE)
    assert not (rep.out_dir / "agents/listy").exists()


def test_nested_openapi_schema_cannot_satisfy_root_agent(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/schema/schema.json", {"openapi": "3.0.3", "paths": {}})
    ws.w("app.json", {"rootAgent": "schema"})
    with pytest.raises(BuildError, match="does not match any staged agent"):
        ws.build("out_schema", ch=_DIGITAL)


def test_nested_openapi_schema_ignored_during_pruning(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w("tools/schema/schema.json", {"openapi": "3.0.3", "paths": {}})
    ws.w("tools/real_tool/real_tool.json", {"displayName": "schema"})
    _disable(ws, "disabled_tools", "schema")
    rep = ws.build("out_openapi_prune", ch=_VOICE)
    assert (rep.out_dir / "tools/schema/schema.json").is_file()
    assert not (rep.out_dir / "tools/real_tool").exists()
    ws.w("agents/schema/schema.json", {"openapi": "3.0.3", "paths": {}})
    _disable(ws, "disabled_agents", "schema")
    with pytest.raises(BuildError, match="unmatched entry"):
        ws.build("out_openapi_unmatched", ch=_VOICE)
