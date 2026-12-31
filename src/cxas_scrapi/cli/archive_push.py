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
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError

from cxas_scrapi.cli.app import (
    atomic_push_lock,
    enforce_push_gates,
    fetch_existing_app_state,
    resolve_push_target,
)
from cxas_scrapi.cli.app_lock import (
    is_managed_policy_lock,
    resolve_archive_lock_intent,
    resolve_governed_lock_policy,
)
from cxas_scrapi.cli.archive_verify import (
    DEPLOYMENTS_SEGMENT,
    PreparedArchivePush,
    build_output_lock_dirs,
    check_member_deployment_match,
    check_target_ownership,
    prepare_archive_push,
    validate_local_deployment_target,
    validate_push_flags,
)
from cxas_scrapi.cli.distribution_sync_cli import (
    preflight_archive_brand_sync,
    sync_archive_brand_deployments,
)
from cxas_scrapi.cli.push_common import (
    guard_push_protected,
    lock_new_app,
    preserved_cxas_metadata,
    resolve_distribution_target,
    resolve_push_env,
    upload_app_bytes,
)
from cxas_scrapi.collab.drift import record_last_push
from cxas_scrapi.collab.metadata import (
    LOCK_POLICY_KEY,
    AppMetadataStore,
    ConcurrentModificationError,
    LockHeldError,
    current_user,
    decode_cxas_keys,
)
from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import ArtifactDescriptor
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from cxas_scrapi.cli.app import ExistingAppState
    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.utils.envs import ResolvedEnv

    _CxasPayload = dict[str, Any]
    _CxasMapping = Mapping[str, Any]

__all__ = [
    "ARCHIVE_PUSH_ERRORS",
    "PreparedArchivePush",
    "dispatch_archive_push",
    "prepare_archive_push",
    "push_archive",
    "validate_local_deployment_target",
    "validate_push_flags",
]

_DEFAULT_ON_CONSOLE_DIFF = "warn"
ARCHIVE_PUSH_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    GoogleAPIError,
    GoogleAuthError,
    LockHeldError,
    ConcurrentModificationError,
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
    actual_display = getattr(version, "display_name", None)
    if (
        isinstance(actual_display, str)
        and actual_display
        and actual_display != version_display_name
    ):
        print(
            "Warning: CES deduplicated version creation because the draft is "
            f"unchanged since existing version '{actual_display}' "
            f"({version_name}); requested version name "
            f"'{version_display_name}' was not applied.",
            file=sys.stderr,
        )
    print(
        f"Created app version: {version_name} "
        f"with display name {actual_display or version_display_name}"
    )
    if args is not None:
        args.created_version_name = version_name
    return version_name


def _pin_deployment_version(
    apps_client: Apps,
    app_name: str,
    deployment: str,
    concrete_version: str,
) -> None:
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


def _restore_archive_metadata(
    meta_store: AppMetadataStore | None,
    app_name: str | None,
    desired: _CxasMapping,
    *,
    force_sanitize: bool = False,
) -> None:
    if (
        meta_store is None
        or not app_name
        or (not desired and not force_sanitize)
    ):
        return

    def _apply(current: _CxasPayload) -> None:
        current.clear()
        current.update(desired)

    try:
        # Skip the lock check when stripping stale cxas.* metadata (including
        # any foreign cxas.lock) imported from the archive itself.
        meta_store.update(_apply, check_lock=not force_sanitize)
    except ARCHIVE_PUSH_ERRORS as exc:
        raise ValueError(
            f"Uploaded archive to {app_name}, "
            f"but failed to restore cxas.* metadata: {exc}"
        ) from exc


def _record_archive_baseline(
    meta_store: AppMetadataStore | None,
    app_name: str | None,
    caller: str,
    *,
    quiet: bool = False,
) -> None:
    if meta_store is None or not app_name:
        return
    try:
        record_last_push(app_name, store=meta_store, user=caller)
    except ARCHIVE_PUSH_ERRORS as exc:
        if not quiet:
            print(
                f"Warning: Could not record cxas.last_push baseline: {exc}",
                file=sys.stderr,
            )


