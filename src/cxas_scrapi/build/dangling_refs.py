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

"""Fail-closed dangling reference checks over rendered JSON/YAML configs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from cxas_scrapi.build.app_config import KEY_ROOT_AGENT
from cxas_scrapi.build.brand_variables import KEY_VAR_DECLS_CAMEL
from cxas_scrapi.build.context import ENV_JSON_FILENAME
from cxas_scrapi.build.resource_identity import DISPLAY_NAME_KEYS
from cxas_scrapi.build.resource_pruning import (
    CHILD_AGENT_KEYS,
    CHILD_AGENT_LIST_KEYS,
)
from cxas_scrapi.build.template_engine import (
    AGENTS_DIR,
    TOOLS_DIR,
    BuildRenderer,
    matches_resource_ref,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import is_openapi_schema_document
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["check_dangling_pruned_refs"]

_AGENT_REF_FIELDS = frozenset(
    {
        KEY_ROOT_AGENT,
        "root_agent",
        "entryAgent",
        "entry_agent",
        "targetAgent",
        "target_agent",
        *CHILD_AGENT_KEYS,
        *CHILD_AGENT_LIST_KEYS,
        "agent",
        AGENTS_DIR,
    }
)
_TOOL_REF_FIELDS = frozenset(
    {"tool", TOOLS_DIR, "sourceToolName", "source_tool_name"}
)
_REF_OBJ_ID_KEYS: tuple[str, ...] = ("name", *DISPLAY_NAME_KEYS)
_SKIPPED_TOP_DIRS = frozenset({"deployments", ".github"})
_VAR_DECL_KEYS = frozenset({KEY_VAR_DECLS_CAMEL, "variable_declarations"})
_MCP_TOOLSET_KEYS = frozenset({"mcpToolset", "mcp_toolset"})
_TOOL_OVERRIDES_KEYS = frozenset({"toolOverrides", "tool_overrides"})
_BRAND_VAR_PREFIX = "brand."


def _fail_dangling_ref(
    rel_path: Path, field_path: str, col: str, ref: str
) -> NoReturn:
    loc = field_path or "<root>"
    raise BuildError(
        f"{rel_path}: field '{loc}' references disabled {col[:-1]} '{ref}'."
    )


@dataclass(frozen=True)
class _RefChecker:
    rel_path: Path
    disabled: frozenset[str]
    collection: str
    app_resource_name: str | None

    def _check_str(self, candidate: Any, field_path: str) -> None:
        if isinstance(candidate, str) and matches_resource_ref(
            candidate,
            self.disabled,
            self.collection,
            app_resource_name=self.app_resource_name,
        ):
            _fail_dangling_ref(
                self.rel_path, field_path, self.collection, candidate
            )

    def _check_obj(self, item: Mapping[Any, Any], field_path: str) -> None:
        for id_key in _REF_OBJ_ID_KEYS:
            self._check_str(item.get(id_key), f"{field_path}.{id_key}")

    def _check_list_item(self, item: Any, item_path: str) -> None:
        if isinstance(item, Mapping):
            self._check_obj(item, item_path)
        else:
            self._check_str(item, item_path)

    def check(self, val: Any, field_path: str) -> None:
        match val:
            case str():
                self._check_str(val, field_path)
            case list():
                for idx, item in enumerate(val):
                    self._check_list_item(item, f"{field_path}[{idx}]")
            case Mapping():
                for dk in val:
                    self._check_str(dk, f"{field_path}.{dk}")
                self._check_obj(val, field_path)


def _ref_target_for_key(
    raw_key: Any, renderer: BuildRenderer
) -> tuple[frozenset[str], str] | None:
    if isinstance(raw_key, str):
        if raw_key in _AGENT_REF_FIELDS and renderer.disabled_agents:
            return renderer.disabled_agents, AGENTS_DIR
        if raw_key in _TOOL_REF_FIELDS and renderer.disabled_tools:
            return renderer.disabled_tools, TOOLS_DIR
    return None


def _check_string_node(
    value: str, field_path: str, rel_path: Path, renderer: BuildRenderer
) -> None:
    for col, disabled in (
        (AGENTS_DIR, renderer.disabled_agents),
        (TOOLS_DIR, renderer.disabled_tools),
    ):
        is_qualified = value.startswith(f"{col}/") or f"/{col}/" in value
        if is_qualified and matches_resource_ref(
            value, disabled, col, app_resource_name=renderer.app_resource_name
        ):
            _fail_dangling_ref(rel_path, field_path, col, value)


def _walk_var_decls(
    items: list[Any],
    child_path: str,
    rel_path: Path,
    renderer: BuildRenderer,
) -> None:
    for idx, item in enumerate(items):
        is_brand = (
            isinstance(item, Mapping)
            and isinstance(name := item.get("name"), str)
            and name.startswith(_BRAND_VAR_PREFIX)
        )
        if not is_brand:
            _walk_node(
                item,
                f"{child_path}[{idx}]",
                rel_path,
                renderer,
                is_app_root=False,
            )


def _walk_mcp_override_item(
    item: Any, item_path: str, rel_path: Path, renderer: BuildRenderer
) -> None:
    if not isinstance(item, Mapping):
        _walk_node(item, item_path, rel_path, renderer, is_app_root=False)
        return
    # McpToolOverride.tool names a remote MCP server tool, not a local
    # tools/ resource.
    for raw_k, val in item.items():
        if raw_k != "tool":
            _walk_mapping_entry(
                raw_k,
                val,
                f"{item_path}.{raw_k}",
                rel_path,
                renderer,
                is_app_root=False,
            )


def _walk_mcp_toolset(
    mapping: Mapping[Any, Any],
    child_path: str,
    rel_path: Path,
    renderer: BuildRenderer,
) -> None:
    for sub_k, sub_v in mapping.items():
        sub_path = f"{child_path}.{sub_k}"
        if sub_k in _TOOL_OVERRIDES_KEYS and isinstance(sub_v, list):
            for idx, item in enumerate(sub_v):
                _walk_mcp_override_item(
                    item, f"{sub_path}[{idx}]", rel_path, renderer
                )
        else:
            _walk_mapping_entry(
                sub_k, sub_v, sub_path, rel_path, renderer, is_app_root=False
            )


def _walk_mapping_entry(
    raw_key: Any,
    val: Any,
    child_path: str,
    rel_path: Path,
    renderer: BuildRenderer,
    *,
    is_app_root: bool,
) -> None:
    if is_app_root and child_path == KEY_ROOT_AGENT:
        return
    if is_app_root and raw_key in _VAR_DECL_KEYS and isinstance(val, list):
        _walk_var_decls(val, child_path, rel_path, renderer)
        return
    if raw_key in _MCP_TOOLSET_KEYS and isinstance(val, Mapping):
        _walk_mcp_toolset(val, child_path, rel_path, renderer)
        return
    target = _ref_target_for_key(raw_key, renderer)
    if target is not None:
        disabled, col = target
        _RefChecker(rel_path, disabled, col, renderer.app_resource_name).check(
            val, child_path
        )
    _walk_node(val, child_path, rel_path, renderer, is_app_root=False)


def _walk_node(
    node: Any,
    field_path: str,
    rel_path: Path,
    renderer: BuildRenderer,
    *,
    is_app_root: bool,
) -> None:
    match node:
        case Mapping():
            for raw_key, val in node.items():
                key_str = str(raw_key)
                child_path = (
                    f"{field_path}.{key_str}" if field_path else key_str
                )
                _walk_mapping_entry(
                    raw_key,
                    val,
                    child_path,
                    rel_path,
                    renderer,
                    is_app_root=is_app_root,
                )
        case list():
            for idx, item in enumerate(node):
                _walk_node(
                    item,
                    f"{field_path}[{idx}]",
                    rel_path,
                    renderer,
                    is_app_root=False,
                )
        case str():
            _check_string_node(node, field_path, rel_path, renderer)


def check_dangling_pruned_refs(
    data: Any, rel_path: Path, renderer: BuildRenderer
) -> None:
    """Fail closed if rendered JSON/YAML data still references pruned items."""
    if not (renderer.disabled_agents or renderer.disabled_tools):
        return
    rel_posix = rel_path.as_posix()
    if (
        rel_posix == ENV_JSON_FILENAME
        or (rel_path.parts and rel_path.parts[0] in _SKIPPED_TOP_DIRS)
        or is_openapi_schema_document(data)
    ):
        return
    _walk_node(
        data,
        "",
        rel_path,
        renderer,
        is_app_root=rel_posix in APP_CONFIG_FILENAMES,
    )
