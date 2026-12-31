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

"""Tests for callback/toolset discovery and CES v1main schema parity."""

import json
import typing
from pathlib import Path

from cxas_scrapi.utils.lint_rules import schema as schema_mod
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    build_context,
    build_registry,
    get_toolset_tools,
    run_rules,
)


def _get_schema_rule(rule_id: str) -> typing.Any:
    reg = build_registry()
    for r in reg.all_rules():
        if r.id == rule_id:
            return r
    raise KeyError(rule_id)


def test_discover_callbacks_supports_flat_callback_directory_layout(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.json").write_text('{"displayName": "demo"}')
    flat_cb = (
        tmp_path
        / "agents"
        / "root_agent"
        / "before_model_callbacks_01"
        / "python_code.py"
    )
    flat_cb.parent.mkdir(parents=True)
    flat_cb.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        "    return None\n"
    )

    nested_cb = (
        tmp_path
        / "agents"
        / "root_agent"
        / "after_model_callbacks"
        / "after_model_callbacks_01"
        / "python_code.py"
    )
    nested_cb.parent.mkdir(parents=True)
    nested_cb.write_text(
        "def after_model_callback(callback_context, llm_response):\n"
        "    return None\n"
    )

    disc = Discovery(tmp_path, tmp_path / "evaluations")
    callbacks = disc.discover_callbacks()
    assert len(callbacks) == 2  # noqa: PLR2004
    assert (
        "root_agent",
        "after_model_callbacks",
        "after_model_callbacks_01",
        nested_cb,
    ) in callbacks
    assert (
        "root_agent",
        "before_model_callbacks",
        "before_model_callbacks_01",
        flat_cb,
    ) in callbacks


def test_get_toolset_tools_synthesizes_method_path_when_operation_id_omitted(
    tmp_path: Path,
) -> None:
    ts_dir = tmp_path / "toolsets" / "conversational_graph_api"
    (ts_dir / "open_api_toolset").mkdir(parents=True)
    (ts_dir / "conversational_graph_api.json").write_text(
        json.dumps(
            {
                "displayName": "conversational_graph_api",
                "openApiToolset": {
                    "openApiSchema": "open_api_toolset/open_api_schema.yaml"
                },
            }
        )
    )
    (ts_dir / "open_api_toolset" / "open_api_schema.yaml").write_text(
        "openapi: 3.0.0\n"
        "paths:\n"
        "  /:\n"
        "    post:\n"
        "      summary: GraphQL endpoint\n"
        "  /v1/orders:\n"
        "    get:\n"
        "      summary: List orders\n"
    )

    res = get_toolset_tools(
        tmp_path, "conversational_graph_api", allowed_tool_ids=["POST_"]
    )
    assert res.tools == ["conversational_graph_api_POST_"]

    res_all = get_toolset_tools(tmp_path, "conversational_graph_api")
    assert set(res_all.tools) == {
        "conversational_graph_api_POST_",
        "conversational_graph_api_GET_v1_orders",
    }


def test_v003_accepts_datastore_sources_and_snippets_config(
    tmp_path: Path,
) -> None:
    rule = _get_schema_rule("V003")
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evaluations",
        app_root=tmp_path,
    )
    tool_dir = tmp_path / "tools" / "kb_datastore"
    tool_dir.mkdir(parents=True)
    (tool_dir / "kb_datastore.json").write_text(
        json.dumps(
            {
                "name": "kb_datastore",
                "displayName": "kb_datastore",
                "dataStoreTool": {
                    "name": "kb_datastore",
                    "engineSource": {
                        "dataStoreSources": [
                            {
                                "dataStore": {
                                    "name": (
                                        "projects/p/locations/us/collections/"
                                        "default_collection/dataStores/ds1"
                                    ),
                                    "type": "UNSTRUCTURED",
                                }
                            }
                        ]
                    },
                    "modalityConfigs": [
                        {
                            "modalityType": "TEXT",
                            "snippetsConfig": {
                                "enableSnippets": True,
                                "maxSnippets": 5,
                            },
                        }
                    ],
                },
            }
        )
    )

    assert rule.check(tool_dir, "", ctx) == []


