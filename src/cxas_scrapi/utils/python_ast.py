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

"""Shared Python AST helpers for TYPE_CHECKING guards and runtime imports."""

from __future__ import annotations

import ast
import warnings
from dataclasses import dataclass
from typing import Any

_TYPE_CHECKING_NAME = "TYPE_CHECKING"
_IMPORT_ERROR_NAMES = frozenset({"ImportError", "ModuleNotFoundError"})


@dataclass(frozen=True)
class RuntimeImport:
    """A runtime Python import discovered outside ``if TYPE_CHECKING:`` blocks.

    For ``import foo.bar``, ``module="foo.bar"`` and ``imported_name=None``.
    For ``from foo import bar``, ``module="foo"`` and ``imported_name="bar"``.
    For ``from . import sibling``, ``module=""``, ``imported_name="sibling"``,
    and ``level=1``. ``is_optional`` is True when guarded by a ``try`` block
    catching ``ImportError`` / ``ModuleNotFoundError`` (or bare ``except:``).
    """

    module: str
    imported_name: str | None
    lineno: int
    level: int = 0
    is_optional: bool = False


def _is_type_checking_atom(expr: ast.expr) -> bool:
    return (isinstance(expr, ast.Name) and expr.id == _TYPE_CHECKING_NAME) or (
        isinstance(expr, ast.Attribute) and expr.attr == _TYPE_CHECKING_NAME
    )


def is_type_checking_guard(test: ast.expr) -> bool:
    """Return True if ``test`` is guarded by ``TYPE_CHECKING``."""
    return _is_type_checking_atom(test) or (
        isinstance(test, ast.BoolOp)
        and isinstance(test.op, ast.And)
        and any(is_type_checking_guard(val) for val in test.values)
    )


def _is_not_type_checking_guard(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and _is_type_checking_atom(test.operand)
    )


def parse_ast(content: str) -> ast.Module | None:
    """Parse Python source into an AST, returning ``None`` on syntax errors."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(content.removeprefix("\ufeff"))
    except (SyntaxError, ValueError):
        return None


def _catches_import_error(exc_type: ast.expr | None) -> bool:
    match exc_type:
        case None:
            return True
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return name in _IMPORT_ERROR_NAMES
        case ast.Tuple(elts=elts):
            return any(_catches_import_error(elt) for elt in elts)
        case _:
            return False


class _RuntimeImportVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.imports: list[RuntimeImport] = []
        self._optional_depth = 0

    def visit_If(self, node: ast.If) -> None:
        branch: list[ast.stmt] | None = None
        if is_type_checking_guard(node.test):
            branch = node.orelse
        elif _is_not_type_checking_guard(node.test):
            branch = node.body
        if branch is not None:
            for stmt in branch:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def _visit_try_node(self, node: Any) -> None:
        if any(_catches_import_error(h.type) for h in node.handlers):
            self._optional_depth += 1
            try:
                for stmt in node.body:
                    self.visit(stmt)
            finally:
                self._optional_depth -= 1
        else:
            for stmt in node.body:
                self.visit(stmt)
        for stmt in (*node.handlers, *node.orelse, *node.finalbody):
            self.visit(stmt)

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_try_node(node)

    def visit_TryStar(self, node: Any) -> None:
        self._visit_try_node(node)

    def visit_Import(self, node: ast.Import) -> None:
        is_opt = self._optional_depth > 0
        self.imports.extend(
            RuntimeImport(
                module=alias.name,
                imported_name=None,
                lineno=node.lineno,
                is_optional=is_opt,
            )
            for alias in node.names
        )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        is_opt = self._optional_depth > 0
        self.imports.extend(
            RuntimeImport(
                module=mod,
                imported_name=alias.name,
                lineno=node.lineno,
                level=node.level,
                is_optional=is_opt,
            )
            for alias in node.names
        )


def collect_runtime_imports(source: str) -> list[RuntimeImport]:
    """Collect runtime imports from ``source``, skipping type guards.

    Returns ``[]`` for unparsable source.
    """
    tree = parse_ast(source)
    if tree is None:
        return []
    visitor = _RuntimeImportVisitor()
    visitor.visit(tree)
    return visitor.imports


__all__ = [
    "RuntimeImport",
    "collect_runtime_imports",
    "is_type_checking_guard",
    "parse_ast",
]
