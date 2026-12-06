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

"""AST-sliced bundle codec, tamper verification, and inspection."""

from __future__ import annotations

import ast
import functools
import hashlib
import importlib.resources
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from cxas_scrapi.core.python_bundler._deps import (
    bundle_digest,
    compute_ancestor_packages,
    effective_module_digest,
    find_closure_unresolved_targets,
    get_module_dependencies,
    module_filename,
    topo_sort_modules,
)
from cxas_scrapi.core.python_bundler._paths import (
    BUNDLE_DIGEST_HEX_LEN,
    BUNDLE_SENTINEL_NAME,
    BundleDigestMismatchError,
    PythonBundlerError,
    is_python_lib_module,
)

if TYPE_CHECKING:
    from pathlib import Path

LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+")

_LOADER_FILENAME = "_loader.py"
_HEADER_ATTRS = ("DIGEST", "MODULES", "NAMESPACES")
_HEX_CHARS = frozenset("0123456789abcdef")

_ModEntry = tuple[str, bool, str, str, str]


class _ModRecord(NamedTuple):
    module: str
    is_package: bool
    filename: str
    digest: str
    source: str


class _ParsedHeader(NamedTuple):
    digest: str
    modules: dict[str, str]
    packages: set[str]
    namespaces: tuple[str, ...]
    ns_stmt: ast.stmt


@dataclass(frozen=True)
class SharedBundleInspection:
    """Result of inspecting an entrypoint for ``_CXAS_SHARED_BUNDLE``."""

    has_bundle: bool
    bundled_modules: frozenset[str] = frozenset()
    ancestor_packages: frozenset[str] = frozenset()
    unresolved_transitive: tuple[tuple[str, str, int], ...] = ()
    error: str | None = None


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


def _find_bundle_class(tree: ast.Module) -> ast.ClassDef:
    for stmt in tree.body:
        if not (
            isinstance(stmt, ast.ClassDef) and stmt.name == BUNDLE_SENTINEL_NAME
        ):
            continue
        if len(stmt.body) >= 4:
            return stmt
        break
    raise PythonBundlerError(
        f"Malformed class {BUNDLE_SENTINEL_NAME} in {_LOADER_FILENAME}"
    )


def _normalize_suffix_lines(lines: list[str], start: int, end: int) -> str:
    suffix = "".join(lines[start:end]).replace("\r\n", "\n")
    return suffix if suffix.endswith("\n") else f"{suffix}\n"


@functools.lru_cache(maxsize=1)
def _load_loader_suffix() -> tuple[str, str]:
    """Slice ``class _CXAS_SHARED_BUNDLE:`` after ``NAMESPACES`` and hash it."""
    raw = (
        importlib.resources.files(__package__)
        .joinpath(_LOADER_FILENAME)
        .read_text(encoding="utf-8")
    )
    cls_node = _find_bundle_class(ast.parse(raw))
    found = tuple(
        _assign_target_name(stmt, allow_annotated=True)
        for stmt in cls_node.body[:3]
    )
    if found != _HEADER_ATTRS:
        msg = (
            f"Expected {_HEADER_ATTRS} header in {_LOADER_FILENAME}, "
            f"got {found}"
        )
        raise PythonBundlerError(msg)
    ns_stmt = cls_node.body[2]
    assert ns_stmt.end_lineno is not None
    assert cls_node.end_lineno is not None
    suffix = _normalize_suffix_lines(
        LINE_RE.findall(raw), ns_stmt.end_lineno, cls_node.end_lineno
    )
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
    match node:
        case (
            ast.ClassDef(name=name)
            | ast.FunctionDef(name=name)
            | ast.AsyncFunctionDef(name=name)
        ):
            return name == BUNDLE_SENTINEL_NAME
        case ast.Name(id=name):
            return name == BUNDLE_SENTINEL_NAME
        case ast.alias(name=name, asname=asname):
            return BUNDLE_SENTINEL_NAME in (name, asname)
        case _:
            return False


def _check_bundle_class_refs(
    tree: ast.Module, refs: list[ast.AST], ep: Path
) -> _BundleScan:
    top_classes = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.ClassDef) and stmt.name == BUNDLE_SENTINEL_NAME
    ]
    if not top_classes:
        err = f"Malformed or stray {BUNDLE_SENTINEL_NAME} reference in {ep}"
    elif len(top_classes) > 1:
        err = (
            f"Block tampered in Console: {len(top_classes)} shared bundle "
            f"blocks in {ep} (expected 1)"
        )
    elif len(refs) != 1:
        err = (
            f"Block tampered in Console: stray {BUNDLE_SENTINEL_NAME} "
            f"reference in {ep}"
        )
    else:
        return _BundleScan(node=top_classes[0])
    return _BundleScan(error=err)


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
    rec = _ModRecord(*entry)
    parsed = _parse_bundle_filename(rec.filename)
    if parsed != (rec.module, rec.is_package):
        raise BundleDigestMismatchError(
            f"Invalid or mismatched bundled module {rec.module!r} vs "
            f"{rec.filename!r} in {ep}"
        )
    return rec.module, rec.is_package, rec.source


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


