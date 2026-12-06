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

"""Dependency closure, topological sorting, and deterministic bundle digests."""

from __future__ import annotations

import hashlib
from collections import deque
from typing import TYPE_CHECKING

from cxas_scrapi.core.python_bundler._paths import is_python_lib_module
from cxas_scrapi.utils.python_ast import RuntimeImport, collect_runtime_imports

if TYPE_CHECKING:
    from collections.abc import Iterable

ENTRYPOINT_MODULE = "entrypoint"


def parent_module_names(name: str) -> list[str]:
    """Return dotted ancestor package names for ``name`` (outermost first)."""
    parts = name.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts))]


def module_filename(module_name: str, *, is_package: bool) -> str:
    """Return canonical POSIX filename for a bundled ``python_lib`` module."""
    base = module_name.replace(".", "/")
    return f"{base}/__init__.py" if is_package else f"{base}.py"


def compute_ancestor_packages(
    module_names: Iterable[str],
    packages: Iterable[str],
    namespaces: Iterable[str] = (),
) -> set[str]:
    """Return all explicit and implicit ancestor packages for a bundle."""
    ns_tuple = tuple(namespaces)
    ancestors: set[str] = set(packages)
    ancestors.update(ns_tuple)
    for mod in (*module_names, *ns_tuple):
        ancestors.update(parent_module_names(mod))
    return ancestors


def _resolve_relative_base(
    module_name: str, level: int, *, is_package: bool
) -> list[str] | None:
    parts = module_name.split(".")
    pkg_parts = parts if is_package else parts[:-1]
    drop = level - 1
    if drop > len(pkg_parts):
        return None
    return pkg_parts[: len(pkg_parts) - drop]


def _resolve_import_from(
    imp: RuntimeImport, module_name: str, *, is_package: bool
) -> list[str] | None:
    if imp.level == 0:
        return imp.module.split(".") if imp.module else None
    prefix = _resolve_relative_base(
        module_name, imp.level, is_package=is_package
    )
    if prefix is not None:
        return [*prefix, *(imp.module.split(".") if imp.module else [])]


def _import_targets(
    imp: RuntimeImport, module_name: str, *, is_package: bool
) -> list[str]:
    if imp.imported_name is None:
        return [imp.module]
    base = _resolve_import_from(imp, module_name, is_package=is_package)
    if base is None:
        return []
    targets = [".".join(base)] if base else []
    if imp.imported_name != "*":
        targets.append(".".join([*base, imp.imported_name]))
    return targets


def get_module_dependencies(
    module_name: str, source: str, *, is_package: bool = False
) -> set[str]:
    """Return candidate runtime module names imported by ``source``."""
    deps: set[str] = set()
    for imp in collect_runtime_imports(source):
        deps.update(_import_targets(imp, module_name, is_package=is_package))
    return deps


def _resolve_from_base_or_escape(
    imp: RuntimeImport, module_name: str, *, is_package: bool
) -> tuple[str | None, tuple[str, int] | None]:
    if imp.level > 0:
        prefix = _resolve_relative_base(
            module_name, imp.level, is_package=is_package
        )
        if not prefix:
            escaped = (
                (f"{'.' * imp.level}{imp.module}", imp.lineno)
                if is_python_lib_module(module_name)
                else None
            )
            return None, escaped
        parts = [*prefix, *(imp.module.split(".") if imp.module else [])]
        return ".".join(parts), None
    return imp.module or None, None


def _unresolved_import_from(
    imp: RuntimeImport,
    module_name: str,
    available_modules: dict[str, str],
    namespace_packages: set[str] | frozenset[str],
    *,
    is_package: bool,
) -> tuple[str, int] | None:
    base_pkg, escaped = _resolve_from_base_or_escape(
        imp, module_name, is_package=is_package
    )
    if escaped is not None:
        return escaped
    if not base_pkg or not is_python_lib_module(base_pkg):
        return None
    if base_pkg not in available_modules and base_pkg not in namespace_packages:
        return base_pkg, imp.lineno
    if base_pkg not in namespace_packages or imp.imported_name == "*":
        return None
    child = f"{base_pkg}.{imp.imported_name}"
    if child not in available_modules and child not in namespace_packages:
        return child, imp.lineno


