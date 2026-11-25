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

"""Unit tests for Profile-Based Build (`cxas_scrapi.build.builder`)."""

from __future__ import annotations

import ast
import filecmp
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tokenize
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cxas_scrapi.build import builder as builder_mod
from cxas_scrapi.build import python_renderer as python_renderer_mod
from cxas_scrapi.build.builder import (
    MAX_TOTAL_ARCHIVE_BYTES,
    BuildError,
    _render_python_source,
    _render_string_token,
    build_all,
    build_app,
    is_build_output,
    merge_app_config,
)
from cxas_scrapi.build.manifests import ManifestError
from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.python_bundler import (
    BUNDLE_SENTINEL_NAME,
    PythonBundlerError,
)
from cxas_scrapi.utils.lint_rules.schema import validate_app_config_data
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintReport,
    Severity,
    build_context,
    build_registry,
    run_rules,
)
from cxas_scrapi.utils.yaml_utils import (
    UniqueKeyYaml12SafeLoader,
    Yaml12SafeLoader,
)
from tests.cxas_scrapi.build_fixtures import (
    API_TEMPLATE as _API_TPL,
)
from tests.cxas_scrapi.build_fixtures import (
    BuildWorkspace as _WS,
)
from tests.cxas_scrapi.build_fixtures import (
    make_build_workspace as _ws,
)
from tests.cxas_scrapi.build_fixtures import (
    read_json as _rj,
)
from tests.cxas_scrapi.build_fixtures import (
    read_yaml as _ry,
)
from tests.cxas_scrapi.build_fixtures import (
    write_file as _write,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def test_build_all_pruning_tokens_deployments_and_determinism(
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
    assert a_json["rootAgent"] == "custom_entry"
    assert (
        _rj(out1 / "profile_1/digital_app/app.json")["rootAgent"]
        == "default_agent"
    )
    speech = a_json["audioProcessingConfig"]["synthesizeSpeechConfigs"]
    assert speech["en"]["voice"] == "en-US-Standard-A"
    assert a_json["languageSettings"] == {
        "defaultLanguageCode": "en",
        "supportedLanguageCodes": ["en", "es"],
        "enableMultilingualSupport": True,
    }
    d_json = _rj(p1v / "agents/default_agent/default_agent.json")
    assert d_json["childAgents"] == []
    assert d_json["tools"] == ["active_tool"]
    assert _rj(p1v / "environment.json") == {
        "some_key": "val1",
        "overridden_key": "prod_val",
        "nested": {"keep": 1, "replace": 2},
    }
    g = _rj(p1v / "guardrails/profile_guardrail/profile_guardrail.json")
    assert (
        g["llmPolicy"]["prompt"]
        == "Guardrail for Profile One (Checking Account)."
    )
    gi = (p1v / "global_instruction.txt").read_text("utf-8")
    for s in (
        "# Profile: Profile One",
        "[US-en] disclosure: Regulated disclosure.",
        "URL: https://api.example.com/profile-1/prod/auth",
        "Support: https://support.profile1.example.com",
        "Routing: https://core.profile1.example.com",
    ):
        assert s in gi
    dep = _ry(p1v / "deployments/voice-telephony.yaml")
    assert dep["profileId"] == "profile_1"
    assert dep["channelProfile"]["channelType"] == "GOOGLE_TELEPHONY_PLATFORM"
    assert dep["entryAgent"] == "custom_entry"
    rv = next(r for r in reports1 if r.channel == "VOICE_TELEPHONY")
    assert any(
        "mentions pruned tool secret_tool_disabled" in w for w in rv.warnings
    )
    assert rv.zip_path is not None
    assert rv.zip_path.is_file()
    with zipfile.ZipFile(rv.zip_path, "r") as zf:
        assert "agent/app.json" in zf.namelist()
        assert "agent/deployments/voice-telephony.yaml" not in zf.namelist()

    out2 = tmp_path / "out2"
    reports2 = build_all(ws.core, ws.manifests, out2, "prod", package_zip=True)

    def _cmp(d1: Path, d2: Path) -> None:
        dc = filecmp.dircmp(d1, d2)
        assert (dc.left_only, dc.right_only, dc.diff_files) == ([], [], [])
        for sub in dc.common_dirs:
            _cmp(d1 / sub, d2 / sub)

    _cmp(out1, out2)
    for r1, r2 in zip(reports1, reports2, strict=True):
        assert r1.zip_path
        assert r2.zip_path
        assert r1.zip_path.read_bytes() == r2.zip_path.read_bytes()


def test_conditional_blocks_and_py_token_substitution(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "agents/default_agent/instruction.txt",
        "{@startChannel_VOICE_TELEPHONY}\nVoice mode for @@profile.display_name@@.\n"
        "{@startAgentEnabled_pruned_agent_display}\nRoute to {@AGENT: pruned_agent_display}.\n"
        "{@endAgentEnabled_pruned_agent_display}\n{@startProfile_profile_1}\n"
        "Profile One voice fallback.\n{@endProfile_profile_1}\n{@endChannel_VOICE_TELEPHONY}\n"
        "{@startChannel_DIGITAL_APP}\nDigital mode for @@profile.display_name@@.\n"
        "{@startToolEnabled_secret_tool_disabled}\nCall {@TOOL: secret_tool_disabled}.\n"
        "{@endToolEnabled_secret_tool_disabled}\n{@endChannel_DIGITAL_APP}\n"
        "Inline: {@startProfile_profile_1}P1{@endProfile_profile_1}"
        "{@startProfile_profile_2}P2{@endProfile_profile_2}\n",
    )

    rep_v = ws.build("out_v", ch="VOICE_TELEPHONY")
    assert not rep_v.warnings
    bv = (tmp_path / "out_v/agents/default_agent/instruction.txt").read_text(
        "utf-8"
    )
    for s in (
        "Voice mode for Profile One.",
        "Profile One voice fallback.",
        "Inline: P1",
    ):
        assert s in bv
    for s in ("Digital mode", "pruned_agent_display", "{@start"):
        assert s not in bv

    py_src = (
        tmp_path / "out_v/tools/active_tool/python_function/python_code.py"
    ).read_text("utf-8")
    ns: dict[str, Any] = {}
    exec(compile(py_src, "python_code.py", "exec"), ns)
    assert ns["active_tool"]() == "Welcome to Profile One"

    rep_d = ws.build("out_d", profile="profile_2")
    assert not rep_d.warnings
    bd = (tmp_path / "out_d/agents/default_agent/instruction.txt").read_text(
        "utf-8"
    )
    assert "Digital mode for Profile Two." in bd
    assert "Call {@TOOL: secret_tool_disabled}." in bd
    assert "Inline: P2" in bd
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


def test_build_app_error_cases_and_bad_templates(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    with pytest.raises(BuildError, match="not permitted"):
        ws.build("o1", profile="profile_2", ch="VOICE_TELEPHONY")
    with pytest.raises(BuildError, match="does not exist"):
        ws.build("o2", core=tmp_path / "no_core")
    with pytest.raises(BuildError, match="must not overlap"):
        ws.build(ws.core / "nested_out")
    with pytest.raises(BuildError, match="overlap"):
        ws.build(ws.manifests)
    assert (ws.manifests / "profiles/profile_1/identity.yaml").is_file()
    with pytest.raises(ManifestError, match="Unknown profile"):
        ws.build("o3", profile="../../escape")

    for name, tpl in (
        ("bad_tpl", "https://ex/{profile"),
        ("gadget", "{profile.__class__.__name__}"),
    ):
        ws.m(
            f"envs/{name}.yaml",
            f"environment: {name}\ntemplates:\n  api: '{tpl}'\n",
        )
        with pytest.raises(BuildError):
            ws.build(f"o_{name}", env=name)

    ws.w("app.json", '{"displayName": "@@profile.display_name@@",}')
    with pytest.raises(BuildError, match=r"(?i)json"):
        ws.build("o_json")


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


def test_merge_app_config_semantics_and_immutability() -> None:
    tgt = {"keep": [1, 2], "n": {"k": {"a": [10]}, "r": ["old"]}}
    ovr = {"add": {"x": [100]}, "n": {"b": {"c": [20]}, "r": ["new"]}}
    m = merge_app_config(tgt, ovr, delete_none=False)
    assert m == {
        "keep": [1, 2],
        "add": {"x": [100]},
        "n": {"k": {"a": [10]}, "b": {"c": [20]}, "r": ["new"]},
    }
    m["keep"].append(9)
    m["add"]["x"].append(9)
    m["n"]["k"]["a"].append(9)
    m["n"]["b"]["c"].append(9)
    m["n"]["r"].append("x")
    m["n"]["extra"] = True
    assert tgt == {"keep": [1, 2], "n": {"k": {"a": [10]}, "r": ["old"]}}
    assert ovr == {"add": {"x": [100]}, "n": {"b": {"c": [20]}, "r": ["new"]}}

    base = {
        "displayName": "Base",
        "description": "Drop",
        "guardrails": ["g1", "g2"],
        "audio": {"t": "120s", "amb": {"g": 1.0}},
        "tz": {"timeZone": "UTC"},
    }
    l1 = {
        "description": None,
        "missing": None,
        "guardrails": ["g3"],
        "audio": {"t": "300s", "amb": None},
        "fresh": {"keep": True, "drop": None},
    }
    l2 = {"guardrails": [], "tz": {"timeZone": "America/New_York"}}
    am = merge_app_config(base, l1, None, l2)
    assert am == {
        "displayName": "Base",
        "guardrails": [],
        "audio": {"t": "300s"},
        "tz": {"timeZone": "America/New_York"},
        "fresh": {"keep": True},
    }
    am["guardrails"].append("x")
    am["audio"]["t"] = "999s"
    am["fresh"]["keep"] = False
    assert base["guardrails"] == ["g1", "g2"]
    assert base["audio"]["t"] == "120s"
    assert l1["fresh"] == {"keep": True, "drop": None}
    assert l2["guardrails"] == []


def test_yaml_token_rendering_special_chars_openapi_and_verbatim_untouched(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    tricky = 'Acme: "Prime" Bank\nLine 2'
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d.__setitem__("display_name", tricky),
    )
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["api_routing"].__setitem__(
            "api_base", "https://api.profile1.example.com/v2"
        ),
    )
    ws.w(
        "agents/default_agent/metadata.yaml",
        'title: "@@profile.display_name@@"\n',
    )
    ws.w(
        "tools/active_tool/open_api_tool/open_api_schema.yaml",
        'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@ API"\n'
        'servers:\n  - url: "@@routing.api_base@@"\n',
    )
    verbatim = (
        "# Preserved comment\nopenapi:   '3.0.3'\ninfo:\n"
        "  title:   Static   Schema\n  description: Mentions tools in prose only\n"
    )
    ws.w("tools/active_tool/open_api_tool/static_schema.yaml", verbatim)

    ws.build("out_yaml")
    out = tmp_path / "out_yaml"
    assert _ry(out / "agents/default_agent/metadata.yaml")["title"] == tricky
    oa = _ry(out / "tools/active_tool/open_api_tool/open_api_schema.yaml")
    assert oa["info"]["title"] == f"{tricky} API"
    assert oa["servers"] == [{"url": "https://api.profile1.example.com/v2"}]
    assert (
        out / "tools/active_tool/open_api_tool/static_schema.yaml"
    ).read_text("utf-8") == verbatim

    ws.w(
        "tools/active_tool/open_api_tool/bad_unquoted.yaml",
        "url: @@routing.api_base@@\n",
    )
    with pytest.raises(BuildError, match=r"bad_unquoted\.yaml"):
        ws.build("out_bad")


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
    assert (
        app["audioProcessingConfig"]["synthesizeSpeechConfigs"]["en"]["voice"]
        == "en-US-Standard-A"
    )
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

    full = "projects/p/locations/l/apps/a/agents/custom_entry"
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
        "projects/p/locations/l/apps/a/agents/pruned_agent_dir",
    ):
        ws.w("app.json", {"displayName": "App", "rootAgent": ref})
        with pytest.raises(BuildError, match=r"(?i)rootAgent|entry_agent"):
            ws.build("out_pruned_root", ch="VOICE_TELEPHONY")


def test_scoped_resource_path_pruning_and_openapi_non_mutation(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "childAgents": [
                "agents/pruned_agent_dir",
                "projects/p/locations/l/apps/a/agents/pruned_agent_dir",
                {
                    "name": "projects/p/locations/l/apps/a/agents/pruned_agent_dir"
                },
                {"displayName": "pruned_agent_display"},
                "custom_entry",
            ],
            "tools": [
                "tools/secret_tool_dir",
                "projects/p/locations/l/apps/a/tools/secret_tool_dir",
                {"name": "tools/secret_tool_dir"},
                "active_tool",
            ],
            "metadata": {
                "tools": ["secret_tool_disabled", "active_tool"],
                "childAgents": ["agents/pruned_agent_dir"],
            },
        },
    )
    ws.w(
        "agents/yaml_agent/yaml_agent.yaml",
        "displayName: yaml_agent\nchildAgents:\n"
        "  - projects/p/locations/l/apps/a/agents/pruned_agent_dir\n"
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
        "tools": ["secret_tool_disabled", "active_tool"],
        "childAgents": ["agents/pruned_agent_dir"],
    }
    yag = _ry(out / "agents/yaml_agent/yaml_agent.yaml")
    assert yag["childAgents"] == ["custom_entry"]
    assert yag["tools"] == ["active_tool"]
    oa = _ry(out / "tools/active_tool/open_api_tool/open_api_schema.yaml")
    assert oa["info"]["title"] == "Profile One API"
    assert oa["tools"] == ["active_tool", "secret_tool_disabled"]


