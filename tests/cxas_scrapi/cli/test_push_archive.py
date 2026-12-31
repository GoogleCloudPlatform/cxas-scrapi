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
import concurrent.futures
import contextlib
import datetime
import errno
import hashlib
import io
import json
import logging
import os
import re
import stat
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import pytest
import yaml
from google.api_core.exceptions import (
    FailedPrecondition,
    GoogleAPIError,
    NotFound,
)
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.cloud.ces_v1beta import types as ces_types

from cxas_scrapi.build import builder
from cxas_scrapi.cli import app as app_mod
from cxas_scrapi.cli import (
    archive_push,
    archive_verify,
    distribution_sync_cli,
    hot_patch_cli,
)
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.cli.push_common import preserved_cxas_metadata
from cxas_scrapi.collab.drift import DriftEntry, DriftReport
from cxas_scrapi.collab.metadata import AppMetadataStore
from cxas_scrapi.collab.workspace import workspace_info_from_app
from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core import packaging as packaging_mod
from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BUILD_MARKER_FILE,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
    artifact_descriptor_path,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.envs import ENV_ALLOW_PROTECTED_VAR, ENV_NAME_VAR
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.build.dist_fixtures import make_distribution_workspace
from tests.cxas_scrapi.build_fixtures import make_build_workspace
from tests.cxas_scrapi.cli.cli_helpers import (
    RecordingAppsClient,
    clear_build_modules,
    loaded_build_modules,
    write_dist_env,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_APP_NAME = "projects/test-proj/locations/us/apps/app-123"
_OTHER_APP_NAME = "projects/test-proj/locations/us/apps/app-other"
_V1 = f"{_APP_NAME}/versions/v1"
_DEP_FULL = f"{_APP_NAME}/deployments/prod-web"
_BUILD_HINT = (
    f"Note: detected 'cxas build' output ({BUILD_MARKER_FILE}); for "
    "deterministic packaged uploads, use 'cxas package' + "
    "'cxas push --archive <zip>'."
)


_DEFAULT_NS: dict[str, Any] = {
    "app_dir": None,
    "to": "my-app-display-name",
    "app_name": None,
    "project_id": "test-proj",
    "location": "us",
    "overwrite": False,
    "create_version": False,
    "deployment": None,
    "app_version": None,
    "version_name": None,
    "version_description": None,
    "patch": False,
    "env_file": None,
    "env": None,
    "allow_protected": False,
    "with_lock": False,
    "on_console_diff": "warn",
}


@pytest.fixture(autouse=True)
def _isolate_archive_push_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    monkeypatch.delenv(ENV_ALLOW_PROTECTED_VAR, raising=False)
    monkeypatch.setattr(archive_push, "record_last_push", lambda *_a, **_kw: {})
    monkeypatch.setattr(app_mod, "record_last_push", lambda *_a, **_kw: {})


def _archive_ns(
    archive: str | Path | None = None, **overrides: Any
) -> argparse.Namespace:
    data = {**_DEFAULT_NS, **overrides}
    data["archive"] = str(archive) if archive is not None else None
    return argparse.Namespace(**data)


def _make_zip_bytes(entries: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_archive_pair(
    tmp_path: Path,
    *,
    zip_bytes: bytes | None = None,
    app_version: str | None = None,
    write_descriptor: bool = True,
    override_sha: str | None = None,
    include_member: bool = True,
    channel: str | None = "WEB",
) -> tuple[Path, Path, bytes]:
    if zip_bytes is None:
        zip_bytes = _make_zip_bytes(
            {"agent/app.yaml": "displayName: Archive App\ncountry: NO\n"}
        )
    zip_path = tmp_path / "brand_web_prod.zip"
    zip_path.write_bytes(zip_bytes)
    desc_path = artifact_descriptor_path(zip_path)
    if write_descriptor:
        member = (
            MemberSpec(
                profile_id="brand_a",
                environment="prod",
                channel=channel,
            )
            if include_member
            else None
        )
        sha = override_sha or hashlib.sha256(zip_bytes).hexdigest()
        ArtifactDescriptor(
            member=member,
            zip_sha256=sha,
            app_version=app_version,
        ).save_json(desc_path)
    return zip_path, desc_path, zip_bytes


def _make_built_app_dir(tmp_path: Path) -> Path:
    app_dir = tmp_path / "built_app"
    app_dir.mkdir()
    (app_dir / BUILD_MARKER_FILE).write_text("cxas-build\n", encoding="utf-8")
    (app_dir / "app.yaml").write_text(
        "displayName: Built App\ncountry: NO\nvariableDeclarations:\n"
        "  - name: ENV\n    schema: {type: STRING, default: '$env_var'}\n",
        encoding="utf-8",
    )
    env = {
        "app": {
            "variableDeclarations": [
                {"name": "ENV", "schema": {"default": "prod"}}
            ]
        }
    }
    (app_dir / "environment.json").write_text(json.dumps(env), encoding="utf-8")
    return app_dir


def _make_plain_app(tmp_path: Path) -> Path:
    app_dir = tmp_path / "plain_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Plain App"}), encoding="utf-8"
    )
    return app_dir


def _stub_deployments(
    monkeypatch: pytest.MonkeyPatch, *, error: Exception | None = None
) -> list[tuple[str, str, str, str]]:
    calls: list[tuple[str, str, str, str]] = []

    class _BoundDeployments:
        def __init__(self, *, app_name: str, creds: Any = None) -> None:
            self.app_name, self.creds = app_name, creds

        def update_deployment(
            self, *, deployment_id: str, app_version: str
        ) -> Any:
            full = f"{self.app_name}/deployments/{deployment_id}"
            calls.append((self.app_name, deployment_id, app_version, full))
            if error is not None:
                raise error
            return SimpleNamespace(name=full)

    monkeypatch.setattr(archive_push, "Deployments", _BoundDeployments)
    return calls


def _stub_versions_client(
    monkeypatch: pytest.MonkeyPatch, app_name: str = _APP_NAME
) -> RecordingAppsClient:
    client = RecordingAppsClient(imported_app_name=app_name)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    return client


def _forbid_api_call(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("No Apps client or API resolution should occur")


def _assert_app_push_rejected_before_api(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: argparse.Namespace,
    expected_fragment: str = "",
    *,
    stream: Literal["out", "err"] = "out",
) -> str:
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)
    monkeypatch.setattr(hot_patch_cli, "run_hot_patch_cli", _forbid_api_call)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    output = captured.out if stream == "out" else captured.err
    if stream == "err":
        assert captured.out == ""
    if expected_fragment:
        assert expected_fragment in output
    return output


def _stub_resolve_app_args(
    monkeypatch: pytest.MonkeyPatch, client: RecordingAppsClient
) -> list[str]:
    seen: list[str] = []

    def _fake(ident: str, _args: argparse.Namespace) -> tuple[Any, str, str]:
        seen.append(ident)
        return client, _APP_NAME, "Archive App"

    monkeypatch.setattr(app_mod, "_resolve_app_args", _fake)
    return seen


def _prepare_and_push_archive(
    zip_path: Path,
    client: RecordingAppsClient,
    args: argparse.Namespace,
    *,
    target_app_name: str | None = _APP_NAME,
    display_name: str | None = None,
) -> str | None:
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    return archive_push.push_archive(
        prepared,
        client,
        target_app_name=target_app_name,
        identifier=target_app_name,
        display_name=display_name,
        args=args,
    )


def _import_call(
    app_name: str = _APP_NAME, strategy: str | None = "OVERWRITE"
) -> tuple[str, dict[str, Any]]:
    return ("import_app", {"app_name": app_name, "conflict_strategy": strategy})


def _scenario_corrupted_descriptor(tmp_path: Path) -> argparse.Namespace:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    desc_path.write_text("{corrupted-json", encoding="utf-8")
    return _archive_ns(zip_path)


_INVALID_ARCHIVE_CASES = [
    pytest.param(
        lambda p: _archive_ns(_make_archive_pair(p, override_sha="0" * 64)[0]),
        "SHA-256 mismatch",
        id="sha256_mismatch",
    ),
    pytest.param(
        lambda p: _archive_ns(_make_archive_pair(p, write_descriptor=False)[0]),
        "Artifact descriptor not found",
        id="missing_descriptor",
    ),
    pytest.param(
        _scenario_corrupted_descriptor, "Expecting", id="corrupted_descriptor"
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

    def _forbid_yaml(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("YAML loader must not be called for --archive")

    monkeypatch.setattr(yaml, "safe_load", _forbid_yaml)
    monkeypatch.setattr(yaml, "load", _forbid_yaml)

    args = _archive_ns(zip_path, overwrite=True)
    returned = _prepare_and_push_archive(zip_path, client, args)

    assert returned == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.calls == [_import_call()]


@pytest.mark.parametrize(
    ("setup_args", "expected_fragment"), _INVALID_ARCHIVE_CASES
)
def test_prepare_and_app_push_reject_invalid_archive_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup_args: Callable[[Path], argparse.Namespace],
    expected_fragment: str,
) -> None:
    args = setup_args(tmp_path)
    with pytest.raises(
        archive_push.ARCHIVE_PUSH_ERRORS, match=expected_fragment
    ):
        archive_push.prepare_archive_push(args.archive, args)
    _assert_app_push_rejected_before_api(
        monkeypatch, capsys, args, expected_fragment
    )


def test_app_push_archive_dispatches_prepared_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    _stub_resolve_app_args(monkeypatch, client)
    assert app_mod.app_push(_archive_ns(zip_path, overwrite=True)) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.calls == [_import_call()]


@pytest.mark.parametrize(
    ("seed_ver", "target_app"),
    [
        pytest.param(None, _APP_NAME, id="fresh_descriptor"),
        pytest.param(_V1, _OTHER_APP_NAME, id="updates_prior_version"),
    ],
)
def test_push_archive_create_version_updates_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed_ver: str | None,
    target_app: str,
) -> None:
    zip_path, desc_path, raw_bytes = _make_archive_pair(
        tmp_path, app_version=seed_ver
    )
    client = _stub_versions_client(monkeypatch, target_app)
    args = _archive_ns(
        zip_path,
        to=target_app,
        create_version=True,
        version_name="release-1",
        version_description="automated archive push",
    )
    _prepare_and_push_archive(
        zip_path, client, args, target_app_name=target_app
    )
    expected_v1 = f"{target_app}/versions/v1"
    assert client.uploaded_zips == [raw_bytes]
    assert args.created_version_name == expected_v1
    updated = ArtifactDescriptor.load_json(desc_path)
    assert updated.app_version == expected_v1


def test_push_archive_deployment_with_create_version_pins_and_persists_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = _stub_versions_client(monkeypatch)
    dep_calls = _stub_deployments(monkeypatch)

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
        deployment=_DEP_FULL,
    )
    _prepare_and_push_archive(zip_path, client, args)
    assert dep_calls == [(_APP_NAME, "prod-web", _V1, _DEP_FULL)]
    assert save_calls == [desc_path]
    updated = ArtifactDescriptor.load_json(desc_path)
    assert updated.app_version == _V1


@pytest.mark.parametrize(
    ("bad_version", "expected_fragment"),
    [
        (None, "concrete app_version"),
        ("", "non-empty string"),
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
    dep_calls = _stub_deployments(monkeypatch)
    _assert_app_push_rejected_before_api(
        monkeypatch,
        capsys,
        _archive_ns(zip_path, deployment="prod-web"),
        expected_fragment,
    )
    assert dep_calls == []


_DISP = "my-app-display-name"
_BOTH_ERR = "--to and --app-name cannot be combined with --archive"
_FULL_VER_ERR = "must be a full '<app>/versions/<version_id>' resource name"
_NON_EMPTY_VER = "Cannot pin --deployment without a concrete app_version"
_NEW_APP_VER = (
    "Cannot pin --deployment when importing a new app without --create-version"
)
_NO_APPS_VER = "projects/test-proj/locations/us/versions/v1"


def _pi(
    cid: str,
    dep: str,
    *frags: str,
    ver: str | None = None,
    cv: bool = False,
    target: str | None = _APP_NAME,
) -> Any:
    return pytest.param(ver, dep, cv, target, frags, id=cid)


_VER_RE = r"(?i)version"
_VER_PFX = f"{_APP_NAME}/versions/"
_PRE_IMPORT_CASES: list[Any] = [
    _pi(
        "cross_ver",
        "prod-web",
        "--create-version",
        "different app",
        ver=_V1,
        target=_OTHER_APP_NAME,
    ),
    _pi(
        "cross_dep", _DEP_FULL, "different app", cv=True, target=_OTHER_APP_NAME
    ),
    _pi("new_no_cv", "prod-web", "--create-version", ver=_V1, target=None),
    _pi("new_full_dep", _DEP_FULL, "importing a new app", cv=True, target=None),
    _pi("double_dep", f"{_DEP_FULL}/deployments/canary", "deployment", cv=True),
    _pi("trailing_ver", "prod-web", _VER_RE, ver=_VER_PFX),
    _pi("ws_ver", "prod-web", _VER_RE, ver=f"{_VER_PFX}   "),
    _pi("draft_slash", "prod-web", _VER_RE, ver=f"{_VER_PFX}-/"),
    _pi("extra_seg", "prod-web", _VER_RE, ver=f"{_VER_PFX}v1/extra"),
]


@pytest.mark.parametrize(
    ("desc_ver", "dep", "cv", "target", "frags"), _PRE_IMPORT_CASES
)
def test_push_archive_rejects_invalid_deployment_or_version_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    desc_ver: str | None,
    dep: str,
    cv: bool,
    target: str | None,
    frags: tuple[str, ...],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=desc_ver)
    client = _stub_versions_client(monkeypatch, target or _APP_NAME)
    dep_calls = _stub_deployments(monkeypatch)

    args = _archive_ns(zip_path, to=target, deployment=dep, create_version=cv)
    disp = "New App" if target is None else None
    with pytest.raises(ValueError, match=frags[0]) as exc_info:
        _prepare_and_push_archive(
            zip_path, client, args, target_app_name=target, display_name=disp
        )
    for fragment in frags[1:]:
        assert fragment in str(exc_info.value)
    assert client.calls == []
    assert dep_calls == []


@pytest.mark.parametrize(
    "bad_deployment", ["", "   ", f"{_APP_NAME}/deployments/", "/"]
)
def test_push_archive_rejects_blank_or_malformed_deployment_before_import(
    tmp_path: Path, bad_deployment: str
) -> None:
    zip_path, desc_path, zip_bytes = _make_archive_pair(
        tmp_path, app_version=_V1
    )
    verified = archive_verify.VerifiedArchive(
        app_content=zip_bytes,
        zip_path=zip_path,
        desc_path=desc_path,
        resolved_desc_path=desc_path.resolve(),
        descriptor=ArtifactDescriptor.load_json(desc_path),
    )
    with pytest.raises(ValueError, match="--deployment"):
        archive_push.PreparedArchivePush(
            verified=verified,
            deployment=bad_deployment,
            create_version=True,
        )


@pytest.mark.parametrize(
    ("mode", "expected_msg"),
    [
        ("import_api", "backend unavailable"),
        ("auth_init", "ADC credentials missing"),
    ],
    ids=["google_api_import", "google_auth_client_init"],
)
def test_app_push_archive_handles_client_and_import_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    expected_msg: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    if mode == "import_api":
        client = RecordingAppsClient(
            imported_app_name=_APP_NAME,
            import_error=GoogleAPIError(expected_msg),
        )
        _stub_resolve_app_args(monkeypatch, client)
    else:

        def _fail_auth(*_args: Any, **_kwargs: Any) -> Any:
            raise DefaultCredentialsError(expected_msg)

        monkeypatch.setattr(app_mod, "Apps", _fail_auth)

    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(_archive_ns(zip_path, to=_APP_NAME))

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Failed to push app:" in out
    assert expected_msg in out


@pytest.mark.parametrize(
    ("pin_error", "expected_msg"),
    [
        (GoogleAPIError("deployment not found"), "deployment not found"),
        (
            RefreshError("token expired during pin"),
            "token expired during pin",
        ),
    ],
    ids=["api", "auth"],
)
def test_app_push_archive_persists_version_when_deployment_pin_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pin_error: Exception,
    expected_msg: str,
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = _stub_versions_client(monkeypatch)
    dep_calls = _stub_deployments(monkeypatch, error=pin_error)
    _stub_resolve_app_args(monkeypatch, client)
    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        create_version=True,
        version_name="release-3",
        deployment="prod-web",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)
    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    for part in (
        "Failed to push app:",
        f"Uploaded archive to {_APP_NAME}",
        expected_msg,
    ):
        assert part in out
    assert len(dep_calls) == 1
    persisted = ArtifactDescriptor.load_json(desc_path)
    assert persisted.app_version == _V1


