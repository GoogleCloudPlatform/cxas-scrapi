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

"""Repo-wide import hygiene tests for ``src/cxas_scrapi``."""

from __future__ import annotations

import ast
from pathlib import Path

import cxas_scrapi

# Frozen pre-existing cross-module private imports from baseline commit 5278cea8.
# Do NOT add new files here; export public symbols instead.
_LEGACY_PRIVATE_IMPORT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "cli/versions_cli.py",
        "cli/hot_patch_cli.py",
        "evals/simulation_evals.py",
        "evals/shadow_evals.py",
        "evals/runner.py",
        "migration/instruction_lint.py",
        "utils/lint_rules/runtime_traps.py",
        "utils/env_vars.py",
    }
)


def _private_imports_in_file(py_path: Path, rel: str) -> list[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        mod = node.module or ""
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


def test_no_new_cross_module_private_imports_in_src() -> None:
    assert cxas_scrapi.__file__ is not None
    src_root = Path(cxas_scrapi.__file__).resolve().parent
    violations = [
        v
        for py_path in sorted(src_root.rglob("*.py"))
        if (rel := py_path.relative_to(src_root).as_posix())
        not in _LEGACY_PRIVATE_IMPORT_ALLOWLIST
        for v in _private_imports_in_file(py_path, rel)
    ]
    assert violations == []
