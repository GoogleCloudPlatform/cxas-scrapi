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

"""Unit tests for ``yaml_utils.resolve_confined_path`` and ``python_ast``."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from cxas_scrapi.utils.python_ast import (
    RuntimeImport,
    collect_runtime_imports,
    is_not_type_checking_guard,
    is_type_checking_guard,
)
from cxas_scrapi.utils.yaml_utils import resolve_confined_path


def test_resolve_confined_path_accepts_normal_subpath(tmp_path: Path) -> None:
    sub = tmp_path / "content" / "python_lib"
    sub.mkdir(parents=True)
    target = sub / "mod.py"
    target.write_text("X = 1\n", encoding="utf-8")

    assert (
        resolve_confined_path(
            tmp_path, "content/python_lib/mod.py", label="test"
        )
        == target.resolve()
    )


@pytest.mark.parametrize(
    "bad_rel",
    [
        "",
        "/etc/passwd",
        "../outside.py",
        "a/../../outside.py",
        "bad\x00path.py",
        "C:drive.py",
        "dir/file:stream.py",
    ],
)
def test_resolve_confined_path_rejects_unsafe_paths(
    tmp_path: Path, bad_rel: str
) -> None:
    with pytest.raises(ValueError, match="escapes app directory"):
        resolve_confined_path(tmp_path, bad_rel, label="manifest")


def test_resolve_confined_path_rejects_symlinks_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    root = tmp_path / "app"
    root.mkdir()
    os.symlink(outside, root / "link.py")

    with pytest.raises(ValueError, match="Symlinks are not permitted"):
        resolve_confined_path(root, "link.py", label="manifest")

    def _boom(self: Path) -> Path:
        raise OSError("path resolution failed")

    monkeypatch.setattr(Path, "resolve", _boom)
    with pytest.raises(ValueError, match="could not be resolved"):
        resolve_confined_path(root, "normal.py", label="manifest")


def test_python_ast_type_checking_guards_and_runtime_imports() -> None:
    def _parse_expr(code: str) -> ast.expr:
        stmt = ast.parse(code).body[0]
        assert isinstance(stmt, ast.Expr)
        return stmt.value

    assert is_type_checking_guard(_parse_expr("TYPE_CHECKING"))
    assert is_type_checking_guard(_parse_expr("typing.TYPE_CHECKING"))
    assert is_type_checking_guard(_parse_expr("TYPE_CHECKING and flag"))
    assert not is_type_checking_guard(_parse_expr("TYPE_CHECKING or flag"))
    assert is_not_type_checking_guard(_parse_expr("not TYPE_CHECKING"))
    assert is_not_type_checking_guard(_parse_expr("not typing.TYPE_CHECKING"))
    assert not is_not_type_checking_guard(_parse_expr("not other_flag"))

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
        "from python_lib.pkg import mod\n"
    )
    imports = collect_runtime_imports(src)
    assert imports == [
        RuntimeImport("typing", "TYPE_CHECKING", 1, 0),
        RuntimeImport("python_lib.from_else", None, 5, 0),
        RuntimeImport("", "sibling", 7, 1),
        RuntimeImport("python_lib.pkg", "mod", 10, 0),
    ]
    assert collect_runtime_imports("def broken(:\n") == []
    assert collect_runtime_imports("x = '\x00'\n") == []