@pytest.mark.parametrize("flag_enabled", [True, False], ids=["on", "off"])
def test_ordinary_push_on_build_output_hint_respects_feature_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag_enabled: bool,
) -> None:
    clear_build_modules(monkeypatch)
    monkeypatch.setattr(app_mod, "record_last_push", lambda *_a, **_kw: {})
    if flag_enabled:
        monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    else:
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
    if flag_enabled:
        assert _BUILD_HINT in out
    else:
        assert BUILD_MARKER_FILE not in out
        assert "cxas push --archive" not in out
    with zipfile.ZipFile(io.BytesIO(client.uploaded_zips[0])) as zf:
        pushed = yaml.safe_load(zf.read("agent/app.yaml").decode("utf-8"))
    # Legacy YAML 1.1 path is unchanged: NO is still coerced to False.
    assert (type(pushed["country"]), pushed["country"]) == (bool, False)
    assert loaded_build_modules() == []


def test_push_cli_archive_and_deployment_flags_are_feature_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    parser_off = cli_main.get_parser()
    for gated in (
        ["push", "--archive", "a.zip"],
        ["push", "--deployment", "dep-1"],
        ["push", "--app-version", _V1],
    ):
        with pytest.raises(SystemExit):
            parser_off.parse_args(gated)
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    argv = ["push", "--archive", "a.zip", "--deployment", "dep-1"]
    parsed = cli_main.get_parser().parse_args([*argv, "--app-version", _V1])
    assert (parsed.archive, parsed.deployment, parsed.app_version) == (
        "a.zip",
        "dep-1",
        _V1,
    )


def test_app_push_archive_resolves_bare_app_name_before_deployment_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _stub_versions_client(monkeypatch)
    dep_calls = _stub_deployments(monkeypatch)
    resolved = _stub_resolve_app_args(monkeypatch, client)
    args = _archive_ns(
        zip_path,
        to=None,
        app_name=_DISP,
        create_version=True,
        deployment=_DEP_FULL,
    )
    assert app_mod.app_push(args) == _APP_NAME
    assert resolved == [_DISP]
    assert client.calls[0] == _import_call(strategy=None)
    assert dep_calls == [(_APP_NAME, "prod-web", _V1, _DEP_FULL)]


def _rej(
    cid: str,
    expected: str,
    *,
    stream: Literal["out", "err"] = "out",
    **opts: Any,
) -> Any:
    return pytest.param(expected, stream, opts, id=cid)


def _bad_dep(cid: str, dep: str, **opts: Any) -> Any:
    opts = {"to": _DISP, "create_version": True, "deployment": dep, **opts}
    return pytest.param("Invalid --deployment", "out", opts, id=cid)


def _bad_ver(
    cid: str,
    expected: str,
    ver: str,
    *,
    stream: Literal["out", "err"] = "out",
    **opts: Any,
) -> Any:
    opts = {
        "to": _APP_NAME,
        "deployment": "prod-web",
        "app_version": ver,
        **opts,
    }
    return pytest.param(expected, stream, opts, id=cid)


_DEP_ARCH = "--deployment requires --archive"
_VER_ARCH = "--app-version requires --archive"
_VER_DEP = "--app-version requires --deployment"
_VER_CV = "--app-version cannot be combined with --create-version"
_PATCH_ERR = "--patch cannot be combined"
_ENV_ARCH_ERR = "--env-file cannot be used with --archive"
_VER_ERR = "Invalid app_version"
_DIFF_ERR = "different app"
_BOTH_OPTS: dict[str, Any] = {
    "overwrite": True,
    "create_version": True,
    "deployment": "prod-web",
}

_NO_ARCH: dict[str, Any] = {"use_archive": False, "with_plain_app": True}
_CV_DEP: dict[str, Any] = {"create_version": True, "deployment": _DEP_FULL}
_PW_V1: dict[str, Any] = {"deployment": "prod-web", "desc_ver": _V1}
_NO_CV: dict[str, Any] = {"desc_ver": _V1, "create_version": False}
_PATCH_NO_ARCH: dict[str, Any] = {
    "use_archive": False,
    "to": _APP_NAME,
    "patch": True,
}

_PRE_API_REJECTION_CASES: list[Any] = [
    _rej(
        "draft_pin", "versions/-", deployment="prod-web", desc_ver="versions/-"
    ),
    _rej("dep_empty", "non-empty", deployment="", desc_ver=_V1),
    _rej("dep_ws", "non-empty", deployment="   ", desc_ver=_V1),
    _bad_dep("dep_trail", f"{_APP_NAME}/deployments/", **_NO_CV),
    _bad_dep("dep_slash", "/", **_NO_CV),
    _rej(
        "dep_no_arch",
        _DEP_ARCH,
        stream="err",
        deployment="prod-web",
        **_NO_ARCH,
    ),
    _rej(
        "dep_empty_no_arch",
        _DEP_ARCH,
        stream="err",
        deployment="",
        **_NO_ARCH,
    ),
    _rej(
        "to_and_disp_app",
        _BOTH_ERR,
        stream="err",
        to=_APP_NAME,
        app_name="Disp",
        **_BOTH_OPTS,
    ),
    _rej(
        "disp_to_and_full_app",
        _BOTH_ERR,
        stream="err",
        to="src",
        app_name=_OTHER_APP_NAME,
        **_BOTH_OPTS,
    ),
    _rej("empty_to", "non-empty", stream="err", to=""),
    _rej("ws_to", "non-empty", stream="err", to="   "),
    _rej("empty_app_name", "non-empty", stream="err", to=None, app_name=""),
    _rej("ws_app_name", "non-empty", stream="err", to=None, app_name="   "),
    _bad_dep("non_ces_dep", "foo/deployments/prod-web"),
    _bad_dep("ws_bare_dep", "prod web"),
    _bad_dep("ws_res_dep", f"{_APP_NAME}/deployments/prod web"),
    _rej("new_app_full_dep", "importing a new app", to=None, **_CV_DEP),
    _rej("new_app_no_cv", "--create-version", to=None, **_PW_V1),
    _rej("cross_dep_to", _DIFF_ERR, to=_OTHER_APP_NAME, **_CV_DEP),
    _rej("cross_ver_to", _DIFF_ERR, to=_OTHER_APP_NAME, **_PW_V1),
    _rej(
        "cross_dep_app", _DIFF_ERR, to=None, app_name=_OTHER_APP_NAME, **_CV_DEP
    ),
    _rej("patch_arch", _PATCH_ERR, stream="err", to=_APP_NAME, patch=True),
    _rej(
        "patch_dep",
        _PATCH_ERR,
        stream="err",
        deployment="prod-web",
        **_PATCH_NO_ARCH,
    ),
    _rej(
        "arch_app_dir",
        "--app-dir cannot be used with --archive",
        stream="err",
        to=_APP_NAME,
        with_plain_app=True,
    ),
    _rej(
        "arch_env_file",
        _ENV_ARCH_ERR,
        stream="err",
        to=_APP_NAME,
        use_env_file=True,
    ),
    _rej(
        "arch_lint",
        "--lint cannot be used with --archive",
        stream="err",
        to=_APP_NAME,
        lint=True,
    ),
    _rej(
        "arch_dry_run",
        "--dry-run cannot be used with --archive",
        stream="err",
        to=_APP_NAME,
        dry_run=True,
    ),
    _rej(
        "arch_fail_if_version_exists",
        "--fail-if-version-exists cannot be used with --archive",
        stream="err",
        to=_APP_NAME,
        fail_if_version_exists=True,
    ),
    _bad_ver(
        "ver_dep_no_arch", _DEP_ARCH, _V1, stream="err", use_archive=False
    ),
    _bad_ver(
        "ver_no_arch",
        _VER_ARCH,
        _V1,
        stream="err",
        use_archive=False,
        deployment=None,
    ),
    _bad_ver("ver_no_dep", _VER_DEP, _V1, stream="err", deployment=None),
    _bad_ver("ver_with_cv", _VER_CV, _V1, stream="err", create_version=True),
    _bad_ver("ver_with_patch", _PATCH_ERR, _V1, stream="err", patch=True),
    _bad_ver("ver_blank", _NON_EMPTY_VER, ""),
    _bad_ver("ver_ws", _NON_EMPTY_VER, "   "),
    _bad_ver("ver_new_app", _NEW_APP_VER, _V1, to=None),
    _bad_ver("ver_draft_lit", "versions/-", "versions/-"),
    _bad_ver("ver_draft_res", "versions/-", f"{_APP_NAME}/versions/-"),
    _bad_ver("ver_bare_id", _FULL_VER_ERR, "v9", to=_DISP),
    _bad_ver("ver_cross_app", _DIFF_ERR, _V1, to=_OTHER_APP_NAME),
    _bad_ver("ver_bad_prefix", _VER_ERR, "foo/versions/v1", to=_DISP),
    _bad_ver("ver_no_apps", _VER_ERR, _NO_APPS_VER, to=_DISP),
    _bad_ver("ver_inner_ws", _VER_ERR, f"{_APP_NAME}/versions/v 1", to=_DISP),
]


@pytest.mark.parametrize(
    ("expected", "stream", "opts"), _PRE_API_REJECTION_CASES
)
def test_app_push_archive_rejects_invalid_args_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expected: str,
    stream: Literal["out", "err"],
    opts: dict[str, Any],
) -> None:
    ns_opts = dict(opts)
    desc_ver = ns_opts.pop("desc_ver", None)
    use_archive = ns_opts.pop("use_archive", True)
    use_env_file = ns_opts.pop("use_env_file", False)
    if ns_opts.pop("with_plain_app", False):
        ns_opts["app_dir"] = str(_make_plain_app(tmp_path))
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=desc_ver)
    if use_env_file:
        env_path = tmp_path / "prod.json"
        env_path.write_text('{"app": {}}\n', encoding="utf-8")
        ns_opts["env_file"] = str(env_path)
    args = _archive_ns(zip_path if use_archive else None, **ns_opts)
    _assert_app_push_rejected_before_api(
        monkeypatch, capsys, args, expected, stream=stream
    )


def test_app_push_archive_rejects_cxas_env_var_conflict_with_explicit_to(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_env_config(
        tmp_path,
        "qa",
        {"gcp": {"project_id": "qa-proj", "location": "us"}, "app_id": "qa-1"},
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ENV_NAME_VAR, "qa")
    zip_path, _, _ = _make_archive_pair(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    monkeypatch.setattr(app_mod, "_resolve_app_args", _forbid_api_call)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(
            _archive_ns(zip_path, to=_APP_NAME, project_id=None, location=None)
        )
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "--to" in err
    assert ENV_NAME_VAR in err


def test_app_push_archive_accepts_parser_default_on_console_diff_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    _stub_resolve_app_args(monkeypatch, client)

    args = cli_main.get_parser().parse_args(
        ["push", "--archive", str(zip_path), "--to", _APP_NAME]
    )
    assert args.on_console_diff == "warn"
    assert app_mod.app_push(args) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]


@pytest.mark.parametrize(
    ("to", "app_name", "expected_resolved", "expected_target"),
    [
        ("src-disp", _OTHER_APP_NAME, "src-disp", _OTHER_APP_NAME),
        (None, "bare-app", "bare-app", "bare-app"),
    ],
    ids=["app_name_overrides_to", "bare_app_name_preserved"],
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
    monkeypatch.setattr(app_mod, "record_last_push", lambda *_a, **_kw: {})
    app_dir = _make_plain_app(tmp_path)
    client = RecordingAppsClient(imported_app_name=expected_target)
    resolved = _stub_resolve_app_args(monkeypatch, client)
    args = _archive_ns(
        None, app_dir=str(app_dir), to=to, app_name=app_name, overwrite=True
    )
    assert app_mod.app_push(args) == expected_target
    assert resolved == [expected_resolved]
    assert client.calls == [_import_call(expected_target)]


@pytest.mark.parametrize(
    ("pin_err", "save_msg", "cause_type", "parts"),
    [
        (
            GoogleAPIError("deployment not found"),
            "disk full",
            GoogleAPIError,
            ("deployment not found", "disk full"),
        ),
        (None, "read-only fs", OSError, ("failed to update", "read-only fs")),
    ],
    ids=["preserves_pin_error", "save_error_only"],
)
def test_push_archive_descriptor_save_failure_preserves_error_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pin_err: Exception | None,
    save_msg: str,
    cause_type: type[Exception],
    parts: tuple[str, ...],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _stub_versions_client(monkeypatch)
    _stub_deployments(monkeypatch, error=pin_err)

    def _fail_save(self: ArtifactDescriptor, path: Path) -> None:
        raise OSError(save_msg)

    monkeypatch.setattr(ArtifactDescriptor, "save_json", _fail_save)
    args = _archive_ns(
        zip_path,
        create_version=True,
        deployment="prod-web" if pin_err is not None else None,
    )
    with pytest.raises(
        ValueError, match=f"Uploaded archive to {_APP_NAME}"
    ) as exc_info:
        _prepare_and_push_archive(zip_path, client, args)
    msg = str(exc_info.value)
    assert all(part in msg for part in parts)
    assert isinstance(exc_info.value.__cause__, cause_type)


@pytest.mark.parametrize("deployment", [None, "prod-web"])
def test_app_push_rejects_empty_archive_without_falling_back_to_dir_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    deployment: str | None,
) -> None:
    app_dir = _make_plain_app(tmp_path)
    err = _assert_app_push_rejected_before_api(
        monkeypatch,
        capsys,
        _archive_ns(
            "", app_dir=str(app_dir), to=_APP_NAME, deployment=deployment
        ),
        "--app-dir cannot be used with --archive",
        stream="err",
    )
    assert "Pushing app from" not in err
    assert _DEP_ARCH not in err


def test_push_archive_raises_when_import_omits_app_name_for_post_upload_steps(
    tmp_path: Path,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = RecordingAppsClient(imported_app_name="")
    args = _archive_ns(
        zip_path, to=None, create_version=True, deployment="prod-web"
    )
    with pytest.raises(ValueError, match="did not return an app resource name"):
        _prepare_and_push_archive(
            zip_path, client, args, target_app_name=None, display_name="New App"
        )


@pytest.mark.parametrize(
    "desc_ver",
    [None, f"{_OTHER_APP_NAME}/versions/v99"],
    ids=["descriptor_without_version", "stale_other_app"],
)
def test_app_push_archive_explicit_app_version_pins_without_writing_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    desc_ver: str | None,
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path, app_version=desc_ver)
    original_desc_text = desc_path.read_text(encoding="utf-8")
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_calls = _stub_deployments(monkeypatch)
    _stub_resolve_app_args(monkeypatch, client)

    ver = f"{_APP_NAME}/versions/v42"
    args = _archive_ns(
        zip_path, to=_APP_NAME, deployment="prod-web", app_version=f"  {ver}  "
    )
    assert app_mod.app_push(args) == _APP_NAME
    assert dep_calls == [(_APP_NAME, "prod-web", ver, _DEP_FULL)]
    assert desc_path.read_text(encoding="utf-8") == original_desc_text
    assert ArtifactDescriptor.load_json(desc_path).app_version == desc_ver


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root read-only artifact mount test",
)
def test_app_push_archive_explicit_app_version_succeeds_on_read_only_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ro_dir = tmp_path / "ro_artifacts"
    ro_dir.mkdir()
    zip_path, desc_path, _ = _make_archive_pair(ro_dir, app_version=None)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    dep_calls = _stub_deployments(monkeypatch)
    _stub_resolve_app_args(monkeypatch, client)

    ver = f"{_APP_NAME}/versions/v7"
    args = _archive_ns(
        zip_path, to=_APP_NAME, deployment="prod-web", app_version=ver
    )
    os.chmod(desc_path, 0o444)
    os.chmod(ro_dir, 0o555)
    try:
        assert app_mod.app_push(args) == _APP_NAME
    finally:
        os.chmod(ro_dir, 0o755)
        os.chmod(desc_path, 0o644)
    assert dep_calls == [(_APP_NAME, "prod-web", ver, _DEP_FULL)]
    assert ArtifactDescriptor.load_json(desc_path).app_version is None


