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

"""CLI subcommands for Profile-Based Build (`cxas build`) and `cxas package`."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from cxas_scrapi.build.builder import (
    BuildError,
    BuildReport,
    build_all,
    build_app,
)
from cxas_scrapi.build.manifests import ManifestError
from cxas_scrapi.core.contracts import artifact_descriptor_path
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.envs import (
    ENV_NAME_VAR,
    EnvError,
    load_env,
    print_env_warnings,
)

if TYPE_CHECKING:
    import argparse

__all__ = ["app_build", "app_package"]


def _print_build_report(report: BuildReport) -> None:
    print(f"Built {report.profile_id} {report.channel} to {report.out_dir}")
    for warning in report.warnings:
        print(f"  Warning: {warning}")


def _run_all_builds(
    args: argparse.Namespace,
    env_ref: str,
    *,
    project_root: Path | None = None,
) -> None:
    reports = build_all(
        core_dir=args.core_dir,
        manifests_dir=args.manifests_dir,
        out_root=args.out,
        environment=env_ref,
        package_zip=args.zip,
        project_root=project_root,
        native_python_env=getattr(args, "native_python_env", False),
    )
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in reports]))
        return
    for report in reports:
        _print_build_report(report)


def _run_single_build(
    args: argparse.Namespace,
    env_ref: str,
    *,
    project_root: Path | None = None,
) -> None:
    report = build_app(
        core_dir=args.core_dir,
        manifests_dir=args.manifests_dir,
        profile_id=args.profile,
        channel=args.channel,
        environment=env_ref,
        out_dir=args.out,
        package_zip=args.zip,
        project_root=project_root,
        deployment=getattr(args, "deployment", None),
        native_python_env=getattr(args, "native_python_env", False),
    )
    if args.json:
        print(report.model_dump_json())
    else:
        _print_build_report(report)


def _require_non_empty_build_args(args: argparse.Namespace) -> None:
    """Exit with an error when a required or optional build flag is blank."""
    for flag, value in (
        ("--core-dir", args.core_dir),
        ("--manifests-dir", args.manifests_dir),
        ("--out", args.out),
    ):
        if not value or not value.strip():
            print(f"Error: {flag} must be a non-empty value.", file=sys.stderr)
            sys.exit(1)
    for flag, value in (
        ("--deployment", getattr(args, "deployment", None)),
        ("--project-root", getattr(args, "project_root", None)),
    ):
        if value is not None and not value.strip():
            print(f"Error: {flag} must be a non-empty value.", file=sys.stderr)
            sys.exit(1)


def _resolve_build_env(args: argparse.Namespace) -> str:
    """Resolve ``--env`` or fall back to ``CXAS_ENV``, exiting on blank/unset."""
    if args.env is not None:
        env_ref = args.env.strip()
        if not env_ref:
            print("Error: --env must be a non-empty value.", file=sys.stderr)
            sys.exit(1)
        return env_ref
    env_ref = os.environ.get(ENV_NAME_VAR, "").strip()
    if not env_ref:
        print(
            f"Error: --env is required (or set {ENV_NAME_VAR}).",
            file=sys.stderr,
        )
        sys.exit(1)
    return env_ref


def _validate_build_target_flags(args: argparse.Namespace) -> None:
    """Validate mutual exclusion between ``--all`` and single-target flags."""
    if args.all and (args.profile is not None or args.channel is not None):
        print(
            "Error: --all cannot be combined with --profile or --channel.",
            file=sys.stderr,
        )
        sys.exit(1)
    if args.all and getattr(args, "deployment", None) is not None:
        print(
            "Error: --all cannot be combined with --deployment.",
            file=sys.stderr,
        )
        sys.exit(1)
    if not args.all and (not args.profile or not args.channel):
        print(
            "Error: --profile and --channel are required unless "
            "--all is specified.",
            file=sys.stderr,
        )
        sys.exit(1)


def app_build(args: argparse.Namespace) -> None:
    """Build one target or the full profile/channel matrix and emit reports."""
    _require_non_empty_build_args(args)
    env_ref = _resolve_build_env(args)
    _validate_build_target_flags(args)
    raw_project_root = getattr(args, "project_root", None)
    project_root = (
        Path(raw_project_root) if raw_project_root is not None else None
    )
    try:
        start_dir = (
            project_root
            if project_root is not None
            else Path(args.manifests_dir).resolve().parent
        )
        resolved_env = load_env(
            env_ref, start_dir=start_dir, project_root=project_root
        )
        if resolved_env is not None:
            print_env_warnings(resolved_env.warnings)
            if not args.json:
                print(resolved_env.format_banner())
        if args.all:
            _run_all_builds(args, env_ref, project_root=project_root)
        else:
            _run_single_build(args, env_ref, project_root=project_root)
    except (
        BuildError,
        EnvError,
        ManifestError,
        OSError,
        RuntimeError,
        shutil.Error,
    ) as exc:
        print(f"Build Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _resolve_package_paths(
    args: argparse.Namespace,
) -> tuple[Path, Path, Path | None]:
    if not args.app_dir or not args.app_dir.strip():
        raise ValueError("--app-dir must be a non-empty directory path.")
    for flag, value in (("--zip", args.zip), ("--env-file", args.env_file)):
        if value is not None and not value.strip():
            raise ValueError(f"{flag} must be a non-empty file path.")
    raw_app_dir = Path(args.app_dir)
    raw_env_file = Path(args.env_file) if args.env_file is not None else None
    # ``os.path.abspath`` collapses ``..`` lexically while preserving a
    # symlinked app-dir's caller basename; ``.parent.resolve()`` resolves any
    # symlinked parent dirs so ``package_app_archive``'s no-symlink output-path
    # guard succeeds.
    abs_app_dir = Path(os.path.abspath(raw_app_dir))
    zip_path = (
        Path(args.zip)
        if args.zip is not None
        else abs_app_dir.parent.resolve() / f"{abs_app_dir.name}.zip"
    )
    return raw_app_dir, zip_path, raw_env_file


def app_package(args: argparse.Namespace) -> None:
    """Package a CES app directory into a deterministic ZIP archive."""
    try:
        raw_app_dir, zip_path, raw_env_file = _resolve_package_paths(args)
        out = package_app_archive(raw_app_dir, zip_path, raw_env_file)
        desc_path = artifact_descriptor_path(out)
        print(f"Packaged app to {out} (descriptor: {desc_path})")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Package Error: {exc}", file=sys.stderr)
        sys.exit(1)
