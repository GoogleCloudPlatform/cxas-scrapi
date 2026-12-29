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

"""Expression and call abstract evaluator composed into ModuleAnalyzer."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.call_eval import eval_call
from cxas_scrapi.utils.lint_rules._flow.masking import (
    is_mask_literal,
    is_mask_mult_operand,
)
from cxas_scrapi.utils.lint_rules._flow.types import (
    BASE_VALUE_KINDS,
    DICT_VALUE,
    EMPTY_VALUE,
    GUARDED_KEYS_KEY,
    NONE_VALUE,
    OTHER_VALUE,
    ROOT_STATE,
    UNCOMMITTED_WRITES_KEY,
    UNKNOWN_VALUE,
    AbstractValue,
    BoundDictKeys,
    DictEntry,
    Env,
    FuncRef,
    NotNoneGuard,
    SemanticTag,
    StateComparison,
    StateRead,
    StateRef,
    StateValue,
    ToolCallable,
    ToolNamespace,
    TruthyGuard,
    ValueKind,
    make_value,
    merge_bitor_values,
    merge_env_set,
    str_literal,
    tags_of,
)

if TYPE_CHECKING:
    from cxas_scrapi.utils.lint_rules._flow.analyzer import ModuleAnalyzer


class ExpressionEvaluator:
    """Evaluates Python AST expressions into abstract values and effects."""

    def __init__(self, analyzer: ModuleAnalyzer) -> None:
        self._analyzer = analyzer

    def eval_expr(self, node: Any, env: Env) -> AbstractValue:
        """Evaluate an AST expression node in ``env``."""
        if node is None:
            return NONE_VALUE
        if isinstance(node, ast.Constant):
            return self._eval_constant(node)
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            return self._analyzer.module_env.get(node.id, UNKNOWN_VALUE)
        if isinstance(node, ast.Await):
            return self.eval_expr(node.value, env)
        if isinstance(node, ast.Lambda):
            return make_value(ValueKind.OTHER, FuncRef(node, False))
        if isinstance(node, ast.UnaryOp):
            self.eval_expr(node.operand, env)
            return OTHER_VALUE
        if isinstance(node, ast.NamedExpr):
            val = self.eval_expr(node.value, env)
            env[node.target.id] = val
            return val
        if isinstance(node, ast.Dict):
            return self._eval_dict(node, env)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.JoinedStr)):
            return self._eval_collection(node, env)
        if isinstance(
            node, (ast.DictComp, ast.ListComp, ast.SetComp, ast.GeneratorExp)
        ):
            return self._eval_comprehension(node, env)
        if isinstance(node, ast.Attribute):
            return self._eval_attribute(node, env)
        if isinstance(node, ast.Subscript):
            return self._eval_subscript(node, env)
        if isinstance(node, ast.Compare):
            return self._eval_compare(node, env)
        if isinstance(node, ast.BinOp):
            return self._eval_binop(node, env)
        if isinstance(node, ast.IfExp):
            return self._eval_ifexp(node, env)
        if isinstance(node, ast.BoolOp):
            return self._eval_boolop(node, env)
        if isinstance(node, ast.Call):
            return eval_call(self._analyzer, node, env)
        return UNKNOWN_VALUE

    def _eval_constant(self, node: ast.Constant) -> AbstractValue:
        raw = node.value
        if raw is None:
            return NONE_VALUE
        if isinstance(raw, str) and is_mask_literal(raw):
            return make_value(ValueKind.OTHER, SemanticTag.MASKED)
        return OTHER_VALUE

    def _eval_collection(
        self,
        node: ast.List | ast.Tuple | ast.Set | ast.JoinedStr,
        env: Env,
    ) -> AbstractValue:
        items = (
            [
                v.value if isinstance(v, ast.FormattedValue) else v
                for v in node.values
            ]
            if isinstance(node, ast.JoinedStr)
            else node.elts
        )
        has_mask = False
        for item in items:
            expr = item.value if isinstance(item, ast.Starred) else item
            if SemanticTag.MASKED in self.eval_expr(expr, env):
                has_mask = True
        if has_mask:
            return make_value(ValueKind.OTHER, SemanticTag.MASKED)
        return OTHER_VALUE

    def _eval_comprehension(
        self,
        node: ast.DictComp | ast.ListComp | ast.SetComp | ast.GeneratorExp,
        env: Env,
    ) -> AbstractValue:
        for gen in node.generators:
            if ROOT_STATE in self.eval_expr(gen.iter, env):
                self._analyzer.result.all_reads.add("*")
            for cond in gen.ifs:
                self.eval_expr(cond, env)
        targets = (
            (node.key, node.value)
            if isinstance(node, ast.DictComp)
            else (node.elt,)
        )
        for tgt in targets:
            self.eval_expr(tgt, env)
        return DICT_VALUE if isinstance(node, ast.DictComp) else OTHER_VALUE

    def _eval_attribute(self, node: ast.Attribute, env: Env) -> AbstractValue:
        if getattr(node.value, "id", "") in self._analyzer.hash_mods:
            recv = make_value(ValueKind.UNKNOWN, SemanticTag.MASKED)
        else:
            recv = self.eval_expr(node.value, env)
        if namespaces := tags_of(recv, ToolNamespace):
            return make_value(
                ValueKind.UNKNOWN,
                *(ToolCallable(ns.receiver, node.attr) for ns in namespaces),
            )
        if node.attr == "state" and SemanticTag.CONTEXT in recv:
            return make_value(ValueKind.UNKNOWN, ROOT_STATE)
        if SemanticTag.MASKED in recv:
            return make_value(ValueKind.UNKNOWN, SemanticTag.MASKED)
        return UNKNOWN_VALUE

    def _eval_binop(self, node: ast.BinOp, env: Env) -> AbstractValue:
        left_val = self.eval_expr(node.left, env)
        right_val = self.eval_expr(node.right, env)
        masked = SemanticTag.MASKED in (left_val | right_val) or (
            isinstance(node.op, ast.Mult)
            and (
                is_mask_mult_operand(node.left)
                or is_mask_mult_operand(node.right)
            )
        )
        base_val = (
            merge_bitor_values(left_val, right_val)
            if isinstance(node.op, ast.BitOr)
            else OTHER_VALUE
        )
        return base_val | ({SemanticTag.MASKED} if masked else EMPTY_VALUE)

    def _eval_ifexp(self, node: ast.IfExp, env: Env) -> AbstractValue:
        self.eval_expr(node.test, env)
        if isinstance(node.test, ast.Constant):
            branch = node.body if node.test.value else node.orelse
            return self.eval_expr(branch, env)
        true_env = self._analyzer.narrow_env(node.test, env, True)
        false_env = self._analyzer.narrow_env(node.test, env, False)
        merged_val = self.eval_expr(node.body, true_env) | self.eval_expr(
            node.orelse, false_env
        )
        merge_env_set(
            env,
            UNCOMMITTED_WRITES_KEY,
            true_env.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE)
            | false_env.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE),
        )
        return merged_val

    def _eval_dict(self, node: ast.Dict, env: Env) -> AbstractValue:
        pairs: list[tuple[str | None, AbstractValue]] = []
        extra: set[Any] = set()
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            v_abs = self.eval_expr(v_node, env)
            if k_node is None:
                if ROOT_STATE in v_abs:
                    self._analyzer.result.all_reads.add("*")
                extra.update(
                    tags_of(v_abs, DictEntry) or (DictEntry("*", False),)
                )
            else:
                self.eval_expr(k_node, env)
                pairs.append((str_literal(k_node), v_abs))
        return self._analyzer.state_ops.make_dict_value(pairs, extra)

    def _eval_subscript(self, node: ast.Subscript, env: Env) -> AbstractValue:
        base_val = self.eval_expr(node.value, env)
        self.eval_expr(node.slice, env)
        state_refs = tags_of(base_val, StateRef)
        if state_refs:
            key = str_literal(node.slice)
            guards = env.get(GUARDED_KEYS_KEY, EMPTY_VALUE)
            for ref in state_refs:
                self._analyzer.result.all_reads.add(ref.key or (key or "*"))
                if ref.key is None and key:
                    if "*" in guards:
                        # Successful read inside `try ... except KeyError`
                        # proves the key exists for subsequent lines.
                        merge_env_set(env, GUARDED_KEYS_KEY, {key})
                    elif key not in guards:
                        self._analyzer.result.state_reads.append(
                            StateRead(
                                key=key,
                                rel_path=self._analyzer.rel_path,
                                line=node.lineno,
                            )
                        )
            extra_tags: list[Any] = [
                StateRef(ref.key or (key or "*")) for ref in state_refs
            ]
            if ROOT_STATE in state_refs and key:
                extra_tags.append(StateValue(key))
            return make_value(ValueKind.UNKNOWN, *extra_tags)

        base_kind = (
            OTHER_VALUE if isinstance(node.slice, ast.Slice) else UNKNOWN_VALUE
        )
        if SemanticTag.MASKED in base_val:
            return base_kind | {SemanticTag.MASKED}
        return base_kind

    def _eval_compare(self, node: ast.Compare, env: Env) -> AbstractValue:
        left_val = self.eval_expr(node.left, env)
        comp_vals = [self.eval_expr(c, env) for c in node.comparators]
        if any(ROOT_STATE in cv for cv in comp_vals):
            if (lit := str_literal(node.left)) is not None:
                self._analyzer.result.all_reads.add(lit)
            elif bound := tags_of(left_val, BoundDictKeys):
                self._analyzer.result.all_reads.update(*(b.keys for b in bound))
            else:
                self._analyzer.result.all_reads.add("*")

        if len(node.comparators) != 1:
            return OTHER_VALUE

        op, right_node = node.ops[0], node.comparators[0]
        if (
            isinstance(op, ast.In)
            and (key := str_literal(node.left))
            and (
                ROOT_STATE in comp_vals[0]
                or SemanticTag.STATE_KEYS in comp_vals[0]
            )
        ):
            return make_value(ValueKind.OTHER, TruthyGuard(key))

        if isinstance(op, (ast.Eq, ast.NotEq)):
            for lhs_v, rhs_n, rhs_v in (
                (left_val, right_node, comp_vals[0]),
                (comp_vals[0], node.left, left_val),
            ):
                if SemanticTag.MASKED in rhs_v or (
                    isinstance(rhs_n, ast.Constant)
                    and (
                        rhs_n.value in (None, "")
                        or isinstance(rhs_n.value, bool)
                    )
                ):
                    continue
                other_keys = frozenset(
                    sv.key for sv in tags_of(rhs_v, StateValue)
                )
                for sv in tags_of(lhs_v, StateValue):
                    self._analyzer.result.state_comparisons.append(
                        StateComparison(
                            key=sv.key,
                            other_keys=other_keys,
                            rel_path=self._analyzer.rel_path,
                            line=node.lineno,
                        )
                    )
        return OTHER_VALUE

    def _eval_boolop(self, node: ast.BoolOp, env: Env) -> AbstractValue:
        is_or = isinstance(node.op, ast.Or)
        acc: set[Any] = set()
        prev_guards = env.get(GUARDED_KEYS_KEY, EMPTY_VALUE)

        def _strip_or_guards(tags_set: set[Any]) -> AbstractValue:
            if not is_or:
                return frozenset(tags_set)
            # `state.get("k") or fallback` can evaluate to a truthy or non-None
            # fallback even when "k" is absent, so drop presence guards.
            return frozenset(
                tag
                for tag in tags_set
                if not isinstance(tag, (TruthyGuard, NotNoneGuard))
            )

        for value_node in node.values[:-1]:
            val = self.eval_expr(value_node, env)
            if isinstance(value_node, ast.Constant):
                const_truth: bool | None = bool(value_node.value)
            elif (val & BASE_VALUE_KINDS) == NONE_VALUE:
                const_truth = False
            else:
                const_truth = None
            if const_truth == is_or:
                env[GUARDED_KEYS_KEY] = prev_guards
                return _strip_or_guards(acc | val)
            if const_truth is None:
                acc.update((val - NONE_VALUE) if is_or else val)
            env[GUARDED_KEYS_KEY] = self._analyzer.narrow_env(
                value_node, env, not is_or
            ).get(GUARDED_KEYS_KEY, EMPTY_VALUE)

        last = self.eval_expr(node.values[-1], env)
        env[GUARDED_KEYS_KEY] = prev_guards
        return _strip_or_guards(acc | last) or UNKNOWN_VALUE
