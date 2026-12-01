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

"""Parity tests asserting ``_app_push`` matches the ``5278cea8`` baseline.

Every fixture runs against both the ``5278cea8`` baseline (exported with
``git archive`` and executed in an isolated subprocess) and the live
``cxas_scrapi.cli.app._app_push`` on identical fresh directory copies, with
``CXAS_EXPERIMENTAL_PROFILES`` both unset and set to ``"1"``.
"""

from __future__ import annotations

import argparse
import ast
import base64
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.cli import app as app_mod
from tests.cxas_scrapi.cli.conftest import (
    REPO_ROOT,
    RecordingAppsClient,
    extract_zip_entries,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_EXISTING_APP_NAME = "projects/test-proj/locations/us/apps/app-existing"
_RUNTIME_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError)


@dataclass(frozen=True)
class _PushInvocation:
    """Parameters passed to both baseline and live ``_app_push``."""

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


@dataclass(frozen=True)
class _PushRun:
    """JSON-portable record of one ``_app_push`` run (baseline or live)."""

    outcome: _PushOutcome
    calls: list[Any]
    uploaded_zips: list[bytes]
    created_version_name: str | None

    def to_json(self) -> str:
        return json.dumps(
            {
                "outcome": asdict(self.outcome),
                "calls": self.calls,
                "uploaded_zips": [
                    base64.b64encode(z).decode("ascii")
                    for z in self.uploaded_zips
                ],
                "created_version_name": self.created_version_name,
            }
        )

    @classmethod
    def from_json(cls, text: str) -> _PushRun:
        data = json.loads(text)
        return cls(
            outcome=_PushOutcome(**data["outcome"]),
            calls=data["calls"],
            uploaded_zips=[base64.b64decode(z) for z in data["uploaded_zips"]],
            created_version_name=data["created_version_name"],
        )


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


def _run_push_in_process(app_dir: Path, spec: _PushInvocation) -> _PushRun:
    """Run ``app_mod._app_push`` (whatever ``cxas_scrapi`` resolves to)."""
    client = RecordingAppsClient()
    ns = _make_namespace(spec)
    original_versions = app_mod.Versions
    app_mod.Versions = client.make_versions_cls()
    try:
        outcome = _invoke_push(app_mod._app_push, app_dir, client, spec, ns)
    finally:
        app_mod.Versions = original_versions
    # JSON round-trip so tuples match the baseline's deserialized lists.
    return _PushRun(
        outcome=outcome,
        calls=json.loads(json.dumps(client.calls)),
        uploaded_zips=list(client.uploaded_zips),
        created_version_name=getattr(ns, "created_version_name", None),
    )


def _run_push_baseline(
    baseline_src: Path, app_dir: Path, spec: _PushInvocation
) -> _PushRun:
    """Run the ``5278cea8`` ``_app_push`` in a subprocess on ``baseline_src``."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(baseline_src), str(REPO_ROOT)])
    env["PYTHONWARNINGS"] = "ignore::FutureWarning"
    result_path = app_dir.parent / "baseline_result.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--expect-src",
            str(baseline_src),
            "--app-dir",
            str(app_dir),
            "--spec-json",
            json.dumps(asdict(spec)),
            "--out",
            str(result_path),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    return _PushRun.from_json(result_path.read_text(encoding="utf-8"))


def _baseline_main(argv: list[str]) -> int:
    """Subprocess entry point: run the baseline push and dump a ``_PushRun``."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-src", required=True)
    parser.add_argument("--app-dir", required=True)
    parser.add_argument("--spec-json", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    assert app_mod.__file__ is not None
    loaded_from = Path(app_mod.__file__).resolve()
    expected = Path(args.expect_src).resolve()
    if expected not in loaded_from.parents:
        print(
            f"baseline resolved cxas_scrapi from {loaded_from}, "
            f"expected a path under {expected}",
            file=sys.stderr,
        )
        return 2
    spec = _PushInvocation(**json.loads(args.spec_json))
    run = _run_push_in_process(Path(args.app_dir), spec)
    Path(args.out).write_text(run.to_json(), encoding="utf-8")
    return 0


def _assert_push_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    baseline_src: Path,
    profiles_env: str,
    build_fixture: Callable[[Path], _PushInvocation],
) -> None:
    if profiles_env:
        monkeypatch.setenv(_PROFILES_FLAG, profiles_env)
    else:
        monkeypatch.delenv(_PROFILES_FLAG, raising=False)

    baseline_app = tmp_path / "baseline_case" / "app"
    current_app = tmp_path / "current_case" / "app"
    baseline_app.mkdir(parents=True)
    current_app.mkdir(parents=True)

    baseline_spec = build_fixture(baseline_app)
    current_spec = build_fixture(current_app)

    baseline = _run_push_baseline(baseline_src, baseline_app, baseline_spec)
    current = _run_push_in_process(current_app, current_spec)

    assert current.outcome == baseline.outcome
    assert current.calls == baseline.calls
    assert len(current.uploaded_zips) == len(baseline.uploaded_zips)
    for cur_zip, base_zip in zip(
        current.uploaded_zips, baseline.uploaded_zips, strict=True
    ):
        assert extract_zip_entries(cur_zip) == extract_zip_entries(base_zip)
    assert current.created_version_name == baseline.created_version_name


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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_symlink_file_and_dir,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_parent_relative_openapi_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_parent_relative_openapi_schema,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_env_var_openapi_schema_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_env_var_openapi_schema_path,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_dual_manifests_bool_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_dual_manifests_bool_env_var,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_dotfiles_and_pycache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_dotfiles_and_pycache,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
@pytest.mark.parametrize("with_env_json", [True, False])
def test_parity_bool_env_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
    with_env_json: bool,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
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
    oracle_src_dir: Path,
    profiles_env: str,
    env_file_mode: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        lambda d: _build_missing_app_var_fixture(
            d, env_file_mode=env_file_mode
        ),
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_country_no_yaml11_coercion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_country_no_yaml11,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_flat_tools_openapi_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_flat_tools_openapi_schema,
    )


@pytest.mark.parametrize("profiles_env", ["", "1"])
def test_parity_python_env_files_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oracle_src_dir: Path,
    profiles_env: str,
) -> None:
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
        profiles_env,
        _fixture_python_env_files,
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
    oracle_src_dir: Path,
    profiles_env: str,
    case_id: str,
    spec: _PushInvocation,
) -> None:
    del case_id
    _assert_push_parity(
        tmp_path,
        monkeypatch,
        oracle_src_dir,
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


if __name__ == "__main__":
    raise SystemExit(_baseline_main(sys.argv[1:]))
