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

"""Unit tests for structure cross-reference lint rules S010-S013."""

import json
from pathlib import Path

from cxas_scrapi.utils.lint_rules.structure import (
    AgentResourceReferences,
    AgentToolReferences,
    AppResourceReferences,
    CallbackFileReferences,
    ChildAgentReferences,
    StrictAgentPathLayout,
    StrictToolPathLayout,
    ToolFileReferences,
    ToolsetFileReferences,
)
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    build_context,
    build_registry,
    run_rules,
)


def _make_context(app_root: Path) -> LintContext:
    return LintContext(
        project_root=app_root,
        app_dir=app_root,
        evals_dir=app_root / "evals",
        app_root=app_root,
    )


def test_s009_app_guardrail_and_global_instruction_valid(
    tmp_path: Path,
) -> None:
    """S009 passes when guardrails (by dir or displayName) and globalInstruction exist."""
    gr_dir = tmp_path / "guardrails" / "safety_check"
    gr_dir.mkdir(parents=True)
    (gr_dir / "safety_check.json").write_text(
        json.dumps({"displayName": "Safety Check Guardrail"})
    )
    (tmp_path / "global_instruction.txt").write_text("Be helpful.")

    app_json = tmp_path / "app.json"
    content = json.dumps(
        {
            "displayName": "My App",
            "guardrails": [
                "safety_check",
                "Safety Check Guardrail",
                "projects/p/locations/us/apps/a/guardrails/safety_check",
            ],
            "globalInstruction": "global_instruction.txt",
        }
    )
    app_json.write_text(content)

    results = AppResourceReferences().check(
        app_json, content, _make_context(tmp_path)
    )
    assert results == []

    # Null guardrails should not raise TypeError
    null_content = json.dumps({"displayName": "My App", "guardrails": None})
    assert (
        AppResourceReferences().check(
            app_json, null_content, _make_context(tmp_path)
        )
        == []
    )


def test_s009_app_missing_guardrail_and_global_instruction(
    tmp_path: Path,
) -> None:
    """S009 flags missing guardrails and missing globalInstruction file."""
    (tmp_path / "guardrails").mkdir()
    app_json = tmp_path / "app.json"
    content = json.dumps(
        {
            "displayName": "My App",
            "guardrails": ["non_existent_guardrail"],
            "globalInstruction": "missing_global_instruction.txt",
        }
    )
    app_json.write_text(content)

    results = AppResourceReferences().check(
        app_json, content, _make_context(tmp_path)
    )
    assert len(results) == 2
    assert any("non_existent_guardrail" in r.message for r in results)
    assert any("missing_global_instruction.txt" in r.message for r in results)


def test_s010_agent_resource_references_valid(tmp_path: Path) -> None:
    """S010 passes when agent guardrails, toolsets, and instruction exist."""
    gr_dir = tmp_path / "guardrails" / "prompt_security"
    gr_dir.mkdir(parents=True)
    (gr_dir / "prompt_security.json").write_text(
        json.dumps({"displayName": "Prompt Security"})
    )

    ts_dir = tmp_path / "toolsets" / "billing_api"
    ts_dir.mkdir(parents=True)
    (ts_dir / "billing_api.json").write_text(
        json.dumps({"displayName": "Billing API"})
    )

    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "instruction.txt").write_text("<role>Root</role>")

    agent_json = agent_dir / "root_agent.json"
    content = json.dumps(
        {
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "guardrails": ["Prompt Security"],
            "toolsets": [{"toolset": "billing_api", "toolIds": ["get_bill"]}],
        }
    )
    agent_json.write_text(content)

    results = AgentResourceReferences().check(
        agent_json, content, _make_context(tmp_path)
    )
    assert results == []


def test_s010_agent_missing_guardrail_toolset_and_instruction(
    tmp_path: Path,
) -> None:
    """S010 flags missing guardrails, toolsets, and instruction file."""
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    agent_json = agent_dir / "root_agent.json"
    content = json.dumps(
        {
            "displayName": "root_agent",
            "instruction": "agents/root_agent/instruction.txt",
            "guardrails": ["missing_guardrail"],
            "toolsets": [{"toolset": "missing_toolset"}],
        }
    )
    agent_json.write_text(content)

    results = AgentResourceReferences().check(
        agent_json, content, _make_context(tmp_path)
    )
    assert len(results) == 3
    assert any("missing_guardrail" in r.message for r in results)
    assert any("missing_toolset" in r.message for r in results)
    assert any(
        "agents/root_agent/instruction.txt" in r.message for r in results
    )


