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

"""Lint context: parsed app/resource manifests shared across lint rules.

Holds :class:`LintContext` plus the manifest, variable-schema, agent-graph,
and toolset-resolution helpers that populate it. The rule framework itself
(``Rule``, ``LintConfig``, ``Discovery``, ``run_rules``) lives in
:mod:`cxas_scrapi.utils.linter`.
"""

from __future__ import annotations

import re
import typing
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from cxas_scrapi.core.app_tree import (
    extract_openapi_schema_file_ref,
    is_flat_openapi_schema,
    iter_category_manifests,
    resolve_confined_manifest_ref,
)
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CHILD_AGENTS_KEYS,
    CONFIG_EXTENSIONS,
    DISPLAY_NAME_KEYS,
    MODEL_SETTINGS_KEYS,
    TOOL_AND_TOOLSET_CATEGORIES,
    YAML_EXTENSIONS,
    get_field,
    load_config_dict,
)

__all__ = [
    "CES_PLATFORM_SYSTEM_TOOLS",
    "RESOURCE_CATEGORIES",
    "LintContext",
    "ToolsetResolution",
    "ToolsetValidationBehavior",
    "as_list",
    "build_agent_graph",
    "collect_identifiers_from_dict",
    "collect_known_tool_names",
    "configured_model",
    "dir_name_to_display",
    "extract_variable_schema",
    "find_app_root",
    "find_resource_config_file",
    "get_toolset_tools",
    "scan_category_manifests",
]

RESOURCE_CATEGORIES: tuple[str, ...] = (
    "agents",
    "tools",
    "toolsets",
    "guardrails",
)
# CES built-in system tools: referenced by name in an agent's ``tools`` list,
# with no ``tools/<name>/`` directory in the export (CES exports them the same
# way). Single source of truth for lint's known-tool checks (A005, S002, P004).
CES_PLATFORM_SYSTEM_TOOLS: frozenset[str] = frozenset(
    {"end_session", "customize_response"}
)
_VAR_DECL_KEYS = ("variableDeclarations", "variable_declarations")
_PREDEFINED_VAR_DECL_KEYS = (
    "predefinedVariableDeclarations",
    "predefined_variable_declarations",
)
_OPENAPI_TOOLSET_KEYS = ("openApiToolset", "open_api_toolset")
_OPENAPI_HTTP_METHODS: frozenset[str] = frozenset(
    {"get", "post", "put", "delete", "patch", "options", "head", "trace"}
)

ManifestMap = dict[str, tuple[Path, dict[str, typing.Any] | None]]


def find_resource_config_file(resource_dir: Path) -> Path | None:
    """Return ``<dir>/<dir>.{json,yaml,yml}`` in precedence order, or None."""
    for ext in CONFIG_EXTENSIONS:
        candidate = resource_dir / f"{resource_dir.name}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _has_app_config(directory: Path) -> bool:
    return any((directory / n).exists() for n in APP_CONFIG_FILENAMES)


def find_app_root(app_dir: Path) -> Path | None:
    """Return the app root under ``app_dir``, or None.

    Handles two layouts: ``app_dir`` itself holds ``app.{json,yaml,yml}``
    (direct), or the first sorted non-hidden child does (nested, the
    gecx-skills convention).
    """
    if not app_dir.is_dir():
        return None
    if _has_app_config(app_dir):
        return app_dir
    for child in sorted(app_dir.iterdir()):
        if (
            child.is_dir()
            and not child.name.startswith(".")
            and _has_app_config(child)
        ):
            return child
    return None


def as_list(value: typing.Any) -> list[typing.Any]:
    """Return ``value`` if it is a list, else ``[]``.

    Malformed configs (``tools: 3``, YAML ``tools:`` -> ``None``) are reported
    by the schema rules; structural helpers must not crash on them.
    """
    return value if isinstance(value, list) else []


def dir_name_to_display(dir_name: str) -> str:
    """Convert a resource directory name to its default display name."""
    return dir_name.replace("_", " ")


def configured_model(cfg: dict[str, typing.Any]) -> str | None:
    """Return ``modelSettings.model`` from an app/agent config, if set."""
    model_settings = get_field(cfg, MODEL_SETTINGS_KEYS)
    if isinstance(model_settings, dict):
        model = model_settings.get("model")
        if isinstance(model, str) and model:
            return model
    return None


