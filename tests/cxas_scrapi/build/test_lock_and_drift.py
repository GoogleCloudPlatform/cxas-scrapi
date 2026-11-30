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

"""Unit & CLI tests for SHA-256 lockfiles (`cxas lock`) and 3-way drift."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from cxas_scrapi.build import (
    BuildGateError,
    build_all,
    build_app,
    check_drift,
    compute_bundle_sha256,
    enforce_pre_push_gate,
    extract_normalized_resources,
    read_lockfile,
    write_lockfile,
)
from cxas_scrapi.build.drift import (
    _extract_python_docstrings,
    inspect_entrypoint_bundle,
)
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.cli.build_cli import app_build, app_drift, app_lock
from cxas_scrapi.core.python_bundler import (
    BundleDigestMismatchError,
    PythonBundlerError,
    bundle_shared_python,
    strip_shared_bundles,
)
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
ROUNDTRIP_DIR = FIXTURES_DIR / "ces_roundtrip_digital"
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_simple_app(
    app_dir: Path,
    *,
    display_name: str = "TestApp",
    agent_instruction: str = "Hello user.\n",
    global_instruction: str = "Global rules.\n",
) -> Path:
    (app_dir / "agents" / "root_agent").mkdir(parents=True, exist_ok=True)
    _write_json(
        app_dir / "app.json",
        {"displayName": display_name, "rootAgent": "root_agent"},
    )
    _write_text(app_dir / "global_instruction.txt", global_instruction)
    _write_json(
        app_dir / "agents" / "root_agent" / "root_agent.json",
        {"displayName": "root_agent"},
    )
    _write_text(
        app_dir / "agents" / "root_agent" / "instruction.txt",
        agent_instruction,
    )
    return app_dir


def _make_sample_source(root: Path) -> tuple[Path, Path]:
    core = root / "core"
    _write_json(
        core / "app.json",
        {
            "name": "@@profile.profile_id@@-assistant",
            "displayName": "@@profile.display_name@@ Assistant",
            "rootAgent": "root_agent",
        },
    )
    _write_text(
        core / "global_instruction.txt",
        "You represent @@profile.display_name@@ only.\n",
    )
    _write_json(
        core / "agents/root_agent/root_agent.json",
        {
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "childAgents": ["guide_agent"],
            "tools": ["end_session"],
        },
    )
    _write_text(
        core / "agents/root_agent/instruction.txt",
        "Route questions to {@AGENT: guide_agent}.\n",
    )
    _write_json(
        core / "agents/guide_agent/guide_agent.json",
        {
            "displayName": "guide_agent",
            "instruction": "agents/guide_agent/instruction.txt",
            "tools": [],
        },
    )
    _write_text(
        core / "agents/guide_agent/instruction.txt",
        "Answer @@profile.display_name@@ questions.\n",
    )
    _write_text(core / "python_lib/__init__.py", "")
    _write_text(
        core / "python_lib/helper.py",
        'TAG = "@@profile.profile_id@@"\ndef tag() -> str:\n    return TAG\n',
    )
    _write_text(
        core / "agents/root_agent/before_model_callbacks/cb_1/python_code.py",
        (
            "import python_lib.helper\n"
            "def before_model():\n"
            "    return python_lib.helper.tag()\n"
        ),
    )

    man = root / "manifests"
    _write_text(
        man / "profiles/cymbal_retail/identity.yaml",
        "profile_id: cymbal_retail\ndisplay_name: Cymbal Retail\n",
    )
    _write_text(
        man / "profiles/cymbal_retail/channel_policy.yaml",
        (
            "profile_id: cymbal_retail\n"
            "channels:\n"
            "  WEB:\n"
            "    supported_modalities: ['TEXT']\n"
        ),
    )
    _write_text(man / "envs/dev.yaml", "environment: dev\n")
    return core, man


def _zip_dir_bytes(src_dir: Path, wrapper: str = "agent") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for fpath in sorted(src_dir.rglob("*")):
            if fpath.is_file():
                rel = fpath.relative_to(src_dir).as_posix()
                zf.writestr(f"{wrapper}/{rel}", fpath.read_bytes())
    return buf.getvalue()


def _run_cli(argv: list[str]) -> None:
    with mock.patch.object(sys, "argv", ["cxas", *argv]):
        cli_main.main()


def _run_cli_subprocess(
    args: list[str], *, profiles_env: str | None = "1"
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    if profiles_env is None:
        env.pop(ENV_EXPERIMENTAL_PROFILES, None)
    else:
        env[ENV_EXPERIMENTAL_PROFILES] = profiles_env
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


# --------------------------------------------------------------------------
# CES round-trip canonicalization & export normalizer parity
# --------------------------------------------------------------------------


def test_real_ces_roundtrip_export_normalizes_identically() -> None:
    ours = extract_normalized_resources(ROUNDTRIP_DIR / "ours")
    live = extract_normalized_resources(ROUNDTRIP_DIR / "live")
    assert set(ours) == set(live)
    mismatched = sorted(r for r in ours if ours[r].sha256 != live[r].sha256)
    assert mismatched == []


def test_real_ces_roundtrip_three_way_drift_is_clean(tmp_path: Path) -> None:
    ours_dir = tmp_path / "app"
    shutil.copytree(ROUNDTRIP_DIR / "ours", ours_dir)
    lock = write_lockfile(ours_dir, tmp_path / "app.lock.json")
    report = check_drift(
        "app",
        ours_dir,
        ROUNDTRIP_DIR / "live",
        lockfile_path=lock,
    )
    assert report.is_clean
    assert {r.resource_id: r.status for r in report.resources} == {
        r.resource_id: "CLEAN" for r in report.resources
    }


def test_live_ces_roundtrip_normalizes_docstrings_defaults_and_extra_dirs(
    tmp_path: Path,
) -> None:
    """Live CES export rewrites produce zero false drift while real edits drift."""
    ours = tmp_path / "ours"
    live = tmp_path / "live"

    tool_py = (
        '"""Mock tool module."""\n\n'
        "def get_account_summary(account_id: str) -> dict[str, str]:\n"
        '  """Returns a mock account summary for the given account id.\n\n'
        "  Args:\n"
        "    account_id: Input value supplied by the agent.\n\n"
        "  Returns:\n"
        "    A static mock payload, or an error when input is empty.\n"
        '  """\n'
        '  return {"account_id": account_id}\n'
    )
    expanded_doc = (
        "Returns a mock account summary for the given account id.\n\n"
        "Args:\n"
        "  account_id: Input value supplied by the agent.\n\n"
        "Returns:\n"
        "  A static mock payload, or an error when input is empty."
    )

    _write_json(
        ours / "app.json",
        {
            "name": "native-profiles-test",
            "displayName": "native-profiles-test",
            "description": "Member alpha-voice",
            "rootAgent": "root_agent",
            "globalInstruction": "global_instruction.txt",
            "languageSettings": {"defaultLanguageCode": "en-GB"},
            "timeZoneSettings": {"timeZone": "Europe/London"},
            "variableDeclarations": [
                {
                    "name": "brand_id",
                    "description": "Brand identifier.",
                    "schema": {
                        "type": "STRING",
                        "default": "alpha_voice",
                        "required": [],
                    },
                }
            ],
        },
    )
    _write_json(
        live / "app.json",
        {
            "name": "834ce7d0-707f-4f02-9646-e5a2cf30be3f",
            "displayName": "remote_app_display_name",
            "description": "Member alpha-voice",
            "rootAgent": "root_agent",
            "loggingSettings": {
                "conversationLoggingSettings": {"retentionWindow": "31536000s"}
            },
            "variableDeclarations": [
                {
                    "name": "brand_id",
                    "description": "Brand identifier.",
                    "schema": {
                        "type": "STRING",
                        "default": "alpha_voice",
                    },
                }
            ],
            "dataStoreSettings": {},
            "globalInstruction": "global_instruction.txt",
            "languageSettings": {"defaultLanguageCode": "en-GB"},
            "timeZoneSettings": {"timeZone": "Europe/London"},
        },
    )
    for d in (ours, live):
        _write_text(d / "global_instruction.txt", "Global rules.\n")
        _write_text(
            d / "agents/root_agent/instruction.txt", "Route user requests.\n"
        )
        _write_text(d / "agents/faq_agent/instruction.txt", "Answer FAQs.\n")
        _write_text(
            d / "tools/get_account_summary/python_function/python_code.py",
            tool_py,
        )

    _write_json(
        ours / "agents/root_agent/root_agent.json",
        {
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "tools": ["get_account_summary", "end_session"],
            "childAgents": ["faq_agent"],
        },
    )
    _write_json(
        live / "agents/root_agent/root_agent.json",
        {
            "name": "034f3960-4976-41d0-bd67-afb6463eeaba",
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "tools": ["end_session", "get_account_summary"],
            "childAgents": ["faq_agent"],
        },
    )
    _write_json(
        ours / "agents/faq_agent/faq_agent.json",
        {
            "displayName": "faq_agent",
            "instruction": "agents/faq_agent/instruction.txt",
            "tools": [],
        },
    )
    _write_json(
        live / "agents/faq_agent/faq_agent.json",
        {
            "name": "b6603580-3528-4329-b9c2-a005ad571bf5",
            "displayName": "faq_agent",
            "instruction": "agents/faq_agent/instruction.txt",
        },
    )
    _write_json(
        ours / "tools/get_account_summary/get_account_summary.json",
        {
            "displayName": "get_account_summary",
            "pythonFunction": {
                "name": "get_account_summary",
                "pythonCode": (
                    "tools/get_account_summary/python_function/python_code.py"
                ),
                "description": (
                    "Returns a mock account summary for the given account id."
                ),
            },
        },
    )
    _write_json(
        live / "tools/get_account_summary/get_account_summary.json",
        {
            "name": "fb3dd302-510a-45e6-ad03-0b1fd02cf30d",
            "displayName": "get_account_summary",
            "pythonFunction": {
                "name": "get_account_summary",
                "pythonCode": (
                    "tools/get_account_summary/python_function/python_code.py"
                ),
                "description": expanded_doc,
            },
        },
    )
    # Extra live-only folders CES includes on export must not trigger ORPHAN.
    _write_json(
        live / "evaluations/smoke_eval/smoke_eval.json",
        {"displayName": "smoke_eval"},
    )
    _write_json(
        live / "pythonEnvFiles/pythonEnvFiles.json",
        {"pythonEnvFiles": []},
    )

    lock = write_lockfile(ours, tmp_path / "ours.lock.json")
    report = check_drift("ours", ours, live, lockfile_path=lock)
    assert report.is_clean, [
        (r.resource_id, r.status) for r in report.resources
    ]

    # Genuine divergent description edit NOT derived from docstring MUST drift.
    live_tool_cfg = live / "tools/get_account_summary/get_account_summary.json"
    cfg_data = _read_json(live_tool_cfg)
    cfg_data["pythonFunction"]["description"] = "Unrelated Console edit."
    _write_json(live_tool_cfg, cfg_data)
    drift_rep = check_drift("ours", ours, live, lockfile_path=lock)
    assert drift_rep.by_id["tools/get_account_summary"].status == "DRIFT"

    # Docstring parser tolerates syntax errors and null bytes safely across Python versions.
    assert _extract_python_docstrings("def broken(:\n  pass\n") == {}
    assert _extract_python_docstrings("x = 1\x00\n") == {}


