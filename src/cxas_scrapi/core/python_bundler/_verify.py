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

"""Shared-Python integrity verification powering lint rule ``C025``."""

from __future__ import annotations

import ast
import warnings
from typing import TYPE_CHECKING

from cxas_scrapi.core.python_bundler._codec import (
    SharedBundleInspection,
    inspect_shared_bundle,
)
from cxas_scrapi.core.python_bundler._deps import (
    find_closure_unresolved_targets,
    parent_module_names,
)
from cxas_scrapi.core.python_bundler._env_files import validate_env_manifest
from cxas_scrapi.core.python_bundler._paths import (
    BUNDLE_SENTINEL_NAME,
    ENV_CONTENT_DIR,
    ENV_FILES_DIR,
    ENV_MANIFEST_FILE,
    PYTHON_LIB_DIR,
    PYTHON_LIB_PREFIX,
    SharedPythonIssue,
    compile_python_source,
    discover_entrypoints,
    is_python_lib_module,
    scan_python_lib_tree,
)
from cxas_scrapi.utils.python_ast import RuntimeImport, collect_runtime_imports

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


def _check_single_shared_file(py_path: Path) -> SharedPythonIssue | None:
    try:
        src = py_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return SharedPythonIssue(
            file_path=py_path,
            message=f"Failed to read shared Python file as UTF-8: {exc}",
            suggestion="Re-save the Python file using UTF-8 encoding.",
        )
    try:
        compile_python_source(src.removeprefix("\ufeff"), str(py_path))
    except (SyntaxError, ValueError) as exc:
        msg = exc.msg if isinstance(exc, SyntaxError) else str(exc)
        line = exc.lineno if isinstance(exc, SyntaxError) else None
        return SharedPythonIssue(
            file_path=py_path,
            line=line,
            message=f"Syntax error in shared Python file: {msg}",
            suggestion="Fix the Python syntax error.",
        )
    return None


def _check_shared_py_syntax(
    app_dir: Path, env_dir: Path
) -> list[SharedPythonIssue]:
    issues: list[SharedPythonIssue] = []
    roots = [app_dir / PYTHON_LIB_DIR]
    if not env_dir.is_symlink():
        roots.append(env_dir / ENV_CONTENT_DIR)
    for py_root in roots:
        py_files, _ = scan_python_lib_tree(py_root, skip_symlinks=True)
        for py_path in py_files:
            issue = _check_single_shared_file(py_path)
            if issue is not None:
                issues.append(issue)
    return issues


def _modules_cover_import(
    modules: Iterable[str],
    ancestors: Iterable[str],
    imp: RuntimeImport,
) -> bool:
    mod_set = modules if isinstance(modules, (set, frozenset)) else set(modules)
    anc_set = (
        ancestors if isinstance(ancestors, (set, frozenset)) else set(ancestors)
    )
    if imp.module in mod_set:
        return True
    if imp.imported_name is None:
        return imp.module in anc_set
    if imp.imported_name == "*":
        return False
    full = f"{imp.module}.{imp.imported_name}"
    return full in mod_set or full in anc_set


def _report_missing_imports(
    py_path: Path,
    imports: list[RuntimeImport],
    covered_modules: Iterable[str],
    covered_ancestors: Iterable[str],
    *,
    message_template: str,
    suggestion: str,
) -> list[SharedPythonIssue]:
    issues: list[SharedPythonIssue] = []
    reported: set[str] = set()
    for imp in imports:
        if imp.is_optional or _modules_cover_import(
            covered_modules, covered_ancestors, imp
        ):
            continue
        label = (
            f"{imp.module}.{imp.imported_name}"
            if imp.imported_name and imp.imported_name != "*"
            else imp.module
        )
        if label in reported:
            continue
        reported.add(label)
        issues.append(
            SharedPythonIssue(
                file_path=py_path,
                line=imp.lineno,
                message=message_template.format(label=label),
                suggestion=suggestion,
            )
        )
    return issues


def _parse_and_compile_entrypoint(
    src: str, py_path: Path
) -> tuple[ast.AST | None, SharedPythonIssue | None]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src.removeprefix("\ufeff"), filename=str(py_path))
            compile(tree, str(py_path), "exec")
    except (SyntaxError, ValueError) as exc:
        msg = exc.msg if isinstance(exc, SyntaxError) else str(exc)
        line = exc.lineno if isinstance(exc, SyntaxError) else None
        return None, SharedPythonIssue(
            file_path=py_path,
            line=line,
            message=f"Syntax error in Python entrypoint: {msg}",
            suggestion="Fix the Python syntax error.",
        )
    return tree, None