def extract_variable_schema(
    app_cfg: dict[str, typing.Any],
) -> dict[str, dict[str, typing.Any]]:
    """Extract ``{var_name: schema_dict}`` from parsed app config."""
    decls = [
        *as_list(get_field(app_cfg, _VAR_DECL_KEYS)),
        *as_list(get_field(app_cfg, _PREDEFINED_VAR_DECL_KEYS)),
    ]
    schema: dict[str, dict[str, typing.Any]] = {}
    for decl in decls:
        if not isinstance(decl, dict):
            continue
        name, decl_schema = decl.get("name"), decl.get("schema")
        if isinstance(name, str) and name:
            schema[name] = decl_schema if isinstance(decl_schema, dict) else {}
    return schema


def scan_category_manifests(app_root: Path, category: str) -> ManifestMap:
    """Return ``{name: (config_path, parsed_dict)}`` under ``category``."""
    cat_dir = app_root / category
    manifests: ManifestMap = {}
    for name, cfg_path in iter_category_manifests(app_root, category):
        if category in TOOL_AND_TOOLSET_CATEGORIES and is_flat_openapi_schema(
            cfg_path, cat_dir
        ):
            continue
        if cfg_path.parent != cat_dir:
            manifests[name] = (cfg_path, load_config_dict(cfg_path))
        else:
            manifests.setdefault(name, (cfg_path, load_config_dict(cfg_path)))
    return manifests


def collect_identifiers_from_dict(
    cfg: dict[str, typing.Any] | None, known: set[str]
) -> None:
    """Add a resource's display name and (short) ``name`` to ``known``."""
    if not isinstance(cfg, dict):
        return
    disp = get_field(cfg, DISPLAY_NAME_KEYS)
    if isinstance(disp, str) and disp:
        known.add(disp)
    cfg_name = cfg.get("name")
    if isinstance(cfg_name, str) and cfg_name:
        known.add(cfg_name)
        known.add(cfg_name.rsplit("/", 1)[-1])


# ── Toolset Resolution ────────────────────────────────────────────────────


class ToolsetValidationBehavior(Enum):
    STRICT = "strict"  # Enforce strict operation-level checks (OpenAPI)
    BYPASS = "bypass"  # Bypass operation-level checks (MCP/Connector)


@dataclass
class ToolsetResolution:
    """Structured result of resolving a toolset offline."""

    behavior: ToolsetValidationBehavior
    tools: list[str] = field(default_factory=list)


def _extract_openapi_tool_names(
    schema_file: Path,
    toolset_name: str,
    allowed_tool_ids: list[str] | None,
) -> list[str]:
    """Parse an OpenAPI YAML file and return prefixed operation names."""
    schema = load_config_dict(schema_file) or {}
    paths = schema.get("paths")
    tools: list[str] = []
    for path_str, methods in (paths if isinstance(paths, dict) else {}).items():
        if not isinstance(methods, dict):
            continue
        for method_name, details in methods.items():
            if not isinstance(details, dict):
                continue
            op_id = details.get("operationId")
            if not op_id and str(method_name).lower() in _OPENAPI_HTTP_METHODS:
                sanitized = re.sub(
                    r"[^A-Za-z0-9_]", "_", str(path_str).strip("/")
                )
                op_id = f"{str(method_name).upper()}_{sanitized}"
            if op_id and (not allowed_tool_ids or op_id in allowed_tool_ids):
                tools.append(f"{toolset_name}_{op_id}")
    return tools


def _resolve_toolset_openapi_schema(
    app_root: Path, toolset_dir: Path, config: dict[str, typing.Any]
) -> Path | None:
    """Resolve an OpenAPI toolset's schema path (custom ref, then default)."""
    ref = extract_openapi_schema_file_ref(config)
    if ref is not None:
        try:
            resolved = resolve_confined_manifest_ref(app_root, ref, toolset_dir)
        except ValueError:
            resolved = None
        if resolved is not None:
            return resolved
    schema_dir = toolset_dir / "open_api_toolset"
    return next(
        (
            cand
            for ext in YAML_EXTENSIONS
            if (cand := schema_dir / f"open_api_schema{ext}").exists()
        ),
        None,
    )


def get_toolset_tools(
    app_root: Path,
    toolset_name: str,
    allowed_tool_ids: list[str] | None = None,
) -> ToolsetResolution:
    """Parses toolset config and resolves its validation behavior and tools.

    Returns a ToolsetResolution object.
    """
    # If allowed_tool_ids is explicitly empty, it means NO tools are assigned.
    # We enforce STRICT validation with an empty tools list (no tools allowed).
    if allowed_tool_ids is not None and not allowed_tool_ids:
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    toolset_dir = app_root / "toolsets" / toolset_name
    cfg_file = find_resource_config_file(toolset_dir)
    config = load_config_dict(cfg_file) if cfg_file is not None else None
    if config is None:
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    # Handle OpenAPI toolset strictly
    if any(key in config for key in _OPENAPI_TOOLSET_KEYS):
        schema_file = _resolve_toolset_openapi_schema(
            app_root, toolset_dir, config
        )
        if schema_file is None:
            return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)
        return ToolsetResolution(
            behavior=ToolsetValidationBehavior.STRICT,
            tools=_extract_openapi_tool_names(
                schema_file, toolset_name, allowed_tool_ids
            ),
        )

    # Default for all other toolsets (MCP, Connector, etc.)
    # where tools cannot be resolved offline.
    # We return BYPASS to signal that this prefix should bypass
    # strict operation checks.
    return ToolsetResolution(behavior=ToolsetValidationBehavior.BYPASS)


