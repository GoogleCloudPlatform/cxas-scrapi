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

"""Unit tests for ``ArtifactDescriptor`` and ``cxas push --archive``."""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from cxas_scrapi.cli import app as app_mod
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.core import contracts as contracts_mod
from cxas_scrapi.core.contracts import (
    ArtifactDescriptor,
    ArtifactTarget,
    MemberSpec,
    descriptor_path_for_archive,
)
from tests.oracle.push_5278cea8 import RecordingAppsClient

_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_APP_NAME = "projects/test-proj/locations/us/apps/app-123"


def _make_archive_pair(
    tmp_path: Path,
    *,
    zip_bytes: bytes | None = None,
    app_version: str | None = None,
    deployment: str | None = None,
    write_descriptor: bool = True,
    override_sha: str | None = None,
) -> tuple[Path, Path, bytes]:
    if zip_bytes is None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "agent/app.yaml", "displayName: Archive App\ncountry: NO\n"
            )
        zip_bytes = buf.getvalue()

    zip_path = tmp_path / "brand_web_prod.zip"
    zip_path.write_bytes(zip_bytes)
    desc_path = descriptor_path_for_archive(zip_path)
    if write_descriptor:
        desc = ArtifactDescriptor(
            member=MemberSpec(
                profile_id="brand_a",
                channel="WEB",
                environment="prod",
            ),
            zip_sha256=(
                override_sha
                if override_sha is not None
                else hashlib.sha256(zip_bytes).hexdigest()
            ),
            build_manifest_sha256="abc123",
            target=ArtifactTarget(
                project="test-proj",
                location="us",
                app=_APP_NAME,
            ),
            version_label="v1.0.0",
            app_version=app_version,
            deployment=deployment,
            lock={"builder": "test"},
        )
        desc.save_json(desc_path)
    return zip_path, desc_path, zip_bytes


class _FakeUpdatedDeployment:
    def __init__(self, name: str) -> None:
        self.name = name


class _RecordingDeployments:
    calls: list[tuple[str, str, str, str]] = []

    def __init__(self, *, app_name: str, creds: Any = None) -> None:
        self._app_name = app_name
        self._creds = creds

    def update_deployment(
        self, *, deployment_id: str, app_version: str
    ) -> _FakeUpdatedDeployment:
        full_name = f"{self._app_name}/deployments/{deployment_id}"
        self.calls.append(
            (self._app_name, deployment_id, app_version, full_name)
        )
        return _FakeUpdatedDeployment(name=full_name)


def test_contracts_module_is_a_leaf_without_build_or_cli_imports() -> None:
    assert contracts_mod.__file__ is not None
    tree = ast.parse(Path(contracts_mod.__file__).read_text(encoding="utf-8"))
    forbidden: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(
                    ("cxas_scrapi.build", "cxas_scrapi.cli")
                ):
                    forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.startswith(("cxas_scrapi.build", "cxas_scrapi.cli")):
                forbidden.append(mod)
    assert forbidden == []


def test_artifact_descriptor_round_trip_ignores_unknown_keys(
    tmp_path: Path,
) -> None:
    desc = ArtifactDescriptor(
        member=MemberSpec(
            profile_id="p1", channel="VOICE_TELEPHONY", environment="staging"
        ),
        zip_sha256="deadbeef",
        build_manifest_sha256="cafebabe",
        target=ArtifactTarget(project="proj", location="us", app=_APP_NAME),
        version_label="2026.01",
        app_version=f"{_APP_NAME}/versions/v1",
        deployment=f"{_APP_NAME}/deployments/dep-1",
        lock={"foo": "bar"},
    )
    path = tmp_path / "out.artifact.json"
    desc.save_json(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["future_top_level_field"] = {"nested": True}
    raw["member"]["future_member_field"] = 42
    raw["target"]["future_target_field"] = "ignored"
    path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    loaded = ArtifactDescriptor.load_json(path)
    assert loaded == desc


def test_push_archive_uploads_verbatim_bytes_without_yaml_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    def _forbid_yaml(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "YAML loader must not be called for --archive push"
        )

    monkeypatch.setattr(yaml, "safe_load", _forbid_yaml)
    monkeypatch.setattr(yaml, "load", _forbid_yaml)

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=True,
        create_version=False,
        deployment=None,
    )
    returned = app_mod._app_push_archive(
        archive=str(zip_path),
        apps_client=client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )

    assert returned == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.calls == [
        (
            "import_app",
            {"app_name": _APP_NAME, "conflict_strategy": "OVERWRITE"},
        )
    ]


def test_push_archive_rejects_sha256_mismatch_before_import(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, override_sha="0" * 64)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    with pytest.raises(SystemExit) as exc_info:
        app_mod._app_push_archive(
            archive=str(zip_path),
            apps_client=client,
            target_app_name=_APP_NAME,
            identifier=_APP_NAME,
            args=argparse.Namespace(overwrite=False, create_version=False),
        )

    assert exc_info.value.code == 1
    assert client.calls == []
    assert client.uploaded_zips == []
    assert "SHA-256 mismatch" in capsys.readouterr().out


def test_push_archive_rejects_missing_descriptor_before_import(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, write_descriptor=False)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    with pytest.raises(SystemExit) as exc_info:
        app_mod._app_push_archive(
            archive=str(zip_path),
            apps_client=client,
            target_app_name=_APP_NAME,
            identifier=_APP_NAME,
            args=argparse.Namespace(overwrite=False, create_version=False),
        )

    assert exc_info.value.code == 1
    assert client.calls == []
    assert "Artifact descriptor not found" in capsys.readouterr().out


