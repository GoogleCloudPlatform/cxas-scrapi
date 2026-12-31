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

"""Tests for profile lint rules (P001-P006) and their CLI lint flags."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from cxas_scrapi.build.builder import build_app
from cxas_scrapi.build.output_fs import BUILD_MARKER_FILE
from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME
from cxas_scrapi.utils.lint_rules.profile_context import (
    resolve_profile_context_checked,
)
from cxas_scrapi.utils.linter import (
    CES_PLATFORM_SYSTEM_TOOLS,
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    build_context,
    build_registry,
    run_rules,
)


def collect_lint_report(
    app_dir: Path,
    *,
    manifests_dir: Path | None = None,
    profile: str | None = None,
    channel: str | None = None,
    rule_options: dict[str, dict] | None = None,
) -> LintReport:
    """Runs every registered lint rule on ``app_dir`` and returns the report."""
    project_root = Path(app_dir).resolve()
    config = LintConfig.load(project_root)
    if rule_options:
        config.options = {**config.options, **rule_options}
    discovery = Discovery(
        project_root / config.app_dir, project_root / config.evals_dir
    )
    context = build_context(project_root, config, discovery)
    context.manifests_dir = (
        Path(manifests_dir).resolve() if manifests_dir else None
    )
    context.profile_id = profile
    context.channel = channel
    report = LintReport()
    run_rules(build_registry(), config, context, discovery, report)
    return report


_REPO_ROOT = Path(__file__).resolve().parents[3]

# Model slot names used by the fixture ``models`` mapping.
_SLOT_AGENT = "agent"
_SLOT_GUARDRAIL = "guardrail"
_SLOT_DATA_STORE = "data_store"
_GA_MODELS = {
    _SLOT_AGENT: "gemini-3.5-flash",
    _SLOT_GUARDRAIL: "gemini-3.5-flash-lite",
    _SLOT_DATA_STORE: "gemini-3.5-flash-lite",
}
_PROFILE_RULE_IDS = ("P001", "P002", "P003", "P004", "P005", "P006")


@pytest.fixture(autouse=True)
def _enable_experimental_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable experimental profiles for profile lint tests by default.

    Feature-flag gating tests explicitly clear or override
    ``CXAS_EXPERIMENTAL_PROFILES`` via ``monkeypatch``.
    """
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")


def _model_settings(models: dict[str, str] | None, slot: str) -> dict:
    """Return a ``modelSettings`` fragment for ``slot`` (empty if unpinned)."""
    if models is None or slot not in models:
        return {}
    return {"modelSettings": {"model": models[slot]}}