def test_dict_key_placeholder_substitution_and_duplicates_fail_fast(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "agents/default_agent/key_tokens.json",
        {"@@profile.profile_id@@_key": "@@profile.display_name@@"},
    )
    ws.w(
        "agents/default_agent/key_tokens.yaml",
        '"@@profile.profile_id@@_yaml": "@@profile.display_name@@"\n200:\n  ok: true\n',
    )
    ws.build("out_ok")
    assert _rj(tmp_path / "out_ok/agents/default_agent/key_tokens.json") == {
        "profile_1_key": "Profile One"
    }
    ry = _ry(tmp_path / "out_ok/agents/default_agent/key_tokens.yaml")
    assert ry["profile_1_yaml"] == "Profile One"
    assert ry[200] == {"ok": True}

    ws.w("agents/default_agent/key_tokens.json", {"@@unknown.key@@": "x"})
    with pytest.raises(BuildError, match="Unresolved placeholders"):
        ws.build("out_bad_k")
    (ws.core / "agents/default_agent/key_tokens.json").unlink()

    ws.w("environment.json", {"Profile One": 1, "@@profile.display_name@@": 2})
    with pytest.raises(BuildError, match="Duplicate key 'Profile One'"):
        ws.build("out_dup_json")

    ws.w("environment.json", "{}\n")
    ws.w(
        "agents/default_agent/dup.yaml",
        'Profile One: 1\n"@@profile.display_name@@": 2\n',
    )
    with pytest.raises(BuildError, match="Duplicate key 'Profile One'"):
        ws.build("out_dup_yaml")


