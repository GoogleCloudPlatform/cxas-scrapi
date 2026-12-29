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

"""Control-flow environment narrowing and branch joining."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.types import (
    BASE_VALUE_KINDS,
    DICT_VALUE,
    EMPTY_VALUE,
    GUARDED_KEYS_KEY,
    NONE_VALUE,
    OTHER_VALUE,
    PRIMITIVE_TYPES,
    ROOT_STATE,
    UNKNOWN_VALUE,
    AbstractValue,
    Env,
    NotNoneGuard,
    SemanticTag,
    TruthyGuard,
    has_falsy_default,
    has_none_default,
    str_literal,
    tags_of,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

_NARROW_TYPE_MAP: dict[str, AbstractValue] = {
    "dict": DICT_VALUE,
    "Mapping": DICT_VALUE,
    "NoneType": NONE_VALUE,
    **dict.fromkeys(PRIMITIVE_TYPES, OTHER_VALUE),
}


def _lookup(name: str, env: Env, module_env: Env | None) -> AbstractValue:
    if name in env:
        return env[name]
    return module_env.get(name, UNKNOWN_VALUE) if module_env else UNKNOWN_VALUE


def _add_guards(env: Env, keys: Iterable[str]) -> Env:
    key_set = set(keys)
    if not key_set:
        return dict(env)
    return {
        **env,
        GUARDED_KEYS_KEY: env.get(GUARDED_KEYS_KEY, EMPTY_VALUE) | key_set,
    }


def _is_root_state_expr(
    node: Any,
    env: Env,
    module_env: Env | None,
    allow_keys_view: bool = False,
) -> bool:
    """Return True when ``node`` refers to ``context.state`` (or `.keys()`)."""
    if isinstance(node, ast.Name):
        val = _lookup(node.id, env, module_env)
        return ROOT_STATE in val or (
            allow_keys_view and SemanticTag.STATE_KEYS in val
        )
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(
            _is_root_state_expr(v, env, module_env, allow_keys_view)
            for v in node.values
        )
    if isinstance(node, ast.Attribute):
        return (
            node.attr == "state"
            and isinstance(node.value, ast.Name)
            and SemanticTag.CONTEXT in _lookup(node.value.id, env, module_env)
        )
    if isinstance(node, ast.Call):
        if (
            allow_keys_view
            and getattr(node.func, "attr", "") == "keys"
            and not node.args
            and _is_root_state_expr(
                getattr(node.func, "value", None), env, module_env
            )
        ):
            return True
        return (
            len(node.args) >= 2
            and getattr(node.func, "id", "") == "getattr"
            and isinstance(node.args[0], ast.Name)
            and SemanticTag.CONTEXT in _lookup(node.args[0].id, env, module_env)
            and str_literal(node.args[1]) == "state"
        )
    return False


def _refine_var(
    env: Env,
    name: str,
    target_kinds: AbstractValue,
    positive: bool,
    module_env: Env | None,
) -> Env:
    """Refine ``name``'s base type kinds while preserving semantic tags."""
    cur_val = _lookup(name, env, module_env)
    extra_guards = (
        [tag.key for tag in tags_of(cur_val, NotNoneGuard)]
        if not positive and target_kinds == NONE_VALUE
        else ()
    )
    semantic_tags = cur_val - BASE_VALUE_KINDS
    cur_kinds = cur_val & BASE_VALUE_KINDS
    if positive:
        if target_kinds == NONE_VALUE:
            refined = NONE_VALUE
        elif cur_kinds >= UNKNOWN_VALUE or not (cur_kinds & target_kinds):
            refined = target_kinds | semantic_tags
        else:
            # Intersect so multi-type checks like isinstance(d, (dict, list))
            # do not widen a statically known dict into OTHER.
            refined = (cur_kinds & target_kinds) | semantic_tags
    else:
        remaining = (cur_kinds - target_kinds) or cur_kinds or UNKNOWN_VALUE
        refined = remaining | semantic_tags
    return {**_add_guards(env, extra_guards), name: refined}


