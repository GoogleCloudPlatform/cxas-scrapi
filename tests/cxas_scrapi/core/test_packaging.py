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

import concurrent.futures
import contextlib
import hashlib
import json
import os
import threading
import zipfile
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core import packaging as packaging_mod
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    MemberSpec,
    artifact_descriptor_path,
)
from cxas_scrapi.core.packaging import package_app_archive
from tests.cxas_scrapi.app_fixtures import make_app_dir as _make_app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_SCHEMA_WITH_ENV_URL = "openapi: 3.0.0\nservers:\n  - url: $env_var\n"
_SYMLINK_ERR = r"(?i)symlink"
_ERP_CONNECTION = "projects/demo/locations/us-central1/connections/erp-prod"


def _tool(name: str, **open_api: str) -> str:
    return json.dumps({"displayName": name, "openApiTool": open_api})


def _tools_env(**urls: str) -> dict[str, object]:
    return {"tools": {n: {"openApiTool": {"url": u}} for n, u in urls.items()}}


def _zip_names(zip_path: Path) -> list[str]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        return zf.namelist()


def _zip_text(zip_path: Path, name: str) -> str:
    with zipfile.ZipFile(zip_path, "r") as zf:
        return zf.read(name).decode("utf-8")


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
    names = _zip_names(zip_path)
    assert names == sorted(names)
    assert {
        "app.json",
        "pythonEnvFiles/requirements.txt",
        ".github/workflows/ci.yaml",
        "tools/t1/t1.json",
        "environment.json",
    }.issubset(names)
    assert json.loads(_zip_text(zip_path, "environment.json")) == {
        "region": "us"
    }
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
    assert zips[0].read_bytes() == zips[1].read_bytes()
    assert {"agent/app.json", "agent/agents/a1/instruction.txt"}.issubset(
        _zip_names(zips[0])
    )


