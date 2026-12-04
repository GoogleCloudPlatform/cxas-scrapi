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

"""Resource identity extraction and dynamic-conditional checks for build."""

from __future__ import annotations

import contextlib
import itertools
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.template_engine import (
    AGENTS_DIR,
    DYNAMIC_COND_KINDS,
    IDENTITY_COND_ERROR_TEMPLATE,
    TOOLS_DIR,
    BuildRenderer,
    ConditionalSyntaxError,
    has_conditional_markers,
    matches_resource_ref,
)
from cxas_scrapi.build.tokens import TAG_RE, BuildError
from cxas_scrapi.core.app_tree import (
    TOOL_NAME_CONTAINERS,
    is_openapi_schema_document,
)
from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    Yaml12SafeLoader,
    load_yaml_12,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.context import ConfigMap

__all__ = [
    "DISPLAY_NAME_KEYS",
    "NAME_KEYS",
    "RESOURCE_ID_KEYS",
    "ResourceIdentity",
    "assert_rendered_resource_not_disabled",
    "collect_raw_identity_ids",
    "is_resource_config_file",
    "read_config_with_conditionals",
    "read_entry_identities",
    "read_yaml_with_conditionals",
    "record_expected_identity_if_dynamic",
    "render_string_for_path",
    "resolve_identity_key",
]

DISPLAY_NAME_KEYS = ("displayName", "display_name")
RESOURCE_ID_KEYS: tuple[str, ...] = ("name", *DISPLAY_NAME_KEYS)
NAME_KEYS = frozenset({"name"})
_IDENTITY_KEYS = frozenset(RESOURCE_ID_KEYS)
_CANONICAL_IDENTITY_KEYS = ("name", DISPLAY_NAME_KEYS[0])
_TOOL_CONTAINER_KEYS = frozenset(TOOL_NAME_CONTAINERS)
_ROOT_WATCHED_KEYS = _IDENTITY_KEYS | _TOOL_CONTAINER_KEYS
_MAX_DYNAMIC_KEY_TAGS = 6
# ``systemTool.name`` names the built-in system tool being wrapped, so it is
# only used as an identity when the tool declares no displayName.
_SYSTEM_TOOL_CONTAINERS = frozenset({"systemTool", "system_tool"})


@dataclass(frozen=True)
class ResourceIdentity:
    """Extracted identity fields for dynamic-conditional and pruning checks."""

    has_name: bool = False
    name: Any = None
    has_display_name: bool = False
    display_name: Any = None
    tool_containers: tuple[tuple[str, Any], ...] = ()


def _canonical_identity_key(key: Any) -> Any:
    return DISPLAY_NAME_KEYS[0] if key == DISPLAY_NAME_KEYS[1] else key


def _prefix_error(path: Path, exc: Exception) -> BuildError:
    err_cls = (
        ConditionalSyntaxError
        if isinstance(exc, ConditionalSyntaxError)
        else BuildError
    )
    msg = str(exc)
    return err_cls(msg if msg.startswith(f"{path}: ") else f"{path}: {msg}")


def render_string_for_path(
    renderer: BuildRenderer, text: str, path: Path
) -> str:
    """Render ``text`` with ``renderer``, prefixing errors with ``path``."""
    try:
        return renderer.render_string(text)
    except BuildError as exc:
        raise _prefix_error(path, exc) from exc


def read_yaml_with_conditionals(
    path: Path, text: str, renderer: BuildRenderer
) -> tuple[Any, bool, bool]:
    """Parse YAML ``text`` after evaluating conditionals.

    Returns ``(data, cond_changed, cond_kept)``.
    """
    try:
        if has_conditional_markers(text):
            processed, cond_kept = renderer.eval_conditional_blocks(text)
        else:
            processed, cond_kept = text, False
        data = load_yaml_12(processed, unique_keys=True)
    except (yaml.YAMLError, BuildError) as exc:
        raise _prefix_error(path, exc) from exc
    return data, processed != text, cond_kept


