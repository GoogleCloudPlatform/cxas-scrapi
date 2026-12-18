"""CLI subcommands for managing CXAS Apps."""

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

import argparse
import contextlib
import dataclasses
import datetime
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from google.api_core import exceptions as gexc

from cxas_scrapi.collab.drift import (
    DriftDetectedError,
    changes_since_creation,
    check_drift,
    record_last_push,
)
from cxas_scrapi.collab.metadata import (
    LAST_PUSH_KEY,
    LOCK_KEY,
    LOCK_POLICY_KEY,
    METADATA_PREFIX,
    AppMetadataStore,
    LockHeldError,
    _decode_cxas,
    _now,
    _to_iso,
    current_user,
    preserve_cxas_keys,
)
from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.common import Common
from cxas_scrapi.core.versions import Versions
from cxas_scrapi.utils.env_vars import (
    collect_env_var_declaration_names,
    collect_tool_and_toolset_env_var_placeholders,
    extract_env_variable_defaults,
    preserve_env_var_placeholders_on_pull,
    preserve_tool_and_toolset_env_vars_on_pull,
    resolve_app_env_variables_in_dir,
    resolve_tool_and_toolset_env_vars_in_dir,
)
from cxas_scrapi.utils.envs import (
    ENV_NAME_VAR,
    EnvError,
    ResolvedEnv,
    ResolvedRuntimeConfig,
    apply_app_overrides_in_dir,
    guard_env_var_conflict,
    guard_protected_mutation,
    print_env_warnings,
    render_app_config_diff,
    render_gecx_config_diff,
    resolve_runtime_config,
    restore_overridden_app_values,
    snapshot_overridden_app_values,
)

if TYPE_CHECKING:
    from cxas_scrapi.utils.linter import LintReport, RuleRegistry

logger = logging.getLogger(__name__)

# Top-level folders and files that CES ExportApp omits entirely once their last
# resource is deleted. Folders present in the new export are pruned
# automatically, so only these need to be listed explicitly.
_REMOVABLE_APP_ROOT_DIRS = frozenset(
    {
        "tools",
        "toolsets",
        "guardrails",
        "examples",
        "evaluations",
        "evaluationDatasets",
        "evaluationExpectations",
    }
)

_REMOVABLE_APP_ROOT_FILES = frozenset(
    {
        "global_instruction.txt",
        "environment.json",
    }
)


def _to_posix_relpath(path: str, start: str) -> str:
    """Return a forward-slash relative path from ``start`` (empty for self)."""
    rel = os.path.relpath(path, start).replace("\\", "/")
    return "" if rel == "." else rel.strip("/")


def _resolve_app_args(
    app_identifier: str, args: argparse.Namespace
) -> tuple[Apps, str, str]:
    """Resolves project, location, Apps client, app_name, and display_name."""
    project_id = (
        Common._get_project_id(app_identifier)
        if Common._get_project_id(app_identifier)
        else getattr(args, "project_id", None)
    )
    location = (
        Common._get_location(app_identifier)
        if Common._get_location(app_identifier)
        else getattr(args, "location", None)
    )

    if not project_id or not location:
        print(
            "Error: Could not determine project_id or location. Provide "
            "--project_id and --location if using a display name."
        )
        sys.exit(1)

    apps_client = Apps(project_id=project_id, location=location)
    app_name = app_identifier
    display_name = app_identifier

    if "projects/" not in app_identifier:
        app = apps_client.get_app_by_display_name(app_identifier)
        if app:
            app_name = app.name
            display_name = app.display_name
        else:
            print(f"App '{app_identifier}' not found.")
            sys.exit(1)

    return apps_client, app_name, display_name


def _handle_import_result(result: Any, success_verb: str) -> str | None:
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

    if app_name:
        print(f"Successfully {success_verb}: {app_name}")
    else:
        print(f"Successfully {success_verb}.")
    return app_name


def _resolve_existing_dir(cwd: str | None) -> str:
    """Walk up from ``cwd`` until an existing directory is found."""
    if not cwd:
        return os.getcwd()
    candidate = Path(cwd).resolve()
    while not candidate.is_dir():
        parent = candidate.parent
        if parent == candidate:
            return os.getcwd()
        candidate = parent
    return str(candidate)


