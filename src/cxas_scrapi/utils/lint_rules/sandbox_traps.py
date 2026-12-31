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

"""CES Python sandbox lint rules (C019).

Validates callbacks, Python tools, shared ``python_lib/`` modules, and inline
``CXAS BUNDLE`` module tables for:
- Unimported legacy ``typing`` annotations that raise ``NameError`` at load
- Blocked HTTP / socket / subprocess imports unsupported in the CES sandbox
- ``ThreadPoolExecutor`` combined with synchronous ``tools.*`` calls
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

from cxas_scrapi.core.python_bundler import (
    BUNDLE_START_MARKER,
    inspect_shared_bundle_source,
)
from cxas_scrapi.utils.linter import (
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)
from cxas_scrapi.utils.python_ast import (
    collect_runtime_imports,
    is_type_checking_guard,
    parse_ast,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cxas_scrapi.utils.python_ast import RuntimeImport

__all__ = [
    "CallbackSandboxTypingAndImports",
    "PythonLibSandboxTypingAndImports",
    "ToolSandboxTypingAndImports",
]

_TYPING_ANNOTATION_NAMES = frozenset(
    {
        "Any",
        "Callable",
        "Dict",
        "Final",
        "Iterable",
        "Iterator",
        "List",
        "Literal",
        "Mapping",
        "MutableMapping",
        "Optional",
        "Sequence",
        "Set",
        "Tuple",
        "Union",
    }
)

_BLOCKED_SANDBOX_MODULES = frozenset(
    {
        "aiohttp",
        "httpx",
        "requests",
        "socket",
        "subprocess",
        "urllib.request",
        "urllib3",
    }
)

_DICT_METHOD_NAMES = frozenset({"items", "keys", "values", "get", "update"})
_BLOCKED_IMPORT_FIX = (
    "Use 'from ces_requests import ces_requests' for outbound HTTP calls."
)


def _is_blocked_module(module: str, full: str = "") -> bool:
    top = module.split(".", 1)[0] if module else ""
    return (
        module in _BLOCKED_SANDBOX_MODULES
        or top in _BLOCKED_SANDBOX_MODULES
        or (bool(full) and full in _BLOCKED_SANDBOX_MODULES)
    )


def _blocked_import_message(imp: RuntimeImport) -> str | None:
    if imp.imported_name is None:
        if _is_blocked_module(imp.module):
            return (
                f"Importing '{imp.module}' is blocked or "
                "unsupported in the CES Python sandbox"
            )
        return None
    if (
        imp.level == 0
        and imp.module
        and _is_blocked_module(imp.module, f"{imp.module}.{imp.imported_name}")
    ):
        return (
            f"Importing from '{imp.module}' is blocked or "
            "unsupported in the CES Python sandbox"
        )


def _scan_blocked_imports(
    rule_obj: Rule, rel: str, content: str
) -> tuple[list[LintResult], bool]:
    results: list[LintResult] = []
    uses_thread_pool = False
    for imp in collect_runtime_imports(content):
        uses_thread_pool |= imp.imported_name == "ThreadPoolExecutor"
        if (msg := _blocked_import_message(imp)) is not None:
            results.append(
                rule_obj.make_result(
                    file=rel,
                    line=imp.lineno,
                    message=msg,
                    fix=_BLOCKED_IMPORT_FIX,
                )
            )
    return results, uses_thread_pool


def _record_non_from_binding(stmt: ast.stmt, defined: set[str]) -> None:
    if isinstance(stmt, ast.Import):
        defined.update(a.asname or a.name.split(".", 1)[0] for a in stmt.names)
    elif isinstance(
        stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    ):
        defined.add(stmt.name)
    elif isinstance(stmt, ast.Assign):
        defined.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        defined.add(stmt.target.id)


def _record_from_binding(stmt: ast.ImportFrom, defined: set[str]) -> bool:
    names = {a.name for a in stmt.names}
    defined.update(a.asname or a.name for a in stmt.names if a.name != "*")
    return (
        stmt.level == 0
        and stmt.module == "__future__"
        and "annotations" in names
    )


def _child_stmt_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """Return module-load child statement lists of ``stmt``."""
    if isinstance(stmt, ast.If) and is_type_checking_guard(stmt.test):
        return [stmt.orelse]
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    direct = [
        children
        for attr in ("body", "orelse", "finalbody")
        if isinstance(children := getattr(stmt, attr, None), list)
    ]
    nested = [
        body
        for attr in ("handlers", "cases")
        for item in getattr(stmt, attr, ())
        if isinstance(body := getattr(item, "body", None), list)
    ]
    return [*direct, *nested]


def _collect_module_scope(nodes: list[ast.stmt], defined: set[str]) -> bool:
    """Collect module-scope bindings; return True for future annotations."""
    has_future = False
    for stmt in nodes:
        if isinstance(stmt, ast.ImportFrom):
            has_future |= _record_from_binding(stmt, defined)
        else:
            _record_non_from_binding(stmt, defined)
        for block in _child_stmt_blocks(stmt):
            has_future |= _collect_module_scope(block, defined)
    return has_future


def _iter_function_annotations(tree: ast.Module) -> Iterator[ast.expr]:
    """Yield every argument and return annotation expression in ``tree``."""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = node.args
        all_args = (
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            *(a for a in (args.vararg, args.kwarg) if a is not None),
        )
        yield from (a.annotation for a in all_args if a.annotation is not None)
        if node.returns is not None:
            yield node.returns


def _check_missing_typing_annotations(
    tree: ast.Module,
    rule_obj: Rule,
    rel: str,
    defined_names: set[str],
) -> list[LintResult]:
    missing: dict[str, int] = {}
    for ann in _iter_function_annotations(tree):
        for sub in ast.walk(ann):
            if (
                isinstance(sub, ast.Name)
                and sub.id in _TYPING_ANNOTATION_NAMES
                and sub.id not in defined_names
            ):
                missing.setdefault(sub.id, sub.lineno)
    return [
        rule_obj.make_result(
            file=rel,
            line=lineno,
            message=(
                f"Annotation '{tname}' is not imported — raises "
                "NameError when CES loads the Python module"
            ),
            fix=(
                f"Add 'from typing import {tname}' or use Python 3.10+ "
                "built-in generics (dict, list, str | None)."
            ),
        )
        for tname, lineno in sorted(missing.items(), key=lambda kv: kv[1])
    ]


def _check_thread_pool_tools(
    tree: ast.Module,
    rule_obj: Rule,
    rel: str,
    uses_thread_pool: bool,
) -> list[LintResult]:
    if not uses_thread_pool:
        uses_thread_pool = any(
            isinstance(n, ast.Attribute) and n.attr == "ThreadPoolExecutor"
            for n in ast.walk(tree)
        )
    if not uses_thread_pool:
        return []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "tools"
            and node.attr not in _DICT_METHOD_NAMES
        ):
            return [
                rule_obj.make_result(
                    file=rel,
                    line=node.lineno,
                    message=(
                        "Using synchronous 'tools.*' with "
                        "ThreadPoolExecutor fails in the CES sandbox"
                    ),
                    fix=(
                        "Use 'await asyncio.gather(async_tools."
                        f"{node.attr}(...), ...)' instead."
                    ),
                )
            ]
    return []


def _check_sandbox_typing_and_imports(
    rule_obj: Rule, rel: str, content: str
) -> list[LintResult]:
    tree = parse_ast(content)
    if tree is None:
        return []
    results, uses_thread_pool = _scan_blocked_imports(rule_obj, rel, content)
    defined_names: set[str] = set()
    if not _collect_module_scope(tree.body, defined_names):
        results.extend(
            _check_missing_typing_annotations(
                tree, rule_obj, rel, defined_names
            )
        )
    results.extend(
        _check_thread_pool_tools(tree, rule_obj, rel, uses_thread_pool)
    )
    return results


def _check_entrypoint_and_bundle(
    rule_obj: Rule, file_path: Path, rel: str, content: str
) -> list[LintResult]:
    results = _check_sandbox_typing_and_imports(rule_obj, rel, content)
    if BUNDLE_START_MARKER not in content:
        return results
    inspection = inspect_shared_bundle_source(content, path=file_path)
    # C025 (shared-python-bundle-integrity) owns malformed-bundle diagnostics
    # when inspection.error is set; scan any decoded modules here.
    for mod_name, (mod_source, _is_pkg) in sorted(
        inspection.bundled_modules.items()
    ):
        if not mod_source:
            continue
        for res in _check_sandbox_typing_and_imports(rule_obj, rel, mod_source):
            prefix = (
                f"[bundled module '{mod_name}' line {res.line}]"
                if res.line is not None
                else f"[bundled module '{mod_name}']"
            )
            results.append(
                rule_obj.make_result(
                    file=rel,
                    line=None,
                    severity=res.severity,
                    message=f"{prefix} {res.message}",
                    fix=res.fix_suggestion,
                )
            )
    return results


class _SandboxTypingAndImportsRule(Rule):
    """Shared C019 metadata and dispatch for sandbox typing/import checks."""

    id = "C019"
    name = "sandbox-typing-and-imports"
    description = (
        "Checks CES sandbox unimported typing annotations, blocked HTTP/"
        "process modules, and ThreadPoolExecutor + tools.* usage"
    )
    default_severity = Severity.ERROR
    inspect_bundle: bool = False

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        if file_path.suffix.lower() != ".py":
            return []
        rel = str(file_path.relative_to(context.project_root))
        if self.inspect_bundle:
            return _check_entrypoint_and_bundle(self, file_path, rel, content)
        return _check_sandbox_typing_and_imports(self, rel, content)


@rule("callbacks")
class CallbackSandboxTypingAndImports(_SandboxTypingAndImportsRule):
    inspect_bundle = True


@rule("tools")
class ToolSandboxTypingAndImports(_SandboxTypingAndImportsRule):
    inspect_bundle = True


@rule("callbacks")
class PythonLibSandboxTypingAndImports(_SandboxTypingAndImportsRule):
    target = "python_lib"