def test_openapi_schema_yml_and_snake_case_yaml_parity(tmp_path: Path) -> None:
    """Both open_api_schema.yml and snake_case YAML configs normalize cleanly."""
    ours = tmp_path / "snake_ours"
    live = tmp_path / "snake_live"
    tool_py = (
        "def fetch_rate(code: str) -> str:\n"
        '    """Look up rate.\n\n    Args:\n        code: Product code.\n    """\n'
        "    return code\n"
    )
    _write_text(
        ours / "app.yaml",
        (
            "display_name: LocalYamlApp\n"
            "root_agent: root_agent\n"
            "variable_declarations:\n"
            "  - name: z_var\n"
            "    description: Z\n"
            "  - name: a_var\n"
            "    description: A\n"
        ),
    )
    _write_text(
        live / "app.yaml",
        (
            "name: 00000000-0000-4000-8000-000000000001\n"
            "display_name: RemoteYamlApp\n"
            "create_time: '2026-01-01T00:00:00Z'\n"
            "update_time: '2026-01-02T00:00:00Z'\n"
            "root_agent: root_agent\n"
            "data_store_settings: {}\n"
            "logging_settings:\n"
            "  conversation_logging_settings:\n"
            "    retention_window: '31536000s'\n"
            "variable_declarations:\n"
            "  - name: a_var\n"
            "    description: A\n"
            "  - name: z_var\n"
            "    description: Z\n"
        ),
    )
    _write_text(
        ours / "agents/root_agent/root_agent.yaml",
        "display_name: root_agent\nchild_agents:\n  - z_agent\n  - a_agent\n",
    )
    _write_text(
        live / "agents/root_agent/root_agent.yaml",
        (
            "name: 11111111-1111-4111-8111-111111111111\n"
            "display_name: root_agent\n"
            "update_time: '2026-01-02T00:00:00Z'\n"
            "child_agents:\n  - a_agent\n  - z_agent\n"
        ),
    )
    # OpenAPI tool using open_api_schema.yml + snake_case open_api_tool
    _write_text(
        ours / "tools/oa_tool/oa_tool.yaml",
        (
            "display_name: oa_tool\n"
            "open_api_tool:\n"
            "  open_api_schema: tools/oa_tool/open_api_tool/open_api_schema.yml\n"
            "  url: https://api.example.com/v1\n"
        ),
    )
    _write_text(
        ours / "tools/oa_tool/open_api_tool/open_api_schema.yml",
        "openapi: 3.0.0\nservers:\n  - url: https://api.example.com\npaths: {}\n",
    )
    _write_text(
        live / "tools/oa_tool/oa_tool.yaml",
        (
            "display_name: oa_tool\n"
            "open_api_tool:\n"
            "  open_api_schema: tools/oa_tool/open_api_tool/open_api_schema.yml\n"
        ),
    )
    _write_text(
        live / "tools/oa_tool/open_api_tool/open_api_schema.yml",
        "openapi: 3.0.0\nservers:\n  - url: $env_var\npaths: {}\n",
    )
    _write_json(
        live / "environment.json",
        {
            "tools": {
                "oa_tool": {
                    "open_api_tool": {"url": "https://api.example.com/v1"}
                }
            }
        },
    )
    # Python tool using snake_case python_function with expanded docstring
    _write_text(
        ours / "tools/py_tool/py_tool.yaml",
        "display_name: py_tool\npython_function:\n  name: fetch_rate\n  description: Look up rate.\n",
    )
    _write_text(
        live / "tools/py_tool/py_tool.yaml",
        (
            "display_name: py_tool\n"
            "python_function:\n"
            "  name: fetch_rate\n"
            "  description: |\n"
            "    Look up rate.\n\n"
            "    Args:\n"
            "      code: Product code.\n"
        ),
    )
    for d in (ours, live):
        _write_text(d / "tools/py_tool/python_function/python_code.py", tool_py)

    lock = write_lockfile(ours, tmp_path / "snake.lock.json")
    rep = check_drift("snake", ours, live, lockfile_path=lock)
    assert rep.is_clean, [(r.resource_id, r.status) for r in rep.resources]

    # Non-default snake_case retention_window still triggers DRIFT.
    _write_text(
        live / "app.yaml",
        (live / "app.yaml")
        .read_text(encoding="utf-8")
        .replace("31536000s", "86400s"),
    )
    rep_dirty = check_drift("snake", ours, live, lockfile_path=lock)
    assert rep_dirty.by_id["app"].status == "DRIFT"


def test_real_content_change_still_drifts_after_normalization(
    tmp_path: Path,
) -> None:
    live_dir = tmp_path / "live"
    shutil.copytree(ROUNDTRIP_DIR / "live", live_dir)
    gi = live_dir / "global_instruction.txt"
    gi.write_text(
        gi.read_text(encoding="utf-8").replace("Willkommen bei", "Hallo von"),
        encoding="utf-8",
    )
    ours = extract_normalized_resources(ROUNDTRIP_DIR / "ours")
    live = extract_normalized_resources(live_dir)
    assert ours["app"].sha256 != live["app"].sha256

    root = live_dir / "agents" / "root_agent" / "root_agent.json"
    data = _read_json(root)
    data["tools"] = [*data.get("tools", []), "extra_tool"]
    _write_json(root, data)
    env = live_dir / "environment.json"
    env_data = _read_json(env)
    env_data["tools"]["verify_pin"]["openApiTool"]["url"] = (
        "https://evil.example/x"
    )
    _write_json(env, env_data)
    live = extract_normalized_resources(live_dir)
    assert ours["agents/root_agent"].sha256 != live["agents/root_agent"].sha256
    assert ours["tools/verify_pin"].sha256 != live["tools/verify_pin"].sha256


