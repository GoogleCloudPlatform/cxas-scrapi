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
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.api_core.exceptions import GoogleAPIError

from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    ArtifactDescriptor,
)
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions

if TYPE_CHECKING:
    import argparse

    from cxas_scrapi.core.apps import Apps

OVERWRITE_CONFLICT_STRATEGY = "OVERWRITE"
PROJECTS_PREFIX = "projects/"
DEPLOYMENTS_SEGMENT = "/deployments/"
VERSIONS_SEGMENT = "/versions/"
DRAFT_VERSION_SUFFIX = "/versions/-"
DRAFT_VERSION_LITERALS: tuple[str, ...] = ("-", "versions/-")
ARCHIVE_PUSH_ERRORS = (OSError, ValueError, GoogleAPIError)


@dataclass(frozen=True)
class PreparedArchivePush:
    """Verified archive bytes and descriptor ready for CES upload."""

    app_content: bytes
    desc_path: Path
    descriptor: ArtifactDescriptor
    deployment: str | None
    create_version: bool


def handle_import_result(result: Any, success_verb: str) -> str | None:
    """Wait for an import LRO and report the outcome.

    The server excludes any resource that fails validation from the imported
    app and records the reason in ``ImportAppResponse.warnings``. Those
    messages are the only indication that part of the import did not land, so
    they are reported on stderr and treated as a failure rather than being
    discarded behind a success message.
    """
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
        print(
            "Fix the reported resources and push again.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(
        f"Successfully {success_verb}: {app_name}"
        if app_name
        else f"Successfully {success_verb}."
    )
    return app_name


def upload_app_bytes(
    apps_client: Apps,
    app_content: bytes,
    *,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    overwrite: bool = False,
) -> str | None:
    """Upload packaged ZIP bytes to CES and wait for the import LRO."""
    print("Uploading to CES...")
    if target_app_name:
        conflict_strategy = OVERWRITE_CONFLICT_STRATEGY if overwrite else None
        result = apps_client.import_app(
            app_name=target_app_name,
            app_content=app_content,
            conflict_strategy=conflict_strategy,
        )
    else:
        result = apps_client.import_as_new_app(
            display_name=display_name, app_content=app_content
        )
    return handle_import_result(result, "pushed to" if identifier else "pushed")


def _is_valid_resource_or_id(value: str, segment: str) -> bool:
    """Return ``True`` for a bare ID or ``<prefix><segment><leaf_id>``."""
    if segment not in value:
        return "/" not in value
    prefix, leaf_id = value.rsplit(segment, 1)
    return bool(
        prefix
        and segment not in prefix
        and leaf_id
        and "/" not in leaf_id
        and leaf_id == leaf_id.strip()
    )


def validate_pinnable_app_version(app_version: str | None) -> str:
    """Return ``app_version`` when it names a concrete immutable version."""
    normalized = (app_version or "").strip()
    if not normalized:
        reason = (
            "Cannot pin --deployment without a concrete app_version "
            "(pass --create-version or provide an artifact descriptor "
            "with a concrete app_version)."
        )
    elif normalized in DRAFT_VERSION_LITERALS or normalized.endswith(
        DRAFT_VERSION_SUFFIX
    ):
        reason = (
            f"Refusing to pin --deployment to draft version '{normalized}'; "
            "CES serves the mutable draft at 'versions/-'. Pass "
            "--create-version to create a concrete immutable version first."
        )
    elif not _is_valid_resource_or_id(normalized, VERSIONS_SEGMENT):
        reason = (
            f"Invalid app_version '{normalized}': expected a version ID or "
            "'<app>/versions/<version_id>' with a single non-empty "
            "concrete version ID."
        )
    else:
        return normalized
    raise ValueError(reason)


def _resolve_archive_paths(archive: str) -> tuple[Path, Path]:
    """Validate ``archive`` and locate its sibling ``.artifact.json`` file."""
    if not archive or not archive.strip():
        raise ValueError("--archive must be a non-empty file path.")
    zip_path = Path(archive)
    if not zip_path.is_file():
        raise FileNotFoundError(f"Archive file not found: {zip_path}")
    desc_path = zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    if not desc_path.is_file():
        raise FileNotFoundError(
            f"Artifact descriptor not found: {desc_path} "
            f"(expected sibling descriptor for '{zip_path.name}')"
        )
    return zip_path, desc_path