def _validate_pull_branch(branch_name: str, cwd: str | None = None) -> str:
    """Validate Git repo, clean tree, and branch availability before pulling."""
    work_dir = _resolve_existing_dir(cwd)
    check_git = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if check_git.returncode != 0:
        print(
            "Error: --branch requires running inside a Git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode != 0:
        err = status.stderr.strip() or status.stdout.strip()
        print(
            f"Error: Could not inspect git working tree status: {err}",
            file=sys.stderr,
        )
        sys.exit(1)
    if status.stdout.strip():
        print(
            "Error: Working tree has uncommitted changes. Commit or stash "
            "them before running `cxas pull --branch`.",
            file=sys.stderr,
        )
        sys.exit(1)

    check_ref = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if check_ref.returncode == 0:
        print(
            f"Error: Git branch '{branch_name}' already exists.",
            file=sys.stderr,
        )
        sys.exit(1)
    return work_dir


def _checkout_pull_branch(branch_name: str, work_dir: str) -> None:
    """Create and switch to ``branch_name`` in ``work_dir``."""
    checkout = subprocess.run(
        ["git", "checkout", "-b", branch_name],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if checkout.returncode != 0:
        err = checkout.stderr.strip() or checkout.stdout.strip()
        print(
            f"Error: Failed to create git branch '{branch_name}': {err}",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"Switched to new git branch '{branch_name}'.")


def _prepare_pull_branch(branch_name: str, cwd: str | None = None) -> None:
    """Create a clean Git branch before pulling Console edits."""
    work_dir = _validate_pull_branch(branch_name, cwd=cwd)
    _checkout_pull_branch(branch_name, work_dir)


def _has_env_configured(args: argparse.Namespace) -> bool:
    """Return True when ``--env`` or ``CXAS_ENV`` is set."""
    return bool(
        getattr(args, "env", None) or os.environ.get(ENV_NAME_VAR, "").strip()
    )


def _pin_staged_app_display_name(staged_dir: str, display_name: str) -> None:
    """Pin ``displayName`` in staged ``app.json`` / ``app.yaml`` for CI runs.

    Prevents ``overrides.app.json.displayName`` (or ``app.yaml``) from renaming
    ephemeral ``[CI] PR-*`` apps on re-runs.
    """
    import yaml  # noqa: PLC0415

    root = Path(staged_dir)
    for name in ("app.json", "app.yaml"):
        cfg_path = root / name
        if not cfg_path.is_file():
            continue
        try:
            raw = cfg_path.read_text(encoding="utf-8")
            data = (
                yaml.safe_load(raw)
                if cfg_path.suffix == ".yaml"
                else json.loads(raw)
            )
        except (OSError, ValueError, yaml.YAMLError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("app"), dict):
            data["app"]["displayName"] = display_name
        else:
            data["displayName"] = display_name
        if cfg_path.suffix == ".yaml":
            cfg_path.write_text(
                yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
            )
        else:
            cfg_path.write_text(
                json.dumps(data, indent=2) + "\n", encoding="utf-8"
            )
        return


def _check_patch_env_compatibility(
    app_dir: str,
    identifier: str | None,
    env: ResolvedEnv,
    env_file: str | None,
) -> None:
    """Guard ``cxas push --patch`` against env overrides/env_file gaps."""
    if env_file:
        print(
            f"Warning: Env '{env.name}' configures env_file "
            f"('{env_file}'), which is not applied by 'cxas push --patch'. "
            f"Run a full 'cxas push --env {env.name}' to apply "
            "environment.json changes.",
            file=sys.stderr,
        )

    if not env.app_overrides:
        return

    from cxas_scrapi.core.hot_patch import (  # noqa: PLC0415
        StateManifest,
        resolve_app_root,
        scan_workspace_hashes,
    )

    try:
        app_root = resolve_app_root(app_dir)
    except (FileNotFoundError, OSError):
        app_root = Path(app_dir)
    if not app_root.is_dir():
        return

    current = scan_workspace_hashes(app_root)
    present_cfgs = [
        c for c in ("app.json", "app.yaml", "app.yml") if c in current
    ]
    if not present_cfgs:
        return

    manifest = (
        StateManifest.load(app_root, identifier)
        if identifier and identifier.startswith("projects/")
        else None
    )
    if manifest is not None:
        changed_cfgs = [
            cfg
            for cfg in present_cfgs
            if current[cfg]["sha256"]
            != (manifest.files.get(cfg) or {}).get("sha256")
        ]
        if changed_cfgs:
            print(
                f"Error: 'cxas push --patch' detected changes to "
                f"{', '.join(changed_cfgs)}, but env '{env.name}' "
                "defines app overrides (overrides.app.json / app.yaml) that "
                "--patch does not apply. Run a full "
                f"'cxas push --env {env.name}' instead.",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        print(
            f"Warning: Env '{env.name}' defines app overrides "
            "(overrides.app.json / app.yaml), which 'cxas push --patch' does "
            "not apply; any app-config delta will fail closed. Run a full "
            f"'cxas push --env {env.name}' if "
            f"{', '.join(present_cfgs)} changed.",
            file=sys.stderr,
        )


def app_pull(args: argparse.Namespace) -> None:
    """Handles the 'pull' command."""
    explicit_app = getattr(args, "app", None)
    explicit_project_id = getattr(args, "project_id", None)
    explicit_location = getattr(args, "location", None)
    runtime: ResolvedRuntimeConfig | None = None
    env: ResolvedEnv | None = None
    if _has_env_configured(args):
        try:
            runtime = resolve_runtime_config(
                getattr(args, "env", None),
                cli_overrides={
                    "project_id": explicit_project_id,
                    "location": explicit_location,
                },
            )
            env = runtime.env
            guard_env_var_conflict(
                env,
                explicit_selectors={
                    "app": explicit_app,
                    "--project-id": explicit_project_id,
                    "--location": explicit_location,
                },
            )
        except EnvError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if env is not None and runtime is not None:
        print_env_warnings(runtime.warnings)
        print(env.format_banner())
        if not getattr(args, "project_id", None) and runtime.project_id:
            args.project_id = runtime.project_id
        if not getattr(args, "location", None) and runtime.location:
            args.location = runtime.location

    app_identifier = explicit_app
    if not app_identifier and runtime is not None:
        app_identifier = runtime.app_name or runtime.display_name

    if not app_identifier:
        print(
            "Error: No app specified. Provide an app argument or configure "
            "'gcp' / 'app_id' in an --env / CXAS_ENV.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Default to the env's app_dir (like push / llm-lint) so tracked base
    # values for overridden keys are found and preserved.
    dest_dir = getattr(args, "target_dir", None)
    app_dir_name = getattr(args, "app_dir_name", None)
    resolved_app_dir: Path | None = None
    if (
        dest_dir is None
        and app_dir_name is None
        and runtime is not None
        and runtime.app_dir is not None
    ):
        resolved_app_dir = Path(runtime.app_dir)
        dest_dir = str(resolved_app_dir.parent)
        app_dir_name = resolved_app_dir.name
    dest_dir = dest_dir or "."

    branch_name = getattr(args, "branch", None)
    branch_work_dir: str | None = None
    if branch_name:
        if resolved_app_dir is not None:
            if resolved_app_dir.is_dir():
                git_cwd = str(resolved_app_dir)
            else:
                workspace_root = (
                    env.workspace_root
                    if env is not None and env.workspace_root is not None
                    else (runtime.project_root if runtime is not None else None)
                )
                ws_resolved = (
                    workspace_root.resolve()
                    if workspace_root is not None
                    else None
                )
                found: Path | None = None
                for ancestor in resolved_app_dir.resolve().parents:
                    if ws_resolved is not None and not ancestor.is_relative_to(
                        ws_resolved
                    ):
                        break
                    if ancestor.is_dir():
                        found = ancestor
                        break
                git_cwd = str(found) if found is not None else os.getcwd()
        else:
            git_cwd = dest_dir
        branch_work_dir = _validate_pull_branch(branch_name, cwd=git_cwd)
    print(f"Pulling app: {app_identifier}")

    apps_client, app_name, _ = _resolve_app_args(app_identifier, args)

    version_id = getattr(args, "version_id", None)
    app_version = None
    if version_id:
        versions_client = Versions(app_name=app_name)
        try:
            app_version = versions_client.resolve_version_name(version_id)
        except ValueError as e:
            print(f"Error resolving version: {e}")
            sys.exit(1)

    _app_pull(
        apps_client,
        app_name,
        dest_dir,
        getattr(args, "overwrite", False),
        app_version=app_version,
        app_dir_name=app_dir_name,
        env=env,
        accept_env_overrides=getattr(args, "accept_env_overrides", False),
        branch_name=branch_name,
        branch_work_dir=branch_work_dir,
    )


def _strip_cxas_metadata_on_pull(pulled_app_root: str | Path) -> list[str]:
    """Strip server-side ``cxas.*`` metadata keys from pulled app config.

    Preserves any non-``cxas.`` user metadata keys and removes the ``metadata``
    dict entirely if it becomes empty.
    """
    root = Path(pulled_app_root)
    app_cfg = next(
        (
            p
            for name in ("app.json", "app.yaml", "app.yml")
            if (p := root / name).is_file()
        ),
        None,
    )
    if app_cfg is None:
        return []

    try:
        raw_text = app_cfg.read_text(encoding="utf-8")
        data = (
            yaml.safe_load(raw_text)
            if app_cfg.suffix in (".yaml", ".yml")
            else json.loads(raw_text)
        )
    except (OSError, ValueError, yaml.YAMLError):
        return []

    if not isinstance(data, dict):
        return []

    app_dict = data["app"] if isinstance(data.get("app"), dict) else data
    meta = app_dict.get("metadata")
    if not isinstance(meta, dict):
        return []

    cxas_keys = [
        k
        for k in list(meta)
        if isinstance(k, str) and k.startswith(METADATA_PREFIX)
    ]
    if not cxas_keys:
        return []

    for key in cxas_keys:
        meta.pop(key, None)
    if not meta:
        app_dict.pop("metadata", None)

    if app_cfg.suffix in (".yaml", ".yml"):
        app_cfg.write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
    else:
        app_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return cxas_keys


def _app_pull(
    apps_client: Apps,
    app_name: str,
    target_dir: str,
    overwrite: bool = False,
    app_version: str | None = None,
    app_dir_name: str | None = None,
    env: ResolvedEnv | None = None,
    accept_env_overrides: bool = False,
    branch_name: str | None = None,
    branch_work_dir: str | None = None,
) -> None:
    """Helper to pull an app from CXAS."""
    try:
        dest_app_root: str | None = None
        if app_dir_name is not None:
            stripped_dir_name = app_dir_name.strip()
            if not stripped_dir_name:
                raise ValueError("--app-dir-name cannot be empty.")
            abs_target = os.path.abspath(target_dir)
            abs_dest = os.path.abspath(
                os.path.join(target_dir, stripped_dir_name)
            )
            if (
                os.path.isabs(stripped_dir_name)
                or os.path.commonpath([abs_target, abs_dest]) != abs_target
            ):
                raise ValueError(
                    f"Invalid --app-dir-name '{app_dir_name}': must be a "
                    "relative path within --target-dir."
                )
            dest_app_root = os.path.normpath(
                os.path.join(target_dir, stripped_dir_name)
            )

        # Export the app
        print("Exporting app from CXAS...")
        lro = apps_client.export_app(app_name=app_name, app_version=app_version)
        response = lro.result()

        # Only create/switch the Git branch after export succeeds so a failed
        # pull never leaves the user on an empty new branch.
        if branch_name and branch_work_dir:
            _checkout_pull_branch(branch_name, branch_work_dir)

        # Determine the target directory
        if not os.path.exists(target_dir):
            os.makedirs(target_dir)

        # Extract content to target directory.
        top_dir = ""
        with zipfile.ZipFile(io.BytesIO(response.app_content)) as z:
            export_members = list(z.namelist())
            if export_members:
                first_part = export_members[0].split("/")[0]
                has_top_dir = (
                    bool(first_part)
                    and any("/" in m for m in export_members)
                    and all(
                        m == first_part or m.startswith(first_part + "/")
                        for m in export_members
                    )
                )
                top_dir = first_part if has_top_dir else ""

            pulled_app_root = (
                dest_app_root
                if dest_app_root is not None
                else (
                    os.path.join(target_dir, top_dir) if top_dir else target_dir
                )
            )
            prev_env_vars = collect_env_var_declaration_names(pulled_app_root)
            prev_resource_placeholders = (
                collect_tool_and_toolset_env_var_placeholders(pulled_app_root)
            )
            prev_overridden_snapshot: dict[str, Any] = {}
            if (
                env is not None
                and env.app_overrides
                and not accept_env_overrides
            ):
                prev_overridden_snapshot = snapshot_overridden_app_values(
                    pulled_app_root, env
                )
            prev_env_defaults: dict[str, Any] = {}
            prev_env_data: dict[str, Any] | None = None
            prev_env_path = os.path.join(pulled_app_root, "environment.json")
            if (prev_env_vars or prev_resource_placeholders) and os.path.isfile(
                prev_env_path
            ):
                try:
                    with open(prev_env_path, encoding="utf-8") as ef:
                        loaded_prev_env = json.load(ef)
                    if isinstance(loaded_prev_env, dict):
                        prev_env_data = loaded_prev_env
                    if prev_env_vars:
                        prev_env_defaults, _ = extract_env_variable_defaults(
                            loaded_prev_env
                        )
                except (OSError, ValueError):
                    prev_env_defaults = {}
                    prev_env_data = None

            if dest_app_root is not None:
                os.makedirs(dest_app_root, exist_ok=True)
                abs_dest_root = os.path.abspath(dest_app_root)
                prefix = f"{top_dir}/" if top_dir else ""
                for info in z.infolist():
                    rel_name = info.filename
                    if top_dir:
                        if rel_name in (top_dir, prefix):
                            continue
                        if rel_name.startswith(prefix):
                            rel_name = rel_name[len(prefix) :]
                    if not rel_name:
                        continue
                    target_member_path = os.path.abspath(
                        os.path.join(dest_app_root, rel_name)
                    )
                    if (
                        os.path.commonpath([abs_dest_root, target_member_path])
                        != abs_dest_root
                    ):
                        raise ValueError(
                            "Path traversal detected in archive entry: "
                            f"{info.filename}"
                        )
                    info.filename = rel_name
                    z.extract(info, path=dest_app_root)
            else:
                z.extractall(target_dir)

        # Handle overwrite logic if requested. Pruning is scoped to a dedicated
        # app folder (the archive's top-level folder or --app-dir-name) so a
        # flat archive never prunes an arbitrary --target-dir such as ".".
        if overwrite and export_members and (top_dir or dest_app_root):
            app_root = pulled_app_root

            if os.path.isdir(app_root):
                # Build set of exported POSIX paths relative to app_root
                export_set: set[str] = set()
                export_root_dirs: set[str] = set()
                prefix = f"{top_dir}/" if top_dir else ""
                for member in export_members:
                    norm_member = member.replace("\\", "/").strip("/")
                    if not norm_member:
                        continue
                    if top_dir:
                        if norm_member == top_dir:
                            continue
                        if not norm_member.startswith(prefix):
                            continue
                        rel_path = norm_member[len(prefix) :]
                    else:
                        rel_path = norm_member
                    if not rel_path or rel_path == ".":
                        continue
                    export_set.add(rel_path)
                    parts = rel_path.split("/")
                    if len(parts) > 1 or member.endswith("/"):
                        export_root_dirs.add(parts[0])

                managed_root_dirs = _REMOVABLE_APP_ROOT_DIRS | export_root_dirs

                # Walk the local app root bottom-up to remove files then dirs
                for root, dirs, files in os.walk(app_root, topdown=False):
                    rel_root = _to_posix_relpath(root, app_root)

                    # Check files
                    for name in files:
                        local_rel_path = (
                            f"{rel_root}/{name}" if rel_root else name
                        )
                        parts = local_rel_path.split("/")
                        is_managed = (
                            parts[0] in managed_root_dirs
                            if len(parts) > 1
                            else name in _REMOVABLE_APP_ROOT_FILES
                        )
                        if is_managed and local_rel_path not in export_set:
                            file_path = os.path.join(root, name)
                            print(f"Removing non-exported file: {file_path}")
                            os.remove(file_path)

                    # Check directories (remove if empty and not in export)
                    for name in dirs:
                        local_rel_path = (
                            f"{rel_root}/{name}" if rel_root else name
                        )
                        parts = local_rel_path.split("/")
                        dir_prefix = f"{local_rel_path}/"
                        if (
                            parts[0] in managed_root_dirs
                            and local_rel_path not in export_set
                            and not any(
                                m.startswith(dir_prefix) for m in export_set
                            )
                        ):
                            dir_path = os.path.join(root, name)
                            # Only remove if it's empty (we didn't keep
                            # any files inside it)
                            if not os.listdir(dir_path):
                                print(
                                    "Removing empty non-exported dir: "
                                    f"{dir_path}"
                                )
                                os.rmdir(dir_path)

        _strip_cxas_metadata_on_pull(pulled_app_root)

        if prev_env_vars:
            preserved = preserve_env_var_placeholders_on_pull(
                pulled_app_root,
                prev_env_vars,
                previous_env_defaults=prev_env_defaults,
            )
            if preserved:
                print(
                    "Preserved $env_var placeholders for "
                    f"{len(preserved)} variable(s) in app config and updated "
                    "environment.json."
                )

        if prev_resource_placeholders:
            preserved_resources = preserve_tool_and_toolset_env_vars_on_pull(
                pulled_app_root,
                prev_resource_placeholders,
                previous_env_data=prev_env_data,
            )
            if preserved_resources:
                print(
                    "Preserved $env_var placeholders for "
                    f"{len(preserved_resources)} tool/toolset field(s) and "
                    "updated environment.json."
                )

        if prev_overridden_snapshot and env is not None:
            restored_keys = restore_overridden_app_values(
                pulled_app_root, prev_overridden_snapshot, env
            )
            if restored_keys:
                print(
                    "Warning: Preserved tracked base value(s) for "
                    f"env-overridden key(s): {', '.join(restored_keys)}. "
                    "Pass --accept-env-overrides to overwrite them with "
                    "remote values.",
                    file=sys.stderr,
                )

        print("Successfully pulled app.")

    except Exception as e:
        print(f"Failed to pull app: {e}")
        sys.exit(1)


def app_push(args: argparse.Namespace) -> str | None:
    """Handles the 'push' command."""
    explicit_to = getattr(args, "to", None)
    explicit_app_name = getattr(args, "app_name", None)
    explicit_display_name = getattr(args, "display_name", None)
    explicit_project_id = getattr(args, "project_id", None)
    explicit_location = getattr(args, "location", None)
    explicit_app_dir = getattr(args, "app_dir", None)
    is_ephemeral = bool(getattr(args, "_ci_test_ephemeral", False))
    already_guarded = bool(getattr(args, "_env_already_guarded", False))

    # Resolve --env / CXAS_ENV at the top (ahead of staging/lint/patch).
    runtime: ResolvedRuntimeConfig | None = None
    env: ResolvedEnv | None = None
    if _has_env_configured(args):
        start_dir = (
            explicit_app_dir
            if explicit_app_dir and Path(explicit_app_dir).is_dir()
            else None
        )
        try:
            runtime = resolve_runtime_config(
                getattr(args, "env", None),
                start_dir=start_dir,
                cli_overrides={
                    "project_id": explicit_project_id,
                    "location": explicit_location,
                    "app_name": explicit_app_name,
                    "display_name": explicit_display_name,
                    "app_dir": explicit_app_dir,
                    "env_file": getattr(args, "env_file", None),
                },
            )
            env = runtime.env
            if not already_guarded and not is_ephemeral:
                guard_env_var_conflict(
                    env,
                    explicit_selectors={
                        "--to": explicit_to,
                        "--app-name": explicit_app_name,
                        "--display-name": explicit_display_name,
                        "--project-id": explicit_project_id,
                        "--location": explicit_location,
                    },
                )
        except EnvError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if env is not None and runtime is not None and not already_guarded:
        print_env_warnings(runtime.warnings)

    app_dir = (
        explicit_app_dir
        or (runtime.app_dir if runtime and runtime.app_dir else None)
        or "."
    )
    env_file = getattr(args, "env_file", None) or (
        runtime.env_file if runtime and runtime.env_file else None
    )
    if runtime is not None:
        if not getattr(args, "project_id", None) and runtime.project_id:
            args.project_id = runtime.project_id
        if not getattr(args, "location", None) and runtime.location:
            args.location = runtime.location

    to_app = explicit_to
    app_name_arg = explicit_app_name
    display_name_arg = explicit_display_name

    if not is_ephemeral and runtime is not None:
        if not to_app and not app_name_arg:
            if runtime.app_name:
                app_name_arg = runtime.app_name
            elif runtime.display_name and not display_name_arg:
                to_app = runtime.display_name
        if not display_name_arg and runtime.display_name:
            display_name_arg = runtime.display_name

    identifier = to_app or app_name_arg

    if getattr(args, "patch", False):
        from cxas_scrapi.cli.hot_patch_cli import (  # noqa: PLC0415
            resolve_patch_target,
            run_hot_patch_cli,
        )

        # Propagate resolved env fields onto args before invoking hot-patch.
        args.app_dir = app_dir
        if not getattr(args, "to", None) and to_app:
            args.to = to_app
        if not getattr(args, "app_name", None) and app_name_arg:
            args.app_name = app_name_arg

        if env is not None:
            _check_patch_env_compatibility(app_dir, identifier, env, env_file)

        patch_override_kwargs: dict[str, Any] = {}
        if env is not None and env.app_overrides:
            patch_override_kwargs = {
                "forbid_app_config_deltas": True,
                "forbid_app_config_reason": (
                    f"'cxas push --patch' detected app-config changes, but "
                    f"env '{env.name}' defines app overrides "
                    "(overrides.app.json / app.yaml) that --patch does not "
                    f"apply. Run a full 'cxas push --env {env.name}' instead."
                ),
            }

        if getattr(args, "dry_run", False):
            return run_hot_patch_cli(args, **patch_override_kwargs)

        # --patch mutates CES too: apply the same protected, lock and
        # console-diff gates as a full push before hot-patching.
        if not already_guarded:
            try:
                guard_protected_mutation(
                    env,
                    command="push",
                    allow_protected=getattr(args, "allow_protected", False),
                )
            except EnvError as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)
        scoped_client, patch_app_name = resolve_patch_target(args)
        parts = patch_app_name.split("/")
        gate_apps = Apps(project_id=parts[1], location=parts[3])
        caller = current_user()
        patch_with_lock = bool(getattr(args, "with_lock", False)) or bool(
            env is not None and env.locked and not is_ephemeral
        )
        existing_state = _safe_existing_app_state(gate_apps, patch_app_name)
        patch_meta_store = AppMetadataStore(
            patch_app_name, apps=gate_apps, user=caller
        )
        _enforce_push_gates(
            app_name=patch_app_name,
            meta_store=patch_meta_store,
            existing_meta=existing_state.metadata,
            is_natively_locked=existing_state.native_locked,
            active_lock=existing_state.active_lock,
            caller=caller,
            with_lock=patch_with_lock,
            on_console_diff=getattr(args, "on_console_diff", None) or "warn",
            app_exists=existing_state.exists,
        )
        will_unlock_before_patch = patch_with_lock or bool(
            existing_state.native_locked
            and existing_state.active_lock
            and existing_state.active_lock.get("by") == caller
        )
        mutated = False

        @contextlib.contextmanager
        def _patch_mutation_lock() -> Iterator[None]:
            nonlocal mutated
            with _atomic_push_lock(
                meta_store=patch_meta_store,
                with_lock=patch_with_lock,
                was_natively_locked=existing_state.native_locked,
                active_lock=existing_state.active_lock,
                caller=caller,
            ):
                if will_unlock_before_patch and existing_state.etag:
                    _sync_hot_patch_manifest_etag(
                        app_dir,
                        patch_app_name,
                        gate_apps,
                        only_if_matches_etag=existing_state.etag,
                    )
                yield
                mutated = True
                try:
                    record_last_push(
                        patch_app_name,
                        store=patch_meta_store,
                        user=caller,
                        app_dir=app_dir,
                    )
                except Exception as rec_err:  # noqa: BLE001
                    print(
                        "Warning: Could not record cxas.last_push baseline "
                        f"after --patch: {rec_err}",
                        file=sys.stderr,
                    )

        patch_result = run_hot_patch_cli(
            args,
            apps_client=scoped_client,
            target_app_name=patch_app_name,
            before_mutate=_patch_mutation_lock,
            **patch_override_kwargs,
        )
        # Refresh state_manifest.json app_etag ONLY when mutations actually
        # ran (not on noop/aborted runs), after record_last_push() and
        # _atomic_push_lock's native re-lock finish rotating App.etag on CES.
        if mutated:
            _sync_hot_patch_manifest_etag(app_dir, patch_app_name, gate_apps)
        return patch_result

    if getattr(args, "dry_run", False):
        print("[DRY RUN] Resolved push configuration (no CES API calls):")
        if env is not None:
            print(f"  {env.format_banner()}")
            print(f"  Protected : {'true' if env.protected else 'false'}")
            locked_label = (
                "true (auto --with-lock)"
                if env.locked and not is_ephemeral
                else ("true" if env.locked else "false")
            )
            print(f"  Locked    : {locked_label}")
        print(f"  App Dir   : {app_dir}")
        print(f"  Project   : {getattr(args, 'project_id', None) or '(unset)'}")
        print(f"  Location  : {getattr(args, 'location', None) or '(unset)'}")
        print(
            f"  App       : {identifier or display_name_arg or 'Pushed Agent'}"
        )
        print(f"  Env File  : {env_file or '(none)'}")
        if env is not None:
            try:
                app_diff = render_app_config_diff(app_dir, env)
                gecx_path = env.project_root / "gecx-config.json"
                gecx_diff = render_gecx_config_diff(
                    gecx_path if gecx_path.is_file() else None, env
                )
            except EnvError as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)
            if app_diff:
                print("\n--- App Config Diff ---")
                print(app_diff, end="")
            if gecx_diff:
                print("\n--- gecx-config.json Diff ---")
                print(gecx_diff, end="")
        return None

    if not already_guarded:
        try:
            guard_protected_mutation(
                env,
                command="push",
                allow_protected=getattr(args, "allow_protected", False),
            )
        except EnvError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if getattr(args, "lint", False):
        lint_report = _lint_app_dir(
            Path(app_dir).resolve(),
            env_file=env_file,
            direct_app_only=True,
        )
        if lint_report.errors:
            lint_report.print_and_exit()
        lint_report.print_report()

    print(f"Pushing app from {app_dir}...")

    if identifier:
        apps_client, app_name, display_name = _resolve_app_args(
            identifier, args
        )
        print("Pushing to existing app... Overwriting if supported.")
    else:
        apps_client = Apps(project_id=args.project_id, location=args.location)
        app_name = None
        print("No target specified, using existing name if needed.")
        display_name = display_name_arg or "Pushed Agent"

    return _app_push(
        app_dir=app_dir,
        apps_client=apps_client,
        target_app_name=app_name_arg or app_name,
        identifier=identifier,
        display_name=display_name_arg or display_name,
        env_file=env_file,
        args=args,
        env=env,
    )


class _LockOwnershipLost(Exception):
    """Internal signal that another operator took the lock during push."""


@dataclasses.dataclass(frozen=True)
class _ExistingAppState:
    """Snapshot of live CES app state needed by push/patch gates."""

    metadata: dict[str, str]
    native_locked: bool
    active_lock: dict[str, Any] | None
    exists: bool
    etag: str = ""


def _sync_hot_patch_manifest_etag(
    app_dir: str,
    app_name: str,
    apps_client: Apps | None,
    *,
    only_if_matches_etag: str | None = None,
) -> None:
    """Refresh ``.cxas/state_manifest.json`` ``app_etag`` after collab updates.

    Prevents self-inflicted ``EtagConflictError`` on warm ``--patch`` runs
    after ``_atomic_push_lock`` or ``record_last_push`` rotate ``App.etag``
    via ``UpdateApp``. When ``only_if_matches_etag`` is set, only advances
    the manifest if its stored ``app_etag`` matched the pre-unlock server
    etag so genuine out-of-band Console edits still fail with conflict.
    """
    if not app_dir or not app_name or apps_client is None:
        return
    from cxas_scrapi.core.hot_patch import (  # noqa: PLC0415
        StateManifest,
        resolve_app_root,
    )

    app_root = resolve_app_root(app_dir)
    manifest = StateManifest.load(app_root, app_name)
    if manifest is None:
        return
    if only_if_matches_etag is not None and (
        not manifest.app_etag or manifest.app_etag != only_if_matches_etag
    ):
        return
    try:
        live_app = apps_client.get_app(app_name)
    except Exception:  # noqa: BLE001
        return
    live_etag = getattr(live_app, "etag", None)
    if not isinstance(live_etag, str) or not live_etag:
        return
    if manifest.app_etag == live_etag:
        return
    manifest.app_etag = live_etag
    with contextlib.suppress(OSError):
        manifest.save(app_root)


def _safe_existing_app_state(
    apps_client: Apps | None,
    app_name: str | None,
) -> _ExistingAppState:
    """Fetch live app metadata/lock/existence/etag fail-closed.

    Only ``google.api_core.exceptions.NotFound`` is treated as a non-existent
    app; transient network/auth/permission errors propagate so push gates and
    ``cxas.*`` metadata preservation never silently fail open.
    """
    if not apps_client or not app_name:
        return _ExistingAppState({}, False, None, exists=False, etag="")
    try:
        existing = apps_client.get_app(app_name)
    except gexc.NotFound:
        return _ExistingAppState({}, False, None, exists=False, etag="")

    raw_meta = getattr(existing, "metadata", None)
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    # Ensure keys/values are plain strings (guards against unconfigured mocks).
    clean_meta = {
        str(k): str(v)
        for k, v in meta.items()
        if isinstance(k, str) and isinstance(v, str)
    }
    raw_locked = getattr(existing, "locked", False)
    native_locked = raw_locked if isinstance(raw_locked, bool) else False
    raw_etag = getattr(existing, "etag", "")
    clean_etag = raw_etag if isinstance(raw_etag, str) else ""
    active_lock = AppMetadataStore._active_lock(
        _decode_cxas(clean_meta).get(LOCK_KEY)
    )
    return _ExistingAppState(
        clean_meta, native_locked, active_lock, exists=True, etag=clean_etag
    )


def _inject_preserved_cxas_metadata(
    staged_dir: str,
    existing_meta: Mapping[str, str],
) -> None:
    """Preserve server-side ``cxas.*`` metadata in staged ``app.json``/``app.yaml``.

    Also strips any stale local ``cxas.*`` keys from staged config even when
    the destination app currently has no server-side ``cxas.*`` keys.
    """
    has_server_cxas = any(k.startswith(METADATA_PREFIX) for k in existing_meta)

    root = Path(staged_dir)
    app_cfg = next(
        (
            p
            for name in ("app.json", "app.yaml")
            if (p := root / name).is_file()
        ),
        None,
    )
    if app_cfg is None:
        return

    try:
        raw_text = app_cfg.read_text(encoding="utf-8")
        data = (
            yaml.safe_load(raw_text)
            if app_cfg.suffix in (".yaml", ".yml")
            else json.loads(raw_text)
        )
    except (OSError, ValueError, yaml.YAMLError):
        return
    if not isinstance(data, dict):
        return

    app_dict = data["app"] if isinstance(data.get("app"), dict) else data
    current_meta = app_dict.get("metadata")
    has_local_cxas = isinstance(current_meta, Mapping) and any(
        str(k).startswith(METADATA_PREFIX) for k in current_meta
    )
    if not has_server_cxas and not has_local_cxas:
        return

    merged = preserve_cxas_keys(
        existing_meta,
        current_meta if isinstance(current_meta, Mapping) else None,
    )
    if merged:
        app_dict["metadata"] = merged
    else:
        app_dict.pop("metadata", None)

    if app_cfg.suffix in (".yaml", ".yml"):
        app_cfg.write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
    else:
        app_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _same_lock(a: Any, b: Any) -> bool:
    """Return True if ``a`` and ``b`` represent the same lock lease."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if a.get("by") != b.get("by"):
        return False
    if b.get("nonce") is not None:
        return a.get("nonce") == b.get("nonce")
    return a.get("until") == b.get("until") and a.get("reason") == b.get(
        "reason"
    )


@contextlib.contextmanager
def _atomic_push_lock(
    *,
    meta_store: AppMetadataStore | None,
    with_lock: bool,
    was_natively_locked: bool,
    active_lock: dict[str, Any] | None,
    caller: str,
) -> Iterator[tuple[bool, dict[str, Any] | None, Callable[[], None]]]:
    """Context manager for lock-safe pushes: CAS check/unlock -> push -> re-lock.

    Yields ``(ignore_app_lock, active_push_lock, clear_ephemeral_lock)`` so
    callers can inject the in-flight ``cxas.lock`` into staged config during
    ``Apps.import_app()`` and clear an ephemeral ``--with-lock`` lease right
    before ``Versions.create_version()`` runs. Always yields
    ``ignore_app_lock=False`` after unlocking so any concurrent forced lock
    taken during staging/upload fails closed at ``ImportApp``.
    """

    def _noop() -> None:
        return None

    if meta_store is None:
        yield False, active_lock, _noop
        return

    if not with_lock:
        caller_owns_native = bool(
            was_natively_locked
            and active_lock
            and active_lock.get("by") == caller
        )
        if not caller_owns_native:
            yield False, active_lock, _noop
            return

        def _verify_and_unlock(d: dict[str, Any]) -> None:
            existing = AppMetadataStore._active_lock(d.get(LOCK_KEY))
            if existing and existing.get("by") != caller:
                raise LockHeldError(existing)
            if existing is None or not _same_lock(existing, active_lock):
                raise LockHeldError(
                    existing or {"by": "unknown", "until": "released"},
                    f"Lock held by {caller} was released or replaced before "
                    "push started.",
                )

        meta_store.update(
            _verify_and_unlock,
            native_lock=False,
            check_lock=False,
            _forbid_untracked_native_lock=True,
        )

        try:
            yield False, active_lock, _noop
        finally:

            def _restore_owner_native(d: dict[str, Any]) -> None:
                current_lock = AppMetadataStore._active_lock(d.get(LOCK_KEY))
                if current_lock is None or not _same_lock(
                    current_lock, active_lock
                ):
                    raise _LockOwnershipLost
                if active_lock is not None:
                    d[LOCK_KEY] = active_lock

            try:
                meta_store.update(
                    _restore_owner_native,
                    native_lock=True,
                    check_lock=False,
                    _forbid_untracked_native_lock=True,
                )
            except (_LockOwnershipLost, LockHeldError):
                logger.warning(
                    "Lock ownership changed during push; skipping native lock "
                    "restoration to avoid clobbering the current lock state."
                )
            except Exception as relock_err:  # noqa: BLE001
                logger.warning(
                    "Could not restore native lock after push: %s",
                    relock_err,
                )
                meta_store._relock_best_effort()
        return

    # ``--with-lock``: combine ownership check/acquisition AND clearing native
    # ``App.locked`` into a single CAS ``update()`` with a unique nonce, then
    # enter ``try ... finally`` immediately so a transient error can never leak
    # a 60-minute lease or steal a concurrent forced operator lock.
    nonce = uuid.uuid4().hex
    acquired_for_push = False
    held_lock: dict[str, Any] | None = None
    ephemeral_cleared = False
    ownership_lost = False

    def _acquire_and_unlock(d: dict[str, Any]) -> None:
        nonlocal acquired_for_push, held_lock
        existing = AppMetadataStore._active_lock(d.get(LOCK_KEY))
        if existing and existing.get("by") != caller:
            raise LockHeldError(existing)
        if existing and existing.get("by") == caller:
            acquired_for_push = False
            held_lock = dict(existing)
        else:
            acquired_for_push = True
            held_lock = {
                "by": caller,
                "until": _to_iso(_now() + datetime.timedelta(minutes=60)),
                "reason": "cxas push --with-lock",
                "nonce": nonce,
            }
            d[LOCK_KEY] = held_lock
            d.pop(LOCK_POLICY_KEY, None)

    try:
        meta_store.update(
            _acquire_and_unlock,
            native_lock=False,
            check_lock=False,
            _forbid_untracked_native_lock=True,
        )
    except gexc.NotFound:
        # App does not exist yet (first push to a configured app_id): skip
        # pre-push unlock and natively lock the app once import creates it.
        try:
            yield False, None, _noop
        finally:

            def _set_policy_lock(d: dict[str, Any]) -> None:
                d[LOCK_POLICY_KEY] = "managed"

            try:
                meta_store.update(
                    _set_policy_lock, native_lock=True, check_lock=False
                )
            except gexc.NotFound:
                # Import failed before creating the app; nothing to lock.
                pass
            except Exception as relock_err:  # noqa: BLE001
                logger.warning(
                    "Could not lock newly created app after --with-lock "
                    "push: %s",
                    relock_err,
                )
                meta_store._relock_best_effort()
        return

    def _clear_ephemeral_lock() -> None:
        nonlocal ephemeral_cleared, ownership_lost
        if not acquired_for_push:
            return

        def _pop_ephemeral(d: dict[str, Any]) -> None:
            current_lock = AppMetadataStore._active_lock(d.get(LOCK_KEY))
            if current_lock is None or not _same_lock(current_lock, held_lock):
                raise _LockOwnershipLost
            d.pop(LOCK_KEY, None)

        try:
            meta_store.update(
                _pop_ephemeral, native_lock=False, check_lock=False
            )
            ephemeral_cleared = True
        except _LockOwnershipLost:
            ownership_lost = True
            logger.warning(
                "Lock ownership changed during --with-lock push; keeping the "
                "current lock state untouched before version creation."
            )

    try:
        yield False, held_lock, _clear_ephemeral_lock
    finally:
        if ownership_lost:
            logger.warning(
                "Lock ownership was lost during --with-lock push; skipping "
                "lock restoration to avoid clobbering the current lock state."
            )
        else:

            def _restore_lock(d: dict[str, Any]) -> None:
                current_lock = AppMetadataStore._active_lock(d.get(LOCK_KEY))
                if acquired_for_push and ephemeral_cleared:
                    if current_lock is not None:
                        raise _LockOwnershipLost
                elif current_lock is None or not _same_lock(
                    current_lock, held_lock
                ):
                    raise _LockOwnershipLost
                if acquired_for_push:
                    d.pop(LOCK_KEY, None)
                    d[LOCK_POLICY_KEY] = "managed"
                elif held_lock is not None:
                    d[LOCK_KEY] = held_lock

            try:
                meta_store.update(
                    _restore_lock,
                    native_lock=True,
                    check_lock=False,
                    _forbid_untracked_native_lock=True,
                )
            except (_LockOwnershipLost, LockHeldError):
                logger.warning(
                    "Lock ownership changed during --with-lock push; skipping "
                    "lock restoration to avoid clobbering the current lock "
                    "state."
                )
            except Exception as relock_err:  # noqa: BLE001
                logger.warning(
                    "Could not restore native lock after --with-lock push: %s",
                    relock_err,
                )
                meta_store._relock_best_effort()


def _enforce_push_gates(
    *,
    app_name: str | None,
    meta_store: AppMetadataStore | None,
    existing_meta: Mapping[str, str],
    is_natively_locked: bool,
    active_lock: dict[str, Any] | None,
    caller: str,
    with_lock: bool,
    on_console_diff: str,
    app_exists: bool = True,
) -> None:
    """Lock and console-diff gates shared by full and ``--patch`` pushes."""
    # 1. Enforce foreign edit lock (never overridden even by --force).
    if active_lock and active_lock.get("by") != caller:
        err = LockHeldError(active_lock)
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)

    has_lock_policy = bool(_decode_cxas(existing_meta).get(LOCK_POLICY_KEY))
    if (
        app_name
        and is_natively_locked
        and active_lock is None
        and not has_lock_policy
    ):
        print(
            f"Error: App '{app_name}' is natively locked outside cxas "
            "(no cxas.lock metadata). Run `cxas app-unlock --force` first "
            "(or unlock in Cloud Console) before pushing.",
            file=sys.stderr,
        )
        sys.exit(1)

    if (
        app_name
        and is_natively_locked
        and not with_lock
        and not (active_lock and active_lock.get("by") == caller)
    ):
        print(
            f"Error: App '{app_name}' is natively locked. "
            "Pass --with-lock to atomically unlock/push/re-lock, or run "
            "`cxas app-unlock` first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # 2. Stateless CES-side drift gate against cxas.last_push. Without a
    # baseline on an existing app, --on-console-diff=fail still checks for
    # edits since the app was created, so a never-pushed app cannot silently
    # lose Console edits. Non-existent apps (404 on first push to a configured
    # app_id) have no changelogs to check.
    has_baseline = f"{METADATA_PREFIX}last_push" in existing_meta
    if (
        app_name
        and app_exists
        and meta_store is not None
        and on_console_diff != "overwrite"
        and (has_baseline or on_console_diff == "fail")
    ):
        try:
            drift_report = (
                check_drift(app_name, store=meta_store)
                if has_baseline
                else changes_since_creation(
                    app_name,
                    creds=getattr(
                        getattr(meta_store, "apps", None), "creds", None
                    ),
                )
            )
        except Exception as drift_err:  # noqa: BLE001
            if on_console_diff == "fail":
                print(
                    f"Error: Console-diff check failed on {app_name}: "
                    f"{drift_err}. Refusing to push with "
                    "--on-console-diff=fail; fix the error or re-run with "
                    "--on-console-diff=overwrite.",
                    file=sys.stderr,
                )
                sys.exit(1)
            print(
                f"Warning: Console-diff check skipped: {drift_err}",
                file=sys.stderr,
            )
            drift_report = None
        if drift_report is not None and (
            getattr(drift_report, "corrupted_baseline", False)
            or (has_baseline and not drift_report.has_baseline)
        ):
            msg = (
                f"Corrupted cxas.last_push metadata on {app_name}; "
                "cannot verify console drift."
            )
            if on_console_diff == "fail":
                print(
                    f"Error: {msg} Refusing to push with "
                    "--on-console-diff=fail; re-run with "
                    "--on-console-diff=overwrite to reset the baseline.",
                    file=sys.stderr,
                )
                sys.exit(1)
            print(f"Warning: {msg}", file=sys.stderr)
        elif drift_report is not None and (
            drift_report.has_drift
            or (not drift_report.has_baseline and drift_report.entries)
        ):
            if on_console_diff == "fail":
                print(
                    f"Error: {DriftDetectedError(drift_report)}",
                    file=sys.stderr,
                )
                sys.exit(1)
            print(f"Warning: {drift_report.format_summary()}", file=sys.stderr)


def _app_push(
    app_dir: str,
    apps_client: Apps = None,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    env_file: str | None = None,
    args: argparse.Namespace | None = None,
    env: ResolvedEnv | None = None,
) -> str | None:
    """Helper to push an app to CXAS."""
    is_ephemeral = bool(args and getattr(args, "_ci_test_ephemeral", False))
    env_locked = bool(
        env is not None and getattr(env, "locked", False) and not is_ephemeral
    )
    want_locked = bool(args and getattr(args, "with_lock", False)) or env_locked
    with_lock = want_locked and bool(target_app_name)
    on_console_diff = (
        getattr(args, "on_console_diff", None) if args else None
    ) or "warn"
    fail_if_version_exists = bool(
        args and getattr(args, "fail_if_version_exists", False)
    )
    create_version = bool(args and getattr(args, "create_version", False))
    requested_version_name = (
        getattr(args, "version_name", None) if args else None
    )

    caller = current_user()
    existing_state = _safe_existing_app_state(apps_client, target_app_name)
    existing_meta = existing_state.metadata
    is_natively_locked = existing_state.native_locked
    active_lock = existing_state.active_lock
    meta_store = (
        AppMetadataStore(target_app_name, apps=apps_client, user=caller)
        if target_app_name and apps_client is not None
        else None
    )

    _enforce_push_gates(
        app_name=target_app_name,
        meta_store=meta_store,
        existing_meta=existing_meta,
        is_natively_locked=is_natively_locked,
        active_lock=active_lock,
        caller=caller,
        with_lock=with_lock,
        on_console_diff=on_console_diff,
        app_exists=existing_state.exists,
    )

    # 3. Pre-check --fail-if-version-exists before mutating CES.
    if (
        target_app_name
        and create_version
        and requested_version_name
        and fail_if_version_exists
    ):
        pre_versions = Versions(
            app_name=target_app_name,
            creds=apps_client.creds,
        )
        try:
            existing_versions = pre_versions.list_versions()
        except gexc.NotFound:
            existing_versions = []
        if any(
            getattr(v, "display_name", None) == requested_version_name
            for v in existing_versions
        ):
            print(
                f"Error: App version '{requested_version_name}' already exists "
                f"on {target_app_name} (--fail-if-version-exists).",
                file=sys.stderr,
            )
            sys.exit(1)

    temp_dir = tempfile.mkdtemp()
    temp_zip = tempfile.mktemp(suffix=".zip")
    inner_dir = os.path.join(temp_dir, "agent")
    os.makedirs(inner_dir)

    valid_roots = [
        "app.yaml",
        "app.json",
        "global_instruction.txt",
        "environment.json",
        "agents",
        "tools",
        "examples",
        "guardrails",
        "toolsets",
        "evaluations",
        "evaluationDatasets",
        "evaluationExpectations",
        ".github/workflows",
    ]

    try:
        for item in valid_roots:
            src_path = os.path.join(app_dir, item)
            if os.path.exists(src_path):
                dst_path = os.path.join(inner_dir, item)
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                if os.path.isdir(src_path):
                    shutil.copytree(src_path, dst_path)
                else:
                    shutil.copy2(src_path, dst_path)

        # Inject explicit env_file if provided
        env_file_missing = False
        if env_file:
            if os.path.exists(env_file):
                dst_path = os.path.join(inner_dir, "environment.json")
                shutil.copy2(env_file, dst_path)
                print(
                    f"Included custom environment file "
                    f"from {env_file} as environment.json"
                )
            else:
                env_file_missing = True
                print(
                    f"Warning: Custom environment file "
                    f"'{env_file}' not found. Skipping."
                )

        # Apply env overrides to staged app.json / app.yaml BEFORE
        # $env_var and boolean env-override resolvers run.
        if env is not None and env.app_overrides:
            staged_cfg, overlay_warnings = apply_app_overrides_in_dir(
                inner_dir, env
            )
            print_env_warnings(overlay_warnings)
            if staged_cfg is not None:
                print(
                    f"Applied env '{env.name}' overrides to staged "
                    f"{staged_cfg.name}"
                )

        # Prevent overrides.app.json.displayName (or app.yaml) from renaming
        # ephemeral [CI] PR-* apps on re-runs.
        if (
            args is not None
            and getattr(args, "_ci_test_ephemeral", False)
            and display_name
        ):
            _pin_staged_app_display_name(inner_dir, display_name)
        from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
            has_bool_env_var_placeholders,
            resolve_env_booleans_in_dir,
        )

        if env_file_missing and (
            collect_env_var_declaration_names(inner_dir)
            or collect_tool_and_toolset_env_var_placeholders(inner_dir)
            or has_bool_env_var_placeholders(inner_dir)
        ):
            raise FileNotFoundError(
                f"Custom environment file '{env_file}' not found; required to "
                "resolve '$env_var' placeholders"
            )

        resolved_vars = resolve_app_env_variables_in_dir(inner_dir)
        if resolved_vars:
            print(
                f"Resolved {len(resolved_vars)} '$env_var' variable "
                f"default(s) from environment.json: {', '.join(resolved_vars)}"
            )

        # Resolve boolean $env_var placeholders and boolean environment
        # overrides in the staged inner_dir before creating the zip archive.
        resolve_env_booleans_in_dir(inner_dir)

        resolved_resources = resolve_tool_and_toolset_env_vars_in_dir(inner_dir)
        if resolved_resources:
            print(
                f"Resolved {len(resolved_resources)} '$env_var' "
                "tool/toolset field(s) from environment.json: "
                f"{', '.join(resolved_resources)}"
            )

        with _atomic_push_lock(
            meta_store=meta_store,
            with_lock=with_lock,
            was_natively_locked=is_natively_locked,
            active_lock=active_lock,
            caller=caller,
        ) as (ignore_app_lock, active_push_lock, clear_ephemeral_lock):
            # Preserve server-side cxas.* metadata keys (including any lock
            # acquired for this --with-lock window) and strip stale local
            # cxas.* keys so import_app never wipes or pollutes collab state.
            # When --create-version is enabled, omit volatile cxas.last_push
            # and cxas.lock_policy from the imported snapshot so consecutive
            # unchanged pushes present identical App.metadata to
            # CreateAppVersion (record_last_push and the resting policy lock
            # are rewritten right after create_version finishes).
            staged_meta = dict(existing_meta)
            stripped_last_push = False
            if create_version:
                stripped_last_push = (
                    staged_meta.pop(f"{METADATA_PREFIX}{LAST_PUSH_KEY}", None)
                    is not None
                )
                staged_meta.pop(f"{METADATA_PREFIX}{LOCK_POLICY_KEY}", None)
            if not is_natively_locked or active_push_lock is not None:
                staged_meta.pop(f"{METADATA_PREFIX}{LOCK_POLICY_KEY}", None)
            if active_push_lock is not None:
                staged_meta[f"{METADATA_PREFIX}{LOCK_KEY}"] = json.dumps(
                    active_push_lock, separators=(",", ":"), sort_keys=True
                )
            _inject_preserved_cxas_metadata(inner_dir, staged_meta)

            # ZIP does not support timestamps before 1980.
            # Touch files and directories in temp_dir with timestamps < 1980.
            limit_time = time.mktime((1980, 1, 1, 0, 0, 0, 0, 0, 0))
            for root, dirs, files in os.walk(temp_dir):
                for name in files:
                    path = os.path.join(root, name)
                    if os.path.getmtime(path) < limit_time:
                        os.utime(path, None)
                for name in dirs:
                    path = os.path.join(root, name)
                    if os.path.getmtime(path) < limit_time:
                        os.utime(path, None)

            # Zip the filtered agent directory
            shutil.make_archive(temp_zip.replace(".zip", ""), "zip", temp_dir)

            with open(temp_zip, "rb") as f:
                app_content = f.read()

            # If no app is specified, the SDK creates a new app with the
            # provided display_name.
            print("Uploading to CES...")

            if target_app_name:
                conflict_strategy = (
                    "OVERWRITE"
                    if args and getattr(args, "overwrite", False)
                    else None
                )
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
            app_name = _handle_import_result(
                result, "pushed to" if identifier else "pushed"
            )

            def _record_post_push_baseline(*, quiet: bool = False) -> None:
                if not app_name or apps_client is None:
                    return
                try:
                    post_store = (
                        meta_store
                        if meta_store is not None
                        and app_name == target_app_name
                        else AppMetadataStore(
                            app_name, apps=apps_client, user=caller
                        )
                    )
                    record_last_push(
                        app_name,
                        store=post_store,
                        user=caller,
                        app_dir=app_dir,
                    )
                except Exception as rec_err:  # noqa: BLE001
                    if not quiet:
                        print(
                            "Warning: Could not record cxas.last_push "
                            f"baseline: {rec_err}",
                            file=sys.stderr,
                        )

            try:
                # Create version BEFORE recording cxas.last_push and after
                # clearing any ephemeral --with-lock lease so immutable
                # snapshots never capture push-window metadata and CES
                # version dedup works reliably across unchanged pushes.
                if create_version and app_name:
                    clear_ephemeral_lock()
                    print(f"Creating version for {app_name}...")
                    versions_client = Versions(
                        app_name=app_name,
                        creds=apps_client.creds,
                    )
                    version_display_name = (
                        requested_version_name
                        or f"import-{time.strftime('%Y%m%d%H%M%S')}"
                    )
                    description = getattr(args, "version_description", None)
                    try:
                        version = versions_client.create_version(
                            display_name=version_display_name,
                            description=description,
                        )
                    except BaseException:
                        if stripped_last_push:
                            _record_post_push_baseline(quiet=True)
                        raise
                    version_name = version.name
                    actual_display = getattr(version, "display_name", None)
                    if (
                        isinstance(actual_display, str)
                        and actual_display
                        and actual_display != version_display_name
                    ):
                        msg = (
                            "CES deduplicated version creation because the "
                            f"draft is unchanged since existing version "
                            f"'{actual_display}' ({version_name}); requested "
                            f"version name '{version_display_name}' was not "
                            "applied."
                        )
                        if fail_if_version_exists:
                            if stripped_last_push:
                                _record_post_push_baseline(quiet=True)
                            print(f"Error: {msg}", file=sys.stderr)
                            sys.exit(1)
                        print(f"Warning: {msg}", file=sys.stderr)
                    print(
                        f"Created app version: {version_name} "
                        "with display name "
                        f"{actual_display or version_display_name}"
                    )
                    args.created_version_name = version_name

                # Record stateless CES-side drift baseline (cxas.last_push).
                _record_post_push_baseline()
            finally:
                if (
                    not target_app_name
                    and want_locked
                    and app_name
                    and apps_client is not None
                ):
                    new_lock_store = AppMetadataStore(
                        app_name, apps=apps_client, user=caller
                    )

                    def _set_new_policy_lock(d: dict[str, Any]) -> None:
                        d[LOCK_POLICY_KEY] = "managed"

                    try:
                        new_lock_store.update(
                            _set_new_policy_lock,
                            native_lock=True,
                            check_lock=False,
                        )
                    except Exception as lock_err:  # noqa: BLE001
                        logger.warning(
                            "Could not lock newly created app %s: %s",
                            app_name,
                            lock_err,
                        )
                        new_lock_store._relock_best_effort()

        return app_name

    except Exception as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)
    finally:
        if os.path.exists(temp_zip):
            os.remove(temp_zip)
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def app_create(args: argparse.Namespace) -> None:
    """Handles the 'create' command."""
    print(f"Creating app: {args.name}")
    apps_client = Apps(project_id=args.project_id, location=args.location)
    try:
        app = apps_client.create_app(
            app_id=args.app_id,
            display_name=args.name,
            description=args.description,
        )
        print(f"App created successfully: {app.name}")
    except Exception as e:
        print(f"Failed to create app: {e}")
        sys.exit(1)


def app_delete(args: argparse.Namespace) -> None:
    """Handles the 'delete' command."""
    explicit_app_name = getattr(args, "app_name", None)
    explicit_display_name = getattr(args, "display_name", None)
    explicit_project_id = getattr(args, "project_id", None)
    explicit_location = getattr(args, "location", None)
    runtime: ResolvedRuntimeConfig | None = None
    env: ResolvedEnv | None = None
    if _has_env_configured(args):
        try:
            runtime = resolve_runtime_config(
                getattr(args, "env", None),
                cli_overrides={
                    "project_id": explicit_project_id,
                    "location": explicit_location,
                    "app_name": explicit_app_name,
                    "display_name": explicit_display_name,
                },
            )
            env = runtime.env
            guard_env_var_conflict(
                env,
                explicit_selectors={
                    "--app-name": explicit_app_name,
                    "--display-name": explicit_display_name,
                    "--project-id": explicit_project_id,
                    "--location": explicit_location,
                },
            )
            guard_protected_mutation(
                env,
                command="delete",
                allow_protected=getattr(args, "allow_protected", False),
            )
        except EnvError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if env is not None and runtime is not None:
        print_env_warnings(runtime.warnings)
        if not getattr(args, "project_id", None) and runtime.project_id:
            args.project_id = runtime.project_id
        if not getattr(args, "location", None) and runtime.location:
            args.location = runtime.location

    app_name_arg = explicit_app_name
    display_name_arg = explicit_display_name
    if not app_name_arg and not display_name_arg and runtime is not None:
        if runtime.app_name:
            app_name_arg = runtime.app_name
        elif runtime.display_name:
            display_name_arg = runtime.display_name
            args.display_name = display_name_arg

    if app_name_arg:
        print(f"Deleting App: {app_name_arg}")
        project_id = Common._get_project_id(app_name_arg)
        location = Common._get_location(app_name_arg)
        app_name = app_name_arg
    elif args.display_name and args.project_id and args.location:
        print(f"Deleting App by Display Name: {args.display_name}")
        project_id = args.project_id
        location = args.location
        app_name = None
    else:
        print(
            "Error: Must provide either --app_name OR "
            "(--display_name, --project_id, --location)"
        )
        sys.exit(1)

    if not project_id or not location:
        print("Error: Could not determine project_id or location.")
        sys.exit(1)

    apps_client = Apps(project_id=project_id, location=location)

    try:
        if not app_name:
            # Lookup by display name
            app = apps_client.get_app_by_display_name(args.display_name)
            if app:
                app_name = app.name
                print(f"Found app ID: {app_name}")
            else:
                print(
                    f"App with display name '{args.display_name}' "
                    "not found. Nothing to delete."
                )
                return

        apps_client.delete_app(app_name=app_name, force=args.force)
        print(f"Successfully deleted {app_name}")
    except Exception as e:
        print(f"Failed to delete app: {e}")
        sys.exit(1)


def app_branch(args: argparse.Namespace) -> None:
    """Handles the 'branch' command."""
    print(f"Branching from {args.source} to {args.new_name}")
    # Composite operation: pull existing, create new, push content.

    apps_client, app_name, _ = _resolve_app_args(args.source, args)
    env_file = getattr(args, "env_file", None)

    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            print("Pulling source app...")
            _app_pull(apps_client, app_name, temp_dir)

            extracted_dirs = [
                d
                for d in os.listdir(temp_dir)
                if os.path.isdir(os.path.join(temp_dir, d))
            ]
            app_dir = (
                os.path.join(temp_dir, extracted_dirs[0])
                if extracted_dirs
                else temp_dir
            )

            print("Pushing branched app...")
            _app_push(
                app_dir=app_dir,
                apps_client=apps_client,
                display_name=args.new_name,
                env_file=env_file,
            )
        except Exception as e:
            print(f"Failed to branch app: {e}")
            sys.exit(1)


def apps_list(args: argparse.Namespace) -> None:
    """Handles the 'apps list' command."""
    print(f"Listing apps for project {args.project_id} in {args.location}...")
    apps_client = Apps(project_id=args.project_id, location=args.location)
    try:
        apps = apps_client.list_apps()
        if not apps:
            print("No apps found.")
            return

        # Attempt to format output using pandas if available.
        try:
            import pandas as pd  # noqa: PLC0415

            data = [
                {"Display Name": app.display_name, "Name": app.name}
                for app in apps
            ]
            df = pd.DataFrame(data)
            print("\nApps:")
            print(df.to_string(index=False))
        except ImportError:
            for app in apps:
                print(f"- {app.display_name} ({app.name})")

    except Exception as e:
        print(f"Failed to list apps: {e}")
        sys.exit(1)


def apps_get(args: argparse.Namespace) -> None:
    """Handles the 'apps get' command."""
    print(f"Getting app: {args.app}")

    apps_client, app_name, _ = _resolve_app_args(args.app, args)

    try:
        app = apps_client.get_app(app_name=app_name)
        print("\nApp Details:")
        print(f"Name: {app.name}")
        print(f"Display Name: {app.display_name}")
        print(f"Description: {getattr(app, 'description', '')}")
        print(f"Create Time: {getattr(app, 'create_time', '')}")
        print(f"Update Time: {getattr(app, 'update_time', '')}")
        # Note: could dump full JSON if needed.
    except Exception as e:
        print(f"Failed to get app details: {e}")
        sys.exit(1)


def _run_single_resource_rules(
    *,
    flag: str,
    rule_id: str,
    resource_path: Path,
    resource_dir_path: Path,
    app_root: Path,
    registry: Any,
    context: Any,
    report: Any,
) -> None:
    """Runs single-resource lint rules with cxaslint.yaml overrides."""
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        LintConfig,
        Severity,
        find_agent_config,
    )

    config = LintConfig.load(app_root)

    def _run_rule(rule_obj: Any, target: Path, content: str) -> None:
        rel = str(target.relative_to(app_root))
        if config.is_ignored(rel):
            return
        sev = config.get_severity(rule_obj, rel)
        if sev == Severity.OFF:
            return
        for result in rule_obj.check(target, content, context):
            result.severity = sev
            report.add(result)

    rule_obj = registry.get(rule_id)
    if rule_obj is not None:
        _run_rule(rule_obj, resource_dir_path, "")

    if flag == "agent":
        a019 = registry.get("A019")
        cfg_file = (
            resource_path
            if resource_path.is_file()
            else find_agent_config(resource_dir_path)
        )
        if a019 is not None and cfg_file is not None:
            _run_rule(a019, cfg_file, cfg_file.read_text(encoding="utf-8"))


def app_lint(args: argparse.Namespace) -> None:
    """Handles the 'lint' command."""
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        SINGLE_RESOURCE_RULES,
        LintContext,
        LintReport,
        build_registry,
    )

    registry = build_registry()

    model_override = getattr(args, "model", None)
    model_only = getattr(args, "model_only", False)

    if getattr(args, "list_rules", False):
        print("CXAS Agent Linter — Available Rules")
        print("=" * 60)
        registry.list_rules(model=model_override, model_only=model_only)
        sys.exit(0)

    json_output = getattr(args, "json_output", False)
    show_fixes = getattr(args, "fix", False)

    # Per-resource validation (--agent, --tool, etc.)
    resource_parent_dirs = {
        "agents",
        "tools",
        "toolsets",
        "guardrails",
        "evaluations",
        "evaluationExpectations",
        "evaluationDatasets",
    }
    for flag, rule_id in SINGLE_RESOURCE_RULES.items():
        resource_dir = getattr(args, flag, None)
        if not resource_dir:
            continue

        env_file_arg = getattr(args, "env_file", None)
        resolved_env_file = (
            Path(env_file_arg).resolve() if env_file_arg else None
        )
        resource_path = Path(resource_dir).resolve()
        resource_dir_path = (
            resource_path if resource_path.is_dir() else resource_path.parent
        )
        app_root_guess = (
            resource_dir_path.parent.parent
            if resource_dir_path.parent.name in resource_parent_dirs
            else resource_dir_path.parent
        )
        report = LintReport()
        context = LintContext(
            project_root=app_root_guess,
            app_dir=app_root_guess,
            evals_dir=app_root_guess / "evals",
            app_root=app_root_guess,
            env_file=resolved_env_file,
        )
        if not json_output:
            print(f"Validating {flag}: {resource_dir_path.name}")
            print("=" * 60)
        _run_single_resource_rules(
            flag=flag,
            rule_id=rule_id,
            resource_path=resource_path,
            resource_dir_path=resource_dir_path,
            app_root=app_root_guess,
            registry=registry,
            context=context,
            report=report,
        )
        report.print_and_exit(json_output, show_fixes)
        return

    # Full app lint
    target_dir = Path(getattr(args, "app_dir", None) or ".").resolve()

    limit_agents = None
    agents_arg = getattr(args, "agents", None)
    if agents_arg:
        limit_agents = {a.strip() for a in agents_arg.split(",")}

    limit_tools = None
    tools_arg = getattr(args, "tools", None)
    if tools_arg:
        limit_tools = {t.strip() for t in tools_arg.split(",")}

    specific_rules = None
    rule_arg = getattr(args, "rule", None)
    if rule_arg:
        specific_rules = {r.strip() for r in rule_arg.split(",")}

    report = _lint_app_dir(
        target_dir,
        env_file=getattr(args, "env_file", None),
        json_output=json_output,
        limit_agents=limit_agents,
        limit_tools=limit_tools,
        model_override=model_override,
        model_only=model_only,
        only_category=getattr(args, "only", None),
        specific_rules=specific_rules,
        validate_only=getattr(args, "validate_only", False),
        registry=registry,
    )
    report.print_and_exit(json_output, show_fixes)


def _has_app_manifest(directory: Path) -> bool:
    """Return True if `directory` directly contains `app.json` or `app.yaml`."""
    return (directory / "app.json").is_file() or (
        directory / "app.yaml"
    ).is_file()


def _lint_app_dir(
    target_dir: Path,
    *,
    env_file: str | None = None,
    direct_app_only: bool = False,
    json_output: bool = False,
    limit_agents: set[str] | None = None,
    limit_tools: set[str] | None = None,
    model_override: str | None = None,
    model_only: bool = False,
    only_category: str | None = None,
    specific_rules: set[str] | None = None,
    validate_only: bool = False,
    registry: "RuleRegistry | None" = None,
) -> "LintReport":
    """Run offline lint discovery and rule execution against `target_dir`."""
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        Discovery,
        LintConfig,
        LintReport,
        build_context,
        build_registry,
        run_rules,
    )

    target_dir = target_dir.resolve()
    has_manifest = _has_app_manifest(target_dir)
    if direct_app_only and not has_manifest:
        print(f"ERROR: No app.json or app.yaml found in {target_dir}")
        print(
            "Pass --app-dir pointing directly to the app directory "
            "containing app.json or app.yaml."
        )
        sys.exit(1)

    if has_manifest:
        project_root = LintConfig.find_project_root(target_dir)
        config = LintConfig.load(project_root)
        if project_root != target_dir:
            configured_app = (project_root / config.app_dir).resolve()
            configured_has_manifest = _has_app_manifest(configured_app)
            has_root_manifest = _has_app_manifest(project_root)
            is_sole_nested_app = (
                configured_app == target_dir.parent
                and not configured_has_manifest
                and not any(
                    d != target_dir
                    and d.is_dir()
                    and not d.name.startswith(".")
                    and _has_app_manifest(d)
                    for d in configured_app.iterdir()
                )
            )
            if not (
                configured_app == target_dir
                or is_sole_nested_app
                or (configured_app == project_root and not has_root_manifest)
            ):
                project_root = target_dir
                config = LintConfig.load(target_dir)
        app_dir = target_dir
        if project_root != target_dir:
            evals_candidate = project_root / config.evals_dir
            if not evals_candidate.is_dir() and (target_dir / "evals").is_dir():
                evals_dir = target_dir / "evals"
            else:
                evals_dir = evals_candidate
        else:
            evals_dir = project_root / config.evals_dir
    else:
        project_root = target_dir
        config = LintConfig.load(project_root)
        app_dir = project_root / config.app_dir
        evals_dir = project_root / config.evals_dir

    discovery = Discovery(
        app_dir,
        evals_dir,
        limit_agents=limit_agents,
        limit_tools=limit_tools,
    )

    if not discovery.app_root:
        if not json_output:
            print(f"ERROR: No app directory found under {app_dir}")
            print(
                "Ensure the directory contains app.json/app.yaml and agents/. "
                "Use --app-dir to specify the app location."
            )
        else:
            print(
                json.dumps(
                    [
                        {
                            "file": str(app_dir),
                            "severity": "error",
                            "rule_id": "SETUP",
                            "message": (
                                f"No app directory found under {app_dir}"
                            ),
                        }
                    ]
                )
            )
        sys.exit(1)

    resolved_env_file = Path(env_file).resolve() if env_file else None
    context = build_context(
        project_root,
        config,
        discovery,
        model_override=model_override,
        env_file=resolved_env_file,
    )

    if not json_output:
        print(f"Linting app: {discovery.app_root.name}")
        print("=" * 60)
        if context.model:
            print(f"  Model:     {context.model}")
        agents = discovery.discover_agents()
        tools = discovery.discover_tools()
        callbacks = discovery.discover_callbacks()
        evals = discovery.discover_evals()
        print(f"  Agents:    {len(agents)}")
        print(f"  Tools:     {len(tools)}")
        print(f"  Callbacks: {len(callbacks)}")
        print(f"  Evals:     {len(evals)}")

    categories = None
    if validate_only:
        categories = ["structure", "config", "schema"]
    elif only_category:
        categories = [only_category]

    report = LintReport()
    registry = registry or build_registry()
    run_rules(
        registry,
        config,
        context,
        discovery,
        report,
        categories=categories,
        specific_rules=specific_rules,
        model_only=model_only,
    )
    return report


def app_init(args: argparse.Namespace) -> None:
    """Handles the 'init' command -- copies skill files."""

    target_dir = Path(getattr(args, "target_dir", ".")).resolve()
    force = getattr(args, "force", False)
    skills_root = Path(sys.prefix) / "share" / "cxas-scrapi" / "skills"

    if not skills_root.exists():
        print(f"ERROR: Bundled skills not found at {skills_root}")
        print(
            "This may happen if cxas-scrapi was installed without skill data."
        )
        sys.exit(1)

    overwrite_all = force
    copied, skipped = 0, 0

    for item in sorted(skills_root.iterdir()):
        dest = target_dir / item.name
        if dest.exists() and not overwrite_all:
            choice = _prompt_overwrite(
                item.name, getattr(args, "no_input", False)
            )
            if choice == "abort":
                print("Aborted.")
                sys.exit(0)
            elif choice == "all":
                overwrite_all = True
            elif choice == "skip":
                skipped += 1
                print(f"  Skipped: {item.name}")
                continue

        if item.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)

        copied += 1
        print(f"  Installed: {item.name}")

    print(f"\nDone. {copied} installed, {skipped} skipped.")


def _prompt_overwrite(name: str, no_input: bool = False) -> str:
    """Prompt user for overwrite decision."""
    if not sys.stdin.isatty() or no_input:
        msg = (
            f"ERROR: '{name}' already exists. "
            "Non-interactive environment detected or --no-input specified."
        )
        print(msg, file=sys.stderr)
        print("Use --force to overwrite.", file=sys.stderr)
        sys.exit(1)

    while True:
        choice = (
            input(
                f"  '{name}' already exists. "
                "[o]verwrite / [a]ll / [s]kip / [q]uit? "
            )
            .strip()
            .lower()
        )
        if choice in ("o", "overwrite"):
            return "yes"
        if choice in ("a", "all"):
            return "all"
        if choice in ("s", "skip"):
            return "skip"
        if choice in ("q", "quit"):
            return "abort"


def _print_impact_list(label: str, items: list[str]) -> None:
    print(f"\n  {label} ({len(items)}):")
    if not items:
        print("    (none)")
        return
    for item in items:
        print(f"    - {item}")


def app_impact(args: argparse.Namespace) -> None:
    """Handles the 'impact' command for dependency and blast-radius analysis."""
    import json

    from cxas_scrapi.utils.impact_analyzer import (
        analyze_app_summary,
        analyze_git_diff,
        analyze_target,
    )

    app_dir = Path(getattr(args, "app_dir", ".") or ".").resolve()
    target = getattr(args, "target", None)
    git_ref = getattr(args, "diff", None)
    json_output = bool(
        getattr(args, "json_output", False) or getattr(args, "json", False)
    )

    if target and git_ref:
        err_msg = "Cannot specify both --target and --diff simultaneously."
        if json_output:
            print(json.dumps({"error": err_msg}, indent=2))
        else:
            print(f"ERROR: {err_msg}", file=sys.stderr)
        sys.exit(1)

    try:
        if target:
            res = analyze_target(app_dir, target)
            if json_output:
                print(json.dumps(res.to_dict(), indent=2))
            else:
                print(f"CXAS Impact Analysis — Target: {res.target}")
                print("=" * 60)
                if res.defined_in:
                    print(f"  Defined in: {', '.join(res.defined_in)}")
                _print_impact_list("Affected Agents", res.affected_agents)
                _print_impact_list("Affected Callbacks", res.affected_callbacks)
                _print_impact_list("Affected Tools", res.affected_tools)
                _print_impact_list(
                    "Affected Instructions", res.affected_instructions
                )
                _print_impact_list(
                    "Affected Evaluations", res.affected_evaluations
                )
            sys.exit(0)

        if git_ref:
            diff_res = analyze_git_diff(app_dir, git_ref=git_ref)
            if json_output:
                print(json.dumps(diff_res.to_dict(), indent=2))
            else:
                print(f"CXAS Impact Analysis — Git Diff vs {diff_res.git_ref}")
                print("=" * 60)
                _print_impact_list("Changed Files", diff_res.changed_files)
                _print_impact_list(
                    "Changed Resources", diff_res.changed_resources
                )
                _print_impact_list("Affected Agents", diff_res.affected_agents)
                _print_impact_list(
                    "Affected Callbacks", diff_res.affected_callbacks
                )
                _print_impact_list("Affected Tools", diff_res.affected_tools)
                _print_impact_list(
                    "Affected Instructions", diff_res.affected_instructions
                )
                _print_impact_list(
                    "Affected Evaluations", diff_res.affected_evaluations
                )
            sys.exit(0)

        summary = analyze_app_summary(app_dir)
        if json_output:
            print(json.dumps(summary.to_dict(), indent=2))
        else:
            print(f"CXAS Dependency & Impact Summary — {app_dir.name}")
            print("=" * 60)
            print("  Resource Counts:")
            for k, count in summary.resource_counts.items():
                print(f"    {k:14s}: {count}")
            print("\n  Top High-Impact Resources:")
            top_items = [
                r
                for r in summary.high_impact_resources
                if r["dependent_count"] > 0
            ][:10]
            if not top_items:
                print("    (none)")
            else:
                for item in top_items:
                    print(
                        f"    - {item['target']} "
                        f"(dependents: {item['dependent_count']}, "
                        f"evals: {len(item['affected_evaluations'])})"
                    )
            _print_impact_list(
                "Orphan / Unreferenced Resources", summary.orphan_resources
            )
        sys.exit(0)

    except Exception as exc:
        if json_output:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
