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
"""Unit tests for foundry scripts' shared config.py and --target CLI wiring."""

from __future__ import annotations

import argparse
import builtins
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
FOUNDRY_SCRIPTS_DIR = (
    REPO_ROOT / ".agents" / "skills" / "cxas-agent-foundry" / "scripts"
)
CONFIG_PY = FOUNDRY_SCRIPTS_DIR / "config.py"


def _load_foundry_config_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "foundry_config_test_mod", CONFIG_PY
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setup_project(
    tmp_path: Path,
    gecx_config: dict[str, Any],
    targets: dict[str, dict[str, Any]] | None = None,
) -> Path:
    (tmp_path / ".agents").mkdir(exist_ok=True)
    proj = tmp_path / "myproj"
    proj.mkdir(exist_ok=True)
    (tmp_path / ".active-project").write_text("myproj\n", encoding="utf-8")
    (proj / "gecx-config.json").write_text(
        json.dumps(gecx_config), encoding="utf-8"
    )
    if targets:
        tdir = proj / ".cxas" / "targets"
        tdir.mkdir(parents=True, exist_ok=True)
        for name, data in targets.items():
            (tdir / f"{name}.yml").write_text(
                yaml.safe_dump(data), encoding="utf-8"
            )
    return proj


class TestAddTargetArg:
    def test_flat_parser_accepts_target(self) -> None:
        mod = _load_foundry_config_module()
        parser = argparse.ArgumentParser()
        mod.add_target_arg(parser)
        args = parser.parse_args(["--target", "alice.local"])
        assert args.target == "alice.local"

    def test_subparser_accepts_target_before_or_after_subcommand(self) -> None:
        mod = _load_foundry_config_module()
        parser = argparse.ArgumentParser()
        mod.add_target_arg(parser)
        sub = parser.add_subparsers(dest="command")
        p_run = sub.add_parser("run")
        mod.add_target_arg(p_run, suppress_default=True)

        assert parser.parse_args(["--target", "dev", "run"]).target == "dev"
        assert parser.parse_args(["run", "--target", "qa"]).target == "qa"
        assert parser.parse_args(["run"]).target is None


