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
import hashlib
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.common import Common
from cxas_scrapi.core.contracts import (
    ArtifactDescriptor,
    descriptor_path_for_archive,
)
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions
from cxas_scrapi.utils.env_vars import (
    collect_env_var_declaration_names,
    collect_tool_and_toolset_env_var_placeholders,
    extract_env_variable_defaults,
    has_bool_env_var_placeholders,
    preserve_env_var_placeholders_on_pull,
    preserve_tool_and_toolset_env_vars_on_pull,
    resolve_app_env_variables_in_dir,
    resolve_env_booleans_in_dir,
    resolve_tool_and_toolset_env_vars_in_dir,
)
from cxas_scrapi.utils.feature_flags import is_profiles_enabled
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    YAML_EXTENSIONS,
    load_config_text,
)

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


def app_pull(args: argparse.Namespace) -> None:
    """Handles the 'pull' command."""
    print(f"Pulling app: {args.app}")

    apps_client, app_name, _ = _resolve_app_args(args.app, args)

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
        args.target_dir,
        getattr(args, "overwrite", False),
        app_version=app_version,
        app_dir_name=getattr(args, "app_dir_name", None),
    )


def _app_pull(
    apps_client: Apps,
    app_name: str,
    target_dir: str,
    overwrite: bool = False,
    app_version: str | None = None,
    app_dir_name: str | None = None,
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

        print("Successfully pulled app.")

    except Exception as e:
        print(f"Failed to pull app: {e}")
        sys.exit(1)


_BUILD_OUTPUT_MARKER = ".cxas-build-output"
_ARCHIVE_PUSH_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    TypeError,
    KeyError,
)


def _validate_pinnable_app_version(app_version: str | None) -> str:
    """Return ``app_version`` when it names a concrete immutable version."""
    if not app_version or not app_version.strip():
        raise ValueError(
            "Cannot pin --deployment without a concrete app_version "
            "(pass --create-version or provide an artifact descriptor "
            "with a concrete app_version)."
        )
    normalized = app_version.strip()
    if normalized in ("-", "versions/-") or normalized.endswith("/versions/-"):
        raise ValueError(
            f"Refusing to pin --deployment to draft version '{normalized}'; "
            "CES serves the mutable draft at 'versions/-'. Pass "
            "--create-version to create a concrete immutable version first."
        )
    return normalized


def _load_verified_archive(
    archive: str,
) -> tuple[bytes, Path, ArtifactDescriptor]:
    """Load an archive ZIP and verify its SHA-256 against ``.artifact.json``."""
    zip_path = Path(archive)
    if not zip_path.is_file():
        raise FileNotFoundError(f"Archive file not found: {zip_path}")
    desc_path = descriptor_path_for_archive(zip_path)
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
    concrete_version = _validate_pinnable_app_version(app_version)
    deployment_id = (
        deployment.rsplit("/deployments/", 1)[-1]
        if "/deployments/" in deployment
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
        or f"{app_name}/deployments/{deployment_id}"
    )
    print(f"Pinned deployment {pinned_name} to {concrete_version}")
    return concrete_version, pinned_name


def _app_push_archive(
    archive: str,
    apps_client: Apps,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    args: argparse.Namespace | None = None,
) -> str | None:
    """Upload a pre-packaged ``.zip`` archive verbatim and update its descriptor."""
    try:
        app_content, desc_path, descriptor = _load_verified_archive(archive)
        deployment = getattr(args, "deployment", None) if args else None
        create_version = (
            bool(getattr(args, "create_version", False)) if args else False
        )
        if deployment and not create_version:
            _validate_pinnable_app_version(descriptor.app_version)

        print("Uploading to CES...")
        if target_app_name:
            conflict_strategy = (
                "OVERWRITE"
                if args and getattr(args, "overwrite", False)
                else None
            )
            result = apps_client.import_app(
                app_name=target_app_name,
                app_content=app_content,
                conflict_strategy=conflict_strategy,
            )
        else:
            result = apps_client.import_as_new_app(
                display_name=display_name, app_content=app_content
            )
        app_name = _handle_import_result(
            result, "pushed to" if identifier else "pushed"
        )

        created_version: str | None = None
        if create_version and app_name and args is not None:
            created_version = _create_pushed_version(
                apps_client, app_name, args
            )
            descriptor = replace(descriptor, app_version=created_version)
            descriptor.save_json(desc_path)

        if deployment and app_name:
            concrete_version, pinned_name = _pin_deployment_version(
                apps_client,
                app_name,
                deployment,
                created_version or descriptor.app_version,
            )
            descriptor = replace(
                descriptor,
                app_version=concrete_version,
                deployment=pinned_name,
            )
            descriptor.save_json(desc_path)

        return app_name
    except _ARCHIVE_PUSH_ERRORS as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)