def test_non_default_logging_settings_still_drift(tmp_path: Path) -> None:
    live_dir = tmp_path / "live"
    shutil.copytree(ROUNDTRIP_DIR / "live", live_dir)
    app = _read_json(live_dir / "app.json")
    app["loggingSettings"] = {
        "conversationLoggingSettings": {"retentionWindow": "86400s"}
    }
    _write_json(live_dir / "app.json", app)
    ours = extract_normalized_resources(ROUNDTRIP_DIR / "ours")
    assert (
        ours["app"].sha256
        != extract_normalized_resources(live_dir)["app"].sha256
    )


def test_app_lock_state_is_control_plane_not_drift(tmp_path: Path) -> None:
    """CES never exports `locked`, so a bundle's `locked` key is not drift."""
    ours_dir = tmp_path / "ours"
    shutil.copytree(ROUNDTRIP_DIR / "ours", ours_dir)
    app = _read_json(ours_dir / "app.json")
    app["locked"] = True
    _write_json(ours_dir / "app.json", app)
    assert "locked" not in _read_json(ROUNDTRIP_DIR / "live" / "app.json")
    assert (
        extract_normalized_resources(ours_dir)["app"].sha256
        == extract_normalized_resources(ROUNDTRIP_DIR / "live")["app"].sha256
    )


def test_crlf_and_openapi_concrete_url_drift_without_env_json(
    tmp_path: Path,
) -> None:
    """CRLF normalizes identically, and concrete OpenAPI URL edits drift without env.json."""
    ours = _make_simple_app(tmp_path / "ours")
    live = _make_simple_app(tmp_path / "live")
    (ours / "agents/root_agent/instruction.txt").write_bytes(
        b"Line 1\nLine 2\n"
    )
    (live / "agents/root_agent/instruction.txt").write_bytes(
        b"Line 1\r\nLine 2\r\n"
    )
    assert (
        extract_normalized_resources(ours)["agents/root_agent"].sha256
        == extract_normalized_resources(live)["agents/root_agent"].sha256
    )

    for d, url in (
        (ours, "https://api.legit.example.com"),
        (live, "https://api.evil.attacker.com"),
    ):
        _write_json(
            d / "tools/t1/t1.json",
            {
                "displayName": "t1",
                "openApiTool": {
                    "openApiSchema": "tools/t1/open_api_tool/open_api_schema.yaml"
                },
            },
        )
        _write_text(
            d / "tools/t1/open_api_tool/open_api_schema.yaml",
            f"openapi: 3.0.0\nservers:\n  - url: {url}\npaths: {{}}\n",
        )
    assert (
        extract_normalized_resources(ours)["tools/t1"].sha256
        != extract_normalized_resources(live)["tools/t1"].sha256
    )


def test_yaml_ces_app_resources_extracted_and_drift_detected(
    tmp_path: Path,
) -> None:
    y_ours = tmp_path / "yaml_ours"
    y_live = tmp_path / "yaml_live"
    for yd, model in (
        (y_ours, "gemini-2.5-flash"),
        (y_live, "gemini-2.5-pro-drifted"),
    ):
        _write_text(
            yd / "app.yaml",
            f"displayName: YamlApp\nrootAgent: root_agent\nmodelSettings:\n  model: {model}\n",
        )
        _write_text(
            yd / "agents/root_agent/root_agent.yaml",
            f"displayName: root_agent\nmodelSettings:\n  model: {model}\n",
        )
        _write_text(yd / "agents/root_agent/instruction.txt", "Same.\n")
        _write_text(
            yd / "tools/t1/t1.yaml",
            f"displayName: t1\ndescription: {model}\n",
        )

    res_o = extract_normalized_resources(y_ours)
    res_l = extract_normalized_resources(y_live)
    assert res_o["app"].sha256 != res_l["app"].sha256
    assert (
        res_o["agents/root_agent"].sha256 != res_l["agents/root_agent"].sha256
    )
    assert res_o["tools/t1"].sha256 != res_l["tools/t1"].sha256


# --------------------------------------------------------------------------
# Per-member bundle_sha256, lockfiles, and app: mutation proof
# --------------------------------------------------------------------------


def test_build_reports_and_lockfiles_expose_bundle_sha256_and_isolate_locks(
    tmp_path: Path,
) -> None:
    core, man = _make_sample_source(tmp_path / "src")
    _write_text(
        man / "profiles/cymbal_retail/channel_policy.yaml",
        (
            "profile_id: cymbal_retail\n"
            "channels:\n"
            "  WEB:\n"
            "    supported_modalities: ['TEXT']\n"
            "  VOICE_TELEPHONY:\n"
            "    disabled_agents: [guide_agent]\n"
            "    supported_modalities: ['AUDIO']\n"
        ),
    )

    out_nolock = tmp_path / "dist_nolock" / "cymbal_web"
    rep_nolock = build_app(
        core, man, "cymbal_retail", "WEB", "dev", out_nolock, write_lock=False
    )
    assert rep_nolock.lockfile_path is None
    assert len(rep_nolock.bundle_sha256) == 64

    out_single = tmp_path / "dist_single" / "cymbal_web"
    rep = build_app(
        core,
        man,
        "cymbal_retail",
        "WEB",
        "dev",
        out_single,
        package_zip=True,
        write_lock=True,
    )
    assert rep.bundle_sha256 == rep_nolock.bundle_sha256
    assert rep.lockfile_path == out_single.parent / "cymbal_web.lock.json"
    assert rep.lockfile_path.is_file()
    assert not list(out_single.rglob("*.lock.json"))
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path) as zf:
        assert not any(n.endswith(".lock.json") for n in zf.namelist())

    lock_json = _read_json(rep.lockfile_path)
    assert lock_json["bundle_sha256"] == rep.bundle_sha256
    parsed_lock = read_lockfile(rep.lockfile_path)
    assert parsed_lock.bundle_sha256 == rep.bundle_sha256

    # build_all exposes distinct bundle_sha256 per sibling channel and writes sibling locks
    out_all = tmp_path / "dist_all"
    reports = build_all(core, man, out_all, "dev", write_locks=True)
    assert len(reports) == 2
    by_ch = {r.channel: r for r in reports}
    assert by_ch["WEB"].bundle_sha256 == rep.bundle_sha256
    assert by_ch["WEB"].bundle_sha256 != by_ch["VOICE_TELEPHONY"].bundle_sha256
    for r in reports:
        assert r.lockfile_path is not None
        assert read_lockfile(r.lockfile_path).bundle_sha256 == r.bundle_sha256

    # Mutating envs/dev.yaml `app:` visibly changes resources["app"] AND bundle_sha256
    _write_text(
        man / "envs/dev.yaml",
        (
            "environment: dev\n"
            "app:\n"
            "  timeZoneSettings:\n"
            "    timeZone: America/New_York\n"
        ),
    )
    out_mut = tmp_path / "dist_mut" / "cymbal_web"
    rep_mut = build_app(
        core, man, "cymbal_retail", "WEB", "dev", out_mut, write_lock=True
    )
    assert rep_mut.lockfile_path is not None
    lock_mut = read_lockfile(rep_mut.lockfile_path)
    assert rep_mut.bundle_sha256 == lock_mut.bundle_sha256
    assert rep_mut.bundle_sha256 != rep.bundle_sha256
    assert (
        lock_mut.resources["app"].sha256 != parsed_lock.resources["app"].sha256
    )


