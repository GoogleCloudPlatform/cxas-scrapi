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

"""Shared helpers for ``cxas push`` directory and archive upload paths."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.api_core import exceptions as gexc
from google.auth.exceptions import GoogleAuthError

from cxas_scrapi.collab.metadata import (
    LAST_PUSH_KEY,
    LOCK_KEY,
    LOCK_POLICY_KEY,
    LOCK_POLICY_MANAGED,
    METADATA_PREFIX,
    AppMetadataStore,
)
from cxas_scrapi.core.contracts import is_valid_ces_app_name
from cxas_scrapi.utils.envs import (
    ENV_NAME_VAR,
    ENVS_REL_DIR,
    EnvError,
    EnvNotFoundError,
    ResolvedEnv,
    ResolvedRuntimeConfig,
    guard_env_var_conflict,
    guard_protected_mutation,
    load_env,
    print_env_warnings,
    resolve_runtime_config,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping

    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.contracts import MemberSpec

__all__ = [
    "PushEnvContext",
    "format_distribution_app_resource",
    "guard_push_protected",
    "has_env_configured",
    "lock_new_app",
    "member_matches_env",
    "preserved_cxas_metadata",
    "resolve_distribution_target",
    "resolve_push_env",
    "upload_app_bytes",
]

logger = logging.getLogger(__name__)

_OVERWRITE_CONFLICT_STRATEGY = "OVERWRITE"
_LOCK_NEW_APP_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    gexc.GoogleAPIError,
    GoogleAuthError,
)


def _report_import_warnings(
    warnings: list[str],
    app_name: str | None,
    on_warnings: Callable[[str | None], None] | None,
) -> None:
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
    if on_warnings is not None:
        on_warnings(app_name)
    sys.exit(1)


def _handle_import_result(
    result: Any,
    success_verb: str,
    *,
    on_warnings: Callable[[str | None], None] | None = None,
) -> str | None:
    """Helper to wait for import LRO and report the outcome.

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
        _report_import_warnings(warnings, app_name, on_warnings)

    if app_name:
        print(f"Successfully {success_verb}: {app_name}")
    else:
        print(f"Successfully {success_verb}.")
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
    on_warnings: Callable[[str | None], None] | None = None,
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
        result,
        "pushed to" if identifier else "pushed",
        on_warnings=on_warnings,
    )


def has_env_configured(args: argparse.Namespace) -> bool:
    """Return True when ``--env`` or ``CXAS_ENV`` is set."""
    return bool(
        getattr(args, "env", None) or os.environ.get(ENV_NAME_VAR, "").strip()
    )


@dataclasses.dataclass(frozen=True)
class PushEnvContext:
    """Resolved env and target settings shared by push subpaths."""

    env: ResolvedEnv | None
    to_app: str | None
    app_name_arg: str | None
    display_name_arg: str | None
    identifier: str | None
    app_dir: str
    env_file: str | None
    is_ephemeral: bool
    already_guarded: bool


def _find_env_fallback_roots(start_dir: str | None) -> list[Path]:
    """Return distinct candidate project roots containing ``envs/``."""
    roots = [Path(start_dir).resolve().parent] if start_dir else []
    roots.append(Path.cwd().resolve())
    return list(dict.fromkeys(r for r in roots if (r / ENVS_REL_DIR).is_dir()))


def _runtime_from_env(
    env: ResolvedEnv, cli: dict[str, Any]
) -> ResolvedRuntimeConfig:
    proj = cli.get("project_id") or env.project_id
    loc = cli.get("location") or env.location
    aid = env.app_id
    app_name = env.app_resource_name
    if aid and not aid.startswith("projects/") and proj and loc:
        app_name = f"projects/{proj}/locations/{loc}/apps/{aid}"
    return ResolvedRuntimeConfig(
        project_root=env.project_root,
        env=env,
        project_id=proj,
        location=loc,
        app_name=app_name,
        display_name=env.display_name,
        app_dir=str(env.app_dir) if env.app_dir else None,
        env_file=str(env.env_file) if env.env_file else None,
        warnings=list(env.warnings),
    )


def _resolve_push_runtime(
    env_name: str | None, start_dir: str | None, cli: dict[str, Any]
) -> ResolvedRuntimeConfig:
    try:
        return resolve_runtime_config(
            env_name, start_dir=start_dir, cli_overrides=cli
        )
    except EnvNotFoundError as first_err:
        for root in _find_env_fallback_roots(start_dir):
            with contextlib.suppress(EnvNotFoundError):
                return resolve_runtime_config(
                    env_name, start_dir=root, cli_overrides=cli
                )
            with contextlib.suppress(EnvNotFoundError):
                if env := load_env(env_name, project_root=root):
                    return _runtime_from_env(env, cli)
        raise first_err


