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

"""Cached workspace model and resource discovery helpers for CXAS apps."""

from __future__ import annotations

import re
import typing
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum

from cxas_scrapi.utils.agent_graph import AgentGraph, build_agent_graph
from cxas_scrapi.utils.config_io import (
    CONFIG_EXTENSIONS,
    FIELD_DISPLAY_NAME,
    FIELD_OPEN_API_SCHEMA,
    FIELD_OPEN_API_TOOL,
    FIELD_OPEN_API_TOOLSET,
    YAML_EXTENSIONS,
    find_dir_config,
    get_field,
    load_app_config,
    load_config_dict,
    load_dir_config,
    resolve_safe_app_file,
)
from cxas_scrapi.utils.env_vars import TOOL_NAME_CONTAINERS
from cxas_scrapi.utils.voice_detection import (
    app_channel_is_voice,
    app_model_is_voice,
    check_deployment_files_voice,
    discover_deployment_files,
)

if typing.TYPE_CHECKING:
    from pathlib import Path

_HTTP_METHODS = frozenset(
    {"get", "post", "put", "delete", "patch", "options", "head", "trace"}
)


# ── Toolset Resolution ────────────────────────────────────────────────────


class ToolsetValidationBehavior(Enum):
    STRICT = "strict"  # Enforce strict operation-level checks (OpenAPI)
    BYPASS = "bypass"  # Bypass operation-level checks (MCP/Connector)


@dataclass
class ToolsetResolution:
    """Structured result of resolving a toolset offline."""

    behavior: ToolsetValidationBehavior
    tools: list[str] = field(default_factory=list)


# ── Resource Discovery & Matching ────────────────────────────────────────


def extract_resource_ref_candidates(ref: str, subdir: str) -> set[str]:
    """Return raw and short-ID lookup candidates for a CES resource ref."""
    raw = ref.strip()
    if not raw:
        return set()
    cands = {raw}
    m = re.match(
        rf"^(?:projects/[^/]+/locations/[^/]+/apps/[^/]+/)?{re.escape(subdir)}/([^/]+)$",
        raw,
    )
    if m:
        cands.add(m.group(1))
    return cands


@dataclass(frozen=True)
class LocalResource:
    """A locally defined resource under tools/, toolsets/, or guardrails/."""

    key: str
    report_path: Path
    identifiers: frozenset[str]
    normalized_identifiers: frozenset[str]


def _add_tool_subobject_names(
    cfg: dict[str, typing.Any], ids: set[str]
) -> None:
    """Add non-empty ``name`` values from CES tool sub-object containers."""
    for container_key in TOOL_NAME_CONTAINERS:
        sub = cfg.get(container_key)
        if not isinstance(sub, dict):
            continue
        sub_name = sub.get("name")
        if isinstance(sub_name, str) and sub_name.strip():
            clean = sub_name.strip()
            ids.add(clean)
            ids.add(clean.rsplit("/", 1)[-1])


def _extract_resource_identifiers(
    key: str, cfg: dict[str, typing.Any] | None
) -> tuple[frozenset[str], frozenset[str]]:
    """Build exact and normalized lookup identifier sets for a resource."""
    ids: set[str] = {key}
    if isinstance(cfg, dict):
        disp = get_field(cfg, FIELD_DISPLAY_NAME)
        if isinstance(disp, str) and disp.strip():
            ids.add(disp.strip())
        cfg_name = cfg.get("name")
        if isinstance(cfg_name, str) and cfg_name.strip():
            clean_name = cfg_name.strip()
            ids.add(clean_name)
            ids.add(clean_name.rsplit("/", 1)[-1])
        _add_tool_subobject_names(cfg, ids)
    norm_ids = {i.replace(" ", "_").lower() for i in ids}
    return frozenset(ids), frozenset(norm_ids)


def _load_resource_entry(
    entry: Path,
) -> tuple[str, Path, dict[str, typing.Any] | None] | None:
    """Return ``(key, report_path, cfg)`` for a directory or flat config."""
    if entry.is_dir():
        cfg, cfg_path = load_dir_config(entry)
        return entry.name, cfg_path or entry, cfg
    if entry.is_file() and entry.suffix.lower() in CONFIG_EXTENSIONS:
        return entry.stem, entry, load_config_dict(entry)
    return None


