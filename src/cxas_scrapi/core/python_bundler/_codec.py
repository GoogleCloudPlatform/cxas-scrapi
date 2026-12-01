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

"""AST-sliced bundle codec, verification, splicing, and orchestration."""

from __future__ import annotations

import ast
import functools
import hashlib
import importlib.resources
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from cxas_scrapi.core.python_bundler._deps import (
    ENTRYPOINT_MODULE,
    bundle_digest,
    compute_ancestor_packages,
    compute_dependency_closure,
    effective_module_digest,
    find_closure_unresolved_targets,
    find_unresolved_python_lib_targets,
    get_module_dependencies,
    module_filename,
    parent_module_names,
    topo_sort_modules,
)
from cxas_scrapi.core.python_bundler._env_files import (
    synthesize_python_env_files,
)
from cxas_scrapi.core.python_bundler._paths import (
    BUNDLE_DIGEST_HEX_LEN,
    BUNDLE_SENTINEL_NAME,
    ENV_CONTENT_DIR,
    ENV_FILES_DIR,
    MAX_BUNDLE_BYTES_PER_FILE,
    PYTHON_LIB_DIR,
    BundleDigestMismatchError,
    BundleSizeError,
    PythonBundlerError,
    assert_confined_path,
    compile_python_source,
    discover_entrypoints,
    is_python_lib_module,
    locate_python_lib,
    scan_python_lib_tree,
)

_LOADER_FILENAME = "_loader.py"
_HEADER_ATTRS = ("DIGEST", "MODULES", "NAMESPACES")
_HEX_CHARS = frozenset("0123456789abcdef")
_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+")
_PEP263_CODING_RE = re.compile(
    r"^[ \t\f]*#.*?coding[:=][ \t]*([-_.a-zA-Z0-9]+)"
)
_LEGACY_LOADER_SUFFIX_DIGESTS: frozenset[str] = frozenset()

_ModEntry = tuple[str, bool, str, str, str]