def _load_push_runtime(
    args: argparse.Namespace,
    include_local_paths: bool,
    is_ephemeral: bool,
    already_guarded: bool,
) -> ResolvedRuntimeConfig | None:
    if not has_env_configured(args):
        return None
    cli_overrides: dict[str, Any] = {
        "project_id": getattr(args, "project_id", None),
        "location": getattr(args, "location", None),
        "app_name": getattr(args, "app_name", None),
        "display_name": getattr(args, "display_name", None),
    }
    start_dir: str | None = None
    if include_local_paths:
        app_dir = getattr(args, "app_dir", None)
        start_dir = app_dir if app_dir and Path(app_dir).is_dir() else None
        cli_overrides["app_dir"] = app_dir
        cli_overrides["env_file"] = getattr(args, "env_file", None)
    try:
        runtime = _resolve_push_runtime(
            getattr(args, "env", None), start_dir, cli_overrides
        )
        if not (already_guarded or is_ephemeral):
            guard_env_var_conflict(
                runtime.env,
                explicit_selectors={
                    "--to": getattr(args, "to", None),
                    "--app-name": cli_overrides["app_name"],
                    "--display-name": cli_overrides["display_name"],
                    "--project-id": cli_overrides["project_id"],
                    "--location": cli_overrides["location"],
                },
            )
    except EnvError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)
    if runtime.env is not None and not already_guarded:
        print_env_warnings(runtime.warnings)
    return runtime


def _apply_runtime_target(
    runtime: ResolvedRuntimeConfig | None,
    args: argparse.Namespace,
    is_ephemeral: bool,
) -> tuple[str | None, str | None, str | None]:
    to_app = getattr(args, "to", None)
    app_name_arg = getattr(args, "app_name", None)
    display_name_arg = getattr(args, "display_name", None)
    if runtime is None or is_ephemeral:
        return to_app, app_name_arg, display_name_arg
    if not (to_app or app_name_arg):
        app_name_arg = runtime.app_name
        if not app_name_arg and not display_name_arg:
            to_app = runtime.display_name
    return to_app, app_name_arg, display_name_arg or runtime.display_name


def resolve_push_env(
    args: argparse.Namespace, *, include_local_paths: bool = True
) -> PushEnvContext:
    """Resolve ``--env`` / ``CXAS_ENV`` target and optional local paths."""
    is_ephemeral = bool(getattr(args, "_ci_test_ephemeral", False))
    already_guarded = bool(getattr(args, "_env_already_guarded", False))
    runtime = _load_push_runtime(
        args, include_local_paths, is_ephemeral, already_guarded
    )
    app_dir, env_file = "", None
    if include_local_paths:
        app_dir = (
            getattr(args, "app_dir", None)
            or getattr(runtime, "app_dir", None)
            or "."
        )
        env_file = getattr(args, "env_file", None) or getattr(
            runtime, "env_file", None
        )
    for attr in ("project_id", "location"):
        value = getattr(runtime, attr, None)
        if value and not getattr(args, attr, None):
            setattr(args, attr, value)
    to_app, app_name_arg, display_name_arg = _apply_runtime_target(
        runtime, args, is_ephemeral
    )
    return PushEnvContext(
        env=getattr(runtime, "env", None),
        to_app=to_app,
        app_name_arg=app_name_arg,
        display_name_arg=display_name_arg,
        identifier=to_app or app_name_arg,
        app_dir=app_dir,
        env_file=env_file,
        is_ephemeral=is_ephemeral,
        already_guarded=already_guarded,
    )


def _resolve_dist_gcp(
    env: ResolvedEnv,
    profile_id: str,
    dist_gcp: Any,
    explicit_project_id: str | None,
    explicit_location: str | None,
) -> tuple[str, str]:
    project_id = (
        explicit_project_id
        or getattr(dist_gcp, "project_id", None)
        or env.gcp.project_id
    )
    location = (
        explicit_location
        or getattr(dist_gcp, "location", None)
        or env.gcp.location
    )
    if not project_id or not location:
        raise ValueError(
            f"Cannot resolve target app for distribution '{profile_id}' in "
            f"environment '{env.name}': missing gcp project_id or location "
            "(configure distributions.<profile>.gcp, env gcp, or pass "
            "--project-id and --location)."
        )
    return project_id, location


def format_distribution_app_resource(
    env: ResolvedEnv,
    profile_id: str,
    args: argparse.Namespace | None = None,
    *,
    explicit_project_id: str | None = None,
    explicit_location: str | None = None,
) -> str:
    """Resolve and validate the full CES app resource name for a distribution."""
    dist = env.distributions.get(profile_id)
    if dist is None:
        raise ValueError(
            f"Profile '{profile_id}' from archive descriptor is not declared "
            f"under 'distributions:' in environment '{env.name}'."
        )
    if dist.app_id.startswith("projects/"):
        clean = dist.app_id.strip("/")
        if not is_valid_ces_app_name(clean):
            raise ValueError(
                f"Invalid app_id for '{profile_id}': {dist.app_id!r}."
            )
        return clean
    project_id, location = _resolve_dist_gcp(
        env, profile_id, dist.gcp, explicit_project_id, explicit_location
    )
    if args is not None:
        args.project_id = project_id
        args.location = location
    return f"projects/{project_id}/locations/{location}/apps/{dist.app_id}"


