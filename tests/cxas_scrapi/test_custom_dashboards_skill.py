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

"""Unit tests for `.agents/skills/cxas-custom-dashboards`."""

from __future__ import annotations

import importlib.util
import json
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

from pathlib import Path as _Path

REPO_ROOT = _Path(__file__).resolve().parent.parent.parent
SKILL_DIR = REPO_ROOT / ".agents" / "skills" / "cxas-custom-dashboards"
SCRIPTS_DIR = SKILL_DIR / "scripts"
EXAMPLES_DIR = SKILL_DIR / "examples"


def _load_module(name: str, file_path: _Path) -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, str(file_path))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


discover_mod = _load_module(
    "cidb_discover", SCRIPTS_DIR / "discover_insights_corpus.py"
)
dash_mod = _load_module(
    "cidb_sync_dashboards", SCRIPTS_DIR / "sync_dashboards.py"
)
label_mod = _load_module(
    "cidb_sync_labeling", SCRIPTS_DIR / "sync_labeling_rules.py"
)


def _minimal_dashboard(
    dash_id: str = "ops-overview",
    sql: str = "SELECT COUNT(1) AS total FROM {INSIGHT_DASH_VIEW} AS t",
    vis_type: str = "SCORE_CARD",
    chart_spec: dict[str, Any] | None = None,
    width: int = 4,
    height: int = 2,
    tab_date_range: dict[str, Any] | None = None,
    top_date_range: dict[str, Any] | None = None,
    top_filter: str | None = None,
    description: str | None = "Ops dashboard",
) -> dict[str, Any]:
    spec = chart_spec or {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "data": {"values": []},
        "mark": "text",
        "encoding": {"text": {"field": "total", "type": "quantitative"}},
    }
    tab: dict[str, Any] = {
        "display_name": "Overview",
        "widgets": [
            {
                "chart": {
                    "display_name": "Total Calls",
                    "chart_visualization_type": vis_type,
                    "width": width,
                    "height": height,
                    "data_source": {
                        "generative_insights": {
                            "sql_query": sql,
                            "chart_spec": spec,
                        }
                    },
                }
            }
        ],
    }
    if tab_date_range is not None:
        tab["date_range"] = tab_date_range
    dash: dict[str, Any] = {
        "dashboard_id": dash_id,
        "display_name": "Operations Overview",
        "root_container": {
            "display_name": "Root",
            "widgets": [{"container": tab}],
        },
    }
    if description is not None:
        dash["description"] = description
    if top_date_range is not None:
        dash["date_range"] = top_date_range
    if top_filter is not None:
        dash["filter"] = top_filter
    return {
        "version": "1.0",
        "project_id": "demo-project-123",
        "location": "us",
        "dashboards": [dash],
    }


def test_shipped_examples_validate_cleanly() -> None:
    for fname in (
        "dashboards_standard.example.yaml",
        "dashboards_executive_bento.example.yaml",
    ):
        data = yaml.safe_load(
            (EXAMPLES_DIR / fname).read_text(encoding="utf-8")
        )
        errors, warnings = dash_mod.validate_dashboards_dict(data)
        assert errors == [], f"{fname} errors: {errors}"
        assert warnings == [], f"{fname} warnings: {warnings}"

    label_data = yaml.safe_load(
        (EXAMPLES_DIR / "labeling_rules.example.yaml").read_text(
            encoding="utf-8"
        )
    )
    l_errors, _ = label_mod.validate_labeling_dict(label_data)
    assert l_errors == []


def test_dashboard_validation_catches_api_and_vegalite_contracts() -> None:
    bad_id = _minimal_dashboard(dash_id="invalid_underscore")
    errs, _ = dash_mod.validate_dashboards_dict(bad_id)
    assert any("invalid dashboard_id" in e for e in errs)

    bad_table_mark = _minimal_dashboard(
        vis_type="TABLE",
        chart_spec={
            "mark": "table",
            "encoding": {"col1": {"field": "total", "type": "quantitative"}},
        },
    )
    errs, _ = dash_mod.validate_dashboards_dict(bad_table_mark)
    assert any("TABLE chart must use Vega-Lite" in e for e in errs)

    bad_table_type = _minimal_dashboard(
        vis_type="TABLE",
        chart_spec={
            "mark": "text",
            "encoding": {"col1": {"field": "total"}},
        },
    )
    errs, _ = dash_mod.validate_dashboards_dict(bad_table_type)
    assert any("must declare 'type'" in e for e in errs)

    bad_layer_type_and_params = _minimal_dashboard(
        chart_spec={
            "params": [{"name": "sel", "select": {"type": "point"}}],
            "layer": [
                {
                    "mark": "text",
                    "encoding": {"text": {"field": "total"}},
                }
            ],
        },
        height=2,
    )
    errs, _ = dash_mod.validate_dashboards_dict(bad_layer_type_and_params)
    assert any("child layer" in e for e in errs)
    assert any("must declare 'type'" in e for e in errs)


