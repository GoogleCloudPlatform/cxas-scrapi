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

"""Shared fixtures and helpers for CLI parity tests against ``5278cea8``."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, NamedTuple

import pytest

BASE_COMMIT = "5278cea80181b3cff0c190f94f097e221b2e01fc"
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
    ) -> None:
        self.creds = object()
        self.imported_app_name = imported_app_name
        self.warnings = list(warnings or [])
        self.calls: list[CallRecord] = []
        self.uploaded_zips: list[bytes] = []

    def import_app(
        self,
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        payload: dict[str, str | None] = {
            "app_name": app_name,
            "conflict_strategy": conflict_strategy,
        }
        self.calls.append(("import_app", payload))
        return _FakeOperation(
            _FakeResponse(name=app_name, warnings=self.warnings)
        )

    def import_as_new_app(
        self, *, display_name: str | None, app_content: bytes
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        payload: dict[str, str | None] = {"display_name": display_name}
        self.calls.append(("import_as_new_app", payload))
        return _FakeOperation(
            _FakeResponse(name=self.imported_app_name, warnings=self.warnings)
        )

    def make_versions_cls(self) -> type[RecordingVersions]:
        """Return a ``Versions`` stand-in recording calls on this client."""
        bound = type(
            "BoundRecordingVersions",
            (RecordingVersions,),
            {"recorder": self},
        )
        return bound


def _has_base_commit() -> bool:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "cat-file",
            "-e",
            f"{BASE_COMMIT}^{{commit}}",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return proc.returncode == 0


@pytest.fixture(scope="session")
def oracle_src_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Export ``5278cea8``'s ``src/`` tree once per test session."""
    if not _has_base_commit():
        # Shallow CI clones lack the base commit; fetch just that object.
        subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "fetch",
                "--depth=1",
                "origin",
                BASE_COMMIT,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            check=False,
        )
    if not _has_base_commit():
        pytest.fail(
            f"Base commit {BASE_COMMIT} is not available in git and could not "
            "be fetched from origin; parity tests need it (run "
            f"'git fetch --depth=1 origin {BASE_COMMIT}')."
        )
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", BASE_COMMIT, "src"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=True,
    )
    dest = tmp_path_factory.mktemp("oracle_5278cea8")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            tf.extractall(dest)
    src_dir = dest / "src"
    assert (src_dir / "cxas_scrapi" / "cli" / "main.py").is_file()
    return src_dir
