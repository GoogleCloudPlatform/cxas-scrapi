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

import filecmp
import json
import shutil
import zipfile
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.build.builder import BuildError, build_all
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    CONTRACT_SCHEMA_VERSION,
    BuildManifest,
    ProvenanceKind,
)
from tests.cxas_scrapi import build_fixtures as _bf

if TYPE_CHECKING:
    from pathlib import Path

_API_TPL, _WS = _bf.API_TEMPLATE, _bf.BuildWorkspace
_rj, _ry, _write = _bf.read_json, _bf.read_yaml, _bf.write_file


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


def _cmp_dirs(d1: Path, d2: Path) -> None:
    dc = filecmp.dircmp(d1, d2)
    assert (dc.left_only, dc.right_only, dc.diff_files) == ([], [], [])
    for sub in dc.common_dirs:
        _cmp_dirs(d1 / sub, d2 / sub)


def _assert_ambiguous_build(
    ws: _WS, collection: str, ident: str, out: str, ch: str
) -> None:
    with pytest.raises(
        BuildError, match=f"Ambiguous {collection} identifier '{ident}'"
    ):
        ws.build(out, ch=ch)


def test_build_all_prunes_disabled_resources_and_updates_configs(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    out1 = tmp_path / "out1"
    reports1 = build_all(ws.core, ws.manifests, out1, "prod", package_zip=True)
    assert len(reports1) == 3

    p1v = out1 / "profile_1/voice_telephony"
    assert not (p1v / "agents/pruned_agent_dir").exists()
    assert not (p1v / "tools/secret_tool_dir").exists()
    assert (p1v / "tools/active_tool").exists()

    a_json = _rj(p1v / "app.json")
    speech = a_json["audioProcessingConfig"]["synthesizeSpeechConfigs"]
    assert (
        a_json["rootAgent"],
        _rj(out1 / "profile_1/digital_app/app.json")["rootAgent"],
        speech["en"]["voice"],
    ) == ("custom_entry", "default_agent", "en-US-Standard-A")
    assert a_json["languageSettings"] == {
        "defaultLanguageCode": "en",
        "supportedLanguageCodes": ["en", "es"],
        "enableMultilingualSupport": True,
    }
    d_json = _rj(p1v / "agents/default_agent/default_agent.json")
    assert (d_json["childAgents"], d_json["tools"]) == ([], ["active_tool"])
    assert _rj(p1v / "environment.json") == {
        "some_key": "val1",
        "overridden_key": "prod_val",
        "nested": {"keep": 1, "replace": 2},
    }


def test_build_all_renders_guardrails_instructions_and_deployments(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    out1 = tmp_path / "out1"
    reports1 = build_all(ws.core, ws.manifests, out1, "prod", package_zip=True)
    p1v = out1 / "profile_1/voice_telephony"

    g = _rj(p1v / "guardrails/profile_guardrail/profile_guardrail.json")
    assert (
        g["llmPolicy"]["prompt"]
        == "Guardrail for Profile One (Checking Account)."
    )
    gi = (p1v / "global_instruction.txt").read_text("utf-8")
    expected_gi = (
        "# Profile: Profile One",
        "[US-en] disclosure: Regulated disclosure.",
        "URL: https://api.example.com/profile-1/prod/auth",
        "Support: https://support.profile1.example.com",
        "Routing: https://core.profile1.example.com",
    )
    assert all(s in gi for s in expected_gi)
    dep = _ry(p1v / "deployments/voice-telephony.yaml")
    assert (
        dep["profileId"],
        dep["channelProfile"]["channelType"],
        dep["entryAgent"],
    ) == ("profile_1", "GOOGLE_TELEPHONY_PLATFORM", "custom_entry")
    rv = next(r for r in reports1 if r.channel == "VOICE_TELEPHONY")
    assert any(
        "mentions pruned tool secret_tool_disabled" in w for w in rv.warnings
    )


def test_build_all_packages_zip_without_deployments(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    reports = build_all(
        ws.core, ws.manifests, tmp_path / "out1", "prod", package_zip=True
    )
    rv = next(r for r in reports if r.channel == "VOICE_TELEPHONY")
    assert rv.zip_path is not None
    assert rv.zip_path.is_file()
    with zipfile.ZipFile(rv.zip_path, "r") as zf:
        names = set(zf.namelist())
    assert "agent/app.json" in names
    assert "agent/deployments/voice-telephony.yaml" not in names


def test_build_all_is_byte_deterministic(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    out1, out2 = tmp_path / "out1", tmp_path / "out2"
    reports1 = build_all(ws.core, ws.manifests, out1, "prod", package_zip=True)
    reports2 = build_all(ws.core, ws.manifests, out2, "prod", package_zip=True)

    _cmp_dirs(out1, out2)
    for r1, r2 in zip(reports1, reports2, strict=True):
        assert r1.zip_path is not None
        assert r2.zip_path is not None
        assert r1.zip_path.read_bytes() == r2.zip_path.read_bytes()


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


_P1, _P2, _D, _V = "profile_1", "profile_2", "DIGITAL_APP", "VOICE_TELEPHONY"


_U = "Unresolved placeholders"


_M = "Unbalanced or mismatched conditional"


_K = r"(?i)unknown conditional"


@pytest.mark.parametrize(
    ("content", "err"),
    [
        ("Inline {@startModality_Voice}bad{@endModality_Voice}.\n", "own line"),
        ("Missing @@profile.nonexistent@@.\n", _U),
        ("{@startProfile_profile_1}\nUnclosed.\n", "Unbalanced conditional"),
        ("Broken @@env.missing@@\n", _U),
        ("Broken @@routing.bad@@\n", _U),
        (
            "@@env.api:users\n@@profile.display_name@@\n",
            "unclosed placeholders",
        ),
        ("{@endChannel_DIGITAL_APP}\n", _M),
        ("{@startChannel_DIGITAL_APP}\n{@endProfile_profile_1}\n", _M),
        (
            "{@startChannel_DIGITAL_APP}A{@startProfile_profile_1}B"
            "{@endChannel_DIGITAL_APP}C{@endProfile_profile_1}\n",
            "overlapping inline",
        ),
        (
            "{@startChannel_API}\n{@startProfile_profile_1}x\n{@endChannel_API}\n",
            "Unbalanced inline conditional",
        ),
        ("{@startModality_Voice}\nUnclosed\n", "Unbalanced modality tags"),
        (
            "{@startModality_Voice}\n{@endModality_Text}\n",
            "mismatched modality",
        ),
        ("{@startBrand_profile_1}\nLeaked\n{@endBrand_profile_1}\n", _K),
        ("Prefix {@startBrand_profile_1}Leaked{@endBrand_profile_1}\n", _K),
        ("{@startRegion_EU}\nLeaked\n{@endRegion_EU}\n", _K),
    ],
)
def test_malformed_tokens_conditionals_and_modalities_fail_fast(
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


def test_exported_name_post_render_pruning_and_yaml_block_conditionals(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _setup_exported_and_conditional_resources(ws)

    ws.build("out_v", ch="VOICE_TELEPHONY")
    ov = tmp_path / "out_v"
    assert not (ov / "agents/billing_dir").exists()
    assert _rj(ov / "app.json")["rootAgent"] == "Voice Cond Agent"
    assert (
        _ry(ov / "agents/cond_agent/cond_agent.yaml"),
        _ry(ov / "agents/tok_agent/tok_agent.yaml"),
        _ry(ov / "tools/tok_tool/tok_tool.yaml"),
    ) == (
        {"displayName": "Voice Cond Agent"},
        {"displayName": "VoiceAgent"},
        {"displayName": "VoiceTool"},
    )
    def_ag = _rj(ov / "agents/default_agent/default_agent.json")
    assert (def_ag["childAgents"], def_ag["tools"]) == (
        ["custom_entry"],
        ["active_tool"],
    )
    assert _ry(ov / "agents/yaml_tok_agent/yaml_tok_agent.yaml")["tools"] == [
        "active_tool"
    ]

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


_TE_S = "{@startToolEnabled_active_tool}"


_TE_E = "{@endToolEnabled_active_tool}"


_AE_S = "{@startAgentEnabled_default_agent}"


_AE_E = "{@endAgentEnabled_default_agent}"


_CE, _NA = r"Conditional tag|identity", "not allowed inside resource"


_TE_M, _AE_M = r"ToolEnabled.*identity", r"AgentEnabled.*identity"


_SIB = (
    f"{_TE_S}display{_TE_E}"
    "{@startAgentEnabled_custom_entry}Name{@endAgentEnabled_custom_entry}"
    "{@startToolEnabled_secret_tool_disabled}Suffix{@endToolEnabled_secret_tool_disabled}"
)


_DYN_REJECT_CASES = [
    ("agents/c/c.json", json.dumps({"displayName": f"{_TE_S}B{_TE_E}"}), _TE_M),
    (
        "agents/c/c.json",
        json.dumps({"displayName": "V", "name": f"{_AE_S}b{_AE_E}"}),
        _AE_M,
    ),
    ("agents/c/c.yaml", f"{_TE_S}\ndisplayName: B\n{_TE_E}\n", _TE_M),
    ("tools/c/c.yaml", f"{_AE_S}\ndisplayName: B\n{_AE_E}\n", _AE_M),
    (
        "tools/i/i.yaml",
        f"  {_TE_S}\n  displayName: I\n  {_TE_E}\n  description: t\n",
        _NA,
    ),
    ("tools/b/b.yaml", f"displayName: |\n  {_TE_S}\n  N\n  {_TE_E}\n", _NA),
    (
        "tools/f/f.yaml",
        f'{{\n{_TE_S}\n  "displayName": "F",\n{_TE_E}\n  "description": "t"\n}}\n',
        _NA,
    ),
    (
        "tools/secret_tool_dir/secret_tool_dir.yaml",
        f"  {_TE_S}\n  displayName: secret_tool_disabled\n  {_TE_E}\n",
        _NA,
    ),
    (
        "tools/active_tool/active_tool.yaml",
        f"_b: &b\n  o: 1\n  {_TE_S}\n  displayName: secret_tool_disabled\n  {_TE_E}\n<<: *b\ndescription: Ok\n",
        _CE,
    ),
    (
        "tools/active_tool/active_tool.yaml",
        f"_b: &b\n  displayName: secret_tool_disabled\n{_TE_S}\n<<: *b\n{_TE_E}\ndescription: Ok\n",
        _CE,
    ),
    (
        "tools/active_tool/active_tool.yaml",
        f"{_TE_S}\n? displayName\n: secret_tool_disabled\n{_TE_E}\ndescription: Ok\n",
        _CE,
    ),
    (
        "tools/s/s.yaml",
        f"{_TE_S}\n_b: &b\n  displayName: secret_tool_disabled\n{_TE_E}\n{_TE_S}\n<<: *b\n{_TE_E}\ndescription: Ok\n",
        _CE,
    ),
    ("tools/n/n.yaml", f"displayName: N\n{_TE_S}\nname: null\n{_TE_E}\n", _CE),
    (
        "tools/t/t.yaml",
        f'displayName: B\n{_TE_S}\n"@@profile.lexicon.display_key@@": "A"\n{_TE_E}\n',
        _CE,
    ),
    ("tools/k/k.json", json.dumps({_SIB: "C"}), _CE),
    ("tools/k/k.yaml", f'"{_SIB}": "C"\n', _CE),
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
                f"{_TE_S} ACTIVE_OK{_TE_E}"
            ),
            "childAgents": ["pruned_agent_display"],
            "tools": ["secret_tool_disabled", "active_tool"],
        },
        "agents/default_agent/instruction.txt": (
            "{@startAgentEnabled_pruned_agent_dir}AG_DIR_LEAK{@endAgentEnabled_pruned_agent_dir}\n"
            "{@startAgentEnabled_pruned_agent_display}AG_DISP_LEAK{@endAgentEnabled_pruned_agent_display}\n"
            "{@startToolEnabled_secret_tool_dir}TL_DIR_LEAK{@endToolEnabled_secret_tool_dir}\n"
            f"{_TE_S}KEEP_ACTIVE{_TE_E}\n"
        ),
        "agents/custom_entry/custom_entry.json": {
            "displayName": "custom_entry",
            f"description{_TE_S}Extra{_TE_E}": "ok",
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
            f'displayName: YamlDescAgent\ndescription: "Base{_TE_S} INLINE_ACTIVE{_TE_E}'
            '{@startToolEnabled_secret_tool_dir} INLINE_LEAK{@endToolEnabled_secret_tool_dir}"\n'
            f"{_TE_S}\nactiveBlock: kept\n{_TE_E}\n"
            "{@startToolEnabled_secret_tool_disabled}\ndisabledBlock: leaked\n{@endToolEnabled_secret_tool_disabled}\n"
        ),
        "tools/yaml_desc_tool/yaml_desc_tool.yaml": (
            'displayName: YamlDescTool\ndescription: "Tool{@startAgentEnabled_custom_entry} AGENT_ACTIVE'
            '{@endAgentEnabled_custom_entry}{@startAgentEnabled_pruned_agent_display} AGENT_LEAK{@endAgentEnabled_pruned_agent_display}"\n'
            "{@startAgentEnabled_custom_entry}\nagentActiveBlock: kept\n{@endAgentEnabled_custom_entry}\n"
            "{@startAgentEnabled_pruned_agent_dir}\nagentDisabledBlock: leaked\n{@endAgentEnabled_pruned_agent_dir}\n"
        ),
        "tools/indented_ok/indented_ok.yaml": (
            f"  displayName: Indented Ok Tool\n  {_TE_S}\n  description: Uses active tool\n"
            f"  parameters:\n    properties:\n      name: string\n  {_TE_E}\n"
        ),
        "tools/block_flow/block_flow.yaml": (
            f"displayName: Block Flow Tool\n{_TE_S}\nparameters: {{properties: {{name: {{type: STRING}}}}}}\n{_TE_E}\n"
        ),
        "tools/root_flow/root_flow.yaml": (
            f'{{\n  "displayName": "Root Flow Tool",\n{_TE_S}\n'
            f'  "parameters": {{"properties": {{"name": {{"type": "STRING"}}}}}},\n{_TE_E}\n  "description": "Ok"\n}}\n'
        ),
        "tools/nested_param/nested_param.yaml": (
            f"displayName: Nested Param Tool\nparameters:\n  {_TE_S}\n  name: active_param\n  {_TE_E}\n"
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
    "agent_cfg",
    [
        {"displayName": "Dual Disabled", "display_name": "Dual Alias"},
        {"display_name": "Dual Disabled", "displayName": "Dual Alias"},
    ],
    ids=["displayName_disabled", "display_name_disabled"],
)
def test_each_dual_display_name_key_matches_disabled_agents(
    tmp_path: Path, agent_cfg: dict[str, str]
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/dual_agent/dual_agent.json", agent_cfg)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["DIGITAL_APP"].__setitem__(
            "disabled_agents", ["Dual Disabled"]
        ),
    )

    rep = ws.build("out_dual_disabled", ch="DIGITAL_APP")

    assert not (rep.out_dir / "agents/dual_agent").exists()
    assert (rep.out_dir / "agents/default_agent").is_dir()


def test_each_dual_display_name_key_participates_in_collision_detection(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "agents/agent_a/agent_a.json",
        {"displayName": "SharedTitle", "display_name": "UniqueA"},
    )
    ws.w("agents/agent_b/agent_b.json", {"displayName": "SharedTitle"})
    _assert_ambiguous_build(
        ws, "agents", "SharedTitle", "out_dual_collision", "VOICE_TELEPHONY"
    )


def _write_dual_display_system_tool(
    ws: _WS, folder: str, sys_name: str
) -> None:
    """Tool whose last displayName spelling is empty, so it has no display."""
    ws.w(
        f"tools/{folder}/{folder}.json",
        {
            "display_name": "SysTool",
            "displayName": "",
            "systemTool": {"name": sys_name},
        },
    )


def test_dual_display_with_empty_last_spelling_prunes_disabled_system_tool(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/secret_tool_dir/secret_tool_dir.json",
        {"displayName": "other_secret"},
    )
    _write_dual_display_system_tool(ws, "sys_tool", "secret_tool_disabled")

    rep = ws.build("out_dual_sys_pruned", ch="VOICE_TELEPHONY")

    assert not (rep.out_dir / "tools/sys_tool").exists()


def test_dual_display_with_empty_last_spelling_detects_system_tool_collision(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _write_dual_display_system_tool(ws, "sys_a", "shared_sys")
    ws.w("tools/sys_b/sys_b.json", {"displayName": "shared_sys"})
    _assert_ambiguous_build(
        ws, "tools", "shared_sys", "out_dual_sys_collision", "VOICE_TELEPHONY"
    )


@pytest.mark.parametrize(
    ("lexicon", "tool_cfg", "disabled_id", "expect_pruned"),
    [
        (
            {"id_key": "name", "first_name": "first_name"},
            {
                "name": "@@profile.lexicon.first_name@@",
                "@@profile.lexicon.id_key@@": "second_name",
            },
            "first_name",
            True,
        ),
        (
            {"id_key": "displayName"},
            {
                "displayName": "X",
                "display_name": "",
                "@@profile.lexicon.id_key@@": "Y",
                "systemTool": {"name": "sys_disabled"},
            },
            "sys_disabled",
            False,
        ),
    ],
    ids=[
        "tokenized_name_key_keeps_every_name_id",
        "last_display_spelling_wins",
    ],
)
def test_tokenized_identity_key_duplicating_literal_key_prunes_like_head(
    tmp_path: Path,
    lexicon: dict[str, str],
    tool_cfg: dict[str, Any],
    disabled_id: str,
    expect_pruned: bool,
) -> None:
    """Pruning decisions for duplicated identity keys match the pre-split engine.

    Every occurrence of an identity key contributes its rendered id, and the
    last occurrence (in file order) decides whether the tool has a displayName.
    """
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].update(lexicon),
    )
    ws.w("tools/dup_key_tool/dup_key_tool.json", tool_cfg)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "disabled_tools", ["secret_tool_disabled", disabled_id]
        ),
    )

    if expect_pruned:
        rep = ws.build("out_dup_key", ch="VOICE_TELEPHONY")
        assert not (rep.out_dir / "tools/dup_key_tool").exists()
    else:
        # Provide a real matching systemTool so disabled_tools validates,
        # while dup_key_tool survives (last displayName "Y" is non-empty) and
        # fails at render time on duplicate keys.
        ws.w(
            "tools/plain_sys/plain_sys.json",
            {"systemTool": {"name": disabled_id}},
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


def test_build_manifest_records_member_inputs_outputs_and_pruned(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    rep = ws.build("out_manifest", ch="VOICE_TELEPHONY")

    manifest_path = rep.out_dir / BUILD_MANIFEST_FILENAME
    assert rep.manifest_path == manifest_path
    assert manifest_path.is_file()

    manifest = BuildManifest.load_json(manifest_path)
    assert (
        manifest.schema_version,
        manifest.member.profile_id,
        manifest.member.channel,
        manifest.member.environment,
    ) == (CONTRACT_SCHEMA_VERSION, "profile_1", "VOICE_TELEPHONY", "prod")
    assert {
        "core/app.json",
        "manifests/profiles/profile_1/identity.yaml",
    } <= set(manifest.inputs)
    assert "app.json" in manifest.outputs
    assert {BUILD_MANIFEST_FILENAME, ".cxas-build-output"}.isdisjoint(
        manifest.outputs
    )
    assert manifest.pruned.tools == ("secret_tool_dir",)
    assert manifest.pruned.agents == ("pruned_agent_dir",)


def test_build_manifest_records_brand_variables_and_provenance(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    rep = ws.build("out_manifest", ch="VOICE_TELEPHONY")
    manifest = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)

    assert (
        manifest.brand_variables["brand.display_name"],
        manifest.brand_variables["brand.channel"],
    ) == ("Profile One", "VOICE_TELEPHONY")
    py_rel = "tools/active_tool/python_function/python_code.py"
    assert py_rel in manifest.outputs
    assert {e.kind for e in manifest.provenance[py_rel]} == {
        ProvenanceKind.VERBATIM
    }
    assert ProvenanceKind.GENERATED in {
        e.kind for e in manifest.provenance["app.json"]
    }
    assert {e.kind for e in manifest.provenance["environment.json"]} == {
        ProvenanceKind.ENV
    }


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
        {"displayName": f"{_TE_S}Illegal{_TE_E}"},
    )
    with pytest.raises(BuildError, match=_TE_M):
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


def test_agent_toolsets_tool_ids_pruned_and_empty_allowlist_dropped(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "toolsets": [
                {
                    "toolset": "mixed_ts",
                    "toolIds": ["secret_tool_disabled", "active_tool"],
                },
                {
                    "toolset": "only_disabled_camel",
                    "toolIds": ["secret_tool_disabled"],
                },
                {
                    "toolset": "only_disabled_snake",
                    "tool_ids": ["tools/secret_tool_dir"],
                },
                {"toolset": "unrestricted_ts"},
                {"toolset": "pre_empty_ts", "toolIds": []},
            ],
        },
    )
    ws.w(
        "agents/yaml_ts_agent/yaml_ts_agent.yaml",
        "displayName: yaml_ts_agent\n"
        "toolsets:\n"
        "  - toolset: mixed_yaml_ts\n"
        "    tool_ids:\n"
        "      - tools/secret_tool_dir\n"
        "      - active_tool\n"
        "  - toolset: dropped_yaml_ts\n"
        "    toolIds:\n"
        "      - secret_tool_disabled\n",
    )
    rep = ws.build("out_toolsets", ch="VOICE_TELEPHONY")
    ag = _rj(rep.out_dir / "agents/default_agent/default_agent.json")
    assert ag["toolsets"] == [
        {"toolset": "mixed_ts", "toolIds": ["active_tool"]},
        {"toolset": "unrestricted_ts"},
        {"toolset": "pre_empty_ts", "toolIds": []},
    ]
    yag = _ry(rep.out_dir / "agents/yaml_ts_agent/yaml_ts_agent.yaml")
    assert yag["toolsets"] == [
        {"toolset": "mixed_yaml_ts", "tool_ids": ["active_tool"]}
    ]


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


@pytest.mark.parametrize(
    "app_name",
    ["projects/p/locations/l/apps/a", None],
    ids=["with_app_name", "without_app_name"],
)
def test_cross_app_resource_refs_are_not_over_pruned(
    tmp_path: Path, app_name: str | None
) -> None:
    ws = _ws(tmp_path)
    app_cfg: dict[str, str] = {
        "displayName": "Sample App",
        "rootAgent": "default_agent",
    }
    if app_name is not None:
        app_cfg["name"] = app_name
    ws.w("app.json", app_cfg)
    other_tool = "projects/p/locations/l/apps/other_app/tools/secret_tool_dir"
    other_agent = (
        "projects/p/locations/l/apps/other_app/agents/pruned_agent_dir"
    )
    same_app_tools = (
        [f"{app_name}/tools/secret_tool_dir"] if app_name is not None else []
    )
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "childAgents": [other_agent, "custom_entry"],
            "tools": [other_tool, *same_app_tools, "active_tool"],
            "toolsets": [
                {
                    "toolset": "cross_ts",
                    "toolIds": [other_tool, *same_app_tools],
                }
            ],
        },
    )
    ws.w(
        "agents/default_agent/instruction.txt",
        f"Cross-app ref {{@TOOL: {other_tool}}} and {{@AGENT: {other_agent}}}.\n",
    )
    ws.w(
        "tools/ext_delegate/ext_delegate.json",
        {
            "displayName": "ext_delegate",
            "agentTool": {"rootAgent": other_agent},
        },
    )
    rep = ws.build("out_cross_app", ch="VOICE_TELEPHONY")
    assert not rep.warnings
    ag = _rj(rep.out_dir / "agents/default_agent/default_agent.json")
    assert ag["childAgents"] == [other_agent, "custom_entry"]
    assert ag["tools"] == [other_tool, "active_tool"]
    assert ag["toolsets"] == [{"toolset": "cross_ts", "toolIds": [other_tool]}]