def _narrow_compare(
    test: ast.Compare,
    env: Env,
    truthy: bool,
    module_env: Env | None,
) -> Env:
    if len(test.ops) != 1:
        return dict(env)
    op, right = test.ops[0], test.comparators[0]
    left_none = isinstance(test.left, ast.Constant) and test.left.value is None
    right_none = isinstance(right, ast.Constant) and right.value is None

    if isinstance(op, (ast.Is, ast.IsNot, ast.Eq, ast.NotEq)) and (
        left_none or right_none
    ):
        expr = right if left_none else test.left
        is_eq = isinstance(op, (ast.Is, ast.Eq))
        unwrapped = expr.target if isinstance(expr, ast.NamedExpr) else expr
        if isinstance(unwrapped, ast.Name):
            return _refine_var(
                env, unwrapped.id, NONE_VALUE, is_eq == truthy, module_env
            )
        # Only None-default state.get(...) proves presence under `is not None`;
        # non-None falsy defaults like "" are never None even when absent.
        if (
            is_eq != truthy
            and isinstance(unwrapped, ast.Call)
            and getattr(unwrapped.func, "attr", "") == "get"
            and _is_root_state_expr(
                getattr(unwrapped.func, "value", None), env, module_env
            )
            and has_none_default(unwrapped)
            and (
                key := str_literal(
                    unwrapped.args[0] if unwrapped.args else None
                )
            )
        ):
            return _add_guards(env, (key,))
        return dict(env)

    if (
        isinstance(op, (ast.In, ast.NotIn))
        and isinstance(op, ast.In) == truthy
        and (key := str_literal(test.left))
        and _is_root_state_expr(right, env, module_env, allow_keys_view=True)
    ):
        return _add_guards(env, (key,))

    return dict(env)


def _narrow_call(
    test: ast.Call,
    env: Env,
    truthy: bool,
    module_env: Env | None,
) -> Env:
    fn, args = test.func, test.args
    if len(args) == 1 and getattr(fn, "id", "") == "bool":
        return narrow_env(args[0], env, truthy, module_env)
    if len(args) == 2 and getattr(fn, "id", "") == "isinstance":
        arg0 = args[0].target if isinstance(args[0], ast.NamedExpr) else args[0]
        type_nodes = getattr(args[1], "elts", [args[1]])
        mapped = [
            _NARROW_TYPE_MAP.get(getattr(node, "id", "")) for node in type_nodes
        ]
        if isinstance(arg0, ast.Name) and all(mapped):
            merged = frozenset().union(*(val for val in mapped if val))
            return _refine_var(env, arg0.id, merged, truthy, module_env)
    if (
        truthy
        and getattr(fn, "attr", "") == "get"
        and _is_root_state_expr(getattr(fn, "value", None), env, module_env)
        and has_falsy_default(test)
        and (key := str_literal(args[0] if args else None))
    ):
        return _add_guards(env, (key,))
    return dict(env)


def narrow_env(
    test: Any,
    env: Env,
    truthy: bool,
    module_env: Env | None = None,
) -> Env:
    """Refine ``env`` along the true or false branch of condition ``test``."""
    if isinstance(test, ast.NamedExpr):
        narrowed = narrow_env(test.value, env, truthy, module_env)
        return (
            narrow_env(test.target, narrowed, truthy, module_env)
            if truthy
            else narrowed
        )
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return narrow_env(test.operand, env, not truthy, module_env)
    if isinstance(test, ast.BoolOp):
        if isinstance(test.op, ast.And) == truthy:
            cur = env
            for value in test.values:
                cur = narrow_env(value, cur, truthy, module_env)
            return cur
        branches: list[Env | None] = []
        cur = env
        for value in test.values:
            branches.append(narrow_env(value, cur, truthy, module_env))
            cur = narrow_env(value, cur, not truthy, module_env)
        return join_envs(branches, module_env) or dict(env)
    if truthy and isinstance(test, ast.Name):
        guards = [
            tag.key
            for tag in tags_of(_lookup(test.id, env, module_env), TruthyGuard)
        ]
        return _add_guards(env, guards)
    if isinstance(test, ast.Compare):
        return _narrow_compare(test, env, truthy, module_env)
    if isinstance(test, ast.Call):
        return _narrow_call(test, env, truthy, module_env)
    return dict(env)


def join_envs(
    envs: list[Env | None], module_env: Env | None = None
) -> Env | None:
    """Join live branch environments (MAY variable bindings, MUST guards)."""
    live = [env for env in envs if env is not None]
    if not live:
        return None
    if len(live) == 1:
        return dict(live[0])

    out = dict(live[0])
    out.pop(GUARDED_KEYS_KEY, None)
    for env in live[1:]:
        for key, val in env.items():
            if key == GUARDED_KEYS_KEY:
                continue
            prev = out.get(key)
            if prev is None:
                out[key] = (
                    (module_env[key] | val)
                    if (module_env and key in module_env)
                    else val
                )
            elif prev is not val:
                out[key] = prev | val

    if module_env:
        for key in list(out):
            if key in module_env and any(key not in env for env in live):
                out[key] = out[key] | module_env[key]

    guards = live[0].get(GUARDED_KEYS_KEY, EMPTY_VALUE)
    if guards:
        for env in live[1:]:
            guards = guards & env.get(GUARDED_KEYS_KEY, EMPTY_VALUE)
            if not guards:
                break
        if guards:
            out[GUARDED_KEYS_KEY] = guards
    return out
