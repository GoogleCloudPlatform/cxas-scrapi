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

"""Callback lint rules (C001-C008).

Validates agent callback Python files against CXAS conventions.
"""

import ast
import re
import warnings
from pathlib import Path

from cxas_scrapi.utils.app_workspace import (
    LIVE_AUDIO_MODELS,
    rel_to_project,
)
from cxas_scrapi.utils.linter import (
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
    safe_ast_parse,
)

CALLBACK_SIGNATURES = {
    "before_model_callbacks": (
        "before_model_callback",
        ["callback_context", "llm_request"],
    ),
    "after_model_callbacks": (
        "after_model_callback",
        ["callback_context", "llm_response"],
    ),
    "before_agent_callbacks": ("before_agent_callback", ["callback_context"]),
    "after_agent_callbacks": ("after_agent_callback", ["callback_context"]),
    "before_tool_callbacks": (
        "before_tool_callback",
        ["tool", "input", "callback_context"],
    ),
    "after_tool_callbacks": (
        "after_tool_callback",
        ["tool", "input", "callback_context", "tool_response"],
    ),
}


def _resolve_cb_type(file_path: Path) -> str:
    """Resolve callback type from nested or flat callback directory layout."""
    parent_type = file_path.parent.parent.name
    if parent_type in CALLBACK_SIGNATURES:
        return parent_type
    dir_name = file_path.parent.name
    for cb_type in CALLBACK_SIGNATURES:
        if dir_name == cb_type or dir_name.startswith(f"{cb_type}_"):
            return cb_type
    return parent_type


def _find_entry_function(content: str, expected_fn: str) -> re.Match | None:
    """Find the entry callback function, not helper functions."""
    entry = re.search(rf"def\s+({re.escape(expected_fn)})\s*\(", content)
    return entry


