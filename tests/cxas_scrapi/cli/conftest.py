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
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

BASE_COMMIT = "5278cea8"
REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class ZipEntry:
    """Normalized file entry extracted from an uploaded ZIP archive."""

    name: str
    data: bytes
    mode: int


def extract_zip_entries(zip_bytes: bytes) -> dict[str, ZipEntry]:
    """Extract file entries (name, bytes, POSIX mode bits) from ZIP bytes."""
    entries: dict[str, ZipEntry] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            entries[info.filename] = ZipEntry(
                name=info.filename,
                data=zf.read(info.filename),
                mode=(info.external_attr >> 16) & 0o777,
            )
    return entries


class _FakeResponse:
    def __init__(self, name: str, warnings: list[str] | None = None) -> None:
        self.name = name
        self.warnings = warnings or []


class _FakeOperation:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    def result(self) -> _FakeResponse:
        return self._response


class _FakeVersion:
    def __init__(self, name: str) -> None:
        self.name = name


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
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.uploaded_zips: list[bytes] = []

    def import_app(
        self,
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        self.calls.append(
            (
                "import_app",
                {"app_name": app_name, "conflict_strategy": conflict_strategy},
            )
        )
        return _FakeOperation(
            _FakeResponse(name=app_name, warnings=self.warnings)
        )

    def import_as_new_app(
        self, *, display_name: str | None, app_content: bytes
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        self.calls.append(("import_as_new_app", {"display_name": display_name}))
        return _FakeOperation(
            _FakeResponse(name=self.imported_app_name, warnings=self.warnings)
        )

    def create_app_version(
        self,
        *,
        app_name: str,
        display_name: str | None = None,
        description: str | None = None,
    ) -> _FakeVersion:
        self.calls.append(
            (
                "create_version",
                {
                    "app_name": app_name,
                    "display_name": display_name,
                    "description": description,
                },
            )
        )
        return _FakeVersion(name=f"{app_name}/versions/v1")

    def make_versions_cls(self) -> type[Any]:
        """Return a ``Versions`` stand-in recording calls on this client."""
        recorder = self

        class _RecordingVersions:
            def __init__(self, *, app_name: str, creds: Any = None) -> None:
                self._app_name = app_name
                self._creds = creds

            def create_version(
                self,
                *,
                display_name: str | None = None,
                description: str | None = None,
            ) -> _FakeVersion:
                return recorder.create_app_version(
                    app_name=self._app_name,
                    display_name=display_name,
                    description=description,
                )

        return _RecordingVersions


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