class TestFormatAndLoadAppName:
    def test_bare_app_id_is_prefixed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "my-proj",
                "location": "us-central1",
                "deployed_app_id": "abc-123",
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        mod = _load_foundry_config_module()
        assert (
            mod.load_app_name()
            == "projects/my-proj/locations/us-central1/apps/abc-123"
        )

    def test_full_resource_name_not_double_prefixed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        full_name = "projects/my-proj/locations/europe-west2/apps/app-999"
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "my-proj",
                "location": "us",
                "deployed_app_id": full_name,
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        mod = _load_foundry_config_module()
        assert mod.load_app_name() == full_name

    def test_full_resource_name_from_target_override_not_double_prefixed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        full_name = "projects/sandbox-p/locations/europe-west2/apps/sandbox-a"
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "base-a",
            },
            targets={
                "sandbox": {
                    "target": {
                        "project_id": "sandbox-p",
                        "location": "europe-west2",
                        "app_id": full_name,
                    }
                }
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py", "--target", "sandbox"])

        mod = _load_foundry_config_module()
        assert mod.load_app_name() == full_name

    def test_run_evals_load_config_handles_full_resource_name_without_project_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        full_name = "projects/full-proj/locations/europe-west2/apps/app-42"
        _setup_project(
            tmp_path,
            {
                "deployed_app_id": full_name,
                "modality": "text",
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["run-evals.py"])

        config_mod = _load_foundry_config_module()
        monkeypatch.setitem(sys.modules, "config", config_mod)

        spec = importlib.util.spec_from_file_location(
            "foundry_run_evals_test_mod", FOUNDRY_SCRIPTS_DIR / "run-evals.py"
        )
        assert spec is not None
        assert spec.loader is not None
        run_evals_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run_evals_mod)

        cfg = run_evals_mod.load_config()
        assert cfg["project"] == "full-proj"
        assert cfg["app_resource"] == full_name


class TestTargetResolutionAndFailClosedImportError:
    def test_cli_target_flag_resolves_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "base-a",
            },
            targets={
                "dev": {
                    "target": {
                        "project_id": "dev-p",
                        "location": "us-central1",
                        "app_id": "dev-a",
                    }
                }
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py", "--target=dev"])

        mod = _load_foundry_config_module()
        cfg = mod.load_config()
        assert cfg["gcp_project_id"] == "dev-p"
        assert cfg["deployed_app_id"] == "dev-a"
        assert cfg["_target"] == "dev"

    @pytest.mark.parametrize("mode", ["cli_arg", "env_var", "param"])
    def test_import_error_fails_closed_when_target_requested(
        self,
        mode: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "base-a",
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        if mode == "cli_arg":
            monkeypatch.setattr(sys, "argv", ["script.py", "--target", "dev"])
        elif mode == "env_var":
            monkeypatch.setenv("CXAS_TARGET", "dev")

        real_import = builtins.__import__

        def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.startswith("cxas_scrapi"):
                raise ImportError("simulated missing cxas_scrapi")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        mod = _load_foundry_config_module()

        target_arg = "dev" if mode == "param" else None
        with pytest.raises(SystemExit) as exc_info:
            mod.load_config(target=target_arg)

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "target 'dev'" in err
        assert "profile" not in err.lower()

    def test_import_error_allowed_when_no_target_requested(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "base-a",
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        real_import = builtins.__import__

        def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.startswith("cxas_scrapi"):
                raise ImportError("simulated missing cxas_scrapi")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        mod = _load_foundry_config_module()
        cfg = mod.load_config()
        assert cfg["gcp_project_id"] == "base-p"
        assert cfg["deployed_app_id"] == "base-a"


@pytest.mark.parametrize(
    "script_name",
    [
        "app-thresholds.py",
        "bootstrap-evals.py",
        "capture-golden-transcripts.py",
        "gate-check.py",
        "generate-iteration-report.py",
        "inspect-app.py",
        "run-and-report.py",
        "run-evals.py",
        "scrapi-eval-runner.py",
        "scrapi-sim-runner.py",
        "sync-callbacks.py",
        "triage-results.py",
    ],
)
def test_foundry_scripts_advertise_target_flag(
    script_name: str, tmp_path: Path
) -> None:
    """Every target-aware foundry script exposes --target in --help."""
    _setup_project(
        tmp_path,
        {
            "gcp_project_id": "p",
            "location": "us",
            "deployed_app_id": "a",
        },
    )
    proc = subprocess.run(
        [sys.executable, str(FOUNDRY_SCRIPTS_DIR / script_name), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{script_name} --help failed: {proc.stderr}"
    assert "--target" in proc.stdout


def test_gate_check_scrubs_cxas_target_and_parses_full_resource_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gate1_pull_lint_push scrubs CXAS_TARGET and parses project/location from app_name."""
    monkeypatch.syspath_prepend(str(FOUNDRY_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(
        "foundry_gate_check_test", FOUNDRY_SCRIPTS_DIR / "gate-check.py"
    )
    assert spec is not None
    assert spec.loader is not None
    gate_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate_mod)

    monkeypatch.setenv("CXAS_TARGET", "dev")
    seen: list[tuple[list[str], dict[str, str]]] = []

    def _fake_run(
        cmd: list[str],
        env: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), dict(env or {})))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(gate_mod.subprocess, "run", _fake_run)
    res = gate_mod.gate1_pull_lint_push(
        {"_project_dir": str(tmp_path), "app_dir": "cxas_app"},
        "projects/proj-full/locations/eu/apps/app-1",
        skip_push=False,
    )
    assert res.passed is True
    assert len(seen) >= 3
    for _cmd, env in seen:
        assert "CXAS_TARGET" not in env
        assert env.get("GOOGLE_CLOUD_PROJECT") == "proj-full"
    assert "--project-id" in seen[0][0]
    assert "proj-full" in seen[0][0]
    assert "eu" in seen[0][0]