@pytest.mark.parametrize("bool_override", [True, "true"])
def test_package_resolves_app_env_vars_and_booleans(
    tmp_path: Path, bool_override: bool | str
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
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
    staged = json.loads(_zip_text(zip_path, "app.json"))
    assert (
        staged["variableDeclarations"][0]["schema"]["default"]
        == "api.example.com"
    )
    assert staged["languageSettings"]["enableMultilingualSupport"] is True


def test_package_fails_fast_on_bad_inputs(tmp_path: Path) -> None:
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

    no_manifest = tmp_path / "no_manifest_app"
    (no_manifest / "agents/root").mkdir(parents=True)
    (no_manifest / "agents/root/root.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="No recognized app manifest"):
        package_app_archive(no_manifest, tmp_path / "out.zip")

    bool_app, _ = _make_app(
        tmp_path,
        "bool_app",
        app_cfg={"languageSettings": {"enableMultilingualSupport": "$env_var"}},
    )
    with pytest.raises(ValueError, match=r"Unresolved boolean '\$env_var'"):
        package_app_archive(bool_app, tmp_path / "out.zip")
    assert not (tmp_path / "out.zip").exists()


def test_package_allows_confined_in_app_symlinks_and_symlinked_env_file(
    tmp_path: Path,
) -> None:
    shared_inst = "Shared agent prompt.\n"
    shared_sub = "Nested shared content.\n"
    shared_schema = "openapi: 3.0.0\ninfo:\n  title: Shared\n"
    app_dir, real_env = _make_app(
        tmp_path,
        "symlink_app",
        files={
            "shared/inst.txt": shared_inst,
            "shared_dir/sub/prompt.txt": shared_sub,
            "schemas/real.yaml": shared_schema,
            "tools/api/api.json": _tool(
                "api", url="$env_var", openApiSchema="schemas/link.yaml"
            ),
        },
        env=_tools_env(api="https://api.prod.example.com"),
    )
    assert real_env is not None

    # In-app symlinked file
    inst_link = app_dir / "agents/a1/instruction.txt"
    inst_link.parent.mkdir(parents=True, exist_ok=True)
    inst_link.symlink_to(app_dir / "shared/inst.txt")

    # Two in-app symlinks to the same directory (DAG, not a cycle)
    (app_dir / "agents/linked_dir").symlink_to(app_dir / "shared_dir")
    (app_dir / "agents/linked_dir_copy").symlink_to(app_dir / "shared_dir")

    # In-app symlinked OpenAPI schema referenced by a tool manifest
    (app_dir / "schemas/link.yaml").symlink_to(app_dir / "schemas/real.yaml")

    # Symlinked env_file (e.g., Kubernetes secret mount chain outside app_dir)
    secret_dir = tmp_path / "k8s_secret"
    secret_dir.mkdir()
    data_link = secret_dir / "..data"
    data_link.symlink_to(real_env.parent)
    env_link = secret_dir / "environment.json"
    env_link.symlink_to(data_link / real_env.name)

    out_zip = package_app_archive(app_dir, tmp_path / "linked.zip", env_link)
    assert _zip_text(out_zip, "agents/a1/instruction.txt") == shared_inst
    assert _zip_text(out_zip, "agents/linked_dir/sub/prompt.txt") == shared_sub
    assert (
        _zip_text(out_zip, "agents/linked_dir_copy/sub/prompt.txt")
        == shared_sub
    )
    assert _zip_text(out_zip, "schemas/link.yaml") == shared_schema
    tool = json.loads(_zip_text(out_zip, "tools/api/api.json"))
    assert tool["openApiTool"]["url"] == "https://api.prod.example.com"


def test_package_rejects_unsafe_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("do not overwrite", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    real_app, _ = _make_app(tmp_path, "real_app")

    cases: list[tuple[Path, Path]] = []

    # Symlinked output_zip and symlinked sibling artifact descriptor
    (tmp_path / "link_out.zip").symlink_to(outside)
    cases.append((real_app, tmp_path / "link_out.zip"))
    desc_out = tmp_path / "desc_target.zip"
    desc_out.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).symlink_to(outside)
    cases.append((real_app, desc_out))

    # Escaping symlinks inside app_dir (files, dirs, manifest, schema)
    escaping_links = {
        "app.json": outside,
        "agents/a1/leak.txt": outside,
        "agents/linked": outside_dir,
        BUILD_MANIFEST_FILENAME: outside,
        "schemas/link.yaml": outside,
    }
    for idx, (rel, target) in enumerate(escaping_links.items()):
        app, _ = _make_app(
            tmp_path,
            f"escape_app{idx}",
            files={"tools/t/t.json": _tool("t", openApiSchema=f"../../{rel}")},
        )
        link = app / rel
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.exists():
            link.unlink()
        link.symlink_to(target)
        cases.append((app, tmp_path / f"escape{idx}.zip"))

    # Broken symlink inside app_dir
    broken_app, _ = _make_app(tmp_path, "broken_app")
    (broken_app / "agents/a1").mkdir(parents=True)
    (broken_app / "agents/a1/dangling.txt").symlink_to(
        broken_app / "does_not_exist.txt"
    )
    cases.append((broken_app, tmp_path / "broken.zip"))

    # File symlink loop inside app_dir
    loop_app, _ = _make_app(tmp_path, "loop_app")
    (loop_app / "agents/a1").mkdir(parents=True)
    (loop_app / "agents/a1/a.txt").symlink_to(loop_app / "agents/a1/b.txt")
    (loop_app / "agents/a1/b.txt").symlink_to(loop_app / "agents/a1/a.txt")
    cases.append((loop_app, tmp_path / "loop.zip"))

    # Directory symlink cycle inside app_dir
    dir_loop_app, _ = _make_app(tmp_path, "dir_loop_app")
    (dir_loop_app / "agents/a1").mkdir(parents=True)
    (dir_loop_app / "agents/a1/back").symlink_to(dir_loop_app / "agents")
    cases.append((dir_loop_app, tmp_path / "dir_loop.zip"))

    # Symlink inside app_dir pointing to a hidden dotfile
    hidden_link_app, _ = _make_app(
        tmp_path,
        "hidden_link_app",
        files={".secrets/creds.json": '{"token": "secret"}\n'},
    )
    (hidden_link_app / "agents/a1").mkdir(parents=True)
    (hidden_link_app / "agents/a1/leak.json").symlink_to(
        hidden_link_app / ".secrets/creds.json"
    )
    cases.append((hidden_link_app, tmp_path / "hidden_link.zip"))

    for app_dir, out_zip in cases:
        with pytest.raises(ValueError, match=_SYMLINK_ERR):
            package_app_archive(app_dir, out_zip)
        assert out_zip.is_symlink() or not out_zip.exists()
        desc = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
        assert desc.is_symlink() or not desc.exists()
    assert outside.read_text("utf-8") == "do not overwrite"


def test_package_resolves_tools_toolsets_and_rejects_external_schema(
    tmp_path: Path,
) -> None:
    external = tmp_path / "external_schema.yaml"
    external.write_text(_SCHEMA_WITH_ENV_URL, encoding="utf-8")
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/shared.yaml": "openapi: 3.0.0\ninfo:\n  title: Shared\n",
            "tools/rel_api/rel_api.json": _tool(
                "rel_api",
                url="https://rel.example.com",
                openApiSchema="../shared.yaml",
            ),
            "tools/crm_api/openapi.yaml": _SCHEMA_WITH_ENV_URL,
            "tools/crm_api/crm_api.json": _tool(
                "crm_api",
                url="$env_var",
                openApiSchema="tools/crm_api/openapi.yaml",
            ),
            "toolsets/erp_conn/erp_conn.json": json.dumps(
                {
                    "displayName": "erp_conn",
                    "connectorToolset": {"connection": "$env_var"},
                }
            ),
        },
        env={
            **_tools_env(crm_api="https://crm.prod.example.com"),
            "toolsets": {
                "erp_conn": {
                    "connectorToolset": {"connection": _ERP_CONNECTION}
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
    assert "tools/shared.yaml" in _zip_names(zip_path)
    tool = json.loads(_zip_text(zip_path, "tools/crm_api/crm_api.json"))
    assert tool["openApiTool"]["url"] == "https://crm.prod.example.com"
    # Push parity (R1): `$env_var` inside a referenced OpenAPI schema is
    # only rewritten when the manifest's own `url` is not a placeholder;
    # the schema is staged verbatim otherwise (same as `cxas push`).
    assert _zip_text(zip_path, "tools/crm_api/openapi.yaml") == (
        _SCHEMA_WITH_ENV_URL
    )
    ts = json.loads(_zip_text(zip_path, "toolsets/erp_conn/erp_conn.json"))
    assert ts["connectorToolset"]["connection"] == _ERP_CONNECTION

    # External OpenAPI schema reference outside app_dir is rejected
    (app_dir / "tools/ext_api").mkdir()
    (app_dir / "tools/ext_api/ext_api.json").write_text(
        _tool(
            "ext_api",
            url="https://ext.example.com",
            openApiSchema="../../../external_schema.yaml",
        ),
        encoding="utf-8",
    )
    ext_zip = tmp_path / "ext_fail.zip"
    with pytest.raises(
        ValueError,
        match=(
            r"\.\./\.\./\.\./external_schema\.yaml.*tools/ext_api/ext_api\.json"
            r".*escapes"
        ),
    ):
        package_app_archive(app_dir, ext_zip, env_file)
    assert not ext_zip.exists()
    assert external.read_text("utf-8") == _SCHEMA_WITH_ENV_URL


def test_package_rejects_output_zip_aliases_and_stages_confined_schema(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            ".github/workflows/ci.yaml": "name: ci\n",
            "schemas/search.yaml": _SCHEMA_WITH_ENV_URL,
            "tools/search_api/search_api.json": _tool(
                "search_api",
                url="$env_var",
                openApiSchema="schemas/search.yaml",
            ),
        },
        env=_tools_env(search_api="https://search.prod.example.com"),
    )
    app_json = app_dir / "app.json"
    app_orig = app_json.read_text("utf-8")
    schema_file = app_dir / "schemas/search.yaml"
    hardlink_zip = tmp_path / "hardlink.zip"
    os.link(app_json, hardlink_zip)

    assert env_file is not None
    for target in (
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
    ):
        with pytest.raises(ValueError, match="output_zip"):
            package_app_archive(app_dir, target, env_file)
    assert app_json.read_text("utf-8") == app_orig
    assert schema_file.read_text("utf-8") == _SCHEMA_WITH_ENV_URL

    # Confined outside-root schema is staged verbatim (push parity R1) and
    # a top-level non-root zip inside app_dir is allowed.
    wrapped = package_app_archive(
        app_dir, app_dir / "profile_1_web.zip", env_file, wrapper_dir="agent"
    )
    assert _zip_text(wrapped, "agent/schemas/search.yaml") == (
        _SCHEMA_WITH_ENV_URL
    )
    assert schema_file.read_text("utf-8") == _SCHEMA_WITH_ENV_URL

    empty_env = tmp_path / "empty_env.json"
    empty_env.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="search_api"):
        package_app_archive(app_dir, tmp_path / "missing_env.zip", empty_env)


@pytest.mark.parametrize(
    ("ref", "archive_path", "resolved"),
    [
        ("schemas/Order API.yaml", "schemas/Order API.yaml", True),
        ("schema.yaml", "tools/orders/schema.yaml", False),
        ("../../schemas/api.yaml", "schemas/api.yaml", False),
    ],
    ids=["root_rel_with_spaces", "manifest_rel", "parent_rel"],
)
def test_package_stages_openapi_schema_ref_forms(
    tmp_path: Path, ref: str, archive_path: str, resolved: bool
) -> None:
    # Push parity (R1): only app-root-relative schema refs have their
    # `$env_var` content rewritten; manifest-/parent-relative refs are
    # staged verbatim (same as `cxas push`).
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/orders/orders.json": _tool("orders", openApiSchema=ref),
            archive_path: _SCHEMA_WITH_ENV_URL,
        },
        env=_tools_env(orders="https://orders.prod.example.com"),
    )
    resolved_tools: list[str] = []
    out_zip = package_app_archive(
        app_dir,
        tmp_path / "out.zip",
        env_file,
        resolved_tool_env_vars=resolved_tools,
    )
    staged = _zip_text(out_zip, archive_path)
    assert ("https://orders.prod.example.com" in staged) is resolved
    assert ("$env_var" not in staged) is resolved
    assert (app_dir / archive_path).read_text("utf-8") == _SCHEMA_WITH_ENV_URL
    if not resolved:
        assert resolved_tools == []


