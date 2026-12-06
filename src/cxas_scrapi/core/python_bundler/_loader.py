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

"""Runtime PEP 451 meta-path loader embedded into bundled Python entrypoints.

``cxas_scrapi.core.python_bundler`` slices ``class _CXAS_SHARED_BUNDLE:`` after
its ``DIGEST``, ``MODULES``, and ``NAMESPACES`` declarations via AST inspection
when bundling ``python_lib/`` dependencies into callback and tool entrypoints.
Importing this module directly is a no-op because ``MODULES`` and
``NAMESPACES`` are empty.
"""


class _CXAS_SHARED_BUNDLE:
    DIGEST = ""
    MODULES: tuple[tuple[str, bool, str, str, str], ...] = ()
    NAMESPACES: tuple[str, ...] = ()

    _abc = __import__("importlib").import_module("importlib.abc")

    class _Finder(_abc.MetaPathFinder, _abc.InspectLoader):
        _cxas_meta_finder = True

        def __init__(self) -> None:
            self._importlib = __import__("importlib")
            self._machinery = self._importlib.import_module(
                "importlib.machinery"
            )
            self._linecache = __import__("linecache")
            self._sys = __import__("sys")
            self._types = __import__("types")
            self._specs: dict[str, tuple[str, str, str]] = {}
            self._pkgs: set[str] = set()

        def find_spec(
            self,
            fullname: str,
            path: object = None,
            target: object = None,
        ) -> object:
            if fullname not in self._specs and fullname not in self._pkgs:
                return None
            entry = self._specs.get(fullname)
            origin = entry[0] if entry is not None else None
            spec = self._machinery.ModuleSpec(
                fullname,
                self,
                origin=origin,
                is_package=fullname in self._pkgs,
            )
            if origin is not None:
                spec.has_location = True
            return spec

        def exec_module(self, module: object) -> None:
            name = module.__name__
            entry = self._specs.get(name)
            if entry is not None:
                fn, dig, src = entry
                lines = src.splitlines(True)
                if lines and not lines[-1].endswith("\n"):
                    lines[-1] += "\n"
                self._linecache.cache[fn] = (len(src), None, lines, fn)
                exec(
                    compile(src, fn, "exec", dont_inherit=True),
                    module.__dict__,
                )
                module.__cxas_digest__ = dig
            if name in self._pkgs:
                self._reattach_children(name, module)

        def get_source(self, fullname: str) -> str:
            entry = self._specs.get(fullname)
            if entry is not None:
                return entry[2]
            if fullname in self._pkgs:
                return ""
            raise ImportError(fullname)

        def is_package(self, fullname: str) -> bool:
            if fullname in self._specs or fullname in self._pkgs:
                return fullname in self._pkgs
            raise ImportError(fullname)

        def _reattach_children(self, name: str, module: object) -> None:
            prefix = f"{name}."
            for mod_name, child in tuple(self._sys.modules.items()):
                if mod_name.startswith(prefix) and isinstance(
                    child, self._types.ModuleType
                ):
                    tail = mod_name[len(prefix) :]
                    if "." not in tail:
                        module.__dict__.setdefault(tail, child)

        def _detach_module(self, mod_name: str, old: object) -> None:
            self._sys.modules.pop(mod_name, None)
            if "." in mod_name:
                parent_name, attr = mod_name.rsplit(".", 1)
                parent_mod = self._sys.modules.get(parent_name)
                if (
                    old is not None
                    and parent_mod is not None
                    and getattr(parent_mod, attr, None) is old
                ):
                    delattr(parent_mod, attr)

        def _purge_submodules(self, mod_name: str) -> None:
            prefix = f"{mod_name}."
            for key in [k for k in self._specs if k.startswith(prefix)]:
                prev_fn = self._specs.pop(key)[0]
                self._linecache.cache.pop(prev_fn, None)
            self._pkgs.difference_update(
                [k for k in self._pkgs if k.startswith(prefix)]
            )
            for key in [k for k in self._sys.modules if k.startswith(prefix)]:
                self._sys.modules.pop(key, None)

        def _promote_namespace(
            self,
            name: str,
            current_names: set[str],
            evicted: set[str],
        ) -> None:
            self._pkgs.add(name)
            if name in current_names:
                return
            prev = self._specs.pop(name, None)
            if prev is not None:
                self._linecache.cache.pop(prev[0], None)
            if name not in self._sys.modules:
                return
            old = self._sys.modules[name]
            spec = getattr(old, "__spec__", None)
            is_own_ns = (
                hasattr(old, "__path__")
                and getattr(spec, "loader", None) is self
                and getattr(spec, "origin", None) is None
                and prev is None
                and getattr(old, "__cxas_digest__", None) is None
            )
            if not is_own_ns:
                self._detach_module(name, old)
                evicted.add(name)

        def _record_ancestors(
            self,
            mod_name: str,
            current_names: set[str],
            evicted: set[str],
        ) -> None:
            parent = mod_name
            while "." in parent:
                parent = parent.rsplit(".", 1)[0]
                self._promote_namespace(parent, current_names, evicted)

        def _register_namespace(
            self,
            ns: str,
            current_names: set[str],
            evicted: set[str],
        ) -> None:
            self._promote_namespace(ns, current_names, evicted)
            self._record_ancestors(ns, current_names, evicted)

        def _sync_pkg_state(
            self, mod_name: str, effective_is_pkg: bool
        ) -> None:
            if effective_is_pkg:
                self._pkgs.add(mod_name)
            elif mod_name in self._pkgs:
                self._pkgs.discard(mod_name)
                self._purge_submodules(mod_name)

        def _evict_if_stale(
            self, mod_name: str, is_pkg: bool, fn: str, dig: str
        ) -> bool:
            if mod_name not in self._sys.modules:
                return False
            old = self._sys.modules[mod_name]
            if (
                getattr(old, "__cxas_digest__", None) == dig
                and hasattr(old, "__path__") == is_pkg
            ):
                return False
            self._detach_module(mod_name, old)
            self._linecache.cache.pop(fn, None)
            return True

        def _has_evicted_ancestor(
            self, mod_name: str, evicted: set[str]
        ) -> bool:
            parts = mod_name.split(".")
            return any(
                ".".join(parts[:i]) in evicted for i in range(1, len(parts))
            )

        def _evict_descendants(
            self,
            entries: tuple[tuple[str, bool, str, str, str], ...],
            evicted: set[str],
        ) -> None:
            for mod_name in tuple(self._sys.modules):
                if (
                    self._has_evicted_ancestor(mod_name, evicted)
                    and mod_name in self._sys.modules
                ):
                    self._detach_module(mod_name, self._sys.modules[mod_name])
            for mod_name, _is_pkg, fn, _dig, _src in entries:
                if self._has_evicted_ancestor(mod_name, evicted):
                    self._linecache.cache.pop(fn, None)

        def _collect_ancestors(
            self,
            entries: tuple[tuple[str, bool, str, str, str], ...],
            namespaces: tuple[str, ...],
        ) -> set[str]:
            ancestors: set[str] = set()
            for mod_name in (*(e[0] for e in entries), *namespaces):
                parts = mod_name.split(".")
                ancestors.update(
                    ".".join(parts[:i]) for i in range(1, len(parts))
                )
            return ancestors

        def register(
            self,
            entries: tuple[tuple[str, bool, str, str, str], ...],
            namespaces: tuple[str, ...] = (),
        ) -> None:
            current_names = {entry[0] for entry in entries}
            current_ancestors = self._collect_ancestors(entries, namespaces)
            evicted: set[str] = set()
            for mod_name, is_pkg, fn, dig, src in entries:
                effective_is_pkg = is_pkg or mod_name in current_ancestors
                if mod_name in self._specs and self._specs[mod_name][0] != fn:
                    self._linecache.cache.pop(self._specs[mod_name][0], None)
                self._specs[mod_name] = (fn, dig, src)
                self._sync_pkg_state(mod_name, effective_is_pkg)
                self._record_ancestors(mod_name, current_names, evicted)
                if self._evict_if_stale(mod_name, effective_is_pkg, fn, dig):
                    evicted.add(mod_name)
            for ns in namespaces:
                self._register_namespace(ns, current_names, evicted)
            if evicted:
                self._evict_descendants(entries, evicted)
            self._importlib.invalidate_caches()

    @staticmethod
    def _install(
        modules: tuple[tuple[str, bool, str, str, str], ...],
        namespaces: tuple[str, ...],
        finder_cls: type,
    ) -> None:
        if not modules and not namespaces:
            return
        sys = __import__("sys")
        finder = next(
            (
                item
                for item in sys.meta_path
                if getattr(item, "_cxas_meta_finder", False)
            ),
            None,
        )
        if finder is None:
            finder = finder_cls()
            sys.meta_path.insert(0, finder)
        finder.register(modules, namespaces)

    _install(MODULES, NAMESPACES, _Finder)
    del _abc, _Finder, _install
