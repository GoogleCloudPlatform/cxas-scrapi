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

"""Shared config loader for GECX eval scripts.

All scripts use gecx-config.json as the single source of truth for project
configuration. This module provides a common loader so each script doesn't
duplicate the same config-reading logic.

Projects live in named folders (e.g., project_a/, project_b/) with their own
gecx-config.json. The active project is resolved via:
1. GECX_PROJECT env var
2. CWD contains gecx-config.json (backward compat)
3. .active-project pointer file at workspace root
4. Single-project auto-detect

Usage:
    from config import load_app_name, load_config, get_project_path

    app_name = load_app_name()                    # "projects/P/locations/L/apps/A"
    config = load_config()                         # full config dict
    evals_dir = get_project_path("evals", "goldens")  # /workspace/<project>/evals/goldens
"""
import argparse
import inspect
import json
import os
import sys
import typing
from collections.abc import Callable


_project_dir = None


def _find_workspace_root() -> typing.Any:
    """Find the workspace root by looking for .agents/, .claude/, or .gemini/ in ancestors."""
    path = os.getcwd()
    for _ in range(10):
        if (os.path.isdir(os.path.join(path, ".agents"))
                or os.path.isdir(os.path.join(path, ".claude"))
                or os.path.isdir(os.path.join(path, ".gemini"))):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return os.getcwd()


def resolve_project_dir() -> typing.Any:
    """Find the active project directory.

    Search order:
    1. GECX_PROJECT env var → {workspace}/{GECX_PROJECT}
    2. .active-project pointer → {workspace}/{name}
    3. CWD has gecx-config.json → CWD (fallback)
    4. Single subdirectory with gecx-config.json → auto-detect
    """
    global _project_dir
    if _project_dir:
        return _project_dir

    workspace = _find_workspace_root()

    # 1. Env var
    env_project = os.environ.get("GECX_PROJECT")
    if env_project:
        candidate = os.path.join(workspace, env_project)
        if os.path.exists(os.path.join(candidate, "gecx-config.json")):
            _project_dir = candidate
            return _project_dir
        print(f"Error: GECX_PROJECT={env_project} but {candidate}/gecx-config.json not found.")
        sys.exit(1)

    # 2. .active-project pointer (takes priority over CWD)
    pointer = os.path.join(workspace, ".active-project")
    if os.path.exists(pointer):
        with open(pointer) as f:
            name = f.read().strip()
        if name:
            candidate = os.path.join(workspace, name)
            if os.path.exists(os.path.join(candidate, "gecx-config.json")):
                _project_dir = candidate
                return _project_dir
            print(f"Error: Active project '{name}' but {candidate}/gecx-config.json not found.")
            sys.exit(1)

    # 3. CWD has gecx-config.json (fallback for single-project setups)
    if os.path.exists(os.path.join(os.getcwd(), "gecx-config.json")):
        _project_dir = os.getcwd()
        return _project_dir

    # 4. Auto-detect single project
    projects = []
    for entry in os.listdir(workspace):
        full = os.path.join(workspace, entry)
        if os.path.isdir(full) and not entry.startswith(".") and os.path.exists(os.path.join(full, "gecx-config.json")):
            projects.append(full)

    if len(projects) == 1:
        _project_dir = projects[0]
        return _project_dir
    elif len(projects) > 1:
        names = [os.path.basename(p) for p in projects]
        print(f"Error: Multiple projects found ({', '.join(names)}). Set the active project:")
        print(f"  echo '{names[0]}' > .active-project")
        sys.exit(1)

    print("Error: No project found. Create a project folder with gecx-config.json:")
    print("  mkdir myproject && python .agents/skills/cxas-agent-foundry/scripts/configure.py")
    sys.exit(1)


def get_project_path(*parts: typing.Any) -> typing.Any:
    """Join parts relative to the active project directory.

    Usage: get_project_path("evals", "goldens") → /workspace/<project>/evals/goldens
    """
    return os.path.join(resolve_project_dir(), *parts)


def add_env_arg(
    parser: argparse.ArgumentParser,
    *,
    suppress_default: bool = False,
) -> None:
    """Register ``--env`` on a foundry script's argument parser.

    Pass ``suppress_default=True`` on subparsers so a subparser does not
    overwrite an ``--env`` value supplied on the parent parser.
    """
    parser.add_argument(
        "--env",
        default=argparse.SUPPRESS if suppress_default else None,
        help=(
            "Runtime environment name (envs/<name>/config.yaml or "
            "envs/.local/<name>.yaml) or file path (defaults to $CXAS_ENV)."
        ),
    )


