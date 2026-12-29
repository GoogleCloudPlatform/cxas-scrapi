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

import functools
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from cxas_scrapi.build import builder as builder_mod
from cxas_scrapi.build import distribution as distribution_mod
from cxas_scrapi.build import output_fs as output_fs_mod
from cxas_scrapi.build.app_config import merge_app_config
from cxas_scrapi.build.builder import (
    MAX_TOTAL_ARCHIVE_BYTES,
    BuildError,
    build_all,
    build_app,
)
from cxas_scrapi.build.manifests import ManifestError
from cxas_scrapi.build.output_fs import is_build_output
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    CONTRACT_SCHEMA_VERSION,
    BuildManifest,
)
from cxas_scrapi.core.python_bundler import (
    BUNDLE_START_MARKER,
    PythonBundlerError,
)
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
from tests.cxas_scrapi import build_fixtures as _bf

_API_TPL = _bf.API_TEMPLATE
_WS, _ws = _bf.BuildWorkspace, _bf.make_build_workspace
_rj, _ry, _write = _bf.read_json, _bf.read_yaml, _bf.write_file
_ID1 = "profiles/profile_1/identity.yaml"
_POL1 = "profiles/profile_1/channel_policy.yaml"
_PY = "tools/active_tool/python_function/python_code.py"
_GI = "global_instruction.txt"
_LANG_EN_ES = {
    "defaultLanguageCode": "en",
    "supportedLanguageCodes": ["en", "es"],
    "enableMultilingualSupport": True,
}


def _rt(p: Path) -> str:
    return p.read_text("utf-8")


def _fail(ws: _WS, match: str, out: str | Path = "out", **kw: Any) -> str:
    with pytest.raises(BuildError, match=match) as exc_info:
        ws.build(out, **kw)
    return str(exc_info.value)


def _zip_names(zp: Path | None) -> set[str]:
    assert zp is not None
    with zipfile.ZipFile(zp, "r") as zf:
        return set(zf.namelist())


def _zip_read(zp: Path | None, member: str) -> str:
    assert zp is not None
    with zipfile.ZipFile(zp, "r") as zf:
        return zf.read(member).decode("utf-8")


def _put(ws: _WS, files: dict[str, Any], *, manifest: bool = False) -> None:
    for rel, body in files.items():
        (ws.m if manifest else ws.w)(rel, body)


def _snap_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def voice_report(tmp_path: Path) -> Any:
    ws, out1 = _ws(tmp_path), tmp_path / "out1"
    r1 = build_all(ws.core, ws.manifests, out1, "prod", package_zip=True)
    assert len(r1) == 3
    assert r1[1].out_dir == out1 / "profile_1/voice_telephony"
    return r1[1]


def test_channel_settings(tmp_path: Path, voice_report: Any) -> None:
    out1 = tmp_path / "out1"
    p1v = voice_report.out_dir
    assert (p1v / "tools/active_tool").exists()
    aj = _rj(p1v / "app.json")
    assert aj["rootAgent"] == "custom_entry"
    assert (
        _rj(out1 / "profile_1/digital_app/app.json")["rootAgent"]
        == "default_agent"
    )
    assert (
        aj["audioProcessingConfig"]["synthesizeSpeechConfigs"]["en"]["voice"]
        == "en-US-Standard-A"
    )
    assert aj["languageSettings"] == _LANG_EN_ES
    env_e = {
        "some_key": "val1",
        "api": _API_TPL,
        "overridden_key": "prod_val",
        "nested": {"keep": 1, "replace": 2},
    }
    assert _rj(p1v / "environment.json") == env_e


def test_rendered_voice_content(voice_report: Any) -> None:
    p1v = voice_report.out_dir
    gr = _rj(p1v / "guardrails/profile_guardrail/profile_guardrail.json")
    assert (
        gr["llmPolicy"]["prompt"]
        == "Guardrail for Profile One (Checking Account)."
    )
    gi = _rt(p1v / _GI)
    assert "# Profile: Profile One" in gi
    assert "[US-en] disclosure: Regulated disclosure." in gi
    assert "URL: https://api.example.com/profile-1/prod/auth" in gi
    assert "Support: https://support.profile1.example.com" in gi
    assert "Routing: https://core.profile1.example.com" in gi


def test_voice_deployment(voice_report: Any) -> None:
    rv = voice_report
    p1v = rv.out_dir
    dep = _ry(p1v / "deployments/voice-telephony.yaml")
    assert dep["profileId"] == "profile_1"
    assert dep["channelProfile"]["channelType"] == "GOOGLE_TELEPHONY_PLATFORM"
    assert dep["entryAgent"] == "custom_entry"
    assert rv.channel == "VOICE_TELEPHONY"
    assert rv.zip_path is not None
    assert rv.zip_path.is_file()
    names = _zip_names(rv.zip_path)
    assert "agent/app.json" in names
    assert "agent/deployments/voice-telephony.yaml" not in names


def test_voice_manifest_and_brand_variables(voice_report: Any) -> None:
    rv = voice_report
    p1v = rv.out_dir
    assert rv.manifest_path == p1v / BUILD_MANIFEST_FILENAME
    assert rv.manifest_path.is_file()
    bm = BuildManifest.load_json(rv.manifest_path)
    assert bm.schema_version == CONTRACT_SCHEMA_VERSION
    assert (bm.member.profile_id, bm.member.channel, bm.member.environment) == (
        "profile_1",
        "VOICE_TELEPHONY",
        "prod",
    )
    assert rv.brand_variables["profile_display_name"] == "Profile One"
    assert rv.brand_variables["profile_channel"] == "VOICE_TELEPHONY"