def test_bare_descriptor_app_version_reports_full_resource_error_not_cross_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version="v9")
    args = _archive_ns(zip_path, to=_APP_NAME, deployment="prod-web")
    out = _assert_app_push_rejected_before_api(
        monkeypatch, capsys, args, _FULL_VER_ERR
    )
    assert _DIFF_ERR not in out
    with pytest.raises(ValueError, match=_FULL_VER_ERR) as direct_exc:
        archive_push.prepare_archive_push(str(zip_path), args)
    assert _DIFF_ERR not in str(direct_exc.value)


_NO_CONFIG_ERR = "does not contain an app config"
_BAD_ZIP_ENTRIES: list[tuple[str, bytes | dict[str, str], str]] = [
    ("non_zip", b"definitely not a zip file", "is not a valid ZIP file"),
    ("missing_cfg", {"agent/README.txt": "no app config\n"}, _NO_CONFIG_ERR),
    ("dotfile_cfg", {"./.app.json": '{"displayName":"H"}\n'}, _NO_CONFIG_ERR),
    ("dir_json", {"agent/app.json/": ""}, _NO_CONFIG_ERR),
    ("bs_dir", {"agent\\app.yaml\\": ""}, _NO_CONFIG_ERR),
    ("bs_root_dir", {"app.yaml\\": ""}, _NO_CONFIG_ERR),
    (
        "stray_nested",
        {"README.txt": "x\n", "nested/app.yaml": "d: X\n"},
        _NO_CONFIG_ERR,
    ),
    ("parent_esc", {"../app.yaml": "displayName: Escape\n"}, _NO_CONFIG_ERR),
]


@pytest.mark.parametrize(
    ("spec", "expected_fragment"),
    [pytest.param(s, e, id=cid) for cid, s, e in _BAD_ZIP_ENTRIES],
)
def test_app_push_archive_rejects_invalid_or_configless_zip_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    spec: bytes | dict[str, str],
    expected_fragment: str,
) -> None:
    raw = spec if isinstance(spec, bytes) else _make_zip_bytes(spec)
    zip_path, _, _ = _make_archive_pair(tmp_path, zip_bytes=raw)
    _assert_app_push_rejected_before_api(
        monkeypatch,
        capsys,
        _archive_ns(zip_path, to=_APP_NAME),
        expected_fragment,
    )


@pytest.mark.parametrize(
    "config_entry", ["app.json", "./app.yaml", "./agent/app.yml"]
)
def test_load_verified_archive_accepts_root_and_normalized_app_configs(
    tmp_path: Path, config_entry: str
) -> None:
    payload = _make_zip_bytes({config_entry: "displayName: Valid\n"})
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path, zip_bytes=payload)
    verified = archive_verify.load_verified_archive(str(zip_path))
    assert (verified.app_content, verified.zip_path) == (raw_bytes, zip_path)


def test_push_archive_prints_descriptor_member_before_upload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, include_member=True)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    _prepare_and_push_archive(
        zip_path, client, _archive_ns(zip_path, to=_APP_NAME)
    )
    out = capsys.readouterr().out
    expected_member_line = (
        "Archive member: profile=brand_a, channel=WEB, env=prod "
        f"(target: {_APP_NAME})"
    )
    assert expected_member_line in out
    assert out.index(expected_member_line) < out.index("Uploading to CES...")

    no_member_dir = tmp_path / "no_member"
    no_member_dir.mkdir()
    plain_zip, _, _ = _make_archive_pair(no_member_dir, include_member=False)
    _prepare_and_push_archive(
        plain_zip, client, _archive_ns(plain_zip, to=_APP_NAME)
    )
    assert "Archive member:" not in capsys.readouterr().out

    brand_dir = tmp_path / "brand_level"
    brand_dir.mkdir()
    brand_zip, _, _ = _make_archive_pair(
        brand_dir, include_member=True, channel=None
    )
    _prepare_and_push_archive(
        brand_zip, client, _archive_ns(brand_zip, to=_APP_NAME)
    )
    brand_out = capsys.readouterr().out
    assert (
        f"Archive member: profile=brand_a, env=prod (target: {_APP_NAME})"
        in brand_out
    )
    assert "channel=None" not in brand_out


@pytest.mark.parametrize("wrapper_dir", ["custom_bundle", "a/b"])
def test_push_archive_accepts_custom_wrapper_dir(
    tmp_path: Path, wrapper_dir: str
) -> None:
    payload = _make_zip_bytes(
        {
            f"{wrapper_dir}/app.yaml": "displayName: Wrapped\n",
            f"{wrapper_dir}/agents/root/root.json": "{}",
        }
    )
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path, zip_bytes=payload)
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    args = _archive_ns(zip_path, to=_APP_NAME)
    assert _prepare_and_push_archive(zip_path, client, args) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]


def _make_r1_release(
    tmp_path: Path,
) -> tuple[Path, Path, Path, ArtifactDescriptor]:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app.yaml").write_text("displayName: R1\n", encoding="utf-8")
    zip_path = package_app_archive(app_dir, tmp_path / "release.zip")
    desc_path = artifact_descriptor_path(zip_path)
    return app_dir, zip_path, desc_path, ArtifactDescriptor.load_json(desc_path)


@pytest.mark.parametrize("concurrent_change", ["repackaged_zip", "metadata"])
def test_slow_push_skips_clobbering_concurrent_disk_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    concurrent_change: str,
) -> None:
    app_dir, zip_path, desc_path, r1_desc = _make_r1_release(tmp_path)
    expected: list[ArtifactDescriptor] = []

    class _SlowClient(RecordingAppsClient):
        def import_app(self, **kwargs: Any) -> Any:
            if concurrent_change == "repackaged_zip":
                (app_dir / "app.yaml").write_text(
                    "displayName: R2\n", encoding="utf-8"
                )
                package_app_archive(app_dir, zip_path)
            else:
                replace(
                    r1_desc, app_version=f"{_APP_NAME}/versions/v99"
                ).save_json(desc_path)
            expected.append(ArtifactDescriptor.load_json(desc_path))
            return super().import_app(**kwargs)

    args = _archive_ns(zip_path, to=_APP_NAME, create_version=True)
    client1 = _SlowClient(imported_app_name=_APP_NAME)
    monkeypatch.setattr(archive_push, "Versions", client1.make_versions_cls())
    _prepare_and_push_archive(zip_path, client1, args)

    err = capsys.readouterr().err
    for part in (
        "changed on disk during push",
        f"app_version={_V1}",
    ):
        assert part in err
    assert expected[0] != r1_desc
    assert (expected[0].zip_sha256 == r1_desc.zip_sha256) == (
        concurrent_change == "metadata"
    )
    assert ArtifactDescriptor.load_json(desc_path) == expected[0]

    client2 = _stub_versions_client(monkeypatch)
    assert _prepare_and_push_archive(zip_path, client2, args) == _APP_NAME
    assert ArtifactDescriptor.load_json(desc_path).app_version == _V1


def _signal_on_lock(
    monkeypatch: pytest.MonkeyPatch,
    mod: Any,
    role: threading.local,
    role_name: str,
) -> threading.Event:
    waiting = threading.Event()
    orig_lock = mod.artifact_lock

    @contextlib.contextmanager
    def _wrapped(*paths: Path | str) -> Iterator[None]:
        if getattr(role, "name", "") == role_name:
            waiting.set()
        with orig_lock(*paths):
            yield

    monkeypatch.setattr(mod, "artifact_lock", _wrapped)
    return waiting


def _pause_packager_between_zip_and_desc(
    monkeypatch: pytest.MonkeyPatch,
    role: threading.local,
    events: list[str],
    zip_path: Path,
    desc_path: Path,
) -> tuple[threading.Event, threading.Event]:
    wrote_zip, allow_desc = threading.Event(), threading.Event()
    zip_resolved = zip_path.resolve()
    desc_resolved = desc_path.resolve()
    real_replace = os.replace

    def _wrapped_replace(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        dst_path = Path(dst)
        is_pkg = getattr(role, "name", "") == "pkg"
        if is_pkg and dst_path == desc_resolved:
            events.append("pkg_desc")
        real_replace(src, dst)
        if is_pkg and dst_path == zip_resolved:
            wrote_zip.set()
            assert allow_desc.wait(timeout=5.0)

    monkeypatch.setattr(os, "replace", _wrapped_replace)
    return wrote_zip, allow_desc


def _run_serialized_pair(
    role: threading.local,
    first: tuple[str, Callable[[], Any]],
    second: tuple[str, Callable[[], Any]],
    *,
    first_paused: threading.Event,
    release_first: threading.Event,
    second_waiting: threading.Event,
    second_entered: threading.Event,
    before_second: Callable[[], None] | None = None,
) -> tuple[Any, Any]:
    def _run_as(tag: str, fn: Callable[[], Any]) -> Any:
        role.name = tag
        return fn()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_as, *first)
        assert first_paused.wait(timeout=5.0)
        if before_second is not None:
            before_second()
        f2 = pool.submit(_run_as, *second)
        assert second_waiting.wait(timeout=5.0)
        assert not second_entered.wait(timeout=0.05)
        release_first.set()
        return f1.result(timeout=10.0), f2.result(timeout=10.0)


def _make_recorder(
    mp: pytest.MonkeyPatch, role: threading.local, tag: str
) -> Callable[[Any, str, str, list[str]], threading.Event]:
    def _record(
        obj: Any, attr: str, label: str, events: list[str]
    ) -> threading.Event:
        hit = threading.Event()
        orig = getattr(obj, attr)

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            if getattr(role, "name", "") == tag:
                hit.set()
                events.append(label)
            return orig(*args, **kwargs)

        mp.setattr(obj, attr, _wrapped)
        return hit

    return _record


def _assert_r2_final_state(
    zip_path: Path, desc_path: Path, r1_sha: str
) -> None:
    final = ArtifactDescriptor.load_json(desc_path)
    assert final.zip_sha256 == hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert final.zip_sha256 != r1_sha
    assert final.app_version is None


def test_concurrent_push_and_packager_window_a_save_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, zip_path, desc_path, r1 = _make_r1_release(tmp_path)
    args = _archive_ns(zip_path, to=_APP_NAME, create_version=True)
    client = _stub_versions_client(monkeypatch)

    role, events = threading.local(), []
    in_save, allow_save = threading.Event(), threading.Event()
    pkg_wait = _signal_on_lock(monkeypatch, packaging_mod, role, "pkg")
    rec = _make_recorder(monkeypatch, role, "pkg")
    pkg_in_commit = rec(
        packaging_mod, "_resolve_publish_modes", "pkg_commit", events
    )
    orig_save = ArtifactDescriptor.save_json

    def _wrapped_save(self: ArtifactDescriptor, path: Path) -> None:
        if getattr(role, "name", "") == "push":
            in_save.set()
            assert allow_save.wait(timeout=5.0)
            events.append("push_save")
        orig_save(self, path)

    monkeypatch.setattr(ArtifactDescriptor, "save_json", _wrapped_save)
    r_push, r_pkg = _run_serialized_pair(
        role,
        ("push", lambda: _prepare_and_push_archive(zip_path, client, args)),
        ("pkg", lambda: package_app_archive(app_dir, zip_path)),
        first_paused=in_save,
        release_first=allow_save,
        second_waiting=pkg_wait,
        second_entered=pkg_in_commit,
        before_second=lambda: (app_dir / "app.yaml").write_text(
            "displayName: R2\n", encoding="utf-8"
        ),
    )
    assert (r_push, r_pkg, events) == (
        _APP_NAME,
        zip_path.resolve(),
        ["push_save", "pkg_commit"],
    )
    _assert_r2_final_state(zip_path, desc_path, r1.zip_sha256)


def test_concurrent_push_and_packager_window_b_persist_blocks_on_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir, zip_path, desc_path, r1 = _make_r1_release(tmp_path)
    args = _archive_ns(zip_path, to=_APP_NAME, create_version=True)
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    client = _stub_versions_client(monkeypatch)

    role, events, push_saves = threading.local(), [], []
    wrote_zip, allow_desc = _pause_packager_between_zip_and_desc(
        monkeypatch, role, events, zip_path, desc_path
    )
    push_wait = _signal_on_lock(monkeypatch, archive_push, role, "push")
    rec = _make_recorder(monkeypatch, role, "push")
    push_checked = rec(
        archive_push, "_descriptor_changed_on_disk", "push_check", events
    )
    rec(ArtifactDescriptor, "save_json", "save", push_saves)
    (app_dir / "app.yaml").write_text("displayName: R2\n", encoding="utf-8")

    def _run_push() -> str | None:
        return archive_push.push_archive(
            prepared,
            client,
            target_app_name=_APP_NAME,
            identifier=_APP_NAME,
            args=args,
        )

    r_pkg, r_push = _run_serialized_pair(
        role,
        ("pkg", lambda: package_app_archive(app_dir, zip_path)),
        ("push", _run_push),
        first_paused=wrote_zip,
        release_first=allow_desc,
        second_waiting=push_wait,
        second_entered=push_checked,
    )
    assert (r_pkg, r_push, events, push_saves) == (
        zip_path.resolve(),
        _APP_NAME,
        ["pkg_desc", "push_check"],
        [],
    )
    assert "changed on disk during push" in capsys.readouterr().err
    _assert_r2_final_state(zip_path, desc_path, r1.zip_sha256)


