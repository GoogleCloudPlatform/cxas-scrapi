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
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError

from cxas_scrapi.cli.archive_verify import load_verified_archive
from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import ArtifactDescriptor
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions
from cxas_scrapi.utils.envs import ENV_NAME_VAR

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

    from cxas_scrapi.cli.archive_verify import VerifiedArchive
    from cxas_scrapi.core.apps import Apps

__all__ = [
    "ARCHIVE_PUSH_ERRORS",
    "PreparedArchivePush",
    "prepare_archive_push",
    "push_archive",
    "upload_app_bytes",
    "validate_local_deployment_target",
    "validate_push_flags",
]

_OVERWRITE_CONFLICT_STRATEGY = "OVERWRITE"
_PROJECTS_PREFIX = "projects/"
_DEPLOYMENTS_SEGMENT = "/deployments/"
_VERSIONS_SEGMENT = "/versions/"
_DRAFT_VERSION_SUFFIX = "/versions/-"
_DRAFT_VERSION_LITERALS: tuple[str, ...] = ("-", "versions/-")
ARCHIVE_PUSH_ERRORS = (OSError, ValueError, GoogleAPIError, GoogleAuthError)
_CES_APP_SEGMENTS: tuple[str, str, str] = ("projects", "locations", "apps")
_DEFAULT_ON_CONSOLE_DIFF = "warn"
_UNSUPPORTED_ARCHIVE_BOOL_FLAGS: tuple[tuple[str, str, str], ...] = (
    (
        "lint",
        "--lint",
        "run 'cxas lint' on the app directory before 'cxas package'",
    ),
    ("dry_run", "--dry-run", ""),
    ("allow_protected", "--allow-protected", ""),
    ("with_lock", "--with-lock", ""),
    ("fail_if_version_exists", "--fail-if-version-exists", ""),
)


@dataclass(frozen=True)
class PreparedArchivePush:
    """Verified archive bytes and descriptor ready for CES upload."""

    verified: VerifiedArchive
    deployment: str | None
    create_version: bool
    app_version: str | None = None

    @property
    def effective_app_version(self) -> str | None:
        """Return explicit ``--app-version`` override or descriptor version."""
        if self.app_version is not None:
            return self.app_version
        return self.verified.descriptor.app_version


def _handle_import_result(result: Any, success_verb: str) -> str | None:
    """Wait for an import LRO and exit non-zero on validation warnings."""
    if hasattr(result, "result"):
        print("Waiting for import to complete...")
        app = result.result()
    else:
        app = result

    app_name = getattr(app, "name", None)
    warnings = list(getattr(app, "warnings", None) or [])

    if warnings:
        print(
            f"ERROR: {len(warnings)} resource(s) were rejected by the server "
            "and are not present in the imported app:",
            file=sys.stderr,
        )
        for warning in warnings:
            print(f"  - {warning}", file=sys.stderr)
        print("Fix the reported resources and push again.", file=sys.stderr)
        sys.exit(1)

    suffix = f": {app_name}" if app_name else "."
    print(f"Successfully {success_verb}{suffix}")
    return app_name


def upload_app_bytes(
    apps_client: Apps,
    app_content: bytes,
    *,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    overwrite: bool = False,
    ignore_app_lock: bool = False,
) -> str | None:
    """Upload packaged ZIP bytes to CES and wait for the import LRO."""
    print("Uploading to CES...")
    if target_app_name:
        conflict_strategy = _OVERWRITE_CONFLICT_STRATEGY if overwrite else None
        import_kwargs: dict[str, Any] = {
            "app_name": target_app_name,
            "app_content": app_content,
            "conflict_strategy": conflict_strategy,
        }
        if ignore_app_lock:
            import_kwargs["ignore_app_lock"] = True
        result = apps_client.import_app(**import_kwargs)
    else:
        result = apps_client.import_as_new_app(
            display_name=display_name, app_content=app_content
        )
    return _handle_import_result(
        result, "pushed to" if identifier else "pushed"
    )


def _is_valid_ces_app_name(prefix: str) -> bool:
    """Return ``True`` for ``projects/<p>/locations/<l>/apps/<a>``."""
    parts = prefix.split("/")
    return (
        len(parts) == 6
        and tuple(parts[::2]) == _CES_APP_SEGMENTS
        and all(parts)
        and prefix.split() == [prefix]
    )


def _is_valid_resource_or_id(value: str, segment: str) -> bool:
    """Return ``True`` for a bare ID or ``<app><segment><leaf_id>``."""
    if segment not in value:
        return "/" not in value and value.split() == [value]
    prefix, leaf_id = value.rsplit(segment, 1)
    return (
        _is_valid_ces_app_name(prefix)
        and "/" not in leaf_id
        and leaf_id.split() == [leaf_id]
    )


def _validate_pinnable_app_version(app_version: str | None) -> str:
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
    if _VERSIONS_SEGMENT not in normalized and "/" not in normalized:
        raise ValueError(
            f"app_version '{normalized}' must be a full "
            "'<app>/versions/<version_id>' resource name (pass "
            "--create-version or --app-version with a full resource name)."
        )
    if _VERSIONS_SEGMENT not in normalized or not _is_valid_resource_or_id(
        normalized, _VERSIONS_SEGMENT
    ):
        raise ValueError(
            f"Invalid app_version '{normalized}': expected "
            "'<app>/versions/<version_id>' with a single non-empty "
            "concrete version ID."
        )
    return normalized


def _normalize_deployment_arg(deployment: str) -> str:
    """Validate and trim a ``--deployment`` ID or full resource name."""
    normalized = deployment.strip()
    if not normalized:
        raise ValueError(
            "--deployment must be a non-empty deployment ID or resource name."
        )
    if not _is_valid_resource_or_id(normalized, _DEPLOYMENTS_SEGMENT):
        raise ValueError(
            f"Invalid --deployment '{deployment}': expected a non-empty "
            "deployment ID or '<app>/deployments/<id>' resource name."
        )
    return normalized


