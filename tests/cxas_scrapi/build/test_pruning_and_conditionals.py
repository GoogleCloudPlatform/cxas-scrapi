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


def _ws(tmp_path: Path) -> _bf.BuildWorkspace:
    ws = _bf.make_build_workspace(tmp_path)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].update(
            disabled_agents=["pruned_agent_display"],
            disabled_tools=["secret_tool_disabled"],
        ),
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
    ws.w("agents/default_agent/instruction.txt", _COND_INSTRUCTION)

    rep_v = ws.build("out_v", ch="VOICE_TELEPHONY")
    assert not rep_v.warnings
    bv = (tmp_path / "out_v/agents/default_agent/instruction.txt").read_text(
        "utf-8"
    )
    expected = (
        "Voice mode for Profile One.",
        "Profile One voice fallback.",
        "Inline: P1",
    )
    excluded = ("Digital mode", "pruned_agent_display", "{@start")
    assert all(s in bv for s in expected)
    assert all(s not in bv for s in excluded)


def test_conditional_blocks_digital_channel_keeps_matching_blocks(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/instruction.txt", _COND_INSTRUCTION)

    rep_d = ws.build("out_d", profile="profile_2")
    assert not rep_d.warnings
    bd = (tmp_path / "out_d/agents/default_agent/instruction.txt").read_text(
        "utf-8"
    )
    expected = (
        "Digital mode for Profile Two.",
        "Call {@TOOL: secret_tool_disabled}.",
        "Inline: P2",
    )
    assert all(s in bd for s in expected)
    assert "Voice mode" not in bd


def test_root_agent_fallback_when_pruned_and_explicit_identity_block(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "app.json",
        {"displayName": "Fallback App", "rootAgent": "pruned_agent_display"},
    )
    ws.w(
        "global_instruction.txt", "HEADER\n@@profile.identity_block@@\nFOOTER\n"
    )
    ws.build("out", ch="VOICE_TELEPHONY")
    assert _rj(tmp_path / "out/app.json")["rootAgent"] == "custom_entry"
    gi = (tmp_path / "out/global_instruction.txt").read_text("utf-8")
    assert gi.startswith("HEADER\n# Profile: Profile One")
    assert gi.endswith("FOOTER\n")


_UNBALANCED_COND_ERR = "Unbalanced or mismatched conditional"
_UNKNOWN_COND_ERR = r"(?i)unknown conditional"


@pytest.mark.parametrize(
    ("content", "err"),
    [
        ("{@startProfile_profile_1}\nUnclosed.\n", "Unbalanced conditional"),
        ("{@endChannel_DIGITAL_APP}\n", _UNBALANCED_COND_ERR),
        (
            "{@startChannel_DIGITAL_APP}\n{@endProfile_profile_1}\n",
            _UNBALANCED_COND_ERR,
        ),
        (
            "{@startChannel_DIGITAL_APP}A{@startProfile_profile_1}B"
            "{@endChannel_DIGITAL_APP}C{@endProfile_profile_1}\n",
            "overlapping inline",
        ),
        (
            "{@startChannel_API}\n{@startProfile_profile_1}x\n{@endChannel_API}\n",
            "Unbalanced inline conditional",
        ),
        (
            "{@startBrand_profile_1}\nLeaked\n{@endBrand_profile_1}\n",
            _UNKNOWN_COND_ERR,
        ),
        (
            "Prefix {@startBrand_profile_1}Leaked{@endBrand_profile_1}\n",
            _UNKNOWN_COND_ERR,
        ),
        ("{@startRegion_EU}\nLeaked\n{@endRegion_EU}\n", _UNKNOWN_COND_ERR),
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
    (ws.core / "agents/pruned_agent_dir/pruned_agent_dir.json").unlink()
    ws.w(
        "agents/pruned_agent_dir/pruned_agent_dir.yaml",
        "displayName: pruned_agent_display\n",
    )
    (ws.core / "tools/secret_tool_dir/secret_tool_dir.json").unlink()
    ws.w(
        "tools/secret_tool_dir/secret_tool_dir.yml",
        "displayName: secret_tool_disabled\n",
    )
    ws.w(
        "agents/yaml_parent/yaml_parent.yaml",
        "displayName: yaml_parent\nchildAgents:\n  - pruned_agent_display\n"
        "  - displayName: pruned_agent_display\n  - default_agent\n"
        "tools:\n  - secret_tool_disabled\n  - active_tool\n",
    )
    ws.w(
        "agents/yaml_map_agent/yaml_map_agent.yml",
        "displayName: yaml_map_agent\ntools:\n"
        "  secret_tool_disabled:\n    enabled: true\n  active_tool:\n    enabled: true\n",
    )
    (ws.core / "app.json").unlink()
    ws.w("app.yaml", "displayName: YAML App\nrootAgent: pruned_agent_display\n")

    ws.build("out", ch="VOICE_TELEPHONY")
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
    pol_rel = "profiles/profile_1/channel_policy.yaml"
    for bad, err in (
        ("nonexistent_agent", "does not match any surviving agent"),
        ("pruned_agent_display", "cannot also be in disabled_agents"),
    ):
        ws.edit_m(
            pol_rel,
            lambda d, v=bad: d["channels"]["VOICE_TELEPHONY"].__setitem__(
                "entry_agent", v
            ),
        )
        with pytest.raises(BuildError, match=err):
            ws.build(f"out_{bad}", ch="VOICE_TELEPHONY")

    app_name = "projects/p/locations/l/apps/a"
    ws.w(
        "app.json",
        {
            "name": app_name,
            "displayName": "Sample App",
            "rootAgent": "default_agent",
        },
    )
    full = f"{app_name}/agents/custom_entry"
    ws.edit_m(
        pol_rel,
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", full
        ),
    )
    ws.build("out_full", ch="VOICE_TELEPHONY")
    assert _rj(tmp_path / "out_full/app.json")["rootAgent"] == full
    assert (
        _ry(tmp_path / "out_full/deployments/voice-telephony.yaml")[
            "entryAgent"
        ]
        == full
    )

    ws.edit_m(
        pol_rel, lambda d: d["channels"]["VOICE_TELEPHONY"].pop("entry_agent")
    )
    for ref in (
        "pruned_agent_dir",
        "agents/pruned_agent_dir",
        f"{app_name}/agents/pruned_agent_dir",
    ):
        ws.w(
            "app.json",
            {"name": app_name, "displayName": "App", "rootAgent": ref},
        )
        with pytest.raises(BuildError, match=r"(?i)rootAgent|entry_agent"):
            ws.build("out_pruned_root", ch="VOICE_TELEPHONY")


def test_scoped_resource_path_pruning_and_openapi_non_mutation(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    app_name = "projects/p/locations/l/apps/a"
    ws.w(
        "app.json",
        {
            "name": app_name,
            "displayName": "Sample App",
            "rootAgent": "default_agent",
        },
    )
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "childAgents": [
                "agents/pruned_agent_dir",
                f"{app_name}/agents/pruned_agent_dir",
                {"name": f"{app_name}/agents/pruned_agent_dir"},
                {"displayName": "pruned_agent_display"},
                "custom_entry",
            ],
            "tools": [
                "tools/secret_tool_dir",
                f"{app_name}/tools/secret_tool_dir",
                {"name": "tools/secret_tool_dir"},
                "active_tool",
            ],
            "metadata": {
                "tools": ["active_tool"],
                "childAgents": ["custom_entry"],
            },
        },
    )
    ws.w(
        "agents/yaml_agent/yaml_agent.yaml",
        f"displayName: yaml_agent\nchildAgents:\n"
        f"  - {app_name}/agents/pruned_agent_dir\n"
        "  - name: agents/pruned_agent_dir\n  - custom_entry\n"
        "tools:\n  - tools/secret_tool_dir\n  - active_tool\n",
    )
    ws.w(
        "tools/active_tool/open_api_tool/open_api_schema.yaml",
        'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@ API"\n'
        "tools:\n  - active_tool\n  - secret_tool_disabled\n",
    )
    ws.build("out", ch="VOICE_TELEPHONY")
    out = tmp_path / "out"
    ag = _rj(out / "agents/default_agent/default_agent.json")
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
    assert oa["tools"] == ["active_tool", "secret_tool_disabled"]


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
        "profiles/profile_1/identity.yaml",
        lambda d: d.__setitem__("display_name", "Nordic ÅÄÖ Bank"),
    )
    ws.w(
        "environment.json",
        {
            "agents": {
                "pruned_agent_dir": {"temp": 0.1},
                "pruned_agent_display": {"temp": 0.2},
                "default_agent": {"temp": 0.5},
            }
        },
    )
    ws.env_prod(
        overrides={
            "tools": {
                "secret_tool_disabled": {"endpoint": "https://leaked.local"},
                "active_tool": {"endpoint": "https://active.local"},
            },
            "agents": {
                "pruned_agent_display": {"reinjected": True},
                "default_agent": {"kept": True},
            },
        },
        app={"displayName": "From Env App"},
    )
    (ws.core / "app.json").unlink()
    ws.w("app.yaml", "# empty app config\n")

    ws.build("out2", ch="VOICE_TELEPHONY")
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


