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
import errno
import hashlib
import json
import multiprocessing
import os
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

if sys.platform != "win32":
    import fcntl

import pytest
import yaml

from cxas_scrapi.core import packaging
from cxas_scrapi.core.app_tree import iter_category_manifests
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    MemberSpec,
)
from cxas_scrapi.core.packaging import package_app_archive
from tests.cxas_scrapi.app_fixtures import make_app_dir as _make_app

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
        "agent/app.json",
        "agent/.github/workflows/ci.yaml",
        "agent/tools/t1/t1.json",
        "agent/environment.json",
    }.issubset(names)
    assert json.loads(_zip_text(zip_path, "agent/environment.json")) == {
        "region": "us"
    }
    assert "agent/README.md" not in names
    assert "agent/deployments/web.yaml" not in names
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
        zips.append(package_app_archive(app, tmp_path / f"z{idx}.zip"))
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

    zip_path = package_app_archive(app_dir, tmp_path / "out.zip", env_file)
    staged = json.loads(_zip_text(zip_path, "agent/app.json"))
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
    assert _zip_text(out_zip, "agent/agents/a1/instruction.txt") == shared_inst
    assert (
        _zip_text(out_zip, "agent/agents/linked_dir/sub/prompt.txt")
        == shared_sub
    )
    assert (
        _zip_text(out_zip, "agent/agents/linked_dir_copy/sub/prompt.txt")
        == shared_sub
    )
    assert _zip_text(out_zip, "agent/schemas/link.yaml") == shared_schema
    tool = json.loads(_zip_text(out_zip, "agent/tools/api/api.json"))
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

    zip_path = package_app_archive(app_dir, tmp_path / "tools.zip", env_file)
    assert "agent/tools/shared.yaml" in _zip_names(zip_path)
    tool = json.loads(_zip_text(zip_path, "agent/tools/crm_api/crm_api.json"))
    assert tool["openApiTool"]["url"] == "https://crm.prod.example.com"
    # Push parity (R1): `$env_var` inside a referenced OpenAPI schema is
    # only rewritten when the manifest's own `url` is not a placeholder;
    # the schema is staged verbatim otherwise (same as `cxas push`).
    assert _zip_text(zip_path, "agent/tools/crm_api/openapi.yaml") == (
        _SCHEMA_WITH_ENV_URL
    )
    ts = json.loads(
        _zip_text(zip_path, "agent/toolsets/erp_conn/erp_conn.json")
    )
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
        app_dir, app_dir / "profile_1_web.zip", env_file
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
    out_zip = package_app_archive(app_dir, tmp_path / "out.zip", env_file)
    staged = _zip_text(out_zip, f"agent/{archive_path}")
    assert ("https://orders.prod.example.com" in staged) is resolved
    assert ("$env_var" not in staged) is resolved
    assert (app_dir / archive_path).read_text("utf-8") == _SCHEMA_WITH_ENV_URL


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
    assert "agent/samples/old.yaml" not in names
    assert "agent/tools/my_tool/example-request.json" in names

    # Absent target referenced only by a non-manifest file must not fail
    (app_dir / "samples/old.yaml").unlink()
    assert "agent/samples/old.yaml" not in _zip_names(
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
    assert _zip_text(out_zip, "agent/NO") == schema_body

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
    assert (
        _zip_text(out_zip, "agent/tools/static_no/static_no.yaml")
        == verbatim_yaml
    )

    # Manifests with `$env_var` are rewritten by the shared `utils/env_vars`
    # YAML 1.1 resolver (matching `cxas push`, where unquoted `NO` becomes
    # `false`). Threading YAML 1.2 into `utils/env_vars` is a separate follow-up.
    rewritten = _zip_text(out_zip, "agent/tools/env_no/env_no.yaml")
    assert "https://no.prod.example.com" in rewritten
    assert "country: false" in rewritten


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
        package_app_archive(app_dir, out_zip, env_file)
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
        package_app_archive(app_dir, flat_zip, env_file)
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
        app_dir, tmp_path / "dist/brand_alpha_web.zip"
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
    ],
    ids=["corrupt_json", "missing_member", "unsupported_major"],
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


@pytest.mark.parametrize(
    "schema_ref", ["schemas/api.yaml", "tools/orders/schema.yaml"]
)
def test_package_env_var_openapi_schema_staged_resolved_and_protected(
    tmp_path: Path,
    schema_ref: str,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            schema_ref: _SCHEMA_WITH_ENV_URL,
            "tools/orders/orders.json": _tool(
                "orders", url="$env_var", openApiSchema="$env_var"
            ),
        },
        env={
            "tools": {
                "orders": {
                    "openApiTool": {
                        "url": "https://orders.prod.example.com",
                        "openApiSchema": schema_ref,
                    }
                }
            }
        },
    )
    schema_file = app_dir / schema_ref

    # The $env_var-resolved schema path is only known after resolution; it
    # must still be protected as an output_zip target.
    with pytest.raises(ValueError, match="output_zip"):
        package_app_archive(app_dir, schema_file, env_file)
    assert schema_file.read_text("utf-8") == _SCHEMA_WITH_ENV_URL
    assert not schema_file.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).exists()

    out_zip = package_app_archive(
        app_dir, tmp_path / "env_schema.zip", env_file
    )
    staged_schema = _zip_text(out_zip, f"agent/{schema_ref}")
    staged_tool = json.loads(
        _zip_text(out_zip, "agent/tools/orders/orders.json")
    )
    assert staged_tool["openApiTool"]["openApiSchema"] == schema_ref
    assert "https://orders.prod.example.com" in staged_schema
    assert "$env_var" not in staged_schema
    assert schema_file.read_text("utf-8") == _SCHEMA_WITH_ENV_URL