def app_push(args: argparse.Namespace) -> str | None:
    """Handles the 'push' command."""
    if getattr(args, "patch", False):
        from cxas_scrapi.cli.hot_patch_cli import run_hot_patch_cli

        return run_hot_patch_cli(args)

    archive = getattr(args, "archive", None)
    app_dir = args.app_dir if args.app_dir else "."
    if archive:
        print(f"Pushing archive {archive}...")
    else:
        print(f"Pushing app from {app_dir}...")

    target_app = getattr(args, "to", None)
    app_name_arg = getattr(args, "app_name", None)
    identifier = target_app or app_name_arg

    if identifier:
        apps_client, app_name, display_name = _resolve_app_args(
            identifier, args
        )
        print("Pushing to existing app... Overwriting if supported.")
    else:
        apps_client = Apps(project_id=args.project_id, location=args.location)
        app_name = None
        print("No target specified, using existing name if needed.")
        display_name = getattr(args, "display_name", None) or "Pushed Agent"

    if archive:
        return _app_push_archive(
            archive=archive,
            apps_client=apps_client,
            target_app_name=getattr(args, "app_name", None) or app_name,
            identifier=getattr(args, "to", None)
            or getattr(args, "app_name", None),
            display_name=getattr(args, "display_name", None) or display_name,
            args=args,
        )

    return _app_push(
        app_dir=app_dir,
        apps_client=apps_client,
        target_app_name=getattr(args, "app_name", None) or app_name,
        identifier=getattr(args, "to", None) or getattr(args, "app_name", None),
        display_name=getattr(args, "display_name", None) or display_name,
        env_file=getattr(args, "env_file", None),
        args=args,
    )


def _find_app_config_file(app_dir: Path) -> Path | None:
    """Return the app's root config file (app.json, app.yaml, or app.yml)."""
    for name in APP_CONFIG_FILENAMES:
        candidate = app_dir / name
        if candidate.is_file():
            return candidate
    return None


def _bundle_lock_policy(app_dir: str) -> bool | None:
    """Return explicit governed lock policy (`True`/`False`) or `None`."""
    cfg = _find_app_config_file(Path(app_dir))
    if cfg is None:
        return None
    try:
        data = load_config_text(
            cfg, cfg.read_text(encoding="utf-8"), yaml12=True
        )
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    raw_locked = data.get("locked")
    return raw_locked if isinstance(raw_locked, bool) else None


