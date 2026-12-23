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

"""Unit tests for ``cxas_scrapi.utils.python_ast``."""

from __future__ import annotations

import ast

import pytest

from cxas_scrapi.utils.python_ast import (
    RuntimeImport,
    collect_runtime_imports,
    is_type_checking_guard,
)


@pytest.mark.parametrize(
    ("cond", "expected_modules"),
    [
        ("TYPE_CHECKING", ["in_else"]),
        ("typing.TYPE_CHECKING", ["in_else"]),
        ("TYPE_CHECKING and flag", ["in_else"]),
        ("TYPE_CHECKING or flag", ["in_body", "in_else"]),
        ("not TYPE_CHECKING", ["in_body"]),
        ("not typing.TYPE_CHECKING", ["in_body"]),
        ("not other_flag", ["in_body", "in_else"]),
    ],
)
def test_collect_runtime_imports_respects_type_checking_guards(
    cond: str, expected_modules: list[str]
) -> None:
    src = f"if {cond}:\n    import in_body\nelse:\n    import in_else\n"
    assert [imp.module for imp in collect_runtime_imports(src)] == (
        expected_modules
    )


@pytest.mark.parametrize(
    ("expr_src", "expected"),
    [
        ("TYPE_CHECKING", True),
        ("typing.TYPE_CHECKING", True),
        ("TYPE_CHECKING and flag", True),
        ("flag and typing.TYPE_CHECKING", True),
        ("TYPE_CHECKING or flag", False),
        ("not TYPE_CHECKING", False),
        ("other_flag", False),
    ],
)
def test_is_type_checking_guard(expr_src: str, expected: bool) -> None:
    expr = ast.parse(expr_src, mode="eval").body
    assert is_type_checking_guard(expr) is expected


def test_collect_runtime_imports_handles_bom_relative_optional_and_errors() -> (
    None
):
    src = (
        "\ufefffrom typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import python_lib.type_only\n"
        "else:\n"
        "    import python_lib.from_else\n"
        "if not TYPE_CHECKING:\n"
        "    from . import sibling\n"
        "else:\n"
        "    import python_lib.skipped_else\n"
        "try:\n"
        "    import python_lib.optional\n"
        "except ImportError:\n"
        "    from python_lib.pkg import mod\n"
    )
    assert collect_runtime_imports(src) == [
        RuntimeImport("typing", "TYPE_CHECKING", 1, 0),
        RuntimeImport("python_lib.from_else", None, 5, 0),
        RuntimeImport("", "sibling", 7, 1),
        RuntimeImport("python_lib.optional", None, 11, 0, is_optional=True),
        RuntimeImport("python_lib.pkg", "mod", 13, 0, is_optional=False),
    ]
    assert collect_runtime_imports("def broken(:\n") == []
    assert collect_runtime_imports("x = '\x00'\n") == []