def _get_args(content: str, fn_name: str) -> list[str] | None:
    """Return argument names of fn_name using AST, or None if not found."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(content)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == fn_name
        ):
            return [arg.arg for arg in node.args.args]
    return None


@rule("callbacks")
class WrongFunctionName(Rule):
    id = "C001"
    name = "callback-fn-name"
    description = "Callback function name must match callback type"
    default_severity = Severity.ERROR

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        cb_type = _resolve_cb_type(file_path)
        expected_fn, _ = CALLBACK_SIGNATURES.get(cb_type, (None, None))
        if not expected_fn:
            return []

        all_fns = re.findall(r"def\s+(\w+)\s*\(", content)
        if not all_fns:
            return [
                self.make_result(
                    file=rel,
                    line=1,
                    message="No function definition found in callback file",
                    fix=f"Define: def {expected_fn}(...):",
                )
            ]

        if expected_fn not in all_fns:
            return [
                self.make_result(
                    file=rel,
                    line=1,
                    message=(
                        f"No '{expected_fn}' function"
                        f" found (found:"
                        f" {', '.join(all_fns)})"
                    ),
                    fix=f"Add entry function: def {expected_fn}(...)",
                )
            ]
        return []


@rule("callbacks")
class WrongArgCount(Rule):
    id = "C002"
    name = "callback-args"
    description = "Callback must have correct argument count for its type"
    default_severity = Severity.ERROR

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        cb_type = _resolve_cb_type(file_path)
        expected_fn, expected_args = CALLBACK_SIGNATURES.get(
            cb_type, (None, None)
        )
        if not expected_args:
            return []

        entry = _find_entry_function(content, expected_fn)
        if not entry:
            return []

        args = _get_args(content, expected_fn)
        if args is None:
            return []
        if len(args) != len(expected_args):
            return [
                self.make_result(
                    file=rel,
                    line=1,
                    message=(
                        f"Expected"
                        f" {len(expected_args)}"
                        f" args"
                        f" ({', '.join(expected_args)}),"
                        f" got {len(args)}"
                        f" ({', '.join(args)})"
                    ),
                    fix=(
                        f"Use signature: def"
                        f" {expected_fn}"
                        f"({', '.join(expected_args)}):"
                    ),
                )
            ]
        return []


@rule("callbacks")
class CamelCaseFunction(Rule):
    id = "C003"
    name = "callback-camelcase"
    description = "CES requires snake_case function names, not camelCase"
    default_severity = Severity.ERROR

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        results = []
        camel_fns = re.findall(r"def\s+((?:[a-z]+[A-Z])\w*)\s*\(", content)
        for fn in camel_fns:
            results.append(
                self.make_result(
                    file=rel,
                    message=(
                        f"camelCase function '{fn}' — CES requires snake_case"
                    ),
                    fix="Rename to snake_case",
                )
            )
        return results


def _function_returns_dict(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """Return True if fn_node directly returns a dict literal."""
    stack = list(fn_node.body)
    while stack:
        stmt = stack.pop()
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            continue
        if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
            return True
        for child in ast.iter_child_nodes(stmt):
            if not isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                stack.append(child)
    return False


@rule("callbacks")
class ReturnsDictNotLlmResponse(Rule):
    id = "C004"
    name = "callback-return-type"
    description = "Model callbacks should return LlmResponse, not dict"
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        cb_type = _resolve_cb_type(file_path)

        if cb_type not in ("before_model_callbacks", "after_model_callbacks"):
            return []

        returns_dict = False
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(content)
            expected_fn, _ = CALLBACK_SIGNATURES.get(cb_type, (None, None))
            top_fns = [
                n
                for n in tree.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            target_fns = [n for n in top_fns if n.name == expected_fn]
            if not target_fns:
                target_fns = [n for n in top_fns if not n.name.startswith("_")]
            returns_dict = any(_function_returns_dict(fn) for fn in target_fns)
        except SyntaxError:
            returns_dict = (
                "return {" in content and "LlmResponse" not in content
            )

        if returns_dict:
            return [
                self.make_result(
                    file=rel,
                    message=(
                        "Callback returns a dict"
                        " — should return"
                        " LlmResponse or None"
                    ),
                    fix=(
                        "Use: return"
                        " LlmResponse.from_parts("
                        "parts=[Part.from_text("
                        "text='...')])"
                    ),
                )
            ]
        return []


@rule("callbacks")
class HardcodedPhraseList(Rule):
    id = "C005"
    name = "callback-hardcoded-phrases"
    description = (
        "Hardcoded phrase lists for intent"
        " detection — keep detection in"
        " instructions"
    )
    default_severity = Severity.WARNING

    PATTERNS = [
        r'\[.*"[^"]+",\s*"[^"]+",\s*"[^"]+".*\]',
        r"if\s+.*\bin\s+\[",
        r"any\(\s*\w+\s+in\s+",
    ]
    DETECTION_KEYWORDS = [
        "detect",
        "intent",
        "phrase",
        "keyword",
        "profan",
        "escalat",
        "frustrat",
    ]

    def _is_detection_line(self, line: str) -> bool:
        lower = line.lower()
        return any(re.search(p, line) for p in self.PATTERNS) and any(
            kw in lower for kw in self.DETECTION_KEYWORDS
        )

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        return [
            self.make_result(
                file=rel,
                line=i,
                message=(
                    "Hardcoded phrase list for"
                    " intent detection"
                    " — misses natural variations"
                ),
                fix=(
                    "Keep detection in instructions"
                    " (LLM understands intent)."
                    " Use callbacks for"
                    " execution only."
                ),
            )
            for i, line in enumerate(content.split("\n"), 1)
            if self._is_detection_line(line)
        ]


@rule("callbacks")
class BareExcept(Rule):
    id = "C006"
    name = "callback-bare-except"
    description = "Bare except without logging swallows errors silently"
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        results = []
        lines = content.split("\n")
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped == "except:" or re.match(r"except\s*:", stripped):
                results.append(
                    self.make_result(
                        file=rel,
                        line=i,
                        message=(
                            "Bare 'except:' — catches"
                            " all errors silently."
                            " Platform tool errors"
                            " bypass try/except."
                        ),
                        fix=(
                            "Use 'except Exception"
                            " as e:' with logging,"
                            " or catch specific"
                            " exceptions"
                        ),
                    )
                )
        return results


_PYTHON_COLLECTION_METHODS: frozenset[str] = frozenset(
    {
        "add",
        "append",
        "clear",
        "copy",
        "discard",
        "extend",
        "get",
        "items",
        "keys",
        "pop",
        "remove",
        "setdefault",
        "update",
        "values",
    }
)


def _extract_tools_calls(content: str) -> list[str]:
    """Extract tool names invoked via ``tools`` or ``async_tools``."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(content)
    except SyntaxError:
        matches = re.findall(r"\b(?:async_)?tools\.(\w+)\s*\(", content)
        return list(dict.fromkeys(matches))

    calls: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in ("tools", "async_tools")
        ):
            calls.append(node.func.attr)
    return list(dict.fromkeys(calls))


