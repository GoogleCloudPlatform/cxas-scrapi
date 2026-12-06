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

"""Shared CXAS config I/O, schema field keys, and safe path helpers."""

from __future__ import annotations

import json
import typing
from pathlib import Path

import yaml

# ── Shared Schema Field Keys & Sentinels ─────────────────────────────────

CONFIG_EXTENSIONS: tuple[str, ...] = (".json", ".yaml", ".yml")
YAML_EXTENSIONS: tuple[str, ...] = (".yaml", ".yml")
APP_CONFIG_NAMES: tuple[str, ...] = ("app.json", "app.yaml", "app.yml")
FIELD_DISPLAY_NAME: tuple[str, str] = ("displayName", "display_name")
FIELD_CHILD_AGENTS: tuple[str, str] = ("childAgents", "child_agents")
FIELD_ROOT_AGENT: tuple[str, str] = ("rootAgent", "root_agent")
FIELD_OPEN_API_TOOL: tuple[str, str] = ("openApiTool", "open_api_tool")
FIELD_OPEN_API_TOOLSET: tuple[str, str] = (
    "openApiToolset",
    "open_api_toolset",
)
FIELD_OPEN_API_SCHEMA: tuple[str, str] = ("openApiSchema", "open_api_schema")
FIELD_MODEL_SETTINGS: tuple[str, str] = ("modelSettings", "model_settings")
DEFAULT_ENV_FILENAME: str = "environment.json"


def get_field(
    mapping: dict[str, typing.Any],
    keys: tuple[str, ...],
    default: typing.Any = None,
) -> typing.Any:
    """Return the first non-None value in ``mapping`` for ``keys``."""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


# ── Config Loading & Path Resolution ─────────────────────────────────────


def parse_config_content(
    file_path: Path, content: str
) -> dict[str, typing.Any] | None:
    """Parse JSON or YAML config content into a dict, or None on error."""
    suffix = file_path.suffix.lower()
    try:
        data = (
            yaml.safe_load(content)
            if suffix in YAML_EXTENSIONS
            else json.loads(content)
        )
    except (ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def load_config_dict(path: Path) -> dict[str, typing.Any] | None:
    """Load a JSON or YAML mapping from ``path``, returning None on error."""
    if path.is_symlink() or not path.is_file():
        return None
    if path.suffix.lower() not in CONFIG_EXTENSIONS:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return parse_config_content(path, raw)


def find_dir_config(
    resource_dir: Path, stem: str | None = None
) -> Path | None:
    """Return ``<stem>.json``, ``<stem>.yaml``, or ``<stem>.yml`` if present."""
    name = stem if stem is not None else resource_dir.name
    for ext in CONFIG_EXTENSIONS:
        candidate = resource_dir / f"{name}{ext}"
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def load_dir_config(
    resource_dir: Path, stem: str | None = None
) -> tuple[dict[str, typing.Any] | None, Path | None]:
    """Load ``<stem>.{json,yaml,yml}`` from ``resource_dir``."""
    cfg_path = find_dir_config(resource_dir, stem=stem)
    if cfg_path is None:
        return None, None
    return load_config_dict(cfg_path), cfg_path


def load_app_config(
    app_root: Path,
) -> tuple[Path | None, dict[str, typing.Any] | None]:
    """Return ``(path, data)`` for the first non-symlink app config file."""
    for name in APP_CONFIG_NAMES:
        candidate = app_root / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate, load_config_dict(candidate)
    return None, None


def normalize_path(path: Path) -> Path:
    """Return ``path`` resolved for equality checks, else ``path`` as-is."""
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(path)


def resolve_app_root(file_path: Path, context: typing.Any) -> Path:
    """Resolve the app root directory from ``file_path`` or ``context``."""
    if file_path.name in APP_CONFIG_NAMES:
        return file_path.parent
    if context.app_root and context.app_root.exists():
        return context.app_root
    if any((context.app_dir / name).exists() for name in APP_CONFIG_NAMES):
        return context.app_dir
    resource_dirs = ("agents", "tools", "toolsets", "guardrails")
    if file_path.parent.parent.name in resource_dirs:
        return file_path.parent.parent.parent
    if file_path.parent.name in resource_dirs:
        return file_path.parent.parent
    if file_path.is_dir() and any(
        (file_path / name).exists() for name in APP_CONFIG_NAMES
    ):
        return file_path
    return context.app_dir


def resolve_safe_app_file(app_root: Path, rel_path: str) -> Path | None:
    """Resolve an app-relative file path strictly within ``app_root``.

    Returns ``None`` if ``rel_path`` is absolute, traverses ``..``, traverses
    any symlink inside ``app_root``, escapes ``app_root``, or is not a file.
    """
    if not isinstance(rel_path, str):
        return None
    stripped = rel_path.strip()
    if not stripped or "://" in stripped or "\n" in stripped:
        return None
    p = Path(stripped)
    if p.is_absolute() or ".." in p.parts:
        return None

    cur = app_root
    try:
        # Over-long components raise OSError (ENAMETOOLONG) when probed.
        for part in p.parts:
            cur = cur / part
            if cur.is_symlink():
                return None
        if not cur.is_file():
            return None
        cur.resolve().relative_to(app_root.resolve())
    except (OSError, ValueError):
        return None
    return cur


def rel_to_project(path: Path, context: typing.Any) -> str:
    """Format ``path`` relative to ``context.project_root`` when possible."""
    try:
        return str(path.relative_to(context.project_root))
    except ValueError:
        try:
            return str(
                path.resolve().relative_to(context.project_root.resolve())
            )
        except (OSError, ValueError):
            return str(path)


def iter_subdirs(parent: Path) -> list[Path]:
    """Return sorted non-hidden, non-symlink subdirectories under ``parent``."""
    if parent.is_symlink() or not parent.is_dir():
        return []
    return [
        entry
        for entry in sorted(parent.iterdir())
        if not entry.is_symlink()
        and entry.is_dir()
        and not entry.name.startswith(".")
        and entry.name != "__pycache__"
    ]