@dataclass(frozen=True)
class SharedBundleInspection:
    """Result of inspecting an entrypoint for ``_CXAS_SHARED_BUNDLE``."""

    has_bundle: bool
    bundled_modules: frozenset[str] = frozenset()
    ancestor_packages: frozenset[str] = frozenset()
    unresolved_transitive: tuple[tuple[str, str, int], ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class EntrypointBundleInspection:
    """Shared-bundle facts for one callback/tool entrypoint.

    ``clean_source`` is the entrypoint with any ``_CXAS_SHARED_BUNDLE`` block
    removed; ``digest`` is the canonical bundle digest (``None`` when the
    entrypoint uses no shared modules); ``modules`` / ``packages`` describe
    the bundled (or, for unbundled entrypoints, the resolvable) closure.
    """

    clean_source: str
    digest: str | None = None
    modules: dict[str, str] = field(default_factory=dict)
    packages: frozenset[str] = frozenset()


class _BundleScan(NamedTuple):
    node: ast.ClassDef | None = None
    error: str | None = None


def _assign_target_name(stmt: ast.stmt, *, allow_annotated: bool) -> str | None:
    if (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
    ):
        return stmt.targets[0].id
    if (
        allow_annotated
        and isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
    ):
        return stmt.target.id
    return None


def _read_loader_source() -> str:
    try:
        return (
            importlib.resources.files(__package__)
            .joinpath(_LOADER_FILENAME)
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError, TypeError):
        return Path(__file__).with_name(_LOADER_FILENAME).read_text("utf-8")


@functools.lru_cache(maxsize=1)
def _load_loader_suffix() -> tuple[str, str]:
    """Slice ``class _CXAS_SHARED_BUNDLE:`` after ``NAMESPACES`` and hash it."""
    raw = _read_loader_source()
    cls_node = next(
        (
            stmt
            for stmt in ast.parse(raw).body
            if isinstance(stmt, ast.ClassDef)
            and stmt.name == BUNDLE_SENTINEL_NAME
        ),
        None,
    )
    if cls_node is None or len(cls_node.body) < 4:
        raise PythonBundlerError(
            f"Malformed class {BUNDLE_SENTINEL_NAME} in {_LOADER_FILENAME}"
        )
    found = tuple(
        _assign_target_name(cls_node.body[i], allow_annotated=True)
        for i in range(3)
    )
    if found != _HEADER_ATTRS:
        raise PythonBundlerError(
            f"Expected {_HEADER_ATTRS} header in {_LOADER_FILENAME}, "
            f"got {found}"
        )
    ns_stmt = cls_node.body[2]
    assert ns_stmt.end_lineno is not None
    assert cls_node.end_lineno is not None
    lines = _LINE_RE.findall(raw)
    suffix = "".join(lines[ns_stmt.end_lineno : cls_node.end_lineno]).replace(
        "\r\n", "\n"
    )
    if not suffix.endswith("\n"):
        suffix += "\n"
    return suffix, hashlib.sha256(suffix.encode("utf-8")).hexdigest()


def _format_modules_block(mod_entries: list[_ModEntry]) -> str:
    if not mod_entries:
        return "    MODULES = ()"
    return "\n".join(
        [
            "    MODULES = (",
            *(f"        {entry!r}," for entry in mod_entries),
            "    )",
        ]
    )


def _format_namespaces_block(sorted_namespaces: tuple[str, ...]) -> str:
    if not sorted_namespaces:
        return "    NAMESPACES = ()"
    return f"    NAMESPACES = {sorted_namespaces!r}"


def _render_header(
    digest: str,
    sorted_modules: list[tuple[str, str]],
    packages: frozenset[str] | set[str],
    sorted_namespaces: tuple[str, ...],
) -> str:
    modules_map = dict(sorted_modules)
    deps_map = {
        mod: get_module_dependencies(mod, src, is_package=mod in packages)
        for mod, src in sorted_modules
    }
    mod_entries: list[_ModEntry] = [
        (
            mod,
            mod in packages,
            module_filename(mod, is_package=mod in packages),
            effective_module_digest(mod, modules_map, packages, deps_map),
            src,
        )
        for mod, src in sorted_modules
    ]
    return "\n".join(
        [
            f"class {BUNDLE_SENTINEL_NAME}:",
            f'    DIGEST = "{digest}"',
            _format_modules_block(mod_entries),
            _format_namespaces_block(sorted_namespaces),
        ]
    )


def render_bundle(
    sorted_modules: list[tuple[str, str]],
    packages: frozenset[str] | set[str],
    namespaces: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> tuple[str, str]:
    """Return ``(digest, bundle_text)`` for topologically sorted modules."""
    sorted_namespaces = tuple(sorted(set(namespaces)))
    digest = bundle_digest(sorted_modules, packages, sorted_namespaces)
    header = _render_header(digest, sorted_modules, packages, sorted_namespaces)
    suffix, _ = _load_loader_suffix()
    return digest, f"{header}\n{suffix}"


def _is_sentinel_ref(node: ast.AST) -> bool:
    return (
        (
            isinstance(
                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            and node.name == BUNDLE_SENTINEL_NAME
        )
        or (isinstance(node, ast.Name) and node.id == BUNDLE_SENTINEL_NAME)
        or (
            isinstance(node, ast.alias)
            and BUNDLE_SENTINEL_NAME in (node.name, node.asname)
        )
    )


def _check_bundle_class_refs(
    tree: ast.Module, refs: list[ast.AST], ep: Path
) -> _BundleScan:
    top_classes = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.ClassDef) and stmt.name == BUNDLE_SENTINEL_NAME
    ]
    if not top_classes:
        return _BundleScan(
            error=f"Malformed or stray {BUNDLE_SENTINEL_NAME} reference in {ep}"
        )
    if len(top_classes) > 1:
        return _BundleScan(
            error=(
                f"Block tampered in Console: {len(top_classes)} shared bundle "
                f"blocks in {ep} (expected 1)"
            )
        )
    if len(refs) != 1:
        return _BundleScan(
            error=(
                f"Block tampered in Console: stray {BUNDLE_SENTINEL_NAME} "
                f"reference in {ep}"
            )
        )
    return _BundleScan(node=top_classes[0])


def _scan_bundle_ast(content: str, ep: Path) -> _BundleScan:
    try:
        tree = ast.parse(content.removeprefix("\ufeff"))
    except (SyntaxError, ValueError):
        if BUNDLE_SENTINEL_NAME in content:
            return _BundleScan(
                error=f"Unparsable {BUNDLE_SENTINEL_NAME} block in {ep}"
            )
        return _BundleScan()

    refs = [node for node in ast.walk(tree) if _is_sentinel_ref(node)]
    if not refs:
        return _BundleScan()
    return _check_bundle_class_refs(tree, refs, ep)


def _parse_bundle_filename(filename: str) -> tuple[str, bool] | None:
    if (
        not filename
        or filename.startswith("/")
        or "\\" in filename
        or ".." in filename.split("/")
        or not filename.endswith(".py")
    ):
        return None
    mod_name = filename.removesuffix(".py").replace("/", ".")
    is_pkg = mod_name.endswith(".__init__")
    if is_pkg:
        mod_name = mod_name.removesuffix(".__init__")
    return (mod_name, is_pkg) if is_python_lib_module(mod_name) else None


def _is_valid_mod_tuple(entry: Any) -> bool:
    if not isinstance(entry, tuple) or len(entry) != 5:
        return False
    types = (str, bool, str, str, str)
    return all(isinstance(v, t) for v, t in zip(entry, types, strict=True))


def _validate_mod_entry(entry: Any, ep: Path) -> tuple[str, bool, str]:
    if not _is_valid_mod_tuple(entry):
        raise BundleDigestMismatchError(f"Tampered MODULES entry in {ep}")
    declared_mod, is_pkg_flag, filename, _mod_digest, src = entry
    parsed = _parse_bundle_filename(filename)
    if parsed is None:
        raise BundleDigestMismatchError(
            f"Invalid bundled module filename {filename!r} in {ep}"
        )
    mod_name, is_pkg = parsed
    if mod_name != declared_mod or is_pkg != is_pkg_flag:
        raise BundleDigestMismatchError(
            f"Mismatched bundled module {declared_mod!r} vs {filename!r} "
            f"in {ep}"
        )
    return mod_name, is_pkg, src


def _extract_header_stmts(
    node: ast.ClassDef, ep: Path
) -> tuple[ast.Assign, ast.Assign, ast.Assign]:
    if node.bases or node.keywords or node.decorator_list or len(node.body) < 4:
        raise BundleDigestMismatchError(
            f"Malformed {BUNDLE_SENTINEL_NAME} class in {ep}"
        )
    assigns = node.body[:3]
    names = tuple(
        _assign_target_name(stmt, allow_annotated=False) for stmt in assigns
    )
    if names != _HEADER_ATTRS:
        raise BundleDigestMismatchError(
            f"Malformed {BUNDLE_SENTINEL_NAME} header in {ep}"
        )
    dig_stmt, mod_stmt, ns_stmt = assigns
    assert isinstance(dig_stmt, ast.Assign)
    assert isinstance(mod_stmt, ast.Assign)
    assert isinstance(ns_stmt, ast.Assign)
    return dig_stmt, mod_stmt, ns_stmt


def _eval_header_assigns(
    node: ast.ClassDef, ep: Path
) -> tuple[str, Any, Any, ast.stmt]:
    dig_stmt, mod_stmt, ns_stmt = _extract_header_stmts(node, ep)
    digest_val = (
        dig_stmt.value.value if isinstance(dig_stmt.value, ast.Constant) else ""
    )
    if (
        not isinstance(digest_val, str)
        or len(digest_val) != BUNDLE_DIGEST_HEX_LEN
        or not all(ch in _HEX_CHARS for ch in digest_val)
    ):
        raise BundleDigestMismatchError(
            f"Malformed {BUNDLE_SENTINEL_NAME} DIGEST in {ep}"
        )
    try:
        raw_mods = ast.literal_eval(mod_stmt.value)
        raw_ns = ast.literal_eval(ns_stmt.value)
    except (SyntaxError, ValueError) as exc:
        raise BundleDigestMismatchError(
            f"Tampered bundle literal in {ep}"
        ) from exc
    return digest_val, raw_mods, raw_ns, ns_stmt


def _parse_mod_entries(
    raw_mods: Any, ep: Path
) -> tuple[dict[str, str], set[str]]:
    if not isinstance(raw_mods, tuple):
        raise BundleDigestMismatchError(f"Tampered MODULES literal in {ep}")
    parsed_modules: dict[str, str] = {}
    packages: set[str] = set()
    for entry in raw_mods:
        mod_name, is_pkg, src = _validate_mod_entry(entry, ep)
        if mod_name in parsed_modules:
            raise BundleDigestMismatchError(
                f"Duplicate bundled module {mod_name!r} in {ep}"
            )
        parsed_modules[mod_name] = src
        if is_pkg:
            packages.add(mod_name)
    return parsed_modules, packages


def _parse_ns_entries(
    raw_ns: Any, parsed_modules: dict[str, str], ep: Path
) -> tuple[str, ...]:
    if not isinstance(raw_ns, tuple):
        raise BundleDigestMismatchError(f"Tampered NAMESPACES literal in {ep}")
    seen_ns: set[str] = set()
    for item in raw_ns:
        if not isinstance(item, str) or not is_python_lib_module(item):
            raise BundleDigestMismatchError(
                f"Invalid bundled namespace {item!r} in {ep}"
            )
        if item in seen_ns or item in parsed_modules:
            raise BundleDigestMismatchError(
                f"Duplicate or colliding bundled namespace {item!r} in {ep}"
            )
        seen_ns.add(item)
    return tuple(raw_ns)


def _verify_bundle_node(
    content: str, node: ast.ClassDef, ep: Path
) -> tuple[dict[str, str], set[str], tuple[str, ...]]:
    expected_digest, raw_mods, raw_ns, ns_stmt = _eval_header_assigns(node, ep)
    parsed_modules, packages = _parse_mod_entries(raw_mods, ep)
    parsed_ns = _parse_ns_entries(raw_ns, parsed_modules, ep)
    if not parsed_modules and not parsed_ns:
        raise BundleDigestMismatchError(f"Empty shared bundle in {ep}")

    sorted_modules = topo_sort_modules(parsed_modules, packages)
    sorted_ns = tuple(sorted(parsed_ns))
    actual_digest = bundle_digest(sorted_modules, packages, sorted_ns)
    if actual_digest != expected_digest:
        raise BundleDigestMismatchError(
            "Block tampered in Console: digest mismatch "
            f"({actual_digest} != {expected_digest})"
        )

    lines = _LINE_RE.findall(content.removeprefix("\ufeff"))
    assert ns_stmt.end_lineno is not None
    assert node.end_lineno is not None
    actual_header = (
        "".join(lines[node.lineno - 1 : ns_stmt.end_lineno])
        .replace("\r\n", "\n")
        .rstrip("\r\n")
    )
    if actual_header != _render_header(
        actual_digest, sorted_modules, packages, sorted_ns
    ):
        raise BundleDigestMismatchError(
            f"Block tampered in Console: unexpected header content in {ep}"
        )

    actual_suffix = "".join(
        lines[ns_stmt.end_lineno : node.end_lineno]
    ).replace("\r\n", "\n")
    if not actual_suffix.endswith("\n"):
        actual_suffix += "\n"
    _, current_suffix_digest = _load_loader_suffix()
    suffix_hash = hashlib.sha256(actual_suffix.encode("utf-8")).hexdigest()
    if suffix_hash not in {
        current_suffix_digest,
        *_LEGACY_LOADER_SUFFIX_DIGESTS,
    }:
        raise BundleDigestMismatchError(
            f"Block tampered in Console: unexpected loader content in {ep}"
        )
    return parsed_modules, packages, parsed_ns


def inspect_shared_bundle(content: str, ep: Path) -> SharedBundleInspection:
    """Validate an entrypoint's ``_CXAS_SHARED_BUNDLE`` class, if present."""
    scan = _scan_bundle_ast(content, ep)
    if scan.error is not None:
        return SharedBundleInspection(has_bundle=True, error=scan.error)
    if scan.node is None:
        return SharedBundleInspection(has_bundle=False)

    try:
        parsed_modules, packages, parsed_ns = _verify_bundle_node(
            content, scan.node, ep
        )
    except BundleDigestMismatchError as exc:
        return SharedBundleInspection(
            has_bundle=True,
            error=f"Invalid {BUNDLE_SENTINEL_NAME} block: {exc}",
        )

    ancestors = compute_ancestor_packages(parsed_modules, packages, parsed_ns)
    bundle_namespaces = ancestors - set(parsed_modules)
    unresolved = tuple(
        find_closure_unresolved_targets(
            parsed_modules, parsed_modules, packages, bundle_namespaces
        )
    )
    return SharedBundleInspection(
        has_bundle=True,
        bundled_modules=frozenset(parsed_modules),
        ancestor_packages=frozenset(ancestors),
        unresolved_transitive=unresolved,
    )


def _inspect_unbundled_entrypoint(
    raw_py: str, ep: Path, app_dir: Path
) -> EntrypointBundleInspection:
    available, _, packages, ns_packages = _load_available_modules(app_dir)
    if not available:
        return EntrypointBundleInspection(clean_source=raw_py)
    try:
        compile_python_source(raw_py.removeprefix("\ufeff"), str(ep))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid Python: {exc}"
        ) from exc
    module_closure, ns_closure = compute_dependency_closure(
        raw_py, available, packages, ns_packages
    )
    if not module_closure and not ns_closure:
        return EntrypointBundleInspection(clean_source=raw_py)
    subset = {m: available[m] for m in module_closure}
    digest = bundle_digest(
        topo_sort_modules(subset, packages), packages, tuple(sorted(ns_closure))
    )
    return EntrypointBundleInspection(
        clean_source=raw_py,
        digest=digest,
        modules=subset,
        packages=frozenset(packages & module_closure),
    )


