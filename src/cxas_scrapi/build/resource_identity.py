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
import re
from bisect import bisect_left
from collections.abc import Iterator, Mapping
from dataclasses import replace
from itertools import pairwise
from typing import TYPE_CHECKING, Any, TypeAlias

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
    "IdentitySnapshot",
    "assert_rendered_resource_not_disabled",
    "collect_raw_identity_ids",
    "is_resource_config_file",
    "read_config_with_conditionals",
    "read_entry_identities",
    "read_yaml_with_conditionals",
    "record_expected_identity_if_dynamic",
    "resolve_identity_key",
]

_YAML_COMMENT = re.compile(r"[ \t]+#")

# Equality snapshot of canonical (name/displayName) fields and tool containers.
IdentitySnapshot: TypeAlias = tuple[
    tuple[tuple[str, Any], ...],
    tuple[tuple[str, Any], ...],
]

DISPLAY_NAME_KEYS = ("displayName", "display_name")
RESOURCE_ID_KEYS: tuple[str, ...] = ("name", *DISPLAY_NAME_KEYS)
NAME_KEYS = frozenset({"name"})
_IDENTITY_KEYS = frozenset(RESOURCE_ID_KEYS)
_CANONICAL_IDENTITY_KEYS = ("name", DISPLAY_NAME_KEYS[0])
_TOOL_CONTAINER_KEYS = frozenset(TOOL_NAME_CONTAINERS)
_ROOT_WATCHED_KEYS = _IDENTITY_KEYS | _TOOL_CONTAINER_KEYS
_EMPTY_IDENTITY: IdentitySnapshot = ((), ())
# ``systemTool.name`` names the built-in system tool being wrapped, so it is
# only used as an identity when the tool declares no displayName.
_SYSTEM_TOOL_CONTAINERS = frozenset({"systemTool", "system_tool"})


def _canonical_identity_key(key: Any) -> Any:
    return DISPLAY_NAME_KEYS[0] if key == DISPLAY_NAME_KEYS[1] else key


def _ordered_containers(
    found: Mapping[str, Any],
) -> tuple[tuple[str, Any], ...]:
    return tuple((k, found[k]) for k in TOOL_NAME_CONTAINERS if k in found)


def _build_identity_snapshot(
    fields: Mapping[str, Any],
    containers: tuple[tuple[str, Any], ...] = (),
) -> IdentitySnapshot:
    id_fields = tuple(
        (k, fields[k]) for k in _CANONICAL_IDENTITY_KEYS if k in fields
    )
    return id_fields, containers


def _prefix_error(path: Path, exc: Exception) -> BuildError:
    err_cls = type(exc) if isinstance(exc, BuildError) else BuildError
    msg = str(exc)
    return err_cls(msg if msg.startswith(f"{path}: ") else f"{path}: {msg}")


def read_config_with_conditionals(
    path: Path,
    renderer: BuildRenderer,
    *,
    watched_keys: frozenset[str] = _IDENTITY_KEYS,
) -> Any:
    """Read a JSON or YAML config file, evaluating conditionals for YAML."""
    if path.suffix.lower() == ".json":
        return read_config_data(path)
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc
    return read_yaml_with_conditionals(path, text, renderer, watched_keys)[0]


def read_yaml_with_conditionals(
    path: Path,
    text: str,
    renderer: BuildRenderer,
    watched_keys: frozenset[str] = _IDENTITY_KEYS,
) -> tuple[Any, bool]:
    """Expand raw YAML directives; leave scalar templates for render_data."""
    kind = None if renderer.allow_resource_conditionals else _dynamic_kind(text)
    active = (
        replace(
            renderer, allow_resource_conditionals=True, resource_probe=False
        )
        if kind
        else renderer
    )
    try:
        processed = _render_yaml(text, active)
        data = load_yaml_12(processed, unique_keys=True)
        if kind:
            _verify_yaml_dynamic_blocks(
                text, data, processed, active, watched_keys, kind
            )
    except (yaml.YAMLError, BuildError) as exc:
        raise _prefix_error(path, exc) from exc
    return data, processed != text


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
            found[key] = name
    return _ordered_containers(found)


