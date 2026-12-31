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

"""Unit tests for cxas_scrapi.utils.envs and foundry config integration."""

from __future__ import annotations

import argparse
import builtins
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from cxas_scrapi.cli.env_cli import (
    env_list,
    env_show,
    env_validate,
)
from cxas_scrapi.utils.envs import (
    ENV_ALLOW_PROTECTED_VAR,
    EnvCycleError,
    EnvError,
    EnvNotFoundError,
    ProtectedEnvError,
    _find_workspace_root,
    _load_structured_file,
    apply_app_overrides_in_dir,
    deep_merge,
    guard_env_var_conflict,
    guard_protected_mutation,
    list_envs,
    load_env,
    merge_app_config_data,
    render_app_config_diff,
    render_gecx_config_diff,
    resolve_project_root,
    resolve_runtime_config,
    restore_overridden_app_values,
    snapshot_overridden_app_values,
    validate_env,
)
from tests.cxas_scrapi.cli.cli_helpers import (
    two_channel_deployments,
    write_dist_env,
)


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


class TestDiscoveryAndIsolation:
    """Env discovery order, local sandboxes, and multi-project isolation."""

    def test_explicit_file_path_takes_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        custom = _write_yaml(
            tmp_path / "custom" / "my.yaml",
            {
                "gcp": {"project_id": "explicit-proj", "location": "us"},
                "app_id": "app-1",
            },
        )
        resolved = load_env(str(custom))
        assert resolved is not None
        assert resolved.source_path == custom.resolve()
        assert resolved.gcp.project_id == "explicit-proj"
        assert resolved.app_id == "app-1"
        assert resolved.source_kind == "cli"
        assert resolved.is_local is False

    def test_folder_env_supports_yaml_yml_json_and_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "a" / "config.yaml",
            {"gcp": {"project_id": "p-a"}},
        )
        _write_yaml(
            tmp_path / "envs" / "b" / "config.yml",
            {"gcp": {"project_id": "p-b"}},
        )
        _write_json(
            tmp_path / "envs" / "c" / "config.json",
            {"gcp": {"project_id": "p-c"}},
        )

        env_a = load_env("a")
        env_b = load_env("b")
        env_c = load_env("c")
        assert env_a is not None
        assert env_a.name == "a"
        assert env_a.gcp.project_id == "p-a"
        assert env_b is not None
        assert env_b.name == "b"
        assert env_b.gcp.project_id == "p-b"
        assert env_c is not None
        assert env_c.name == "c"
        assert env_c.gcp.project_id == "p-c"

    def test_local_sandbox_discovery_and_folder_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "shared-dev"}},
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "dev.yaml",
            {"gcp": {"project_id": "local-dev-shadow"}},
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "ws-feat.yaml",
            {"gcp": {"project_id": "ws-proj"}, "app_id": "ws-app"},
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice.local.yaml",
            {"gcp": {"project_id": "alice-proj"}, "app_id": "alice-app"},
        )
        # envs/.local/environment.json must NEVER be discovered as an env config.
        _write_json(
            tmp_path / "envs" / ".local" / "environment.json",
            {"app": {}},
        )

        # Named folder env wins over local sandbox of same name.
        dev = load_env("dev")
        assert dev is not None
        assert dev.gcp.project_id == "shared-dev"
        assert dev.is_local is False

        # Local sandbox exact match.
        ws = load_env("ws-feat")
        assert ws is not None
        assert ws.name == "ws-feat"
        assert ws.gcp.project_id == "ws-proj"
        assert ws.is_local is True
        assert ws.env_file is None

        # Local sandbox matches both "alice" and "alice.local".
        alice_short = load_env("alice")
        alice_full = load_env("alice.local")
        assert alice_short is not None
        assert alice_full is not None
        assert alice_short.source_path == alice_full.source_path
        assert alice_short.gcp.project_id == "alice-proj"
        assert alice_short.is_local is True

        # environment.json in .local is ignored.
        with pytest.raises(EnvNotFoundError):
            load_env("environment")

        # Dotfiles like .local or .. are rejected as folder env names.
        for bad_ref in (".local", "..", ".hidden"):
            with pytest.raises(EnvNotFoundError):
                load_env(bad_ref)

    def test_env_var_cxas_env_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "dev-proj", "location": "us"}},
        )
        monkeypatch.setenv("CXAS_ENV", "dev")

        resolved = load_env(None)
        assert resolved is not None
        assert resolved.name == "dev"
        assert resolved.source_kind == "env"
        assert resolved.gcp.project_id == "dev-proj"

    def test_returns_none_when_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_ENV", raising=False)
        assert load_env(None) is None

    def test_active_project_isolates_sibling_envs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".agents").mkdir()
        (tmp_path / ".active-project").write_text("proj_a\n", encoding="utf-8")

        _write_json(
            tmp_path / "proj_a" / "gecx-config.json",
            {"gcp_project_id": "a-base", "deployed_app_id": "a-app"},
        )
        _write_json(
            tmp_path / "proj_b" / "gecx-config.json",
            {"gcp_project_id": "b-base", "deployed_app_id": "b-app"},
        )
        _write_yaml(
            tmp_path / "proj_a" / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "proj-a-dev"}},
        )
        _write_yaml(
            tmp_path / "proj_b" / "envs" / "only_b" / "config.yaml",
            {"gcp": {"project_id": "proj-b-only"}},
        )

        # Active project is proj_a: sees proj_a's dev, NOT proj_b's only_b.
        env_a = load_env("dev")
        assert env_a is not None
        assert env_a.gcp.project_id == "proj-a-dev"
        with pytest.raises(EnvNotFoundError):
            load_env("only_b")

        # Switching via GECX_PROJECT env var isolates to proj_b.
        monkeypatch.setenv("GECX_PROJECT", "proj_b")
        env_b = load_env("only_b")
        assert env_b is not None
        assert env_b.gcp.project_id == "proj-b-only"
        with pytest.raises(EnvNotFoundError):
            load_env("dev")