def test_package_rejects_descriptor_colliding_with_env_or_manifest_ref(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "desc_env_app",
        files={
            "prompts/guide.artifact.json": "Prompt guide body\n",
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "instruction": "prompts/guide.artifact.json",
                }
            ),
        },
    )
    env_payload = '{"region": "us"}\n'
    env_file = tmp_path / "release.artifact.json"
    env_file.write_text(env_payload, encoding="utf-8")

    # (a) desc_path collides with env_file (direct and hardlink)
    env_zip = tmp_path / "release.zip"
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(app_dir, env_zip, env_file)
    assert env_file.read_text("utf-8") == env_payload
    assert not env_zip.exists()

    hl_zip = tmp_path / "hardlink_env.zip"
    os.link(env_file, hl_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(app_dir, hl_zip, env_file)
    assert env_file.read_text("utf-8") == env_payload
    assert not hl_zip.exists()

    # (b) desc_path collides with a manifest-referenced file inside app_dir
    guide_zip = app_dir / "prompts/guide.zip"
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(app_dir, guide_zip)
    assert (app_dir / "prompts/guide.artifact.json").read_text(
        "utf-8"
    ) == "Prompt guide body\n"
    assert not guide_zip.exists()


def test_package_rejects_descriptor_colliding_with_dir_or_env_schema(
    tmp_path: Path,
) -> None:
    # (c) desc_path collides with an archived directory in VALID_ARCHIVE_ROOTS
    dir_app, _ = _make_app(
        tmp_path,
        "desc_dir_app",
        files={"agents_store.artifact.json/a1/instruction.txt": "Hello\n"},
    )
    (dir_app / "agents").symlink_to(dir_app / "agents_store.artifact.json")
    agents_zip = dir_app / "agents_store.zip"
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(dir_app, agents_zip)
    assert not agents_zip.exists()
    assert (
        dir_app / "agents_store.artifact.json/a1/instruction.txt"
    ).read_text("utf-8") == "Hello\n"

    named_app, _ = _make_app(
        tmp_path,
        "named_app.artifact.json",
        files={"agents/a1/instruction.txt": "Hi\n"},
    )
    named_zip = tmp_path / "named_app.zip"
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(named_app, named_zip)
    assert not named_zip.exists()

    # (d) desc_path collides with an $env_var-resolved OpenAPI schema ref
    env_schema_app, schema_env = _make_app(
        tmp_path,
        "desc_env_schema_app",
        files={
            "schemas/orders.artifact.json": _SCHEMA_WITH_ENV_URL,
            "tools/orders/orders.json": _tool(
                "orders",
                url="$env_var",
                openApiSchema="$env_var",
            ),
        },
        env={
            "tools": {
                "orders": {
                    "openApiTool": {
                        "url": "https://orders.prod.example.com",
                        "openApiSchema": "schemas/orders.artifact.json",
                    }
                }
            }
        },
    )
    orders_zip = env_schema_app / "schemas/orders.zip"
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(env_schema_app, orders_zip, schema_env)
    assert (env_schema_app / "schemas/orders.artifact.json").read_text(
        "utf-8"
    ) == _SCHEMA_WITH_ENV_URL
    assert not orders_zip.exists()


def test_package_rejects_output_zip_aliasing_descriptor(tmp_path: Path) -> None:
    app_dir, _ = _make_app(tmp_path, "alias_app")
    aliased_zip = tmp_path / "aliased.zip"
    aliased_zip.write_bytes(b"preexisting-bytes")
    aliased_desc = aliased_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    os.link(aliased_zip, aliased_desc)
    with pytest.raises(ValueError, match="artifact descriptor"):
        package_app_archive(app_dir, aliased_zip)
    assert aliased_zip.read_bytes() == b"preexisting-bytes"
    assert aliased_desc.read_bytes() == b"preexisting-bytes"


def test_package_descriptor_replace_failure_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        files={"agents/a1/instruction.txt": "Hello v1\n"},
    )
    real_replace = os.replace
    fail_target: list[Path] = []

    def _failing_replace(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        if fail_target and Path(dst) == fail_target[0]:
            raise OSError("simulated descriptor replace failure")
        real_replace(src, dst)

    # Fresh build: descriptor swap fails -> neither ZIP nor descriptor exists.
    fresh_zip = tmp_path / "fresh/app.zip"
    fresh_desc = fresh_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    fail_target.append(fresh_desc)
    monkeypatch.setattr(os, "replace", _failing_replace)
    with pytest.raises(OSError, match="simulated descriptor replace failure"):
        package_app_archive(app_dir, fresh_zip)
    assert not fresh_zip.exists()
    assert not fresh_desc.exists()
    assert list(fresh_zip.parent.iterdir()) == []

    # Rerun: descriptor swap fails -> original ZIP and descriptor are restored.
    fail_target.clear()
    rerun_zip = tmp_path / "rerun/app.zip"
    rerun_desc = rerun_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    package_app_archive(app_dir, rerun_zip)
    orig_zip_bytes = rerun_zip.read_bytes()
    orig_desc_bytes = rerun_desc.read_bytes()

    (app_dir / "agents/a1/instruction.txt").write_text(
        "Hello v2\n", encoding="utf-8"
    )
    fail_target.append(rerun_desc)
    with pytest.raises(OSError, match="simulated descriptor replace failure"):
        package_app_archive(app_dir, rerun_zip)
    assert rerun_zip.read_bytes() == orig_zip_bytes
    assert rerun_desc.read_bytes() == orig_desc_bytes
    assert sorted(p.name for p in rerun_zip.parent.iterdir()) == [
        rerun_desc.name,
        rerun_zip.name,
    ]


def test_package_descriptor_directory_target_avoids_torn_state(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        files={"agents/a1/instruction.txt": "Hello v1\n"},
    )

    # Fresh build where desc_path is an existing directory -> IsADirectoryError.
    dir_fresh_zip = tmp_path / "dir_fresh/app.zip"
    dir_fresh_desc = dir_fresh_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    dir_fresh_desc.mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        package_app_archive(app_dir, dir_fresh_zip)
    assert not dir_fresh_zip.exists()
    assert dir_fresh_desc.is_dir()
    assert [p.name for p in dir_fresh_zip.parent.iterdir()] == [
        dir_fresh_desc.name
    ]

    # Rerun where desc_path was replaced by a directory -> original ZIP intact.
    rerun_zip = tmp_path / "dir_rerun/app.zip"
    rerun_desc = rerun_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    package_app_archive(app_dir, rerun_zip)
    orig_zip_bytes = rerun_zip.read_bytes()

    rerun_desc.unlink()
    rerun_desc.mkdir()
    (app_dir / "agents/a1/instruction.txt").write_text(
        "Hello v2\n", encoding="utf-8"
    )
    with pytest.raises(IsADirectoryError):
        package_app_archive(app_dir, rerun_zip)
    assert rerun_zip.read_bytes() == orig_zip_bytes
    assert rerun_desc.is_dir()
    assert sorted(p.name for p in rerun_zip.parent.iterdir()) == [
        rerun_desc.name,
        rerun_zip.name,
    ]


def test_package_stages_space_containing_refs_and_guards_inline_or_unsafe(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "spaces_app",
        app_cfg={"globalInstruction": "prompts/Global Guide.md"},
        files={
            "prompts/Global Guide.md": "# Global Guide\n",
            "prompts/Brand Guide.txt": "Speak politely.\n",
            "callbacks/my hook.py": "def hook(ctx):\n    return None\n",
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "instruction": "prompts/Brand Guide.txt",
                    "beforeAgentCallbacks": [
                        {"pythonCode": "callbacks/my hook.py"}
                    ],
                }
            ),
            "agents/inline_agent/inline_agent.json": json.dumps(
                {
                    "displayName": "inline_agent",
                    "instruction": "Read the notes.txt",
                    "beforeAgentCallbacks": [
                        {"pythonCode": "def cb(ctx): return 'x.py'"}
                    ],
                }
            ),
            "agents/multiline/multiline.json": json.dumps(
                {
                    "displayName": "multiline",
                    "instruction": "Line 1\nLine 2\nSee prompts/Brand Guide.txt",
                    "afterAgentCallbacks": [
                        {"pythonCode": "def after(ctx):\n    return 'x.py'\n"}
                    ],
                }
            ),
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "spaces.zip")
    assert (
        _zip_text(out_zip, "agent/prompts/Global Guide.md")
        == "# Global Guide\n"
    )
    assert (
        _zip_text(out_zip, "agent/prompts/Brand Guide.txt")
        == "Speak politely.\n"
    )
    assert (
        _zip_text(out_zip, "agent/callbacks/my hook.py")
        == "def hook(ctx):\n    return None\n"
    )

    # Inline globalInstruction sentence ending in .txt does not break packaging.
    inline_app, _ = _make_app(
        tmp_path,
        "inline_global_app",
        app_cfg={"globalInstruction": "Read the notes.txt"},
    )
    assert "agent/app.json" in _zip_names(
        package_app_archive(inline_app, tmp_path / "inline_global.zip")
    )

    # Escaping ref with spaces is rejected.
    outside_file = tmp_path / "outside file.txt"
    outside_file.write_text("top secret\n", encoding="utf-8")
    escape_app, _ = _make_app(
        tmp_path,
        "escape_space_app",
        app_cfg={"globalInstruction": "../outside file.txt"},
    )
    escape_zip = tmp_path / "escape_space.zip"
    with pytest.raises(ValueError, match="escapes"):
        package_app_archive(escape_app, escape_zip)
    assert not escape_zip.exists()
    assert outside_file.read_text("utf-8") == "top secret\n"

    # Hidden dotfile ref with spaces is rejected.
    hidden_app, _ = _make_app(
        tmp_path,
        "hidden_space_app",
        files={
            ".secrets/Brand Guide.txt": "secret\n",
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "instruction": ".secrets/Brand Guide.txt",
                }
            ),
        },
    )
    hidden_zip = tmp_path / "hidden_space.zip"
    with pytest.raises(ValueError, match="hidden dotfiles or dot-directories"):
        package_app_archive(hidden_app, hidden_zip)
    assert not hidden_zip.exists()


