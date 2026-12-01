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

"""CLI subcommands for Profile-Based Build (`build`, `package`, `lock`)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.builder import (
    BuildError,
    BuildReport,
    build_all,
    build_app,
)
from cxas_scrapi.build.bundle_io import BuildGateError
from cxas_scrapi.build.lockfile import write_lockfile
from cxas_scrapi.build.manifests import ManifestError, load_manifests
from cxas_scrapi.core.contracts import ARTIFACT_DESCRIPTOR_SUFFIX
from cxas_scrapi.core.hooks import PackageHookError
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.lint_rules.polymorphic import read_deployment_metadata

if TYPE_CHECKING:
    import argparse


def _print_build_report(report: BuildReport) -> None:
    print(f"Built {report.profile_id} {report.channel} to {report.out_dir}")
    if report.lockfile_path is not None:
        print(f"  Lockfile: {report.lockfile_path}")
    for warning in report.warnings:
        print(f"  Warning: {warning}")


def _run_all_builds(args: argparse.Namespace) -> None:
    reports = build_all(
        core_dir=args.core_dir,
        manifests_dir=args.manifests_dir,
        out_root=args.out,
        environment=args.env,
        package_zip=args.zip,
        native_python_env=getattr(args, "native_python_env", False),
        write_locks=getattr(args, "write_locks", False),
    )
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in reports]))
        return
    for report in reports:
        _print_build_report(report)


def _run_single_build(args: argparse.Namespace) -> None:
    if not args.profile or not args.channel:
        print(
            "Error: --profile and --channel are required unless "
            "--all is specified.",
            file=sys.stderr,
        )
        sys.exit(1)

    report = build_app(
        core_dir=args.core_dir,
        manifests_dir=args.manifests_dir,
        profile_id=args.profile,
        channel=args.channel,
        environment=args.env,
        out_dir=args.out,
        package_zip=args.zip,
        native_python_env=getattr(args, "native_python_env", False),
        write_locks=getattr(args, "write_locks", False),
    )
    if args.json:
        print(report.model_dump_json())
    else:
        _print_build_report(report)


def app_build(args: argparse.Namespace) -> None:
    """Build one target or the full profile/channel matrix and emit reports."""
    try:
        if args.all:
            _run_all_builds(args)
        else:
            _run_single_build(args)
    except (
        BuildError,
        BuildGateError,
        ManifestError,
        PackageHookError,
    ) as exc:
        print(f"Build Error: {exc}", file=sys.stderr)
        sys.exit(1)


def app_lock(args: argparse.Namespace) -> None:
    """Write a normalized SHA-256 ``<app>.lock.json`` for an app directory."""
    try:
        out_lock = write_lockfile(args.app_dir, lockfile_path=args.lockfile)
    except (BuildGateError, PackageHookError) as exc:
        print(f"Lock Error: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"LOCKED {Path(args.app_dir).resolve().name} -> {out_lock}")


def app_package(args: argparse.Namespace) -> None:
    """Package a CES app directory into a deterministic ZIP archive."""
    raw_app_dir = Path(args.app_dir)
    raw_env_file = Path(args.env_file) if args.env_file else None
    # Collapse ``..`` lexically so default ZIP naming uses the caller's path.
    abs_app_dir = Path(os.path.abspath(raw_app_dir))
    zip_path = (
        Path(args.zip)
        if args.zip
        else abs_app_dir.parent.resolve() / f"{abs_app_dir.name}.zip"
    )

    try:
        out = package_app_archive(
            raw_app_dir, zip_path, raw_env_file, wrapper_dir="agent"
        )
        desc_path = out.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
        print(f"Packaged app to {out} (descriptor: {desc_path})")
    except (OSError, ValueError) as exc:
        print(f"Package Error: {exc}", file=sys.stderr)
        sys.exit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register `build`, `package` and `lock` subcommands on the root parser."""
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
    parser_build.add_argument("--env", required=True, help="Environment name.")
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
    parser_build.add_argument(
        "--native-python-env",
        action="store_true",
        help="Synthesize pythonEnvFiles.yaml without mutating python_code.py.",
    )
    parser_build.add_argument(
        "--write-locks",
        action="store_true",
        help="Write a sibling <out>.lock.json lockfile for each built app.",
    )
    parser_build.set_defaults(func=app_build)

    parser_lock = subparsers.add_parser(
        "lock",
        help=(
            "Write a canonical per-resource SHA-256 lockfile "
            "(<app>.lock.json) for a CES app directory."
        ),
    )
    parser_lock.add_argument(
        "--app-dir", required=True, help="Built or exported CES app directory."
    )
    parser_lock.add_argument(
        "--lockfile",
        help="Lockfile path (default: sibling <app-dir>.lock.json).",
    )
    parser_lock.set_defaults(func=app_lock)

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


def _check_channel_context_error(
    loaded: Any,
    profile_id: str | None,
    channel: str | None,
    app_root: Path,
) -> str | None:
    if channel is None:
        return None
    if not channel.strip():
        return "Channel must be a non-empty string."
    eff_profile = profile_id
    if not eff_profile:
        eff_profile, _ = read_deployment_metadata(app_root)
    policy = loaded.policies.get(eff_profile) if eff_profile else None
    if policy is not None and channel not in policy.channels:
        return (
            f"Unknown channel '{channel}' for profile '{eff_profile}'. "
            f"Known channels: {sorted(policy.channels)}"
        )
    return None


def _check_manifests_context_error(
    manifests_dir: Path,
    profile_id: str | None,
    channel: str | None,
    app_root: Path,
) -> str | None:
    if not manifests_dir.is_dir():
        return f"Manifests directory not found: {manifests_dir}"
    try:
        loaded = load_manifests(manifests_dir)
    except ManifestError as exc:
        return f"Failed to load manifests from '{manifests_dir}': {exc}"
    if profile_id is not None:
        if not profile_id.strip():
            return "Profile ID must be a non-empty string."
        if profile_id not in loaded.profiles:
            return (
                f"Unknown profile '{profile_id}'. Known profiles: "
                f"{sorted(loaded.profiles)}"
            )
    return _check_channel_context_error(loaded, profile_id, channel, app_root)


def validate_lint_profile_context(
    context: Any, app_root: Path, *, json_output: bool
) -> None:
    """Validate ``--manifests-dir``/``--profile``/``--channel`` for ``cxas lint``."""
    if context.manifests_dir is None:
        return
    manifests_err = _check_manifests_context_error(
        context.manifests_dir, context.profile_id, context.channel, app_root
    )
    if not manifests_err:
        return
    if json_output:
        print(
            json.dumps(
                [
                    {
                        "file": str(context.manifests_dir),
                        "severity": "error",
                        "rule_id": "SETUP",
                        "message": manifests_err,
                    }
                ]
            )
        )
    else:
        print(f"ERROR: {manifests_err}", file=sys.stderr)
    sys.exit(1)
