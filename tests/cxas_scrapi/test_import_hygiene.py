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

"""Import hygiene tests for ``src/cxas_scrapi/core``."""

from __future__ import annotations

import ast
from pathlib import Path

import cxas_scrapi


def _private_imports_in_file(py_path: Path, rel: str) -> list[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        mod = node.module or ""
        if node.level == 1 and "." not in mod:
            continue
        if not (mod.startswith("cxas_scrapi.") or node.level > 0):
            continue
        violations.extend(
            f"{rel}:{node.lineno}: from {'.' * node.level}{mod} "
            f"import {alias.name}"
            for alias in node.names
            if alias.name.startswith("_")
            and not (alias.name.startswith("__") and alias.name.endswith("__"))
        )
    return violations


def test_no_cross_module_private_imports_in_core() -> None:
    assert cxas_scrapi.__file__ is not None
    core_root = Path(cxas_scrapi.__file__).parent / "core"
    violations = [
        v
        for py_path in sorted(core_root.rglob("*.py"))
        for v in _private_imports_in_file(
            py_path, py_path.relative_to(core_root).as_posix()
        )
    ]
    assert violations == []
