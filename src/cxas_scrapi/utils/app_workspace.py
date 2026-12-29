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

"""Cached workspace model and cross-file discovery helpers for CXAS apps."""

from __future__ import annotations

import json
import re
import typing
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import yaml

from cxas_scrapi.utils.env_vars import _TOOL_NAME_CONTAINERS

# ── Shared Schema Field Keys & Sentinels ─────────────────────────────────

CONFIG_EXTENSIONS: tuple[str, ...] = (".json", ".yaml", ".yml")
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
_FIELD_CHANNEL_PROFILE: tuple[str, str] = (
    "channelProfile",
    "channel_profile",
)
_FIELD_DEFAULT_CHANNEL_PROFILE: tuple[str, str] = (
    "defaultChannelProfile",
    "default_channel_profile",
)
_FIELD_CHANNEL_TYPE: tuple[str, str] = ("channelType", "channel_type")
_FIELD_WEB_WIDGET_CONFIG: tuple[str, str] = (
    "webWidgetConfig",
    "web_widget_config",
)
DEFAULT_ENV_FILENAME: str = "environment.json"

COMPOSITE_V2_MODELS: list[str] = ["gemini-composite-v2"]
LIVE_AUDIO_MODELS: list[str] = [
    "gemini-3.1-flash-live",
    "gemini-3-flash-native-audio",
    "gemini-3.0-flash-native-audio-preview",
    "gemini-2.5-flash-native-audio-preview",
]
VOICE_MODELS: frozenset[str] = frozenset(
    {"gemini-composite-v1", *COMPOSITE_V2_MODELS, *LIVE_AUDIO_MODELS}
)
_VOICE_MODELS_LOWER: frozenset[str] = frozenset(m.lower() for m in VOICE_MODELS)

VOICE_CHANNEL_TYPES = frozenset(
    {
        # CES / SDK ChannelProfile.ChannelType telephony values
        "TWILIO",
        "GOOGLE_TELEPHONY_PLATFORM",
        "CONTACT_CENTER_AS_A_SERVICE",
        "FIVE9",
        "CONTACT_CENTER_INTEGRATION",
        "AUDIOCODES",
        # Legacy telephony aliases used in deployment manifests
        "VOICE_TELEPHONY",
        "TELEPHONY",
        "VOICE",
        "AUDIO",
        "CONTACT_CENTER",
    }
)

VOICE_MODALITIES = frozenset(
    {"VOICE_ONLY", "CHAT_AND_VOICE", "CHAT_VOICE_AND_VIDEO"}
)
_VOICE_MODALITY_INTS = frozenset({1, 2, 4})
NON_VOICE_MODALITIES = frozenset({"CHAT_ONLY"})
_NON_VOICE_MODALITY_INTS = frozenset({3})

_MAX_AGENT_CYCLES: int = 100
_CES_AGENT_REF_RE = re.compile(
    r"^(?:projects/[^/]+/locations/[^/]+/apps/[^/]+/)?agents/([^/]+)$"
)
_HTTP_METHODS = frozenset(
    {"get", "post", "put", "delete", "patch", "options", "head", "trace"}
)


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


# ── Toolset Resolution ────────────────────────────────────────────────────


class ToolsetValidationBehavior(Enum):
    STRICT = "strict"  # Enforce strict operation-level checks (OpenAPI)
    BYPASS = "bypass"  # Bypass operation-level checks (MCP/Connector)


@dataclass
class ToolsetResolution:
    """Structured result of resolving a toolset offline."""

    behavior: ToolsetValidationBehavior
    tools: list[str] = field(default_factory=list)


# ── Config Loading & Path Resolution ─────────────────────────────────────


