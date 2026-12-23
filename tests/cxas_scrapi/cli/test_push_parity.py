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

"""Direct CLI dispatch and legacy ``_app_push`` behavioral invariant tests.

Verifies ordinary ``cxas push`` CLI argument dispatch, legacy target
precedence, ZIP staging/YAML 1.1/``$env_var`` semantics, and zero lazy imports
of ``cxas_scrapi.build`` or ``cxas_scrapi.core.packaging`` on both ordinary
and archive push paths.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from typing import TYPE_CHECKING

import pytest
import yaml

from cxas_scrapi.cli import app as app_mod
from cxas_scrapi.cli import archive_push
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.cli.utils import LazyCallable
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    ArtifactDescriptor,
)
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.app_fixtures import write_file
from tests.cxas_scrapi.cli.cli_helpers import (
    REPO_ROOT,
    CallRecord,
    RecordingAppsClient,
    clear_build_modules,
    extract_zip_entries,
    loaded_build_modules,
)

if TYPE_CHECKING:
    from pathlib import Path

_EXISTING_APP_NAME = "projects/test-proj/locations/us/apps/app-existing"
_OTHER_APP_NAME = "projects/test-proj/locations/us/apps/app-other"
_PACKAGING_MODULE = "cxas_scrapi.core.packaging"


@pytest.fixture(autouse=True)
def _stub_record_last_push(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CXAS_USER", "test@example.com")
    monkeypatch.setattr(app_mod, "record_last_push", lambda *_a, **_kw: {})
    monkeypatch.setattr(archive_push, "record_last_push", lambda *_a, **_kw: {})


def _make_minimal_app(tmp_path: Path, name: str = "app") -> Path:
    app_dir = tmp_path / name
    write_file(app_dir / "app.json", {"displayName": "CLI Dispatch App"})
    return app_dir


def _dispatch_cli_push(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    client: RecordingAppsClient,
) -> tuple[str | None, argparse.Namespace, list[tuple[str | None, str | None]]]:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    clear_build_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, _PACKAGING_MODULE, raising=False)
    init_calls: list[tuple[str | None, str | None]] = []

    def _fake_apps(
        project_id: str | None = None, location: str | None = None
    ) -> RecordingAppsClient:
        init_calls.append((project_id, location))
        return client

    monkeypatch.setattr(app_mod, "Apps", _fake_apps)
    monkeypatch.setattr(app_mod, "Versions", client.make_versions_cls())

    args = cli_main.get_parser().parse_args(["push", *argv])
    returned = args.func(args)
    return returned, args, init_calls


@pytest.mark.parametrize(
    ("extra_argv", "expected_calls", "expected_return", "expected_stdout"),
    [
        pytest.param(
            ["--to", _EXISTING_APP_NAME],
            [
                (
                    "import_app",
                    {
                        "app_name": _EXISTING_APP_NAME,
                        "conflict_strategy": None,
                    },
                )
            ],
            _EXISTING_APP_NAME,
            (
                "Pushing to existing app...",
                "Uploading to CES...",
                f"Successfully pushed to: {_EXISTING_APP_NAME}",
            ),
            id="to_full_resource_name",
        ),
        pytest.param(
            [
                "--to",
                "Resolved Display",
                "--project-id",
                "test-proj",
                "--location",
                "us",
            ],
            [
                (
                    "get_app_by_display_name",
                    {"display_name": "Resolved Display"},
                ),
                (
                    "import_app",
                    {
                        "app_name": _EXISTING_APP_NAME,
                        "conflict_strategy": None,
                    },
                ),
            ],
            _EXISTING_APP_NAME,
            (
                "Pushing to existing app...",
                "Uploading to CES...",
                f"Successfully pushed to: {_EXISTING_APP_NAME}",
            ),
            id="to_display_name_resolves_resource",
        ),
        pytest.param(
            ["--app-name", _EXISTING_APP_NAME],
            [
                (
                    "import_app",
                    {
                        "app_name": _EXISTING_APP_NAME,
                        "conflict_strategy": None,
                    },
                )
            ],
            _EXISTING_APP_NAME,
            (
                "Pushing to existing app...",
                "Uploading to CES...",
                f"Successfully pushed to: {_EXISTING_APP_NAME}",
            ),
            id="app_name_full_resource_name",
        ),
        pytest.param(
            [
                "--app-name",
                "Resolved Display",
                "--project-id",
                "test-proj",
                "--location",
                "us",
            ],
            [
                (
                    "get_app_by_display_name",
                    {"display_name": "Resolved Display"},
                ),
                (
                    "import_app",
                    {
                        "app_name": "Resolved Display",
                        "conflict_strategy": None,
                    },
                ),
            ],
            "Resolved Display",
            (
                "Pushing to existing app...",
                "Uploading to CES...",
                "Successfully pushed to: Resolved Display",
            ),
            id="app_name_display_name_preserves_legacy_raw_target",
        ),
        pytest.param(
            [
                "--to",
                "Resolved Display",
                "--app-name",
                _OTHER_APP_NAME,
                "--project-id",
                "test-proj",
                "--location",
                "us",
            ],
            [
                (
                    "get_app_by_display_name",
                    {"display_name": "Resolved Display"},
                ),
                (
                    "import_app",
                    {
                        "app_name": _OTHER_APP_NAME,
                        "conflict_strategy": None,
                    },
                ),
            ],
            _OTHER_APP_NAME,
            (
                "Pushing to existing app...",
                "Uploading to CES...",
                f"Successfully pushed to: {_OTHER_APP_NAME}",
            ),
            id="to_and_app_name_preserves_legacy_app_name_precedence",
        ),
        pytest.param(
            [
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--display-name",
                "Brand New App",
            ],
            [("import_as_new_app", {"display_name": "Brand New App"})],
            _EXISTING_APP_NAME,
            (
                "No target specified",
                "Uploading to CES...",
                f"Successfully pushed: {_EXISTING_APP_NAME}",
            ),
            id="no_target_creates_new_app_with_display_name",
        ),
        pytest.param(
            ["--to", _EXISTING_APP_NAME, "--overwrite"],
            [
                (
                    "import_app",
                    {
                        "app_name": _EXISTING_APP_NAME,
                        "conflict_strategy": "OVERWRITE",
                    },
                )
            ],
            _EXISTING_APP_NAME,
            (
                "Pushing to existing app...",
                "Uploading to CES...",
                f"Successfully pushed to: {_EXISTING_APP_NAME}",
            ),
            id="overwrite_flag_sets_conflict_strategy",
        ),
    ],
)
def test_cli_push_dispatch_target_modes_and_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_argv: list[str],
    expected_calls: list[CallRecord],
    expected_return: str,
    expected_stdout: tuple[str, ...],
) -> None:
    app_dir = _make_minimal_app(tmp_path)
    client = RecordingAppsClient(
        imported_app_name=_EXISTING_APP_NAME,
        apps_by_display_name={"Resolved Display": _EXISTING_APP_NAME},
    )

    returned, _, init_calls = _dispatch_cli_push(
        monkeypatch, ["--app-dir", str(app_dir), *extra_argv], client
    )

    out = capsys.readouterr().out
    assert returned == expected_return
    assert init_calls == [("test-proj", "us")]
    assert client.calls == expected_calls
    assert f"Pushing app from {app_dir}..." in out
    for line in expected_stdout:
        assert line in out
    assert loaded_build_modules() == []
    assert _PACKAGING_MODULE not in sys.modules


def test_cli_push_dispatch_create_version_with_name_and_description(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir = _make_minimal_app(tmp_path)
    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)

    returned, args, _ = _dispatch_cli_push(
        monkeypatch,
        [
            "--app-dir",
            str(app_dir),
            "--to",
            _EXISTING_APP_NAME,
            "--overwrite",
            "--create-version",
            "--version-name",
            "v-cli",
            "--version-description",
            "CLI release snapshot",
        ],
        client,
    )

    out = capsys.readouterr().out
    assert returned == _EXISTING_APP_NAME
    assert args.created_version_name == f"{_EXISTING_APP_NAME}/versions/v1"
    assert client.calls == [
        (
            "import_app",
            {
                "app_name": _EXISTING_APP_NAME,
                "conflict_strategy": "OVERWRITE",
            },
        ),
        (
            "create_version",
            {
                "app_name": _EXISTING_APP_NAME,
                "display_name": "v-cli",
                "description": "CLI release snapshot",
            },
        ),
    ]
    assert f"Pushing app from {app_dir}..." in out
    assert "Pushing to existing app..." in out
    assert "Uploading to CES..." in out
    assert f"Successfully pushed to: {_EXISTING_APP_NAME}" in out
    assert f"Creating version for {_EXISTING_APP_NAME}..." in out
    assert f"Created app version: {_EXISTING_APP_NAME}/versions/v1" in out


def test_legacy_app_push_omits_python_env_files_and_app_yml_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    app_dir = tmp_path / "py_env_and_yml"
    write_file(app_dir / "app.yml", "displayName: Yml Only\n")
    write_file(
        app_dir / "pythonEnvFiles" / "requirements.txt", "requests==2.32.0\n"
    )
    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="Yml Only",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    entries = extract_zip_entries(client.uploaded_zips[0])
    assert "agent/app.yml" not in entries
    assert "agent/pythonEnvFiles/requirements.txt" not in entries

    yaml_dir = tmp_path / "with_app_yaml"
    write_file(yaml_dir / "app.yaml", "displayName: Yaml Included\n")
    write_file(
        yaml_dir / "pythonEnvFiles" / "requirements.txt", "requests==2.32.0\n"
    )
    client_yaml = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    app_mod._app_push(
        app_dir=str(yaml_dir),
        apps_client=client_yaml,
        display_name="Yaml Included",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    yaml_entries = extract_zip_entries(client_yaml.uploaded_zips[0])
    assert "agent/app.yaml" in yaml_entries
    assert "agent/pythonEnvFiles/requirements.txt" not in yaml_entries


def test_legacy_app_push_yaml11_no_coercion_and_env_file_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    app_dir = tmp_path / "yaml11_env_app"
    write_file(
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
    write_file(
        app_dir / "tools" / "api" / "api.json",
        {"displayName": "api", "openApiTool": {"url": "$env_var"}},
    )
    env_file = write_file(
        tmp_path / "custom_env.json",
        {
            "app": {
                "variableDeclarations": [
                    {"name": "REGION", "schema": {"default": "eu"}}
                ]
            },
            "tools": {
                "api": {"openApiTool": {"url": "https://api.example.com"}}
            },
        },
    )

    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="yaml11_app",
        env_file=str(env_file),
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    entries = extract_zip_entries(client.uploaded_zips[0])
    parsed_app = yaml.safe_load(entries["agent/app.yaml"].data.decode("utf-8"))
    assert (type(parsed_app["country"]), parsed_app["country"]) == (bool, False)
    var_decl = parsed_app["variableDeclarations"][0]
    assert var_decl["schema"]["default"] == "eu"
    parsed_tool = json.loads(
        entries["agent/tools/api/api.json"].data.decode("utf-8")
    )
    assert parsed_tool["openApiTool"]["url"] == "https://api.example.com"


def test_legacy_app_push_fails_when_missing_env_file_leaves_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    app_dir = tmp_path / "missing_env_app"
    write_file(
        app_dir / "app.json",
        {
            "displayName": "missing_env_app",
            "variableDeclarations": [
                {
                    "name": "API_KEY",
                    "schema": {"type": "STRING", "default": "$env_var"},
                }
            ],
        },
    )
    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    with pytest.raises(SystemExit) as exc_info:
        app_mod._app_push(
            app_dir=str(app_dir),
            apps_client=client,
            display_name="missing_env_app",
            env_file=str(tmp_path / "missing.json"),
            args=argparse.Namespace(overwrite=False, create_version=False),
        )

    assert exc_info.value.code == 1
    assert client.calls == []


def test_legacy_app_push_includes_dotfiles_and_pycache_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    app_dir = tmp_path / "dotfiles_app"
    write_file(app_dir / "app.json", {"displayName": "dotfiles_app"})
    write_file(
        app_dir / "tools" / "t1" / "t1.json",
        {"displayName": "t1", "pythonFunction": {"name": "fn"}},
    )
    write_file(app_dir / "tools" / ".hidden.txt", "hidden\n")
    write_file(app_dir / "tools" / "t1" / ".dotfile", "dot\n")
    write_file(
        app_dir / "tools" / "t1" / "__pycache__" / "mod.pyc", b"\x00\x01pyc"
    )

    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="dotfiles_app",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    entries = extract_zip_entries(client.uploaded_zips[0])
    assert entries["agent/tools/.hidden.txt"].data == b"hidden\n"
    assert entries["agent/tools/t1/.dotfile"].data == b"dot\n"
    assert entries["agent/tools/t1/__pycache__/mod.pyc"].data == b"\x00\x01pyc"


def test_ordinary_push_does_not_import_build_or_packaging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running ordinary ``_app_push`` must never load build or packaging."""
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    clear_build_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, _PACKAGING_MODULE, raising=False)

    app_dir = _make_minimal_app(tmp_path, "ordinary_app")
    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    returned = app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="Ordinary App",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    assert returned == _EXISTING_APP_NAME
    assert loaded_build_modules() == []
    assert _PACKAGING_MODULE not in sys.modules