def test_concurrent_load_verified_archive_window_c_blocks_on_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, zip_path, desc_path, r1 = _make_r1_release(tmp_path)
    role, events = threading.local(), []
    wrote_zip, allow_desc = _pause_packager_between_zip_and_desc(
        monkeypatch, role, events, zip_path, desc_path
    )
    loader_wait = _signal_on_lock(monkeypatch, archive_verify, role, "loader")
    rec = _make_recorder(monkeypatch, role, "loader")
    loader_read = rec(ArtifactDescriptor, "load_json", "loader_read", events)
    (app_dir / "app.yaml").write_text("displayName: R2\n", encoding="utf-8")

    r_pkg, verified = _run_serialized_pair(
        role,
        ("pkg", lambda: package_app_archive(app_dir, zip_path)),
        ("loader", lambda: archive_verify.load_verified_archive(str(zip_path))),
        first_paused=wrote_zip,
        release_first=allow_desc,
        second_waiting=loader_wait,
        second_entered=loader_read,
    )
    assert (r_pkg, events) == (zip_path.resolve(), ["pkg_desc", "loader_read"])
    assert (
        hashlib.sha256(verified.app_content).hexdigest()
        == verified.descriptor.zip_sha256
    )
    assert verified.descriptor.zip_sha256 != r1.zip_sha256


def _chmod_zero(zip_path: Path, _desc_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores chmod 000 permissions")
    os.chmod(zip_path, 0o000)


def _delete_zip(zip_path: Path, _desc_path: Path) -> None:
    zip_path.unlink()


def _corrupt_desc(_zip_path: Path, desc_path: Path) -> None:
    desc_path.write_text("{corrupt", encoding="utf-8")


def _make_mutating_versions_cls(
    base_cls: type[Any], on_create: Callable[[], None]
) -> type[Any]:
    class _MutatingVersions:
        def __init__(self, *, app_name: str, creds: Any = None) -> None:
            self._inner = base_cls(app_name=app_name, creds=creds)

        def create_version(self, **kwargs: Any) -> Any:
            version = self._inner.create_version(**kwargs)
            on_create()
            return version

    return _MutatingVersions


@pytest.mark.parametrize(
    ("mutate", "deployment", "expected_extra", "check_seed"),
    [
        pytest.param(_chmod_zero, None, "", True, id="zip_permission_error"),
        pytest.param(_delete_zip, None, "", True, id="zip_deleted"),
        pytest.param(_corrupt_desc, None, "", False, id="desc_corrupt_json"),
        pytest.param(
            _delete_zip,
            "prod-web",
            "deployment pin failed",
            True,
            id="pin_error_combined_with_zip_deleted",
        ),
    ],
)
def test_app_push_fails_loudly_on_local_read_error_after_create_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mutate: Callable[[Path, Path], None],
    deployment: str | None,
    expected_extra: str,
    check_seed: bool,
) -> None:
    seed_version = f"{_APP_NAME}/versions/v0"
    zip_path, desc_path, _ = _make_archive_pair(
        tmp_path, app_version=seed_version
    )
    client = RecordingAppsClient(imported_app_name=_APP_NAME)
    _stub_resolve_app_args(monkeypatch, client)
    monkeypatch.setattr(
        archive_push,
        "Versions",
        _make_mutating_versions_cls(
            client.make_versions_cls(), lambda: mutate(zip_path, desc_path)
        ),
    )
    _stub_deployments(
        monkeypatch, error=GoogleAPIError("deployment pin failed")
    )
    args = _archive_ns(
        zip_path, to=_APP_NAME, create_version=True, deployment=deployment
    )
    try:
        with pytest.raises(SystemExit) as exc_info:
            app_mod.app_push(args)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.chmod(zip_path, 0o644)

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "Created app version:" in captured.out
    assert "failed to update" in captured.out
    assert expected_extra in captured.out
    assert "changed on disk during push" not in captured.err
    if check_seed:
        assert (
            ArtifactDescriptor.load_json(desc_path).app_version == seed_version
        )


def test_concurrent_load_via_cross_dir_symlink_blocks_on_packager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, real_zip, real_desc, r1 = _make_r1_release(tmp_path)
    links_dir = tmp_path / "links"
    links_dir.mkdir()
    link_zip = links_dir / "latest.zip"
    link_desc = links_dir / "latest.artifact.json"
    link_zip.symlink_to(real_zip)
    link_desc.symlink_to(real_desc)

    role, events = threading.local(), []
    wrote_zip, allow_desc = _pause_packager_between_zip_and_desc(
        monkeypatch, role, events, real_zip, real_desc
    )
    loader_wait = _signal_on_lock(monkeypatch, archive_verify, role, "loader")
    rec = _make_recorder(monkeypatch, role, "loader")
    loader_read = rec(ArtifactDescriptor, "load_json", "loader_read", events)
    (app_dir / "app.yaml").write_text("displayName: R2\n", encoding="utf-8")

    r_pkg, verified = _run_serialized_pair(
        role,
        ("pkg", lambda: package_app_archive(app_dir, real_zip)),
        ("loader", lambda: archive_verify.load_verified_archive(str(link_zip))),
        first_paused=wrote_zip,
        release_first=allow_desc,
        second_waiting=loader_wait,
        second_entered=loader_read,
    )
    assert (r_pkg, events) == (real_zip.resolve(), ["pkg_desc", "loader_read"])
    assert (
        hashlib.sha256(verified.app_content).hexdigest()
        == verified.descriptor.zip_sha256
    )
    assert verified.descriptor.zip_sha256 != r1.zip_sha256


@pytest.mark.parametrize(
    "same_dir", [False, True], ids=["cross_dir", "same_dir"]
)
def test_push_archive_create_version_preserves_symlinked_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_dir: bool
) -> None:
    app_dir, real_zip, real_desc, _ = _make_r1_release(tmp_path)
    link_dir = real_zip.parent if same_dir else (tmp_path / "links")
    link_dir.mkdir(exist_ok=True)
    link_zip = link_dir / "latest.zip"
    link_desc = link_dir / "latest.artifact.json"
    link_zip.symlink_to(real_zip)
    link_desc.symlink_to(real_desc)

    client = _stub_versions_client(monkeypatch)
    args = _archive_ns(link_zip, to=_APP_NAME, create_version=True)
    assert _prepare_and_push_archive(link_zip, client, args) == _APP_NAME

    assert link_desc.is_symlink()
    assert ArtifactDescriptor.load_json(real_desc).app_version == _V1
    (app_dir / "app.yaml").write_text("displayName: R2\n", encoding="utf-8")
    package_app_archive(app_dir, real_zip)
    verified = archive_verify.load_verified_archive(str(link_zip))
    assert (
        verified.descriptor.zip_sha256
        == hashlib.sha256(real_zip.read_bytes()).hexdigest()
    )


@pytest.mark.parametrize(
    ("seed_ver", "explicit_ver"),
    [
        pytest.param(
            None, f"{_OTHER_APP_NAME}/versions/v1", id="explicit_version"
        ),
        pytest.param(
            f"{_OTHER_APP_NAME}/versions/v1", None, id="descriptor_version"
        ),
    ],
)
def test_app_push_rejects_cross_app_mismatch_before_api_for_display_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    seed_ver: str | None,
    explicit_ver: str | None,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path, app_version=seed_ver)
    args = _archive_ns(
        zip_path,
        to="my-app-display-name",
        deployment=_DEP_FULL,
        app_version=explicit_ver,
    )
    _assert_app_push_rejected_before_api(
        monkeypatch, capsys, args, "different app"
    )


@pytest.mark.parametrize(
    ("extra_name", "extra_bytes", "root_config"),
    [
        pytest.param(
            "../evil/", b"", "agent/app.yaml", id="traversal_dir_entry"
        ),
        pytest.param("C:/evil.txt", b"x", "app.yaml", id="windows_drive_entry"),
    ],
)
def test_load_verified_archive_rejects_traversal_dir_and_windows_drive_entries(
    tmp_path: Path, extra_name: str, extra_bytes: bytes, root_config: str
) -> None:
    zip_path = tmp_path / "pkg.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(extra_name, extra_bytes)
        zf.writestr(root_config, "displayName: Test\n")
    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    ArtifactDescriptor(zip_sha256=sha).save_json(
        artifact_descriptor_path(zip_path)
    )
    with pytest.raises(
        ValueError, match=re.escape(f"contains unsafe path '{extra_name}'")
    ):
        archive_verify.load_verified_archive(str(zip_path))