def _extract_resource_identity(
    data: Mapping[Any, Any],
    renderer: BuildRenderer | None = None,
    *,
    watched_keys: frozenset[str] = _IDENTITY_KEYS,
) -> IdentitySnapshot:
    fields: ConfigMap = {}
    for raw_k, val in data.items():
        key = _try_resolve_key_tokens(raw_k, renderer)
        if isinstance(key, str) and key in watched_keys:
            fields[_canonical_identity_key(key)] = val
    containers = (
        ()
        if watched_keys == NAME_KEYS
        else _tool_container_names(data, renderer)
    )
    return _build_identity_snapshot(fields, containers)


def _duplicate_identity_count(
    text: str, renderer: BuildRenderer, watched_keys: frozenset[str]
) -> int:
    with contextlib.suppress(yaml.YAMLError):
        root = yaml.compose(text, Loader=Yaml12SafeLoader)
        if isinstance(root, yaml.MappingNode):
            keys = [
                _canonical_identity_key(rk)
                for key_node, _ in root.value
                if isinstance(key_node, yaml.ScalarNode)
                and (rk := _try_resolve_key_tokens(key_node.value, renderer))
                in watched_keys
            ]
            return len(keys) - len(set(keys))
    return 0


def _dynamic_kind(text: str) -> str | None:
    for match in TAG_RE.finditer(text):
        if match[2] in DYNAMIC_COND_KINDS:
            return match[2]
    return None


def _alias_key_spans(source: str) -> Iterator[tuple[int, int]]:
    # Composition resolves aliases, losing the location of each use.
    if "*" not in source:
        return
    tokens = yaml.scan(source, Loader=Yaml12SafeLoader)
    for prev, token in pairwise(tokens):
        if isinstance(prev, yaml.KeyToken) and isinstance(
            token, yaml.AliasToken
        ):
            yield token.start_mark.index, token.end_mark.index


def _yaml_key_spans(source: str) -> Iterator[tuple[int, int]]:
    yield from _alias_key_spans(source)
    stack, seen = [yaml.compose(source, Loader=Yaml12SafeLoader)], set()
    while stack:
        node = stack.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            yield from (
                (key.start_mark.index, key.end_mark.index)
                for key, _ in node.value
            )
            stack.extend(value for _, value in node.value)


def _defer_wrapped_pairs(token: yaml.Token, text: str, raw: set[int]) -> None:
    """Only paired standalone lines should override YAML scalar folding."""
    if not isinstance(token, yaml.ScalarToken):
        return
    stack: list[int] = []
    i, pos = token.start_mark.line, token.start_mark.index
    for tag in TAG_RE.finditer(text, pos, token.end_mark.index):
        i += text.count("\n", pos, tag.start())
        pos = tag.end()
        if tag[1] == "start":
            stack.append(i)
            continue
        if stack:
            first = stack.pop()
            if (first in raw) != (i in raw):
                raw.difference_update((first, i))


def _strip_raw_comments(
    lines: list[str], raw: set[int], tokens: list[yaml.Token]
) -> None:
    ends = [0] * len(lines)
    for token in tokens:
        start, end = token.start_mark, token.end_mark
        for i in range(start.line, end.line):
            ends[i] = len(lines[i])
        if end.column and start.index != end.index:
            ends[end.line] = end.column
    for index in raw:
        lines[index] = _raw_directive(lines[index], ends[index])


def _raw_directive(line: str, end: int) -> str:
    """Ignore tags in YAML comments, but preserve raw template pairs."""
    if not (comment := _YAML_COMMENT.search(line, end)):
        return line
    prefix = line[: comment.start()]
    if TAG_RE.fullmatch(prefix.strip()):
        return prefix
    depth = sum(
        1 if tag[1] == "start" else -1 for tag in TAG_RE.finditer(prefix)
    )
    return line if depth else prefix


