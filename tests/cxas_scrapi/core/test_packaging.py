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
from typing import TYPE_CHECKING

import pytest
import yaml

from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    MemberSpec,
    descriptor_path_for_archive,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.yaml_utils import Yaml12SafeLoader
from tests.cxas_scrapi.build_fixtures import make_app_dir as _make_app

if TYPE_CHECKING:
    from pathlib import Path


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


def test_package_resolves_tools_toolsets_and_rejects_external_schema(
    tmp_path: Path,
) -> None:
    external = tmp_path / "external_schema.yaml"
    ext_orig = "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
    external.write_text(ext_orig, encoding="utf-8")

    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/shared.yaml": (
                "openapi: 3.0.0\ninfo:\n  title: Shared In App\n"
            ),
            "tools/rel_api/rel_api.json": json.dumps(
                {
                    "displayName": "rel_api",
                    "openApiTool": {
                        "url": "https://rel.example.com",
                        "openApiSchema": "../shared.yaml",
                    },
                }
            ),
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
        assert "tools/shared.yaml" in zf.namelist()
    assert tool["openApiTool"]["url"] == "https://crm.prod.example.com"
    assert "https://crm.prod.example.com" in schema
    assert "$env_var" not in schema
    assert ts["connectorToolset"]["connection"].endswith("connections/erp-prod")

    # External OpenAPI schema reference outside app_dir is rejected
    ext_dir = app_dir / "tools/ext_api"
    ext_dir.mkdir(parents=True)
    (ext_dir / "ext_api.json").write_text(
        json.dumps(
            {
                "displayName": "ext_api",
                "openApiTool": {
                    "url": "https://ext.example.com",
                    "openApiSchema": "../../external_schema.yaml",
                },
            }
        ),
        encoding="utf-8",
    )
    ext_zip = tmp_path / "ext_fail.zip"
    with pytest.raises(
        ValueError,
        match=r"\.\./\.\./external_schema\.yaml.*tools/ext_api/ext_api\.json",
    ):
        package_app_archive(app_dir, ext_zip, env_file)
    assert not ext_zip.exists()
    assert external.read_text("utf-8") == ext_orig


def test_package_rejects_output_zip_aliases_and_stages_confined_schema(
    tmp_path: Path,
) -> None:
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
        schema_file,
        app_dir / "SCHEMAS/SEARCH.YAML",
    ]
    for target in bad_targets:
        assert target is not None
        with pytest.raises(ValueError, match="output_zip"):
            package_app_archive(app_dir, target, env_file)
    assert app_json.read_text("utf-8") == app_orig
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


def test_package_app_archive_fails_fast_on_missing_openapi_schema_file(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "missing_schema_app",
        files={
            "tools/orders/orders.json": json.dumps(
                {
                    "displayName": "orders",
                    "openApiTool": {"openApiSchema": "schemas/api.yaml"},
                }
            )
        },
    )
    out_zip = tmp_path / "missing_schema.zip"
    with pytest.raises(
        ValueError,
        match=r"schemas/api\.yaml.*tools/orders/orders\.json",
    ):
        package_app_archive(app_dir, out_zip)
    assert not out_zip.exists()


