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

"""Unit tests for cxas_scrapi.utils.targets and foundry config integration."""

from __future__ import annotations

import argparse
import builtins
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from cxas_scrapi.cli.target_cli import (
    target_list,
    target_show,
    target_validate,
)
from cxas_scrapi.utils.targets import (
    ENV_ALLOW_PROTECTED_VAR,
    ProtectedTargetError,
    TargetCycleError,
    TargetError,
    TargetNotFoundError,
    _find_workspace_root,
    _load_structured_file,
    apply_app_overrides_in_dir,
    deep_merge,
    guard_env_target_conflict,
    guard_protected_mutation,
    list_targets,
    load_target,
    merge_app_config_data,
    render_app_config_diff,
    render_gecx_config_diff,
    resolve_project_root,
    resolve_runtime_config,
    restore_overridden_app_values,
    snapshot_overridden_app_values,
    validate_target,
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
    """Target discovery order and multi-project isolation."""

    def test_explicit_file_path_takes_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        custom = _write_yaml(
            tmp_path / "custom" / "my.yml",
            {
                "target": {
                    "project_id": "explicit-proj",
                    "location": "us",
                    "app_id": "app-1",
                }
            },
        )
        prof = load_target(str(custom))
        assert prof is not None
        assert prof.source_path == custom.resolve()
        assert prof.target.project_id == "explicit-proj"
        assert prof.source_kind == "cli"

    def test_named_profile_supports_yml_yaml_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "a.yml",
            {"target": {"project_id": "p-a"}},
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "b.yaml",
            {"target": {"project_id": "p-b"}},
        )
        _write_json(
            tmp_path / ".cxas" / "targets" / "c.json",
            {"target": {"project_id": "p-c"}},
        )

        assert load_target("a").target.project_id == "p-a"  # type: ignore[union-attr]
        assert load_target("b").target.project_id == "p-b"  # type: ignore[union-attr]
        assert load_target("c").target.project_id == "p-c"  # type: ignore[union-attr]

    def test_env_var_cxas_profile_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "dev-proj", "location": "us"}},
        )
        monkeypatch.setenv("CXAS_TARGET", "dev")

        prof = load_target(None)
        assert prof is not None
        assert prof.name == "dev"
        assert prof.source_kind == "env"
        assert prof.target.project_id == "dev-proj"

    def test_returns_none_when_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        assert load_target(None) is None

    def test_active_project_isolates_sibling_profiles(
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
            tmp_path / "proj_a" / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "proj-a-dev"}},
        )
        _write_yaml(
            tmp_path / "proj_b" / ".cxas" / "targets" / "only_b.yml",
            {"target": {"project_id": "proj-b-only"}},
        )

        # Active project is proj_a: sees proj_a's dev, NOT proj_b's only_b.
        prof_a = load_target("dev")
        assert prof_a is not None
        assert prof_a.target.project_id == "proj-a-dev"
        with pytest.raises(TargetNotFoundError):
            load_target("only_b")

        # Switching via GECX_PROJECT env var isolates to proj_b.
        monkeypatch.setenv("GECX_PROJECT", "proj_b")
        prof_b = load_target("only_b")
        assert prof_b is not None
        assert prof_b.target.project_id == "proj-b-only"
        with pytest.raises(TargetNotFoundError):
            load_target("dev")