class TestInheritanceAndEnvFileResolution:
    """Single inheritance (`extends`), cycles, and `env_file` resolution."""

    def test_extends_merges_gcp_scalars_locked_overrides_and_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "protected": False,
                "locked": True,
                "description": "Shared dev env",
                "gcp": {
                    "project_id": "dev-proj",
                    "location": "europe-west2",
                },
                "app_id": "base-app",
                "deployment_id": "dev-dep",
                "app_dir": "src/agent",
                "overrides": {
                    "gecx-config.json": {
                        "model": "gemini-2.5-flash",
                        "gcs_bucket": "gs://old-bucket",
                    },
                    "app.json": {
                        "displayName": "Dev Agent",
                        "modelSettings": {
                            "model": "gemini-2.5-flash",
                            "temperature": 0.2,
                        },
                    },
                },
            },
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice.yaml",
            {
                "extends": "dev",
                "locked": False,
                "app_id": "personal-v2",
                "display_name": "DA - Alice v2",
                "deployment_id": None,
                "overrides": {
                    "gecx-config.json": {
                        "model": "gemini-2.5-pro",
                        "gcs_bucket": None,
                    },
                    "app.json": {
                        "displayName": "DA - Alice v2",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    },
                },
            },
        )

        resolved = load_env("alice")
        assert resolved is not None
        assert len(resolved.chain) == 2
        assert resolved.is_local is True
        assert resolved.locked is False
        assert resolved.gcp.project_id == "dev-proj"
        assert resolved.gcp.location == "europe-west2"
        assert resolved.app_id == "personal-v2"
        assert resolved.display_name == "DA - Alice v2"
        assert resolved.deployment_id is None
        assert resolved.app_dir == (tmp_path / "src/agent").resolve()
        assert resolved.app_overrides == {
            "displayName": "DA - Alice v2",
            "modelSettings": {
                "model": "gemini-2.5-pro",
                "temperature": 0.2,
            },
        }
        gecx = resolved.resolve_gecx_config({"gcs_bucket": "gs://from-base"})
        assert gecx["gcp_project_id"] == "dev-proj"
        assert gecx["location"] == "europe-west2"
        assert gecx["deployed_app_id"] == "personal-v2"
        assert gecx["model"] == "gemini-2.5-pro"
        assert resolved.gecx_config_overrides["gcs_bucket"] is None
        assert "gcs_bucket" not in gecx

    def test_extends_supports_relative_path_inside_envs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "gcp": {"project_id": "dev-proj", "location": "us"},
                "locked": True,
            },
        )
        _write_yaml(
            tmp_path / "envs" / "qa" / "config.yaml",
            {
                "extends": "../dev/config.yaml",
                "protected": True,
                "gcp": {"location": "europe-west2"},
                "app_id": "qa-app",
            },
        )

        qa = load_env("qa")
        assert qa is not None
        assert qa.gcp.project_id == "dev-proj"
        assert qa.gcp.location == "europe-west2"
        assert qa.app_id == "qa-app"
        assert qa.protected is True
        assert qa.locked is True

    def test_extends_cycle_detection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(tmp_path / "envs" / "a" / "config.yaml", {"extends": "b"})
        _write_yaml(tmp_path / "envs" / "b" / "config.yaml", {"extends": "a"})

        with pytest.raises(EnvCycleError, match="a -> b -> a"):
            load_env("a")

    def test_env_file_auto_discovery_explicit_inheritance_and_null_opt_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()

        # 1. Folder env auto-discovers sibling environment.json when env_file omitted
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "dev-p", "location": "us"}},
        )
        dev_sib = _write_json(
            tmp_path / "envs" / "dev" / "environment.json",
            {"app": {}},
        )
        dev = load_env("dev")
        assert dev is not None
        assert dev.env_file == dev_sib.resolve()
        assert dev.env_file_source == "auto"

        # 2. Explicit env_file resolves relative to declaring config folder first
        _write_yaml(
            tmp_path / "envs" / "stage" / "config.yaml",
            {
                "gcp": {"project_id": "stage-p"},
                "env_file": "stage.env.json",
            },
        )
        stage_local = _write_json(
            tmp_path / "envs" / "stage" / "stage.env.json",
            {"app": {}},
        )
        _write_json(tmp_path / "stage.env.json", {"app": {}})
        stage = load_env("stage")
        assert stage is not None
        assert stage.env_file == stage_local.resolve()
        assert stage.env_file_source == "explicit"

        # 3. Inherited relative env_file resolves relative to PARENT config's folder
        _write_yaml(
            tmp_path / "envs" / "qa" / "config.yaml",
            {"extends": "stage", "app_id": "qa-app"},
        )
        _write_json(tmp_path / "envs" / "qa" / "environment.json", {"app": {}})
        qa = load_env("qa")
        assert qa is not None
        assert qa.env_file == stage_local.resolve()
        assert qa.env_file_source == "explicit"

        # 4. Explicit env_file falls back to project_root when absent in config folder
        proj_env_file = _write_json(
            tmp_path / "shared" / "common.env.json", {"app": {}}
        )
        _write_yaml(
            tmp_path / "envs" / "fallback" / "config.yaml",
            {"env_file": "shared/common.env.json"},
        )
        fb = load_env("fallback")
        assert fb is not None
        assert fb.env_file == proj_env_file.resolve()
        assert fb.env_file_source == "explicit"

        # 5. Explicit env_file: null disables BOTH inherited env_file AND sibling auto-discovery
        _write_yaml(
            tmp_path / "envs" / "noenv" / "config.yaml",
            {"extends": "stage", "env_file": None},
        )
        _write_json(
            tmp_path / "envs" / "noenv" / "environment.json", {"app": {}}
        )
        noenv = load_env("noenv")
        assert noenv is not None
        assert noenv.env_file is None
        assert noenv.env_file_source is None

        # 6. Files under envs/.local/ NEVER auto-discover envs/.local/environment.json
        _write_json(
            tmp_path / "envs" / ".local" / "environment.json", {"app": {}}
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice.yaml",
            {"gcp": {"project_id": "alice-p"}},
        )
        alice = load_env("alice")
        assert alice is not None
        assert alice.is_local is True
        assert alice.env_file is None
        assert alice.env_file_source is None

        # 7. Explicit env_file in envs/.local/ DOES resolve relative to envs/.local/
        _write_yaml(
            tmp_path / "envs" / ".local" / "bob.yaml",
            {"env_file": "environment.json"},
        )
        bob = load_env("bob")
        assert bob is not None
        assert (
            bob.env_file
            == (tmp_path / "envs" / ".local" / "environment.json").resolve()
        )
        assert bob.env_file_source == "explicit"

    def test_auto_discovered_sibling_symlink_escaping_workspace_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        outside = tmp_path / "secret.json"
        outside.write_text('{"secret": "nope"}\n', encoding="utf-8")
        _write_yaml(
            repo / "envs" / "evil" / "config.yaml",
            {"gcp": {"project_id": "p"}},
        )
        (repo / "envs" / "evil" / "environment.json").symlink_to(outside)
        monkeypatch.chdir(repo)

        with pytest.raises(EnvError, match="outside workspace root"):
            load_env("evil")