def _read_lint_module(
    path: Path, search_root: Path, packages: set[str]
) -> tuple[str, str]:
    rel = path.relative_to(search_root).as_posix()
    mod_name = rel.removesuffix(".py").replace("/", ".")
    if mod_name.endswith(".__init__"):
        mod_name = mod_name.removesuffix(".__init__")
        packages.add(mod_name)
    try:
        src = path.read_text(encoding="utf-8").removeprefix("\ufeff")
    except (OSError, UnicodeDecodeError):
        src = ""
    return mod_name, src


def _load_lint_shared_modules(
    app_dir: Path, env_dir: Path
) -> tuple[dict[str, str], dict[str, Path], set[str], set[str]]:
    env_content = env_dir / ENV_CONTENT_DIR
    roots = [(app_dir, app_dir / PYTHON_LIB_DIR)]
    if not env_dir.is_symlink() and not env_content.is_symlink():
        roots.insert(0, (env_content, env_content / PYTHON_LIB_DIR))

    available: dict[str, str] = {}
    mod_paths: dict[str, Path] = {}
    packages: set[str] = set()
    candidate_dirs: set[str] = set()
    for search_root, plib in roots:
        py_files, ns_dirs = scan_python_lib_tree(
            plib, search_root=search_root, skip_symlinks=True
        )
        candidate_dirs.update(ns_dirs)
        for path in py_files:
            mod_name, src = _read_lint_module(path, search_root, packages)
            available[mod_name] = src
            mod_paths[mod_name] = path

    candidate_dirs.update(
        parent
        for mod_name in available
        for parent in parent_module_names(mod_name)
        if is_python_lib_module(parent)
    )
    return available, mod_paths, packages, candidate_dirs - set(available)


def _check_shared_py_unresolved(
    app_dir: Path,
    env_dir: Path,
    *,
    has_env_manifest: bool,
    declared_modules: set[str],
    declared_ancestors: set[str],
    has_local_py_lib: bool,
) -> tuple[list[SharedPythonIssue], set[tuple[str, str]]]:
    available, mod_paths, packages, ns_packages = _load_lint_shared_modules(
        app_dir, env_dir
    )
    if not available:
        return [], set()

    if has_env_manifest and not has_local_py_lib:
        check_mods = {
            m: s for m, s in available.items() if m in declared_modules
        }
        check_ns = declared_ancestors - set(check_mods)
    else:
        check_mods = available
        check_ns = ns_packages

    issues: list[SharedPythonIssue] = []
    reported_pairs: set[tuple[str, str]] = set()
    for mod_name, target, lineno in find_closure_unresolved_targets(
        check_mods, check_mods, packages, check_ns
    ):
        pair = (mod_name, target)
        if pair in reported_pairs:
            continue
        reported_pairs.add(pair)
        issues.append(
            SharedPythonIssue(
                file_path=mod_paths[mod_name],
                line=lineno,
                message=(
                    f"Shared module '{mod_name}' imports unresolved '{target}'."
                ),
                suggestion=(
                    f"Add the missing module under {PYTHON_LIB_DIR}/ or fix "
                    "the import."
                ),
            )
        )
    return issues, reported_pairs


def _report_bundled_transitive_missing(
    py_path: Path,
    unresolved_transitive: tuple[tuple[str, str, int], ...],
    disk_reported: set[tuple[str, str]],
) -> list[SharedPythonIssue]:
    issues: list[SharedPythonIssue] = []
    seen: set[tuple[str, str]] = set()
    for mod_name, target, lineno in unresolved_transitive:
        pair = (mod_name, target)
        if pair in disk_reported or pair in seen:
            continue
        seen.add(pair)
        issues.append(
            SharedPythonIssue(
                file_path=py_path,
                message=(
                    f"Bundled module '{mod_name}' imports '{target}' "
                    f"(line {lineno}), which is not included in the inline "
                    f"{BUNDLE_SENTINEL_NAME} block."
                ),
                suggestion=(
                    f"Add the missing module under {PYTHON_LIB_DIR}/ and "
                    f"re-run cxas build to refresh {BUNDLE_SENTINEL_NAME}."
                ),
            )
        )
    return issues


