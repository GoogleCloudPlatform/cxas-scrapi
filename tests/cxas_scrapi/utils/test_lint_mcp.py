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

"""Tests for resilient MCP toolset & dynamic tool-hiding lint rules (A020, T023, T024)."""

import json
from pathlib import Path

import yaml

from cxas_scrapi.utils.lint_rules.mcp import (
    AgentMcpToolsetAttached,
    InstructionHiddenToolReference,
    McpToolsetMissingTimeout,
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


def _make_base_app(
    root: Path,
    *,
    agents: list[str] | None = None,
) -> Path:
    (root / "app.json").write_text(
        json.dumps(
            {
                "name": "projects/p/locations/us/apps/app1",
                "displayName": "Test App",
                "rootAgent": (agents or ["root_agent"])[0],
            }
        )
    )
    for agent in agents or ["root_agent"]:
        adir = root / "agents" / agent
        adir.mkdir(parents=True, exist_ok=True)
        (adir / f"{agent}.json").write_text(
            json.dumps(
                {
                    "displayName": agent,
                    "instruction": f"agents/{agent}/instruction.txt",
                    "tools": ["end_session"],
                }
            )
        )
        (adir / "instruction.txt").write_text(
            "<role>Assistant</role>\n<taskflow>Help user.</taskflow>\n"
        )
    return root


def _ctx(root: Path) -> LintContext:
    return LintContext(
        project_root=root,
        app_dir=root,
        evals_dir=root / "evals",
        app_root=root,
    )


# ── A020: AgentMcpToolsetAttached ────────────────────────────────────────


def test_a020_flags_json_mcp_toolset_attached_to_agent(tmp_path: Path) -> None:
    _make_base_app(tmp_path)
    ts_dir = tmp_path / "toolsets" / "orders_mcp"
    ts_dir.mkdir(parents=True)
    (ts_dir / "orders_mcp.json").write_text(
        json.dumps(
            {
                "displayName": "Orders MCP",
                "timeout": "20s",
                "mcpToolset": {"serverAddress": "https://mcp.example.com/mcp/"},
            }
        )
    )
    agent_json = tmp_path / "agents" / "root_agent" / "root_agent.json"
    agent_cfg = {
        "displayName": "root_agent",
        "instruction": "agents/root_agent/instruction.txt",
        "tools": ["end_session"],
        "toolsets": [{"toolset": "orders_mcp", "toolIds": ["get_order"]}],
    }
    agent_json.write_text(json.dumps(agent_cfg, indent=2))

    rule = AgentMcpToolsetAttached()
    results = rule.check(agent_json, agent_json.read_text(), _ctx(tmp_path))
    assert len(results) == 1
    assert results[0].rule_id == "A020"
    assert "orders_mcp" in results[0].message
    assert results[0].line is not None
    assert results[0].line > 1


def test_a020_flags_yaml_and_snake_case_and_resource_path(
    tmp_path: Path,
) -> None:
    _make_base_app(tmp_path)
    ts_dir = tmp_path / "toolsets" / "billing_mcp"
    ts_dir.mkdir(parents=True)
    (ts_dir / "billing_mcp.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "projects/p/locations/us/apps/a/toolsets/billing_mcp",
                "displayName": "Billing MCP",
                "timeout": "25s",
                "mcp_toolset": {
                    "server_address": "https://mcp.example.com/mcp/"
                },
            }
        )
    )
    agent_json = tmp_path / "agents" / "root_agent" / "root_agent.json"
    agent_json.write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "toolsets": [
                    {
                        "toolset": (
                            "projects/p/locations/us/apps/a/toolsets/"
                            "billing_mcp"
                        )
                    }
                ],
            }
        )
    )

    results = AgentMcpToolsetAttached().check(
        agent_json, agent_json.read_text(), _ctx(tmp_path)
    )
    assert len(results) == 1
    assert results[0].rule_id == "A020"
    assert "billing_mcp" in results[0].message


def test_a020_flags_inline_mcp_toolset(tmp_path: Path) -> None:
    _make_base_app(tmp_path)
    agent_json = tmp_path / "agents" / "root_agent" / "root_agent.json"
    agent_json.write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "toolsets": [
                    {
                        "displayName": "inline_orders",
                        "mcpToolset": {
                            "serverAddress": "https://mcp.example.com/mcp/"
                        },
                    }
                ],
            }
        )
    )

    results = AgentMcpToolsetAttached().check(
        agent_json, agent_json.read_text(), _ctx(tmp_path)
    )
    assert len(results) == 1
    assert results[0].rule_id == "A020"
    assert "inline_orders" in results[0].message