class TestInheritanceAndCycles:
    """Single inheritance (`extends`) and cycle detection."""

    def test_extends_merges_target_overrides_and_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {
                "protected": False,
                "target": {
                    "project_id": "dev-proj",
                    "location": "europe-west2",
                    "app_id": "base-app",
                },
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
            tmp_path / ".cxas" / "targets" / "alice.local.yml",
            {
                "extends": "dev",
                "target": {
                    "app_id": "personal-v2",
                    "display_name": "DA - Alice v2",
                },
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

        prof = load_target("alice.local")
        assert prof is not None
        assert len(prof.chain) == 2
        assert prof.target.project_id == "dev-proj"
        assert prof.target.location == "europe-west2"
        assert prof.target.app_id == "personal-v2"
        assert prof.target.display_name == "DA - Alice v2"
        assert prof.app_dir == (tmp_path / "src/agent").resolve()
        assert prof.app_overrides == {
            "displayName": "DA - Alice v2",
            "modelSettings": {
                "model": "gemini-2.5-pro",
                "temperature": 0.2,
            },
        }
        gecx = prof.resolve_gecx_config({"gcs_bucket": "gs://from-base"})
        assert gecx["gcp_project_id"] == "dev-proj"
        assert gecx["location"] == "europe-west2"
        assert gecx["deployed_app_id"] == "personal-v2"
        assert gecx["model"] == "gemini-2.5-pro"
        # Child null tombstone is preserved through inheritance and deletes the
        # key from base gecx-config.json when resolved.
        assert prof.gecx_config_overrides["gcs_bucket"] is None
        assert "gcs_bucket" not in gecx

    def test_extends_cycle_detection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(tmp_path / ".cxas" / "targets" / "a.yml", {"extends": "b"})
        _write_yaml(tmp_path / ".cxas" / "targets" / "b.yml", {"extends": "a"})

        with pytest.raises(TargetCycleError, match="a -> b -> a"):
            load_target("a")


class TestGuardrailsAndValidation:
    """Protected target guard, --to conflict, whitelist, secret hygiene."""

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
            tmp_path / ".cxas" / "targets" / "prod.yml",
            {
                "protected": True,
                "target": {
                    "project_id": "prod-proj",
                    "location": "us",
                    "app_id": "prod-app",
                },
            },
        )
        prof = load_target("prod")
        assert prof is not None

        with pytest.raises(ProtectedTargetError, match="CXAS_ALLOW_PROTECTED"):
            guard_protected_mutation(prof, command="push")
        out = capsys.readouterr().out
        assert "Target: prod -> prod-proj/us/prod-app" in out

        # Bare CI=true must NOT bypass protected target guard
        monkeypatch.setenv("CI", "true")
        with pytest.raises(ProtectedTargetError, match="protected target"):
            guard_protected_mutation(prof, command="push", print_banner=False)
        assert capsys.readouterr().out == ""

        # Allowed with --allow-protected (and print_banner=False suppresses banner)
        guard_protected_mutation(
            prof, command="push", allow_protected=True, print_banner=False
        )
        assert capsys.readouterr().out == ""

        # Allowed with explicit CXAS_ALLOW_PROTECTED=1
        monkeypatch.setenv(ENV_ALLOW_PROTECTED_VAR, "1")
        guard_protected_mutation(prof, command="push", allow_protected=False)
        assert (
            "Target: prod -> prod-proj/us/prod-app" in capsys.readouterr().out
        )

    def test_env_profile_with_explicit_to_and_selectors_fails_fast(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "p", "location": "us", "app_id": "a"}},
        )
        monkeypatch.setenv("CXAS_TARGET", "dev")
        env_prof = load_target(None)
        with pytest.raises(TargetError, match="CXAS_TARGET"):
            guard_env_target_conflict(env_prof, explicit_to="other-app")

        with pytest.raises(TargetError, match="--app-name"):
            guard_env_target_conflict(
                env_prof,
                explicit_selectors={
                    "--app-name": "projects/p/locations/us/apps/other",
                    "--display-name": None,
                },
            )

        # Falsy selectors do not conflict
        guard_env_target_conflict(
            env_prof,
            explicit_selectors={"--app-name": None, "--display-name": ""},
        )

        # Explicitly passed --target is allowed with --to and selectors
        cli_prof = load_target("dev")
        guard_env_target_conflict(
            cli_prof,
            explicit_to="other-app",
            explicit_selectors={"--app-name": "projects/p/locations/us/apps/x"},
        )

    def test_rejects_duplicate_target_keys_in_gecx_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "bad.yml",
            {
                "target": {"project_id": "p1"},
                "overrides": {
                    "gecx-config.json": {"gcp_project_id": "p2"},
                },
            },
        )
        with pytest.raises(TargetError, match="gcp_project_id"):
            load_target("bad")

    def test_rejects_disallowed_override_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "bad.yml",
            {"overrides": {"environment.json": {"app": {}}}},
        )
        with pytest.raises(TargetError, match="not allowed"):
            load_target("bad")

    def test_warns_on_secret_like_keys_but_allows_safe_tokens_and_refs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "sec.yml",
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
        prof = load_target("sec")
        assert prof is not None
        assert any("api_key" in w for w in prof.warnings)
        assert any("privateKey" in w for w in prof.warnings)
        assert any("x-api-key" in w for w in prof.warnings)
        assert any("Authorization" in w for w in prof.warnings)
        assert not any("maxOutputTokens" in w for w in prof.warnings)
        assert not any("apiKeySecretVersion" in w for w in prof.warnings)
        assert not any("clientSecretVersion" in w for w in prof.warnings)
        assert not any("custom_secret_version" in w for w in prof.warnings)
        assert not any("apiKeyConfig'" in w for w in prof.warnings)
        assert not any("envToken" in w for w in prof.warnings)
        assert not any("bracedApiKey" in w for w in prof.warnings)

    def test_env_file_does_not_expand_env_vars_and_enforces_containment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        outside = tmp_path.parent / "outside_creds.json"
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(outside))

        # Relative path inside workspace works
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"env_file": "sec/dev.env.json"},
        )
        prof = load_target("dev")
        assert prof is not None
        assert prof.env_file == (tmp_path / "sec" / "dev.env.json").resolve()

        # Env var syntax is NOT expanded (treated literally inside project root)
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "envvar.yml",
            {"env_file": "${GOOGLE_APPLICATION_CREDENTIALS}"},
        )
        prof_env = load_target("envvar")
        assert prof_env is not None
        assert prof_env.env_file != outside.resolve()
        assert (
            prof_env.env_file
            == (tmp_path / "${GOOGLE_APPLICATION_CREDENTIALS}").resolve()
        )

        # Traversal escaping workspace raises TargetError
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "escape.yml",
            {"env_file": "../../etc/passwd"},
        )
        with pytest.raises(TargetError, match="outside workspace root"):
            load_target("escape")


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
        with pytest.raises(TargetError, match="displayName"):
            merge_app_config_data(base, {"displayName": None})
        with pytest.raises(TargetError, match="rootAgent"):
            merge_app_config_data(base, {"rootAgent": None})

    def test_null_tombstones_survive_single_and_inherited_profiles(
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
            tmp_path / ".cxas" / "targets" / "single.yml",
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
        single = load_target("single")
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
            tmp_path / ".cxas" / "targets" / "child.yml",
            {
                "extends": "single",
                "overrides": {
                    "app.json": {"displayName": None},
                },
            },
        )
        _, errors, _ = validate_target("child")
        assert any("displayName" in err for err in errors)

    def test_staging_handles_app_yaml_and_optional_app_wrapper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {
                "overrides": {
                    "app.json": {
                        "displayName": "Wrapped Override",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    }
                }
            },
        )
        prof = load_target("dev")
        assert prof is not None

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
        cfg_path, _ = apply_app_overrides_in_dir(staged, prof)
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
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {
                "target": {"project_id": "dev-p"},
                "overrides": {"app.json": {"displayName": "Dev Name"}},
            },
        )
        prof = load_target("dev")
        assert prof is not None
        app_diff = render_app_config_diff(tmp_path, prof)
        assert '-  "displayName": "Base Name"' in app_diff
        assert '+  "displayName": "Dev Name"' in app_diff

        gecx_diff = render_gecx_config_diff(gecx, prof)
        assert "dev-p" in gecx_diff


