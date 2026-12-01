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

"""Tests for polymorphic lint rules (P001-P005), 3-slot model pins, and lock."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from cxas_scrapi.build.builder import BuildError, build_app
from cxas_scrapi.build.manifests import ManifestError, ModelPins, load_manifests
from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.utils.linter import (
    CES_PLATFORM_SYSTEM_TOOLS,
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    build_context,
    build_registry,
    collect_lint_report,
    run_rules,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _enable_experimental_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable experimental profiles for polymorphic build/lint tests by default.

    Feature-flag gating tests explicitly clear or override
    ``CXAS_EXPERIMENTAL_PROFILES`` via ``monkeypatch``.
    """
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")


def _make_poly_workspace(
    tmp_path: Path,
    *,
    models: dict[str, str] | None = None,
    locked: bool | None = None,
) -> tuple[Path, Path]:
    core_dir = tmp_path / "core"
    (core_dir / "agents" / "root_agent").mkdir(parents=True)
    (core_dir / "agents" / "web_only_agent").mkdir(parents=True)
    (core_dir / "tools" / "active_tool").mkdir(parents=True)
    (core_dir / "tools" / "disabled_tool").mkdir(parents=True)
    (core_dir / "tools" / "kb_search").mkdir(parents=True)
    (core_dir / "guardrails" / "brand_guard").mkdir(parents=True)
    (core_dir / "guardrails" / "sec_guard").mkdir(parents=True)

    (core_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "@@profile.display_name@@",
                "rootAgent": "root_agent",
                "globalInstruction": "global_instruction.txt",
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "global_instruction.txt").write_text(
        "Welcome to @@profile.display_name@@.\n", encoding="utf-8"
    )
    (core_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "childAgents": ["web_only_agent"],
                "tools": [
                    "active_tool",
                    "disabled_tool",
                    "kb_search",
                    "end_session",
                    "customize_response",
                ],
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Use {@TOOL: active_tool}, {@TOOL: kb_search}, and "
        "{@TOOL: end_session}.\n"
        "{@startToolEnabled_disabled_tool}\n"
        "Also call {@TOOL: disabled_tool}.\n"
        "{@endToolEnabled_disabled_tool}\n",
        encoding="utf-8",
    )
    (core_dir / "agents" / "web_only_agent" / "web_only_agent.json").write_text(
        json.dumps({"displayName": "web_only_agent"}), encoding="utf-8"
    )
    (core_dir / "agents" / "web_only_agent" / "instruction.txt").write_text(
        "Web helper.\n", encoding="utf-8"
    )
    (core_dir / "tools" / "active_tool" / "active_tool.json").write_text(
        json.dumps({"displayName": "active_tool"}), encoding="utf-8"
    )
    (core_dir / "tools" / "disabled_tool" / "disabled_tool.json").write_text(
        json.dumps({"displayName": "disabled_tool"}), encoding="utf-8"
    )
    (core_dir / "tools" / "kb_search" / "kb_search.json").write_text(
        json.dumps(
            {
                "displayName": "kb_search",
                "dataStoreTool": {
                    "modalityConfigs": [
                        {
                            "modalityType": "TEXT",
                            "rewriterConfig": {"disabled": False},
                            "summarizationConfig": {"disabled": False},
                        },
                        {
                            "modalityType": "AUDIO",
                            "rewriterConfig": {"disabled": True},
                            "summarizationConfig": {"disabled": True},
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "brand_guard" / "brand_guard.json").write_text(
        json.dumps(
            {
                "displayName": "brand_guard",
                "llmPolicy": {"prompt": "Guard @@profile.display_name@@."},
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "sec_guard" / "sec_guard.json").write_text(
        json.dumps(
            {
                "displayName": "sec_guard",
                "llmPromptSecurity": {
                    "customPolicy": {"prompt": "Security check."}
                },
            }
        ),
        encoding="utf-8",
    )

    manifests_dir = tmp_path / "manifests"
    b1 = manifests_dir / "profiles" / "brand_1"
    b1.mkdir(parents=True)
    (b1 / "identity.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "display_name": "Alpha Bank",
                "forbidden_tokens": ["LegacyBrand", "SisterSecret"],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (b1 / "channel_policy.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "channels": {
                    "VOICE_TELEPHONY": {
                        "disabled_agents": ["web_only_agent"],
                        "disabled_tools": ["disabled_tool"],
                        "supported_modalities": ["AUDIO"],
                    },
                    "WEB": {"supported_modalities": ["TEXT"]},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    b2 = manifests_dir / "profiles" / "brand_2"
    b2.mkdir(parents=True)
    (b2 / "identity.yaml").write_text(
        yaml.safe_dump(
            {"profile_id": "brand_2", "display_name": "Beta Bank"},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (b2 / "channel_policy.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_2",
                "channels": {"WEB": {"supported_modalities": ["TEXT"]}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    envs_dir = manifests_dir / "envs"
    envs_dir.mkdir(parents=True)
    env_doc: dict[str, object] = {"environment": "prod"}
    if models is not None:
        env_doc["models"] = models
    if locked is not None:
        env_doc["locked"] = locked
    (envs_dir / "prod.yaml").write_text(
        yaml.safe_dump(env_doc, sort_keys=False), encoding="utf-8"
    )
    return core_dir, manifests_dir


def test_build_applies_model_pins_and_lock_policy_clean_lint(
    tmp_path: Path,
) -> None:
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
        locked=True,
    )
    out_dir = tmp_path / "built_b1_voice"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )

    app_data = json.loads((out_dir / "app.json").read_text("utf-8"))
    assert app_data["locked"] is True
    assert app_data["modelSettings"]["model"] == "gemini-3.5-flash"

    agent_data = json.loads(
        (out_dir / "agents" / "root_agent" / "root_agent.json").read_text(
            "utf-8"
        )
    )
    assert agent_data["modelSettings"]["model"] == "gemini-3.5-flash"

    gr_data = json.loads(
        (out_dir / "guardrails" / "brand_guard" / "brand_guard.json").read_text(
            "utf-8"
        )
    )
    assert (
        gr_data["llmPolicy"]["modelSettings"]["model"]
        == "gemini-3.5-flash-lite"
    )
    sec_data = json.loads(
        (out_dir / "guardrails" / "sec_guard" / "sec_guard.json").read_text(
            "utf-8"
        )
    )
    assert (
        sec_data["llmPromptSecurity"]["customPolicy"]["modelSettings"]["model"]
        == "gemini-3.5-flash-lite"
    )

    ds_data = json.loads(
        (out_dir / "tools" / "kb_search" / "kb_search.json").read_text("utf-8")
    )
    text_cfg = ds_data["dataStoreTool"]["modalityConfigs"][0]
    audio_cfg = ds_data["dataStoreTool"]["modalityConfigs"][1]
    assert (
        text_cfg["rewriterConfig"]["modelSettings"]["model"]
        == "gemini-3.5-flash-lite"
    )
    assert (
        text_cfg["summarizationConfig"]["modelSettings"]["model"]
        == "gemini-3.5-flash-lite"
    )
    # Disabled data-store configs are left unpinned.
    assert "modelSettings" not in audio_cfg["rewriterConfig"]

    # Clean lint: zero P001-P005 findings and zero S002/A005 false positives on
    # CES platform system tools (`end_session`, `customize_response`).
    report = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    ids = {r.rule_id for r in report.results}
    for rule_id in ("P001", "P002", "P003", "P004", "P005", "S002", "A005"):
        assert rule_id not in ids, (
            f"Unexpected {rule_id} finding: "
            f"{[r for r in report.results if r.rule_id == rule_id]}"
        )


def test_p001_brand_token_leak_sister_and_forbidden(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_poly_workspace(tmp_path)
    out_dir = tmp_path / "built"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )

    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        instr.read_text("utf-8")
        + "Transfer to Beta Bank or LegacyBrand portal.\n",
        encoding="utf-8",
    )

    report = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p001 = [r for r in report.results if r.rule_id == "P001"]
    assert len(p001) == 2
    msgs = " ".join(r.message for r in p001)
    assert "Beta Bank" in msgs
    assert "LegacyBrand" in msgs

    # Without manifests context, P001 is skipped cleanly.
    report_no_ctx = collect_lint_report(out_dir)
    assert not [r for r in report_no_ctx.results if r.rule_id == "P001"]


def test_p002_agent_tool_count_cap(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_poly_workspace(tmp_path)
    out_dir = tmp_path / "built"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    report = collect_lint_report(
        out_dir, rule_options={"P002": {"max_tools": 3}}
    )
    p002 = [r for r in report.results if r.rule_id == "P002"]
    assert len(p002) == 1
    assert "5 tools (cap 3)" in p002[0].message


def test_p003_unresolved_build_tags_and_dangling_tokens(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_poly_workspace(tmp_path)
    out_dir = tmp_path / "built"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Unresolved @@brand.unknown@@\n"
        "Unclosed @@env.api:users\n"
        "{@startChannel_WEB}stray\n",
        encoding="utf-8",
    )

    report = collect_lint_report(out_dir)
    p003 = [r for r in report.results if r.rule_id == "P003"]
    assert len(p003) == 3
    joined = " ".join(r.message for r in p003)
    assert "@@brand.unknown@@" in joined
    assert "@@env.api:users" in joined
    assert "{@startChannel_WEB}" in joined


def test_p004_pruned_resources_absent_and_system_tools(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_poly_workspace(tmp_path)
    out_dir = tmp_path / "built"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )

    # Re-introduce disabled resources & references to trigger P004.
    (out_dir / "tools" / "disabled_tool").mkdir(parents=True)
    (out_dir / "tools" / "disabled_tool" / "disabled_tool.json").write_text(
        json.dumps({"displayName": "disabled_tool"}), encoding="utf-8"
    )
    agent_path = out_dir / "agents" / "root_agent" / "root_agent.json"
    agent_doc = json.loads(agent_path.read_text("utf-8"))
    agent_doc["tools"].append("disabled_tool")
    agent_doc["childAgents"].append("web_only_agent")
    agent_path.write_text(json.dumps(agent_doc), encoding="utf-8")
    (out_dir / "environment.json").write_text(
        json.dumps({"tools": {"disabled_tool": {"endpoint": "https://x"}}}),
        encoding="utf-8",
    )
    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Call {@TOOL: disabled_tool} and {@AGENT: web_only_agent} and "
        "{@TOOL: end_session}.\n",
        encoding="utf-8",
    )

    assert {"end_session", "customize_response"} == CES_PLATFORM_SYSTEM_TOOLS
    report = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p004 = [r for r in report.results if r.rule_id == "P004"]
    assert len(p004) == 6
    assert not any("end_session" in r.message for r in p004)


def test_p005_pinned_ga_models_flags_aliases_and_deprecated(
    tmp_path: Path,
) -> None:
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={
            "agent": "default",
            "guardrail": "gemini-2.5-flash",
            "data_store": "gemini-3.5-flash-latest",
        },
    )
    out_dir = tmp_path / "built_bad_models"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    report = collect_lint_report(out_dir)
    p005 = [r for r in report.results if r.rule_id == "P005"]
    # app.json + 2 agents + 2 guardrails + 2 data_store subconfigs = 7
    assert len(p005) == 7
    msgs = " ".join(r.message for r in p005)
    assert "alias" in msgs
    assert "deprecated" in msgs


def test_model_pins_reject_blank_string(tmp_path: Path) -> None:
    _core_dir, manifests_dir = _make_poly_workspace(
        tmp_path, models={"agent": "   "}
    )
    with pytest.raises(ManifestError, match="model pin must not be blank"):
        load_manifests(manifests_dir)


def test_governed_lock_push_lifecycle_unlock_import_version_relock(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "locked_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Locked App", "locked": True}),
        encoding="utf-8",
    )

    target_name = "projects/p/locations/us/apps/a1"
    events: list[tuple[str, object]] = []
    imported_locked_values: list[object] = []

    apps_client = MagicMock()
    apps_client.creds = MagicMock()
    mock_live = MagicMock()
    mock_live.locked = True
    apps_client.get_app.return_value = mock_live

    def _update_app(name: str, **kwargs: object) -> MagicMock:
        events.append(("update_app", (name, kwargs)))
        return MagicMock()

    def _import_app(
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> MagicMock:
        events.append(("import_app", app_name))
        with zipfile.ZipFile(io.BytesIO(app_content), "r") as zf:
            app_member = next(
                n for n in zf.namelist() if n.endswith("app.json")
            )
            staged = json.loads(zf.read(app_member))
            imported_locked_values.append(staged.get("locked"))
        resp = MagicMock()
        resp.result.return_value.name = app_name
        return resp

    apps_client.update_app.side_effect = _update_app
    apps_client.import_app.side_effect = _import_app

    mock_versions_cls = MagicMock()
    mock_version_obj = MagicMock()
    mock_version_obj.name = f"{target_name}/versions/v1"

    def _create_version(**kwargs: object) -> MagicMock:
        events.append(("create_version", kwargs))
        return mock_version_obj

    mock_versions_cls.return_value.create_version.side_effect = _create_version

    args = argparse.Namespace(
        overwrite=True,
        create_version=True,
        version_name="v1",
        version_description="release",
    )
    orig_versions = cli_app.Versions
    cli_app.Versions = mock_versions_cls
    try:
        res = cli_app._app_push(
            app_dir=str(app_dir),
            apps_client=apps_client,
            target_app_name=target_name,
            identifier=target_name,
            display_name="Locked App",
            args=args,
        )
    finally:
        cli_app.Versions = orig_versions

    assert res == target_name
    assert imported_locked_values == [False]
    # Source app.json on disk stays untouched (`locked: True`).
    assert (
        json.loads((app_dir / "app.json").read_text("utf-8"))["locked"] is True
    )
    assert [ev[0] for ev in events] == [
        "update_app",
        "import_app",
        "create_version",
        "update_app",
    ]
    assert events[0][1] == (target_name, {"locked": False})
    assert events[-1][1] == (target_name, {"locked": True})


def test_governed_lock_push_restores_lock_on_import_failure(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App"}), encoding="utf-8"
    )

    target_name = "projects/p/locations/us/apps/a2"
    apps_client = MagicMock()
    mock_live = MagicMock()
    mock_live.locked = True
    apps_client.get_app.return_value = mock_live
    apps_client.import_app.side_effect = RuntimeError("import boom")

    with pytest.raises(SystemExit) as exc:
        cli_app._app_push(
            app_dir=str(app_dir),
            apps_client=apps_client,
            target_app_name=target_name,
            identifier=target_name,
            display_name="App",
        )
    assert exc.value.code == 1
    assert apps_client.update_app.call_count == 2
    assert apps_client.update_app.call_args_list[0].kwargs == {"locked": False}
    assert apps_client.update_app.call_args_list[1].kwargs == {"locked": True}


def test_cli_lint_flags_and_no_push_lint_flag() -> None:
    parser = get_parser()
    lint_args = parser.parse_args(
        [
            "lint",
            "--app-dir",
            "dist/brand_1/web",
            "--manifests-dir",
            "manifests",
            "--profile",
            "brand_1",
            "--channel",
            "WEB",
        ]
    )
    assert lint_args.manifests_dir == "manifests"
    assert lint_args.profile == "brand_1"
    assert lint_args.channel == "WEB"

    # `cxas push` must NOT add --lint (#593 collision guard).
    with pytest.raises(SystemExit):
        parser.parse_args(["push", "--app-dir", ".", "--lint"])


def test_clear_staged_app_lock_preserves_yaml12_no_and_unicode(
    tmp_path: Path,
) -> None:
    from cxas_scrapi.utils.yaml_utils import Yaml12SafeLoader  # noqa: PLC0415

    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    (staged_dir / "app.yaml").write_text(
        "displayName: Zürich Nordic App\n"
        "locked: true\n"
        "metadata:\n"
        "  country: NO\n"
        "languageSettings:\n"
        "  defaultLanguageCode: no\n",
        encoding="utf-8",
    )

    cli_app._clear_staged_app_lock(staged_dir)
    raw = (staged_dir / "app.yaml").read_text(encoding="utf-8")
    parsed = yaml.load(raw, Loader=Yaml12SafeLoader)
    assert parsed["locked"] is False
    assert parsed["metadata"]["country"] == "NO"
    assert parsed["languageSettings"]["defaultLanguageCode"] == "no"
    assert "Zürich Nordic App" in raw


def _run_cli(
    args: list[str], *, profiles_flag: str | None = "1"
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    if profiles_flag is None:
        env.pop("CXAS_EXPERIMENTAL_PROFILES", None)
    else:
        env["CXAS_EXPERIMENTAL_PROFILES"] = profiles_flag
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _make_extended_workspace(
    tmp_path: Path,
    *,
    models: dict[str, str] | None = None,
    locked: bool | None = None,
    forbidden_tokens: list[str] | None = None,
    brand_1_display: str = "Alpha Bank",
    brand_2_display: str = "Beta Bank",
) -> tuple[Path, Path]:
    core_dir = tmp_path / "core"
    (core_dir / "agents" / "root_agent").mkdir(parents=True)
    (core_dir / "agents" / "web_only_agent").mkdir(parents=True)
    (core_dir / "tools" / "active_tool" / "python_function").mkdir(parents=True)
    (core_dir / "tools" / "api_tool" / "open_api_tool").mkdir(parents=True)
    (core_dir / "tools" / "disabled_tool").mkdir(parents=True)
    (core_dir / "tools" / "kb_search").mkdir(parents=True)
    (core_dir / "guardrails" / "brand_guard").mkdir(parents=True)
    (core_dir / "guardrails" / "sec_guard").mkdir(parents=True)

    (core_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "@@profile.display_name@@",
                "rootAgent": "root_agent",
                "globalInstruction": "global_instruction.txt",
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "global_instruction.txt").write_text(
        "Welcome to @@profile.display_name@@.\n", encoding="utf-8"
    )
    (core_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "childAgents": ["web_only_agent"],
                "tools": [
                    "active_tool",
                    "api_tool",
                    "disabled_tool",
                    "kb_search",
                    "end_session",
                    "customize_response",
                ],
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Use {@TOOL: active_tool}, {@TOOL: kb_search}, "
        "{@TOOL: end_session}, and {@TOOL: customize_response}.\n"
        "{@startToolEnabled_disabled_tool}\n"
        "Also call {@TOOL: disabled_tool}.\n"
        "{@endToolEnabled_disabled_tool}\n"
        "{@startAgentEnabled_web_only_agent}\n"
        "Or transfer to {@AGENT: web_only_agent}.\n"
        "{@endAgentEnabled_web_only_agent}\n",
        encoding="utf-8",
    )
    (core_dir / "agents" / "web_only_agent" / "web_only_agent.json").write_text(
        json.dumps({"displayName": "web_only_agent"}), encoding="utf-8"
    )
    (core_dir / "agents" / "web_only_agent" / "instruction.txt").write_text(
        "Web helper.\n", encoding="utf-8"
    )
    (core_dir / "tools" / "active_tool" / "active_tool.json").write_text(
        json.dumps({"displayName": "active_tool"}), encoding="utf-8"
    )
    (
        core_dir
        / "tools"
        / "active_tool"
        / "python_function"
        / "python_code.py"
    ).write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Result:\n"
        "    brand: str = '@@profile.display_name@@'\n"
        "    support: str = 'support@example.com'\n",
        encoding="utf-8",
    )
    (core_dir / "tools" / "api_tool" / "api_tool.json").write_text(
        json.dumps({"displayName": "api_tool"}), encoding="utf-8"
    )
    (
        core_dir / "tools" / "api_tool" / "open_api_tool" / "schema.yaml"
    ).write_text(
        "openapi: 3.0.0\ninfo:\n  title: Clean API\npaths: {}\n",
        encoding="utf-8",
    )
    (core_dir / "tools" / "disabled_tool" / "disabled_tool.json").write_text(
        json.dumps({"displayName": "disabled_tool"}), encoding="utf-8"
    )
    (core_dir / "tools" / "kb_search" / "kb_search.json").write_text(
        json.dumps(
            {
                "displayName": "kb_search",
                "dataStoreTool": {
                    "modalityConfigs": [
                        {
                            "modalityType": "TEXT",
                            "rewriterConfig": {"disabled": False},
                            "summarizationConfig": {"disabled": False},
                        },
                        {
                            "modalityType": "AUDIO",
                            "rewriterConfig": {"disabled": True},
                            "summarizationConfig": {"disabled": True},
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "brand_guard" / "brand_guard.json").write_text(
        json.dumps(
            {
                "displayName": "brand_guard",
                "llmPolicy": {"prompt": "Guard @@profile.display_name@@."},
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "sec_guard" / "sec_guard.json").write_text(
        json.dumps(
            {
                "displayName": "sec_guard",
                "llmPromptSecurity": {
                    "customPolicy": {"prompt": "Security check."}
                },
            }
        ),
        encoding="utf-8",
    )

    manifests_dir = tmp_path / "manifests"
    b1 = manifests_dir / "profiles" / "brand_1"
    b1.mkdir(parents=True)
    (b1 / "identity.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "display_name": brand_1_display,
                "forbidden_tokens": (
                    forbidden_tokens
                    if forbidden_tokens is not None
                    else ["LegacyBrand", "foo.bar", "C++", "$100", "a(b)", "  "]
                ),
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (b1 / "channel_policy.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "channels": {
                    "VOICE_TELEPHONY": {
                        "disabled_agents": ["web_only_agent"],
                        "disabled_tools": ["disabled_tool"],
                        "supported_modalities": ["AUDIO"],
                    },
                    "WEB": {"supported_modalities": ["TEXT"]},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    b2 = manifests_dir / "profiles" / "brand_2"
    b2.mkdir(parents=True)
    (b2 / "identity.yaml").write_text(
        yaml.safe_dump(
            {"profile_id": "brand_2", "display_name": brand_2_display},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (b2 / "channel_policy.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_2",
                "channels": {"WEB": {"supported_modalities": ["TEXT"]}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    envs_dir = manifests_dir / "envs"
    envs_dir.mkdir(parents=True)
    env_doc: dict[str, object] = {"environment": "prod"}
    if models is not None:
        env_doc["models"] = models
    if locked is not None:
        env_doc["locked"] = locked
    (envs_dir / "prod.yaml").write_text(
        yaml.safe_dump(env_doc, sort_keys=False), encoding="utf-8"
    )
    return core_dir, manifests_dir


def test_p001_case_insensitive_surfaces_metachars_and_binaries(
    tmp_path: Path,
) -> None:
    """P001 catches leaks across all text surfaces, escapes regex metachars,
    and never crashes on binary or invalid-UTF8 files."""
    core_dir, manifests_dir = _make_extended_workspace(tmp_path)
    out_dir = tmp_path / "built_b1"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )

    # Inject binary files and an invalid UTF-8 text file (must NOT crash).
    (out_dir / "assets").mkdir()
    (out_dir / "assets" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    (out_dir / "tools" / "active_tool" / "bad_utf8.txt").write_bytes(
        b"\xff\xfe\x00\x80invalid"
    )

    # Non-matching lookalikes must NOT trigger regex metachar false positives.
    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text("Mention fooXbar, ab, and $1000 only.\n", encoding="utf-8")
    clean_rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    assert not [r for r in clean_rep.results if r.rule_id == "P001"]

    # Inject case-insensitive leaks across every supported file surface.
    (out_dir / "global_instruction.txt").write_text(
        "Welcome to BETA BANK and foo.bar!\n", encoding="utf-8"
    )
    instr.write_text("Use C++, pay $100, formula a(b) = 1.\n", encoding="utf-8")
    (out_dir / "guardrails" / "brand_guard" / "brand_guard.json").write_text(
        json.dumps({"llmPolicy": {"prompt": "Block legacybrand mentions."}}),
        encoding="utf-8",
    )
    (
        out_dir / "tools" / "api_tool" / "open_api_tool" / "schema.yaml"
    ).write_text(
        "openapi: 3.0.0\ninfo:\n  title: beta bank API\n",
        encoding="utf-8",
    )
    (
        out_dir / "tools" / "active_tool" / "python_function" / "python_code.py"
    ).write_text("MSG = 'LegacyBrand'\n", encoding="utf-8")

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    files = {r.file for r in p001}
    assert "global_instruction.txt" in files
    assert "agents/root_agent/instruction.txt" in files
    assert "guardrails/brand_guard/brand_guard.json" in files
    assert "tools/api_tool/open_api_tool/schema.yaml" in files
    assert "tools/active_tool/python_function/python_code.py" in files
    msgs = " ".join(r.message for r in p001)
    for tok in ("Beta Bank", "LegacyBrand", "foo.bar", "C++", "$100", "a(b)"):
        assert tok in msgs


def test_p001_auto_inference_vs_explicit_profile_override(
    tmp_path: Path,
) -> None:
    """Profile/channel auto-infer from deployments/*.yaml and respect explicit
    overrides without false positives on own substring display_name."""
    core_dir, manifests_dir = _make_extended_workspace(
        tmp_path,
        brand_1_display="Alpha Bank Private",
        brand_2_display="Alpha Bank",
        forbidden_tokens=[],
    )
    out_dir = tmp_path / "built_b1"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    # Sister display_name 'Alpha Bank' is a substring of 'Alpha Bank Private',
    # so brand_1 must NOT false-positive on its own display_name.
    rep_b1 = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    assert not [r for r in rep_b1.results if r.rule_id == "P001"]

    # Overriding --profile brand_2 flags 'Alpha Bank Private' (brand_1's name)
    # because 'Alpha Bank Private' is NOT a substring of 'Alpha Bank'.
    rep_b2 = collect_lint_report(
        out_dir, manifests_dir=manifests_dir, profile="brand_2"
    )
    p001 = [r for r in rep_b2.results if r.rule_id == "P001"]
    assert p001
    assert any("Alpha Bank Private" in r.message for r in p001)


def test_p002_exact_boundary_20_vs_21_and_null_tools(
    tmp_path: Path,
) -> None:
    """P002 passes at exact boundary 20, warns at 21, handles tools: null and
    non-numeric string options cleanly."""
    app_dir = tmp_path / "app"
    (app_dir / "agents" / "agent_20").mkdir(parents=True)
    (app_dir / "agents" / "agent_21").mkdir(parents=True)
    (app_dir / "agents" / "agent_null").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "agent_20"}),
        encoding="utf-8",
    )
    (app_dir / "agents" / "agent_20" / "agent_20.json").write_text(
        json.dumps(
            {
                "displayName": "agent_20",
                "tools": [f"t{i}" for i in range(20)],
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "agent_21" / "agent_21.json").write_text(
        json.dumps(
            {
                "displayName": "agent_21",
                "tools": [f"t{i}" for i in range(21)],
            }
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(app_dir)
    p002 = [r for r in rep.results if r.rule_id == "P002"]
    assert len(p002) == 1
    assert "agent_21" in p002[0].message
    assert "21 tools (cap 20)" in p002[0].message
    assert p002[0].severity.value == "warning"

    # P002 directly handles tools: null without crashing.
    (app_dir / "agents" / "agent_null" / "agent_null.json").write_text(
        json.dumps({"displayName": "agent_null", "tools": None}),
        encoding="utf-8",
    )
    p002_rule = build_registry().get("P002")
    assert p002_rule is not None
    null_ctx = LintContext(
        project_root=app_dir,
        app_dir=app_dir,
        evals_dir=app_dir / "evals",
        app_root=app_dir,
    )
    p002_null = p002_rule.check(app_dir / "app.json", "", null_ctx)
    assert len(p002_null) == 1
    assert "agent_21" in p002_null[0].message
    (app_dir / "agents" / "agent_null" / "agent_null.json").unlink()

    # Non-numeric option falls back to default 20 cleanly.
    rep_bad = collect_lint_report(
        app_dir, rule_options={"P002": {"max_tools": "bad"}}
    )
    p002_bad = [r for r in rep_bad.results if r.rule_id == "P002"]
    assert len(p002_bad) == 1
    assert "cap 20" in p002_bad[0].message

    # cxaslint.yaml options.P002.max_tools is respected.
    (app_dir / "cxaslint.yaml").write_text(
        "options:\n  P002:\n    max_tools: 10\n", encoding="utf-8"
    )
    rep_cfg = collect_lint_report(app_dir)
    p002_cfg = [r for r in rep_cfg.results if r.rule_id == "P002"]
    assert len(p002_cfg) == 2


def test_p003_tags_and_zero_false_positives_on_valid_syntax(
    tmp_path: Path,
) -> None:
    """P003 catches leftover build placeholders & conditionals while ignoring
    valid CES tags, modality tags, emails, and Python decorators."""
    app_dir = tmp_path / "app"
    (app_dir / "agents" / "root_agent").mkdir(parents=True)
    (app_dir / "tools" / "py_tool" / "python_function").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps({"displayName": "root_agent", "tools": ["py_tool"]}),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Call {@TOOL: py_tool} or {@AGENT: root_agent}.\n"
        "{@startModality_Voice}\nSpeak briefly.\n{@endModality_Voice}\n"
        "Contact support@example.com or ops+help@sub.example.org.\n",
        encoding="utf-8",
    )
    (
        app_dir / "tools" / "py_tool" / "python_function" / "python_code.py"
    ).write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    @property\n"
        "    def email(self) -> str:\n"
        "        return 'help@example.com'\n",
        encoding="utf-8",
    )

    clean = collect_lint_report(app_dir)
    assert not [r for r in clean.results if r.rule_id == "P003"]

    # Now inject every unresolved build tag form.
    (app_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "a=@@brand.name@@\n"
        "b=@@env.api:users@@\n"
        "c=@@routing.core@@\n"
        "d={@startChannel_WEB}\n"
        "e={@endBrand_brand_1}\n"
        "f=@@brand.unclosed\n",
        encoding="utf-8",
    )
    dirty = collect_lint_report(app_dir)
    p003 = [r for r in dirty.results if r.rule_id == "P003"]
    assert len(p003) == 6
    joined = " ".join(r.message for r in p003)
    for token in (
        "@@brand.name@@",
        "@@env.api:users@@",
        "@@routing.core@@",
        "{@startChannel_WEB}",
        "{@endBrand_brand_1}",
        "@@brand.unclosed",
    ):
        assert token in joined


def test_p004_channel_scoping_and_system_tools_across_rules(
    tmp_path: Path,
) -> None:
    """P004 scopes disabled resources strictly to the active channel, handles
    {@AGENT:x} with/without space, and never flags CES system tools in P004,
    S002, S004, or A005."""
    core_dir, manifests_dir = _make_extended_workspace(tmp_path)

    # WEB channel keeps web_only_agent and disabled_tool -> ZERO P004/S002/S004.
    out_web = tmp_path / "built_web"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_web)
    rep_web = collect_lint_report(out_web, manifests_dir=manifests_dir)
    for rid in ("P004", "S002", "S004", "A005"):
        assert not [r for r in rep_web.results if r.rule_id == rid], (
            f"Unexpected {rid} on WEB build: "
            f"{[r for r in rep_web.results if r.rule_id == rid]}"
        )

    # VOICE_TELEPHONY build: inject {@AGENT:web_only_agent} (no space) and
    # {@TOOL: disabled_tool} (with space), plus rootAgent disabled check.
    out_voice = tmp_path / "built_voice"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_voice
    )
    instr = out_voice / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Transfer to {@AGENT:web_only_agent}, call {@TOOL: disabled_tool}, "
        "and finish with {@TOOL: end_session} and "
        "{@TOOL: customize_response}.\n",
        encoding="utf-8",
    )
    app_data = json.loads((out_voice / "app.json").read_text("utf-8"))
    app_data["rootAgent"] = "web_only_agent"
    (out_voice / "app.json").write_text(json.dumps(app_data), encoding="utf-8")

    rep_voice = collect_lint_report(out_voice, manifests_dir=manifests_dir)
    p004 = [r for r in rep_voice.results if r.rule_id == "P004"]
    assert len(p004) == 3
    assert any("rootAgent" in r.message for r in p004)
    assert any("web_only_agent" in r.message for r in p004)
    assert any("disabled_tool" in r.message for r in p004)
    for sys_tool in CES_PLATFORM_SYSTEM_TOOLS:
        assert not any(sys_tool in r.message for r in p004)
        assert not any(
            sys_tool in r.message
            for r in rep_voice.results
            if r.rule_id in {"S002", "S004"}
        )


@pytest.mark.parametrize(
    "bad_model",
    [
        "default",
        "latest",
        "auto",
        "gemini-1.5-pro",
        "gemini-2.0-flash",
        "gemini-2.5-flash",
        "GEMINI-2.5-PRO",
        "foo-latest",
        "",
        "   ",
    ],
)
def test_p005_flags_all_aliases_deprecated_and_blank_models(
    tmp_path: Path, bad_model: str
) -> None:
    """P005 flags every disallowed alias, deprecated model, and blank model."""
    app_dir = tmp_path / "app"
    (app_dir / "agents" / "r").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "App",
                "rootAgent": "r",
                "modelSettings": {"model": bad_model},
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "r" / "r.json").write_text(
        json.dumps({"displayName": "r", "modelSettings": None}),
        encoding="utf-8",
    )
    rep = collect_lint_report(app_dir)
    p005 = [r for r in rep.results if r.rule_id == "P005"]
    assert len(p005) == 1
    assert p005[0].file == "app.json"


def test_p005_valid_ga_models_and_null_model_settings_pass(
    tmp_path: Path,
) -> None:
    """Valid gemini-3.5-flash / gemini-3.5-flash-lite and modelSettings: null
    pass P005 cleanly across app, agents, guardrails, and dataStoreTool."""
    core_dir, manifests_dir = _make_extended_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
        locked=True,
    )
    # Set modelSettings: null in core to verify builder replaces it cleanly.
    app_path = core_dir / "app.json"
    app_doc = json.loads(app_path.read_text("utf-8"))
    app_doc["modelSettings"] = None
    app_path.write_text(json.dumps(app_doc), encoding="utf-8")

    agent_path = core_dir / "agents" / "root_agent" / "root_agent.json"
    agent_doc = json.loads(agent_path.read_text("utf-8"))
    agent_doc["modelSettings"] = {
        "temperature": 0.2,
        "model": "gemini-2.0-flash",
    }
    agent_path.write_text(json.dumps(agent_doc), encoding="utf-8")

    out_dir = tmp_path / "built_ga"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    built_app = json.loads((out_dir / "app.json").read_text("utf-8"))
    assert built_app["modelSettings"] == {"model": "gemini-3.5-flash"}
    assert built_app["locked"] is True

    built_agent = json.loads(
        (out_dir / "agents" / "root_agent" / "root_agent.json").read_text(
            "utf-8"
        )
    )
    assert built_agent["modelSettings"] == {
        "temperature": 0.2,
        "model": "gemini-3.5-flash",
    }

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    assert not [r for r in rep.results if r.rule_id == "P005"]


def test_model_pins_validation_rejects_bad_types_and_extra_keys() -> None:
    """ModelPins rejects blank strings, non-strings, and unknown slot keys."""
    for bad in (
        {"agent": ""},
        {"guardrail": "   "},
        {"data_store": "\t\n"},
        {"agent": 123},
        {"agent": True},
        {"unknown_slot": "gemini-3.5-flash"},
    ):
        with pytest.raises((ValueError, ManifestError)):
            ModelPins.model_validate(bad)


def test_push_unlocked_target_with_locked_bundle_preserves_source(
    tmp_path: Path,
) -> None:
    """Unlocked live target + bundle locked:true does NOT pre-unlock, strips
    locked:true only in staged ZIP (source untouched), versions, then locks."""
    app_dir = tmp_path / "locked_bundle"
    app_dir.mkdir()
    src_app_json = app_dir / "app.json"
    src_app_json.write_text(
        json.dumps({"displayName": "Prod App", "locked": True}),
        encoding="utf-8",
    )

    target_name = "projects/p/locations/us/apps/unlocked1"
    apps_client = MagicMock()
    apps_client.creds = MagicMock()
    live = MagicMock()
    live.locked = False
    apps_client.get_app.return_value = live

    imported_locked: list[object] = []

    def _import_app(
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> MagicMock:
        with zipfile.ZipFile(io.BytesIO(app_content), "r") as zf:
            member = next(n for n in zf.namelist() if n.endswith("app.json"))
            imported_locked.append(json.loads(zf.read(member)).get("locked"))
        resp = MagicMock()
        resp.result.return_value.name = app_name
        return resp

    apps_client.import_app.side_effect = _import_app

    res = cli_app._app_push(
        app_dir=str(app_dir),
        apps_client=apps_client,
        target_app_name=target_name,
        identifier=target_name,
        display_name="Prod App",
    )

    assert res == target_name
    assert imported_locked == [False]
    # Caller's source app.json MUST remain untouched.
    assert json.loads(src_app_json.read_text("utf-8"))["locked"] is True
    # Only one update_app call: post-import lock (no pre-unlock).
    assert apps_client.update_app.call_count == 1
    assert apps_client.update_app.call_args.kwargs == {"locked": True}


def test_push_failure_recovery_when_relock_also_raises(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """If import_app fails AND finally re-lock also raises, original import
    failure is still reported and exit code 1 is preserved."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "locked": True}), encoding="utf-8"
    )

    target_name = "projects/p/locations/us/apps/locked_fail"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = True
    apps_client.get_app.return_value = live
    apps_client.import_app.side_effect = RuntimeError("original import error")

    def _update_app(name: str, **kwargs: object) -> MagicMock:
        if kwargs.get("locked") is True:
            raise RuntimeError("relock rpc error")
        return MagicMock()

    apps_client.update_app.side_effect = _update_app

    with pytest.raises(SystemExit) as exc:
        cli_app._app_push(
            app_dir=str(app_dir),
            apps_client=apps_client,
            target_app_name=target_name,
            identifier=target_name,
            display_name="App",
        )

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "original import error" in captured.out
    assert "relock rpc error" in captured.err
    assert apps_client.update_app.call_count == 2
    assert apps_client.update_app.call_args_list[0].kwargs == {"locked": False}
    assert apps_client.update_app.call_args_list[1].kwargs == {"locked": True}


def test_push_omitted_lock_preserves_existing_live_lock(
    tmp_path: Path,
) -> None:
    """When live target is locked and bundle omits 'locked', push unlocks for
    import and preserves the lock afterwards."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App"}), encoding="utf-8"
    )

    target_name = "projects/p/locations/us/apps/locked_omit"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = True
    apps_client.get_app.return_value = live
    resp = MagicMock()
    resp.result.return_value.name = target_name
    apps_client.import_app.return_value = resp

    cli_app._app_push(
        app_dir=str(app_dir),
        apps_client=apps_client,
        target_app_name=target_name,
        identifier=target_name,
        display_name="App",
    )
    assert apps_client.update_app.call_count == 2
    assert apps_client.update_app.call_args_list[0].kwargs == {"locked": False}
    assert apps_client.update_app.call_args_list[1].kwargs == {"locked": True}


def test_push_help_excludes_lint_flag_and_downstream_cli_modules() -> None:
    """Confirm `cxas push` excludes `--lint` (no #593 collision) and downstream
    CLI modules are absent."""
    parser = get_parser()
    push_help = _run_cli(["push", "--help"])
    assert push_help.returncode == 0
    assert "--lint" not in push_help.stdout
    with pytest.raises(SystemExit):
        parser.parse_args(["push", "--app-dir", ".", "--lint"])

    assert not (_REPO_ROOT / "src/cxas_scrapi/build/python_bundler.py").exists()
    assert not (_REPO_ROOT / "src/cxas_scrapi/cli/drift.py").exists()
    assert not (_REPO_ROOT / "src/cxas_scrapi/cli/backport.py").exists()


def test_cli_e2e_build_lint_and_list_rules(tmp_path: Path) -> None:
    """Real CLI subprocess E2E: cxas build -> cxas lint clean (0), violations
    (1), and cxas lint --list-rules reports >= 109 rules including P001-P005."""
    list_proc = _run_cli(["lint", "--list-rules"])
    assert list_proc.returncode == 0, list_proc.stderr
    rule_lines = [
        ln
        for ln in list_proc.stdout.splitlines()
        if re.match(r"^\s+[A-Z]\d{3}\s+", ln)
    ]
    assert len(rule_lines) >= 109  # noqa: PLR2004
    for pid in ("P001", "P002", "P003", "P004", "P005"):
        assert pid in list_proc.stdout

    core_dir, manifests_dir = _make_extended_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
        locked=True,
    )
    out_dir = tmp_path / "dist_b1_voice"
    build_proc = _run_cli(
        [
            "build",
            "--core-dir",
            str(core_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--profile",
            "brand_1",
            "--channel",
            "VOICE_TELEPHONY",
            "--env",
            "prod",
            "--out",
            str(out_dir),
        ]
    )
    assert build_proc.returncode == 0, build_proc.stderr + build_proc.stdout

    # Clean lint exits 0.
    lint_ok = _run_cli(
        [
            "lint",
            "--app-dir",
            str(out_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--rule",
            "P001,P002,P003,P004,P005",
        ]
    )
    assert lint_ok.returncode == 0, lint_ok.stdout + lint_ok.stderr

    # Inject P001 leak + P003 tag + P005 deprecated model -> exits 1.
    (out_dir / "global_instruction.txt").write_text(
        "Welcome to Beta Bank @@brand.missing@@.\n", encoding="utf-8"
    )
    app_doc = json.loads((out_dir / "app.json").read_text("utf-8"))
    app_doc["modelSettings"]["model"] = "gemini-2.5-flash"
    (out_dir / "app.json").write_text(json.dumps(app_doc), encoding="utf-8")

    lint_fail = _run_cli(
        [
            "lint",
            "--app-dir",
            str(out_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--rule",
            "P001,P002,P003,P004,P005",
        ]
    )
    assert lint_fail.returncode == 1
    assert "P001" in lint_fail.stdout
    assert "P003" in lint_fail.stdout
    assert "P005" in lint_fail.stdout


def test_explicit_invalid_manifests_profile_channel_fail_loudly(
    tmp_path: Path,
) -> None:
    """Explicit --manifests-dir (missing or malformed), unknown --profile, or
    unknown --channel must fail loudly instead of silently skipping P001/P004
    and exiting 0."""
    core_dir, manifests_dir = _make_extended_workspace(tmp_path)
    out_dir = tmp_path / "built_b1"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )
    # Plant a sister-brand leak so any silent skip is a real compliance bypass.
    (out_dir / "global_instruction.txt").write_text(
        "Leaked Beta Bank text.\n", encoding="utf-8"
    )

    # 1. Missing --manifests-dir must NOT exit 0.
    missing_proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(out_dir),
            "--manifests-dir",
            str(tmp_path / "does_not_exist"),
            "--rule",
            "P001,P004",
        ]
    )
    assert missing_proc.returncode != 0, (
        "Explicit missing --manifests-dir silently passed with exit 0:\n"
        f"{missing_proc.stdout}"
    )

    # 2. Unknown --profile must NOT exit 0.
    unknown_brand_proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(out_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--profile",
            "nonexistent_brand",
            "--rule",
            "P001,P004",
        ]
    )
    assert unknown_brand_proc.returncode != 0, (
        "Explicit unknown --profile silently passed with exit 0:\n"
        f"{unknown_brand_proc.stdout}"
    )

    # 3. Unknown --channel must NOT exit 0.
    unknown_chan_proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(out_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--profile",
            "brand_1",
            "--channel",
            "NONEXISTENT_CHANNEL",
            "--rule",
            "P004",
        ]
    )
    assert unknown_chan_proc.returncode != 0, (
        "Explicit unknown --channel silently passed with exit 0:\n"
        f"{unknown_chan_proc.stdout}"
    )


def test_p002_invalid_bool_inf_nonpositive_max_tools_handled_safely(
    tmp_path: Path,
) -> None:
    """P002 must not crash with OverflowError on float('inf') and must reject
    bool / non-positive (<= 0) max_tools values (falling back to default 20)."""
    app_dir = tmp_path / "app"
    (app_dir / "agents" / "small_agent").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "small_agent"}),
        encoding="utf-8",
    )
    (app_dir / "agents" / "small_agent" / "small_agent.json").write_text(
        json.dumps({"displayName": "small_agent", "tools": ["t1", "t2"]}),
        encoding="utf-8",
    )

    for bad_cap in (float("inf"), float("-inf"), True, False, 0, -1):
        rep = collect_lint_report(
            app_dir, rule_options={"P002": {"max_tools": bad_cap}}
        )
        p002 = [r for r in rep.results if r.rule_id == "P002"]
        assert not p002, (
            f"Invalid max_tools={bad_cap!r} should fall back to default 20 "
            f"(no warning for 2-tool agent), got: {p002}"
        )


def test_yaml_configs_enforced_by_p002_and_p005(
    tmp_path: Path,
) -> None:
    """YAML-format CES apps (app.yaml, agents/*/*.yaml, guardrails/*/*.yaml,
    tools/*/*.yaml) must be checked by P002 and P005."""
    app_dir = tmp_path / "yaml_app"
    (app_dir / "agents" / "root_agent").mkdir(parents=True)
    (app_dir / "guardrails" / "g1").mkdir(parents=True)
    (app_dir / "tools" / "kb").mkdir(parents=True)

    (app_dir / "app.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "YamlApp",
                "rootAgent": "root_agent",
                "locked": True,
                "modelSettings": {"model": "gemini-1.5-pro"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "root_agent.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "root_agent",
                "tools": [f"t{i}" for i in range(21)],
                "modelSettings": {"model": "default"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "guardrails" / "g1" / "g1.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "g1",
                "llmPolicy": {"modelSettings": {"model": "gemini-2.5-flash"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "tools" / "kb" / "kb.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "kb",
                "dataStoreTool": {
                    "modalityConfigs": [
                        {
                            "modalityType": "TEXT",
                            "rewriterConfig": {
                                "modelSettings": {"model": "foo-latest"}
                            },
                        }
                    ]
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(app_dir)
    p002 = [r for r in rep.results if r.rule_id == "P002"]
    p005 = [r for r in rep.results if r.rule_id == "P005"]
    assert len(p002) == 1, f"P002 ignored root_agent.yaml: {p002}"
    assert len(p005) == 4, f"P005 ignored YAML model slots (expected 4): {p005}"


def test_governed_push_explicit_locked_false_unlocks_live_app(
    tmp_path: Path,
) -> None:
    """When live target is locked and the bundle explicitly declares
    locked: false, a successful push must leave the app unlocked."""
    app_dir = tmp_path / "unlock_bundle"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Unlocked App", "locked": False}),
        encoding="utf-8",
    )

    target_name = "projects/p/locations/us/apps/locked_target"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = True
    apps_client.get_app.return_value = live
    resp = MagicMock()
    resp.result.return_value.name = target_name
    apps_client.import_app.return_value = resp

    cli_app._app_push(
        app_dir=str(app_dir),
        apps_client=apps_client,
        target_app_name=target_name,
        identifier=target_name,
        display_name="Unlocked App",
    )

    lock_calls = [c.kwargs for c in apps_client.update_app.call_args_list]
    assert lock_calls == [{"locked": False}], (
        f"Explicit locked=false bundle re-locked live app: {lock_calls}"
    )


def test_malformed_metadata_and_nonlist_fields_do_not_crash(
    tmp_path: Path,
) -> None:
    """Non-string deployments/*.yaml fields and non-list
    tools/childAgents/modalityConfigs fields must not crash P001/P004/P005."""
    app_dir = tmp_path / "app"
    man_dir = tmp_path / "manifests"
    (app_dir / "deployments").mkdir(parents=True)
    (app_dir / "agents" / "r").mkdir(parents=True)
    (app_dir / "tools" / "kb").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "r"}), encoding="utf-8"
    )
    (app_dir / "deployments" / "web.yaml").write_text(
        "profileId: [brand_1]\nchannel: [WEB]\n", encoding="utf-8"
    )
    (app_dir / "agents" / "r" / "r.json").write_text(
        json.dumps({"displayName": ["r"], "tools": 123, "childAgents": 456}),
        encoding="utf-8",
    )
    (app_dir / "tools" / "kb" / "kb.json").write_text(
        json.dumps(
            {
                "displayName": "kb",
                "dataStoreTool": {"modalityConfigs": 789},
            }
        ),
        encoding="utf-8",
    )
    (man_dir / "profiles" / "brand_1").mkdir(parents=True)
    (man_dir / "profiles" / "brand_1" / "identity.yaml").write_text(
        "profile_id: brand_1\ndisplay_name: Alpha\n", encoding="utf-8"
    )
    (man_dir / "profiles" / "brand_1" / "channel_policy.yaml").write_text(
        "profile_id: brand_1\nchannels:\n  WEB:\n    disabled_tools: [x]\n",
        encoding="utf-8",
    )

    reg = build_registry()
    for rid, brand, chan in (
        ("P001", None, None),
        ("P004", "brand_1", "WEB"),
        ("P005", "brand_1", "WEB"),
    ):
        rule_obj = reg.get(rid)
        assert rule_obj is not None
        ctx = LintContext(
            project_root=app_dir,
            app_dir=app_dir,
            evals_dir=app_dir / "evals",
            app_root=app_dir,
            manifests_dir=man_dir,
            profile_id=brand,
            channel=chan,
        )
        # Must return cleanly without raising TypeError.
        rule_obj.check(app_dir / "app.json", "", ctx)


def test_p004_catches_case_insensitive_and_space_instruction_refs(
    tmp_path: Path,
) -> None:
    """P004 must catch lowercase ({@tool: x}, {@agent: y}) and space-delimited
    ({@TOOL x}) instruction references just like S002."""
    core_dir, manifests_dir = _make_extended_workspace(tmp_path)
    out_dir = tmp_path / "built_voice"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )
    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Try {@tool: disabled_tool}, {@TOOL disabled_tool}, "
        "and {@agent: web_only_agent}.\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert len(p004) == 3, (
        f"P004 missed case-insensitive/space-delimited instruction refs: {p004}"
    )


def test_yaml_app_lock_staging_and_p004_yaml_enforcement(
    tmp_path: Path,
) -> None:
    """Pushing app.yaml with locked: true stages locked: false without mutating
    source app.yaml, and P004 checks YAML app/agent/tool configs."""
    app_dir = tmp_path / "yaml_locked"
    (app_dir / "agents" / "root_agent").mkdir(parents=True)
    (app_dir / "tools" / "disabled_tool").mkdir(parents=True)
    src_yaml = app_dir / "app.yaml"
    src_yaml.write_text(
        yaml.safe_dump(
            {
                "displayName": "YamlLocked",
                "rootAgent": "web_only_agent",
                "locked": True,
                "enableFeature": True,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "root_agent.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "root_agent",
                "tools": ["disabled_tool"],
                "childAgents": ["web_only_agent"],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "tools" / "disabled_tool" / "disabled_tool.yaml").write_text(
        yaml.safe_dump({"displayName": "disabled_tool"}, sort_keys=False),
        encoding="utf-8",
    )

    # 1. Verify P004 enforces YAML app/agent/tool configs.
    _core, manifests_dir = _make_extended_workspace(tmp_path / "m")
    rep = collect_lint_report(
        app_dir,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert len(p004) == 4

    # 2. Verify cxas push stages locked=false in app.yaml and preserves source.
    target_name = "projects/p/locations/us/apps/yaml1"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = False
    apps_client.get_app.return_value = live
    staged_payloads: list[dict[str, object]] = []

    def _import_app(
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> MagicMock:
        with zipfile.ZipFile(io.BytesIO(app_content), "r") as zf:
            member = next(n for n in zf.namelist() if n.endswith("app.yaml"))
            staged_payloads.append(yaml.safe_load(zf.read(member)))
        resp = MagicMock()
        resp.result.return_value.name = app_name
        return resp

    apps_client.import_app.side_effect = _import_app
    cli_app._app_push(
        app_dir=str(app_dir),
        apps_client=apps_client,
        target_app_name=target_name,
        identifier=target_name,
        display_name="YamlLocked",
    )
    assert len(staged_payloads) == 1
    assert staged_payloads[0]["locked"] is False
    assert staged_payloads[0]["enableFeature"] is True
    assert yaml.safe_load(src_yaml.read_text("utf-8"))["locked"] is True
    assert apps_client.update_app.call_count == 1
    assert apps_client.update_app.call_args.kwargs == {"locked": True}


def test_explicit_locked_false_failure_still_restores_lock(
    tmp_path: Path,
) -> None:
    """If import fails while pushing a locked: false bundle to an
    already-locked live app, finally MUST restore locked=True."""
    app_dir = tmp_path / "unlock_fail"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "locked": False}), encoding="utf-8"
    )
    target_name = "projects/p/locations/us/apps/locked_restore"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = True
    apps_client.get_app.return_value = live
    apps_client.import_app.side_effect = RuntimeError("network drop")

    with pytest.raises(SystemExit) as exc:
        cli_app._app_push(
            app_dir=str(app_dir),
            apps_client=apps_client,
            target_app_name=target_name,
            identifier=target_name,
            display_name="App",
        )
    assert exc.value.code == 1
    assert [c.kwargs for c in apps_client.update_app.call_args_list] == [
        {"locked": False},
        {"locked": True},
    ]


def test_plain_app_no_flags_clean_and_broken_manifests_fails(
    tmp_path: Path,
) -> None:
    """Plain non-polymorphic apps without flags produce zero P001/P004
    findings; explicit broken --manifests-dir or --profile without manifests
    fails loudly."""
    plain_dir = tmp_path / "plain"
    (plain_dir / "agents" / "r").mkdir(parents=True)
    (plain_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain", "rootAgent": "r"}),
        encoding="utf-8",
    )
    (plain_dir / "agents" / "r" / "r.json").write_text(
        json.dumps({"displayName": "r", "tools": ["end_session"]}),
        encoding="utf-8",
    )
    plain_proc = _run_cli(
        ["lint", "--app-dir", str(plain_dir), "--rule", "P001,P004"]
    )
    assert plain_proc.returncode == 0, plain_proc.stdout + plain_proc.stderr

    # Explicit --profile without manifests fails loudly.
    brand_only = _run_cli(
        [
            "lint",
            "--app-dir",
            str(plain_dir),
            "--profile",
            "brand_1",
            "--rule",
            "P001",
        ]
    )
    assert brand_only.returncode == 1

    # Explicit broken --manifests-dir fails loudly in text mode.
    broken_man = tmp_path / "broken_manifests"
    (broken_man / "brands" / "brand_1").mkdir(parents=True)
    (broken_man / "brands" / "brand_1" / "identity.yaml").write_text(
        ":::invalid_yaml:::\n  [\n", encoding="utf-8"
    )
    broken_proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(plain_dir),
            "--manifests-dir",
            str(broken_man),
            "--rule",
            "P001",
        ]
    )
    assert broken_proc.returncode == 1
    assert "Failed to load manifests" in broken_proc.stderr


def test_lint_json_invalid_manifests_emits_setup_json(
    tmp_path: Path,
) -> None:
    """cxas lint --json with an invalid/missing --manifests-dir emits
    structured SETUP JSON without crashing on local 'json' shadowing."""
    plain_dir = tmp_path / "plain"
    (plain_dir / "agents" / "r").mkdir(parents=True)
    (plain_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain", "rootAgent": "r"}),
        encoding="utf-8",
    )
    (plain_dir / "agents" / "r" / "r.json").write_text(
        json.dumps({"displayName": "r", "tools": ["end_session"]}),
        encoding="utf-8",
    )

    proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(plain_dir),
            "--manifests-dir",
            str(tmp_path / "missing_manifests"),
            "--json",
            "--rule",
            "P001",
        ]
    )
    assert proc.returncode == 1
    assert "UnboundLocalError" not in proc.stderr, (
        f"app_lint crashed with UnboundLocalError:\n{proc.stderr}"
    )
    payload = json.loads(proc.stdout)
    assert payload[0]["rule_id"] == "SETUP"


def test_model_pins_strips_whitespace() -> None:
    """ModelPins strips leading/trailing whitespace."""
    pins = ModelPins.model_validate(
        {
            "agent": "  gemini-3.5-flash  ",
            "guardrail": "\tgemini-3.5-flash-lite\n",
            "data_store": " gemini-3.5-flash-lite ",
        }
    )
    assert pins.agent == "gemini-3.5-flash"
    assert pins.guardrail == "gemini-3.5-flash-lite"
    assert pins.data_store == "gemini-3.5-flash-lite"


def test_post_import_lock_failure_not_duplicated_in_finally(
    tmp_path: Path,
) -> None:
    """If post-import update_app(locked=True) raises, finally must not
    redundantly call update_app(locked=True) a second time."""
    app_dir = tmp_path / "lock_fail"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "locked": True}), encoding="utf-8"
    )
    target_name = "projects/p/locations/us/apps/lock_err"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = False
    apps_client.get_app.return_value = live
    resp = MagicMock()
    resp.result.return_value.name = target_name
    apps_client.import_app.return_value = resp
    apps_client.update_app.side_effect = RuntimeError("lock rpc denied")

    with pytest.raises(SystemExit) as exc:
        cli_app._app_push(
            app_dir=str(app_dir),
            apps_client=apps_client,
            target_app_name=target_name,
            identifier=target_name,
            display_name="App",
        )
    assert exc.value.code == 1
    assert apps_client.update_app.call_count == 1


def test_build_order_core_env_app_pins_lock_preserves_model_settings(
    tmp_path: Path,
) -> None:
    """Build applies core -> env.app -> models pins -> locked -> V001, letting
    env.app set sibling modelSettings fields while models.agent pins model."""
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={"agent": "gemini-3.5-flash"},
        locked=True,
    )
    app_path = core_dir / "app.json"
    core_app = json.loads(app_path.read_text("utf-8"))
    core_app["description"] = "from core"
    core_app["modelSettings"] = {
        "model": "gemini-2.0-flash",
        "temperature": 0.9,
    }
    app_path.write_text(json.dumps(core_app), encoding="utf-8")

    env_path = manifests_dir / "envs" / "prod.yaml"
    env_doc = yaml.safe_load(env_path.read_text("utf-8"))
    env_doc["app"] = {
        "description": "from env",
        "modelSettings": {"temperature": 0.2},
    }
    env_path.write_text(yaml.safe_dump(env_doc, sort_keys=False), "utf-8")

    out_dir = tmp_path / "built_order"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    built_app = json.loads((out_dir / "app.json").read_text("utf-8"))
    assert built_app["description"] == "from env"
    assert built_app["modelSettings"] == {
        "model": "gemini-3.5-flash",
        "temperature": 0.2,
    }
    assert built_app["locked"] is True

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    assert not [r for r in rep.results if r.rule_id in {"V001", "P005"}]


@pytest.mark.parametrize(
    ("app_overlay", "expected_match"),
    [
        (
            {"@@env.ms_key@@": {"model": "gemini-3.5-pro"}},
            r"Conflicting key 'app\.modelSettings\.model'",
        ),
        (
            {"modelSettings": {"@@env.m_key@@": "gemini-3.5-pro"}},
            r"Conflicting key 'app\.modelSettings\.model'",
        ),
        (
            {"@@env.ms_snake@@": None},
            r"Conflicting key 'app\.model_settings: null'",
        ),
        (
            {"@@env.lock_key@@": True},
            r"Forbidden key 'app\.locked'",
        ),
    ],
)
def test_build_post_render_app_layers_rejects_smuggled_model_and_locked(
    tmp_path: Path,
    app_overlay: dict[str, object],
    expected_match: str,
) -> None:
    """Post-render validation in _apply_app_layers blocks rendered
    modelSettings.model / modelSettings: null / locked keys."""
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path, models={"agent": "gemini-3.5-flash"}
    )
    env_path = manifests_dir / "envs" / "prod.yaml"
    env_doc = yaml.safe_load(env_path.read_text("utf-8"))
    env_doc["templates"] = {
        "ms_key": "modelSettings",
        "ms_snake": "model_settings",
        "m_key": "model",
        "lock_key": "locked",
    }
    env_doc["app"] = app_overlay
    env_path.write_text(yaml.safe_dump(env_doc, sort_keys=False), "utf-8")

    with pytest.raises(BuildError, match=expected_match):
        build_app(
            core_dir,
            manifests_dir,
            "brand_1",
            "WEB",
            "prod",
            tmp_path / "out_smuggled",
        )