def test_s011_instruction_ref_resolves_relative_to_manifest_dir(
    tmp_path: Path,
) -> None:
    """S011 accepts ``instruction`` paths relative to the agent's own dir."""
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "instruction.txt").write_text("<role>Root</role>")
    agent_json = agent_dir / "root_agent.json"
    content = json.dumps(
        {"displayName": "root_agent", "instruction": "instruction.txt"}
    )
    agent_json.write_text(content)

    results = AgentResourceReferences().check(
        agent_json, content, _make_context(tmp_path)
    )
    assert results == []

    (agent_dir / "instruction.txt").unlink()
    results = AgentResourceReferences().check(
        agent_json, content, _make_context(tmp_path)
    )
    assert [r.rule_id for r in results] == ["S011"]
    assert "instruction.txt" in results[0].message


def test_s011_tool_file_references(tmp_path: Path) -> None:
    """S011 checks pythonCode and openApiSchema file existence on disk."""
    tool_dir = tmp_path / "tools" / "lookup_order"
    tool_dir.mkdir(parents=True)
    tool_json = tool_dir / "lookup_order.json"
    tool_json.write_text(
        json.dumps(
            {
                "displayName": "lookup_order",
                "pythonFunction": {
                    "name": "lookup_order",
                    "pythonCode": "tools/lookup_order/python_function/python_code.py",
                },
            }
        )
    )

    rule = ToolFileReferences()
    ctx = _make_context(tmp_path)
    results = rule.check(tool_dir, "", ctx)
    assert len(results) == 1
    assert (
        "tools/lookup_order/python_function/python_code.py"
        in results[0].message
    )

    py_file = tool_dir / "python_function" / "python_code.py"
    py_file.parent.mkdir(parents=True)
    py_file.write_text("def lookup_order():\n    return {}\n")
    assert rule.check(tool_dir, "", ctx) == []


def test_s012_toolset_file_references_and_prefix(tmp_path: Path) -> None:
    """S012 checks openApiSchema prefix and file existence on disk."""
    ts_dir = tmp_path / "toolsets" / "orders_api"
    ts_dir.mkdir(parents=True)
    ts_json = ts_dir / "orders_api.json"
    ts_json.write_text(
        json.dumps(
            {
                "displayName": "orders_api",
                "openApiToolset": {
                    "openApiSchema": "open_api_toolset/open_api_schema.yaml"
                },
            }
        )
    )

    rule = ToolsetFileReferences()
    ctx = _make_context(tmp_path)
    results = rule.check(ts_dir, "", ctx)
    # Both wrong prefix and missing file
    assert len(results) == 2
    assert any("must be relative to the app root" in r.message for r in results)
    assert any("file not found" in r.message for r in results)

    # Fix prefix and create file
    schema_file = ts_dir / "open_api_toolset" / "open_api_schema.yaml"
    schema_file.parent.mkdir(parents=True)
    schema_file.write_text("openapi: 3.0.0\npaths: {}\n")
    ts_json.write_text(
        json.dumps(
            {
                "displayName": "orders_api",
                "openApiToolset": {
                    "openApiSchema": (
                        "toolsets/orders_api/open_api_toolset/"
                        "open_api_schema.yaml"
                    )
                },
            }
        )
    )
    assert rule.check(ts_dir, "", ctx) == []


def test_structure_category_dispatches_s010_to_s013(tmp_path: Path) -> None:
    """Running structure category dispatches S010-S013 across targets."""
    (tmp_path / "app.json").write_text(
        json.dumps({"displayName": "App", "guardrails": ["dangling_gr"]})
    )
    registry = build_registry()
    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    report = LintReport()
    run_rules(
        registry,
        config,
        context,
        discovery,
        report,
        categories=["structure"],
    )
    rule_ids = {r.rule_id for r in report.results}
    assert "S010" in rule_ids


def test_yaml_agent_null_list_keys_do_not_crash_structure_rules(
    tmp_path: Path,
) -> None:
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    agent_yaml = agent_dir / "root_agent.yaml"
    agent_yaml.write_text(
        "displayName: Root Agent\n"
        "instruction: agents/root_agent/instruction.txt\n"
        "tools:\n"
        "toolsets:\n"
        "childAgents:\n"
        "guardrails:\n"
        "beforeAgentCallbacks:\n",
        encoding="utf-8",
    )
    instruction = agent_dir / "instruction.txt"
    instruction.write_text("Greet the caller.\n", encoding="utf-8")

    ctx = _make_context(tmp_path)
    yaml_content = agent_yaml.read_text(encoding="utf-8")
    inst_content = instruction.read_text(encoding="utf-8")

    assert AgentToolReferences().check(instruction, inst_content, ctx) == []
    assert CallbackFileReferences().check(agent_yaml, yaml_content, ctx) == []
    assert ChildAgentReferences().check(agent_yaml, yaml_content, ctx) == []
    assert StrictAgentPathLayout().check(agent_yaml, yaml_content, ctx) == []
    assert AgentResourceReferences().check(agent_yaml, yaml_content, ctx) == []