def _parse_mod_entries(
    raw_mods: Any, ep: Path
) -> tuple[dict[str, str], set[str]]:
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
    seen_ns: set[str] = set()
    for item in raw_ns:
        match item:
            case str() if is_python_lib_module(item):
                pass
            case _:
                raise BundleDigestMismatchError(
                    f"Invalid bundled namespace {item!r} in {ep}"
                )
        if item in seen_ns or item in parsed_modules:
            raise BundleDigestMismatchError(
                f"Duplicate or colliding bundled namespace {item!r} in {ep}"
            )
        seen_ns.add(item)
    return tuple(raw_ns)


def _eval_header_assigns(node: ast.ClassDef, ep: Path) -> _ParsedHeader:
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
    match (raw_mods, raw_ns):
        case (tuple(), tuple()):
            pass
        case _:
            raise BundleDigestMismatchError(
                f"Tampered MODULES or NAMESPACES literal in {ep}"
            )
    parsed_modules, packages = _parse_mod_entries(raw_mods, ep)
    parsed_ns = _parse_ns_entries(raw_ns, parsed_modules, ep)
    return _ParsedHeader(
        digest=digest_val,
        modules=parsed_modules,
        packages=packages,
        namespaces=parsed_ns,
        ns_stmt=ns_stmt,
    )


def _verify_bundle_text(
    content: str,
    node: ast.ClassDef,
    ns_stmt: ast.stmt,
    expected_header: str,
    ep: Path,
) -> None:
    lines = LINE_RE.findall(content.removeprefix("\ufeff"))
    assert ns_stmt.end_lineno is not None
    assert node.end_lineno is not None
    actual_header = (
        "".join(lines[node.lineno - 1 : ns_stmt.end_lineno])
        .replace("\r\n", "\n")
        .rstrip("\r\n")
    )
    if actual_header != expected_header:
        msg = f"Block tampered in Console: unexpected header content in {ep}"
        raise BundleDigestMismatchError(msg)
    actual_suffix = _normalize_suffix_lines(
        lines, ns_stmt.end_lineno, node.end_lineno
    )
    _, current_suffix_digest = _load_loader_suffix()
    suffix_hash = hashlib.sha256(actual_suffix.encode("utf-8")).hexdigest()
    if suffix_hash != current_suffix_digest:
        raise BundleDigestMismatchError(
            f"Block tampered in Console: unexpected loader content in {ep}"
        )


def _verify_bundle_node(
    content: str, node: ast.ClassDef, ep: Path
) -> tuple[dict[str, str], set[str], tuple[str, ...]]:
    hdr = _eval_header_assigns(node, ep)
    if not hdr.modules and not hdr.namespaces:
        raise BundleDigestMismatchError(f"Empty shared bundle in {ep}")

    sorted_modules = topo_sort_modules(hdr.modules, hdr.packages)
    sorted_ns = tuple(sorted(hdr.namespaces))
    actual_digest = bundle_digest(sorted_modules, hdr.packages, sorted_ns)
    if actual_digest != hdr.digest:
        msg = (
            "Block tampered in Console: digest mismatch "
            f"({actual_digest} != {hdr.digest})"
        )
        raise BundleDigestMismatchError(msg)

    expected_header = _render_header(
        actual_digest, sorted_modules, hdr.packages, sorted_ns
    )
    _verify_bundle_text(content, node, hdr.ns_stmt, expected_header, ep)
    return hdr.modules, hdr.packages, hdr.namespaces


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


def remove_existing_bundle(original: str, ep: Path) -> str:
    """Validate and strip an existing ``_CXAS_SHARED_BUNDLE`` class block."""
    scan = _scan_bundle_ast(original, ep)
    if scan.error is not None:
        raise BundleDigestMismatchError(scan.error)
    if scan.node is None:
        return original
    _verify_bundle_node(original, scan.node, ep)
    assert scan.node.end_lineno is not None
    bom = "\ufeff" if original.startswith("\ufeff") else ""
    lines = LINE_RE.findall(original[len(bom) :])
    del lines[scan.node.lineno - 1 : scan.node.end_lineno]
    return bom + "".join(lines)