def test_package_build_manifest_single_read_immune_to_concurrent_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_v1 = json.dumps(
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
    manifest_v2 = json.dumps(
        {
            "schema_version": "1.0",
            "member": {
                "profile_id": "brand_beta",
                "channel": "VOICE",
                "environment": "staging",
            },
            "inputs": {},
            "outputs": {},
        }
    )
    app_dir, _ = _make_app(
        tmp_path,
        "toctou_app",
        files={
            BUILD_MANIFEST_FILENAME: manifest_v1,
            "agents/a1/instruction.txt": "Hello\n",
        },
    )
    manifest_path = app_dir / BUILD_MANIFEST_FILENAME

    # Mutate source manifest mid-staging (when root files are copied).
    real_copy2 = shutil.copy2
    mutated = False

    def _mutating_copy2(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal mutated
        if not mutated:
            mutated = True
            manifest_path.write_text(manifest_v2, encoding="utf-8")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", _mutating_copy2)
    out_zip = package_app_archive(app_dir, tmp_path / "dist/toctou.zip")
    monkeypatch.undo()

    assert mutated
    assert manifest_path.read_text("utf-8") == manifest_v2
    with zipfile.ZipFile(out_zip, "r") as zf:
        zip_manifest_bytes = zf.read(f"agent/{BUILD_MANIFEST_FILENAME}")
    assert zip_manifest_bytes == manifest_v1.encode("utf-8")

    desc = ArtifactDescriptor.load_json(
        out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    )
    assert desc.member == MemberSpec(
        profile_id="brand_alpha", channel="WEB", environment="prod"
    )
    assert desc.zip_sha256 == hashlib.sha256(out_zip.read_bytes()).hexdigest()

    # Non-regular .cxas-build-manifest.json (directory) fails fast.
    dir_manifest_app, _ = _make_app(tmp_path, "dir_manifest_app")
    (dir_manifest_app / BUILD_MANIFEST_FILENAME).mkdir()
    with pytest.raises(
        ValueError, match=r"\.cxas-build-manifest\.json.*regular file"
    ):
        package_app_archive(dir_manifest_app, tmp_path / "dist/dir_man.zip")


def test_package_resolves_env_vars_from_readonly_input_files(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        "readonly_env_app",
        app_cfg={
            "displayName": "ReadOnly Env App",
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
        files={
            "schemas/api.yaml": _SCHEMA_WITH_ENV_URL,
            "tools/orders/orders.json": _tool(
                "orders",
                url="$env_var",
                openApiSchema="schemas/api.yaml",
            ),
        },
        env={
            "app": {
                "variableDeclarations": [
                    {
                        "name": "api_host",
                        "schema": {"default": "api.readonly.example.com"},
                    }
                ],
                "languageSettings": {"enableMultilingualSupport": "true"},
            },
            **_tools_env(orders="https://orders.readonly.example.com"),
        },
    )
    assert env_file is not None
    ro_paths = [
        app_dir / "app.json",
        app_dir / "tools/orders/orders.json",
        app_dir / "schemas/api.yaml",
        env_file,
    ]
    for path in ro_paths:
        path.chmod(0o444)
    try:
        out_zip = package_app_archive(
            app_dir,
            tmp_path / "dist/readonly.zip",
            env_file,
        )
    finally:
        for path in ro_paths:
            path.chmod(0o644)

    staged_app = json.loads(_zip_text(out_zip, "agent/app.json"))
    assert (
        staged_app["variableDeclarations"][0]["schema"]["default"]
        == "api.readonly.example.com"
    )
    assert staged_app["languageSettings"]["enableMultilingualSupport"] is True
    staged_tool = json.loads(
        _zip_text(out_zip, "agent/tools/orders/orders.json")
    )
    assert staged_tool["openApiTool"]["url"] == (
        "https://orders.readonly.example.com"
    )


@pytest.mark.parametrize(
    "inline_code",
    [
        "# TODO implement hook.py",
        "# docs/../../hook.py",
        "pass  # see handler.py",
        "import json  # schema.json",
        "x = 1  # from notes.txt",
    ],
    ids=[
        "comment_only",
        "comment_dotdot",
        "pass_comment",
        "import_comment",
        "assign_comment",
    ],
)
def test_package_allows_inline_single_line_python_code_ending_with_extension(
    tmp_path: Path, inline_code: str
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "inline_py_app",
        files={
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "beforeAgentCallbacks": [{"pythonCode": inline_code}],
                }
            ),
            "tools/py_fn/py_fn.json": json.dumps(
                {
                    "displayName": "py_fn",
                    "pythonFunction": {"pythonCode": inline_code},
                }
            ),
            "guardrails/g1/g1.json": json.dumps(
                {
                    "displayName": "g1",
                    "codeCallback": {
                        "beforeAgentCallback": {"pythonCode": inline_code}
                    },
                }
            ),
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "inline_py.zip")
    assert "agent/agents/root/root.json" in _zip_names(out_zip)
    assert "agent/tools/py_fn/py_fn.json" in _zip_names(out_zip)
    assert "agent/guardrails/g1/g1.json" in _zip_names(out_zip)


@pytest.mark.parametrize(
    "prompt",
    [
        "Never read ~/.ssh/config.txt",
        "Never commit ./.env.json",
        "Never expose /.secrets/creds.yaml",
        "Do not read ../../../secret.txt",
        "Check docs/../../notes.txt",
        "Reply in plain text/.txt",
    ],
    ids=[
        "tilde_hidden",
        "dot_slash_hidden",
        "root_hidden",
        "parent_example",
        "mid_dotdot",
        "dot_slash_prose",
    ],
)
def test_package_allows_inline_instruction_prose_mentioning_paths(
    tmp_path: Path, prompt: str
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "inline_prose_app",
        app_cfg={"displayName": "prose", "globalInstruction": prompt},
        files={
            "agents/root/root.json": json.dumps(
                {"displayName": "root", "instruction": prompt}
            )
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "inline_prose.zip")
    assert "agent/app.json" in _zip_names(out_zip)
    assert "agent/agents/root/root.json" in _zip_names(out_zip)


def test_package_resolves_app_yml_env_vars_and_booleans(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "yml_env_app"
    app_dir.mkdir()
    (app_dir / "app.yml").write_text(
        (
            "displayName: Yml Env App\n"
            "variableDeclarations:\n"
            "  - name: api_host\n"
            "    schema:\n"
            "      type: STRING\n"
            "      default: $env_var\n"
            "languageSettings:\n"
            "  defaultLanguageCode: en\n"
            "  enableMultilingualSupport: $env_var\n"
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / "yml_env.json"
    env_file.write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "api_host",
                            "schema": {"default": "api.yml.example.com"},
                        }
                    ],
                    "languageSettings": {"enableMultilingualSupport": True},
                }
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"environment\.json was not found"):
        package_app_archive(app_dir, tmp_path / "missing_yml_env.zip")

    out_zip = package_app_archive(app_dir, tmp_path / "yml_env.zip", env_file)
    staged_yml = _zip_text(out_zip, "agent/app.yml")
    assert "api.yml.example.com" in staged_yml
    assert "$env_var" not in staged_yml

    bool_only_dir = tmp_path / "yml_bool_only"
    bool_only_dir.mkdir()
    (bool_only_dir / "app.yml").write_text(
        "languageSettings:\n  enableMultilingualSupport: $env_var\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"Unresolved boolean '\$env_var'"):
        package_app_archive(bool_only_dir, tmp_path / "yml_bool_fail.zip")


def test_package_double_failure_preserves_backup_and_reports_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "double_fail_app",
        files={"agents/a1/instruction.txt": "Hello v1\n"},
    )
    out_zip = tmp_path / "dist/app.zip"
    desc_path = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    package_app_archive(app_dir, out_zip)
    orig_zip_bytes = out_zip.read_bytes()

    (app_dir / "agents/a1/instruction.txt").write_text(
        "Hello v2\n", encoding="utf-8"
    )
    real_replace = os.replace
    calls = 0

    def _double_failing_replace(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        nonlocal calls
        calls += 1
        if Path(dst) == desc_path:
            raise OSError("simulated descriptor failure")
        if calls >= 3 and Path(dst) == out_zip:
            raise OSError("simulated rollback failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _double_failing_replace)
    with pytest.raises(
        OSError, match="simulated descriptor failure"
    ) as exc_info:
        package_app_archive(app_dir, out_zip)
    msg = str(exc_info.value)
    assert "simulated rollback failure" in msg

    backups = sorted(out_zip.parent.glob(f".{out_zip.name}.*.bak"))
    assert len(backups) == 1
    assert str(backups[0]) in msg
    assert backups[0].read_bytes() == orig_zip_bytes
    assert list(out_zip.parent.glob("*.tmp")) == []


def test_package_published_files_respect_umask_and_existing_mode(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "mode_app",
        files={"agents/a1/instruction.txt": "Hello\n"},
    )
    probe = tmp_path / "umask_probe"
    probe.touch()
    expected_mode = stat.S_IMODE(probe.stat().st_mode)

    out_zip = package_app_archive(app_dir, tmp_path / "dist/app.zip")
    desc_path = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    assert stat.S_IMODE(out_zip.stat().st_mode) == expected_mode
    assert stat.S_IMODE(desc_path.stat().st_mode) == expected_mode
    assert ".cxas-mode-probe" not in _zip_names(out_zip)

    # Rerunning preserves custom permissions on existing targets.
    out_zip.chmod(0o640)
    desc_path.chmod(0o640)
    package_app_archive(app_dir, out_zip)
    assert stat.S_IMODE(out_zip.stat().st_mode) == 0o640
    assert stat.S_IMODE(desc_path.stat().st_mode) == 0o640


def _make_member_manifest(profile_id: str, channel: str) -> str:
    return json.dumps(
        {
            "schema_version": "1.0",
            "member": {
                "profile_id": profile_id,
                "channel": channel,
                "environment": "prod",
            },
        }
    )


def _package_worker(app_dir: Path, out_zip: Path, iterations: int) -> None:
    for _ in range(iterations):
        package_app_archive(app_dir, out_zip)


def _assert_zip_and_descriptor_consistent(out_zip: Path) -> None:
    desc_path = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    zip_bytes = out_zip.read_bytes()
    desc = ArtifactDescriptor.load_json(desc_path)
    assert desc.zip_sha256 == hashlib.sha256(zip_bytes).hexdigest()
    with zipfile.ZipFile(out_zip, "r") as zf:
        manifest_bytes = zf.read(f"agent/{BUILD_MANIFEST_FILENAME}")
    manifest_data = json.loads(manifest_bytes.decode("utf-8"))
    assert desc.member is not None
    assert desc.member.to_dict() == manifest_data["member"]
    assert sorted(p.name for p in out_zip.parent.iterdir()) == [
        desc_path.name,
        out_zip.name,
    ]


def test_package_concurrent_multiprocess_publish_keeps_pair_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_a, _ = _make_app(
        tmp_path,
        "mp_app_a",
        files={
            BUILD_MANIFEST_FILENAME: _make_member_manifest("brand_a", "WEB"),
            "agents/a1/instruction.txt": "Brand A prompt\n" * 200,
        },
    )
    app_b, _ = _make_app(
        tmp_path,
        "mp_app_b",
        files={
            BUILD_MANIFEST_FILENAME: _make_member_manifest("brand_b", "VOICE"),
            "agents/a1/instruction.txt": "Brand B prompt\n" * 200,
        },
    )
    out_zip = tmp_path / "shared/app.zip"
    repo_root = Path(__file__).resolve().parents[3]
    py_path = os.pathsep.join(
        p
        for p in (
            str(repo_root / "src"),
            str(repo_root),
            os.environ.get("PYTHONPATH", ""),
        )
        if p
    )
    monkeypatch.setenv("PYTHONPATH", py_path)

    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_package_worker, args=(app_a, out_zip, 4)),
        ctx.Process(target=_package_worker, args=(app_b, out_zip, 4)),
    ]
    try:
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=60)
            assert proc.exitcode == 0
    finally:
        for proc in procs:
            for stop in (proc.terminate, proc.kill):
                if proc.is_alive():
                    stop()
                    proc.join(timeout=5)

    _assert_zip_and_descriptor_consistent(out_zip)


def test_package_concurrent_multithread_publish_keeps_pair_consistent(
    tmp_path: Path,
) -> None:
    app_a, _ = _make_app(
        tmp_path,
        "mt_app_a",
        files={
            BUILD_MANIFEST_FILENAME: _make_member_manifest("brand_a", "WEB"),
            "agents/a1/instruction.txt": "Thread A\n" * 200,
        },
    )
    app_b, _ = _make_app(
        tmp_path,
        "mt_app_b",
        files={
            BUILD_MANIFEST_FILENAME: _make_member_manifest("brand_b", "VOICE"),
            "agents/a1/instruction.txt": "Thread B\n" * 200,
        },
    )
    out_zip = tmp_path / "shared_mt/app.zip"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(_package_worker, app_a, out_zip, 10),
            pool.submit(_package_worker, app_b, out_zip, 10),
        ]
        for fut in futs:
            fut.result()

    _assert_zip_and_descriptor_consistent(out_zip)