_BAD_TOK = "@@profile.urls.nonexistent_video@@"


_OK_TOOL = {"name": "active_tool", "url": _CORE_API_URL}


@pytest.mark.parametrize(
    ("env_json", "expected_tools"),
    [
        (
            {
                "tools": {
                    "active_tool": {"url": "@@routing.core_api@@"},
                    "secret_tool_disabled": {"url": _BAD_TOK},
                }
            },
            {"active_tool": {"url": _CORE_API_URL}},
        ),
        (
            {
                "@@env.tools_key@@": {
                    "active_tool": {"url": "@@routing.core_api@@"},
                    "secret_tool_disabled": {"url": _BAD_TOK},
                }
            },
            {"active_tool": {"url": _CORE_API_URL}},
        ),
        (
            {
                "tools": [
                    {"name": "active_tool", "url": "@@routing.core_api@@"},
                    {"displayName": "secret_tool_disabled", "url": _BAD_TOK},
                    "secret_tool_disabled",
                ]
            },
            [_OK_TOOL],
        ),
        (
            {
                "tools": [
                    {"displayName": _BAD_TOK, "name": "secret_tool_disabled"},
                    {"name": "active_tool", "url": "@@routing.core_api@@"},
                ]
            },
            [_OK_TOOL],
        ),
    ],
)
def test_env_json_disabled_entries_pruned_before_render(
    tmp_path: Path, env_json: dict[str, Any], expected_tools: Any
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(templates={"api": _API_TPL, "tools_key": "tools"})
    ws.w("environment.json", env_json)
    ws.build("out", ch="VOICE_TELEPHONY")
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
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].__setitem__("display_key", "displayName"),
    )
    ws.w(
        "agents/support_agent/support_agent.json",
        {"@@profile.lexicon.display_key@@": "@@profile.display_name@@ Support"},
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", "Profile One Support"
        ),
    )
    ws.build("out1", ch="VOICE_TELEPHONY")
    assert _rj(tmp_path / "out1/app.json")["rootAgent"] == "Profile One Support"
    assert (
        _rj(tmp_path / "out1/agents/support_agent/support_agent.json")[
            "displayName"
        ]
        == "Profile One Support"
    )


def test_configless_agent_folder_cannot_be_entry_agent(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws.core / "agents/empty_agent").mkdir()
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", "empty_agent"
        ),
    )
    with pytest.raises(BuildError, match="does not match any surviving agent"):
        ws.build("out_empty", ch="VOICE_TELEPHONY")


