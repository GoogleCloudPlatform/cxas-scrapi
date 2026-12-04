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

"""Locked archive reading, SHA-256 verification, and ZIP validation."""

from __future__ import annotations

import hashlib
import io
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import (
    ArtifactDescriptor,
    artifact_descriptor_path,
)
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES


@dataclass(frozen=True)
class VerifiedArchive:
    """Verified archive ZIP bytes, resolved paths, and artifact descriptor."""

    app_content: bytes
    zip_path: Path
    desc_path: Path
    resolved_desc_path: Path
    descriptor: ArtifactDescriptor


def _read_locked_archive_pair(
    zip_path: Path, desc_path: Path
) -> tuple[ArtifactDescriptor, bytes, Path]:
    with artifact_lock(zip_path, desc_path):
        if not zip_path.is_file():
            raise FileNotFoundError(f"Archive file not found: {zip_path}")
        if not desc_path.is_file():
            raise FileNotFoundError(
                f"Artifact descriptor not found: {desc_path} "
                f"(expected sibling descriptor for '{zip_path.name}')"
            )
        resolved_desc_path = desc_path.resolve(strict=True)
        descriptor = ArtifactDescriptor.load_json(resolved_desc_path)
        app_content = zip_path.read_bytes()
    return descriptor, app_content, resolved_desc_path


def _extract_archive_members(
    infos: list[zipfile.ZipInfo],
) -> tuple[list[PurePosixPath], list[str]]:
    members: list[PurePosixPath] = []
    unsafe: list[str] = []
    for info in infos:
        norm = info.filename.replace("\\", "/")
        member = PurePosixPath(norm)
        if (
            member.is_absolute()
            or ".." in member.parts
            or PureWindowsPath(norm).drive
        ):
            unsafe.append(info.filename)
        elif not (norm.endswith("/") or stat.S_ISDIR(info.external_attr >> 16)):
            members.append(member)
    return members, unsafe


def _validate_archive_zip(zip_path: Path, app_content: bytes) -> None:
    """Verify ``app_content`` is a valid ZIP containing an app config."""
    try:
        with zipfile.ZipFile(io.BytesIO(app_content), "r") as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise ValueError(
            f"Archive '{zip_path}' is not a valid ZIP file."
        ) from exc
    members, unsafe = _extract_archive_members(infos)
    prefixes = {p.parts[:-1] for p in members if p.name in APP_CONFIG_FILENAMES}
    if not any(all(m.parts[: len(p)] == p for m in members) for p in prefixes):
        names = "/".join(APP_CONFIG_FILENAMES)
        raise ValueError(
            f"Archive '{zip_path}' does not contain an app config ({names})."
        )
    if unsafe:
        raise ValueError(
            f"Archive '{zip_path}' contains unsafe path '{unsafe[0]}'."
        )


def load_verified_archive(archive: str) -> VerifiedArchive:
    """Load an archive ZIP and verify its SHA-256 against ``.artifact.json``."""
    if not archive or not archive.strip():
        raise ValueError("--archive must be a non-empty file path.")
    zip_path = Path(archive)
    # Reject missing/broken paths before resolving the lock key.
    if not zip_path.is_file():
        raise FileNotFoundError(f"Archive file not found: {zip_path}")
    desc_path = artifact_descriptor_path(zip_path)
    descriptor, app_content, resolved_desc_path = _read_locked_archive_pair(
        zip_path, desc_path
    )
    actual_sha = hashlib.sha256(app_content).hexdigest()
    if actual_sha != descriptor.zip_sha256:
        raise ValueError(
            f"Archive SHA-256 mismatch for '{zip_path}': "
            f"expected {descriptor.zip_sha256}, got {actual_sha}"
        )
    _validate_archive_zip(zip_path, app_content)
    return VerifiedArchive(
        app_content=app_content,
        zip_path=zip_path,
        desc_path=desc_path,
        resolved_desc_path=resolved_desc_path,
        descriptor=descriptor,
    )