def test_build_all_determinism_across_mtimes(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    out1, out2 = tmp_path / "out1", tmp_path / "out2"
    r1 = build_all(ws.core, ws.manifests, out1, "prod", package_zip=True)
    os.utime(ws.core / "app.json", (1_750_000_000, 1_750_000_000))
    r2 = build_all(ws.core, ws.manifests, out2, "prod", package_zip=True)
    assert _snap_tree(out1) == _snap_tree(out2)
    z1 = [r.zip_path.read_bytes() for r in r1 if r.zip_path is not None]
    z2 = [r.zip_path.read_bytes() for r in r2 if r.zip_path is not None]
    assert z1 == z2


def test_build_app_error_cases_and_bad_templates(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _fail(ws, "not permitted", "o1", profile="profile_2", ch="VOICE_TELEPHONY")
    _fail(ws, "does not exist", "o2", core=tmp_path / "no_core")
    _fail(ws, "must not overlap", ws.core / "nested_out")
    _fail(ws, "overlap", ws.manifests)
    assert (ws.manifests / _ID1).is_file()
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
        _fail(ws, ".", f"o_{name}", env=name)
    ws.w("app.json", '{"displayName": "@@profile.display_name@@",}')
    _fail(ws, r"(?i)json", "o_json")
    (ws.core / "app.json").unlink()
    _fail(ws, "No recognized app manifest", "o_no_app")
    ws.w("app.json", '{"displayName":"App","rootAgent":"default_agent"}')
    ws.w("deployments", "not-a-dir")
    msg = _fail(ws, "Cannot create deployments", "o_dep")
    assert ".tmp-" not in msg
    (ws.core / "deployments").unlink()
    for pol in (ws.manifests / "profiles").glob("*/channel_policy.yaml"):
        pol.unlink()
    with pytest.raises(BuildError, match="must not overlap"):
        build_all(ws.core, ws.manifests, ws.core, "prod")


_U = "Unresolved placeholders"
_BAD_TOKEN_CASES = [
    ("Inline {@startModality_Voice}bad{@endModality_Voice}.\n", "own line"),
    ("Missing @@profile.nonexistent@@.\n", _U),
    ("Broken @@env.missing@@\n", _U),
    ("Broken @@routing.bad@@\n", _U),
    ("@@env.api:users\n@@profile.display_name@@\n", "unclosed placeholders"),
    ("{@startModality_Voice}\nUnclosed\n", "Unbalanced modality tags"),
    ("{@startModality_Voice}\n{@endModality_Text}\n", "mismatched modality"),
]


@pytest.mark.parametrize(("content", "err"), _BAD_TOKEN_CASES)
def test_malformed_tokens_and_modalities_fail_fast(
    tmp_path: Path, content: str, err: str
) -> None:
    ws = _ws(tmp_path)
    ws.w("global_instruction.txt", content)
    _fail(ws, err)


def test_merge_app_config_semantics_and_immutability() -> None:
    tgt = {"k": [1, 2], "n": {"k": {"a": [10]}, "r": ["old"]}}
    ovr = {"add": {"x": [100]}, "n": {"b": {"c": [20]}, "r": ["new"]}}
    m = merge_app_config(tgt, ovr, delete_none=False)
    exp_n = {"k": {"a": [10]}, "b": {"c": [20]}, "r": ["new"]}
    assert m == {"k": [1, 2], "add": {"x": [100]}, "n": exp_n}
    for lst in (m["k"], m["add"]["x"], m["n"]["k"]["a"], m["n"]["b"]["c"]):
        lst.append(9)
    m["n"]["r"].append("x")
    m["n"]["extra"] = True
    assert tgt == {"k": [1, 2], "n": {"k": {"a": [10]}, "r": ["old"]}}
    assert ovr == {"add": {"x": [100]}, "n": {"b": {"c": [20]}, "r": ["new"]}}
    base = {"n": "B", "d": "X", "g": ["1", "2"], "a": {"t": 1, "m": {"x": 1}}}
    l1 = {
        "d": None,
        "z": None,
        "g": ["3"],
        "a": {"t": 2, "m": None},
        "f": {"k": 1, "drop": None},
    }
    l2 = {"g": [], "tz": {"z": "NY"}}
    am = merge_app_config(
        merge_app_config(merge_app_config(base, l1), None), l2
    )
    assert am == {
        "n": "B",
        "g": [],
        "a": {"t": 2},
        "tz": {"z": "NY"},
        "f": {"k": 1},
    }
    am["g"].append("x")
    am["a"]["t"], am["f"]["k"] = 9, 0
    assert (base["g"], base["a"]["t"], l2["g"]) == (["1", "2"], 1, [])
    assert l1["f"] == {"k": 1, "drop": None}


def test_yaml_token_rendering_special_chars_openapi_and_verbatim_untouched(
    tmp_path: Path,
) -> None:
    ws, tricky = _ws(tmp_path), 'Acme: "Prime" Bank\nLine 2'
    ws.edit_m(_ID1, lambda d: d.__setitem__("display_name", tricky))
    api_v2 = "https://api.profile1.example.com/v2"
    ws.edit_m(_POL1, lambda d: d["api_routing"].__setitem__("api_base", api_v2))
    verbatim = "# Preserved @@profile.display_name@@\nopenapi:   '3.0.3'\ninfo:\n  title:   Static   Schema\n  description: Mentions tools in prose only\n"
    oa_dir = "tools/active_tool/open_api_tool"
    _put(
        ws,
        {
            "agents/default_agent/metadata.yaml": 'title: "@@profile.display_name@@"\n',
            f"{oa_dir}/open_api_schema.yaml": 'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@ API"\nservers:\n  - url: "@@routing.api_base@@"\n',
            f"{oa_dir}/static_schema.yaml": verbatim,
        },
    )
    out = ws.build("out_yaml").out_dir
    assert _ry(out / "agents/default_agent/metadata.yaml")["title"] == tricky
    oa = _ry(out / f"{oa_dir}/open_api_schema.yaml")
    assert oa["info"]["title"] == f"{tricky} API"
    assert oa["servers"] == [{"url": "https://api.profile1.example.com/v2"}]
    srel = f"{oa_dir}/static_schema.yaml"
    assert _rt(out / srel) == verbatim
    ws.w(f"{oa_dir}/bad_unquoted.yaml", "url: @@routing.api_base@@\n")
    _fail(ws, r"bad_unquoted\.yaml", "out_bad")


def test_dict_key_placeholder_substitution_entry_agent_and_duplicates(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(
        _ID1,
        lambda d: d["profile_variables"]["lexicon"].__setitem__(
            "display_key", "displayName"
        ),
    )
    ws.edit_m(
        _POL1,
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", "Profile One Support"
        ),
    )
    _put(
        ws,
        {
            "agents/support_agent/support_agent.json": '{"@@profile.lexicon.display_key@@":"@@profile.display_name@@ Support"}',
            "agents/default_agent/key_tokens.json": '{"@@profile.profile_id@@_key":"@@profile.display_name@@"}',
            "agents/default_agent/key_tokens.yaml": '"@@profile.profile_id@@_yaml": "@@profile.display_name@@"\n200:\n  ok: true\n',
        },
    )
    out_ok = ws.build("out_ok", ch="VOICE_TELEPHONY").out_dir
    assert _rj(out_ok / "app.json")["rootAgent"] == "Profile One Support"
    sup = _rj(out_ok / "agents/support_agent/support_agent.json")
    assert sup["displayName"] == "Profile One Support"
    kj = _rj(out_ok / "agents/default_agent/key_tokens.json")
    assert kj == {"profile_1_key": "Profile One"}
    ky = _ry(out_ok / "agents/default_agent/key_tokens.yaml")
    assert ky == {"profile_1_yaml": "Profile One", 200: {"ok": True}}
    ws.w("agents/default_agent/key_tokens.json", '{"@@unknown.key@@":"x"}')
    _fail(ws, "Unresolved placeholders", "out_bad_k")
    (ws.core / "agents/default_agent/key_tokens.json").unlink()
    ws.w("environment.json", '{"Profile One":1,"@@profile.display_name@@":2}')
    _fail(ws, "Duplicate key 'Profile One'", "out_dup_json")
    ws.w("environment.json", "{}\n")
    ws.w(
        "agents/default_agent/dup.yaml",
        'Profile One: 1\n"@@profile.display_name@@": 2\n',
    )
    _fail(ws, "Duplicate key 'Profile One'", "out_dup_yaml")


def test_atomic_build_failure_marker_and_rebuild_preserve_out_dir_and_zip(
    tmp_path: Path,
) -> None:
    ws, out = _ws(tmp_path), tmp_path / "atomic_out"
    out.mkdir()
    r1 = ws.build(out, zip_=True)
    assert (out / ".cxas-build-output").is_file()
    names = _zip_names(r1.zip_path)
    assert "agent/app.json" in names
    assert not ({".cxas-build-output", "agent/.cxas-build-output"} & names)
    assert r1.zip_path is not None
    good_zip, good_gi = r1.zip_path.read_bytes(), _rt(out / _GI)
    orig_gi = _rt(ws.core / _GI)
    ws.w(_GI, "Broken @@profile.missing@@\n")
    _fail(ws, "Unresolved placeholders", out, zip_=True)
    assert _rt(out / _GI) == good_gi
    assert r1.zip_path.read_bytes() == good_zip
    assert [p.name for p in out.parent.iterdir() if ".tmp-" in p.name] == []
    ws.w(_GI, orig_gi)
    ws.build(out)
    assert (out / ".cxas-build-output").is_file()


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
    ws, out = _ws(tmp_path), tmp_path / "out"
    outside, core, manifests = (
        _write(tmp_path / "secret.txt", "keep"),
        ws.core,
        ws.manifests,
    )
    guard: Path | None = None
    if mode == "core_file":
        (ws.core / "leak.txt").symlink_to(outside)
    elif mode == "core_root":
        (core := tmp_path / "core_link").symlink_to(ws.core)
    elif mode == "man_file":
        (ws.manifests / "profiles/profile_1/extra.yaml").symlink_to(outside)
    elif mode == "man_root":
        (manifests := tmp_path / "man_link").symlink_to(ws.manifests)
    elif mode == "out_sym":
        guard = _write(tmp_path / "victim/precious.txt", "keep")
        out.symlink_to(guard.parent)
    elif mode == "out_file":
        guard = _write(out, "keep")
    elif mode in ("out_unrel", "out_sym_m"):
        guard = _write(out / "thesis.docx", "keep")
        if mode == "out_sym_m":
            (out / ".cxas-build-output").symlink_to(guard)
    _fail(ws, match, out, core=core, manifests=manifests)
    assert guard is None or _rt(guard) == "keep"
    assert not [
        p for p in tmp_path.iterdir() if ".tmp-" in p.name or ".bak-" in p.name
    ]


def test_app_yml_voice_package(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    yml = 'displayName: "@@profile.display_name@@"\nrootAgent: default_agent\n'
    ws.w("app.yml", yml)
    rep = ws.build("out_yml", ch="VOICE_TELEPHONY", zip_=True)
    assert "agent/app.yml" in _zip_names(rep.zip_path)
    staged = yaml.safe_load(_zip_read(rep.zip_path, "agent/app.yml"))
    assert staged["displayName"] == "Profile One"
    assert staged["rootAgent"] == "custom_entry"
    assert staged["languageSettings"]["supportedLanguageCodes"] == ["en", "es"]


def test_text_only_yaml12_country_no(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w("app.json", '{"displayName":"Sample App","rootAgent":"default_agent"}')
    no_files = {
        "profiles/profile_no/identity.yaml": "profile_id: profile_no\ndisplay_name: Nordic\nprofile_variables:\n  lexicon:\n    account: Konto\n  urls:\n    support: https://support.nordic.example.com\nsettings:\n  languages: [en, no]\n",
        "profiles/profile_no/channel_policy.yaml": "profile_id: profile_no\nsupported_countries: [NO]\napi_routing:\n  core_api: https://core.nordic.example.com\nchannels:\n  DIGITAL_APP:\n    supported_modalities: [TEXT]\n",
        "locales/content_blocks.yaml": "blocks:\n  profile_no:\n    NO:\n      no:\n        disclosure: Norsk informasjon.\n",
    }
    _put(ws, no_files, manifest=True)
    out_no = ws.build("out_no", profile="profile_no").out_dir
    app_no = _rj(out_no / "app.json")
    assert "audioProcessingConfig" not in app_no
    exp_ls = {**_LANG_EN_ES, "supportedLanguageCodes": ["en", "no"]}
    assert app_no["languageSettings"] == exp_ls
    dep_no = _ry(out_no / "deployments/digital-app.yaml")
    assert dep_no["supportedCountries"] == ["NO"]
    assert dep_no["supportedLanguages"] == ["en", "no"]
    assert "[NO-no] disclosure: Norsk informasjon." in _rt(out_no / _GI)


def test_unicode_app_and_binary_asset(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w(_PY, "def active_tool() -> str:\n    return 'ok'\n")
    tricky = 'Acme "Prime" \\ Bank äöüß€\nLine 2'
    id_uni = {
        "profile_id": "profile_1",
        "display_name": tricky,
        "profile_variables": {
            "legal_entity": 'Acme "Legal" GmbH & Co. KG \\ €',
            "lexicon": {"account": 'Giro "Konto" \\ äöüß€'},
            "urls": {"support": "https://example.de/hilfe?q=äöü&a=1"},
        },
    }
    ws.m(_ID1, id_uni)
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x80\x81"
    (ws.core / "logo.png").write_bytes(png)
    app_null = '{"displayName":"@@profile.display_name@@","rootAgent":"default_agent","audioProcessingConfig":null,"languageSettings":null}'
    ws.w("app.json", app_null)
    out_bin = ws.build("out_bin").out_dir
    raw_app = _rt(out_bin / "app.json")
    assert "äöüß€" in raw_app
    assert "\\u00e4" not in raw_app
    assert _rj(out_bin / "app.json")["displayName"] == tricky
    assert (out_bin / "logo.png").read_bytes() == png


def test_env_json_overrides_without_base_and_unicode_dep(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "environment.json").unlink()
    out1 = ws.build("out1").out_dir
    exp1 = {
        "api": _API_TPL,
        "overridden_key": "prod_val",
        "nested": {"replace": 2},
    }
    assert _rj(out1 / "environment.json") == exp1
    ws.edit_m(_ID1, lambda d: d.__setitem__("display_name", "Nordic ÅÄÖ Bank"))
    ws.w("environment.json", '{"agents":{"default_agent":{"temp":0.5}}}')
    ovr = {
        "tools": {"active_tool": {"endpoint": "https://active.local"}},
        "agents": {"default_agent": {"kept": True}},
    }
    ws.env_prod(env_vars=ovr, app={"displayName": "From Env App"})
    (ws.core / "app.json").unlink()
    ws.w("app.yaml", "# empty app config\n")
    out2 = ws.build("out2", ch="VOICE_TELEPHONY").out_dir
    app = _ry(out2 / "app.yaml")
    speech = app["audioProcessingConfig"]["synthesizeSpeechConfigs"]
    assert app["displayName"] == "From Env App"
    assert app["rootAgent"] == "custom_entry"
    assert speech["en"]["voice"] == "en-US-Standard-A"
    assert app["languageSettings"] == _LANG_EN_ES
    env_out = _rj(out2 / "environment.json")
    assert env_out["agents"] == {"default_agent": {"temp": 0.5, "kept": True}}
    assert env_out["tools"] == ovr["tools"]
    dep_txt = _rt(out2 / "deployments/voice-telephony.yaml")
    assert "Nordic ÅÄÖ Bank VOICE_TELEPHONY" in dep_txt


def test_yaml_anchor_merges_overrides_and_nested_duplicates(
    tmp_path: Path,
) -> None:
    nested_doc = "defaults:\n  api: &base\n    retries: 3\noperation:\n  <<: *base\n  title: x\n"
    list_doc = "defaults:\n  - &base\n      retries: 3\noperation:\n  <<: *base\n  title: x\n"
    dup_doc = "defaults:\n  api: &base\n    retries: 3\n    retries: 5\noperation:\n  <<: *base\n  title: x\n"
    for doc in (nested_doc, list_doc):
        op = yaml.load(doc, Loader=UniqueKeyYaml12SafeLoader)["operation"]
        assert op == {"retries": 3, "title": "x"}
    err = yaml.constructor.ConstructorError
    with pytest.raises(err, match="Duplicate mapping key 'retries'"):
        yaml.load(dup_doc, Loader=UniqueKeyYaml12SafeLoader)
    ws, base = _ws(tmp_path), "tools/active_tool/open_api_tool"
    tok = 'title: "@@profile.display_name@@"'
    anchor_files = {
        f"{base}/schema.yaml": 'x-defaults: &def\n  timeout: 30\n  retries: 3\nx-extra: &extra\n  timeout: 45\n  region: eu\ninfo:\n  title: "@@profile.display_name@@ API"\n  <<: [*def, *extra]\n  timeout: 60\n',
        f"{base}/nested.yaml": 'grand: &grand\n  timeout: 10\n  retries: 1\nparent: &parent\n  <<: *grand\n  timeout: 20\n  region: eu\nprod:\n  <<: *parent\n  title: "@@profile.display_name@@"\n  timeout: 30\n',
        f"{base}/nested_anchor.yaml": nested_doc.replace("title: x", tok),
        f"{base}/list_anchor.yaml": list_doc.replace("title: x", tok),
    }
    _put(ws, anchor_files)
    out_base = ws.build("out").out_dir / base
    assert _ry(out_base / "schema.yaml")["info"] == {
        "title": "Profile One API",
        "timeout": 60,
        "retries": 3,
        "region": "eu",
    }
    assert _ry(out_base / "nested.yaml")["prod"] == {
        "timeout": 30,
        "retries": 1,
        "region": "eu",
        "title": "Profile One",
    }
    for name in ("nested_anchor.yaml", "list_anchor.yaml"):
        assert _ry(out_base / name)["operation"] == {
            "retries": 3,
            "title": "Profile One",
        }
    ws.w(f"{base}/dup_nested.yaml", dup_doc.replace("title: x", tok))
    _fail(ws, "Duplicate mapping key 'retries'", "out_dup")


_BAD_YAML_CASES = [
    (
        'x-defaults: &def\n  retries: 3\ninfo:\n  title: "@@profile.display_name@@ API"\n  <<: *def\n  timeout: 10\n  timeout: 20\n',
        "Duplicate mapping key 'timeout'",
    ),
    (
        'info:\n  title: "@@profile.display_name@@"\n  <<: {x: 1, x: 2}\n  y: 3\n',
        "Duplicate mapping key 'x'",
    ),
    ('title: "@@profile.display_name@@"\n? [1, 2]\n: x\n', r"(?i)unhashable"),
]


@pytest.mark.parametrize(("yaml_body", "match"), _BAD_YAML_CASES)
def test_yaml_duplicate_and_unhashable_keys_fail_fast(
    tmp_path: Path, yaml_body: str, match: str
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/bad.yaml", yaml_body)
    _fail(ws, match)


def test_env_app_block_merge_order_tokens_profile_precedence_and_errors(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    app_base = '{"displayName":"Base App","description":"Drop","rootAgent":"default_agent","guardrails":["core_guardrail"],"metadata":{"filename":"report.json"},"audioProcessingConfig":{"inactivityTimeout":"120s"},"timeZoneSettings":{"timeZone":"UTC"}}'
    ws.w("app.json", app_base)
    m0 = _rj(ws.build("no_app_1").out_dir / "app.json")["metadata"]
    assert m0 == {"filename": "report.json"}
    env_app = '  displayName: "@@profile.display_name@@ @@build.environment@@"\n  description: null\n  rootAgent: default_agent\n  guardrails:\n    - voice_guardrail\n  timeZoneSettings:\n    timeZone: America/New_York\n  audioProcessingConfig:\n    inactivityTimeout: 300s\n    synthesizeSpeechConfigs:\n      en:\n        voice: env-override-should-lose\n  languageSettings:\n    defaultLanguageCode: de\n    supportedLanguageCodes: [de]\n'
    ws.env_prod(app=env_app)
    app = _rj(ws.build("out_order", ch="VOICE_TELEPHONY").out_dir / "app.json")
    audio = app["audioProcessingConfig"]
    assert "description" not in app
    assert app["displayName"] == "Profile One prod"
    assert app["guardrails"] == ["voice_guardrail"]
    assert app["timeZoneSettings"] == {"timeZone": "America/New_York"}
    assert audio["inactivityTimeout"] == "300s"
    assert audio["synthesizeSpeechConfigs"]["en"]["voice"] == "en-US-Standard-A"
    assert app["rootAgent"] == "custom_entry"
    assert app["languageSettings"] == _LANG_EN_ES
    sch = {
        "type": "OBJECT",
        "properties": {"first_name": {"type": "STRING"}},
        "default": {"my_snake_key": 1},
    }
    app_ov = {
        "metadata": {"my_snake_key": "ok"},
        "variableDeclarations": [{"name": "user_profile", "schema": sch}],
    }
    ws.env_prod(app=app_ov)
    m_app = _rj(ws.build("out_maps", profile="profile_2").out_dir / "app.json")
    assert m_app["metadata"] == {
        "filename": "report.json",
        "my_snake_key": "ok",
    }
    d0 = m_app["variableDeclarations"][0]["schema"]["default"]
    assert d0 == {"my_snake_key": 1}

    ws.env_prod(app='  displayName: "@@profile.does_not_exist@@"\n')
    _fail(ws, r"config\.yaml:.*Unresolved", "out_bad_tok")
    ws.edit_m(_POL1, lambda d: d["api_routing"].__setitem__("bad_key", "etag"))
    ws.env_prod(app='  "@@routing.bad_key@@": "abc"\n')
    _fail(ws, r"config\.yaml:.*Forbidden key 'app\.etag'", "out_forbid")
    (ws.core / "app.json").unlink()
    ws.env_prod(app={"displayName": "Orphan App"})
    _fail(ws, r"config\.yaml.*no app config", "out_missing_app")


@pytest.mark.parametrize("filename", ["app.json", "app.yaml", "app.yml"])
def test_env_app_block_parity_across_json_yaml_yml_and_anchors(
    tmp_path: Path, filename: str
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    ws.w(filename, {"displayName": "Core App", "rootAgent": "default_agent"})
    raw_env = f'env_vars:\n  api: {_API_TPL}\n  anchor_src: &audio_base\n    inactivityTimeout: 120s\noverrides:\n  app.json:\n    timeZoneSettings:\n      timeZone: Europe/Oslo\n    audioProcessingConfig:\n      <<: *audio_base\n      inactivityTimeout: 300s\n    variableDeclarations:\n      - name: country\n        schema:\n          type: STRING\n          default: "NO"\n'
    ws.env_prod(raw=raw_env)
    out = ws.build(
        f"out_{filename.replace('.', '_')}", profile="profile_2"
    ).out_dir
    reader = _rj if filename.endswith(".json") else _ry
    merged = reader(out / filename)
    assert merged["displayName"] == "Core App"
    assert merged["timeZoneSettings"] == {"timeZone": "Europe/Oslo"}
    assert merged["audioProcessingConfig"] == {"inactivityTimeout": "300s"}
    decls = merged["variableDeclarations"]
    non_profile = [d for d in decls if not d["name"].startswith("profile_")]
    exp_d = {"name": "country", "schema": {"type": "STRING", "default": "NO"}}
    assert non_profile == [exp_d]


_APP_OK = "displayName: App\nrootAgent: default_agent\n"
_BLAME_CASES = [
    (
        _APP_OK,
        "  rootAgent: null\n",
        ("envs/prod/config.yaml", "cannot be null"),
        ("core/app.yaml",),
    ),
    (
        "displayName: App\n",
        None,
        ("core/app.yaml", "missing 'rootAgent'"),
        ("envs/prod/config.yaml",),
    ),
    (
        'displayName: App\nrootAgent: ""\n',
        None,
        ("core/app.yaml", "empty or null"),
        ("envs/prod/config.yaml",),
    ),
]


@pytest.mark.parametrize(("core_yaml", "env_app", "inc", "exc"), _BLAME_CASES)
def test_root_agent_and_app_config_blame_attribution(
    tmp_path: Path,
    core_yaml: str,
    env_app: str | None,
    inc: tuple[str, ...],
    exc: tuple[str, ...],
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "app.json").unlink()
    ws.w("app.yaml", core_yaml)
    if env_app is not None:
        ws.env_prod(app=env_app)
    msg = _fail(ws, ".", "out", ch="DIGITAL_APP")
    assert all(n in msg for n in inc)
    assert not any(f in msg for f in exc)


def test_docs_build_guide_env_app_example_passes_cxas_lint(
    tmp_path: Path,
) -> None:
    ws = _WS(tmp_path, tmp_path / "core", tmp_path / "manifests")
    gr = "guardrails/profile_safety_guardrail/profile_safety_guardrail.json"
    core_f = {
        "app.json": '{"name":"projects/example-prod/locations/us/apps/p1","displayName":"P1","rootAgent":"root_agent","globalInstruction":"global_instruction.txt"}',
        _GI: "Follow @@profile.display_name@@ policies.\n",
        "agents/root_agent/root_agent.json": '{"displayName":"root_agent","instruction":"agents/root_agent/instruction.txt","tools":["end_session"]}',
        "agents/root_agent/instruction.txt": "<role>You are a helpful assistant.</role>\n<persona>Clear and concise.</persona>\n<constraints>Stay on topic. Call {@TOOL: end_session} when done.</constraints>\n",
        "tools/end_session/end_session.json": '{"displayName":"end_session","systemTool":{"name":"end_session","description":"Ends session."}}',
        gr: '{"displayName":"profile_safety_guardrail","enabled":true,"contentFilter":{"bannedContents":["forbidden_phrase"],"matchType":"SIMPLE_STRING_MATCH"},"action":{"respondImmediately":{"responses":[{"text":"Cannot help."}]}}}',
    }
    (tmp_path / ".git").mkdir()
    man_f = {
        _ID1: "profile_id: profile_1\ndisplay_name: Profile One\nsettings:\n  languages: [en]\n  tts_voices:\n    en:\n      voice: en-US-Standard-A\n      speaking_rate: 1.0\n",
        _POL1: "profile_id: profile_1\nsupported_countries: [US]\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
    }
    _write(
        tmp_path / "envs/prod/config.yaml",
        "env_vars:\n  gcp_project: example-prod-{profile_slug}-{env}\n  api: https://api.example.com/{env}/{service}\n  endpoint_region: us-central1\noverrides:\n  app.json:\n    timeZoneSettings:\n      timeZone: America/New_York\n    guardrails: [profile_safety_guardrail]\n    audioProcessingConfig:\n      inactivityTimeout: 300s\n",
    )
    _put(ws, core_f)
    _put(ws, man_f, manifest=True)
    out = ws.build(tmp_path / "out_docs", ch="WEB").out_dir
    cfg, disc, rep = LintConfig(), Discovery(out, out / "evals"), LintReport()
    run_rules(build_registry(), cfg, build_context(out, cfg, disc), disc, rep)
    assert [r for r in rep.results if r.severity == Severity.ERROR] == []


def test_build_zip_rejects_external_openapi_schema_without_mutating_it(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    original = "openapi: 3.0.0\ninfo:\n  title: External\n  version: '1.0'\nservers:\n  - url: $env_var\npaths: {}\n"
    ext_schema = _write(tmp_path / "shared_env.yaml", original)
    _put(
        ws,
        {
            "tools/ext_openapi/ext_openapi.json": '{"displayName":"ext_openapi","openApiTool":{"name":"ext_openapi","openApiSchema":"../../shared_env.yaml"}}',
            "environment.json": '{"tools":{"ext_openapi":{"openApiTool":{"url":"https://api.example.com"}}}}',
        },
    )
    out_dir = tmp_path / "dist/profile_1/digital_app"
    _fail(ws, r"shared_env\.yaml.*(?:escapes|not found)", out_dir, zip_=True)
    assert not out_dir.exists()
    assert _rt(ext_schema) == original


def test_build_zip_preserves_yaml12_strings_when_resolving_env_vars(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(_ID1, lambda d: d.pop("settings", None))
    (ws.core / "app.json").unlink()
    _put(
        ws,
        {
            "app.yaml": "displayName: Nordic App\nrootAgent: default_agent\nmetadata:\n  country: NO\n  opt: no\nvariableDeclarations:\n  - name: api_url\n    schema:\n      type: STRING\n      default: '$env_var'\n",
            "environment.json": '{"app":{"variableDeclarations":[{"name":"api_url","schema":{"default":"https://nordic.example.com"}}]}}',
        },
    )
    rep = ws.build("out_nordic", zip_=True)
    zip_app = yaml.load(
        _zip_read(rep.zip_path, "agent/app.yaml"), Loader=Yaml12SafeLoader
    )
    assert zip_app["metadata"] == {"country": "NO", "opt": "no"}
    assert (
        zip_app["variableDeclarations"][0]["schema"]["default"]
        == "https://nordic.example.com"
    )


@pytest.mark.parametrize(
    ("rel_path", "expected_match"),
    [
        ("agents/default_agent/bad.json", "invalid JSON"),
        ("agents/default_agent/instruction.txt", "cannot read UTF-8 text"),
    ],
)
def test_non_utf8_core_files_raise_build_error_with_source_path(
    tmp_path: Path, rel_path: str, expected_match: str
) -> None:
    ws = _ws(tmp_path)
    _write(ws.core / rel_path, b"\xff\xfe\x80")
    msg = _fail(ws, expected_match, "out_non_utf8")
    assert str(ws.core) in msg
    assert ".tmp-" not in msg


def test_global_instruction_identity_block_and_verbatim_template_syntax(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    v_tone = "Keep @@profile.internal literal."
    v_blk = "Notice @@profile.internal verbatim."
    ws.edit_m(
        _ID1,
        lambda d: d["profile_variables"].__setitem__("tone_guidelines", v_tone),
    )
    blk = f'blocks:\n  profile_1:\n    US:\n      en:\n        disclosure: "{v_blk}"\n'
    ws.m("locales/content_blocks.yaml", blk)
    raw_py = 'F_STR = f"v=@@profile.tone_guidelines@@"\nRF_STR = rf"v=@@profile.tone_guidelines@@"\nB_LIT = b"v=@@profile.tone_guidelines@@"\ndef helper(context) -> str:\n    # @@profile.display_name@@ and {@startChannel_VOICE_TELEPHONY}\n    return f"{context.get_variable(\'profile_display_name\')}"\n'
    files = {
        _GI: "HEADER\n@@profile.identity_block@@\nBody for @@profile.display_name@@\nFOOTER\n",
        f"agents/default_agent/{_GI}": "Nested body for @@profile.display_name@@\n",
        "agents/default_agent/instruction.txt": "Tone: @@profile.tone_guidelines@@\n",
        _PY: raw_py,
    }
    _put(ws, files)
    out = ws.build("out_verbatim", ch="DIGITAL_APP").out_dir
    root_gi = _rt(out / _GI)
    assert root_gi.startswith("HEADER\n# Profile: Profile One\n")
    assert root_gi.endswith("FOOTER\n")
    assert all(s in root_gi for s in (v_tone, v_blk, "Body for Profile One"))
    nested_gi = _rt(out / f"agents/default_agent/{_GI}")
    assert nested_gi == "Nested body for Profile One\n"
    assert "# Profile:" not in nested_gi
    inst_t = _rt(out / "agents/default_agent/instruction.txt")
    assert inst_t == f"Tone: {v_tone}\n"
    assert _rt(out / _PY) == raw_py


def test_build_all_atomic_on_second_target_failure_and_invalid_selection_leaves_no_dirs(
    tmp_path: Path,
) -> None:
    ws, out_root = _ws(tmp_path), tmp_path / "dist_atomic"
    build_all(ws.core, ws.manifests, out_root, "prod")
    gi_path = out_root / f"profile_1/digital_app/{_GI}"
    v1_app = _rt(gi_path)
    ws.w(_GI, "V2 @@profile.display_name@@\n@@env.missing:svc@@\n")
    for root in (out_root, tmp_path / "fresh_atomic_fail"):
        with pytest.raises(BuildError, match="Unresolved"):
            build_all(ws.core, ws.manifests, root, "prod")
    assert _rt(gi_path) == v1_app
    assert not any(".tmp-" in p.name for p in out_root.rglob("*"))
    assert not (tmp_path / "fresh_atomic_fail").exists()
    bad = (
        ("profile_1", "NONEXISTENT_CHANNEL", "prod", BuildError),
        ("no_such_profile", "DIGITAL_APP", "prod", ManifestError),
        ("profile_1", "DIGITAL_APP", "no_such_env", BuildError),
    )
    for idx, (pid, ch, env_name, exc_type) in enumerate(bad):
        nested = tmp_path / f"empty_parent_{idx}"
        with pytest.raises(exc_type):
            ws.build(nested / "a/b/out", profile=pid, ch=ch, env=env_name)
        assert not nested.exists()


def _fail_swap_on_call(monkeypatch: pytest.MonkeyPatch, fail_call: int) -> None:
    real_swap, calls = builder_mod.swap_staging_dir, 0

    def _swap(staging_dir: Path, out_dir: Path) -> Path | None:
        nonlocal calls
        calls += 1
        if calls == fail_call:
            raise OSError("simulated swap failure")
        return real_swap(staging_dir, out_dir)

    monkeypatch.setattr(builder_mod, "swap_staging_dir", _swap)


def _build_leftovers(root: Path) -> list[str]:
    markers = (".tmp-", ".bak-")
    return [
        p.name
        for p in root.rglob("*")
        if p.name.startswith(".cxas-build-stage")
        or any(m in p.name for m in markers)
    ]


def test_build_all_rolls_back_first_target_when_second_swap_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, out_root = _ws(tmp_path), tmp_path / "dist_atomic"
    reps = build_all(ws.core, ws.manifests, out_root, "prod")
    assert len(reps) >= 2
    orig = [_rt(r.out_dir / _GI) for r in reps[:2]]
    ws.w(_GI, "V2 CONTENT @@profile.display_name@@\n")
    _fail_swap_on_call(monkeypatch, 2)
    with pytest.raises(OSError, match="simulated swap failure"):
        build_all(ws.core, ws.manifests, out_root, "prod")
    assert [_rt(r.out_dir / _GI) for r in reps[:2]] == orig
    assert _build_leftovers(out_root) == []


@pytest.mark.parametrize(
    ("mode", "fail_call"),
    [("all_fresh", 2), ("all_existing_empty", 2), ("app_fresh", 1)],
)
def test_swap_failure_leaves_no_fresh_parents_or_staging_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, fail_call: int
) -> None:
    ws, top = _ws(tmp_path), tmp_path / "deep"
    out = top if mode == "all_existing_empty" else top / "nested/out"
    if mode == "all_existing_empty":
        out.mkdir()
    _fail_swap_on_call(monkeypatch, fail_call)
    run = (
        functools.partial(ws.build, out, ch="DIGITAL_APP")
        if mode == "app_fresh"
        else functools.partial(build_all, ws.core, ws.manifests, out, "prod")
    )
    with pytest.raises(OSError, match="simulated swap failure"):
        run()
    if mode == "all_existing_empty":
        assert out.is_dir()
        assert list(out.iterdir()) == []
    else:
        assert not top.exists()
    assert _build_leftovers(tmp_path) == []


def test_build_app_and_build_all_stage_as_sibling_of_each_out_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, seen = _ws(tmp_path), []
    real_prep = builder_mod._prepare_staging_context

    def _spy(*a: Any, **kw: Any) -> Any:
        seen.append(a[1])
        return real_prep(*a, **kw)

    monkeypatch.setattr(builder_mod, "_prepare_staging_context", _spy)
    out_dir = tmp_path / "fresh/nested/app"
    ws.build(out_dir, ch="DIGITAL_APP")
    assert [p.parent for p in seen] == [out_dir.parent]
    seen.clear()
    reports = build_all(ws.core, ws.manifests, tmp_path / "out_root", "prod")
    assert [p.parent for p in seen] == [r.out_dir.parent for r in reports]


def test_is_build_output_requires_regular_non_symlink_marker_file(
    tmp_path: Path,
) -> None:
    m = ".cxas-build-output"
    regular = _write(tmp_path / f"regular/{m}", "anything\n").parent
    missing, directory, symlinked = (tmp_path / n for n in ("m", "d", "s"))
    for p in (missing, directory / m, symlinked):
        p.mkdir(parents=True)
    (symlinked / m).symlink_to(regular / m)
    assert is_build_output(regular)
    assert not any(is_build_output(p) for p in (missing, directory, symlinked))


def test_brand_variables_injected_into_app_json_and_yaml_preserving_user_vars(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _put(
        ws,
        {
            "app.json": '{"displayName":"@@profile.display_name@@","rootAgent":"default_agent","variableDeclarations":[{"name":"API_KEY","description":"User secret","schema":{"type":"STRING","default":"$env_var"}},{"name":["unhashable"],"schema":{"type":"STRING"}},{"name":"profile_display_name","description":"stale","schema":{"type":"STRING","default":"stale"}}]}',
            _PY: 'def fn(context):\n    return context.get_variable("profile_display_name"), context.variables["profile_lexicon_account"], context.variables.get("profile_channel")\n',
        },
    )
    rep = ws.build("out_brand_json", ch="VOICE_TELEPHONY")
    decls = _rj(rep.out_dir / "app.json")["variableDeclarations"]
    by_name = {
        d["name"]: d["schema"] for d in decls if isinstance(d["name"], str)
    }
    exp = {
        "API_KEY": "$env_var",
        "profile_id": "profile_1",
        "profile_display_name": "Profile One",
        "profile_assistant_title": "Profile One Assistant",
        "profile_legal_entity": "Profile One Corp",
        "profile_tone_guidelines": "Helpful and concise.",
        "profile_channel": "VOICE_TELEPHONY",
        "profile_environment": "prod",
        "profile_lexicon_account": "Checking Account",
        "profile_urls_support": "https://support.profile1.example.com",
    }
    assert {k: by_name[k] for k in exp} == {
        k: {"type": "STRING", "default": v} for k, v in exp.items()
    }
    assert rep.brand_variables["profile_display_name"] == "Profile One"
    assert rep.brand_variables["profile_lexicon_account"] == "Checking Account"
    (ws.core / "app.json").unlink()
    ws.w(
        "app.yaml",
        "displayName: '@@profile.display_name@@'\nrootAgent: default_agent\n",
    )
    out_y = ws.build("out_brand_yaml", ch="DIGITAL_APP").out_dir
    yv = {
        d["name"]: d["schema"]["default"]
        for d in _ry(out_y / "app.yaml")["variableDeclarations"]
    }
    assert yv["profile_channel"] == "DIGITAL_APP"
    assert yv["profile_urls_support"] == "https://support.profile1.example.com"


_UNDECLARED_CASES = [
    ('context.get_variable("profile_nonexistent")', "profile_nonexistent"),
    ('context.get_variable(key="profile_kw_missing")', "profile_kw_missing"),
    ('context.get_variable(variable_name="profile_vn")', "profile_vn"),
    ('context.variables["profile_missing"]', "profile_missing"),
    ('context.variables.get("profile_unknown")', "profile_unknown"),
]


@pytest.mark.parametrize(("expr", "expected_var"), _UNDECLARED_CASES)
def test_undeclared_brand_variable_in_python_raises_build_error(
    tmp_path: Path, expr: str, expected_var: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(_PY, f"def fn(context):\n    return {expr}\n")
    _fail(ws, expected_var, "out_undeclared_brand")


_A_PRUNE, _T_PRUNE = ["nonexistent_agent"], ["nonexistent_tool"]
_PRUNE_PATCHES = [
    {"disabled_agents": _A_PRUNE},
    {"disabled_tools": _T_PRUNE},
    {"disabled_agents": _A_PRUNE, "disabled_tools": _T_PRUNE},
]


@pytest.mark.parametrize("patch", _PRUNE_PATCHES)
def test_unmatched_disabled_agents_or_tools_fail_closed_atomically(
    tmp_path: Path, patch: dict[str, list[str]]
) -> None:
    ws = _ws(tmp_path)
    ws.edit_m(_POL1, lambda d: d["channels"]["VOICE_TELEPHONY"].update(patch))
    o1, o2 = tmp_path / "fail_closed", tmp_path / "all_fail"
    with pytest.raises(BuildError, match="unmatched"):
        ws.build(o1, ch="VOICE_TELEPHONY")
    with pytest.raises(BuildError, match="unmatched"):
        build_all(ws.core, ws.manifests, o2, "prod")
    assert not o1.exists()
    assert not o2.exists()


_ENV_TPL_CASES = [
    ("@@env.api@@", r"requires a ':service' suffix"),
    ("@@env.api:@@", r"non-empty ':service' suffix"),
    ("@@env.static_url:auth@@", r"does not contain a '\{service\}'"),
    ("@@env.static_url@@", None),
]


@pytest.mark.parametrize(("token", "expected"), _ENV_TPL_CASES)
def test_env_template_service_mismatch_and_static_resolution(
    tmp_path: Path, token: str, expected: str | None
) -> None:
    ws = _ws(tmp_path)
    static_tpl = "https://static.example.com/{profile_slug}/{env}"
    ws.env_prod(templates={"api": _API_TPL, "static_url": static_tpl})
    ws.w(_GI, f"Endpoint: {token}\n")
    if expected is None:
        out = ws.build("out_ok").out_dir
        exp_url = "Endpoint: https://static.example.com/profile-1/prod"
        assert exp_url in _rt(out / _GI)
        return
    _fail(ws, expected, "out_mismatch")


def test_non_archive_root_files_copied_verbatim_and_manifests_scoped(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    extras = {
        "notes.md": "Docs mention @@unregistered_token@@ literally.\n",
        "notes.txt": "Scratch @@unregistered_token@@.\n",
        "docs/extra.yaml": 'note: "@@unregistered_token@@"\n',
        "extra.json": '{"note": "@@unregistered_token@@"}\n',
    }
    all_f = {
        "manifests/should_not_copy.txt": "root manifests ignored\n",
        "tools/manifests/manifests.json": '{"displayName":"manifests_tool"}',
        **extras,
    }
    _put(ws, all_f)
    out = ws.build("out_non_root", ch="VOICE_TELEPHONY").out_dir
    assert not (out / "manifests").exists()
    assert (out / "tools/manifests/manifests.json").is_file()
    for rel, body in extras.items():
        assert _rt(out / rel) == body


_OA_YAML = 'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@ API"\nservers:\n  - url: "@@routing.core_api@@"\npaths: {}\n'
_OA_JSON = '{"openapi":"3.0.3","info":{"title":"@@profile.display_name@@ API"},"servers":[{"url":"@@routing.core_api@@"}],"paths":{}}'


@pytest.mark.parametrize(
    ("schema_rel", "schema_body"),
    [
        ("schemas/api.yaml", _OA_YAML),
        ("schemas/api_schema", _OA_YAML),
        ("schemas/api_schema", _OA_JSON),
    ],
)
def test_manifest_referenced_out_of_root_schemas_and_md_rendered_in_dir_and_zip(
    tmp_path: Path, schema_rel: str, schema_body: str
) -> None:
    ws = _ws(tmp_path)
    _put(
        ws,
        {
            "tools/ext/ext.json": f'{{"displayName":"ext","openApiTool":{{"name":"ext","openApiSchema":"../../{schema_rel}"}}}}',
            schema_rel: schema_body,
            "agents/default_agent/default_agent.json": '{"displayName":"default_agent","instruction":"../../prompts/guide.md"}',
            "prompts/guide.md": "# Guide for @@profile.display_name@@\n",
        },
    )
    rep = ws.build("out_ref", zip_=True)
    for text in (
        _rt(rep.out_dir / schema_rel),
        _zip_read(rep.zip_path, f"agent/{schema_rel}"),
    ):
        assert "@@" not in text
        doc = yaml.load(text, Loader=Yaml12SafeLoader)
        assert doc["info"]["title"] == "Profile One API"
        assert doc["servers"] == [{"url": "https://core.profile1.example.com"}]
    assert _rt(rep.out_dir / "prompts/guide.md") == "# Guide for Profile One\n"
    assert (
        _zip_read(rep.zip_path, "agent/prompts/guide.md")
        == "# Guide for Profile One\n"
    )


def test_unrendered_shipped_non_py_file_with_tokens_fails_fast_and_binary_skips(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    bin_p = ws.core / "agents/default_agent/icon.bin"
    bin_p.write_bytes(b"\xff\xfe@@profile.display_name@@")
    assert ws.build("out_bin_ok").out_dir.is_dir()
    ws.w("agents/default_agent/extra.xml", "<t>@@profile.display_name@@</t>\n")
    _fail(ws, r"Unresolved token\(s\) in unrendered file", "out_xml_fail")


_ENV_OBJ = r"(?i)environment\.json.*object|mapping"
_DUP_A = "agents/default_agent/dup.json"
_BAD_JSON_CASES = [
    (_DUP_A, '{"a":1,"a":2}', "Duplicate JSON key 'a'"),
    ("environment.json", '{"nested":{"k":1,"k":2}}', "Duplicate JSON key 'k'"),
    ("environment.json", '["not", "an", "object"]\n', _ENV_OBJ),
    ("environment.json", "null\n", _ENV_OBJ),
]


@pytest.mark.parametrize(("rel", "raw_json", "match"), _BAD_JSON_CASES)
def test_invalid_json_duplicate_keys_and_non_object_env_fail_fast(
    tmp_path: Path, rel: str, raw_json: str, match: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(rel, raw_json)
    _fail(ws, match, "out_bad_json")


@pytest.fixture
def stale_ws(tmp_path: Path) -> _WS:
    ws = _ws(tmp_path)
    out_root = tmp_path / "dist_stale"
    build_all(ws.core, ws.manifests, out_root, "prod")
    ws.edit_m(_POL1, lambda d: d["channels"].pop("VOICE_TELEPHONY"))
    (ws.manifests / "profiles/profile_2/channel_policy.yaml").unlink()
    return ws


def test_build_all_preserves_unrelated_files(
    tmp_path: Path, stale_ws: _WS
) -> None:
    out_root = tmp_path / "dist_stale"
    m = output_fs_mod.BUILD_MARKER_FILE
    user_root = _write(out_root / "user_notes/keep.txt", "keep")
    user_prof = _write(out_root / "profile_1/hand_notes/keep.txt", "keep")
    custom_var = _write(out_root / f"profile_1/custom_variant/{m}", "cxas\n")
    bk = _write(out_root / f"profile_1/digital_app_backup/{m}", "cxas\n")
    outside = tmp_path / "outside_build"
    _write(outside / m, "cxas\n")
    _write(outside / "keep.txt", "keep")
    (sym_ch := out_root / "profile_1/sym_channel").symlink_to(outside)
    build_all(stale_ws.core, stale_ws.manifests, out_root, "prod")
    assert all(p.is_file() for p in (custom_var, bk))
    assert sym_ch.is_symlink()
    assert all(
        _rt(p) == "keep" for p in (user_root, user_prof, outside / "keep.txt")
    )


def test_failed_then_successful_rebuild(tmp_path: Path, stale_ws: _WS) -> None:
    ws = stale_ws
    out_root = tmp_path / "dist_stale"
    orig_gi = _rt(ws.core / _GI)
    ws.w(_GI, "@@profile.missing@@\n")
    with pytest.raises(BuildError, match="Unresolved"):
        build_all(ws.core, ws.manifests, out_root, "prod")
    assert (out_root / "profile_1/voice_telephony").is_dir()
    assert (out_root / "profile_2/digital_app").is_dir()
    ws.w(_GI, orig_gi)
    reps = build_all(ws.core, ws.manifests, out_root, "prod")
    assert [(r.profile_id, r.channel) for r in reps] == [
        ("profile_1", "DIGITAL_APP")
    ]
    assert not (out_root / "profile_1/voice_telephony").exists()
    assert not (out_root / "profile_2").exists()
    assert (out_root / "profile_1/digital_app").is_dir()


def test_locked_channel_warning(
    tmp_path: Path,
    stale_ws: _WS,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ws = stale_ws
    out_root = tmp_path / "dist_stale"
    _write(
        out_root / "profile_1/web" / output_fs_mod.BUILD_MARKER_FILE, "cxas\n"
    )
    real_rm = output_fs_mod.shutil.rmtree

    def _fail_web(p: Path, *a: Any, **k: Any) -> None:
        if os.fspath(p).endswith("/web"):
            raise PermissionError("locked")
        real_rm(p, *a, **k)

    monkeypatch.setattr(output_fs_mod.shutil, "rmtree", _fail_web)
    with caplog.at_level("WARNING", logger=output_fs_mod.__name__):
        assert len(build_all(ws.core, ws.manifests, out_root, "prod")) == 1
    assert "Failed to remove stale build output" in caplog.text


def _chmod_tree(root: Path, dir_mode: int, file_mode: int) -> None:
    if dir_mode & 0o200:
        os.chmod(root, dir_mode)
    for p in sorted(root.rglob("*"), reverse=not (dir_mode & 0o200)):
        os.chmod(p, dir_mode if p.is_dir() else file_mode)
    if not (dir_mode & 0o200):
        os.chmod(root, dir_mode)


def test_read_only_core_tree_builds_and_rolls_back_without_tmp_leaks(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    _chmod_tree(ws.core, 0o500, 0o444)
    try:
        rep = ws.build("out_ro", zip_=True)
        assert rep.out_dir.is_dir()
        assert rep.zip_path is not None
        assert rep.zip_path.is_file()
        _chmod_tree(ws.core, 0o700, 0o600)
        ws.w(_GI, "@@profile.missing@@\n")
        _chmod_tree(ws.core, 0o500, 0o444)
        _fail(ws, "Unresolved", "out_ro_fail")
        assert _build_leftovers(tmp_path) == []
    finally:
        _chmod_tree(ws.core, 0o700, 0o600)


def test_env_var_resolved_out_of_root_openapi_schema_renders_tokens_and_scans_leaks(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/ext/ext.json",
        {
            "displayName": "ext",
            "openApiTool": {"name": "ext", "openApiSchema": "$env_var"},
        },
    )
    ws.w(
        "environment.json",
        {
            "tools": {
                "ext": {
                    "openApiTool": {
                        "openApiSchema": "../../schemas/env_api.yaml"
                    }
                }
            }
        },
    )
    ws.w(
        "schemas/env_api.yaml",
        'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@ API"\n'
        'servers:\n  - url: "@@routing.core_api@@"\npaths: {}\n',
    )
    rep = ws.build("out_env_ref", zip_=True)
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path) as zf:
        zip_text = zf.read("agent/schemas/env_api.yaml").decode("utf-8")
    assert "@@" not in zip_text
    assert "Profile One API" in zip_text
    assert "https://core.profile1.example.com" in zip_text

    ws.w(
        "schemas/env_api.yaml",
        'openapi: "3.0.3"\ninfo:\n  title: "Profile Two"\npaths: {}\n',
    )
    _fail(ws, r"leaked identity value 'Profile Two'", "out_env_leak", zip_=True)


@pytest.mark.parametrize(
    ("manifest_rel", "manifest_body", "outside_name"),
    [
        (
            "tools/ext/ext.json",
            {
                "displayName": "ext",
                "openApiTool": {
                    "name": "ext",
                    "openApiSchema": "../../../outside.yaml",
                },
            },
            "outside.yaml",
        ),
        (
            "agents/default_agent/default_agent.json",
            {
                "displayName": "default_agent",
                "instruction": "../../../outside.txt",
            },
            "outside.txt",
        ),
    ],
)
def test_build_app_without_zip_rejects_escaping_manifest_references(
    tmp_path: Path,
    manifest_rel: str,
    manifest_body: dict[str, Any],
    outside_name: str,
) -> None:
    ws = _ws(tmp_path)
    outside = _write(tmp_path / outside_name, "secret @@profile.display_name@@")
    ws.w(manifest_rel, manifest_body)
    out_dir = tmp_path / "out_escape"
    _fail(ws, r"escapes app directory", out_dir, zip_=False)
    assert not out_dir.exists()
    assert _rt(outside) == "secret @@profile.display_name@@"


def test_build_all_logs_warning_when_pruning_unreadable_output_subdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ws, out_root = _ws(tmp_path), tmp_path / "dist_locked"
    build_all(ws.core, ws.manifests, out_root, "prod")
    locked = out_root / "locked_user_dir"
    locked.mkdir()
    real_iterdir = Path.iterdir

    def _fail_locked(self: Path) -> Any:
        if self == locked:
            raise PermissionError(f"Permission denied: '{self}'")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _fail_locked)
    with caplog.at_level("WARNING", logger=output_fs_mod.__name__):
        reports = build_all(ws.core, ws.manifests, out_root, "prod")
    assert len(reports) == 3
    assert "locked_user_dir" in caplog.text


def test_duplicate_key_in_verbatim_yaml_tool_manifest_fails_fast(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "tools/ext/ext.yaml",
        "displayName: ext\ndisplayName: ext_dup\nopenApiTool:\n"
        "  name: ext\n  openApiSchema: ../../schemas/api.yaml\n",
    )
    ws.w(
        "schemas/api.yaml",
        'openapi: "3.0.3"\ninfo:\n  title: "@@profile.display_name@@"\npaths: {}\n',
    )
    _fail(ws, r"Duplicate mapping key 'displayName'", "out_dup_tool", zip_=True)


def test_channel_entry_agent_referencing_removed_agent_fails_before_swap(
    tmp_path: Path,
) -> None:
    ws, out_dir = _ws(tmp_path), tmp_path / "out_retired"
    ws.build(out_dir, ch="VOICE_TELEPHONY", zip_=False)
    before = _snap_tree(out_dir)
    pol = _ry(ws.manifests / _POL1)
    pol["channels"]["VOICE_TELEPHONY"]["entry_agent"] = "retired"
    ws.m(_POL1, pol)
    _fail(
        ws,
        r"does not match any staged agent",
        out_dir,
        ch="VOICE_TELEPHONY",
        zip_=False,
    )
    assert _snap_tree(out_dir) == before


def test_duplicate_key_in_token_free_yaml_outside_manifests_fails_fast(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/settings.yaml", "a: 1\na: 2\n")
    _fail(ws, r"Duplicate mapping key 'a'", "out_dup_settings", zip_=True)


def test_verbatim_core_files_match_core_bytes(
    tmp_path: Path,
) -> None:
    ws, out_dir = _ws(tmp_path), tmp_path / "out_verbatim"
    ws.w(
        "agents/default_agent/default_agent.json",
        '{"displayName":"default_agent"}',
    )
    report = ws.build(out_dir, zip_=False)
    assert report.manifest_path is not None
    for rel_posix in ("agents/default_agent/default_agent.json", _PY):
        assert (out_dir / rel_posix).read_bytes() == (
            ws.core / rel_posix
        ).read_bytes()


def test_channel_entry_agent_without_agents_dir_fails(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    shutil.rmtree(ws.core / "agents")
    pol = _ry(ws.manifests / _POL1)
    pol["channels"]["VOICE_TELEPHONY"]["entry_agent"] = "retired"
    ws.m(_POL1, pol)
    _fail(
        ws,
        r"does not match any staged agent",
        "out_no_agents",
        ch="VOICE_TELEPHONY",
        zip_=False,
    )


def test_channel_entry_agent_dir_without_manifest_fails(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/ghost_agent/instruction.txt", "Hello\n")
    pol = _ry(ws.manifests / _POL1)
    pol["channels"]["VOICE_TELEPHONY"]["entry_agent"] = "ghost_agent"
    ws.m(_POL1, pol)
    _fail(
        ws,
        r"does not match any staged agent",
        "out_no_manifest",
        ch="VOICE_TELEPHONY",
        zip_=False,
    )


def test_channel_entry_agent_accepts_single_file_manifests(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/x.json", '{"displayName": "Agent X"}')
    ws.w("agents/y.yaml", "displayName: Agent Y\n")
    pol = _ry(ws.manifests / _POL1)
    pol["channels"]["VOICE_TELEPHONY"]["entry_agent"] = "x"
    ws.m(_POL1, pol)
    r1 = ws.build("out_single_x", ch="VOICE_TELEPHONY", zip_=False)
    assert _rj(r1.out_dir / "app.json")["rootAgent"] == "x"
    pol["channels"]["VOICE_TELEPHONY"]["entry_agent"] = "Agent Y"
    ws.m(_POL1, pol)
    r2 = ws.build("out_single_y", ch="VOICE_TELEPHONY", zip_=False)
    assert _rj(r2.out_dir / "app.json")["rootAgent"] == "Agent Y"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_token_free_json_with_non_standard_float_constant_fails_fast(
    tmp_path: Path, constant: str
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "agents/default_agent/default_agent.json",
        f'{{"displayName": "default_agent", "temp": {constant}}}',
    )
    _fail(ws, r"invalid JSON", f"out_{constant}", zip_=False)


def test_token_free_crlf_text_file_preserves_bytes(
    tmp_path: Path,
) -> None:
    ws, out_dir = _ws(tmp_path), tmp_path / "out_crlf"
    crlf_bytes = b"Line one\r\nLine two\r\n"
    rel = "agents/default_agent/instruction.txt"
    ws.w(rel, crlf_bytes)
    report = ws.build(out_dir, zip_=False)
    assert report.manifest_path is not None
    assert (out_dir / rel).read_bytes() == crlf_bytes


def test_core_root_without_agents_fails(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    shutil.rmtree(ws.core / "agents")
    _fail(ws, "does not match any staged agent", "out")


def test_shadowed_agent_manifest_cannot_supply_root(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/default_agent.yaml", "displayName: shadow\n")
    ws.env_prod(app={"rootAgent": "shadow"})
    _fail(ws, "does not match any staged agent", "out")


def test_shadowed_single_file_agent_manifest_cannot_supply_root(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/bar.json", '{"displayName": "RealBar"}')
    ws.w("agents/bar.yaml", "displayName: ShadowBar\n")
    ws.env_prod(app={"rootAgent": "ShadowBar"})
    _fail(ws, "does not match any staged agent", "out")


def test_openapi_schema_under_agents_cannot_supply_root(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    shutil.rmtree(ws.core / "agents")
    ws.w("agents/schema/schema.json", '{"openapi": "3.0.0", "paths": {}}')
    ws.env_prod(app={"rootAgent": "schema"})
    _fail(ws, "does not match any staged agent", "out")


def test_unrendered_file_rejects_misspelled_token_namespace(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("agents/default_agent/extra.xml", "<t>@@profle.display_name@@</t>")
    _fail(ws, r"Unresolved token.*@@profle\.display_name@@", zip_=True)


@pytest.mark.parametrize("layout", ["missing", "empty", "readme", "schema"])
def test_agentless_app_needs_no_root(tmp_path: Path, layout: str) -> None:
    ws = _ws(tmp_path)
    shutil.rmtree(ws.core / "agents")
    ws.w("app.json", {"displayName": "Sample"})
    if layout == "empty":
        (ws.core / "agents").mkdir()
    elif layout == "readme":
        ws.w("agents/README.md", "Agent documentation")
    elif layout == "schema":
        ws.w("agents/schema.json", {"openapi": "3.0.0", "paths": {}})
    assert "rootAgent" not in _rj(ws.build().out_dir / "app.json")


@pytest.mark.parametrize("namespace", ["profile", "profle"])
def test_yaml_escaped_placeholder_delimiters(
    tmp_path: Path, namespace: str
) -> None:
    ws = _ws(tmp_path)
    rel = "agents/default_agent/settings.yaml"
    ws.w(rel, rf'title: "\u0040\u0040{namespace}.display_name\u0040\u0040"')
    if namespace == "profle":
        _fail(ws, "Unresolved.*profle")
    else:
        assert _ry(ws.build().out_dir / rel)["title"] == "Profile One"


def _setup_deduped_distribution_ws(tmp_path: Path) -> _WS:
    ws = _ws(tmp_path)
    # Remove @@build.channel@@ from global_instruction.txt so both channels
    # produce identical staged trees when entry_agent and model_settings match.
    ws.w(
        _GI,
        "Instruction for @@profile.display_name@@ (@@build.environment@@).\n",
    )
    ws.edit_m(
        _POL1,
        lambda d: d["channels"]["VOICE_TELEPHONY"].pop("entry_agent", None),
    )
    _write(
        tmp_path / "envs/prod/environment.json",
        {"from_sibling": "yes", "nested": {"keep": 99}},
    )
    ws.env_prod(
        namespace="acme-prod",
        env_vars={"from_env_vars": "ok"},
        models={
            "default": {
                "agent": {"model": "gemini-2.5-flash", "temperature": 0.2},
                "guardrail": {"model": "gemini-2.5-flash-lite"},
            }
        },
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "env_vars": {"brand_tier": "enterprise"},
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                    "manifests/locales/content_blocks.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-dig",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    },
                    "voice_telephony": {
                        "deployment_id": "dep-voice",
                        "channel": "VOICE_TELEPHONY",
                        "modality": "AUDIO",
                    },
                },
            }
        },
    )
    return ws


def _assert_deduped_member(rep: Any, shared_zip: Path) -> str | None:
    assert rep.zip_path == shared_zip
    assert not list(rep.out_dir.glob("*.artifact.json"))
    assert "defaultChannelProfile" not in _rj(rep.out_dir / "app.json")
    env_data = _rj(rep.out_dir / "environment.json")
    assert env_data["from_sibling"] == "yes"
    assert env_data["from_env_vars"] == "ok"
    assert env_data["brand_tier"] == "enterprise"
    assert _rj(rep.out_dir / "agents/default_agent/default_agent.json")[
        "modelSettings"
    ] == {"model": "gemini-2.5-flash", "temperature": 0.2}
    assert _rj(
        rep.out_dir / "guardrails/profile_guardrail/profile_guardrail.json"
    )["llmPolicy"]["modelSettings"] == {"model": "gemini-2.5-flash-lite"}
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    assert bm.deduped is True
    assert bm.artifact_path == "profile_1.zip"
    assert bm.deployments == ("digital-app", "voice-telephony")
    assert bm.member.app_id == "acme-prod-profile-1"
    return bm.member.deployment_id


def test_distributions_sha_dedupe_and_channel_neutral_app_json(
    tmp_path: Path,
) -> None:
    ws = _setup_deduped_distribution_ws(tmp_path)
    out_dist = tmp_path / "dist_out"
    out_dist.mkdir()
    user_zip = _write(out_dist / "user_backup.zip", b"keep-me")
    user_art = _write(out_dist / "notes.artifact.json", '{"keep": true}\n')
    reps = build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert len(reps) == 2
    assert reps[0].deduped
    assert reps[1].deduped
    assert user_zip.read_bytes() == b"keep-me"
    assert user_art.is_file()
    shared_zip = out_dist / "profile_1.zip"
    assert shared_zip.is_file()
    assert (out_dist / "profile_1.artifact.json").is_file()
    assert not (out_dist / "profile_1-digital-app.zip").exists()
    assert not (out_dist / "profile_1-voice-telephony.zip").exists()
    with zipfile.ZipFile(shared_zip) as zf:
        zip_bm = BuildManifest.from_dict(
            json.loads(zf.read(f"agent/{BUILD_MANIFEST_FILENAME}"))
        )
    assert zip_bm.member.channel is None
    assert zip_bm.member.app_id == "acme-prod-profile-1"
    assert zip_bm.member.deployment_id is None
    assert zip_bm.deduped is True
    assert zip_bm.bundle_sha256 is None
    assert zip_bm.deployments == ("digital-app", "voice-telephony")
    dep_ids = {_assert_deduped_member(rep, shared_zip) for rep in reps}
    assert dep_ids == {"dep-dig", "dep-voice"}


def test_distributions_split_rebuild_prunes_stale_zips(
    tmp_path: Path,
) -> None:
    ws = _setup_deduped_distribution_ws(tmp_path)
    out_dist = tmp_path / "dist_out"
    build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    shared_zip = out_dist / "profile_1.zip"
    shared_art = out_dist / "profile_1.artifact.json"
    assert shared_zip.is_file()
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-dig",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                        "model_settings": {"model": "gemini-2.5-flash"},
                    },
                    "voice_telephony": {
                        "deployment_id": "dep-voice",
                        "channel": "VOICE_TELEPHONY",
                        "modality": "AUDIO",
                        "model_settings": {"model": "gemini-live-2.5-flash"},
                    },
                },
            }
        },
    )
    reps_split = build_all(
        ws.core, ws.manifests, out_dist, "prod", package_zip=True
    )
    assert len(reps_split) == 2
    assert not reps_split[0].deduped
    assert not reps_split[1].deduped
    assert not shared_zip.exists()
    assert not shared_art.exists()
    assert (out_dist / "profile_1-digital-app.zip").is_file()
    assert (out_dist / "profile_1-digital-app.artifact.json").is_file()
    assert (out_dist / "profile_1-voice-telephony.zip").is_file()
    assert (out_dist / "profile_1-voice-telephony.artifact.json").is_file()
    assert reps_split[0].zip_sha256 != reps_split[1].zip_sha256


def test_distributions_disallowed_modality_fails_closed(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-dig",
                        "channel": "DIGITAL_APP",
                        "modality": "AUDIO",
                    },
                },
            }
        },
    )
    with pytest.raises(BuildError, match="modality 'AUDIO'"):
        build_all(ws.core, ws.manifests, tmp_path / "dist_bad_mod", "prod")


def test_models_default_skips_non_llm_guardrails_and_non_manifest_agent_files(
    tmp_path: Path,
) -> None:
    """models.default must not inject modelSettings into non-llmPolicy
    guardrails or non-manifest JSON/YAML files under agents/."""
    ws = _WS(tmp_path, tmp_path / "core", tmp_path / "manifests")
    gr = "guardrails/profile_safety_guardrail/profile_safety_guardrail.json"
    helper = "agents/root_agent/helper_schema.json"
    top_schema = "agents/schema.json"
    aux_yaml = "agents/root_agent/settings.yaml"
    _put(
        ws,
        {
            "app.json": '{"name":"projects/example-prod/locations/us/apps/p1","displayName":"P1","rootAgent":"root_agent","globalInstruction":"global_instruction.txt"}',
            _GI: "Follow @@profile.display_name@@ policies.\n",
            "agents/root_agent/root_agent.json": '{"displayName":"root_agent","instruction":"agents/root_agent/instruction.txt","tools":["end_session"]}',
            "agents/root_agent/instruction.txt": "<role>You are a helpful assistant.</role>\n<persona>Clear and concise.</persona>\n<constraints>Stay on topic. Call {@TOOL: end_session} when done.</constraints>\n",
            helper: '{"type":"object","properties":{"id":{"type":"string"}}}',
            top_schema: '{"openapi":"3.0.3","info":{"title":"Internal"},"paths":{}}',
            aux_yaml: "title: Auxiliary\n",
            "tools/end_session/end_session.json": '{"displayName":"end_session","systemTool":{"name":"end_session","description":"Ends session."}}',
            gr: '{"displayName":"profile_safety_guardrail","enabled":true,"contentFilter":{"bannedContents":["forbidden_phrase"],"matchType":"SIMPLE_STRING_MATCH"},"action":{"respondImmediately":{"responses":[{"text":"Cannot help."}]}}}',
        },
    )
    (tmp_path / ".git").mkdir()
    _put(
        ws,
        {
            _ID1: "profile_id: profile_1\ndisplay_name: Profile One\nsettings:\n  languages: [en]\n",
            _POL1: "profile_id: profile_1\nsupported_countries: [US]\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
        },
        manifest=True,
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        "models:\n"
        "  default:\n"
        "    agent: { model: gemini-2.5-flash, temperature: 0.2 }\n"
        "    guardrail: { model: gemini-2.5-flash-lite }\n"
        "overrides:\n"
        "  app.json:\n"
        "    guardrails: [profile_safety_guardrail]\n",
    )
    out = ws.build(tmp_path / "out_models", ch="WEB").out_dir
    assert _rj(out / "agents/root_agent/root_agent.json")["modelSettings"] == {
        "model": "gemini-2.5-flash",
        "temperature": 0.2,
    }
    assert "modelSettings" not in _rj(out / gr)
    assert "modelSettings" not in _rj(out / helper)
    assert "modelSettings" not in _rj(out / top_schema)
    assert "modelSettings" not in _ry(out / aux_yaml)
    cfg, disc, rep = LintConfig(), Discovery(out, out / "evals"), LintReport()
    run_rules(build_registry(), cfg, build_context(out, cfg, disc), disc, rep)
    assert [r for r in rep.results if r.severity == Severity.ERROR] == []


def test_build_all_preserves_unrelated_prefix_matching_user_zips(
    tmp_path: Path,
) -> None:
    """build_all must not delete unrelated user .zip files whose name starts
    with '<brand>-'."""
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-dig",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    },
                },
            }
        },
    )
    out_dist = tmp_path / "dist_user_zip"
    out_dist.mkdir()
    unrelated = _write(out_dist / "profile_1-backup.zip", b"precious-backup")
    build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert unrelated.is_file()
    assert unrelated.read_bytes() == b"precious-backup"


def test_sibling_environment_json_allows_literal_braces_in_strings(
    tmp_path: Path,
) -> None:
    """Sibling envs/<name>/environment.json string values with literal '{...}'
    braces must not fail env_vars template parsing."""
    ws = _ws(tmp_path)
    _write(
        tmp_path / "envs/prod/environment.json",
        {"user_url_pattern": "https://api.example.com/users/{user_id}"},
    )
    out = ws.build(tmp_path / "out_sibling_braces").out_dir
    env_data = _rj(out / "environment.json")
    assert (
        env_data["user_url_pattern"]
        == "https://api.example.com/users/{user_id}"
    )


def test_balanced_modality_block_preserved(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    block = "{@startModality_Voice}\nSay hi.\n{@endModality_Voice}\n"
    ws.w(_GI, block)
    assert _rt(ws.build("out").out_dir / _GI).endswith(block)


def test_distribution_zip_publication_atomic_across_brands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-1",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            },
            "profile_2": {
                "app_id": "${namespace}-profile-2",
                "manifests": [
                    "manifests/profiles/profile_2/identity.yaml",
                    "manifests/profiles/profile_2/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-2",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            },
        },
    )
    out_dist = tmp_path / "dist_atomic"
    build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    p1_zip = out_dist / "profile_1.zip"
    p1_art = out_dist / "profile_1.artifact.json"
    orig_zip_bytes = p1_zip.read_bytes()
    orig_art_bytes = p1_art.read_bytes()

    ws.w(_GI, "Updated instruction for @@profile.display_name@@.\n")
    real_pkg = distribution_mod.package_app_archive

    def _fail_second_brand(src_dir: Path, dest_zip: Path) -> Path:
        if "profile_2" in dest_zip.name:
            raise OSError("simulated disk full")
        return real_pkg(src_dir, dest_zip)

    monkeypatch.setattr(
        distribution_mod, "package_app_archive", _fail_second_brand
    )
    with pytest.raises(BuildError, match="Failed to package"):
        build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert p1_zip.read_bytes() == orig_zip_bytes
    assert p1_art.read_bytes() == orig_art_bytes


def test_project_root_is_pinned_without_walking_up_to_parent_git_or_envs(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent_repo"
    (parent / ".git").mkdir(parents=True)
    _write(
        parent / "envs/prod/config.yaml",
        {"env_vars": {"api": _API_TPL, "from_parent": "WRONG"}},
    )
    sub = parent / "sub_project"
    sub.mkdir()
    ws = _ws(sub)
    shutil.rmtree(sub / ".git")
    ws.env_prod(env_vars={"from_sub": "RIGHT"})
    reports = build_all(
        ws.core,
        ws.manifests,
        sub / "out_pinned",
        "prod",
        project_root=sub,
    )
    env_data = _rj(reports[0].out_dir / "environment.json")
    assert env_data["from_sub"] == "RIGHT"
    assert "from_parent" not in env_data

    single = build_app(
        ws.core,
        ws.manifests,
        "profile_1",
        "DIGITAL_APP",
        "prod",
        sub / "out_single",
        project_root=sub,
    )
    single_env = _rj(single.out_dir / "environment.json")
    assert single_env["from_sub"] == "RIGHT"
    assert "from_parent" not in single_env


def test_extends_null_tombstone_deletes_model_settings_and_env_vars(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(
        "app.json",
        {
            "displayName": "App",
            "rootAgent": "default_agent",
            "modelSettings": {"model": "gemini-2.5-flash", "temperature": 0.9},
        },
    )
    ws.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "modelSettings": {"model": "gemini-2.5-flash", "temperature": 0.8},
        },
    )
    ws.w(
        "agents/other_agent/other_agent.json",
        {"displayName": "other_agent"},
    )
    _write(
        tmp_path / "envs/base/config.yaml",
        {
            "namespace": "acme",
            "env_vars": {
                "api": _API_TPL,
                "remove_me": "base_val",
                "keep": "ok",
            },
            "models": {
                "default": {
                    "agent": {
                        "model": "gemini-2.5-flash",
                        "temperature": 0.2,
                        "topP": 0.9,
                    }
                }
            },
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-p1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "digital_app": {
                            "deployment_id": "dep-dig",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                            "model_settings": {
                                "model": "gemini-2.5-flash",
                                "temperature": 0.2,
                            },
                        }
                    },
                }
            },
        },
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "extends": "base",
            "env_vars": {"remove_me": None},
            "models": {"default": {"agent": {"temperature": None}}},
            "distributions": {
                "profile_1": {
                    "deployments": {
                        "digital_app": {
                            "model_settings": {"temperature": None},
                        }
                    }
                }
            },
        },
    )
    out = ws.build(tmp_path / "out_null_ms", ch="DIGITAL_APP").out_dir
    app_data = _rj(out / "app.json")
    assert app_data["modelSettings"] == {"model": "gemini-2.5-flash"}
    agent_data = _rj(out / "agents/default_agent/default_agent.json")
    assert agent_data["modelSettings"] == {
        "model": "gemini-2.5-flash",
        "temperature": 0.8,
        "topP": 0.9,
    }
    other_data = _rj(out / "agents/other_agent/other_agent.json")
    assert other_data["modelSettings"] == {
        "model": "gemini-2.5-flash",
        "topP": 0.9,
    }
    env_data = _rj(out / "environment.json")
    assert "remove_me" not in env_data
    assert env_data["keep"] == "ok"


def test_commit_distribution_zips_rolls_back_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-1",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            },
            "profile_2": {
                "app_id": "${namespace}-profile-2",
                "manifests": [
                    "manifests/profiles/profile_2/identity.yaml",
                    "manifests/profiles/profile_2/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-2",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            },
        },
    )
    out_dist = tmp_path / "dist_commit_rb"
    build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    p1_zip = out_dist / "profile_1.zip"
    p1_art = out_dist / "profile_1.artifact.json"
    p2_zip = out_dist / "profile_2.zip"
    p2_art = out_dist / "profile_2.artifact.json"
    orig_p1_zip, orig_p1_art = p1_zip.read_bytes(), p1_art.read_bytes()
    orig_p2_zip, orig_p2_art = p2_zip.read_bytes(), p2_art.read_bytes()

    ws.w(_GI, "Updated instruction for @@profile.display_name@@.\n")
    real_replace = distribution_mod.os.replace

    def _fail_second_zip(src: Path, dst: Path) -> None:
        if Path(dst) == p2_zip and ".bak-" not in Path(src).name:
            raise OSError("simulated replace failure on 2nd ZIP")
        real_replace(src, dst)

    monkeypatch.setattr(distribution_mod.os, "replace", _fail_second_zip)
    with pytest.raises(OSError, match="simulated replace failure"):
        build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert p1_zip.read_bytes() == orig_p1_zip
    assert p1_art.read_bytes() == orig_p1_art
    assert p2_zip.read_bytes() == orig_p2_zip
    assert p2_art.read_bytes() == orig_p2_art
    assert not list(out_dist.glob("*.bak-*"))


def test_build_app_distribution_ambiguous_missing_and_selector(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "web_a": {
                        "deployment_id": "dep-a",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    },
                    "web_b": {
                        "deployment_id": "dep-b",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    },
                },
            }
        },
    )
    with pytest.raises(BuildError, match="multiple deployments"):
        build_app(
            ws.core,
            ws.manifests,
            "profile_1",
            "DIGITAL_APP",
            "prod",
            tmp_path / "out_ambig",
        )
    with pytest.raises(BuildError, match="no deployment"):
        build_app(
            ws.core,
            ws.manifests,
            "profile_1",
            "VOICE_TELEPHONY",
            "prod",
            tmp_path / "out_missing",
        )
    rep = build_app(
        ws.core,
        ws.manifests,
        "profile_1",
        "DIGITAL_APP",
        "prod",
        tmp_path / "out_selected",
        deployment="web_b",
    )
    bm = BuildManifest.load_json(rep.out_dir / BUILD_MANIFEST_FILENAME)
    assert bm.member.deployment_id == "dep-b"