def _unresolved_target_for_import(
    imp: RuntimeImport,
    module_name: str,
    available_modules: dict[str, str],
    namespace_packages: set[str] | frozenset[str],
    *,
    is_package: bool,
) -> tuple[str, int] | None:
    if imp.imported_name is None:
        if (
            is_python_lib_module(imp.module)
            and imp.module not in available_modules
            and imp.module not in namespace_packages
        ):
            return imp.module, imp.lineno
        return None
    return _unresolved_import_from(
        imp,
        module_name,
        available_modules,
        namespace_packages,
        is_package=is_package,
    )


def find_unresolved_python_lib_targets(
    source: str,
    module_name: str,
    available_modules: dict[str, str],
    namespace_packages: set[str] | frozenset[str],
    *,
    is_package: bool = False,
) -> list[tuple[str, int]]:
    """Return sorted ``(missing_target, lineno)`` for unresolved imports."""
    unresolved = {
        hit
        for imp in collect_runtime_imports(source)
        if not imp.is_optional
        and (
            hit := _unresolved_target_for_import(
                imp,
                module_name,
                available_modules,
                namespace_packages,
                is_package=is_package,
            )
        )
        is not None
    }
    return sorted(unresolved)


def find_closure_unresolved_targets(
    module_closure: Iterable[str],
    available_modules: dict[str, str],
    packages: set[str] | frozenset[str],
    namespace_packages: set[str] | frozenset[str],
) -> list[tuple[str, str, int]]:
    """Return sorted ``(importer_mod, missing_target, lineno)`` in closure."""
    results: list[tuple[str, str, int]] = []
    for mod in sorted(module_closure):
        hits = find_unresolved_python_lib_targets(
            available_modules[mod],
            mod,
            available_modules,
            namespace_packages,
            is_package=mod in packages,
        )
        results.extend((mod, target, lineno) for target, lineno in hits)
    return results


def _enqueue_parents(
    mod_name: str,
    available_modules: dict[str, str],
    namespace_packages: set[str] | frozenset[str],
    module_closure: set[str],
    ns_closure: set[str],
    queue: deque[str],
    *,
    include_namespaces: bool,
) -> None:
    queue.extend(
        parent
        for parent in parent_module_names(mod_name)
        if (parent in available_modules and parent not in module_closure)
        or (
            include_namespaces
            and parent in namespace_packages
            and parent not in ns_closure
        )
    )


def _expand_module(
    curr: str,
    available_modules: dict[str, str],
    packages: set[str],
    namespace_packages: set[str] | frozenset[str],
    module_closure: set[str],
    ns_closure: set[str],
    queue: deque[str],
) -> None:
    if curr in module_closure:
        return
    module_closure.add(curr)
    _enqueue_parents(
        curr,
        available_modules,
        namespace_packages,
        module_closure,
        ns_closure,
        queue,
        include_namespaces=False,
    )
    mod_deps = get_module_dependencies(
        curr, available_modules[curr], is_package=curr in packages
    )
    queue.extend(
        sorted(
            d
            for d in mod_deps
            if d not in module_closure and d not in ns_closure
        )
    )


def compute_dependency_closure(
    content: str,
    available_modules: dict[str, str],
    packages: set[str],
    namespace_packages: set[str] | frozenset[str] = frozenset(),
) -> tuple[set[str], set[str]]:
    """Compute ``(module_closure, ns_closure)`` reachable from ``content``."""
    queue: deque[str] = deque(
        sorted(get_module_dependencies(ENTRYPOINT_MODULE, content))
    )
    module_closure: set[str] = set()
    ns_closure: set[str] = set()
    while queue:
        curr = queue.popleft()
        if curr in available_modules:
            _expand_module(
                curr,
                available_modules,
                packages,
                namespace_packages,
                module_closure,
                ns_closure,
                queue,
            )
        elif curr in namespace_packages and curr not in ns_closure:
            ns_closure.add(curr)
            _enqueue_parents(
                curr,
                available_modules,
                namespace_packages,
                module_closure,
                ns_closure,
                queue,
                include_namespaces=True,
            )
    ns_closure -= compute_ancestor_packages(module_closure, packages)
    return module_closure, ns_closure