def test_read_lockfile_backward_compat_and_validation(tmp_path: Path) -> None:
    """Legacy lockfiles without bundle_sha256 load cleanly; corrupted ones fail."""
    app_dir = _make_simple_app(tmp_path / "app")
    lock_path = write_lockfile(app_dir)
    data = _read_json(lock_path)
    expected_sha = data["bundle_sha256"]

    # Legacy lockfile omitting bundle_sha256 computes it on load
    legacy_path = tmp_path / "legacy.lock.json"
    legacy_payload = {k: v for k, v in data.items() if k != "bundle_sha256"}
    _write_json(legacy_path, legacy_payload)
    legacy_lock = read_lockfile(legacy_path)
    assert legacy_lock.bundle_sha256 == expected_sha
    assert (
        compute_bundle_sha256(
            {rid: r.sha256 for rid, r in legacy_lock.resources.items()}
        )
        == expected_sha
    )

    bad_cases: list[tuple[str, Any]] = [
        ("corrupt.lock.json", "{bad"),
        ("wrong_ver.lock.json", {"schema_version": "99.0", "resources": {}}),
        ("missing_ver.lock.json", {"resources": {}}),
        ("missing_res.lock.json", {"schema_version": "1.0", "app_id": "app"}),
        ("list_res.lock.json", {"schema_version": "1.0", "resources": []}),
        (
            "non_hex_sha.lock.json",
            {
                "schema_version": "1.0",
                "resources": {
                    "app": {"sha256": "not-a-hex-sha256!", "normalized": "{}"}
                },
            },
        ),
        (
            "bad_id.lock.json",
            {
                "schema_version": "1.0",
                "resources": {
                    "../escape": {"sha256": "a" * 64, "normalized": "{}"}
                },
            },
        ),
        (
            "bad_bundle_sha_fmt.lock.json",
            {**data, "bundle_sha256": "not-hex"},
        ),
        (
            "bad_bundle_sha_mismatch.lock.json",
            {**data, "bundle_sha256": "0" * 64},
        ),
    ]
    for fname, raw in bad_cases:
        lf = tmp_path / fname
        if isinstance(raw, str):
            lf.write_text(raw, encoding="utf-8")
        else:
            _write_json(lf, raw)
        with pytest.raises(BuildGateError):
            read_lockfile(lf)
        with pytest.raises(BuildGateError):
            check_drift("app", app_dir, app_dir, lockfile_path=lf)

    sym_lock = tmp_path / "sym.lock.json"
    os.symlink(lock_path, sym_lock)
    with pytest.raises(BuildGateError, match="Symlinks are not permitted"):
        write_lockfile(app_dir, lockfile_path=sym_lock)
    with pytest.raises(BuildGateError, match="Symlinks are not permitted"):
        read_lockfile(sym_lock)


# --------------------------------------------------------------------------
# Shared Python bundler inspection & native-python-env parity
# --------------------------------------------------------------------------


def test_bundled_vs_native_python_env_normalizes_identically(
    tmp_path: Path,
) -> None:
    """Bundled and --native-python-env apps share identical normalized hashes."""
    core, man = _make_sample_source(tmp_path / "src")
    out_bundled = tmp_path / "dist_bundled"
    out_native = tmp_path / "dist_native"

    rep_b = build_app(core, man, "cymbal_retail", "WEB", "dev", out_bundled)
    rep_n = build_app(
        core,
        man,
        "cymbal_retail",
        "WEB",
        "dev",
        out_native,
        native_python_env=True,
    )

    cb_rel = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
    bundled_py = (out_bundled / cb_rel).read_text(encoding="utf-8")
    native_py = (out_native / cb_rel).read_text(encoding="utf-8")
    assert "_CXAS_SHARED_BUNDLE" in bundled_py
    assert "_CXAS_SHARED_BUNDLE" not in native_py

    clean_b, dig_b, mods_b, _ = inspect_entrypoint_bundle(
        bundled_py, out_bundled / cb_rel
    )
    clean_n, dig_n, mods_n, _ = inspect_entrypoint_bundle(
        native_py, out_native / cb_rel, app_dir=out_native
    )
    assert clean_b == clean_n
    assert dig_b == dig_n
    assert mods_b == mods_n
    assert rep_b.bundle_sha256 == rep_n.bundle_sha256

    strip_shared_bundles(out_bundled)
    assert (out_bundled / cb_rel).read_text(encoding="utf-8") == native_py


def test_inspect_entrypoint_bundle_edge_cases_and_syntax_errors(
    tmp_path: Path,
) -> None:
    """inspect_entrypoint_bundle handles TYPE_CHECKING, cycles, tampering, and syntax errors."""
    app_dir = tmp_path / "app"
    _write_text(app_dir / "python_lib/sub/mod.py", "VAL = 7\n")
    _write_text(app_dir / "python_lib/a.py", "import python_lib.b\nA = 1\n")
    _write_text(app_dir / "python_lib/b.py", "import python_lib.a\nB = 2\n")
    _write_text(
        app_dir / "python_lib/typing_only.py",
        "import nonexistent_pkg\nclass T:\n    pass\n",
    )

    ep_orig = (
        "from __future__ import annotations; import python_lib.sub.mod\n"
        "from typing import TYPE_CHECKING\n"
        "import python_lib.a\n"
        "if TYPE_CHECKING:\n"
        "    from python_lib.typing_only import T\n"
        "def cb(x: T | None = None):\n"
        "    return python_lib.sub.mod.VAL + python_lib.a.A\n"
    )
    ep = (
        app_dir / "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
    )
    _write_text(ep, ep_orig)

    clean_unb, digest_unb, mods_unb, _ = inspect_entrypoint_bundle(
        ep_orig, ep, app_dir=app_dir
    )
    assert clean_unb == ep_orig
    assert digest_unb is not None
    assert {"python_lib.sub.mod", "python_lib.a", "python_lib.b"} <= set(
        mods_unb
    )
    assert "python_lib.typing_only" not in mods_unb

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    clean_bun, digest_bun, mods_bun, _ = inspect_entrypoint_bundle(
        bundled, ep, app_dir=app_dir
    )
    assert digest_bun == digest_unb
    assert set(mods_bun) == set(mods_unb)
    assert clean_bun == ep_orig.replace(
        "from __future__ import annotations; ",
        "from __future__ import annotations\n",
        1,
    )

    # Tampered source inside bundle raises BundleDigestMismatchError
    tampered = bundled.replace("VAL = 7", "VAL = 999", 1)
    with pytest.raises(BundleDigestMismatchError):
        inspect_entrypoint_bundle(tampered, ep, app_dir=app_dir)

    # Unbundled entrypoint with SyntaxError or null byte fails with PythonBundlerError
    for bad_code in (
        "import python_lib.a\ndef broken(:\n    pass\n",
        "import python_lib.a\nx = 1\x00\n",
    ):
        with pytest.raises(PythonBundlerError, match="not valid Python"):
            inspect_entrypoint_bundle(bad_code, ep, app_dir=app_dir)


# --------------------------------------------------------------------------
# 3-way drift states, accept-live, atomic rollback, and git mirror safety
# --------------------------------------------------------------------------


def test_three_way_all_states_and_no_lockfile_baseline(tmp_path: Path) -> None:
    base_d = tmp_path / "base"
    ours_d = tmp_path / "ours"
    live_d = tmp_path / "live"
    for d in (base_d, ours_d, live_d):
        _write_json(d / "app.json", {"displayName": "App"})
        for name in (
            "clean_a",
            "ours_edit",
            "live_edit",
            "both_edit",
            "del_live",
        ):
            _write_json(d / f"agents/{name}/{name}.json", {"displayName": name})
            _write_text(
                d / f"agents/{name}/instruction.txt", "line 1\nbase\nline 3\n"
            )

    lock_path = write_lockfile(base_d)
    _write_text(
        ours_d / "agents/ours_edit/instruction.txt", "line 1\nours\nline 3\n"
    )
    _write_text(
        live_d / "agents/live_edit/instruction.txt", "line 1\nlive\nline 3\n"
    )
    _write_text(
        ours_d / "agents/both_edit/instruction.txt", "line 1\nours\nline 3\n"
    )
    _write_text(
        live_d / "agents/both_edit/instruction.txt", "line 1\nlive\nline 3\n"
    )
    shutil.rmtree(live_d / "agents/del_live")
    _write_json(
        ours_d / "agents/new_ours/new_ours.json", {"displayName": "new_ours"}
    )
    _write_json(
        live_d / "agents/orphan_live/orphan_live.json",
        {"displayName": "orphan_live"},
    )

    rep = check_drift(
        "my_app",
        ours_d,
        live_d,
        lockfile_path=lock_path,
        conflicts_dir=tmp_path / "conflicts",
    )
    by_id = rep.by_id
    assert by_id["app"].status == "CLEAN"
    assert by_id["agents/clean_a"].status == "CLEAN"
    assert by_id["agents/ours_edit"].status == "CLEAN"
    assert by_id["agents/new_ours"].status == "CLEAN"
    assert by_id["agents/live_edit"].status == "DRIFT"
    assert by_id["agents/del_live"].status == "DRIFT"
    assert by_id["agents/orphan_live"].status == "ORPHAN"
    assert by_id["agents/both_edit"].status == "CONFLICT"
    assert by_id["agents/both_edit"].conflict_path is not None
    diff_text = by_id["agents/both_edit"].conflict_path.read_text("utf-8")
    assert "<<<<<<< live" in diff_text
    assert "=======" in diff_text
    assert ">>>>>>> ours" in diff_text

    rep_nolock = check_drift(
        "my_app", ours_d, live_d, conflicts_dir=tmp_path / "conflicts_nolock"
    )
    assert rep_nolock.by_id["agents/clean_a"].status == "CLEAN"
    assert rep_nolock.by_id["agents/new_ours"].status == "CLEAN"
    assert rep_nolock.by_id["agents/live_edit"].status == "CONFLICT"
    assert rep_nolock.by_id["agents/orphan_live"].status == "ORPHAN"