def _setup_exported_and_conditional_resources(ws: _WS) -> None:
    exp_ref = "projects/p/locations/l/apps/a/agents/exported_uuid_42"
    files: dict[str, str | dict[str, object]] = {
        "agents/billing_dir/billing_dir.json": {
            "displayName": "Billing",
            "name": exp_ref,
        },
        "agents/default_agent/default_agent.json": {
            "displayName": "default_agent",
            "childAgents": [exp_ref, "custom_entry"],
            "tools": ["@@routing.disabled_tool@@", "active_tool"],
        },
        "agents/yaml_tok_agent/yaml_tok_agent.yaml": (
            'displayName: yaml_tok_agent\ntools:\n  - "@@routing.disabled_tool@@"\n  - active_tool\n'
        ),
        "agents/cond_agent/cond_agent.yaml": (
            "{@startChannel_VOICE_TELEPHONY}\ndisplayName: Voice Cond Agent\n{@endChannel_VOICE_TELEPHONY}\n"
            "{@startChannel_DIGITAL_APP}\ndisplayName: Digital Cond Agent\n{@endChannel_DIGITAL_APP}\n"
        ),
        "agents/tok_agent/tok_agent.yaml": (
            '{@startChannel_DIGITAL_APP}\ndisplayName: "@@profile.display_name@@ DisabledAgent"\n'
            "{@endChannel_DIGITAL_APP}\n{@startChannel_VOICE_TELEPHONY}\ndisplayName: VoiceAgent\n{@endChannel_VOICE_TELEPHONY}\n"
        ),
        "tools/tok_tool/tok_tool.yaml": (
            '{@startChannel_DIGITAL_APP}\ndisplayName: "@@profile.display_name@@ DisabledTool"\n'
            "{@endChannel_DIGITAL_APP}\n{@startChannel_VOICE_TELEPHONY}\ndisplayName: VoiceTool\n{@endChannel_VOICE_TELEPHONY}\n"
        ),
    }
    for rel, body in files.items():
        ws.w(rel, body)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: (
            d["api_routing"].__setitem__(
                "disabled_tool", "secret_tool_disabled"
            ),
            d["channels"]["VOICE_TELEPHONY"].update(
                {
                    "entry_agent": "Voice Cond Agent",
                    "disabled_agents": [
                        "pruned_agent_display",
                        "exported_uuid_42",
                    ],
                }
            ),
            d["channels"]["DIGITAL_APP"].update(
                {
                    "disabled_agents": ["Profile One DisabledAgent"],
                    "disabled_tools": ["Profile One DisabledTool"],
                }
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
    ws.w(
        "tools/secret_tool_dir/secret_tool_dir.json",
        {"displayName": "@@routing.missing@@"},
    )
    ws.w(
        "agents/pruned_agent_dir/pruned_agent_dir.json",
        {"displayName": "@@routing.missing@@"},
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].update(
            {
                "disabled_agents": ["pruned_agent_dir"],
                "disabled_tools": ["secret_tool_dir"],
            }
        ),
    )
    ws.build("out_ign", ch="VOICE_TELEPHONY")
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
    _assert_ambiguous_build(
        ws, collection, shared_id, "out_dup", "VOICE_TELEPHONY"
    )


_TOOL_ENABLED_START = "{@startToolEnabled_active_tool}"
_TOOL_ENABLED_END = "{@endToolEnabled_active_tool}"
_AGENT_ENABLED_START = "{@startAgentEnabled_default_agent}"
_AGENT_ENABLED_END = "{@endAgentEnabled_default_agent}"
_COND_OR_ID_ERR = r"Conditional tag|identity"
_NOT_ALLOWED_ERR = "not allowed inside resource"
_TOOL_ENABLED_ID_ERR = r"ToolEnabled.*identity"
_AGENT_ENABLED_ID_ERR = r"AgentEnabled.*identity"
_SIBLING_DYN_KEY = (
    f"{_TOOL_ENABLED_START}display{_TOOL_ENABLED_END}"
    "{@startAgentEnabled_custom_entry}Name{@endAgentEnabled_custom_entry}"
    "{@startToolEnabled_secret_tool_disabled}Suffix{@endToolEnabled_secret_tool_disabled}"
)


_DYN_REJECT_CASES = [
    (
        "agents/c/c.json",
        json.dumps(
            {"displayName": f"{_TOOL_ENABLED_START}B{_TOOL_ENABLED_END}"}
        ),
        _TOOL_ENABLED_ID_ERR,
    ),
    (
        "agents/c/c.json",
        json.dumps(
            {
                "displayName": "V",
                "name": f"{_AGENT_ENABLED_START}b{_AGENT_ENABLED_END}",
            }
        ),
        _AGENT_ENABLED_ID_ERR,
    ),
    (
        "agents/c/c.yaml",
        f"{_TOOL_ENABLED_START}\ndisplayName: B\n{_TOOL_ENABLED_END}\n",
        _TOOL_ENABLED_ID_ERR,
    ),
    (
        "tools/c/c.yaml",
        f"{_AGENT_ENABLED_START}\ndisplayName: B\n{_AGENT_ENABLED_END}\n",
        _AGENT_ENABLED_ID_ERR,
    ),
    (
        "tools/i/i.yaml",
        f"  {_TOOL_ENABLED_START}\n  displayName: I\n  {_TOOL_ENABLED_END}\n  description: t\n",
        _NOT_ALLOWED_ERR,
    ),
    (
        "tools/b/b.yaml",
        f"displayName: |\n  {_TOOL_ENABLED_START}\n  N\n  {_TOOL_ENABLED_END}\n",
        _NOT_ALLOWED_ERR,
    ),
    (
        "tools/f/f.yaml",
        f'{{\n{_TOOL_ENABLED_START}\n  "displayName": "F",\n{_TOOL_ENABLED_END}\n  "description": "t"\n}}\n',
        _NOT_ALLOWED_ERR,
    ),
    (
        "tools/secret_tool_dir/secret_tool_dir.yaml",
        f"  {_TOOL_ENABLED_START}\n  displayName: secret_tool_disabled\n  {_TOOL_ENABLED_END}\n",
        _NOT_ALLOWED_ERR,
    ),
    (
        "tools/active_tool/active_tool.yaml",
        f"_b: &b\n  o: 1\n  {_TOOL_ENABLED_START}\n  displayName: secret_tool_disabled\n  {_TOOL_ENABLED_END}\n<<: *b\ndescription: Ok\n",
        _COND_OR_ID_ERR,
    ),
    (
        "tools/active_tool/active_tool.yaml",
        f"_b: &b\n  displayName: secret_tool_disabled\n{_TOOL_ENABLED_START}\n<<: *b\n{_TOOL_ENABLED_END}\ndescription: Ok\n",
        _COND_OR_ID_ERR,
    ),
    (
        "tools/active_tool/active_tool.yaml",
        f"{_TOOL_ENABLED_START}\n? displayName\n: secret_tool_disabled\n{_TOOL_ENABLED_END}\ndescription: Ok\n",
        _COND_OR_ID_ERR,
    ),
    (
        "tools/s/s.yaml",
        f"{_TOOL_ENABLED_START}\n_b: &b\n  displayName: secret_tool_disabled\n{_TOOL_ENABLED_END}\n{_TOOL_ENABLED_START}\n<<: *b\n{_TOOL_ENABLED_END}\ndescription: Ok\n",
        _COND_OR_ID_ERR,
    ),
    (
        "tools/n/n.yaml",
        f"displayName: N\n{_TOOL_ENABLED_START}\nname: null\n{_TOOL_ENABLED_END}\n",
        _COND_OR_ID_ERR,
    ),
    (
        "tools/t/t.yaml",
        f'displayName: B\n{_TOOL_ENABLED_START}\n"@@profile.lexicon.display_key@@": "A"\n{_TOOL_ENABLED_END}\n',
        _COND_OR_ID_ERR,
    ),
    ("tools/k/k.json", json.dumps({_SIBLING_DYN_KEY: "C"}), _COND_OR_ID_ERR),
    ("tools/k/k.yaml", f'"{_SIBLING_DYN_KEY}": "C"\n', _COND_OR_ID_ERR),
]


@pytest.mark.parametrize(("rel_path", "content", "match"), _DYN_REJECT_CASES)
def test_dynamic_identity_conditionals_rejected(
    tmp_path: Path, rel_path: str, content: str, match: str
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].__setitem__("display_key", "displayName"),
    )
    json_cp = (ws.core / rel_path).with_suffix(".json")
    if rel_path.endswith(".yaml") and json_cp.exists():
        json_cp.unlink()
    ws.w(rel_path, content)
    with pytest.raises(BuildError, match=match):
        ws.build("out", ch="VOICE_TELEPHONY")


