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
"""Unit tests for foundry scripts' shared config.py and --env CLI wiring."""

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
    envs: dict[str, dict[str, Any]] | None = None,
) -> Path:
    (tmp_path / ".agents").mkdir(exist_ok=True)
    proj = tmp_path / "myproj"
    proj.mkdir(exist_ok=True)
    (tmp_path / ".active-project").write_text("myproj\n", encoding="utf-8")
    (proj / "gecx-config.json").write_text(
        json.dumps(gecx_config), encoding="utf-8"
    )
    if envs:
        for name, data in envs.items():
            cfg_path = proj / "envs" / name / "config.yaml"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return proj


class TestAddEnvArg:
    def test_flat_parser_accepts_env(self) -> None:
        mod = _load_foundry_config_module()
        parser = argparse.ArgumentParser()
        mod.add_env_arg(parser)
        args = parser.parse_args(["--env", "alice"])
        assert args.env == "alice"

    def test_subparser_accepts_env_before_or_after_subcommand(self) -> None:
        mod = _load_foundry_config_module()
        parser = argparse.ArgumentParser()
        mod.add_env_arg(parser)
        sub = parser.add_subparsers(dest="command")
        p_run = sub.add_parser("run")
        mod.add_env_arg(p_run, suppress_default=True)

        assert parser.parse_args(["--env", "dev", "run"]).env == "dev"
        assert parser.parse_args(["run", "--env", "qa"]).env == "qa"
        assert parser.parse_args(["run"]).env is None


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
        monkeypatch.delenv("CXAS_ENV", raising=False)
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
        monkeypatch.delenv("CXAS_ENV", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        mod = _load_foundry_config_module()
        assert mod.load_app_name() == full_name

    def test_full_resource_name_from_env_override_not_double_prefixed(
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
            envs={
                "sandbox": {
                    "gcp": {
                        "project_id": "sandbox-p",
                        "location": "europe-west2",
                    },
                    "app_id": full_name,
                }
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_ENV", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        mod = _load_foundry_config_module()
        assert mod.load_app_name(env="sandbox") == full_name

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
        monkeypatch.delenv("CXAS_ENV", raising=False)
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


class TestEnvResolutionAndFailClosedImportError:
    def test_cli_env_flag_resolves_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup_project(
            tmp_path,
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "base-a",
            },
            envs={
                "dev": {
                    "gcp": {
                        "project_id": "dev-p",
                        "location": "us-central1",
                    },
                    "app_id": "dev-a",
                }
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_ENV", raising=False)
        # Verify raw sys.argv (e.g. a --message value containing "--env=prod")
        # is NOT scraped by load_config() when explicit env= is passed.
        monkeypatch.setattr(
            sys,
            "argv",
            ["script.py", "--message", "--env=nonexistent", "--env=dev"],
        )

        mod = _load_foundry_config_module()
        cfg = mod.load_config(env="dev")
        assert cfg["gcp_project_id"] == "dev-p"
        assert cfg["deployed_app_id"] == "dev-a"
        assert cfg["_env"] == "dev"

        # Without explicit env= or CXAS_ENV, raw sys.argv is ignored.
        cfg_base = mod.load_config()
        assert cfg_base["gcp_project_id"] == "base-p"
        assert cfg_base["deployed_app_id"] == "base-a"

    @pytest.mark.parametrize("mode", ["env_var", "param"])
    def test_import_error_fails_closed_when_env_requested(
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
        monkeypatch.delenv("CXAS_ENV", raising=False)
        monkeypatch.setattr(sys, "argv", ["script.py"])

        if mode == "env_var":
            monkeypatch.setenv("CXAS_ENV", "dev")

        real_import = builtins.__import__

        def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.startswith("cxas_scrapi"):
                raise ImportError("simulated missing cxas_scrapi")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        mod = _load_foundry_config_module()

        env_arg = "dev" if mode == "param" else None
        with pytest.raises(SystemExit) as exc_info:
            mod.load_config(env=env_arg)

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "env 'dev'" in err
        assert "profile" not in err.lower()

    def test_import_error_allowed_when_no_env_requested(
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
        monkeypatch.delenv("CXAS_ENV", raising=False)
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
def test_foundry_scripts_advertise_env_flag(
    script_name: str, tmp_path: Path
) -> None:
    """Every env-aware foundry script exposes --env in --help."""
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
    assert "--env" in proc.stdout


def test_gate_check_scrubs_cxas_env_and_parses_full_resource_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gate1_pull_lint_push scrubs CXAS_ENV and parses project/location from app_name."""
    monkeypatch.syspath_prepend(str(FOUNDRY_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(
        "foundry_gate_check_test", FOUNDRY_SCRIPTS_DIR / "gate-check.py"
    )
    assert spec is not None
    assert spec.loader is not None
    gate_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate_mod)

    monkeypatch.setenv("CXAS_ENV", "dev")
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
        assert "CXAS_ENV" not in env
        assert env.get("GOOGLE_CLOUD_PROJECT") == "proj-full"
    assert "--project-id" in seen[0][0]
    assert "proj-full" in seen[0][0]
    assert "eu" in seen[0][0]


def test_gate_check_enforces_protected_env_and_forwards_env_and_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """gate-check.py enforces protected: true, forwards --env/--env-file, and scrubs CXAS_ENV."""
    proj = _setup_project(
        tmp_path,
        {
            "gcp_project_id": "base-p",
            "location": "us",
            "deployed_app_id": "base-a",
            "app_dir": "src/agent",
        },
        envs={
            "prod": {
                "protected": True,
                "locked": True,
                "gcp": {"project_id": "prod-p", "location": "europe-west2"},
                "app_id": "prod-a",
                "app_dir": "src/agent",
            }
        },
    )
    (proj / "src" / "agent").mkdir(parents=True)
    prod_env_file = proj / "envs" / "prod" / "environment.json"
    prod_env_file.write_text('{"app": {}}\n', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)
    monkeypatch.setenv("CXAS_ENV", "prod")
    monkeypatch.syspath_prepend(str(FOUNDRY_SCRIPTS_DIR))

    config_mod = _load_foundry_config_module()
    monkeypatch.setitem(sys.modules, "config", config_mod)

    spec = importlib.util.spec_from_file_location(
        "foundry_gate_check_protected_test",
        FOUNDRY_SCRIPTS_DIR / "gate-check.py",
    )
    assert spec is not None
    assert spec.loader is not None
    gate_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate_mod)

    seen: list[tuple[list[str], dict[str, str]]] = []

    def _fake_run(
        cmd: list[str],
        env: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), dict(env or {})))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(gate_mod.subprocess, "run", _fake_run)

    # 1. Protected env blocks BEFORE any subprocess runs (both main() and gate1)
    monkeypatch.setattr(sys, "argv", ["gate-check.py", "--env", "prod"])
    with pytest.raises(SystemExit) as main_exc:
        gate_mod.main()
    assert main_exc.value.code == 1
    assert "protected env" in capsys.readouterr().err
    assert seen == []

    cfg = config_mod.load_config(env="prod")
    with pytest.raises(SystemExit) as excinfo:
        gate_mod.gate1_pull_lint_push(
            cfg, config_mod.format_app_name(cfg), skip_push=False
        )
    assert excinfo.value.code == 1
    assert "protected env" in capsys.readouterr().err
    assert seen == []

    # 2. With allow_protected=True: forwards --env to pull/push, --allow-protected to push,
    #    --env-file to lint, omits --to/--project-id/--location, and scrubs CXAS_ENV.
    res = gate_mod.gate1_pull_lint_push(
        cfg,
        config_mod.format_app_name(cfg),
        skip_push=False,
        allow_protected=True,
    )
    assert res.passed is True
    assert len(seen) == 5  # pull, lint, push, re-pull, re-lint
    pull_cmd, lint_cmd, push_cmd, repull_cmd, relint_cmd = [c for c, _ in seen]
    assert pull_cmd[1:] == ["pull", "--env", "prod"]
    assert repull_cmd == pull_cmd
    assert "--env-file" in lint_cmd
    assert str(prod_env_file.resolve()) in lint_cmd
    assert relint_cmd == lint_cmd
    assert push_cmd[1:] == ["push", "--env", "prod", "--allow-protected"]
    for forbidden in ("--to", "--project-id", "--location"):
        assert forbidden not in pull_cmd
        assert forbidden not in push_cmd
    for _cmd, sub_env in seen:
        assert "CXAS_ENV" not in sub_env
        assert sub_env.get("GOOGLE_CLOUD_PROJECT") == "prod-p"

    # 3. Also allowed via CXAS_ALLOW_PROTECTED=1 (without --allow-protected)
    seen.clear()
    monkeypatch.setenv("CXAS_ALLOW_PROTECTED", "1")
    res_env = gate_mod.gate1_pull_lint_push(
        cfg,
        config_mod.format_app_name(cfg),
        skip_push=False,
        allow_protected=False,
    )
    assert res_env.passed is True
    push_cmd_env = seen[2][0]
    assert push_cmd_env[1:] == ["push", "--env", "prod"]
    assert seen[2][1].get("CXAS_ALLOW_PROTECTED") == "1"
    assert "CXAS_ENV" not in seen[2][1]


def test_gate_check_default_cxas_app_dir_forwards_pull_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When neither gecx-config nor env sets app_dir, pull/lint/push all use cxas_app."""
    proj = _setup_project(
        tmp_path,
        {
            "gcp_project_id": "base-p",
            "location": "us",
            "deployed_app_id": "base-a",
        },
        envs={
            "dev": {
                "gcp": {"project_id": "dev-p", "location": "us"},
                "app_id": "dev-a",
            }
        },
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setattr(sys, "argv", ["gate-check.py", "--env", "dev"])
    monkeypatch.syspath_prepend(str(FOUNDRY_SCRIPTS_DIR))

    config_mod = _load_foundry_config_module()
    monkeypatch.setitem(sys.modules, "config", config_mod)

    spec = importlib.util.spec_from_file_location(
        "foundry_gate_check_default_dir_test",
        FOUNDRY_SCRIPTS_DIR / "gate-check.py",
    )
    assert spec is not None
    assert spec.loader is not None
    gate_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate_mod)

    seen: list[list[str]] = []

    def _fake_run(
        cmd: list[str],
        env: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(gate_mod.subprocess, "run", _fake_run)

    cfg = config_mod.load_config(env="dev")
    assert "app_dir" not in cfg
    res = gate_mod.gate1_pull_lint_push(
        cfg, config_mod.format_app_name(cfg), skip_push=False
    )
    assert res.passed is True
    assert len(seen) == 5
    pull_cmd, lint_cmd, push_cmd, repull_cmd, relint_cmd = seen
    expected_app_dir = proj.resolve() / "cxas_app"

    assert pull_cmd[1:] == [
        "pull",
        "--env",
        "dev",
        "--target-dir",
        str(expected_app_dir.parent),
        "--app-dir-name",
        "cxas_app",
    ]
    assert repull_cmd == pull_cmd
    assert lint_cmd[1:3] == ["lint", "--app-dir"]
    assert Path(lint_cmd[3]).resolve() == expected_app_dir
    assert relint_cmd == lint_cmd
    assert push_cmd[1:4] == ["push", "--env", "dev"]
    assert "--app-dir" in push_cmd
    assert (
        Path(push_cmd[push_cmd.index("--app-dir") + 1]).resolve()
        == expected_app_dir
    )


def test_gate_check_runs_child_cxas_in_auto_detected_project_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In an auto-detected single-project workspace, child cxas runs with cwd=project_dir."""
    from cxas_scrapi.utils.envs import (  # noqa: PLC0415
        EnvNotFoundError,
        load_env,
    )

    # Single-project Foundry workspace WITHOUT .active-project or GECX_PROJECT
    (tmp_path / ".agents").mkdir()
    proj = tmp_path / "my_proj"
    proj.mkdir()
    (proj / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "base-a",
                "app_dir": "agent",
            }
        ),
        encoding="utf-8",
    )
    dev_cfg = proj / "envs" / "dev" / "config.yaml"
    dev_cfg.parent.mkdir(parents=True)
    dev_cfg.write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "dev-p", "location": "us"},
                "app_id": "dev-a",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.delenv("GECX_PROJECT", raising=False)
    monkeypatch.setattr(sys, "argv", ["gate-check.py", "--env", "dev"])
    monkeypatch.syspath_prepend(str(FOUNDRY_SCRIPTS_DIR))

    config_mod = _load_foundry_config_module()
    monkeypatch.setitem(sys.modules, "config", config_mod)

    spec = importlib.util.spec_from_file_location(
        "foundry_gate_check_cwd_test",
        FOUNDRY_SCRIPTS_DIR / "gate-check.py",
    )
    assert spec is not None
    assert spec.loader is not None
    gate_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate_mod)

    seen: list[tuple[list[str], str | None]] = []

    def _fake_run(
        cmd: list[str],
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), cwd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(gate_mod.subprocess, "run", _fake_run)

    # Without cwd=project_dir, loading 'dev' from workspace root fails
    with pytest.raises(EnvNotFoundError):
        load_env("dev", start_dir=tmp_path)

    cfg = config_mod.load_config(env="dev")
    res = gate_mod.gate1_pull_lint_push(
        cfg, config_mod.format_app_name(cfg), skip_push=False
    )
    assert res.passed is True
    assert len(seen) == 5
    for _cmd, call_cwd in seen:
        assert call_cwd is not None
        assert Path(call_cwd).resolve() == proj.resolve()
        # Real env resolution succeeds from the child subprocess cwd
        resolved = load_env("dev", start_dir=call_cwd)
        assert resolved is not None
        assert resolved.app_id == "dev-a"

    # Explicit relative env path from workspace root is forwarded as an absolute path
    rel_env = tmp_path / "custom" / "ext.yaml"
    rel_env.parent.mkdir(parents=True)
    rel_env.write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "ext-p", "location": "us"},
                "app_id": "ext-a",
            }
        ),
        encoding="utf-8",
    )
    seen.clear()
    monkeypatch.setattr(
        sys, "argv", ["gate-check.py", "--env", "./custom/ext.yaml"]
    )
    cfg_rel = config_mod.load_config(env="./custom/ext.yaml")
    res_rel = gate_mod.gate1_pull_lint_push(
        cfg_rel, config_mod.format_app_name(cfg_rel), skip_push=False
    )
    assert res_rel.passed is True
    assert seen[0][0][1:] == ["pull", "--env", str(rel_env.resolve())]
    assert seen[2][0][1:] == ["push", "--env", str(rel_env.resolve())]


def test_mutating_foundry_scripts_guard_protected_env_and_forward_allow_protected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mutating foundry scripts refuse protected: true without --allow-protected."""
    _setup_project(
        tmp_path,
        {
            "gcp_project_id": "base-p",
            "location": "us",
            "deployed_app_id": "base-a",
            "modality": "text",
        },
        envs={
            "prod": {
                "protected": True,
                "gcp": {"project_id": "prod-p", "location": "us"},
                "app_id": "prod-a",
            }
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)
    monkeypatch.syspath_prepend(str(FOUNDRY_SCRIPTS_DIR))

    def _load_script(name: str, mod_name: str) -> Any:
        config_mod = _load_foundry_config_module()
        monkeypatch.setitem(sys.modules, "config", config_mod)
        spec = importlib.util.spec_from_file_location(
            mod_name, FOUNDRY_SCRIPTS_DIR / name
        )
        assert spec is not None
        assert spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    # 1. app-thresholds.py set --env prod refuses before touching CES
    thresh_mod = _load_script("app-thresholds.py", "foundry_thresh_guard_test")
    monkeypatch.setattr(
        sys,
        "argv",
        ["app-thresholds.py", "set", "--similarity", "2", "--env", "prod"],
    )
    with pytest.raises(SystemExit) as exc1:
        thresh_mod.main()
    assert exc1.value.code == 1
    assert "protected env" in capsys.readouterr().err

    # 2. scrapi-eval-runner.py push & push-goldens refuse before touching CES
    eval_mod = _load_script("scrapi-eval-runner.py", "foundry_eval_guard_test")
    for subcmd in ("push", "push-goldens"):
        monkeypatch.setattr(
            sys, "argv", ["scrapi-eval-runner.py", subcmd, "--env", "prod"]
        )
        with pytest.raises(SystemExit) as exc2:
            eval_mod.main()
        assert exc2.value.code == 1
        assert "protected env" in capsys.readouterr().err

    # 3. run-evals.py --env prod refuses when goldens are enabled
    run_evals_mod = _load_script("run-evals.py", "foundry_run_evals_guard_test")
    monkeypatch.setattr(sys, "argv", ["run-evals.py", "--env", "prod"])
    with pytest.raises(SystemExit) as exc3:
        run_evals_mod.main()
    assert exc3.value.code == 1
    assert "protected env" in capsys.readouterr().err

    # 4. run-and-report.py --env prod refuses even with --no-push-goldens, and
    #    forwards --allow-protected when approved
    rr_mod = _load_script("run-and-report.py", "foundry_rr_guard_test")
    seen_cmds: list[list[str]] = []
    monkeypatch.setattr(
        rr_mod.subprocess,
        "run",
        lambda cmd, **_kw: (
            seen_cmds.append(list(cmd))
            or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-and-report.py",
            "--message",
            "test",
            "--no-push-goldens",
            "--env",
            "prod",
        ],
    )
    with pytest.raises(SystemExit) as exc4:
        rr_mod.main()
    assert exc4.value.code == 1
    assert "protected env" in capsys.readouterr().err
    assert seen_cmds == []

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run-and-report.py",
            "--message=--env=ignored",
            "--env",
            "prod",
            "--allow-protected",
        ],
    )
    rr_mod.main()
    push_goldens_cmds = [c for c in seen_cmds if "push-goldens" in c]
    run_evals_cmds = [
        c for c in seen_cmds if any("run-evals.py" in tok for tok in c)
    ]
    assert push_goldens_cmds
    assert "--allow-protected" in push_goldens_cmds[0]
    assert run_evals_cmds
    assert "--allow-protected" in run_evals_cmds[0]

    # 5. bootstrap-evals.py forwards --env to sync-callbacks.py
    bs_mod = _load_script("bootstrap-evals.py", "foundry_bs_env_test")
    bs_cmds: list[list[str]] = []
    monkeypatch.setattr(
        bs_mod,
        "_run",
        lambda cmd, _desc, dry_run=False: bs_cmds.append(list(cmd)) or True,
    )
    bs_mod.sync_callbacks(dry_run=False, env="prod")
    assert bs_cmds
    assert bs_cmds[0][-2:] == ["--env", "prod"]