def discover_local_resources(
    app_root: Path, subdir: str
) -> list[LocalResource]:
    """Discover directory and flat configs under ``app_root/<subdir>``."""
    parent = app_root / subdir
    if parent.is_symlink() or not parent.is_dir():
        return []

    resources: list[LocalResource] = []
    for entry in sorted(parent.iterdir()):
        if (
            entry.is_symlink()
            or entry.name.startswith(".")
            or entry.name == "__pycache__"
        ):
            continue
        loaded = _load_resource_entry(entry)
        if loaded is None:
            continue
        key, report_path, cfg = loaded
        ids, norm_ids = _extract_resource_identifiers(key, cfg)
        resources.append(
            LocalResource(
                key=key,
                report_path=report_path,
                identifiers=ids,
                normalized_identifiers=norm_ids,
            )
        )
    return resources


def match_local_resources(
    ref: str,
    subdir: str,
    resources: list[LocalResource],
    *,
    case_sensitive: bool = False,
) -> list[LocalResource]:
    """Match a reference string against discovered ``LocalResource`` entries."""
    cands = extract_resource_ref_candidates(ref, subdir)
    if not cands:
        return []
    if case_sensitive:
        return [res for res in resources if cands & res.identifiers]
    spaced_cands = {c.replace(" ", "_") for c in cands}
    exact = [
        res
        for res in resources
        if (cands & res.identifiers) or (spaced_cands & res.identifiers)
    ]
    if exact:
        return exact
    norm_cands = {c.replace(" ", "_").lower() for c in cands}
    return [res for res in resources if norm_cands & res.normalized_identifiers]


def collect_attached_guardrails(
    graph: AgentGraph,
    resources: list[LocalResource],
) -> tuple[set[LocalResource], dict[LocalResource, set[str]]]:
    """Return ``(app_referenced, agent_refs_by_resource)`` for guardrails."""

    def _matched_guardrails(raw_grs: typing.Any) -> list[LocalResource]:
        if not isinstance(raw_grs, list):
            return []
        matched: list[LocalResource] = []
        for entry in raw_grs:
            gr_ref = (
                entry
                if isinstance(entry, str)
                else (
                    entry.get("guardrail") if isinstance(entry, dict) else None
                )
            )
            if isinstance(gr_ref, str) and gr_ref.strip():
                matched.extend(
                    match_local_resources(gr_ref, "guardrails", resources)
                )
        return matched

    app_referenced: set[LocalResource] = set()
    if isinstance(graph.app_config, dict):
        app_referenced.update(
            _matched_guardrails(graph.app_config.get("guardrails"))
        )

    agent_refs: dict[LocalResource, set[str]] = defaultdict(set)
    for agent_name, cfg in sorted(graph.agent_configs.items()):
        for res in _matched_guardrails(cfg.get("guardrails")):
            agent_refs[res].add(agent_name)

    return app_referenced, agent_refs


# ── OpenAPI & Toolset Discovery ──────────────────────────────────────────


def _extract_operation_id(
    path_str: str, method_name: str, details: dict[str, typing.Any]
) -> str | None:
    """Return explicit or synthesized operationId for an OpenAPI method."""
    op_id = details.get("operationId")
    if op_id:
        return str(op_id)
    if str(method_name).lower() in _HTTP_METHODS:
        sanitized = re.sub(r"[^A-Za-z0-9_]", "_", str(path_str).strip("/"))
        return f"{str(method_name).upper()}_{sanitized}"
    return None


def _parse_openapi_toolset_tools(
    schema_file: Path,
    toolset_name: str,
    allowed_tool_ids: list[str] | None,
) -> list[str]:
    """Parse tool names from an OpenAPI toolset schema config file."""
    schema = load_config_dict(schema_file)
    if schema is None:
        return []
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return []

    allowed = allowed_tool_ids if isinstance(allowed_tool_ids, list) else None
    tools: list[str] = []
    for path_str, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method_name, details in methods.items():
            if not isinstance(details, dict):
                continue
            op_id = _extract_operation_id(
                str(path_str), str(method_name), details
            )
            if op_id and (not allowed or op_id in allowed):
                tools.append(f"{toolset_name}_{op_id}")
    return tools


