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

"""CLI subcommands for Profile-Based Build (`build`, `package`, `lock`, `drift`)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from cxas_scrapi.build.builder import (
    BuildError,
    BuildReport,
    build_all,
    build_app,
)
from cxas_scrapi.build.bundle_io import (
    BuildGateError,
    DriftReport,
    ResourceDrift,
)
from cxas_scrapi.build.drift import check_drift, write_lockfile
from cxas_scrapi.build.manifests import ManifestError
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.core.python_bundler import PythonBundlerError
from cxas_scrapi.utils.feature_flags import (
    ENV_EXPERIMENTAL_PROFILES,
    is_profiles_enabled,
)

if TYPE_CHECKING:
    import argparse


def require_profiles_enabled(command: str) -> None:
    """Exit with an opt-in hint when experimental profile commands are off."""
    if not is_profiles_enabled():
        print(
            f"Error: 'cxas {command}' is an experimental feature. "
            f"Set {ENV_EXPERIMENTAL_PROFILES}=1 to enable it.",
            file=sys.stderr,
        )
        sys.exit(1)


def _print_build_report(report: BuildReport) -> None:
    print(f"Built {report.profile_id} {report.channel} to {report.out_dir}")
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
        write_lock=getattr(args, "write_locks", False),
    )
    if args.json:
        print(report.model_dump_json())
    else:
        _print_build_report(report)


def app_build(args: argparse.Namespace) -> None:
    """Build one target or the full profile/channel matrix and emit reports."""
    require_profiles_enabled("build")
    try:
        if args.all:
            _run_all_builds(args)
        else:
            _run_single_build(args)
    except (
        BuildError,
        BuildGateError,
        ManifestError,
        PythonBundlerError,
    ) as exc:
        print(f"Build Error: {exc}", file=sys.stderr)
        sys.exit(1)


_DRIFT_OPTIONAL_PATH_FLAGS: tuple[tuple[str, str], ...] = (
    ("lockfile", "--lockfile"),
    ("conflicts_dir", "--conflicts-dir"),
    ("git_mirror", "--git-mirror"),
)


def app_lock(args: argparse.Namespace) -> None:
    """Writes a normalized SHA-256 `<app>.lock.json` for a built bundle."""
    require_profiles_enabled("lock")
    try:
        bundle_arg = _require_non_blank(
            getattr(args, "bundle", None), "--bundle"
        )
        lockfile_arg = _require_non_blank(
            getattr(args, "lockfile", None), "--lockfile"
        )
        assert bundle_arg is not None
        out_lock = write_lockfile(Path(bundle_arg), lockfile_path=lockfile_arg)
    except (BuildGateError, PythonBundlerError) as exc:
        print(f"Lock Error: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"LOCKED {Path(bundle_arg).resolve().name} -> {out_lock}")


def _require_non_blank(value: str | None, flag: str) -> str | None:
    if value is not None and not value.strip():
        raise BuildGateError(f"{flag} must not be empty.")
    return value


def _validate_drift_source_args(
    args: argparse.Namespace,
) -> tuple[str | None, str | None, str | None]:
    # scbc boundary: CLI flag cross-validation boundary
    live_dir = _require_non_blank(getattr(args, "live", None), "--live")
    to_app = _require_non_blank(getattr(args, "to", None), "--to")
    version_id = _require_non_blank(
        getattr(args, "version_id", None), "--version-id"
    )
    for attr, flag in _DRIFT_OPTIONAL_PATH_FLAGS:
        _require_non_blank(getattr(args, attr, None), flag)
    if (live_dir is None) == (to_app is None):
        msg = (
            "Must specify either --live <dir> or --to <app>."
            if live_dir is None
            else (
                "Cannot specify both --live and --to; pass either a local "
                "directory (--live) or a remote CES app (--to)."
            )
        )
        raise BuildGateError(msg)
    if version_id is not None and to_app is None:
        raise BuildGateError("--version-id requires --to.")
    return live_dir, to_app, version_id


def _run_drift_check(args: argparse.Namespace) -> DriftReport:
    live_dir, to_app, version_id = _validate_drift_source_args(args)
    common_kwargs = {
        "lockfile_path": getattr(args, "lockfile", None),
        "conflicts_dir": getattr(args, "conflicts_dir", None),
        "accept_live": tuple(getattr(args, "accept_live", None) or ()),
        "force_ours": tuple(getattr(args, "force_ours", None) or ()),
        "git_mirror": getattr(args, "git_mirror", None),
    }
    if live_dir is not None:
        return check_drift(args.app, args.dist, live_dir, **common_kwargs)

    from cxas_scrapi.cli.app import (  # noqa: PLC0415
        _export_live_app_to_dir,
        resolve_live_app_target,
    )

    assert to_app is not None
    apps_client, target_app_name = resolve_live_app_target(
        to_app,
        project_id=getattr(args, "project_id", None),
        location=getattr(args, "location", None),
    )
    with tempfile.TemporaryDirectory() as tmp_live_root:
        exported_dir = _export_live_app_to_dir(
            apps_client,
            target_app_name,
            Path(tmp_live_root),
            version_id=version_id,
        )
        return check_drift(args.app, args.dist, exported_dir, **common_kwargs)


def _format_drift_resource_line(res: ResourceDrift) -> str:
    parts = [f"{res.status:<8} {res.resource_id}"]
    if res.resolved_by:
        parts.append(f"(resolved_by={res.resolved_by})")
    if res.conflict_path:
        parts.append(f"[conflict={res.conflict_path}]")
    return " ".join(parts)


def _emit_drift_report(report: DriftReport, *, json_output: bool) -> None:
    if json_output:
        payload = {**report.to_dict(), "passed": not report.has_unresolved}
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    for res in report.resources:
        print(_format_drift_resource_line(res))
    if report.git_mirror_commit:
        print(f"GIT_MIRROR {report.git_mirror_commit}")


def app_drift(args: argparse.Namespace) -> None:
    """Runs the 3-way (`base` vs. `ours` vs. `live`) CES-to-Git drift check."""
    require_profiles_enabled("drift")
    json_output = bool(getattr(args, "json", False))
    try:
        report = _run_drift_check(args)
    except (BuildGateError, PythonBundlerError) as exc:
        if json_output:
            print(json.dumps({"error": str(exc), "passed": False}, indent=2))
        else:
            print(f"Drift Error: {exc}", file=sys.stderr)
        sys.exit(1)

    _emit_drift_report(report, json_output=json_output)
    if report.has_unresolved:
        sys.exit(1)


def app_package(args: argparse.Namespace) -> None:
    """Package a CES app directory into a deterministic ZIP archive."""
    require_profiles_enabled("package")
    raw_app_dir = Path(args.app_dir)
    raw_env_file = Path(args.env_file) if args.env_file else None
    # Collapse ``..`` lexically without following a symlinked ``--app-dir``
    # (``package_app_archive`` must still see and reject the symlink).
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
        print(f"Packaged app to {out}")
    except (OSError, ValueError) as exc:
        print(f"Package Error: {exc}", file=sys.stderr)
        sys.exit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register `build`, `lock`, `drift`, and `package` subcommands."""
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
        help="Write <app>.lock.json lockfiles next to built bundles.",
    )
    parser_build.set_defaults(func=app_build)

    parser_lock = subparsers.add_parser(
        "lock", help="Write a normalized SHA-256 <app>.lock.json lockfile."
    )
    parser_lock.add_argument(
        "--bundle", required=True, help="Built app bundle directory."
    )
    parser_lock.add_argument(
        "--lockfile", default=None, help="Explicit output lockfile path."
    )
    parser_lock.set_defaults(func=app_lock)

    parser_drift = subparsers.add_parser(
        "drift",
        help="Run 3-way CES-to-Git drift, conflict, and orphan detection.",
    )
    parser_drift.add_argument(
        "--app", required=True, help="Logical app identifier."
    )
    parser_drift.add_argument(
        "--dist", required=True, help="Built bundle (or dist root)."
    )
    parser_drift.add_argument(
        "--live",
        default=None,
        help="Offline exported live CES app directory.",
    )
    parser_drift.add_argument(
        "--to",
        default=None,
        help=(
            "Existing remote CES app display name or full resource name to "
            "export as the live baseline."
        ),
    )
    parser_drift.add_argument(
        "--version-id",
        default=None,
        help=(
            "Specific CES app version UUID, display name, or full resource "
            "name to export (requires --to)."
        ),
    )
    parser_drift.add_argument(
        "--project-id",
        default=None,
        help="The GCP Project ID (required with --to when using a display name).",
    )
    parser_drift.add_argument(
        "--location",
        default=None,
        help=(
            "The GCP Location (e.g., global, us; required with --to when "
            "using a display name)."
        ),
    )
    parser_drift.add_argument(
        "--lockfile", default=None, help="Baseline <app>.lock.json lockfile."
    )
    parser_drift.add_argument(
        "--conflicts-dir", default=None, help="Directory for .diff markers."
    )
    parser_drift.add_argument(
        "--accept-live",
        action="extend",
        nargs="+",
        default=[],
        help="Resource IDs to accept from the live export into the lockfile.",
    )
    parser_drift.add_argument(
        "--force-ours",
        action="extend",
        nargs="+",
        default=[],
        help="Resource IDs to force from the built bundle.",
    )
    parser_drift.add_argument(
        "--git-mirror",
        default=None,
        help="Optional local git repo for live/<app> snapshots.",
    )
    parser_drift.add_argument(
        "--json", action="store_true", help="Emit JSON drift report."
    )
    parser_drift.set_defaults(func=app_drift)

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
