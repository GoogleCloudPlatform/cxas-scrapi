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

# Frozen pre-existing cross-module private imports from baseline commit d85ae22d.
# Do NOT add new entries here; export public symbols instead.
_LEGACY_PRIVATE_IMPORT_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("cli/app.py", "_decode_cxas"),
        ("cli/app.py", "_now"),
        ("cli/app.py", "_to_iso"),
        ("cli/env_cli.py", "_env_name_from_path"),
        ("cli/hot_patch_cli.py", "_AppScopedAdapter"),
        ("cli/lock_cli.py", "_resolve_app_args"),
        ("cli/versions_cli.py", "_resolve_app_args"),
        ("collab/snapshot_testing.py", "_PINNED_APP_VERSION"),
        ("collab/workspace.py", "_app_push"),
        ("evals/runner.py", "_load_sim_test_cases"),
        ("evals/shadow_evals.py", "_DEFAULT_EVAL_MODEL"),
        ("evals/shadow_evals.py", "_DEFAULT_SIM_USER_MODEL"),
        ("evals/shadow_evals.py", "_FIRST_UTTERANCE"),
        ("evals/shadow_evals.py", "_MAX_TURNS"),
        ("evals/simulation_evals.py", "_parse_pass_fail"),
        ("migration/instruction_lint.py", "_RULE_REGISTRY"),
        ("utils/env_vars.py", "_RESOURCE_DESCRIPTORS"),
        ("utils/lint_rules/runtime_traps.py", "_resolve_cb_type"),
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
            and (rel, alias.name) not in _LEGACY_PRIVATE_IMPORT_ALLOWLIST
        )
    return violations


def test_no_new_cross_module_private_imports_in_src() -> None:
    assert cxas_scrapi.__file__ is not None
    src_root = Path(cxas_scrapi.__file__).resolve().parent
    violations = [
        v
        for py_path in sorted(src_root.rglob("*.py"))
        for v in _private_imports_in_file(
            py_path, py_path.relative_to(src_root).as_posix()
        )
    ]
    assert violations == []
