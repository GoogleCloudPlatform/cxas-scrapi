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

"""Typed abstract value domain, flow fact dataclasses, and AST helpers."""

from __future__ import annotations

import ast
import warnings
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

T = TypeVar("T")


class ValueKind(str, Enum):
    """Coarse runtime type tracked for abstract expressions."""

    UNKNOWN = "unknown"
    NONE = "none"
    DICT = "dict"
    OTHER = "other"
    LLM_RESPONSE = "llm_response"


class SemanticTag(str, Enum):
    """Scalar semantic markers attached to abstract values."""

    CONTEXT = "context"
    MASKED = "masked"
    STATE_KEYS = "state_keys"
    RE_COMPILE = "re_compile"
    RE_SUB = "re_sub"
    RE_PATTERN = "re_pattern"


@dataclass(frozen=True, slots=True)
class StateRef:
    """Reference to ``context.state`` (``key=None``) or a nested sub-key."""

    key: str | None = None


@dataclass(frozen=True, slots=True)
class StateValue:
    """Value loaded directly from ``state[key]`` or ``state.get(key)``."""

    key: str


@dataclass(frozen=True, slots=True)
class TruthyGuard:
    """A truthy test on this value proves ``key in state``."""

    key: str


@dataclass(frozen=True, slots=True)
class NotNoneGuard:
    """An ``is not None`` test on this value proves ``key in state``."""

    key: str


@dataclass(frozen=True, slots=True)
class DictEntry:
    """Metadata for a dict entry (``key='*'`` unknown, ``key=''`` empty)."""

    key: str
    masked: bool = False


@dataclass(frozen=True, slots=True)
class DictKeysIter:
    """Iterable of known literal keys from ``dict.items()`` or ``.keys()``."""

    keys: frozenset[str]
    yields_items: bool


@dataclass(frozen=True, slots=True)
class BoundDictKeys:
    """Loop variable bound to a known finite set of literal dict keys."""

    keys: frozenset[str]


@dataclass(frozen=True, slots=True)
class ToolNamespace:
    """Namespace object for in-callback tool invocation (``tools``)."""

    receiver: str


@dataclass(frozen=True, slots=True)
class ToolCallable:
    """Bound tool attribute (e.g. ``tools.check_auth``)."""

    receiver: str
    name: str


@dataclass(frozen=True, slots=True)
class FuncRef:
    """Reference to a Python function or lambda, with optional closure env."""

    node: ast.AST
    is_module_level: bool
    captured: tuple[tuple[str, AbstractValue], ...] | None = None


AbstractValue = frozenset[Any]
Env = dict[str, AbstractValue]

UNCOMMITTED_WRITES_KEY = "$writes"
GUARDED_KEYS_KEY = "$guards"
ENV_META_KEYS: frozenset[str] = frozenset(
    {UNCOMMITTED_WRITES_KEY, GUARDED_KEYS_KEY}
)

EMPTY_VALUE: AbstractValue = frozenset()
ROOT_STATE = StateRef(None)
NONE_VALUE: AbstractValue = frozenset({ValueKind.NONE})
DICT_VALUE: AbstractValue = frozenset({ValueKind.DICT})
OTHER_VALUE: AbstractValue = frozenset({ValueKind.OTHER})
UNKNOWN_VALUE: AbstractValue = frozenset({ValueKind.UNKNOWN})
CONTEXT_VALUE: AbstractValue = frozenset(
    {ValueKind.UNKNOWN, SemanticTag.CONTEXT}
)
BASE_VALUE_KINDS: AbstractValue = frozenset(ValueKind)
INVALID_BEFORE_TOOL_KINDS: frozenset[ValueKind] = frozenset(
    {ValueKind.OTHER, ValueKind.LLM_RESPONSE}
)

PRIMITIVE_TYPES: tuple[str, ...] = (
    "bool",
    "bytes",
    "float",
    "int",
    "list",
    "set",
    "str",
    "tuple",
)


