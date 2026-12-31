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
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import (
    ArtifactDescriptor,
    artifact_descriptor_path,
    is_build_output,
)
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES

if TYPE_CHECKING:
    import argparse

__all__ = [
    "DEPLOYMENTS_SEGMENT",
    "VERSIONS_SEGMENT",
    "PreparedArchivePush",
    "VerifiedArchive",
    "build_output_lock_dirs",
    "check_target_ownership",
    "load_verified_archive",
    "normalize_deployment_arg",
    "prepare_archive_push",
    "validate_local_deployment_target",
    "validate_pinnable_app_version",
    "validate_push_flags",
]

DEPLOYMENTS_SEGMENT = "/deployments/"
VERSIONS_SEGMENT = "/versions/"
_PROJECTS_PREFIX = "projects/"
_CXAS_METADATA_MARKER = b"cxas."
_DRAFT_VERSION_SUFFIX = f"{VERSIONS_SEGMENT}-"
_DRAFT_VERSION_LITERALS: tuple[str, ...] = ("-", "versions/-")
_CES_APP_SEGMENTS: tuple[str, str, str] = ("projects", "locations", "apps")
_UNSUPPORTED_ARCHIVE_VALUE_FLAGS: tuple[tuple[str, str, str], ...] = (
    (
        "app_dir",
        "--app-dir",
        "pass the app directory to 'cxas package' instead",
    ),
    (
        "env_file",
        "--env-file",
        "pass --env-file to 'cxas package' instead so the packaged archive "
        "stays verifiable",
    ),
)
_UNSUPPORTED_ARCHIVE_BOOL_FLAGS: tuple[tuple[str, str, str], ...] = (
    (
        "lint",
        "--lint",
        "; run 'cxas lint' on the app directory before 'cxas package'.",
    ),
    ("dry_run", "--dry-run", "."),
    ("fail_if_version_exists", "--fail-if-version-exists", "."),
)


@dataclass(frozen=True)
class VerifiedArchive:
    """Verified archive ZIP bytes, resolved paths, and artifact descriptor."""

    app_content: bytes
    zip_path: Path
    desc_path: Path
    resolved_desc_path: Path
    descriptor: ArtifactDescriptor
    has_cxas_metadata: bool = False


def _descriptor_not_found(zip_path: Path, desc_path: Path) -> FileNotFoundError:
    return FileNotFoundError(
        f"Artifact descriptor not found: {desc_path} "
        f"(expected sibling descriptor for '{zip_path.name}')"
    )


def build_output_lock_dirs(*dirs: Path) -> tuple[Path, ...]:
    """Return unique build-output directories that may be swapped atomically."""
    return tuple(
        sorted(
            {d for d in dirs if d != d.parent and is_build_output(d)},
            key=str,
        )
    )


def _read_locked_archive_pair(
    zip_path: Path, desc_path: Path
) -> tuple[ArtifactDescriptor, bytes, Path]:
    # Resolve strictly before locking so a dangling descriptor symlink fails
    # fast instead of letting the lock create its missing parent directories.
    try:
        zip_dir = zip_path.resolve(strict=True).parent
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError(f"Archive file not found: {zip_path}") from exc
    try:
        desc_dir = desc_path.resolve(strict=True).parent
    except (OSError, RuntimeError) as exc:
        raise _descriptor_not_found(zip_path, desc_path) from exc
    # A single-target build publishes by replacing its output directory, so
    # also lock any directory carrying the build-output marker.
    with artifact_lock(
        zip_path, desc_path, *build_output_lock_dirs(zip_dir, desc_dir)
    ):
        if not zip_path.is_file():
            raise FileNotFoundError(f"Archive file not found: {zip_path}")
        if not desc_path.is_file():
            raise _descriptor_not_found(zip_path, desc_path)
        resolved_desc_path = desc_path.resolve(strict=True)
        descriptor = ArtifactDescriptor.load_json(resolved_desc_path)
        app_content = zip_path.read_bytes()
    return descriptor, app_content, resolved_desc_path


def _extract_archive_members(
    infos: list[zipfile.ZipInfo],
) -> tuple[list[tuple[PurePosixPath, zipfile.ZipInfo]], list[str]]:
    members: list[tuple[PurePosixPath, zipfile.ZipInfo]] = []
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
            members.append((member, info))
    return members, unsafe


