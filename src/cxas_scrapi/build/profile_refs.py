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

"""AST checks for Python ``profile`` and legacy ``profile_*`` variable refs."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Mapping
from typing import Any

from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.utils.python_ast import parse_ast

__all__ = [
    "KNOWN_PROFILE_KEYS",
    "KNOWN_PROFILE_OPTIONAL_KEYS",
    "PROFILE_FIELD_ASSISTANT_TITLE",
    "PROFILE_FIELD_CHANNEL",
    "PROFILE_FIELD_DISPLAY_NAME",
    "PROFILE_FIELD_ENVIRONMENT",
    "PROFILE_FIELD_ID",
    "PROFILE_FIELD_LEGAL_ENTITY",
    "PROFILE_FIELD_LEXICON",
    "PROFILE_FIELD_TONE_GUIDELINES",
    "PROFILE_FIELD_URLS",
    "PROFILE_VAR_NAME",
    "PROFILE_VAR_PREFIX",
    "check_profile_source",
]

PROFILE_VAR_NAME, PROFILE_VAR_PREFIX = "profile", "profile_"
PROFILE_FIELD_ID, PROFILE_FIELD_DISPLAY_NAME = "id", "display_name"
PROFILE_FIELD_ENVIRONMENT, PROFILE_FIELD_CHANNEL = "environment", "channel"
PROFILE_FIELD_ASSISTANT_TITLE = "assistant_title"
PROFILE_FIELD_LEGAL_ENTITY = "legal_entity"
PROFILE_FIELD_TONE_GUIDELINES = "tone_guidelines"
PROFILE_FIELD_LEXICON, PROFILE_FIELD_URLS = "lexicon", "urls"

KNOWN_PROFILE_OPTIONAL_KEYS = frozenset(
    (
        PROFILE_FIELD_ASSISTANT_TITLE,
        PROFILE_FIELD_LEGAL_ENTITY,
        PROFILE_FIELD_TONE_GUIDELINES,
    )
)
KNOWN_PROFILE_KEYS = KNOWN_PROFILE_OPTIONAL_KEYS | frozenset(
    (
        PROFILE_FIELD_ID,
        PROFILE_FIELD_DISPLAY_NAME,
        PROFILE_FIELD_ENVIRONMENT,
        PROFILE_FIELD_CHANNEL,
        PROFILE_FIELD_LEXICON,
        PROFILE_FIELD_URLS,
    )
)
_GET_VAR_KWARGS = frozenset(("key", "name", "variable_name"))
_VAR_MAPPING_NAMES = frozenset(("variables", "state"))
_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_Path = tuple[str, ...]
_Cfg = Mapping[str, Any]
_NestedKeys = Mapping[str, frozenset[str]]
_MISSING = object()


def _extract_var_lookup(node: ast.AST) -> str | None:
    arg: ast.AST | None = None
    match node:
        case ast.Call(
            func=ast.Attribute(attr="get_variable")
            | ast.Name(id="get_variable")
        ):
            kws = (k.value for k in node.keywords if k.arg in _GET_VAR_KWARGS)
            arg = node.args[0] if node.args else next(kws, None)
        case (
            ast.Subscript(value=r, slice=a)
            | ast.Call(func=ast.Attribute(value=r, attr="get"), args=[a, *_])
        ) if (isinstance(r, ast.Name) and r.id in _VAR_MAPPING_NAMES) or (
            isinstance(r, ast.Attribute) and r.attr in _VAR_MAPPING_NAMES
        ):
            arg = a
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value


def _key_access(node: ast.AST) -> tuple[ast.expr, str, bool, bool] | None:
    match node:
        case ast.Subscript(
            value=r,
            slice=ast.Constant(value=str() as k),
            ctx=(ast.Load() | ast.Store()) as c,
        ):
            return r, k, isinstance(c, ast.Store), False
        case ast.Call(
            func=ast.Attribute(value=r, attr="get"),
            args=[ast.Constant(value=str() as k), *_],
        ):
            return r, k, False, True


def _is_empty_dict(node: ast.AST) -> bool:
    match node:
        case (
            ast.Dict(keys=[])
            | ast.Call(func=ast.Name(id="dict"), args=[], keywords=[])
        ):
            return True
    return False


def _resolve_path(node: ast.AST, binds: dict[str, _Path]) -> _Path | None:
    if _extract_var_lookup(node) == PROFILE_VAR_NAME:
        return ()
    if isinstance(node, ast.Name):
        return binds.get(node.id)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        vals = node.values
        paths = {_resolve_path(v, binds) for v in vals if not _is_empty_dict(v)}
        return next(iter(paths)) if len(paths) == 1 else None
    if (op := _key_access(node)) is not None:
        base = _resolve_path(op[0], binds)
        return (*base, op[1]) if base is not None else None


def _scope_nodes(scope: ast.AST) -> list[ast.AST]:
    out: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        out.append(node)
        if not isinstance(node, _SCOPE_NODES):
            stack.extend(ast.iter_child_nodes(node))
    return out


def _bound_name(node: ast.AST) -> str | None:
    match node:
        case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
            return name
        case ast.alias(name=raw, asname=alias):
            return alias or raw.split(".", 1)[0]
        case _:
            val = getattr(node, "name", None) or getattr(node, "rest", None)
            return val if isinstance(val, str) else None


def _resolve_bindings(nodes: list[ast.AST]) -> dict[str, _Path]:
    counts = Counter(n for nd in nodes if (n := _bound_name(nd)))
    rhs_map: dict[str, ast.expr] = {}
    for nd in nodes:
        match nd:
            case (
                ast.Assign(targets=[ast.Name(id=n)], value=rhs)
                | ast.AnnAssign(target=ast.Name(id=n), value=ast.expr() as rhs)
            ) if counts[n] == 1:
                rhs_map[n] = rhs
    binds: dict[str, _Path] = {}
    while step := {
        n: p
        for n, rhs in rhs_map.items()
        if n not in binds and (p := _resolve_path(rhs, binds)) is not None
    }:
        binds.update(step)
    return binds


def _update_writes(node: ast.Call) -> tuple[list[str], bool]:
    keys = [kw.arg for kw in node.keywords if kw.arg is not None]
    dynamic = len(keys) != len(node.keywords)
    for arg in node.args:
        if not isinstance(arg, ast.Dict):
            dynamic = True
            continue
        lit = [
            k.value
            for k in arg.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)
        ]
        keys.extend(lit)
        dynamic = dynamic or len(lit) != len(arg.keys)
    return keys, dynamic


def _written_keys(
    node: ast.AST,
) -> tuple[ast.expr, list[str], list[_Path]] | None:
    match node:
        case ast.Subscript(
            value=r, slice=ast.Constant(value=str() as k), ctx=ast.Store()
        ):
            return r, [k], [(k,)]
        case ast.Call(
            func=ast.Attribute(value=r, attr="setdefault"),
            args=[ast.Constant(value=str() as k), *_],
        ):
            return r, [k], []
        case ast.Call(func=ast.Attribute(value=r, attr="update")):
            keys, dynamic = _update_writes(node)
            muts: list[_Path] = [()] if dynamic else []
            return (r, keys, muts) if (keys or muts) else None


def _collect_written(
    nds: list[ast.AST], binds: dict[str, _Path]
) -> tuple[set[_Path], set[_Path]]:
    written: set[_Path] = set()
    mutated: set[_Path] = set()
    for nd in nds:
        if (w := _written_keys(nd)) and (
            b := _resolve_path(w[0], binds)
        ) is not None:
            written.update((*b, k) for k in w[1])
            mutated.update((*b, *s) for s in w[2])
    return written, mutated


def _validate_var_lookup(ref: str, rel: str, declared: _Cfg) -> None:
    legacy = ref.startswith(PROFILE_VAR_PREFIX)
    if (ref != PROFILE_VAR_NAME and not legacy) or ref in declared:
        return
    hint = (
        f" (profile runtime fields are packed into the '{PROFILE_VAR_NAME}' "
        "OBJECT variable)"
        if legacy
        else ""
    )
    raise BuildError(
        f"{rel}: references undeclared profile variable '{ref}'{hint}."
    )


def _resolve_nested_mapping(prof: _Cfg, base: _Path) -> Any:
    curr: Any = prof
    for part in base:
        if not isinstance(curr, Mapping) or part not in curr:
            return _MISSING
        curr = curr[part]
    return curr


def _validate_key(
    base: _Path, key: str, rel: str, prof: _Cfg, is_get: bool, nk: _NestedKeys
) -> None:
    dotted = ".".join((PROFILE_VAR_NAME, *base, key))
    err = f"{rel}: references undeclared profile key '{dotted}'"
    if not base:
        if key not in KNOWN_PROFILE_KEYS:
            raise BuildError(f"{err}.")
        return
    curr = _resolve_nested_mapping(prof, base)
    if curr is _MISSING:
        return
    if not isinstance(curr, Mapping):
        parent = ".".join((PROFILE_VAR_NAME, *base))
        raise BuildError(f"{err} ('{parent}' is not an object).")
    known = nk.get(base[0], ()) if len(base) == 1 else ()
    if not is_get and key not in curr and key not in known:
        raise BuildError(f"{err}.")


def _check_scope(scope: ast.AST, rel: str, prof: _Cfg, nk: _NestedKeys) -> None:
    nodes = _scope_nodes(scope)
    binds = _resolve_bindings(nodes)
    written, mutated = _collect_written(nodes, binds)
    for nd in nodes:
        if (op := _key_access(nd)) is None or op[2]:
            continue
        base = _resolve_path(op[0], binds)
        if (
            base is not None
            and (*base, op[1]) not in written
            and not any(base[:i] in mutated for i in range(len(base) + 1))
        ):
            _validate_key(base, op[1], rel, prof, op[3], nk)


def check_profile_source(
    source: str,
    rel: str,
    declared_defaults: _Cfg,
    *,
    known_nested_keys: _NestedKeys | None = None,
) -> None:
    """Validate ``profile`` / ``profile_*`` lookups and key accesses."""
    if (tree := parse_ast(source)) is None:
        return
    for nd in ast.walk(tree):
        if (ref := _extract_var_lookup(nd)) is not None:
            _validate_var_lookup(ref, rel, declared_defaults)
    if isinstance(raw := declared_defaults.get(PROFILE_VAR_NAME), Mapping):
        nk = known_nested_keys or {}
        for scope in (
            tree,
            *(n for n in ast.walk(tree) if isinstance(n, _SCOPE_NODES)),
        ):
            _check_scope(scope, rel, raw, nk)
