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

"""Archive-backed CES app upload, version creation, and deployment pinning."""

from __future__ import annotations

import hashlib
import os
import sys
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError

from cxas_scrapi.cli.app import upload_app_bytes
from cxas_scrapi.cli.archive_verify import (
    DEPLOYMENTS_SEGMENT,
    check_target_ownership,
    load_verified_archive,
    normalize_deployment_arg,
    validate_pinnable_app_version,
)
from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import ArtifactDescriptor
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions
from cxas_scrapi.utils.envs import ENV_NAME_VAR

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable
    from pathlib import Path

    from cxas_scrapi.cli.archive_verify import VerifiedArchive
    from cxas_scrapi.core.apps import Apps

__all__ = [
    "ARCHIVE_PUSH_ERRORS",
    "PreparedArchivePush",
    "dispatch_archive_push",
    "prepare_archive_push",
    "push_archive",
    "validate_local_deployment_target",
    "validate_push_flags",
]

_PROJECTS_PREFIX = "projects/"
ARCHIVE_PUSH_ERRORS = (OSError, ValueError, GoogleAPIError, GoogleAuthError)
_DEFAULT_ON_CONSOLE_DIFF = "warn"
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
    (
        "env",
        "--env",
        "bake environment configuration during 'cxas build' or "
        "'cxas package' instead so the packaged archive stays verifiable",
    ),
)
_UNSUPPORTED_ARCHIVE_BOOL_FLAGS: tuple[tuple[str, str, str], ...] = (
    (
        "lint",
        "--lint",
        "; run 'cxas lint' on the app directory before 'cxas package'.",
    ),
    ("dry_run", "--dry-run", "."),
    ("allow_protected", "--allow-protected", "."),
    ("with_lock", "--with-lock", "."),
    ("fail_if_version_exists", "--fail-if-version-exists", "."),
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
    if os.environ.get(ENV_NAME_VAR, "").strip():
        raise ValueError(
            f"{ENV_NAME_VAR} cannot be active with --archive; unset "
            f"{ENV_NAME_VAR} and specify the target explicitly (for example "
            "--to)."
        )
    for attr, flag, detail in _UNSUPPORTED_ARCHIVE_BOOL_FLAGS:
        if getattr(args, attr, False):
            raise ValueError(f"{flag} cannot be used with --archive{detail}")
    if getattr(args, "on_console_diff", None) not in (
        None,
        _DEFAULT_ON_CONSOLE_DIFF,
    ):
        raise ValueError("--on-console-diff cannot be used with --archive.")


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


def validate_push_flags(args: argparse.Namespace) -> None:
    """Reject mutually incompatible ``cxas push`` archive/deployment flags."""
    has_archive = getattr(args, "archive", None) is not None
    has_deployment = getattr(args, "deployment", None) is not None
    has_app_version = getattr(args, "app_version", None) is not None
    has_archive_opt = any((has_archive, has_deployment, has_app_version))
    if getattr(args, "patch", False) and has_archive_opt:
        raise ValueError(
            "--patch cannot be combined with --archive, --deployment, or "
            "--app-version."
        )
    if has_deployment and not has_archive:
        raise ValueError("--deployment requires --archive.")
    if has_app_version and not has_archive:
        raise ValueError("--app-version requires --archive.")
    if has_archive:
        _validate_archive_flag_combinations(
            args, has_deployment=has_deployment, has_app_version=has_app_version
        )


def validate_local_deployment_target(
    prepared: PreparedArchivePush, args: argparse.Namespace
) -> None:
    """Reject locally-detectable deployment/app mismatches before client setup."""
    deployment = prepared.deployment
    if deployment is None:
        return
    identifier = getattr(args, "to", None) or getattr(args, "app_name", None)
    if not identifier:
        local_target: str | None = None
    elif _PROJECTS_PREFIX in identifier:
        local_target = identifier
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


def _create_pushed_version(
    apps_client: Apps,
    app_name: str,
    args: argparse.Namespace | None = None,
) -> str:
    """Create an AppVersion for ``app_name`` and record it on ``args``."""
    print(f"Creating version for {app_name}...")
    versions_client = Versions(app_name=app_name, creds=apps_client.creds)
    version_display_name = (
        getattr(args, "version_name", None)
        or f"import-{time.strftime('%Y%m%d%H%M%S')}"
    )
    version_description = getattr(args, "version_description", None)
    version = versions_client.create_version(
        display_name=version_display_name, description=version_description
    )
    version_name = version.name
    print(
        f"Created app version: {version_name} "
        f"with display name {version_display_name}"
    )
    if args is not None:
        args.created_version_name = version_name
    return version_name


def _pin_deployment_version(
    apps_client: Apps,
    app_name: str,
    deployment: str,
    concrete_version: str,
) -> str:
    """Pin a validated ``deployment`` to a concrete ``app_version``."""
    deployment_id = deployment.rsplit(DEPLOYMENTS_SEGMENT, 1)[-1]
    deployments_client = Deployments(app_name=app_name, creds=apps_client.creds)
    updated = deployments_client.update_deployment(
        deployment_id=deployment_id, app_version=concrete_version
    )
    pinned_name = (
        getattr(updated, "name", None)
        or f"{app_name}{DEPLOYMENTS_SEGMENT}{deployment_id}"
    )
    print(f"Pinned deployment {pinned_name} to {concrete_version}")
    return concrete_version


def _run_post_upload_steps(
    apps_client: Apps,
    app_name: str,
    ready: PreparedArchivePush,
    args: argparse.Namespace | None,
) -> tuple[ArtifactDescriptor, Exception | None]:
    """Run version creation and/or deployment pinning after upload."""
    descriptor = ready.verified.descriptor
    pin_version = ready.pin_version
    try:
        if ready.create_version:
            pin_version = _create_pushed_version(apps_client, app_name, args)
            descriptor = replace(descriptor, app_version=pin_version)
        if ready.deployment is not None and pin_version is not None:
            concrete_version = _pin_deployment_version(
                apps_client, app_name, ready.deployment, pin_version
            )
            descriptor = replace(descriptor, app_version=concrete_version)
    except ARCHIVE_PUSH_ERRORS as exc:
        return descriptor, exc
    return descriptor, None


def _descriptor_changed_on_disk(
    ready: PreparedArchivePush, target: Path
) -> bool:
    verified = ready.verified
    return (
        verified.resolved_desc_path != target
        or ArtifactDescriptor.load_json(target) != verified.descriptor
        or hashlib.sha256(verified.zip_path.read_bytes()).hexdigest()
        != verified.descriptor.zip_sha256
    )


def _persist_descriptor_update(
    ready: PreparedArchivePush, descriptor: ArtifactDescriptor
) -> OSError | ValueError | None:
    verified = ready.verified
    if descriptor == verified.descriptor:
        return None
    try:
        # A build publishes by replacing the entire output directory.
        build_dirs = (
            (verified.resolved_desc_path.parent,)
            if verified.descriptor.member is not None
            else ()
        )
        with artifact_lock(verified.zip_path, verified.desc_path, *build_dirs):
            save_target = verified.desc_path.resolve(strict=True)
            if _descriptor_changed_on_disk(ready, save_target):
                print(
                    f"Warning: {verified.desc_path} changed on disk during "
                    f"push; not recording app_version={descriptor.app_version}.",
                    file=sys.stderr,
                )
                return None
            descriptor.save_json(save_target)
    except (OSError, ValueError) as exc:
        return exc
    return None


def _finalize_archive_push(
    apps_client: Apps,
    app_name: str | None,
    ready: PreparedArchivePush,
    args: argparse.Namespace | None,
) -> None:
    """Create an AppVersion and/or pin a deployment, persisting updates."""
    if not app_name:
        raise ValueError(
            "Uploaded archive, but the import did not return an app "
            "resource name; cannot run --create-version or --deployment."
        )
    descriptor, post_error = _run_post_upload_steps(
        apps_client, app_name, ready, args
    )
    save_error = _persist_descriptor_update(ready, descriptor)
    desc_path = ready.verified.desc_path

    if post_error is not None:
        detail = (
            f"{post_error} (also failed to update {desc_path}: {save_error})"
            if save_error is not None
            else str(post_error)
        )
        raise ValueError(
            f"Uploaded archive to {app_name}, "
            f"but post-upload step failed: {detail}"
        ) from post_error
    if save_error is not None:
        raise ValueError(
            f"Uploaded archive to {app_name}, "
            f"but failed to update {desc_path}: {save_error}"
        ) from save_error


def push_archive(
    prepared: PreparedArchivePush,
    apps_client: Apps,
    *,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    args: argparse.Namespace | None = None,
) -> str | None:
    """Upload a verified ``.zip`` archive verbatim and update its descriptor."""
    if prepared.deployment is not None:
        check_target_ownership(
            prepared.deployment,
            target_app_name,
            concrete_version=prepared.pin_version,
            create_version=prepared.create_version,
        )
    member = prepared.verified.descriptor.member
    if member is not None:
        parts = [f"profile={member.profile_id}"]
        if member.channel is not None:
            parts.append(f"channel={member.channel}")
        parts.append(f"env={member.environment}")
        print(
            f"Archive member: {', '.join(parts)} "
            f"(target: {target_app_name or display_name})"
        )
    app_name = upload_app_bytes(
        apps_client,
        prepared.verified.app_content,
        target_app_name=target_app_name,
        identifier=identifier,
        display_name=display_name,
        overwrite=bool(args and getattr(args, "overwrite", False)),
    )
    if prepared.create_version or prepared.deployment is not None:
        _finalize_archive_push(
            apps_client, app_name or target_app_name, prepared, args
        )
    return app_name


def dispatch_archive_push(
    args: argparse.Namespace,
    resolve_target: Callable[
        [str | None, str | None, argparse.Namespace],
        tuple[Apps, str | None, str],
    ],
) -> str | None:
    """Validate flags, prepare, resolve target, and upload ``--archive``."""
    try:
        validate_push_flags(args)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    archive = args.archive
    try:
        prepared = prepare_archive_push(archive, args)
        validate_local_deployment_target(prepared, args)
        print(f"Pushing archive {archive}...")
        identifier = getattr(args, "to", None) or getattr(
            args, "app_name", None
        )
        apps_client, app_name, display_name = resolve_target(
            identifier, getattr(args, "display_name", None), args
        )
        return push_archive(
            prepared,
            apps_client,
            target_app_name=app_name,
            identifier=identifier,
            display_name=display_name,
            args=args,
        )
    except ARCHIVE_PUSH_ERRORS as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)