def test_rebuild_during_descriptor_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_build_workspace(tmp_path)
    release = ws.build(zip_=True)
    archive = release.zip_path
    assert archive is not None
    ready = archive_push.prepare_archive_push(
        str(archive), _archive_ns(archive)
    )
    update = replace(ready.verified.descriptor, app_version=_V1)
    ws.w("global_instruction.txt", "Second release")
    at_publish = threading.Event()
    save = ArtifactDescriptor.save_json
    swap = builder.swap_staging_dir

    def signal_after_swap(staging: Path, out: Path) -> Path | None:
        backup = swap(staging, out)
        at_publish.set()
        return backup

    @contextlib.contextmanager
    def signal_before_lock(*paths: Path | str) -> Iterator[None]:
        at_publish.set()
        with artifact_lock(*paths):
            yield

    monkeypatch.setattr(builder, "swap_staging_dir", signal_after_swap)
    monkeypatch.setattr(builder, "artifact_lock", signal_before_lock)
    rebuilds: list[concurrent.futures.Future[Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:

        def rebuild_then_save(self: ArtifactDescriptor, target: Path) -> None:
            rebuilds.append(pool.submit(ws.build, zip_=True))
            assert at_publish.wait(timeout=10)
            save(self, target)

        monkeypatch.setattr(ArtifactDescriptor, "save_json", rebuild_then_save)
        assert archive_push._persist_descriptor_update(ready, update) is None
    rebuilds[0].result()
    _assert_r2_final_state(
        archive, ready.verified.desc_path, ready.verified.descriptor.zip_sha256
    )


def test_concurrent_build_all_distributions_serializes_swap_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_distribution_workspace(tmp_path)
    out_root = tmp_path / "dist"
    role, events = threading.local(), []
    in_publish, allow_publish = threading.Event(), threading.Event()
    b_waiting = _signal_on_lock(monkeypatch, builder, role, "build_b")
    b_swapped = _make_recorder(monkeypatch, role, "build_b")(
        builder, "swap_staging_dir", "b_swap", events
    )
    orig_commit_zips = builder.commit_distribution_zips

    def _wrapped_commit(
        staged_items: Any,
        staged_zips: Any,
        dedupe_root: Path,
        prior_artifacts: set[str],
    ) -> None:
        if getattr(role, "name", "") == "build_a":
            in_publish.set()
            assert allow_publish.wait(timeout=5.0)
            orig_commit_zips(
                staged_items, staged_zips, dedupe_root, prior_artifacts
            )
            events.append("a_publish")
            return
        orig_commit_zips(
            staged_items, staged_zips, dedupe_root, prior_artifacts
        )

    monkeypatch.setattr(builder, "commit_distribution_zips", _wrapped_commit)
    _run_serialized_pair(
        role,
        (
            "build_a",
            lambda: builder.build_all(
                ws.core, ws.manifests, out_root, "prod", package_zip=True
            ),
        ),
        (
            "build_b",
            lambda: builder.build_all(
                ws.core, ws.manifests, out_root, "prod", package_zip=True
            ),
        ),
        first_paused=in_publish,
        release_first=allow_publish,
        second_waiting=b_waiting,
        second_entered=b_swapped,
        before_second=lambda: ws.w(
            "global_instruction.txt", "Release 2 for @@profile.display_name@@\n"
        ),
    )

    assert events == ["a_publish", "b_swap", "b_swap"]
    shared_zip = out_root / "profile_1.zip"
    actual_sha = hashlib.sha256(shared_zip.read_bytes()).hexdigest()
    desc = ArtifactDescriptor.load_json(artifact_descriptor_path(shared_zip))
    assert desc.zip_sha256 == actual_sha
    for dep in ("web", "api"):
        manifest = BuildManifest.load_json(
            out_root / "profile_1" / dep / BUILD_MANIFEST_FILENAME
        )
        assert manifest.bundle_sha256 == actual_sha
        assert "Release 2" in (
            out_root / "profile_1" / dep / "global_instruction.txt"
        ).read_text(encoding="utf-8")


def test_build_all_distributions_rolls_back_swapped_dirs_on_publish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_distribution_workspace(tmp_path)
    out_root = tmp_path / "dist"
    builder.build_all(ws.core, ws.manifests, out_root, "prod", package_zip=True)
    web_instruction = out_root / "profile_1" / "web" / "global_instruction.txt"
    r1_text = web_instruction.read_text(encoding="utf-8")
    r1_zip_sha = hashlib.sha256(
        (out_root / "profile_1.zip").read_bytes()
    ).hexdigest()

    ws.w("global_instruction.txt", "Broken R2 for @@profile.display_name@@\n")

    def _fail_commit(
        _staged_items: Any,
        _staged_zips: Any,
        _dedupe_root: Path,
        _prior_artifacts: set[str],
    ) -> None:
        raise RuntimeError("publish boom")

    monkeypatch.setattr(builder, "commit_distribution_zips", _fail_commit)
    with pytest.raises(RuntimeError, match="publish boom"):
        builder.build_all(
            ws.core, ws.manifests, out_root, "prod", package_zip=True
        )

    assert web_instruction.read_text(encoding="utf-8") == r1_text
    assert (
        hashlib.sha256((out_root / "profile_1.zip").read_bytes()).hexdigest()
        == r1_zip_sha
    )


def _write_env_config(
    root: Path,
    name: str,
    data: dict[str, Any],
    *,
    sibling_env_json: dict[str, Any] | None = None,
) -> Path:
    (root / ".git").mkdir(exist_ok=True)
    env_dir = root / "envs" / name
    env_dir.mkdir(parents=True, exist_ok=True)
    cfg = env_dir / "config.yaml"
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    if sibling_env_json is not None:
        (env_dir / "environment.json").write_text(
            json.dumps(sibling_env_json), encoding="utf-8"
        )
    return cfg


def _future_iso(minutes: int = 30) -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=minutes)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


class _StatefulCesAppsClient:
    """Fake ``Apps`` client simulating CES ImportApp metadata wipe and locks."""

    def __init__(
        self,
        *,
        app_name: str = _APP_NAME,
        display_name: str = "Stateful App",
        metadata: dict[str, str] | None = None,
        locked: bool = False,
        exists: bool = True,
        imported_user_meta: dict[str, str] | None = None,
        import_error: Exception | None = None,
        import_warnings: list[str] | None = None,
        update_error_after_import: Exception | None = None,
    ) -> None:
        self.creds = object()
        self.app_name = app_name
        self.display_name = display_name
        self.metadata: dict[str, str] = dict(metadata or {})
        self.locked = locked
        self.exists = exists
        self.etag = "e1"
        self.imported_user_meta: dict[str, str] = dict(imported_user_meta or {})
        self.import_error = import_error
        self.import_warnings: list[str] = list(import_warnings or [])
        self.update_error_after_import = update_error_after_import
        self.imported = False
        self.uploaded_zips: list[bytes] = []
        self.import_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.version_snapshots: list[dict[str, str]] = []
        self.events: list[str] = []
        self.client = SimpleNamespace(update_app=self._update_app)

    def get_app(self, app_name: str) -> ces_types.App:
        if not self.exists:
            raise NotFound(f"App {app_name} not found")
        return ces_types.App(
            name=app_name,
            display_name=self.display_name,
            metadata=dict(self.metadata),
            locked=self.locked,
            etag=self.etag,
        )

    def _update_app(
        self, *, request: ces_types.UpdateAppRequest
    ) -> ces_types.App:
        paths = list(request.update_mask.paths)
        self.update_calls.append(
            {
                "paths": paths,
                "metadata": (
                    dict(request.app.metadata) if "metadata" in paths else None
                ),
                "locked": (
                    bool(request.app.locked) if "locked" in paths else None
                ),
            }
        )
        self.events.append(f"update:{','.join(paths)}")
        if self.imported and self.update_error_after_import is not None:
            raise self.update_error_after_import
        if "metadata" in paths:
            self.metadata = dict(request.app.metadata)
        if "locked" in paths:
            self.locked = bool(request.app.locked)
        self.etag += "x"
        return self.get_app(request.app.name)

    def import_app(
        self,
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
        ignore_app_lock: bool = False,
    ) -> Any:
        self.uploaded_zips.append(app_content)
        self.import_calls.append(
            {
                "app_name": app_name,
                "conflict_strategy": conflict_strategy,
                "ignore_app_lock": ignore_app_lock,
            }
        )
        self.events.append("import_app")
        if self.import_error is not None:
            raise self.import_error
        if self.locked and not ignore_app_lock:
            raise FailedPrecondition("App is locked")
        # Real CES ImportApp wipes existing App.metadata and replaces with
        # whatever user metadata is embedded in the uploaded archive.
        self.metadata = dict(self.imported_user_meta)
        self.exists = True
        self.imported = True
        self.etag += "i"
        return SimpleNamespace(
            result=lambda: SimpleNamespace(
                name=app_name, warnings=list(self.import_warnings)
            )
        )

    def import_as_new_app(
        self,
        *,
        display_name: str | None = None,
        app_content: bytes = b"",
    ) -> Any:
        self.uploaded_zips.append(app_content)
        self.import_calls.append({"display_name": display_name})
        self.events.append("import_as_new_app")
        if self.import_error is not None:
            raise self.import_error
        if display_name:
            self.display_name = display_name
        self.metadata = dict(self.imported_user_meta)
        self.exists = True
        self.imported = True
        self.etag += "i"
        return SimpleNamespace(
            result=lambda: SimpleNamespace(
                name=self.app_name, warnings=list(self.import_warnings)
            )
        )

    def make_versions_cls(
        self, *, returned_display_name: str | None = None
    ) -> type[Any]:
        outer = self

        class _StatefulVersions:
            def __init__(self, *, app_name: str, creds: Any = None) -> None:
                self.app_name, self.creds = app_name, creds

            def create_version(
                self,
                *,
                display_name: str | None = None,
                description: str | None = None,
            ) -> Any:
                outer.events.append("create_version")
                outer.version_snapshots.append(dict(outer.metadata))
                return SimpleNamespace(
                    name=f"{self.app_name}/versions/v1",
                    display_name=returned_display_name or display_name,
                )

        return _StatefulVersions


def _make_qa_env_workspace(tmp_path: Path) -> tuple[Path, bytes, str]:
    app_dir = _make_plain_app(tmp_path)
    _write_env_config(
        tmp_path,
        "qa",
        {
            "gcp": {"project_id": "qa-proj", "location": "us"},
            "app_id": "qa-app",
            "app_dir": str(app_dir.relative_to(tmp_path)),
            "deployment_id": "dep-qa-web",
            "overrides": {"app.json": {"displayName": "Overridden QA"}},
        },
        sibling_env_json={"app": {"variableDeclarations": []}},
    )
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    qa_app = "projects/qa-proj/locations/us/apps/qa-app"
    return zip_path, raw_bytes, qa_app


def test_archive_push_env_resolves_target_and_ignores_auto_local_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, raw_bytes, qa_app = _make_qa_env_workspace(tmp_path)
    monkeypatch.chdir(tmp_path)
    client = RecordingAppsClient(imported_app_name=qa_app)
    dep_calls = _stub_deployments(monkeypatch)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(
        zip_path,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env="qa",
        overwrite=True,
    )
    assert app_mod.app_push(args) == qa_app
    assert client.uploaded_zips == [raw_bytes]
    assert client.calls == [_import_call(qa_app)]
    assert dep_calls == []
    assert args.app_dir is None
    assert args.env_file is None


def test_archive_push_cxas_env_auto_target_and_explicit_env_to_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, raw_bytes, qa_app = _make_qa_env_workspace(tmp_path)
    monkeypatch.chdir(tmp_path)

    # Active CXAS_ENV without explicit target resolves qa_app cleanly.
    monkeypatch.setenv(ENV_NAME_VAR, "qa")
    client_env = RecordingAppsClient(imported_app_name=qa_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_env)
    args_env = _archive_ns(
        zip_path, to=None, app_name=None, project_id=None, location=None
    )
    assert app_mod.app_push(args_env) == qa_app
    assert client_env.uploaded_zips == [raw_bytes]
    assert client_env.calls == [_import_call(qa_app, strategy=None)]

    # Explicit --env qa --to <override> lets --to win over env's app_id.
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    override_app = "projects/qa-proj/locations/us/apps/override-app"
    client_override = RecordingAppsClient(imported_app_name=override_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_override)
    args_override = _archive_ns(
        zip_path,
        to=override_app,
        app_name=None,
        project_id=None,
        location=None,
        env="qa",
    )
    assert app_mod.app_push(args_override) == override_app
    assert client_override.calls == [_import_call(override_app, strategy=None)]


def test_archive_push_env_rejects_cross_app_deployment_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_qa_env_workspace(tmp_path)
    monkeypatch.chdir(tmp_path)
    args = _archive_ns(
        zip_path,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env="qa",
        deployment=f"{_OTHER_APP_NAME}/deployments/web",
        create_version=True,
    )
    _assert_app_push_rejected_before_api(
        monkeypatch, capsys, args, "different app"
    )


def test_archive_push_protected_env_blocks_and_allows_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prod_app = "projects/prod-proj/locations/us/apps/prod-app"
    _write_env_config(
        tmp_path,
        "prod",
        {
            "protected": True,
            "gcp": {"project_id": "prod-proj", "location": "us"},
            "app_id": "prod-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)

    # Blocked before any API call without override.
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(
            _archive_ns(
                zip_path,
                to=None,
                project_id=None,
                location=None,
                env="prod",
            )
        )
    assert exc_info.value.code == 1
    assert "protected" in capsys.readouterr().err

    # Allowed with --allow-protected.
    client_flag = RecordingAppsClient(imported_app_name=prod_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_flag)
    assert (
        app_mod.app_push(
            _archive_ns(
                zip_path,
                to=None,
                project_id=None,
                location=None,
                env="prod",
                allow_protected=True,
            )
        )
        == prod_app
    )
    assert client_flag.uploaded_zips == [raw_bytes]

    # Allowed with CXAS_ALLOW_PROTECTED=1.
    monkeypatch.setenv(ENV_ALLOW_PROTECTED_VAR, "1")
    client_env = RecordingAppsClient(imported_app_name=prod_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_env)
    assert (
        app_mod.app_push(
            _archive_ns(
                zip_path,
                to=None,
                project_id=None,
                location=None,
                env="prod",
            )
        )
        == prod_app
    )
    assert client_env.uploaded_zips == [raw_bytes]


def test_archive_push_preserves_cxas_metadata_across_ces_wipe_without_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    pre_meta = {
        "cxas.workspace": json.dumps(
            {
                "owner": "alice@example.com",
                "branch": "feat/test",
                "source_env": "dev",
            }
        ),
        "cxas.expiry": json.dumps("2026-12-31T00:00:00Z"),
        "cxas.team": json.dumps("platform"),
        "cxas.parent": json.dumps(
            {"app_name": _OTHER_APP_NAME, "changelog_seq": 7}
        ),
        "cxas.last_push": json.dumps({"seq": 10, "by": "alice@example.com"}),
    }
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata=pre_meta,
        imported_user_meta={"user.tier": "gold"},
    )

    def _forbid_yaml(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("YAML loader must not be called")

    monkeypatch.setattr(yaml, "safe_load", _forbid_yaml)
    monkeypatch.setattr(yaml, "load", _forbid_yaml)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(zip_path, to=_APP_NAME, overwrite=True)
    assert app_mod.app_push(args) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.metadata["user.tier"] == "gold"
    for key in (
        "cxas.workspace",
        "cxas.expiry",
        "cxas.team",
        "cxas.parent",
        "cxas.last_push",
    ):
        assert key in client.metadata
    info = workspace_info_from_app(client.get_app(_APP_NAME))
    assert info.is_workspace is True
    assert info.owner == "alice@example.com"
    assert info.team == "platform"
    assert info.parent_app == _OTHER_APP_NAME


def test_archive_push_zero_update_app_calls_when_no_cxas_metadata_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={"user.env": "qa"},
        imported_user_meta={"user.env": "qa"},
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(zip_path, to=_APP_NAME)
    assert app_mod.app_push(args) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.update_calls == []


def test_archive_push_metadata_restore_failure_exits_and_skips_post_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={"cxas.team": json.dumps("core")},
        update_error_after_import=GoogleAPIError("metadata write failed"),
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    dep_calls = _stub_deployments(monkeypatch)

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
    assert "failed to restore cxas.* metadata" in out
    assert "metadata write failed" in out
    assert client.version_snapshots == []
    assert dep_calls == []


@pytest.mark.parametrize(
    ("metadata", "locked", "with_lock", "expected_err"),
    [
        pytest.param(
            {
                "cxas.lock": json.dumps(
                    {"by": "bob@example.com", "until": _future_iso()}
                )
            },
            True,
            True,
            "bob@example.com",
            id="foreign_lock_even_with_lock_and_overwrite",
        ),
        pytest.param(
            {},
            True,
            True,
            "natively locked outside cxas",
            id="untracked_native_console_lock",
        ),
    ],
)
def test_archive_push_blocks_foreign_and_untracked_native_locks_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: dict[str, str],
    locked: bool,
    with_lock: bool,
    expected_err: str,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME, metadata=metadata, locked=locked
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        with_lock=with_lock,
        overwrite=True,
        on_console_diff="overwrite",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)
    assert exc_info.value.code == 1
    assert expected_err in capsys.readouterr().err
    assert client.import_calls == []


@pytest.mark.parametrize(
    "via_env_locked", [False, True], ids=["cli_with_lock", "env_locked"]
)
def test_archive_push_with_lock_and_create_version_across_ces_wipe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    via_env_locked: bool,
) -> None:
    target_app = _APP_NAME
    if via_env_locked:
        _write_env_config(
            tmp_path,
            "locked_prod",
            {
                "locked": True,
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "app-123",
            },
        )
        monkeypatch.chdir(tmp_path)

    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(
        app_name=target_app,
        locked=True,
        metadata={
            "cxas.lock_policy": json.dumps("managed"),
            "cxas.workspace": json.dumps({"owner": "alice@example.com"}),
            "cxas.expiry": json.dumps("2026-12-31T00:00:00Z"),
            "cxas.last_push": json.dumps({"seq": 5, "by": "alice@example.com"}),
        },
        imported_user_meta={"user.keep": "yes"},
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    dep_calls = _stub_deployments(monkeypatch)

    recorded_baselines: list[str] = []

    def _real_style_record(
        app_name: str, *, store: Any, user: str
    ) -> dict[str, Any]:
        client.events.append("record_last_push")
        recorded_baselines.append(app_name)
        return store.set_last_push(42, by=user)

    monkeypatch.setattr(archive_push, "record_last_push", _real_style_record)

    args = _archive_ns(
        zip_path,
        to=None if via_env_locked else target_app,
        project_id=None if via_env_locked else "test-proj",
        location=None if via_env_locked else "us",
        env="locked_prod" if via_env_locked else None,
        with_lock=not via_env_locked,
        on_console_diff="overwrite",
        create_version=True,
        deployment="prod-web",
    )
    assert app_mod.app_push(args) == target_app

    # Snapshot captured by create_version keeps durable workspace/expiry keys
    # and excludes ephemeral lock, lock_policy, and last_push.
    assert len(client.version_snapshots) == 1
    snap = client.version_snapshots[0]
    assert snap["user.keep"] == "yes"
    assert "cxas.workspace" in snap
    assert "cxas.expiry" in snap
    assert "cxas.lock" not in snap
    assert "cxas.lock_policy" not in snap
    assert "cxas.last_push" not in snap

    # Deployment pinned, descriptor persisted, baseline recorded, app re-locked.
    assert dep_calls == [(target_app, "prod-web", _V1, _DEP_FULL)]
    assert ArtifactDescriptor.load_json(desc_path).app_version == _V1
    assert recorded_baselines == [target_app]
    assert client.events.index("create_version") < client.events.index(
        "record_last_push"
    )
    assert client.locked is True
    assert json.loads(client.metadata["cxas.lock_policy"]) == "managed"
    assert "cxas.lock" not in client.metadata
    assert json.loads(client.metadata["cxas.last_push"])["seq"] == 42


def test_archive_push_with_lock_relocks_on_import_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        locked=True,
        metadata={"cxas.lock_policy": json.dumps("managed")},
        import_error=GoogleAPIError("simulated CES failure"),
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        with_lock=True,
        on_console_diff="overwrite",
    )
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(args)
    assert exc_info.value.code == 1
    assert client.locked is True
    assert json.loads(client.metadata["cxas.lock_policy"]) == "managed"


def test_archive_push_preowned_native_lock_survives_wipe_and_relocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    owner_lock = {
        "by": "alice@example.com",
        "until": _future_iso(),
        "reason": "manual edit",
    }
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        locked=True,
        metadata={
            "cxas.lock": json.dumps(owner_lock),
            "cxas.team": json.dumps("core"),
        },
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        with_lock=False,
        on_console_diff="overwrite",
    )
    assert app_mod.app_push(args) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.locked is True
    assert json.loads(client.metadata["cxas.lock"]) == owner_lock
    assert json.loads(client.metadata["cxas.team"]) == "core"