def get_toolset_tools(
    app_root: Path,
    toolset_name: str,
    allowed_tool_ids: list[str] | None = None,
) -> ToolsetResolution:
    """Parse toolset config and resolve its validation behavior and tools."""
    if not isinstance(toolset_name, str) or not toolset_name:
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    # Explicitly empty allowed_tool_ids means NO tools are assigned.
    if isinstance(allowed_tool_ids, list) and not allowed_tool_ids:
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    toolset_dir = app_root / "toolsets" / toolset_name
    cfg_file = find_dir_config(toolset_dir)
    config = load_config_dict(cfg_file) if cfg_file is not None else None
    if config is None:
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    if any(k in config for k in FIELD_OPEN_API_TOOLSET):
        schema_dir = toolset_dir / "open_api_toolset"
        schema_file = find_dir_config(schema_dir, "open_api_schema")
        tools = (
            _parse_openapi_toolset_tools(
                schema_file, toolset_name, allowed_tool_ids
            )
            if schema_file is not None
            else []
        )
        return ToolsetResolution(
            behavior=ToolsetValidationBehavior.STRICT, tools=tools
        )

    # MCP, Connector, etc. cannot be resolved offline; bypass operation checks.
    return ToolsetResolution(behavior=ToolsetValidationBehavior.BYPASS)


def _looks_like_schema_file_ref(val: typing.Any) -> bool:
    return (
        isinstance(val, str)
        and bool(val.strip())
        and "://" not in val
        and "\n" not in val
        and not any(c.isspace() for c in val)
        and val.strip().lower().endswith(CONFIG_EXTENSIONS)
    )


def _resource_openapi_schema_paths(
    app_root: Path,
    subdir: str,
    default_folder: str,
    block_keys: tuple[str, ...],
    res: LocalResource,
) -> list[Path]:
    """Collect safe OpenAPI schema paths referenced by a single resource.

    Mirrors ``env_vars._detect_openapi_schema_placeholder``: when any OpenAPI
    block sets a non-empty ``openApiSchema`` (file ref or inline YAML), only
    that schema is used and stale default ``open_api_schema.{yaml,yml}``
    files on disk are ignored.
    """
    candidates: list[Path] = []
    cfg = (
        load_config_dict(res.report_path)
        if res.report_path.is_file()
        else None
    )
    has_explicit_schema = False
    if isinstance(cfg, dict):
        for bk in block_keys:
            block = cfg.get(bk)
            if not isinstance(block, dict):
                continue
            raw_schema = get_field(block, FIELD_OPEN_API_SCHEMA)
            if not isinstance(raw_schema, str) or not raw_schema.strip():
                continue
            has_explicit_schema = True
            if _looks_like_schema_file_ref(raw_schema):
                safe = resolve_safe_app_file(app_root, raw_schema)
                if safe is not None:
                    candidates.append(safe)
    if has_explicit_schema:
        return candidates
    for ext in YAML_EXTENSIONS:
        safe = resolve_safe_app_file(
            app_root,
            f"{subdir}/{res.key}/{default_folder}/open_api_schema{ext}",
        )
        if safe is not None:
            candidates.append(safe)
    return candidates


def _collect_openapi_schema_paths_for_resources(
    app_root: Path,
    resources_by_subdir: dict[str, list[LocalResource]],
) -> list[tuple[str, str, Path]]:
    """Collect deduplicated ``(kind, resource_key, schema_path)`` entries."""
    results: list[tuple[str, str, Path]] = []
    seen_entries: set[tuple[str, str, Path]] = set()
    specs = (
        ("tools", "open_api_tool", FIELD_OPEN_API_TOOL),
        ("toolsets", "open_api_toolset", FIELD_OPEN_API_TOOLSET),
    )
    for subdir, default_folder, block_keys in specs:
        for res in resources_by_subdir.get(subdir, ()):
            for sp in _resource_openapi_schema_paths(
                app_root, subdir, default_folder, block_keys, res
            ):
                entry = (subdir, res.key, sp)
                if entry not in seen_entries:
                    seen_entries.add(entry)
                    results.append(entry)
    return results


# ── AppWorkspace ─────────────────────────────────────────────────────────