def add_allow_protected_arg(
    parser: argparse.ArgumentParser,
    *,
    suppress_default: bool = False,
) -> None:
    """Register ``--allow-protected`` on a mutating foundry script parser."""
    parser.add_argument(
        "--allow-protected",
        action="store_true",
        default=argparse.SUPPRESS if suppress_default else False,
        help=(
            "Allow mutating an env marked protected: true "
            "(or set CXAS_ALLOW_PROTECTED=1)."
        ),
    )


def clean_env_arg(args: typing.Any) -> typing.Optional[str]:
    """Extract a validated ``--env`` string from parsed ``argparse`` args."""
    val = getattr(args, "env", None)
    if isinstance(val, str):
        stripped = val.strip()
        return stripped or None
    return None


def guard_foundry_mutation(
    env: typing.Optional[str] = None,
    *,
    command: str,
    allow_protected: bool = False,
    project_dir: typing.Optional[str] = None,
    config: typing.Optional[typing.Mapping[str, typing.Any]] = None,
) -> None:
    """Enforce ``protected: true`` guard before mutating CES from foundry scripts."""
    env_ref = env
    if not env_ref and config is not None:
        raw_ref = config.get("_env_ref")
        if isinstance(raw_ref, str) and raw_ref.strip():
            env_ref = raw_ref.strip()
    if not env_ref:
        env_ref = os.environ.get("CXAS_ENV", "").strip() or None
    if not env_ref:
        return

    try:
        from cxas_scrapi.utils.envs import (
            EnvError,
            guard_protected_mutation,
            load_env,
        )
    except ImportError as e:
        print(
            f"Error: env '{env_ref}' requested, but "
            f"cxas_scrapi.utils.envs could not be imported ({e}).",
            file=sys.stderr,
        )
        sys.exit(1)

    start_dir = project_dir
    if not start_dir and config is not None:
        raw_dir = config.get("_project_dir")
        if isinstance(raw_dir, str) and raw_dir.strip():
            start_dir = raw_dir.strip()
    if not start_dir:
        try:
            start_dir = resolve_project_dir()
        except SystemExit:
            start_dir = os.getcwd()

    try:
        resolved = load_env(env_ref, start_dir=start_dir)
        guard_protected_mutation(
            resolved,
            command=command,
            allow_protected=allow_protected,
        )
    except EnvError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def _is_full_app_resource_name(app_id: str) -> bool:
    """Return True if ``app_id`` is already a full CES app resource name."""
    parts = app_id.strip("/").split("/")
    return (
        len(parts) == 6
        and parts[0] == "projects"
        and parts[2] == "locations"
        and parts[4] == "apps"
        and bool(parts[1])
        and bool(parts[3])
        and bool(parts[5])
    )


def format_app_name(config: typing.Mapping[str, typing.Any]) -> str:
    """Format the full app resource name from a loaded config dict.

    Returns ``deployed_app_id`` directly when it is already a full resource
    name (``projects/{project}/locations/{location}/apps/{app_id}``) to avoid
    double-prefixing.
    """
    app_id = str(config["deployed_app_id"]).strip()
    if _is_full_app_resource_name(app_id):
        return app_id.strip("/")
    return (
        f"projects/{config['gcp_project_id']}"
        f"/locations/{config.get('location', 'us')}"
        f"/apps/{app_id}"
    )