def test_dashboard_validation_sql_and_layout_checks() -> None:
    backtick_sql = _minimal_dashboard(
        sql="SELECT COUNT(1) AS total FROM `{INSIGHT_DASH_VIEW}` AS t"
    )
    errs, _ = dash_mod.validate_dashboards_dict(backtick_sql)
    assert any("without backticks" in e for e in errs)

    literal_sql = _minimal_dashboard(
        sql=(
            "SELECT 'Query {INSIGHT_DASH_VIEW} directly' AS note "
            "FROM {INSIGHT_DASH_VIEW} AS t"
        )
    )
    errs, _ = dash_mod.validate_dashboards_dict(literal_sql)
    assert any("string literal" in e for e in errs)

    reserved_cte = _minimal_dashboard(
        sql=(
            "WITH rows AS (SELECT 1 AS total FROM {INSIGHT_DASH_VIEW} AS t) "
            "SELECT total FROM rows"
        )
    )
    errs, _ = dash_mod.validate_dashboards_dict(reserved_cte)
    assert any("reserved BigQuery CTE aliases" in e for e in errs)

    warn_case = _minimal_dashboard(
        sql=(
            "SELECT COUNTIF(td.tool_succeeded) AS ok "
            "FROM {INSIGHT_DASH_VIEW} AS t, "
            "UNNEST(t.dialogflow_interaction_data) d, "
            "UNNEST(d.tool_data) td"
        ),
        width=12,
        height=1,
        chart_spec={
            "layer": [
                {
                    "mark": "text",
                    "encoding": {
                        "text": {"field": "ok", "type": "quantitative"}
                    },
                }
            ]
        },
        top_date_range={"relative": {"quantity": 30, "unit": "DAY"}},
    )
    errs, warns = dash_mod.validate_dashboards_dict(warn_case)
    assert errs == []
    assert any("8-column" in w for w in warns)
    assert any("height=1" in w for w in warns)
    assert any("tool_succeeded" in w for w in warns)
    assert any("date_range" in w for w in warns)

    # Em dashes in external dashboards do not fail validation.
    em_dash_ok = _minimal_dashboard(description="Overview \u2014 Q4")
    errs, _ = dash_mod.validate_dashboards_dict(em_dash_ok)
    assert errs == []


def test_dashboard_propagation_diff_and_pull_roundtrip() -> None:
    local = _minimal_dashboard(
        top_date_range={"relative": {"quantity": 14, "unit": "DAY"}},
        top_filter='medium = "CHAT"',
        description="",
    )
    dash_id, payload = dash_mod.yaml_dashboard_to_api_payload(
        local["dashboards"][0]
    )
    assert dash_id == "ops-overview"
    tab = payload["rootContainer"]["widgets"][0]["container"]
    assert tab["dateRangeConfig"] == {
        "relativeDateRange": {"quantity": 14, "unit": "DAY"}
    }
    assert tab["filter"] == 'medium = "CHAT"'

    # Remote matches rootContainer, differs only by remote description and
    # unsupported top-level filter/dateRangeConfig.
    remote = [
        {
            "name": "projects/demo-project-123/locations/us/dashboards/ops-overview",
            "displayName": "Operations Overview",
            "description": "Old description",
            "filter": 'medium = "PHONE_CALL"',
            "dateRangeConfig": {
                "relativeDateRange": {"quantity": "7", "unit": "DAY"}
            },
            "rootContainer": payload["rootContainer"],
        }
    ]
    diff = dash_mod.diff_dashboards(local, remote)
    assert len(diff["to_update"]) == 1
    _, upd_payload, mask, _ = diff["to_update"][0]
    assert mask == ["description"]
    assert upd_payload["description"] == ""

    exported = dash_mod._api_to_yaml_dict(remote, "demo-project-123", "us")
    errs, _ = dash_mod.validate_dashboards_dict(exported)
    assert errs == []
    pulled_dash = exported["dashboards"][0]
    assert pulled_dash["date_range"] == {
        "relative": {"quantity": 7, "unit": "DAY"}
    }
    pulled_tab = pulled_dash["root_container"]["widgets"][0]["container"]
    assert pulled_tab["date_range"] == {
        "relative": {"quantity": 14, "unit": "DAY"}
    }