def test_build_reserialized_outputs_strip_crlf_passthrough(
    tmp_path: Path,
) -> None:
    """Guard CRLF passthrough in re-serialized outputs; LF comes from
    ``write_utf8_lf``."""
    ws = _ws(tmp_path)
    (ws.core / "app.json").write_bytes(
        b'{\r\n  "displayName": "@@profile.display_name@@",\r\n  "rootAgent": "default_agent"\r\n}\r\n'
    )
    (ws.core / "agents/default_agent").mkdir(parents=True, exist_ok=True)
    (ws.core / "agents/default_agent/default_agent.yaml").write_bytes(
        b'displayName: default_agent\r\ndescription: "@@profile.display_name@@"\r\n'
    )
    reports = build_all(
        ws.core, ws.manifests, tmp_path / "out_lf", "prod", package_zip=True
    )
    out = reports[0].out_dir
    for rel in (
        "app.json",
        "agents/default_agent/default_agent.yaml",
        "environment.json",
        "deployments/digital-app.yaml",
        ".cxas-build-output",
        BUILD_MANIFEST_FILENAME,
    ):
        assert b"\r\n" not in (out / rel).read_bytes()


def test_env_null_tombstones_delete_keys_from_core_environment_json(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w("environment.json", {"a": 1, "b": 2, "c": 3, "keep": "core"})
    _write(
        tmp_path / "envs/base/config.yaml",
        {
            "namespace": "acme",
            "env_vars": {"api": _API_TPL, "a": "base_a", "c": "base_c"},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-p1",
                    "env_vars": {"b": "base_b"},
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "digital_app": {
                            "deployment_id": "dep-dig",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                        }
                    },
                }
            },
        },
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "extends": "base",
            "env_vars": {"a": None, "c": "prod_c"},
            "distributions": {
                "profile_1": {
                    "env_vars": {"b": None},
                }
            },
        },
    )
    reports = build_all(
        ws.core, ws.manifests, tmp_path / "out_env_null", "prod"
    )
    env_data = _rj(reports[0].out_dir / "environment.json")
    assert "a" not in env_data
    assert "b" not in env_data
    assert env_data["c"] == "prod_c"
    assert env_data["keep"] == "core"
    assert all(v is not None for v in env_data.values())


