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
from typing import TYPE_CHECKING, Any, NoReturn, TypeAlias

from cxas_scrapi.build.brand_variables import KEY_VAR_DECLS_CAMEL
from cxas_scrapi.build.resource_identity import DISPLAY_NAME_KEYS
from cxas_scrapi.build.template_engine import (
    BuildRenderer,
    matches_resource_ref,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import is_openapi_schema_document
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["check_dangling_pruned_refs"]

_AnyMapping: TypeAlias = Mapping[Any, Any]
_AnyList: TypeAlias = list[Any]

_AGENT_REF_FIELDS = frozenset(
    {
        "rootAgent",
        "root_agent",
        "entryAgent",
        "entry_agent",
        "targetAgent",
        "target_agent",
        "childAgent",
        "child_agent",
        "childAgents",
        "child_agents",
        "agent",
        "agents",
    }
)
_TOOL_REF_FIELDS = frozenset(
    {
        "tool",
        "tools",
        "toolId",
        "tool_id",
        "toolIds",
        "tool_ids",
    }
)
_REF_OBJ_ID_KEYS: tuple[str, ...] = ("name", *DISPLAY_NAME_KEYS)
_SKIPPED_TOP_DIRS = frozenset({"deployments", ".github"})
_ENV_JSON_NAME = "environment.json"
_KEY_ROOT_AGENT = "rootAgent"
_VAR_DECL_KEYS = frozenset({KEY_VAR_DECLS_CAMEL, "variable_declarations"})
_BRAND_VAR_PREFIX = "brand."


def _fail_dangling_ref(
    rel_path: Path, field_path: str, col: str, ref: str
) -> NoReturn:
    loc = field_path or "<root>"
    raise BuildError(
        f"{rel_path}: field '{loc}' references disabled {col[:-1]} '{ref}'."
    )


def _check_ref_str(
    candidate: Any,
    field_path: str,
    rel_path: Path,
    disabled: frozenset[str],
    col: str,
    app_resource_name: str | None,
) -> None:
    if isinstance(candidate, str) and matches_resource_ref(
        candidate, disabled, col, app_resource_name=app_resource_name
    ):
        _fail_dangling_ref(rel_path, field_path, col, candidate)


def _check_dict_obj_ref(
    item: _AnyMapping,
    field_path: str,
    rel_path: Path,
    disabled: frozenset[str],
    col: str,
    app_resource_name: str | None,
) -> None:
    for id_key in _REF_OBJ_ID_KEYS:
        _check_ref_str(
            item.get(id_key),
            f"{field_path}.{id_key}",
            rel_path,
            disabled,
            col,
            app_resource_name,
        )


def _check_ref_list(
    items: _AnyList,
    field_path: str,
    rel_path: Path,
    disabled: frozenset[str],
    col: str,
    app_resource_name: str | None,
) -> None:
    for idx, item in enumerate(items):
        item_path = f"{field_path}[{idx}]"
        if isinstance(item, Mapping):
            _check_dict_obj_ref(
                item, item_path, rel_path, disabled, col, app_resource_name
            )
        else:
            _check_ref_str(
                item, item_path, rel_path, disabled, col, app_resource_name
            )


def _check_ref_mapping(
    mapping: _AnyMapping,
    field_path: str,
    rel_path: Path,
    disabled: frozenset[str],
    col: str,
    app_resource_name: str | None,
) -> None:
    for dk in mapping:
        _check_ref_str(
            dk, f"{field_path}.{dk}", rel_path, disabled, col, app_resource_name
        )
    _check_dict_obj_ref(
        mapping, field_path, rel_path, disabled, col, app_resource_name
    )


def _check_ref_field_value(
    val: Any,
    field_path: str,
    rel_path: Path,
    disabled: frozenset[str],
    col: str,
    app_resource_name: str | None,
) -> None:
    match val:
        case str():
            _check_ref_str(
                val, field_path, rel_path, disabled, col, app_resource_name
            )
        case list():
            _check_ref_list(
                val, field_path, rel_path, disabled, col, app_resource_name
            )
        case Mapping():
            _check_ref_mapping(
                val, field_path, rel_path, disabled, col, app_resource_name
            )


def _ref_target_for_key(
    raw_key: Any, renderer: BuildRenderer
) -> tuple[frozenset[str], str] | None:
    if isinstance(raw_key, str):
        if raw_key in _AGENT_REF_FIELDS and renderer.disabled_agents:
            return renderer.disabled_agents, "agents"
        if raw_key in _TOOL_REF_FIELDS and renderer.disabled_tools:
            return renderer.disabled_tools, "tools"
    return None


def _check_string_node(
    value: str, field_path: str, rel_path: Path, renderer: BuildRenderer
) -> None:
    for col, disabled in (
        ("agents", renderer.disabled_agents),
        ("tools", renderer.disabled_tools),
    ):
        is_qualified = value.startswith(f"{col}/") or f"/{col}/" in value
        if is_qualified and matches_resource_ref(
            value, disabled, col, app_resource_name=renderer.app_resource_name
        ):
            _fail_dangling_ref(rel_path, field_path, col, value)


def _walk_var_decls(
    items: _AnyList,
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


def _walk_mapping_entry(
    raw_key: Any,
    val: Any,
    child_path: str,
    rel_path: Path,
    renderer: BuildRenderer,
    *,
    is_app_root: bool,
) -> None:
    if is_app_root and child_path == _KEY_ROOT_AGENT:
        return
    if is_app_root and raw_key in _VAR_DECL_KEYS and isinstance(val, list):
        _walk_var_decls(val, child_path, rel_path, renderer)
        return
    target = _ref_target_for_key(raw_key, renderer)
    if target is not None:
        disabled, col = target
        _check_ref_field_value(
            val,
            child_path,
            rel_path,
            disabled,
            col,
            renderer.app_resource_name,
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
        rel_posix == _ENV_JSON_NAME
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
