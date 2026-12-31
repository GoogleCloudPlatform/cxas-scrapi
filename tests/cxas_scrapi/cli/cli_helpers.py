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

"""Shared non-fixture helpers and recording clients for CLI tests."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILD_PACKAGE_NAME = "cxas_scrapi.build"
BUILD_PACKAGE_PREFIX = f"{BUILD_PACKAGE_NAME}."

CallRecord = tuple[str, dict[str, str | None]]


@dataclass(frozen=True)
class ZipEntry:
    """Normalized file entry extracted from an uploaded ZIP archive."""

    name: str
    data: bytes
    mode: int


def run_cxas_cli(
    args: list[str], *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``python -m cxas_scrapi.cli.main`` from ``src/`` in a subprocess."""
    run_env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(REPO_ROOT / "src"),
        **(env or {}),
    }
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )


def extract_zip_entries(zip_bytes: bytes) -> dict[str, ZipEntry]:
    """Extract file entries (name, bytes, POSIX mode bits) from ZIP bytes."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        return {
            info.filename: ZipEntry(
                name=info.filename,
                data=zf.read(info.filename),
                mode=(info.external_attr >> 16) & 0o777,
            )
            for info in zf.infolist()
            if not info.is_dir()
        }


def loaded_build_modules() -> list[str]:
    """Return sorted names of currently imported ``cxas_scrapi.build`` modules."""
    names = sorted(sys.modules)
    return [
        name
        for name in names
        if name == BUILD_PACKAGE_NAME or name.startswith(BUILD_PACKAGE_PREFIX)
    ]


def clear_build_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove ``cxas_scrapi.build`` modules from ``sys.modules`` for a test."""
    for mod_name in loaded_build_modules():
        monkeypatch.delitem(sys.modules, mod_name, raising=False)


class _FakeApp(NamedTuple):
    name: str
    display_name: str
    metadata: Mapping[str, str] = MappingProxyType({})
    locked: bool = False
    etag: str = ""


class _NoopGrpcClient:
    def update_app(self, *, request: Any) -> Any:
        return request.app


class _FakeResponse:
    def __init__(self, name: str, warnings: list[str] | None = None) -> None:
        self.name = name
        self.warnings = warnings or []


class _FakeOperation:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.result_calls = 0

    def result(self) -> _FakeResponse:
        self.result_calls += 1
        return self._response


class _FakeVersion(NamedTuple):
    name: str


@dataclass(kw_only=True)
class RecordingVersions:
    """Stand-in ``Versions`` client bound to a ``RecordingAppsClient``."""

    app_name: str
    creds: Any = None
    recorder: ClassVar[RecordingAppsClient]

    def create_version(
        self,
        *,
        display_name: str | None = None,
        description: str | None = None,
    ) -> _FakeVersion:
        payload: dict[str, str | None] = {
            "app_name": self.app_name,
            "display_name": display_name,
            "description": description,
        }
        self.recorder.calls.append(("create_version", payload))
        return _FakeVersion(name=f"{self.app_name}/versions/v1")


class RecordingAppsClient:
    """Mock ``Apps`` client recording ordered API calls and uploaded ZIPs."""

    def __init__(
        self,
        *,
        imported_app_name: str = "projects/p/locations/us/apps/app-1",
        warnings: list[str] | None = None,
        import_error: Exception | None = None,
        apps_by_display_name: dict[str, str] | None = None,
    ) -> None:
        self.creds = object()
        self.client = _NoopGrpcClient()
        self.imported_app_name = imported_app_name
        self.warnings = list(warnings or [])
        self.import_error = import_error
        self.apps_by_display_name = dict(apps_by_display_name or {})
        self.calls: list[CallRecord] = []
        self.uploaded_zips: list[bytes] = []

    def get_app(self, app_name: str) -> _FakeApp:
        return _FakeApp(name=app_name, display_name=app_name)

    def get_app_by_display_name(self, display_name: str) -> _FakeApp | None:
        self.calls.append(
            ("get_app_by_display_name", {"display_name": display_name})
        )
        if display_name not in self.apps_by_display_name:
            return None
        return _FakeApp(
            name=self.apps_by_display_name[display_name],
            display_name=display_name,
        )

    def import_app(
        self,
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
        ignore_app_lock: bool = False,
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        payload: dict[str, Any] = {
            "app_name": app_name,
            "conflict_strategy": conflict_strategy,
        }
        if ignore_app_lock:
            payload["ignore_app_lock"] = True
        self.calls.append(("import_app", payload))
        if self.import_error is not None:
            raise self.import_error
        return _FakeOperation(
            _FakeResponse(name=app_name, warnings=self.warnings)
        )

    def import_as_new_app(
        self, *, display_name: str | None, app_content: bytes
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        payload: dict[str, str | None] = {"display_name": display_name}
        self.calls.append(("import_as_new_app", payload))
        if self.import_error is not None:
            raise self.import_error
        return _FakeOperation(
            _FakeResponse(name=self.imported_app_name, warnings=self.warnings)
        )

    def make_versions_cls(self) -> type[RecordingVersions]:
        """Return a ``Versions`` stand-in recording calls on this client."""

        class _BoundRecordingVersions(RecordingVersions):
            pass

        _BoundRecordingVersions.recorder = self
        return _BoundRecordingVersions


def make_raw_core_dir(root: Path, *, with_token: bool = False) -> Path:
    """Create a raw ``core/`` dir beside sibling ``manifests/profiles/``."""
    core = root / "core"
    core.mkdir(parents=True, exist_ok=True)
    (core / "app.json").write_text('{"displayName": "Core App"}', "utf-8")
    if with_token:
        tok = "@@profile.display_name@@"
        (core / "global_instruction.txt").write_text(tok, "utf-8")
    (root / "manifests/profiles").mkdir(parents=True, exist_ok=True)
    return core


def two_channel_deployments(
    dig_id: str = "dep-dig", voice_id: str = "dep-voice"
) -> dict[str, dict[str, str]]:
    """Return a standard digital_app + voice_telephony deployments mapping."""
    dig = {
        "deployment_id": dig_id,
        "channel": "DIGITAL_APP",
        "modality": "TEXT",
    }
    voi = {
        "deployment_id": voice_id,
        "channel": "VOICE_TELEPHONY",
        "modality": "AUDIO",
    }
    return {"digital_app": dig, "voice_telephony": voi}


def write_dist_env(
    root: Path,
    name: str,
    brands: dict[str, tuple[str, str]],
    *,
    draft: str | None = "digital_app",
    proj: str = "p",
    extra: dict[str, Any] | None = None,
) -> Path:
    """Write ``envs/<name>/config.yaml`` with ``distributions:`` under ``root``."""
    (root / ".git").mkdir(parents=True, exist_ok=True)
    dists: dict[str, Any] = {}
    for b, (dig, voi) in brands.items():
        entry: dict[str, Any] = {
            "app_id": f"${{namespace}}-{b.replace('_', '-')}",
            "manifests": ["m.yaml"],
            "deployments": two_channel_deployments(dig, voi),
        }
        if draft is not None:
            entry["draft_member"] = draft
        dists[b] = entry
    cfg = {
        "namespace": f"acme-{name}",
        "gcp": {"project_id": proj, "location": "us"},
        "distributions": dists,
        **(extra or {}),
    }
    path = root / f"envs/{name}/config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path