def test_a020_ignores_openapi_connector_unknown_and_app_only(
    tmp_path: Path,
) -> None:
    _make_base_app(tmp_path)
    # App-level MCP toolset (not referenced in agent toolsets[])
    mcp_dir = tmp_path / "toolsets" / "app_only_mcp"
    mcp_dir.mkdir(parents=True)
    (mcp_dir / "app_only_mcp.json").write_text(
        json.dumps(
            {
                "displayName": "app_only_mcp",
                "timeout": "20s",
                "mcpToolset": {"serverAddress": "https://mcp.example.com/mcp/"},
            }
        )
    )
    # OpenAPI toolset
    oa_dir = tmp_path / "toolsets" / "orders_api"
    oa_dir.mkdir(parents=True)
    (oa_dir / "orders_api.json").write_text(
        json.dumps(
            {
                "displayName": "orders_api",
                "openApiToolset": {"openApiSchema": "open_api_schema.yaml"},
            }
        )
    )
    # Connector toolset
    conn_dir = tmp_path / "toolsets" / "crm_conn"
    conn_dir.mkdir(parents=True)
    (conn_dir / "crm_conn.json").write_text(
        json.dumps(
            {
                "displayName": "crm_conn",
                "connectorToolset": {
                    "connection": "projects/p/locations/us/connections/c"
                },
            }
        )
    )

    agent_json = tmp_path / "agents" / "root_agent" / "root_agent.json"
    agent_json.write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "toolsets": [
                    {"toolset": "orders_api"},
                    {"toolset": "crm_conn"},
                    {"toolset": "unknown_toolset"},
                ],
            }
        )
    )

    rule = AgentMcpToolsetAttached()
    assert rule.check(agent_json, agent_json.read_text(), _ctx(tmp_path)) == []
    app_json = tmp_path / "app.json"
    assert rule.check(app_json, app_json.read_text(), _ctx(tmp_path)) == []


def test_a020_runs_via_config_category_filter(tmp_path: Path) -> None:
    _make_base_app(tmp_path)
    ts_dir = tmp_path / "toolsets" / "orders_mcp"
    ts_dir.mkdir(parents=True)
    (ts_dir / "orders_mcp.json").write_text(
        json.dumps(
            {
                "displayName": "orders_mcp",
                "timeout": "20s",
                "mcpToolset": {"serverAddress": "https://mcp.example.com/mcp/"},
            }
        )
    )
    agent_json = tmp_path / "agents" / "root_agent" / "root_agent.json"
    agent_json.write_text(
        json.dumps(
            {
                "displayName": "root_agent",
                "instruction": "agents/root_agent/instruction.txt",
                "tools": ["end_session"],
                "toolsets": [{"toolset": "orders_mcp"}],
            }
        )
    )

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    registry = build_registry()
    report = LintReport()
    run_rules(
        registry,
        config,
        context,
        discovery,
        report,
        categories=["config"],
    )

    assert any(r.rule_id == "A020" for r in report.results)
    assert all(r.rule_id.startswith("A") for r in report.results)


# ── T023: McpToolsetMissingTimeout + V004 compatibility ──────────────────


def test_t023_flags_missing_and_empty_timeout_json_and_yaml(
    tmp_path: Path,
) -> None:
    rule = McpToolsetMissingTimeout()
    ctx = _ctx(tmp_path)

    for idx, (fname, payload) in enumerate(
        [
            (
                "missing.json",
                {
                    "displayName": "missing",
                    "mcpToolset": {"serverAddress": "https://mcp.example.com"},
                },
            ),
            (
                "empty_str.json",
                {
                    "displayName": "empty_str",
                    "timeout": "  ",
                    "mcpToolset": {"serverAddress": "https://mcp.example.com"},
                },
            ),
            (
                "null_val.json",
                {
                    "displayName": "null_val",
                    "timeout": None,
                    "mcpToolset": {"serverAddress": "https://mcp.example.com"},
                },
            ),
            (
                "zero_s.json",
                {
                    "displayName": "zero_s",
                    "timeout": "0s",
                    "mcpToolset": {"serverAddress": "https://mcp.example.com"},
                },
            ),
        ]
    ):
        ts_dir = tmp_path / "toolsets" / f"ts_{idx}"
        ts_dir.mkdir(parents=True)
        manifest = ts_dir / f"ts_{idx}.json"
        manifest.write_text(json.dumps(payload, indent=2))
        # Directory path (as dispatched by runner)
        res_dir = rule.check(ts_dir, "", ctx)
        assert len(res_dir) == 1, f"Failed for {fname}"
        assert res_dir[0].rule_id == "T023"
        # Direct manifest path
        res_file = rule.check(manifest, manifest.read_text(), ctx)
        assert len(res_file) == 1, f"Failed direct file for {fname}"
        assert res_file[0].rule_id == "T023"

    # YAML snake_case without timeout
    yaml_dir = tmp_path / "toolsets" / "yaml_mcp"
    yaml_dir.mkdir(parents=True)
    yaml_manifest = yaml_dir / "yaml_mcp.yaml"
    yaml_manifest.write_text(
        yaml.safe_dump(
            {
                "display_name": "yaml_mcp",
                "mcp_toolset": {"server_address": "https://mcp.example.com"},
            }
        )
    )
    yaml_res = rule.check(yaml_dir, "", ctx)
    assert len(yaml_res) == 1
    assert yaml_res[0].rule_id == "T023"