def test_atomic_build_failure_preserves_previous_out_dir_and_zip(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    out = tmp_path / "atomic_out"
    r1 = ws.build(out, zip_=True)
    assert r1.zip_path is not None
    good_zip = r1.zip_path.read_bytes()
    good_gi = (out / "global_instruction.txt").read_text("utf-8")

    ws.w("global_instruction.txt", "Broken @@profile.missing@@\n")
    with pytest.raises(BuildError, match="Unresolved placeholders"):
        ws.build(out, zip_=True)

    assert (out / "global_instruction.txt").read_text("utf-8") == good_gi
    assert r1.zip_path.read_bytes() == good_zip
    assert [p.name for p in out.parent.iterdir() if ".tmp-" in p.name] == []


# Cluster 4: Symlinks & output-directory safety guards
_SYM = "Symlinks are not permitted"


@pytest.mark.parametrize(
    ("mode", "match"),
    [
        ("core_file", _SYM),
        ("core_root", _SYM),
        ("man_file", _SYM),
        ("man_root", _SYM),
        ("out_sym", _SYM),
        ("out_file", r"(?i)not a directory|file"),
        ("out_unrel", r"\.cxas-build-output"),
        ("out_sym_m", r"(?i)marker|symlink|overwrite"),
    ],
)
def test_symlinks_and_output_dir_safety_guards(
    tmp_path: Path, mode: str, match: str
) -> None:
    ws = _ws(tmp_path)
    outside = _write(tmp_path / "secret.txt", "keep")
    out, core, manifests = tmp_path / "out", ws.core, ws.manifests
    guard: Path | None = None
    if mode == "core_file":
        (ws.core / "leak.txt").symlink_to(outside)
    elif mode == "core_root":
        core = tmp_path / "core_link"
        core.symlink_to(ws.core)
    elif mode == "man_file":
        (ws.manifests / "profiles/profile_1/extra.yaml").symlink_to(outside)
    elif mode == "man_root":
        manifests = tmp_path / "man_link"
        manifests.symlink_to(ws.manifests)
    elif mode == "out_sym":
        guard = _write(tmp_path / "victim/precious.txt", "keep")
        out.symlink_to(guard.parent)
    elif mode == "out_file":
        guard = _write(out, "keep")
    elif mode in ("out_unrel", "out_sym_m"):
        guard = _write(out / "thesis.docx", "keep")
        if mode == "out_sym_m":
            (out / ".cxas-build-output").symlink_to(guard)

    with pytest.raises(BuildError, match=match):
        ws.build(out, core=core, manifests=manifests)
    if guard is not None:
        assert guard.read_text("utf-8") == "keep"
    assert not [
        p for p in tmp_path.iterdir() if ".tmp-" in p.name or ".bak-" in p.name
    ]


def test_empty_out_dir_writes_marker_excludes_from_zip_and_allows_rebuilds(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    out = tmp_path / "empty_out"
    out.mkdir()
    r1 = ws.build(out, zip_=True)
    assert (out / ".cxas-build-output").is_file()
    assert r1.zip_path is not None
    with zipfile.ZipFile(r1.zip_path, "r") as zf:
        assert "agent/app.json" in zf.namelist()
        assert ".cxas-build-output" not in zf.namelist()
        assert "agent/.cxas-build-output" not in zf.namelist()
    ws.build(out)
    assert (out / ".cxas-build-output").is_file()


def test_app_yml_unicode_binary_and_text_only_yaml12_country_no(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    ws.w(
        "app.yml",
        'displayName: "@@profile.display_name@@"\nrootAgent: default_agent\n',
    )
    rep = ws.build("out_yml", ch="VOICE_TELEPHONY", zip_=True)
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path, "r") as zf:
        assert "agent/app.yml" in zf.namelist()
        staged = yaml.safe_load(zf.read("agent/app.yml").decode("utf-8"))
    assert staged["displayName"] == "Profile One"
    assert staged["rootAgent"] == "custom_entry"
    assert staged["languageSettings"]["supportedLanguageCodes"] == ["en", "es"]

    # Text-only profile with explicit languages + YAML 1.2 unquoted country `NO`
    (ws.core / "app.yml").unlink()
    ws.w(
        "app.json", {"displayName": "Sample App", "rootAgent": "default_agent"}
    )
    for rel, body in {
        "profiles/profile_no/identity.yaml": (
            "profile_id: profile_no\ndisplay_name: Nordic\nlanguages: [en, no]\n"
            "lexicon:\n  account: Konto\nurls:\n  support: https://support.nordic.example.com\n"
        ),
        "profiles/profile_no/channel_policy.yaml": (
            "profile_id: profile_no\nsupported_countries: [NO]\n"
            "api_routing:\n  core_api: https://core.nordic.example.com\n"
            "channels:\n  DIGITAL_APP:\n    supported_modalities: [TEXT]\n"
        ),
        "locales/content_blocks.yaml": (
            "blocks:\n  profile_no:\n    NO:\n      no:\n        disclosure: Norsk informasjon.\n"
        ),
    }.items():
        ws.m(rel, body)
    ws.build("out_no", profile="profile_no")
    app_no = _rj(tmp_path / "out_no/app.json")
    assert app_no["languageSettings"] == {
        "defaultLanguageCode": "en",
        "supportedLanguageCodes": ["en", "no"],
        "enableMultilingualSupport": True,
    }
    assert "audioProcessingConfig" not in app_no
    dep_no = _ry(tmp_path / "out_no/deployments/digital-app.yaml")
    assert dep_no["supportedCountries"] == ["NO"]
    assert dep_no["supportedLanguages"] == ["en", "no"]
    assert "[NO-no] disclosure: Norsk informasjon." in (
        tmp_path / "out_no/global_instruction.txt"
    ).read_text("utf-8")

    # JSON unicode escaping + binary assets preserved + null profile sections
    ws.w(
        "tools/active_tool/python_function/python_code.py",
        "def active_tool() -> str:\n    return 'ok'\n",
    )
    tricky = 'Acme "Prime" \\ Bank äöüß€\nLine 2'
    ws.m(
        "profiles/profile_1/identity.yaml",
        {
            "profile_id": "profile_1",
            "display_name": tricky,
            "legal_entity": 'Acme "Legal" GmbH & Co. KG \\ €',
            "lexicon": {"account": 'Giro "Konto" \\ äöüß€'},
            "urls": {"support": "https://example.de/hilfe?q=äöü&a=1"},
        },
    )
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x80\x81"
    (ws.core / "logo.png").write_bytes(png)
    ws.w(
        "app.json",
        {
            "displayName": "@@profile.display_name@@",
            "rootAgent": "default_agent",
            "audioProcessingConfig": None,
            "languageSettings": None,
        },
    )
    ws.build("out_bin")
    assert _rj(tmp_path / "out_bin/app.json")["displayName"] == tricky
    assert (tmp_path / "out_bin/logo.png").read_bytes() == png


def test_python_token_escaping_fstrings_triple_quotes_and_unicode_sep(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    py_rel = "tools/active_tool/python_function/python_code.py"
    id_rel = "profiles/profile_1/identity.yaml"

    ws.edit_m(
        id_rel,
        lambda d: d.__setitem__("display_name", 'Acme "Prime" \\ Bank\nLine2'),
    )
    ws.w(
        "tools/active_tool/active_tool.py",
        'SEP = "a\u2028b"\nTITLE = "@@profile.display_name@@"\n',
    )
    ws.build("out1")
    ast.parse((tmp_path / "out1" / py_rel).read_text("utf-8"))
    ns_u: dict[str, Any] = {}
    exec(
        compile(
            (tmp_path / "out1/tools/active_tool/active_tool.py").read_text(
                "utf-8"
            ),
            "u.py",
            "exec",
        ),
        ns_u,
    )
    assert ns_u["SEP"] == "a\u2028b"
    assert ns_u["TITLE"] == 'Acme "Prime" \\ Bank\nLine2'
    (ws.core / "tools/active_tool/active_tool.py").unlink()

    ws.edit_m(
        id_rel, lambda d: d.__setitem__("display_name", "Acme {1 + 1} Bank")
    )
    ws.w(
        py_rel,
        "def active_tool(user: str) -> tuple[str, str]:\n"
        '    msg = f"Line1\\nWelcome to @@profile.display_name@@, {user}"\n'
        '    raw_path = rf"C:\\dir\\@@profile.profile_id@@\\{user}"\n'
        "    return msg, raw_path\n",
    )
    ws.build("out2")
    ns2: dict[str, Any] = {}
    exec(
        compile(
            (tmp_path / "out2" / py_rel).read_text("utf-8"), "f.py", "exec"
        ),
        ns2,
    )
    assert ns2["active_tool"]("Alice") == (
        "Line1\nWelcome to Acme {1 + 1} Bank, Alice",
        r"C:\dir\profile_1\Alice",
    )

    val3 = 'Acme """'
    ws.edit_m(id_rel, lambda d: d.__setitem__("display_name", val3))
    ws.w(
        py_rel,
        'def active_tool() -> str:\n    return """@@profile.display_name@@"""\n',
    )
    ws.build("out3")
    ns3: dict[str, Any] = {}
    exec(
        compile(
            (tmp_path / "out3" / py_rel).read_text("utf-8"), "t.py", "exec"
        ),
        ns3,
    )
    assert ns3["active_tool"]() == val3

    os.utime(ws.core / "app.json", (1_700_000_000, 1_700_000_000))
    ra = ws.build("det_a", zip_=True)
    os.utime(ws.core / "app.json", (1_750_000_000, 1_750_000_000))
    rb = ws.build("det_b", zip_=True)
    assert ra.zip_path
    assert rb.zip_path
    assert ra.zip_path.read_bytes() == rb.zip_path.read_bytes()


# Cluster 6: environment.json pre-render pruning & overrides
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
    assert app["rootAgent"] == "custom_entry"
    assert app["languageSettings"]["supportedLanguageCodes"] == ["en", "es"]
    env_out = _rj(tmp_path / "out2/environment.json")
    assert env_out["agents"] == {"default_agent": {"temp": 0.5, "kept": True}}
    assert list(env_out["tools"].keys()) == ["active_tool"]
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


def test_tokenized_identities_exported_names_block_cond_and_duplicate_siblings(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    pol_rel = "profiles/profile_1/channel_policy.yaml"

    # 1. Tokenized displayName + templated identity key resolve for entry_agent
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d["lexicon"].__setitem__("display_key", "displayName"),
    )
    ws.w(
        "agents/support_agent/support_agent.json",
        {"@@profile.lexicon.display_key@@": "@@profile.display_name@@ Support"},
    )
    ws.edit_m(
        pol_rel,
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

    # 2. Configless folder under agents/ cannot be entry_agent
    (ws.core / "agents/empty_agent").mkdir()
    ws.edit_m(
        pol_rel,
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", "empty_agent"
        ),
    )
    with pytest.raises(BuildError, match="does not match any surviving agent"):
        ws.build("out_empty", ch="VOICE_TELEPHONY")
    (ws.core / "agents/empty_agent").rmdir()

    # 3. Exported `name` ID mismatch + post-render tool pruning + YAML block cond
    exp_ref = "projects/p/locations/l/apps/a/agents/exported_uuid_42"
    files: dict[str, str | dict[str, Any]] = {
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
        pol_rel,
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

    ws.build("out_d")
    assert not (tmp_path / "out_d/agents/tok_agent").exists()
    assert not (tmp_path / "out_d/tools/tok_tool").exists()

    # 4. Disabled resources ignore undefined profile tokens when matched by folder
    ws.w(
        "tools/secret_tool_dir/secret_tool_dir.json",
        {"displayName": "@@routing.missing@@"},
    )
    ws.w(
        "agents/pruned_agent_dir/pruned_agent_dir.json",
        {"displayName": "@@routing.missing@@"},
    )
    ws.edit_m(
        pol_rel,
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

    # 5. Ambiguous duplicate sibling identifiers fail fast (tools & agents)
    ws.w("tools/tool_a/tool_a.json", {"displayName": "tool_a"})
    ws.w("tools/tool_b/tool_b.json", {"displayName": "tool_a"})
    with pytest.raises(BuildError, match="Ambiguous tools identifier 'tool_a'"):
        ws.build("out_dup_t", ch="VOICE_TELEPHONY")
    shutil.rmtree(ws.core / "tools/tool_a")
    shutil.rmtree(ws.core / "tools/tool_b")

    ws.w("agents/ag_a/ag_a.json", {"displayName": "Shared Agent"})
    ws.w("agents/ag_b/ag_b.json", {"displayName": "Shared Agent"})
    with pytest.raises(
        BuildError, match="Ambiguous agents identifier 'Shared Agent'"
    ):
        ws.build("out_dup_a", ch="VOICE_TELEPHONY")


# Cluster 1: Dynamic identity conditionals (rejected & allowed)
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


def test_dynamic_conditionals_outside_identity_and_static_identity_allowed(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"]["disabled_agents"].append(
            "static_voice_disabled"
        ),
    )
    files: dict[str, str | dict[str, Any]] = {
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
    }
    for rel, body in files.items():
        ws.w(rel, body)
    ws.build("out_d")
    assert _ry(
        tmp_path / "out_d/agents/static_cond_agent/static_cond_agent.yaml"
    ) == {"displayName": "Digital Static"}

    ws.w(
        "tools/nested_param/nested_param.yaml",
        f"displayName: Nested Param Tool\nparameters:\n  {_TE_S}\n  name: active_param\n  {_TE_E}\n"
        "  {@startToolEnabled_secret_tool_disabled}\n  name: secret_param\n  {@endToolEnabled_secret_tool_disabled}\n",
    )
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


# Cluster 5: YAML anchor merges, duplicate keys, and unhashable keys
def test_yaml_anchor_merge_overrides_allowed(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/active_tool/open_api_tool/schema.yaml",
        "x-defaults: &def\n  timeout: 30\n  retries: 3\n"
        "x-extra: &extra\n  timeout: 45\n  region: eu\n"
        'info:\n  title: "@@profile.display_name@@ API"\n  <<: [*def, *extra]\n  timeout: 60\n',
    )
    ws.w(
        "tools/active_tool/open_api_tool/nested.yaml",
        "grand: &grand\n  timeout: 10\n  retries: 1\n"
        "parent: &parent\n  <<: *grand\n  timeout: 20\n  region: eu\n"
        'prod:\n  <<: *parent\n  title: "@@profile.display_name@@"\n  timeout: 30\n',
    )
    ws.build("out")
    assert _ry(tmp_path / "out/tools/active_tool/open_api_tool/schema.yaml")[
        "info"
    ] == {
        "title": "Profile One API",
        "timeout": 60,
        "retries": 3,
        "region": "eu",
    }
    assert _ry(tmp_path / "out/tools/active_tool/open_api_tool/nested.yaml")[
        "prod"
    ] == {
        "timeout": 30,
        "retries": 1,
        "region": "eu",
        "title": "Profile One",
    }


def test_yaml_nested_and_list_anchor_merges_and_nested_duplicates(
    tmp_path: Path,
) -> None:
    nested_doc = (
        "defaults:\n"
        "  api: &base\n"
        "    retries: 3\n"
        "operation:\n"
        "  <<: *base\n"
        "  title: x\n"
    )
    list_doc = (
        "defaults:\n"
        "  - &base\n"
        "      retries: 3\n"
        "operation:\n"
        "  <<: *base\n"
        "  title: x\n"
    )
    dup_nested_doc = (
        "defaults:\n"
        "  api: &base\n"
        "    retries: 3\n"
        "    retries: 5\n"
        "operation:\n"
        "  <<: *base\n"
        "  title: x\n"
    )

    # Direct UniqueKeyYaml12SafeLoader checks
    assert yaml.load(nested_doc, Loader=UniqueKeyYaml12SafeLoader)[
        "operation"
    ] == {"retries": 3, "title": "x"}
    assert yaml.load(list_doc, Loader=UniqueKeyYaml12SafeLoader)[
        "operation"
    ] == {"retries": 3, "title": "x"}
    with pytest.raises(
        yaml.constructor.ConstructorError,
        match="Duplicate mapping key 'retries'",
    ):
        yaml.load(dup_nested_doc, Loader=UniqueKeyYaml12SafeLoader)

    # End-to-end build_app checks
    ws = _ws(tmp_path)
    ws.w(
        "tools/active_tool/open_api_tool/nested_anchor.yaml",
        nested_doc.replace("title: x", 'title: "@@profile.display_name@@"'),
    )
    ws.w(
        "tools/active_tool/open_api_tool/list_anchor.yaml",
        list_doc.replace("title: x", 'title: "@@profile.display_name@@"'),
    )
    ws.build("out")
    assert _ry(
        tmp_path / "out/tools/active_tool/open_api_tool/nested_anchor.yaml"
    )["operation"] == {"retries": 3, "title": "Profile One"}
    assert _ry(
        tmp_path / "out/tools/active_tool/open_api_tool/list_anchor.yaml"
    )["operation"] == {"retries": 3, "title": "Profile One"}

    ws_dup = _ws(tmp_path / "dup")
    ws_dup.w(
        "tools/active_tool/open_api_tool/dup_nested.yaml",
        dup_nested_doc.replace("title: x", 'title: "@@profile.display_name@@"'),
    )
    with pytest.raises(BuildError, match="Duplicate mapping key 'retries'"):
        ws_dup.build("out_dup")


@pytest.mark.parametrize(
    ("yaml_body", "match"),
    [
        (
            "foo: 1\n{@startChannel_DIGITAL_APP}\nfoo: 2\n{@endChannel_DIGITAL_APP}\n",
            "Duplicate mapping key 'foo'",
        ),
        (
            "key: 1\n{@startProfile_profile_1}key{@endProfile_profile_1}: 2\n",
            "Duplicate mapping key 'key'",
        ),
        (
            'x-defaults: &def\n  retries: 3\ninfo:\n  title: "@@profile.display_name@@ API"\n'
            "  <<: *def\n  timeout: 10\n  timeout: 20\n",
            "Duplicate mapping key 'timeout'",
        ),
        (
            'info:\n  title: "@@profile.display_name@@"\n  <<: {x: 1, x: 2}\n  y: 3\n',
            "Duplicate mapping key 'x'",
        ),
        (
            'title: "@@profile.display_name@@"\n? [1, 2]\n: x\n',
            r"(?i)unhashable",
        ),
    ],
)
def test_yaml_duplicate_and_unhashable_keys_fail_fast(
    tmp_path: Path, yaml_body: str, match: str
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/bad.yaml", yaml_body)
    with pytest.raises(BuildError, match=match):
        ws.build()


# Cluster 2: env.app overlays, parity, validation, snake_case, and docs example
def test_env_app_block_merge_order_tokens_profile_precedence_and_errors(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "app.json",
        {
            "displayName": "Base App",
            "description": "Remove me in prod",
            "rootAgent": "default_agent",
            "guardrails": ["core_guardrail"],
            "metadata": {"filename": "report.json"},
            "audioProcessingConfig": {"inactivityTimeout": "120s"},
            "timeZoneSettings": {"timeZone": "UTC"},
        },
    )
    r1, r2 = ws.build("no_app_1", zip_=True), ws.build("no_app_2", zip_=True)
    assert r1.zip_path
    assert r2.zip_path
    a1, a2 = tmp_path / "no_app_1/app.json", tmp_path / "no_app_2/app.json"
    assert a1.read_bytes() == a2.read_bytes()
    assert r1.zip_path.read_bytes() == r2.zip_path.read_bytes()
    assert _rj(a1)["metadata"] == {"filename": "report.json"}

    ws.env_prod(
        app=(
            '  displayName: "@@profile.display_name@@ @@build.environment@@"\n'
            "  description: null\n  rootAgent: default_agent\n"
            '  guardrails:\n    - "{@startChannel_VOICE_TELEPHONY}voice_guardrail{@endChannel_VOICE_TELEPHONY}"\n'
            "  timeZoneSettings:\n    timeZone: America/New_York\n"
            "  audioProcessingConfig:\n    inactivityTimeout: 300s\n"
            "    synthesizeSpeechConfigs:\n      en:\n        voice: env-override-should-lose\n"
            "  languageSettings:\n    defaultLanguageCode: de\n    supportedLanguageCodes: [de]\n"
        )
    )
    ws.build("out_order", ch="VOICE_TELEPHONY")
    app = _rj(tmp_path / "out_order/app.json")
    assert app["displayName"] == "Profile One prod"
    assert "description" not in app
    assert app["guardrails"] == ["voice_guardrail"]
    assert app["timeZoneSettings"] == {"timeZone": "America/New_York"}
    audio = app["audioProcessingConfig"]
    assert audio["inactivityTimeout"] == "300s"
    assert audio["synthesizeSpeechConfigs"]["en"]["voice"] == "en-US-Standard-A"
    assert app["rootAgent"] == "custom_entry"
    assert app["languageSettings"] == {
        "defaultLanguageCode": "en",
        "supportedLanguageCodes": ["en", "es"],
        "enableMultilingualSupport": True,
    }

    ws.env_prod(
        app={
            "metadata": {"my_snake_key": "ok"},
            "variableDeclarations": [
                {
                    "name": "user_profile",
                    "description": "User profile",
                    "schema": {
                        "type": "OBJECT",
                        "properties": {"first_name": {"type": "STRING"}},
                        "default": {"my_snake_key": 1},
                    },
                }
            ],
        }
    )
    ws.build("out_maps", profile="profile_2")
    m_app = _rj(tmp_path / "out_maps/app.json")
    assert m_app["metadata"] == {
        "filename": "report.json",
        "my_snake_key": "ok",
    }
    assert m_app["variableDeclarations"][0]["schema"]["default"] == {
        "my_snake_key": 1
    }

    ws.env_prod(app='  displayName: "@@profile.does_not_exist@@"\n')
    with pytest.raises(BuildError, match=r"prod\.yaml:.*Unresolved"):
        ws.build("out_bad_tok")

    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["api_routing"].__setitem__("bad_key", "etag"),
    )
    ws.env_prod(app='  "@@routing.bad_key@@": "abc"\n')
    with pytest.raises(
        BuildError, match=r"prod\.yaml:.*Forbidden key 'app\.etag'"
    ):
        ws.build("out_forbid")

    (ws.core / "app.json").unlink()
    ws.env_prod(app={"displayName": "Orphan App"})
    with pytest.raises(BuildError, match=r"prod\.yaml.*no app config"):
        ws.build("out_missing_app")

    ws.w("app.yaml", "# comment only\n")
    exp_cmt = {
        "displayName": "From Env App",
        "rootAgent": "default_agent",
        "timeZoneSettings": {"timeZone": "UTC"},
    }
    ws.env_prod(app=exp_cmt)
    ws.build("out_cmt", profile="profile_2")
    assert _ry(tmp_path / "out_cmt/app.yaml") == exp_cmt


@pytest.mark.parametrize("filename", ["app.json", "app.yaml", "app.yml"])
def test_env_app_block_parity_across_json_yaml_yml_and_anchors(
    tmp_path: Path, filename: str
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    ws.w(filename, {"displayName": "Core App", "rootAgent": "default_agent"})
    ws.env_prod(
        raw=(
            f"environment: prod\ntemplates:\n  api: {_API_TPL}\n"
            "overrides:\n  anchor_src: &audio_base\n    inactivityTimeout: 120s\n"
            "app:\n  timeZoneSettings:\n    timeZone: Europe/Oslo\n"
            "  audioProcessingConfig:\n    <<: *audio_base\n    inactivityTimeout: 300s\n"
            "  variableDeclarations:\n    - name: country\n      schema:\n"
            "        type: STRING\n        default: NO\n"
        )
    )
    out = tmp_path / f"out_{filename.replace('.', '_')}"
    ws.build(out, profile="profile_2")
    merged = (
        _rj(out / filename)
        if filename.endswith(".json")
        else _ry(out / filename)
    )
    assert merged["displayName"] == "Core App"
    assert merged["timeZoneSettings"] == {"timeZone": "Europe/Oslo"}
    assert merged["audioProcessingConfig"] == {"inactivityTimeout": "300s"}
    assert merged["variableDeclarations"] == [
        {"name": "country", "schema": {"type": "STRING", "default": "NO"}}
    ]


@pytest.mark.parametrize(
    ("app_snippet", "profile", "ch", "match"),
    [
        ("  unknownTopField: 123\n", _P1, _D, r"prod\.yaml.*unknownTopField"),
        (
            "  timeZoneSettings:\n    badKey: UTC\n",
            _P1,
            _D,
            r"prod\.yaml.*badKey",
        ),
        (
            "  audioProcessingConfig:\n    inactivityTimeout: bad\n",
            _P1,
            _D,
            r"prod\.yaml.*inactivityTimeout|duration",
        ),
        ("  displayName: null\n", _P1, _D, r"prod\.yaml.*display_name"),
        ("  root_agent: pruned_agent_dir\n", _P1, _D, r"rootAgent"),
        ("  root_agent: pruned_agent_dir\n", _P1, _V, r"rootAgent"),
        (
            "  audio_processing_config:\n    inactivity_timeout: 300s\n  language_settings:\n    default_language_code: fr\n",
            _P1,
            _V,
            r"audioProcessingConfig|languageSettings",
        ),
        (
            "  audioProcessingConfig:\n    inactivity_timeout: 300s\n",
            _P2,
            _D,
            "inactivityTimeout",
        ),
        (
            "  audioProcessingConfig:\n    synthesizeSpeechConfigs:\n      en:\n        voice: en-US-Standard-A\n        speaking_rate: 1.0\n",
            _P2,
            _D,
            "speakingRate",
        ),
        (
            '  languageSettings: "not_a_dict"\n',
            _P1,
            _D,
            r"languageSettings.*mapping",
        ),
        (
            "  audioProcessingConfig: [1, 2]\n",
            _P1,
            _D,
            r"audioProcessingConfig.*mapping",
        ),
        (
            '  globalInstruction: "../manifests/envs/prod.yaml"\n',
            _P1,
            _D,
            "escapes app directory",
        ),
    ],
)
def test_env_app_block_validation_errors(
    tmp_path: Path, app_snippet: str, profile: str, ch: str, match: str
) -> None:
    ws = _ws(tmp_path)
    ws.w("app.json", {"displayName": "Valid App", "rootAgent": "default_agent"})
    ws.env_prod(app=app_snippet)
    with pytest.raises(BuildError, match=match):
        ws.build("out", profile=profile, ch=ch)


def test_dual_app_configs_both_validated(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "app.yaml",
        "displayName: Y\nrootAgent: default_agent\nbogusYamlField: 1\n",
    )
    ws.env_prod(app={"description": "Merged"})
    with pytest.raises(BuildError, match=r"app\.yaml.*bogusYamlField"):
        ws.build()


# Cluster 3: rootAgent & App config blame attribution
_APP_OK = "displayName: App\nrootAgent: default_agent\n"
_CORE, _ENV = ("core/app.yaml",), ("envs/prod.yaml",)
_SNAKE_INC = ("core/app.yaml", "root_agent", "snake_case", "rootAgent")
_SNAKE_EXC = ("missing 'rootAgent'", "envs/prod.yaml")
_NO_SURV = "does not match any surviving agent"


@pytest.mark.parametrize(
    ("core_yaml", "env_app", "ch", "inc", "exc"),
    [
        (
            _APP_OK,
            "  rootAgent: ghost\n",
            _D,
            ("envs/prod.yaml", _NO_SURV),
            _CORE,
        ),
        (
            _APP_OK,
            "  rootAgent: null\n",
            _D,
            ("envs/prod.yaml", "rootAgent cannot be null"),
            _CORE,
        ),
        (
            "displayName: App\n",
            None,
            _D,
            ("core/app.yaml", "missing 'rootAgent'"),
            _ENV,
        ),
        (
            'displayName: App\nrootAgent: ""\n',
            None,
            _D,
            ("core/app.yaml", "empty or null"),
            _ENV,
        ),
        (
            "displayName: App\nrootAgent: ghost\n",
            None,
            _D,
            ("core/app.yaml", _NO_SURV),
            _ENV,
        ),
        (
            "displayName: App\nroot_agent: default_agent\n",
            None,
            _D,
            _SNAKE_INC,
            _SNAKE_EXC,
        ),
        (
            "display_name: App\nroot_agent: default_agent\n",
            None,
            _D,
            _SNAKE_INC,
            _SNAKE_EXC,
        ),
        (f"{_APP_OK}root_agent: default_agent\n", None, _V, _CORE, _ENV),
        (
            f"{_APP_OK}root_agent: default_agent\n",
            "  description: Ok\n",
            _V,
            _CORE,
            _ENV,
        ),
        ("rootAgent: default_agent\n", "  description: Ok\n", _D, _CORE, _ENV),
        (_APP_OK, "  displayName: null\n", _D, _ENV, _CORE),
        (
            _APP_OK,
            "  time_zone_settings:\n    timeZone: UTC\n",
            _D,
            _ENV,
            _CORE,
        ),
    ],
)
def test_root_agent_and_app_config_blame_attribution(
    tmp_path: Path,
    core_yaml: str,
    env_app: str | None,
    ch: str,
    inc: tuple[str, ...],
    exc: tuple[str, ...],
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    ws.w("app.yaml", core_yaml)
    if env_app is not None:
        ws.env_prod(app=env_app)
    with pytest.raises(BuildError) as exc_info:
        ws.build("out", ch=ch)
    msg = str(exc_info.value)
    for needle in inc:
        assert needle in msg
    for forbidden in exc:
        assert forbidden not in msg


def test_docs_build_guide_env_app_example_passes_cxas_lint(
    tmp_path: Path,
) -> None:
    ws = _WS(tmp_path, tmp_path / "core", tmp_path / "manifests")
    files: dict[str, str | dict[str, Any]] = {
        "app.json": {
            "name": "projects/example-prod/locations/us/apps/profile-one",
            "displayName": "Profile One Prod App",
            "rootAgent": "root_agent",
            "globalInstruction": "global_instruction.txt",
        },
        "global_instruction.txt": "Follow @@profile.display_name@@ policies.\n",
        "agents/root_agent/root_agent.json": {
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "tools": ["end_session"],
        },
        "agents/root_agent/instruction.txt": (
            "<role>You are a helpful assistant.</role>\n<persona>Clear and concise.</persona>\n"
            "<constraints>Stay on topic. Call {@TOOL: end_session} when done.</constraints>\n"
        ),
        "tools/end_session/end_session.json": {
            "displayName": "end_session",
            "systemTool": {
                "name": "end_session",
                "description": "Ends the current conversation session.",
            },
        },
        "guardrails/profile_safety_guardrail/profile_safety_guardrail.json": {
            "displayName": "profile_safety_guardrail",
            "enabled": True,
            "contentFilter": {
                "bannedContents": ["forbidden_phrase"],
                "matchType": "SIMPLE_STRING_MATCH",
            },
            "action": {
                "respondImmediately": {
                    "responses": [{"text": "I cannot help with that."}]
                }
            },
        },
    }
    for rel, body in files.items():
        ws.w(rel, body)
    ws.m(
        "profiles/profile_1/identity.yaml",
        "profile_id: profile_1\ndisplay_name: Profile One\nlanguages: [en]\n"
        "tts_voices:\n  en:\n    voice: en-US-Standard-A\n    speaking_rate: 1.0\n",
    )
    ws.m(
        "profiles/profile_1/channel_policy.yaml",
        "profile_id: profile_1\nsupported_countries: [US]\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
    )
    ws.m(
        "envs/prod.yaml",
        "environment: prod\ntemplates:\n  gcp_project: example-prod-{profile_slug}-{env}\n"
        "  api: https://api.example.com/{env}/{service}\noverrides:\n  endpoint_region: us-central1\n"
        "app:\n  timeZoneSettings:\n    timeZone: America/New_York\n  guardrails:\n    - profile_safety_guardrail\n"
        "  audioProcessingConfig:\n    inactivityTimeout: 300s\n",
    )
    out = tmp_path / "out_docs"
    ws.build(out, ch="WEB")
    reg, cfg, disc, rep = (
        build_registry(),
        LintConfig(),
        Discovery(out, out / "evals"),
        LintReport(),
    )
    run_rules(reg, cfg, build_context(out, cfg, disc), disc, rep)
    errors = [r for r in rep.results if r.severity == Severity.ERROR]
    assert errors == [], f"Unexpected lint errors: {errors}"


def test_validate_app_config_data_does_not_read_cwd_or_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaked = _write(tmp_path / "outside/cwd_leak.txt", "SECRET FROM CWD\n")
    app_root = tmp_path / "app"
    app_root.mkdir()
    monkeypatch.chdir(leaked.parent)

    errors = validate_app_config_data(
        {"displayName": "Valid App", "globalInstruction": "cwd_leak.txt"},
        app_root,
    )
    assert any("Missing referenced file" in e for e in errors)

    (app_root / "sym_instruction.txt").symlink_to(leaked)
    sym_errors = validate_app_config_data(
        {
            "displayName": "Valid App",
            "globalInstruction": "sym_instruction.txt",
        },
        app_root,
    )
    assert any(
        "Symlinks are not permitted" in e or "escapes app directory" in e
        for e in sym_errors
    )


def test_build_zip_rejects_external_openapi_schema_without_mutating_it(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    original = (
        "openapi: 3.0.0\ninfo:\n  title: External\n  version: '1.0'\n"
        "servers:\n  - url: $env_var\npaths: {}\n"
    )
    ext_schema = _write(tmp_path / "shared_env.yaml", original)
    ws.w(
        "tools/ext_openapi/ext_openapi.json",
        {
            "displayName": "ext_openapi",
            "openApiTool": {
                "name": "ext_openapi",
                "openApiSchema": "../../shared_env.yaml",
            },
        },
    )
    ws.w(
        "environment.json",
        {
            "tools": {
                "ext_openapi": {
                    "openApiTool": {"url": "https://api.example.com"}
                }
            }
        },
    )
    out_dir = tmp_path / "dist/profile_1/digital_app"
    with pytest.raises(
        BuildError, match=r"shared_env\.yaml.*(?:escapes|not found)"
    ):
        ws.build(out_dir, zip_=True)
    assert not out_dir.exists()
    assert ext_schema.read_text(encoding="utf-8") == original


def test_build_zip_preserves_yaml12_strings_when_resolving_env_vars(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: (d.pop("languages", None), d.pop("tts_voices", None)),
    )
    (ws.core / "app.json").unlink()
    ws.w(
        "app.yaml",
        "displayName: Nordic App\n"
        "rootAgent: default_agent\n"
        "metadata:\n"
        "  country: NO\n"
        "  opt: no\n"
        "variableDeclarations:\n"
        "  - name: api_url\n"
        "    schema:\n"
        "      type: STRING\n"
        "      default: '$env_var'\n",
    )
    ws.w(
        "environment.json",
        {
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_url",
                        "schema": {"default": "https://nordic.example.com"},
                    }
                ]
            }
        },
    )

    rep = ws.build("out_nordic", zip_=True)
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path) as zf:
        zip_app = yaml.load(
            zf.read("agent/app.yaml").decode("utf-8"), Loader=Yaml12SafeLoader
        )
    assert zip_app["metadata"]["country"] == "NO"
    assert zip_app["metadata"]["opt"] == "no"
    assert (
        zip_app["variableDeclarations"][0]["schema"]["default"]
        == "https://nordic.example.com"
    )


def test_python_non_utf8_bytes_literal_preserves_raw_bytes_and_checks_dangling(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/active_tool/raw_bytes.py",
        'DATA = b"\\xff@@profile.profile_id@@"\n',
    )
    ws.build("out_bytes")
    rendered = (
        tmp_path / "out_bytes/tools/active_tool/raw_bytes.py"
    ).read_text("utf-8")
    ns: dict[str, Any] = {}
    exec(compile(rendered, "raw_bytes.py", "exec"), ns)
    assert ns["DATA"] == b"\xffprofile_1"

    ws.w("tools/active_tool/raw_bytes.py", 'DATA = b"\\xff@@profile.missing"\n')
    with pytest.raises(BuildError, match="Unresolved or unclosed placeholders"):
        ws.build("out_bytes_bad")


@pytest.mark.parametrize(
    ("py_source", "injected_value"),
    [
        (
            'MSG = rf"""say ""@@profile.display_name@@"""\n',
            '" + str(1337) # ',
        ),
        (
            'MSG = rf"""prefix @@profile.display_name@@"""\n',
            "trailing_slash\\",
        ),
    ],
)
def test_raw_triple_quoted_fstring_quote_breakout_rejected(
    tmp_path: Path, py_source: str, injected_value: str
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d.__setitem__("display_name", injected_value),
    )
    ws.w("tools/active_tool/python_function/python_code.py", py_source)
    with pytest.raises(
        BuildError,
        match="Cannot safely substitute value into a raw Python f-string",
    ):
        ws.build("out_raw_fstring_breakout")


@pytest.mark.parametrize(
    ("rel_path", "expected_match"),
    [
        ("agents/default_agent/bad.json", "invalid JSON"),
        ("agents/default_agent/instruction.txt", "cannot read UTF-8 text"),
        ("tools/active_tool/bad.py", "cannot read UTF-8 text"),
    ],
)
def test_non_utf8_core_files_raise_build_error_with_source_path(
    tmp_path: Path, rel_path: str, expected_match: str
) -> None:
    ws = _ws(tmp_path)
    bad_file = ws.core / rel_path
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_bytes(b"\xff\xfe\x80")

    with pytest.raises(BuildError) as exc_info:
        ws.build("out_non_utf8")
    msg = str(exc_info.value)
    assert expected_match in msg
    assert str(ws.core) in msg
    assert ".tmp-" not in msg


def test_global_instruction_identity_block_and_verbatim_template_syntax(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    verbatim_tone = "Keep @@profile.internal and {@startChannel_WEB} literal."
    verbatim_block = (
        "Notice @@profile.internal and {@startChannel_WEB} verbatim."
    )
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: d.__setitem__("tone_guidelines", verbatim_tone),
    )
    ws.m(
        "locales/content_blocks.yaml",
        "blocks:\n  profile_1:\n    US:\n      en:\n"
        f'        disclosure: "{verbatim_block}"\n',
    )
    ws.w(
        "global_instruction.txt",
        "{@startChannel_VOICE_TELEPHONY}\n"
        "@@profile.identity_block@@\n"
        "{@endChannel_VOICE_TELEPHONY}\n"
        "Body for @@profile.display_name@@\n",
    )
    ws.w(
        "agents/default_agent/global_instruction.txt",
        "Nested body for @@profile.display_name@@\n",
    )
    ws.w(
        "agents/default_agent/instruction.txt",
        "Tone: @@profile.tone_guidelines@@\n",
    )
    ws.w(
        "tools/active_tool/python_function/python_code.py",
        'F_STR = f"v=@@profile.tone_guidelines@@"\n'
        'RF_STR = rf"v=@@profile.tone_guidelines@@"\n'
        'B_LIT = b"v=@@profile.tone_guidelines@@"\n',
    )

    ws.build("out_verbatim", ch="DIGITAL_APP")
    out = tmp_path / "out_verbatim"

    root_gi = (out / "global_instruction.txt").read_text("utf-8")
    assert root_gi.startswith("# Profile: Profile One\n")
    assert verbatim_tone in root_gi
    assert verbatim_block in root_gi
    assert "Body for Profile One" in root_gi

    nested_gi = (out / "agents/default_agent/global_instruction.txt").read_text(
        "utf-8"
    )
    assert nested_gi == "Nested body for Profile One\n"
    assert "# Profile:" not in nested_gi

    inst = (out / "agents/default_agent/instruction.txt").read_text("utf-8")
    assert inst == f"Tone: {verbatim_tone}\n"

    ns: dict[str, Any] = {}
    rendered_py = (
        out / "tools/active_tool/python_function/python_code.py"
    ).read_text("utf-8")
    exec(compile(rendered_py, "python_code.py", "exec"), ns)
    assert ns["F_STR"] == f"v={verbatim_tone}"
    assert ns["RF_STR"] == f"v={verbatim_tone}"
    assert ns["B_LIT"] == f"v={verbatim_tone}".encode()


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
    assert (out / "tools/sys_wrapped/sys_wrapped.json").is_file()


def test_snake_case_transfer_rules_scoped_conditionals_mentions_and_nested_manifests(
    tmp_path: Path,
) -> None:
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
    ws.w(
        "agents/snake_agent/instruction.txt",
        "{@startAgentEnabled_agents/pruned_agent_dir}HIDE_A{@endAgentEnabled_agents/pruned_agent_dir}\n"
        "{@startAgentEnabled_agents/default_agent}KEEP_A{@endAgentEnabled_agents/default_agent}\n"
        "{@startToolEnabled_tools/secret_tool_dir}HIDE_T{@endToolEnabled_tools/secret_tool_dir}\n"
        "{@startToolEnabled_tools/active_tool}KEEP_T{@endToolEnabled_tools/active_tool}\n"
        "Mention {@AGENT: @@profile.lexicon.disabled_agent_ref@@} and "
        "{@TOOL: @@profile.lexicon.disabled_tool_ref@@}.\n",
    )
    ws.w("manifests/should_not_copy.txt", "root manifests ignored\n")
    ws.w(
        "tools/manifests/manifests.json",
        {"displayName": "manifests_tool"},
    )

    report = ws.build("out_scoped", ch="VOICE_TELEPHONY")
    out = tmp_path / "out_scoped"

    snake_cfg = _rj(out / "agents/snake_agent/snake_agent.json")
    assert snake_cfg["child_agents"] == ["custom_entry"]
    assert snake_cfg["transferRules"] == [
        {"childAgent": "custom_entry", "condition": "b"}
    ]
    assert snake_cfg["transfer_rules"] == [
        {"child_agent": "custom_entry", "condition": "d"}
    ]

    snake_inst = (out / "agents/snake_agent/instruction.txt").read_text("utf-8")
    assert "HIDE_A" not in snake_inst
    assert "HIDE_T" not in snake_inst
    assert "KEEP_A" in snake_inst
    assert "KEEP_T" in snake_inst
    assert any(
        "mentions pruned agent agents/pruned_agent_dir" in w
        for w in report.warnings
    )
    assert any(
        "mentions pruned tool tools/secret_tool_dir" in w
        for w in report.warnings
    )

    assert not (out / "agents/snake_pruned").exists()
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


def test_build_all_atomic_on_second_target_failure_and_invalid_selection_leaves_no_dirs(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    out_root = tmp_path / "dist_atomic"
    build_all(ws.core, ws.manifests, out_root, "prod")
    v1_app = (
        out_root / "profile_1/digital_app/global_instruction.txt"
    ).read_text("utf-8")

    # Modify v2 content and break only the second target (VOICE_TELEPHONY)
    ws.w(
        "global_instruction.txt",
        "V2 marker for @@profile.display_name@@\n"
        "{@startChannel_VOICE_TELEPHONY}@@env.missing:svc@@{@endChannel_VOICE_TELEPHONY}\n",
    )
    with pytest.raises(BuildError, match="Unresolved"):
        build_all(ws.core, ws.manifests, out_root, "prod")

    # Existing v1 target remains completely untouched and no staging dirs remain
    assert (
        out_root / "profile_1/digital_app/global_instruction.txt"
    ).read_text("utf-8") == v1_app
    assert not any(".tmp-" in p.name for p in out_root.rglob("*"))

    # Fresh out_root leaves no partial dirty directories behind on failure
    fresh_root = tmp_path / "fresh_atomic_fail"
    with pytest.raises(BuildError, match="Unresolved"):
        build_all(ws.core, ws.manifests, fresh_root, "prod")
    assert not fresh_root.exists()

    # Invalid channel / profile / env leaves no empty out_dir.parent directories
    for idx, (pid, ch, env_name, exc_type) in enumerate(
        (
            ("profile_1", "NONEXISTENT_CHANNEL", "prod", BuildError),
            ("no_such_profile", "DIGITAL_APP", "prod", ManifestError),
            ("profile_1", "DIGITAL_APP", "no_such_env", ManifestError),
        )
    ):
        nested_root = tmp_path / f"empty_parent_{idx}"
        nested_out = nested_root / "a" / "b" / "out"
        with pytest.raises(exc_type):
            ws.build(nested_out, profile=pid, ch=ch, env=env_name)
        assert not nested_root.exists()


@pytest.mark.parametrize(
    "raw_env_json", ['["not", "an", "object"]\n', "null\n"]
)
def test_build_rejects_non_object_environment_json(
    tmp_path: Path, raw_env_json: str
) -> None:
    ws = _ws(tmp_path)
    ws.w("environment.json", raw_env_json)
    ws.edit_m(
        "envs/prod.yaml",
        lambda d: d.__setitem__(
            "overrides", {"endpoint_region": "us-central1"}
        ),
    )
    with pytest.raises(
        BuildError, match=r"(?i)environment\.json.*object|mapping"
    ):
        ws.build("out_bad_env", ch="DIGITAL_APP")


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


def test_build_requires_recognized_app_manifest_without_env_app(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    with pytest.raises(BuildError, match="No recognized app manifest"):
        ws.build("out_no_app")


def test_build_all_rolls_back_first_target_when_second_swap_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    out_root = tmp_path / "dist_atomic"
    first_reports = build_all(ws.core, ws.manifests, out_root, "prod")
    assert len(first_reports) >= 2
    first_out = first_reports[0].out_dir
    second_out = first_reports[1].out_dir
    orig_first_gi = (first_out / "global_instruction.txt").read_text("utf-8")
    orig_second_gi = (second_out / "global_instruction.txt").read_text("utf-8")

    # Mutate core so v2 has visibly different content
    ws.w("global_instruction.txt", "V2 CONTENT @@profile.display_name@@\n")

    real_swap = builder_mod._swap_staging_dir
    calls = 0

    def _fail_on_second(staging_dir: Path, out_dir: Path) -> Path | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated swap failure on second target")
        return real_swap(staging_dir, out_dir)

    monkeypatch.setattr(builder_mod, "_swap_staging_dir", _fail_on_second)
    with pytest.raises(OSError, match="simulated swap failure"):
        build_all(ws.core, ws.manifests, out_root, "prod")

    assert (first_out / "global_instruction.txt").read_text("utf-8") == (
        orig_first_gi
    )
    assert (second_out / "global_instruction.txt").read_text("utf-8") == (
        orig_second_gi
    )
    leftover = [
        p.name
        for p in out_root.rglob("*")
        if ".bak-" in p.name or ".tmp-" in p.name
    ]
    assert leftover == []


def test_legacy_fstring_expression_literal_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dummy_path = tmp_path / "tool.py"

    def _sub(value: str) -> Callable[[str], str]:
        return lambda s: s.replace("@@profile.name@@", value)

    # 1. Expression literal with {1 + 1} is NOT brace-doubled; literal text IS
    tok_braces = tokenize.TokenInfo(
        tokenize.STRING,
        """f"{str('@@profile.name@@')} and @@profile.name@@" """,
        (1, 0),
        (1, 51),
        "",
    )
    # Strip trailing space from token string for clean TokenInfo
    tok_braces = tok_braces._replace(string=tok_braces.string.strip())
    rendered_braces = _render_string_token(
        tok_braces, dummy_path, _sub("{1 + 1}")
    )
    ns: dict[str, Any] = {}
    exec(f"out = {rendered_braces}", ns)
    assert ns["out"] == "{1 + 1} and {1 + 1}"

    # 2. Inner quote value uses valid pre-PEP 701 quoting without backslash
    tok_quote = tokenize.TokenInfo(
        tokenize.STRING,
        """f"{str('@@profile.name@@')}" """,
        (1, 0),
        (1, 29),
        "",
    )
    tok_quote = tok_quote._replace(string=tok_quote.string.strip())
    rendered_quote = _render_string_token(
        tok_quote, dummy_path, _sub("O'Brien")
    )
    assert "\\" not in rendered_quote
    ns_q: dict[str, Any] = {}
    exec(f"out = {rendered_quote}", ns_q)
    assert ns_q["out"] == "O'Brien"

    # 3. Backslash inside substituted expression raises BuildError on Py < 3.12
    with pytest.raises(BuildError, match=r"Backslash.*Python < 3\.12"):
        _render_string_token(tok_quote, dummy_path, _sub(r"a\b"))

    # 4. End-to-end _render_python_source with _FSTRING_START = None monkeypatched
    monkeypatch.setattr(python_renderer_mod, "_FSTRING_START", None)
    monkeypatch.setattr(python_renderer_mod, "_FSTRING_MIDDLE", None)
    monkeypatch.setattr(python_renderer_mod, "_FSTRING_END", None)
    src = """MSG = f"{str('@@profile.name@@')} {{lit}} @@profile.name@@"\n"""
    fake_tokens = [
        tokenize.TokenInfo(tokenize.NAME, "MSG", (1, 0), (1, 3), src),
        tokenize.TokenInfo(tokenize.OP, "=", (1, 4), (1, 5), src),
        tokenize.TokenInfo(
            tokenize.STRING,
            """f"{str('@@profile.name@@')} {{lit}} @@profile.name@@" """,
            (1, 6),
            (1, len(src) - 1),
            src,
        )._replace(
            string="""f"{str('@@profile.name@@')} {{lit}} @@profile.name@@" """.strip()
        ),
        tokenize.TokenInfo(
            tokenize.NEWLINE, "\n", (1, len(src) - 1), (1, len(src)), src
        ),
        tokenize.TokenInfo(tokenize.ENDMARKER, "", (2, 0), (2, 0), ""),
    ]
    real_gen = tokenize.generate_tokens

    def _legacy_gen(readline: Any) -> Any:
        first_line = readline()
        if first_line == src:
            return iter(fake_tokens)
        return real_gen(iter([first_line, *iter(readline, "")]).__next__)

    monkeypatch.setattr(tokenize, "generate_tokens", _legacy_gen)

    class _StubRenderer:
        def process_conditional_blocks(self, text: str) -> str:
            return text

        def substitute_tokens(self, text: str) -> str:
            return text.replace("@@profile.name@@", "{1 + 1}")

    out_src = _render_python_source(src, dummy_path, _StubRenderer())
    ns_e2e: dict[str, Any] = {}
    exec(out_src, ns_e2e)
    assert ns_e2e["MSG"] == "{1 + 1} {lit} {1 + 1}"


def test_legacy_fstring_expr_rejects_outer_quote_and_single_line_newline(
    tmp_path: Path,
) -> None:
    """Python < 3.12 f-string expressions cannot embed outer quote or newline."""
    dummy_path = tmp_path / "cb.py"
    tok_double = tokenize.TokenInfo(
        tokenize.STRING,
        """f"{'@@profile.name@@'}" """,
        (1, 0),
        (1, 24),
        "",
    )._replace(string="""f"{'@@profile.name@@'}" """.strip())

    def _sub(val: str) -> Callable[[str], str]:
        return lambda s: s.replace("@@profile.name@@", val)

    # Outer quote delimiter `"` inside a double-quoted f-string breaks Py < 3.12
    with pytest.raises(BuildError, match=r"Python < 3\.12"):
        _render_string_token(tok_double, dummy_path, _sub('Say "Hi"'))

    # Raw newline inside a single-quoted f-string breaks Py < 3.12
    with pytest.raises(BuildError, match=r"Python < 3\.12"):
        _render_string_token(tok_double, dummy_path, _sub("line1\nline2"))


def test_legacy_fstring_equals_aligned_format_spec_and_walrus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python < 3.12 f-strings handle ``:=`` alignment specs and ``(x := ...)``."""
    dummy_path = tmp_path / "fmt.py"
    monkeypatch.setattr(python_renderer_mod, "_FSTRING_START", None)
    monkeypatch.setattr(python_renderer_mod, "_FSTRING_MIDDLE", None)
    monkeypatch.setattr(python_renderer_mod, "_FSTRING_END", None)

    def _sub(text: str) -> str:
        return text.replace("@@profile.lexicon.width@@", "06").replace(
            "@@profile.num@@", "-42"
        )

    raw_align = 'f"{value:=@@profile.lexicon.width@@}"'
    tok_align = tokenize.TokenInfo(
        tokenize.STRING, raw_align, (1, 0), (1, len(raw_align)), raw_align
    )
    rendered_align = _render_string_token(tok_align, dummy_path, _sub)
    ns_align: dict[str, Any] = {"value": -42}
    exec(f"out = {rendered_align}", ns_align)
    assert ns_align["out"] == "-00042"

    raw_walrus = """f"{(x := int('@@profile.num@@')):=@@profile.lexicon.width@@}" """.strip()
    tok_walrus = tokenize.TokenInfo(
        tokenize.STRING, raw_walrus, (1, 0), (1, len(raw_walrus)), raw_walrus
    )
    rendered_walrus = _render_string_token(tok_walrus, dummy_path, _sub)
    ns_walrus: dict[str, Any] = {}
    exec(f"out = {rendered_walrus}", ns_walrus)
    assert ns_walrus["x"] == -42
    assert ns_walrus["out"] == "-00042"


def _fail_swap_on_call(monkeypatch: pytest.MonkeyPatch, fail_call: int) -> None:
    """Make the ``fail_call``-th ``_swap_staging_dir`` call raise ``OSError``."""
    real_swap = builder_mod._swap_staging_dir
    calls = 0

    def _swap(staging_dir: Path, out_dir: Path) -> Path | None:
        nonlocal calls
        calls += 1
        if calls == fail_call:
            raise OSError("simulated swap failure")
        return real_swap(staging_dir, out_dir)

    monkeypatch.setattr(builder_mod, "_swap_staging_dir", _swap)


def _build_leftovers(root: Path) -> list[str]:
    return [
        p.name
        for p in root.rglob("*")
        if p.name.startswith(".cxas-build-stage") or ".tmp-" in p.name
    ]


def test_build_all_swap_failure_removes_fresh_nested_out_root_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    out_root = tmp_path / "deep" / "nested" / "out"
    _fail_swap_on_call(monkeypatch, 2)

    with pytest.raises(OSError, match="simulated swap failure"):
        build_all(ws.core, ws.manifests, out_root, "prod")

    assert not (tmp_path / "deep").exists()
    assert _build_leftovers(tmp_path) == []


def test_build_all_swap_failure_leaves_existing_empty_out_root_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    out_root = tmp_path / "existing_out"
    out_root.mkdir()
    _fail_swap_on_call(monkeypatch, 2)

    with pytest.raises(OSError, match="simulated swap failure"):
        build_all(ws.core, ws.manifests, out_root, "prod")

    assert out_root.is_dir()
    assert list(out_root.iterdir()) == []
    assert _build_leftovers(tmp_path) == []


def test_build_app_swap_failure_removes_fresh_nested_out_dir_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    out_dir = tmp_path / "deep_single" / "nested" / "app"
    _fail_swap_on_call(monkeypatch, 1)

    with pytest.raises(OSError, match="simulated swap failure"):
        ws.build(out_dir, ch="DIGITAL_APP")

    assert not (tmp_path / "deep_single").exists()
    assert _build_leftovers(tmp_path) == []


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

    with pytest.raises(
        BuildError, match="Ambiguous agents identifier 'SharedTitle'"
    ):
        ws.build("out_dual_collision", ch="DIGITAL_APP")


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

    with pytest.raises(
        BuildError, match="Ambiguous tools identifier 'shared_sys'"
    ):
        ws.build("out_dual_sys_collision", ch="DIGITAL_APP")


def _spy_staging_dirs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []
    real_prepare = builder_mod._prepare_staging_context

    def _prepare(core: Path, staging: Path, manifests: Any, target: Any) -> Any:
        seen.append(staging)
        return real_prepare(core, staging, manifests, target)

    monkeypatch.setattr(builder_mod, "_prepare_staging_context", _prepare)
    return seen


def test_build_app_stages_as_sibling_of_fresh_nested_out_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    seen = _spy_staging_dirs(monkeypatch)
    out_dir = tmp_path / "fresh" / "nested" / "app"

    ws.build(out_dir, ch="DIGITAL_APP")

    assert [p.parent for p in seen] == [out_dir.parent]


def test_build_all_stages_each_target_as_sibling_of_its_out_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    seen = _spy_staging_dirs(monkeypatch)

    reports = build_all(ws.core, ws.manifests, tmp_path / "out_root", "prod")

    assert [p.parent for p in seen] == [r.out_dir.parent for r in reports]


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
        # The last displayName spelling ("Y") is non-empty, so systemTool.name
        # is not an identity: the tool is kept and its duplicate keys fail.
        with pytest.raises(BuildError, match="Duplicate key 'displayName'"):
            ws.build("out_dup_key", ch="VOICE_TELEPHONY")


def test_push_packaging_of_build_output_matches_build_zip_app_yaml(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        "profiles/profile_1/identity.yaml",
        lambda d: (d.pop("languages", None), d.pop("tts_voices", None)),
    )
    (ws.core / "app.json").unlink()
    ws.w(
        "app.yaml",
        "displayName: Nordic App\n"
        "rootAgent: default_agent\n"
        "metadata: {country: NO}\n"
        "variableDeclarations:\n"
        "  - name: api_url\n"
        "    schema:\n"
        "      type: STRING\n"
        "      default: '$env_var'\n",
    )
    ws.w(
        "environment.json",
        {
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_url",
                        "schema": {"default": "https://nordic.example.com"},
                    }
                ]
            }
        },
    )

    zipped = ws.build("out_nordic_zip", zip_=True)
    plain = ws.build("out_nordic_push")
    assert zipped.zip_path is not None
    with zipfile.ZipFile(zipped.zip_path) as zf:
        build_zip_app = zf.read("agent/app.yaml")
    push_zip = cli_app._package_app_for_push(str(plain.out_dir), None)
    with zipfile.ZipFile(io.BytesIO(push_zip)) as zf:
        push_app = zf.read("agent/app.yaml")

    assert push_app == build_zip_app
    pushed = yaml.load(push_app.decode("utf-8"), Loader=Yaml12SafeLoader)
    assert pushed["metadata"]["country"] == "NO"


def test_is_build_output_requires_regular_non_symlink_marker_file(
    tmp_path: Path,
) -> None:
    regular = tmp_path / "regular"
    regular.mkdir()
    (regular / ".cxas-build-output").write_text("anything\n", "utf-8")
    missing = tmp_path / "missing"
    missing.mkdir()
    directory = tmp_path / "directory"
    (directory / ".cxas-build-output").mkdir(parents=True)
    symlinked = tmp_path / "symlinked"
    symlinked.mkdir()
    (symlinked / ".cxas-build-output").symlink_to(
        regular / ".cxas-build-output"
    )

    assert is_build_output(regular)
    assert not is_build_output(missing)
    assert not is_build_output(directory)
    assert not is_build_output(symlinked)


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


def _run_build_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[3]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(repo_root / "src")
    env["CXAS_EXPERIMENTAL_PROFILES"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _make_python_lib_build_workspace(
    tmp_path: Path, *, display_name: str = 'O\'Brien "Café"\nLine2 — 日本語'
) -> tuple[Path, Path]:
    core = tmp_path / "core"
    (core / "python_lib").mkdir(parents=True)
    (core / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (core / "python_lib" / "branding.py").write_text(
        "from __future__ import annotations\n"
        'BRAND_NAME = "@@profile.display_name@@"\n'
        "def greet(user: str) -> str:\n"
        '    return f"Welcome to {BRAND_NAME}, {user}!"\n',
        encoding="utf-8",
    )
    (core / "python_lib" / "web_only.py").write_text(
        'WIDGET = "rich_card"\n', encoding="utf-8"
    )
    cb = (
        core
        / "agents"
        / "root_agent"
        / "before_model_callbacks"
        / "cb_1"
        / "python_code.py"
    )
    cb.parent.mkdir(parents=True)
    cb.write_text(
        "from __future__ import annotations\n"
        "from python_lib.branding import greet as brand_greet\n"
        "{@startChannel_WEB}\n"
        "import python_lib.web_only\n"
        "{@endChannel_WEB}\n"
        'LABEL = "@@profile.display_name@@"\n'
        "def run() -> tuple[str, str]:\n"
        '    return (LABEL, brand_greet("Alice"))\n',
        encoding="utf-8",
    )
    (core / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps({"displayName": "root_agent"}), encoding="utf-8"
    )
    (core / "agents" / "root_agent" / "instruction.txt").write_text(
        "Hi @@profile.display_name@@.\n", encoding="utf-8"
    )
    (core / "app.json").write_text(
        json.dumps(
            {
                "displayName": "App @@profile.profile_id@@",
                "rootAgent": "root_agent",
                "variableDeclarations": [
                    {
                        "name": "feature_flag",
                        "schema": {"type": "BOOLEAN", "default": "$env_var"},
                    },
                    {
                        "name": "api_host",
                        "schema": {"type": "STRING", "default": "$env_var"},
                    },
                ],
                "loggingSettings": {
                    "bigqueryExportSettings": {"enabled": "$env_var"}
                },
            }
        ),
        encoding="utf-8",
    )
    (core / "environment.json").write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {"name": "feature_flag", "schema": {"default": True}},
                        {
                            "name": "api_host",
                            "schema": {"default": "api.prod.example.com"},
                        },
                    ],
                    "loggingSettings": {
                        "bigqueryExportSettings": {"enabled": "true"}
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    manifests = tmp_path / "manifests"
    bdir = manifests / "profiles" / "brand_x"
    bdir.mkdir(parents=True)
    (bdir / "identity.yaml").write_text(
        yaml.safe_dump({"profile_id": "brand_x", "display_name": display_name}),
        encoding="utf-8",
    )
    (bdir / "channel_policy.yaml").write_text(
        "profile_id: brand_x\n"
        "channels:\n"
        "  WEB:\n"
        "    supported_modalities: [TEXT]\n"
        "  VOICE_TELEPHONY:\n"
        "    supported_modalities: [AUDIO]\n",
        encoding="utf-8",
    )
    (manifests / "envs").mkdir(parents=True)
    (manifests / "envs" / "prod.yaml").write_text(
        "environment: prod\n", encoding="utf-8"
    )
    return core, manifests


def test_cli_build_native_python_env_flag_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    parser = get_parser()
    parsed = parser.parse_args(
        [
            "build",
            "--core-dir",
            "c",
            "--manifests-dir",
            "m",
            "--env",
            "prod",
            "--out",
            "o",
            "--all",
            "--native-python-env",
        ]
    )
    assert parsed.native_python_env is True


def test_build_app_bundles_shared_python_and_native_mode(
    tmp_path: Path,
) -> None:
    entrypoint = (
        "import python_lib.guards\n"
        "def before_model_callback(cb, llm_request):\n"
        "    return python_lib.guards.check()\n"
    )
    core_dir = tmp_path / "core"
    (core_dir / "python_lib").mkdir(parents=True)
    (core_dir / "python_lib" / "guards.py").write_text(
        'PROFILE = "@@profile.profile_id@@"\ndef check():\n    return PROFILE\n',
        encoding="utf-8",
    )
    cb_rel = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
    (core_dir / cb_rel).parent.mkdir(parents=True)
    (core_dir / cb_rel).write_text(entrypoint, encoding="utf-8")
    (core_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps({"displayName": "root_agent"}), encoding="utf-8"
    )
    (core_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Hi.", encoding="utf-8"
    )
    (core_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )

    manifests = tmp_path / "manifests"
    profile_dir = manifests / "profiles" / "brand_a"
    profile_dir.mkdir(parents=True)
    (profile_dir / "identity.yaml").write_text(
        "profile_id: brand_a\ndisplay_name: Brand A\n", encoding="utf-8"
    )
    (profile_dir / "channel_policy.yaml").write_text(
        "profile_id: brand_a\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
        encoding="utf-8",
    )
    (manifests / "envs").mkdir(parents=True)
    (manifests / "envs" / "prod.yaml").write_text(
        "environment: prod\n", encoding="utf-8"
    )

    out_bundled = tmp_path / "dist_bundled"
    rep = build_app(
        core_dir,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        out_bundled,
        package_zip=True,
    )
    assert f"class {BUNDLE_SENTINEL_NAME}:" in (out_bundled / cb_rel).read_text(
        "utf-8"
    )
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path) as z:
        assert f"class {BUNDLE_SENTINEL_NAME}:" in z.read(
            f"agent/{cb_rel}"
        ).decode("utf-8")
        assert not any(
            n.startswith(("python_lib/", "agent/python_lib/"))
            for n in z.namelist()
        )

    out_native = tmp_path / "dist_native"
    rep_native = build_app(
        core_dir,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        out_native,
        package_zip=True,
        native_python_env=True,
    )
    assert (out_native / cb_rel).read_text("utf-8") == entrypoint
    assert (out_native / "pythonEnvFiles" / "pythonEnvFiles.yaml").is_file()
    assert rep_native.zip_path is not None
    with zipfile.ZipFile(rep_native.zip_path) as z:
        assert z.read(f"agent/{cb_rel}").decode("utf-8") == entrypoint
        assert "agent/pythonEnvFiles/pythonEnvFiles.yaml" in z.namelist()
        assert not any(
            n.startswith(("python_lib/", "agent/python_lib/"))
            for n in z.namelist()
        )


def test_build_app_zip_archive_32mib_exact_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MAX_TOTAL_ARCHIVE_BYTES == 32 * 1024 * 1024
    core, manifests = _make_python_lib_build_workspace(tmp_path)

    probe_out = tmp_path / "probe"
    probe_rep = build_app(
        core, manifests, "brand_x", "WEB", "prod", probe_out, package_zip=True
    )
    assert probe_rep.zip_path is not None
    with zipfile.ZipFile(probe_rep.zip_path) as zf:
        exact_bytes = sum(info.file_size for info in zf.infolist())

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes)
    ok_rep = build_app(
        core,
        manifests,
        "brand_x",
        "WEB",
        "prod",
        tmp_path / "exact_ok",
        package_zip=True,
    )
    assert ok_rep.zip_path is not None
    assert ok_rep.zip_path.is_file()

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes - 1)
    with pytest.raises(BuildError, match="exceeds total archive budget"):
        build_app(
            core,
            manifests,
            "brand_x",
            "WEB",
            "prod",
            tmp_path / "over_limit",
            package_zip=True,
        )


def test_build_profile_tokens_in_python_lib_and_channel_treeshaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path)

    out_web = tmp_path / "dist_web"
    rep_web = build_app(
        core, manifests, "brand_x", "WEB", "prod", out_web, package_zip=True
    )
    out_voice = tmp_path / "dist_voice"
    rep_voice = build_app(
        core,
        manifests,
        "brand_x",
        "VOICE_TELEPHONY",
        "prod",
        out_voice,
        package_zip=True,
    )
    assert rep_web.zip_path is not None
    assert rep_voice.zip_path is not None

    cb_rel = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
    with zipfile.ZipFile(rep_web.zip_path) as zf:
        assert not any(
            n.startswith(("python_lib/", "agent/python_lib/"))
            for n in zf.namelist()
        )
        web_cb = zf.read(f"agent/{cb_rel}").decode("utf-8")
        assert "python_lib/web_only.py" in web_cb
        for mod in [
            m
            for m in list(sys.modules)
            if m == "python_lib" or m.startswith("python_lib.")
        ]:
            monkeypatch.delitem(sys.modules, mod, raising=False)
        ns: dict[str, object] = {}
        exec(web_cb, ns)
        label, greeting = ns["run"]()  # type: ignore[operator]
        expected_name = 'O\'Brien "Café"\nLine2 — 日本語'
        assert label == expected_name
        assert greeting == f"Welcome to {expected_name}, Alice!"

    with zipfile.ZipFile(rep_voice.zip_path) as zf:
        assert not any(
            n.startswith(("python_lib/", "agent/python_lib/"))
            for n in zf.namelist()
        )
        voice_cb = zf.read(f"agent/{cb_rel}").decode("utf-8")
        assert "python_lib/web_only.py" not in voice_cb


def test_build_zip_with_python_lib_env_var_booleans_and_determinism(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    rep1 = build_app(
        core,
        manifests,
        "brand_x",
        "WEB",
        "prod",
        tmp_path / "out1",
        package_zip=True,
    )
    rep2 = build_app(
        core,
        manifests,
        "brand_x",
        "WEB",
        "prod",
        tmp_path / "out2",
        package_zip=True,
    )
    assert rep1.zip_path is not None
    assert rep2.zip_path is not None

    sha1 = hashlib.sha256(rep1.zip_path.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(rep2.zip_path.read_bytes()).hexdigest()
    assert sha1 == sha2

    with zipfile.ZipFile(rep1.zip_path) as zf:
        app_cfg = json.loads(zf.read("agent/app.json").decode("utf-8"))
        assert (
            app_cfg["loggingSettings"]["bigqueryExportSettings"]["enabled"]
            is True
        )
        decls = {
            d["name"]: d["schema"]["default"]
            for d in app_cfg["variableDeclarations"]
        }
        assert decls["feature_flag"] is True
        assert decls["api_host"] == "api.prod.example.com"


def test_cli_build_native_python_env_zip_e2e(tmp_path: Path) -> None:
    r_help = _run_build_cli(["build", "--help"])
    assert r_help.returncode == 0, r_help.stderr
    assert "--native-python-env" in r_help.stdout

    core, manifests = _make_python_lib_build_workspace(tmp_path)
    out_native = tmp_path / "cli_native"
    r_build = _run_build_cli(
        [
            "build",
            "--core-dir",
            str(core),
            "--manifests-dir",
            str(manifests),
            "--profile",
            "brand_x",
            "--channel",
            "WEB",
            "--env",
            "prod",
            "--out",
            str(out_native),
            "--native-python-env",
            "--zip",
        ]
    )
    assert r_build.returncode == 0, r_build.stderr
    assert (out_native / "pythonEnvFiles" / "pythonEnvFiles.yaml").is_file()
    cb_rel = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
    assert BUNDLE_SENTINEL_NAME not in (out_native / cb_rel).read_text("utf-8")

    zips = list(out_native.glob("*.zip"))
    assert len(zips) == 1
    with zipfile.ZipFile(zips[0]) as zf:
        assert "agent/pythonEnvFiles/pythonEnvFiles.yaml" in zf.namelist()
        assert not any(
            n.startswith(("python_lib/", "agent/python_lib/"))
            for n in zf.namelist()
        )
        assert BUNDLE_SENTINEL_NAME not in zf.read(f"agent/{cb_rel}").decode(
            "utf-8"
        )


def test_build_app_rejects_symlinks_in_core_python_lib(tmp_path: Path) -> None:
    secret = tmp_path / "outside_secret.py"
    secret.write_text(
        "SECRET = 'EXFILTRATED_VIA_BUILD_APP'\n", encoding="utf-8"
    )
    core, manifests = _make_python_lib_build_workspace(tmp_path / "ws")
    os.symlink(secret, core / "python_lib" / "leak.py")
    cb = (
        core
        / "agents"
        / "root_agent"
        / "before_model_callbacks"
        / "cb_leak"
        / "python_code.py"
    )
    cb.parent.mkdir(parents=True)
    cb.write_text(
        "import python_lib.leak\ndef run():\n    return python_lib.leak.SECRET\n",
        encoding="utf-8",
    )

    with pytest.raises((BuildError, PythonBundlerError, ValueError)):
        build_app(
            core,
            manifests,
            "brand_x",
            "WEB",
            "prod",
            tmp_path / "dist_leak",
            package_zip=True,
        )


def test_cli_build_non_utf8_python_lib_clean_error(tmp_path: Path) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path / "cli_enc")
    (core / "python_lib" / "bad_enc.py").write_bytes(b"\xff\xfe\x00invalid\n")
    r = _run_build_cli(
        [
            "build",
            "--core-dir",
            str(core),
            "--manifests-dir",
            str(manifests),
            "--profile",
            "brand_x",
            "--channel",
            "WEB",
            "--env",
            "prod",
            "--out",
            str(tmp_path / "cli_enc_out"),
        ]
    )
    assert r.returncode != 0
    assert "Traceback" not in r.stderr


def test_build_app_rejects_syntax_errors_in_native_and_unimported_python_lib(
    tmp_path: Path,
) -> None:
    core_native, manifests_native = _make_python_lib_build_workspace(
        tmp_path / "ws_native"
    )
    (core_native / "python_lib" / "branding.py").write_text(
        "def broken_native(:\n    pass\n", encoding="utf-8"
    )
    with pytest.raises(BuildError):
        build_app(
            core_native,
            manifests_native,
            "brand_x",
            "WEB",
            "prod",
            tmp_path / "dist_native_broken",
            package_zip=True,
            native_python_env=True,
        )

    core_unused, manifests_unused = _make_python_lib_build_workspace(
        tmp_path / "ws_unused"
    )
    (core_unused / "python_lib" / "unused_broken.py").write_text(
        "def broken_unused(:\n    pass\n", encoding="utf-8"
    )
    with pytest.raises(BuildError):
        build_app(
            core_unused,
            manifests_unused,
            "brand_x",
            "WEB",
            "prod",
            tmp_path / "dist_unused_broken",
            package_zip=True,
        )


def test_build_app_preserves_custom_python_env_entries_and_rejects_top_level_return(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path / "ws_custom")
    env_dir = core / "pythonEnvFiles"
    (env_dir / "content").mkdir(parents=True)
    (env_dir / "content" / "custom.py").write_text(
        "CUSTOM = True\n", encoding="utf-8"
    )
    (env_dir / "pythonEnvFiles.yaml").write_text(
        yaml.dump(
            {
                "pythonEnvFiles": [
                    {
                        "name": "python-lib-branding",
                        "filePath": "content/custom.py",
                    }
                ]
            },
            default_flow_style=False,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "dist_custom"
    build_app(
        core,
        manifests,
        "brand_x",
        "WEB",
        "prod",
        out_dir,
        package_zip=True,
    )
    manifest = yaml.safe_load(
        (out_dir / "pythonEnvFiles" / "pythonEnvFiles.yaml").read_text(
            encoding="utf-8"
        )
    )
    entries = manifest["pythonEnvFiles"]
    by_path = {e["filePath"]: e for e in entries}
    assert "content/custom.py" in by_path
    assert by_path["content/custom.py"]["name"] == "python-lib-branding"
    assert "content/python_lib/branding.py" in by_path
    assert (
        by_path["content/python_lib/branding.py"]["name"]
        != "python-lib-branding"
    )

    core_bad, manifests_bad = _make_python_lib_build_workspace(
        tmp_path / "ws_bad_return"
    )
    (core_bad / "python_lib" / "branding.py").write_text(
        "return 1\n", encoding="utf-8"
    )
    with pytest.raises(BuildError):
        build_app(
            core_bad,
            manifests_bad,
            "brand_x",
            "WEB",
            "prod",
            tmp_path / "dist_bad_return",
            package_zip=True,
        )
