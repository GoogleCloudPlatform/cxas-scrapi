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

"""Header-preserving bundle splicing and ``python_lib/`` orchestration."""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

from cxas_scrapi.core.python_bundler._codec import (
    LINE_RE,
    remove_existing_bundle,
    render_bundle,
)
from cxas_scrapi.core.python_bundler._deps import (
    ENTRYPOINT_MODULE,
    compute_dependency_closure,
    find_closure_unresolved_targets,
    find_unresolved_python_lib_targets,
    parent_module_names,
    topo_sort_modules,
)
from cxas_scrapi.core.python_bundler._paths import (
    MAX_BUNDLE_BYTES_PER_FILE,
    BundleSizeError,
    PythonBundlerError,
    assert_confined_path,
    compile_python_source,
    discover_entrypoints,
    is_python_lib_module,
    scan_python_lib_tree,
)

if TYPE_CHECKING:
    from pathlib import Path

_PEP263_CODING_RE = re.compile(
    r"^[ \t\f]*#.*?coding[:=][ \t]*([-_.a-zA-Z0-9]+)"
)


def _leading_header_lines(lines: list[str]) -> int:
    if not lines:
        return 0
    count = (
        1
        if (lines[0].startswith("#!") or _PEP263_CODING_RE.match(lines[0]))
        else 0
    )
    if len(lines) >= 2 and _PEP263_CODING_RE.match(lines[1]):
        first = lines[0].lstrip(" \t\f")
        if not first.strip() or first.startswith("#"):
            count = 2
    return count


def _header_anchor_stmt(tree: ast.Module) -> ast.stmt | None:
    anchor: ast.stmt | None = None
    for idx, stmt in enumerate(tree.body):
        is_doc = (
            idx == 0
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        )
        is_future = (
            isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__"
        )
        if is_doc or is_future:
            anchor = stmt
            continue
        break
    return anchor


def _parse_header_anchor(body: str) -> ast.stmt | None:
    try:
        return _header_anchor_stmt(ast.parse(body))
    except (SyntaxError, ValueError):
        return None


def _skip_inline_gap(lines: list[str], idx: int, text: str) -> tuple[int, str]:
    """Skip blanks and backslash continuations after a header statement."""
    text = text.lstrip(" \t\f")
    while text.rstrip("\r\n") == "\\" and idx + 1 < len(lines):
        idx += 1
        text = lines[idx].lstrip(" \t\f")
    return idx, text


def _split_after_anchor(
    lines: list[str], end_lineno: int, end_col_offset: int | None, newline: str
) -> tuple[str, str]:
    idx = end_lineno - 1
    if end_col_offset is None:
        return "".join(lines[:end_lineno]), "".join(lines[end_lineno:])
    raw_line = lines[idx].encode("utf-8")
    cur, rest = _skip_inline_gap(
        lines, idx, raw_line[end_col_offset:].decode("utf-8")
    )
    if rest.startswith(";"):
        cur, rest = _skip_inline_gap(lines, cur, rest[1:])
        if rest and not rest.startswith(("\n", "\r", "#")):
            prefix = raw_line[:end_col_offset].decode("utf-8")
            return (
                "".join(lines[:idx]) + prefix + newline,
                rest + "".join(lines[cur + 1 :]),
            )
    return "".join(lines[: cur + 1]), "".join(lines[cur + 1 :])


def _split_for_bundle_insert(content: str, newline: str) -> tuple[str, str]:
    """Split after BOM, shebang, coding cookie, docstring, and __future__."""
    bom = "\ufeff" if content.startswith("\ufeff") else ""
    body = content[len(bom) :]
    lines = LINE_RE.findall(body)
    split_line = _leading_header_lines(lines)
    anchor = _parse_header_anchor(body)

    if anchor is not None and anchor.end_lineno is not None:
        head, tail = _split_after_anchor(
            lines, anchor.end_lineno, anchor.end_col_offset, newline
        )
    elif split_line == 0:
        return bom, body
    else:
        head = "".join(lines[:split_line])
        tail = "".join(lines[split_line:])
    if head and not head.endswith(("\n", "\r")):
        head += newline
    return bom + head, tail


def _module_spec_from_path(
    path: Path, search_root: Path
) -> tuple[str, bool] | None:
    *dir_parts, fname = path.relative_to(search_root).parts
    stem = fname.removesuffix(".py")
    if not all(part.isidentifier() for part in dir_parts):
        return None
    is_pkg = stem == "__init__"
    if not is_pkg and not stem.isidentifier():
        return None
    mod_name = ".".join(dir_parts if is_pkg else (*dir_parts, stem))
    return (mod_name, is_pkg) if is_python_lib_module(mod_name) else None


def _collect_module_paths(
    py_files: list[Path], search_root: Path
) -> tuple[dict[str, Path], set[str]]:
    mod_paths: dict[str, Path] = {}
    packages: set[str] = set()
    for path in py_files:
        spec = _module_spec_from_path(path, search_root)
        if spec is None:
            continue
        mod_name, is_pkg = spec
        if is_pkg:
            packages.add(mod_name)
            mod_paths[mod_name] = path
        elif mod_name not in packages:
            mod_paths[mod_name] = path
    leaves = set(mod_paths) - packages
    if leaves:
        mod_paths = {
            mod: path
            for mod, path in mod_paths.items()
            if leaves.isdisjoint(parent_module_names(mod))
        }
        packages.intersection_update(mod_paths)
    return mod_paths, packages