class AppWorkspace:
    """Cached view of a single CXAS app directory's on-disk resources.

    Lazily computes and caches cross-file discovery results (app config,
    agent graph, local resources, attached guardrails, OpenAPI schemas,
    deployment manifests, and voice-app detection) so that whole-app and
    per-file rules share one disk scan per lint run.
    """

    def __init__(self, app_root: Path) -> None:
        self.app_root = app_root
        self._app_config_loaded: bool = False
        self._app_config_pair: tuple[
            Path | None, dict[str, typing.Any] | None
        ] = (None, None)
        self._agent_graph: AgentGraph | None = None
        self._local_resources: dict[str, list[LocalResource]] = {}
        self._attached_guardrails: (
            tuple[set[LocalResource], dict[LocalResource, set[str]]] | None
        ) = None
        self._openapi_schema_paths: list[tuple[str, str, Path]] | None = None
        self._deployment_files: list[Path] | None = None
        self._deployment_voice_loaded: bool = False
        self._deployment_voice: bool | None = None
        self._app_channel_voice_loaded: bool = False
        self._app_channel_voice: bool | None = None

    @property
    def app_config(self) -> tuple[Path | None, dict[str, typing.Any] | None]:
        """Cached ``(config_path, config_dict)`` for ``app.{json,yaml,yml}``."""
        if not self._app_config_loaded:
            self._app_config_pair = load_app_config(self.app_root)
            self._app_config_loaded = True
        return self._app_config_pair

    @property
    def agent_graph(self) -> AgentGraph:
        """Cached ``AgentGraph`` for this workspace."""
        if self._agent_graph is None:
            cfg_path, cfg_data = self.app_config
            self._agent_graph = build_agent_graph(
                self.app_root, cfg_path, cfg_data
            )
        return self._agent_graph

    def local_resources(self, subdir: str) -> list[LocalResource]:
        """Cached ``LocalResource`` list for ``app_root / subdir``."""
        cached = self._local_resources.get(subdir)
        if cached is None:
            cached = discover_local_resources(self.app_root, subdir)
            self._local_resources[subdir] = cached
        return cached

    @property
    def attached_guardrails(
        self,
    ) -> tuple[set[LocalResource], dict[LocalResource, set[str]]]:
        """Cached ``(app_referenced, agent_refs)`` for guardrails."""
        if self._attached_guardrails is None:
            self._attached_guardrails = collect_attached_guardrails(
                self.agent_graph, self.local_resources("guardrails")
            )
        return self._attached_guardrails

    @property
    def openapi_schema_paths(self) -> list[tuple[str, str, Path]]:
        """Cached OpenAPI schema paths across ``tools/`` and ``toolsets/``."""
        if self._openapi_schema_paths is None:
            self._openapi_schema_paths = (
                _collect_openapi_schema_paths_for_resources(
                    self.app_root,
                    {
                        "tools": self.local_resources("tools"),
                        "toolsets": self.local_resources("toolsets"),
                    },
                )
            )
        return self._openapi_schema_paths

    @property
    def deployment_files(self) -> list[Path]:
        """Cached sorted ``deployments/*.{yaml,yml}`` paths."""
        if self._deployment_files is None:
            self._deployment_files = discover_deployment_files(self.app_root)
        return self._deployment_files

    @property
    def deployment_voice(self) -> bool | None:
        """Cached voice classification from ``deployments/*.{yaml,yml}``."""
        if not self._deployment_voice_loaded:
            self._deployment_voice = check_deployment_files_voice(
                self.deployment_files
            )
            self._deployment_voice_loaded = True
        return self._deployment_voice

    @property
    def app_channel_voice(self) -> bool | None:
        """Cached voice classification from ``app.{json,yaml,yml}`` channel."""
        if not self._app_channel_voice_loaded:
            _, app_cfg = self.app_config
            self._app_channel_voice = app_channel_is_voice(app_cfg)
            self._app_channel_voice_loaded = True
        return self._app_channel_voice

    def is_voice_app(
        self,
        model: str | None = None,
        agent_models: dict[str, str] | None = None,
    ) -> bool:
        """Voice-app classification for this workspace and model set."""
        if self.deployment_voice is not None:
            return self.deployment_voice
        if self.app_channel_voice is not None:
            return self.app_channel_voice
        _, app_cfg = self.app_config
        return app_model_is_voice(model, agent_models, app_cfg)