@pytest.mark.parametrize(
    ("mode", "expect_exit", "expect_import", "expect_check"),
    [
        pytest.param("fail", True, False, True, id="fail_blocks"),
        pytest.param("warn", False, True, True, id="warn_uploads"),
        pytest.param("overwrite", False, True, False, id="overwrite_skips"),
    ],
)
def test_archive_push_on_console_diff_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    expect_exit: bool,
    expect_import: bool,
    expect_check: bool,
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={
            "cxas.last_push": json.dumps({"seq": 10, "by": "alice@example.com"})
        },
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    drift_calls: list[str] = []

    def _fake_check_drift(app_name: str, **_kw: Any) -> DriftReport:
        drift_calls.append(app_name)
        return DriftReport(
            app_name=app_name,
            has_baseline=True,
            baseline_seq=10,
            latest_seq=12,
            entries=[
                DriftEntry(
                    seq=12,
                    author="console@example.com",
                    action="UPDATE",
                    resource_type="AGENT",
                    resource=f"{app_name}/agents/root",
                    display_name="root",
                )
            ],
        )

    monkeypatch.setattr(app_mod, "check_drift", _fake_check_drift)
    args = _archive_ns(zip_path, to=_APP_NAME, on_console_diff=mode)

    if expect_exit:
        with pytest.raises(SystemExit) as exc_info:
            app_mod.app_push(args)
        assert exc_info.value.code == 1
        assert "Drift detected" in capsys.readouterr().err
    else:
        assert app_mod.app_push(args) == _APP_NAME
        err = capsys.readouterr().err
        if mode == "warn":
            assert "Drift detected" in err
        else:
            assert err == ""

    assert bool(drift_calls) is expect_check
    assert bool(client.import_calls) is expect_import


def test_archive_push_record_last_push_failure_warns_non_fatally_after_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(app_name=_APP_NAME)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())

    def _failing_record(*_a: Any, **_kw: Any) -> Any:
        client.events.append("record_last_push_fail")
        raise GoogleAPIError("changelog quota exceeded")

    monkeypatch.setattr(archive_push, "record_last_push", _failing_record)

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        create_version=True,
        on_console_diff="overwrite",
    )
    assert app_mod.app_push(args) == _APP_NAME
    err = capsys.readouterr().err
    assert "Could not record cxas.last_push baseline" in err
    assert "changelog quota exceeded" in err
    assert ArtifactDescriptor.load_json(desc_path).app_version == _V1
    assert client.events.index("create_version") < client.events.index(
        "record_last_push_fail"
    )


@pytest.mark.parametrize(
    ("env_cfg", "cli_overrides", "existing_target"),
    [
        pytest.param(
            (
                "locked_new",
                {
                    "locked": True,
                    "gcp": {"project_id": "test-proj", "location": "us"},
                },
            ),
            {
                "project_id": None,
                "location": None,
                "env": "locked_new",
                "with_lock": False,
            },
            None,
            id="new_app_env_locked",
        ),
        pytest.param(
            None,
            {"display_name": "Brand New Locked App", "with_lock": True},
            None,
            id="new_app_with_lock",
        ),
        pytest.param(
            None,
            {"with_lock": True},
            _APP_NAME,
            id="explicit_404_with_lock",
        ),
    ],
)
def test_archive_push_locks_newly_created_apps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_cfg: tuple[str, dict[str, Any]] | None,
    cli_overrides: dict[str, Any],
    existing_target: str | None,
) -> None:
    if env_cfg is not None:
        env_name, env_data = env_cfg
        _write_env_config(tmp_path, env_name, env_data)
        monkeypatch.chdir(tmp_path)

    zip_path, _, raw_bytes = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(app_name=_APP_NAME, exists=False)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    args = _archive_ns(
        zip_path, to=existing_target, app_name=None, **cli_overrides
    )

    assert app_mod.app_push(args) == _APP_NAME
    assert client.uploaded_zips == [raw_bytes]
    assert client.exists is True
    assert client.locked is True
    assert json.loads(client.metadata["cxas.lock_policy"]) == "managed"
    assert "cxas.lock" not in client.metadata


def test_archive_push_new_app_lock_failure_invokes_relock_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(app_name=_APP_NAME, exists=False)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)

    relock_calls: list[str] = []

    def _fail_update(self: AppMetadataStore, *_a: Any, **_kw: Any) -> Any:
        raise GoogleAPIError("transient metadata lock failure")

    def _record_relock(self: AppMetadataStore, *_a: Any, **_kw: Any) -> None:
        relock_calls.append(self.app_name)

    monkeypatch.setattr(AppMetadataStore, "update", _fail_update)
    monkeypatch.setattr(AppMetadataStore, "_relock_best_effort", _record_relock)

    args = _archive_ns(
        zip_path,
        to=None,
        app_name=None,
        display_name="New App",
        with_lock=True,
    )
    assert app_mod.app_push(args) == _APP_NAME
    assert relock_calls == [_APP_NAME]


def test_archive_push_create_version_warns_on_ces_deduplication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    client = _StatefulCesAppsClient(app_name=_APP_NAME)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)
    monkeypatch.setattr(
        archive_push,
        "Versions",
        client.make_versions_cls(returned_display_name="prior-v1"),
    )

    args = _archive_ns(
        zip_path,
        to=_APP_NAME,
        create_version=True,
        version_name="release-new",
        on_console_diff="overwrite",
    )
    assert app_mod.app_push(args) == _APP_NAME
    captured = capsys.readouterr()
    assert "CES deduplicated version creation" in captured.err
    assert "prior-v1" in captured.err
    assert "release-new" in captured.err
    assert (
        f"Created app version: {_V1} with display name prior-v1" in captured.out
    )


def test_archive_push_flag_validation_error_writes_to_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path, _, _ = _make_archive_pair(tmp_path)
    monkeypatch.setattr(app_mod, "Apps", _forbid_api_call)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(_archive_ns(zip_path, to=_APP_NAME, dry_run=True))
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: --dry-run cannot be used with --archive" in captured.err


@pytest.mark.parametrize(
    "stale_lock_value",
    [
        json.dumps({"by": "bob@example.com", "until": "2020-01-01T00:00:00Z"}),
        "{malformed-lock-json",
    ],
    ids=["expired_lock", "malformed_lock"],
)
def test_preserved_cxas_metadata_retains_existing_lock_entry_when_inactive(
    stale_lock_value: str,
) -> None:
    existing_meta = {
        "user.custom": "ignore-me",
        "cxas.lock": stale_lock_value,
        "cxas.team": json.dumps("platform"),
        "cxas.last_push": json.dumps({"seq": 7}),
        "cxas.lock_policy": json.dumps("managed"),
    }
    staged, stripped = preserved_cxas_metadata(
        existing_meta,
        active_lock=None,
        create_version=True,
        was_natively_locked=False,
    )
    assert stripped is True
    assert staged == {
        "cxas.lock": stale_lock_value,
        "cxas.team": json.dumps("platform"),
    }


def _make_archive_with_metadata(
    tmp_path: Path, name: str, metadata: dict[str, str]
) -> tuple[Path, dict[str, str]]:
    app_dir = tmp_path / f"src_{name}"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Pulled App", "metadata": metadata}),
        encoding="utf-8",
    )
    zip_path = tmp_path / f"{name}.zip"
    package_app_archive(app_dir, zip_path)
    return zip_path, metadata


def test_archive_push_strips_stale_cxas_metadata_imported_from_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive pushes must strip stale ``cxas.*`` metadata from the archive."""
    # 1. Stale foreign lock in archive pushed to unlocked target with workspace.
    stale_foreign_lock = {
        "cxas.lock": json.dumps(
            {"by": "bob@example.com", "until": _future_iso()}
        ),
        "user.env": "prod",
    }
    zip_locked, meta_locked = _make_archive_with_metadata(
        tmp_path, "pulled_locked", stale_foreign_lock
    )
    client_restore = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={"cxas.workspace": json.dumps({"owner": "alice@example.com"})},
        imported_user_meta=meta_locked,
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_restore)
    monkeypatch.setattr(
        archive_push,
        "record_last_push",
        lambda _app, *, store, user: store.set_last_push(11, by=user),
    )
    assert (
        app_mod.app_push(
            _archive_ns(
                zip_locked,
                to=_APP_NAME,
                overwrite=True,
                on_console_diff="overwrite",
            )
        )
        == _APP_NAME
    )
    assert "cxas.lock" not in client_restore.metadata
    assert "cxas.workspace" in client_restore.metadata
    assert client_restore.metadata["user.env"] == "prod"

    # 2. Stale workspace + expired expiry in archive pushed to clean prod app.
    stale_ws = {
        "cxas.workspace": json.dumps(
            {"owner": "dev@example.com", "branch": "feat/x"}
        ),
        "cxas.expiry": json.dumps("2020-01-01T00:00:00Z"),
        "user.env": "prod",
    }
    zip_ws, meta_ws = _make_archive_with_metadata(
        tmp_path, "pulled_ws", stale_ws
    )
    client_clean = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={"user.tier": "prod"},
        imported_user_meta=meta_ws,
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_clean)
    assert (
        app_mod.app_push(
            _archive_ns(
                zip_ws,
                to=_APP_NAME,
                overwrite=True,
                on_console_diff="overwrite",
            )
        )
        == _APP_NAME
    )
    assert (
        workspace_info_from_app(client_clean.get_app(_APP_NAME)).is_workspace
        is False
    )
    assert "cxas.workspace" not in client_clean.metadata
    assert "cxas.expiry" not in client_clean.metadata

    # 3. Stale workspace in archive pushed with --create-version when server
    #    only has volatile cxas.last_push.
    client_cv = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={
            "cxas.last_push": json.dumps({"seq": 5, "by": "alice@example.com"})
        },
        imported_user_meta=meta_ws,
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_cv)
    monkeypatch.setattr(archive_push, "Versions", client_cv.make_versions_cls())
    assert (
        app_mod.app_push(
            _archive_ns(
                zip_ws,
                to=_APP_NAME,
                create_version=True,
                on_console_diff="overwrite",
            )
        )
        == _APP_NAME
    )
    assert len(client_cv.version_snapshots) == 1
    assert "cxas.workspace" not in client_cv.version_snapshots[0]
    assert "cxas.expiry" not in client_cv.version_snapshots[0]

    # 4. Stale foreign lock in archive imported as a brand-new app.
    client_new = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        exists=False,
        imported_user_meta=meta_locked,
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_new)
    assert (
        app_mod.app_push(
            _archive_ns(
                zip_locked,
                to=None,
                display_name="New App",
                on_console_diff="overwrite",
            )
        )
        == _APP_NAME
    )
    assert "cxas.lock" not in client_new.metadata
    assert "cxas.last_push" in client_new.metadata


def test_load_verified_archive_serializes_with_concurrent_build_out_dir_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load_verified_archive locks the build out_dir to prevent torn reads."""
    ws = make_build_workspace(tmp_path)
    ws.w("global_instruction.txt", "Release 1 for @@profile.display_name@@\n")
    out_dir = tmp_path / "dist" / "profile_1" / "voice-telephony"

    r1 = builder.build_app(
        ws.core,
        ws.manifests,
        "profile_1",
        "VOICE_TELEPHONY",
        "prod",
        out_dir,
        package_zip=True,
    )
    assert r1.zip_path is not None
    zip_path = r1.zip_path

    ws.w("global_instruction.txt", "Release 2 for @@profile.display_name@@\n")

    desc_loaded = threading.Event()
    commit_entered = threading.Event()
    swap_done = threading.Event()
    orig_load_json = ArtifactDescriptor.load_json
    orig_commit = builder._commit_staged_targets

    def _pause_after_desc_load(path: Path) -> ArtifactDescriptor:
        desc = orig_load_json(path)
        desc_loaded.set()
        assert commit_entered.wait(timeout=5.0)
        swap_done.wait(timeout=0.3)
        return desc

    def _signal_commit(
        staged_items: Any,
        swapped: Any,
        dedupe_root: Path | None,
        staged_zips: Any,
    ) -> None:
        commit_entered.set()
        orig_commit(staged_items, swapped, dedupe_root, staged_zips)

    monkeypatch.setattr(
        ArtifactDescriptor, "load_json", staticmethod(_pause_after_desc_load)
    )
    monkeypatch.setattr(builder, "_commit_staged_targets", _signal_commit)

    def _run_concurrent_build() -> None:
        try:
            assert desc_loaded.wait(timeout=5.0)
            builder.build_app(
                ws.core,
                ws.manifests,
                "profile_1",
                "VOICE_TELEPHONY",
                "prod",
                out_dir,
                package_zip=True,
            )
        finally:
            swap_done.set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_run_concurrent_build)
        verified = archive_verify.load_verified_archive(str(zip_path))
        fut.result(timeout=5.0)

    assert (
        hashlib.sha256(verified.app_content).hexdigest()
        == verified.descriptor.zip_sha256
    )


def test_load_verified_archive_dangling_descriptor_symlink_does_not_create_dirs(
    tmp_path: Path,
) -> None:
    """A dangling descriptor symlink fails fast without creating directories."""
    zip_path = tmp_path / "app.zip"
    zip_path.write_bytes(
        _make_zip_bytes({"agent/app.yaml": "displayName: x\n"})
    )

    ghost_dir = tmp_path / "missing_parent" / "nested"
    desc_path = artifact_descriptor_path(zip_path)
    desc_path.symlink_to(ghost_dir / "target.artifact.json")

    assert not ghost_dir.exists()
    with pytest.raises(
        FileNotFoundError, match="Artifact descriptor not found"
    ):
        archive_verify.load_verified_archive(str(zip_path))
    assert not ghost_dir.exists()


def test_dispatch_archive_push_corrupt_deflate_entry_exits_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Corrupt DEFLATE payload with valid SHA-256 exits 1 instead of crashing."""
    raw = bytearray(
        _make_zip_bytes({"agent/app.yaml": "displayName: test\n" * 20})
    )
    payload_offset = 30 + len("agent/app.yaml")
    raw[payload_offset] ^= 0xFF
    raw[payload_offset + 1] ^= 0xFF

    zip_path = tmp_path / "corrupt.zip"
    zip_bytes = bytes(raw)
    zip_path.write_bytes(zip_bytes)
    ArtifactDescriptor(
        zip_sha256=hashlib.sha256(zip_bytes).hexdigest()
    ).save_json(artifact_descriptor_path(zip_path))

    with pytest.raises(SystemExit) as exc_info:
        archive_push.dispatch_archive_push(_archive_ns(zip_path, to=None))
    assert exc_info.value.code == 1
    assert "contains an unreadable entry" in capsys.readouterr().out


def test_archive_push_import_warnings_restore_metadata_and_native_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ImportApp warnings restore cxas.* metadata and native lock cleanly."""
    zip_path, desc_path, _ = _make_archive_pair(tmp_path)
    pre_meta = {
        "cxas.lock_policy": json.dumps("managed"),
        "cxas.workspace": json.dumps({"owner": "alice@example.com"}),
        "cxas.expiry": json.dumps("2026-12-31T00:00:00Z"),
        "cxas.last_push": json.dumps({"seq": 5, "by": "alice@example.com"}),
    }
    client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        locked=True,
        metadata=pre_meta,
        imported_user_meta={"user.keep": "yes"},
        import_warnings=["tool bad_tool failed validation"],
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)
    monkeypatch.setattr(archive_push, "Versions", client.make_versions_cls())
    dep_calls = _stub_deployments(monkeypatch)
    baseline_calls: list[str] = []
    monkeypatch.setattr(
        archive_push,
        "record_last_push",
        lambda app, **_kw: baseline_calls.append(app),
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(SystemExit) as exc_info,
    ):
        app_mod.app_push(
            _archive_ns(
                zip_path,
                to=_APP_NAME,
                with_lock=True,
                on_console_diff="overwrite",
                create_version=True,
                deployment="prod-web",
            )
        )

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "tool bad_tool failed validation" in err
    assert "Lock ownership changed" not in caplog.text
    assert client.locked is True
    assert json.loads(client.metadata["cxas.lock_policy"]) == "managed"
    assert "cxas.lock" not in client.metadata
    assert json.loads(client.metadata["cxas.workspace"]) == {
        "owner": "alice@example.com"
    }
    assert json.loads(client.metadata["cxas.expiry"]) == "2026-12-31T00:00:00Z"
    assert json.loads(client.metadata["cxas.last_push"])["seq"] == 5
    assert client.metadata["user.keep"] == "yes"
    assert client.version_snapshots == []
    assert dep_calls == []
    assert baseline_calls == []
    assert ArtifactDescriptor.load_json(desc_path).app_version is None