def test_cmd_verify_checks_encoding_fields_and_transform_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dash_file = tmp_path / "dashboards.yaml"
    good_spec = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "data": {"values": []},
        "transform": [
            {"fold": ["p50", "p95"], "as": ["q", "ms"]},
            {"calculate": "datum.ms + ' ms'", "as": "ms_lbl"},
            {"joinaggregate": [{"op": "max", "field": "ms", "as": "max_ms"}]},
        ],
        "layer": [
            {
                "mark": "text",
                "encoding": {
                    "text": {"field": "ms_lbl", "type": "nominal"},
                    "color": {"field": "q", "type": "nominal"},
                    "x": {"field": "max_ms", "type": "quantitative"},
                },
            }
        ],
    }
    bad_spec = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "data": {"values": []},
        "mark": "text",
        "encoding": {"text": {"field": "missing_col", "type": "quantitative"}},
    }

    yaml_data = _minimal_dashboard(
        tab_date_range={"relative": {"quantity": 7, "unit": "DAY"}},
        chart_spec=good_spec,
    )
    yaml_data["dashboards"][0]["root_container"]["widgets"][0]["container"][
        "widgets"
    ].append(
        {
            "chart": {
                "display_name": "Broken Chart",
                "chart_visualization_type": "SCORE_CARD",
                "width": 2,
                "height": 2,
                "data_source": {
                    "generative_insights": {
                        "sql_query": (
                            "SELECT 10 AS p50 FROM {INSIGHT_DASH_VIEW} AS t"
                        ),
                        "chart_spec": bad_spec,
                    }
                },
            }
        }
    )
    dash_file.write_text(yaml.safe_dump(yaml_data), encoding="utf-8")

    class FakeClient:
        def __init__(self, project_id: str, location: str = "us") -> None:
            self.parent = f"projects/{project_id}/locations/{location}"

        def run_generative_insights(
            self,
            sql_query: str,
            chart_spec: dict[str, Any] | None = None,
            filter_str: str | None = None,
        ) -> dict[str, Any]:
            if "missing_col" in str(chart_spec):
                rows = [{"p50": 10}]
            else:
                rows = [{"p50": 100, "p95": 250}]
            return {
                "done": True,
                "response": {
                    "generativeResponses": [
                        {"chartSpec": {"data": {"values": rows}}}
                    ]
                },
            }

    monkeypatch.setattr(dash_mod, "InsightsClient", FakeClient)
    args = SimpleNamespace(
        file=str(dash_file),
        project_id="demo-project-123",
        location="us",
        dashboard_id=None,
        chart=None,
        last_days=7,
        no_date_filter=False,
        allow_empty=False,
        allow_conversations_table=False,
        filter=None,
    )
    # Second chart misses 'missing_col', so exit code is 1 while chart 1
    # passes transform alias recognition.
    assert dash_mod.cmd_verify(args) == 1

    # Remove broken chart and verify exit code is 0.
    del yaml_data["dashboards"][0]["root_container"]["widgets"][0]["container"][
        "widgets"
    ][1]
    dash_file.write_text(yaml.safe_dump(yaml_data), encoding="utf-8")
    assert dash_mod.cmd_verify(args) == 0


def test_labeling_validation_cel_helpers_and_system_types() -> None:
    bad_helpers = {
        "version": "1.0",
        "project_id": "demo-project-123",
        "location": "us",
        "auto_labeling_rules": [
            {
                "rule_id": "bad_rule",
                "label_key": "bad_key",
                "conditions": [
                    {
                        "condition": "containsSubAgent(conversation, 'x')",
                        "value": "'yes'",
                    }
                ],
            },
            {
                "rule_id": "legacy_helper",
                "label_key": "legacy_key",
                "conditions": [
                    {
                        "condition": "hasCallerSentiment(conversation, 'NEGATIVE')",
                        "value": "'neg'",
                    }
                ],
            },
        ],
    }
    errs, _ = label_mod.validate_labeling_dict(bad_helpers)
    assert len(errs) == 2

    system_and_rollout = {
        "version": "1.0",
        "project_id": "demo-project-123",
        "location": "us",
        "auto_labeling_rules": [
            {
                "rule_id": "sys_rule",
                "label_key": "sessionContained",
                "label_key_type": "LABEL_KEY_TYPE_SYSTEM",
                "conditions": [
                    {
                        "condition": "get_last_session_param('tier') != ''",
                        "value": "get_session_params('tier')",
                    },
                    {"condition": "", "value": "'none'"},
                ],
            }
        ],
        "correlation_config": {
            "full_conversation_config": {
                "correlation_rules": [
                    {
                        "rule_id": "corr_join",
                        "active": True,
                        "join_key_expression": "get_session_params('corr_id')",
                    }
                ]
            }
        },
    }
    errs, warns = label_mod.validate_labeling_dict(system_and_rollout)
    assert errs == []
    assert any("get_last_session_param" in w for w in warns)