def test_archive_push_does_not_import_build_or_packaging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running archive push must never load build or packaging modules."""
    clear_build_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, _PACKAGING_MODULE, raising=False)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agent/app.json", '{"displayName": "Archive App"}\n')
    zip_bytes = buf.getvalue()
    zip_path = tmp_path / "archive.zip"
    zip_path.write_bytes(zip_bytes)
    ArtifactDescriptor(
        zip_sha256=hashlib.sha256(zip_bytes).hexdigest()
    ).save_json(zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))

    ns = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=False,
        deployment=None,
        app_version=None,
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), ns)
    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    returned = archive_push.push_archive(
        prepared,
        client,
        target_app_name=_EXISTING_APP_NAME,
        identifier=_EXISTING_APP_NAME,
        args=ns,
    )

    assert returned == _EXISTING_APP_NAME
    assert loaded_build_modules() == []
    assert _PACKAGING_MODULE not in sys.modules


def test_importing_cli_app_and_ordinary_push_keeps_archive_modules_unloaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GA ``cxas_scrapi.cli.app`` import and ordinary push stay lazy on archive code."""
    archive_mods = (
        "cxas_scrapi.cli.archive_push",
        "cxas_scrapi.cli.archive_verify",
        "cxas_scrapi.core.artifact_lock",
    )
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, cxas_scrapi.cli.app; "
                f"loaded = [m for m in {archive_mods!r} if m in sys.modules]; "
                "assert not loaded, loaded"
            ),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    for mod_name in archive_mods:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setattr(
        app_mod,
        "_dispatch_archive_push",
        LazyCallable("cxas_scrapi.cli.archive_push", "dispatch_archive_push"),
    )
    app_dir = _make_minimal_app(tmp_path, "ga_push_app")
    client = RecordingAppsClient(imported_app_name=_EXISTING_APP_NAME)
    returned, _, _ = _dispatch_cli_push(
        monkeypatch,
        ["--app-dir", str(app_dir), "--to", _EXISTING_APP_NAME],
        client,
    )
    assert returned == _EXISTING_APP_NAME
    assert [m for m in archive_mods if m in sys.modules] == []


def test_flag_on_ordinary_push_keeps_build_and_packaging_unloaded() -> None:
    """With profiles enabled, ordinary ``cxas push`` must stay lazy on build/packaging."""
    forbidden_prefixes = (
        "cxas_scrapi.build",
        "cxas_scrapi.core.packaging",
        "cxas_scrapi.core.artifact_lock",
        "cxas_scrapi.cli.archive_push",
        "cxas_scrapi.cli.archive_verify",
    )
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env[ENV_EXPERIMENTAL_PROFILES] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from cxas_scrapi.cli.main import get_parser; "
                "get_parser().parse_args(['push', '--app-dir', '.']); "
                f"prefixes = {forbidden_prefixes!r}; "
                "leaked = sorted(m for m in sys.modules if any("
                "m == p or m.startswith(p + '.') for p in prefixes)); "
                "assert not leaked, leaked"
            ),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
