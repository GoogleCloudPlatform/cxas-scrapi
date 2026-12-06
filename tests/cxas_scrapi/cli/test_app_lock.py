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

"""Tests for governed ``--governed-lock`` push and ``cxas apps lock|unlock``."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from google.api_core import exceptions as google_exceptions
from google.auth import exceptions as google_auth_exceptions

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli import archive_push
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
)
from tests.cxas_scrapi.cli.cli_helpers import RecordingAppsClient

if TYPE_CHECKING:
    from pathlib import Path

_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_APP_NAME = "projects/test-proj/locations/us/apps/app-123"
_VERSION_NAME = f"{_APP_NAME}/versions/v-1"


class _LockRecordingClient(RecordingAppsClient):
    def __init__(
        self,
        *,
        locked: bool,
        fail_import: bool = False,
        import_warnings: list[str] | None = None,
        events: list[str] | None = None,
    ) -> None:
        super().__init__(imported_app_name=_APP_NAME)
        self.locked = locked
        self.fail_import = fail_import
        self.import_warnings = import_warnings or []
        self.events = events if events is not None else []

    def get_app(self, app_name: str) -> Any:
        self.calls.append(("get_app", {"app_name": app_name}))
        self.events.append("get_app")
        return argparse.Namespace(name=app_name, locked=self.locked)

    def update_app(self, app_name: str, **kwargs: Any) -> Any:
        self.calls.append(("update_app", {"app_name": app_name, **kwargs}))
        self.locked = bool(kwargs.get("locked", self.locked))
        self.events.append(f"update_app({self.locked})")
        return argparse.Namespace(name=app_name, locked=self.locked)

    def import_app(self, **kwargs: Any) -> Any:
        if self.fail_import:
            raise RuntimeError("import exploded")
        self.events.append("import_app")
        if self.import_warnings:
            self.calls.append(("import_app", kwargs))
            return argparse.Namespace(
                name=_APP_NAME, warnings=list(self.import_warnings)
            )
        return super().import_app(**kwargs)


def _make_governed_archive(
    tmp_path: Path, *, lock_policy: dict[str, Any] | None
) -> Path:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="prod"
        ),
        lock_policy=lock_policy,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agent/app.yaml", "displayName: Archive App\n")
        zf.writestr(f"agent/{BUILD_MANIFEST_FILENAME}", manifest.to_json())
    zip_bytes = buf.getvalue()
    zip_path = tmp_path / "brand_web_prod.zip"
    zip_path.write_bytes(zip_bytes)
    ArtifactDescriptor(
        member=manifest.member,
        zip_sha256=hashlib.sha256(zip_bytes).hexdigest(),
    ).save_json(zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    return zip_path


def _push_archive(
    zip_path: Path,
    client: Any,
    *,
    governed_lock: bool = True,
    create_version: bool = False,
    deployment: str | None = None,
) -> str | None:
    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=create_version,
        deployment=deployment,
        governed_lock=governed_lock,
    )
    prepared = archive_push.prepare_archive_push(str(zip_path), args)
    return archive_push.push_archive(
        prepared,
        client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )


@pytest.mark.parametrize(
    ("initial_locked", "policy_locked", "expected_calls", "expected_final"),
    [
        (
            True,
            True,
            ["get_app", "update_app", "import_app", "update_app"],
            True,
        ),
        (True, False, ["get_app", "update_app", "import_app"], False),
        (False, True, ["get_app", "import_app", "update_app"], True),
        (False, False, ["get_app", "import_app"], False),
    ],
)
def test_governed_lock_lifecycle_matrix(
    tmp_path: Path,
    initial_locked: bool,
    policy_locked: bool,
    expected_calls: list[str],
    expected_final: bool,
) -> None:
    zip_path = _make_governed_archive(
        tmp_path, lock_policy={"locked": policy_locked}
    )
    client = _LockRecordingClient(locked=initial_locked)

    assert _push_archive(zip_path, client) == _APP_NAME
    assert [name for name, _ in client.calls] == expected_calls
    assert client.locked == expected_final
    assert client.uploaded_zips == [zip_path.read_bytes()]


@pytest.mark.parametrize(
    (
        "initial_locked",
        "policy_locked",
        "fail_deployment",
        "expected_events",
        "expected_final",
    ),
    [
        (
            True,
            True,
            False,
            [
                "get_app",
                "update_app(False)",
                "import_app",
                "create_version",
                "update_deployment",
                "update_app(True)",
            ],
            True,
        ),
        (
            True,
            False,
            False,
            [
                "get_app",
                "update_app(False)",
                "import_app",
                "create_version",
                "update_deployment",
            ],
            False,
        ),
        (
            True,
            True,
            True,
            [
                "get_app",
                "update_app(False)",
                "import_app",
                "create_version",
                "update_deployment",
                "update_app(True)",
            ],
            True,
        ),
        (
            True,
            False,
            True,
            [
                "get_app",
                "update_app(False)",
                "import_app",
                "create_version",
                "update_deployment",
            ],
            False,
        ),
        (
            False,
            True,
            True,
            [
                "get_app",
                "import_app",
                "create_version",
                "update_deployment",
                "update_app(True)",
            ],
            True,
        ),
    ],
)
def test_governed_lock_call_order_with_version_and_deployment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_locked: bool,
    policy_locked: bool,
    fail_deployment: bool,
    expected_events: list[str],
    expected_final: bool,
) -> None:
    events: list[str] = []

    class _FakeVersions:
        def __init__(self, *, app_name: str, creds: Any = None) -> None:
            self._app_name = app_name
            self._creds = creds

        def create_version(
            self, *, display_name: str, description: str | None = None
        ) -> Any:
            events.append("create_version")
            return argparse.Namespace(name=_VERSION_NAME)

    class _FakeDeployments:
        def __init__(self, *, app_name: str, creds: Any = None) -> None:
            self._app_name = app_name
            self._creds = creds

        def update_deployment(
            self, *, deployment_id: str, app_version: str
        ) -> Any:
            events.append("update_deployment")
            if fail_deployment:
                raise google_exceptions.FailedPrecondition("deployment failed")
            return argparse.Namespace(
                name=f"{self._app_name}/deployments/{deployment_id}"
            )

    monkeypatch.setattr(archive_push, "Versions", _FakeVersions)
    monkeypatch.setattr(archive_push, "Deployments", _FakeDeployments)

    zip_path = _make_governed_archive(
        tmp_path, lock_policy={"locked": policy_locked}
    )
    client = _LockRecordingClient(locked=initial_locked, events=events)

    if fail_deployment:
        with pytest.raises(ValueError, match="deployment failed"):
            _push_archive(
                zip_path,
                client,
                create_version=True,
                deployment="prod-web",
            )
    else:
        assert (
            _push_archive(
                zip_path,
                client,
                create_version=True,
                deployment="prod-web",
            )
            == _APP_NAME
        )

    assert events == expected_events
    assert client.locked == expected_final


def test_governed_lock_restores_lock_when_import_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=True, fail_import=True)

    with pytest.raises(RuntimeError, match="import exploded"):
        _push_archive(zip_path, client)
    assert [name for name, _ in client.calls] == [
        "get_app",
        "update_app",
        "update_app",
    ]
    assert client.locked
    assert "applying lock" in capsys.readouterr().out


def test_governed_lock_restores_lock_on_import_warnings_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(
        locked=True, import_warnings=["tool/bad rejected"]
    )

    with pytest.raises(SystemExit) as exit_info:
        _push_archive(zip_path, client)
    assert exit_info.value.code == 1
    assert [name for name, _ in client.calls] == [
        "get_app",
        "update_app",
        "import_app",
        "update_app",
    ]
    assert client.locked
    captured = capsys.readouterr()
    assert "rejected by the server" in captured.err
    assert "applying lock" in captured.out


def test_governed_lock_rejects_corrupt_zip_archive(
    tmp_path: Path,
) -> None:
    bad_bytes = b"not a zip archive"
    zip_path = tmp_path / "corrupt.zip"
    zip_path.write_bytes(bad_bytes)
    ArtifactDescriptor(
        zip_sha256=hashlib.sha256(bad_bytes).hexdigest()
    ).save_json(zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    client = _LockRecordingClient(locked=True)

    with pytest.raises(ValueError, match="not a valid ZIP"):
        _push_archive(zip_path, client)
    assert client.calls == []


def test_governed_lock_requires_lock_policy_in_manifest(
    tmp_path: Path,
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy=None)
    client = _LockRecordingClient(locked=True)

    with pytest.raises(ValueError, match="requires the archive build manifest"):
        _push_archive(zip_path, client)
    assert client.calls == []


def test_governed_push_creates_requested_app_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=False)

    def missing(app_name: str) -> Any:
        raise google_exceptions.NotFound(app_name)

    monkeypatch.setattr(client, "get_app", missing)
    assert _push_archive(zip_path, client) == _APP_NAME
    assert client.locked
    assert client.uploaded_zips == [zip_path.read_bytes()]


def test_push_without_governed_lock_never_touches_lock_state(
    tmp_path: Path,
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=False)

    _push_archive(zip_path, client, governed_lock=False)
    assert [name for name, _ in client.calls] == ["import_app"]
    assert not client.locked


def test_ordinary_push_rejects_governed_lock_without_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        patch=False,
        archive=None,
        app_dir=str(tmp_path),
        deployment=None,
        governed_lock=True,
    )
    with pytest.raises(SystemExit) as exit_info:
        cli_app.app_push(args)
    assert exit_info.value.code == 1
    assert "--governed-lock requires --archive" in capsys.readouterr().out


def test_governed_lock_flag_is_feature_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    with pytest.raises(SystemExit):
        get_parser().parse_args(
            ["push", "--archive", "x.zip", "--governed-lock"]
        )

    monkeypatch.setenv(_PROFILES_FLAG, "1")
    parsed = get_parser().parse_args(
        ["push", "--archive", "x.zip", "--governed-lock"]
    )
    assert parsed.governed_lock


class _StandaloneLockAppsClient:
    """Fake ``Apps`` client recording lock/unlock updates and display lookups."""

    last_instance: _StandaloneLockAppsClient | None = None
    next_error: Exception | None = None
    display_map: dict[str, str] = {}

    def __init__(self, *, project_id: str, location: str) -> None:
        self.project_id = project_id
        self.location = location
        self.updates: list[tuple[str, bool]] = []
        _StandaloneLockAppsClient.last_instance = self

    def get_app_by_display_name(self, display_name: str) -> Any:
        full_name = self.display_map.get(display_name)
        if not full_name:
            return None
        return argparse.Namespace(name=full_name, display_name=display_name)

    def update_app(self, app_name: str, *, locked: bool) -> Any:
        if self.next_error is not None:
            raise self.next_error
        self.updates.append((app_name, locked))
        return argparse.Namespace(name=app_name, locked=locked)


@pytest.mark.parametrize(
    ("subcmd", "expected_locked", "expected_verb"),
    [
        ("lock", True, "Locked"),
        ("unlock", False, "Unlocked"),
    ],
)
def test_apps_lock_and_unlock_update_app(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subcmd: str,
    expected_locked: bool,
    expected_verb: str,
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    monkeypatch.setattr(cli_app, "Apps", _StandaloneLockAppsClient)
    monkeypatch.setattr(_StandaloneLockAppsClient, "next_error", None)
    monkeypatch.setattr(_StandaloneLockAppsClient, "last_instance", None)

    args = get_parser().parse_args(["apps", subcmd, _APP_NAME])
    args.func(args)

    client = _StandaloneLockAppsClient.last_instance
    assert client is not None
    assert (client.project_id, client.location) == ("test-proj", "us")
    assert client.updates == [(_APP_NAME, expected_locked)]
    assert expected_verb in capsys.readouterr().out


def test_apps_lock_resolves_display_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    monkeypatch.setattr(cli_app, "Apps", _StandaloneLockAppsClient)
    monkeypatch.setattr(_StandaloneLockAppsClient, "next_error", None)
    monkeypatch.setattr(
        _StandaloneLockAppsClient, "display_map", {"My App": _APP_NAME}
    )

    args = get_parser().parse_args(
        [
            "apps",
            "lock",
            "My App",
            "--project-id",
            "test-proj",
            "--location",
            "us",
        ]
    )
    args.func(args)

    client = _StandaloneLockAppsClient.last_instance
    assert client is not None
    assert client.updates == [(_APP_NAME, True)]


@pytest.mark.parametrize(
    "exc",
    [
        google_exceptions.PermissionDenied("denied"),
        google_auth_exceptions.DefaultCredentialsError("no creds"),
        RuntimeError("update failed"),
        OSError("network error"),
        ValueError("invalid app"),
    ],
)
def test_apps_lock_exits_one_with_stderr_on_api_or_io_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: Exception,
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    monkeypatch.setattr(cli_app, "Apps", _StandaloneLockAppsClient)
    monkeypatch.setattr(_StandaloneLockAppsClient, "next_error", exc)

    args = get_parser().parse_args(["apps", "unlock", _APP_NAME])
    with pytest.raises(SystemExit) as exit_info:
        args.func(args)
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "Failed to unlock app" in err
    assert str(exc) in err


def test_governed_lock_restores_lock_on_google_api_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=True)

    def _raise_api_error(**_kwargs: Any) -> Any:
        raise google_exceptions.FailedPrecondition("locked remotely")

    monkeypatch.setattr(client, "import_app", _raise_api_error)

    with pytest.raises(
        google_exceptions.FailedPrecondition, match="locked remotely"
    ):
        _push_archive(zip_path, client)
    assert [name for name, _ in client.calls] == [
        "get_app",
        "update_app",
        "update_app",
    ]
    assert client.locked
    assert "applying lock" in capsys.readouterr().out


def test_apps_lock_and_unlock_work_without_experimental_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    for subcmd in ("lock", "unlock"):
        parsed = get_parser().parse_args(["apps", subcmd, _APP_NAME])
        assert parsed.app == _APP_NAME

    with pytest.raises(SystemExit) as help_exit:
        get_parser().parse_args(["apps", "--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert "lock" in help_text
    assert "unlock" in help_text


def test_governed_lock_prefers_root_manifest_over_nested_and_dir_entries(
    tmp_path: Path,
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agent/app.yaml", "displayName: Archive App\n")
        zf.writestr(f"agent/{BUILD_MANIFEST_FILENAME}/", "")
        zf.writestr(
            f"agent/agents/nested/{BUILD_MANIFEST_FILENAME}",
            json.dumps({"lock_policy": {"locked": False}}),
        )
        zf.writestr(
            f"agent/{BUILD_MANIFEST_FILENAME}",
            json.dumps({"lock_policy": {"locked": True}}),
        )
    zip_bytes = buf.getvalue()
    zip_path = tmp_path / "nested_manifest.zip"
    zip_path.write_bytes(zip_bytes)
    ArtifactDescriptor(
        zip_sha256=hashlib.sha256(zip_bytes).hexdigest()
    ).save_json(zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    client = _LockRecordingClient(locked=False)

    assert _push_archive(zip_path, client) == _APP_NAME
    assert client.locked is True


def test_governed_lock_rejects_corrupt_deflate_stream_in_zip(
    tmp_path: Path,
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agent/app.yaml", "displayName: Archive App\n")
        zf.writestr(
            f"agent/{BUILD_MANIFEST_FILENAME}",
            json.dumps({"lock_policy": {"locked": True}}) * 50,
        )
    raw = bytearray(buf.getvalue())
    for i in range(70, min(90, len(raw))):
        raw[i] ^= 0xFF
    corrupt_bytes = bytes(raw)
    zip_path = tmp_path / "corrupt_deflate.zip"
    zip_path.write_bytes(corrupt_bytes)
    ArtifactDescriptor(
        zip_sha256=hashlib.sha256(corrupt_bytes).hexdigest()
    ).save_json(zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    client = _LockRecordingClient(locked=True)

    with pytest.raises(
        ValueError, match=r"Invalid archive ZIP|not a valid ZIP"
    ):
        _push_archive(zip_path, client)
    assert client.calls == []
