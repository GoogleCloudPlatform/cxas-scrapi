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

"""Read-only ``python_lib`` bundle verification backing lint rule ``C025``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cxas_scrapi.core.python_bundler._bundler import (
    PYTHON_LIB_DIR,
    ModuleTable,
    PythonBundlerError,
    SharedBundleInspection,
    discover_entrypoints,
    inspect_shared_bundle,
    is_python_lib_module,
    load_python_lib_modules,
)
from cxas_scrapi.utils.python_ast import collect_runtime_imports

if TYPE_CHECKING:
    from pathlib import Path

_REBUILD = "Run `cxas build` to (re)bundle python_lib/ before pushing to CES."


@dataclass(frozen=True)
class SharedPythonIssue:
    """One ``C025`` finding; ``severity`` is ``"error"`` or ``"warning"``."""

    file_path: Path
    message: str
    suggestion: str = _REBUILD
    line: int = 1
    severity: str = "error"


def _check_entrypoint(
    ep: Path, insp: SharedBundleInspection, modules: ModuleTable | None
) -> list[SharedPythonIssue]:
    if insp.error is not None:
        return [SharedPythonIssue(ep, insp.error)]
    try:
        source = ep.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [SharedPythonIssue(ep, f"Cannot read entrypoint: {exc}")]
    imports = [
        imp
        for imp in collect_runtime_imports(source)
        if imp.level == 0
        and not imp.is_optional
        and is_python_lib_module(imp.module)
    ]
    if not imports:
        return []
    if not insp.has_bundle:
        if modules is None:
            return [
                SharedPythonIssue(
                    ep,
                    f"Imports {PYTHON_LIB_DIR}.* without a CXAS bundle block "
                    f"or a local {PYTHON_LIB_DIR}/ — guaranteed "
                    "ModuleNotFoundError in the CES runtime.",
                    f"Add {PYTHON_LIB_DIR}/ and run `cxas build`, or drop the "
                    "import.",
                    imports[0].lineno,
                )
            ]
        return [
            SharedPythonIssue(
                ep,
                f"Imports {PYTHON_LIB_DIR}.* but has no CXAS bundle block.",
                line=imports[0].lineno,
                severity="warning",
            )
        ]
    issues = [
        SharedPythonIssue(
            ep,
            f"Imports '{imp.module}' which is missing from the CXAS bundle "
            "block.",
            line=imp.lineno,
        )
        for imp in imports
        if imp.module not in insp.bundled_modules
    ]
    stale = sorted(
        name
        for name, src in insp.bundled_modules.items()
        if modules is not None and name in modules and modules[name][0] != src
    )
    if stale:
        issues.append(
            SharedPythonIssue(
                ep,
                f"CXAS bundle block is stale for {', '.join(stale)} "
                f"({PYTHON_LIB_DIR}/ sources differ).",
                severity="warning",
            )
        )
    return issues


def verify_shared_python(app_dir: Path) -> list[SharedPythonIssue]:
    """Return ``python_lib`` / bundle-block findings for ``app_dir``."""
    python_lib = app_dir / PYTHON_LIB_DIR
    modules: ModuleTable | None = None
    try:
        if python_lib.is_dir():
            modules = load_python_lib_modules(python_lib)
        entrypoints = discover_entrypoints(app_dir)
    except PythonBundlerError as exc:
        return [SharedPythonIssue(app_dir, str(exc), "Fix the reported file.")]
    issues: list[SharedPythonIssue] = []
    for ep in entrypoints:
        issues.extend(_check_entrypoint(ep, inspect_shared_bundle(ep), modules))
    return issues