def _read_shared_source(mod_name: str, path: Path) -> str:
    try:
        return path.read_text("utf-8").removeprefix("\ufeff")
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot read shared module ({path}): {exc}"
        ) from exc
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"Shared module {mod_name} ({path}) is not valid UTF-8: {exc}"
        ) from exc


def _load_available_modules(
    plib: Path,
) -> tuple[dict[str, str], dict[str, Path], set[str], set[str]]:
    search_root = plib.parent
    py_files, ns_dirs = scan_python_lib_tree(plib, search_root=search_root)
    mod_paths, packages = _collect_module_paths(py_files, search_root)
    available = {
        mod_name: _read_shared_source(mod_name, path)
        for mod_name, path in mod_paths.items()
    }
    leaves = set(available) - packages
    candidate_dirs = {
        d for d in ns_dirs if leaves.isdisjoint(parent_module_names(d))
    }
    candidate_dirs.update(
        parent
        for mod_name in available
        for parent in parent_module_names(mod_name)
        if is_python_lib_module(parent)
    )
    return available, mod_paths, packages, candidate_dirs - set(available)


def _validate_closure_syntax(
    closure: set[str],
    validated: set[str],
    available_modules: dict[str, str],
    module_paths: dict[str, Path],
) -> None:
    for mod in sorted(closure - validated):
        try:
            compile_python_source(
                available_modules[mod], str(module_paths[mod])
            )
        except (SyntaxError, ValueError) as exc:
            raise PythonBundlerError(
                f"Shared module {mod} ({module_paths[mod]}) is not valid "
                f"Python: {exc}"
            ) from exc
        validated.add(mod)


def _read_and_prepare_entrypoint(ep: Path, app_dir: Path) -> tuple[str, str]:
    assert_confined_path(ep, app_dir, label="app_dir")
    try:
        original = ep.read_bytes().decode("utf-8")
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot read entrypoint ({ep}): {exc}"
        ) from exc
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid UTF-8: {exc}"
        ) from exc
    content = remove_existing_bundle(original, ep)
    try:
        compile_python_source(content.removeprefix("\ufeff"), str(ep))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid Python: {exc}"
        ) from exc
    return original, content


def _write_entrypoint(ep: Path, content: str) -> None:
    try:
        ep.write_bytes(content.encode("utf-8"))
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot write entrypoint ({ep}): {exc}"
        ) from exc


def _check_unresolved_imports(
    ep: Path,
    content: str,
    module_closure: set[str],
    available_modules: dict[str, str],
    module_paths: dict[str, Path],
    packages: set[str],
    namespace_packages: set[str],
) -> None:
    ep_unresolved = find_unresolved_python_lib_targets(
        content,
        ENTRYPOINT_MODULE,
        available_modules,
        namespace_packages,
    )
    if ep_unresolved:
        target, lineno = ep_unresolved[0]
        raise PythonBundlerError(
            f"Unresolved shared Python import '{target}' in {ep} "
            f"(line {lineno})"
        )
    mod_unresolved = find_closure_unresolved_targets(
        module_closure, available_modules, packages, namespace_packages
    )
    if mod_unresolved:
        mod_name, target, lineno = mod_unresolved[0]
        raise PythonBundlerError(
            f"Unresolved shared Python import '{target}' in "
            f"{module_paths[mod_name]} (line {lineno})"
        )


def _bundle_single_entrypoint(
    ep: Path,
    app_dir: Path,
    available_modules: dict[str, str],
    module_paths: dict[str, Path],
    packages: set[str],
    namespace_packages: set[str],
    validated: set[str],
    *,
    native_python_env: bool,
) -> int:
    original, content = _read_and_prepare_entrypoint(ep, app_dir)
    module_closure, ns_closure = compute_dependency_closure(
        content, available_modules, packages, namespace_packages
    )
    _validate_closure_syntax(
        module_closure, validated, available_modules, module_paths
    )
    _check_unresolved_imports(
        ep,
        content,
        module_closure,
        available_modules,
        module_paths,
        packages,
        namespace_packages,
    )
    if native_python_env or (not module_closure and not ns_closure):
        if content != original:
            _write_entrypoint(ep, content)
        return 0

    subset = {m: available_modules[m] for m in module_closure}
    _, bundle_text = render_bundle(
        topo_sort_modules(subset, packages), packages, ns_closure
    )
    newline = "\r\n" if "\r\n" in content else "\n"
    formatted = (
        bundle_text.replace("\n", "\r\n") if newline == "\r\n" else bundle_text
    )
    bundle_size = len(formatted.encode("utf-8"))
    if bundle_size > MAX_BUNDLE_BYTES_PER_FILE:
        raise BundleSizeError(
            f"Bundle for {ep} exceeded {MAX_BUNDLE_BYTES_PER_FILE} bytes"
        )

    head, tail = _split_for_bundle_insert(content, newline)
    _write_entrypoint(ep, head + formatted + tail)
    return bundle_size


def bundle_shared_python(
    app_dir: Path,
    python_lib: Path,
    *,
    native_python_env: bool = False,
) -> dict[str, int]:
    """Tree-shaking AST bundler embedding ``class _CXAS_SHARED_BUNDLE:``."""
    available, mod_paths, packages, ns_packages = _load_available_modules(
        python_lib
    )
    validated: set[str] = set()
    return {
        ep.relative_to(app_dir).as_posix(): _bundle_single_entrypoint(
            ep,
            app_dir,
            available,
            mod_paths,
            packages,
            ns_packages,
            validated,
            native_python_env=native_python_env,
        )
        for ep in discover_entrypoints(app_dir)
    }
