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

"""Function, closure, tool, regex, and method call evaluation helpers."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.masking import (
    is_mask_name,
    is_mask_replacement,
    re_sub_repl_value,
)
from cxas_scrapi.utils.lint_rules._flow.state_ops import STATE_OPS
from cxas_scrapi.utils.lint_rules._flow.types import (
    DICT_VALUE,
    EMPTY_VALUE,
    INVALID_BEFORE_TOOL_KINDS,
    OTHER_VALUE,
    PRIMITIVE_TYPES,
    ROOT_STATE,
    UNCOMMITTED_WRITES_KEY,
    UNKNOWN_VALUE,
    AbstractValue,
    DictEntry,
    DictKeysIter,
    Env,
    FuncRef,
    SemanticTag,
    StateRef,
    StateValue,
    ToolCallable,
    ToolNamespace,
    TruthyGuard,
    ValueKind,
    make_value,
    str_literal,
    tags_of,
)

if TYPE_CHECKING:
    from cxas_scrapi.utils.lint_rules._flow.analyzer import ModuleAnalyzer

_NORM_METHODS: frozenset[str] = frozenset(
    {"strip", "lstrip", "rstrip", "lower", "upper"}
)
_STR_METHODS: frozenset[str] = frozenset(
    {
        "encode",
        "endswith",
        "join",
        "lower",
        "lstrip",
        "rstrip",
        "split",
        "splitlines",
        "startswith",
        "strip",
        "title",
        "upper",
        "hexdigest",
        "digest",
    }
)
_NON_DICT_CALLS: frozenset[str] = frozenset(PRIMITIVE_TYPES) | frozenset(
    {"LlmResponse", "bytearray", "frozenset", "len", "repr"}
)
_PURE_INSPECT_BUILTINS: frozenset[str] = frozenset({"id", "isinstance", "type"})
_TRANSFER_CALL_NAMES: frozenset[str] = frozenset(
    {"from_agent_transfer", "AgentTransfer", "transfer_to_agent"}
)


def _record_transfer_call(
    analyzer: ModuleAnalyzer, call: ast.Call, call_name: str
) -> None:
    if call_name not in _TRANSFER_CALL_NAMES:
        return
    target_node = next(
        (
            kw.value
            for kw in call.keywords
            if kw.arg in {"agent", "target_agent"}
        ),
        call.args[0] if call.args else None,
    )
    target_agent = str_literal(target_node) or (
        analyzer.module_strs.get(target_node.id)
        if isinstance(target_node, ast.Name)
        else None
    )
    if target_agent:
        analyzer.result.agent_transfers.add(target_agent)


def _eval_name_call(
    analyzer: ModuleAnalyzer,
    fn: ast.Name,
    call: ast.Call,
    callee: AbstractValue,
    pos_vals: list[AbstractValue],
    kw_vals: list[tuple[str | None, AbstractValue]],
) -> AbstractValue:
    if fn.id == "bool" and len(pos_vals) == 1:
        return OTHER_VALUE | frozenset(tags_of(pos_vals[0], TruthyGuard))
    if (
        fn.id == "getattr"
        and len(call.args) >= 2
        and (attr_name := str_literal(call.args[1]))
    ):
        if SemanticTag.CONTEXT in pos_vals[0] and attr_name == "state":
            return make_value(ValueKind.UNKNOWN, ROOT_STATE)
        if namespaces := tags_of(pos_vals[0], ToolNamespace):
            return make_value(
                ValueKind.UNKNOWN,
                *(ToolCallable(ns.receiver, attr_name) for ns in namespaces),
            )
        return UNKNOWN_VALUE
    if fn.id == "dict":
        extra_entries = {
            DictEntry(k, m)
            for k, m in analyzer.state_ops.extract_dict_entries(
                pos_vals, kw_vals
            )
        }
        return analyzer.state_ops.make_dict_value(
            [
                (kw.arg, v)
                for kw, (_, v) in zip(call.keywords, kw_vals, strict=True)
                if kw.arg
            ],
            extra_entries,
        )
    if SemanticTag.RE_COMPILE in callee:
        return make_value(ValueKind.UNKNOWN, SemanticTag.RE_PATTERN)
    if SemanticTag.MASKED in callee:
        return make_value(ValueKind.OTHER, SemanticTag.MASKED)
    if SemanticTag.RE_SUB in callee:
        repl_val = re_sub_repl_value(1, pos_vals, kw_vals)
        if is_mask_replacement(call, 1, repl_val):
            return make_value(ValueKind.OTHER, SemanticTag.MASKED)
        return OTHER_VALUE

    base_kind = OTHER_VALUE if fn.id in _NON_DICT_CALLS else UNKNOWN_VALUE
    if is_mask_name(fn.id):
        return base_kind | {SemanticTag.MASKED}
    return base_kind


def _eval_dict_attr_call(
    recv: AbstractValue, recv_id: str, attr: str
) -> AbstractValue | None:
    if (recv_id, attr) == ("dict", "fromkeys") or (
        ValueKind.DICT in recv
        and not (recv & INVALID_BEFORE_TOOL_KINDS)
        and attr == "copy"
    ):
        return DICT_VALUE
    if ValueKind.DICT in recv and attr in {"items", "keys"}:
        entries = tags_of(recv, DictEntry)
        if entries and not any(e.key == "*" for e in entries):
            lit_keys = frozenset(e.key for e in entries if e.key)
            if lit_keys:
                return make_value(
                    ValueKind.OTHER,
                    DictKeysIter(lit_keys, yields_items=(attr == "items")),
                )
    return None


def _eval_attr_call(
    analyzer: ModuleAnalyzer,
    fn: ast.Attribute,
    call: ast.Call,
    pos_vals: list[AbstractValue],
    kw_vals: list[tuple[str | None, AbstractValue]],
    env: Env,
) -> AbstractValue:
    recv = analyzer.eval_expr(fn.value, env)
    recv_id = getattr(fn.value, "id", "")
    attr = fn.attr

    state_keys = [ref.key for ref in tags_of(recv, StateRef)]
    if attr in STATE_OPS and state_keys:
        return analyzer.state_ops.eval_state_method(
            attr, call, state_keys, pos_vals, kw_vals, env
        )

    if namespaces := tags_of(recv, ToolNamespace):
        analyzer.check_tool_hazard(
            [(ns.receiver, attr) for ns in namespaces],
            env.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE),
            call.lineno,
        )
    if (
        isinstance(fn.value, ast.Name)
        and ValueKind.DICT in recv
        and attr == "update"
    ):
        env[fn.value.id] = recv | frozenset(
            DictEntry(k, m)
            for k, m in analyzer.state_ops.extract_dict_entries(
                pos_vals, kw_vals
            )
        )

    if recv_id in analyzer.re_mods and attr == "compile":
        return make_value(ValueKind.UNKNOWN, SemanticTag.RE_PATTERN)

    if (dict_result := _eval_dict_attr_call(recv, recv_id, attr)) is not None:
        return dict_result

    is_re_sub = attr == "sub" and (
        recv_id in analyzer.re_mods or SemanticTag.RE_PATTERN in recv
    )
    repl_pos = 1 if recv_id in analyzer.re_mods else 0
    is_re_mask = is_re_sub and is_mask_replacement(
        call, repl_pos, re_sub_repl_value(repl_pos, pos_vals, kw_vals)
    )
    is_other = (
        is_re_sub
        or (recv_id, attr) == ("json", "dumps")
        or attr in _STR_METHODS
        or (
            attr in {"capitalize", "decode", "format", "replace"}
            and ValueKind.OTHER in recv
        )
        or (recv == DICT_VALUE and attr in {"keys", "values", "items"})
    )
    result = OTHER_VALUE if is_other else UNKNOWN_VALUE
    if attr in _NORM_METHODS:
        result |= frozenset(tags_of(recv, StateValue))
    if (
        is_re_mask
        or recv_id in analyzer.hash_mods
        or SemanticTag.MASKED in recv
        or is_mask_name(attr)
    ):
        result |= {SemanticTag.MASKED}
    return result


def eval_call(
    analyzer: ModuleAnalyzer, call: ast.Call, env: Env
) -> AbstractValue:
    """Evaluate a call AST node including helpers, closures, and tools."""
    pos_vals = [
        analyzer.eval_expr(
            arg.value if isinstance(arg, ast.Starred) else arg, env
        )
        for arg in call.args
    ]
    kw_vals = [
        (kw.arg, analyzer.eval_expr(kw.value, env)) for kw in call.keywords
    ]
    all_arg_tags: set[Any] = set().union(*pos_vals, *(v for _, v in kw_vals))
    fn = call.func
    call_name = getattr(fn, "id", "") or getattr(fn, "attr", "")

    if call_name in analyzer.llm_resp_names or (
        isinstance(fn, ast.Attribute)
        and (
            {getattr(fn.value, "id", ""), getattr(fn.value, "attr", "")}
            & analyzer.llm_resp_names
        )
    ):
        return make_value(ValueKind.LLM_RESPONSE)

    if isinstance(fn, ast.Name):
        callee = env.get(fn.id, analyzer.module_env.get(fn.id, UNKNOWN_VALUE))
    elif isinstance(fn, (ast.Lambda, ast.Call, ast.IfExp)):
        callee = analyzer.eval_expr(fn, env)
    else:
        callee = UNKNOWN_VALUE

    if fn_refs := tags_of(callee, FuncRef):
        snapped_pos = [
            analyzer.snap_closures(v, env)
            for a, v in zip(call.args, pos_vals, strict=True)
            if not isinstance(a, ast.Starred)
        ]
        snapped_kw = {
            k: analyzer.snap_closures(v, env) for k, v in kw_vals if k
        }
        return frozenset().union(
            *(
                analyzer.call_ref(ref, snapped_pos, snapped_kw, env)
                for ref in fn_refs
            )
        )

    if tool_refs := tags_of(callee, ToolCallable):
        analyzer.check_tool_hazard(
            [(tc.receiver, tc.name) for tc in tool_refs],
            env.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE),
            call.lineno,
        )

    _record_transfer_call(analyzer, call, call_name)

    if ROOT_STATE in all_arg_tags and not (
        isinstance(fn, ast.Name) and fn.id in _PURE_INSPECT_BUILTINS
    ):
        analyzer.result.all_reads.add("*")

    if isinstance(fn, ast.Name):
        return _eval_name_call(analyzer, fn, call, callee, pos_vals, kw_vals)
    if isinstance(fn, ast.Attribute):
        return _eval_attr_call(analyzer, fn, call, pos_vals, kw_vals, env)
    return UNKNOWN_VALUE