def inspect_entrypoint_bundle(
    raw_py: str, ep: Path, *, app_dir: Path | None = None
) -> EntrypointBundleInspection:
    """Inspect an entrypoint for shared ``python_lib`` modules.

    Bundled entrypoints have their ``_CXAS_SHARED_BUNDLE`` block verified
    (raising :class:`BundleDigestMismatchError` on tampering) and stripped.
    Unbundled entrypoints (``--native-python-env``) hash the matching
    ``python_lib`` closure under ``app_dir`` so both modes yield the same
    digest; without ``app_dir`` they report no bundle.
    """
    scan = _scan_bundle_ast(raw_py, ep)
    if scan.error is not None:
        raise BundleDigestMismatchError(scan.error)
    if scan.node is None:
        if app_dir is None:
            return EntrypointBundleInspection(clean_source=raw_py)
        return _inspect_unbundled_entrypoint(raw_py, ep, app_dir)
    modules, packages, _ = _verify_bundle_node(raw_py, scan.node, ep)
    digest, _, _, _ = _eval_header_assigns(scan.node, ep)
    return EntrypointBundleInspection(
        clean_source=_remove_existing_bundle(raw_py, ep),
        digest=digest,
        modules=modules,
        packages=frozenset(packages),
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


def _try_split_semicolon(
    lines: list[str], anchor: ast.stmt, newline: str
) -> tuple[str, str] | None:
    if anchor.end_lineno is None or anchor.end_col_offset is None:
        return None
    idx = anchor.end_lineno - 1
    raw_line = lines[idx].encode("utf-8")
    rest = raw_line[anchor.end_col_offset :].decode("utf-8").lstrip(" \t")
    if not rest.startswith(";"):
        return None
    after = rest[1:].lstrip(" \t")
    if not after or after.startswith(("\n", "\r", "#")):
        return None
    prefix = raw_line[: anchor.end_col_offset].decode("utf-8")
    head = "".join(lines[:idx]) + prefix + newline
    tail = after + "".join(lines[idx + 1 :])
    return head, tail


def _split_for_bundle_insert(content: str, newline: str) -> tuple[str, str]:
    """Split after BOM, shebang, coding cookie, docstring, and __future__."""
    bom = "\ufeff" if content.startswith("\ufeff") else ""
    body = content[len(bom) :]
    lines = _LINE_RE.findall(body)
    split_line = _leading_header_lines(lines)
    try:
        anchor = _header_anchor_stmt(ast.parse(body))
    except (SyntaxError, ValueError):
        anchor = None

    if anchor is not None and anchor.end_lineno is not None:
        semi = _try_split_semicolon(lines, anchor, newline)
        if semi is not None:
            return bom + semi[0], semi[1]
        split_line = max(split_line, anchor.end_lineno)

    if split_line == 0:
        return bom, body
    head = "".join(lines[:split_line])
    if head and not head.endswith(("\n", "\r")):
        head += newline
    return bom + head, "".join(lines[split_line:])


def _remove_existing_bundle(original: str, ep: Path) -> str:
    scan = _scan_bundle_ast(original, ep)
    if scan.error is not None:
        raise BundleDigestMismatchError(scan.error)
    if scan.node is None:
        return original
    _verify_bundle_node(original, scan.node, ep)
    assert scan.node.end_lineno is not None
    bom = "\ufeff" if original.startswith("\ufeff") else ""
    lines = _LINE_RE.findall(original[len(bom) :])
    del lines[scan.node.lineno - 1 : scan.node.end_lineno]
    return bom + "".join(lines)


def _read_shared_module(
    path: Path, search_root: Path, packages: set[str]
) -> tuple[str, str]:
    rel = path.relative_to(search_root).as_posix()
    mod_name = rel.removesuffix(".py").replace("/", ".")
    if mod_name.endswith(".__init__"):
        mod_name = mod_name.removesuffix(".__init__")
        packages.add(mod_name)
    try:
        src = path.read_text("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"Shared module {mod_name} ({path}) is not valid UTF-8: {exc}"
        ) from exc
    return mod_name, src


def _load_available_modules(
    source_root: Path,
) -> tuple[dict[str, str], dict[str, Path], set[str], set[str]]:
    env_content = source_root / ENV_FILES_DIR / ENV_CONTENT_DIR
    env_plib = env_content / PYTHON_LIB_DIR
    assert_confined_path(env_plib, source_root, label=PYTHON_LIB_DIR)
    direct_plib = source_root / PYTHON_LIB_DIR
    assert_confined_path(direct_plib, source_root, label=PYTHON_LIB_DIR)

    available: dict[str, str] = {}
    mod_paths: dict[str, Path] = {}
    packages: set[str] = set()
    candidate_dirs: set[str] = set()

    for sp, plib in ((env_content, env_plib), (source_root, direct_plib)):
        if not plib.is_dir():
            continue
        py_files, ns_dirs = scan_python_lib_tree(plib, search_root=sp)
        candidate_dirs.update(ns_dirs)
        for path in py_files:
            mod_name, src = _read_shared_module(path, sp, packages)
            available[mod_name] = src
            mod_paths[mod_name] = path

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
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid UTF-8: {exc}"
        ) from exc
    content = _remove_existing_bundle(original, ep)
    try:
        compile_python_source(content.removeprefix("\ufeff"), str(ep))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid Python: {exc}"
        ) from exc
    return original, content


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
    max_bundle_bytes: int,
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
            ep.write_bytes(content.encode("utf-8"))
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
    if bundle_size > max_bundle_bytes:
        raise BundleSizeError(
            f"Bundle for {ep} exceeded {max_bundle_bytes} bytes"
        )

    head, tail = _split_for_bundle_insert(content, newline)
    ep.write_bytes((head + formatted + tail).encode("utf-8"))
    return bundle_size


def bundle_shared_python(
    app_dir: Path,
    *,
    source_root: Path | None = None,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES_PER_FILE,
    native_python_env: bool = False,
) -> dict[str, int]:
    """Tree-shaking AST bundler embedding ``class _CXAS_SHARED_BUNDLE:``."""
    src_root = app_dir if source_root is None else source_root
    available, mod_paths, packages, ns_packages = _load_available_modules(
        src_root
    )
    validated: set[str] = set()
    return {
        str(ep): _bundle_single_entrypoint(
            ep,
            app_dir,
            available,
            mod_paths,
            packages,
            ns_packages,
            validated,
            max_bundle_bytes=max_bundle_bytes,
            native_python_env=native_python_env,
        )
        for ep in discover_entrypoints(app_dir)
    }


def prepare_shared_python(
    app_dir: Path,
    *,
    native_python_env: bool = False,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES_PER_FILE,
) -> dict[str, int]:
    """Synthesize ``pythonEnvFiles/`` and bundle entrypoints when present."""
    if locate_python_lib(app_dir) is None:
        return {}
    synthesize_python_env_files(app_dir)
    return bundle_shared_python(
        app_dir,
        max_bundle_bytes=max_bundle_bytes,
        native_python_env=native_python_env,
    )