def test_labeling_diff_minimal_mask_test_and_backfill() -> None:
    local_data = {
        "version": "1.0",
        "project_id": "demo-project-123",
        "location": "us",
        "auto_labeling_rules": [
            {
                # Omit rule_id to verify unique labelKey fallback matching.
                "label_key": "customer_tier",
                "display_name": "Customer Tier",
                "active": True,
                "conditions": [
                    {
                        "condition": "get_session_params('customer_tier') != ''",
                        "value": "get_session_params('customer_tier')",
                    },
                    {"condition": "", "value": "'standard'"},
                ],
            }
        ],
    }

    class FakeLabelClient:
        def __init__(self) -> None:
            self.parent = "projects/demo-project-123/locations/us"
            self.updated_masks: list[Any] = []
            self.patched_labels: list[tuple[str, dict[str, str]]] = []

        def list_rules(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": f"{self.parent}/autoLabelingRules/999888777",
                    "displayName": "Customer Tier",
                    "description": "",
                    "active": True,
                    "labelKeyType": "LABEL_KEY_TYPE_CUSTOM",
                    "labelKey": "customer_tier",
                    "conditions": [{"condition": "", "value": "'bronze'"}],
                }
            ]

        def get_correlation_config(self) -> dict[str, Any]:
            return {}

        def update_rule(
            self,
            name: str,
            payload: dict[str, Any],
            update_mask: list[str] | str | None = None,
        ) -> dict[str, Any]:
            self.updated_masks.append(update_mask)
            return {"name": name, "active": payload["active"]}

        def test_rule(
            self, conversation: dict[str, Any], rule: dict[str, Any]
        ) -> dict[str, Any]:
            return {"labelResult": "platinum"}

        def list_conversations(
            self, filter_str: str | None = None, max_conversations: int = 100
        ) -> list[dict[str, Any]]:
            return [{"name": f"{self.parent}/conversations/conv-1"}]

        def get_conversation(self, name: str) -> dict[str, Any]:
            return {
                "name": name,
                "labels": {"existing_key": "keep_me"},
            }

        def patch_conversation_labels(
            self, name: str, labels: dict[str, str]
        ) -> dict[str, Any]:
            self.patched_labels.append((name, labels))
            return {"name": name, "labels": labels}

    client = FakeLabelClient()
    diff = label_mod._compute_diff(local_data, client)
    assert diff["to_create"] == []
    assert len(diff["to_update"]) == 1
    rid, _, _, fields = diff["to_update"][0]
    assert rid == "999888777"
    assert fields == ["conditions"]

    assert label_mod.cmd_push(local_data, client) == 0
    assert client.updated_masks == [["conditions"]]

    assert label_mod.cmd_test(local_data, client, medium="phone") == 0

    assert label_mod.cmd_backfill(local_data, client, dry_run=True) == 0
    assert client.patched_labels == []

    assert label_mod.cmd_backfill(local_data, client, dry_run=False) == 0
    assert client.patched_labels == [
        (
            "projects/demo-project-123/locations/us/conversations/conv-1",
            {"existing_key": "keep_me", "customer_tier": "platinum"},
        )
    ]


def test_discover_corpus_agent_scan_and_recommendations(tmp_path: Path) -> None:
    app_json = tmp_path / "app.json"
    app_json.write_text(
        json.dumps(
            {
                "displayName": "Support_Bot",
                "variableDeclarations": [
                    {
                        "name": "customer_tier",
                        "description": "Tier",
                        "schema": {"type": "STRING", "default": "standard"},
                    },
                    {
                        "name": "retry_count",
                        "description": "Retries",
                        "schema": {"type": "INTEGER", "default": 0},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    scan = discover_mod.scan_agent_dir(tmp_path)
    assert scan["apps_scanned"] == 1
    by_name = {v["name"]: v for v in scan["unique_variables"]}
    assert by_name["customer_tier"]["suppression_risk"] is True
    assert by_name["retry_count"]["non_string_get_session_params_risk"] is True

    tabs = discover_mod._build_recommended_tabs(
        {
            "sampled_conversations": 50,
            "full_sample_qa_scorecards": {
                "conversation_outcome_classification": 50
            },
            "full_sample_tools_seen": {"lookup_order": 20},
            "full_sample_turns_with_e2e_latency": 40,
            "medium_breakdown": {"PHONE_CALL": 10},
            "unbridged_variables": scan["unique_variables"],
        }
    )
    tab_names = [t["tab_name"] for t in tabs]
    assert "Executive Overview" in tab_names
    assert "Quality AI Outcomes & Experience" in tab_names
    assert "Tool Telemetry & Latency SLOs" in tab_names
    assert "Voice, Redaction & Supervisor Health" in tab_names
    assert "Custom Cohorts & Correlation Explorer" in tab_names