def test_v002_v003_v005_v006_accept_v1main_fields(tmp_path: Path) -> None:
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evaluations",
        app_root=tmp_path,
    )

    # V002: Agent with modelSettings.thinkingLevel
    agent_dir = tmp_path / "agents" / "handover_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "handover_agent.json").write_text(
        json.dumps(
            {
                "name": "handover_agent",
                "displayName": "handover_agent",
                "modelSettings": {
                    "model": "gemini-2.5-flash",
                    "thinkingLevel": "LOW",
                },
            }
        )
    )
    assert _get_schema_rule("V002").check(agent_dir, "", ctx) == []

    # V003: RemoteAgentTool with inputVariableMapping and outputVariableMapping
    remote_dir = tmp_path / "tools" / "call_outbound_payment"
    remote_dir.mkdir(parents=True)
    (remote_dir / "call_outbound_payment.json").write_text(
        json.dumps(
            {
                "name": "call_outbound_payment",
                "displayName": "call_outbound_payment",
                "remoteAgentTool": {
                    "name": "call_outbound_payment",
                    "description": "A2A payment sub-agent",
                    "agentCard": {
                        "name": "call_outbound_payment",
                        "description": "A2A sub-agent",
                        "version": "0.1.0",
                        "supportedInterfaces": [
                            {
                                "url": "https://ces.googleapis.com/v1/apps/a",
                                "protocolBinding": "HTTP+JSON",
                                "protocolVersion": "1.0",
                            }
                        ],
                        "skills": [
                            {
                                "id": "pay",
                                "name": "pay",
                                "description": "Pay bill",
                                "tags": ["pay"],
                            }
                        ],
                    },
                    "inputVariableMapping": {"a2a_in": "a2a_in"},
                    "outputVariableMapping": {"a2a_out": "a2a_out_payment"},
                },
            }
        )
    )
    assert _get_schema_rule("V003").check(remote_dir, "", ctx) == []

    # V005: Guardrail with action.toolCall
    gr_dir = tmp_path / "guardrails" / "Escalation_Guardrail"
    gr_dir.mkdir(parents=True)
    (gr_dir / "Escalation_Guardrail.json").write_text(
        json.dumps(
            {
                "name": "Escalation_Guardrail",
                "displayName": "Escalation Guardrail",
                "enabled": True,
                "action": {"toolCall": {"tool": "escalate_to_human"}},
                "llmPolicy": {"prompt": "Check for escalation"},
            }
        )
    )
    assert _get_schema_rule("V005").check(gr_dir, "", ctx) == []

    # V006: Scenario evaluation with userGoalBehavior/milestones and no rubrics
    eval_dir = tmp_path / "evaluations" / "Delegate_Account_Suspension"
    eval_dir.mkdir(parents=True)
    (eval_dir / "Delegate_Account_Suspension.json").write_text(
        json.dumps(
            {
                "name": "Delegate_Account_Suspension",
                "displayName": "Delegate Account Suspension",
                "scenario": {
                    "task": "User asks to suspend service.",
                    "maxTurns": 10,
                    "taskCompletionBehavior": "TASK_SATISFIED",
                    "userGoalBehavior": "USER_GOAL_SATISFIED",
                    "milestones": [{"goal": "Verify account"}],
                },
            }
        )
    )
    assert _get_schema_rule("V006").check(eval_dir, "", ctx) == []


