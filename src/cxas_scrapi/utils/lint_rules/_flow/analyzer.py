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

"""Statement, CFG, and interprocedural memoizing analyzer for Python files."""

from __future__ import annotations

import ast
import collections
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.expr_eval import ExpressionEvaluator
from cxas_scrapi.utils.lint_rules._flow.masking import is_mask_name
from cxas_scrapi.utils.lint_rules._flow.narrowing import join_envs, narrow_env
from cxas_scrapi.utils.lint_rules._flow.state_ops import StateOperations
from cxas_scrapi.utils.lint_rules._flow.stmt_exec import StatementExecutor
from cxas_scrapi.utils.lint_rules._flow.types import (
    CONTEXT_VALUE,
    EMPTY_VALUE,
    ENV_META_KEYS,
    GUARDED_KEYS_KEY,
    NONE_VALUE,
    ROOT_STATE,
    UNCOMMITTED_WRITES_KEY,
    UNKNOWN_VALUE,
    AbstractValue,
    Env,
    FileFlowResult,
    FuncRef,
    SemanticTag,
    ToolHazard,
    ToolNamespace,
    ValueKind,
    context_param_names,
    make_value,
    merge_env_set,
    parse_source_ast,
    str_literal,
    tags_of,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cxas_scrapi.utils.lint_rules._flow.model import AppFlowModel

_HASH_FUNCS: frozenset[str] = frozenset(
    {
        "blake2b",
        "blake2s",
        "md5",
        "pbkdf2_hmac",
        "scrypt",
        "sha1",
        "sha256",
        "sha3_256",
        "sha512",
    }
)
_INF_DEPTH = 10**9


class ModuleAnalyzer:
    """Interprocedural abstract interpreter over a single Python AST module."""

    def __init__(
        self,
        tree: ast.Module,
        rel_path: str,
        entry: str | None = None,
        tool_reads: Callable[[str], set[str] | frozenset[str] | None]
        | None = None,
    ) -> None:
        self._tree = tree
        self.rel_path = rel_path
        self._entry = entry
        self._tool_reads = tool_reads

        self.hash_mods: set[str] = {"hashlib", "hmac"}
        self.re_mods: set[str] = {"re"}
        self.llm_resp_names: set[str] = {"LlmResponse"}
        self.module_env: Env = {
            "tools": make_value(ValueKind.UNKNOWN, ToolNamespace("tools")),
            "async_tools": make_value(
                ValueKind.UNKNOWN, ToolNamespace("async_tools")
            ),
        }
        self.module_strs: dict[str, str] = {}
        self.result = FileFlowResult()
        self.state_ops = StateOperations(self.result)
        self._expr = ExpressionEvaluator(self)
        self._stmt = StatementExecutor(self)

        self._top_fns: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self._fn_free_vars: dict[int, frozenset[str]] = {}

        # Per-frame return/loop/try control state saved/restored across calls.
        self.returns: list[tuple[int, AbstractValue]] = []
        self.snap_returns = False
        self.breaks: list[Env] | None = None
        self.continues: list[Env] | None = None
        self.try_snapshot: list[Env | None] | None = None
        self.return_writes: set[str] | None = None

        # Active call stack and Tarjan lowlink cutoff for sound memoization.
        self._call_stack: dict[int, int] = {}
        self._cycle_lowlink = _INF_DEPTH
        self._call_memo: dict[Any, tuple[AbstractValue, AbstractValue]] = {}

    def eval_expr(self, node: Any, env: Env) -> AbstractValue:
        """Evaluate an AST expression in ``env``."""
        return self._expr.eval_expr(node, env)

    def narrow_env(self, test: Any, env: Env, truthy: bool) -> Env:
        """Refine ``env`` along the true or false branch of ``test``."""
        return narrow_env(test, env, truthy, self.module_env)

    def join_envs(self, envs: list[Env | None]) -> Env | None:
        """Join live branch environments using module-level fallbacks."""
        return join_envs(envs, self.module_env)

    def record_try_snapshot(self, env: Env) -> None:
        """Merge pre-statement env into the active ``try`` handler snapshot.

        Because any statement inside ``try`` can raise and transfer control to
        ``except``, we accumulate snapshots incrementally before each statement
        rather than copying environments into an unbounded list.
        """
        box = self.try_snapshot
        if box is None:
            return
        if box[0] is None:
            box[0] = dict(env)
        elif box[0] != env:
            box[0] = self.join_envs([box[0], env])

    def check_tool_hazard(
        self,
        tool_refs: list[tuple[str, str]],
        writes: AbstractValue,
        line: int,
    ) -> None:
        """Record a C021 hazard when a tool call may read uncommitted writes."""
        if self._tool_reads is None or not writes:
            return
        for receiver, tool_name in tool_refs:
            reads = self._tool_reads(tool_name)
            if reads is None:
                self.result.tool_hazards.append(
                    ToolHazard(
                        line=line,
                        receiver=receiver,
                        tool_name=str(tool_name),
                        keys=EMPTY_VALUE,
                        unknown_tool=True,
                    )
                )
            elif reads:
                overlap = frozenset((writes & reads) - {"*"})
                if overlap or "*" in writes or "*" in reads:
                    self.result.tool_hazards.append(
                        ToolHazard(
                            line=line,
                            receiver=receiver,
                            tool_name=str(tool_name),
                            keys=overlap,
                            unknown_tool=False,
                        )
                    )

    def _init_module_state(self) -> None:
        self._collect_imports()
        self._top_fns = {
            stmt.name: stmt
            for stmt in self._tree.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for name, fn_node in self._top_fns.items():
            self.module_env[name] = make_value(
                ValueKind.OTHER, FuncRef(fn_node, is_module_level=True)
            )

        for stmt in self._tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and (val := str_literal(stmt.value)) is not None
            ):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        self.module_strs[target.id] = val

        self._collect_nested_free_vars()

    def _collect_imports(self) -> None:
        for node in ast.walk(self._tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name == "re":
                        self.re_mods.add(bound)
                    elif alias.name in {"hashlib", "hmac"}:
                        self.hash_mods.add(bound)
            elif isinstance(node, ast.ImportFrom):
                mod_name = node.module or ""
                for alias in node.names:
                    bound, orig = alias.asname or alias.name, alias.name
                    if orig == "LlmResponse":
                        self.llm_resp_names.add(bound)
                    if mod_name == "re" and orig == "compile":
                        self.module_env[bound] = make_value(
                            ValueKind.OTHER, SemanticTag.RE_COMPILE
                        )
                    elif mod_name == "re" and orig == "sub":
                        self.module_env[bound] = make_value(
                            ValueKind.OTHER, SemanticTag.RE_SUB
                        )
                    elif (
                        mod_name in {"hashlib", "hmac"}
                        or orig in _HASH_FUNCS
                        or is_mask_name(orig)
                    ):
                        self.module_env[bound] = make_value(
                            ValueKind.OTHER, SemanticTag.MASKED
                        )

    def _collect_nested_free_vars(self) -> None:
        """Precompute transitive free variable names for nested helpers.

        Scoping closure captures to referenced names prevents unrelated local
        variables from exploding the interprocedural memoization key space.
        """
        nested_by_name: dict[str, list[Any]] = collections.defaultdict(list)
        raw_reads: dict[int, set[str]] = {}
        for fn_node in self._top_fns.values():
            for child in ast.walk(fn_node):
                if child is fn_node or not isinstance(
                    child,
                    (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda),
                ):
                    continue
                if not isinstance(child, ast.Lambda):
                    nested_by_name[child.name].append(child)
                params = [
                    *child.args.posonlyargs,
                    *child.args.args,
                    *child.args.kwonlyargs,
                ]
                if child.args.vararg is not None:
                    params.append(child.args.vararg)
                if child.args.kwarg is not None:
                    params.append(child.args.kwarg)
                param_names = {arg.arg for arg in params}
                raw_reads[id(child)] = {
                    node.id
                    for node in ast.walk(child)
                    if isinstance(node, ast.Name)
                    and isinstance(node.ctx, ast.Load)
                    and node.id not in param_names
                }

        for node_id, reads in raw_reads.items():
            seen = set(reads)
            queue = collections.deque(reads)
            while queue:
                name = queue.popleft()
                for nested in nested_by_name.get(name, ()):
                    for sub_read in raw_reads.get(id(nested), ()):
                        if sub_read not in seen:
                            seen.add(sub_read)
                            queue.append(sub_read)
            self._fn_free_vars[node_id] = frozenset(seen)

    def snap_closures(self, val: AbstractValue, env: Env) -> AbstractValue:
        """Freeze free variables for nested functions escaping their frame."""
        unsnapped = {
            ref
            for ref in tags_of(val, FuncRef)
            if not ref.is_module_level and ref.captured is None
        }
        if not unsnapped:
            return val
        snapped: list[FuncRef] = []
        for ref in unsnapped:
            free_vars = self._fn_free_vars.get(id(ref.node))
            if free_vars is None:
                cap = tuple(
                    (k, v) for k, v in env.items() if k not in ENV_META_KEYS
                )
            else:
                cap = tuple((k, env[k]) for k in sorted(free_vars) if k in env)
            snapped.append(
                FuncRef(ref.node, is_module_level=False, captured=cap)
            )
        return (val - unsnapped) | frozenset(snapped)

    def _capture_callee_env(
        self, ref: FuncRef, env: Env
    ) -> tuple[tuple[str, AbstractValue], ...]:
        if ref.is_module_level:
            return tuple(sorted(dict(ref.captured or ()).items()))
        free_vars = self._fn_free_vars.get(id(ref.node))
        if free_vars is None:
            base_cap = {k: v for k, v in env.items() if k not in ENV_META_KEYS}
        else:
            base_cap = {k: env[k] for k in free_vars if k in env}
        if ref.captured:
            base_cap.update(ref.captured)
        return tuple(sorted(base_cap.items()))

    def _bind_call_arguments(
        self,
        fn_node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        is_module_level: bool,
        pos: list[AbstractValue],
        kw: dict[str, AbstractValue],
        callee_env: Env,
    ) -> None:
        pos_args = [*fn_node.args.posonlyargs, *fn_node.args.args]
        defaults = [None] * (len(pos_args) - len(fn_node.args.defaults)) + list(
            fn_node.args.defaults
        )
        all_params = (
            *zip(pos_args, defaults, strict=True),
            *zip(
                fn_node.args.kwonlyargs, fn_node.args.kw_defaults, strict=True
            ),
        )
        for idx, (arg, default_node) in enumerate(all_params):
            if idx < len(pos_args) and idx < len(pos):
                callee_env[arg.arg] = pos[idx]
            elif arg.arg in kw:
                callee_env[arg.arg] = kw[arg.arg]
            else:
                callee_env[arg.arg] = (
                    self._expr.eval_expr(default_node, callee_env)
                    if default_node is not None
                    else UNKNOWN_VALUE
                )
        if is_module_level and not isinstance(fn_node, ast.Lambda):
            for ctx_name in context_param_names(fn_node):
                callee_env[ctx_name] = (
                    callee_env.get(ctx_name, UNKNOWN_VALUE) | CONTEXT_VALUE
                )

    def _run_callee_body(
        self,
        fn_node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        callee_env: Env,
    ) -> tuple[AbstractValue, AbstractValue]:
        saved_frame = (
            self.returns,
            self.breaks,
            self.continues,
            self.try_snapshot,
            self.return_writes,
            self.snap_returns,
        )
        self.breaks = None
        self.continues = None
        self.try_snapshot = None
        try:
            if isinstance(fn_node, ast.Lambda):
                result_val = self.snap_closures(
                    self._expr.eval_expr(fn_node.body, callee_env), callee_env
                )
                emitted_writes = callee_env.get(
                    UNCOMMITTED_WRITES_KEY, EMPTY_VALUE
                )
                return result_val, emitted_writes

            self.returns = []
            self.return_writes = set()
            self.snap_returns = True
            end_env = self._stmt.exec_block(fn_node.body, callee_env)
            fallthrough_writes = (
                end_env.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE)
                if end_env is not None
                else EMPTY_VALUE
            )
            emitted_writes = frozenset(self.return_writes | fallthrough_writes)
            result_val = (
                frozenset().union(
                    *(ret_val for _, ret_val in self.returns),
                    {ValueKind.NONE} if end_env is not None else (),
                )
                or NONE_VALUE
            )
            return result_val, emitted_writes
        finally:
            (
                self.returns,
                self.breaks,
                self.continues,
                self.try_snapshot,
                self.return_writes,
                self.snap_returns,
            ) = saved_frame

    def call_ref(
        self,
        ref: FuncRef,
        pos: list[AbstractValue],
        kw: dict[str, AbstractValue],
        env: Env,
    ) -> AbstractValue:
        """Analyze a call to ``ref`` with memoization and recursion cutoff."""
        fn_node = ref.node
        assert isinstance(
            fn_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
        )
        if (hit_depth := self._call_stack.get(id(fn_node))) is not None:
            self._cycle_lowlink = min(self._cycle_lowlink, hit_depth)
            return UNKNOWN_VALUE

        incoming_writes = (
            env.get(UNCOMMITTED_WRITES_KEY, EMPTY_VALUE)
            if self._tool_reads is not None
            else EMPTY_VALUE
        )
        cap_items = self._capture_callee_env(ref, env)
        memo_key = (
            id(fn_node),
            tuple(pos),
            tuple(sorted(kw.items())),
            cap_items,
            env.get(GUARDED_KEYS_KEY, EMPTY_VALUE),
            incoming_writes,
        )
        if memo_key in self._call_memo:
            cached_val, cached_writes = self._call_memo[memo_key]
            merge_env_set(env, UNCOMMITTED_WRITES_KEY, cached_writes)
            return cached_val

        callee_env: Env = {
            **dict(cap_items),
            UNCOMMITTED_WRITES_KEY: incoming_writes,
            GUARDED_KEYS_KEY: env.get(GUARDED_KEYS_KEY, EMPTY_VALUE),
        }
        self._bind_call_arguments(
            fn_node, ref.is_module_level, pos, kw, callee_env
        )

        call_depth = len(self._call_stack)
        self._call_stack[id(fn_node)] = call_depth
        prev_lowlink = self._cycle_lowlink
        self._cycle_lowlink = _INF_DEPTH

        result_val, emitted_writes = self._run_callee_body(fn_node, callee_env)
        merge_env_set(env, UNCOMMITTED_WRITES_KEY, emitted_writes)
        self._call_stack.pop(id(fn_node), None)

        # Tarjan-style cycle guard: only memoize results whose evaluation did
        # not depend on an approximate back-edge to an outer active frame.
        callee_lowlink = self._cycle_lowlink
        if callee_lowlink >= call_depth:
            self._call_memo[memo_key] = (result_val, emitted_writes)
            self._cycle_lowlink = prev_lowlink
        else:
            self._cycle_lowlink = min(prev_lowlink, callee_lowlink)
        return result_val

    def _select_entry_functions(
        self,
    ) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
        """Select entry functions when an explicit callback name is omitted."""
        if self._entry:
            chosen = self._top_fns.get(self._entry) or next(
                iter(self._top_fns.values()), None
            )
            return [chosen] if chosen is not None else []

        called: set[str] = set()
        for fn_node in self._top_fns.values():
            for node in ast.walk(fn_node):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in self._top_fns
                    and node.func.id != fn_node.name
                ):
                    called.add(node.func.id)
        return (
            [
                fn
                for nm, fn in self._top_fns.items()
                if nm not in called and not nm.startswith("_")
            ]
            or [fn for nm, fn in self._top_fns.items() if nm not in called]
            or list(self._top_fns.values())
        )

    def analyze(self) -> FileFlowResult:
        """Run module initialization and entry-point analysis."""
        self._init_module_state()
        self._stmt.exec_block(
            [
                s
                for s in self._tree.body
                if isinstance(s, (ast.Assign, ast.AnnAssign))
            ],
            self.module_env,
        )

        for fn_node in self._select_entry_functions():
            params = (
                *fn_node.args.posonlyargs,
                *fn_node.args.args,
                *fn_node.args.kwonlyargs,
            )
            env: Env = {
                **{
                    a.arg: UNKNOWN_VALUE
                    for a in params
                    if a.arg not in {"tools", "async_tools"}
                },
                **{c: CONTEXT_VALUE for c in context_param_names(fn_node)},
            }
            if any(a.arg == "state" for a in params):
                env["state"] = make_value(ValueKind.UNKNOWN, ROOT_STATE)
            self._call_stack[id(fn_node)] = len(self._call_stack)
            self._stmt.exec_block(fn_node.body, env)
            self._call_stack.pop(id(fn_node), None)

        self.result.returns = self.returns
        return self.result


def analyze_python_file(
    app: AppFlowModel,
    path: Path,
    rel_path: str,
    entry: str | None = None,
    tool_reads: Callable[[str], set[str] | frozenset[str] | None] | None = None,
) -> FileFlowResult:
    """Analyze a Python callback or tool file using the app AST cache."""
    tree = app.parse_ast(path)
    if tree is None:
        return FileFlowResult(all_reads={"*"})
    return ModuleAnalyzer(tree, rel_path, entry, tool_reads).analyze()


def analyze_python_source(
    source: str,
    rel_path: str,
    entry: str | None = None,
    tool_reads: Callable[[str], set[str] | frozenset[str] | None] | None = None,
) -> FileFlowResult:
    """Analyze standalone Python source text (without an app directory)."""
    tree = parse_source_ast(source)
    if tree is None:
        return FileFlowResult(all_reads={"*"})
    return ModuleAnalyzer(tree, rel_path, entry, tool_reads).analyze()
