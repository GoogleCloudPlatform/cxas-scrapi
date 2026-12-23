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

"""Locked archive verification, descriptor loading, and target validation."""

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

__all__ = [
    "DEPLOYMENTS_SEGMENT",
    "VERSIONS_SEGMENT",
    "VerifiedArchive",
    "check_target_ownership",
    "load_verified_archive",
    "normalize_deployment_arg",
    "validate_pinnable_app_version",
]

DEPLOYMENTS_SEGMENT = "/deployments/"
VERSIONS_SEGMENT = "/versions/"
_DRAFT_VERSION_SUFFIX = f"{VERSIONS_SEGMENT}-"
_DRAFT_VERSION_LITERALS: tuple[str, ...] = ("-", "versions/-")
_CES_APP_SEGMENTS: tuple[str, str, str] = ("projects", "locations", "apps")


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


def _is_valid_ces_app_name(prefix: str) -> bool:
    """Return ``True`` for ``projects/<p>/locations/<l>/apps/<a>``."""
    parts = prefix.split("/")
    return (
        len(parts) == 6
        and tuple(parts[::2]) == _CES_APP_SEGMENTS
        and all(parts)
        and not any(c.isspace() for c in prefix)
    )


def _is_valid_resource_or_id(value: str, segment: str) -> bool:
    """Return ``True`` for a bare ID or ``<app><segment><leaf_id>``."""
    if segment not in value:
        return (
            bool(value)
            and "/" not in value
            and not any(c.isspace() for c in value)
        )
    prefix, leaf_id = value.rsplit(segment, 1)
    return (
        _is_valid_ces_app_name(prefix)
        and bool(leaf_id)
        and "/" not in leaf_id
        and not any(c.isspace() for c in leaf_id)
    )


def validate_pinnable_app_version(app_version: str | None) -> str:
    """Return ``app_version`` when it names a concrete immutable version."""
    normalized = (app_version or "").strip()
    if not normalized:
        raise ValueError(
            "Cannot pin --deployment without a concrete app_version "
            "(pass --create-version, a non-empty --app-version "
            "'<app>/versions/<version_id>', or provide an artifact descriptor "
            "with a concrete app_version)."
        )
    if normalized in _DRAFT_VERSION_LITERALS or normalized.endswith(
        _DRAFT_VERSION_SUFFIX
    ):
        raise ValueError(
            f"Refusing to pin --deployment to draft version '{normalized}'; "
            "CES serves the mutable draft at 'versions/-'. Pass "
            "--create-version to create a concrete immutable version first."
        )
    if VERSIONS_SEGMENT not in normalized and "/" not in normalized:
        raise ValueError(
            f"app_version '{normalized}' must be a full "
            "'<app>/versions/<version_id>' resource name (pass "
            "--create-version or --app-version with a full resource name)."
        )
    if VERSIONS_SEGMENT not in normalized or not _is_valid_resource_or_id(
        normalized, VERSIONS_SEGMENT
    ):
        raise ValueError(
            f"Invalid app_version '{normalized}': expected "
            "'<app>/versions/<version_id>' with a single non-empty "
            "concrete version ID."
        )
    return normalized


def normalize_deployment_arg(deployment: str) -> str:
    """Validate and trim a ``--deployment`` ID or full resource name."""
    normalized = deployment.strip()
    if not normalized:
        raise ValueError(
            "--deployment must be a non-empty deployment ID or resource name."
        )
    if not _is_valid_resource_or_id(normalized, DEPLOYMENTS_SEGMENT):
        raise ValueError(
            f"Invalid --deployment '{deployment}': expected a non-empty "
            "deployment ID or '<app>/deployments/<id>' resource name."
        )
    return normalized


def check_target_ownership(
    deployment: str,
    target_app_name: str | None,
    *,
    concrete_version: str | None,
    create_version: bool,
) -> None:
    """Verify validated ``deployment`` and ``app_version`` match target."""
    has_full_path = DEPLOYMENTS_SEGMENT in deployment
    if target_app_name is None:
        if has_full_path:
            raise ValueError(
                f"--deployment '{deployment}' specifies an existing app "
                "resource and cannot be used when importing a new app."
            )
        if not create_version:
            raise ValueError(
                "Cannot pin --deployment when importing a new app without "
                "--create-version (an existing app's app_version cannot be "
                "reused)."
            )
        return
    if (
        has_full_path
        and deployment.rsplit(DEPLOYMENTS_SEGMENT, 1)[0] != target_app_name
    ):
        raise ValueError(
            f"--deployment '{deployment}' belongs to a different app than "
            f"target '{target_app_name}'."
        )
    if (
        not create_version
        and concrete_version is not None
        and concrete_version.rsplit(VERSIONS_SEGMENT, 1)[0] != target_app_name
    ):
        raise ValueError(
            f"app_version '{concrete_version}' belongs to a different app "
            f"than target '{target_app_name}'. Pass --create-version or "
            "--app-version for the target app."
        )