def _run_post_upload_steps(
    apps_client: Apps,
    app_name: str,
    ready: PreparedArchivePush,
    args: argparse.Namespace | None,
    *,
    env: ResolvedEnv | None = None,
    clear_ephemeral_lock: Callable[[], None] | None = None,
) -> tuple[ArtifactDescriptor, Exception | None]:
    """Run version creation and/or deployment pinning after upload."""
    descriptor = ready.verified.descriptor
    pin_version = ready.pin_version
    try:
        if ready.create_version:
            if clear_ephemeral_lock is not None:
                clear_ephemeral_lock()
            pin_version = _create_pushed_version(apps_client, app_name, args)
            descriptor = replace(descriptor, app_version=pin_version)
        if ready.deployment is not None and pin_version is not None:
            _pin_deployment_version(
                apps_client, app_name, ready.deployment, pin_version
            )
        if ready.sync_deployments and pin_version is not None:
            sync_archive_brand_deployments(
                ready, env, apps_client, app_name, pin_version
            )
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
) -> OSError | ValueError | RuntimeError | None:
    verified = ready.verified
    if descriptor == verified.descriptor:
        return None
    try:
        # A single-target build publishes by replacing its output directory.
        build_dirs = build_output_lock_dirs(
            verified.zip_path.resolve().parent,
            verified.resolved_desc_path.parent,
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
    except (OSError, ValueError, RuntimeError) as exc:
        return exc
    return None


def _finalize_archive_push(
    apps_client: Apps,
    app_name: str | None,
    ready: PreparedArchivePush,
    args: argparse.Namespace | None,
    *,
    env: ResolvedEnv | None = None,
    meta_store: AppMetadataStore | None = None,
    caller: str = "",
    clear_ephemeral_lock: Callable[[], None] | None = None,
) -> None:
    """Create an AppVersion and/or pin a deployment, persisting updates."""
    if not app_name:
        raise ValueError(
            "Uploaded archive, but the import did not return an app "
            "resource name; cannot run --create-version or --deployment."
        )
    descriptor, post_error = _run_post_upload_steps(
        apps_client,
        app_name,
        ready,
        args,
        env=env,
        clear_ephemeral_lock=clear_ephemeral_lock,
    )
    save_error = _persist_descriptor_update(ready, descriptor)
    _record_archive_baseline(
        meta_store,
        app_name,
        caller,
        quiet=bool(post_error or save_error),
    )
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


def _print_member_banner(
    prepared: PreparedArchivePush, target_label: str | None
) -> None:
    member = prepared.verified.descriptor.member
    if member is None:
        return
    parts = [f"profile={member.profile_id}"]
    if member.channel is not None:
        parts.append(f"channel={member.channel}")
    parts.append(f"env={member.environment}")
    print(f"Archive member: {', '.join(parts)} (target: {target_label})")


def _resolve_post_store(
    apps_client: Apps,
    effective_app: str | None,
    target_app_name: str | None,
    meta_store: AppMetadataStore | None,
    caller: str,
) -> AppMetadataStore | None:
    if not effective_app:
        return None
    if meta_store is not None and effective_app == target_app_name:
        return meta_store
    return AppMetadataStore(effective_app, apps=apps_client, user=caller)


def _restore_post_import_metadata(
    apps_client: Apps,
    prepared: PreparedArchivePush,
    *,
    app_name: str | None,
    target_app_name: str | None,
    meta_store: AppMetadataStore | None,
    existing_state: ExistingAppState,
    active_push_lock: _CxasPayload | None,
    caller: str,
    create_version: bool,
    strip_lock_policy: bool = False,
) -> tuple[str | None, AppMetadataStore | None]:
    effective_app = app_name or target_app_name
    effective_store = _resolve_post_store(
        apps_client, effective_app, target_app_name, meta_store, caller
    )
    desired_meta: _CxasPayload = {}
    if existing_state.exists:
        staged_meta, _ = preserved_cxas_metadata(
            existing_state.metadata,
            active_lock=active_push_lock,
            create_version=create_version,
            was_natively_locked=existing_state.native_locked,
        )
        desired_meta = decode_cxas_keys(staged_meta)
        if strip_lock_policy:
            desired_meta.pop(LOCK_POLICY_KEY, None)
    _restore_archive_metadata(
        effective_store,
        effective_app,
        desired_meta,
        force_sanitize=prepared.verified.has_cxas_metadata,
    )
    return effective_app, effective_store


def _complete_archive_upload(
    apps_client: Apps,
    prepared: PreparedArchivePush,
    args: argparse.Namespace | None,
    *,
    app_name: str | None,
    target_app_name: str | None,
    meta_store: AppMetadataStore | None,
    existing_state: ExistingAppState,
    active_push_lock: _CxasPayload | None,
    clear_ephemeral_lock: Callable[[], None],
    caller: str,
    want_locked: bool,
    env: ResolvedEnv | None = None,
    strip_lock_policy: bool = False,
) -> None:
    effective_app, effective_store = _restore_post_import_metadata(
        apps_client,
        prepared,
        app_name=app_name,
        target_app_name=target_app_name,
        meta_store=meta_store,
        existing_state=existing_state,
        active_push_lock=active_push_lock,
        caller=caller,
        create_version=prepared.create_version,
        strip_lock_policy=strip_lock_policy,
    )
    try:
        if (
            prepared.create_version
            or prepared.deployment is not None
            or prepared.sync_deployments
        ):
            _finalize_archive_push(
                apps_client,
                effective_app,
                prepared,
                args,
                env=env,
                meta_store=effective_store,
                caller=caller,
                clear_ephemeral_lock=clear_ephemeral_lock,
            )
        else:
            _record_archive_baseline(effective_store, effective_app, caller)
    finally:
        if want_locked and app_name and not target_app_name:
            lock_new_app(apps_client, app_name, caller)


def push_archive(
    prepared: PreparedArchivePush,
    apps_client: Apps,
    *,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    args: argparse.Namespace | None = None,
    env: ResolvedEnv | None = None,
    governed_desired_lock: bool | None = None,
) -> str | None:
    """Upload a verified ``.zip`` archive verbatim and update its descriptor."""
    if prepared.deployment is not None:
        check_member_deployment_match(
            prepared.verified.descriptor.member, prepared.deployment
        )
        check_target_ownership(
            prepared.deployment,
            target_app_name,
            concrete_version=prepared.pin_version,
            create_version=prepared.create_version,
        )
    if prepared.sync_deployments:
        preflight_archive_brand_sync(
            prepared, env, target_app_name=target_app_name
        )
    want_locked, desired_lock = resolve_archive_lock_intent(
        args, env, governed_desired_lock=governed_desired_lock
    )
    with_lock = want_locked and bool(target_app_name)
    on_console_diff = (
        getattr(args, "on_console_diff", None) or _DEFAULT_ON_CONSOLE_DIFF
    )
    caller = current_user()
    existing_state = fetch_existing_app_state(apps_client, target_app_name)
    meta_store = (
        AppMetadataStore(target_app_name, apps=apps_client, user=caller)
        if target_app_name
        else None
    )
    is_managed_unlock = bool(
        desired_lock is False
        and target_app_name
        and is_managed_policy_lock(
            existing_state.metadata,
            native_locked=existing_state.native_locked,
            active_lock=existing_state.active_lock,
        )
    )
    strip_lock_policy = desired_lock is False
    enforce_push_gates(
        app_name=target_app_name,
        meta_store=meta_store,
        existing_meta=existing_state.metadata,
        is_natively_locked=existing_state.native_locked,
        active_lock=existing_state.active_lock,
        caller=caller,
        with_lock=with_lock,
        on_console_diff=on_console_diff,
        app_exists=existing_state.exists,
        allow_managed_unlock=is_managed_unlock,
    )
    if (
        desired_lock is False
        and target_app_name
        and existing_state.active_lock is not None
        and existing_state.active_lock.get("by") == caller
    ):
        print(
            f"Keeping caller's active cxas app-lock lease on {target_app_name}."
        )
    _print_member_banner(prepared, target_app_name or display_name)
    with atomic_push_lock(
        meta_store=meta_store,
        with_lock=with_lock or is_managed_unlock,
        was_natively_locked=existing_state.native_locked,
        active_lock=existing_state.active_lock,
        caller=caller,
        unlock_on_success=is_managed_unlock,
    ) as (ignore_app_lock, active_push_lock, clear_ephemeral_lock):

        def _restore_on_warnings(imported_app: str | None) -> None:
            _restore_post_import_metadata(
                apps_client,
                prepared,
                app_name=imported_app,
                target_app_name=target_app_name,
                meta_store=meta_store,
                existing_state=existing_state,
                active_push_lock=active_push_lock,
                caller=caller,
                create_version=False,
                strip_lock_policy=strip_lock_policy,
            )

        app_name = upload_app_bytes(
            apps_client,
            prepared.verified.app_content,
            target_app_name=target_app_name,
            identifier=identifier,
            display_name=display_name,
            overwrite=bool(getattr(args, "overwrite", False)),
            ignore_app_lock=ignore_app_lock,
            on_warnings=_restore_on_warnings,
        )
        _complete_archive_upload(
            apps_client,
            prepared,
            args,
            app_name=app_name,
            target_app_name=target_app_name,
            meta_store=meta_store,
            existing_state=existing_state,
            active_push_lock=active_push_lock,
            clear_ephemeral_lock=clear_ephemeral_lock,
            caller=caller,
            want_locked=want_locked,
            env=env,
            strip_lock_policy=strip_lock_policy,
        )
    return app_name


def dispatch_archive_push(args: argparse.Namespace) -> str | None:
    """Validate flags, prepare, resolve target, and upload ``--archive``."""
    try:
        validate_push_flags(args)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    has_explicit_id = bool(
        getattr(args, "to", None) or getattr(args, "app_name", None)
    )
    has_explicit_display_name = bool(getattr(args, "display_name", None))
    explicit_project_id = getattr(args, "project_id", None)
    explicit_location = getattr(args, "location", None)

    push_env = resolve_push_env(args, include_local_paths=False)
    guard_push_protected(
        push_env.env, args, already_guarded=push_env.already_guarded
    )

    archive = args.archive
    try:
        prepared = prepare_archive_push(archive, args)
        governed_desired_lock: bool | None = None
        if getattr(args, "governed_lock", False):
            try:
                governed_desired_lock = resolve_governed_lock_policy(
                    prepared.verified.app_content,
                    env=push_env.env,
                    is_ephemeral=push_env.is_ephemeral,
                )
            except ValueError as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)
        identifier = resolve_distribution_target(
            push_env,
            prepared.verified.descriptor.member,
            args,
            has_explicit_id=has_explicit_id,
            has_explicit_display_name=has_explicit_display_name,
            explicit_project_id=explicit_project_id,
            explicit_location=explicit_location,
        )
        validate_local_deployment_target(prepared, args, identifier=identifier)
        if prepared.sync_deployments:
            preflight_archive_brand_sync(
                prepared, push_env, target_app_name=identifier
            )
        print(f"Pushing archive {archive}...")
        apps_client, app_name, display_name = resolve_push_target(
            identifier, push_env.display_name_arg, args
        )
        return push_archive(
            prepared,
            apps_client,
            target_app_name=app_name,
            identifier=identifier,
            display_name=display_name,
            args=args,
            env=push_env.env,
            governed_desired_lock=governed_desired_lock,
        )
    except ARCHIVE_PUSH_ERRORS as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)
