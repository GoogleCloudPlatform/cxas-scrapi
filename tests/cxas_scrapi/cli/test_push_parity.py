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

"""Parity tests asserting ``_app_push`` matches the ``5278cea8`` oracle.

Every fixture runs against both the vendored ``5278cea8`` oracle and the live
``cxas_scrapi.cli.app._app_push`` on identical fresh directory copies, with
``CXAS_EXPERIMENTAL_PROFILES`` both unset and set to ``"1"``.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.cli import app as app_mod
from tests.oracle import push_5278cea8 as oracle_mod
from tests.oracle.push_5278cea8 import (
    RecordingAppsClient,
    app_push_5278cea8,
    extract_zip_entries,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_EXISTING_APP_NAME = "projects/test-proj/locations/us/apps/app-existing"
_RUNTIME_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError)


@dataclass(frozen=True)
class _PushInvocation:
    """Parameters passed to both oracle and live ``_app_push``."""

    target_app_name: str | None = None
    identifier: str | None = None
    display_name: str | None = "Parity App"
    env_file: str | None = None
    overwrite: bool = False
    create_version: bool = False
    version_name: str | None = None
    version_description: str | None = None


@dataclass(frozen=True)
class _PushOutcome:
    """Normalized outcome of a single ``_app_push`` call."""

    returned: str | None
    exc_type: str | None
    exit_code: int | str | None


def _write_file(path: Path, content: str | bytes, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _write_json(path: Path, data: dict[str, Any], mode: int = 0o644) -> Path:
    return _write_file(path, json.dumps(data, indent=2) + "\n", mode=mode)


def _make_namespace(spec: _PushInvocation) -> argparse.Namespace:
    return argparse.Namespace(
        overwrite=spec.overwrite,
        create_version=spec.create_version,
        version_name=spec.version_name,
        version_description=spec.version_description,
    )


def _invoke_push(
    push_fn: Callable[..., str | None],
    app_dir: Path,
    client: RecordingAppsClient,
    spec: _PushInvocation,
    ns: argparse.Namespace,
) -> _PushOutcome:
    try:
        returned = push_fn(
            app_dir=str(app_dir),
            apps_client=client,
            target_app_name=spec.target_app_name,
            identifier=spec.identifier,
            display_name=spec.display_name,
            env_file=spec.env_file,
            args=ns,
        )
        return _PushOutcome(returned=returned, exc_type=None, exit_code=None)
    except SystemExit as exc:
        return _PushOutcome(
            returned=None, exc_type="SystemExit", exit_code=exc.code
        )
    except _RUNTIME_ERRORS as exc:
        return _PushOutcome(
            returned=None, exc_type=type(exc).__name__, exit_code=None
        )


def _assert_push_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profiles_env: str,
    build_fixture: Callable[[Path], _PushInvocation],
) -> None:
    if profiles_env:
        monkeypatch.setenv(_PROFILES_FLAG, profiles_env)
    else:
        monkeypatch.delenv(_PROFILES_FLAG, raising=False)

    oracle_root = tmp_path / "oracle_case"
    current_root = tmp_path / "current_case"
    oracle_app = oracle_root / "app"
    current_app = current_root / "app"
    oracle_app.mkdir(parents=True)
    current_app.mkdir(parents=True)

    oracle_spec = build_fixture(oracle_app)
    current_spec = build_fixture(current_app)

    oracle_client = RecordingAppsClient()
    current_client = RecordingAppsClient()
    oracle_ns = _make_namespace(oracle_spec)
    current_ns = _make_namespace(current_spec)

    monkeypatch.setattr(
        oracle_mod, "Versions", oracle_client.make_versions_cls()
    )
    monkeypatch.setattr(app_mod, "Versions", current_client.make_versions_cls())

    oracle_outcome = _invoke_push(
        app_push_5278cea8, oracle_app, oracle_client, oracle_spec, oracle_ns
    )
    current_outcome = _invoke_push(
        app_mod._app_push, current_app, current_client, current_spec, current_ns
    )

    assert current_outcome == oracle_outcome
    assert current_client.calls == oracle_client.calls
    assert len(current_client.uploaded_zips) == len(oracle_client.uploaded_zips)
    for cur_zip, ora_zip in zip(
        current_client.uploaded_zips, oracle_client.uploaded_zips, strict=True
    ):
        assert extract_zip_entries(cur_zip) == extract_zip_entries(ora_zip)
    assert getattr(current_ns, "created_version_name", None) == getattr(
        oracle_ns, "created_version_name", None
    )


def _fixture_symlink_file_and_dir(app_dir: Path) -> _PushInvocation:
    external = app_dir.parent / "external_targets"
    helper_file = _write_file(
        external / "helper.py", "def run() -> str:\n    return 'ok'\n"
    )
    linked_tool_dir = external / "linked_tool"
    _write_json(
        linked_tool_dir / "linked_tool.json",
        {"displayName": "linked_tool", "pythonFunction": {"name": "run"}},
    )
    _write_json(app_dir / "app.json", {"displayName": "symlink_app"})
    tools_dir = app_dir / "tools"
    tools_dir.mkdir(parents=True)
    os.symlink(helper_file, tools_dir / "linked_file.py")
    os.symlink(linked_tool_dir, tools_dir / "linked_tool")
    return _PushInvocation()


def _fixture_parent_relative_openapi_schema(app_dir: Path) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "rel_schema_app"})
    _write_file(
        app_dir / "shared.yaml",
        (
            "openapi: '3.0.0'\n"
            "info:\n"
            "  title: Shared API\n"
            "  version: '1.0.0'\n"
            "servers:\n"
            "  - url: https://api.example.com\n"
            "paths: {}\n"
        ),
    )
    _write_json(
        app_dir / "tools" / "t1" / "t1.json",
        {
            "displayName": "t1",
            "openApiTool": {"openApiSchema": "../shared.yaml"},
        },
    )
    return _PushInvocation()


def _fixture_env_var_openapi_schema_path(app_dir: Path) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "env_schema_app"})
    _write_file(
        app_dir / "tools" / "api" / "spec.yaml",
        (
            "openapi: '3.0.0'\n"
            "info:\n"
            "  title: Env API\n"
            "  version: '1.0.0'\n"
            "paths: {}\n"
        ),
    )
    _write_json(
        app_dir / "tools" / "api" / "api.json",
        {"displayName": "api", "openApiTool": {"openApiSchema": "$env_var"}},
    )
    _write_json(
        app_dir / "environment.json",
        {
            "tools": {
                "api": {"openApiTool": {"openApiSchema": "tools/api/spec.yaml"}}
            }
        },
    )
    return _PushInvocation()


def _fixture_dual_manifests_bool_env_var(app_dir: Path) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "dual_manifest_app"})
    _write_json(
        app_dir / "tools" / "api" / "api.json",
        {
            "displayName": "api",
            "openApiTool": {"ignoreUnknownFields": "$env_var"},
        },
    )
    _write_file(
        app_dir / "tools" / "api" / "api.yaml",
        ("displayName: api\nopenApiTool:\n  ignoreUnknownFields: '$env_var'\n"),
    )
    _write_json(
        app_dir / "environment.json",
        {"tools": {"api": {"openApiTool": {"ignoreUnknownFields": True}}}},
    )
    return _PushInvocation()


def _fixture_dotfiles_and_pycache(app_dir: Path) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "dotfiles_app"})
    _write_json(
        app_dir / "tools" / "t1" / "t1.json",
        {"displayName": "t1", "pythonFunction": {"name": "fn"}},
    )
    _write_file(app_dir / "tools" / ".hidden.txt", "hidden\n")
    _write_file(app_dir / "tools" / "t1" / ".dotfile", "dot\n")
    _write_file(
        app_dir / "tools" / "t1" / "__pycache__" / "mod.pyc", b"\x00\x01pyc"
    )
    return _PushInvocation()


def _build_bool_env_var_fixture(
    app_dir: Path, *, with_env_json: bool
) -> _PushInvocation:
    _write_json(
        app_dir / "app.json",
        {
            "displayName": "bool_env_app",
            "loggingSettings": {
                "cloudLoggingSettings": {"enableCloudLogging": "$env_var"}
            },
        },
    )
    if with_env_json:
        _write_json(
            app_dir / "environment.json",
            {
                "app": {
                    "loggingSettings": {
                        "cloudLoggingSettings": {"enableCloudLogging": True}
                    }
                }
            },
        )
    return _PushInvocation()


def _build_missing_app_var_fixture(
    app_dir: Path, *, env_file_mode: str
) -> _PushInvocation:
    _write_json(
        app_dir / "app.json",
        {
            "displayName": "missing_var_app",
            "variableDeclarations": [
                {
                    "name": "API_KEY",
                    "schema": {"type": "STRING", "default": "$env_var"},
                }
            ],
        },
    )
    if env_file_mode == "none":
        return _PushInvocation()
    if env_file_mode == "missing_file":
        return _PushInvocation(
            env_file=str(app_dir.parent / "does_not_exist.json")
        )
    env_path = _write_json(
        app_dir.parent / "incomplete_env.json",
        {"app": {"variableDeclarations": []}},
    )
    return _PushInvocation(env_file=str(env_path))


def _fixture_country_no_yaml11(app_dir: Path) -> _PushInvocation:
    _write_file(
        app_dir / "app.yaml",
        (
            "displayName: yaml11_app\n"
            "country: NO\n"
            "variableDeclarations:\n"
            "  - name: REGION\n"
            "    schema:\n"
            "      type: STRING\n"
            "      default: '$env_var'\n"
        ),
    )
    _write_json(
        app_dir / "environment.json",
        {
            "app": {
                "variableDeclarations": [
                    {"name": "REGION", "schema": {"default": "eu"}}
                ]
            }
        },
    )
    return _PushInvocation()


def _fixture_flat_tools_openapi_schema(app_dir: Path) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "flat_schema_app"})
    _write_file(
        app_dir / "tools" / "api.yaml",
        (
            "openapi: '3.0.0'\n"
            "info:\n"
            "  title: Search API\n"
            "  version: '1.0.0'\n"
            "servers:\n"
            "  - url: '$env_var'\n"
            "paths: {}\n"
        ),
    )
    _write_json(
        app_dir / "tools" / "search" / "search.json",
        {
            "displayName": "search",
            "openApiTool": {"openApiSchema": "tools/api.yaml"},
        },
    )
    _write_json(
        app_dir / "environment.json",
        {
            "tools": {
                "search": {"openApiTool": {"url": "https://search.example.com"}}
            }
        },
    )
    return _PushInvocation()


def _fixture_python_env_files(app_dir: Path) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "py_env_app"})
    _write_file(
        app_dir / "pythonEnvFiles" / "requirements.txt", "requests==2.32.0\n"
    )
    return _PushInvocation()


def _build_version_mode_fixture(
    app_dir: Path, spec: _PushInvocation
) -> _PushInvocation:
    _write_json(app_dir / "app.json", {"displayName": "versioned_app"})
    _write_file(
        app_dir / "global_instruction.txt", "You are a helpful assistant.\n"
    )
    return spec


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_symlink_file_and_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path, monkeypatch, profiles_env, _fixture_symlink_file_and_dir
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_parent_relative_openapi_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        profiles_env,
        _fixture_parent_relative_openapi_schema,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_env_var_openapi_schema_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        profiles_env,
        _fixture_env_var_openapi_schema_path,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_dual_manifests_bool_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        profiles_env,
        _fixture_dual_manifests_bool_env_var,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_dotfiles_and_pycache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path, monkeypatch, profiles_env, _fixture_dotfiles_and_pycache
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
@pytest.mark.parametrize("with_env_json", [True, False])
def test_parity_bool_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profiles_env: str,
    with_env_json: bool,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        profiles_env,
        lambda d: _build_bool_env_var_fixture(d, with_env_json=with_env_json),
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
@pytest.mark.parametrize(
    "env_file_mode", ["none", "missing_file", "incomplete_file"]
)
def test_parity_missing_app_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profiles_env: str,
    env_file_mode: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        profiles_env,
        lambda d: _build_missing_app_var_fixture(
            d, env_file_mode=env_file_mode
        ),
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_country_no_yaml11_coercion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path, monkeypatch, profiles_env, _fixture_country_no_yaml11
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_flat_tools_openapi_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path, monkeypatch, profiles_env, _fixture_flat_tools_openapi_schema
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_python_env_files_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_env: str
) -> None:
    _assert_push_parity(
        tmp_path, monkeypatch, profiles_env, _fixture_python_env_files
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
@pytest.mark.parametrize(
    ("case_id", "spec"),
    [
        ("new_app_no_version", _PushInvocation()),
        (
            "existing_overwrite_with_version",
            _PushInvocation(
                target_app_name=_EXISTING_APP_NAME,
                identifier=_EXISTING_APP_NAME,
                overwrite=True,
                create_version=True,
                version_name="v-parity",
                version_description="parity version",
            ),
        ),
        (
            "existing_no_overwrite_no_version",
            _PushInvocation(
                target_app_name=_EXISTING_APP_NAME,
                identifier=_EXISTING_APP_NAME,
                overwrite=False,
                create_version=False,
            ),
        ),
    ],
)
def test_parity_version_creation_and_target_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profiles_env: str,
    case_id: str,
    spec: _PushInvocation,
) -> None:
    del case_id
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        profiles_env,
        lambda d: _build_version_mode_fixture(d, spec),
    )


def test_cli_app_has_no_build_or_packaging_imports() -> None:
    """``cli/app.py`` must stay decoupled from ``cxas_scrapi.build`` and ``package_app_archive``."""
    assert app_mod.__file__ is not None
    tree = ast.parse(Path(app_mod.__file__).read_text(encoding="utf-8"))
    build_imports: list[str] = []
    packaging_refs: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "cxas_scrapi.build" or alias.name.startswith(
                    "cxas_scrapi.build."
                ):
                    build_imports.append(alias.name)
                if alias.name == "package_app_archive":
                    packaging_refs.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "cxas_scrapi.build" or mod.startswith(
                "cxas_scrapi.build."
            ):
                build_imports.append(mod)
            for alias in node.names:
                if alias.name == "package_app_archive":
                    packaging_refs.append(f"{mod}.{alias.name}")
        elif isinstance(node, ast.Name) and node.id == "package_app_archive":
            packaging_refs.append(node.id)
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "package_app_archive"
        ):
            packaging_refs.append(node.attr)

    assert build_imports == []
    assert packaging_refs == []


def test_ordinary_push_does_not_import_build_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running ordinary ``_app_push`` must never load ``cxas_scrapi.build``."""
    for mod_name in list(sys.modules):
        if mod_name == "cxas_scrapi.build" or mod_name.startswith(
            "cxas_scrapi.build."
        ):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    app_dir = tmp_path / "ordinary_app"
    _write_json(app_dir / "app.json", {"displayName": "Ordinary App"})
    client = RecordingAppsClient()
    spec = _PushInvocation()
    outcome = _invoke_push(
        app_mod._app_push, app_dir, client, spec, _make_namespace(spec)
    )

    assert outcome.exc_type is None
    assert outcome.returned == client.imported_app_name
    loaded_build_mods = [
        name
        for name in sys.modules
        if name == "cxas_scrapi.build" or name.startswith("cxas_scrapi.build.")
    ]
    assert loaded_build_mods == []