def test_env_null_tombstones_remove_tokens_and_skip_empty_env_json(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    (ws.core / "environment.json").unlink()
    _write(tmp_path / "envs/prod/environment.json", {"sib": "literal_val"})
    ws.env_prod(templates={}, env_vars={"sib": None})
    ws.w(_GI, "Token: @@env.sib@@\n")
    _fail(ws, "Unresolved placeholders", "out_tombstone_token")

    empty_root = tmp_path / "empty_case"
    empty_root.mkdir()
    ws_empty = _ws(empty_root)
    (ws_empty.core / "environment.json").unlink()
    ws_empty.w(_GI, "No env tokens.\n")
    ws_empty.env_prod(templates={}, env_vars={"only_null": None})
    out = ws_empty.build(tmp_path / "out_only_null").out_dir
    assert not (out / "environment.json").exists()


def test_uppercase_json_and_py_suffixes_are_handled(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w("tools/UPPER/UPPER.JSON", '{"name": "@@profile.display_name@@"}\n')
    out = ws.build(tmp_path / "out_upper_json").out_dir
    assert _rj(out / "tools/UPPER/UPPER.JSON") == {"name": "Profile One"}

    ws.w(
        "tools/UPPER/code.PY",
        'x = context.get_variable("profile_missing")\n',
    )
    _fail(ws, "undeclared profile variable 'profile_missing'", "out_upper_py")


def test_distributions_prunes_removed_brand_and_deployment_zips_via_manifest(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(_GI, "Instruction for @@profile.display_name@@.\n")
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "web_eu": {
                        "deployment_id": "dep-eu",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                        "model_settings": {"model": "gemini-2.5-flash"},
                    },
                    "web_us": {
                        "deployment_id": "dep-us",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                        "model_settings": {"model": "gemini-2.5-pro"},
                    },
                },
            },
            "profile_2": {
                "app_id": "${namespace}-profile-2",
                "manifests": [
                    "manifests/profiles/profile_2/identity.yaml",
                    "manifests/profiles/profile_2/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-p2",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            },
        },
    )
    out_dist = tmp_path / "dist_prune"
    out_dist.mkdir()
    user_zip = _write(out_dist / "user_backup.zip", b"keep-me")
    user_art = _write(out_dist / "notes.artifact.json", '{"keep": true}\n')
    build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert (out_dist / "profile_1-web-eu.zip").is_file()
    assert (out_dist / "profile_1-web-us.zip").is_file()
    assert (out_dist / "profile_2.zip").is_file()

    # Remove profile_2 and profile_1's web_us deployment.
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "web_eu": {
                        "deployment_id": "dep-eu",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                        "model_settings": {"model": "gemini-2.5-flash"},
                    },
                },
            },
        },
    )
    build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert (out_dist / "profile_1.zip").is_file()
    assert not (out_dist / "profile_1-web-eu.zip").exists()
    assert not (out_dist / "profile_1-web-eu.artifact.json").exists()
    assert not (out_dist / "profile_1-web-us.zip").exists()
    assert not (out_dist / "profile_1-web-us.artifact.json").exists()
    assert not (out_dist / "profile_2.zip").exists()
    assert not (out_dist / "profile_2.artifact.json").exists()
    assert user_zip.read_bytes() == b"keep-me"
    assert user_art.is_file()