def test_archive_push_import_warnings_restore_unlocked_and_strip_stale_meta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Warnings preserve unlocked cxas.* metadata and strip stale archive keys."""
    baseline_calls: list[str] = []
    lock_new_calls: list[str] = []
    monkeypatch.setattr(
        archive_push,
        "record_last_push",
        lambda app, **_kw: baseline_calls.append(app),
    )
    monkeypatch.setattr(
        archive_push,
        "lock_new_app",
        lambda _apps, app, _caller: lock_new_calls.append(app),
    )

    # 1. Unlocked existing app retains workspace/expiry/last_push on warnings.
    zip_plain, _, _ = _make_archive_pair(tmp_path)
    unlocked_client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        locked=False,
        metadata={
            "cxas.workspace": json.dumps({"owner": "alice@example.com"}),
            "cxas.expiry": json.dumps("2026-12-31T00:00:00Z"),
            "cxas.last_push": json.dumps({"seq": 9, "by": "alice@example.com"}),
        },
        import_warnings=["agent root failed validation"],
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: unlocked_client)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(
            _archive_ns(zip_plain, to=_APP_NAME, on_console_diff="overwrite")
        )
    assert exc_info.value.code == 1
    assert "agent root failed validation" in capsys.readouterr().err
    assert unlocked_client.locked is False
    assert json.loads(unlocked_client.metadata["cxas.last_push"])["seq"] == 9
    assert "cxas.workspace" in unlocked_client.metadata
    assert "cxas.expiry" in unlocked_client.metadata

    # 2. Archive containing stale cxas.* keys on clean existing app & new app.
    stale_meta = {
        "cxas.lock": json.dumps(
            {"by": "bob@example.com", "until": _future_iso()}
        ),
        "cxas.workspace": json.dumps({"owner": "dev@example.com"}),
        "user.env": "prod",
    }
    zip_stale, meta_stale = _make_archive_with_metadata(
        tmp_path, "warn_stale", stale_meta
    )
    clean_client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        metadata={"user.tier": "prod"},
        imported_user_meta=meta_stale,
        import_warnings=["guardrail bad_gr rejected"],
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: clean_client)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(
            _archive_ns(zip_stale, to=_APP_NAME, on_console_diff="overwrite")
        )
    assert exc_info.value.code == 1
    assert "guardrail bad_gr rejected" in capsys.readouterr().err
    assert "cxas.lock" not in clean_client.metadata
    assert "cxas.workspace" not in clean_client.metadata
    assert clean_client.metadata["user.env"] == "prod"

    new_client = _StatefulCesAppsClient(
        app_name=_APP_NAME,
        exists=False,
        imported_user_meta=meta_stale,
        import_warnings=["guardrail bad_gr rejected"],
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: new_client)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(
            _archive_ns(
                zip_stale,
                to=None,
                display_name="New Warn App",
                with_lock=True,
                on_console_diff="overwrite",
            )
        )
    assert exc_info.value.code == 1
    assert "guardrail bad_gr rejected" in capsys.readouterr().err
    assert "cxas.lock" not in new_client.metadata
    assert "cxas.workspace" not in new_client.metadata
    assert new_client.locked is False
    assert baseline_calls == []
    assert lock_new_calls == []


def _write_distributions_env(
    root: Path,
    *,
    env_name: str = "prod",
    env_gcp: dict[str, str] | None = None,
    distributions: dict[str, Any] | None = None,
    gecx_config: dict[str, Any] | None = None,
) -> None:
    cfg: dict[str, Any] = {
        "namespace": "acme-prod",
        "distributions": distributions
        or {
            "brand_a": {
                "app_id": "${namespace}-brand-a",
                "gcp": {"project_id": "dist-proj", "location": "eu"},
                "manifests": ["manifests/profiles/brand_a/identity.yaml"],
                "deployments": {
                    "web": {
                        "deployment_id": "dep-web",
                        "channel": "WEB",
                        "modality": "TEXT",
                    }
                },
            },
            "brand_full": {
                "app_id": "projects/full-proj/locations/asia/apps/full-app",
                "manifests": ["manifests/profiles/brand_full/identity.yaml"],
                "deployments": {
                    "web": {
                        "deployment_id": "dep-web",
                        "channel": "WEB",
                        "modality": "TEXT",
                    }
                },
            },
        },
    }
    if env_gcp is not None:
        cfg["gcp"] = env_gcp
    _write_env_config(root, env_name, cfg)
    if gecx_config is not None:
        (root / "gecx-config.json").write_text(
            json.dumps(gecx_config), encoding="utf-8"
        )


def _make_member_archive(
    tmp_path: Path,
    name: str,
    *,
    member: MemberSpec | None,
) -> tuple[Path, bytes]:
    zip_bytes = _make_zip_bytes(
        {"agent/app.yaml": f"displayName: {name}\ncountry: NO\n"}
    )
    zip_path = tmp_path / f"{name}.zip"
    zip_path.write_bytes(zip_bytes)
    ArtifactDescriptor(
        member=member,
        zip_sha256=hashlib.sha256(zip_bytes).hexdigest(),
    ).save_json(artifact_descriptor_path(zip_path))
    return zip_path, zip_bytes


def test_archive_push_env_distributions_resolves_target_and_ignores_gecx_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--env with distributions: resolves profile target and ignores gecx-config."""
    _write_distributions_env(
        tmp_path,
        env_gcp={"project_id": "env-proj", "location": "us"},
        gecx_config={
            "gcp_project_id": "gecx-proj",
            "location": "us-west1",
            "deployed_app_id": "hijack-app",
        },
    )
    monkeypatch.chdir(tmp_path)

    # 1. dist.gcp overrides env.gcp and ignores gecx-config deployed_app_id.
    zip_a, raw_a = _make_member_archive(
        tmp_path,
        "brand_a",
        member=MemberSpec(profile_id="brand_a", environment="prod"),
    )
    expected_a = "projects/dist-proj/locations/eu/apps/acme-prod-brand-a"
    init_calls: list[tuple[str | None, str | None]] = []
    client_a = RecordingAppsClient(imported_app_name=expected_a)

    def _capture_apps(
        project_id: str | None = None, location: str | None = None
    ) -> RecordingAppsClient:
        init_calls.append((project_id, location))
        return client_a

    monkeypatch.setattr(app_mod, "Apps", _capture_apps)
    args_a = _archive_ns(
        zip_a,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env="prod",
    )
    assert app_mod.app_push(args_a) == expected_a
    assert init_calls == [("dist-proj", "eu")]
    assert client_a.uploaded_zips == [raw_a]
    assert client_a.calls == [_import_call(expected_a, strategy=None)]
    assert (args_a.project_id, args_a.location) == ("dist-proj", "eu")

    # 2. Full projects/... dist.app_id resolves directly.
    zip_full, _ = _make_member_archive(
        tmp_path,
        "brand_full",
        member=MemberSpec(profile_id="brand_full", environment="prod"),
    )
    expected_full = "projects/full-proj/locations/asia/apps/full-app"
    full_inits: list[tuple[str | None, str | None]] = []
    client_full = RecordingAppsClient(imported_app_name=expected_full)

    def _capture_full(
        project_id: str | None = None, location: str | None = None
    ) -> RecordingAppsClient:
        full_inits.append((project_id, location))
        return client_full

    monkeypatch.setattr(app_mod, "Apps", _capture_full)
    args_full = _archive_ns(
        zip_full,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env="prod",
    )
    assert app_mod.app_push(args_full) == expected_full
    assert full_inits == [("full-proj", "asia")]
    assert client_full.calls == [_import_call(expected_full, strategy=None)]

    # 3. Explicit --to overrides distributions lookup even without member.
    zip_plain, _ = _make_member_archive(tmp_path, "plain", member=None)
    override_app = "projects/override-proj/locations/us/apps/manual"
    client_ovr = RecordingAppsClient(imported_app_name=override_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client_ovr)
    args_ovr = _archive_ns(
        zip_plain,
        to=override_app,
        app_name=None,
        project_id=None,
        location=None,
        env="prod",
    )
    assert app_mod.app_push(args_ovr) == override_app
    assert client_ovr.calls == [_import_call(override_app, strategy=None)]


@pytest.mark.parametrize(
    ("member", "env_gcp", "dist_gcp", "deployment", "expected_fragment"),
    [
        pytest.param(
            None,
            {"project_id": "env-proj", "location": "us"},
            None,
            None,
            "no build 'member' metadata",
            id="missing_member",
        ),
        pytest.param(
            MemberSpec(profile_id="brand_a", environment="staging"),
            {"project_id": "env-proj", "location": "us"},
            None,
            None,
            "built for environment 'staging', not --env 'prod'",
            id="mismatched_environment",
        ),
        pytest.param(
            MemberSpec(profile_id="unknown_brand", environment="prod"),
            {"project_id": "env-proj", "location": "us"},
            None,
            None,
            "Profile 'unknown_brand'",
            id="unknown_profile_id",
        ),
        pytest.param(
            MemberSpec(profile_id="brand_a", environment="prod"),
            None,
            None,
            None,
            "missing gcp project_id or location",
            id="missing_gcp_does_not_fallback_to_gecx_config",
        ),
        pytest.param(
            MemberSpec(profile_id="brand_a", environment="prod"),
            {"project_id": "env-proj", "location": "us"},
            {"project_id": "dist-proj", "location": "eu"},
            f"{_OTHER_APP_NAME}/deployments/web",
            "different app",
            id="deployment_validated_against_resolved_distribution",
        ),
    ],
)
def test_archive_push_env_distributions_fails_closed_before_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    member: MemberSpec | None,
    env_gcp: dict[str, str] | None,
    dist_gcp: dict[str, str] | None,
    deployment: str | None,
    expected_fragment: str,
) -> None:
    dist_entry: dict[str, Any] = {
        "app_id": "${namespace}-brand-a",
        "manifests": ["manifests/profiles/brand_a/identity.yaml"],
        "deployments": {
            "web": {
                "deployment_id": "dep-web",
                "channel": "WEB",
                "modality": "TEXT",
            }
        },
    }
    if dist_gcp is not None:
        dist_entry["gcp"] = dist_gcp
    _write_distributions_env(
        tmp_path,
        env_gcp=env_gcp,
        distributions={"brand_a": dist_entry},
        gecx_config={
            "gcp_project_id": "gecx-proj",
            "location": "us",
            "deployed_app_id": "gecx-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    zip_path, _ = _make_member_archive(tmp_path, "dist_fail", member=member)
    args = _archive_ns(
        zip_path,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env="prod",
        deployment=deployment,
        create_version=deployment is not None,
    )
    _assert_app_push_rejected_before_api(
        monkeypatch, capsys, args, expected_fragment
    )


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root 0o711 grandparent permission test",
)
def test_standalone_and_deduped_archives_do_not_lock_grandparent_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone and build_all deduped ZIPs succeed under 0o711 grandparent."""
    # 1. Standalone packaged archive under a traverse-only 0o711 grandparent.
    locked_root = tmp_path / "traverse_only"
    archive_dir = locked_root / "artifacts"
    archive_dir.mkdir(parents=True)
    app_dir = _make_plain_app(tmp_path)
    zip_path = package_app_archive(app_dir, archive_dir / "release.zip")

    # 2. build_all deduplicated ZIP under a traverse-only 0o711 grandparent.
    ws = make_distribution_workspace(tmp_path)
    dedupe_parent = tmp_path / "dedupe_traverse_only"
    dedupe_out = dedupe_parent / "dist"
    builder.build_all(
        ws.core, ws.manifests, dedupe_out, "prod", package_zip=True
    )
    deduped_zip = dedupe_out / "profile_1.zip"
    assert deduped_zip.is_file()

    client = _stub_versions_client(monkeypatch)
    os.chmod(locked_root, 0o711)
    os.chmod(dedupe_parent, 0o711)
    try:
        for zpath in (zip_path, deduped_zip):
            args = _archive_ns(zpath, to=_APP_NAME, create_version=True)
            assert _prepare_and_push_archive(zpath, client, args) == _APP_NAME
            assert (
                ArtifactDescriptor.load_json(
                    artifact_descriptor_path(zpath)
                ).app_version
                == _V1
            )
    finally:
        os.chmod(locked_root, 0o755)
        os.chmod(dedupe_parent, 0o755)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX sibling-lock fallback test",
)
def test_fallback_sibling_lock_only_locks_grandparent_for_build_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback lock creates .<dir>.lock outside archive dir only for build dirs."""
    real_fcntl = artifact_lock_mod._fcntl
    assert real_fcntl is not None

    def _flock(fd: int, op: int) -> None:
        if op == real_fcntl.LOCK_EX and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        real_fcntl.flock(fd, op)

    # 1. Standalone packaged archive creates no lock file outside its dir.
    standalone_parent = tmp_path / "standalone_parent"
    standalone_dir = standalone_parent / "artifacts"
    standalone_dir.mkdir(parents=True)
    standalone_zip = package_app_archive(
        _make_plain_app(tmp_path), standalone_dir / "pkg.zip"
    )

    # 2. build_all deduplicated ZIP creates no lock file outside out_root.
    dist_ws_dir = tmp_path / "dist_ws"
    dist_ws_dir.mkdir()
    ws_dist = make_distribution_workspace(dist_ws_dir)
    dedupe_parent = tmp_path / "dedupe_parent"
    dedupe_root = dedupe_parent / "dist"
    builder.build_all(
        ws_dist.core, ws_dist.manifests, dedupe_root, "prod", package_zip=True
    )
    deduped_zip = dedupe_root / "profile_1.zip"

    # 3. Single-target cxas build output dir WITH .cxas-build-output DOES lock
    #    the output dir (creating .<out_dir>.lock in its parent).
    single_ws_dir = tmp_path / "single_ws"
    single_ws_dir.mkdir()
    ws_single = make_build_workspace(single_ws_dir)
    single_out = tmp_path / "single_parent" / "web_out"
    report = builder.build_app(
        ws_single.core,
        ws_single.manifests,
        "profile_1",
        "VOICE_TELEPHONY",
        "prod",
        single_out,
        package_zip=True,
    )
    assert report.zip_path is not None

    monkeypatch.setattr(
        artifact_lock_mod,
        "_fcntl",
        SimpleNamespace(
            LOCK_EX=real_fcntl.LOCK_EX,
            LOCK_UN=real_fcntl.LOCK_UN,
            flock=_flock,
        ),
    )

    archive_verify.load_verified_archive(str(standalone_zip))
    assert not (standalone_parent / f".{standalone_dir.name}.lock").exists()

    archive_verify.load_verified_archive(str(deduped_zip))
    assert not (dedupe_parent / f".{dedupe_root.name}.lock").exists()

    archive_verify.load_verified_archive(str(report.zip_path))
    assert (single_out.parent / f".{single_out.name}.lock").is_file()


def test_archive_push_catches_artifact_lock_runtime_error_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """RuntimeError from artifact_lock exits 1 cleanly on load and persist."""
    zip_path, _, _ = _make_archive_pair(tmp_path)

    @contextlib.contextmanager
    def _fail_lock(*_paths: Path | str) -> Iterator[None]:
        raise RuntimeError("simulated lock backend unavailable")
        yield

    # 1. Lock RuntimeError during load_verified_archive.
    with monkeypatch.context() as mp:
        mp.setattr(archive_verify, "artifact_lock", _fail_lock)
        with pytest.raises(SystemExit) as exc_info:
            app_mod.app_push(_archive_ns(zip_path, to=_APP_NAME))
    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Failed to push app:" in out
    assert "simulated lock backend unavailable" in out

    # 2. Lock RuntimeError during _persist_descriptor_update after version.
    monkeypatch.setattr(archive_push, "artifact_lock", _fail_lock)
    client = _stub_versions_client(monkeypatch)
    _stub_resolve_app_args(monkeypatch, client)
    with pytest.raises(SystemExit) as exc_info:
        app_mod.app_push(
            _archive_ns(
                zip_path,
                to=_APP_NAME,
                create_version=True,
                on_console_diff="overwrite",
            )
        )
    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "failed to update" in out
    assert "simulated lock backend unavailable" in out


def _write_local_and_folder_dist_envs(root: Path) -> None:
    """Write folder ``prod``/``staging`` and local ``dev.local`` dist envs."""
    for rel_path, ns in (
        ("envs/prod/config.yaml", "acme-prod"),
        ("envs/staging/config.yaml", "acme-staging"),
        ("envs/.local/dev.local.yaml", "acme-dev"),
    ):
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        cfg = {
            "namespace": ns,
            "gcp": {"project_id": "env-proj", "location": "us"},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-profile-1",
                    "gcp": {"project_id": "dist-proj", "location": "eu"},
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "web": {
                            "deployment_id": "dep-web",
                            "channel": "WEB",
                            "modality": "TEXT",
                        }
                    },
                }
            },
        }
        target.write_text(
            yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8"
        )