def test_v003_accepts_tools_when_remote_agent_tool_missing_from_sdk(
    tmp_path: Path,
    monkeypatch: typing.Any,
) -> None:
    monkeypatch.delattr(schema_mod.types, "RemoteAgentTool", raising=False)
    rule = _get_schema_rule("V003")
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evaluations",
        app_root=tmp_path,
    )

    valid_agent_card = {
        "name": "remote_tool",
        "description": "A2A sub-agent",
        "version": "0.1.0",
        "supportedInterfaces": [
            {
                "url": "https://ces.googleapis.com/v1/apps/a",
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": "1.0",
            }
        ],
        "skills": [
            {
                "id": "pay",
                "name": "pay",
                "description": "Pay bill",
                "tags": ["pay"],
            }
        ],
    }

    # 1. camelCase remoteAgentTool
    camel_dir = tmp_path / "tools" / "remote_camel"
    camel_dir.mkdir(parents=True)
    (camel_dir / "remote_camel.json").write_text(
        json.dumps(
            {
                "name": "remote_camel",
                "displayName": "remote_camel",
                "remoteAgentTool": {
                    "name": "remote_camel",
                    "description": "A2A remote sub-agent",
                    "agentCard": valid_agent_card,
                    "inputVariableMapping": {"in_var": "in_var"},
                },
            }
        )
    )
    assert rule.check(camel_dir, "", ctx) == []

    # 2. snake_case remote_agent_tool
    snake_dir = tmp_path / "tools" / "remote_snake"
    snake_dir.mkdir(parents=True)
    (snake_dir / "remote_snake.json").write_text(
        json.dumps(
            {
                "name": "remote_snake",
                "displayName": "remote_snake",
                "remote_agent_tool": {
                    "name": "remote_snake",
                    "description": "A2A remote sub-agent",
                    "agent_card": valid_agent_card,
                    "output_variable_mapping": {"out_var": "out_var"},
                },
            }
        )
    )
    assert rule.check(snake_dir, "", ctx) == []

    # 3. Non-remote tool (ensures linting other tools never hits AttributeError)
    ds_dir = tmp_path / "tools" / "plain_ds"
    ds_dir.mkdir(parents=True)
    (ds_dir / "plain_ds.json").write_text(
        json.dumps(
            {
                "name": "plain_ds",
                "displayName": "plain_ds",
                "dataStoreTool": {
                    "name": "plain_ds",
                    "engineSource": {
                        "engine": "projects/p/locations/us/engines/e"
                    },
                },
            }
        )
    )
    assert rule.check(ds_dir, "", ctx) == []


# QA-003: Reproduction test for empty / non-dict YAML config in SchemaValid
def test_qa_003_schema_valid_handles_empty_or_non_dict_yaml_gracefully(
    tmp_path: Path,
) -> None:
    rule = _get_schema_rule("V003")
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evaluations",
        app_root=tmp_path,
    )

    empty_dir = tmp_path / "tools" / "empty_tool"
    empty_dir.mkdir(parents=True)
    (empty_dir / "empty_tool.yaml").write_text("", encoding="utf-8")
    empty_res = rule.check(empty_dir, "", ctx)
    assert len(empty_res) == 1

    list_dir = tmp_path / "tools" / "list_tool"
    list_dir.mkdir(parents=True)
    (list_dir / "list_tool.yaml").write_text("- item1\n", encoding="utf-8")
    list_res = rule.check(list_dir, "", ctx)
    assert len(list_res) == 1