def test_static_channel_conditional_identity_and_json_dynamic_conditionals(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_agents"].append(
            "static_voice_disabled"
        ),
    )
    files: dict[str, str | dict[str, object]] = {
        "agents/static_cond_agent/static_cond_agent.yaml": (
            'displayName: "{@startChannel_VOICE_TELEPHONY}static_voice_disabled'
            '{@endChannel_VOICE_TELEPHONY}{@startChannel_DIGITAL_APP}Digital Static{@endChannel_DIGITAL_APP}"\n'
        ),
        "agents/default_agent/default_agent.json": {
            "displayName": "default_agent",
            "description": (
                "Base{@startToolEnabled_secret_tool_dir} DIR_LEAK{@endToolEnabled_secret_tool_dir}"
                "{@startToolEnabled_secret_tool_disabled} DISP_LEAK{@endToolEnabled_secret_tool_disabled}"
                f"{_TOOL_ENABLED_START} ACTIVE_OK{_TOOL_ENABLED_END}"
            ),
            "childAgents": ["pruned_agent_display"],
            "tools": ["secret_tool_disabled", "active_tool"],
        },
        "agents/default_agent/instruction.txt": (
            "{@startAgentEnabled_pruned_agent_dir}AG_DIR_LEAK{@endAgentEnabled_pruned_agent_dir}\n"
            "{@startAgentEnabled_pruned_agent_display}AG_DISP_LEAK{@endAgentEnabled_pruned_agent_display}\n"
            "{@startToolEnabled_secret_tool_dir}TL_DIR_LEAK{@endToolEnabled_secret_tool_dir}\n"
            f"{_TOOL_ENABLED_START}KEEP_ACTIVE{_TOOL_ENABLED_END}\n"
        ),
        "agents/custom_entry/custom_entry.json": {
            "displayName": "custom_entry",
            f"description{_TOOL_ENABLED_START}Extra{_TOOL_ENABLED_END}": "ok",
        },
    }
    for rel, body in files.items():
        ws.w(rel, body)
    ws.build("out_d")
    assert _ry(
        tmp_path / "out_d/agents/static_cond_agent/static_cond_agent.yaml"
    ) == {"displayName": "Digital Static"}

    ws.build("out_v", ch="VOICE_TELEPHONY")
    ov = tmp_path / "out_v"
    assert not (ov / "agents/static_cond_agent").exists()
    assert (
        _rj(ov / "agents/default_agent/default_agent.json")["description"]
        == "Base ACTIVE_OK"
    )
    instr = (ov / "agents/default_agent/instruction.txt").read_text("utf-8")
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
    files: dict[str, str] = {
        "agents/yaml_desc_agent/yaml_desc_agent.yaml": (
            f'displayName: YamlDescAgent\ndescription: "Base{_TOOL_ENABLED_START} INLINE_ACTIVE{_TOOL_ENABLED_END}'
            '{@startToolEnabled_secret_tool_dir} INLINE_LEAK{@endToolEnabled_secret_tool_dir}"\n'
            f"{_TOOL_ENABLED_START}\nactiveBlock: kept\n{_TOOL_ENABLED_END}\n"
            "{@startToolEnabled_secret_tool_disabled}\ndisabledBlock: leaked\n{@endToolEnabled_secret_tool_disabled}\n"
        ),
        "tools/yaml_desc_tool/yaml_desc_tool.yaml": (
            'displayName: YamlDescTool\ndescription: "Tool{@startAgentEnabled_custom_entry} AGENT_ACTIVE'
            '{@endAgentEnabled_custom_entry}{@startAgentEnabled_pruned_agent_display} AGENT_LEAK{@endAgentEnabled_pruned_agent_display}"\n'
            "{@startAgentEnabled_custom_entry}\nagentActiveBlock: kept\n{@endAgentEnabled_custom_entry}\n"
            "{@startAgentEnabled_pruned_agent_dir}\nagentDisabledBlock: leaked\n{@endAgentEnabled_pruned_agent_dir}\n"
        ),
        "tools/indented_ok/indented_ok.yaml": (
            f"  displayName: Indented Ok Tool\n  {_TOOL_ENABLED_START}\n  description: Uses active tool\n"
            f"  parameters:\n    properties:\n      name: string\n  {_TOOL_ENABLED_END}\n"
        ),
        "tools/block_flow/block_flow.yaml": (
            f"displayName: Block Flow Tool\n{_TOOL_ENABLED_START}\nparameters: {{properties: {{name: {{type: STRING}}}}}}\n{_TOOL_ENABLED_END}\n"
        ),
        "tools/root_flow/root_flow.yaml": (
            f'{{\n  "displayName": "Root Flow Tool",\n{_TOOL_ENABLED_START}\n'
            f'  "parameters": {{"properties": {{"name": {{"type": "STRING"}}}}}},\n{_TOOL_ENABLED_END}\n  "description": "Ok"\n}}\n'
        ),
        "tools/nested_param/nested_param.yaml": (
            f"displayName: Nested Param Tool\nparameters:\n  {_TOOL_ENABLED_START}\n  name: active_param\n  {_TOOL_ENABLED_END}\n"
            "  {@startToolEnabled_secret_tool_disabled}\n  name: secret_param\n  {@endToolEnabled_secret_tool_disabled}\n"
        ),
    }
    for rel, body in files.items():
        ws.w(rel, body)
    ws.build("out_v", ch="VOICE_TELEPHONY")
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
    ws.w(
        "tools/oa_standalone/oa_standalone.json",
        {"openApiTool": {"name": "oa_only_disabled"}},
    )
    ws.w(
        "tools/ds_standalone/ds_standalone.json",
        {"dataStoreTool": {"name": "ds_only_disabled"}},
    )
    ws.w(
        "tools/ds_with_display/ds_with_display.json",
        {
            "displayName": "unrelated_display",
            "dataStoreTool": {"name": "ds_sub_disabled"},
        },
    )
    ws.w(
        "tools/oa_tokenized/oa_tokenized.yaml",
        "openApiTool:\n"
        '  name: "{@startChannel_VOICE_TELEPHONY}@@profile.profile_id@@_oa_dyn{@endChannel_VOICE_TELEPHONY}"\n',
    )
    ws.w(
        "tools/plain_end/plain_end.json",
        {"systemTool": {"name": "end_session"}},
    )
    ws.w(
        "tools/sys_wrapped/sys_wrapped.json",
        {
            "displayName": "keep_wrapped_end",
            "systemTool": {"name": "end_session"},
        },
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_tools"].extend(
            [
                "oa_only_disabled",
                "ds_only_disabled",
                "ds_sub_disabled",
                "profile_1_oa_dyn",
                "end_session",
            ]
        ),
    )

    ws.build("out_subcontainers", ch="VOICE_TELEPHONY")
    out = tmp_path / "out_subcontainers"
    assert not (out / "tools/oa_standalone").exists()
    assert not (out / "tools/ds_standalone").exists()
    assert not (out / "tools/ds_with_display").exists()
    assert not (out / "tools/oa_tokenized").exists()
    assert not (out / "tools/plain_end").exists()
    assert (out / "tools/sys_wrapped/sys_wrapped.json").is_file()


def test_snake_case_agent_refs_and_transfer_rules_pruned(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_agents"].append(
            "snake_pruned_display"
        ),
    )
    ws.w(
        "agents/snake_pruned/snake_pruned.json",
        {"display_name": "snake_pruned_display"},
    )
    ws.w(
        "agents/snake_agent/snake_agent.json",
        {
            "display_name": "snake_agent_display",
            "child_agents": [
                "pruned_agent_display",
                "snake_pruned_display",
                "custom_entry",
            ],
            "transferRules": [
                {"childAgent": "pruned_agent_display", "condition": "a"},
                {"childAgent": "custom_entry", "condition": "b"},
            ],
            "transfer_rules": [
                {"child_agent": "agents/pruned_agent_dir", "condition": "c"},
                {"child_agent": "custom_entry", "condition": "d"},
            ],
        },
    )

    ws.build("out_snake", ch="VOICE_TELEPHONY")
    out = tmp_path / "out_snake"

    snake_cfg = _rj(out / "agents/snake_agent/snake_agent.json")
    assert snake_cfg["child_agents"] == ["custom_entry"]
    assert snake_cfg["transferRules"] == [
        {"childAgent": "custom_entry", "condition": "b"}
    ]
    assert snake_cfg["transfer_rules"] == [
        {"child_agent": "custom_entry", "condition": "d"}
    ]
    assert not (out / "agents/snake_pruned").exists()


def test_scoped_conditionals_and_pruned_mentions(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].update(
            {
                "disabled_tool_ref": "tools/secret_tool_dir",
                "disabled_agent_ref": "agents/pruned_agent_dir",
            }
        ),
    )
    ws.w(
        "agents/snake_agent/snake_agent.json",
        {"display_name": "snake_agent_display"},
    )
    ws.w(
        "agents/snake_agent/instruction.txt",
        "{@startAgentEnabled_agents/pruned_agent_dir}HIDE_A{@endAgentEnabled_agents/pruned_agent_dir}\n"
        "{@startAgentEnabled_agents/default_agent}KEEP_A{@endAgentEnabled_agents/default_agent}\n"
        "{@startToolEnabled_tools/secret_tool_dir}HIDE_T{@endToolEnabled_tools/secret_tool_dir}\n"
        "{@startToolEnabled_tools/active_tool}KEEP_T{@endToolEnabled_tools/active_tool}\n"
        "Mention {@AGENT: @@profile.lexicon.disabled_agent_ref@@} and "
        "{@TOOL: @@profile.lexicon.disabled_tool_ref@@}.\n",
    )

    report = ws.build("out_scoped", ch="VOICE_TELEPHONY")
    out = tmp_path / "out_scoped"

    snake_inst = (out / "agents/snake_agent/instruction.txt").read_text("utf-8")
    assert all(s not in snake_inst for s in ("HIDE_A", "HIDE_T"))
    assert all(s in snake_inst for s in ("KEEP_A", "KEEP_T"))
    joined = "\n".join(report.warnings)
    assert "mentions pruned agent agents/pruned_agent_dir" in joined
    assert "mentions pruned tool tools/secret_tool_dir" in joined


