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

"""Statement and control-flow executor composed into ModuleAnalyzer."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.types import (
    EMPTY_VALUE,
    GUARDED_KEYS_KEY,
    OTHER_VALUE,
    ROOT_STATE,
    UNCOMMITTED_WRITES_KEY,
    UNKNOWN_VALUE,
    AbstractValue,
    BoundDictKeys,
    DictEntry,
    DictKeysIter,
    Env,
    FuncRef,
    SemanticTag,
    StateRef,
    ValueKind,
    make_value,
    merge_bitor_values,
    tags_of,
)

if TYPE_CHECKING:
    from cxas_scrapi.utils.lint_rules._flow.analyzer import ModuleAnalyzer

_TRY_TYPES: tuple[type[ast.stmt], ...] = (
    (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
)


def _pattern_names(pattern: ast.pattern) -> set[str]:
    """Return variable names bound by a structural ``match`` pattern."""
    names: set[str] = set()
    if isinstance(pattern, ast.MatchAs):
        if pattern.name:
            names.add(pattern.name)
        if pattern.pattern is not None:
            names.update(_pattern_names(pattern.pattern))
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name:
            names.add(pattern.name)
    elif isinstance(pattern, ast.MatchMapping):
        if pattern.rest:
            names.add(pattern.rest)
        for sub in pattern.patterns:
            names.update(_pattern_names(sub))
    elif isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        for sub in pattern.patterns:
            names.update(_pattern_names(sub))
    elif isinstance(pattern, ast.MatchClass):
        for sub in (*pattern.patterns, *pattern.kwd_patterns):
            names.update(_pattern_names(sub))
    return names


def _is_irrefutable_pattern(pattern: ast.pattern) -> bool:
    """Return True when a match pattern unconditionally matches any subject."""
    if isinstance(pattern, ast.MatchAs):
        return pattern.pattern is None
    if isinstance(pattern, ast.MatchOr):
        return any(_is_irrefutable_pattern(sub) for sub in pattern.patterns)
    return False


class StatementExecutor:
    """Executes Python AST statement blocks and control-flow constructs."""

    def __init__(self, analyzer: ModuleAnalyzer) -> None:
        self._analyzer = analyzer

    def bind_target(
        self,
        target: Any,
        rhs: Any,
        val: AbstractValue,
        env: Env,
        elts: list[AbstractValue] | None = None,
    ) -> None:
        """Bind an assignment target (name, subscript, or unpacked sequence)."""
        if isinstance(target, ast.Name):
            env[target.id] = val
        elif isinstance(target, ast.Starred):
            self.bind_target(target.value, None, OTHER_VALUE, env)
        elif isinstance(target, ast.Subscript):
            self._analyzer.state_ops.write_subscript(
                target,
                env,
                self._analyzer.eval_expr,
                SemanticTag.MASKED in val,
            )
        elif isinstance(target, (ast.Tuple, ast.List)):
            can_unpack = (
                isinstance(rhs, (ast.Tuple, ast.List))
                and len(target.elts) == len(rhs.elts)
                and not any(
                    isinstance(item, ast.Starred)
                    for item in (*target.elts, *rhs.elts)
                )
            )
            if can_unpack:
                vals = (
                    elts
                    if elts is not None
                    else [self._analyzer.eval_expr(r, env) for r in rhs.elts]
                )
                rhs_items = rhs.elts
            else:
                vals = [UNKNOWN_VALUE] * len(target.elts)
                rhs_items = [None] * len(target.elts)
            for tgt_el, rhs_el, el_val in zip(
                target.elts, rhs_items, vals, strict=True
            ):
                self.bind_target(tgt_el, rhs_el, el_val, env)

    def exec_block(self, stmts: list[Any], env: Env) -> Env | None:
        """Execute ``stmts`` sequentially, returning live exit env or None."""
        cur: Env | None = env
        for stmt in stmts:
            if cur is None:
                break
            if self._analyzer.try_snapshot is not None:
                self._analyzer.record_try_snapshot(cur)
            cur = self._exec_stmt(stmt, cur)

        if cur is not None and self._analyzer.try_snapshot is not None:
            self._analyzer.record_try_snapshot(cur)
        return cur

    def _exec_stmt(self, stmt: Any, cur: Env) -> Env | None:
        if (
            isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and stmt.value is not None
        ):
            self._exec_assign(stmt, cur)
            return cur
        if isinstance(stmt, ast.AugAssign):
            self._exec_aug_assign(stmt, cur)
            return cur
        if isinstance(stmt, ast.Delete):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Subscript):
                    self._analyzer.state_ops.write_subscript(
                        tgt, cur, self._analyzer.eval_expr, is_delete=True
                    )
            return cur
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            cur[stmt.name] = (
                OTHER_VALUE
                if isinstance(stmt, ast.ClassDef)
                else make_value(
                    ValueKind.OTHER, FuncRef(stmt, is_module_level=False)
                )
            )
            return cur
        if isinstance(stmt, ast.Return):
            self._exec_return(stmt, cur)
            return None
        if isinstance(stmt, ast.Raise):
            if stmt.exc is not None:
                self._analyzer.eval_expr(stmt.exc, cur)
            return None
        if isinstance(stmt, (ast.Break, ast.Continue)):
            slot = (
                self._analyzer.breaks
                if isinstance(stmt, ast.Break)
                else self._analyzer.continues
            )
            if slot is not None:
                slot.append(dict(cur))
            return None
        if isinstance(stmt, (ast.Expr, ast.Assert)):
            expr = stmt.value if isinstance(stmt, ast.Expr) else stmt.test
            self._analyzer.eval_expr(expr, cur)
            if isinstance(stmt, ast.Assert):
                return self._analyzer.narrow_env(expr, cur, True)
            return cur
        if isinstance(stmt, ast.If):
            return self._exec_if(stmt, cur)
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            return self._exec_loop(stmt, cur)
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._analyzer.eval_expr(item.context_expr, cur)
                self.bind_target(item.optional_vars, None, UNKNOWN_VALUE, cur)
            return self.exec_block(stmt.body, cur)
        if isinstance(stmt, _TRY_TYPES):
            return self._exec_try(stmt, cur)
        if isinstance(stmt, ast.Match):
            return self._exec_match(stmt, cur)
        return cur

    def _exec_return(self, stmt: ast.Return, cur: Env) -> None:
        ret_val = self._analyzer.eval_expr(stmt.value, cur)
        snapped = (
            self._analyzer.snap_closures(ret_val, cur)
            if self._analyzer.snap_returns
            else ret_val
        )
        self._analyzer.returns.append((stmt.lineno, snapped))
        if self._analyzer.return_writes is not None:
            self._analyzer.return_writes.update(
                cur.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE)
            )

    def _exec_assign(self, stmt: ast.Assign | ast.AnnAssign, cur: Env) -> None:
        assert stmt.value is not None
        if isinstance(stmt.value, (ast.Tuple, ast.List)):
            el_vals = [
                self._analyzer.eval_expr(
                    el.value if isinstance(el, ast.Starred) else el, cur
                )
                for el in stmt.value.elts
            ]
            has_mask = any(SemanticTag.MASKED in v for v in el_vals)
            rhs_val = (
                make_value(ValueKind.OTHER, SemanticTag.MASKED)
                if has_mask
                else OTHER_VALUE
            )
            packed = (
                None
                if any(isinstance(el, ast.Starred) for el in stmt.value.elts)
                else el_vals
            )
        else:
            rhs_val = self._analyzer.eval_expr(stmt.value, cur)
            packed = None

        targets = (
            stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        )
        for tgt in targets:
            self.bind_target(tgt, stmt.value, rhs_val, cur, packed)

    def _exec_aug_assign(self, stmt: ast.AugAssign, cur: Env) -> None:
        rhs_val = self._analyzer.eval_expr(stmt.value, cur)
        if isinstance(stmt.target, ast.Subscript):
            self._analyzer.eval_expr(stmt.target, cur)
            self._analyzer.state_ops.write_subscript(
                stmt.target,
                cur,
                self._analyzer.eval_expr,
                SemanticTag.MASKED in rhs_val,
            )
            return
        if isinstance(stmt.op, ast.BitOr):
            target_val = self._analyzer.eval_expr(stmt.target, cur)
            state_keys = [ref.key for ref in tags_of(target_val, StateRef)]
            if state_keys:
                self._analyzer.state_ops.update_state(
                    cur, state_keys, [rhs_val], [], stmt.lineno
                )
                return
        if isinstance(stmt.target, ast.Name):
            prev_val = cur.get(
                stmt.target.id,
                self._analyzer.module_env.get(stmt.target.id, UNKNOWN_VALUE),
            )
            cur[stmt.target.id] = (
                merge_bitor_values(prev_val, rhs_val)
                if isinstance(stmt.op, ast.BitOr)
                else OTHER_VALUE
            )

    def _exec_if(self, stmt: ast.If, cur: Env) -> Env | None:
        self._analyzer.eval_expr(stmt.test, cur)
        if isinstance(stmt.test, ast.Constant):
            branch = stmt.body if stmt.test.value else stmt.orelse
            return self.exec_block(branch, cur)
        return self._analyzer.join_envs(
            [
                self.exec_block(
                    stmt.body, self._analyzer.narrow_env(stmt.test, cur, True)
                ),
                self.exec_block(
                    stmt.orelse,
                    self._analyzer.narrow_env(stmt.test, cur, False),
                ),
            ]
        )

    def _exec_match(self, stmt: ast.Match, cur: Env) -> Env | None:
        self._analyzer.eval_expr(stmt.subject, cur)
        branches: list[Env | None] = []
        exhaustive = False
        for case in stmt.cases:
            case_env = dict(cur)
            for bound_name in _pattern_names(case.pattern):
                case_env[bound_name] = UNKNOWN_VALUE
            if case.guard is not None:
                self._analyzer.eval_expr(case.guard, case_env)
                case_env = self._analyzer.narrow_env(case.guard, case_env, True)
            branches.append(self.exec_block(case.body, case_env))
            if case.guard is None and _is_irrefutable_pattern(case.pattern):
                exhaustive = True
                break
        if not exhaustive:
            branches.append(dict(cur))
        return self._analyzer.join_envs(branches)

    def _exec_loop(
        self, stmt: ast.For | ast.AsyncFor | ast.While, cur: Env
    ) -> Env | None:
        is_while = isinstance(stmt, ast.While)
        iter_val = (
            UNKNOWN_VALUE
            if is_while
            else self._analyzer.eval_expr(stmt.iter, cur)
        )
        if not is_while and ROOT_STATE in iter_val:
            self._analyzer.result.all_reads.add("*")

        prev_breaks = self._analyzer.breaks
        prev_continues = self._analyzer.continues
        self._analyzer.breaks = []
        self._analyzer.continues = []
        loop_env = dict(cur)

        # Two iterations suffice to propagate loop-carried state writes and
        # types across our finite abstract domain without widening blowup.
        for _ in range(2):
            if isinstance(stmt, ast.While):
                self._analyzer.eval_expr(stmt.test, loop_env)
                iter_env = self._analyzer.narrow_env(stmt.test, loop_env, True)
            else:
                iter_env = dict(loop_env)
                self._bind_for_target(stmt.target, iter_val, iter_env)
            self._analyzer.continues.clear()
            body_end = self.exec_block(stmt.body, iter_env)
            next_env = (
                self._analyzer.join_envs(
                    [loop_env, body_end, *self._analyzer.continues]
                )
                or loop_env
            )
            if next_env == loop_env:
                break
            loop_env = next_env

        breaks = self._analyzer.breaks
        self._analyzer.breaks = prev_breaks
        self._analyzer.continues = prev_continues

        if isinstance(stmt, ast.While):
            orelse_end = (
                None
                if (isinstance(stmt.test, ast.Constant) and stmt.test.value)
                else self.exec_block(
                    stmt.orelse,
                    self._analyzer.narrow_env(stmt.test, loop_env, False),
                )
            )
        else:
            orelse_end = self.exec_block(stmt.orelse, dict(loop_env))
        return self._analyzer.join_envs([*breaks, orelse_end])

    def _bind_for_target(
        self, target: Any, iter_val: AbstractValue, env: Env
    ) -> None:
        key_iters = tags_of(iter_val, DictKeysIter)
        items_keys = [ki.keys for ki in key_iters if ki.yields_items]
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and len(target.elts) == 2
            and items_keys
        ):
            self.bind_target(
                target.elts[0],
                None,
                make_value(
                    ValueKind.OTHER,
                    BoundDictKeys(frozenset().union(*items_keys)),
                ),
                env,
            )
            self.bind_target(target.elts[1], None, UNKNOWN_VALUE, env)
            return

        plain_keys = [ki.keys for ki in key_iters if not ki.yields_items]
        if plain_keys:
            self.bind_target(
                target,
                None,
                make_value(
                    ValueKind.OTHER,
                    BoundDictKeys(frozenset().union(*plain_keys)),
                ),
                env,
            )
            return

        if ValueKind.DICT in iter_val:
            entries = tags_of(iter_val, DictEntry)
            if entries and not any(e.key == "*" for e in entries):
                lit_keys = frozenset(e.key for e in entries if e.key)
                if lit_keys:
                    self.bind_target(
                        target,
                        None,
                        make_value(ValueKind.OTHER, BoundDictKeys(lit_keys)),
                        env,
                    )
                    return

        self.bind_target(target, None, UNKNOWN_VALUE, env)

    def _exec_try(self, stmt: Any, cur: Env) -> Env | None:
        catches_key = any(
            handler.type is None
            or any(
                getattr(exc, "id", "")
                in {"KeyError", "Exception", "LookupError"}
                for exc in getattr(handler.type, "elts", [handler.type])
            )
            for handler in stmt.handlers
        )
        had_wild = "*" in cur.get(GUARDED_KEYS_KEY, ())
        prev_snap = self._analyzer.try_snapshot
        self._analyzer.try_snapshot = [dict(cur)]
        body_in = (
            {
                **cur,
                GUARDED_KEYS_KEY: cur.get(GUARDED_KEYS_KEY, EMPTY_VALUE)
                | {"*"},
            }
            if catches_key
            else dict(cur)
        )
        body_end = self.exec_block(stmt.body, body_in)
        snap_env = self._analyzer.try_snapshot[0]
        self._analyzer.try_snapshot = prev_snap

        if catches_key and not had_wild and body_end is not None:
            body_end[GUARDED_KEYS_KEY] = body_end.get(
                GUARDED_KEYS_KEY, EMPTY_VALUE
            ) - {"*"}
        if self._analyzer.try_snapshot is not None and snap_env is not None:
            self._analyzer.record_try_snapshot(snap_env)

        exc_env = self._analyzer.join_envs([snap_env, body_end]) or dict(cur)
        branches: list[Env | None] = [
            self.exec_block(stmt.orelse, body_end)
            if body_end is not None
            else None
        ]
        for handler in stmt.handlers:
            h_env = (
                {**exc_env, handler.name: UNKNOWN_VALUE}
                if handler.name
                else dict(exc_env)
            )
            branches.append(self.exec_block(handler.body, h_env))
        merged = self._analyzer.join_envs(branches)
        if not stmt.finalbody:
            return merged
        fin_end = self.exec_block(
            stmt.finalbody, dict(exc_env if merged is None else merged)
        )
        return fin_end if merged is not None and fin_end is not None else None