def test_package_app_archive_ignores_non_manifest_openapi_schema_refs(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        files={
            "tools/my_tool/my_tool.json": json.dumps(
                {"displayName": "my_tool"}
            ),
            "tools/my_tool/example-request.json": _tool(
                "example", openApiSchema="samples/old.yaml"
            ),
            "samples/old.yaml": "openapi: 3.0.0\n",
        },
    )
    names = _zip_names(package_app_archive(app_dir, tmp_path / "a.zip"))
    assert "samples/old.yaml" not in names
    assert "tools/my_tool/example-request.json" in names

    # Absent target referenced only by a non-manifest file must not fail
    (app_dir / "samples/old.yaml").unlink()
    assert "samples/old.yaml" not in _zip_names(
        package_app_archive(app_dir, tmp_path / "b.zip")
    )


def test_package_app_archive_stages_yaml12_unquoted_extensionless_schema(
    tmp_path: Path,
) -> None:
    schema_body = "openapi: 3.0.0\ninfo:\n  title: Norway\n"
    app_dir, _ = _make_app(
        tmp_path,
        files={
            "tools/norway/norway.yaml": (
                "displayName: norway\nopenApiTool:\n  openApiSchema: NO\n"
            ),
            "NO": schema_body,
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "yaml12_no.zip")
    assert _zip_text(out_zip, "NO") == schema_body

    (app_dir / "NO").unlink()
    missing_zip = tmp_path / "yaml12_no_missing.zip"
    with pytest.raises(
        ValueError, match=r"NO.*tools/norway/norway\.yaml.*not found"
    ):
        package_app_archive(app_dir, missing_zip)
    assert not missing_zip.exists()


def test_package_yaml_unquoted_no_verbatim_vs_env_var_rewrite(
    tmp_path: Path,
) -> None:
    verbatim_yaml = "displayName: static_no\ncountry: NO\n"
    env_yaml = (
        "displayName: env_no\ncountry: NO\nopenApiTool:\n  url: $env_var\n"
    )
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/static_no/static_no.yaml": verbatim_yaml,
            "tools/env_no/env_no.yaml": env_yaml,
        },
        env=_tools_env(env_no="https://no.prod.example.com"),
    )
    out_zip = package_app_archive(app_dir, tmp_path / "yaml_no.zip", env_file)

    # Files without `$env_var` stay byte-verbatim in the ZIP (`country: NO`).
    assert _zip_text(out_zip, "tools/static_no/static_no.yaml") == verbatim_yaml

    # Manifests with `$env_var` are rewritten by the shared `utils/env_vars`
    # YAML 1.1 resolver (matching `cxas push`, where unquoted `NO` becomes
    # `false`). Threading YAML 1.2 into `utils/env_vars` is a separate follow-up.
    rewritten = _zip_text(out_zip, "tools/env_no/env_no.yaml")
    assert "https://no.prod.example.com" in rewritten
    assert "country: false" in rewritten