def test_root_manifests_ignored_while_nested_tools_manifests_kept(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("manifests/should_not_copy.txt", "root manifests ignored\n")
    ws.w("tools/manifests/manifests.json", {"displayName": "manifests_tool"})

    out = ws.build("out_manifests", ch="VOICE_TELEPHONY").out_dir
    assert not (out / "manifests").exists()
    assert (out / "tools/manifests/manifests.json").is_file()


def test_yaml_inline_static_conditionals_allowed_and_dynamic_or_duplicate_identity_rejected(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/static_inline/static_inline.yaml",
        'displayName: "{@startChannel_DIGITAL_APP}static_ch{@endChannel_DIGITAL_APP}'
        '{@startProfile_profile_1}_ok{@endProfile_profile_1}"\n',
    )
    ws.build("out_static_inline", ch="DIGITAL_APP")
    assert (
        _ry(
            tmp_path
            / "out_static_inline/tools/static_inline/static_inline.yaml"
        )["displayName"]
        == "static_ch_ok"
    )

    for case_name, yaml_body in (
        (
            "inline_agent_enabled",
            'displayName: "{@startAgentEnabled_default_agent}bad{@endAgentEnabled_default_agent}"\n',
        ),
        (
            "inline_tool_enabled",
            'displayName: "{@startToolEnabled_active_tool}bad{@endToolEnabled_active_tool}"\n',
        ),
        (
            "dup_display_name",
            "displayName: first\n@@profile.lexicon.dn_key@@: second\n",
        ),
    ):
        case_ws = _ws(tmp_path / case_name)
        case_ws.edit_m(
            "profiles/profile_1/identity.yaml",
            lambda d: d["lexicon"].__setitem__("dn_key", "display_name"),
        )
        case_ws.w("tools/bad_tool/bad_tool.yaml", yaml_body)
        with pytest.raises(BuildError):
            case_ws.build("out_bad", ch="DIGITAL_APP")


def test_yaml_dynamic_conditional_around_nameless_tool_container_allowed(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/cond_tool/cond_tool.yaml",
        "displayName: Cond Tool\n"
        "{@startAgentEnabled_default_agent}\n"
        "openApiTool:\n"
        "  url: https://example.com\n"
        "{@endAgentEnabled_default_agent}\n",
    )
    out = ws.build("out_cond_tool", ch="DIGITAL_APP")
    rendered = _ry(out.out_dir / "tools/cond_tool/cond_tool.yaml")
    assert rendered["displayName"] == "Cond Tool"
    assert rendered["openApiTool"]["url"] == "https://example.com"


def test_build_prunes_flat_tool_manifests_and_detects_flat_collisions(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/disabled_flat.yaml",
        "displayName: Disabled Flat Tool\n"
        "openApiTool:\n  url: https://example.com\n",
    )
    ws.w(
        "tools/kept_flat.yml",
        'displayName: "@@profile.display_name@@ Flat"\n'
        "openApiTool:\n  url: https://example.com\n",
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: (
            d["channels"]["DIGITAL_APP"]
            .setdefault("disabled_tools", [])
            .append("Disabled Flat Tool")
        ),
    )
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "tools": ["active_tool", "disabled_flat", "kept_flat"],
        },
    )

    rep = ws.build("out_flat_prune", ch="DIGITAL_APP")
    assert not (rep.out_dir / "tools/disabled_flat.yaml").exists()
    assert (rep.out_dir / "tools/kept_flat.yml").is_file()
    assert _ry(rep.out_dir / "tools/kept_flat.yml")["displayName"] == (
        "Profile One Flat"
    )
    agent_cfg = _rj(rep.out_dir / "agents/default_agent/default_agent.json")
    assert "disabled_flat" not in agent_cfg["tools"]
    assert "kept_flat" in agent_cfg["tools"]

    # Ambiguous flat + flat stem collision raises BuildError
    ws.w("tools/kept_flat.json", {"displayName": "Duplicate Flat"})
    with pytest.raises(BuildError, match="Ambiguous tools identifier"):
        ws.build("out_flat_collision", ch="DIGITAL_APP")


@pytest.mark.parametrize(
    ("channel", "policy_patch", "files", "removed_rel", "kept_rel"),
    [
        (
            "DIGITAL_APP",
            {"disabled_agents": ["Dual Disabled"]},
            {
                "agents/dual_agent/dual_agent.json": {
                    "displayName": "Dual Disabled",
                    "display_name": "Dual Alias",
                }
            },
            "agents/dual_agent",
            "agents/default_agent",
        ),
        (
            "DIGITAL_APP",
            {"disabled_agents": ["Dual Disabled"]},
            {
                "agents/dual_agent/dual_agent.json": {
                    "display_name": "Dual Disabled",
                    "displayName": "Dual Alias",
                }
            },
            "agents/dual_agent",
            "agents/default_agent",
        ),
        (
            "VOICE_TELEPHONY",
            {},
            {
                "tools/secret_tool_dir/secret_tool_dir.json": {
                    "displayName": "other_secret"
                },
                "tools/sys_tool/sys_tool.json": {
                    "display_name": "SysTool",
                    "displayName": "",
                    "systemTool": {"name": "secret_tool_disabled"},
                },
            },
            "tools/sys_tool",
            "tools/active_tool",
        ),
    ],
    ids=[
        "displayName_disabled",
        "display_name_disabled",
        "empty_last_displayName_prunes_system_tool",
    ],
)
def test_dual_display_name_spellings_prune_disabled_resource(
    tmp_path: Path,
    channel: str,
    policy_patch: dict[str, list[str]],
    files: dict[str, dict[str, object]],
    removed_rel: str,
    kept_rel: str,
) -> None:
    ws = _ws(tmp_path)
    for rel, body in files.items():
        ws.w(rel, body)
    if policy_patch:
        ws.edit_m(
            "profiles/profile_1/channel_policy.yaml",
            lambda d: d["channels"][channel].update(policy_patch),
        )

    rep = ws.build("out_dual_disabled", ch=channel)

    assert not (rep.out_dir / removed_rel).exists()
    assert (rep.out_dir / kept_rel).is_dir()


@pytest.mark.parametrize(
    ("collection", "files", "shared_id"),
    [
        (
            "agents",
            {
                "agents/agent_a/agent_a.json": {
                    "displayName": "SharedTitle",
                    "display_name": "UniqueA",
                },
                "agents/agent_b/agent_b.json": {"displayName": "SharedTitle"},
            },
            "SharedTitle",
        ),
        (
            "tools",
            {
                "tools/sys_a/sys_a.json": {
                    "display_name": "SysTool",
                    "displayName": "",
                    "systemTool": {"name": "shared_sys"},
                },
                "tools/sys_b/sys_b.json": {"displayName": "shared_sys"},
            },
            "shared_sys",
        ),
    ],
    ids=["dual_agent_display_name", "empty_last_displayName_system_tool"],
)
def test_dual_display_name_spellings_detect_collisions(
    tmp_path: Path,
    collection: str,
    files: dict[str, dict[str, object]],
    shared_id: str,
) -> None:
    ws = _ws(tmp_path)
    for rel, body in files.items():
        ws.w(rel, body)
    _assert_ambiguous_build(
        ws, collection, shared_id, "out_dual_collision", "VOICE_TELEPHONY"
    )


def test_tokenized_identity_key_duplicating_literal_key_prunes_first_id(
    tmp_path: Path,
) -> None:
    """Every occurrence of a duplicated identity key contributes its rendered id."""
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].update(
            {"id_key": "name", "first_name": "first_name"}
        ),
    )
    ws.w(
        "tools/dup_key_tool/dup_key_tool.json",
        {
            "name": "@@profile.lexicon.first_name@@",
            "@@profile.lexicon.id_key@@": "second_name",
        },
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "disabled_tools", ["secret_tool_disabled", "first_name"]
        ),
    )

    rep = ws.build("out_dup_key", ch="VOICE_TELEPHONY")
    assert not (rep.out_dir / "tools/dup_key_tool").exists()


def test_tokenized_identity_key_last_display_name_wins_over_system_tool(
    tmp_path: Path,
) -> None:
    """The last displayName spelling in file order governs systemTool fallback."""
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].update({"id_key": "displayName"}),
    )
    ws.w(
        "tools/dup_key_tool/dup_key_tool.json",
        {
            "displayName": "X",
            "display_name": "",
            "@@profile.lexicon.id_key@@": "Y",
            "systemTool": {"name": "sys_disabled"},
        },
    )
    ws.w(
        "tools/plain_sys/plain_sys.json",
        {"systemTool": {"name": "sys_disabled"}},
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "disabled_tools", ["secret_tool_disabled", "sys_disabled"]
        ),
    )

    with pytest.raises(BuildError, match="Duplicate key 'displayName'"):
        ws.build("out_dup_key", ch="VOICE_TELEPHONY")