def test_plain_modality_prose_in_txt_and_md_passes(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.w(_GI, "## Modality Guidelines\nModality: Voice\n")
    ws.w("agents/default_agent/notes.md", "Modality: Text\n")
    out = ws.build(tmp_path / "out_prose").out_dir
    assert "## Modality Guidelines" in _rt(out / _GI)
    assert "Modality: Text" in _rt(out / "agents/default_agent/notes.md")


def test_commit_distribution_zips_rejects_symlink_or_dir_and_cleanup_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-1",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            }
        },
    )
    out_sym = tmp_path / "dist_sym"
    out_sym.mkdir()
    target_file = _write(tmp_path / "outside.zip", b"outside")
    (out_sym / "profile_1.zip").symlink_to(target_file)
    swap_calls: list[Path] = []
    real_swap = builder_mod.swap_staging_dir

    def _spy_swap(src: Path, dst: Path) -> Path | None:
        swap_calls.append(dst)
        return real_swap(src, dst)

    monkeypatch.setattr(builder_mod, "swap_staging_dir", _spy_swap)
    with pytest.raises(BuildError, match="Refusing to overwrite symlink"):
        build_all(ws.core, ws.manifests, out_sym, "prod", package_zip=True)
    assert not swap_calls
    assert target_file.read_bytes() == b"outside"
    assert (out_sym / "profile_1.zip").is_symlink()
    monkeypatch.setattr(builder_mod, "swap_staging_dir", real_swap)

    out_dir_dest = tmp_path / "dist_dir"
    out_dir_dest.mkdir()
    (out_dir_dest / "profile_1.artifact.json").mkdir()
    with pytest.raises(BuildError, match="Refusing to overwrite directory"):
        build_all(ws.core, ws.manifests, out_dir_dest, "prod", package_zip=True)
    assert (out_dir_dest / "profile_1.artifact.json").is_dir()

    out_ro = tmp_path / "dist_cleanup_warn"
    build_all(ws.core, ws.manifests, out_ro, "prod", package_zip=True)
    ws.w(_GI, "Updated for @@profile.display_name@@.\n")
    real_unlink = Path.unlink

    def _fail_bak_unlink(self: Path, missing_ok: bool = False) -> None:
        if ".bak-" in self.name:
            raise OSError("simulated permission denied on backup unlink")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _fail_bak_unlink)
    reps = build_all(ws.core, ws.manifests, out_ro, "prod", package_zip=True)
    assert reps[0].zip_path == out_ro / "profile_1.zip"
    assert (out_ro / "profile_1.zip").is_file()