def test_package_app_archive_resolve_env_false_skips_resolution(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        app_cfg={
            "variableDeclarations": [
                {"name": "api_host", "schema": {"default": "$env_var"}}
            ],
        },
        files={"tools/orders/orders.json": _tool("orders", url="$env_var")},
        env={
            "app": {
                "variableDeclarations": [
                    {"name": "api_host", "schema": {"default": "https://a"}}
                ]
            },
            **_tools_env(orders="https://orders.prod.example.com"),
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
    app_data = json.loads(_zip_text(out_zip, "app.json"))
    tool_data = json.loads(_zip_text(out_zip, "tools/orders/orders.json"))
    assert (
        app_data["variableDeclarations"][0]["schema"]["default"] == "$env_var"
    )
    assert tool_data["openApiTool"]["url"] == "$env_var"


@pytest.mark.parametrize(
    "env_payload", ["{not valid json", '["not", "an", "object"]\n']
)
@pytest.mark.parametrize("use_env_file", [True, False])
def test_package_rejects_malformed_or_non_object_env_file(
    tmp_path: Path, env_payload: str, use_env_file: bool
) -> None:
    app_dir, _ = _make_app(tmp_path)
    env_file: Path | None = None
    if use_env_file:
        env_file = tmp_path / "env.json"
        env_file.write_text(env_payload, encoding="utf-8")
    else:
        (app_dir / "environment.json").write_text(env_payload, encoding="utf-8")

    out_zip = tmp_path / "out.zip"
    with pytest.raises(ValueError, match=r"(?i)environment\.json|json|object"):
        package_app_archive(app_dir, out_zip, env_file, wrapper_dir="agent")
    assert not out_zip.exists()


@pytest.mark.parametrize(
    ("app_cfg", "extra_files"),
    [
        (
            {"globalInstruction": ".secrets/creds.json"},
            {".secrets/creds.json": '{"token": "secret"}\n'},
        ),
        (
            {"globalInstruction": ".global.txt"},
            {".global.txt": "Global prompt.\n"},
        ),
        (
            {},
            {
                "agents/root/root.json": json.dumps(
                    {
                        "displayName": "root",
                        "instruction": ".secrets/creds.json",
                    }
                ),
                ".secrets/creds.json": '{"token": "secret"}\n',
            },
        ),
        (
            {},
            {
                "agents/root/root.json": json.dumps(
                    {
                        "displayName": "root",
                        "instruction": "agents/root/.prompt.txt",
                    }
                ),
                "agents/root/.prompt.txt": "Agent prompt.\n",
            },
        ),
        (
            {},
            {
                "agents/root/root.json": json.dumps(
                    {
                        "displayName": "root",
                        "beforeAgentCallbacks": [
                            {"pythonCode": "agents/root/.cb.py"}
                        ],
                    }
                ),
                "agents/root/.cb.py": "def cb(ctx):\n    pass\n",
            },
        ),
        (
            {},
            {
                "tools/search/search.json": json.dumps(
                    {
                        "displayName": "search",
                        "pythonFunction": {
                            "pythonCode": "tools/search/.generated.py"
                        },
                    }
                ),
                "tools/search/.generated.py": "def search():\n    return {}\n",
            },
        ),
        (
            {},
            {
                "tools/api/api.json": _tool(
                    "api", openApiSchema=".secrets/creds.json"
                ),
                ".secrets/creds.json": '{"token": "secret"}\n',
            },
        ),
        (
            {},
            {
                "tools/api/api.json": _tool(
                    "api", openApiSchema="tools/api/.schema.yaml"
                ),
                "tools/api/.schema.yaml": "openapi: 3.0.0\npaths: {}\n",
            },
        ),
        (
            {},
            {
                "guardrails/g1/g1.json": json.dumps(
                    {
                        "displayName": "g1",
                        "codeCallback": {
                            "beforeAgentCallback": {
                                "pythonCode": "guardrails/g1/.hidden_cb.py"
                            }
                        },
                    }
                ),
                "guardrails/g1/.hidden_cb.py": "def cb(ctx):\n    return None\n",
            },
        ),
    ],
    ids=[
        "app_secrets_dir",
        "app_dotfile",
        "agent_instruction_secrets_dir",
        "agent_instruction_dotfile",
        "agent_callback_dotfile",
        "tool_python_dotfile",
        "tool_openapi_secrets_dir",
        "tool_openapi_dotfile",
        "guardrail_callback_dotfile",
    ],
)
def test_package_rejects_hidden_dotfile_manifest_references(
    tmp_path: Path,
    app_cfg: dict[str, Any],
    extra_files: dict[str, str],
) -> None:
    app_dir, _ = _make_app(tmp_path, app_cfg=app_cfg, files=extra_files)
    out_zip = tmp_path / "dot_ref.zip"
    with pytest.raises(ValueError, match=r"hidden dotfiles or dot-directories"):
        package_app_archive(app_dir, out_zip)
    assert not out_zip.exists()
    assert not out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).exists()


def test_package_rejects_env_var_resolved_hidden_dotfile_schema(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            ".secrets/creds.yaml": "secret: value\n",
            "tools/orders/orders.json": _tool(
                "orders", openApiSchema="$env_var"
            ),
        },
        env={
            "tools": {
                "orders": {
                    "openApiTool": {"openApiSchema": ".secrets/creds.yaml"}
                }
            }
        },
    )
    out_zip = tmp_path / "env_dot.zip"
    with pytest.raises(ValueError, match=r"hidden dotfiles or dot-directories"):
        package_app_archive(app_dir, out_zip, env_file)
    assert not out_zip.exists()
    assert not out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).exists()


