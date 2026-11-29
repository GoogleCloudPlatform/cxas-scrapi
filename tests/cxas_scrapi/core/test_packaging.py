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

"""Unit tests for deterministic CXAS app ZIP packaging."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cxas_scrapi.core.packaging import package_app_archive

if TYPE_CHECKING:
    from pathlib import Path


def _make_app(
    tmp_path: Path,
    name: str = "app",
    *,
    app_cfg: dict[str, Any] | str = "{}",
    cfg_name: str = "app.json",
    files: dict[str, str | bytes] | None = None,
    env: dict[str, Any] | None = None,
) -> tuple[Path, Path | None]:
    app_dir = tmp_path / name
    app_dir.mkdir(parents=True, exist_ok=True)
    cfg_text = (
        app_cfg
        if isinstance(app_cfg, str)
        else (
            yaml.safe_dump(app_cfg, sort_keys=False)
            if cfg_name.endswith((".yaml", ".yml"))
            else json.dumps(app_cfg)
        )
    )
    (app_dir / cfg_name).write_text(cfg_text, encoding="utf-8")
    for rel, content in (files or {}).items():
        target = app_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    env_file: Path | None = None
    if env is not None:
        env_file = tmp_path / f"{name}_env.json"
        env_file.write_text(json.dumps(env), encoding="utf-8")
    return app_dir, env_file


def test_package_app_archive_roots_and_env_file(tmp_path: Path) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "README.md": "excluded",
            "deployments/web.yaml": "channel: WEB\n",
            "pythonEnvFiles/requirements.txt": "pydantic\n",
            ".github/workflows/ci.yaml": "name: ci\n",
            "tools/t1/__pycache__/mod.cpython-312.pyc": b"pyc",
            "tools/t1/t1.json": "{}",
            "tools/t1/.DS_Store": "x",
        },
        env={"region": "us"},
    )
    zip_path = package_app_archive(app_dir, tmp_path / "out/app.zip", env_file)
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        assert names == sorted(names)
        assert {
            "app.json",
            "pythonEnvFiles/requirements.txt",
            ".github/workflows/ci.yaml",
            "tools/t1/t1.json",
            "environment.json",
        }.issubset(names)
        assert json.loads(zf.read("environment.json")) == {"region": "us"}
        assert "README.md" not in names
        assert "deployments/web.yaml" not in names
        assert not any("__pycache__" in n or ".DS_Store" in n for n in names)


def test_package_app_archive_is_byte_deterministic(tmp_path: Path) -> None:
    zips = []
    for idx, mtime in enumerate((1_600_000_000, 1_750_000_000)):
        app, _ = _make_app(
            tmp_path,
            f"app{idx}",
            app_cfg='{"rootAgent": "a1"}\n',
            files={"agents/a1/instruction.txt": "Hello\n"},
        )
        for p in (app / "app.json", app / "agents/a1/instruction.txt"):
            os.utime(p, (mtime, mtime))
        zips.append(
            package_app_archive(
                app, tmp_path / f"z{idx}.zip", wrapper_dir="agent"
            )
        )
    assert (
        hashlib.sha256(zips[0].read_bytes()).hexdigest()
        == hashlib.sha256(zips[1].read_bytes()).hexdigest()
    )
    with zipfile.ZipFile(zips[0], "r") as zf:
        assert {"agent/app.json", "agent/agents/a1/instruction.txt"}.issubset(
            zf.namelist()
        )


@pytest.mark.parametrize(
    ("cfg_name", "bool_override"),
    [("app.json", True), ("app.json", "true"), ("app.yml", True)],
)
def test_package_resolves_app_env_vars_and_booleans(
    tmp_path: Path, cfg_name: str, bool_override: bool | str
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        cfg_name=cfg_name,
        app_cfg={
            "displayName": "Env App",
            "variableDeclarations": [
                {
                    "name": "api_host",
                    "schema": {"type": "STRING", "default": "$env_var"},
                }
            ],
            "languageSettings": {
                "defaultLanguageCode": "en",
                "enableMultilingualSupport": "$env_var",
            },
        },
        env={
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_host",
                        "schema": {"default": "api.example.com"},
                    }
                ],
                "languageSettings": {
                    "enableMultilingualSupport": bool_override
                },
            }
        },
    )
    with pytest.raises(ValueError, match=r"environment\.json was not found"):
        package_app_archive(app_dir, tmp_path / "missing_env.zip")

    resolved: list[str] = []
    zip_path = package_app_archive(
        app_dir, tmp_path / "out.zip", env_file, resolved_env_vars=resolved
    )
    assert resolved == ["api_host"]
    with zipfile.ZipFile(zip_path, "r") as zf:
        raw = zf.read(cfg_name).decode("utf-8")
        staged = (
            yaml.safe_load(raw)
            if cfg_name.endswith(".yml")
            else json.loads(raw)
        )
    assert (
        staged["variableDeclarations"][0]["schema"]["default"]
        == "api.example.com"
    )
    assert staged["languageSettings"]["enableMultilingualSupport"] is True


def test_package_missing_inputs_and_bad_wrapper_dir(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="App directory not found"):
        package_app_archive(tmp_path / "missing", tmp_path / "out.zip")

    app_dir, _ = _make_app(tmp_path)
    with pytest.raises(FileNotFoundError, match="Environment file not found"):
        package_app_archive(
            app_dir, tmp_path / "out.zip", tmp_path / "missing_env.json"
        )
    for bad_wrapper in ("../../escape", "/etc/evil", "a/../b", r"a\b"):
        with pytest.raises(ValueError, match=r"(?i)wrapper|path|invalid"):
            package_app_archive(
                app_dir, tmp_path / "out.zip", wrapper_dir=bad_wrapper
            )


def test_package_rejects_symlinks_and_unresolved_bool(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("do not overwrite", encoding="utf-8")
    real_app, _ = _make_app(tmp_path, "real_app")

    link_app = tmp_path / "link_app"
    link_app.symlink_to(real_app)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(link_app, tmp_path / "o1.zip")

    link_env = tmp_path / "link_env.json"
    link_env.symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(real_app, tmp_path / "o2.zip", link_env)

    # Symlinked root file, nested file, nested dir, and output_zip target
    app_r = tmp_path / "app_r"
    app_r.mkdir()
    (app_r / "app.json").symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(app_r, tmp_path / "o3.zip")

    app_f, _ = _make_app(tmp_path, "app_f")
    (app_f / "agents/a1").mkdir(parents=True)
    (app_f / "agents/a1/leak.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(app_f, tmp_path / "o4.zip")

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    app_d, _ = _make_app(tmp_path, "app_d")
    (app_d / "agents").mkdir()
    (app_d / "agents/linked").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(app_d, tmp_path / "o5.zip")

    link_zip = tmp_path / "link_out.zip"
    link_zip.symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(real_app, link_zip)
    assert outside.read_text("utf-8") == "do not overwrite"

    # Unresolved boolean placeholder fails fast without writing output_zip
    bool_app, _ = _make_app(
        tmp_path,
        "bool_app",
        app_cfg={
            "displayName": "Bool App",
            "languageSettings": {"enableMultilingualSupport": "$env_var"},
        },
    )
    out_zip = tmp_path / "unresolved_bool.zip"
    with pytest.raises(ValueError, match=r"Unresolved boolean '\$env_var'"):
        package_app_archive(bool_app, out_zip)
    assert not out_zip.exists()


def test_package_resolves_tools_toolsets_and_ignores_external_schema(
    tmp_path: Path,
) -> None:
    external = tmp_path / "external_schema.yaml"
    ext_orig = "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
    external.write_text(ext_orig, encoding="utf-8")

    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/crm_api/openapi.yaml": (
                "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
            ),
            "tools/crm_api/crm_api.json": json.dumps(
                {
                    "displayName": "crm_api",
                    "openApiTool": {
                        "url": "$env_var",
                        "openApiSchema": "tools/crm_api/openapi.yaml",
                    },
                }
            ),
            "tools/ext_api/ext_api.json": json.dumps(
                {
                    "displayName": "ext_api",
                    "openApiTool": {
                        "url": "https://ext.example.com",
                        "openApiSchema": "../external_schema.yaml",
                    },
                }
            ),
            "toolsets/erp_conn/erp_conn.json": json.dumps(
                {
                    "displayName": "erp_conn",
                    "connectorToolset": {"connection": "$env_var"},
                }
            ),
        },
        env={
            "tools": {
                "crm_api": {
                    "openApiTool": {"url": "https://crm.prod.example.com"}
                }
            },
            "toolsets": {
                "erp_conn": {
                    "connectorToolset": {
                        "connection": (
                            "projects/demo/locations/us-central1/"
                            "connections/erp-prod"
                        )
                    }
                }
            },
        },
    )

    resolved_tools: list[str] = []
    zip_path = package_app_archive(
        app_dir,
        tmp_path / "tools.zip",
        env_file,
        resolved_tool_env_vars=resolved_tools,
    )
    assert resolved_tools == [
        "crm_api.openApiTool.url",
        "erp_conn.connectorToolset.connection",
    ]
    with zipfile.ZipFile(zip_path, "r") as zf:
        tool = json.loads(zf.read("tools/crm_api/crm_api.json"))
        schema = zf.read("tools/crm_api/openapi.yaml").decode("utf-8")
        ts = json.loads(zf.read("toolsets/erp_conn/erp_conn.json"))
    assert tool["openApiTool"]["url"] == "https://crm.prod.example.com"
    assert "https://crm.prod.example.com" in schema
    assert "$env_var" not in schema
    assert ts["connectorToolset"]["connection"].endswith("connections/erp-prod")
    # External schema is never read, modified, or packaged
    assert external.read_text("utf-8") == ext_orig


def test_package_rejects_output_zip_aliases_and_stages_confined_schema(
    tmp_path: Path,
) -> None:
    shared_schema = tmp_path / "shared.yaml"
    shared_orig = "openapi: 3.0.0\ninfo:\n  title: Shared\n"
    shared_schema.write_text(shared_orig, encoding="utf-8")

    schema_orig = "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
    app_dir, env_file = _make_app(
        tmp_path,
        app_cfg={"displayName": "Safe App"},
        files={
            ".github/workflows/ci.yaml": "name: ci\n",
            "schemas/search.yaml": schema_orig,
            "tools/search_api/search_api.json": json.dumps(
                {
                    "displayName": "search_api",
                    "openApiTool": {
                        "url": "$env_var",
                        "openApiSchema": "schemas/search.yaml",
                    },
                }
            ),
            "tools/ext_api/ext_api.json": json.dumps(
                {
                    "displayName": "ext_api",
                    "openApiTool": {
                        "url": "https://api.example.com",
                        "openApiSchema": "../shared.yaml",
                    },
                }
            ),
        },
        env={
            "tools": {
                "search_api": {
                    "openApiTool": {"url": "https://search.prod.example.com"}
                }
            }
        },
    )
    app_json = app_dir / "app.json"
    app_orig = app_json.read_text("utf-8")
    schema_file = app_dir / "schemas/search.yaml"
    hardlink_zip = tmp_path / "hardlink.zip"
    os.link(app_json, hardlink_zip)

    bad_targets = [
        app_dir,
        app_json,
        env_file,
        app_dir / "tools/out.zip",
        app_dir / ".github/workflows/out.zip",
        app_dir / "APP.JSON",
        app_dir / "APP.YAML",
        app_dir / "TOOLS/out.zip",
        hardlink_zip,
        shared_schema,
        schema_file,
        app_dir / "SCHEMAS/SEARCH.YAML",
    ]
    for target in bad_targets:
        assert target is not None
        with pytest.raises(ValueError, match="output_zip"):
            package_app_archive(app_dir, target, env_file)
    assert app_json.read_text("utf-8") == app_orig
    assert shared_schema.read_text("utf-8") == shared_orig
    assert schema_file.read_text("utf-8") == schema_orig

    # Confined outside-root schema is staged & resolved, and top-level non-root zip is allowed
    wrapped = package_app_archive(
        app_dir, app_dir / "profile_1_web.zip", env_file, wrapper_dir="agent"
    )
    with zipfile.ZipFile(wrapped, "r") as zf:
        staged_schema = zf.read("agent/schemas/search.yaml").decode("utf-8")
    assert "https://search.prod.example.com" in staged_schema
    assert "$env_var" not in staged_schema
    assert schema_file.read_text("utf-8") == schema_orig

    empty_env = tmp_path / "empty_env.json"
    empty_env.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="search_api"):
        package_app_archive(app_dir, tmp_path / "missing_env.zip", empty_env)