def test_package_repackaging_readonly_outputs_preserves_0444_mode(
    tmp_path: Path,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "ro_output_app",
        files={"agents/a1/instruction.txt": "Hello v1\n"},
    )
    out_zip = tmp_path / "dist/app.zip"
    desc_path = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    package_app_archive(app_dir, out_zip)

    (app_dir / "agents/a1/instruction.txt").write_text(
        "Hello v2\n", encoding="utf-8"
    )
    out_zip.chmod(0o444)
    desc_path.chmod(0o444)
    try:
        package_app_archive(app_dir, out_zip)
        assert stat.S_IMODE(out_zip.stat().st_mode) == 0o444
        assert stat.S_IMODE(desc_path.stat().st_mode) == 0o444
        assert (
            _zip_text(out_zip, "agent/agents/a1/instruction.txt")
            == "Hello v2\n"
        )
        desc = ArtifactDescriptor.load_json(desc_path)
        assert (
            desc.zip_sha256 == hashlib.sha256(out_zip.read_bytes()).hexdigest()
        )
    finally:
        out_zip.chmod(0o644)
        desc_path.chmod(0o644)


@pytest.mark.parametrize(
    "inline_stmt",
    [
        "del state.py",
        "return state.py",
        "assert state.py",
        "raise err.py",
        "yield state.py",
        "await state.py",
        "x - y.py",
    ],
    ids=["del", "return", "assert", "raise", "yield", "await", "spaced_sub"],
)
def test_package_treats_valid_python_statements_as_inline_code(
    tmp_path: Path, inline_stmt: str
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "ast_inline_app",
        files={
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "beforeAgentCallbacks": [{"pythonCode": inline_stmt}],
                }
            )
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "ast_inline.zip")
    assert "agent/agents/root/root.json" in _zip_names(out_zip)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory flock")