def parse_config_content(
    file_path: Path, content: str
) -> dict[str, typing.Any] | None:
    """Parse JSON or YAML config content into a dict, or None on error."""
    suffix = file_path.suffix.lower()
    try:
        data = (
            yaml.safe_load(content)
            if suffix in (".yaml", ".yml")
            else json.loads(content)
        )
    except (ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _load_config_dict(path: Path) -> dict[str, typing.Any] | None:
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


def _find_dir_config(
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
    cfg_path = _find_dir_config(resource_dir, stem=stem)
    if cfg_path is None:
        return None, None
    return _load_config_dict(cfg_path), cfg_path


def _load_app_config(
    app_root: Path,
) -> tuple[Path | None, dict[str, typing.Any] | None]:
    """Return ``(path, data)`` for the first non-symlink app config file."""
    for name in APP_CONFIG_NAMES:
        candidate = app_root / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate, _load_config_dict(candidate)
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


def _iter_subdirs(parent: Path) -> list[Path]:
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
    for container_key in _TOOL_NAME_CONTAINERS:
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
        return entry.stem, entry, _load_config_dict(entry)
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


# ── Agent Reference Resolution & Graph ───────────────────────────────────


@dataclass
class _AgentRefIndex:
    """Deterministic lookup maps from agent ref variants to directory names."""

    name_set: set[str]
    exact_name_map: dict[str, str] = field(default_factory=dict)
    short_name_map: dict[str, str] = field(default_factory=dict)
    exact_display_map: dict[str, str] = field(default_factory=dict)
    norm_dir_map: dict[str, str] = field(default_factory=dict)
    norm_name_map: dict[str, str] = field(default_factory=dict)
    norm_display_map: dict[str, str] = field(default_factory=dict)


def _register_agent_config_refs(
    dir_name: str, cfg: dict[str, typing.Any], index: _AgentRefIndex
) -> None:
    """Populate exact and normalized name/displayName entries for one agent."""
    cfg_name = cfg.get("name")
    if isinstance(cfg_name, str) and cfg_name.strip():
        clean_name = cfg_name.strip()
        short_id = clean_name.rsplit("/", 1)[-1]
        index.exact_name_map.setdefault(clean_name, dir_name)
        index.short_name_map.setdefault(short_id, dir_name)
        index.norm_name_map.setdefault(
            clean_name.replace(" ", "_").lower(), dir_name
        )
        index.norm_name_map.setdefault(
            short_id.replace(" ", "_").lower(), dir_name
        )
    disp = get_field(cfg, FIELD_DISPLAY_NAME)
    if isinstance(disp, str) and disp.strip():
        clean_disp = disp.strip()
        index.exact_display_map.setdefault(clean_disp, dir_name)
        index.norm_display_map.setdefault(
            clean_disp.replace(" ", "_").lower(), dir_name
        )


def _match_exact_agent_ref(
    raw: str, index: _AgentRefIndex, *, use_short_map: bool = False
) -> str | None:
    """Match an agent ref against exact directory, name, and display maps."""
    if raw in index.name_set:
        return raw
    underscored = raw.replace(" ", "_")
    if underscored in index.name_set:
        return underscored
    name_map = index.short_name_map if use_short_map else index.exact_name_map
    return name_map.get(raw) or index.exact_display_map.get(raw)


def _match_normalized_agent_ref(
    candidates: list[str], index: _AgentRefIndex
) -> str | None:
    """Fallback case/space-insensitive match across normalized maps."""
    lookups = (index.norm_dir_map, index.norm_name_map, index.norm_display_map)
    for cand in candidates:
        norm = cand.replace(" ", "_").lower()
        for lookup in lookups:
            if norm in lookup:
                return lookup[norm]
    return None


def _extract_dict_agent_refs(ref: dict[str, typing.Any]) -> list[str]:
    """Extract candidate string references from a dict childAgents entry."""
    return [
        val.strip()
        for key in ("name", *FIELD_DISPLAY_NAME)
        if isinstance((val := ref.get(key)), str) and val.strip()
    ]


def _resolve_agent_ref_str(raw: str, index: _AgentRefIndex) -> str | None:
    """Resolve a stripped non-empty agent reference string to a dir name."""
    direct = _match_exact_agent_ref(raw, index)
    if direct is not None:
        return direct

    candidates = [raw]
    m = _CES_AGENT_REF_RE.match(raw)
    if m:
        short_ref = m.group(1)
        short_match = _match_exact_agent_ref(
            short_ref, index, use_short_map=True
        )
        if short_match is not None:
            return short_match
        candidates.append(short_ref)

    if raw in index.short_name_map:
        return index.short_name_map[raw]
    return _match_normalized_agent_ref(candidates, index)


def _build_agent_ref_resolver(
    agent_names: set[str],
    agent_configs: dict[str, dict[str, typing.Any]],
) -> typing.Callable[[typing.Any], str | None]:
    """Build a deterministic resolver from agent refs to directory names."""
    sorted_names = sorted(agent_names)
    index = _AgentRefIndex(name_set=set(sorted_names))
    for dir_name in sorted_names:
        index.norm_dir_map.setdefault(
            dir_name.replace(" ", "_").lower(), dir_name
        )
        cfg = agent_configs.get(dir_name)
        if isinstance(cfg, dict):
            _register_agent_config_refs(dir_name, cfg, index)

    def _resolve(ref: typing.Any) -> str | None:
        if isinstance(ref, dict):
            for cand in _extract_dict_agent_refs(ref):
                resolved = _resolve_agent_ref_str(cand, index)
                if resolved is not None:
                    return resolved
            return None
        if not isinstance(ref, str) or not ref.strip():
            return None
        return _resolve_agent_ref_str(ref.strip(), index)

    return _resolve


@dataclass
class AgentGraph:
    """Resolved agent hierarchy graph for a CES app."""

    app_config: dict[str, typing.Any] | None = None
    app_config_path: Path | None = None
    root_agent_ref: str | None = None
    root_agent_dir: str | None = None
    agent_dirs: dict[str, Path] = field(default_factory=dict)
    agent_configs: dict[str, dict[str, typing.Any]] = field(
        default_factory=dict
    )
    agent_config_paths: dict[str, Path] = field(default_factory=dict)
    agent_display_names: dict[str, str] = field(default_factory=dict)
    adjacency: dict[str, list[str]] = field(default_factory=dict)
    reachable: set[str] = field(default_factory=set)
    cycles: list[list[str]] = field(default_factory=list)
    _resolve_ref: typing.Callable[[typing.Any], str | None] | None = field(
        default=None, repr=False, compare=False
    )

    def resolve_ref(self, ref: typing.Any) -> str | None:
        """Resolve an agent reference string or dict to a directory name."""
        if self._resolve_ref is None:
            self._resolve_ref = _build_agent_ref_resolver(
                set(self.agent_dirs.keys()), self.agent_configs
            )
        return self._resolve_ref(ref)


def _canonicalize_cycle(
    core: list[str], root_agent_dir: str | None
) -> list[str]:
    """Rotate a cycle to start at ``root_agent_dir`` or its min node."""
    pivot = (
        root_agent_dir
        if root_agent_dir and root_agent_dir in core
        else min(core)
    )
    rot = core.index(pivot)
    return [*core[rot:], *core[:rot], pivot]


def _dfs_cycles_from(
    start: str,
    adjacency: dict[str, list[str]],
    color: dict[str, int],
    seen: set[tuple[str, ...]],
    cycles: list[list[str]],
    root_agent_dir: str | None,
    max_cycles: int,
) -> None:
    """Run iterative 3-color DFS from ``start``, appending unique cycles."""
    color[start] = 1
    path: list[str] = [start]
    pos_in_path: dict[str, int] = {start: 0}
    stack: list[tuple[str, int]] = [(start, 0)]

    while stack and len(cycles) < max_cycles:
        node, idx = stack[-1]
        nbrs = adjacency.get(node, ())
        if idx >= len(nbrs):
            stack.pop()
            path.pop()
            pos_in_path.pop(node, None)
            color[node] = 2
            continue
        stack[-1] = (node, idx + 1)
        nxt = nbrs[idx]
        if nxt not in adjacency:
            continue
        nxt_color = color.get(nxt, 0)
        if nxt_color == 0:
            color[nxt] = 1
            pos_in_path[nxt] = len(path)
            path.append(nxt)
            stack.append((nxt, 0))
        elif nxt_color == 1:
            full = _canonicalize_cycle(path[pos_in_path[nxt] :], root_agent_dir)
            key = tuple(full)
            if key not in seen:
                seen.add(key)
                cycles.append(full)


def _find_cycles(
    adjacency: dict[str, list[str]],
    root_agent_dir: str | None = None,
    max_cycles: int = _MAX_AGENT_CYCLES,
) -> list[list[str]]:
    """Detect cycles via iterative 3-color DFS (WHITE=0, GRAY=1, BLACK=2)."""
    color: dict[str, int] = {}
    seen: set[tuple[str, ...]] = set()
    cycles: list[list[str]] = []

    order = sorted(adjacency)
    if root_agent_dir in adjacency:
        order = [root_agent_dir, *(n for n in order if n != root_agent_dir)]

    for start in order:
        if color.get(start, 0) == 0 and len(cycles) < max_cycles:
            _dfs_cycles_from(
                start,
                adjacency,
                color,
                seen,
                cycles,
                root_agent_dir,
                max_cycles,
            )

    cycles.sort()
    return cycles


def _discover_agent_entries(
    app_root: Path,
) -> tuple[
    dict[str, Path],
    dict[str, dict[str, typing.Any]],
    dict[str, Path],
    dict[str, str],
]:
    """Load agent dirs, config paths, parsed configs, and displayNames."""
    agent_dirs: dict[str, Path] = {}
    agent_configs: dict[str, dict[str, typing.Any]] = {}
    agent_config_paths: dict[str, Path] = {}
    agent_display_names: dict[str, str] = {}

    for entry in _iter_subdirs(app_root / "agents"):
        agent_dirs[entry.name] = entry
        cfg_path = _find_dir_config(entry)
        if cfg_path is None:
            continue
        agent_config_paths[entry.name] = cfg_path
        cfg = _load_config_dict(cfg_path)
        if cfg is None:
            continue
        agent_configs[entry.name] = cfg
        disp = get_field(cfg, FIELD_DISPLAY_NAME)
        if isinstance(disp, str) and disp.strip():
            agent_display_names[entry.name] = disp.strip()
    return agent_dirs, agent_configs, agent_config_paths, agent_display_names


def _build_agent_adjacency(
    agent_dirs: dict[str, Path],
    agent_configs: dict[str, dict[str, typing.Any]],
    resolve_ref: typing.Callable[[typing.Any], str | None],
) -> dict[str, list[str]]:
    """Build deduplicated child-agent adjacency lists from agent configs."""
    adjacency: dict[str, list[str]] = {name: [] for name in sorted(agent_dirs)}
    for agent_name in sorted(agent_dirs):
        cfg = agent_configs.get(agent_name)
        if not isinstance(cfg, dict):
            continue
        raw_children = get_field(cfg, FIELD_CHILD_AGENTS)
        if not isinstance(raw_children, list):
            continue
        seen_children: set[str] = set()
        for child_ref in raw_children:
            resolved = resolve_ref(child_ref)
            if resolved is not None and resolved not in seen_children:
                seen_children.add(resolved)
                adjacency[agent_name].append(resolved)
    return adjacency


def _compute_reachable_agents(
    root_agent_dir: str | None, adjacency: dict[str, list[str]]
) -> set[str]:
    """Return all agent directory names reachable from ``root_agent_dir``."""
    if root_agent_dir is None:
        return set()
    reachable: set[str] = {root_agent_dir}
    queue: deque[str] = deque([root_agent_dir])
    while queue:
        curr = queue.popleft()
        for nxt in adjacency.get(curr, ()):
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)
    return reachable


def resolve_agent_graph(app_root: Path) -> AgentGraph:
    """Resolve app config, agent directories, reachability, and cycles."""
    app_config_path, app_config = _load_app_config(app_root)
    return _resolve_agent_graph_with_app_config(
        app_root, app_config_path, app_config
    )


def _resolve_agent_graph_with_app_config(
    app_root: Path,
    app_config_path: Path | None,
    app_config: dict[str, typing.Any] | None,
) -> AgentGraph:
    """Build an ``AgentGraph`` given an already-loaded app config."""
    agent_dirs, agent_configs, agent_config_paths, agent_display_names = (
        _discover_agent_entries(app_root)
    )
    resolve_ref = _build_agent_ref_resolver(
        set(agent_dirs.keys()), agent_configs
    )

    root_agent_ref: str | None = None
    root_agent_dir: str | None = None
    if isinstance(app_config, dict):
        raw_root = get_field(app_config, FIELD_ROOT_AGENT)
        if isinstance(raw_root, str) and raw_root.strip():
            root_agent_ref = raw_root.strip()
            root_agent_dir = resolve_ref(root_agent_ref)

    adjacency = _build_agent_adjacency(agent_dirs, agent_configs, resolve_ref)
    reachable = _compute_reachable_agents(root_agent_dir, adjacency)
    cycles = _find_cycles(adjacency, root_agent_dir=root_agent_dir)

    return AgentGraph(
        app_config=app_config,
        app_config_path=app_config_path,
        root_agent_ref=root_agent_ref,
        root_agent_dir=root_agent_dir,
        agent_dirs=agent_dirs,
        agent_configs=agent_configs,
        agent_config_paths=agent_config_paths,
        agent_display_names=agent_display_names,
        adjacency=adjacency,
        reachable=reachable,
        cycles=cycles,
        _resolve_ref=resolve_ref,
    )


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


# ── OpenAPI, Toolset & Deployment Discovery ──────────────────────────────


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
    """Parse tool names from an OpenAPI toolset schema YAML file."""
    try:
        schema = yaml.safe_load(schema_file.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return []
    if not isinstance(schema, dict):
        return []
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return []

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
            if op_id and (not allowed_tool_ids or op_id in allowed_tool_ids):
                tools.append(f"{toolset_name}_{op_id}")
    return tools


def get_toolset_tools(
    app_root: Path,
    toolset_name: str,
    allowed_tool_ids: list[str] | None = None,
) -> ToolsetResolution:
    """Parse toolset config and resolve its validation behavior and tools."""
    # Explicitly empty allowed_tool_ids means NO tools are assigned.
    if allowed_tool_ids is not None and not allowed_tool_ids:
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    toolset_dir = app_root / "toolsets" / toolset_name
    json_file = toolset_dir / f"{toolset_name}.json"
    if not json_file.exists():
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    try:
        config = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)
    if not isinstance(config, dict):
        return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)

    if any(k in config for k in FIELD_OPEN_API_TOOLSET):
        schema_file = toolset_dir / "open_api_toolset" / "open_api_schema.yaml"
        if not schema_file.exists():
            return ToolsetResolution(behavior=ToolsetValidationBehavior.STRICT)
        tools = _parse_openapi_toolset_tools(
            schema_file, toolset_name, allowed_tool_ids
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
        _load_config_dict(res.report_path)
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
    for ext in (".yaml", ".yml"):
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


def discover_openapi_schema_paths(
    app_root: Path,
) -> list[tuple[str, str, Path]]:
    """Discover OpenAPI schemas as ``(kind, resource_key, schema_path)``."""
    return _collect_openapi_schema_paths_for_resources(
        app_root,
        {
            "tools": discover_local_resources(app_root, "tools"),
            "toolsets": discover_local_resources(app_root, "toolsets"),
        },
    )


def discover_deployment_files(
    app_root: Path | None,
    context: typing.Any = None,
) -> list[Path]:
    """Return sorted ``deployments/*.yaml`` and ``*.yml`` skipping symlinks.

    Only scans ``app_root / "deployments"`` (falling back to
    ``context.app_root`` or ``context.app_dir`` only when ``app_root`` is
    ``None``) so sibling apps in a multi-app repo cannot leak deployments.
    """
    resolved_root = app_root
    if resolved_root is None and context is not None:
        resolved_root = context.app_root or context.app_dir
    if resolved_root is None:
        return []
    deps_dir = resolved_root / "deployments"
    if deps_dir.is_symlink() or not deps_dir.is_dir():
        return []
    return sorted(
        {
            f
            for ext in ("*.yaml", "*.yml")
            for f in deps_dir.glob(ext)
            if f.is_file() and not f.is_symlink() and not f.name.startswith(".")
        }
    )


# ── Voice-App Detection ──────────────────────────────────────────────────


def _classify_modality(raw: typing.Any) -> bool | None:
    """Return True for voice modality, False for CHAT_ONLY, else None."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        if raw in _VOICE_MODALITY_INTS:
            return True
        if raw in _NON_VOICE_MODALITY_INTS:
            return False
        return None
    if isinstance(raw, str):
        norm = raw.strip().upper()
        if norm in VOICE_MODALITIES:
            return True
        if norm in NON_VOICE_MODALITIES:
            return False
    return None


def _channel_profile_modality(cp: dict[str, typing.Any]) -> bool | None:
    """Classify modality from ``channelProfile`` or its ``webWidgetConfig``."""
    direct = _classify_modality(cp.get("modality"))
    if direct is not None:
        return direct
    for ww_key in _FIELD_WEB_WIDGET_CONFIG:
        ww = cp.get(ww_key)
        if isinstance(ww, dict):
            nested = _classify_modality(ww.get("modality"))
            if nested is not None:
                return nested
    return None


def _deployment_modality(data: dict[str, typing.Any]) -> bool | None:
    """Classify explicit modality declared in a deployment manifest dict."""
    top = _classify_modality(data.get("modality"))
    if top is not None:
        return top
    for cp_key in _FIELD_CHANNEL_PROFILE:
        cp = data.get(cp_key)
        if isinstance(cp, dict):
            cp_mod = _channel_profile_modality(cp)
            if cp_mod is not None:
                return cp_mod
    return None


def _deployment_channel_candidates(
    data: dict[str, typing.Any],
) -> list[str]:
    """Extract non-empty channel strings from a deployment manifest dict."""
    raw_values: list[object] = [data.get("channel")]
    for cp_key in _FIELD_CHANNEL_PROFILE:
        cp = data.get(cp_key)
        if isinstance(cp, dict):
            raw_values.extend(cp.get(k) for k in _FIELD_CHANNEL_TYPE)
    return [v.strip() for v in raw_values if isinstance(v, str) and v.strip()]


def _check_deployment_files_voice(deployment_files: list[Path]) -> bool | None:
    """Return True/False if any deployment declares modality/channel."""
    saw_signal = False
    for dep_file in deployment_files:
        data = _load_config_dict(dep_file)
        if data is None:
            continue
        modality_voice = _deployment_modality(data)
        if modality_voice is not None:
            saw_signal = True
            if modality_voice:
                return True
            continue
        for ch in _deployment_channel_candidates(data):
            saw_signal = True
            if ch.upper() in VOICE_CHANNEL_TYPES:
                return True
    return False if saw_signal else None


def _app_channel_is_voice(app_cfg: dict[str, typing.Any] | None) -> bool | None:
    """Return True/False if ``defaultChannelProfile`` declares voice/text."""
    if not isinstance(app_cfg, dict):
        return None
    cp = get_field(app_cfg, _FIELD_DEFAULT_CHANNEL_PROFILE)
    if not isinstance(cp, dict):
        return None
    modality_voice = _channel_profile_modality(cp)
    if modality_voice is not None:
        return modality_voice
    ch = get_field(cp, _FIELD_CHANNEL_TYPE)
    if isinstance(ch, str) and ch.strip():
        return ch.strip().upper() in VOICE_CHANNEL_TYPES
    return None


def _app_model_is_voice(
    model: str | None,
    agent_models: dict[str, str] | None,
    app_cfg: dict[str, typing.Any] | None,
) -> bool:
    """Return True if the app or any agent configures a known voice model."""
    candidates: list[str] = []
    if isinstance(model, str) and model.strip():
        candidates.append(model)
    elif isinstance(app_cfg, dict):
        ms = get_field(app_cfg, FIELD_MODEL_SETTINGS)
        if isinstance(ms, dict) and isinstance(ms.get("model"), str):
            candidates.append(ms["model"])
    if isinstance(agent_models, dict):
        candidates.extend(
            m for m in agent_models.values() if isinstance(m, str)
        )
    return any(m.strip().lower() in _VOICE_MODELS_LOWER for m in candidates)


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
            self._app_config_pair = _load_app_config(self.app_root)
            self._app_config_loaded = True
        return self._app_config_pair

    @property
    def agent_graph(self) -> AgentGraph:
        """Cached ``AgentGraph`` for this workspace."""
        if self._agent_graph is None:
            cfg_path, cfg_data = self.app_config
            self._agent_graph = _resolve_agent_graph_with_app_config(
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
            self._deployment_voice = _check_deployment_files_voice(
                self.deployment_files
            )
            self._deployment_voice_loaded = True
        return self._deployment_voice

    @property
    def app_channel_voice(self) -> bool | None:
        """Cached voice classification from ``app.{json,yaml,yml}`` channel."""
        if not self._app_channel_voice_loaded:
            _, app_cfg = self.app_config
            self._app_channel_voice = _app_channel_is_voice(app_cfg)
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
        return _app_model_is_voice(model, agent_models, app_cfg)


def is_voice_app(context: typing.Any) -> bool:
    """Return True if deployment manifests, channel profile, or model is voice.

    Precedence:
    1. ``deployments/*.{yaml,yml}`` explicit ``modality`` (``VOICE_ONLY``,
       ``CHAT_AND_VOICE``, ``CHAT_VOICE_AND_VIDEO`` -> True; ``CHAT_ONLY`` ->
       False), falling back to ``channel``/``channelType`` when unset.
    2. ``app.{json,yaml,yml}`` ``defaultChannelProfile`` ``modality`` (direct
       or ``webWidgetConfig.modality``), falling back to ``channelType``.
    3. App or agent model (``context.model``, ``modelSettings.model``, or
       ``context.agent_models``) matching a known voice model
       (``VOICE_MODELS``).
    4. ``False`` otherwise (bare ``audioProcessingConfig`` is not treated as
       a voice signal because CES defaults include it on text/web apps).
    """
    ws = getattr(context, "workspace", None)
    if ws is not None:
        return ws.is_voice_app(
            model=getattr(context, "model", None),
            agent_models=getattr(context, "agent_models", None),
        )
    app_root = getattr(context, "app_root", None) or getattr(
        context, "app_dir", None
    )
    if app_root is None:
        return _app_model_is_voice(
            getattr(context, "model", None),
            getattr(context, "agent_models", None),
            None,
        )
    return AppWorkspace(app_root).is_voice_app(
        model=getattr(context, "model", None),
        agent_models=getattr(context, "agent_models", None),
    )
