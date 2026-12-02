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
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

import pytest
import yaml

from cxas_scrapi.cli import app as app_mod
from cxas_scrapi.cli import archive_push
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    ArtifactDescriptor,
    MemberSpec,
)
from tests.cxas_scrapi.cli.conftest import (
    RecordingAppsClient,
    clear_build_modules,
    loaded_build_modules,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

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
    desc_path = zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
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
            app_version=app_version,
            deployment=deployment,
        )
        desc.save_json(desc_path)
    return zip_path, desc_path, zip_bytes


class _FakeUpdatedDeployment(NamedTuple):
    name: str


@dataclass(kw_only=True)
class _RecordingDeployments:
    app_name: str
    creds: Any = None
    calls: ClassVar[list[tuple[str, str, str, str]]] = []

    def update_deployment(
        self, *, deployment_id: str, app_version: str
    ) -> _FakeUpdatedDeployment:
        full_name = f"{self.app_name}/deployments/{deployment_id}"
        self.calls.append(
            (self.app_name, deployment_id, app_version, full_name)
        )
        return _FakeUpdatedDeployment(name=full_name)


def _forbid_api_call(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("No Apps client or API resolution should occur")


def _scenario_sha_mismatch(tmp_path: Path) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(tmp_path, override_sha="0" * 64)
    return argparse.Namespace(
        archive=str(zip_path),
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=False,
        create_version=False,
        deployment=None,
    )


def _scenario_missing_descriptor(tmp_path: Path) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(tmp_path, write_descriptor=False)
    return argparse.Namespace(
        archive=str(zip_path),
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=False,
        create_version=False,
        deployment=None,
    )


def _scenario_corrupted_descriptor(tmp_path: Path) -> argparse.Namespace:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    desc_path.write_text("{corrupted-json", encoding="utf-8")
    return argparse.Namespace(
        archive=str(zip_path),
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=False,
        create_version=False,
        deployment=None,
    )


def _scenario_missing_archive(tmp_path: Path) -> argparse.Namespace:
    missing_zip = tmp_path / "does_not_exist.zip"
    return argparse.Namespace(
        archive=str(missing_zip),
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=False,
        create_version=False,
        deployment=None,
    )


def _scenario_draft_version_pin(tmp_path: Path) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version="versions/-")
    return argparse.Namespace(
        archive=str(zip_path),
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=False,
        create_version=False,
        deployment="prod-web",
    )


def _scenario_deployment_without_archive(tmp_path: Path) -> argparse.Namespace:
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    return argparse.Namespace(
        app_dir=str(app_dir),
        archive=None,
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=False,
        create_version=False,
        deployment="prod-web",
    )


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
    returned = archive_push.push_archive(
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


@pytest.mark.parametrize(
    ("setup_args", "expected_fragment"),
    [
        pytest.param(
            _scenario_sha_mismatch,
            "SHA-256 mismatch",
            id="sha256_mismatch",
        ),
        pytest.param(
            _scenario_missing_descriptor,
            "Artifact descriptor not found",
            id="missing_descriptor",
        ),
        pytest.param(
            _scenario_corrupted_descriptor,
            "Failed to push app:",
            id="corrupted_descriptor",
        ),
        pytest.param(
            _scenario_missing_archive,
            "Archive file not found",
            id="missing_archive",
        ),
    ],
)
def test_push_archive_rejects_invalid_archive_before_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    setup_args: Callable[[Path], argparse.Namespace],
    expected_fragment: str,
) -> None:
    args = setup_args(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    with pytest.raises(SystemExit) as exc_info:
        archive_push.push_archive(
            archive=args.archive,
            apps_client=client,
            target_app_name=_APP_NAME,
            identifier=_APP_NAME,
            args=args,
        )

    assert exc_info.value.code == 1
    assert client.calls == []
    assert client.uploaded_zips == []
    assert expected_fragment in capsys.readouterr().out


@pytest.mark.parametrize(
    ("setup_args", "expected_fragment"),
    [
        pytest.param(
            _scenario_corrupted_descriptor,
            "Failed to push app:",
            id="corrupted_descriptor",
        ),
        pytest.param(
            _scenario_missing_descriptor,
            "Artifact descriptor not found",
            id="missing_descriptor",
        ),
        pytest.param(
            _scenario_sha_mismatch,
            "SHA-256 mismatch",
            id="sha256_mismatch",
        ),
        pytest.param(
            _scenario_missing_archive,
            "Archive file not found",
            id="missing_archive",
        ),
        pytest.param(
            _scenario_draft_version_pin,
            "versions/-",
            id="deployment_draft_version",
        ),
        pytest.param(
            _scenario_deployment_without_archive,
            "--deployment requires --archive",
            id="deployment_without_archive",
        ),
    ],
)
def test_app_push_validates_locally_before_any_apps_client_or_api_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup_args: Callable[[Path], argparse.Namespace],
    expected_fragment: str,
) -> None:
    args = setup_args(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert expected_fragment in capsys.readouterr().out


def test_app_push_archive_dispatches_prepared_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    monkeypatch.setattr(
        app_mod,
        "_resolve_app_args",
        lambda _ident, _args: (client, _APP_NAME, "Archive App"),
    )

    args = argparse.Namespace(
        archive=str(zip_path),
        to="my-app-display-name",
        project_id="test-proj",
        location="us",
        overwrite=True,
        create_version=False,
        deployment=None,
    )
    returned = app_mod.app_push(args)

    assert returned == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.calls == [
        (
            "import_app",
            {"app_name": _APP_NAME, "conflict_strategy": "OVERWRITE"},
        )
    ]


def test_push_archive_create_version_updates_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, desc_path, raw_bytes = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=True,
        version_name="release-1",
        version_description="automated archive push",
        deployment=None,
    )
    archive_push.push_archive(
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
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", _RecordingDeployments)

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=True,
        create_version=True,
        version_name="release-2",
        version_description=None,
        deployment=f"{_APP_NAME}/deployments/prod-web",
    )
    archive_push.push_archive(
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
    monkeypatch.setattr(archive_push, "Deployments", _RecordingDeployments)

    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=False,
        deployment="prod-web",
    )
    with pytest.raises(SystemExit) as exc_info:
        archive_push.push_archive(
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
    clear_build_modules(monkeypatch)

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
        "deterministic packaged uploads, use 'cxas package' + "
        "'cxas push --archive <zip>'."
    ) in out
    with zipfile.ZipFile(io.BytesIO(client.uploaded_zips[0])) as zf:
        pushed_app = yaml.safe_load(zf.read("agent/app.yaml").decode("utf-8"))
    # Legacy YAML 1.1 path is unchanged: NO is still coerced to False.
    assert (type(pushed_app["country"]), pushed_app["country"]) == (bool, False)
    assert loaded_build_modules() == []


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