def test_collect_prior_distribution_artifacts_skips_unreadable_and_symlinks(
    tmp_path: Path,
) -> None:
    out_root = tmp_path / "dist_prior"
    out_root.mkdir()
    unreadable = out_root / "unreadable_dir"
    unreadable.mkdir()
    unreadable.chmod(0o000)

    sym_marker_dir = out_root / "profile_sym" / "digital_app"
    sym_marker_dir.mkdir(parents=True)
    real_marker = _write(tmp_path / "real_marker", "cxas-build\n")
    (sym_marker_dir / ".cxas-build-output").symlink_to(real_marker)
    _write(
        sym_marker_dir / BUILD_MANIFEST_FILENAME,
        json.dumps(
            {
                "schema_version": CONTRACT_SCHEMA_VERSION,
                "member": {
                    "profile_id": "profile_sym",
                    "environment": "prod",
                    "channel": "DIGITAL_APP",
                },
                "artifact_path": "should_ignore_marker.zip",
            }
        ),
    )

    sym_manifest_dir = out_root / "profile_sym2" / "digital_app"
    sym_manifest_dir.mkdir(parents=True)
    _write(sym_manifest_dir / ".cxas-build-output", "cxas-build\n")
    real_manifest = _write(
        tmp_path / "real_manifest.json",
        json.dumps(
            {
                "schema_version": CONTRACT_SCHEMA_VERSION,
                "member": {
                    "profile_id": "profile_sym2",
                    "environment": "prod",
                    "channel": "DIGITAL_APP",
                },
                "artifact_path": "should_ignore_manifest.zip",
            }
        ),
    )
    (sym_manifest_dir / BUILD_MANIFEST_FILENAME).symlink_to(real_manifest)

    try:
        artifacts = distribution_mod.collect_prior_distribution_artifacts(
            out_root
        )
        assert artifacts == set()
    finally:
        unreadable.chmod(0o755)