def _validate_archive_zip(zip_path: Path, app_content: bytes) -> bool:
    """Verify ``app_content`` is a valid ZIP containing an app config.

    Returns ``True`` when any root ``app.{json,yaml,yml}`` entry's raw bytes
    contain ``b"cxas."`` so archive push can strip stale ``cxas.*`` metadata.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(app_content), "r") as zf:
            members, unsafe = _extract_archive_members(zf.infolist())
            all_parts = [member.parts for member, _ in members]
            min_parts = min(all_parts, default=())
            max_parts = max(all_parts, default=())
            # In lexicographic order, any prefix shared by both min and max
            # member paths is shared by every member in the archive.
            root_configs = [
                info
                for member, info in members
                if member.name in APP_CONFIG_FILENAMES
                and (
                    min_parts[: len(member.parts) - 1]
                    == member.parts[:-1]
                    == max_parts[: len(member.parts) - 1]
                )
            ]
            if not root_configs:
                names = "/".join(APP_CONFIG_FILENAMES)
                raise ValueError(
                    f"Archive '{zip_path}' does not contain an app config "
                    f"({names})."
                )
            if unsafe:
                raise ValueError(
                    f"Archive '{zip_path}' contains unsafe path '{unsafe[0]}'."
                )
            return any(
                _CXAS_METADATA_MARKER in zf.read(info) for info in root_configs
            )
    except zipfile.BadZipFile as exc:
        raise ValueError(
            f"Archive '{zip_path}' is not a valid ZIP file."
        ) from exc
    except (zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        # Corrupt, truncated, encrypted, or unsupported-compression entries.
        raise ValueError(
            f"Archive '{zip_path}' contains an unreadable entry: {exc}"
        ) from exc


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
    has_cxas_metadata = _validate_archive_zip(zip_path, app_content)
    return VerifiedArchive(
        app_content=app_content,
        zip_path=zip_path,
        desc_path=desc_path,
        resolved_desc_path=resolved_desc_path,
        descriptor=descriptor,
        has_cxas_metadata=has_cxas_metadata,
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


@dataclass(frozen=True)
class PreparedArchivePush:
    """Verified archive bytes and descriptor ready for CES upload."""

    verified: VerifiedArchive
    deployment: str | None
    create_version: bool
    app_version: str | None = None
    pin_version: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        normalized_app_version = (
            validate_pinnable_app_version(self.app_version)
            if self.app_version is not None
            else None
        )
        normalized_deployment = (
            normalize_deployment_arg(self.deployment)
            if self.deployment is not None
            else None
        )
        pin_version = normalized_app_version
        if (
            pin_version is None
            and normalized_deployment is not None
            and not self.create_version
        ):
            pin_version = validate_pinnable_app_version(
                self.verified.descriptor.app_version
            )
        object.__setattr__(self, "app_version", normalized_app_version)
        object.__setattr__(self, "deployment", normalized_deployment)
        object.__setattr__(self, "pin_version", pin_version)


def _validate_unsupported_archive_flags(args: argparse.Namespace) -> None:
    for attr, flag, guidance in _UNSUPPORTED_ARCHIVE_VALUE_FLAGS:
        if getattr(args, attr, None) is not None:
            raise ValueError(
                f"{flag} cannot be used with --archive; {guidance}."
            )
    for attr, flag, detail in _UNSUPPORTED_ARCHIVE_BOOL_FLAGS:
        if getattr(args, attr, False):
            raise ValueError(f"{flag} cannot be used with --archive{detail}")


def _validate_archive_flag_combinations(
    args: argparse.Namespace,
    *,
    has_deployment: bool,
    has_app_version: bool,
) -> None:
    if has_app_version:
        if not has_deployment:
            raise ValueError("--app-version requires --deployment.")
        if getattr(args, "create_version", False):
            raise ValueError(
                "--app-version cannot be combined with --create-version."
            )
    _validate_unsupported_archive_flags(args)
    targets = (
        ("--to", getattr(args, "to", None)),
        ("--app-name", getattr(args, "app_name", None)),
    )
    if all(value is not None for _, value in targets):
        raise ValueError(
            "--to and --app-name cannot be combined with --archive; "
            "specify a single target."
        )
    for flag, value in targets:
        if value is not None and not value.strip():
            raise ValueError(
                f"{flag} must be a non-empty app resource name or display name."
            )


def _first_archive_only_flag(args: argparse.Namespace) -> str | None:
    if getattr(args, "deployment", None) is not None:
        return "--deployment"
    if getattr(args, "app_version", None) is not None:
        return "--app-version"
    if getattr(args, "governed_lock", False):
        return "--governed-lock"
    return None


def validate_push_flags(args: argparse.Namespace) -> None:
    """Reject mutually incompatible ``cxas push`` archive/deployment flags."""
    has_archive = getattr(args, "archive", None) is not None
    archive_only_flag = _first_archive_only_flag(args)
    if getattr(args, "patch", False) and (has_archive or archive_only_flag):
        raise ValueError(
            "--patch cannot be combined with --archive, --deployment, "
            "--app-version, or --governed-lock."
        )
    if not has_archive:
        if archive_only_flag is not None:
            raise ValueError(f"{archive_only_flag} requires --archive.")
        return
    if getattr(args, "governed_lock", False) and getattr(
        args, "with_lock", False
    ):
        raise ValueError(
            "--governed-lock cannot be combined with --with-lock "
            "(the archive manifest lock_policy controls locking)."
        )
    _validate_archive_flag_combinations(
        args,
        has_deployment=getattr(args, "deployment", None) is not None,
        has_app_version=getattr(args, "app_version", None) is not None,
    )


def validate_local_deployment_target(
    prepared: PreparedArchivePush,
    args: argparse.Namespace,
    *,
    identifier: str | None = None,
) -> None:
    """Reject locally-detectable deployment/app mismatches before client setup."""
    deployment = prepared.deployment
    if deployment is None:
        return
    target_ident = (
        identifier
        if identifier is not None
        else (getattr(args, "to", None) or getattr(args, "app_name", None))
    )
    if not target_ident:
        local_target: str | None = None
    elif _PROJECTS_PREFIX in target_ident:
        local_target = target_ident
    elif DEPLOYMENTS_SEGMENT in deployment:
        local_target = deployment.rsplit(DEPLOYMENTS_SEGMENT, 1)[0]
    else:
        return
    check_target_ownership(
        deployment,
        local_target,
        concrete_version=prepared.pin_version,
        create_version=prepared.create_version,
    )


def prepare_archive_push(
    archive: str, args: argparse.Namespace
) -> PreparedArchivePush:
    """Validate local archive, descriptor, SHA-256, and pin preconditions."""
    return PreparedArchivePush(
        verified=load_verified_archive(archive),
        deployment=getattr(args, "deployment", None),
        create_version=bool(getattr(args, "create_version", False)),
        app_version=getattr(args, "app_version", None),
    )