def _depends_transitively(
    src: str,
    target: str,
    deps: dict[str, set[str]],
    modules: dict[str, str],
) -> bool:
    seen: set[str] = {src}
    stack = [d for d in deps.get(src, ()) if d in modules]
    found = False
    while stack and not found:
        curr = stack.pop()
        if curr == target:
            found = True
        elif curr not in seen:
            seen.add(curr)
            stack.extend(
                d for d in deps.get(curr, ()) if d in modules and d not in seen
            )
    return found


def _non_cyclic_parents(
    candidate: str,
    owner: str,
    deps: dict[str, set[str]],
    modules: dict[str, str],
) -> list[str]:
    return [
        parent
        for parent in parent_module_names(candidate)
        if parent in modules
        and not _depends_transitively(parent, owner, deps, modules)
    ]


def topo_sort_modules(
    modules: dict[str, str],
    packages: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[str, str]]:
    """Deterministically topologically sort ``modules`` (cycle-safe)."""
    deps = {
        mod: get_module_dependencies(mod, src, is_package=mod in packages)
        for mod, src in modules.items()
    }
    visited: set[str] = set()
    active: set[str] = set()
    order: list[str] = []

    def _neighbors(node: str) -> list[str]:
        result: list[str] = []
        for dep in sorted(deps.get(node, ())):
            extra = _non_cyclic_parents(dep, node, deps, modules)
            result.extend((dep, *extra) if dep in modules else extra)
        result.extend(_non_cyclic_parents(node, node, deps, modules))
        return result

    def _visit(node: str) -> None:
        if node in active or node in visited:
            return
        active.add(node)
        for dep in _neighbors(node):
            _visit(dep)
        active.remove(node)
        visited.add(node)
        order.append(node)

    for mod in sorted(modules):
        _visit(mod)
    return [(m, modules[m]) for m in order]


def bundle_digest(
    sorted_modules: list[tuple[str, str]],
    packages: frozenset[str] | set[str] = frozenset(),
    sorted_namespaces: tuple[str, ...] = (),
) -> str:
    """Compute canonical 64-char SHA-256 digest over modules & namespaces."""
    hasher = hashlib.sha256()
    for mod, src in sorted_modules:
        hasher.update(b"M\0")
        hasher.update(mod.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(b"1" if mod in packages else b"0")
        hasher.update(b"\0")
        hasher.update(src.encode("utf-8"))
        hasher.update(b"\0")
    for ns in sorted_namespaces:
        hasher.update(b"N\0")
        hasher.update(ns.encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def _reachable_modules(
    root: str,
    modules_map: dict[str, str],
    deps_map: dict[str, set[str]],
) -> set[str]:
    visited: set[str] = {root}
    stack = [root]
    while stack:
        curr = stack.pop()
        deps = deps_map.get(curr, ())
        candidates = {
            *parent_module_names(curr),
            *deps,
            *(p for dep in deps for p in parent_module_names(dep)),
        }
        for cand in candidates:
            if cand in modules_map and cand not in visited:
                visited.add(cand)
                stack.append(cand)
    return visited


def effective_module_digest(
    module_name: str,
    modules_map: dict[str, str],
    packages: frozenset[str] | set[str],
    deps_map: dict[str, set[str]],
) -> str:
    """Compute cycle-safe transitive digest for pooled-sandbox invalidation."""
    reachable = _reachable_modules(module_name, modules_map, deps_map)
    ordered = [module_name, *sorted(reachable - {module_name})]
    hasher = hashlib.sha256()
    for mod in ordered:
        hasher.update(mod.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(b"1" if mod in packages else b"0")
        hasher.update(b"\0")
        hasher.update(modules_map[mod].encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()