def read_config_with_conditionals(
    path: Path,
    renderer: BuildRenderer | None = None,
    *,
    name_only: bool = False,
) -> Any:
    """Read a JSON or YAML config file, optionally evaluating conditionals."""
    if renderer is None or path.suffix.lower() == ".json":
        return read_config_data(path)
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc
    if not renderer.allow_resource_conditionals and has_conditional_markers(
        text
    ):
        try:
            stripped, _ = renderer.with_predicates(
                lambda _: False, lambda _: False
            ).eval_conditional_blocks(text)
            base_data = load_yaml_12(stripped, unique_keys=True)
            _check_yaml_inline_dynamic_keys(
                text, path, renderer, name_only=name_only
            )
            _verify_yaml_dynamic_blocks(
                text, base_data, stripped, renderer, name_only=name_only
            )
        except (yaml.YAMLError, BuildError) as exc:
            raise _prefix_error(path, exc) from exc
        else:
            return base_data
    data, _, _ = read_yaml_with_conditionals(path, text, renderer)
    return data


def _try_resolve_key_tokens(
    raw_key: Any, renderer: BuildRenderer | None
) -> Any:
    if renderer is None or not isinstance(raw_key, str) or "@@" not in raw_key:
        return raw_key
    with contextlib.suppress(BuildError):
        return renderer.substitute_tokens(raw_key)
    return raw_key


def _find_container_name(
    sub: Mapping[Any, Any], renderer: BuildRenderer | None
) -> Any:
    if renderer is None:
        return sub.get("name")
    found: Any = None
    for sub_k, sub_v in sub.items():
        if (
            _try_resolve_key_tokens(sub_k, renderer) == "name"
            and sub_v is not None
        ):
            found = sub_v
    return found


def _tool_container_names(
    data: Mapping[Any, Any],
    renderer: BuildRenderer | None = None,
    render_val: Callable[[Any], Any] | None = None,
) -> tuple[tuple[str, Any], ...]:
    found: dict[str, Any] = {}
    for raw_k, sub in data.items():
        key = _try_resolve_key_tokens(raw_k, renderer)
        if (
            isinstance(key, str)
            and key in _TOOL_CONTAINER_KEYS
            and isinstance(sub, Mapping)
            and (name := _find_container_name(sub, renderer)) is not None
        ):
            found[key] = render_val(name) if render_val else name
    return tuple((k, found[k]) for k in TOOL_NAME_CONTAINERS if k in found)


def _extract_resource_identity(
    data: Mapping[Any, Any],
    renderer: BuildRenderer | None = None,
    render_val: Callable[[Any], Any] | None = None,
    *,
    name_only: bool = False,
) -> ResourceIdentity:
    fields: ConfigMap = {}
    keys = NAME_KEYS if name_only else _CANONICAL_IDENTITY_KEYS
    for raw_k, val in data.items():
        key = _canonical_identity_key(_try_resolve_key_tokens(raw_k, renderer))
        if isinstance(key, str) and key in keys:
            fields[key] = render_val(val) if render_val else val
    display_key = DISPLAY_NAME_KEYS[0]
    containers = (
        () if name_only else _tool_container_names(data, renderer, render_val)
    )
    return ResourceIdentity(
        has_name="name" in fields,
        name=fields.get("name"),
        has_display_name=display_key in fields,
        display_name=fields.get(display_key),
        tool_containers=containers,
    )


def _duplicate_identity_count(
    text: str, renderer: BuildRenderer | None, *, name_only: bool = False
) -> int:
    watched = NAME_KEYS if name_only else _IDENTITY_KEYS
    with contextlib.suppress(yaml.YAMLError):
        root = yaml.compose(text, Loader=Yaml12SafeLoader)
        if isinstance(root, yaml.MappingNode):
            keys = [
                _canonical_identity_key(rk)
                for key_node, _ in root.value
                if isinstance(key_node, yaml.ScalarNode)
                and (rk := _try_resolve_key_tokens(key_node.value, renderer))
                in watched
            ]
            return len(keys) - len(set(keys))
    return 0