@pytest.mark.parametrize(
    ("env_ref", "expected_canonical", "expected_app"),
    [
        pytest.param(
            "dev",
            "dev.local",
            "projects/dist-proj/locations/eu/apps/acme-dev-profile-1",
            id="local_sandbox_dev_local",
        ),
        pytest.param(
            "envs/prod/config.yaml",
            "prod",
            "projects/dist-proj/locations/eu/apps/acme-prod-profile-1",
            id="explicit_config_path",
        ),
    ],
)
def test_archive_push_env_distributions_matches_local_and_explicit_path_envs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env_ref: str,
    expected_canonical: str,
    expected_app: str,
) -> None:
    """Build+push matches canonical env names and legacy raw env refs."""
    ws = make_distribution_workspace(tmp_path)
    _write_local_and_folder_dist_envs(tmp_path)
    monkeypatch.chdir(tmp_path)

    # 1. Freshly built archive carries canonical resolved_env.name and pushes.
    out_root = tmp_path / "dist_out"
    reports = builder.build_all(
        ws.core, ws.manifests, out_root, env_ref, package_zip=True
    )
    assert reports
    assert all(r.environment == expected_canonical for r in reports)
    zip_path = reports[0].zip_path
    assert zip_path is not None
    desc_path = artifact_descriptor_path(zip_path)
    desc = ArtifactDescriptor.load_json(desc_path)
    assert desc.member is not None
    assert desc.member.environment == expected_canonical

    client = RecordingAppsClient(imported_app_name=expected_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: client)
    args = _archive_ns(
        zip_path,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env=env_ref,
    )
    assert app_mod.app_push(args) == expected_app
    assert client.calls == [_import_call(expected_app, strategy=None)]

    # 2. Pre-existing descriptor storing raw --env ref still resolves via
    #    source_path comparison.
    legacy_zip, _ = _make_member_archive(
        tmp_path,
        f"legacy_{expected_canonical}",
        member=MemberSpec(profile_id="profile_1", environment=env_ref),
    )
    legacy_client = RecordingAppsClient(imported_app_name=expected_app)
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: legacy_client)
    legacy_args = _archive_ns(
        legacy_zip,
        to=None,
        app_name=None,
        project_id=None,
        location=None,
        env=env_ref,
    )
    assert app_mod.app_push(legacy_args) == expected_app
    assert legacy_client.calls == [_import_call(expected_app, strategy=None)]

    # 3. Genuinely mismatched envs (both another real env and unknown) fail.
    for wrong_env in ("staging", "nonexistent_env"):
        bad_zip, _ = _make_member_archive(
            tmp_path,
            f"bad_{wrong_env}",
            member=MemberSpec(profile_id="profile_1", environment=wrong_env),
        )
        bad_args = _archive_ns(
            bad_zip,
            to=None,
            app_name=None,
            project_id=None,
            location=None,
            env=env_ref,
        )
        _assert_app_push_rejected_before_api(
            monkeypatch,
            capsys,
            bad_args,
            f"built for environment '{wrong_env}', not --env '{expected_canonical}'",
        )


@pytest.mark.parametrize(
    ("env_gcp", "expected_init"),
    [
        pytest.param(
            {"project_id": "env-proj", "location": "us"},
            ("env-proj", "us"),
            id="matching_env_and_gecx_gcp",
        ),
        pytest.param(
            None,
            ("gecx-proj", "us-west1"),
            id="env_without_top_level_gcp",
        ),
    ],
)
def test_archive_push_display_name_on_distributions_env_ignores_gecx_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_gcp: dict[str, str] | None,
    expected_init: tuple[str, str],
) -> None:
    """--display-name without --to/--app-name creates a new app, never overwriting gecx-config."""
    gecx_proj, gecx_loc = expected_init
    _write_distributions_env(
        tmp_path,
        env_gcp=env_gcp,
        gecx_config={
            "gcp_project_id": gecx_proj,
            "location": gecx_loc,
            "deployed_app_id": "gecx-existing-app",
        },
    )
    monkeypatch.chdir(tmp_path)

    zip_path, raw_bytes = _make_member_archive(
        tmp_path,
        "scratch_brand",
        member=MemberSpec(profile_id="brand_a", environment="prod"),
    )
    created_app = f"projects/{gecx_proj}/locations/{gecx_loc}/apps/new-scratch"
    init_calls: list[tuple[str | None, str | None]] = []
    client = RecordingAppsClient(imported_app_name=created_app)

    def _capture_apps(
        project_id: str | None = None, location: str | None = None
    ) -> RecordingAppsClient:
        init_calls.append((project_id, location))
        return client

    monkeypatch.setattr(app_mod, "Apps", _capture_apps)
    args = _archive_ns(
        zip_path,
        to=None,
        app_name=None,
        display_name="Scratch Copy",
        project_id=None,
        location=None,
        env="prod",
    )
    assert app_mod.app_push(args) == created_app
    assert init_calls == [expected_init]
    assert client.uploaded_zips == [raw_bytes]
    assert client.calls == [
        ("import_as_new_app", {"display_name": "Scratch Copy"})
    ]
    assert all(method != "import_app" for method, _ in client.calls)


def _ms(
    ch: str | None = None, dep: str | None = None, env: str = "prod"
) -> Any:
    kw = {"profile_id": "brand_a", "environment": env, "channel": ch}
    return MemberSpec(**kw, deployment_id=dep)


def _sns(zp: Path, **kw: Any) -> argparse.Namespace:
    d = {"to": None, "app_name": None, "project_id": None, "location": None}
    kw2 = d | {"env": "dev", "sync_deployments": True} | kw
    return _archive_ns(zp, **kw2)


def test_check_member_deployment_match_allows_and_rejects() -> None:
    full = f"{_APP_NAME}/deployments/dep-v"
    bad = f"{_APP_NAME}/deployments/dep-c"
    ok = (
        (_ms("VOICE_TELEPHONY", "dep-v"), "dep-v"),
        (_ms("VOICE_TELEPHONY", "dep-v"), full),
        (_ms("VOICE_TELEPHONY", full), "dep-v"),
        (_ms(), "dep-any"),
        (None, "dep-any"),
        (_ms(dep="dep-v"), None),
    )
    for m, dep in ok:
        archive_verify.check_member_deployment_match(m, dep)
    bads = (
        ("VOICE_TELEPHONY", "dep-c"),
        ("VOICE_TELEPHONY", bad),
        (None, "dep-c"),
    )
    for ch, dep in bads:
        with pytest.raises(ValueError, match="dep-v") as exc:
            archive_verify.check_member_deployment_match(_ms(ch, "dep-v"), dep)
        msg = str(exc.value)
        assert "brand_a" in msg
        assert "dep-c" in msg
        assert (ch in msg) if ch is not None else ("channel" not in msg)


def test_push_archive_member_deployment_allowed_and_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    full = f"{_APP_NAME}/deployments/dep-v"
    ok = (
        (_ms("VOICE_TELEPHONY", "dep-v"), "dep-v", "dep-v"),
        (_ms("VOICE_TELEPHONY", "dep-v"), full, "dep-v"),
        (_ms(), "dep-any", "dep-any"),
        (None, "dep-any", "dep-any"),
    )
    for i, (m, dep_arg, exp_id) in enumerate(ok):
        d = tmp_path / f"ok{i}"
        d.mkdir()
        zp, raw = _make_member_archive(d, "m", member=m)
        cli = _stub_versions_client(monkeypatch)
        deps = _stub_deployments(monkeypatch)
        _stub_resolve_app_args(monkeypatch, cli)
        kw = {"to": _APP_NAME, "overwrite": True, "create_version": True}
        args = _archive_ns(zp, deployment=dep_arg, **kw)
        assert (app_mod.app_push(args), cli.uploaded_zips) == (_APP_NAME, [raw])
        exp = (_APP_NAME, exp_id, _V1, f"{_APP_NAME}/deployments/{exp_id}")
        assert deps == [exp]
    bad_f = f"{_APP_NAME}/deployments/dep-c"
    bads = (("dep-c", _APP_NAME), ("dep-c", _DISP), (bad_f, _APP_NAME))
    for i, (dep_arg, to_arg) in enumerate(bads):
        d = tmp_path / f"bad{i}"
        d.mkdir()
        mv = _ms("VOICE_TELEPHONY", "dep-v")
        zp, _ = _make_member_archive(d, "mm", member=mv)
        deps = _stub_deployments(monkeypatch)
        kw = {"to": to_arg, "overwrite": True, "create_version": True}
        args = _archive_ns(zp, deployment=dep_arg, **kw)
        out = _assert_app_push_rejected_before_api(
            monkeypatch, capsys, args, "dep-v"
        )
        assert all(t in out for t in ("brand_a", "VOICE_TELEPHONY", "dep-c"))
        cli = _stub_versions_client(monkeypatch)
        with pytest.raises(ValueError, match="dep-v") as exc:
            _prepare_and_push_archive(zp, cli, args)
        assert "dep-c" in str(exc.value)
        assert (cli.calls, cli.uploaded_zips, deps) == ([], [], [])


def _setup_sync(
    tmp: Path,
    *,
    dedup: bool = True,
    deps: tuple[str, ...] = ("digital-app", "voice-telephony"),
    ch: str | None = None,
) -> tuple[str, Path, Path, bytes]:
    br = {"brand_a": ("dep-dig", "dep-voice")}
    write_dist_env(tmp, "dev", br, draft=None, proj="test-proj")
    m = _ms(ch, None, "dev")
    bm = BuildManifest(member=m, deduped=dedup, deployments=deps)
    files = {
        "agent/app.yaml": "displayName: b\n",
        f"agent/{BUILD_MANIFEST_FILENAME}": json.dumps(bm.to_dict()),
    }
    raw, zp = _make_zip_bytes(files), tmp / "brand_a.zip"
    zp.write_bytes(raw)
    dp, sha = artifact_descriptor_path(zp), hashlib.sha256(raw).hexdigest()
    ArtifactDescriptor(member=m, zip_sha256=sha).save_json(dp)
    return "projects/test-proj/locations/us/apps/acme-dev-brand-a", zp, dp, raw


@pytest.mark.parametrize("create_ver", [True, False])
def test_push_archive_sync_deployments_fanout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    create_ver: bool,
) -> None:
    app, zp, dp, raw = _setup_sync(tmp_path)
    monkeypatch.chdir(tmp_path)
    orig = dp.read_text("utf-8")
    cli = (
        _stub_versions_client(monkeypatch, app)
        if create_ver
        else RecordingAppsClient(imported_app_name=app)
    )
    monkeypatch.setattr(app_mod, "Apps", lambda **_kw: cli)
    created, updated, ex = [], [], (("dep-dig",) if create_ver else ())

    def _mk(*, app_name: str, **_kw: Any) -> SimpleNamespace:
        ex_l = [SimpleNamespace(name=f"{app_name}/deployments/{d}") for d in ex]
        return SimpleNamespace(
            list_deployments=lambda: ex_l,
            create_deployment=lambda deployment_id=None, *, app_version, **_k: (
                created.append((deployment_id, app_version))
            ),
            update_deployment=lambda deployment_id, *, app_version, **_k: (
                updated.append((deployment_id, app_version))
            ),
        )

    monkeypatch.setattr(distribution_sync_cli, "Deployments", _mk)
    ver = f"{app}/versions/v1" if create_ver else f"{app}/versions/v42"
    av = None if create_ver else ver
    kw = {"overwrite": create_ver, "create_version": create_ver}
    assert app_mod.app_push(_sns(zp, app_version=av, **kw)) == app
    if create_ver:
        assert (cli.uploaded_zips, updated) == ([raw], [("dep-dig", ver)])
        assert created == [("dep-voice", ver)]
        assert ArtifactDescriptor.load_json(dp).app_version == ver
        assert "Synced brand 'brand_a' deployments" in capsys.readouterr().out
    else:
        assert created == [("dep-dig", ver), ("dep-voice", ver)]
        assert (updated, dp.read_text("utf-8")) == ([], orig)


def test_push_archive_sync_deployments_rejects_invalid_combos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dv = "projects/test-proj/locations/us/apps/acme-dev-brand-a/versions/-"
    c1 = "--sync-deployments cannot be combined with --deployment."
    c2 = "does not cover all deployments"
    cases = (
        (False, {"create_version": True, "deployment": "dep-dig"}, c1, "err"),
        (True, {"create_version": True}, c2, "out"),
        (False, {"create_version": False}, "concrete app_version", "out"),
        (False, {"app_version": dv}, "versions/-", "out"),
    )
    for i, (split, extra, match, stream) in enumerate(cases):
        d = tmp_path / f"c{i}"
        d.mkdir()
        deps = ("digital-app",) if split else ("digital-app", "voice-telephony")
        ch = "DIGITAL_APP" if split else None
        _, zp, _, _ = _setup_sync(d, dedup=not split, deps=deps, ch=ch)
        monkeypatch.chdir(d)
        _assert_app_push_rejected_before_api(
            monkeypatch, capsys, _sns(zp, **extra), match, stream=stream
        )