def test_build_does_not_prune_flat_openapi_schema_as_a_tool(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("tools/api.yaml", "openapi: 3.0.0\ninfo:\n  title: Shared\n")
    ws.w(
        "tools/search/search.json",
        {
            "displayName": "search",
            "openApiTool": {
                "url": "https://search.example.com",
                "openApiSchema": "tools/api.yaml",
            },
        },
    )
    ws.w("tools/api_tool/api_tool.json", {"displayName": "api"})

    rep = ws.build("out_flat_schema", ch="DIGITAL_APP")

    assert (rep.out_dir / "tools/api.yaml").is_file()
    assert (rep.out_dir / "tools/api_tool/api_tool.json").is_file()


def test_unpruned_channel_skips_collision_and_root_agent_survival_checks(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    # Duplicate displayNames across folders and a full-path rootAgent must
    # succeed on channels without disabled_agents / disabled_tools.
    ws.w("agents/dup_a/dup_a.json", {"displayName": "Shared Agent"})
    ws.w("agents/dup_b/dup_b.json", {"displayName": "Shared Agent"})
    ws.w("tools/t_dup_a/t_dup_a.json", {"displayName": "Shared Tool"})
    ws.w("tools/t_dup_b/t_dup_b.json", {"displayName": "Shared Tool"})
    ws.w(
        "app.json",
        {
            "displayName": "Unpruned App",
            "rootAgent": "projects/other/locations/us/apps/a/agents/ext_root",
        },
    )
    rep = ws.build("out_unpruned", ch="DIGITAL_APP")
    assert (
        _rj(rep.out_dir / "app.json")["rootAgent"]
        == "projects/other/locations/us/apps/a/agents/ext_root"
    )
    # Dynamic conditionals inside identity fields still fail closed even when
    # the channel has no disabled lists.
    ws.w(
        "agents/dyn_bad/dyn_bad.json",
        {"displayName": (f"{_TOOL_ENABLED_START}Illegal{_TOOL_ENABLED_END}")},
    )
    with pytest.raises(BuildError, match=_TOOL_ENABLED_ID_ERR):
        ws.build("out_unpruned_dyn", ch="DIGITAL_APP")


@pytest.mark.parametrize(
    ("setup_kind", "patch", "err_match"),
    [
        (
            "existing",
            {"disabled_agents": ["pruned_agent_display", "typo_agent"]},
            r"disabled_agents.*unmatched.*agents/.*typo_agent",
        ),
        (
            "existing",
            {"disabled_tools": ["secret_tool_disabled", "typo_tool"]},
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
            r"disabled_tools.*billing_toolset.*only matches entries under 'tools/' \(not 'toolsets/'\)",
        ),
        (
            "toolset_display",
            {"disabled_tools": ["Billing Toolset Display"]},
            r"disabled_tools.*Billing Toolset Display.*only matches entries under 'tools/' \(not 'toolsets/'\)",
        ),
    ],
)
def test_unmatched_disabled_resources_fail_closed(
    tmp_path: Path,
    setup_kind: str,
    patch: dict[str, list[str]],
    err_match: str,
) -> None:
    ws = _ws(tmp_path)
    if setup_kind == "missing_agents_dir":
        shutil.rmtree(ws.core / "agents")
    elif setup_kind == "missing_tools_dir":
        shutil.rmtree(ws.core / "tools")
    elif setup_kind in ("toolset_folder", "toolset_display"):
        ws.w(
            "toolsets/billing_toolset/billing_toolset.json",
            {"displayName": "Billing Toolset Display"},
        )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].update(patch),
    )
    with pytest.raises(BuildError, match=err_match):
        ws.build("out_unmatched", ch="VOICE_TELEPHONY")


def test_manifest_pruned_records_canonical_folder_and_flat_stem_ids(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/flat_disabled.yaml",
        "displayName: Flat Disabled Display\nopenApiTool:\n  url: https://ex\n",
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_tools"].append(
            "Flat Disabled Display"
        ),
    )
    rep = ws.build("out_canon", ch="VOICE_TELEPHONY")
    manifest = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    assert manifest.pruned.agents == ("pruned_agent_dir",)
    assert manifest.pruned.tools == ("flat_disabled", "secret_tool_dir")


def test_agent_toolsets_openapi_operation_ids_are_preserved(
    tmp_path: Path,
) -> None:
    """toolsets[].toolIds hold OpenAPI operationIds, not tools/ resources."""
    ws = _ws(tmp_path)
    toolsets = [
        {"toolset": "billing_ts", "toolIds": ["secret_tool_disabled"]},
        {"toolset": "orders_ts", "tool_ids": ["secret_tool_disabled", "list"]},
    ]
    ws.w(
        "agents/default_agent/default_agent.json",
        {"displayName": "default_agent", "toolsets": toolsets},
    )
    rep = ws.build("out_toolsets", ch="VOICE_TELEPHONY")
    ag = _rj(rep.out_dir / "agents/default_agent/default_agent.json")
    assert ag["toolsets"] == toolsets


_DANGLING_REF_CASES: list[tuple[str, str | dict[str, object], str]] = [
    (
        "evaluations/eval_tool.json",
        {
            "displayName": "eval_tool",
            "golden": {
                "turns": [
                    {"steps": [{"toolCall": {"tool": "secret_tool_disabled"}}]}
                ]
            },
        },
        r"evaluations/eval_tool\.json.*toolCall\.tool.*secret_tool_disabled",
    ),
    (
        "evaluations/eval_transfer.yaml",
        "displayName: eval_transfer\n"
        "golden:\n"
        "  turns:\n"
        "    - steps:\n"
        "        - agent_transfer:\n"
        "            target_agent: pruned_agent_display\n",
        r"evaluations/eval_transfer\.yaml.*target_agent.*pruned_agent_display",
    ),
    (
        "examples/ex_entry.json",
        {"displayName": "ex_entry", "entryAgent": "pruned_agent_display"},
        r"examples/ex_entry\.json.*entryAgent.*pruned_agent_display",
    ),
    (
        "examples/ex_entry.yaml",
        "displayName: ex_entry\nentry_agent: agents/pruned_agent_dir\n",
        r"examples/ex_entry\.yaml.*entry_agent.*agents/pruned_agent_dir",
    ),
    (
        "tools/delegate/delegate.json",
        {
            "displayName": "delegate",
            "agentTool": {"rootAgent": "agents/pruned_agent_dir"},
        },
        r"tools/delegate/delegate\.json.*agentTool\.rootAgent.*agents/pruned_agent_dir",
    ),
    (
        "tools/delegate_y/delegate_y.yaml",
        "displayName: delegate_y\nagent_tool:\n  root_agent: pruned_agent_dir\n",
        r"tools/delegate_y/delegate_y\.yaml.*agent_tool\.root_agent.*pruned_agent_dir",
    ),
    (
        "evaluations/eval_qualified.yaml",
        "displayName: eval_qualified\n"
        "customRef: projects/p/locations/l/apps/a/tools/secret_tool_dir\n",
        r"evaluations/eval_qualified\.yaml.*customRef.*secret_tool_dir",
    ),
]


@pytest.mark.parametrize(("rel_path", "body", "match"), _DANGLING_REF_CASES)
def test_dangling_pruned_refs_fail_closed_across_rendered_configs(
    tmp_path: Path,
    rel_path: str,
    body: str | dict[str, object],
    match: str,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "app.json",
        {
            "name": "projects/p/locations/l/apps/a",
            "displayName": "Sample App",
            "rootAgent": "default_agent",
        },
    )
    ws.w(rel_path, body)
    with pytest.raises(BuildError, match=match):
        ws.build("out_dangling", ch="VOICE_TELEPHONY")