# QA-003: Reproduction test for malformed remoteAgentTool & oneof collision
def test_qa_003_v003_rejects_malformed_or_conflicting_remote_agent_tool(
    tmp_path: Path,
    monkeypatch: typing.Any,
) -> None:
    monkeypatch.delattr(schema_mod.types, "RemoteAgentTool", raising=False)
    rule = _get_schema_rule("V003")
    ctx = LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evaluations",
        app_root=tmp_path,
    )

    # Malformed non-dict remoteAgentTool payload must fail V003
    malformed_dir = tmp_path / "tools" / "bad_remote"
    malformed_dir.mkdir(parents=True)
    (malformed_dir / "bad_remote.json").write_text(
        json.dumps(
            {
                "name": "bad_remote",
                "displayName": "bad_remote",
                "remoteAgentTool": "not-a-dict",
            }
        ),
        encoding="utf-8",
    )
    assert len(rule.check(malformed_dir, "", ctx)) >= 1

    # Conflicting tool oneofs (remoteAgentTool + dataStoreTool) must fail V003
    collision_dir = tmp_path / "tools" / "collision_remote"
    collision_dir.mkdir(parents=True)
    (collision_dir / "collision_remote.json").write_text(
        json.dumps(
            {
                "name": "collision_remote",
                "displayName": "collision_remote",
                "remoteAgentTool": {
                    "name": "collision_remote",
                    "description": "A2A remote sub-agent",
                },
                "dataStoreTool": {
                    "name": "collision_remote",
                    "engineSource": {
                        "engine": "projects/p/locations/us/engines/e"
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    assert len(rule.check(collision_dir, "", ctx)) >= 1


def test_discover_and_validate_exported_eval_expectations_and_datasets(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "name": "demo_app",
                "displayName": "Demo App",
                "rootAgent": "root_agent",
            }
        ),
        encoding="utf-8",
    )
    agent_dir = tmp_path / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "instruction.txt").write_text(
        "Help the caller on {current_date}.", encoding="utf-8"
    )
    (agent_dir / "root_agent.json").write_text(
        json.dumps({"displayName": "root_agent", "tools": ["end_session"]}),
        encoding="utf-8",
    )

    exp_valid = tmp_path / "evaluationExpectations" / "Empathy_Check"
    exp_valid.mkdir(parents=True)
    (exp_valid / "Empathy_Check.json").write_text(
        json.dumps(
            {
                "displayName": "Empathy Check",
                "llmCriteria": {"prompt": "Agent responds politely."},
            }
        ),
        encoding="utf-8",
    )

    exp_invalid = tmp_path / "evaluationExpectations" / "Bad_Check"
    exp_invalid.mkdir(parents=True)
    (exp_invalid / "Bad_Check.json").write_text(
        json.dumps({"unknownField": True}),
        encoding="utf-8",
    )

    exp_legacy = tmp_path / "evaluation_expectations" / "Legacy_Check"
    exp_legacy.mkdir(parents=True)
    (exp_legacy / "Legacy_Check.json").write_text(
        json.dumps({"displayName": "Legacy Check"}),
        encoding="utf-8",
    )

    ds_legacy = tmp_path / "evaluation_datasets" / "Legacy_Dataset"
    ds_legacy.mkdir(parents=True)

    ds_valid = tmp_path / "evaluationDatasets" / "Smoke_Suite"
    ds_valid.mkdir(parents=True)
    (ds_valid / "Smoke_Suite.json").write_text(
        json.dumps(
            {
                "displayName": "Smoke Suite",
                "evaluations": ["Order_Lookup_Golden"],
            }
        ),
        encoding="utf-8",
    )

    ds_invalid = tmp_path / "evaluationDatasets" / "Broken_Suite"
    ds_invalid.mkdir(parents=True)
    (ds_invalid / "Broken_Suite.json").write_text(
        json.dumps(
            {
                "displayName": "Broken Suite",
                "notAProtoField": 123,
            }
        ),
        encoding="utf-8",
    )

    disc = Discovery(tmp_path, tmp_path / "evals")
    assert set(disc.discover_evaluation_expectations()) == {
        "Empathy_Check",
        "Bad_Check",
    }
    assert set(disc.discover_evaluation_datasets()) == {
        "Smoke_Suite",
        "Broken_Suite",
    }

    registry = build_registry()
    cfg = LintConfig()
    ctx = build_context(tmp_path, cfg, disc)
    report = LintReport()
    run_rules(
        registry,
        cfg,
        ctx,
        disc,
        report,
        specific_rules={"V007", "V008", "S014"},
    )

    by_rule = {(Path(r.file).name, r.rule_id) for r in report.results}
    assert ("Bad_Check", "V007") in by_rule
    assert ("Broken_Suite", "V008") in by_rule
    assert ("evaluation_expectations", "S014") in by_rule
    assert ("evaluation_datasets", "S014") in by_rule
    assert ("Empathy_Check", "V007") not in by_rule
    assert ("Smoke_Suite", "V008") not in by_rule


def test_discover_evaluation_expectations_scans_camel_case_dir(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.json").write_text(
        json.dumps({"name": "demo", "displayName": "Demo"}), encoding="utf-8"
    )
    exp_dir = tmp_path / "evaluationExpectations" / "my_expectation"
    exp_dir.mkdir(parents=True)
    (exp_dir / "my_expectation.json").write_text(
        json.dumps({"displayName": "my_expectation", "unknownField": 1}),
        encoding="utf-8",
    )

    disc = Discovery(tmp_path, tmp_path / "evaluations")
    assert disc.discover_evaluation_expectations() == {
        "my_expectation": exp_dir
    }

    cfg = LintConfig(app_dir=".")
    ctx = build_context(tmp_path, cfg, disc)
    report = LintReport()
    run_rules(
        build_registry(),
        cfg,
        ctx,
        disc,
        report,
        specific_rules={"V007"},
    )
    assert any(r.rule_id == "V007" for r in report.results)


def test_yaml_agent_toolset_discovery_and_catalog_build_context(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.yaml").write_text(
        "name: demo\n"
        "displayName: Demo\n"
        "modelSettings:\n"
        "  model: gemini-2.5-flash\n"
        "variableDeclarations:\n"
        "  - name: customer_id\n"
        "    schema:\n"
        "      type: STRING\n",
        encoding="utf-8",
    )

    root_dir = tmp_path / "agents" / "root_agent"
    root_dir.mkdir(parents=True)
    (root_dir / "root_agent.yaml").write_text(
        "displayName: Root Agent\n"
        "modelSettings:\n"
        "  model: gemini-2.5-pro\n"
        "childAgents:\n"
        "  - Child Agent\n"
        "tools:\n"
        "  - end_session\n",
        encoding="utf-8",
    )
    (root_dir / "instruction.txt").write_text("Route user.", encoding="utf-8")

    child_dir = tmp_path / "agents" / "child_agent"
    child_dir.mkdir(parents=True)
    (child_dir / "child_agent.yml").write_text(
        "displayName: Child Agent\n",
        encoding="utf-8",
    )
    (child_dir / "instruction.txt").write_text("Help user.", encoding="utf-8")

    ts_dir = tmp_path / "toolsets" / "orders_api"
    (ts_dir / "open_api_toolset").mkdir(parents=True)
    (ts_dir / "orders_api.yml").write_text(
        "displayName: orders_api\n"
        "openApiToolset:\n"
        "  openApiSchema: toolsets/orders_api/open_api_toolset/"
        "open_api_schema.yml\n",
        encoding="utf-8",
    )
    (ts_dir / "open_api_toolset" / "open_api_schema.yml").write_text(
        "openapi: 3.0.0\n"
        "paths:\n"
        "  /orders:\n"
        "    get:\n"
        "      operationId: listOrders\n",
        encoding="utf-8",
    )

    disc = Discovery(tmp_path, tmp_path / "evaluations")
    assert set(disc.discover_agent_configs().keys()) == {
        "root_agent",
        "child_agent",
    }
    assert disc.discover_agent_models() == {"root_agent": "gemini-2.5-pro"}
    ts_res = get_toolset_tools(tmp_path, "orders_api")
    assert ts_res.tools == ["orders_api_listOrders"]

    ctx = build_context(tmp_path, LintConfig(app_dir="."), disc)
    assert ctx.app_config is not None
    assert ctx.app_config["displayName"] == "Demo"
    assert ctx.get_variable_schema() == {"customer_id": {"type": "STRING"}}
    assert ctx.agent_models == {"root_agent": "gemini-2.5-pro"}
    assert ctx.agent_to_parents["child_agent"] == {"root_agent"}
    assert "orders_api" in ctx.known_resource_names("toolsets")
    cfg_data, cfg_path = ctx.get_resource_config("agents", root_dir)
    assert cfg_path == root_dir / "root_agent.yaml"
    assert cfg_data is not None
    assert cfg_data["displayName"] == "Root Agent"