def _verify_branch_identity(
    base_ids: ResourceIdentity,
    dyn_kind: str,
    branch_text: str,
    renderer: BuildRenderer | None,
    base_dups: int,
    *,
    ignore_yaml_error: bool = False,
    name_only: bool = False,
) -> None:
    dups = _duplicate_identity_count(branch_text, renderer, name_only=name_only)
    if dups > base_dups:
        raise ConditionalSyntaxError(
            IDENTITY_COND_ERROR_TEMPLATE.format(dyn_kind)
        )
    branch_data: Any = None
    with contextlib.suppress(yaml.YAMLError):
        branch_data = load_yaml_12(branch_text)
    if not isinstance(branch_data, dict):
        if not ignore_yaml_error:
            raise ConditionalSyntaxError(
                IDENTITY_COND_ERROR_TEMPLATE.format(dyn_kind)
            )
        return
    if (
        _extract_resource_identity(branch_data, renderer, name_only=name_only)
        != base_ids
    ):
        raise ConditionalSyntaxError(
            IDENTITY_COND_ERROR_TEMPLATE.format(dyn_kind)
        )


def _check_mapping_dynamic_keys(
    node: yaml.MappingNode,
    path: Path,
    renderer: BuildRenderer,
    target_keys: frozenset[str],
) -> None:
    for k, _ in node.value:
        if isinstance(k, yaml.ScalarNode) and "{@" in k.value:
            _check_inline_dynamic_key(k.value, path, renderer, target_keys)