@dataclass(frozen=True, slots=True)
class StateRead:
    """Unguarded subscript read of a session state key."""

    key: str
    rel_path: str
    line: int


@dataclass(frozen=True, slots=True)
class StateComparison:
    """Equality comparison involving a session state key."""

    key: str
    other_keys: frozenset[str]
    rel_path: str
    line: int


@dataclass(frozen=True, slots=True)
class ToolHazard:
    """In-callback tool invocation after an uncommitted state write."""

    line: int
    receiver: str
    tool_name: str
    keys: frozenset[str]
    unknown_tool: bool


@dataclass
class FileFlowResult:
    """Collected static control-flow and dataflow facts for one Python file."""

    returns: list[tuple[int, AbstractValue]] = field(default_factory=list)
    state_writes: set[str] = field(default_factory=set)
    masked_keys: set[str] = field(default_factory=set)
    masked_lines: dict[str, int] = field(default_factory=dict)
    state_reads: list[StateRead] = field(default_factory=list)
    state_comparisons: list[StateComparison] = field(default_factory=list)
    tool_hazards: list[ToolHazard] = field(default_factory=list)
    all_reads: set[str] = field(default_factory=set)
    agent_transfers: set[str] = field(default_factory=set)


def parse_source_ast(source: str) -> ast.Module | None:
    """Parse Python source safely, suppressing ``SyntaxWarning``."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(source)
    except SyntaxError:
        return None


def make_value(*items: Any) -> AbstractValue:
    """Construct an ``AbstractValue`` from value kinds and semantic tags."""
    return frozenset(items)


def tags_of(value: AbstractValue, tag_type: type[T]) -> list[T]:
    """Return all tags in ``value`` that are instances of ``tag_type``."""
    return [item for item in value if isinstance(item, tag_type)]


def merge_env_set(env: Env, key: str, values: Any) -> None:
    """Union ``values`` into an environment meta-key (writes or guards)."""
    if values:
        env[key] = env.get(key, EMPTY_VALUE) | values


def str_literal(node: ast.AST | None) -> str | None:
    """Return the string value when ``node`` is a string ``ast.Constant``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def context_param_names(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[str]:
    """Return parameter names treated as callback/tool context objects."""
    params = (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
    return {"callback_context", "context", "tool_context"} | {
        arg.arg
        for arg in params
        if "ctx" in arg.arg.lower() or "context" in arg.arg.lower()
    }


def _default_arg_node(call: ast.Call) -> tuple[bool, ast.AST | None]:
    """Return ``(recognized, default_node)`` for ``dict.get(key, default)``."""
    if call.keywords:
        if len(call.keywords) != 1 or call.keywords[0].arg != "default":
            return False, None
        return True, call.keywords[0].value
    if len(call.args) == 1:
        return True, None
    if len(call.args) >= 2:
        return True, call.args[1]
    return False, None


def has_none_default(call: ast.Call) -> bool:
    """Return True when ``state.get(...)`` omits default or uses ``None``."""
    recognized, default_node = _default_arg_node(call)
    if not recognized:
        return False
    if default_node is None:
        return True
    return isinstance(default_node, ast.Constant) and default_node.value is None


def has_falsy_default(call: ast.Call) -> bool:
    """Return True when ``state.get(...)`` defaults to a falsy literal."""
    recognized, default_node = _default_arg_node(call)
    if not recognized:
        return False
    if default_node is None:
        return True
    return isinstance(default_node, ast.Constant) and not default_node.value


def merge_bitor_values(
    left: AbstractValue, right: AbstractValue
) -> AbstractValue:
    """Abstractly merge types for bitwise-or (``|``) dict merge expressions."""
    combined = left | right
    if ValueKind.DICT not in combined:
        return OTHER_VALUE if ValueKind.OTHER in combined else UNKNOWN_VALUE
    entries = set(tags_of(combined, DictEntry))
    if ValueKind.DICT not in left or ValueKind.DICT not in right:
        entries.add(DictEntry("*", masked=False))
    return DICT_VALUE | frozenset(entries)
