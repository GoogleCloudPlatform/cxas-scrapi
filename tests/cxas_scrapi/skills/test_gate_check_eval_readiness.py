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

"""Tests for Gate 7 (Production-Readiness Evaluation Gate) in gate-check.py."""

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


def _load_gate_check(tmp_path: pathlib.Path, monkeypatch):
    (tmp_path / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "p",
                "location": "us",
                "deployed_app_id": "a",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    if "config" in sys.modules:
        sys.modules["config"]._project_dir = None
    path = SCRIPTS_DIR / "gate-check.py"
    spec = importlib.util.spec_from_file_location("gate_check", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gate7_skipped_by_default(tmp_path, monkeypatch):
    mod = _load_gate_check(tmp_path, monkeypatch)
    res = mod.gate7_eval_readiness(
        {"_project_dir": str(tmp_path)},
        "projects/p/locations/us/apps/a",
        enabled=False,
    )
    assert res.skipped is True


def test_gate7_passes_when_thresholds_met(tmp_path, monkeypatch):
    mod = _load_gate_check(tmp_path, monkeypatch)
    summary = tmp_path / "summary.json"
    summary.write_text(
        json.dumps(
            {
                "golden_pass_rate": 0.95,
                "sim_pass_rate": 0.90,
                "hallucination_failures": 0,
            }
        ),
        encoding="utf-8",
    )
    fake_app = types.App(name="projects/p/locations/us/apps/a")
    fake_app.evaluation_metrics_thresholds.golden_hallucination_metric_behavior = 2
    fake_app.evaluation_metrics_thresholds.scenario_hallucination_metric_behavior = 2
    fake_app.evaluation_metrics_thresholds.golden_evaluation_metrics_thresholds.turn_level_metrics_thresholds.overall_tool_invocation_correctness_threshold = 1.0

    mock_apps = MagicMock()
    mock_apps.get_app.return_value = fake_app
    with patch("cxas_scrapi.core.apps.Apps", return_value=mock_apps):
        res = mod.gate7_eval_readiness(
            {"_project_dir": str(tmp_path)},
            "projects/p/locations/us/apps/a",
            enabled=True,
            eval_summary_path=str(summary),
            require_hallucination_enabled=True,
            min_tool_invocation_threshold=0.95,
        )

    assert res.passed is True
    assert res.findings == []


def test_gate7_fails_on_pass_rate_and_hallucinations(tmp_path, monkeypatch):
    mod = _load_gate_check(tmp_path, monkeypatch)
    summary = tmp_path / "summary.json"
    summary.write_text(
        json.dumps(
            {
                "golden_pass_rate": 0.70,
                "sim_pass_rate": 0.60,
                "hallucination_failures": 2,
            }
        ),
        encoding="utf-8",
    )
    res = mod.gate7_eval_readiness(
        {"_project_dir": str(tmp_path)},
        "projects/p/locations/us/apps/a",
        enabled=True,
        eval_summary_path=str(summary),
    )
    assert res.passed is False
    checks = {f["check"] for f in res.findings}
    assert checks == {
        "min_golden_pass_rate",
        "min_sim_pass_rate",
        "max_hallucination_failures",
    }