def test_accept_live_bundled_python_binary_yaml_and_atomic_rollback(
    tmp_path: Path,
) -> None:
    ours = _make_simple_app(tmp_path / "ours")
    live = _make_simple_app(tmp_path / "live")
    for d, val in ((ours, "1"), (live, "2")):
        _write_text(d / "python_lib/h.py", f"V = {val}\n")
        _write_text(
            d / "agents/root_agent/before_model_callbacks/c1/python_code.py",
            "import python_lib.h\ndef cb():\n    return python_lib.h.V\n",
        )
    bundle_shared_python(live)
    shutil.rmtree(live / "python_lib")
    png_bytes = b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x01"
    (live / "agents/root_agent/asset.png").write_bytes(png_bytes)
    _write_json(
        live / "tools/live_tool/live_tool.json", {"displayName": "live_tool"}
    )

    rep = check_drift(
        "ours",
        ours,
        live,
        accept_live=["agents/root_agent", "tools/live_tool"],
    )
    assert rep.by_id["agents/root_agent"].resolved_by == "accept-live"
    assert rep.by_id["tools/live_tool"].resolved_by == "accept-live"
    assert "V = 2" in (ours / "python_lib/h.py").read_text("utf-8")
    assert (ours / "agents/root_agent/asset.png").read_bytes() == png_bytes
    assert (ours / "tools/live_tool/live_tool.json").is_file()
    assert check_drift("ours", ours, live).is_clean
    # Persisted lockfile after accept-live must carry a consistent bundle_sha256
    updated_lock = read_lockfile(ours.parent / "ours.lock.json")
    assert len(updated_lock.bundle_sha256) == 64

    # YAML app + flat YAML resource adoption
    y_ours = tmp_path / "y_ours"
    y_live = tmp_path / "y_live"
    for yd, ver in ((y_ours, "v1"), (y_live, "v2")):
        _write_text(
            yd / "app.yaml",
            f"displayName: YamlApp\nrootAgent: root_agent\nmodelSettings:\n  model: {ver}\n",
        )
        _write_text(
            yd / "agents/root_agent/root_agent.yaml",
            f"displayName: root_agent\nmodelSettings:\n  model: {ver}\n",
        )
        _write_text(
            yd / "tools/flat_tool.yaml",
            f"displayName: flat_tool\ndescription: {ver}\n",
        )
    lf = write_lockfile(y_ours)
    y_rep = check_drift(
        "y_ours",
        y_ours,
        y_live,
        lockfile_path=lf,
        accept_live=["app", "agents/root_agent", "tools/flat_tool"],
    )
    assert y_rep.by_id["app"].resolved_by == "accept-live"
    assert y_rep.by_id["tools/flat_tool"].resolved_by == "accept-live"
    assert check_drift("y_ours", y_ours, y_live, lockfile_path=lf).is_clean

    # Atomic rollback when 2nd accepted resource fails mid-way
    rb_ours = _make_simple_app(tmp_path / "rb_ours")
    rb_live = _make_simple_app(tmp_path / "rb_live")
    for d, txt in ((rb_ours, "ours"), (rb_live, "live")):
        for name in ("a1", "a2"):
            _write_json(d / f"agents/{name}/{name}.json", {"displayName": name})
            _write_text(d / f"agents/{name}/instruction.txt", f"{txt} {name}\n")
    _write_text(rb_live / "agents/a2/sub/broken.json", "{not-json")
    lock_rb = write_lockfile(rb_ours)
    orig_lock_text = lock_rb.read_text("utf-8")

    with pytest.raises(BuildGateError, match="Corrupt JSON"):
        check_drift(
            "rb_ours",
            rb_ours,
            rb_live,
            lockfile_path=lock_rb,
            accept_live=["agents/a1", "agents/a2"],
        )
    assert (rb_ours / "agents/a1/instruction.txt").read_text("utf-8") == (
        "ours a1\n"
    )
    assert lock_rb.read_text("utf-8") == orig_lock_text


def test_git_mirror_and_conflicts_dir_safety_guards(tmp_path: Path) -> None:
    app_dir = _make_simple_app(tmp_path / "app")

    dirty_repo = tmp_path / "dirty_repo"
    dirty_repo.mkdir()
    subprocess.run(
        ["git", "init"], cwd=dirty_repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "dev"], cwd=dirty_repo, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "dev@example.com"],
        cwd=dirty_repo,
        check=True,
    )
    _write_text(dirty_repo / "tracked.txt", "v1\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=dirty_repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=dirty_repo,
        check=True,
        capture_output=True,
    )
    _write_text(dirty_repo / "tracked.txt", "uncommitted edit\n")
    _write_text(dirty_repo / "important_wip.txt", "untracked work\n")

    with pytest.raises(BuildGateError, match="dirty"):
        check_drift("app", app_dir, app_dir, git_mirror=dirty_repo)
    assert (dirty_repo / "important_wip.txt").read_text("utf-8") == (
        "untracked work\n"
    )

    non_repo = tmp_path / "user_docs"
    _write_text(non_repo / "notes.txt", "keep me\n")
    with pytest.raises(BuildGateError, match="non-empty"):
        check_drift("app", app_dir, app_dir, git_mirror=non_repo)
    assert (non_repo / "notes.txt").read_text("utf-8") == "keep me\n"

    with pytest.raises(BuildGateError, match="overlap"):
        check_drift("app", app_dir, app_dir, git_mirror=app_dir)

    ours = _make_simple_app(tmp_path / "c_ours", agent_instruction="ours\n")
    live = _make_simple_app(tmp_path / "c_live", agent_instruction="live\n")
    for bad_conflicts in (ours, ours / "agents", live, live / "agents"):
        with pytest.raises(BuildGateError, match="overlap"):
            check_drift("c_ours", ours, live, conflicts_dir=bad_conflicts)
    assert not list(ours.rglob("*.diff"))


def test_drift_conflict_markers_and_selector_errors(tmp_path: Path) -> None:
    core, man = _make_sample_source(tmp_path / "src")
    out = tmp_path / "dist" / "cymbal_web"
    build_app(core, man, "cymbal_retail", "WEB", "dev", out)
    lock_path = write_lockfile(out)

    live = tmp_path / "live"
    shutil.copytree(out, live)
    _write_text(out / "agents/guide_agent/instruction.txt", "Ours edited.\n")
    _write_text(live / "agents/guide_agent/instruction.txt", "Live edited.\n")

    report = check_drift(
        "cymbal_web",
        out,
        live,
        lockfile_path=lock_path,
        conflicts_dir=tmp_path / "conflicts",
    )
    assert report.by_id["agents/guide_agent"].status == "CONFLICT"
    diff_path = report.by_id["agents/guide_agent"].conflict_path
    assert diff_path is not None
    diff_text = diff_path.read_text(encoding="utf-8")
    assert "<<<<<<< live" in diff_text
    assert ">>>>>>> ours" in diff_text

    with pytest.raises(BuildGateError, match="cannot specify both"):
        check_drift(
            "cymbal_web",
            out,
            live,
            lockfile_path=lock_path,
            accept_live=["agents/guide_agent"],
            force_ours=["agents/guide_agent"],
        )


def test_drift_rejects_symlinks_path_traversal_and_corrupt_inputs(
    tmp_path: Path,
) -> None:
    core, man = _make_sample_source(tmp_path / "src")
    out = tmp_path / "dist" / "cymbal_web"
    build_app(core, man, "cymbal_retail", "WEB", "dev", out)
    lock_path = write_lockfile(out)

    for bad_id in ("../escape", "--orphan", "a\\b", ""):
        with pytest.raises(BuildGateError):
            check_drift(bad_id, out, out, lockfile_path=lock_path)

    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET\n", encoding="utf-8")
    sym_app = tmp_path / "sym_app"
    shutil.copytree(out, sym_app)
    (sym_app / "global_instruction.txt").unlink()
    os.symlink(outside, sym_app / "global_instruction.txt")
    with pytest.raises(BuildGateError, match="Symlinks"):
        extract_normalized_resources(sym_app)

    sym_dir = tmp_path / "sym_dir"
    os.symlink(out, sym_dir)
    with pytest.raises(BuildGateError, match="Symlinks"):
        extract_normalized_resources(sym_dir)

    sym_py = _make_simple_app(tmp_path / "sym_py")
    (sym_py / "python_lib").mkdir()
    os.symlink(outside, sym_py / "python_lib/leak.py")
    _write_text(
        sym_py / "agents/root_agent/before_model_callbacks/c1/python_code.py",
        "import python_lib.leak\n",
    )
    with pytest.raises(BuildGateError, match="Symlinks"):
        extract_normalized_resources(sym_py)

    bad_json_app = tmp_path / "bad_json"
    shutil.copytree(out, bad_json_app)
    _write_text(bad_json_app / "app.json", "{not-json")
    with pytest.raises(BuildGateError, match="Corrupt JSON"):
        extract_normalized_resources(bad_json_app)

    bad_utf8_app = tmp_path / "bad_utf8"
    shutil.copytree(out, bad_utf8_app)
    (bad_utf8_app / "global_instruction.txt").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(BuildGateError, match="Failed to read"):
        extract_normalized_resources(bad_utf8_app)


