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

"""Tests for default native Platform Milestone Scenarios in cxas-agent-foundry."""

import importlib.util
import pathlib
import sys
from unittest.mock import MagicMock, patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPTS_DIR = (
    REPO_ROOT / ".agents" / "skills" / "cxas-agent-foundry" / "scripts"
)


def _load_script(name: str, tmp_path: pathlib.Path, monkeypatch):
    (tmp_path / "gecx-config.json").write_text(
        '{"gcp_project_id": "p", "location": "us", "deployed_app_id": "a", "modality": "text"}',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    if "config" in sys.modules:
        sys.modules["config"]._project_dir = None
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_run_evals_defaults_to_platform_sims(tmp_path, monkeypatch):
    mod = _load_script("run-evals", tmp_path, monkeypatch)
    fake_cfg = {
        "project": "p",
        "location": "us",
        "app_id": "a",
        "app_name_short": "demo",
        "default_channel": "text",
        "modality": "text",
        "app_resource": "projects/p/locations/us/apps/a",
    }
    mock_report = MagicMock()
    with (
        patch.object(mod, "load_config", return_value=fake_cfg),
        patch(
            "cxas_scrapi.utils.reporting.generate_combined_report_from_dir",
            mock_report,
        ),
        patch.object(sys, "argv", ["run-evals.py"]),
    ):
        mod.main()

    assert mock_report.call_args.kwargs["platform_sims"] is True


def test_run_evals_local_sims_flag_disables_platform_sims(
    tmp_path, monkeypatch
):
    mod = _load_script("run-evals", tmp_path, monkeypatch)
    fake_cfg = {
        "project": "p",
        "location": "us",
        "app_id": "a",
        "app_name_short": "demo",
        "default_channel": "text",
        "modality": "text",
        "app_resource": "projects/p/locations/us/apps/a",
    }
    mock_report = MagicMock()
    with (
        patch.object(mod, "load_config", return_value=fake_cfg),
        patch(
            "cxas_scrapi.utils.reporting.generate_combined_report_from_dir",
            mock_report,
        ),
        patch.object(sys, "argv", ["run-evals.py", "--local-sims"]),
    ):
        mod.main()

    assert mock_report.call_args.kwargs["platform_sims"] is False


def test_run_and_report_forwards_local_sims_only_when_set(
    tmp_path, monkeypatch
):
    mod = _load_script("run-and-report", tmp_path, monkeypatch)
    recorded_cmds = []

    def _fake_run(cmd, description, dry_run=False):
        recorded_cmds.append(cmd)
        m = MagicMock()
        m.returncode = 0
        return m

    with (
        patch.object(mod, "_run", side_effect=_fake_run),
        patch.object(mod, "_ensure_eval_reports_dir"),
        patch.object(
            sys,
            "argv",
            ["run-and-report.py", "--message", "test", "--dry-run"],
        ),
    ):
        mod.main()

    eval_cmds = [c for c in recorded_cmds if any("run-evals.py" in a for a in c)]
    assert len(eval_cmds) == 1
    assert "--local-sims" not in eval_cmds[0]

    recorded_cmds.clear()
    with (
        patch.object(mod, "_run", side_effect=_fake_run),
        patch.object(mod, "_ensure_eval_reports_dir"),
        patch.object(
            sys,
            "argv",
            [
                "run-and-report.py",
                "--message",
                "test",
                "--dry-run",
                "--local-sims",
            ],
        ),
    ):
        mod.main()

    eval_cmds = [c for c in recorded_cmds if any("run-evals.py" in a for a in c)]
    assert len(eval_cmds) == 1
    assert "--local-sims" in eval_cmds[0]


def test_scrapi_sim_runner_defaults_to_run_on_platform(tmp_path, monkeypatch):
    mod = _load_script("scrapi-sim-runner", tmp_path, monkeypatch)
    mock_sim = MagicMock()
    mock_sim.run_simulations.return_value = [
        {"name": "case1", "passed": True, "status": "PASS"}
    ]
    fake_templates = {
        "case1": {
            "name": "case1",
            "tags": ["P0"],
            "steps": [{"goal": "Say hi", "success_criteria": "Greeted"}],
            "expectations": [],
            "session_parameters": {},
        }
    }
    args = MagicMock(
        eval=["case1"],
        priority=None,
        tag=None,
        channel="text",
        model=None,
        sim_user_model=None,
        eval_model=None,
        runs=1,
        parallel=1,
        verbose=False,
        use_tool_fakes=False,
        expectations_only=False,
        capture_agent_audio=False,
        gcs_report_path=None,
        deployment_id=None,
        background_noise=None,
        bg_noise_snr=None,
        bg_noise_level=None,
        burst_noise_files=None,
        burst_noise_snr=None,
        burst_noise_level=None,
        local_sims=False,
    )
    with (
        patch.object(mod, "load_yaml", return_value={"evals": []}),
        patch.object(
            mod, "get_app_name", return_value="projects/p/locations/us/apps/a"
        ),
        patch.object(mod, "load_sim_templates", return_value=fake_templates),
        patch.object(mod, "EnhancedSimRunner", return_value=mock_sim),
        patch.object(mod, "generate_html_report"),
        patch("builtins.open", MagicMock()),
        patch("os.makedirs"),
    ):
        mod.cmd_run(args)

    assert mock_sim.run_simulations.call_args.kwargs["run_on_platform"] is True

    args.local_sims = True
    with (
        patch.object(mod, "load_yaml", return_value={"evals": []}),
        patch.object(
            mod, "get_app_name", return_value="projects/p/locations/us/apps/a"
        ),
        patch.object(mod, "load_sim_templates", return_value=fake_templates),
        patch.object(mod, "EnhancedSimRunner", return_value=mock_sim),
        patch.object(mod, "generate_html_report"),
        patch("builtins.open", MagicMock()),
        patch("os.makedirs"),
    ):
        mod.cmd_run(args)

    assert mock_sim.run_simulations.call_args.kwargs["run_on_platform"] is False