def test_app_resource_references_ignores_non_list_guardrails(
    tmp_path: Path,
) -> None:
    app_yaml = tmp_path / "app.yaml"
    app_yaml.write_text(
        "displayName: Demo\nguardrails: 456\n", encoding="utf-8"
    )
    ctx = _make_context(tmp_path)
    assert (
        AppResourceReferences().check(
            app_yaml, app_yaml.read_text(encoding="utf-8"), ctx
        )
        == []
    )


def test_child_agent_references_ignores_non_string_entries(
    tmp_path: Path,
) -> None:
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    agent_yaml = agent_dir / "root_agent.yaml"
    agent_yaml.write_text(
        "displayName: Root Agent\nchildAgents:\n  - {bad: entry}\n",
        encoding="utf-8",
    )
    ctx = _make_context(tmp_path)
    assert (
        ChildAgentReferences().check(
            agent_yaml, agent_yaml.read_text(encoding="utf-8"), ctx
        )
        == []
    )


def _write_flat_schema_layout(app_root: Path) -> None:
    (app_root / "app.json").write_text(
        json.dumps({"displayName": "App", "rootAgent": "root_agent"})
    )
    agent_dir = app_root / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "instruction": "agents/root_agent/instruction.txt",
                "tools": ["search", "other"],
            }
        )
    )
    (agent_dir / "instruction.txt").write_text("Help the user.\n")
    (app_root / "tools" / "search").mkdir(parents=True)
    (app_root / "tools" / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo:\n  title: Shared\npaths: {}\n"
    )
    (app_root / "tools" / "search" / "search.json").write_text(
        json.dumps(
            {
                "displayName": "search",
                "openApiTool": {
                    "url": "https://search.example.com",
                    "openApiSchema": "tools/api.yaml",
                },
            }
        )
    )
    (app_root / "tools" / "other.yaml").write_text(
        "displayName: other\nopenApiTool:\n  url: https://o.example.com\n"
    )
    (app_root / "toolsets").mkdir()
    (app_root / "toolsets" / "crm.json").write_text(
        json.dumps({"swagger": "2.0", "info": {"title": "CRM"}, "paths": {}})
    )


def test_s020_flags_flat_openapi_schema_in_resource_dirs_via_run_rules(
    tmp_path: Path,
) -> None:
    _write_flat_schema_layout(tmp_path)
    registry = build_registry()
    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    report = LintReport()

    run_rules(registry, config, context, discovery, report)

    s020 = sorted(
        (Path(r.file).name, r.message, r.fix_suggestion)
        for r in report.results
        if r.rule_id == "S020"
    )
    assert [name for name, _, _ in s020] == ["api.yaml", "crm.json"]
    for _, message, fix in s020:
        assert "OpenAPI schema" in message
        assert (
            "tools/search/"
            if "'tools/" in message
            else "toolsets/<toolset_name>/"
        ) in fix
        assert "schemas/" not in fix
        assert "openApiSchema" in fix
    api_rules = {
        r.rule_id for r in report.results if Path(r.file).name == "api.yaml"
    }
    assert api_rules == {"S020"}
    assert not any(
        r.rule_id == "S020" and Path(r.file).name == "other.yaml"
        for r in report.results
    )


def _run_structure_rules(app_root: Path) -> LintReport:
    registry = build_registry()
    config = LintConfig()
    discovery = Discovery(app_root, app_root / "evals")
    context = build_context(app_root, config, discovery)
    report = LintReport()
    run_rules(registry, config, context, discovery, report)
    return report