def test_package_flat_openapi_schema_matches_push_semantics(
    tmp_path: Path,
) -> None:
    # Push parity (R1): a flat OpenAPI document directly under `tools/` is
    # treated as a tool manifest by the shared `$env_var` resolver, so its
    # placeholder must be satisfied from environment.json (same as
    # `cxas push`). Schema-aware skipping is tracked as a follow-up.
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/api.yaml": _SCHEMA_WITH_ENV_URL,
            "tools/search/search.json": _tool(
                "search", url="$env_var", openApiSchema="tools/api.yaml"
            ),
            "tools/other.yaml": "displayName: other\nopenApiTool:\n  url: $env_var\n",
        },
        env=_tools_env(
            search="https://search.example.com",
            other="https://other.example.com",
        ),
    )
    flat_zip = tmp_path / "flat.zip"
    with pytest.raises(ValueError, match=r"Tool 'api'.*environment\.json"):
        package_app_archive(app_dir, flat_zip, env_file, wrapper_dir="agent")
    assert not flat_zip.exists()


def test_package_includes_build_manifest_and_writes_artifact_descriptor(
    tmp_path: Path,
) -> None:
    manifest_text = json.dumps(
        {
            "schema_version": "1.0",
            "member": {
                "profile_id": "brand_alpha",
                "channel": "WEB",
                "environment": "prod",
            },
            "inputs": {},
            "outputs": {},
        }
    )
    app_dir, _ = _make_app(
        tmp_path,
        "built_member_app",
        files={
            BUILD_MANIFEST_FILENAME: manifest_text,
            ".cxas-build-output": "cxas-build\n",
        },
    )
    out_zip = package_app_archive(
        app_dir, tmp_path / "dist/brand_alpha_web.zip", wrapper_dir="agent"
    )
    names = _zip_names(out_zip)
    assert f"agent/{BUILD_MANIFEST_FILENAME}" in names
    assert "agent/.cxas-build-output" not in names
    assert _zip_text(out_zip, f"agent/{BUILD_MANIFEST_FILENAME}") == (
        manifest_text
    )

    loaded = ArtifactDescriptor.load_json(
        out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    )
    assert loaded.zip_sha256 == hashlib.sha256(out_zip.read_bytes()).hexdigest()
    assert (
        loaded.build_manifest_sha256
        == hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
    )
    assert loaded.member == MemberSpec(
        profile_id="brand_alpha", channel="WEB", environment="prod"
    )