def member_matches_env(member_env: str, env: ResolvedEnv) -> bool:
    """Return True if ``member_env`` resolves to the same env config as ``env``."""
    if member_env == env.name:
        return True
    resolved: ResolvedEnv | None = None
    if member_env.strip():
        try:
            resolved = load_env(
                member_env,
                start_dir=env.project_root,
                project_root=env.project_root,
            )
        except EnvError:
            resolved = None
    return resolved is not None and resolved.source_path == env.source_path


def resolve_distribution_target(
    push_env: PushEnvContext,
    member: MemberSpec | None,
    args: argparse.Namespace,
    *,
    has_explicit_id: bool,
    has_explicit_display_name: bool,
    explicit_project_id: str | None,
    explicit_location: str | None,
) -> str | None:
    """Resolve an archive push target from ``env.distributions`` when active."""
    env = push_env.env
    if (
        has_explicit_id
        or push_env.is_ephemeral
        or env is None
        or not env.distributions
        or env.app_id
    ):
        return push_env.identifier
    if has_explicit_display_name:
        return None
    if member is None:
        raise ValueError(
            f"Environment '{env.name}' uses 'distributions:' with no top-level "
            "'app_id', and the archive descriptor has no build 'member' "
            "metadata; pass --to or --app-name explicitly."
        )
    if not member_matches_env(member.environment, env):
        raise ValueError(
            f"Archive was built for environment '{member.environment}', not "
            f"--env '{env.name}'; pass --to or --app-name to override."
        )
    return format_distribution_app_resource(
        env,
        member.profile_id,
        args,
        explicit_project_id=explicit_project_id,
        explicit_location=explicit_location,
    )


def guard_push_protected(
    env: ResolvedEnv | None,
    args: argparse.Namespace,
    *,
    already_guarded: bool = False,
) -> None:
    """Enforce ``protected: true`` before mutating CES."""
    if already_guarded:
        return
    try:
        guard_protected_mutation(
            env,
            command="push",
            allow_protected=getattr(args, "allow_protected", False),
        )
    except EnvError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)


def preserved_cxas_metadata(
    existing_meta: Mapping[str, str],
    *,
    active_lock: dict[str, Any] | None,
    create_version: bool,
    was_natively_locked: bool,
) -> tuple[dict[str, str], bool]:
    """Compute server-side ``cxas.*`` metadata keys to preserve across import.

    Preserve server-side ``cxas.*`` metadata keys (including any lock acquired
    for this ``--with-lock`` window) and strip stale local ``cxas.*`` keys so
    ``import_app`` never wipes or pollutes collab state. When
    ``--create-version`` is enabled, omit volatile ``cxas.last_push`` and
    ``cxas.lock_policy`` from the imported snapshot so consecutive unchanged
    pushes present identical ``App.metadata`` to ``CreateAppVersion`` for CES
    version deduplication (``record_last_push`` and the resting policy lock are
    rewritten right after ``create_version`` finishes).
    """
    staged_meta = {
        key: value
        for key, value in existing_meta.items()
        if key.startswith(METADATA_PREFIX)
    }
    stripped_last_push = False
    if create_version:
        stripped_last_push = (
            staged_meta.pop(f"{METADATA_PREFIX}{LAST_PUSH_KEY}", None)
            is not None
        )
        staged_meta.pop(f"{METADATA_PREFIX}{LOCK_POLICY_KEY}", None)
    if not was_natively_locked or active_lock is not None:
        staged_meta.pop(f"{METADATA_PREFIX}{LOCK_POLICY_KEY}", None)
    if active_lock is not None:
        lock_key = f"{METADATA_PREFIX}{LOCK_KEY}"
        staged_meta[lock_key] = json.dumps(
            active_lock, separators=(",", ":"), sort_keys=True
        )
    return staged_meta, stripped_last_push


def lock_new_app(apps_client: Apps, app_name: str, caller: str) -> None:
    """Apply a managed native lock to a newly created CES app."""
    store = AppMetadataStore(app_name, apps=apps_client, user=caller)

    def _set_managed_lock_policy(metadata: dict[str, Any]) -> None:
        metadata[LOCK_POLICY_KEY] = LOCK_POLICY_MANAGED

    try:
        store.update(
            _set_managed_lock_policy,
            native_lock=True,
            check_lock=False,
        )
    except _LOCK_NEW_APP_ERRORS as lock_err:
        logger.warning(
            "Could not lock newly created app %s: %s", app_name, lock_err
        )
        store._relock_best_effort()
