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

"""Tests for app-thresholds.py enum mapping and scenario hallucination config."""

import importlib.util
import json
import pathlib
import sys
from unittest.mock import MagicMock, patch

from google.cloud.ces_v1beta import types

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPTS_DIR = (
    REPO_ROOT / ".agents" / "skills" / "cxas-agent-foundry" / "scripts"
)


def _load_app_thresholds(tmp_path: pathlib.Path, monkeypatch):
    (tmp_path / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "p",
                "location": "us",
                "deployed_app_id": "a",
                "app_name": "demo",
                "app_dir": "cxas_app/",
            }
        ),
        encoding="utf-8",
    )
    app_dir = tmp_path / "cxas_app" / "demo"
    app_dir.mkdir(parents=True)
    (app_dir / "app.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    if "config" in sys.modules:
        sys.modules["config"]._project_dir = None
    path = SCRIPTS_DIR / "app-thresholds.py"
    spec = importlib.util.spec_from_file_location("app_thresholds", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, app_dir / "app.json"


def test_extra_tool_enum_matches_ces_proto(tmp_path, monkeypatch):
    mod, _ = _load_app_thresholds(tmp_path, monkeypatch)
    enum_cls = types.EvaluationMetricsThresholds.ToolMatchingSettings.ExtraToolCallBehavior
    assert mod.EXTRA_TOOL_VALUES["fail"] == int(enum_cls.FAIL)
    assert mod.EXTRA_TOOL_VALUES["deny"] == int(enum_cls.FAIL)
    assert mod.EXTRA_TOOL_VALUES["allow"] == int(enum_cls.ALLOW)
    assert mod.EXTRA_TOOL_VALUES["unspecified"] == int(
        enum_cls.EXTRA_TOOL_CALL_BEHAVIOR_UNSPECIFIED
    )


def test_set_scenario_hallucination_and_extra_tools(tmp_path, monkeypatch):
    mod, app_json = _load_app_thresholds(tmp_path, monkeypatch)
    fake_app = types.App(name="projects/p/locations/us/apps/a")
    fake_apps_client = MagicMock()
    fake_apps_client.get_app.return_value = fake_app

    args = MagicMock(
        similarity=3,
        tool_invocation=1.0,
        tool_param_correctness=0.9,
        extra_tools="allow",
        hallucination="enabled",
        scenario_hallucination="enabled",
    )
    with patch.object(mod, "get_app", return_value=fake_apps_client):
        mod.cmd_set(args)

    t = fake_app.evaluation_metrics_thresholds
    assert int(t.golden_hallucination_metric_behavior) == 2
    assert int(t.scenario_hallucination_metric_behavior) == 2
    assert (
        int(
            t.golden_evaluation_metrics_thresholds.tool_matching_settings.extra_tool_call_behavior
        )
        == 2
    )
    assert (
        abs(
            t.golden_evaluation_metrics_thresholds.expectation_level_metrics_thresholds.tool_invocation_parameter_correctness_threshold
            - 0.9
        )
        < 1e-6
    )

    synced = json.loads(app_json.read_text(encoding="utf-8"))
    et = synced["evaluationMetricsThresholds"]
    assert et["goldenHallucinationMetricBehavior"] == "ENABLED"
    assert et["scenarioHallucinationMetricBehavior"] == "ENABLED"
    assert (
        et["goldenEvaluationMetricsThresholds"]["toolMatchingSettings"][
            "extraToolCallBehavior"
        ]
        == "ALLOW"
    )
    assert (
        et["goldenEvaluationMetricsThresholds"][
            "expectationLevelMetricsThresholds"
        ]["toolInvocationParameterCorrectnessThreshold"]
        == 0.9
    )