def test_t023_passes_with_timeout_and_non_mcp_toolsets(tmp_path: Path) -> None:
    rule = McpToolsetMissingTimeout()
    ctx = _ctx(tmp_path)

    for name, payload in [
        (
            "ok_20s",
            {
                "displayName": "ok_20s",
                "timeout": "20s",
                "mcpToolset": {"serverAddress": "https://mcp.example.com"},
            },
        ),
        (
            "ok_30s",
            {
                "displayName": "ok_30s",
                "timeout": "30s",
                "mcpToolset": {"serverAddress": "https://mcp.example.com"},
            },
        ),
        (
            "oa_ts",
            {
                "displayName": "oa_ts",
                "openApiToolset": {"openApiSchema": "open_api_schema.yaml"},
            },
        ),
        (
            "conn_ts",
            {
                "displayName": "conn_ts",
                "connectorToolset": {
                    "connection": "projects/p/locations/us/connections/c"
                },
            },
        ),
    ]:
        ts_dir = tmp_path / "toolsets" / name
        ts_dir.mkdir(parents=True)
        (ts_dir / f"{name}.json").write_text(json.dumps(payload))
        assert rule.check(ts_dir, "", ctx) == []


def test_v004_accepts_toolset_with_timeout(tmp_path: Path) -> None:
    registry = build_registry()
    v004 = registry.get("V004")
    assert v004 is not None

    ts_dir = tmp_path / "toolsets" / "billing_mcp"
    ts_dir.mkdir(parents=True)
    (ts_dir / "billing_mcp.json").write_text(
        json.dumps(
            {
                "displayName": "billing_mcp",
                "mcpToolset": {"serverAddress": "https://mcp.example.com"},
                "timeout": "20s",
            }
        )
    )

    assert v004.check(ts_dir, "", _ctx(tmp_path)) == []


def test_t023_runs_via_tools_category_filter(tmp_path: Path) -> None:
    _make_base_app(tmp_path)
    ts_dir = tmp_path / "toolsets" / "orders_mcp"
    ts_dir.mkdir(parents=True)
    (ts_dir / "orders_mcp.json").write_text(
        json.dumps(
            {
                "displayName": "orders_mcp",
                "mcpToolset": {"serverAddress": "https://mcp.example.com/mcp/"},
            }
        )
    )

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    registry = build_registry()
    report = LintReport()
    run_rules(
        registry,
        config,
        context,
        discovery,
        report,
        categories=["tools"],
    )

    assert any(r.rule_id == "T023" for r in report.results)
    assert all(r.rule_id.startswith(("T", "C")) for r in report.results)


# ── T024: InstructionHiddenToolReference ─────────────────────────────────