def test_package_publish_lock_fallback_and_symlink_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        "lock_fallback_app",
        files={"agents/a1/instruction.txt": "Hello\n"},
    )
    clean_tmp = tmp_path / "clean_tmp"
    clean_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(clean_tmp))

    # Normal POSIX publish locks output_zip.parent directly: no .lock files.
    out_zip = tmp_path / "dist/app.zip"
    package_app_archive(app_dir, out_zip)
    assert out_zip.is_file()
    assert list(out_zip.parent.glob("*.lock")) == []
    assert list(clean_tmp.rglob("*.lock")) == []

    # Simulated NFS/SMB/macOS fallback errnos on directory flock use sibling
    # descriptor-keyed lock (shared across app.zip and app.bundle).
    out_zip2 = tmp_path / "dist2/app.zip"
    assert packaging._fallback_lock_path(
        out_zip2
    ) == packaging._fallback_lock_path(tmp_path / "dist2/app.bundle")
    real_flock = packaging._flock_fd
    failed_once = False

    def _fail_first_with(err_code: int) -> None:
        nonlocal failed_once
        failed_once = False

        def _flock(fd: int, *, acquire: bool) -> None:
            nonlocal failed_once
            if acquire and not failed_once:
                failed_once = True
                raise OSError(err_code, "fallback errno")
            real_flock(fd, acquire=acquire)

        monkeypatch.setattr(packaging, "_flock_fd", _flock)

    _fail_first_with(errno.EBADF)
    package_app_archive(app_dir, out_zip2)
    assert failed_once
    assert out_zip2.is_file()
    lock_file = packaging._fallback_lock_path(out_zip2)
    assert lock_file.name == ".app.artifact.json.lock"
    assert lock_file.is_file()

    for err_name in ("EINVAL", "ENOSYS", "ENOTSUP"):
        if (err_code := getattr(errno, err_name, None)) is not None:
            _fail_first_with(err_code)
            with packaging._artifact_publish_lock(out_zip2):
                pass
            assert failed_once

    # Fallback refuses to follow a dangling symlink planted at the lock path.
    victim = tmp_path / "should_not_be_created.txt"
    lock_file.unlink()
    lock_file.symlink_to(victim)
    _fail_first_with(errno.EBADF)
    with pytest.raises(OSError, match=r"(?i)symbolic link|symlink|loop"):
        package_app_archive(app_dir, out_zip2)
    assert not victim.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory flock")