def _check_target_ownership(
    deployment: str,
    target_app_name: str | None,
    *,
    concrete_version: str | None,
    create_version: bool,
) -> str:
    """Verify validated ``deployment`` and ``app_version`` match target."""
    has_full_path = _DEPLOYMENTS_SEGMENT in deployment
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
        return deployment
    if (
        has_full_path
        and deployment.rsplit(_DEPLOYMENTS_SEGMENT, 1)[0] != target_app_name
    ):
        raise ValueError(
            f"--deployment '{deployment}' belongs to a different app than "
            f"target '{target_app_name}'."
        )
    if (
        not create_version
        and concrete_version is not None
        and concrete_version.rsplit(_VERSIONS_SEGMENT, 1)[0] != target_app_name
    ):
        raise ValueError(
            f"app_version '{concrete_version}' belongs to a different app "
            f"than target '{target_app_name}'. Pass --create-version or "
            "--app-version for the target app."
        )
    return deployment


def _validate_deployment_target(
    deployment: str,
    target_app_name: str | None,
    *,
    descriptor_app_version: str | None,
    create_version: bool,
) -> str:
    """Validate ``--deployment`` syntax and cross-app compatibility before upload."""
    normalized = _normalize_deployment_arg(deployment)
    concrete_version = (
        _validate_pinnable_app_version(descriptor_app_version)
        if target_app_name is not None and not create_version
        else None
    )
    return _check_target_ownership(
        normalized,
        target_app_name,
        concrete_version=concrete_version,
        create_version=create_version,
    )


def _validate_unsupported_archive_flags(args: argparse.Namespace) -> None:
    if getattr(args, "env_file", None) is not None:
        raise ValueError(
            "--env-file cannot be used with --archive; pass --env-file to "
            "'cxas package' instead so the packaged archive stays verifiable."
        )
    if getattr(args, "env", None) is not None:
        raise ValueError(
            "--env cannot be used with --archive; bake environment "
            "configuration during 'cxas build' or 'cxas package' instead so "
            "the packaged archive stays verifiable."
        )
    if os.environ.get(ENV_NAME_VAR, "").strip():
        raise ValueError(
            f"{ENV_NAME_VAR} cannot be active with --archive; unset "
            f"{ENV_NAME_VAR} and specify the target explicitly (for example "
            "--to)."
        )
    for attr, flag, guidance in _UNSUPPORTED_ARCHIVE_BOOL_FLAGS:
        if getattr(args, attr, False):
            detail = f"; {guidance}." if guidance else "."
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
    elif _DEPLOYMENTS_SEGMENT in deployment:
        local_target = deployment.rsplit(_DEPLOYMENTS_SEGMENT, 1)[0]
    else:
        return
    app_version = prepared.effective_app_version
    _check_target_ownership(
        deployment,
        local_target,
        concrete_version=(
            app_version.strip() if app_version is not None else None
        ),
        create_version=prepared.create_version,
    )


def prepare_archive_push(
    archive: str, args: argparse.Namespace
) -> PreparedArchivePush:
    """Validate local archive, descriptor, SHA-256, and pin preconditions."""
    verified = load_verified_archive(archive)
    deployment = getattr(args, "deployment", None)
    explicit_app_version = getattr(args, "app_version", None)
    create_version = bool(getattr(args, "create_version", False))
    normalized_app_version = (
        _validate_pinnable_app_version(explicit_app_version)
        if explicit_app_version is not None
        else None
    )
    if deployment is not None:
        deployment = _normalize_deployment_arg(deployment)
        if not create_version and normalized_app_version is None:
            _validate_pinnable_app_version(verified.descriptor.app_version)
    return PreparedArchivePush(
        verified=verified,
        deployment=deployment,
        create_version=create_version,
        app_version=normalized_app_version,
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
    deployment_id = deployment.rsplit(_DEPLOYMENTS_SEGMENT, 1)[-1]
    deployments_client = Deployments(app_name=app_name, creds=apps_client.creds)
    updated = deployments_client.update_deployment(
        deployment_id=deployment_id, app_version=concrete_version
    )
    pinned_name = (
        getattr(updated, "name", None)
        or f"{app_name}{_DEPLOYMENTS_SEGMENT}{deployment_id}"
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
    try:
        if ready.create_version:
            version_name = _create_pushed_version(apps_client, app_name, args)
            descriptor = replace(descriptor, app_version=version_name)

        if ready.deployment is None:
            return descriptor, None
        pin_version = ready.app_version or descriptor.app_version
        if not pin_version:
            raise ValueError(
                "Cannot pin --deployment without a concrete app_version."
            )
        concrete_version = _pin_deployment_version(
            apps_client, app_name, ready.deployment, pin_version.strip()
        )
        descriptor = replace(descriptor, app_version=concrete_version)
    except ARCHIVE_PUSH_ERRORS as exc:
        return descriptor, exc
    return descriptor, None


def _descriptor_changed_on_disk(
    ready: PreparedArchivePush, target: Path
) -> bool:
    verified = ready.verified
    if (
        verified.resolved_desc_path != target
        or ArtifactDescriptor.load_json(target) != verified.descriptor
    ):
        return True
    actual_sha = hashlib.sha256(verified.zip_path.read_bytes()).hexdigest()
    return actual_sha != verified.descriptor.zip_sha256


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
        deployment = _validate_deployment_target(
            prepared.deployment,
            target_app_name,
            descriptor_app_version=prepared.effective_app_version,
            create_version=prepared.create_version,
        )
        prepared = replace(prepared, deployment=deployment)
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