class TestPullPreservationAndRuntimeConfig:
    """Safe pull --target preservation, list/validate, and foundry config.py."""

    def test_pull_snapshot_and_restore_preserves_base_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {
                "overrides": {
                    "app.json": {
                        "displayName": "Personal Sandbox",
                        "modelSettings": {"model": "gemini-2.5-pro"},
                    }
                }
            },
        )
        prof = load_target("dev")
        assert prof is not None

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
        snap = snapshot_overridden_app_values(app_dir, prof)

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
        restored = restore_overridden_app_values(app_dir, snap, prof)
        assert "displayName" in restored
        assert "modelSettings.model" in restored

        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert final["displayName"] == "Tracked Base"
        assert final["modelSettings"]["model"] == "gemini-2.5-flash"
        # Non-overridden remote edit is kept!
        assert final["modelSettings"]["temperature"] == 0.5

    def test_list_and_validate_targets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "p", "location": "us", "app_id": "a"}},
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "prod.yml",
            {
                "protected": True,
                "target": {
                    "project_id": "p",
                    "location": "us",
                    "app_id": "prod",
                },
            },
        )
        summaries = list_targets()
        names = [s.name for s in summaries]
        assert names == ["dev", "prod"]
        assert summaries[1].protected is True

        prof, errors, _ = validate_target("prod")
        assert prof is not None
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
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {
                "target": {"project_id": "prof-proj", "app_id": "prof-app"},
                "overrides": {"gecx-config.json": {"modality": "audio"}},
            },
        )

        rt = resolve_runtime_config("dev", cli_overrides={"app_id": "cli-app"})
        assert rt.project_id == "prof-proj"
        assert rt.location == "us"
        assert rt.app_id == "cli-app"
        assert rt.modality == "audio"
        assert rt.app_name == "projects/prof-proj/locations/us/apps/cli-app"

    def test_foundry_config_respects_cxas_profile_and_fallback(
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
            proj / ".cxas" / "targets" / "sandbox.yml",
            {
                "target": {
                    "project_id": "sandbox-proj",
                    "location": "europe-west2",
                    "app_id": "sandbox-app",
                },
                "overrides": {"gecx-config.json": {"modality": "audio"}},
            },
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("CXAS_TARGET", "sandbox")
        mod._project_dir = None

        cfg = mod.load_config()
        assert cfg["gcp_project_id"] == "sandbox-proj"
        assert cfg["location"] == "europe-west2"
        assert cfg["deployed_app_id"] == "sandbox-app"
        assert cfg["modality"] == "audio"
        assert (
            mod.load_app_name()
            == "projects/sandbox-proj/locations/europe-west2/apps/sandbox-app"
        )

        # Fail closed when CXAS_TARGET is set and cxas_scrapi cannot be imported
        real_import = builtins.__import__

        def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.startswith("cxas_scrapi"):
                raise ImportError("simulated missing cxas_scrapi")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        with pytest.raises(SystemExit) as exc_info:
            mod.load_config()
        assert exc_info.value.code == 1

        # Graceful fallback when CXAS_TARGET is unset and cxas_scrapi is missing
        monkeypatch.delenv("CXAS_TARGET", raising=False)
        fallback_cfg = mod.load_config()
        assert fallback_cfg["gcp_project_id"] == "base-proj"
        assert fallback_cfg["deployed_app_id"] == "base-app"


class TestReviewFixes:
    """Regression tests for PR #633 review findings."""

    def test_workspace_root_ignores_cxas_dir_and_home_markers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Sub-project .cxas/ does NOT shadow repo .git root when GECX_PROJECT is set
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        proj_a = repo / "proj_a"
        _write_yaml(
            proj_a / ".cxas" / "targets" / "dev.yml",
            {
                "target": {
                    "project_id": "a-proj",
                    "location": "us",
                    "app_id": "a",
                }
            },
        )
        monkeypatch.setenv("GECX_PROJECT", "proj_a")
        resolved_proj, resolved_ws = resolve_project_root(proj_a)
        assert resolved_proj == proj_a.resolve()
        assert resolved_ws == repo.resolve()

        # list_targets() works without re-resolving workspace root into proj_a/proj_a
        summaries = list_targets(proj_a)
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
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {
                "overrides": {
                    "app.json": {
                        "modelSettings": {"model": "gemini-2.5-pro"},
                        "newSection": {"onlyOverride": "sandbox-val"},
                    }
                }
            },
        )
        prof = load_target("dev")
        assert prof is not None

        # Base has modelSettings WITHOUT "model", and NO "newSection" at all
        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Base App",
                "modelSettings": {"temperature": 0.2},
            },
        )
        snap = snapshot_overridden_app_values(app_dir, prof)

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
        restored = restore_overridden_app_values(app_dir, snap, prof)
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
        restore_overridden_app_values(app_dir, snap, prof)
        final2 = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert "newSection" not in final2

    def test_pull_restore_rebuilds_existing_keys_without_missing_when_parent_omitted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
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
        prof = load_target("dev")
        assert prof is not None

        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {
                "displayName": "Base App",
                "modelSettings": {"temperature": 0.3},
            },
        )
        snap = snapshot_overridden_app_values(app_dir, prof)

        # Remote omits modelSettings completely
        _write_json(app_dir / "app.json", {"displayName": "Base App"})
        restored = restore_overridden_app_values(app_dir, snap, prof)
        assert "modelSettings.temperature" in restored
        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert final["modelSettings"] == {"temperature": 0.3}

    def test_pull_restore_handles_wrapped_local_vs_unwrapped_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"overrides": {"app.json": {"displayName": "Sandbox"}}},
        )
        prof = load_target("dev")
        assert prof is not None

        # Local base wrapped, remote export unwrapped
        app_dir = tmp_path / "agent"
        _write_json(
            app_dir / "app.json",
            {"app": {"displayName": "Tracked Base", "rootAgent": "root"}},
        )
        snap = snapshot_overridden_app_values(app_dir, prof)

        _write_json(
            app_dir / "app.json",
            {"displayName": "Sandbox", "rootAgent": "root"},
        )
        restored = restore_overridden_app_values(app_dir, snap, prof)
        assert "displayName" in restored
        final = json.loads((app_dir / "app.json").read_text(encoding="utf-8"))
        assert final["displayName"] == "Tracked Base"

    def test_path_traversal_and_local_file_shadowing_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        monkeypatch.chdir(repo)

        # 1. Local file named "dev" must NOT shadow .cxas/targets/dev.yml
        (repo / "dev").write_text("not: a target\n", encoding="utf-8")
        _write_yaml(
            repo / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "real-dev"}},
        )
        loaded = load_target("dev")
        assert loaded is not None
        assert loaded.target.project_id == "real-dev"
        assert (
            loaded.source_path
            == (repo / ".cxas" / "targets" / "dev.yml").resolve()
        )

        # 2. extends: rejects absolute paths and ../ escaping .cxas/targets/
        outside_target = _write_yaml(
            tmp_path / "outside.yml", {"target": {"project_id": "evil"}}
        )
        _write_yaml(
            repo / ".cxas" / "targets" / "abs_ext.yml",
            {"extends": str(outside_target)},
        )
        with pytest.raises(TargetError, match="absolute paths are not allowed"):
            load_target("abs_ext")

        _write_yaml(
            repo / ".cxas" / "targets" / "trav_ext.yml",
            {"extends": "../../../outside.yml"},
        )
        with pytest.raises(TargetError, match=r"escapes \.cxas/targets/"):
            load_target("trav_ext")

        # 3. app_dir escaping workspace is rejected
        _write_yaml(
            repo / ".cxas" / "targets" / "bad_app_dir.yml",
            {"app_dir": "../../outside"},
        )
        with pytest.raises(TargetError, match="outside workspace root"):
            load_target("bad_app_dir")

        # 4. GECX_PROJECT escaping workspace is rejected
        monkeypatch.setenv("GECX_PROJECT", "../outside")
        with pytest.raises(TargetError, match="escapes workspace root"):
            resolve_project_root(repo)
        monkeypatch.delenv("GECX_PROJECT", raising=False)

        # 5. .active-project escaping workspace is rejected
        (repo / ".active-project").write_text("../outside\n", encoding="utf-8")
        with pytest.raises(TargetError, match="escapes workspace root"):
            resolve_project_root(repo)

    def test_child_app_json_wins_over_parent_app_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "parent.yml",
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
            tmp_path / ".cxas" / "targets" / "child.yml",
            {
                "extends": "parent",
                "overrides": {
                    "app.json": {
                        "displayName": "From Child JSON",
                    }
                },
            },
        )
        prof = load_target("child")
        assert prof is not None
        assert prof.app_overrides["displayName"] == "From Child JSON"
        assert prof.app_overrides["modelSettings"] == {"temperature": 0.2}

    def test_extension_precedence_aligned_between_find_and_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_json(
            tmp_path / ".cxas" / "targets" / "dev.json",
            {"target": {"project_id": "from-json"}},
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yaml",
            {"target": {"project_id": "from-yaml"}},
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "from-yml"}},
        )

        loaded = load_target("dev")
        assert loaded is not None
        assert loaded.source_path.name == "dev.yml"
        assert loaded.target.project_id == "from-yml"

        summaries = list_targets()
        assert len(summaries) == 1
        assert summaries[0].path.name == "dev.yml"
        assert "from-yml" in summaries[0].target_label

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
        missing = tmp_path / "missing.yml"
        with pytest.raises(TargetError, match="Failed to read"):
            _load_structured_file(missing)

        bad_utf8 = tmp_path / "bad.yml"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        with pytest.raises(TargetError, match="Failed to read"):
            _load_structured_file(bad_utf8)

    def test_target_cli_handles_target_error_in_list_show_diff_validate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()

        # 1. target_list catches TargetError (e.g. bad GECX_PROJECT)
        monkeypatch.setenv("GECX_PROJECT", "../escape")
        with pytest.raises(SystemExit) as exc:
            target_list(argparse.Namespace(json=False))
        assert exc.value.code == 1
        assert "Error:" in capsys.readouterr().err

        # 2. target_validate catches TargetError from list_targets()
        with pytest.raises(SystemExit) as exc:
            target_validate(argparse.Namespace(all=True, name=None, json=False))
        assert exc.value.code == 1
        assert "Error:" in capsys.readouterr().err
        monkeypatch.delenv("GECX_PROJECT", raising=False)

        # 3. target_show --diff catches TargetError from render_app_config_diff
        _write_json(
            tmp_path / "app.json",
            {"displayName": "Base", "rootAgent": "root"},
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "bad_diff.yml",
            {"overrides": {"app.json": {"displayName": None}}},
        )
        with pytest.raises(SystemExit) as exc:
            target_show(
                argparse.Namespace(name="bad_diff", json=False, diff=True)
            )
        assert exc.value.code == 1
        assert "displayName" in capsys.readouterr().err

    def test_gecx_config_app_dir_rejected_in_overrides_and_contained_in_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        monkeypatch.chdir(repo)

        # 1. overrides['gecx-config.json']['app_dir'] is disallowed
        _write_yaml(
            repo / ".cxas" / "targets" / "bad_gecx_dir.yml",
            {"overrides": {"gecx-config.json": {"app_dir": "../../outside"}}},
        )
        with pytest.raises(TargetError, match="app_dir"):
            load_target("bad_gecx_dir")

        # 2. Base gecx-config.json app_dir escaping workspace is rejected
        _write_json(
            repo / "gecx-config.json",
            {"app_dir": "../../outside"},
        )
        with pytest.raises(TargetError, match="outside workspace root"):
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
            tmp_path / ".cxas" / "targets" / "parent.yml",
            {
                "overrides": {
                    "app.json": {"displayName": "From Parent JSON"},
                }
            },
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "child_clear.yml",
            {
                "extends": "parent",
                "overrides": {"app.json": None},
            },
        )
        prof = load_target("child_clear")
        assert prof is not None
        assert prof.app_overrides == {}

        # When parent has both app.json and app.yaml, nulling app.json keeps app.yaml
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "parent_both.yml",
            {
                "overrides": {
                    "app.json": {"displayName": "Parent JSON"},
                    "app.yaml": {"description": "Parent YAML"},
                }
            },
        )
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "child_clear_json.yml",
            {
                "extends": "parent_both",
                "overrides": {"app.json": None},
            },
        )
        prof2 = load_target("child_clear_json")
        assert prof2 is not None
        assert prof2.app_overrides == {"description": "Parent YAML"}

    def test_guard_env_target_conflict_deduplicates_selectors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".git").mkdir()
        _write_yaml(
            tmp_path / ".cxas" / "targets" / "dev.yml",
            {"target": {"project_id": "p", "location": "us", "app_id": "a"}},
        )
        monkeypatch.setenv("CXAS_TARGET", "dev")
        env_prof = load_target(None)
        with pytest.raises(TargetError) as exc_info:
            guard_env_target_conflict(
                env_prof,
                explicit_to="other-app",
                explicit_selectors={
                    "--to": "other-app",
                    "--project-id": "other-proj",
                },
            )
        msg = str(exc_info.value)
        assert msg.count("--to") == 1
        assert "--project-id 'other-proj'" in msg
