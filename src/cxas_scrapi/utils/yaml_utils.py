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

"""Shared YAML parsing (YAML 1.2 boolean rules) and confined-path helpers."""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping

# Supported CES config file extensions and app filenames (in precedence order).
CONFIG_EXTENSIONS: tuple[str, ...] = (".json", ".yaml", ".yml")
YAML_EXTENSIONS: tuple[str, ...] = (".yaml", ".yml")
APP_CONFIG_FILENAMES: tuple[str, ...] = tuple(
    f"app{ext}" for ext in CONFIG_EXTENSIONS
)
# Resource categories whose flat ``<category>/<name>.{json,yaml,yml}`` files may
# be referenced OpenAPI schemas rather than resources.
TOOL_AND_TOOLSET_CATEGORIES: tuple[str, ...] = ("tools", "toolsets")
# ``(camelCase, snake_case)`` spellings of config keys read via ``get_field``.
CHILD_AGENTS_KEYS: tuple[str, str] = ("childAgents", "child_agents")
DISPLAY_NAME_KEYS: tuple[str, str] = ("displayName", "display_name")
MODEL_SETTINGS_KEYS: tuple[str, str] = ("modelSettings", "model_settings")
ROOT_AGENT_KEYS: tuple[str, str] = ("rootAgent", "root_agent")
CHILD_AGENT_KEYS: tuple[str, str] = ("childAgent", "child_agent")
CHILD_AGENT_LIST_KEYS: tuple[str, str] = ("childAgents", "child_agents")
TRANSFER_RULE_KEYS: tuple[tuple[str, str], ...] = (
    ("transferRules", "childAgent"),
    ("transfer_rules", "child_agent"),
)
LLM_POLICY_KEYS: tuple[str, str] = ("llmPolicy", "llm_policy")
DATA_STORE_TOOL_KEYS: tuple[str, str] = ("dataStoreTool", "data_store_tool")
MODALITY_CONFIGS_KEYS: tuple[str, str] = ("modalityConfigs", "modality_configs")
REWRITER_CONFIG_KEYS: tuple[str, str] = ("rewriterConfig", "rewriter_config")
SUMMARIZATION_CONFIG_KEYS: tuple[str, str] = (
    "summarizationConfig",
    "summarization_config",
)
DATA_STORE_SUBCONFIG_KEYS: tuple[tuple[str, str], ...] = (
    REWRITER_CONFIG_KEYS,
    SUMMARIZATION_CONFIG_KEYS,
)
TOOL_NAME_CONTAINERS: tuple[str, ...] = (
    "openApiTool",
    "open_api_tool",
    "connectorTool",
    "connector_tool",
    "mcpTool",
    "mcp_tool",
    "dataStoreTool",
    "data_store_tool",
    "fileSearchTool",
    "file_search_tool",
    "remoteAgentTool",
    "remote_agent_tool",
    "applicationIntegrationTool",
    "application_integration_tool",
    "enterpriseAgentTool",
    "enterprise_agent_tool",
    "googleSearchTool",
    "google_search_tool",
    "pythonFunction",
    "python_function",
    "clientFunction",
    "client_function",
    "widgetTool",
    "widget_tool",
    "agentTool",
    "agent_tool",
    "systemTool",
    "system_tool",
)
TOOLSET_NAME_CONTAINERS: tuple[str, ...] = (
    "openApiToolset",
    "open_api_toolset",
    "connectorToolset",
    "connector_toolset",
    "mcpToolset",
    "mcp_toolset",
)

_YAML12_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_NON_FILE_URL_SCHEME_RE = re.compile(
    r"^(?:(?!file:)[A-Za-z][A-Za-z0-9+.-]+://|data:)",
    re.IGNORECASE,
)
ENV_VAR_PLACEHOLDER = "$env_var"
# Everything that can go wrong reading/parsing a JSON or YAML config file.
_CONFIG_IO_ERRORS = (
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    yaml.YAMLError,
)


def is_escaping_path_ref(ref: str) -> bool:
    """Return True for absolute, drive-qualified, or ``file:`` path refs."""
    norm = ref.replace("\\", "/")
    return (
        Path(ref).is_absolute()
        or norm.startswith("/")
        or bool(_WINDOWS_DRIVE_RE.match(ref))
        or norm.lower().startswith("file:")
    )


def parse_openapi_schema_file_ref(val: Any) -> str | None:
    """Return a cleaned OpenAPI schema file path ref, or ``None`` for
    non-strings, inline specs, URLs, or ``$env_var`` placeholders."""
    if not isinstance(val, str) or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val
    ):
        return None
    stripped = val.strip()
    if (
        not stripped
        or ENV_VAR_PLACEHOLDER in stripped
        or stripped.startswith(("{", "["))
        or _NON_FILE_URL_SCHEME_RE.match(stripped)
    ):
        return None
    return stripped