def build_agent_graph(
    agents: dict[str, Path],
    agent_manifests: ManifestMap,
    limit_agents: set[str] | None,
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Derive parent-child agent links and per-agent models from manifests."""
    display_to_agent = {dir_name_to_display(name): name for name in agents}
    for name, (_cfg_path, cfg) in agent_manifests.items():
        if isinstance(cfg, dict):
            disp = get_field(cfg, DISPLAY_NAME_KEYS)
            if isinstance(disp, str) and disp:
                display_to_agent[disp] = name

    agent_to_parents: dict[str, set[str]] = defaultdict(set)
    agent_models: dict[str, str] = {}
    for parent_name, (_cfg_path, agent_config) in agent_manifests.items():
        if (
            limit_agents is not None and parent_name not in limit_agents
        ) or not agent_config:
            continue
        model = configured_model(agent_config)
        if model:
            agent_models[parent_name] = model
        for child_ref in as_list(get_field(agent_config, CHILD_AGENTS_KEYS)):
            if not isinstance(child_ref, str):
                continue
            child_name = (
                child_ref
                if child_ref in agents
                else display_to_agent.get(child_ref)
            )
            if child_name:
                agent_to_parents[child_name].add(parent_name)
    return agent_to_parents, agent_models


def collect_known_tool_names(
    tools: dict[str, Path],
    tool_manifests: ManifestMap,
    toolsets: dict[str, Path],
    app_root: Path | None,
    limit_tools: set[str] | None,
) -> tuple[set[str], set[str]]:
    """Collect tool identifiers and bypass prefixes for ``LintContext``."""
    all_tool_names = set(tools.keys())
    for tool_name, (_cfg_path, tool_cfg) in tool_manifests.items():
        if limit_tools is not None and tool_name not in limit_tools:
            continue
        collect_identifiers_from_dict(tool_cfg, all_tool_names)

    bypass_tool_prefixes: set[str] = set()
    if app_root:
        for ts_name in toolsets:
            res = get_toolset_tools(app_root, ts_name)
            if res.behavior == ToolsetValidationBehavior.BYPASS:
                # MCP/Connector toolset -> bypass validation of operation suffix
                bypass_tool_prefixes.add(f"{ts_name}_")
            elif res.tools:
                all_tool_names.update(res.tools)
    return all_tool_names, bypass_tool_prefixes


# ── Lint Context ─────────────────────────────────────────────────────────


@dataclass
class LintContext:
    """Shared context passed to rules for cross-referencing."""

    project_root: Path
    app_dir: Path
    evals_dir: Path
    model: str | None = None
    agent_models: dict[str, str] = field(default_factory=dict)
    all_agent_names: set = field(default_factory=set)
    all_agent_display_names: set = field(default_factory=set)
    all_tool_names: set = field(default_factory=set)
    all_tool_dirs: dict = field(default_factory=dict)
    platform_tools: set = field(
        default_factory=lambda: set(CES_PLATFORM_SYSTEM_TOOLS)
    )
    options: dict = field(default_factory=dict)
    ignore_patterns: list[str] = field(default_factory=list)
    bypass_tool_prefixes: set = field(default_factory=set)
    app_root: Path | None = None
    env_file: Path | None = None
    agent_to_parents: dict[str, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    app_config: dict[str, typing.Any] | None = None
    variable_schema: dict[str, dict[str, typing.Any]] | None = None
    resource_manifests: dict[str, ManifestMap] = field(default_factory=dict)
    # Profile-Based Build context for profile lint rules (P001-P006). Profile
    # and channel default to the built bundle's deployments/*.yaml written by
    # `cxas build`; manifests_dir points at the build manifests root.
    manifests_dir: Path | None = None
    profile_id: str | None = None
    channel: str | None = None
    # Cached (cache_key, resolved_tuple) populated once by profile context
    # resolution so CLI preflight, P001, and P004 do not re-parse manifests.
    resolved_profile_context: tuple[typing.Any, typing.Any] | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def all_known_tools(self) -> set:
        return self.all_tool_names | self.platform_tools

    def resolve_app_root(self, file_path: Path | None = None) -> Path | None:
        """Resolve the app root directory for this context."""
        if self.app_root is not None and self.app_root.exists():
            return self.app_root
        # A direct app config wins, then the file's own app root, and only
        # then a (sorted) scan of app_dir children: in multi-app workspaces
        # a sibling app must never shadow ``file_path``'s app.
        found = (
            self._direct_app_dir_root()
            or self._infer_root_from_path(file_path)
            or (
                find_app_root(self.app_dir)
                if self.app_dir is not None
                else None
            )
        )
        if found is not None:
            return found
        return self.app_dir if file_path is not None else None

    def _direct_app_dir_root(self) -> Path | None:
        if self.app_dir is None or not _has_app_config(self.app_dir):
            return None
        return self.app_dir

    def _infer_root_from_path(self, file_path: Path | None) -> Path | None:
        if file_path is None:
            return None
        if file_path.name in APP_CONFIG_FILENAMES:
            return file_path.parent
        for parent in file_path.parents:
            if self.app_dir is not None and parent == self.app_dir:
                break
            if _has_app_config(parent):
                return parent
            if parent.name in RESOURCE_CATEGORIES:
                return parent.parent
        return None

    def get_app_config(self) -> dict[str, typing.Any]:
        """Return parsed app config dict (from catalog or disk fallback)."""
        if self.app_config is not None:
            return self.app_config
        root = self.resolve_app_root()
        if root is not None:
            for name in APP_CONFIG_FILENAMES:
                cfg_path = root / name
                if cfg_path.exists():
                    return load_config_dict(cfg_path) or {}
        return {}

    def get_variable_schema(self) -> dict[str, dict[str, typing.Any]]:
        """Return ``{var_name: schema_dict}`` (from catalog or disk)."""
        if self.variable_schema is not None:
            return self.variable_schema
        return extract_variable_schema(self.get_app_config())

    def get_category_manifests(
        self, category: str, file_path: Path | None = None
    ) -> ManifestMap:
        """Return ``{name: (path, parsed_dict)}`` for a resource category."""
        if category in self.resource_manifests:
            return self.resource_manifests[category]
        root = self.resolve_app_root(file_path)
        return (
            scan_category_manifests(root, category) if root is not None else {}
        )

    def get_resource_config(
        self, category: str, resource_dir: Path
    ) -> tuple[dict[str, typing.Any] | None, Path | None]:
        """Return ``(parsed_dict, config_path)`` for one resource path."""
        if resource_dir.is_file():
            if category in self.resource_manifests:
                entry = self.resource_manifests[category].get(resource_dir.stem)
                if entry is not None and entry[0] == resource_dir:
                    return entry[1], entry[0]
            return load_config_dict(resource_dir), resource_dir
        if category in self.resource_manifests:
            entry = self.resource_manifests[category].get(resource_dir.name)
            if entry is not None:
                cfg_path, cfg_data = entry
                if cfg_path.parent == resource_dir:
                    return cfg_data, cfg_path
        cfg_path = find_resource_config_file(resource_dir)
        if cfg_path is None:
            return None, None
        return load_config_dict(cfg_path), cfg_path

    def known_resource_names(
        self, category: str, file_path: Path | None = None
    ) -> set[str]:
        """Return valid identifiers (dir, stem, displayName, name)."""
        known: set[str] = set()
        manifests = self.get_category_manifests(category, file_path)
        for entry_name, (_cfg_path, cfg_data) in manifests.items():
            known.add(entry_name)
            known.add(dir_name_to_display(entry_name))
            collect_identifiers_from_dict(cfg_data, known)
        root = self.resolve_app_root(file_path)
        parent = (root / category) if root is not None else None
        if parent is not None and parent.is_dir():
            for entry in parent.iterdir():
                if not entry.name.startswith(".") and entry.is_dir():
                    known.add(entry.name)
                    known.add(dir_name_to_display(entry.name))
        return known

    def get_model_for_agent(self, agent_name: str) -> str | None:
        """Get agent-configured model (or fallback to app-level model)."""
        return self.agent_models.get(agent_name, self.model)

    def get_model_for_file(self, file_path: Path) -> str | None:
        """Resolve the effective model for a specific file."""
        if self.app_root:
            try:
                rel = file_path.resolve().relative_to(self.app_root.resolve())
                parts = rel.parts
                if len(parts) >= 2 and parts[0] == "agents":
                    agent_name = parts[1]
                    return self.get_model_for_agent(agent_name)
            except ValueError:
                pass
        return self.model
