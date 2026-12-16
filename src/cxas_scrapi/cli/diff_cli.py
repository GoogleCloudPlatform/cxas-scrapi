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

"""CLI subcommand handler and formatters for ``cxas diff``.

Module top-level imports are restricted to the Python standard library so
``cxas --help`` and ``cxas diff --help`` incur zero heavy import overhead.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.console import Console

    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.diff import DriftReport, FileDiff, SymbolDiff

_DIFF_EPILOG = """\
Exit codes:
  0  No drift detected (or drift detected with --no-fail)
  1  Drift detected between local app and remote target
  2  Error (invalid arguments, missing manifest/env file, API error)
"""

_SYMBOL_STYLE: dict[str, tuple[str, str]] = {
    "added": ("+", "green"),
    "removed": ("-", "red"),
}


def register(
    subparsers: argparse._SubParsersAction,
    *,
    handler: Callable[[argparse.Namespace], None] | None = None,
) -> argparse.ArgumentParser:
    """Registers the ``cxas diff`` subcommand on the top-level CLI parser."""
    p = subparsers.add_parser(
        "diff",
        help="Compare a local app directory against a live CXAS app or version (read-only, $0).",
        description=(
            "Stateless, read-only ($0, zero-LLM) 2-way diff comparing a local "
            "CXAS app against a live app, version snapshot, or --remote-dir."
        ),
        epilog=_DIFF_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--app-dir",
        default=".",
        metavar="PATH",
        help="Local CXAS app directory or repo root (default: .).",
    )
    p.add_argument(
        "--to",
        metavar="TARGET",
        help="Remote app resource name or display name (fallback: CXAS_APP_ID).",
    )
    p.add_argument(
        "--project-id",
        metavar="PROJECT",
        help="GCP project ID for display-name --to (fallback: GCP_PROJECT_ID).",
    )
    p.add_argument(
        "--location",
        metavar="LOCATION",
        help="GCP location for display-name --to (fallback: CXAS_LOCATION).",
    )
    p.add_argument(
        "--version-id",
        metavar="VERSION",
        help="Compare against a specific remote version ID or display name.",
    )
    p.add_argument(
        "--env-file",
        metavar="PATH",
        help="Environment JSON injected as environment.json in the staged copy.",
    )
    p.add_argument(
        "--remote-dir",
        metavar="PATH",
        help="Offline baseline app directory (mutually exclusive with --to/--version-id).",
    )
    p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Include full unified diffs in text or JSON output.",
    )
    p.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format: text (default) or json.",
    )
    p.add_argument("--output", metavar="PATH", help="Write report to PATH.")
    p.add_argument(
        "--evals",
        choices=["auto", "include", "ignore"],
        default="auto",
        help="Evaluation files handling: auto, include, or ignore (default: auto).",
    )
    p.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="Exclude matching relative paths, basenames, or dir/ prefixes (repeatable).",
    )
    p.add_argument(
        "--no-fail",
        action="store_true",
        help="Exit 0 instead of 1 when drift is detected.",
    )
    p.set_defaults(func=handler or app_diff)
    return p


def _validate_args(args: argparse.Namespace) -> tuple[Path, Path | None]:
    """Validates CLI flags and returns ``(source_path, remote_dir)``."""
    from cxas_scrapi.core.diff import DiffError

    source_path = Path(getattr(args, "app_dir", ".") or ".").expanduser()
    raw_env_file = getattr(args, "env_file", None)
    if raw_env_file is not None and (
        not isinstance(raw_env_file, str) or not raw_env_file.strip()
    ):
        raise DiffError("--env-file cannot be empty.")

    raw_remote_dir = getattr(args, "remote_dir", None)
    if raw_remote_dir is None:
        return source_path, None

    if not isinstance(raw_remote_dir, str) or not raw_remote_dir.strip():
        raise DiffError("--remote-dir cannot be empty.")
    conflicts = [
        flag
        for attr, flag in (("to", "--to"), ("version_id", "--version-id"))
        if getattr(args, attr, None)
    ]
    if conflicts:
        raise DiffError(
            f"--remote-dir cannot be combined with {', '.join(conflicts)}."
        )
    return source_path, Path(raw_remote_dir).expanduser()


def _resolve_diff_target(
    args: argparse.Namespace,
) -> tuple[Apps, str, str | None]:
    """Resolves remote Apps client, app resource name, and optional display name."""
    from cxas_scrapi.core.apps import Apps
    from cxas_scrapi.core.common import Common
    from cxas_scrapi.core.diff import DiffError

    raw_to = getattr(args, "to", None)
    identifier = (
        raw_to.strip() if isinstance(raw_to, str) else ""
    ) or os.environ.get("CXAS_APP_ID", "").strip()
    if not identifier:
        raise DiffError(
            "Missing target app. Pass --to <app_resource_or_display_name>, "
            "set CXAS_APP_ID, or pass --remote-dir <path> for offline diff."
        )

    if "projects/" in identifier:
        parts = identifier.split("/")
        if (
            Common._get_app_name(identifier) != identifier
            or len(parts) != 6
            or not all(parts)
            or (parts[0], parts[2], parts[4])
            != ("projects", "locations", "apps")
        ):
            raise DiffError(
                f"Invalid app resource name '{identifier}'. Expected format: "
                "projects/<project>/locations/<location>/apps/<app_id>."
            )
        return Apps(project_id=parts[1], location=parts[3]), identifier, None

    project_id = (
        (getattr(args, "project_id", None) or "").strip()
        or os.environ.get("GCP_PROJECT_ID", "").strip()
        or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    )
    location = (
        getattr(args, "location", None) or ""
    ).strip() or os.environ.get("CXAS_LOCATION", "").strip()
    missing = [
        label
        for val, label in (
            (
                project_id,
                "--project-id (or GCP_PROJECT_ID / GOOGLE_CLOUD_PROJECT)",
            ),
            (location, "--location (or CXAS_LOCATION)"),
        )
        if not val
    ]
    if missing:
        raise DiffError(
            f"Cannot resolve display name '{identifier}' without {' and '.join(missing)}."
        )

    apps_client = Apps(project_id=project_id, location=location)
    app = apps_client.get_app_by_display_name(identifier)
    if app is None:
        raise DiffError(
            f"App '{identifier}' not found (or multiple apps share that "
            f"display name) in project '{project_id}' ({location}). "
            "Pass the full resource name to disambiguate."
        )
    return apps_client, app.name, app.display_name


def _format_remote_target(report: DriftReport) -> str:
    if report.remote_display_name and report.remote_app:
        base = f"{report.remote_display_name} ({report.remote_app})"
    else:
        base = report.remote_display_name or report.remote_app or "unknown"
    return (
        f"{base} @ version {report.remote_version}"
        if report.remote_version
        else base
    )


def _format_delta(item: FileDiff | SymbolDiff) -> str:
    if getattr(item, "binary", False):
        return "[binary]"
    if item.status in ("only_in_local", "added"):
        return f"+{item.lines_added} lines, +{item.chars_added} chars"
    if item.status in ("only_in_remote", "removed"):
        return f"-{item.lines_removed} lines, -{item.chars_removed} chars"
    return (
        f"+{item.lines_added}/-{item.lines_removed} lines, "
        f"+{item.chars_added}/-{item.chars_removed} chars"
    )


def _print_unified_diff_block(
    console: Console, file_diff: FileDiff, label: str
) -> None:
    from rich.text import Text

    console.print()
    console.print(
        Text.assemble(
            (f"=== {label}: ", "bold"),
            (file_diff.path, "bold cyan"),
            (f" ({_format_delta(file_diff)}) ===", "dim"),
        )
    )
    for line in file_diff.diff_lines:
        style = (
            "bold"
            if line.startswith(("+++", "---"))
            else "cyan"
            if line.startswith("@@")
            else "green"
            if line.startswith("+")
            else "red"
            if line.startswith("-")
            else ""
        )
        console.print(Text(line, style=style))


def _print_text_header(console: Console, report: DriftReport) -> None:
    """Print metadata header lines for ``DriftReport``."""
    from rich.text import Text

    fmt_info = (
        f"{report.export_format} (env-file applied)"
        if report.env_file_applied
        else report.export_format
    )
    rows = [
        ("Local source:   ", report.local_source, ""),
        ("App file:       ", report.app_manifest_rel, ""),
        ("Remote target:  ", _format_remote_target(report), ""),
        ("Format:         ", fmt_info, ""),
    ]
    if report.has_drift:
        rows.append(
            (
                "Diff direction: ",
                "--- remote (live)  /  +++ local (candidate)",
                "dim",
            )
        )
    for label, value, style in rows:
        console.print(Text.assemble((label, "bold"), (value, style)))
    console.print()


def _print_skipped_evals_note(console: Console, report: DriftReport) -> None:
    if not report.skipped_eval_files:
        return
    from rich.text import Text

    console.print()
    console.print(
        Text(
            f"Note: Skipped {len(report.skipped_eval_files)} "
            "evaluation file(s). Use --evals include to diff them.",
            style="dim",
        )
    )


def _print_one_sided_section(
    console: Console, title: str, items: list[FileDiff], marker: str, style: str
) -> None:
    if not items:
        return
    from rich.text import Text

    console.print()
    console.print(Text(f"{title} ({len(items)}):", style=f"bold {style}"))
    for fd in items:
        console.print(
            Text.assemble(
                (f"  {marker} ", style),
                (fd.path, style),
                (f" ({_format_delta(fd)})", "dim"),
            )
        )


def _print_modified_section(console: Console, modified: list[FileDiff]) -> None:
    if not modified:
        return
    from rich.text import Text

    console.print()
    console.print(
        Text(f"Modified files ({len(modified)}):", style="bold yellow")
    )
    for fd in modified:
        console.print(
            Text.assemble(
                ("  ~ ", "yellow"),
                (fd.path, "yellow"),
                (f" ({_format_delta(fd)})", "dim"),
            )
        )
        for sym in fd.symbols:
            prefix, sym_style = _SYMBOL_STYLE.get(sym.status, ("~", "cyan"))
            console.print(
                Text.assemble(
                    ("    ", ""),
                    (f"{prefix} {sym.name}", sym_style),
                    (f" ({_format_delta(sym)})", "dim"),
                )
            )


def _print_text_report(
    console: Console, report: DriftReport, *, verbose: bool = False
) -> None:
    """Renders ``DriftReport`` to a Rich Console using markup-safe Text objects."""
    from rich.text import Text

    _print_text_header(console, report)
    if not report.has_drift:
        console.print(
            Text(
                "NO DRIFT — local app matches remote target.",
                style="bold green",
            )
        )
        _print_skipped_evals_note(console, report)
        return

    console.print(
        Text.assemble(
            ("DRIFT DETECTED: ", "bold yellow"),
            (
                f"{len(report.modified)} modified, "
                f"{len(report.only_in_local)} only in local, "
                f"{len(report.only_in_remote)} only in remote",
                "bold",
            ),
        )
    )
    _print_one_sided_section(
        console, "Only in local", report.only_in_local, "+", "green"
    )
    _print_one_sided_section(
        console, "Only in remote", report.only_in_remote, "-", "red"
    )
    _print_modified_section(console, report.modified)
    _print_skipped_evals_note(console, report)

    if not verbose:
        console.print()
        console.print(
            Text(
                "Tip: Re-run with -v / --verbose for full unified diffs.",
                style="dim",
            )
        )
        return

    for fd in report.modified:
        if fd.diff_lines:
            _print_unified_diff_block(console, fd, "Modified")


def render_text(
    report: DriftReport, *, verbose: bool = False, no_color: bool = True
) -> str:
    """Renders ``DriftReport`` to a plain/ANSI text string."""
    from rich.console import Console

    buf = io.StringIO()
    console = Console(
        file=buf, no_color=no_color, highlight=False, soft_wrap=True
    )
    _print_text_report(console, report, verbose=verbose)
    return buf.getvalue()


def render_json(report: DriftReport, *, verbose: bool = False) -> str:
    """Renders ``DriftReport`` as formatted JSON."""
    return json.dumps(report.to_dict(verbose=verbose), indent=2) + "\n"


def _execute_diff(args: argparse.Namespace) -> DriftReport:
    """Validate CLI args, resolve target, and execute ``AppDiffer.diff_app``."""
    from cxas_scrapi.core.diff import AppDiffer

    source_path, remote_dir = _validate_args(args)
    apps_client: Apps | None = None
    app_name: str | None = None
    remote_display_name: str | None = None
    if remote_dir is None:
        apps_client, app_name, remote_display_name = _resolve_diff_target(args)

    differ = AppDiffer(
        evals_mode=getattr(args, "evals", "auto"),
        exclude_patterns=getattr(args, "exclude", None) or (),
    )
    raw_env_file = getattr(args, "env_file", None)
    return differ.diff_app(
        source_path=source_path,
        apps_client=apps_client,
        app_name=app_name,
        remote_display_name=remote_display_name,
        remote_dir=remote_dir,
        version_id=getattr(args, "version_id", None),
        env_file=(
            Path(raw_env_file).expanduser()
            if raw_env_file is not None
            else None
        ),
    )


def _emit_output(report: DriftReport, args: argparse.Namespace) -> None:
    """Write file outputs or render the primary report to ``stdout``."""
    fmt = getattr(args, "format", "text")
    verbose = getattr(args, "verbose", False)
    output_path = getattr(args, "output", None)

    if output_path:
        rendered = (
            render_json(report, verbose=verbose)
            if fmt == "json"
            else render_text(report, verbose=verbose, no_color=True)
        )
        dest = Path(output_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered, encoding="utf-8")
        print(f"Wrote diff report to {dest}", file=sys.stderr)
        return

    if fmt == "json":
        sys.stdout.write(render_json(report, verbose=verbose))
        return

    from rich.console import Console

    console = Console(
        no_color=not sys.stdout.isatty(), highlight=False, soft_wrap=True
    )
    _print_text_report(console, report, verbose=verbose)


def run_diff(args: argparse.Namespace) -> int:
    """Executes ``cxas diff`` and returns the exit code (0, 1, or 2)."""
    try:
        report = _execute_diff(args)
        _emit_output(report, args)
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 1 if report.has_drift and not getattr(args, "no_fail", False) else 0


def app_diff(args: argparse.Namespace) -> None:
    """Handles the ``cxas diff`` CLI subcommand."""
    exit_code = run_diff(args)
    if exit_code != 0:
        sys.exit(exit_code)