class TestGuardrailsAndValidation:
    """Protected env guard, --to conflict, schema validation, secret hygiene."""

    def test_rejects_legacy_nested_block_and_invalid_locked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "legacy" / "config.yaml",
            {"target": {"project_id": "p1", "app_id": "a1"}},
        )
        with pytest.raises(EnvError) as exc_info:
            load_env("legacy")
        msg = str(exc_info.value)
        assert "unsupported top-level key" in msg
        assert "gcp:" in msg
        assert "app_id:" in msg

        _write_yaml(
            tmp_path / "envs" / "badlock" / "config.yaml",
            {"locked": "yes"},
        )
        with pytest.raises(EnvError, match="'locked' must be a boolean"):
            load_env("badlock")

    def test_protected_guard_blocks_locally_and_allows_with_flag_or_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.delenv(ENV_ALLOW_PROTECTED_VAR, raising=False)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "prod" / "config.yaml",
            {
                "protected": True,
                "gcp": {"project_id": "prod-proj", "location": "us"},
                "app_id": "prod-app",
            },
        )
        resolved = load_env("prod")
        assert resolved is not None

        with pytest.raises(ProtectedEnvError, match="CXAS_ALLOW_PROTECTED"):
            guard_protected_mutation(resolved, command="push")
        out = capsys.readouterr().out
        assert "Env: prod -> prod-proj/us/prod-app" in out

        # Bare CI=true must NOT bypass protected env guard
        monkeypatch.setenv("CI", "true")
        with pytest.raises(ProtectedEnvError, match="protected env"):
            guard_protected_mutation(
                resolved, command="push", print_banner=False
            )
        assert capsys.readouterr().out == ""

        # Allowed with --allow-protected (and print_banner=False suppresses banner)
        guard_protected_mutation(
            resolved, command="push", allow_protected=True, print_banner=False
        )
        assert capsys.readouterr().out == ""

        # Allowed with explicit CXAS_ALLOW_PROTECTED=1
        monkeypatch.setenv(ENV_ALLOW_PROTECTED_VAR, "1")
        guard_protected_mutation(
            resolved, command="push", allow_protected=False
        )
        assert "Env: prod -> prod-proj/us/prod-app" in capsys.readouterr().out

    def test_cxas_env_with_explicit_to_and_selectors_fails_fast(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "p", "location": "us"}, "app_id": "a"},
        )
        monkeypatch.setenv("CXAS_ENV", "dev")
        env_from_var = load_env(None)
        with pytest.raises(EnvError, match="CXAS_ENV"):
            guard_env_var_conflict(env_from_var, explicit_to="other-app")

        with pytest.raises(EnvError, match="--app-name"):
            guard_env_var_conflict(
                env_from_var,
                explicit_selectors={
                    "--app-name": "projects/p/locations/us/apps/other",
                    "--display-name": None,
                },
            )

        # Falsy selectors do not conflict
        guard_env_var_conflict(
            env_from_var,
            explicit_selectors={"--app-name": None, "--display-name": ""},
        )

        # Explicitly passed --env is allowed with --to and selectors
        cli_env = load_env("dev")
        guard_env_var_conflict(
            cli_env,
            explicit_to="other-app",
            explicit_selectors={"--app-name": "projects/p/locations/us/apps/x"},
        )

    @pytest.mark.parametrize(
        "dup_key",
        [
            "gcp_project_id",
            "location",
            "deployed_app_id",
            "deployment_id",
            "app_dir",
        ],
    )
    def test_rejects_duplicate_reserved_keys_in_gecx_overrides(
        self, dup_key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "bad" / "config.yaml",
            {
                "gcp": {"project_id": "p1"},
                "overrides": {
                    "gecx-config.json": {dup_key: "dup-val"},
                },
            },
        )
        with pytest.raises(EnvError, match=dup_key):
            load_env("bad")

    def test_rejects_disallowed_override_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "bad" / "config.yaml",
            {"overrides": {"environment.json": {"app": {}}}},
        )
        with pytest.raises(EnvError, match="not allowed"):
            load_env("bad")

    def test_warns_on_secret_like_keys_but_allows_safe_tokens_and_refs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "sec" / "config.yaml",
            {
                "overrides": {
                    "app.json": {
                        "api_key": "hardcoded-123",
                        "privateKey": "-----BEGIN PRIVATE KEY-----",
                        "headers": {
                            "x-api-key": "raw-header-key",
                            "Authorization": "Bearer raw-token",
                        },
                        "maxOutputTokens": 2048,
                        "apiKeyConfig": {
                            "apiKeySecretVersion": "projects/p/secrets/s/versions/latest",
                            "clientSecretVersion": "projects/p/secrets/c/versions/1",
                            "custom_secret_version": "projects/p/secrets/x/versions/1",
                        },
                        "envToken": "$env_var",
                        "bracedApiKey": "${MY_API_KEY}",
                    }
                }
            },
        )
        resolved = load_env("sec")
        assert resolved is not None
        assert any("api_key" in w for w in resolved.warnings)
        assert any("privateKey" in w for w in resolved.warnings)
        assert any("x-api-key" in w for w in resolved.warnings)
        assert any("Authorization" in w for w in resolved.warnings)
        assert not any("maxOutputTokens" in w for w in resolved.warnings)
        assert not any("apiKeySecretVersion" in w for w in resolved.warnings)
        assert not any("clientSecretVersion" in w for w in resolved.warnings)
        assert not any("custom_secret_version" in w for w in resolved.warnings)
        assert not any("apiKeyConfig'" in w for w in resolved.warnings)
        assert not any("envToken" in w for w in resolved.warnings)
        assert not any("bracedApiKey" in w for w in resolved.warnings)

    def test_env_file_does_not_expand_env_vars_and_enforces_containment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        outside = tmp_path.parent / "outside_creds.json"
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(outside))

        # Relative path inside workspace works (falls back to project_root)
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"env_file": "sec/dev.env.json"},
        )
        resolved = load_env("dev")
        assert resolved is not None
        assert (
            resolved.env_file == (tmp_path / "sec" / "dev.env.json").resolve()
        )

        # Env var syntax is NOT expanded (treated literally inside project root)
        _write_yaml(
            tmp_path / "envs" / "envvar" / "config.yaml",
            {"env_file": "${GOOGLE_APPLICATION_CREDENTIALS}"},
        )
        resolved_envvar = load_env("envvar")
        assert resolved_envvar is not None
        assert resolved_envvar.env_file != outside.resolve()
        assert (
            resolved_envvar.env_file
            == (tmp_path / "${GOOGLE_APPLICATION_CREDENTIALS}").resolve()
        )

        # Traversal escaping workspace raises EnvError
        _write_yaml(
            tmp_path / "envs" / "escape" / "config.yaml",
            {"env_file": "../../../../etc/passwd"},
        )
        with pytest.raises(EnvError, match="outside workspace root"):
            load_env("escape")


class TestDeepMergeAndStaging:
    """Deep merge semantics, post-merge validation, app.json & app.yaml staging."""

    def test_deep_merge_null_delete_and_list_replace_warning(self) -> None:
        warnings_out: list[str] = []
        base = {
            "displayName": "Base",
            "gcs_bucket": "gs://bucket",
            "modelSettings": {"model": "old", "temperature": 0.1},
            "variableDeclarations": [{"name": "a"}, {"name": "b"}],
        }
        overlay = {
            "gcs_bucket": None,
            "modelSettings": {"model": "new"},
            "variableDeclarations": [{"name": "only_c"}],
        }
        merged = deep_merge(base, overlay, warnings_out=warnings_out)
        assert "gcs_bucket" not in merged
        assert merged["modelSettings"] == {"model": "new", "temperature": 0.1}
        assert merged["variableDeclarations"] == [{"name": "only_c"}]
        assert any("variableDeclarations" in w for w in warnings_out)

    def test_post_merge_validation_blocks_deleting_required_app_keys(
        self,
    ) -> None:
        base = {"displayName": "My App", "rootAgent": "root"}
        with pytest.raises(EnvError, match="displayName"):
            merge_app_config_data(base, {"displayName": None})
        with pytest.raises(EnvError, match="rootAgent"):
            merge_app_config_data(base, {"rootAgent": None})

    def test_null_tombstones_survive_single_and_inherited_envs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_json(
            tmp_path / "app.json",
            {
                "displayName": "Base App",
                "rootAgent": "root",
                "description": "Remove me",
                "modelSettings": {
                    "model": "gemini-2.5-flash",
                    "temperature": 0.2,
                },
            },
        )
        _write_yaml(
            tmp_path / "envs" / "single" / "config.yaml",
            {
                "overrides": {
                    "app.json": {
                        "description": None,
                        "modelSettings": {"temperature": None},
                    },
                    "gecx-config.json": {"gcs_bucket": None},
                }
            },
        )
        single = load_env("single")
        assert single is not None
        assert single.app_overrides["description"] is None
        assert single.app_overrides["modelSettings"]["temperature"] is None

        staged = tmp_path / "staged_single"
        staged.mkdir()
        _write_json(
            staged / "app.json",
            json.loads((tmp_path / "app.json").read_text(encoding="utf-8")),
        )
        apply_app_overrides_in_dir(staged, single)
        merged_single = json.loads(
            (staged / "app.json").read_text(encoding="utf-8")
        )
        assert "description" not in merged_single
        assert "temperature" not in merged_single["modelSettings"]
        assert "gcs_bucket" not in single.resolve_gecx_config(
            {"gcs_bucket": "gs://base"}
        )

        # Inherited child null tombstone deleting key from base app.json
        _write_yaml(
            tmp_path / "envs" / "child" / "config.yaml",
            {
                "extends": "single",
                "overrides": {
                    "app.json": {"displayName": None},
                },
            },
        )
        _, errors, _ = validate_env("child")
        assert any("displayName" in err for err in errors)

    def test_staging_handles_app_yaml_and_optional_app_wrapper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "overrides": {
                    "app.json": {
                        "displayName": "Wrapped Override",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    }
                }
            },
        )
        resolved = load_env("dev")
        assert resolved is not None

        # app.yaml with top-level "app" wrapper
        staged = tmp_path / "staged"
        staged.mkdir()
        _write_yaml(
            staged / "app.yaml",
            {
                "app": {
                    "displayName": "Original",
                    "rootAgent": "root",
                    "modelSettings": {"model": "gemini-2.5-flash"},
                }
            },
        )
        cfg_path, _ = apply_app_overrides_in_dir(staged, resolved)
        assert cfg_path == staged / "app.yaml"
        loaded = yaml.safe_load(
            (staged / "app.yaml").read_text(encoding="utf-8")
        )
        assert loaded["app"]["displayName"] == "Wrapped Override"
        assert loaded["app"]["modelSettings"]["model"] == "gemini-2.5-pro"
        assert loaded["app"]["rootAgent"] == "root"

    def test_render_diffs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_json(
            tmp_path / "app.json",
            {"displayName": "Base Name", "rootAgent": "root"},
        )
        gecx = _write_json(
            tmp_path / "gecx-config.json",
            {
                "gcp_project_id": "base-p",
                "location": "us",
                "deployed_app_id": "a",
            },
        )
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "gcp": {"project_id": "dev-p"},
                "overrides": {"app.json": {"displayName": "Dev Name"}},
            },
        )
        resolved = load_env("dev")
        assert resolved is not None
        app_diff = render_app_config_diff(tmp_path, resolved)
        assert '-  "displayName": "Base Name"' in app_diff
        assert '+  "displayName": "Dev Name"' in app_diff
        assert "(env: dev)" in app_diff

        gecx_diff = render_gecx_config_diff(gecx, resolved)
        assert "dev-p" in gecx_diff
        assert "(env: dev)" in gecx_diff