def test_failed_build_in_fresh_nested_out_root_cleans_up_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            "profile_1": {
                "app_id": "${namespace}-profile-1",
                "manifests": [
                    "manifests/profiles/profile_1/identity.yaml",
                    "manifests/profiles/profile_1/channel_policy.yaml",
                ],
                "deployments": {
                    "digital_app": {
                        "deployment_id": "dep-1",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            }
        },
    )
    nested_root = tmp_path / "fresh_nested/a/b/dist_out"
    real_pkg = distribution_mod.package_app_archive

    def _fail_zip_stage(src_dir: Path, dest_zip: Path) -> Path:
        if ".tmp-dist-zips-" in dest_zip.parent.name:
            raise OSError("simulated zip stage failure")
        return real_pkg(src_dir, dest_zip)

    monkeypatch.setattr(
        distribution_mod, "package_app_archive", _fail_zip_stage
    )
    with pytest.raises(BuildError, match="Failed to package"):
        build_all(ws.core, ws.manifests, nested_root, "prod", package_zip=True)
    assert not (tmp_path / "fresh_nested").exists()


def test_all_tombstoned_model_settings_omits_empty_dict_and_dedupes(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    ws.w(_GI, "Instruction for @@profile.display_name@@.\n")
    ws.edit_m(
        _POL1,
        lambda d: d["channels"]["VOICE_TELEPHONY"].pop("entry_agent", None),
    )
    _write(
        tmp_path / "envs/base/config.yaml",
        {
            "namespace": "acme",
            "env_vars": {"api": _API_TPL},
            "models": {"default": {"agent": {"temperature": 0.2}}},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-p1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "digital_app": {
                            "deployment_id": "dep-dig",
                            "channel": "DIGITAL_APP",
                            "modality": "TEXT",
                            "model_settings": {"temperature": 0.2},
                        },
                        "voice_telephony": {
                            "deployment_id": "dep-voice",
                            "channel": "VOICE_TELEPHONY",
                            "modality": "AUDIO",
                        },
                    },
                }
            },
        },
    )
    _write(
        tmp_path / "envs/prod/config.yaml",
        {
            "extends": "base",
            "models": {"default": {"agent": {"temperature": None}}},
            "distributions": {
                "profile_1": {
                    "deployments": {
                        "digital_app": {"model_settings": {"temperature": None}}
                    }
                }
            },
        },
    )
    out_dist = tmp_path / "dist_tombstone_dedupe"
    reps = build_all(ws.core, ws.manifests, out_dist, "prod", package_zip=True)
    assert len(reps) == 2
    assert reps[0].deduped
    assert reps[1].deduped
    assert (out_dist / "profile_1.zip").is_file()
    for rep in reps:
        assert "modelSettings" not in _rj(rep.out_dir / "app.json")
        assert "modelSettings" not in _rj(
            rep.out_dir / "agents/default_agent/default_agent.json"
        )


def test_json_modality_tags_and_prose_pass_through(
    tmp_path: Path,
) -> None:
    ws_prose = _ws(tmp_path)
    ws_prose.w(
        "agents/default_agent/default_agent.json",
        {"displayName": "default_agent", "instruction": "Modality: Voice"},
    )
    out = ws_prose.build(tmp_path / "out_json_prose").out_dir
    assert (
        _rj(out / "agents/default_agent/default_agent.json")["instruction"]
        == "Modality: Voice"
    )

    ws_agent = _ws(tmp_path)
    ws_agent.w(
        "agents/default_agent/default_agent.json",
        {
            "displayName": "default_agent",
            "instruction": "{@startModality_Voice}\nHi\n{@endModality_Voice}",
        },
    )
    out = ws_agent.build(tmp_path / "out_inline_agent_modality").out_dir
    agent = _rj(out / "agents/default_agent/default_agent.json")
    assert (
        agent["instruction"]
        == "{@startModality_Voice}\nHi\n{@endModality_Voice}"
    )

    ws_app_root = tmp_path / "inline_app"
    ws_app_root.mkdir()
    ws_app = _ws(ws_app_root)
    ws_app.w(
        "app.json",
        {
            "displayName": "App",
            "rootAgent": "default_agent",
            "globalInstruction": (
                "{@startModality_Text}\nHi\n{@endModality_Text}"
            ),
        },
    )
    out = ws_app.build(tmp_path / "out_inline_app_modality").out_dir
    app = _rj(out / "app.json")
    assert (
        app["globalInstruction"]
        == "{@startModality_Text}\nHi\n{@endModality_Text}"
    )


@pytest.mark.parametrize(
    "tag",
    [
        "{@ startModality_x}",
        "{@startmodality_x}",
        "{@STARTModality_x}",
        "{@STARTMODALITY_x}",
        "{@\nstartModality_x}",
    ],
)
@pytest.mark.parametrize("path", [_GI, "notes.yaml", "notes.json", "key.json"])
def test_modality_tag_case_and_whitespace_variants_fail_closed(
    tmp_path: Path, tag: str, path: str
) -> None:
    ws = _ws(tmp_path)
    if path == _GI:
        ws.w(path, f"{tag}\nSay hi.\n")
    elif path == "key.json":
        ws.w(f"agents/default_agent/{path}", {tag: "note"})
    else:
        ws.w(f"agents/default_agent/{path}", {"note": tag})
    _fail(ws, "Malformed modality")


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


PYTHON_LIB_BRAND_NAME = "Brand X"
_CB_1_REL = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"


def _assert_no_python_lib_in_zip(zp: Path | None) -> set[str]:
    names = _zip_names(zp)
    assert not any(
        n.startswith(("python_lib/", "agent/python_lib/")) for n in names
    )
    return names


def _exec_bundled_run(source: str) -> Any:
    ns: Any = {}
    exec(source, ns)
    return ns["run"]()


def _build_profile(
    core: Path,
    manifests: Path,
    out: Path,
    *,
    profile: str = "brand_x",
    channel: str = "WEB",
    native_python_env: bool = False,
) -> Any:
    return build_app(
        core,
        manifests,
        profile,
        channel,
        "prod",
        out,
        package_zip=True,
        native_python_env=native_python_env,
    )


def _write_ws(
    tmp_path: Path, core_files: dict[str, Any], manifest_files: dict[str, Any]
) -> tuple[Path, Path]:
    core, manifests = tmp_path / "core", tmp_path / "manifests"
    (core.parent / ".git").mkdir(parents=True, exist_ok=True)
    _write(core.parent / "envs/prod/config.yaml", "{}\n")
    for root, files in ((core, core_files), (manifests, manifest_files)):
        for rel, body in files.items():
            _write(root / rel, body)
    return core, manifests