def _check_import_coverage(
    py_path: Path,
    py_lib_imports: list[RuntimeImport],
    inspection: SharedBundleInspection,
    *,
    has_env_manifest: bool,
    declared_modules: set[str],
    declared_ancestors: set[str],
    has_local_py_lib: bool,
    disk_reported: set[tuple[str, str]],
) -> list[SharedPythonIssue]:
    if inspection.has_bundle:
        issues = _report_missing_imports(
            py_path,
            py_lib_imports,
            inspection.bundled_modules,
            inspection.ancestor_packages,
            message_template=(
                "Imports '{label}' which is not included in the inline "
                f"{BUNDLE_SENTINEL_NAME} block."
            ),
            suggestion=(
                "Re-run cxas build to refresh the inline "
                f"{BUNDLE_SENTINEL_NAME} block."
            ),
        )
        issues.extend(
            _report_bundled_transitive_missing(
                py_path, inspection.unresolved_transitive, disk_reported
            )
        )
        return issues
    if has_env_manifest:
        return _report_missing_imports(
            py_path,
            py_lib_imports,
            declared_modules,
            declared_ancestors,
            message_template=(
                "Imports '{label}' which is missing from "
                f"{ENV_FILES_DIR}/{ENV_CONTENT_DIR}/ or "
                f"{ENV_FILES_DIR}/{ENV_MANIFEST_FILE}."
            ),
            suggestion=(
                "Re-run cxas build with --native-python-env or add the "
                f"missing module under {PYTHON_LIB_DIR}/."
            ),
        )
    first_line = py_lib_imports[0].lineno
    if has_local_py_lib:
        return [
            SharedPythonIssue(
                file_path=py_path,
                line=first_line,
                severity="warning",
                message=(
                    f"Imports {PYTHON_LIB_PREFIX}* without inline "
                    f"{BUNDLE_SENTINEL_NAME} or {ENV_FILES_DIR}; run "
                    "cxas build before deploying to CES."
                ),
                suggestion=(
                    f"Run cxas build to bundle {PYTHON_LIB_DIR}/ before "
                    "pushing to CES."
                ),
            )
        ]
    return [
        SharedPythonIssue(
            file_path=py_path,
            line=first_line,
            message=(
                f"Imports {PYTHON_LIB_PREFIX}* with neither "
                f"{BUNDLE_SENTINEL_NAME} nor {ENV_FILES_DIR} — "
                "guaranteed ModuleNotFoundError in CES runtime."
            ),
            suggestion=(
                f"Provide {PYTHON_LIB_DIR}/ and bundle via cxas build, "
                f"or remove the {PYTHON_LIB_DIR} import."
            ),
        )
    ]


def _check_entrypoint(
    py_path: Path,
    *,
    has_env_manifest: bool,
    declared_modules: set[str],
    declared_ancestors: set[str],
    has_local_py_lib: bool,
    disk_reported: set[tuple[str, str]],
) -> list[SharedPythonIssue]:
    try:
        src = py_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [
            SharedPythonIssue(
                file_path=py_path,
                message=f"Failed to read Python entrypoint as UTF-8: {exc}",
                suggestion=(
                    "Ensure the Python entrypoint is readable and UTF-8 "
                    "encoded."
                ),
            )
        ]

    inspection = inspect_shared_bundle(src, py_path)
    if inspection.error is not None:
        return [
            SharedPythonIssue(
                file_path=py_path,
                message=inspection.error,
                suggestion=(
                    "Re-bundle with cxas build or restore the top-level "
                    f"`class {BUNDLE_SENTINEL_NAME}:` block."
                ),
            )
        ]

    tree, syntax_issue = _parse_and_compile_entrypoint(src, py_path)
    if syntax_issue is not None or tree is None:
        return [syntax_issue] if syntax_issue is not None else []

    py_lib_imports = [
        imp
        for imp in collect_runtime_imports(tree)
        if imp.level == 0
        and not imp.is_optional
        and is_python_lib_module(imp.module)
    ]
    if not py_lib_imports and not inspection.unresolved_transitive:
        return []
    return _check_import_coverage(
        py_path,
        py_lib_imports,
        inspection,
        has_env_manifest=has_env_manifest,
        declared_modules=declared_modules,
        declared_ancestors=declared_ancestors,
        has_local_py_lib=has_local_py_lib,
        disk_reported=disk_reported,
    )


def verify_shared_python(app_dir: Path) -> list[SharedPythonIssue]:
    """Verify ``python_lib/``, ``pythonEnvFiles/``, and bundled entrypoints."""
    env_dir = app_dir / ENV_FILES_DIR
    issues = _check_shared_py_syntax(app_dir, env_dir)
    has_env, declared_mods, declared_ancs, manifest_issues = (
        validate_env_manifest(env_dir)
    )
    issues.extend(manifest_issues)

    local_py_lib = app_dir / PYTHON_LIB_DIR
    has_local_py_lib = local_py_lib.is_dir() and not local_py_lib.is_symlink()
    unresolved_issues, disk_reported = _check_shared_py_unresolved(
        app_dir,
        env_dir,
        has_env_manifest=has_env,
        declared_modules=declared_mods,
        declared_ancestors=declared_ancs,
        has_local_py_lib=has_local_py_lib,
    )
    issues.extend(unresolved_issues)

    for py_path in discover_entrypoints(app_dir, skip_symlinks=True):
        issues.extend(
            _check_entrypoint(
                py_path,
                has_env_manifest=has_env,
                declared_modules=declared_mods,
                declared_ancestors=declared_ancs,
                has_local_py_lib=has_local_py_lib,
                disk_reported=disk_reported,
            )
        )
    return issues