def load_verified_archive(
    archive: str,
) -> tuple[bytes, Path, ArtifactDescriptor]:
    """Load an archive ZIP and verify its SHA-256 against ``.artifact.json``."""
    zip_path, desc_path = _resolve_archive_paths(archive)
    descriptor = ArtifactDescriptor.load_json(desc_path)
    app_content = zip_path.read_bytes()
    actual_sha = hashlib.sha256(app_content).hexdigest()
    if actual_sha != descriptor.zip_sha256:
        raise ValueError(
            f"Archive SHA-256 mismatch for '{zip_path}': "
            f"expected {descriptor.zip_sha256}, got {actual_sha}"
        )
    return app_content, desc_path, descriptor


def _normalize_deployment_arg(deployment: str) -> str:
    """Validate and trim a ``--deployment`` ID or full resource name."""
    normalized = deployment.strip()
    if not normalized:
        reason = (
            "--deployment must be a non-empty deployment ID or resource name."
        )
    elif not _is_valid_resource_or_id(normalized, DEPLOYMENTS_SEGMENT):
        reason = (
            f"Invalid --deployment '{deployment}': expected a non-empty "
            "deployment ID or '<app>/deployments/<id>' resource name."
        )
    else:
        return normalized
    raise ValueError(reason)


def _validate_new_app_deployment(
    normalized: str, *, has_full_path: bool, create_version: bool
) -> str:
    if has_full_path:
        reason = (
            f"--deployment '{normalized}' specifies an existing app "
            "resource and cannot be used when importing a new app."
        )
    elif not create_version:
        reason = (
            "Cannot pin --deployment on a newly created app without "
            "--create-version (a prior app's app_version cannot be reused)."
        )
    else:
        return normalized
    raise ValueError(reason)


def validate_deployment_target(
    deployment: str,
    target_app_name: str | None,
    *,
    descriptor_app_version: str | None,
    create_version: bool,
) -> str:
    """Validate ``--deployment`` syntax and cross-app compatibility before upload."""
    normalized = _normalize_deployment_arg(deployment)
    has_full_path = DEPLOYMENTS_SEGMENT in normalized
    if target_app_name is None:
        return _validate_new_app_deployment(
            normalized,
            has_full_path=has_full_path,
            create_version=create_version,
        )

    if (
        has_full_path
        and normalized.rsplit(DEPLOYMENTS_SEGMENT, 1)[0] != target_app_name
    ):
        raise ValueError(
            f"--deployment '{normalized}' belongs to a different app than "
            f"target '{target_app_name}'."
        )
    if create_version:
        return normalized

    concrete = validate_pinnable_app_version(descriptor_app_version)
    if (
        VERSIONS_SEGMENT not in concrete
        or concrete.rsplit(VERSIONS_SEGMENT, 1)[0] != target_app_name
    ):
        raise ValueError(
            f"Artifact descriptor app_version '{concrete}' belongs to a "
            f"different app than target '{target_app_name}'. "
            "Pass --create-version to create a version on the target app."
        )
    return normalized


def validate_push_flags(args: argparse.Namespace) -> None:
    """Reject mutually incompatible ``cxas push`` archive/deployment flags."""
    has_archive = getattr(args, "archive", None) is not None
    has_deployment = getattr(args, "deployment", None) is not None
    has_env_file = getattr(args, "env_file", None) is not None
    is_patch = bool(getattr(args, "patch", False))
    conflicts: tuple[tuple[bool, str], ...] = (
        (
            is_patch and (has_archive or has_deployment),
            "--patch cannot be combined with --archive or --deployment.",
        ),
        (
            has_deployment and not has_archive,
            "--deployment requires --archive.",
        ),
        (
            has_archive and has_env_file,
            "--env-file cannot be used with --archive; pass --env-file to "
            "'cxas package' instead so the packaged archive stays verifiable.",
        ),
    )
    for violated, message in conflicts:
        if violated:
            raise ValueError(message)


def validate_local_deployment_target(
    prepared: PreparedArchivePush, args: argparse.Namespace
) -> None:
    """Reject locally-detectable deployment/app mismatches before client setup."""
    if prepared.deployment is None:
        return
    to_arg = getattr(args, "to", None)
    app_name_arg = getattr(args, "app_name", None)
    identifier = to_arg or app_name_arg
    if not identifier:
        local_target: str | None = None
    elif PROJECTS_PREFIX in identifier and PROJECTS_PREFIX in (
        app_name_arg or to_arg
    ):
        local_target = app_name_arg or to_arg
    else:
        return
    validate_deployment_target(
        prepared.deployment,
        local_target,
        descriptor_app_version=prepared.descriptor.app_version,
        create_version=prepared.create_version,
    )


