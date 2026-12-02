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

from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    ArtifactDescriptor,
)
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions

if TYPE_CHECKING:
    import argparse

    from cxas_scrapi.core.apps import Apps

BUILD_OUTPUT_MARKER = ".cxas-build-output"
OVERWRITE_CONFLICT_STRATEGY = "OVERWRITE"
DEPLOYMENTS_SEGMENT = "/deployments/"
DRAFT_VERSION_SUFFIX = "/versions/-"
DRAFT_VERSION_LITERALS: tuple[str, ...] = ("-", "versions/-")
ARCHIVE_PUSH_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    TypeError,
    KeyError,
)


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


def validate_pinnable_app_version(app_version: str | None) -> str:
    """Return ``app_version`` when it names a concrete immutable version."""
    if not app_version or not app_version.strip():
        raise ValueError(
            "Cannot pin --deployment without a concrete app_version "
            "(pass --create-version or provide an artifact descriptor "
            "with a concrete app_version)."
        )
    normalized = app_version.strip()
    if normalized in DRAFT_VERSION_LITERALS or normalized.endswith(
        DRAFT_VERSION_SUFFIX
    ):
        raise ValueError(
            f"Refusing to pin --deployment to draft version '{normalized}'; "
            "CES serves the mutable draft at 'versions/-'. Pass "
            "--create-version to create a concrete immutable version first."
        )
    return normalized


def load_verified_archive(
    archive: str,
) -> tuple[bytes, Path, ArtifactDescriptor]:
    """Load an archive ZIP and verify its SHA-256 against ``.artifact.json``."""
    zip_path = Path(archive)
    if not zip_path.is_file():
        raise FileNotFoundError(f"Archive file not found: {zip_path}")
    desc_path = zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    if not desc_path.is_file():
        raise FileNotFoundError(
            f"Artifact descriptor not found: {desc_path} "
            f"(expected sibling descriptor for '{zip_path.name}')"
        )
    descriptor = ArtifactDescriptor.load_json(desc_path)
    app_content = zip_path.read_bytes()
    actual_sha = hashlib.sha256(app_content).hexdigest()
    if actual_sha != descriptor.zip_sha256:
        raise ValueError(
            f"Archive SHA-256 mismatch for '{zip_path}': "
            f"expected {descriptor.zip_sha256}, got {actual_sha}"
        )
    return app_content, desc_path, descriptor


def prepare_archive_push(
    archive: str, args: argparse.Namespace | None
) -> PreparedArchivePush:
    """Validate local archive, descriptor, SHA-256, and pin preconditions."""
    app_content, desc_path, descriptor = load_verified_archive(archive)
    deployment = getattr(args, "deployment", None) if args else None
    create_version = (
        bool(getattr(args, "create_version", False)) if args else False
    )
    if deployment and not create_version:
        validate_pinnable_app_version(descriptor.app_version)
    return PreparedArchivePush(
        app_content=app_content,
        desc_path=desc_path,
        descriptor=descriptor,
        deployment=deployment,
        create_version=create_version,
    )


def _create_pushed_version(
    apps_client: Apps, app_name: str, args: argparse.Namespace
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
    deployment_id = (
        deployment.rsplit(DEPLOYMENTS_SEGMENT, 1)[-1]
        if DEPLOYMENTS_SEGMENT in deployment
        else deployment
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
    created_version: str | None = None
    if ready.create_version and args is not None:
        created_version = _create_pushed_version(apps_client, app_name, args)
        descriptor = replace(descriptor, app_version=created_version)
        descriptor.save_json(ready.desc_path)

    if ready.deployment:
        concrete_version, pinned_name = _pin_deployment_version(
            apps_client,
            app_name,
            ready.deployment,
            created_version or descriptor.app_version,
        )
        descriptor = replace(
            descriptor,
            app_version=concrete_version,
            deployment=pinned_name,
        )
        descriptor.save_json(ready.desc_path)


def push_archive(
    archive: str,
    apps_client: Apps,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    args: argparse.Namespace | None = None,
    *,
    prepared: PreparedArchivePush | None = None,
) -> str | None:
    """Upload a pre-packaged ``.zip`` archive verbatim and update its descriptor."""
    try:
        ready = (
            prepared
            if prepared is not None
            else prepare_archive_push(archive, args)
        )
        app_name = upload_app_bytes(
            apps_client,
            ready.app_content,
            target_app_name=target_app_name,
            identifier=identifier,
            display_name=display_name,
            overwrite=bool(args and getattr(args, "overwrite", False)),
        )
        if app_name:
            _finalize_archive_push(apps_client, app_name, ready, args)
        return app_name
    except ARCHIVE_PUSH_ERRORS as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)