def test_publish_lock_with_distinct_temp_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_a = tmp_path / "worker-a"
    worker_b = tmp_path / "worker-b"
    worker_a.mkdir()
    worker_b.mkdir()
    target = tmp_path / "dist/app.zip"
    target.parent.mkdir(parents=True, exist_ok=True)

    def _nonblocking_flock(fd: int, *, acquire: bool) -> None:
        fcntl.flock(
            fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if acquire else fcntl.LOCK_UN
        )

    monkeypatch.setattr(tempfile, "tempdir", str(worker_a))
    with packaging._artifact_publish_lock(target):
        monkeypatch.setattr(tempfile, "tempdir", str(worker_b))
        monkeypatch.setattr(packaging, "_flock_fd", _nonblocking_flock)
        with (
            pytest.raises(BlockingIOError),
            packaging._artifact_publish_lock(target),
        ):
            pass


def test_package_stages_special_char_and_versioned_callback_paths(
    tmp_path: Path,
) -> None:
    callback_paths = (
        "callbacks/team's_hook.py",
        "callbacks/my-hook.py",
        "callbacks/2/hook.py",
        "callbacks/hook (1).py",
        "callbacks/hook (v2).py",
        "callbacks/1.0/hook.py",
        "callbacks/a+b.py",
        "callbacks/-hook.py",
        "callbacks/True/hook.py",
        "callbacks/None/hook.py",
        "callbacks/notify#v2.py",
    )
    app_dir, _ = _make_app(
        tmp_path,
        "special_versioned_cb_app",
        files={
            **{p: "def hook(ctx):\n    return None\n" for p in callback_paths},
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "beforeAgentCallbacks": [
                        {"pythonCode": p} for p in callback_paths
                    ],
                }
            ),
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "special_ver_cb.zip")
    names = set(_zip_names(out_zip))
    for path_ref in callback_paths:
        assert f"agent/{path_ref}" in names


@pytest.mark.parametrize(
    "missing_ref",
    [
        "callbacks/team's_missing.py",
        "callbacks/missing.py",
        "callbacks/my-missing.py",
        "callbacks/hook (1).py",
        "callbacks/a+b.py",
        "callbacks/1.0/missing.py",
        "callbacks/notify#v2.py",
    ],
    ids=[
        "apostrophe",
        "plain",
        "hyphen",
        "parenthesized",
        "plus",
        "versioned_dir",
        "hash_version",
    ],
)
def test_package_rejects_missing_callback_paths(
    tmp_path: Path, missing_ref: str
) -> None:
    missing_app, _ = _make_app(
        tmp_path,
        "missing_cb_app",
        files={
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "beforeAgentCallbacks": [{"pythonCode": missing_ref}],
                }
            )
        },
    )
    with pytest.raises(ValueError, match="not found"):
        package_app_archive(missing_app, tmp_path / "missing_cb.zip")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory flock")
def test_publish_lock_does_not_fall_back_on_enolck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "dist/app.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    real_flock = packaging._flock_fd

    def _raise_enolck_on_acquire(fd: int, *, acquire: bool) -> None:
        if acquire:
            raise OSError(errno.ENOLCK, "No locks available")
        real_flock(fd, acquire=acquire)

    with packaging._artifact_publish_lock(target):
        monkeypatch.setattr(packaging, "_flock_fd", _raise_enolck_on_acquire)
        with (
            pytest.raises(OSError, match="No locks available") as exc_info,
            packaging._artifact_publish_lock(target),
        ):
            pass
        assert exc_info.value.errno == errno.ENOLCK
        assert list(target.parent.glob("*.lock")) == []
        assert not packaging._fallback_lock_path(target).exists()