def prepare_archive_push(
    archive: str, args: argparse.Namespace | None
) -> PreparedArchivePush:
    """Validate local archive, descriptor, SHA-256, and pin preconditions."""
    app_content, desc_path, descriptor = load_verified_archive(archive)
    deployment = getattr(args, "deployment", None) if args is not None else None
    create_version = (
        bool(getattr(args, "create_version", False))
        if args is not None
        else False
    )
    if deployment is not None:
        deployment = _normalize_deployment_arg(deployment)
        if not create_version:
            validate_pinnable_app_version(descriptor.app_version)
    return PreparedArchivePush(
        app_content=app_content,
        desc_path=desc_path,
        descriptor=descriptor,
        deployment=deployment,
        create_version=create_version,
    )


def create_pushed_version(
    apps_client: Apps,
    app_name: str,
    args: argparse.Namespace | None = None,
) -> str:
    """Create an AppVersion for ``app_name`` and record it on ``args``."""
    print(f"Creating version for {app_name}...")
    versions_client = Versions(
        app_name=app_name,
        creds=apps_client.creds,
    )
    version_display_name = (
        getattr(args, "version_name", None)
        or f"import-{time.strftime('%Y%m%d%H%M%S')}"
    )
    description = getattr(args, "version_description", None)
    version = versions_client.create_version(
        display_name=version_display_name,
        description=description,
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
    app_version: str | None,
) -> tuple[str, str]:
    """Pin ``deployment`` to a concrete ``app_version`` via ``Deployments``."""
    concrete_version = validate_pinnable_app_version(app_version)
    normalized = _normalize_deployment_arg(deployment)
    deployment_id = (
        normalized.rsplit(DEPLOYMENTS_SEGMENT, 1)[-1]
        if DEPLOYMENTS_SEGMENT in normalized
        else normalized
    )
    deployments_client = Deployments(
        app_name=app_name,
        creds=apps_client.creds,
    )
    updated = deployments_client.update_deployment(
        deployment_id=deployment_id,
        app_version=concrete_version,
    )
    pinned_name = (
        getattr(updated, "name", None)
        or f"{app_name}{DEPLOYMENTS_SEGMENT}{deployment_id}"
    )
    print(f"Pinned deployment {pinned_name} to {concrete_version}")
    return concrete_version, pinned_name


def _finalize_archive_push(
    apps_client: Apps,
    app_name: str,
    ready: PreparedArchivePush,
    args: argparse.Namespace | None,
) -> None:
    """Create an AppVersion and/or pin a deployment, persisting updates."""
    descriptor = ready.descriptor
    post_error: Exception | None = None
    try:
        if ready.create_version:
            version_name = create_pushed_version(apps_client, app_name, args)
            # A prior deployment pin refers to an older version (possibly of
            # another app); drop it until a pin for the new version succeeds.
            descriptor = replace(
                descriptor, app_version=version_name, deployment=None
            )

        if ready.deployment is not None:
            concrete_version, pinned_name = _pin_deployment_version(
                apps_client,
                app_name,
                ready.deployment,
                descriptor.app_version,
            )
            descriptor = replace(
                descriptor,
                app_version=concrete_version,
                deployment=pinned_name,
            )
    except ARCHIVE_PUSH_ERRORS as exc:
        post_error = exc

    save_error: OSError | None = None
    try:
        if descriptor != ready.descriptor:
            descriptor.save_json(ready.desc_path)
    except OSError as exc:
        save_error = exc

    if post_error is not None:
        detail = (
            f"{post_error} (also failed to update {ready.desc_path}: "
            f"{save_error})"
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
            f"but failed to update {ready.desc_path}: {save_error}"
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
        validate_deployment_target(
            prepared.deployment,
            target_app_name,
            descriptor_app_version=prepared.descriptor.app_version,
            create_version=prepared.create_version,
        )
    app_name = upload_app_bytes(
        apps_client,
        prepared.app_content,
        target_app_name=target_app_name,
        identifier=identifier,
        display_name=display_name,
        overwrite=bool(args and getattr(args, "overwrite", False)),
    )
    if prepared.create_version or prepared.deployment is not None:
        resolved_app_name = app_name or target_app_name
        if not resolved_app_name:
            raise ValueError(
                "Uploaded archive, but the import did not return an app "
                "resource name; cannot run --create-version or --deployment."
            )
        _finalize_archive_push(apps_client, resolved_app_name, prepared, args)
    return app_name