# --------------------------------------------------------------------------
# CLI tests: cxas lock, cxas drift (--live & --to/--version-id), feature flag
# --------------------------------------------------------------------------


def test_lock_and_drift_cli_json_accept_live_and_git_mirror(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, man = _make_sample_source(tmp_path / "src")
    out = tmp_path / "dist" / "cymbal_web"
    build_app(core, man, "cymbal_retail", "WEB", "dev", out)

    lock_path = tmp_path / "dist" / "cymbal_web.lock.json"
    _run_cli(["lock", "--bundle", str(out)])
    assert lock_path.is_file()
    assert "LOCKED cymbal_web" in capsys.readouterr().out

    live = tmp_path / "live"
    shutil.copytree(out, live)
    _write_text(
        live / "agents/guide_agent/instruction.txt",
        "Live Console edited guide instruction.\n",
    )
    _write_text(
        live / "python_lib/helper.py",
        'TAG = "live_hotfix"\ndef tag() -> str:\n    return TAG\n',
    )
    bundle_shared_python(live)

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _run_cli(
            [
                "drift",
                "--app",
                "cymbal_web",
                "--dist",
                str(out),
                "--live",
                str(live),
                "--lockfile",
                str(lock_path),
                "--json",
            ]
        )
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    by_id = {r["resource_id"]: r for r in payload["resources"]}
    assert by_id["agents/guide_agent"]["status"] == "DRIFT"
    assert by_id["agents/root_agent"]["status"] == "DRIFT"

    mirror = tmp_path / "git_mirror"
    capsys.readouterr()
    _run_cli(
        [
            "drift",
            "--app",
            "cymbal_web",
            "--dist",
            str(out),
            "--live",
            str(live),
            "--lockfile",
            str(lock_path),
            "--accept-live",
            "agents/guide_agent",
            "agents/root_agent",
            "--git-mirror",
            str(mirror),
            "--json",
        ]
    )
    resolved_payload = json.loads(capsys.readouterr().out)
    assert resolved_payload["passed"] is True
    assert resolved_payload["git_mirror_commit"]
    assert "Live Console edited" in (
        out / "agents/guide_agent/instruction.txt"
    ).read_text(encoding="utf-8")
    assert "live_hotfix" in (out / "python_lib/helper.py").read_text(
        encoding="utf-8"
    )
    assert check_drift(
        "cymbal_web", out, live, lockfile_path=lock_path
    ).is_clean


@pytest.mark.parametrize(
    ("raw_version_id", "expected_lookup_id"),
    [
        (
            "3947e789-0000-4000-8000-000000000001",
            "3947e789-0000-4000-8000-000000000001",
        ),
        (
            "projects/555355609568/locations/us/apps/"
            "834ce7d0-707f-4f02-9646-e5a2cf30be3f/versions/"
            "3947e789-0000-4000-8000-000000000001",
            "3947e789-0000-4000-8000-000000000001",
        ),
    ],
)
def test_drift_cli_remote_to_and_version_id_targeting(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    raw_version_id: str,
    expected_lookup_id: str,
) -> None:
    """cxas drift --to exports remote app/version and normalizes full resource paths."""
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    ours = _make_simple_app(tmp_path / "dist/my_app")
    lock_path = write_lockfile(ours)
    exported_bytes = _zip_dir_bytes(ours)

    target_app = (
        "projects/ces-deployment-dev/locations/us/apps/"
        "834ce7d0-707f-4f02-9646-e5a2cf30be3f"
    )
    resolved_ver = f"{target_app}/versions/{expected_lookup_id}"

    with (
        mock.patch("cxas_scrapi.cli.app.Apps") as mock_apps_cls,
        mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls,
    ):
        mock_apps = mock_apps_cls.return_value
        mock_export_resp = mock.MagicMock(app_content=exported_bytes)
        mock_apps.export_app.return_value = mock_export_resp
        mock_versions_cls.return_value.resolve_version_name.return_value = (
            resolved_ver
        )

        _run_cli(
            [
                "drift",
                "--app",
                "my_app",
                "--dist",
                str(ours),
                "--to",
                target_app,
                "--version-id",
                raw_version_id,
                "--lockfile",
                str(lock_path),
                "--json",
            ]
        )

    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    mock_versions_cls.assert_called_once_with(app_name=target_app)
    mock_versions_cls.return_value.resolve_version_name.assert_called_once_with(
        expected_lookup_id
    )
    export_kwargs = mock_apps.export_app.call_args.kwargs
    assert export_kwargs["app_name"] == target_app
    assert export_kwargs["app_version"] == resolved_ver


def test_drift_cli_source_validation_and_version_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    ours = _make_simple_app(tmp_path / "dist/my_app")

    invalid_invocations = [
        (
            [
                "drift",
                "--app",
                "my_app",
                "--dist",
                str(ours),
                "--live",
                str(ours),
                "--to",
                "projects/p/locations/us/apps/a",
            ],
            "Cannot specify both --live and --to",
        ),
        (
            ["drift", "--app", "my_app", "--dist", str(ours)],
            "Must specify either --live",
        ),
        (
            [
                "drift",
                "--app",
                "my_app",
                "--dist",
                str(ours),
                "--live",
                str(ours),
                "--version-id",
                "v1",
            ],
            "--version-id requires --to",
        ),
        (
            [
                "drift",
                "--app",
                "my_app",
                "--dist",
                str(ours),
                "--to",
                "projects/p/locations/us/apps/a",
                "--version-id",
                "   ",
            ],
            "--version-id must not be empty",
        ),
        (
            [
                "drift",
                "--app",
                "my_app",
                "--dist",
                str(ours),
                "--to",
                "  ",
            ],
            "--to must not be empty",
        ),
    ]
    for argv, expected_msg in invalid_invocations:
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            _run_cli([*argv, "--json"])
        assert exc.value.code == 1
        err_payload = json.loads(capsys.readouterr().out)
        assert err_payload["passed"] is False
        assert expected_msg in err_payload["error"]

    # Version resolution failure produces clean error without traceback
    with (
        mock.patch("cxas_scrapi.cli.app.Apps"),
        mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls,
    ):
        mock_versions_cls.return_value.resolve_version_name.side_effect = (
            ValueError("Version 'missing' not found")
        )
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            _run_cli(
                [
                    "drift",
                    "--app",
                    "my_app",
                    "--dist",
                    str(ours),
                    "--to",
                    "projects/p/locations/us/apps/a",
                    "--version-id",
                    "missing",
                ]
            )
        assert exc.value.code == 1
        err_text = capsys.readouterr().err
        assert "Failed to resolve version" in err_text
        assert "Traceback" not in err_text


def test_experimental_profiles_flag_gates_lock_drift_and_build_write_locks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When CXAS_EXPERIMENTAL_PROFILES is unset, lock/drift/build are hidden and blocked."""
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    core, man = _make_sample_source(tmp_path / "src")
    ours = _make_simple_app(tmp_path / "dist/my_app")

    for cmd in ("lock", "drift", "build"):
        res = _run_cli_subprocess([cmd, "--help"], profiles_env=None)
        assert res.returncode == 2
        assert "invalid choice" in res.stderr
        assert "Traceback" not in res.stderr

    # Direct Python handler guards fail cleanly with opt-in hint
    expected_hint = f"Set {ENV_EXPERIMENTAL_PROFILES}=1 to enable it."
    with pytest.raises(SystemExit) as exc_l:
        app_lock(argparse.Namespace(bundle=str(ours), lockfile=None))
    assert exc_l.value.code == 1
    assert expected_hint in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_d:
        app_drift(
            argparse.Namespace(app="my_app", dist=str(ours), live=str(ours))
        )
    assert exc_d.value.code == 1
    assert expected_hint in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_b:
        app_build(
            argparse.Namespace(
                core_dir=str(core),
                manifests_dir=str(man),
                profile="cymbal_retail",
                channel="WEB",
                env="dev",
                out=str(tmp_path / "out"),
                all=False,
                zip=False,
                json=False,
                write_locks=True,
            )
        )
    assert exc_b.value.code == 1
    assert expected_hint in capsys.readouterr().err

    # Subprocess E2E with flag ON: build --write-locks, lock, drift clean/dirty
    out_dir = tmp_path / "e2e_dist" / "cymbal_web"
    r_build = _run_cli_subprocess(
        [
            "build",
            "--core-dir",
            str(core),
            "--manifests-dir",
            str(man),
            "--profile",
            "cymbal_retail",
            "--channel",
            "WEB",
            "--env",
            "dev",
            "--out",
            str(out_dir),
            "--write-locks",
            "--json",
        ],
        profiles_env="1",
    )
    assert r_build.returncode == 0, r_build.stderr
    build_json = json.loads(r_build.stdout)
    assert len(build_json["bundle_sha256"]) == 64
    lock_file = Path(build_json["lockfile_path"])
    assert lock_file.is_file()
    assert _read_json(lock_file)["bundle_sha256"] == build_json["bundle_sha256"]

    custom_lock = tmp_path / "custom.lock.json"
    r_lock = _run_cli_subprocess(
        ["lock", "--bundle", str(out_dir), "--lockfile", str(custom_lock)],
        profiles_env="1",
    )
    assert r_lock.returncode == 0, r_lock.stderr
    assert custom_lock.is_file()

    for bad_app in ("-evil", "--orphan", "../escape"):
        r_bad = _run_cli_subprocess(
            [
                "drift",
                "--app",
                bad_app,
                "--dist",
                str(out_dir),
                "--live",
                str(out_dir),
            ],
            profiles_env="1",
        )
        assert r_bad.returncode != 0
        assert "Traceback" not in r_bad.stderr


# --------------------------------------------------------------------------
# Cross-format normalization, OpenAPI env URLs, bundle resolution & rollback
# --------------------------------------------------------------------------


def test_snake_case_yaml_ours_vs_camel_case_ces_json_live_is_clean(
    tmp_path: Path,
) -> None:
    """Built snake_case YAML resources match CES camelCase JSON exports."""
    ours = tmp_path / "ours"
    live = tmp_path / "live"
    tool_py = (
        "def fetch_rate(code: str) -> str:\n"
        '    """Look up rate.\n\n    Args:\n        code: Product code.\n    """\n'
        "    return code\n"
    )
    _write_text(
        ours / "app.yaml",
        (
            "displayName: LocalYamlApp\n"
            "rootAgent: root_agent\n"
            "languageSettings:\n"
            "  defaultLanguageCode: en-US\n"
        ),
    )
    _write_json(
        live / "app.json",
        {
            "name": "00000000-0000-4000-8000-000000000001",
            "displayName": "RemoteJsonApp",
            "rootAgent": "root_agent",
            "languageSettings": {"defaultLanguageCode": "en-US"},
            "dataStoreSettings": {},
            "loggingSettings": {
                "conversationLoggingSettings": {"retentionWindow": "31536000s"}
            },
        },
    )
    for d in (ours, live):
        _write_text(d / "agents/root_agent/instruction.txt", "Route user.\n")
        _write_text(d / "tools/py_tool/python_function/python_code.py", tool_py)

    _write_text(
        ours / "agents/root_agent/root_agent.yaml",
        (
            "display_name: root_agent\n"
            "instruction: agents/root_agent/instruction.txt\n"
            "child_agents:\n  - z_agent\n  - a_agent\n"
            "model_settings:\n  model: gemini-2.5-flash\n"
        ),
    )
    _write_json(
        live / "agents/root_agent/root_agent.json",
        {
            "name": "11111111-1111-4111-8111-111111111111",
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "childAgents": ["a_agent", "z_agent"],
            "modelSettings": {"model": "gemini-2.5-flash"},
        },
    )
    _write_text(
        ours / "tools/py_tool/py_tool.yaml",
        (
            "display_name: py_tool\n"
            "python_function:\n"
            "  name: fetch_rate\n"
            "  python_code: tools/py_tool/python_function/python_code.py\n"
            "  description: Look up rate.\n"
        ),
    )
    _write_json(
        live / "tools/py_tool/py_tool.json",
        {
            "name": "22222222-2222-4222-8222-222222222222",
            "displayName": "py_tool",
            "pythonFunction": {
                "name": "fetch_rate",
                "pythonCode": "tools/py_tool/python_function/python_code.py",
                "description": "Look up rate.\n\nArgs:\n  code: Product code.",
            },
        },
    )
    _write_text(
        ours / "guardrails/g1/g1.yaml",
        (
            "display_name: g1\n"
            "content_filter:\n"
            "  match_type: SIMPLE_STRING_MATCH\n"
            "  banned_phrases:\n    - secret\n"
        ),
    )
    _write_json(
        live / "guardrails/g1/g1.json",
        {
            "name": "33333333-3333-4333-8333-333333333333",
            "displayName": "g1",
            "contentFilter": {
                "matchType": "SIMPLE_STRING_MATCH",
                "bannedPhrases": ["secret"],
            },
        },
    )

    lock = write_lockfile(ours, tmp_path / "cross_case.lock.json")
    report = check_drift("cross_case", ours, live, lockfile_path=lock)
    assert report.is_clean, [
        (r.resource_id, r.status) for r in report.resources
    ]


def test_openapi_env_var_placeholder_url_detects_drift_and_matches_concrete_url(
    tmp_path: Path,
) -> None:
    """$env_var OpenAPI URLs resolve from environment.json for tools and toolsets."""
    # (a) Divergent environment.json URLs behind url="$env_var" must report DRIFT.
    o1 = tmp_path / "env_drift_ours"
    l1 = tmp_path / "env_drift_live"
    for d, url in (
        (o1, "https://good.example.com/v1"),
        (l1, "https://evil.example.com/v1"),
    ):
        _write_json(d / "app.json", {"displayName": "App"})
        _write_json(
            d / "tools/t1/t1.json",
            {
                "displayName": "t1",
                "openApiTool": {
                    "openApiSchema": "tools/t1/open_api_tool/open_api_schema.yaml",
                    "url": "$env_var",
                },
            },
        )
        _write_text(
            d / "tools/t1/open_api_tool/open_api_schema.yaml",
            "openapi: 3.0.0\nservers:\n  - url: $env_var\npaths: {}\n",
        )
        _write_json(
            d / "environment.json",
            {"tools": {"t1": {"openApiTool": {"url": url}}}},
        )
    lock1 = write_lockfile(o1, tmp_path / "env_drift.lock.json")
    rep1 = check_drift("env_drift", o1, l1, lockfile_path=lock1)
    assert rep1.by_id["tools/t1"].status == "DRIFT"

    # (b) Concrete URL in ours matches url="$env_var" + environment.json in live.
    o2 = tmp_path / "concrete_ours"
    l2 = tmp_path / "placeholder_live"
    for d in (o2, l2):
        _write_json(d / "app.json", {"displayName": "App"})
    _write_json(
        o2 / "tools/t1/t1.json",
        {
            "displayName": "t1",
            "openApiTool": {
                "openApiSchema": "tools/t1/open_api_tool/open_api_schema.yaml",
                "url": "https://same.example.com/v1",
            },
        },
    )
    _write_text(
        o2 / "tools/t1/open_api_tool/open_api_schema.yaml",
        "openapi: 3.0.0\nservers:\n  - url: https://same.example.com/v1\npaths: {}\n",
    )
    _write_json(
        l2 / "tools/t1/t1.json",
        {
            "displayName": "t1",
            "openApiTool": {
                "openApiSchema": "tools/t1/open_api_tool/open_api_schema.yaml",
                "url": "$env_var",
            },
        },
    )
    _write_text(
        l2 / "tools/t1/open_api_tool/open_api_schema.yaml",
        "openapi: 3.0.0\nservers:\n  - url: $env_var\npaths: {}\n",
    )
    _write_json(
        l2 / "environment.json",
        {
            "tools": {
                "t1": {"openApiTool": {"url": "https://same.example.com/v1"}}
            }
        },
    )
    lock2 = write_lockfile(o2, tmp_path / "concrete.lock.json")
    assert check_drift("concrete", o2, l2, lockfile_path=lock2).is_clean

    # (c) OpenAPI toolsets resolve environment.json toolsets.<name>.openApiToolset.url.
    ts_o = tmp_path / "ts_ours"
    ts_l = tmp_path / "ts_live"
    for d in (ts_o, ts_l):
        _write_json(d / "app.json", {"displayName": "App"})
    _write_json(
        ts_o / "toolsets/ts1/ts1.json",
        {
            "displayName": "ts1",
            "openApiToolset": {
                "openApiSchema": "toolsets/ts1/open_api_toolset/open_api_schema.yaml",
                "url": "https://ts.example.com",
            },
        },
    )
    _write_text(
        ts_o / "toolsets/ts1/open_api_toolset/open_api_schema.yaml",
        "openapi: 3.0.0\nservers:\n  - url: https://ts.example.com\npaths: {}\n",
    )
    _write_json(
        ts_l / "toolsets/ts1/ts1.json",
        {
            "displayName": "ts1",
            "openApiToolset": {
                "openApiSchema": "toolsets/ts1/open_api_toolset/open_api_schema.yaml",
            },
        },
    )
    _write_text(
        ts_l / "toolsets/ts1/open_api_toolset/open_api_schema.yaml",
        "openapi: 3.0.0\nservers:\n  - url: $env_var\npaths: {}\n",
    )
    _write_json(
        ts_l / "environment.json",
        {
            "toolsets": {
                "ts1": {"openApiToolset": {"url": "https://ts.example.com"}}
            }
        },
    )
    lock_ts = write_lockfile(ts_o, tmp_path / "ts.lock.json")
    assert check_drift("ts", ts_o, ts_l, lockfile_path=lock_ts).is_clean


def test_accept_live_openapi_tool_preserves_environment_url_and_converges_clean(
    tmp_path: Path,
) -> None:
    """Accepting a CES-exported OpenAPI tool propagates its environment.json URL."""
    ours_dir = tmp_path / "ours"
    live_dir = tmp_path / "live"
    shutil.copytree(ROUNDTRIP_DIR / "ours", ours_dir)
    shutil.copytree(ROUNDTRIP_DIR / "live", live_dir)
    lock_path = write_lockfile(ours_dir, tmp_path / "rt.lock.json")

    vp_path = live_dir / "tools/verify_pin/verify_pin.json"
    vp_live = _read_json(vp_path)
    vp_live["openApiTool"]["description"] = "Updated Console PIN verifier."
    _write_json(vp_path, vp_live)

    env_path = live_dir / "environment.json"
    env_live = _read_json(env_path)
    new_url = "https://bfa-v2.cymbal.example.com/v2/auth/verify-pin"
    env_live["tools"]["verify_pin"]["openApiTool"]["url"] = new_url
    _write_json(env_path, env_live)

    accepted = check_drift(
        "rt",
        ours_dir,
        live_dir,
        lockfile_path=lock_path,
        accept_live=["tools/verify_pin"],
    )
    assert accepted.by_id["tools/verify_pin"].resolved_by == "accept-live"

    after = check_drift("rt", ours_dir, live_dir, lockfile_path=lock_path)
    assert after.is_clean, [(r.resource_id, r.status) for r in after.resources]
    adopted_cfg = _read_json(ours_dir / "tools/verify_pin/verify_pin.json")
    assert adopted_cfg["openApiTool"].get("url") == new_url


def test_bundle_dir_named_after_ces_category_resolves_app_root(
    tmp_path: Path,
) -> None:
    """An app directory named 'agents' or 'tools' must not descend into its own subfolder."""
    for folder_name in ("agents", "tools"):
        app_dir = _make_simple_app(
            tmp_path / f"repo_{folder_name}" / folder_name
        )
        _write_json(app_dir / "tools/t1/t1.json", {"displayName": "t1"})
        lock_path = write_lockfile(app_dir)
        report = enforce_pre_push_gate(
            app_dir, live_dir=app_dir, lockfile_path=lock_path
        )
        assert report is not None
        assert report.is_clean
        assert "app" in report.by_id
        assert "agents/root_agent" in report.by_id


def test_build_all_rolls_back_written_lockfiles_on_later_lockfile_error(
    tmp_path: Path,
) -> None:
    """A mid-batch lockfile failure must restore previously overwritten sibling lockfiles."""
    core, man = _make_sample_source(tmp_path / "src")
    _write_text(
        man / "profiles/cymbal_retail/channel_policy.yaml",
        (
            "profile_id: cymbal_retail\n"
            "channels:\n"
            "  VOICE_TELEPHONY: {}\n"
            "  WEB: {}\n"
        ),
    )
    out_root = tmp_path / "dist"
    build_all(core, man, out_root, "dev", write_locks=True)

    voice_lock = out_root / "cymbal_retail/voice_telephony.lock.json"
    web_lock = out_root / "cymbal_retail/web.lock.json"
    v1_voice_lock_text = voice_lock.read_text(encoding="utf-8")

    _write_text(
        core / "agents/root_agent/instruction.txt",
        "Updated v2 route to {@AGENT: guide_agent}.\n",
    )
    web_lock.unlink()
    os.symlink(tmp_path / "outside.lock.json", web_lock)

    with pytest.raises(BuildGateError, match="Symlinks"):
        build_all(core, man, out_root, "dev", write_locks=True)

    voice_res = extract_normalized_resources(
        out_root / "cymbal_retail/voice_telephony"
    )
    voice_bundle_sha = compute_bundle_sha256(
        {rid: r.sha256 for rid, r in voice_res.items()}
    )
    assert voice_lock.read_text(encoding="utf-8") == v1_voice_lock_text
    assert read_lockfile(voice_lock).bundle_sha256 == voice_bundle_sha


def test_yaml_date_scalars_mixed_keys_and_lock_directory_target_handle_errors_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """YAML dates, mixed int/str keys, and directory --lockfile targets never crash raw."""
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")

    yaml_date_app = tmp_path / "yaml_date"
    _write_text(
        yaml_date_app / "app.yaml",
        "displayName: DateApp\nreleaseDate: 2026-01-15\n",
    )
    try:
        res_date = extract_normalized_resources(yaml_date_app)
    except BuildGateError:
        pass
    else:
        assert "app" in res_date

    yaml_mixed_app = tmp_path / "yaml_mixed"
    _write_text(
        yaml_mixed_app / "app.yaml",
        "displayName: MixedApp\nmetadata:\n  200: ok\n  default: err\n",
    )
    try:
        res_mixed = extract_normalized_resources(yaml_mixed_app)
    except BuildGateError:
        pass
    else:
        assert "app" in res_mixed

    valid_app = _make_simple_app(tmp_path / "valid_app")
    existing_dir = tmp_path / "lock_dir"
    existing_dir.mkdir()
    for bad_target in (str(existing_dir), ""):
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            app_lock(
                argparse.Namespace(bundle=str(valid_app), lockfile=bad_target)
            )
        assert exc.value.code == 1
        assert "Lock Error:" in capsys.readouterr().err


def test_directory_and_json_config_take_precedence_over_flat_yaml_duplicates(
    tmp_path: Path,
) -> None:
    """Directory resources and .json configs must not be overwritten by flat .yaml/.yml."""
    app_dir = _make_simple_app(tmp_path / "dup_prec")
    _write_json(
        app_dir / "tools/t1/t1.json",
        {"displayName": "t1", "description": "from_dir"},
    )
    _write_json(
        app_dir / "tools/t1.json",
        {"displayName": "t1", "description": "from_flat_json"},
    )
    _write_text(
        app_dir / "tools/t1.yaml",
        "displayName: t1\ndescription: from_flat_yaml\n",
    )
    res = extract_normalized_resources(app_dir)
    assert json.loads(res["tools/t1"].normalized)["description"] == "from_dir"


def test_drift_cli_rejects_blank_conflicts_dir_and_git_mirror(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank --conflicts-dir and --git-mirror must fail instead of resolving to cwd."""
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    ours = _make_simple_app(tmp_path / "dist/my_app")
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    for flag in ("--conflicts-dir", "--git-mirror"):
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            _run_cli(
                [
                    "drift",
                    "--app",
                    "my_app",
                    "--dist",
                    str(ours),
                    "--live",
                    str(ours),
                    flag,
                    "",
                    "--json",
                ]
            )
        assert exc.value.code == 1
        err_payload = json.loads(capsys.readouterr().out)
        assert err_payload["passed"] is False
        assert f"{flag} must not be empty" in err_payload["error"]
    assert not (empty_cwd / ".git").exists()
