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

"""Agent reference resolution and hierarchy graph construction for CXAS apps."""

from __future__ import annotations

import re
import typing
from collections import deque
from dataclasses import dataclass, field

from cxas_scrapi.utils.config_io import (
    FIELD_CHILD_AGENTS,
    FIELD_DISPLAY_NAME,
    FIELD_ROOT_AGENT,
    find_dir_config,
    get_field,
    iter_subdirs,
    load_config_dict,
)

if typing.TYPE_CHECKING:
    from pathlib import Path

_MAX_AGENT_CYCLES: int = 100
_CES_AGENT_REF_RE = re.compile(
    r"^(?:projects/[^/]+/locations/[^/]+/apps/[^/]+/)?agents/([^/]+)$"
)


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


def extract_dict_agent_refs(ref: dict[str, typing.Any]) -> list[str]:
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


def build_agent_ref_resolver(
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
            for cand in extract_dict_agent_refs(ref):
                resolved = _resolve_agent_ref_str(cand, index)
                if resolved is not None:
                    return resolved
            return None
        if not isinstance(ref, str) or not ref.strip():
            return None
        return _resolve_agent_ref_str(ref.strip(), index)

    return _resolve


def _empty_ref_resolver(_ref: typing.Any) -> str | None:
    return None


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
    _resolve_ref: typing.Callable[[typing.Any], str | None] = field(
        default=_empty_ref_resolver, repr=False, compare=False
    )

    def resolve_ref(self, ref: typing.Any) -> str | None:
        """Resolve an agent reference string or dict to a directory name."""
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

    for entry in iter_subdirs(app_root / "agents"):
        agent_dirs[entry.name] = entry
        cfg_path = find_dir_config(entry)
        if cfg_path is None:
            continue
        agent_config_paths[entry.name] = cfg_path
        cfg = load_config_dict(cfg_path)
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


def build_agent_graph(
    app_root: Path,
    app_config_path: Path | None,
    app_config: dict[str, typing.Any] | None,
) -> AgentGraph:
    """Build an ``AgentGraph`` given an already-loaded app config."""
    agent_dirs, agent_configs, agent_config_paths, agent_display_names = (
        _discover_agent_entries(app_root)
    )
    resolve_ref = build_agent_ref_resolver(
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
