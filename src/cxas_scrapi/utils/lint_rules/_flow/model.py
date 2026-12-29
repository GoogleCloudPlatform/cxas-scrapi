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

"""App metadata loader, agent alias resolution, and tool discovery."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.types import parse_source_ast
from cxas_scrapi.utils.linter import find_agent_config, load_structured_config

if TYPE_CHECKING:
    import ast

CALLBACK_FIELD_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "beforeAgentCallbacks",
        "before_agent_callbacks",
        "before_agent_callbacks",
        "before_agent_callback",
    ),
    (
        "afterAgentCallbacks",
        "after_agent_callbacks",
        "after_agent_callbacks",
        "after_agent_callback",
    ),
    (
        "beforeModelCallbacks",
        "before_model_callbacks",
        "before_model_callbacks",
        "before_model_callback",
    ),
    (
        "afterModelCallbacks",
        "after_model_callbacks",
        "after_model_callbacks",
        "after_model_callback",
    ),
    (
        "beforeToolCallbacks",
        "before_tool_callbacks",
        "before_tool_callbacks",
        "before_tool_callback",
    ),
    (
        "afterToolCallbacks",
        "after_tool_callbacks",
        "after_tool_callbacks",
        "after_tool_callback",
    ),
)

CALLBACK_DIR_TO_FIELD: dict[str, str] = {
    dir_name: camel for camel, _snake, dir_name, _entry in CALLBACK_FIELD_SPECS
}
CALLBACK_ENTRY_NAMES: dict[str, str] = {
    camel: entry for camel, _snake, _dir_name, entry in CALLBACK_FIELD_SPECS
}
STATE_BUILTINS: frozenset[str] = frozenset(
    {"_session", "current_date", "session_metadata"}
)
PLATFORM_TOOLS: frozenset[str] = frozenset(
    {"end_session", "customize_response"}
)
STATELESS_TOOL_KEYS: frozenset[str] = frozenset(
    {
        "clientFunction",
        "client_function",
        "connectorTool",
        "connector_tool",
        "dataStoreTool",
        "data_store_tool",
        "fileSearchTool",
        "file_search_tool",
        "googleSearchTool",
        "google_search_tool",
        "mcpTool",
        "mcp_tool",
        "openApiTool",
        "open_api_tool",
        "systemTool",
        "system_tool",
        "widgetTool",
        "widget_tool",
    }
)


def logical_path(path: Path | str) -> str:
    """Return normalized absolute path without dereferencing symlinks.

    Preserves logical app-relative identity in symlink farms where
    distinct files may symlink to the same content-addressed blob.
    """
    return os.path.abspath(str(path))


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


@dataclass(frozen=True)
class CallbackRef:
    """Reference to an active Python callback file."""

    rel_path: str
    path: Path
    description: str = ""


@dataclass(frozen=True)
class AgentFlowInfo:
    """Agent metadata relevant to control-flow and dataflow verification."""

    name: str
    child_agents: tuple[str, ...]
    transfer_rules: tuple[dict[str, Any], ...]
    tools: tuple[str, ...]
    guardrails: tuple[str, ...]
    callbacks: dict[str, tuple[CallbackRef, ...]]


@dataclass(frozen=True)
class GuardrailFlowInfo:
    """Guardrail metadata relevant to transfer reachability."""

    rel_path: str
    enabled: bool
    transfer_agent: str


@dataclass
class AppFlowModel:
    """Loaded app structure plus per-run text/AST/tool resolution caches."""

    root_dir: Path
    root_agent: str
    app_guardrails: tuple[str, ...]
    agents: dict[str, AgentFlowInfo]
    agent_aliases: dict[str, str]
    guardrails: dict[str, GuardrailFlowInfo]
    toolsets: frozenset[str]
    default_vars: frozenset[str]
    tools: dict[str, Path] = field(default_factory=dict)
    stateless_tools: set[str] = field(default_factory=set)
    tools_scanned: bool = False
    _text_cache: dict[str, str] = field(default_factory=dict, repr=False)
    _ast_cache: dict[str, ast.Module | None] = field(
        default_factory=dict, repr=False
    )

    def read_text(self, path: Path | str) -> str:
        """Read UTF-8 text from disk using the per-app cache."""
        key = logical_path(path)
        if key not in self._text_cache:
            try:
                self._text_cache[key] = Path(key).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                self._text_cache[key] = ""
        return self._text_cache[key]

    def parse_ast(self, path: Path | str) -> ast.Module | None:
        """Parse a Python file into an AST using the per-app cache."""
        key = logical_path(path)
        if key not in self._ast_cache:
            text = self.read_text(key)
            self._ast_cache[key] = parse_source_ast(text) if text else None
        return self._ast_cache[key]


def _scan_dirs(base: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(base) as entries:
            return sorted(
                (entry for entry in entries if entry.is_dir()),
                key=lambda entry: entry.name,
            )
    except OSError:
        return []


def _tail(value: Any) -> str:
    return str(value or "").split("/")[-1]


def _load_app_config(root_dir: Path) -> dict[str, Any]:
    for filename in ("app.json", "app.yaml"):
        cfg_path = root_dir / filename
        if cfg_path.is_file():
            data = load_structured_config(cfg_path)
            if data is not None:
                return data
    return {}


def _collect_configured_callbacks(
    root_dir: Path,
    cfg: dict[str, Any],
    callbacks: dict[str, list[CallbackRef]],
    seen_paths: set[str],
    disabled_paths: set[str],
) -> None:
    """Collect active and disabled callbacks declared in an agent config."""
    for camel, snake, _dir_name, _entry in CALLBACK_FIELD_SPECS:
        raw_items = cfg.get(camel) or cfg.get(snake) or ()
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            rel_code = str(
                item.get("pythonCode") or item.get("python_code") or ""
            )
            if not rel_code or "\n" in rel_code or "\x00" in rel_code:
                continue
            code_key = logical_path(root_dir / rel_code)
            if item.get("disabled"):
                disabled_paths.add(code_key)
                continue
            if code_key in seen_paths:
                continue
            seen_paths.add(code_key)
            callbacks[camel].append(
                CallbackRef(
                    rel_path=rel_code,
                    path=Path(code_key),
                    description=str(item.get("description") or ""),
                )
            )


def _collect_disk_callbacks(
    root_dir: Path,
    agent_dir: Path,
    callbacks: dict[str, list[CallbackRef]],
    seen_paths: set[str],
    disabled_paths: set[str],
) -> None:
    """Discover conventional on-disk callback files not listed in config."""
    for camel, _snake, dir_name, _entry in CALLBACK_FIELD_SPECS:
        candidates: list[Path] = []
        cb_parent = agent_dir / dir_name
        if cb_parent.is_dir():
            candidates.extend(
                Path(child.path) / "python_code.py"
                for child in _scan_dirs(cb_parent)
            )
        candidates.extend(
            Path(child.path) / "python_code.py"
            for child in _scan_dirs(agent_dir)
            if child.name.startswith(f"{dir_name}_")
        )
        for code in candidates:
            code_key = logical_path(code)
            try:
                exists = code.is_file()
            except (OSError, ValueError):
                exists = False
            if (
                exists
                and code_key not in seen_paths
                and code_key not in disabled_paths
            ):
                seen_paths.add(code_key)
                rel = code.relative_to(root_dir).as_posix()
                callbacks[camel].append(
                    CallbackRef(rel_path=rel, path=Path(code_key))
                )


def _discover_agent_callbacks(
    root_dir: Path,
    agent_dir: Path,
    cfg: dict[str, Any],
) -> dict[str, tuple[CallbackRef, ...]]:
    """Collect active callbacks from agent config plus on-disk fallback."""
    callbacks: dict[str, list[CallbackRef]] = {
        camel: [] for camel, _snake, _dir_name, _entry in CALLBACK_FIELD_SPECS
    }
    seen_paths: set[str] = set()
    disabled_paths: set[str] = set()
    _collect_configured_callbacks(
        root_dir, cfg, callbacks, seen_paths, disabled_paths
    )
    _collect_disk_callbacks(
        root_dir, agent_dir, callbacks, seen_paths, disabled_paths
    )
    return {field_name: tuple(refs) for field_name, refs in callbacks.items()}


def _has_default_value(decl: dict[str, Any]) -> bool:
    schema = decl.get("schema")
    candidates = (decl, schema) if isinstance(schema, dict) else (decl,)
    default_keys = ("default", "defaultValue", "default_value")
    return any(any(k in obj for k in default_keys) for obj in candidates)


def _resolve_app_dir(app_root: Path) -> Path:
    """Locate the directory containing ``app.json`` or ``app.yaml``."""
    if (app_root / "app.json").is_file() or (app_root / "app.yaml").is_file():
        return app_root
    for entry in _scan_dirs(app_root):
        candidate = Path(entry.path)
        if (candidate / "app.json").is_file() or (
            candidate / "app.yaml"
        ).is_file():
            return candidate
    return app_root


def _load_agents(
    root_dir: Path,
) -> tuple[dict[str, AgentFlowInfo], dict[str, str], bool]:
    """Load all agent configs, alias map, and whether guardrails are used."""
    agents: dict[str, AgentFlowInfo] = {}
    aliases: dict[str, str] = {}
    has_agent_guardrails = False

    for entry in _scan_dirs(root_dir / "agents"):
        agent_dir = Path(entry.path)
        cfg_path = find_agent_config(agent_dir)
        agent_cfg = (
            load_structured_config(cfg_path) if cfg_path is not None else {}
        ) or {}
        canonical = _tail(agent_cfg.get("name")) or entry.name
        display_name = str(
            agent_cfg.get("displayName") or agent_cfg.get("display_name") or ""
        )
        for alias in (
            canonical,
            entry.name,
            str(agent_cfg.get("name") or ""),
            display_name,
        ):
            if alias:
                aliases.setdefault(alias, canonical)

        guardrails = tuple(map(str, _as_list(agent_cfg.get("guardrails"))))
        has_agent_guardrails = has_agent_guardrails or bool(guardrails)
        children = tuple(
            map(
                _tail,
                _as_list(
                    agent_cfg.get("childAgents")
                    or agent_cfg.get("child_agents")
                ),
            )
        )
        raw_rules = _as_list(
            agent_cfg.get("transferRules") or agent_cfg.get("transfer_rules")
        )
        rules = tuple(r for r in raw_rules if isinstance(r, dict))
        tools = tuple(map(_tail, _as_list(agent_cfg.get("tools"))))
        callbacks = _discover_agent_callbacks(root_dir, agent_dir, agent_cfg)
        agents[canonical] = AgentFlowInfo(
            name=canonical,
            child_agents=children,
            transfer_rules=rules,
            tools=tools,
            guardrails=guardrails,
            callbacks=callbacks,
        )

    return agents, aliases, has_agent_guardrails


def _load_guardrails(root_dir: Path) -> dict[str, GuardrailFlowInfo]:
    """Load guardrails keyed by display name, resource ID, or folder slug."""
    guardrails_map: dict[str, GuardrailFlowInfo] = {}
    for entry in _scan_dirs(root_dir / "guardrails"):
        cfg_path = find_agent_config(Path(entry.path))
        if cfg_path is None:
            continue
        gr_cfg = load_structured_config(cfg_path) or {}
        raw_name = str(gr_cfg.get("name") or "")
        action = gr_cfg.get("action") or {}
        transfer = (
            action.get("transferAgent") or action.get("transfer_agent") or {}
            if isinstance(action, dict)
            else {}
        )
        transfer_agent = (
            _tail(transfer.get("agent")) if isinstance(transfer, dict) else ""
        )
        info = GuardrailFlowInfo(
            rel_path=cfg_path.relative_to(root_dir).as_posix(),
            enabled=bool(gr_cfg.get("enabled", True)),
            transfer_agent=transfer_agent,
        )
        display = str(
            gr_cfg.get("displayName") or gr_cfg.get("display_name") or ""
        )
        for alias in (display, raw_name, _tail(raw_name), entry.name):
            if alias:
                guardrails_map[alias] = info
    return guardrails_map


def _load_toolsets(root_dir: Path) -> frozenset[str]:
    """Collect toolset folder names and display aliases (always stateless)."""
    toolsets: set[str] = set()
    for entry in _scan_dirs(root_dir / "toolsets"):
        toolsets.add(entry.name)
        cfg_path = find_agent_config(Path(entry.path))
        if cfg_path is None:
            continue
        ts_cfg = load_structured_config(cfg_path) or {}
        for alias in (
            ts_cfg.get("displayName"),
            ts_cfg.get("display_name"),
            _tail(ts_cfg.get("name")),
        ):
            if alias:
                toolsets.add(str(alias))
    return frozenset(toolsets)


def _load_default_vars(cfg: dict[str, Any]) -> frozenset[str]:
    """Return declared variable names that carry an explicit default value."""
    var_decls = [
        *_as_list(
            cfg.get("variableDeclarations") or cfg.get("variable_declarations")
        ),
        *_as_list(
            cfg.get("predefinedVariableDeclarations")
            or cfg.get("predefined_variable_declarations")
        ),
    ]
    return frozenset(
        str(decl["name"])
        for decl in var_decls
        if isinstance(decl, dict)
        and decl.get("name")
        and _has_default_value(decl)
    )


def load_app_flow_model(app_root: Path) -> AppFlowModel:
    """Load app, agent, guardrail, toolset, and default variable metadata."""
    root_dir = _resolve_app_dir(app_root)
    cfg = _load_app_config(root_dir)
    app_guardrails = tuple(map(str, _as_list(cfg.get("guardrails"))))
    agents, aliases, has_agent_guardrails = _load_agents(root_dir)
    guardrails = (
        _load_guardrails(root_dir)
        if (app_guardrails or has_agent_guardrails)
        else {}
    )
    return AppFlowModel(
        root_dir=root_dir,
        root_agent=_tail(cfg.get("rootAgent") or cfg.get("root_agent")),
        app_guardrails=app_guardrails,
        agents=agents,
        agent_aliases=aliases,
        guardrails=guardrails,
        toolsets=_load_toolsets(root_dir),
        default_vars=_load_default_vars(cfg),
    )


def resolve_agent(app: AppFlowModel, ref: Any) -> str:
    """Resolve an agent UUID, resource path, folder slug, or display name."""
    raw = str(ref or "")
    if not raw:
        return ""
    if raw in app.agents:
        return raw
    tail = _tail(raw)
    if tail in app.agents:
        return tail
    return app.agent_aliases.get(raw) or app.agent_aliases.get(tail) or tail


def _index_python_tool(
    app: AppFlowModel,
    folder_name: str,
    tool_cfg: dict[str, Any],
    py_path: Path,
) -> None:
    pf = tool_cfg.get("pythonFunction") or tool_cfg.get("python_function") or {}
    pf_name = pf.get("name") if isinstance(pf, dict) else None
    for alias in (
        folder_name,
        tool_cfg.get("name"),
        tool_cfg.get("displayName"),
        tool_cfg.get("display_name"),
        pf_name,
    ):
        if alias:
            app.tools.setdefault(str(alias), py_path)
            app.tools.setdefault(_tail(alias), py_path)


def _index_stateless_tool(
    app: AppFlowModel, folder_name: str, tool_cfg: dict[str, Any]
) -> None:
    has_stateless = any(k in tool_cfg for k in STATELESS_TOOL_KEYS)
    has_python = "pythonFunction" in tool_cfg or "python_function" in tool_cfg
    has_agent = "agentTool" in tool_cfg or "agent_tool" in tool_cfg
    if not (has_stateless and not has_python and not has_agent):
        return
    for alias in (
        folder_name,
        tool_cfg.get("name"),
        tool_cfg.get("displayName"),
        tool_cfg.get("display_name"),
    ):
        if alias:
            app.stateless_tools.add(str(alias))
            app.stateless_tools.add(_tail(alias))


def _scan_all_tools(app: AppFlowModel) -> None:
    if app.tools_scanned:
        return
    app.tools_scanned = True
    for entry in _scan_dirs(app.root_dir / "tools"):
        tool_dir = Path(entry.path)
        py_path = tool_dir / "python_function" / "python_code.py"
        cfg_path = find_agent_config(tool_dir)
        tool_cfg = (
            load_structured_config(cfg_path) if cfg_path is not None else {}
        ) or {}
        if py_path.is_file():
            _index_python_tool(app, entry.name, tool_cfg, py_path)
        elif cfg_path is not None:
            _index_stateless_tool(app, entry.name, tool_cfg)


def resolve_python_tool(app: AppFlowModel, name: str) -> Path | None:
    """Lazily resolve a Python tool path by folder name or config aliases."""
    if name not in app.tools:
        direct = (
            app.root_dir / "tools" / name / "python_function" / "python_code.py"
        )
        if direct.is_file():
            app.tools[name] = direct
        else:
            _scan_all_tools(app)
    return app.tools.get(name)


def is_stateless_tool(app: AppFlowModel, name: str) -> bool:
    """Return True when a tool is a platform, external, or non-Python tool."""
    if name in PLATFORM_TOOLS:
        return True
    if any(name == ts or name.startswith(f"{ts}_") for ts in app.toolsets):
        return True
    _scan_all_tools(app)
    return name in app.stateless_tools
