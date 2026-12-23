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
    print_env_warnings,
    resolve_runtime_config,
)

if TYPE_CHECKING:
    import argparse


def _print_build_report(report: BuildReport) -> None:
    print(f"Built {report.profile_id} {report.channel} to {report.out_dir}")
    for warning in report.warnings:
        print(f"  Warning: {warning}")


def _run_all_builds(args: argparse.Namespace, env_ref: str) -> None:
    reports = build_all(
        core_dir=args.core_dir,
        manifests_dir=args.manifests_dir,
        out_root=args.out,
        environment=env_ref,
        package_zip=args.zip,
    )
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in reports]))
        return
    for report in reports:
        _print_build_report(report)


def _run_single_build(args: argparse.Namespace, env_ref: str) -> None:
    report = build_app(
        core_dir=args.core_dir,
        manifests_dir=args.manifests_dir,
        profile_id=args.profile,
        channel=args.channel,
        environment=env_ref,
        out_dir=args.out,
        package_zip=args.zip,
    )
    if args.json:
        print(report.model_dump_json())
    else:
        _print_build_report(report)


def _require_non_empty_build_args(args: argparse.Namespace) -> None:
    """Exit with an error when a required build path flag is blank."""
    for flag, value in (
        ("--core-dir", args.core_dir),
        ("--manifests-dir", args.manifests_dir),
        ("--out", args.out),
    ):
        if not value or not value.strip():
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


def _build_env_start_dir(manifests_dir: str) -> Path:
    """Return the workspace start dir next to ``manifests_dir``."""
    raw = Path(manifests_dir)
    return (
        Path(os.path.abspath(raw)).parent
        if raw.is_symlink()
        else raw.resolve().parent
    )


def _validate_build_target_flags(args: argparse.Namespace) -> None:
    """Validate mutual exclusion between ``--all`` and ``--profile``/``--channel``."""
    if args.all and (args.profile is not None or args.channel is not None):
        print(
            "Error: --all cannot be combined with --profile or --channel.",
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
    try:
        runtime = resolve_runtime_config(
            env_ref, start_dir=_build_env_start_dir(args.manifests_dir)
        )
        print_env_warnings(runtime.warnings)
        if not args.json and runtime.env is not None:
            print(runtime.env.format_banner())
        if args.all:
            _run_all_builds(args, env_ref)
        else:
            _run_single_build(args, env_ref)
    except (BuildError, EnvError, ManifestError, OSError, shutil.Error) as exc:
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
    except (OSError, ValueError) as exc:
        print(f"Package Error: {exc}", file=sys.stderr)
        sys.exit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register `build` and `package` subcommands on the root CLI parser."""
    parser_build = subparsers.add_parser(
        "build",
        help="Build profile/channel CES apps from a core app and manifests.",
    )
    parser_build.add_argument(
        "--core-dir", required=True, help="Core app directory."
    )
    parser_build.add_argument(
        "--manifests-dir", required=True, help="Manifests directory."
    )
    parser_build.add_argument("--profile", help="Build profile ID.")
    parser_build.add_argument("--channel", help="Channel name.")
    parser_build.add_argument(
        "--env",
        default=None,
        help=(
            "Environment name (envs/<name>/config.yaml or "
            "envs/.local/<name>.yaml) or file path. Falls back to CXAS_ENV "
            "env var."
        ),
    )
    parser_build.add_argument(
        "--out", required=True, help="Output directory or root."
    )
    parser_build.add_argument(
        "--all", action="store_true", help="Build all profile/channel pairs."
    )
    parser_build.add_argument(
        "--zip", action="store_true", help="Package each built app to a ZIP."
    )
    parser_build.add_argument(
        "--json", action="store_true", help="Emit JSON build report(s)."
    )
    parser_build.set_defaults(func=app_build)

    parser_package = subparsers.add_parser(
        "package", help="Package an app directory into a deterministic ZIP."
    )
    parser_package.add_argument(
        "--app-dir", required=True, help="App directory."
    )
    parser_package.add_argument("--zip", help="Output ZIP file path.")
    parser_package.add_argument(
        "--env-file", help="Custom environment.json file."
    )
    parser_package.set_defaults(func=app_package)