@rule("callbacks")
class ToolNamingConvention(Rule):
    id = "C007"
    name = "callback-tool-naming"
    description = "Verify tools.* call uses correct naming convention"
    default_severity = Severity.INFO

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        rel = str(file_path.relative_to(context.project_root))
        results = []
        tool_calls = _extract_tools_calls(content)
        for tool_name in tool_calls:
            if tool_name in _PYTHON_COLLECTION_METHODS:
                continue
            if any(
                tool_name.startswith(pfx)
                for pfx in context.bypass_tool_prefixes
            ):
                continue
            if tool_name not in context.all_known_tools:
                results.append(
                    self.make_result(
                        file=rel,
                        message=(
                            f"tools.{tool_name}()"
                            " — verify naming:"
                            " Python tools use"
                            " function name, API"
                            " connectors use"
                            " DisplayName_OperationId"
                        ),
                        fix=(
                            "Check the exact tool"
                            " name from the platform."
                            " Platform errors from"
                            " wrong names bypass"
                            " try/except."
                        ),
                    )
                )
        return results


@rule("callbacks")
class InvalidPythonSyntax(Rule):
    id = "C010"
    name = "callback-python-syntax"
    description = "Callback Python file must have valid syntax"
    default_severity = Severity.ERROR

    def check(
        self,
        file_path: Path,
        content: str,
        context: LintContext,
    ) -> list[LintResult]:
        if not str(file_path).endswith(".py"):
            return []
        rel = str(file_path.relative_to(context.project_root))
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                compile(content, rel, "exec")
        except SyntaxError as e:
            return [
                self.make_result(
                    file=rel,
                    line=e.lineno,
                    message=(f"Invalid Python syntax: {e.msg}"),
                    fix=(
                        "Fix the syntax error"
                        " — invalid Python causes"
                        " callbacks to silently"
                        " fail on the platform"
                    ),
                )
            ]
        return []


_CONFIG_ATTR = "config"
_EXCLUDED_TOOLS_ATTRS: frozenset[str] = frozenset(
    {"excluded_tools", "excludedTools"}
)

_VOICE_MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "remove",
        "clear",
        "update",
        "setdefault",
    }
)


def _unwrap_chain(expr: ast.AST) -> tuple[str, list[str | None]] | None:
    """Decompose attribute/subscript chain into ``(root_name, steps)``."""
    steps: list[str | None] = []
    while isinstance(expr, (ast.Attribute, ast.Subscript)):
        steps.append(expr.attr if isinstance(expr, ast.Attribute) else None)
        expr = expr.value
    if not isinstance(expr, ast.Name):
        return None
    steps.reverse()
    return expr.id, steps


def _advance_kind(kind: str, steps: list[str | None]) -> str:
    """Classify an attribute/subscript chain from a known alias kind."""
    if kind == "excluded_tools":
        return "excluded_tools"
    if kind == "request" and steps[0] == _CONFIG_ATTR:
        if len(steps) == 1:
            return "config"
        return (
            "excluded_tools" if steps[1] in _EXCLUDED_TOOLS_ATTRS else "other"
        )
    if kind == "config" and steps[0] in _EXCLUDED_TOOLS_ATTRS:
        return "excluded_tools"
    return "other"