def load_config(env: typing.Optional[str] = None) -> typing.Any:
    """Load gecx-config.json from the active project and return the full config dict.

    Respects ``--env`` and ``CXAS_ENV`` via
    ``cxas_scrapi.utils.envs.resolve_runtime_config``. Fails closed (exits
    non-zero) when an env is explicitly requested and
    ``cxas_scrapi.utils.envs`` cannot be imported.

    Required keys: gcp_project_id, deployed_app_id
    Optional keys: location (default: "us"), gemini_location, modality,
        default_channel, app_dir
    """
    project_dir = resolve_project_dir()
    config_file = os.path.join(project_dir, "gecx-config.json")
    if not os.path.exists(config_file):
        print(f"Error: {config_file} not found. Create gecx-config.json with your project settings.")
        sys.exit(1)

    with open(config_file, encoding="utf-8") as f:
        config = json.load(f)

    explicit_env = env.strip() if isinstance(env, str) and env.strip() else None
    effective_env = (
        explicit_env
        or os.environ.get("CXAS_ENV", "").strip()
        or None
    )
    if effective_env:
        try:
            from cxas_scrapi.utils.envs import (
                EnvError,
                resolve_runtime_config,
            )
        except ImportError as e:
            print(
                f"Error: env '{effective_env}' requested, but "
                f"cxas_scrapi.utils.envs could not be imported ({e}). "
                "Install cxas-scrapi (or unset --env / CXAS_ENV) before continuing.",
                file=sys.stderr,
            )
            sys.exit(1)

        try:
            runtime = resolve_runtime_config(
                effective_env,
                start_dir=project_dir,
                base_gecx_config=config,
            )
        except EnvError as e:
            print(f"Error resolving env '{effective_env}': {e}", file=sys.stderr)
            sys.exit(1)
        config = dict(runtime.gecx_config)
        if runtime.env is not None:
            config["_env"] = runtime.env.name
            config["_env_ref"] = effective_env
            if runtime.env.env_file is not None:
                config["_env_file"] = str(runtime.env.env_file)

    project = config.get("gcp_project_id")
    app_id = config.get("deployed_app_id")
    if not app_id or (not project and not _is_full_app_resource_name(str(app_id))):
        print("Error: gecx-config.json missing 'gcp_project_id' or 'deployed_app_id'.")
        sys.exit(1)

    config.setdefault("location", "us")
    # Store the resolved project dir in config for convenience
    config["_project_dir"] = project_dir
    return config


def _load_optional_config() -> dict[str, typing.Any]:
    """Best-effort load gecx-config.json without calling sys.exit."""
    root = _find_workspace_root()
    candidates: list[str] = []

    # 1. GECX_PROJECT env var
    env_proj = os.environ.get("GECX_PROJECT")
    if env_proj:
        base = root or os.getcwd()
        candidates.append(os.path.join(base, env_proj, "gecx-config.json"))

    # 2. .active-project pointer (when root exists)
    if root:
        pointer = os.path.join(root, ".active-project")
        if os.path.isfile(pointer):
            try:
                with open(pointer, encoding="utf-8") as pf:
                    target = pf.read().strip()
                if target:
                    candidates.append(
                        os.path.join(root, target, "gecx-config.json")
                    )
            except OSError:
                pass

    # 3. ./gecx-config.json in CWD
    candidates.append(os.path.join(os.getcwd(), "gecx-config.json"))

    # 4. Single <subdir>/gecx-config.json under root
    if root and os.path.isdir(root):
        try:
            subdir_configs = [
                os.path.join(root, entry, "gecx-config.json")
                for entry in os.listdir(root)
                if not entry.startswith(".")
                and os.path.isdir(os.path.join(root, entry))
                and os.path.isfile(
                    os.path.join(root, entry, "gecx-config.json")
                )
            ]
            if len(subdir_configs) == 1:
                candidates.append(subdir_configs[0])
        except OSError:
            pass

    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as cf:
                    data = json.load(cf)
                if isinstance(data, dict):
                    return data
            except (json.JSONDecodeError, OSError):
                continue
    return {}


def resolve_gemini_location_from_config(
    explicit: str | None = None,
    cfg: dict[str, typing.Any] | None = None,
) -> str:
    """Resolve Gemini location from explicit arg, env, config, or 'global'.

    Precedence:
    1. `explicit` CLI/caller argument
    2. `GOOGLE_CLOUD_LOCATION` environment variable
    3. `cfg['gemini_location']` or legacy `cfg['vertex_location']`, falling
       back to active `gecx-config.json` when unset or empty
    4. `'global'`
    """
    for candidate in (explicit, os.environ.get("GOOGLE_CLOUD_LOCATION")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()

    if cfg is not None:
        for key in ("gemini_location", "vertex_location"):
            cfg_loc = cfg.get(key)
            if isinstance(cfg_loc, str) and cfg_loc.strip():
                return cfg_loc.strip()

    fallback_cfg = _load_optional_config()
    for key in ("gemini_location", "vertex_location"):
        cfg_loc = fallback_cfg.get(key)
        if isinstance(cfg_loc, str) and cfg_loc.strip():
            return cfg_loc.strip()
    return "global"


def gemini_location_kwarg(
    target: Callable[..., typing.Any], location: str
) -> dict[str, str]:
    """Return gemini_location or legacy vertex_location kwarg for target."""
    if "gemini_location" in inspect.signature(target).parameters:
        return {"gemini_location": location}
    return {"vertex_location": location}


def load_app_name(env: typing.Optional[str] = None) -> str:
    """Load the full app resource name from gecx-config.json (with optional env).

    Returns: "projects/{project}/locations/{location}/apps/{app_id}"
    """
    config = load_config(env=env)
    return format_app_name(config)