def get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first non-``None`` value of ``keys`` in ``mapping``."""
    return next((mapping[k] for k in keys if mapping.get(k) is not None), None)


def load_yaml_12(text: str, *, unique_keys: bool = False) -> Any:
    """Parse YAML ``text`` using PyYAML SafeLoader with YAML 1.2 boolean rules.

    Overrides only PyYAML's YAML 1.1 implicit boolean resolver (so only
    ``true``/``false`` resolve to ``bool``, not ``yes``/``no``/``on``/``off``)
    while retaining the rest of PyYAML's ``SafeLoader`` behavior; this is not
    a full YAML 1.2 spec parser.
    """
    loader = UniqueKeyYaml12SafeLoader if unique_keys else Yaml12SafeLoader
    return yaml.load(text, Loader=loader)


def load_config_text(path: Path | str, text: str) -> Any:
    """Parse ``text`` as YAML 1.2 for ``.yaml``/``.yml`` paths, else JSON."""
    if Path(path).suffix.lower() in YAML_EXTENSIONS:
        return load_yaml_12(text)
    return json.loads(text)


def load_config_dict(
    path: Path,
    text: str | None = None,
    *,
    empty_yaml_is_dict: bool = False,
) -> dict[str, Any] | None:
    """Load a JSON/YAML config file (or pre-read ``text``) as a dict.

    Returns ``None`` when the file is unreadable, unparsable, or not a
    mapping. Uses YAML 1.2 boolean rules so unquoted values like
    ``openApiSchema: NO`` stay strings.
    """
    try:
        raw = path.read_text(encoding="utf-8") if text is None else text
        data = load_config_text(path, raw)
    except _CONFIG_IO_ERRORS:
        return None
    if (
        empty_yaml_is_dict
        and data is None
        and path.suffix.lower() in YAML_EXTENSIONS
    ):
        return {}
    return data if isinstance(data, dict) else None


def _find_child_manifest(child: Path) -> tuple[str, Path] | None:
    if child.name.startswith("."):
        return None
    if child.is_dir():
        matches = [
            entry
            for entry in child.iterdir()
            if entry.is_file()
            and entry.stem == child.name
            and entry.suffix.lower() in CONFIG_EXTENSIONS
        ]
        if not matches:
            return None
        best = min(
            matches,
            key=lambda p: (
                CONFIG_EXTENSIONS.index(p.suffix.lower()),
                p.suffix != p.suffix.lower(),
                p.name,
            ),
        )
        return (child.name, best)
    if (
        child.is_file()
        and child.suffix.lower() in CONFIG_EXTENSIONS
        and child.stem
    ):
        return (child.stem, child)
    return None


def iter_category_manifests(
    app_dir: Path, category: str
) -> list[tuple[str, Path]]:
    """Return ``(entry_stem, manifest_path)`` under ``<app_dir>/<category>``."""
    cat_dir = app_dir / category
    if not cat_dir.is_dir():
        return []
    manifests: list[tuple[str, Path]] = []
    for child in sorted(cat_dir.iterdir()):
        found = _find_child_manifest(child)
        if found is not None:
            manifests.append(found)
    return manifests


class ConfinedPathError(ValueError):
    """``raw_rel`` cannot be safely resolved inside its app root.

    ``errno`` carries the underlying OS error code when one caused the
    failure (for example ``ENAMETOOLONG``), else ``None``.
    """

    def __init__(self, message: str, *, errno: int | None = None) -> None:
        super().__init__(message)
        self.errno = errno


def _check_confined_symlink(
    path: Path, resolved_root: Path, raw_rel: str, ctx: str
) -> Path:
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ConfinedPathError(
            f"Invalid symlink in referenced path '{raw_rel}'{ctx} "
            "(broken or loop).",
            errno=getattr(exc, "errno", None),
        ) from exc
    if not target.is_relative_to(resolved_root):
        raise ConfinedPathError(
            f"Symlink in referenced path '{raw_rel}'{ctx} "
            "escapes app directory."
        )
    return target


def _parse_confined_rel_parts(raw_rel: str, ctx: str) -> tuple[str, ...]:
    normalized = raw_rel.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        not normalized
        or "\x00" in raw_rel
        or is_escaping_path_ref(raw_rel)
        or ".." in posix.parts
    ):
        raise ConfinedPathError(
            f"Referenced path '{raw_rel}'{ctx} escapes app directory."
        )
    return tuple(part for part in posix.parts if part not in ("", "."))


def _unresolvable(raw_rel: str, ctx: str, exc: Exception) -> ConfinedPathError:
    return ConfinedPathError(
        f"Referenced path '{raw_rel}'{ctx} could not be resolved: {exc}",
        errno=getattr(exc, "errno", None),
    )


def _resolve_or_raise(path: Path, raw_rel: str, ctx: str) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise _unresolvable(raw_rel, ctx, exc) from exc


def _is_symlink_or_raise(path: Path, raw_rel: str, ctx: str) -> bool:
    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise _unresolvable(raw_rel, ctx, exc) from exc


def resolve_confined_path(root: Path, raw_rel: str, *, label: str = "") -> Path:
    """Resolve ``raw_rel`` within ``root``, rejecting traversal and bad links.

    Allows symlinks whose fully resolved targets stay inside ``root`` and
    rejects broken symlinks, symlink loops, and symlinks escaping ``root``.
    Raises :class:`ConfinedPathError` (a ``ValueError``).
    """
    ctx = f" in '{label}'" if label else ""
    parts = _parse_confined_rel_parts(raw_rel, ctx)
    resolved_root = _resolve_or_raise(root, raw_rel, ctx)
    try:
        resolved_root.stat()
    except OSError as exc:
        # A missing root is tolerated unless it is a broken/looping symlink.
        if not isinstance(exc, FileNotFoundError) or _is_symlink_or_raise(
            root, raw_rel, ctx
        ):
            raise _unresolvable(raw_rel, ctx, exc) from exc
    cur = resolved_root
    for part in parts:
        cur = cur / part
        if _is_symlink_or_raise(cur, raw_rel, ctx):
            _check_confined_symlink(cur, resolved_root, raw_rel, ctx)
    resolved = _resolve_or_raise(cur, raw_rel, ctx)
    if not resolved.is_relative_to(resolved_root):
        raise ConfinedPathError(
            f"Referenced path '{raw_rel}'{ctx} escapes app directory."
        )
    return cur


def assert_no_symlink_in_path(path: Path, root: Path, *, label: str) -> None:
    """Reject symlinks along ``path`` up to ``root`` and escapes."""
    resolved_root = root.resolve()
    curr = path
    while True:
        if curr.is_symlink():
            raise ValueError(f"Symlinks are not permitted in {label}: {curr}")
        if curr in (root, resolved_root, curr.parent):
            break
        curr = curr.parent
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise ValueError(f"Path escapes {label} ({resolved_root}): {path}")


class Yaml12SafeLoader(yaml.SafeLoader):
    """PyYAML SafeLoader overriding implicit booleans to YAML 1.2 rules.

    Replaces PyYAML 1.1's implicit boolean resolver so only ``true``/``false``
    variants resolve to ``bool`` (preventing coercion of values such as country
    code ``NO`` or ``ON`` / ``OFF`` / ``YES``), while keeping the rest of
    PyYAML's ``SafeLoader`` behavior (not a full YAML 1.2 spec parser).
    """


Yaml12SafeLoader.yaml_implicit_resolvers = {
    ch: [
        (tag, pattern)
        for tag, pattern in resolvers
        if tag != "tag:yaml.org,2002:bool"
    ]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for _bool_lead in "tTfF":
    Yaml12SafeLoader.add_implicit_resolver(
        "tag:yaml.org,2002:bool", _YAML12_BOOL_RE, [_bool_lead]
    )


class UniqueKeyYaml12SafeLoader(Yaml12SafeLoader):
    """``Yaml12SafeLoader`` subclass rejecting duplicate explicit mapping keys.

    Inherits the YAML 1.2 boolean override on top of PyYAML's ``SafeLoader``
    (not a full YAML 1.2 spec parser). Allows standard ``<<: *anchor``
    merge-key overrides and nested anchors while failing fast on explicit
    duplicate keys (including inside inline merge targets).
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._checked_nodes: set[int] = set()

    def _check_merge_target(self, val_node: yaml.Node, *, deep: bool) -> None:
        if isinstance(val_node, yaml.MappingNode):
            self._check_mapping_node(val_node, deep=deep)
        elif isinstance(val_node, yaml.SequenceNode):
            for sub_node in val_node.value:
                if isinstance(sub_node, yaml.MappingNode):
                    self._check_mapping_node(sub_node, deep=deep)

    def _check_mapping_node(
        self, node: yaml.MappingNode, *, deep: bool
    ) -> None:
        node_id = id(node)
        if node_id in self._checked_nodes:
            return
        self._checked_nodes.add(node_id)
        seen: set[Any] = set()
        for key_node, val_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                self._check_merge_target(val_node, deep=deep)
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in seen
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from exc
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    None,
                    None,
                    f"Duplicate mapping key '{key}'",
                    key_node.start_mark,
                )
            seen.add(key)

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            self._check_mapping_node(node, deep=deep)
        return super().construct_mapping(node, deep=deep)