def _check_yaml_inline_dynamic_keys(
    text: str,
    path: Path,
    renderer: BuildRenderer,
    *,
    name_only: bool = False,
) -> None:
    root: yaml.Node | None = None
    with contextlib.suppress(yaml.YAMLError):
        root = yaml.compose(text, Loader=Yaml12SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        return
    _check_mapping_dynamic_keys(
        root, path, renderer, NAME_KEYS if name_only else _ROOT_WATCHED_KEYS
    )
    if name_only:
        return
    for k, v in root.value:
        if (
            isinstance(k, yaml.ScalarNode)
            and isinstance(v, yaml.MappingNode)
            and _try_resolve_key_tokens(k.value, renderer)
            in _TOOL_CONTAINER_KEYS
        ):
            _check_mapping_dynamic_keys(v, path, renderer, NAME_KEYS)


def _verify_yaml_dynamic_blocks(
    text: str,
    base_data: Any,
    stripped: str,
    renderer: BuildRenderer,
    *,
    name_only: bool = False,
) -> None:
    dyn_tags = sorted(
        {
            (m.group(2), m.group(3))
            for m in TAG_RE.finditer(text)
            if m.group(2) in DYNAMIC_COND_KINDS
        }
    )
    if not dyn_tags:
        return
    base_ids = (
        _extract_resource_identity(base_data, renderer, name_only=name_only)
        if isinstance(base_data, Mapping)
        else ResourceIdentity()
    )
    dups = _duplicate_identity_count(stripped, renderer, name_only=name_only)
    for kind, arg in dyn_tags:
        single = renderer.with_predicates(
            lambda a, k=kind, t=arg: k == "AgentEnabled" and a == t,
            lambda a, k=kind, t=arg: k == "ToolEnabled" and a == t,
        )
        branch, _ = single.eval_conditional_blocks(text)
        if branch != stripped:
            _verify_branch_identity(
                base_ids, kind, branch, renderer, dups, name_only=name_only
            )
    all_on, _ = renderer.with_predicates(
        lambda _: True, lambda _: True
    ).eval_conditional_blocks(text)
    if all_on != stripped:
        _verify_branch_identity(
            base_ids,
            dyn_tags[0][0],
            all_on,
            renderer,
            dups,
            ignore_yaml_error=True,
            name_only=name_only,
        )


def _check_inline_dynamic_key(
    raw_key: str,
    cfg_path: Path,
    renderer: BuildRenderer,
    target_keys: frozenset[str],
) -> None:
    dyn_tags = sorted(
        {
            (m.group(2), m.group(3))
            for m in TAG_RE.finditer(raw_key)
            if m.group(2) in DYNAMIC_COND_KINDS
        }
    )
    if not dyn_tags:
        return
    dyn = dyn_tags[0][0]
    if len(dyn_tags) > _MAX_DYNAMIC_KEY_TAGS:
        raise ConditionalSyntaxError(
            f"{cfg_path}: {IDENTITY_COND_ERROR_TEMPLATE.format(dyn)}"
        )
    try:
        vals = [
            renderer.with_predicates(
                lambda a, t=truth: t.get(("AgentEnabled", a), False),
                lambda a, t=truth: t.get(("ToolEnabled", a), False),
            ).eval_conditional_blocks(raw_key)[0]
            for bits in itertools.product((False, True), repeat=len(dyn_tags))
            for truth in (dict(zip(dyn_tags, bits, strict=True)),)
        ]
    except BuildError as exc:
        raise _prefix_error(cfg_path, exc) from exc
    if any(_try_resolve_key_tokens(v, renderer) in target_keys for v in vals):
        raise ConditionalSyntaxError(
            f"{cfg_path}: {IDENTITY_COND_ERROR_TEMPLATE.format(dyn)}"
        )


def resolve_identity_key(
    raw_key: Any,
    cfg_path: Path,
    renderer: BuildRenderer,
    *,
    target_keys: frozenset[str] = _IDENTITY_KEYS,
) -> str | None:
    """Resolve ``raw_key`` to a matching key in ``target_keys``, or ``None``."""
    if raw_key in target_keys:
        return str(raw_key)
    if not isinstance(raw_key, str) or (
        "@@" not in raw_key and "{@" not in raw_key
    ):
        return None
    if not renderer.allow_resource_conditionals and any(
        m.group(2) in DYNAMIC_COND_KINDS for m in TAG_RE.finditer(raw_key)
    ):
        _check_inline_dynamic_key(raw_key, cfg_path, renderer, target_keys)
        return None
    rendered_key = render_string_for_path(renderer, raw_key, cfg_path)
    return rendered_key if rendered_key in target_keys else None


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
            _record_identity_ids(DISPLAY_NAME_KEYS[0], name, ids)
    return ids


def collect_raw_identity_ids(
    data: Mapping[Any, Any], collection: str
) -> set[str]:
    """Collect every identity id (``name``, both displayName spellings, and
    tool container names) without collapsing ``displayName``/``display_name``.
    """
    ids: set[str] = set()
    for key in DISPLAY_NAME_KEYS:
        _record_identity_ids(DISPLAY_NAME_KEYS[0], data.get(key), ids)
    _record_identity_ids("name", data.get("name"), ids)
    if collection == TOOLS_DIR:
        has_display = any(
            isinstance(data.get(k), str) and data.get(k)
            for k in DISPLAY_NAME_KEYS
        )
        ids.update(
            _container_identity_ids(
                _tool_container_names(data), has_display=has_display
            )
        )
    return ids


def _extract_rendered_container_names(
    container_key: str,
    sub: Mapping[Any, Any],
    cfg_path: Path,
    renderer: BuildRenderer,
    found: dict[str, Any],
    all_pairs: list[tuple[str, Any]],
) -> None:
    for sub_k, sub_v in sub.items():
        key = resolve_identity_key(
            sub_k, cfg_path, renderer, target_keys=NAME_KEYS
        )
        if key is not None and sub_v is not None:
            rendered = renderer.render_data(sub_v)
            found[container_key] = rendered
            all_pairs.append((container_key, rendered))


def _extract_rendered_config_identities(
    data: Mapping[Any, Any],
    cfg_path: Path,
    renderer: BuildRenderer,
    collection: str,
) -> tuple[set[str], ResourceIdentity]:
    """Render identity fields, recording an id for every occurrence of an
    identity key in file order; the last occurrence wins for the collapsed
    ``name``/``displayName`` identity (and thus the systemTool decision).
    """
    ids: set[str] = set()
    fields: ConfigMap = {}
    found_containers: dict[str, Any] = {}
    container_pairs: list[tuple[str, Any]] = []
    for raw_key, raw_val in data.items():
        resolved = resolve_identity_key(
            raw_key, cfg_path, renderer, target_keys=_ROOT_WATCHED_KEYS
        )
        if resolved in _IDENTITY_KEYS:
            rendered_val = renderer.render_data(raw_val)
            fields[_canonical_identity_key(resolved)] = rendered_val
            _record_identity_ids(resolved, rendered_val, ids)
        elif resolved is not None and isinstance(raw_val, Mapping):
            _extract_rendered_container_names(
                resolved,
                raw_val,
                cfg_path,
                renderer,
                found_containers,
                container_pairs,
            )
    containers = tuple(
        (k, found_containers[k])
        for k in TOOL_NAME_CONTAINERS
        if k in found_containers
    )
    display_key = DISPLAY_NAME_KEYS[0]
    display = fields.get(display_key)
    if collection == TOOLS_DIR:
        has_display = isinstance(display, str) and bool(display)
        ids.update(
            _container_identity_ids(
                tuple(container_pairs), has_display=has_display
            )
        )
    return ids, ResourceIdentity(
        has_name="name" in fields,
        name=fields.get("name"),
        has_display_name=display_key in fields,
        display_name=display,
        tool_containers=containers,
    )


def is_resource_config_file(rel_path: Path, collection: str) -> bool:
    """Return True if ``rel_path`` is a top-level or folder resource config."""
    if (
        rel_path.suffix.lower() not in CONFIG_EXTENSIONS
        or not rel_path.parts
        or rel_path.parts[0] != collection
    ):
        return False
    if len(rel_path.parts) == 2:
        return bool(rel_path.stem)
    return len(rel_path.parts) == 3 and rel_path.stem == rel_path.parts[1]


def _resource_collection(rel_path: Path) -> str | None:
    return next(
        (
            col
            for col in (AGENTS_DIR, TOOLS_DIR)
            if is_resource_config_file(rel_path, col)
        ),
        None,
    )


def _check_rendered_identity_enabled(
    data: Mapping[Any, Any],
    rel_path: Path,
    col: str,
    renderer: BuildRenderer,
    channel: str,
) -> None:
    disabled = (
        renderer.disabled_agents
        if col == AGENTS_DIR
        else renderer.disabled_tools
    )
    if not disabled:
        return
    bad = next(
        (
            i
            for i in sorted(collect_raw_identity_ids(data, col))
            if matches_resource_ref(
                i, disabled, col, app_resource_name=renderer.app_resource_name
            )
        ),
        None,
    )
    if bad is not None:
        raise BuildError(
            f"{rel_path}: rendered resource identity '{bad}' matches a "
            f"disabled {col[:-1]} for channel '{channel}'."
        )


def assert_rendered_resource_not_disabled(
    data: Any,
    rel_path: Path,
    renderer: BuildRenderer,
    expected_resource_ids: dict[Path, ResourceIdentity],
    channel: str,
) -> None:
    """Verify rendered resource identity stayed stable and is not disabled."""
    if not isinstance(data, Mapping) or is_openapi_schema_document(data):
        return
    col = _resource_collection(rel_path)
    if col is None:
        return
    expected = expected_resource_ids.get(rel_path)
    if expected is not None and _extract_resource_identity(data) != expected:
        err = IDENTITY_COND_ERROR_TEMPLATE.format("AgentEnabled/ToolEnabled")
        raise ConditionalSyntaxError(f"{rel_path}: {err}")
    _check_rendered_identity_enabled(data, rel_path, col, renderer, channel)


def read_entry_identities(
    cfg_path: Path,
    renderer: BuildRenderer,
    collection: str,
    *,
    allow_token_error: bool,
) -> tuple[set[str], ResourceIdentity | None] | None:
    """Read rendered identity fields.

    Returns ``None`` for OpenAPI schemas and ``(set(), None)`` for non-mapping
    manifests or suppressed token errors.
    """
    try:
        data = read_config_with_conditionals(cfg_path, renderer)
        if is_openapi_schema_document(data):
            return None
        if isinstance(data, Mapping):
            return _extract_rendered_config_identities(
                data, cfg_path, renderer, collection
            )
        return set(), None
    except BuildError as exc:
        if isinstance(exc, ConditionalSyntaxError) or not allow_token_error:
            raise _prefix_error(cfg_path, exc) from exc
        return set(), None


def record_expected_identity_if_dynamic(
    path: Path,
    rel_path: Path,
    raw_text: str,
    renderer: BuildRenderer,
    expected_resource_ids: dict[Path, ResourceIdentity],
) -> None:
    """Validate dynamic conditionals (raw or escaped) and record ID."""
    if rel_path in expected_resource_ids:
        return
    if (col := _resource_collection(rel_path)) is None:
        return
    has_dyn = has_conditional_markers(raw_text) and any(
        m.group(2) in DYNAMIC_COND_KINDS for m in TAG_RE.finditer(raw_text)
    )
    if not has_dyn and "\\" not in raw_text:
        return
    prelim = replace(renderer, allow_resource_conditionals=False)
    res = read_entry_identities(path, prelim, col, allow_token_error=False)
    if res is not None and res[1] is not None:
        expected_resource_ids[rel_path] = res[1]