def _set_forbidden_tokens(manifests_dir: Path, tokens: list[str]) -> None:
    """Set P001 ``lint.forbidden_tokens`` on brand_1's identity.yaml."""
    identity = manifests_dir / "profiles" / "brand_1" / "identity.yaml"
    doc = yaml.safe_load(identity.read_text("utf-8"))
    doc["lint"] = {"forbidden_tokens": tokens}
    identity.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _write_manifests(
    manifests_dir: Path,
    *,
    brand_1_display: str,
    brand_2_display: str,
) -> None:
    b1 = manifests_dir / "profiles" / "brand_1"
    b1.mkdir(parents=True)
    (b1 / "identity.yaml").write_text(
        yaml.safe_dump(
            {"profile_id": "brand_1", "display_name": brand_1_display},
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

    envs_dir = manifests_dir.parent / "envs" / "prod"
    envs_dir.mkdir(parents=True, exist_ok=True)
    (envs_dir / "config.yaml").write_text(
        yaml.safe_dump({"description": "prod"}, sort_keys=False),
        encoding="utf-8",
    )


def _write_shared_core_configs(
    core_dir: Path, models: dict[str, str] | None
) -> None:
    """Write app/global instruction, web_only_agent, kb_search, guardrails."""
    (core_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "@@profile.display_name@@",
                "rootAgent": "root_agent",
                "globalInstruction": "global_instruction.txt",
                **_model_settings(models, _SLOT_AGENT),
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "global_instruction.txt").write_text(
        "Welcome to @@profile.display_name@@.\n", encoding="utf-8"
    )
    (core_dir / "agents" / "web_only_agent" / "web_only_agent.json").write_text(
        json.dumps(
            {
                "displayName": "web_only_agent",
                **_model_settings(models, _SLOT_AGENT),
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "agents" / "web_only_agent" / "instruction.txt").write_text(
        "Web helper.\n", encoding="utf-8"
    )
    (core_dir / "tools" / "disabled_tool" / "disabled_tool.json").write_text(
        json.dumps({"displayName": "disabled_tool"}), encoding="utf-8"
    )
    ds_ms = _model_settings(models, _SLOT_DATA_STORE)
    (core_dir / "tools" / "kb_search" / "kb_search.json").write_text(
        json.dumps(
            {
                "displayName": "kb_search",
                "dataStoreTool": {
                    "modalityConfigs": [
                        {
                            "modalityType": "TEXT",
                            "rewriterConfig": {"disabled": False, **ds_ms},
                            "summarizationConfig": {
                                "disabled": False,
                                **ds_ms,
                            },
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
    gr_ms = _model_settings(models, _SLOT_GUARDRAIL)
    (core_dir / "guardrails" / "brand_guard" / "brand_guard.json").write_text(
        json.dumps(
            {
                "displayName": "brand_guard",
                "llmPolicy": {
                    "prompt": "Guard @@profile.display_name@@.",
                    **gr_ms,
                },
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "guardrails" / "sec_guard" / "sec_guard.json").write_text(
        json.dumps(
            {
                "displayName": "sec_guard",
                "llmPromptSecurity": {
                    "customPolicy": {"prompt": "Security check.", **gr_ms}
                },
            }
        ),
        encoding="utf-8",
    )


def _make_profile_workspace(
    tmp_path: Path,
    *,
    models: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    core_dir = tmp_path / "core"
    (core_dir / "agents" / "root_agent").mkdir(parents=True)
    (core_dir / "agents" / "web_only_agent").mkdir(parents=True)
    (core_dir / "tools" / "active_tool").mkdir(parents=True)
    (core_dir / "tools" / "disabled_tool").mkdir(parents=True)
    (core_dir / "tools" / "kb_search").mkdir(parents=True)
    (core_dir / "guardrails" / "brand_guard").mkdir(parents=True)
    (core_dir / "guardrails" / "sec_guard").mkdir(parents=True)

    _write_shared_core_configs(core_dir, models)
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
                **_model_settings(models, _SLOT_AGENT),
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
    (core_dir / "tools" / "active_tool" / "active_tool.json").write_text(
        json.dumps({"displayName": "active_tool"}), encoding="utf-8"
    )

    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    return core_dir, manifests_dir


def test_p001_brand_token_leak_sister_and_forbidden(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
    _set_forbidden_tokens(manifests_dir, ["LegacyBrand", "SisterSecret"])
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
    manifests_dir.rename(tmp_path / "unrelated_name")
    report_no_ctx = collect_lint_report(out_dir)
    assert not [r for r in report_no_ctx.results if r.rule_id == "P001"]


def test_p001_p004_find_project_manifests_above_built_bundle(
    tmp_path: Path,
) -> None:
    """`cxas build --out dist/` then `cxas lint --app-dir dist/<p>/<ch>` must
    run P001/P004 without --manifests-dir (the bundle names its profile)."""
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
    out_dir = tmp_path / "dist" / "brand_1" / "voice_telephony"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )
    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        instr.read_text("utf-8") + "Transfer to Beta Bank.\n",
        encoding="utf-8",
    )
    agent_cfg = out_dir / "agents" / "root_agent" / "root_agent.json"
    agent = json.loads(agent_cfg.read_text("utf-8"))
    agent["tools"].append("disabled_tool")
    agent_cfg.write_text(json.dumps(agent), encoding="utf-8")

    report = collect_lint_report(out_dir)
    p001 = [r for r in report.results if r.rule_id == "P001"]
    p004 = [r for r in report.results if r.rule_id == "P004"]
    assert any("Beta Bank" in r.message for r in p001)
    assert any("disabled_tool" in r.message for r in p004)


def test_p002_agent_tool_count_cap(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
    out_dir = tmp_path / "built"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    report = collect_lint_report(
        out_dir, rule_options={"P002": {"max_tools": 3}}
    )
    p002 = [r for r in report.results if r.rule_id == "P002"]
    assert len(p002) == 1
    assert "5 tools (cap 3)" in p002[0].message


def test_p003_unresolved_build_tags_and_dangling_tokens(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
    out_dir = tmp_path / "built"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Unresolved @@profile.unknown@@\n"
        "Unclosed @@env.api:users\n"
        "{@startChannel_WEB}stray\n",
        encoding="utf-8",
    )

    report = collect_lint_report(out_dir)
    p003 = [r for r in report.results if r.rule_id == "P003"]
    assert len(p003) == 3
    joined = " ".join(r.message for r in p003)
    assert "@@profile.unknown@@" in joined
    assert "@@env.api:users" in joined
    assert "{@startChannel_WEB}" in joined


def test_p004_pruned_resources_absent_and_system_tools(tmp_path: Path) -> None:
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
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
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path,
        models={
            _SLOT_AGENT: "default",
            _SLOT_GUARDRAIL: "gemini-2.0-flash",
            _SLOT_DATA_STORE: "gemini-3.5-flash-latest",
        },
    )
    out_dir = tmp_path / "built_bad_models"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    report = collect_lint_report(out_dir)
    p005 = [r for r in report.results if r.rule_id == "P005"]
    # app.json + 2 agents + 2 guardrails + 2 enabled TEXT data_store
    # subconfigs (rewriter + summarizer) = 7; the AUDIO subconfigs are
    # `disabled: true` and carry no model.
    assert len(p005) == 7
    msgs = " ".join(r.message for r in p005)
    assert "alias" in msgs
    assert "deprecated" in msgs


def test_cli_lint_flags() -> None:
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

    # `cxas push --lint` from #588 remains available alongside profile lint flags.
    push_args = parser.parse_args(["push", "--app-dir", ".", "--lint"])
    assert push_args.lint is True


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

    _write_shared_core_configs(core_dir, models)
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
                **_model_settings(models, _SLOT_AGENT),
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
        "    brand: str = 'core'\n"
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

    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display=brand_1_display,
        brand_2_display=brand_2_display,
    )
    return core_dir, manifests_dir


def test_p001_case_insensitive_surfaces_metachars_and_binaries(
    tmp_path: Path,
) -> None:
    """P001 catches leaks across all text surfaces, escapes regex metachars,
    and never crashes on binary or invalid-UTF8 files."""
    core_dir, manifests_dir = _make_extended_workspace(tmp_path)
    _set_forbidden_tokens(
        manifests_dir, ["LegacyBrand", "foo.bar", "C++", "$100", "a(b)", "  "]
    )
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
    (app_dir / BUILD_MARKER_FILE).write_text("", encoding="utf-8")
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
        "a=@@profile.name@@\n"
        "b=@@env.api:users@@\n"
        "c=@@routing.core@@\n"
        "d={@startChannel_WEB}\n"
        "e={@endProfile_brand_1}\n"
        "f=@@profile.unclosed\n",
        encoding="utf-8",
    )
    dirty = collect_lint_report(app_dir)
    p003 = [r for r in dirty.results if r.rule_id == "P003"]
    assert len(p003) == 6
    joined = " ".join(r.message for r in p003)
    for token in (
        "@@profile.name@@",
        "@@env.api:users@@",
        "@@routing.core@@",
        "{@startChannel_WEB}",
        "{@endProfile_brand_1}",
        "@@profile.unclosed",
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
        "GEMINI-2.0-FLASH",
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
    """Valid gemini-3.5-flash / gemini-3.5-flash-lite, extra modelSettings
    keys, and modelSettings: null pass P005 cleanly across app, agents,
    guardrails, and dataStoreTool after a real build."""
    core_dir, manifests_dir = _make_extended_workspace(
        tmp_path, models=_GA_MODELS
    )
    agent_path = core_dir / "agents" / "root_agent" / "root_agent.json"
    agent_doc = json.loads(agent_path.read_text("utf-8"))
    agent_doc["modelSettings"] = {
        "temperature": 0.2,
        "model": "gemini-3.5-flash",
    }
    agent_path.write_text(json.dumps(agent_doc), encoding="utf-8")
    web_path = core_dir / "agents" / "web_only_agent" / "web_only_agent.json"
    web_doc = json.loads(web_path.read_text("utf-8"))
    web_doc["modelSettings"] = None
    web_path.write_text(json.dumps(web_doc), encoding="utf-8")

    out_dir = tmp_path / "built_ga"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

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


def test_cli_e2e_build_lint_and_list_rules(tmp_path: Path) -> None:
    """Real CLI subprocess E2E: cxas build -> cxas lint clean (0), violations
    (1), and cxas lint --list-rules includes P001-P006."""
    list_proc = _run_cli(["lint", "--list-rules"])
    assert list_proc.returncode == 0, list_proc.stderr
    for pid in _PROFILE_RULE_IDS:
        assert pid in list_proc.stdout

    core_dir, manifests_dir = _make_extended_workspace(
        tmp_path, models=_GA_MODELS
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
    lint_args = [
        "lint",
        "--app-dir",
        str(out_dir),
        "--manifests-dir",
        str(manifests_dir),
        "--rule",
        ",".join(_PROFILE_RULE_IDS),
    ]
    lint_ok = _run_cli(lint_args)
    assert lint_ok.returncode == 0, lint_ok.stdout + lint_ok.stderr

    # Inject P001 leak + P003 tag + P005 deprecated model -> exits 1.
    (out_dir / "global_instruction.txt").write_text(
        "Welcome to Beta Bank @@profile.missing@@.\n", encoding="utf-8"
    )
    app_doc = json.loads((out_dir / "app.json").read_text("utf-8"))
    app_doc["modelSettings"]["model"] = "gemini-2.0-flash"
    (out_dir / "app.json").write_text(json.dumps(app_doc), encoding="utf-8")

    lint_fail = _run_cli(lint_args)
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
                "llmPolicy": {"modelSettings": {"model": "gemini-2.0-flash"}},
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
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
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
    """Hidden dotfiles inside guardrail directories are ignored by P005."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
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


def _make_ga_app_with_profile_violations(tmp_path: Path) -> Path:
    """Create a plain GA app that would trigger P002, P003, and P005 if
    experimental profiles were enabled, plus cxaslint.yaml forcing P005 on."""
    app_dir = tmp_path / "ga_app"
    (app_dir / "agents" / "root_agent").mkdir(parents=True)
    (app_dir / BUILD_MARKER_FILE).write_text("", encoding="utf-8")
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
                "modelSettings": {"model": "gemini-2.0-flash"},
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "tools": tool_names,
                "modelSettings": {"model": "gemini-2.0-flash"},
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
def test_profiles_flag_off_hides_cli_flags_and_profile_rules(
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
    for pid in _PROFILE_RULE_IDS:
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
    for pid in _PROFILE_RULE_IDS:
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
def test_profiles_flag_on_enables_cli_flags_and_profile_rules(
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
    for pid in _PROFILE_RULE_IDS:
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


def _write_agent_manifest(
    app_dir: Path, name: str, data: dict, *, flat_yaml: bool = False
) -> None:
    agents_dir = app_dir / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    if flat_yaml:
        (agents_dir / f"{name}.yaml").write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        return
    agent_dir = agents_dir / name
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def test_p006_reachable_tree_camel_snake_display_and_resource_paths(
    tmp_path: Path,
) -> None:
    """P006 passes when all agents are reachable via childAgents/transferRules
    using displayName, snake_case keys, or full resource paths."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Reachable App",
                "rootAgent": "projects/p/locations/l/apps/a/agents/root_id",
            }
        ),
        encoding="utf-8",
    )
    _write_agent_manifest(
        app_dir,
        "root_agent",
        {
            "name": "projects/p/locations/l/apps/a/agents/root_id",
            "displayName": "Root Agent",
            "childAgents": ["Billing Helper"],
            "transferRules": [{"childAgent": "agents/support_agent"}],
        },
    )
    _write_agent_manifest(
        app_dir,
        "billing_agent",
        {
            "displayName": "Billing Helper",
            "child_agents": ["projects/p/locations/l/apps/a/agents/leaf_id"],
        },
    )
    _write_agent_manifest(
        app_dir,
        "support_agent",
        {
            "displayName": "Support",
            "transfer_rules": [{"child_agent": "escalation_agent"}],
        },
    )
    _write_agent_manifest(
        app_dir,
        "leaf_agent",
        {
            "name": "projects/p/locations/l/apps/a/agents/leaf_id",
            "displayName": "Leaf",
        },
    )
    _write_agent_manifest(
        app_dir,
        "escalation_agent",
        {"displayName": "Escalation"},
        flat_yaml=True,
    )

    rep = collect_lint_report(app_dir)
    p006 = [r for r in rep.results if r.rule_id == "P006"]
    assert p006 == []


def test_p006_pruning_orphans_grandchild_after_build(tmp_path: Path) -> None:
    """Pruning an intermediate agent (mid) leaves grandchild (leaf) orphaned
    and flagged as a P006 warning."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    _write_agent_manifest(
        core_dir,
        "mid",
        {
            "displayName": "mid",
            "childAgents": ["leaf"],
            **_model_settings(_GA_MODELS, _SLOT_AGENT),
        },
    )
    _write_agent_manifest(
        core_dir,
        "leaf",
        {
            "displayName": "leaf",
            **_model_settings(_GA_MODELS, _SLOT_AGENT),
        },
    )
    root_cfg = core_dir / "agents" / "root_agent" / "root_agent.json"
    root_data = json.loads(root_cfg.read_text("utf-8"))
    root_data["childAgents"].append("mid")
    root_cfg.write_text(json.dumps(root_data), encoding="utf-8")

    policy_path = manifests_dir / "profiles" / "brand_1" / "channel_policy.yaml"
    policy = yaml.safe_load(policy_path.read_text("utf-8"))
    policy["channels"]["VOICE_TELEPHONY"]["disabled_agents"].append("mid")
    policy_path.write_text(
        yaml.safe_dump(policy, sort_keys=False), encoding="utf-8"
    )

    out_dir = tmp_path / "built_pruned"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p006 = [r for r in rep.results if r.rule_id == "P006"]
    assert len(p006) == 1
    assert p006[0].severity.value == "warning"
    assert "leaf" in p006[0].message
    assert p006[0].file == "agents/leaf/leaf.json"


def test_p006_flags_flat_yaml_and_nested_json_orphans(tmp_path: Path) -> None:
    """Both flat YAML and nested JSON unreachable agent manifests are flagged."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    _write_agent_manifest(app_dir, "root_agent", {"displayName": "root_agent"})
    _write_agent_manifest(
        app_dir, "orphan_flat", {"displayName": "orphan_flat"}, flat_yaml=True
    )
    _write_agent_manifest(
        app_dir, "orphan_nested", {"displayName": "orphan_nested"}
    )

    rep = collect_lint_report(app_dir)
    p006 = [r for r in rep.results if r.rule_id == "P006"]
    assert len(p006) == 2
    assert {r.file for r in p006} == {
        "agents/orphan_flat.yaml",
        "agents/orphan_nested/orphan_nested.json",
    }
    assert all(r.severity.value == "warning" for r in p006)


def test_p006_handles_cycles_and_still_flags_orphan(tmp_path: Path) -> None:
    """Cyclic childAgents (root -> a -> b -> a) terminate and flag orphan."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    _write_agent_manifest(
        app_dir, "root", {"displayName": "root", "childAgents": ["a"]}
    )
    _write_agent_manifest(
        app_dir, "a", {"displayName": "a", "childAgents": ["b"]}
    )
    _write_agent_manifest(
        app_dir, "b", {"displayName": "b", "childAgents": ["a"]}
    )
    _write_agent_manifest(app_dir, "orphan", {"displayName": "orphan"})

    rep = collect_lint_report(app_dir)
    p006 = [r for r in rep.results if r.rule_id == "P006"]
    assert len(p006) == 1
    assert "orphan" in p006[0].message


@pytest.mark.parametrize(
    "app_payload",
    [
        {"displayName": "Missing Root"},
        {"displayName": "Blank Root", "rootAgent": "   "},
        {"displayName": "Dangling Root", "rootAgent": "does_not_exist"},
    ],
)
def test_p006_missing_or_dangling_root_agent_returns_no_findings(
    tmp_path: Path, app_payload: dict
) -> None:
    """Missing, blank, or dangling rootAgent yields 0 P006 findings (C004's job)."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(json.dumps(app_payload), encoding="utf-8")
    _write_agent_manifest(app_dir, "orphan", {"displayName": "orphan"})

    rep = collect_lint_report(app_dir)
    p006 = [r for r in rep.results if r.rule_id == "P006"]
    assert p006 == []


def test_p001_and_p004_resolve_from_env_distributions_without_manifests_dir(
    tmp_path: Path,
) -> None:
    """P001/P004 fall back to envs/<env>/config.yaml distributions when no manifests/ dir exists."""
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
    brands_dir = tmp_path / "brands"
    (manifests_dir / "profiles").rename(brands_dir)
    manifests_dir.rmdir()

    env_cfg = tmp_path / "envs" / "prod" / "config.yaml"
    env_cfg.write_text(
        yaml.safe_dump(
            {
                "distributions": {
                    "brand_1": {
                        "app_id": "app-brand-1",
                        "manifests": [
                            "brands/brand_1/identity.yaml",
                            "brands/brand_1/channel_policy.yaml",
                        ],
                        "deployments": {
                            "voice": {
                                "deployment_id": "dep-voice",
                                "channel": "VOICE_TELEPHONY",
                                "modality": "AUDIO",
                            }
                        },
                    },
                    "brand_2": {
                        "app_id": "app-brand-2",
                        "manifests": [
                            "brands/brand_2/identity.yaml",
                            "brands/brand_2/channel_policy.yaml",
                        ],
                        "deployments": {
                            "web": {
                                "deployment_id": "dep-web",
                                "channel": "WEB",
                                "modality": "TEXT",
                            }
                        },
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "dist" / "prod" / "brand_1" / "voice"
    build_app(
        core_dir,
        brands_dir,
        "brand_1",
        "VOICE_TELEPHONY",
        "prod",
        out_dir,
        project_root=tmp_path,
    )

    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Welcome to Beta Bank. Call {@TOOL: disabled_tool}.\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(out_dir)
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert any("Beta Bank" in r.message for r in p001)
    assert any("disabled_tool" in r.message for r in p004)


def test_p005_validates_models_injected_from_env_config_yaml(
    tmp_path: Path,
) -> None:
    """P005 flags deprecated models from envs/<name>/config.yaml and passes GA models."""
    core_dir, manifests_dir = _make_profile_workspace(tmp_path, models=None)
    env_cfg = tmp_path / "envs" / "prod" / "config.yaml"

    env_cfg.write_text(
        yaml.safe_dump(
            {
                "models": {
                    "default": {
                        "agent": {"model": "gemini-2.0-flash"},
                        "guardrail": {"model": "gemini-2.0-flash-lite"},
                        "data_store": {"model": "gemini-2.0-flash-lite"},
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_bad = tmp_path / "built_bad"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_bad)
    p005_bad = [
        r for r in collect_lint_report(out_bad).results if r.rule_id == "P005"
    ]
    assert p005_bad
    assert any("gemini-2.0-flash" in r.message for r in p005_bad)

    env_cfg.write_text(
        yaml.safe_dump(
            {
                "models": {
                    "default": {
                        "agent": {"model": "gemini-2.5-flash"},
                        "guardrail": {"model": "gemini-2.5-flash-lite"},
                        "data_store": {"model": "gemini-2.5-flash-lite"},
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_good = tmp_path / "built_good"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_good)
    p005_good = [
        r for r in collect_lint_report(out_good).results if r.rule_id == "P005"
    ]
    assert p005_good == []


def test_malformed_env_and_manifest_surface_errors_without_cli_flags(
    tmp_path: Path,
) -> None:
    """Broken env config, broken identity.yaml, or unknown bundle profile fail loudly."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    out_dir = tmp_path / "dist" / "prod" / "brand_1" / "voice"
    build_app(
        core_dir, manifests_dir, "brand_1", "VOICE_TELEPHONY", "prod", out_dir
    )

    # 1. Malformed envs/prod/config.yaml surfaces an error without CLI flags.
    env_cfg = tmp_path / "envs" / "prod" / "config.yaml"
    env_cfg.write_text("distributions: [\nbroken", encoding="utf-8")
    rep_bad_env = collect_lint_report(out_dir)
    p001_env = [r for r in rep_bad_env.results if r.rule_id == "P001"]
    assert p001_env
    assert "Failed to load manifests for env 'prod'" in p001_env[0].message

    # 2. Malformed manifests/profiles/brand_1/identity.yaml surfaces an error.
    env_cfg.unlink()
    id_file = manifests_dir / "profiles" / "brand_1" / "identity.yaml"
    orig_id = id_file.read_text(encoding="utf-8")
    id_file.write_text("profile_id: [broken\n", encoding="utf-8")
    rep_bad_id = collect_lint_report(out_dir)
    p001_id = [r for r in rep_bad_id.results if r.rule_id == "P001"]
    assert p001_id
    assert "Failed to load manifests" in p001_id[0].message

    # 3. Unknown profileId in deployments/*.yaml surfaces an error.
    id_file.write_text(orig_id, encoding="utf-8")
    dep_file = next((out_dir / "deployments").glob("*.yaml"))
    dep_doc = yaml.safe_load(dep_file.read_text(encoding="utf-8"))
    dep_doc["profileId"] = "ghost_brand"
    dep_file.write_text(
        yaml.safe_dump(dep_doc, sort_keys=False), encoding="utf-8"
    )
    rep_unknown = collect_lint_report(out_dir)
    p001_unknown = [r for r in rep_unknown.results if r.rule_id == "P001"]
    assert p001_unknown
    assert "Unknown profile 'ghost_brand'" in p001_unknown[0].message


def test_env_distributions_take_precedence_over_manifests_profiles_dir(
    tmp_path: Path,
) -> None:
    """When both envs/<env>/config.yaml distributions and manifests/profiles/ exist, env wins."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    # Alternate manifest tree with a different disabled tool.
    alt_b1 = tmp_path / "alt_brands" / "brand_1"
    alt_b1.mkdir(parents=True)
    (alt_b1 / "identity.yaml").write_text(
        yaml.safe_dump(
            {"profile_id": "brand_1", "display_name": "Alpha Bank"},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (alt_b1 / "channel_policy.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "channels": {
                    "WEB": {
                        "disabled_tools": ["disabled_tool"],
                        "supported_modalities": ["TEXT"],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "envs" / "prod" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "distributions": {
                    "brand_1": {
                        "app_id": "app-b1",
                        "manifests": [
                            "alt_brands/brand_1/identity.yaml",
                            "alt_brands/brand_1/channel_policy.yaml",
                        ],
                        "deployments": {
                            "web": {
                                "deployment_id": "dep-web",
                                "channel": "WEB",
                                "modality": "TEXT",
                            }
                        },
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "dist" / "prod" / "brand_1" / "web"
    build_app(
        core_dir,
        manifests_dir,
        "brand_1",
        "WEB",
        "prod",
        out_dir,
        project_root=tmp_path,
    )
    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text("Call {@TOOL: disabled_tool}.\n", encoding="utf-8")

    rep = collect_lint_report(out_dir)
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert any("disabled_tool" in r.message for r in p004)


def test_local_sandbox_env_distributions_resolved_and_broken_extends_reported(
    tmp_path: Path,
) -> None:
    """Local sandbox envs/.local/dev.yaml distributions resolve, and broken extends fails loudly."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    brands_dir = tmp_path / "brands"
    (manifests_dir / "profiles").rename(brands_dir)
    manifests_dir.rmdir()

    local_dir = tmp_path / "envs" / ".local"
    local_dir.mkdir(parents=True, exist_ok=True)
    dev_yaml = local_dir / "dev.yaml"
    dev_yaml.write_text(
        yaml.safe_dump(
            {
                "distributions": {
                    "brand_1": {
                        "app_id": "app-dev-1",
                        "manifests": [
                            "brands/brand_1/identity.yaml",
                            "brands/brand_1/channel_policy.yaml",
                        ],
                        "deployments": {
                            "voice": {
                                "deployment_id": "dep-voice",
                                "channel": "VOICE_TELEPHONY",
                                "modality": "AUDIO",
                            }
                        },
                    },
                    "brand_2": {
                        "app_id": "app-dev-2",
                        "manifests": [
                            "brands/brand_2/identity.yaml",
                            "brands/brand_2/channel_policy.yaml",
                        ],
                        "deployments": {
                            "web": {
                                "deployment_id": "dep-web",
                                "channel": "WEB",
                                "modality": "TEXT",
                            }
                        },
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "dist" / "dev" / "brand_1" / "voice"
    build_app(
        core_dir,
        brands_dir,
        "brand_1",
        "VOICE_TELEPHONY",
        "dev",
        out_dir,
        project_root=tmp_path,
    )
    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Welcome to Beta Bank. Call {@TOOL: disabled_tool}.\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(out_dir)
    assert any(
        r.rule_id == "P001" and "Beta Bank" in r.message for r in rep.results
    )
    assert any(
        r.rule_id == "P004" and "disabled_tool" in r.message
        for r in rep.results
    )

    # A broken extends: parent in envs/.local/dev.yaml must fail loudly.
    dev_yaml.write_text("extends: missing_parent\n", encoding="utf-8")
    rep_broken = collect_lint_report(out_dir)
    p001_err = [r for r in rep_broken.results if r.rule_id == "P001"]
    assert p001_err
    assert "Failed to load manifests for env 'dev'" in p001_err[0].message


def test_push_lint_aborts_on_brand_token_leak_with_profiles_enabled(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """cxas push --lint aborts before pushing when P001 detects a sister-brand leak."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    out_dir = tmp_path / "dist" / "prod" / "brand_1" / "web"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)
    (out_dir / "global_instruction.txt").write_text(
        "Welcome to Beta Bank.\n", encoding="utf-8"
    )

    push_args = get_parser().parse_args(
        ["push", "--app-dir", str(out_dir), "--lint"]
    )
    with pytest.raises(SystemExit) as exc:
        cli_app.app_push(push_args)
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "P001" in captured.out or "Beta Bank" in captured.out


def test_path_style_env_ref_in_deployment_resolves_project_root(
    tmp_path: Path,
) -> None:
    """Absolute path-style env ref in deployments/*.yaml resolves distributions cleanly."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    brands_dir = tmp_path / "brands"
    (manifests_dir / "profiles").rename(brands_dir)
    manifests_dir.rmdir()

    env_cfg = tmp_path / "envs" / "prod" / "config.yaml"
    env_cfg.write_text(
        yaml.safe_dump(
            {
                "distributions": {
                    "brand_1": {
                        "app_id": "app-b1",
                        "manifests": [
                            "brands/brand_1/identity.yaml",
                            "brands/brand_1/channel_policy.yaml",
                        ],
                        "deployments": {
                            "voice": {
                                "deployment_id": "dep-voice",
                                "channel": "VOICE_TELEPHONY",
                                "modality": "AUDIO",
                            }
                        },
                    },
                    "brand_2": {
                        "app_id": "app-b2",
                        "manifests": [
                            "brands/brand_2/identity.yaml",
                            "brands/brand_2/channel_policy.yaml",
                        ],
                        "deployments": {
                            "web": {
                                "deployment_id": "dep-web",
                                "channel": "WEB",
                                "modality": "TEXT",
                            }
                        },
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "dist" / "prod" / "brand_1" / "voice"
    build_app(
        core_dir,
        brands_dir,
        "brand_1",
        "VOICE_TELEPHONY",
        str(env_cfg),
        out_dir,
        project_root=tmp_path,
    )
    rep = collect_lint_report(out_dir)
    assert [r for r in rep.results if r.rule_id in ("P001", "P004")] == []

    instr = out_dir / "agents" / "root_agent" / "instruction.txt"
    instr.write_text(
        "Welcome to Beta Bank. Call {@TOOL: disabled_tool}.\n",
        encoding="utf-8",
    )
    rep_bad = collect_lint_report(out_dir)
    assert any(
        r.rule_id == "P001" and "Beta Bank" in r.message
        for r in rep_bad.results
    )
    assert any(
        r.rule_id == "P004" and "disabled_tool" in r.message
        for r in rep_bad.results
    )


def test_stale_unknown_bundle_channel_surfaces_p004_error_without_cli_flags(
    tmp_path: Path,
) -> None:
    """An unknown/stale channel in deployments/*.yaml surfaces an error instead of skipping."""
    core_dir, manifests_dir = _make_profile_workspace(
        tmp_path, models=_GA_MODELS
    )
    out_dir = tmp_path / "dist" / "prod" / "brand_1" / "web"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)

    dep_file = next((out_dir / "deployments").glob("*.yaml"))
    dep_doc = yaml.safe_load(dep_file.read_text(encoding="utf-8"))
    dep_doc["channel"] = "STALE_REMOVED_CHANNEL"
    dep_file.write_text(
        yaml.safe_dump(dep_doc, sort_keys=False), encoding="utf-8"
    )

    rep = collect_lint_report(out_dir)
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert p004
    assert "Unknown channel 'STALE_REMOVED_CHANNEL'" in p004[0].message


def test_p004_flags_full_ces_resource_paths_for_disabled_resources(
    tmp_path: Path,
) -> None:
    """P004 catches disabled agents/tools referenced by full CES paths."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    app_name = "projects/my-proj/locations/us/apps/my-app"
    (app_root / "app.json").write_text(
        json.dumps(
            {
                "name": app_name,
                "displayName": "Alpha Bank",
                "rootAgent": f"{app_name}/agents/web_only_agent",
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "childAgents": [f"{app_name}/agents/web_only_agent"],
                "transferRules": [
                    {"childAgent": f"{app_name}/agents/web_only_agent"}
                ],
                "tools": [f"{app_name}/tools/disabled_tool"],
            }
        ),
        encoding="utf-8",
    )
    (app_root / "environment.json").write_text(
        json.dumps(
            {
                "agents": {f"{app_name}/agents/web_only_agent": {}},
                "tools": {f"{app_name}/tools/disabled_tool": {}},
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        f"Transfer to {{@AGENT: {app_name}/agents/web_only_agent}} "
        f"or call {{@TOOL: {app_name}/tools/disabled_tool}}.\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert len(p004) == 8


def test_p003_flags_unclosed_and_malformed_conditional_tags(
    tmp_path: Path,
) -> None:
    """P003 catches unclosed and malformed conditional build tags."""
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / BUILD_MARKER_FILE).write_text("", encoding="utf-8")
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        "{@startChannel_WEB\n"
        "{@endChannel}\n"
        "{@startProfile}\n"
        "{@endToolEnabled\n"
        "{@startModality_Voice}ok{@endModality_Voice}\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(app_root)
    p003 = [r for r in rep.results if r.rule_id == "P003"]
    assert len(p003) == 4


@pytest.mark.parametrize("raw_dir", ["", "   "])
def test_empty_manifests_dir_flag_fails_loudly(
    tmp_path: Path, raw_dir: str
) -> None:
    """Explicit empty or whitespace --manifests-dir fails with exit code 1."""
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )

    res = _run_cli(
        [
            "lint",
            "--app-dir",
            str(app_root),
            "--rule",
            "P001",
            "--manifests-dir",
            raw_dir,
        ]
    )
    assert res.returncode == 1
    assert "non-empty" in res.stderr.lower()


def test_p004_handles_mixed_non_string_yaml_dict_keys(tmp_path: Path) -> None:
    """P004 does not crash on YAML dicts mixing int and str keys."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank"}), encoding="utf-8"
    )
    (app_root / "agents" / "root_agent" / "root_agent.yaml").write_text(
        "displayName: root_agent\ntools:\n  1: foo\n  disabled_tool: bar\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert any("disabled_tool" in r.message for r in p004)


def test_null_byte_in_deployment_environment_does_not_crash(
    tmp_path: Path,
) -> None:
    """Null byte in deployments/*.yaml environment is ignored cleanly."""
    app_root = tmp_path / "app"
    (app_root / "deployments").mkdir(parents=True)
    (app_root / "deployments" / "dep.yaml").write_text(
        'profileId: brand_1\nchannel: WEB\nenvironment: "dev\\0evil"\n',
        encoding="utf-8",
    )
    ctx = LintContext(
        project_root=app_root,
        app_dir=app_root,
        evals_dir=app_root / "evals",
        app_root=app_root,
    )
    _, profile_id, channel, err = resolve_profile_context_checked(ctx)
    assert profile_id == "brand_1"
    assert channel == "WEB"
    assert err is None


def test_uppercase_text_extensions_scanned_by_p001_p003_p004(
    tmp_path: Path,
) -> None:
    """P001, P003, and P004 scan files with uppercase extensions like .TXT."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "NOTES.TXT").write_text(
        "Welcome to Beta Bank with @@profile.missing@@ "
        "and {@TOOL: disabled_tool}.\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    ids = {r.rule_id for r in rep.results}
    assert {"P001", "P003", "P004"}.issubset(ids)


def test_p001_exempts_own_identity_values_and_short_or_underscore_sister_tokens(
    tmp_path: Path,
) -> None:
    """P001 reuses brand_variables leak-token rules: own legal_entity /
    assistant_title / urls exemptions, min 4-char length for sister tokens,
    and '_' treated as an identifier character (not a word boundary)."""
    manifests_dir = tmp_path / "manifests"
    profiles = {
        "brand_1": {
            "profile_id": "brand_1",
            "display_name": "Alpha Private",
            "profile_variables": {
                "legal_entity": "Alpha Private, a division of ParentBank",
                "assistant_title": "ParentHelper Assistant",
                "urls": {"support": "https://sharedportal.example/help"},
            },
        },
        "sister_parent": {
            "profile_id": "sister_parent",
            "display_name": "ParentBank",
            "profile_variables": {
                "assistant_title": "ParentHelper",
                "legal_entity": "Gamma Holdings LLC",
                "urls": {"support": "https://sharedportal.example/help"},
            },
        },
        "sister_us": {"profile_id": "sister_us", "display_name": "US"},
        "sister_pro": {"profile_id": "sister_pro", "display_name": "Pro"},
        "sister_core": {"profile_id": "sister_core", "display_name": "Core"},
    }
    for pid, doc in profiles.items():
        pdir = manifests_dir / "profiles" / pid
        pdir.mkdir(parents=True)
        (pdir / "identity.yaml").write_text(
            yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
        )
        (pdir / "channel_policy.yaml").write_text(
            yaml.safe_dump(
                {
                    "profile_id": pid,
                    "channels": {"WEB": {"supported_modalities": ["TEXT"]}},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    app_root = tmp_path / "app"
    (app_root / "agents" / "core_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Alpha Private",
                "rootAgent": "core_agent",
                "modelSettings": {"model": "gemini-2.5-pro"},
                "languageSettings": {"defaultLanguageCode": "en-US"},
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "core_agent" / "core_agent.json").write_text(
        json.dumps({"displayName": "core_agent"}), encoding="utf-8"
    )
    (app_root / "agents" / "core_agent" / "instruction.txt").write_text(
        "Legal: Alpha Private, a division of ParentBank.\n"
        "Title: ParentHelper Assistant.\n"
        "URL: https://sharedportal.example/help.\n"
        "Locale: en-US, model: gemini-2.5-pro, agent: core_agent.\n",
        encoding="utf-8",
    )

    clean = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="WEB",
    )
    assert not [r for r in clean.results if r.rule_id == "P001"]

    # Real cross-brand leaks (standalone 'Core' and sister legal_entity) fire.
    (app_root / "agents" / "core_agent" / "instruction.txt").write_text(
        "Welcome to Core, operated by Gamma Holdings LLC.\n",
        encoding="utf-8",
    )
    dirty = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="WEB",
    )
    p001 = [r for r in dirty.results if r.rule_id == "P001"]
    msgs = " ".join(r.message for r in p001)
    assert "Core" in msgs
    assert "Gamma Holdings LLC" in msgs


def test_p001_p003_ignore_unshipped_sibling_dirs_and_respect_cxaslint_config(
    tmp_path: Path,
) -> None:
    """Unshipped sibling dirs (dist/, envs/, tests/) are never scanned, and
    cxaslint.yaml `ignore` and `per_file` apply to P001/P003 findings."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    app_root = tmp_path
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "agents" / "ignored_agent").mkdir(parents=True)
    (app_root / "agents" / "warn_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "childAgents": ["ignored_agent", "warn_agent"],
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        "Clean root instruction.\n", encoding="utf-8"
    )
    # Unshipped sibling dirs at repo root must NOT be scanned by P001/P003.
    for sibling in ("dist/other", "envs/dev", "tests"):
        sdir = app_root / sibling
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "fixture.yaml").write_text(
            "name: Beta Bank\ntoken: '@@profile.missing@@'\n",
            encoding="utf-8",
        )
    # Ignored agent via cxaslint.yaml `ignore`.
    (app_root / "agents" / "ignored_agent" / "instruction.txt").write_text(
        "Beta Bank and @@profile.missing@@\n", encoding="utf-8"
    )
    # Per-file overrides via cxaslint.yaml `per_file`.
    (app_root / "agents" / "warn_agent" / "instruction.txt").write_text(
        "Beta Bank and @@profile.missing@@\n", encoding="utf-8"
    )
    (app_root / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {
                "ignore": ["agents/ignored_agent/*"],
                "per_file": {
                    "agents/warn_agent/*": {
                        "P001": "off",
                        "P003": "warning",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="WEB",
    )
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    p003 = [r for r in rep.results if r.rule_id == "P003"]
    assert not p001
    assert len(p003) == 1
    assert p003[0].file == "agents/warn_agent/instruction.txt"
    assert p003[0].severity.value == "warning"


def test_p004_bidirectional_prefixed_disabled_entries_and_system_tool_exemption(
    tmp_path: Path,
) -> None:
    """Path-prefixed disabled_agents/disabled_tools (agents/<id>, tools/<id>)
    match surviving bare dirs, config refs, and instructions, and exempt
    tools/end_session and tools/customize_response."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    policy_path = manifests_dir / "profiles" / "brand_1" / "channel_policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "channels": {
                    "VOICE_TELEPHONY": {
                        "disabled_agents": ["agents/web_only_agent"],
                        "disabled_tools": [
                            "tools/disabled_tool",
                            "tools/end_session",
                            "tools/customize_response",
                        ],
                        "supported_modalities": ["AUDIO"],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "agents" / "web_only_agent").mkdir(parents=True)
    (app_root / "tools" / "disabled_tool").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "childAgents": ["web_only_agent"],
                "tools": [
                    "disabled_tool",
                    "end_session",
                    "customize_response",
                ],
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        "Use {@TOOL: disabled_tool}, {@AGENT: web_only_agent}, "
        "{@TOOL: end_session}, {@TOOL: customize_response}.\n",
        encoding="utf-8",
    )
    (app_root / "agents" / "web_only_agent" / "web_only_agent.json").write_text(
        json.dumps({"displayName": "web_only_agent"}), encoding="utf-8"
    )
    (app_root / "tools" / "disabled_tool" / "disabled_tool.json").write_text(
        json.dumps({"displayName": "disabled_tool"}), encoding="utf-8"
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    # 2 surviving dirs + 2 agent config refs + 2 instruction refs = 6.
    assert len(p004) == 6
    msgs = " ".join(r.message for r in p004)
    assert "web_only_agent" in msgs
    assert "disabled_tool" in msgs
    assert "end_session" not in msgs
    assert "customize_response" not in msgs


def test_p001_p003_p004_file_type_parity_with_file_renderer(
    tmp_path: Path,
) -> None:
    """Scanned file types match file_renderer.py: .md and extensionless OpenAPI
    schemas are scanned; P004 checks .md and inline agent instruction strings;
    P003 skips .py files while P001 still scans .py."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "tools" / "api_tool" / "open_api_tool").mkdir(parents=True)
    (app_root / "tools" / "py_tool" / "python_function").mkdir(parents=True)
    (app_root / "schemas").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    # Inline instruction in agent config with disabled refs.
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "instruction": "Call {@TOOL: disabled_tool} now.",
            }
        ),
        encoding="utf-8",
    )
    # Markdown instruction file with P001, P003, and P004 hits.
    (app_root / "agents" / "root_agent" / "guide.md").write_text(
        "# Guide\nBeta Bank @@profile.missing@@ {@AGENT: web_only_agent}\n",
        encoding="utf-8",
    )
    # Extensionless OpenAPI schema inside tools/ (archive root).
    (
        app_root / "tools" / "api_tool" / "open_api_tool" / "open_api_schema"
    ).write_text(
        'openapi: "3.0.0"\ninfo:\n  title: "Beta Bank @@profile.missing@@"\n',
        encoding="utf-8",
    )
    # Manifest-referenced extensionless OpenAPI schema outside archive roots.
    (app_root / "tools" / "api_tool" / "api_tool.json").write_text(
        json.dumps(
            {
                "displayName": "api_tool",
                "openApiTool": {"openApiSchema": "schemas/petstore"},
            }
        ),
        encoding="utf-8",
    )
    (app_root / "schemas" / "petstore").write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "Beta Bank @@profile.missing@@"},
            }
        ),
        encoding="utf-8",
    )
    # Python file: P001 scans it, P003 skips it (render_single_file skips .py).
    (
        app_root / "tools" / "py_tool" / "python_function" / "python_code.py"
    ).write_text(
        'DOC = "Beta Bank @@profile.unrendered@@ {@startChannel_WEB}"\n',
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p001_files = {r.file for r in rep.results if r.rule_id == "P001"}
    p003_files = {r.file for r in rep.results if r.rule_id == "P003"}
    p004_files = {r.file for r in rep.results if r.rule_id == "P004"}

    assert {
        "agents/root_agent/guide.md",
        "tools/api_tool/open_api_tool/open_api_schema",
        "schemas/petstore",
        "tools/py_tool/python_function/python_code.py",
    }.issubset(p001_files)
    assert {
        "agents/root_agent/guide.md",
        "tools/api_tool/open_api_tool/open_api_schema",
        "schemas/petstore",
    }.issubset(p003_files)
    assert "tools/py_tool/python_function/python_code.py" not in p003_files
    assert {
        "agents/root_agent/root_agent.json",
        "agents/root_agent/guide.md",
    }.issubset(p004_files)


def test_p005_fix_hint_matches_models_default_schema(tmp_path: Path) -> None:
    """P005 fix hint documents models.default.{agent,guardrail,data_store} and
    direct modelSettings.model updates (never invalid top-level models.agent)."""
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / "app.json").write_text(
        json.dumps(
            {
                "displayName": "Test",
                "modelSettings": {"model": "default"},
            }
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(app_root)
    p005 = [r for r in rep.results if r.rule_id == "P005"]
    assert len(p005) == 1
    assert (
        "models.default.{agent,guardrail,data_store}" in p005[0].fix_suggestion
    )
    assert "modelSettings.model" in p005[0].fix_suggestion
    assert "(agent / guardrail / data_store)" not in p005[0].fix_suggestion


@pytest.mark.parametrize(
    ("rule_id", "pattern", "target_rel"),
    [
        ("V001", "app.json", "app.json"),
        ("V002", "agents/a/a.json", "agents/a/a.json"),
        ("V003", "tools/*", "tools/t/t.json"),
    ],
)
def test_per_file_override_applies_to_parent_dir_and_absolute_result_paths(
    tmp_path: Path,
    rule_id: str,
    pattern: str,
    target_rel: str,
) -> None:
    """Rules emitting parent dirs (V001 '.', V002 'agents/a') or absolute paths
    (V003) still honour relative per_file severity overrides in cxaslint.yaml."""
    app_root = tmp_path
    (app_root / "agents" / "a").mkdir(parents=True)
    (app_root / "tools" / "t").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "a"}), encoding="utf-8"
    )
    (app_root / "agents" / "a" / "a.json").write_text(
        json.dumps({"displayName": "a"}), encoding="utf-8"
    )
    (app_root / "tools" / "t" / "t.json").write_text(
        json.dumps({"displayName": "t"}), encoding="utf-8"
    )
    # Inject a bogus schema field into the target resource to trigger rule_id.
    target_path = app_root / target_rel
    doc = json.loads(target_path.read_text("utf-8"))
    doc["unknownBogusField"] = 123
    target_path.write_text(json.dumps(doc), encoding="utf-8")
    (app_root / "cxaslint.yaml").write_text(
        yaml.safe_dump(
            {"per_file": {pattern: {rule_id: "warning"}}}, sort_keys=False
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(app_root)
    hits = [r for r in rep.results if r.rule_id == rule_id]
    assert hits
    assert all(r.severity.value == "warning" for r in hits)


def test_p003_catches_unquoted_token_in_extensionless_openapi_schema(
    tmp_path: Path,
) -> None:
    """Extensionless files under archive roots are scanned without requiring
    valid YAML, so unquoted @@...@@ tags in OpenAPI schemas trigger P003."""
    app_root = tmp_path / "app"
    (app_root / "tools" / "api_tool" / "open_api_tool").mkdir(parents=True)
    (app_root / BUILD_MARKER_FILE).write_text("", encoding="utf-8")
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "App"}), encoding="utf-8"
    )
    (
        app_root / "tools" / "api_tool" / "open_api_tool" / "open_api_schema"
    ).write_text(
        "openapi: 3.0.0\ninfo:\n  title: @@profile.missing@@\n",
        encoding="utf-8",
    )

    rep = collect_lint_report(app_root)
    p003 = [r for r in rep.results if r.rule_id == "P003"]
    assert len(p003) == 1
    assert p003[0].file == "tools/api_tool/open_api_tool/open_api_schema"
    assert "@@profile.missing@@" in p003[0].message


def test_p001_flags_sister_url_ending_with_slash_in_deeper_path(
    tmp_path: Path,
) -> None:
    """P001 applies identifier boundaries only to identifier edges, so a sister
    URL ending in '/' still matches 'https://beta.example/help'."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    b2_id = manifests_dir / "profiles" / "brand_2" / "identity.yaml"
    b2_doc = yaml.safe_load(b2_id.read_text("utf-8"))
    b2_doc["profile_variables"] = {"urls": {"home": "https://beta.example/"}}
    b2_id.write_text(yaml.safe_dump(b2_doc, sort_keys=False), encoding="utf-8")

    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        "Visit https://beta.example/help for more info.\n", encoding="utf-8"
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="WEB",
    )
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    assert any("https://beta.example/" in r.message for r in p001)


def test_p001_detects_json_escaped_non_ascii_sister_brand_token(
    tmp_path: Path,
) -> None:
    """P001 decodes JSON/YAML string escapes so \\uXXXX-encoded leaks fire."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Crédit Bank",
    )
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    # ensure_ascii=True serializes "Crédit Bank" as "Cr\u00e9dit Bank".
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "instruction": "Welcome to Crédit Bank support.",
            },
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="WEB",
    )
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    assert any("Crédit Bank" in r.message for r in p001)


def test_explicit_profile_searches_ancestor_manifests_without_deployments(
    tmp_path: Path,
) -> None:
    """Passing --profile/--channel discovers ancestor manifests/profiles/ even
    when the app directory has no deployments/*.yaml metadata."""
    _write_manifests(
        tmp_path / "manifests",
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    nested_app = tmp_path / "dist" / "brand_1" / "web"
    (nested_app / "agents" / "root_agent").mkdir(parents=True)
    (nested_app / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (nested_app / "agents" / "root_agent" / "instruction.txt").write_text(
        "Leaked Beta Bank mention.\n", encoding="utf-8"
    )

    rep = collect_lint_report(
        nested_app,
        profile="brand_1",
        channel="WEB",
    )
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    assert any("Beta Bank" in r.message for r in p001)


def test_invalid_manifests_dir_paths_fail_cleanly_with_setup_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """NUL bytes, symlink loops, and overlong paths produce clean SETUP errors."""
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank"}), encoding="utf-8"
    )

    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    bad_paths = [
        "bad\x00manifests",
        str(loop_a),
        str(tmp_path / ("a" * 5000)),
    ]
    for bad_dir in bad_paths:
        ctx = LintContext(
            project_root=app_root,
            app_dir=app_root,
            evals_dir=app_root / "evals",
            app_root=app_root,
        )
        with pytest.raises(SystemExit) as exc_info:
            cli_app._configure_lint_profile_context(
                ctx, manifests_dir=bad_dir, json_output=True
            )
        assert exc_info.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload[0]["rule_id"] == "SETUP"


@pytest.mark.parametrize(
    ("disabled_tools", "agent_tool_ref", "should_match"),
    [
        (
            ["tools/disabled_tool"],
            "projects/p/locations/us/apps/a/tools/disabled_tool",
            True,
        ),
        (
            ["disabled_tool"],
            "projects/p/locations/us/apps/a/tools/disabled_tool",
            True,
        ),
        (
            ["projects/p/locations/us/apps/a/tools/disabled_tool"],
            "tools/disabled_tool",
            True,
        ),
        (
            ["projects/p/locations/us/apps/a/tools/disabled_tool"],
            "disabled_tool",
            True,
        ),
        (
            ["tools/disabled_tool"],
            "projects/other/locations/us/apps/b/tools/disabled_tool",
            False,
        ),
        (
            ["projects/other/locations/us/apps/b/tools/disabled_tool"],
            "tools/disabled_tool",
            False,
        ),
    ],
)
def test_p004_cross_form_matching_with_app_resource_name(
    tmp_path: Path,
    disabled_tools: list[str],
    agent_tool_ref: str,
    should_match: bool,
) -> None:
    """P004 matches relative and full CES refs for the same app when app.json
    sets ``name``, without false-matching an unrelated app's resource name."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    policy_path = manifests_dir / "profiles" / "brand_1" / "channel_policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "profile_id": "brand_1",
                "channels": {
                    "VOICE_TELEPHONY": {
                        "disabled_tools": disabled_tools,
                        "supported_modalities": ["AUDIO"],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps(
            {
                "name": "projects/p/locations/us/apps/a",
                "displayName": "Alpha Bank",
                "rootAgent": "root_agent",
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "tools": [agent_tool_ref],
            }
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="VOICE_TELEPHONY",
    )
    p004 = [r for r in rep.results if r.rule_id == "P004"]
    assert bool(p004) is should_match


@pytest.mark.parametrize(
    ("text", "expected_token"),
    [
        ("Sprechen wir darüber und caféine.\n", None),
        ("Visit Über today.\n", "Über"),
        ("Visit Café today.\n", "Café"),
        ("Beta Bankへようこそ。\n", "Beta Bank"),
        ("欢迎来到贝塔银行的服务。\n", "贝塔银行"),
        ("ベータ銀行へようこそ。\n", "ベータ銀行"),
        ("Beta Bank에 오신 것을 환영합니다.\n", "Beta Bank"),
        (
            "See https://beta.example/help for details.\n",
            "https://beta.example/",
        ),
    ],
)
def test_p001_unicode_word_boundaries_and_trailing_slash_url(
    tmp_path: Path,
    text: str,
    expected_token: str | None,
) -> None:
    """P001 enforces Unicode word boundaries on Latin/Greek/Cyrillic tokens
    while still catching CJK/kana/Hangul and trailing-slash URL leaks."""
    manifests_dir = tmp_path / "manifests"
    _write_manifests(
        manifests_dir,
        brand_1_display="Alpha Bank",
        brand_2_display="Beta Bank",
    )
    _set_forbidden_tokens(
        manifests_dir,
        ["Über", "Café", "贝塔银行", "ベータ銀行", "https://beta.example/"],
    )

    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "Alpha Bank", "rootAgent": "root_agent"}),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "instruction.txt").write_text(
        text, encoding="utf-8"
    )

    rep = collect_lint_report(
        app_root,
        manifests_dir=manifests_dir,
        profile="brand_1",
        channel="WEB",
    )
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    if expected_token is None:
        assert not p001
    else:
        assert any(expected_token in r.message for r in p001)


def test_p003_skips_raw_core_and_checks_built_outputs(tmp_path: Path) -> None:
    """P003 skips raw core/ source trees containing build placeholders, and
    catches unresolved tags in built outputs."""
    core_dir = tmp_path / "core"
    (core_dir / "agents" / "root_agent").mkdir(parents=True)
    (core_dir / "app.json").write_text(
        json.dumps(
            {
                "displayName": "@@profile.display_name@@",
                "rootAgent": "root_agent",
            }
        ),
        encoding="utf-8",
    )
    (core_dir / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps({"displayName": "root_agent"}), encoding="utf-8"
    )
    (core_dir / "agents" / "root_agent" / "instruction.txt").write_text(
        "Welcome to @@profile.display_name@@.\n"
        "{@startChannel_WEB}Web text.{@endChannel_WEB}\n",
        encoding="utf-8",
    )

    raw_rep = collect_lint_report(core_dir)
    assert not [r for r in raw_rep.results if r.rule_id == "P003"]

    # Marking the directory as a built output via BUILD_MANIFEST_FILENAME or
    # BUILD_MARKER_FILE activates P003.
    manifest_file = core_dir / BUILD_MANIFEST_FILENAME
    manifest_file.write_text("{}", encoding="utf-8")
    built_manifest_rep = collect_lint_report(core_dir)
    p003_manifest = [
        r for r in built_manifest_rep.results if r.rule_id == "P003"
    ]
    assert len(p003_manifest) == 4
    manifest_file.unlink()

    (core_dir / BUILD_MARKER_FILE).write_text("", encoding="utf-8")
    built_marker_rep = collect_lint_report(core_dir)
    p003_marker = [r for r in built_marker_rep.results if r.rule_id == "P003"]
    assert len(p003_marker) == 4


def test_p005_flags_stale_snake_case_model_settings_alongside_camel_case(
    tmp_path: Path,
) -> None:
    """P005 checks both modelSettings and model_settings so a stale snake_case
    model is not masked by a valid camelCase sibling."""
    app_root = tmp_path / "app"
    (app_root / "agents" / "root_agent").mkdir(parents=True)
    (app_root / "app.json").write_text(
        json.dumps(
            {
                "displayName": "App",
                "rootAgent": "root_agent",
                "modelSettings": {"model": "gemini-2.5-flash"},
                "model_settings": {"model": "gemini-2.0-flash"},
            }
        ),
        encoding="utf-8",
    )
    (app_root / "agents" / "root_agent" / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "modelSettings": {"temperature": 0.2},
                "model_settings": {"model": "default"},
            }
        ),
        encoding="utf-8",
    )
    rep = collect_lint_report(app_root)
    p005 = [r for r in rep.results if r.rule_id == "P005"]
    assert len(p005) == 2
    msgs = " ".join(r.message for r in p005)
    assert "deprecated" in msgs
    assert "alias" in msgs


@pytest.mark.parametrize("enforce", [True, False], ids=["opt_in", "opt_out"])
def test_p001_exempts_profile_forbidden_tokens_guardrail_only_when_opted_in(
    tmp_path: Path, enforce: bool
) -> None:
    """P001 skips guardrails/profile_forbidden_tokens/...json ONLY when
    lint.enforce_runtime_guardrail is true."""
    core_dir, manifests_dir = _make_profile_workspace(tmp_path)
    identity = manifests_dir / "profiles" / "brand_1" / "identity.yaml"
    doc = yaml.safe_load(identity.read_text("utf-8"))
    doc["lint"] = {
        "forbidden_tokens": ["Beta Bank", "RivalCorp"],
        "enforce_runtime_guardrail": enforce,
    }
    identity.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    out_dir = tmp_path / "built"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)
    gr_path = (
        out_dir
        / "guardrails"
        / "profile_forbidden_tokens"
        / "profile_forbidden_tokens.json"
    )
    if not enforce:
        assert not gr_path.exists()
        gr_path.parent.mkdir(parents=True, exist_ok=True)
        gr_path.write_text(
            json.dumps(
                {
                    "displayName": "profile_forbidden_tokens",
                    "contentFilter": {
                        "bannedContentsInAgentResponse": [
                            "Beta Bank",
                            "RivalCorp",
                        ],
                        "matchType": "WORD_BOUNDARY_STRING_MATCH",
                    },
                }
            ),
            encoding="utf-8",
        )
    else:
        assert gr_path.is_file()

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    if enforce:
        assert p001 == []
    else:
        assert len(p001) == 2
        assert all("profile_forbidden_tokens.json" in r.file for r in p001)


@pytest.mark.parametrize("tokens", [[], ["   "]], ids=["empty", "blank_only"])
def test_p001_flags_handwritten_guardrail_when_enforce_true_but_tokens_empty(
    tmp_path: Path, tokens: list[str]
) -> None:
    """P001 exempts guardrails/profile_forbidden_tokens/...json ONLY when
    resolved_forbidden_tokens(profile) is non-empty."""
    core_dir, manifests_dir = _make_extended_workspace(
        tmp_path,
        brand_1_display="Profile One",
        brand_2_display="Profile Two",
    )
    identity = manifests_dir / "profiles" / "brand_1" / "identity.yaml"
    doc = yaml.safe_load(identity.read_text("utf-8"))
    doc["lint"] = {
        "forbidden_tokens": tokens,
        "enforce_runtime_guardrail": True,
    }
    identity.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    out_dir = tmp_path / "built"
    build_app(core_dir, manifests_dir, "brand_1", "WEB", "prod", out_dir)
    gr_path = (
        out_dir
        / "guardrails"
        / "profile_forbidden_tokens"
        / "profile_forbidden_tokens.json"
    )
    assert not gr_path.exists()
    gr_path.parent.mkdir(parents=True, exist_ok=True)
    gr_path.write_text(
        json.dumps(
            {
                "displayName": "profile_forbidden_tokens",
                "contentFilter": {
                    "bannedContentsInAgentResponse": ["Profile Two"],
                    "matchType": "WORD_BOUNDARY_STRING_MATCH",
                },
            }
        ),
        encoding="utf-8",
    )

    rep = collect_lint_report(out_dir, manifests_dir=manifests_dir)
    p001 = [r for r in rep.results if r.rule_id == "P001"]
    assert len(p001) == 1
    assert "profile_forbidden_tokens.json" in p001[0].file
    assert "Profile Two" in p001[0].message
