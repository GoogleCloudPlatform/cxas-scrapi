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
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
import yaml
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import DefaultCredentialsError, RefreshError

from cxas_scrapi.cli import app as app_mod
from cxas_scrapi.cli import archive_push, hot_patch_cli
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MARKER_FILE,
    ArtifactDescriptor,
    MemberSpec,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.cli.cli_helpers import (
    RecordingAppsClient,
    clear_build_modules,
    loaded_build_modules,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_APP_NAME = "projects/test-proj/locations/us/apps/app-123"
_OTHER_APP_NAME = "projects/test-proj/locations/us/apps/app-other"
_BUILD_HINT = (
    f"Note: detected 'cxas build' output ({BUILD_MARKER_FILE}); for "
    "deterministic packaged uploads, use 'cxas package' + "
    "'cxas push --archive <zip>'."
)


def _archive_ns(
    archive: str | Path | None = None,
    *,
    app_dir: str | None = None,
    to: str | None = "my-app-display-name",
    app_name: str | None = None,
    project_id: str = "test-proj",
    location: str = "us",
    overwrite: bool = False,
    create_version: bool = False,
    deployment: str | None = None,
    app_version: str | None = None,
    version_name: str | None = None,
    version_description: str | None = None,
    patch: bool = False,
    env_file: str | None = None,
) -> argparse.Namespace:
    archive_str = str(archive) if archive is not None else None
    return argparse.Namespace(
        archive=archive_str,
        app_dir=app_dir,
        to=to,
        app_name=app_name,
        project_id=project_id,
        location=location,
        overwrite=overwrite,
        create_version=create_version,
        deployment=deployment,
        app_version=app_version,
        version_name=version_name,
        version_description=version_description,
        patch=patch,
        env_file=env_file,
    )


def _make_archive_pair(
    tmp_path: Path,
    *,
    zip_bytes: bytes | None = None,
    app_version: str | None = None,
    deployment: str | None = None,
    write_descriptor: bool = True,
    override_sha: str | None = None,
    include_member: bool = True,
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
        member = (
            MemberSpec(
                profile_id="brand_a",
                channel="WEB",
                environment="prod",
            )
            if include_member
            else None
        )
        desc = ArtifactDescriptor(
            member=member,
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


def _make_built_app_dir(tmp_path: Path) -> Path:
    app_dir = tmp_path / "built_app"
    app_dir.mkdir()
    (app_dir / BUILD_MARKER_FILE).write_text("cxas-build\n", encoding="utf-8")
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
    return app_dir


class _FakeUpdatedDeployment(NamedTuple):
    name: str


class _RecordingDeployments:
    def __init__(self, *, app_name: str, creds: Any = None) -> None:
        self.app_name = app_name
        self.creds = creds


def _make_deployments_cls(
    *, error: Exception | None = None
) -> tuple[type[_RecordingDeployments], list[tuple[str, str, str, str]]]:
    calls: list[tuple[str, str, str, str]] = []

    class _BoundDeployments(_RecordingDeployments):
        def update_deployment(
            self, *, deployment_id: str, app_version: str
        ) -> _FakeUpdatedDeployment:
            full_name = f"{self.app_name}/deployments/{deployment_id}"
            calls.append((self.app_name, deployment_id, app_version, full_name))
            if error is not None:
                raise error
            return _FakeUpdatedDeployment(name=full_name)

    return _BoundDeployments, calls


def _forbid_api_call(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("No Apps client or API resolution should occur")


def _stub_resolve_app_args(
    monkeypatch: pytest.MonkeyPatch,
    client: RecordingAppsClient,
    *,
    resolved_app_name: str = _APP_NAME,
    display_name: str = "Archive App",
) -> list[str]:
    resolved_identifiers: list[str] = []

    def _fake_resolve(
        identifier: str, _args: argparse.Namespace
    ) -> tuple[RecordingAppsClient, str, str]:
        resolved_identifiers.append(identifier)
        return client, resolved_app_name, display_name

    monkeypatch.setattr(app_mod, "_resolve_app_args", _fake_resolve)
    return resolved_identifiers


def _expect_push_value_error(
    prepared: archive_push.PreparedArchivePush,
    client: RecordingAppsClient,
    *,
    match: str,
    target_app_name: str | None = _APP_NAME,
    display_name: str | None = None,
    args: argparse.Namespace | None = None,
) -> ValueError:
    with pytest.raises(ValueError, match=match) as exc_info:
        archive_push.push_archive(
            prepared,
            client,
            target_app_name=target_app_name,
            identifier=target_app_name,
            display_name=display_name,
            args=args,
        )
    return exc_info.value


def _scenario_sha_mismatch(tmp_path: Path) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(tmp_path, override_sha="0" * 64)
    return _archive_ns(zip_path)


def _scenario_missing_descriptor(tmp_path: Path) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(tmp_path, write_descriptor=False)
    return _archive_ns(zip_path)


def _scenario_corrupted_descriptor(tmp_path: Path) -> argparse.Namespace:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    desc_path.write_text("{corrupted-json", encoding="utf-8")
    return _archive_ns(zip_path)


def _scenario_draft_version_pin(tmp_path: Path) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version="versions/-")
    return _archive_ns(zip_path, deployment="prod-web")


def _scenario_bad_deployment(
    tmp_path: Path, deployment: str
) -> argparse.Namespace:
    zip_path, _, _ = _make_archive_pair(
        tmp_path, app_version=f"{_APP_NAME}/versions/v1"
    )
    return _archive_ns(zip_path, deployment=deployment)


def _scenario_deployment_without_archive(
    tmp_path: Path, deployment: str
) -> argparse.Namespace:
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    return _archive_ns(None, app_dir=str(app_dir), deployment=deployment)


_INVALID_ARCHIVE_CASES = [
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
        "Expecting",
        id="corrupted_descriptor",
    ),
    pytest.param(
        lambda p: _archive_ns(p / "does_not_exist.zip"),
        "Archive file not found",
        id="missing_archive",
    ),
]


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

    args = _archive_ns(zip_path, overwrite=True)
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    returned = archive_push.push_archive(
        prepared,
        client,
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
    _INVALID_ARCHIVE_CASES,
)
def test_prepare_archive_push_rejects_invalid_archive(
    tmp_path: Path,
    setup_args: Callable[[Path], argparse.Namespace],
    expected_fragment: str,
) -> None:
    args = setup_args(tmp_path)

    with pytest.raises(
        archive_push.ARCHIVE_PUSH_ERRORS, match=expected_fragment
    ):
        archive_push.prepare_archive_push(args.archive, args)


@pytest.mark.parametrize(
    ("setup_args", "expected_fragment"),
    [
        *_INVALID_ARCHIVE_CASES,
        pytest.param(
            _scenario_draft_version_pin,
            "versions/-",
            id="deployment_draft_version",
        ),
        pytest.param(
            lambda p: _scenario_bad_deployment(p, ""),
            "non-empty",
            id="deployment_empty",
        ),
        pytest.param(
            lambda p: _scenario_bad_deployment(p, "   "),
            "non-empty",
            id="deployment_whitespace",
        ),
        pytest.param(
            lambda p: _scenario_bad_deployment(p, f"{_APP_NAME}/deployments/"),
            "Invalid --deployment",
            id="deployment_trailing_slash",
        ),
        pytest.param(
            lambda p: _scenario_bad_deployment(p, "/"),
            "Invalid --deployment",
            id="deployment_bare_slash",
        ),
        pytest.param(
            lambda p: _scenario_deployment_without_archive(p, "prod-web"),
            "--deployment requires --archive",
            id="deployment_without_archive",
        ),
        pytest.param(
            lambda p: _scenario_deployment_without_archive(p, ""),
            "--deployment requires --archive",
            id="deployment_empty_without_archive",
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

    args = _archive_ns(zip_path, overwrite=True)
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

    args = _archive_ns(
        zip_path,
        create_version=True,
        version_name="release-1",
        version_description="automated archive push",
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    archive_push.push_archive(
        prepared,
        client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )

    assert client.uploaded_zips == [raw_bytes]
    assert args.created_version_name == f"{_APP_NAME}/versions/v1"
    updated = ArtifactDescriptor.load_json(desc_path)
    assert updated.app_version == f"{_APP_NAME}/versions/v1"
    assert updated.deployment is None


def test_push_archive_deployment_with_create_version_pins_and_persists_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    save_calls: list[Path] = []
    orig_save = ArtifactDescriptor.save_json

    def _counting_save(self: ArtifactDescriptor, path: Path) -> None:
        save_calls.append(path)
        orig_save(self, path)

    monkeypatch.setattr(ArtifactDescriptor, "save_json", _counting_save)

    args = _archive_ns(
        zip_path,
        overwrite=True,
        create_version=True,
        version_name="release-2",
        version_description=None,
        deployment=f"{_APP_NAME}/deployments/prod-web",
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    archive_push.push_archive(
        prepared,
        client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )

    expected_ver = f"{_APP_NAME}/versions/v1"
    expected_dep = f"{_APP_NAME}/deployments/prod-web"
    assert dep_calls == [(_APP_NAME, "prod-web", expected_ver, expected_dep)]
    assert save_calls == [desc_path]
    updated = ArtifactDescriptor.load_json(desc_path)
    assert updated.app_version == expected_ver
    assert updated.deployment == expected_dep


@pytest.mark.parametrize(
    ("bad_version", "expected_fragment"),
    [
        (None, "concrete app_version"),
        ("", "concrete app_version"),
        ("-", "versions/-"),
        ("versions/-", "versions/-"),
        (f"{_APP_NAME}/versions/-", "versions/-"),
    ],
)
def test_push_archive_refuses_deployment_pin_without_concrete_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_version: str | None,
    expected_fragment: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=bad_version)
    dep_cls, dep_calls = _make_deployments_cls()
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(zip_path, deployment="prod-web")
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert dep_calls == []
    assert expected_fragment in capsys.readouterr().out


def test_push_archive_rejects_cross_app_descriptor_version_before_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, _ = _make_archive_pair(
        tmp_path, app_version=f"{_APP_NAME}/versions/v1"
    )
    client = RecordingAppsClient(imported_app_name=_OTHER_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(zip_path, deployment="prod-web", create_version=False)
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    exc = _expect_push_value_error(
        prepared,
        client,
        match="--create-version",
        target_app_name=_OTHER_APP_NAME,
        args=args,
    )

    assert "different app" in str(exc)
    assert client.calls == []
    assert dep_calls == []


def test_push_archive_rejects_cross_app_deployment_resource_before_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_OTHER_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(
        zip_path,
        deployment=f"{_APP_NAME}/deployments/prod-web",
        create_version=True,
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    _expect_push_value_error(
        prepared,
        client,
        match="different app",
        target_app_name=_OTHER_APP_NAME,
        args=args,
    )

    assert client.calls == []
    assert dep_calls == []


@pytest.mark.parametrize(
    "bad_deployment",
    ["", "   ", f"{_APP_NAME}/deployments/", "/"],
)
def test_push_archive_rejects_blank_or_malformed_deployment_before_import(
    tmp_path: Path, bad_deployment: str
) -> None:
    zip_path, desc_path, zip_bytes = _make_archive_pair(
        tmp_path, app_version=f"{_APP_NAME}/versions/v1"
    )
    prepared = archive_push.PreparedArchivePush(
        app_content=zip_bytes,
        desc_path=desc_path,
        descriptor=ArtifactDescriptor.load_json(desc_path),
        deployment=bad_deployment,
        create_version=True,
    )
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    _expect_push_value_error(
        prepared,
        client,
        match="--deployment",
        args=_archive_ns(zip_path, deployment=bad_deployment),
    )

    assert client.calls == []


@pytest.mark.parametrize(
    ("deployment", "create_version", "app_version", "expected_fragment"),
    [
        pytest.param(
            "prod-web",
            False,
            f"{_APP_NAME}/versions/v1",
            "--create-version",
            id="new_app_without_create_version",
        ),
        pytest.param(
            f"{_APP_NAME}/deployments/prod-web",
            True,
            None,
            "importing a new app",
            id="new_app_with_full_deployment_resource",
        ),
    ],
)
def test_push_archive_new_app_rejects_incompatible_deployment_before_import(
    tmp_path: Path,
    deployment: str,
    create_version: bool,
    app_version: str | None,
    expected_fragment: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=app_version)
    args = _archive_ns(
        zip_path,
        to=None,
        deployment=deployment,
        create_version=create_version,
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)

    _expect_push_value_error(
        prepared,
        client,
        match=expected_fragment,
        target_app_name=None,
        display_name="New App",
        args=args,
    )

    assert client.calls == []


def test_app_push_archive_handles_google_api_error_on_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(
        imported_app_name=_APP_NAME,
        import_error=GoogleAPIError("backend unavailable"),
    )
    monkeypatch.setattr(
        app_mod,
        "_resolve_app_args",
        lambda _ident, _args: (client, _APP_NAME, "Archive App"),
    )

    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(_archive_ns(zip_path))

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Failed to push app:" in out
    assert "backend unavailable" in out


def test_app_push_archive_persists_version_when_deployment_pin_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls(
        error=GoogleAPIError("deployment not found")
    )
    monkeypatch.setattr(
        app_mod,
        "_resolve_app_args",
        lambda _ident, _args: (client, _APP_NAME, "Archive App"),
    )
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(
        zip_path,
        create_version=True,
        version_name="release-3",
        deployment="prod-web",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Failed to push app:" in out
    assert f"Uploaded archive to {_APP_NAME}" in out
    assert "deployment not found" in out
    assert len(dep_calls) == 1
    persisted = ArtifactDescriptor.load_json(desc_path)
    assert persisted.app_version == f"{_APP_NAME}/versions/v1"
    assert persisted.deployment is None


def test_ordinary_push_on_build_output_prints_hint_and_keeps_legacy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clear_build_modules(monkeypatch)
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")

    app_dir = _make_built_app_dir(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    returned = app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="Built App",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    assert returned == _APP_NAME
    assert _BUILD_HINT in capsys.readouterr().out
    with zipfile.ZipFile(io.BytesIO(client.uploaded_zips[0])) as zf:
        pushed_app = yaml.safe_load(zf.read("agent/app.yaml").decode("utf-8"))
    # Legacy YAML 1.1 path is unchanged: NO is still coerced to False.
    assert (type(pushed_app["country"]), pushed_app["country"]) == (bool, False)
    assert loaded_build_modules() == []


def test_ordinary_push_on_build_output_silent_when_flag_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clear_build_modules(monkeypatch)
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)

    app_dir = _make_built_app_dir(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    returned = app_mod._app_push(
        app_dir=str(app_dir),
        apps_client=client,
        display_name="Built App",
        args=argparse.Namespace(overwrite=False, create_version=False),
    )

    assert returned == _APP_NAME
    out = capsys.readouterr().out
    assert BUILD_MARKER_FILE not in out
    assert "cxas push --archive" not in out


def test_push_cli_archive_and_deployment_flags_are_feature_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    parser_off = cli_main.get_parser()
    for gated_args in (
        ["push", "--archive", "a.zip"],
        ["push", "--deployment", "dep-1"],
        ["push", "--app-version", f"{_APP_NAME}/versions/v1"],
    ):
        with pytest.raises(SystemExit):
            parser_off.parse_args(gated_args)

    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    parser_on = cli_main.get_parser()
    parsed = parser_on.parse_args(
        [
            "push",
            "--archive",
            "a.zip",
            "--deployment",
            "dep-1",
            "--app-version",
            f"{_APP_NAME}/versions/v1",
        ]
    )
    assert parsed.archive == "a.zip"
    assert parsed.deployment == "dep-1"
    assert parsed.app_version == f"{_APP_NAME}/versions/v1"


@pytest.mark.parametrize("deployment", ["prod-web", ""])
def test_ordinary_push_rejects_deployment_flag_without_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    deployment: str,
) -> None:
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain App"}), encoding="utf-8"
    )
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(None, app_dir=str(app_dir), deployment=deployment)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert "--deployment requires --archive" in capsys.readouterr().out


def test_app_push_archive_resolves_bare_app_name_before_deployment_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    resolved_identifiers = _stub_resolve_app_args(monkeypatch, client)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(
        zip_path,
        to=None,
        app_name="my-app-display-name",
        create_version=True,
        deployment=f"{_APP_NAME}/deployments/prod-web",
    )
    returned = app_mod.app_push(args)

    assert returned == _APP_NAME
    assert resolved_identifiers == ["my-app-display-name"]
    assert client.calls[0] == (
        "import_app",
        {"app_name": _APP_NAME, "conflict_strategy": None},
    )
    assert dep_calls == [
        (
            _APP_NAME,
            "prod-web",
            f"{_APP_NAME}/versions/v1",
            f"{_APP_NAME}/deployments/prod-web",
        )
    ]


@pytest.mark.parametrize(
    ("to_target", "app_name_target"),
    [
        pytest.param(
            _APP_NAME,
            "Disp",
            id="full_to_and_raw_display_app_name",
        ),
        pytest.param(
            "source-app-display-name",
            _OTHER_APP_NAME,
            id="display_to_and_full_app_name",
        ),
    ],
)
def test_app_push_archive_rejects_combining_to_and_app_name_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    to_target: str,
    app_name_target: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(
        zip_path,
        to=to_target,
        app_name=app_name_target,
        overwrite=True,
        create_version=True,
        deployment="prod-web",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert (
        "--to and --app-name cannot be combined with --archive"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("to", "app_name", "expected_resolved", "expected_target"),
    [
        pytest.param(
            "source-app-display-name",
            _OTHER_APP_NAME,
            "source-app-display-name",
            _OTHER_APP_NAME,
            id="app_name_overrides_to",
        ),
        pytest.param(
            None,
            "bare-app-name",
            "bare-app-name",
            "bare-app-name",
            id="bare_app_name_preserved",
        ),
    ],
)
def test_ordinary_push_preserves_app_name_precedence_when_flag_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    to: str | None,
    app_name: str,
    expected_resolved: str,
    expected_target: str,
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain App"}), encoding="utf-8"
    )
    client = RecordingAppsClient(imported_app_name=expected_target)
    resolved_identifiers = _stub_resolve_app_args(
        monkeypatch, client, resolved_app_name=_APP_NAME
    )

    args = _archive_ns(
        None,
        app_dir=str(app_dir),
        to=to,
        app_name=app_name,
        overwrite=True,
    )
    returned = app_mod.app_push(args)

    assert returned == expected_target
    assert resolved_identifiers == [expected_resolved]
    assert client.calls == [
        (
            "import_app",
            {"app_name": expected_target, "conflict_strategy": "OVERWRITE"},
        )
    ]


@pytest.mark.parametrize(
    ("pin_error", "save_error_msg", "expected_cause_type", "expected_parts"),
    [
        pytest.param(
            GoogleAPIError("deployment not found"),
            "disk full",
            GoogleAPIError,
            ("deployment not found", "disk full"),
            id="save_failure_preserves_prior_pin_error",
        ),
        pytest.param(
            None,
            "read-only filesystem",
            OSError,
            ("failed to update", "read-only filesystem"),
            id="save_failure_without_prior_error",
        ),
    ],
)
def test_push_archive_descriptor_save_failure_preserves_error_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pin_error: Exception | None,
    save_error_msg: str,
    expected_cause_type: type[Exception],
    expected_parts: tuple[str, ...],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, _ = _make_deployments_cls(error=pin_error)

    def _fail_save(self: ArtifactDescriptor, path: Path) -> None:
        raise OSError(save_error_msg)

    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)
    monkeypatch.setattr(ArtifactDescriptor, "save_json", _fail_save)

    args = _archive_ns(
        zip_path,
        create_version=True,
        deployment="prod-web" if pin_error is not None else None,
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    exc = _expect_push_value_error(
        prepared,
        client,
        match=f"Uploaded archive to {_APP_NAME}",
        args=args,
    )

    message = str(exc)
    for fragment in expected_parts:
        assert fragment in message
    assert isinstance(exc.__cause__, expected_cause_type)


@pytest.mark.parametrize("deployment", [None, "prod-web"])
def test_app_push_rejects_empty_archive_without_falling_back_to_dir_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    deployment: str | None,
) -> None:
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain App"}), encoding="utf-8"
    )
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(
        "",
        app_dir=str(app_dir),
        to=_APP_NAME,
        deployment=deployment,
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    combined = capsys.readouterr().out
    assert "Pushing app from" not in combined
    assert "--deployment requires --archive" not in combined


@pytest.mark.parametrize(
    ("to", "app_name", "deployment", "create_version", "app_version"),
    [
        (None, None, f"{_APP_NAME}/deployments/prod-web", True, None),
        (None, None, "prod-web", False, f"{_APP_NAME}/versions/v1"),
        (
            _OTHER_APP_NAME,
            None,
            f"{_APP_NAME}/deployments/prod-web",
            True,
            None,
        ),
        (_OTHER_APP_NAME, None, "prod-web", False, f"{_APP_NAME}/versions/v1"),
        (
            None,
            _OTHER_APP_NAME,
            f"{_APP_NAME}/deployments/prod-web",
            True,
            None,
        ),
    ],
    ids=[
        "new_app_full_deployment",
        "new_app_without_create_version",
        "cross_app_deployment_with_full_to",
        "cross_app_descriptor_version_with_full_to",
        "cross_app_deployment_with_full_app_name",
    ],
)
def test_app_push_archive_rejects_incompatible_deployment_before_apps_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    to: str | None,
    app_name: str | None,
    deployment: str,
    create_version: bool,
    app_version: str | None,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=app_version)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(
        zip_path,
        to=to,
        app_name=app_name,
        deployment=deployment,
        create_version=create_version,
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1


def _prepare_and_push_archive(
    zip_path: Path,
    client: RecordingAppsClient,
    args: argparse.Namespace,
    *,
    target_app_name: str = _APP_NAME,
) -> str | None:
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    return archive_push.push_archive(
        prepared,
        client,
        target_app_name=target_app_name,
        identifier=target_app_name,
        args=args,
    )


def test_push_archive_rejects_double_deployments_segment_before_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        create_version=True,
        deployment=f"{_APP_NAME}/deployments/prod/deployments/canary",
    )

    with pytest.raises(ValueError, match="deployment"):
        _prepare_and_push_archive(zip_path, client, args)

    assert client.calls == []
    assert dep_calls == []


@pytest.mark.parametrize(
    "malformed_version",
    [
        pytest.param(f"{_APP_NAME}/versions/", id="trailing_empty_version_id"),
        pytest.param(f"{_APP_NAME}/versions/   ", id="whitespace_version_id"),
        pytest.param(f"{_APP_NAME}/versions/-/", id="draft_trailing_slash"),
        pytest.param(
            f"{_APP_NAME}/versions/v1/extra", id="extra_nested_segment"
        ),
    ],
)
def test_push_archive_rejects_malformed_descriptor_app_version_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    malformed_version: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=malformed_version)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        create_version=False,
        deployment="prod-web",
    )

    with pytest.raises(ValueError, match=r"(?i)version"):
        _prepare_and_push_archive(zip_path, client, args)

    assert client.calls == []
    assert dep_calls == []


@pytest.mark.parametrize(
    ("patch_flag", "use_archive", "deployment", "use_env_file"),
    [
        pytest.param(True, True, None, False, id="patch_with_archive"),
        pytest.param(
            True, False, "prod-web", False, id="patch_with_deployment"
        ),
        pytest.param(False, True, None, True, id="archive_with_env_file"),
    ],
)
def test_app_push_rejects_conflicting_patch_env_file_and_archive_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_flag: bool,
    use_archive: bool,
    deployment: str | None,
    use_env_file: bool,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    env_path = tmp_path / "prod.json"
    env_path.write_text('{"app": {}}\n', encoding="utf-8")

    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)
    monkeypatch.setattr(hot_patch_cli, "run_hot_patch_cli", _forbid_api_call)

    args = _archive_ns(
        zip_path if use_archive else None,
        to=_APP_NAME,
        deployment=deployment,
        patch=patch_flag,
        env_file=str(env_path) if use_env_file else None,
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1


def test_push_archive_raises_when_import_omits_app_name_for_post_upload_steps(
    tmp_path: Path,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name="")
    args = _archive_ns(
        zip_path,
        to=None,
        create_version=True,
        deployment="prod-web",
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)

    with pytest.raises(ValueError, match="did not return an app resource name"):
        archive_push.push_archive(
            prepared,
            client,
            target_app_name=None,
            identifier=None,
            display_name="New App",
            args=args,
        )


def test_push_archive_create_version_clears_stale_deployment_in_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(
        tmp_path,
        app_version=f"{_APP_NAME}/versions/v1",
        deployment=f"{_APP_NAME}/deployments/prod-web",
    )
    client = RecordingAppsClient(imported_app_name=_OTHER_APP_NAME)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    args = _archive_ns(
        zip_path,
        to=_OTHER_APP_NAME,
        create_version=True,
        deployment=None,
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)

    archive_push.push_archive(
        prepared,
        client,
        target_app_name=_OTHER_APP_NAME,
        identifier=_OTHER_APP_NAME,
        args=args,
    )

    persisted = ArtifactDescriptor.load_json(desc_path)
    assert persisted.app_version == f"{_OTHER_APP_NAME}/versions/v1"
    assert persisted.deployment is None


def _make_zip_bytes(entries: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _AppVersionCase(NamedTuple):
    case_id: str
    expected: str
    app_version: str = f"{_APP_NAME}/versions/v1"
    use_archive: bool = True
    to: str | None = _APP_NAME
    deployment: str | None = "prod-web"
    create_version: bool = False
    patch: bool = False


_INVALID_APP_VERSION_CASES = [
    _AppVersionCase(
        "app_version_and_deployment_without_archive",
        "--deployment requires --archive",
        use_archive=False,
    ),
    _AppVersionCase(
        "app_version_without_archive",
        "--app-version requires --archive",
        use_archive=False,
        deployment=None,
    ),
    _AppVersionCase(
        "app_version_without_deployment",
        "--app-version requires --deployment",
        deployment=None,
    ),
    _AppVersionCase(
        "app_version_with_create_version",
        "--app-version cannot be combined with --create-version",
        create_version=True,
    ),
    _AppVersionCase(
        "app_version_with_patch", "--patch cannot be combined", patch=True
    ),
    _AppVersionCase(
        "app_version_blank", "--app-version must be a non-empty", app_version=""
    ),
    _AppVersionCase(
        "app_version_whitespace",
        "--app-version must be a non-empty",
        app_version="   ",
    ),
    _AppVersionCase(
        "app_version_on_new_app_deployment",
        "Cannot pin --deployment to an existing --app-version when importing a new app",
        to=None,
    ),
    _AppVersionCase(
        "app_version_draft_literal", "versions/-", app_version="versions/-"
    ),
    _AppVersionCase(
        "app_version_draft_resource",
        "versions/-",
        app_version=f"{_APP_NAME}/versions/-",
    ),
    _AppVersionCase(
        "app_version_bare_id_rejected_before_api",
        "must be a full '<app>/versions/<version_id>' resource name",
        to="my-app-display-name",
        app_version="v9",
    ),
    _AppVersionCase(
        "app_version_cross_app_mismatch_before_api",
        "belongs to a different app",
        to=_OTHER_APP_NAME,
    ),
    _AppVersionCase(
        "app_version_non_ces_prefix_before_api",
        "Invalid app_version",
        to="my-app-display-name",
        app_version="foo/versions/v1",
    ),
    _AppVersionCase(
        "app_version_missing_apps_segment_before_api",
        "Invalid app_version",
        to="my-app-display-name",
        app_version="projects/test-proj/locations/us/versions/v1",
    ),
    _AppVersionCase(
        "app_version_internal_whitespace_before_api",
        "Invalid app_version",
        to="my-app-display-name",
        app_version=f"{_APP_NAME}/versions/v 1",
    ),
]


@pytest.mark.parametrize(
    "case", _INVALID_APP_VERSION_CASES, ids=lambda c: c.case_id
)
def test_app_push_rejects_invalid_or_conflicting_app_version_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: _AppVersionCase,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)
    monkeypatch.setattr(hot_patch_cli, "run_hot_patch_cli", _forbid_api_call)

    args = _archive_ns(
        zip_path if case.use_archive else None,
        to=case.to,
        deployment=case.deployment,
        create_version=case.create_version,
        patch=case.patch,
        app_version=case.app_version,
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert case.expected in capsys.readouterr().out


@pytest.mark.parametrize(
    "descriptor_version",
    [
        pytest.param(None, id="descriptor_without_version"),
        pytest.param(
            f"{_OTHER_APP_NAME}/versions/v99",
            id="descriptor_with_stale_other_app_version",
        ),
    ],
)
def test_app_push_archive_explicit_app_version_pins_and_persists_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    descriptor_version: str | None,
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(
        tmp_path,
        app_version=descriptor_version,
        deployment=(
            f"{_OTHER_APP_NAME}/deployments/old-dep"
            if descriptor_version
            else None
        ),
    )
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, dep_calls = _make_deployments_cls()
    _stub_resolve_app_args(monkeypatch, client, resolved_app_name=_APP_NAME)
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    explicit_version = f"{_APP_NAME}/versions/v42"
    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        deployment="prod-web",
        app_version=f"  {explicit_version}  ",
    )
    returned = app_mod.app_push(args)

    expected_dep = f"{_APP_NAME}/deployments/prod-web"
    assert returned == _APP_NAME
    assert dep_calls == [
        (_APP_NAME, "prod-web", explicit_version, expected_dep)
    ]
    persisted = ArtifactDescriptor.load_json(desc_path)
    assert persisted.app_version == explicit_version
    assert persisted.deployment == expected_dep


def test_bare_descriptor_app_version_reports_full_resource_error_not_cross_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version="v9")
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(zip_path, to=_APP_NAME, deployment="prod-web")
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "must be a full '<app>/versions/<version_id>' resource name" in out
    assert "belongs to a different app" not in out

    with pytest.raises(
        ValueError,
        match="must be a full '<app>/versions/<version_id>' resource name",
    ) as direct_exc:
        archive_push.validate_deployment_target(
            "prod-web",
            _APP_NAME,
            descriptor_app_version="v9",
            create_version=False,
        )
    assert "belongs to a different app" not in str(direct_exc.value)


@pytest.mark.parametrize(
    ("raw_payload", "expected_fragment"),
    [
        pytest.param(
            b"definitely not a zip file",
            "is not a valid ZIP file",
            id="non_zip_bytes_with_valid_sha",
        ),
        pytest.param(
            _make_zip_bytes({"agent/README.txt": "no app config here\n"}),
            "does not contain an app config",
            id="zip_missing_app_config",
        ),
        pytest.param(
            _make_zip_bytes({"./.app.json": '{"displayName": "Hidden"}\n'}),
            "does not contain an app config",
            id="zip_dotfile_app_config_rejected",
        ),
        pytest.param(
            _make_zip_bytes({"agent/app.json/": ""}),
            "does not contain an app config",
            id="zip_directory_named_app_json_rejected",
        ),
        pytest.param(
            _make_zip_bytes({"agent\\app.yaml\\": ""}),
            "does not contain an app config",
            id="zip_backslash_directory_named_app_yaml_rejected",
        ),
        pytest.param(
            _make_zip_bytes({"app.yaml\\": ""}),
            "does not contain an app config",
            id="zip_backslash_root_directory_named_app_yaml_rejected",
        ),
        pytest.param(
            _make_zip_bytes(
                {
                    "README.txt": "outside\n",
                    "nested/app.yaml": "displayName: X\n",
                }
            ),
            "does not contain an app config",
            id="zip_stray_nested_app_config_rejected",
        ),
        pytest.param(
            _make_zip_bytes({"../app.yaml": "displayName: Escape\n"}),
            "does not contain an app config",
            id="zip_parent_traversal_app_config_rejected",
        ),
    ],
)
def test_app_push_archive_rejects_invalid_or_configless_zip_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_payload: bytes,
    expected_fragment: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, zip_bytes=raw_payload)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(_archive_ns(zip_path, to=_APP_NAME))

    assert exc_info.value.code == 1
    assert expected_fragment in capsys.readouterr().out


@pytest.mark.parametrize(
    "config_entry",
    ["app.json", "./app.yaml", "./agent/app.yml"],
)
def test_load_verified_archive_accepts_root_and_normalized_app_configs(
    tmp_path: Path,
    config_entry: str,
) -> None:
    payload = _make_zip_bytes({config_entry: "displayName: Valid\n"})
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path, zip_bytes=payload)

    loaded_bytes, _, _ = archive_push.load_verified_archive(str(zip_path))
    assert loaded_bytes == raw_bytes


def test_push_archive_prints_descriptor_member_before_upload(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, include_member=True)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    args = _archive_ns(zip_path, to=_APP_NAME)
    prepared = archive_push.prepare_archive_push(str(zip_path), args)

    archive_push.push_archive(
        prepared,
        client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )

    out = capsys.readouterr().out
    expected_member_line = (
        f"Archive member: profile=brand_a, channel=WEB, env=prod "
        f"(target: {_APP_NAME})"
    )
    assert expected_member_line in out
    assert out.index(expected_member_line) < out.index("Uploading to CES...")

    no_member_dir = tmp_path / "no_member"
    no_member_dir.mkdir()
    plain_zip, _, _ = _make_archive_pair(no_member_dir, include_member=False)
    plain_prepared = archive_push.prepare_archive_push(
        str(plain_zip), _archive_ns(plain_zip, to=_APP_NAME)
    )
    archive_push.push_archive(
        plain_prepared,
        client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=_archive_ns(plain_zip, to=_APP_NAME),
    )
    assert "Archive member:" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("to_target", "app_name_target"),
    [
        pytest.param("", None, id="empty_to"),
        pytest.param("   ", None, id="whitespace_to"),
        pytest.param(None, "", id="empty_app_name"),
        pytest.param(None, "   ", id="whitespace_app_name"),
    ],
)
def test_app_push_archive_rejects_blank_to_or_app_name_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    to_target: str | None,
    app_name_target: str | None,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(zip_path, to=to_target, app_name=app_name_target)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert "non-empty" in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad_deployment",
    [
        pytest.param("foo/deployments/prod-web", id="non_ces_prefix"),
        pytest.param("prod web", id="bare_id_with_whitespace"),
        pytest.param(
            f"{_APP_NAME}/deployments/prod web", id="resource_with_whitespace"
        ),
    ],
)
def test_app_push_archive_rejects_malformed_deployment_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_deployment: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)

    args = _archive_ns(
        zip_path,
        to="my-app-display-name",
        create_version=True,
        deployment=bad_deployment,
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    assert "Invalid --deployment" in capsys.readouterr().out


def test_app_push_archive_handles_google_auth_error_on_client_init(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)

    def _fail_auth(*_args: Any, **_kwargs: Any) -> Any:
        raise DefaultCredentialsError("ADC credentials missing")

    monkeypatch.setattr(app_mod, "Apps", _fail_auth)

    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(_archive_ns(zip_path, to=_APP_NAME))

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Failed to push app:" in out
    assert "ADC credentials missing" in out


def test_app_push_archive_persists_version_when_pin_hits_auth_refresh_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_cls, _ = _make_deployments_cls(
        error=RefreshError("token expired during deployment pin")
    )
    _stub_resolve_app_args(monkeypatch, client, resolved_app_name=_APP_NAME)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    monkeypatch.setattr(archive_push, "Deployments", dep_cls)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        create_version=True,
        deployment="prod-web",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert f"Uploaded archive to {_APP_NAME}" in out
    assert "token expired during deployment pin" in out
    persisted = ArtifactDescriptor.load_json(desc_path)
    assert persisted.app_version == f"{_APP_NAME}/versions/v1"
    assert persisted.deployment is None


@pytest.mark.parametrize("wrapper_dir", ["custom_bundle", "a/b"])
def test_package_and_push_archive_accepts_custom_wrapper_dir(
    tmp_path: Path, wrapper_dir: str
) -> None:
    app_dir = tmp_path / "src_app"
    (app_dir / "agents/root").mkdir(parents=True)
    (app_dir / "app.yaml").write_text(
        "displayName: Wrapped\n", encoding="utf-8"
    )
    (app_dir / "agents/root/root.json").write_text("{}", encoding="utf-8")
    zip_path = package_app_archive(
        app_dir, tmp_path / "wrapped.zip", wrapper_dir=wrapper_dir
    )
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    args = _archive_ns(zip_path, to=_APP_NAME)
    assert _prepare_and_push_archive(zip_path, client, args) == _APP_NAME
    assert client.uploaded_zips == [zip_path.read_bytes()]


def test_slow_push_skips_clobbering_replaced_descriptor_on_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.yaml").write_text("displayName: R1\n", encoding="utf-8")
    zip_path = package_app_archive(app_dir, tmp_path / "release.zip")
    desc_path = zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    r1_sha = ArtifactDescriptor.load_json(desc_path).zip_sha256
    r2_shas: list[str] = []

    class _SlowClient(RecordingAppsClient):
        def import_app(self, **kwargs: Any) -> Any:
            (app_dir / "app.yaml").write_text(
                "displayName: R2\n", encoding="utf-8"
            )
            package_app_archive(app_dir, zip_path)
            r2_shas.append(ArtifactDescriptor.load_json(desc_path).zip_sha256)
            return super().import_app(**kwargs)

    args = _archive_ns(zip_path, to=_APP_NAME, create_version=True)
    client1 = _SlowClient(imported_app_name=_APP_NAME)
    monkeypatch.setattr(archive_push, "Versions", client1.make_versions_cls())
    _prepare_and_push_archive(zip_path, client1, args)

    assert r2_shas[0] != r1_sha
    assert "Warning: skipping update" in capsys.readouterr().out
    after_r1 = ArtifactDescriptor.load_json(desc_path)
    assert after_r1.zip_sha256 == r2_shas[0]
    assert after_r1.app_version is None

    client2 = RecordingAppsClient(imported_app_name=_APP_NAME)
    monkeypatch.setattr(archive_push, "Versions", client2.make_versions_cls())
    assert _prepare_and_push_archive(zip_path, client2, args) == _APP_NAME
    assert (
        ArtifactDescriptor.load_json(desc_path).app_version
        == f"{_APP_NAME}/versions/v1"
    )