class TestPullPreservationAndRuntimeConfig:
    """Safe pull --env preservation, list/validate, and foundry config.py."""

    def test_pull_snapshot_and_restore_preserves_base_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "overrides": {
                    "app.json": {
                        "displayName": "Personal Sandbox",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    }
                }
            },
        )
        resolved = load_env("dev")
        assert resolved is not None

        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Tracked Base",
                "modelSettings": {
                    "model": "gemini-2.5-flash",
                    "temperature": 0.2,
                },
            },
        )
        snap = snapshot_overridden_app_values(app_dir, resolved)

        # Simulate remote pull overwriting app.json with sandbox values + a real remote edit
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Personal Sandbox",
                "modelSettings": {
                    "model": "gemini-2.5-pro",
                    "temperature": 0.5,
                },
            },
        )
        restored = restore_overridden_app_values(app_dir, snap, resolved)
        assert "displayName" in restored
        assert "modelSettings.model" in restored

        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert final["displayName"] == "Tracked Base"
        assert final["modelSettings"]["model"] == "gemini-2.5-flash"
        # Non-overridden remote edit is kept!
        assert final["modelSettings"]["temperature"] == 0.5

    def test_list_and_validate_envs_with_local_locked_protected_and_env_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_ENV", raising=False)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "p", "location": "us"}, "app_id": "a"},
        )
        _write_json(tmp_path / "envs" / "dev" / "environment.json", {"app": {}})
        _write_yaml(
            tmp_path / "envs" / "prod" / "config.yaml",
            {
                "protected": True,
                "locked": True,
                "gcp": {"project_id": "p", "location": "us"},
                "app_id": "prod",
            },
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice.yaml",
            {
                "extends": "dev",
                "app_id": "alice-app",
            },
        )
        # Should be skipped by list_envs()
        _write_json(
            tmp_path / "envs" / ".local" / "environment.json", {"app": {}}
        )
        _write_yaml(
            tmp_path / "envs" / ".hidden" / "config.yaml",
            {"gcp": {"project_id": "hidden"}},
        )

        summaries = list_envs()
        names = [s.name for s in summaries]
        assert names == ["alice", "dev", "prod"]
        by_name = {s.name: s for s in summaries}
        assert by_name["alice"].is_local is True
        assert by_name["dev"].is_local is False
        assert by_name["dev"].env_file_source == "auto"
        assert by_name["prod"].protected is True
        assert by_name["prod"].locked is True

        env_list(argparse.Namespace(json=False))
        out = capsys.readouterr().out
        assert "[local]" in out
        assert "[protected]" in out
        assert "[locked]" in out
        assert "[env_file: environment.json (auto)]" in out

        env_list(argparse.Namespace(json=True))
        listed_json = json.loads(capsys.readouterr().out)
        json_by_name = {row["name"]: row for row in listed_json}
        assert json_by_name["alice"]["is_local"] is True
        assert json_by_name["dev"]["env_file_source"] == "auto"
        assert json_by_name["prod"]["protected"] is True
        assert json_by_name["prod"]["locked"] is True

        resolved, errors, _ = validate_env("prod")
        assert resolved is not None
        assert errors == []

    def test_resolve_runtime_config_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_json(
            tmp_path / "gecx-config.json",
            {
                "gcp_project_id": "base-proj",
                "location": "us",
                "deployed_app_id": "base-app",
                "modality": "text",
            },
        )
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "gcp": {"project_id": "env-proj"},
                "app_id": "env-app",
                "overrides": {"gecx-config.json": {"modality": "audio"}},
            },
        )

        rt = resolve_runtime_config("dev", cli_overrides={"app_id": "cli-app"})
        assert rt.project_id == "env-proj"
        assert rt.location == "us"
        assert rt.app_id == "cli-app"
        assert rt.modality == "audio"
        assert rt.app_name == "projects/env-proj/locations/us/apps/cli-app"

    def test_foundry_config_respects_cxas_env_and_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        cfg_script = (
            repo_root
            / ".agents"
            / "skills"
            / "cxas-agent-foundry"
            / "scripts"
            / "config.py"
        )
        assert cfg_script.is_file()

        spec = importlib.util.spec_from_file_location(
            "foundry_config_test", cfg_script
        )
        assert spec is not None
        assert spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        (tmp_path / ".agents").mkdir()
        proj = tmp_path / "myproj"
        _write_json(
            proj / "gecx-config.json",
            {
                "gcp_project_id": "base-proj",
                "location": "us",
                "deployed_app_id": "base-app",
            },
        )
        _write_yaml(
            proj / "envs" / "sandbox" / "config.yaml",
            {
                "gcp": {
                    "project_id": "sandbox-proj",
                    "location": "europe-west2",
                },
                "app_id": "sandbox-app",
                "overrides": {"gecx-config.json": {"modality": "audio"}},
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("CXAS_ENV", "sandbox")
        mod._project_dir = None

        cfg = mod.load_config()
        assert cfg["gcp_project_id"] == "sandbox-proj"
        assert cfg["location"] == "europe-west2"
        assert cfg["deployed_app_id"] == "sandbox-app"
        assert cfg["modality"] == "audio"
        assert cfg["_env"] == "sandbox"
        assert (
            mod.load_app_name()
            == "projects/sandbox-proj/locations/europe-west2/apps/sandbox-app"
        )

        # Fail closed when CXAS_ENV is set and cxas_scrapi cannot be imported
        real_import = builtins.__import__

        def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.startswith("cxas_scrapi"):
                raise ImportError("simulated missing cxas_scrapi")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        with pytest.raises(SystemExit) as exc_info:
            mod.load_config()
        assert exc_info.value.code == 1

        # Graceful fallback when CXAS_ENV is unset and cxas_scrapi is missing
        monkeypatch.delenv("CXAS_ENV", raising=False)
        fallback_cfg = mod.load_config()
        assert fallback_cfg["gcp_project_id"] == "base-proj"
        assert fallback_cfg["deployed_app_id"] == "base-app"


class TestReviewFixes:
    """Regression tests for workspace containment, restore, and CLI handling."""

    def test_workspace_root_ignores_envs_dir_and_home_markers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Sub-project envs/ does NOT shadow repo .git root when GECX_PROJECT is set
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        proj_a = repo / "proj_a"
        _write_yaml(
            proj_a / "envs" / "dev" / "config.yaml",
            {
                "gcp": {"project_id": "a-proj", "location": "us"},
                "app_id": "a",
            },
        )
        monkeypatch.setenv("GECX_PROJECT", "proj_a")
        resolved_proj, resolved_ws = resolve_project_root(proj_a)
        assert resolved_proj == proj_a.resolve()
        assert resolved_ws == repo.resolve()

        # list_envs() works without re-resolving workspace root into proj_a/proj_a
        summaries = list_envs(proj_a)
        assert [s.name for s in summaries] == ["dev"]
        assert summaries[0].error is None

        # 2. ~/.gemini and ~/.claude in $HOME are ignored unless start_dir == $HOME
        fake_home = tmp_path / "home"
        (fake_home / ".gemini").mkdir(parents=True)
        (fake_home / ".claude").mkdir(parents=True)
        sub = fake_home / "scratch" / "standalone"
        sub.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        assert _find_workspace_root(sub) == sub.resolve()
        assert _find_workspace_root(fake_home) == fake_home.resolve()

    def test_pull_restore_no_missing_leak_and_preserves_siblings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "overrides": {
                    "app.json": {
                        "modelSettings": {"model": "gemini-2.5-pro"},
                        "newSection": {"onlyOverride": "sandbox-val"},
                    }
                }
            },
        )
        resolved = load_env("dev")
        assert resolved is not None

        # Base has modelSettings WITHOUT "model", and NO "newSection" at all
        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Base App",
                "modelSettings": {"temperature": 0.2},
            },
        )
        snap = snapshot_overridden_app_values(app_dir, resolved)

        # Case 1: Remote export omits modelSettings entirely, and adds a sibling
        # inside newSection alongside the overridden key.
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Base App",
                "newSection": {
                    "onlyOverride": "sandbox-val",
                    "remoteSibling": "keep-me",
                },
            },
        )
        restored = restore_overridden_app_values(app_dir, snap, resolved)
        assert "newSection.onlyOverride" in restored
        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        # No _MISSING leak, no empty modelSettings inserted
        assert "modelSettings" not in final
        # Remote sibling under absent parent is preserved!
        assert final["newSection"] == {"remoteSibling": "keep-me"}

        # Case 2: Remote export has ONLY the overridden key under absent parent
        # -> empty parent dict is pruned cleanly.
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Base App",
                "newSection": {"onlyOverride": "sandbox-val"},
            },
        )
        restore_overridden_app_values(app_dir, snap, resolved)
        final2 = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert "newSection" not in final2

    def test_pull_restore_rebuilds_existing_keys_without_missing_when_parent_omitted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {
                "overrides": {
                    "app.json": {
                        "modelSettings": {
                            "temperature": None,
                            "addedOnlyInOverlay": "x",
                        }
                    }
                }
            },
        )
        resolved = load_env("dev")
        assert resolved is not None

        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Base App",
                "modelSettings": {"temperature": 0.3},
            },
        )
        snap = snapshot_overridden_app_values(app_dir, resolved)

        # Remote omits modelSettings completely
        _write_json(app_dir / "app.json", {"displayName": "Base App"})
        restored = restore_overridden_app_values(app_dir, snap, resolved)
        assert "modelSettings.temperature" in restored
        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert final["modelSettings"] == {"temperature": 0.3}

    def test_pull_restore_handles_wrapped_local_vs_unwrapped_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"overrides": {"app.json": {"displayName": "Sandbox"}}},
        )
        resolved = load_env("dev")
        assert resolved is not None

        # Local base wrapped, remote export unwrapped
        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {"app": {"displayName": "Tracked Base", "rootAgent": "root"}},
        )
        snap = snapshot_overridden_app_values(app_dir, resolved)

        _write_json(
            app_dir / "app.json",
            {"displayName": "Sandbox", "rootAgent": "root"},
        )
        restored = restore_overridden_app_values(app_dir, snap, resolved)
        assert "displayName" in restored
        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert final["displayName"] == "Tracked Base"

    def test_path_traversal_and_local_file_shadowing_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        monkeypatch.chdir(repo)

        # 1. Local file named "dev" must NOT shadow envs/dev/config.yaml
        (repo / "dev").write_text("not: an env\n", encoding="utf-8")
        _write_yaml(
            repo / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "real-dev"}},
        )
        loaded = load_env("dev")
        assert loaded is not None
        assert loaded.gcp.project_id == "real-dev"
        assert (
            loaded.source_path
            == (repo / "envs" / "dev" / "config.yaml").resolve()
        )

        # 2. extends: rejects absolute paths and ../ escaping envs/
        outside_env = _write_yaml(
            tmp_path / "outside.yaml", {"gcp": {"project_id": "evil"}}
        )
        _write_yaml(
            repo / "envs" / "abs_ext" / "config.yaml",
            {"extends": str(outside_env)},
        )
        with pytest.raises(EnvError, match="absolute paths are not allowed"):
            load_env("abs_ext")

        _write_yaml(
            repo / "envs" / "trav_ext" / "config.yaml",
            {"extends": "../../../outside.yaml"},
        )
        with pytest.raises(EnvError, match=r"escapes envs/"):
            load_env("trav_ext")

        # 3. app_dir escaping workspace is rejected
        _write_yaml(
            repo / "envs" / "bad_app_dir" / "config.yaml",
            {"app_dir": "../../outside"},
        )
        with pytest.raises(EnvError, match="outside workspace root"):
            load_env("bad_app_dir")

        # 4. GECX_PROJECT escaping workspace is rejected
        monkeypatch.setenv("GECX_PROJECT", "../outside")
        with pytest.raises(EnvError, match="escapes workspace root"):
            resolve_project_root(repo)
        monkeypatch.delenv("GECX_PROJECT", raising=False)

        # 5. .active-project escaping workspace is rejected
        (repo / ".active-project").write_text("../outside\n", encoding="utf-8")
        with pytest.raises(EnvError, match="escapes workspace root"):
            resolve_project_root(repo)

    def test_child_app_json_wins_over_parent_app_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "parent" / "config.yaml",
            {
                "overrides": {
                    "app.yaml": {
                        "displayName": "From Parent YAML",
                        "modelSettings": {"temperature": 0.2},
                    }
                }
            },
        )
        _write_yaml(
            tmp_path / "envs" / "child" / "config.yaml",
            {
                "extends": "parent",
                "overrides": {
                    "app.json": {
                        "displayName": "From Child JSON",
                    }
                },
            },
        )
        resolved = load_env("child")
        assert resolved is not None
        assert resolved.app_overrides["displayName"] == "From Child JSON"
        assert resolved.app_overrides["modelSettings"] == {"temperature": 0.2}

    def test_extension_precedence_aligned_between_find_and_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_json(
            tmp_path / "envs" / "dev" / "config.json",
            {"gcp": {"project_id": "from-json"}},
        )
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yml",
            {"gcp": {"project_id": "from-yml"}},
        )
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "from-yaml"}},
        )

        loaded = load_env("dev")
        assert loaded is not None
        assert loaded.source_path.name == "config.yaml"
        assert loaded.gcp.project_id == "from-yaml"

        summaries = list_envs()
        assert len(summaries) == 1
        assert summaries[0].path.name == "config.yaml"
        assert "from-yaml" in summaries[0].env_label

    def test_deep_merge_nested_null_tombstone_does_not_insert_empty_dict(
        self,
    ) -> None:
        merged = deep_merge(
            {"displayName": "App"},
            {"absentParent": {"nestedKey": None}},
        )
        assert merged == {"displayName": "App"}
        assert "absentParent" not in merged

    def test_load_structured_file_converts_os_and_decode_errors(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / "missing.yaml"
        with pytest.raises(EnvError, match="Failed to read"):
            _load_structured_file(missing)

        bad_utf8 = tmp_path / "bad.yaml"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        with pytest.raises(EnvError, match="Failed to read"):
            _load_structured_file(bad_utf8)

    def test_env_cli_handles_env_error_in_list_show_diff_validate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()

        # 1. env_list catches EnvError (e.g. bad GECX_PROJECT)
        monkeypatch.setenv("GECX_PROJECT", "../escape")
        with pytest.raises(SystemExit) as exc:
            env_list(argparse.Namespace(json=False))
        assert exc.value.code == 1
        assert "Error:" in capsys.readouterr().err

        # 2. env_validate catches EnvError from list_envs()
        with pytest.raises(SystemExit) as exc:
            env_validate(argparse.Namespace(all=True, name=None, json=False))
        assert exc.value.code == 1
        assert "Error:" in capsys.readouterr().err
        monkeypatch.delenv("GECX_PROJECT", raising=False)

        # 3. env_show --diff catches EnvError from render_app_config_diff
        _write_json(
            tmp_path / "app.json",
            {"displayName": "Base", "rootAgent": "root"},
        )
        _write_yaml(
            tmp_path / "envs" / "bad_diff" / "config.yaml",
            {"overrides": {"app.json": {"displayName": None}}},
        )
        with pytest.raises(SystemExit) as exc:
            env_show(argparse.Namespace(name="bad_diff", json=False, diff=True))
        assert exc.value.code == 1
        assert "displayName" in capsys.readouterr().err

    def test_env_show_prints_env_chain_locked_and_env_file_source(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "p", "location": "us"}},
        )
        _write_yaml(
            tmp_path / "envs" / "qa" / "config.yaml",
            {"extends": "dev", "locked": True, "app_id": "qa-app"},
        )
        _write_json(tmp_path / "envs" / "qa" / "environment.json", {"app": {}})

        env_show(argparse.Namespace(name="qa", json=False, diff=False))
        out = capsys.readouterr().out
        assert "Env: qa -> p/us/qa-app" in out
        assert "Chain     : dev -> qa" in out
        assert "Locked    : true" in out
        assert "(auto)" in out

    def test_gecx_config_app_dir_rejected_in_overrides_and_contained_in_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        monkeypatch.chdir(repo)

        # 1. overrides['gecx-config.json']['app_dir'] is disallowed
        _write_yaml(
            repo / "envs" / "bad_gecx_dir" / "config.yaml",
            {"overrides": {"gecx-config.json": {"app_dir": "../../outside"}}},
        )
        with pytest.raises(EnvError, match="app_dir"):
            load_env("bad_gecx_dir")

        # 2. Base gecx-config.json app_dir escaping workspace is rejected
        _write_json(
            repo / "gecx-config.json",
            {"app_dir": "../../outside"},
        )
        with pytest.raises(EnvError, match="outside workspace root"):
            resolve_runtime_config(None, start_dir=repo)

        # 3. Base gecx-config.json app_dir does NOT expand env vars
        outside = tmp_path / "outside_dir"
        monkeypatch.setenv("OUTSIDE_DIR", str(outside))
        _write_json(
            repo / "gecx-config.json",
            {"app_dir": "${OUTSIDE_DIR}"},
        )
        rt = resolve_runtime_config(None, start_dir=repo)
        assert rt.app_dir == str((repo / "${OUTSIDE_DIR}").resolve())
        assert rt.app_dir != str(outside.resolve())

    def test_child_null_app_override_clears_parent_app_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "parent" / "config.yaml",
            {
                "overrides": {
                    "app.json": {"displayName": "From Parent JSON"},
                }
            },
        )
        _write_yaml(
            tmp_path / "envs" / "child_clear" / "config.yaml",
            {
                "extends": "parent",
                "overrides": {"app.json": None},
            },
        )
        resolved = load_env("child_clear")
        assert resolved is not None
        assert resolved.app_overrides == {}

        # When parent has both app.json and app.yaml, nulling app.json keeps app.yaml
        _write_yaml(
            tmp_path / "envs" / "parent_both" / "config.yaml",
            {
                "overrides": {
                    "app.json": {"displayName": "Parent JSON"},
                    "app.yaml": {"description": "Parent YAML"},
                }
            },
        )
        _write_yaml(
            tmp_path / "envs" / "child_clear_json" / "config.yaml",
            {
                "extends": "parent_both",
                "overrides": {"app.json": None},
            },
        )
        resolved2 = load_env("child_clear_json")
        assert resolved2 is not None
        assert resolved2.app_overrides == {"description": "Parent YAML"}

    def test_guard_env_var_conflict_deduplicates_selectors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "p", "location": "us"}, "app_id": "a"},
        )
        monkeypatch.setenv("CXAS_ENV", "dev")
        env_from_var = load_env(None)
        with pytest.raises(EnvError) as exc_info:
            guard_env_var_conflict(
                env_from_var,
                explicit_to="other-app",
                explicit_selectors={
                    "--to": "other-app",
                    "--project-id": "other-proj",
                },
            )
        msg = str(exc_info.value)
        assert msg.count("--to") == 1
        assert "--project-id 'other-proj'" in msg

    def test_display_name_only_and_null_app_id_do_not_inherit_gecx_deployed_app_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()

        # 1. Short deployed_app_id in gecx-config.json
        _write_json(
            tmp_path / "gecx-config.json",
            {
                "gcp_project_id": "prod-proj",
                "location": "us",
                "deployed_app_id": "prod-app-123",
            },
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice.yaml",
            {
                "gcp": {"project_id": "dev-proj", "location": "us"},
                "display_name": "DA - Alice v2",
            },
        )
        rt_alice = resolve_runtime_config("alice")
        assert rt_alice.project_id == "dev-proj"
        assert rt_alice.location == "us"
        assert rt_alice.display_name == "DA - Alice v2"
        assert rt_alice.app_id is None
        assert rt_alice.app_name is None
        assert "deployed_app_id" not in rt_alice.gecx_config

        # Explicit CLI --app-id still works on top of a display_name-only env
        rt_cli = resolve_runtime_config(
            "alice", cli_overrides={"app_id": "explicit-cli-app"}
        )
        assert rt_cli.app_id == "explicit-cli-app"
        assert (
            rt_cli.app_name
            == "projects/dev-proj/locations/us/apps/explicit-cli-app"
        )

        # 2. Explicit app_id: null (both standalone and inherited through extends)
        _write_yaml(
            tmp_path / "envs" / "base" / "config.yaml",
            {
                "gcp": {"project_id": "dev-proj", "location": "us"},
                "app_id": "base-app",
            },
        )
        _write_yaml(
            tmp_path / "envs" / "cleared" / "config.yaml",
            {"extends": "base", "app_id": None},
        )
        _write_yaml(
            tmp_path / "envs" / "still_cleared" / "config.yaml",
            {"extends": "cleared"},
        )
        _write_yaml(
            tmp_path / "envs" / "restored" / "config.yaml",
            {"extends": "cleared", "app_id": "restored-app"},
        )

        cleared = load_env("cleared")
        assert cleared is not None
        assert cleared.app_id is None
        assert cleared.app_id_explicitly_null is True
        rt_cleared = resolve_runtime_config("cleared")
        assert rt_cleared.app_id is None
        assert rt_cleared.app_name is None
        assert "deployed_app_id" not in rt_cleared.gecx_config

        still_cleared = load_env("still_cleared")
        assert still_cleared is not None
        assert still_cleared.app_id_explicitly_null is True
        rt_still = resolve_runtime_config("still_cleared")
        assert rt_still.app_id is None
        assert rt_still.app_name is None

        restored = load_env("restored")
        assert restored is not None
        assert restored.app_id == "restored-app"
        assert restored.app_id_explicitly_null is False

        # 3. Full cross-project / cross-location deployed_app_id is never inherited
        _write_json(
            tmp_path / "gecx-config.json",
            {
                "gcp_project_id": "prod-proj",
                "location": "us",
                "deployed_app_id": "projects/prod-proj/locations/us/apps/prod-app",
            },
        )
        _write_yaml(
            tmp_path / "envs" / "dev_other_proj" / "config.yaml",
            {"gcp": {"project_id": "dev-proj", "location": "us"}},
        )
        _write_yaml(
            tmp_path / "envs" / "dev_other_loc" / "config.yaml",
            {"gcp": {"project_id": "prod-proj", "location": "europe-west2"}},
        )
        rt_proj = resolve_runtime_config("dev_other_proj")
        assert rt_proj.app_id is None
        assert rt_proj.app_name is None
        assert "deployed_app_id" not in rt_proj.gecx_config

        rt_loc = resolve_runtime_config("dev_other_loc")
        assert rt_loc.app_id is None
        assert rt_loc.app_name is None
        assert "deployed_app_id" not in rt_loc.gecx_config

        # Same project+location full deployed_app_id is still inherited when no
        # display_name or app_id: null is declared.
        _write_yaml(
            tmp_path / "envs" / "same_coords" / "config.yaml",
            {"gcp": {"project_id": "prod-proj", "location": "us"}},
        )
        rt_same = resolve_runtime_config("same_coords")
        assert (
            rt_same.app_name == "projects/prod-proj/locations/us/apps/prod-app"
        )

        # 4. Bare deployed_app_id in gecx-config.json is ALSO dropped when env
        #    overrides gcp.project_id or gcp.location to differ from base_config.
        _write_json(
            tmp_path / "gecx-config.json",
            {
                "gcp_project_id": "prod-proj",
                "location": "us",
                "deployed_app_id": "bare-prod-id",
            },
        )
        rt_bare_proj = resolve_runtime_config("dev_other_proj")
        assert rt_bare_proj.app_id is None
        assert rt_bare_proj.app_name is None
        assert "deployed_app_id" not in rt_bare_proj.gecx_config

        rt_bare_loc = resolve_runtime_config("dev_other_loc")
        assert rt_bare_loc.app_id is None
        assert rt_bare_loc.app_name is None
        assert "deployed_app_id" not in rt_bare_loc.gecx_config

        rt_bare_same = resolve_runtime_config("same_coords")
        assert (
            rt_bare_same.app_name
            == "projects/prod-proj/locations/us/apps/bare-prod-id"
        )

    def test_sibling_environment_json_inherited_across_extends_including_local(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """envs/.local/alice.yaml extending dev inherits envs/dev/environment.json; null opts out."""
        (tmp_path / ".git").mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_ENV", raising=False)

        dev_env_file = _write_json(
            tmp_path / "envs" / "dev" / "environment.json",
            {"variables": {"tier": "dev"}},
        )
        _write_yaml(
            tmp_path / "envs" / "dev" / "config.yaml",
            {"gcp": {"project_id": "dev-p", "location": "us"}, "app_id": "d1"},
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice.yaml",
            {"extends": "dev", "app_id": "alice-1"},
        )
        _write_yaml(
            tmp_path / "envs" / ".local" / "alice_null.yaml",
            {"extends": "dev", "app_id": "alice-2", "env_file": None},
        )
        # envs/.local/environment.json must STILL never be auto-discovered by load_env.
        _write_json(
            tmp_path / "envs" / ".local" / "environment.json",
            {"variables": {"tier": "local-should-not-auto"}},
        )

        alice = load_env("alice")
        assert alice is not None
        assert alice.env_file == dev_env_file.resolve()
        assert alice.env_file_source == "auto"

        alice_null = load_env("alice_null")
        assert alice_null is not None
        assert alice_null.env_file is None
        assert alice_null.env_file_source is None

    def test_evals_report_run_guards_protected_env_when_goldens_included(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """cxas evals report --run --env prod guards protected: true when goldens are enabled."""
        from unittest import mock  # noqa: PLC0415

        from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

        (tmp_path / ".git").mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_ENV", raising=False)
        monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)
        _write_yaml(
            tmp_path / "envs" / "prod" / "config.yaml",
            {
                "protected": True,
                "gcp": {"project_id": "prod-p", "location": "us"},
                "app_id": "prod-a",
            },
        )
        out_dir = str(tmp_path / "reports")

        parser = get_parser()
        # 1. --run (default includes goldens) refuses without --allow-protected
        args_blocked = parser.parse_args(
            [
                "evals",
                "report",
                "--output-dir",
                out_dir,
                "--run",
                "--env",
                "prod",
            ]
        )
        with (
            mock.patch(
                "cxas_scrapi.utils.reporting.generate_combined_report_from_dir"
            ) as mock_gen,
            pytest.raises(SystemExit) as excinfo,
        ):
            args_blocked.func(args_blocked)
        assert excinfo.value.code == 1
        assert "protected env" in capsys.readouterr().err
        mock_gen.assert_not_called()

        # 2. --run --include sims (no goldens mutation) is allowed without --allow-protected
        args_sims = parser.parse_args(
            [
                "evals",
                "report",
                "--output-dir",
                out_dir,
                "--run",
                "--include",
                "sims",
                "--env",
                "prod",
            ]
        )
        with mock.patch(
            "cxas_scrapi.utils.reporting.generate_combined_report_from_dir",
            return_value=str(tmp_path / "report.html"),
        ) as mock_gen2:
            args_sims.func(args_sims)
        mock_gen2.assert_called_once()

        # 3. --run --allow-protected succeeds
        args_ok = parser.parse_args(
            [
                "evals",
                "report",
                "--output-dir",
                out_dir,
                "--run",
                "--env",
                "prod",
                "--allow-protected",
            ]
        )
        with mock.patch(
            "cxas_scrapi.utils.reporting.generate_combined_report_from_dir",
            return_value=str(tmp_path / "report.html"),
        ) as mock_gen3:
            args_ok.func(args_ok)
        mock_gen3.assert_called_once()


class TestBuildSchemaExtensions:
    """Tests for namespace, env_vars, models, and distributions in envs.py."""

    def test_child_env_vars_secret_warning_emitted_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "base" / "config.yaml", {"namespace": "x"}
        )
        _write_yaml(
            tmp_path / "envs" / "child" / "config.yaml",
            {"extends": "base", "env_vars": {"api_key": "hardcoded-secret"}},
        )
        resolved = load_env("child")
        assert resolved is not None
        assert len(resolved.warnings) == 1
        assert "env_vars.api_key" in resolved.warnings[0]

    def test_namespace_env_vars_models_and_distributions_merge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "base" / "config.yaml",
            {
                "namespace": "acme-base",
                "gcp": {"project_id": "base-proj", "location": "us"},
                "env_vars": {"region": "us-central1", "keep": "yes"},
                "models": {
                    "default": {
                        "agent": {
                            "model": "gemini-2.5-flash",
                            "temperature": 0.2,
                        },
                        "guardrail": {"model": "gemini-2.5-flash-lite"},
                        "data_store": {"model": "gemini-2.5-flash"},
                    }
                },
                "distributions": {
                    "brand_a": {
                        "app_id": "${namespace}-brand-a",
                        "gcp": {"project_id": "a-proj", "location": "us"},
                        "env_vars": {"tier": "gold"},
                        "manifests": [
                            "manifests/profiles/brand_a/identity.yaml",
                            "manifests/profiles/brand_a/channel_policy.yaml",
                        ],
                        "deployments": {
                            "web": {
                                "deployment_id": "dep-web",
                                "channel": "WEB",
                                "modality": "TEXT",
                            }
                        },
                    },
                    "brand_b": {
                        "app_id": "${namespace}-brand-b",
                        "manifests": [
                            "manifests/profiles/brand_b/identity.yaml",
                            "manifests/profiles/brand_b/channel_policy.yaml",
                        ],
                        "deployments": {
                            "api": {
                                "deployment_id": "dep-api",
                                "channel": "API",
                                "modality": "TEXT",
                            }
                        },
                    },
                },
            },
        )
        _write_yaml(
            tmp_path / "envs" / "prod" / "config.yaml",
            {
                "extends": "base",
                "namespace": "acme-prod",
                "env_vars": {"region": "europe-west2"},
                "models": {"default": {"agent": {"temperature": 0.5}}},
                "distributions": {
                    "brand_a": {
                        "deployments": {
                            "voice": {
                                "deployment_id": "dep-voice",
                                "channel": "VOICE_TELEPHONY",
                                "modality": "AUDIO",
                                "model_settings": {
                                    "model": "gemini-live-2.5-flash"
                                },
                            }
                        }
                    },
                    "brand_b": None,
                },
            },
        )

        resolved = load_env("prod")
        assert resolved is not None
        assert resolved.namespace == "acme-prod"
        assert resolved.env_vars == {"region": "europe-west2", "keep": "yes"}
        assert resolved.models["default"]["agent"] == {
            "model": "gemini-2.5-flash",
            "temperature": 0.5,
        }
        assert list(resolved.distributions) == ["brand_a"]
        dist_a = resolved.distributions["brand_a"]
        assert dist_a.app_id == "acme-prod-brand-a"
        assert dist_a.gcp is not None
        assert dist_a.gcp.project_id == "a-proj"
        assert dist_a.env_vars == {"tier": "gold"}
        assert set(dist_a.deployments) == {"web", "voice"}
        assert dist_a.deployments["voice"].model_settings == {
            "model": "gemini-live-2.5-flash"
        }
        assert resolved.to_dict()["namespace"] == "acme-prod"

    @pytest.mark.parametrize(
        ("cfg", "match"),
        [
            ({"namespace": "   "}, "namespace"),
            ({"env_vars": "not-a-dict"}, "env_vars"),
            ({"models": {"unknown": {}}}, "unsupported key.*models"),
            (
                {"models": {"default": {"bad_target": {}}}},
                "unsupported key.*models.default",
            ),
            (
                {
                    "distributions": {
                        "brand_a": {
                            "app_id": "${namespace}-a",
                            "manifests": ["m.yaml"],
                            "deployments": {
                                "web": {
                                    "deployment_id": "d1",
                                    "channel": "WEB",
                                    "modality": "TEXT",
                                }
                            },
                        }
                    }
                },
                "namespace",
            ),
            (
                {
                    "distributions": {
                        "brand_a": {
                            "app_id": "app-a",
                            "manifests": [],
                            "deployments": {
                                "web": {
                                    "deployment_id": "d1",
                                    "channel": "WEB",
                                    "modality": "TEXT",
                                }
                            },
                        }
                    }
                },
                "manifests",
            ),
            (
                {
                    "distributions": {
                        "brand_a": {
                            "app_id": "app-a",
                            "manifests": ["m.yaml"],
                            "deployments": {
                                "web": {
                                    "deployment_id": "",
                                    "channel": "WEB",
                                    "modality": "TEXT",
                                }
                            },
                        }
                    }
                },
                "deployment_id",
            ),
        ],
    )
    def test_build_schema_validation_errors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        cfg: dict[str, Any],
        match: str,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(tmp_path / "envs" / "bad" / "config.yaml", cfg)
        with pytest.raises(EnvError, match=match):
            load_env("bad")

    def test_extends_preserves_null_tombstones_in_models_and_distributions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_yaml(
            tmp_path / "envs" / "base" / "config.yaml",
            {
                "models": {
                    "default": {
                        "agent": {
                            "model": "gemini-2.5-flash",
                            "temperature": 0.2,
                        }
                    }
                },
                "distributions": {
                    "brand_a": {
                        "app_id": "app-a",
                        "manifests": [
                            "manifests/profiles/brand_a/identity.yaml"
                        ],
                        "deployments": {
                            "web": {
                                "deployment_id": "dep-web",
                                "channel": "DIGITAL_APP",
                                "modality": "TEXT",
                                "model_settings": {
                                    "model": "gemini-2.5-flash",
                                    "temperature": 0.4,
                                },
                            }
                        },
                    }
                },
            },
        )
        _write_yaml(
            tmp_path / "envs" / "prod" / "config.yaml",
            {
                "extends": "base",
                "models": {"default": {"agent": {"temperature": None}}},
                "distributions": {
                    "brand_a": {
                        "deployments": {
                            "web": {"model_settings": {"temperature": None}}
                        }
                    }
                },
            },
        )
        monkeypatch.chdir(tmp_path)
        resolved = load_env("prod")
        assert resolved is not None
        assert resolved.models["default"]["agent"]["temperature"] is None
        ms = resolved.distributions["brand_a"].deployments["web"].model_settings
        assert ms is not None
        assert ms["temperature"] is None

    def test_pinned_nonexistent_project_root_raises_env_error(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(EnvError, match="Pinned project_root"):
            load_env("prod", project_root=tmp_path / "does_not_exist")

    def test_models_direct_pins_merge_tombstones_and_coexist_with_defaults(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        base_models = {
            "agent": "gemini-2.5-pro",
            "guardrail": "gemini-2.5-flash-lite",
            "data_store": "gemini-2.5-flash",
            "default": {"agent": {"temperature": 0.2}},
        }
        _write_yaml(
            tmp_path / "envs" / "base" / "config.yaml", {"models": base_models}
        )
        _write_yaml(
            tmp_path / "envs" / "child" / "config.yaml",
            {
                "extends": "base",
                "models": {"agent": "gemini-3-flash", "data_store": None},
            },
        )
        base_env = load_env("base")
        child_env = load_env("child")
        assert base_env is not None
        assert child_env is not None
        assert base_env.models == base_models
        assert child_env.models == {
            **base_models,
            "agent": "gemini-3-flash",
            "data_store": None,
        }

    @pytest.mark.parametrize(
        ("slot", "bad_value"),
        [
            ("agent", True),
            ("agent", 42),
            ("agent", {"model": "gemini-2.5-flash"}),
            ("agent", ""),
            ("agent", "   "),
            ("guardrail", False),
            ("guardrail", []),
            ("data_store", "  \t  "),
            ("data_store", 3.14),
        ],
    )
    def test_models_direct_pins_reject_invalid_values(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        slot: str,
        bad_value: Any,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / "envs" / "bad_pin" / "config.yaml",
            {"models": {slot: bad_value}},
        )
        with pytest.raises(EnvError, match=rf"models\.{slot}"):
            load_env("bad_pin")

    def test_locked_configured_tracks_explicit_and_inherited_locked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        cases = (
            ("unset", {"gcp": {"project_id": "p"}}, (False, False)),
            ("explicit_false", {"locked": False}, (False, True)),
            ("explicit_true", {"locked": True}, (True, True)),
            ("inherited_true", {"extends": "explicit_true"}, (True, True)),
            (
                "overridden_false",
                {"extends": "explicit_true", "locked": False},
                (False, True),
            ),
        )
        for name, cfg, _ in cases:
            _write_yaml(tmp_path / "envs" / name / "config.yaml", cfg)
        for name, _, expected in cases:
            env = load_env(name)
            assert env is not None
            assert (env.locked, env.locked_configured) == expected

    def test_distribution_draft_member_and_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        write_dist_env(tmp_path, "base", {"brand_a": ("dep-d", "dep-v")})
        ov = {"brand_a": {"draft_member": "voice_telephony"}}
        cl = {"brand_a": {"draft_member": None}}
        cfgs = (
            (
                "inherited",
                {"extends": "base", "namespace": "acme-i"},
                "digital_app",
            ),
            (
                "overridden",
                {"extends": "base", "namespace": "acme-o", "distributions": ov},
                "voice_telephony",
            ),
            (
                "cleared",
                {"extends": "base", "namespace": "acme-c", "distributions": cl},
                None,
            ),
        )
        for name, cfg, _ in cfgs:
            _write_yaml(tmp_path / f"envs/{name}/config.yaml", cfg)
        for name, exp in (
            ("base", "digital_app"),
            *((n, e) for n, _, e in cfgs),
        ):
            e = load_env(name)
            assert e is not None
            d = e.to_dict()["distributions"]["brand_a"]
            assert (
                e.distributions["brand_a"].draft_member,
                d.get("draft_member"),
            ) == (
                exp,
                exp,
            )
            assert ("draft_member" in d) is (exp is not None)
        bad = (
            (
                {"draft_member": "missing"},
                "draft_member.*must match a declared",
            ),
            ({"draft_member": "   "}, "draft_member.*non-empty string"),
            ({"draft_member": 123}, "draft_member.*non-empty string"),
            (
                {"deployments": two_channel_deployments("dup", "dup")},
                "duplicate deployment_id 'dup'",
            ),
        )
        base_d = {
            "app_id": "a",
            "manifests": ["m.yaml"],
            "deployments": two_channel_deployments(),
        }
        for patch_d, match in bad:
            cfg = {"distributions": {"brand_a": {**base_d, **patch_d}}}
            _write_yaml(tmp_path / "envs/bad/config.yaml", cfg)
            with pytest.raises(EnvError, match=match):
                load_env("bad")