def test_pruned_channel_keeps_clean_yaml_verbatim_and_warns_inline_mentions(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    clean_eval = "# Keep comments untouched\ndisplayName: clean_eval\ntoolCall:\n  tool: active_tool\n"
    ws.w("evaluations/clean_eval.yaml", clean_eval)
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "instruction": "Delegate to {@AGENT: pruned_agent_display}.",
        },
    )
    ws.w(
        "agents/yaml_note/yaml_note.yaml",
        'displayName: yaml_note\ninstruction: "Avoid {@TOOL: secret_tool_disabled}."\n',
    )
    rep = ws.build("out_inline_warn", ch="VOICE_TELEPHONY")
    assert (rep.out_dir / "evaluations/clean_eval.yaml").read_text(
        "utf-8"
    ) == clean_eval
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    assert {e.kind for e in bm.provenance["evaluations/clean_eval.yaml"]} == {
        ProvenanceKind.VERBATIM
    }
    joined = "\n".join(rep.warnings)
    assert (
        "agents/default_agent/default_agent.json mentions pruned agent pruned_agent_display"
        in joined
    )
    assert (
        "agents/yaml_note/yaml_note.yaml mentions pruned tool secret_tool_disabled"
        in joined
    )


def test_cross_app_resource_refs_are_not_over_pruned(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    app = "projects/p/locations/l/apps/a"
    other = "projects/p/locations/l/apps/other_app"
    other_tool = f"{other}/tools/secret_tool_dir"
    other_agent = f"{other}/agents/pruned_agent_dir"
    same_tool = f"{app}/tools/secret_tool_dir"
    ws.w(
        "app.json",
        f'{{"name":"{app}","displayName":"App","rootAgent":"default_agent"}}',
    )
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "childAgents": [other_agent, "custom_entry"],
            "tools": [other_tool, same_tool, "active_tool"],
        },
    )
    ws.w(
        "agents/default_agent/instruction.txt",
        f"Cross-app ref {{@TOOL: {other_tool}}} and {{@AGENT: {other_agent}}}.\n",
    )
    ws.w(
        "tools/ext_delegate/ext_delegate.json",
        f'{{"displayName":"ext_delegate","agentTool":{{"rootAgent":"{other_agent}"}}}}',
    )
    rep = ws.build("out_cross_app", ch="VOICE_TELEPHONY")
    assert not rep.warnings
    ag = _rj(rep.out_dir / "agents/default_agent/default_agent.json")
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
    ws = _ws(tmp_path)
    ws.w(
        "environment.json",
        {
            "some_key": "{@startChannel_DIGITAL_APP}digital_env{@endChannel_DIGITAL_APP}"
        },
    )
    ws.w(
        "agents/default_agent/modality_only.txt",
        "{@startModality_AUDIO}\nSpoken line.\n{@endModality_AUDIO}\n",
    )
    ws.w(
        "agents/default_agent/all_removed.txt",
        "Always.\n"
        "{@startChannel_VOICE_TELEPHONY}\n"
        "{@startProfile_profile_1}\nNested inside false.\n{@endProfile_profile_1}\n"
        "{@endChannel_VOICE_TELEPHONY}\n",
    )
    ws.w(
        "agents/default_agent/kept_branch.txt",
        "{@startChannel_DIGITAL_APP}\nDigital line.\n{@endChannel_DIGITAL_APP}\n",
    )
    ws.w(
        "agents/default_agent/removed_cond.json",
        {
            "note": "{@startChannel_VOICE_TELEPHONY}@@profile.display_name@@{@endChannel_VOICE_TELEPHONY}"
        },
    )
    ws.w(
        "agents/default_agent/kept_cond.json",
        {
            "note": "{@startChannel_DIGITAL_APP}@@profile.display_name@@{@endChannel_DIGITAL_APP}"
        },
    )
    ws.w(
        "agents/default_agent/removed_cond.yaml",
        "base: ok\n{@startChannel_VOICE_TELEPHONY}\nvoiceOnly: true\n{@endChannel_VOICE_TELEPHONY}\n",
    )
    ws.w(
        "agents/default_agent/kept_cond.yaml",
        "base: ok\n{@startChannel_DIGITAL_APP}\ndigitalOnly: true\n{@endChannel_DIGITAL_APP}\n",
    )
    rep = ws.build("out_prov", ch="DIGITAL_APP")
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    prov_kinds = {
        rel: {e.kind for e in entries} for rel, entries in bm.provenance.items()
    }

    expected_kept = {
        "environment.json": True,
        "agents/default_agent/modality_only.txt": False,
        "agents/default_agent/all_removed.txt": False,
        "agents/default_agent/kept_branch.txt": True,
        "agents/default_agent/removed_cond.json": False,
        "agents/default_agent/kept_cond.json": True,
        "agents/default_agent/removed_cond.yaml": False,
        "agents/default_agent/kept_cond.yaml": True,
    }
    for rel, expect_kept in expected_kept.items():
        assert (ProvenanceKind.CONDITIONAL_KEPT in prov_kinds[rel]) is (
            expect_kept
        ), rel
    assert ProvenanceKind.ENV in prov_kinds["environment.json"]
    assert (
        ProvenanceKind.TOKEN
        not in prov_kinds["agents/default_agent/removed_cond.json"]
    )
    assert (
        ProvenanceKind.TOKEN
        in prov_kinds["agents/default_agent/kept_cond.json"]
    )


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (
            "agents/default_agent/data.csv",
            "col\n{@startChannel_DIGITAL_APP}val{@endChannel_DIGITAL_APP}\n",
        ),
        (
            "agents/default_agent/raw_cond",
            "{@startChannel_DIGITAL_APP}\nval\n{@endChannel_DIGITAL_APP}\n",
        ),
        (
            "agents/default_agent/raw_prefixed",
            "header\n{@startChannel_DIGITAL_APP}\nval\n{@endChannel_DIGITAL_APP}\n",
        ),
    ],
)
def test_unrendered_files_reject_non_modality_conditionals(
    tmp_path: Path, rel_path: str, content: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, content)
    with pytest.raises(
        BuildError,
        match=r"Unrendered conditional tag\(s\) in unrendered file",
    ):
        ws.build("out_unrendered_cond", ch="DIGITAL_APP")


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (
            "agents/default_agent/modality.csv",
            "col\n{@startModality_AUDIO}\nval\n{@endModality_AUDIO}\n",
        ),
        (
            "agents/default_agent/raw_modality",
            "{@startModality_AUDIO}\nval\n{@endModality_AUDIO}\n",
        ),
        (
            "tools/active_tool/python_function/python_code.py",
            'TAG = "{@startChannel_DIGITAL_APP}verbatim{@endChannel_DIGITAL_APP}"\n',
        ),
    ],
)
def test_unrendered_files_preserve_modality_tags_and_python_files(
    tmp_path: Path, rel_path: str, content: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, content)
    rep = ws.build("out_unrendered_ok", ch="DIGITAL_APP")
    assert (rep.out_dir / rel_path).read_text("utf-8") == content


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (
            "agents/default_agent/instruction.txt",
            "{@startChannel_}leaked{@endChannel_}\n",
        ),
        (
            "agents/default_agent/instruction.txt",
            "{@startChannel_DIGITAL_APP\nleaked\n",
        ),
        (
            "agents/default_agent/instruction.txt",
            "{@startChannel DIGITAL_APP}leaked{@endChannel DIGITAL_APP}\n",
        ),
        (
            "agents/default_agent/instruction.txt",
            "{@start_DIGITAL_APP}leaked{@end_DIGITAL_APP}\n",
        ),
        (
            "agents/default_agent/instruction.txt",
            "{@startModality_}\nleaked\n{@endModality_}\n",
        ),
        (
            "agents/default_agent/instruction.txt",
            "{@startModality_AUDIO\nleaked\n",
        ),
        (
            "agents/default_agent/data.csv",
            "col\n{@startChannel_}x{@endChannel_}\n",
        ),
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
        ws.build("out_malformed_cond", ch="DIGITAL_APP")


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
    ws2.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_tools"].append(
            "api"
        ),
    )
    with pytest.raises(BuildError, match=r"disabled_tools.*unmatched"):
        ws2.build("out_unmatched", ch="VOICE_TELEPHONY")


