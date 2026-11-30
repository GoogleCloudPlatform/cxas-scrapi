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

"""Shared YAML 1.2 parsing and confined-path helpers."""

from __future__ import annotations

import contextlib
import contextvars
import json
import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator

# Supported CES config file extensions and app filenames (in precedence order).
CONFIG_EXTENSIONS: tuple[str, ...] = (".json", ".yaml", ".yml")
YAML_EXTENSIONS: tuple[str, ...] = (".yaml", ".yml")
APP_CONFIG_FILENAMES: tuple[str, ...] = tuple(
    f"app{ext}" for ext in CONFIG_EXTENSIONS
)

_YAML12_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_USE_YAML12: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "cxas_use_yaml12", default=False
)


@contextlib.contextmanager
def yaml12_context() -> Iterator[None]:
    """Enable YAML 1.2 parsing for ``load_yaml_compat`` within this block."""
    token = _USE_YAML12.set(True)
    try:
        yield
    finally:
        _USE_YAML12.reset(token)


def load_yaml_compat(text: str) -> Any:
    """Parse YAML using YAML 1.2 inside ``yaml12_context()``, else YAML 1.1."""
    loader = Yaml12SafeLoader if _USE_YAML12.get() else yaml.SafeLoader
    return yaml.load(text, Loader=loader)


def load_config_text(path: Path | str, text: str) -> Any:
    """Parse ``text`` as YAML for ``.yaml``/``.yml`` paths, else JSON."""
    if Path(path).suffix.lower() in YAML_EXTENSIONS:
        return load_yaml_compat(text)
    return json.loads(text)


def resolve_confined_path(root: Path, raw_rel: str, *, label: str = "") -> Path:
    """Resolve ``raw_rel`` within ``root``, rejecting traversal and symlinks."""
    ctx = f" in '{label}'" if label else ""
    normalized = raw_rel.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        not normalized
        or Path(raw_rel).is_absolute()
        or normalized.startswith("/")
        or ".." in posix.parts
    ):
        raise ValueError(
            f"Referenced path '{raw_rel}'{ctx} escapes app directory."
        )
    cur = root
    for part in posix.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(
                f"Symlinks are not permitted in referenced path "
                f"'{raw_rel}'{ctx}."
            )
    resolved = cur.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(
            f"Referenced path '{raw_rel}'{ctx} escapes app directory."
        )
    return resolved


class Yaml12SafeLoader(yaml.SafeLoader):
    """YAML 1.2-compatible SafeLoader (only ``true``/``false`` are booleans).

    Prevents YAML 1.1 implicit boolean coercion on values such as country code
    ``NO`` (Norway) or ``ON`` / ``OFF`` / ``YES``.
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
    """YAML 1.2 SafeLoader rejecting duplicate explicit mapping keys.

    Allows standard ``<<: *anchor`` merge-key overrides and nested anchors
    while failing fast on explicit duplicate keys (including inside inline
    merge targets).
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
        self._check_mapping_node(node, deep=deep)
        return super().construct_mapping(node, deep=deep)
