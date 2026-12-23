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

"""CLI subcommands for `cxas env` (list, show, validate)."""

from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse

from cxas_scrapi.utils.envs import (
    ENV_NAME_VAR,
    EnvError,
    _env_name_from_path,
    list_envs,
    load_env,
    render_app_config_diff,
    render_gecx_config_diff,
    validate_env,
)


def _is_active_env(name: str, *, is_local: bool, active_env: str) -> bool:
    """Return True if summary entry matches ``$CXAS_ENV``."""
    if not active_env:
        return False
    if name == active_env:
        return True
    return is_local and name == f"{active_env}.local"


def env_list(args: argparse.Namespace) -> None:
    """Handle `cxas env list`."""
    try:
        summaries = list_envs()
    except EnvError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    active_env = os.environ.get(ENV_NAME_VAR, "").strip()

    if getattr(args, "json", False):
        payload = [
            {
                "name": s.name,
                "path": str(s.path),
                "protected": s.protected,
                "locked": s.locked,
                "is_local": s.is_local,
                "env": s.env_label,
                "extends": s.extends,
                "env_file": str(s.env_file) if s.env_file else None,
                "env_file_source": s.env_file_source,
                "error": s.error,
                "active": _is_active_env(
                    s.name, is_local=s.is_local, active_env=active_env
                ),
            }
            for s in summaries
        ]
        print(json.dumps(payload, indent=2))
        return

    if not summaries:
        print("No envs found in envs/.")
        return

    for s in summaries:
        is_active = _is_active_env(
            s.name, is_local=s.is_local, active_env=active_env
        )
        marker = "*" if is_active else " "
        if s.error:
            local_tag = " [local]" if s.is_local else ""
            print(f"{marker} {s.name:<20}{local_tag} [INVALID] {s.error}")
            continue
        tags: list[str] = []
        if s.is_local:
            tags.append("[local]")
        if s.protected:
            tags.append("[protected]")
        if s.locked:
            tags.append("[locked]")
        if s.env_file is not None:
            if s.env_file_source == "auto":
                tags.append(f"[env_file: {s.env_file.name} (auto)]")
            elif s.env_file.is_file():
                tags.append(f"[env_file: {s.env_file.name}]")
            else:
                tags.append(f"[env_file: {s.env_file.name} (missing)]")
        tag_str = f" {' '.join(tags)}" if tags else ""
        ext = f" (extends: {s.extends})" if s.extends else ""
        print(f"{marker} {s.name:<20} {s.env_label}{tag_str}{ext}")


def env_show(args: argparse.Namespace) -> None:
    """Handle `cxas env show [name]`."""
    name = getattr(args, "name", None)
    try:
        env = load_env(name)
    except EnvError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if env is None:
        print(
            f"Error: No env specified and {ENV_NAME_VAR} is not set.",
            file=sys.stderr,
        )
        sys.exit(1)

    if getattr(args, "json", False):
        print(json.dumps(env.to_dict(), indent=2))
        return

    print(env.format_banner())
    source_meta = (
        f"{env.source_kind}, local" if env.is_local else env.source_kind
    )
    print(f"Source    : {env.source_path} ({source_meta})")
    if len(env.chain) > 1:
        chain_str = " -> ".join(_env_name_from_path(p) for p in env.chain)
        print(f"Chain     : {chain_str}")
    print(f"Protected : {'true' if env.protected else 'false'}")
    print(f"Locked    : {'true' if env.locked else 'false'}")
    if env.description:
        print(f"Desc      : {env.description}")
    if env.app_dir:
        print(f"App Dir   : {env.app_dir}")
    if env.env_file:
        src = f" ({env.env_file_source})" if env.env_file_source else ""
        print(f"Env File  : {env.env_file}{src}")

    if env.overrides:
        print("Overrides :")
        for fname in sorted(env.overrides):
            keys = ", ".join(sorted(env.overrides[fname].keys()))
            print(f"  - {fname}: {keys or '(empty)'}")

    for warning in env.warnings:
        print(f"Warning   : {warning}", file=sys.stderr)

    if getattr(args, "diff", False):
        app_dir = env.app_dir or env.project_root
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
        if not app_diff and not gecx_diff:
            print("\n(No config diffs to display.)")


def env_validate(args: argparse.Namespace) -> None:
    """Handle `cxas env validate [name] [--all]`."""
    validate_all = getattr(args, "all", False)
    name = getattr(args, "name", None)
    as_json = getattr(args, "json", False)

    envs: list[str] = []
    try:
        if validate_all:
            envs = [str(s.path) for s in list_envs()]
            if not envs:
                if as_json:
                    print(json.dumps({"valid": True, "envs": []}, indent=2))
                else:
                    print("No envs found to validate.")
                return
        elif name:
            envs = [name]
        else:
            env_ref = os.environ.get(ENV_NAME_VAR, "").strip()
            if env_ref:
                envs = [env_ref]
            else:
                envs = [str(s.path) for s in list_envs()]
                if not envs:
                    print(
                        "Error: No env specified and no envs found in envs/.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
    except EnvError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    results = []
    has_errors = False
    for env_ref in envs:
        resolved, errors, warnings_list = validate_env(env_ref)
        valid = not errors
        if not valid:
            has_errors = True
        results.append(
            {
                "env": resolved.name if resolved else env_ref,
                "path": str(resolved.source_path) if resolved else env_ref,
                "valid": valid,
                "errors": errors,
                "warnings": warnings_list,
            }
        )

    if as_json:
        print(json.dumps({"valid": not has_errors, "envs": results}, indent=2))
    else:
        for res in results:
            status = "OK" if res["valid"] else "FAILED"
            print(f"[{status}] {res['env']} ({res['path']})")
            for w in res["warnings"]:
                print(f"  WARN : {w}", file=sys.stderr)
            for err in res["errors"]:
                print(f"  ERROR: {err}", file=sys.stderr)

    if has_errors:
        sys.exit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register `cxas env` subcommands on the root CLI parser."""
    parser_env = subparsers.add_parser(
        "env",
        help="Manage runtime environments (envs/<name>/config.yaml).",
    )
    env_subparsers = parser_env.add_subparsers(
        title="Env Commands",
        dest="env_command",
        required=True,
    )

    p_list = env_subparsers.add_parser(
        "list", help="List available envs for the active project/repo."
    )
    p_list.add_argument(
        "--json", action="store_true", help="Output envs as JSON."
    )
    p_list.set_defaults(func=env_list)

    p_show = env_subparsers.add_parser(
        "show",
        help="Show resolved CES env, paths, and overrides for an env.",
    )
    p_show.add_argument(
        "name",
        nargs="?",
        default=None,
        help=f"Env name or file path (defaults to ${ENV_NAME_VAR}).",
    )
    p_show.add_argument(
        "--json", action="store_true", help="Output resolved env as JSON."
    )
    p_show.add_argument(
        "--diff",
        action="store_true",
        help="Show unified diffs against local app config and gecx-config.json.",
    )
    p_show.set_defaults(func=env_show)

    p_val = env_subparsers.add_parser(
        "validate",
        help="Validate env syntax, inheritance, whitelist, and overrides.",
    )
    p_val.add_argument(
        "name",
        nargs="?",
        default=None,
        help=f"Env name or file path (defaults to ${ENV_NAME_VAR} or all).",
    )
    p_val.add_argument(
        "--all",
        action="store_true",
        help="Validate all discovered envs in envs/.",
    )
    p_val.add_argument(
        "--json", action="store_true", help="Output validation result as JSON."
    )
    p_val.set_defaults(func=env_validate)