def test_push_archive_create_version_updates_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, desc_path, raw_bytes = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    monkeypatch.setattr(app_mod, "Versions", client.make_versions_cls())

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=True,
        version_name="release-1",
        version_description="automated archive push",
        deployment=None,
    )
    app_mod._app_push_archive(
        archive=str(zip_path),
        apps_client=client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )

    assert client.uploaded_zips == [raw_bytes]
    assert args.created_version_name == f"{_APP_NAME}/versions/v1"
    updated = ArtifactDescriptor.load_json(desc_path)
    assert updated.app_version == f"{_APP_NAME}/versions/v1"
    assert updated.deployment is None


def test_push_archive_deployment_with_create_version_pins_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    _RecordingDeployments.calls = []
    monkeypatch.setattr(app_mod, "Versions", client.make_versions_cls())
    monkeypatch.setattr(app_mod, "Deployments", _RecordingDeployments)

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=True,
        create_version=True,
        version_name="release-2",
        version_description=None,
        deployment=f"{_APP_NAME}/deployments/prod-web",
    )
    app_mod._app_push_archive(
        archive=str(zip_path),
        apps_client=client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )

    expected_ver = f"{_APP_NAME}/versions/v1"
    expected_dep = f"{_APP_NAME}/deployments/prod-web"
    assert _RecordingDeployments.calls == [
        (_APP_NAME, "prod-web", expected_ver, expected_dep)
    ]
    updated = ArtifactDescriptor.load_json(desc_path)
    assert updated.app_version == expected_ver
    assert updated.deployment == expected_dep


@pytest.mark.parametrize(
    "bad_version",
    [None, "", "-", "versions/-", f"{_APP_NAME}/versions/-"],
)
def test_push_archive_refuses_deployment_pin_without_concrete_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_version: str | None,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=bad_version)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    _RecordingDeployments.calls = []
    monkeypatch.setattr(app_mod, "Deployments", _RecordingDeployments)

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=False,
        deployment="prod-web",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod._app_push_archive(
            archive=str(zip_path),
            apps_client=client,
            target_app_name=_APP_NAME,
            identifier=_APP_NAME,
            args=args,
        )

    assert exc_info.value.code == 1
    assert _RecordingDeployments.calls == []
    assert client.calls == []
    out = capsys.readouterr().out
    assert "concrete app_version" in out or "versions/-" in out


def test_ordinary_push_on_build_output_prints_hint_and_keeps_legacy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for mod_name in list(sys.modules):
        if mod_name == "cxas_scrapi.build" or mod_name.startswith(
            "cxas_scrapi.build."
        ):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    app_dir = tmp_path / "built_app"
    app_dir.mkdir()
    (app_dir / ".cxas-build-output").write_text(
        "cxas-build\n", encoding="utf-8"
    )
    (app_dir / "app.yaml").write_text(
        "displayName: Built App\n"
        "country: NO\n"
        "variableDeclarations:\n"
        "  - name: ENV\n"
        "    schema:\n"
        "      type: STRING\n"
        "      default: '$env_var'\n",
        encoding="utf-8",
    )
    (app_dir / "environment.json").write_text(
        json.dumps(
            {
                "app": {
                    "variableDeclarations": [
                        {"name": "ENV", "schema": {"default": "prod"}}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    returned = app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="Built App",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    assert returned == _APP_NAME
    out = capsys.readouterr().out
    assert (
        "Note: detected 'cxas build' output (.cxas-build-output); for "
        "YAML 1.2 and deterministic uploads, use 'cxas package' + "
        "'cxas push --archive <zip>'."
    ) in out
    with zipfile.ZipFile(io.BytesIO(client.uploaded_zips[0])) as zf:
        pushed_app = yaml.safe_load(zf.read("agent/app.yaml").decode("utf-8"))
    # Legacy YAML 1.1 path is unchanged: NO is still coerced to False.
    assert pushed_app["country"] is False
    assert [
        m
        for m in sys.modules
        if m == "cxas_scrapi.build" or m.startswith("cxas_scrapi.build.")
    ] == []


def test_push_cli_archive_and_deployment_flags_are_feature_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    parser_off = cli_main.get_parser()
    with pytest.raises(SystemExit):
        parser_off.parse_args(["push", "--archive", "a.zip"])
    with pytest.raises(SystemExit):
        parser_off.parse_args(["push", "--deployment", "dep-1"])

    monkeypatch.setenv(_PROFILES_FLAG, "1")
    parser_on = cli_main.get_parser()
    parsed = parser_on.parse_args(
        ["push", "--archive", "a.zip", "--deployment", "dep-1"]
    )
    assert parsed.archive == "a.zip"
    assert parsed.deployment == "dep-1"


def test_ordinary_push_rejects_deployment_flag_without_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain App"}), encoding="utf-8"
    )
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    with pytest.raises(SystemExit) as exc_info:
        app_mod._app_push(
            app_dir=str(app_dir),
            apps_client=client,
            display_name="Plain App",
            args=argparse.Namespace(
                overwrite=False, create_version=False, deployment="prod-web"
            ),
        )

    assert exc_info.value.code == 1
    assert client.calls == []
    assert "--deployment requires --archive" in capsys.readouterr().out