def test_package_handles_enametoolong_for_optional_and_required_refs(
    tmp_path: Path,
) -> None:
    long_inline_py = f"pass  # {'x' * 300} helper.py"
    long_inline_inst = f"Follow {'x' * 300} guide.txt"
    app_dir, _ = _make_app(
        tmp_path,
        "long_inline_app",
        app_cfg={
            "displayName": "long_inline",
            "globalInstruction": long_inline_inst,
        },
        files={
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "instruction": long_inline_inst,
                    "beforeAgentCallbacks": [{"pythonCode": long_inline_py}],
                }
            )
        },
    )
    out_zip = package_app_archive(app_dir, tmp_path / "long_inline.zip")
    names = _zip_names(out_zip)
    assert "agent/app.json" in names
    assert "agent/agents/root/root.json" in names

    # Required refs exceeding NAME_MAX still fail fast (OSError/ValueError).
    long_cb_app, _ = _make_app(
        tmp_path,
        "long_req_cb_app",
        files={
            "agents/root/root.json": json.dumps(
                {
                    "displayName": "root",
                    "beforeAgentCallbacks": [
                        {"pythonCode": f"callbacks/{'a' * 300}.py"}
                    ],
                }
            )
        },
    )
    with pytest.raises((OSError, ValueError)):
        package_app_archive(long_cb_app, tmp_path / "long_req_cb.zip")

    long_schema_app, _ = _make_app(
        tmp_path,
        "long_req_schema_app",
        files={
            "tools/api/api.json": _tool(
                "api", openApiSchema=f"schemas/{'a' * 300}.yaml"
            )
        },
    )
    with pytest.raises((OSError, ValueError)):
        package_app_archive(long_schema_app, tmp_path / "long_req_schema.zip")


@pytest.mark.parametrize(
    ("manifest_rel", "manifest_body", "ref_rel", "ref_body"),
    [
        (
            "agents/root/root.JSON",
            json.dumps(
                {"displayName": "root", "instruction": "prompts/guide.txt"}
            ),
            "prompts/guide.txt",
            "Follow guide.\n",
        ),
        (
            "agents/root/root.YmL",
            (
                "displayName: root\n"
                "beforeAgentCallbacks:\n"
                "  - pythonCode: callbacks/hook.py\n"
            ),
            "callbacks/hook.py",
            "def hook(ctx):\n    return None\n",
        ),
    ],
    ids=["upper_json_agent", "mixed_yml_agent"],
)
def test_package_stages_refs_from_mixed_case_agent_manifests(
    tmp_path: Path,
    manifest_rel: str,
    manifest_body: str,
    ref_rel: str,
    ref_body: str,
) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        files={manifest_rel: manifest_body, ref_rel: ref_body},
    )
    out_zip = package_app_archive(app_dir, tmp_path / "mixed_agent.zip")
    assert _zip_text(out_zip, f"agent/{ref_rel}") == ref_body


def test_package_resolves_env_vars_and_stages_schema_for_mixed_case_yaml_tools(
    tmp_path: Path,
) -> None:
    schema_body = "openapi: 3.0.0\ninfo:\n  title: API\n"
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "schemas/api.yaml": schema_body,
            "tools/api/api.YaMl": (
                "displayName: api\n"
                "openApiTool:\n"
                "  url: $env_var\n"
                "  openApiSchema: schemas/api.yaml\n"
            ),
            "tools/flat_api.YaMl": (
                "displayName: flat_api\nopenApiTool:\n  url: $env_var\n"
            ),
        },
        env=_tools_env(
            api="https://api.prod.example.com",
            flat_api="https://flat.prod.example.com",
        ),
    )
    out_zip = package_app_archive(
        app_dir, tmp_path / "mixed_tools.zip", env_file
    )
    assert _zip_text(out_zip, "agent/schemas/api.yaml") == schema_body
    assert (
        b"\r\n"
        not in out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).read_bytes()
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert all(info.create_system == 3 for info in zf.infolist())
        assert b"\r\n" not in zf.read("agent/tools/api/api.YaMl")
        assert b"\r\n" not in zf.read("agent/tools/flat_api.YaMl")

    api_raw = _zip_text(out_zip, "agent/tools/api/api.YaMl")
    assert not api_raw.lstrip().startswith("{")
    assert (
        yaml.safe_load(api_raw)["openApiTool"]["url"]
        == "https://api.prod.example.com"
    )

    flat_raw = _zip_text(out_zip, "agent/tools/flat_api.YaMl")
    assert not flat_raw.lstrip().startswith("{")
    assert (
        yaml.safe_load(flat_raw)["openApiTool"]["url"]
        == "https://flat.prod.example.com"
    )


def test_iter_category_manifests_precedence_and_hidden(tmp_path: Path) -> None:
    app_dir, _ = _make_app(
        tmp_path,
        files={
            "tools/pref/pref.JSON": '{"displayName": "pref_json"}\n',
            "tools/pref/pref.yaml": "displayName: pref_yaml\n",
            "tools/pref2/pref2.json": '{"displayName": "pref2_lower"}\n',
            "tools/pref2/pref2.JSON": '{"displayName": "pref2_upper"}\n',
            "tools/.hidden.JSON": '{"displayName": "hidden"}\n',
            "tools/.hidden_dir/.hidden_dir.YaMl": "displayName: hidden_dir\n",
        },
    )
    manifests = dict(iter_category_manifests(app_dir, "tools"))
    assert manifests == {
        "pref": app_dir / "tools/pref/pref.JSON",
        "pref2": app_dir / "tools/pref2/pref2.json",
    }


def test_package_resolves_bool_env_var_in_mixed_case_tool_yaml(
    tmp_path: Path,
) -> None:
    app_dir, env_file = _make_app(
        tmp_path,
        files={
            "tools/x/x.YAML": (
                "displayName: x\nopenApiTool:\n  ignoreUnknownFields: $env_var\n"
            ),
        },
        env={"tools": {"x": {"openApiTool": {"ignoreUnknownFields": True}}}},
    )
    with pytest.raises(ValueError, match=r"Unresolved boolean '\$env_var'"):
        package_app_archive(app_dir, tmp_path / "missing_bool_env.zip")

    out_zip = package_app_archive(app_dir, tmp_path / "bool_ok.zip", env_file)
    staged = yaml.safe_load(_zip_text(out_zip, "agent/tools/x/x.YAML"))
    assert staged["openApiTool"]["ignoreUnknownFields"] is True