class _VoiceRequestMutationVisitor(ast.NodeVisitor):
    """AST visitor detecting unsupported ``before_model_callback`` mutations."""

    def __init__(self) -> None:
        self.mutations: list[ast.AST] = []
        self.llm_req_name = "llm_request"
        self.aliases: dict[str, str] = {}

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        prev_name = self.llm_req_name
        prev_aliases = dict(self.aliases)
        all_pos = list(node.args.posonlyargs) + list(node.args.args)
        if node.name == "before_model_callback" and len(all_pos) >= 2:  # noqa: PLR2004
            self.llm_req_name = all_pos[1].arg
            self.aliases = {}
        else:
            params = [*all_pos, *node.args.kwonlyargs]
            params.extend(a for a in (node.args.vararg, node.args.kwarg) if a)
            for param in params:
                self.aliases.pop(param.arg, None)
        self.generic_visit(node)
        self.llm_req_name = prev_name
        self.aliases = prev_aliases

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn

    def _classify_expr(self, expr: ast.AST) -> str | None:
        unwrapped = _unwrap_chain(expr)
        if unwrapped is None:
            return None
        root_id, steps = unwrapped
        kind = (
            "request"
            if root_id == self.llm_req_name
            else self.aliases.get(root_id)
        )
        if kind is None or not steps:
            return kind
        return _advance_kind(kind, steps)

    def _is_mutation_target(self, target: ast.AST) -> bool:
        if isinstance(target, (ast.Tuple, ast.List)):
            return any(self._is_mutation_target(elt) for elt in target.elts)
        if isinstance(target, ast.Starred):
            return self._is_mutation_target(target.value)
        if isinstance(target, (ast.Attribute, ast.Subscript)):
            kind = self._classify_expr(target)
            return kind is not None and kind != "excluded_tools"
        return False

    def _track_alias(self, alias: str, value: ast.AST) -> None:
        kind = self._classify_expr(value)
        if kind is not None:
            self.aliases[alias] = kind
        else:
            self.aliases.pop(alias, None)

    def _is_setattr_mutation(self, args: list[ast.expr]) -> bool:
        kind = self._classify_expr(args[0])
        if kind is None or kind == "excluded_tools":
            return False
        if kind == "config" and len(args) >= 2:  # noqa: PLR2004
            attr = args[1]
            if (
                isinstance(attr, ast.Constant)
                and attr.value in _EXCLUDED_TOOLS_ATTRS
            ):
                return False
        return True

    def _is_mutating_call(self, node: ast.Call) -> bool:
        if isinstance(node.func, ast.Attribute):
            if node.func.attr not in _VOICE_MUTATING_METHODS:
                return False
            kind = self._classify_expr(node.func.value)
            return kind is not None and kind != "excluded_tools"
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in {"setattr", "delattr"}
            and node.args
        ):
            return self._is_setattr_mutation(node.args)
        return False

    def _collect_bindings(
        self, target: ast.AST, value: ast.AST | None
    ) -> list[tuple[str, str | None]]:
        """Return ``(name, alias_kind)`` for every name bound by ``target``."""
        if isinstance(target, ast.Name):
            kind = self._classify_expr(value) if value is not None else None
            return [(target.id, kind)]
        if isinstance(target, ast.Starred):
            return self._collect_bindings(target.value, None)
        if not isinstance(target, (ast.Tuple, ast.List)):
            return []
        paired = (
            isinstance(value, (ast.Tuple, ast.List))
            and len(value.elts) == len(target.elts)
            and not any(
                isinstance(e, ast.Starred) for e in (*target.elts, *value.elts)
            )
        )
        bindings: list[tuple[str, str | None]] = []
        for idx, elt in enumerate(target.elts):
            elt_value = value.elts[idx] if paired else None
            bindings.extend(self._collect_bindings(elt, elt_value))
        return bindings

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(self._is_mutation_target(t) for t in node.targets):
            self.mutations.append(node)
        # Evaluate every binding against the pre-assignment aliases first so
        # swaps (``a, b = b, a``) and chained targets see consistent state.
        bindings = [
            b
            for t in node.targets
            for b in self._collect_bindings(t, node.value)
        ]
        for name, kind in bindings:
            if kind is None:
                self.aliases.pop(name, None)
            else:
                self.aliases[name] = kind
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if self._is_mutation_target(node.target) or (
            isinstance(node.target, ast.Name)
            and self._classify_expr(node.target)
            not in {None, "excluded_tools", "request"}
        ):
            self.mutations.append(node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            if self._is_mutation_target(node.target):
                self.mutations.append(node)
            elif isinstance(node.target, ast.Name):
                self._track_alias(node.target.id, node.value)
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        if any(self._is_mutation_target(t) for t in node.targets):
            self.mutations.append(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self._is_mutating_call(node):
            self.mutations.append(node)
        self.generic_visit(node)


@rule("callbacks", models=LIVE_AUDIO_MODELS)
class VoiceBeforeModelToolMutation(Rule):
    id = "C024"
    name = "voice-before-model-request-mutation"
    description = (
        "Live native-audio voice models ignore before_model llm_request "
        "mutations other than config.hide_tool() / config.excluded_tools"
    )
    default_severity = Severity.WARNING

    _MUTATING_METHODS = _VOICE_MUTATING_METHODS

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        if _resolve_cb_type(file_path) != "before_model_callbacks":
            return []
        tree = safe_ast_parse(content)
        if tree is None:
            return []

        visitor = _VoiceRequestMutationVisitor()
        visitor.visit(tree)

        rel = rel_to_project(file_path, context)
        return [
            self.make_result(
                file=rel,
                line=getattr(mutation, "lineno", None),
                message=(
                    "Live native-audio voice streaming ignores non-exclusion "
                    "before_model llm_request mutations (only "
                    "config.hide_tool() and config.excluded_tools are applied)"
                ),
                fix=(
                    "Use llm_request.config.hide_tool() / "
                    "llm_request.config.excluded_tools for dynamic tool "
                    "gating, or configure channel-specific prompts/tools "
                    "statically."
                ),
            )
            for mutation in visitor.mutations
        ]