def test_t024_flags_all_hide_patterns_and_callback_layouts(
    tmp_path: Path,
) -> None:
    _make_base_app(
        tmp_path,
        agents=["nested_agent", "flat_agent", "manifest_agent"],
    )

    # 1. Nested callback layout with hide_tool("x") and excluded_tools.append("y")
    nested_cb = (
        tmp_path
        / "agents"
        / "nested_agent"
        / "before_model_callbacks"
        / "guard_cb"
        / "python_code.py"
    )
    nested_cb.parent.mkdir(parents=True)
    nested_cb.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        '    llm_request.config.hide_tool("submit_order")\n'
        '    llm_request.config.hide_tool(tool_name="cancel_order")\n'
        '    llm_request.config.excluded_tools.append("refund_order")\n'
        "    return None\n"
    )
    nested_inst = tmp_path / "agents" / "nested_agent" / "instruction.txt"
    nested_inst.write_text(
        "Line 1\n"
        "Call {@TOOL: submit_order} when ready.\n"
        "Or call {@TOOL: cancel_order} and {@TOOL: refund_order}.\n"
    )

    # 2. Flat callback layout with excluded_tools.extend([...])
    flat_cb = (
        tmp_path
        / "agents"
        / "flat_agent"
        / "before_model_callbacks_01"
        / "python_code.py"
    )
    flat_cb.parent.mkdir(parents=True)
    flat_cb.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        '    llm_request.config.excluded_tools.extend(["confirm_pay"])\n'
        "    return None\n"
    )
    flat_inst = tmp_path / "agents" / "flat_agent" / "instruction.txt"
    flat_inst.write_text("Use {@TOOL: confirm_pay} to confirm.\n")

    # 3. Manifest beforeModelCallbacks custom path with excluded_tools = [...]
    custom_cb = tmp_path / "agents" / "manifest_agent" / "custom_cb" / "hook.py"
    custom_cb.parent.mkdir(parents=True)
    custom_cb.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        '    llm_request.config.excluded_tools = ["finalize_tx"]\n'
        "    return None\n"
    )
    (tmp_path / "agents" / "manifest_agent" / "manifest_agent.json").write_text(
        json.dumps(
            {
                "displayName": "manifest_agent",
                "instruction": "agents/manifest_agent/instruction.txt",
                "beforeModelCallbacks": [
                    {"pythonCode": ("agents/manifest_agent/custom_cb/hook.py")}
                ],
            }
        )
    )
    manifest_inst = tmp_path / "agents" / "manifest_agent" / "instruction.txt"
    manifest_inst.write_text("Call {@TOOL: finalize_tx}.\n")

    rule = InstructionHiddenToolReference()
    ctx = _ctx(tmp_path)

    res_nested = rule.check(nested_inst, nested_inst.read_text(), ctx)
    assert len(res_nested) == 3
    assert {r.line for r in res_nested} == {2, 3}
    assert all(r.rule_id == "T024" for r in res_nested)

    res_flat = rule.check(flat_inst, flat_inst.read_text(), ctx)
    assert len(res_flat) == 1
    assert "confirm_pay" in res_flat[0].message

    res_manifest = rule.check(manifest_inst, manifest_inst.read_text(), ctx)
    assert len(res_manifest) == 1
    assert "finalize_tx" in res_manifest[0].message


def test_t024_ignores_safe_patterns_and_global_instruction(
    tmp_path: Path,
) -> None:
    _make_base_app(tmp_path)
    cb_dir = (
        tmp_path / "agents" / "root_agent" / "before_model_callbacks" / "cb_01"
    )
    cb_dir.mkdir(parents=True)
    (cb_dir / "python_code.py").write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        "    # llm_request.config.hide_tool('submit_order')\n"
        '    llm_request.config.hide_tool("other_tool")\n'
        "    dynamic_name = 'submit_order'\n"
        "    llm_request.config.hide_tool(dynamic_name)\n"
        "    return None\n"
    )
    inst = tmp_path / "agents" / "root_agent" / "instruction.txt"
    inst.write_text(
        "Refer to `other_tool` in backticks and call {@TOOL: submit_order}.\n"
    )
    global_inst = tmp_path / "global_instruction.txt"
    global_inst.write_text("Global {@TOOL: other_tool}\n")

    rule = InstructionHiddenToolReference()
    ctx = _ctx(tmp_path)
    assert rule.check(inst, inst.read_text(), ctx) == []
    assert rule.check(global_inst, global_inst.read_text(), ctx) == []


def test_t024_runs_via_tools_category_filter(tmp_path: Path) -> None:
    _make_base_app(tmp_path)
    cb_dir = (
        tmp_path / "agents" / "root_agent" / "before_model_callbacks" / "cb_01"
    )
    cb_dir.mkdir(parents=True)
    (cb_dir / "python_code.py").write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        '    llm_request.config.hide_tool("submit_order")\n'
        "    return None\n"
    )
    inst = tmp_path / "agents" / "root_agent" / "instruction.txt"
    inst.write_text("Call {@TOOL: submit_order}.\n")

    config = LintConfig()
    discovery = Discovery(tmp_path, tmp_path / "evals")
    context = build_context(tmp_path, config, discovery)
    registry = build_registry()
    report = LintReport()
    run_rules(
        registry,
        config,
        context,
        discovery,
        report,
        categories=["tools"],
    )

    assert any(r.rule_id == "T024" for r in report.results)