def test_snake_case_yaml_model_pins_preserve_key_style_and_flat_configs(
    tmp_path: Path,
) -> None:
    """_apply_model_pins updates snake_case model_settings in place (no
    duplicate modelSettings key) and covers snake_case guardrails/tools and
    flat YAML resource configs."""
    core_dir = tmp_path / "core"
    (core_dir / "agents" / "root_agent").mkdir(parents=True)
    (core_dir / "guardrails" / "g1").mkdir(parents=True)
    (core_dir / "tools").mkdir(parents=True)

    (core_dir / "app.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "@@profile.display_name@@",
                "rootAgent": "root_agent",
                "modelSettings": {"temperature": 0.3},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (core_dir / "agents" / "root_agent" / "root_agent.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "root_agent",
                "model_settings": {
                    "model": "gemini-2.0-flash",
                    "temperature": 0.4,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (core_dir / "agents" / "flat_agent.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "flat_agent",
                "model_settings": {"model": "default"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "g1" / "g1.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "g1",
                "llm_policy": {
                    "prompt": "Guard.",
                    "model_settings": {"temperature": 0.1},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "g2.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "g2",
                "llm_prompt_security": {
                    "custom_policy": {
                        "prompt": "Sec.",
                        "model_settings": None,
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (core_dir / "tools" / "kb.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "kb",
                "data_store_tool": {
                    "modality_configs": [
                        {
                            "modality_type": "TEXT",
                            "rewriter_config": {
                                "disabled": False,
                                "model_settings": {"temperature": 0.1},
                            },
                            "summarization_config": {"disabled": False},
                        }
                    ]
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    _, manifests_dir = _make_poly_workspace(
        tmp_path / "m",
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
        locked=True,
    )
    out_dir = tmp_path / "built_snake"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    root_doc = yaml.safe_load(
        (out_dir / "agents" / "root_agent" / "root_agent.yaml").read_text(
            "utf-8"
        )
    )
    assert "modelSettings" not in root_doc
    assert root_doc["model_settings"] == {
        "model": "gemini-3.5-flash",
        "temperature": 0.4,
    }

    flat_agent = yaml.safe_load(
        (out_dir / "agents" / "flat_agent.yaml").read_text("utf-8")
    )
    assert "modelSettings" not in flat_agent
    assert flat_agent["model_settings"] == {"model": "gemini-3.5-flash"}

    g1_doc = yaml.safe_load(
        (out_dir / "guardrails" / "g1" / "g1.yaml").read_text("utf-8")
    )
    assert "modelSettings" not in g1_doc["llm_policy"]
    assert g1_doc["llm_policy"]["model_settings"] == {
        "temperature": 0.1,
        "model": "gemini-3.5-flash-lite",
    }

    g2_doc = yaml.safe_load(
        (out_dir / "guardrails" / "g2.yaml").read_text("utf-8")
    )
    custom = g2_doc["llm_prompt_security"]["custom_policy"]
    assert "modelSettings" not in custom
    assert custom["model_settings"] == {"model": "gemini-3.5-flash-lite"}

    kb_doc = yaml.safe_load((out_dir / "tools" / "kb.yaml").read_text("utf-8"))
    mod = kb_doc["data_store_tool"]["modality_configs"][0]
    assert "modelSettings" not in mod["rewriter_config"]
    assert mod["rewriter_config"]["model_settings"] == {
        "temperature": 0.1,
        "model": "gemini-3.5-flash-lite",
    }
    assert mod["summarization_config"]["modelSettings"] == {
        "model": "gemini-3.5-flash-lite"
    }

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    assert not [r for r in rep.results if r.rule_id == "P005"]


def test_p004_and_p005_inspect_snake_case_yaml_and_flat_configs(
    tmp_path: Path,
) -> None:
    """P004 and P005 enforce snake_case YAML keys and flat resource configs."""
    app_dir = tmp_path / "snake_app"
    (app_dir / "agents" / "root_agent").mkdir(parents=True)
    (app_dir / "guardrails").mkdir(parents=True)
    (app_dir / "tools").mkdir(parents=True)

    (app_dir / "app.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "SnakeApp",
                "root_agent": "web_only_agent",
                "model_settings": {"model": "gemini-2.5-flash"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "root_agent.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "root_agent",
                "child_agents": [{"display_name": "web_only_agent"}],
                "tools": [{"display_name": "disabled_tool"}],
                "model_settings": {"model": "default"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "web_only_agent.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "web_only_agent",
                "model_settings": {"model": "latest"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "tools" / "disabled_tool.yaml").write_text(
        yaml.safe_dump({"display_name": "disabled_tool"}, sort_keys=False),
        encoding="utf-8",
    )
    (app_dir / "tools" / "kb.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "kb",
                "data_store_tool": {
                    "modality_configs": [
                        {
                            "modality_type": "TEXT",
                            "rewriter_config": {
                                "model_settings": {"model": "gemini-2.0-flash"}
                            },
                            "summarization_config": {
                                "model_settings": {"model": "auto"}
                            },
                        }
                    ]
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "guardrails" / "g1.yaml").write_text(
        yaml.safe_dump(
            {
                "display_name": "g1",
                "llm_policy": {
                    "model_settings": {"model": "gemini-1.5-pro"},
                },
                "llm_prompt_security": {
                    "custom_policy": {
                        "model_settings": {"model": "foo-latest"},
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (app_dir / "environment.json").write_text(
        json.dumps(
            {
                "agents": {"web_only_agent": {"x": 1}},
                "tools": {"disabled_tool": {"url": "https://example.com"}},
            }
        ),
        encoding="utf-8",
    )

    _, manifests_dir = _make_poly_workspace(tmp_path / "m")
    rep = collect_lint_report(
        app_dir,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    p005 = [r for r in rep.results if r.rule_id == "P005"]
    # P004: flat web_only_agent.yaml, flat disabled_tool.yaml, app root_agent,
    # env agents, env tools, root_agent tools ref, root_agent child_agents ref = 7
    assert len(p004) == 7
    # P005: app.yaml, root_agent.yaml, web_only_agent.yaml, g1 llm_policy,
    # g1 custom_policy, kb rewriter, kb summarizer = 7
    assert len(p005) == 7


@pytest.mark.parametrize(
    ("rel_path", "mutator"),
    [
        (
            "app.json",
            lambda d: d.__setitem__("modelSettings", "bad-string"),
        ),
        (
            "agents/root_agent/root_agent.json",
            lambda d: d.__setitem__("modelSettings", [1, 2]),
        ),
        (
            "guardrails/brand_guard/brand_guard.json",
            lambda d: d["llmPolicy"].__setitem__("modelSettings", 99),
        ),
        (
            "tools/kb_search/kb_search.json",
            lambda d: d["dataStoreTool"]["modalityConfigs"][0][
                "rewriterConfig"
            ].__setitem__("modelSettings", "bad"),
        ),
    ],
)
def test_build_rejects_non_mapping_model_settings_instead_of_overwriting(
    tmp_path: Path,
    rel_path: str,
    mutator: object,
) -> None:
    """Model pinning must raise BuildError on non-mapping modelSettings instead
    of silently overwriting malformed config values before V001 validation."""
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
    )
    target = core_dir / rel_path
    data = json.loads(target.read_text(encoding="utf-8"))
    mutator(data)  # type: ignore[operator]
    target.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(BuildError, match=r"modelSettings|model_settings"):
        build_app(
            core_dir,
            manifests_dir,
            "brand_1",
            "WEB",
            "prod",
            tmp_path / "built_bad_ms",
        )


def test_p004_catches_transfer_rules_resource_paths_and_tool_containers(
    tmp_path: Path,
) -> None:
    """P004 detects pruned agents/tools in transferRules, resource-path forms,
    dict-form tools, tool container names, environment.json, and instructions."""
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
    )
    out_dir = tmp_path / "built_voice"
    build_app(
        core_dir,
        manifests_dir,
        "brand_1",
        "VOICE_TELEPHONY",
        "prod",
        out_dir,
    )

    app_cfg = out_dir / "app.json"
    app_data = json.loads(app_cfg.read_text(encoding="utf-8"))
    app_data["rootAgent"] = (
        "projects/p/locations/us/apps/a/agents/web_only_agent"
    )
    app_cfg.write_text(json.dumps(app_data), encoding="utf-8")

    root_cfg = out_dir / "agents" / "root_agent" / "root_agent.json"
    root_data = json.loads(root_cfg.read_text(encoding="utf-8"))
    root_data["childAgents"] = ["agents/web_only_agent"]
    root_data["transferRules"] = [{"childAgent": "web_only_agent"}]
    root_data["transfer_rules"] = [{"child_agent": "agents/web_only_agent"}]
    root_data["tools"] = [
        "tools/disabled_tool",
        {"name": "disabled_tool"},
    ]
    root_cfg.write_text(json.dumps(root_data), encoding="utf-8")

    (out_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Use {@TOOL: tools/disabled_tool} or {@AGENT: agents/web_only_agent}.\n",
        encoding="utf-8",
    )

    alias_tool = out_dir / "tools" / "alias_dir"
    alias_tool.mkdir(parents=True)
    (alias_tool / "alias_dir.json").write_text(
        json.dumps(
            {
                "name": "projects/p/locations/us/apps/a/tools/disabled_tool",
                "pythonFunction": {"name": "disabled_tool"},
            }
        ),
        encoding="utf-8",
    )

    (out_dir / "environment.json").write_text(
        json.dumps(
            {
                "tools": {
                    "tools/disabled_tool": {"url": "https://example.com"}
                },
                "agents": [{"name": "web_only_agent"}],
            }
        ),
        encoding="utf-8",
    )

    p004_rule = build_registry().get("P004")
    assert p004_rule is not None
    ctx = LintContext(
        project_root=out_dir,
        app_dir=out_dir,
        evals_dir=out_dir / "evals",
        app_root=out_dir,
        manifests_dir=manifests_dir,
    )
    results = p004_rule.check(out_dir / "app.json", "", ctx)
    pairs = [(r.file, r.message) for r in results]
    assert any(f == "app.json" and "web_only_agent" in m for f, m in pairs), (
        pairs
    )
    assert any(
        "root_agent.json" in f and "web_only_agent" in m for f, m in pairs
    ), pairs
    assert any(
        "root_agent.json" in f and "disabled_tool" in m for f, m in pairs
    ), pairs
    assert any("alias_dir" in f and "disabled_tool" in m for f, m in pairs), (
        pairs
    )
    assert any(
        f == "environment.json" and "disabled_tool" in m for f, m in pairs
    ), pairs
    assert any(
        f == "environment.json" and "web_only_agent" in m for f, m in pairs
    ), pairs
    assert any(
        "instruction.txt" in f and "disabled_tool" in m for f, m in pairs
    ), pairs
    assert any(
        "instruction.txt" in f and "web_only_agent" in m for f, m in pairs
    ), pairs
    # 1 rootAgent + 1 childAgents + 2 transferRules/transfer_rules + 2 tools
    # + 1 alias_dir tool + 2 environment.json + 2 instruction refs = 11
    assert len(results) >= 11, pairs


def test_governed_push_packages_before_unlocking_live_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local packaging failures must fail fast without unlocking a live
    locked CES app."""
    app_dir = tmp_path / "locked_bundle"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "locked": True}), encoding="utf-8"
    )
    target_name = "projects/p/locations/us/apps/locked_prod"
    apps_client = MagicMock()
    live = MagicMock()
    live.locked = True
    apps_client.get_app.return_value = live

    def _boom(*_args: object, **_kwargs: object) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(cli_app.shutil, "make_archive", _boom)

    with pytest.raises(SystemExit) as exc:
        cli_app._app_push(
            app_dir=str(app_dir),
            apps_client=apps_client,
            target_app_name=target_name,
            identifier=target_name,
            display_name="App",
        )
    assert exc.value.code == 1
    assert apps_client.update_app.call_count == 0


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--profile", ""],
        ["--channel", ""],
    ],
)
def test_lint_rejects_empty_profile_and_channel_flags(
    tmp_path: Path, extra_args: list[str]
) -> None:
    """Explicit empty --profile '' or --channel '' must fail loudly instead of
    silently falling back to deployments/*.yaml."""
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
    )
    out_dir = tmp_path / "built_web"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(out_dir),
            "--manifests-dir",
            str(manifests_dir),
            *extra_args,
            "--rule",
            "P001,P004",
            "--json",
        ]
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_guardrail_config_iteration_skips_hidden_dotfiles(
    tmp_path: Path,
) -> None:
    """Hidden dotfiles inside guardrail directories are ignored by model
    pinning and P005."""
    core_dir, manifests_dir = _make_poly_workspace(
        tmp_path,
        models={
            "agent": "gemini-3.5-flash",
            "guardrail": "gemini-3.5-flash-lite",
            "data_store": "gemini-3.5-flash-lite",
        },
    )
    out_dir = tmp_path / "built_gr"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    hidden_dir = out_dir / "guardrails" / "custom"
    hidden_dir.mkdir(parents=True)
    (hidden_dir / ".backup.json").write_text(
        json.dumps(
            {"llmPolicy": {"modelSettings": {"model": "gemini-2.0-flash"}}}
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p005 = [r for r in rep.results if r.rule_id == "P005"]
    assert p005 == [], p005


def test_governed_push_import_warnings_restores_lock_only_when_previously_locked(
    tmp_path: Path,
) -> None:
    """When ImportAppResponse contains warnings (exit 1), a previously locked
    target is re-locked while a previously unlocked target stays unlocked."""
    app_dir = tmp_path / "locked_bundle"
    (app_dir / "agents" / "root").mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root", "locked": True}),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root" / "root.json").write_text(
        json.dumps({"displayName": "root"}), encoding="utf-8"
    )
    target_name = "projects/p/locations/us/apps/warn_app"

    for initially_locked, expected_updates in (
        (True, [{"locked": False}, {"locked": True}]),
        (False, []),
    ):
        apps_client = MagicMock()
        live = MagicMock()
        live.locked = initially_locked
        apps_client.get_app.return_value = live
        resp = MagicMock()
        resp.result.return_value.name = target_name
        resp.result.return_value.warnings = ["Resource rejected"]
        apps_client.import_app.return_value = resp

        with pytest.raises(SystemExit) as exc:
            cli_app._app_push(
                app_dir=str(app_dir),
                apps_client=apps_client,
                target_app_name=target_name,
                identifier=target_name,
                display_name="App",
            )
        assert exc.value.code == 1
        assert [
            c.kwargs for c in apps_client.update_app.call_args_list
        ] == expected_updates


def test_governed_push_supports_app_yaml_without_mutating_source(
    tmp_path: Path,
) -> None:
    """Governed lock push clears locked in staged app.yaml, locks after import,
    and leaves the local app.yaml untouched."""
    app_dir = tmp_path / "yaml_bundle"
    (app_dir / "agents" / "root").mkdir(parents=True)
    src_yml = app_dir / "app.yaml"
    src_yml.write_text(
        "displayName: Yml App\nrootAgent: root\nlocked: true\n",
        encoding="utf-8",
    )
    (app_dir / "agents" / "root" / "root.json").write_text(
        json.dumps({"displayName": "root"}), encoding="utf-8"
    )
    target_name = "projects/p/locations/us/apps/yml_app"

    staged_locked: list[object] = []

    def _capture_import(
        app_name: str, app_content: bytes, conflict_strategy: str | None = None
    ) -> MagicMock:
        with zipfile.ZipFile(io.BytesIO(app_content)) as zf:
            doc = yaml.safe_load(zf.read("agent/app.yaml").decode("utf-8"))
            staged_locked.append(doc.get("locked"))
        lro = MagicMock()
        lro.result.return_value.name = app_name
        lro.result.return_value.warnings = []
        return lro

    apps_client = MagicMock()
    live = MagicMock()
    live.locked = False
    apps_client.get_app.return_value = live
    apps_client.import_app.side_effect = _capture_import

    result = cli_app._app_push(
        app_dir=str(app_dir),
        apps_client=apps_client,
        target_app_name=target_name,
        identifier=target_name,
        display_name="Yml App",
    )
    assert result == target_name
    assert staged_locked == [False]
    assert yaml.safe_load(src_yml.read_text(encoding="utf-8"))["locked"] is True
    assert [c.kwargs for c in apps_client.update_app.call_args_list] == [
        {"locked": True}
    ]


def _make_ga_app_with_profile_violations(tmp_path: Path) -> Path:
    """Create a plain GA app that would trigger P002, P003, and P005 if
    experimental profiles were enabled, plus cxaslint.yaml forcing P005 on."""
    app_dir = tmp_path / "ga_app"
    (app_dir / "agents" / "root_agent").mkdir(parents=True)
    tool_names = [f"tool_{i}" for i in range(25)]
    for tname in tool_names:
        tdir = app_dir / "tools" / tname
        tdir.mkdir(parents=True)
        (tdir / f"{tname}.json").write_text(
            json.dumps({"displayName": tname}), encoding="utf-8"
        )
    (app_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Plain GA App",
                "rootAgent": "root_agent",
                "modelSettings": {"model": "gemini-2.5-flash"},
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "tools": tool_names,
                "modelSettings": {"model": "gemini-2.5-flash"},
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Plain GA text containing @@foo@@ and {@startChannel_WEB}.\n",
        encoding="utf-8",
    )
    return app_dir


@pytest.mark.parametrize("flag_value", [None, "", "0", "false"])
def test_profiles_flag_off_hides_cli_flags_and_polymorphic_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag_value: str | None,
) -> None:
    """When CXAS_EXPERIMENTAL_PROFILES is unset or falsy, CLI lint flags and
    P001-P005 rules remain hidden and inactive across CLI and Python APIs."""
    if flag_value is None:
        monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    else:
        monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", flag_value)

    help_proc = _run_cli(["lint", "--help"], profiles_flag=flag_value)
    assert help_proc.returncode == 0
    for hidden_flag in ("--manifests-dir", "--profile", "--channel"):
        assert hidden_flag not in help_proc.stdout

    reject_proc = _run_cli(
        ["lint", "--app-dir", str(tmp_path), "--manifests-dir", str(tmp_path)],
        profiles_flag=flag_value,
    )
    assert reject_proc.returncode == 2  # noqa: PLR2004

    list_proc = _run_cli(["lint", "--list-rules"], profiles_flag=flag_value)
    assert list_proc.returncode == 0
    for pid in ("P001", "P002", "P003", "P004", "P005"):
        assert pid not in list_proc.stdout

    app_dir = _make_ga_app_with_profile_violations(tmp_path)
    (app_dir / "cxaslint.yaml").write_text(
        "rules:\n  P002: error\n  P003: error\n  P005: error\n",
        encoding="utf-8",
    )

    # Full CLI lint and explicit --rule P005 must produce zero P001-P005 hits.
    full_proc = _run_cli(
        ["lint", "--app-dir", str(app_dir), "--json"],
        profiles_flag=flag_value,
    )
    full_items = json.loads(full_proc.stdout)
    assert not [r for r in full_items if r["rule_id"].startswith("P")]

    explicit_proc = _run_cli(
        ["lint", "--app-dir", str(app_dir), "--rule", "P005", "--json"],
        profiles_flag=flag_value,
    )
    assert explicit_proc.returncode == 0
    assert json.loads(explicit_proc.stdout) == []

    # Programmatic registry, run_rules, collect_lint_report, and app_lint.
    registry = build_registry()
    for pid in ("P001", "P002", "P003", "P004", "P005"):
        assert registry.get(pid) is None

    config = LintConfig.load(app_dir)
    discovery = Discovery(app_dir, app_dir / "evals")
    ctx = build_context(app_dir, config, discovery)
    rep = LintReport()
    run_rules(registry, config, ctx, discovery, rep, specific_rules={"P005"})
    assert rep.results == []

    collected = collect_lint_report(app_dir, manifests_dir=tmp_path / "missing")
    assert not [r for r in collected.results if r.rule_id.startswith("P")]

    # app_lint ignores injected profile args when flag is OFF.
    fake_args = argparse.Namespace(
        app_dir=str(app_dir),
        manifests_dir=str(tmp_path / "missing_manifests"),
        profile="nonexistent",
        channel="WEB",
        rule="P005",
        json_output=True,
    )
    with pytest.raises(SystemExit) as exc:
        cli_app.app_lint(fake_args)
    assert exc.value.code == 0


@pytest.mark.parametrize("flag_value", ["1", "true", "yes"])
def test_profiles_flag_on_enables_cli_flags_and_polymorphic_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag_value: str,
) -> None:
    """When CXAS_EXPERIMENTAL_PROFILES is truthy, CLI lint flags and
    P001-P005 rules are exposed and enforce violations."""
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", flag_value)

    help_proc = _run_cli(["lint", "--help"], profiles_flag=flag_value)
    assert help_proc.returncode == 0
    for visible_flag in ("--manifests-dir", "--profile", "--channel"):
        assert visible_flag in help_proc.stdout

    list_proc = _run_cli(["lint", "--list-rules"], profiles_flag=flag_value)
    assert list_proc.returncode == 0
    for pid in ("P001", "P002", "P003", "P004", "P005"):
        assert pid in list_proc.stdout

    app_dir = _make_ga_app_with_profile_violations(tmp_path)
    lint_proc = _run_cli(
        [
            "lint",
            "--app-dir",
            str(app_dir),
            "--rule",
            "P002,P003,P005",
            "--json",
        ],
        profiles_flag=flag_value,
    )
    assert lint_proc.returncode == 1
    found_ids = {item["rule_id"] for item in json.loads(lint_proc.stdout)}
    assert found_ids == {"P002", "P003", "P005"}