def test_package_app_archive_ignores_non_manifest_openapi_schema_refs(
    tmp_path: Path,
) -> None:
    non_manifest = json.dumps(
        {
            "displayName": "example",
            "openApiTool": {"openApiSchema": "samples/old.yaml"},
        }
    )
    app_dir, _ = _make_app(
        tmp_path,
        "non_manifest_app",
        files={
            "tools/my_tool/my_tool.json": json.dumps(
                {"displayName": "my_tool"}
            ),
            "tools/my_tool/example-request.json": non_manifest,
            "samples/old.yaml": "openapi: 3.0.0\n",
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "non_manifest.zip")
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "samples/old.yaml" not in zf.namelist()
        assert "tools/my_tool/example-request.json" in zf.namelist()

    # Absent target referenced only by a non-manifest file must not fail packaging
    (app_dir / "samples/old.yaml").unlink()
    out_zip_absent = package_app_archive(
        app_dir, tmp_path / "non_manifest_absent.zip"
    )
    with zipfile.ZipFile(out_zip_absent, "r") as zf:
        assert "samples/old.yaml" not in zf.namelist()


def test_package_app_archive_rejects_symlinked_and_escaping_openapi_schema(
    tmp_path: Path,
) -> None:
    real_shared = tmp_path / "real_shared.yaml"
    real_orig = "openapi: 3.0.0\ninfo:\n  title: Shared\n"
    real_shared.write_text(real_orig, encoding="utf-8")
    link_shared = tmp_path / "link_shared.yaml"
    link_shared.symlink_to(real_shared)

    app_dir, _ = _make_app(
        tmp_path,
        "outside_symlink_app",
        files={
            "tools/ext/ext.json": json.dumps(
                {
                    "displayName": "ext",
                    "openApiTool": {
                        "openApiSchema": "../../../link_shared.yaml"
                    },
                }
            )
        },
    )

    out_zip = tmp_path / "safe_out.zip"
    with pytest.raises(ValueError, match=r"link_shared\.yaml.*escapes"):
        package_app_archive(app_dir, out_zip)
    assert not out_zip.exists()
    assert real_shared.read_text("utf-8") == real_orig

    # In-app symlink referenced via OpenAPI schema is also rejected
    (app_dir / "schemas").mkdir()
    (app_dir / "schemas/link.yaml").symlink_to(real_shared)
    (app_dir / "tools/ext/ext.json").write_text(
        json.dumps(
            {
                "displayName": "ext",
                "openApiTool": {"openApiSchema": "schemas/link.yaml"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(app_dir, out_zip)
    assert not out_zip.exists()
    assert real_shared.read_text("utf-8") == real_orig


def test_package_app_archive_stages_yaml12_unquoted_extensionless_schema(
    tmp_path: Path,
) -> None:
    schema_body = "openapi: 3.0.0\ninfo:\n  title: Norway\n"
    app_dir, _ = _make_app(
        tmp_path,
        "yaml12_no_schema_app",
        files={
            "tools/norway/norway.yaml": (
                "displayName: norway\nopenApiTool:\n  openApiSchema: NO\n"
            ),
            "NO": schema_body,
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "yaml12_no.zip")
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert zf.read("NO").decode("utf-8") == schema_body

    (app_dir / "NO").unlink()
    missing_zip = tmp_path / "yaml12_no_missing.zip"
    with pytest.raises(ValueError, match=r"NO.*tools/norway/norway\.yaml"):
        package_app_archive(app_dir, missing_zip)
    assert not missing_zip.exists()


def test_package_app_archive_openapi_schema_with_spaces_staged_resolved_and_protected(
    tmp_path: Path,
) -> None:
    schema_rel = "schemas/Order API.yaml"
    schema_orig = "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
    app_dir, env_file = _make_app(
        tmp_path,
        "spaced_schema_app",
        files={
            "tools/orders/orders.json": json.dumps(
                {
                    "displayName": "orders",
                    "openApiTool": {"openApiSchema": schema_rel},
                }
            ),
            schema_rel: schema_orig,
        },
        env={
            "tools": {
                "orders": {
                    "openApiTool": {"url": "https://orders.prod.example.com"}
                }
            }
        },
    )
    schema_file = app_dir / schema_rel

    with pytest.raises(ValueError, match="output_zip"):
        package_app_archive(app_dir, schema_file, env_file)
    assert schema_file.read_text("utf-8") == schema_orig

    out_zip = package_app_archive(
        app_dir, tmp_path / "spaced_schema.zip", env_file
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        staged = zf.read(schema_rel).decode("utf-8")
    assert "https://orders.prod.example.com" in staged
    assert "$env_var" not in staged
    assert schema_file.read_text("utf-8") == schema_orig


def test_package_app_archive_resolves_manifest_relative_openapi_schema(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        "manifest_rel_schema_app",
        files={
            "tools/orders_api/orders_api.json": json.dumps(
                {
                    "displayName": "orders_api",
                    "openApiTool": {"openApiSchema": "schema.yaml"},
                }
            ),
            "tools/orders_api/schema.yaml": (
                "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
            ),
        },
        env={
            "tools": {
                "orders_api": {
                    "openApiTool": {"url": "https://rel.prod.example.com"}
                }
            }
        },
    )
    out_zip = package_app_archive(
        app_dir, tmp_path / "manifest_rel.zip", env_file
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        staged = zf.read("tools/orders_api/schema.yaml").decode("utf-8")
    assert "https://rel.prod.example.com" in staged
    assert "$env_var" not in staged


def test_package_app_archive_resolve_env_false_skips_resolution_with_output_lists(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        "skip_resolve_app",
        app_cfg={
            "displayName": "Skip Resolve App",
            "variableDeclarations": [
                {
                    "name": "api_host",
                    "schema": {"type": "STRING", "default": "$env_var"},
                }
            ],
        },
        files={
            "tools/orders/orders.json": json.dumps(
                {
                    "displayName": "orders",
                    "openApiTool": {"url": "$env_var"},
                }
            )
        },
        env={
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_host",
                        "schema": {"default": "https://app.prod.example.com"},
                    }
                ]
            },
            "tools": {
                "orders": {
                    "openApiTool": {"url": "https://orders.prod.example.com"}
                }
            },
        },
    )
    resolved_app: list[str] = []
    resolved_tools: list[str] = []
    out_zip = package_app_archive(
        app_dir,
        tmp_path / "skip_resolve.zip",
        env_file,
        resolve_env=False,
        resolved_env_vars=resolved_app,
        resolved_tool_env_vars=resolved_tools,
    )
    assert resolved_app == []
    assert resolved_tools == []
    with zipfile.ZipFile(out_zip, "r") as zf:
        app_data = json.loads(zf.read("app.json").decode("utf-8"))
        tool_data = json.loads(
            zf.read("tools/orders/orders.json").decode("utf-8")
        )
    assert (
        app_data["variableDeclarations"][0]["schema"]["default"] == "$env_var"
    )
    assert tool_data["openApiTool"]["url"] == "$env_var"


@pytest.mark.parametrize(
    ("label", "env_payload", "use_env_file"),
    [
        ("malformed_env_file", "{not valid json", True),
        ("non_object_env_file", '["not", "an", "object"]\n', True),
        ("malformed_in_dir_env", "{not valid json", False),
        ("non_object_in_dir_env", '["not", "an", "object"]\n', False),
    ],
)
def test_package_rejects_malformed_or_non_object_env_file_without_placeholders(
    tmp_path: Path, label: str, env_payload: str, use_env_file: bool
) -> None:
    app_dir, _ = _make_app(tmp_path, f"app_{label}")
    env_file: Path | None = None
    if use_env_file:
        env_file = tmp_path / f"{label}.json"
        env_file.write_text(env_payload, encoding="utf-8")
    else:
        (app_dir / "environment.json").write_text(env_payload, encoding="utf-8")

    out_zip = tmp_path / f"{label}.zip"
    with pytest.raises(ValueError, match=r"(?i)environment\.json|json|object"):
        package_app_archive(app_dir, out_zip, env_file, wrapper_dir="agent")
    assert not out_zip.exists()


@pytest.mark.parametrize(
    ("yaml12", "expected_country"),
    [
        (True, "NO"),
        (False, False),
    ],
)
def test_package_app_archive_yaml12_flag_controls_yaml_boolean_coercion(
    tmp_path: Path, yaml12: bool, expected_country: str | bool
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        f"yaml_mode_{yaml12}",
        cfg_name="app.yaml",
        app_cfg=(
            "displayName: Nordic App\n"
            "metadata:\n"
            "  country: NO\n"
            "variableDeclarations:\n"
            "  - name: api_url\n"
            "    schema:\n"
            "      type: STRING\n"
            '      default: "$env_var"\n'
        ),
        env={
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_url",
                        "schema": {"default": "https://api.example.com"},
                    }
                ]
            }
        },
    )
    out_zip = package_app_archive(
        app_dir,
        tmp_path / f"yaml_mode_{yaml12}.zip",
        env_file,
        yaml12=yaml12,
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        parsed = yaml.load(
            zf.read("app.yaml").decode("utf-8"), Loader=Yaml12SafeLoader
        )
    assert parsed["metadata"]["country"] is expected_country or (
        parsed["metadata"]["country"] == expected_country
        and type(parsed["metadata"]["country"]) is type(expected_country)
    )
    assert (
        parsed["variableDeclarations"][0]["schema"]["default"]
        == "https://api.example.com"
    )


def test_package_app_archive_stages_referenced_dot_files_and_rejects_missing(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "dot_refs_app",
        app_cfg={
            "displayName": "Dot Refs App",
            "globalInstruction": ".global.txt",
        },
        files={
            ".global.txt": "Global prompt.\n",
            ".DS_Store": "junk",
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "instruction": "agents/root/.prompt.txt",
                    "beforeAgentCallbacks": [
                        {"pythonCode": "agents/root/.cb.py"}
                    ],
                }
            ),
            "agents/root/.prompt.txt": "Agent prompt.\n",
            "agents/root/.cb.py": "def before_agent_callback(ctx):\n    pass\n",
            "tools/search/search.json": json.dumps(
                {
                    "displayName": "search",
                    "pythonFunction": {
                        "pythonCode": "tools/search/.generated.py"
                    },
                }
            ),
            "tools/search/.generated.py": "def search() -> dict:\n    return {}\n",
            "tools/search/.unreferenced.py": "unused\n",
            "tools/api/api.json": json.dumps(
                {
                    "displayName": "api",
                    "openApiTool": {"openApiSchema": "tools/api/.schema.yaml"},
                }
            ),
            "tools/api/.schema.yaml": "openapi: 3.0.0\npaths: {}\n",
        },
    )

    out_zip = package_app_archive(app_dir, tmp_path / "dot_refs.zip")
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
    assert {
        ".global.txt",
        "agents/root/.prompt.txt",
        "agents/root/.cb.py",
        "tools/search/.generated.py",
        "tools/api/.schema.yaml",
    }.issubset(names)
    assert ".DS_Store" not in names
    assert "tools/search/.unreferenced.py" not in names

    # Missing referenced dot-prefixed file fails fast
    (app_dir / "tools/search/.generated.py").unlink()
    missing_zip = tmp_path / "dot_missing.zip"
    with pytest.raises(
        ValueError,
        match=r"tools/search/\.generated\.py.*tools/search/search\.json",
    ):
        package_app_archive(app_dir, missing_zip)
    assert not missing_zip.exists()


def test_package_app_archive_requires_recognized_app_manifest(
    tmp_path: Path,
) -> None:
    empty_app = tmp_path / "no_manifest_app"
    (empty_app / "agents/root").mkdir(parents=True)
    (empty_app / "agents/root/root.json").write_text("{}", encoding="utf-8")
    out_zip = tmp_path / "no_manifest.zip"
    with pytest.raises(ValueError, match="No recognized app manifest"):
        package_app_archive(empty_app, out_zip)
    assert not out_zip.exists()


def test_package_app_archive_preserves_guardrail_dot_callback_file(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "guardrail_dot_cb",
        files={
            "guardrails/g1/g1.json": json.dumps(
                {
                    "displayName": "g1",
                    "enabled": True,
                    "codeCallback": {
                        "beforeAgentCallback": {
                            "pythonCode": "guardrails/g1/.hidden_cb.py"
                        }
                    },
                }
            ),
            "guardrails/g1/.hidden_cb.py": "def cb(ctx):\n    return None\n",
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "gr_dot.zip")
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
    assert "guardrails/g1/.hidden_cb.py" in names

    (app_dir / "guardrails/g1/.hidden_cb.py").unlink()
    missing_zip = tmp_path / "gr_dot_missing.zip"
    with pytest.raises(
        ValueError,
        match=r"guardrails/g1/\.hidden_cb\.py.*guardrails/g1/g1\.json",
    ):
        package_app_archive(app_dir, missing_zip)
    assert not missing_zip.exists()


def test_package_stages_and_resolves_parent_relative_confined_openapi_schema(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.yaml"
    outside_orig = "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
    outside.write_text(outside_orig, encoding="utf-8")

    app_dir, env_file = _make_app(
        tmp_path,
        "parent_rel_openapi",
        files={
            "schemas/api.yaml": "openapi: 3.0.0\nservers:\n  - url: $env_var\n",
            "tools/search/search.json": json.dumps(
                {
                    "displayName": "search",
                    "openApiTool": {
                        "openApiSchema": "../../schemas/api.yaml",
                    },
                }
            ),
        },
        env={
            "tools": {
                "search": {
                    "openApiTool": {"url": "https://search.prod.example.com"}
                }
            }
        },
    )

    resolved_tools: list[str] = []
    out_zip = package_app_archive(
        app_dir,
        tmp_path / "parent_rel.zip",
        env_file,
        resolved_tool_env_vars=resolved_tools,
    )
    assert resolved_tools == ["search.openApiTool.url"]
    with zipfile.ZipFile(out_zip, "r") as zf:
        staged_schema = zf.read("schemas/api.yaml").decode("utf-8")
    assert "https://search.prod.example.com" in staged_schema
    assert "$env_var" not in staged_schema

    # Escaping ref (../../../outside.yaml) is still rejected
    (app_dir / "tools/search/search.json").write_text(
        json.dumps(
            {
                "displayName": "search",
                "openApiTool": {"openApiSchema": "../../../outside.yaml"},
            }
        ),
        encoding="utf-8",
    )
    esc_zip = tmp_path / "esc.zip"
    with pytest.raises(ValueError, match=r"outside\.yaml.*escapes"):
        package_app_archive(app_dir, esc_zip, env_file)
    assert not esc_zip.exists()
    assert outside.read_text("utf-8") == outside_orig

    # Symlinked ref (../../schemas/link.yaml -> outside.yaml) is still rejected
    (app_dir / "schemas/link.yaml").symlink_to(outside)
    (app_dir / "tools/search/search.json").write_text(
        json.dumps(
            {
                "displayName": "search",
                "openApiTool": {"openApiSchema": "../../schemas/link.yaml"},
            }
        ),
        encoding="utf-8",
    )
    sym_zip = tmp_path / "sym.zip"
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(app_dir, sym_zip, env_file)
    assert not sym_zip.exists()
    assert outside.read_text("utf-8") == outside_orig


_FLAT_SCHEMA_FILES = {
    "tools/api.yaml": (
        "openapi: 3.0.0\ninfo:\n  title: Shared\nservers:\n  - url: $env_var\n"
    ),
    "tools/search/search.json": json.dumps(
        {
            "displayName": "search",
            "openApiTool": {
                "url": "$env_var",
                "openApiSchema": "tools/api.yaml",
            },
        }
    ),
    "tools/other.yaml": ("displayName: other\nopenApiTool:\n  url: $env_var\n"),
}
_FLAT_SCHEMA_ENV = {
    "tools": {
        "search": {"openApiTool": {"url": "https://search.example.com"}},
        "other": {"openApiTool": {"url": "https://other.example.com"}},
    }
}


def _assert_flat_schema_zip(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        schema = zf.read("agent/tools/api.yaml").decode("utf-8")
        search = json.loads(zf.read("agent/tools/search/search.json"))
        other = yaml.safe_load(zf.read("agent/tools/other.yaml"))
    assert "https://search.example.com" in schema
    assert "$env_var" not in schema
    assert search["openApiTool"]["url"] == "https://search.example.com"
    assert other["openApiTool"]["url"] == "https://other.example.com"


def test_package_flat_openapi_schema_resolves_through_referencing_tool(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path, files=_FLAT_SCHEMA_FILES, env=_FLAT_SCHEMA_ENV
    )
    resolved_tools: list[str] = []

    zip_path = package_app_archive(
        app_dir,
        tmp_path / "flat.zip",
        env_file,
        wrapper_dir="agent",
        resolved_tool_env_vars=resolved_tools,
    )

    assert resolved_tools == [
        "other.openApiTool.url",
        "search.openApiTool.url",
    ]
    _assert_flat_schema_zip(zip_path)


def test_package_includes_build_manifest_and_writes_artifact_descriptor(
    tmp_path: Path,
) -> None:
    manifest_payload = {
        "schema_version": "1.0",
        "member": {
            "profile_id": "brand_alpha",
            "channel": "WEB",
            "environment": "prod",
        },
        "inputs": {},
        "outputs": {},
    }
    manifest_text = json.dumps(manifest_payload, indent=2) + "\n"
    app_dir, _ = _make_app(
        tmp_path,
        "built_member_app",
        files={
            BUILD_MANIFEST_FILENAME: manifest_text,
            ".cxas-build-output": "cxas-build\n",
            ".hidden-junk": "skip\n",
        },
    )

    out_zip = package_app_archive(
        app_dir, tmp_path / "dist/brand_alpha_web.zip", wrapper_dir="agent"
    )
    desc_path = descriptor_path_for_archive(out_zip)
    assert desc_path.is_file()

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        assert f"agent/{BUILD_MANIFEST_FILENAME}" in names
        assert "agent/.cxas-build-output" not in names
        assert "agent/.hidden-junk" not in names
        assert zf.read(f"agent/{BUILD_MANIFEST_FILENAME}") == (
            manifest_text.encode("utf-8")
        )

    loaded = ArtifactDescriptor.load_json(desc_path)
    assert loaded.zip_sha256 == hashlib.sha256(out_zip.read_bytes()).hexdigest()
    assert (
        loaded.build_manifest_sha256
        == hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    )
    assert loaded.member == MemberSpec(
        profile_id="brand_alpha", channel="WEB", environment="prod"
    )

    # Without a build manifest, descriptor still writes and round-trips cleanly
    plain_app, _ = _make_app(tmp_path, "plain_app")
    plain_zip = package_app_archive(plain_app, tmp_path / "dist/plain.zip")
    plain_desc = ArtifactDescriptor.load_json(
        descriptor_path_for_archive(plain_zip)
    )
    assert (
        plain_desc.zip_sha256
        == hashlib.sha256(plain_zip.read_bytes()).hexdigest()
    )
    assert plain_desc.build_manifest_sha256 == ""
    assert plain_desc.member.profile_id == "plain_app"

    # Symlinked .cxas-build-manifest.json is rejected
    outside = tmp_path / "outside_manifest.json"
    outside.write_text(manifest_text, encoding="utf-8")
    sym_app, _ = _make_app(tmp_path, "sym_manifest_app")
    (sym_app / BUILD_MANIFEST_FILENAME).symlink_to(outside)
    sym_zip = tmp_path / "dist/sym.zip"
    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        package_app_archive(sym_app, sym_zip)
    assert not sym_zip.exists()
    assert not descriptor_path_for_archive(sym_zip).exists()


def test_package_env_var_openapi_schema_staged_resolved_and_protected(
    tmp_path: Path,
) -> None:
    schema_orig = (
        "openapi: 3.0.0\n"
        "info:\n  title: Dynamic Schema\n"
        "servers:\n  - url: $env_var\n"
    )
    app_dir, env_file = _make_app(
        tmp_path,
        "env_schema_app",
        files={
            "schemas/api.yaml": schema_orig,
            "tools/orders/orders.json": json.dumps(
                {
                    "displayName": "orders",
                    "openApiTool": {
                        "url": "$env_var",
                        "openApiSchema": "$env_var",
                    },
                }
            ),
        },
        env={
            "tools": {
                "orders": {
                    "openApiTool": {
                        "url": "https://orders.prod.example.com",
                        "openApiSchema": "schemas/api.yaml",
                    }
                }
            }
        },
    )
    schema_file = app_dir / "schemas/api.yaml"

    # Passing the $env_var-resolved schema path as output_zip must fail
    # without overwriting the schema file or writing a sibling descriptor.
    for target in (schema_file, app_dir / "SCHEMAS/API.YAML"):
        with pytest.raises(ValueError, match="output_zip"):
            package_app_archive(app_dir, target, env_file)
        assert schema_file.read_text("utf-8") == schema_orig
        assert not descriptor_path_for_archive(target).exists()

    # Normal packaging stages schemas/api.yaml and resolves its internal $env_var.
    resolved_tools: list[str] = []
    out_zip = package_app_archive(
        app_dir,
        tmp_path / "env_schema.zip",
        env_file,
        resolved_tool_env_vars=resolved_tools,
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "schemas/api.yaml" in zf.namelist()
        staged_schema = zf.read("schemas/api.yaml").decode("utf-8")
        staged_tool = json.loads(zf.read("tools/orders/orders.json"))
    assert staged_tool["openApiTool"]["openApiSchema"] == "schemas/api.yaml"
    assert "https://orders.prod.example.com" in staged_schema
    assert "$env_var" not in staged_schema
    assert schema_file.read_text("utf-8") == schema_orig
    assert "orders.openApiTool.openApiSchema" in resolved_tools
    assert "orders.openApiTool.url" in resolved_tools