def test_package_without_build_manifest_omits_descriptor_member(
    tmp_path: Path,
) -> None:
    plain_app, _ = _make_app(tmp_path, "plain_app")
    plain_zip = package_app_archive(plain_app, tmp_path / "dist/plain.zip")
    plain_desc_path = plain_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    plain_desc = ArtifactDescriptor.load_json(plain_desc_path)
    assert (
        plain_desc.zip_sha256
        == hashlib.sha256(plain_zip.read_bytes()).hexdigest()
    )
    assert plain_desc.build_manifest_sha256 == ""
    assert plain_desc.member is None
    assert "member" not in json.loads(plain_desc_path.read_text("utf-8"))


@pytest.mark.parametrize(
    "bad_manifest",
    [
        "{not valid json",
        json.dumps({"schema_version": "1.0"}),
        json.dumps(
            {
                "schema_version": "9.0",
                "member": {
                    "profile_id": "brand_alpha",
                    "channel": "WEB",
                    "environment": "prod",
                },
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "member": {
                    "profile_id": "brand_alpha",
                    "channel": "WEB",
                    "environment": "prod",
                },
                "provenance": {
                    "app.json": [
                        {
                            "locator": "*",
                            "source_path": "core/app.json",
                            "kind": "not_a_real_kind",
                        }
                    ]
                },
            }
        ),
    ],
    ids=["corrupt_json", "missing_member", "unsupported_major", "bad_kind"],
)
def test_package_rejects_corrupt_or_invalid_build_manifest(
    tmp_path: Path, bad_manifest: str
) -> None:
    app_dir, _ = _make_app(
        tmp_path, files={BUILD_MANIFEST_FILENAME: bad_manifest}
    )
    out_zip = tmp_path / "dist/corrupt.zip"
    with pytest.raises(ValueError, match=r"\.cxas-build-manifest\.json"):
        package_app_archive(app_dir, out_zip)
    assert not out_zip.exists()
    assert not out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).exists()