def _make_python_lib_build_workspace(
    tmp_path: Path, *, display_name: str = 'O\'Brien "Café"\nLine2 — 日本語'
) -> tuple[Path, Path]:
    core_files: dict[str, Any] = {
        "python_lib/__init__.py": "",
        "python_lib/branding.py": (
            f'from __future__ import annotations\nBRAND_NAME = "{PYTHON_LIB_BRAND_NAME}"\n'
            'def greet(user: str) -> str: return f"Welcome to {BRAND_NAME}, {user}!"\n'
        ),
        "python_lib/web_only.py": 'WIDGET = "rich_card"\n',
        _CB_1_REL: (
            "from __future__ import annotations\n"
            "from python_lib.branding import greet as brand_greet\n"
            "import python_lib.web_only\n"
            'def run() -> tuple[str, str]: return (python_lib.web_only.WIDGET, brand_greet("Alice"))\n'
        ),
        "agents/root_agent/root_agent.json": {"displayName": "root_agent"},
        "agents/root_agent/instruction.txt": "Hi @@profile.display_name@@.\n",
        "app.json": {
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
        },
        "environment.json": {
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
        },
    }
    manifest_files = {
        "profiles/brand_x/identity.yaml": yaml.safe_dump(
            {"profile_id": "brand_x", "display_name": display_name}
        ),
        "profiles/brand_x/channel_policy.yaml": (
            "profile_id: brand_x\nchannels:\n"
            "  WEB:\n    supported_modalities: [TEXT]\n"
            "  VOICE_TELEPHONY:\n    supported_modalities: [AUDIO]\n"
        ),
    }
    return _write_ws(tmp_path, core_files, manifest_files)


def _make_brand_a_workspace(tmp_path: Path) -> tuple[Path, Path, str]:
    entrypoint = (
        "import python_lib.guards\n"
        "def before_model_callback(cb, llm_request): return python_lib.guards.check()\n"
    )
    core_dir, manifests = _write_ws(
        tmp_path,
        {
            "python_lib/guards.py": 'PROFILE = "@@profile.profile_id@@"\ndef check(): return PROFILE\n',
            _CB_1_REL: entrypoint,
            "agents/root_agent/root_agent.json": {"displayName": "root_agent"},
            "agents/root_agent/instruction.txt": "Hi.",
            "app.json": {"displayName": "App", "rootAgent": "root_agent"},
        },
        {
            "profiles/brand_a/identity.yaml": "profile_id: brand_a\ndisplay_name: Brand A\n",
            "profiles/brand_a/channel_policy.yaml": (
                "profile_id: brand_a\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n"
            ),
        },
    )
    return core_dir, manifests, entrypoint


def test_cli_build_native_python_env_flag_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    args = ["build", "--core-dir", "c", "--manifests-dir", "m", "--env", "prod"]
    parsed = get_parser().parse_args(
        [*args, "--out", "o", "--all", "--native-python-env"]
    )
    assert parsed.native_python_env


def test_build_app_bundles_shared_python_inline(tmp_path: Path) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    out = tmp_path / "dist_bundled"
    rep = _build_profile(core_dir, manifests, out, profile="brand_a")
    assert BUNDLE_START_MARKER in _rt(out / _CB_1_REL)
    _assert_no_python_lib_in_zip(rep.zip_path)
    assert BUNDLE_START_MARKER in _zip_read(rep.zip_path, f"agent/{_CB_1_REL}")


_GUARDRAIL_PY_REL = "guardrails/pii_guard/python_code.py"


def _add_python_guardrail(core_dir: Path, code: str) -> None:
    _write(
        core_dir / "guardrails/pii_guard/pii_guard.json",
        {
            "displayName": "pii_guard",
            "codeCallback": {
                "beforeModelCallback": {"pythonCode": _GUARDRAIL_PY_REL}
            },
        },
    )
    _write(core_dir / _GUARDRAIL_PY_REL, code)


@pytest.mark.usefixtures("isolated_python_lib")
def test_build_app_bundles_python_lib_into_guardrail_callback(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    _add_python_guardrail(
        core_dir,
        "import python_lib.guards\n"
        "def run(): return python_lib.guards.check()\n",
    )
    rep = _build_profile(
        core_dir, manifests, tmp_path / "dist", profile="brand_a"
    )
    zipped = _zip_read(rep.zip_path, f"agent/{_GUARDRAIL_PY_REL}")
    assert BUNDLE_START_MARKER in zipped
    assert _exec_bundled_run(zipped) == "@@profile.profile_id@@"


def test_build_app_rejects_unresolved_python_lib_import_in_guardrail(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    _add_python_guardrail(
        core_dir, "import python_lib.missing_mod\ndef run(): return 1\n"
    )
    with pytest.raises(BuildError, match=r"python_lib\.missing_mod"):
        _build_profile(
            core_dir, manifests, tmp_path / "dist", profile="brand_a"
        )


def test_build_app_native_python_env_mode(tmp_path: Path) -> None:
    core_dir, manifests, entrypoint = _make_brand_a_workspace(tmp_path)
    _write(core_dir / "pythonEnvFiles/requirements.txt", "")
    out = tmp_path / "dist_native"
    rep = _build_profile(
        core_dir, manifests, out, profile="brand_a", native_python_env=True
    )
    assert _rt(out / _CB_1_REL) == entrypoint
    _assert_no_python_lib_in_zip(rep.zip_path)
    assert _zip_read(rep.zip_path, f"agent/{_CB_1_REL}") == entrypoint


def test_build_app_native_python_env_requires_python_env_files(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    with pytest.raises(BuildError, match="no pythonEnvFiles/ directory"):
        _build_profile(
            core_dir,
            manifests,
            tmp_path / "dist_native",
            profile="brand_a",
            native_python_env=True,
        )


def test_build_app_zip_archive_32mib_exact_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MAX_TOTAL_ARCHIVE_BYTES == 32 * 1024 * 1024
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    probe_rep = _build_profile(core, manifests, tmp_path / "probe")
    assert probe_rep.zip_path is not None
    with zipfile.ZipFile(probe_rep.zip_path) as zf:
        exact_bytes = sum(info.file_size for info in zf.infolist())

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes)
    ok_rep = _build_profile(core, manifests, tmp_path / "exact_ok")
    assert ok_rep.zip_path is not None
    assert ok_rep.zip_path.is_file()

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes - 1)
    with pytest.raises(BuildError, match="exceeds total archive budget"):
        _build_profile(core, manifests, tmp_path / "over_limit")


def test_build_all_distribution_zip_enforces_max_archive_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    _write(
        tmp_path / "envs/prod/config.yaml",
        "distributions:\n"
        "  brand_a:\n"
        "    app_id: brand-a-app\n"
        "    manifests:\n"
        "      - manifests/profiles/brand_a/identity.yaml\n"
        "      - manifests/profiles/brand_a/channel_policy.yaml\n"
        "    deployments:\n"
        "      web:\n"
        "        channel: WEB\n"
        "        deployment_id: dep-web\n"
        "        modality: TEXT\n",
    )
    probe_reps = build_all(
        core,
        manifests,
        tmp_path / "probe",
        "prod",
        package_zip=True,
        project_root=tmp_path,
    )
    assert probe_reps[0].zip_path is not None
    with zipfile.ZipFile(probe_reps[0].zip_path) as zf:
        final_bytes = sum(info.file_size for info in zf.infolist())

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", final_bytes)
    ok_reps = build_all(
        core,
        manifests,
        tmp_path / "exact_ok",
        "prod",
        package_zip=True,
        project_root=tmp_path,
    )
    assert ok_reps[0].zip_path is not None
    assert ok_reps[0].zip_path.is_file()

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", final_bytes - 1)
    with pytest.raises(BuildError, match="exceeds total archive budget"):
        build_all(
            core,
            manifests,
            tmp_path / "over_limit",
            "prod",
            package_zip=True,
            project_root=tmp_path,
        )


@pytest.mark.usefixtures("isolated_python_lib")
def test_build_bundles_python_lib_into_zip_entrypoint_and_executes(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    out_web = tmp_path / "dist_web"
    rep_web = _build_profile(core, manifests, out_web, channel="WEB")
    rep_voice = _build_profile(
        core, manifests, tmp_path / "dist_voice", channel="VOICE_TELEPHONY"
    )
    _assert_no_python_lib_in_zip(rep_web.zip_path)
    web_cb = _zip_read(rep_web.zip_path, f"agent/{_CB_1_REL}")
    assert BUNDLE_START_MARKER in web_cb
    assert "'python_lib.web_only'" in web_cb
    assert _exec_bundled_run(web_cb) == (
        "rich_card",
        f"Welcome to {PYTHON_LIB_BRAND_NAME}, Alice!",
    )
    # Python sources are copied verbatim (no channel tree-shaking inside .py),
    # so the voice build carries the same bundle closure.
    assert _zip_read(rep_voice.zip_path, f"agent/{_CB_1_REL}") == web_cb

    manifest = BuildManifest.load_json(out_web / BUILD_MANIFEST_FILENAME)
    assert manifest.python_lib is not None
    assert (
        manifest.python_lib.present,
        manifest.python_lib.native_python_env,
        [rel for rel, _ in manifest.python_lib.entrypoints],
    ) == (True, False, [_CB_1_REL])


def test_build_zip_with_python_lib_env_var_booleans_and_determinism(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    rep1 = _build_profile(core, manifests, tmp_path / "out1")
    rep2 = _build_profile(core, manifests, tmp_path / "out2")
    assert rep1.zip_path is not None
    assert rep2.zip_path is not None
    sha1 = hashlib.sha256(rep1.zip_path.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(rep2.zip_path.read_bytes()).hexdigest()
    assert sha1 == sha2

    app_cfg = json.loads(_zip_read(rep1.zip_path, "agent/app.json"))
    enabled = app_cfg["loggingSettings"]["bigqueryExportSettings"]["enabled"]
    decls = {
        d["name"]: d["schema"]["default"]
        for d in app_cfg["variableDeclarations"]
    }
    assert json.dumps(enabled) == "true"
    assert json.dumps(decls["feature_flag"]) == "true"
    assert decls["api_host"] == "api.prod.example.com"


def _cli_build_profile(
    core: Path, manifests: Path, out: Path, *extra: str
) -> subprocess.CompletedProcess[str]:
    return _run_build_cli(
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
            str(out),
            *extra,
        ]
    )


def test_cli_build_native_python_env_zip_e2e(tmp_path: Path) -> None:
    r_help = _run_build_cli(["build", "--help"])
    assert r_help.returncode == 0, r_help.stderr
    assert "--native-python-env" in r_help.stdout

    core, manifests = _make_python_lib_build_workspace(tmp_path)
    _write(core / "pythonEnvFiles/requirements.txt", "")
    out_native = tmp_path / "cli_native"
    r_build = _cli_build_profile(
        core, manifests, out_native, "--native-python-env", "--zip"
    )
    assert r_build.returncode == 0, r_build.stderr
    assert BUNDLE_START_MARKER not in _rt(out_native / _CB_1_REL)

    zips = list(out_native.glob("*.zip"))
    assert len(zips) == 1
    _assert_no_python_lib_in_zip(zips[0])
    assert BUNDLE_START_MARKER not in _zip_read(zips[0], f"agent/{_CB_1_REL}")


def test_build_app_rejects_symlinks_in_core_python_lib(tmp_path: Path) -> None:
    secret = tmp_path / "outside_secret.py"
    secret.write_text(
        "SECRET = 'EXFILTRATED_VIA_BUILD_APP'\n", encoding="utf-8"
    )
    core, manifests = _make_python_lib_build_workspace(tmp_path / "ws")
    os.symlink(secret, core / "python_lib" / "leak.py")
    _write(
        core
        / "agents/root_agent/before_model_callbacks/cb_leak/python_code.py",
        "import python_lib.leak\ndef run(): return python_lib.leak.SECRET\n",
    )
    with pytest.raises((BuildError, PythonBundlerError, ValueError)):
        _build_profile(core, manifests, tmp_path / "dist_leak")


def test_cli_build_non_utf8_python_lib_clean_error(tmp_path: Path) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path / "cli_enc")
    (core / "python_lib" / "bad_enc.py").write_bytes(b"\xff\xfe\x00invalid\n")
    r = _cli_build_profile(core, manifests, tmp_path / "cli_enc_out")
    assert r.returncode != 0
    assert "Traceback" not in r.stderr


@pytest.mark.parametrize(
    ("rel_mod", "bad_src", "native_env"),
    [
        ("branding.py", "def broken_native(:\n    pass\n", True),
        ("unused_broken.py", "def broken_unused(:\n    pass\n", False),
        ("branding.py", "return 1\n", False),
    ],
    ids=["native_syntax_error", "unused_syntax_error", "top_level_return"],
)
def test_build_app_rejects_invalid_python_lib_sources(
    tmp_path: Path, rel_mod: str, bad_src: str, native_env: bool
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path / "ws")
    (core / "python_lib" / rel_mod).write_text(bad_src, "utf-8")
    with pytest.raises(BuildError):
        _build_profile(
            core, manifests, tmp_path / "dist", native_python_env=native_env
        )


def test_build_app_rejects_cross_profile_leak_in_python_lib(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(
        tmp_path / "ws_leak", display_name="Alpha Bank"
    )
    _write(
        manifests / "profiles/brand_y/identity.yaml",
        "profile_id: brand_y\ndisplay_name: Beta Bank\n"
        "profile_variables:\n  legal_entity: Beta Financial Corp\n",
    )
    _write(
        manifests / "profiles/brand_y/channel_policy.yaml",
        "profile_id: brand_y\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
    )
    _write(
        core / "python_lib/branding.py",
        'def greet(user: str) -> str: return "Welcome to Beta Financial Corp"\n',
    )
    with pytest.raises(BuildError, match="leaked identity value"):
        _build_profile(core, manifests, tmp_path / "dist_leak")


def test_build_app_rejects_undeclared_brand_var_in_python_lib(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(
        tmp_path / "ws_undeclared"
    )
    _write(
        core / "python_lib/branding.py",
        "def greet(ctx) -> str:\n"
        '    return ctx.get_variable("profile_undeclared_key")\n',
    )
    with pytest.raises(BuildError, match="undeclared profile variable"):
        _build_profile(core, manifests, tmp_path / "dist_undeclared")