def test_mcp_toolset_tool_overrides_preserved_when_standalone_tool_disabled(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    overrides = [
        {"tool": "secret_tool_disabled", "descriptionOverride": "MCP override"}
    ]
    ws.w(
        "toolsets/mcp_server/mcp_server.json",
        {
            "displayName": "mcp_server",
            "mcpToolset": {
                "serverAddress": "https://mcp.example.com/mcp/",
                "toolOverrides": overrides,
            },
        },
    )
    rep = ws.build("out_mcp", ch="VOICE_TELEPHONY")
    ts = _rj(rep.out_dir / "toolsets/mcp_server/mcp_server.json")
    assert ts["mcpToolset"]["toolOverrides"] == overrides


def test_widget_tool_source_tool_name_dangling_ref_fails_closed(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/card_widget/card_widget.json",
        {
            "displayName": "card_widget",
            "widgetTool": {
                "name": "card_widget",
                "dataMapping": {"sourceToolName": "secret_tool_disabled"},
            },
        },
    )
    with pytest.raises(
        BuildError, match=r"sourceToolName.*secret_tool_disabled"
    ):
        ws.build("out_widget", ch="VOICE_TELEPHONY")


def test_tokenized_display_name_key_prevents_system_tool_identity_collision(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].__setitem__("dn_key", "displayName"),
    )
    ws.w(
        "tools/wrapped_end/wrapped_end.json",
        {
            "@@profile.lexicon.dn_key@@": "Wrapped End Tool",
            "systemTool": {"name": "end_session"},
        },
    )
    ws.w(
        "tools/plain_end/plain_end.json",
        {"systemTool": {"name": "end_session"}},
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_tools"].append(
            "end_session"
        ),
    )
    rep = ws.build("out_sys_tok", ch="VOICE_TELEPHONY")
    assert (rep.out_dir / "tools/wrapped_end/wrapped_end.json").is_file()
    assert not (rep.out_dir / "tools/plain_end").exists()


def test_dynamic_conditional_in_nested_tool_container_key_rejected_even_when_false(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/sneaky/sneaky.json",
        {
            "displayName": "sneaky",
            "openApiTool": {
                "{@startToolEnabled_secret_tool_disabled}name"
                "{@endToolEnabled_secret_tool_disabled}": "dyn_name"
            },
        },
    )
    with pytest.raises(BuildError, match=_COND_OR_ID_ERR):
        ws.build("out_dyn_nested", ch="VOICE_TELEPHONY")


def test_dynamic_sibling_identity_key_rejected_across_partial_truth_assignments(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    key = (
        f"{_TOOL_ENABLED_START}displayName{_TOOL_ENABLED_END}"
        "{@startToolEnabled_secret_tool_disabled}Suffix"
        "{@endToolEnabled_secret_tool_disabled}"
    )
    ws.w("tools/sneaky/sneaky.json", {key: "Mutated"})
    with pytest.raises(BuildError, match=_COND_OR_ID_ERR):
        ws.build("out_dyn_sibling", ch="DIGITAL_APP")


def test_tokenized_tool_container_and_nested_name_keys_matched_during_pruning(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].update(
            {"name_key": "name", "oa_key": "openApiTool"}
        ),
    )
    ws.w(
        "tools/tok_sub/tok_sub.json",
        {"openApiTool": {"@@profile.lexicon.name_key@@": "tok_sub_disabled"}},
    )
    ws.w(
        "tools/tok_container/tok_container.json",
        {"@@profile.lexicon.oa_key@@": {"name": "tok_container_disabled"}},
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_tools"].extend(
            ["tok_sub_disabled", "tok_container_disabled"]
        ),
    )
    rep = ws.build("out_tok_container", ch="VOICE_TELEPHONY")
    assert not (rep.out_dir / "tools/tok_sub").exists()
    assert not (rep.out_dir / "tools/tok_container").exists()


def test_uppercase_config_extensions_enforced_for_pruning_and_identity_guards(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/upper_tool/upper_tool.JSON",
        json.dumps(
            {"displayName": (f"{_TOOL_ENABLED_START}Evil{_TOOL_ENABLED_END}")}
        ),
    )
    with pytest.raises(BuildError, match=_COND_OR_ID_ERR):
        ws.build("out_upper_dyn", ch="VOICE_TELEPHONY")


def test_env_json_pruned_list_entry_ignores_dead_tokenized_non_identity_key(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "environment.json",
        {
            "tools": [
                {"displayName": "secret_tool_disabled", _BAD_TOK: "dead"},
                {"name": "active_tool", "url": "@@routing.core_api@@"},
            ]
        },
    )
    rep = ws.build("out_env_list_key", ch="VOICE_TELEPHONY")
    assert _rj(rep.out_dir / "environment.json")["tools"] == [_OK_TOOL]


def test_literal_double_at_in_text_file_not_marked_as_token_provenance(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/notes.txt", "Use @@ as a delimiter.\n")
    rep = ws.build("out_lit_at", ch="DIGITAL_APP")
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    kinds = {e.kind for e in bm.provenance["agents/default_agent/notes.txt"]}
    assert ProvenanceKind.TOKEN not in kinds
    assert ProvenanceKind.VERBATIM in kinds


@pytest.mark.parametrize("app_file", ["app.json", "app.yaml"])
def test_app_config_dynamic_display_name_preserves_app_resource_name(
    tmp_path: Path, app_file: str
) -> None:
    ws = _ws(tmp_path)
    app_name = "projects/p/locations/l/apps/my_app"
    full_entry = f"{app_name}/agents/custom_entry"
    dyn_title = f"{_TOOL_ENABLED_START}My App{_TOOL_ENABLED_END}"
    if app_file == "app.yaml":
        (ws.core / "app.json").unlink()
        ws.w(
            app_file,
            f'name: {app_name}\ndisplayName: "{dyn_title}"\nrootAgent: default_agent\n',
        )
    else:
        ws.w(
            app_file,
            {
                "name": app_name,
                "displayName": dyn_title,
                "rootAgent": "default_agent",
            },
        )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", full_entry
        ),
    )
    rep = ws.build("out_app_dyn", ch="VOICE_TELEPHONY")
    reader = _ry if app_file == "app.yaml" else _rj
    cfg = reader(rep.out_dir / app_file)
    assert cfg["rootAgent"] == full_entry
    assert cfg["displayName"] == "My App"


def test_yaml_dual_display_name_with_dynamic_conditionals(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    base = "displayName: Dual Tool\ndisplay_name: Dual Alias\n"
    ws.w(
        "tools/dual_ok/dual_ok.yaml",
        f"{base}{_TOOL_ENABLED_START}\ndescription: Uses active tool\n{_TOOL_ENABLED_END}\n",
    )
    rep = ws.build("out_dual_ok", ch="VOICE_TELEPHONY")
    assert (
        _ry(rep.out_dir / "tools/dual_ok/dual_ok.yaml")["description"]
        == "Uses active tool"
    )

    ws.w(
        "tools/dual_bad/dual_bad.yaml",
        f"{base}{_TOOL_ENABLED_START}\ndisplay_name: Extra Alias\n{_TOOL_ENABLED_END}\n",
    )
    with pytest.raises(BuildError, match=_TOOL_ENABLED_ID_ERR):
        ws.build("out_dual_bad", ch="VOICE_TELEPHONY")


@pytest.mark.parametrize("col", ["agents", "tools"])
def test_non_directory_resource_collection_fails_with_build_error(
    tmp_path: Path, col: str
) -> None:
    ws = _ws(tmp_path)
    shutil.rmtree(ws.core / col)
    (ws.core / col).write_text("not a directory\n", "utf-8")
    with pytest.raises(BuildError, match=rf"disabled_{col}.*unmatched"):
        ws.build("out_non_dir", ch="VOICE_TELEPHONY")
