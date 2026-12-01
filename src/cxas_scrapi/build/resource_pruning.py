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

"""Resource identity and disabled-resource pruning for ``cxas build``."""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.template_engine import (
    _DYNAMIC_COND_KINDS,
    _TAG_RE,
    BuildError,
    _BuildRenderer,
    _matches_resource_ref,
)
from cxas_scrapi.utils.env_vars import is_openapi_schema_file
from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    UniqueKeyYaml12SafeLoader,
    Yaml12SafeLoader,
)

if TYPE_CHECKING:
    from pathlib import Path

_ILLEGAL_COND_MARKERS = ("Conditional tag", "Unbalanced", "Unknown conditional")
_IDENTITY_COND_ERR = (
    "Conditional tag kind '{}' is not allowed inside resource identity fields "
    "(displayName/name); use Channel or Profile conditionals instead."
)
_IDENTITY_KEYS = frozenset({"displayName", "display_name", "name"})
_DISPLAY_NAME_KEYS = ("displayName", "display_name")
# CES tool sub-containers whose ``name`` identifies a tool that has no
# top-level displayName (mirrors ``env_vars._TOOL_NAME_CONTAINERS``).
_TOOL_NAME_CONTAINERS = (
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
# ``systemTool.name`` names the built-in system tool being wrapped, so it is
# only used as an identity when the tool declares no displayName.
_SYSTEM_TOOL_CONTAINERS = frozenset({"systemTool", "system_tool"})
_CHILD_AGENT_LIST_KEYS = ("childAgents", "child_agents")
_TRANSFER_RULE_KEYS = (
    ("transferRules", "childAgent"),
    ("transfer_rules", "child_agent"),
)
_AGENT_PRUNE_MARKERS = (
    "tools",
    *_CHILD_AGENT_LIST_KEYS,
    *(k for k, _ in _TRANSFER_RULE_KEYS),
)


@dataclass(frozen=True)
class _ResourceIdentity:
    """Extracted identity fields for dynamic-conditional and pruning checks."""

    has_name: bool = False
    name: Any = None
    has_display_name: bool = False
    display_name: Any = None
    tool_containers: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class _InspectedResource:
    entry: Path
    cfg_path: Path | None
    matched: bool
    all_ids: set[str]
    surviving_ids: set[str]
    expected_identity: _ResourceIdentity | None


def _read_json_strict(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: invalid JSON: {exc}") from exc


def _parse_yaml_with_conditionals(
    path: Path, text: str, renderer: _BuildRenderer, *, has_tokens: bool
) -> Any:
    try:
        if has_tokens and ("{@start" in text or "{@end" in text):
            text = renderer.process_conditional_blocks(text)
        return yaml.load(text, Loader=UniqueKeyYaml12SafeLoader)
    except (yaml.YAMLError, BuildError) as exc:
        raise BuildError(f"{path}: {exc}") from exc


def _read_config_data(
    path: Path, renderer: _BuildRenderer | None = None
) -> Any:
    """Read a JSON or YAML config file, optionally evaluating conditionals."""
    if path.suffix == ".json":
        return _read_json_strict(path)
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: invalid YAML: {exc}") from exc
    if renderer is None:
        try:
            return yaml.load(text, Loader=UniqueKeyYaml12SafeLoader)
        except yaml.YAMLError as exc:
            raise BuildError(f"{path}: invalid YAML: {exc}") from exc
    has_cond = "{@start" in text or "{@end" in text
    if not renderer.allow_resource_conditionals and has_cond:
        try:
            stripped = renderer.with_predicates(
                lambda _: False, lambda _: False
            ).process_conditional_blocks(text)
            base_data = yaml.load(stripped, Loader=UniqueKeyYaml12SafeLoader)
            _verify_yaml_dynamic_blocks(text, base_data, stripped, renderer)
        except (yaml.YAMLError, BuildError) as exc:
            raise BuildError(f"{path}: {exc}") from exc
        else:
            return base_data
    return _parse_yaml_with_conditionals(
        path, text, renderer, has_tokens=has_cond
    )


def _try_resolve_key_tokens(
    raw_key: Any, renderer: _BuildRenderer | None
) -> Any:
    if renderer is None or not isinstance(raw_key, str) or "@@" not in raw_key:
        return raw_key
    with contextlib.suppress(BuildError):
        return renderer.substitute_tokens(raw_key)
    return raw_key


def _tool_container_names(
    data: Mapping[Any, Any], render_val: Callable[[Any], Any] | None = None
) -> tuple[tuple[str, Any], ...]:
    return tuple(
        (k, render_val(name) if render_val else name)
        for k in _TOOL_NAME_CONTAINERS
        if isinstance(sub := data.get(k), Mapping)
        and (name := sub.get("name")) is not None
    )


def _extract_resource_identity(
    data: Any,
    renderer: _BuildRenderer | None = None,
    render_val: Callable[[Any], Any] | None = None,
) -> _ResourceIdentity:
    if not isinstance(data, Mapping):
        return _ResourceIdentity()
    fields: dict[str, Any] = {}
    for raw_k, val in data.items():
        rk = _try_resolve_key_tokens(raw_k, renderer)
        key = "displayName" if rk == "display_name" else rk
        if isinstance(key, str) and key in ("name", "displayName"):
            fields[key] = render_val(val) if render_val else val
    return _ResourceIdentity(
        has_name="name" in fields,
        name=fields.get("name"),
        has_display_name="displayName" in fields,
        display_name=fields.get("displayName"),
        tool_containers=_tool_container_names(data, render_val),
    )


def _has_duplicate_root_identity(
    branch_text: str, renderer: _BuildRenderer | None
) -> bool:
    with contextlib.suppress(yaml.YAMLError):
        root = yaml.compose(branch_text, Loader=Yaml12SafeLoader)
        if not isinstance(root, yaml.MappingNode):
            return False
        keys = [
            "displayName" if rk == "display_name" else rk
            for key_node, _ in root.value
            if isinstance(key_node, yaml.ScalarNode)
            and (rk := _try_resolve_key_tokens(key_node.value, renderer))
            in _IDENTITY_KEYS
        ]
        return len(keys) != len(set(keys))
    return False


def _verify_branch_identity(
    base_ids: _ResourceIdentity,
    dyn_kind: str,
    branch_text: str,
    renderer: _BuildRenderer | None,
    *,
    ignore_yaml_error: bool = False,
) -> None:
    if _has_duplicate_root_identity(branch_text, renderer):
        raise BuildError(_IDENTITY_COND_ERR.format(dyn_kind))
    branch_data: Any = None
    with contextlib.suppress(yaml.YAMLError):
        branch_data = yaml.load(branch_text, Loader=Yaml12SafeLoader)
    if not isinstance(branch_data, dict):
        if not ignore_yaml_error:
            raise BuildError(_IDENTITY_COND_ERR.format(dyn_kind))
        return
    if _extract_resource_identity(branch_data, renderer) != base_ids:
        raise BuildError(_IDENTITY_COND_ERR.format(dyn_kind))


def _verify_yaml_dynamic_blocks(
    text: str, base_data: Any, stripped: str, renderer: _BuildRenderer
) -> None:
    dyn_tags = sorted(
        {
            (m.group(2), m.group(3))
            for m in _TAG_RE.finditer(text)
            if m.group(2) in _DYNAMIC_COND_KINDS
        }
    )
    if not dyn_tags:
        return
    base_ids = _extract_resource_identity(base_data, renderer)
    for kind, arg in dyn_tags:
        single = renderer.with_predicates(
            lambda a, k=kind, t=arg: k == "AgentEnabled" and a == t,
            lambda a, k=kind, t=arg: k == "ToolEnabled" and a == t,
        )
        branch = single.process_conditional_blocks(text)
        if branch != stripped:
            _verify_branch_identity(base_ids, kind, branch, renderer)
    all_on = renderer.with_predicates(
        lambda _: True, lambda _: True
    ).process_conditional_blocks(text)
    if all_on != stripped:
        _verify_branch_identity(
            base_ids, dyn_tags[0][0], all_on, renderer, ignore_yaml_error=True
        )


def _check_inline_dynamic_key(
    raw_key: str, cfg_path: Path, r: _BuildRenderer
) -> None:
    dyn = next(
        m.group(2)
        for m in _TAG_RE.finditer(raw_key)
        if m.group(2) in _DYNAMIC_COND_KINDS
    )
    try:
        vals = [
            r.with_predicates(
                lambda _, v=f: v, lambda _, v=f: v
            ).process_conditional_blocks(raw_key)
            for f in (False, True)
        ]
    except BuildError as exc:
        raise BuildError(f"{cfg_path}: {exc}") from exc
    if any(_try_resolve_key_tokens(v, r) in _IDENTITY_KEYS for v in vals):
        raise BuildError(f"{cfg_path}: {_IDENTITY_COND_ERR.format(dyn)}")


def _resolve_identity_key(
    raw_key: Any, cfg_path: Path, renderer: _BuildRenderer
) -> str | None:
    if raw_key in _IDENTITY_KEYS:
        return str(raw_key)
    if not isinstance(raw_key, str) or (
        "@@" not in raw_key and "{@" not in raw_key
    ):
        return None
    if not renderer.allow_resource_conditionals and any(
        m.group(2) in _DYNAMIC_COND_KINDS for m in _TAG_RE.finditer(raw_key)
    ):
        _check_inline_dynamic_key(raw_key, cfg_path, renderer)
        return None
    try:
        rendered_key = renderer.render_string(raw_key)
    except BuildError as exc:
        raise BuildError(f"{cfg_path}: {exc}") from exc
    return rendered_key if rendered_key in _IDENTITY_KEYS else None


def _record_identity_ids(identity_key: str, val: Any, ids: set[str]) -> None:
    if not isinstance(val, str) or not val:
        return
    ids.add(val)
    if (
        identity_key == "name"
        and "/" in val
        and (tail := val.rsplit("/", 1)[-1])
    ):
        ids.add(tail)


def _container_identity_ids(
    containers: tuple[tuple[str, Any], ...], *, has_display: bool
) -> set[str]:
    ids: set[str] = set()
    for key, name in containers:
        if not has_display or key not in _SYSTEM_TOOL_CONTAINERS:
            _record_identity_ids("displayName", name, ids)
    return ids


def _collect_raw_identity_ids(
    data: Mapping[Any, Any], collection: str
) -> set[str]:
    """Collect every identity id (``name``, both displayName spellings, and
    tool container names) without collapsing ``displayName``/``display_name``.
    """
    ids: set[str] = set()
    for key in _DISPLAY_NAME_KEYS:
        _record_identity_ids("displayName", data.get(key), ids)
    _record_identity_ids("name", data.get("name"), ids)
    if collection == "tools":
        has_display = any(
            isinstance(data.get(k), str) and data.get(k)
            for k in _DISPLAY_NAME_KEYS
        )
        ids.update(
            _container_identity_ids(
                _tool_container_names(data), has_display=has_display
            )
        )
    return ids


def _extract_rendered_config_identities(
    data: Mapping[str, Any],
    cfg_path: Path,
    renderer: _BuildRenderer,
    collection: str,
) -> tuple[set[str], _ResourceIdentity]:
    """Render identity fields, recording an id for every occurrence of an
    identity key in file order; the last occurrence wins for the collapsed
    ``name``/``displayName`` identity (and thus the systemTool decision).
    """

    def _render_val(val: Any) -> Any:
        try:
            return renderer.render_data(val)
        except BuildError as exc:
            raise BuildError(f"{cfg_path}: {exc}") from exc

    ids: set[str] = set()
    fields: dict[str, Any] = {}
    for raw_key, raw_val in data.items():
        id_key = _resolve_identity_key(raw_key, cfg_path, renderer)
        if id_key is None:
            continue
        rendered_val = _render_val(raw_val)
        fields["displayName" if id_key == "display_name" else id_key] = (
            rendered_val
        )
        _record_identity_ids(id_key, rendered_val, ids)
    containers = _tool_container_names(data, _render_val)
    display = fields.get("displayName")
    if collection == "tools":
        has_display = isinstance(display, str) and bool(display)
        ids.update(_container_identity_ids(containers, has_display=has_display))
    ident = _ResourceIdentity(
        has_name="name" in fields,
        name=fields.get("name"),
        has_display_name="displayName" in fields,
        display_name=display,
        tool_containers=containers,
    )
    return ids, ident


def _is_resource_config_file(rel_path: Path, collection: str) -> bool:
    if (
        rel_path.suffix not in CONFIG_EXTENSIONS
        or not rel_path.parts
        or rel_path.parts[0] != collection
    ):
        return False
    if len(rel_path.parts) == 2:
        return bool(rel_path.stem)
    return len(rel_path.parts) == 3 and rel_path.stem == rel_path.parts[1]


def _assert_rendered_resource_not_disabled(
    data: Any,
    rel_path: Path,
    renderer: _BuildRenderer,
    expected_resource_ids: dict[Path, _ResourceIdentity],
    channel: str,
) -> None:
    if not isinstance(data, Mapping):
        return
    if _is_resource_config_file(rel_path, "agents"):
        col, disabled = "agents", renderer.disabled_agents
    elif _is_resource_config_file(rel_path, "tools"):
        col, disabled = "tools", renderer.disabled_tools
    else:
        return
    ident = _extract_resource_identity(data)
    expected = expected_resource_ids.get(rel_path)
    if expected is not None and ident != expected:
        raise BuildError(
            f"{rel_path}: Conditional tag kind 'AgentEnabled/ToolEnabled' is "
            "not allowed inside resource identity fields (displayName/name); "
            "use Channel or Profile conditionals instead."
        )
    if not disabled:
        return
    raw_ids = _collect_raw_identity_ids(data, col)
    bad = next(
        (i for i in sorted(raw_ids) if _matches_resource_ref(i, disabled, col)),
        None,
    )
    if bad is not None:
        raise BuildError(
            f"{rel_path}: rendered resource identity '{bad}' matches a "
            f"disabled {col[:-1]} for channel '{channel}'."
        )


def _read_entry_identities(
    cfg_path: Path,
    renderer: _BuildRenderer,
    collection: str,
    *,
    allow_token_error: bool,
) -> tuple[set[str], _ResourceIdentity | None]:
    try:
        data = _read_config_data(cfg_path, renderer)
        if not isinstance(data, Mapping):
            return set(), _ResourceIdentity()
        return _extract_rendered_config_identities(
            data, cfg_path, renderer, collection
        )
    except BuildError as exc:
        if not allow_token_error or any(
            m in str(exc) for m in _ILLEGAL_COND_MARKERS
        ):
            raise
        return set(), None


def _any_disabled_match(
    entry_ids: frozenset[str], disabled_set: frozenset[str], col: str
) -> bool:
    return any(
        _matches_resource_ref(i, disabled_set, col) for i in entry_ids
    ) or any(_matches_resource_ref(r, entry_ids, col) for r in disabled_set)


def _inspect_resource_entry(
    entry: Path,
    disabled_set: frozenset[str],
    col: str,
    renderer: _BuildRenderer,
) -> _InspectedResource:
    if entry.is_file():
        entry_id, cfg = entry.stem, entry
    else:
        entry_id = entry.name
        cfg = next(
            (
                c
                for s in CONFIG_EXTENSIONS
                if (c := entry / f"{entry.name}{s}").is_file()
            ),
            None,
        )
    raw_ids: set[str] = {entry_id}
    if cfg is None:
        m = _any_disabled_match(frozenset(raw_ids), disabled_set, col)
        return _InspectedResource(entry, None, m, raw_ids, set(), None)
    with contextlib.suppress(BuildError, yaml.YAMLError):
        raw_data = _read_config_data(cfg)
        if isinstance(raw_data, dict):
            raw_ids.update(_collect_raw_identity_ids(raw_data, col))
    m_raw = _any_disabled_match(frozenset(raw_ids), disabled_set, col)
    r_ids, ident = _read_entry_identities(
        cfg, renderer, col, allow_token_error=m_raw
    )
    all_ids = raw_ids | r_ids
    m = m_raw or _any_disabled_match(frozenset(all_ids), disabled_set, col)
    return _InspectedResource(entry, cfg, m, all_ids, {entry_id} | r_ids, ident)


def _apply_resource_outcome(
    info: _InspectedResource,
    staging_dir: Path,
    pruned: set[str],
    surviving: set[str],
    expected_ids: dict[Path, _ResourceIdentity],
) -> None:
    if info.matched:
        pruned.update(info.all_ids)
        if info.entry.is_dir():
            shutil.rmtree(info.entry)
        else:
            info.entry.unlink()
    elif info.cfg_path is not None:
        surviving.update(info.surviving_ids)
        if info.expected_identity is not None:
            rel = info.cfg_path.relative_to(staging_dir)
            expected_ids[rel] = info.expected_identity


def _prune_resource_dir(
    staging_dir: Path,
    disabled: set[str],
    col: str,
    renderer: _BuildRenderer,
    expected_ids: dict[Path, _ResourceIdentity],
) -> tuple[frozenset[str], frozenset[str]]:
    res_dir = staging_dir / col
    pruned, surviving = set(disabled), set()
    if not res_dir.exists():
        return frozenset(pruned), frozenset(surviving)
    dis_set, owners, inspected = frozenset(disabled), {}, []
    candidates = sorted(
        p
        for p in res_dir.iterdir()
        if not p.name.startswith(".")
        and (
            p.is_dir()
            or (
                p.is_file()
                and p.suffix in CONFIG_EXTENSIONS
                and p.stem
                # Flat OpenAPI schemas are referenced files, not resources.
                and not is_openapi_schema_file(p, yaml12=True)
            )
        )
    )
    for entry in candidates:
        info = _inspect_resource_entry(entry, dis_set, col, renderer)
        for ident in sorted(info.all_ids):
            if "@@" in ident or "{@" in ident:
                continue
            if (prev := owners.get(ident)) is not None and prev != entry.name:
                raise BuildError(
                    f"Ambiguous {col} identifier '{ident}' is shared by "
                    f"'{prev}' and '{entry.name}'; resource folder names, "
                    f"names, and displayNames must be unique within '{col}/'."
                )
            owners[ident] = entry.name
        inspected.append(info)
    for info in inspected:
        _apply_resource_outcome(
            info, staging_dir, pruned, surviving, expected_ids
        )
    return frozenset(pruned), frozenset(surviving)


def _validate_entry_agent(
    entry: str | None, ch: str, dis: frozenset[str], surv: frozenset[str]
) -> None:
    if not entry:
        return
    if _matches_resource_ref(entry, dis, "agents"):
        reason = "cannot also be in disabled_agents."
    elif not _matches_resource_ref(entry, surv, "agents"):
        reason = "does not match any surviving agent under 'agents/'."
    else:
        return
    raise BuildError(f"Channel '{ch}' entry_agent '{entry}' {reason}")


def _prune_mapping_key(
    data: dict[str, Any],
    key: str,
    disabled: frozenset[str],
    collection: str,
    *,
    allow_dict: bool = False,
) -> bool:
    value = data.get(key)
    if isinstance(value, list):
        filtered: Any = [
            i
            for i in value
            if not (
                any(
                    _matches_resource_ref(i.get(k), disabled, collection)
                    for k in (*_DISPLAY_NAME_KEYS, "name")
                )
                if isinstance(i, dict)
                else _matches_resource_ref(i, disabled, collection)
            )
        ]
    elif allow_dict and isinstance(value, dict):
        filtered = {
            k: v
            for k, v in value.items()
            if not _matches_resource_ref(k, disabled, collection)
        }
    else:
        return False
    if len(filtered) == len(value):
        return False
    data[key] = filtered
    return True


def _prune_transfer_rules(
    data: dict[str, Any], key: str, child_key: str, disabled: frozenset[str]
) -> bool:
    rules = data.get(key)
    if not isinstance(rules, list):
        return False
    kept = [
        r
        for r in rules
        if not (
            isinstance(r, dict)
            and _matches_resource_ref(r.get(child_key), disabled, "agents")
        )
    ]
    if len(kept) == len(rules):
        return False
    data[key] = kept
    return True


def _prune_agent_config_refs(data: Any, renderer: _BuildRenderer) -> bool:
    if not isinstance(data, dict):
        return False
    dis_a = renderer.disabled_agents
    changed = [
        _prune_mapping_key(data, k, dis_a, "agents")
        for k in _CHILD_AGENT_LIST_KEYS
    ]
    changed.extend(
        _prune_transfer_rules(data, k, child_k, dis_a)
        for k, child_k in _TRANSFER_RULE_KEYS
    )
    changed.append(
        _prune_mapping_key(
            data, "tools", renderer.disabled_tools, "tools", allow_dict=True
        )
    )
    return any(changed)


def _env_key_disabled(
    key: Any, col: str, path: Path, renderer: _BuildRenderer
) -> bool:
    disabled = (
        renderer.disabled_agents if col == "agents" else renderer.disabled_tools
    )
    if _matches_resource_ref(key, disabled, col):
        return True
    if not isinstance(key, str):
        return False
    try:
        rendered = renderer.render_string(key)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    return _matches_resource_ref(rendered, disabled, col)


def _env_item_disabled(
    item: Any, col: str, path: Path, renderer: _BuildRenderer
) -> bool:
    if not isinstance(item, dict):
        return _env_key_disabled(item, col, path, renderer)
    disabled = (
        renderer.disabled_agents if col == "agents" else renderer.disabled_tools
    )
    id_vals = [
        val
        for k, val in item.items()
        if _resolve_identity_key(k, path, renderer) is not None
    ]
    if any(_matches_resource_ref(v, disabled, col) for v in id_vals):
        return True
    first_err: BuildError | None = None
    for val in id_vals:
        try:
            if _env_key_disabled(val, col, path, renderer):
                return True
        except BuildError as exc:
            first_err = first_err or exc
    if first_err is not None:
        raise first_err
    return False


def _prune_env_section(
    raw_v: Any, col: str, path: Path, renderer: _BuildRenderer
) -> Any:
    if isinstance(raw_v, dict):
        return {
            k: v
            for k, v in raw_v.items()
            if not _env_key_disabled(k, col, path, renderer)
        }
    if isinstance(raw_v, list):
        return [
            item
            for item in raw_v
            if not _env_item_disabled(item, col, path, renderer)
        ]
    return raw_v