def test_s020_fix_for_toolset_schema_points_inside_toolset_dir(
    tmp_path: Path,
) -> None:
    """S013 requires toolset schemas under ``toolsets/<name>/``; the S020
    fix for a flat ``toolsets/`` schema must not steer users to ``schemas/``,
    which S013 rejects."""
    (tmp_path / "app.json").write_text(json.dumps({"displayName": "App"}))
    toolset_dir = tmp_path / "toolsets" / "orders"
    toolset_dir.mkdir(parents=True)
    (tmp_path / "toolsets" / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo:\n  title: Orders\npaths: {}\n"
    )
    (toolset_dir / "orders.json").write_text(
        json.dumps(
            {
                "displayName": "orders",
                "openApiToolset": {
                    "url": "https://orders.example.com",
                    "openApiSchema": "toolsets/api.yaml",
                },
            }
        )
    )

    report = _run_structure_rules(tmp_path)

    s013 = [r for r in report.results if r.rule_id == "S013"]
    s020 = [r for r in report.results if r.rule_id == "S020"]
    assert len(s013) == 1
    assert len(s020) == 1
    assert "toolsets/orders/" in s013[0].message
    assert "toolsets/orders/" in (s020[0].fix_suggestion or "")
    assert "schemas/" not in (s020[0].fix_suggestion or "")


def test_s020_ignores_non_config_extensions_in_tools_dir(
    tmp_path: Path,
) -> None:
    """Files that are not ``.json``/``.yaml``/``.yml`` are never resources
    (``iter_category_manifests``, ``Discovery``, build pruning all skip them),
    so S020 must not flag them."""
    (tmp_path / "app.json").write_text(json.dumps({"displayName": "App"}))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "api.yaml.bak").write_text(json.dumps({"openapi": "3.0.0"}))
    (tools / "openapi.txt").write_text(json.dumps({"swagger": "2.0"}))
    (tools / "get_order").mkdir()
    (tools / "get_order" / "get_order.json").write_text(
        json.dumps({"displayName": "get_order"})
    )

    report = _run_structure_rules(tmp_path)

    assert [r.file for r in report.results if r.rule_id == "S020"] == []


def test_s020_unreferenced_flat_tool_schema_suggests_tool_dir(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.json").write_text(json.dumps({"displayName": "App"}))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "orphan_api.yaml").write_text(
        "openapi: 3.0.0\ninfo:\n  title: Orphan\npaths: {}\n"
    )

    report = _run_structure_rules(tmp_path)
    s020 = [r for r in report.results if r.rule_id == "S020"]
    assert len(s020) == 1
    assert "tools/<tool_name>/" in (s020[0].fix_suggestion or "")
    assert "schemas/" not in (s020[0].fix_suggestion or "")


def test_s006_skips_flat_tool_manifest_and_passes_default_lint(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.yaml").write_text(
        "display_name: Demo\nroot_agent: root_agent\n"
    )
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "root_agent.yaml").write_text(
        "displayName: root_agent\n"
        "instruction: agents/root_agent/instruction.txt\n"
        "tools:\n  - lookup\n  - end_session\n"
    )
    (agent_dir / "instruction.txt").write_text("Help the user.\n")
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    flat_manifest = tools_dir / "lookup.yaml"
    flat_manifest.write_text(
        "displayName: lookup\n"
        "pythonFunction:\n"
        "  name: lookup\n"
        "  pythonCode: lookup.py\n"
    )
    (tools_dir / "lookup.py").write_text(
        'def lookup() -> dict:\n    """Look up data."""\n    return {}\n'
    )

    assert (
        StrictToolPathLayout().check(
            flat_manifest, flat_manifest.read_text(), _make_context(tmp_path)
        )
        == []
    )
    report = _run_structure_rules(tmp_path)
    assert [r for r in report.results if r.rule_id == "S006"] == []
    assert [r for r in report.results if r.rule_id == "S012"] == []


def test_s007_flags_multi_parent_via_snake_case_child_agents(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.yaml").write_text(
        "display_name: Demo\nroot_agent: parent_a\n"
    )
    for name, children in (
        ("parent_a", ["shared_child"]),
        ("parent_b", ["shared_child"]),
        ("shared_child", []),
    ):
        agent_dir = tmp_path / "agents" / name
        agent_dir.mkdir(parents=True)
        child_block = (
            "child_agents:\n" + "".join(f"  - {c}\n" for c in children)
            if children
            else ""
        )
        (agent_dir / f"{name}.yaml").write_text(
            f"display_name: {name}\n"
            f"instruction: agents/{name}/instruction.txt\n"
            f"{child_block}"
        )
        (agent_dir / "instruction.txt").write_text(f"Role for {name}.\n")

    report = _run_structure_rules(tmp_path)
    s007 = [r for r in report.results if r.rule_id == "S007"]
    assert len(s007) == 1
    assert "parent_a" in s007[0].message
    assert "parent_b" in s007[0].message