def _clear_staged_app_lock(staged_dir: Path) -> None:
    """Set ``locked: false`` in staged ``app.json`` / ``app.yaml`` for import."""
    cfg = _find_app_config_file(staged_dir)
    if cfg is None:
        return
    text = cfg.read_text(encoding="utf-8")
    staged_data = load_config_text(cfg, text, yaml12=True)
    if not isinstance(staged_data, dict):
        return
    staged_data["locked"] = False
    if cfg.suffix.lower() in YAML_EXTENSIONS:
        cfg.write_text(
            yaml.safe_dump(staged_data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    else:
        cfg.write_text(
            json.dumps(staged_data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def _is_app_locked(apps_client: Apps | None, app_name: str) -> bool:
    """True when the remote CES app currently has locked=True."""
    if apps_client is None:
        return False
    try:
        return getattr(apps_client.get_app(app_name), "locked", False) is True
    except Exception as e:  # noqa: BLE001
        print(f"Warning: could not read lock state of {app_name}: {e}")
        return False


def _unlock_live_app_for_import(
    apps_client: Apps,
    target_app_name: str | None,
    desired_lock: bool | None,
    was_locked: bool,
) -> str | None:
    if not (was_locked and target_app_name):
        return None
    reason = (
        "unlocking it (bundle declares locked=false)..."
        if desired_lock is False
        else "unlocking it for import (it will be re-locked afterwards)..."
    )
    print(f"Target app {target_app_name} is locked; {reason}")
    apps_client.update_app(target_app_name, locked=False)
    return target_app_name


def _restore_push_lock(
    apps_client: Apps | None, relock_target: str | None
) -> None:
    if not (relock_target and apps_client is not None):
        return
    print(f"Push did not complete; restoring lock on {relock_target}...")
    try:
        apps_client.update_app(relock_target, locked=True)
    except Exception as relock_err:  # noqa: BLE001
        print(
            f"ERROR: failed to restore lock on {relock_target}: {relock_err}",
            file=sys.stderr,
        )


def _app_push(
    app_dir: str,
    apps_client: Apps = None,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    env_file: str | None = None,
    args: argparse.Namespace | None = None,
) -> str | None:
    """Helper to push an app to CXAS."""
    if args is not None and getattr(args, "deployment", None):
        print("Error: --deployment requires --archive.")
        sys.exit(1)
    marker_path = Path(app_dir) / _BUILD_OUTPUT_MARKER
    if not marker_path.is_symlink() and marker_path.is_file():
        print(
            "Note: detected 'cxas build' output (.cxas-build-output); for "
            "YAML 1.2 and deterministic uploads, use 'cxas package' + "
            "'cxas push --archive <zip>'."
        )
    desired_lock = _bundle_lock_policy(app_dir)
    relock_target: str | None = None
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

        if desired_lock is True:
            print(
                "Bundle declares locked=true (governed lock): importing with "
                "locked=false and applying the lock after import."
            )
            _clear_staged_app_lock(Path(inner_dir))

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

        resolved_resources = resolve_tool_and_toolset_env_vars_in_dir(
            inner_dir, skip_schema_documents=False
        )
        if resolved_resources:
            print(
                f"Resolved {len(resolved_resources)} '$env_var' "
                "tool/toolset field(s) from environment.json: "
                f"{', '.join(resolved_resources)}"
            )

        # ZIP does not support timestamps before 1980.
        # Touch files and directories in temp_dir with timestamps before 1980.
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

        # Package and validate the local bundle before mutating remote lock.
        was_locked = bool(target_app_name) and _is_app_locked(
            apps_client, target_app_name
        )
        relock_target = _unlock_live_app_for_import(
            apps_client, target_app_name, desired_lock, was_locked
        )

        # If no target is specified, the SDK creates a new app with the
        # provided display_name.
        print("Uploading to CES...")

        if target_app_name:
            conflict_strategy = (
                "OVERWRITE"
                if args and getattr(args, "overwrite", False)
                else None
            )
            result = apps_client.import_app(
                app_name=target_app_name,
                app_content=app_content,
                conflict_strategy=conflict_strategy,
            )
        else:
            result = apps_client.import_as_new_app(
                display_name=display_name, app_content=app_content
            )
        app_name = _handle_import_result(
            result, "pushed to" if identifier else "pushed"
        )
        should_lock_after = desired_lock is True or (
            desired_lock is None and was_locked
        )
        if should_lock_after and app_name:
            relock_target = app_name

        if args and getattr(args, "create_version", False) and app_name:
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

        if should_lock_after and app_name:
            print(f"Locking app {app_name} (locked=true)...")
            relock_target = None
            apps_client.update_app(app_name, locked=True)
            print(f"App {app_name} is locked.")
        else:
            relock_target = None

        return app_name

    except Exception as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)
    finally:
        if os.path.exists(temp_zip):
            os.remove(temp_zip)
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        _restore_push_lock(apps_client, relock_target)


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

    app_name_arg = getattr(args, "app_name", None)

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


def _configure_lint_profile_context(
    context: Any,
    args: argparse.Namespace,
    app_root: Path,
    *,
    json_output: bool,
) -> None:
    """Populate profile/channel lint context; validation is injected by main."""
    if not is_profiles_enabled():
        return
    manifests_arg = getattr(args, "manifests_dir", None)
    context.manifests_dir = (
        Path(manifests_arg).resolve() if manifests_arg else None
    )
    context.profile_id = getattr(args, "profile", None)
    context.channel = getattr(args, "channel", None)
    validate = getattr(args, "validate_lint_profile_context", None)
    if validate is not None:
        validate(context, app_root, json_output=json_output)


def app_lint(args: argparse.Namespace) -> None:
    """Handles the 'lint' command."""
    from cxas_scrapi.utils.linter import (  # noqa: PLC0415
        SINGLE_RESOURCE_RULES,
        Discovery,
        LintConfig,
        LintContext,
        LintReport,
        build_context,
        build_registry,
        run_rules,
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
    for flag, rule_id in SINGLE_RESOURCE_RULES.items():
        resource_dir = getattr(args, flag, None)
        if not resource_dir:
            continue
        resource_path = Path(resource_dir).resolve()
        rule_obj = registry.get(rule_id)
        report = LintReport()
        context = LintContext(
            project_root=resource_path.parent,
            app_dir=resource_path.parent,
            evals_dir=resource_path.parent,
        )
        if not json_output:
            print(f"Validating {flag}: {resource_path.name}")
            print("=" * 60)
        if rule_obj is not None:
            for result in rule_obj.check(resource_path, "", context):
                report.add(result)
        report.print_and_exit(json_output, show_fixes)
        return

    # Full app lint
    project_root = Path(getattr(args, "app_dir", ".")).resolve()
    config = LintConfig.load(project_root)

    app_dir = project_root / config.app_dir
    evals_dir = project_root / config.evals_dir

    limit_agents = None
    agents_arg = getattr(args, "agents", None)
    if agents_arg:
        limit_agents = set(a.strip() for a in agents_arg.split(","))

    limit_tools = None
    tools_arg = getattr(args, "tools", None)
    if tools_arg:
        limit_tools = set(t.strip() for t in tools_arg.split(","))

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

    env_file_arg = getattr(args, "env_file", None)
    resolved_env_file = Path(env_file_arg).resolve() if env_file_arg else None

    context = build_context(
        project_root,
        config,
        discovery,
        model_override=model_override,
        env_file=resolved_env_file,
    )
    _configure_lint_profile_context(
        context, args, discovery.app_root, json_output=json_output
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
    if getattr(args, "validate_only", False):
        categories = ["structure", "config", "schema"]
    elif getattr(args, "only", None):
        categories = [args.only]

    specific_rules = None
    rule_arg = getattr(args, "rule", None)
    if rule_arg:
        specific_rules = set(r.strip() for r in rule_arg.split(","))

    report = LintReport()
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

    report.print_and_exit(json_output, show_fixes)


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
