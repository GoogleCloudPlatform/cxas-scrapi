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

"""Read-only ``python_lib`` bundle verification backing lint rule ``C025``.

The checks reuse the bundler's own import resolution
(:func:`compute_closure`) so lint and ``cxas build`` agree on which
``python_lib`` modules an entrypoint needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
)
from cxas_scrapi.core.python_bundler._bundler import (
    PYTHON_ENV_FILES_DIR,
    PYTHON_LIB_DIR,
    ModuleTable,
    PythonBundlerError,
    SharedBundleInspection,
    compute_closure,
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


def _first_python_lib_import_line(source: str) -> int | None:
    """Line of the first required runtime ``python_lib`` import, if any."""
    return next(
        (
            imp.lineno
            for imp in collect_runtime_imports(source)
            if imp.level == 0
            and not imp.is_optional
            and is_python_lib_module(imp.module)
        ),
        None,
    )


def _is_native_python_env(app_dir: Path) -> bool:
    """Return True when ``app_dir`` was built with ``--native-python-env``."""
    manifest_path = app_dir / BUILD_MANIFEST_FILENAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return False
    try:
        manifest = BuildManifest.load_json(manifest_path)
    except (OSError, ValueError):
        return False
    return bool(manifest.python_lib and manifest.python_lib.native_python_env)


def _check_without_local_lib(
    ep: Path,
    insp: SharedBundleInspection,
    source: str,
    *,
    env_files_present: bool,
) -> list[SharedPythonIssue]:
    """No ``python_lib/`` on disk: bundle or ``pythonEnvFiles/`` satisfies."""
    if insp.has_bundle or env_files_present:
        return []
    line = _first_python_lib_import_line(source)
    if line is None:
        return []
    return [
        SharedPythonIssue(
            ep,
            f"Imports {PYTHON_LIB_DIR}.* without a CXAS bundle block "
            f"or a local {PYTHON_LIB_DIR}/ — guaranteed "
            "ModuleNotFoundError in the CES runtime.",
            f"Add {PYTHON_LIB_DIR}/ and run `cxas build`, or drop the import.",
            line,
        )
    ]


def _check_against_local_lib(
    ep: Path,
    insp: SharedBundleInspection,
    modules: ModuleTable,
    source: str,
    *,
    native_env_ready: bool,
) -> list[SharedPythonIssue]:
    """Compare the bundle with what ``cxas build`` would emit today."""
    try:
        expected = compute_closure(source, modules, str(ep))
    except PythonBundlerError as exc:
        return [
            SharedPythonIssue(
                ep, str(exc), "Fix the import or the module.", exc.lineno or 1
            )
        ]
    if not insp.has_bundle:
        if not expected or native_env_ready:
            return []
        return [
            SharedPythonIssue(
                ep,
                f"Imports {PYTHON_LIB_DIR}.* but has no CXAS bundle block.",
                line=_first_python_lib_import_line(source) or 1,
                severity="warning",
            )
        ]
    expected_table = {name: modules[name] for name in expected}
    if expected_table == insp.bundled_modules:
        return []
    changed = sorted(
        name
        for name in set(expected_table) | set(insp.bundled_modules)
        if expected_table.get(name) != insp.bundled_modules.get(name)
    )
    return [
        SharedPythonIssue(
            ep,
            f"CXAS bundle block is stale for {', '.join(changed)} "
            f"({PYTHON_LIB_DIR}/ sources or imports differ).",
            severity="warning",
        )
    ]


def _check_entrypoint(
    ep: Path,
    insp: SharedBundleInspection,
    modules: ModuleTable | None,
    *,
    env_files_present: bool,
    native_env_ready: bool,
) -> list[SharedPythonIssue]:
    if insp.error is not None:
        return [SharedPythonIssue(ep, insp.error)]
    if insp.has_bundle:
        # The embedded block must satisfy the entrypoint on its own: that is
        # exactly what the CES runtime sees (direct and transitive imports).
        try:
            compute_closure(insp.source, insp.bundled_modules, str(ep))
        except PythonBundlerError as exc:
            return [
                SharedPythonIssue(
                    ep,
                    f"{exc} — missing from the CXAS bundle block.",
                    line=exc.lineno or 1,
                )
            ]
    if modules is None:
        return _check_without_local_lib(
            ep, insp, insp.source, env_files_present=env_files_present
        )
    return _check_against_local_lib(
        ep, insp, modules, insp.source, native_env_ready=native_env_ready
    )


def verify_shared_python(app_dir: Path) -> list[SharedPythonIssue]:
    """Return ``python_lib`` / bundle-block findings for ``app_dir``."""
    python_lib = app_dir / PYTHON_LIB_DIR
    modules: ModuleTable | None = None
    try:
        if python_lib.is_symlink() or python_lib.is_dir():
            modules, _, _ = load_python_lib_modules(python_lib)
        entrypoints = discover_entrypoints(app_dir)
    except PythonBundlerError as exc:
        return [SharedPythonIssue(app_dir, str(exc), "Fix the reported file.")]
    env_files_present = (app_dir / PYTHON_ENV_FILES_DIR).is_dir()
    native_env_ready = env_files_present and _is_native_python_env(app_dir)
    issues: list[SharedPythonIssue] = []
    for ep in entrypoints:
        issues.extend(
            _check_entrypoint(
                ep,
                inspect_shared_bundle(ep),
                modules,
                env_files_present=env_files_present,
                native_env_ready=native_env_ready,
            )
        )
    return issues