def test_package_atomic_rerun_failure_preserves_existing_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        files={
            "agents/a1/instruction.txt": "Hello v1\n",
            "tools/t1/t1.json": "{}",
        },
    )
    out_zip = tmp_path / "dist/app.zip"
    desc_path = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    package_app_archive(app_dir, out_zip)
    orig_zip_bytes = out_zip.read_bytes()
    orig_desc_bytes = desc_path.read_bytes()

    # Failure 1: mid-ZIP write crash leaves existing ZIP + descriptor intact
    # and removes temp sibling files.
    real_writestr = zipfile.ZipFile.writestr
    calls = 0

    def _failing_writestr(
        self: zipfile.ZipFile, *args: Any, **kwargs: Any
    ) -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise OSError("simulated disk full")
        real_writestr(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", _failing_writestr)
    with pytest.raises(OSError, match="simulated disk full"):
        package_app_archive(app_dir, out_zip)
    assert out_zip.read_bytes() == orig_zip_bytes
    assert desc_path.read_bytes() == orig_desc_bytes
    assert sorted(p.name for p in out_zip.parent.iterdir()) == [
        desc_path.name,
        out_zip.name,
    ]
    monkeypatch.undo()

    # Failure 2: corrupt manifest on re-run leaves existing artifacts intact.
    (app_dir / BUILD_MANIFEST_FILENAME).write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\.cxas-build-manifest\.json"):
        package_app_archive(app_dir, out_zip)
    assert out_zip.read_bytes() == orig_zip_bytes
    assert desc_path.read_bytes() == orig_desc_bytes
    assert sorted(p.name for p in out_zip.parent.iterdir()) == [
        desc_path.name,
        out_zip.name,
    ]


def test_package_env_var_openapi_schema_staged_resolved_and_protected(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "schemas/api.yaml": _SCHEMA_WITH_ENV_URL,
            "tools/orders/orders.json": _tool(
                "orders", url="$env_var", openApiSchema="$env_var"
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

    # The $env_var-resolved schema path is only known after resolution; it
    # must still be protected as an output_zip target.
    with pytest.raises(ValueError, match="output_zip"):
        package_app_archive(app_dir, schema_file, env_file)
    assert schema_file.read_text("utf-8") == _SCHEMA_WITH_ENV_URL
    assert not schema_file.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).exists()

    resolved_tools: list[str] = []
    out_zip = package_app_archive(
        app_dir,
        tmp_path / "env_schema.zip",
        env_file,
        resolved_tool_env_vars=resolved_tools,
    )
    staged_schema = _zip_text(out_zip, "schemas/api.yaml")
    staged_tool = json.loads(_zip_text(out_zip, "tools/orders/orders.json"))
    assert staged_tool["openApiTool"]["openApiSchema"] == "schemas/api.yaml"
    assert "https://orders.prod.example.com" in staged_schema
    assert "$env_var" not in staged_schema
    assert schema_file.read_text("utf-8") == _SCHEMA_WITH_ENV_URL
    assert {
        "orders.openApiTool.openApiSchema",
        "orders.openApiTool.url",
    } <= set(resolved_tools)


def test_package_rejects_descriptor_overwrite_targets(tmp_path: Path) -> None:
    schema_body = "openapi: 3.0.0\npaths: {}\n"
    app_dir, _ = _make_app(
        tmp_path,
        files={
            "schema.artifact.json": schema_body,
            "tools/t/t.json": _tool("t", openApiSchema="schema.artifact.json"),
        },
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env_alias = out_dir / "pkg.artifact.json"
    env_alias.write_text('{"app": {}}\n', encoding="utf-8")
    dir_zip = out_dir / "dir_case.zip"
    dir_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).mkdir()
    hl_zip = out_dir / "hl.zip"
    os.link(
        app_dir / "app.json", hl_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    )

    for zip_target, env_arg in (
        (out_dir / "pkg.zip", env_alias),
        (app_dir / "schema.zip", None),
        (dir_zip, None),
        (hl_zip, None),
    ):
        with pytest.raises(ValueError, match="artifact descriptor"):
            package_app_archive(app_dir, zip_target, env_arg)
        assert not zip_target.exists()
    assert env_alias.read_text("utf-8") == '{"app": {}}\n'
    assert (app_dir / "schema.artifact.json").read_text("utf-8") == schema_body

    same_zip = out_dir / "same.zip"
    same_zip.write_bytes(b"orig")
    os.link(same_zip, same_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    with pytest.raises(ValueError, match="aliases artifact descriptor"):
        package_app_archive(app_dir, same_zip)
    assert same_zip.read_bytes() == b"orig"


def _install_publish_serialization_hooks(
    monkeypatch: pytest.MonkeyPatch, role: threading.local, events: list[str]
) -> tuple[threading.Event, threading.Event, threading.Event, threading.Event]:
    t1_wrote, allow_t1 = threading.Event(), threading.Event()
    t2_wait, t2_in_zip = threading.Event(), threading.Event()
    orig_lock = packaging_mod.artifact_lock
    orig_zip = packaging_mod._write_deterministic_zip
    orig_desc = packaging_mod._write_artifact_descriptor

    @contextlib.contextmanager
    def _wrapped_lock(
        zip_path: Path | str, *related: Path | str
    ) -> Iterator[None]:
        if getattr(role, "name", "") == "t2":
            t2_wait.set()
        with orig_lock(zip_path, *related):
            yield

    def _wrapped_zip(target: Path, temp_dir: Path, prefix: Any) -> str:
        tag = getattr(role, "name", "")
        if tag == "t2":
            t2_in_zip.set()
        events.append(f"{tag}_zip")
        sha = orig_zip(target, temp_dir, prefix)
        if tag == "t1":
            t1_wrote.set()
            assert allow_t1.wait(timeout=5.0)
        return sha

    def _wrapped_desc(
        d_path: Path, sha: str, member: MemberSpec | None, m_sha: str
    ) -> Path:
        events.append(f"{getattr(role, 'name', '')}_desc")
        return orig_desc(d_path, sha, member, m_sha)

    monkeypatch.setattr(packaging_mod, "artifact_lock", _wrapped_lock)
    monkeypatch.setattr(packaging_mod, "_write_deterministic_zip", _wrapped_zip)
    monkeypatch.setattr(
        packaging_mod, "_write_artifact_descriptor", _wrapped_desc
    )
    return t1_wrote, allow_t1, t2_wait, t2_in_zip


def test_package_concurrent_calls_serialize_publish_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app1, _ = _make_app(tmp_path, "app1", app_cfg={"displayName": "App 1"})
    app2, _ = _make_app(tmp_path, "app2", app_cfg={"displayName": "App 2"})
    out_zip = tmp_path / "dist/shared.zip"
    desc_path = artifact_descriptor_path(out_zip)

    role, events = threading.local(), []
    t1_wrote, allow_t1, t2_wait, t2_in_zip = (
        _install_publish_serialization_hooks(monkeypatch, role, events)
    )

    def _run(tag: str, src: Path) -> Path:
        role.name = tag
        return package_app_archive(src, out_zip)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run, "t1", app1)
        assert t1_wrote.wait(timeout=5.0)
        f2 = pool.submit(_run, "t2", app2)
        assert t2_wait.wait(timeout=5.0)
        assert not t2_in_zip.wait(timeout=0.05)
        allow_t1.set()
        assert (f1.result(timeout=10.0), f2.result(timeout=10.0)) == (
            out_zip.resolve(),
            out_zip.resolve(),
        )

    assert events == ["t1_zip", "t1_desc", "t2_zip", "t2_desc"]
    loaded = ArtifactDescriptor.load_json(desc_path)
    assert loaded.zip_sha256 == hashlib.sha256(out_zip.read_bytes()).hexdigest()
    assert json.loads(_zip_text(out_zip, "app.json")) == {
        "displayName": "App 2"
    }
    assert sorted(p.name for p in out_zip.parent.iterdir()) == [
        desc_path.name,
        out_zip.name,
    ]


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root read-only file test",
)
def test_package_app_archive_handles_read_only_source_files(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        app_cfg={
            "displayName": "ReadOnly App",
            "variableDeclarations": [
                {
                    "name": "api_host",
                    "schema": {"type": "STRING", "default": "$env_var"},
                }
            ],
        },
        files={
            "environment.json": "{}\n",
            "tools/api/api.json": _tool("api", url="$env_var"),
        },
        env={
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_host",
                        "schema": {"default": "api.prod.example.com"},
                    }
                ]
            },
            **_tools_env(api="https://api.prod.example.com"),
        },
    )
    read_only_files = (
        app_dir / "app.json",
        app_dir / "environment.json",
        app_dir / "tools/api/api.json",
    )
    for fpath in read_only_files:
        fpath.chmod(0o444)
    try:
        out_zip = package_app_archive(
            app_dir, tmp_path / "ro_out.zip", env_file, wrapper_dir="agent"
        )
    finally:
        for fpath in read_only_files:
            fpath.chmod(0o644)

    app_data = json.loads(_zip_text(out_zip, "agent/app.json"))
    tool_data = json.loads(_zip_text(out_zip, "agent/tools/api/api.json"))
    assert (
        app_data["variableDeclarations"][0]["schema"]["default"]
        == "api.prod.example.com"
    )
    assert tool_data["openApiTool"]["url"] == "https://api.prod.example.com"