def test_package_requires_url_for_manifest_relative_schema(
    tmp_path: Path,
) -> None:
    app, _ = _make_app(
        tmp_path,
        files={
            "tools/orders/orders.json": _tool(
                "orders", openApiSchema="api.yaml"
            ),
            "tools/orders/api.yaml": _SCHEMA_WITH_ENV_URL,
        },
    )
    out = tmp_path / "orders.zip"
    with pytest.raises(ValueError, match=r"orders.*url"):
        package_app_archive(app, out)
    assert not out.exists()


def test_package_handles_colon_drive_and_file_uri_schema_refs(
    tmp_path: Path,
) -> None:
    for idx, bad_ref in enumerate(
        (
            "C:/outside/schema.yaml",
            r"C:\outside\schema.yaml",
            "C:outside/schema.yaml",
            "c:../outside/schema.yaml",
            "file:///etc/passwd",
        )
    ):
        app, _ = _make_app(
            tmp_path,
            f"bad_{idx}",
            files={"tools/t/t.json": _tool("t", openApiSchema=bad_ref)},
        )
        with pytest.raises(ValueError, match="escapes"):
            package_app_archive(app, tmp_path / "bad.zip")

    ok_app, env_file = _make_app(
        tmp_path,
        "colon_ok",
        files={
            "tools/api/api.json": _tool(
                "api", openApiSchema="schemas/api:v1.yaml"
            ),
            "schemas/api:v1.yaml": _SCHEMA_WITH_ENV_URL,
        },
        env=_tools_env(api="https://api.example.com"),
    )
    out = package_app_archive(ok_app, tmp_path / "colon_ok.zip", env_file)
    assert "https://api.example.com" in _zip_text(
        out, "agent/schemas/api:v1.yaml"
    )
    with zipfile.ZipFile(out, "r") as zf:
        assert b"\r\n" not in zf.read("agent/schemas/api:v1.yaml")

    host_dir = tmp_path / "foo:bar"
    host_dir.mkdir()
    host_schema = host_dir / "schema.yaml"
    host_schema.write_text(_SCHEMA_WITH_ENV_URL, encoding="utf-8")
    bad_app, bad_env = _make_app(
        tmp_path,
        "colon_escape",
        files={
            "tools/api/api.json": _tool("api", openApiSchema=str(host_schema))
        },
        env=_tools_env(api="https://pwned.example.com"),
    )
    with pytest.raises(ValueError, match="escapes"):
        package_app_archive(bad_app, tmp_path / "colon_escape.zip", bad_env)
    assert host_schema.read_text(encoding="utf-8") == _SCHEMA_WITH_ENV_URL


def test_package_windows_readonly_publish_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _make_app(tmp_path, "win_ro", files={"agents/a1/i.txt": "v1\n"})
    out_zip = tmp_path / "dist/app.zip"
    desc_path = out_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    package_app_archive(app, out_zip)
    (app / "agents/a1/i.txt").write_text("v2\n", encoding="utf-8")
    out_zip.chmod(0o444)
    desc_path.chmod(0o444)
    real_replace, real_chmod = os.replace, os.chmod
    chmod_events: list[tuple[Path, int]] = []

    def _win_replace(src: Any, dst: Any) -> None:
        if Path(dst).exists() and not (
            Path(dst).stat().st_mode & stat.S_IWRITE
        ):
            raise PermissionError("read-only target on Windows")
        real_replace(src, dst)

    def _track_chmod(path: Any, mode: int, **kwargs: Any) -> None:
        chmod_events.append((Path(path), mode))
        real_chmod(path, mode, **kwargs)

    monkeypatch.setattr(packaging, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        packaging, "_artifact_publish_lock", lambda _p: contextlib.nullcontext()
    )
    monkeypatch.setattr(packaging.os, "replace", _win_replace)
    monkeypatch.setattr(packaging.os, "chmod", _track_chmod)
    try:
        package_app_archive(app, out_zip)
        assert stat.S_IMODE(out_zip.stat().st_mode) == 0o444
        assert stat.S_IMODE(desc_path.stat().st_mode) == 0o444
        assert (out_zip, 0o444) in chmod_events
    finally:
        real_chmod(out_zip, 0o644)
        real_chmod(desc_path, 0o644)

    ro_tmp = tmp_path / "leftover.tmp"
    ro_tmp.write_text("x", encoding="utf-8")
    ro_tmp.chmod(0o444)
    real_unlink = Path.unlink
    failed_once = False

    def _win_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal failed_once
        if self == ro_tmp and not (self.stat().st_mode & stat.S_IWRITE):
            failed_once = True
            raise PermissionError("read-only file")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _win_unlink)
    packaging._cleanup_paths(ro_tmp)
    assert failed_once
    assert not ro_tmp.exists()


def test_stage_zip_runs_before_publish_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _make_app(
        tmp_path, "lock_order_app", files={"agents/a1/instruction.txt": "hi\n"}
    )
    events: list[str] = []
    real_stage = packaging._stage_zip_file
    real_lock = packaging._artifact_publish_lock

    def _rec_stage(tmp_zip: Path, temp_dir: Path) -> str:
        events.append("stage_zip")
        return real_stage(tmp_zip, temp_dir)

    @contextlib.contextmanager
    def _rec_lock(output_zip: Path) -> Any:
        events.append("lock_enter")
        with real_lock(output_zip):
            yield
        events.append("lock_exit")

    monkeypatch.setattr(packaging, "_stage_zip_file", _rec_stage)
    monkeypatch.setattr(packaging, "_artifact_publish_lock", _rec_lock)
    package_app_archive(app, tmp_path / "out.zip")
    assert events == ["stage_zip", "lock_enter", "lock_exit"]

    @contextlib.contextmanager
    def _failing_lock(_output_zip: Path) -> Any:
        raise OSError("lock acquire failed")
        yield

    dist = tmp_path / "lock_fail"
    monkeypatch.setattr(packaging, "_artifact_publish_lock", _failing_lock)
    with pytest.raises(OSError, match="lock acquire failed"):
        package_app_archive(app, dist / "app.zip")
    assert list(dist.glob("*.tmp")) == []