def _mask_raw_line(lines: list[str], probe: list[str], index: int) -> bool:
    if index >= len(lines) or probe[index] == "#":
        return False
    line = lines[index]
    if not TAG_RE.search(line):
        return False
    # Preserve quoted hash positions. Treat standalone directives and branches
    # still invalid after masking as comments, never as extra indentation.
    standalone = TAG_RE.fullmatch(_raw_directive(line, 0).strip())
    if standalone or probe[index] != line:
        probe[index] = "#"
    else:
        probe[index] = TAG_RE.sub(lambda m: " " * len(m[0]), line)
    return True


def _raw_yaml_lines(lines: list[str]) -> set[int]:
    """Select standalone directives and inline tags that prevent scanning."""
    probe = lines.copy()
    raw = {i for i, line in enumerate(probe) if TAG_RE.fullmatch(line.strip())}
    while True:
        try:
            source = "\n".join(probe)
            tokens = list(yaml.scan(source, Loader=Yaml12SafeLoader))
            break
        except yaml.scanner.ScannerError as exc:
            index = exc.problem_mark.line
            if not _mask_raw_line(lines, probe, index):
                return raw
            raw.add(index)
    for token in tokens:
        _defer_wrapped_pairs(token, source, raw)
    _strip_raw_comments(lines, raw, tokens)
    return raw


def _render_yaml(text: str, renderer: BuildRenderer) -> str:
    lines = text.split("\n")
    if not has_conditional_markers(text) or not (raw := _raw_yaml_lines(lines)):
        return text
    marks: list[tuple[int, str]] = []
    rendered = renderer.eval_conditional_blocks(
        "\n".join(lines), dynamic_offsets=marks, raw_lines=raw
    )
    if marks:
        for start, end in _yaml_key_spans(rendered):
            i = bisect_left(marks, (start, ""))
            if i < len(marks) and marks[i][0] <= end:
                raise ConditionalSyntaxError(
                    IDENTITY_COND_ERROR_TEMPLATE.format(marks[i][1])
                )
    return rendered


def _verify_yaml_dynamic_blocks(
    text: str,
    base_data: Any,
    stripped: str,
    renderer: BuildRenderer,
    watched_keys: frozenset[str],
    dyn_kind: str,
) -> None:
    all_on = _render_yaml(text, replace(renderer, resource_probe=True))
    if all_on == stripped:
        return
    base_ids = (
        _extract_resource_identity(
            base_data, renderer, watched_keys=watched_keys
        )
        if isinstance(base_data, Mapping)
        else _EMPTY_IDENTITY
    )
    branch_data: Any = None
    with contextlib.suppress(yaml.YAMLError):
        branch_data = load_yaml_12(all_on)
    if (
        not isinstance(branch_data, dict)
        or _duplicate_identity_count(all_on, renderer, watched_keys)
        > _duplicate_identity_count(stripped, renderer, watched_keys)
        or _extract_resource_identity(
            branch_data, renderer, watched_keys=watched_keys
        )
        != base_ids
    ):
        raise ConditionalSyntaxError(
            IDENTITY_COND_ERROR_TEMPLATE.format(dyn_kind)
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
    rendered_key = renderer.render_config(raw_key, cfg_path)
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
) -> tuple[set[str], IdentitySnapshot]:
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
    display = fields.get(DISPLAY_NAME_KEYS[0])
    if collection == TOOLS_DIR:
        has_display = isinstance(display, str) and bool(display)
        ids.update(
            _container_identity_ids(
                tuple(container_pairs), has_display=has_display
            )
        )
    return ids, _build_identity_snapshot(
        fields, _ordered_containers(found_containers)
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
    expected_resource_ids: dict[Path, IdentitySnapshot],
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
) -> tuple[set[str], IdentitySnapshot | None] | None:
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
    expected_resource_ids: dict[Path, IdentitySnapshot],
) -> None:
    """Validate dynamic conditionals (raw or escaped) and record ID."""
    if rel_path in expected_resource_ids:
        return
    if (col := _resource_collection(rel_path)) is None:
        return
    if not _dynamic_kind(raw_text) and "\\" not in raw_text:
        return
    prelim = replace(renderer, allow_resource_conditionals=False)
    res = read_entry_identities(path, prelim, col, allow_token_error=False)
    if res is not None and res[1] is not None:
        expected_resource_ids[rel_path] = res[1]