def test_conditional_kept_provenance_tracks_only_kept_non_modality_branches(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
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
            "note": "{@startChannel_VOICE_TELEPHONY}Voice{@endChannel_VOICE_TELEPHONY}"
        },
    )
    ws.w(
        "agents/default_agent/kept_cond.json",
        {"note": "{@startChannel_DIGITAL_APP}Digital{@endChannel_DIGITAL_APP}"},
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

    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        not in prov_kinds["agents/default_agent/modality_only.txt"]
    )
    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        not in prov_kinds["agents/default_agent/all_removed.txt"]
    )
    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        in prov_kinds["agents/default_agent/kept_branch.txt"]
    )
    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        not in prov_kinds["agents/default_agent/removed_cond.json"]
    )
    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        in prov_kinds["agents/default_agent/kept_cond.json"]
    )
    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        not in prov_kinds["agents/default_agent/removed_cond.yaml"]
    )
    assert (
        ProvenanceKind.CONDITIONAL_KEPT
        in prov_kinds["agents/default_agent/kept_cond.yaml"]
    )


@pytest.mark.parametrize(
    ("rel_path", "content", "should_fail"),
    [
        (
            "agents/default_agent/data.csv",
            "col\n{@startChannel_DIGITAL_APP}val{@endChannel_DIGITAL_APP}\n",
            True,
        ),
        (
            "agents/default_agent/raw_cond",
            "{@startChannel_DIGITAL_APP}\nval\n{@endChannel_DIGITAL_APP}\n",
            True,
        ),
        (
            "agents/default_agent/raw_prefixed",
            "header\n{@startChannel_DIGITAL_APP}\nval\n{@endChannel_DIGITAL_APP}\n",
            True,
        ),
        (
            "agents/default_agent/modality.csv",
            "col\n{@startModality_AUDIO}\nval\n{@endModality_AUDIO}\n",
            False,
        ),
        (
            "agents/default_agent/raw_modality",
            "{@startModality_AUDIO}\nval\n{@endModality_AUDIO}\n",
            False,
        ),
        (
            "tools/active_tool/python_function/python_code.py",
            'TAG = "{@startChannel_DIGITAL_APP}verbatim{@endChannel_DIGITAL_APP}"\n',
            False,
        ),
    ],
)
def test_unrendered_files_reject_non_modality_conditionals_and_preserve_py(
    tmp_path: Path, rel_path: str, content: str, should_fail: bool
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel_path, content)
    if should_fail:
        with pytest.raises(
            BuildError,
            match=r"Unrendered conditional tag\(s\) in unrendered file",
        ):
            ws.build("out_unrendered_cond", ch="DIGITAL_APP")
    else:
        rep = ws.build("out_unrendered_ok", ch="DIGITAL_APP")
        assert (rep.out_dir / rel_path).read_text("utf-8") == content
